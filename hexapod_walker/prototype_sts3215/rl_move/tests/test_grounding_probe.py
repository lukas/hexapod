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
