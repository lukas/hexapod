"""Busy feedback observes controller acquisitions without competing bus reads."""
from types import SimpleNamespace
import struct
import threading

import pytest

import mcu_feetech_bus as mcu
from api.rl import RlApi


def _bus(monkeypatch):
    clock = SimpleNamespace(unix=1000.0, mono=10.0)
    monkeypatch.setattr(mcu.time, "time", lambda: clock.unix)
    monkeypatch.setattr(mcu.time, "monotonic", lambda: clock.mono)
    bus = mcu.McuFeetechBus.__new__(mcu.McuFeetechBus)
    bus._lock = threading.Lock()
    bus.trims = [0.0] * 18
    bus._fb_cache, bus._pos_cache = {}, {}
    bus._imu_mount, bus._imu_calib = "normal", None
    records = b"".join(
        bytes([mcu.joint_to_servo_id(j), 1])
        + struct.pack("<hhHBBBh", 2048, 0, 0, 120, 29, 0, 10)
        for j in range(18)
    )
    bus._bin_req = lambda *_a, **_kw: (18, records)
    bus.read_all_feedback()
    snapshot = {
        "seq": 17, "pos_age_ms": 4, "imu_age_ms": 6,
        "imu_raw": (0, 0, 16384, 131, 262, 393, 0),
        "servos": [
            {"id": mcu.joint_to_servo_id(j), "ok": True,
             "pos_counts": 2100, "spd_counts_s": 0}
            for j in range(18)
        ],
    }
    clock.unix, clock.mono = 1000.1, 10.1
    bus._snapshot_from_parsed(snapshot, apply_calib=True)
    return bus, clock, snapshot


def _api(bus, *, scripted=False):
    api = RlApi()
    api.drive = SimpleNamespace(bus=bus, dry_run=False,
                                mode="walk" if scripted else "demo")
    api._demo_thread = None if scripted else SimpleNamespace(is_alive=lambda: True)
    api._bus_admission_error = lambda: None
    def unexpected(*_args, **_kwargs):
        raise AssertionError("busy observer attempted bus I/O")
    bus.read_all_feedback = bus.read_imu = unexpected
    return api


@pytest.mark.parametrize("scripted", [False, True])
def test_busy_feedback_uses_live_positions_and_attitude_without_io(monkeypatch, scripted):
    bus, clock, _ = _bus(monkeypatch)
    api = _api(bus, scripted=scripted)
    result = api.rl_feedback()
    assert result["ok"] and result["live"] == 18
    assert result["source"] == "controller_snapshot"
    assert result["joints"][0]["deg"] != 0.0
    assert result["roll_deg"] == result["pitch_deg"] == 0.0
    assert result["gyro_dps"] == [1.0, 2.0, 3.0]
    assert result["t_unix"] == 1000.0  # oldest contributing acquisition
    assert result["position_t_unix"] == pytest.approx(1000.096)
    clock.unix, clock.mono = 1012.0, 22.0
    stale = api.rl_feedback()
    assert stale["t_unix"] == result["t_unix"]
    assert stale["health_t_unix"] == result["health_t_unix"]
    assert stale["age_s"] == pytest.approx(12.0)
    assert stale["imu_age_ms"] == pytest.approx(11906.0)


def test_missing_snapshot_joint_is_not_filled_from_old_health(monkeypatch):
    bus, _, snapshot = _bus(monkeypatch)
    snapshot["servos"][0]["ok"] = False
    bus._snapshot_from_parsed(snapshot, apply_calib=True)
    result = _api(bus).rl_feedback()
    assert result["live"] == 17
    assert result["joints"][0] is None


def test_missing_snapshot_or_imu_reports_unavailable_without_io(monkeypatch):
    bus, _, snapshot = _bus(monkeypatch)
    api = _api(bus)
    snapshot["imu_raw"] = (0,) * 7
    bus._snapshot_from_parsed(snapshot, apply_calib=True)
    result = api.rl_feedback()
    assert result["ok"] is False and "IMU" in result["error"]
    assert "roll_deg" not in result and "pitch_deg" not in result
    del bus._observed_snapshot
    result = api.rl_feedback()
    assert result["ok"] is False and result["busy"] is True


