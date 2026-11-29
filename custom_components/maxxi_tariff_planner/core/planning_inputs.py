"""Pure, explicit normalization of published HA input contracts and app SOC."""

from __future__ import annotations

import copy
import re
from datetime import UTC, datetime, time, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo

from .cache import validate_device_name
from .client import BatterySnapshot, TelemetrySnapshot
from .diagnostics import build_telemetry_report
from .dry_run import (
    DEFAULT_END_SOC_TARGET_PERCENT, DEFAULT_NO_HOLD_PERIODS,
    _forecast_slots, _positive, _scenario, validate_no_hold_periods,
)
from .errors import ValidationError
from .load_model import MAX_GRID_CHARGE_W, _number, _utc
from .manual_schedule import build_manual_schedule_reference
from .solar_geometry import (
    ALTITUDE_MARGIN_DEGREES, NIGHT_THRESHOLD_DEGREES, SITE_SHADING_WINDOW_MINUTES,
    SUNRISE_SUNSET_ELEVATION_DEGREES, modeled_night_hours, modeled_night_quarters,
    site_shading_quarters,
)
from .telemetry_mapping import STORAGE_FIELD_SPECS

_QUARTER = timedelta(minutes=15)
_HOUR = timedelta(hours=1)
_CONFIG_KEYS = {
    "version", "ha_url", "allow_http", "price_entity_id", "tibber_home",
    "tibber_interval_minutes", "forecast_solar_entry", "battery", "pv",
}
_MULTI_CONFIG_KEYS = (_CONFIG_KEYS - {"forecast_solar_entry"}) | {
    "forecast_solar_entries", "pv_entries_are_disjoint",
}
_EPEX_CONFIG_KEYS = (
    _MULTI_CONFIG_KEYS - {"tibber_home", "tibber_interval_minutes"}
) | {
    "price_provider", "market_area", "price_interval_minutes",
}
_EPEX_PROVIDER = "epex_spot_energy_charts"
_PV_NIGHT_BASIS = "ha_home_full_hour_below_minus_2_degrees_assumption"
_PV_NIGHT_QUARTER_BASIS = "ha_home_full_quarter_below_minus_2_degrees_assumption"
_PV_NIGHT_BASES = (_PV_NIGHT_BASIS, _PV_NIGHT_QUARTER_BASIS)
_PV_SHADING_OPT_IN = "site_shading_zero_assumption"
_BATTERY_NUMBERS = {
    "usable_capacity_kwh", "reserve_kwh", "charge_efficiency",
    "discharge_efficiency", "max_discharge_w", "max_battery_charge_w",
    "max_grid_charge_w", "max_initial_offset_seconds",
}
_APP_BATTERY_SOURCE = "app_reported_storage"
_APP_BATTERY_KEYS = (_BATTERY_NUMBERS - {"usable_capacity_kwh"}) | {
    "state_source", "capacity_basis", "initial_energy_timing",
}
_CONFIGURED_BATTERY_NOTES = (
    "Configured usable DC capacity is not inferred from app storage rows.",
    "Initial DC energy assumes app SOC is proportional to configured usable capacity.",
    "SOC is explicitly assumed unchanged from receipt until forecast start.",
)
_APP_BATTERY_NOTES = (
    "Capacity and stored energy sum selected-device storage rows as in the original app.",
    "App-reported capacity is used as usable DC model capacity by explicit assumption, "
    "not as independently verified usable capacity.",
    "App-reported stored energy is used directly as usable DC inventory by assumption, "
    "not reconstructed from live SOC or battery model names.",
    "Stored energy is assumed unchanged from storage receipt until forecast start.",
    "Reserve, efficiencies and maximum powers remain explicit settings; instantaneous "
    "power readings do not establish maximum rates.",
)
_NOTES = (
    "Read-only input snapshot; no device commands were generated.",
    "HA receipt time does not establish provider generation time or freshness.",
    "Forecast.Solar is cached weather-based production, not measured surplus.",
    "PV Wh is converted once to AC-equivalent kWh using a configured factor.",
    "Missing price/PV periods remain unknown, including absent nighttime periods.",
    "PV and hourly household energy are allocated uniformly to quarter hours.",
    *_CONFIGURED_BATTERY_NOTES,
    "App-reported storage rows are not verified physical battery counts.",
    "Physical energy boundaries, efficiencies and future SOC remain unverified.",
)


def _shape(value, keys, message):
    if type(value) is not dict or set(value) != keys:
        raise ValidationError(message)


