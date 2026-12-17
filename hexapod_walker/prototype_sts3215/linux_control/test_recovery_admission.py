"""Experimental lower admission never enlarges the normal starting domain."""
import json
import math
from types import SimpleNamespace

import numpy as np
import pytest

import rl_policy as policy
from api.rl import RlApi
from hexapod_core.joint_frame import FRAME_ROBOT_ABS, JOINT_CONTRACT


@pytest.fixture
def artifact(tmp_path):
    entry = {"version": 1, "mode": "lower", "q_anchor_deg": [0, -20, 90] * 6,
             "q_radius_deg": .5, "upright_imu_deg": [-1.03, -.88],
             "entry_tilt_deg": 12, "settled_tilt_deg": 10,
             "entry_s": .25, "max_knee_excess_deg": 12.5}
    entry["initial_hold"] = {"source": "measured_preload",
                             "q_anchor_deg": list(entry["q_anchor_deg"]), "q_radius_deg": .5}
    meta = {"source_run": "cw-stand50hz-gru-dr07-contract2000-s0",
            "architecture": "gru", "obs_dim": 68, "act_dim": 18,
            "training_hz": 50, "control_hz": 50,
            "bus_write_speed": 2000, "bus_write_acc": 80,
            "joint_frame": FRAME_ROBOT_ABS, "joint_contract": JOINT_CONTRACT,
            "safety": {"max_delta_q_deg": 3.52},
            "profile": {"lower": {"hold_s": 1, "ramp_s": 5,
                                  "target_m": -.04, "total_s": 12}},
            "measured_recovery_entry": entry}
    path = tmp_path / "evaluated.json"
    path.write_text(json.dumps({"meta": meta}))
    return path, meta


@pytest.mark.parametrize("field,value", [
    ("source_run", "another-policy"), ("architecture", "mlp"),
    ("bus_write_acc", 254), ("control_hz", 100),
])
def test_unmatched_policy_contract_is_refused(artifact, field, value):
    path, meta = artifact
    meta[field] = value
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        policy.measured_recovery_entry(path, "lower")


@pytest.mark.parametrize("field,value", [
    ("q_radius_deg", 1), ("entry_tilt_deg", 13), ("entry_s", .5),
    ("q_anchor_deg", [0] * 17), ("upright_imu_deg", [30, 0]),
    ("max_hip_excess_deg", 11),
])
def test_start_domain_cannot_expand_through_metadata(artifact, field, value):
    path, meta = artifact
    meta["measured_recovery_entry"][field] = value
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        policy.measured_recovery_entry(path, "lower")


def test_explicit_entry_does_not_change_normal_preflight(artifact, monkeypatch):
    path, _ = artifact
    entry = policy.measured_recovery_entry(path, "lower")
    q = np.array(entry["q_anchor_deg"], dtype=float)
    monkeypatch.setattr(policy, "_read_q_deg", lambda _bus: (q, ""))
    bus = SimpleNamespace(read_imu=lambda **_kw: {"ax_g": 0., "ay_g": 0., "az_g": 1.})
    assert not policy.preflight(bus, "lower")[0]
    assert policy.preflight(bus, "lower", recovery_entry=entry)[0]
    q[4] += .51
    assert not policy.preflight(bus, "lower", recovery_entry=entry)[0]
    q[4] -= .51
    bus.read_imu = lambda **_kw: {"ax_g": 0., "ay_g": math.sin(.3), "az_g": math.cos(.3)}
    assert not policy.preflight(bus, "lower", recovery_entry=entry)[0]


@pytest.mark.parametrize("hold", [None, {},
    {"source": "drive.armed", "q_anchor_deg": [0.] * 18, "q_radius_deg": .5},
    {"source": "measured_preload", "q_anchor_deg": [0.] * 17, "q_radius_deg": .5},
    {"source": "measured_preload", "q_anchor_deg": [0.] * 18, "q_radius_deg": .51},
    {"source": "measured_preload", "q_anchor_deg": [float("nan")] * 18, "q_radius_deg": .5},
])
def test_recovery_artifact_requires_separately_evaluated_initial_hold(artifact, hold):
    path, meta = artifact
    meta["measured_recovery_entry"]["initial_hold"] = hold
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError, match="initial_hold"):
        policy.measured_recovery_entry(path, "lower")


