"""Offline panel tests: WS dispatch, guards and read shape."""

import asyncio
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import fake_ha

fake_ha.install()

import fixture_layout as fixture

from custom_components.maxxi_tariff_planner import panel
from custom_components.maxxi_tariff_planner.core.dashboard import (
    _target_date,
)
from custom_components.maxxi_tariff_planner.core.dashboard_review import (
    StaleReview,
    auto_preference,
    review_token,
)
from custom_components.maxxi_tariff_planner.core.errors import (
    ValidationError,
)
from custom_components.maxxi_tariff_planner.core.private_io import (
    read_private_json,
    write_private_json,
)


def _msg(action, **kwargs):
    return {'type': 'maxxi_tariff_planner/panel',
            'action': action, **kwargs}


class PanelDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime, self.hass = fixture.make_runtime(self.tmp.name)
        fd = os.open(
            self.runtime.drafts / '.lock',
            os.O_CREAT | os.O_RDWR,
            0o600,
        )
        os.close(fd)
        self.target = _target_date()
        self.draft = {
            'kind': 'synthetic_draft',
            'target': {'date': self.target,
                       'timezone': 'Europe/Berlin'},
            'report': {},
        }

    def _write_draft(self):
        write_private_json(
            self.runtime.drafts / f'draft-{self.target}.json',
            self.draft,
        )

    def _token(self, review=None, job=None):
        return review_token(
            self.runtime.password, self.draft, review, job
        )

    def test_read_shape_and_no_transport_leak(self):
        self._write_draft()
        result = panel._dispatch(self.runtime, _msg('read'))
        self.assertEqual(
            set(result),
            {
                'html', 'target', 'settings', 'revision',
                'manual_apply', 'pending_reboot', 'status',
                'record_status', 'worker_status', 'recent_attempts',
            },
        )
        self.assertEqual(result['recent_attempts'], [])
        self.assertEqual(result['record_status'], 'waiting')
        self.assertEqual(result['worker_status'], 'waiting')
        self.assertEqual(result['target'], self.target)
        self.assertFalse(result['manual_apply'])
        self.assertIn('<', result['html'])
        self.assertNotIn('ha_url', result['settings'])
        self.assertNotIn('allow_http', result['settings'])
        self.assertNotIn(
            'synthetic-session-token', result['html']
        )

    def test_recent_attempts_are_bounded_sorted_and_sanitized(self):
        def record(quarter, status):
            attempt = self.runtime.drafts / f'2026-11-30-{quarter:02d}'
            attempt.mkdir(mode=0o700)
            stamp = datetime(2026, 11, 29, tzinfo=UTC) + timedelta(
                minutes=quarter * 15 - 60
            )
            write_private_json(attempt / 'status.json', {
                'status': status, 'attempted_at': stamp.isoformat(),
                'extra': 'private-payload',
            })

        for quarter in range(72, 60, -1):
            record(quarter, 'inputs_unavailable')
        record(73, '<script>private-status</script>')
        record(74, 'draft_available')
        (self.runtime.drafts / '2026-11-30-75').mkdir(mode=0o700)
        corrupt = self.runtime.drafts / '2026-11-30-76'
        corrupt.mkdir(mode=0o700)
        write_private_json(corrupt / 'status.json', {'attempted_at': 'invalid'})
        (self.runtime.drafts / '2026-11-30-77').symlink_to(
            self.runtime.drafts / '2026-11-30-74', target_is_directory=True
        )
        result = panel._dispatch(self.runtime, _msg('read'))
        attempts = result['recent_attempts']
        self.assertEqual(len(attempts), 10)
        self.assertEqual(attempts[0], {
            'attempted_at': '2026-11-29 18:30:00 CET',
            'target': '2026-11-30', 'outcome': 'Draft created', 'reason': '',
        })
        self.assertEqual(attempts[1]['outcome'], 'Unknown outcome')
        self.assertIn('No input report was written', attempts[2]['reason'])
        self.assertEqual(attempts[-1]['attempted_at'], '2026-11-29 16:15:00 CET')
        self.assertNotIn('private-', str(attempts))

    def test_input_failure_reason_shows_safe_gap_counts_or_error_location(self):
        attempt = self.runtime.drafts / '2026-11-30-63'
        attempt.mkdir(mode=0o700)
        write_private_json(attempt / 'status.json', {
            'attempted_at': '2026-11-29T14:45:09+00:00',
            'status': 'inputs_unavailable',
        })
        write_private_json(attempt / 'input-error.json', {
            'type': 'ValidationError', 'locations': ['core.cli:931'],
            'message': 'private-error',
        })
        result = panel._dispatch(self.runtime, _msg('read'))
        self.assertEqual(
            result['recent_attempts'][0]['reason'],
            'Input preparation stopped: ValidationError (core.cli:931).',
        )
        write_private_json(attempt / 'inputs.json', {
            'missing_quarters': [
                {'sources': ['pv', 'price'], 'pv_entries': ['private-entry']},
                {'sources': ['pv']},
            ],
        })
        result = panel._dispatch(self.runtime, _msg('read'))
        self.assertEqual(
            result['recent_attempts'][0]['reason'],
            'Missing 15-minute intervals: price 1, solar 2.',
        )

    def test_skip_writes_review_state(self):
        self._write_draft()
        result = panel._dispatch(
            self.runtime,
            _msg(
                'skip', target=self.target, token=self._token(),
            ),
        )
        review = read_private_json(
            self.runtime.reviews
            / f'review-{self.target}.json'
        )
        self.assertEqual(review['decision'], 'skipped')
        self.assertIn('html', result)

    def test_stale_token_rejected(self):
        self._write_draft()
        with self.assertRaises(StaleReview):
            panel._dispatch(
                self.runtime,
                _msg('skip', target=self.target, token='0' * 64),
            )
        with self.assertRaises(StaleReview):
            panel._dispatch(
                self.runtime,
                _msg(
                    'skip',
                    target='2000-01-01',
                    token=self._token(),
                ),
            )

    def test_apply_rejected_when_manual_disabled(self):
        self._write_draft()
        with self.assertRaises(ValidationError):
            panel._dispatch(
                self.runtime,
                _msg(
                    'apply',
                    target=self.target,
                    token=self._token(),
                ),
            )

    def test_auto_requires_manual_flag(self):
        token = review_token(
            self.runtime.password, None, None
        )
        with self.assertRaises(ValidationError):
            panel._dispatch(
                self.runtime, _msg('auto', token=token, enable=True)
            )

    def test_auto_preference_persisted_with_flag(self):
        self.runtime.flags = {
            'manual_apply': True, 'pending_reboot': False
        }
        token = review_token(self.runtime.password, None, None)
        result = panel._dispatch(
            self.runtime, _msg('auto', token=token, enable=True)
        )
        preference = auto_preference(self.runtime.reviews)
        self.assertTrue(preference['enabled'])
        self.assertTrue(result['manual_apply'])

    def test_settings_action_saves_and_blocks_transport(self):
        settings = self.runtime.settings_document()
        revision = self.runtime.revision()
        result = panel._dispatch(
            self.runtime,
            _msg(
                'settings',
                config=settings,
                manual_apply=True,
                pending_reboot=False,
                confirm=True,
                revision=revision,
            ),
        )
        self.assertTrue(result['manual_apply'])
        bad = dict(settings)
        bad['ha_url'] = 'http://elsewhere'
        with self.assertRaises(ValidationError):
            panel._dispatch(
                self.runtime,
                _msg(
                    'settings',
                    config=bad,
                    manual_apply=False,
                    pending_reboot=False,
                    confirm=False,
                    revision=result['revision'],
                ),
            )


