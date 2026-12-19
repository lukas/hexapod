"""Pose software failures retain command provenance without torque writes."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import inplace_demos
from api import core
from rl_move import robot_state
from hexapod_core.joint_frame import SERVO_IDS
from api.core import CoreApi
from async_bus_guard import quarantine_bus, clear_bus_quarantine


class _Bus:
    def __init__(self):
        self.calls = []
        self.hold = {"source": "mcu_acknowledged_commands", "revision": 1,
                     "goal_deg": [0.0, 9.0, 79.0] * 6}
        self.hold_reads = 0
        self.preloaded = None
        self.fail_preload = False
        self.torque_known = "on"
        self.pkt = SimpleNamespace(write2ByteTxRx=lambda *a: (0, 0, 0))
        self.scs = SimpleNamespace(COMM_SUCCESS=0)

    def acknowledged_hold(self):
        self.hold_reads += 1
        return self.hold

    def torque_command_state(self):
        return self.torque_known

    def target(self, goal):
        self.calls.append(("target", tuple(goal)))
        self.hold = {"source": "mcu_acknowledged_commands", "revision": 2,
                     "goal_deg": list(goal)}

    def enable_all_torque(self, on):
        self.torque_known = "on" if on else "off"
        self.calls.append(("torque", on))
        if not on:
            self.hold = None
        elif self.preloaded is not None:
            self.hold = {"source": "mcu_acknowledged_commands", "revision": 2,
                         "goal_deg": self.preloaded}

    def write_all(self, goal, *, speed, acc):
        self.calls.append(("preload", tuple(goal)))
        if self.fail_preload:
            raise RuntimeError("preload failed")
        self.preloaded = list(goal)


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEXAPOD_MODEL_FAMILY", "hexapod2")
    monkeypatch.setattr(core.socket, 'gethostname', lambda: 'hexapod2.local')
    bus = _Bus()
    drive = SimpleNamespace(
        bus=bus, dry_run=False, armed=True, mode="idle", status="ready",
        _lock=threading.RLock(), gait=SimpleNamespace(stop=lambda: None),
        _torque_all=bus.enable_all_torque)
    api = CoreApi(drive)
    monkeypatch.setattr(api, "_delta_vs_present", lambda _q: (1.0, 1),
                        raising=False)
    monkeypatch.setattr(api, "robot_state", lambda: {"armed": drive.armed})
    monkeypatch.setattr(inplace_demos, "_limp_all",
                        lambda b, _live: b.enable_all_torque(False))
    state = SimpleNamespace(
        joint_position=np.deg2rad([0., 8., 78.] * 6), bus_ok=True, imu_ok=True,
        servo_current=np.zeros(18), servo_temperature=np.full(18, 30.),
        servo_load=np.zeros(18), timing={
            "full_feedback": True, "full_feedback_complete": True,
            "full_feedback_count": 18, "full_feedback_ids": list(range(18)),
            "feedback_sample_fresh": True, "pos_age_ms": 1., "imu_age_ms": 1.,
            "snapshot_seq": 0})
    bus.arm_state = state
    bus.arm_samples = 0

    def update(*, want_full_feedback):
        if want_full_feedback:
            bus.arm_samples += 1
        state.timestamp = time.monotonic()
        state.timing['snapshot_seq'] += 1
        return state

    estimator = SimpleNamespace(update=update, set_commanded=lambda _q: None)
    bus.estimator = estimator
    monkeypatch.setattr(robot_state, "RobotStateEstimator", lambda _b: estimator)
    return api, drive, bus, [0.0, 10.0, 80.0] * 6


def _fail(*_a, **_kw):
    raise ValueError("software failure")


def test_logical_disarm_with_unknown_torque_cannot_preload(rig):
    api, drive, bus, goal = rig
    drive.armed = False
    bus.hold = None
    bus.torque_known = 'unknown'
    result = api.command_pose(goal, force=True, limp_after=True)
    assert not result['ok'] and not result['limped']
    assert 'logical armed=false does not prove limp' in result['error']
    assert bus.calls == [] and bus.preloaded is None


def test_explicit_register_recovery_retains_loaded_goal_then_uses_normal_pose_admission(rig, monkeypatch):
    api, drive, bus, goal = rig
    drive.armed = False
    bus.hold = None
    bus.torque_known = 'unknown'
    counts = [2048] * 18
    reads = []
    def recover(expected):
        reads.append(expected)
        bus.hold = {'source': 'servo_register_readback', 'revision': 3,
                    'goal_counts': counts, 'goal_deg': [0., 9., 79.] * 6}
        bus.torque_known = 'on'
        return bus.hold
    bus.recover_acknowledged_hold = recover
    result = api.recover_pose_hold(counts)
    assert result['ok'] and result['armed'] and result['writes'] == 0
    assert result['health_admission_required'] and result['motion_state'] == 'unverified'
    assert reads == [counts] and bus.calls == [] and bus.arm_samples == 0
    recovered = bus.hold
    def glide(b, q, **kw):
        assert b.hold == recovered and kw['_admitted_start'] != recovered['goal_deg']
        b.target(q)
        return True
    monkeypatch.setattr(inplace_demos, 'ease_to_pose', glide)
    assert api.command_pose(goal)['ok']
    assert bus.calls == [('target', tuple(goal))] and bus.arm_samples == 1


def test_register_recovery_failure_revokes_permission_without_limp_or_preload(rig):
    api, drive, bus, goal = rig
    def fail(expected):
        bus.hold = None
        bus.torque_known = 'unknown'
        raise RuntimeError('register mismatch')
    bus.recover_acknowledged_hold = fail
    result = api.recover_pose_hold([2048] * 18)
    assert not result['ok'] and not result['armed'] and not result['limped']
    assert result['writes'] == 0 and bus.calls == []
    assert not api.command_pose(goal)['ok'] and bus.calls == []


@pytest.mark.parametrize('blocked', ['invalid', 'active_worker', 'active_mode'])
def test_register_recovery_rejects_before_ownership_or_io(rig, blocked):
    api, drive, bus, _ = rig
    bus.recover_acknowledged_hold = lambda *a: pytest.fail('no readback while blocked')
    if blocked == 'active_worker':
        api._demo_thread = SimpleNamespace(is_alive=lambda: True)
    elif blocked == 'active_mode':
        drive.mode = 'walk'
    generation = api._demo_gen
    result = api.recover_pose_hold([] if blocked == 'invalid' else [2048] * 18)
    assert not result['ok'] and api._demo_gen == generation and drive.armed
    assert bus.calls == []


def test_superseded_register_recovery_cannot_rearm_new_owner(rig):
    api, drive, bus, _ = rig
    def recover(expected):
        api._demo_gen += 1
        drive.armed = False
        return {'source': 'servo_register_readback'}
    bus.recover_acknowledged_hold = recover
    result = api.recover_pose_hold([2048] * 18)
    assert not result['ok'] and result['aborted'] and not drive.armed
    assert bus.calls == []


@pytest.mark.parametrize("armed", [False, True])
@pytest.mark.parametrize("torque", [150, 300, 450])
@pytest.mark.parametrize("ack", [(0, 0), (0, 0, 0)])
def test_pose_preloads_before_torque_or_preserves_loaded_ack(rig, monkeypatch, armed, torque, ack):
    api, drive, bus, goal = rig
    drive.armed = armed
    if not armed:
        bus.hold = None
        bus.torque_known = "off"
    previous = bus.hold
    measured = np.rad2deg(bus.arm_state.joint_position).tolist()
    limits = []
    def torque_ack(sid, reg, value):
        limits.append((sid, value))
        return ack
    bus.pkt = SimpleNamespace(write2ByteTxRx=torque_ack)

    def glide(b, q, **kw):
        assert drive.armed
        assert kw['_admitted_start'] == measured
        assert b.hold == (previous if armed else {
            'source': 'mcu_acknowledged_commands', 'revision': 2, 'goal_deg': measured})
        b.target(q)
        return True

    monkeypatch.setattr(inplace_demos, 'ease_to_pose', glide)
    result = api.command_pose(goal, torque=torque)
    assert result['ok'] and result['live'] == sorted(SERVO_IDS)
    assert bus.arm_samples == 1
    assert limits == [(sid, torque) for sid in SERVO_IDS]
    expected = [] if armed else [('preload', tuple(measured)), ('torque', True)]
    assert bus.calls == expected + [('target', tuple(goal))]
    assert drive.armed and drive.mode == 'idle' and api._bus_hot == 0


@pytest.mark.parametrize('fault', ['incomplete', 'stale', 'invalid', 'preload', 'expired_write'])
def test_limp_pose_refuses_before_torque_on_bad_admission(rig, monkeypatch, fault):
    api, drive, bus, goal = rig
    drive.armed = False
    bus.hold = None
    bus.torque_known = "off"
    if fault == 'incomplete':
        bus.arm_state.timing['full_feedback_complete'] = False
    elif fault == 'stale':
        bus.arm_state.timing['pos_age_ms'] = 500.
    elif fault == 'invalid':
        bus.arm_state.joint_position[0] = np.nan
    elif fault == 'preload':
        bus.fail_preload = True
    else:
        original = bus.write_all
        def expired_write(*a, **kw):
            original(*a, **kw)
            bus.arm_state.timestamp -= 1.
        monkeypatch.setattr(bus, 'write_all', expired_write)
    monkeypatch.setattr(inplace_demos, 'ease_to_pose',
                        lambda *a, **kw: pytest.fail('no glide after failed admission'))
    result = api.command_pose(goal)
    assert not result['ok'] and not result['limped'] and not drive.armed
    assert result['torque_state'] == 'unverified'
    assert not any(call[0] in ('torque', 'target') for call in bus.calls)
    assert api._bus_hot == 0


@pytest.mark.parametrize('armed', [False, True])
@pytest.mark.parametrize('fault', ['exception', 'comm', 'device', 'missing', 'malformed', 'float_status',
                                  'no_packet', 'no_status_contract'])
def test_explicit_torque_limit_failure_cannot_arm_or_glide(rig, monkeypatch, armed, fault):
    api, drive, bus, goal = rig
    drive.armed = armed
    if not armed:
        bus.hold = None
        bus.torque_known = "off"
    before = bus.hold
    writes = []
    def write(sid, reg, value):
        writes.append((sid, value))
        if sid != SERVO_IDS[-1]:
            return (0, 0, 0)
        if fault == 'exception':
            raise OSError('write failed')
        return {'comm': (0, -1, 0), 'device': (0, 0, 4), 'missing': None,
                'malformed': (0,), 'float_status': (0, 0.0, 0)}[fault]
    if fault == 'no_packet':
        bus.pkt = None
    elif fault == 'no_status_contract':
        bus.scs = SimpleNamespace()
    else:
        bus.pkt = SimpleNamespace(write2ByteTxRx=write)
    monkeypatch.setattr(inplace_demos, 'ease_to_pose',
                        lambda *a, **kw: pytest.fail('no glide after torque-limit failure'))
    result = api.command_pose(goal, torque=300, limp_after=True)
    assert not result['ok'] and not result['limped']
    assert 'torque limit' in result['error']
    assert bus.calls == [] and bus.arm_samples == 0 and bus.hold == before
    assert drive.armed is armed and api._bus_hot == 0
    if fault not in ('no_packet', 'no_status_contract'):
        assert writes == [(sid, 300) for sid in SERVO_IDS]


@pytest.mark.parametrize('leg_pose, message', [
    ([0., -40., 120.], 'servo limits'),  # absolute tibia120 means hinge160
    ([0., -40., 90.], 'hardware stops'),  # hinge130 is encoder-valid, mechanically unsafe
    ([0., -52.01, 70.], 'hardware stops'),
])
def test_requested_pose_frame_and_stops_refuse_before_preemption(rig, monkeypatch, leg_pose, message):
    api, drive, bus, goal = rig
    goal[:3] = leg_pose
    api._demo_thread = SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr(api, '_preempt_demo_thread',
                        lambda **kw: pytest.fail('invalid target cannot preempt'), raising=False)
    result = api.command_pose(goal, force=True)
    assert not result['ok'] and message in result['error']
    assert bus.calls == [] and bus.arm_samples == 0


@pytest.mark.parametrize('leg_pose', [[0., 40., 160.], [0., -52., 73.], [0., 0., 125.]])
def test_requested_pose_accepts_absolute_tibia_and_exact_physical_boundaries(rig, monkeypatch, leg_pose):
    api, drive, bus, goal = rig
    goal[:3] = leg_pose
    seen = []
    monkeypatch.setattr(inplace_demos, 'ease_to_pose',
                        lambda b, q, **kw: seen.append(q) or True)
    assert api.command_pose(goal, force=True)['ok']
    assert seen == [goal]  # no clipped substitute


def test_pose_raw_validation_uses_live_trims(rig):
    api, drive, bus, goal = rig
    bus.trims = [0.] * 18
    bus.trims[2] = 1000.
    result = api.command_pose(goal, force=True)
    assert not result['ok'] and 'raw servo' in result['error']
    assert bus.arm_samples == 0 and bus.calls == []


def test_pose_uses_canonical_hostname_stops(rig, monkeypatch):
    api, drive, bus, goal = rig
    monkeypatch.setattr(core.socket, 'gethostname', lambda: 'hexapod1.local')
    goal[:3] = [0., -60., 80.]  # allowed legacy envelope on this other hostname
    monkeypatch.setattr(inplace_demos, 'ease_to_pose', lambda *a, **kw: True)
    assert api.command_pose(goal, force=True)['ok']


def test_physical_target_stops_do_not_clip_measured_limp_preload(rig, monkeypatch):
    api, drive, bus, goal = rig
    drive.armed = False
    bus.hold = None
    bus.torque_known = "off"
    measured = [0., -53., 70.] * 6
    bus.arm_state.joint_position = np.deg2rad(measured)
    goal = [0., -52., 73.] * 6
    monkeypatch.setattr(inplace_demos, 'ease_to_pose', lambda *a, **kw: True)
    assert api.command_pose(goal)['ok']
    assert bus.calls[0][0] == 'preload'
    np.testing.assert_allclose(bus.calls[0][1], measured, rtol=0, atol=1e-12)
    assert bus.calls[1] == ('torque', True)


@pytest.mark.parametrize('gate', ['limits', 'nonfinite', 'delta', 'missing'])
def test_pose_target_gates_remain_before_arming(rig, monkeypatch, gate):
    api, drive, bus, goal = rig
    if gate == 'limits':
        goal[0] = 180.
    elif gate == 'nonfinite':
        goal[1] = float('nan')
    else:
        monkeypatch.setattr(api, '_delta_vs_present',
                            lambda q: (100., 0) if gate == 'delta' else (None, None))
    result = api.command_pose(goal, force=gate in ('limits', 'nonfinite'))
    assert not result['ok']
    assert bus.arm_samples == 0 and bus.calls == [] and api._bus_hot == 0


def test_admitted_glide_uses_physical_start_without_scan_enable_or_hold(monkeypatch):
    start = [0., 8., 78.] * 6
    goal = [0., 10., 80.] * 6
    calls = []
    for name in ('_live_robot_ids', '_enable_torque', '_read_pose', '_hold_here'):
        monkeypatch.setattr(inplace_demos, name,
                            lambda *a: pytest.fail('admitted glide must not re-arm or rebase'))
    def profile(actual, target, live, seconds):
        assert actual == start and target == goal
        assert live == set(SERVO_IDS) and seconds == 3.
        return 123, 45
    def write(bus, target, live, *, speed, acc):
        calls.append((target, speed, acc))
        raise RuntimeError('stop after requested glide write')
    monkeypatch.setattr(inplace_demos, '_glide_speed_acc', profile)
    monkeypatch.setattr(inplace_demos, '_write_pose', write)
    with pytest.raises(RuntimeError, match='stop after requested glide write'):
        inplace_demos.ease_to_pose(object(), goal, _admitted_start=start)
    assert calls == [(goal, 123, 45)]


def test_stage_arrival_cannot_use_legacy_unverified_reads():
    with pytest.raises(ValueError, match='requires verified fresh arrival reads'):
        inplace_demos.ease_to_pose(object(), [0., 20., 100.] * 6,
                                  _arrival_check=lambda goal, present: True)


def test_glide_profile_sizes_relative_hinge_travel():
    start = [0., 0., 80.] * 6
    goal = [0., 0., 80.] * 6
    goal[:3] = [0., -12.3, 96.2]  # abs max16.2, physical hinge travel28.5
    speed, acc = inplace_demos._glide_speed_acc(start, goal, set(SERVO_IDS), 3.)
    assert speed == int(28.5 * inplace_demos.COUNTS_PER_DEG / 3.)
    assert acc == 8
    # A missing hinge servo does not inflate the live-servo profile.
    live = set(SERVO_IDS) - {SERVO_IDS[2]}
    speed, _ = inplace_demos._glide_speed_acc(start, goal, live, 3.)
    assert speed == int(12.3 * inplace_demos.COUNTS_PER_DEG / 3.)


@pytest.fixture
def glide_clock(monkeypatch):
    now = [0.]
    monkeypatch.setattr(inplace_demos, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds)))
    return now


@pytest.mark.parametrize('scope, changed_hip, expected', [
    ('changed_hinges', False, True), ('changed_hinges', True, False),
    ('all', False, False),
])
def test_loaded_droop_only_blocks_participating_hinges(
        rig, monkeypatch, glide_clock, scope, changed_hip, expected):
    api, drive, bus, _ = rig
    goal = list(bus.hold['goal_deg'])
    goal[2] += 4.
    if changed_hip:
        goal[1] += 4.
        goal[2] += 4.  # preserve the intended knee hinge delta
    present = list(goal)
    present[1] -= 2.72
    present[2] -= 2.72 + 1.63  # physical knee residual1.63, hip2.72
    original_update = bus.estimator.update
    reads = []
    def update(*, want_full_feedback):
        state = original_update(want_full_feedback=want_full_feedback)
        if not want_full_feedback:
            state.joint_position = np.deg2rad(present)
            reads.append(state.timing['snapshot_seq'])
        return state
    monkeypatch.setattr(bus.estimator, 'update', update)
    monkeypatch.setattr(inplace_demos.CurrentPeakTracker, 'sample', lambda *a: None)
    monkeypatch.setattr(inplace_demos, '_write_pose', lambda b, q, *a, **kw: b.target(q))
    result = api.command_pose(goal, seconds=.2, arrival_scope=scope)
    assert result['ok'] is expected and drive.armed
    assert result['arrival_scope'] == scope
    assert result['arrival_joint_indices'] == (
        list(range(18)) if scope == 'all' else [1, 2] if changed_hip else [2])
    assert result['hinge_residual_deg'][1:3] == pytest.approx([2.72, 1.63])
    assert len(result['hinge_residual_deg']) == 18
    assert len(reads) >= 3 and len(set(reads)) == len(reads)
    assert bus.calls == [('target', tuple(goal))]
    if expected:
        assert result['arrival_state'] == 'changed_hinges_verified'
    else:
        assert result['arrival_state'] == 'unverified' and 'arrival unverified' in result['error']


@pytest.mark.parametrize('fault', ['missing', 'nonfinite_unselected', 'stale', 'abort', 'admission_imu'])
def test_changed_hinges_keeps_full_sample_and_abort_gates(rig, monkeypatch, glide_clock, fault):
    api, drive, bus, _ = rig
    goal = list(bus.hold['goal_deg'])
    goal[2] += 4.
    original_update = bus.estimator.update
    def update(*, want_full_feedback):
        state = original_update(want_full_feedback=want_full_feedback)
        if want_full_feedback:
            state.imu_ok = fault != 'admission_imu'
        else:
            state.joint_position = np.deg2rad(goal)
            if fault == 'missing':
                state.bus_ok = False
            elif fault == 'nonfinite_unselected':
                state.joint_position[17] = np.nan
            elif fault == 'stale':
                state.timing['pos_age_ms'] = 200.
            elif fault == 'abort':
                api._demo_abort.set()
        return state
    monkeypatch.setattr(bus.estimator, 'update', update)
    monkeypatch.setattr(inplace_demos.CurrentPeakTracker, 'sample', lambda *a: None)
    monkeypatch.setattr(inplace_demos, '_write_pose', lambda b, q, *a, **kw: b.target(q))
    result = api.command_pose(goal, seconds=.2, arrival_scope='changed_hinges', limp_after=True)
    assert not result['ok'] and not result['limped'] and drive.armed
    assert result['arrival_state'] == 'unverified'
    assert not any(call[0] == 'torque' for call in bus.calls)


def test_unchanged_quantized_goal_reports_hold_without_pose_arrival(rig, monkeypatch, glide_clock):
    api, _, bus, _ = rig
    goal = list(bus.hold['goal_deg'])
    goal[0] += .001  # same wire count, not an active yaw command
    bus.arm_state.joint_position = np.deg2rad([0., 4., 74.] * 6)
    reads = []
    original_update = bus.estimator.update
    def update(**kw):
        state = original_update(**kw)
        if not kw['want_full_feedback']:
            reads.append(state.timing['snapshot_seq'])
        return state
    monkeypatch.setattr(bus.estimator, 'update', update)
    monkeypatch.setattr(inplace_demos.CurrentPeakTracker, 'sample', lambda *a: None)
    monkeypatch.setattr(inplace_demos, '_write_pose', lambda b, q, *a, **kw: b.target(q))
    result = api.command_pose(goal, seconds=.2, arrival_scope='changed_hinges')
    assert result['ok'] and result['arrival_joint_indices'] == []
    assert result['arrival_state'] == 'no_active_changed_joints'
    assert result['hinge_residual_deg'][1] == pytest.approx(5.)
    assert len(reads) >= 3


@pytest.mark.parametrize('mask', [[-1], [18], [True], [1.5], [2, 2], '2'])
def test_arrival_mask_rejects_invalid_indices_before_writes(mask):
    with pytest.raises(ValueError, match='distinct integer indices'):
        inplace_demos.ease_to_pose(object(), [0., 10., 80.] * 6,
                                  _admitted_start=[0., 9., 79.] * 6,
                                  _arrival_read=lambda: None, _arrival_joints=mask)


def test_invalid_arrival_scope_cannot_arm(rig):
    api, _, bus, goal = rig
    assert not api.command_pose(goal, arrival_scope='whatever')['ok']
    assert bus.calls == [] and bus.arm_samples == 0


def test_changed_hinges_uses_coupled_physical_targets_from_ack(rig, monkeypatch):
    api, _, bus, _ = rig
    goal = list(bus.hold['goal_deg'])
    goal[1] += 4.  # absolute tibia held constant also changes physical knee
    seen = []
    monkeypatch.setattr(inplace_demos, 'ease_to_pose',
                        lambda *a, **kw: seen.append(kw['_arrival_joints']) or True)
    result = api.command_pose(goal, arrival_scope='changed_hinges')
    assert result['ok'] and seen == [[1, 2]]


def test_changed_hinges_refuses_changed_initial_ack_before_target(rig, monkeypatch):
    api, _, bus, goal = rig
    original_read = bus.acknowledged_hold
    def read():
        held = original_read()
        return held if bus.hold_reads == 1 else {**held, 'revision': 99}
    monkeypatch.setattr(bus, 'acknowledged_hold', read)
    monkeypatch.setattr(inplace_demos, 'ease_to_pose',
                        lambda *a, **kw: pytest.fail('changed ACK cannot start target'))
    result = api.command_pose(goal, arrival_scope='changed_hinges')
    assert not result['ok'] and 'unchanged verified initial held goals' in result['error']
    assert bus.calls == []


@pytest.mark.parametrize('fault', ['stuck', 'hinge', 'partial', 'nonfinite', 'stale',
                                  'old_host', 'repeated', 'missing_seq', 'fractional_seq',
                                  'negative_age', 'future_host', 'short_vector', 'frozen_host'])
def test_api_unverified_arrival_retains_goal_without_limp(rig, monkeypatch, glide_clock, fault):
    api, drive, bus, goal = rig
    original_update = bus.estimator.update
    admitted_timestamp = [None]

    def sample(*, want_full_feedback):
        state = original_update(want_full_feedback=want_full_feedback)
        if want_full_feedback:
            admitted_timestamp[0] = state.timestamp
            return state
        state.joint_position = np.deg2rad(goal)
        if fault == 'stuck':
            state.joint_position[0] += np.deg2rad(5.)
        elif fault == 'hinge':
            state.joint_position[1] += np.deg2rad(2.)
            state.joint_position[2] -= np.deg2rad(2.)  # abs passes, hinge4° fails
        elif fault == 'partial':
            state.bus_ok = False
        elif fault == 'nonfinite':
            state.joint_position[0] = np.nan
        elif fault == 'stale':
            state.timing['pos_age_ms'] = 200.
        elif fault == 'old_host':
            state.timestamp -= 1.
        elif fault == 'future_host':
            state.timestamp += 1.
        elif fault == 'frozen_host':
            state.timestamp = admitted_timestamp[0]
        elif fault == 'short_vector':
            state.joint_position = state.joint_position[:17]
        elif fault == 'negative_age':
            state.timing['pos_age_ms'] = -1.
        elif fault == 'repeated':
            state.timing['snapshot_seq'] = 1
        elif fault == 'missing_seq':
            state.timing['snapshot_seq'] = None
        elif fault == 'fractional_seq':
            state.timing['snapshot_seq'] = 1.5
        return state

    # Keep the fixture's identity update valid even after corrupting one read.
    seq_counter = [0]
    def update(**kw):
        bus.arm_state.timing['snapshot_seq'] = seq_counter[0]
        seq_counter[0] += 1
        return sample(**kw)
    monkeypatch.setattr(bus.estimator, 'update', update)
    monkeypatch.setattr(inplace_demos.CurrentPeakTracker, 'sample', lambda *a: None)
    monkeypatch.setattr(inplace_demos, '_write_pose',
                        lambda b, q, *a, **kw: b.target(q))
    for name in ('_read_pose', '_hold_here', '_enable_torque', '_live_robot_ids'):
        monkeypatch.setattr(inplace_demos, name,
                            lambda *a, **kw: pytest.fail('strict path cannot rebase or use partial reads'))
    result = api.command_pose(goal, seconds=.2, limp_after=True)
    assert not result['ok'] and not result['limped']
    assert 'arrival unverified' in result['error']
    assert result['last_goal_preserved'] and result['motion_state'] == 'unverified'
    assert drive.armed and api._bus_hot == 0
    assert bus.calls == [('target', tuple(goal))]  # no timeout rewrite or torque off
    assert bus.hold['goal_deg'] == goal


@pytest.mark.parametrize('interruption', ['repeated', 'partial', 'wrap'])
def test_api_three_fresh_arrivals_allow_requested_release(rig, monkeypatch, glide_clock, interruption):
    api, drive, bus, goal = rig
    original_update = bus.estimator.update
    reads = []
    sequences = ([65532, 65533, 65534, 65535, 0, 0, 1, 2, 3] if interruption == 'wrap'
                 else [2, 3, 4, 5, 5, 6, 7, 8] if interruption == 'repeated'
                 else [2, 3, 4, 5, 6, 7, 8, 9])
    if interruption == 'wrap':
        bus.arm_state.timing['snapshot_seq'] = 65530
    def update(*, want_full_feedback):
        state = original_update(want_full_feedback=want_full_feedback)
        if not want_full_feedback:
            state.joint_position = np.deg2rad(goal)
            # Interleaved repeated samples must reset the consecutive count.
            seq = sequences[len(reads)]
            state.timing['snapshot_seq'] = seq
            state.bus_ok = not (interruption == 'partial' and len(reads) == 4)
            reads.append(seq)
        return state
    monkeypatch.setattr(bus.estimator, 'update', update)
    monkeypatch.setattr(inplace_demos.CurrentPeakTracker, 'sample', lambda *a: None)
    monkeypatch.setattr(inplace_demos, '_write_pose', lambda b, q, *a, **kw: b.target(q))
    result = api.command_pose(goal, seconds=.2, limp_after=True)
    assert result['ok'] and result['limped'] and not drive.armed
    assert reads == sequences
    assert bus.calls == [('target', tuple(goal)), ('torque', False)]


def test_legacy_glide_timeout_behavior_is_unchanged(monkeypatch, glide_clock):
    start, goal = [0., 0., 0.] * 6, [0., 10., 80.] * 6
    writes = []
    monkeypatch.setattr(inplace_demos, '_read_pose', lambda *a: start)
    monkeypatch.setattr(inplace_demos, '_write_pose',
                        lambda b, q, live, **kw: writes.append((q, kw)))
    assert inplace_demos.ease_to_pose(object(), goal, seconds=.2, _admitted_start=start)
    assert len(writes) == 2
    assert writes[-1] == (goal, {'speed': inplace_demos.ZERO_SPEED, 'acc': inplace_demos.ZERO_ACC})


@pytest.mark.parametrize('abort_at', [1, 2])
def test_admitted_glide_abort_before_target_keeps_held_goal(monkeypatch, abort_at):
    checks = 0
    def abort():
        nonlocal checks
        checks += 1
        return checks == abort_at
    for name in ('_live_robot_ids', '_enable_torque', '_read_pose', '_hold_here', '_write_pose'):
        monkeypatch.setattr(inplace_demos, name,
                            lambda *a, **kw: pytest.fail('no bus action on aborted handoff'))
    assert not inplace_demos.ease_to_pose(
        object(), [0., 10., 80.] * 6, abort_check=abort,
        _admitted_start=[0., 8., 78.] * 6)


@pytest.mark.parametrize("after_target", [False, True])
def test_software_failure_preserves_proven_loaded_targets(rig, monkeypatch, after_target):
    api, drive, bus, goal = rig
    previous = bus.hold

    def glide(b, q, **_kw):
        if after_target:
            b.target(q)
        _fail()

    monkeypatch.setattr(inplace_demos, "ease_to_pose", glide)
    result = api.command_pose(goal, limp_after=True)

    assert result["ok"] is False and result["limped"] is False
    assert result["last_goal_preserved"] is True
    assert result["torque_command_state"] == "on"
    assert result["torque_state"] == result["motion_state"] == "unverified"
    assert drive.armed is True and drive.mode == "idle"
    assert api._activity == "error" and api._bus_hot == 0
    assert bus.calls == ([("target", tuple(goal))] if after_target else [])
    assert bus.hold == ({"source": "mcu_acknowledged_commands", "revision": 2,
                         "goal_deg": goal} if after_target else previous)


@pytest.mark.parametrize("proof", ["missing", "raises"])
def test_unproven_targets_do_not_claim_armed_or_limp(rig, monkeypatch, proof):
    api, drive, bus, goal = rig
    if proof == "missing":
        bus.hold = None
    else:
        monkeypatch.setattr(bus, "acknowledged_hold", _fail)
    monkeypatch.setattr(inplace_demos, "ease_to_pose", _fail)
    result = api.command_pose(goal)
    assert bus.calls == []
    assert drive.armed is False and result["limped"] is False
    assert result["last_goal_preserved"] is None
    assert result["torque_state"] == result["torque_command_state"] == "unverified"


@pytest.mark.parametrize("proof", ["known", "missing", "raises"])
def test_repeated_stop_after_pose_exception_retains_unverified_state(rig, monkeypatch, proof):
    from api.demos import DemosApi
    from types import MethodType
    api, drive, bus, goal = rig
    monkeypatch.setattr(api, '_preempt_demo_thread',
                        MethodType(DemosApi._preempt_demo_thread, api), raising=False)

    def fail_after_target(b, q, **kw):
        b.target(q)
        if proof == 'missing':
            b.hold = None
        elif proof == 'raises':
            monkeypatch.setattr(b, 'acknowledged_hold', _fail)
        _fail()

    monkeypatch.setattr(inplace_demos, 'ease_to_pose', fail_after_target)
    result = api.command_pose(goal)
    assert not result['ok'] and result['motion_state'] == 'unverified'
    assert api._demo_thread is None and api._demo_telemetry == result
    assert drive.armed is (proof == 'known')
    reads = bus.hold_reads
    monkeypatch.setattr(bus, 'acknowledged_hold',
                        lambda: pytest.fail('stop must use latched provenance without new reads'))
    for _ in range(2):
        stopped = DemosApi.stop_demo(api)
        assert not stopped['ok'] and stopped['worker_stopped']
        assert not stopped['demo']['running']
        assert stopped['motion_state'] == stopped['torque_state'] == 'unverified'
        assert stopped['last_goal_preserved'] is (True if proof == 'known' else None)
        assert stopped['torque_command_state'] == ('on' if proof == 'known' else 'unverified')
    assert bus.calls == [('target', tuple(goal))] and bus.hold_reads == reads


def test_quarantined_exception_does_not_lookup_proof_or_touch_bus(rig, monkeypatch):
    api, drive, bus, goal = rig
    reader = SimpleNamespace(_thread=SimpleNamespace(is_alive=lambda: True))

    def glide(*_a, **_kw):
        quarantine_bus(bus, reader, "reader still owns link")
        _fail()

    monkeypatch.setattr(inplace_demos, "ease_to_pose", glide)
    try:
        result = api.command_pose(goal)
        assert result["bus_quarantined"] is True
        assert result["bus_available"] is False
        assert result["torque_state"] == "unverified" and drive.armed is False
        assert bus.hold_reads == 1 and bus.calls == []  # arming proof, no quarantined read
    finally:
        reader._thread = None
        clear_bus_quarantine(bus, reader)


@pytest.mark.parametrize("during_lookup", [False, True])
def test_superseded_exception_cannot_change_new_job(rig, monkeypatch, during_lookup):
    api, drive, bus, goal = rig

    def replace_job():
        api._demo_gen += 1
        api._demo_status = drive.status = "new job"
        api._demo_telemetry = {"new": True}
        api._activity = "demo"
        drive.mode = "new_mode"
        drive.armed = True

    def glide(*_a, **_kw):
        if not during_lookup:
            replace_job()
        _fail()

    def read_hold():
        replace_job()
        return bus.hold

    monkeypatch.setattr(inplace_demos, "ease_to_pose", glide)
    if during_lookup:
        monkeypatch.setattr(bus, "acknowledged_hold", read_hold)
    result = api.command_pose(goal)
    assert result["aborted"] is True
    assert drive.armed is True and drive.mode == "new_mode"
    assert drive.status == api._demo_status == "new job"
    assert api._demo_telemetry == {"new": True} and api._activity == "demo"
    assert bus.calls == [] and api._bus_hot == 0


def test_existing_hard_stop_is_not_undone_or_repeated(rig, monkeypatch):
    api, drive, bus, goal = rig

    def glide(*_a, **_kw):
        bus.enable_all_torque(False)
        drive.armed = False
        drive.mode = "idle"
        drive.status = api._activity_detail = "confirmed hard stop"
        api._activity = "limp"
        _fail()

    monkeypatch.setattr(inplace_demos, "ease_to_pose", glide)
    result = api.command_pose(goal)
    assert bus.calls == [("torque", False)]
    assert drive.armed is False and api._activity == "limp"
    assert drive.status == api._activity_detail == "confirmed hard stop"
    assert result["last_goal_preserved"] is None


@pytest.mark.parametrize("report_fails", [False, True])
def test_explicit_successful_limp_after_is_preserved(rig, monkeypatch, report_fails):
    api, drive, bus, goal = rig
    monkeypatch.setattr(inplace_demos, "ease_to_pose", lambda *_a, **_kw: True)
    if report_fails:
        monkeypatch.setattr(api, "robot_state", _fail)
    result = api.command_pose(goal, limp_after=True)
    assert bus.calls == [("torque", False)]
    assert drive.armed is False and api._activity == "limp"
    assert result["ok"] is not report_fails
    if report_fails:
        assert result["limped"] is True and result["torque_state"] == "off"


def test_aborted_pose_does_not_apply_planned_limp_after(rig, monkeypatch):
    api, drive, bus, goal = rig
    before = bus.hold
    monkeypatch.setattr(inplace_demos, 'ease_to_pose', lambda *_a, **_kw: False)
    result = api.command_pose(goal, limp_after=True)
    assert not result['ok'] and result['limp_after'] and not result['limped']
    assert bus.hold == before and bus.calls == []
    assert drive.armed and api._activity == 'armed' and api._demo_status == 'aborted'


def test_midglide_abort_retains_ack_goal_without_encoder_rebase_or_release(rig, monkeypatch):
    api, drive, bus, goal = rig
    stopped = [0., 9.5, 79.5] * 6

    def write(b, target, live, **kw):
        b.target(target)
        bus.arm_state.joint_position = np.radians(stopped)
        api._demo_abort.set()  # abort after the requested target was sent

    monkeypatch.setattr(inplace_demos, '_write_pose', write)
    monkeypatch.setattr(bus, 'write_all', lambda *a, **kw: pytest.fail('no abort rewrite'))
    monkeypatch.setattr(inplace_demos, '_hold_here', lambda *a: pytest.fail('no legacy abort read'))
    for name in ('_live_robot_ids', '_enable_torque', '_read_pose'):
        monkeypatch.setattr(inplace_demos, name,
                            lambda *a: pytest.fail('no repeat arming or initial pose read'))
    result = api.command_pose(goal, limp_after=True)
    assert not result['ok'] and not result['limped'] and result['last_goal_preserved']
    assert bus.calls == [('target', tuple(goal))]
    assert bus.hold['goal_deg'] == goal
    assert result['held_goal'] == bus.hold and result['motion_state'] == 'unverified'
    assert drive.armed and api._activity == 'armed' and api._bus_hot == 0


def test_failure_before_bus_hot_does_not_release_another_owner(rig, monkeypatch):
    api, drive, bus, goal = rig
    api._bus_hot = 2
    monkeypatch.setattr(drive.gait, "stop", _fail)
    result = api.command_pose(goal)
    assert result["ok"] is False and api._bus_hot == 2
    assert drive.armed is True and bus.calls == []


def test_synchronous_pose_registers_owner_and_controlled_stop_waits_for_it(rig, monkeypatch):
    from api.demos import DemosApi
    from types import MethodType
    api, drive, bus, goal = rig
    monkeypatch.setattr(api, '_preempt_demo_thread',
                        MethodType(DemosApi._preempt_demo_thread, api), raising=False)
    entered = threading.Event()
    release_http = threading.Event()
    results = []
    stopped = [0., 9.5, 79.5] * 6
    def write(b, q, live, **kw):
        b.target(q)
        b.hold['goal_counts'] = list(range(2048, 2066))
        bus.arm_state.joint_position = np.radians(stopped)
        entered.set()
        assert api._demo_abort.wait(1.), 'stop never signaled the pose owner'
    monkeypatch.setattr(inplace_demos, '_write_pose', write)
    monkeypatch.setattr(bus, 'write_all', lambda *a, **kw: pytest.fail('no abort rewrite'))
    monkeypatch.setattr(inplace_demos, '_hold_here', lambda *a: pytest.fail('legacy abort path'))
    def request_thread():
        results.append(api.command_pose(goal, limp_after=True))
        assert release_http.wait(1.), 'stop waited for HTTP keep-alive instead of motion ownership'
    worker = threading.Thread(target=request_thread)
    worker.start()
    try:
        assert entered.wait(1.)
        assert api._demo_thread is worker
        assert api.demo_state()['running'] and api.demo_state()['bus_hot']
        stopped_reply = DemosApi.stop_demo(api)
        assert not stopped_reply['ok'] and stopped_reply['worker_stopped']
        assert stopped_reply['motion_state'] == 'unverified'
        assert not stopped_reply['demo']['running']
        assert worker.is_alive() and not release_http.is_set()
        repeated = DemosApi.stop_demo(api)
        assert not repeated['ok'] and repeated['worker_stopped']
        assert repeated['motion_state'] == 'unverified'
        assert repeated['held_goal'] == bus.hold
    finally:
        api._demo_abort.set()
        release_http.set()
        worker.join(1.)
    assert not worker.is_alive() and api._demo_thread is None
    assert results[0]['last_goal_preserved'] and not results[0]['limped']
    assert results[0]['held_goal'] == bus.hold
    assert results[0]['held_goal']['goal_counts'] == list(range(2048, 2066))
    assert results[0]['torque_command_state'] == 'on' and results[0]['torque_state'] == 'unverified'
    assert bus.calls == [('target', tuple(goal))]
    assert drive.armed and drive.mode == 'idle' and api._bus_hot == 0


def test_stop_never_claims_success_when_pose_owner_cannot_exit(rig, monkeypatch):
    from api.demos import DemosApi
    from types import MethodType
    api, drive, bus, _ = rig
    joins = []
    now = [0.]
    def join(timeout):
        joins.append(timeout)
        now[0] += timeout
    monkeypatch.setattr('api.demos.time.monotonic', lambda: now[0])
    api._demo_thread = SimpleNamespace(is_alive=lambda: True,
                                      join=join)
    api._demo_name = 'api_pose'
    monkeypatch.setattr(api, '_preempt_demo_thread',
                        MethodType(DemosApi._preempt_demo_thread, api), raising=False)
    result = DemosApi.stop_demo(api)
    assert not result['ok'] and not result['worker_stopped']
    assert result['demo']['running'] and result['motion_state'] == 'unverified'
    assert api._demo_abort.is_set() and sum(joins) == pytest.approx(4.)
    assert max(joins) <= .05
    assert bus.calls == [] and drive.armed


def test_completed_pose_publishes_released_owner_and_bus(rig, monkeypatch):
    api, _, _, goal = rig
    monkeypatch.setattr(inplace_demos, 'ease_to_pose', lambda *a, **kw: True)
    def robot_snapshot():
        assert api._demo_thread is None and api._bus_hot == 0
        return {'demo': api.demo_state()}
    monkeypatch.setattr(api, 'robot_state', robot_snapshot)
    result = api.command_pose(goal)
    assert result['ok']
    assert not result['demo']['running'] and not result['demo']['bus_hot']
    assert not result['robot']['demo']['running']


@pytest.mark.parametrize('failure', ['stale_abort', 'superseded'])
def test_pose_abort_does_not_write_from_stale_data_or_after_supersession(rig, monkeypatch, failure):
    api, drive, bus, goal = rig
    newer = SimpleNamespace(is_alive=lambda: True)
    def write(b, q, live, **kw):
        b.target(q)
        api._demo_abort.set()
        if failure == 'stale_abort':
            bus.arm_state.timing['pos_age_ms'] = 500.
        else:
            api._demo_gen += 1
            api._demo_thread = newer
    monkeypatch.setattr(inplace_demos, '_write_pose', write)
    monkeypatch.setattr(inplace_demos, '_hold_here', lambda *a: pytest.fail('legacy abort path'))
    result = api.command_pose(goal, limp_after=True)
    assert not result['ok'] and bus.calls == [('target', tuple(goal))]
    assert drive.armed and bus.hold['goal_deg'] == goal
    if failure == 'stale_abort':
        assert result['last_goal_preserved'] and result['held_goal'] == bus.hold
        assert result['motion_state'] == 'unverified' and api._demo_thread is None
    else:
        assert result['aborted'] and api._demo_thread is newer


def test_aborted_pose_with_unknown_ack_revokes_logical_permission_without_limp(rig, monkeypatch):
    api, drive, bus, goal = rig
    def write(b, q, live, **kw):
        b.target(q)
        b.hold = None
        api._demo_abort.set()
    monkeypatch.setattr(inplace_demos, '_write_pose', write)
    monkeypatch.setattr(inplace_demos, '_hold_here', lambda *a: pytest.fail('no encoder rebase'))
    result = api.command_pose(goal, limp_after=True)
    assert not result['ok'] and not result['limped'] and not drive.armed
    assert result['torque_command_state'] == result['motion_state'] == 'unverified'
    assert bus.calls == [('target', tuple(goal))]
    assert api._demo_thread is None and api._bus_hot == 0
