"""Deterministic bounded review of public execution metadata, entirely offline.

Input is JSONL with the allowlisted fields below. Content is represented only by
SHA-256 fingerprints computed by the producer: never feed chats, prompts,
private reasoning, tool results, documents, or credentials to this reviewer.
It proposes a deduplicated backlog; it cannot edit code or invoke a model.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re

from rl_move.scripts.experiment_run import DEFAULT_BUDGETS


MAX_BYTES = 2 * 1024 * 1024
MAX_EVENTS = 2000
MAX_LINE_BYTES = 16384
FIELDS = {"id", "run_id", "occurred_at", "kind", "operation", "fingerprint",
          "state_hash", "response_bytes", "context_tokens", "decision_calls",
          "summary_calls", "safety_sample"}
KINDS = {"read", "plan", "poll", "document", "usage", "checkpoint"}
COUNTERS = {"response_bytes", "context_tokens", "decision_calls", "summary_calls"}


def load_events(path: Path, *, max_events=MAX_EVENTS) -> list[dict]:
    if not 1 <= max_events <= MAX_EVENTS:
        raise ValueError(f"event bound must be in [1, {MAX_EVENTS}]")
    result, total = [], 0
    with path.open("rb") as stream:
        while raw := stream.readline(MAX_LINE_BYTES + 1):
            total += len(raw)
            if total > MAX_BYTES or len(raw) > MAX_LINE_BYTES or len(result) >= max_events:
                raise ValueError("audit exceeds bounded review input; split into explicit windows")
            event = json.loads(raw)
            validate_event(event)
            result.append(event)
    return result


def validate_event(event: dict) -> None:
    if not isinstance(event, dict) or set(event) - FIELDS:
        raise ValueError("audit accepts public execution metadata only; unknown/private payload fields refused")
    if event.get("kind") not in KINDS:
        raise ValueError("invalid audit kind")
    for key in ("id", "run_id", "occurred_at", "operation"):
        value = event.get(key)
        if not isinstance(value, str) or not 1 <= len(value) <= 160:
            raise ValueError(f"audit requires a bounded {key} label")
    for key in ("fingerprint", "state_hash"):
        if key in event and not re.fullmatch("[a-f0-9]{64}", str(event[key])):
            raise ValueError(f"{key} must be a SHA-256 digest, never raw content")
    for key in COUNTERS:
        value = event.get(key, 0)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 10**9:
            raise ValueError(f"{key} must be a nonnegative bounded integer")
    if not isinstance(event.get("safety_sample", False), bool):
        raise ValueError("safety_sample must be boolean")


def review(events: list[dict], *, budgets: dict | None = None) -> dict:
    if len(events) > MAX_EVENTS:
        raise ValueError("too many audit events")
    budgets = DEFAULT_BUDGETS | (budgets or {})
    for event in events:
        validate_event(event)
    if len({event["id"] for event in events}) != len(events):
        raise ValueError("duplicate audit event IDs; deduplicate ingestion before review")
    groups: dict[tuple, list] = defaultdict(list)
    poll_streaks: dict[tuple, list] = {}
    usage: dict[str, dict] = {}
    backlog = []

    def add(rule, key, matched, recommendation, target):
        backlog.append({
            "id": hashlib.sha256(f"{rule}:{key}".encode()).hexdigest()[:16],
            "rule": rule, "count": len(matched),
            "evidence_event_ids": [event["id"] for event in matched[:20]],
            "evidence_ids_truncated": len(matched) > 20,
            "run_ids": sorted({event["run_id"] for event in matched}),
            "target": target, "recommendation": recommendation})

    for event in events:
        run = usage.setdefault(event["run_id"], {key: 0 for key in COUNTERS})
        for key in COUNTERS:
            run[key] += event.get(key, 0)
        if event.get("safety_sample"):
            continue  # safety acquisition is necessary even when values are unchanged
        kind = event["kind"]
        digest = event.get("state_hash" if kind == "poll" else "fingerprint")
        if kind == "poll" and digest:
            poll_key = (event["run_id"], event["operation"])
            streak = poll_streaks.setdefault(poll_key, [])
            if streak and streak[-1]["state_hash"] != digest:
                if len(streak) >= 4:
                    groups[(kind, event["operation"], streak[-1]["state_hash"])].extend(streak)
                streak.clear()
            streak.append(event)
            continue
        if digest and kind in ("read", "plan", "poll", "document"):
            # Duplicate docs across destinations collapse into one actionable item.
            key = (kind, "" if kind == "document" else event["operation"], digest)
            groups[key].append(event)
    for (_, operation), streak in poll_streaks.items():
        if len(streak) >= 4:
            groups[("poll", operation, streak[-1]["state_hash"])].extend(streak)
    rules = {
        "read": (3, "repeated_identical_read", "Cache this read with explicit invalidation on source change.", "reusable_code"),
        "plan": (3, "repeated_identical_plan", "Persist the accepted plan and resume from its checkpoint until evidence changes.", "best_practice"),
        "poll": (4, "polling_without_state_change", "Use bounded state-change notifications; keep safety sampling at its required cadence.", "reusable_code"),
        "document": (2, "duplicate_documentation", "Keep one canonical entry and link to it from other destinations.", "best_practice"),
    }
    for key, matched in sorted(groups.items()):
        threshold, rule, recommendation, target = rules[key[0]]
        if len(matched) >= threshold:
            add(rule, key, matched, recommendation, target)
    for run_id, counts in sorted(usage.items()):
        for counter, cap in sorted(budgets.items()):
            if counts.get(counter, 0) > cap:
                matched = [e for e in events if e["run_id"] == run_id and e.get(counter, 0)]
                add("excess_" + counter, run_id, matched,
                    "Emit compact checkpoint deltas; reuse structured evidence and request one bounded review at the decision boundary.",
                    "reusable_code")
                backlog[-1].update(observed=counts[counter], budget=cap)
    return {"mode": "offline_deterministic", "event_count": len(events),
            "bounds": {"max_events": MAX_EVENTS, "max_input_bytes": MAX_BYTES},
            "budgets_per_run": budgets, "usage_per_run": usage,
            "backlog": sorted(backlog, key=lambda item: (item["rule"], item["id"])),
            "next_action": "Review one deduplicated item, then implement one isolated offline code or documentation change and replay its fixture.",
            "auto_edits": False, "model_calls": 0,
            "model_calls_scope": "offline_reviewer_only",
            "usage_scope": "recorded_public_metadata_only; missing external campaign usage is unknown",
            "campaign_model_calls": None, "motion_authority": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-events", type=int, default=MAX_EVENTS)
    args = parser.parse_args()
    result = review(load_events(args.audit, max_events=args.max_events))
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(f"Reviewed {result['event_count']} events; {len(result['backlog'])} deduplicated improvements")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