class PanelHandleTests(unittest.TestCase):
    def setUp(self):
        fake_ha.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime, self.hass = fixture.make_runtime(self.tmp.name)
        self.hass.data['maxxi_tariff_planner'] = {
            'runtime': self.runtime
        }

    def test_non_admin_gets_unauthorized(self):
        connection = fake_ha.FakeConnection(is_admin=False)
        asyncio.run(
            panel._handle_panel(
                self.hass, connection, _msg('read', id=1)
            )
        )
        self.assertEqual(
            connection.errors[0][1], 'unauthorized'
        )
        self.assertEqual(connection.results, [])

    def test_read_returns_result_for_admin(self):
        connection = fake_ha.FakeConnection()
        asyncio.run(
            panel._handle_panel(
                self.hass, connection, _msg('read', id=7)
            )
        )
        self.assertEqual(connection.errors, [])
        msg_id, result = connection.results[0]
        self.assertEqual(msg_id, 7)
        self.assertEqual(result['target'], _target_date())

    def test_settings_flag_change_rejected_while_worker_busy(self):
        self.runtime.flags = {
            'manual_apply': False, 'pending_reboot': False
        }
        self.runtime._busy.add('worker')
        connection = fake_ha.FakeConnection()
        msg = _msg(
            'settings',
            id=3,
            config=self.runtime.settings_document(),
            manual_apply=True,
            pending_reboot=False,
            confirm=True,
            revision=self.runtime.revision(),
        )
        asyncio.run(
            panel._handle_panel(self.hass, connection, msg)
        )
        self.assertEqual(connection.results, [])
        self.assertEqual(connection.errors[0][1], 'rejected')
        self.assertFalse(self.runtime.flags['manual_apply'])

    def test_settings_same_flags_allowed_while_worker_busy(self):
        self.runtime._busy.add('worker')
        connection = fake_ha.FakeConnection()
        msg = _msg(
            'settings',
            id=4,
            config=self.runtime.settings_document(),
            manual_apply=False,
            pending_reboot=False,
            confirm=False,
            revision=self.runtime.revision(),
        )
        asyncio.run(
            panel._handle_panel(self.hass, connection, msg)
        )
        self.assertEqual(connection.errors, [])
        self.assertEqual(len(connection.results), 1)