def _text(value, *, maximum=256):
    if (
        type(value) is not str or not 1 <= len(value) <= maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValidationError("A bounded input identifier is required.")
    return value


def validate_input_config(document) -> dict:
    if (
        type(document) is not dict
        or type(document.get("version")) is not int
        or document["version"] not in (1, 2, 3)
    ):
        raise ValidationError("Unsupported planner input configuration version.")
    if document["version"] == 3 and "price_sensor_is_raw_market" in document:
        raise ValidationError(
            "EPEX now requires a Total Price sensor; update "
            "price_entity_id and remove price_sensor_is_raw_market."
        )
    _shape(
        document, {
            1: _CONFIG_KEYS, 2: _MULTI_CONFIG_KEYS,
            3: _EPEX_CONFIG_KEYS | ({"no_hold_periods"} & document.keys()),
        }[document["version"]],
        "A versioned planner input configuration is required.",
    )
    _text(document["ha_url"], maximum=2048)
    if type(document["allow_http"]) is not bool:
        raise ValidationError("An explicit HA HTTP permission is required.")
    entity = document["price_entity_id"]
    if type(entity) is not str or not re.fullmatch(r"sensor\.[a-z0-9_]+", entity):
        raise ValidationError("A configured price sensor identifier is required.")
    if document["version"] == 1:
        entries = [document["forecast_solar_entry"]]
    else:
        entries = document["forecast_solar_entries"]
        if (
            type(entries) is not list or not 1 <= len(entries) <= 4
            or document["pv_entries_are_disjoint"] is not True
        ):
            raise ValidationError("Select one to four explicitly disjoint PV configuration entries.")
    if any(
        type(entry) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", entry)
        for entry in entries
    ):
        raise ValidationError("Valid Forecast.Solar configuration entry identifiers are required.")
    if len(set(entries)) != len(entries):
        raise ValidationError("Duplicate PV configuration entries would double-count production.")
    if document["version"] == 3:
        validate_no_hold_periods(document.get("no_hold_periods", DEFAULT_NO_HOLD_PERIODS))
        if (
            document["price_provider"] != _EPEX_PROVIDER
            or document["market_area"] != "DE-LU"
            or type(document["price_interval_minutes"]) is not int
            or document["price_interval_minutes"] != 15
        ):
            raise ValidationError(
                "EPEX requires declared Energy-Charts DE-LU, 15-minute Total Price data."
            )
    else:
        if document["tibber_home"] is not None:
            _text(document["tibber_home"])
        if (
            type(document["tibber_interval_minutes"]) is not int
            or document["tibber_interval_minutes"] not in (15, 30, 60)
        ):
            raise ValidationError("Explicit Tibber interval minutes must be 15, 30 or 60.")
    battery = document["battery"]
    optional_battery_keys = set()
    if document["version"] == 3 and type(battery) is dict and "end_soc_target_percent" in battery:
        optional_battery_keys.add("end_soc_target_percent")
        _number(battery["end_soc_target_percent"], minimum=0, maximum=100)
    automatic = type(battery) is dict and "state_source" in battery
    if automatic:
        keys = _APP_BATTERY_KEYS
        if "reserve_soc_percent" in battery:
            keys = (keys - {"reserve_kwh"}) | {"reserve_soc_percent"}
        _shape(
            battery, keys | optional_battery_keys,
            "Explicit app-reported battery options and assumptions are required.",
        )
        if (
            document["version"] != 3
            or battery["state_source"] != _APP_BATTERY_SOURCE
            or battery["capacity_basis"] != "reported_capacity_as_usable_assumption"
            or battery["initial_energy_timing"]
            != "hold_received_storage_energy_until_forecast_start"
        ):
            raise ValidationError("App-reported storage requires version 3 and explicit model assumptions.")
    else:
        _shape(
            battery, _BATTERY_NUMBERS | {"soc_basis", "initial_energy_timing"} | optional_battery_keys,
            "Explicit battery options and SOC assumptions are required.",
        )
        if (
            battery["soc_basis"] != "fraction_of_usable_capacity_assumption"
            or battery["initial_energy_timing"] != "hold_received_soc_until_forecast_start"
        ):
            raise ValidationError("Explicit supported SOC basis and timing assumptions are required.")
        _positive(battery["usable_capacity_kwh"])
    for key in ("max_discharge_w", "max_battery_charge_w"):
        _positive(battery[key])
    for key in ("charge_efficiency", "discharge_efficiency"):
        _positive(battery[key], maximum=1)
    if automatic and "reserve_soc_percent" in battery:
        _number(battery["reserve_soc_percent"], minimum=0, maximum=100)
    else:
        _number(
            battery["reserve_kwh"], minimum=0,
            maximum=None if automatic else battery["usable_capacity_kwh"],
        )
    _number(battery["max_grid_charge_w"], minimum=0, maximum=MAX_GRID_CHARGE_W)
    _number(battery["max_initial_offset_seconds"], minimum=0, maximum=3600)
    pv_keys = {"energy_basis", "energy_factor"}
    pv = document["pv"]
    night_mode = type(pv) is dict and (
        "night_zero_basis" in pv or "ha_home_matches_pv_site" in pv
    )
    if night_mode:
        pv_keys |= {"night_zero_basis", "ha_home_matches_pv_site"}
    shading_mode = type(pv) is dict and _PV_SHADING_OPT_IN in pv
    if shading_mode:
        pv_keys.add(_PV_SHADING_OPT_IN)
    if (
        document["version"] == 3 and type(pv) is dict
        and "forecast_bias_factor" in pv
    ):
        pv_keys.add("forecast_bias_factor")
        _positive(pv["forecast_bias_factor"], maximum=2)
    _shape(
        pv, pv_keys,
        "An explicit PV conversion basis and factor are required.",
    )
    if night_mode and (
        document["version"] != 3 or pv["night_zero_basis"] not in _PV_NIGHT_BASES
        or pv["ha_home_matches_pv_site"] is not True
    ):
        raise ValidationError("Nighttime PV modeling requires version 3 and explicit site/model assumptions.")
    if shading_mode and (
        pv[_PV_SHADING_OPT_IN] is not True or pv.get("night_zero_basis") != _PV_NIGHT_QUARTER_BASIS
    ):
        raise ValidationError("Site shading requires explicit opt-in and quarter-hour night modeling.")
    if document["pv"]["energy_basis"] != "ac_equivalent_assumption":
        raise ValidationError("An explicit AC-equivalent PV assumption is required.")
    _positive(document["pv"]["energy_factor"], maximum=1)
    return copy.deepcopy(document)


def daily_draft_horizon(now):
    """Bridge from the next UTC hour into the full next Berlin calendar day."""
    now = _utc(now)
    berlin = ZoneInfo("Europe/Berlin")
    tomorrow = now.astimezone(berlin).date() + timedelta(days=1)
    start = now.replace(minute=0, second=0, microsecond=0) + _HOUR
    target_start = datetime.combine(tomorrow, time.min, berlin).astimezone(UTC)
    end = datetime.combine(tomorrow + timedelta(days=1), time.min, berlin).astimezone(UTC)
    return start, target_start, end


def validate_input_forecast(forecast, *, now, config=None, daily_draft=False):
    now = _utc(now)
    if (
        type(forecast) is not dict
        or forecast.get("kind") != "maxxi_load_forecast_v1"
        or forecast.get("status") != "estimated"
    ):
        raise ValidationError("A complete estimated household forecast is required.")
    slots = _forecast_slots(forecast, "upper")
    start, end = slots[0][0], slots[-1][1]
    if start < now or end - start > timedelta(hours=168):
        raise ValidationError("Planner inputs require a future forecast of at most 168 hours.")
    if daily_draft:
        if config is None or config["version"] != 3:
            raise ValidationError("Next-day drafts require EPEX configuration version 3.")
        required_start, _, required_end = daily_draft_horizon(now)
        if (start, end) != (required_start, required_end):
            raise ValidationError("A next-day draft must cover the bridge and all of tomorrow in Europe/Berlin.")
    elif config is not None and config["version"] == 3:
        next_hour = now.replace(minute=0, second=0, microsecond=0) + _HOUR
        if start != next_hour or end - start != timedelta(hours=24):
            raise ValidationError(
                "EPEX planning requires 24 complete hours starting at the next full UTC hour."
            )
    return start, end


def preflight_planning_inputs(forecast, config, *, now, daily_draft=False) -> dict:
    """Validate local inputs and defer EPEX acquisition before publication time."""
    config = validate_input_config(config)
    now = _utc(now)
    start, end = validate_input_forecast(forecast, now=now, config=config, daily_draft=daily_draft)
    result = {
        "kind": "maxxi_planner_inputs_v1", "version": 1,
        "status": "insufficient_data", "read_only": True,
        "device_commands_generated": False, "prepared_at": now.isoformat(),
        "start": start.isoformat(), "end": end.isoformat(),
        "scenario": None, "missing_quarters": [], "assumptions": list(_NOTES),
        "sources": {}, "known_price_quarters": 0, "known_pv_quarters": 0,
        "physical_semantics_verified": False,
    }
    if config["battery"].get("state_source") == _APP_BATTERY_SOURCE:
        result["battery_state_source"] = _APP_BATTERY_SOURCE
        result["assumptions"] = [
            note for note in result["assumptions"]
            if note not in _CONFIGURED_BATTERY_NOTES
        ] + list(_APP_BATTERY_NOTES)
    night_basis = config["pv"].get("night_zero_basis")
    if night_basis in _PV_NIGHT_BASES:
        period = "whole-quarter" if night_basis == _PV_NIGHT_QUARTER_BASIS else "whole-hour"
        shading = config["pv"].get(_PV_SHADING_OPT_IN) is True
        result["assumptions"] = [
            note for note in result["assumptions"]
            if note != "Missing price/PV periods remain unknown, including absent nighttime periods."
        ] + [
            ("Missing prices and PV outside the enabled model windows remain unknown. "
             if shading else "Missing prices and daylight or twilight PV remain unknown. ")
            + "Explicitly acknowledged "
            f"{period} nighttime zeros may be derived from the HA home solar-position "
            "model, not returned provider observations.",
            "The HA home location is declared to match both PV arrays; this is not "
            "automatically verified against Forecast.Solar entry coordinates.",
        ]
        if shading:
            result["assumptions"].append(
                "Missing PV within one hour of modeled sunrise or sunset may be set to zero "
                "by an explicit site-shading assumption; this is not measured or provider data."
            )
    if config["version"] != 3:
        return result
    local = now.astimezone(ZoneInfo("Europe/Berlin"))
    eligible = time(15, 15) <= local.time() < time(23) if daily_draft else local.time() > time(15)
    if daily_draft:
        _, target_start, target_end = daily_draft_horizon(now)
        result["no_hold_periods"] = validate_no_hold_periods(
            config.get("no_hold_periods", DEFAULT_NO_HOLD_PERIODS),
        )
        result["end_soc_target_percent"] = config["battery"].get(
            "end_soc_target_percent", DEFAULT_END_SOC_TARGET_PERCENT,
        )
        result["daily_draft_target"] = {
            "timezone": "Europe/Berlin",
            "start": target_start.isoformat(), "end": target_end.isoformat(),
        }
    result.update({
        "input_config_version": 3,
        "price_basis": "epex_total_price",
        "retail_tariff_verified": False,
        "planning_policy": {
            "timezone": "Europe/Berlin", "after_local_time": "15:15:00" if daily_draft else "15:00:00",
            "suggested_first_attempt": "15:15:00" if daily_draft else "15:05:00",
            "eligible": eligible,
            "horizon": (
                "next_full_utc_hour_through_next_local_day"
                if daily_draft else "next_full_utc_hour_24_elapsed_hours"
            ),
            "market_dates": [
                local.date().isoformat(),
                (local.date() + timedelta(days=1)).isoformat(),
            ],
        },
    })
    result["sources"]["prices"] = {
        "provider": _EPEX_PROVIDER, "acquisition": "ha_sensor_attributes",
        "entity_id": config["price_entity_id"], "market_area": "DE-LU",
        "currency": "EUR", "input_unit": "\u20ac/kWh", "unit": "EUR/kWh",
        "interval_minutes": 15, "price_basis": "epex_total_price",
        "retail_tariff_verified": False, "source_generated_at": None,
        "source_selection_verification": "user_declaration_not_registry_verified",
    }
    result["assumptions"].extend((
        "Energy-Charts, DE-LU and Total Price selection are user declarations, "
        "not automatically verified against the HA entity registry.",
        "EPEX Total Price reflects configured per-kWh surcharges and tax. "
        "Modelled costs are tariff estimates, not billed costs or savings.",
        "The publication clock is only an earliest planning gate, not proof of price availability.",
    ))
    if not eligible:
        result["deferred_reason"] = (
            "daily_draft_window_closed"
            if daily_draft and local.time() >= time(23) else "before_publication_window"
        )
        cursor = start
        while cursor < end:
            result["missing_quarters"].append({
                "start": cursor.isoformat(), "end": (cursor + _QUARTER).isoformat(),
                "sources": ["price", "pv", "battery"],
            })
            cursor += _QUARTER
    return result


def _ha_configuration(configuration):
    if type(configuration) is not dict:
        raise ValidationError("HA configuration metadata is unavailable.")
    version = configuration.get("version")
    match = re.fullmatch(r"(\d{4})\.(\d{1,2})\.(\d+)", version) if type(version) is str else None
    if (
        match is None or tuple(map(int, match.groups()[:2])) < (2026, 11)
        or not 1 <= int(match.group(2)) <= 12
    ):
        raise ValidationError("The verified Forecast.Solar contract requires stable HA 2026.11 or newer.")
    if configuration.get("currency") != "EUR":
        raise ValidationError("Only an explicitly verified EUR HA configuration is supported.")
    return version


def validate_ha_capabilities(configuration, services, *, price_provider="tibber") -> None:
    _ha_configuration(configuration)
    if price_provider not in ("tibber", _EPEX_PROVIDER):
        raise ValidationError("Unsupported planner price provider.")
    if type(services) is not list:
        raise ValidationError("HA data action capabilities are unavailable.")
    required = {
        ("forecast_solar", "get_forecast"): {"config_entry", "start", "end", "resolution"},
    }
    if price_provider == "tibber":
        required[("tibber", "get_prices")] = {"start", "end"}
    for row in services:
        if type(row) is not dict or type(row.get("services")) is not dict:
            continue
        domain = row.get("domain")
        for (wanted_domain, action), fields in tuple(required.items()):
            if domain != wanted_domain:
                continue
            definition = row["services"].get(action)
            if (
                type(definition) is dict and type(definition.get("fields")) is dict
                and fields <= set(definition["fields"])
            ):
                del required[(wanted_domain, action)]
    if required:
        raise ValidationError("Install the configured provider's supported HA data actions first.")


def _epex_intervals(state, config):
    if (
        type(state) is not dict or state.get("entity_id") != config["price_entity_id"]
        or type(state.get("attributes")) is not dict
        or state["attributes"].get("unit_of_measurement") != "\u20ac/kWh"
        or type(state.get("state")) is not str
    ):
        raise ValidationError("The declared EPEX Total Price sensor must report euro/kWh.")
    if state["state"] in ("unknown", "unavailable"):
        return []
    try:
        _number(float(state["state"]))
    except (TypeError, ValueError, OverflowError):
        raise ValidationError("The current EPEX Total Price sensor is invalid.") from None
    rows = state["attributes"].get("data", [])
    if type(rows) is not list or len(rows) > 1024:
        raise ValidationError("The EPEX Total Price interval series is invalid.")
    intervals = []
    for row in rows:
        if type(row) is not dict or not {
            "start_time", "end_time", "price_per_kwh",
        } <= set(row):
            raise ValidationError("Invalid EPEX Total Price interval.")
        start, end = _utc(row["start_time"]), _utc(row["end_time"])
        if (
            start.minute % 15 or start.second or start.microsecond
            or end - start != _QUARTER
        ):
            raise ValidationError("EPEX intervals must be explicit complete quarter hours.")
        value = row["price_per_kwh"]
        intervals.append((start, end, None if value is None else _number(value)))
    intervals.sort(key=lambda row: row[0])
    if any(a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
        raise ValidationError("Duplicate or overlapping EPEX price periods are unsupported.")
    return intervals


def _price_intervals(response, state, config):
    if (
        type(state) is not dict or state.get("entity_id") != config["price_entity_id"]
        or type(state.get("attributes")) is not dict
        or state["attributes"].get("unit_of_measurement") != "EUR/kWh"
        or type(state.get("state")) is not str
    ):
        raise ValidationError("The configured Tibber price sensor must explicitly report EUR/kWh.")
    try:
        _number(float(state["state"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValidationError("The current Tibber price sensor is unavailable.") from None
    prices = response.get("prices") if type(response) is dict else None
    if type(prices) is not dict or not prices:
        raise ValidationError("The Tibber price response is unavailable.")
    home = config["tibber_home"]
    if home is None:
        if len(prices) != 1:
            raise ValidationError("Select one Tibber home explicitly.")
        home = next(iter(prices))
    _text(home)
    rows = prices.get(home)
    if type(rows) is not list or len(rows) > 1024:
        raise ValidationError("The selected Tibber home has no supported price series.")
    intervals = []
    duration = timedelta(minutes=config["tibber_interval_minutes"])
    for row in rows:
        if type(row) is not dict or not {"start_time", "price"} <= set(row):
            raise ValidationError("Invalid Tibber price interval.")
        start = _utc(row["start_time"])
        if start.minute % 15 or start.second or start.microsecond:
            raise ValidationError("Tibber price starts must align to quarter hours.")
        intervals.append((start, start + duration, _number(row["price"])))
    intervals.sort()
    if any(a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
        raise ValidationError("Duplicate or overlapping Tibber price periods are unsupported.")
    return home, intervals


def _pv_hours(response, config):
    values = response.get("wh_period") if type(response) is dict else None
    if type(values) is not dict or len(values) > 256:
        raise ValidationError("The hourly Forecast.Solar energy series is unavailable.")
    pv = config["pv"]
    factor = Fraction(str(pv["energy_factor"])) * Fraction(
        str(pv.get("forecast_bias_factor", 1.0))
    )
    result = {}
    for stamp, energy in values.items():
        start = _utc(stamp)
        if start.minute or start.second or start.microsecond or start in result:
            raise ValidationError("PV periods must have unique complete UTC-hour starts.")
        value = _number(energy, minimum=0)
        result[start] = Fraction(str(value)) * factor / 1000
    return result


def _pv_sources(response, config):
    if config["version"] == 1:
        entry = config["forecast_solar_entry"]
        return {entry: _pv_hours(response, config)}
    entries = config["forecast_solar_entries"]
    if type(response) is not dict or set(response) != set(entries):
        raise ValidationError("Every selected PV entry requires exactly one matching response.")
    return {entry: _pv_hours(response[entry], config) for entry in entries}


def _pv_with_night_model(pv, config, ha_config, start, end):
    basis = config["pv"].get("night_zero_basis")
    derived_quarters = {entry: set() for entry in pv}
    if basis not in _PV_NIGHT_BASES:
        return derived_quarters, None
    quarter_mode = basis == _PV_NIGHT_QUARTER_BASIS
    classify = modeled_night_quarters if quarter_mode else modeled_night_hours
    night, status = classify(start, end, ha_config)
    timestamps_key = (
        "derived_zero_quarter_starts_by_entry" if quarter_mode else "derived_zero_hours_by_entry"
    )
    metadata = {
        "basis": basis, "algorithm": "noaa_solar_position",
        "resolution_minutes": 15 if quarter_mode else 60,
        "site_basis": "ha_home_location_user_acknowledged",
        "threshold_degrees": NIGHT_THRESHOLD_DEGREES,
        "altitude_margin_degrees": ALTITUDE_MARGIN_DEGREES,
        "status": status,
        "provider_known_quarters_by_entry": {
            entry: 4 * sum(start <= hour < end for hour in hours)
            for entry, hours in pv.items()
        },
        "derived_zero_quarters_by_entry": {entry: 0 for entry in pv},
        timestamps_key: {entry: [] for entry in pv},
    }
    if status != "available":
        return derived_quarters, metadata
    # Hourly energy can only contradict the model if the whole hour is dark.
    def fully_dark(hour):
        if quarter_mode:
            return all(hour + index * _QUARTER in night for index in range(4))
        return hour in night

    if any(value > 0 and fully_dark(hour) for hours in pv.values() for hour, value in hours.items()):
        metadata["status"] = "conflicting_positive_forecast"
        return derived_quarters, metadata
    for entry, hours in pv.items():
        if quarter_mode:
            quarters = {
                stamp for stamp in night
                if stamp.replace(minute=0) not in hours
            }
            derived = quarters
        else:
            derived = night - hours.keys()
            quarters = {
                hour + index * _QUARTER for hour in derived for index in range(4)
            }
        derived_quarters[entry] = quarters
        metadata[timestamps_key][entry] = [stamp.isoformat() for stamp in sorted(derived)]
        metadata["derived_zero_quarters_by_entry"][entry] = len(quarters)
    metadata["status"] = (
        "applied" if any(metadata["derived_zero_quarters_by_entry"].values())
        else "no_missing_night_quarters" if quarter_mode else "no_missing_night_hours"
    )
    return derived_quarters, metadata


def _pv_with_site_shading(pv, ha_config, start, end, night_quarters, night_status):
    derived = {entry: set() for entry in pv}
    if night_status == "conflicting_positive_forecast":
        windows, status = set(), night_status
    else:
        windows, status = site_shading_quarters(start, end, ha_config)
    if status == "available":
        for entry, hours in pv.items():
            derived[entry] = {
                stamp for stamp in windows - night_quarters[entry]
                if stamp.replace(minute=0) not in hours
            }
        status = "applied" if any(derived.values()) else "no_missing_shading_quarters"
    return derived, {
        "basis": _PV_SHADING_OPT_IN,
        "algorithm": "noaa_solar_position",
        "solar_crossing_elevation_degrees": SUNRISE_SUNSET_ELEVATION_DEGREES,
        "window_minutes_each_side": SITE_SHADING_WINDOW_MINUTES,
        "status": status,
        "derived_zero_quarters_by_entry": {entry: len(stamps) for entry, stamps in derived.items()},
        "derived_zero_quarter_starts_by_entry": {
            entry: [stamp.isoformat() for stamp in sorted(stamps)]
            for entry, stamps in derived.items()
        },
    }


def _reported_storage_state(storage):
    data = storage.data
    if type(data) not in (list, tuple) or not 1 <= len(data) <= 256:
        raise ValidationError("Complete selected-device storage rows are required.")
    specs = {name: (index, divisor) for name, index, _unit, divisor in STORAGE_FIELD_SPECS}
    capacity, energy = Fraction(0), Fraction(0)
    for row in data:
        if type(row) not in (list, tuple):
            raise ValidationError("Complete selected-device storage rows are required.")
        values = {}
        for name in ("capacity", "stored_energy"):
            index, divisor = specs[name]
            if index >= len(row):
                raise ValidationError("Every storage row requires reported capacity and energy.")
            values[name] = Fraction(str(_number(row[index], minimum=0))) / divisor
        if values["capacity"] <= 0 or values["stored_energy"] > values["capacity"]:
            raise ValidationError("Each storage row requires positive capacity and energy within capacity.")
        capacity += values["capacity"]
        energy += values["stored_energy"]
    return float(capacity), float(energy), float(energy / capacity * 100)


def _battery_state(live, storage, config, *, now, start):
    if not isinstance(live, TelemetrySnapshot) or not isinstance(storage, BatterySnapshot):
        raise ValidationError("Mapped app live and storage snapshots are required.")
    if live.device_name != storage.device_name:
        raise ValidationError("Battery input snapshots must belong to the selected device.")
    validate_device_name(live.device_name)
    received = _utc(live.received_at)
    storage_received = _utc(storage.received_at)
    if any(
        stamp > now or now - stamp > timedelta(seconds=300)
        for stamp in (received, storage_received)
    ):
        raise ValidationError("App receipt times are future or older than five minutes.")
    automatic = config["battery"].get("state_source") == _APP_BATTERY_SOURCE
    initial_received = storage_received if automatic else received
    if not timedelta(0) <= start - initial_received <= timedelta(
        seconds=config["battery"]["max_initial_offset_seconds"]
    ):
        raise ValidationError("The app battery-state receipt is too far from the forecast initial boundary.")
    report = build_telemetry_report(live, storage)
    rows = []
    for row in report["storage"]["rows"]:
        rows.append({
            "row_index": row["row_index"], "status": row["status"],
            "fields": [
                field for field in row["fields"]
                if field["name"] in ("capacity", "stored_energy", "soc")
            ],
        })
    if automatic:
        capacity, energy, percent = _reported_storage_state(storage)
        options = config["battery"]
        if "reserve_soc_percent" in options:
            reserve_percent = _number(options["reserve_soc_percent"], minimum=0, maximum=100)
            reserve = float(Fraction(str(capacity)) * Fraction(str(reserve_percent)) / 100)
            reserve_metadata = {
                "reserve_basis": "percent_of_reported_capacity",
                "reserve_soc_percent": reserve_percent, "reserve_kwh": reserve,
            }
        else:
            reserve = _number(options["reserve_kwh"], minimum=0, maximum=capacity)
            reserve_metadata = {"reserve_basis": "configured_kwh", "reserve_kwh": reserve}
        return capacity, energy, reserve, {
            "device": live.device_name, "state_source": _APP_BATTERY_SOURCE,
            "capacity_basis": config["battery"]["capacity_basis"],
            "reported_capacity_kwh": capacity, "reported_stored_energy_kwh": energy,
            "model_usable_capacity_kwh": capacity, "initial_energy_kwh": energy,
            "soc_percent": percent,
            "soc_basis": "sum_reported_stored_energy_over_sum_reported_capacity",
            "source_row_count": len(rows),
            "aggregation": "sum_selected_device_storage_rows_like_app",
            "received_at": storage_received.isoformat(), "observed_at": None,
            "live_received_at": received.isoformat(),
            "storage_received_at": storage_received.isoformat(),
            "storage_status": report["storage"]["status"],
            "app_reported_storage_rows": rows, "physical_semantics_verified": False,
            **reserve_metadata,
        }
    soc = next(row for row in report["live"]["fields"] if row["name"] == "soc")
    if soc["status"] != "available":
        raise ValidationError("The app SOC is unavailable; it cannot be replaced with zero.")
    percent = _number(soc["value"], minimum=0, maximum=100)
    capacity = config["battery"]["usable_capacity_kwh"]
    energy = float(Fraction(str(capacity)) * Fraction(str(percent)) / 100)
    return capacity, energy, config["battery"]["reserve_kwh"], {
        "device": live.device_name, "soc_percent": percent,
        "received_at": received.isoformat(), "observed_at": None,
        "initial_energy_kwh": energy, "configured_usable_capacity_kwh": capacity,
        "storage_status": report["storage"]["status"],
        "app_reported_storage_rows": rows,
        "storage_received_at": storage_received.isoformat(),
    }


def build_planning_inputs(
    forecast, config, ha_config, price_state, price_response, pv_response,
    live, storage, *, now, device_config=None, device_received_at=None, daily_draft=False,
) -> dict:
    config = validate_input_config(config)
    now = _utc(now)
    result = preflight_planning_inputs(forecast, config, now=now, daily_draft=daily_draft)
    if result.get("deferred_reason") is not None:
        return result
    start, end = _utc(result["start"]), _utc(result["end"])
    version = _ha_configuration(ha_config)
    if config["version"] == 3:
        if price_response is not None:
            raise ValidationError("EPEX prices must come only from the configured sensor attributes.")
        prices = _epex_intervals(price_state, config)
    else:
        home, prices = _price_intervals(price_response, price_state, config)
        result["sources"]["prices"] = {
            "action": "tibber.get_prices", "home": home,
            "currency": "EUR", "unit": "EUR/kWh",
            "interval_minutes": config["tibber_interval_minutes"],
        }
    pv = _pv_sources(pv_response, config)
    night_quarters, night_model = _pv_with_night_model(pv, config, ha_config, start, end)
    capacity, initial, reserve, battery = _battery_state(live, storage, config, now=now, start=start)
    reference_start = start
    if daily_draft:
        reference_start = _utc(result["daily_draft_target"]["start"])
        result["daily_draft_bridge_reference"] = build_manual_schedule_reference(
            device_config, expected_device=live.device_name, start=start,
            end=reference_start, now=now,
            received_at=device_received_at, allow_no_plan=True,
        )
    result["manual_schedule_reference"] = build_manual_schedule_reference(
        device_config, expected_device=live.device_name, start=reference_start, end=end,
        now=now, received_at=device_received_at,
    )
    result["sources"].update({
        "ha_version": version, "ha_received_at": now.isoformat(),
        "ha_source_observed_at": None,
        "pv": {
            "action": "forecast_solar.get_forecast",
            "resolution": "hourly", "timestamp_basis": "period_start",
            "input_unit": "Wh", "output_basis": config["pv"],
            "source_generated_at": None,
        },
        "battery": battery,
        "load_forecast_training_hour_count": forecast.get("training_hour_count"),
    })
    pv_metadata = result["sources"]["pv"]
    if "forecast_bias_factor" in config["pv"]:
        result["pv_forecast_bias_factor"] = (
            config["pv"]["forecast_bias_factor"]
        )
        result["assumptions"].append(
            "The Forecast.Solar bias factor is a configured estimate, "
            "not measured PV."
        )
    if night_model is not None:
        pv_metadata["night_zero_model"] = night_model
        if any(night_model["derived_zero_quarters_by_entry"].values()):
            result["pv_night_zero_modeled"] = True
    shading_quarters = {entry: set() for entry in pv}
    if config["pv"].get(_PV_SHADING_OPT_IN) is True:
        shading_quarters, shading_model = _pv_with_site_shading(
            pv, ha_config, start, end, night_quarters, night_model["status"],
        )
        pv_metadata["site_shading_model"] = shading_model
        if any(shading_quarters.values()):
            result["pv_site_shading_zero_modeled"] = True
    if config["version"] == 1:
        pv_metadata["config_entry"] = config["forecast_solar_entry"]
    else:
        result["input_config_version"] = config["version"]
        pv_metadata.update({
            "config_entries": list(pv),
            "aggregation": "sum_declared_disjoint_entries",
            "disjoint_entries_acknowledged": True,
            "known_quarters_by_entry": {entry: 0 for entry in pv},
        })
        result["assumptions"].append(
            "PV entries are declared disjoint by configuration; physical nonoverlap "
            "is not verified automatically, and every entry requires period coverage "
            "from provider data or an explicitly enabled PV zero model."
            if night_model is not None else
            "PV entries are declared disjoint by configuration; physical nonoverlap "
            "is not verified automatically, and every entry must supply each period."
        )
        result["assumptions"].append(
            "PV geometry and any estimated tilt are configured in HA, not verified here."
        )
    slots = []
    cursor, index = start, 0
    while cursor < end:
        stop = cursor + _QUARTER
        while index < len(prices) and prices[index][1] <= cursor:
            index += 1
        price = (
            prices[index][2] if index < len(prices)
            and prices[index][0] <= cursor < stop <= prices[index][1] else None
        )
        hour = cursor.replace(minute=0, second=0, microsecond=0)
        missing_entries = [
            entry for entry, hours in pv.items()
            if hour not in hours
            and cursor not in night_quarters[entry]
            and cursor not in shading_quarters[entry]
        ]
        solar = (
            None if missing_entries else
            sum((hours[hour] for hours in pv.values() if hour in hours), Fraction(0))
        )
        if config["version"] in (2, 3):
            for entry in pv:
                pv_metadata["known_quarters_by_entry"][entry] += entry not in missing_entries
        result["known_price_quarters"] += price is not None
        result["known_pv_quarters"] += solar is not None
        missing = []
        if price is None:
            missing.append("price")
        if solar is None:
            missing.append("pv")
        if missing:
            missing_quarter = {
                "start": cursor.isoformat(), "end": stop.isoformat(),
                "sources": missing,
            }
            if config["version"] in (2, 3) and missing_entries:
                missing_quarter["pv_entries"] = missing_entries
            result["missing_quarters"].append(missing_quarter)
        else:
            slots.append({
                "start": cursor.isoformat(), "end": stop.isoformat(),
                "price_eur_per_kwh": price, "pv_kwh": float(solar / 4),
            })
        cursor = stop
    if not result["missing_quarters"]:
        options = {
            key: config["battery"][key]
            for key in _BATTERY_NUMBERS - {
                "max_initial_offset_seconds", "usable_capacity_kwh", "reserve_kwh",
            }
        }
        scenario = {
            "version": 1, "currency": "EUR", "price_unit": "EUR/kWh",
            "energy_basis": "pv_ac_equivalent_battery_usable_dc",
            **options, "usable_capacity_kwh": capacity,
            "initial_energy_kwh": initial, "reserve_kwh": reserve, "slots": slots,
        }
        _scenario(scenario)
        result.update(status="ready", scenario=scenario)
    return result
