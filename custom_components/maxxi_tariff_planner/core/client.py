from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .app_energy import APP_REQUEST_RANGES, AppDataSnapshot
from .cache import validate_device_name
from .errors import (
    AuthenticationError,
    BackendError,
    ProtocolError,
    SessionRejectedError,
    SessionStoreError,
    ValidationError,
)
from .history import (
    HistoryBatch,
    epoch_milliseconds,
    parse_history,
    validate_window,
)
from .transport import Transport, UrllibTransport

DEFAULT_APP_VERSION = "1.4.3 (e51b2cd)"
DEFAULT_PLATFORM = "maxxi-tariff-planner/0.1.0 (Python)"
LOGIN_PROTOCOL_VERSION = 2
INVALID_TOKEN_ERROR = 91
MAX_TOKEN_LENGTH = 4096
_MAX_HISTORY_MS = 7 * 24 * 60 * 60 * 1000
_MAX_TODAY_MS = 25 * 60 * 60 * 1000
_COMMANDS = frozenset({"LOGIN", "CONFIRM", "GET_USER", "DATA"})
_DATA_VERSIONS = {
    "live": 3,
    "liveBttr": 1,
    "history": 3,
    "today": 3,
    "liveCons": 2,
    "liveCCUPower": 2,
}
_DATA_KEYS = {
    "live": {"deviceName", "requestType", "v"},
    "liveBttr": {"deviceName", "requestType", "v"},
    "history": {"deviceName", "requestType", "v", "minTimestamp", "maxTimestamp"},
    "today": {"deviceName", "requestType", "v", "minTimestamp", "maxTimestamp"},
    "liveCons": {"deviceName", "requestType", "range", "v"},
    "liveCCUPower": {"deviceName", "requestType", "range", "v"},
}


def _header_value(value: object, name: str, maximum: int = 256) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or any(ord(char) < 32 or ord(char) > 126 for char in value)
    ):
        raise ValidationError(f"{name} must be a nonempty header-safe string.")
    return value


def _checked_text(value: object, name: str, maximum: int = 1024) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValidationError(f"{name} must be a nonempty bounded string.")
    return value


def _checked_email(value: object) -> str:
    email = _checked_text(value, "email", 254)
    if "@" not in email:
        raise ValidationError("A valid email address is required.")
    return email


def _checked_code(value: object) -> str:
    return _checked_text(value, "code", 64)


def _checked_token(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= MAX_TOKEN_LENGTH
        or any(ord(char) < 33 or ord(char) > 126 for char in value)
    ):
        raise ProtocolError("Invalid session token in response.")
    return value


def _exact_int(value: object, expected: int) -> int:
    if type(value) is not int or value != expected:
        raise ValidationError("Malformed command payload.")
    return value


@dataclass(frozen=True)
class ClientIdentity:
    api: str = field(repr=False)
    app_version: str = DEFAULT_APP_VERSION
    platform: str = DEFAULT_PLATFORM

    def __post_init__(self) -> None:
        object.__setattr__(self, "api", _header_value(self.api, "api"))
        object.__setattr__(
            self, "app_version", _header_value(self.app_version, "app_version")
        )
        object.__setattr__(
            self, "platform", _header_value(self.platform, "platform")
        )


@dataclass(frozen=True, slots=True)
class TelemetrySnapshot:
    device_name: str
    values: tuple
    received_at: datetime
    observed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BatterySnapshot:
    device_name: str
    data: Any
    received_at: datetime


