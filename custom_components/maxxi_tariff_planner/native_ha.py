"""Home Assistant native reader for the vendored planner core.

Implements the same shape as ``core.ha_reader.HomeAssistantReader``
but performs every Home Assistant access on the event loop via
``asyncio.run_coroutine_threadsafe``. Called only from executor
threads; failures are sanitized to ``ValidationError`` without
payloads or exception details.
"""

import asyncio

from .const import READER_TIMEOUT
from .core.errors import ValidationError
from .core.ha_reader import (
    _ENTITY_PATTERN,
    _ENTRY_PATTERN,
    HomeAssistantReader,
)


class NativeHAReader:
    """Thread-safe HA facade used inside executor jobs."""

    def __init__(self, hass):
        self._hass = hass

    def _sync(self, coro):
        future = asyncio.run_coroutine_threadsafe(
            coro, self._hass.loop
        )
        try:
            return future.result(timeout=READER_TIMEOUT)
        except ValidationError:
            raise
        except TimeoutError:
            future.cancel()
            raise ValidationError(
                'The Home Assistant request timed out.'
            ) from None
        except asyncio.CancelledError:
            raise ValidationError(
                'The Home Assistant request was cancelled.'
            ) from None
        except Exception:
            raise ValidationError(
                'A Home Assistant request failed.'
            ) from None

    def configuration(self):
        """Return the HA configuration fields the core validates."""
        return self._sync(self._configuration())

    async def _configuration(self):
        from homeassistant.const import __version__

        config = self._hass.config
        return {
            'version': __version__,
            'currency': config.currency,
            'latitude': config.latitude,
            'longitude': config.longitude,
            'time_zone': str(config.time_zone),
        }

    def require_actions(self, *, needs_tibber):
        """Check registration, not the UI description of an action."""
        self._sync(self._require_actions(needs_tibber))

    async def _require_actions(self, needs_tibber):
        services = self._hass.services
        if not services.has_service('forecast_solar', 'get_forecast'):
            raise ValidationError(
                'The Forecast.Solar forecast action is unavailable.'
            )
        if needs_tibber and not services.has_service(
            'tibber', 'get_prices'
        ):
            raise ValidationError(
                'The Tibber prices action is unavailable.'
            )

    def price_state(self, entity_id):
        """Return one entity state in the /api/states shape."""
        if (
            type(entity_id) is not str
            or _ENTITY_PATTERN.fullmatch(entity_id) is None
        ):
            raise ValidationError('Invalid price entity ID.')
        return self._sync(self._price_state(entity_id))

    async def _price_state(self, entity_id):
        state = self._hass.states.get(entity_id)
        if state is None:
            raise ValidationError(
                'The configured price sensor is unavailable.'
            )
        return {
            'entity_id': state.entity_id,
            'state': state.state,
            'attributes': dict(state.attributes),
        }

    def tibber_prices(self, start, end):
        """Call tibber.get_prices and return its service response."""
        start, end = HomeAssistantReader._window(start, end)
        return self._sync(self._tibber_prices(start, end))

    async def _tibber_prices(self, start, end):
        response = await self._hass.services.async_call(
            'tibber',
            'get_prices',
            {'start': start.isoformat(), 'end': end.isoformat()},
            blocking=True,
            return_response=True,
        )
        if type(response) is not dict:
            raise ValidationError(
                'The Tibber price action response is invalid.'
            )
        return response

    def solar_forecast(self, entry_id, start, end):
        """Call forecast_solar.get_forecast and return its response."""
        if (
            type(entry_id) is not str
            or _ENTRY_PATTERN.fullmatch(entry_id) is None
        ):
            raise ValidationError(
                'Invalid Forecast.Solar config entry ID.'
            )
        start, end = HomeAssistantReader._window(start, end)
        return self._sync(self._solar_forecast(entry_id, start, end))

    async def _solar_forecast(self, entry_id, start, end):
        response = await self._hass.services.async_call(
            'forecast_solar',
            'get_forecast',
            {
                'config_entry': entry_id,
                'start': start.isoformat(),
                'end': end.isoformat(),
                'resolution': 'hourly',
            },
            blocking=True,
            return_response=True,
        )
        if type(response) is not dict:
            raise ValidationError(
                'The Forecast.Solar action response is invalid.'
            )
        return response
