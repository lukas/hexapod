"""Offline mechanics: elapsed assessment, evidence identity, bounded bookkeeping."""
from __future__ import annotations

import hashlib
import csv
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from rl_move.scripts import experiment_run as journal_module
from rl_move.scripts import review_experiment_efficiency as review_module
from rl_move.scripts import run_rl_walk_trial as runner
from rl_move.scripts.benchmark_experiment_runner import FixtureClock, benchmark, healthy_feedback


def assess(read=None, *, guard=None, camera=lambda: None, robot=lambda: {"demo": {"running": False}}):
    clock = FixtureClock()
    return runner.read_only_assessment(
        lambda: read(clock) if read else healthy_feedback(clock.time()),
        robot, camera, guard or runner.JobHealthGuard(), clock=clock)


def test_assessment_uses_elapsed_time_and_all_fresh_guard_samples():
    result = assess()
    assert result["elapsed_s"] == 30
    assert result["source_span_s"] == 30
    assert result["safety_samples"] == result["fresh_safety_samples"] == 151
    assert result["status"] == "observed_healthy"
    assert result["motion_authority"] is False


def test_assessment_duplicate_and_retimestamped_cache_never_become_health_evidence():
    result = assess(lambda clock: healthy_feedback(1000.))
    assert result["fresh_safety_samples"] == 1
    assert result["source_span_s"] == 0
    assert result["elapsed_s"] == 30
    assert result["status"] == "evidence_incomplete"
    assert not result["confirmed_faults"]


def test_assessment_confirms_hard_fault_after_three_fresh_votes_but_remains_read_only():
    guard = runner.JobHealthGuard()
    trips = []
    def read(clock):
        if guard.counts.get("joint 0 hot", 0) == 3:
            trips.append(clock.now)
        sample = healthy_feedback(clock.time())
        sample["joints"][0]["temp_c"] = 60.
        return sample
    result = assess(read, guard=guard)
    assert result["confirmed_faults"] == ["joint 0 hot"]
    assert trips == [.6]  # third source acquired at .4, visible before fourth read
    assert result["elapsed_s"] == 30
    assert result["status"] == "fault_observed"


def test_assessment_rejects_active_worker_without_feedback_or_commands():
    with pytest.raises(RuntimeError, match="no command sent"):
        assess(lambda _: pytest.fail("active worker must be refused"),
               robot=lambda: {"demo": {"running": True}})


