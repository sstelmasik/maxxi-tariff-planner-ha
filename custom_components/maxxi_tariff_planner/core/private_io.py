import json
import math
import os
import stat
from pathlib import Path

from .errors import ValidationError

_MAX_JSON_BYTES = 4 * 1024 * 1024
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


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("nonfinite JSON number")
    return value


def _reject_symlink_components(requested: Path) -> None:
    cursor = Path(requested.anchor)
    for part in requested.parts[1:]:
        cursor = cursor / part
        try:
            if cursor.is_symlink():
                raise ValidationError("Unsafe private JSON file.")
        except OSError:
            raise ValidationError("Unsafe private JSON file.") from None


def _resolve(path) -> Path:
    try:
        requested = Path(path).expanduser()
        if not requested.is_absolute():
            requested = Path.cwd() / requested
        _reject_symlink_components(requested)
        return requested.resolve()
    except ValidationError:
        raise
    except (OSError, TypeError, ValueError, RuntimeError):
        raise ValidationError("Unsafe private JSON file.") from None


def _check_private_dir(directory: Path) -> None:
    info = directory.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValidationError("Unsafe private JSON file.")


def read_private_json(path):
    resolved = _resolve(path)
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
                raise ValidationError("Unsafe private JSON file.")
            data = os.read(fd, _MAX_JSON_BYTES + 1)
        finally:
            os.close(fd)
    except ValidationError:
        raise
    except OSError:
        raise ValidationError("Unsafe private JSON file.") from None
    if not data or len(data) > _MAX_JSON_BYTES:
        raise ValidationError("Unsafe private JSON file.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValidationError("Unsafe private JSON file.") from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_pairs,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (ValueError, RecursionError):
        raise ValidationError("Unsafe private JSON file.") from None


def write_private_json(path, document) -> Path:
    resolved = _resolve(path)
    if resolved.is_relative_to(_PROJECT_ROOT):
        raise ValidationError("Unsafe private JSON file.")
    parent = resolved.parent
    if not parent.exists():
        raise ValidationError("Unsafe private JSON file.")
    _check_private_dir(parent)
    try:
        body = json.dumps(document, indent=2, allow_nan=False)
    except (ValueError, TypeError, OverflowError):
        raise ValidationError("Unsafe private JSON file.") from None
    try:
        fd = os.open(
            resolved,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise ValidationError("Unsafe private JSON file.")
            data = body.encode("utf-8")
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
    except ValidationError:
        raise
    except OSError:
        raise ValidationError("Unsafe private JSON file.") from None
    return resolved
