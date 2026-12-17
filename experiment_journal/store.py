"""Append-only public experiment summaries, separate from control and model internals."""
from __future__ import annotations

import fcntl
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

MAX_EVENT_BYTES = 256 * 1024
MAX_STREAM_BYTES = 64 * 1024 * 1024
ENUMS = {
    "kind": {"experiment", "intervention", "correction", "observation"},
    "environment": {"hardware", "simulation", "analysis", "planned"},
    "status": {"completed", "incomplete", "planned", "failed"},
}


def timestamp(value):
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        if not math.isfinite(value):
            raise ValueError("Timestamp must be finite")
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("Source timestamp is outside the supported date range") from exc
    if not isinstance(value, str):
        raise ValueError("Source timestamp must be an ISO 8601 string with timezone")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Source timestamp must include a timezone; receipt time is not a substitute")
    return value


def validate_event(event):
    if not isinstance(event, dict):
        raise ValueError("An event must be a JSON object")
    if not isinstance(event.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", event["id"]):
        raise ValueError("id must contain 1–128 letters, digits, dots, hyphens or underscores")
    for key, options in ENUMS.items():
        if not isinstance(event.get(key), str) or event[key] not in options:
            raise ValueError(f"{key} must be one of {', '.join(sorted(options))}")
    for key in ("title", "summary"):
        if not isinstance(event.get(key), str) or not event[key].strip():
            raise ValueError(f"{key} is required")
    if event.get("occurred_at") is not None:
        timestamp(event["occurred_at"])
    elif not (event.get("timestamp_note") or event.get("timestamp_basis")):
        raise ValueError("Unknown occurred_at requires timestamp_note explaining missing source time")
    for key in ("hypothesis", "action", "expected", "observed", "correction"):
        if key in event and not isinstance(event[key], str):
            raise ValueError(f"{key} must be a concise public summary string")
    for key in ("media", "evidence", "tags"):
        if key in event and not isinstance(event[key], list):
            raise ValueError(f"{key} must be a list")
    for media in event.get("media", []):
        if not isinstance(media, dict):
            raise ValueError("Each media item must be an object")
        for key in ("url", "frames_url", "telemetry_url"):
            if media.get(key) and (not isinstance(media[key], str) or not media[key].startswith("/assets/")):
                raise ValueError(f"media.{key} must refer to a journal /assets/ path")
    if any(not isinstance(item, dict) for item in event.get("evidence", [])):
        raise ValueError("Each evidence item must be an object")
    if any(not isinstance(item, str) for item in event.get("tags", [])):
        raise ValueError("Each tag must be a string")
    if len(json.dumps(event, allow_nan=False).encode()) > MAX_EVENT_BYTES:
        raise ValueError("Event exceeds 256 KiB; store large evidence as an asset")
    return event


def read_events(path):
    events, warnings, seen = [], [], set()
    if not path.exists():
        return events, warnings
    with path.open() as stream:
        for number, line in enumerate(stream, 1):
            if not line.endswith("\n"):
                warnings.append(f"Event line {number} is incomplete; awaiting newline")
                continue
            try:
                event = validate_event(json.loads(line))
                if event["id"] in seen:
                    warnings.append(f"Duplicate event ID at line {number}; first entry retained")
                    continue
                seen.add(event["id"])
                events.append(event)
            except (ValueError, TypeError, KeyError) as exc:
                warnings.append(f"Event line {number}: {exc}")
    return events, warnings


def append_event(path, event):
    validate_event(event)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        if path.stat().st_size + len(json.dumps(event).encode()) > MAX_STREAM_BYTES:
            raise ValueError("Event history reached its 64MiB limit; preserve this archive and select a new journal data directory")
        events, warnings = read_events(path)
        if warnings:
            raise ValueError("Repair invalid/incomplete event lines before appending: " + warnings[-1])
        previous = next((item for item in events if item["id"] == event["id"]), None)
        if previous:
            if previous == event:
                return False
            raise ValueError("Event ID already exists with different content; append a correction with a new ID")
        stream.write(json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n")
        stream.flush()
        import os
        os.fsync(stream.fileno())
    return True


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, allow_nan=False))
    temp.replace(path)


def safe_asset(data_dir, url):
    relative = url.removeprefix("/assets/")
    base = (data_dir / "assets").resolve()
    candidate = (base / relative).resolve()
    if not candidate.is_relative_to(base) or not candidate.is_file():
        raise FileNotFoundError("Asset unavailable")
    return candidate


def manifest(data_dir):
    return {
        "schema_version": 1,
        "events_file": str(data_dir / "events.jsonl"),
        "telemetry_file": str(data_dir / "telemetry.jsonl"),
        "stream_limit_bytes": MAX_STREAM_BYTES,
        "event_endpoint": "/api/events", "telemetry_endpoint": "/api/telemetry",
        "authentication": "Local POST requires Bearer token from ingest-token (0600); direct append uses flock + one JSON object and newline. Cloud replica is read-only.",
        "semantics": "Append only. IDs are idempotent; corrections use a new ID and supersedes. Public decision summaries only. Never include hidden reasoning. Source time is mandatory, or null with timestamp_note; never substitute receipt time.",
        "example": {"id": "trial-unique-id", "occurred_at": "2026-12-16T20:00:00-08:00", "title": "Bounded walking trial", "kind": "experiment", "environment": "hardware", "status": "incomplete", "summary": "Trial started; outcome pending.", "hypothesis": "State the testable expectation.", "action": "State the chosen bounded intervention.", "expected": "State the observable success criterion.", "observed": "Only evidence-backed results.", "correction": "Next correction, or none yet.", "tags": ["walking"], "evidence": [], "media": [], "notable": True},
        "telemetry_example": {"source_at": "2026-12-16T20:00:00.100-08:00", "current_ma": 240, "voltage": 12.1, "max_temp_c": 31, "pitch_deg": 0.4, "roll_deg": 0.2},
        "event_clip": {"lead_in_seconds": 5, "aftermath_seconds": 10, "quality": "1280px preview source; routine video is 640px; neither is native 4K", "trigger": "New event with notable:true or kind intervention/correction, while its source time is in the ring"},
    }
