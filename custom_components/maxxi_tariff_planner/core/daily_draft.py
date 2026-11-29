"""Read-only next-day draft runner with bounded, restart-safe retries."""

import argparse
import fcntl
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import cli
from .cache import validate_device_name
from .errors import MaxxiError, ValidationError
from .load_model import _utc
from .planning_inputs import daily_draft_horizon
from .private_io import _check_private_dir, _resolve, read_private_json, write_private_json
from .recording_store import RecordingStore

BERLIN = ZoneInfo("Europe/Berlin")


def _device(recordings):
    try:
        with RecordingStore(recordings, readonly=True) as store:
            rows = store._connection().execute("SELECT DISTINCT device FROM captures LIMIT 2").fetchall()
    except sqlite3.Error:
        raise ValidationError("Unable to identify the recorded device.") from None
    if len(rows) != 1:
        raise ValidationError("A unique device in the recordings database is required.")
    return validate_device_name(rows[0][0])


def _generate(config, data, work, now, run_cli):
    start, _, end = daily_draft_horizon(now)
    cutoff = now.isoformat(timespec="milliseconds")
    training_start = (now - timedelta(days=9)).replace(minute=0, second=0, microsecond=0)
    recordings = data / "recordings.sqlite3"
    device = _device(recordings)
    forecast = work / "forecast.json"
    inputs = work / "inputs.json"
    report = work / "dry-run.json"
    if run_cli([
        "forecast", "--device", device, "--start", training_start.isoformat(),
        "--end", cutoff, "--at", start.isoformat(), "--hours",
        str((end - start) // timedelta(hours=1)), "--recordings", str(recordings),
        "--cache", str(data / "history.sqlite3"), "--output", str(forecast),
    ]):
        return None, "forecast_failed"
    load = read_private_json(forecast)
    if load["status"] != "estimated":
        return None, "forecast_unavailable"
    if run_cli([
        "prepare-inputs", "--daily-draft", "--allow-live", "--device", device,
        "--config", str(config / "planner-inputs.json"),
        "--session-file", str(config / "session.json"),
        "--api-key-file", str(config / "app-client-api-key"),
        "--ha-token-file", str(config / "ha-token"), "--forecast", str(forecast),
        "--output", str(inputs),
    ]):
        return None, "inputs_unavailable"
    if run_cli(["dry-run", "--forecast", str(forecast), "--scenario", str(inputs), "--output", str(report)]):
        return None, "simulation_failed"
    result = read_private_json(report)
    if result["status"] != "simulated":
        return None, result.get("reason", "simulation_unavailable")
    return {
        "kind": "maxxi_daily_draft_v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "target": result["daily_draft_target"],
        "load_forecast": {
            key: load[key] for key in (
                "method", "yesterday_local_date", "usable_week_days", "slot_method_counts",
            )
        },
        "report": result,
        "device_commands_generated": False,
    }, None


def run_due(config, data, *, now, generator=_generate, run_cli=cli.main):
    """Attempt at most once per local quarter, never replace a successful draft."""
    local = _utc(now).astimezone(BERLIN)
    minute = local.hour * 60 + local.minute
    if not 15 * 60 + 15 <= minute < 23 * 60:
        return "outside_draft_window"
    config, data = _resolve(config), _resolve(data)
    _check_private_dir(config)
    _check_private_dir(data)
    archive = data / "daily-drafts"
    archive.mkdir(mode=0o700, exist_ok=True)
    archive = _resolve(archive)
    _check_private_dir(archive)
    lock = archive / ".lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "planner_busy"
        target_date = (local.date() + timedelta(days=1)).isoformat()
        published = archive / f"draft-{target_date}.json"
        if published.exists():
            return "draft_already_available"
        attempt = archive / f"{target_date}-{minute // 15:02d}"
        try:
            attempt.mkdir(mode=0o700)
        except FileExistsError:
            return "attempt_already_recorded"
        try:
            draft, reason = generator(config, data, attempt, now, run_cli)
        except (MaxxiError, OSError):
            draft, reason = None, "local_setup_or_input_error"
        if draft is not None:
            staged = write_private_json(attempt / "draft.json", draft)
            os.link(staged, published, follow_symlinks=False)
        status = "draft_available" if draft is not None else reason
        write_private_json(attempt / "status.json", {"status": status, "attempted_at": now.isoformat()})
        return status
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-live", action="store_true", required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--loop", action="store_true")
    args = parser.parse_args(argv)
    previous = None
    while True:
        try:
            status = run_due(args.config_dir, args.data_dir, now=datetime.now(UTC))
        except (MaxxiError, OSError):
            status = "private_deployment_setup_error"
        if status != previous:
            print("Daily planner:", status)
            previous = status
        if not args.loop:
            return 0 if status in {"draft_available", "draft_already_available"} else 1
        time.sleep(30)


if __name__ == "__main__":
    raise SystemExit(main())
