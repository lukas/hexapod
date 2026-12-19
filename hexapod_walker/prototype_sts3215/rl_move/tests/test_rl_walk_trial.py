"""Off-robot regression tests for the walk-only hardware session wrapper."""
from __future__ import annotations

from types import SimpleNamespace
import csv
import io
import json
import sys

import pytest

from rl_move.scripts import run_rl_walk_trial as walk_trial


def _complete_job_feedback(stamp=100.0):
    return {"ok": True, "t_unix": stamp, "live": 18,
            "roll_deg": 1.0, "pitch_deg": 2.0, "gyro_dps": [0.0] * 3,
            "joints": [{"deg": 5.0, "cur_a": 0.1, "temp_c": 30.0,
                        "load_pct": 4.0, "volt": 12.0} for _ in range(18)]}


def _job_args(job, *, measured=False, **changes):
    args = dict(job=job, recover_from_present=measured, measured_walk_entry_version=1,
                phases=["forward"],
                speed_m_s=0.08, duration_s=3.0, learned_rise=False,
                resume_walk_ready=False, acquire_current=False, tuck_recovery=False,
                keep_current_walk_ready=False, joystick_response=False,
                joystick_start_phase=None, walk_transport="timed",
                velocity_filter_alpha=None, learned_rise_tilt_trip_deg=8.0,
                course_segment_s=2.0, temp_trip_c=55.0, job_current_a=2.4,
                job_tilt_deg=30.0, job_timeout_s=60.0)
    return SimpleNamespace(**(args | changes))


@pytest.mark.parametrize("job", ["stand", "lower", "walk", "observe", None])
def test_single_job_requests_preserve_ordinary_defaults(job):
    actual = walk_trial.single_job_request(_job_args(job))
    if job in (None, "observe"):
        assert actual is None
    else:
        body = ({"vx": 0.08, "vy": 0.0, "duration_s": 3.0}
                if job == "walk" else {"learned": True})
        assert actual == (f"/api/rl/{job}", body)


@pytest.mark.parametrize("learned", [False, True])
def test_planned_lower_pairs_learned_rise_without_timer_authorized_limp(monkeypatch, learned):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args(None, learned_rise=learned)
    trial.base = "http://offline.invalid"
    trial.motion_started, trial.completed = True, False
    trial.results = []
    calls, events = [], []
    trial.event = lambda name, detail: events.append((name, detail))

    def request(path, body=None):
        calls.append((path, body))
        assert path in ("/api/rl/preflight?mode=lower", "/api/rl/lower")
        return {"ok": True}

    trial.request = request
    # A worker's successful timed result deliberately contains no landing proof.
    terminal = {"ok": True, "mode": "lower", "duration_s": 6.0}
    trial.wait_job = lambda *_: terminal
    monkeypatch.setattr(walk_trial, "_request", lambda *a, **k: pytest.fail("no HTTP or torque-off"))

    trial.planned_lower()

    assert calls == [("/api/rl/preflight?mode=lower", None),
                     ("/api/rl/lower", {"learned": True} if learned else {})]
    assert trial.completed and not trial.motion_started
    assert trial.results[-1] == {
        "phase": "planned_lower", "learned": learned, "result": terminal,
        "landing_verified": False, "limp_requested": False,
    }
    assert events[-1] == ("planned_lower_complete", trial.results[-1])


@pytest.mark.parametrize("preflight", [{"ok": False, "error": "start pose outside envelope"}, None])
def test_learned_lower_preflight_refusal_never_falls_back_to_step(monkeypatch, preflight):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args(None, learned_rise=True)
    trial.motion_started, trial.completed = True, False
    trial.results = []
    trial.event = lambda *a: None
    calls = []

    def request(path, body=None):
        calls.append((path, body))
        assert path == "/api/rl/preflight?mode=lower" and body is None
        return preflight

    trial.request = request
    trial.wait_job = lambda *_: pytest.fail("no posture job after refusal")
    monkeypatch.setattr(walk_trial, "_request", lambda *a, **k: pytest.fail("no HTTP or torque-off"))

    with pytest.raises(RuntimeError, match="learned lower preflight refused"):
        trial.planned_lower()

    assert calls == [("/api/rl/preflight?mode=lower", None)]
    assert not trial.completed and trial.results == []


def test_reviewed_cycle_pairs_variant_tempo_and_preserves_support(monkeypatch):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args(None, standup_mode="step_margin2", standup_speed=.25,
                           job_timeout_s=100.)
    trial.motion_started, trial.completed = False, False
    trial.results = []
    calls, waits, health = [], [], []
    trial.event = lambda *a: None
    trial.snapshot = lambda *a: None
    trial.validate_walk_policy = lambda: None
    trial.three_fresh_health_samples = lambda **kw: health.append(kw)

    def request(path, body=None):
        calls.append((path, body))
        return {"ok": True, "degrees": [0.] * 18}

    trial.request = request
    trial.wait_job = lambda *args: waits.append(args) or {"ok": True}
    monkeypatch.setattr(walk_trial, "_request", lambda *a, **kw: pytest.fail("no HTTP or torque-off"))

    trial.stand_walk_ready()
    trial.planned_lower()

    assert [call for call in calls if call[1] is not None] == [
        ("/api/standup", {"mode": "step_margin2", "direction": "up",
                           "speed": .25, "torque": 700, "force": True}),
        ("/api/standup", {"mode": "step_margin2", "direction": "down",
                           "speed": .25, "torque": 700}),
    ]
    assert waits == [("stand", 100.), ("lower", 100.)]
    assert health == [{"require_armed": False}, {"require_armed": True}]
    assert ("/api/rl/preflight?mode=walk", None) in calls
    assert ("/api/rl/preflight?mode=lower", None) not in calls
    assert trial.completed and not trial.motion_started
    assert trial.results[-1]["limp_requested"] is False
    assert trial.results[-1]["landing_verified"] is False


def test_reviewed_lower_controller_refusal_never_selects_another_transition():
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args(None, standup_mode="step_margin2", standup_speed=.25)
    trial.event = lambda *a: None
    calls = []
    trial.request = lambda path, body=None: calls.append((path, body)) or {"ok": False}
    with pytest.raises(RuntimeError, match="lower refused"):
        trial.planned_lower()
    assert calls == [("/api/standup", {"mode": "step_margin2", "direction": "down",
                                      "speed": .25, "torque": 700})]


def _held_lower_fixture(monkeypatch, *, enabled=True):
    from rl_move.scripts.benchmark_experiment_runner import FixtureClock
    clock = FixtureClock()
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args(None, standup_mode="step_margin2", standup_speed=.25,
                           continue_held_lower=enabled)
    trial.motion_started = False  # a stopped worker still retains loaded support
    trial.event = lambda *a: None
    trial.record_observation = lambda *a: None
    trial.recorder = SimpleNamespace(assert_live=lambda: None)
    calls, stops, waits = [], [], []
    trial.stop_monitored_job = lambda issue: stops.append((clock.monotonic(), issue))

    def request(path, body=None):
        calls.append((clock.monotonic(), path, body))
        if path == "/api/feedback":
            return _complete_job_feedback(clock.time())
        if path == "/api/robot":
            return {"armed": True, "demo": {"running": False}}
        assert path == "/api/standup"
        return {"ok": True}

    trial.request = request
    trial.wait_job = lambda *a, **kw: waits.append((a, kw)) or {"ok": True}
    monkeypatch.setattr(walk_trial, "_request", lambda *a, **kw: pytest.fail("no hardware"))
    result = {"ok": False, "mode": "step_margin2", "direction": "down",
              "alignment_verified": False, "limped": False, "motion_state": "unverified",
              "error": "step_margin2 align arrival unverified after 12.5s; last goal retained, motion unverified"}
    return trial, clock, result, calls, stops, waits


def test_held_lower_continues_once_after_elapsed_assessment_preserving_payload(monkeypatch):
    trial, clock, result, calls, stops, waits = _held_lower_fixture(monkeypatch)
    reviewed = walk_trial.reviewed_standup_payload(trial.args, "down")
    assert trial.continue_reviewed_lower(result, reviewed, clock=clock) == {"ok": True}
    writes = [call for call in calls if call[2] is not None]
    assert len(writes) == 1
    assert writes[0][0] == pytest.approx(30.4)
    assert writes[0][1:] == ("/api/standup", dict(reviewed, force=True, continue_held=True))
    assert "force" not in reviewed and "continue_held" not in reviewed
    assert not stops
    assert waits[0][0] == ("lower_continuation", 60.)
    assert isinstance(waits[0][1]["health_guard"], walk_trial.JobHealthGuard)
    assert trial.motion_started


@pytest.mark.parametrize("change", [
    {"error": "unrelated timeout"}, {"alignment_verified": True}, {"limped": True},
    {"motion_state": "held"}, {"mode": "other"}, {"direction": "up"},
    {"aborted": True}, {"ok": True}, {"alignment_verified": None},
])
def test_held_lower_other_receipts_never_retry(monkeypatch, change):
    trial, clock, result, calls, stops, waits = _held_lower_fixture(monkeypatch)
    result.update(change)
    assert trial.continue_reviewed_lower(
        result, walk_trial.reviewed_standup_payload(trial.args, "down"), clock=clock) is result
    assert not calls and not stops and not waits


def test_held_lower_disabled_preserves_no_automatic_motion(monkeypatch):
    trial, clock, result, calls, stops, waits = _held_lower_fixture(monkeypatch, enabled=False)
    assert trial.continue_reviewed_lower(result, None, clock=clock) is result
    assert not calls and not stops and not waits


@pytest.mark.parametrize("failure", ["camera", "hot", "incomplete", "disarmed", "duplicate", "latched"])
def test_held_lower_lost_supervision_stops_retained_hold_without_continuation(monkeypatch, failure):
    trial, clock, result, calls, stops, waits = _held_lower_fixture(monkeypatch)
    original = trial.request

    def request(path, body=None):
        response = original(path, body)
        if path == "/api/feedback":
            if failure == "hot":
                response["joints"][0]["temp_c"] = 60.
            elif failure == "incomplete":
                response["joints"][0] = None
                response["live"] = 17
            elif failure == "duplicate":
                response["t_unix"] = 1000.
        if path == "/api/robot" and failure == "disarmed":
            response["armed"] = False
        if path == "/api/robot" and failure == "latched":
            response["servo"] = {"tripped": [1]}
        return response

    trial.request = request
    if failure == "camera":
        def camera():
            raise RuntimeError("camera lost")
        trial.recorder.assert_live = camera
    with pytest.raises(RuntimeError) as raised:
        trial.continue_reviewed_lower(result, walk_trial.reviewed_standup_payload(trial.args, "down"), clock=clock)
    assert len(stops) == 1 and stops[0][1] is raised.value
    assert raised.value.runner_stop_handled
    assert not any(body is not None for _, _, body in calls)
    assert not waits
    if failure in ("hot", "incomplete"):
        assert isinstance(raised.value, walk_trial.ConfirmedHealthTrip)
        assert stops[0][0] == pytest.approx(.4)


@pytest.mark.parametrize("worker_refusal", [False, True])
def test_held_lower_native_proof_refusal_is_reported_without_retry(monkeypatch, worker_refusal):
    trial, clock, result, calls, stops, waits = _held_lower_fixture(monkeypatch)
    original = trial.request
    refusal = {"ok": False, "error": "all 18 acknowledged goal counts required"}
    if worker_refusal:
        trial.wait_job = lambda *a, **kw: refusal
    else:
        trial.request = lambda path, body=None: (original(path, body) and refusal
                                                 if path == "/api/standup" else original(path, body))
    with pytest.raises(RuntimeError, match="acknowledged goal counts"):
        trial.continue_reviewed_lower(result, walk_trial.reviewed_standup_payload(trial.args, "down"), clock=clock)
    assert len([body for _, _, body in calls if body is not None]) == 1
    assert len(stops) == 1


