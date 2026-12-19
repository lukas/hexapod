"""Offline fault-injection tests for deterministic sysid admission guards."""
from __future__ import annotations

import sys
import types

import pytest

from sysid_runner import _telemetry_admission, run_sysid_protocol


def _sample(*, count: int = 18, voltage: float = 12.0) -> dict[int, dict]:
    return {joint: {"volt": voltage} for joint in range(count)}


def _snap(pos_deg: dict[int, float]) -> dict:
    return {"seq": 1, "pos_age_ms": 1, "imu_age_ms": 1, "imu": None,
            "pos_deg": dict(pos_deg)}


class _Bus:
    def __init__(self, samples):
        self.samples = iter(samples)
        self.writes = []

    def read_all_feedback(self):
        return next(self.samples)

    def write_all(self, pose, **kwargs):
        self.writes.append(("all", list(pose)))

    def write_joint(self, joint, value, **kwargs):
        self.writes.append(("joint", joint, value))

    def enable_all_torque(self, on):
        self.writes.append(("torque", on))


def _admit(samples, *, clock=None):
    values = iter(clock or [0.0, 0.01, 0.1, 0.11, 0.2, 0.21])
    return _telemetry_admission(
        _Bus(samples),
        expected_live_motors=18,
        healthy_motor_samples=3,
        max_state_age_ms=100.0,
        voltage_bounds_v=(10.8, 13.0),
        clock=lambda: next(values),
        sleep=lambda _seconds: None,
    )


def test_telemetry_admission_accepts_three_fresh_full_samples():
    ok, error, evidence = _admit([_sample(), _sample(), _sample()])

    assert ok is True
    assert error == "ok"
    assert evidence["samples"] == 3
    assert evidence["servos_per_sample"] == 18
    assert evidence["min_voltage_v"] == 12.0


def test_telemetry_admission_rejects_incomplete_sample():
    ok, error, _ = _admit([_sample(), _sample(count=17), _sample()])

    assert ok is False
    assert "17/18 servos" in error


def test_telemetry_admission_rejects_wrong_servo_identity_set():
    wrong = _sample()
    wrong[18] = wrong.pop(17)
    ok, error, _ = _admit([_sample(), wrong, _sample()])

    assert ok is False
    assert "incomplete" in error


def test_telemetry_admission_rejects_stale_sample():
    ok, error, _ = _admit(
        [_sample(), _sample(), _sample()],
        clock=[0.0, 0.01, 0.1, 0.25, 0.3, 0.31],
    )

    assert ok is False
    assert "stale" in error


def test_telemetry_admission_rejects_nonadvancing_timestamp():
    ok, error, _ = _admit(
        [_sample(), _sample(), _sample()],
        clock=[0.0, 0.01, 0.01, 0.01, 0.2, 0.21],
    )

    assert ok is False
    assert "did not advance" in error


def test_telemetry_admission_rejects_voltage_out_of_bounds():
    ok, error, _ = _admit([_sample(), _sample(voltage=10.7), _sample()])

    assert ok is False
    assert "voltage out of bounds" in error


def test_relative_multi_joint_trajectory_retains_force_guard():
    row = [0.0] * 18
    result = run_sysid_protocol(
        None,
        {
            "sysid_protocol": 1,
            "name": "guard_test",
            "hz": 10,
            "segments": [{
                "kind": "rel_traj",
                "t_s": [0.0],
                "active": [7, 16],
                "q_deg": [row],
            }],
        },
    )

    assert result["ok"] is False
    assert "require force=true" in result["error"]