def test_raw_watchdog_read_preserves_calibrated_public_feedback(monkeypatch):
    bus, _, snapshot = _bus(monkeypatch)
    def sample(*_raw, apply_calib):
        return {"ax_g": 0.0, "ay_g": 0.0, "az_g": 1.0,
                "gx_dps": 1.0 if apply_calib else 20.0}
    bus._imu_sample = sample
    raw = bus._snapshot_from_parsed(snapshot, apply_calib=False)
    assert raw["imu"]["gx_dps"] == 20.0
    assert _api(bus).rl_feedback()["gyro_dps"][0] == 1.0


def test_single_joint_read_does_not_replace_full_health_scan(monkeypatch):
    bus, clock, _ = _bus(monkeypatch)
    previous = bus._observed_feedback
    record = bytes([mcu.joint_to_servo_id(0), 1]) + struct.pack(
        "<hhHBBBh", 2048, 0, 0, 120, 29, 0, 10)
    bus._bin_req = lambda *_a, **_kw: (1, record)
    clock.unix, clock.mono = 1001.0, 11.0
    bus.read_all_feedback([mcu.joint_to_servo_id(0)])
    assert bus._observed_feedback is previous
    # Conversely, a full scan with one reply must expose the missing IDs.
    bus.read_all_feedback()
    result = _api(bus).rl_feedback()
    assert result["live"] == 1
    assert result["joints"][1] is None
    assert result["health_t_unix"] == 1001.0


def test_timed_drive_publishes_health_through_settle_and_delayed_evidence(monkeypatch):
    from drive_controller import DriveController
    from rl_move.scripts.run_rl_walk_trial import JobHealthGuard, TelemetryLost

    bus, clock, snapshot = _bus(monkeypatch)
    bus.read_snapshot = lambda: bus._snapshot_from_parsed(snapshot, apply_calib=True)
    drive = DriveController(dry_run=False)
    drive.bus, drive.armed = bus, True
    drive._walk_start_delta_vs_present = lambda: (0., 0)
    drive._write_pose = lambda *_a, **_kw: bus.read_snapshot()
    api = RlApi()
    api.drive = drive
    api._demo_thread = SimpleNamespace(is_alive=lambda: True)
    api._bus_admission_error = lambda: None
    admitted = drive.start_timed_walk(vx_mm=30., vy_mm=0., omega=0.,
                                     duration_s=3., entry="armed_current_plant")
    assert admitted["ok"]
    guard = JobHealthGuard()
    observations = []
    def advance(seconds):
        clock.mono += seconds
        clock.unix += seconds
        if not observations or clock.unix - observations[-1][0] >= .3:
            before = bus._observed_feedback
            feedback = api.rl_feedback()
            assert bus._observed_feedback is before  # HTTP remains read-only.
            observations.append((clock.unix, feedback["health_t_unix"]))
            guard.observe(feedback, clock.unix)
    end = clock.mono + 10.
    drive._stop = SimpleNamespace(is_set=lambda: clock.mono >= end, wait=advance)
    drive._loop()
    timing = drive.timed_walk_state(admitted["generation"])
    assert timing["settled"] and timing["actual_command_s"] == pytest.approx(3., abs=.011)
    assert drive.mode == "idle" and timing["health_reads"] >= 35
    assert len({stamp for _, stamp in observations}) >= 30
    assert all(now - stamp < .4 for now, stamp in observations)
    last_health = bus._observed_feedback
    bus._bin_req = lambda *_a, **_kw: None
    end = clock.mono + 3.
    with pytest.raises(TelemetryLost, match="three invalid telemetry"):
        drive._loop()
    assert bus._observed_feedback is last_health
    assert drive.timed_walk_state(admitted["generation"])["health_read_errors"] >= 3
