"""Frame-only workspace guard, seeded by an explicitly reviewed rigid-lid ROI.

Retires the experiment's HSV-only locator. No device, motion or reacquisition
API: call seed() on a reviewed image, then observe() with source AND receive
timestamps. A rejected observation has point=None; the previous safe point is
never returned as current evidence. Three distinct bad frames latch a fault.

Adjacent forward/backward KLT, RANSAC similarity and feature renewal reuse the
offline rigid-lid measurement. A short fixed keyframe checks composed drift;
floor features check camera motion. A caller-declared lifetime bounds tracking,
not statistical position uncertainty. Renewed identity remains conditional on
the reviewed ROI containing only the rigid lid, never legs or loose wires.
"""
from __future__ import annotations

import json
import math
import threading
import time
from collections import deque
from pathlib import Path

import cv2
import numpy as np


class WorkspaceTrackingFault(RuntimeError):
    """Three distinct rejected frames; caller must use its controlled stop."""


class ReviewedWorkspaceObserver:
    """Carry one reviewed stationary seed through a bounded recorded sequence.

    Reuses the existing review-to-current stationary fit, then never reseeds.
    The recorder owns error latching; the runner retains health, worker and
    motion admission. No camera, network, motion or automatic recovery calls.
    """

    def __init__(self, output: Path, reference_frame, reference_meta: dict,
                 review: dict, *, bounds_px, max_track_s: float,
                 max_review_delay_s: float = 60.):
        if (review.get('reviewed') is not True
                or review.get('review_capture_unix_s') != reference_meta['capture_unix_s']):
            raise ValueError('review must approve the exact reference source timestamp')
        if not math.isfinite(max_review_delay_s) or not 0 < max_review_delay_s <= 60:
            raise ValueError('review handoff must be bounded to at most sixty seconds')
        self.output, self.reference_meta, self.review = Path(output), reference_meta, review
        self.max_review_delay_s = max_review_delay_s
        self.lock = threading.Lock()
        self.active, self.seeded = True, False
        self.latest_result = None
        self.latest_source = self.latest_received = None
        self.reference = WorkspaceGuard(None, bounds_px=bounds_px, max_track_s=max_track_s)
        self.reference.seed(reference_frame, reference_meta['capture_unix_s'],
            received_unix_s=reference_meta['received_unix_s'],
            lid_polygon_px=review['lid_polygon_px'], center_px=review['center_px'])
        self.guard = WorkspaceGuard(self.output / 'workspace-observations.jsonl',
                                    bounds_px=bounds_px, max_track_s=max_track_s)

    def __call__(self, frame, captured, received):
        with self.lock:
            if not self.active:
                return
            self.latest_source, self.latest_received = captured, received
            if not self.seeded:
                if not 0 <= captured-self.reference_meta['capture_unix_s'] <= self.max_review_delay_s:
                    raise ValueError('current seed is outside the reviewed handoff interval')
                gray = self.reference._gray(frame)
                if gray.shape != self.reference.seed_gray.shape:
                    raise ValueError('review/current source dimensions differ')
                matched = self.reference._candidate(gray, captured)
                matrix = matched['transform']
                center = (matrix @ np.r_[self.reference.center, 1])[:2]
                movement = float(np.linalg.norm(center-self.reference.center))
                angle = math.degrees(math.atan2(matrix[1, 0], matrix[0, 0]))
                if movement > 2.5 or abs(angle) > 3 or not .98 <= matched['scale'] <= 1.02:
                    raise ValueError('reviewed stationary lid changed geometry; obtain a new reviewed seed')
                polygon = self.reference.polygon @ matrix[:2, :2].T + matrix[:2, 2]
                result = self.guard.seed(frame, captured, received_unix_s=received,
                                        lid_polygon_px=polygon, center_px=center)
                if not cv2.imwrite(str(self.output / 'workspace-seed.png'), frame):
                    raise OSError('could not save the current workspace seed image')
                metadata = dict(capture_unix_s=captured, received_unix_s=received,
                    review_capture_unix_s=self.reference_meta['capture_unix_s'],
                    source_image='workspace-seed.png', review=self.review,
                    current_lid_polygon_px=polygon.tolist(), current_center_px=center.tolist(),
                    review_to_seed_transform=matrix.tolist(), center_shift_px=movement,
                    rotation_deg=angle, fit_rms_px=matched['residual'],
                    inliers=matched['inliers'], max_track_s=self.guard.max_track_s)
                (self.output / 'workspace-seed.json').write_text(json.dumps(metadata, indent=2)+'\n')
                self.seeded = True
            else:
                result = self.guard.observe(frame, captured, received_unix_s=received)
            if result.get('distinct_source'):
                self.latest_result = result

    def attach_stationary(self, recorder, *, require_disarmed, timeout_s: float = 1.) -> dict:
        """Bound initial attachment only; caller must keep the robot disarmed.

        A successful recorder attachment installs this observer exactly once.
        Subsequent loss never enters this method or reuses the reviewed image.
        """
        if not math.isfinite(timeout_s) or not 0 < timeout_s <= 1.:
            raise ValueError('stationary attachment budget must be at most one second')
        if self.seeded or not self.active:
            raise ValueError('stationary attachment requires an unused active observer')
        deadline = time.monotonic() + timeout_s
        attempts = []
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError('stationary seed attachment expired; no motion permitted')
                require_disarmed()
                if time.monotonic() >= deadline:
                    raise TimeoutError('stationary seed attachment expired; no motion permitted')
                try:
                    recorder.observe_frames(self)
                except ValueError as issue:
                    attempts.append(dict(capture_unix_s=self.latest_source, reason=str(issue)))
                    # Only corner renewal flicker before attachment is retryable.
                    # Identity, geometry, source freshness and recorder errors propagate.
                    if self.seeded or str(issue) != 'fewer than eight rigid-lid features':
                        raise
                    remaining = deadline-time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('stationary seed attachment expired; no motion permitted') from issue
                    time.sleep(min(.05, remaining))
                else:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('stationary seed attachment expired; no motion permitted')
                    return self.require_current(time.time())
        finally:
            (self.output / 'workspace-handoff.json').write_text(json.dumps(dict(
                timeout_s=timeout_s, attached=self.seeded, rejected_attempts=attempts), indent=2)+'\n')

    def require_current(self, now_unix_s: float) -> dict:
        """Decision-boundary evidence only; never refresh, reseed or authorize motion."""
        with self.lock:
            result = self.latest_result
            if (not self.active or not self.seeded or self.guard.stopped
                    or result is None or not result.get('accepted')
                    or self.latest_source != result['capture_unix_s']
                    or not math.isfinite(now_unix_s)
                    or any(not 0 <= now_unix_s-stamp <= self.guard.max_age_s
                           for stamp in (self.latest_source, self.latest_received))):
                raise WorkspaceTrackingFault('current accepted workspace identity required; no reseed permitted')
            return dict(result)

    def close(self):
        with self.lock:
            self.active = False


