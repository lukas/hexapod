"""S5 measured rise binds its evaluated slew without widening recovery guards."""
import copy
import json
from types import SimpleNamespace

import numpy as np
import pytest

import rl_policy as p
from hexapod_core.joint_frame import joint_index
from rl_move.action_decoder import JointActionDecoder
from rl_move.robot_state import RobotState


@pytest.fixture(params=[.75, .375])
def artifact(tmp_path, monkeypatch, request):
    monkeypatch.setenv("HEXAPOD_MODEL_FAMILY", "sts3215")
    meta = p.s5_measured_stand_contract(max_delta_q_deg=request.param)
    entry = {"version": 2, "mode": "stand", "q_anchor_deg": [0., -50., 60.] * 6,
             "q_radius_deg": .5, "upright_imu_deg": [-1.03, -.88],
             "entry_tilt_deg": 10., "settled_tilt_deg": 10., "entry_s": .25,
             "max_hip_excess_deg": 0., "max_knee_excess_deg": 0.,
             "source_policy_sha256": "a" * 64, "evaluation_sha256": "b" * 64,
             "policy_contract": copy.deepcopy(meta)}
    entry["initial_hold"] = {"source": "measured_preload",
                             "q_anchor_deg": list(entry["q_anchor_deg"]),
                             "q_radius_deg": .5}
    meta["measured_recovery_entry"] = entry
    path = tmp_path / "s5.json"
    path.write_text(json.dumps({"meta": meta}))
    return path, meta, entry


def test_exact_stand_only_contract(artifact):
    path, _, entry = artifact
    assert p.measured_recovery_entry(path, "stand") == entry
    with pytest.raises(ValueError):
        p.measured_recovery_entry(path, "lower")


@pytest.mark.parametrize("slew", [.25, .5, 1., 0., -1., True, None, float("nan")])
def test_unevaluated_slew_is_rejected_even_with_coedited_evidence(artifact, slew):
    path, meta, entry = artifact
    meta["safety"]["max_delta_q_deg"] = slew
    entry["policy_contract"]["safety"]["max_delta_q_deg"] = slew
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_recovery_entry(path, "stand")


def test_slew_change_requires_matching_evaluation_contract(artifact):
    path, meta, entry = artifact
    meta["safety"]["max_delta_q_deg"] = .375 if meta["safety"]["max_delta_q_deg"] == .75 else .75
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_recovery_entry(path, "stand")


@pytest.mark.parametrize("field,value", [
    ("source", "another-source.zip"), ("architecture", "gru"),
    ("activation", "relu"), ("hidden", [256, 128]), ("obs_dim", 72),
    ("act_dim", 17), ("joint_frame", "relative"),
    ("joint_contract", "older"), ("training_hz", 100), ("control_hz", 25),
    ("bus_write_speed", 2000), ("bus_write_acc", 80),
    ("safety_max_delta_q_deg", 3.52), ("max_delta_q_deg", -1.),
])
def test_other_policy_contracts_are_rejected(artifact, field, value):
    path, meta, _ = artifact
    meta[field] = value
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_recovery_entry(path, "stand")


@pytest.mark.parametrize("kind", ["decoder", "profile", "slew", "hip", "hinge"])
def test_coediting_evidence_cannot_enlarge_fixed_contract(artifact, kind):
    path, meta, entry = artifact
    if kind == "decoder":
        meta["action_decoder"]["center_deg"][joint_index(0, "hip")] += 1.
    elif kind == "profile":
        meta["profile"]["stand"]["hold_s"] = .5
    else:
        key, value = {"slew": ("max_delta_q_deg", 3.52),
                      "hip": ("hip_min_deg", -60.),
                      "hinge": ("knee_hinge_max_deg", 135.)}[kind]
        meta["safety"][key] = value
    entry["policy_contract"] = {key: copy.deepcopy(meta[key])
                                for key in p.s5_measured_stand_contract()}
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_recovery_entry(path, "stand")


@pytest.mark.parametrize("field,value", [
    ("version", 1), ("mode", "lower"), ("q_radius_deg", .51),
    ("entry_tilt_deg", 12.), ("settled_tilt_deg", 11.), ("entry_s", .5),
    ("max_hip_excess_deg", 1.), ("max_knee_excess_deg", .1),
    ("source_policy_sha256", "x" * 64), ("evaluation_sha256", "short"),
    ("upright_imu_deg", [0., float("nan")]), ("policy_contract", {}),
    ("initial_hold", {}),
])
def test_entry_cannot_expand_or_omit_evidence(artifact, field, value):
    path, meta, entry = artifact
    entry[field] = value
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_recovery_entry(path, "stand")


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize("axis,value", [("hip", -51.6), ("knee", 74.1), ("yaw", 34.6)])
def test_full_measured_and_held_boxes_fit_not_only_the_center(artifact, held, axis, value):
    path, meta, entry = artifact
    target = entry["initial_hold"] if held else entry
    # The center is legal in each case. An independent corner crosses the
    # hip stop, coupled tibia-minus-hip stop, or raw yaw limit respectively.
    target["q_anchor_deg"][joint_index(0, axis)] = value
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_recovery_entry(path, "stand")


