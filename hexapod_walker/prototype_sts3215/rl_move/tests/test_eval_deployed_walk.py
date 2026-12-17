"""A deployed observation claim excludes privileged velocity and true qdot."""
import copy

import numpy as np
import pytest


def test_initial_model_attitude_requires_explicit_finite_provenance():
    from rl_move.sim.eval_deployed_walk import initial_model_attitude
    rp, record = initial_model_attitude(2., -3., "selected support-plane fit")
    np.testing.assert_allclose(rp, np.deg2rad([2., -3.]))
    assert record["provenance"] == "selected support-plane fit"
    for roll, pitch, source in [(np.nan, 0., "fit"), (0., np.inf, "fit"), (0., 0., " ")]:
        with pytest.raises(ValueError, match="explicit provenance"):
            initial_model_attitude(roll, pitch, source)

from rl_move.action_decoder import joint_action_decoder_from_cfg
from rl_move.config import load_config
from rl_move.sim.eval_deployed_walk import (
    deployed_walk_config, initial_motor_goal, motion_metrics,
    require_deployed_observations, seed_initial_motor_target, place_encoder_hold)


@pytest.mark.parametrize("compliant", [False, True])
def test_encoder_hold_reconstructs_observation_without_rebasing_goal(monkeypatch, compliant):
    from hexapod_core.joint_frame import walk_start_pose_degrees
    from rl_move.sim.servo_model import SimServoParams
    from rl_move.sim.walk_task import SimHexapodJointWalkEnv
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = _config()
    cfg["struct_comp"]["enabled"] = int(compliant)
    env = SimHexapodJointWalkEnv(cfg=cfg, params=SimServoParams.from_cfg(cfg),
                               randomize=False, episode_seconds=1., seed=0)
    try:
        env.reset(seed=0)
        reference = env._observation_q_nom().copy()
        encoder = np.deg2rad(walk_start_pose_degrees())
        # Opposite effort signs, and a relative knee distinct from absolute tibia.
        goal = encoder + np.deg2rad([.4, 2., -1., -.4, -2., 1.] * 3)
        record = place_encoder_hold(env, encoder, goal)
        env._deployed_transport.reset()
        measured = env._read_state().joint_position
        np.testing.assert_allclose(measured, encoder, atol=1e-12)
        np.testing.assert_array_equal(env._cmd, goal)
        np.testing.assert_array_equal(env.safety._last_safe, goal)
        np.testing.assert_array_equal(env._observation_q_nom(), reference)
        assert record["max_encoder_residual_rad"] < 1e-12
        assert record["equilibrium_claimed"] is False
        assert np.max(abs(env.data.qacc)) > 0.  # Constitutive consistency is not force balance.
        if compliant:
            physical = env._mujoco_to_logical_q(env.data.qpos[env._qadr])
            assert np.max(abs(physical - encoder)) > np.deg2rad(.5)
    finally:
        env.close()


@pytest.mark.parametrize("record", [{}, {"source": "drive.armed", "goal_deg": [0.] * 18},
    {"source": "measured_preload", "goal_deg": [0.] * 17},
    {"source": "mcu_acknowledged_commands", "goal_deg": [np.nan] * 18}])
def test_motor_seed_cannot_be_inferred_from_unverified_state(record):
    with pytest.raises(ValueError, match="initial_hold"):
        initial_motor_goal(record)


def test_readback_motor_seed_keeps_explicit_goal():
    held = [0., 22., 102.] * 6
    np.testing.assert_allclose(initial_motor_goal({
        "source": "servo_register_readback", "goal_deg": held}), np.deg2rad(held))


def test_motor_seed_preserves_measured_pose_and_observation_reference(monkeypatch):
    from hexapod_core.joint_frame import robot_abs_rad_to_mujoco_rel_rad
    from rl_move.sim.servo_model import SimServoParams
    from rl_move.sim.walk_task import SimHexapodJointWalkEnv
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = _config()
    env = SimHexapodJointWalkEnv(cfg=cfg, params=SimServoParams.from_cfg(cfg),
                               randomize=False, episode_seconds=5., seed=0)
    try:
        env.reset(seed=0)
        physical = env.data.qpos.copy()
        reference = env._observation_q_nom().copy()
        goal = initial_motor_goal({"source": "mcu_acknowledged_commands",
                                   "goal_deg": [0., 22., 102.] * 6})
        seed_initial_motor_target(env, goal)
        np.testing.assert_array_equal(env.data.qpos, physical)
        np.testing.assert_array_equal(env._observation_q_nom(), reference)
        np.testing.assert_array_equal(env._cmd, goal)
        np.testing.assert_array_equal(env.safety._last_safe, goal)
        np.testing.assert_allclose(env.data.ctrl[env._pos_act], robot_abs_rad_to_mujoco_rel_rad(goal))
    finally:
        env.close()


def _config():
    runtime = load_config()
    training = copy.deepcopy(runtime)
    training["goal"]["walk_obs_body_vel"] = 1.
    training["safety"]["max_current_a"] = 100.
    meta = {"training_hz": 50., "control_hz": 50., "max_delta_q_deg": 3.5,
            "bus_write_speed": 4095, "bus_write_acc": 254,
            "action_decoder": joint_action_decoder_from_cfg({})}
    return deployed_walk_config(training, runtime, meta, write_hz=50., snapshot_hz=50.)


def test_deployed_config_replaces_privileged_observations_and_training_guards():
    cfg = _config()
    assert cfg["goal"]["walk_obs_body_vel"] == 2.
    assert cfg["obs"]["joint_reference"] == "walk_start"
    assert cfg["transport"] == {
        "enabled": True, "write_hz": 50., "snapshot_hz": 50.,
        "velocity_alpha": .3, "velocity_max_jump_rad": .5, "attitude_alpha": .98}
    assert cfg["safety"]["max_current_a"] == 2.5
    assert cfg["safety"]["max_delta_q_deg"] == 3.5


