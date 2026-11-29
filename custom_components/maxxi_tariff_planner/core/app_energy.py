from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import BackendError, ProtocolError, TransportError, ValidationError

APP_ENERGY_SOURCE = "maxxicharge_android_1.4.3"
APP_REQUEST_RANGES = {"liveCons": 60, "liveCCUPower": 1800}
TODAY_FIELD_NAMES = (
    "pv_energy",
    "house_energy",
    "ccu_input_energy",
    "ccu_output_energy",
    "grid_import_energy",
    "grid_export_energy",
)
ENERGY_NOTES = (
    "Values are app-reported energy and power, not independently calibrated.",
    "The default day request is the ongoing local calendar day, not a "
    "complete-day forecast.",
    "An explicit day window is experimental: a successful response alone "
    "does not prove that the backend honored that period.",
    "Today, live and history use different array layouts.",
    "The app's daily house_energy display is not guaranteed to exclude CCU "
    "input; do not treat it as charging-adjusted household consumption.",
    "Requested lookback is not a server retention guarantee.",
    "Power timestamps are API-reported epoch milliseconds; HTTP receipt "
    "does not establish source freshness.",
    "No interpolation, power integration, cross-source balance or historical "
    "household-load reconstruction is performed.",
)


@dataclass(frozen=True, slots=True)
class AppDataSnapshot:
    device_name: str
    request_type: str
    data: object = field(repr=False)
    received_at: datetime
    requested_start: datetime | None = None
    requested_end: datetime | None = None
    requested_range_seconds: int | None = None


def current_day_window(
    timezone_name: str, now: datetime | None = None
) -> tuple[datetime, datetime]:
    if type(timezone_name) is not str:
        raise ValidationError("A valid device timezone is required.")
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValidationError("A valid device timezone is required.") from None
    instant = datetime.now(UTC) if now is None else now
    if (
        not isinstance(instant, datetime)
        or instant.tzinfo is None
        or instant.utcoffset() is None
    ):
        raise ValidationError("A timezone-aware current time is required.")
    day = instant.astimezone(zone).date()
    start = datetime.combine(day, time.min, tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def parse_energy_day(value: str) -> date:
    if type(value) is not str:
        raise ValidationError("--day must be a canonical YYYY-MM-DD date.")
    try:
        day = date.fromisoformat(value)
    except ValueError:
        raise ValidationError(
            "--day must be a canonical YYYY-MM-DD date."
        ) from None
    if day.isoformat() != value or day < date(1970, 1, 1):
        raise ValidationError("--day must be a canonical YYYY-MM-DD date.")
    return day


def requested_day_window(
    timezone_name: str, day: str, now: datetime | None = None
) -> tuple[datetime, datetime]:
    chosen = parse_energy_day(day)
    current_start, _ = current_day_window(timezone_name, now)
    zone = ZoneInfo(timezone_name)
    if chosen > current_start.astimezone(zone).date():
        raise ValidationError("--day must not be a future local date.")
    anchor = datetime.combine(chosen, time(hour=12), tzinfo=zone)
    start, end = current_day_window(timezone_name, anchor)
    if start >= end:
        raise ValidationError("The selected local date has no supported window.")
    return start, end


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValidationError("A timezone-aware timestamp is required.")
    return value.astimezone(UTC).isoformat()


def _number(value: object) -> tuple[str, int | float | None]:
    if value is None:
        return "null", None
    if type(value) not in (int, float):
        return "invalid", None
    try:
        valid = math.isfinite(value)
    except (OverflowError, ValueError):
        valid = False
    return ("available", value) if valid else ("invalid", None)


def _timestamp(value: object) -> tuple[str, str | None]:
    if value is None:
        return "null", None
    if type(value) is not int or not 0 <= value <= 253402300799999:
        return "invalid", None
    instant = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=value)
    return "available", instant.isoformat()


def _today(snapshot: AppDataSnapshot) -> dict:
    result = {
        "status": "invalid_shape",
        "received_at": _iso(snapshot.received_at),
        "source_observed_at": None,
        "requested_start": _iso(snapshot.requested_start),
        "requested_end": _iso(snapshot.requested_end),
        "complete_day": False,
        "fields": [],
    }
    data = snapshot.data
    if type(data) not in (list, tuple) or len(data) != 6:
        return result
    fields = []
    for index, name in enumerate(TODAY_FIELD_NAMES):
        status, value = _number(data[index])
        fields.append(
            {
                "name": name,
                "index": index,
                "unit": "kWh",
                "status": status,
                "value": value,
            }
        )
    result["status"] = "received"
    result["fields"] = fields
    return result


def _series(snapshot: AppDataSnapshot) -> dict:
    result = {
        "status": "invalid_shape",
        "received_at": _iso(snapshot.received_at),
        "requested_lookback_seconds": snapshot.requested_range_seconds,
        "timestamp_basis": "api_reported_epoch_milliseconds",
        "unit": "W",
        "point_count": 0,
        "samples": [],
    }
    data = snapshot.data
    if type(data) not in (list, tuple) or len(data) % 2:
        return result
    samples = []
    for index in range(0, len(data), 2):
        timestamp_status, timestamp = _timestamp(data[index])
        value_status, value = _number(data[index + 1])
        samples.append(
            {
                "timestamp_status": timestamp_status,
                "timestamp": timestamp,
                "value_status": value_status,
                "value_w": value,
            }
        )
    result["status"] = "received" if samples else "empty"
    result["point_count"] = len(samples)
    result["samples"] = samples
    return result


def _error(error: Exception | None) -> dict:
    if isinstance(error, BackendError):
        return {"kind": "backend_error", "code": error.code}
    if isinstance(error, ProtocolError):
        return {"kind": "protocol_error"}
    if isinstance(error, TransportError):
        return {"kind": "transport_error"}
    return {"kind": "unavailable"}


def build_app_energy_report(
    results: Mapping[str, AppDataSnapshot],
    errors: Mapping[str, Exception] | None = None,
    *,
    daily_only: bool = False,
) -> dict:
    sources = {}
    request_types = (
        ("today",) if daily_only else ("today", "liveCons", "liveCCUPower")
    )
    for request_type in request_types:
        snapshot = results.get(request_type)
        if snapshot is None:
            sources[request_type] = {
                "status": "unavailable",
                "error": _error((errors or {}).get(request_type)),
            }
        elif snapshot.request_type != request_type:
            sources[request_type] = {"status": "invalid_source"}
        else:
            sources[request_type] = (
                _today(snapshot) if request_type == "today" else _series(snapshot)
            )
    return {
        "app_mapping_source": APP_ENERGY_SOURCE,
        "request_scope": (
            "single_requested_day"
            if daily_only
            else "current_day_and_recent_power"
        ),
        "semantics": "app_reported",
        "physical_semantics_verified": False,
        "historical_household_reconstruction": "not_performed",
        "notes": list(ENERGY_NOTES),
        "sources": sources,
    }
