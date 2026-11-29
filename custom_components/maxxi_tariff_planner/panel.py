"""Admin sidebar panel and the WebSocket bridge to the runtime.

Every filesystem/render action runs in the executor; the websocket
command is admin-only and exposes no credentials, raw API payloads
or filesystem paths.
"""

import re
from datetime import datetime, timedelta
from pathlib import Path

import voluptuous as vol
from homeassistant.components import (
    frontend,
    panel_custom,
    websocket_api,
)
from homeassistant.components.http import StaticPathConfig

from .const import ASSETS_URL, DOMAIN, PANEL_JS_VERSION, WS_ACTIONS, WS_TYPE
from .core.ccu_status import status_panel
from .core.daily_draft import BERLIN
from .core.dashboard import _target_date, render
from .core.dashboard_review import (
    StaleReview,
    auto_preference,
    read_review,
    render_automation,
    review_controls,
    save_review,
    set_auto_preference,
)
from .core.errors import MaxxiError, ValidationError
from .core.private_io import (
    _check_private_dir,
    _resolve,
    read_private_json,
)

_COMPONENT = Path(__file__).parent


async def async_register(hass):
    """Register static assets, the WS command and the sidebar panel.

    Endpoints are registered once per Home Assistant lifecycle;
    the sidebar entry is added on every successful setup.
    """
    state = hass.data.setdefault(DOMAIN, {})
    if not state.get('endpoints_registered'):
        await hass.http.async_register_static_paths(
            [
                StaticPathConfig(
                    f'{ASSETS_URL}/panel.js',
                    str(_COMPONENT / 'panel.js'),
                    False,
                ),
                StaticPathConfig(
                    f'{ASSETS_URL}/dashboard.css',
                    str(_COMPONENT / 'core' / 'dashboard.css'),
                    False,
                ),
            ]
        )
        websocket_api.async_register_command(hass, _handle_panel)
        state['endpoints_registered'] = True
    await panel_custom.async_register_panel(
        hass,
        webcomponent_name='maxxi-tariff-planner-panel',
        frontend_url_path='maxxi-tariff-planner',
        sidebar_title='MaxxiCharge',
        sidebar_icon='mdi:battery-clock',
        module_url=f'{ASSETS_URL}/panel.js?v={PANEL_JS_VERSION}',
        require_admin=True,
    )


def async_remove(hass):
    frontend.async_remove_panel(hass, 'maxxi-tariff-planner')


_ATTEMPT_LIMIT = 10
_ATTEMPT_DIR = re.compile(
    r'([0-9]{4}-[0-9]{2}-[0-9]{2})-(6[1-9]|[78][0-9]|9[01])'
)
_ATTEMPT_OUTCOMES = {
    'draft_available': ('Draft created', ''),
    'forecast_failed': ('No draft', 'Load forecast failed.'),
    'forecast_unavailable': ('No draft', 'Load forecast was unavailable.'),
    'inputs_unavailable': ('No draft', ''),
    'simulation_failed': ('No draft', 'Schedule simulation failed.'),
    'simulation_unavailable': ('No draft', 'No schedule could be simulated.'),
    'inputs_not_ready': ('No draft', 'Simulation inputs were incomplete.'),
    'pre_midnight_schedule_unavailable': (
        'No draft', 'The schedule before midnight could not be modeled.'
    ),
    'end_soc_target_unreachable': (
        'No draft', 'The end-of-day charge target could not be reached.'
    ),
    'local_setup_or_input_error': (
        'No draft', 'A local setup or input check failed.'
    ),
}


def _input_failure_reason(path):
    try:
        report = read_private_json(path / 'inputs.json')
    except (MaxxiError, OSError):
        report = None
    if isinstance(report, dict):
        gaps = report.get('missing_quarters')
        if isinstance(gaps, list) and gaps:
            prices = solar = 0
            for gap in gaps:
                sources = gap.get('sources') if isinstance(gap, dict) else None
                if isinstance(sources, list):
                    prices += 'price' in sources
                    solar += 'pv' in sources
            if prices or solar:
                return (
                    f'Missing 15-minute intervals: '
                    f'price {prices}, solar {solar}.'
                )
        return 'An input report was written, but the inputs were not ready.'
    try:
        error = read_private_json(path / 'input-error.json')
    except (MaxxiError, OSError):
        error = None
    if isinstance(error, dict):
        kind = error.get('type')
        locations = error.get('locations')
        if (
            isinstance(kind, str)
            and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', kind)
            and isinstance(locations, list) and 1 <= len(locations) <= 4
            and all(
                isinstance(location, str)
                and re.fullmatch(
                    r'[a-z_][a-z0-9_.]{0,63}:[1-9][0-9]{0,5}', location
                )
                for location in locations
            )
        ):
            return (
                f'Input preparation stopped: {kind} '
                f'({" -> ".join(locations)}).'
            )
    return 'No input report was written; no diagnostic was saved for this attempt.'