class PanelRegistrationTests(unittest.TestCase):
    def setUp(self):
        fake_ha.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_endpoints_registered_once_per_lifecycle(self):
        _, hass = fixture.make_runtime(self.tmp.name)
        asyncio.run(panel.async_register(hass))
        asyncio.run(panel.async_register(hass))
        self.assertEqual(len(fake_ha.PANELS), 2)
        self.assertEqual(len(fake_ha.WS_COMMANDS), 1)
        self.assertEqual(len(hass.http.static_paths), 2)
        urls = {cfg.url_path for cfg in hass.http.static_paths}
        self.assertEqual(
            urls,
            {
                '/maxxi-tariff-planner-assets/panel.js',
                '/maxxi-tariff-planner-assets/dashboard.css',
            },
        )
        panel.async_remove(hass)
        self.assertEqual(
            fake_ha.REMOVED_PANELS, ['maxxi-tariff-planner']
        )

    def test_setup_leaves_no_runtime_on_panel_failure(self):
        import custom_components.maxxi_tariff_planner as integration

        runtime, hass = fixture.make_runtime(self.tmp.name)

        async def boom(h):
            raise OSError('registration failed')

        entry = object()
        with mock.patch.object(
            panel, 'async_register', boom
        ):
            with self.assertRaises(fake_ha.ConfigEntryError):
                asyncio.run(
                    integration.async_setup_entry(hass, entry)
                )
        self.assertNotIn(
            'runtime',
            hass.data.get('maxxi_tariff_planner', {}),
        )

    def test_setup_registers_runtime_and_timers(self):
        import custom_components.maxxi_tariff_planner as integration

        runtime, hass = fixture.make_runtime(self.tmp.name)
        asyncio.run(
            integration.async_setup_entry(hass, object())
        )
        state = hass.data['maxxi_tariff_planner']
        self.assertIn('runtime', state)
        self.assertEqual(len(fake_ha.TRACKED), 3)
        self.assertEqual(len(fake_ha.PANELS), 1)
        asyncio.run(
            integration.async_unload_entry(hass, object())
        )
        self.assertEqual(fake_ha.TRACKED, [])
        self.assertEqual(
            fake_ha.REMOVED_PANELS, ['maxxi-tariff-planner']
        )
        self.assertNotIn('runtime', state)


if __name__ == '__main__':
    unittest.main()
