"""Isolated opt-in worker; executes reviewed manual apply jobs."""
import argparse
import fcntl
import os
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .cache import validate_device_name
from .cli import _identity
from .dashboard_review import (
    ACTIVE_APPLY,
    APPLY_STATUS,
    BERLIN,
    _digest,
    _locked,
    _write_state,
    auto_authorized,
    auto_cutoff,
    edit_schedule,
    queue_scheduled_apply,
    read_review,
)
from .device_apply import (
    ManualV2Client,
    apply_and_verify,
    preflight,
    recurring_config,
    slot_tuples,
)
from .errors import MaxxiError, ValidationError
from .load_model import _utc
from .private_io import (
    _check_private_dir,
    _resolve,
    read_private_json,
    write_private_json,
)
from .session import SessionStore

APPLY_WINDOW = timedelta(seconds=90)
PENDING_RECOVERY_DELAY = timedelta(minutes=15)
PENDING_RECOVERY_FRESH = timedelta(minutes=5)


class LiveDevice:
    def __init__(self, config, name):
        self.config, self.name = config, name
        self.identity = _identity(config / 'app-client-api-key')
        self.last = None

    @contextmanager
    def _fresh(self):
        with SessionStore(
            self.config / 'session.json', self.identity
        ) as store:
            token = store.load()
            if not token or (
                store.device_name is not None
                and store.device_name != self.name
            ):
                raise ValidationError(
                    'The saved session does not match the reviewed '
                    'device.'
                )
            client = ManualV2Client(
                self.identity, on_session_token=store.save
            )
            client.resume_session(token)
            yield client, client.select_device(self.name)

    def get_user(self):
        with self._fresh() as (_, device):
            self.last = device

    def select_device(self, name):
        if name != self.name or self.last is None:
            raise ValidationError('No matching control device.')
        return self.last

    def set_time_plan(self, device, slots, now):
        with self._fresh() as (client, current):
            if current != device:
                raise ValidationError(
                    'The device changed before submission.'
                )
            client.set_time_plan(current, slots, now)

    def reboot(self):
        with self._fresh() as (client, current):
            if current != self.last:
                raise ValidationError(
                    'The device changed before reboot.'
                )
            client.reboot()

    def reboot_if_pending(self, claim, now):
        with self._fresh() as (client, current):
            _, _, pending = recurring_config(current, now())
            if not pending:
                return False
            claim()
            client.reboot()
            return True


