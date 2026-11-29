"""Narrow original V2 control; only the opt-in manual worker uses this module."""

import copy
import re
import time
from datetime import UTC, datetime

from .client import INVALID_TOKEN_ERROR, ReadOnlyClient, _checked_token
from .dashboard_review import BERLIN, WINDOW
from .errors import AuthenticationError, BackendError, MaxxiError, ProtocolError, ValidationError
from .load_model import _utc
from .manual_schedule import _Unavailable, _minute, _plans

_SCHEDULE_FIELDS = {"chargePlan", "chargingPlans"}


class ManualV2Client(ReadOnlyClient):
    def _control(self, command, payload):
        if (self.state != "confirmed" or self.device_name is None
                or payload.get("name") != self.device_name):
            raise AuthenticationError("A confirmed and selected control device is required.")
        response = self._transport.post(self._headers(command), payload)
        if type(response) is not dict or type(response.get("error")) is not int:
            raise ProtocolError("Invalid control response.")
        error = response["error"]
        if error == INVALID_TOKEN_ERROR:
            self._invalidate_auth()
            self._emit_token(None)
        if error != 0:
            raise BackendError(error)
        if "token" in response:
            self._token = _checked_token(response["token"])
            self._emit_token(self._token)

    def set_time_plan(self, device, slots, now):
        payload = build_update(device, slots, now)
        self._control("UPDATE_DEVICE", payload)

    def reboot(self):
        self._control("REBOOT_DEVICE", {"name": self.device_name})


def slot_tuples(windows):
    slots = []
    for line in windows.splitlines():
        match = WINDOW.fullmatch(line)
        if match is None:
            raise ValidationError("The reviewed windows are invalid.")
        mode, start, end = match.groups()
        stop = 1440 if end == "24:00" else _minute(end, end=True)
        first = _minute(start)
        if stop <= first or (slots and slots[-1][1] > first):
            raise ValidationError("The reviewed windows overlap or are out of order.")
        slots.append((first, stop, mode))
    return tuple(slots)


def _clock(minute):
    return f"{minute // 60 % 24:02d}:{minute % 60:02d}"


def recurring_config(device, now, *, required_until=None):
    """Return a normalized mode/plan and pending fields, or fail closed."""
    firmware = device.get("firmwareVersion")
    version = re.fullmatch(r"2\.(\d{1,2})\.\d{1,3}", firmware) if isinstance(firmware, str) else None
    pending = device.get("pending")
    mode = device.get("chargePlan")
    if (type(device.get("type")) is not int or device["type"] != 2
            or not version or int(version[1]) >= 42
            or device.get("timezone") != "Europe/Berlin"
            or device.get("subDevices", []) != []
            or type(pending) is not dict or mode not in ("none", "time")):
        raise ValidationError("Unsupported original V2 configuration for manual apply.")
    charging = device.get("chargingPlans")
    if charging is not None and type(charging) is not dict:
        raise ValidationError("Unexpected charging plan configuration.")
    raw = [] if charging is None else charging.get("time_plans", [])
    if raw == [] and mode == "none":
        return mode, (), pending
    try:
        (first, last, slots), = _plans(device)
    except (ValueError, _Unavailable):
        raise ValidationError("Expected one recurring time plan.") from None
    if first > now or (last is not None and last < now):
        raise ValidationError("Expected a currently active time plan.")
    if (required_until is not None and last is not None
            and last < required_until):
        raise ValidationError("The CCU time plan expires before the draft ends.")
    return mode, tuple(slots), pending


