from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import ClassVar

from .errors import ProtocolError, ValidationError

HOUR = timedelta(hours=1)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
SOURCE = "maxxisun-app-1.4.3"
PROTOCOL_VERSION = 3
UNIT = "app_kwh_unverified"
MAX_BATCH_RECORDS = 169


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValidationError("A timezone-aware datetime is required.")
    try:
        if value.utcoffset() is None:
            raise ValueError
        result = value.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ValidationError("Invalid datetime or timezone.") from None
    return result


def validate_window(
    start: datetime,
    end: datetime,
    max_span: timedelta = timedelta(days=7),
) -> tuple[datetime, datetime]:
    start, end = _utc(start), _utc(end)
    if not isinstance(max_span, timedelta) or max_span <= timedelta(0):
        raise ValidationError("A positive range limit is required.")
    if start.microsecond % 1000 or end.microsecond % 1000:
        raise ValidationError("Range precision must not exceed milliseconds.")
    if start < EPOCH or not start < end or end - start > max_span:
        raise ValidationError("Invalid or excessive history range.")
    return start, end


def epoch_milliseconds(value: datetime) -> int:
    delta = _utc(value) - EPOCH
    if delta < timedelta(0):
        raise ValidationError("Pre-epoch timestamps are unsupported.")
    return delta // timedelta(milliseconds=1)


def _measurement(value: object) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float):
        raise ValidationError("History measurements must be finite numbers or null.")
    try:
        result = float(value)
    except (OverflowError, ValueError):
        raise ValidationError("History measurements must be finite numbers or null.") from None
    if not isfinite(result):
        raise ValidationError("History measurements must be finite numbers or null.")
    return result


@dataclass(frozen=True, slots=True)
class HistoryRecord:
    timestamp: datetime
    battery_consumption: float | None
    pv_generation: float | None
    grid_consumption: float | None
    grid_feed_in: float | None

    def __post_init__(self) -> None:
        timestamp = _utc(self.timestamp)
        if timestamp < EPOCH or timestamp.microsecond:
            raise ValidationError("History timestamps require nonnegative whole seconds.")
        object.__setattr__(self, "timestamp", timestamp)
        for name in (
            "battery_consumption",
            "pv_generation",
            "grid_consumption",
            "grid_feed_in",
        ):
            object.__setattr__(self, name, _measurement(getattr(self, name)))


@dataclass(frozen=True, slots=True)
class HistoryBatch:
    start: datetime
    end: datetime
    received_at: datetime
    records: tuple[HistoryRecord, ...]

    source: ClassVar[str] = SOURCE
    protocol_version: ClassVar[int] = PROTOCOL_VERSION
    unit: ClassVar[str] = UNIT
    semantics_verified: ClassVar[bool] = False

    def __post_init__(self) -> None:
        start, end = validate_window(self.start, self.end)
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        object.__setattr__(self, "received_at", _utc(self.received_at))
        if type(self.records) is not tuple or len(self.records) > MAX_BATCH_RECORDS:
            raise ValidationError("Invalid history records.")
        previous = None
        for record in self.records:
            if not isinstance(record, HistoryRecord):
                raise ValidationError("Invalid history record type.")
            if not start <= record.timestamp < end:
                raise ValidationError("History record is outside the requested range.")
            if previous is not None and record.timestamp <= previous:
                raise ValidationError("History timestamps must be strictly increasing.")
            previous = record.timestamp


def parse_history(
    data: object,
    *,
    start: datetime,
    end: datetime,
    received_at: datetime | None = None,
) -> HistoryBatch:
    start, end = validate_window(start, end)
    received_at = _utc(received_at if received_at is not None else datetime.now(UTC))
    if type(data) is not list:
        raise ProtocolError("History data must be a compact array.")
    if not data:
        return HistoryBatch(start, end, received_at, ())
    if (len(data) - 1) % 4 or (len(data) - 1) // 4 > MAX_BATCH_RECORDS:
        raise ProtocolError("Invalid history block length.")
    seconds = data[0]
    if type(seconds) not in (int, float):
        raise ProtocolError("History start time must be epoch seconds.")
    try:
        if not isfinite(seconds) or seconds < 0 or int(seconds) != seconds:
            raise ValueError
        base = EPOCH + timedelta(seconds=int(seconds))
    except (ValueError, OverflowError, TypeError):
        raise ProtocolError("Invalid history start time in seconds.") from None
    records = []
    try:
        for offset in range(1, len(data), 4):
            timestamp = base + (offset - 1) // 4 * HOUR
            record = HistoryRecord(timestamp, *data[offset : offset + 4])
            if start <= timestamp < end:
                records.append(record)
    except (ValidationError, OverflowError):
        raise ProtocolError("Invalid history measurement block.") from None
    return HistoryBatch(start, end, received_at, tuple(records))
