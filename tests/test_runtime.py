"""Offline runtime tests: setup validation, flags, settings, dispatch."""

import asyncio
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import fake_ha

fake_ha.install()

import fixture_layout as fixture

from custom_components.maxxi_tariff_planner import runtime as rt
from custom_components.maxxi_tariff_planner.core.dashboard_review import (
    StaleReview,
    _write_state,
)
from custom_components.maxxi_tariff_planner.core.errors import (
    ValidationError,
)
from custom_components.maxxi_tariff_planner.core.private_io import (
    read_private_json,
)


class SetupValidationTests(unittest.TestCase):
    def test_missing_files_fail_with_generic_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            hass = fake_ha.FakeHass(tmp)
            runtime = rt.PlannerRuntime(hass)
            with self.assertRaises((ValidationError, OSError)):
                runtime.validate_setup()

    def test_valid_layout_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            self.assertEqual(
                runtime.flags,
                {'manual_apply': False, 'pending_reboot': False},
            )

    def test_legacy_config_version_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = fixture.make_layout(tmp)
            document = read_private_json(
                base / 'config' / 'planner-inputs.json'
            )
            document['version'] = 2
            _write_state(
                base / 'config' / 'planner-inputs.json', document
            )
            runtime = rt.PlannerRuntime(fake_ha.FakeHass(tmp))
            with self.assertRaises(ValidationError):
                runtime.validate_setup()

    def test_missing_session_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = fixture.make_layout(tmp)
            (base / 'config' / 'session.json').unlink()
            runtime = rt.PlannerRuntime(fake_ha.FakeHass(tmp))
            with self.assertRaises(ValidationError):
                runtime.validate_setup()


