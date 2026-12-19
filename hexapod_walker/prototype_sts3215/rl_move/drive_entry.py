"""Shared reference capture and target blending for drive-mode entry."""
from __future__ import annotations

import numpy as np


def capture_drive_reference(measured_policy_q: np.ndarray) -> np.ndarray:
    """Capture the measured policy-frame reference without aliasing feedback."""
    return measured_policy_q.copy()


def blend_drive_target(last_safe: np.ndarray, decoded: np.ndarray,
                       elapsed_s: float, ramp_s: float) -> np.ndarray:
    """Blend from the preceding safe command, using the drive entry clock."""
    if ramp_s <= 0.0:
        return decoded
    alpha = min(1.0, max(0.0, elapsed_s / ramp_s))
    return last_safe + alpha * (decoded - last_safe)
