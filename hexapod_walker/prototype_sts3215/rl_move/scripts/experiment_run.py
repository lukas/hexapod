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
import math
import os
from pathlib import Path
import time
from typing import Any


TIMING_REASONS = {"unknown", "controller_active", "planned_dwell", "simulation",
                  "telemetry", "camera_evidence", "recovery", "code_repair", "agent_tool_wait"}
PAUSE_DIAGNOSTIC_S = 30.0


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
        self.timing_intervals: list[dict] = []
        self.timing_dropped = 0
        self.timing_current = {"reason": "unknown", "start_elapsed_s": 0., "expected_s": None}
        self.last_controller_progress: dict | None = None
        self.controller_progress_gaps: list[dict] = []
        self.last_checkpoint = -float("inf")
        self.final_result: dict | None = None
        self.review_report: dict | None = None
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

    def timing_phase(self, reason: str, *, expected_s: float | None = None) -> None:
        """Annotate work at its boundary; diagnostics never authorize or stop motion.

        Offline callers use the same reasons for simulation, repair and tool waits.
        Unobserved external time remains unknown; do not infer it from HTTP silence.
        """
        try:
            if reason not in TIMING_REASONS or (expected_s is not None and
                    (not math.isfinite(expected_s) or expected_s < 0)):
                raise ValueError("invalid timing reason or expected duration")
            now = max(0., time.monotonic() - self.started)
            previous = {**self.timing_current, "end_elapsed_s": now}
            previous["actual_s"] = max(0., now - previous["start_elapsed_s"])
            if len(self.timing_intervals) < 200:
                self.timing_intervals.append(previous)
            else:
                self.timing_dropped += 1
            self.timing_current = {"reason": reason, "start_elapsed_s": now,
                                   "expected_s": expected_s}
            self.checkpoint(force=True)
        except Exception as error:
            self.error(error)

    def controller_progress(self, state: dict) -> None:
        """Keep last changed controller progress, not repeated successful reads."""
        try:
            progress = {key: state[key] for key in
                        ("name", "running", "status", "progress", "step", "elapsed_s") if key in state}
            if not self.last_controller_progress or progress != self.last_controller_progress["state"]:
                now = max(0., time.monotonic() - self.started)
                last = self.last_controller_progress
                if (last and last["state"].get("running") and now - last["elapsed_s"] > PAUSE_DIAGNOSTIC_S
                        and len(self.controller_progress_gaps) < 50):
                    self.controller_progress_gaps.append({"start_elapsed_s": last["elapsed_s"],
                        "end_elapsed_s": now, "actual_s": now - last["elapsed_s"],
                        "severity": "diagnostic", "cause": "controller_progress_unobserved",
                        "fix": "Inspect controller progress evidence; a reporting gap is not proof of stopped motion."})
                self.last_controller_progress = {"elapsed_s": now, "state": progress}
        except Exception as error:
            self.error(error)

    def request_timing(self, path: str, started: float, *, write: bool, succeeded: bool) -> None:
        try:
            self.state["last_http_request"] = {"path": path[:160],
                "actual_s": max(0., time.monotonic() - started),
                "timeout_s": 8. if write else 5.,
                "response_received": succeeded,
                "command_outcome_unknown": bool(write and not succeeded)}
        except Exception as error:
            self.error(error)

    def timing_scorecard(self) -> dict:
        now = max(0., time.monotonic() - self.started)
        current = {**self.timing_current, "end_elapsed_s": now,
                   "actual_s": max(0., now - self.timing_current["start_elapsed_s"]), "open": True}
        intervals = [*self.timing_intervals, current]
        totals = Counter()
        pauses = []
        fixes = {"camera_evidence": "Collect exact trial marker ranges; retain source log references.",
                 "unknown": "Annotate the next boundary; do not invent an external pause cause.",
                 "telemetry": "Inspect request duration and source freshness without changing safety sampling.",
                 "simulation": "Reuse an evaluated candidate until evidence requires another simulation.",
                 "code_repair": "Complete and verify the bounded repair before the next trial.",
                 "agent_tool_wait": "Batch independent work and keep controller execution continuous.",
                 "recovery": "Report recovery separately from successful physical trials."}
        for item in intervals:
            reason, actual = item["reason"], item["actual_s"]
            totals[reason] += actual
            if reason not in ("planned_dwell", "controller_active") and actual > PAUSE_DIAGNOSTIC_S:
                pauses.append({**item, "severity": "diagnostic", "fix": fixes.get(reason)})
        last = self.last_controller_progress
        stale = (now - last["elapsed_s"] if last else None)
        return {"diagnostic_only": True, "threshold_s": PAUSE_DIAGNOSTIC_S,
                "elapsed_s": now, "seconds_by_reason": dict(totals),
                "intervals": intervals, "intervals_dropped": self.timing_dropped,
                "unexpected_gaps": pauses, "last_controller_progress": last,
                "controller_progress_age_s": stale,
                "controller_progress_gaps": self.controller_progress_gaps,
                "controller_progress_stale": bool(current["reason"] == "controller_active"
                                                     and stale is not None and stale > PAUSE_DIAGNOSTIC_S),
                "physical_motion_verified": False,
                "coverage": "recorded_runner_intervals_only; controller_active is not verified physical motion"}

    def snapshot(self) -> dict:
        return {**self.state, "elapsed_s": max(0., time.monotonic() - self.started),
                "sequence": self.sequence, "usage": dict(self.usage),
                "audit_events": len(self.audit), "audit_dropped": self.audit_dropped,
                "budgets": self.budgets, "logging_errors": self.errors,
                "timing": self.timing_scorecard(),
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
            report["timing"] = self.timing_scorecard()
            report["audit_dropped"] = self.audit_dropped
            report["coverage"] = "bounded_prefix" if self.audit_dropped else "complete_recorded_metadata"
            report["external_audit_error"] = self.state.get("external_audit_error")
            self.review_report = report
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

    def walking_metrics(self, summary: dict) -> dict:
        """Reuse the bound-trace analyzer after motion and recording end."""
        from rl_move.scripts.hardware_walk_benchmark import analyze_trial, is_walk_entry
        if not any(is_walk_entry(item) for item in summary.get("results", [])):
            return {"status": "not_requested", "episodes": []}
        try:
            report = analyze_trial(self.path.parent)
            atomic_json(self.path.parent / "walk_metrics.json", report)
            episodes = []
            for item in report["episodes"][:8]:
                attitude = item["attitude"]
                episodes.append({"phase": item["phase"], "request": item["request"],
                    "policy": item["policy"],
                    "continuous_sample_span_s": item["engaged_wall"]["seconds"],
                    "tick_p95_ms": item["wall_tick_interval_ms"]["p95"],
                    "peak_servo_current_a": item["recorded_peak_servo_current_a"],
                    "attitude_available": attitude["available"],
                    "gyro_vector_dps": attitude.get("gyro_vector_dps"),
                    "body_tilt": attitude.get("body_tilt")})
            return {"status": "analyzed" if episodes else "missing_bound_evidence",
                    "episodes": episodes, "omitted_episodes": max(0, len(report["episodes"]) - 8),
                    "report": "walk_metrics.json", "hardware_qualification": False,
                    "limits": "Descriptive trace metrics only; no calibrated slip, impact, displacement or smoothness qualification."}
        except Exception as error:
            self.error(error)
            return {"status": "analysis_error", "error": str(error)[:300], "episodes": []}

    def finalize(self, summary: dict, *, phase: str,
                 external_audit: Path | None = None, usage_receipt: Path | None = None) -> dict:
        """Publish one local outcome and one final lifecycle event, without hardware I/O.

        The full summary remains the importer contract. This projection replaces
        manually rebuilt end-of-run summaries; absent measurements remain unknown.
        Calling twice cannot repeat the review, counters or Labbook publication.
        """
        if self.final_result is not None:
            return self.final_result
        execution = summary["execution"]
        status = "completed" if execution["ok"] else "failed" if summary.get("error") is not None else "incomplete"
        self.state.update(phase=phase, status=status)
        self.usage["summary_calls"] += 1
        self.audit_event("usage", "final_summary", summary_calls=1)
        self.review(external_audit)
        snapshot = self.snapshot()
        summary["run_checkpoint"] = snapshot
        output = self.path.parent
        evidence_names = ("summary.json", "checkpoint.json", "efficiency_review.json",
                          "efficiency_audit.jsonl", "camera_raw.mp4", "camera_timestamps.csv",
                          "telemetry.csv", "feedback.jsonl", "events.csv", "walk_metrics.json")
        receipt = str(usage_receipt.resolve()) if usage_receipt else None
        review = self.review_report or {}
        health = self.state.get("last_health")
        hardware = {
            "status": "requires_evidence_review" if execution["ok"] else "not_assessed_after_runner_error"
                      if summary.get("error") is not None else "evidence_incomplete",
            "success": None, "support_verified": None, "torque_release_authorized": False,
            "last_observation_at": self.state.get("last_source_at"),
            "last_observation_healthy": health.get("healthy") if health else None,
            "current_state": "unknown; saved observations are historical",
        }
        if not health:
            hardware["status"] = "evidence_incomplete"
        assessments = [item.get("assessment", {}) for item in summary.get("results", [])]
        if any(item.get("status") == "fault_observed" for item in assessments):
            hardware["status"] = "fault_observed"
        elif any(item.get("status") == "evidence_incomplete" for item in assessments):
            hardware["status"] = "evidence_incomplete"
        result = {
            "schema_version": 1, **self.identity,
            "execution": {"status": status, "ok": execution["ok"], "error": summary.get("error")},
            "hardware": hardware,
            "policy": summary.get("policy"),
            "metrics": {
                "elapsed_s": round(snapshot["elapsed_s"], 3),
                "actual_engaged_duration_s": summary.get("actual_engaged_duration_s"),
                **{key: self.usage.get(key) for key in ("safety_samples", "fresh_safety_samples")},
                "safety_sample_scope": "Instrumented host JobHealthGuard observations only; "
                    "onboard guards and legacy normal-cycle checks are not counted. Missing counters are unknown.",
                **{key: self.usage[key] for key in ("http_reads", "http_writes", "http_request_errors", "http_response_bytes",
                    "stdout_bytes", "summary_calls", "suppressed_live_summaries")},
            },
            "model_usage": {"runner_model_calls": 0, "campaign_model_calls": None,
                            "campaign_tokens": None, "campaign_cost": None,
                            "receipt": receipt,
                            "receipt_available_at_finalization": usage_receipt.is_file() if usage_receipt else None,
                            "scope": "runner only; external usage is unknown unless measured in linked receipt"},
            "efficiency": {"backlog_count": len(review.get("backlog", [])),
                           "recommendations": [{key: item[key] for key in ("id", "rule", "recommendation")}
                                               for item in review.get("backlog", [])[:3]],
                           "review": "efficiency_review.json" if self.review_report else None},
            "logging_errors": self.errors,
            "labbook": {"status": "publication_pending" if self.outbox else "not_configured",
                        "outbox": str(self.outbox.resolve()) if self.outbox else None,
                        "delivery": "independent ingester; delivery is not verified by the runner"},
            "evidence": [],
            "next_action": "Review synchronized camera evidence for foot contact, body support and task outcome; "
                           "runner completion alone does not authorize torque release or another motion.",
        }
        # Freeze before publication so even a failed write cannot duplicate finalization.
        self.final_result = result
        try:
            atomic_json(output / "summary.json", summary)
            result["walking"] = self.walking_metrics(summary)
            result["evidence"] = [str((output / name).resolve()) for name in evidence_names
                                  if (output / name).is_file()]
            atomic_json(output / "result.json", result)
            brief = (f"Run {self.identity['run_id']}: execution {status}.\n"
                     f"Hardware: {hardware['status']}; physical success and support remain unverified.\n"
                     f"Elapsed {result['metrics']['elapsed_s']} s; instrumented host health samples "
                     f"{self.usage.get('safety_samples', 'unknown')} (not total controller guard reads); "
                     f"offline runner model calls 0; external usage unknown.\n"
                     f"{result['next_action']}\n"
                     f"[Result](result.json) · [Full evidence](summary.json) · "
                     f"[Efficiency review](efficiency_review.json)\n")
            temporary = output / "brief.md.tmp"
            with temporary.open("w") as stream:
                stream.write(brief)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, output / "brief.md")
        except Exception as error:
            self.error(error)
        published = self.lifecycle("run_finished", occurred_unix_s=time.time(), phase=phase, status=status,
                       summary=f"Execution {status}; hardware {hardware['status']}. "
                               + (summary.get("error") or "Physical success requires evidence review."))
        if self.outbox:
            result["labbook"]["status"] = "queued_locally" if published else "publication_unverified"
        try:
            atomic_json(output / "result.json", result)
        except Exception as error:
            self.error(error)
        return result

    def lifecycle(self, title: str, *, occurred_unix_s: float, phase: str,
                  status: str, summary: str, policy_id: str | None = None) -> bool:
        self.sequence += 1
        self.state.update(phase=phase, status=status)
        if policy_id:
            self.state["policy_id"] = policy_id
        self.usage["lifecycle_events"] += 1
        self.checkpoint(force=True)
        if self.outbox is None:
            return False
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
                                  (self.path.parent / "result.json", "Local compact run result"),
                                  (self.path.parent / "brief.md", "Local human run brief"),
                                  (self.path.parent / "summary.json", "Local full experiment evidence"),
                              ) if path.is_file()],
                 "metrics": [{"name": key, "value": value,
                              "unit": "bytes" if key.endswith("bytes") else
                                      "tokens" if key.endswith("tokens") else "count"}
                             for key, value in sorted(self.usage.items())]
                            + [{"name": "elapsed_s", "value": self.snapshot()["elapsed_s"], "unit": "s"}]}
        try:
            atomic_json(self.outbox / f"{event_id}.json", event)
            return True
        except Exception as error:
            self.error(error)
            return False
