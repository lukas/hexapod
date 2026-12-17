"""Local experiment bookkeeping. No robot, camera, or network ownership.

Checkpoints are historical evidence, never authority to resume physical motion.
The optional outbox contains one shared-schema Labbook event per JSON file;
an independent ingester owns delivery and receipts after durable publication.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Any


DEFAULT_BUDGETS = {"decision_calls": 6, "summary_calls": 8,
                   "response_bytes": 65536, "context_tokens": 48000}


def utc_stamp(unix_s: float) -> str:
    return datetime.fromtimestamp(unix_s, timezone.utc).isoformat().replace("+00:00", "Z")


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w") as stream:
        json.dump(value, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def actual_policies(results: list[dict], output_dir: Path | None = None,
                    *, issues: list[str] | None = None) -> list[dict]:
    """Only controller result provenance, never a configured generic role slot."""
    identities = []
    for item in results:
        result = item.get("result") or {}
        if not isinstance(result, dict):
            continue
        provenance = "controller_result"
        bound_log = result.get("debug_log")
        if (output_dir is not None and isinstance(bound_log, str)
                and Path(bound_log).name == bound_log
                and f"robot_{bound_log}" in item.get("robot_logs", [])):
            path = output_dir / f"robot_{bound_log}"
            try:
                with path.open() as stream:
                    first = stream.readline(65537)
                if len(first) > 65536:
                    raise ValueError("debug header exceeds 64 KiB")
                header = json.loads(first)
                if not isinstance(header, dict):
                    raise ValueError("bound debug header is not an object")
                if header.get("event") == "debug_start":
                    context = header.get("context")
                    if not isinstance(context, dict):
                        raise ValueError("bound debug context is not an object")
                    result = {**context, **result}
                    provenance = path.name + ":debug_start"
                else:
                    raise ValueError("bound debug header lacks debug_start")
            except (OSError, ValueError, TypeError) as error:
                if issues is not None:
                    issues.append(f"{path.name}: {error}"[:300])
        policy = result.get("policy")
        name = (policy.get("name") if isinstance(policy, dict)
                else policy if isinstance(policy, str) else None)
        name = result.get("policy_name") or result.get("walk_policy_name") or name
        file = result.get("policy_file") or result.get("policy_path") or result.get("walk_policy_path")
        if not isinstance(name, str) or not name.strip():
            name = None
        if not isinstance(file, str) or not file.strip():
            file = None
        if name in ("stand", "lower", "walk", "hold", "policy"):
            name = None
        if not name and file and Path(str(file)).name in (
                "rl_walk_weights.json", "rl_policy_weights.json", "walk", "stand", "hold", "lower"):
            file = None
        if name or file:
            identity = {"phase": item.get("phase"), "name": name, "file": file,
                        "source": provenance}
            if identity not in identities:
                identities.append(identity)
    return identities


class RunJournal:
    """Bounded state and source-timed lifecycle events; failure never controls torque."""

    def __init__(self, output: Path, *, run_id: str, campaign_id: str | None = None,
                 robot_id: str | None = None, code_commit: str | None = None,
                 outbox: Path | None = None, budgets: dict | None = None):
        self.path = output / "checkpoint.json"
        self.outbox = outbox
        self.identity = dict(run_id=run_id, campaign_id=campaign_id,
                             robot_id=robot_id, code_commit=code_commit)
        self.budgets = DEFAULT_BUDGETS | (budgets or {})
        self.usage: Counter = Counter({key: 0 for key in self.budgets})
        self.errors: list[str] = []
        self.audit: list[dict] = []
        self.audit_dropped = 0
        self.sequence = 0
        self.started = time.monotonic()
        self.last_checkpoint = -float("inf")
        self.state: dict[str, Any] = {"schema_version": 1, **self.identity,
            "historical_only": True, "motion_authority": False,
            "phase": "created", "status": "created", "policy_id": None,
            "last_source_at": None}

    def error(self, error: Exception) -> None:
        self.usage["logging_errors"] += 1
        message = f"{type(error).__name__}: {error}"[:300]
        if message not in self.errors and len(self.errors) < 8:
            self.errors.append(message)
            try:
                print(f"BOOKKEEPING_ERROR: {message}", flush=True)
            except OSError:
                pass  # a closed output pipe is not permission to remove support

    def snapshot(self) -> dict:
        return {**self.state, "elapsed_s": max(0., time.monotonic() - self.started),
                "sequence": self.sequence, "usage": dict(self.usage),
                "audit_events": len(self.audit), "audit_dropped": self.audit_dropped,
                "budgets": self.budgets, "logging_errors": self.errors,
                "budget_exceeded": [key for key, cap in self.budgets.items()
                                    if self.usage[key] > cap]}

    def checkpoint(self, *, force: bool = False, **state) -> None:
        self.state.update(state)
        now = time.monotonic()
        if not force and now - self.last_checkpoint < 1.0:
            return
        self.last_checkpoint = now
        try:
            atomic_json(self.path, self.snapshot())
        except Exception as error:
            self.error(error)

    def observation(self, feedback: Any, observation: dict | None) -> None:
        self.usage["safety_samples"] += 1
        if observation is not None:
            self.usage["fresh_safety_samples"] += 1
            self.state["last_source_at"] = utc_stamp(observation["t_unix"])
            self.state["last_health"] = observation
        self.checkpoint()

    def audit_event(self, kind: str, operation: str, *, payload: Any = None,
                    safety_sample: bool = False, **usage) -> None:
        # Bounded metadata only; response bodies are hashed and never retained.
        if len(self.audit) >= 2000:
            self.audit_dropped += 1
            return
        stamp = utc_stamp(time.time())
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
        identity = f"{self.identity['run_id']}:{len(self.audit)}:{operation}:{stamp}"
        self.audit.append({"id": "runner-" + hashlib.sha256(identity.encode()).hexdigest()[:24],
                           "run_id": self.identity["run_id"], "occurred_at": stamp,
                           "kind": kind, "operation": operation[:160], "fingerprint": digest,
                           "safety_sample": safety_sample, **usage})

    def response(self, path: str, body: Any, result: Any) -> None:
        self.usage["http_response_bytes"] += len(json.dumps(result, default=str).encode())
        self.audit_event("read" if body is None else "checkpoint", path, payload=result,
                         safety_sample=path in ("/api/feedback", "/api/robot", "/api/rl/state"))

    def review(self, external_audit: Path | None = None) -> None:
        """One post-run deterministic pass. Never starts an agent or touches control."""
        try:
            from rl_move.scripts.review_experiment_efficiency import MAX_EVENTS, load_events, review
            external = []
            if external_audit:
                try:
                    external = load_events(external_audit)
                    if len(external) + len(self.audit) > MAX_EVENTS:
                        raise ValueError("combined runner/external audit exceeds 2,000 events; use a smaller explicit external window")
                except Exception as error:
                    self.error(error)
                    self.state["external_audit_error"] = str(error)[:300]
                    external = []
            events = self.audit + external
            report = review(events)
            report["audit_dropped"] = self.audit_dropped
            report["coverage"] = "bounded_prefix" if self.audit_dropped else "complete_recorded_metadata"
            report["external_audit_error"] = self.state.get("external_audit_error")
            audit_path = self.path.parent / "efficiency_audit.jsonl"
            with audit_path.open("w") as stream:
                for event in events:
                    stream.write(json.dumps(event, sort_keys=True) + "\n")
            atomic_json(self.path.parent / "efficiency_review.json", report)
            self.state["efficiency_review"] = "efficiency_review.json"
            self.state["efficiency_backlog_items"] = len(report["backlog"])
        except Exception as error:
            self.error(error)
            self.state["efficiency_review_error"] = str(error)[:300]
        self.checkpoint(force=True)

    def lifecycle(self, title: str, *, occurred_unix_s: float, phase: str,
                  status: str, summary: str, policy_id: str | None = None) -> None:
        self.sequence += 1
        self.state.update(phase=phase, status=status)
        if policy_id:
            self.state["policy_id"] = policy_id
        self.usage["lifecycle_events"] += 1
        self.checkpoint(force=True)
        event_id = "runner-" + hashlib.sha256(
            f"{self.identity['run_id']}:{self.sequence}:{title}:{occurred_unix_s}".encode()).hexdigest()[:24]
        event = {"id": event_id, "occurred_at": utc_stamp(occurred_unix_s),
                 "title": title, "kind": "experiment", "environment": "hardware",
                 "status": status, "summary": (summary.strip() or f"{title}: {phase}")[:1000], **self.identity,
                 "policy_id": self.state["policy_id"],
                 "evidence": [{"path": str(path.resolve()), "label": label}
                              for path, label in (
                                  (self.path, "Local historical run checkpoint"),
                                  (self.path.parent / "efficiency_review.json", "Local offline efficiency review"),
                                  (self.path.parent / "efficiency_audit.jsonl", "Local public execution metadata"),
                              ) if path.is_file()],
                 "metrics": [{"name": key, "value": value,
                              "unit": "bytes" if key.endswith("bytes") else
                                      "tokens" if key.endswith("tokens") else "count"}
                             for key, value in sorted(self.usage.items())]
                            + [{"name": "elapsed_s", "value": self.snapshot()["elapsed_s"], "unit": "s"}]}
        if self.outbox is not None:
            try:
                atomic_json(self.outbox / f"{event_id}.json", event)
            except Exception as error:
                self.error(error)
