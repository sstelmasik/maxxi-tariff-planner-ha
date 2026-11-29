"""Saved private draft review decisions; CCU writes stay disabled."""
import fcntl
import hashlib
import hmac
import json
import os
import re
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from .dry_run import _simulate
from .errors import ValidationError
from .load_model import _utc
from .private_io import (
    _check_private_dir,
    read_private_json,
    write_private_json,
)
from .review import _review_slots

BERLIN = ZoneInfo('Europe/Berlin')
AUTO_APPLY_TIME = '23:48'
MAX_FORM_BYTES = 8192
WINDOW = re.compile(
    r'(charge|hold) ((?:[01][0-9]|2[0-3]):(?:00|15|30|45))-'
    r'((?:[01][0-9]|2[0-3]):(?:00|15|30|45)|24:00)'
)


class StaleReview(ValidationError):
    pass


APPLY_STATUS = {
    'queued': 'Apply queued.',
    'confirming': 'Waiting for CCU confirmation.',
    'rebooting': 'Reboot requested; checking the schedule for '
    'another five minutes.',
    'applied': 'Applied: schedule confirmed by read-back.',
    'manual_reboot_required': 'Apply Error: Schedule not applied - '
    'manual reboot required!',
    'unconfirmed': 'Apply Error: Schedule not confirmed; no reboot '
    'was sent.',
    'rejected': 'Apply Error: The CCU rejected the request or '
    'preflight checks failed.',
    'conflict': 'Apply Error: Conflicting CCU configuration; no '
    'further commands sent.',
    'interrupted': 'Apply interrupted; the CCU state is '
    'unconfirmed.',
}
ACTIVE_APPLY = {'queued', 'confirming', 'rebooting'}
AUTO_APPLY_KIND = 'maxxi_auto_apply_v1'


def _digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(',', ':'),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def review_token(password, draft, state, job=None):
    return hmac.new(
        password,
        b'maxxi-draft-review-v1:'
        + _digest([draft, state, job]).encode(),
        'sha256',
    ).hexdigest()


def _rows(draft):
    report = draft['report']
    if not {
        'no_hold_periods', 'end_soc_target', 'battery_options'
    } <= report.keys():
        raise ValidationError(
            'Editing requires a draft with current planning '
            'constraints.'
        )
    slots = _review_slots(report)
    if draft['target']['timezone'] != 'Europe/Berlin':
        raise ValidationError('Unsupported draft timezone.')
    start, end = _utc(draft['target']['start']), _utc(
        draft['target']['end']
    )
    if (
        slots[0][0] != start or slots[-1][1] != end
        or len(slots) != 96
        or start.astimezone(BERLIN).strftime('%H:%M') != '00:00'
        or end.astimezone(BERLIN).strftime('%H:%M') != '00:00'
        or len(
            {
                t.astimezone(BERLIN).utcoffset()
                for slot in slots for t in slot[:2]
            }
        ) != 1
    ):
        raise ValidationError(
            'Editing requires a complete day with no clock change.'
        )
    return report['slots']


def _wall(index):
    return f'{index // 4:02d}:{(index % 4) * 15:02d}'


def _format_modes(modes):
    result = []
    first = 0
    for stop in range(1, len(modes) + 1):
        if stop < len(modes) and modes[stop] == modes[first]:
            continue
        if modes[first] in ('charge', 'hold'):
            result.append(
                f'{modes[first]} {_wall(first)}-{_wall(stop)}'
            )
        first = stop
    return '\n'.join(result)


def draft_windows(draft):
    return _format_modes([row['mode'] for row in _rows(draft)])


