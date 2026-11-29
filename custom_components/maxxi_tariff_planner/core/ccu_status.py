"""Read-only CCU schedule verification receipt and status panel."""
import argparse
import fcntl
import os
import re
import sys
from datetime import UTC, date, datetime
from html import escape
from pathlib import Path

from .cli import _identity
from .client import ReadOnlyClient
from .dashboard_review import (
    BERLIN,
    _digest,
    _locked,
    _write_state,
    read_review,
    review_status,
)
from .device_apply import recurring_config, slot_tuples
from .errors import MaxxiError, ValidationError
from .load_model import _utc
from .private_io import (
    _check_private_dir,
    _resolve,
    read_private_json,
)
from .session import SessionStore

RECEIPT = 'ccu-verification.json'
KIND = 'maxxi_ccu_verification_v1'
_JOB_FILE = re.compile(r'apply-(\d{4}-\d{2}-\d{2})\.json')


def verify_existing_job(
    drafts,
    reviews,
    target,
    fetch_device,
    *,
    now=lambda: datetime.now(UTC),
):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', target):
        raise ValidationError('Invalid target date.')
    _check_private_dir(reviews)
    job_path = reviews / f'apply-{target}.json'
    draft_path = drafts / f'draft-{target}.json'
    job = read_private_json(job_path)
    draft = read_private_json(draft_path)
    if (
        job.get('kind') != 'maxxi_manual_apply_v1'
        or job.get('target') != target
        or job.get('draft_sha256') != _digest(draft)
        or draft.get('kind') != 'maxxi_daily_draft_v1'
        or _utc(draft['target']['start'])
        .astimezone(BERLIN)
        .date()
        .isoformat()
        != target
    ):
        raise ValidationError(
            'Apply job does not match the archived draft.'
        )
    expected = slot_tuples(job['windows'])
    until = _utc(draft['target']['end'])
    name = draft['report']['battery_source']['device']
    device = fetch_device(name)
    stamp = now()
    mode, slots, pending = recurring_config(
        device, stamp, required_until=until
    )
    if mode != 'time' or pending or slots != expected:
        raise ValidationError(
            'CCU mode, windows or pending state did not match.'
        )
    with (
        _locked(drafts / '.lock', os.O_RDONLY, fcntl.LOCK_SH),
        _locked(
            reviews / '.lock', os.O_CREAT | os.O_RDWR, fcntl.LOCK_EX
        ),
    ):
        if (
            read_private_json(job_path) != job
            or _digest(read_private_json(draft_path))
            != job['draft_sha256']
        ):
            raise ValidationError(
                'Apply job or draft changed during verification.'
            )
        receipt_path = reviews / RECEIPT
        previous = read_review(receipt_path)
        if (
            previous is None
            or _utc(previous['verified_at']) <= stamp
        ):
            _write_state(
                receipt_path,
                {
                    'kind': KIND,
                    'target': target,
                    'verified_at': stamp.isoformat(),
                },
            )
    return stamp


def _jobs(reviews):
    entries = []
    for path in sorted(
        reviews.glob('apply-????-??-??.json'), reverse=True
    ):
        match = _JOB_FILE.fullmatch(path.name)
        if match is None:
            continue
        try:
            date.fromisoformat(match.group(1))
            job = read_review(path)
        except (ValidationError, OSError, ValueError):
            continue
        if (
            type(job) is not dict
            or job.get('kind') != 'maxxi_manual_apply_v1'
            or job.get('target') != match.group(1)
        ):
            continue
        entries.append(job)
    return entries


def _verified(jobs, receipt):
    newest = None
    for job in jobs:
        if job.get('status') != 'applied':
            continue
        try:
            stamp = _utc(job['updated_at'])
        except (ValidationError, KeyError, TypeError, ValueError):
            continue
        if newest is None or stamp > newest[0]:
            newest = (stamp, job['target'])
    if type(receipt) is dict and receipt.get('kind') == KIND:
        try:
            stamp = _utc(receipt['verified_at'])
            target = receipt['target']
            if type(target) is str and re.fullmatch(
                r'[0-9]{4}-[0-9]{2}-[0-9]{2}', target
            ):
                date.fromisoformat(target)
                if newest is None or stamp > newest[0]:
                    newest = (stamp, target)
        except (ValidationError, KeyError, TypeError, ValueError):
            pass
    return newest


def status_panel(reviews):
    jobs = _jobs(reviews)
    try:
        receipt = read_review(reviews / RECEIPT)
    except (ValidationError, OSError):
        receipt = None
    verified = _verified(jobs, receipt)
    parts = [
        '<section class="panel"><h2>CCU status</h2>'
        '<h3>Last Apply attempt</h3>'
    ]
    if not jobs:
        parts.append('<p>No Apply attempts recorded.</p>')
    else:
        attempt = jobs[0]
        try:
            when = _utc(
                attempt.get('updated_at')
                or attempt['requested_at']
            ).astimezone(BERLIN).strftime('%Y-%m-%d %H:%M:%S %Z')
            parts.append(
                f'<p>{escape(attempt["target"])} at '
                f'{escape(when)}</p>'
            )
        except (ValidationError, KeyError, TypeError, ValueError):
            parts.append(f'<p>{escape(attempt["target"])}</p>')
        shown = attempt
        if type(shown.get('status')) is not str:
            shown = {**shown, 'status': 'unknown'}
        parts.append(review_status(shown))
    parts.append('<h3>Last verified CCU schedule</h3>')
    if verified is None:
        parts.append('<p>No successful read-back recorded.</p>')
    else:
        stamp, target = verified
        when = stamp.astimezone(BERLIN).strftime(
            '%Y-%m-%d %H:%M:%S %Z'
        )
        parts.append(
            f'<p>{escape(target)} at {escape(when)}</p>'
        )
    parts.append(
        '<p>Verification is a snapshot, not a live status check.'
        '</p></section>'
    )
    return ''.join(parts)


def _fetch_device(config, name):
    identity = _identity(config / 'app-client-api-key')
    with SessionStore(config / 'session.json', identity) as store:
        token = store.load()
        if not token or (
            store.device_name is not None
            and store.device_name != name
        ):
            raise ValidationError(
                'The saved session does not match the archived '
                'draft device.'
            )
        client = ReadOnlyClient(
            identity, on_session_token=store.save
        )
        client.resume_session(token)
        return client.select_device(name)


def _arg(parser, value):
    try:
        path = _resolve(value)
        _check_private_dir(path)
    except (ValidationError, OSError):
        parser.error('Invalid private directory.')
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog='ccu-status',
        description=(
            'Record one read-only CCU schedule verification for an '
            'existing Apply record.'
        ),
    )
    parser.add_argument(
        '--allow-live',
        action='store_true',
        required=True,
        help='Required explicit opt-in for one live read-only '
        'request.',
    )
    parser.add_argument('--date', required=True, metavar='YYYY-MM-DD')
    for name in ('--data-dir', '--config-dir', '--reviews-dir'):
        parser.add_argument(
            name,
            required=True,
            type=lambda value, p=parser: _arg(p, value),
        )
    args = parser.parse_args(argv)
    drafts = _arg(parser, args.data_dir / 'daily-drafts')
    try:
        stamp = verify_existing_job(
            drafts,
            args.reviews_dir,
            args.date,
            lambda name: _fetch_device(args.config_dir, name),
        )
    except ValidationError as exc:
        print(
            f'Verification failed: {exc}', file=sys.stderr
        )
        return 1
    except (MaxxiError, OSError, KeyError, TypeError, ValueError):
        print('Verification failed.', file=sys.stderr)
        return 1
    print(stamp.isoformat())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
