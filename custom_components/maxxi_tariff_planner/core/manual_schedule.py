"""Sanitized, optional projection of the original app's saved V2 time plan."""

import re
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ValidationError
from .load_model import _utc

REFERENCE_SOURCE = "GET_USER.selected_device.chargingPlans"
REFERENCE_KIND = "maxxi_saved_time_plan_v1"
MODES = {"charge", "hold", "self_consumption"}
UNAVAILABLE_REASONS = {
    "not_captured", "invalid_device_configuration", "device_mismatch",
    "unsupported_device_or_firmware", "pending_device_configuration",
    "time_mode_inactive", "invalid_timezone", "invalid_snapshot_receipt",
    "no_saved_time_plan", "invalid_time_plan", "invalid_time_slots",
    "overlapping_time_slots", "overlapping_valid_plans",
    "mid_quarter_validity_change", "dst_transition_execution_unverified",
    "unsupported_timezone_offset",
}
_QUARTER = timedelta(minutes=15)


class _Unavailable(Exception):
    pass


def _minute(value, *, end=False):
    if type(value) is not str or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):(?:00|15|30|45)(?::00)?", value):
        raise _Unavailable("invalid_time_slots")
    hour, minute = map(int, value.split(":")[:2])
    result = hour * 60 + minute
    return 1440 if end and result == 0 else result


def _plans(device):
    charging = device.get("chargingPlans")
    raw = charging.get("time_plans") if type(charging) is dict else None
    if type(raw) is not list or not 1 <= len(raw) <= 64:
        raise _Unavailable("no_saved_time_plan")
    plans = []
    for plan in raw:
        if type(plan) is not dict or set(plan) != {"valid_from", "valid_to", "slots"}:
            raise _Unavailable("invalid_time_plan")
        if type(plan["valid_from"]) is not str or (
            plan["valid_to"] is not None and type(plan["valid_to"]) is not str
        ):
            raise _Unavailable("invalid_time_plan")
        try:
            first = _utc(plan["valid_from"])
            last = None if plan["valid_to"] is None else _utc(plan["valid_to"])
        except ValidationError:
            raise _Unavailable("invalid_time_plan") from None
        if last is not None and last <= first:
            raise _Unavailable("invalid_time_plan")
        raw_slots = plan["slots"]
        if type(raw_slots) is not list or len(raw_slots) > 96:
            raise _Unavailable("invalid_time_slots")
        slots = []
        for slot in raw_slots:
            if type(slot) is not dict or set(slot) != {"start_time", "end_time", "mode"}:
                raise _Unavailable("invalid_time_slots")
            if type(slot["mode"]) is not str or slot["mode"] not in {"charge", "hold"}:
                raise _Unavailable("invalid_time_slots")
            before = _minute(slot["start_time"])
            after = _minute(slot["end_time"], end=True)
            if before >= after:
                raise _Unavailable("invalid_time_slots")
            slots.append((before, after, slot["mode"]))
        slots.sort()
        if any(a[1] > b[0] for a, b in zip(slots, slots[1:])):
            raise _Unavailable("overlapping_time_slots")
        plans.append((first, last, slots))
    return plans