def test_readonly_preflight_exposes_loaded_goal_and_binds_it_separately(artifact, monkeypatch):
    _, meta = artifact
    entry = meta["measured_recovery_entry"]
    q = np.array(entry["q_anchor_deg"], dtype=float)
    target = q + 2.
    proof = {"source": "mcu_acknowledged_commands", "revision": 7,
             "goal_deg": target.tolist(), "goal_counts": [2100] * 18}
    bus = SimpleNamespace(read_imu=lambda **kw: {"ax_g": 0., "ay_g": 0., "az_g": 1.},
                          acknowledged_hold=lambda: dict(proof))
    monkeypatch.setattr(policy, "_read_q_deg", lambda bus: (q, ""))
    api = RlApi()
    api.drive = SimpleNamespace(bus=bus, dry_run=False)
    monkeypatch.setattr(api, "_bus_admission_error", lambda: None, raising=False)
    response = api.rl_preflight(mode="lower")
    assert response["initial_hold"] == proof  # even normal-pose refusal carries provenance
    assert response["q_deg"] == q.tolist()
    ok, error, _ = policy.preflight(bus, "lower", recovery_entry=entry)
    assert not ok and "initial hold source differs" in error
    entry["initial_hold"] = {"source": proof["source"],
                             "q_anchor_deg": target.tolist(), "q_radius_deg": .5}
    assert policy.preflight(bus, "lower", recovery_entry=entry)[0]
    proof["goal_deg"][2] += .51  # measured posture stayed inside its own domain
    ok, error, _ = policy.preflight(bus, "lower", recovery_entry=entry)
    assert not ok and "held goal differs" in error


@pytest.mark.parametrize("mode,learned", [("stand", False), ("lower", False)])
def test_recovery_never_selects_scripted_or_wrong_role(mode, learned):
    api = RlApi()
    result = api.rl_policy_move(mode=mode, learned=learned, recover_from_present=True)
    assert result["ok"] is False  # no bus or worker access was needed


def test_stand_requires_its_own_evaluated_domain(artifact):
    path, meta = artifact
    with pytest.raises(ValueError, match="stance role"):
        policy.measured_recovery_entry(path, "stand")
    meta["measured_recovery_entry"]["mode"] = "stand"
    meta["profile"]["stand"] = {"hold_s": 3., "ramp_s": 6., "target_m": .083, "total_s": 15.}
    path.write_text(json.dumps({"meta": meta}))
    assert policy.measured_recovery_entry(path, "stand")["mode"] == "stand"
    with pytest.raises(ValueError, match="stance role"):
        policy.measured_recovery_entry(path, "lower")


def test_public_wrapper_forwards_recovery_without_a_torque_transition(monkeypatch):
    captured = {}
    monkeypatch.setattr(policy, "require_bus_available", lambda _bus: None)
    monkeypatch.setattr(policy, "_stop_active_async_samplers", lambda: None)
    monkeypatch.setattr(policy, "CONTROL_LOOP_RT_PRIORITY", 0)
    def run(_drive, _mode, **kw):
        captured.update(kw)
        return {"ok": False, "held_pose": True}
    monkeypatch.setattr(policy, "_run_policy_move_impl", run)
    result = policy.run_policy_move(SimpleNamespace(bus=None), "lower", recover_from_present=True)
    assert captured["recover_from_present"] is True
    assert result["held_pose"] is True


def test_quiet_entry_boundary_holds_but_physical_faults_never_do(artifact):
    path, _ = artifact
    entry = policy.measured_recovery_entry(path, "lower")
    state = SimpleNamespace(bus_ok=True, imu_ok=True,
                            imu_roll=math.radians(9.5), imu_pitch=0., imu_gyro=np.zeros(3))
    observed = {"age_s": .1, "feedback": {j: {"current_a": .2, "temp_c": 29,
                "volt": 12., "load_pct": 5.} for j in range(18)}}
    bus = SimpleNamespace(cached_telemetry=lambda: observed)
    assert policy._recovery_trip_can_hold("tilt_roll", state, entry, bus)
    assert not policy._recovery_trip_can_hold("over_current", state, entry, bus)
    assert not policy._recovery_trip_can_hold("tilt_roll", state, None, bus)
    observed["age_s"] = 2.
    assert not policy._recovery_trip_can_hold("tilt_roll", state, entry, bus)
    observed["age_s"] = .1
    observed["feedback"][0]["current_a"] = 3.
    assert not policy._recovery_trip_can_hold("tilt_roll", state, entry, bus)
    observed["feedback"][0]["current_a"] = .2
    state.imu_roll = math.radians(20.)
    assert not policy._recovery_trip_can_hold("tilt_roll", state, entry, bus)
