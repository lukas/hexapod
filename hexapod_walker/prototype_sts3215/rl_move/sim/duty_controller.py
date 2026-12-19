"""Opt-in offline replacement experiment for the fitted position actuator.

The stationary P32/min-start16/deadzones1 observations establish unsigned
duty, not Nm or a dynamic servo law. This candidate assumes error-correcting
hinge sign and extends the integer-count law continuously between counts.
It does not invent a raw encoder quantization origin, D/I, back-EMF, or a
calibrated duty-to-torque conversion. ``full_duty_torque_nm`` is a required
CONDITIONAL scale at 1000 duty units, before the actual register48 clamp.

Use after replay reset/placement, never as a deployment configuration::

    with DutyLawReplay(env, full_duty_torque_nm=conditional_scale,
                       torque_limit_units=recorded_limits,
                       initial_torque_nm=initial_effort,
                       torque_enabled=recorded_enable) as controller:
        # Update set_registers(...) at recorded register events.
        env._advance()
        diagnostics = controller.last

ServoProfile's latency, slew, and stopping deadband remain unchanged. Only
the subsequent physical soft deadband/Keff actuator is replaced. Feedback
is q_physical + previous_substep_actuator_torque/Ks, using StructCompliance;
this explicit one-substep effort lag avoids an algebraic loop. Initial
effort is caller-supplied (zero is appropriate for a torque-off start).
No second Keff rescaling is applied. Passive DOF damping/friction remain.
Reset while attached is rejected; context exit restores actuator settings
and controls, not the simulated physical state or elapsed profile history.
"""
from __future__ import annotations

import numpy as np

from hexapod_core.joint_frame import N_JOINTS, RAD2DEG
from .servo_model import COUNTS_PER_DEG


def _requested_duty(error):
    return np.sign(error) * np.where(
        np.abs(error) <= 1., 0., 16. + 8. * (np.abs(error) - 1.))


def signed_duty_units(error_counts, torque_limit_units, torque_enabled=True):
    """P32 static candidate, signed in the same hinge frame as the error.

    Register48 is an integer in 0..1000 (0.1% duty units), not Nm.
    Direction is a modeling assumption: captured telemetry lost that bit.
    """
    error = np.asarray(error_counts, dtype=float)
    limit = np.asarray(torque_limit_units, dtype=float)
    enabled = np.asarray(torque_enabled)
    if (not np.all(np.isfinite(error)) or not np.all(np.isfinite(limit))
            or np.any(limit < 0) or np.any(limit > 1000)
            or np.any(limit != np.floor(limit)) or enabled.dtype.kind != "b"):
        raise ValueError("duty law requires finite errors, integer register48 "
                         "in 0..1000, and boolean torque enable")
    return np.where(enabled, np.clip(_requested_duty(error), -limit, limit), 0.)


def _joints(value, name):
    arr = np.asarray(value, dtype=float)
    if arr.ndim == 0:
        arr = np.full(N_JOINTS, arr)
    if arr.shape != (N_JOINTS,) or not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} requires a finite scalar or {N_JOINTS}-vector")
    return arr.copy()


