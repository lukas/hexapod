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
    if (initial_hold.get("source") not in ("measured_preload", "mcu_acknowledged_commands")
            or q.shape != (18,) or not np.all(np.isfinite(q))):
        raise ValueError("initial_hold needs an explicit source and 18 finite goal_deg values")
    return np.deg2rad(q)


def seed_initial_motor_target(env, q_goal: np.ndarray) -> None:
    """Set command history/profile/actuators/slew, preserving physical qpos."""
    q_goal = np.asarray(q_goal, dtype=float)
    qm_goal = robot_abs_rad_to_mujoco_rel_rad(q_goal)
    env._cmd = q_goal.copy()
    env._profile.reset(qm_goal)
    env.data.ctrl[env._pos_act] = qm_goal
    env.safety.set_nominal(q_goal)


def run_probe(policy_path: Path, training: dict, runtime: dict, feedback: dict,
              *, write_hz: float, snapshot_hz: float, duration_s: float,
              vx: float, vy: float, rot60: bool, compare: bool, out: Path,
              body_roll_deg: float, body_pitch_deg: float,
              attitude_source: str, initial_hold: dict) -> dict:
    import mujoco
    from linux_control.rl_policy import _walk_vel_ref
    from rl_move.np_policy import load_np_policy
    from .rot60 import Rot60Policy
    from .servo_model import SimServoParams, lowest_collidable_z
    from .walk_task import SimHexapodJointWalkEnv

    if not np.isfinite(duration_s) or duration_s < 5:
        raise ValueError("use at least five seconds to measure a two-second command plateau")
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
                                      randomize=False, episode_seconds=duration_s + 1, seed=0)
        try:
            for key in vars(env._goal_gen):
                if key.startswith("p_"):
                    setattr(env._goal_gen, key, 0.)
            env._goal_gen.p_walk = 1.
            env.reset(seed=0)
            qm = robot_abs_rad_to_mujoco_rel_rad(q)
            env._place_at_plant(qm)
            r, p = rp
            env.data.qpos[3:7] = [np.cos(r/2)*np.cos(p/2), np.sin(r/2)*np.cos(p/2),
                                  np.cos(r/2)*np.sin(p/2), -np.sin(r/2)*np.sin(p/2)]
            mujoco.mj_forward(env.model, env.data)
            env.data.qpos[2] += .0005 - lowest_collidable_z(env.model, env.data)
            env.data.qvel[:] = 0.
            env.data.ctrl[:] = 0.
            seed_initial_motor_target(env, q_goal)
            mujoco.mj_forward(env.model, env.data)
            env._q_nom = np.deg2rad(walk_start_pose_degrees())
            env._prev_action[:] = env._prev_prev_action[:] = 0.
            env._step_i = 0
            for i in range(len(env._goal_traj.vx)):
                env._goal_traj.vx[i], env._goal_traj.vy[i] = _walk_vel_ref(i*env.dt, duration_s, vx, vy)
            env._goal_traj.height[:] = env._goal_traj.roll[:] = env._goal_traj.pitch[:] = 0.
            obs, _ = env._reset_finalize()
            env.safety.set_nominal(q_goal)  # reset_finalize rebases safety, not motor state
            env._act_to_q = lambda a: (decoder.decode(a), True, "")
            model.reset()
            adapter = SimpleNamespace(predict=lambda o, deterministic=True: (model.act(o), None))
            actor = Rot60Policy(adapter) if rot60 else adapter
            start_xy = env.data.xpos[env._chassis_bid, :2].copy()
            trace = []
            for i in range(round(duration_s / env.dt)):
                action, _ = actor.predict(obs, deterministic=True)
                obs, _, term, trunc, info = env.step(action)
                trace.append({"t_s": (i+1)*env.dt, "command_deg": np.rad2deg(env._cmd).tolist(),
                              "body_xy_m": env.data.xpos[env._chassis_bid, :2].tolist(),
                              "body_height_m": float(env.data.xpos[env._chassis_bid, 2])})
                if term or trunc:
                    break
            result = {"name": name, "deployed_observation_pipeline": deployed,
                      "duration_s": trace[-1]["t_s"], "terminated": bool(term),
                      "reason": str(info.get("termination_reason", "")),
                      "total_displacement_xy_m": (env.data.xpos[env._chassis_bid, :2]-start_xy).tolist(),
                      **motion_metrics(trace, duration_s)}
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
    args = parser.parse_args()
    hold_record = json.loads(args.initial_hold.read_text())
    hold_record = hold_record.get("initial_hold", hold_record)
    report = run_probe(args.policy, json.loads(args.training_config.read_text()),
                       json.loads(args.runtime_config.read_text()), json.loads(args.feedback.read_text()),
                       write_hz=args.write_hz, snapshot_hz=args.snapshot_hz,
                       duration_s=args.duration_s, vx=args.vx, vy=args.vy,
                       rot60=args.rot60, compare=args.compare, out=args.out,
                       body_roll_deg=args.body_roll_deg, body_pitch_deg=args.body_pitch_deg,
                       attitude_source=args.attitude_source, initial_hold=hold_record)
    print(json.dumps(report["cases"], indent=2))


if __name__ == "__main__":
    main()