def edit_schedule(draft, text):
    rows = _rows(draft)
    report = draft['report']
    periods = report['no_hold_periods']
    target = report['end_soc_target']['energy_kwh']
    modes = ['self_consumption'] * 96
    for line in filter(
        None, (line.strip() for line in text.splitlines())
    ):
        match = WINDOW.fullmatch(line)
        if not match or match[2] >= match[3]:
            raise ValidationError(
                'Use one charge or hold HH:MM-HH:MM window per line.'
            )
        for i in range(96):
            stamp = _wall(i)
            if match[2] <= stamp < match[3]:
                if modes[i] != 'self_consumption':
                    raise ValidationError('Schedule windows overlap.')
                if any(
                    p[:5] <= stamp < p[6:] for p in periods
                ):
                    raise ValidationError(
                        'The edit overlaps a protected '
                        'self-consumption window.'
                    )
                modes[i] = match[1]
    totals = _simulate(
        rows,
        report['battery_options'],
        propose=False,
        forced_modes=modes,
    )['totals']
    if totals['ending_battery_kwh'] + 1e-9 < target:
        raise ValidationError(
            'The edit does not meet the minimum ending SOC.'
        )
    return {
        'windows': _format_modes(modes),
        'cost_eur': totals['cost_eur'],
        'ending_battery_kwh': totals['ending_battery_kwh'],
    }


def read_review(path):
    return read_private_json(path) if path.exists() else None


