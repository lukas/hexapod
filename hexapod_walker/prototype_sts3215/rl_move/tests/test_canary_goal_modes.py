"""Canary capability follows the real sampler, without physics rollouts."""
from types import SimpleNamespace

import numpy as np
import pytest

from rl_move.sim.goal_task import GoalGenerator, SimHexapodGoalEnv
from rl_move.sim.walk_task import SimHexapodJointWalkEnv
from rl_move.sim import train_ppo_sim as trainer


def _sampler_env(env_cls):
    env = object.__new__(env_cls)
    env.cfg = {}
    env._goal_gen = GoalGenerator({})
    env.episode_steps = 1500
    env.dt = .02
    env.rng = np.random.default_rng(0)
    env._sample_walk = lambda: SimpleNamespace(mode="walk")
    return env


@pytest.mark.parametrize("env_cls,walk_cases", [
    (SimHexapodGoalEnv, set()),
    (SimHexapodJointWalkEnv, {"walk_fwd_a", "walk_fwd_b"}),
])
def test_canaries_use_sampler_contract_with_injected_walk_attribute(
        monkeypatch, env_cls, walk_cases):
    env = _sampler_env(env_cls)
    env._goal_gen.p_walk = 0.0  # formerly enough to create NaN probabilities
    sampled, walked = [], []

    def reset(*, seed):
        env.rng = np.random.default_rng(seed)
        traj = env._sample_goal()  # real stance/walk sampling dispatch
        sampled.append((seed, traj.mode))
        return np.zeros(1), {}

    env.reset = reset
    env.step = lambda _action: (np.zeros(1), 0., False, True,
                               {"height_err_mm": 0.})
    monkeypatch.setattr(trainer, "_run_walk_canary",
                        lambda *_: walked.append(sampled[-1]) or True)
    result = trainer._run_canaries(env, lambda _obs: np.zeros(1))
    expected = {case for case, mode, _, _ in trainer.CANARY_CASES
                if mode != "walk"} | walk_cases
    assert set(result) == expected
    assert {"rise_flat_a", "rise_bridge_a", "rise_crouch_a",
            "lower_a", "hold_a"} <= result.keys()
    assert [seed for seed, _ in walked] == ([6001, 6002] if walk_cases else [])
    assert all(mode in env.GOAL_MODES for _, mode in sampled)
    assert env._goal_gen.force_rise_start is None


@pytest.mark.parametrize("env_cls", [SimHexapodGoalEnv, SimHexapodJointWalkEnv])
@pytest.mark.parametrize("weight", [0., -1., float("nan"), float("inf")])
def test_invalid_supported_goal_weights_fail_clearly(env_cls, weight):
    env = _sampler_env(env_cls)
    for mode in env.GOAL_MODES:
        setattr(env._goal_gen, f"p_{mode}", 0.)
    env._goal_gen.p_hold = weight
    with pytest.raises(ValueError, match="positive total weight across supported modes"):
        env._sample_goal()


def test_goal_mix_ignores_unsupported_zero_and_rejects_positive_mode():
    env = _sampler_env(SimHexapodGoalEnv)
    env.set_goal_mix({"rise": .9, "hold": .1, "walk": 0.})
    assert not hasattr(env._goal_gen, "p_walk")
    assert env._goal_gen.p_rise == .9
    with pytest.raises(ValueError, match="unsupported goal mode 'walk'"):
        env.set_goal_mix({"walk": 1.})
    with pytest.raises(ValueError, match="unsupported goal mode 'walk'"):
        env._goal_gen.sample(env.rng, 1501, .02, force_mode="walk")


def test_periodic_eval_does_not_add_unsupported_zero_weight_modes(monkeypatch):
    env = _sampler_env(SimHexapodGoalEnv)
    env._goal_gen.p_walk = 0.
    sampled = []

    def rollout(actual, *_):
        sampled.append(actual._sample_goal().mode)
        return {"return_mean": 0., "survived": 1, "episodes": 1}

    monkeypatch.setattr(trainer, "_rollout_stats", rollout)
    monkeypatch.setattr(trainer, "_rise_split_stats", lambda *_: {})
    monkeypatch.setattr(trainer, "_roll_trap_stats", lambda *_, **__: dict.fromkeys(
        ("pass_frac", "trapped_frac", "max_roll_deg", "end_roll_deg",
         "speed_frac", "legs_cycling", "tau_peak_nm"), 0.))
    payload, _ = trainer._run_periodic_eval(
        env, lambda _: np.zeros(1), SimpleNamespace(goal_mix="walk=0,lower=.1"),
        SimHexapodGoalEnv, 0, per_mode=1)
    assert "walk" not in sampled
    assert "lower" in sampled
    assert "SCORE/walk_total_reward" not in payload


def test_mode_contract_preserves_existing_sampling_order():
    gen = GoalGenerator({})
    names = ("hold", "lean", "track", "unload", "raise", "rise", "lower", "quad")
    probs = np.array([getattr(gen, f"p_{mode}") for mode in names])
    for seed in range(16):
        expected = np.random.default_rng(seed).choice(names, p=probs/probs.sum())
        assert gen.sample(np.random.default_rng(seed), 1501, .02).mode == expected
