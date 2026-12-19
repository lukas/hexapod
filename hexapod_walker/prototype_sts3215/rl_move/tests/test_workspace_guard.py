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


@pytest.mark.parametrize('renewal', ['sparse', 'clustered'])
def test_invalid_renewal_retains_current_support_but_never_lost_support(
        scene, tmp_path, monkeypatch, renewal):
    guard = seeded(scene, tmp_path)
    detect = cv2.goodFeaturesToTrack

    def invalid_renewal(*args, **kwargs):
        points = detect(*args, **kwargs)
        if points is None or renewal == 'sparse':
            return None if points is None else points[:7]
        nearest = np.argsort(np.linalg.norm(points[:, 0]-points[0, 0], axis=1))
        clustered = points[nearest[:8]]
        assert len(clustered) == 8
        assert abs(cv2.contourArea(cv2.convexHull(clustered))) < .12 * guard.area
        return clustered

    monkeypatch.setattr(cv2, 'goodFeaturesToTrack', invalid_renewal)
    previous = guard.points.copy()
    # Real flow, fitting, mask, keyframe, background and workspace checks run.
    # Cross a keyframe refresh while the replacement detector stays invalid.
    for i in range(1, 6):
        stamp = 10.+i*.2
        result = guard.observe(scene[0](dx=2*i), stamp, received_unix_s=stamp+.01)
        assert result['accepted'], result
        assert result['feature_source'] == 'tracked_inliers'
        assert result['feature_count'] >= 8
        assert abs(cv2.contourArea(cv2.convexHull(guard.points))) >= .12 * guard.area
        assert result['point']['x'] == pytest.approx(240+2*i, abs=.7)
    assert guard.points[:, 0, 0].mean() > previous[:, 0, 0].mean()+8

    monkeypatch.setattr(cv2, 'goodFeaturesToTrack', detect)
    result = guard.observe(scene[0](dx=12), 11.2, received_unix_s=11.21)
    assert result['accepted'] and result['feature_source'] == 'replenished'

    monkeypatch.setattr(cv2, 'goodFeaturesToTrack', invalid_renewal)
    blank = np.zeros_like(scene[0]())
    for stamp in [11.3, 11.4]:
        result = guard.observe(blank, stamp, received_unix_s=stamp+.01)
        assert not result['accepted'] and result['point'] is None
    with pytest.raises(WorkspaceTrackingFault, match='three distinct'):
        guard.observe(blank, 11.5, received_unix_s=11.51)


@pytest.mark.parametrize('retained_failure', ['count', 'spread'])
def test_clustered_renewal_cannot_replace_invalid_masked_support(
        scene, tmp_path, monkeypatch, retained_failure):
    guard = seeded(scene, tmp_path)
    nearest = np.argsort(np.linalg.norm(guard.points[:, 0]-guard.points[0, 0], axis=1))
    clustered = guard.points[nearest[:8]].copy()
    assert abs(cv2.contourArea(cv2.convexHull(clustered))) < .12 * guard.area
    monkeypatch.setattr(guard, '_features', lambda *args: clustered.copy())
    # Incoming real-image flow remains well spread. Only its current points
    # inside the transported mask may be retained when renewal is invalid.
    guard.seed_mask.fill(0)
    kept = clustered[:7] if retained_failure == 'count' else clustered
    for point in kept[:, 0]:
        cv2.circle(guard.seed_mask, tuple(np.rint(point).astype(int)), 1, 255, -1)
    for stamp in [10.1, 10.2]:
        result = guard.observe(scene[0](), stamp, received_unix_s=stamp+.01)
        assert not result['accepted'] and result['point'] is None
        assert result['reason'] == 'renewed rigid-lid features are spatially clustered'
    with pytest.raises(WorkspaceTrackingFault, match='three distinct'):
        guard.observe(scene[0](), 10.3, received_unix_s=10.31)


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


def continuous(scene, tmp_path, *, review_changes=None):
    from rl_move.scripts.workspace_guard import ReviewedWorkspaceObserver
    frame, polygon = scene
    review = dict(reviewed=True, review_capture_unix_s=10.,
                  center_px=[240, 180], lid_polygon_px=polygon.tolist())
    review.update(review_changes or {})
    return ReviewedWorkspaceObserver(tmp_path, frame(),
        dict(capture_unix_s=10., received_unix_s=10.01), review,
        bounds_px=(100, 380, 80, 280), max_track_s=60.)


@pytest.mark.parametrize('changes', [dict(reviewed=False), dict(review_capture_unix_s=9.)])
def test_continuous_observer_requires_exact_owner_review(scene, tmp_path, changes):
    with pytest.raises(ValueError, match='exact reference'):
        continuous(scene, tmp_path, review_changes=changes)


def test_continuous_observer_carries_one_seed_and_refuses_noncurrent_evidence(scene, tmp_path):
    draw, polygon = scene
    texture = np.random.default_rng(20).integers(30, 180, (80, 80, 3), dtype=np.uint8)
    texture = cv2.GaussianBlur(texture, (3, 3), 0)
    def textured(dx=0, dy=0):
        frame = draw(dx=dx, dy=dy)
        frame[140+dy:220+dy, 200+dx:280+dx] = texture
        return frame
    scene = textured, polygon
    observer = continuous(scene, tmp_path)
    observer(scene[0](), 10.2, 10.21)
    original_seed = (tmp_path/'workspace-seed.json').read_bytes()
    previous_x = observer.require_current(10.22)['point']['x']
    for i in range(1, 6):
        stamp = 10.2+i*.2
        observer(scene[0](dx=2*i, dy=i), stamp, stamp+.01)
        current = observer.require_current(stamp+.02)
        assert current['capture_unix_s'] == stamp
        assert current['point']['x'] > previous_x
        previous_x = current['point']['x']
        assert observer.guard.seed_ts == 10.2
    assert (tmp_path/'workspace-seed.json').read_bytes() == original_seed
    # Same-source publication is explicitly the same evidence, not a fresh vote.
    observer(scene[0](dx=10, dy=5), 11.2, 11.24)
    assert observer.require_current(11.25)['capture_unix_s'] == 11.2
    with pytest.raises(WorkspaceTrackingFault, match='current accepted'):
        observer.require_current(12.21)
    observer.close()
    with pytest.raises(WorkspaceTrackingFault):
        observer.require_current(11.25)


