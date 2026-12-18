import numpy as np
from rl_move.robot_state import RobotState
from rl_move.sim.native_walk_diagnostic import native_joint_observation, NativeFrameSafety


def state(q, qd=None):
    return RobotState(timestamp=1.,joint_position=q,joint_velocity=np.zeros(18) if qd is None else qd,
        commanded_position=q,imu_roll=0.,imu_pitch=0.,imu_yaw=0.,imu_gyro=np.zeros(3),imu_accel=np.array([0.,0.,9.81]))


def test_native_position_reference_and_velocity_use_shared_conversion():
    nominal=np.deg2rad([0.,10.,80.]*6)
    q=nominal+np.deg2rad([0.,2.,5.]*6)
    qd=np.deg2rad([0.,3.,7.]*6)
    result=native_joint_observation(state(q,qd),nominal,{'obs':{'q_scale':1.,'qd_scale':2.}})
    np.testing.assert_allclose(result[:18],np.deg2rad([0.,2.,3.]*6),atol=1e-14)
    np.testing.assert_allclose(result[18:],np.deg2rad([0.,1.5,2.]*6),atol=1e-14)


def test_coupled_hip_and_knee_preserve_native_slew_before_conversion():
    q=np.deg2rad([0.,10.,80.]*6)
    safety=NativeFrameSafety({'control':{'hz':100},'safety':{'max_delta_q_deg':.375}},q,(0.,0.))
    actual,status=safety.filter(q+np.deg2rad([0.,4.,8.]*6),state(q))
    assert not status.terminate
    np.testing.assert_allclose(np.rad2deg(actual-q),[0.,.375,.75]*6,atol=1e-12)
    assert safety.clipped_ticks==0


def test_physical_envelope_clip_is_reported_in_absolute_space():
    q=np.deg2rad([0.,10.,134.9]*6)
    safety=NativeFrameSafety({'control':{'hz':100},'safety':{'max_delta_q_deg':.375}},q,(0.,0.))
    actual,status=safety.filter(q+np.deg2rad([0.,0.,4.]*6),state(q))
    assert not status.terminate
    np.testing.assert_allclose(np.rad2deg(actual)[2::3],135.,atol=1e-12)
    assert safety.clipped_ticks==1
    assert abs(safety.max_envelope_clip_deg-.275)<1e-10
