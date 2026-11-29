"""Offline regeneration of a published daily draft; no network."""

import argparse
import fcntl
import os
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .daily_draft import BERLIN
from .dry_run import (
    DEFAULT_END_SOC_TARGET_PERCENT,
    DEFAULT_NO_HOLD_PERIODS,
    build_dry_run,
    validate_no_hold_periods,
)
from .errors import MaxxiError, ValidationError
from .planning_inputs import validate_input_config
from .load_model import _utc
from .private_io import (
    _check_private_dir,
    _resolve,
    read_private_json,
    write_private_json,
)

METHOD = 'bounded_whole_day_search_with_legacy_fallback'


def regenerate(data, target_date, *, config=None):
    data = _resolve(data)
    _check_private_dir(data)
    archive = _resolve(data / 'daily-drafts')
    _check_private_dir(archive)
    published = archive / f'draft-{target_date.isoformat()}.json'
    fd = os.open(
        archive / '.lock',
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        old = read_private_json(published)
        if (
            old['kind'] != 'maxxi_daily_draft_v1'
            or old['device_commands_generated'] is not False
        ):
            raise ValidationError('Not a read-only daily draft.')
        if (
            _utc(old['target']['start']).astimezone(BERLIN).date()
            != target_date
        ):
            raise ValidationError('Draft target mismatch.')
        percent = DEFAULT_END_SOC_TARGET_PERCENT
        periods = list(DEFAULT_NO_HOLD_PERIODS)
        if config is not None:
            settings = validate_input_config(read_private_json(config))
            percent = settings['battery'].get(
                'end_soc_target_percent', percent
            )
            periods = validate_no_hold_periods(
                settings.get('no_hold_periods', DEFAULT_NO_HOLD_PERIODS)
            )
        if (
            old['report']['method'] == METHOD
            and (old['report'].get('end_soc_target') or {}).get(
                'percent'
            ) == percent
            and old['report'].get('no_hold_periods') == periods
        ):
            return 'draft_already_regenerated'
        attempts = []
        for path in archive.glob(
            f'{target_date.isoformat()}-*/draft.json'
        ):
            if path.is_symlink():
                continue
            if path.samefile(published):
                attempts.append(path.parent)
            elif (
                old.get('regenerated_at')
                and old['report']['method'] == METHOD
            ):
                original = read_private_json(path)
                if (
                    original.get('kind') == old['kind']
                    and original.get('device_commands_generated')
                    is False
                    and original.get('generated_at')
                    == old['generated_at']
                    and original.get('target') == old['target']
                ):
                    attempts.append(path.parent)
        if len(attempts) != 1:
            raise ValidationError(
                'Cannot identify the original attempt.'
            )
        forecast = read_private_json(attempts[0] / 'forecast.json')
        inputs = read_private_json(attempts[0] / 'inputs.json')
        inputs = {
            **inputs,
            'end_soc_target_percent': percent,
            'no_hold_periods': periods,
        }
        report = build_dry_run(
            forecast,
            inputs,
            load_basis=old['report']['load_basis'],
        )
        if report.get('reason') == 'end_soc_target_unreachable':
            return 'end_soc_target_unreachable'
        if (
            report['status'] != 'simulated'
            or report['method'] != METHOD
            or report['daily_draft_target'] != old['target']
        ):
            raise ValidationError(
                'Regenerated draft does not match the original '
                'target.'
            )
        if report['end_soc_target']['percent'] != percent:
            raise ValidationError(
                'Regenerated draft SOC target mismatch.'
            )
        if report['no_hold_periods'] != periods:
            raise ValidationError(
                'Regenerated draft no-hold periods mismatch.'
            )
        new = {
            **old,
            'report': report,
            'regenerated_at': datetime.now(UTC).isoformat(),
        }
        with TemporaryDirectory(
            dir=archive, prefix='.regenerate-'
        ) as work:
            staged = write_private_json(
                Path(work) / 'draft.json', new
            )
            os.link(
                published,
                attempts[0] / f'prior-{uuid4().hex}.json',
                follow_symlinks=False,
            )
            os.replace(staged, published)
        return 'draft_regenerated'
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument(
        '--date', required=True, type=date.fromisoformat
    )
    parser.add_argument('--config', type=Path)
    args = parser.parse_args(argv)
    try:
        result = regenerate(
            args.data_dir, args.date, config=args.config
        )
    except (MaxxiError, OSError, KeyError, TypeError, ValueError):
        print(
            'Draft regeneration failed; the published draft was '
            'left unchanged.',
            file=sys.stderr,
        )
        return 1
    print('Daily planner:', result)
    return 1 if result == 'end_soc_target_unreachable' else 0


if __name__ == '__main__':
    raise SystemExit(main())
