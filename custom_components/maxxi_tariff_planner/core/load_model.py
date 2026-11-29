"""Explicitly assumed AC-counter estimates, never relabeled history targets."""

from __future__ import annotations

import copy
import math
import statistics
from collections import Counter
from datetime import UTC, datetime, time, timedelta
from fractions import Fraction
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .app_energy import (
    APP_ENERGY_SOURCE,
    ENERGY_NOTES,
    TODAY_FIELD_NAMES,
    AppDataSnapshot,
    build_app_energy_report,
    current_day_window,
)
from .cache import validate_device_name
from .errors import ValidationError
from .history import HistoryRecord, validate_window

MAX_GRID_CHARGE_W = 1950
DEFAULT_MAX_GAP_SECONDS = 180
DEFAULT_MIN_COVERAGE = 0.9
_HOUR_US = 3_600_000_000
_COUNTERS = (
    "grid_import_energy",
    "ccu_output_energy",
    "ccu_input_energy",
    "grid_export_energy",
)
_SOURCES = ("today", "liveCons", "liveCCUPower")
_ASSUMPTIONS = (
    "Directional daily counters are positive magnitudes on a common AC boundary.",
    "Counter periods follow the device's configured local calendar day.",
    "Counter receipt times are allocation proxies, not measurement timestamps.",
    "PV is behind the CCU; it is not added again to CCU AC output.",
    "Short counter intervals are allocated uniformly; uncovered time is not zero.",
    "The user-reported 1950 W system charging cap is an AC-side assumption.",
    "Derived load estimates are not independently calibrated measurements.",
)


def _number(value: object, *, minimum=None, maximum=None) -> float:
    try:
        valid = type(value) in (int, float) and math.isfinite(value)
    except (OverflowError, ValueError):
        valid = False
    if (
        not valid
        or abs(value) > 1e12
        or (minimum is not None and value < minimum)
        or (maximum is not None and value > maximum)
    ):
        raise ValidationError("A finite model number in the supported range is required.")
    return float(value)


def _utc(value: object) -> datetime:
    try:
        instant = datetime.fromisoformat(value) if type(value) is str else value
        if (
            not isinstance(instant, datetime)
            or instant.tzinfo is None
            or instant.utcoffset() is None
        ):
            raise ValueError
        return instant.astimezone(UTC)
    except (TypeError, ValueError, OverflowError):
        raise ValidationError("A valid timezone-aware timestamp is required.") from None


def _zone(value: object) -> ZoneInfo:
    if type(value) is not str:
        raise ValidationError("A valid device timezone is required.")
    try:
        return ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValidationError("A valid device timezone is required.") from None


def validate_recording_options(samples, interval_seconds) -> None:
    if type(samples) is not int or not 1 <= samples <= 1440:
        raise ValidationError("Recording requires 1 to 1440 samples.")
    _number(interval_seconds, minimum=60, maximum=3600)


def validate_model_options(
    max_grid_charge_w=MAX_GRID_CHARGE_W,
    max_gap_seconds=DEFAULT_MAX_GAP_SECONDS,
    min_coverage=DEFAULT_MIN_COVERAGE,
) -> None:
    _number(max_grid_charge_w, minimum=0, maximum=MAX_GRID_CHARGE_W)
    _number(max_gap_seconds, minimum=1, maximum=3600)
    if not 0 < _number(min_coverage, minimum=0, maximum=1):
        raise ValidationError("Minimum coverage must be greater than zero.")


def make_capture(
    device_name, timezone_name, results, errors=None, *, captured_at
) -> dict:
    validate_device_name(device_name)
    _zone(timezone_name)
    captured = _utc(captured_at)
    for name in _SOURCES:
        snapshot = results.get(name)
        if snapshot is not None and (
            not isinstance(snapshot, AppDataSnapshot)
            or snapshot.device_name != device_name
            or snapshot.request_type != name
            or _utc(snapshot.received_at) > captured
        ):
            raise ValidationError("Recording source does not match the capture.")
    return {
        "version": 1,
        "kind": "maxxi_app_capture",
        "device": device_name,
        "timezone": timezone_name,
        "captured_at": captured.isoformat(),
        "report": build_app_energy_report(results, errors),
    }


def _capture_header(capture: object) -> tuple[str, datetime]:
    if (
        type(capture) is not dict
        or set(capture) != {
            "version", "kind", "device", "timezone", "captured_at", "report"
        }
        or type(capture["version"]) is not int
        or capture["version"] != 1
        or capture["kind"] != "maxxi_app_capture"
    ):
        raise ValidationError("Invalid normalized capture schema.")
    device = validate_device_name(capture["device"])
    _zone(capture["timezone"])
    return device, _utc(capture["captured_at"])