class FlagTests(unittest.TestCase):
    def test_flags_default_disabled_and_malformed_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            self.assertFalse(runtime.flags['manual_apply'])
            self.assertFalse(runtime.flags['pending_reboot'])
            path = runtime.config_dir / 'runtime.json'
            path.write_bytes(b'not json')
            self.assertEqual(
                runtime.load_flags(),
                {'manual_apply': False, 'pending_reboot': False},
            )

    def test_load_flags_fails_closed_on_any_deviation(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            path = runtime.config_dir / 'runtime.json'
            for bad in (
                {'manual_apply': False, 'pending_reboot': True},
                {'manual_apply': True, 'pending_reboot': True,
                 'extra': 1},
                {'manual_apply': 'yes', 'pending_reboot': False},
                {'manual_apply': True},
                {'other': True},
                [],
            ):
                _write_state(path, bad)
                self.assertEqual(
                    runtime.load_flags(),
                    {'manual_apply': False, 'pending_reboot': False},
                    f'{bad} should disable everything',
                )
                path.unlink()

    def test_persisted_flags_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            _write_state(
                runtime.config_dir / 'runtime.json',
                {'manual_apply': True, 'pending_reboot': True},
            )
            self.assertEqual(
                runtime.load_flags(),
                {'manual_apply': True, 'pending_reboot': True},
            )


_MISSING = object()


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runtime, _ = fixture.make_runtime(self.tmp.name)
        self.settings = self.runtime.settings_document()
        self.revision = self.runtime.revision()

    def _save(self, config=_MISSING, manual=False, pending=False,
              confirm=False, revision=None):
        self.runtime.save_settings(
            self.settings if config is _MISSING else config,
            manual,
            pending,
            confirm,
            self.revision if revision is None else revision,
        )

    def test_settings_document_excludes_transport_keys(self):
        self.assertNotIn('ha_url', self.settings)
        self.assertNotIn('allow_http', self.settings)
        self.assertEqual(self.settings['version'], 3)

    def test_stale_revision_rejected(self):
        with self.assertRaises(StaleReview):
            self._save(revision='deadbeef')

    def test_transport_keys_cannot_be_overridden(self):
        bad = dict(self.settings)
        bad['ha_url'] = 'http://evil.example'
        with self.assertRaises(ValidationError):
            self._save(config=bad)
        bad = dict(self.settings)
        bad['allow_http'] = False
        with self.assertRaises(ValidationError):
            self._save(config=bad)

    def test_malformed_config_rejected(self):
        for bad in (None, [], 'x', 5):
            with self.assertRaises(ValidationError):
                self._save(config=bad)
        bad = dict(self.settings)
        bad['battery'] = {'usable_capacity_kwh': -1}
        with self.assertRaises(ValidationError):
            self._save(config=bad)
        bad = dict(self.settings)
        bad['unknown_key'] = True
        with self.assertRaises(ValidationError):
            self._save(config=bad)

    def test_valid_save_is_atomic_and_keeps_transport(self):
        edited = dict(self.settings)
        edited['battery'] = dict(self.settings['battery'])
        edited['battery']['end_soc_target_percent'] = 55
        edited['pv'] = dict(self.settings['pv'])
        edited['pv']['forecast_bias_factor'] = 1.2
        self._save(config=edited)
        saved = read_private_json(
            self.runtime.config_dir / 'planner-inputs.json'
        )
        self.assertEqual(
            saved['battery']['end_soc_target_percent'], 55
        )
        self.assertEqual(saved['pv']['forecast_bias_factor'], 1.2)
        self.assertEqual(saved['ha_url'], 'http://127.0.0.1:8123')
        self.assertIs(saved['allow_http'], True)

    def test_pending_requires_manual_apply(self):
        with self.assertRaises(ValidationError):
            self._save(manual=False, pending=True, confirm=True)

    def test_enabling_requires_confirmation(self):
        with self.assertRaises(ValidationError):
            self._save(manual=True, confirm=False)
        self._save(manual=True, pending=True, confirm=True)
        self.assertTrue(self.runtime.flags['manual_apply'])
        self.assertTrue(self.runtime.flags['pending_reboot'])
        flags = read_private_json(
            self.runtime.config_dir / 'runtime.json'
        )
        self.assertEqual(
            flags, {'manual_apply': True, 'pending_reboot': True}
        )

    def test_disabling_needs_no_confirmation(self):
        self._save(manual=True, pending=True, confirm=True)
        self.revision = self.runtime.revision()
        self._save(manual=False, pending=False, confirm=False)
        self.assertFalse(self.runtime.flags['manual_apply'])

    def test_unchanged_files_not_rewritten(self):
        path = self.runtime.config_dir / 'planner-inputs.json'
        before = path.stat().st_mtime_ns
        self._save()
        self.assertEqual(path.stat().st_mtime_ns, before)


class DispatchTests(unittest.TestCase):
    def test_prepare_inputs_uses_native_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            seen = {}

            def fake_prepare(args, transport, factory, **kwargs):
                seen['reader'] = kwargs.get('native_ha_reader')
                seen['transport'] = transport
                seen['factory'] = factory
                return 0

            argv = [
                'prepare-inputs', '--daily-draft', '--allow-live',
                '--device', 'synthetic-ccu',
                '--config', str(runtime.config_dir / 'planner-inputs.json'),
                '--session-file', str(runtime.config_dir / 'session.json'),
                '--api-key-file',
                str(runtime.config_dir / 'app-client-api-key'),
                '--ha-token-file', str(runtime.config_dir / 'ha-token'),
                '--forecast', str(runtime.data_dir / 'f.json'),
                '--output', str(runtime.drafts / 'attempt' / 'inputs.json'),
            ]
            with mock.patch.object(
                rt.cli, '_prepare_inputs', fake_prepare
            ):
                code = runtime.run_cli(argv)
            self.assertEqual(code, 0)
            self.assertIs(seen['reader'], runtime.reader)
            self.assertIsNone(seen['transport'])
            self.assertIsNone(seen['factory'])

    def test_prepare_inputs_error_logs_location_without_private_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            attempt = runtime.drafts / 'attempt'
            attempt.mkdir(mode=0o700)
            argv = [
                'prepare-inputs', '--allow-live',
                '--api-key-file', 'private-key-path',
                '--ha-token-file', 'private-token-path',
                '--config', 'private-config-path',
                '--forecast', 'private-forecast-path',
                '--output', str(attempt / 'inputs.json'),
            ]
            with mock.patch.object(
                rt.cli, 'read_private_json',
                side_effect=ValidationError('secret detail'),
            ) as reader, self.assertLogs(rt.__name__, level='WARNING') as logs:
                code = runtime.run_cli(argv)
            reader.assert_called_once()
            self.assertEqual(code, 1)
            self.assertEqual(len(logs.output), 1)
            message = logs.output[0]
            self.assertRegex(
                message,
                r'Draft input preparation failed \(ValidationError; '
                r'runtime:\d+ -> core\.cli:\d+\)',
            )
            self.assertNotIn('secret detail', message)
            self.assertNotIn('private-', message)
            self.assertIsNone(logs.records[0].exc_info)
            diagnostic = read_private_json(attempt / 'input-error.json')
            self.assertEqual(set(diagnostic), {'type', 'locations'})
            self.assertEqual(diagnostic['type'], 'ValidationError')
            self.assertRegex(diagnostic['locations'][-1], r'^core\.cli:\d+$')
            self.assertNotIn('secret detail', str(diagnostic))
            self.assertFalse((attempt / 'inputs.json').exists())

    def test_other_commands_delegate_to_cli_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            with mock.patch.object(
                rt.cli, 'main', return_value=0
            ) as main:
                code = runtime.run_cli(['record', '--samples', '1'])
            self.assertEqual(code, 0)
            main.assert_called_once_with(
                ['record', '--samples', '1']
            )

    def test_draft_tick_passes_scheduled_datetime(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            stamp = datetime(2026, 11, 29, 16, 0, 0, tzinfo=UTC)
            with mock.patch.object(
                rt, 'run_due', return_value='attempt_recorded'
            ) as due:
                asyncio.run(runtime._draft_tick(stamp))
            due.assert_called_once()
            call = due.call_args
            self.assertIs(call.kwargs['now'], stamp)
            self.assertIs(call.kwargs['run_cli'].__self__, runtime)
            self.assertEqual(
                runtime.last_outcome, 'draft attempt_recorded'
            )

    def test_quiet_draft_outcomes_do_not_change_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            stamp = datetime(2026, 11, 29, 16, 0, 0, tzinfo=UTC)
            for quiet in (
                'attempt_already_recorded', 'outside_draft_window'
            ):
                with mock.patch.object(
                    rt, 'run_due', return_value=quiet
                ):
                    asyncio.run(runtime._draft_tick(stamp))
                self.assertEqual(runtime.last_outcome, 'starting')

    def test_worker_disabled_without_manual_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            asyncio.run(runtime._worker_tick(None))
            self.assertEqual(runtime.last_outcome, 'starting')

    def test_worker_skipped_while_panel_command_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            runtime.flags = {'manual_apply': True,
                             'pending_reboot': True}

            async def run():
                async with runtime.panel_lock:
                    await runtime._worker_tick(None)

            with mock.patch.object(rt, '_apply_once') as worker:
                asyncio.run(run())
            worker.assert_not_called()

    def test_worker_runs_with_manual_flag_and_locked_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            runtime.flags = {'manual_apply': True,
                             'pending_reboot': True}
            with mock.patch.object(
                rt, '_apply_once', return_value='apply-x: queued'
            ) as worker:
                asyncio.run(runtime._worker_tick(None))
            worker.assert_called_once()
            kwargs = worker.call_args
            self.assertTrue(kwargs.kwargs['allow_pending_reboot'])
            client = kwargs.kwargs['make_client'](
                runtime.config_dir, 'synthetic-ccu'
            )
            self.assertIsInstance(client, rt.LockedLiveDevice)
            self.assertIs(client._lock, runtime._session_lock)
            self.assertEqual(
                runtime.worker_outcome, 'apply apply-x: queued'
            )

    def test_locked_live_device_holds_lock_only_inside_fresh(self):
        from contextlib import contextmanager

        @contextmanager
        def fake_fresh(self):
            yield ('client', 'device')

        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            device = rt.LockedLiveDevice(
                runtime.config_dir, 'synthetic-ccu',
                runtime._session_lock,
            )
            self.assertFalse(runtime._session_lock.locked())
            with mock.patch.object(
                rt.LiveDevice, '_fresh', fake_fresh
            ):
                with device._fresh() as fresh:
                    self.assertEqual(fresh, ('client', 'device'))
                    self.assertTrue(runtime._session_lock.locked())
            self.assertFalse(runtime._session_lock.locked())


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        fake_ha.reset()

    def test_start_registers_three_timers_and_unload_removes(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            runtime.start()
            self.assertEqual(len(fake_ha.TRACKED), 3)
            self.assertTrue(asyncio.run(runtime.async_unload()))
            self.assertEqual(fake_ha.TRACKED, [])

    def test_unload_refused_while_job_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            runtime.start()
            runtime._busy.add('worker')
            self.assertFalse(asyncio.run(runtime.async_unload()))
            self.assertEqual(len(fake_ha.TRACKED), 3)
            runtime._busy.discard('worker')
            self.assertTrue(asyncio.run(runtime.async_unload()))

    def test_unload_refused_while_panel_command_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            runtime.start()

            async def run():
                async with runtime.panel_lock:
                    return await runtime.async_unload()

            self.assertFalse(asyncio.run(run()))
            self.assertEqual(len(fake_ha.TRACKED), 3)
            self.assertTrue(asyncio.run(runtime.async_unload()))

    def test_settings_document_validates_current_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime, _ = fixture.make_runtime(tmp)
            path = runtime.config_dir / 'planner-inputs.json'
            document = read_private_json(path)
            document['price_provider'] = 'bogus_provider'
            _write_state(path, document)
            with self.assertRaises(ValidationError):
                runtime.settings_document()


if __name__ == '__main__':
    unittest.main()
