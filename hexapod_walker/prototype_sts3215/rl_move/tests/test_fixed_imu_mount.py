"""Fixed sensor mounting rotates acquired vectors, never physical state."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest


def _raw(timestamp=0.):
    from rl_move.robot_state import RobotState
    return RobotState(timestamp=timestamp, joint_position=np.zeros(18),
        joint_velocity=np.zeros(18), commanded_position=np.zeros(18),
        imu_roll=0., imu_pitch=0., imu_yaw=0.,
        imu_accel=np.array([1., 2., 9.]), imu_gyro=np.array([.3, -.4, .5]))


@pytest.mark.parametrize("rotation,accel,gyro", [
    (np.eye(3), [1., 2., 9.], [.3, -.4, .5]),
    (np.array([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]]),
     [-2., 1., 9.], [.4, .3, .5]),
])
def test_mount_rotates_specific_force_and_gyro_once_before_acquisition_filter(
        monkeypatch, rotation, accel, gyro):
    from rl_move.attitude import G0
    from rl_move.sim.deployed_transport import DeployedTransport
    from rl_move.sim.eval_deployed_walk import _install_imu_sensor_rotation
    transport = DeployedTransport({"snapshot_hz": 50.}, 50.)
    env = SimpleNamespace(_deployed_transport=transport)
    updates = []
    update = transport.attitude.update
    def recorded(accel_g, gyro_rps, dt):
        updates.append((accel_g, gyro_rps, dt))
        return update(accel_g, gyro_rps, dt)
    monkeypatch.setattr(transport.attitude, "update", recorded)
    _install_imu_sensor_rotation(env, rotation)
    raw = _raw()
    first = transport.acquire(raw, accel_tilt=(1., 1.))
    held = transport.acquire(replace(raw, timestamp=.01), accel_tilt=(1., 1.))
    second = transport.acquire(replace(raw, timestamp=.02), accel_tilt=(1., 1.))
    assert len(updates) == 2
    for index, (accel_g, gyro_rps, dt) in enumerate(updates):
        np.testing.assert_allclose(np.asarray(accel_g) * G0, accel)
        np.testing.assert_allclose(gyro_rps, gyro)
        assert dt == pytest.approx(index * .02)
    for state in (first, held, second):
        np.testing.assert_allclose(state.imu_accel, accel)
        np.testing.assert_allclose(state.imu_gyro, gyro)
    assert not held.timing["snapshot_fresh"]
    assert second.timing["snapshot_fresh"]
    assert first.imu_roll == pytest.approx(np.arctan2(accel[1], accel[2]))
    assert first.imu_pitch == pytest.approx(np.arctan2(-accel[0], np.hypot(accel[1], accel[2])))
    np.testing.assert_array_equal(raw.imu_accel, [1., 2., 9.])
    np.testing.assert_array_equal(raw.imu_gyro, [.3, -.4, .5])


@pytest.mark.parametrize("rotation", [np.eye(2), np.full((3, 3), np.nan),
    np.diag([1., 1., np.inf]), np.diag([1., 1., -1.]), np.diag([1., 1., 2.])])
def test_mount_rejects_nonrotations_before_wrapping_transport(rotation):
    from rl_move.sim.eval_deployed_walk import _install_imu_sensor_rotation
    acquire = lambda raw, **kw: raw
    env = SimpleNamespace(_deployed_transport=SimpleNamespace(acquire=acquire))
    with pytest.raises(ValueError):
        _install_imu_sensor_rotation(env, rotation)
    assert env._deployed_transport.acquire is acquire


def test_timed_walk_rejects_fixed_mount_before_loading_any_files(monkeypatch, capsys):
    import sys
    from rl_move.sim.eval_deployed_walk import main
    monkeypatch.setattr(sys, "argv", ["eval_deployed_walk", "--policy", "missing-policy",
        "--training-config", "missing-training", "--runtime-config", "missing-runtime",
        "--out", "missing-out", "--sensor-mount-yaw-deg", "90", "--feedback", "missing-feedback",
        "--initial-hold", "missing-hold", "--write-hz", "50", "--snapshot-hz", "50",
        "--body-roll-deg", "0", "--body-pitch-deg", "0", "--attitude-source", "test"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "sensor-mount" in error and "persistent-drive" in error


@pytest.mark.parametrize("yaw", [np.nan, np.inf, -np.inf])
def test_nonfinite_mount_fails_before_policy_load(monkeypatch, yaw):
    import linux_control.rl_policy as policy
    from rl_move.sim.eval_deployed_walk import run_persistent_drive
    def forbidden(*args, **kwargs):
        pytest.fail("invalid mount must fail before policy load")
    monkeypatch.setattr(policy, "NumpyPolicy", forbidden)
    with pytest.raises(ValueError, match="finite"):
        run_persistent_drive(Path("missing"), {}, {}, out=Path("unused"),
            duration_s=3., vx=.06, vy=0., grounding_module=Path("missing"),
            sensor_mount_yaw_deg=yaw)


def test_fixed_yaw_reset_preserves_nominal_physical_state(monkeypatch):
    from rl_move.config import load_config
    from rl_move.sim.eval_deployed_walk import _install_imu_sensor_rotation
    from rl_move.sim.servo_model import SimServoParams
    from rl_move.sim.walk_task import SimHexapodJointWalkEnv
    monkeypatch.setenv("HEXAPOD_MODEL_SOURCE", "mesh_mjx")
    cfg = load_config()
    cfg["control"]["hz"] = 50.
    cfg["transport"] = {"enabled": True, "snapshot_hz": 50.}
    states = []
    for rotation in (None, np.eye(3), np.array([[0., -1., 0.], [1., 0., 0.], [0., 0., 1.]])):
        env = SimHexapodJointWalkEnv(cfg=cfg, params=SimServoParams.from_cfg(cfg),
            randomize=False, episode_seconds=1., seed=0)
        try:
            if rotation is not None:
                _install_imu_sensor_rotation(env, rotation)
            env.reset(seed=0)
            contact = env.data.contact
            states.append((env.data.qpos.copy(), env.data.qvel.copy(), env._cmd.copy(),
                contact.geom.copy(), contact.dist.copy(), contact.pos.copy(),
                env._state.imu_accel.copy(), env._state.imu_gyro.copy()))
        finally:
            env.close()
    for mounted in states[1:]:
        for actual, expected in zip(mounted[:6], states[0][:6]):
            np.testing.assert_array_equal(actual, expected)
    for actual, expected in zip(states[1][6:], states[0][6:]):
        np.testing.assert_array_equal(actual, expected)
