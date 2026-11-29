"""Private draft review dashboard; never sends CCU commands."""
import argparse
import os
import base64
import hmac
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from .ccu_status import status_panel
from .dashboard_chart import price_chart
from .dashboard_review import (
    MAX_FORM_BYTES,
    StaleReview,
    auto_preference,
    read_review,
    render_automation,
    review_controls,
    save_review,
    set_auto_preference,
)
from .errors import MaxxiError, ValidationError
from .load_model import _utc
from .private_io import _check_private_dir, _resolve, read_private_json
from .review import review_lines


def _target_date():
    return (
        datetime.now(ZoneInfo('Europe/Berlin')).date()
        + timedelta(days=1)
    ).isoformat()


def _schedule_panel(lines, report, timezone):
    if lines and lines[0].startswith('Model windows'):
        rows = []
        for line in lines[1:]:
            mode, _, span = line.strip().partition(': ')
            start, _, end = span.partition(' -> ')
            rows.append(
                '<div class="slot">'
                f'<span class="mode {escape(mode)}">'
                f'{escape(mode.upper())}</span>'
                f'<span class="time">{escape(start)} '
                f'&rarr; {escape(end)}</span>'
                '</div>'
            )
        windows = ''.join(rows)
    else:
        windows = ''.join(
            f'<p>{escape(line)}</p>' for line in lines
        )
    periods = report.get('no_hold_periods')
    self_line = ''
    if periods is not None:
        self_line = (
            '<p class="self">Self-consumption only (Europe/Berlin): '
            f"{escape(', '.join(periods) or 'none')}.</p>"
        )
    return (
        '<section class="panel schedule">'
        '<h2>Proposed charging timeline</h2>'
        + price_chart(
            report,
            timezone,
            show_windows=bool(
                lines and lines[0].startswith('Model windows')
            ),
        )
        + windows + self_line + '</section>'
    )


def _diagnostics(draft, report, forecast):
    saved = report['manual_schedule_comparison']
    saved_totals = saved['totals']
    target = report.get('end_soc_target')
    target_line = ''
    if target is not None:
        target_line = (
            f"<p>Minimum ending SOC: {target['percent']:g}% "
            f"({target['energy_kwh']:.3f} kWh)."
            + ('' if report['baseline_meets_end_soc_target']
               else ' The no-extra-charge baseline does not '
               'meet this target.')
            + '</p>'
        )
    pv_bias = report.get('pv_forecast_bias_factor')
    pv_line = (
        f'<p>Solar forecast bias factor: {pv_bias:g} '
        '(configured estimate).</p>'
        if type(pv_bias) in (int, float) else ''
    )
    return (
        '<details class="panel diagnostics">'
        '<summary>Forecast &amp; model inputs</summary>'
        f"<p>Generated {escape(draft['generated_at'])}. Yesterday: "
        f"{escape(forecast['yesterday_local_date'])}. "
        f"Usable days: {forecast['usable_week_days']}/7.</p>"
        f"<p>Projected midnight battery: "
        f"{report['midnight_battery']['energy_kwh']:.3f} kWh.</p>"
        + target_line
        + pv_line
        + (f"<p>Saved schedule: {saved_totals['cost_eur']:.3f} EUR; "
           f"{saved_totals['ending_battery_kwh']:.3f} kWh ending "
           f"battery.</p>"
           if saved_totals is not None else
           '<p>Saved schedule comparison unavailable.</p>')
        + '<ul>' + ''.join(
            f'<li>{escape(method)}: {count:d}</li>'
            for method, count in
            forecast['slot_method_counts'].items()
        ) + '</ul></details>'
    )


