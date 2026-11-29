"""Private-layout fixtures shared by the runtime/panel tests.

Creates a throwaway ``.maxxi_tariff_planner`` tree with owner-only
permissions and synthetic (non-secret) fixture values only.
"""

import hashlib
import os
from pathlib import Path

import fake_ha  # noqa: F401  (stubs must exist before core imports)

from custom_components.maxxi_tariff_planner.core.private_io import (
    write_private_json,
)
from custom_components.maxxi_tariff_planner.core.transport import (
    API_URL,
)

API_KEY = 'synthetic-app-key-123'
DEVICE = 'synthetic-ccu'


def _write_0600(path, data):
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def v3_config():
    """Illustrative version-3 values; nothing from any installation."""
    return {
        'version': 3,
        'ha_url': 'http://127.0.0.1:8123',
        'allow_http': True,
        'price_entity_id': 'sensor.synthetic_epex_total_price',
        'price_provider': 'epex_spot_energy_charts',
        'market_area': 'DE-LU',
        'price_interval_minutes': 15,
        'forecast_solar_entries': ['SYNTHETIC_ARRAY_A'],
        'pv_entries_are_disjoint': True,
        'battery': {
            'usable_capacity_kwh': 5,
            'reserve_kwh': .5,
            'charge_efficiency': .9,
            'discharge_efficiency': .9,
            'max_discharge_w': 1000,
            'max_battery_charge_w': 1500,
            'max_grid_charge_w': 1950,
            'soc_basis': 'fraction_of_usable_capacity_assumption',
            'initial_energy_timing':
                'hold_received_soc_until_forecast_start',
            'max_initial_offset_seconds': 3600,
        },
        'pv': {
            'energy_basis': 'ac_equivalent_assumption',
            'energy_factor': .9,
        },
    }


def make_layout(base_dir):
    """Create the private tree under ``base_dir`` (a Path)."""
    base = Path(base_dir) / '.maxxi_tariff_planner'
    base.mkdir(mode=0o700)
    for sub in ('config', 'data', 'data/daily-drafts', 'data/reviews'):
        (base / sub).mkdir(mode=0o700)
    write_private_json(
        base / 'config' / 'planner-inputs.json', v3_config()
    )
    _write_0600(
        base / 'config' / 'app-client-api-key', API_KEY.encode()
    )
    write_private_json(
        base / 'config' / 'session.json',
        {
            'version': 2,
            'api_url': API_URL,
            'client_id_sha256': hashlib.sha256(
                API_KEY.encode()
            ).hexdigest(),
            'token': 'synthetic-session-token',
            'device_name': DEVICE,
        },
    )
    return base


def make_runtime(base_dir, loop=None):
    """A PlannerRuntime bound to a fresh fake hass and layout."""
    from custom_components.maxxi_tariff_planner.runtime import (
        PlannerRuntime,
    )

    hass = fake_ha.FakeHass(base_dir, loop)
    make_layout(base_dir)
    runtime = PlannerRuntime(hass)
    runtime.validate_setup()
    runtime.flags = runtime.load_flags()
    return runtime, hass