@pytest.mark.parametrize("change", ["privileged", "true_qdot", "implicit_filter", "settled_reference"])
def test_incomplete_runtime_parity_claim_is_rejected(change):
    cfg = _config()
    if change == "privileged":
        cfg["goal"]["walk_obs_body_vel"] = 1.
    elif change == "true_qdot":
        cfg["transport"]["enabled"] = False
    elif change == "implicit_filter":
        del cfg["transport"]["velocity_alpha"]
    else:
        cfg["obs"]["joint_reference"] = "settled"
    with pytest.raises(ValueError, match="deployed replay"):
        require_deployed_observations(cfg)


def test_physics_readout_observation_uses_filtered_encoders_and_reference_velocity(monkeypatch):
    from hexapod_core.joint_frame import walk_start_pose_degrees
    from rl_move.env import build_obs
    from rl_move.sim.servo_model import SimServoParams
    from rl_move.sim.walk_task import SimHexapodJointWalkEnv

    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = _config()
    env = SimHexapodJointWalkEnv(cfg=cfg, params=SimServoParams.from_cfg(cfg),
                                  randomize=False, episode_seconds=5., seed=0)
    try:
        for key in vars(env._goal_gen):
            if key.startswith("p_"):
                setattr(env._goal_gen, key, 0.)
        env._goal_gen.p_walk = 1.
        env.reset(seed=0)
        env._deployed_transport.reset()
        env.data.qvel[:] = 999.  # privileged qdot must never reach the actor
        first = env._read_state()
        np.testing.assert_array_equal(first.joint_velocity, np.zeros(18))
        env.data.time += .02
        env.data.qpos[env._qadr[0]] += .02
        state = env._read_state()
        assert state.joint_velocity[0] == pytest.approx(.3)  # .3 * .02/.02
        np.testing.assert_allclose(state.joint_velocity[1:], 0., atol=1e-12)
        env._state = state
        env._goal_traj.vx[:] = .06
        env._goal_traj.vy[:] = 0.

        def forbidden_privileged_velocity():
            raise AssertionError("actor observed privileged body velocity")

        env._body_vel_xy = forbidden_privileged_velocity
        qnom = np.deg2rad(walk_start_pose_degrees())
        obs = env._augment_obs(build_obs(
            cfg, state, qnom, np.zeros(18), goal=env._current_goal(),
            tilt_ref=(state.imu_roll, state.imu_pitch)))
        assert obs[18] == pytest.approx(.15)  # runtime qd_scale=2
        np.testing.assert_allclose(obs[-4:], [.4, 0., .4, 0.], atol=1e-7)
    finally:
        env.close()


def test_startup_motion_does_not_count_as_sustained_plateau_progress():
    trace = [{"t_s": i*.02, "command_deg": [20.]*18,
              "body_xy_m": [min(i*.001, .02), 0.]}
             for i in range(250)]
    metrics = motion_metrics(trace, 5.)
    assert metrics["last_plateau_second"]["displacement_m"] == 0.
    assert metrics["last_plateau_second"]["max_command_range_deg"] == 0.


def test_prepared_episode_does_not_repeat_a_physical_reset():
    from types import SimpleNamespace
    from rl_move.sim.eval_deployed_walk import _PreparedEpisode
    env = SimpleNamespace(dt=.02, reset=lambda: pytest.fail("physical reset repeated"))
    obs, info = np.ones(72), {"goal_mode": "walk"}
    wrapped = _PreparedEpisode(env, obs, info)
    assert wrapped.dt == .02
    got_obs, got_info = wrapped.reset()
    assert got_obs is obs and got_info is info
    with pytest.raises(RuntimeError, match="only reset once"):
        wrapped.reset()


def test_finite_actor_retains_final_goal_instead_of_continuing_zero_command():
    from types import SimpleNamespace
    from rl_move.sim.eval_deployed_walk import _FiniteWalkActor
    calls = []
    inner = SimpleNamespace(predict=lambda obs, **kw: (calls.append(1) or np.zeros(18), None))
    env = SimpleNamespace(_step_i=249, dt=.02, _cmd=np.full(18, .5),
                          _prev_action=np.full(18, .2))
    actor = _FiniteWalkActor(inner, env, 5.)
    actor.predict(np.zeros(72))
    assert len(calls) == 1 and actor.held_goal is None
    env._step_i = 250
    action, _ = actor.predict(np.zeros(72))
    np.testing.assert_array_equal(action, env._prev_action)
    np.testing.assert_array_equal(actor.held_goal, np.full(18, .5))
    env._cmd[:] = .4  # later feedback/commands cannot rebase the held target
    actor.predict(np.zeros(72))
    np.testing.assert_array_equal(actor.held_goal, np.full(18, .5))
    assert len(calls) == 1


def test_window_metrics_separate_startup_travel_from_stopped_motion():
    from rl_move.sim.eval_deployed_walk import episode_window_metrics
    trace = [{"t_s": i*.02, "command_deg": [20.]*18,
              "body_xy_m": [min(i*.001, .02), 0.],
              "imu_gyro_rad_s": [0., 0., 0.]}
             for i in range(300)]
    metrics = episode_window_metrics(trace, 5., .06, 0.)
    assert metrics["starting"]["along_command_m"] == pytest.approx(.02)
    for window in ("plateau", "stopping", "stopped"):
        assert metrics[window]["along_command_m"] == 0.
        assert metrics[window]["cross_command_m"] == 0.
        assert metrics[window]["gyro_rms_dps"] == 0.
        assert metrics[window]["command_delta_rms_deg_tick"] == 0.
