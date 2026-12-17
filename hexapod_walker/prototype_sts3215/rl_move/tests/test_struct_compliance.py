"""struct_compliance unit semantics (RISE_WALK_NEXT_48H P3 hook).

The module must (a) refuse to run without measured stiffnesses — the
directive forbids invented values — and (b) implement the quasi-static
series-spring math exactly.

Run: uv run python -m pytest rl_move/tests/test_struct_compliance.py -q
"""
from __future__ import annotations

import numpy as np
import pytest

from rl_move.sim.struct_compliance import N_JOINTS, StructCompliance


K = {"yaw": 400.0, "hip": 120.0, "knee": 80.0}   # test-only numbers


def test_disabled_returns_none():
    assert StructCompliance.from_cfg({}) is None
    assert StructCompliance.from_cfg(
        {"struct_comp": {"enabled": 0.0}}) is None


def test_enabled_without_measurements_refuses():
    with pytest.raises(ValueError, match="COMPLIANCE.md"):
        StructCompliance.from_cfg({"struct_comp": {"enabled": 1.0}})
    with pytest.raises(ValueError, match="k_knee"):
        StructCompliance.from_cfg({"struct_comp": {
            "enabled": 1.0, "k_yaw_nm_rad": 400.0,
            "k_hip_nm_rad": 120.0}})
    with pytest.raises(ValueError):
        StructCompliance({"yaw": 400.0, "hip": 0.0, "knee": 80.0})


def test_deflection_and_reported_pose():
    comp = StructCompliance(K)
    tau = np.zeros(N_JOINTS)
    tau[2] = 4.0                       # knee joint of leg 0, 4 N·m
    d = comp.deflection(tau)
    assert d[2] == pytest.approx(4.0 / 80.0)
    assert np.all(d[np.arange(N_JOINTS) != 2] == 0.0)
    q_phys = np.full(N_JOINTS, 0.5)
    rep = comp.reported_q(q_phys, tau)
    # Positive actuator effort twists the motor shaft ahead of the load.
    assert rep[2] == pytest.approx(0.5 + 4.0 / 80.0)
    assert rep[0] == pytest.approx(0.5)


@pytest.mark.parametrize("effort", [-.4, .4])
@pytest.mark.parametrize("axis", ["0 1 0", "0 -1 0"])
def test_encoder_sign_matches_two_sided_series_spring_mechanics(effort, axis):
    """Independent mechanical equilibrium, not a mirrored helper equation.

    A fixed tendon is a torsional spring between a motor shaft and load
    joint. Generalized positive effort advances the motor coordinate even
    when the hinge's world axis is reversed. Gravity is absent.
    """
    import mujoco
    kp, stiffness = 120., K["knee"]
    model = mujoco.MjModel.from_xml_string(f"""
    <mujoco><option gravity="0 0 0"/>
      <worldbody>
        <body><joint name="motor" type="hinge" axis="{axis}"/>
          <geom type="sphere" size=".01" mass=".1" contype="0" conaffinity="0"/>
        </body>
        <body pos="1 0 0"><joint name="load" type="hinge" axis="{axis}"/>
          <geom type="sphere" size=".01" mass=".1" contype="0" conaffinity="0"/>
        </body>
      </worldbody>
      <tendon><fixed name="series" stiffness="{stiffness}" springlength="0">
        <joint joint="motor" coef="1"/><joint joint="load" coef="-1"/>
      </fixed></tendon>
      <actuator><position joint="motor" kp="{kp}"/></actuator>
    </mujoco>""")
    data = mujoco.MjData(model)
    data.qpos[:] = [.23 + effort/stiffness, .23]
    data.ctrl[:] = data.qpos[0] + effort/kp
    data.qfrc_applied[1] = -effort
    mujoco.mj_forward(model, data)
    np.testing.assert_allclose(data.qacc, 0., atol=1e-9)
    assert data.qfrc_actuator[0] == pytest.approx(effort)
    assert data.qfrc_passive[1] == pytest.approx(effort)
    q_phys = np.full(N_JOINTS, data.qpos[1])
    tau = np.zeros(N_JOINTS)
    tau[2] = data.qfrc_actuator[0]
    assert StructCompliance(K).reported_q(q_phys, tau)[2] == pytest.approx(data.qpos[0])