def render(
    draft,
    *,
    controls='',
    automation='',
    ccu_status='',
    manual_apply=False,
):
    main = (
        '<section class="panel empty"><h2>No draft for tomorrow '
        'yet</h2></section>'
    )
    date_line = ''
    if draft is not None and draft.get('kind') == 'maxxi_daily_draft_v1':
        report = draft['report']
        totals = report['totals']
        date_line = (
            '<p class="date">'
            + escape(
                _utc(draft['target']['start'])
                .astimezone(ZoneInfo('Europe/Berlin'))
                .strftime('%A, %d %B %Y')
            )
            + '</p>'
        )
        cost_label = (
            'Estimated tariff cost'
            if report.get('price_basis') == 'epex_total_price'
            else 'Selected cost'
        )
        main = (
            '<section class="metrics">'
            f'<div class="metric"><span class="label">{cost_label}'
            '</span><strong>'
            f"{totals['cost_eur']:.3f} EUR</strong></div>"
            '<div class="metric"><span class="label">Battery at '
            'day end</span><strong>'
            f"{totals['ending_battery_kwh']:.3f} kWh</strong></div>"
            '<div class="metric"><span class="label">Baseline '
            '(comparison only)</span><strong>'
            f"{report['baseline_totals']['cost_eur']:.3f} EUR"
            '</strong></div></section>'
            + _schedule_panel(
                review_lines(report, draft['target']['timezone']),
                report,
                draft['target']['timezone'],
            )
            + _diagnostics(draft, report, draft['load_forecast'])
        )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,'
        'initial-scale=1">'
        '<title>MaxxiCharge Schedule Planner</title>'
        '<link rel="stylesheet" href="/dashboard.css"></head><body>'
        '<header class="masthead">'
        '<span class="wordmark">MAXXI / CHARGE</span>'
        '<span class="badge service">Schedule Planner</span>'
        '</header>'
        '<main class="shell">'
        '<p class="kicker">TARIFF PLANNER / EUROPE&#8211;BERLIN</p>'
        '<h1>MaxxiCharge Schedule Planner</h1>'
        + date_line
        + (
            '<p class="notice">Manual Apply is enabled. Auto-apply '
            'is configured below. Model costs are not billed '
            'savings.</p>'
            if manual_apply else
            '<p class="notice">CCU writes are disabled. Model '
            'costs are not billed savings.</p>'
        )
        + main
        + ccu_status
        + (
            '<section class="panel review">' + controls + '</section>'
            if controls else ''
        )
        + automation
        + '</main></body></html>'
    ).encode('utf-8')


def authorized(header, password):
    expected = b'Basic ' + base64.b64encode(b'maxxi:' + password)
    return hmac.compare_digest(
        (header or '').encode('utf-8'), expected
    )


