"""Opt-in supported sitting objective for the CPU MuJoCo lower task.

Only contacts welded to the chassis count. Feet, knees and self-contact
cannot certify that releasing actuator forces would leave the body supported.
This training/evaluation metric is not a hardware landing detector.
"""
from __future__ import annotations

import math
import numpy as np

from rl_move.config import cfg_get
from .balance_helpers import support_margin_m

REST_LOAD_FRACTION = 0.90
REST_MARGIN_M = 0.002
REST_VERTICAL_MPS = 0.005
REST_GYRO_DPS = 5.0
REST_TILT_DEG = 10.0
REST_SECONDS = 1.0


def rest_weight(cfg):
    value = float(cfg_get(cfg, "reward", "k_lower_supported_rest", default=0.0))
    if not math.isfinite(value) or value < 0:
        raise ValueError("reward.k_lower_supported_rest must be finite and nonnegative")
    return value


def measure_body_support(model, data, chassis_bid):
    """Gravity-aligned load and support polygon of chassis-welded floor contacts."""
    return _measure_support(model, data, chassis_bid, chassis_only=True)


def measure_ground_support(model, data, chassis_bid):
    """All positive floor support, including lightly loaded articulated feet.

    The 0.01 N contact-force cutoff is the same as body-rest measurement.
    The separate loaded-foot slip threshold must not exclude real support.
    This diagnostic does not certify chassis-only rest or change motion gates.
    """
    return _measure_support(model, data, chassis_bid, chassis_only=False)


def _measure_support(model, data, chassis_bid, *, chassis_only):
    import mujoco

    if not isinstance(data, mujoco.MjData):
        raise ValueError("lower supported rest requires CPU MuJoCo contact forces")
    gravity = np.asarray(model.opt.gravity)
    g = float(np.linalg.norm(gravity))
    if not np.isfinite(gravity).all() or g <= 0:
        raise ValueError("lower supported rest requires finite nonzero gravity")
    up = -gravity / g
    # Domain randomization represents a slope by tilting gravity. Project
    # contacts and COM onto its perpendicular plane, not blindly world XY.
    tangent = np.eye(3)[int(np.argmin(np.abs(up)))]
    tangent = tangent - up * np.dot(tangent, up)
    tangent /= np.linalg.norm(tangent)
    plane = np.column_stack((tangent, np.cross(up, tangent)))
    ground = {i for i in range(model.ngeom)
              if model.geom_bodyid[i] == 0 and model.geom_type[i] in
              (mujoco.mjtGeom.mjGEOM_PLANE, mujoco.mjtGeom.mjGEOM_HFIELD)}
    if not ground:
        raise ValueError("lower supported rest requires a world floor plane or heightfield")
    weld = int(model.body_weldid[chassis_bid])
    points, load_n = [], 0.0
    for ci, contact in enumerate(data.contact):
        g1, g2 = map(int, contact.geom)
        if g1 in ground:
            body_geom, sign = g2, 1.0
        elif g2 in ground:
            body_geom, sign = g1, -1.0
        else:
            continue
        if (chassis_only
                and int(model.body_weldid[model.geom_bodyid[body_geom]]) != weld):
            continue
        force = np.zeros(6)
        mujoco.mj_contactForce(model, data, ci, force)
        vertical = sign * float(np.dot(contact.frame.reshape(3, 3).T @ force[:3], up))
        if vertical > 0.01:
            load_n += vertical
            points.append(contact.pos @ plane)
    weight_n = float(model.body_subtreemass[chassis_bid] * g)
    if weight_n <= 0:
        raise ValueError("lower supported rest requires positive robot weight")
    margin = (support_margin_m(np.asarray(points), data.subtree_com[chassis_bid] @ plane)
              if len(points) >= 3 else 0.0)
    if not chassis_only:
        return {"ground_load_fraction": load_n / weight_n,
                "ground_load_n": load_n, "ground_margin_m": margin,
                "ground_contact_count": len(points)}
    velocity = np.zeros(6)
    mujoco.mj_objectVelocity(model, data, mujoco.mjtObj.mjOBJ_BODY,
                            chassis_bid, velocity, 0)
    body_up = data.xmat[chassis_bid].reshape(3, 3)[:, 2]
    tilt = math.degrees(math.acos(float(np.clip(np.dot(body_up, up), -1, 1))))
    return {"body_load_fraction": load_n / weight_n, "body_load_n": load_n,
            "body_margin_m": margin, "vertical_mps": abs(float(np.dot(velocity[3:], up))),
            "gyro_dps": float(np.degrees(np.linalg.norm(velocity[:3]))),
            "tilt_deg": tilt}


def rest_status(measured, previous_s, dt):
    """A bad tick resets the dwell; success never latches after support is lost."""
    if not math.isfinite(dt) or dt <= 0:
        raise ValueError("supported-rest dt must be positive and finite")
    finite = all(math.isfinite(float(v)) for v in measured.values())
    good = bool(finite
                and measured["body_load_fraction"] >= REST_LOAD_FRACTION
                and measured["body_margin_m"] >= REST_MARGIN_M
                and measured["vertical_mps"] <= REST_VERTICAL_MPS
                and measured["gyro_dps"] <= REST_GYRO_DPS
                and measured["tilt_deg"] <= REST_TILT_DEG)
    held_s = previous_s + dt if good else 0.0
    score = 0.0
    if finite:
        score = float(np.clip(measured["body_load_fraction"] / REST_LOAD_FRACTION, 0, 1)
                      * np.clip(measured["body_margin_m"] / REST_MARGIN_M, 0, 1))
        score *= math.exp(-0.5 * (
            (measured["vertical_mps"] / REST_VERTICAL_MPS) ** 2
            + (measured["gyro_dps"] / REST_GYRO_DPS) ** 2
            + (measured["tilt_deg"] / REST_TILT_DEG) ** 2))
    return held_s, held_s + 1e-9 >= REST_SECONDS, score


def lower_supported_rest_reward(env, goal, parts, reward):
    weight = rest_weight(env.cfg)
    if weight == 0:
        return reward
    if getattr(env._goal_traj, "mode", None) != "lower":
        env._lower_rest_s = 0.0
        return reward
    measured = measure_body_support(env.model, env.data, env._chassis_bid)
    env._lower_rest_s, success, score = rest_status(
        measured, env._lower_rest_s, env.dt)
    parts.update({"lower_rest_" + key: value for key, value in measured.items()})
    parts["lower_rest_held_s"] = env._lower_rest_s
    parts["lower_supported_rest_success"] = success
    # Keep the descent ramp's shaping. At its end, being at a height cannot
    # substitute for supported rest, and pressing below the floor is not paid.
    if goal is not None and abs(goal.height_ref - env._goal_traj.height[-1]) < 1e-9:
        for key in ("reward_task", "reward_still", "reward_height",
                    "reward_rise_finish"):
            reward -= parts.get(key, 0.0)
            parts[key] = 0.0
        parts["reward_lower_supported_rest"] = weight * score
        reward += parts["reward_lower_supported_rest"]
    return reward