def test_assess_cli_failure_never_stops_worker_or_mutates_communication_recorder(tmp_path, monkeypatch):
    clock = FixtureClock()
    calls = []
    def request(base, path, **kwargs):
        assert kwargs.get("json_body") is None and kwargs.get("text_body") is None
        calls.append(path)
        assert path == "/api/robot"
        return {"demo": {"running": True}}
    monkeypatch.setattr(runner, "_request", request)
    monkeypatch.setattr(runner, "HttpFrameRecorder", lambda *_: SimpleNamespace(
        start=lambda: None, stop=lambda: None, assert_live=lambda: None, frames=0, error=None))
    monkeypatch.setattr(runner.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(runner.time, "time", clock.time)
    monkeypatch.setattr(sys, "argv", ["trial", "--output-dir", str(tmp_path), "--job", "assess",
                                      "--vision-frame-url", "http://example.invalid/frame",
                                      "--labbook-outbox", str(tmp_path / "outbox")])
    assert runner.main() == 1
    assert calls == ["/api/robot"]
    checkpoint = json.loads(next(tmp_path.rglob("checkpoint.json")).read_text())
    assert checkpoint["status"] == "failed" and checkpoint["motion_authority"] is False
    report = json.loads(next(tmp_path.rglob("efficiency_review.json")).read_text())
    assert report["event_count"] >= 3 and report["model_calls"] == 0
    assert checkpoint["efficiency_review"] == "efficiency_review.json"
    lifecycle = [json.loads(path.read_text()) for path in (tmp_path / "outbox").glob("*.json")]
    finished = next(event for event in lifecycle if event["title"] == "run_finished")
    assert len(finished["evidence"]) == 6  # final event includes compact/full artifacts
    result = json.loads(next(tmp_path.rglob("result.json")).read_text())
    assert result["execution"]["status"] == "failed"
    assert result["hardware"]["success"] is None
    assert result["labbook"]["status"] == "queued_locally"


def test_assessment_camera_failure_records_gap_without_stopping_support():
    def camera():
        raise RuntimeError("frame stale")
    result = assess(camera=camera)
    assert result["camera_errors"] == ["frame stale"]
    assert result["elapsed_s"] == 30
    assert result["fresh_safety_samples"] == 151
    assert result["status"] == "evidence_incomplete"


@pytest.mark.parametrize("duration", [29.9, 121., float("nan")])
def test_assessment_refuses_invalid_duration_before_reads(duration):
    with pytest.raises(ValueError):
        runner.read_only_assessment(lambda: pytest.fail("no read"),
            lambda: pytest.fail("no read"), lambda: None, runner.JobHealthGuard(), duration_s=duration)


def test_journal_durable_event_retains_source_time_and_checkpoint_is_not_motion_authority(tmp_path):
    journal = journal_module.RunJournal(tmp_path, run_id="run-a", campaign_id="campaign-a",
                                       outbox=tmp_path / "outbox")
    journal.lifecycle("job_terminal", occurred_unix_s=1000., phase="walk", status="completed",
                      summary="controller ended", policy_id="actual-policy")
    event = json.loads(next((tmp_path / "outbox").glob("*.json")).read_text())
    assert event["occurred_at"] == "1970-01-01T00:16:40Z"
    assert event["run_id"] == "run-a" and event["policy_id"] == "actual-policy"
    assert "capture_clip" not in event
    checkpoint = json.loads((tmp_path / "checkpoint.json").read_text())
    assert checkpoint["historical_only"] and not checkpoint["motion_authority"]
    assert checkpoint["budgets"]["decision_calls"] == 6
    assert not list(tmp_path.rglob("*.tmp"))


def test_empty_lifecycle_detail_still_has_valid_summary(tmp_path):
    journal = journal_module.RunJournal(tmp_path, run_id="run", outbox=tmp_path / "outbox")
    journal.lifecycle("trial_complete", occurred_unix_s=1000., phase="walk", status="completed", summary="")
    assert json.loads(next((tmp_path / "outbox").glob("*.json")).read_text())["summary"]


def test_local_lifecycle_checkpoints_without_preparing_an_outbox_event(tmp_path, monkeypatch):
    journal = journal_module.RunJournal(tmp_path, run_id="run")
    monkeypatch.setattr(journal_module, "utc_stamp",
                        lambda *_: pytest.fail("no event timestamp without an outbox"))
    journal.lifecycle("job_terminal", occurred_unix_s=1000., phase="walk",
                      status="completed", summary="ended", policy_id="actual-policy")
    checkpoint = json.loads((tmp_path / "checkpoint.json").read_text())
    assert checkpoint["sequence"] == checkpoint["usage"]["lifecycle_events"] == 1
    assert checkpoint["phase"] == "walk" and checkpoint["status"] == "completed"
    assert checkpoint["policy_id"] == "actual-policy"
    assert [path.name for path in tmp_path.iterdir()] == ["checkpoint.json"]


def test_lifecycle_links_only_existing_local_evidence_and_final_review_artifacts(tmp_path):
    journal = journal_module.RunJournal(tmp_path, run_id="run", outbox=tmp_path / "outbox")
    journal.lifecycle("run_started", occurred_unix_s=1000., phase="walk", status="incomplete", summary="started")
    started = json.loads(next((tmp_path / "outbox").glob("*.json")).read_text())
    assert started["evidence"] == [{"path": str((tmp_path / "checkpoint.json").resolve()),
                                    "label": "Local historical run checkpoint"}]
    journal.audit_event("usage", "final_summary", summary_calls=1)
    journal.review()
    journal.lifecycle("run_finished", occurred_unix_s=1030., phase="walk", status="completed", summary="finished")
    events = [json.loads(path.read_text()) for path in (tmp_path / "outbox").glob("*.json")]
    finished = next(event for event in events if event["title"] == "run_finished")
    assert {item["path"] for item in finished["evidence"]} == {
        str((tmp_path / name).resolve()) for name in
        ("checkpoint.json", "efficiency_review.json", "efficiency_audit.jsonl")}
    assert all(item["label"].startswith("Local ") for item in finished["evidence"])


def test_automatic_review_creates_backlog_from_public_metadata_without_retaining_bodies(tmp_path):
    journal = journal_module.RunJournal(tmp_path, run_id="run")
    for _ in range(3):
        journal.response("/api/rl/roles", None, {"policy_metadata": "public response"})
    journal.review()
    report = json.loads((tmp_path / "efficiency_review.json").read_text())
    assert report["backlog"][0]["rule"] == "repeated_identical_read"
    assert "public response" not in (tmp_path / "efficiency_audit.jsonl").read_text()
    assert journal.state["efficiency_backlog_items"] == 1


def test_live_stdout_dedup_keeps_full_recorded_evidence_and_bounded_transitions(tmp_path, capsys):
    trial = runner.Trial.__new__(runner.Trial)
    trial.started, trial.phase = runner.time.monotonic(), "walk"
    trial.output_dir, trial.results = tmp_path, []
    trial.events_file = io.StringIO()
    trial.events = csv.writer(trial.events_file)
    trial.journal = journal_module.RunJournal(tmp_path, run_id="run")
    detail = "recorded evidence " * 100
    trial.event("drive_live", detail)
    assert trial.journal.state["phase"] == "walk"
    assert capsys.readouterr().out == ""
    assert detail in trial.events_file.getvalue()
    trial.event("transition", detail)
    assert capsys.readouterr().out == ""
    assert trial.journal.usage["suppressed_event_summaries"] == 1
    trial.event("job_terminal", detail)
    output = capsys.readouterr().out
    assert len(output) < 300 and "full detail: events.csv" in output
    trial.args = SimpleNamespace(verbose=True)
    trial.event("transition", detail)
    assert "full detail: events.csv" in capsys.readouterr().out
    assert trial.journal.usage["suppressed_live_summaries"] == 1


def test_metadata_cap_preserves_counts_and_marks_review_coverage(tmp_path):
    journal = journal_module.RunJournal(tmp_path, run_id="run")
    for _ in range(2002):
        journal.audit_event("read", "/api/feedback", safety_sample=True)
    journal.review()
    report = json.loads((tmp_path / "efficiency_review.json").read_text())
    assert report["event_count"] == 2000 and report["audit_dropped"] == 2
    assert report["coverage"] == "bounded_prefix" and report["backlog"] == []


def test_automatic_review_preserves_own_report_when_external_audit_is_rejected(tmp_path):
    journal = journal_module.RunJournal(tmp_path, run_id="run")
    private = tmp_path / "invalid.jsonl"
    private.write_text(json.dumps({"private_reasoning": "must not be retained"}) + "\n")
    journal.review(private)
    report = json.loads((tmp_path / "efficiency_review.json").read_text())
    assert "public execution metadata" in report["external_audit_error"]
    assert "must not be retained" not in (tmp_path / "efficiency_audit.jsonl").read_text()


@pytest.mark.parametrize("header", [[], None, "not an object", {"event": "debug_start", "context": []}])
def test_malformed_bound_policy_header_stays_unknown_with_visible_issue(tmp_path, header):
    (tmp_path / "robot_bound.jsonl").write_text(json.dumps(header) + "\n")
    issues = []
    assert journal_module.actual_policies([{"result": {"debug_log": "bound.jsonl"},
        "robot_logs": ["robot_bound.jsonl"]}], tmp_path, issues=issues) == []
    assert len(issues) == 1 and "not an object" in issues[0]


def test_journal_disk_failure_is_visible_and_never_raises_into_control(tmp_path, monkeypatch):
    def fail(*_):
        raise OSError("disk full")
    monkeypatch.setattr(journal_module, "atomic_json", fail)
    journal = journal_module.RunJournal(tmp_path, run_id="run", outbox=tmp_path / "outbox")
    journal.lifecycle("job_start", occurred_unix_s=1000., phase="walk", status="incomplete", summary="started")
    assert journal.usage["logging_errors"] == 2
    assert journal.errors == ["OSError: disk full"]


def test_policy_identity_uses_only_bound_controller_result_or_local_debug_header(tmp_path):
    (tmp_path / "robot_bound.jsonl").write_text(json.dumps({"event": "debug_start", "context": {
        "policy_name": "half-slew-s5", "policy_path": "/policies/half-slew-s5.json"}}) + "\n")
    results = [{"phase": "stand", "result": {"debug_log": "bound.jsonl"},
                "robot_logs": ["robot_bound.jsonl"]}]
    assert journal_module.actual_policies(results, tmp_path) == [{
        "phase": "stand", "name": "half-slew-s5", "file": "/policies/half-slew-s5.json",
        "source": "robot_bound.jsonl:debug_start"}]
    results[0]["robot_logs"] = []
    assert journal_module.actual_policies(results, tmp_path) == []
    assert journal_module.actual_policies([{"result": {"policy": "stand"}}]) == []


def test_summary_never_rereads_generic_configured_policy(tmp_path):
    trial = runner.Trial.__new__(runner.Trial)
    trial.output_dir, trial.completed = tmp_path, True
    trial.results = [{"phase": "stand", "result": {"policy_name": "half-slew-s5"}}]
    trial.args = SimpleNamespace(phases=["forward"], speed_m_s=.08, duration_s=3.,
                                 course_segment_s=2., joystick_response=False)
    trial.request = lambda *_: pytest.fail("summaries are local evidence, not extra live reads")
    trial.write_summary()
    assert json.loads((tmp_path / "summary.json").read_text())["policy"][0]["name"] == "half-slew-s5"


def event(index, kind="read", operation="roles", **kwargs):
    return {"id": f"e{index}", "run_id": "r1", "occurred_at": "2026-12-17T00:00:00Z",
            "kind": kind, "operation": operation,
            "fingerprint": hashlib.sha256(b"public fixture metadata").hexdigest(), **kwargs}


def test_review_deduplicates_backlog_and_exempts_safety_reads():
    rows = ([event(i) for i in range(4)]
            + [event(i + 10, "plan") for i in range(3)]
            + [event(i + 20, "poll", state_hash="a" * 64) for i in range(5)]
            + [event(i + 30, "document", operation=f"file{i}") for i in range(2)]
            + [event(i + 40, "poll", "health", state_hash="a" * 64, safety_sample=True) for i in range(20)])
    report = review_module.review(rows)
    assert {item["rule"] for item in report["backlog"]} == {
        "repeated_identical_read", "repeated_identical_plan", "polling_without_state_change", "duplicate_documentation"}
    assert len(report["backlog"]) == 4
    assert report == review_module.review(rows)
    assert not report["auto_edits"] and report["model_calls"] == 0


def test_review_reports_per_run_context_and_response_budgets():
    report = review_module.review([event(1, "usage", response_bytes=70000,
                                        context_tokens=50000, decision_calls=7, summary_calls=9)])
    assert len(report["backlog"]) == 4
    assert all(item["observed"] > item["budget"] for item in report["backlog"])


def test_review_does_not_flag_polling_with_intervening_state_changes():
    rows = [event(i, "poll", state_hash=("a" if i % 2 else "b") * 64) for i in range(12)]
    assert review_module.review(rows)["backlog"] == []


@pytest.mark.parametrize("payload", [{"private_reasoning": "not accepted"},
                                      {"prompt": "not accepted"}, {"fingerprint": "raw text"}])
def test_review_refuses_private_or_content_payload_fields(payload):
    with pytest.raises(ValueError):
        review_module.review([event(1) | payload])


def test_review_input_bounds_and_duplicate_ids_are_enforced(tmp_path):
    path = tmp_path / "audit.jsonl"
    path.write_text(json.dumps(event(1)) + "\n" + json.dumps(event(2)) + "\n")
    with pytest.raises(ValueError, match="bounded"):
        review_module.load_events(path, max_events=1)
    with pytest.raises(ValueError, match="duplicate"):
        review_module.review([event(1), event(1)])


def test_fixture_benchmark_removes_model_bookkeeping_without_removing_safety_samples():
    result = benchmark()
    assert result["baseline"]["decision_calls"] == result["baseline"]["summary_calls"] == 151
    assert result["automated"] == {"decision_calls": 0, "summary_calls": 1,
                                   "safety_samples": 151, "fresh_safety_samples": 151, "elapsed_s": 30.}
    assert result["safety_samples_removed"] == result["network_calls"] == result["camera_owners_created"] == 0


def test_timing_uses_monotonic_and_separates_planned_work_and_unknown(tmp_path, monkeypatch):
    clock = FixtureClock()
    monkeypatch.setattr(journal_module.time, "monotonic", clock.monotonic)
    journal = journal_module.RunJournal(tmp_path, run_id="timing")
    clock.now = 31.
    journal.timing_phase("planned_dwell", expected_s=60.)
    clock.now = 91.
    journal.timing_phase("simulation", expected_s=10.)
    clock.now = 132.
    journal.timing_phase("controller_active", expected_s=33.)
    journal.controller_progress({"running": True, "progress": 0})
    clock.now = 165.
    journal.controller_progress({"running": True, "progress": 1})
    journal.timing_phase("camera_evidence")
    clock.now = 205.
    journal.review()
    timing = json.loads((tmp_path / "efficiency_review.json").read_text())["timing"]
    assert timing["seconds_by_reason"] == {"unknown": 31., "planned_dwell": 60.,
        "simulation": 41., "controller_active": 33., "camera_evidence": 40.}
    assert [item["reason"] for item in timing["unexpected_gaps"]] == [
        "unknown", "simulation", "camera_evidence"]
    assert timing["intervals"][2]["expected_s"] == 10.
    assert timing["last_controller_progress"]["elapsed_s"] == 165.
    assert timing["diagnostic_only"] and not timing["physical_motion_verified"]


def test_controller_read_is_not_progress_and_invalid_annotation_cannot_control(tmp_path, monkeypatch):
    clock = FixtureClock()
    monkeypatch.setattr(journal_module.time, "monotonic", clock.monotonic)
    journal = journal_module.RunJournal(tmp_path, run_id="timing")
    journal.timing_phase("controller_active")
    journal.controller_progress({"running": True, "progress": 0})
    clock.now = 31.
    journal.controller_progress({"running": True, "progress": 0})
    journal.timing_phase("private invented reason")
    assert journal.timing_scorecard()["controller_progress_stale"]
    assert journal.timing_scorecard()["last_controller_progress"]["elapsed_s"] == 0.
    assert journal.errors and journal.state["motion_authority"] is False
    journal.controller_progress({"running": False, "progress": 1})
    journal.timing_phase("camera_evidence")
    assert journal.timing_scorecard()["controller_progress_gaps"][0]["actual_s"] == 31.
    assert not journal.timing_scorecard()["controller_progress_stale"]


def test_request_timeout_preserves_command_uncertainty(tmp_path, monkeypatch):
    clock = FixtureClock()
    monkeypatch.setattr(journal_module.time, "monotonic", clock.monotonic)
    journal = journal_module.RunJournal(tmp_path, run_id="timeout")
    clock.now = 3.
    journal.request_timing("/cmd", 0., write=True, succeeded=False)
    assert journal.state["last_http_request"]["command_outcome_unknown"]
    assert journal.state["last_http_request"]["actual_s"] == 3.
    journal.request_timing("/api/robot", 1., write=False, succeeded=False)
    assert not journal.state["last_http_request"]["command_outcome_unknown"]


def test_usage_zero_is_scoped_to_reviewer_and_external_campaign_remains_unknown():
    report = review_module.review([event(1, "usage", decision_calls=7, context_tokens=42000)])
    assert report["model_calls"] == 0
    assert report["model_calls_scope"] == "offline_reviewer_only"
    assert report["campaign_model_calls"] is None
    assert report["usage_per_run"]["r1"]["decision_calls"] == 7
    assert report["usage_per_run"]["r1"]["context_tokens"] == 42000


@pytest.mark.parametrize("ok,error,status", [(True, None, "completed"),
    (False, "controller timeout", "failed"), (False, "", "failed"), (False, None, "incomplete")])
def test_compact_final_result_preserves_unknowns_and_finalizes_once(tmp_path, ok, error, status):
    journal = journal_module.RunJournal(tmp_path, run_id="one-run", outbox=tmp_path / "outbox")
    summary = {"execution": {"ok": ok}, "error": error, "results": []}
    receipt = tmp_path / "later-usage.json"
    first = journal.finalize(summary, phase="walk", usage_receipt=receipt)
    saved = (tmp_path / "result.json").read_bytes()
    assert journal.finalize(summary, phase="walk", usage_receipt=receipt) is first
    assert (tmp_path / "result.json").read_bytes() == saved
    assert len(saved) < 8192
    assert journal.usage["summary_calls"] == journal.usage["lifecycle_events"] == 1
    assert len(list((tmp_path / "outbox").glob("*.json"))) == 1
    assert first["execution"]["status"] == status
    assert first["metrics"]["safety_samples"] is None
    assert first["metrics"]["fresh_safety_samples"] is None
    assert first["hardware"] == {"status": "evidence_incomplete", "success": None,
        "support_verified": None, "torque_release_authorized": False,
        "last_observation_at": None, "last_observation_healthy": None,
        "current_state": "unknown; saved observations are historical"}
    assert first["model_usage"]["campaign_model_calls"] is None
    assert first["model_usage"]["campaign_tokens"] is None
    assert first["model_usage"]["campaign_cost"] is None
    assert first["model_usage"]["receipt"] == str(receipt)
    assert first["model_usage"]["receipt_available_at_finalization"] is False
    assert (tmp_path / "brief.md").is_file()
    assert all(Path(path).is_file() for path in first["evidence"])
    assert first["labbook"]["status"] == "queued_locally"


@pytest.mark.parametrize("assessment", ["fault_observed", "evidence_incomplete"])
def test_completed_assessment_does_not_hide_hardware_fault_or_missing_evidence(tmp_path, assessment):
    journal = journal_module.RunJournal(tmp_path, run_id="assessment")
    journal.observation({}, {"t_unix": 1000., "healthy": True})
    result = journal.finalize({"execution": {"ok": True}, "error": None,
        "results": [{"assessment": {"status": assessment}}]}, phase="assess")
    assert result["execution"]["ok"]
    assert result["hardware"]["status"] == assessment
    assert result["hardware"]["success"] is None


@pytest.mark.parametrize("original_error", ["original controller error", ""])
def test_cleanup_failure_still_collects_and_closes_once_without_commands(tmp_path, monkeypatch, original_error):
    calls = []
    trial = runner.Trial.__new__(runner.Trial)
    trial.args = SimpleNamespace(job="walk", phases=["forward"], speed_m_s=.08,
        duration_s=3., course_segment_s=2., joystick_response=False)
    trial.output_dir, trial.phase, trial.completed, trial.results = tmp_path, "walk", True, []
    trial.journal = journal_module.RunJournal(tmp_path, run_id="cleanup")
    def stop():
        calls.append("stop recorder")
        raise OSError("camera writer failed")
    trial.recorder = SimpleNamespace(stop=stop)
    trial.collect_communication_capture = lambda: calls.append("collect")
    trial.close = lambda: calls.append("close")
    trial.request = lambda *_: pytest.fail("finalization must not control hardware")
    def broken_stdout(*args, **kwargs):
        raise BrokenPipeError("closed stdout")
    monkeypatch.setattr("builtins.print", broken_stdout)
    result = trial.finalize(error=original_error)
    assert trial.finalize() is result
    assert calls == ["stop recorder", "collect", "close"]
    assert result["execution"]["error"] == original_error
    assert result["execution"]["status"] == "failed"
    assert any("closed stdout" in item for item in result["logging_errors"])
    assert any("camera writer failed" in item for item in result["logging_errors"])
    assert (tmp_path / "summary.json").is_file()


def test_failed_labbook_publication_is_visible_and_not_retried_by_finalization(tmp_path, monkeypatch):
    journal = journal_module.RunJournal(tmp_path, run_id="disk", outbox=tmp_path / "outbox")
    original = journal_module.atomic_json
    attempts = []
    def write(path, value):
        if path.parent == journal.outbox:
            attempts.append(path)
            raise OSError("outbox unavailable")
        original(path, value)
    monkeypatch.setattr(journal_module, "atomic_json", write)
    result = journal.finalize({"execution": {"ok": True}, "error": None}, phase="done")
    journal.finalize({"execution": {"ok": True}}, phase="done")
    assert len(attempts) == 1
    assert result["labbook"]["status"] == "publication_unverified"
    assert result["logging_errors"] == ["OSError: outbox unavailable"]


def test_finalization_scores_only_bound_walk_trace_and_keeps_support_unknown(tmp_path):
    trace = tmp_path / "robot_rl_drive_fixture.csv"
    with trace.open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=["phase", "t_s", "mono_s", "learned_policy_active",
            "gyro_x_dps", "gyro_y_dps", "gyro_z_dps", "body_roll_deg", "body_pitch_deg"])
        writer.writeheader()
        for index, pitch in enumerate((-1, 1, -.5)):
            writer.writerow(dict(phase="walk", t_s=index*.02, mono_s=5+index*.02,
                learned_policy_active=True, gyro_x_dps=3, gyro_y_dps=4, gyro_z_dps=0,
                body_roll_deg=0, body_pitch_deg=pitch))
    summary = {"execution": {"ok": True}, "error": None,
        "policy": [{"phase": "forward", "name": "fixture"}], "results": [
            {"phase": "forward", "result": {"mode": "drive", "ok": True, "max_current_a": .2},
             "robot_logs": [trace.name], "request": {"vx": .08, "vy": 0}},
            {"phase": "planned_lower", "result": {"mode": "lower", "ok": True},
             "robot_logs": [trace.name]}]}
    journal = journal_module.RunJournal(tmp_path, run_id="metrics")
    result = journal.finalize(summary, phase="done")
    assert len(result["walking"]["episodes"]) == 1
    metrics = result["walking"]["episodes"][0]
    assert metrics["gyro_vector_dps"]["rms"] == 5
    assert metrics["body_tilt"]["pitch"]["peak_to_peak_deg"] == 2
    assert metrics["tick_p95_ms"] == pytest.approx(20)
    assert result["hardware"]["support_verified"] is None
    assert result["walking"]["hardware_qualification"] is False
    assert (tmp_path / "walk_metrics.json").is_file()


def test_analysis_failure_preserves_result_and_reports_unknown_metrics(tmp_path, monkeypatch):
    from rl_move.scripts import hardware_walk_benchmark
    def unavailable(_):
        raise ValueError("damaged bound trace")
    monkeypatch.setattr(hardware_walk_benchmark, "analyze_trial", unavailable)
    journal = journal_module.RunJournal(tmp_path, run_id="metrics-error")
    result = journal.finalize({"execution": {"ok": False}, "error": "original control error",
        "results": [{"result": {"mode": "drive"}}]}, phase="done")
    assert result["execution"]["error"] == "original control error"
    assert result["walking"]["status"] == "analysis_error"
    assert result["walking"]["episodes"] == []
    assert (tmp_path / "brief.md").is_file()
