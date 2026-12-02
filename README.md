# Battery (MaxxiCharge CCU V2) Tariff Planner for Home Assistant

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

## Project origins

This Home Assistant integration grew out of **MaxxiChargeV2**, the
original standalone tariff planner for the MaxxiCharge CCU V2. Its
planner core is bundled here; the Home Assistant runtime and sidebar
are specific to this repository.

## What it does (and does not)

- Reads Maxxisun **app-cloud** history/telemetry read-only, exactly
  like the existing recorder/probe CLI — you must explicitly consent
  to read-only app-cloud access during setup.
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

## Files you provide (private, under HA config)

The integration uses `<HA config>/.maxxi_tariff_planner/` with
owner-only (`0700`) directories:

```
.maxxi_tariff_planner/
├── config/
│   ├── planner-inputs.json   # required, version 3, mode 0600
│   ├── app-client-api-key    # required, mode 0600
│   ├── session.json          # required, mode 0600 (confirmed session)
│   └── runtime.json          # optional, created by the panel
└── data/
    ├── recordings.sqlite3    # required for drafts (see below)
    ├── history.sqlite3       # optional history cache
    ├── daily-drafts/
    └── reviews/
```

- `planner-inputs.json` must be a **version 3** document (EPEX Spot /
  Energy-Charts, `market_area DE-LU`, `price_interval_minutes 15`,
  `price_entity_id` = your **Total Price** sensor, e.g.
  `sensor.epex_spot_data_total_price` from the `mampfes/ha_epex_spot`
  integration). `ha_url`/`allow_http` are retained for core
  compatibility; the native reader ignores them and uses HA APIs.
  **No HA token file is needed or read.**
- `recordings.sqlite3` must contain rows for **exactly one device**
  before drafts can be generated — the load forecaster derives the
  device and history from it. A missing, empty or multi-device
  database is reported as `local_setup_or_input_error`; insufficient
  usable history is reported as `forecast_unavailable`. Reuse an
  existing recordings database for that device or let Home Assistant
  collect enough data after setup. Importing app history alone does
  not seed this database.

### Example `planner-inputs.json`

Save this as `config/planner-inputs.json` in the private directory,
not in the checkout. Replace the sensor and Forecast.Solar config
entry ID with yours, and set the battery and PV values for your system.
For example, in Home Assistant's **Developer tools > Template**,
`{{ config_entry_id('sensor.your_forecast_solar_sensor') }}` gives the
entry ID for a sensor belonging to that Forecast.Solar installation.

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

## Installation

### Manual

1. From a checkout or extracted source archive, copy only
   `custom_components/maxxi_tariff_planner` into your Home Assistant
   `custom_components/` directory. Do not upload the ZIP through
   **Add integration**.
2. Create the private directories and prepare the three required files
   as described in [Bootstrap](#bootstrap-for-fresh-users-no-saved-session-yet).
3. Restart Home Assistant.
4. **Settings → Devices & services → Add integration → MaxxiCharge
   Tariff Planner**, tick the read-only app-cloud consent, submit.

   <img src="docs/screenshots/setup-read-only-consent.png" alt="MaxxiCharge setup dialog with the read-only app-cloud consent checkbox" width="480">

5. A **MaxxiCharge** sidebar entry appears (admins only).

   ![MaxxiCharge Tariff Planner with an installed integration entry](docs/screenshots/setup-complete.png)

### HACS (custom repository)

Use the manual install if HACS cannot fetch the repository (for
example, from a private checkout). For a repository HACS can fetch,
add its URL as a custom repository of type **Integration** and install
it. Prepare the private files, restart Home Assistant, then add the
integration as in the manual steps. `hacs.json` sets Home Assistant
2026.11.0 as the minimum.

### Update an existing Docker install

From the updated checkout on the Docker host, copy the integration
files and restart Home Assistant. Replace `homeassistant` with your
container name if needed:

```sh
docker cp custom_components/maxxi_tariff_planner/. \
  homeassistant:/config/custom_components/maxxi_tariff_planner/ &&
docker restart homeassistant
```

If the checkout is on another machine, transfer the integration folder
first and use its path as the source. Leave
`/config/.maxxi_tariff_planner/` untouched; it contains the private
configuration, recordings and attempt history. If the panel still
looks unchanged after the restart, hard-refresh the browser tab. The
panel's **Refresh** button only reloads planner data.

### Offline verification caveat

From the checkout root, run the offline suite without a Home Assistant
instance or device connection:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

The tests use Home Assistant stand-ins. To see the admin panel or verify
an actual installation, run the integration in Home Assistant.

## Bootstrap for fresh users (no saved session yet)

On the Home Assistant host or a Linux environment that can access
its configuration directory, set `HA_CONFIG` to the actual path.
Run the setup as the account that owns the private files in Home
Assistant. Use real paths, not symlinks. Create the directories:

```sh
HA_CONFIG=/path/to/home-assistant/config
PRIVATE="$HA_CONFIG/.maxxi_tariff_planner"
umask 077
install -d -m 0700 "$PRIVATE" "$PRIVATE/config" "$PRIVATE/data" \
  "$PRIVATE/data/daily-drafts" "$PRIVATE/data/reviews"
```

Save your version-3 configuration as `$PRIVATE/config/planner-inputs.json`
and put your own app-client identity in `$PRIVATE/config/app-client-api-key`.
The identity is not included in this repository. Both files must be
owned by the account Home Assistant runs as and have mode `0600`.

If you do not already have a confirmed session for that identity, run
this from the **checkout root**, with the same `PRIVATE` path as above.
The bundled CLI runs without Home Assistant or a separate checkout:

```sh
PYTHONPATH="$PWD/custom_components/maxxi_tariff_planner" \
  python3 -m core probe-energy --allow-live \
  --api-key-file "$PRIVATE/config/app-client-api-key" \
  --session-file "$PRIVATE/config/session.json"
```

The command contacts the app cloud. On a fresh login, enter your
account email and the confirmation code when prompted, and select your
CCU if asked. The confirmed session is stored in `session.json`
(`0600`, not encrypted). Do not share the terminal output or private files.

After adding the integration, its read-only recorder runs once a minute.
Confirm that the panel shows `record ok`, then let it accumulate usable
consumption data for one device. A new install will not necessarily
have a draft on its first day.

If you already have a backup of `recordings.sqlite3` for this device,
restore it to the private `data/` directory before adding the
integration, or while its recorder is stopped. Use a consistent
SQLite backup. `history.sqlite3` is an optional app-history cache;
it does not replace recordings. Do not restore old drafts, reviews or
apply jobs as part of setup. Verify that any reused configuration
points to the current EPEX Total Price sensor and active Forecast.Solar
entries in this Home Assistant instance. Keep CCU control off until
recording and draft generation work, and do not let another automation
write the CCU schedule at the same time.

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

## License and affiliation

The project code in this repository, including the bundled planner core,
is licensed under the [GNU Affero General Public License, version 3
only](LICENSE) (`AGPL-3.0-only`). This notice applies to this repository;
it does not change the license of the separate MaxxiChargeV2 project.

This project is unofficial and is not affiliated with or endorsed by
Maxxihandel GmbH or Maxxisun. Product names identify compatibility only.
The software license does not grant rights to third-party software,
trademarks, APIs or credentials. Keep credentials, device data and
private runtime files out of version control.
