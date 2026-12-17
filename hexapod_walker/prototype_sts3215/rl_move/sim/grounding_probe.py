"""Offline fixed-foot grounding probe; never sends robot commands.

Retires ad-hoc two-link planning: like RealLegFK, solve against actual MuJoCo
geometry, here retaining every leg's yaw, body attitude and asymmetric pose.
Example: uv run python -m rl_move.sim.grounding_probe --source preflight.json
  --output /absolute/experiment --roll-deg 0 --pitch-deg 0
  --attitude-provenance 'level chassis hypothesis; not calibrated IMU'
  --write-speed 2000 --write-acc 80
The fixed-foot IK path is geometric feasibility evidence only. Dynamic replay
issues one endpoint with the shared ease_to_pose profile sizing, not that path.
Only all-case eligible endpoints are emitted as candidate command files.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path

import numpy as np

from hexapod_core.hardware_envelope import clip_robot_abs, stops_for
from motor_setup.feetech_bus import DEFAULT_SPEED, DEFAULT_ACC, COUNTS_PER_DEG
from hexapod_core.joint_frame import (N_JOINTS, N_LEGS, SERVO_IDS,
    robot_abs_rad_to_mujoco_rel_rad, mujoco_rel_rad_to_robot_abs_rad)
from .eval_deployed_walk import initial_motor_goal, place_encoder_hold
from .compare_standup import CONTACT_N
from .lower_sim import SLIP_GATE_MM


def source_angles(source):
    q = np.asarray(source.get("q_deg"), dtype=float)
    if q.shape != (N_JOINTS,) or not np.isfinite(q).all():
        raise ValueError("source requires 18 finite measured q_deg; refresh saved preflight")
    hold = source.get("initial_hold", {})
    if hold.get("source") not in ("mcu_acknowledged_commands", "servo_register_readback"):
        raise ValueError("source requires independently acknowledged/read-back held commands")
    if not isinstance(hold.get("revision"), int):
        raise ValueError("initial_hold requires its acknowledged integer revision")
    return np.radians(q), initial_motor_goal(hold)


def check_envelope(q):
    if not np.allclose(q, clip_robot_abs(q, *stops_for("hexapod2"), radians=True),
                       atol=1e-9, rtol=0):
        raise ValueError("pose exceeds shared hexapod2 mechanical limits; no clipping allowed")


def preserve_offsets(measured, held, physical_start, physical_target):
    """Move geometry by delta without discarding independent encoder/goal offsets."""
    delta = physical_target - physical_start
    return measured + delta, held + delta


class LoadedFootMetrics:
    """Track uninterrupted loaded episodes; never reanchor at stage boundaries.

    A handoff is a change of the dominant loaded foot sustained for 3 samples.
    Load share uses all upward ground support, including chassis support.
    """
    def __init__(self):
        self.anchor = [None] * N_LEGS
        self.worst_mm = 0.
        self.peak_share = 0.
        self.handoffs = 0
        self.dominant = self.pending = None
        self.pending_count = 0

    def add(self, xyz, forces, body_force):
        forces = np.asarray(forces)
        for leg in range(N_LEGS):
            if forces[leg] <= CONTACT_N:
                self.anchor[leg] = None
            elif self.anchor[leg] is None:
                self.anchor[leg] = np.asarray(xyz[leg, :2]).copy()
            else:
                self.worst_mm = max(self.worst_mm,
                    float(np.linalg.norm(xyz[leg, :2] - self.anchor[leg]) * 1000))
        total = float(forces.sum() + body_force)
        if total > CONTACT_N:
            self.peak_share = max(self.peak_share, float(forces.max() / total))
        dominant = int(np.argmax(forces)) if forces.max() > CONTACT_N else None
        if dominant == self.pending:
            self.pending_count += 1
        else:
            self.pending, self.pending_count = dominant, 1
        if self.pending_count == 3 and dominant != self.dominant:
            if self.dominant is not None and dominant is not None:
                self.handoffs += 1
            self.dominant = dominant

    def report(self):
        return dict(worst_loaded_slip_mm=self.worst_mm,
                    peak_single_foot_load_share=self.peak_share,
                    load_handoff_count=self.handoffs,
                    PASS_zero_slip=self.worst_mm <= SLIP_GATE_MM)


def contacts(env):
    import mujoco
    m, d = env.model, env.data
    ground = {i for i in range(m.ngeom) if m.geom_bodyid[i] == 0 and
              m.geom_type[i] in (mujoco.mjtGeom.mjGEOM_PLANE, mujoco.mjtGeom.mjGEOM_HFIELD)}
    feet = np.zeros(N_LEGS)
    body = 0.
    collisions = 0
    up = -m.opt.gravity / np.linalg.norm(m.opt.gravity)
    for ci, c in enumerate(d.contact):
        g1, g2 = map(int, c.geom)
        if g1 in ground:
            other, sign = g2, 1.
        elif g2 in ground:
            other, sign = g1, -1.
        else:
            collisions += int(c.dist < 0)
            continue
        force = np.zeros(6)
        mujoco.mj_contactForce(m, d, ci, force)
        vertical = max(0., sign * float((c.frame.reshape(3, 3).T @ force[:3]) @ up))
        bid = int(m.geom_bodyid[other])
        if int(m.body_weldid[bid]) == int(m.body_weldid[env._chassis_bid]):
            body += vertical
        for leg, pad in enumerate(env._pad_bids):
            if bid == pad:
                feet[leg] += vertical
    return feet, body, collisions


def initialize(cfg, measured, held, roll, pitch):
    import mujoco
    from .joint_task import SimHexapodJointGoalEnv
    from .servo_model import SimServoParams, lowest_collidable_z
    env = SimHexapodJointGoalEnv(cfg=copy.deepcopy(cfg), params=SimServoParams.from_cfg(cfg),
                               randomize=False, episode_seconds=30, seed=0)
    if env._model_source != "mesh":
        env.close()
        raise ValueError("full mesh required; unset conflicting HEXAPOD_MODEL_SOURCE override")
    env.reset(seed=0)  # Install model parameters, then replace all reset pose state.
    placement = place_encoder_hold(env, measured, held)
    r, p = np.radians([roll, pitch])
    env.data.qpos[3:7] = [np.cos(r/2)*np.cos(p/2), np.sin(r/2)*np.cos(p/2),
                          np.cos(r/2)*np.sin(p/2), -np.sin(r/2)*np.sin(p/2)]
    mujoco.mj_forward(env.model, env.data)
    env.data.qpos[2] += .0005 - lowest_collidable_z(env.model, env.data)
    env.data.qvel[:] = 0
    env._q_nom = measured.copy()
    env._step_i = 0
    mujoco.mj_forward(env.model, env.data)
    return env, placement


def plan(env, measured, held, drop_mm, seconds):
    """Full-model 3D foot FK solves, preserving fixed world feet and body rotation."""
    import mujoco
    from scipy.optimize import least_squares
    d, m = env.data, env.model
    initial = d.qpos.copy()
    qphys = mujoco_rel_rad_to_robot_abs_rad(initial[env._qadr])
    target = d.xpos[env._pad_bids].copy()
    commands = [held.copy()]
    maximum_residual = 0.
    qlast = qphys.copy()
    try:
        # Solve at each exact 50 Hz commanded sample, not just an endpoint.
        for tick in range(1, round(seconds / env.dt) + 1):
            u = tick / round(seconds / env.dt)
            u = u*u*(3-2*u)
            d.qpos[:] = initial
            d.qpos[2] -= drop_mm / 1000 * u
            def residual(q):
                d.qpos[env._qadr] = robot_abs_rad_to_mujoco_rel_rad(q)
                mujoco.mj_forward(m, d)
                return (d.xpos[env._pad_bids] - target).ravel()
            solved = least_squares(residual, qlast, max_nfev=30,
                                   ftol=1e-10, xtol=1e-10, gtol=1e-10)
            err = float(np.max(np.linalg.norm(residual(solved.x).reshape(N_LEGS, 3), axis=1)))
            maximum_residual = max(maximum_residual, err * 1000)
            if not solved.success or err > .0002:
                raise ValueError(f"full-model fixed-foot solve infeasible: residual {err*1000:.3f} mm")
            qlast = solved.x
            predicted, command = preserve_offsets(measured, held, qphys, qlast)
            for q in (qlast, predicted, command):
                check_envelope(q)
            if contacts(env)[2]:
                raise ValueError("sampled geometric trajectory has self-collision")
            commands.append(command.copy())
    finally:
        d.qpos[:] = initial
        mujoco.mj_forward(m, d)
    return commands, maximum_residual


def replay(env, commands, measured):
    import mujoco
    from unittest.mock import patch
    from .lower_rest import measure_body_support
    from motor_setup.inplace_demos import _glide_speed_acc
    metric = LoadedFootMetrics()
    rows = []
    start_body = env.data.xpos[env._chassis_bid].copy()
    start_q = env.data.qpos[env._qadr].copy()
    start_time = float(env.data.time)
    stage = "initial_hold"
    real_step = mujoco.mj_step
    duration = (len(commands)-1)*env.dt
    speed, acc = _glide_speed_acc(np.degrees(measured).tolist(),
        np.degrees(commands[-1]).tolist(), set(SERVO_IDS), duration)

    def sample(model, data, *a, **kw):
        real_step(model, data, *a, **kw)
        feet, body, collision = contacts(env)
        xyz = data.xpos[env._pad_bids].copy()
        metric.add(xyz, feet, body)
        q = mujoco_rel_rad_to_robot_abs_rad(data.qpos[env._qadr])
        envelope = np.allclose(q, clip_robot_abs(q, *stops_for("hexapod2"), radians=True), atol=1e-8)
        rows.append(dict(t_s=float(data.time)-start_time, stage=stage,
            foot_xyz_m=xyz.tolist(), foot_force_n=feet.tolist(), body_floor_force_n=body,
            body_xyz_m=data.xpos[env._chassis_bid].tolist(),
            pose_drift_deg=float(np.degrees(np.max(abs(data.qpos[env._qadr]-start_q)))),
            self_contacts=collision, envelope_ok=bool(envelope),
            **measure_body_support(model, data, env._chassis_bid)))

    sequence = [("initial_hold", commands[0])] * round(.5/env.dt)
    sequence += [("descent", commands[-1])] * (len(commands)-1)
    sequence += [("final_hold", commands[-1])] * round(1./env.dt)
    with patch.object(mujoco, "mj_step", sample):
        issued = False
        for stage, q in sequence:
            if stage == "descent" and not issued:
                env._cmd = q.copy()
                env._profile.command(robot_abs_rad_to_mujoco_rel_rad(q),
                                     speed_deg_s=speed/COUNTS_PER_DEG, acc_units=acc)
                issued = True
            env._advance()
            env._step_i += 1
    warm = [r for r in rows if r["stage"] == "initial_hold"]
    warm_drift = max(float(np.linalg.norm(np.asarray(r["body_xyz_m"])-start_body)*1000) for r in warm)
    report = dict(**metric.report(), max_tilt_deg=max(r["tilt_deg"] for r in rows),
        execution="one endpoint command, shared ease_to_pose servo trapezoid sizing",
        glide_speed=speed, glide_acc=acc, endpoint_writes=int(issued),
        self_contact_samples=sum(r["self_contacts"] > 0 for r in rows),
        envelope_ok=all(r["envelope_ok"] for r in rows),
        initial_hold_body_drift_mm=warm_drift,
        initial_hold_pose_drift_deg=max(r["pose_drift_deg"] for r in warm),
        body_descent_mm=float((start_body[2]-rows[-1]["body_xyz_m"][2])*1000),
        final_model_support={k:rows[-1][k] for k in ("body_load_fraction", "body_margin_m", "vertical_mps", "gyro_dps")})
    report["eligible_model_trajectory"] = bool(report["PASS_zero_slip"] and
        report["max_tilt_deg"] < 10 and not report["self_contact_samples"] and report["envelope_ok"] and
        warm_drift <= 2 and report["initial_hold_pose_drift_deg"] <= 2)
    if warm_drift > 2 or report["initial_hold_pose_drift_deg"] > 2:
        report["refusal"] = "held source is not stable in this model placement; do not treat descent as qualified"
    return report, rows


def main():
    from rl_move.config import load_config
    import mujoco
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--roll-deg", type=float, required=True)
    p.add_argument("--pitch-deg", type=float, required=True)
    p.add_argument("--attitude-provenance", required=True)
    p.add_argument("--seconds", type=float, default=3.)
    p.add_argument("--write-speed", type=int, default=DEFAULT_SPEED)
    p.add_argument("--write-acc", type=int, default=DEFAULT_ACC)
    args = p.parse_args()
    if not args.attitude_provenance.strip() or not np.isfinite([args.roll_deg, args.pitch_deg, args.seconds]).all() or args.seconds < 1:
        p.error("explicit finite attitude and duration >=1 second required")
    if not 1 <= args.write_speed <= 4095 or not 1 <= args.write_acc <= 254:
        p.error("explicit bus profile requires speed 1..4095 and acceleration 1..254")
    args.output.mkdir(parents=True, exist_ok=True)
    if any(args.output.iterdir()):
        p.error("output directory must be empty; choose a new directory to retain previous evidence")
    source = json.loads(args.source.read_text())
    measured, held = source_angles(source)
    check_envelope(measured); check_envelope(held)
    cfg = load_config()
    cfg["env"].update(model_source="mesh", leg_chassis_collision=1)
    cfg["control"].update(hz=50, inner_hz=50)
    cfg["bus"].update(write_speed=args.write_speed, write_acc=args.write_acc)
    result = dict(source=str(args.source.resolve()), source_sha256=hashlib.sha256(args.source.read_bytes()).hexdigest(),
        initial_hold=source["initial_hold"], source_preflight_ok=source.get("ok"),
        source_preflight_error=source.get("error"), attitude_provenance=args.attitude_provenance,
        model_source="mesh", mujoco_version=mujoco.__version__, config=cfg,
        probe_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        floor_placement="lowest collidable geometry 0.5 mm above plane; hypothesis only",
        hardware_ready=False, physical_support_claimed=False,
        limitations=["No calibrated mass/compliance/torque-limit equivalence or cable model.",
            "Bus profile is an explicit replay assumption, not inferred from the input hold record.",
            "50 Hz geometric IK samples are not streamed: replay issues one endpoint with ease_to_pose profile sizing.",
            "Contacts/collisions measured at every physics substep; physical arrival timing is not certified.",
            "Source walk-start preflight rejection is retained; no walk admission is attempted.",
            "Load handoffs: dominant-foot changes sustained for three physics samples."], runs=[])
    for drop in (2., 5.):
        commands = None
        for name, dr, dp in (("nominal",0,0),("roll_plus2",2,0),("roll_minus2",-2,0),
                            ("pitch_plus2",0,2),("pitch_minus2",0,-2)):
            env = None
            record = dict(drop_mm=drop, case=name, roll_deg=args.roll_deg+dr, pitch_deg=args.pitch_deg+dp)
            try:
                env, placement = initialize(cfg, measured, held, args.roll_deg+dr, args.pitch_deg+dp)
                record["encoder_placement"] = placement
                if "model_geometry_sha256" not in result:
                    digest = hashlib.sha256()
                    for field in ("body_pos", "body_quat", "geom_type", "geom_size", "geom_pos", "geom_quat",
                                  "mesh_vert", "mesh_face", "jnt_pos", "jnt_axis", "actuator_forcerange"):
                        digest.update(field.encode()); digest.update(np.asarray(getattr(env.model, field)).tobytes())
                    result["model_geometry_sha256"] = digest.hexdigest()
                    result["physics_timestep_s"] = float(env.model.opt.timestep)
                if name == "nominal":
                    commands, residual = plan(env, measured, held, drop, args.seconds)
                    record["max_fixed_foot_solver_residual_mm"] = residual
                metrics, rows = replay(env, commands, measured)
                record.update(metrics)
                (args.output/f"drop{drop:g}-{name}-trace.json").write_text(json.dumps(rows))
            except (ValueError, RuntimeError) as exc:
                record.update(eligible_model_trajectory=False, refusal=str(exc))
            finally:
                if env is not None:
                    env.close()
            result["runs"].append(record)
            print(json.dumps(record), flush=True)
            if not record["eligible_model_trajectory"]:
                break
        selected = [r for r in result["runs"] if r["drop_mm"] == drop]
        if len(selected) == 5 and all(r["eligible_model_trajectory"] for r in selected):
            (args.output/f"candidate-drop{drop:g}.json").write_text(json.dumps(dict(
                source_sha256=result["source_sha256"], hold_revision=source["initial_hold"]["revision"],
                hardware_ready=False, seconds=args.seconds,
                q_deg=np.degrees(commands[-1]).tolist(),
                execution="api/pose endpoint; shared ease_to_pose sizing; physical admission still required"), indent=2))
    (args.output/"report.json").write_text(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
