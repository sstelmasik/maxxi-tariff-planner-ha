"""MaxxiCharge tariff planner integration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from . import panel
from .const import DOMAIN
from .core.errors import MaxxiError
from .runtime import PlannerRuntime


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry
) -> bool:
    """Validate the private layout, then start runtime and panel."""
    runtime = PlannerRuntime(hass)
    try:
        await hass.async_add_executor_job(runtime.validate_setup)
        runtime.flags = await hass.async_add_executor_job(
            runtime.load_flags
        )
        await panel.async_register(hass)
    except (MaxxiError, OSError) as error:
        raise ConfigEntryError(
            'MaxxiCharge private files are missing or invalid; '
            'see the integration README.'
        ) from error
    hass.data.setdefault(DOMAIN, {})['runtime'] = runtime
    runtime.start()
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ConfigEntry
) -> bool:
    """Stop timers and remove the panel; refuse while work is active."""
    runtime = hass.data.get(DOMAIN, {}).get('runtime')
    if runtime is None:
        return True
    if not await runtime.async_unload():
        return False
    panel.async_remove(hass)
    hass.data[DOMAIN].pop('runtime')
    return True
