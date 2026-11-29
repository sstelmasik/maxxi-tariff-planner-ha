from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

from .cache import HistoryCache, validate_device_name
from .errors import ProtocolError, ValidationError
from .history import HistoryBatch, validate_window


class HistoryReader(Protocol):
    def get_history(
        self, device_name: str, start: datetime, end: datetime
    ) -> HistoryBatch: ...


@dataclass(frozen=True, slots=True)
class ImportResult:
    start: datetime
    end: datetime
    requested_windows: int
    imported_records: int
    cache_records: int


def import_history(
    client: HistoryReader,
    cache: HistoryCache,
    device_name: str,
    start: datetime,
    end: datetime,
    *,
    chunk_hours: int = 24,
) -> ImportResult:
    device_name = validate_device_name(device_name)
    start, end = validate_window(start, end, max_span=timedelta(days=31))
    if type(chunk_hours) is not int or not 1 <= chunk_hours <= 168:
        raise ValidationError("History chunks must be between 1 and 168 hours.")
    batches = []
    cursor = start
    while cursor < end:
        boundary = cursor + min(timedelta(hours=chunk_hours), end - cursor)
        batch = client.get_history(device_name, cursor, boundary)
        if (
            not isinstance(batch, HistoryBatch)
            or batch.start != cursor
            or batch.end != boundary
        ):
            raise ProtocolError("History response does not match its requested window.")
        batches.append(batch)
        cursor = boundary
    count = cache.put_batches(device_name, batches)
    return ImportResult(
        start,
        end,
        len(batches),
        count,
        len(cache.get_records(device_name, start, end)),
    )