def build_manual_schedule_reference(
    device, *, expected_device, start, end, now, received_at, allow_no_plan=False,
):
    start, end, now = _utc(start), _utc(end), _utc(now)
    result = {
        "kind": REFERENCE_KIND, "version": 1, "source": REFERENCE_SOURCE,
        "status": "unavailable", "reason": "not_captured",
        "read_only": True, "device_commands_generated": False,
        "physical_execution_verified": False,
        "start": start.isoformat(), "end": end.isoformat(), "quarters": [],
    }
    if device is None:
        return result
    try:
        if type(device) is not dict:
            raise _Unavailable("invalid_device_configuration")
        if device.get("name") != expected_device:
            raise _Unavailable("device_mismatch")
        firmware = device.get("firmwareVersion")
        match = re.fullmatch(r"2\.(\d{1,2})\.(\d{1,3})", firmware) if type(firmware) is str else None
        if type(device.get("type")) is not int or device["type"] != 2 or match is None or int(match[1]) >= 42:
            raise _Unavailable("unsupported_device_or_firmware")
        pending = device.get("pending", {})
        if type(pending) is not dict or pending:
            raise _Unavailable("pending_device_configuration")
        charge_plan = device.get("chargePlan")
        no_plan = allow_no_plan and charge_plan == "none"
        if charge_plan != "time" and not no_plan:
            raise _Unavailable("time_mode_inactive")
        timezone = device.get("timezone")
        if type(timezone) is not str or len(timezone) > 128:
            raise _Unavailable("invalid_timezone")
        try:
            zone = ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise _Unavailable("invalid_timezone") from None
        try:
            received = _utc(received_at)
        except ValidationError:
            raise _Unavailable("invalid_snapshot_receipt") from None
        if not received <= now <= received + timedelta(minutes=5) or received > start:
            raise _Unavailable("invalid_snapshot_receipt")
        plans = [] if no_plan else _plans(device)
        quarters, used = [], set()
        cursor = start
        while cursor < end:
            stop = cursor + _QUARTER
            if stop > end:
                raise _Unavailable("invalid_time_plan")
            local = cursor.astimezone(zone)
            if local.utcoffset() != stop.astimezone(zone).utcoffset():
                raise _Unavailable("dst_transition_execution_unverified")
            if local.second or local.microsecond or local.minute % 15:
                raise _Unavailable("unsupported_timezone_offset")
            for first, last, _ in plans:
                if cursor < first < stop or (last is not None and cursor < last < stop):
                    raise _Unavailable("mid_quarter_validity_change")
            # Endpoint inclusivity must not turn an instant into a whole extra quarter.
            middle = cursor + _QUARTER / 2
            active = [
                (index, slots) for index, (first, last, slots) in enumerate(plans)
                if first <= middle and (last is None or middle <= last)
            ]
            if len(active) > 1:
                raise _Unavailable("overlapping_valid_plans")
            mode = "self_consumption"
            if active:
                index, slots = active[0]
                used.add(index)
                minute = local.hour * 60 + local.minute
                mode = next((action for first, last, action in slots if first <= minute < last), mode)
            quarters.append({"start": cursor.isoformat(), "end": stop.isoformat(), "mode": mode})
            cursor = stop
        result.update({
            "status": "available", "reason": None, "quarters": quarters,
            "snapshot_received_at": received.isoformat(), "timezone": zone.key,
            "source_plan_count": len(plans), "active_plan_count": len(used),
        })
        if no_plan:
            result["charge_plan_mode"] = "none"
    except _Unavailable as exc:
        result["reason"] = str(exc)
    return result


def reference_modes(reference, rows):
    """Validate a frozen normalized reference before using any of its modes."""
    if (
        type(reference) is not dict or reference.get("kind") != REFERENCE_KIND
        or type(reference.get("version")) is not int or reference["version"] != 1
        or reference.get("source") != REFERENCE_SOURCE or reference.get("status") != "available"
        or reference.get("read_only") is not True or reference.get("device_commands_generated") is not False
        or reference.get("physical_execution_verified") is not False
        or _utc(reference.get("start")) != _utc(rows[0]["start"])
        or _utc(reference.get("end")) != _utc(rows[-1]["end"])
    ):
        raise ValidationError("A matching normalized saved time-plan reference is required.")
    zone = reference.get("timezone")
    if type(zone) is not str:
        raise ValidationError("A saved time-plan timezone is required.")
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValidationError("A saved time-plan timezone is required.") from None
    received = _utc(reference.get("snapshot_received_at"))
    if received > _utc(rows[0]["start"]):
        raise ValidationError("The saved time-plan receipt must precede the simulated horizon.")
    quarters = reference.get("quarters")
    if type(quarters) is not list or len(quarters) != len(rows):
        raise ValidationError("Every simulated quarter requires a saved reference mode.")
    modes = []
    for quarter, row in zip(quarters, rows):
        if (
            type(quarter) is not dict or set(quarter) != {"start", "end", "mode"}
            or _utc(quarter["start"]) != _utc(row["start"])
            or _utc(quarter["end"]) != _utc(row["end"])
            or type(quarter["mode"]) is not str or quarter["mode"] not in MODES
        ):
            raise ValidationError("Invalid saved reference quarter.")
        modes.append(quarter["mode"])
    return modes, {"snapshot_received_at": received.isoformat(), "timezone": zone}
