"""Config flow: a single entry gated on explicit read-only consent."""

import voluptuous as vol

from homeassistant import config_entries

from .const import CONF_READONLY_APP_ACCESS, DOMAIN
from .core.errors import MaxxiError
from .runtime import PlannerRuntime


class MaxxiTariffPlannerConfigFlow(
    config_entries.ConfigFlow, domain=DOMAIN
):
    """One integration entry; no credentials are stored in HA."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            if user_input.get(CONF_READONLY_APP_ACCESS) is not True:
                errors['base'] = 'readonly_required'
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                try:
                    await self.hass.async_add_executor_job(
                        PlannerRuntime(self.hass).validate_setup
                    )
                except (MaxxiError, OSError):
                    errors['base'] = 'invalid_private_files'
                else:
                    return self.async_create_entry(
                        title='MaxxiCharge tariff planner',
                        data={CONF_READONLY_APP_ACCESS: True},
                    )
        return self.async_show_form(
            step_id='user',
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_READONLY_APP_ACCESS, default=False
                    ): bool,
                }
            ),
            errors=errors,
        )
