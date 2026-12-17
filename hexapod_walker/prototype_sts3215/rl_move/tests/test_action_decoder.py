"""Actor output must produce the same joint targets in simulation and runtime."""
import numpy as np
import pytest

from rl_move.action_decoder import JointActionDecoder, joint_action_decoder_from_cfg


@pytest.mark.parametrize("goal", [
    {},
    {"joint_action_bias_hip_deg": 40., "joint_action_bias_knee_deg": 35.},
    {"joint_action_bias_hip_deg": 40., "joint_action_bias_knee_deg": 35.,
     "joint_action_box_yaw_deg": 15., "joint_action_box_hip_deg": 20.,
     "joint_action_box_knee_deg": 25.},
    {"joint_action_bias_hip_deg": 400., "joint_action_bias_knee_deg": -400.},
    {"joint_action_box_hip_deg": 20.},
])
def test_exported_decoder_matches_actual_sim_action_mapping(monkeypatch, goal):
    from rl_move.config import load_config
    from rl_move.sim.joint_task import SimHexapodJointGoalEnv
    from rl_move.sim.servo_model import SimServoParams

    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = load_config()
    cfg["goal"].update(goal)
    env = SimHexapodJointGoalEnv(
        cfg=cfg, params=SimServoParams.from_cfg(cfg), randomize=False,
        episode_seconds=.1, seed=0)
    try:
        decoder = JointActionDecoder.from_meta({
            "action_decoder": joint_action_decoder_from_cfg(cfg)})
        actions = np.vstack((np.zeros(18), np.ones(18), -np.ones(18),
                             np.random.default_rng(7).uniform(-1, 1, (64, 18))))
        for action in actions:
            expected, ok, error = env._act_to_q(action)
            assert ok and not error
            np.testing.assert_allclose(decoder.decode(action), expected,
                                       rtol=0, atol=1e-14)
    finally:
        env.close()


def test_slew_candidate_zero_output_means_standing_pose():
    decoder = JointActionDecoder.from_contract(joint_action_decoder_from_cfg({
        "goal": {"joint_action_bias_hip_deg": 40., "joint_action_bias_knee_deg": 35.,
                 "joint_action_box_yaw_deg": 15., "joint_action_box_hip_deg": 20.,
                 "joint_action_box_knee_deg": 25.}}))
    np.testing.assert_allclose(np.rad2deg(decoder.decode(np.zeros(18))),
                               [0., 20., 100.] * 6, atol=1e-12)
    # First observed L0 action from the failed hardware trial; legacy decoding
    # incorrectly proposed hip -19.31 degrees and tibia 65.34 degrees.
    action = np.zeros(18)
    action[:3] = [-.0633, .0115, .004]
    np.testing.assert_allclose(np.rad2deg(decoder.decode(action))[:3],
                               [-.9495, 20.23, 100.1], atol=1e-12)


def test_legacy_map_requires_explicit_metadata():
    with pytest.raises(ValueError, match="missing action_decoder"):
        JointActionDecoder.from_meta({})
    decoder = JointActionDecoder.from_meta({
        "action_decoder": joint_action_decoder_from_cfg({})})
    np.testing.assert_allclose(np.rad2deg(decoder.decode(np.zeros(18))),
                               [0., -20., 65.] * 6, atol=1e-12)


@pytest.mark.parametrize("key,value", [
    ("version", True), ("kind", "cartesian"), ("joint_frame", "mujoco_rel"),
    ("clip_to_axis_limits", False), ("center_deg", [0.] * 17),
    ("center_deg", [float("nan")] * 18), ("half_range_deg", [-1.] * 18),
])
def test_invalid_contract_is_refused(key, value):
    contract = joint_action_decoder_from_cfg({})
    contract[key] = value
    with pytest.raises(ValueError):
        JointActionDecoder.from_contract(contract)


def test_cartesian_policy_cannot_be_exported_as_joint_actions():
    with pytest.raises(ValueError, match="Cartesian"):
        joint_action_decoder_from_cfg({"goal": {"walk_cart_foot_box_x_m": .01}})
