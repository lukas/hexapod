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


def test_three_second_actor_runs_exactly_150_actions_and_50_held_ticks():
    from types import SimpleNamespace
    from rl_move.sim.eval_deployed_walk import _FiniteWalkActor
    calls = []
    env = SimpleNamespace(_step_i=0, dt=.02, _cmd=np.full(18, .5),
                          _prev_action=np.full(18, .2))
    actor = _FiniteWalkActor(SimpleNamespace(
        predict=lambda obs, **kw: (calls.append(1) or np.zeros(18), None)), env, 3.)
    actor.reset()
    for tick in range(200):
        env._step_i = tick
        actor.predict(np.zeros(72))
    assert len(calls) == actor.actor_ticks == 150
    assert actor.hold_ticks == 50
    np.testing.assert_array_equal(actor.held_goal, env._cmd)


@pytest.fixture
def admission_evidence(tmp_path, monkeypatch):
    import json
    from hexapod_core.joint_frame import FRAME_ROBOT_ABS, JOINT_CONTRACT
    from rl_move.sim.eval_deployed_walk import source_record
    monkeypatch.setenv("HEXAPOD_MODEL_FAMILY", "sts3215")
    q = [0., 11.2, 81.08] * 6
    held = [0., 11.5, 81.4] * 6
    feedback = {"joints": [{"deg": v} for v in q], "roll_deg": .2, "pitch_deg": -.3}
    hold = {"source": "mcu_acknowledged_commands", "revision": 42, "goal_deg": held}
    meta = {"architecture": "mlp", "obs_dim": 72, "act_dim": 18,
            "training_hz": 50., "control_hz": 50., "bus_write_speed": 4095,
            "bus_write_acc": 254, "max_delta_q_deg": 3.5,
            "joint_frame": FRAME_ROBOT_ABS, "joint_contract": JOINT_CONTRACT,
            "action_decoder": joint_action_decoder_from_cfg({}),
            "lineage": {"method": "RL", "parent_sha256": "a" * 64}}
    policy = tmp_path / "source.json"
    policy.write_text(json.dumps({"meta": meta, "weights": [[1., 2.], [3., 4.]]}))
    sources = {}
    for name, data in {"feedback": feedback, "initial_hold": {"initial_hold": hold},
                       "training_config": {"training": True}, "runtime_config": {"runtime": True},
                       "grounding_module": {"fixture": True}}.items():
        path = tmp_path / (name + ".json")
        path.write_text(json.dumps(data))
        sources[name] = source_record(path)
    report = {"policy_sha256": source_record(policy)["sha256"], "sources": sources,
              "initial_feedback": feedback, "initial_hold": hold,
              "calibrated_attitude_attested": True,
              "entry_radius_deg": .5,
              "command": {"vx": .06, "vy": 0., "duration_s": 3., "rot60": False},
              "tail_mode": "hold_last_target", "cases": [{
                  "deployed_observation_pipeline": True, "terminated": False, "reason": "",
                  "execution": {"actor_ticks": 150, "hold_ticks": 50},
                  "warmup": {"passed": True},
                  "gait": {"success": True, "gait_valid": True,
                           "sacrificed_legs": [], "progress_ratio": .8},
                  "substeps": {"control_ticks": 200, "warmup_ticks": 3, "physics_substeps": 2030,
                               "expected_substeps": 2030, "self_contact_substeps": 0,
                               "envelope_ok": True, "max_body_tilt_deg": 2.,
                               "endpoint": {"valid_plant": True},
                               "worst_loaded_slip_mm": 1.5}}]}
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report))
    return policy, report_path, tmp_path / "admitted.json", report


def test_admission_preserves_lineage_and_binds_distinct_anchors_and_report(admission_evidence):
    import hashlib
    import json
    from linux_control.rl_policy import measured_walk_entry
    from rl_move.sim.eval_deployed_walk import export_measured_entry
    policy, report_path, output, report = admission_evidence
    original = json.loads(policy.read_text())
    entry = export_measured_entry(policy, report_path, output)
    exported = json.loads(output.read_text())
    assert measured_walk_entry(output) == entry
    assert entry["q_anchor_deg"] == [j["deg"] for j in report["initial_feedback"]["joints"]]
    assert entry["initial_hold"]["q_anchor_deg"] == report["initial_hold"]["goal_deg"]
    assert entry["initial_hold"]["q_anchor_deg"] != entry["q_anchor_deg"]
    assert entry["source_policy_sha256"] == hashlib.sha256(policy.read_bytes()).hexdigest()
    assert entry["evaluation_sha256"] == hashlib.sha256(report_path.read_bytes()).hexdigest()
    del exported["meta"]["measured_walk_entry"]
    assert exported == original
    with pytest.raises(FileExistsError):
        export_measured_entry(policy, report_path, output)


