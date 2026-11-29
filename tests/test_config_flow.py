"""Offline config-flow tests: consent gate, validation, singleton."""

import asyncio
import tempfile
import unittest

import fake_ha

fake_ha.install()

import fixture_layout as fixture

from custom_components.maxxi_tariff_planner.config_flow import (
    MaxxiTariffPlannerConfigFlow,
)


def _make_flow(hass):
    flow = MaxxiTariffPlannerConfigFlow()
    flow.hass = hass
    return flow


class ConfigFlowTests(unittest.TestCase):
    def setUp(self):
        fake_ha.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_shows_form_without_input(self):
        hass = fake_ha.FakeHass(self.tmp.name)
        flow = _make_flow(hass)
        result = asyncio.run(flow.async_step_user())
        self.assertEqual(result['type'], 'form')
        self.assertEqual(result['errors'], {})

    def test_consent_required(self):
        fixture.make_layout(self.tmp.name)
        hass = fake_ha.FakeHass(self.tmp.name)
        flow = _make_flow(hass)
        result = asyncio.run(
            flow.async_step_user({'readonly_app_access': False})
        )
        self.assertEqual(result['type'], 'form')
        self.assertEqual(result['errors']['base'], 'readonly_required')

    def test_valid_layout_creates_entry(self):
        fixture.make_layout(self.tmp.name)
        hass = fake_ha.FakeHass(self.tmp.name)
        flow = _make_flow(hass)
        result = asyncio.run(
            flow.async_step_user({'readonly_app_access': True})
        )
        self.assertEqual(result['type'], 'create_entry')
        self.assertEqual(
            result['data'], {'readonly_app_access': True}
        )

    def test_missing_layout_shows_static_error(self):
        hass = fake_ha.FakeHass(self.tmp.name)
        flow = _make_flow(hass)
        result = asyncio.run(
            flow.async_step_user({'readonly_app_access': True})
        )
        self.assertEqual(result['type'], 'form')
        self.assertEqual(
            result['errors']['base'], 'invalid_private_files'
        )

    def test_duplicate_aborts_before_validation(self):
        fixture.make_layout(self.tmp.name)
        hass = fake_ha.FakeHass(self.tmp.name)
        first = _make_flow(hass)
        asyncio.run(
            first.async_step_user({'readonly_app_access': True})
        )
        # Layout removed: a second flow must abort as a duplicate
        # instead of reporting invalid private files.
        import shutil

        shutil.rmtree(hass.config.path('.maxxi_tariff_planner'))
        second = _make_flow(hass)
        with self.assertRaises(fake_ha.Abort) as ctx:
            asyncio.run(
                second.async_step_user({'readonly_app_access': True})
            )
        self.assertEqual(ctx.exception.reason, 'already_configured')


if __name__ == '__main__':
    unittest.main()