class DutyLawReplay:
    """Scoped CPU replay hook; all angle/effort vectors use hinge order.

    ``last`` records the most recent substep's input encoder/error, signed
    requested and clamped duty, Nm cap/output, and register saturation mask.
    Enable changes take effect at the next substep, including limp=True.
    """

    _FIELDS = ("actuator_gainprm", "actuator_biasprm", "actuator_forcerange",
               "actuator_forcelimited", "actuator_ctrllimited")

    def __init__(self, env, *, full_duty_torque_nm, torque_limit_units,
                 initial_torque_nm, torque_enabled=True):
        self.env = env
        self.full_duty_torque_nm = _joints(full_duty_torque_nm, "full duty Nm")
        if np.any(self.full_duty_torque_nm <= 0):
            raise ValueError("conditional full-duty torque must be positive")
        self.previous_torque_nm = _joints(initial_torque_nm, "initial torque")
        self.set_registers(torque_limit_units=torque_limit_units,
                           torque_enabled=torque_enabled)
        self.last = {}
        self._saved = None

    def set_registers(self, *, torque_limit_units, torque_enabled):
        limits = _joints(torque_limit_units, "register48")
        enabled = np.asarray(torque_enabled)
        if enabled.ndim == 0:
            enabled = np.full(N_JOINTS, enabled)
        if enabled.shape != (N_JOINTS,):
            raise ValueError(f"torque enable requires scalar or {N_JOINTS}-vector")
        signed_duty_units(np.zeros(N_JOINTS), limits, enabled)
        self.torque_limit_units = limits
        self.torque_enabled = enabled.copy()

    def __enter__(self):
        env, model = self.env, self.env.model
        if self._saved is not None or getattr(env, "_experimental_force_controller", None) is not None:
            raise RuntimeError("detach the existing experimental force controller first")
        if env._profile is None:
            raise RuntimeError("reset/setup the replay profile before attaching duty control")
        if env._joint_series_flex is not None or env._leg_mount_flex is not None:
            raise ValueError("duty replay currently supports rigid or virtual struct_comp only")
        if env._struct_comp is not None and env._struct_comp_k is None:
            raise ValueError("initialize episode structural stiffness before duty replay")
        rows = env._pos_act
        if (len(rows) != N_JOINTS
                or np.any(model.actuator_dyntype[rows] != 0)
                or np.any(model.actuator_gaintype[rows] != 0)
                or np.any(model.actuator_biastype[rows] != 1)
                or not np.all(model.actuator_gear[rows, 0] == 1)
                or np.any(model.actuator_gear[rows, 1:] != 0)):
            raise ValueError("duty replay requires stateless affine unit-gear position actuators")
        self._saved = {name: getattr(model, name)[rows].copy() for name in self._FIELDS}
        self._saved_ctrl = env.data.ctrl[rows].copy()
        model.actuator_gainprm[rows] = 0.
        model.actuator_gainprm[rows, 0] = 1.
        model.actuator_biasprm[rows] = 0.
        model.actuator_ctrllimited[rows] = 0
        model.actuator_forcelimited[rows] = 1
        model.actuator_forcerange[rows] = np.column_stack(
            (-self.full_duty_torque_nm, self.full_duty_torque_nm))
        env.data.ctrl[rows] = 0.
        env._experimental_force_controller = self
        return self

    def __exit__(self, exc_type, exc, tb):
        for name, value in self._saved.items():
            getattr(self.env.model, name)[self.env._pos_act] = value
        self.env.data.ctrl[self.env._pos_act] = self._saved_ctrl
        self.env._experimental_force_controller = None
        self._saved = None

    def before_substep(self, target_rad, *, torque_off=False):
        env = self.env
        q = env.data.qpos[env._qadr].copy()
        if env._struct_comp is not None:
            q = env._struct_comp.reported_q(q, self.previous_torque_nm,
                                          k=env._struct_comp_k)
        error = (_joints(target_rad, "profile target") - q) * RAD2DEG * COUNTS_PER_DEG
        # Do not apply the old physical soft deadband or structural Keff.
        requested = _requested_duty(error)
        enabled = self.torque_enabled & ~np.bool_(torque_off)
        duty = signed_duty_units(error, self.torque_limit_units, enabled)
        torque = duty / 1000. * self.full_duty_torque_nm
        self.last = dict(encoder_rad=q.copy(), error_counts=error,
                         unclamped_duty_units=requested, duty_units=duty,
                         cap_nm=np.where(enabled, self.torque_limit_units / 1000.
                                         * self.full_duty_torque_nm, 0.),
                         torque_nm=torque.copy(),
                         saturated=enabled & (np.abs(requested) > self.torque_limit_units))
        return torque

    def after_substep(self):
        self.previous_torque_nm = self.env.data.qfrc_actuator[self.env._vadr].copy()
