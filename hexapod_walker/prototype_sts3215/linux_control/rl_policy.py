"""On-robot RL policy runner: STAND UP / LOWER / WALK buttons (web UI).

Runs v2 robot-absolute raw-joint PPO policies exported to plain numpy
weights by ``rl_move/sim/export_policy_np.py`` (no torch on the board).
``rl_policy_weights.json`` and ``rl_walk_weights.json`` are runtime slots,
created only when the operator selects a validated v2 artifact. Walk files may be
obs 74 = obs 72 + [sin, cos] of a phase clock the runner keeps
(advances at meta["phase_hz"] while velocity is commanded, frozen at
zero command — the sim's goal.walk_phase_obs=1 contract; the
cw-arch-noslipphase1 no-slip line). Obs 75 adds yaw-rate command; obs 81
adds the frozen six-mode one-hot and runs the persistent dual-GRU actor.
Phase policies run naked: no rot-60 / mirror (they train all headings,
no wedge). AMP walk files use obs 93 = obs 74 + yaw-rate command + 18
fault-health entries; hardware currently feeds an all-healthy vector.

- policy loop runs at the selected policy's declared meta["training_hz"];
  obs = build_obs(q, qd, tilt-rel-to-start, gyro, prev_action(18), goal(9))
  with q_nom = the pose read at arm time.
  The runner may stream interpolated servo targets faster between policy
  decisions, but the learned brain still sees exactly the trained
  cadence.
- action in [-1,1]^18 -> absolute joint targets via explicit action_decoder
  center/half-range map (same as sim joint_task.action_to_q_rad).
- goal height ramps mirror the training GoalGenerator. The shape
  (hold_s / ramp_s / target_m / total_s) comes from the weight file's
  OWN meta["profile"] (export_policy_np.py --extra-meta). Missing or
  partial profiles are rejected instead of borrowing parameters from a
  different historical policy.
- every command goes through rl_move.safety.SafetyLayer: 1.5 deg/tick
  rate clamp, joint limits, relative-tilt trip (10 deg for stand/lower,
  25 deg for walk — see WALK_MAX_TILT_DEG), sustained 2.5 A trip,
  temp/load trips. Trip => immediate limp (do not fight a fall).

Post-2026-08-06 rules baked in: NO motion unless every preflight gate
passes — all 18 servo IDs answering, IMU ok, tilt < 12 deg, and the
present pose near the expected start (flat/belly for stand, captured
plant for lower). The operator must be watching; the web button is the
explicit order.
"""
from __future__ import annotations

import csv
import filecmp
import json
import math
import socket
import os
import sys
import queue
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