def partition_capture(capture: dict) -> tuple[dict, list[dict]]:
    """Separate overlapping power traces from the per-cycle counter header."""
    _capture_header(capture)
    header = copy.deepcopy(capture)
    report = header["report"]
    if (
        type(report) is not dict
        or set(report) != {
            "app_mapping_source", "request_scope", "semantics",
            "physical_semantics_verified", "historical_household_reconstruction",
            "notes", "sources",
        }
        or report["app_mapping_source"] != APP_ENERGY_SOURCE
        or report["request_scope"] != "current_day_and_recent_power"
        or report["semantics"] != "app_reported"
        or report["physical_semantics_verified"] is not False
        or report["historical_household_reconstruction"] != "not_performed"
        or report["notes"] != list(ENERGY_NOTES)
        or type(report["sources"]) is not dict
        or set(report["sources"]) != set(_SOURCES)
    ):
        raise ValidationError("Only normalized app reports can be recorded.")
    samples = []
    for name in _SOURCES:
        source = report["sources"][name]
        if type(source) is not dict:
            raise ValidationError("Invalid normalized source.")
        status = source.get("status")
        if status == "unavailable":
            error = source.get("error")
            if (
                set(source) != {"status", "error"}
                or type(error) is not dict
                or error.get("kind") not in (
                    "backend_error", "protocol_error", "transport_error", "unavailable"
                )
                or set(error) != (
                    {"kind", "code"} if error["kind"] == "backend_error" else {"kind"}
                )
                or (
                    error["kind"] == "backend_error"
                    and (type(error["code"]) is not int or not error["code"])
                )
            ):
                raise ValidationError("Invalid normalized source error.")
            continue
        if name == "today":
            if (
                set(source) != {
                    "status", "received_at", "source_observed_at", "requested_start",
                    "requested_end", "complete_day", "fields",
                }
                or status not in ("received", "invalid_shape")
                or source["source_observed_at"] is not None
                or source["complete_day"] is not False
                or type(source["fields"]) is not list
            ):
                raise ValidationError("Invalid normalized daily source.")
            _utc(source["received_at"])
            _utc(source["requested_start"])
            _utc(source["requested_end"])
            fields = source["fields"]
            if len(fields) != (6 if status == "received" else 0):
                raise ValidationError("Invalid normalized daily fields.")
            for index, item in enumerate(fields):
                if (
                    type(item) is not dict
                    or set(item) != {"name", "index", "unit", "status", "value"}
                    or item["name"] != TODAY_FIELD_NAMES[index]
                    or type(item["index"]) is not int or item["index"] != index
                    or item["unit"] != "kWh"
                    or item["status"] not in ("available", "null", "invalid")
                ):
                    raise ValidationError("Invalid normalized daily field.")
                if item["status"] == "available":
                    _number(item["value"])
                elif item["value"] is not None:
                    raise ValidationError("Invalid normalized missing value.")
            continue
        if (
            set(source) != {
                "status", "received_at", "requested_lookback_seconds",
                "timestamp_basis", "unit", "point_count", "samples",
            }
            or status not in ("received", "empty", "invalid_shape")
            or source["unit"] != "W"
            or source["timestamp_basis"] != "api_reported_epoch_milliseconds"
            or type(source["requested_lookback_seconds"]) is not int
            or source["requested_lookback_seconds"] != (
                60 if name == "liveCons" else 1800
            )
            or type(source["samples"]) is not list
            or type(source["point_count"]) is not int
            or source["point_count"] != len(source["samples"])
        ):
            raise ValidationError("Invalid normalized power source.")
        received = _utc(source["received_at"]).isoformat()
        for point in source.pop("samples"):
            if (
                type(point) is not dict
                or set(point) != {
                    "timestamp_status", "timestamp", "value_status", "value_w"
                }
                or point["timestamp_status"] not in ("available", "null", "invalid")
                or point["value_status"] not in ("available", "null", "invalid")
            ):
                raise ValidationError("Invalid normalized power point.")
            if point["value_status"] == "available":
                _number(point["value_w"])
            elif point["value_w"] is not None:
                raise ValidationError("Invalid normalized missing power.")
            if point["timestamp_status"] != "available":
                if point["timestamp"] is not None:
                    raise ValidationError("Invalid normalized missing timestamp.")
                continue
            samples.append({
                "source": name,
                "timestamp": _utc(point["timestamp"]).isoformat(),
                "value_status": point["value_status"],
                "value_w": point["value_w"],
                "received_at": received,
            })
        source["samples_persisted_separately"] = True
    return header, samples


