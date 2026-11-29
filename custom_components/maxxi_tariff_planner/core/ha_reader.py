"""Read-only Home Assistant data acquisition for planner inputs.

Only the two published data-returning actions are reachable:
``tibber.get_prices`` and ``forecast_solar.get_forecast`` via POST
``?return_response``, plus GET ``/api/config``, ``/api/services`` and
one configured price sensor state. No arbitrary service calls, no
device actions, no redirects, proxies or retries.
"""
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from pathlib import Path

from .errors import (
    AuthenticationError,
    ProtocolError,
    TransportError,
    ValidationError,
)
from .load_model import _utc
from .private_io import _finite_float, _reject_constant, _reject_pairs
from .session import validate_session_path
from .transport import _build_opener

DEFAULT_TIMEOUT = 15.0
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_TOKEN_CHARS = 4096
_MAX_TOKEN_FILE_BYTES = _MAX_TOKEN_CHARS + 1024
_ENTITY_PATTERN = re.compile(r"^sensor\.[a-z0-9_]+$")
_STATE_PATH_PATTERN = re.compile(r"^/api/states/sensor\.[a-z0-9_]+$")
_ENTRY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_DNS_PATTERN = re.compile(
    r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
    r"(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*\.?"
)
_TIBBER_PATH = "/api/services/tibber/get_prices?return_response"
_SOLAR_PATH = "/api/services/forecast_solar/get_forecast?return_response"
_GET_PATHS = frozenset({"/api/config", "/api/services"})
_POST_PATHS = frozenset({_TIBBER_PATH, _SOLAR_PATH})
_POST_PAYLOAD_KEYS = {
    _TIBBER_PATH: frozenset({"start", "end"}),
    _SOLAR_PATH: frozenset(
        {"config_entry", "start", "end", "resolution"}
    ),
}
_MAX_WINDOW = timedelta(hours=168)
_PRIVATE_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "fc00::/7",
    )
)
_HA_URL_MESSAGE = "Unsafe Home Assistant URL."


def _ascii_only(value: str) -> bool:
    return all(0x21 <= ord(char) <= 0x7E for char in value)


def _valid_host(host: str) -> bool:
    if "%" in host or "\\" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host == "localhost":
        return True
    return _DNS_PATTERN.fullmatch(host) is not None


