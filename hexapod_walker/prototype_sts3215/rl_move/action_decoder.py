"""Explicit robot-absolute joint action contract shared by export and runtime.

Actor-output parity alone does not establish target parity: training may
center and scale the actor's outputs around a standing pose. Missing metadata
is therefore an error, including for legacy actors; their known old mapping
can be recorded explicitly with ``joint_action_decoder_from_cfg({})``.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

from hexapod_core.joint_frame import FRAME_ROBOT_ABS, N_JOINTS
from motor_setup.feetech_bus import AXIS_LIMITS_DEG


_LOW_DEG = np.array([AXIS_LIMITS_DEG[j % 3][0] for j in range(N_JOINTS)])
_HIGH_DEG = np.array([AXIS_LIMITS_DEG[j % 3][1] for j in range(N_JOINTS)])
_MID_DEG = (_LOW_DEG + _HIGH_DEG) * .5
_HALF_DEG = (_HIGH_DEG - _LOW_DEG) * .5
_KEYS = {"version", "kind", "joint_frame", "center_deg", "half_range_deg",
         "clip_to_axis_limits"}


def _vector(value, name: str) -> np.ndarray:
    a = np.asarray(value, dtype=float)
    if a.shape != (N_JOINTS,) or not np.all(np.isfinite(a)):
        raise ValueError(f"action_decoder.{name} must contain 18 finite numbers")
    return a


@dataclass(frozen=True)
class JointActionDecoder:
    center_deg: np.ndarray
    half_range_deg: np.ndarray

    @classmethod
    def from_meta(cls, meta: dict) -> "JointActionDecoder":
        if "action_decoder" not in meta:
            raise ValueError(
                "policy is missing action_decoder: re-export with its verified "
                "training config, or explicitly stamp the verified legacy map")
        return cls.from_contract(meta["action_decoder"])

    @classmethod
    def from_contract(cls, contract: dict) -> "JointActionDecoder":
        if (not isinstance(contract, dict) or set(contract) != _KEYS
                or type(contract.get("version")) is not int
                or contract["version"] != 1
                or contract.get("kind") != "joint_affine"
                or contract.get("joint_frame") != FRAME_ROBOT_ABS
                or contract.get("clip_to_axis_limits") is not True):
            raise ValueError("unsupported action_decoder; export the explicit v1 robot_abs joint_affine contract")
        center = _vector(contract["center_deg"], "center_deg")
        half = _vector(contract["half_range_deg"], "half_range_deg")
        if np.any(center < _LOW_DEG) or np.any(center > _HIGH_DEG):
            raise ValueError("action_decoder center is outside the canonical axis limits")
        if np.any(half < 0):
            raise ValueError("action_decoder half_range_deg cannot be negative")
        center = center.copy(); half = half.copy()
        center.setflags(write=False); half.setflags(write=False)
        return cls(center, half)

    @property
    def contract(self) -> dict:
        return {"version": 1, "kind": "joint_affine",
                "joint_frame": FRAME_ROBOT_ABS,
                "center_deg": self.center_deg.tolist(),
                "half_range_deg": self.half_range_deg.tolist(),
                "clip_to_axis_limits": True}

    def decode(self, action) -> np.ndarray:
        a = _vector(action, "action")
        if np.any(np.abs(a) > 1.0 + 1e-6):
            raise ValueError("action_decoder requires a validated action in [-1,1]")
        return np.deg2rad(np.clip(
            self.center_deg + np.clip(a, -1., 1.) * self.half_range_deg,
            _LOW_DEG, _HIGH_DEG))


def joint_action_decoder_from_cfg(cfg: dict) -> dict:
    """Record the joint_task affine decoder from a verified training config.

    Cartesian foot-placement policies require their own explicit decoder;
    treating those outputs as joint angles would be a different policy.
    """
    goal = cfg.get("goal", {})

    def number(key: str) -> float:
        value = float(goal.get(key, 0.0))
        if not math.isfinite(value):
            raise ValueError(f"training goal.{key} must be finite")
        return value

    if any(number(f"walk_cart_foot_box_{axis}_m") != 0 for axis in "xyz"):
        raise ValueError("Cartesian foot-placement action export is unsupported; do not use a joint decoder")
    if number("joint_action_bias_yaw_deg") != 0:
        raise ValueError("joint_task has no yaw-bias action knob; remove joint_action_bias_yaw_deg")
    bias = np.tile([0., number("joint_action_bias_hip_deg"),
                    number("joint_action_bias_knee_deg")], N_JOINTS // 3)
    center = _MID_DEG + np.clip(bias / _HALF_DEG, -1., 1.) * _HALF_DEG
    box = np.tile([number(f"joint_action_box_{axis}_deg")
                   for axis in ("yaw", "hip", "knee")], N_JOINTS // 3)
    if np.any(box < 0):
        raise ValueError("joint action box half-widths cannot be negative")
    half = box if np.any(box > 0) else _HALF_DEG
    return JointActionDecoder.from_contract({
        "version": 1, "kind": "joint_affine", "joint_frame": FRAME_ROBOT_ABS,
        "center_deg": center.tolist(), "half_range_deg": half.tolist(),
        "clip_to_axis_limits": True}).contract
