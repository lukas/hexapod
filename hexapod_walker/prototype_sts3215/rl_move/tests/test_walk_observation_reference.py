"""Observation anchoring must not rebase the physical held target."""
from types import SimpleNamespace

import numpy as np
import pytest

from hexapod_core.joint_frame import walk_start_pose_degrees
from rl_move.sim.sim_env import SimHexapodBalanceEnv
from rl_move.sim.walk_task import SimHexapodJointWalkEnv


def _env(reference=None, cls=SimHexapodJointWalkEnv):
    env = object.__new__(cls)
    env.cfg = {"obs": {}}
    if reference is not None:
        env.cfg["obs"]["joint_reference"] = reference
    env._q_nom = np.deg2rad(walk_start_pose_degrees()) + .04
    env._cmd = env._q_nom.copy()
    env.safety = SimpleNamespace(_last_safe=env._q_nom.copy())
    return env


def test_legacy_observation_reference_is_unchanged():
    env = _env()
    assert env._observation_q_nom() is env._q_nom


def test_canonical_walk_reference_preserves_actual_hold_and_slew_seed():
    env = _env("walk_start")
    actual = env._q_nom.copy()
    np.testing.assert_array_equal(
        env._observation_q_nom(), np.deg2rad(walk_start_pose_degrees()))
    for value in (env._q_nom, env._cmd, env.safety._last_safe):
        np.testing.assert_array_equal(value, actual)
    # Returning a writable observation reference cannot change a motor goal.
    env._observation_q_nom()[:] = 0
    np.testing.assert_array_equal(env._cmd, actual)


@pytest.mark.parametrize("reference,cls", [
    ("typo", SimHexapodJointWalkEnv),
    ("walk_start", SimHexapodBalanceEnv),
])
def test_unsupported_reference_fails_closed(reference, cls):
    with pytest.raises(ValueError, match="joint_reference"):
        _env(reference, cls)._observation_q_nom()


def test_history_probe_reads_canonical_reference_without_touching_command(monkeypatch):
    import rl_move.sim.sim_env as module
    env = _env("walk_start")
    actual = env._cmd.copy()
    env._read_state = lambda: object()
    env._current_goal = lambda: None
    env._prev_action = np.zeros(18)
    env._tilt_ref0 = (0, 0)
    env._height_vel_mps = 0
    env._final_obs = lambda obs, **kw: obs
    monkeypatch.setattr(module, "build_obs", lambda cfg, state, qnom, *a, **kw: qnom)
    np.testing.assert_array_equal(env._reset_history_probe_obs(),
                                  np.deg2rad(walk_start_pose_degrees()))
    np.testing.assert_array_equal(env._cmd, actual)


def test_training_reset_uses_canonical_obs_and_actual_motor_reference(monkeypatch):
    from rl_move.config import load_config
    from rl_move.env import build_obs
    from rl_move.sim.cfg_recipe_walk50hz_slew_smooth_s0 import apply_to_cfg
    from rl_move.sim.servo_model import SimServoParams
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = apply_to_cfg(load_config())
    cfg["obs"]["joint_reference"] = "walk_start"
    env = SimHexapodJointWalkEnv(cfg=cfg, params=SimServoParams.from_cfg(cfg),
                                  randomize=False, episode_seconds=1., seed=0)
    try:
        obs, info = env.reset(seed=0)
        canonical = np.deg2rad(walk_start_pose_degrees())
        expected = build_obs(cfg, env._state, canonical, env._prev_action,
                             goal=env._current_goal(), tilt_ref=env._tilt_ref0)
        np.testing.assert_allclose(obs[:18], expected[:18])
        np.testing.assert_allclose(info["observation_q_nominal_deg"],
                                    np.rad2deg(canonical))
        # Physical references retain the passive settled pose, which differs
        # from the canonical observation reference under loaded contacts.
        assert np.max(np.abs(env._q_nom - canonical)) > 1e-3
        np.testing.assert_array_equal(env._cmd, env._q_nom)
        np.testing.assert_array_equal(env.safety._last_safe, env._q_nom)
    finally:
        env.close()