def _daily(capture, timezone_name):
    try:
        device, captured_at = _capture_header(capture)
        if capture["timezone"] != timezone_name:
            return None, "timezone_mismatch"
        source = capture["report"]["sources"]["today"]
        if source["status"] != "received":
            return None, "daily_source_unavailable"
        receipt = _utc(source["received_at"])
        start, end = current_day_window(timezone_name, receipt)
        if (
            receipt > captured_at
            or _utc(source["requested_start"]) != start
            or _utc(source["requested_end"]) != end
        ):
            return None, "day_window_mismatch"
        items = source["fields"]
        if type(items) is not list or len(items) != 6:
            return None, "invalid_daily_fields"
        values = {}
        for index, name in enumerate(TODAY_FIELD_NAMES):
            item = items[index]
            if item["name"] != name or item["unit"] != "kWh":
                return None, "invalid_daily_fields"
            if name in _COUNTERS:
                if item["status"] != "available":
                    return None, "missing_counter"
                values[name] = _number(item["value"], minimum=0)
        return (device, receipt, start, values), "available"
    except (KeyError, TypeError, ValidationError):
        return None, "invalid_capture"


def _intervals(captures, timezone_name, cap_w, max_gap):
    intervals = []
    quality = Counter()
    previous = None
    device = None
    last_capture = None
    highest_receipt = None
    held_captures = 0
    for capture in captures:
        current_device, captured_at = _capture_header(capture)
        if device is not None and device != current_device:
            raise ValidationError("Mixed-device captures cannot form one load profile.")
        if last_capture is not None and captured_at <= last_capture:
            raise ValidationError("Recording captures must be strictly increasing.")
        device, last_capture = current_device, captured_at
        current, reason = _daily(capture, timezone_name)
        quality[reason] += 1
        if current is None:
            previous = None
            held_captures = 0
            continue
        if highest_receipt is not None and current[1] <= highest_receipt:
            quality["nonincreasing_receipt"] += 1
            previous = None
            held_captures = 0
            continue
        highest_receipt = current[1]
        if previous is not None:
            _, before, day, old = previous
            _, after, new_day, new = current
            elapsed = (after - before).total_seconds()
            row = {"start": before.isoformat(), "end": after.isoformat()}
            if new_day != day:
                row["status"] = "day_boundary"
            else:
                # Interpret the app's decimal counters exactly before sign checks.
                delta = {
                    key: Fraction(str(new[key])) - Fraction(str(old[key]))
                    for key in _COUNTERS
                }
                if any(value < 0 for value in delta.values()):
                    row["status"] = "counter_decrease_or_reset"
                elif not any(delta.values()):
                    row["status"] = "unchanged_counters"
                    row["pending_counter_update"] = True
                    intervals.append(row)
                    held_captures += 1
                    # Keep the last changing counter boundary: the next update
                    # belongs to the whole elapsed interval, not just its last minute.
                    continue
                elif elapsed > max_gap:
                    row["status"] = "long_gap"
                else:
                    energy = (
                        delta["grid_import_energy"] + delta["ccu_output_energy"]
                        - delta["ccu_input_energy"] - delta["grid_export_energy"]
                    )
                    if energy < 0:
                        row["status"] = "negative_balance"
                    else:
                        row.update({
                            "status": "derived_ac_estimate",
                            "energy_kwh": float(energy),
                            "grid_charge_kwh": float(delta["ccu_input_energy"]),
                            "coalesced_unchanged_captures": held_captures,
                            "charge_limit_check": (
                                "within_assumed_bound"
                                if delta["ccu_input_energy"] <= (
                                    Fraction(str(cap_w)) * Fraction(str(elapsed))
                                    / 3_600_000
                                )
                                else "exceeds_assumed_bound_under_receipt_timing"
                            ),
                        })
            intervals.append(row)
        previous = current
        held_captures = 0
    return intervals, dict(quality)