@pytest.mark.parametrize("options", [
    ["--continue-held-lower"],
    ["--continue-held-lower", "--learned-rise"],
    ["--continue-held-lower", "--standup-mode", "step_margin2", "--learned-rise"],
    ["--standup-speed", "0.25"],
    ["--standup-mode", ""],
    *[["--standup-mode", "step_margin2", "--standup-speed", speed]
      for speed in ("0.24", "1.01", "nan", "inf")],
    *[["--standup-mode", "step_margin2", flag] for flag in (
        "--learned-rise", "--resume-walk-ready", "--acquire-current",
        "--tuck-recovery", "--keep-current-walk-ready", "--recover-from-present")],
    ["--standup-mode", "step_margin2", "--job", "stand"],
    ["--drive-hold-mode", "freeze"],
    ["--drive-hold-mode", "freeze", "--walk-transport", "drive", "--job", "walk"],
])
def test_cycle_option_conflicts_refused_before_setup(tmp_path, monkeypatch, options):
    monkeypatch.setattr(sys, "argv", ["trial", "--output-dir", str(tmp_path), *options])
    monkeypatch.setattr(walk_trial, "Trial", lambda *a: pytest.fail("no trial setup"))
    monkeypatch.setattr(walk_trial, "_request", lambda *a, **kw: pytest.fail("no HTTP"))
    with pytest.raises(SystemExit) as error:
        walk_trial.main()
    assert error.value.code == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("job,speed,version,phase", [
    ("stand", .08, 1, "forward"), ("lower", .08, 1, "forward"),
    ("walk", .08, 1, "forward"), ("walk", .02, 1, "forward"),
    ("walk", .02, 2, "forward"), ("walk", .02, 2, "backward"),
])
def test_measured_job_posts_exact_request_and_monitors_completion(tmp_path, monkeypatch, job, speed, version, phase):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args(job, measured=True, speed_m_s=speed,
                          measured_walk_entry_version=version, phases=[phase])
    vx = -speed if phase == "backward" else speed
    trial.output_dir = tmp_path
    trial.motion_started = False
    trial.completed = False
    trial.results = []
    trial.recorder = SimpleNamespace(assert_live=lambda: None)
    events = []
    trial.event = lambda name, detail: events.append((name, detail))
    calls = []
    feedback = iter([_complete_job_feedback(100.0), _complete_job_feedback(100.1)])
    status = {"stand": "learned RL rise done", "lower": "learned RL lower done",
              "walk": "RL walk done"}[job]
    demo = {"running": False, "name": f"rl_policy_{job}", "status": status}

    def request(path, body=None):
        calls.append((path, body))
        if version == 2 and path == "/api/rl/roles":
            return {"ok": True, "roles": {"walk": {"file": "evaluated.json"}}}
        if version == 2 and path == "/api/rl/policies/evaluated.json?metadata_only=1":
            return {"ok": True, "file": "evaluated.json",
                "meta": {"measured_walk_entry": {"version": 2, "mode": "walk",
                "command": {"vx": vx, "vy": 0., "duration_s": 3., "rot60": False}}}}
        if path == "/api/feedback":
            return next(feedback)
        if path == "/api/robot":
            return {"demo": demo}
        if path == "/api/calibrate":
            return {"name": demo["name"], "result": {"ok": True, "mode": job}}
        assert path == f"/api/rl/{job}"
        return {"ok": True}

    trial.request = request
    monkeypatch.setattr(walk_trial.time, "time", lambda: 100.1)
    trial.single_job()
    expected = ({"vx": vx, "vy": 0.0, "duration_s": 3.0, "rot60": False}
                if job == "walk" else {"learned": True})
    expected["recover_from_present"] = True
    assert [(path, body) for path, body in calls if body is not None] == [
        (f"/api/rl/{job}", expected)]
    assert ("job_request", {"path": f"/api/rl/{job}", "body": expected}) in events
    assert trial.completed
    assert trial.results[0]["learned_completion"]
    assert sum(path == "/api/feedback" for path, _ in calls) == 2


@pytest.mark.parametrize("options", [
    [], ["--job", "observe"],
    *[["--job", "walk", flag] for flag in (
        "--learned-rise", "--resume-walk-ready", "--acquire-current",
        "--tuck-recovery", "--keep-current-walk-ready", "--joystick-response")],
    ["--job", "walk", "--joystick-start-phase", "forward"],
    ["--job", "walk", "--walk-transport", "drive"],
    ["--job", "walk", "--velocity-filter-alpha", "0.3"],
    ["--job", "walk", "--learned-rise-tilt-trip-deg", "10"],
    ["--job", "walk", "--course-segment-s", "3"],
    ["--job", "walk", "--phases", "left"],
    ["--job", "walk", "--phases", "forward", "left"],
    ["--job", "walk", "--phases", "backward"],
    *[["--job", "walk", "--speed-m-s", value]
      for value in ("0", "-0.02", "0.080001", "inf", "-inf")],
    ["--job", "walk", "--speed-m-s", "nan"],
    ["--job", "walk", "--duration-s", "5"],
    ["--job", "walk", "--duration-s", "inf"],
    ["--job", "stand", "--duration-s", "10"],
    ["--job", "stand", "--speed-m-s", "0.02"],
    ["--job", "lower", "--speed-m-s", "0.02"],
    ["--job", "lower", "--phases", "backward"],
    *[["--job", job, "--measured-walk-entry-version", "2"]
      for job in ("stand", "lower", "observe")],
    *[["--job", "walk", "--measured-walk-entry-version", "2", "--phases", phase]
      for phase in ("left", "right", "course")],
    ["--job", "walk", "--measured-walk-entry-version", "2", "--phases", "forward", "backward"],
    *[["--job", "walk", "--measured-walk-entry-version", "2", "--speed-m-s", value]
      for value in ("0", "-0.02", "0.080001", "nan", "inf")],
    ["--job", "walk", "--measured-walk-entry-version", "2", "--duration-s", "5"],
    ["--job", "walk", "--measured-walk-entry-version", "2", "--learned-rise"],
    ["--job", "walk", "--measured-walk-entry-version", "2", "--walk-transport", "drive"],
])
def test_invalid_measured_job_refused_before_setup(tmp_path, monkeypatch, options):
    monkeypatch.setattr(sys, "argv", ["trial", "--output-dir", str(tmp_path),
                                      "--recover-from-present", *options])
    monkeypatch.setattr(walk_trial, "Trial", lambda *a: pytest.fail("no trial setup"))
    monkeypatch.setattr(walk_trial, "_request", lambda *a, **k: pytest.fail("no HTTP"))
    with pytest.raises(SystemExit) as error:
        walk_trial.main()
    assert error.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_v2_intent_requires_measured_walk_opt_in():
    with pytest.raises(ValueError, match="requires --job walk --recover-from-present"):
        walk_trial.single_job_request(_job_args("walk", measured_walk_entry_version=2))


@pytest.mark.parametrize("reply", [
    None, {"ok": False}, {"meta": {}},
    {"ok": True, "file": "other.json", "meta": {}},
    {"ok": True, "file": "selected.json", "meta": None},
])
def test_selected_metadata_refusal_never_falls_back_to_live_slot(reply):
    calls = []
    def request(path):
        calls.append(path)
        if path == "/api/rl/roles":
            return {"ok": True, "roles": {"walk": {"file": "selected.json"}}}
        assert path == "/api/rl/policies/selected.json?metadata_only=1"
        return reply
    with pytest.raises(ValueError, match="metadata-only response"):
        walk_trial.selected_walk_metadata(request)
    assert len(calls) == 2


def test_walk_role_does_not_treat_hold_alias_as_live_slot():
    calls = []
    def request(path):
        calls.append(path)
        return {"ok": True, "roles": {"walk": {"file": "walk"}}}
    with pytest.raises(ValueError, match="hold-only"):
        walk_trial.selected_walk_metadata(request)
    assert calls == ["/api/rl/roles"]


@pytest.mark.parametrize("role_file", ["evaluated.json", None])
@pytest.mark.parametrize("bad", [None, "v1", "wrong_command", "missing_entry", "bad_roles"])
def test_v2_intent_checks_selected_role_or_live_slot_without_bus_reads(role_file, bad):
    body = {"vx": -.02, "vy": 0., "duration_s": 3., "rot60": False,
            "recover_from_present": True}
    entry = {"version": 2, "mode": "walk", "command": {
        k: body[k] for k in ("vx", "vy", "duration_s", "rot60")}}
    if bad == "v1": entry["version"] = 1
    if bad == "wrong_command": entry["command"]["vx"] = .02
    meta = {} if bad == "missing_entry" else {"measured_walk_entry": entry}
    calls = []
    def request(path):
        calls.append(path)
        if path == "/api/rl/roles":
            return None if bad == "bad_roles" else {
                "ok": True, "roles": {"walk": {"file": role_file}}}
        if role_file and path == "/api/rl/policies/evaluated.json?metadata_only=1":
            return {"ok": True, "file": role_file, "meta": meta}
        if not role_file and path == "/api/rl/policy":
            return {"ok": True, "walk": meta}
        pytest.fail("intent check must not read health or issue commands")
    if bad:
        with pytest.raises(ValueError):
            walk_trial.measured_walk_v2_intent(request, body)
    else:
        assert walk_trial.measured_walk_v2_intent(request, body) == {
            "role_file": role_file, "entry_version": 2, "command": entry["command"]}
    assert len(calls) == (1 if bad == "bad_roles" else 2)


def test_v2_metadata_refusal_never_starts_or_stops_a_job(tmp_path):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args("walk", measured=True, measured_walk_entry_version=2,
                          phases=["backward"], speed_m_s=.02)
    trial.output_dir = tmp_path
    trial.motion_started = False
    trial.recorder = SimpleNamespace(assert_live=lambda: pytest.fail("metadata refused first"))
    trial.event = lambda *a: pytest.fail("invalid intent must not be recorded as admitted")
    trial.stop_monitored_job = lambda *a: pytest.fail("refusal must preserve existing hold")
    calls = []
    def request(path, body=None):
        calls.append((path, body))
        if path == "/api/rl/roles":
            return {"ok": True, "roles": {"walk": {"file": "old-v1.json"}}}
        assert path == "/api/rl/policies/old-v1.json?metadata_only=1" and body is None
        return {"ok": True, "file": "old-v1.json",
                "meta": {"measured_walk_entry": {"version": 1}}}
    trial.request = request
    with pytest.raises(ValueError, match="does not match explicit v2"):
        trial.single_job()
    assert not trial.motion_started
    assert len(calls) == 2 and all(body is None for _, body in calls)


def test_learned_job_completion_rejects_old_calibration_and_failed_stand():
    demo = {"name": "rl_policy_stand", "status": "learned RL rise done · maxI 0.2"}
    terminal = {"name": "rl_policy_stand", "result": {"ok": True, "mode": "stand"}}
    assert walk_trial.learned_job_completed("stand", demo, terminal)
    terminal["result"] = {"ok": True, "mode": "calibration_report"}
    assert not walk_trial.learned_job_completed("stand", demo, terminal)
    terminal["result"] = {"ok": True, "mode": "stand", "stood": False}
    assert not walk_trial.learned_job_completed("stand", demo, terminal)
    terminal["result"] = {"ok": True, "mode": "stand"}
    demo["status"] = "estopped"
    assert not walk_trial.learned_job_completed("stand", demo, terminal)


def test_job_guard_missing_attitude_cannot_clear_failure_counter():
    guard = walk_trial.JobHealthGuard()
    for index in range(3):
        feedback = _complete_job_feedback(100.0 + index)
        del feedback["roll_deg"]
        if index < 2:
            assert guard.observe(feedback, 100.0 + index) is None
            assert guard.failures == index + 1
        else:
            with pytest.raises(walk_trial.TelemetryLost):
                guard.observe(feedback, 102.0)


def test_job_guard_accepts_honest_busy_cache_and_rejects_retimestamped_cache():
    guard = walk_trial.JobHealthGuard()
    feedback = _complete_job_feedback()
    feedback.update(cached=True, busy=True, source="controller_snapshot",
                    health_t_unix=100.0, position_t_unix=100.1,
                    imu_t_unix=100.1, age_s=0.2)
    assert guard.observe(feedback, 100.2)["healthy"]
    feedback["t_unix"] = 100.2
    assert guard.observe(feedback, 100.3) is None
    assert guard.failures == 1
    feedback["t_unix"] = 100.0
    assert guard.observe(feedback, 100.4) is None  # duplicate cannot clear failure
    assert guard.failures == 1


