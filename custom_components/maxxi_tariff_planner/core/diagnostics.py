from __future__ import annotations

import math

from .client import BatterySnapshot, TelemetrySnapshot
from .telemetry_mapping import (
    APP_MAPPING_SOURCE,
    LIVE_FIELD_SPECS,
    MAPPING_NOTES,
    PHYSICAL_SEMANTICS_VERIFIED,
    STORAGE_FIELD_SPECS,
)


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _field(spec, data):
    name, index, unit, divisor = spec
    field = {
        "name": name,
        "index": index,
        "unit": unit,
        "status": None,
        "value": None,
    }
    if index >= len(data):
        field["status"] = "missing"
        return field
    raw = data[index]
    if raw is None:
        field["status"] = "null"
        return field
    if (
        type(raw) is bool
        or not isinstance(raw, (int, float))
        or (isinstance(raw, float) and not math.isfinite(raw))
    ):
        field["status"] = "invalid"
        return field
    try:
        value = raw / divisor
    except (ArithmeticError, TypeError):
        field["status"] = "invalid"
        return field
    if isinstance(value, float) and not math.isfinite(value):
        field["status"] = "invalid"
        return field
    field["status"] = "available"
    field["value"] = value
    return field


def _fields(specs, data):
    return [_field(spec, data) for spec in specs]


def _live_data(live):
    values = live.values
    if isinstance(values, (list, tuple)):
        return values
    return ()


def build_telemetry_report(
    live: TelemetrySnapshot, storage: BatterySnapshot
) -> dict:
    live_data = _live_data(live)
    storage_report = {
        "received_at": _iso(getattr(storage, "received_at", None)),
        "observed_at": None,
        "status": "rows",
        "rows": [],
    }
    data = storage.data
    if not isinstance(data, (list, tuple)):
        storage_report["status"] = "invalid_shape"
    elif not data:
        storage_report["status"] = "empty"
    else:
        rows = []
        for index, row in enumerate(data):
            if isinstance(row, (list, tuple)):
                rows.append(
                    {
                        "row_index": index,
                        "status": "fields",
                        "fields": _fields(STORAGE_FIELD_SPECS, row),
                    }
                )
            else:
                rows.append(
                    {
                        "row_index": index,
                        "status": "invalid_shape",
                        "fields": [],
                    }
                )
        storage_report["rows"] = rows
    return {
        "app_mapping_source": APP_MAPPING_SOURCE,
        "physical_semantics_verified": PHYSICAL_SEMANTICS_VERIFIED,
        "notes": list(MAPPING_NOTES),
        "live": {
            "received_at": _iso(getattr(live, "received_at", None)),
            "observed_at": None,
            "fields": _fields(LIVE_FIELD_SPECS, live_data),
        },
        "storage": storage_report,
    }