# rl_move + hexapod_core live one level above linux_control on the robot
# bundle and in the repo; make them importable under direct execution.
_HERE = Path(__file__).resolve().parent
for _p in (_HERE.parent, _HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from rl_move.config import cfg_get, load_config            # noqa: E402
from rl_move.deployed_policy import (                      # noqa: E402
    WALK_OBS_DIMS, WALK_PHASE_OBS_DIMS, WALK_VEL_SCALE,
    WALK_YAW_SCALE, phase_clock_runs, supports_yaw_command,
    walk_observation_tail,
)
from rl_move.drive_entry import (                         # noqa: E402
    capture_drive_reference, blend_drive_target,
)
from rl_move.env import TaskGoal, build_obs                # noqa: E402
from rl_move.np_policy import load_np_policy               # noqa: E402
from rl_move.action_decoder import JointActionDecoder     # noqa: E402
from hexapod_core.joint_frame import (                     # noqa: E402
    FRAME_ROBOT_ABS, JOINT_CONTRACT, require_robot_abs_joint_frame,
)
from rl_move.robot_state import (                          # noqa: E402
    DEG2RAD, N_JOINTS, RAD2DEG, RobotState, RobotStateEstimator,
)
from rl_move.control_loop import CadenceStats             # noqa: E402
from rl_move.safety import SafetyLayer    # noqa: E402
from async_bus_guard import (                            # noqa: E402
    AsyncSamplerCleanupError, clear_bus_quarantine, quarantine_bus,
    require_bus_available,
)
from imu_calibrate import sensor_to_body_tilt_deg         # noqa: E402

# Rot-60 canonicalizer (08-11, RL_PLAN queue 2.1 deploy-side port).
# numpy-only module, shipped by deploy_adb.sh. The wrapper is an exact
# no-op (k=0) for commands within the trained +/-30 deg forward wedge,
# and covers the FULL CIRCLE of headings by the robot's exact hexagonal
# symmetry (rl_move/sim/rot60.py docstring; proved by test_rot60.py).
# If the module is missing on the board, walk falls back to refusing
# any command outside the trained wedge instead of running a heading
# the naked policy is known to freeze/degenerate on.
try:
    from rl_move.sim.rot60 import Rot60Policy              # noqa: E402
    _ROT60_OK = True
except Exception:                                          # pragma: no cover
    Rot60Policy = None
    _ROT60_OK = False

# Sagittal-mirror chirality selection (08-12, TURN.md deploy port).
# Every walk-lineage champion carries a command-invariant ~+0.09 rad/s
# LEFT yaw drift baked into its gait chirality; reflecting the policy
# (mirror.MirrorPolicy, numpy-only like rot60) produces a RIGHT-drifter
# with the same gait competence — sim-proven PASS 08-11
# (probe_mirror_turn: drift flips sign, travel matched, heading-hold
# 2-4 deg vs 38 deg naked drift over 12 s). Selecting naked-vs-mirrored
# by desired turn sign = commanded ARC turning (~2 deg/s, slow);
# alternating on the accumulated heading = drive straight. If the
# module is missing on-board, turn requests are refused (the default
# turn=None walk never needs it).
try:
    from rl_move.sim.mirror import MirrorPolicy            # noqa: E402
    _MIRROR_OK = True
except Exception:                                          # pragma: no cover
    MirrorPolicy = None
    _MIRROR_OK = False

WEIGHTS_PATH = _HERE / "rl_policy_weights.json"        # stance (obs 68)
WALK_WEIGHTS_PATH = _HERE / "rl_walk_weights.json"     # walk (obs 72)
# Backward-compatible module constants for offline helpers/tests. Hardware
# episodes use each policy's required meta["training_hz"] below.
DEFAULT_TRAINING_HZ = 25.0
LEGACY_POLICY_HZ = DEFAULT_TRAINING_HZ
try:
    _RUNNER_CFG = load_config(str(_HERE.parent / "rl_move" / "config.yaml"))
except Exception:                                          # pragma: no cover
    _RUNNER_CFG = {}
HZ = float(cfg_get(_RUNNER_CFG, "control", "hz",
                   default=LEGACY_POLICY_HZ) or LEGACY_POLICY_HZ)
DT = 1.0 / HZ
MAX_INNER_STEPS = 8
# Policies at or above this rate write the bus once per tick (see _inner_stream_plan).
INNER_SPLIT_MAX_POLICY_HZ = 40.0

# Timing trips are relative to each policy's declared tick budget. Tiny
# scheduler slips are counted but tolerated; repeated or large misses are
# treated as a controller fault and the runner stops commanding motion.
TIMING_LATE_GRACE_MIN_S = 0.002
TIMING_LATE_GRACE_FRAC = 0.10
TIMING_HARD_LAG_FRAC = 0.50
TIMING_MAX_CONSECUTIVE_LATE = 3
TIMING_WALK_STARTUP_GRACE_TICKS = 3
TIMING_WALK_HARD_LAG_S = 0.05
DRIVE_TIMING_STARTUP_GRACE_TICKS = 3
DRIVE_ASYNC_SNAPSHOT_HZ = 10.0
# A 250 ms cached state let several 100 Hz policy decisions run after the
# IMU/servo sample had stopped advancing.  Keep one normal 10 Hz sample
# interval plus a small UART/scheduler margin, but never a quarter-second of
# blind learned motion.
DRIVE_ASYNC_STATE_MAX_AGE_S = 0.15
# The encoder/position freshness bar stays strict (0.15 s): control must never
# act on stale joint feedback. The IMU is only a slowly-changing attitude input
# to the policy, and the MCU's I2C IMU read intermittently stalls 0.2-0.7 s
# (hexapod2 2026-09-10 and 09-18) while positions keep answering. Treating that
# blip as fatal limped/held a healthy walker. So the IMU gets its own, much
# larger cap: a brief missing IMU reading holds the last present attitude and
# the walk continues; only a sustained IMU loss (> this) faults.
DRIVE_IMU_MAX_AGE_S = 1.0
ASYNC_READY_GOOD_SAMPLES = 3
ASYNC_READY_TIMEOUT_S = 1.0
DRIVE_BUS_WRITE_MAX_HZ = 50.0
DRIVE_STREAM_HOLD_CONFIRMATIONS = 3
# 40 attempts (~1 s at the ~25 ms sample cadence) instead of 5 (~110 ms):
# hexapod2 2026-09-10 showed the MCU's IMU I2C read hanging for ~500 ms; the
# hold then failed every attempt with imu_age_ms_stale (561..665 ms) and the
# runner limped a standing robot. The freshness bar (150 ms) is unchanged;
# only the time we keep holding the fallback pose while waiting for fresh
# sensors is longer. A dead sensor still ends in the limp after ~1 s.
DRIVE_STREAM_HOLD_MAX_ATTEMPTS = 40
# A stopped stream should already be close to the last target accepted by the
# bus.  Reuse the proven start-refresh drift envelope rather than calling any
# merely finite post-loss pose a hold.
DRIVE_STREAM_HOLD_POSE_TOL_DEG = 8.0
DRIVE_TIMING_HARD_LAG_S = 0.05
DRIVE_TIMING_CRITICAL_LAG_S = 0.20
DRIVE_TIMING_HARD_LAG_CONSECUTIVE = 2
DRIVE_TIMING_MAX_CONSECUTIVE_LATE = 12
# A direct ``step_all`` transaction has already sent its target by the time
# its returned snapshot can be rejected.  This non-fatal signal tells the
# policy loop to keep that exact target held while it asks for an advancing
# snapshot; it is intentionally distinct from the exhausted stale stop below.
DIRECT_STREAM_STALE_PENDING = "feedback stale pending"

_TIMING_KEYS = (
    "service_s", "obs_s", "policy_s", "safety_s", "write_s", "read_s",
    "lag_s",
)
_POLICY_CPU_TIMING_KEYS = (
    "policy_thread_cpu_s", "actor_wall_s", "actor_thread_cpu_s",
    "wrapper_thread_cpu_s", "policy_off_cpu_s", "actor_off_cpu_s",
)


class AsyncReadinessFailure(str):
    """JSON-compatible typed async readiness failure."""

    def __new__(cls, message: str, *, kind: str, reason: str,
                detail: str = ""):
        obj = str.__new__(cls, message)
        obj.kind = str(kind)
        obj.reason = str(reason)
        obj.detail = str(detail)
        return obj

    @property
    def confirmed_physical(self) -> bool:
        return self.kind == "physical_health"


def _async_readiness_requires_limp(error) -> bool:
    return (isinstance(error, AsyncReadinessFailure)
            and error.confirmed_physical)


def _confirmed_limp(drive) -> None:
    """Disable torque or raise; callers may only report limp on return."""
    bus = drive.bus
    try:
        bus.enable_all_torque(False)
    except Exception:
        drive._torque_all(False)


def _stream_loss_hold_sample_ok(
        sampled, fallback_robot: np.ndarray, *,
        previous_snapshot_seq: int | None,
        previous_feedback_seq: int | None,
        previous_timestamp: float | None,
        tilt_reference: tuple[float, float],
        max_tilt_deg: float, max_pose_delta_deg: float,
        max_state_age_s: float, max_current_a: float,
        max_temp_c: float, max_load_pct: float,
        ) -> tuple[bool, dict]:
    """Validate one physically distinct post-loss hold confirmation."""
    detail: dict = {"ok": False}
    if sampled is None:
        detail["reason"] = "no_sample"
        return False, detail
    if not getattr(sampled, "bus_ok", False):
        detail["reason"] = "bus_not_ok"
        return False, detail
    if not getattr(sampled, "imu_ok", False):
        detail["reason"] = "imu_not_ok"
        return False, detail

    timing = dict(getattr(sampled, "timing", {}) or {})
    try:
        timestamp = float(sampled.timestamp)
    except (AttributeError, TypeError, ValueError):
        timestamp = math.nan
    detail["timestamp"] = timestamp if math.isfinite(timestamp) else None
    if not math.isfinite(timestamp):
        detail["reason"] = "timestamp_invalid"
        return False, detail

    try:
        snapshot_seq = int(timing["snapshot_seq"]) & 0xFFFF
    except (KeyError, TypeError, ValueError):
        detail["reason"] = "snapshot_seq_missing"
        return False, detail
    detail["snapshot_seq"] = snapshot_seq
    if previous_timestamp is None or previous_snapshot_seq is None:
        # Bootstrap both identities from this direct read, but do not count
        # it: without the pre-loss baselines it cannot prove that the physical
        # position/IMU cache is new.
        detail["reason"] = "identity_baseline_missing"
        return False, detail
    if timestamp <= previous_timestamp:
        detail["reason"] = "timestamp_not_advancing"
        return False, detail
    if not _u16_seq_advanced(snapshot_seq, previous_snapshot_seq):
        detail["reason"] = "snapshot_seq_not_advancing"
        return False, detail

    max_age_ms = float(max_state_age_s) * 1000.0
    imu_blind = False
    for key in ("pos_age_ms", "imu_age_ms"):
        try:
            age_ms = float(timing[key])
        except (KeyError, TypeError, ValueError):
            detail["reason"] = f"{key}_missing"
            return False, detail
        detail[key] = age_ms
        if (not math.isfinite(age_ms) or age_ms < 0.0
                or age_ms > max_age_ms):
            if key == "imu_age_ms":
                # 2026-09-10 hexapod2: an I2C dropout froze the IMU cache for
                # ~0.6 s while every servo kept answering. Refusing the hold
                # for that alone limped a standing robot onto its belly.
                # Positions, pose envelope, current, temperature and load are
                # still verified below; only the relative-tilt check is
                # skipped, and the hold is reported as IMU-blind.
                imu_blind = True
                continue
            detail["reason"] = f"{key}_stale"
            return False, detail
    detail["imu_blind"] = imu_blind

    try:
        feedback_seq = int(timing["feedback_sample_seq"])
    except (KeyError, TypeError, ValueError):
        detail["reason"] = "feedback_seq_missing"
        return False, detail
    detail["feedback_sample_seq"] = feedback_seq
    if (previous_feedback_seq is not None
            and feedback_seq <= previous_feedback_seq):
        detail["reason"] = "feedback_seq_not_advancing"
        return False, detail

    try:
        full_ids = sorted(int(value) for value in timing["full_feedback_ids"])
        full_count = int(timing["full_feedback_count"])
    except (KeyError, TypeError, ValueError):
        detail["reason"] = "full_feedback_metadata_missing"
        return False, detail
    full_feedback_ok = bool(
        timing.get("feedback_sample_fresh")
        and timing.get("full_feedback_attempted")
        and timing.get("full_feedback")
        and timing.get("full_feedback_complete")
        and full_count == N_JOINTS
        and full_ids == list(range(N_JOINTS)))
    detail["full_feedback_ok"] = full_feedback_ok
    if not full_feedback_ok:
        detail["reason"] = "full_feedback_incomplete"
        return False, detail

    fallback = np.asarray(fallback_robot, dtype=float).reshape(-1)
    try:
        pose = np.asarray(sampled.joint_position, dtype=float).reshape(-1)
    except (AttributeError, TypeError, ValueError):
        pose = np.array([], dtype=float)
    if (pose.shape != (N_JOINTS,) or fallback.shape != (N_JOINTS,)
            or not np.all(np.isfinite(pose))
            or not np.all(np.isfinite(fallback))):
        detail["reason"] = "pose_invalid"
        return False, detail
    pose_delta_deg, worst_joint = _max_pose_delta_deg(pose, fallback)
    detail.update({
        "pose_valid": True,
        "max_pose_delta_deg": round(pose_delta_deg, 3),
        "worst_joint": worst_joint,
        "pose_within_envelope": pose_delta_deg <= max_pose_delta_deg,
    })
    if pose_delta_deg > max_pose_delta_deg:
        detail["reason"] = "pose_not_converged"
        return False, detail

    if imu_blind:
        detail.update({"tilt_relative_deg": None,
                       "tilt_within_envelope": None})
    else:
        try:
            tilt_ref = np.asarray(tilt_reference, dtype=float).reshape(2)
            roll = float(sampled.imu_roll)
            pitch = float(sampled.imu_pitch)
        except (AttributeError, TypeError, ValueError):
            detail["reason"] = "tilt_invalid"
            return False, detail
        if (not np.all(np.isfinite(tilt_ref))
                or not math.isfinite(roll) or not math.isfinite(pitch)):
            detail["reason"] = "tilt_invalid"
            return False, detail
        tilt_deg = max(abs(roll - float(tilt_ref[0])) * RAD2DEG,
                       abs(pitch - float(tilt_ref[1])) * RAD2DEG)
        detail.update({
            "tilt_relative_deg": round(tilt_deg, 3),
            "tilt_within_envelope": tilt_deg <= float(max_tilt_deg),
        })
        if tilt_deg > float(max_tilt_deg):
            detail["reason"] = "relative_tilt_outside_envelope"
            return False, detail

    health_limits = (
        ("servo_current", abs, float(max_current_a), "current"),
        ("servo_temperature", lambda value: value,
         float(max_temp_c), "temperature"),
        ("servo_load", lambda value: value,
         float(max_load_pct), "load"),
    )
    for attr, transform, limit, label in health_limits:
        try:
            values = np.asarray(getattr(sampled, attr), dtype=float).reshape(
                N_JOINTS)
        except (AttributeError, TypeError, ValueError):
            detail["reason"] = f"{label}_missing"
            return False, detail
        if not np.all(np.isfinite(values)):
            detail["reason"] = f"{label}_invalid"
            return False, detail
        peak = float(np.max(transform(values)))
        detail[f"max_{label}"] = round(peak, 3)
        if peak > limit:
            detail["reason"] = f"{label}_outside_envelope"
            return False, detail

    detail.update(ok=True, reason="ok")
    return True, detail


def _hold_after_stream_loss(bus, drive, est, fallback_robot: np.ndarray, *,
                            write_speed: int, write_acc: int,
                            policy_dt: float, debug,
                            baseline_state,
                            tilt_reference: tuple[float, float],
                            max_tilt_deg: float,
                            max_pose_delta_deg: float,
                            max_state_age_s: float,
                            max_current_a: float,
                            max_temp_c: float,
                            max_load_pct: float,
                            max_attempts: int =
                            DRIVE_STREAM_HOLD_MAX_ATTEMPTS) -> bool:
    """Write the last successfully sent safe target before any resample.

    The async reader has already been stopped by the caller, so foreground
    sampling owns the half-duplex bus. Sampling first is still unsafe here:
    the sealed joystick trace showed an 87 ms interval before the first hold
    write while the chassis attitude changed sharply. Preserve the exact
    target that the bus previously accepted immediately, then sample only to
    confirm the hold envelope with three distinct, advancing, fresh/full
    healthy samples; never re-anchor to a post-loss pose. The caller must
    positively acknowledge torque-off if this function cannot confirm.
    """
    fallback = np.asarray(fallback_robot, dtype=float).reshape(-1)
    if fallback.shape != (N_JOINTS,) or not np.all(np.isfinite(fallback)):
        debug.event("hold_after_stream_loss_invalid_fallback")
        return False
    debug.event(
        "hold_after_stream_loss_begin",
        fallback_deg=[round(float(x) * RAD2DEG, 2) for x in fallback],
    )
    try:
        # A drive stream reaches this path with torque already enabled. Do not
        # put torque or read transactions ahead of this time-critical write.
        bus.write_all((fallback * RAD2DEG).tolist(), speed=write_speed,
                      acc=write_acc)
    except Exception:
        debug.event("hold_after_stream_loss_write_failed")
        return False
    est.set_commanded(fallback)
    with drive._lock:
        drive.status = "rl drive confirming hold after stream loss"
    debug.event(
        "hold_after_stream_loss_fallback_written",
        pose_deg=[round(float(x) * RAD2DEG, 2) for x in fallback],
    )

    needed = DRIVE_STREAM_HOLD_CONFIRMATIONS
    attempts = max(needed, int(max_attempts))
    confirmed = 0
    baseline_timing = dict(getattr(baseline_state, "timing", {}) or {})
    try:
        previous_snapshot_seq = int(
            baseline_timing["snapshot_seq"]) & 0xFFFF
    except (KeyError, TypeError, ValueError):
        previous_snapshot_seq = None
    previous_feedback_seq = None
    try:
        previous_timestamp = float(baseline_state.timestamp)
        if not math.isfinite(previous_timestamp):
            previous_timestamp = None
    except (AttributeError, TypeError, ValueError):
        previous_timestamp = None
    last_detail: dict = {"reason": "no_sample"}
    for attempt in range(1, attempts + 1):
        try:
            sampled = est.update(want_full_feedback=True)
        except Exception:
            sampled = None
        sample_ok, sample_detail = _stream_loss_hold_sample_ok(
            sampled, fallback,
            previous_snapshot_seq=previous_snapshot_seq,
            previous_feedback_seq=previous_feedback_seq,
            previous_timestamp=previous_timestamp,
            tilt_reference=tilt_reference,
            max_tilt_deg=max_tilt_deg,
            max_pose_delta_deg=max_pose_delta_deg,
            max_state_age_s=max_state_age_s,
            max_current_a=max_current_a,
            max_temp_c=max_temp_c,
            max_load_pct=max_load_pct,
        )
        last_detail = sample_detail
        snapshot_seq = sample_detail.get("snapshot_seq")
        if snapshot_seq is not None and (
                previous_snapshot_seq is None
                or _u16_seq_advanced(snapshot_seq, previous_snapshot_seq)):
            previous_snapshot_seq = int(snapshot_seq)
        feedback_seq = sample_detail.get("feedback_sample_seq")
        if feedback_seq is not None and (
                previous_feedback_seq is None
                or int(feedback_seq) > previous_feedback_seq):
            previous_feedback_seq = int(feedback_seq)
        timestamp = sample_detail.get("timestamp")
        if timestamp is not None and (
                previous_timestamp is None
                or float(timestamp) > previous_timestamp):
            previous_timestamp = float(timestamp)
        confirmed = confirmed + 1 if sample_ok else 0
        debug.event(
            "hold_after_stream_loss_sampled",
            attempt=attempt, confirmation=confirmed,
            confirmations_required=needed,
            state=_state_debug(sampled),
            **sample_detail,
            reanchored=False,
        )
        if confirmed >= needed:
            with drive._lock:
                drive.status = ("rl drive holding after stream loss"
                                + (" (IMU blind)"
                                   if sample_detail.get("imu_blind") else ""))
            debug.event(
                "hold_after_stream_loss_ok",
                pose_deg=[round(float(x) * RAD2DEG, 2) for x in fallback],
                confirmations=confirmed, attempts=attempt,
                last_confirmation=last_detail,
                reanchored=False,
            )
            return True
        if attempt < attempts:
            time.sleep(min(0.05, max(0.0, float(policy_dt))))
    debug.event(
        "hold_after_stream_loss_unconfirmed",
        pose_deg=[round(float(x) * RAD2DEG, 2) for x in fallback],
        confirmations=confirmed, attempts=attempts,
        last_confirmation=last_detail,
        reanchored=False,
    )
    return False

# Interactive learned-stand runs should release to joystick control once the
# trained height ramp has produced a calm upright pose. Full-profile holds are
# still available by disabling stand_handoff or by requesting extra_hold_s.
STAND_HANDOFF_STABLE_S = 0.75
STAND_HANDOFF_SETTLE_S = 0.25
STAND_HANDOFF_MAX_TILT_DEG = 7.0
STAND_HANDOFF_MAX_CURRENT_A = 2.2


def policy_control_hz_error(meta: dict, name: str = "policy") -> str | None:
    """Compatibility hook: playback now adapts instead of rejecting."""
    _ = (meta, name)
    return None

def policy_profile(policy: "NumpyPolicy", mode: str) -> dict:
    """Return the exact training profile declared by a v2 policy."""
    prof = (policy.meta.get("profile") or {}).get(mode)
    required = {"hold_s", "ramp_s", "target_m", "total_s"}
    if not isinstance(prof, dict) or not required.issubset(prof):
        missing = sorted(required - set(prof or {}))
        raise ValueError(
            f"policy profile {mode!r} is incomplete; missing {missing}")
    return {key: float(prof[key]) for key in sorted(required)}


def policy_joint_frame(policy: "NumpyPolicy", cfg: dict | None = None) -> str:
    """Validate the repository-wide robot-absolute policy contract."""
    del cfg
    source = policy.meta.get("name") or policy.meta.get("source") or "policy"
    return require_robot_abs_joint_frame(policy.meta, source=str(source))


def _state_for_policy_frame(state, joint_frame: str):
    """Return robot state after rejecting any non-canonical frame."""
    if joint_frame != FRAME_ROBOT_ABS:
        raise ValueError(f"unsupported policy joint frame {joint_frame!r}")
    return state


def _finite_float(value, default: float) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return float(default)
    return out if math.isfinite(out) else float(default)


def _positive_float(value, default: float) -> float:
    out = _finite_float(value, default)
    return out if out > 0.0 else float(default)


def _clamped_int(value, default: int, lo: int, hi: int) -> int:
    try:
        out = int(round(float(value)))
    except (TypeError, ValueError):
        out = int(default)
    return max(lo, min(hi, out))


@dataclass(frozen=True)
class PolicyTiming:
    """Per-episode timing chosen from the selected policy's contract."""

    policy_hz: float
    policy_dt: float
    trained_control_hz: float
    trained_control_hz_explicit: bool
    runner_config_hz: float

    @property
    def adapted(self) -> bool:
        return abs(self.policy_hz - self.runner_config_hz) > 1e-6


@dataclass(frozen=True)
class DriveWriteCadence:
    """Servo-bus write cadence for live joystick drive."""

    requested_hz: float
    write_hz: float
    write_dt: float
    write_every_ticks: int


def policy_training_hz(policy: "NumpyPolicy") -> float:
    """The control rate this policy was trained at.

    This is a hard deployment contract: qd filters, action-delta costs,
    phase clocks, and the observed plant dynamics are all tick-rate
    conditioned. A 25 Hz policy should not silently run at 50/100 Hz.
    """
    meta = policy.meta or {}
    if "training_hz" not in meta:
        src = meta.get("name") or meta.get("source") or "policy"
        raise ValueError(f"{src}: missing meta.training_hz")
    try:
        hz = float(meta["training_hz"])
    except (TypeError, ValueError) as exc:
        raise ValueError("meta.training_hz must be numeric") from exc
    if not math.isfinite(hz) or hz < 1.0 or hz > 200.0:
        raise ValueError(
            f"meta.training_hz must be finite and in [1, 200], got {hz!r}")
    return hz


def _policy_control_hz(policy: "NumpyPolicy") -> tuple[float, bool]:
    """Return the required trained policy decision Hz."""
    return policy_training_hz(policy), True


def _policy_timing(policy: "NumpyPolicy") -> PolicyTiming:
    trained_hz, explicit = _policy_control_hz(policy)
    policy_hz = _positive_float(trained_hz, LEGACY_POLICY_HZ)
    return PolicyTiming(
        policy_hz=policy_hz,
        policy_dt=1.0 / policy_hz,
        trained_control_hz=trained_hz,
        trained_control_hz_explicit=explicit,
        runner_config_hz=HZ,
    )


def _check_policy_control_hz(policy: "NumpyPolicy", role: str) -> str | None:
    """Compatibility hook: playback now adapts instead of rejecting."""
    _ = role
    _policy_timing(policy)
    return None


def _timing_late_grace(dt: float) -> float:
    return max(TIMING_LATE_GRACE_MIN_S, dt * TIMING_LATE_GRACE_FRAC)


def _timing_trip_reason(mode: str, tick: int, hz: float, late_s: float,
                        consecutive_late: int) -> str | None:
    dt = 1.0 / hz
    # The first MCU stream write can pay cache/transport setup costs that are
    # not representative of the steady 100 Hz loop.  Count that jitter in the
    # timing report, but do not turn one startup bubble into a torque cut.
    if mode == "walk" and tick < TIMING_WALK_STARTUP_GRACE_TICKS:
        return None
    grace = _timing_late_grace(dt)
    if late_s <= grace:
        return None
    hard_lag_s = (TIMING_WALK_HARD_LAG_S if mode == "walk"
                  else dt * TIMING_HARD_LAG_FRAC)
    if late_s >= hard_lag_s:
        return (f"{mode} timing overrun: tick {tick} missed the "
                f"{hz:g} Hz deadline by {late_s * 1000.0:.1f} ms")
    if consecutive_late >= TIMING_MAX_CONSECUTIVE_LATE:
        return (f"{mode} timing overrun: {consecutive_late} consecutive "
                f"ticks missed the {hz:g} Hz deadline")
    return None


def _ms_stats(values: list[float]) -> dict:
    if not values:
        return {"samples": 0}
    arr = np.asarray(values, dtype=float) * 1000.0
    return {
        "samples": int(arr.size),
        "mean_ms": round(float(np.mean(arr)), 3),
        "p50_ms": round(float(np.percentile(arr, 50)), 3),
        "p95_ms": round(float(np.percentile(arr, 95)), 3),
        "max_ms": round(float(np.max(arr)), 3),
    }


class _TimingStats:
    def __init__(self, period_s: float = DT, *, policy_cpu: bool = False):
        self.cadence = CadenceStats(
            period_s, grace_s=_timing_late_grace(period_s))
        self.count = 0
        self.keys = _TIMING_KEYS + (_POLICY_CPU_TIMING_KEYS if policy_cpu else ())
        self.maxes = {k: 0.0 for k in self.keys}
        self.totals = {k: 0.0 for k in self.keys}

    def add(self, timing: dict) -> None:
        self.count += 1
        for k in self.keys:
            v = float(timing.get(k) or 0.0)
            self.totals[k] += v
            self.maxes[k] = max(self.maxes[k], v)

    def summary(self) -> dict:
        if self.count <= 0:
            return {"ticks": 0, "cadence": self.cadence.summary()}
        out = {"ticks": self.count, "cadence": self.cadence.summary()}
        for k in self.keys:
            name = k[:-2] + "_ms"
            out["mean_" + name] = round(
                self.totals[k] * 1000.0 / self.count, 3)
            out["max_" + name] = round(self.maxes[k] * 1000.0, 3)
        if "policy_thread_cpu_s" in self.keys:
            out["cpu_clock"] = "thread_time"
            out["cpu_timing_scope"] = (
                "Calling control thread only; excludes native worker CPU. "
                "Off-CPU is wall minus thread CPU and does not distinguish "
                "GIL, scheduling, I/O or native-worker waits. "
                "Means include zero-cost ticks without a policy call.")
        return out


def _policy_cpu_timing(policy, wall_s: float, thread_cpu_s: float) -> dict:
    """Partition one policy stage without changing its action or phase clock."""
    actor_wall_s = policy.last_actor_wall_s if policy is not None else 0.0
    actor_cpu_s = policy.last_actor_thread_cpu_s if policy is not None else 0.0
    return {
        "policy_thread_cpu_s": thread_cpu_s,
        "actor_wall_s": actor_wall_s,
        "actor_thread_cpu_s": actor_cpu_s,
        "wrapper_thread_cpu_s": max(0.0, thread_cpu_s - actor_cpu_s),
        "policy_off_cpu_s": max(0.0, wall_s - thread_cpu_s),
        "actor_off_cpu_s": max(0.0, actor_wall_s - actor_cpu_s),
    }


def _policy_bus_profile(policy: "NumpyPolicy", cfg: dict) -> tuple[int, int]:
    """Bus profile requested by policy metadata, with config fallback."""
    meta = policy.meta or {}
    speed = meta.get("bus_write_speed",
                     cfg_get(cfg, "bus", "write_speed", default=400))
    acc = meta.get("bus_write_acc",
                   cfg_get(cfg, "bus", "write_acc", default=20))
    return (_clamped_int(speed, 400, 0, 4095),
            _clamped_int(acc, 20, 0, 254))


UNSTAMPED_ARTIFACT_SLEW_DEG_S = 37.5   # the pre-2026-09-27 contract every unstamped artifact trained under


def _policy_safety_max_delta_q_deg(policy: "NumpyPolicy", cfg: dict,
                                   policy_hz: float) -> tuple[float, bool]:
    """Policy-tick joint slew, preserving old policies under new config.

    A metadata value is a trained or separately evaluated per-policy-tick
    cap and wins. Without
    metadata the artifact predates the stamp and trained under the 37.5 deg/s
    contract: that envelope, at the selected policy cadence (1.5 deg/tick at
    25 Hz, 0.75 at 50 Hz, 0.375 at 100 Hz).  ``cfg`` is accepted for the call
    surface; the config default governs new training runs, not old artifacts.
    """
    # Artifacts without a stamped contract were exported before 2026-09-27 and
    # trained under the 37.5 deg/s slew order of 2026-08-24 (0.375 deg/tick at
    # 100 Hz).  They keep THAT slew regardless of today's config default (which
    # opened to the 2000-count bus, 175.8 deg/s): a policy runs at the slew it
    # learned, never at a looser one it never saw.  New artifacts carry
    # meta.safety.max_delta_q_deg (export_policy_np stamps the trained value).
    fallback = UNSTAMPED_ARTIFACT_SLEW_DEG_S / _positive_float(
        policy_hz, LEGACY_POLICY_HZ)
    meta = policy.meta or {}
    for key in ("safety_max_delta_q_deg", "max_delta_q_deg"):
        if key in meta:
            return _positive_float(meta[key], fallback), True
    safety = meta.get("safety")
    if isinstance(safety, dict) and "max_delta_q_deg" in safety:
        return _positive_float(safety["max_delta_q_deg"], fallback), True
    return fallback, False


def _policy_envelope(policy: "NumpyPolicy") -> tuple[float | None, float | None]:
    """(hip_min_deg, knee_hinge_max_deg) the artifact trained with, from meta["safety"]."""
    safety = (policy.meta or {}).get("safety")
    if not isinstance(safety, dict):
        return None, None
    def _f(key):
        v = safety.get(key)
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    return _f("hip_min_deg"), _f("knee_hinge_max_deg")


def _apply_policy_envelope(safety: SafetyLayer, policy: "NumpyPolicy",
                           host: str | None = None) -> tuple[float, float]:
    """The joint envelope this robot runs the policy in: the TIGHTEST of the runtime
    cfg, the artifact's trained envelope and this robot's measured stops
    (hexapod_core.hardware_envelope) -- a policy never gets to command past a stop
    it cannot see (2026-09-27: over_load stall at hinge 135.6 on hexapod2)."""
    from hexapod_core import hardware_envelope
    if host is None:
        host = socket.gethostname()
    safety.set_envelope(*_policy_envelope(policy))
    return safety.set_envelope(*hardware_envelope.stops_for(host))


def _apply_policy_safety_timing(safety: SafetyLayer, policy: "NumpyPolicy",
                                cfg: dict, timing: PolicyTiming
                                ) -> tuple[float, bool]:
    max_dq_deg, explicit = _policy_safety_max_delta_q_deg(
        policy, cfg, timing.policy_hz)
    safety.max_dq = math.radians(max_dq_deg)
    safety._hz = timing.policy_hz
    trip_s = _positive_float(
        cfg_get(cfg, "safety", "over_current_trip_s", default=0.8), 0.8)
    safety._over_current_trip_ticks = max(
        1, int(round(trip_s * timing.policy_hz)))
    return max_dq_deg, explicit


def _inner_stream_plan(policy: "NumpyPolicy", cfg: dict,
                       policy_hz: float | None = None
                       ) -> tuple[int, float, float]:
    """How to split one policy target into servo-stream substeps."""
    base_hz = _positive_float(policy_hz if policy_hz is not None else HZ, HZ)
    base_dt = 1.0 / base_hz
    meta = policy.meta or {}
    raw_hz = None
    for key in ("inner_stream_hz", "servo_inner_hz", "inner_hz"):
        if key in meta:
            raw_hz = meta[key]
            break
    if raw_hz is None:
        raw_hz = cfg_get(cfg, "control", "inner_hz", default=base_hz)
    requested_hz = _positive_float(raw_hz, base_hz)
    if requested_hz <= base_hz or base_hz >= INNER_SPLIT_MAX_POLICY_HZ:
        # One step_all round trip costs ~6 ms on the MCU bridge (the MCU polls 18 servos on the half-duplex servo bus;
        # hexapod2 2026-09-20).  Two per 20 ms tick left the 50 Hz policies at 20.7 ms service / 45.6 Hz, and every drive
        # ended on a timing overrun within 1-2 min.  Policies at >= INNER_SPLIT_MAX_POLICY_HZ get exactly one bus round
        # trip per policy tick; only slow (25 Hz) brains still stream interpolated sub-steps.
        return 1, base_hz, base_dt
    steps = max(1, min(MAX_INNER_STEPS, int(round(requested_hz / base_hz))))
    actual_hz = base_hz * steps
    return steps, actual_hz, 1.0 / actual_hz


def _drive_write_plan(policy: "NumpyPolicy", cfg: dict,
                      policy_hz: float | None = None) -> DriveWriteCadence:
    """Choose hardware write cadence without changing policy cadence.

    Learned obs/action/phase/safety still run at ``policy_hz``. The servo bus
    can be commanded at a lower divisor cadence when live traces show the
    transport cannot reliably complete one all-joint write per policy tick.
    """
    base_hz = _positive_float(policy_hz if policy_hz is not None else HZ, HZ)
    fallback_hz = min(base_hz, DRIVE_BUS_WRITE_MAX_HZ)
    meta = policy.meta or {}
    raw_hz = None
    for key in ("drive_write_hz", "bus_write_hz", "servo_write_hz"):
        if key in meta:
            raw_hz = meta[key]
            break
    if raw_hz is None:
        raw_hz = cfg_get(cfg, "control", "drive_write_hz",
                         default=fallback_hz)
    requested_hz = min(base_hz, _positive_float(raw_hz, fallback_hz))
    if requested_hz >= base_hz * 0.99:
        write_every = 1
    else:
        write_every = max(1, int(math.ceil(base_hz / requested_hz)))
    write_hz = base_hz / write_every
    return DriveWriteCadence(
        requested_hz=requested_hz,
        write_hz=write_hz,
        write_dt=1.0 / write_hz,
        write_every_ticks=write_every,
    )


def _policy_move_uses_async(mode: str, policy_hz: float) -> bool:
    """Use the bounded async transport only where the direct loop cannot fit.

    Legacy 25/50 Hz stance playback and the existing timed-walk path stay on
    their established transport.  The new 100 Hz stand/lower checkpoints use
    a 50 Hz write divisor while policy/obs/safety continue at trained cadence.
    """
    return (mode in ("stand", "lower")
            and float(policy_hz) > DRIVE_BUS_WRITE_MAX_HZ + 1e-6)


def _apply_safety_feedback_timing(
        safety: SafetyLayer, cfg: dict,
        acquisition_hz: float | None = None) -> float:
    """Express sustained-current debounce in fresh feedback samples.

    Direct and async policy ticks can both consume cached health values more
    often than the configured physical full-feedback acquisition cadence.
    ``SafetyLayer`` consumes each identified acquisition once, so convert its
    current trip count from policy ticks to fresh feedback frames.  An async
    sampler may additionally cap the achievable acquisition rate.
    """
    fallback_hz = (_positive_float(acquisition_hz, 10.0)
                   if acquisition_hz is not None else 10.0)
    configured_hz = _positive_float(
        cfg_get(cfg, "sensing", "full_feedback_hz", default=fallback_hz),
        fallback_hz)
    feedback_hz = configured_hz
    if acquisition_hz is not None:
        feedback_hz = min(
            _positive_float(acquisition_hz, configured_hz), configured_hz)
    safety.set_health_sample_hz(feedback_hz)
    return feedback_hz


def _apply_async_safety_feedback_timing(
        safety: SafetyLayer, cfg: dict, snapshot_hz: float) -> float:
    """Compatibility wrapper for async sampler call sites and tests."""
    return _apply_safety_feedback_timing(
        safety, cfg, acquisition_hz=snapshot_hz)


def _reconcile_safety_command_anchor(
        safety: SafetyLayer, q_robot_cmd: np.ndarray) -> None:
    """Align only the slew anchor with a partially delivered direct target.

    ``set_nominal`` is intentionally not used here: it would also reset the
    entry ramp and the current/temperature/incomplete-feedback debounces.  A
    rejected post-write snapshot changes only what target physically reached
    the bus, so those independent safety histories must remain intact.
    """
    q_cmd = np.asarray(q_robot_cmd, dtype=float).reshape(N_JOINTS)
    if not np.all(np.isfinite(q_cmd)):
        raise ValueError("safety command anchor must be finite")
    safety._last_safe = q_cmd.copy()


def _state_for_async_safety(state):
    """Hide replayed servo-health values from tick-counting safety checks.

    Position/IMU state remains available at every policy tick.  Current,
    load, and temperature remain cached on the state for logging, but only a
    newly delivered physical full-feedback read is allowed to advance or
    clear their debounces.
    """
    timing = dict(getattr(state, "timing", {}) or {})
    if timing.get("async_sample_seq") is None:
        return state
    if bool(timing.get("async_feedback_fresh",
                       timing.get("async_health_fresh"))):
        return state
    return replace(
        state,
        servo_load=None,
        servo_current=None,
        servo_temperature=None,
    )


def _u16_seq_advanced(current: int, previous: int) -> bool:
    """True only for forward movement of a wrapping uint16 sequence."""
    delta = (int(current) - int(previous)) & 0xFFFF
    return 0 < delta < 0x8000


def _probe_async_transport(bus, *, samples: int = 3,
                           max_age_s: float = DRIVE_ASYNC_STATE_MAX_AGE_S,
                           sample_gap_s: float = 0.01) -> dict:
    """Read-only proof that sequenced snapshot transport is advancing."""
    out: dict = {
        "source": "read_snapshot",
        "requested_samples": max(2, int(samples)),
        "snapshot_count": 0,
        "seq_first": None,
        "seq_last": None,
        "seq_advance_count": 0,
        "max_pos_age_ms": None,
        "max_imu_age_ms": None,
        "async_capable": False,
    }
    read_snapshot = getattr(bus, "read_snapshot", None)
    if not callable(read_snapshot):
        out.update(source="unsupported",
                   error="read_snapshot unavailable")
        return out

    seqs: list[int] = []
    pos_ages: list[float] = []
    imu_ages: list[float] = []
    error = ""
    for index in range(out["requested_samples"]):
        try:
            snap = read_snapshot()
        except Exception as exc:
            error = f"read_snapshot failed: {exc}"
            break
        if not isinstance(snap, dict):
            error = "read_snapshot returned no data"
            break
        try:
            seq = int(snap["seq"]) & 0xFFFF
            pos_age = float(snap["pos_age_ms"])
            imu_age = float(snap["imu_age_ms"])
        except (KeyError, TypeError, ValueError) as exc:
            error = f"invalid snapshot metadata: {exc}"
            break
        if (not math.isfinite(pos_age) or pos_age < 0.0
                or not math.isfinite(imu_age) or imu_age < 0.0):
            error = "snapshot ages are invalid"
            break
        seqs.append(seq)
        pos_ages.append(pos_age)
        imu_ages.append(imu_age)
        if index + 1 < out["requested_samples"] and sample_gap_s > 0.0:
            time.sleep(float(sample_gap_s))

    out["snapshot_count"] = len(seqs)
    if seqs:
        out["seq_first"] = seqs[0]
        out["seq_last"] = seqs[-1]
        out["seq_advance_count"] = sum(
            _u16_seq_advanced(cur, prev)
            for prev, cur in zip(seqs, seqs[1:]))
        out["max_pos_age_ms"] = round(max(pos_ages), 3)
        out["max_imu_age_ms"] = round(max(imu_ages), 3)
    max_age_ms = float(max_age_s) * 1000.0
    all_advanced = (len(seqs) == out["requested_samples"]
                    and out["seq_advance_count"] == len(seqs) - 1)
    imu_max_age_ms = DRIVE_IMU_MAX_AGE_S * 1000.0
    ages_ok = bool(pos_ages and imu_ages
                   and max(pos_ages) <= max_age_ms
                   and max(imu_ages) <= imu_max_age_ms)
    out["async_capable"] = bool(not error and all_advanced and ages_ok)
    if error:
        out["error"] = error
    elif not all_advanced:
        out["error"] = "snapshot sequence did not advance on every sample"
    elif not ages_ok:
        out["error"] = f"snapshot source age exceeds {max_age_ms:.1f} ms"
    return out


def _stream_state_is_stale(state) -> bool:
    timing = getattr(state, "timing", {}) or {}
    return bool(timing.get("stale_feedback"))


def _stale_stream_state(last_good_state, stale_ticks: int, q_cmd=None,
                        diag: dict | None = None):
    """Return a last-known-good RobotState marked as stale feedback."""
    if last_good_state is None:
        return None
    timing = dict(getattr(last_good_state, "timing", {}) or {})
    timing.update({
        "stale_feedback": True,
        "stale_ticks": int(stale_ticks),
    })
    if diag:
        timing["stale_diag"] = _json_safe(diag)
    kwargs = {
        "timestamp": time.monotonic(),
        "bus_ok": True,
        "timing": timing,
    }
    if q_cmd is not None and hasattr(last_good_state, "commanded_position"):
        kwargs["commanded_position"] = np.asarray(
            q_cmd, dtype=float).copy()
    return replace(last_good_state, **kwargs)


def _stream_target(bus, est: RobotStateEstimator,
                   q_from_robot: np.ndarray, q_to_robot: np.ndarray, *,
                   t_next: float, inner_steps: int, inner_dt: float,
                   write_speed: int, write_acc: int,
                   abort_check, last_good_state=None,
                   stale_ticks: int = 0,
                   max_stale_ticks: int = 0,
                   max_state_age_s: float | None = None,
                   on_write_success=None,
                   ) -> tuple[object | None, float, int, str, int, int, dict]:
    """Write interpolated servo targets up to q_to_robot.

    The caller still runs the policy once per selected policy tick. This
    helper only smooths the command sent to the MCU/bus and returns the
    latest sampled robot state at the end of that policy tick.
    """
    state_robot = last_good_state
    overruns = 0
    stale_samples = 0
    stream_t0 = time.monotonic()
    write_s = 0.0
    read_s = 0.0
    lag_s = 0.0
    stale_ticks = max(0, int(stale_ticks))
    max_stale_ticks = max(0, int(max_stale_ticks))
    q_from = np.asarray(q_from_robot, dtype=float)
    q_to = np.asarray(q_to_robot, dtype=float)
    steps = max(1, int(inner_steps))
    step_all = bus.step_all
    last_diag: dict | None = None

    def snapshot_freshness_error(snap, diag: dict) -> str:
        """Validate step_all cache identity before estimator mutation."""
        max_age_ms = DRIVE_ASYNC_STATE_MAX_AGE_S * 1000.0
        diag["snapshot_max_age_ms"] = round(max_age_ms, 3)
        if not isinstance(snap, dict):
            return ("step_all snapshot metadata invalid: expected mapping, "
                    f"got {type(snap).__name__}")

        raw_seq = snap.get("seq")
        try:
            seq_value = float(raw_seq)
        except (TypeError, ValueError):
            return f"step_all snapshot_seq missing/invalid: {raw_seq!r}"
        if (isinstance(raw_seq, bool) or not math.isfinite(seq_value)
                or not seq_value.is_integer()
                or not 0.0 <= seq_value <= 65535.0):
            return f"step_all snapshot_seq missing/invalid: {raw_seq!r}"
        seq = int(seq_value)
        diag["snapshot_seq_normalized"] = seq

        for key in ("pos_age_ms", "imu_age_ms"):
            raw_age = snap.get(key)
            try:
                age_ms = float(raw_age)
            except (TypeError, ValueError):
                return f"step_all snapshot {key} missing/invalid: {raw_age!r}"
            # Positions strict; the IMU may be a bit stale (held last attitude).
            key_cap_ms = (max_age_ms if key == "pos_age_ms"
                          else DRIVE_IMU_MAX_AGE_S * 1000.0)
            if key == "imu_age_ms" and age_ms > max_age_ms:
                diag["imu_blind"] = True
            if (not math.isfinite(age_ms) or age_ms < 0.0
                    or age_ms > key_cap_ms):
                return (f"step_all snapshot {key} {raw_age!r} outside "
                        f"0..{key_cap_ms:.1f} ms")

        previous_raw = dict(
            getattr(last_good_state, "timing", {}) or {}).get(
                "snapshot_seq")
        if previous_raw is not None:
            try:
                previous_value = float(previous_raw)
            except (TypeError, ValueError):
                return ("last accepted state snapshot_seq invalid: "
                        f"{previous_raw!r}")
            if (isinstance(previous_raw, bool)
                    or not math.isfinite(previous_value)
                    or not previous_value.is_integer()
                    or not 0.0 <= previous_value <= 65535.0):
                return ("last accepted state snapshot_seq invalid: "
                        f"{previous_raw!r}")
            previous = int(previous_value)
            diag["previous_snapshot_seq"] = previous
            if not _u16_seq_advanced(seq, previous):
                return ("step_all snapshot_seq did not advance "
                        f"({previous} -> {seq})")
        return ""

    def stream_timing() -> dict:
        return {
            "stream_s": time.monotonic() - stream_t0,
            "write_s": write_s,
            "read_s": read_s,
            "lag_s": lag_s,
        }

    for sub in range(1, steps + 1):
        if abort_check():
            return (
                state_robot, t_next, overruns, "aborted", stale_ticks,
                stale_samples, stream_timing())
        if max_state_age_s is not None:
            # Persistent drive retains its freshness cap before the next
            # target, now using the previous combined-S result directly.
            prior_timing = dict(getattr(last_good_state, "timing", {}) or {})
            try:
                elapsed_s = time.monotonic() - last_good_state.timestamp
                prior_age = (elapsed_s
                             + float(prior_timing["pos_age_ms"]) / 1000.0)
                prior_imu_age = (elapsed_s
                                 + float(prior_timing["imu_age_ms"]) / 1000.0)
            except (AttributeError, KeyError, TypeError, ValueError):
                prior_age = prior_imu_age = math.inf
            # Positions strict; the IMU has its own larger cap (held attitude).
            if (not math.isfinite(prior_age) or prior_age > max_state_age_s
                    or prior_imu_age > DRIVE_IMU_MAX_AGE_S
                    or not getattr(last_good_state, "bus_ok", False)
                    or not getattr(last_good_state, "imu_ok", False)):
                return (last_good_state, t_next, overruns,
                        "feedback stale during stream", stale_ticks + 1,
                        stale_samples + 1, stream_timing())
        alpha = sub / steps
        q_cmd = q_to if sub == steps else q_from + (q_to - q_from) * alpha
        est.set_commanded(q_cmd)
        q_cmd_deg = (q_cmd * RAD2DEG).tolist()
        state_robot = None
        diag = {
            "transport": "step_all",
            "substep": sub,
            "inner_steps": steps,
            "stale_ticks_before": stale_ticks,
            "write_speed": int(write_speed),
            "write_acc": int(write_acc),
        }
        op_t = time.monotonic()
        try:
            snap = step_all(q_cmd_deg, speed=write_speed,
                            acc=write_acc)
            if snap is not None and on_write_success is not None:
                on_write_success(q_cmd)
        except Exception as e:
            diag["transport_error"] = repr(e)
            snap = None
        write_s += time.monotonic() - op_t
        if snap is not None and max_state_age_s is not None:
            # A missing position slot must not zero-fill the velocity
            # filter or advance another learned target. Hold this target
            # and retry read-only snapshots; three fresh misses confirm
            # a missing servo. Invalid/stale metadata is a separate stop.
            previous_seq = prior_timing.get("snapshot_seq")
            persistently_missing = set(range(N_JOINTS))
            for position_attempt in range(3):
                try:
                    seq = int(snap["seq"]) & 0xFFFF
                    ages = [float(snap[key]) for key in
                            ("pos_age_ms", "imu_age_ms")]
                    valid = (_u16_seq_advanced(seq, int(previous_seq))
                             and all(math.isfinite(age) and
                                     0.0 <= age <= max_state_age_s * 1000.0
                                     for age in ages))
                except (KeyError, TypeError, ValueError):
                    valid = False
                if not valid:
                    diag["snapshot_freshness_rejected"] = True
                    snap = None
                    break
                previous_seq = seq
                positions = snap.get("pos_deg") or {}
                missing = [j for j in range(N_JOINTS) if j not in positions]
                if not missing:
                    break
                persistently_missing.intersection_update(missing)
                diag["position_missing_ids"] = missing
                diag["position_missing_samples"] = position_attempt + 1
                if position_attempt == 2:
                    if persistently_missing:
                        return (last_good_state, t_next, overruns,
                                "persistent missing servo positions: "
                                f"{sorted(persistently_missing)}",
                                stale_ticks + 3, stale_samples + 3,
                                stream_timing())
                    # Different isolated slot misses do not identify a
                    # persistently missing servo. End the bounded retry
                    # as a recoverable transport stop, retaining torque.
                    snap = None
                    break
                time.sleep(inner_dt)
                op_t = time.monotonic()
                try:
                    snap = bus.read_snapshot()
                except Exception as e:
                    diag["position_retry_error"] = repr(e)
                    snap = None
                read_s += time.monotonic() - op_t
        if snap is not None:
            if isinstance(snap, dict):
                diag["snapshot_seq"] = snap.get("seq")
                diag["pos_age_ms"] = snap.get("pos_age_ms")
                diag["imu_age_ms"] = snap.get("imu_age_ms")
            else:
                diag["snapshot_type"] = type(snap).__name__
            freshness_error = snapshot_freshness_error(snap, diag)
            if freshness_error:
                # A duplicate/old/malformed MCU cache is missing
                # feedback, not a new observation.  In particular, do
                # not let update_from_snapshot advance qd/attitude
                # filters before the bounded stale path handles it.
                diag["snapshot_rejected"] = True
                diag["snapshot_freshness_error"] = freshness_error
            else:
                diag["snapshot_freshness_ok"] = True
                update_from_snapshot = getattr(
                    est, "update_from_snapshot", None)
                if callable(update_from_snapshot):
                    state_robot = update_from_snapshot(snap)
                else:
                    diag["snapshot_consumer"] = "est.update_fallback"
                    state_robot = est.update()
        else:
            # A framing/checksum miss on the combined transaction. The goal
            # may or may not have been applied; the sample is missing and is
            # handled by the bounded stale path below. There is no re-send
            # through a separate write + read path any more.
            diag["step_all_none"] = True

        t_next += inner_dt
        lag = time.monotonic() - t_next
        if lag > 0:
            overruns += 1
            diag["overrun_lag_ms"] = round(float(lag) * 1000.0, 3)
            lag_s = max(lag_s, float(lag))
            t_next = time.monotonic()
        else:
            time.sleep(-lag)

        if state_robot is not None:
            timing = dict(getattr(state_robot, "timing", {}) or {})
            diag["state_source"] = timing.get("source")
            diag["state_bus_ok"] = bool(getattr(state_robot, "bus_ok", False))
            diag["state_imu_ok"] = bool(getattr(state_robot, "imu_ok", False))
            diag["state_t_total_ms"] = round(
                float(timing.get("t_total") or 0.0) * 1000.0, 3)
            if timing.get("snapshot_seq") is not None:
                diag["state_snapshot_seq"] = timing.get("snapshot_seq")
            if timing.get("pos_age_ms") is not None:
                diag["state_pos_age_ms"] = timing.get("pos_age_ms")
            if timing.get("imu_age_ms") is not None:
                diag["state_imu_age_ms"] = timing.get("imu_age_ms")
        if last_good_state is not None:
            good_timing = dict(getattr(last_good_state, "timing", {}) or {})
            diag["last_good_age_ms"] = round(
                max(0.0, time.monotonic()
                    - float(getattr(last_good_state, "timestamp", 0.0)))
                * 1000.0, 1)
            diag["last_good_source"] = good_timing.get("source")
            if good_timing.get("snapshot_seq") is not None:
                diag["last_good_snapshot_seq"] = good_timing.get("snapshot_seq")
            if good_timing.get("pos_age_ms") is not None:
                diag["last_good_pos_age_ms"] = good_timing.get("pos_age_ms")
            if good_timing.get("imu_age_ms") is not None:
                diag["last_good_imu_age_ms"] = good_timing.get("imu_age_ms")
        last_diag = diag
        if (state_robot is None or not state_robot.bus_ok
                or (max_state_age_s is not None and not state_robot.imu_ok)):
            stale_ticks += 1
            stale_samples += 1
            diag["stale_ticks_after"] = stale_ticks
            diag["stale_samples_total"] = stale_samples
            diag["max_stale_ticks"] = max_stale_ticks
            pending = bool(
                last_good_state is not None
                and stale_ticks <= max_stale_ticks)
            if pending:
                # step_all has already sent q_cmd.  Stop interpolation at that
                # exact command: the caller will repeat only q_cmd until a new
                # snapshot sequence arrives, without re-running the policy.
                diag["stale_pending"] = True
            if last_good_state is not None:
                state_robot = _stale_stream_state(
                    last_good_state, stale_ticks, q_cmd=q_cmd,
                    diag=diag)
            if pending:
                return (state_robot, t_next, overruns,
                        DIRECT_STREAM_STALE_PENDING, stale_ticks,
                        stale_samples, stream_timing())
            if (last_good_state is not None
                    and stale_ticks <= max_stale_ticks):
                continue
            return (state_robot, t_next, overruns,
                    "feedback stale during stream", stale_ticks,
                    stale_samples, stream_timing())
        if getattr(state_robot, "timing", None) is not None:
            # The diagnostic is already made from JSON-native scalars. Leave
            # serialization to the debug writer instead of walking it each tick.
            state_robot.timing["stream_diag"] = last_diag or diag
        last_good_state = state_robot
        stale_ticks = 0
    return (state_robot, t_next, overruns, "", stale_ticks, stale_samples,
            stream_timing())


_ASYNC_SAMPLER_GUARD = threading.local()


def _register_async_sampler(sampler) -> None:
    active = getattr(_ASYNC_SAMPLER_GUARD, "active", None)
    if active is None:
        active = []
        _ASYNC_SAMPLER_GUARD.active = active
    if sampler not in active:
        active.append(sampler)


def _unregister_async_sampler(sampler) -> None:
    active = getattr(_ASYNC_SAMPLER_GUARD, "active", None)
    if active is not None and sampler in active:
        active.remove(sampler)


def _stop_active_async_samplers() -> None:
    """Exception guard for worker-owned background sampler threads."""
    active = list(getattr(_ASYNC_SAMPLER_GUARD, "active", ()) or ())
    failures: list[str] = []
    for sampler in reversed(active):
        try:
            sampler.stop()
        except Exception as exc:
            failures.append(str(exc))
    if failures:
        raise AsyncSamplerCleanupError(
            "async sampler cleanup failed; bus use remains blocked: "
            + "; ".join(failures))


class _AsyncSnapshotSampler:
    """Background state reader for high-rate learned-policy playback.

    The MCU already free-runs the expensive servo/IMU acquisition. This
    thread only copies those caches over the host link at a lower rate so
    the 100 Hz policy loop can keep its hot path to write-only commands.

    ``latest()`` assigns a host-side sequence to each completed acquisition
    and delivers its freshness marker exactly once.  The RobotState (including
    cached current/load/temperature) may be reused between acquisitions, but
    ``timing.full_feedback``/``async_health_fresh`` may never be replayed: the
    safety layer's consecutive-sample debounces depend on that distinction.
    """

    def __init__(self, bus, cfg: dict, *, initial_state=None,
                 hz: float = DRIVE_ASYNC_SNAPSHOT_HZ,
                 max_age_s: float = DRIVE_ASYNC_STATE_MAX_AGE_S):
        self.cfg = cfg
        self.bus = bus
        self.est = RobotStateEstimator(bus, cfg)
        self.interval_s = 1.0 / max(1.0, float(hz))
        requested_age_s = _positive_float(
            max_age_s, DRIVE_ASYNC_STATE_MAX_AGE_S)
        self.max_age_s = min(requested_age_s,
                             DRIVE_ASYNC_STATE_MAX_AGE_S)
        self._latest = None
        self._latest_good = None
        self._sample_seq = 0
        self._delivered_seq: int | None = None
        self._last_mcu_snapshot_seq: int | None = None
        self._health_timestamp: float | None = None
        self._feedback_timestamp: float | None = None
        self._motion_ready = False
        self._stop_failed = False
        if initial_state is not None:
            initial_timing = dict(
                getattr(initial_state, "timing", {}) or {})
            # If preflight itself came from the MCU stream, the first
            # background sample must advance beyond it.  Otherwise a frozen
            # cache could be counted once merely because the host sampler is
            # new (the remaining readiness samples would still reject it,
            # but no accepted stream sample should be physically duplicate).
            if initial_timing.get("snapshot_seq") is not None:
                try:
                    self._last_mcu_snapshot_seq = (
                        int(initial_timing["snapshot_seq"]) & 0xFFFF)
                except (TypeError, ValueError):
                    pass
            initial_timing.update({
                "async_sample_seq": 0,
                "async_source_full_feedback": (
                    self._source_full_feedback_complete(initial_state)),
            })
            tagged_initial = replace(initial_state, timing=initial_timing)
            self._latest = tagged_initial
            if getattr(tagged_initial, "bus_ok", False):
                self._latest_good = tagged_initial
                if self._source_full_feedback_complete(tagged_initial):
                    self._health_timestamp = float(
                        getattr(tagged_initial, "timestamp", time.monotonic()))
                    self._feedback_timestamp = self._health_timestamp
        self._cmd = (np.asarray(getattr(initial_state, "commanded_position",
                                        np.zeros(N_JOINTS)), dtype=float)
                     .reshape(N_JOINTS).copy())
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.samples = 0
        self.good_samples = 0
        self.errors = 0
        self.physical_rejects = 0
        self.last_error = ""
        self.update_times: list[float] = []

    def start(self, *, delay_s: float = 0.0) -> None:
        require_bus_available(self.bus)
        if self._stop_failed or self._stop.is_set():
            raise RuntimeError("async snapshot sampler cannot be restarted")
        if self._thread is not None:
            return
        _register_async_sampler(self)
        self._thread = threading.Thread(
            target=self._run, args=(max(0.0, float(delay_s)),),
            name="rl-drive-snapshot",
            daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._motion_ready = False
        thread = self._thread
        if thread is not None and thread.is_alive():
            # Bound this join, not the whole serial transaction: its staged
            # reads/lock wait may take longer. A live reader quarantines the
            # bus across worker threads until a later successful join.
            thread.join(timeout=max(2.5, self.interval_s * 2.0))
        if thread is not None and thread.is_alive():
            with self._lock:
                self._stop_failed = True
                self.last_error = "async snapshot sampler failed to stop"
            # Deliberately retain both the live thread handle and registry
            # entry. Callers must not start foreground bus recovery now.
            quarantine_bus(self.bus, self, self.last_error)
            raise AsyncSamplerCleanupError(self.last_error)
        clear_bus_quarantine(self.bus, self)
        self._thread = None
        _unregister_async_sampler(self)

    def set_commanded(self, q_rad: np.ndarray) -> None:
        with self._lock:
            self._cmd = np.asarray(q_rad, dtype=float).reshape(
                N_JOINTS).copy()

    def mark_motion_ready(self) -> None:
        with self._lock:
            self._motion_ready = True

    @property
    def motion_ready(self) -> bool:
        with self._lock:
            return self._motion_ready

    def latest(self) -> tuple[object | None, float | None, dict]:
        with self._lock:
            state = self._latest_good
            now = time.monotonic()
            if state is None:
                return None, None, self._stats_locked(now)
            timing = dict(getattr(state, "timing", {}) or {})
            seq = int(timing.get("async_sample_seq", 0))
            sample_fresh = seq != self._delivered_seq
            if sample_fresh:
                self._delivered_seq = seq
            source_full_feedback = bool(
                timing.get("async_source_full_feedback",
                           timing.get("full_feedback")))
            health_fresh = sample_fresh and source_full_feedback
            source_feedback_sample = bool(
                timing.get("feedback_sample_fresh",
                           timing.get("full_feedback_attempted")))
            feedback_sample_fresh = sample_fresh and source_feedback_sample
            host_age_s = max(
                0.0, now - float(getattr(state, "timestamp", 0.0)))
            mcu_age_s = 0.0
            if timing.get("snapshot_seq") is not None:
                mcu_age_s = max(
                    float(timing.get("pos_age_ms") or 0.0),
                    float(timing.get("imu_age_ms") or 0.0)) / 1000.0
            # Firmware age is already present when the host acquires the
            # cache; add subsequent host residence rather than considering
            # only the most recent Python timestamp.
            age_s = host_age_s + mcu_age_s
            health_age_s = (None if self._health_timestamp is None else
                            max(0.0, now - self._health_timestamp))
            feedback_age_s = (None if self._feedback_timestamp is None else
                              max(0.0, now - self._feedback_timestamp))
            # A fresh incomplete scan must reach SafetyLayer's existing
            # three-distinct-scan missing-ID debounce. Timing the last
            # *complete* scan instead stops after just one miss at 10 Hz.
            # Still require an established complete baseline and a recent
            # acquisition; held data or a stalled reader cannot extend it.
            health_ok = (self._has_servo_health(state)
                         and health_age_s is not None
                         and feedback_age_s is not None
                         and feedback_age_s <= self.max_age_s)
            timing.update({
                "async_sample_fresh": sample_fresh,
                "async_health_fresh": health_fresh,
                "async_feedback_fresh": feedback_sample_fresh,
                "async_health_ok": health_ok,
                "async_health_age_ms": (
                    round(health_age_s * 1000.0, 3)
                    if health_age_s is not None else None),
                "async_feedback_age_ms": (
                    round(feedback_age_s * 1000.0, 3)
                    if feedback_age_s is not None else None),
                "async_host_age_ms": round(host_age_s * 1000.0, 3),
                "async_mcu_age_ms": round(mcu_age_s * 1000.0, 3),
                # SafetyLayer uses this exact key for its fresh-temperature
                # debounce.  Never let a cached state replay it.
                "full_feedback": health_fresh,
                "full_feedback_attempted": feedback_sample_fresh,
                "feedback_sample_fresh": feedback_sample_fresh,
            })
            delivered = replace(state, timing=timing)
            return delivered, age_s, self._stats_locked(now)

    def stats(self) -> dict:
        with self._lock:
            return self._stats_locked(time.monotonic())

    @staticmethod
    def _has_servo_health(state) -> bool:
        for key in ("servo_load", "servo_current", "servo_temperature"):
            value = getattr(state, key, None)
            if value is None:
                return False
            try:
                arr = np.asarray(value, dtype=float).reshape(N_JOINTS)
            except (TypeError, ValueError):
                return False
            if not np.all(np.isfinite(arr)):
                return False
        return True

    @classmethod
    def _source_full_feedback_complete(cls, state) -> bool:
        timing = dict(getattr(state, "timing", {}) or {})
        try:
            count = int(timing.get("full_feedback_count", -1))
            ids = sorted(int(value) for value in
                         timing.get("full_feedback_ids", ()))
        except (TypeError, ValueError):
            return False
        return bool(
            timing.get("full_feedback")
            and timing.get("full_feedback_complete")
            and count == N_JOINTS
            and ids == list(range(N_JOINTS))
            and cls._has_servo_health(state))

    def _stats_locked(self, now: float) -> dict:
        health_age_s = (None if self._health_timestamp is None else
                        max(0.0, now - self._health_timestamp))
        feedback_age_s = (None if self._feedback_timestamp is None else
                          max(0.0, now - self._feedback_timestamp))
        timing = dict(getattr(self._latest_good, "timing", {}) or {})
        return {
            "snapshot_hz": round(1.0 / self.interval_s, 3),
            "max_age_ms": round(self.max_age_s * 1000.0, 1),
            "samples": int(self.samples),
            "good_samples": int(self.good_samples),
            "latest_sample_seq": int(self._sample_seq),
            "delivered_sample_seq": self._delivered_seq,
            "motion_ready": self._motion_ready,
            "stop_failed": self._stop_failed,
            "thread_alive": bool(
                self._thread is not None and self._thread.is_alive()),
            "health_age_ms": (round(health_age_s * 1000.0, 3)
                              if health_age_s is not None else None),
            "feedback_age_ms": (round(feedback_age_s * 1000.0, 3)
                                if feedback_age_s is not None else None),
            "feedback_valid_count": timing.get("feedback_valid_count"),
            "feedback_missing_ids": timing.get("feedback_missing_ids"),
            "errors": int(self.errors),
            "physical_rejects": int(self.physical_rejects),
            "last_error": self.last_error or None,
            "update": _ms_stats(self.update_times[-128:]),
        }

    def _physical_timing_error_locked(self, timing: dict) -> str:
        """Validate MCU cache metadata before any stateful filtering."""
        timing = dict(timing or {})
        source = str(timing.get("source") or "")
        raw_seq = timing.get("snapshot_seq")
        stream_state = raw_seq is not None or source in {
            "read_snapshot", "step_all"}
        if not stream_state:
            # Synthetic/simulation estimators without MCU cache metadata use
            # a new host acquisition sequence. The hardware estimator only
            # produces sequenced snapshot sources (rl_move/robot_state.py).
            return ""
        if raw_seq is None:
            return "stream snapshot missing snapshot_seq"
        try:
            seq = int(raw_seq) & 0xFFFF
        except (TypeError, ValueError):
            return f"invalid snapshot_seq {raw_seq!r}"
        max_age_ms = self.max_age_s * 1000.0
        for key in ("pos_age_ms", "imu_age_ms"):
            try:
                age_ms = float(timing[key])
            except (KeyError, TypeError, ValueError):
                return f"stream snapshot missing/invalid {key}"
            if (not math.isfinite(age_ms) or age_ms < 0.0
                    or age_ms > max_age_ms):
                return (f"stream snapshot {key} {age_ms!r} exceeds "
                        f"{max_age_ms:.1f} ms")
        previous = self._last_mcu_snapshot_seq
        if previous is not None and not _u16_seq_advanced(seq, previous):
            return (f"stream snapshot_seq did not advance "
                    f"({previous} -> {seq})")
        self._last_mcu_snapshot_seq = seq
        return ""

    def _physical_state_error_locked(self, state) -> str:
        """Compatibility wrapper for tests/diagnostics with RobotState."""
        return self._physical_timing_error_locked(
            dict(getattr(state, "timing", {}) or {}))

    def _run(self, delay_s: float) -> None:
        if delay_s and self._stop.wait(delay_s):
            return
        next_t = time.monotonic()
        while not self._stop.is_set():
            with self._lock:
                q_cmd = self._cmd.copy()
            self.est.set_commanded(q_cmd)
            t0 = time.perf_counter()
            physical_error = ""
            try:
                # Async hardware motion has no legacy fallback. Validate the
                # raw firmware sequence/ages before update_from_snapshot can
                # mutate the velocity or attitude filters.
                read_snapshot = getattr(self.bus, "read_snapshot", None)
                if not callable(read_snapshot):
                    snap = None
                    physical_error = (
                        "sequenced snapshot transport is unavailable")
                else:
                    snap = read_snapshot()
                    if not isinstance(snap, dict):
                        physical_error = (
                            "sequenced snapshot transport returned no data")
                    else:
                        physical_error = self._physical_timing_error_locked({
                            "source": "read_snapshot",
                            "snapshot_seq": snap.get("seq"),
                            "pos_age_ms": snap.get("pos_age_ms"),
                            "imu_age_ms": snap.get("imu_age_ms"),
                        })
                if physical_error or self._stop.is_set():
                    state = None
                else:
                    state = self.est.update_from_snapshot(
                        snap, want_full_feedback=False,
                        source="read_snapshot")
                    if state is None:
                        physical_error = "snapshot state conversion failed"
                    elif self._stop.is_set():
                        state = None
                    else:
                        # Force one health acquisition per sampler tick, but
                        # check cancellation between the bounded snapshot and
                        # feedback transactions. This avoids a 0.5+1.5 s
                        # uninterruptible fallback chain during shutdown.
                        state = self.est.update_feedback(state)
                err = ""
            except Exception as e:
                state = None
                err = repr(e)
            elapsed = time.perf_counter() - t0
            if self._stop.is_set():
                return
            with self._lock:
                self.samples += 1
                self.update_times.append(elapsed)
                if len(self.update_times) > 256:
                    del self.update_times[:-128]
                if physical_error:
                    self.errors += 1
                    self.physical_rejects += 1
                    self.last_error = physical_error
                if state is not None and not physical_error:
                    self._sample_seq += 1
                    timing = dict(getattr(state, "timing", {}) or {})
                    source_full_feedback = (
                        self._source_full_feedback_complete(state))
                    timing.update({
                        "async_sample_seq": self._sample_seq,
                        "async_source_full_feedback": source_full_feedback,
                    })
                    tagged = replace(state, timing=timing)
                    self._latest = tagged
                    if getattr(state, "bus_ok", False):
                        self._latest_good = tagged
                        self.good_samples += 1
                        if timing.get("feedback_sample_fresh",
                                      timing.get("full_feedback_attempted")):
                            self._feedback_timestamp = float(
                                getattr(tagged, "timestamp",
                                        time.monotonic()))
                        if (source_full_feedback
                                and self._has_servo_health(tagged)):
                            self._health_timestamp = float(
                                getattr(tagged, "timestamp",
                                        time.monotonic()))
                        self.last_error = ""
                    else:
                        self.errors += 1
                        self.last_error = "snapshot bus not ok"
                elif state is None and not physical_error:
                    self.errors += 1
                    self.last_error = err or "snapshot unavailable"
            next_t = max(next_t + self.interval_s, time.monotonic())
            wait_s = max(0.0, next_t - time.monotonic())
            if wait_s and self._stop.wait(wait_s):
                return


def _async_health_safety_error(safety: SafetyLayer, state) -> str:
    """Immediate screening gate using SafetyLayer's health semantics."""
    timing = dict(getattr(state, "timing", {}) or {})
    gate = SafetyLayer(safety.cfg)
    gate.max_temp = safety.max_temp
    gate.max_current = safety.max_current
    gate.max_load = safety.max_load
    gate._over_temp_trip_ticks = 1  # noqa: SLF001
    gate._over_current_trip_ticks = 1  # noqa: SLF001
    gate._over_load_trip_ticks = 1  # noqa: SLF001
    status = gate.check_servo_health(state)
    if status is not None and status.reason in {
            "over_temp", "over_current", "over_load"}:
        suffix = f" ({status.detail})" if status.detail else ""
        return f"{status.reason}{suffix}"
    if not timing.get("async_feedback_fresh",
                      timing.get("async_health_fresh")):
        return "servo feedback is not fresh"
    if not _AsyncSnapshotSampler._source_full_feedback_complete(state):
        count = timing.get(
            "feedback_valid_count", timing.get("full_feedback_count"))
        return f"servo feedback is incomplete ({count}/{N_JOINTS})"
    return ""


def _readiness_health_gate(safety: SafetyLayer) -> SafetyLayer:
    """Independent debounce state for motionless readiness probation."""
    gate = SafetyLayer(safety.cfg)
    gate.max_temp = safety.max_temp
    gate.max_current = safety.max_current
    gate.max_load = safety.max_load
    gate._over_temp_trip_ticks = safety._over_temp_trip_ticks  # noqa: SLF001
    gate._over_current_trip_ticks = (  # noqa: SLF001
        safety._over_current_trip_ticks)  # noqa: SLF001
    gate._incomplete_feedback_trip_ticks = (  # noqa: SLF001
        safety._incomplete_feedback_trip_ticks)  # noqa: SLF001
    return gate


def _await_async_sampler_ready(
        sampler: _AsyncSnapshotSampler, abort_check, *,
        min_good_samples: int = ASYNC_READY_GOOD_SAMPLES,
        timeout_s: float | None = None,
        health_safety: SafetyLayer | None = None,
        ) -> tuple[object | None, dict, str]:
    """Require consecutive advancing, complete, safe health samples."""
    needed = max(1, int(min_good_samples))
    health_safety = health_safety or SafetyLayer(sampler.cfg)
    health_gate = _readiness_health_gate(health_safety)
    if timeout_s is None:
        # Motion remains inhibited throughout probation. Give real 10 Hz
        # health reads enough time to confirm the configured sustained trip;
        # a one-second timeout otherwise hid a two-second current fault as
        # an ordinary freshness failure, leaving the unsafe hold energized.
        confirmation_samples = max(
            needed, health_gate._over_current_trip_ticks,  # noqa: SLF001
            health_gate._over_temp_trip_ticks,  # noqa: SLF001
            health_gate._incomplete_feedback_trip_ticks)  # noqa: SLF001
        timeout_s = max(ASYNC_READY_TIMEOUT_S,
                        (confirmation_samples + 2) * sampler.interval_s)
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    seen: set[int] = set()
    consecutive_good = 0
    last_seq: int | None = None
    last_error_count = 0
    last_health_error = "no fresh background sample"
    last_state = None
    last_age_s = None
    last_stats: dict = {}
    while time.monotonic() < deadline:
        if abort_check():
            return last_state, {
                "good_sequences": len(seen),
                "consecutive_healthy": consecutive_good,
                "last_health_error": last_health_error,
                "sampler": last_stats,
            }, "aborted"
        state, age_s, stats = sampler.latest()
        last_state, last_age_s, last_stats = state, age_s, stats
        timing = dict(getattr(state, "timing", {}) or {}) \
            if state is not None else {}
        seq = timing.get("async_sample_seq")
        error_count = int(stats.get("errors") or 0)
        if error_count > last_error_count:
            consecutive_good = 0
            last_health_error = str(
                stats.get("last_error") or "background sampler error")
        last_error_count = error_count
        base_healthy = bool(
            state is not None
            and getattr(state, "bus_ok", False)
            and getattr(state, "imu_ok", False)
            and age_s is not None
            and age_s <= sampler.max_age_s
            and timing.get("async_health_ok"))
        # Sequence zero is the foreground initial state, not proof that the
        # background estimator has advanced.
        if (timing.get("async_sample_fresh") and seq is not None
                and int(seq) > 0 and int(seq) != last_seq):
            last_seq = int(seq)
            seen.add(last_seq)
            health_status = health_gate.check_servo_health(state)
            if (health_status is not None
                    and health_status.reason in {
                        "over_temp", "over_current", "over_load",
                        "incomplete_feedback"}):
                detail = health_status.detail or health_status.reason
                failure = AsyncReadinessFailure(
                    f"async physical health trip: {health_status.reason} "
                    f"({detail})",
                    kind="physical_health", reason=health_status.reason,
                    detail=detail)
                return state, {
                    "good_sequences": len(seen),
                    "consecutive_healthy": 0,
                    "fresh_health": False,
                    "last_health_error": str(failure),
                    "state_age_ms": (round(float(age_s) * 1000.0, 3)
                                     if age_s is not None else None),
                    "sampler": sampler.stats(),
                }, failure
            health_error = _async_health_safety_error(
                health_safety, state)
            last_health_error = (
                health_error
                or ("" if base_healthy
                    else "state/bus/IMU/health age invalid"))
            if base_healthy and not last_health_error:
                consecutive_good += 1
            else:
                consecutive_good = 0
        if base_healthy and consecutive_good >= needed:
            sampler.mark_motion_ready()
            return state, {
                "good_sequences": len(seen),
                "consecutive_healthy": consecutive_good,
                "fresh_health": True,
                "last_health_error": None,
                "state_age_ms": round(float(age_s) * 1000.0, 3),
                "sampler": sampler.stats(),
            }, ""
        time.sleep(min(0.01, sampler.interval_s / 4.0))
    return last_state, {
        "good_sequences": len(seen),
        "consecutive_healthy": consecutive_good,
        "fresh_health": False,
        "last_health_error": last_health_error,
        "state_age_ms": (round(float(last_age_s) * 1000.0, 3)
                         if last_age_s is not None else None),
        "sampler": last_stats,
    }, AsyncReadinessFailure(
        f"async feedback not ready: {last_health_error}",
        kind="freshness", reason="feedback_not_ready",
        detail=last_health_error)


def _latest_async_tail_state(
        sampler: _AsyncSnapshotSampler) -> tuple[object | None, dict]:
    """Return a tail sample only while it remains under the hard age cap."""
    state, age_s, stats = sampler.latest()
    if (state is None
            or not getattr(state, "bus_ok", False)
            or not getattr(state, "imu_ok", False)
            or age_s is None
            or age_s > sampler.max_age_s):
        return None, stats
    return state, stats


def _stream_target_async(bus, sampler: _AsyncSnapshotSampler,
                         q_from_robot: np.ndarray,
                         q_to_robot: np.ndarray, *,
                         t_next: float, inner_steps: int, inner_dt: float,
                         write_speed: int, write_acc: int,
                         abort_check, last_good_state=None,
                         stale_ticks: int = 0,
                         max_stale_ticks: int = 0,
                         write_target: bool = True,
                         on_write_success=None,
                         ) -> tuple[object | None, float, int, str,
                                    int, int, dict]:
    """Advance one async policy tick without commanding past stale state.

    Freshness is checked *before* the optional bus write.  While the hard age
    cap is crossed the existing goal remains held by the servos; only an
    exhausted consecutive-stale allowance reports a framework stop.  It never
    sends a new learned target against stale state.
    """
    state_robot = last_good_state
    overruns = 0
    stale_samples = 0
    stream_t0 = time.monotonic()
    write_s = 0.0
    lag_s = 0.0
    stale_ticks = max(0, int(stale_ticks))
    max_stale_ticks = max(0, int(max_stale_ticks))
    q_from = np.asarray(q_from_robot, dtype=float)
    q_to = np.asarray(q_to_robot, dtype=float)
    steps = max(1, int(inner_steps))
    last_diag: dict | None = None

    def stream_timing() -> dict:
        return {
            "stream_s": time.monotonic() - stream_t0,
            "write_s": write_s,
            "read_s": 0.0,
            "lag_s": lag_s,
        }

    if abort_check():
        return (state_robot, t_next, overruns, "aborted", stale_ticks,
                stale_samples, stream_timing())

    # A sampler running at 10 Hz can briefly cross the 150 ms host-age cap
    # during ordinary scheduler jitter.  Hold the last command and require the
    # existing consecutive-stale threshold before declaring feedback lost.
    # Do the retry here so the caller cannot commit the unsent policy target or
    # advance its phase/action history while feedback is stale.
    while True:
        sampled, age_s, sampler_stats = sampler.latest()
        sample_timing = dict(getattr(sampled, "timing", {}) or {}) \
            if sampled is not None else {}
        async_tagged = sample_timing.get("async_sample_seq") is not None
        motion_ready = bool(getattr(sampler, "motion_ready", True))
        sample_usable = bool(
            motion_ready
            and sampled is not None
            and getattr(sampled, "bus_ok", False)
            and getattr(sampled, "imu_ok", False)
            and age_s is not None
            and age_s <= sampler.max_age_s
            and (not async_tagged or sample_timing.get("async_health_ok")))
        pre_diag = {
            "transport": ("async_write_snapshot" if write_target
                          else "async_skip_write_snapshot"),
            "stale_ticks_before": stale_ticks,
            "write_speed": int(write_speed),
            "write_acc": int(write_acc),
            "write_target": bool(write_target),
            "sampler": sampler_stats,
            "async_age_ms": (round(float(age_s) * 1000.0, 1)
                             if age_s is not None else None),
            "async_sample_seq": sample_timing.get("async_sample_seq"),
            "async_sample_fresh": sample_timing.get("async_sample_fresh"),
            "async_health_fresh": sample_timing.get("async_health_fresh"),
            "async_health_ok": sample_timing.get("async_health_ok"),
            "async_health_age_ms": sample_timing.get("async_health_age_ms"),
            "async_feedback_age_ms": sample_timing.get("async_feedback_age_ms"),
            "motion_ready": motion_ready,
        }
        if sample_usable:
            break

        stale_ticks += 1
        stale_samples += 1
        pre_diag["stale_ticks_after"] = stale_ticks
        pre_diag["max_stale_ticks"] = max_stale_ticks
        if last_good_state is not None:
            state_robot = _stale_stream_state(
                last_good_state, stale_ticks, q_cmd=q_from,
                diag=pre_diag)
        elif sampled is not None:
            state_robot = sampled
        if stale_ticks > max_stale_ticks:
            return (state_robot, t_next, overruns,
                    "feedback stale during stream", stale_ticks,
                    stale_samples, stream_timing())

        # Consume one policy period without issuing a new target.  This makes
        # the threshold consecutive *ticks*, rather than a tight-loop counter.
        t_next += inner_dt
        lag = time.monotonic() - t_next
        if lag > 0:
            overruns += 1
            lag_s = max(lag_s, float(lag))
            t_next = time.monotonic()
        else:
            time.sleep(-lag)
        if abort_check():
            return (state_robot, t_next, overruns, "aborted", stale_ticks,
                    stale_samples, stream_timing())

    state_robot = sampled
    for sub in range(1, steps + 1):
        if abort_check():
            return (
                state_robot, t_next, overruns, "aborted", stale_ticks,
                stale_samples, stream_timing())
        alpha = sub / steps
        q_cmd = q_to if sub == steps else q_from + (q_to - q_from) * alpha
        sampler.set_commanded(q_cmd)
        q_cmd_deg = (q_cmd * RAD2DEG).tolist()
        diag = {
            **pre_diag,
            "substep": sub,
            "inner_steps": steps,
        }
        if write_target:
            op_t = time.monotonic()
            try:
                bus.write_all(q_cmd_deg, speed=write_speed, acc=write_acc)
            except Exception as e:
                diag["write_error"] = repr(e)
                last_diag = diag
                return (
                    state_robot, t_next, overruns,
                    f"stream write failed: {e}", stale_ticks,
                    stale_samples, stream_timing())
            write_s += time.monotonic() - op_t
            if on_write_success is not None:
                on_write_success(q_cmd.copy())

        t_next += inner_dt
        lag = time.monotonic() - t_next
        if lag > 0:
            overruns += 1
            diag["overrun_lag_ms"] = round(float(lag) * 1000.0, 3)
            lag_s = max(lag_s, float(lag))
            t_next = time.monotonic()
        else:
            time.sleep(-lag)
        last_diag = diag

    diag = dict(last_diag or {})
    delivered_timing = dict(getattr(state_robot, "timing", {}) or {})
    delivered_timing["async_age_ms"] = diag.get("async_age_ms")
    delivered_timing["stream_diag"] = _json_safe(diag)
    state_robot = replace(state_robot, timing=delivered_timing)
    return (state_robot, t_next, overruns, "", 0, stale_samples,
            stream_timing())



def _set_weight_bearing_torque(bus, limit: int | None = None) -> None:
    """Explicit limits require every ACK; the default RL setup is best effort."""
    from hexapod_core.joint_frame import servo_id as _sid_for_joint
    pkt = getattr(bus, "pkt", None)
    if pkt is None:
        if limit is not None:
            raise RuntimeError("explicit torque limit requires a packet interface with write ACKs")
        return
    success = getattr(getattr(bus, "scs", None), "COMM_SUCCESS", None)
    if limit is not None and type(success) is not int:
        raise RuntimeError("explicit torque limit requires the bus COMM_SUCCESS contract")
    for joint in range(N_JOINTS):
        sid = _sid_for_joint(joint)
        try:
            reply = pkt.write2ByteTxRx(
                sid, ADDR_TORQUE_LIMIT,
                RL_HOLD_TORQUE_LIMIT if limit is None else limit)
            if limit is not None:
                # MCU packet: (data, comm, error); vendored scservo SDK:
                # (comm, error). Neither an absent nor malformed ACK passes.
                if not isinstance(reply, tuple) or len(reply) not in (2, 3):
                    raise RuntimeError(f"malformed write ACK {reply!r}")
                comm, error = reply[-2:]
                if type(comm) is not int or type(error) is not int:
                    raise RuntimeError(f"malformed write status {reply!r}")
                if comm != success or error != 0:
                    raise RuntimeError(f"comm={comm}, device_error={error}")
        except Exception as error:
            if limit is not None:
                raise RuntimeError(
                    f"torque limit {limit} not acknowledged by servo {sid}: {error}") from error


def _fresh_hold_state(bus, est):
    """One complete fresh read; no goal, profile or torque mutations."""
    from motor_setup.feetech_bus import robot_pose_to_raw_degrees

    state = est.update(want_full_feedback=True)
    if (state is None or not state.bus_ok or not state.imu_ok
            or not _AsyncSnapshotSampler._source_full_feedback_complete(state)
            or not (state.timing or {}).get("feedback_sample_fresh")):
        raise RuntimeError(
            "arm requires fresh complete position, IMU and servo feedback")
    source_age_s = 0.0
    for key in ("pos_age_ms", "imu_age_ms"):
        age_ms = float((state.timing or {}).get(key, float("inf")))
        if (not math.isfinite(age_ms)
                or not 0 <= age_ms <= DRIVE_ASYNC_STATE_MAX_AGE_S * 1000):
            raise RuntimeError(f"arm requires fresh {key}")
        source_age_s = max(source_age_s, age_ms / 1000.0)
    q = np.asarray(state.joint_position, dtype=float)
    if q.shape != (N_JOINTS,) or not np.all(np.isfinite(q)):
        raise RuntimeError("arm requires all 18 finite measured joint positions")
    degrees = (q * RAD2DEG).tolist()
    # Validate the same servo boundary used by write_all. A measured pose
    # outside it must be refused, never clipped into a different pose.
    robot_pose_to_raw_degrees(degrees, getattr(bus, "trims", None))
    host_age_s = time.monotonic() - float(state.timestamp)
    if (not math.isfinite(host_age_s) or host_age_s < 0
            or host_age_s + source_age_s > DRIVE_ASYNC_STATE_MAX_AGE_S):
        raise RuntimeError("arm position sample is stale")
    return state, source_age_s


def _arm_present_pose(bus, drive, est, *, write_speed: int,
                      write_acc: int, abort_check, status: str,
                      initial_hold_entry: dict | None = None,
                      torque_limit: int | None = None,
                      require_held_if_armed: bool = False):
    """Keep proven loaded goals, otherwise preload measured goals before TA1."""
    from motor_setup.feetech_bus import robot_pose_to_raw_degrees

    with drive._lock:
        drive.gait.stop()
        if abort_check():
            raise RuntimeError("aborted before arm")
        _set_weight_bearing_torque(bus, torque_limit)
        state, source_age_s = _fresh_hold_state(bus, est)
        q = np.asarray(state.joint_position, dtype=float)
        degrees = (q * RAD2DEG).tolist()
        if abort_check():
            raise RuntimeError("aborted before arm")
        hold_reader = getattr(bus, "acknowledged_hold", None)
        hold = hold_reader() if hold_reader is not None else None
        if abort_check():
            raise RuntimeError("aborted during hold admission")
        if require_held_if_armed and hold is None:
            torque_state = getattr(bus, "torque_command_state", None)
            if drive.armed or not callable(torque_state) or torque_state() != "off":
                raise RuntimeError(
                    "pose requires verified held goals or acknowledged torque off; "
                    "logical armed=false does not prove limp. Recover held registers "
                    "through /api/pose/recover_hold, or explicitly disarm only when supported")
        if initial_hold_entry is not None:
            error = _measured_initial_hold_error(
                initial_hold_entry,
                hold["source"] if hold is not None else "measured_preload",
                hold["goal_deg"] if hold is not None else degrees)
            if error:
                raise RuntimeError(error)
        if hold is not None:
            held_q = np.asarray(hold["goal_deg"], dtype=float) * DEG2RAD
            robot_pose_to_raw_degrees(hold["goal_deg"], getattr(bus, "trims", None))
            est.set_commanded(held_q)
            state.commanded_position = held_q.copy()
            state.timing = {**(state.timing or {}), "arm_hold": hold}
            drive.armed = True
            drive.mode = "demo"
            drive.status = status
            return state
        bus.write_all(degrees, speed=write_speed, acc=write_acc)
        est.set_commanded(q)
        if abort_check():
            raise RuntimeError("aborted before torque enable")
        if (time.monotonic() - float(state.timestamp) + source_age_s
                > DRIVE_ASYNC_STATE_MAX_AGE_S):
            raise RuntimeError(
                "arm hold write completed after the position sample expired")
        # TA1 changes only TorqueEnable, not GoalPosition. Never send it until
        # the measured-position write succeeds; never send TA0 to a supported
        # robot just to re-arm it. This also handles a stale drive.armed flag.
        drive._torque_all(True)
        drive.armed = True
        drive.mode = "demo"
        drive.status = status
        return state


def _preserved_arm_hold(bus, armed_state) -> np.ndarray | None:
    """Recheck the same acknowledgement revision after warmup, without I/O."""
    hold = (getattr(armed_state, "timing", None) or {}).get("arm_hold")
    if hold is None:
        return None
    current = bus.acknowledged_hold()
    if current != hold:
        raise RuntimeError("loaded support command provenance changed during handoff; holding")
    return np.asarray(current["goal_deg"], dtype=float) * DEG2RAD


PREFLIGHT_MAX_TILT_DEG = 12.0
# Start-pose gates (max per-joint |delta| from the expected pose).
STAND_START_TOL_DEG = 30.0   # near flat belly pose (logical zero-ish)
LOWER_START_TOL_DEG = 25.0   # near the sim-default walk-ready stance

# Walk mode (exported obs 72/74/75/81/93 policies). The current repo default is
# the full-mesh all-heading MLP walk policy; the old dep-vref obs-72
# deployment-contract policy remains selectable as a conservative fallback.
        # Still a live-camera-supervised experiment, tightly bounded:
# - starts from the sim-default walk-ready stance. Stand Up owns the
#   STEP -> walk-start settle; Start Driving never hides it.
# - command ramps 0 -> v over 1 s after a 1 s settle (training profile),
#   holds, then ramps back to 0 for the last second and HOLDS the pose;
# - speed clamped to the trained band; duration clamped to 20 s;
# - the 4 base walk obs dims are [vx_ref, vy_ref, vx_meas, vy_meas]/0.15,
#   with meas := ref exactly as in training (contract-exact);
# - obs-72 legacy policies get full-circle headings via the rot-60
#   exact-equivariance canonicalizer; newer policies train all headings
#   directly and run naked.
WALK_SPEED_MIN = 0.05        # fallback for legacy dep-vref policy exports
WALK_SPEED_MAX = 0.06        # fallback trained command band for old exports
WALK_HOLD_S = 1.0
WALK_RAMP_S = 1.0
WALK_MAX_TOTAL_S = 20.0
WALK_START_TOL_DEG = 25.0    # near the sim-default walk-ready stance
WALK_STEP_START_TOL_DEG = 35.0  # explicit compatibility hook only
DRIVE_HOLD_REFRESH_S = 0.25     # low-rate active refresh for joint-hold
DRIVE_START_REPLANT_MAX_DEG = 45.0  # drive start: preflight accepts a pose this far off walk-ready; the tripod re-plant below fixes it
START_REPLANT_DELTA_DEG = 4.0   # drive start: if the pose is further than this from walk-ready, re-seat the feet by TRIPODS
TRIPOD_LIFT_HIP_DEG, TRIPOD_LIFT_KNEE_DEG = 6.0, 6.0
TRIPOD_STEP_SPEED, TRIPOD_STEP_ACC = 300, 40
RL_HOLD_TORQUE_LIMIT = 1000     # weight-bearing hold torque limit
ADDR_TORQUE_LIMIT = 48          # STS3215 SRAM max torque/current register
DRIVE_START_REFRESH_S = 0.45    # re-hold sim walk start through drive arming
DRIVE_START_REFRESH_SPEED = 260
DRIVE_START_REFRESH_ACC = 35
DRIVE_START_DRIFT_TOL_DEG = 8.0  # refuse instead of latching a sagged pose
# Walk-mode relative-tilt trip. A WORKING gait rocks +-10-20 deg in roll
# and pitch (operator-measured, scripted gait, 08-09 night); the config's
# 10 deg trip would terminate exactly the weight transfer a real gait
# needs. Walk-mode arms train AND deploy with a 25 deg envelope
# (cw-dep-vref1-r1: --cfg-set safety.max_roll_deg=25 / max_pitch_deg=25).
# Stand/lower keep the config's 10 deg trip — the stance champion
# (stance_dr10) trained with it, and its episodes should sit at +-1 deg.
WALK_MAX_TILT_DEG = 25.0
TAIL_FALL_TILT_DEG = 35.0
TAIL_FALL_RECOVERY_DEG = 25.0
TAIL_FALL_RECOVERY_SAMPLES = 3

# Chirality selection (turn= on walk moves). The naked champion drifts
# LEFT (+wz, probe_mirror_turn 08-11); the mirrored policy drifts right
# at the same rate. If a future champion drifts right, flip this sign —
# the selector and the left/right mapping both key off it.
NAKED_DRIFT_SIGN = +1
# Heading-hold bang-bang hysteresis: the sim probe's 4 deg. Below it
# the selector keeps the current chirality, so it cannot chatter.
TURN_HYST_RAD = math.radians(4.0)


class ChiralitySelector:
    """naked/mirror selection for a walk episode (TURN.md deploy port).

    turn="left"/"right": constant chirality — the one whose drift turns
    the commanded way. turn="hold": bang-bang on the accumulated
    heading (integrated gyro z, rad) with TURN_HYST_RAD hysteresis —
    veered too far one way -> run the chirality that drifts back.
    Mirrors probe_mirror_turn.rollout's selector exactly; locked by
    tests/test_mirror_runner.py.
    """

    def __init__(self, turn: str, drift_sign: int = NAKED_DRIFT_SIGN):
        assert turn in ("left", "right", "hold")
        self.turn = turn
        self.drift_sign = +1 if drift_sign >= 0 else -1
        left = "naked" if self.drift_sign > 0 else "mirror"
        right = "mirror" if self.drift_sign > 0 else "naked"
        self.active = {"left": left, "right": right,
                       "hold": "naked"}[turn]
        self.switches = 0
        self.heading = 0.0

    def update(self, gyro_z: float, dt: float) -> str:
        """Integrate heading, return the chirality for this tick."""
        self.heading += float(gyro_z) * dt
        if self.turn != "hold":
            return self.active
        want = self.active
        if self.heading > TURN_HYST_RAD:
            want = "mirror" if self.drift_sign > 0 else "naked"
        elif self.heading < -TURN_HYST_RAD:
            want = "naked" if self.drift_sign > 0 else "mirror"
        if want != self.active:
            self.active = want
            self.switches += 1
        return self.active

# Drive session (MuJoCo-viewer-style held-key driving, operator 08-11).
# The browser holds arrow keys -> POST /api/rl/drive/cmd heartbeats carry
# the live (vx, vy); release -> (0, 0) -> the hold path. The loop NEVER
# trusts a stale command: refs decay to zero unless a heartbeat younger
# than DRIVE_CMD_TIMEOUT_S says otherwise, so a closed tab / dropped
# WiFi degrades to "stand still and hold", not "keep walking". With no
# learned hold policy installed, "hold" is a direct joint hold of the last
# safe commanded pose. It must not run the walk policy at zero command:
# several good walking policies were never trained to be still at vx=vy=0.
DRIVE_CMD_TIMEOUT_S = 0.6    # heartbeats at ~5 Hz; 3 misses = stop
DRIVE_IDLE_END_S = 120.0     # no heartbeat at all -> end session (hold)
DRIVE_MAX_SESSION_S = 300.0  # hard cap per session (decel + hold)
DRIVE_WALK_ENGAGE_S = 0.0    # first real held direction engages gait now
DRIVE_WALK_ACTION_RAMP_S = 1.5  # blend first learned targets from stance
DRIVE_STREAM_STALE_TICKS = 10  # tolerate ~100 ms snapshot gaps at 100 Hz
PERSISTENT_DRIVE_STREAM_STALE_TICKS = 2  # third consecutive miss stops/holds
DRIVE_MOVE_EPS_MPS = 1e-4
DRIVE_YAW_EPS_RAD_S = 1e-4

# Live body-height nudges (gamepad D-pad up/down, operator 08-25). Only a
# LEARNED obs-68 stance hold policy tracks goal height refs, so the drive
# session honors dh only while HOLDING with one assigned (role "hold");
# the built-in joint hold and walk-as-hold policies ignore it. The ref
# integrates at DRIVE_HEIGHT_RATE_MPS — inside the trained stand/lower
# ramp rates (50 mm / 4 s rise = 12.5 mm/s, 45 mm / 5 s lower = 9 mm/s) —
# and clamps to the trained envelope from a plant start (goal config:
# lower target -45 mm, raise canary +10..30 mm). Walk champions trained
# at height_ref 0, so a move command first ramps the height back to the
# walk anchor and the gait engages only once |ref| < DRIVE_HEIGHT_EPS_M.
DRIVE_HEIGHT_RATE_MPS = 0.010
DRIVE_HEIGHT_MIN_M = -0.045
DRIVE_HEIGHT_MAX_M = 0.030
DRIVE_HEIGHT_EPS_M = 0.003


def _policy_walk_speed_band(policy: "NumpyPolicy") -> tuple[float, float]:
    """Policy-specific nonzero command band, with legacy fallback."""
    meta = policy.meta or {}
    lo = _positive_float(meta.get("walk_speed_min_m_s"), WALK_SPEED_MIN)
    hi = _positive_float(meta.get("walk_speed_max_m_s"), WALK_SPEED_MAX)
    if hi < lo:
        hi = lo
    return lo, hi


def _drive_clamp_translation(vx: float, vy: float,
                             speed_min: float = WALK_SPEED_MIN,
                             speed_max: float = WALK_SPEED_MAX,
                             ) -> tuple[float, float]:
    """Clamp nonzero hardware-drive translation into the trained band."""
    spd = math.hypot(vx, vy)
    if spd <= DRIVE_MOVE_EPS_MPS:
        return 0.0, 0.0
    lo = _positive_float(speed_min, WALK_SPEED_MIN)
    hi = max(lo, _positive_float(speed_max, WALK_SPEED_MAX))
    want = max(lo, min(hi, spd))
    s = want / spd
    return vx * s, vy * s


def _drive_command_is_moving(vx_target: float, vy_target: float,
                             wz_target: float, walk_obs: int = 72) -> bool:
    """Whether the live drive session should engage the walk policy."""
    if math.hypot(vx_target, vy_target) > DRIVE_MOVE_EPS_MPS:
        return True
    # Only yaw-command policies understand yaw-only drive. Legacy obs-72/74
    # policies ignore wz, so yaw-only at zero translation must stay in hold.
    return (supports_yaw_command(walk_obs)
            and abs(wz_target) > DRIVE_YAW_EPS_RAD_S)


def _drive_uses_learned_policy(active: str, hold_policy) -> bool:
    """False for the built-in neutral joint hold fallback."""
    return active == "walk" or hold_policy is not None


def _drive_should_run_learned_policy(active: str, hold_policy, *,
                                     walk_has_engaged: bool) -> bool:
    """Choose whether this tick should execute a neural policy.

    A learned hold model is useful after an actual gait handoff, but running
    it from tick zero makes a no-command drive session look like a broken walk.
    Before the first real walk command, keep the robot on a quiet direct
    joint-hold target and let the UI report that it is waiting for input.
    """
    if active == "walk":
        return True
    if hold_policy is None:
        return False
    return bool(walk_has_engaged)


def _drive_timing_trip_reason(active: str, hold_policy, tick: int,
                              timing: PolicyTiming, late_s: float,
                              consecutive_late: int, *,
                              uses_policy: bool | None = None,
                              label: str = "drive",
                              ticks_since_switch: int | None = None
                              ) -> str | None:
    """Only persistent learned-policy timing misses make drive fatal.

    Hardware joystick drive shares one host UART with snapshot reads, so a
    single 10-20 ms scheduling bubble is observable but not an immediate
    reason to limp. State freshness/current/tilt gates cover safety; timing
    trips are reserved for sustained controller overload or a large stall.

    ``ticks_since_switch`` counts ticks since the last hold<->walk model
    switch. The startup grace applies to those ticks too: on hexapod2
    (2026-09-10) the first engaged walk tick paid a one-time ~60 ms
    setup cost (async snapshot reader start + first step_all after a
    hold) and the following tick inherited the lateness, which tripped
    "2 consecutive hard misses" on every engagement even though steady
    state ran at 9.5 ms/tick.
    """
    if uses_policy is None:
        uses_policy = _drive_uses_learned_policy(active, hold_policy)
    if not uses_policy:
        return None
    if active == "walk" and tick < DRIVE_TIMING_STARTUP_GRACE_TICKS:
        return None
    if (active == "walk" and ticks_since_switch is not None
            and 0 <= ticks_since_switch < DRIVE_TIMING_STARTUP_GRACE_TICKS):
        return None
    if late_s <= _timing_late_grace(timing.policy_dt):
        return None
    if late_s >= DRIVE_TIMING_CRITICAL_LAG_S:
        return (f"{label} timing overrun: tick {tick} missed the "
                f"{timing.policy_hz:g} Hz deadline by "
                f"{late_s * 1000.0:.1f} ms")
    if (late_s >= DRIVE_TIMING_HARD_LAG_S
            and consecutive_late >= DRIVE_TIMING_HARD_LAG_CONSECUTIVE):
        return (f"{label} timing overrun: {consecutive_late} consecutive "
                f"hard misses of the {timing.policy_hz:g} Hz deadline "
                f"(latest {late_s * 1000.0:.1f} ms late)")
    if consecutive_late >= DRIVE_TIMING_MAX_CONSECUTIVE_LATE:
        return (f"{label} timing overrun: {consecutive_late} consecutive "
                f"ticks missed the {timing.policy_hz:g} Hz deadline")
    return None


class DriveCommand:
    """Thread-safe live command mailbox: HTTP handler -> drive loop.

    ``set()`` is called from web request threads (must never touch the
    bus); the 25 Hz loop reads with ``get()`` and publishes a UI
    snapshot via ``live``.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._vx = 0.0
        self._vy = 0.0
        self._wz = 0.0
        self._dh = 0.0
        # Counts as a heartbeat so the idle-end clock starts at session
        # birth instead of firing instantly (refs are zero until the
        # browser actually sends commands).
        self._t_cmd = time.monotonic()
        self._stop = False
        self._live: dict = {}

    def set(self, vx: float, vy: float, wz: float = 0.0,
            dh: float = 0.0) -> None:
        wz = max(-WALK_YAW_SCALE, min(WALK_YAW_SCALE, float(wz)))
        dh = max(-1.0, min(1.0, float(dh)))
        with self._lock:
            self._vx, self._vy, self._wz = float(vx), float(vy), float(wz)
            self._dh = dh
            self._t_cmd = time.monotonic()

    def request_stop(self) -> None:
        with self._lock:
            self._stop = True

    def get(self) -> tuple[float, float, float, float, float, bool]:
        """(vx, vy, wz, dh, seconds_since_heartbeat, stop_requested)."""
        with self._lock:
            return (self._vx, self._vy, self._wz, self._dh,
                    time.monotonic() - self._t_cmd, self._stop)

    @property
    def live(self) -> dict:
        with self._lock:
            return dict(self._live)

    def publish(self, snap: dict) -> None:
        with self._lock:
            self._live = snap

class NumpyPolicy:
    """Validated dependency-light MLP, persistent GRU, or frame-stacked
    causal-transformer actor.

    Frame-stacked artifacts (``meta.architecture == "transformer"``,
    ``meta.tf_n_frames`` = K > 1) were trained on the env's
    ``obs.history_frames`` stack: the last K single-tick observations
    concatenated NEWEST-FIRST (frame 0 = the current tick); at an episode
    start every slot holds a copy of the first observation
    (sim_env._final_obs). The drive loop builds ONE tick of observation per step, so
    this wrapper keeps that K-frame ring buffer itself: ``meta["obs_dim"]``
    is presented as the SINGLE-tick width the loop already validates
    against WALK_OBS_DIMS (72/74/75/81/93), the stacked width lives in
    ``meta["stacked_obs_dim"]``, ``act`` pushes the tick and feeds the
    stacked vector to the model, and ``reset`` zeroes the buffer at the
    same episode boundaries that reset a GRU's hidden state. MLP/GRU
    artifacts pass through unchanged (K == 1).
    """

    def __init__(self, path: Path = WEIGHTS_PATH):
        self._model = load_np_policy(path)
        self._frames = max(1, int(getattr(self._model, "n_frames", 1) or 1))
        self._frame_width = int(getattr(self._model, "frame_width", 0) or 0)
        self.meta = dict(self._model.meta)
        self.action_decoder = JointActionDecoder.from_meta(self.meta)
        if self._frames > 1:
            stacked = int(self._model.meta["obs_dim"])
            if self._frame_width <= 0 or \
                    self._frame_width * self._frames != stacked:
                raise ValueError(
                    f"{Path(path).name}: frame-stacked policy has obs_dim "
                    f"{stacked} but {self._frames} frames x "
                    f"{self._frame_width} wide -- cannot build the ring "
                    "buffer")
            self.meta["obs_dim"] = self._frame_width
            self.meta["stacked_obs_dim"] = stacked
            self._hist = np.zeros((self._frames, self._frame_width),
                                  dtype=np.float32)
            self._hist_empty = True
        else:
            self._hist = None
            self._hist_empty = False
        require_robot_abs_joint_frame(self.meta, source=str(path))
        # A frame stack is per-episode state the loop must reset exactly
        # like a recurrent hidden state.
        self.recurrent = bool(self._model.recurrent) or self._frames > 1
        self.last_actor_wall_s = 0.0
        self.last_actor_thread_cpu_s = 0.0

    @property
    def frames(self) -> int:
        """Context length K (1 for MLP/GRU artifacts)."""
        return self._frames

    def act(self, obs: np.ndarray) -> np.ndarray:
        if self._hist is not None:
            tick = np.asarray(obs, dtype=np.float32).reshape(-1)
            if tick.shape[0] != self._frame_width:
                raise ValueError(
                    f"observation width {tick.shape[0]} != policy frame width "
                    f"{self._frame_width}")
            if self._hist_empty:
                # sim_env._final_obs at reset fills every history slot with a
                # COPY of the first observation (not zeros); match it so the
                # first K ticks after an episode start see the same input the
                # policy trained on.
                self._hist[:] = tick
                self._hist_empty = False
            else:
                # Newest-first: shift every frame one slot older, drop the oldest.
                self._hist[1:] = self._hist[:-1]
                self._hist[0] = tick
            obs = self._hist.reshape(-1)
        wall_t = time.monotonic()
        cpu_t = time.thread_time()
        try:
            return self._model.act(obs)
        finally:
            self.last_actor_thread_cpu_s = time.thread_time() - cpu_t
            self.last_actor_wall_s = time.monotonic() - wall_t

    def reset(self) -> None:
        """Reset recurrent state / frame stack at an actual episode boundary."""
        if self._hist is not None:
            self._hist[:] = 0.0
            self._hist_empty = True
        self._model.reset()


def _load_drive_hold_policy(walk_path: Path, walk_policy: NumpyPolicy,
                            hold_path: Path | None) -> NumpyPolicy | None:
    """Load a hold actor, sharing recurrent state for one selected file."""
    if hold_path is None:
        return None
    walk_path = Path(walk_path)
    hold_path = Path(hold_path)
    same_path = hold_path.resolve() == walk_path.resolve()
    try:
        same_payload = filecmp.cmp(walk_path, hold_path, shallow=False)
    except OSError:
        same_payload = False
    if same_path or same_payload:
        return walk_policy
    return NumpyPolicy(hold_path)


class _Rot60ModelShim:
    """Adapts NumpyPolicy.act to the SB3 ``predict()`` Rot60Policy calls.

    NumpyPolicy is deterministic; the flag is accepted and ignored.
    """

    def __init__(self, policy: NumpyPolicy):
        self._policy = policy

    def predict(self, obs, deterministic: bool = True, **_kw):
        return self._policy.act(np.asarray(obs, dtype=float)), None


def make_walk_canonicalizer(policy: NumpyPolicy, cfg: dict):
    """Rot-60 wrapper EXACTLY as the walk loop uses it (None if absent).

    Single source of truth: this wraps rl_move.sim.rot60.Rot60Policy
    itself (no ported copy to drift). It reads vx/vy_ref straight from
    obs indices 68:70 — the same contract the sim evals run — and keeps
    per-episode sector state with hysteresis + zero-command hold.
    tests/test_rot60_runner.py locks this path against rot60.py.
    """
    if not _ROT60_OK:
        return None
    ts = float(cfg_get(cfg, "obs", "tilt_scale", default=0.2))
    return Rot60Policy(_Rot60ModelShim(policy), tilt_scale=ts)


def make_walk_mirror(policy: NumpyPolicy, cfg: dict, *, rot60: bool):
    """Reflected stack for chirality selection (None if mirror absent).

    Mirror OUTERMOST: reflect the world's obs, run the SAME shipped
    stack (rot60 canonicalizer + policy — its own instance, so its
    sector hysteresis state never sees the other chirality's frames),
    reflect the action back. Wrapping outside rot60 keeps the
    composition correct for any heading: the reflected command selects
    the reflected sector by construction. numpy-only end to end.
    """
    if not _MIRROR_OK:
        return None
    inner = (make_walk_canonicalizer(policy, cfg) if rot60 and _ROT60_OK
             else _Rot60ModelShim(policy))
    return MirrorPolicy(inner, walk=True,
                        obs_dim=int(policy.meta.get("obs_dim", 72)))


def heading_in_trained_wedge(vx: float, vy: float,
                             wedge_deg: float = 30.0) -> bool:
    """True if the commanded heading is inside the trained +/-30 deg
    forward wedge (zero command counts as inside)."""
    if math.hypot(vx, vy) < 1e-6:
        return True
    return abs(math.degrees(math.atan2(vy, vx))) <= wedge_deg


def _height_ref(prof: dict, t: float) -> float:
    """Height reference at time t for a stand/lower goal profile:
    hold 0 for hold_s, ramp to target_m over ramp_s, then hold."""
    if t < prof["hold_s"]:
        return 0.0
    f = min(1.0, (t - prof["hold_s"]) / prof["ramp_s"])
    return f * prof["target_m"]


def _walk_vel_ref(t: float, total_s: float,
                  vx: float, vy: float) -> tuple[float, float]:
    """Training-shaped command: settle, 1 s ramp in, hold, 1 s ramp out."""
    if t < WALK_HOLD_S:
        f = 0.0
    elif t < WALK_HOLD_S + WALK_RAMP_S:
        f = (t - WALK_HOLD_S) / WALK_RAMP_S
    elif t > total_s - WALK_RAMP_S:
        f = max(0.0, (total_s - t) / WALK_RAMP_S)
    else:
        f = 1.0
    return f * vx, f * vy


def _walk_obs_tail(walk_obs: int, vx_r: float, vy_r: float, phase: float,
                   wz_r: float = 0.0, *, mode: str = "walk") -> np.ndarray:
    """The deploy-side tail for sim walk observations."""
    return walk_observation_tail(
        walk_obs, vx_r, vy_r, phase, wz_r, mode=mode)


def _walk_phase_runs(walk_obs: int, vx_r: float, vy_r: float,
                     wz_r: float = 0.0, *, phase_run_on_yaw: bool = False
                     ) -> bool:
    return phase_clock_runs(
        walk_obs, vx_r, vy_r, wz_r,
        phase_run_on_yaw=phase_run_on_yaw)


def _json_safe(value):
    """Best-effort JSON conversion for numpy-heavy live-run diagnostics."""
    if isinstance(value, np.ndarray):
        return _json_safe(value.tolist())
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _tail_tilt_summary(samples_deg) -> dict:
    """Classify a post-motion tilt excursion without trusting one peak.

    A real tip remains down.  The Uno IMU can instead report a large filtered
    jump for several samples and then snap back while the body never moved.
    Keep the raw peak for diagnosis, but clear the fall label only after three
    consecutive samples return inside the active walk safety envelope.  A
    late or persistent excursion remains a fall, including a one-sample spike
    at the end of the observation window.
    """
    values = [abs(float(value)) for value in samples_deg]
    peak = max(values, default=0.0)
    high_indices = [
        index for index, value in enumerate(values)
        if value > TAIL_FALL_TILT_DEG
    ]
    recovered = False
    if high_indices:
        after_last_high = values[high_indices[-1] + 1:]
        recovered = (
            len(after_last_high) >= TAIL_FALL_RECOVERY_SAMPLES
            and all(
                value <= TAIL_FALL_RECOVERY_DEG
                for value in after_last_high[-TAIL_FALL_RECOVERY_SAMPLES:]
            )
        )
    return {
        "tail_tilt_max_deg": round(peak, 1),
        "tail_tilt_end_deg": round(values[-1], 1) if values else None,
        "tail_tilt_high_samples": len(high_indices),
        "tail_tilt_recovered": recovered,
        "tail_fell": bool(high_indices and not recovered),
    }


def _state_debug(state, *, q_cmd_rad=None, target_robot=None) -> dict:
    if state is None:
        return {"state": None}
    timing = dict(getattr(state, "timing", {}) or {})
    q = np.asarray(state.joint_position, dtype=float)
    out = {
        "joint_frame": FRAME_ROBOT_ABS,
        "joint_contract": JOINT_CONTRACT,
        "bus_ok": bool(getattr(state, "bus_ok", False)),
        "imu_ok": bool(getattr(state, "imu_ok", False)),
        # Mount-uncorrected sensor frame -> uncal_* so debug-log readers do
        # not mistake it for chassis tilt (see imu_calibrate body-frame calib).
        "uncal_roll_deg": round(float(state.imu_roll) * RAD2DEG, 2),
        "uncal_pitch_deg": round(float(state.imu_pitch) * RAD2DEG, 2),
        "gyro_dps": [round(float(x) * RAD2DEG, 2)
                     for x in np.asarray(state.imu_gyro, dtype=float)],
        "q_deg": [round(float(x) * RAD2DEG, 2) for x in q],
        "stale_feedback": bool(timing.get("stale_feedback")),
        "stale_ticks": timing.get("stale_ticks"),
        "fallback": timing.get("fallback"),
        "timing_ms": {
            "pos": round(float(timing.get("t_pos") or 0.0) * 1000.0, 2),
            "imu": round(float(timing.get("t_imu") or 0.0) * 1000.0, 2),
            "fb": round(float(timing.get("t_fb") or 0.0) * 1000.0, 2),
            "total": round(float(timing.get("t_total") or 0.0)
                           * 1000.0, 2),
            "full_feedback": bool(timing.get("full_feedback")),
        },
    }
    if timing.get("source") is not None:
        out["state_source"] = timing.get("source")
    if timing.get("snapshot_seq") is not None:
        out["snapshot_seq"] = timing.get("snapshot_seq")
    if timing.get("pos_age_ms") is not None:
        out["pos_age_ms"] = timing.get("pos_age_ms")
    if timing.get("imu_age_ms") is not None:
        out["imu_age_ms"] = timing.get("imu_age_ms")
    if timing.get("stale_diag") is not None:
        out["stale_diag"] = timing.get("stale_diag")
    if timing.get("stream_diag") is not None:
        out["stream_diag"] = timing.get("stream_diag")
    if q_cmd_rad is not None:
        cmd = np.asarray(q_cmd_rad, dtype=float)
        dq = np.abs(q - cmd) * RAD2DEG
        j = int(np.argmax(dq)) if len(dq) else 0
        out["cmd_err_max_deg"] = round(float(dq[j]) if len(dq) else 0.0, 2)
        out["cmd_err_joint"] = j
    if target_robot is not None:
        target = np.asarray(target_robot, dtype=float)
        dq = np.abs(q - target) * RAD2DEG
        j = int(np.argmax(dq)) if len(dq) else 0
        out["target_err_max_deg"] = round(float(dq[j]) if len(dq) else 0.0, 2)
        out["target_err_joint"] = j
    cur = getattr(state, "servo_current", None)
    if cur is not None:
        cur_arr = np.asarray(cur, dtype=float)
        j = int(np.argmax(np.abs(cur_arr))) if len(cur_arr) else 0
        out["current_peak_a"] = round(float(abs(cur_arr[j])), 3)
        out["current_peak_joint"] = j
    return out


class _RunDebug:
    """JSONL flight recorder for live RL attempts, including early failures."""

    def __init__(self, mode: str, context: dict | None = None):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        d = _HERE / "logs"
        d.mkdir(exist_ok=True)
        self.mode = mode
        self.path = d / f"rl_{mode}_{stamp}_debug.jsonl"
        self.name = self.path.name
        self._t0 = time.monotonic()
        self._f = self.path.open("w")
        self._closed = False
        self.event("debug_start", context=context or {})

    def event(self, name: str, *, publish: bool = True,
              flush: bool = True, **data) -> None:
        if self._closed:
            return
        rec = {
            "event": name,
            "t_s": round(time.monotonic() - self._t0, 4),
            "mono": round(time.monotonic(), 6),
            "mode": self.mode,
        }
        rec.update(_json_safe(data))
        try:
            self._f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            if flush:
                self._f.flush()
        except Exception:
            pass
        if not publish:
            return
        try:
            from event_log import emit
            emit("rl_debug", f"{self.mode}: {name}", src="rl_policy",
                 data={"debug_log": self.name, **_json_safe(data)})
        except Exception:
            pass

    def attach(self, result: dict) -> dict:
        result.setdefault("debug_log", self.name)
        return result

    def close(self, result: dict | None = None) -> None:
        if self._closed:
            return
        if result is not None:
            self.event("debug_end", result=result)
        self._closed = True
        try:
            self._f.close()
        except Exception:
            pass


def _finish_debug(debug: _RunDebug | None, result: dict) -> dict:
    if debug is not None:
        debug.attach(result)
        debug.close(result)
    return result


class _EpisodeLog:
    """Every RL episode leaves a full local trace in ``logs/``.

    ``rl_<mode>_<stamp>.csv``  — one row per policy-rate tick: attitude,
    gyro, goal refs, measured q (18), commanded q (18), raw action (18),
    per-servo current when full feedback is available, and runner timing.
    ``rl_<mode>_<stamp>_summary.json`` — params + final result.
    Start/end also land in events.jsonl (kind ``rl_episode``).
    Pull with receive_robot_logs.py / scp for offline analysis.
    """

    def __init__(self, mode: str, params: dict, obs_dim: int = 0,
                 debug: _RunDebug | None = None,
                 body_frame: dict | None = None):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        d = _HERE / "logs"
        d.mkdir(exist_ok=True)
        self.mode = mode
        self.params = params
        self.obs_dim = int(obs_dim)
        self.debug = debug
        # IMU body-frame calib (or None). Rotates the filtered sensor-frame
        # tilt into chassis (body_*) columns; blank when uncalibrated so the
        # mount-uncorrected uncal_* columns are never mistaken for chassis tilt.
        self.body_frame = body_frame
        self.csv_path = d / f"rl_{mode}_{stamp}.csv"
        self.sum_path = d / f"rl_{mode}_{stamp}_summary.json"
        self.started_iso = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._started_mono = time.monotonic()
        self._n = 0
        self._f = self.csv_path.open("w", newline="")
        self._w = csv.writer(self._f)
        # ``phase`` and obs columns added 08-10 after the dep-tip1 fall
        # debug: the robot tipped AFTER "walk done" (episode ends
        # holding the last stance) with zero data past the last tick,
        # and without the obs vector there was no way to tell "policy
        # saw the roll and didn't act" from "obs pipeline fed it
        # garbage". phase=run rows carry everything; phase=tail rows
        # (post-episode, ~3 s at 10 Hz, no commands sent) carry
        # attitude/gyro/q/currents only. Logged obs lets the exact
        # policy be replayed offline: action mismatch = obs/weights
        # bug, action match = behavior/contact story.
        self._w.writerow(
            # roll/pitch here are MOUNT-UNCORRECTED sensor frame -> named
            # uncal_* so no reader treats them as chassis tilt.  The trusted
            # chassis tilt is body_roll_deg/body_pitch_deg, appended LAST and
            # blank when the IMU has no valid body-frame calibration.
            ["t_s", "phase", "uncal_roll_deg", "uncal_pitch_deg",
             "gyro_x_dps", "gyro_y_dps", "gyro_z_dps",
             "height_ref_mm", "vx_ref_mps", "vy_ref_mps", "max_cur_a"]
            + [f"q{j}_deg" for j in range(N_JOINTS)]
            + [f"cmd{j}_deg" for j in range(N_JOINTS)]
            + [f"act{j}" for j in range(N_JOINTS)]
            + [f"cur{j}_a" for j in range(N_JOINTS)]
            + [f"obs{k}" for k in range(self.obs_dim)]
            # appended LAST so all prior column indices stay stable for
            # existing offline parsers. Walk mode: rot-60 sector index
            # (obs columns hold the REAL-frame obs; replaying them
            # through make_walk_canonicalizer must reproduce act* —
            # the offline replay-parity contract).
            # "mirror": 1 when the mirrored chirality drove this tick
            # (turn= walk moves), 0 naked, "" no selector. Appended
            # after rot60_k for the same index-stability reason.
            + ["rot60_k", "mirror",
               "bus_ok", "imu_ok", "stale_feedback", "stale_ticks",
               "t_pos_ms", "t_imu_ms", "t_fb_ms", "t_total_ms",
               "service_ms", "obs_ms", "policy_ms", "safety_ms",
               "write_ms", "read_ms", "lag_ms",
               "q_cmd_err_max_deg", "q_cmd_err_joint", "action_abs_max",
               "mono_s", "wall_elapsed_s", "unix_s", "walk_engaged",
               "learned_policy_active", "state_age_ms", "position_age_ms",
               "imu_age_ms", "bus_write_due", "snapshot_seq", "period_ms",
               # Calibrated accelerometer channels, appended last to preserve
               # every existing offline column index.  They let the digital
               # twin run the same complementary attitude estimator instead
               # of comparing hardware estimator output to a quaternion.
               "ax_g", "ay_g", "az_g",
               # Chassis-frame tilt (filtered sensor rotated by the IMU
               # body-frame calib). Blank when uncalibrated -> the ONLY
               # trustworthy tilt columns. Appended last for index stability.
               "body_roll_deg", "body_pitch_deg"])
        try:
            from event_log import emit
            emit("rl_episode", f"{mode} started ({self.csv_path.name})",
                 src="rl_policy", data=params)
        except Exception:
            pass
        if self.debug is not None:
            self.debug.event("episode_csv_started",
                             csv=self.csv_path.name,
                             summary=self.sum_path.name,
                             params=params)

        # The CSV row is built and written by a daemon thread (2026-09-21).  Formatting
        # one row (~200 columns of round()/tolist()) cost ~1.1 ms of the control thread's
        # 20 ms tick on the Uno Q (measured 1.13 ms mean, 1.39 ms p95; the snapshot below
        # costs 0.16 ms); with a 256-wide dual-GRU policy that is most of the margin
        # between fitting 50 Hz and tripping the timing guard.  tick() now
        # only snapshots the values (arrays are copied because the estimator reuses
        # its buffers and callers mutate state after ticking) and enqueues them.
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._written = 0
        self._writer_error: str | None = None
        self._writer = threading.Thread(target=self._drain, name="rl-episode-log",
                                        daemon=True)
        self._writer.start()

    def tick(self, t: float, state, action, q_cmd_rad, goal,
             vx_r: float, vy_r: float, max_cur: float,
             obs=None, phase: str = "run", rot60_k=None,
             mirror_on=None, runner_timing: dict | None = None,
             walk_engaged: bool = False, learned_policy_active: bool = False,
             bus_write_due: bool = False) -> None:
        """Control-thread side: copy what the row needs and hand it to the writer."""
        def arr(v):
            return None if v is None else np.array(v, dtype=float)
        rec = (
            float(t), phase,
            # state snapshot (only the fields the row reads)
            float(state.timestamp), arr(state.joint_position),
            float(state.imu_roll), float(state.imu_pitch),
            arr(state.imu_gyro), arr(state.imu_accel),
            arr(state.servo_current),
            bool(getattr(state, "bus_ok", False)), bool(getattr(state, "imu_ok", False)),
            dict(getattr(state, "timing", {}) or {}),
            arr(action), arr(q_cmd_rad),
            None if goal is None else float(goal.height_ref),
            float(vx_r), float(vy_r), float(max_cur), arr(obs),
            rot60_k, mirror_on,
            None if runner_timing is None else dict(runner_timing),
            bool(walk_engaged), bool(learned_policy_active), bool(bus_write_due),
            time.monotonic(), time.time(),
        )
        self._n += 1
        self._q.put(rec)

    def _drain(self) -> None:
        while True:
            rec = self._q.get()
            if rec is None:
                return
            try:
                self._w.writerow(self._row(*rec))
            except Exception as e:        # a bad row must never kill the logger
                self._writer_error = f"{type(e).__name__}: {e}"
                continue
            self._written += 1
            if self._written % 25 == 0:   # survive a mid-run kill: flush each ~1 s
                self._f.flush()

    def _row(self, t, phase, ts, joint_position, imu_roll, imu_pitch, imu_gyro,
             imu_accel, servo_current, bus_ok, imu_ok, timing, action, q_cmd_rad,
             height_ref, vx_r, vy_r, max_cur, obs, rot60_k, mirror_on,
             runner_timing, walk_engaged, learned_policy_active, bus_write_due,
             now_mono, wall) -> list:
        cur = (servo_current.tolist() if servo_current is not None
               else [None] * N_JOINTS)
        host_age_ms = max(0.0, now_mono - ts) * 1000.0

        def sensor_age_ms(key: str):
            value = timing.get(key)
            if value is None:
                return ""
            value = float(value)
            return (round(host_age_ms + value, 3)
                    if math.isfinite(value) and value >= 0.0 else "")

        pos_age_ms = sensor_age_ms("pos_age_ms")
        imu_age_ms = sensor_age_ms("imu_age_ms")
        state_age_ms = round(max(
            [host_age_ms] + [age for age in (pos_age_ms, imu_age_ms)
                             if age != ""]), 3)
        obs_cols = (np.round(obs, 4).tolist()
                    if obs is not None else [""] * self.obs_dim)
        if q_cmd_rad is not None:
            q_err = np.abs(joint_position - q_cmd_rad) * RAD2DEG
            q_err_j = int(np.argmax(q_err)) if len(q_err) else 0
            q_err_max = round(float(q_err[q_err_j]) if len(q_err) else 0.0, 2)
        else:
            q_err_j = ""
            q_err_max = ""
        act_abs = (round(float(np.max(np.abs(action))), 4)
                   if action is not None else "")
        def r_ms(key: str):
            if not runner_timing or runner_timing.get(key) is None:
                return ""
            return round(float(runner_timing[key]) * 1000.0, 3)

        # Mount-uncorrected sensor-frame tilt (filtered). The trusted chassis
        # tilt is this rotated by the body-frame calib; blank when uncalibrated.
        uncal_roll = round(imu_roll * RAD2DEG, 2)
        uncal_pitch = round(imu_pitch * RAD2DEG, 2)
        body = sensor_to_body_tilt_deg(uncal_roll, uncal_pitch, self.body_frame)
        body_cols = ["", ""] if body is None else [round(body[0], 2),
                                                   round(body[1], 2)]

        return (
            [round(t, 3), phase, uncal_roll, uncal_pitch]
            + [round(float(g) * RAD2DEG, 2) for g in imu_gyro]
            + [round(height_ref * 1000, 1) if height_ref is not None else "",
               round(vx_r, 4), round(vy_r, 4), round(max_cur, 3)]
            + np.round(joint_position * RAD2DEG, 2).tolist()
            + (np.round(q_cmd_rad * RAD2DEG, 2).tolist()
               if q_cmd_rad is not None else [""] * N_JOINTS)
            + (np.round(action, 4).tolist()
               if action is not None else [""] * N_JOINTS)
            + ["" if c is None else round(float(c), 3) for c in cur]
            + obs_cols
            + ["" if rot60_k is None else int(rot60_k),
               "" if mirror_on is None else int(mirror_on),
               int(bus_ok),
               int(imu_ok),
               int(bool(timing.get("stale_feedback"))),
               timing.get("stale_ticks", ""),
               round(float(timing.get("t_pos") or 0.0) * 1000.0, 3),
               round(float(timing.get("t_imu") or 0.0) * 1000.0, 3),
               round(float(timing.get("t_fb") or 0.0) * 1000.0, 3),
               round(float(timing.get("t_total") or 0.0) * 1000.0, 3),
               r_ms("service_s"),
               r_ms("obs_s"),
               r_ms("policy_s"),
               r_ms("safety_s"),
               r_ms("write_s"),
               r_ms("read_s"),
               r_ms("lag_s"),
               q_err_max, q_err_j, act_abs,
               round(now_mono, 6), round(now_mono - self._started_mono, 6),
               round(wall, 6), int(walk_engaged),
               int(learned_policy_active), state_age_ms, pos_age_ms,
               imu_age_ms, int(bus_write_due), timing.get("snapshot_seq", ""),
               r_ms("period_s")]
            + np.round(imu_accel / 9.80665, 6).tolist()
            + body_cols)

    def close(self, result: dict) -> str:
        # Drain everything the control thread enqueued before closing the file.
        self._q.put(None)
        self._writer.join(timeout=10.0)
        try:
            self._f.close()
        except Exception:
            pass
        try:
            self.sum_path.write_text(json.dumps(
                {"started": self.started_iso, "csv": self.csv_path.name,
                 "debug_log": self.debug.name if self.debug else None,
                 "ticks_logged": self._n, "ticks_written": self._written,
                 "writer_error": self._writer_error,
                 "writer_drained": not self._writer.is_alive(),
                 "params": self.params,
                 "result": result}, indent=1))
        except Exception:
            pass
        try:
            from event_log import emit
            emit("rl_episode",
                 f"{self.mode} " + ("done" if result.get("ok")
                                    else f"FAILED: {result.get('error')}"),
                 src="rl_policy",
                 level="info" if result.get("ok") else "warn",
                 data={"csv": self.csv_path.name,
                       **({"writer_error": self._writer_error,
                           "ticks_written": self._written,
                           "ticks_logged": self._n}
                          if self._writer_error or self._written != self._n
                          else {}),
                       **result})
        except Exception:
            pass
        return self.csv_path.name


def _read_q_deg(bus) -> tuple[np.ndarray | None, str]:
    vals: list[float | None] = [None] * N_JOINTS
    errors: list[str] = []
    try:
        snap = bus.read_snapshot()
    except Exception as e:
        snap = None
        errors.append(str(e))
    pos = snap.get("pos_deg") if isinstance(snap, dict) else None
    if isinstance(pos, dict):
        for j, v in pos.items():
            jj = int(j)
            if 0 <= jj < N_JOINTS:
                vals[jj] = float(v)
    for j in range(N_JOINTS):
        if vals[j] is not None:
            continue
        try:
            v = bus.read_position_deg(j)
        except Exception as e:
            errors.append(f"j{j}: {e}")
            v = None
        if v is not None:
            vals[j] = float(v)
    missing = [j for j, v in enumerate(vals) if v is None]
    if missing:
        suffix = f" ({'; '.join(errors[:3])})" if errors else ""
        return None, f"servo IDs not answering: joints {missing}{suffix}"
    return np.array([float(v) for v in vals], dtype=float), ""


def _step_stand_final_deg() -> np.ndarray | None:
    try:
        data = json.loads((_HERE / "standup_modes.json").read_text())
        q = data["modes"]["step"]["keyframes"][-1]["q_deg"]
        if len(q) != N_JOINTS:
            return None
        return np.asarray(q, dtype=float)
    except Exception:
        return None


def measured_initial_hold_contract(entry: dict) -> dict:
    """Bind the evaluated motor/slew seed separately from measured posture."""
    hold = dict(entry.get("initial_hold") or {})
    anchor = np.asarray(hold.get("q_anchor_deg"), dtype=float)
    radius = float(hold.get("q_radius_deg", float("nan")))
    if (hold.get("source") not in ("mcu_acknowledged_commands", "servo_register_readback", "measured_preload")
            or anchor.shape != (N_JOINTS,) or not np.all(np.isfinite(anchor))
            or not math.isfinite(radius)
            or not 0 < radius <= min(.5, float(entry.get("q_radius_deg", 0)))):
        raise ValueError("measured entry requires an evaluated initial_hold source, 18-joint anchor and bounded radius")
    return hold


def _measured_initial_hold_error(entry: dict, source: str, goal_deg) -> str:
    try:
        hold = measured_initial_hold_contract(entry)
        q = np.asarray(goal_deg, dtype=float)
        if source != hold["source"]:
            return "initial hold source differs from the evaluated measured entry"
        if (q.shape != (N_JOINTS,) or not np.all(np.isfinite(q))
                or np.max(np.abs(q - np.asarray(hold["q_anchor_deg"]))) > hold["q_radius_deg"]):
            return "initial held goal differs from the evaluated measured entry"
    except (TypeError, ValueError) as exc:
        return str(exc)
    return ""


def s5_measured_stand_contract(*, max_delta_q_deg: float = .75) -> dict:
    """The S5 rise with its original or separately evaluated half-slew profile."""
    from hexapod_core.hardware_envelope import stops_for
    from rl_move.action_decoder import joint_action_decoder_from_cfg

    if (type(max_delta_q_deg) not in (int, float)
            or max_delta_q_deg not in (.75, .375)):
        raise ValueError("s5 measured stand requires the evaluated .75 or .375-degree slew")
    hip_min, hinge_max = stops_for("hexapod2")
    return {
        "source": "rl_move/sim/policies/ppo_goal_cw_stance50hz_rlonly_currentcap29_s5_klrollback05_acq15m.zip",
        "architecture": "mlp", "activation": "tanh", "hidden": [256, 256, 128],
        "obs_dim": 68, "act_dim": N_JOINTS,
        "joint_frame": FRAME_ROBOT_ABS, "joint_contract": JOINT_CONTRACT,
        "training_hz": 50., "control_hz": 50.,
        "bus_write_speed": 400, "bus_write_acc": 20,
        "safety": {"max_delta_q_deg": max_delta_q_deg, "hip_min_deg": hip_min,
                   "knee_hinge_max_deg": hinge_max},
        "profile": {"stand": {"hold_s": 3., "ramp_s": 6.,
                              "target_m": .083, "total_s": 15.}},
        "action_decoder": joint_action_decoder_from_cfg({"goal": {
            "joint_action_bias_hip_deg": 30.9,
            "joint_action_bias_knee_deg": 36.1}}),
    }


def _measured_stance_box(anchor, radius: float) -> None:
    """Validate the complete independent-joint box, including hinge corners."""
    from itertools import product
    from hexapod_core.joint_frame import N_LEGS, leg_slice
    from hexapod_core.hardware_envelope import clip_robot_abs, stops_for
    from motor_setup.feetech_bus import robot_pose_to_raw_degrees

    q = np.asarray(anchor, dtype=float)
    if (q.shape != (N_JOINTS,) or not np.all(np.isfinite(q))
            or not math.isfinite(radius) or not 0 < radius <= .5):
        raise ValueError("s5 measured entry requires 18 finite angles and radius in (0,.5]")
    # Canonical constraints are per leg, so eight corners per leg cover the
    # whole 18-dimensional box without enumerating 2**18 poses. Actual trims
    # are still validated by _arm_present_pose at the hardware boundary.
    for leg in range(N_LEGS):
        for signs in product((-1., 1.), repeat=3):
            corner = q.copy()
            corner[leg_slice(leg)] += radius * np.asarray(signs)
            robot_pose_to_raw_degrees(corner)
            if not np.allclose(clip_robot_abs(corner, *stops_for("hexapod2")),
                               corner, rtol=0, atol=1e-9):
                raise ValueError("s5 measured entry box crosses the existing joint envelope")


def _measured_s5_stand_entry(meta: dict, entry: dict, mode: str) -> dict:
    declared = entry.get("policy_contract")
    if not isinstance(declared, dict) or not isinstance(declared.get("safety"), dict):
        raise ValueError("s5 measured stand requires its evaluated policy/motor contract")
    max_dq = declared["safety"].get("max_delta_q_deg")
    expected = s5_measured_stand_contract(max_delta_q_deg=max_dq)
    if (mode != "stand" or entry.get("mode") != "stand"
            or {key: meta.get(key) for key in expected} != expected
            or entry.get("policy_contract") != expected):
        raise ValueError("s5 measured stand differs from its evaluated source/decoder/profile/motor contract")
    # Reject an alias that would shadow the explicit safety stamp, including
    # an invalid alias that runtime would otherwise replace with a fallback.
    raw_dq = meta.get("safety_max_delta_q_deg", meta.get("max_delta_q_deg", max_dq))
    if type(raw_dq) not in (int, float) or raw_dq != max_dq:
        raise ValueError("s5 measured stand slew alias differs from the evaluated contract")
    for key in ("source_policy_sha256", "evaluation_sha256"):
        value = entry.get(key)
        if (not isinstance(value, str) or len(value) != 64
                or any(c not in "0123456789abcdef" for c in value)):
            raise ValueError(f"s5 measured stand requires recorded {key}")
    # Content identity is verified during offline preparation/deploy. These
    # admission reads validate bound metadata, not a new preflight hash audit.
    upright = np.asarray(entry.get("upright_imu_deg"), dtype=float)
    fixed = {"entry_tilt_deg": 10., "settled_tilt_deg": 10., "entry_s": .25,
             "max_knee_excess_deg": 0., "max_hip_excess_deg": 0.}
    if (any(entry.get(key) != value for key, value in fixed.items())
            or upright.shape != (2,) or not np.all(np.isfinite(upright))
            or np.max(np.abs(upright)) > 5.):
        raise ValueError("s5 measured stand requires fixed 10-degree tilt and no envelope reentry")
    _measured_stance_box(entry.get("q_anchor_deg"),
                         float(entry.get("q_radius_deg", float("nan"))))
    hold = measured_initial_hold_contract(entry)
    _measured_stance_box(hold["q_anchor_deg"], float(hold["q_radius_deg"]))
    return entry


def measured_recovery_entry(weights_path: Path, mode: str) -> dict:
    """Read the explicitly evaluated, narrow start domain of a stance artifact.

    Ordinary role files have no such domain and keep their existing start
    gate. This is experimental admission from an observed pose, not a force
    switch or a generic promise that the policy recovers arbitrary positions.
    """
    if mode not in ("stand", "lower"):
        raise ValueError("measured-pose recovery is stance-only")
    meta = json.loads(Path(weights_path).read_text())["meta"]
    require_robot_abs_joint_frame(meta, source=str(weights_path))
    entry = dict(meta.get("measured_recovery_entry") or {})
    if entry.get("version") == 2:
        return _measured_s5_stand_entry(meta, entry, mode)
    if (meta.get("source_run") != "cw-stand50hz-gru-dr07-contract2000-s0"
            or meta.get("architecture") != "gru" or meta.get("act_dim") != N_JOINTS
            or meta.get("obs_dim") != 68 or meta.get("training_hz") != 50.0
            or meta.get("control_hz") != 50.0
            or meta.get("bus_write_speed") != 2000
            or meta.get("bus_write_acc") != 80):
        raise ValueError("recovery requires the evaluated 68-observation, 50 Hz, 2000/80 stance policy")
    anchor = np.asarray(entry.get("q_anchor_deg"), dtype=float)
    upright = np.asarray(entry.get("upright_imu_deg"), dtype=float)
    if (entry.get("version") != 1 or entry.get("mode") != mode
            or anchor.shape != (N_JOINTS,) or not np.all(np.isfinite(anchor))
            or upright.shape != (2,) or not np.all(np.isfinite(upright))
            or np.max(np.abs(upright)) > 5.0):
        raise ValueError("policy has no valid evaluated entry for this stance role; prepare an evaluated recovery artifact")
    # These bounds are the domain tested for this recovery, not configurable
    # ways to enlarge normal hardware protection.
    bounds = {"q_radius_deg": (0.0, 0.5), "entry_tilt_deg": (10.0, 12.0),
              "settled_tilt_deg": (5.0, 10.0), "entry_s": (0.0, 0.25),
              "max_knee_excess_deg": (0.0, 12.5)}
    for key, (lo, hi) in bounds.items():
        value = float(entry.get(key, float("nan")))
        if not math.isfinite(value) or not lo < value <= hi:
            raise ValueError(f"recovery {key} must be in ({lo}, {hi}]")
        entry[key] = value
    hip_excess = float(entry.get("max_hip_excess_deg", 0.0))
    if not math.isfinite(hip_excess) or not 0.0 <= hip_excess <= 10.0:
        raise ValueError("recovery max_hip_excess_deg must be in [0,10]")
    entry["max_hip_excess_deg"] = hip_excess
    expected_profiles = {
        "lower": {"hold_s": 1.0, "ramp_s": 5.0, "target_m": -0.04, "total_s": 12.0},
        "stand": {"hold_s": 3.0, "ramp_s": 6.0, "target_m": 0.083, "total_s": 15.0},
    }
    if (meta.get("profile", {}).get(mode) != expected_profiles[mode]
            or meta.get("safety", {}).get("max_delta_q_deg") != 3.52):
        raise ValueError("recovery policy profile differs from the evaluated stance contract")
    measured_initial_hold_contract(entry)
    return entry


def measured_walk_entry(weights_path: Path) -> dict:
    """Admit only a recorded, evaluated three-second measured-pose walk.

    The metadata records offline evidence; it is not a force-start switch.
    No source hashing or simulator work occurs during hardware preflight.
    """
    from hexapod_core.joint_frame import walk_start_pose_degrees
    from rl_move.action_decoder import JointActionDecoder

    meta = json.loads(Path(weights_path).read_text())["meta"]
    require_robot_abs_joint_frame(meta, source=str(weights_path))
    entry = dict(meta.get("measured_walk_entry") or {})
    anchor = np.asarray(entry.get("q_anchor_deg"), dtype=float)
    version = entry.get("version")
    if (version not in (1, 2) or entry.get("mode") != "walk"
            or meta.get("architecture") != "mlp" or meta.get("obs_dim") not in (72, 75)
            or meta.get("act_dim") != N_JOINTS
            or anchor.shape != (N_JOINTS,) or not np.all(np.isfinite(anchor))):
        raise ValueError("walk requires an evaluated measured_walk_entry artifact")
    p = SimpleNamespace(meta=meta)
    hz = _policy_timing(p).policy_hz
    speed, acc = _policy_bus_profile(p, {})
    dq, explicit = _policy_safety_max_delta_q_deg(p, {}, hz)
    raw_dq = meta.get("safety_max_delta_q_deg", meta.get("max_delta_q_deg",
                      (meta.get("safety") or {}).get("max_delta_q_deg")))
    contract = {"obs_dim": meta["obs_dim"], "training_hz": hz,
                "write_speed": speed, "write_acc": acc, "max_delta_q_deg": dq,
                "action_decoder": JointActionDecoder.from_meta(meta).contract}
    if (hz != 50.0 or meta.get("training_hz") != hz
            or meta.get("control_hz") != hz or not explicit or raw_dq != dq
            or (speed, acc, dq) not in ((4095, 254, 3.5), (400, 20, .75))
            or meta.get("bus_write_speed") != speed or meta.get("bus_write_acc") != acc
            or entry.get("policy_contract") != contract):
        raise ValueError("measured walk differs from its evaluated policy/motor contract")
    for key, upper in (("q_radius_deg", .5), ("max_tilt_deg", 8.0)):
        value = float(entry.get(key, float("nan")))
        if not math.isfinite(value) or not 0 < value <= upper:
            raise ValueError(f"measured walk {key} must be in (0,{upper}]")
        entry[key] = value
    command = entry.get("command") or {}
    vx = float(command.get("vx", float("nan")))
    speed_ok = 0 < (abs(vx) if version == 2 else vx) <= .08
    if (command.get("duration_s") != 3.0 or command.get("vy") != 0.0
            or not math.isfinite(vx) or not speed_ok
            or type(command.get("rot60")) is not bool
            or (version == 2 and command["rot60"])):
        direction = "signed, rot60=false" if version == 2 else "forward"
        raise ValueError(f"measured walk requires its evaluated {direction} three-second command")
    for key in ("source_policy_sha256", "evaluation_sha256"):
        value = str(entry.get(key, ""))
        if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
            raise ValueError(f"measured walk requires recorded {key}")
    if np.max(np.abs(anchor - np.asarray(walk_start_pose_degrees()))) > WALK_START_TOL_DEG:
        raise ValueError("measured walk anchor is outside the normal walk start domain")
    safety = SafetyLayer(load_config(str(_HERE.parent / "rl_move/config.yaml")))
    _apply_policy_envelope(safety, p, host="hexapod2")
    _measured_walk_geometry(anchor, safety)
    measured_initial_hold_contract(entry)
    return entry


def _measured_walk_geometry(q_deg, safety: SafetyLayer) -> None:
    from hexapod_core.hardware_envelope import clip_robot_abs
    from motor_setup.feetech_bus import robot_pose_to_raw_degrees

    robot_pose_to_raw_degrees(q_deg)  # refuse, never clip, servo-axis violations
    clipped = clip_robot_abs(q_deg, *safety.envelope_deg)
    if not np.allclose(clipped, q_deg, rtol=0, atol=1e-9):
        raise ValueError("measured walk pose is outside the existing joint envelope")


def _measured_walk_command_error(entry, *, vx, vy, duration_s, rot60, turn,
                                 allow_step_stand=False) -> str:
    command = {"vx": vx, "vy": vy, "duration_s": duration_s, "rot60": rot60}
    if allow_step_stand or turn is not None or command != entry["command"]:
        return "measured walk requires its exact evaluated command and start path"
    return ""


def _measured_walk_sample_error(state, previous, entry: dict,
                                safety: SafetyLayer) -> str:
    """Check one existing post-arm warmup sample; no additional bus reads."""
    try:
        if state is None or not state.bus_ok or not state.imu_ok:
            return "position/IMU unavailable"
        timing, prev = state.timing or {}, previous.timing or {}
        if (not _u16_seq_advanced(timing["snapshot_seq"], prev["snapshot_seq"])
                or state.timestamp <= previous.timestamp
                or timing["feedback_sample_seq"] == prev["feedback_sample_seq"]
                or not timing.get("feedback_sample_fresh")):
            return "warmup samples are not physically distinct"
        age = time.monotonic() - float(state.timestamp)
        ages = [float(timing[k]) / 1000 for k in ("pos_age_ms", "imu_age_ms")]
        if (not all(math.isfinite(a) and a >= 0 for a in [age, *ages])
                or age + max(ages) > DRIVE_ASYNC_STATE_MAX_AGE_S):
            return "warmup sample is stale"
        tagged = replace(state, timing={**timing, "async_feedback_fresh": True})
        error = _async_health_safety_error(safety, tagged)
        if error:
            return error
        tilt = np.asarray([state.imu_roll, state.imu_pitch]) * RAD2DEG
        gyro = np.asarray(state.imu_gyro) * RAD2DEG
        if (not np.all(np.isfinite(tilt)) or not np.all(np.isfinite(gyro))
                or np.max(np.abs(tilt)) > entry["max_tilt_deg"]
                or np.max(np.abs(gyro)) > 30.0):
            return "measured walk start is not upright and quiet"
        q = np.asarray(state.joint_position) * RAD2DEG
        _measured_walk_geometry(q, safety)
        if np.max(np.abs(q - np.asarray(entry["q_anchor_deg"]))) > entry["q_radius_deg"]:
            return "pose drifted outside the evaluated measured walk domain"
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        return f"invalid measured walk warmup: {error}"
    return ""


def _recovery_trip_can_hold(reason: str, state, entry: dict | None, bus) -> bool:
    """Keep support on a quiet recovery-domain boundary, never a hard fault."""
    if reason == "envelope_reentry_timeout":
        return True
    if entry is None or reason not in ("tilt_roll", "tilt_pitch"):
        return False
    try:
        upright = np.asarray(entry["upright_imu_deg"]) * DEG2RAD
        tilt = np.asarray([state.imu_roll, state.imu_pitch]) - upright
        if (not state.bus_ok or not state.imu_ok
                or not np.all(np.isfinite(tilt))
                or np.max(np.abs(tilt)) > entry["entry_tilt_deg"] * DEG2RAD
                or not np.all(np.isfinite(state.imu_gyro))
                or np.max(np.abs(state.imu_gyro)) > 30.0 * DEG2RAD):
            return False
        observed = bus.cached_telemetry()  # no I/O; existing acquisitions only
        age = float(observed["age_s"])
        if not math.isfinite(age) or not 0 <= age <= .5:
            return False
        for joint in range(N_JOINTS):
            fb = observed["feedback"][joint]
            values = [float(fb[k]) for k in ("current_a", "temp_c", "volt", "load_pct")]
            if (not all(math.isfinite(v) for v in values)
                    or abs(values[0]) > 1.5 or values[1] >= 55
                    or not 10.5 <= values[2] <= 13.0 or abs(values[3]) >= 85):
                return False
        return True
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _expected_start_options_deg(
        mode: str, *, allow_step_stand: bool = False,
        recovery_entry: dict | None = None
        ) -> tuple[list[tuple[str, np.ndarray, float]] | None, str]:
    if recovery_entry is not None:
        if mode not in ("stand", "lower") or recovery_entry["mode"] != mode:
            return None, "recovery entry does not match this stance role"
        return [(f"evaluated_measured_{mode}", np.asarray(
            recovery_entry["q_anchor_deg"], dtype=float),
            recovery_entry["q_radius_deg"])], ""
    if mode == "stand":
        # Rise training starts belly-down at logical zero (legs straight
        # out). Partial curls were also trained, so the gate is loose.
        return [("logical_zero", np.zeros(N_JOINTS),
                 STAND_START_TOL_DEG)], ""
    # Lower and normal walk start from the simulator's normal walk reset pose,
    # not from plant_pose.json. The saved plant is a calibration artifact;
    # letting it redefine q_nom made the hardware drive into a too-low stance.
    options: list[tuple[str, np.ndarray, float]] = []
    try:
        from hexapod_core.joint_frame import walk_start_pose_degrees
        options.append(("sim_walk_start",
                        np.asarray(walk_start_pose_degrees(), dtype=float),
                        WALK_START_TOL_DEG if mode == "walk"
                        else LOWER_START_TOL_DEG))
    except Exception as e:  # pragma: no cover
        return None, f"sim walk start unavailable: {e}"
    if mode == "walk" and allow_step_stand:
        step = _step_stand_final_deg()
        if step is not None:
            options.append(("step_stand", step, WALK_STEP_START_TOL_DEG))
    return options, ""


def preflight(bus, mode: str, *, allow_step_stand: bool = False,
              replant_tol_deg: float | None = None,
              recovery_entry: dict | None = None,
              walk_entry: dict | None = None
              ) -> tuple[bool, str, dict]:
    """All checks are read-only. Returns (ok, reason, details).

    ``replant_tol_deg`` (drive start only): a pose up to this far from
    walk-ready still passes, flagged ``replant_at_start`` -- the drive start
    re-seats the feet by TRIPODS before walking (a policy's frozen stance is
    routinely 25-35 deg off on one knee after a policy switch, 2026-09-20).
    """
    q_deg, err = _read_q_deg(bus)
    if q_deg is None:
        return False, err, {}
    try:
        imu = bus.read_imu(apply_calib=True)
    except Exception:
        imu = None
    if not isinstance(imu, dict) or "ax_g" not in imu:
        return False, "IMU not answering", {}
    mag = math.sqrt(imu["ax_g"] ** 2 + imu["ay_g"] ** 2
                    + imu["az_g"] ** 2)
    if not 0.5 <= mag <= 1.5:
        # A dead/asleep MPU reads zeros; atan2(0,0)=0 would false-pass
        # the tilt gate. At rest |accel| must be ~1 g.
        return False, f"IMU reading implausible (|g|={mag:.2f})", {}
    roll = math.degrees(math.atan2(imu["ay_g"], imu["az_g"]))
    pitch = math.degrees(math.atan2(-imu["ax_g"],
                                    math.hypot(imu["ay_g"], imu["az_g"])))
    options, err = _expected_start_options_deg(
        mode, allow_step_stand=allow_step_stand,
        recovery_entry=recovery_entry)
    if walk_entry is not None:
        if mode != "walk" or recovery_entry is not None or allow_step_stand:
            return False, "measured walk entry cannot select another start path", {}
        options = [("evaluated_measured_walk", np.asarray(walk_entry["q_anchor_deg"]),
                    walk_entry["q_radius_deg"])]
        if max(abs(roll), abs(pitch)) > walk_entry["max_tilt_deg"]:
            return False, "measured walk tilt exceeds its evaluated start domain", {}
    if options is None:
        return False, err, {}
    checks = []
    for name, exp, tol_i in options:
        dq_i = np.abs(q_deg - exp)
        checks.append((float(np.max(dq_i)), int(np.argmax(dq_i)),
                       name, float(tol_i), dq_i))
    best_delta, best_joint, best_name, best_tol, best_dq = min(
        checks, key=lambda x: x[0])
    details = {
        "roll_deg": round(roll, 1), "pitch_deg": round(pitch, 1),
        "max_pose_delta_deg": round(best_delta, 1),
        "pose_tol_deg": best_tol,
        "start_pose": best_name,
    }
    hold_reader = getattr(bus, "acknowledged_hold", None)
    hold = hold_reader() if hold_reader is not None else None
    details["q_deg"] = q_deg.tolist()
    details["initial_hold"] = (hold if hold is not None else {
        "source": "measured_preload", "goal_deg": q_deg.tolist()})
    measured_entry = recovery_entry if recovery_entry is not None else walk_entry
    if measured_entry is not None:
        hold_error = _measured_initial_hold_error(
            measured_entry, details["initial_hold"]["source"],
            details["initial_hold"]["goal_deg"])
        if hold_error:
            return False, hold_error, details
    if recovery_entry is not None:
        upright = recovery_entry["upright_imu_deg"]
        tilt = max(abs(roll - upright[0]), abs(pitch - upright[1]))
        details.update(experimental_recovery=True,
                       upright_relative_tilt_deg=round(tilt, 2))
        if tilt > recovery_entry["entry_tilt_deg"]:
            return False, "pose tilt is outside the evaluated recovery domain", details
    if mode in ("stand", "walk") and (abs(roll) > PREFLIGHT_MAX_TILT_DEG
                                      or abs(pitch) > PREFLIGHT_MAX_TILT_DEG):
        # A tipped body usually means a leg is folded under it: point at
        # go-zero (settle + guarded glide), which lays the robot flat.
        hint = " — run go-zero (settle + glide) before standing or walking"
        return False, (f"tilt too high for start "
                       f"(roll {roll:+.1f} pitch {pitch:+.1f}){hint}"
                       ), details
    if best_delta > best_tol:
        if (replant_tol_deg is not None and mode == "walk"
                and best_delta <= float(replant_tol_deg)):
            details["replant_at_start"] = True
            details["replant_tol_deg"] = float(replant_tol_deg)
            return True, "", details
        worst = best_joint
        want = (f"the evaluated measured-{mode} start"
                if recovery_entry is not None else
                "belly-down, legs straight out (logical zero)"
                if mode == "stand" else
                "an upright sim walk start (or STEP stand)"
                if allow_step_stand and mode == "walk"
                else "the sim walk-ready start")
        return False, (f"pose is not {want}: joint {worst} is "
                       f"{best_dq[worst]:.0f} deg from expected "
                       f"(tol {best_tol:.0f})"
                       ), details
    return True, "", details


def _preflight_start_target_deg(
        mode: str, details: dict, *,
        allow_step_stand: bool = False
        ) -> tuple[np.ndarray | None, str]:
    """Return the exact pose that the accepted preflight matched."""
    start_pose = str(details.get("start_pose") or "")
    options, err = _expected_start_options_deg(
        mode, allow_step_stand=allow_step_stand)
    if options is None:
        return None, err
    for name, expected, _tol in options:
        if name == start_pose:
            return expected.copy(), ""
    return None, f"preflight start pose {start_pose!r} no longer available"


def _max_pose_delta_deg(q_robot_rad: np.ndarray,
                        target_robot_rad: np.ndarray
                        ) -> tuple[float, int]:
    dq = np.abs((np.asarray(q_robot_rad, dtype=float)
                 - np.asarray(target_robot_rad, dtype=float)) * RAD2DEG)
    worst = int(np.argmax(dq)) if len(dq) else 0
    return float(dq[worst]) if len(dq) else 0.0, worst


def tripod_replant(bus, present_deg, target_deg, *, abort_check=None,
                   speed: int = TRIPOD_STEP_SPEED, acc: int = TRIPOD_STEP_ACC) -> bool:
    """Move six legs to ``target_deg`` THREE AT A TIME: lift one tripod (hip -6, knee +6), place it at the target, then
    the other tripod.  A moving leg is unloaded, so it reaches its target; the standing tripod never moves.  Never write
    all six legs to a new stance at once (operator rule, 2026-09-20)."""
    cur = [float(x) for x in present_deg]
    tgt = [float(x) for x in target_deg]
    for legs in ((0, 2, 4), (1, 3, 5)):
        if abort_check is not None and abort_check():
            return False
        lifted = list(cur)
        for leg in legs:
            lifted[leg * 3] = tgt[leg * 3]
            lifted[leg * 3 + 1] = tgt[leg * 3 + 1] - TRIPOD_LIFT_HIP_DEG
            lifted[leg * 3 + 2] = tgt[leg * 3 + 2] + TRIPOD_LIFT_KNEE_DEG
        bus.write_all(lifted, speed=speed, acc=acc)
        time.sleep(0.4)
        for leg in legs:
            for k in range(3):
                cur[leg * 3 + k] = tgt[leg * 3 + k]
        bus.write_all(list(cur), speed=speed, acc=acc)
        time.sleep(0.45)
    return True


def _refresh_verified_start_pose(
        bus, est: RobotStateEstimator, target_deg: np.ndarray, *,
        timing, write_speed: int, write_acc: int, abort_check,
        label: str, debug: _RunDebug | None = None
        ) -> tuple[object | None, dict, str]:
    """Actively re-hold the accepted start pose and refuse if it sags away."""
    target_deg = np.asarray(target_deg, dtype=float)
    target_robot = target_deg * DEG2RAD
    refresh = {
        "pose": label,
        "target_deg": [round(float(x), 2) for x in target_deg],
    }
    speed = min(int(write_speed), DRIVE_START_REFRESH_SPEED)
    acc = min(int(write_acc), DRIVE_START_REFRESH_ACC)
    state_robot = None
    if debug is not None:
        debug.event("start_refresh_begin", pose=label, speed=speed,
                    acc=acc, target_deg=target_deg.tolist(),
                    duration_s=DRIVE_START_REFRESH_S)
    try:
        # Off the start pose by more than a few degrees (a policy's stopped stance, a sag): re-seat the feet by tripods
        # first.  Writing all 18 joints to walk-ready at once moved six legs together (operator rule, 2026-09-20).
        try:
            present = est.update()
            present_deg = (np.asarray(present.joint_position, dtype=float) * RAD2DEG).tolist() if present is not None else None
        except Exception:
            present_deg = None
        if present_deg is not None and len(present_deg) == N_JOINTS:
            worst = float(np.max(np.abs(np.asarray(present_deg) - target_deg)))
            refresh["start_delta_deg"] = round(worst, 1)
            if worst > START_REPLANT_DELTA_DEG:
                if debug is not None:
                    debug.event("start_replant_tripods", worst_delta_deg=round(worst, 1))
                if not tripod_replant(bus, present_deg, target_deg.tolist(), abort_check=abort_check):
                    return None, refresh, "aborted"
                refresh["replanted_by_tripods"] = True
        est.set_commanded(target_robot)
        bus.write_all(target_deg.tolist(), speed=speed, acc=acc)
    except Exception as e:
        refresh["write_error"] = str(e)
        if debug is not None:
            debug.event("start_refresh_write_failed", error=str(e),
                        refresh=refresh)
        return None, refresh, f"start pose refresh failed: {e}"

    deadline = time.monotonic() + DRIVE_START_REFRESH_S
    snapshot_samples = 0
    stale_samples = 0
    while time.monotonic() < deadline:
        if abort_check():
            return state_robot, refresh, "aborted"
        time.sleep(min(float(timing.policy_dt),
                       max(0.0, deadline - time.monotonic())))
        try:
            sampled = est.update(want_full_feedback=False)
        except Exception:
            sampled = None
        if sampled is not None and sampled.bus_ok:
            state_robot = sampled
            snapshot_samples += 1
        else:
            stale_samples += 1

    try:
        sampled = est.update(want_full_feedback=True)
    except Exception:
        sampled = None
    if sampled is not None and sampled.bus_ok:
        state_robot = sampled
        snapshot_samples += 1
    else:
        stale_samples += 1
    refresh.update({
        "snapshot_samples": snapshot_samples,
        "stale_samples": stale_samples,
    })
    if state_robot is None or not state_robot.bus_ok:
        # No synthesized start state from direct reads any more: that path
        # fabricated roll = pitch = 0 when the IMU was missing and the tilt
        # reference was seeded from it. A start without a complete, fresh
        # snapshot is refused; the servos keep holding the start pose.
        if debug is not None:
            debug.event("start_refresh_failed", refresh=refresh)
        return (state_robot, refresh,
                "feedback unavailable during start refresh "
                f"({snapshot_samples} complete / {stale_samples} stale "
                "snapshots)")

    delta, joint = _max_pose_delta_deg(state_robot.joint_position,
                                       target_robot)
    refresh.update({
        "max_pose_delta_deg": round(delta, 1),
        "worst_joint": joint,
        "tol_deg": DRIVE_START_DRIFT_TOL_DEG,
        "speed": speed,
        "acc": acc,
    })
    if delta > DRIVE_START_DRIFT_TOL_DEG:
        # Leave the servos actively commanded to the plant. The bug we are
        # preventing is treating the sagged feedback pose as the new nominal.
        try:
            est.set_commanded(target_robot)
            bus.write_all(target_deg.tolist(), speed=speed, acc=acc)
        except Exception:
            pass
        if debug is not None:
            debug.event("start_refresh_drift_failed",
                        refresh=refresh,
                        state=_state_debug(state_robot,
                                           target_robot=target_robot))
        return (
            state_robot, refresh,
            f"start pose drifted {delta:.1f} deg from {label} "
            f"on joint {joint} during drive arming")
    if debug is not None:
        debug.event("start_refresh_ok", refresh=refresh,
                    state=_state_debug(state_robot,
                                       target_robot=target_robot))
    return state_robot, refresh, ""


def _run_policy_move_impl(drive, mode: str, *, on_progress=None,
                          abort_check=None, vx: float = 0.03,
                          vy: float = 0.0,
                          duration_s: float = 6.0, rot60: bool = True,
                          turn: str | None = None,
                          weights_path: Path | None = None,
                          tilt_trip_deg: float | None = None,
                          extra_hold_s: float = 0.0,
                          allow_step_stand_start: bool = False,
                          stand_handoff: bool = True,
                          recover_from_present: bool = False) -> dict:
    """Blocking policy episode. Call from a worker thread.

    ``drive`` is web_drive's DriveController (bus + arm state).
    ``mode`` is "stand", "lower" or "walk". Walk extras: body-frame
    vx/vy (m/s, clamped to the trained band; ANY heading with the
    rot-60 canonicalizer, else the trained +/-30 deg wedge only) and
    duration_s. ``rot60=False`` runs the naked policy (A/B baseline
    for a hardware parity session) — wedge headings only.
    ``turn`` (walk only): None = today's naked path, bit-identical;
    "left"/"right" = constant-chirality arc turn (~2 deg/s, the
    gait's own drift steered by naked-vs-mirrored selection);
    "hold" = heading hold, alternating chirality on the integrated
    gyro-z heading (4 deg hysteresis). Zero training; sim-proven
    (probe_mirror_turn PASS 08-11). Requires rl_move/sim/mirror.py
    on the board or the request is refused up front.
    ``weights_path`` overrides the default slot file (role registry,
    bench_api.rl_roles); obs-dim checks still apply.
    ``tilt_trip_deg`` (stand/lower only, clamped 5..30): operator-
    requested aggressive-tip test envelope — the 08-12 bench trips at
    10.3 deg mid-curl left "would it have stood?" unanswered. Walk
    keeps its own 25 deg envelope.
    ``extra_hold_s`` (stand/lower only, clamped 0..15): extends the
    episode past the profile's total_s; the height ref simply holds
    the target, so the extension is a longer settled hold.
    ``stand_handoff`` (stand only): normal interactive learned stands
    finish once the trained ramp is done and tilt/current stay calm for
    a short window. Disable it for full-profile validation/soak runs.
    ``recover_from_present`` requires an artifact with an evaluated entry.
    For walk it skips scripted replanting, retains the canonical observation
    nominal, and starts slew from three fresh healthy measured warmup samples.
    Only the artifact's exact bounded command is admitted.
    """
    assert mode in ("stand", "lower", "walk")
    if turn is not None and mode != "walk":
        return {"ok": False, "error": "turn= is walk-only"}
    if turn is not None and turn not in ("left", "right", "hold"):
        return {"ok": False,
                "error": f"bad turn {turn!r} (left / right / hold)"}
    on_progress = on_progress or (lambda p: None)
    abort_check = abort_check or (lambda: False)
    bus = drive.bus
    if bus is None or drive.dry_run:
        return {"ok": False, "error": "no bus"}

    requested_walk_command = dict(vx=vx, vy=vy, duration_s=duration_s,
                                  rot60=rot60, turn=turn,
                                  allow_step_stand=allow_step_stand_start)
    cfg = load_config(str(_HERE.parent / "rl_move" / "config.yaml"))
    canon = None
    mirror = None
    selector = None
    walk_entry = None
    if mode == "walk":
        wpath = weights_path or WALK_WEIGHTS_PATH
        policy = NumpyPolicy(wpath)
        walk_obs = policy.meta.get("obs_dim")
        if walk_obs not in WALK_OBS_DIMS:
            return {"ok": False,
                    "error": (f"{Path(wpath).name} is not a walk policy "
                              f"(obs {walk_obs} not in {WALK_OBS_DIMS})")}
        # Phase lineages append [sin, cos] of a clock that advances
        # at meta["phase_hz"] while a velocity is commanded — the exact
        # contract of the sim's goal.walk_phase_obs=1. That line trains
        # ALL headings (no wedge) and has no rot-60/mirror machinery,
        # so it always runs naked. phase_hz MUST come from the export
        # meta: the sim default (1.0 Hz) is NOT this line's clock
        # (0.1666667 Hz) and a wrong clock is a silently broken gait.
        phase_hz = 0.0
        if walk_obs in WALK_PHASE_OBS_DIMS:
            if "phase_hz" not in policy.meta:
                return {"ok": False,
                        "error": (f"{Path(wpath).name} is obs-{walk_obs} "
                                  "but has "
                                  "no phase_hz in meta — re-export with "
                                  "--extra-meta phase_hz=<trained hz>")}
            phase_hz = float(policy.meta["phase_hz"])
            if turn is not None and not supports_yaw_command(walk_obs):
                return {"ok": False,
                        "error": ("turn= is not supported for phase-"
                                  f"clock obs-{walk_obs} walk policies "
                                  "without a yaw command")}
        walk_speed_min, walk_speed_max = _policy_walk_speed_band(policy)
        raw_entry = policy.meta.get("measured_walk_entry")
        if (recover_from_present and isinstance(raw_entry, dict)
                and raw_entry.get("version") == 2):
            try:
                walk_entry = measured_walk_entry(wpath)
                error = _measured_walk_command_error(walk_entry, **requested_walk_command)
                if error:
                    raise ValueError(error)
            except (KeyError, TypeError, ValueError, OSError) as error:
                return {"ok": False, "error": str(error)}
        # Only v2's exact evaluated command may run outside the trained speed
        # band. Keep training metadata and the normal/v1 clamp unchanged; the
        # resolved-command check below still applies before physical preflight.
        if walk_entry is None or walk_entry["version"] != 2:
            vx, vy = _drive_clamp_translation(
                vx, vy, walk_speed_min, walk_speed_max)
        total_s = min(max(float(duration_s), 3.0), WALK_MAX_TOTAL_S)
        if rot60 and walk_obs == 72:
            canon = make_walk_canonicalizer(policy, cfg)
        if (turn is not None and supports_yaw_command(walk_obs)
                and turn == "hold"):
            return {"ok": False,
                    "error": (f"turn=hold is not supported for obs-"
                              f"{walk_obs} yet")}
        if turn is not None and not supports_yaw_command(walk_obs):
            mirror = make_walk_mirror(policy, cfg, rot60=rot60)
            if mirror is None:
                return {"ok": False,
                        "error": ("turn= requested but the mirror "
                                  "module is unavailable "
                                  "(rl_move/sim/mirror.py not "
                                  "deployed)")}
            selector = ChiralitySelector(turn)
        if (canon is None and walk_obs == 72
                and not heading_in_trained_wedge(vx, vy)):
            # Naked, the policy freezes/degenerates off-wedge (sim-
            # proven, rot60.py docstring) — refuse rather than wander.
            return {"ok": False,
                    "error": ("command heading outside the trained "
                              "+/-30 deg wedge and the rot-60 "
                              "canonicalizer is "
                              + ("disabled" if _ROT60_OK else
                                 "unavailable (rl_move/sim/rot60.py "
                                 "not deployed)"))}
    else:
        wpath = weights_path or WEIGHTS_PATH
        policy = NumpyPolicy(wpath)
        if policy.meta.get("obs_dim") != 68:
            return {"ok": False,
                    "error": (f"{Path(wpath).name} is not a stance/"
                              "goal policy (obs "
                              f"{policy.meta.get('obs_dim')} != 68)")}
        prof = policy_profile(policy, mode)
        total_s = float(prof["total_s"]) + min(
            max(float(extra_hold_s or 0.0), 0.0), 15.0)
    try:
        timing = _policy_timing(policy)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    try:
        joint_frame = policy_joint_frame(policy, cfg)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    write_speed, write_acc = _policy_bus_profile(policy, cfg)
    inner_steps, inner_hz, inner_dt = _inner_stream_plan(
        policy, cfg, timing.policy_hz)
    async_move = _policy_move_uses_async(mode, timing.policy_hz)
    move_write = (_drive_write_plan(policy, cfg, timing.policy_hz)
                  if async_move else None)
    debug = _RunDebug(mode, {
        "policy_path": str(wpath),
        "policy_name": policy.meta.get("name"),
        "obs_dim": policy.meta.get("obs_dim"),
        "joint_frame": joint_frame,
        "joint_contract": JOINT_CONTRACT,
        "timing": {
            "policy_hz": timing.policy_hz,
            "training_hz": timing.policy_hz,
            "trained_control_hz": timing.trained_control_hz,
            "runner_config_hz": timing.runner_config_hz,
            "adapted": timing.adapted,
            "inner_hz": inner_hz,
            "inner_steps": inner_steps,
            "transport": "async" if async_move else "direct",
            "bus_write_hz": (move_write.write_hz
                             if move_write is not None else inner_hz),
            "bus_write_every_ticks": (
                move_write.write_every_ticks
                if move_write is not None else 1),
        },
        "write_speed": write_speed,
        "write_acc": write_acc,
        "command": {"vx": vx, "vy": vy, "duration_s": duration_s,
                    "turn": turn, "rot60": rot60},
    })

    recovery_entry = None
    if recover_from_present:
        if tilt_trip_deg or extra_hold_s:
            return {"ok": False, "error": "recovery uses its evaluated tilt and duration contract"}
        try:
            if mode == "walk":
                walk_entry = walk_entry or measured_walk_entry(wpath)
                error = _measured_walk_command_error(walk_entry, **requested_walk_command)
                if error:
                    raise ValueError(error)
                error = _measured_walk_command_error(
                    walk_entry, vx=vx, vy=vy, duration_s=total_s,
                    rot60=canon is not None, turn=turn,
                    allow_step_stand=allow_step_stand_start)
                if error:
                    raise ValueError(error)
            else:
                recovery_entry = measured_recovery_entry(wpath, mode)
        except (KeyError, TypeError, ValueError, OSError) as error:
            return {"ok": False, "error": str(error)}
    preflight_kw = ({"recovery_entry": recovery_entry}
                    if recovery_entry is not None else {})
    if walk_entry is not None:
        preflight_kw["walk_entry"] = walk_entry
    ok, reason, details = preflight(
        bus, mode,
        allow_step_stand=bool(allow_step_stand_start and mode == "walk"),
        **preflight_kw)
    debug.event("preflight", ok=ok, reason=reason, details=details)
    if not ok:
        return _finish_debug(
            debug, {"ok": False, "error": f"preflight: {reason}", **details})
    start_target_deg = None
    if mode == "walk":
        if walk_entry is not None:
            from hexapod_core.joint_frame import walk_start_pose_degrees
            start_target_deg = np.asarray(walk_start_pose_degrees(), dtype=float)
        else:
            start_target_deg, start_err = _preflight_start_target_deg(
                mode, details,
                allow_step_stand=bool(allow_step_stand_start and mode == "walk"))
        if start_target_deg is None:
            return _finish_debug(
                debug, {"ok": False, "error": f"preflight: {start_err}",
                        **details})
        debug.event("start_target_selected",
                    start_pose=details.get("start_pose"),
                    target_deg=start_target_deg.tolist())

    # Every learned policy depends on physically advancing position + IMU
    # samples.  Prove the sequenced transport while still read-only, even for
    # policies whose command loop is slow enough to use direct step_all.
    async_probe = _probe_async_transport(bus)
    details["async_transport_probe"] = async_probe
    debug.event("async_transport_prearm", **async_probe)
    if not async_probe["async_capable"]:
        return _finish_debug(
            debug, {"ok": False,
                    "error": ("sequenced transport unavailable before arm: "
                              + str(async_probe.get("error") or
                                    "freshness proof failed")),
                    "held_pose": True, "limped": False,
                    "preflight": details})

    def limp():
        # A safety result may say ``limped=True`` only after the transport
        # positively acknowledges torque-off.  Let failure propagate through
        # the public wrapper so the API records torque_state=unverified.
        _confirmed_limp(drive)

    est = RobotStateEstimator(bus, cfg)
    try:
        armed_state = _arm_present_pose(
            bus, drive, est, write_speed=write_speed, write_acc=write_acc,
            abort_check=abort_check, status="rl policy armed",
            initial_hold_entry=(recovery_entry if recovery_entry is not None else walk_entry))
    except Exception as e:
        return _finish_debug(debug, {
            "ok": False, "error": f"arm refused: {e}",
            "limped": False, "torque_state": "unverified",
            "preflight": details})
    safety = SafetyLayer(cfg)
    max_dq_deg, max_dq_explicit = _apply_policy_safety_timing(
        safety, policy, cfg, timing)
    envelope_deg = _apply_policy_envelope(safety, policy)
    direct_feedback_hz = _apply_safety_feedback_timing(safety, cfg)
    if mode == "walk":
        # Match the walk policy's trained tilt envelope (see
        # WALK_MAX_TILT_DEG). The config's 10 deg stays for stand/lower.
        safety.max_roll = math.radians(WALK_MAX_TILT_DEG)
        safety.max_pitch = math.radians(WALK_MAX_TILT_DEG)
    elif tilt_trip_deg:
        # Operator aggressive-tip test envelope (see docstring). The
        # 35 deg fell detector and the current/temp trips stay as-is.
        t_deg = min(max(float(tilt_trip_deg), 5.0), 30.0)
        safety.max_roll = math.radians(t_deg)
        safety.max_pitch = math.radians(t_deg)
    tilt_trip_deg = round(math.degrees(safety.max_roll), 1)

    # Walk policies expect the simulator's normal walk-start frame. Do not let
    # a sag during arming become the new nominal pose.
    if mode == "walk" and start_target_deg is not None:
        if walk_entry is not None:
            state_robot = armed_state
            details["start_mode"] = "evaluated_measured_walk"
        else:
            state_robot, refresh, start_err = _refresh_verified_start_pose(
                bus, est, start_target_deg, timing=timing,
                write_speed=write_speed, write_acc=write_acc,
                abort_check=abort_check, label=str(details.get("start_pose")),
                debug=debug)
            details["start_refresh"] = refresh
            if start_err:
                return _finish_debug(
                    debug, {"ok": False, "error": start_err, "held_pose": True,
                            "limped": False, "preflight": details})
        q_nom_robot = np.asarray(start_target_deg, dtype=float) * DEG2RAD
    else:
        # Stance/lower policies still use the exact pose they start from.
        state_robot = None
        for _ in range(5):
            state_robot = est.update(want_full_feedback=True)
            time.sleep(timing.policy_dt)
        if state_robot is None or not state_robot.bus_ok:
            limp()
            return {"ok": False,
                    "error": "feedback unavailable during settle"}
        q_nom_robot = state_robot.joint_position.copy()
    q_nom = q_nom_robot.copy()
    # Observation reference remains measured/canonical as trained. A verified
    # loaded target can differ from the encoder by its support-load error;
    # replacing it here would remove that torque before the first policy tick.
    preserve_support = mode != "walk" or walk_entry is not None
    try:
        held_q = _preserved_arm_hold(bus, armed_state) if preserve_support else None
    except RuntimeError as exc:
        return _finish_debug(debug, {"ok": False, "error": str(exc),
                                    "held_pose": True, "limped": False,
                                    "preflight": details})
    q_initial = (state_robot.joint_position.copy() if walk_entry is not None
                 else q_nom_robot.copy())
    if held_q is not None:
        q_initial = held_q
        details["arm_hold"] = dict(armed_state.timing["arm_hold"])
    measured_entry = recovery_entry if recovery_entry is not None else walk_entry
    if measured_entry is not None:
        hold_error = _measured_initial_hold_error(
            measured_entry, armed_state.timing["arm_hold"]["source"] if held_q is not None else "measured_preload",
            q_initial * RAD2DEG)
        if hold_error:
            return _finish_debug(debug, {"ok": False, "error": hold_error,
                                        "held_pose": True, "limped": False,
                                        "preflight": details})
    est.set_commanded(q_initial)
    if held_q is None:
        bus.write_all((q_initial * RAD2DEG).tolist(), speed=write_speed,
                      acc=write_acc)
    last_q_robot_cmd = q_initial.copy()
    est.reset_episode_filters()
    warmup_good = 0
    warmup_stale = 0
    warmup_error = ""
    for _ in range(3):
        try:
            sampled = est.update(want_full_feedback=walk_entry is not None)
        except Exception:
            sampled = None
        sample_error = (_measured_walk_sample_error(sampled, state_robot, walk_entry, safety)
                        if walk_entry is not None else "")
        if sampled is not None and sampled.bus_ok and not sample_error:
            state_robot = sampled
            warmup_good += 1
        else:
            warmup_stale += 1
            warmup_error = sample_error
        time.sleep(timing.policy_dt)
    if warmup_stale:
        details["start_warmup"] = {
            "snapshot_samples": warmup_good,
            "stale_samples": warmup_stale,
        }
    if (state_robot is None or not state_robot.bus_ok
            or (walk_entry is not None and warmup_good != 3)):
        return _finish_debug(
            debug, {"ok": False,
                    "error": warmup_error or "feedback unavailable during start warmup",
                    "held_pose": True, "limped": False,
                    "preflight": details,
                    "start_warmup": details.get("start_warmup")})
    if recovery_entry is not None:
        delta, joint = _max_pose_delta_deg(
            state_robot.joint_position,
            np.asarray(recovery_entry["q_anchor_deg"]) * DEG2RAD)
        if delta > recovery_entry["q_radius_deg"]:
            return _finish_debug(debug, {
                "ok": False, "error": "recovery pose drifted outside the evaluated domain during arming",
                "held_pose": True, "limped": False,
                "worst_delta_deg": delta, "worst_joint": joint,
                "preflight": details})
    debug.event("start_warmup_done", state=_state_debug(state_robot),
                warmup=details.get("start_warmup"))
    async_sampler: _AsyncSnapshotSampler | None = None
    async_sampler_last_stats: dict | None = None
    async_feedback_hz: float | None = direct_feedback_hz
    if async_move:
        async_feedback_hz = _apply_async_safety_feedback_timing(
            safety, cfg, DRIVE_ASYNC_SNAPSHOT_HZ)
        async_sampler = _AsyncSnapshotSampler(
            bus, cfg, initial_state=state_robot,
            hz=DRIVE_ASYNC_SNAPSHOT_HZ,
            max_age_s=DRIVE_ASYNC_STATE_MAX_AGE_S)
        async_sampler.set_commanded(last_q_robot_cmd)
        async_sampler.start()
        state_ready, ready_details, ready_err = _await_async_sampler_ready(
            async_sampler, abort_check, health_safety=safety)
        details["async_start"] = ready_details
        debug.event("move_async_snapshot_start", ok=not bool(ready_err),
                    error=ready_err or None,
                    hz=DRIVE_ASYNC_SNAPSHOT_HZ,
                    feedback_hz=async_feedback_hz,
                    max_age_ms=async_sampler.max_age_s * 1000.0,
                    details=ready_details,
                    state=_state_debug(state_ready))
        if ready_err:
            async_sampler_last_stats = async_sampler.stats()
            async_sampler.stop()
            async_sampler = None
            physical_trip = _async_readiness_requires_limp(ready_err)
            if physical_trip:
                limp()
            return _finish_debug(
                debug, {"ok": False, "error": ready_err,
                        "held_pose": not physical_trip,
                        "limped": physical_trip,
                        "preflight": details,
                        "async_snapshot": async_sampler_last_stats})
        state_robot = state_ready
    if held_q is not None:
        try:
            _preserved_arm_hold(bus, armed_state)
        except RuntimeError as exc:
            if async_sampler is not None:
                async_sampler.stop()
            return _finish_debug(debug, {"ok": False, "error": str(exc),
                                        "held_pose": True, "limped": False,
                                        "preflight": details})
    if walk_entry is not None:
        debug.event("measured_walk_entry", contract=walk_entry,
                    initial_hold_deg=(q_initial * RAD2DEG).tolist(),
                    slew_seed_deg=(last_q_robot_cmd * RAD2DEG).tolist(),
                    observation_nominal_deg=(q_nom * RAD2DEG).tolist())
    state = _state_for_policy_frame(state_robot, joint_frame)
    tilt_ref0 = (state.imu_roll, state.imu_pitch)
    safety.set_nominal(last_q_robot_cmd if walk_entry is not None or held_q is not None else q_nom)
    safety.set_tilt_reference(*tilt_ref0)
    if recovery_entry is not None:
        if recovery_entry["version"] == 1:
            safety.allow_envelope_reentry(
                max_knee_excess_deg=recovery_entry["max_knee_excess_deg"],
                max_hip_excess_deg=recovery_entry["max_hip_excess_deg"],
                timeout_s=recovery_entry["entry_s"])
        safety.set_tilt_reference(*(
            np.asarray(recovery_entry["upright_imu_deg"]) * DEG2RAD))
        debug.event("measured_recovery_entry", contract=recovery_entry)

    prev_action = np.zeros(N_JOINTS, dtype=float)
    vx_r = vy_r = 0.0
    if async_move:
        # Pay numpy allocation/BLAS and SafetyLayer cold-start costs while the
        # robot is still holding its verified start pose, before t_next starts.
        try:
            warm_goal = TaskGoal(
                roll_ref=0.0, pitch_ref=0.0,
                height_ref=_height_ref(prof, 0.0), unload_leg=None)
            warm_obs = build_obs(
                cfg, state, q_nom, prev_action, goal=warm_goal,
                tilt_ref=tilt_ref0)
            warm_action, bad = safety.validate_action(
                policy.act(warm_obs), n_act=N_JOINTS)
            if warm_action is None:
                raise ValueError(bad or "warmup action rejected")
            scratch_safety = SafetyLayer(cfg)
            _apply_policy_safety_timing(
                scratch_safety, policy, cfg, timing)
            _apply_async_safety_feedback_timing(
                scratch_safety, cfg, DRIVE_ASYNC_SNAPSHOT_HZ)
            scratch_safety.max_roll = safety.max_roll
            scratch_safety.max_pitch = safety.max_pitch
            scratch_safety.set_nominal(q_nom)
            scratch_safety.set_tilt_reference(*tilt_ref0)
            scratch_safety.filter(
                policy.action_decoder.decode(warm_action),
                _state_for_async_safety(state), action=warm_action)
            debug.event("move_hot_path_warmup", publish=False,
                        obs_len=len(warm_obs), safety_filter=True)
        except Exception as e:
            debug.event("move_hot_path_warmup_failed", error=repr(e))
    n_ticks = int(round(total_s * timing.policy_hz))
    stand_handoff_enabled = (
        mode == "stand" and bool(stand_handoff)
        and float(extra_hold_s or 0.0) <= 0.0
        and not (recovery_entry is not None and recovery_entry["version"] == 2))
    stand_handoff_after_s = 0.0
    stand_handoff_ticks = 0
    stand_handoff_good = 0
    if stand_handoff_enabled:
        stand_handoff_after_s = (
            float(prof["hold_s"]) + float(prof["ramp_s"])
            + STAND_HANDOFF_SETTLE_S)
        stand_handoff_ticks = max(1, int(round(
            STAND_HANDOFF_STABLE_S * timing.policy_hz)))
    overruns = 0
    max_cur = 0.0
    tilt_rel_max = 0.0
    t_end = 0.0
    timing_stats = _TimingStats(timing.policy_dt)
    consecutive_late = 0
    progress_every = max(1, int(round(timing.policy_hz / 5.0)))
    result: dict = {"ok": True, "mode": mode,
                    "training_hz": timing.policy_hz,
                    "policy_joint_frame": joint_frame,
                    "policy_joint_contract": JOINT_CONTRACT}
    if walk_entry is not None:
        result["start_mode"] = "evaluated_measured_walk"
    last_good_stream_state = state_robot
    stale_stream_ticks = 0
    stale_stream_samples = 0
    max_stale_stream_ticks_seen = 0
    stale_stream_bursts = 0
    first_stale_at_s: float | None = None
    last_stale_at_s: float | None = None
    elog = _EpisodeLog(mode, obs_dim=int(policy.meta.get("obs_dim", 0)),
                       body_frame=(getattr(bus, "_imu_calib", None)
                                   or {}).get("body_frame"),
                       params={
        "mode": mode, "total_s": round(total_s, 1),
        "hz": timing.policy_hz,
        "policy_hz": timing.policy_hz,
        "training_hz": timing.policy_hz,
        "trained_control_hz": timing.trained_control_hz,
        "trained_control_hz_explicit": timing.trained_control_hz_explicit,
        "runner_config_hz": timing.runner_config_hz,
        "policy_rate_adapted": timing.adapted,
        "inner_hz": inner_hz, "inner_steps": inner_steps,
        "transport": "async" if async_move else "direct",
        "bus_write_hz": (move_write.write_hz
                         if move_write is not None else inner_hz),
        "bus_write_every_ticks": (
            move_write.write_every_ticks if move_write is not None else 1),
        "async_snapshot": ({
            "hz": DRIVE_ASYNC_SNAPSHOT_HZ,
            "feedback_hz": async_feedback_hz,
            "max_age_s": (async_sampler.max_age_s
                          if async_sampler is not None
                          else DRIVE_ASYNC_STATE_MAX_AGE_S),
            "ready": details.get("async_start"),
        } if async_move else None),
        "max_delta_q_deg": round(max_dq_deg, 4),
        "max_delta_q_deg_explicit": max_dq_explicit,
                           "joint_envelope_deg": list(envelope_deg),
        "write_speed": write_speed, "write_acc": write_acc,
        "policy": dict(policy.meta),
        "policy_joint_frame": joint_frame,
        "policy_joint_contract": JOINT_CONTRACT,
        "q_nom_deg": [round(float(q) * RAD2DEG, 2) for q in q_nom],
        "tilt_ref_deg": [round(tilt_ref0[0] * RAD2DEG, 2),
                         round(tilt_ref0[1] * RAD2DEG, 2)],
        "tilt_trip_deg": tilt_trip_deg,
        "debug_log": debug.name,
        "preflight": details,
        **({"stand_handoff": {
            "enabled": True,
            "after_s": round(stand_handoff_after_s, 2),
            "stable_s": STAND_HANDOFF_STABLE_S,
            "max_tilt_deg": STAND_HANDOFF_MAX_TILT_DEG,
            "max_current_a": STAND_HANDOFF_MAX_CURRENT_A,
        }} if stand_handoff_enabled else {}),
        **({"vx": round(vx, 3), "vy": round(vy, 3),
            "rot60": canon is not None,
            **({"turn": turn} if turn else {})}
           if mode == "walk" else {}),
    }, debug=debug)
    t_next = time.monotonic()

    phase = 0.0        # walk phase clock (phase-observation policies only)
    phase_run_on_yaw = bool(float(policy.meta.get("walk_phase_run_on_yaw",
                                                  0.0)))
    for i in range(n_ticks):
        if abort_check():
            # Operator stop: HOLD pose (torque stays on); X still limps.
            result.update(ok=False, error="aborted",
                          held_pose=True, ticks=i)
            break
        t = i * timing.policy_dt
        if recovery_entry is not None:
            tilt_limit = (recovery_entry["entry_tilt_deg"]
                          if t < recovery_entry["entry_s"]
                          else recovery_entry["settled_tilt_deg"])
            safety.max_roll = safety.max_pitch = tilt_limit * DEG2RAD
        tick_t0 = time.monotonic()
        timing_stats.cadence.observe(tick_t0)
        stage_t = tick_t0
        phase_after = phase
        if mode == "walk":
            goal = TaskGoal(roll_ref=0.0, pitch_ref=0.0,
                            height_ref=0.0, unload_leg=None)
            vx_r, vy_r = _walk_vel_ref(t, total_s, vx, vy)
            wz_r = 0.0
            if supports_yaw_command(walk_obs) and turn in ("left", "right"):
                turn_sign = 1.0 if turn == "left" else -1.0
                wz_r = turn_sign * float(policy.meta.get(
                    "walk_yaw_max_rad_s", WALK_YAW_SCALE))
            obs = build_obs(cfg, state, q_nom, prev_action, goal=goal,
                            tilt_ref=tilt_ref0)
            obs = np.concatenate(
                [obs, _walk_obs_tail(walk_obs, vx_r, vy_r, phase, wz_r)]
            ).astype(np.float32)
            if _walk_phase_runs(walk_obs, vx_r, vy_r, wz_r,
                                phase_run_on_yaw=phase_run_on_yaw):
                phase_after = (phase + 2.0 * math.pi * phase_hz
                               * timing.policy_dt) \
                    % (2.0 * math.pi)
        else:
            goal = TaskGoal(roll_ref=0.0, pitch_ref=0.0,
                            height_ref=_height_ref(prof, t),
                            unload_leg=None)
            obs = build_obs(cfg, state, q_nom, prev_action, goal=goal,
                            tilt_ref=tilt_ref0)
        obs_s = time.monotonic() - stage_t
        stage_t = time.monotonic()
        chirality = None
        if selector is not None:
            # Chirality selection (turn=): integrate the heading from
            # gyro z and pick naked vs mirrored for THIS tick. Each
            # chirality runs its own rot60 instance (sector state
            # never sees the other's frames); obs/prev_action/logs
            # stay REAL-frame for both — the wrappers permute
            # internally.
            chirality = selector.update(
                float(state.imu_gyro[2]), timing.policy_dt)
        if chirality == "mirror":
            raw_act, _ = mirror.predict(obs)
        elif canon is not None:
            # Canonicalize the REAL-frame obs into the trained wedge,
            # un-relabel the action back to real legs (rot60.py).
            # prev_action / logs stay REAL-frame — same contract as
            # the sim evals (Rot60Policy permutes them internally).
            raw_act, _ = canon.predict(obs)
        else:
            raw_act = policy.act(obs)
        policy_s = time.monotonic() - stage_t
        stage_t = time.monotonic()
        action, bad = safety.validate_action(raw_act, n_act=N_JOINTS)
        if action is None:
            limp()
            debug.event("bad_action", tick=i, t_s=t, error=bad,
                        obs_len=len(obs), state=_state_debug(state))
            result.update(ok=False, error=f"bad action: {bad}", ticks=i)
            break
        q_prop = policy.action_decoder.decode(action)
        q_safe, status = safety.filter(
            q_prop, _state_for_async_safety(state), action=action)
        q_robot_cmd = q_safe.copy()
        safety_s = time.monotonic() - stage_t
        if status.terminate:
            preserve_support = _recovery_trip_can_hold(
                status.reason, state, recovery_entry, bus)
            if not preserve_support:
                limp()
            debug.event("safety_trip", tick=i, t_s=t,
                        reason=status.reason, detail=status.detail,
                        held=status.held, state=_state_debug(state),
                        q_prop_deg=[round(float(x) * RAD2DEG, 2)
                                    for x in q_prop],
                        q_safe_deg=[round(float(x) * RAD2DEG, 2)
                                    for x in q_safe])
            result.update(ok=False, error=f"safety trip: {status.reason}"
                          + (f" ({status.detail})" if status.detail else ""),
                          limped=not preserve_support,
                          held_pose=preserve_support, ticks=i)
            break
        prev_stale_ticks = stale_stream_ticks
        pending_seen = False
        if async_sampler is not None and move_write is not None:
            write_due = (i == 0
                         or i % move_write.write_every_ticks == 0)
            (state_robot, t_next, extra_overruns, stream_err,
             stale_stream_ticks, stale_added, stream_timing) = (
                _stream_target_async(
                    bus, async_sampler, last_q_robot_cmd, q_robot_cmd,
                    # Exactly one possible bus write per policy tick; the
                    # divisor, not inner interpolation, owns this transport.
                    t_next=t_next, inner_steps=1,
                    inner_dt=timing.policy_dt,
                    write_speed=write_speed, write_acc=write_acc,
                    abort_check=abort_check,
                    last_good_state=last_good_stream_state,
                    stale_ticks=stale_stream_ticks,
                    max_stale_ticks=DRIVE_STREAM_STALE_TICKS,
                    write_target=write_due))
        else:
            # A rejected step_all snapshot arrives only after that transaction
            # has sent its target.  Keep retrying the exact just-sent target in
            # this policy tick; do not infer another action, advance phase, or
            # continue the remaining interpolation substeps while feedback is
            # stale.  The recovery transaction is itself still a hold, and the
            # next learned inference starts on the next outer tick.
            pending_hold = False
            pending_last_good = last_good_stream_state
            extra_overruns = 0
            stale_added = 0
            stream_timing = {
                "stream_s": 0.0, "write_s": 0.0,
                "read_s": 0.0, "lag_s": 0.0,
            }
            while True:
                (attempt_state, t_next, attempt_overruns, attempt_err,
                 stale_stream_ticks, attempt_stale, attempt_timing) = (
                    _stream_target(
                        bus, est,
                        q_robot_cmd if pending_hold else last_q_robot_cmd,
                        q_robot_cmd,
                        t_next=t_next,
                        inner_steps=1 if pending_hold else inner_steps,
                        inner_dt=inner_dt,
                        write_speed=write_speed, write_acc=write_acc,
                        abort_check=abort_check,
                        last_good_state=pending_last_good,
                        stale_ticks=stale_stream_ticks,
                        max_stale_ticks=DRIVE_STREAM_STALE_TICKS))
                state_robot = attempt_state
                extra_overruns += attempt_overruns
                stale_added += attempt_stale
                stream_timing["stream_s"] += float(
                    attempt_timing.get("stream_s") or 0.0)
                stream_timing["write_s"] += float(
                    attempt_timing.get("write_s") or 0.0)
                stream_timing["read_s"] += float(
                    attempt_timing.get("read_s") or 0.0)
                stream_timing["lag_s"] = max(
                    stream_timing["lag_s"],
                    float(attempt_timing.get("lag_s") or 0.0))
                if attempt_err != DIRECT_STREAM_STALE_PENDING:
                    stream_err = attempt_err
                    break
                held = getattr(state_robot, "commanded_position", None)
                try:
                    held = np.asarray(held, dtype=float).reshape(N_JOINTS)
                except (TypeError, ValueError):
                    stream_err = "feedback stale during stream"
                    break
                if not np.all(np.isfinite(held)):
                    stream_err = "feedback stale during stream"
                    break
                q_robot_cmd = held.copy()
                q_safe = held.copy()
                pending_last_good = state_robot
                pending_hold = True
                pending_seen = True
        overruns += extra_overruns
        stale_stream_samples += stale_added
        if stale_added:
            burst_peak = max(prev_stale_ticks + stale_added,
                             stale_stream_ticks)
            max_stale_stream_ticks_seen = max(
                max_stale_stream_ticks_seen, burst_peak)
            last_stale_at_s = t
            if first_stale_at_s is None:
                first_stale_at_s = t
            if prev_stale_ticks == 0:
                stale_stream_bursts += 1
                debug.event("stream_feedback_stale_begin", tick=i, t_s=t,
                            stale_added=stale_added,
                            stale_ticks=stale_stream_ticks,
                            state=_state_debug(state_robot,
                                               q_cmd_rad=q_robot_cmd))
            if stale_stream_ticks == 0:
                debug.event("stream_feedback_recovered", tick=i, t_s=t,
                            previous_stale_ticks=burst_peak,
                            state=_state_debug(state_robot,
                                               q_cmd_rad=q_robot_cmd))
        elif prev_stale_ticks > 0 and stale_stream_ticks == 0:
            debug.event("stream_feedback_recovered", tick=i, t_s=t,
                        previous_stale_ticks=prev_stale_ticks,
                        state=_state_debug(state_robot,
                                           q_cmd_rad=q_robot_cmd))
        if stream_err:
            debug.event("stream_error", tick=i, t_s=t, error=stream_err,
                        stale_ticks=stale_stream_ticks,
                        stale_samples=stale_stream_samples,
                        state=_state_debug(state_robot,
                                           q_cmd_rad=q_robot_cmd))
            if stream_err == "aborted":
                result.update(ok=False, error="aborted",
                              held_pose=True, ticks=i)
            elif stream_err in (
                    DIRECT_STREAM_STALE_PENDING,
                    "feedback stale during stream"):
                # A transport freshness stop is not evidence of a physical tip
                # or jam.  The final transaction already held the last target;
                # preserve it rather than collapsing a weight-bearing stance.
                result.update(ok=False, error=stream_err,
                              held_pose=True, limped=False, ticks=i)
            else:
                limp()
                result.update(ok=False, error=stream_err,
                              limped=True, ticks=i)
            break
        last_q_robot_cmd = q_robot_cmd.copy()
        if pending_seen:
            # SafetyLayer committed the full per-policy-tick target before the
            # direct stream could discover that only its first interpolated
            # substep was accompanied by stale feedback.  Reconcile its slew
            # anchor to the exact target actually sent and held.  The policy
            # action and phase are deliberately not committed: the recovered
            # transaction was still only a hold, so inference resumes from the
            # previous recurrent observation contract on the next outer tick.
            _reconcile_safety_command_anchor(safety, q_robot_cmd)
        else:
            phase = phase_after
            prev_action = action.copy()
        if not _stream_state_is_stale(state_robot):
            last_good_stream_state = state_robot
        state = _state_for_policy_frame(state_robot, joint_frame)
        cur_now = None
        if state.servo_current is not None:
            cur_now = float(np.max(np.abs(state.servo_current)))
            max_cur = max(max_cur, cur_now)
        tilt_now = max(
            abs(state.imu_roll - tilt_ref0[0]) * RAD2DEG,
            abs(state.imu_pitch - tilt_ref0[1]) * RAD2DEG)
        tilt_rel_max = max(tilt_rel_max, tilt_now)
        t_end = t + timing.policy_dt
        service_s = time.monotonic() - tick_t0
        lag_s = float(stream_timing.get("lag_s") or 0.0)
        late_s = max(lag_s, service_s - timing.policy_dt)
        if late_s > _timing_late_grace(timing.policy_dt):
            consecutive_late += 1
        else:
            consecutive_late = 0
        runner_timing = {
            "service_s": service_s,
            "period_s": timing_stats.cadence.last_period_s,
            "obs_s": obs_s,
            "policy_s": policy_s,
            "safety_s": safety_s,
            "write_s": float(stream_timing.get("write_s") or 0.0),
            "read_s": float(stream_timing.get("read_s") or 0.0),
            "lag_s": lag_s,
        }
        timing_stats.add(runner_timing)
        timing_error = (
            _drive_timing_trip_reason(
                mode, policy, i, timing, late_s, consecutive_late,
                uses_policy=True, label=mode)
            if async_move else
            _timing_trip_reason(
                mode, i, timing.policy_hz, late_s, consecutive_late))
        if not pending_seen:
            elog.tick(t, state, action, q_safe, goal, vx_r, vy_r, max_cur,
                      obs=obs,
                      rot60_k=(canon.k if canon is not None else None),
                      mirror_on=(None if chirality is None
                                 else chirality == "mirror"),
                      runner_timing=runner_timing,
                      walk_engaged=(
                          mode == "walk"
                          and abs(vx_r) + abs(vy_r) + abs(wz_r) > 1e-4),
                      learned_policy_active=True,
                      bus_write_due=(move_write is None or
                                     i % move_write.write_every_ticks == 0))
        if timing_error:
            # Timing is a controller-health fault, not evidence of a physical
            # tip, jam, or hot motor.  Preserve the last safe commanded pose
            # so an isolated scheduler miss cannot collapse a standing robot.
            # Physical safety trips above still limp immediately.
            result.update(ok=False, error=timing_error, held_pose=True,
                          limped=False, ticks=i,
                          timing=timing_stats.summary())
            on_progress({
                "level": "error", "error": timing_error,
                "msg": timing_error,
                "t_s": round(t, 2), "overruns": overruns,
                "timing_ms": {k[:-2]: round(v * 1000.0, 3)
                              for k, v in runner_timing.items()
                              if v is not None},
            })
            break
        if pending_seen:
            debug.event(
                "stream_feedback_recovered_hold", tick=i, t_s=t,
                discarded_policy_action=True,
                phase_preserved=phase,
                state=_state_debug(state_robot, q_cmd_rad=q_robot_cmd),
                runner_timing=runner_timing)
            continue
        if stand_handoff_enabled and t_end >= stand_handoff_after_s:
            if (tilt_now <= STAND_HANDOFF_MAX_TILT_DEG
                    and (cur_now is None
                         or cur_now <= STAND_HANDOFF_MAX_CURRENT_A)):
                stand_handoff_good += 1
            else:
                stand_handoff_good = 0
            if stand_handoff_good >= stand_handoff_ticks:
                result.update(
                    ticks=i + 1,
                    early_handoff=True,
                    handoff_t_s=round(t_end, 2),
                    profile_total_s=round(total_s, 1),
                    handoff_stable_s=STAND_HANDOFF_STABLE_S,
                    handoff_tilt_rel_deg=round(tilt_now, 1),
                    handoff_current_a=(round(cur_now, 2)
                                       if cur_now is not None else None),
                )
                on_progress({
                    "msg": (f"stand ready for walk t={t_end:4.1f}s "
                            f"tilt={tilt_now:.1f}deg "
                            f"maxI={max_cur:.2f}A"),
                    "t_s": round(t_end, 2),
                    "phase": "handoff",
                    "early_handoff": True,
                    "height_ref_mm": round(goal.height_ref * 1000, 1),
                    "roll_deg": round((state.imu_roll - tilt_ref0[0])
                                      * RAD2DEG, 2),
                    "pitch_deg": round((state.imu_pitch - tilt_ref0[1])
                                       * RAD2DEG, 2),
                    "max_current_a": round(max_cur, 2),
                    "overruns": overruns,
                })
                break
        if i % progress_every == 0:
            if mode == "walk":
                progress_phase = ("settle" if t < WALK_HOLD_S else
                                  "decel" if t > total_s - WALK_RAMP_S else
                                  "ramp" if t < WALK_HOLD_S + WALK_RAMP_S
                                  else "walk")
                ref_txt = (f"v=({vx_r * 1000:+.0f},{vy_r * 1000:+.0f})mm/s")
                if canon is not None and canon.k:
                    ref_txt += f" sec={canon.k:+d}"
                if selector is not None:
                    ref_txt += (f" {selector.active[:3]}"
                                f" hd={math.degrees(selector.heading):+.0f}")
            else:
                progress_phase = (
                    "curl" if mode == "stand" and t < prof["hold_s"]
                    else "ramp" if t < prof["hold_s"] + prof["ramp_s"]
                    else "hold")
                ref_txt = f"href={goal.height_ref * 1000:+.0f}mm"
            on_progress({
                "msg": (f"{mode} {progress_phase} t={t:4.1f}s "
                        f"{ref_txt} "
                        f"maxI={max_cur:.2f}A"),
                "t_s": round(t, 2), "phase": progress_phase,
                "height_ref_mm": round(goal.height_ref * 1000, 1),
                "roll_deg": round((state.imu_roll - tilt_ref0[0])
                                  * RAD2DEG, 2),
                "pitch_deg": round((state.imu_pitch - tilt_ref0[1])
                                   * RAD2DEG, 2),
                "max_current_a": round(max_cur, 2),
                "stale_stream_ticks": stale_stream_ticks,
                "stale_stream_samples": stale_stream_samples,
                "overruns": overruns,
                "timing_ms": {
                    "service": round(service_s * 1000.0, 3),
                    "read": round(runner_timing["read_s"] * 1000.0, 3),
                    "lag": round(lag_s * 1000.0, 3),
                },
            })
    else:
        result["ticks"] = n_ticks

    if result.get("ok") and mode == "lower":
        # A policy timer does not prove belly contact. Preserve support until
        # the supervised caller has actually observed a supported landing.
        result.update(held_pose=True, limped=False, landing_unverified=True)
    if mode == "walk":
        # Walk ends holding the final stance (torque on) after the
        # decel ramp — the operator decides what happens next.
        result.update(vx_cmd=round(vx, 3), vy_cmd=round(vy, 3),
                      duration_s=round(total_s, 1),
                      rot60=canon is not None,
                      rot60_k_end=(canon.k if canon is not None
                                   else None))
        if selector is not None:
            result.update(
                turn=turn, turn_switches=selector.switches,
                heading_end_deg=round(
                    math.degrees(selector.heading), 1))

    # Post-episode tail (08-10, dep-tip1 fall debug): the robot tipped
    # AFTER "walk done" — the episode ended holding a ~15° lean and
    # the log stopped with it. Keep READING (never commanding) for a
    # few seconds so a tip-over during the end-of-episode hold (or
    # the collapse after a trip limp) is in the trace. A successful
    # learned-stand handoff intentionally skips this tail so joystick
    # control can take over immediately.
    TAIL_S = 0.0 if result.get("early_handoff") and mode == "stand" else 3.0
    tail_tilt_samples: list[float] = []
    for k in range(int(TAIL_S * 10)):
        time.sleep(0.1)
        try:
            if async_sampler is not None:
                state_robot, _tail_stats = _latest_async_tail_state(
                    async_sampler)
                if state_robot is None:
                    break
            else:
                state_robot = est.update()
            state = _state_for_policy_frame(state_robot, joint_frame)
        except Exception:
            break
        if state is None or not state.bus_ok:
            break
        tail_tilt_samples.append(max(
            abs(state.imu_roll - tilt_ref0[0]) * RAD2DEG,
            abs(state.imu_pitch - tilt_ref0[1]) * RAD2DEG))
        elog.tick(t_end + (k + 1) * 0.1, state, None, None, None,
                  0.0, 0.0, max_cur, phase="tail")

    tail_tilt = _tail_tilt_summary(tail_tilt_samples)
    if async_sampler is not None:
        async_sampler_last_stats = async_sampler.stats()
        async_sampler.stop()
        debug.event("move_async_snapshot_stop", publish=False,
                    stats=async_sampler_last_stats)
        async_sampler = None

    result.update(
        max_current_a=round(max_cur, 2), overruns=overruns,
        policy_hz=timing.policy_hz,
        runner_config_hz=timing.runner_config_hz,
        policy_rate_adapted=timing.adapted,
        inner_hz=inner_hz, inner_steps=inner_steps,
        transport="async" if async_move else "direct",
        bus_write_hz=(move_write.write_hz
                      if move_write is not None else inner_hz),
        bus_write_every_ticks=(
            move_write.write_every_ticks if move_write is not None else 1),
        async_snapshot=async_sampler_last_stats,
        max_delta_q_deg=round(max_dq_deg, 4),
        max_delta_q_deg_explicit=max_dq_explicit,
        write_speed=write_speed, write_acc=write_acc,
        stale_stream_samples=stale_stream_samples,
        stale_stream_ticks=stale_stream_ticks,
        stale_stream_bursts=stale_stream_bursts,
        max_stale_stream_ticks_seen=max_stale_stream_ticks_seen,
        first_stale_stream_at_s=(round(first_stale_at_s, 3)
                                 if first_stale_at_s is not None else None),
        last_stale_stream_at_s=(round(last_stale_at_s, 3)
                                if last_stale_at_s is not None else None),
        max_stale_stream_ticks=DRIVE_STREAM_STALE_TICKS,
        timing=timing_stats.summary(),
        # scheduler outcome of this loop's thread (set by _control_loop_realtime)
        realtime=control_loop_rt_status(),
        tilt_ref_deg=[round(tilt_ref0[0] * RAD2DEG, 2),
                      round(tilt_ref0[1] * RAD2DEG, 2)],
        # Attitude bookkeeping, all relative to the episode tilt ref:
        # the summary alone should answer "did it stay level, and did
        # it go over after the episode?" without opening the CSV.
        tilt_rel_max_deg=round(tilt_rel_max, 1),
        roll_rel_end_deg=round(
            (state.imu_roll - tilt_ref0[0]) * RAD2DEG, 1)
        if state is not None else None,
        pitch_rel_end_deg=round(
            (state.imu_pitch - tilt_ref0[1]) * RAD2DEG, 1)
        if state is not None else None,
        tail_s=TAIL_S,
        **tail_tilt,
        # >35° relative during the commanded run is already beyond the
        # 25° walk trip.  Tail-only excursions count as a fall unless the
        # IMU demonstrably returns inside 25° for three samples.
        fell=bool(tilt_rel_max > TAIL_FALL_TILT_DEG
                  or tail_tilt["tail_fell"]),
    )
    debug.attach(result)
    result["log"] = elog.close(result)
    debug.event("episode_complete", result=result)
    debug.close(result)
    return result


# Real-time scheduling for the control-loop thread (2026-09-21).  The tick
# loop sleeps until its deadline and then must run immediately; under
# SCHED_OTHER the wake-up lag averaged ~0.9 ms on the Uno Q with 55 ms
# outliers ("hard lag" trips).  SCHED_FIFO at a modest priority puts the
# control thread ahead of the web server, pollers and the episode logger.
# Needs RLIMIT_RTPRIO (systemd LimitRTPRIO= in hexapod-web.service) or
# CAP_SYS_NICE; without it this is a silent no-op, so tests and macOS are
# unaffected.  Only the calling thread is changed (pid 0 = this thread on
# Linux) and it is restored on exit.
CONTROL_LOOP_RT_PRIORITY = int(os.environ.get("HEXAPOD_CONTROL_RT_PRIORITY", "30"))
_rt_status: dict = {"requested": False, "active": False, "error": ""}


class _control_loop_realtime:
    """Context manager: SCHED_FIFO for the calling thread while inside."""

    def __init__(self, priority: int | None = None):
        self.priority = (CONTROL_LOOP_RT_PRIORITY if priority is None
                         else int(priority))
        self._restore = None

    def __enter__(self):
        _rt_status.update(requested=True, active=False, error="")
        if self.priority <= 0 or not hasattr(os, "sched_setscheduler"):
            return self
        try:
            prev_policy = os.sched_getscheduler(0)
            prev_param = os.sched_getparam(0)
            os.sched_setscheduler(0, os.SCHED_FIFO,
                                  os.sched_param(self.priority))
            self._restore = (prev_policy, prev_param)
            _rt_status.update(active=True)
        except (OSError, AttributeError, ValueError) as e:
            _rt_status.update(error=f"{type(e).__name__}: {e}")
        return self

    def __exit__(self, *exc):
        if self._restore is not None:
            try:
                os.sched_setscheduler(0, self._restore[0], self._restore[1])
            except OSError:
                pass
            self._restore = None
        _rt_status.update(active=False)
        return False


def control_loop_rt_status() -> dict:
    """What the last control loop got from the scheduler (for summaries)."""
    return dict(_rt_status)


def run_policy_move(drive, mode: str, *, on_progress=None,
                    abort_check=None, vx: float = 0.03, vy: float = 0.0,
                    duration_s: float = 6.0, rot60: bool = True,
                    turn: str | None = None,
                    weights_path: Path | None = None,
                    tilt_trip_deg: float | None = None,
                    extra_hold_s: float = 0.0,
                    allow_step_stand_start: bool = False,
                    stand_handoff: bool = True,
                    recover_from_present: bool = False) -> dict:
    """Exception-safe public wrapper for a bounded policy move."""
    require_bus_available(getattr(drive, "bus", None))
    try:
        with _control_loop_realtime():
            result = _run_policy_move_impl(
                drive, mode, on_progress=on_progress,
                abort_check=abort_check, vx=vx, vy=vy,
                duration_s=duration_s, rot60=rot60, turn=turn,
                weights_path=weights_path, tilt_trip_deg=tilt_trip_deg,
                extra_hold_s=extra_hold_s,
                allow_step_stand_start=allow_step_stand_start,
                stand_handoff=stand_handoff,
                recover_from_present=recover_from_present)
        if isinstance(result, dict):
            result.setdefault("realtime", control_loop_rt_status())
        return result
    finally:
        _stop_active_async_samplers()


def benchmark_drive_hot_path(drive, *, walk_weights: Path | None = None,
                             samples: int = 200,
                             read_samples: int = 8) -> dict:
    """No-motion timing probe for the drive loop's CPU-side hot path.

    This loads the selected walk policy, takes read-only snapshots, and
    repeatedly runs the same obs -> policy -> safety code used by
    ``run_drive_session``. It never enables torque, writes servo targets,
    or changes ``drive.armed``.
    """
    bus = drive.bus
    if bus is None or drive.dry_run:
        return {"ok": False, "error": "no bus"}
    samples = max(1, min(2000, int(samples)))
    read_samples = max(0, min(50, int(read_samples)))

    cfg = load_config(str(_HERE.parent / "rl_move" / "config.yaml"))
    wpath = walk_weights or WALK_WEIGHTS_PATH
    policy = NumpyPolicy(wpath)
    walk_obs = int(policy.meta.get("obs_dim") or 0)
    if walk_obs not in WALK_OBS_DIMS:
        return {"ok": False,
                "error": f"{Path(wpath).name} is not a walk policy"}
    walk_speed_min, walk_speed_max = _policy_walk_speed_band(policy)
    try:
        timing = _policy_timing(policy)
        joint_frame = policy_joint_frame(policy, cfg)
    except ValueError as e:
        return {"ok": False, "error": str(e)}

    async_probe = _probe_async_transport(
        bus, samples=max(3, min(10, read_samples or 3)))

    est = RobotStateEstimator(bus, cfg)
    read_times: list[float] = []
    state_robot = None
    read_errors = 0
    observed_sources: list[str] = []
    for _ in range(max(1, read_samples)):
        t0 = time.perf_counter()
        try:
            sampled = est.update(want_full_feedback=False)
        except Exception:
            sampled = None
        read_times.append(time.perf_counter() - t0)
        if sampled is not None and sampled.bus_ok:
            state_robot = sampled
            source = str((sampled.timing or {}).get("source") or "unknown")
            if source not in observed_sources:
                observed_sources.append(source)
        else:
            read_errors += 1
    if state_robot is None:
        # The probe measures the snapshot transport; without one complete
        # snapshot there is nothing honest to time the policy against.
        _q_deg, err = _read_q_deg(bus)
        return {"ok": False,
                "error": ("no complete snapshot in "
                          f"{len(read_times)} reads"
                          + (f"; {err}" if err else "")),
                "snapshot_read": _ms_stats(read_times),
                "snapshot_read_errors": read_errors,
                "async_transport": async_probe}

    state = _state_for_policy_frame(state_robot, joint_frame)
    q_nom = state.joint_position.copy()
    prev_action = np.zeros(N_JOINTS, dtype=float)
    goal = TaskGoal(roll_ref=0.0, pitch_ref=0.0, height_ref=0.0,
                    unload_leg=None)
    tilt_ref0 = (state.imu_roll, state.imu_pitch)
    safety = SafetyLayer(cfg)
    max_dq_deg, max_dq_explicit = _apply_policy_safety_timing(
        safety, policy, cfg, timing)
    safety.max_roll = math.radians(WALK_MAX_TILT_DEG)
    safety.max_pitch = math.radians(WALK_MAX_TILT_DEG)
    safety.set_nominal(q_nom)
    safety.set_tilt_reference(*tilt_ref0)
    canon = make_walk_canonicalizer(policy, cfg) if walk_obs == 72 else None
    phase = 0.0
    phase_hz = float(policy.meta.get("phase_hz", 0.0) or 0.0)
    vx_r = walk_speed_min
    vy_r = 0.0
    wz_r = 0.0
    phase_run_on_yaw = bool(float(policy.meta.get(
        "walk_phase_run_on_yaw", 0.0)))

    obs_times: list[float] = []
    policy_times: list[float] = []
    safety_times: list[float] = []
    total_times: list[float] = []
    bad_action = ""
    safety_trip = ""

    for _ in range(samples):
        tick_t0 = time.perf_counter()
        stage_t = tick_t0
        base_obs = build_obs(cfg, state, q_nom, prev_action, goal=goal,
                             tilt_ref=tilt_ref0)
        obs = np.concatenate(
            [base_obs, _walk_obs_tail(walk_obs, vx_r, vy_r, phase, wz_r)]
        ).astype(np.float32)
        obs_times.append(time.perf_counter() - stage_t)

        stage_t = time.perf_counter()
        raw_act, _ = (canon.predict(obs) if canon is not None
                      else (policy.act(obs), None))
        policy_times.append(time.perf_counter() - stage_t)

        stage_t = time.perf_counter()
        action, bad = safety.validate_action(raw_act, n_act=N_JOINTS)
        if action is None:
            bad_action = bad
            break
        q_prop = policy.action_decoder.decode(action)
        q_safe, status = safety.filter(q_prop, state, action=action)
        safety_times.append(time.perf_counter() - stage_t)
        if status.terminate:
            safety_trip = status.reason
            break

        prev_action = action.copy()
        if _walk_phase_runs(walk_obs, vx_r, vy_r, wz_r,
                            phase_run_on_yaw=phase_run_on_yaw):
            phase = (phase + 2.0 * math.pi * phase_hz * timing.policy_dt) % (
                2.0 * math.pi)
        total_times.append(time.perf_counter() - tick_t0)

    return {
        "ok": not bad_action and not safety_trip,
        "motion_free": True,
        "writes_servo_targets": False,
        "enables_torque": False,
        "policy": policy.meta.get("name") or Path(wpath).name,
        "policy_file": Path(wpath).name,
        "obs_dim": walk_obs,
        "policy_hz": timing.policy_hz,
        "budget_ms": round(timing.policy_dt * 1000.0, 3),
        "bus_write_not_measured": True,
        "last_known_write_ms_note": (
            "drive hot path probe omits step_all/write_all; use episode CSV "
            "from a supervised drive attempt for bus write timing"),
        "snapshot_read": _ms_stats(read_times),
        "snapshot_read_errors": read_errors,
        "state_source": (observed_sources[-1] if observed_sources
                         else async_probe.get("source")),
        "state_sources": observed_sources,
        "snapshot_seq_first": async_probe.get("seq_first"),
        "snapshot_seq_last": async_probe.get("seq_last"),
        "snapshot_seq_advance_count": async_probe.get(
            "seq_advance_count"),
        "max_position_source_age_ms": async_probe.get("max_pos_age_ms"),
        "max_imu_source_age_ms": async_probe.get("max_imu_age_ms"),
        "async_capable": async_probe.get("async_capable", False),
        "async_transport": async_probe,
        "hot_path": {
            "total": _ms_stats(total_times),
            "obs": _ms_stats(obs_times),
            "policy": _ms_stats(policy_times),
            "safety": _ms_stats(safety_times),
        },
        "max_delta_q_deg": round(max_dq_deg, 4),
        "max_delta_q_deg_explicit": max_dq_explicit,
        "bad_action": bad_action or None,
        "safety_trip": safety_trip or None,
    }


def validate_velocity_filter_alpha(value: float | None) -> float | None:
    """Validate the optional per-drive estimator override before any motion."""
    if value is None:
        return None
    try:
        alpha = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(
            "velocity_filter_alpha must be finite and in [0, 1]") from None
    if not math.isfinite(alpha) or not 0.0 <= alpha <= 1.0:
        raise ValueError("velocity_filter_alpha must be finite and in [0, 1]")
    return alpha


def validate_drive_active_duration(value: float | None) -> float | None:
    """Validate an optional controller-local learned-walk deadline.

    Interactive drive sessions leave this unset. Guarded trials set it so a
    delayed host heartbeat/response cannot extend the active policy window.
    """
    if value is None:
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(
            "active_duration_s must be finite and in [0.05, 20]") from None
    if not math.isfinite(duration) or not 0.05 <= duration <= 20.0:
        raise ValueError("active_duration_s must be finite and in [0.05, 20]")
    return duration


def _drive_active_duration_reason(limit_s: float | None,
                                  started_s: float | None,
                                  now_s: float) -> str | None:
    if limit_s is None or started_s is None:
        return None
    if now_s - started_s < limit_s:
        return None
    return f"active walk cap {limit_s:g}s reached"


def _drive_filter_config(cfg: dict, alpha: float | None) -> dict:
    """Keep an override local to this session, including nested filter config."""
    alpha = validate_velocity_filter_alpha(alpha)
    if alpha is None:
        return cfg
    return {**cfg, "velocity_filter": {
        **cfg.get("velocity_filter", {}), "alpha": alpha}}


def _run_drive_session_impl(drive, cmd: DriveCommand, *, on_progress=None,
                            abort_check=None, rot60: bool = True,
                            walk_weights: Path | None = None,
                            hold_weights: Path | None = None,
                            allow_step_stand_start: bool = False,
                            velocity_filter_alpha: float | None = None,
                            active_duration_s: float | None = None,
                            hold_mode: str = "policy") -> dict:
    """Blocking persistent drive session (MuJoCo-viewer-style driving).

    Same conventions as run_policy_move mode="walk" — plant-stance
    start gate, policy-declared rate, walk obs contract with meas := ref,
    rot-60 canonicalizer, 25 deg tilt trip — but the command is LIVE: the
    browser streams body-frame (vx, vy) heartbeats into ``cmd`` while
    arrow keys are held. Refs slew toward the target at the trained
    ramp rate (0 -> full band in WALK_RAMP_S), so a key press feels
    like the training ramp and a release decays to the trained stop.

    Hold model: with ``hold_weights=None`` the session uses a built-in
    direct joint hold of the last safe commanded pose. This intentionally
    does NOT call the walk policy at zero refs: deployed walk champions
    can produce saturated gait actions at neutral joystick because zero
    speed was outside their useful hardware contract. A separate hold
    policy (obs 68 stance at height_ref 0, or another supported walk file
    trained to stand still at zero refs) can take over instead. Every
    model switch re-anchors the episode frame (q_nom := present pose,
    prev_action := 0) — the same observation re-anchor the sim viewer's
    play.py does on policy handoff. When walk and hold resolve to the same
    recurrent artifact, the actor object and hidden state remain continuous.

    Height: heartbeats may carry ``dh`` in [-1, 1] (gamepad D-pad).
    Only an obs-68 stance hold policy tracks the resulting height ref,
    and only while holding; see the DRIVE_HEIGHT_* constants.

    Ends by: operator stop (decel then HOLD pose), abort (hold),
    heartbeat silence > DRIVE_IDLE_END_S (browser gone -> hold),
    session cap DRIVE_MAX_SESSION_S (hold), or safety trip (limp).
    """
    try:
        velocity_filter_alpha = validate_velocity_filter_alpha(
            velocity_filter_alpha)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    try:
        active_duration_s = validate_drive_active_duration(active_duration_s)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    on_progress = on_progress or (lambda p: None)
    abort_check = abort_check or (lambda: False)
    bus = drive.bus
    if bus is None or drive.dry_run:
        return {"ok": False, "error": "no bus"}

    cfg = _drive_filter_config(
        load_config(str(_HERE.parent / "rl_move" / "config.yaml")),
        velocity_filter_alpha)
    actual_velocity_alpha = float(cfg_get(
        cfg, "velocity_filter", "alpha", default=0.3))
    wpath = walk_weights or WALK_WEIGHTS_PATH
    walk_policy = NumpyPolicy(wpath)
    walk_obs = walk_policy.meta.get("obs_dim")
    if walk_obs not in WALK_OBS_DIMS:
        return {"ok": False,
                "error": (f"{Path(wpath).name} is not a walk policy "
                           f"(obs {walk_obs} not in {WALK_OBS_DIMS})")}
    # Phase-clock policies train all headings and require phase_hz in export
    # metadata. Only legacy obs-72 gets rot-60/mirror wrapping.
    phase_hz = 0.0
    if walk_obs in WALK_PHASE_OBS_DIMS:
        if "phase_hz" not in walk_policy.meta:
            return {"ok": False,
                    "error": (f"{Path(wpath).name} is obs-{walk_obs} "
                              "but has no "
                              "phase_hz in meta — re-export with "
                              "--extra-meta phase_hz=<trained hz>")}
        phase_hz = float(walk_policy.meta["phase_hz"])
    hold_policy = None
    hold_obs = None
    if hold_weights is not None:
        # A unified recurrent policy must be one persistent actor across mode
        # changes. Selecting the same artifact for both roles therefore
        # reuses the object instead of silently creating two hidden states.
        # Exact payload comparison also recognizes the live-slot copy made by
        # the policy picker as the same artifact as its uploaded source file.
        hold_policy = _load_drive_hold_policy(
            Path(wpath), walk_policy, Path(hold_weights))
        hold_obs = hold_policy.meta.get("obs_dim")
        if hold_obs not in (68, *WALK_OBS_DIMS):
            return {"ok": False,
                    "error": (f"{Path(hold_weights).name} fits no hold "
                              f"role (obs {hold_obs}, need 68 or "
                              f"{WALK_OBS_DIMS})")}
        if hold_obs in WALK_PHASE_OBS_DIMS and "phase_hz" not in hold_policy.meta:
            return {"ok": False,
                    "error": (f"{Path(hold_weights).name} is "
                              f"obs-{hold_obs} but has no phase_hz in meta")}
    if walk_obs == 81 and hold_policy is not walk_policy:
        return {"ok": False,
                "error": ("obs-81 recurrent drive requires the same policy "
                          "assigned to both walk and hold roles so its hidden "
                          "state remains continuous")}
    try:
        joint_frame = policy_joint_frame(walk_policy, cfg)
        hold_joint_frame = (policy_joint_frame(hold_policy, cfg)
                            if hold_policy is not None else joint_frame)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if hold_policy is not None and hold_joint_frame != joint_frame:
        return {"ok": False,
                "error": ("walk/hold policy joint_frame mismatch "
                          f"({joint_frame} vs {hold_joint_frame})")}
    walk_speed_min, walk_speed_max = _policy_walk_speed_band(walk_policy)
    try:
        timing = _policy_timing(walk_policy)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    if hold_policy is not None:
        try:
            hold_timing = _policy_timing(hold_policy)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        if abs(hold_timing.policy_hz - timing.policy_hz) > 1e-6:
            return {"ok": False,
                    "error": ("drive walk/hold training_hz mismatch "
                              f"({timing.policy_hz:g} vs "
                              f"{hold_timing.policy_hz:g}); select a "
                              "hold policy trained at the same cadence")}
    write_speed, write_acc = _policy_bus_profile(walk_policy, cfg)
    inner_steps, inner_hz, inner_dt = _inner_stream_plan(
        walk_policy, cfg, timing.policy_hz)
    debug = _RunDebug("drive", {
        "velocity_filter_alpha": actual_velocity_alpha,
        "active_duration_s": active_duration_s,
        "walk_policy_path": str(wpath),
        "walk_policy_name": walk_policy.meta.get("name"),
        "walk_obs_dim": walk_obs,
        "hold_policy_path": str(hold_weights) if hold_weights else None,
        "hold_mode": hold_mode,
        "hold_obs_dim": hold_obs,
        "joint_frame": joint_frame,
        "joint_contract": JOINT_CONTRACT,
        "timing": {
            "policy_hz": timing.policy_hz,
            "training_hz": timing.policy_hz,
            "trained_control_hz": timing.trained_control_hz,
            "runner_config_hz": timing.runner_config_hz,
            "adapted": timing.adapted,
            "inner_hz": inner_hz,
            "inner_steps": inner_steps,
            "drive_write_hz": inner_hz,
            "drive_write_requested_hz": inner_hz,
            "drive_write_every_ticks": 1,
        },
        "write_speed": write_speed,
        "write_acc": write_acc,
        "rot60": rot60,
    })

    canon = (make_walk_canonicalizer(walk_policy, cfg)
             if rot60 and walk_obs == 72 else None)
    hold_canon = (make_walk_canonicalizer(hold_policy, cfg)
                  if rot60 and hold_policy is not None and hold_obs == 72
                  else None)
    if canon is None and walk_obs == 72 and not _ROT60_OK:
        # Without the canonicalizer only the trained forward wedge is
        # safe; a live joystick can't be trusted to stay inside it.
        # (obs-74 phase policies trained all headings — naked is fine.)
        return _finish_debug(
            debug, {"ok": False,
                    "error": ("drive session needs the rot-60 canonicalizer "
                              "(rl_move/sim/rot60.py not deployed)")})

    ok, reason, details = preflight(
        bus, "walk", allow_step_stand=bool(allow_step_stand_start),
        replant_tol_deg=DRIVE_START_REPLANT_MAX_DEG)
    debug.event("preflight", ok=ok, reason=reason, details=details)
    if not ok:
        return _finish_debug(
            debug, {"ok": False, "error": f"preflight: {reason}", **details})
    start_target_deg, start_err = _preflight_start_target_deg(
        "walk", details, allow_step_stand=bool(allow_step_stand_start))
    if start_target_deg is None:
        return _finish_debug(
            debug, {"ok": False, "error": f"preflight: {start_err}",
                    **details})
    debug.event("start_target_selected",
                start_pose=details.get("start_pose"),
                target_deg=start_target_deg.tolist())

    stream_probe = _probe_async_transport(bus)
    details["stream_transport_probe"] = stream_probe
    debug.event("stream_transport_prearm", **stream_probe)
    if not stream_probe["async_capable"]:
        return _finish_debug(
            debug, {"ok": False,
                    "error": ("snapshot transport unavailable before arm: "
                              + str(stream_probe.get("error") or
                                    "freshness proof failed")),
                    "held_pose": True, "limped": False,
                    "preflight": details})

    def limp():
        # A safety result may say ``limped=True`` only after the transport
        # positively acknowledges torque-off.  Let failure propagate through
        # the public wrapper so the API records torque_state=unverified.
        _confirmed_limp(drive)

    est = RobotStateEstimator(bus, cfg)
    try:
        _arm_present_pose(
            bus, drive, est, write_speed=write_speed, write_acc=write_acc,
            abort_check=abort_check, status="rl drive armed")
    except Exception as e:
        return _finish_debug(debug, {
            "ok": False, "error": f"arm refused: {e}",
            "limped": False, "torque_state": "unverified",
            "preflight": details})
    safety = SafetyLayer(cfg)
    max_dq_deg, max_dq_explicit = _apply_policy_safety_timing(
        safety, walk_policy, cfg, timing)
    # Health debounce follows fresh full-feedback acquisitions throughout
    # the initial hold and combined 100 Hz policy stream.
    _apply_safety_feedback_timing(safety, cfg)
    safety.max_roll = math.radians(WALK_MAX_TILT_DEG)
    safety.max_pitch = math.radians(WALK_MAX_TILT_DEG)

    state_robot, refresh, start_err = _refresh_verified_start_pose(
        bus, est, start_target_deg, timing=timing,
        write_speed=write_speed, write_acc=write_acc,
        abort_check=abort_check, label=str(details.get("start_pose")),
        debug=debug)
    details["start_refresh"] = refresh
    if start_err:
        return _finish_debug(
            debug, {"ok": False, "error": start_err, "held_pose": True,
                    "limped": False, "preflight": details})
    q_nom_robot = np.asarray(start_target_deg, dtype=float) * DEG2RAD
    q_nom = q_nom_robot.copy()
    est.set_commanded(q_nom_robot)
    bus.write_all((q_nom_robot * RAD2DEG).tolist(), speed=write_speed,
                  acc=write_acc)
    last_q_robot_cmd = q_nom_robot.copy()
    last_written_q_robot_cmd = q_nom_robot.copy()
    last_q_policy_cmd = q_nom.copy()

    def record_successful_stream_write(q_written: np.ndarray) -> None:
        nonlocal last_written_q_robot_cmd
        last_written_q_robot_cmd = np.asarray(q_written, dtype=float).copy()
    est.reset_episode_filters()
    warmup_good = 0
    warmup_stale = 0
    for _ in range(3):
        try:
            sampled = est.update(want_full_feedback=False)
        except Exception:
            sampled = None
        if sampled is not None and sampled.bus_ok:
            state_robot = sampled
            warmup_good += 1
        else:
            warmup_stale += 1
        time.sleep(timing.policy_dt)
    if warmup_stale:
        details["start_warmup"] = {
            "snapshot_samples": warmup_good,
            "stale_samples": warmup_stale,
        }
    if state_robot is None or not state_robot.bus_ok:
        return _finish_debug(
            debug, {"ok": False,
                    "error": "feedback unavailable during start warmup",
                    "held_pose": True,
                    "limped": False,
                    "preflight": details,
                    "start_warmup": details.get("start_warmup")})
    debug.event("start_warmup_done", state=_state_debug(state_robot),
                warmup=details.get("start_warmup"))
    state = _state_for_policy_frame(state_robot, joint_frame)
    tilt_ref0 = (state.imu_roll, state.imu_pitch)
    safety.set_nominal(q_nom)
    safety.set_tilt_reference(*tilt_ref0)

    def resolve_stream_loss_hold(
            fallback_robot: np.ndarray) -> tuple[bool, bool]:
        """Confirm a stationary hold or positively acknowledge torque-off."""
        try:
            held = _hold_after_stream_loss(
                bus, drive, est, fallback_robot,
                write_speed=write_speed, write_acc=write_acc,
                policy_dt=timing.policy_dt, debug=debug,
                baseline_state=last_good_stream_state,
                tilt_reference=tilt_ref0,
                max_tilt_deg=WALK_MAX_TILT_DEG,
                max_pose_delta_deg=DRIVE_STREAM_HOLD_POSE_TOL_DEG,
                max_state_age_s=DRIVE_ASYNC_STATE_MAX_AGE_S,
                max_current_a=safety.max_current,
                max_temp_c=safety.max_temp,
                max_load_pct=safety.max_load,
            )
        except Exception as error:
            debug.event("hold_after_stream_loss_exception",
                        error=repr(error))
            held = False
        if held:
            return True, False

        debug.event("hold_after_stream_loss_limp_begin")
        # Only advertise limp after the transport has acknowledged torque-off.
        # If both torque-off paths fail, _confirmed_limp raises and the public
        # runner records the actuator state as unverified instead of lying.
        limp()
        with drive._lock:
            drive.armed = False
            drive.status = "rl drive limped after unverified stream hold"
        debug.event("hold_after_stream_loss_limped")
        return False, True

    prev_action = np.zeros(N_JOINTS, dtype=float)
    vx_r = vy_r = 0.0
    # Live height ref (D-pad up/down): only a learned obs-68 stance hold
    # can track it; everyone else keeps the trained height_ref = 0.
    height_can_track = hold_policy is not None and hold_obs == 68
    height_ref = 0.0
    phase = 0.0     # phase-observation policies only; like the
                    # sim it starts at 0 and freezes at zero command
    phase_run_on_yaw = bool(float(walk_policy.meta.get(
        "walk_phase_run_on_yaw", 0.0)))
    dv_max = walk_speed_max * timing.policy_dt / WALK_RAMP_S
    active = "hold"
    walk_has_engaged = False
    model_switch_tick: int | None = None
    walk_cmd_since: float | None = None
    walk_active_since: float | None = None
    walk_active_monotonic_s: float | None = None
    stopping = None             # reason string once winding down
    overruns = 0
    max_cur = 0.0
    tilt_rel_max = 0.0
    t = 0.0
    i = 0
    last_hold_refresh_t = -DRIVE_HOLD_REFRESH_S
    timing_stats = _TimingStats(timing.policy_dt, policy_cpu=True)
    consecutive_late = 0
    progress_every = max(1, int(round(timing.policy_hz / 5.0)))
    result: dict = {"ok": True, "mode": "drive",
                    "velocity_filter_alpha": actual_velocity_alpha,
                    "active_duration_limit_s": active_duration_s,
                    "training_hz": timing.policy_hz,
                    "policy_joint_frame": joint_frame,
                    "policy_joint_contract": JOINT_CONTRACT}
    last_good_stream_state = state_robot
    stale_stream_ticks = 0
    stale_stream_samples = 0
    max_stale_stream_ticks_seen = 0
    stale_stream_bursts = 0
    first_stale_at_s: float | None = None
    last_stale_at_s: float | None = None
    waiting_for_command_logged = False
    first_drive_command_logged = False
    elog = _EpisodeLog("drive", obs_dim=int(walk_obs),
                       body_frame=(getattr(bus, "_imu_calib", None)
                                   or {}).get("body_frame"), params={
        "velocity_filter_alpha": actual_velocity_alpha,
        "mode": "drive", "hz": timing.policy_hz,
        "policy_hz": timing.policy_hz,
        "training_hz": timing.policy_hz,
        "trained_control_hz": timing.trained_control_hz,
        "trained_control_hz_explicit": timing.trained_control_hz_explicit,
        "runner_config_hz": timing.runner_config_hz,
        "policy_rate_adapted": timing.adapted,
        "inner_hz": inner_hz, "inner_steps": inner_steps,
        "max_delta_q_deg": round(max_dq_deg, 4),
        "max_delta_q_deg_explicit": max_dq_explicit,
        "write_speed": write_speed, "write_acc": write_acc,
        "policy": dict(walk_policy.meta),
        "hold_policy": (dict(hold_policy.meta)
                        if hold_policy is not None else None),
        "hold_strategy": ("learned_policy"
                          if hold_policy is not None else "joint_hold"),
        "initial_hold_strategy": "joint_hold_until_first_walk_command",
        "height_can_track": height_can_track,
        "policy_joint_frame": joint_frame,
        "policy_joint_contract": JOINT_CONTRACT,
        "q_nom_deg": [round(float(q) * RAD2DEG, 2) for q in q_nom],
        "tilt_ref_deg": [round(tilt_ref0[0] * RAD2DEG, 2),
                         round(tilt_ref0[1] * RAD2DEG, 2)],
        "tilt_trip_deg": WALK_MAX_TILT_DEG,
        "drive_snapshot": {
            "mode": "step_all",
            "hz": inner_hz,
            "max_age_s": DRIVE_ASYNC_STATE_MAX_AGE_S,
        },
        "debug_log": debug.name,
        "preflight": details, "rot60": canon is not None,
    }, debug=debug)

    def warm_drive_hot_path() -> None:
        """Pay numpy/policy/safety cold-start costs before the 100 Hz clock."""
        try:
            warm_goal = TaskGoal(roll_ref=0.0, pitch_ref=0.0,
                                 height_ref=0.0, unload_leg=None)
            warm_base = build_obs(cfg, state, q_nom, prev_action,
                                  goal=warm_goal, tilt_ref=tilt_ref0)
            warm_tail = _walk_obs_tail(int(walk_obs), walk_speed_min, 0.0,
                                       phase, 0.0)
            warm_walk_obs = np.concatenate(
                [warm_base, warm_tail]).astype(np.float32)
            walk_policy.act(warm_walk_obs)

            warm_hold_len = None
            if hold_policy is not None:
                if hold_obs in WALK_OBS_DIMS:
                    hold_tail = _walk_obs_tail(int(hold_obs),
                                               0.0, 0.0, phase, 0.0,
                                               mode="hold")
                    warm_hold_obs = np.concatenate(
                        [warm_base, hold_tail]).astype(np.float32)
                else:
                    warm_hold_obs = warm_base
                hold_policy.act(warm_hold_obs)
                warm_hold_len = len(warm_hold_obs)

            scratch_safety = SafetyLayer(cfg)
            scratch_safety.max_roll = safety.max_roll
            scratch_safety.max_pitch = safety.max_pitch
            scratch_safety.max_dq = safety.max_dq
            scratch_safety.set_nominal(q_nom)
            scratch_safety.set_tilt_reference(*tilt_ref0)
            warm_action, _ = scratch_safety.validate_action(
                np.zeros(N_JOINTS, dtype=float), n_act=N_JOINTS)
            scratch_safety.filter(q_nom, state, action=warm_action)
            debug.event("drive_hot_path_warmup", publish=False,
                        walk_obs_len=len(warm_walk_obs),
                        hold_obs_len=warm_hold_len,
                        safety_filter=True)
        except Exception as e:
            debug.event("drive_hot_path_warmup_failed", error=repr(e))

    warm_drive_hot_path()
    # Warmup must not become part of a recurrent episode. Reset each unique
    # actor once; a shared walk/hold model deliberately stays one object.
    walk_policy.reset()
    if hold_policy is not None and hold_policy is not walk_policy:
        hold_policy.reset()
    t_next = time.monotonic()

    def reanchor():
        """Observation re-anchor on mode switch (never reset recurrent state)."""
        nonlocal q_nom, prev_action, last_q_robot_cmd, last_q_policy_cmd
        q_nom = capture_drive_reference(state.joint_position)
        safety.set_nominal(q_nom)
        prev_action = np.zeros(N_JOINTS, dtype=float)
        last_q_policy_cmd = q_nom.copy()
        if state_robot is not None:
            last_q_robot_cmd = state_robot.joint_position.copy()

    def sample_hold_tick() -> tuple[object | None, float, int, str, dict]:
        """Wait one policy tick and read state without writing targets."""
        nonlocal t_next
        hold_t0 = time.monotonic()
        read_s = 0.0
        lag_s = 0.0

        def hold_timing() -> dict:
            return {
                "stream_s": time.monotonic() - hold_t0,
                "write_s": 0.0,
                "read_s": read_s,
                "lag_s": lag_s,
            }

        if abort_check():
            return state_robot, t_next, 0, "aborted", hold_timing()
        t_next += timing.policy_dt
        lag = time.monotonic() - t_next
        overruns_tick = 0
        if lag > 0:
            overruns_tick = 1
            lag_s = max(lag_s, float(lag))
            t_next = time.monotonic()
        else:
            time.sleep(-lag)
        sampled = None
        for attempt in range(4):
            op_t = time.monotonic()
            sampled = est.update()
            read_s += time.monotonic() - op_t
            if sampled is not None and sampled.bus_ok:
                return sampled, t_next, overruns_tick, "", hold_timing()
            if abort_check():
                return (state_robot, t_next, overruns_tick, "aborted",
                        hold_timing())
            # Snapshot reads can miss a beat while the MCU is recovering
            # from a previous stream/glide. In joint-hold mode the servos
            # already have a safe target, so retry briefly instead of
            # converting one telemetry miss into an emergency limp.
            time.sleep(min(0.02, timing.policy_dt * 0.5))
        return (sampled, t_next, overruns_tick,
                "feedback lost during hold", hold_timing())

    while True:
        if abort_check():
            result.update(ok=False, error="aborted", held_pose=True,
                          ticks=i)
            break
        t = i * timing.policy_dt
        tick_t0 = time.monotonic()
        timing_stats.cadence.observe(tick_t0)
        stage_t = tick_t0
        write_due = False
        vx_t, vy_t, wz_t, dh_t, hb_age, stop_req = cmd.get()
        if stop_req and stopping is None:
            stopping = "stopped"
        duration_reason = _drive_active_duration_reason(
            active_duration_s, walk_active_monotonic_s, tick_t0)
        if duration_reason is not None and stopping is None:
            stopping = duration_reason
        if hb_age > DRIVE_IDLE_END_S and stopping is None:
            stopping = "no command from browser — session ended"
        if t > DRIVE_MAX_SESSION_S and stopping is None:
            stopping = f"session cap {DRIVE_MAX_SESSION_S:.0f}s reached"
        if stopping is not None or hb_age > DRIVE_CMD_TIMEOUT_S:
            vx_t = vy_t = wz_t = 0.0
            dh_t = 0.0
        if not height_can_track:
            dh_t = 0.0
        vx_t, vy_t = _drive_clamp_translation(
            vx_t, vy_t, walk_speed_min, walk_speed_max)
        moving_requested = _drive_command_is_moving(
            vx_t, vy_t, wz_t, int(walk_obs))
        waiting_for_drive_command = (
            active == "hold" and not walk_has_engaged
            and not moving_requested and stopping is None)
        if waiting_for_drive_command and not waiting_for_command_logged:
            debug.event("drive_waiting_for_command", tick=i, t_s=t,
                        hold_policy_available=hold_policy is not None,
                        publish=False, flush=False)
            waiting_for_command_logged = True
        if moving_requested and not first_drive_command_logged:
            debug.event("drive_command_received", tick=i, t_s=t,
                        vx_cmd=vx_t, vy_cmd=vy_t, wz_cmd=wz_t,
                        hb_age_s=round(float(hb_age), 3),
                        publish=False, flush=False)
            first_drive_command_logged = True
        # A crouched/raised body must return to the walk anchor height
        # before the gait engages (walk champions trained at ref 0).
        height_returning = (moving_requested and active != "walk"
                            and abs(height_ref) > DRIVE_HEIGHT_EPS_M)
        if moving_requested:
            if walk_cmd_since is None:
                walk_cmd_since = t
            moving = (active == "walk"
                      or ((t - walk_cmd_since) >= DRIVE_WALK_ENGAGE_S
                          and not height_returning))
        else:
            walk_cmd_since = None
            moving = False
        if stopping is not None and not moving:
            # Graceful end: refs decayed to zero.  2026-09-20 (hexapod2, video): the policy's own zero-velocity stop
            # left one joint up to 60 deg off the walk-ready stance; the stance then failed the upright classifier and
            # the next lower went through safe zero's descent (chassis dropped, feet slid).  So end IN the walk-ready
            # start pose: the same verified glide the start used, then hold there.
            # The session ends HOLDING its last command (no six-leg glide back to walk-ready: operator rule 2026-09-20).
            # The next drive start or the lowering re-seats feet by tripods if the stance is off.
            result["end_pose"] = "last_command"
            result.update(ticks=i, ended=stopping)
            break

        if moving:
            if active != "walk":
                prev_active = active
                active = "walk"
                model_switch_tick = i
                walk_active_since = t
                if walk_active_monotonic_s is None:
                    walk_active_monotonic_s = time.monotonic()
                walk_has_engaged = True
                reanchor()
                debug.event("drive_model_switch", tick=i, t_s=t,
                            from_model=prev_active, to_model=active,
                            vx_cmd=vx_t, vy_cmd=vy_t, wz_cmd=wz_t,
                            publish=False, flush=False)
                # Engage inside the policy's trained command band on the
                # first walk tick. The safety layer still rate-limits joint
                # motion; this only prevents feeding the actor a 0.002 m/s
                # ramp value it was never meant to interpret.
                vx_r, vy_r = vx_t, vy_t
            else:
                # Slew refs toward the target at the trained ramp rate, then
                # keep the nonzero ref inside the trained band.
                vx_r += max(-dv_max, min(dv_max, vx_t - vx_r))
                vy_r += max(-dv_max, min(dv_max, vy_t - vy_r))
                vx_r, vy_r = _drive_clamp_translation(
                    vx_r, vy_r, walk_speed_min, walk_speed_max)
        elif active == "walk":
            # A neutral command releases the gait on this control tick.
            prev_active = active
            vx_r = vy_r = 0.0
            active = "hold"
            model_switch_tick = i
            walk_active_since = None
            _keep_cmd = last_q_policy_cmd.copy()
            reanchor()
            if hold_mode == "freeze":
                # 2026-09-20 (hexapod2 log, tick 6.24 -> 6.28): re-anchoring the command to the MEASURED pose released every
                # knee and hip at once ("all knees pushed together").  Freeze keeps the last policy command as the hold.
                last_q_policy_cmd = _keep_cmd
            last_hold_refresh_t = -DRIVE_HOLD_REFRESH_S
            debug.event("drive_model_switch", tick=i, t_s=t,
                        from_model=prev_active, to_model=active,
                        publish=False, flush=False)
        else:
            vx_r = vy_r = 0.0

        # Height ref: 0 while walking (trained contract), ramp back to 0
        # when a move command wants the gait, else integrate held D-pad.
        if active == "walk":
            height_ref = 0.0
        elif height_returning:
            step = DRIVE_HEIGHT_RATE_MPS * timing.policy_dt
            height_ref = (0.0 if abs(height_ref) <= step
                          else height_ref - math.copysign(step, height_ref))
        elif dh_t:
            height_ref = max(DRIVE_HEIGHT_MIN_M,
                             min(DRIVE_HEIGHT_MAX_M,
                                 height_ref + dh_t * DRIVE_HEIGHT_RATE_MPS
                                 * timing.policy_dt))

        goal = TaskGoal(roll_ref=0.0, pitch_ref=0.0, height_ref=height_ref,
                        unload_leg=None)
        base_obs = build_obs(cfg, state, q_nom, prev_action, goal=goal,
                             tilt_ref=tilt_ref0)
        need_obs = walk_obs if active == "walk" else hold_obs
        wz_r = wz_t if active == "walk" else 0.0
        obs = None
        action = None
        policy_s = 0.0
        policy_thread_cpu_s = 0.0
        uses_policy = _drive_should_run_learned_policy(
            active, hold_policy, walk_has_engaged=walk_has_engaged)
        if hold_mode == "freeze" and active != "walk":
            # 2026-09-20 (hexapod2, per-tick log): the learned hold model folded the knees 80 -> 46 deg and swung the
            # hips to -32 within two seconds of every zero-velocity hold.  "freeze" never runs it: the last policy
            # command is the hold, and any return to walk-ready happens by tripods at the next drive start.
            uses_policy = False
        if uses_policy:
            if need_obs in WALK_OBS_DIMS:
                obs = np.concatenate(
                    [base_obs, _walk_obs_tail(need_obs, vx_r, vy_r,
                                              phase, wz_r,
                                              mode=active)]
                ).astype(np.float32)
            else:   # 68-obs stance hold at height_ref 0
                obs = base_obs
            obs_s = time.monotonic() - stage_t
            stage_t = time.monotonic()
            policy_cpu_t = time.thread_time()
            active_policy = walk_policy if active == "walk" else hold_policy
            if need_obs in WALK_OBS_DIMS:
                if active == "walk":
                    raw_act, _ = (canon.predict(obs) if canon is not None
                                  else (walk_policy.act(obs), None))
                else:
                    raw_act, _ = (hold_canon.predict(obs)
                                  if hold_canon is not None
                                  else (hold_policy.act(obs), None))
            else:
                raw_act = hold_policy.act(obs)
            # Phase clock advance: after obs, gated on the active policy's
            # live translation/yaw contract.
            if _walk_phase_runs(need_obs, vx_r, vy_r, wz_r,
                                phase_run_on_yaw=phase_run_on_yaw):
                phase = (phase + 2.0 * math.pi * phase_hz
                         * timing.policy_dt) \
                    % (2.0 * math.pi)
            policy_thread_cpu_s = time.thread_time() - policy_cpu_t
            policy_s = time.monotonic() - stage_t
            stage_t = time.monotonic()
            action, bad = safety.validate_action(raw_act, n_act=N_JOINTS)
            if action is None:
                limp()
                debug.event("bad_action", tick=i, t_s=t, active=active,
                            error=bad, obs_len=len(obs),
                            state=_state_debug(state))
                result.update(ok=False, error=f"bad action: {bad}", ticks=i)
                break
            q_prop = active_policy.action_decoder.decode(action)
            if (active == "walk" and walk_active_since is not None
                    and DRIVE_WALK_ACTION_RAMP_S > 0.0):
                q_prop = blend_drive_target(
                    last_q_policy_cmd, q_prop, t - walk_active_since,
                    DRIVE_WALK_ACTION_RAMP_S)
        else:
            obs_s = time.monotonic() - stage_t
            stage_t = time.monotonic()
            q_prop = last_q_policy_cmd.copy()          # freeze: the last command IS the hold; no six-leg glide, ever
        q_safe, status = safety.filter(
            q_prop, state, action=action)
        q_robot_cmd = q_safe.copy()
        safety_s = time.monotonic() - stage_t
        if status.terminate:
            # over_load (a knee at > 90 % for 3 fresh samples) ends the walk but keeps torque: the servos hold the last
            # written target and the operator/lab lowers the robot carefully.  Cutting torque on a standing robot is
            # a drop (hexapod2 collapsed twice on 2026-09-20).  over_current / over_temp are motor killers: still limp.
            hold_not_limp = status.reason == "over_load"
            if not hold_not_limp:
                limp()
            debug.event("safety_trip", tick=i, t_s=t, active=active,
                        reason=status.reason, detail=status.detail,
                        held=status.held, limped=not hold_not_limp,
                        state=_state_debug(state),
                        q_prop_deg=[round(float(x) * RAD2DEG, 2)
                                    for x in q_prop],
                        q_safe_deg=[round(float(x) * RAD2DEG, 2)
                                    for x in q_safe])
            result.update(ok=False, error=f"safety trip: {status.reason}"
                          + (f" ({status.detail})" if status.detail else ""),
                          held_pose=hold_not_limp, limped=not hold_not_limp,
                          ticks=i)
            break
        prev_stale_ticks = stale_stream_ticks
        pending_seen = False
        if uses_policy:
            write_due = True
            # Combined step_all has already sent its command when feedback is
            # rejected. Retry that exact target within this policy tick; never
            # infer another action or finish interpolation on stale feedback.
            pending_hold = False
            extra_overruns = 0
            stale_added = 0
            stream_timing = {
                "stream_s": 0.0, "write_s": 0.0,
                "read_s": 0.0, "lag_s": 0.0,
            }
            while True:
                (state_robot, t_next, attempt_overruns, attempt_err,
                 stale_stream_ticks, attempt_stale, attempt_timing) = (
                    _stream_target(
                        bus, est,
                        q_robot_cmd if pending_hold else last_q_robot_cmd,
                        q_robot_cmd,
                        t_next=t_next,
                        inner_steps=1 if pending_hold else inner_steps,
                        inner_dt=inner_dt,
                        write_speed=write_speed, write_acc=write_acc,
                        abort_check=abort_check,
                        last_good_state=last_good_stream_state,
                        stale_ticks=stale_stream_ticks,
                        max_stale_ticks=PERSISTENT_DRIVE_STREAM_STALE_TICKS,
                        max_state_age_s=DRIVE_ASYNC_STATE_MAX_AGE_S,
                        on_write_success=record_successful_stream_write))
                extra_overruns += attempt_overruns
                stale_added += attempt_stale
                for key in ("stream_s", "write_s", "read_s"):
                    stream_timing[key] += float(attempt_timing.get(key) or 0.0)
                stream_timing["lag_s"] = max(
                    stream_timing["lag_s"],
                    float(attempt_timing.get("lag_s") or 0.0))
                if attempt_err != DIRECT_STREAM_STALE_PENDING:
                    stream_err = attempt_err
                    break
                held = getattr(state_robot, "commanded_position", None)
                try:
                    held = np.asarray(held, dtype=float).reshape(N_JOINTS)
                except (TypeError, ValueError):
                    stream_err = "feedback stale during stream"
                    break
                if not np.all(np.isfinite(held)):
                    stream_err = "feedback stale during stream"
                    break
                q_robot_cmd = held.copy()
                q_safe = held.copy()
                pending_hold = True
                pending_seen = True
        else:
            est.set_commanded(q_robot_cmd)
            stream_err = ""
            hold_write_s = 0.0
            if t - last_hold_refresh_t >= DRIVE_HOLD_REFRESH_S:
                try:
                    op_t = time.monotonic()
                    bus.write_all((q_robot_cmd * RAD2DEG).tolist(),
                                  speed=write_speed, acc=write_acc)
                    record_successful_stream_write(q_robot_cmd)
                    hold_write_s += time.monotonic() - op_t
                    last_hold_refresh_t = t
                    write_due = True
                except Exception as e:
                    stream_err = f"hold write failed: {e}"
            if stream_err:
                extra_overruns = 0
                stale_added = 0
                stream_timing = {
                    "stream_s": hold_write_s,
                    "write_s": hold_write_s,
                    "read_s": 0.0,
                    "lag_s": 0.0,
                }
            else:
                state_robot, t_next, extra_overruns, stream_err, stream_timing = (
                    sample_hold_tick())
                stream_timing["write_s"] = (
                    float(stream_timing.get("write_s") or 0.0)
                    + hold_write_s)
                stream_timing["stream_s"] = (
                    float(stream_timing.get("stream_s") or 0.0)
                    + hold_write_s)
                stale_added = 0
        overruns += extra_overruns
        stale_stream_samples += stale_added
        if stale_added:
            burst_peak = max(prev_stale_ticks + stale_added,
                             stale_stream_ticks)
            max_stale_stream_ticks_seen = max(
                max_stale_stream_ticks_seen, burst_peak)
            last_stale_at_s = t
            if first_stale_at_s is None:
                first_stale_at_s = t
            if prev_stale_ticks == 0:
                stale_stream_bursts += 1
                debug.event("stream_feedback_stale_begin", tick=i, t_s=t,
                            active=active, stale_added=stale_added,
                            stale_ticks=stale_stream_ticks,
                            state=_state_debug(state_robot,
                                               q_cmd_rad=q_robot_cmd))
            if stale_stream_ticks == 0:
                debug.event("stream_feedback_recovered", tick=i, t_s=t,
                            active=active,
                            previous_stale_ticks=burst_peak,
                            state=_state_debug(state_robot,
                                               q_cmd_rad=q_robot_cmd))
        elif prev_stale_ticks > 0 and stale_stream_ticks == 0:
            debug.event("stream_feedback_recovered", tick=i, t_s=t,
                        active=active,
                        previous_stale_ticks=prev_stale_ticks,
                        state=_state_debug(state_robot,
                                           q_cmd_rad=q_robot_cmd))
        if stream_err:
            debug.event("stream_error", tick=i, t_s=t, active=active,
                        error=stream_err,
                        stale_ticks=stale_stream_ticks,
                        stale_samples=stale_stream_samples,
                        state=_state_debug(state_robot,
                                           q_cmd_rad=q_robot_cmd))
            if stream_err == "aborted":
                result.update(ok=False, error="aborted",
                              held_pose=True, ticks=i)
            elif isinstance(stream_err, AsyncReadinessFailure):
                # Readiness happens before the first learned write and its
                # sampler is already stopped. Confirmed physical health trips
                # limp; transport/freshness incapability leaves the verified
                # pose held and preserves the precise failure.
                if _async_readiness_requires_limp(stream_err):
                    limp()
                    result.update(ok=False, error=stream_err,
                                  held_pose=False, limped=True, ticks=i)
                else:
                    result.update(ok=False, error=stream_err,
                                  held_pose=True, limped=False, ticks=i)
            elif (stream_err == "feedback lost during hold"
                  and not uses_policy):
                result.update(ok=False, error=stream_err,
                              held_pose=True, ticks=i)
            elif stream_err in ("feedback stale during stream",
                                "feedback lost during hold"):
                # Walking OR holding: a transport/IMU freshness stop is not
                # evidence of a tip or jam. Re-write the last target and
                # confirm the hold on fresh positions; limp only when that
                # confirmation fails (2026-09-10: the old walk-only branch
                # limped a standing robot in the hold model).
                held, recovery_limped = resolve_stream_loss_hold(
                    last_written_q_robot_cmd)
                result.update(
                    ok=False,
                    error=(stream_err + (
                        "; held last written target" if held
                        else "; hold unverified; limped")),
                    held_pose=held, limped=recovery_limped, ticks=i)
            else:
                limp()
                result.update(ok=False, error=stream_err,
                              limped=True, ticks=i)
            break
        last_q_robot_cmd = q_robot_cmd.copy()
        last_q_policy_cmd = q_safe.copy()
        if pending_seen:
            _reconcile_safety_command_anchor(safety, q_safe)
        elif action is not None:
            prev_action = action.copy()
        if not _stream_state_is_stale(state_robot):
            last_good_stream_state = state_robot
        state = _state_for_policy_frame(state_robot, joint_frame)
        if state.servo_current is not None:
            max_cur = max(max_cur,
                          float(np.max(np.abs(state.servo_current))))
        tilt_rel_max = max(
            tilt_rel_max,
            abs(state.imu_roll - tilt_ref0[0]) * RAD2DEG,
            abs(state.imu_pitch - tilt_ref0[1]) * RAD2DEG)
        service_s = max(
            0.0, time.monotonic() - tick_t0)
        lag_s = float(stream_timing.get("lag_s") or 0.0)
        late_s = max(lag_s, service_s - timing.policy_dt)
        if late_s > _timing_late_grace(timing.policy_dt):
            consecutive_late += 1
        else:
            consecutive_late = 0
        runner_timing = {
            "service_s": service_s,
            "period_s": timing_stats.cadence.last_period_s,
            "obs_s": obs_s,
            "policy_s": policy_s,
            "safety_s": safety_s,
            "write_s": float(stream_timing.get("write_s") or 0.0),
            "read_s": float(stream_timing.get("read_s") or 0.0),
            "lag_s": lag_s,
        }
        runner_timing.update(_policy_cpu_timing(
            active_policy if uses_policy else None, policy_s, policy_thread_cpu_s))
        timing_stats.add(runner_timing)
        timing_error = _drive_timing_trip_reason(
            active, hold_policy, i, timing, late_s, consecutive_late,
            uses_policy=uses_policy,
            ticks_since_switch=(None if model_switch_tick is None
                                else i - model_switch_tick))
        # Hold-68 obs would misalign the fixed walk-wide obs columns —
        # blank them for those ticks (walk replay parity is what the
        # offline contract needs).
        obs_for_log = (obs if obs is not None and len(obs) == elog.obs_dim
                       else None)
        display_active = (
            "waiting" if waiting_for_drive_command else
            "arming" if moving_requested and not moving
            and stopping is None else active)
        elog.tick(t, state, None if pending_seen else action,
                  q_safe, goal, vx_r, vy_r, max_cur,
                  obs=None if pending_seen else obs_for_log,
                  phase=("stopping" if stopping else display_active),
                  rot60_k=(canon.k if canon is not None
                           and active == "walk" else None),
                  runner_timing=runner_timing,
                  walk_engaged=(active == "walk" and uses_policy
                                and walk_has_engaged),
                  learned_policy_active=uses_policy,
                  bus_write_due=write_due)
        snap = {
            "t_s": round(t, 1), "model": display_active,
            "vx_ref": round(vx_r, 3), "vy_ref": round(vy_r, 3),
            "wz_ref": round(wz_r, 3),
            "vx_cmd": round(vx_t, 3), "vy_cmd": round(vy_t, 3),
            "wz_cmd": round(wz_t, 3),
            "height_ref_mm": round(height_ref * 1000.0, 1),
            "height_live": height_can_track,
            "height_returning": height_returning,
            "waiting_for_drive_command": waiting_for_drive_command,
            "learned_policy_active": uses_policy,
            "walk_has_engaged": walk_has_engaged,
            "walk_arming": bool(moving_requested and not moving),
            "roll_deg": round((state.imu_roll - tilt_ref0[0]) * RAD2DEG,
                              1),
            "pitch_deg": round((state.imu_pitch - tilt_ref0[1])
                               * RAD2DEG, 1),
            "max_current_a": round(max_cur, 2),
            "stale_stream_ticks": stale_stream_ticks,
            "stale_stream_samples": stale_stream_samples,
            "rot60_k": canon.k if canon is not None else None,
            "stopping": stopping, "overruns": overruns,
            "drive_write_hz": round(inner_hz, 3),
            "measured_loop_hz": (
                round(timing_stats.cadence.measured_hz, 3)
                if timing_stats.cadence.measured_hz is not None else None),
            "drive_write_due": bool(write_due),
            "timing_ms": {
                "service": round(service_s * 1000.0, 3),
                "read": round(runner_timing["read_s"] * 1000.0, 3),
                "lag": round(lag_s * 1000.0, 3),
            },
        }
        cmd.publish(snap)
        if timing_error:
            held, recovery_limped = resolve_stream_loss_hold(
                last_written_q_robot_cmd)
            result.update(
                ok=False, error=timing_error,
                held_pose=held, limped=recovery_limped, ticks=i,
                timing=timing_stats.summary())
            err_snap = {"level": "error", "error": timing_error,
                        "msg": timing_error, **snap}
            cmd.publish(err_snap)
            on_progress(err_snap)
            break
        if i % progress_every == 0:
            drive_msg = (f"drive waiting t={t:5.1f}s "
                         "no joystick/key command received "
                         if waiting_for_drive_command
                         else f"drive {display_active} t={t:5.1f}s "
                              f"v=({vx_r * 1000:+.0f},"
                              f"{vy_r * 1000:+.0f})mm/s "
                              f"wz={wz_r:+.2f}rad/s ")
            on_progress({
                "msg": (drive_msg
                        + (f"h={height_ref * 1000:+.0f}mm "
                           if height_ref else "")
                        + f"maxI={max_cur:.2f}A"
                        + (f" · {stopping}" if stopping else "")),
                **snap})
        i += 1
        t = i * timing.policy_dt

    active_stopped_monotonic_s = time.monotonic()
    result["active_wall_time_s"] = (
        max(0.0, active_stopped_monotonic_s - walk_active_monotonic_s)
        if walk_active_monotonic_s is not None else 0.0)

    # Keep the same estimator through the read-only observation tail.
    TAIL_S = 3.0
    tail_tilt_samples: list[float] = []
    for k in range(int(TAIL_S * 10)):
        time.sleep(0.1)
        try:
            state_robot = est.update()
            state = _state_for_policy_frame(state_robot, joint_frame)
        except Exception:
            break
        if state is None or not state.bus_ok:
            break
        tail_tilt_samples.append(max(
            abs(state.imu_roll - tilt_ref0[0]) * RAD2DEG,
            abs(state.imu_pitch - tilt_ref0[1]) * RAD2DEG))
        elog.tick(t + (k + 1) * 0.1, state, None, None, None,
                  0.0, 0.0, max_cur, phase="tail")

    tail_tilt = _tail_tilt_summary(tail_tilt_samples)

    result.update(
        duration_s=round(t, 1),
        max_current_a=round(max_cur, 2), overruns=overruns,
        policy_hz=timing.policy_hz,
        runner_config_hz=timing.runner_config_hz,
        policy_rate_adapted=timing.adapted,
        inner_hz=inner_hz, inner_steps=inner_steps,
        drive_write_hz=inner_hz,
        drive_write_requested_hz=inner_hz,
        drive_write_every_ticks=1,
        walk_command_received=first_drive_command_logged,
        walk_has_engaged=walk_has_engaged,
        max_delta_q_deg=round(max_dq_deg, 4),
        max_delta_q_deg_explicit=max_dq_explicit,
        write_speed=write_speed, write_acc=write_acc,
        stale_stream_samples=stale_stream_samples,
        stale_stream_ticks=stale_stream_ticks,
        stale_stream_bursts=stale_stream_bursts,
        max_stale_stream_ticks_seen=max_stale_stream_ticks_seen,
        first_stale_stream_at_s=(round(first_stale_at_s, 3)
                                 if first_stale_at_s is not None else None),
        last_stale_stream_at_s=(round(last_stale_at_s, 3)
                                if last_stale_at_s is not None else None),
        max_stale_stream_ticks=PERSISTENT_DRIVE_STREAM_STALE_TICKS,
        transport="step_all",
        timing=timing_stats.summary(),
        # scheduler outcome of this loop's thread (set by _control_loop_realtime)
        realtime=control_loop_rt_status(),
        tilt_ref_deg=[round(tilt_ref0[0] * RAD2DEG, 2),
                      round(tilt_ref0[1] * RAD2DEG, 2)],
        tilt_rel_max_deg=round(tilt_rel_max, 1),
        tail_s=TAIL_S,
        **tail_tilt,
        fell=bool(tilt_rel_max > TAIL_FALL_TILT_DEG
                  or tail_tilt["tail_fell"]),
    )
    debug.attach(result)
    result["log"] = elog.close(result)
    debug.event("episode_complete", result=result)
    debug.close(result)
    return result


def run_drive_session(drive, cmd: DriveCommand, *, on_progress=None,
                      abort_check=None, rot60: bool = True,
                      walk_weights: Path | None = None,
                      hold_weights: Path | None = None,
                      allow_step_stand_start: bool = False,
                      velocity_filter_alpha: float | None = None,
                      active_duration_s: float | None = None,
                      hold_mode: str = "policy") -> dict:
    """Exception-safe public wrapper for a persistent drive session."""
    require_bus_available(getattr(drive, "bus", None))
    try:
        with _control_loop_realtime():
            result = _run_drive_session_impl(
                drive, cmd, on_progress=on_progress,
                abort_check=abort_check, rot60=rot60,
                walk_weights=walk_weights, hold_weights=hold_weights,
                allow_step_stand_start=allow_step_stand_start,
                velocity_filter_alpha=velocity_filter_alpha,
                active_duration_s=active_duration_s, hold_mode=hold_mode)
        if isinstance(result, dict):
            result.setdefault("realtime", control_loop_rt_status())
        return result
    finally:
        _stop_active_async_samplers()
