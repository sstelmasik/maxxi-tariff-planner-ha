import http.client
import json
import math
import socket
import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any, Protocol

from .errors import ProtocolError, TransportError, ValidationError

API_URL = "https://api.maxxisun.app:3000"
DEFAULT_TIMEOUT = 15.0
DEFAULT_MIN_INTERVAL = 1.0
MAX_RESPONSE_BYTES = 1 << 20


class Transport(Protocol):
    def post(
        self, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> dict: ...


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _RefuseRedirects(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )


def _finite_number(value, name, minimum, maximum) -> float:
    if (
        type(value) not in (int, float)
        or not math.isfinite(value)
        or not minimum <= value <= maximum
    ):
        raise ValidationError(f"{name} must be a finite number in range.")
    return float(value)


def _reject_constant(value):
    raise ValueError("nonfinite JSON constant")


def _no_duplicate_keys(pairs):
    result = {}
    for key, item in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = item
    return result


class UrllibTransport:
    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_bytes: int = MAX_RESPONSE_BYTES,
        opener: Any = None,
        sleep: Any = time.sleep,
        clock: Any = time.monotonic,
    ) -> None:
        self._timeout = _finite_number(timeout, "timeout", 0, 120)
        if not 0 < self._timeout:
            raise ValidationError("timeout must be a finite number in range.")
        self._min_interval = _finite_number(min_interval, "min_interval", 0, 60)
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_RESPONSE_BYTES:
            raise ValidationError("A positive response byte limit is required.")
        self._max_bytes = max_bytes
        self._opener = opener if opener is not None else _build_opener()
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None

    def _throttle(self) -> None:
        now = self._clock()
        if self._last_request is not None:
            delay = self._min_interval - (now - self._last_request)
            if delay > 0:
                self._sleep(delay)
        self._last_request = self._clock()

    def post(
        self, headers: Mapping[str, str], payload: Mapping[str, Any]
    ) -> dict:
        self._throttle()
        try:
            body = json.dumps(
                payload, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError, UnicodeEncodeError):
            raise ValidationError("Payload must be JSON serializable.") from None
        request = urllib.request.Request(
            API_URL, data=body, headers=dict(headers), method="POST"
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                status = response.getcode()
                data = response.read(self._max_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise TransportError(
                f"Backend request failed with HTTP status {exc.code}."
            ) from None
        except urllib.error.URLError:
            raise TransportError("Backend request failed.") from None
        except ssl.SSLError:
            raise TransportError("TLS validation failed.") from None
        except (TimeoutError, socket.timeout):
            raise TransportError("Backend request timed out.") from None
        except (http.client.HTTPException, OSError):
            raise TransportError("Backend request failed.") from None
        if status != 200:
            raise TransportError(
                f"Backend request failed with HTTP status {status}."
            )
        if len(data) > self._max_bytes:
            raise TransportError("Backend response exceeds the size limit.")
        try:
            decoded = json.loads(
                data.decode("utf-8"),
                parse_constant=_reject_constant,
                object_pairs_hook=_no_duplicate_keys,
            )
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ProtocolError("Backend response is not valid JSON.") from None
        if type(decoded) is not dict:
            raise ProtocolError("Backend response must be a JSON object.")
        return decoded
