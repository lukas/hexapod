"""Mechanical duty-candidate checks; no rollout or physical robot access."""
from types import SimpleNamespace

import mujoco
import numpy as np
import pytest

from hexapod_core.joint_frame import N_JOINTS, SIM_JOINT_NAMES, joint_index
from rl_move.sim.duty_controller import DutyLawReplay, signed_duty_units
from rl_move.sim.servo_model import (
    COUNTS_PER_DEG, joint_qpos_addrs, joint_qvel_addrs, position_actuator_ids,
)
from rl_move.sim.struct_compliance import StructCompliance

COUNT_RAD = np.deg2rad(1. / COUNTS_PER_DEG)


def test_observed_integer_cases_sign_and_register_cap():
    # Settled recorded errors included 13, 23, 28, 34; small cases test
    # the discontinuity and boundary. Sign is assumed error-correcting.
    errors = np.array([0, 1, 2, 3, 13, 23, 28, 34, 100])
    expected = [0, 0, 24, 32, 112, 192, 232, 280, 700]
    np.testing.assert_array_equal(signed_duty_units(errors, 700), expected)
    np.testing.assert_array_equal(signed_duty_units(-errors, 700), -np.array(expected))
    np.testing.assert_array_equal(signed_duty_units(errors, 0), 0)
    np.testing.assert_array_equal(signed_duty_units(errors, 700, False), 0)


@pytest.mark.parametrize("limit", [-1, 1001, 2.5, np.nan])
def test_register_requires_explicit_valid_integer(limit):
    with pytest.raises(ValueError, match="register48"):
        signed_duty_units(4, limit)


@pytest.fixture
def bench(monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "primitive")
    bodies = "".join(
        f'<body pos="{i} 0 0"><joint name="{name}" axis="0 -1 0" '
        'damping=".28" frictionloss=".02"/>'
        '<geom type="sphere" size=".01" mass=".1"/></body>'
        for i, name in enumerate(SIM_JOINT_NAMES))
    actuators = "".join(
        f'<position name="{name}" joint="{name}" kp="137" '
        'ctrllimited="true" ctrlrange="-.1 .1" '
        'forcelimited="true" forcerange="-2.2 2.2"/>'
        for name in SIM_JOINT_NAMES)
    model = mujoco.MjModel.from_xml_string(
        f'<mujoco><option gravity="0 0 0"/><worldbody>{bodies}</worldbody>'
        f'<actuator>{actuators}</actuator></mujoco>')
    comp = StructCompliance(dict(yaw=400., hip=180., knee=120.))
    return SimpleNamespace(model=model, data=mujoco.MjData(model),
                           _qadr=joint_qpos_addrs(model),
                           _vadr=joint_qvel_addrs(model),
                           _pos_act=position_actuator_ids(model),
                           _struct_comp=comp, _struct_comp_k=comp.nominal_k,
                           _joint_series_flex=None, _leg_mount_flex=None,
                           _profile=object(), _experimental_force_controller=None)


def test_force_uses_lagged_encoder_not_physical_error_or_keff(bench):
    hip = joint_index(0, "hip")
    previous = np.zeros(N_JOINTS)
    previous[hip] = 180. * 10. * COUNT_RAD
    target = np.zeros(N_JOINTS)
    target[hip] = 12. * COUNT_RAD
    with DutyLawReplay(bench, full_duty_torque_nm=10., torque_limit_units=700,
                       initial_torque_nm=previous) as duty:
        output = duty.before_substep(target)
        assert duty.last["error_counts"][hip] == pytest.approx(2.)
        assert output[hip] == pytest.approx(.24)
        bench.data.ctrl[bench._pos_act] = output
        mujoco.mj_forward(bench.model, bench.data)  # force evaluation, no integration
        assert bench.data.qfrc_actuator[bench._vadr[hip]] == pytest.approx(.24)
        # mj_forward cannot update the explicit lag until after_substep.
        np.testing.assert_array_equal(duty.previous_torque_nm, previous)
        duty.after_substep()
        assert duty.previous_torque_nm[hip] == pytest.approx(.24)
        duty.before_substep(target)
        assert duty.last["encoder_rad"][hip] == pytest.approx(.24 / 180.)


