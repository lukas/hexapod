from types import SimpleNamespace

import numpy as np
import pytest

from rl_move.sim.balance_reset import reset_plant_contract, settle_explicit_plant_hold
from hexapod_core.joint_frame import (
    robot_abs_rad_to_mujoco_rel_rad, mujoco_rel_rad_to_robot_abs_rad)


WIDE = [0., 11.162109375, 81.03515625] * 6


def test_default_plant_contract_retains_existing_factory_and_constructor():
    legacy = np.arange(18.)
    q, preserve = reset_plant_contract({}, None, lambda: legacy)
    assert q is legacy
    assert preserve is False
    q, preserve = reset_plant_contract({}, WIDE, lambda: pytest.fail("factory"))
    np.testing.assert_array_equal(q, WIDE)
    assert preserve is False


@pytest.mark.parametrize("reset", [
    {"preserve_plant_goal": True},
    {"plant_deg": WIDE, "preserve_plant_goal": "false"},
    {"plant_deg": WIDE, "preserve_plant_goal": float("nan")},
    {"plant_deg": WIDE[:-1]},
    {"plant_deg": [float("nan")] * 18},
    {"plant_deg": [0., -60., 100.] * 6},
])
def test_explicit_plant_rejects_invalid_contract(reset):
    with pytest.raises(ValueError):
        reset_plant_contract({"reset": reset,
                              "safety": {"hip_min_deg": -52.,
                                         "knee_hinge_max_deg": 125.}},
                             None, lambda: np.zeros(18))


def test_conflicting_plant_arguments_are_not_silently_overridden():
    with pytest.raises(ValueError, match="conflicts"):
        reset_plant_contract({"reset": {"plant_deg": WIDE}},
                             np.zeros(18), lambda: np.zeros(18))


def test_nominal_settle_keeps_goal_separate_from_sagged_position():
    initial = robot_abs_rad_to_mujoco_rel_rad(np.deg2rad(WIDE))
    physical = initial.copy()
    physical[1] -= .1
    profile = SimpleNamespace(reset=lambda q: setattr(profile, "target", q.copy()))
    env = SimpleNamespace(_plant_deg=np.array(WIDE), _profile=profile,
        _logical_to_mujoco_q=robot_abs_rad_to_mujoco_rel_rad,
        _mujoco_to_logical_q=mujoco_rel_rad_to_robot_abs_rad,
        data=SimpleNamespace(qpos=physical.copy()), _qadr=np.arange(18))
    settles = []
    env._settle = lambda seconds: settles.append(seconds)
    settle_explicit_plant_hold(env)
    assert settles == [1.2]
    np.testing.assert_array_equal(env.data.qpos, physical)
    np.testing.assert_allclose(env._cmd, np.deg2rad(WIDE), rtol=0, atol=1e-15)
    np.testing.assert_allclose(profile.target, initial, rtol=0, atol=1e-15)
    np.testing.assert_array_equal(env._q_nom, mujoco_rel_rad_to_robot_abs_rad(physical))
    assert env._q_nom[1] != env._cmd[1]


def test_explicit_plant_goal_reaches_reset_slew_seed(monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh")
    from rl_move.config import load_config
    from rl_move.sim.walk_task import SimHexapodJointWalkEnv
    cfg = load_config()
    cfg["reset"] = {"plant_deg": WIDE, "preserve_plant_goal": True}
    env = SimHexapodJointWalkEnv(cfg=cfg, randomize=False, episode_seconds=1)
    try:
        env.set_goal_mix({"walk": 1.})
        _, info = env.reset(seed=11)
        goal = np.deg2rad(WIDE)
        np.testing.assert_allclose(env._cmd, goal, rtol=0, atol=1e-15)
        np.testing.assert_array_equal(env.safety._last_safe, env._cmd)
        np.testing.assert_allclose(env._profile.target,
            robot_abs_rad_to_mujoco_rel_rad(goal), rtol=0, atol=1e-15)
        assert info["reset_goal_source"] == "explicit_nominal_plant"
        np.testing.assert_allclose(info["reset_held_goal_deg"], WIDE)
        np.testing.assert_allclose(info["reset_encoder_deg"],
                                   np.rad2deg(env._state.joint_position))
    finally:
        env.close()