def test_job_guard_fresh_health_cannot_hide_a_starved_snapshot():
    guard = walk_trial.JobHealthGuard()
    feedback = _complete_job_feedback()
    feedback.update(cached=True, busy=True, source="controller_snapshot",
                    position_t_unix=100.0, imu_t_unix=100.001)
    # The continuous stand failure: electrical health advances while the
    # oldest real acquisition remains frozen. Three stale observations stop.
    for index, age in enumerate((2.65, 4.25, 4.52)):
        feedback.update(health_t_unix=100.0 + age, age_s=age)
        if index < 2:
            assert guard.observe(feedback, 100.0 + age) is None
        else:
            with pytest.raises(walk_trial.TelemetryLost, match="stale or future"):
                guard.observe(feedback, 100.0 + age)


def test_job_guard_requires_three_distinct_confirming_joint_samples():
    guard = walk_trial.JobHealthGuard()
    feedback = _complete_job_feedback()
    feedback["joints"][2]["cur_a"] = 3.1
    assert guard.observe(feedback, 100.1)["healthy"] is False
    for _ in range(5):
        assert guard.observe(feedback, 100.2) is None
    feedback["t_unix"] = 100.3
    assert guard.observe(feedback, 100.4)["healthy"] is False
    feedback["t_unix"] = 100.5
    with pytest.raises(walk_trial.ConfirmedHealthTrip, match="joint 2 overcurrent"):
        guard.observe(feedback, 100.6)


@pytest.mark.parametrize("bad", [None, float("nan"), "invalid"])
def test_job_guard_validates_all_joint_fields(bad):
    guard = walk_trial.JobHealthGuard()
    feedback = _complete_job_feedback()
    feedback["joints"][17]["volt"] = bad
    assert guard.observe(feedback, 100.1) is None
    assert guard.failures == 1


@pytest.mark.parametrize("hard", [False, True])
def test_job_monitor_software_failure_holds_physical_fault_limps(monkeypatch, hard):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.base = "http://example.invalid"
    requests = []
    trial.request = lambda path, body=None: requests.append(path) or {
        "robot": {"demo": {"running": False}}}
    trial.event = lambda *a: None
    monkeypatch.setattr(walk_trial, "_request", lambda base, path, **kwargs:
                        requests.append((path, kwargs.get("text_body"))))
    issue = walk_trial.ConfirmedHealthTrip("hot") if hard else RuntimeError("camera failed")
    trial.stop_monitored_job(issue)
    assert requests == ([("/cmd", "X")] if hard else ["/api/demo/stop"])


def test_job_monitor_external_telemetry_loss_preserves_verified_stopped_pose(monkeypatch):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.base = "http://example.invalid"
    requests = []
    def request(path, body=None):
        requests.append(path)
        robot = {"armed": True, "demo": {"running": False}, "servo": {"tripped": []}}
        return {"robot": robot} if path == "/api/demo/stop" else robot
    trial.request = request
    trial.event = lambda *a: None
    monkeypatch.setattr(walk_trial, "_request", lambda *a, **kw:
                        pytest.fail("verified stopped robot must retain support"))
    trial.stop_monitored_job(walk_trial.TelemetryLost("external API malformed"))
    assert requests == ["/api/demo/stop", "/api/robot"]


def test_job_monitor_unverified_abort_escalates_without_posture_motion(monkeypatch):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.base = "http://example.invalid"
    requests = []
    trial.request = lambda *a: {"robot": {"demo": {"running": True}}}
    trial.event = lambda *a: None
    monkeypatch.setattr(walk_trial, "_request", lambda base, path, **kwargs:
                        requests.append((path, kwargs.get("text_body"))))
    trial.stop_monitored_job(RuntimeError("camera failed"))
    assert requests == [("/cmd", "X")]


@pytest.mark.parametrize("alpha", ["nan", "inf", "-0.1", "1.1"])
def test_bad_velocity_alpha_refused_before_trial_setup(tmp_path, monkeypatch, alpha):
    monkeypatch.setattr(sys, "argv", ["trial", "--output-dir", str(tmp_path),
        "--walk-transport", "drive", "--velocity-filter-alpha", alpha])
    with pytest.raises(SystemExit) as error:
        walk_trial.main()
    assert error.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_velocity_alpha_cannot_silently_apply_to_timed_walk(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["trial", "--output-dir", str(tmp_path),
        "--velocity-filter-alpha", "0.8"])
    with pytest.raises(SystemExit) as error:
        walk_trial.main()
    assert error.value.code == 2
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("alpha", [None, 0.0, 0.8, 1.0])
@pytest.mark.parametrize("course", [False, True])
@pytest.mark.parametrize("hold_mode", [None, "policy", "freeze"])
def test_trial_drive_start_forwards_optional_filter_and_hold(alpha, course, hold_mode):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = SimpleNamespace(speed_m_s=0.08, duration_s=3.0,
                                 velocity_filter_alpha=alpha, drive_hold_mode=hold_mode)
    requests = []
    trial.request = lambda path, body: requests.append((path, body)) or {"ok": False}
    trial.event = lambda *a: None
    with pytest.raises(RuntimeError, match="drive start refused"):
        if course:
            trial.direction_course()
        else:
            trial.drive_leg("forward")
    assert len(requests) == 1
    path, body = requests[0]
    assert path == "/api/rl/drive/start"
    if course:
        assert "active_duration_s" not in body
    else:
        assert body["active_duration_s"] == 3.0
    if alpha is None:
        assert "velocity_filter_alpha" not in body
    else:
        assert body["velocity_filter_alpha"] == alpha
    if hold_mode is None:
        assert "hold_mode" not in body
    else:
        assert body["hold_mode"] == hold_mode


def _robot_sample(stamp: float, *, live: int = 18,
                  missing: list[int] | None = None) -> dict:
    return {
        "armed": True,
        "activity": "holding",
        "servo": {
            "ts": stamp,
            "live": live,
            "missing": missing or [],
            "max_temp_c": 35.0,
            "tripped": [],
        },
    }


def _trial_with(samples, monkeypatch):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = SimpleNamespace(temp_trip_c=55.0)
    replies = iter(samples)
    trial.request = lambda _path: next(replies)
    trial.event = lambda *_args, **_kwargs: None
    monkeypatch.setattr(walk_trial.time, "sleep", lambda _seconds: None)
    return trial


def _policy_trial(walk: dict, speed_m_s=.08, role_file=None):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = SimpleNamespace(speed_m_s=speed_m_s)
    def request(path):
        if path == "/api/rl/roles":
            return {"ok": True, "roles": {"walk": {"file": role_file}}}
        if role_file:
            assert path == f"/api/rl/policies/{role_file}?metadata_only=1"
            return {"ok": True, "file": role_file, "meta": walk}
        assert path == "/api/rl/policy"
        return {"ok": True, "walk": walk}
    trial.request = request
    trial.event = lambda *_args, **_kwargs: None
    return trial


def _walk_meta(obs_dim: int) -> dict:
    return {
        "obs_dim": obs_dim,
        "joint_frame": "robot_abs",
        "joint_contract": "robot_abs_tibia_v2",
        "training_hz": 100.0,
        "walk_speed_min_m_s": 0.08,
        "walk_speed_max_m_s": 0.08,
        "phase_hz": 1.333333,
        "walk_yaw_cmd": True,
        "walk_phase_run_on_yaw": True,
    }


def test_trial_accepts_phase_yaw_mlp_contract():
    assert _policy_trial(_walk_meta(75)).validate_walk_policy()["obs_dim"] == 75


@pytest.mark.parametrize("role_file", [None, "tf50.json"])
def test_trial_accepts_tf50_controller_timing_and_reports_legacy_band(role_file):
    walk = _walk_meta(74)
    walk.update(training_hz=50., architecture="transformer", obs_dim=74 * 16,
                tf_n_frames=16)
    del walk["walk_speed_min_m_s"], walk["walk_speed_max_m_s"]
    trial = _policy_trial(walk, .06, role_file)
    events = []
    trial.event = lambda *args: events.append(args)
    assert trial.validate_walk_policy() is walk
    detail = events[-1][1]
    assert detail["policy_hz"] == 50.
    assert detail["tick_obs_dim"] == 74
    assert detail["role_file"] == role_file
    assert detail["effective_speed_band_m_s"] == [.05, .06]
    assert detail["controller_default_speed_fields"] == [
        "walk_speed_min_m_s", "walk_speed_max_m_s"]
    with pytest.raises(RuntimeError, match="outside controller band"):
        _policy_trial(walk, .08).validate_walk_policy()


def test_trial_rejects_transformer_with_incompatible_tick_width():
    walk = _walk_meta(74 * 16)
    walk.update(architecture="transformer", tf_n_frames=15)
    with pytest.raises(RuntimeError, match="unsupported walk obs_dim"):
        _policy_trial(walk).validate_walk_policy()


@pytest.mark.parametrize("rate", [None, "invalid", 0., 201., float("nan"), float("inf")])
def test_trial_rejects_invalid_policy_timing(rate):
    walk = _walk_meta(74)
    if rate is None:
        del walk["training_hz"]
    else:
        walk["training_hz"] = rate
    with pytest.raises(RuntimeError, match="training_hz"):
        _policy_trial(walk).validate_walk_policy()


@pytest.mark.parametrize("band", [(None, .08), (.08, float("nan")), (.08, .06),
                                 (0., .08), (.08, True), (False, .12)])
def test_trial_rejects_malformed_explicit_speed_band(band):
    walk = _walk_meta(74)
    walk["walk_speed_min_m_s"], walk["walk_speed_max_m_s"] = band
    with pytest.raises(RuntimeError, match="invalid|reversed"):
        _policy_trial(walk).validate_walk_policy()


@pytest.mark.parametrize("speed,accepted", [
    (.08, True), (.10, True), (.12, True), (.120001, False), (.079999, False),
])
def test_trial_uses_selected_ps200_speed_band(speed, accepted):
    walk = _walk_meta(74)
    walk.update(training_hz=50., walk_speed_min_m_s=.08, walk_speed_max_m_s=.12)
    trial = _policy_trial(walk, speed, "ps200.json")
    if accepted:
        assert trial.validate_walk_policy() is walk
    else:
        with pytest.raises(RuntimeError, match="outside controller band"):
            trial.validate_walk_policy()


@pytest.mark.parametrize("speed", ["0.1", "0.12"])
def test_normal_cli_defers_speed_ceiling_to_selected_policy(tmp_path, monkeypatch, speed):
    monkeypatch.setattr(sys, "argv", ["trial", "--output-dir", str(tmp_path),
                                      "--speed-m-s", speed, "--phases", "backward"])
    def setup(args, output_dir):
        assert args.speed_m_s == float(speed)
        raise RuntimeError("metadata validation follows trial setup")
    monkeypatch.setattr(walk_trial, "Trial", setup)
    with pytest.raises(RuntimeError, match="metadata validation follows"):
        walk_trial.main()


@pytest.mark.parametrize("speed", ["0", "-0.1", "nan", "inf", "-inf"])
def test_normal_cli_rejects_nonpositive_or_nonfinite_speed(tmp_path, monkeypatch, speed):
    monkeypatch.setattr(sys, "argv", ["trial", "--output-dir", str(tmp_path),
                                      "--speed-m-s", speed])
    monkeypatch.setattr(walk_trial, "Trial", lambda *a: pytest.fail("no setup"))
    with pytest.raises(SystemExit) as error:
        walk_trial.main()
    assert error.value.code == 2


@pytest.mark.parametrize("missing", [
    ("walk_speed_min_m_s",), ("walk_speed_max_m_s",),
    ("walk_speed_min_m_s", "walk_speed_max_m_s"),
])
def test_normal_single_walk_rejects_missing_speed_band_before_hardware(missing):
    walk = _walk_meta(74)
    walk["walk_speed_max_m_s"] = .12
    for key in missing:
        del walk[key]
    trial = _policy_trial(walk, .10, "legacy.json")
    trial.args.job = "walk"
    trial.args.recover_from_present = False
    trial.args.phases = ["backward"]
    trial.args.duration_s = 3.
    trial.timing_phase = lambda *args, **kwargs: None
    with pytest.raises(RuntimeError, match="requires explicit trained speed min/max"):
        trial.single_job()


