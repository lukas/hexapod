"""Mechanics of max versus opt-in mean per-leg swing-gap prices."""
from types import SimpleNamespace

import pytest

from rl_move.sim.walk_reward_gates import leg_swinggap_charge


def charge(gaps, aggregation=None, speed=.06, cap=4.):
    reward = {"walk_leg_swing_gap_charge": 10.,
              "walk_leg_swing_gap_grace_s": 3.,
              "walk_leg_swing_gap_cap_s": cap}
    if aggregation is not None:
        reward["walk_leg_swing_gap_aggregation"] = aggregation
    env = SimpleNamespace(cfg={"reward": reward}, _swing_gap_s=gaps)
    info = {}
    _, value = leg_swinggap_charge(env, info, speed)
    return value, info


def test_absent_mode_is_bit_exact_legacy_max():
    gaps = [0., 3., 4., 8., 12., .1]
    default, default_info = charge(gaps)
    explicit, explicit_info = charge(gaps, "max")
    assert default == explicit == -40.
    assert default_info == explicit_info
    assert not any(key.startswith("reward_walk_leg_swing_gap_leg") for key in default_info)


def test_mean_unmasks_reset_when_another_leg_stays_capped():
    before = [8., 8., 0., 0., 0., 0.]
    after = [0., 8., 0., 0., 0., 0.]
    assert charge(before)[0] == charge(after)[0]
    value0, info0 = charge(before, "mean")
    value1, info1 = charge(after, "mean")
    assert value1 - value0 == pytest.approx(40/6)
    assert info1["reward_walk_leg_swing_gap_leg0"] == 0.
    assert info1["reward_walk_leg_swing_gap_leg1"] == info0["reward_walk_leg_swing_gap_leg1"]
    assert sum(info1[f"reward_walk_leg_swing_gap_leg{i}"] for i in range(6)) == value1


def test_cap_is_per_leg_and_all_stuck_bound_is_preserved():
    assert charge([100.] * 6, "mean")[0] == pytest.approx(charge([100.] * 6)[0])
    assert charge([100., 0., 0., 0., 0., 0.], "mean")[0] == pytest.approx(-40/6)
    assert charge([3.] * 6, "mean")[0] == 0.
    assert charge([4., 5., 3., 0., 0., 0.], "mean", cap=0.)[0] == -5.


def test_zero_reference_never_charges_either_mode():
    for mode in ("max", "mean"):
        value, info = charge([100.] * 6, mode, speed=0.)
        assert value == 0.
        assert info == {}


def test_unknown_aggregation_is_not_a_silent_fallback():
    with pytest.raises(ValueError, match="max or mean"):
        charge([8.] * 6, "median")
