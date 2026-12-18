"""Stop-target reward mechanics: no physics rollout or motor command override."""
from types import SimpleNamespace

import numpy as np
import pytest

from rl_move.sim.walk_reward_charges import init_stop_target, stop_charges


TARGET = [0.0, 11.162109375, 81.03515625] * 6


def make_env(reward=None):
    env = SimpleNamespace(
        cfg={"reward": reward or {}}, dt=.02, _yaw_cmd=True,
        safety=SimpleNamespace(envelope_deg=(-52., 125.)),
        _walk_stop_cmd_s=0., _cmd=np.deg2rad(TARGET),
        _state=SimpleNamespace(joint_position=np.deg2rad(TARGET)))
    init_stop_target(env)
    return env


def charge(env, speed=0., yaw=0.):
    info = {}
    result = stop_charges(env, SimpleNamespace(wz_ref=yaw), info, 3.25, speed, np.zeros(2))
    return result, info


def enabled(**extra):
    return {"k_walk_stop_target": 2., "walk_stop_target_deg": TARGET, **extra}


@pytest.mark.parametrize("k", [-1., float("nan"), float("inf"), "bad", None])
def test_invalid_coefficient_refused(k):
    with pytest.raises(ValueError, match="k_walk_stop_target"):
        make_env(enabled(k_walk_stop_target=k))


@pytest.mark.parametrize("target", [None, [0.] * 17, [float("nan")] * 18, "bad"])
def test_enabled_requires_explicit_finite_18_joint_target(target):
    with pytest.raises(ValueError, match="walk_stop_target_deg"):
        make_env(enabled(walk_stop_target_deg=target))


@pytest.mark.parametrize("target", [[0., 0., 140.] * 6, [0., -60., 50.] * 6])
def test_target_refuses_active_envelope_without_clipping(target):
    with pytest.raises(ValueError, match="envelope"):
        make_env(enabled(walk_stop_target_deg=target))


def test_target_refuses_servo_axis_limit():
    with pytest.raises(ValueError):
        make_env(enabled(walk_stop_target_deg=[90., 10., 80.] * 6))


@pytest.mark.parametrize("reward", [{}, {"k_walk_stop_target": 0.}])
def test_default_off_is_exact_and_does_not_read_commands(reward):
    env = make_env(reward)
    del env._cmd, env._state
    assert charge(env) == (3.25, {})
    assert env._walk_stop_cmd_s == 0.


def test_charge_uses_applied_target_not_encoder_and_never_rewrites_either():
    env = make_env(enabled())
    env._cmd[1] += np.deg2rad(1.)
    env._state.joint_position[1] += np.deg2rad(7.)
    command, measured = env._cmd.copy(), env._state.joint_position.copy()
    reward, info = charge(env)
    assert reward == pytest.approx(3.25 - 2. * np.deg2rad(1.) ** 2)
    assert info["walk_stop_target_error_max_deg"] == pytest.approx(1.)
    assert info["walk_stop_encoder_error_max_deg"] == pytest.approx(7.)
    assert info["walk_stop_target_error_rms_deg"] == pytest.approx(1. / np.sqrt(18))
    assert info["walk_stop_encoder_error_rms_deg"] == pytest.approx(7. / np.sqrt(18))
    np.testing.assert_array_equal(env._cmd, command)
    np.testing.assert_array_equal(env._state.joint_position, measured)


def test_matching_target_has_zero_charge_even_when_encoder_lags():
    env = make_env(enabled())
    env._state.joint_position[1] -= np.deg2rad(6.)
    reward, info = charge(env)
    assert reward == 3.25
    assert info["reward_walk_stop_target"] == 0.
    assert info["walk_stop_encoder_error_max_deg"] == pytest.approx(6.)


def test_stop_only_timer_grace_and_movement_reset():
    env = make_env(enabled(walk_stop_grace_s=.04))
    env._cmd[1] += np.deg2rad(2.)
    first, info = charge(env)
    assert info["walk_stop_target_grace_mult"] == .5
    assert first == pytest.approx(3.25 - np.deg2rad(2.) ** 2)
    _, info = charge(env)
    assert info["walk_stop_target_grace_mult"] == 1.
    assert charge(env, speed=.05) == (3.25, {})
    assert env._walk_stop_cmd_s == 0.
    assert charge(env, yaw=.2) == (3.25, {})


def test_shared_stop_timer_advances_once_with_existing_speed_charge():
    env = make_env(enabled(k_walk_stop_charge=1., walk_stop_grace_s=.04))
    _, info = charge(env)
    assert env._walk_stop_cmd_s == .02
    assert info["walk_stop_grace_mult"] == info["walk_stop_target_grace_mult"] == .5
