"""Transition loaded-slip pricing mechanics; no policy rollouts or hardware."""
from types import SimpleNamespace

import numpy as np
import pytest

from rl_move.sim.balance_reward_hold import (
    transition_drag_config, transition_foot_drag_reward,
)


def _env(*, weight=10., deadband=None, mode="rise", dt=.02):
    reward = {} if weight is None else {"k_drag_trans": weight}
    if deadband is not None:
        reward["drag_trans_deadband_mps"] = deadband
    return SimpleNamespace(
        cfg={"reward": reward}, dt=dt, _goal_traj=SimpleNamespace(mode=mode),
        _touch_adr=list(range(6)), _pad_bids=list(range(6)),
        _tdrag_prev_xy=[None] * 6, _tdrag_prev_on=[False] * 6,
        data=SimpleNamespace(sensordata=np.ones(6), xpos=np.zeros((6, 3))),
    )


def _tick(env, reward=1.):
    parts = {}
    return transition_foot_drag_reward(env, parts, reward), parts


@pytest.mark.parametrize("mode", ["rise", "lower", "raise", "hold", "track", "lean", "unload", "quad"])
def test_stationary_loaded_feet_are_free(mode):
    env = _env(mode=mode, deadband=0.)
    _tick(env)
    value, parts = _tick(env)
    assert value == 1.
    assert parts["trans_drag_mm"] == 0.
    assert parts["reward_drag_trans"] == 0.


@pytest.mark.parametrize("load", [0., .5])
def test_unloaded_translation_and_touchdown_do_not_count_as_loaded_slide(load):
    env = _env(deadband=0.)
    env.data.sensordata[:] = load
    _tick(env)
    env.data.xpos[:, 0] += .1
    assert _tick(env)[0] == 1.
    env.data.sensordata[:] = 1.
    env.data.xpos[:, 0] += .1
    assert _tick(env)[0] == 1.  # touchdown has no continuously loaded interval
    env.data.xpos[:, 2] += .1
    assert _tick(env)[0] == 1.  # vertical movement is not tangential travel


@pytest.mark.parametrize("weight", [2., 7.])
@pytest.mark.parametrize("dt", [.01, .02, .04])
def test_loaded_tangential_slide_is_priced_per_metre_and_scales_with_coefficient(weight, dt):
    env = _env(weight=weight, dt=dt)
    _tick(env)
    env.data.xpos[0, :2] += [.003, .004]  # exactly five millimetres on one foot
    env.data.xpos[1, 0] += .002
    value, parts = _tick(env)
    assert parts["trans_drag_mm"] == pytest.approx(7.)
    assert parts["reward_drag_trans"] == pytest.approx(-weight * .007)
    assert value == pytest.approx(1. - weight * .007)


@pytest.mark.parametrize("weight", [None, 0.])
def test_default_off_preserves_metric_and_reward_without_new_price_key(weight):
    env = _env(weight=weight)
    _tick(env)
    env.data.xpos[0, 0] += .004
    value, parts = _tick(env)
    assert value == 1.
    assert parts == {"trans_drag_mm": 4.}
    assert transition_drag_config({}) == (0., .0125)


def test_explicit_zero_deadband_prices_slow_persistent_loaded_slip():
    default, zero = _env(), _env(deadband=0.)
    rewards, distances = [0., 0.], [0., 0.]
    for env in (default, zero):
        _tick(env)
    # Five mm/s is below the legacy 12.5 mm/s deadband, yet accumulates
    # 20 mm over four seconds. Price it when explicitly requested.
    for _ in range(200):
        for i, env in enumerate((default, zero)):
            env.data.xpos[0, 0] += .0001
            value, parts = _tick(env, reward=0.)
            rewards[i] += value
            distances[i] += parts["trans_drag_mm"]
    assert rewards[0] == distances[0] == 0.
    assert distances[1] == pytest.approx(20.)
    assert rewards[1] == pytest.approx(-10. * .02)


def test_walk_is_not_double_priced_or_banked_for_the_next_transition():
    env = _env(deadband=0.)
    _tick(env)
    env._goal_traj.mode = "walk"
    env.data.xpos[:, 0] += .5
    assert _tick(env) == (1., {})
    env._goal_traj.mode = "lower"
    assert _tick(env)[0] == 1.
    env.data.xpos[0, 0] += .001
    assert _tick(env)[0] == pytest.approx(.99)


def test_curl_only_pretraining_keeps_the_loaded_slip_price():
    from rl_move.sim.balance_reward_rise import rise_curl_only_pretrain_reward
    env = _env()
    env._is_rise = True
    env.cfg["reward"]["rise_curl_pretrain"] = 1.
    _tick(env)
    env.data.xpos[0, 0] += .004
    reward, parts = _tick(env, reward=2.)
    parts["reward_rise_finish"] = 2.
    reward = rise_curl_only_pretrain_reward(env, parts, reward)
    assert parts["reward_rise_finish"] == 0.
    assert parts["reward_drag_trans"] == pytest.approx(-.04)
    assert reward == pytest.approx(-.04)


@pytest.mark.parametrize("key", ["k_drag_trans", "drag_trans_deadband_mps"])
@pytest.mark.parametrize("value", [-1., float("nan"), float("inf"), None, "invalid", True])
def test_bad_configuration_fails_before_model_construction(monkeypatch, key, value):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh")
    from rl_move.sim import sim_env
    monkeypatch.setattr(sim_env, "build_model", lambda **_: pytest.fail("invalid reward reached model construction"))
    with pytest.raises(ValueError, match=key):
        sim_env.SimHexapodBalanceEnv(cfg={"reward": {key: value}})


def test_enabled_price_rejects_missing_measurement_instead_of_silently_ignoring_it():
    env = _env()
    env._touch_adr[0] = -1
    with pytest.raises(ValueError, match="touch sensors and pad bodies"):
        _tick(env)


def test_real_environment_step_returns_the_configured_reward_difference(monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh")
    from rl_move.config import load_config
    from rl_move.sim.joint_task import SimHexapodJointGoalEnv

    cfg = load_config()
    cfg["goal"].update({"p_" + mode: float(mode == "hold") for mode in
                        ("hold", "lean", "track", "unload", "raise", "rise", "lower", "quad")})
    env = SimHexapodJointGoalEnv(cfg=cfg, seed=0, mesh_visuals=False)
    try:
        def sample(weight):
            env.cfg["reward"]["k_drag_trans"] = weight
            env.reset(seed=0)
            # Supply a deterministic post-physics contact interval to the
            # real step/reward path; no measured policy outcome is pinned.
            env._tdrag_prev_xy = [env.data.xpos[b, :2].copy() for b in env._pad_bids]
            env._tdrag_prev_xy[0][0] -= .004
            env._tdrag_prev_on = [True] * 6
            env.data.sensordata[env._touch_adr] = 1.
            # Reset settling runs real MuJoCo. Freeze only this one control
            # tick so both reward samples receive exactly the same input.
            with monkeypatch.context() as patch:
                patch.setattr(env, "_advance", lambda **_: None)
                return env.step(np.zeros(env.action_space.shape))

        off, on = sample(0.), sample(10.)
        assert off[4]["trans_drag_mm"] == on[4]["trans_drag_mm"] == pytest.approx(4.)
        assert on[4]["reward_drag_trans"] == pytest.approx(-.04)
        assert on[1] - off[1] == pytest.approx(-.04)
        assert np.array_equal(off[0], on[0])
    finally:
        env.close()
