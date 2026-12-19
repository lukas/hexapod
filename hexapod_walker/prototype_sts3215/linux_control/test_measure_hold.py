"""Static measurement arms safely and retains existing support targets."""
from types import SimpleNamespace
import threading
import time

import numpy as np
import pytest

from api.measure import MeasureApi
import api.measure as measure
import rl_policy


def _run(monkeypatch, *, loaded=False, stale=False, fail_write=False,
         sample_fault="", armed=False, completed=True, profile=False,
         profile_fault="", profile_args=None, idle=True):
    events, writes, enables = [], [], []
    measured = np.radians([0., 10., 80.] * 6)
    loaded_goal = np.radians([0., 12., 82.] * 6)
    from motor_setup.feetech_bus import robot_pose_to_raw_degrees, raw_degree_to_count
    trims = [0.125, -0.25, 0.375] * 6 if profile else [0.] * 18
    held_counts = [raw_degree_to_count(j, q) for j, q in enumerate(
        robot_pose_to_raw_degrees(np.degrees(loaded_goal), trims))]
    # Obtain the exact inverse through the authoritative bus conversion.
    from motor_setup.feetech_bus import count_to_deg, raw_positions_to_robot_degrees
    held_degrees = raw_positions_to_robot_degrees(
        {j: count_to_deg(j, q) for j, q in enumerate(held_counts)}, trims)
    proof = {"source": "mcu_acknowledged_commands", "revision": 5,
             "goal_deg": [held_degrees[j] for j in range(18)], "goal_counts": held_counts}

    class Bus:
        def write_all(self, q, *, speed, acc):
            events.append("write")
            if fail_write:
                raise RuntimeError("hold write rejected")
            assert (speed, acc) == ((600, 40) if profile else (250, 30))
            writes.append(np.asarray(q).copy())
            if profile:
                actual = [raw_degree_to_count(j, v) for j, v in enumerate(
                    robot_pose_to_raw_degrees(q, self.trims))]
                assert actual == held_counts
                if profile_fault == "partial_write":
                    raise RuntimeError("profile write ACK lost after partial send")
                if profile_fault != "missing_ack":
                    proof["revision"] += 1
                if profile_fault == "post_mismatch":
                    proof["goal_counts"] = [q + 1 for q in held_counts]
        def acknowledged_hold(self):
            if profile_fault == "expired": return None
            out = dict(proof) if loaded else None
            if out and profile_fault == "malformed": out["revision"] = True
            if out and profile_fault == "wrong_frame": out["goal_deg"] = [0.] * 18
            return out

    class Estimator:
        def __init__(self, bus, cfg):
            self.samples = 0
        def set_commanded(self, q):
            events.append("commanded")
        def update(self, *, want_full_feedback):
            assert want_full_feedback
            self.samples += 1
            events.append("sample")
            complete = not stale
            if profile and profile_fault == "changed_during_read": proof["revision"] += 1
            return SimpleNamespace(
                timestamp=time.monotonic(), joint_position=measured.copy(),
                bus_ok=not (sample_fault == "bus" and self.samples > 1), imu_ok=True,
                servo_current=np.full(18, .1), servo_load=np.full(18, 5.),
                servo_temperature=np.full(18, 29.),
                timing={"source": "read_snapshot",
                        "pos_age_ms": 2000. if (profile_fault == "stale_age" or
                            (sample_fault == "age" and self.samples > 1)) else 1.,
                        "imu_age_ms": float("nan") if sample_fault == "imu_nan" and self.samples > 1 else 1.,
                        "snapshot_seq": 1 if sample_fault == "sequence" else self.samples,
                        "feedback_sample_seq": self.samples,
                        "feedback_sample_fresh": True, "full_feedback": complete,
                        "full_feedback_complete": complete,
                        "full_feedback_count": 18 if complete else 0,
                        "full_feedback_ids": list(range(18)) if complete else []})

    class ImmediateThread:
        def __init__(self, target, daemon): self.target = target
        def start(self): self.target()
        def is_alive(self): return False

    def torque(on):
        events.append("enable")
        enables.append(on)
        # Servo registers initially contain a stale target. The fresh hold
        # must have replaced it before the first TorqueEnable command.
        assert writes
        np.testing.assert_allclose(writes[-1], np.degrees(measured))

    def old_hold():
        raise AssertionError("measurement used the retired post-enable hold path")

    api = MeasureApi()
    api.drive = SimpleNamespace(
        bus=Bus(), dry_run=False, armed=armed, mode="idle" if idle else "walk", status="",
        _lock=threading.Lock(), gait=SimpleNamespace(stop=lambda: events.append("gait_stop")),
        _torque_all=torque, _hold_here=old_hold)
    api.drive.bus.trims = trims
    api._lock = threading.Lock()
    api._demo_abort = threading.Event()
    api._demo_gen = 0
    api._demo_thread = None
    api.MEAS_MAX_HOLD_S = 120.
    api._set_activity = lambda *args: None
    api._bus_hot_begin = lambda: events.append("hot_begin")
    api._bus_hot_end = lambda: events.append("hot_end")
    api.rl_feedback = lambda: events.append("feedback") or {"ok": True}
    def telemetry(stamp, seconds, *, sample_feedback):
        assert seconds == 5.
        sample_feedback()
        sample_feedback()
        return {"bus_a_mean": .1, "samples": 2, "completed": completed,
                "elapsed_s": 5. if completed else .1,
                "stop_reason": "duration" if completed else "tilt_alert"}
    api._meas_telemetry = telemetry
    api._meas_finalize = lambda rec: {"ok": True, "record": rec}
    monkeypatch.setattr(rl_policy, "RobotStateEstimator", Estimator)
    monkeypatch.setattr(rl_policy, "load_config", lambda: {})
    monkeypatch.setattr(measure.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(measure.time, "sleep", lambda seconds: None)
    kwargs = {}
    if profile:
        kwargs = dict(entry="armed_current_hold", profile_speed=600, profile_acc=40,
                      expected_goal_counts=list(held_counts))
        kwargs.update(profile_args or {})
    response = api.measure_hold(duration_s=5., **kwargs)
    return api, response, events, writes, enables, proof


@pytest.mark.parametrize("armed", [False, True])
def test_unverified_hold_preloads_measured_targets_before_enabling(monkeypatch, armed):
    api, response, events, writes, enables, _ = _run(monkeypatch, armed=armed)
    assert response["ok"] and api._cal_result["ok"], api._cal_result
    assert events.index("sample") < events.index("write") < events.index("enable")
    assert enables == [True] and len(writes) == 1
    assert events.count("sample") == 3  # arm plus two real measurement acquisitions
    assert events[-5:] == ["sample", "feedback", "sample", "feedback", "hot_end"]
    assert api._cal_result["record"]["initial_hold"]["source"] == "measured_preload"
    assert api.drive.armed and api.drive.mode == "idle"


def test_loaded_measurement_preserves_acknowledged_support_without_writes(monkeypatch):
    api, _, events, writes, enables, proof = _run(monkeypatch, loaded=True, armed=True)
    assert api._cal_result["ok"], api._cal_result
    assert writes == [] and enables == []
    assert api._cal_result["record"]["initial_hold"] == proof
    assert events.count("sample") == 3
    assert api.drive.armed


@pytest.mark.parametrize("failure", ["stale", "fail_write"])
def test_failed_measurement_arm_never_enables_stale_goals(monkeypatch, failure):
    api, _, events, writes, enables, _ = _run(monkeypatch, **{failure: True})
    assert not api._cal_result["ok"]
    assert enables == [] and writes == []
    assert "feedback" not in events
    assert not api.drive.armed


@pytest.mark.parametrize("fault", ["bus", "age", "sequence", "imu_nan"])
def test_measurement_acquisition_failure_keeps_loaded_support(monkeypatch, fault):
    api, _, events, writes, enables, _ = _run(
        monkeypatch, loaded=True, armed=True, sample_fault=fault)
    assert not api._cal_result["ok"]
    assert "fresh" in api._cal_result["error"]
    assert writes == [] and enables == []
    assert "feedback" not in events  # an old cache is never recorded as a fresh sample
    assert api.drive.armed and api.drive.mode == "idle"


def test_early_measurement_stop_is_saved_but_not_reported_as_completed(monkeypatch):
    api, _, _, writes, enables, _ = _run(monkeypatch, loaded=True, completed=False)
    assert not api._cal_result["ok"]
    assert api._cal_result["record"]["completed"] is False
    assert api._cal_result["record"]["elapsed_s"] == .1
    assert "tilt_alert" in api._cal_result["error"]
    assert writes == [] and enables == [] and api.drive.armed


@pytest.mark.parametrize("ending", ["duration", "aborted", "tilt_alert", "no_valid_samples"])
def test_telemetry_duration_and_stop_reason_use_sensor_tilt_not_old_body_calibration(tmp_path, monkeypatch, ending):
    class Clock:
        t = 0.
        def monotonic(self): return self.t
        def time(self): return 1000. + self.t
        def sleep(self, seconds): self.t += seconds
    clock = Clock()
    monkeypatch.setattr(measure, "time", clock)
    api = MeasureApi()
    api._demo_abort = threading.Event()
    if ending == "aborted": api._demo_abort.set()
    api._meas_dir = lambda: tmp_path
    api.MEAS_POLL_S = .3
    api.MEAS_TILT_STOP_DEG = 30.
    api.rl_feedback = lambda: {
        "ok": ending != "no_valid_samples", "t_unix": 1000. + clock.t, "live": 18,
        "joints": [{"deg": 10., "cur_a": .1, "temp_c": 29.} for _ in range(18)],
        "roll_deg": 31. if ending == "tilt_alert" else 2., "pitch_deg": -2.,
        "body_roll_deg": 80., "body_pitch_deg": 80., "body_frame_calibrated": True}
    result = api._meas_telemetry("test", 1.)
    assert result["stop_reason"] == ending
    assert result["completed"] is (ending == "duration")
    assert (result["elapsed_s"] >= 1.) is (ending in ("duration", "no_valid_samples"))
    assert result["tilt_alert"] is (ending == "tilt_alert")
    if ending == "tilt_alert":
        assert result["samples"] == 3


@pytest.mark.parametrize("rolls,source,expected", [
    ([2., -130.79, 2., 2.], "fresh", False),
    ([31., 31., 31., 2.], "fresh", True),
    ([31., 31., 2., 31., 31.], "fresh", False),
    ([31., 31., 31., 31.], "duplicate_imu", False),
    ([31., 31., 31., 31.], "stale_imu", False),
    ([31., 31., 31., 31.], "missing_imu", False),
    ([31., 31., 31., 31., 31.], "invalid_between", False),
    ([31., 31., 31., 31., 31.], "failed_between", False),
    ([31.] * 5, "direct_to_imu", True),
    ([31.] * 5, "imu_to_direct", True),
    ([31.] * 5, "alternating_sources", False),
    ([31.] * 4, "backward_imu", False),
])
def test_measurement_tilt_requires_three_fresh_imu_sources(
        tmp_path, monkeypatch, rolls, source, expected):
    class Clock:
        t = 0.
        def monotonic(self): return self.t
        def time(self): return 1000. + self.t
        def sleep(self, seconds): self.t += seconds
    clock = Clock()
    monkeypatch.setattr(measure, "time", clock)
    api = MeasureApi()
    api._demo_abort = threading.Event()
    api._meas_dir = lambda: tmp_path
    api.MEAS_POLL_S, api.MEAS_TILT_STOP_DEG = .3, 30.
    reads = []
    def feedback():
        roll = rolls[len(reads)]
        reads.append(roll)
        fb = dict(ok=True, t_unix=clock.time(), live=0, joints=[],
                  roll_deg=roll, pitch_deg=0., cached=True, busy=True,
                  source="controller_snapshot", imu_t_unix=clock.time())
        if source == "duplicate_imu": fb["imu_t_unix"] = 1000.
        if source == "stale_imu": fb["imu_t_unix"] -= 3.
        if source == "missing_imu": del fb["imu_t_unix"]
        if source == "invalid_between" and len(reads) == 3:
            fb["imu_t_unix"] = float("nan")
        if source == "failed_between" and len(reads) == 3:
            fb["ok"] = False
        if source == "backward_imu":
            fb["imu_t_unix"] = 1000. - .1 * len(reads)
        direct = ((source == "direct_to_imu" and len(reads) <= 2)
                  or (source == "imu_to_direct" and len(reads) > 2)
                  or (source == "alternating_sources" and len(reads) % 2))
        if direct:
            for key in ("cached", "busy", "source", "imu_t_unix"):
                del fb[key]
        return fb
    api.rl_feedback = feedback
    result = api._meas_telemetry("test", len(rolls) * .3 - .01)
    assert result["tilt_alert"] is expected
    expected_reads = 5 if source in ("direct_to_imu", "imu_to_direct") else 3
    assert len(reads) == (expected_reads if expected else len(rolls))
    assert result["max_abs_roll_deg"] == round(max(map(abs, reads)), 1)


def test_armed_idle_after_measurement_only_reads_without_rebasing_targets(monkeypatch):
    import drive_controller as controller
    reads = []
    class OneTick:
        checks = 0
        def is_set(self):
            self.checks += 1
            return self.checks > 1
        def wait(self, seconds): pass
    def forbidden(*args, **kwargs):
        raise AssertionError("idle changed a held target")
    drive = SimpleNamespace(
        mode="idle", armed=True, _lock=threading.Lock(), _stop=OneTick(),
        _loop_ticks=0, _loop_overruns=0, _settle_until=None, _hold_snapshots=0,
        _timed_walk=None,
        _last_pose=[30.] * 18, _write_pose=forbidden, _hold_here=forbidden,
        bus=SimpleNamespace(_telemetry_sink=object(), read_snapshot=lambda: reads.append(True)))
    drive._sample_hold_snapshot = lambda: controller.DriveController._sample_hold_snapshot(drive)
    drive._timed_walk_tick = lambda now: controller.DriveController._timed_walk_tick(drive, now)
    drive._sample_timed_walk_health = lambda now: controller.DriveController._sample_timed_walk_health(drive, now)
    monkeypatch.setattr(controller, "SCRIPTED_SNAPSHOT_WRITES", True)
    monkeypatch.setattr(controller, "HOLD_SNAPSHOT_EVERY", 1)
    controller.DriveController._loop(drive)
    assert reads == [True]
    assert drive._last_pose == [30.] * 18


def test_profile_write_preserves_exact_trimmed_wire_counts_without_torque(monkeypatch):
    api, response, events, writes, enables, proof = _run(
        monkeypatch, profile=True, loaded=True, armed=True)
    assert response["ok"] and api._cal_result["ok"], api._cal_result
    rec = api._cal_result["record"]["profile_comparison"]
    assert rec["before"]["goal_counts"] == rec["after"]["goal_counts"] == proof["goal_counts"]
    assert rec["before"]["revision"] == 5 and rec["after"]["revision"] == 6
    assert rec["acknowledged"] and rec["write_attempted"]
    assert len(writes) == 1 and enables == [] and "gait_stop" not in events
    assert events.index("sample") < events.index("write")
    assert api.drive.armed and api.drive.mode == "idle"


@pytest.mark.parametrize("kwargs", [
    {"armed": False}, {"idle": False}, {"loaded": False},
    {"profile_fault": "expired"}, {"profile_fault": "malformed"},
    {"profile_fault": "wrong_frame"},
    {"profile_args": {"entry": "automatic"}},
    {"profile_args": {"expected_goal_counts": [2048] * 18}},
    {"profile_args": {"expected_goal_counts": [True] * 18}},
    {"profile_args": {"profile_speed": 0}},
    {"profile_args": {"profile_speed": 65536}},
    {"profile_args": {"profile_speed": True}},
    {"profile_args": {"profile_acc": None}},
    {"profile_args": {"profile_acc": 255}},
])
def test_profile_refuses_bad_entry_or_proof_before_worker_or_mutation(monkeypatch, kwargs):
    options = dict(profile=True, loaded=True, armed=True)
    options.update(kwargs)
    api, response, events, writes, enables, _ = _run(monkeypatch, **options)
    assert not response["ok"]
    assert events == writes == enables == []


@pytest.mark.parametrize("failure", ["stale", "stale_age", "changed_during_read"])
def test_profile_freshness_and_provenance_race_refuse_before_write(monkeypatch, failure):
    api, response, events, writes, enables, _ = _run(
        monkeypatch, profile=True, loaded=True, armed=True,
        stale=failure == "stale", profile_fault=failure)
    assert response["ok"] and not api._cal_result["ok"]
    assert writes == enables == [] and "gait_stop" not in events
    assert api.drive.armed and api.drive.mode == "idle"


@pytest.mark.parametrize("failure", ["partial_write", "missing_ack", "post_mismatch"])
def test_profile_write_failure_preserves_support_without_retry_or_limp(monkeypatch, failure):
    api, response, events, writes, enables, _ = _run(
        monkeypatch, profile=True, loaded=True, armed=True, profile_fault=failure)
    assert response["ok"] and not api._cal_result["ok"]
    assert len(writes) == 1 and enables == []
    rec = api._cal_result["record"]["profile_comparison"]
    assert rec["write_attempted"] and not rec["acknowledged"]
    assert "feedback" not in events
    assert api.drive.armed and api.drive.mode == "idle"