def test_effective_kp_series_limit():
    comp = StructCompliance(K)
    kp = np.full(N_JOINTS, 120.0)
    eff = comp.effective_kp(kp)
    # knee: 120*80/200 = 48; series combo is below both members
    assert eff[2] == pytest.approx(48.0)
    assert np.all(eff < kp)
    assert np.all(eff < comp.k + 1e-9)
    # a very stiff structure changes nothing measurable
    stiff = StructCompliance({a: 1e9 for a in K})
    assert stiff.effective_kp(kp) == pytest.approx(kp, rel=1e-6)


@pytest.mark.parametrize("error_deg", [0., .1, -.1, .15, -.15, .3, -.3, 4., -4.])
def test_encoder_inverse_respects_deadband_and_saturated_effort(error_deg):
    from rl_move.sim.servo_model import deadband_position_target
    comp = StructCompliance(K)
    encoder = np.full(N_JOINTS, .23)
    goal = encoder + np.deg2rad(error_deg)
    effective = comp.effective_kp(np.full(N_JOINTS, 120.))
    deadband = np.full(N_JOINTS, np.deg2rad(.15))
    limit = np.full(N_JOINTS, .5)
    physical = comp.physical_q_from_reported(
        encoder, goal, kp_effective=effective, deadband_rad=deadband,
        torque_limit_nm=limit)
    # Forward through the unchanged CPU actuator law, independently of inverse.
    torque = np.clip(effective * (
        deadband_position_target(physical, goal, deadband) - physical), -limit, limit)
    np.testing.assert_allclose(comp.reported_q(physical, torque), encoder, atol=1e-14)
    if abs(error_deg) <= .15:
        np.testing.assert_allclose(physical, encoder, atol=1e-14)
    elif abs(error_deg) == 4.:
        np.testing.assert_allclose(abs(torque), limit)


@pytest.mark.parametrize("bad", ["nonfinite", "partial", "gain", "deadband", "limit"])
def test_encoder_inverse_refuses_an_undefined_constitutive_model(bad):
    comp = StructCompliance(K)
    kwargs = dict(q_encoder=np.zeros(N_JOINTS), q_goal=np.zeros(N_JOINTS),
                  kp_effective=comp.effective_kp(np.full(N_JOINTS, 120.)),
                  deadband_rad=np.zeros(N_JOINTS), torque_limit_nm=np.ones(N_JOINTS))
    if bad == "nonfinite": kwargs["q_encoder"][0] = np.nan
    if bad == "partial": kwargs["q_goal"] = np.zeros(17)
    if bad == "gain": kwargs["kp_effective"] = comp.k.copy()
    if bad == "deadband": kwargs["deadband_rad"][0] = -.1
    if bad == "limit": kwargs["torque_limit_nm"][0] = 0.
    with pytest.raises(ValueError, match="encoder inversion requires"):
        comp.physical_q_from_reported(**kwargs)


def test_dr_sample_stays_in_band_and_is_axis_shared():
    comp = StructCompliance(K, dr_lo=0.7, dr_hi=1.5)
    rng = np.random.default_rng(0)
    for _ in range(10):
        comp.sample(rng)
        scale = comp.k / comp._k_base
        assert np.all(scale >= 0.7 - 1e-12)
        assert np.all(scale <= 1.5 + 1e-12)
        # one scale per axis class, shared across the six legs
        for ax_i in range(3):
            s = scale[ax_i::3]
            assert np.allclose(s, s[0])


def test_dr_scale_shrinks_band_to_nominal():
    comp = StructCompliance(K, dr_lo=0.5, dr_hi=2.0)
    rng = np.random.default_rng(0)
    k0 = comp.sample(rng, scale=0.0)
    assert k0 == pytest.approx(comp.nominal_k)

    for _ in range(10):
        k = comp.sample(rng, scale=0.25)
        scale = k / comp.nominal_k
        assert np.all(scale >= 0.875 - 1e-12)
        assert np.all(scale <= 1.25 + 1e-12)