def _run_job(
    drafts, reviews, job_path, target, tomorrow, started, *,
    now, make_client, config, verify,
):
    job = read_private_json(job_path)
    status = job.get('status')
    if (
        status in APPLY_STATUS
        and status not in ACTIVE_APPLY
        and job.get('kind') == 'maxxi_manual_apply_v1'
        and job.get('target') == target
    ):
        return None  # Terminal: leave the record untouched.

    def mark(value):
        nonlocal job
        job = {
            **job, 'status': value,
            'updated_at': now().isoformat(),
        }
        _write_state(job_path, job)
        return f'apply-{target}: {value}'

    if (
        job.get('kind') != 'maxxi_manual_apply_v1'
        or job.get('target') != target
        or status not in APPLY_STATUS
    ):
        return mark('interrupted')
    if status in ('confirming', 'rebooting'):
        return mark('interrupted')
    try:
        requested = _utc(job.get('requested_at'))
    except (MaxxiError, TypeError, ValueError):
        return mark('interrupted')
    if (
        requested < started
        or not timedelta(0) <= now() - requested <= APPLY_WINDOW
        or target != tomorrow
    ):
        return mark('interrupted')
    is_auto = job.get('source') == 'auto'
    cutoff = auto_cutoff(requested) if is_auto else None
    if is_auto and not (
        cutoff <= requested < cutoff + timedelta(minutes=1)
    ):
        return mark('interrupted')
    draft_path = drafts / f'draft-{target}.json'
    try:
        with (
            _locked(
                drafts / '.lock', os.O_RDONLY, fcntl.LOCK_SH
            ),
            _locked(
                reviews / '.lock',
                os.O_CREAT | os.O_RDWR,
                fcntl.LOCK_EX,
            ),
        ):
            draft = read_private_json(draft_path)
            review = read_review(
                reviews / f'review-{target}.json'
            )
            if (
                draft.get('kind') != 'maxxi_daily_draft_v1'
                or draft.get('device_commands_generated')
                is not False
                or _digest(draft) != job['draft_sha256']
                or _digest(review) != job['review_sha256']
                or edit_schedule(
                    draft, job['windows']
                )['windows'] != job['windows']
            ):
                raise ValidationError(
                    'The reviewed draft changed before apply.'
                )
            if is_auto and not auto_authorized(reviews, cutoff):
                raise ValidationError(
                    'Auto-apply is no longer authorized.'
                )
            name = validate_device_name(
                draft['report']['battery_source']['device']
            )
            client = make_client(config, name)
            client.get_user()
            device = client.select_device(name)
            slots = slot_tuples(job['windows'])
            observed = preflight(
                device, draft, slots, now(),
                allow_active_replacement=is_auto,
            )
    except (MaxxiError, OSError, KeyError, TypeError, ValueError):
        return mark('rejected')

    def set_status(value):
        mark(value)

    def guarded_write(current, plan, timestamp):
        review_lock = (
            _locked(
                reviews / '.lock',
                os.O_CREAT | os.O_RDWR,
                fcntl.LOCK_EX,
            )
            if is_auto else nullcontext()
        )
        with (
            _locked(
                drafts / '.lock', os.O_RDONLY, fcntl.LOCK_SH
            ),
            review_lock,
        ):
            if is_auto and not auto_authorized(reviews, cutoff):
                raise ValidationError(
                    'Auto-apply is no longer authorized.'
                )
            if (
                _digest(read_private_json(draft_path))
                != job['draft_sha256']
            ):
                raise ValidationError(
                    'Draft changed before write.'
                )
            submitted_at = now()
            preflight(
                current, draft, plan, submitted_at,
                allow_active_replacement=is_auto,
            )
            client.set_time_plan(current, plan, submitted_at)

    try:
        result = verify(
            client, device, slots, observed, set_status,
            write=guarded_write, now=now,
            required_until=_utc(draft['target']['end']),
            allow_reboot=job.get('source') != 'auto',
        )
    except (MaxxiError, OSError, KeyError, TypeError, ValueError):
        result = 'unconfirmed'
    if result not in APPLY_STATUS or result in ACTIVE_APPLY:
        result = 'unconfirmed'
    return mark(result)


def _pending_evidence(drafts, target, stamp):
    local = stamp.astimezone(BERLIN)
    quarter = (local.hour * 60 + local.minute) // 15
    evidence = []
    for slot in range(quarter, max(60, quarter - 3), -1):
        attempt = drafts / f'{target}-{slot:02d}'
        if not attempt.exists() and slot == quarter:
            continue
        status_path = attempt / 'status.json'
        if not status_path.is_file():
            break
        status = read_private_json(status_path)
        if status.get('status') != 'pre_midnight_schedule_unavailable':
            break
        inputs = read_private_json(attempt / 'inputs.json')
        reference = inputs.get('daily_draft_bridge_reference', {})
        if (
            inputs.get('status') != 'ready'
            or reference.get('status') != 'unavailable'
            or reference.get('reason') != 'pending_device_configuration'
        ):
            break
        start = _utc(status.get('attempted_at')).astimezone(BERLIN)
        observed = _utc(inputs['sources']['ha_received_at'])
        name = validate_device_name(
            inputs['sources']['battery']['device']
        )
        if (
            start.date() != local.date()
            or (start.hour * 60 + start.minute) // 15 != slot
            or not start <= observed <= stamp
            or (
                evidence
                and (
                    name != evidence[0][2]
                    or observed >= evidence[-1][1]
                )
            )
        ):
            break
        evidence.append((slot, observed, name))
    if (
        len(evidence) < 2
        or stamp - evidence[-1][1] <= PENDING_RECOVERY_DELAY
        or stamp - evidence[0][1] > PENDING_RECOVERY_FRESH
    ):
        return None
    return evidence[0][0], evidence[0][2]


