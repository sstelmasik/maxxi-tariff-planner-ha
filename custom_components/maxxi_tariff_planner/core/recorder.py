import time

from .load_model import validate_recording_options


def _count_unavailable(capture) -> int:
    if type(capture) is not dict:
        return 0
    report = capture.get("report")
    if type(report) is not dict:
        return 0
    sources = report.get("sources")
    if type(sources) is not dict:
        return 0
    count = 0
    for source in sources.values():
        if type(source) is dict and source.get("status") == "unavailable":
            count += 1
    return count


def record_cycles(
    capture_once,
    store,
    *,
    samples=120,
    interval_seconds=60,
    sleep=time.sleep,
    clock=time.monotonic,
) -> dict:
    validate_recording_options(samples, interval_seconds)
    cycles = 0
    source_failures = 0
    for _ in range(samples):
        started = clock()
        capture = capture_once()
        store.append(capture)
        cycles += 1
        source_failures += _count_unavailable(capture)
        if cycles < samples:
            remaining = interval_seconds - (clock() - started)
            if remaining > 0:
                sleep(remaining)
    return {"cycles": cycles, "source_failures": source_failures}