def _password(path):
    # Same owner-only read guard as private JSON; password is a
    # JSON string.
    secret = read_private_json(path)
    if (
        not isinstance(secret, str)
        or not 24 <= len(secret) <= 128
        or not secret.isascii() or not secret.isalnum()
    ):
        raise ValidationError(
            'Dashboard password must be a private JSON string of '
            '24 to 128 ASCII letters/digits.'
        )
    return secret.encode('ascii')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--password-file', required=True, type=Path)
    parser.add_argument(
        '--port', type=int,
        default=os.environ.get('MAXXI_DASHBOARD_PORT', '8788'),
    )
    parser.add_argument('--reviews-dir', type=Path)
    parser.add_argument('--enable-manual-apply', action='store_true')
    args = parser.parse_args(argv)
    if args.enable_manual_apply and args.reviews_dir is None:
        parser.error(
            '--enable-manual-apply requires --reviews-dir.'
        )
    if not 1 <= args.port <= 65535:
        parser.error(
            'Dashboard port must be between 1 and 65535.'
        )
    try:
        password = _password(args.password_file)
        drafts = _resolve(args.data_dir) / 'daily-drafts'
        reviews = (
            _resolve(args.reviews_dir) if args.reviews_dir else None
        )
        if reviews is not None:
            _check_private_dir(reviews)
        apply_enabled = args.enable_manual_apply
    except (MaxxiError, OSError):
        parser.exit(1, 'Private dashboard setup is invalid.\n')

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def _reply(
            self, status, body, *, challenge=False,
            content_type='text/html; charset=utf-8',
        ):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header(
                'X-Content-Type-Options', 'nosniff'
            )
            self.send_header(
                'Content-Security-Policy',
                "default-src 'none'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'; "
                "style-src 'self'",
            )
            if challenge:
                self.send_header(
                    'WWW-Authenticate',
                    'Basic realm="MaxxiCharge private dashboard"',
                )
            self.end_headers()
            self.wfile.write(body)

        def _require_auth(self):
            if authorized(
                self.headers.get('Authorization'), password
            ):
                return True
            self._reply(
                401, b'Authentication required.',
                challenge=True,
            )
            return False

        def do_GET(self):
            if not self._require_auth():
                return
            if self.path == '/dashboard.css':
                try:
                    body = Path(__file__).with_name(
                        'dashboard.css'
                    ).read_bytes()
                except OSError:
                    self._reply(404, b'Not found.')
                    return
                self._reply(
                    200, body,
                    content_type='text/css; charset=utf-8',
                )
                return
            if self.path != '/':
                self._reply(404, b'Not found.')
                return
            target = _target_date()
            draft_path = drafts / f'draft-{target}.json'
            try:
                draft = (
                    read_private_json(draft_path)
                    if draft_path.exists() else None
                )
                controls = ''
                automation = ''
                ccu_status = ''
                if reviews is not None:
                    automation = render_automation(
                        auto_preference(reviews), password,
                        apply_enabled,
                    )
                    ccu_status = status_panel(reviews)
                if draft is not None and reviews is not None:
                    controls += review_controls(
                        draft,
                        read_review(
                            reviews / f'review-{target}.json'
                        ),
                        password,
                        job=read_review(
                            reviews / f'apply-{target}.json'
                        ),
                        apply_enabled=apply_enabled,
                    )
                body = render(
                    draft, controls=controls,
                    automation=automation,
                    ccu_status=ccu_status,
                    manual_apply=apply_enabled,
                )
            except (
                MaxxiError, OSError, KeyError, TypeError,
                ValueError,
            ):
                self._reply(503, b'Draft unavailable.')
                return
            self._reply(200, body)

        def do_POST(self):
            if not self._require_auth():
                return
            if self.path != '/' or reviews is None:
                self._reply(404, b'Not found.')
                return
            try:
                if (
                    self.headers.get_content_type()
                    != 'application/x-www-form-urlencoded'
                    or self.headers.get('Transfer-Encoding')
                ):
                    raise ValueError
                length = int(
                    self.headers.get('Content-Length', '0')
                )
                if not 0 < length <= MAX_FORM_BYTES:
                    raise ValueError
                body = self.rfile.read(length)
                if len(body) != length:
                    raise ValueError
                fields = parse_qs(
                    body.decode('ascii'),
                    keep_blank_values=True,
                    strict_parsing=True,
                    max_num_fields=4,
                    errors='strict',
                )
                if (
                    not {'token', 'action'} <= fields.keys()
                    or fields.keys()
                    - {'token', 'action', 'windows', 'auto'}
                    or any(
                        len(values) != 1
                        for values in fields.values()
                    )
                    or (
                        'auto' in fields
                        and (
                            fields['action'][0] != 'auto'
                            or fields['auto'][0] != 'on'
                        )
                    )
                ):
                    raise ValueError
            except (ValueError, UnicodeError, OSError):
                self._reply(400, b'Invalid review form.')
                return
            if fields['action'][0] == 'auto':
                if not apply_enabled:
                    self._reply(404, b'Not found.')
                    return
                try:
                    set_auto_preference(
                        reviews, password, fields['token'][0],
                        'auto' in fields,
                    )
                except StaleReview:
                    self._reply(
                        409,
                        b'Review changed; return to the dashboard '
                        b'and refresh.',
                    )
                    return
                except ValidationError:
                    self._reply(400, b'Preference rejected.')
                    return
                except (
                    MaxxiError, OSError, KeyError, TypeError,
                    ValueError,
                ):
                    self._reply(503, b'Review unavailable.')
                    return
                self.send_response(303)
                self.send_header('Location', '/')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            try:
                save_review(
                    drafts, reviews, _target_date(), password,
                    fields['token'][0], fields['action'][0],
                    fields.get('windows', [''])[0],
                    apply_enabled=apply_enabled,
                )
            except StaleReview:
                self._reply(
                    409,
                    b'Review changed; return to the dashboard and '
                    b'refresh.',
                )
                return
            except ValidationError:
                self._reply(
                    400,
                    b'Edit rejected. Check window syntax, overlaps, '
                    b'protected periods, and minimum ending SOC. '
                    b'No review was saved.',
                )
                return
            except (
                MaxxiError, OSError, KeyError, TypeError,
                ValueError,
            ):
                self._reply(503, b'Review unavailable.')
                return
            self.send_response(303)
            self.send_header('Location', '/')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()

    class DashboardServer(HTTPServer):
        def get_request(self):
            connection, address = super().get_request()
            connection.settimeout(5)
            return connection, address

    with DashboardServer(('127.0.0.1', args.port), Handler) as server:
        if reviews is None:
            print('Read-only dashboard ready.')
        else:
            print('Draft review dashboard ready; CCU writes disabled.')
        server.serve_forever()


if __name__ == '__main__':
    main()
