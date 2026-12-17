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
         sample_fault="", armed=False):
    events, writes, enables = [], [], []
    measured = np.radians([0., 10., 80.] * 6)
    loaded_goal = np.radians([0., 12., 82.] * 6)
    proof = {"source": "mcu_acknowledged_commands", "revision": 5,
             "goal_deg": np.degrees(loaded_goal).tolist(), "goal_counts": [2100] * 18}

    class Bus:
        trims = [0.] * 18
        def write_all(self, q, *, speed, acc):
            events.append("write")
            if fail_write:
                raise RuntimeError("hold write rejected")
            assert (speed, acc) == (250, 30)
            writes.append(np.asarray(q).copy())
        def acknowledged_hold(self):
            return dict(proof) if loaded else None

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
            return SimpleNamespace(
                timestamp=time.monotonic(), joint_position=measured.copy(),
                bus_ok=not (sample_fault == "bus" and self.samples > 1), imu_ok=True,
                servo_current=np.full(18, .1), servo_load=np.full(18, 5.),
                servo_temperature=np.full(18, 29.),
                timing={"source": "read_snapshot",
                        "pos_age_ms": 2000. if sample_fault == "age" and self.samples > 1 else 1.,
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
        bus=Bus(), dry_run=False, armed=armed, mode="idle", status="",
        _lock=threading.Lock(), gait=SimpleNamespace(stop=lambda: events.append("gait_stop")),
        _torque_all=torque, _hold_here=old_hold)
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
        return {"bus_a_mean": .1, "samples": 2}
    api._meas_telemetry = telemetry
    api._meas_finalize = lambda rec: {"ok": True, "record": rec}
    monkeypatch.setattr(rl_policy, "RobotStateEstimator", Estimator)
    monkeypatch.setattr(rl_policy, "load_config", lambda: {})
    monkeypatch.setattr(measure.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(measure.time, "sleep", lambda seconds: None)
    response = api.measure_hold(duration_s=5.)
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
