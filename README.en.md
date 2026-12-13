# Battery (MaxxiCharge CCU V2) Tariff Planner for Home Assistant

**English** | [Deutsch](README.md)

A standalone Home Assistant custom integration for the **original
MaxxiCharge CCU V2** (`type: 2`). It plans next-day charge/hold
windows from your recorded consumption history, Forecast.Solar PV
forecasts and an EPEX Spot (Energy-Charts) **Total Price** sensor —
read-only first, with an explicitly opt-in guarded write path.

Requires **Home Assistant >= 2026.11.0** (the vendored planner core
and service contracts are pinned to that generation). No external
Python dependencies; the core is vendored under
`custom_components/maxxi_tariff_planner/core/`.

![Next-day MaxxiCharge draft showing grid prices, solar forecast, charge and hold windows, and an aligned chart of modeled household demand, grid use, and battery energy](docs/screenshots/planner-overview.png)

*Example draft. The charts and costs are modeled estimates, not live measurements or billed costs.*

## What it does (and does not)

- Reads Maxxisun **app-cloud** telemetry to record household consumption.
  Setup requires explicit consent for read-only app-cloud access.
- Attempts one next-day draft per quarter hour from 15:15 through
  22:45 Europe/Berlin. The admin-only **MaxxiCharge** sidebar shows the
  proposed schedule, price/solar chart, CCU status and recent draft
  attempts. A successful draft ends retries for that target date.
- Below the tariff chart, modeled household demand, household grid use
  (excluding battery charging), and battery energy share the same time
  axis. These are draft estimates, not live measurements.
