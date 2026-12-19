"""Unqualified offline candidate: one-foot widening before a fixed-foot descent.

Retires the assumption that a folded STEP endpoint can be lowered in place.
This is a geometric schedule, not a hardware controller or motion permission.
Unlike the rejected alternating-tripod lower, only one foot changes anchor
at a time. Actual support, contact and slip still require dynamic qualification.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

from hexapod_core.hardware_envelope import clip_robot_abs, stops_for
from hexapod_core.joint_frame import N_LEGS, N_JOINTS
from hexapod_core.noslip_gait import NoSlipGait, _minjerk
from .cart_foot_decode import CartFootDecoder


@dataclass(frozen=True)
class LowerSample:
    time_s: float
    phase: str
    active_leg: int | None
    q_rad: np.ndarray
    feet_local_m: np.ndarray
    body_offset_m: np.ndarray
    boundary: bool


def plan(model, entry_q_rad, *, radius_m=0.215, lift_m=0.020,
         drop_m=0.090, dt=0.020, lift_s=1.5, swing_s=2.0,
         place_s=1.5, dwell_s=0.5, descent_s=10.0,
         support_shift_m=0.015, shift_s=2.0) -> list[LowerSample]:
    """Return one complete validated schedule, or fail without a partial path.

    Entry must already be a verified level six-foot support stance. This
    function cannot establish contact or acquire that stance. Each place/dwell
    boundary requires restored six-foot support before the next foot lifts.
    Body descent starts only after all six relocations. On interruption the
    five anchors/body height stay fixed while only the active foot returns
    along its verified path; never jump to another stage or release torque.

    Local feet are in the decoder's fixed leg-root frames. Their coordinates
    stay fixed during single-foot moves; body shifts compensate all six local
    coordinates to preserve world anchors. During descent all six local Z
    targets rise together, compensating a downward body translation. This
    function provides no contact sensing, recovery execution or qualification.
    """
    values = (radius_m, lift_m, drop_m, dt, lift_s, swing_s,
              place_s, dwell_s, descent_s, support_shift_m, shift_s)
    if not all(math.isfinite(v) and v > 0 for v in values):
        raise ValueError("lower geometry and durations must be finite and positive")
    if dt > min(lift_s, swing_s, place_s, dwell_s, descent_s, shift_s) / 10:
        raise ValueError("lower sampling must resolve every phase by at least ten steps")
    entry = np.asarray(entry_q_rad, dtype=float)
    if entry.shape != (N_JOINTS,) or not np.isfinite(entry).all():
        raise ValueError("entry requires 18 finite canonical robot-absolute radians")
    # Keep two degrees inside measured stops, using the canonical envelope.
    hip_min, hinge_max = stops_for("hexapod2")
    hip_min, hinge_max = hip_min + 2., hinge_max - 2.

    def require_envelope(q):
        if not np.allclose(q, clip_robot_abs(q, hip_min, hinge_max, radians=True),
                           atol=1e-10, rtol=0):
            raise ValueError("five-support path exceeds measured hinge/hip margin; no clipping or fallback")

    require_envelope(entry)
    decoder = CartFootDecoder(model, entry, np.ones(3))
    feet = decoder.center_p.copy()
    # The builder has a fixed level chassis; XY origins are relative to its
    # center. No approximate two-link dimensions or duplicated joint map.
    body_feet = np.stack([decoder._R[i].T @ feet[i] + decoder._org[i]
                          for i in range(N_LEGS)])
    if np.ptp(body_feet[:, 2]) > 0.002:
        raise ValueError("entry foot plane is not level within 2 mm; no stance acquisition")
    radii = np.linalg.norm(body_feet[:, :2], axis=1)
    if np.any(radii <= 0) or np.any(radii >= radius_m):
        raise ValueError("entry must be inside the explicitly selected wider footprint")
    wide = body_feet.copy()
    wide[:, :2] *= (radius_m / radii)[:, None]
    wide_local = np.stack([decoder._R[i] @ (wide[i] - decoder._org[i])
                           for i in range(N_LEGS)])
    samples = []
    elapsed = 0.
    body_offset = np.zeros(3)

    def solve(target):
        q = decoder.decode((target - decoder.center_p).ravel())
        require_envelope(q)
        residual = np.linalg.norm(decoder.fk(q) - target, axis=1)
        if not np.isfinite(residual).all() or residual.max() > 1e-7:
            raise ValueError("mesh IK misses requested feet; no projected or clipped path")
        return q

    def append(target, phase, leg, boundary=False):
        samples.append(LowerSample(elapsed, phase, leg, solve(target), target.copy(), body_offset.copy(), boundary))

    def move(target, duration, phase, leg, offset_target=None):
        nonlocal elapsed, feet, body_offset
        start = feet.copy()
        offset_start = body_offset.copy()
        offset_target = offset_start if offset_target is None else offset_target
        count = max(1, math.ceil(duration / dt))
        for step in range(1, count + 1):
            elapsed += dt
            fraction = _minjerk(step / count)
            current = start + fraction * (target - start)
            body_offset = offset_start + fraction * (offset_target - offset_start)
            append(current, phase, leg, step == count)
        feet = target.copy()

    append(feet, "entry", None, True)
    for group in NoSlipGait.GROUPS_WAVE:
        (leg,) = group
        # Shift the body away from the leg to be lifted with all six anchors
        # fixed, reusing the no-slip shift principle. Restore the center only
        # after that leg has been placed and six-foot support re-established.
        shift = np.r_[-support_shift_m * body_feet[leg, :2] / radii[leg], 0.]
        local_shift = np.stack([R @ shift for R in decoder._R])
        move(feet - local_shift, shift_s, f"leg{leg}:support_shift", None, shift)
        lifted = feet.copy()
        lifted[leg] += decoder._R[leg] @ np.array([0., 0., lift_m])
        move(lifted, lift_s, f"leg{leg}:lift", leg)
        outward = feet.copy()
        outward[leg] = wide_local[leg] - local_shift[leg] + decoder._R[leg] @ np.array([0., 0., lift_m])
        move(outward, swing_s, f"leg{leg}:swing", leg)
        placed = feet.copy()
        placed[leg] = wide_local[leg] - local_shift[leg]
        move(placed, place_s, f"leg{leg}:place", leg)
        move(feet, dwell_s, f"leg{leg}:dwell", None)
        move(feet + local_shift, shift_s, f"leg{leg}:center_body", None, np.zeros(3))
    down = feet + np.stack([R @ np.array([0., 0., drop_m]) for R in decoder._R])
    move(down, descent_s, "fixed_feet_descent", None, np.array([0., 0., -drop_m]))
    move(feet, 1.0, "supported_settle", None)
    return samples