def build_profile(
    history_records, captures, *, start, end, timezone_name,
    max_grid_charge_w=MAX_GRID_CHARGE_W,
    max_gap_seconds=DEFAULT_MAX_GAP_SECONDS,
    min_coverage=DEFAULT_MIN_COVERAGE,
) -> dict:
    start, end = validate_window(start, end, max_span=timedelta(days=31))
    zone = _zone(timezone_name)
    validate_model_options(max_grid_charge_w, max_gap_seconds, min_coverage)
    history = []
    null_counts = Counter()
    names = ("battery_consumption", "pv_generation", "grid_consumption", "grid_feed_in")
    for record in history_records:
        if not isinstance(record, HistoryRecord) or not start <= record.timestamp < end:
            raise ValidationError("History record is outside the profile window.")
        row = {"start": record.timestamp.isoformat(), "duration_seconds": 3600}
        for name in names:
            value = getattr(record, name)
            row[name] = value
            if value is None:
                null_counts[name] += 1
        history.append(row)
    eligible_captures = tuple(
        capture for capture in captures if _capture_header(capture)[1] <= end
    )
    intervals, quality = _intervals(
        eligible_captures, timezone_name, max_grid_charge_w, max_gap_seconds
    )
    buckets = {}
    for interval in intervals:
        if interval["status"] != "derived_ac_estimate":
            continue
        before, after = _utc(interval["start"]), _utc(interval["end"])
        if after > end:
            continue
        cursor, stop = max(start, before), min(end, after)
        duration_us = (after - before) // timedelta(microseconds=1)
        while cursor < stop:
            hour = cursor.replace(minute=0, second=0, microsecond=0)
            boundary = min(stop, hour + timedelta(hours=1))
            overlap_us = (boundary - cursor) // timedelta(microseconds=1)
            bucket = buckets.setdefault(hour, {"covered_us": 0, "energy": []})
            bucket["covered_us"] += overlap_us
            bucket["energy"].append(interval["energy_kwh"] * overlap_us / duration_us)
            cursor = boundary
    hourly = []
    for hour, bucket in sorted(buckets.items()):
        if bucket["covered_us"] > _HOUR_US:
            raise ValidationError("Overlapping counter intervals are not supported.")
        coverage = bucket["covered_us"] / _HOUR_US
        energy = math.fsum(bucket["energy"])
        eligible = coverage >= min_coverage and hour + timedelta(hours=1) <= end
        hourly.append({
            "start": hour.isoformat(),
            "end": (hour + timedelta(hours=1)).isoformat(),
            "local_start": hour.astimezone(zone).isoformat(),
            "coverage_fraction": coverage,
            "derived_energy_kwh": energy,
            "hourly_estimate_kwh": energy / coverage if eligible else None,
            "training_eligible": eligible,
            "method": "uniform_interval_allocation_and_coverage_scaling",
        })
    return {
        "kind": "maxxi_load_profile_v1",
        "status": (
            "derived_training_hours_available"
            if any(row["training_eligible"] for row in hourly)
            else "insufficient_household_data"
        ),
        "timezone": timezone_name,
        "training_window": {"start": start.isoformat(), "end": end.isoformat()},
        "physical_semantics_verified": False,
        "assumptions": list(_ASSUMPTIONS),
        "model_options": {
            "max_grid_charge_w": max_grid_charge_w,
            "max_gap_seconds": max_gap_seconds,
            "min_coverage": min_coverage,
        },
        "legacy_history": {
            "record_count": len(history),
            "semantics": "app_kwh_unverified",
            "household_training_targets": False,
            "null_counts": {name: null_counts[name] for name in names},
            "rows": history,
        },
        "capture_count": len(eligible_captures),
        "excluded_future_capture_count": len(captures) - len(eligible_captures),
        "capture_quality_counts": quality,
        "interval_status_counts": dict(Counter(row["status"] for row in intervals)),
        "intervals": intervals,
        "hourly_estimates": hourly,
    }


def validate_forecast_options(at, hours=24) -> datetime:
    at = _utc(at)
    if at.minute or at.second or at.microsecond:
        raise ValidationError("Forecast start must be aligned to a UTC hour.")
    if type(hours) is not int or not 1 <= hours <= 168:
        raise ValidationError("Forecast requires 1 to 168 elapsed hours.")
    return at