@pytest.mark.parametrize("outcome", ["ack", "rejected", "partial", "abort"])
def test_cold_entry_acknowledges_measured_pose_before_enabling(
        monkeypatch, tmp_path, outcome):
    """Actual pose conversion and MCU W ACK precede enable, including L3 displacement."""
    import inplace_demos
    import sysid_runner
    from feetech_bus import robot_pose_to_raw_degrees, raw_degree_to_count
    from hexapod_core.joint_frame import N_JOINTS, SERVO_IDS, joint_index, servo_id
    from mcu_feetech_bus import _PktProxy, decode_motion_frame
    from test_mcu_stream import _mk_bus

    pose = [0.0] * N_JOINTS
    pose[joint_index(3, "yaw")] = -15.64
    pose[joint_index(3, "hip")] = 19.95
    pose[joint_index(3, "knee")] = 21.45
    bus = _mk_bus(b"ERR\n" * 2 if outcome == "rejected" else b"OK\n")
    bus._pending = []
    bus.pkt = _PktProxy(bus)
    bus.read_snapshot = lambda: _snap(dict(enumerate(pose)))
    bus.read_all_feedback = lambda: _sample()
    calls = []
    raw = robot_pose_to_raw_degrees(pose, bus.trims)
    expected = [raw_degree_to_count(j, raw[j]) for j in range(N_JOINTS)]

    class ReachedEnable(Exception):
        pass

    def enable(_bus, live):
        calls.append("enable")
        assert calls[0] == "limit"
        assert live == set(SERVO_IDS)
        frame = decode_motion_frame(bytes(bus._ser.tx))
        assert [g.servo_id for g in frame.goals] == list(SERVO_IDS)
        assert [g.position_counts for g in frame.goals] == expected
        # Off-state goal provenance is populated only by the actual MCU ACK.
        assert [bus._held_counts[sid] for sid in SERVO_IDS] == expected
        assert bus.acknowledged_hold() is None  # Goals acknowledged; torque still off.
        raise ReachedEnable

    if outcome == "partial":
        enqueue = bus.pkt.SyncWritePosEx

        def partial(sid, *args):
            if sid == servo_id(joint_index(3, "knee")):
                raise OSError("partial pose queue failed")
            enqueue(sid, *args)

        bus.pkt.SyncWritePosEx = partial
    monkeypatch.setitem(sys.modules, "inplace_demos", types.SimpleNamespace(
        _live_robot_ids=lambda _bus: set(SERVO_IDS),
        _set_torque_limit=lambda *args: calls.append("limit"),
        _enable_torque=enable,
        _write_pose=inplace_demos._write_pose,
        _limp_all=lambda *args: calls.append("limp"),
    ))
    monkeypatch.setattr(sysid_runner.time, "sleep", lambda _seconds: None)
    protocol = dict(sysid_protocol=1, name="cold_entry", hz=50, segments=[
        dict(kind="step", joint=joint_index(1, "yaw"), amp_deg=1.,
             pre_s=0., hold_s=.02, rest_s=0.)])

    def run():
        return run_sysid_protocol(bus, protocol, log_dir=tmp_path,
            abort_check=lambda: outcome == "abort" and bool(getattr(bus, "_held_counts", {})))

    if outcome == "ack":
        with pytest.raises(ReachedEnable):
            run()
        assert calls == ["limit", "enable"]
    elif outcome == "abort":
        result = run()
        assert result["aborted"] and not result["ok"]
        assert "before torque enable" in result["error"]
        assert calls == ["limit"]
        assert len(decode_motion_frame(bytes(bus._ser.tx)).goals) == N_JOINTS
    else:
        error, message = ((OSError, "partial pose queue") if outcome == "partial"
                          else (RuntimeError, "SyncWrite failed"))
        with pytest.raises(error, match=message):
            run()
        assert calls == ["limit"]
        assert bus._pending == []
        if outcome == "partial":
            assert not bus._ser.tx


@pytest.mark.parametrize("axes", [("knee",), ("yaw",), ("hip",), ("hip", "knee")])
def test_command_boundary_matches_robot_absolute_feedback(monkeypatch, tmp_path, axes):
    """At hip 20/tibia 95, a four-degree knee step must reach tibia 99."""
    import csv
    import sysid_runner
    from hexapod_core.joint_frame import (
        N_JOINTS, joint_index, robot_abs_to_servo_relative,
        servo_relative_to_robot_abs,
    )

    pose = [0.0] * N_JOINTS
    pose[joint_index(0, "hip")] = 20.0
    pose[joint_index(0, "knee")] = 95.0
    active = [joint_index(0, axis) for axis in axes]

    class ServoBus:
        def __init__(self):
            self.hinges = robot_abs_to_servo_relative(pose)
            self.writes = []

        def read_snapshot(self):
            return _snap(dict(enumerate(servo_relative_to_robot_abs(self.hinges))))

        def read_all_feedback(self):
            return {j: {"volt": 12.0, "temp_c": 25.0, "current_a": 0.0}
                    for j in range(N_JOINTS)}

        def write_joint(self, joint, value, **kwargs):
            self.writes.append(("joint", joint, value))
            self.hinges[joint] = value  # Same RAW hinge contract as the real bus.

        def write_all(self, target, **kwargs):
            self.writes.append(("all", list(target)))
            self.hinges = robot_abs_to_servo_relative(target)

    bus = ServoBus()
    monkeypatch.setitem(sys.modules, "inplace_demos", types.SimpleNamespace(
        _enable_torque=lambda *args: None,
        _live_robot_ids=lambda bus: {sysid_runner.joint_to_servo_id(j)
                                     for j in range(N_JOINTS)},
        _limp_all=lambda *args: None,
        _set_torque_limit=lambda *args: None,
        _write_pose=lambda *args, **kwargs: None,
    ))
    monkeypatch.setattr(sysid_runner.time, "sleep", lambda seconds: None)
    if len(active) == 1:
        segment = dict(kind="step", joint=active[0], amp_deg=4.0,
                       pre_s=0.0, hold_s=.04, rest_s=0.0)
    else:
        offsets = [4.0 if j in active else 0.0 for j in range(N_JOINTS)]
        segment = dict(kind="rel_traj", active=active, t_s=[0.0, .02],
                       q_deg=[offsets, offsets])
    result = run_sysid_protocol(bus, dict(
        sysid_protocol=1, name="coordinate_boundary", hz=50.0,
        write_speed=400, write_acc=20, segments=[segment]),
        force=len(active) > 1, log_dir=tmp_path)

    assert result["ok"], result
    assert bus.writes[0][0] == ("joint" if len(active) == 1 else "all")
    with open(result["csv"]) as stream:
        rows = list(csv.DictReader(stream))
    assert rows
    for row in rows:
        for j in active:
            assert float(row[f"cmd{j}_deg"]) == pose[j] + 4.0
            assert float(row[f"q{j}_deg"]) == pose[j] + 4.0


