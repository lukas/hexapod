"""Offline factorial probe of a walk actor's deployed observation pipeline.

This runs only simulation. It distinguishes privileged velocity, true joint
velocity, and the robot's reference-copy / filtered encoder observations.
Reports include plateau travel and joint motion, not just survival/height.
Sensor mounting, contact, and actuator calibration remain sim-to-real limits.

``--duration-s 3 --gait-metrics --emit-measured-entry NEW_POLICY`` adds the
bounded admission path: three held warmup intervals, exactly 150 actor ticks,
then 50 held-target ticks. It requires ``--attitude-calibrated`` and an explicit
``--grounding-module /path/to/reviewed/grounding_probe.py``; that existing
module owns contact/slip measurements. Input files and evaluator code are
hashed into the report. A failed evaluation leaves its report and emits no
policy. Source weights/lineage are preserved; no upload or hardware action
occurs. A caller's attestation is not a new physical calibration measurement.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import importlib.util
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
import tempfile
from types import SimpleNamespace

import numpy as np

from hexapod_core.joint_frame import (robot_abs_rad_to_mujoco_rel_rad,
                                      walk_start_pose_degrees)
from rl_move.action_decoder import JointActionDecoder


def deployed_walk_config(training: dict, runtime: dict, meta: dict, *,
                         write_hz: float, snapshot_hz: float) -> dict:
    """Build an explicit CPU observation replay; never inherit true qdot."""
    JointActionDecoder.from_meta(meta)
    hz = float(meta["training_hz"])
    if (not np.isfinite(hz) or hz <= 0 or meta["control_hz"] != hz
            or not 0 < write_hz <= hz or not 0 < snapshot_hz <= hz):
        raise ValueError("explicit policy/write/snapshot rates must fit the CPU policy grid")
    cfg = copy.deepcopy(training)
    cfg["control"] = {**runtime["control"], "hz": hz, "inner_hz": hz}
    cfg["obs"] = copy.deepcopy(runtime["obs"])
    cfg["obs"]["joint_reference"] = "walk_start"
    cfg["safety"] = copy.deepcopy(runtime["safety"])
    cfg["sensing"] = copy.deepcopy(runtime["sensing"])
    cfg["velocity_filter"] = copy.deepcopy(runtime["velocity_filter"])
    cfg.setdefault("goal", {})["walk_obs_body_vel"] = 2.0
    cfg.setdefault("bus", {}).update(write_speed=meta["bus_write_speed"],
                                      write_acc=meta["bus_write_acc"])
    from linux_control.rl_policy import (
        _apply_policy_envelope, _policy_safety_max_delta_q_deg, WALK_MAX_TILT_DEG)
    from rl_move.safety import SafetyLayer
    policy = SimpleNamespace(meta=meta)
    dq, explicit = _policy_safety_max_delta_q_deg(policy, runtime, hz)
    if not explicit:
        raise ValueError("probe requires an explicit policy slew contract")
    cfg["safety"].update(max_delta_q_deg=dq, max_roll_deg=WALK_MAX_TILT_DEG,
                         max_pitch_deg=WALK_MAX_TILT_DEG)
    gate = SafetyLayer(cfg)
    hip, knee = _apply_policy_envelope(gate, policy, host="hexapod2")
    cfg["safety"].update(hip_min_deg=hip, knee_hinge_max_deg=knee)
    cfg["transport"] = {
        "enabled": True, "write_hz": float(write_hz),
        "snapshot_hz": float(snapshot_hz),
        "velocity_alpha": float(runtime["velocity_filter"]["alpha"]),
        "velocity_max_jump_rad": float(runtime["velocity_filter"]["max_jump_rad"]),
        "attitude_alpha": float(runtime["sensing"]["attitude_alpha"])}
    require_deployed_observations(cfg)
    return cfg


def require_deployed_observations(cfg: dict) -> None:
    """Reject a claimed deployed replay that retains privileged observations."""
    from .deployed_transport import DeployedTransport
    reference = cfg.get("obs", {}).get("joint_reference")
    persistent = cfg.get("evaluation", {}).get("controller_mode") == "persistent-drive"
    if reference != ("drive_entry" if persistent else "walk_start"):
        raise ValueError("deployed replay requires the canonical walk-start observation reference")
    if cfg.get("goal", {}).get("walk_obs_body_vel") != 2.0:
        raise ValueError("deployed replay must use command-reference velocity, not privileged body velocity")
    section = cfg.get("transport", {})
    required = {"enabled", "write_hz", "snapshot_hz", "velocity_alpha",
                "velocity_max_jump_rad", "attitude_alpha"}
    # --cfg-set parses the explicit numeric switch as 1.0; it has the
    # same meaning as JSON true. Strings such as "false" are not enabled.
    if not required <= section.keys() or section["enabled"] not in (True, 1.0):
        raise ValueError("deployed replay requires explicit encoder/attitude filtering and acquisition rates")
    if DeployedTransport.from_cfg(cfg, float(cfg["control"]["hz"])) is None:
        raise ValueError("deployed replay cannot use true simulator joint velocity")


def motion_metrics(trace: list[dict], duration_s: float) -> dict:
    """Separate sustained plateau motion from startup displacement."""
    t = np.array([r["t_s"] for r in trace])
    q = np.array([r["command_deg"] for r in trace])
    xy = np.array([r["body_xy_m"] for r in trace])
    result = {}
    for name, lo in (("plateau", 2.), ("last_plateau_second", duration_s - 2.)):
        select = (t >= lo) & (t < duration_s - 1.)
        if select.sum() < 2:
            result[name] = None
            continue
        delta = xy[select][-1] - xy[select][0]
        result[name] = {"samples": int(select.sum()),
                        "displacement_xy_m": delta.tolist(),
                        "displacement_m": float(np.linalg.norm(delta)),
                        "max_command_range_deg": float(np.ptp(q[select], axis=0).max())}
    return result


def initial_model_attitude(body_roll_deg: float, body_pitch_deg: float,
                           provenance: str) -> tuple[np.ndarray, dict]:
    """Require a caller-owned placement assumption, never an old IMU flag."""
    rp = np.asarray([body_roll_deg, body_pitch_deg], dtype=float)
    if not np.all(np.isfinite(rp)) or not str(provenance).strip():
        raise ValueError("initial model attitude needs finite roll/pitch and explicit provenance")
    return np.deg2rad(rp), {"roll_deg": float(rp[0]), "pitch_deg": float(rp[1]),
                           "provenance": str(provenance).strip()}


def initial_motor_goal(initial_hold: dict) -> np.ndarray:
    """Accept an explicit preflight goal record, never infer it from encoders."""
    q = np.asarray(initial_hold.get("goal_deg"), dtype=float)
    if (initial_hold.get("source") not in ("measured_preload", "mcu_acknowledged_commands", "servo_register_readback")
            or q.shape != (18,) or not np.all(np.isfinite(q))):
        raise ValueError("initial_hold needs an explicit source and 18 finite goal_deg values")
    return np.deg2rad(q)


class _PreparedEpisode:
    """Feed the existing gait evaluator an explicitly prepared reset once."""
    def __init__(self, env, obs, info):
        self._env, self._reset = env, (obs, info)

    def __getattr__(self, name):
        return getattr(self._env, name)

    def reset(self):
        if self._reset is None:
            raise RuntimeError("prepared gait episode can only reset once")
        result, self._reset = self._reset, None
        return result


class _FiniteWalkActor:
    """After the bounded command, preserve the final motor goal explicitly."""
    def __init__(self, actor, env, duration_s):
        self.actor, self.env, self.duration_s = actor, env, duration_s
        self.held_goal = None
        self.actor_ticks = self.hold_ticks = 0

    def reset(self):
        self.held_goal = None
        self.actor_ticks = self.hold_ticks = 0
        if hasattr(self.actor, "reset"):
            self.actor.reset()

    def predict(self, obs, deterministic=True):
        if self.env._step_i * self.env.dt >= self.duration_s - 1e-9:
            self.hold_ticks += 1
            if self.held_goal is None:
                self.held_goal = self.env._cmd.copy()
            return self.env._prev_action.copy(), None
        self.actor_ticks += 1
        return self.actor.predict(obs, deterministic=deterministic)


def episode_window_metrics(trace: list[dict], duration_s: float,
                           vx: float, vy: float) -> dict:
    """Measure actual motion/smoothness separately during starting and stopping."""
    t = np.asarray([r["t_s"] for r in trace])
    speed = float(np.hypot(vx, vy))
    direction = np.asarray([vx, vy]) / speed if speed else np.zeros(2)
    result = {}
    for name, lo, hi in (("starting", 0., 1.),
                          ("plateau", 2., duration_s - 1.),
                          ("stopping", duration_s - 1., duration_s),
                          ("stopped", duration_s, duration_s + 1.)):
        rows = [r for r, use in zip(trace, (t >= lo) & (t < hi)) if use]
        if len(rows) < 3:
            result[name] = None
            continue
        xy = np.asarray([r["body_xy_m"] for r in rows])
        cmd = np.asarray([r["command_deg"] for r in rows])
        gyro = np.rad2deg([r["imu_gyro_rad_s"] for r in rows])
        delta = xy[-1] - xy[0]
        result[name] = {
            "samples": len(rows),
            "displacement_m": float(np.linalg.norm(delta)),
            "along_command_m": float(delta @ direction),
            "cross_command_m": float(delta @ np.asarray([-direction[1], direction[0]])),
            "gyro_rms_dps": float(np.sqrt(np.mean(np.sum(gyro**2, axis=1)))),
            "command_delta_rms_deg_tick": float(np.sqrt(np.mean(np.diff(cmd, axis=0)**2))),
            "command_accel_rms_deg_tick2": float(np.sqrt(np.mean(np.diff(cmd, n=2, axis=0)**2))),
            "max_command_range_deg": float(np.ptp(cmd, axis=0).max())}
    return result


def seed_initial_motor_target(env, q_goal: np.ndarray) -> None:
    """Set command history/profile/actuators/slew, preserving physical qpos."""
    q_goal = np.asarray(q_goal, dtype=float)
    qm_goal = robot_abs_rad_to_mujoco_rel_rad(q_goal)
    env._cmd = q_goal.copy()
    env._profile.reset(qm_goal)
    env.data.ctrl[env._pos_act] = qm_goal
    env.safety.set_nominal(q_goal)


def place_encoder_hold(env, q_encoder: np.ndarray, q_goal: np.ndarray) -> dict:
    """Reconstruct the measured encoder/held-goal pair, not an equilibrium.

    Use only after reset has installed this episode's actuator parameters.
    Body attitude/floor placement remain explicit caller assumptions. No
    settling, parameter fitting, goal rebasing, or admission widening occurs.
    """
    import mujoco
    from .servo_model import deadband_position_target
    enc = robot_abs_rad_to_mujoco_rel_rad(q_encoder)
    goal = robot_abs_rad_to_mujoco_rel_rad(q_goal)
    if not np.all(np.isfinite(np.r_[enc, goal])):
        raise ValueError("encoder hold requires finite measured angles and held goals")
    kp = env.model.actuator_gainprm[env._pos_act, 0]
    db = env._profile.deadband_rad
    physical = enc.copy()
    if env._struct_comp is not None:
        ranges = env.model.actuator_forcerange[env._pos_act]
        if (env._struct_comp_k is None or not np.allclose(ranges[:, 0], -ranges[:, 1])
                or not np.all(env.model.actuator_forcelimited[env._pos_act])
                or not np.all(env.model.actuator_gear[env._pos_act, 0] == 1.)):
            raise ValueError("encoder hold requires sampled compliance and unit-gear "
                             "position actuators with symmetric torque limits")
        physical = env._struct_comp.physical_q_from_reported(
            enc, goal, kp_effective=kp, deadband_rad=db,
            torque_limit_nm=ranges[:, 1], k=env._struct_comp_k)
    env._place_at_plant(physical)
    seed_initial_motor_target(env, q_goal)
    env.data.ctrl[env._pos_act] = deadband_position_target(physical, goal, db)
    mujoco.mj_forward(env.model, env.data)
    reported = physical
    if env._struct_comp is not None:
        reported = env._struct_comp.reported_q(
            physical, env.data.qfrc_actuator[env._vadr], k=env._struct_comp_k)
    residual = float(np.max(np.abs(reported - enc)))
    if residual > 1e-9:
        raise ValueError(f"encoder reconstruction residual {residual:g} rad; "
                         "actuator law does not match the offline inverse")
    return {"method": "series_encoder_inverse_v1",
            "measured_encoder_robot_abs_deg": np.rad2deg(q_encoder).tolist(),
            "held_goal_robot_abs_deg": np.rad2deg(q_goal).tolist(),
            "physical_mujoco_rel_deg": np.rad2deg(physical).tolist(),
            "max_encoder_residual_rad": residual,
            "equilibrium_claimed": False}


def source_record(path: Path) -> dict:
    return {"path": str(path.resolve()),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def load_grounding_metrics(path: Path):
    """Use the reviewed offline grounding implementation, never a new slip metric."""
    spec = importlib.util.spec_from_file_location("rl_move.sim._entry_grounding", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, "LoadedFootMetrics", None)) or not callable(getattr(module, "contacts", None)):
        raise ValueError("grounding module must provide LoadedFootMetrics and contacts")
    return module


def _install_imu_sensor_rotation(env, body_to_sensor: np.ndarray) -> None:
    """Rotate both raw IMU vectors once, before the existing sensor filter."""
    rotation = np.asarray(body_to_sensor, dtype=float).copy()
    if (rotation.shape != (3, 3) or not np.isfinite(rotation).all()
            or not np.allclose(rotation.T @ rotation, np.eye(3), rtol=0, atol=1e-10)
            or not np.isclose(np.linalg.det(rotation), 1., rtol=0, atol=1e-10)):
        raise ValueError("sensor mounting requires a finite proper 3x3 rotation")
    acquire = env._deployed_transport.acquire
    def mounted(raw, *, accel_tilt=None):
        return acquire(replace(raw, imu_accel=rotation @ raw.imu_accel,
                               imu_gyro=rotation @ raw.imu_gyro), accel_tilt=None)
    env._deployed_transport.acquire = mounted


def install_measured_imu_mount(env, feedback: dict) -> dict:
    """Match saved sensor tilt to the explicitly calibrated model attitude.

    This is the same gravity-aligned mount reconstruction used by the S5
    runtime replay. Gravity cannot identify sensor yaw; zero relative yaw is
    an explicit remaining assumption, not a claim of measured calibration.
    """
    from .domain_rand import _rot_rpy
    sensor = np.deg2rad([feedback["roll_deg"], feedback["pitch_deg"]])
    if not np.isfinite(sensor).all() or np.max(np.abs(sensor)) > np.deg2rad(8.):
        raise ValueError("measured entry requires finite sensor tilt within eight degrees")
    mount = env.data.xmat[env._chassis_bid].reshape(3, 3).T @ _rot_rpy(*sensor, 0.)
    _install_imu_sensor_rotation(env, mount.T)
    return {"body_to_sensor_rotation": mount.T.tolist(),
            "source_sensor_tilt_deg": np.rad2deg(sensor).tolist(),
            "sensor_yaw_alignment": "assumed zero; gravity alone cannot identify yaw"}


def measured_warmup(env, anchor_deg, radius_deg: float) -> dict:
    """Replay three 50Hz held intervals without rebasing encoder or goal."""
    from linux_control.rl_policy import _measured_walk_geometry
    held = env._cmd.copy()
    samples = []
    for _ in range(3):
        env._advance()
        env._state = env._read_state()
        state = env._state
        q = np.rad2deg(state.joint_position)
        tilt = np.rad2deg([state.imu_roll, state.imu_pitch])
        gyro = np.rad2deg(state.imu_gyro)
        _measured_walk_geometry(q, env.safety)
        samples.append({"simulation_time_s": float(env.data.time), "q_deg": q.tolist(),
                        "tilt_deg": tilt.tolist(), "gyro_dps": gyro.tolist(),
                        "pose_error_deg": float(np.max(np.abs(q - anchor_deg)))})
    passed = all(np.isfinite(np.r_[s["q_deg"], s["tilt_deg"], s["gyro_dps"]]).all()
                 and s["pose_error_deg"] <= radius_deg
                 and max(abs(v) for v in s["tilt_deg"]) <= 8.
                 and max(abs(v) for v in s["gyro_dps"]) <= 30. for s in samples)
    passed &= np.array_equal(env._cmd, held)
    # Runtime captures both references AFTER its three held samples.
    env._tilt_ref0 = (env._state.imu_roll, env._state.imu_pitch)
    env.safety.set_tilt_reference(*env._tilt_ref0)
    return {"passed": bool(passed), "samples": samples, "held_goal_unchanged": bool(np.array_equal(env._cmd, held)),
            "scope": "three modeled held intervals; real bus freshness is checked independently by runtime"}


@contextmanager
def observe_measured_substeps(env, shared):
    """Observe the existing rollout at every physics step without changing it."""
    import mujoco
    from unittest.mock import patch
    from hexapod_core.hardware_envelope import clip_robot_abs, stops_for
    from hexapod_core.joint_frame import mujoco_rel_rad_to_robot_abs_rad
    from rl_move.robot_state import over_current_reading
    from collections import deque
    metric = shared.LoadedFootMetrics()
    stats = {"physics_substeps": 0, "control_ticks": 0,
             "warmup_ticks": 0,
             "self_contact_substeps": 0, "envelope_ok": True,
             "max_body_tilt_deg": 0., "max_runtime_trip_current_a": 0.}
    tail = deque(maxlen=max(1, round(.5 / env.model.opt.timestep)))
    real_step, control_step = mujoco.mj_step, env.step
    def physics(model, data, *args, **kwargs):
        real_step(model, data, *args, **kwargs)
        if model is not env.model:
            return
        feet, body, collisions = shared.contacts(env)
        metric.add(data.xpos[env._pad_bids], feet, body)
        tail.append((data.xpos[env._pad_bids].copy(), feet.copy(), float(body)))
        q = mujoco_rel_rad_to_robot_abs_rad(data.qpos[env._qadr])
        stats["physics_substeps"] += 1
        stats["self_contact_substeps"] += int(collisions > 0)
        stats["envelope_ok"] &= bool(np.allclose(q, clip_robot_abs(
            q, *stops_for("hexapod2"), radians=True), rtol=0, atol=1e-8))
        tilt = float(np.max(np.abs(np.rad2deg(env._true_roll_pitch()))))
        if not np.isfinite(tilt):
            raise ValueError("non-finite physics tilt")
        stats["max_body_tilt_deg"] = max(stats["max_body_tilt_deg"], tilt)
    def tick(action):
        result = control_step(action)
        stats["control_ticks"] += 1
        current = float(np.max(np.abs(over_current_reading(env._state))))
        if not np.isfinite(current):
            raise ValueError("non-finite runtime trip current")
        stats["max_runtime_trip_current_a"] = max(stats["max_runtime_trip_current_a"], current)
        return result
    with patch.object(mujoco, "mj_step", physics), patch.object(env, "step", tick):
        yield stats
    stats.update(metric.report())
    stats["expected_substeps"] = (stats["control_ticks"] + stats["warmup_ticks"]) * env._substeps
    stats["current_scope"] = "unchanged runtime control-tick current trip; not a calibrated hardware current bound"
    if tail:
        from .balance_helpers import valid_plant
        from .compare_standup import CONTACT_N
        pads = np.asarray([row[0] for row in tail])
        body = float(np.mean([row[2] for row in tail]))
        valid, detail = valid_plant(
            pad_clear_m=pads[:, :, 2].mean(axis=0) - env._pad_z_ref,
            feet_xy=pads[-1, :, :2], com_xy=env.data.subtree_com[0, :2],
            roll_rad=env._state.imu_roll, pitch_rad=env._state.imu_pitch,
            height_err_m=float(env.data.xpos[env._chassis_bid, 2] - env._z0),
            footprint_err_m=env._curl_dist(),
            max_current_a=float(np.max(np.abs(env._state.servo_current))))
        stats["endpoint"] = {"valid_plant": bool(valid and body <= CONTACT_N),
                             "plant_checks": {k: v.item() if isinstance(v, np.generic) else v
                                              for k, v in detail.items()},
                             "mean_body_floor_force_n": body,
                             "mean_foot_force_n": np.mean([row[1] for row in tail], axis=0).tolist()}


def measured_entry_failures(report: dict) -> list[str]:
    """Keep bounded admission separate from plateau locomotion certification."""
    from .lower_sim import SLIP_GATE_MM
    from .train_ppo_sim import CANARY_WALK_PROG_MIN
    from linux_control.rl_policy import WALK_MAX_TILT_DEG
    failures = []
    if report.get("command", {}).get("duration_s") != 3.:
        failures.append("admission requires an actually evaluated three-second command")
    if report.get("tail_mode") != "hold_last_target":
        failures.append("admission requires the one-second held-goal tail")
    if report.get("calibrated_attitude_attested") is not True:
        failures.append("explicit calibrated model-attitude attestation is required")
    cases = report.get("cases", [])
    if len(cases) != 1 or not cases[0].get("deployed_observation_pipeline"):
        return failures + ["admission requires exactly one deployed-observation case"]
    case = cases[0]
    if case.get("warmup", {}).get("passed") is not True:
        failures.append("held-source warmup left the measured admission domain")
    if case.get("terminated") or case.get("reason") or case.get("execution") != {"actor_ticks": 150, "hold_ticks": 50}:
        failures.append("incomplete or terminated 150-actor/50-hold-tick evaluation")
    gait = case.get("gait", {})
    progress = gait.get("progress_ratio")
    if (gait.get("success") is not True or gait.get("gait_valid") is not True
            or gait.get("sacrificed_legs") != [] or not isinstance(progress, (int, float))
            or not np.isfinite(progress) or progress < CANARY_WALK_PROG_MIN):
        failures.append("existing gait/progress gates failed")
    sub = case.get("substeps", {})
    slip = sub.get("worst_loaded_slip_mm", float("inf"))
    tilt = sub.get("max_body_tilt_deg", float("inf"))
    if (sub.get("control_ticks") != 200 or sub.get("warmup_ticks") != 3 or not sub.get("physics_substeps")
            or sub.get("physics_substeps") != sub.get("expected_substeps")
            or sub.get("envelope_ok") is not True or sub.get("self_contact_substeps") != 0
            or not np.isfinite(slip) or slip > SLIP_GATE_MM
            or not np.isfinite(tilt) or tilt > WALK_MAX_TILT_DEG):
        failures.append("full-substep contact, slip, envelope or tilt gate failed")
    if sub.get("endpoint", {}).get("valid_plant") is not True:
        failures.append("held endpoint is not a supported valid plant")
    return failures


def export_measured_entry(policy_path: Path, report_path: Path, output: Path,
                          *, radius_deg: float = .5) -> dict:
    """Bind the completed evidence and validate with the hardware contract."""
    from linux_control.rl_policy import (
        measured_walk_entry, _policy_timing, _policy_bus_profile,
        _policy_safety_max_delta_q_deg)
    report = json.loads(report_path.read_text())
    failures = measured_entry_failures(report)
    if failures:
        raise ValueError("measured entry refused: " + "; ".join(failures))
    if radius_deg != report.get("entry_radius_deg"):
        raise ValueError("entry radius differs from the evaluated warmup tolerance")
    if source_record(policy_path)["sha256"] != report["policy_sha256"]:
        raise ValueError("source policy changed after evaluation")
    sources = report["sources"]
    if not {"feedback", "initial_hold", "training_config", "runtime_config", "grounding_module"} <= sources.keys():
        raise ValueError("evaluation is missing required input provenance")
    for name, record in sources.items():
        if source_record(Path(record["path"])) != record:
            raise ValueError(f"{name} source changed after evaluation")
    feedback = json.loads(Path(sources["feedback"]["path"]).read_text())
    hold = json.loads(Path(sources["initial_hold"]["path"]).read_text())
    hold = hold.get("initial_hold", hold)
    if feedback != report["initial_feedback"] or hold != report["initial_hold"]:
        raise ValueError("evaluated encoder/held-goal sources do not match the recorded inputs")
    artifact = json.loads(policy_path.read_text())
    meta = artifact["meta"]
    policy = SimpleNamespace(meta=meta)
    hz = _policy_timing(policy).policy_hz
    speed, acc = _policy_bus_profile(policy, {})
    dq, _ = _policy_safety_max_delta_q_deg(policy, {}, hz)
    entry = {"version": 2, "mode": "walk",
             "q_anchor_deg": [j["deg"] for j in feedback["joints"]],
             "q_radius_deg": radius_deg, "max_tilt_deg": 8.,
             "initial_hold": {"source": hold["source"],
                              "q_anchor_deg": hold["goal_deg"], "q_radius_deg": radius_deg},
             "command": report["command"],
             "policy_contract": {"obs_dim": meta["obs_dim"], "training_hz": hz,
                 "write_speed": speed, "write_acc": acc, "max_delta_q_deg": dq,
                 "action_decoder": JointActionDecoder.from_meta(meta).contract},
             "source_policy_sha256": report["policy_sha256"],
             "evaluation_sha256": source_record(report_path)["sha256"],
             "evaluation_path": str(report_path.resolve()), "sources": sources,
             "calibrated_attitude_attested": True,
             "hardware_ready": False,
             "coverage": "nominal measured encoder/held-goal pair; tolerance box is not exhaustively certified"}
    meta["measured_walk_entry"] = entry
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError("preserve existing admission artifact; choose a new output")
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        candidate = Path(scratch) / "candidate.json"
        candidate.write_text(json.dumps(artifact, indent=2, allow_nan=False) + "\n")
        measured_walk_entry(candidate)  # one canonical admission contract
        candidate.rename(output)
    return entry


class _PersistentDriveActor:
    """Nominal synchronous drive ticks using the hardware observation contract."""
    def __init__(self, model, env, vx: float, vy: float):
        from rl_move.drive_entry import capture_drive_reference
        self.model, self.env, self.vx, self.vy = model, env, vx, vy
        self.q_nom = capture_drive_reference(env._state.joint_position)
        env._q_nom = self.q_nom.copy()
        env.safety.set_nominal(self.q_nom)
        env._prev_action[:] = env._prev_prev_action[:] = 0.
        self.phase = 0.
        self.observations = []

    def predict(self, ignored_obs, deterministic=True):
        from linux_control.rl_policy import _walk_obs_tail, _walk_phase_runs
        from rl_move.env import TaskGoal, build_obs
        base = build_obs(self.env.cfg, self.env._state, self.q_nom,
                         self.env._prev_action, goal=TaskGoal(),
                         tilt_ref=self.env._tilt_ref0)
        meta = self.model.meta
        obs = np.concatenate([base, _walk_obs_tail(
            meta["obs_dim"], self.vx, self.vy, self.phase, 0.)]).astype(np.float32)
        self.observations.append(obs.copy())
        action = self.model.act(obs)
        if _walk_phase_runs(meta["obs_dim"], self.vx, self.vy, 0.,
                phase_run_on_yaw=bool(float(meta.get("walk_phase_run_on_yaw", 0.)))):
            self.phase = (self.phase + 2. * np.pi * float(meta["phase_hz"])
                          * self.env.dt) % (2. * np.pi)
        return action, None

    def proposed_target(self, action):
        from linux_control.rl_policy import DRIVE_WALK_ACTION_RAMP_S
        from rl_move.drive_entry import blend_drive_target
        last = self.q_nom if self.env._step_i == 0 else self.env._cmd
        return blend_drive_target(last, self.model.action_decoder.decode(action),
                                  self.env._step_i * self.env.dt,
                                  DRIVE_WALK_ACTION_RAMP_S)


def _install_drive_reference(env):
    """Own the evaluator-only reference before reset validates its first obs.

    Reset initially supplies its nominal reference; engagement replaces it
    with the reported encoder pose. The ordinary environment's strict
    reference validation remains unchanged for every other controller.
    """
    env._observation_q_nom = lambda: env._q_nom


def run_persistent_drive(policy_path: Path, training: dict, runtime: dict, *,
                         out: Path, duration_s: float, vx: float, vy: float,
                         grounding_module: Path,
                         sensor_mount_yaw_deg: float | None = None) -> dict:
    """Closed-loop obs-75 drive with nominal support; no measured-state claim."""
    from linux_control.rl_policy import (NumpyPolicy, _drive_clamp_translation,
                                         _policy_walk_speed_band)
    from .eval_checkpoint import run_episode
    from .servo_model import SimServoParams
    from .walk_task import SimHexapodJointWalkEnv
    if sensor_mount_yaw_deg is not None and not np.isfinite(sensor_mount_yaw_deg):
        raise ValueError("sensor-mount-yaw-deg must be finite")
    model = NumpyPolicy(policy_path)
    if model.meta["obs_dim"] != 75 or "phase_hz" not in model.meta:
        raise ValueError("persistent-drive probe currently requires an explicit obs-75 phase actor")
    if not np.isfinite(duration_s) or duration_s < 3.:
        raise ValueError("persistent-drive duration must be finite and at least three seconds")
    lo, hi = _policy_walk_speed_band(model)
    if not np.allclose(_drive_clamp_translation(vx, vy, lo, hi), (vx, vy), rtol=0, atol=1e-12):
        raise ValueError("persistent-drive command must already lie in the policy's trained speed band")
    cfg = deployed_walk_config(training, runtime, model.meta, write_hz=50., snapshot_hz=50.)
    if float(cfg["control"]["hz"]) != 50.:
        raise ValueError("persistent-drive probe currently requires a 50 Hz policy")
    cfg["evaluation"] = {"controller_mode": "persistent-drive", "entry_mode": "nominal"}
    mounting = None
    if sensor_mount_yaw_deg is not None:
        from .domain_rand import _rot_rpy
        mount = _rot_rpy(0., 0., np.deg2rad(sensor_mount_yaw_deg))
        cfg["evaluation"]["sensor_mount_yaw_deg"] = float(sensor_mount_yaw_deg)
        mounting = {"hypothesis": "fixed pure-yaw sensor mounting",
                    "sensor_to_body_yaw_deg": float(sensor_mount_yaw_deg),
                    "sensor_to_body_rotation": mount.tolist(),
                    "body_to_sensor_rotation": mount.T.tolist(),
                    "installed_before_nominal_reset": True,
                    "caveat": "An empirical 2D tilt map does not validate this 3D gyro mounting."}
    cfg["obs"]["joint_reference"] = "drive_entry"
    cfg["bus"]["servo_vel_max_counts_s"] = "write_speed"
    cfg["reset"] = {**cfg.get("reset", {}), "plant_deg": list(walk_start_pose_degrees()),
                    "preserve_plant_goal": True}
    cfg["goal"]["walk_park_start_frac"] = 0.
    require_deployed_observations(cfg)
    shared = load_grounding_metrics(grounding_module)
    params = SimServoParams.from_cfg(cfg)
    env = SimHexapodJointWalkEnv(cfg=cfg, params=params, randomize=False, dr_scale=0.,
                                 episode_seconds=duration_s + 1., seed=6001)
    out.mkdir(parents=True, exist_ok=False)
    def save(name, value):
        (out / name).write_text(json.dumps(value, indent=2, allow_nan=False,
            default=lambda x: x.tolist() if isinstance(x, np.ndarray) else x.item()) + "\n")
    def snapshot():
        feet, body, collisions = shared.contacts(env)
        rotation = env.data.xmat[env._chassis_bid].reshape(3, 3)
        state = env._state
        return {"t_s": env._step_i * env.dt, "body_xyz_m": env.data.qpos[:3].copy(),
                "true_roll_pitch_deg": np.rad2deg(env._true_roll_pitch()),
                "filtered_roll_pitch_deg": np.rad2deg([state.imu_roll, state.imu_pitch]),
                "heading_deg": float(np.rad2deg(np.arctan2(rotation[1, 0], rotation[0, 0]))),
                "foot_force_n": feet, "body_force_n": body, "self_contacts": collisions,
                "encoder_deg": np.rad2deg(state.joint_position),
                "goal_deg": np.rad2deg(env._cmd), "specific_force_m_s2": state.imu_accel,
                "gyro_rad_s": state.imu_gyro}
    try:
        if mounting is not None:
            _install_imu_sensor_rotation(env, mount.T)
        _install_drive_reference(env)
        env.set_goal_mix({**{mode: 0. for mode in env.GOAL_MODES}, "walk": 1.})
        obs, reset_info = env.reset(seed=6001)
        t = np.arange(len(env._goal_traj.vx)) * env.dt
        env._goal_traj.vx[:] = np.where(t < duration_s, vx, 0.)
        env._goal_traj.vy[:] = np.where(t < duration_s, vy, 0.)
        env._goal_traj.wz[:] = 0.
        env._goal_traj.height[:] = env._goal_traj.roll[:] = env._goal_traj.pitch[:] = 0.
        model.reset()
        controller = _PersistentDriveActor(model, env, vx, vy)
        actor = _FiniteWalkActor(controller, env, duration_s)
        env._act_to_q = lambda a: (actor.held_goal.copy() if actor.held_goal is not None
                                  else controller.proposed_target(a), True, "")
        env.debug_pipeline_record = True
        states = [snapshot()]
        step = env.step
        def logged(action):
            result = step(action)
            states.append(snapshot())
            return result
        env.step = logged
        trace = []
        with observe_measured_substeps(env, shared) as physics:
            metrics, _ = run_episode(_PreparedEpisode(env, obs, reset_info), actor,
                deterministic=True, video=False, annotate=None, trace_sink=trace)
        report = {"controller_mode": "persistent-drive", "entry_mode": "nominal",
                  "sensor_mount": mounting,
                  "filtered_attitude_frame": "sensor" if mounting else "body-aligned sensor",
                  "config": cfg, "reset": reset_info, "initial_support": states[0],
                  "observation_reference_deg": np.rad2deg(controller.q_nom),
                  "command": {"vx": vx, "vy": vy, "duration_s": duration_s, "frozen_tail_s": 1.},
                  "actor_ticks": actor.actor_ticks, "hold_ticks": actor.hold_ticks,
                  "metrics": metrics, "full_substep_metrics": physics,
                  "servo_velocity_ceiling_deg_s": params.per_joint("vel_max_deg_s"),
                  "sources": {"policy": source_record(policy_path),
                              "evaluator": source_record(Path(__file__)),
                              "grounding": source_record(grounding_module)},
                  "hardware_equivalence_claimed": False,
                  "limitations": ["Nominal fixed-goal 1.2 s support settle, not measured physical history.",
                    "Ideal synchronous 50 Hz transport; no measured packet faults or sub-tick wire latency.",
                    "Filter state starts from the nominal reset; real pre-engagement IMU history is unknown.",
                    "Current is an uncalibrated simulator proxy; this is not hardware completion."]}
        save("states.json", states)
        save("trace.json", trace)
        save("observations.json", controller.observations)
        save("report.json", report)
        return report
    finally:
        env.close()


def run_probe(policy_path: Path, training: dict, runtime: dict, feedback: dict,
              *, write_hz: float, snapshot_hz: float, duration_s: float,
              vx: float, vy: float, rot60: bool, compare: bool, out: Path,
              body_roll_deg: float, body_pitch_deg: float,
              attitude_source: str, initial_hold: dict,
              gait_metrics: bool = False, video: bool = False,
              tail_mode: str = "hold_last_target", measured_entry: bool = False,
              calibrated_attitude: bool = False, sources: dict | None = None,
              grounding_module: Path | None = None, entry_radius_deg: float = .5) -> dict:
    import mujoco
    from linux_control.rl_policy import _walk_vel_ref
    from rl_move.np_policy import load_np_policy
    from .rot60 import Rot60Policy
    from .servo_model import SimServoParams, lowest_collidable_z
    from .walk_task import SimHexapodJointWalkEnv

    if not np.isfinite(duration_s) or duration_s < 3:
        raise ValueError("use at least three seconds for the bounded start/stop command")
    if measured_entry and (duration_s != 3. or write_hz != 50. or snapshot_hz != 50.
            or rot60 or compare or not gait_metrics or tail_mode != "hold_last_target"
            or not calibrated_attitude or grounding_module is None or not sources):
        raise ValueError("measured admission requires exact 3s, 50Hz, no rot60/compare, "
                         "gait metrics + held tail, calibrated-attitude attestation and recorded sources")
    if measured_entry and initial_hold.get("source") not in ("mcu_acknowledged_commands", "servo_register_readback"):
        raise ValueError("measured admission requires independently recorded held goals")
    if measured_entry and not 0 < entry_radius_deg <= .5:
        raise ValueError("entry radius must be in (0,.5] degrees")
    shared = load_grounding_metrics(grounding_module) if measured_entry else None
    if video and not gait_metrics:
        raise ValueError("video requires gait_metrics so rendered rollouts retain all gait measurements")
    if tail_mode not in ("hold_last_target", "continue_actor_zero_reference"):
        raise ValueError("tail_mode must explicitly select goal hold or zero-reference actor continuation")
    model = load_np_policy(policy_path)
    decoder = JointActionDecoder.from_meta(model.meta)
    cfg = deployed_walk_config(training, runtime, model.meta,
                               write_hz=write_hz, snapshot_hz=snapshot_hz)
    rp, attitude = initial_model_attitude(body_roll_deg, body_pitch_deg, attitude_source)
    q_goal = initial_motor_goal(initial_hold)
    q = np.deg2rad([j["deg"] for j in feedback["joints"]])
    if q.shape != (18,) or not np.all(np.isfinite(np.r_[q, rp])):
        raise ValueError("initial pose requires 18 finite joints and finite body attitude")
    out.mkdir(parents=True, exist_ok=True)
    modes = [(2., True)] if not compare else [(1., False), (2., False), (1., True), (2., True)]
    report = {"policy_sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
              "config": cfg, "initial_feedback": feedback,
              "initial_model_attitude": attitude,
              "initial_hold": initial_hold,
              "sources": sources or {},
              "calibrated_attitude_attested": bool(calibrated_attitude),
              "entry_radius_deg": entry_radius_deg if measured_entry else None,
              "observation_joint_reference": {
                  "mode": "walk_start",
                  "source": "hexapod_core.joint_frame.walk_start_pose_degrees",
                  "q_nom_deg": list(walk_start_pose_degrees()),
                  "slew_seed": initial_hold["source"],
                  "initial_slew_seed_deg": np.rad2deg(q_goal).tolist()},
              "command": {"vx": vx, "vy": vy, "duration_s": duration_s, "rot60": rot60},
              "tail_mode": tail_mode if gait_metrics else None,
              "hardware_equivalence_claimed": False,
              "limitations": ["Initial height inferred from lowest collision geometry.",
                              "IMU mounting and real contact/actuator parameters are not established by this probe.",
                              "Simulation current is an uncalibrated proxy; simulation is not hardware completion.",
                              "A three-second command has no sustained plateau; it is a bounded start/stop trial.",
                              "A nominal measured replay does not exhaustively certify a tolerance box."],
              "cases": []}
    for velocity_mode, filtered in modes:
        case = copy.deepcopy(cfg)
        case["goal"]["walk_obs_body_vel"] = velocity_mode
        case["transport"]["enabled"] = filtered
        deployed = velocity_mode == 2. and filtered
        if deployed:
            require_deployed_observations(case)
        name = f"velocity_{int(velocity_mode)}_filtered_{filtered}"
        env = SimHexapodJointWalkEnv(cfg=case, params=SimServoParams.from_cfg(case),
                                      randomize=False, episode_seconds=duration_s + 1, seed=0,
                                      render_mode="rgb_array" if video else None)
        try:
            for key in vars(env._goal_gen):
                if key.startswith("p_"):
                    setattr(env._goal_gen, key, 0.)
            env._goal_gen.p_walk = 1.
            env.reset(seed=0)
            initialization = place_encoder_hold(env, q, q_goal)
            r, p = rp
            env.data.qpos[3:7] = [np.cos(r/2)*np.cos(p/2), np.sin(r/2)*np.cos(p/2),
                                  np.cos(r/2)*np.sin(p/2), -np.sin(r/2)*np.sin(p/2)]
            mujoco.mj_forward(env.model, env.data)
            mount = install_measured_imu_mount(env, feedback) if measured_entry else None
            env.data.qpos[2] += .0005 - lowest_collidable_z(env.model, env.data)
            env.data.qvel[:] = 0.
            mujoco.mj_forward(env.model, env.data)
            env._q_nom = np.deg2rad(walk_start_pose_degrees())
            env._prev_action[:] = env._prev_prev_action[:] = 0.
            env._step_i = 0
            for i in range(len(env._goal_traj.vx)):
                env._goal_traj.vx[i], env._goal_traj.vy[i] = _walk_vel_ref(i*env.dt, duration_s, vx, vy)
            env._goal_traj.height[:] = env._goal_traj.roll[:] = env._goal_traj.pitch[:] = 0.
            obs, reset_info = env._reset_finalize()
            env.safety.set_nominal(q_goal)  # reset_finalize rebases safety, not motor state
            env._act_to_q = lambda a: (decoder.decode(a), True, "")
            model.reset()
            adapter = SimpleNamespace(predict=lambda o, deterministic=True: (model.act(o), None))
            actor = Rot60Policy(adapter) if rot60 else adapter
            if gait_metrics and tail_mode == "hold_last_target":
                actor = _FiniteWalkActor(actor, env, duration_s)
                env._act_to_q = lambda a: (
                    actor.held_goal.copy() if actor.held_goal is not None else decoder.decode(a),
                    True, "")
            start_xy = env.data.xpos[env._chassis_bid, :2].copy()
            trace = []
            episode_metrics = None
            if gait_metrics:
                from .eval_checkpoint import run_episode, _save_video
                from .frame_annotate import _annotate_frame
                raw_trace = []
                timing = {}
                observer = observe_measured_substeps(env, shared) if measured_entry else nullcontext()
                with observer as substeps:
                    if measured_entry:
                        from rl_move.env import build_obs
                        warmup = measured_warmup(env, np.rad2deg(q), entry_radius_deg)
                        substeps["warmup_ticks"] = 3
                        obs = env._final_obs(build_obs(
                            env.cfg, env._state, env._observation_q_nom(), env._prev_action,
                            goal=env._current_goal(), tilt_ref=env._tilt_ref0,
                            height_vel_mps=env._height_vel_mps), reset=True)
                    episode_metrics, frames = run_episode(
                        _PreparedEpisode(env, obs, reset_info), actor,
                        deterministic=True, video=video, annotate=_annotate_frame,
                        trace_sink=raw_trace, video_fps=15., video_timing=timing)
                if video:
                    _save_video(frames, out / name, timing=timing)
                for row in raw_trace:
                    trace.append({"t_s": row["t_s"],
                                  "command_deg": np.rad2deg(row["commanded_position"]).tolist(),
                                  "body_xy_m": row["body_xy_m"].tolist(),
                                  "imu_gyro_rad_s": row["imu_gyro_rad_s"].tolist(),
                                  "command_ref_m_s": row["command_ref_m_s"].tolist(),
                                  "contact": row["contact"].tolist(),
                                  "body_height_m": row["height_mm"] / 1000.})
                term = episode_metrics["terminated"]
                info = {"termination_reason": episode_metrics["term_reason"]}
            else:
                for i in range(round(duration_s / env.dt)):
                    action, _ = actor.predict(obs, deterministic=True)
                    obs, _, term, trunc, info = env.step(action)
                    trace.append({"t_s": (i+1)*env.dt, "command_deg": np.rad2deg(env._cmd).tolist(),
                                  "body_xy_m": env.data.xpos[env._chassis_bid, :2].tolist(),
                                  "body_height_m": float(env.data.xpos[env._chassis_bid, 2])})
                    if term or trunc:
                        break
            result = {"name": name, "deployed_observation_pipeline": deployed,
                      "encoder_initialization": initialization,
                      "duration_s": trace[-1]["t_s"], "terminated": bool(term),
                      "reason": str(info.get("termination_reason", "")),
                      "total_displacement_xy_m": (env.data.xpos[env._chassis_bid, :2]-start_xy).tolist(),
                      **motion_metrics(trace, duration_s)}
            if episode_metrics is not None:
                result.update(gait=episode_metrics,
                              windows=episode_window_metrics(trace, duration_s, vx, vy))
            if measured_entry:
                result.update(substeps=substeps, imu_mount=mount,
                              warmup=warmup,
                              counterfactual_after_warmup_refusal=not warmup["passed"],
                              execution={"actor_ticks": actor.actor_ticks,
                                         "hold_ticks": actor.hold_ticks})
            report["cases"].append(result)
            (out / f"{name}.json").write_text(json.dumps(trace))
        finally:
            env.close()
    if measured_entry:
        report["admission_failures"] = measured_entry_failures(report)
    (out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("policy", "training-config", "runtime-config", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    for key in ("feedback", "initial-hold"):
        parser.add_argument("--" + key, type=Path)
    parser.add_argument("--controller-mode", choices=("timed-walk", "persistent-drive"), default="timed-walk")
    parser.add_argument("--write-hz", type=float)
    parser.add_argument("--snapshot-hz", type=float)
    parser.add_argument("--body-roll-deg", type=float)
    parser.add_argument("--body-pitch-deg", type=float)
    parser.add_argument("--attitude-source")
    parser.add_argument("--sensor-mount-yaw-deg", type=float,
                        help="persistent-drive only: hypothetical sensor-to-body yaw, applied before filtering")
    parser.add_argument("--duration-s", type=float, default=5.)
    parser.add_argument("--vx", type=float, default=.06)
    parser.add_argument("--vy", type=float, default=0.)
    parser.add_argument("--rot60", action="store_true")
    parser.add_argument("--compare", action="store_true")
    parser.add_argument("--gait-metrics", action="store_true",
                        help="reuse the gait/gyro evaluator and include one stopped second")
    parser.add_argument("--video", action="store_true",
                        help="render the gait-metrics rollout at15fps (no physics ticks skipped)")
    parser.add_argument("--tail-mode", choices=("hold_last_target", "continue_actor_zero_reference"),
                        default="hold_last_target")
    parser.add_argument("--emit-measured-entry", type=Path,
                        help="emit a v2 policy artifact only after an exact3s +1s held-tail evaluation passes")
    parser.add_argument("--attitude-calibrated", action="store_true",
                        help="explicitly attest that supplied model attitude is calibrated, not a level-body hypothesis")
    parser.add_argument("--grounding-module", type=Path,
                        help="reviewed grounding_probe.py providing shared every-substep loaded-foot metrics")
    parser.add_argument("--entry-radius-deg", type=float, default=.5)
    args = parser.parse_args()
    if args.sensor_mount_yaw_deg is not None:
        if args.controller_mode != "persistent-drive":
            parser.error("sensor-mount-yaw-deg is only supported by persistent-drive")
        if not np.isfinite(args.sensor_mount_yaw_deg):
            parser.error("sensor-mount-yaw-deg must be finite")
    if args.controller_mode == "persistent-drive":
        if (args.grounding_module is None or args.rot60 or args.compare or args.video
                or args.emit_measured_entry or args.feedback or args.initial_hold
                or args.write_hz not in (None, 50.) or args.snapshot_hz not in (None, 50.)
                or args.tail_mode != "hold_last_target" or args.attitude_source is not None
                or args.body_roll_deg is not None or args.body_pitch_deg is not None):
            parser.error("persistent-drive uses nominal support, 50 Hz, no rot60/compare/video/admission, "
                         "a frozen tail, and requires --grounding-module")
        report = run_persistent_drive(args.policy, json.loads(args.training_config.read_text()),
            json.loads(args.runtime_config.read_text()), out=args.out, duration_s=args.duration_s,
            vx=args.vx, vy=args.vy, grounding_module=args.grounding_module,
            sensor_mount_yaw_deg=args.sensor_mount_yaw_deg)
        print(json.dumps({key: report[key] for key in ("controller_mode", "actor_ticks", "hold_ticks")}))
        return
    required = ("feedback", "initial_hold", "write_hz", "snapshot_hz", "body_roll_deg",
                "body_pitch_deg", "attitude_source")
    if any(getattr(args, key) is None for key in required):
        parser.error("timed-walk requires feedback, initial-hold, acquisition rates and explicit model attitude")
    hold_record = json.loads(args.initial_hold.read_text())
    hold_record = hold_record.get("initial_hold", hold_record)
    paths = {key: getattr(args, key) for key in
             ("feedback", "initial_hold", "training_config", "runtime_config")}
    if args.grounding_module is not None:
        paths["grounding_module"] = args.grounding_module
    sources = {key: source_record(path) for key, path in paths.items()}
    sources["evaluator"] = source_record(Path(__file__))
    if args.emit_measured_entry and ((args.out / "report.json").exists()
                                    or args.emit_measured_entry.exists()):
        parser.error("preserve existing evaluation/artifact; choose new outputs")
    report = run_probe(args.policy, json.loads(args.training_config.read_text()),
                       json.loads(args.runtime_config.read_text()), json.loads(args.feedback.read_text()),
                       write_hz=args.write_hz, snapshot_hz=args.snapshot_hz,
                       duration_s=args.duration_s, vx=args.vx, vy=args.vy,
                       rot60=args.rot60, compare=args.compare, out=args.out,
                       body_roll_deg=args.body_roll_deg, body_pitch_deg=args.body_pitch_deg,
                       attitude_source=args.attitude_source, initial_hold=hold_record,
                       gait_metrics=args.gait_metrics, video=args.video, tail_mode=args.tail_mode,
                       measured_entry=args.emit_measured_entry is not None,
                       calibrated_attitude=args.attitude_calibrated, sources=sources,
                       grounding_module=args.grounding_module, entry_radius_deg=args.entry_radius_deg)
    if args.emit_measured_entry:
        export_measured_entry(args.policy, args.out / "report.json",
                              args.emit_measured_entry, radius_deg=args.entry_radius_deg)
    print(json.dumps(report["cases"], indent=2))


if __name__ == "__main__":
    main()