def _plaintext_allowed(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.is_loopback or address.is_link_local:
        return True
    return any(
        address in network for network in _PRIVATE_NETWORKS
    )


def validate_ha_url(url, *, allow_http: bool = False) -> str:
    """Return the canonical HA root URL or raise a static error.

    HTTPS with verified TLS is always allowed for normal hosts.
    Plain HTTP requires ``allow_http=True`` and a literal
    private/loopback IP or ``localhost``.
    """
    if (
        type(url) is not str
        or not url
        or not _ascii_only(url)
    ):
        raise ValidationError(_HA_URL_MESSAGE)
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise ValidationError(_HA_URL_MESSAGE) from None
    if (
        parts.scheme not in ("https", "http")
        or parts.query
        or parts.fragment
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
    ):
        raise ValidationError(_HA_URL_MESSAGE)
    host = parts.hostname
    if host is None or not host or not _valid_host(host):
        raise ValidationError(_HA_URL_MESSAGE)
    try:
        port = parts.port
    except ValueError:
        raise ValidationError(_HA_URL_MESSAGE) from None
    if port is not None and not 1 <= port <= 65535:
        raise ValidationError(_HA_URL_MESSAGE)
    if parts.scheme == "http":
        if not allow_http or not _plaintext_allowed(host):
            raise ValidationError(_HA_URL_MESSAGE)
    canonical_host = host
    if ":" in canonical_host and not canonical_host.startswith("["):
        canonical_host = f"[{canonical_host}]"
    canonical = f"{parts.scheme}://{canonical_host}"
    if port is not None:
        canonical += f":{port}"
    return canonical


def _checked_token(token) -> str:
    if (
        type(token) is not str
        or not 1 <= len(token) <= _MAX_TOKEN_CHARS
        or not _ascii_only(token)
    ):
        raise ValidationError("Unsafe Home Assistant token.")
    return token


def read_ha_token_file(path) -> str:
    """Read an owner-only 0600 HA token file outside the project."""
    try:
        resolved = validate_session_path(path)
    except ValidationError:
        raise ValidationError("Unsafe HA token file.") from None
    try:
        fd = os.open(
            resolved,
            os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ValidationError("Unsafe HA token file.")
            data = os.read(fd, _MAX_TOKEN_FILE_BYTES + 1)
        finally:
            os.close(fd)
    except ValidationError:
        raise
    except OSError:
        raise ValidationError("Unsafe HA token file.") from None
    if not data or len(data) > _MAX_TOKEN_FILE_BYTES:
        raise ValidationError("Unsafe HA token file.")
    try:
        text = data.decode("ascii").strip()
    except UnicodeDecodeError:
        raise ValidationError("Unsafe HA token file.") from None
    try:
        return _checked_token(text)
    except ValidationError:
        raise ValidationError("Unsafe HA token file.") from None


class HomeAssistantReader:
    """Fixed-allowlist read-only client for two HA data actions."""

    def __init__(
        self,
        base_url,
        token,
        *,
        allow_http: bool = False,
        opener=None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._base = validate_ha_url(base_url, allow_http=allow_http)
        self._token = _checked_token(token)
        if (
            type(timeout) not in (int, float)
            or not 0 < timeout <= 120
        ):
            raise ValidationError("A positive timeout is required.")
        self._timeout = timeout
        self._opener = opener if opener is not None else _build_opener()

    def _request(self, method: str, path: str, payload=None):
        allowed = (
            method == "GET"
            and (
                path in _GET_PATHS
                or _STATE_PATH_PATTERN.fullmatch(path) is not None
            )
        ) or (method == "POST" and path in _POST_PATHS)
        if not allowed:
            raise ValidationError(
                "Request is outside the Home Assistant "
                "data-query allowlist."
            )
        if method == "GET":
            if payload is not None:
                raise ValidationError(
                    "Request is outside the Home Assistant "
                    "data-query allowlist."
                )
        else:
            if (
                type(payload) is not dict
                or set(payload) != _POST_PAYLOAD_KEYS[path]
                or type(payload["start"]) is not str
                or type(payload["end"]) is not str
            ):
                raise ValidationError(
                    "Request is outside the Home Assistant "
                    "data-query allowlist."
                )
            self._window(payload["start"], payload["end"])
            if path == _SOLAR_PATH and (
                payload["resolution"] != "hourly"
                or type(payload["config_entry"]) is not str
                or _ENTRY_PATTERN.fullmatch(
                    payload["config_entry"]
                ) is None
            ):
                raise ValidationError(
                    "Request is outside the Home Assistant "
                    "data-query allowlist."
                )
        data = None
        if payload is not None:
            try:
                data = json.dumps(
                    payload, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
            except (TypeError, ValueError, UnicodeEncodeError):
                raise ValidationError(
                    "Request payload must be JSON serializable."
                ) from None
        request = urllib.request.Request(
            self._base + path,
            data=data,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with self._opener.open(
                request, timeout=self._timeout
            ) as response:
                status = response.getcode()
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise AuthenticationError(
                    "Home Assistant rejected the access token."
                ) from None
            raise TransportError(
                "Home Assistant request failed with HTTP status "
                f"{exc.code}."
            ) from None
        except urllib.error.URLError:
            raise TransportError(
                "Home Assistant request failed."
            ) from None
        except ssl.SSLError:
            raise TransportError("TLS validation failed.") from None
        except (TimeoutError, socket.timeout):
            raise TransportError(
                "Home Assistant request timed out."
            ) from None
        except (http.client.HTTPException, OSError):
            raise TransportError(
                "Home Assistant request failed."
            ) from None
        if status != 200:
            raise TransportError(
                "Home Assistant request failed with HTTP status "
                f"{status}."
            )
        if len(body) > _MAX_RESPONSE_BYTES:
            raise TransportError(
                "Home Assistant response exceeds the size limit."
            )
        try:
            return json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_reject_pairs,
                parse_constant=_reject_constant,
                parse_float=_finite_float,
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ProtocolError(
                "Home Assistant response is not valid JSON."
            ) from None

    @staticmethod
    def _service_response(response) -> dict:
        if (
            type(response) is not dict
            or type(response.get("service_response")) is not dict
        ):
            raise ProtocolError(
                "Home Assistant action response is invalid."
            )
        return response["service_response"]

    def configuration(self) -> dict:
        result = self._request("GET", "/api/config")
        if type(result) is not dict:
            raise ProtocolError(
                "Home Assistant configuration response is invalid."
            )
        return result

    def services(self) -> list:
        result = self._request("GET", "/api/services")
        if type(result) is not list:
            raise ProtocolError(
                "Home Assistant services response is invalid."
            )
        return result

    def price_state(self, entity_id) -> dict:
        if (
            type(entity_id) is not str
            or _ENTITY_PATTERN.fullmatch(entity_id) is None
        ):
            raise ValidationError("Invalid price entity ID.")
        result = self._request("GET", f"/api/states/{entity_id}")
        if type(result) is not dict:
            raise ProtocolError(
                "Home Assistant state response is invalid."
            )
        return result

    @staticmethod
    def _window(start, end):
        start = _utc(start)
        end = _utc(end)
        if not start < end or end - start > _MAX_WINDOW:
            raise ValidationError("Invalid query window.")
        return start, end

    def tibber_prices(self, start, end) -> dict:
        start, end = self._window(start, end)
        response = self._request(
            "POST",
            _TIBBER_PATH,
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
        )
        return self._service_response(response)

    def solar_forecast(self, entry_id, start, end) -> dict:
        if (
            type(entry_id) is not str
            or _ENTRY_PATTERN.fullmatch(entry_id) is None
        ):
            raise ValidationError(
                "Invalid Forecast.Solar config entry ID."
            )
        start, end = self._window(start, end)
        response = self._request(
            "POST",
            _SOLAR_PATH,
            {
                "config_entry": entry_id,
                "start": start.isoformat(),
                "end": end.isoformat(),
                "resolution": "hourly",
            },
        )
        return self._service_response(response)