def test_remote_abort_ends_holding_the_present_pose_not_limp(monkeypatch, tmp_path):
    """A healthy software abort holds; it must not become a hard-fault limp."""
    import sysid_runner

    calls = []
    fake_demos = types.SimpleNamespace(
        _enable_torque=lambda bus, ids: calls.append("enable"),
        _live_robot_ids=lambda bus: {
            sysid_runner.joint_to_servo_id(joint) for joint in range(18)
        },
        _limp_all=lambda bus, ids: calls.append("limp"),
        _set_torque_limit=lambda bus, ids, value: calls.append(("limit", value)),
        _write_pose=lambda *args, **kwargs: calls.append("hold"),
    )
    monkeypatch.setitem(sys.modules, "inplace_demos", fake_demos)
    monkeypatch.setattr(sysid_runner, "validate", lambda protocol: [])
    monkeypatch.setattr(sysid_runner, "start_pose", lambda protocol: None)
    monkeypatch.setattr(sysid_runner.time, "sleep", lambda s: None)   # real waits are not the subject here
    monkeypatch.setattr(
        sysid_runner,
        "materialize",
        lambda protocol: {
            "hz": 10.0,
            "ticks": [{"active": [0], "cmd": [0.0] * 18,
                       "mode": "rel", "seg": 0, "phase": "test"}],
            "seg_labels": ["test"],
        },
    )
    bus = _Bus([_sample(), _sample(), _sample()])
    bus.read_snapshot = lambda: _snap({joint: 0.0 for joint in range(18)})

    result = run_sysid_protocol(
        bus,
        {"name": "abort_guard", "segments": [{"kind": "step"}]},
        abort_check=lambda: "enable" in calls,
        log_dir=tmp_path,
    )

    assert result["ok"] is False
    assert result["aborted"] is True
    assert result["hard_fault"] is None
    assert "limp" not in calls
    assert calls[-1] == "hold" and result["torque_left_on"] is True
    assert len(result["hold_pose_deg"]) == 18


def _runtime_stream_run(monkeypatch, tmp_path, *, glide: bool):
    import sysid_runner

    calls = []
    fake_demos = types.SimpleNamespace(
        _enable_torque=lambda bus, ids: calls.append("enable"),
        _live_robot_ids=lambda bus: {
            sysid_runner.joint_to_servo_id(joint) for joint in range(18)
        },
        _limp_all=lambda bus, ids: calls.append("limp"),
        _set_torque_limit=lambda bus, ids, value: calls.append(("limit", value)),
        _write_pose=lambda *args, **kwargs: calls.append("hold"),
    )
    monkeypatch.setitem(sys.modules, "inplace_demos", fake_demos)
    monkeypatch.setattr(sysid_runner, "validate", lambda protocol: [])
    monkeypatch.setattr(
        sysid_runner, "start_pose",
        # Travel must exceed GLIDE_TOL_DEG for a glide to happen at all.
        lambda protocol: [sysid_runner.GLIDE_TOL_DEG + 10.0] * 18
        if glide else None,
    )
    monkeypatch.setattr(
        sysid_runner,
        "materialize",
        lambda protocol: {
            "hz": 10.0,
            "ticks": [{"active": [0], "cmd": [0.0] * 18,
                       "mode": "rel", "seg": 0, "phase": "test"}],
            "seg_labels": ["test"],
        },
    )
    monkeypatch.setattr(sysid_runner.time, "sleep", lambda _seconds: None)
    bus = _Bus([_sample(), _sample(), _sample()])
    bus.read_snapshot = lambda: _snap({joint: 0.0 for joint in range(18)})
    # Baseline advances.  In trajectory mode the segment-start sample also
    # advances.  The first post-command sample then repeats its predecessor.
    timestamps = iter(
        [0.0, 0.01, 0.02, 0.03, 0.04, 0.03]
        if not glide else [0.0, 0.01, 0.02, 0.01]
    )
    result = run_sysid_protocol(
        bus,
        {"name": "runtime_stream_guard", "segments": [{"kind": "step"}]},
        log_dir=tmp_path,
        runtime_state_clock=lambda: next(timestamps),
    )
    return result, bus, calls


