"""Mechanics of refusal, independent hold offsets and loaded-contact metrics."""
import numpy as np
import pytest

from rl_move.sim.grounding_probe import (
    LoadedFootMetrics, check_envelope, preserve_offsets, source_angles)
from hexapod_core.joint_frame import N_JOINTS, N_LEGS, joint_index


def test_held_commands_are_not_inferred_from_encoders():
    source = dict(q_deg=[0.] * N_JOINTS)
    with pytest.raises(ValueError, match="independently"):
        source_angles(source)
    source["initial_hold"] = dict(source="servo_register_readback", revision=864,
                                 goal_deg=[.2] * N_JOINTS)
    measured, held = source_angles(source)
    np.testing.assert_allclose(held-measured, np.radians(.2))


def test_geometric_delta_preserves_independent_hold_offset():
    measured = np.arange(N_JOINTS) / 100
    held = measured + .01
    physical = measured - .02
    desired, command = preserve_offsets(measured, held, physical, physical+.03)
    np.testing.assert_allclose(command-desired, held-measured)
    np.testing.assert_allclose(command-held, .03)


def test_envelope_rejects_hinge_without_silent_clipping():
    q = np.zeros(N_JOINTS)
    q[joint_index(2, "hip")] = np.radians(-35)
    q[joint_index(2, "knee")] = np.radians(95)
    with pytest.raises(ValueError, match="mechanical"):
        check_envelope(q)


def test_loaded_excursion_reanchors_only_after_unload():
    metric = LoadedFootMetrics()
    xyz = np.zeros((N_LEGS, 3))
    force = np.ones(N_LEGS)
    metric.add(xyz, force, 6.)
    xyz[0, 0] = .004
    metric.add(xyz, force, 6.)
    assert metric.report()["worst_loaded_slip_mm"] == 4.
    assert not metric.report()["PASS_zero_slip"]
    force[0] = .5
    metric.add(xyz, force, 6.)
    xyz[0, 0] = .1
    force[0] = 1.
    metric.add(xyz, force, 6.)
    assert metric.report()["worst_loaded_slip_mm"] == 4.
    assert metric.report()["peak_single_foot_load_share"] == pytest.approx(1/11.5)


def test_handoffs_require_three_samples_of_new_dominant_foot():
    metric = LoadedFootMetrics()
    xyz = np.zeros((N_LEGS, 3))
    for leg in [0, 0, 0, 1, 0, 1, 1, 1]:
        force = np.ones(N_LEGS)
        force[leg] = 6.
        metric.add(xyz, force, 0.)
    assert metric.handoffs == 1
    assert metric.peak_share == pytest.approx(6/11)


def test_unstable_source_skips_ik_endpoints_variants_and_candidate(monkeypatch, tmp_path):
    import types
    import rl_move.sim.grounding_probe as probe
    calls = []
    env = types.SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(probe, "initialize", lambda *a: (calls.append("source") or env, {}))
    monkeypatch.setattr(probe, "clone_env", lambda e: e)
    monkeypatch.setattr(probe, "source_hold", lambda e: (
        dict(eligible_source=False, endpoint_writes=0, refusal="unstable source"), []))
    monkeypatch.setattr(probe, "plan", lambda *a: pytest.fail("IK ran before source admission"))
    monkeypatch.setattr(probe, "replay", lambda *a: pytest.fail("endpoint command after source refusal"))
    result = dict(model_geometry_sha256="test", source_sha256="source", initial_hold=dict(revision=864))
    probe.evaluate({}, np.zeros(N_JOINTS), np.zeros(N_JOINTS), 0, 0, 3, tmp_path, result)
    assert calls == ["source"]
    assert result["runs"] == []
    assert result["source_checks"][0]["endpoint_writes"] == 0
    assert not list(tmp_path.glob("candidate-*.json"))
    assert (tmp_path/"source-nominal-trace.json").exists()


