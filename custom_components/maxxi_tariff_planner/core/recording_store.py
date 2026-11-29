import json
import math
import os
import sqlite3
import stat
from datetime import datetime, timedelta
from pathlib import Path

from .cache import validate_device_name
from .errors import ProtocolError, ValidationError
from .history import EPOCH, epoch_milliseconds
from .load_model import partition_capture
from .private_io import _finite_float
from .session import validate_session_path

_METADATA = {
    "version": "1",
    "kind": "maxxi_app_recording",
    "semantics": "app_reported_not_physically_calibrated",
}
_CAPTURES_COLUMNS = ("device", "captured_at_ms", "document")
_SAMPLES_COLUMNS = (
    "device",
    "source",
    "timestamp_ms",
    "value_status",
    "value_w",
    "received_at_ms",
)
_TABLES = ("metadata", "captures", "power_samples")


def validate_recording_path(path) -> Path:
    try:
        return validate_session_path(path)
    except ValidationError:
        raise ValidationError("Unsafe recording path.") from None


def _reject_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("nonfinite constant")


def _strict_loads(text: str):
    try:
        return json.loads(
            text,
            object_pairs_hook=_reject_pairs,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (ValueError, RecursionError):
        raise ValidationError("Invalid stored recording document.") from None


def _instant_ms(value) -> int:
    if isinstance(value, datetime):
        instant = value
    elif isinstance(value, str):
        try:
            instant = datetime.fromisoformat(value)
        except ValueError:
            raise ValidationError("Invalid capture timestamp.") from None
    else:
        raise ValidationError("Invalid capture timestamp.")
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValidationError("Invalid capture timestamp.")
    return epoch_milliseconds(instant)


def _iso_from_ms(value: int) -> str:
    return (EPOCH + timedelta(milliseconds=value)).isoformat()


def _window_ms(start, end) -> tuple[int, int]:
    start_ms = _instant_ms(start)
    end_ms = _instant_ms(end)
    if start_ms >= end_ms:
        raise ValidationError("The recording window start must precede its end.")
    return start_ms, end_ms


def _check_private_dir(directory: Path) -> None:
    info = directory.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValidationError("Unsafe recording path.")


class RecordingStore:
    def __init__(self, path, *, readonly: bool = False) -> None:
        self._db: sqlite3.Connection | None = None
        self._readonly = readonly
        self._path = validate_recording_path(path)
        try:
            if readonly:
                if not self._path.exists():
                    raise ValidationError("Recording database is absent.")
                info = self._path.stat()
                if not stat.S_ISREG(info.st_mode):
                    raise ValidationError("Unsafe recording path.")
                uri = self._path.as_uri() + "?mode=ro"
                self._db = sqlite3.connect(
                    uri, uri=True, timeout=5
                )
            else:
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
                fd = os.open(
                    self._path,
                    os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                try:
                    info = os.fstat(fd)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_uid != os.getuid()
                        or info.st_mode & 0o077
                    ):
                        raise ValidationError("Unsafe recording path.")
                    initialize = info.st_size == 0
                finally:
                    os.close(fd)
                self._db = sqlite3.connect(self._path, timeout=5)
            self._db.execute("PRAGMA trusted_schema = OFF")
            if not readonly and initialize:
                self._initialize()
            self._check_schema()
        except ValidationError:
            self.close()
            raise
        except (OSError, sqlite3.Error):
            self.close()
            raise ValidationError("Unable to open the recording store.") from None

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            raise ValidationError("Recording store is closed.")
        return self._db

    def _initialize(self) -> None:
        db = self._connection()
        with db:
            db.execute(
                "CREATE TABLE metadata ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE captures ("
                "device TEXT NOT NULL, captured_at_ms INTEGER NOT NULL,"
                "document TEXT NOT NULL,"
                "PRIMARY KEY(device, captured_at_ms))"
            )
            db.execute(
                "CREATE TABLE power_samples ("
                "device TEXT NOT NULL, source TEXT NOT NULL,"
                "timestamp_ms INTEGER NOT NULL,"
                "value_status TEXT NOT NULL, value_w REAL,"
                "received_at_ms INTEGER NOT NULL,"
                "PRIMARY KEY(device, source, timestamp_ms))"
            )
            db.executemany(
                "INSERT INTO metadata VALUES (?, ?)", _METADATA.items()
            )
            db.execute("PRAGMA user_version = 1")

    def _check_schema(self) -> None:
        db = self._connection()
        try:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            unsupported = db.execute(
                "SELECT COUNT(*) FROM sqlite_master "
                "WHERE type IN ('trigger', 'view')"
            ).fetchone()[0]
            metadata_ok = dict(
                db.execute("SELECT key, value FROM metadata")
            ) == _METADATA
            captures_ok = tuple(
                row[1] for row in db.execute("PRAGMA table_info(captures)")
            ) == _CAPTURES_COLUMNS
            samples_ok = tuple(
                row[1]
                for row in db.execute("PRAGMA table_info(power_samples)")
            ) == _SAMPLES_COLUMNS
            version = db.execute("PRAGMA user_version").fetchone()[0]
            journal = db.execute("PRAGMA journal_mode").fetchone()[0]
        except sqlite3.Error:
            raise ValidationError("Unknown recording store schema.") from None
        if (
            tables != set(_TABLES)
            or unsupported
            or not metadata_ok
            or not captures_ok
            or not samples_ok
            or version != 1
            or journal != "delete"
        ):
            raise ValidationError("Unknown recording store schema.")

    def append(self, capture) -> None:
        if self._readonly:
            raise ValidationError("Recording store is read-only.")
        header, samples = partition_capture(capture)
        if type(header) is not dict:
            raise ValidationError("Invalid capture document.")
        device = header.get("device")
        validate_device_name(device)
        captured_ms = _instant_ms(header.get("captured_at"))
        try:
            document = json.dumps(
                header, allow_nan=False, sort_keys=True
            )
        except (ValueError, TypeError, OverflowError):
            raise ValidationError("Invalid capture document.") from None
        rows = []
        for sample in samples if isinstance(samples, (list, tuple)) else ():
            if type(sample) is not dict:
                raise ValidationError("Invalid capture document.")
            source = sample.get("source")
            if type(source) is not str or not source:
                raise ValidationError("Invalid capture document.")
            try:
                timestamp_ms = _instant_ms(sample.get("timestamp"))
            except ValidationError:
                continue
            value_status = sample.get("value_status")
            if type(value_status) is not str or not value_status:
                raise ValidationError("Invalid capture document.")
            value_w = sample.get("value_w")
            if value_w is not None:
                if type(value_w) not in (int, float) or not math.isfinite(
                    value_w
                ):
                    raise ValidationError("Invalid capture document.")
            received_ms = _instant_ms(sample.get("received_at"))
            rows.append(
                (
                    device,
                    source,
                    timestamp_ms,
                    value_status,
                    value_w,
                    received_ms,
                )
            )
        db = self._connection()
        try:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute(
                "SELECT MAX(captured_at_ms) FROM captures WHERE device = ?",
                (device,),
            ).fetchone()[0]
            if latest is not None and captured_ms <= latest:
                raise ValidationError(
                    "Capture time must increase for a device."
                )
            db.execute(
                "INSERT INTO captures VALUES (?, ?, ?)",
                (device, captured_ms, document),
            )
            db.executemany(
                "INSERT INTO power_samples VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(device, source, timestamp_ms) DO UPDATE SET "
                "value_status=excluded.value_status,"
                "value_w=excluded.value_w,"
                "received_at_ms=excluded.received_at_ms "
                "WHERE excluded.received_at_ms >= "
                "power_samples.received_at_ms",
                rows,
            )
            db.commit()
        except ValidationError:
            self._rollback(db)
            raise
        except sqlite3.Error:
            self._rollback(db)
            raise ValidationError("Recording store transaction failed.") from None

    @staticmethod
    def _rollback(db) -> None:
        try:
            db.rollback()
        except sqlite3.Error:
            pass

    def get_captures(self, device, start, end) -> tuple:
        device = validate_device_name(device)
        start_ms, end_ms = _window_ms(start, end)
        try:
            rows = self._connection().execute(
                "SELECT document FROM captures "
                "WHERE device=? AND captured_at_ms<=? AND "
                "(captured_at_ms>=? OR captured_at_ms=("
                "SELECT MAX(captured_at_ms) FROM captures "
                "WHERE device=? AND captured_at_ms<?"
                ")) "
                "ORDER BY captured_at_ms",
                (device, end_ms, start_ms, device, start_ms),
            ).fetchall()
        except sqlite3.Error:
            raise ValidationError("Recording store query failed.") from None
        headers = []
        for (document,) in rows:
            if type(document) is not str:
                raise ProtocolError("Invalid stored recording document.")
            header = _strict_loads(document)
            if type(header) is not dict:
                raise ProtocolError("Invalid stored recording document.")
            headers.append(header)
        return tuple(headers)

    def get_power_samples(self, device, start, end) -> tuple:
        device = validate_device_name(device)
        start_ms, end_ms = _window_ms(start, end)
        try:
            rows = self._connection().execute(
                "SELECT source,timestamp_ms,value_status,value_w,"
                "received_at_ms FROM power_samples "
                "WHERE device=? AND timestamp_ms>=? AND timestamp_ms<? "
                "AND received_at_ms<=? "
                "ORDER BY timestamp_ms,source",
                (device, start_ms, end_ms, end_ms),
            ).fetchall()
        except sqlite3.Error:
            raise ValidationError("Recording store query failed.") from None
        samples = []
        for source, timestamp_ms, value_status, value_w, received_ms in rows:
            if (
                type(source) is not str
                or type(timestamp_ms) is not int
                or timestamp_ms < 0
                or type(value_status) is not str
                or type(received_ms) is not int
                or received_ms < 0
            ):
                raise ProtocolError("Invalid stored recording document.")
            if value_w is not None and (
                type(value_w) not in (int, float)
                or not math.isfinite(value_w)
            ):
                raise ProtocolError("Invalid stored recording document.")
            samples.append(
                {
                    "source": source,
                    "timestamp": _iso_from_ms(timestamp_ms),
                    "value_status": value_status,
                    "value_w": value_w,
                    "received_at": _iso_from_ms(received_ms),
                }
            )
        return tuple(samples)

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def __enter__(self) -> "RecordingStore":
        self._connection()
        return self

    def __exit__(self, *_args) -> None:
        self.close()
