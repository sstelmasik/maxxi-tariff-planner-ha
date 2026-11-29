import os
from pathlib import Path
import sqlite3
import stat
from collections.abc import Iterable
from datetime import datetime, timedelta

from .errors import ProtocolError, ValidationError
from .history import (
    EPOCH,
    PROTOCOL_VERSION,
    SOURCE,
    UNIT,
    HistoryBatch,
    HistoryRecord,
    epoch_milliseconds,
    validate_window,
)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_METADATA = {
    "schema_version": "1",
    "source": SOURCE,
    "protocol_version": str(PROTOCOL_VERSION),
    "unit": UNIT,
    "semantics_verified": "false",
    "range_convention": "[start,end)-UTC",
    "measurement_kind": "unverified-app-energy-series",
}
_COLUMNS = (
    "device",
    "timestamp_ms",
    "battery_consumption",
    "pv_generation",
    "grid_consumption",
    "grid_feed_in",
    "received_at_ms",
)


def validate_device_name(device_name: str) -> str:
    if (
        not isinstance(device_name, str)
        or not 1 <= len(device_name) <= 256
        or device_name.strip() != device_name
        or any(ord(char) < 32 or ord(char) == 127 for char in device_name)
    ):
        raise ValidationError("An exact, nonempty device identifier is required.")
    return device_name


def validate_cache_path(path: str | Path) -> Path:
    try:
        requested = Path(path).expanduser()
        if requested.is_symlink():
            raise ValidationError("Symlink cache files are not allowed.")
        resolved = requested.resolve()
        if resolved.is_relative_to(_PROJECT_ROOT):
            raise ValidationError("Private history must be stored outside the project.")
        if resolved.exists():
            info = resolved.stat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o077
                or info.st_uid != os.getuid()
            ):
                raise ValidationError("Cache requires an owner-only regular file.")
        return resolved
    except (OSError, TypeError, ValueError):
        raise ValidationError("Invalid private history cache path.") from None


class HistoryCache:
    source = SOURCE
    protocol_version = PROTOCOL_VERSION
    unit = UNIT
    semantics_verified = False

    def __init__(self, path: str | Path) -> None:
        self._db: sqlite3.Connection | None = None
        try:
            resolved = validate_cache_path(path)
            resolved.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(resolved, flags, 0o600)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_mode & 0o077
                    or info.st_uid != os.getuid()
                ):
                    raise ValidationError("Cache requires an owner-only regular file.")
                initialize = info.st_size == 0
            finally:
                os.close(fd)
            self._db = sqlite3.connect(resolved, timeout=5)
            self._db.execute("PRAGMA trusted_schema = OFF")
            if initialize:
                self._initialize()
            self._check_schema()
        except (OSError, sqlite3.Error):
            self.close()
            raise ValidationError("Unable to open the private history cache.") from None
        except ValidationError:
            self.close()
            raise

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            raise ValidationError("History cache is closed.")
        return self._db

    def _initialize(self) -> None:
        db = self._connection()
        with db:
            db.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute(
                "CREATE TABLE history ("
                "device TEXT NOT NULL, timestamp_ms INTEGER NOT NULL,"
                "battery_consumption REAL, pv_generation REAL,"
                "grid_consumption REAL, grid_feed_in REAL,"
                "received_at_ms INTEGER NOT NULL,"
                "PRIMARY KEY (device, timestamp_ms))"
            )
            db.executemany("INSERT INTO metadata VALUES (?, ?)", _METADATA.items())
            db.execute("PRAGMA user_version = 1")

    def _check_schema(self) -> None:
        db = self._connection()
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        unsupported = db.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type IN ('trigger', 'view')"
        ).fetchone()[0]
        if (
            tables != {"metadata", "history"}
            or unsupported
            or db.execute("PRAGMA user_version").fetchone()[0] != 1
            or tuple(row[1] for row in db.execute("PRAGMA table_info(history)")) != _COLUMNS
            or dict(db.execute("SELECT key, value FROM metadata")) != _METADATA
        ):
            raise ValidationError("Unknown history cache schema or measurement semantics.")

    def put_batches(self, device_name: str, batches: Iterable[HistoryBatch]) -> int:
        device_name = validate_device_name(device_name)
        batches = tuple(batches)
        if any(not isinstance(batch, HistoryBatch) for batch in batches):
            raise ValidationError("Only validated history batches can be cached.")
        rows = [
            (
                device_name,
                epoch_milliseconds(record.timestamp),
                record.battery_consumption,
                record.pv_generation,
                record.grid_consumption,
                record.grid_feed_in,
                epoch_milliseconds(batch.received_at),
            )
            for batch in batches
            for record in batch.records
        ]
        db = self._connection()
        try:
            self._check_schema()
            with db:
                db.executemany(
                    "INSERT INTO history VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(device, timestamp_ms) DO UPDATE SET "
                    "battery_consumption=excluded.battery_consumption,"
                    "pv_generation=excluded.pv_generation,"
                    "grid_consumption=excluded.grid_consumption,"
                    "grid_feed_in=excluded.grid_feed_in,"
                    "received_at_ms=excluded.received_at_ms "
                    "WHERE excluded.received_at_ms >= history.received_at_ms",
                    rows,
                )
        except sqlite3.Error:
            raise ValidationError("History cache transaction failed.") from None
        return len(rows)

    def get_records(
        self, device_name: str, start: datetime, end: datetime
    ) -> tuple[HistoryRecord, ...]:
        device_name = validate_device_name(device_name)
        start, end = validate_window(start, end, max_span=timedelta(days=31))
        try:
            self._check_schema()
            rows = self._connection().execute(
                "SELECT timestamp_ms, battery_consumption, pv_generation,"
                "grid_consumption, grid_feed_in FROM history "
                "WHERE device = ? AND timestamp_ms >= ? AND timestamp_ms < ? "
                "ORDER BY timestamp_ms",
                (device_name, epoch_milliseconds(start), epoch_milliseconds(end)),
            ).fetchall()
            records = []
            for timestamp_ms, *values in rows:
                if type(timestamp_ms) is not int or timestamp_ms < 0:
                    raise ValueError
                record = HistoryRecord(EPOCH + timedelta(milliseconds=timestamp_ms), *values)
                if not start <= record.timestamp < end:
                    raise ValueError
                records.append(record)
            return tuple(records)
        except (sqlite3.Error, ValueError, OverflowError):
            raise ProtocolError("Invalid cached history data.") from None

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def __enter__(self) -> "HistoryCache":
        self._connection()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