def test_stable_source_is_cached_and_retains_exact_endpoint_path(monkeypatch, tmp_path):
    import copy
    import json
    import types
    import rl_move.sim.grounding_probe as probe
    source_checks = []
    endpoints = []
    monkeypatch.setattr(probe, "initialize", lambda *a: (
        types.SimpleNamespace(ready=False, close=lambda: None), {}))
    monkeypatch.setattr(probe, "clone_env", copy.copy)
    def hold(env):
        source_checks.append(1)
        env.ready = True
        return dict(eligible_source=True, endpoint_writes=0), []
    monkeypatch.setattr(probe, "source_hold", hold)
    commands = [np.zeros(N_JOINTS), np.full(N_JOINTS, .01)]
    def plan(env, *a):
        assert not env.ready  # Geometry stays tied to the original source.
        return commands, 0.
    monkeypatch.setattr(probe, "plan", plan)
    def replay(env, received, measured):
        assert env.ready  # Fork the verified held state without settling again.
        assert received is commands
        endpoints.append(received[-1])
        return dict(eligible_model_trajectory=True, endpoint_writes=1), []
    monkeypatch.setattr(probe, "replay", replay)
    result = dict(model_geometry_sha256="test", source_sha256="source", initial_hold=dict(revision=864))
    probe.evaluate({}, np.zeros(N_JOINTS), np.zeros(N_JOINTS), 0, 0, 3, tmp_path, result)
    assert len(source_checks) == 5  # Once per attitude, shared by both endpoints.
    assert len(endpoints) == 10
    for path in tmp_path.glob("candidate-*.json"):
        np.testing.assert_allclose(json.loads(path.read_text())["q_deg"], np.degrees(commands[-1]))


def test_endpoint_replay_contains_no_initial_hold_or_streamed_ik(monkeypatch):
    import types
    import rl_move.sim.grounding_probe as probe
    endpoint = np.full(N_JOINTS, .01)
    commands = [np.zeros(N_JOINTS), np.ones(N_JOINTS), endpoint]
    def measure(env, sequence, *, endpoint: np.ndarray, profile):
        assert sequence == ["descent"] * 2 + ["final_hold"] * 50
        np.testing.assert_array_equal(endpoint, commands[-1])
        assert profile == (40, 8)
        return {}, []
    monkeypatch.setattr(probe, "_measure_sequence", measure)
    probe.replay(types.SimpleNamespace(dt=.02), commands, np.zeros(N_JOINTS))


def test_clone_keeps_physics_profile_and_contact_anchors_independent(monkeypatch):
    from rl_move.config import load_config
    from hexapod_core.joint_frame import walk_start_pose_degrees
    from rl_move.sim.grounding_probe import initialize, clone_env
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh")
    cfg = load_config()
    q = np.radians(walk_start_pose_degrees())
    env, _ = initialize(cfg, q, q, 0, 0)
    cloned = None
    try:
        env._grounding_source_metric = LoadedFootMetrics()
        env._grounding_source_metric.add(np.zeros((N_LEGS, 3)), np.ones(N_LEGS), 0)
        cloned = clone_env(env)
        assert cloned.model is not env.model and cloned.data is not env.data
        assert cloned._profile is not env._profile
        before_q = env.data.qpos.copy()
        before_geometry = env.model.geom_pos.copy()
        before_target = env._profile.target.copy()
        cloned.data.qpos[0] += .01
        cloned.model.geom_pos[0, 0] += .01
        cloned._profile.reset(before_target + .01)
        cloned._grounding_source_metric.anchor[0][0] += .01
        np.testing.assert_array_equal(env.data.qpos, before_q)
        np.testing.assert_array_equal(env.model.geom_pos, before_geometry)
        np.testing.assert_array_equal(env._profile.target, before_target)
        assert env._grounding_source_metric.anchor[0][0] == 0
        np.testing.assert_allclose(cloned._profile.target, before_target + .01)
    finally:
        if cloned is not None:
            cloned.close()
        env.close()
