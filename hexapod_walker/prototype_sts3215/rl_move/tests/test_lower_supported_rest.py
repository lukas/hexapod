"""Supported-sit mechanics, not a learned-policy performance gate."""
from types import SimpleNamespace

import numpy as np
import pytest

from rl_move.sim.goal_task import GoalGenerator
from rl_move.sim import lower_rest
from rl_move.sim.eval_checkpoint import _success


def _good():
    return dict(body_load_fraction=1., body_load_n=34., body_margin_m=.04,
                vertical_mps=0., gyro_dps=0., tilt_deg=0.)


def test_deeper_lower_reference_preserves_existing_partial_and_belly_starts():
    cfg = {"actions": {"max_height_mm": 100},
           "goal": {"lower_depth_mm": [80, 80], "lower_partial_frac": 1.}}
    gen = GoalGenerator(cfg)
    traj = gen.sample(np.random.default_rng(0), 700, .02, force_mode="lower")
    assert traj.height[-1] == pytest.approx(-.08 + traj.crouch_dz)
    assert traj.start_at == "crouch"
    assert traj.height[0] == 0.
    assert .3 * .08 <= traj.crouch_dz <= .8 * .08
    cfg["goal"]["lower_belly_start_frac"] = 1.
    traj = GoalGenerator(cfg).sample(np.random.default_rng(0), 700, .02,
                                    force_mode="lower")
    assert traj.start_at == "zero" and not traj.height.any()
    assert GoalGenerator({"actions": {"max_height_mm": 100}}).lower_m == (.025, .055)


@pytest.mark.parametrize("depths", [[80], [0, 80], [85, 75], [70, 101], [70, float("nan")]])
def test_bad_lower_depth_is_rejected_without_silent_clipping(depths):
    with pytest.raises(ValueError, match="lower_depth_mm"):
        GoalGenerator({"actions": {"max_height_mm": 100},
                       "goal": {"lower_depth_mm": depths}})


@pytest.mark.parametrize("key,value", [
    ("body_load_fraction", .89), ("body_margin_m", 0.),
    ("vertical_mps", .006), ("gyro_dps", 6.), ("tilt_deg", 11.),
    ("body_load_fraction", float("nan")),
])
def test_perching_motion_or_unknown_support_resets_dwell(key, value):
    sample = _good()
    sample[key] = value
    held, success, _ = lower_rest.rest_status(sample, 2., .02)
    assert held == 0 and not success


def test_rest_requires_consecutive_seconds_and_is_not_latched():
    held = 0.
    for _ in range(49):
        held, success, _ = lower_rest.rest_status(_good(), held, .02)
        assert not success
    held, success, score = lower_rest.rest_status(_good(), held, .02)
    assert success and score == 1.
    lost = {**_good(), "body_load_fraction": 0.}
    assert lower_rest.rest_status(lost, held, .02)[:2] == (0., False)


def test_terminal_reward_retires_height_income_but_keeps_motion_penalties(monkeypatch):
    monkeypatch.setattr(lower_rest, "measure_body_support", lambda *_: _good())
    env = SimpleNamespace(cfg={"reward": {"k_lower_supported_rest": 2}},
                          _goal_traj=SimpleNamespace(mode="lower", height=[0., -.08]),
                          model=None, data=None, _chassis_bid=1, _lower_rest_s=.98, dt=.02)
    original = {"reward_task": 1., "reward_height": -.5,
                "reward_still": .2, "reward_rise_finish": .8,
                "reward_gyro": -.3, "reward_action_delta": -.1}
    parts = original.copy()
    result = lower_rest.lower_supported_rest_reward(
        env, SimpleNamespace(height_ref=-.08), parts, sum(original.values()))
    assert result == pytest.approx(2. - .3 - .1)
    assert parts["lower_supported_rest_success"]
    assert parts["reward_gyro"] == -.3
    parts = original.copy()
    result = lower_rest.lower_supported_rest_reward(
        env, SimpleNamespace(height_ref=-.04), parts, sum(original.values()))
    assert result == sum(original.values())  # ramp shaping retained
    env.cfg = {}
    parts = original.copy()
    assert lower_rest.lower_supported_rest_reward(env, None, parts, 3.) == 3.
    assert parts == original


def test_eval_success_requires_supported_rest_when_task_requests_it():
    assert not _success("lower", False, {"height_err_end_mm": 0.,
                                        "lower_supported_rest_success": False})
    assert _success("lower", False, {"height_err_end_mm": 40.,
                                    "lower_supported_rest_success": True})
    assert not _success("lower", True, {"lower_supported_rest_success": True})
    assert _success("lower", False, {"height_err_end_mm": 0.})  # legacy reports


def test_cpu_trainer_summary_cannot_count_hover_as_supported_sit():
    from rl_move.sim.train_ppo_sim import _rollout_stats

    class Env:
        def reset(self):
            return np.zeros(68), {"goal_mode": "lower"}

        def step(self, _action):
            return np.zeros(68), 0., False, True, {
                "roll_deg": 0., "pitch_deg": 0., "height_err_mm": 0.,
                "lower_supported_rest_success": False}

    stats = _rollout_stats(Env(), lambda _: np.zeros(18), 1)
    assert stats["survived"] == 1 and stats["lower_completed"] == 0