def test_continuous_observer_never_substitutes_old_point_after_rejection(scene, tmp_path):
    observer = continuous(scene, tmp_path)
    observer(scene[0](), 10.2, 10.21)
    blank = np.zeros_like(scene[0]())
    for stamp in [10.3, 10.4]:
        observer(blank, stamp, stamp+.01)
        with pytest.raises(WorkspaceTrackingFault, match='no reseed'):
            observer.require_current(stamp+.02)
    with pytest.raises(WorkspaceTrackingFault, match='three distinct'):
        observer(blank, 10.5, 10.51)
    with pytest.raises(WorkspaceTrackingFault, match='latched'):
        observer(scene[0](), 10.6, 10.61)


def test_review_handoff_is_stationary_not_a_new_locator(scene, tmp_path):
    observer = continuous(scene, tmp_path)
    with pytest.raises(ValueError, match='stationary lid changed'):
        observer(scene[0](dx=7), 10.2, 10.21)
    assert not observer.seeded
    with pytest.raises(WorkspaceTrackingFault):
        observer.require_current(10.22)


def test_continuous_current_gate_rejects_out_of_order_publication(scene, tmp_path):
    observer = continuous(scene, tmp_path)
    observer(scene[0](), 10.2, 10.21)
    observer(scene[0](), 10.1, 10.22)
    with pytest.raises(WorkspaceTrackingFault):
        observer.require_current(10.23)


def test_stationary_attachment_retries_only_initial_corner_renewal(scene, tmp_path, monkeypatch):
    from rl_move.scripts import workspace_guard as module
    observer = continuous(scene, tmp_path)
    clock = [10.2]
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module.time, 'time', lambda: clock[0]+.02)
    monkeypatch.setattr(module.time, 'sleep', lambda dt: clock.__setitem__(0, clock[0]+dt))
    calls = []
    class Recorder:
        def observe_frames(self, callback):
            calls.append(clock[0])
            if len(calls) < 3:
                raise ValueError('fewer than eight rigid-lid features')
            callback(scene[0](), clock[0], clock[0]+.01)
    result = observer.attach_stationary(Recorder(), require_disarmed=lambda: None)
    assert result['accepted'] and len(calls) == 3
    assert observer.guard.seed_ts == clock[0]
    with pytest.raises(ValueError, match='unused active'):
        observer.attach_stationary(Recorder(), require_disarmed=lambda: None)


@pytest.mark.parametrize('reason,expected,calls_expected', [
    ('fewer than eight rigid-lid features', TimeoutError, 2),
    ('stationary lid changed geometry', ValueError, 1),
    ('insufficient background features', ValueError, 1),
])
def test_stationary_attachment_timeout_and_nonretryable_faults(
        scene, tmp_path, monkeypatch, reason, expected, calls_expected):
    from rl_move.scripts import workspace_guard as module
    observer = continuous(scene, tmp_path)
    clock, calls = [0.], []
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(module.time, 'sleep', lambda dt: clock.__setitem__(0, clock[0]+dt))
    class Recorder:
        def observe_frames(self, callback):
            calls.append(clock[0])
            raise ValueError(reason)
    with pytest.raises(expected):
        observer.attach_stationary(Recorder(), require_disarmed=lambda: None, timeout_s=.1)
    assert len(calls) == calls_expected and not observer.seeded
    with pytest.raises(WorkspaceTrackingFault):
        observer.require_current(10.22)


def test_stationary_attachment_checks_disarmed_before_each_retry(scene, tmp_path, monkeypatch):
    from rl_move.scripts import workspace_guard as module
    observer = continuous(scene, tmp_path)
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    checks, calls = [], []
    def require_disarmed():
        checks.append(True)
        if len(checks) == 2:
            raise RuntimeError('robot is armed')
    class Recorder:
        def observe_frames(self, callback):
            calls.append(True)
            raise ValueError('fewer than eight rigid-lid features')
    with pytest.raises(RuntimeError, match='robot is armed'):
        observer.attach_stationary(Recorder(), require_disarmed=require_disarmed)
    assert len(checks) == 2 and len(calls) == 1 and not observer.seeded


def test_failed_initial_attachment_never_installs_callback(tmp_path, monkeypatch):
    from rl_move.scripts.run_rl_walk_trial import HttpFrameRecorder
    from rl_move.scripts import run_rl_walk_trial as module
    recorder = HttpFrameRecorder(tmp_path/'test.mp4', tmp_path/'times.csv', 'unused')
    recorder.latest_frame = np.zeros((20, 20, 3), dtype=np.uint8)
    recorder.latest_frame_unix_s = recorder.latest_received_unix_s = 10.
    monkeypatch.setattr(module.time, 'time', lambda: 10.1)
    def reject(*args):
        raise ValueError('fewer than eight rigid-lid features')
    with pytest.raises(ValueError, match='eight'):
        recorder.observe_frames(reject)
    assert recorder.frame_observer is None and recorder.frame_observer_error is None
