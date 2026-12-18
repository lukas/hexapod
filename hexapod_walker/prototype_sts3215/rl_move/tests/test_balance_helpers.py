"""Support-plane arithmetic; no rollout or recorded robot state."""
import numpy as np
import pytest

from rl_move.sim.balance_helpers import deduplicate_support_planes


def _plane(tilt=0., height=0., contact="pad"):
    return dict(normal=[np.sin(tilt), 0., np.cos(tilt)],
                height_m=height, contacts=[contact])


def _box(half_width=.1):
    return np.array([[x, y, z] for x in [-half_width, half_width]
                     for y in [-half_width, half_width] for z in [0., .1]])


def test_coplanar_facets_union_support_without_false_pose_ambiguity():
    planes = [_plane(t, contact=f"retainer{i}")
              for i, t in enumerate(np.linspace(-1.4e-6, 1.4e-6, 13))]
    merged = deduplicate_support_planes(_box(), [0., 0., .05], planes)
    assert len(merged) == 1
    assert merged[0]["facet_count"] == 13
    assert merged[0]["contacts"] == [f"retainer{i}" for i in range(13)]
    assert merged[0]["minimum_clearance_m"] >= -1e-6
    assert merged[0]["margin_m"] > .09


def _wedge(slope, pivot=0.):
    vertices = np.array([[pivot + x, y, abs(x) * slope]
                         for x in [-1., 0., 1.] for y in [-1., 1.]])
    planes = [dict(normal=[sign * slope, 0., 1.],
                   height_m=sign * slope * pivot, contacts=[sign])
              for sign in [-1, 1]]
    return deduplicate_support_planes(vertices, [pivot, 0., 2.], planes)


def test_separated_normals_remain_distinct():
    assert len(_wedge(1e-5)) == 2


def test_separated_heights_remain_distinct_even_with_near_equal_normals():
    assert len(_wedge(2e-6, .5)) == 2


def test_near_duplicate_chain_cannot_merge_separated_endpoints():
    result = deduplicate_support_planes(_box(.01), [0., 0., .05],
                                        [_plane(t) for t in [8e-6, 0., 16e-6]])
    assert len(result) == 2


def test_normal_and_height_are_normalized_together():
    result = deduplicate_support_planes(_box() + [0., 0., .01], [0., 0., .05],
                                        [dict(normal=[0., 0., 2.], height_m=.02, contacts=[0])])
    assert result[0]["normal"] == [0., 0., 1.]
    assert result[0]["height_m"] == .01
    assert result[0]["minimum_clearance_m"] == pytest.approx(0.)


def test_union_cannot_hide_penetrating_duplicate():
    with pytest.raises(ValueError, match="penetrates"):
        deduplicate_support_planes(_box(), [0., 0., .05],
                                   [_plane(), _plane(height=2e-6)])


def test_union_requires_positive_com_support():
    with pytest.raises(ValueError, match="positive COM"):
        deduplicate_support_planes(_box(), [.2, 0., .05], [_plane()])


@pytest.mark.parametrize("normal,height", [([0., 0., 0.], 0.),
                                            ([np.nan, 0., 1.], 0.),
                                            ([0., 0., 1.], np.inf)])
def test_invalid_plane_rejected(normal, height):
    with pytest.raises(ValueError, match="finite nonzero"):
        deduplicate_support_planes(_box(), [0., 0., .05],
                                   [dict(normal=normal, height_m=height, contacts=[])])
