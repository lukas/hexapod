"""Mechanics of opt-in physical lift qualification for the existing gap charge."""
from types import SimpleNamespace

import numpy as np
import pytest

from rl_move.config import load_config
from rl_move.sim.walk_task import SimHexapodJointWalkEnv
from rl_move.sim.walk_env_init import reset_reward_bookkeeping
from rl_move.sim.walk_reward_stepevent import step_event_package


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh")
    cfg = load_config()
    cfg["control"]["hz"] = 50
    cfg["reward"] = {}
    item = SimHexapodJointWalkEnv(cfg, seed=0)
    yield item
    item.close()


def tick(env, step, *, on=True, x=0., z=0., speed=.06, excluded=False):
    env._step_i = step
    env.data.sensordata[env._touch_adr] = 2.
    env.data.sensordata[env._touch_adr[0]] = 2. if on else 0.
    env.data.xpos[env._pad_bids[0]] = [x, 0., z]
    info = {}
    step_event_package(env, along=speed, g_duty=0., g_gait=0.,
        g_lsratio=0., g_ratio=0., g_ratio_swingfloor=0., g_swing=0.,
        g_swinggap=10., g_swinit=0.,
        goal=SimpleNamespace(vx_ref=speed, vy_ref=0.), info=info,
        lift=[0] if excluded else [], reward=0., s_ref=speed)
    return info


def flight(env, *, air_ticks, rise_m, stride_m=.02, excluded=False):
    tick(env, 0)
    for i in range(1, air_ticks+1):
        tick(env, i, on=False, z=rise_m)
    return tick(env, air_ticks+1, x=stride_m, excluded=excluded)


@pytest.mark.parametrize("air_ticks,rise_m,qualified", [
    (5, .006, False),   # enough clearance, insufficient airtime
    (6, .004, False),   # enough airtime, insufficient clearance
    (6, .005, True),    # exact inclusive boundaries
    (8, .008, True),
])
def test_gap_requires_both_airtime_and_measured_rise(env, air_ticks, rise_m, qualified):
    env.cfg["reward"].update(walk_leg_swing_gap_min_air_s=.12,
                             walk_leg_swing_gap_min_rise_mm=5.)
    info = flight(env, air_ticks=air_ticks, rise_m=rise_m)
    assert bool(info["walk_swing_gap_qualified_count"]) is qualified
    assert (env._swing_gap_s[0] == 0.) is qualified


def test_legacy_defaults_keep_two_tick_xy_qualification(env):
    assert flight(env, air_ticks=2, rise_m=0.)["walk_swing_gap_qualified_count"] == 1.
    reset_reward_bookkeeping(env)
    env.cfg["reward"].update(walk_leg_swing_gap_min_air_s=0.,
                             walk_leg_swing_gap_min_rise_mm=0.)
    assert flight(env, air_ticks=2, rise_m=0.)["walk_swing_gap_qualified_count"] == 1.
    reset_reward_bookkeeping(env)
    assert flight(env, air_ticks=1, rise_m=.1)["walk_swing_gap_qualified_count"] == 0.


@pytest.mark.parametrize("stride,excluded", [(.009, False), (.02, True)])
def test_existing_stride_and_lift_exclusion_still_apply(env, stride, excluded):
    assert flight(env, air_ticks=8, rise_m=.01, stride_m=stride,
                  excluded=excluded)["walk_swing_gap_qualified_count"] == 0.


def test_ground_motion_and_zero_command_cannot_fake_lift(env):
    env.cfg["reward"]["walk_leg_swing_gap_min_rise_mm"] = 5.
    tick(env, 0, z=.02)
    for i in range(1, 7):
        tick(env, i, on=False, z=.023)  # 3 mm above the loaded reference
    assert tick(env, 7, x=.02)["walk_swing_gap_qualified_count"] == 0.
    before = env._swing_gap_s.copy()
    assert "walk_swing_gap_qualified_count" not in tick(env, 8, speed=0.)
    assert env._swing_gap_s == before


def test_reset_retires_previous_flight_and_snapshot_carries_new_state(env):
    flight(env, air_ticks=6, rise_m=.01)
    reset_reward_bookkeeping(env)
    assert env._liftoff_z == [None] * 6
    assert env._foot_prev_z == [None] * 6
    assert env._swing_peak_rise_m == [0.] * 6
    assert {"_liftoff_z", "_foot_prev_z", "_swing_peak_rise_m"} <= set(env.MJX_SNAPSHOT_EXTRA)


@pytest.mark.parametrize("value", [-1., float("nan"), float("inf")])
@pytest.mark.parametrize("key", ["walk_leg_swing_gap_min_air_s", "walk_leg_swing_gap_min_rise_mm"])
def test_invalid_threshold_rejected_before_training(monkeypatch, key, value):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh")
    cfg = load_config()
    cfg["reward"][key] = value
    with pytest.raises(ValueError, match="finite and nonnegative"):
        SimHexapodJointWalkEnv(cfg, seed=0)
