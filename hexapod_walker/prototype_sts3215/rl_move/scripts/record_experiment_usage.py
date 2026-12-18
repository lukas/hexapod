"""Offline incremental usage receipts; exports counters, never chat content.

Mark a Codex rollout before a bounded experiment; collect only appended usage
records afterward. A time window is not causal attribution or a dollar invoice.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import time

from rl_move.scripts.experiment_run import atomic_json, utc_stamp

MAX_WINDOW_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 4 * 1024 * 1024
TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens")


def _anchor(stream, offset):
    stream.seek(max(0, offset - 512))
    return hashlib.sha256(stream.read(min(offset, 512))).hexdigest()


def mark(source: Path, run_id: str) -> dict:
    if not run_id or len(run_id) > 160:
        raise ValueError("run_id must be a nonempty label of at most 160 characters")
    source = source.resolve(strict=True)
    with source.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        offset = stat.st_size
        anchor = _anchor(stream, offset)
        stream.seek(max(0, offset - 1))
        partial = bool(offset and stream.read(1) != b"\n")
    return dict(schema_version=1, run_id=run_id, source=str(source),
                device=stat.st_dev, inode=stat.st_ino, offset=offset,
                anchor_sha256=anchor, skip_initial_partial_line=partial,
                marked_at=utc_stamp(time.time()))


def collect(cursor: dict) -> dict:
    if cursor.get("schema_version") != 1:
        raise ValueError("unsupported cursor; create a new mark")
    source, offset = Path(cursor["source"]), cursor["offset"]
    if type(offset) is not int or offset < 0:
        raise ValueError("invalid cursor offset")
    counts = dict.fromkeys(TOKEN_FIELDS, 0)
    seen, threads = {}, set()
    duplicates = ignored = 0
    first_at = last_at = None
    with source.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        end = stat.st_size
        if (stat.st_dev != cursor["device"] or stat.st_ino != cursor["inode"]
                or end < offset or _anchor(stream, offset) != cursor["anchor_sha256"]):
            raise ValueError("source changed or was truncated; create a new mark")
        if end - offset > MAX_WINDOW_BYTES:
            raise ValueError("window exceeds 64 MiB; use smaller explicit experiment windows")
        stream.seek(offset)
        skip, trailing = cursor["skip_initial_partial_line"], False
        while stream.tell() < end:
            raw = stream.readline(min(MAX_LINE_BYTES + 1, end - stream.tell()))
            if len(raw) > MAX_LINE_BYTES:
                raise ValueError("rollout record exceeds 4 MiB; receipt incomplete")
            if not raw.endswith(b"\n"):
                trailing = True
                break
            if skip:
                skip = False
                continue
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeError):
                raise ValueError("malformed complete rollout record; inspect source locally") from None
            if not isinstance(record, dict) or record.get("type") != "token_usage_record":
                ignored += 1
                continue
            payload = record.get("payload") or {}
            if not isinstance(payload, dict):
                raise ValueError("usage payload must be an object")
            response, thread, usage = (payload.get("response_id"), payload.get("thread_id"),
                                       payload.get("usage"))
            if (not isinstance(response, str) or not response
                    or not isinstance(thread, str) or not isinstance(usage, dict)):
                raise ValueError("usage record lacks response, thread, or counters")
            values = {key: usage.get(key) for key in TOKEN_FIELDS}
            if any(type(value) is not int or value < 0 for value in values.values()):
                raise ValueError("usage counters must be nonnegative integers")
            if values["cached_input_tokens"] > values["input_tokens"]:
                raise ValueError("cached input exceeds input tokens")
            identity = (thread, response)
            if identity in seen:
                if seen[identity] != values:
                    raise ValueError("conflicting duplicate usage; reconcile source before reporting")
                duplicates += 1
                continue
            seen[identity] = values
            threads.add(thread)
            for key, value in values.items():
                counts[key] += value
            stamp = record.get("timestamp")
            if isinstance(stamp, str):
                first_at = stamp if first_at is None else min(first_at, stamp)
                last_at = stamp if last_at is None else max(last_at, stamp)
    return dict(schema_version=1, run_id=cursor["run_id"],
                scope="One rollout's appended completed usage records only; separate child logs "
                      "and unlogged/in-flight work excluded. A time window is not causal attribution.",
                source=str(source), start_offset=offset, snapshot_end_offset=end,
                bytes_read=end-offset, marked_at=cursor["marked_at"], collected_at=utc_stamp(time.time()),
                first_usage_at=first_at, last_usage_at=last_at,
                observed_model_responses=len(seen), thread_count=len(threads),
                duplicate_usage_records=duplicates, ignored_records=ignored,
                trailing_incomplete_record=trailing, coverage="complete_records_in_window",
                tokens=counts, uncached_input_tokens=counts["input_tokens"]-counts["cached_input_tokens"],
                total_tokens=counts["input_tokens"]+counts["output_tokens"], actual_cost_usd=None,
                cost_status="unknown_no_provider_receipt",
                output_accounting="Output includes reasoning; do not add reasoning separately.",
                motion_authority=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    begin = sub.add_parser("mark")
    begin.add_argument("source", type=Path)
    begin.add_argument("--run-id", required=True)
    begin.add_argument("--output", type=Path, required=True)
    finish = sub.add_parser("collect")
    finish.add_argument("cursor", type=Path)
    finish.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "mark":
            if args.output.exists():
                raise ValueError("cursor exists; use a new experiment window")
            result = mark(args.source, args.run_id)
        else:
            cursor = json.loads(args.cursor.read_text())
            for protected in (args.cursor, Path(cursor["source"])):
                if (args.output.resolve() == protected.resolve()
                        or args.output.exists() and args.output.samefile(protected)):
                    raise ValueError("receipt output must not alias the cursor or source rollout")
            result = collect(cursor)
        atomic_json(args.output, result)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Usage receipt failed: {error}\n")
    print(json.dumps({"artifact": str(args.output), "run_id": result["run_id"],
                      "observed_model_responses": result.get("observed_model_responses"),
                      "tokens": result.get("tokens"), "actual_cost_usd": None}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