def build_update(device, slots, now):
    _, _, pending = recurring_config(device, now)
    if pending:
        raise ValidationError("The CCU already has pending settings.")
    payload = copy.deepcopy(device)
    charging = payload.get("chargingPlans")
    if charging is None:
        charging = {"customer_id": None, "contract_id": None, "price_plans": [],
                    "price_difference": 0, "time_plans": []}
        payload["chargingPlans"] = charging
    plans = charging.setdefault("time_plans", [])
    if not plans:
        plans.append({"valid_from": now.isoformat(), "valid_to": None, "slots": []})
    payload["chargePlan"] = "time"
    plans[0]["slots"] = [
        {"start_time": _clock(first), "end_time": _clock(last), "mode": mode}
        for first, last, mode in slots
    ]
    if type(payload.get("autoCalibration")) is bool:
        payload["autoCalibration"] = int(payload["autoCalibration"])
    return payload


def preflight(device, draft, slots, now, *, allow_active_replacement=False):
    report = draft["report"]
    mode, saved, pending = recurring_config(
        device, now, required_until=_utc(draft["target"]["end"])
    )
    if pending or now >= _utc(draft["target"]["start"]):
        raise ValidationError("The plan is stale or the CCU already has pending settings.")
    if mode == "none":
        if report["midnight_battery"]["basis"] != "projected_with_pre_midnight_self_consumption_no_plan":
            raise ValidationError("The CCU mode changed since the draft.")
        old = ()
    else:
        comparison = report["manual_schedule_comparison"]
        if comparison["status"] != "simulated":
            raise ValidationError("No comparable saved schedule was captured.")
        old = saved
        for row in comparison["slots"]:
            local = _utc(row["start"]).astimezone(BERLIN)
            if row["mode"] != _mode(old, local.hour * 60 + local.minute):
                raise ValidationError("The CCU schedule changed since the draft.")
    local = now.astimezone(BERLIN)
    minute = (
        local.hour * 60 + local.minute + local.second / 60
        + local.microsecond / 60000000
    )
    if (mode, saved) != ("time", slots):
        if not allow_active_replacement and any(
            first < minute < last for first, last, _ in old
        ):
            raise ValidationError(
                "Applying now could interrupt an active CCU window."
            )
        remaining_old = tuple(
            slot for slot in old if slot[0] >= minute
        )
        remaining_new = tuple(
            slot for slot in slots if slot[0] >= minute
        )
        if remaining_old != remaining_new:
            raise ValidationError(
                "Applying now would change the remainder of "
                "today's schedule."
            )
    return (mode, saved)


def _mode(slots, minute):
    return next((mode for first, last, mode in slots if first <= minute < last), "self_consumption")


def apply_and_verify(client, device, slots, observed, set_status, *, write=None,
                     required_until=None, allow_reboot=True, clock=time.monotonic,
                     sleep=time.sleep, now=lambda: datetime.now(UTC)):
    """Make one write and use fresh reads, including during a guarded reboot."""
    expected = ("time", slots)
    if observed == expected:
        return "applied"
    started = clock()
    set_status("confirming")
    try:
        (write or client.set_time_plan)(device, slots, now())
    except (BackendError, ValidationError):
        return "rejected"
    except MaxxiError:
        # An ambiguous response is not a reason to resend the write.
        pass
    deadline = started + 900
    reboot = False
    while True:
        state = None
        pending = None
        try:
            client.get_user()
            fresh = client.select_device(device["name"])
        except MaxxiError:
            pass
        else:
            if fresh.get("firmwareVersion") != device["firmwareVersion"]:
                return "conflict"
            try:
                mode, saved, pending = recurring_config(
                    fresh, now(), required_until=required_until
                )
            except ValidationError:
                return "conflict"
            state = (mode, saved)
            if state == expected and not pending:
                return "applied"
            if state not in (expected, observed):
                return "conflict"
            if pending and not pending.keys() <= _SCHEDULE_FIELDS:
                return "conflict"
        remaining = deadline - clock()
        if remaining <= 0:
            if reboot:
                return "manual_reboot_required"
            if not allow_reboot or state != expected or not pending:
                return "unconfirmed"
            reboot = True
            set_status("rebooting")
            try:
                client.reboot()
            except MaxxiError:
                pass
            deadline = clock() + 300
        else:
            sleep(min(15, remaining))
