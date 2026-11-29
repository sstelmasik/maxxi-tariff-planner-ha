"""Offline tests for the native HA reader (fake HA boundary)."""

import asyncio
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest import mock

import fake_ha

fake_ha.install()

from custom_components.maxxi_tariff_planner import native_ha
from custom_components.maxxi_tariff_planner.core.errors import (
    ValidationError,
)


class LoopFixture:
    """A real event loop running in a daemon thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(
            target=self.loop.run_forever, daemon=True
        )
        self.thread.start()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()


class NativeReaderTests(unittest.TestCase):
    def setUp(self):
        self.fixture = LoopFixture()
        self.hass = fake_ha.FakeHass('/tmp', self.fixture.loop)
        self.reader = native_ha.NativeHAReader(self.hass)

    def tearDown(self):
        self.fixture.close()

    def test_configuration_uses_ha_fields(self):
        config = self.reader.configuration()
        self.assertEqual(config['version'], '2026.11.0')
        self.assertEqual(config['currency'], 'EUR')
        self.assertEqual(config['latitude'], 52.0)
        self.assertEqual(config['longitude'], 13.0)
        self.assertEqual(config['time_zone'], 'Europe/Berlin')

    def test_requires_registered_solar_action_without_descriptions(self):
        with self.assertRaisesRegex(ValidationError, 'Forecast.Solar'):
            self.reader.require_actions(needs_tibber=False)
        self.hass.services.handlers[('forecast_solar', 'get_forecast')] = (
            lambda data: {'wh_period': {}}
        )
        self.reader.require_actions(needs_tibber=False)
        self.assertEqual(self.hass.services.calls, [])

    def test_tibber_action_required_only_for_tibber(self):
        self.hass.services.handlers[('forecast_solar', 'get_forecast')] = (
            lambda data: {'wh_period': {}}
        )
        with self.assertRaisesRegex(ValidationError, 'Tibber'):
            self.reader.require_actions(needs_tibber=True)
        self.hass.services.handlers[('tibber', 'get_prices')] = (
            lambda data: {'prices': {}}
        )
        self.reader.require_actions(needs_tibber=True)
        self.assertEqual(self.hass.services.calls, [])

    def test_price_state_shape_and_missing_entity(self):
        self.hass.states.set(
            'sensor.synthetic_epex_total_price',
            '0.31',
            {'unit_of_measurement': 'EUR/kWh', 'private': 'VALUE'},
        )
        state = self.reader.price_state(
            'sensor.synthetic_epex_total_price'
        )
        self.assertEqual(
            state['entity_id'], 'sensor.synthetic_epex_total_price'
        )
        self.assertEqual(state['state'], '0.31')
        self.assertEqual(
            state['attributes']['unit_of_measurement'], 'EUR/kWh'
        )
        with self.assertRaises(ValidationError):
            self.reader.price_state('sensor.absent')
        with self.assertRaises(ValidationError):
            self.reader.price_state('sensor.x;drop table')
        with self.assertRaises(ValidationError):
            self.reader.price_state(None)

    def test_tibber_action_uses_get_prices_shape(self):
        self.hass.services.handlers[('tibber', 'get_prices')] = (
            lambda data: {'prices': {'home': []}}
        )
        start = datetime(2026, 11, 25, tzinfo=UTC)
        end = datetime(2026, 11, 26, tzinfo=UTC)
        response = self.reader.tibber_prices(start, end)
        self.assertEqual(response, {'prices': {'home': []}})
        call = self.hass.services.calls[-1]
        self.assertEqual(call['domain'], 'tibber')
        self.assertEqual(call['service'], 'get_prices')
        self.assertEqual(
            call['data'],
            {'start': start.isoformat(), 'end': end.isoformat()},
        )
        self.assertTrue(call['kwargs']['blocking'])
        self.assertTrue(call['kwargs']['return_response'])

    def test_solar_action_uses_get_forecast_shape(self):
        self.hass.services.handlers[
            ('forecast_solar', 'get_forecast')
        ] = lambda data: {'wh_period': {}}
        entry = 'a' * 32
        start = datetime(2026, 11, 25, tzinfo=UTC)
        end = datetime(2026, 11, 26, tzinfo=UTC)
        response = self.reader.solar_forecast(entry, start, end)
        self.assertEqual(response, {'wh_period': {}})
        call = self.hass.services.calls[-1]
        self.assertEqual(call['domain'], 'forecast_solar')
        self.assertEqual(call['service'], 'get_forecast')
        self.assertEqual(
            call['data'],
            {
                'config_entry': entry,
                'start': start.isoformat(),
                'end': end.isoformat(),
                'resolution': 'hourly',
            },
        )
        self.assertTrue(call['kwargs']['blocking'])
        self.assertTrue(call['kwargs']['return_response'])
        with self.assertRaises(ValidationError):
            self.reader.solar_forecast('bad entry!', start, end)

    def test_service_failure_is_generic_validation_error(self):
        def boom(data):
            raise RuntimeError('private internal detail')

        self.hass.services.handlers[('tibber', 'get_prices')] = boom
        start = datetime(2026, 11, 25, tzinfo=UTC)
        with self.assertRaises(ValidationError) as ctx:
            self.reader.tibber_prices(
                start, start + timedelta(hours=1)
            )
        self.assertNotIn('private internal detail', str(ctx.exception))

    def test_non_dict_service_response_rejected(self):
        self.hass.services.handlers[('tibber', 'get_prices')] = (
            lambda data: ['not', 'a', 'dict']
        )
        start = datetime(2026, 11, 25, tzinfo=UTC)
        with self.assertRaises(ValidationError):
            self.reader.tibber_prices(
                start, start + timedelta(hours=1)
            )

    def test_timeout_cancels_and_raises_generic_error(self):
        def slow(data):
            time.sleep(5)
            return {}

        self.hass.services.handlers[('tibber', 'get_prices')] = slow
        start = datetime(2026, 11, 25, tzinfo=UTC)
        with mock.patch.object(native_ha, 'READER_TIMEOUT', 0.1):
            with self.assertRaises(ValidationError) as ctx:
                self.reader.tibber_prices(
                    start,
                    start + timedelta(hours=1),
                )
        self.assertEqual(
            str(ctx.exception),
            'The Home Assistant request timed out.',
        )


if __name__ == '__main__':
    unittest.main()
