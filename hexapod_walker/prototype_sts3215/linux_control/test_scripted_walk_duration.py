"""The production drive loop, not telemetry completion, owns commanded duration."""
from types import SimpleNamespace
import threading

import pytest
import drive_controller as controller
import api.measure as measure
from api.measure import MeasureApi
from drive_controller import DriveController, walk_start_pose_degrees


class Clock:
    now = 0.
    def monotonic(self): return self.now
    def sleep(self, seconds): self.now += seconds


class Bus:
    trims = [0.] * 18
    def __init__(self, lag=0.):
        self.pose = walk_start_pose_degrees()
        self.pose[1] += lag
    def scan(self, ids): return list(ids)
    def read_all_feedback(self): return {j: {} for j in range(18)}
    def read_snapshot(self):
        return {"seq": 1, "pos_age_ms": 1, "imu_age_ms": 1, "imu": None,
                "pos_deg": dict(enumerate(self.pose))}


def setup(monkeypatch, lag=0.):
    clock = Clock()
    monkeypatch.setattr(controller.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(controller.time, "sleep", clock.sleep)
    drive = DriveController(dry_run=False)
    drive.bus, drive.armed = Bus(lag), True
    drive.handle("GAIT 1 0")
    drive.handle("PLANT 20 100")
    writes = []
    drive._write_pose = lambda pose, **kwargs: writes.append((clock.now, drive._vx, list(pose)))
    drive._sample_hold_snapshot = lambda: None
    return drive, clock, writes


def run_loop(drive, clock, until):
    drive._stop = SimpleNamespace(is_set=lambda: clock.now >= until,
                                  wait=clock.sleep)
    drive._loop()


def start(drive, seconds=3.):
    return drive.start_timed_walk(vx_mm=30., vy_mm=0., omega=0.,
                                 duration_s=seconds, entry="armed_current_plant")


def test_production_loop_stops_at_deadline_and_settles_without_telemetry(monkeypatch):
    drive, clock, writes = setup(monkeypatch, lag=6.4)
    admitted = start(drive)
    assert admitted["ok"]
    run_loop(drive, clock, until=10.)
    result = drive.timed_walk_state(admitted["generation"])
    assert result["actual_command_s"] == pytest.approx(3., abs=.011)
    assert result["deadline_overrun_s"] < .011
    assert result["stop_reason"] == "duration" and result["settled"]
    assert result["finished_mono"] > result["velocity_stopped_mono"]
    assert drive.mode == "idle" and drive.armed
    assert drive.scripted_plant() == (20., 100.)
    assert all(vx == 0. for stamp, vx, _ in writes if stamp >= 3.01)
    assert any(vx == .03 for stamp, vx, _ in writes if stamp < 3.)
    assert drive.scripted_contract_state()["timed_walk"] == result


def test_external_commands_cannot_extend_timed_owner_and_stop_stays_available(monkeypatch):
    drive, clock, _ = setup(monkeypatch)
    admitted = start(drive)
    clock.now = 1.
    assert drive.handle("J 60 0 0").startswith("refused: timed walk owns")
    assert drive.handle("PLANT 10 90").startswith("refused: timed walk owns")
    assert drive.handle("J 0 0 0") == "J"
    record = drive.timed_walk_state(admitted["generation"])
    assert record["actual_command_s"] == 1. and record["stop_reason"] == "requested_stop"
    calls = []
    drive._torque_all = calls.append
    assert drive.handle("X") == "limp"
    assert calls == [False] and not drive.armed
    drive._timed_walk_tick(clock.now)
    assert drive.timed_walk_state(admitted["generation"])["stop_reason"] == "controller_stopped"


def test_old_measurement_cannot_stop_later_timed_owner(monkeypatch):
    drive, clock, _ = setup(monkeypatch)
    first = start(drive)
    run_loop(drive, clock, until=10.)
    second = start(drive)
    assert second["ok"] and second["generation"] != first["generation"]
    drive.stop_timed_walk(first["generation"], reason="old telemetry error")
    drive.release_timed_walk_observation(first["generation"])
    assert drive._vx == .03 and drive._settle_until is None
    assert drive._timed_walk_observation_generation == second["generation"]


def test_health_read_crossing_deadline_cannot_emit_nonzero_velocity(monkeypatch):
    drive, clock, writes = setup(monkeypatch)
    admitted = start(drive)
    clock.now = 2.9
    def delayed_health():
        clock.now += .2
        return {j: {} for j in range(18)}
    drive.bus.read_all_feedback = delayed_health
    run_loop(drive, clock, until=3.11)
    assert writes and writes[0][0] >= 3.1 and writes[0][1] == 0.
    assert drive.timed_walk_state(admitted["generation"])["stop_reason"] == "duration"


def test_early_measurement_exit_keeps_health_reads_through_settle(monkeypatch):
    drive, clock, _ = setup(monkeypatch)
    admitted = start(drive)
    clock.now = 1.
    drive.stop_timed_walk(admitted["generation"], reason="measurement_error")
    drive.release_timed_walk_observation(admitted["generation"])
    run_loop(drive, clock, until=7.)
    result = drive.timed_walk_state(admitted["generation"])
    assert result["settled"] and result["health_reads"] >= 20
    assert drive._timed_walk_health_due >= 6.25


def test_timed_entry_keeps_existing_readiness_and_does_not_acquire(monkeypatch):
    drive, _, writes = setup(monkeypatch)
    drive.bus.pose = [0.] * 18
    refused = start(drive)
    assert not refused["ok"] and "not at walk-ready pose" in refused["error"]
    assert writes == [] and drive.mode == "idle"
    drive.armed = False
    assert "already armed" in start(drive)["error"]
    assert not drive.armed


@pytest.mark.parametrize("tilt_alert", [False, True])
def test_measurement_reports_controller_duration_when_evidence_returns_late(monkeypatch, tilt_alert):
    drive, clock, _ = setup(monkeypatch, lag=6.4)
    class ImmediateThread:
        def __init__(self, target, daemon): self.target = target
        def start(self): self.target()
        def is_alive(self): return False
    monkeypatch.setattr(measure.threading, "Thread", ImmediateThread)
    api = MeasureApi()
    api.drive, api._lock = drive, threading.Lock()
    api._demo_thread, api._demo_gen = None, 0
    api._demo_abort = threading.Event()
    api.MEAS_MAX_VX_MM, api.MEAS_MAX_VY_MM, api.MEAS_MAX_OMEGA = 60., 30., .3
    api.MEAS_MAX_WALK_S = 60.
    api._set_activity = lambda *args: None
    api._bus_hot_begin = api._bus_hot_end = lambda: None
    api._acquire_start = lambda *a, **k: pytest.fail("no automatic acquisition")
    api._enter_stand_hold = lambda: pytest.fail("no support target rewrite")
    def delayed_telemetry(stamp, seconds, stop_early):
        # Evidence does not return until 10 s, while the existing drive loop
        # advances normally. No second safety/timer thread is introduced.
        run_loop(drive, clock, until=10.)
        assert stop_early()
        return {"samples": 1, "tilt_alert": tilt_alert, "elapsed_s": 10.,
                "stop_reason": "tilt_alert" if tilt_alert else "stop_early", "completed": False,
                "servo_csv": "saved_servo.csv", "imu_csv": "saved_imu.csv"}
    api._meas_telemetry = delayed_telemetry
    assert not api.measure_walk(duration_s=3.)["ok"]
    response = api.measure_walk(vx_mm=30., duration_s=3., entry="armed_current_plant")
    assert drive._timed_walk_observation_generation is None
    if tilt_alert:
        assert response["ok"] and not api._cal_result["ok"]
        record = api._cal_result["record"]
        assert not record["completed"] and record["samples"] == 1
        assert record["servo_csv"] == "saved_servo.csv" and record["imu_csv"] == "saved_imu.csv"
        assert drive.armed and drive.mode == "idle"
        return
    assert response["ok"] and api._cal_result["ok"]
    assert api._cal_result["walked_s"] == pytest.approx(3., abs=.011)
    assert api._cal_result["commanded_mm"] == pytest.approx(90., abs=.4)
    assert api._cal_result["elapsed_s"] == 10. and api._cal_result["completed"]
    assert drive.armed and drive.mode == "idle"