@pytest.mark.parametrize("failure", ["duration", "actor_ticks", "hold_ticks", "termination",
    "gait", "stationary", "slip", "substeps", "envelope", "collision", "tilt", "attitude", "warmup", "endpoint"])
def test_admission_never_exports_failed_or_relabeled_evaluation(admission_evidence, failure):
    import json
    from rl_move.sim.eval_deployed_walk import export_measured_entry
    policy, report_path, output, report = admission_evidence
    case = report["cases"][0]
    if failure == "duration": report["command"]["duration_s"] = 5.
    elif failure == "actor_ticks": case["execution"]["actor_ticks"] = 149
    elif failure == "hold_ticks": case["execution"]["hold_ticks"] = 49
    elif failure == "termination": case["terminated"] = True
    elif failure == "gait": case["gait"]["gait_valid"] = False
    elif failure == "stationary": case["gait"]["progress_ratio"] = 0.
    elif failure == "slip": case["substeps"]["worst_loaded_slip_mm"] = 3.001
    elif failure == "substeps": case["substeps"]["physics_substeps"] = 1999
    elif failure == "envelope": case["substeps"]["envelope_ok"] = False
    elif failure == "collision": case["substeps"]["self_contact_substeps"] = 1
    elif failure == "tilt": case["substeps"]["max_body_tilt_deg"] = 26.
    elif failure == "attitude": report["calibrated_attitude_attested"] = False
    elif failure == "warmup": case["warmup"]["passed"] = False
    elif failure == "endpoint": case["substeps"]["endpoint"]["valid_plant"] = False
    report_path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="measured entry refused"):
        export_measured_entry(policy, report_path, output)
    assert not output.exists()


@pytest.mark.parametrize("source", ["policy", "feedback", "initial_hold", "runtime_config", "grounding_module"])
def test_admission_rejects_changed_input_bytes(admission_evidence, source):
    from pathlib import Path
    from rl_move.sim.eval_deployed_walk import export_measured_entry
    policy, report_path, output, report = admission_evidence
    path = policy if source == "policy" else Path(report["sources"][source]["path"])
    path.write_text(path.read_text() + " ")
    with pytest.raises(ValueError, match="changed after evaluation"):
        export_measured_entry(policy, report_path, output)
    assert not output.exists()


def test_admission_reuses_canonical_domain_and_command_contract(admission_evidence):
    import json
    from rl_move.sim.eval_deployed_walk import export_measured_entry
    policy, report_path, output, report = admission_evidence
    report["command"]["rot60"] = True
    report_path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="signed, rot60=false"):
        export_measured_entry(policy, report_path, output)
    assert not output.exists()


def test_measured_mount_reconstructs_sensor_tilt_without_changing_raw_state():
    from types import SimpleNamespace
    from rl_move.sim.domain_rand import _rot_rpy
    from rl_move.sim.eval_deployed_walk import install_measured_imu_mount
    from rl_move.robot_state import RobotState
    env = SimpleNamespace(_chassis_bid=0,
        data=SimpleNamespace(xmat=_rot_rpy(.1, -.15, 0.).reshape(1, 9)),
        _deployed_transport=SimpleNamespace(acquire=lambda raw, **kw: raw))
    record = install_measured_imu_mount(env, {"roll_deg": 2., "pitch_deg": -3.})
    raw = RobotState(timestamp=0., joint_position=np.zeros(18), joint_velocity=np.zeros(18),
                     imu_roll=.1, imu_pitch=-.15, imu_yaw=0., commanded_position=np.zeros(18),
                     imu_accel=env.data.xmat.reshape(3, 3).T @ [0., 0., 9.81],
                     imu_gyro=np.zeros(3))
    sensed = env._deployed_transport.acquire(raw)
    expected = _rot_rpy(*np.deg2rad([2., -3.]), 0.).T @ [0., 0., 9.81]
    np.testing.assert_allclose(sensed.imu_accel, expected, atol=1e-12)
    assert not np.allclose(raw.imu_accel, sensed.imu_accel)
    assert record["source_sensor_tilt_deg"] == pytest.approx([2., -3.])


