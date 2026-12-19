"""Drive reference lifetime and entry targets shared with simulator callers."""
import numpy as np
import pytest

from rl_move.drive_entry import capture_drive_reference, blend_drive_target


def test_reference_capture_is_independent_of_live_feedback_and_recapture():
    feedback = np.array([0.2, -0.3, 0.4])
    reference = capture_drive_reference(feedback)
    feedback[:] = [0.5, 0.6, -0.7]
    next_reference = capture_drive_reference(feedback)
    np.testing.assert_array_equal(reference, [0.2, -0.3, 0.4])
    np.testing.assert_array_equal(next_reference, feedback)
    next_reference[:] = 0
    np.testing.assert_array_equal(feedback, [0.5, 0.6, -0.7])


@pytest.mark.parametrize(('elapsed', 'expected'), [
    (-0.1, [1., -2.]), (0., [1., -2.]), (.75, [3., 2.]),
    (1.5, [5., 6.]), (2., [5., 6.]),
])
def test_entry_blend_boundaries(elapsed, expected):
    last_safe = np.array([1., -2.])
    decoded = np.array([5., 6.])
    actual = blend_drive_target(last_safe, decoded, elapsed, 1.5)
    np.testing.assert_array_equal(actual, expected)
    np.testing.assert_array_equal(last_safe, [1., -2.])
    np.testing.assert_array_equal(decoded, [5., 6.])


def test_each_blend_uses_latest_safe_command_not_captured_entry():
    decoded = np.array([5., 6.])
    old_safe = np.array([1., -2.])
    latest_safe = np.array([2., 1.])
    np.testing.assert_array_equal(
        blend_drive_target(old_safe, decoded, .75, 1.5), [3., 2.])
    np.testing.assert_array_equal(
        blend_drive_target(latest_safe, decoded, .75, 1.5), [3.5, 3.5])


@pytest.mark.parametrize('ramp_s', [0., -1.])
def test_disabled_entry_preserves_decoded_target(ramp_s):
    decoded = np.array([5., 6.])
    assert blend_drive_target(np.zeros(2), decoded, 0., ramp_s) is decoded
