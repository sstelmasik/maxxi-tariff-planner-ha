"""Offline presentation and feedback for dry runs; no device integration."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from .errors import ValidationError
from .load_model import _utc, _zone
from .manual_schedule import MODES

DECISIONS = ("matched", "adjusted", "skipped")
REASONS = ("tibber", "load", "pv", "reserve", "other")
_ACCEPTED_PROPOSALS = ("heuristic_accepted", "whole_day_candidate_selected")
_REJECTED_PROPOSAL = "baseline_used_heuristic_rejected"


def _review_slots(report):
    if (
        type(report) is not dict or report.get("kind") != "maxxi_dry_run_v1"
        or report.get("status") != "simulated"
        or report.get("read_only") is not True
        or report.get("device_commands_generated") is not False
        or report.get("proposal") not in (*_ACCEPTED_PROPOSALS, _REJECTED_PROPOSAL)
        or type(report.get("slots")) is not list
        or not 1 <= len(report["slots"]) <= 672
    ):
        raise ValidationError(
            "Review requires a simulated read-only dry-run report."
        )
    slots = []
    for row in report["slots"]:
        if (
            type(row) is not dict
            or type(row.get("mode")) is not str
            or row["mode"] not in MODES
        ):
            raise ValidationError("Review requires valid dry-run slots.")
        start, end = _utc(row.get("start")), _utc(row.get("end"))
        if (
            start.minute % 15 or start.second or start.microsecond
            or end - start != timedelta(minutes=15)
            or (slots and slots[-1][1] != start)
        ):
            raise ValidationError(
                "Review requires contiguous dry-run quarters."
            )
        slots.append((start, end, row["mode"]))
    return slots


def review_lines(report, timezone):
    slots = _review_slots(report)
    if report["proposal"] == _REJECTED_PROPOSAL:
        return [
            "Manual review: candidate rejected; no windows suggested."
        ]
    zone = _zone(timezone)
    local = [
        (start.astimezone(zone), end.astimezone(zone), mode)
        for start, end, mode in slots
    ]
    if (
        len(
            {
                stamp.utcoffset()
                for start, end, _ in local
                for stamp in (start, end)
            }
        )
        > 1
    ):
        return [
            "Manual review: display withheld across a local clock "
            "change."
        ]
    windows = []
    for start, end, mode in local:
        if mode not in ("charge", "hold"):
            continue
        if (
            windows
            and (windows[-1][1], windows[-1][2]) == (start, mode)
            and windows[-1][0].date() == start.date()
        ):
            windows[-1] = (windows[-1][0], end, mode)
        else:
            windows.append((start, end, mode))
    if not windows:
        return ["Manual review: no charge or hold windows suggested."]
    return [
        f"Model windows for manual review only ({zone.key}):"
    ] + [
        f"  {mode}: "
        f"{start.isoformat(sep=' ', timespec='minutes')} -> "
        f"{end.isoformat(sep=' ', timespec='minutes')}"
        for start, end, mode in windows
    ]


def build_review(report, *, decision, reasons):
    slots = _review_slots(report)
    if decision not in DECISIONS or any(
        reason not in REASONS for reason in reasons
    ):
        raise ValidationError(
            "Unknown manual review decision or reason."
        )
    if (
        report["proposal"] == _REJECTED_PROPOSAL
        and decision != "skipped"
    ):
        raise ValidationError(
            "A rejected candidate can only be marked skipped."
        )
    canonical = json.dumps(
        report, sort_keys=True, separators=(",", ":"),
        allow_nan=False,
    )
    return {
        "kind": "maxxi_manual_review_v1",
        "reviewed_at": datetime.now(UTC).isoformat(),
        "report_sha256": hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest(),
        "start": slots[0][0].isoformat(),
        "end": slots[-1][1].isoformat(),
        "proposal": report["proposal"],
        "decision": decision,
        "reasons": list(dict.fromkeys(reasons)),
        "self_reported": True,
        "physical_execution_verified": False,
    }
