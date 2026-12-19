"""Zero jobs own their terminal receipt, never a historical calibration report."""
from threading import Event, RLock
from types import SimpleNamespace
import time

import numpy as np
import pytest

import api.zero as zero
from api.calibrate import CalibrateApi


@pytest.fixture
def zero_job(monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_FAMILY", "sts3215")

    class DeferredWorker:
        def __init__(self, *, target, daemon):
            self.target, self.alive = target, False

        def start(self):
            self.alive = True

        def is_alive(self):
            return self.alive

        def finish(self):
            try:
                self.target()
            finally:
                self.alive = False

    monkeypatch.setattr(zero, "threading", SimpleNamespace(Thread=DeferredWorker))

    from rl_move import robot_state
    state = SimpleNamespace(
        joint_position=np.deg2rad([0., 0., 0.] * 3 + [-15.56, 19.86, 21.36]
                                 + [0., 0., 0., -26.98, 9.4, 11.34]),
        bus_ok=True, imu_ok=True, servo_current=np.zeros(18),
        servo_temperature=np.full(18, 29.), servo_load=np.zeros(18),
        timing={"full_feedback": True, "full_feedback_complete": True,
                "full_feedback_count": 18, "full_feedback_ids": list(range(18)),
                "feedback_sample_fresh": True, "pos_age_ms": 1., "imu_age_ms": 1.,
                "snapshot_seq": 1})

    def update(**kwargs):
        state.timestamp = time.monotonic()
        return state

    estimator = SimpleNamespace(update=update, set_commanded=lambda q: None)
    monkeypatch.setattr(robot_state, "RobotStateEstimator", lambda bus: estimator)

    class Bench(zero.ZeroApi, CalibrateApi):
        def __init__(self):
            self._lock = RLock()
            self._demo_gen, self._demo_thread = 0, None
            self._demo_abort = Event()
            self._cal_result = {"ok": True, "old_experiment": "calibration", "temp_c": 37}
            self._cal_progress = {"msg": "old calibration"}
            self.torques, self.activities = [], []
            self.entry_order = []
            self.entry_state = state
            self.hot = 0
            bus = SimpleNamespace(
                acknowledged_hold=lambda: None, torque_command_state=lambda: "off",
                pkt=SimpleNamespace(write2ByteTxRx=lambda *a: (0, 0, 0)),
                scs=SimpleNamespace(COMM_SUCCESS=0),
                write_all=lambda q, **kw: self.entry_order.append(("preload", list(q))))

            def torque(enabled):
                self.entry_order.append(("torque", enabled))
                self.torques.append(enabled)

            self.drive = SimpleNamespace(
                dry_run=False, bus=bus, _lock=RLock(), armed=False,
                gait=SimpleNamespace(stop=lambda: None),
                mode="idle", _torque_all=torque)

        def _running_calibration_name(self):
            return None

        def _present_pose18(self):
            return [0.] * 18, []

        def _normal_standing_pose(self, present):
            return False

        def _load_standup(self):
            return {"modes": {"step": {"keyframes": [{"q_deg": [0.] * 18}]}}}

        def _delta_vs_present(self, goal):
            return 30., 0  # keep the asynchronous zero route for stand too

        def _latest_calibration_report(self):
            return {"ok": True, "mode": "calibration_report", "temp_c": 37}

        def _set_activity(self, *args):
            self.activities.append(args)

        def _bus_hot_begin(self):
            self.hot += 1

        def _bus_hot_end(self):
            self.hot -= 1

        def _enter_stand_hold(self):
            self.drive.mode = "stand"

        def plant_state(self):
            return {}

        def imu_state(self):
            return {}

        def demo_state(self):
            return {"name": self._demo_name, "status": self._demo_status,
                    "running": self._demo_thread.is_alive()}

        def robot_state(self):
            return {"demo": self.demo_state()}

    return Bench()


def test_zero_preloads_displaced_pose_before_enabling_or_recovery(zero_job):
    bench = zero_job

    def recover(**kwargs):
        assert bench.entry_order[0][0] == "preload"
        np.testing.assert_allclose(bench.entry_order[0][1],
                                   np.rad2deg(bench.entry_state.joint_position))
        assert bench.entry_order[1:] == [("torque", True)]
        return {"ok": True}

    bench._zero_sync = recover
    bench.go_zero()
    bench._demo_thread.finish()
    assert bench._cal_result == {"ok": True}


@pytest.mark.parametrize("fault", ["incomplete", "stale", "write", "stop_after_write"])
def test_zero_bad_entry_never_enables_or_starts_recovery(zero_job, fault):
    bench = zero_job
    if fault == "incomplete":
        bench.entry_state.timing["full_feedback_complete"] = False
    elif fault == "stale":
        bench.entry_state.timing["pos_age_ms"] = 500.
    else:
        def write(q, **kw):
            if fault == "write":
                raise RuntimeError("preload rejected")
            bench._demo_abort.set()
        bench.drive.bus.write_all = write
    bench._zero_sync = lambda **kw: pytest.fail("recovery after failed admission")
    bench.go_zero()
    bench._demo_thread.finish()
    assert not bench._cal_result["ok"]
    assert not bench.torques and not bench.drive.armed
    assert bench.drive.mode == "idle" and bench.hot == 0


@pytest.mark.parametrize("pose", ["sit", "stand"])
@pytest.mark.parametrize("receipt,status", [
    ({"ok": True, "route": "settle_glide", "peak_a": .41}, "done"),
    ({"ok": False, "error": "blocked knee", "peak_a": 1.4}, "error: blocked knee"),
    ({"ok": False, "aborted": True, "error": "cancelled", "limp": True}, "aborted"),
])
def test_zero_clears_old_result_and_publishes_its_receipt(zero_job, pose, receipt, status):
    bench = zero_job

    def finish(**kwargs):
        kwargs["on_progress"]({"msg": "actual zero progress"})
        assert bench.calibrate_state()["result"] is None
        return receipt

    bench._zero_sync = finish
    bench._acquire_start = lambda kind, **kwargs: finish(**kwargs)
    assert bench.go_zero(pose)["ok"]
    pending = bench.calibrate_state()
    assert pending["running"] and pending["name"] == f"zero_{pose}"
    assert pending["result"] is None and pending["latest_report"] is None
    bench._demo_thread.finish()
    terminal = bench.calibrate_state()
    assert not terminal["running"] and terminal["result"] == receipt
    assert terminal["demo"]["status"] == status
    assert terminal["latest_report"]["mode"] == "calibration_report"
    assert bench.drive.armed is not bool(receipt.get("limp"))
    assert bench.hot == 0


@pytest.mark.parametrize("stage", ["setup", "zero"])
def test_zero_exception_is_the_terminal_error(zero_job, stage):
    bench = zero_job

    def fail(*args, **kwargs):
        raise RuntimeError(f"{stage} failed")

    bench._zero_sync = fail
    if stage == "setup":
        bench.drive._torque_all = fail
    bench.go_zero()
    bench._demo_thread.finish()
    state = bench.calibrate_state()
    assert state["result"] == {"ok": False, "error": f"{stage} failed"}
    assert state["progress"] == {"msg": f"error: {stage} failed"}
    assert not state["running"] and bench.hot == 0


@pytest.mark.parametrize("raise_after_superseded", [False, True])
def test_superseded_zero_cannot_replace_new_job_progress_or_result(
        zero_job, raise_after_superseded):
    bench = zero_job
    newer = {"ok": False, "error": "new job result"}

    def supersede(**kwargs):
        bench._demo_gen += 1
        bench._demo_name = "rl_new_job"
        bench._demo_status = "new status"
        bench._cal_progress = {"msg": "new progress"}
        bench._cal_result = newer
        bench.drive.mode = "new owner"
        kwargs["on_progress"]({"msg": "obsolete zero progress"})
        if raise_after_superseded:
            raise RuntimeError("obsolete zero error")
        return {"ok": True, "limp": True}

    bench._zero_sync = supersede
    bench.go_zero()
    bench._demo_thread.finish()
    state = bench.calibrate_state()
    assert state["name"] == "rl_new_job" and state["result"] == newer
    assert state["progress"] == {"msg": "new progress"}
    assert state["demo"]["status"] == "new status"
    assert bench.drive.mode == "new owner" and bench.drive.armed
    assert bench.hot == 0


def test_superseded_before_zero_worker_starts_has_no_setup(zero_job):
    bench = zero_job
    bench._zero_sync = lambda **kwargs: pytest.fail("obsolete worker ran")
    bench.go_zero()
    bench._demo_gen += 1
    bench._demo_name = "rl_new_job"
    bench._cal_result = {"ok": False, "error": "replacement"}
    bench._demo_thread.finish()
    assert bench.calibrate_state()["result"] == {"ok": False, "error": "replacement"}
    assert not bench.torques and not bench.drive.armed and bench.hot == 0


def test_missing_zero_receipt_never_falls_back_to_historical_report(zero_job):
    bench = zero_job
    bench.go_zero()
    bench._demo_thread.alive = False  # a worker without a receipt is unverified
    state = bench.calibrate_state()
    assert not state["running"] and state["result"] is None
    assert state["latest_report"]["mode"] == "calibration_report"