def test_nonadvancing_state_timestamp_during_glide_aborts_before_further_motion(
        monkeypatch, tmp_path):
    result, bus, calls = _runtime_stream_run(
        monkeypatch, tmp_path, glide=True)

    assert result["ok"] is False
    assert "runtime state timestamp did not advance" in result["error"]
    assert bus.writes[-1] == ("torque", False)
    assert len(bus.writes) == 2  # one motion write, then torque-off only
    assert calls.count("hold") == 1  # initial hold; no faulted-pose hold
    assert ("limit", 1000) not in calls
    assert result["hard_fault"] == {"kind": "runtime_state"}
    assert result["torque_off_acknowledged"] is True


def test_nonadvancing_state_timestamp_during_trajectory_aborts_before_further_motion(
        monkeypatch, tmp_path):
    result, bus, calls = _runtime_stream_run(
        monkeypatch, tmp_path, glide=False)

    assert result["ok"] is False
    assert "runtime state timestamp did not advance" in result["error"]
    assert bus.writes[-1] == ("torque", False)
    assert len(bus.writes) == 2
    assert calls.count("hold") == 1
    assert ("limit", 1000) not in calls
    assert result["hard_fault"] == {"kind": "runtime_state"}


def _glide_current_run(monkeypatch, tmp_path, *, hot_joint: int,
                       amps: float | list[float] = 1.4,
                       n_ticks: int = 1,
                       protocol_overrides: dict | None = None):
    """``n_ticks`` segment ticks on joint 0, with ``hot_joint`` at ``amps``.

    ``amps`` may be a list, read one value per POST-ADMISSION feedback poll
    (the last value repeats) — that is how a single glitched decode is placed
    on a known poll.  Telemetry admission burns its own samples first and
    always sees 0 A, so a spike aimed at the guard cannot land there instead.
    """
    import sysid_runner

    calls = []
    fake_demos = types.SimpleNamespace(
        _enable_torque=lambda bus, ids: calls.append("enable"),
        _live_robot_ids=lambda bus: {
            sysid_runner.joint_to_servo_id(joint) for joint in range(18)
        },
        _limp_all=lambda bus, ids: calls.append("limp"),
        _set_torque_limit=lambda bus, ids, value: calls.append(("limit", value)),
        _write_pose=lambda *args, **kwargs: calls.append("hold"),
    )
    monkeypatch.setitem(sys.modules, "inplace_demos", fake_demos)
    monkeypatch.setattr(sysid_runner, "validate", lambda protocol: [])
    monkeypatch.setattr(sysid_runner, "start_pose", lambda protocol: [10.0] * 18)
    monkeypatch.setattr(
        sysid_runner,
        "materialize",
        lambda protocol: {
            "hz": 10.0,
            "ticks": [{"active": [0], "cmd": [0.0] * 18,
                       "mode": "rel", "seg": 0, "phase": "test"}
                      for _ in range(n_ticks)],
            "seg_labels": ["test"],
        },
    )
    monkeypatch.setattr(sysid_runner.time, "sleep", lambda _seconds: None)
    # Every poll counts as fresh so the trip counters advance in wall-clock
    # time the test does not spend.
    monkeypatch.setattr(sysid_runner, "FEEDBACK_HZ", 1e6)

    real_admit = sysid_runner._telemetry_admission
    admitted = []

    def _admit_then_arm(*args, **kwargs):
        out = real_admit(*args, **kwargs)
        admitted.append(True)
        return out

    monkeypatch.setattr(sysid_runner, "_telemetry_admission", _admit_then_arm)

    series = [float(amps)] if isinstance(amps, (int, float)) else list(amps)
    polls = []

    def _feedback():
        if not admitted:
            return {joint: {"volt": 12.0, "temp_c": 33.0, "current_a": 0.0}
                    for joint in range(18)}
        a = series[min(len(polls), len(series) - 1)]
        polls.append(a)
        return {joint: {"volt": 12.0, "temp_c": 33.0,
                        "current_a": a if joint == hot_joint else 0.0}
                for joint in range(18)}

    bus = _Bus([])
    bus.read_all_feedback = _feedback
    pose = {joint: 0.0 for joint in range(18)}
    bus.read_snapshot = lambda: _snap(dict(pose))

    def _write_all(target, **kwargs):
        bus.writes.append(("all", list(target)))
        pose.update({joint: float(v) for joint, v in enumerate(target)})

    bus.write_all = _write_all
    return run_sysid_protocol(
        bus,
        {"name": "glide_current_guard", "max_current_a": 0.75,
         "current_trip_polls": 1, "hard_current_a": 3.0,
         "segments": [{"kind": "step"}],
         **(protocol_overrides or {})},
        log_dir=tmp_path,
    )