@contextmanager
def _locked(path, flags, lock):
    fd = os.open(path, flags | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, lock | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _write_state(path, state):
    with TemporaryDirectory(dir=path.parent, prefix='.review-') as work:
        staged = write_private_json(
            Path(work) / 'review.json', state
        )
        os.replace(staged, path)


def auto_preference(reviews):
    state = read_review(reviews / 'auto-apply.json')
    if state is not None and (
        state.get('kind') != AUTO_APPLY_KIND
        or type(state.get('enabled')) is not bool
    ):
        raise ValidationError('Invalid auto-apply preference.')
    return state


def set_auto_preference(reviews, password, token, enabled):
    _check_private_dir(reviews)
    with _locked(
        reviews / '.lock',
        os.O_CREAT | os.O_RDWR,
        fcntl.LOCK_EX,
    ):
        previous = auto_preference(reviews)
        if (
            not token.isascii()
            or not hmac.compare_digest(
                review_token(password, None, previous), token
            )
        ):
            raise StaleReview('Auto-apply preference changed.')
        _write_state(reviews / 'auto-apply.json', {
            'kind': AUTO_APPLY_KIND,
            'enabled': enabled,
            'changed_at': datetime.now(UTC).isoformat(),
        })


def auto_authorized(reviews, cutoff):
    preference = auto_preference(reviews)
    return bool(
        preference and preference['enabled']
        and _utc(preference['changed_at']) < cutoff
    )


def make_apply_job(
    target, draft, previous, windows, now, *, source='manual'
):
    return {
        'kind': 'maxxi_manual_apply_v1',
        'target': target,
        'draft_sha256': _digest(draft),
        'review_sha256': _digest(previous),
        'windows': windows,
        'requested_at': now.isoformat(),
        'status': 'queued',
        'source': source,
    }


def auto_cutoff(now):
    return now.astimezone(BERLIN).replace(
        hour=23, minute=48, second=0, microsecond=0
    )


def queue_scheduled_apply(drafts, reviews, started, now):
    local = now.astimezone(BERLIN)
    cutoff = auto_cutoff(now)
    if (
        not cutoff <= local < cutoff + timedelta(minutes=1)
        or started > cutoff
    ):
        return None
    if not (drafts / '.lock').is_file():
        return None
    target = (local.date() + timedelta(days=1)).isoformat()
    try:
        with (
            _locked(drafts / '.lock', os.O_RDONLY, fcntl.LOCK_SH),
            _locked(
                reviews / '.lock',
                os.O_CREAT | os.O_RDWR,
                fcntl.LOCK_EX,
            ),
        ):
            if not auto_authorized(reviews, cutoff):
                return None
            job_path = reviews / f'apply-{target}.json'
            if (
                job_path.exists()
                or (reviews / f'review-{target}.json').exists()
            ):
                return None
            draft_path = drafts / f'draft-{target}.json'
            if not draft_path.is_file():
                return None
            draft = read_private_json(draft_path)
            if (
                draft.get('kind') != 'maxxi_daily_draft_v1'
                or draft.get('device_commands_generated')
                is not False
            ):
                raise ValidationError(
                    'Auto-apply requires a read-only draft.'
                )
            if (
                _utc(draft['target']['start'])
                .astimezone(BERLIN).date().isoformat() != target
            ):
                return None
            generated = _utc(draft['generated_at'])
            if (
                generated > now
                or generated.astimezone(BERLIN).date()
                != local.date()
            ):
                return None
            windows = edit_schedule(
                draft, draft_windows(draft)
            )['windows']
            write_private_json(
                job_path,
                make_apply_job(
                    target, draft, None, windows, now,
                    source='auto',
                ),
            )
            return target
    except BlockingIOError:
        return None


def save_review(
    drafts, reviews, target, password, token, action, windows,
    *, apply_enabled=False,
):
    if not re.fullmatch(
        r'[0-9]{4}-[0-9]{2}-[0-9]{2}', target
    ):
        raise ValidationError('Invalid review date.')
    allowed = ('edit', 'skip', 'apply') if apply_enabled else (
        'edit', 'skip'
    )
    if action not in allowed:
        raise ValidationError('Unsupported review action.')
    _check_private_dir(reviews)
    with (
        _locked(drafts / '.lock', os.O_RDONLY, fcntl.LOCK_SH),
        _locked(
            reviews / '.lock',
            os.O_CREAT | os.O_RDWR,
            fcntl.LOCK_EX,
        ),
    ):
        draft = read_private_json(drafts / f'draft-{target}.json')
        path = reviews / f'review-{target}.json'
        previous = read_review(path)
        job = read_review(reviews / f'apply-{target}.json')
        if (
            not token.isascii()
            or not hmac.compare_digest(
                review_token(password, draft, previous, job), token
            )
        ):
            raise StaleReview(
                'Review changed. Refresh the page before submitting.'
            )
        if job is not None:
            raise StaleReview(
                'An apply job already exists. Refresh the page '
                'before submitting.'
            )
        if action == 'apply':
            if previous is not None and (
                previous['decision'] == 'skipped'
                or previous['draft_sha256'] != _digest(draft)
            ):
                raise ValidationError(
                    'Apply requires the current draft or a saved '
                    'current edit.'
                )
            selected = (
                previous['edit']['windows']
                if previous and previous['edit']
                else draft_windows(draft)
            )
            edit = edit_schedule(draft, selected)
            job = make_apply_job(
                target, draft, previous, edit['windows'],
                datetime.now(UTC),
            )
            write_private_json(
                reviews / f'apply-{target}.json', job
            )
            return job
        state = {
            'kind': 'maxxi_dashboard_review_v1',
            'target': target,
            'draft_sha256': _digest(draft),
            'decision': 'edited' if action == 'edit' else 'skipped',
            'recorded_at': datetime.now(UTC).isoformat(),
            'auto_apply_eligible': False,
            'edit': (
                edit_schedule(draft, windows)
                if action == 'edit' else None
            ),
        }
        _write_state(path, state)
        return state


def review_status(job):
    if job is None:
        return ''
    text = APPLY_STATUS.get(job.get('status'), 'Apply status unknown.')
    badge = (
        '<span class="badge auto">Auto-apply</span> '
        if job.get('source') == 'auto' else ''
    )
    result = f'<p>{badge}{escape(text)}</p>'
    if job.get('status') in ACTIVE_APPLY:
        minutes = 15 if job.get('source') == 'auto' else 20
        result += (
            f'<p>Apply checks can take up to {minutes} minutes; '
            'refresh for status.</p>'
        )
    return result


def render_automation(preference, password, enabled):
    if not enabled:
        return (
            '<section class="panel automation"><h2>Auto-apply</h2>'
            '<p><label><input type="checkbox" disabled> Enable '
            'auto-apply</label></p>'
            '<p>Auto-apply is off by default and requires the '
            'opt-in apply worker.</p></section>'
        )
    token = review_token(password, None, preference)
    checked = preference is not None and preference['enabled']
    return (
        '<section class="panel automation"><h2>Auto-apply</h2>'
        '<form method="post" action="/">'
        f'<input type="hidden" name="token" value="{token}">'
        '<label><input type="checkbox" name="auto" value="on"'
        f"{' checked' if checked else ''}> Enable auto-apply"
        '</label> '
        '<button name="action" value="auto">Save preference</button>'
        '</form>'
        '<p>Default off. When enabled, only an untouched draft is '
        f'queued for apply at the next {AUTO_APPLY_TIME} '
        'Europe/Berlin; saving '
        'an edit or skipping first preserves the existing CCU '
        'schedule.</p></section>'
    )


def review_controls(
    draft, state, password, *, job=None, apply_enabled=False
):
    token = review_token(password, draft, state, job)
    if state is None:
        status = '<p>Not reviewed. Nothing sent to the CCU.</p>' if job is None else ''
    else:
        decision = (
            'Edited' if state['decision'] == 'edited' else 'Skipped'
        )
        status = f'<p>{decision}.</p>'
        if state['draft_sha256'] != _digest(draft):
            status += (
                '<p>The planner draft changed since this decision. '
                'Review the new draft before editing.</p>'
            )
        if state['edit'] is not None:
            edit = state['edit']
            status += (
                f"<pre>{escape(edit['windows'])}</pre>"
                f"<p>Saved edit: {edit['cost_eur']:.3f} EUR; "
                f"{edit['ending_battery_kwh']:.3f} kWh ending "
                f"battery.</p>"
            )
    if job is not None:
        return status + (
            '<p>This draft already has an Apply attempt. '
            'See CCU status.</p>'
        )
    try:
        windows = draft_windows(draft)
        if (
            state and state['edit']
            and state['draft_sha256'] == _digest(draft)
        ):
            windows = state['edit']['windows']
        editable = True
    except ValidationError:
        editable = False
        editor = '<p>Editing is unavailable for this draft.</p>'
    else:
        editor = (
            '<details class="editor"><summary>Edit schedule</summary>'
            '<label>Schedule (one charge or hold HH:MM-HH:MM per '
            'line)<textarea name="windows" rows="10" cols="42">'
            f'{escape(windows)}</textarea></label>'
            '<button name="action" value="edit">Save edit</button>'
            '</details>'
        )
    current = state is None or (
        state['draft_sha256'] == _digest(draft)
        and state['decision'] != 'skipped'
    )
    current_edit = (
        editable and state is not None
        and state['edit'] is not None
        and state['draft_sha256'] == _digest(draft)
        and state['decision'] == 'edited'
    )
    if apply_enabled and editable and current:
        label = (
            'Apply saved edit to CCU' if current_edit
            else 'Apply to CCU'
        )
        apply_button = (
            '<button class="primary" name="action" value="apply">'
            f'{escape(label)}</button> '
        )
    else:
        apply_button = '<button disabled>Apply to CCU</button> '
    instruction = (
        '<p>Save any edits before applying. The saved schedule '
        'repeats daily until replaced.</p>'
        if apply_enabled
        else '<p>CCU windows repeat daily until replaced.</p>'
    )
    disabled_note = (
        '' if apply_enabled
        else '<p><label><input type="checkbox" disabled> '
        f'Auto-apply at {AUTO_APPLY_TIME} Europe/Berlin'
        '</label></p>'
        '<p>CCU writes are disabled pending original V2 '
        'verification.</p>'
    )
    return (
        status
        + instruction
        + '<form method="post" action="/">'
        f'<input type="hidden" name="token" value="{token}">'
        + editor
        + '<div class="actions">'
        '<button name="action" value="skip">Skip</button> '
        + apply_button
        + '</div></form>'
        + disabled_note
    )