def test_enable_register_changes_limp_passives_and_restoration(bench):
    saved = {name: getattr(bench.model, name).copy() for name in DutyLawReplay._FIELDS}
    damping = bench.model.dof_damping.copy()
    friction = bench.model.dof_frictionloss.copy()
    bench.data.ctrl[:] = .03
    bench.data.qvel[:] = 1.
    target = np.full(N_JOINTS, 200. * COUNT_RAD)
    with pytest.raises(RuntimeError, match="deliberate"):
        with DutyLawReplay(bench, full_duty_torque_nm=10., torque_limit_units=700,
                           initial_torque_nm=np.zeros(N_JOINTS)) as duty:
            np.testing.assert_allclose(duty.before_substep(target), 7.)
            assert np.all(duty.last["saturated"])
            duty.set_registers(torque_limit_units=200, torque_enabled=False)
            bench.data.ctrl[:] = duty.before_substep(target)
            mujoco.mj_forward(bench.model, bench.data)
            np.testing.assert_array_equal(bench.data.qfrc_actuator, 0.)
            np.testing.assert_allclose(bench.data.qfrc_passive, -.28)
            duty.set_registers(torque_limit_units=200, torque_enabled=True)
            np.testing.assert_allclose(duty.before_substep(target), 2.)
            np.testing.assert_array_equal(duty.before_substep(target, torque_off=True), 0.)
            np.testing.assert_array_equal(duty.last["cap_nm"], 0.)
            # Production reset must fail before modifying model/profile.
            from rl_move.sim.sim_env import SimHexapodBalanceEnv
            with pytest.raises(RuntimeError, match="before reset"):
                SimHexapodBalanceEnv.reset(bench)
            raise RuntimeError("deliberate context exception")
    assert bench._experimental_force_controller is None
    for name, value in saved.items():
        np.testing.assert_array_equal(getattr(bench.model, name), value)
    np.testing.assert_array_equal(bench.model.dof_damping, damping)
    np.testing.assert_array_equal(bench.model.dof_frictionloss, friction)
    np.testing.assert_array_equal(bench.data.ctrl, .03)


def test_rejects_uninitialized_or_alternate_compliance_without_mutation(bench):
    bench._joint_series_flex = object()
    gains = bench.model.actuator_gainprm.copy()
    with pytest.raises(ValueError, match="virtual struct_comp"):
        with DutyLawReplay(bench, full_duty_torque_nm=10., torque_limit_units=700,
                           initial_torque_nm=np.zeros(N_JOINTS)):
            pass
    np.testing.assert_array_equal(bench.model.actuator_gainprm, gains)


def test_advance_routes_profile_events_and_updates_effort_once_per_substep(bench):
    """Exercise the real loop with static force evaluation replacing mj_step."""
    from rl_move.sim.sim_env import SimHexapodBalanceEnv
    calls = []

    def force_only(model, data):
        calls.append(data.ctrl.copy())
        mujoco.mj_forward(model, data)

    bench._mujoco = SimpleNamespace(mj_step=force_only,
                                    mj_objectVelocity=mujoco.mj_objectVelocity,
                                    mjtObj=mujoco.mjtObj)
    bench._ep_rand = None
    bench._substeps = 2
    bench._walk_push_torque_nm = lambda: 0.
    bench._ext_push_force_n = lambda: (0., 0.)
    bench._foot_catch_owns_row = False
    bench._backlash = None
    bench._backlash_prev_force = np.zeros(N_JOINTS)
    bench._chassis_bid = 0
    bench._imu_prev_v = None
    bench._imu_f_accum = np.zeros(3)
    bench._imu_f_n = 0
    bench._gyro_accum = np.zeros(0)  # bench has no gyro sensor
    bench._gyro_adr = 0
    bench._gyro_n = 0
    with DutyLawReplay(bench, full_duty_torque_nm=10., torque_limit_units=700,
                       initial_torque_nm=np.zeros(N_JOINTS)) as duty:
        def profile_tick(h, *, load_nm):
            # A replay register event inside the existing tick wrapper.
            duty.set_registers(torque_limit_units=20, torque_enabled=True)
            return np.full(N_JOINTS, 2. * COUNT_RAD)
        bench._profile = SimpleNamespace(tick=profile_tick)
        mujoco.mj_forward(bench.model, bench.data)
        SimHexapodBalanceEnv._advance(bench)
        assert len(calls) == 2
        np.testing.assert_allclose(calls[0], .2)
        hip = joint_index(0, "hip")
        assert calls[1][hip] < calls[0][hip]
        np.testing.assert_allclose(duty.previous_torque_nm, calls[1])
        assert bench.data.time == 0.  # no dynamics were integrated