class WorkspaceGuard:
    def __init__(self, path: Path | None, *, bounds_px: tuple[float, float, float, float],
                 max_track_s: float,
                 max_age_s: float = 1., max_reference_gap_s: float = 1.,
                 ):
        """Bounds: xmin,xmax,ymin,ymax. Lifetime includes entry and stop wait."""
        bounds = np.asarray(bounds_px, dtype=float)
        if (bounds.shape != (4,) or not np.isfinite(bounds).all()
                or bounds[0] >= bounds[1] or bounds[2] >= bounds[3]):
            raise ValueError('Supply finite ordered workspace bounds')
        if not all(math.isfinite(v) and v > 0 for v in
                   (max_age_s, max_reference_gap_s, max_track_s)):
            raise ValueError('Tracking freshness and lifetime must be positive')
        self.path = Path(path) if path is not None else None
        self.bounds = bounds
        self.max_age_s, self.max_gap_s = max_age_s, max_reference_gap_s
        self.max_track_s = max_track_s
        self.last_ts = None
        self.bad = 0
        self.stopped = False
        self.seeded = False

    @staticmethod
    def _gray(frame):
        if (not isinstance(frame, np.ndarray) or frame.dtype != np.uint8
                or frame.ndim != 3 or frame.shape[2] != 3):
            raise ValueError('expected uint8 BGR source frame')
        # Keep optical flow independent of the retired hue/saturation band and
        # normalize local exposure changes before comparing image gradients.
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        return cv2.createCLAHE(clipLimit=2., tileGridSize=(16, 16)).apply(gray)

    @staticmethod
    def _features(gray, mask, *, background=False):
        points = cv2.goodFeaturesToTrack(gray, 200 if background else 100,
                                        .02 if background else .008,
                                        10 if background else 5,
                                        mask=mask, blockSize=5)
        if points is None or len(points) < (20 if background else 8):
            raise ValueError('insufficient background features' if background
                             else 'fewer than eight rigid-lid features')
        return points

    @staticmethod
    def _fit(reference, gray, points, *, minimum=6, label='adjacent lid'):
        kwargs = dict(winSize=(31, 31), maxLevel=4,
                      criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 40, .005))
        nxt, status, _ = cv2.calcOpticalFlowPyrLK(reference, gray, points, None, **kwargs)
        if nxt is None or status is None:
            raise ValueError(label+': optical flow unavailable')
        back, status2, _ = cv2.calcOpticalFlowPyrLK(gray, reference, nxt, None, **kwargs)
        if back is None or status2 is None:
            raise ValueError(label+': reverse optical flow unavailable')
        keep = ((status[:, 0] == 1) & (status2[:, 0] == 1)
                & (np.linalg.norm(back[:, 0] - points[:, 0], axis=1) < .8))
        x, y = points[keep, 0], nxt[keep, 0]
        if len(x) < minimum:
            raise ValueError(f'{label}: fewer than {minimum} forward/backward correspondences')
        matrix, inliers = cv2.estimateAffinePartial2D(
            x, y, method=cv2.RANSAC, ransacReprojThreshold=1.5,
            maxIters=3000, confidence=.995, refineIters=20)
        if matrix is None or inliers is None or int(inliers.sum()) < minimum:
            raise ValueError(f'{label}: fewer than {minimum} rigid-fit inliers')
        good = inliers[:, 0].astype(bool)
        error = np.linalg.norm(x @ matrix[:, :2].T + matrix[:, 2] - y, axis=1)[good]
        rms = float(np.sqrt(np.mean(error**2)))
        if not np.isfinite(matrix).all() or rms > 1.:
            raise ValueError(label+': rigid-fit residual exceeds one pixel')
        return np.vstack([matrix, [0., 0., 1.]]), y[good], rms

    def _inside(self, point):
        xmin, xmax, ymin, ymax = self.bounds
        return xmin + 3 <= point[0] <= xmax - 3 and ymin + 3 <= point[1] <= ymax - 3

    def _record(self, result):
        self.last_observation = result
        if self.path is not None:
            with self.path.open('a') as file:
                file.write(json.dumps(result, allow_nan=False) + '\n')
        return result

    def seed(self, frame, capture_unix_s: float, *, received_unix_s: float,
             lid_polygon_px, center_px, inner_radius_px=(30, 33)):
        """Explicit review boundary; never invoked automatically after a loss."""
        ts = float(capture_unix_s)
        if (not math.isfinite(ts) or not math.isfinite(received_unix_s)
                or not 0 <= received_unix_s - ts <= self.max_age_s):
            raise ValueError('reviewed seed must have fresh source/receive timestamps')
        gray = self._gray(frame)
        polygon = np.asarray(lid_polygon_px, dtype=float)
        center = np.asarray(center_px, dtype=float)
        if (polygon.ndim != 2 or polygon.shape[1] != 2 or len(polygon) < 4
                or not np.isfinite(polygon).all() or center.shape != (2,)
                or not np.isfinite(center).all()):
            raise ValueError('Supply a finite reviewed lid polygon and center')
        if (np.any(polygon < 0) or np.any(polygon[:, 0] >= gray.shape[1])
                or np.any(polygon[:, 1] >= gray.shape[0])):
            raise ValueError('Reviewed lid ROI extends beyond the source image')
        polygon = np.rint(polygon).astype(np.int32)
        area = abs(cv2.contourArea(polygon))
        if area < 200 or cv2.pointPolygonTest(polygon, tuple(center), False) <= 0:
            raise ValueError('Reviewed lid polygon must enclose its center and usable area')
        if not self._inside(center):
            raise ValueError('Reviewed seed center is outside workspace margin')
        mask = np.zeros_like(gray)
        cv2.fillPoly(mask, [polygon], 255)
        radius = np.asarray(inner_radius_px, dtype=float)
        if radius.shape != (2,) or not np.isfinite(radius).all() or np.any(radius < 0):
            raise ValueError('Inner exclusion radii must be finite and nonnegative')
        cv2.ellipse(mask, tuple(np.rint(center).astype(int)), tuple(np.rint(radius).astype(int)),
                    0, 0, 360, 0, -1)
        mask = cv2.erode(mask, np.ones((3, 3), np.uint8))
        points = self._features(gray, mask)
        if abs(cv2.contourArea(cv2.convexHull(points))) < .12 * area:
            raise ValueError('Reviewed lid features are spatially clustered')
        background = np.zeros_like(gray)
        background[80:-20, 20:-20] = 255  # exclude changing timestamp overlay
        xmin, xmax, ymin, ymax = self.bounds
        margin = max(20, int(np.ptp(polygon, axis=0).max()))
        background[max(0, int(ymin)-margin):min(gray.shape[0], int(ymax)+margin),
                   max(0, int(xmin)-margin):min(gray.shape[1], int(xmax)+margin)] = 0
        bgpoints = self._features(gray, background, background=True)
        self.seed_gray, self.seed_mask, self.polygon = gray, mask, polygon
        self.center, self.area, self.background_points = center, area, bgpoints
        self.previous_gray, self.points = gray, points
        self.key_gray, self.key_points = gray, points
        self.transform = self.key_transform = np.eye(3)
        self.key_ts = self.good_ts = self.seed_ts = self.last_ts = ts
        self.invalid_timestamps = deque(maxlen=32)
        self.bad, self.stopped, self.seeded = 0, False, True
        return self._record(dict(capture_unix_s=ts, received_unix_s=received_unix_s,
                                 status='seeded', fresh=True, source_fresh=True,
                                 distinct_source=True, accepted=True,
                                 point=dict(x=float(center[0]), y=float(center[1])),
                                 reviewed_polygon_px=polygon.tolist(), confirmations=0))

    def _candidate(self, gray, ts):
        step, inliers, residual = self._fit(self.previous_gray, gray, self.points)
        scale = float(np.hypot(step[0, 0], step[1, 0]))
        angle = math.degrees(math.atan2(step[1, 0], step[0, 0]))
        if not .9 <= scale <= 1.1 or abs(angle) > 15:
            raise ValueError('adjacent rigid geometry exceeds scale/rotation limits')
        hull_area = abs(cv2.contourArea(cv2.convexHull(inliers)))
        if hull_area < .12 * self.area:
            raise ValueError('inliers are clustered; rigid-lid identity is ambiguous')
        transform = step @ self.transform
        raw = (transform @ np.r_[self.center, 1])[:2]
        previous = (self.transform @ np.r_[self.center, 1])[:2]
        if np.linalg.norm(raw - previous) > 50:
            raise ValueError('adjacent center jump exceeds fifty pixels')
        scale_total = float(np.hypot(transform[0, 0], transform[1, 0]))
        if not .85 <= scale_total <= 1.15:
            raise ValueError('cumulative lid scale leaves reviewed geometry')
        key, key_inliers, _ = self._fit(self.key_gray, gray, self.key_points, label='keyframe lid')
        anchored = key @ self.key_transform
        anchor_center = (anchored @ np.r_[self.center, 1])[:2]
        angle_error = math.degrees(math.atan2(transform[1, 0], transform[0, 0])
                                  - math.atan2(anchored[1, 0], anchored[0, 0]))
        anchor_error = float(np.linalg.norm(raw - anchor_center))
        if anchor_error > 2.5 or abs(angle_error) > 3:
            raise ValueError('sequential/keyframe disagreement exceeds drift limit')
        background, _, bg_residual = self._fit(self.seed_gray, gray, self.background_points,
                                              minimum=20, label='floor background')
        bg_center = (background @ np.r_[self.center, 1])[:2]
        bg_scale = float(np.hypot(background[0, 0], background[1, 0]))
        bg_angle = math.degrees(math.atan2(background[1, 0], background[0, 0]))
        if (np.linalg.norm(bg_center-self.center) > 5 or not .98 <= bg_scale <= 1.02
                or abs(bg_angle) > 1):
            raise ValueError('camera/background geometry changed beyond reviewed limits')
        relative = np.linalg.inv(background) @ transform
        position = (relative @ np.r_[self.center, 1])[:2]
        if not self._inside(position):
            raise ValueError('current rigid-lid center outside workspace margin')
        mask = cv2.warpAffine(self.seed_mask, transform[:2], (gray.shape[1], gray.shape[0]),
                             flags=cv2.INTER_NEAREST)
        feature_source = 'replenished'
        try:
            points = self._features(gray, mask)
            if abs(cv2.contourArea(cv2.convexHull(points))) < .12 * self.area:
                raise ValueError('renewed rigid-lid features are spatially clustered')
        except ValueError as error:
            if str(error) not in ('fewer than eight rigid-lid features',
                                  'renewed rigid-lid features are spatially clustered'):
                raise
            # Renewal can lose coverage despite valid current-frame flow.
            # Retain only fitted current points still inside the reviewed mask;
            # the eight-point and spatial-spread requirements remain unchanged.
            pixels = np.rint(inliers).astype(int)
            inside = ((pixels[:, 0] >= 0) & (pixels[:, 0] < gray.shape[1])
                      & (pixels[:, 1] >= 0) & (pixels[:, 1] < gray.shape[0]))
            indices = np.flatnonzero(inside)
            indices = indices[mask[pixels[indices, 1], pixels[indices, 0]] != 0]
            points = inliers[indices].reshape(-1, 1, 2)
            if (len(points) < 8
                    or abs(cv2.contourArea(cv2.convexHull(points))) < .12 * self.area):
                raise
            feature_source = 'tracked_inliers'
        return dict(transform=transform, points=points, position=position,
                    residual=residual, inliers=len(inliers), key_inliers=len(key_inliers),
                    anchor_error=anchor_error,
                    background_rms=bg_residual, scale=scale_total,
                    feature_source=feature_source)

    def observe(self, frame, capture_unix_s: float, *, received_unix_s: float):
        if not self.seeded:
            raise ValueError('Seed a reviewed rigid-lid ROI before observing workspace')
        if self.stopped:
            raise WorkspaceTrackingFault('workspace fault latched; explicit reviewed reseed required')
        ts = float(capture_unix_s)
        if not math.isfinite(ts) or not math.isfinite(received_unix_s):
            raise ValueError('Source and receive timestamps must be finite')
        source_fresh = 0 <= received_unix_s-ts <= self.max_age_s
        if ts <= self.last_ts or ts in self.invalid_timestamps:
            return self._record(dict(capture_unix_s=ts, status='ignored_timestamp', fresh=False,
                                     source_fresh=source_fresh, distinct_source=False,
                                     accepted=False, point=None, confirmations=self.bad))
        # Never let an untrusted future/stale timestamp poison the ordering
        # watermark. Remember duplicates separately, including rejected ones.
        if source_fresh:
            self.last_ts = ts
        else:
            self.invalid_timestamps.append(ts)
        candidate = None
        try:
            if not source_fresh:
                raise ValueError('source frame stale or timestamp in the future')
            gray = self._gray(frame)
            if gray.shape != self.seed_gray.shape:
                raise ValueError('source frame dimensions changed')
            if ts-self.good_ts > self.max_gap_s:
                raise ValueError('gap from last accepted reference too long')
            if ts-self.seed_ts > self.max_track_s:
                raise ValueError('reviewed track duration exhausted; new reviewed seed required')
            candidate = self._candidate(gray, ts)
        except (ValueError, cv2.error) as error:
            reason = str(error)
        if candidate is None:
            self.bad += 1
            result = self._record(dict(capture_unix_s=ts, received_unix_s=received_unix_s,
                                       status='rejected', reason=reason, fresh=source_fresh,
                                       source_fresh=source_fresh, distinct_source=True, accepted=False,
                                       point=None, confirmations=self.bad))
            if self.bad >= 3:
                self.stopped = True
                raise WorkspaceTrackingFault('three distinct rejected workspace frames: '+reason)
            return result
        self.transform, self.points = candidate['transform'], candidate['points']
        self.previous_gray, self.good_ts = gray, ts
        if ts-self.key_ts >= .75:
            self.key_gray, self.key_points = gray, self.points
            self.key_transform, self.key_ts = self.transform.copy(), ts
        self.bad = 0
        pos = candidate['position']
        return self._record(dict(capture_unix_s=ts, received_unix_s=received_unix_s,
            status='tracked', fresh=True, source_fresh=True, distinct_source=True,
            accepted=True, point=dict(x=float(pos[0]), y=float(pos[1])),
            confirmations=0, inliers=candidate['inliers'], fit_rms_px=candidate['residual'],
            keyframe_inliers=candidate['key_inliers'],
            feature_source=candidate['feature_source'], feature_count=len(candidate['points']),
            support='limited' if min(candidate['inliers'], candidate['key_inliers']) < 8 else 'strong',
            keyframe_center_disagreement_px=candidate['anchor_error'], scale=candidate['scale'],
            image_rotation_deg=math.degrees(math.atan2(self.transform[1, 0], self.transform[0, 0])),
            current_polygon_px=(self.polygon@self.transform[:2, :2].T+self.transform[:2, 2]).tolist()))
