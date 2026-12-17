"""Offline factorial probe of a walk actor's deployed observation pipeline.

This runs only simulation. It distinguishes privileged velocity, true joint
velocity, and the robot's reference-copy / filtered encoder observations.
Reports include plateau travel and joint motion, not just survival/height.
Sensor mounting, contact, and actuator calibration remain sim-to-real limits.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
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
    if cfg.get("obs", {}).get("joint_reference") != "walk_start":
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

    def reset(self):
        self.held_goal = None
        if hasattr(self.actor, "reset"):
            self.actor.reset()

    def predict(self, obs, deterministic=True):
        if self.env._step_i * self.env.dt >= self.duration_s - 1e-9:
            if self.held_goal is None:
                self.held_goal = self.env._cmd.copy()
            return self.env._prev_action.copy(), None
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


def run_probe(policy_path: Path, training: dict, runtime: dict, feedback: dict,
              *, write_hz: float, snapshot_hz: float, duration_s: float,
              vx: float, vy: float, rot60: bool, compare: bool, out: Path,
              body_roll_deg: float, body_pitch_deg: float,
              attitude_source: str, initial_hold: dict,
              gait_metrics: bool = False, video: bool = False,
              tail_mode: str = "hold_last_target") -> dict:
    import mujoco
    from linux_control.rl_policy import _walk_vel_ref
    from rl_move.np_policy import load_np_policy
    from .rot60 import Rot60Policy
    from .servo_model import SimServoParams, lowest_collidable_z
    from .walk_task import SimHexapodJointWalkEnv

    if not np.isfinite(duration_s) or duration_s < 5:
        raise ValueError("use at least five seconds to measure a two-second command plateau")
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
                              "Simulation current is an uncalibrated proxy; simulation is not hardware completion."],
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
            report["cases"].append(result)
            (out / f"{name}.json").write_text(json.dumps(trace))
        finally:
            env.close()
    (out / "report.json").write_text(json.dumps(report, indent=2))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("policy", "training-config", "runtime-config", "feedback", "initial-hold", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--write-hz", type=float, required=True)
    parser.add_argument("--snapshot-hz", type=float, required=True)
    parser.add_argument("--body-roll-deg", type=float, required=True)
    parser.add_argument("--body-pitch-deg", type=float, required=True)
    parser.add_argument("--attitude-source", required=True)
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
    args = parser.parse_args()
    hold_record = json.loads(args.initial_hold.read_text())
    hold_record = hold_record.get("initial_hold", hold_record)
    report = run_probe(args.policy, json.loads(args.training_config.read_text()),
                       json.loads(args.runtime_config.read_text()), json.loads(args.feedback.read_text()),
                       write_hz=args.write_hz, snapshot_hz=args.snapshot_hz,
                       duration_s=args.duration_s, vx=args.vx, vy=args.vy,
                       rot60=args.rot60, compare=args.compare, out=args.out,
                       body_roll_deg=args.body_roll_deg, body_pitch_deg=args.body_pitch_deg,
                       attitude_source=args.attitude_source, initial_hold=hold_record,
                       gait_metrics=args.gait_metrics, video=args.video, tail_mode=args.tail_mode)
    print(json.dumps(report["cases"], indent=2))


if __name__ == "__main__":
    main()
