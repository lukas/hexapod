"""Geometric mechanics only: no dynamics or hardware qualification."""
import numpy as np
import pytest

from hexapod_core.hardware_envelope import clip_robot_abs
from hexapod_core.joint_frame import joint_index, robot_abs_to_servo_relative
from rl_move.sim.five_support_lower import plan
from rl_move.sim.servo_model import build_model


@pytest.fixture(scope="module")
def model():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
        return build_model(source="mesh_mjx", fixed_base=True, mesh_visuals=False)


def entry(hip=20.0390625, knee_abs=103.271484375):
    q = np.zeros(18)
    for leg in range(6):
        q[joint_index(leg, "hip")] = np.deg2rad(hip)
        q[joint_index(leg, "knee")] = np.deg2rad(knee_abs)
    return q


def test_single_foot_relocation_then_fixed_foot_descent(model, monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    samples = plan(model, entry())
    from rl_move.sim.cart_foot_decode import CartFootDecoder
    decoder = CartFootDecoder(model, entry(), np.ones(3))
    previous = samples[0]
    lifted = []
    for sample in samples[1:]:
        np.testing.assert_allclose(sample.q_rad, clip_robot_abs(sample.q_rad, -50, 123, radians=True), atol=1e-10)
        delta = sample.feet_local_m - previous.feet_local_m
        world_delta = np.stack([R.T @ delta[i] for i, R in enumerate(decoder._R)])
        world_delta += sample.body_offset_m - previous.body_offset_m
        if sample.active_leg is not None:
            support = [i for i in range(6) if i != sample.active_leg]
            np.testing.assert_array_equal(delta[support], 0.)
            if sample.phase.endswith(":lift") and sample.boundary:
                lifted.append(sample.active_leg)
        elif sample.phase == "fixed_feet_descent":
            np.testing.assert_allclose(delta[:, :2], 0., atol=1e-14)
            np.testing.assert_allclose(delta[:, 2], delta[0, 2], atol=1e-14)
            np.testing.assert_allclose(world_delta, 0., atol=1e-14)
        elif sample.phase.endswith((":support_shift", ":center_body")):
            np.testing.assert_allclose(world_delta, 0., atol=1e-14)
        previous = sample
    assert lifted == [0, 3, 1, 4, 2, 5]
    assert samples[-1].phase == "supported_settle"
    # A branch change cannot hide behind endpoint-only feasibility checks.
    hinges = np.array([robot_abs_to_servo_relative(s.q_rad) for s in samples])
    assert np.max(np.abs(np.diff(hinges, axis=0))) < np.deg2rad(1)
    # The final min-jerk displacement shrinks toward zero at touchdown.
    place = [s for s in samples if s.phase == "leg0:place"]
    assert np.linalg.norm(place[-1].feet_local_m - place[-2].feet_local_m) < 1e-5


def test_near_cap_entry_cannot_silently_acquire_airborne_foot(model):
    with pytest.raises(ValueError, match="margin"):
        plan(model, entry(-20.7421875, 102.216796875))


@pytest.mark.parametrize("kwargs", [{"lift_m": 0}, {"drop_m": .3},
                                    {"radius_m": .12}, {"dt": .2},
                                    {"shift_s": .1}, {"support_shift_m": float("nan")}])
def test_invalid_or_unreachable_complete_path_is_refused(model, kwargs):
    with pytest.raises(ValueError):
        plan(model, entry(), **kwargs)