def test_trial_accepts_frozen_dual_gru_contract():
    walk = _walk_meta(81)
    walk.update(
        architecture="dual_gru",
        mode_onehot_order=["hold", "rise", "lower", "walk", "turn", "quad"],
    )
    assert _policy_trial(walk).validate_walk_policy()["obs_dim"] == 81


def test_trial_rejects_obs81_without_recurrent_architecture():
    walk = _walk_meta(81)
    walk.update(architecture="mlp", mode_onehot_order=[])
    with pytest.raises(RuntimeError, match="dual_gru|mode-onehot"):
        _policy_trial(walk).validate_walk_policy()


def test_trial_rejects_phase_yaw_policy_without_explicit_clock_contract():
    walk = _walk_meta(75)
    del walk["walk_phase_run_on_yaw"]
    with pytest.raises(RuntimeError, match="yaw-clock"):
        _policy_trial(walk).validate_walk_policy()


def test_one_missing_scan_remains_telemetry_noise(monkeypatch):
    trial = _trial_with([
        _robot_sample(1.0, live=17, missing=[3]),
        _robot_sample(2.0),
        _robot_sample(3.0),
    ], monkeypatch)

    samples = trial.three_fresh_health_samples(require_armed=True)

    assert len(samples) == 3


def test_three_missing_scans_raise_confirmed_health_trip(monkeypatch):
    trial = _trial_with([
        _robot_sample(float(index), live=16, missing=[3, 4])
        for index in range(1, 4)
    ], monkeypatch)

    with pytest.raises(walk_trial.ConfirmedHealthTrip, match="not clear"):
        trial.three_fresh_health_samples(require_armed=True)


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _waiting_trial(monkeypatch, response):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    clock = _Clock()
    monkeypatch.setattr(walk_trial.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(walk_trial.time, "sleep", clock.sleep)
    calls, samples, progress, events = [], [], [], []
    def request(path):
        calls.append(path)
        assert path == "/api/calibrate", "job polling must not request the dashboard or pose"
        return response()
    trial.request = request
    trial.sample = lambda: samples.append(clock.now)
    trial.event = lambda name, detail: events.append((name, detail))
    trial.journal = SimpleNamespace(controller_progress=progress.append,
                                    timing_phase=lambda *a, **k: None)
    return trial, calls, samples, progress, events


@pytest.mark.parametrize("demo_only", [False, True])
@pytest.mark.parametrize("result", [{"ok": True}, {"ok": False, "error": "overcurrent"}, None])
def test_job_wait_preserves_results_progress_and_health_without_dashboard_reads(
        monkeypatch, demo_only, result):
    demos = [{"running": True, "step": 1}, {"running": False, "step": 2}]
    states = iter([
        {"running": not demo_only, "robot": {"demo": demos[0]}, "result": None},
        {"running": False, "robot": {"demo": demos[1]}, "result": result},
    ])
    trial, calls, samples, progress, events = _waiting_trial(monkeypatch, lambda: next(states))

    assert trial.wait_job("stand", 1.0) == (
        result if result is not None else {"ok": False, "error": "no result"})
    assert calls == ["/api/calibrate", "/api/calibrate"]
    assert len(samples) == 2 and progress == demos
    assert events[-1][0] == "stand_terminal"


def test_job_wait_accepts_completion_before_first_poll(monkeypatch):
    result = {"ok": True, "ticks": 150}
    demo = {"running": False, "step": 43}
    trial, calls, samples, progress, _ = _waiting_trial(
        monkeypatch, lambda: {"running": False, "demo": demo, "result": result})
    assert trial.wait_job("stand", 1.0) is result
    assert len(calls) == len(samples) == 1 and progress == [demo]


def test_job_wait_retains_assessment_guard_for_continuation(monkeypatch):
    trial, _, _, _, _ = _waiting_trial(
        monkeypatch, lambda: {"running": True, "result": None})
    guard = walk_trial.JobHealthGuard()
    guard.observe(_complete_job_feedback(100.), 100.)
    fault = _complete_job_feedback(100.1)
    fault["joints"][0]["temp_c"] = 60.
    guard.observe(fault, 100.1)
    fault["t_unix"] = 100.2
    guard.observe(fault, 100.2)

    def sample(retained):
        assert retained is guard
        fault["t_unix"] = 100.3
        retained.observe(fault, 100.3)

    trial.sample = sample
    with pytest.raises(walk_trial.ConfirmedHealthTrip, match="hot"):
        trial.wait_job("lower_continuation", 1., health_guard=guard)


@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("hard", [False, True])
def test_job_wait_preserves_terminal_evidence_without_changing_observation_fault(
        monkeypatch, running, hard):
    result = {"ok": True, "active_wall_time_s": 3.015}
    trial, _, _, _, events = _waiting_trial(
        monkeypatch, lambda: {"running": running, "result": result})
    issue = (walk_trial.ConfirmedHealthTrip("hot motor") if hard else
             RuntimeError("camera tracking lost"))

    def fail_sample():
        raise issue

    trial.sample = fail_sample
    with pytest.raises(type(issue)) as caught:
        trial.wait_job("drive", 1.0)
    assert caught.value is issue
    if running:
        assert not hasattr(issue, "native_terminal_result")
        assert not events
    else:
        assert issue.native_terminal_result == result
        assert events == [("drive_terminal_before_observation_error", result)]


def test_job_wait_without_running_or_result_still_times_out(monkeypatch):
    trial, calls, samples, _, events = _waiting_trial(
        monkeypatch, lambda: {"running": False, "result": None})
    with pytest.raises(RuntimeError, match="stand timed out"):
        trial.wait_job("stand", 0.7)
    assert len(calls) == len(samples) >= 2 and not events


@pytest.mark.parametrize("state", [None, [], "invalid"])
def test_job_wait_rejects_malformed_worker_state(monkeypatch, state):
    trial, calls, samples, _, _ = _waiting_trial(monkeypatch, lambda: state)
    with pytest.raises(RuntimeError, match="invalid RL state"):
        trial.wait_job("stand", 1.0)
    assert len(calls) == 1 and not samples


def _course_trial(monkeypatch, live_times: list[float | None]):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = SimpleNamespace(
        speed_m_s=0.08,
        duration_s=3.0,
        course_segment_s=1.0,
    )
    trial.results = []
    trial.recorder = SimpleNamespace(assert_live=lambda: None)
    trial.event = lambda *_args, **_kwargs: None
    trial.wait_job = lambda *_args, **_kwargs: {"ok": True}
    trial.pull_policy_logs = lambda *_args, **_kwargs: []
    trial.snapshot = lambda *_args, **_kwargs: None
    trial.three_fresh_health_samples = lambda **_kwargs: []

    clock = _Clock()
    command_times = iter(live_times)
    calls: list[str] = []

    def request(path, _body=None):
        calls.append(path)
        if path == "/api/rl/drive/start":
            return {"ok": True}
        if path == "/api/rl/drive/stop":
            return {"ok": True}
        if path == "/api/rl/drive/cmd":
            clock.now += 0.7
            t_s = next(command_times)
            return {"ok": True, "live": {"t_s": t_s}}
        raise AssertionError(path)

    trial.request = request
    monkeypatch.setattr(walk_trial.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(walk_trial.time, "sleep", clock.sleep)
    return trial, calls


@pytest.mark.parametrize("completed_stop", [False, True])
def test_direction_course_uses_active_time_delta_for_each_segment(monkeypatch, completed_stop):
    trial, calls = _course_trial(
        monkeypatch,
        [
            0.0, 0.5, 1.0,
            1.0, 1.5, 2.0,
            2.0, 2.5, 3.0,
            3.0, 3.5, 4.0,
        ],
    )
    if completed_stop:
        request = trial.request
        def completed_request(path, body=None):
            reply = request(path, body)
            return ({"ok": True, "active": False, "result": {"ok": True}}
                    if path.endswith("/stop") else reply)
        trial.request = completed_request
        trial.wait_job = lambda *_: pytest.fail("completed stop needs no polling")

    trial.direction_course()

    assert calls.count("/api/rl/drive/cmd") == 12
    assert calls[-1] == "/api/rl/drive/stop"
    assert [segment["active_s"] for segment in trial.results[0]["segments"]] == [
        pytest.approx(1.0),
        pytest.approx(1.0),
        pytest.approx(1.0),
        pytest.approx(1.0),
    ]


@pytest.mark.parametrize("completed_stop", [False, True])
@pytest.mark.parametrize("start_phase,start_index", [(None, 0), ("reverse", 2)])
def test_joystick_response_keeps_one_session_and_records_neutral_hold(
        tmp_path, monkeypatch, completed_stop, start_phase, start_index):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.output_dir = tmp_path
    trial.args = SimpleNamespace(joystick_start_phase=start_phase)
    trial.started = 100.0
    trial.results = []
    trial.recorder = SimpleNamespace(assert_live=lambda: None)
    trial.event = lambda *_args, **_kwargs: None
    def wait_job(*_):
        assert not completed_stop, "completed stop needs no polling"
        return {"ok": True}
    trial.wait_job = wait_job
    trial.pull_policy_logs = lambda *_args, **_kwargs: []
    trial.snapshot = lambda *_args, **_kwargs: None
    trial.three_fresh_health_samples = lambda **_kwargs: []

    clock = _Clock()
    session_t = 0.0
    calls: list[tuple[str, dict | None]] = []

    def request(path, body=None):
        nonlocal session_t
        calls.append((path, body))
        if path == "/api/rl/drive/stop" and completed_stop:
            return {"ok": True, "active": False, "result": {"ok": True}}
        if path in ("/api/rl/drive/start", "/api/rl/drive/stop"):
            return {"ok": True}
        if path == "/api/rl/drive/cmd":
            session_t += 1.0
            zero = all(float(body[key]) == 0.0 for key in ("vx", "vy", "wz"))
            return {
                "ok": True,
                "live": {
                    "t_s": session_t,
                    "model": "hold" if zero else "walk",
                    "vx_ref": body["vx"], "vy_ref": body["vy"],
                    "wz_ref": body["wz"],
                },
            }
        raise AssertionError(path)

    trial.request = request
    monkeypatch.setattr(walk_trial.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(walk_trial.time, "sleep", clock.sleep)
    monkeypatch.setattr(walk_trial.time, "time", clock.monotonic)

    trial.joystick_response()

    assert [path for path, _ in calls].count("/api/rl/drive/start") == 1
    assert [path for path, _ in calls].count("/api/rl/drive/stop") == 1
    assert [item["name"] for item in trial.results[0]["segments"]] == [
        item[0] for item in walk_trial.JOYSTICK_RESPONSE_SEQUENCE[start_index:]
    ]
    neutral = [
        item for item in trial.results[0]["segments"]
        if item["name"].startswith("release_after_")
    ]
    assert all(item["neutral_to_hold_observed_s"] == pytest.approx(0.0)
               for item in neutral)
    with (tmp_path / "joystick_commands.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert {row["model"] for row in rows} == {"walk", "hold"}


def test_failure_summary_needs_no_policy_endpoint(tmp_path):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.output_dir = tmp_path
    trial.completed = False
    trial.args = SimpleNamespace(
        phases=["forward"], speed_m_s=0.08, duration_s=3.0,
        course_segment_s=2.0, joystick_response=False,
    )
    trial.results = []
    trial.request = lambda *_args, **_kwargs: pytest.fail("summary must use saved evidence only")

    trial.write_summary(error="preflight failed")

    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["error"] == "preflight failed"
    assert summary["execution"] == {
        "ok": False,
        "scope": "guarded_runner",
        "meaning": (
            "ok is true only when the bounded runner completed its requested "
            "control and safety sequence without a retained runner error."
        ),
    }
    assert summary["locomotion_assessment"]["status"] == (
        "not_assessed_after_runner_error"
    )
    assert summary["locomotion_assessment"]["success"] is None
    assert summary["policy"] is None
    assert summary["policy_read_error"] is None
    assert summary["policy_identity_status"] == "unknown"


def _communication_trial(tmp_path):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.output_dir = tmp_path
    trial.base = "http://fake-robot"
    trial.phase = "preflight"
    trial.communication_capture = {"artifacts": [], "errors": [], "markers": {}}
    trial.event = lambda *_args, **_kwargs: None
    return trial


def test_communication_capture_reuses_session_and_collects_run_rotation_parts(
        tmp_path, monkeypatch):
    trial = _communication_trial(tmp_path)
    calls = []
    start = {
        "ok": True, "active": True, "already_active": True,
        "communication_capture": True,
        "path": "/logs/current.jsonl",
        "paths": ["/logs/earlier.jsonl", "/logs/current.jsonl"],
    }
    end = {
        **start, "path": "/logs/next.jsonl",
        "paths": [*start["paths"], "/logs/next.jsonl"],
        "flushed_marker": "end-1", "queue_dropped": 3, "write_error": None,
    }
    statuses = iter([start, {**end, "flushed_marker": None}, end])

    def request(path, body=None):
        calls.append((path, body))
        assert path.startswith("/api/telemetry")
        if "marker_id=begin-1" in path:
            return {"marker_ack": {"marker_id": "begin-1", "path": start["path"]}}
        if body is None:
            state = next(statuses)
            if state.get("flushed_marker"):
                state = {**state, "marker_ack": {"marker_id": "end-1", "path": end["path"],
                                                "paths": end["paths"]}}
            return state
        if body["action"] == "start":
            return start
        assert body["action"] == "mark"
        return {"ok": True, "marker_id": "begin-1" if body["label"] == "run_begin" else "end-1"}

    trial.request = request
    opened = []
    payload = b'{"record_type":"bus_tx","bytes_hex":"53"}\n'

    def open_log(url, timeout):
        opened.append(url)
        return io.BytesIO(payload)

    monkeypatch.setattr(walk_trial.urllib.request, "build_opener", lambda *_: (
        SimpleNamespace(open=open_log)))
    monkeypatch.setattr(walk_trial.time, "sleep", lambda _: None)

    trial.start_communication_capture()
    trial.collect_communication_capture()

    assert opened == [
        "http://fake-robot/api/logs/current.jsonl?from_marker=begin-1",
        "http://fake-robot/api/logs/next.jsonl?through_marker=end-1",
    ]
    capture = trial.communication_capture
    assert capture["artifacts"] == ["robot_current.jsonl", "robot_next.jsonl"]
    assert all((tmp_path / name).read_bytes() == payload
               for name in capture["artifacts"])
    assert capture["end_marker_flushed"] is True
    assert capture["end"]["queue_dropped"] == 3
    assert capture["errors"] == []
    assert all(body is None or body["action"] != "stop" for _, body in calls)
    assert all(body is None or body["action"] != "start" for _, body in calls)


def test_old_recorder_is_not_enabled_by_communication_capture(tmp_path):
    trial = _communication_trial(tmp_path)
    calls = []

    def request(path, body=None):
        calls.append((path, body))
        return {"ok": True, "active": False, "piggyback_snapshots": True}

    trial.request = request

    trial.start_communication_capture()

    assert calls == [("/api/telemetry", None)]
    assert "does not capture raw communication" in trial.communication_capture["errors"][0]


def test_communication_failure_is_reported_without_failing_trial(tmp_path):
    trial = _communication_trial(tmp_path)
    trial.request = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("recorder unavailable"))

    trial.start_communication_capture()
    trial.communication_mark("recovery_begin")
    trial.collect_communication_capture()

    assert trial.communication_capture["artifacts"] == []
    assert "recorder unavailable" in str(trial.communication_capture["errors"])


@pytest.mark.parametrize("recorded_end", [False, True])
def test_communication_capture_reports_unflushed_marker_and_retains_source_references(
        tmp_path, monkeypatch, recorded_end):
    trial = _communication_trial(tmp_path)
    trial.communication_capture["start"] = {"path": "/logs/current.jsonl"}
    if recorded_end:
        trial.communication_capture["markers"]["run_end"] = {"marker_id": "never-flushed"}
    state = {
        "ok": True, "active": False, "path": "/logs/current.jsonl",
        "paths": ["/logs/current.jsonl"], "flushed_marker": None,
        "queue_dropped": 7, "write_error": "disk full",
    }
    trial.request = lambda _path, body=None: (
        {"ok": True, "marker_id": "never-flushed"} if body else state)
    clock = _Clock()
    monkeypatch.setattr(walk_trial.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(walk_trial.time, "sleep", clock.sleep)
    monkeypatch.setattr(walk_trial.urllib.request, "build_opener", lambda *_: (
        SimpleNamespace(open=lambda *_args, **_kwargs: io.BytesIO(b"partial\n"))))

    trial.collect_communication_capture()

    capture = trial.communication_capture
    assert clock.now <= 102.1
    assert capture["end_marker_flushed"] is False
    assert "may be incomplete" in capture["errors"][0]
    assert capture["end"]["write_error"] == "disk full"
    assert capture["artifacts"] == []
    assert capture["source_paths"] == ["/logs/current.jsonl"]


def test_communication_capture_files_and_loss_status_appear_in_summary(tmp_path):
    trial = _communication_trial(tmp_path)
    trial.completed = True
    trial.results = []
    trial.args = SimpleNamespace(
        phases=["forward"], speed_m_s=0.08, duration_s=3.0,
        course_segment_s=2.0, joystick_response=False,
    )
    trial.request = lambda *_args, **_kwargs: {"ok": True}
    trial.communication_capture.update({
        "artifacts": ["robot_bus.jsonl"],
        "end": {"queue_dropped": 2, "write_error": None},
    })

    trial.write_summary()

    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["ok"] is True
    assert summary["execution"]["ok"] is True
    assert summary["execution"]["scope"] == "guarded_runner"
    assert summary["locomotion_assessment"] == {
        "status": "requires_evidence_review",
        "success": None,
        "metric_displacement_available": False,
        "reason": (
            "Runner completion verifies command delivery and safety handling "
            "only. Review synchronized video or a calibrated phase-bound "
            "chassis trajectory to decide whether the requested translation "
            "or turn was achieved."
        ),
    }
    assert summary["artifacts"]["communication"] == ["robot_bus.jsonl"]
    assert summary["communication_capture"]["end"]["queue_dropped"] == 2


@pytest.mark.parametrize("omega,joystick,expected", [
    (None, False, False), (0.0, False, False),
    (0.1, False, True), (-0.1, False, True), (None, True, True),
])
def test_summary_records_scripted_yaw_without_claiming_motion_success(
        tmp_path, omega, joystick, expected):
    trial = _communication_trial(tmp_path)
    trial.completed = True
    trial.results = []
    trial.args = SimpleNamespace(
        phases=["scripted_turn"], speed_m_s=0.0, duration_s=3.0,
        course_segment_s=2.0, joystick_response=joystick,
    )
    if omega is not None:
        trial.args.commanded_yaw_rad_s = omega
    trial.write_summary()
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["yaw_commands"] is expected
    assert summary["commanded_yaw_rad_s"] == omega
    assert summary["joystick_response"] is joystick
    assert summary["locomotion_assessment"]["success"] is None


class _TrialClock:
    now = 0.0
    def monotonic(self):
        return self.now
    def time(self):
        return 1000.0 + self.now
    def sleep(self, duration):
        self.now += duration


def _drive_trial(monkeypatch, response_at, *, startup_response_at=None):
    clock = _TrialClock()
    monkeypatch.setattr(walk_trial.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(walk_trial.time, "time", clock.time)
    monkeypatch.setattr(walk_trial.time, "sleep", clock.sleep)
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = SimpleNamespace(speed_m_s=0.08, duration_s=3.0,
                                 velocity_filter_alpha=0.3)
    requests, events = [], []
    def request(path, body):
        requests.append((path, dict(body), clock.now))
        if path == "/api/rl/drive/cmd":
            if body["vx"] == body["vy"] == 0.:
                return (startup_response_at or _drive_waiting)(clock.now)
            return response_at(clock.now)
        return {"ok": True}
    trial.request = request
    trial.event = lambda name, detail="": events.append((name, detail))
    trial.recorder = SimpleNamespace(assert_live=lambda: None)
    trial.sample = lambda: None
    trial.wait_job = lambda *args: {
        "ok": True,
        "ended": "stopped",
        "active_duration_limit_s": trial.args.duration_s,
        "active_wall_time_s": trial.args.duration_s,
    }
    trial.pull_policy_logs = lambda *args: []
    trial.snapshot = lambda *args: None
    trial.three_fresh_health_samples = lambda **kwargs: []
    trial.results = []
    return trial, clock, requests, events


def _drive_live(t, *, arming=False, vx=0.08, stopping=None):
    return {"ok": True, "active": True, "live": {
        "t_s": round(t, 1), "model": "arming" if arming else "walk",
        "walk_has_engaged": True, "walk_arming": arming,
        "learned_policy_active": True, "stopping": stopping,
        "vx_cmd": vx, "vy_cmd": 0.0, "wz_cmd": 0.0,
    }}


def _drive_waiting(t):
    return {"ok": True, "active": True, "live": {
        "t_s": round(t, 1), "model": "waiting", "walk_arming": False,
        "waiting_for_drive_command": True, "walk_has_engaged": False,
        "learned_policy_active": False, "stopping": None,
        "vx_cmd": 0., "vy_cmd": 0., "wz_cmd": 0.,
    }}


def test_drive_warmup_replies_stay_neutral_until_explicit_ready(monkeypatch):
    startup_calls = 0
    ready_at = None
    def startup(t):
        nonlocal startup_calls, ready_at
        startup_calls += 1
        if startup_calls <= 2:
            clock.sleep(1.15)  # Heavy initial load delayed the observed replies.
            return {"ok": True, "active": True, "live": {}}
        ready_at = clock.now
        return _drive_waiting(clock.now)
    trial, clock, requests, events = _drive_trial(
        monkeypatch, lambda t: _drive_live(t, vx=-.08), startup_response_at=startup)

    trial.drive_leg("backward")

    commands = [(body, stamp) for path, body, stamp in requests if path.endswith("/cmd")]
    assert [body["vx"] for body, _ in commands[:4]] == [0., 0., 0., -.08]
    assert commands[3][1] == pytest.approx(ready_at + .05)
    assert all(body["vx"] == -.08 for body, _ in commands[3:])
    owner = requests[0][1]["command_owner"]
    assert all(body["command_owner"] == owner and body["vy"] == body["wz"] == body["dh"] == 0.
               for body, _ in commands)
    assert requests[0][1]["active_duration_s"] == 3.
    assert requests[-1][0] == "/api/rl/drive/stop"
    assert trial.results[0]["actual_engaged_duration_s"] == 3.
    assert sum(name == "drive_ready_for_command" for name, _ in events) == 1


@pytest.mark.parametrize("live", [
    {}, {"waiting_for_drive_command": True},
    {"waiting_for_drive_command": True, "model": "hold", "walk_arming": False},
    {"waiting_for_drive_command": True, "model": "waiting", "walk_arming": True},
    {"waiting_for_drive_command": False, "model": "waiting", "walk_arming": False},
])
def test_drive_readiness_timeout_never_sends_translation_and_still_stops(monkeypatch, live):
    trial, clock, requests, events = _drive_trial(
        monkeypatch, lambda t: pytest.fail("translation before readiness"),
        startup_response_at=lambda t: {"ok": True, "active": True, "live": live})
    with pytest.raises(RuntimeError, match="engage within 8 seconds"):
        trial.drive_leg("forward")
    assert 8. <= clock.now <= 8.051
    commands = [body for path, body, _ in requests if path.endswith("/cmd")]
    assert commands and all(body["vx"] == body["vy"] == body["wz"] == body["dh"] == 0.
                            for body in commands)
    assert requests[-1][0] == "/api/rl/drive/stop"
    assert not any(name == "drive_walk_activated" for name, _ in events)


def test_drive_ready_reply_after_startup_budget_cannot_release_translation(monkeypatch):
    def late_ready(t):
        clock.sleep(8.01)
        return _drive_waiting(clock.now)
    trial, clock, requests, _ = _drive_trial(
        monkeypatch, lambda t: pytest.fail("late readiness must not move"),
        startup_response_at=late_ready)
    with pytest.raises(RuntimeError, match="engage within 8 seconds"):
        trial.drive_leg("forward")
    commands = [body for path, body, _ in requests if path.endswith("/cmd")]
    assert len(commands) == 1 and commands[0]["vx"] == commands[0]["vy"] == 0.
    assert requests[-1][0] == "/api/rl/drive/stop"


def test_drive_duration_starts_after_confirmed_walk_and_excludes_initialization(monkeypatch):
    trial, clock, requests, events = _drive_trial(
        monkeypatch, lambda t: _drive_live(t, arming=t < 2.7))
    trial.drive_leg("forward")
    result = trial.results[0]
    assert 2.7 <= result["startup_duration_s"] <= 2.81
    assert 3.0 <= result["confirmed_active_window_s"] <= 3.051
    assert result["command_duration_s"] >= 5.7
    assert result["actual_engaged_duration_s"] == 3.0
    assert result["activation_unix_s"] == pytest.approx(
        1000.0 + result["activation_monotonic_s"])
    assert any(name == "drive_walk_activated" for name, _ in events)
    owner = requests[0][1]["command_owner"]
    assert len(owner) == 32
    commands = [body for path, body, _ in requests if path.endswith("/cmd")]
    assert commands and all(body["command_owner"] == owner for body in commands)
    assert commands[0]["vx"] == 0.
    assert all(body["vx"] == 0.08 and body["wz"] == 0.0 for body in commands[1:])
    assert requests[-1][0].endswith("/stop")
    assert "command_owner" not in requests[-1][1]


def test_board_duration_completion_is_not_misclassified_as_transport_loss(monkeypatch):
    def response(t):
        if t < 2.9:
            return _drive_live(t)
        return {"ok": False, "active": False, "error": "no drive session"}

    trial, clock, requests, events = _drive_trial(monkeypatch, response)
    trial.wait_job = lambda *args: {
        "ok": True,
        "ended": "active walk cap 3s reached",
        "active_duration_limit_s": 3.0,
        "active_wall_time_s": 3.0,
    }
    trial.drive_leg("forward")

    assert trial.results[0]["trial_error"] is None
    assert any(name == "drive_server_duration_limit_observed"
               for name, _ in events)


def test_late_independent_stop_is_not_accepted_as_board_duration_cap(monkeypatch):
    # The controller keeps its three-second read-only tail inside the worker,
    # so /drive/cmd can still report active after learned motion has stopped.
    # The terminal wall time must prove the full requested window happened.
    trial, clock, requests, events = _drive_trial(monkeypatch, _drive_live)
    trial.wait_job = lambda *args: {
        "ok": True,
        "ended": "stopped",
        "active_duration_limit_s": 3.0,
        "active_wall_time_s": 2.9,
    }

    with pytest.raises(RuntimeError, match="active-duration evidence"):
        trial.drive_leg("forward")

    assert "active-duration evidence" in trial.results[0]["trial_error"]
    assert any(name == "drive_server_duration_limit_mismatch"
               for name, _ in events)
    assert not any(name == "drive_server_duration_limit_observed"
                   for name, _ in events)


@pytest.mark.parametrize("active_wall_time_s", [3.1001, 3.369])
def test_drive_rejects_controller_active_window_overrun(
        monkeypatch, active_wall_time_s):
    trial, _clock, _requests, events = _drive_trial(monkeypatch, _drive_live)
    trial.wait_job = lambda *args: {
        "ok": True,
        "ended": "active walk cap 3s reached",
        "active_duration_limit_s": 3.0,
        "active_wall_time_s": active_wall_time_s,
    }

    with pytest.raises(RuntimeError, match=r"\[3, 3.1\] seconds"):
        trial.drive_leg("forward")

    assert str(active_wall_time_s) in trial.results[0]["trial_error"]
    mismatches = [detail for name, detail in events
                  if name == "drive_server_duration_limit_mismatch"]
    assert mismatches[0]["accepted_active_duration_range_s"] == [3.0, 3.1]
    assert not any(name == "drive_server_duration_limit_observed"
                   for name, _ in events)


def test_drive_accepts_controller_active_window_at_upper_bound(monkeypatch):
    trial, _clock, _requests, events = _drive_trial(monkeypatch, _drive_live)
    trial.wait_job = lambda *args: {
        "ok": True,
        "ended": "active walk cap 3s reached",
        "active_duration_limit_s": 3.0,
        "active_wall_time_s": 3.1,
    }

    trial.drive_leg("forward")

    assert trial.results[0]["trial_error"] is None
    assert any(name == "drive_server_duration_limit_observed"
               for name, _ in events)


def test_each_drive_session_gets_a_distinct_command_owner():
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = SimpleNamespace(velocity_filter_alpha=None)
    a = trial.drive_start_payload()
    b = trial.drive_start_payload()
    assert a["command_owner"] != b["command_owner"]
    assert trial._drive_command_owner == b["command_owner"]


@pytest.mark.parametrize("failure", ["inactive", "stopping", "countercommand", "stalled"])
def test_drive_stops_early_when_live_control_ends_or_changes(monkeypatch, failure):
    def response(t):
        if t < 0.3:
            return _drive_live(t)
        if failure == "inactive":
            return {"ok": True, "active": False}
        if failure == "stopping":
            return _drive_live(t, stopping="heartbeat_timeout")
        if failure == "countercommand":
            return _drive_live(t, vx=0.0)
        return _drive_live(0.3)
    trial, clock, requests, events = _drive_trial(monkeypatch, response)
    with pytest.raises(RuntimeError, match="ended|stopped|changed|advancing"):
        trial.drive_leg("forward")
    assert clock.now < 1.1
    assert requests[-1][0].endswith("/stop")
    assert any(name == "drive_duration" for name, _ in events)
    assert trial.results[0]["trial_error"]


@pytest.mark.parametrize("advancing", [True, False])
def test_delayed_drive_reply_is_checked_for_current_progress(monkeypatch, advancing):
    calls = 0
    def response(t):
        nonlocal calls
        calls += 1
        if calls == 2:
            clock.sleep(.7)  # Longer than the unchanged 0.6 s progress limit.
        return _drive_live(clock.now if advancing else .1)
    trial, clock, requests, events = _drive_trial(monkeypatch, response)

    if advancing:
        trial.drive_leg("forward")
        assert trial.results[0]["trial_error"] is None
        assert trial.results[0]["actual_engaged_duration_s"] == 3.
        assert calls > 2
    else:
        with pytest.raises(RuntimeError, match="drive live progress stopped advancing"):
            trial.drive_leg("forward")
        assert clock.now == pytest.approx(.8)
        assert calls == 2
    assert requests[0][1]["active_duration_s"] == 3.
    assert requests[-1][0] == "/api/rl/drive/stop"


def test_drive_startup_has_a_separate_bound_and_stops(monkeypatch):
    trial, clock, requests, events = _drive_trial(
        monkeypatch, lambda t: _drive_live(t, arming=True))
    with pytest.raises(RuntimeError, match="engage within 8 seconds"):
        trial.drive_leg("forward")
    assert 8.0 <= clock.now <= 8.051
    assert requests[-1][0].endswith("/stop")
    duration = next(detail for name, detail in events if name == "drive_duration")
    assert duration["activation_unix_s"] is None
    assert duration["confirmed_active_window_s"] == 0.0


def test_drive_camera_must_remain_live_before_another_command(monkeypatch):
    trial, clock, requests, events = _drive_trial(monkeypatch, _drive_live)
    checks = 0
    def assert_live():
        nonlocal checks
        checks += 1
        if checks > 1:
            raise RuntimeError("camera became stale")
    trial.recorder.assert_live = assert_live
    with pytest.raises(RuntimeError, match="camera became stale"):
        trial.drive_leg("forward")
    assert len([r for r in requests if r[0].endswith("/cmd")]) == 1
    assert requests[-1][0].endswith("/stop")


@pytest.mark.parametrize("course", [False, True])
def test_active_drive_reuses_command_live_without_extra_feedback(monkeypatch, course):
    trial, clock, requests, events = _drive_trial(monkeypatch, _drive_live)
    trial.args.course_segment_s = 0.1
    trial.args.duration_s = 0.1
    camera_checks, health_checks = [], []
    trial.recorder.assert_live = lambda: camera_checks.append(clock.now)
    trial.three_fresh_health_samples = lambda **kw: health_checks.append(kw)
    def no_feedback():
        pytest.fail("active drive must not add a separate feedback transaction")
    trial.sample = no_feedback

    if course:
        trial.direction_course()
    else:
        trial.drive_leg("forward")

    commands = [row for row in requests if row[0].endswith("/cmd")]
    live_events = [detail for name, detail in events if name == "drive_live"]
    assert len(camera_checks) == len(commands) == len(live_events)
    assert live_events == [(_drive_waiting(stamp) if body["vx"] == body["vy"] == 0.
                           else _drive_live(stamp))["live"] for _, body, stamp in commands]
    assert health_checks == [{"require_armed": True}]
    assert all(path != "/api/feedback" for path, _, _ in requests)
    if course:
        assert sum(segment["command_samples"]
                   for segment in trial.results[0]["segments"]) == len(commands)
    else:
        assert trial.results[0]["command_samples"] == len(commands)
        assert trial.results[0]["transport"] == "drive_combined_snapshot"


def test_course_camera_must_remain_live_before_another_command(monkeypatch):
    trial, clock, requests, events = _drive_trial(monkeypatch, _drive_live)
    trial.args.course_segment_s = 0.1
    checks = 0
    def assert_live():
        nonlocal checks
        checks += 1
        if checks > 1:
            raise RuntimeError("camera became stale")
    trial.recorder.assert_live = assert_live
    with pytest.raises(RuntimeError, match="camera became stale"):
        trial.direction_course()
    assert len([r for r in requests if r[0].endswith("/cmd")]) == 1
    assert requests[-1][0].endswith("/stop")



@pytest.mark.parametrize("succeeded", [False, True])
def test_drive_stop_receipt_preserves_success_or_failure_without_polling(succeeded):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.wait_job = lambda *_: pytest.fail("completed stop needs no polling")
    result = {"ok": succeeded, "ended": "stopped" if succeeded else "overcurrent"}
    assert trial.drive_stop_result(
        {"ok": True, "active": False, "result": result}, "drive", 20.0) is result


@pytest.mark.parametrize("stop", [
    None, {}, {"ok": True},
    {"ok": True, "active": True, "result": {"ok": True}},
    {"ok": True, "active": None, "result": {"ok": True}},
    {"ok": True, "result": {"ok": True}},
    {"ok": False, "active": False, "result": {"ok": True}},
    {"ok": True, "active": False, "result": None},
    {"ok": True, "active": False, "result": []},
    {"ok": True, "active": False, "result": {}},
    {"ok": True, "active": False, "result": {"ok": "true"}},
])
def test_unconfirmed_drive_stop_still_waits_for_terminal_result(stop):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    waits = []
    result = {"ok": True}
    def wait_job(label, timeout_s):
        waits.append((label, timeout_s))
        return result
    trial.wait_job = wait_job
    assert trial.drive_stop_result(stop, "course", 20.0) is result
    assert waits == [("course", 20.0)]


def test_early_terminal_result_and_logs_preserved_before_original_error(monkeypatch):
    trial, clock, requests, events = _drive_trial(
        monkeypatch, lambda t: {"ok": False, "active": False, "error": "owner refused"})
    request = trial.request
    def terminal_request(path, body):
        reply = request(path, body)
        if path.endswith("/stop"):
            return {"ok": True, "active": False,
                    "result": {"ok": False, "error": "controller fault", "log": "rl_drive_x.csv"}}
        return reply
    trial.request = terminal_request
    def no_wait(*args):
        pytest.fail("terminal stop receipt should avoid another wait")
    trial.wait_job = no_wait
    trial.pull_policy_logs = lambda *args: ["robot_rl_drive_x.csv"]
    with pytest.raises(RuntimeError, match="owner refused"):
        trial.drive_leg("forward")
    assert trial.results[0]["result"]["error"] == "controller fault"
    assert trial.results[0]["robot_logs"] == ["robot_rl_drive_x.csv"]
    assert "owner refused" in trial.results[0]["trial_error"]


def test_original_drive_error_survives_missing_stop_terminal_and_logs(monkeypatch):
    trial, clock, requests, events = _drive_trial(
        monkeypatch, lambda t: {"ok": False, "active": False, "error": "original refusal"})
    request = trial.request
    def disconnected_stop(path, body):
        if path.endswith("/stop"):
            raise RuntimeError("stop unavailable")
        return request(path, body)
    def fail(*args):
        raise RuntimeError("artifacts unavailable")
    trial.request = disconnected_stop
    trial.wait_job = fail
    trial.pull_policy_logs = fail
    with pytest.raises(RuntimeError, match="original refusal"):
        trial.drive_leg("forward")
    assert "original refusal" in trial.results[0]["trial_error"]
    assert trial.results[0]["robot_logs"] == []
    assert trial.results[0]["result"]["ok"] is False


@pytest.mark.parametrize("during_stop", ["healthy", "stale_camera", "hot", "new_tracking_fault"])
def test_latched_workspace_fault_allows_only_supervised_stop_recovery(
        tmp_path, monkeypatch, during_stop):
    from rl_move.scripts.workspace_guard import WorkspaceTrackingFault
    trial, clock, requests, events = _drive_trial(monkeypatch, _drive_live)
    trial.args = _job_args(None, velocity_filter_alpha=.3)
    trial.started, trial.base = 0., "http://offline.invalid"
    trial.motion_started, trial.completed = True, False
    trial.telemetry_file = io.StringIO()
    trial.telemetry = csv.writer(trial.telemetry_file)
    fault = WorkspaceTrackingFault("three distinct rejected workspace frames")
    other_fault = WorkspaceTrackingFault("different tracking fault")
    primary = walk_trial.HttpFrameRecorder(tmp_path / "close.mp4", tmp_path / "close.csv", "offline")
    wide = walk_trial.HttpFrameRecorder(tmp_path / "wide.mp4", tmp_path / "wide.csv", "offline")
    primary.latest_frame_unix_s = wide.latest_frame_unix_s = clock.time()
    primary_live = primary.assert_live
    primary.assert_live = lambda: (primary_live(), wide.assert_live())
    trial.recorder = primary  # Match the real wrapper's composed camera checks.
    trial.sample = lambda *a: walk_trial.Trial.sample(trial, *a)
    trial.wait_job = lambda *a, **kw: walk_trial.Trial.wait_job(trial, *a, **kw)
    terminal = {"ok": True, "ended": "stopped", "log": "rl_drive_stopped.csv"}
    request = trial.request
    polls, feedback, emergency = [], [], []

    def stopped_request(path, body=None):
        if path == "/api/calibrate":
            polls.append(clock.now)
            primary.latest_frame_unix_s = wide.latest_frame_unix_s = clock.time()
            if len(polls) == 2:
                if during_stop == "stale_camera":
                    wide.latest_frame_unix_s -= 3.
                elif during_stop == "new_tracking_fault":
                    wide.frame_observer_error = other_fault
            return {"running": len(polls) < 4,
                    "result": terminal if len(polls) == 4 else None}
        if path == "/api/feedback":
            feedback.append(clock.now)
            sample = _complete_job_feedback(clock.time())
            if during_stop == "hot":
                sample["joints"][0]["temp_c"] = 60.
            return sample
        if path == "/api/demo/stop":
            return {"ok": True, "robot": {"demo": {"running": False}}}
        reply = request(path, body)
        if path == "/api/rl/drive/cmd":
            wide.frame_observer_error = fault
        if path == "/api/rl/drive/stop":
            return {"ok": True, "active": True}  # Stop accepted, worker not terminal yet.
        return reply

    trial.request = stopped_request
    trial.pull_policy_logs = lambda *a: ["robot_rl_drive_stopped.csv"]
    monkeypatch.setattr(walk_trial, "_request", lambda base, path, **kw:
                        emergency.append((path, kw.get("text_body"))))
    with pytest.raises(WorkspaceTrackingFault) as caught:
        trial.drive_leg("forward")
    assert caught.value is fault  # Native completion never changes the failed trial.
    assert not trial.completed
    assert trial.results[0]["trial_error"] == str(fault)
    assert trial.results[0]["robot_logs"] == ["robot_rl_drive_stopped.csv"]
    assert len([r for r in requests if r[0].endswith("/drive/stop")]) == 1
    if during_stop == "healthy":
        assert len(polls) == len(feedback) == 4
        assert trial.results[0]["result"] == terminal
        assert emergency == []
    elif during_stop == "hot":
        assert len(polls) == len(feedback) == 3  # Same joint, three fresh scans.
        assert emergency == [("/cmd", "X")]
    else:
        assert len(polls) == 2 and len(feedback) == 1
        assert emergency == []  # Existing verified stop retains support.
    wide.latest_frame_unix_s = clock.time()
    with pytest.raises(WorkspaceTrackingFault) as still_latched:
        primary.assert_live()
    assert still_latched.value is (other_fault if during_stop == "new_tracking_fault" else fault)


@pytest.mark.parametrize("hard", [False, True])
def test_completed_drive_duration_survives_monitor_failure_without_accepting_trial(
        monkeypatch, hard):
    trial, _, requests, _ = _drive_trial(monkeypatch, _drive_live)
    request = trial.request
    terminal_seen = False
    result = {"ok": True, "ended": "active walk cap 3s reached",
              "active_duration_limit_s": 3.0, "active_wall_time_s": 3.015}
    issue = (walk_trial.ConfirmedHealthTrip("hot motor") if hard else
             RuntimeError("camera tracking lost"))

    def terminal_request(path, body=None):
        nonlocal terminal_seen
        if path == "/api/calibrate":
            terminal_seen = True
            return {"running": False, "result": result}
        return request(path, body)

    def sample():
        if terminal_seen:
            raise issue

    trial.request, trial.sample = terminal_request, sample
    trial.wait_job = lambda *args: walk_trial.Trial.wait_job(trial, *args)
    with pytest.raises(type(issue)) as caught:
        trial.drive_leg("forward")
    assert caught.value is issue
    assert trial.results[0]["result"] == result
    assert trial.results[0]["actual_engaged_duration_s"] == 3.015
    assert trial.results[0]["trial_error"] == str(issue)
    assert requests[-1][0] == "/api/rl/drive/stop"


def test_summary_exposes_actual_engaged_duration(tmp_path):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.output_dir = tmp_path
    trial.completed = True
    trial.results = [{"actual_engaged_duration_s": 3.05}]
    trial.args = SimpleNamespace(
        phases=["forward"], speed_m_s=0.08, duration_s=3.0,
        course_segment_s=2.0, joystick_response=False,
    )
    trial.request = lambda _path: {"ok": True, "walk": _walk_meta(74)}

    trial.write_summary()

    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["actual_engaged_duration_s"] == pytest.approx(3.05)


@pytest.mark.parametrize("header", ["X-Frame-Captured-Unix", "X-Capture-Unix-S"])
@pytest.mark.parametrize("capture", [None, "nan", "97.0", "101.0"])
def test_http_camera_requires_fresh_source_capture_time(tmp_path, monkeypatch, capture, header):
    trial = walk_trial

    class _Response:
        headers = {} if capture is None else {header: capture}
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return None
        def read(self):
            return b"unused because timestamp is rejected first"

    monkeypatch.setattr(trial.time, "time", lambda: 100.0)
    monkeypatch.setattr(trial.urllib.request, "urlopen", lambda *a, **k: _Response())
    recorder = trial.HttpFrameRecorder(tmp_path / "out.mp4", tmp_path / "ts.csv", "http://fake/frame.jpg")
    with pytest.raises(RuntimeError, match="capture timestamp|lacks X-Frame"):
        recorder._read_frame()


@pytest.mark.parametrize("header", ["X-Frame-Captured-Unix", "X-Capture-Unix-S"])
def test_http_camera_preserves_capture_time_instead_of_receipt(tmp_path, monkeypatch, header):
    trial = walk_trial

    class _Response:
        headers = {header: "99.5", "X-Frame-Sequence": "32", "X-Frame-Age-Seconds": "0.5"}
        def __enter__(self):
            return self
        def __exit__(self, *_):
            return None
        def read(self):
            return b"jpeg"

    monkeypatch.setattr(trial.time, "time", lambda: 100.0)
    monkeypatch.setattr(trial.urllib.request, "urlopen", lambda *a, **k: _Response())
    frame = walk_trial.np.zeros((2, 2, 3), dtype=walk_trial.np.uint8)
    monkeypatch.setattr(trial.cv2, "imdecode", lambda *a: frame)
    recorder = trial.HttpFrameRecorder(tmp_path / "out.mp4", tmp_path / "ts.csv", "http://fake/frame.jpg")
    _, captured = recorder._read_frame()
    assert captured == 99.5
    assert recorder.source_headers == _Response.headers


def test_http_camera_rejects_conflicting_source_timestamps(tmp_path, monkeypatch):
    class Response:
        headers = {"X-Frame-Captured-Unix": "99.5", "X-Capture-Unix-S": "99.8"}

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self):
            return b"unused"

    monkeypatch.setattr(walk_trial.urllib.request, "urlopen", lambda *a, **k: Response())
    recorder = walk_trial.HttpFrameRecorder(
        tmp_path / "out.mp4", tmp_path / "ts.csv", "http://fake/frame.jpg")
    with pytest.raises(RuntimeError, match="capture timestamp headers disagree"):
        recorder._read_frame()


@pytest.mark.parametrize("output_fps", [10., 30.])
def test_frame_observer_gets_each_publication_and_fault_does_not_stop_recording(
        tmp_path, monkeypatch, output_fps):
    recorder = walk_trial.HttpFrameRecorder(
        tmp_path / "out.mp4", tmp_path / "ts.csv", "http://fake/frame.jpg",
        output_fps=output_fps)
    clock = _TrialClock()
    monkeypatch.setattr(walk_trial.time, "time", clock.time)
    monkeypatch.setattr(walk_trial.time, "monotonic", clock.monotonic)
    read_count, observed, written = 0, [], []
    issue = RuntimeError("confirmed workspace loss")

    def observer(frame, captured, received):
        observed.append((captured, received))
        frame[:] = 255  # Observer cannot change the source or recorded image.
        if len(observed) == 2:
            raise issue

    def read_frame():
        nonlocal read_count
        read_count += 1
        if read_count == 2:
            recorder.observe_frames(observer)
        if read_count == 4:
            recorder.stop_event.set()
        recorder.source_headers = {"X-Frame-Sequence": str(read_count),
                                   "X-Frame-Timestamp-Source": "callback_receipt"}
        clock.sleep(.11)
        return walk_trial.np.zeros((2, 2, 3), dtype=walk_trial.np.uint8), clock.time() - .02

    writer = SimpleNamespace(isOpened=lambda: True, release=lambda: None,
                             write=lambda frame: written.append(frame.copy()))
    requested_rates = []
    def video_writer(_path, _codec, fps, _size):
        requested_rates.append(fps)
        return writer
    monkeypatch.setattr(walk_trial.cv2, "VideoWriter", video_writer)
    recorder._read_frame = read_frame
    recorder._run()

    assert recorder.error is None and recorder.frames == len(written) == 3
    assert len(observed) == 2 and all(r - c == pytest.approx(.02) for c, r in observed)
    assert all(not frame.any() for frame in written)
    assert not recorder.snapshot()[0].any()
    with pytest.raises(RuntimeError) as caught:
        recorder.assert_live()
    assert caught.value is issue
    with pytest.raises(RuntimeError, match="already installed"):
        recorder.observe_frames(observer)
    timestamps = list(csv.DictReader(recorder.timestamps.open()))
    assert len(timestamps) == 3
    assert requested_rates == [output_fps]
    assert [json.loads(row["http_headers_json"])["X-Frame-Sequence"]
            for row in timestamps] == ["2", "3", "4"]
    assert all(float(row["output_fps"]) == output_fps for row in timestamps)
    assert all(float(row["unix_s"]) - float(row["capture_unix_s"]) == pytest.approx(.02)
               for row in timestamps)


@pytest.mark.parametrize("fps", [0, -1, float("nan"), float("inf"), 61])
def test_http_recording_refuses_invalid_rate_without_starting(tmp_path, fps):
    with pytest.raises(ValueError, match="output_fps"):
        walk_trial.HttpFrameRecorder(tmp_path / "out.mp4", tmp_path / "ts.csv",
                                     "http://fake/frame.jpg", output_fps=fps)


def test_frame_observer_installation_requires_a_live_seed(tmp_path):
    recorder = walk_trial.HttpFrameRecorder(
        tmp_path / "out.mp4", tmp_path / "ts.csv", "http://fake/frame.jpg")
    with pytest.raises(RuntimeError, match="start the recorder"):
        recorder.observe_frames(lambda *_: None)


@pytest.mark.parametrize("failure", ["stale", "nonfinite", "camera_error", "stopped"])
def test_frame_observer_cannot_seed_from_an_old_or_failed_publication(
        tmp_path, monkeypatch, failure):
    recorder = walk_trial.HttpFrameRecorder(
        tmp_path / "out.mp4", tmp_path / "ts.csv", "http://fake/frame.jpg")
    monkeypatch.setattr(walk_trial.time, "time", lambda: 100.)
    frame = walk_trial.np.zeros((2, 2, 3), dtype=walk_trial.np.uint8)
    recorder._publish_frame(frame, 99.5, 99.6)
    if failure == "stale":
        recorder.latest_frame_unix_s = recorder.latest_received_unix_s = 97.
    elif failure == "nonfinite":
        recorder.latest_received_unix_s = float("nan")
    elif failure == "camera_error":
        recorder.error = "JPEG endpoint failed"
    else:
        recorder.stop_event.set()
    with pytest.raises(RuntimeError, match="fresh|failed or stopped"):
        recorder.observe_frames(lambda *_: pytest.fail("invalid seed must not reach tracker"))
    assert recorder.frame_observer is None


@pytest.mark.parametrize("recorded_end", [False, True])
def test_communication_same_part_uses_both_exact_bounds_without_full_session_copy(tmp_path, monkeypatch, recorded_end):
    trial = _communication_trial(tmp_path)
    trial.communication_capture["markers"]["run_begin"] = {"marker_id": "begin+1"}
    original_end = {"ok": True, "marker_id": "end/1"}
    if recorded_end:
        trial.communication_capture["markers"]["run_end"] = original_end
    marks = []
    path = "/logs/current.jsonl"
    def request(url, body=None):
        if body:
            marks.append(body)
            return {"ok": True, "marker_id": "end/1"}
        marker = "begin+1" if "begin%2B1" in url else "end/1"
        return {"paths": [path], "marker_ack": {"marker_id": marker, "path": path, "paths": [path]}}
    trial.request = request
    opened = []
    def open_log(url, timeout):
        opened.append(url)
        return io.BytesIO(b"bounded-source-evidence\n")
    monkeypatch.setattr(walk_trial.urllib.request, "build_opener", lambda *_: SimpleNamespace(open=open_log))
    trial.collect_communication_capture()
    assert opened == ["http://fake-robot/api/logs/current.jsonl?from_marker=begin%2B1&through_marker=end%2F1"]
    assert trial.communication_capture["range"]["source_paths"] == [path]
    assert trial.communication_capture["downloads"][0]["bytes"] == len(b"bounded-source-evidence\n")
    assert trial.communication_capture["errors"] == []
    assert len(marks) == (0 if recorded_end else 1)
    if recorded_end:
        assert trial.communication_capture["markers"]["run_end"] is original_end


def test_invalid_recorded_end_is_not_replaced_with_later_marker(tmp_path):
    trial = _communication_trial(tmp_path)
    trial.communication_capture["markers"]["run_end"] = {}
    trial.communication_capture["start"] = {"path": "/logs/original.jsonl"}
    trial.request = lambda *_a, **_kw: pytest.fail("invalid recorded end must not be replaced")
    trial.collect_communication_capture()
    assert "run_end marker missing; source logs retained" in trial.communication_capture["errors"][0]
    assert trial.communication_capture["start"]["path"] == "/logs/original.jsonl"
    assert trial.communication_capture["artifacts"] == []


def _observe_trial(tmp_path, monkeypatch, *, hold_s=0., terminal_at=1., fault_at=None,
                   camera_failure_at=None, initially_running=True):
    clock = _TrialClock()
    monkeypatch.setattr(walk_trial.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(walk_trial.time, "time", clock.time)
    monkeypatch.setattr(walk_trial.time, "sleep", clock.sleep)
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.args = _job_args("observe", observe_hold_s=hold_s, job_timeout_s=5.)
    trial.output_dir, trial.base = tmp_path, "http://offline.invalid"
    trial.motion_started, trial.completed = False, False
    trial.results = []
    calls, events = [], []
    def camera():
        if camera_failure_at is not None and clock.now >= camera_failure_at:
            raise RuntimeError("camera failed while holding")
    trial.recorder = SimpleNamespace(assert_live=camera)
    trial.event = lambda name, detail="": events.append((name, detail))
    def request(path, body=None):
        calls.append((path, body))
        assert body is None, "observer does not request motion"
        if path == "/api/robot":
            return {"armed": True, "demo": {"name": "qualified_stand", "status": "done",
                    "running": initially_running and clock.now < terminal_at}}
        if path == "/api/calibrate":
            return {"result": {"ok": True}}
        assert path == "/api/feedback"
        feedback = _complete_job_feedback(clock.time())
        if fault_at is not None and clock.now >= fault_at:
            feedback["joints"][0]["cur_a"] = 2.5
        return feedback
    trial.request = request
    monkeypatch.setattr(walk_trial, "_request", lambda base, path, **kwargs:
                        calls.append((path, kwargs.get("text_body"))))
    return trial, clock, calls, events


def test_observer_confirms_hard_fault_while_armed_idle_and_sends_x(tmp_path, monkeypatch, capsys):
    trial, clock, calls, _ = _observe_trial(tmp_path, monkeypatch,
        initially_running=False, fault_at=0.)
    with pytest.raises(walk_trial.ConfirmedHealthTrip, match="overcurrent"):
        trial.single_job()
    assert not trial.motion_started and not trial.completed
    output = capsys.readouterr().out
    assert "MONITOR_WAITING_FOR_HEALTH" in output and "MONITOR_READY" not in output
    assert clock.now == pytest.approx(.4)  # three distinct source times, not duplicate reads
    assert [item for item in calls if item[1] is not None] == [("/cmd", "X")]


def test_observer_hard_fault_in_post_terminal_hold_sends_x(tmp_path, monkeypatch):
    trial, _, calls, events = _observe_trial(tmp_path, monkeypatch,
        hold_s=3., fault_at=1.4)
    with pytest.raises(walk_trial.ConfirmedHealthTrip, match="overcurrent"):
        trial.single_job()
    assert any(name == "hold_observation_started" for name, _ in events)
    assert [item for item in calls if item[1] is not None] == [("/cmd", "X")]
    assert not trial.completed


def test_observer_camera_failure_preserves_healthy_stationary_hold(tmp_path, monkeypatch):
    trial, _, calls, events = _observe_trial(tmp_path, monkeypatch,
        hold_s=3., camera_failure_at=1.4)
    with pytest.raises(RuntimeError, match="camera failed"):
        trial.single_job()
    assert all(body is None for _, body in calls)
    assert not trial.motion_started and not trial.completed
    assert any(name == "failure_pause_holding_stationary_pose" for name, _ in events)


@pytest.mark.parametrize("hold_s", [0., 2.])
def test_observer_terminal_has_only_explicit_additional_hold_budget(tmp_path, monkeypatch, hold_s):
    trial, clock, calls, events = _observe_trial(tmp_path, monkeypatch,
        hold_s=hold_s, terminal_at=4.7)
    trial.single_job()
    assert trial.completed and not trial.motion_started
    assert clock.now == pytest.approx(4.8 + hold_s)
    assert sum(path == "/api/calibrate" for path, _ in calls) == 1
    assert all(body is None for _, body in calls)
    if hold_s:
        hold = trial.results[-1]["hold_observation"]
        assert hold["observed_s"] == pytest.approx(hold_s)
        assert hold["armed"] and not hold["motion_requested"]
    else:
        assert "hold_observation" not in trial.results[-1]
        assert not any(name == "hold_observation_started" for name, _ in events)


def test_post_terminal_hold_budget_never_extends_active_job_timeout(tmp_path, monkeypatch):
    trial, clock, _, events = _observe_trial(tmp_path, monkeypatch,
        hold_s=30., terminal_at=20.)
    stops = []
    trial.stop_monitored_job = stops.append
    with pytest.raises(RuntimeError, match="bounded job monitor timed out"):
        trial.single_job()
    assert clock.now == pytest.approx(5.) and len(stops) == 1
    assert not any(name == "hold_observation_started" for name, _ in events)


@pytest.mark.parametrize("job,hold_s", [("walk", 30.), ("observe", -1.),
                                       ("observe", 121.), ("observe", float("nan"))])
def test_hold_observation_option_requires_explicit_bounded_observer(job, hold_s):
    with pytest.raises(ValueError, match="observe-hold-s"):
        walk_trial.single_job_request(_job_args(job, observe_hold_s=hold_s))


def test_observer_reports_lost_armed_hold_without_rearming(tmp_path, monkeypatch):
    trial, clock, calls, _ = _observe_trial(tmp_path, monkeypatch, hold_s=3.)
    request = trial.request
    def lost_torque(path, body=None):
        result = request(path, body)
        if path == "/api/robot" and clock.now >= 1.4:
            result["armed"] = False
        return result
    trial.request = lost_torque
    with pytest.raises(RuntimeError, match="lost armed hold"):
        trial.single_job()
    assert all(body is None for _, body in calls) and not trial.completed


@pytest.mark.parametrize("issue_kind", ["software", "health_lost", "hard_fault"])
def test_pose_stop_keeps_unverified_motion_distinct_from_stationary_hold(monkeypatch, issue_kind):
    trial = walk_trial.Trial.__new__(walk_trial.Trial)
    trial.base = "http://example.invalid"
    trial.motion_started = True
    requests, events = [], []
    proof = {"source": "mcu_acknowledged_commands", "revision": 8,
             "goal_counts": [2048] * 18}
    reply = {"ok": False, "worker_stopped": True, "motion_state": "unverified",
             "last_goal_preserved": True, "held_goal": proof, "torque_command_state": "on",
             "robot": {"demo": {"running": False}}}
    trial.request = lambda path, body=None: requests.append(path) or reply
    trial.event = lambda *args: events.append(args)
    monkeypatch.setattr(walk_trial, "_request", lambda base, path, **kw:
                        requests.append((path, kw.get("text_body"))))
    issue = {"software": RuntimeError("recording failed"),
             "health_lost": walk_trial.TelemetryLost("no fresh health"),
             "hard_fault": walk_trial.ConfirmedHealthTrip("hot motor")}[issue_kind]
    result = trial.stop_monitored_job(issue)
    if trial.motion_started:  # the phase wrapper catches the same exception
        trial.stop_monitored_job(issue)
    assert not trial.motion_started and len(events) == 1
    assert not any(name == "failure_pause_holding_stationary_pose" for name, _ in events)
    if issue_kind == "software":
        assert requests == ["/api/demo/stop"]
        assert result["motion_state"] == "unverified" and result["worker_stopped"]
        assert result["stop_response"]["held_goal"] == proof
        assert events[0][0] == "failure_pause_retained_goal_motion_unverified"
        assert events[0][1]["stop_response"]["last_goal_preserved"]
    else:
        assert requests[-1] == ("/cmd", "X")
        assert result["event"] == "EMERGENCY_STOP"