@pytest.mark.parametrize("drift,passes", [(0., True), (.51, False)])
def test_warmup_preserves_independent_goal_and_checks_every_sample(drift, passes):
    from types import SimpleNamespace
    from rl_move.safety import SafetyLayer
    from rl_move.sim.eval_deployed_walk import measured_warmup
    q = np.array([0., 20., 100.] * 6)
    held = np.deg2rad(q + .2)
    data = SimpleNamespace(time=0.)
    samples = []
    def advance():
        data.time += .02
    def read():
        samples.append(data.time)
        return SimpleNamespace(joint_position=np.deg2rad(q + drift), imu_roll=.01, imu_pitch=-.02,
                               imu_gyro=np.zeros(3))
    env = SimpleNamespace(_cmd=held.copy(), data=data, _advance=advance, _read_state=read,
                          safety=SafetyLayer(load_config()))
    result = measured_warmup(env, q, .5)
    assert result["passed"] is passes
    assert samples == pytest.approx([.02, .04, .06])
    assert env._tilt_ref0 == (.01, -.02)
    np.testing.assert_array_equal(env._cmd, held)


def test_substep_observer_includes_warmup_and_restores_physics(monkeypatch):
    from types import SimpleNamespace
    import mujoco
    from rl_move.sim.eval_deployed_walk import observe_measured_substeps
    from rl_move.sim.servo_model import SimServoParams
    from rl_move.sim.walk_task import SimHexapodJointWalkEnv
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = _config()
    env = SimHexapodJointWalkEnv(cfg=cfg, params=SimServoParams.from_cfg(cfg),
                               randomize=False, episode_seconds=1., seed=0)
    calls = []
    class Metric:
        def add(self, xyz, forces, body):
            calls.append(float(env.data.time))
        def report(self):
            return {"worst_loaded_slip_mm": 0.}
    shared = SimpleNamespace(LoadedFootMetrics=Metric,
                             contacts=lambda e: (np.ones(6), 0., 0))
    original = mujoco.mj_step
    try:
        env.reset(seed=0)
        with observe_measured_substeps(env, shared) as metrics:
            for _ in range(3):
                env._advance()
            metrics["warmup_ticks"] = 3
            env.step(np.zeros(18))
        assert metrics["physics_substeps"] == metrics["expected_substeps"] == 4 * env._substeps
        assert len(calls) == 4 * env._substeps
        assert metrics["control_ticks"] == 1
        assert "endpoint" in metrics
        import json
        json.dumps(metrics, allow_nan=False)
        assert mujoco.mj_step is original
    finally:
        env.close()


def test_three_second_probe_reaches_existing_actor_loader_and_rejects_shorter(monkeypatch, tmp_path):
    from rl_move.sim.eval_deployed_walk import run_probe
    class ReachedActor(Exception):
        pass
    def reached(path):
        raise ReachedActor
    monkeypatch.setattr("rl_move.np_policy.load_np_policy", reached)
    kwargs = dict(write_hz=50., snapshot_hz=50., vx=.06, vy=0., rot60=False,
                  compare=False, out=tmp_path, body_roll_deg=0., body_pitch_deg=0.,
                  attitude_source="test model", initial_hold={})
    with pytest.raises(ReachedActor):
        run_probe(tmp_path / "policy", {}, {}, {}, duration_s=3., **kwargs)
    with pytest.raises(ValueError, match="at least three seconds"):
        run_probe(tmp_path / "policy", {}, {}, {}, duration_s=2.99, **kwargs)
    with pytest.raises(ValueError, match="exact 3s"):
        run_probe(tmp_path / "policy", {}, {}, {}, duration_s=5., measured_entry=True, **kwargs)


def test_export_cannot_widen_evaluated_entry_radius(admission_evidence):
    from rl_move.sim.eval_deployed_walk import export_measured_entry
    policy, report_path, output, report = admission_evidence
    with pytest.raises(ValueError, match="radius differs"):
        export_measured_entry(policy, report_path, output, radius_deg=.4)
    assert not output.exists()