- **Nothing is written to the CCU by default.** In the **MaxxiCharge**
  sidebar, admins can enable **Manual Apply** to review a draft and
  send its schedule to the CCU. **Auto-apply** and **pending-setting
  recovery reboot** are separate settings, both off by default and
  available only with Manual Apply enabled. See
  [Panel configuration](#panel-configuration-section).
- Costs are planner **estimates**, not billed costs; EPEX Total Price
  reflects the surcharges/taxes you configured in Home Assistant and
  is not a verified retail tariff.

## First-time installation

### 1. Check the prerequisites

- The **original MaxxiCharge CCU V2** and access to its Maxxisun app account.
- A **Maxxisun app-client identity** authorized for app-cloud access. This
  is separate from your account email and confirmation code. It is not
  bundled or issued by this integration. If you don't have one, ask
  Maxxisun about supported access before continuing; installing from
  GitHub alone won't let the planner connect to the app cloud.
- Home Assistant **2026.11.0 or later**, configured to use **EUR**.
- [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/)
  configured for your PV installation, with the `forecast_solar.get_forecast`
  action available.
- An EPEX Spot **Total Price** sensor backed by Energy-Charts for **DE-LU**
  with **15-minute** prices, for example from
  [ha_epex_spot](https://github.com/mampfes/ha_epex_spot). Configure your
  surcharges and taxes in that integration.
- Shell access with Python 3 to the Home Assistant configuration
  directory (the directory containing `configuration.yaml`). Run the
  private-file and login commands as the account Home Assistant runs as.

### 2. Install MaxxiCharge Tariff Planner from GitHub

Choose one method:

- **HACS:** Open **HACS > Custom repositories** (in the menu), add
  `https://github.com/sstelmasik/maxxi-tariff-planner-ha` as an
  **Integration**, then find and download **MaxxiCharge Tariff Planner**.
- **Manual:** Download the [GitHub source archive](https://github.com/sstelmasik/maxxi-tariff-planner-ha/archive/refs/heads/main.zip)
  and extract it. Copy the `custom_components/maxxi_tariff_planner/`
  folder into your Home Assistant `custom_components/` directory so
  that `manifest.json` is inside `custom_components/maxxi_tariff_planner/`.

### 3. Create the private configuration

Set `HA_CONFIG` to your actual Home Assistant configuration directory
(for example, `/config` in the Home Assistant container). Use real paths,
not symlinks. In the same shell, run:

```sh
HA_CONFIG=/path/to/home-assistant/config
PRIVATE="$HA_CONFIG/.maxxi_tariff_planner"
umask 077
install -d -m 0700 "$PRIVATE" "$PRIVATE/config" "$PRIVATE/data" \
  "$PRIVATE/data/daily-drafts" "$PRIVATE/data/reviews"
```

Create `$PRIVATE/config/app-client-api-key` with your app-client identity
as its only line. Save the example below as `$PRIVATE/config/planner-inputs.json`,
then replace the price sensor and Forecast.Solar entry ID and adjust the
battery limits and PV values for your system. To find the Forecast.Solar
entry ID, run `{{ config_entry_id('sensor.your_forecast_solar_sensor') }}`
in **Developer Tools > Template** using one of your Forecast.Solar sensors.

```json
{
  "version": 3,
  "ha_url": "http://127.0.0.1:8123",
  "allow_http": true,
  "price_entity_id": "sensor.epex_spot_data_total_price",
  "price_provider": "epex_spot_energy_charts",
  "market_area": "DE-LU",
  "price_interval_minutes": 15,
  "forecast_solar_entries": ["REPLACE_WITH_CONFIG_ENTRY_ID"],
  "pv_entries_are_disjoint": true,
  "battery": {
    "usable_capacity_kwh": 5,
    "reserve_kwh": 0.5,
    "charge_efficiency": 0.9,
    "discharge_efficiency": 0.9,
    "max_discharge_w": 1000,
    "max_battery_charge_w": 1500,
    "max_grid_charge_w": 1950,
    "soc_basis": "fraction_of_usable_capacity_assumption",
    "initial_energy_timing": "hold_received_soc_until_forecast_start",
    "max_initial_offset_seconds": 3600
  },
  "pv": {
    "energy_basis": "ac_equivalent_assumption",
    "energy_factor": 0.9
  }
}
```

Make sure both files are owned by the account Home Assistant runs as:

```sh
chmod 0600 "$PRIVATE/config/app-client-api-key" "$PRIVATE/config/planner-inputs.json"
```

Keep these files out of the repository. `ha_url` and `allow_http` are
schema fields; this integration reads Home Assistant data through its
internal APIs. No Home Assistant token is needed.

### 4. Create the read-only app-cloud session

Run the login command using the installed integration. It contacts the
Maxxisun app cloud but does not write to the CCU:

```sh
PYTHONPATH="$HA_CONFIG/custom_components/maxxi_tariff_planner" \
  python3 -m core probe-energy --allow-live \
  --api-key-file "$PRIVATE/config/app-client-api-key" \
  --session-file "$PRIVATE/config/session.json"
```

Enter your Maxxisun account email and confirmation code, then select your
CCU if prompted. This creates `session.json` with owner-only permissions
(`0600`). It is not encrypted. Do not share private files or a terminal
capture of the login.

### 5. Add the integration in Home Assistant

Restart Home Assistant. Go to **Settings > Devices & services > Add
integration**, select **MaxxiCharge Tariff Planner**, and confirm the
read-only app-cloud consent to finish setting it up.

<img src="docs/screenshots/setup-read-only-consent.png" alt="MaxxiCharge setup dialog with the read-only app-cloud consent checkbox" width="480">

Open **MaxxiCharge** from the sidebar while signed in as an administrator.

![MaxxiCharge Tariff Planner with an installed integration entry](docs/screenshots/setup-complete.png)

### 6. Wait for the first draft

The integration starts recording household consumption once a minute and
creates its own `data/recordings.sqlite3`. Check the sidebar for `record ok`
and leave Home Assistant running so it can collect history for the selected
CCU. On a fresh installation, the planner needs usable readings from the
previous day, so don't expect a draft on the first day. Once it has enough
history and the required prices and solar forecast are available, the first
draft appears during the afternoon or evening planning window (15:15-22:45
Europe/Berlin).

You can review drafts with CCU control off. If no draft appears, check
[Recent draft attempts](#recent-draft-attempts).

## Recent draft attempts

Expand **Recent draft attempts** in the admin sidebar panel to see
the last 10 completed attempts, newest first, with Berlin timestamps,
target dates, and outcomes. **Refresh** updates the list without
running the planner. Input failures show missing price/solar interval
counts or a sanitized error type and code location when available.
Earlier attempts may have no saved diagnostic.

If the panel says `No draft for tomorrow yet`, check the newest attempt
before changing settings. For missing intervals, check the EPEX Total
Price series and the Forecast.Solar forecast. A successful recording
cycle does not mean those planning inputs are ready.

The native Home Assistant integration checks that
`forecast_solar.get_forecast` is registered, not that its UI description
lists a particular set of fields. You can test the read-only action in
**Developer Tools → Actions**. Select the configured Forecast.Solar
entry and request an hourly forecast; a successful response contains
`wh_period`. The planner still validates the returned data.

## Panel configuration section

The collapsible **Planner configuration** section edits every legal
version-3 key (advanced JSON) plus quick controls for the end-of-day
SOC target and the solar forecast bias factor (`pv.forecast_bias_factor`,
`(0,2]`, default `1.0` neutral — a provisional estimate applied once
per hourly Wh, separate from `energy_factor`; missing PV stays
unknown). Saving writes `planner-inputs.json` atomically and only
when the shown revision is unchanged (stale → refresh and retry).
Transport fields cannot be overridden.

CCU control is optional. In the **MaxxiCharge** sidebar:

- **Manual Apply:** Turn on **Enable manual Apply to the CCU** in
  **Planner configuration** and confirm the change. **Apply to CCU**
  sends the reviewed schedule after checking the draft, the supported
  original CCU V2 firmware, and whether the change would interrupt an
  active window or alter the rest of today's schedule. The saved time
  plan repeats daily until replaced. Manual Apply can perform a guarded
  reboot if the new schedule remains pending during verification.
- **Auto-apply:** With Manual Apply enabled, select **Enable auto-apply**
  and click **Save preference**. The preference is saved and defaults
  to off. If enabled before 23:48 Europe/Berlin, Home Assistant queues
  the untouched draft for the next day during that minute. Saving an
  edit or skipping the draft prevents auto-apply. A missed window is
  not retried later.
- **Pending-setting recovery reboot:** This separate opt-in also
  requires Manual Apply. When repeated draft attempts are blocked by
  pending CCU settings, Home Assistant can attempt one guarded reboot
  per Europe/Berlin planning day. That reboot can apply **any** pending
  CCU settings, not just schedule changes.

Saving settings never queues a write by itself. **Edit** and **Skip**
record a review without sending anything to the CCU.

### Planner field reference (version 3)

Every key below lives in `config/planner-inputs.json` and can be
edited through the panel's advanced JSON or the quick controls.
Provider-side settings — EPEX surcharges/taxes inside the price
sensor and PV array geometry — are owned by the respective Home
Assistant integrations (e.g. EPEX Spot, Forecast.Solar) and are
**not** part of this document.

| Key | Meaning | Bounds / values |
| --- | --- | --- |
| `version` | Config schema version | must be `3` |
| `price_entity_id` | EPEX **Total Price** sensor entity | `sensor.*` |
| `price_provider` | Price source identifier | `epex_spot_energy_charts` |
| `market_area` | EPEX delivery area | `DE-LU` |
| `price_interval_minutes` | Sensor interval | `15` |
| `forecast_solar_entries` | Forecast.Solar config entry IDs | non-empty list |
| `pv_entries_are_disjoint` | PV entries share no panels | `true` |
| `no_hold_periods` | Optional times where hold is banned | list of HH:MM ranges |
| `ha_url`, `allow_http` | Transport only, kept for core compatibility | retained; not editable in UI |
| `battery.usable_capacity_kwh` | Usable DC capacity | `> 0` |
| `battery.reserve_kwh` | Energy reserve | `0 … usable_capacity_kwh` |
| `battery.charge_efficiency` / `discharge_efficiency` | Round-trip parts | `(0, 1]` |
| `battery.max_discharge_w` / `max_battery_charge_w` | DC power limits | `> 0` |
| `battery.max_grid_charge_w` | AC grid-charge limit | `0 …` core `MAX_GRID_CHARGE_W` |
| `battery.soc_basis` | SOC interpretation | `fraction_of_usable_capacity_assumption` |
| `battery.initial_energy_timing` | Initial-energy hold | `hold_received_soc_until_forecast_start` |
| `battery.max_initial_offset_seconds` | Receipt-vs-start tolerance | `0 … 3600` |
| `battery.end_soc_target_percent` | Optional end-of-day SOC target | `0 … 100` (v3 only) |
| `battery.state_source` + `capacity_basis` + `reserve_soc_percent` | Optional app-reported storage variant | `app_reported_storage`; capacity `reported_capacity_as_usable_assumption`; timing `hold_received_storage_energy_until_forecast_start`; reserve `0 … 100` (v3 only, replaces the explicit battery keys) |
| `pv.energy_basis` | PV energy interpretation | `ac_equivalent_assumption` |
| `pv.energy_factor` | AC conversion/loss factor | `(0, 1]` |
| `pv.forecast_bias_factor` | Optional solar-forecast correction | `(0, 2]`, default `1.0` neutral (v3 only) |
| `pv.night_zero_basis` + `pv.ha_home_matches_pv_site` | Optional modelled PV night zero | `ha_home_full_hour_below_minus_2_degrees_assumption` or `ha_home_full_quarter_below_minus_2_degrees_assumption`; site match `true` (v3 only) |
| `pv.site_shading_zero_assumption` | Optional shading model | opt-in value (v3 only) |

Exact defaults/bounds come from the vendored core validator
(`core/planning_inputs.py`); the panel shows the current document, so
you always edit what is actually in force.

## Offline tests

From the checkout root, run the offline suite without a Home Assistant
instance or device connection:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

The tests use Home Assistant stand-ins. To see the admin panel or verify
an actual installation, run the integration in Home Assistant.

## License and affiliation

The project code in this repository, including the bundled planner core,
is licensed under the [GNU Affero General Public License, version 3
only](LICENSE) (`AGPL-3.0-only`).

This project is unofficial and is not affiliated with or endorsed by
Maxxihandel GmbH or Maxxisun. Product names identify compatibility only.
The software license does not grant rights to third-party software,
trademarks, APIs or credentials. Keep credentials, device data and
private runtime files out of version control.