def _recover_pending(drafts, reviews, config, now, make_client):
    stamp = now()
    local = stamp.astimezone(BERLIN)
    if not 915 <= local.hour * 60 + local.minute < 1380:
        return None
    target = (local.date() + timedelta(days=1)).isoformat()
    claim_path = reviews / f'pending-reboot-{target}.json'
    if claim_path.exists() or not (drafts / '.lock').is_file():
        return None
    try:
        with (
            _locked(drafts / '.lock', os.O_RDONLY, fcntl.LOCK_SH),
            _locked(
                reviews / '.lock',
                os.O_CREAT | os.O_RDWR,
                fcntl.LOCK_EX,
            ),
        ):
            if (
                claim_path.exists()
                or (drafts / f'draft-{target}.json').exists()
                or (reviews / f'review-{target}.json').exists()
                or (reviews / f'apply-{target}.json').exists()
            ):
                return None
            evidence = _pending_evidence(drafts, target, stamp)
            if evidence is None:
                return None
            slot, name = evidence
            checked = reviews / (
                f'pending-check-{target}-{slot:02d}.json'
            )
            if checked.exists():
                return None
            write_private_json(
                checked, {'checked_at': stamp.isoformat()}
            )

            def claim():
                checked_at = now()
                berlin = checked_at.astimezone(BERLIN)
                if (
                    berlin.date() != local.date()
                    or berlin.hour >= 23
                ):
                    raise ValidationError(
                        'Pending recovery window closed.'
                    )
                write_private_json(
                    claim_path,
                    {'attempted_at': checked_at.isoformat()},
                )

            try:
                sent = make_client(
                    config, name
                ).reboot_if_pending(claim, now)
            except (MaxxiError, OSError):
                return (
                    'pending recovery: reboot unconfirmed'
                    if claim_path.exists()
                    else 'pending recovery: live check unavailable'
                )
            return (
                'pending recovery: reboot sent; '
                'waiting for planner retry'
                if sent
                else 'pending recovery: CCU already clear'
            )
    except BlockingIOError:
        return None


def run_once(
    drafts, reviews, started, *,
    now=lambda: datetime.now(UTC),
    make_client=LiveDevice,
    config=Path('/private/config'),
    verify=apply_and_verify,
    allow_pending_reboot=False,
):
    today = now().astimezone(BERLIN).date()
    tomorrow = today + timedelta(days=1)
    for target_date in (today, tomorrow):
        target = target_date.isoformat()
        job_path = reviews / f'apply-{target}.json'
        if not job_path.exists():
            continue
        outcome = _run_job(
            drafts, reviews, job_path, target,
            tomorrow.isoformat(), started,
            now=now, make_client=make_client, config=config,
            verify=verify,
        )
        if outcome is not None:
            return outcome
    queued = queue_scheduled_apply(
        drafts, reviews, started, now()
    )
    if queued:
        return f'apply-{queued}: auto_queued'
    if allow_pending_reboot:
        return (
            _recover_pending(
                drafts, reviews, config, now, make_client
            ) or 'idle'
        )
    return 'idle'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--allow-manual-apply', action='store_true', required=True
    )
    parser.add_argument(
        '--allow-pending-reboot', action='store_true'
    )
    parser.add_argument('--config-dir', required=True, type=Path)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--reviews-dir', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        config = _resolve(args.config_dir)
        drafts = _resolve(args.data_dir) / 'daily-drafts'
        reviews = _resolve(args.reviews_dir)
        _check_private_dir(config)
        _check_private_dir(drafts)
        _check_private_dir(reviews)
    except (MaxxiError, OSError):
        parser.exit(1, 'Private apply worker setup is invalid.\n')
    fd = os.open(
        reviews / '.apply-worker.lock',
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        parser.exit(1, 'Another apply worker is already running.\n')
    started = datetime.now(UTC)
    last = None
    while True:
        try:
            outcome = run_once(
                drafts, reviews, started, config=config,
                allow_pending_reboot=args.allow_pending_reboot,
            )
        except (
            MaxxiError, OSError, KeyError, TypeError, ValueError
        ) as error:
            outcome = f'apply worker error: {type(error).__name__}'
        if outcome != last:
            print(outcome)
            last = outcome
        time.sleep(2)


if __name__ == '__main__':
    raise SystemExit(main())
