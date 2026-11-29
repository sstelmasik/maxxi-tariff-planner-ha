from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

from .cache import validate_device_name
from .client import _checked_token
from .errors import ProtocolError, ValidationError
from .transport import API_URL

_MAX_FILE_BYTES = 16 * 1024
_SCHEMA_KEYS_V1 = {"version", "api_url", "client_id_sha256", "token"}
_SCHEMA_KEYS_V2 = _SCHEMA_KEYS_V1 | {"device_name"}
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _reject_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("nonfinite constant")


def _strict_loads(data: bytes):
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValidationError("Unsafe session file.") from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_pairs,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        raise ValidationError("Unsafe session file.") from None


def _check_private_dir(directory: Path) -> None:
    info = directory.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValidationError("Unsafe session file.")


def _reject_symlink_components(requested: Path) -> None:
    cursor = Path(requested.anchor)
    for part in requested.parts[1:]:
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                raise ValidationError("Unsafe session file.")
        except OSError:
            raise ValidationError("Unsafe session file.") from None


def validate_session_path(path) -> Path:
    try:
        requested = Path(path).expanduser()
        if not requested.is_absolute():
            requested = Path.cwd() / requested
        _reject_symlink_components(requested)
        try:
            resolved = requested.resolve()
        except (OSError, RuntimeError):
            raise ValidationError("Unsafe session file.") from None
        if resolved.is_relative_to(_PROJECT_ROOT):
            raise ValidationError("Unsafe session file.")
        parent = resolved.parent
        if resolved.exists():
            info = resolved.stat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ValidationError("Unsafe session file.")
        if parent.exists():
            _check_private_dir(parent)
    except ValidationError:
        raise
    except (OSError, TypeError, ValueError):
        raise ValidationError("Unsafe session file.") from None
    return resolved


class SessionStore:
    def __init__(self, path, identity) -> None:
        self._path = validate_session_path(path)
        self._expected_id = hashlib.sha256(
            identity.api.encode("utf-8")
        ).hexdigest()
        self._lock_fd: int | None = None
        self._loaded = False
        self._cached_token: str | None = None
        self._cached_device: str | None = None

    def _require_lock(self) -> None:
        if self._lock_fd is None:
            raise ValidationError("Session store is not open.")

    def __enter__(self) -> "SessionStore":
        try:
            self._path = validate_session_path(self._path)
            parent = self._path.parent
            if not parent.exists():
                missing = []
                cursor = parent
                while not cursor.exists():
                    missing.append(cursor)
                    cursor = cursor.parent
                for directory in reversed(missing):
                    directory.mkdir(mode=0o700)
            _check_private_dir(parent)
            lock_path = Path(str(self._path) + ".lock")
            fd = os.open(
                lock_path,
                os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ValidationError("Unsafe session file.")
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise ValidationError(
                    "Session store is busy; another command may be running."
                ) from None
            except BaseException:
                os.close(fd)
                raise
            self._lock_fd = fd
        except ValidationError:
            raise
        except OSError:
            raise ValidationError("Unsafe session file.") from None
        return self

    def __exit__(self, *exc) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None
        self._loaded = False
        self._cached_token = None
        self._cached_device = None

    def _read_file(self) -> bytes | None:
        if not self._path.exists():
            return None
        try:
            fd = os.open(
                self._path,
                os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
            )
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ValidationError("Unsafe session file.")
                data = os.read(fd, _MAX_FILE_BYTES + 1)
            finally:
                os.close(fd)
        except ValidationError:
            raise
        except OSError:
            raise ValidationError("Unsafe session file.") from None
        if len(data) > _MAX_FILE_BYTES or not data:
            raise ValidationError("Unsafe session file.")
        return data

    def _parse(self, parsed) -> tuple[str | None, str | None]:
        if type(parsed) is not dict:
            raise ValidationError("Unsafe session file.")
        keys = set(parsed)
        version = parsed.get("version")
        if version == 1:
            expected_device = None
            expected_keys = _SCHEMA_KEYS_V1
        elif version == 2:
            expected_keys = _SCHEMA_KEYS_V2
            candidate = parsed.get("device_name")
            if candidate is not None:
                validate_device_name(candidate)
            expected_device = candidate
        else:
            raise ValidationError("Unsafe session file.")
        if type(version) is not int or keys != expected_keys:
            raise ValidationError("Unsafe session file.")
        if (
            parsed["api_url"] != API_URL
            or parsed["client_id_sha256"] != self._expected_id
        ):
            raise ValidationError("Unsafe session file.")
        token = parsed["token"]
        if token is not None:
            try:
                token = _checked_token(token)
            except ProtocolError:
                raise ValidationError("Unsafe session file.") from None
        if token is None and expected_device is not None:
            raise ValidationError("Unsafe session file.")
        return token, expected_device

    def _load_record(self) -> None:
        if self._loaded:
            return
        data = self._read_file()
        if data is None:
            self._cached_token = None
            self._cached_device = None
        else:
            self._cached_token, self._cached_device = self._parse(
                _strict_loads(data)
            )
        self._loaded = True

    def load(self) -> str | None:
        self._require_lock()
        self._load_record()
        return self._cached_token

    @property
    def device_name(self) -> str | None:
        self._require_lock()
        self._load_record()
        return self._cached_device

    def _write_record(self, token, device) -> None:
        record = {
            "version": 2,
            "api_url": API_URL,
            "client_id_sha256": self._expected_id,
            "token": token,
            "device_name": device,
        }
        try:
            body = json.dumps(record, allow_nan=False).encode("utf-8")
            fd, temp_name = tempfile.mkstemp(
                dir=self._path.parent, prefix=".sess-", suffix=".tmp"
            )
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(body)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_name, self._path)
            except BaseException:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
                raise
        except ValidationError:
            raise
        except OSError:
            raise ValidationError("Unsafe session file.") from None

    def save(self, token: str | None) -> None:
        self._require_lock()
        if token is not None:
            _checked_token(token)
        self._load_record()
        if token is None:
            self._write_record(None, None)
            self._cached_token = None
            self._cached_device = None
        else:
            self._write_record(token, self._cached_device)
            self._cached_token = token

    def remember_device(self, name: str) -> None:
        self._require_lock()
        validate_device_name(name)
        self._load_record()
        if self._cached_token is None:
            raise ValidationError(
                "A confirmed session token is required to remember a device."
            )
        self._write_record(self._cached_token, name)
        self._cached_device = name
