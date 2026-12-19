"""Image mechanics only; no recordings, devices or physics."""
import cv2
import numpy as np
import pytest

from rl_move.scripts.workspace_guard import WorkspaceGuard, WorkspaceTrackingFault


@pytest.fixture
def scene():
    rng = np.random.default_rng(9)
    background = rng.integers(30, 150, (480, 640, 3), dtype=np.uint8)
    background = cv2.GaussianBlur(background, (3, 3), 0)
    texture = np.full((80, 80, 3), 50, np.uint8)
    for yy in range(8, 78, 12):
        for xx in range(8, 78, 12):
            value = int(rng.integers(90, 150))
            cv2.circle(texture, (xx, yy), 3, (value, value, value), -1)
    polygon = np.array([[200, 140], [280, 140], [280, 220], [200, 220]])

    def image(dx=0, dy=0, brightness=1.):
        frame = background.copy()
        frame[140+dy:220+dy, 200+dx:280+dx] = texture
        return np.clip(frame.astype(float)*brightness, 0, 255).astype(np.uint8)

    return image, polygon


def seeded(scene, tmp_path, **kwargs):
    image, polygon = scene
    guard = WorkspaceGuard(tmp_path/'observations.jsonl', bounds_px=(100, 380, 80, 280),
                           max_track_s=kwargs.pop('max_track_s', 15.), **kwargs)
    guard.seed(image(), 10., received_unix_s=10.01, lid_polygon_px=polygon,
               center_px=(240, 180), inner_radius_px=(15, 15))
    return guard


def test_tracks_texture_through_color_and_brightness_change(scene, tmp_path):
    guard = seeded(scene, tmp_path)
    image, _ = scene
    for i in range(1, 5):
        frame = image(dx=3*i, dy=-i, brightness=1.6 if i >= 2 else 1.)
        # Source is not constrained to the retired purple HSV band.
        result = guard.observe(frame, 10.+i*.2, received_unix_s=10.+i*.2+.02)
        assert result['accepted'], result
        assert result['point']['x'] == pytest.approx(240+3*i, abs=.7)
        assert result['point']['y'] == pytest.approx(180-i, abs=.7)


def test_three_distinct_losses_latch_and_never_return_old_safe_point(scene, tmp_path):
    guard = seeded(scene, tmp_path)
    blank = np.zeros_like(scene[0]())
    result = guard.observe(blank, 10.1, received_unix_s=10.11)
    assert result['point'] is None and not result['accepted'] and guard.bad == 1
    for stamp in [10.1, 10., 10.1]:
        duplicate = guard.observe(blank, stamp, received_unix_s=10.2)
        assert not duplicate['fresh'] and not duplicate['accepted'] and guard.bad == 1
    guard.observe(blank, 10.2, received_unix_s=10.21)
    with pytest.raises(WorkspaceTrackingFault, match='three distinct'):
        guard.observe(blank, 10.3, received_unix_s=10.31)
    with pytest.raises(WorkspaceTrackingFault, match='latched'):
        guard.observe(scene[0](), 10.4, received_unix_s=10.41)


def test_good_identity_after_single_loss_resets_confirmations(scene, tmp_path):
    guard = seeded(scene, tmp_path)
    guard.observe(np.zeros_like(scene[0]()), 10.1, received_unix_s=10.11)
    result = guard.observe(scene[0](2), 10.2, received_unix_s=10.21)
    assert result['accepted'] and guard.bad == 0


@pytest.mark.parametrize('reason', ['ambiguous identity', 'outside workspace margin'])
def test_in_bounds_history_does_not_override_new_rejection(scene, tmp_path, monkeypatch, reason):
    guard = seeded(scene, tmp_path)
    def rejected(*args):
        raise ValueError(reason)
    monkeypatch.setattr(guard, '_candidate', rejected)
    for i in [1, 2]:
        result = guard.observe(scene[0](), 10+i*.1, received_unix_s=10+i*.1+.01)
        assert result['point'] is None and result['reason'] == reason
    with pytest.raises(WorkspaceTrackingFault):
        guard.observe(scene[0](), 10.3, received_unix_s=10.31)


def test_reviewed_seed_required_and_textureless_seed_rejected(scene, tmp_path):
    guard = WorkspaceGuard(None, bounds_px=(100, 380, 80, 280), max_track_s=15.)
    with pytest.raises(ValueError, match='Seed a reviewed'):
        guard.observe(scene[0](), 10., received_unix_s=10.1)
    with pytest.raises(ValueError, match='features'):
        guard.seed(np.zeros_like(scene[0]()), 10., received_unix_s=10.1,
                   lid_polygon_px=scene[1], center_px=(240, 180))


@pytest.mark.parametrize('kind', ['stale', 'future', 'size', 'reference_gap', 'duration'])
def test_invalid_fresh_frames_are_not_accepted(scene, tmp_path, kind):
    guard = seeded(scene, tmp_path, max_track_s=.15 if kind=='duration' else 15.)
    ts, received = 10.2, 10.21
    frame = scene[0]()
    if kind == 'stale': received = 12.
    if kind == 'future': received = 10.1
    if kind == 'size': frame = frame[:-1]
    if kind == 'reference_gap': ts, received = 11.2, 11.21
    result = guard.observe(frame, ts, received_unix_s=received)
    assert not result['accepted'] and result['point'] is None and guard.bad == 1


def test_finite_budgets_and_roi_contract(scene):
    with pytest.raises(ValueError):
        WorkspaceGuard(None, bounds_px=(2, 1, 3, 4), max_track_s=15.)
    guard = WorkspaceGuard(None, bounds_px=(100, 380, 80, 280), max_track_s=15.)
    with pytest.raises(ValueError, match='outside workspace'):
        guard.seed(scene[0](), 10., received_unix_s=10.01,
                   lid_polygon_px=[[40, 140], [140, 140], [140, 220], [40, 220]],
                   center_px=(90, 180))


def test_future_timestamp_cannot_poison_valid_frame_ordering(scene, tmp_path):
    guard = seeded(scene, tmp_path)
    bad = guard.observe(scene[0](), 1000., received_unix_s=10.1)
    assert not bad['source_fresh'] and bad['distinct_source'] and guard.last_ts == 10.
    repeated = guard.observe(scene[0](), 1000., received_unix_s=10.2)
    assert not repeated['distinct_source'] and guard.bad == 1
    result = guard.observe(scene[0](2), 10.3, received_unix_s=10.31)
    assert result['accepted'] and guard.last_ts == 10.3 and guard.bad == 0


def test_stale_timestamp_reports_distinct_but_not_fresh(scene, tmp_path):
    guard = seeded(scene, tmp_path)
    result = guard.observe(scene[0](), 10.2, received_unix_s=12.)
    assert result['distinct_source'] and not result['source_fresh'] and not result['fresh']
    assert guard.last_ts == 10.
