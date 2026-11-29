"""Async orchestration around the vendored MaxxiCharge planner core.

Runs three serialized timers: app-cloud recording, draft scheduling
via ``run_due``, and the existing guarded apply worker. Executor
work that touches the private session file is serialized behind one
threading lock; overlapping timer callbacks are skipped.
"""

import asyncio
import json
import logging
import secrets
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from traceback import walk_tb

from homeassistant.helpers.event import async_track_time_interval

from .const import DATA_DIR_NAME, RUNTIME_FILE
from .core import cli
from .core.apply_worker import (
    LiveDevice,
    run_once as _apply_once,
)
from .core.cli import _identity
from .core.daily_draft import run_due
from .core.dashboard_review import (
    ACTIVE_APPLY,
    BERLIN,
    StaleReview,
    _digest,
    _write_state,
    read_review,
)
from .core.errors import MaxxiError, ValidationError
from .core.planning_inputs import validate_input_config
from .core.private_io import (
    _check_private_dir,
    _resolve,
    read_private_json,
    write_private_json,
)
from .core.session import SessionStore, validate_session_path
from .native_ha import NativeHAReader

_LOGGER = logging.getLogger(__name__)

_TRANSPORT_KEYS = ('ha_url', 'allow_http')
_MAX_SETTINGS_BYTES = 64 * 1024
_QUIET_DRAFT_OUTCOMES = frozenset(
    {'attempt_already_recorded', 'outside_draft_window'}
)


class LockedLiveDevice(LiveDevice):
    """LiveDevice whose session file access holds ``lock``.

    The lock covers only the short session-store read/write inside
    ``_fresh``/``save`` — never the minutes-long apply read-back poll.
    """

    def __init__(self, config, name, lock):
        super().__init__(config, name)
        self._lock = lock

    @contextmanager
    def _fresh(self):
        with self._lock:
            with super()._fresh() as fresh:
                yield fresh