def test_loaded_knee_current_during_glide_does_not_trip_the_protocol_budget(
        monkeypatch, tmp_path):
    # 2026-09-10: the L4 ladder limped 2.2 s into its glide because joint 14
    # drew 1.38 A unfolding a weight-loaded knee off the floor, over the
    # protocol's 0.75 A MEASUREMENT budget.  The glide runs on GLIDE_CURRENT_A.
    result = _glide_current_run(monkeypatch, tmp_path, hot_joint=14)

    assert result["error"] is None, result["error"]
    assert result["ok"] is True


def test_protocol_current_budget_still_trips_once_the_segments_run(
        monkeypatch, tmp_path):
    # The wider budget is scoped to the glide: the measured motion keeps the
    # protocol's own limit, and glide polls do not carry into segment 0.
    result = _glide_current_run(monkeypatch, tmp_path, hot_joint=0)

    assert result["ok"] is False
    assert "overcurrent 1.40 A (limit 0.75" in result["error"]


def test_single_implausible_current_decode_does_not_trip(
        monkeypatch, tmp_path):
    # 2026-09-10 16:59: the l2_ground_radial_shear_amplitude_ladder_v1 ladder
    # died on "joint 0 overcurrent 126.46 A (hard limit 3.00)" while the same
    # poll cycle's snapshots read 0.0/0.013 A peak and a flat 38 C.  The bus
    # cannot deliver 126 A: that is a corrupted decode on the known-flaky
    # servo ID 2, and it must be discarded, not latched.
    result = _glide_current_run(
        monkeypatch, tmp_path, hot_joint=0,
        amps=[126.46, 0.0, 0.0, 0.0, 0.0], n_ticks=5,
        protocol_overrides={"max_current_a": 0.75,
                            "current_trip_polls": 3})

    assert result["error"] is None, result["error"]
    assert result["ok"] is True
    assert result["wild_current_reads"] >= 1


def test_implausible_decode_is_kept_out_of_peak_current(
        monkeypatch, tmp_path):
    # One bad byte must not poison the segment's reported peak either.
    result = _glide_current_run(
        monkeypatch, tmp_path, hot_joint=0,
        amps=[126.46, 0.2, 0.2, 0.2, 0.2], n_ticks=5,
        protocol_overrides={"max_current_a": 0.75,
                            "current_trip_polls": 3})

    import sysid_runner

    assert result["ok"] is True
    for seg in result["segments"]:
        assert seg["peak_current_a"] < sysid_runner.IMPLAUSIBLE_CURRENT_A


def test_sustained_genuine_overcurrent_still_trips_the_hard_ceiling(
        monkeypatch, tmp_path):
    # The plausibility bound must not disarm the ceiling: 3.5 A is in range
    # and holding, which is what the hard limit exists for.
    result = _glide_current_run(
        monkeypatch, tmp_path, hot_joint=0, amps=3.5, n_ticks=5,
        protocol_overrides={"max_current_a": 0.75,
                            "current_trip_polls": 3})

    assert result["ok"] is False
    assert "hard limit 3.00" in result["error"], result["error"]


def test_one_in_range_poll_over_the_hard_ceiling_does_not_trip(
        monkeypatch, tmp_path):
    # A lone 3.5 A read is still one read.  The hard ceiling now confirms on
    # HARD_CURRENT_TRIP_POLLS consecutive fresh polls, like the soft limit and
    # the temp guard already did.
    result = _glide_current_run(
        monkeypatch, tmp_path, hot_joint=0,
        amps=[3.5, 0.0, 0.0, 0.0, 0.0], n_ticks=5,
        protocol_overrides={"max_current_a": 0.75,
                            "current_trip_polls": 3})

    assert result["error"] is None, result["error"]
    assert result["ok"] is True


def test_hold_write_failure_falls_back_to_limp(monkeypatch, tmp_path):
    """Torque on with an unknown goal is worse than a drop: if the end-of-run
    hold write fails the runner limps as it always did."""
    import sysid_runner

    calls = []
    holds = {"n": 0}

    def write_pose(*args, **kwargs):
        holds["n"] += 1
        if holds["n"] > 1:            # the first hold (run start) succeeds
            raise OSError("bus gone")
        calls.append("hold")

    fake_demos = types.SimpleNamespace(
        _enable_torque=lambda bus, ids: calls.append("enable"),
        _live_robot_ids=lambda bus: {
            sysid_runner.joint_to_servo_id(joint) for joint in range(18)
        },
        _limp_all=lambda bus, ids: calls.append("limp"),
        _set_torque_limit=lambda bus, ids, value: calls.append(("limit", value)),
        _write_pose=write_pose,
    )
    monkeypatch.setitem(sys.modules, "inplace_demos", fake_demos)
    monkeypatch.setattr(sysid_runner, "validate", lambda protocol: [])
    monkeypatch.setattr(sysid_runner, "start_pose", lambda protocol: None)
    monkeypatch.setattr(sysid_runner.time, "sleep", lambda s: None)   # real waits are not the subject here
    monkeypatch.setattr(
        sysid_runner, "materialize",
        lambda protocol: {"hz": 10.0, "seg_labels": ["test"],
                          "ticks": [{"active": [0], "cmd": [0.0] * 18,
                                     "mode": "rel", "seg": 0, "phase": "test"}]})
    bus = _Bus([_sample(), _sample(), _sample()])
    bus.read_snapshot = lambda: _snap({joint: 0.0 for joint in range(18)})
    result = run_sysid_protocol(
        bus, {"name": "hold_fail", "segments": [{"kind": "step"}]},
        abort_check=lambda: "enable" in calls, log_dir=tmp_path)
    assert result["torque_left_on"] is False
    assert result["hold_pose_deg"] is None
    assert calls[-1] == "limp"