def build_forecast(profile: dict, *, at, hours=24, calendar_aware=False) -> dict:
    at = validate_forecast_options(at, hours)
    if type(profile) is not dict or profile.get("kind") != "maxxi_load_profile_v1":
        raise ValidationError("A normalized load profile is required.")
    zone = _zone(profile.get("timezone"))
    cutoff = _utc(profile["training_window"]["end"])
    if cutoff > at:
        raise ValidationError("Forecast training must end no later than prediction start.")
    groups = {}
    all_values = []
    weekdays, weekend, yesterday_hours = {}, {}, {}
    yesterday_values = []
    week_coverage = {}
    local_day = cutoff.astimezone(zone).date()
    yesterday = local_day - timedelta(days=1)
    week_start = local_day - timedelta(days=7)
    last_sunday = local_day - timedelta(days=local_day.isoweekday())
    last_weekend = {last_sunday - timedelta(days=1), last_sunday}
    for row in profile["hourly_estimates"]:
        if not row["training_eligible"]:
            continue
        if _utc(row["end"]) > (cutoff if calendar_aware else at):
            raise ValidationError("Future data cannot train a load forecast.")
        observed_at = _utc(row["start"])
        local = observed_at.astimezone(zone)
        if calendar_aware and local.date() >= local_day:
            continue
        value = _number(row["hourly_estimate_kwh"], minimum=0)
        all_values.append(value)
        if calendar_aware:
            if week_start <= local.date() < local_day:
                week_coverage.setdefault(local.date(), set()).add(observed_at)
                if local.weekday() < 5:
                    weekdays.setdefault(local.hour, []).append(value)
            if local.date() in last_weekend:
                weekend.setdefault(local.hour, []).append(value)
            if local.date() == yesterday:
                yesterday_hours.setdefault(local.hour, []).append(value)
                yesterday_values.append(value)
        else:
            groups.setdefault(local.hour, []).append(value)
    usable_week_days = 0
    if calendar_aware:
        for index in range(7):
            day = week_start + timedelta(days=index)
            day_start = datetime.combine(day, time.min, zone).astimezone(UTC)
            day_end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(UTC)
            expected = (day_end - day_start) // timedelta(hours=1)
            usable_week_days += 10 * len(week_coverage.get(day, ())) >= 9 * expected
    usable_week = usable_week_days == 7
    report = {
        "kind": "maxxi_load_forecast_v1",
        "status": "estimated" if all_values else "insufficient_data",
        "timezone": profile["timezone"],
        "start": at.isoformat(),
        "end": (at + timedelta(hours=hours)).isoformat(),
        "training_hour_count": len(all_values),
        "physical_semantics_verified": False,
        "method": (
            "local_calendar_hour_with_yesterday_bootstrap" if calendar_aware
            else "local_hour_median_empirical_max_with_global_max_fallback"
        ),
        "uncertainty": (
            "Empirical training ranges only, not confidence intervals or guaranteed "
            "future bounds. A single observation does not establish forecast accuracy."
        ),
        "assumptions": list(_ASSUMPTIONS),
        "slots": [],
        "totals_kwh": None,
    }
    if calendar_aware:
        report.update(
            training_cutoff=cutoff.isoformat(), yesterday_local_date=yesterday.isoformat(),
            usable_week_days=usable_week_days, usable_week=usable_week, slot_method_counts={},
        )
    if not all_values:
        if calendar_aware:
            report["reason"] = "no_usable_history_for_forecast_hour"
        return report
    slots = []
    for index in range(hours):
        start = at + timedelta(hours=index)
        local = start.astimezone(zone)
        if calendar_aware:
            workday = local.weekday() < 5
            values = (weekdays if workday else weekend).get(local.hour) if usable_week else None
            method = "recent_weekday_same_hour" if workday else "last_weekend_same_hour"
            if not values:
                values = yesterday_hours.get(local.hour)
                method = "fallback_yesterday_same_hour" if usable_week else "bootstrap_yesterday_same_hour"
            if not values and not yesterday_values:
                report.update(status="insufficient_data", reason="no_usable_history_for_forecast_hour")
                return report
        else:
            values = groups.get(local.hour)
            method = "same_clock_hour_empirical"
        if values:
            lower, central, upper = min(values), statistics.median(values), max(values)
            count = len(values)
        elif calendar_aware:
            lower, central, upper = 0.0, max(yesterday_values), max(yesterday_values)
            method = (
                "fallback_yesterday_observed_max" if usable_week
                else "bootstrap_yesterday_observed_max"
            )
            count = len(yesterday_values)
        else:
            lower, central, upper = 0.0, max(all_values), max(all_values)
            method = "fallback_global_observed_max"
            count = 0
        slots.append({
            "start": start.isoformat(),
            "end": (start + timedelta(hours=1)).isoformat(),
            "local_start": local.isoformat(),
            "lower_kwh": lower,
            "central_kwh": central,
            "upper_kwh": upper,
            "sample_count": count,
            "method": method,
            "provenance": "estimated_from_assumed_ac_counter_intervals",
        })
    report["slots"] = slots
    if calendar_aware:
        report["slot_method_counts"] = dict(Counter(slot["method"] for slot in slots))
    report["totals_kwh"] = {
        name: math.fsum(slot[name] for slot in slots)
        for name in ("lower_kwh", "central_kwh", "upper_kwh")
    }
    return report