class PlannerRuntime:
    """Owns timers, private paths and sanitized core dispatch."""

    def __init__(self, hass):
        self.hass = hass
        self.base = Path(hass.config.path(DATA_DIR_NAME))
        self.config_dir = self.base / 'config'
        self.data_dir = self.base / 'data'
        self.drafts = self.data_dir / 'daily-drafts'
        self.reviews = self.data_dir / 'reviews'
        self.reader = NativeHAReader(hass)
        self.password = secrets.token_bytes(32)
        self.started = datetime.now(UTC)
        self.flags = {'manual_apply': False, 'pending_reboot': False}
        self.last_outcome = 'starting'
        self.record_outcome = 'waiting'
        self.worker_outcome = 'waiting'
        self.panel_lock = asyncio.Lock()
        self._session_lock = threading.Lock()
        self._locks = {
            name: asyncio.Lock()
            for name in ('record', 'draft', 'worker')
        }
        self._busy = set()
        self._removers = []
        self._stopping = False

    # -- setup --------------------------------------------------------------

    def validate_setup(self):
        """Validate the migrated private layout (executor thread)."""
        for path in (
            self.base, self.config_dir, self.data_dir,
            self.drafts, self.reviews,
        ):
            _check_private_dir(_resolve(path))
        document = read_private_json(
            self.config_dir / 'planner-inputs.json'
        )
        config = validate_input_config(document)
        if config['version'] != 3:
            raise ValidationError(
                'A version-3 planner input configuration is required.'
            )
        identity = _identity(
            self.config_dir / 'app-client-api-key'
        )
        session_path = validate_session_path(
            self.config_dir / 'session.json'
        )
        with SessionStore(session_path, identity) as store:
            if not store.load():
                raise ValidationError(
                    'No confirmed planner session is saved.'
                )

    def load_flags(self):
        """Return persisted runtime flags, disabled by default.

        Fails closed: anything but exactly the two boolean keys —
        including pending recovery without manual apply — is treated
        as fully disabled.
        """
        try:
            document = read_private_json(
                self.config_dir / RUNTIME_FILE
            )
        except (MaxxiError, OSError):
            document = None
        if (
            type(document) is dict
            and set(document) == {'manual_apply', 'pending_reboot'}
            and type(document['manual_apply']) is bool
            and type(document['pending_reboot']) is bool
            and not (
                document['pending_reboot']
                and not document['manual_apply']
            )
        ):
            return {
                'manual_apply': document['manual_apply'],
                'pending_reboot': document['pending_reboot'],
            }
        return {'manual_apply': False, 'pending_reboot': False}

    # -- settings -----------------------------------------------------------

    def revision(self):
        return _digest({
            'config': read_private_json(
                self.config_dir / 'planner-inputs.json'
            ),
            'flags': self.flags,
        })

    def settings_document(self):
        config = validate_input_config(
            read_private_json(
                self.config_dir / 'planner-inputs.json'
            )
        )
        return {
            key: value
            for key, value in config.items()
            if key not in _TRANSPORT_KEYS
        }

    def _active_apply(self):
        local = datetime.now(UTC).astimezone(BERLIN).date()
        for day in (local, local + timedelta(days=1)):
            job = read_review(
                self.reviews / f'apply-{day.isoformat()}.json'
            )
            if (
                job is not None
                and job.get('status') in ACTIVE_APPLY
            ):
                return job
        return None

    def save_settings(
        self, config, manual_apply, pending_reboot, confirm, revision,
    ):
        """Validate and atomically replace settings (executor)."""
        if revision != self.revision():
            raise StaleReview(
                'Settings changed; refresh before saving.'
            )
        if (
            type(config) is not dict
            or any(key in config for key in _TRANSPORT_KEYS)
        ):
            raise ValidationError('Planner settings are invalid.')
        try:
            body = json.dumps(config, allow_nan=False)
        except (TypeError, ValueError, OverflowError):
            raise ValidationError(
                'Planner settings are invalid.'
            ) from None
        if len(body) > _MAX_SETTINGS_BYTES:
            raise ValidationError('Planner settings are too large.')
        if (
            type(manual_apply) is not bool
            or type(pending_reboot) is not bool
        ):
            raise ValidationError('Planner flags are invalid.')
        if pending_reboot and not manual_apply:
            raise ValidationError(
                'Pending recovery requires manual apply.'
            )
        path = self.config_dir / 'planner-inputs.json'
        existing = read_private_json(path)
        merged = validate_input_config(
            {
                **config,
                'ha_url': existing['ha_url'],
                'allow_http': existing['allow_http'],
            }
        )
        if merged['version'] != 3:
            raise ValidationError(
                'A version-3 planner input configuration is required.'
            )
        flags = {
            'manual_apply': manual_apply,
            'pending_reboot': pending_reboot,
        }
        enabling = (
            manual_apply and not self.flags['manual_apply']
        ) or (
            pending_reboot and not self.flags['pending_reboot']
        )
        if enabling and confirm is not True:
            raise ValidationError(
                'Enabling CCU control requires explicit confirmation.'
            )
        if flags != self.flags and self._active_apply() is not None:
            raise ValidationError(
                'An apply job is in progress; settings stay unchanged.'
            )
        if merged != existing:
            _write_state(path, merged)
        if flags != self.flags:
            _write_state(
                self.config_dir / RUNTIME_FILE, flags
            )
            self.flags = flags

    # -- core dispatch ------------------------------------------------------

    def run_cli(self, argv):
        """Run one vendored CLI step; HA reads use the native reader."""
        with self._session_lock:
            if argv[0] != 'prepare-inputs':
                return cli.main(list(argv))
            args = None
            try:
                args = cli._build_parser().parse_args(list(argv))
                return cli._prepare_inputs(
                    args, None, None,
                    native_ha_reader=self.reader,
                )
            except (
                MaxxiError, OSError, KeyError, TypeError,
                ValueError, SystemExit,
            ) as exc:
                prefix = f'{__package__}.'
                locations = []
                for frame, lineno in walk_tb(exc.__traceback__):
                    module = frame.f_globals.get('__name__', '')
                    if module.startswith(prefix):
                        locations.append(f'{module.removeprefix(prefix)}:{lineno}')
                _LOGGER.warning(
                    'Draft input preparation failed (%s; %s)',
                    type(exc).__name__, ' -> '.join(locations[-4:]),
                )
                if args is not None and args.output is not None:
                    try:
                        write_private_json(
                            Path(args.output).with_name('input-error.json'),
                            {
                                'type': type(exc).__name__,
                                'locations': locations[-4:],
                            },
                        )
                    except (MaxxiError, OSError):
                        pass
                return 1

    def _worker_once(self, pending_reboot):
        try:
            return _apply_once(
                self.drafts, self.reviews, self.started,
                config=self.config_dir,
                allow_pending_reboot=pending_reboot,
                make_client=partial(
                    LockedLiveDevice, lock=self._session_lock
                ),
            )
        except (
            MaxxiError, OSError, KeyError, TypeError, ValueError,
        ):
            return 'worker error'

    # -- scheduling ---------------------------------------------------------

    def start(self):
        if self._removers:
            return
        self._removers = [
            async_track_time_interval(
                self.hass, self._record_tick, timedelta(seconds=60)
            ),
            async_track_time_interval(
                self.hass, self._draft_tick, timedelta(seconds=60)
            ),
            async_track_time_interval(
                self.hass, self._worker_tick, timedelta(seconds=2)
            ),
        ]

    async def _serialized(self, name, work):
        if self._stopping:
            return
        lock = self._locks[name]
        if lock.locked():
            return
        async with lock:
            if self._stopping:
                return
            self._busy.add(name)
            try:
                await work()
            finally:
                self._busy.discard(name)

    async def _record_tick(self, _now):
        await self._serialized('record', self._record_once)

    async def _record_once(self):
        code = await self.hass.async_add_executor_job(
            self.run_cli,
            [
                'record', '--allow-live',
                '--api-key-file',
                str(self.config_dir / 'app-client-api-key'),
                '--session-file',
                str(self.config_dir / 'session.json'),
                '--recordings',
                str(self.data_dir / 'recordings.sqlite3'),
                '--samples', '1', '--interval', '60',
            ],
        )
        self.record_outcome = (
            'record ok' if code == 0 else 'record failed'
        )

    async def _draft_tick(self, now):
        await self._serialized(
            'draft', partial(self._draft_once, now)
        )

    async def _draft_once(self, now):
        outcome = await self.hass.async_add_executor_job(
            partial(
                run_due,
                self.config_dir,
                self.data_dir,
                now=now,
                run_cli=self.run_cli,
            )
        )
        if outcome not in _QUIET_DRAFT_OUTCOMES:
            self.last_outcome = f'draft {outcome}'

    async def _worker_tick(self, _now):
        if (
            not self.flags['manual_apply']
            or self.panel_lock.locked()
        ):
            return
        await self._serialized('worker', self._worker_job)

    async def _worker_job(self):
        outcome = await self.hass.async_add_executor_job(
            self._worker_once,
            self.flags['pending_reboot'],
        )
        if outcome != 'idle':
            self.worker_outcome = f'apply {outcome}'

    async def async_unload(self):
        """Stop timers; refuse while executor work is in flight."""
        self._stopping = True
        if (
            self._busy
            or self.panel_lock.locked()
            or any(
                lock.locked() for lock in self._locks.values()
            )
        ):
            self._stopping = False
            return False
        for remove in self._removers:
            remove()
        self._removers = []
        return True
