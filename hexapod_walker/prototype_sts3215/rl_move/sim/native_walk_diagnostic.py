"""Offline native-hinge actor replay; does not export or admit a policy."""
from copy import deepcopy
from dataclasses import replace
import numpy as np
from hexapod_core.joint_frame import (robot_abs_rad_to_mujoco_rel_rad as to_native,
                                    mujoco_rel_rad_to_robot_abs_rad as to_absolute)
from hexapod_core.hardware_envelope import clip_robot_abs, stops_for
from rl_move.safety import SafetyLayer
from .joint_task import action_to_q_rad


def native_joint_observation(state, nominal_absolute, cfg):
    """Convert position, velocity and reference through the shared linear map."""
    obs = cfg.get("obs", {})
    return np.concatenate(((to_native(state.joint_position)-to_native(nominal_absolute))
                           / float(obs.get("q_scale", 1.)),
                           to_native(state.joint_velocity)/float(obs.get("qd_scale", 2.))))


class NativeFrameSafety:
    """Original native slew/axis filter, then reported physical-envelope clip."""
    def __init__(self, cfg, held_absolute, tilt_reference):
        native_cfg = deepcopy(cfg)
        for key in ("hip_min_deg", "knee_hinge_max_deg"):
            native_cfg.setdefault("safety", {}).pop(key, None)
        self.native = SafetyLayer(native_cfg)
        self.native.set_nominal(to_native(held_absolute))
        self.native.set_tilt_reference(*tilt_reference)
        self.envelope = stops_for("hexapod2")
        self.clipped_ticks = 0
        self.max_envelope_clip_deg = 0.
        self.max_native_command_delta_deg = 0.
        self.max_absolute_command_delta_deg = 0.

    def __getattr__(self, name):
        return getattr(self.native, name)

    def filter(self, proposed_absolute, state, **kwargs):
        old = self.native._last_safe.copy()
        native_state = replace(state, joint_position=to_native(state.joint_position),
            joint_velocity=to_native(state.joint_velocity),
            commanded_position=to_native(state.commanded_position))
        native_goal, status = self.native.filter(to_native(proposed_absolute), native_state, **kwargs)
        absolute = to_absolute(native_goal)
        checked = clip_robot_abs(absolute, *self.envelope, radians=True)
        error = float(np.max(np.abs(checked-absolute)))
        if error > 1e-12:
            self.clipped_ticks += 1
            self.max_envelope_clip_deg = max(self.max_envelope_clip_deg,float(np.rad2deg(error)))
            self.native._last_safe = to_native(checked)
        native_delta=float(np.rad2deg(np.max(np.abs(to_native(checked)-old))))
        self.max_native_command_delta_deg=max(self.max_native_command_delta_deg,native_delta)
        self.max_absolute_command_delta_deg=max(self.max_absolute_command_delta_deg,
            float(np.rad2deg(np.max(np.abs(checked-to_absolute(old))))))
        if native_delta > np.rad2deg(self.native.max_dq)+1e-9:
            raise ValueError("physical-envelope clipping violates native slew; diagnostic cannot claim original contract")
        return checked, status


class NativeWalkActor:
    def __init__(self, model, env):
        self.model, self.env = model, env

    def predict(self, observation, **kwargs):
        observation = np.asarray(observation).copy()
        if observation.shape != (75,):
            raise ValueError("native diagnostic requires verified single-frame obs75")
        observation[:36] = native_joint_observation(self.env._state,self.env._q_nom,self.env.cfg)
        return self.model.predict(observation, **kwargs)


def install_native_adapter(env, model):
    """Install after explicit nominal held reset; no reset/goal mutation."""
    if env._deployed_transport is not None or env._profile_ramp_dq_rad is not None:
        raise ValueError("offline native diagnostic does not support deployed transport/profile ramps")
    if env.n_act != 18 or not np.isclose(env.dt,.01):
        raise ValueError("native diagnostic requires18 actions and100Hz")
    env.safety = NativeFrameSafety(env.cfg, env._cmd, env._tilt_ref0)
    env._act_to_q = lambda action: (to_absolute(action_to_q_rad(action)), True, "")
    return NativeWalkActor(model, env)