def test_measured_and_held_pose_still_have_separate_half_degree_checks(artifact, monkeypatch):
    path, _, entry = artifact
    entry = p.measured_recovery_entry(path, "stand")
    q = np.asarray(entry["q_anchor_deg"])
    monkeypatch.setattr(p, "_read_q_deg", lambda bus: (q, ""))
    bus = SimpleNamespace(read_imu=lambda **kw: {"ax_g": 0., "ay_g": 0., "az_g": 1.})
    assert not p.preflight(bus, "stand")[0]
    assert p.preflight(bus, "stand", recovery_entry=entry)[0]
    q[0] += .51
    assert not p.preflight(bus, "stand", recovery_entry=entry)[0]
    assert "differs" in p._measured_initial_hold_error(entry, "measured_preload", q)
    assert "source differs" in p._measured_initial_hold_error(
        entry, "mcu_acknowledged_commands", entry["initial_hold"]["q_anchor_deg"])


def test_runner_has_no_reentry_or_early_handoff_and_retains_final_target(artifact, monkeypatch):
    path, meta, entry = artifact
    now, writes, streams, nominals = [1.], [], [], []
    q0 = np.radians(entry["q_anchor_deg"])

    class Estimator:
        seq = 0
        commanded = q0.copy()
        def set_commanded(self, q): self.commanded = q.copy()
        def reset_episode_filters(self): pass
        def update(self, want_full_feedback=False):
            self.seq += 1
            return RobotState(timestamp=now[0], joint_position=q0.copy(),
                joint_velocity=np.zeros(18), commanded_position=self.commanded.copy(),
                imu_roll=0., imu_pitch=0., imu_yaw=0., imu_gyro=np.zeros(3),
                imu_accel=np.array([0., 0., 1.]), servo_current=np.full(18, .1),
                servo_load=np.full(18, 5.), servo_temperature=np.full(18, 30.),
                bus_ok=True, imu_ok=True,
                timing={"snapshot_seq": self.seq, "feedback_sample_seq": self.seq,
                        "feedback_sample_fresh": True})
    est = Estimator()
    actor = SimpleNamespace(meta=meta, act=lambda obs: np.zeros(18),
                            action_decoder=JointActionDecoder.from_meta(meta))
    bus = SimpleNamespace(write_all=lambda q, **kw: writes.append(list(q)))
    drive = SimpleNamespace(bus=bus, dry_run=False)
    debug = SimpleNamespace(name="fixture.jsonl", event=lambda *a, **kw: None,
                            attach=lambda r: None, close=lambda r: None)
    log = SimpleNamespace(tick=lambda *a, **kw: None, close=lambda r: "fixture.csv")
    monkeypatch.setattr(p, "NumpyPolicy", lambda path: actor)
    monkeypatch.setattr(p, "RobotStateEstimator", lambda *a: est)
    monkeypatch.setattr(p, "_RunDebug", lambda *a: debug)
    monkeypatch.setattr(p, "_EpisodeLog", lambda *a, **kw: log)
    monkeypatch.setattr(p, "preflight", lambda *a, **kw: (True, "", {}))
    monkeypatch.setattr(p, "_probe_async_transport", lambda bus: {"async_capable": True})
    monkeypatch.setattr(p, "_arm_present_pose", lambda *a, **kw: est.update())
    monkeypatch.setattr(p.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(p.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    def forbidden(*a, **kw): raise AssertionError("s5 must not enable envelope reentry")
    monkeypatch.setattr(p.SafetyLayer, "allow_envelope_reentry", forbidden)
    original_obs = p.build_obs
    def obs(cfg, state, q_nom, *a, **kw):
        nominals.append(q_nom.copy())
        return original_obs(cfg, state, q_nom, *a, **kw)
    monkeypatch.setattr(p, "build_obs", obs)
    def stream(bus, est, q_from, q_to, **kw):
        streams.append((q_from.copy(), q_to.copy()))
        est.set_commanded(q_to)
        now[0] += .02
        return est.update(), now[0], 0, "", 0, 0, {"stream_s": .02}
    monkeypatch.setattr(p, "_stream_target", stream)
    result = p._run_policy_move_impl(drive, "stand", weights_path=path,
                                     recover_from_present=True, stand_handoff=True)
    assert result["ok"] and result["ticks"] == 750
    assert not result.get("early_handoff") and result["tail_s"] == 3.
    assert len(streams) == len(nominals) == 750
    assert all(np.allclose(q, q0) for q in nominals)
    assert np.allclose(writes, [entry["q_anchor_deg"]])
    cap = meta["safety"]["max_delta_q_deg"]
    assert np.max([np.max(np.abs(b - a)) for a, b in streams]) <= np.radians(cap) + 1e-12
    assert np.allclose(est.commanded, streams[-1][1])
    assert result["transport"] == "direct" and result["bus_write_hz"] == 50.