class ReadOnlyClient:
    def __init__(
        self,
        identity: ClientIdentity,
        transport: Transport | None = None,
        *,
        on_session_token: Callable[[str | None], None] | None = None,
    ) -> None:
        if not isinstance(identity, ClientIdentity):
            raise ValidationError("A ClientIdentity is required.")
        if on_session_token is not None and not callable(on_session_token):
            raise ValidationError("A session token callback must be callable.")
        self._identity = identity
        self._transport = (
            transport if transport is not None else UrllibTransport()
        )
        self._on_session_token = on_session_token
        self._token: str | None = None
        self._state = "anonymous"
        self._user: dict | None = None
        self._device: dict | None = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def device_name(self) -> str | None:
        return None if self._device is None else self._device["name"]

    def _invalidate_auth(self) -> None:
        self._token = None
        self._state = "anonymous"
        self._user = None
        self._device = None

    def _emit_token(self, value: str | None) -> None:
        callback = self._on_session_token
        if callback is None:
            return
        try:
            callback(value)
        except Exception:
            self._invalidate_auth()
            raise SessionStoreError(
                "Session persistence failed."
            ) from None

    def _headers(self, cmd: str) -> dict:
        return {
            "Content-Type": "application/json",
            "api": self._identity.api,
            "token": self._token or "",
            "app-version": self._identity.app_version,
            "platform": self._identity.platform,
            "cmd": cmd,
        }

    def _validate_command_payload(self, cmd: str, payload: dict) -> None:
        if type(payload) is not dict:
            raise ValidationError("Malformed command payload.")
        if cmd == "LOGIN":
            if set(payload) != {"email", "lpv"}:
                raise ValidationError("Malformed command payload.")
            _checked_email(payload["email"])
            _exact_int(payload["lpv"], LOGIN_PROTOCOL_VERSION)
        elif cmd == "CONFIRM":
            if set(payload) != {"code", "clearTokens", "lpv"}:
                raise ValidationError("Malformed command payload.")
            _checked_code(payload["code"])
            if payload["clearTokens"] is not False:
                raise ValidationError("Malformed command payload.")
            _exact_int(payload["lpv"], LOGIN_PROTOCOL_VERSION)
        elif cmd == "GET_USER":
            if payload != {}:
                raise ValidationError("Malformed command payload.")
        elif cmd == "DATA":
            raise AssertionError("DATA payloads are validated separately.")

    def _request(
        self, cmd: str, payload: dict, request_type: str | None = None
    ) -> dict:
        if cmd not in _COMMANDS:
            raise ValidationError("Unsupported command.")
        if cmd == "DATA":
            if request_type not in _DATA_VERSIONS:
                raise ValidationError("Unsupported data request type.")
            if set(payload) != _DATA_KEYS[request_type]:
                raise ValidationError("Malformed data payload.")
            if payload["requestType"] != request_type:
                raise ValidationError("Malformed data payload.")
            _exact_int(payload["v"], _DATA_VERSIONS[request_type])
            validate_device_name(payload["deviceName"])
            if request_type in ("history", "today"):
                minimum = payload["minTimestamp"]
                maximum = payload["maxTimestamp"]
                limit = (
                    _MAX_HISTORY_MS
                    if request_type == "history"
                    else _MAX_TODAY_MS
                )
                if (
                    type(minimum) is not int
                    or type(maximum) is not int
                    or minimum < 0
                    or not minimum < maximum
                    or maximum - minimum > limit
                ):
                    raise ValidationError("Malformed data payload.")
            if request_type in APP_REQUEST_RANGES:
                _exact_int(
                    payload["range"], APP_REQUEST_RANGES[request_type]
                )
        else:
            if request_type is not None:
                raise ValidationError("Unsupported data request type.")
            self._validate_command_payload(cmd, payload)
        if cmd == "CONFIRM" and self._state != "pending":
            raise AuthenticationError("Confirmation requires a pending login.")
        if cmd == "GET_USER" and self._state not in ("confirmed", "resuming"):
            raise AuthenticationError("A confirmed session is required.")
        if cmd == "DATA":
            if self._state != "confirmed":
                raise AuthenticationError("A confirmed session is required.")
            if self._device is None:
                raise AuthenticationError("A device selection is required.")
            if payload["deviceName"] != self._device["name"]:
                raise ValidationError(
                    "Requested device does not match the selection."
                )
        response = self._transport.post(self._headers(cmd), dict(payload))
        if type(response) is not dict:
            raise ProtocolError("Response must be a JSON object.")
        error = response.get("error")
        if type(error) is not int:
            raise ProtocolError("Response error field must be an integer.")
        if error == INVALID_TOKEN_ERROR:
            self._invalidate_auth()
            self._emit_token(None)
            raise SessionRejectedError("The session token was rejected.")
        if error != 0:
            raise BackendError(error)
        if "token" in response:
            try:
                token = _checked_token(response["token"])
            except ProtocolError:
                self._invalidate_auth()
                self._emit_token(None)
                raise
            self._token = token
            if self._state == "confirmed":
                self._emit_token(token)
        return response

    def _validated_user(self, user: object) -> dict:
        if type(user) is not dict:
            raise ProtocolError("User payload must be an object.")
        devices = user.get("devices")
        if type(devices) is not list:
            raise ProtocolError("User devices must be a list.")
        names = set()
        for device in devices:
            if type(device) is not dict:
                raise ProtocolError("Malformed device entry.")
            try:
                name = validate_device_name(device.get("name"))
            except ValidationError:
                raise ProtocolError("Malformed device entry.") from None
            if name in names:
                raise ProtocolError("Duplicate device name in user data.")
            names.add(name)
        return copy.deepcopy(user)

    def login(self, email: str) -> None:
        _checked_email(email)
        had_confirmed = self._state == "confirmed"
        self._invalidate_auth()
        if had_confirmed:
            self._emit_token(None)
        response = self._request(
            "LOGIN", {"email": email, "lpv": LOGIN_PROTOCOL_VERSION}
        )
        token = response.get("token")
        if not isinstance(token, str) or not token:
            raise ProtocolError("Login response is missing its session token.")
        self._state = "pending"
        self._user = None
        self._device = None

    def confirm(self, code: str) -> None:
        _checked_code(code)
        response = self._request(
            "CONFIRM",
            {
                "code": code,
                "clearTokens": False,
                "lpv": LOGIN_PROTOCOL_VERSION,
            },
        )
        if response.get("confirmed") is not True:
            raise ProtocolError("Confirmation response was not accepted.")
        token = self._token
        if not isinstance(token, str) or not token:
            raise ProtocolError(
                "Confirmation response is missing its session token."
            )
        self._user = self._validated_user(response.get("user"))
        self._state = "confirmed"
        self._device = None
        self._emit_token(self._token)

    def resume_session(self, token: str) -> dict:
        self._token = None
        self._state = "anonymous"
        self._user = None
        self._device = None
        token = _checked_token(token)
        self._token = token
        self._state = "resuming"
        try:
            response = self._request("GET_USER", {})
            self._user = self._validated_user(response.get("user"))
        except BaseException:
            if self._state == "resuming":
                self._token = None
                self._state = "anonymous"
                self._user = None
                self._device = None
            raise
        self._state = "confirmed"
        self._device = None
        self._emit_token(self._token)
        return copy.deepcopy(self._user)

    def get_user(self) -> dict:
        if self._state != "confirmed":
            raise AuthenticationError("A confirmed session is required.")
        self._user = None
        self._device = None
        response = self._request("GET_USER", {})
        self._user = self._validated_user(response.get("user"))
        return copy.deepcopy(self._user)

    def select_device(self, exact_name: str) -> dict:
        self._device = None
        if self._user is None:
            raise AuthenticationError("No session user data is available.")
        validate_device_name(exact_name)
        for device in self._user["devices"]:
            if device["name"] == exact_name:
                self._device = copy.deepcopy(device)
                return copy.deepcopy(device)
        raise ValidationError("Unknown device name.")

    def _require_selected(self, device_name: str) -> str:
        validate_device_name(device_name)
        if self._device is None:
            raise AuthenticationError("A device selection is required.")
        if self._device["name"] != device_name:
            raise ValidationError(
                "Requested device does not match the selection."
            )
        return self._device["name"]

    def get_live_data(self, device_name: str) -> TelemetrySnapshot:
        name = self._require_selected(device_name)
        response = self._request(
            "DATA",
            {"deviceName": name, "requestType": "live", "v": 3},
            "live",
        )
        data = response.get("data")
        if type(data) is not list or len(data) != 6:
            raise ProtocolError("Live data must be an array of six values.")
        return TelemetrySnapshot(
            name, tuple(copy.deepcopy(data)), datetime.now(UTC), None
        )

    def get_battery_data(self, device_name: str) -> BatterySnapshot:
        name = self._require_selected(device_name)
        response = self._request(
            "DATA",
            {"deviceName": name, "requestType": "liveBttr", "v": 1},
            "liveBttr",
        )
        data = response.get("data")
        if type(data) is dict:
            if name not in data:
                raise ProtocolError(
                    "Battery data is missing the selected device."
                )
            selected = copy.deepcopy(data[name])
        elif type(data) is list:
            selected = copy.deepcopy(data)
        else:
            raise ProtocolError("Battery data must be an array or object.")
        return BatterySnapshot(name, selected, datetime.now(UTC))

    def get_history(
        self, device_name: str, start: datetime, end: datetime
    ) -> HistoryBatch:
        name = self._require_selected(device_name)
        start, end = validate_window(start, end)
        response = self._request(
            "DATA",
            {
                "deviceName": name,
                "requestType": "history",
                "minTimestamp": epoch_milliseconds(start),
                "maxTimestamp": epoch_milliseconds(end),
                "v": 3,
            },
            "history",
        )
        return parse_history(
            response.get("data"),
            start=start,
            end=end,
            received_at=datetime.now(UTC),
        )

    def get_today_data(
        self, device_name: str, start: datetime, end: datetime
    ) -> AppDataSnapshot:
        name = self._require_selected(device_name)
        start, end = validate_window(
            start, end, max_span=timedelta(hours=25)
        )
        response = self._request(
            "DATA",
            {
                "deviceName": name,
                "requestType": "today",
                "minTimestamp": epoch_milliseconds(start),
                "maxTimestamp": epoch_milliseconds(end),
                "v": 3,
            },
            "today",
        )
        data = response.get("data")
        if type(data) is not list or len(data) != 6:
            raise ProtocolError(
                "Today data must be an array of six values."
            )
        return AppDataSnapshot(
            name,
            "today",
            copy.deepcopy(data),
            datetime.now(UTC),
            start,
            end,
        )

    def get_live_consumption_data(
        self, device_name: str
    ) -> AppDataSnapshot:
        name = self._require_selected(device_name)
        response = self._request(
            "DATA",
            {
                "deviceName": name,
                "requestType": "liveCons",
                "range": APP_REQUEST_RANGES["liveCons"],
                "v": 2,
            },
            "liveCons",
        )
        data = response.get("data")
        if type(data) is not list:
            raise ProtocolError("Consumption data must be an array.")
        return AppDataSnapshot(
            name,
            "liveCons",
            copy.deepcopy(data),
            datetime.now(UTC),
            requested_range_seconds=APP_REQUEST_RANGES["liveCons"],
        )

    def get_live_ccu_power_data(
        self, device_name: str
    ) -> AppDataSnapshot:
        name = self._require_selected(device_name)
        response = self._request(
            "DATA",
            {
                "deviceName": name,
                "requestType": "liveCCUPower",
                "range": APP_REQUEST_RANGES["liveCCUPower"],
                "v": 2,
            },
            "liveCCUPower",
        )
        data = response.get("data")
        if type(data) is dict:
            if name not in data:
                raise ProtocolError(
                    "CCU power data is missing the selected device."
                )
            selected = data[name]
        elif type(data) is list:
            selected = data
        else:
            selected = None
        if type(selected) is not list:
            raise ProtocolError("CCU power data must be an array.")
        return AppDataSnapshot(
            name,
            "liveCCUPower",
            copy.deepcopy(selected),
            datetime.now(UTC),
            requested_range_seconds=APP_REQUEST_RANGES["liveCCUPower"],
        )