def _contact_fixture(*, articulated, gravity="0 0 -9.81"):
    mujoco = pytest.importorskip("mujoco")
    # Four fixed support points, either welded to the chassis or attached
    # through a joint. Both bear the same mass; only the former prove rest.
    joint = '<joint type="slide" axis="0 0 1" range="0 0.00001" damping="100"/>' if articulated else ''
    pads = ''.join(f'<geom type="sphere" size=".01" pos="{x} {y} -.04" mass=".01"/>'
                   for x, y in [(-.06, -.06), (-.06, .06), (.06, -.06), (.06, .06)])
    xml = f'''<mujoco><option timestep=".002" gravity="{gravity}"/>
      <worldbody><geom type="plane" size="1 1 .01"/>
      <body name="chassis" pos="0 0 .05"><freejoint/>
      <geom type="box" size=".02 .02 .01" mass="1" contype="0" conaffinity="0"/>
      <body name="support">{joint}{pads}</body></body></worldbody></mujoco>'''
    model = mujoco.MjModel.from_xml_string(xml)
    data = mujoco.MjData(model)
    for _ in range(200):
        mujoco.mj_step(model, data)
    return model, data, model.body("chassis").id


def test_actual_contact_forces_count_welded_support_but_not_articulated_feet():
    body = lower_rest.measure_body_support(*_contact_fixture(articulated=False))
    assert body["body_load_fraction"] == pytest.approx(1., abs=.01)
    assert body["body_margin_m"] > .05
    foot = lower_rest.measure_body_support(*_contact_fixture(articulated=True))
    assert foot["body_load_fraction"] == 0.
    assert foot["body_margin_m"] == 0.


def test_support_measurement_uses_randomized_gravity_frame():
    measured = lower_rest.measure_body_support(
        *_contact_fixture(articulated=False, gravity="0.5 0 -9.81"))
    assert measured["body_load_fraction"] == pytest.approx(1., abs=.01)
    assert measured["body_margin_m"] > .05
    assert 2. < measured["tilt_deg"] < 4.
    assert measured["vertical_mps"] < .001


@pytest.mark.parametrize("reverse_geoms", [False, True])
def test_light_foot_support_is_independent_of_loaded_slip(monkeypatch, reverse_geoms):
    import mujoco
    from rl_move.sim.compare_standup import CONTACT_N
    from rl_move.sim.grounding_probe import LoadedFootMetrics
    from hexapod_core.joint_frame import N_LEGS

    model, data, chassis = _contact_fixture(articulated=True)
    assert data.ncon == 4
    if reverse_geoms:
        for contact in data.contact:
            contact.geom[:] = contact.geom[::-1]
    loads = [.43468, 1., 1., 1.]

    def force(_model, _data, index, out):
        contact = data.contact[index]
        sign = 1. if model.geom_bodyid[contact.geom[0]] == 0 else -1.
        out[:3] = contact.frame.reshape(3, 3) @ np.array([0., 0., sign * loads[index]])

    monkeypatch.setattr(mujoco, "mj_contactForce", force)
    support = lower_rest.measure_ground_support(model, data, chassis)
    assert support["ground_contact_count"] == 4
    assert support["ground_load_n"] == pytest.approx(sum(loads))
    assert support["ground_margin_m"] > .05
    assert lower_rest.measure_body_support(model, data, chassis)["body_load_n"] == 0.

    metric = LoadedFootMetrics()
    xyz, feet = np.zeros((N_LEGS, 3)), np.zeros(N_LEGS)
    feet[0] = loads[0]
    assert 0.01 < feet[0] < CONTACT_N
    metric.add(xyz, feet, 3.)
    xyz[0, 0] = .03
    metric.add(xyz, feet, 3.)
    assert metric.anchor[0] is None and metric.worst_mm == 0.


@pytest.mark.parametrize("force_n", [0.01, 0.005, 0., -1.])
def test_ground_support_retains_positive_contact_cutoff(monkeypatch, force_n):
    import mujoco
    model, data, chassis = _contact_fixture(articulated=True)

    def force(_model, _data, index, out):
        out[:3] = data.contact[index].frame.reshape(3, 3) @ np.array([0., 0., force_n])

    monkeypatch.setattr(mujoco, "mj_contactForce", force)
    measured = lower_rest.measure_ground_support(model, data, chassis)
    assert measured["ground_contact_count"] == 0
    assert measured["ground_load_n"] == 0.
    assert measured["ground_margin_m"] == 0.


def test_reset_and_mode_switch_clear_rest_dwell(monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh")
    from rl_move.config import load_config
    from rl_move.sim.joint_task import SimHexapodJointGoalEnv
    cfg = load_config()
    cfg.setdefault("reward", {})["k_lower_supported_rest"] = 2.
    env = SimHexapodJointGoalEnv(cfg=cfg, seed=0)
    try:
        env.reset(seed=0)
        env._lower_rest_s = 2.
        env.reset(seed=1)
        assert env._lower_rest_s == 0.
        env._lower_rest_s = 2.
        env._seq_reset_mode_state("lower", 0, -.08)
        assert env._lower_rest_s == 0.
    finally:
        env.close()