def _fault_cleanup_run(monkeypatch, tmp_path, fault, *, torque_off_fails=False,
                       n_ticks=6, throttle_feedback=False, feedback_failures=()):
    """Exercise real confirmation counters and a single ordered bus journal."""
    import sysid_runner

    events = []

    class FaultBus:
        feedback_polls = 0
        fresh_runtime_feedback = 0
        position_reads = 0
        missing_reads = 0
        goals = 0

        def read_all_feedback(self):
            self.feedback_polls += 1
            poll = self.feedback_polls - 3  # admission stays healthy
            feedback = {j: {"volt": 12.0, "temp_c": 25.0, "current_a": 0.0}
                        for j in range(18)}
            if poll > 0:
                if poll in feedback_failures:
                    events.append(("feedback_exception", poll))
                    raise OSError("feedback read failed")
                self.fresh_runtime_feedback += 1
                if fault == "hard_current":
                    feedback[0]["current_a"] = 4.0
                    confirmed = (self.fresh_runtime_feedback
                                 == sysid_runner.HARD_CURRENT_TRIP_POLLS)
                elif fault == "overcurrent":
                    feedback[0]["current_a"] = 2.0
                    confirmed = self.fresh_runtime_feedback == 3
                elif fault == "temperature":
                    feedback[0]["temp_c"] = 60.0
                    confirmed = (self.fresh_runtime_feedback
                                 == sysid_runner.TEMP_TRIP_POLLS)
                else:
                    confirmed = False
                if confirmed:
                    events.append(("confirm", fault))
            return feedback

        def read_snapshot(self):
            self.position_reads += 1
            pose = {j: 0.0 for j in range(18)}
            if ((fault == "initial_missing" and self.position_reads == 2)
                    or (fault == "segment_missing" and self.position_reads == 3)):
                pose.pop(0)
                events.append(("unconfirmed_missing", fault))
            if self.goals and fault == "missing_position":
                pose.pop(0)
                self.missing_reads += 1
                if self.missing_reads == sysid_runner.MAX_MISSED_READS:
                    events.append(("confirm", fault))
            if self.goals and fault == "tracking_error":
                pose[0] = -40.0
                events.append(("confirm", fault))
            return _snap(pose)

        def write_joint(self, joint, value, **kwargs):
            self.goals += 1
            events.append(("goal", joint, value))
            if fault == "bus_write":
                events.append(("confirm", fault))
                raise OSError("write acknowledgement lost")

        def enable_all_torque(self, on):
            events.append(("torque", on))
            if torque_off_fails:
                raise TimeoutError("no MCU acknowledgement")
            # Canonical bus contract: successful acknowledged call returns None.

    bus = FaultBus()
    monkeypatch.setitem(sys.modules, "inplace_demos", types.SimpleNamespace(
        _enable_torque=lambda bus, ids: events.append(("enable",)),
        _live_robot_ids=lambda bus: {sysid_runner.joint_to_servo_id(j)
                                     for j in range(18)},
        _limp_all=lambda bus, ids: events.append(("legacy_limp",)),
        _set_torque_limit=lambda bus, ids, value: events.append(("limit", value)),
        _write_pose=lambda *args, **kwargs: events.append(("hold",)),
    ))
    if throttle_feedback:
        # Six command ticks can reuse one feedback frame: only actual
        # synchronous feedback transactions may advance confirmation counts.
        now = [0.0]
        monkeypatch.setattr(sysid_runner, "time", types.SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
            strftime=sysid_runner.time.strftime,
        ))
    else:
        monkeypatch.setattr(sysid_runner.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(sysid_runner, "FEEDBACK_HZ", 1e6)
    result = run_sysid_protocol(bus, {
        "sysid_protocol": 1, "name": "fault_cleanup", "hz": 50.0,
        "max_current_a": 1.2, "current_trip_polls": 3, "hard_current_a": 3.0,
        "segments": [{"kind": "step", "joint": 0, "amp_deg": 4.0,
                      "pre_s": 0.0, "hold_s": n_ticks / 50.0, "rest_s": 0.0}],
    }, log_dir=tmp_path,
        abort_check=lambda: fault == "abort" and bus.goals >= 2)
    return result, events


@pytest.mark.parametrize("fault", [None, "hard_current", "temperature"])
def test_repeated_feedback_exceptions_preserve_fresh_confirmation_and_cleanup(
        monkeypatch, tmp_path, capsys, fault):
    # Successful fault samples arrive on attempts 1, 4 and 5. The two actual
    # read exceptions must be counted, not raise UnboundLocalError or let the
    # retained frame cast two more votes. Healthy position reads still flow.
    result, events = _fault_cleanup_run(
        monkeypatch, tmp_path, fault, feedback_failures=(2, 3))

    assert result["feedback_read_errors"] == 2
    assert [event for event in events if event[0] == "feedback_exception"] == [
        ("feedback_exception", 2), ("feedback_exception", 3)]
    warnings = capsys.readouterr().out
    assert "reusing last frame (count 1)" in warnings
    assert "reusing last frame (count 2)" in warnings
    if fault is None:
        assert result["ok"] is True
        assert result["hard_fault"] is None
        assert events[-2:] == [("limit", 1000), ("hold",)]
    else:
        assert result["hard_fault"] == {"kind": fault}
        assert result["ticks_done"] == 4
        assert sum(event[0] == "goal" for event in events) == 5
        confirmed = events.index(("confirm", fault))
        assert events[confirmed + 1:] == [("torque", False)]
        assert result["torque_off_acknowledged"] is True


@pytest.mark.parametrize("fault", ["hard_current", "temperature"])
@pytest.mark.parametrize("ticks, trips", [(10, False), (12, True)])
def test_hard_current_and_temperature_need_three_fresh_polls(
        monkeypatch, tmp_path, fault, ticks, trips):
    result, events = _fault_cleanup_run(
        monkeypatch, tmp_path, fault, n_ticks=ticks, throttle_feedback=True)

    assert result["ok"] is not trips
    assert result["hard_fault"] == ({"kind": fault} if trips else None)
    assert (("confirm", fault) in events) is trips
    assert (("torque", False) in events) is trips


@pytest.mark.parametrize("fault", [
    "hard_current", "overcurrent", "temperature", "missing_position",
    "tracking_error", "bus_write",
])
def test_confirmed_hard_fault_only_disables_torque(monkeypatch, tmp_path, fault):
    result, events = _fault_cleanup_run(monkeypatch, tmp_path, fault)

    confirmed = events.index(("confirm", fault))
    assert events[confirmed + 1:] == [("torque", False)]
    assert result["ok"] is False
    assert result["hard_fault"] == {"kind": fault}
    assert result["torque_off_acknowledged"] is True
    assert result["torque_left_on"] is False
    assert result["hold_pose_deg"] is None
    assert "cleanup_errors" not in result


def test_hard_fault_torque_off_failure_is_explicitly_unknown(monkeypatch, tmp_path):
    result, events = _fault_cleanup_run(
        monkeypatch, tmp_path, "hard_current", torque_off_fails=True)

    confirmed = events.index(("confirm", "hard_current"))
    assert events[confirmed + 1:] == [("torque", False)]
    assert result["hard_fault"] == {"kind": "hard_current"}
    assert result["torque_off_acknowledged"] is False
    assert result["torque_left_on"] is None
    assert result["hold_pose_deg"] is None
    assert result["cleanup_errors"] == [
        "hard_fault_torque_off: TimeoutError('no MCU acknowledgement')"]


@pytest.mark.parametrize("fault", ["initial_missing", "segment_missing"])
def test_single_missing_admission_sample_refuses_motion_but_keeps_hold(
        monkeypatch, tmp_path, fault):
    result, events = _fault_cleanup_run(monkeypatch, tmp_path, fault)

    assert result["ok"] is False
    assert result["hard_fault"] is None
    assert result["torque_left_on"] is True
    assert events[-3:] == [
        ("unconfirmed_missing", fault), ("limit", 1000), ("hold",)]
    assert not any(event[0] in ("goal", "torque", "legacy_limp") for event in events)


@pytest.mark.parametrize("fault", [None, "abort"])
def test_healthy_completion_and_software_abort_retain_hold(monkeypatch, tmp_path, fault):
    result, events = _fault_cleanup_run(monkeypatch, tmp_path, fault)

    assert result["ok"] is (fault is None)
    assert result["aborted"] is (fault == "abort")
    assert result["hard_fault"] is None
    assert result["torque_left_on"] is True
    assert result["torque_off_acknowledged"] is False
    assert events[-2:] == [("limit", 1000), ("hold",)]
    assert not any(event[0] in ("torque", "legacy_limp") for event in events)


@pytest.mark.parametrize('stop', ['complete', 'abort', 'hard_write', 'changed_admission',
                                 'changed_setup', 'unknown_cleanup'])
def test_held_entry_preserves_targets_and_canonical_knee_boundary(monkeypatch, tmp_path, stop):
    from contextlib import contextmanager
    from copy import deepcopy
    import csv
    import sysid_runner
    from hexapod_core.joint_frame import robot_abs_to_servo_relative, servo_relative_to_robot_abs
    from feetech_bus import robot_pose_to_raw_degrees, raw_degree_to_count

    held = [0., 20., 100.] * 6
    measured = [0., 18., 93.] * 6  # Loaded lag must never become the support target.
    calls = []

    class HeldBus:
        revision = 1
        polls = 0
        goals = robot_abs_to_servo_relative(held)
        writes = 0
        on = True

        def acknowledged_hold(self):
            if not self.on or (stop == 'unknown_cleanup' and self.writes == 3):
                return None
            degrees = servo_relative_to_robot_abs(self.goals)
            raw = robot_pose_to_raw_degrees(degrees, [0.] * 18)
            return dict(source='mcu_acknowledged_commands', revision=self.revision,
                        goal_deg=degrees,
                        goal_counts=[raw_degree_to_count(j, v) for j, v in enumerate(raw)])

        def read_snapshot(self):
            return _snap(dict(enumerate(measured)))

        def read_all_feedback(self):
            self.polls += 1
            if stop == 'changed_admission' and self.polls == 3:
                self.revision += 1
            return {j: {'volt': 12., 'temp_c': 25., 'current_a': .1} for j in range(18)}

        def write_joint(self, joint, value, **kwargs):
            calls.append(('joint', joint, value, kwargs))
            if stop == 'hard_write':
                raise RuntimeError('lost write acknowledgement')
            self.goals[joint] = value
            self.writes += 1
            self.revision += 1

        def enable_all_torque(self, on):
            calls.append(('torque', on))
            self.on = on

    bus = HeldBus()
    initial = deepcopy(bus.acknowledged_hold())

    @contextmanager
    def owner():
        def check():
            if bus.acknowledged_hold() != initial:
                raise RuntimeError('held owner changed')
            return deepcopy(initial)
        yield check(), check

    def torque_limit(_bus, _ids, value):
        calls.append(('limit', value))
        if stop == 'changed_setup':
            bus.revision += 1

    monkeypatch.setitem(sys.modules, 'inplace_demos', types.SimpleNamespace(
        _live_robot_ids=lambda bus: {sysid_runner.joint_to_servo_id(j) for j in range(18)},
        _set_torque_limit=torque_limit,
        _enable_torque=lambda *a: calls.append(('unexpected_enable',)),
        _limp_all=lambda *a: calls.append(('unexpected_limp',)),
        _write_pose=lambda *a, **k: calls.append(('unexpected_pose',)),
    ))
    monkeypatch.setattr(sysid_runner.time, 'sleep', lambda seconds: None)
    rows = [[0.] * 18 for _ in range(3)]
    rows[1][2] = 2.
    protocol = dict(sysid_protocol=1, name='held', hz=10, soft_torque=700,
                    entry={'kind': 'continue_held'}, segments=[dict(
                    kind='rel_traj', active=[2], t_s=[0., .1, .2], q_deg=rows)])
    result = run_sysid_protocol(bus, protocol, force=True, held_entry=owner, log_dir=tmp_path,
                               abort_check=lambda: stop == 'abort' and bus.writes >= 2)
    assert not any(c[0].startswith('unexpected') for c in calls)
    joint_calls = [c for c in calls if c[0] == 'joint']
    original_hinges = robot_abs_to_servo_relative(initial['goal_deg'])
    assert bus.goals[:2] + bus.goals[3:] == original_hinges[:2] + original_hinges[3:]
    if stop.startswith('changed'):
        assert not joint_calls and not result['entry_started']
        assert not result['ok'] and result['hard_fault'] is None
        assert not any(c[0] == 'torque' for c in calls)
    elif stop == 'hard_write':
        assert result['hard_fault']['kind'] == 'bus_write'
        assert calls[-1] == ('torque', False)
        assert result['torque_off_acknowledged'] is True
    else:
        assert joint_calls[0][1:3] == (2, 80.)  # Held tibia100 - held hip20, never measured hip18.
        assert joint_calls[1][1:3] == (2, 82.)
        assert not any(c[0] == 'torque' for c in calls)
        if stop == 'abort':
            assert result['aborted'] and bus.goals[2] == 82.
            assert result['hold_pose_deg'][2] == 102.
        elif stop == 'unknown_cleanup':
            assert not result['ok'] and result['torque_left_on'] is None
        else:
            assert result['ok'] and result['ticks_done'] == 3
        with open(result['csv']) as handle:
            logged = list(csv.DictReader(handle))
        assert all(float(r['cmd1_deg']) == 20. for r in logged)
        assert all(float(r['q1_deg']) == 18. for r in logged)