def test_persistent_drive_reanchors_encoder_then_blends_from_previous_safe_command():
    from types import SimpleNamespace
    from linux_control import rl_policy
    from rl_move.action_decoder import JointActionDecoder
    from rl_move.env import TaskGoal, build_obs
    from rl_move.robot_state import RobotState
    from rl_move.safety import SafetyLayer
    from rl_move.sim.eval_deployed_walk import _PersistentDriveActor, _FiniteWalkActor
    cfg = _config()
    measured = np.deg2rad([0., 10., 80.] * 6)
    old_goal = measured + .01
    state = RobotState(timestamp=0., joint_position=measured.copy(),
        joint_velocity=np.zeros(18), imu_roll=.02, imu_pitch=-.03, imu_yaw=0.,
        imu_accel=np.array([0., 0., 9.81]), imu_gyro=np.zeros(3),
        commanded_position=old_goal.copy())
    env = SimpleNamespace(cfg=cfg, dt=.02, _step_i=0, _state=state,
        _cmd=old_goal.copy(), _prev_action=np.ones(18), _prev_prev_action=np.ones(18),
        _tilt_ref0=(.01, -.02), safety=SafetyLayer(cfg), _profile=object())
    profile = env._profile
    raw = np.full(18, .3)
    seen = []
    model = SimpleNamespace(meta={"obs_dim": 75, "phase_hz": 2./3.},
        action_decoder=JointActionDecoder.from_meta({"action_decoder": joint_action_decoder_from_cfg({})}),
        act=lambda obs: (seen.append(obs.copy()) or raw.copy()))
    drive = _PersistentDriveActor(model, env, -.1, 0.)
    actor = _FiniteWalkActor(drive, env, 6.)
    np.testing.assert_array_equal(env.safety._last_safe, measured)
    np.testing.assert_array_equal(env._cmd, old_goal)
    assert env._profile is profile and env._tilt_ref0 == (.01, -.02)
    action, _ = actor.predict(None)
    expected = np.concatenate([build_obs(cfg, state, measured, np.zeros(18),
        goal=TaskGoal(), tilt_ref=env._tilt_ref0),
        rl_policy._walk_obs_tail(75, -.1, 0., 0.)]).astype(np.float32)
    np.testing.assert_array_equal(seen[0], expected)
    np.testing.assert_array_equal(drive.proposed_target(action), measured)
    env._cmd = measured + .005  # a previously clipped safe command, not the initial anchor
    env._prev_action = raw.copy()
    env._step_i = 1
    action, _ = actor.predict(None)
    phase = 2. * np.pi * (2./3.) * .02
    expected = np.concatenate([build_obs(cfg, state, measured, raw,
        goal=TaskGoal(), tilt_ref=env._tilt_ref0),
        rl_policy._walk_obs_tail(75, -.1, 0., phase)]).astype(np.float32)
    np.testing.assert_array_equal(seen[1], expected)
    decoded = model.action_decoder.decode(action)
    np.testing.assert_array_equal(drive.proposed_target(action),
        env._cmd + (.02/rl_policy.DRIVE_WALK_ACTION_RAMP_S) * (decoded-env._cmd))
    for tick, alpha in ((0, 0.), (75//2, 37*.02/1.5), (75, 1.)):
        env._step_i = tick
        anchor = measured if tick == 0 else env._cmd
        np.testing.assert_allclose(drive.proposed_target(action), anchor+alpha*(decoded-anchor))
    env._step_i = 300
    held_action, _ = actor.predict(None)
    np.testing.assert_array_equal(held_action, raw)
    np.testing.assert_array_equal(actor.held_goal, env._cmd)
    assert len(seen) == 2


def test_persistent_reference_contract_cannot_be_claimed_by_legacy_probe():
    cfg = _config()
    cfg["obs"]["joint_reference"] = "drive_entry"
    with pytest.raises(ValueError, match="reference"):
        require_deployed_observations(cfg)
    cfg["evaluation"] = {"controller_mode": "persistent-drive"}
    require_deployed_observations(cfg)
    cfg["obs"]["joint_reference"] = "walk_start"
    with pytest.raises(ValueError, match="reference"):
        require_deployed_observations(cfg)


def test_persistent_reference_survives_nominal_reset_before_encoder_reanchor(monkeypatch):
    from hexapod_core.joint_frame import walk_start_pose_degrees
    from rl_move.sim.eval_deployed_walk import _install_drive_reference
    from rl_move.sim.servo_model import SimServoParams
    from rl_move.sim.walk_task import SimHexapodJointWalkEnv
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = _config()
    cfg["evaluation"] = {"controller_mode": "persistent-drive"}
    cfg["obs"]["joint_reference"] = "drive_entry"
    cfg["reset"] = {"plant_deg": list(walk_start_pose_degrees()), "preserve_plant_goal": True}
    env = SimHexapodJointWalkEnv(cfg=cfg, params=SimServoParams.from_cfg(cfg),
        randomize=False, episode_seconds=1., seed=0)
    try:
        _install_drive_reference(env)
        env.set_goal_mix({**{mode: 0. for mode in env.GOAL_MODES}, "walk": 1.})
        _, info = env.reset(seed=0)
        assert info["reset_goal_source"] == "explicit_nominal_plant"
        np.testing.assert_allclose(env._cmd, np.deg2rad(walk_start_pose_degrees()))
        env._q_nom = env._state.joint_position.copy() + .01
        np.testing.assert_array_equal(env._observation_q_nom(), env._q_nom)
    finally:
        env.close()
