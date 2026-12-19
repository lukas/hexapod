"""Offline frame/limit mechanics; the historical lower planner remains rejected."""
import math
from types import SimpleNamespace

import numpy as np
import pytest

from hexapod_core.joint_frame import joint_index, robot_abs_to_servo_relative
from rl_move.sim import lower_sim as lower


def rad(value):
    return math.radians(value)


@pytest.mark.parametrize("hip,knee_abs,allowed", [
    (-30, 110, False),  # absolute 110 is below 125, but hinge 140 is not
    (-30, 95, True), (-30, 96, False),
    (20, 140, True),   # absolute angle above 125 can still have valid hinge 120
])
def test_envelope_limits_hinge_not_absolute_tibia(hip, knee_abs, allowed):
    assert lower._leg_within_envelope(rad(hip), rad(knee_abs), rad(-52), rad(125)) is allowed


@pytest.mark.parametrize("valid", [False, True])
def test_reachability_searches_apply_same_hinge_cap(valid):
    target = [0.0, 0.0]

    def solve(r, z):
        target[:] = r, z
        return rad(-30), rad(95 if valid else 110)

    fk = SimpleNamespace(solve=solve, fk=lambda *_: tuple(target))
    widest = lower.widest_radius(fk, -.1, rad(-52), rad(125), .2)
    lowest = lower.lowest_z(fk, .2, -.1, -.08, rad(-52), rad(125))
    assert (widest > .2) is valid
    assert lowest == pytest.approx(-.08 if valid else -.1)


class ToyFK:
    """Invertible geometry fixture; no physics or contact claims."""
    def fk(self, hip, knee):
        return .2, math.degrees(knee) / 1000

    def solve(self, r, z, seed=None):
        return rad(-30), rad(z * 1000)


def test_full_generated_path_and_glides_respect_hinge_cap(monkeypatch):
    # Contact/clearance is outside this frame regression. Real planners must
    # still pass their independent geometry/dynamics checks.
    monkeypatch.setattr(lower, "foot_path_min_clearance", lambda *a, **k: .01)
    start = lower.pose18(rad(-30), rad(80))
    frames = lower.plan(ToyFK(), (rad(-30), rad(80)), .09,
                        hip_min_deg=-52, knee_max_deg=125, press=0, style="six")
    unload = next(f for f in frames if f["phase"] == "E:unload")
    # Earlier candidates had absolute tibia <=125 but hinge >125.
    assert unload["q_deg"][joint_index(0, "knee")] == pytest.approx(94)
    trajectory, _ = lower.traj_from_frames(frames, start, .02)
    assert frames[-1]["phase"] == "E:zero"
    for q in [start, *trajectory]:
        hinge = robot_abs_to_servo_relative(q)
        assert all(hinge[joint_index(leg, "knee")] <= rad(125) + 1e-12 for leg in range(6))


def test_invalid_start_fails_before_geometry():
    fk = SimpleNamespace(fk=lambda *a: pytest.fail("invalid start must not reach FK"))
    with pytest.raises(ValueError, match="start stance.*HINGE"):
        lower.plan(fk, (rad(-30), rad(110)), .09, hip_min_deg=-52, knee_max_deg=125)


def test_invalid_generated_ik_is_not_clipped_or_exported():
    class BadIK(ToyFK):
        def solve(self, *a):
            return rad(-30), rad(110)
    with pytest.raises(ValueError, match="IK leg 0.*HINGE"):
        lower.plan(BadIK(), (rad(-30), rad(80)), .09, hip_min_deg=-52, knee_max_deg=125)


def test_no_airborne_unload_fails_instead_of_floor_height_fallback():
    with pytest.raises(RuntimeError, match="no airborne unload pose.*hinge"):
        lower.plan(ToyFK(), (rad(-30), rad(80)), .092,
                   hip_min_deg=-52, knee_max_deg=125, press=0, style="six")


@pytest.mark.parametrize("options", [
    {"knee_max_deg": math.nan}, {"hip_min_deg": math.inf},
    {"descent_s_per_m": 0}, {"r_end": math.nan}, {"style": "typo"},
])
def test_invalid_configuration_refuses_before_geometry(options):
    fk = SimpleNamespace(fk=lambda *a: pytest.fail("invalid config must not reach FK"))
    with pytest.raises(ValueError):
        lower.plan(fk, (rad(0), rad(80)), .09, **options)


def test_nonfinite_solver_pose_is_not_a_feasible_result():
    fk = SimpleNamespace(solve=lambda *a: (math.nan, rad(80)), fk=lambda *a: (.2, -.1))
    with pytest.raises(ValueError, match="finite robot-absolute"):
        lower.widest_radius(fk, -.1, rad(-52), rad(125), .2)