def _recent_attempts(drafts):
    """Read completed attempts newest first without exposing raw data."""
    try:
        drafts = _resolve(drafts)
        _check_private_dir(drafts)
        paths = sorted(drafts.iterdir(), reverse=True)
    except (MaxxiError, OSError):
        return []
    attempts = []
    for path in paths:
        match = _ATTEMPT_DIR.fullmatch(path.name)
        if match is None:
            continue
        target, quarter = match.groups()
        try:
            _check_private_dir(_resolve(path))
            document = read_private_json(path / 'status.json')
            if not isinstance(document, dict):
                continue
            stamp = datetime.fromisoformat(document['attempted_at'])
            if stamp.utcoffset() is None:
                continue
            local = stamp.astimezone(BERLIN)
            if (
                (local.date() + timedelta(days=1)).isoformat() != target
                or (local.hour * 60 + local.minute) // 15 != int(quarter)
            ):
                continue
        except (
            MaxxiError, OSError, KeyError, TypeError,
            ValueError, OverflowError,
        ):
            continue
        status = document.get('status')
        outcome, reason = (
            _ATTEMPT_OUTCOMES.get(status, ('Unknown outcome', ''))
            if isinstance(status, str) else ('Unknown outcome', '')
        )
        if status == 'inputs_unavailable':
            reason = _input_failure_reason(path)
        attempts.append({
            'attempted_at': local.strftime('%Y-%m-%d %H:%M:%S %Z'),
            'target': target,
            'outcome': outcome,
            'reason': reason,
        })
        if len(attempts) == _ATTEMPT_LIMIT:
            break
    return attempts


def _read(runtime):
    drafts, reviews = runtime.drafts, runtime.reviews
    target = _target_date()
    draft_path = drafts / f'draft-{target}.json'
    draft = (
        read_private_json(draft_path)
        if draft_path.exists() else None
    )
    enabled = runtime.flags['manual_apply']
    controls = ''
    if draft is not None:
        controls = review_controls(
            draft,
            read_review(reviews / f'review-{target}.json'),
            runtime.password,
            job=read_review(reviews / f'apply-{target}.json'),
            apply_enabled=enabled,
        )
    html = render(
        draft,
        controls=controls,
        automation=render_automation(
            auto_preference(reviews), runtime.password, enabled
        ),
        ccu_status=status_panel(reviews),
        manual_apply=enabled,
    ).decode('utf-8')
    return {
        'html': html,
        'target': target,
        'settings': runtime.settings_document(),
        'revision': runtime.revision(),
        'manual_apply': enabled,
        'pending_reboot': runtime.flags['pending_reboot'],
        'status': runtime.last_outcome,
        'record_status': runtime.record_outcome,
        'worker_status': runtime.worker_outcome,
        'recent_attempts': _recent_attempts(drafts),
    }


def _dispatch(runtime, msg):
    """Executor: run one validated panel action and re-read state."""
    action = msg['action']
    if action == 'read':
        return _read(runtime)
    if action == 'settings':
        runtime.save_settings(
            msg.get('config'),
            msg.get('manual_apply'),
            msg.get('pending_reboot'),
            msg.get('confirm') is True,
            msg.get('revision'),
        )
        return _read(runtime)
    if action == 'auto':
        if not runtime.flags['manual_apply']:
            raise ValidationError('Manual apply is disabled.')
        set_auto_preference(
            runtime.reviews,
            runtime.password,
            msg.get('token') or '',
            bool(msg.get('enable')),
        )
        return _read(runtime)
    if msg.get('target') != _target_date():
        raise StaleReview('The planner rolled over; refresh the panel.')
    save_review(
        runtime.drafts,
        runtime.reviews,
        msg['target'],
        runtime.password,
        msg.get('token') or '',
        action,
        msg.get('windows') or '',
        apply_enabled=runtime.flags['manual_apply'],
    )
    return _read(runtime)


@websocket_api.websocket_command(
    {
        vol.Required('type'): WS_TYPE,
        vol.Required('action'): vol.In(sorted(WS_ACTIONS)),
        vol.Optional('target'): str,
        vol.Optional('token'): str,
        vol.Optional('windows'): str,
        vol.Optional('enable'): bool,
        vol.Optional('revision'): str,
        vol.Optional('config'): dict,
        vol.Optional('manual_apply'): bool,
        vol.Optional('pending_reboot'): bool,
        vol.Optional('confirm'): bool,
    }
)
@websocket_api.async_response
async def _handle_panel(hass, connection, msg):
    if not connection.user.is_admin:
        connection.send_error(
            msg['id'], 'unauthorized', 'Admin access is required.'
        )
        return
    runtime = hass.data.get(DOMAIN, {}).get('runtime')
    if runtime is None:
        connection.send_error(
            msg['id'], 'unavailable', 'The planner is not running.'
        )
        return
    async with runtime.panel_lock:
        if hass.data.get(DOMAIN, {}).get('runtime') is not runtime:
            connection.send_error(
                msg['id'], 'unavailable',
                'The planner is reloading; refresh the panel.',
            )
            return
        if msg['action'] == 'settings' and 'worker' in runtime._busy:
            flags_change = (
                msg.get('manual_apply') != runtime.flags['manual_apply']
                or msg.get('pending_reboot')
                != runtime.flags['pending_reboot']
            )
            if flags_change:
                connection.send_error(
                    msg['id'], 'rejected',
                    'An apply job is in progress; '
                    'settings stay unchanged.',
                )
                return
        try:
            result = await hass.async_add_executor_job(
                _dispatch, runtime, msg
            )
        except StaleReview:
            connection.send_error(
                msg['id'], 'stale_review',
                'State changed; refresh the panel and retry.',
            )
            return
        except (MaxxiError, ValidationError):
            connection.send_error(
                msg['id'], 'rejected',
                'The panel action was rejected.',
            )
            return
        except (OSError, KeyError, TypeError, ValueError):
            connection.send_error(
                msg['id'], 'unavailable',
                'Planner data is unavailable.',
            )
            return
    connection.send_result(msg['id'], result)
