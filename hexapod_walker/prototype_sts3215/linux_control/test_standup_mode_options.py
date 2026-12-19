"""Mode controls run the real stand worker against a fake bus and clock."""
from threading import Event, RLock
from types import SimpleNamespace

import pytest
import numpy as np

import api.standup as stand
import inplace_demos as demos
from hexapod_core.joint_frame import servo_relative_to_robot_abs


@pytest.fixture
def playback(monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_FAMILY", "sts3215")
    clock = SimpleNamespace(now=0.0)
    def sleep(seconds):
        clock.now += seconds
    monkeypatch.setattr(stand, "time", SimpleNamespace(
        monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(stand, "_emit_servo_fb", lambda *a, **kw: None)
    monkeypatch.setattr("event_log.emit", lambda *a, **kw: None)
    trace = SimpleNamespace(writes=[], stream=[], starts=[], torques=[], guards=0,
                            feedback_deg=None, snapshots=[], health=[],
                            glide=demos.ease_to_pose)
    def read_snapshot():
        trace.snapshots.append(clock.now)
        return {"seq": len(trace.snapshots)}
    monkeypatch.setattr(demos, "_enable_torque", lambda *a: None)
    monkeypatch.setattr(demos, "_live_robot_ids", lambda bus: set(range(18)))
    monkeypatch.setattr(demos, "_set_torque_limit",
                        lambda bus, live, torque: trace.torques.append(torque))
    monkeypatch.setattr(demos, "_write_pose", lambda bus, q, live, **kw:
                        trace.writes.append((list(q), kw)))
    monkeypatch.setattr(demos, "ease_to_pose", lambda *a, **kw:
                        pytest.fail("unexpected alignment motion"))

    class Tracker:
        peak_a = peak_total_a = 0.1
        peak_joint = 0
        discarded = 0
        telemetry_fault_joint = None
        last_fb = []
        def sample(self, bus, live):
            trace.health.append(clock.now)
            self.last_fb = ([] if trace.feedback_deg is None else
                            [{"joint": 0, "deg": trace.feedback_deg}])
        def sweep_peak_a(self):
            return (0.1, 0)

    class Guard:
        HARD_CAP_A = 4.0
        def __init__(self, *a, **kw):
            pass
        def check(self):
            trace.guards += 1
            return False

    class Streamer:
        def write(self, bus, q, live, **kw):
            if not trace.stream:
                trace.starts.append(list(self.last))
            trace.stream.append((clock.now, list(q), kw))

    monkeypatch.setattr(demos, "CurrentPeakTracker", Tracker)
    monkeypatch.setattr(demos, "MotionGuard", Guard)
    monkeypatch.setattr(demos, "PoseStreamer", Streamer)

    class Bench(stand.StandupApi):
        def __init__(self, options):
            self.mode = {"keyframes": [
                {"q_deg": [yaw, 0, 0] * 6, "s": 1.0}
                for yaw in (0, 10, 20)], **options}
            self._lock = RLock()
            self._demo_gen = 1
            self._demo_abort = Event()
            self._demo_thread = None
            self._demo_status = ""
            self.drive = SimpleNamespace(
                dry_run=False, bus=SimpleNamespace(read_snapshot=read_snapshot),
                armed=True, _lock=RLock(),
                gait=SimpleNamespace(stop=lambda: None),
                _max_delta_vs_present=lambda q: (2.0, 0))
        def _load_standup(self):
            return {"modes": {"test": self.mode}}
        def _drive_active(self):
            return False
        def _bus_hot_begin(self):
            pass
        def _bus_hot_end(self):
            pass
        def _set_activity(self, *args):
            pass

    return Bench, trace, clock


@pytest.mark.parametrize("failed", [False, True])
def test_cold_stand_uses_shared_admission_before_motion(playback, monkeypatch, failed):
    import rl_policy
    from rl_move import robot_state

    Bench, trace, _ = playback
    bench = Bench({"adaptive_timing": False})
    bench.drive.armed = False
    bench.drive._torque_all = lambda value: pytest.fail("direct cold torque enable")
    admitted = []
    monkeypatch.setattr(robot_state, "RobotStateEstimator", lambda bus: object())

    def arm(bus, drive, est, **kw):
        assert not trace.writes and not trace.stream
        assert kw["torque_limit"] == 700 and kw["require_held_if_armed"]
        assert not kw["abort_check"]()
        admitted.append(True)
        if failed:
            raise RuntimeError("preload rejected")
        drive.armed = True

    monkeypatch.setattr(rl_policy, "_arm_present_pose", arm)
    result = bench.standup(mode="test", torque=700, force=True, sync_gen=1)
    assert admitted == [True]
    assert result["ok"] is not failed
    if failed:
        assert result["error"] == "preload rejected"
        assert not trace.writes and not trace.stream and not bench.drive.armed
        assert trace.torques == []  # failed admission cannot restore a larger limit


@pytest.fixture
def lower_alignment(playback, monkeypatch):
    from api import core
    from rl_move import robot_state

    Bench, trace, clock = playback
    monkeypatch.setattr(demos, "time", stand.time)
    monkeypatch.setattr(core, "time", stand.time)
    monkeypatch.setattr(demos, "ease_to_pose", trace.glide)
    bench = Bench({"adaptive_timing": False})
    bench.mode["keyframes"] = [
        {"q_deg": [0., 0., 0.] * 6, "s": .1},
        {"q_deg": [0., 20.04, 83.23] * 6, "s": .1},
        {"q_deg": [0., 20.87, 82.17] * 6, "s": 2.16},
    ]
    goal = servo_relative_to_robot_abs(bench.mode["keyframes"][1]["q_deg"])
    bench.drive._max_delta_vs_present = lambda q: (0. if trace.stream else 8.2, 1)
    trace.arrival = list(goal)
    trace.reads = []
    trace.fault = None

    def update(*, want_full_feedback):
        assert not want_full_feedback  # replace position acquisition, no new audit
        index = len(trace.reads)
        positions = list(trace.arrival if index else goal)
        if not index:
            positions[1] -= 8.2
        state = SimpleNamespace(
            bus_ok=True, timestamp=clock.now, joint_position=np.deg2rad(positions),
            timing={"snapshot_seq": index + 1, "pos_age_ms": 0.})
        if index and trace.fault:
            trace.fault(state, index)
        trace.reads.append(clock.now)
        return state

    monkeypatch.setattr(robot_state, "RobotStateEstimator", lambda bus:
                        SimpleNamespace(update=update))
    for name in ("_read_pose", "_hold_here", "_limp_all"):
        monkeypatch.setattr(demos, name, lambda *a, **kw:
                            pytest.fail("verified lower must not rebase or release"))
    monkeypatch.setattr(demos.MotionGuard, "stop_hold", lambda *a, **kw:
                        pytest.fail("alignment failure must retain the commanded goal"),
                        raising=False)
    return bench, trace, clock, goal


@pytest.mark.parametrize("captured", [
    [0.17578125, 17.9296875, 101.513671875],   # backward-progress-fixed
    [-0.17578125, 18.28125, 100.634765625],    # neutral-startup-cycle
])
def test_lower_alignment_accepts_captured_servo_errors_without_timeout(lower_alignment, captured):
    bench, trace, _, goal = lower_alignment
    # The neutral absolute tibia is 2.635deg short, but its two physical
    # servos are only 1.759deg (hip) and 0.876deg (hinge) from their goals.
    trace.arrival[:3] = captured
    result = bench.standup(mode="test", direction="down", speed=.25,
                           force=True, sync_gen=1)
    assert result["ok"], result
    assert trace.writes[0] == (goal, {"speed": 40, "acc": 8})
    assert trace.stream[0][0] == pytest.approx(5.0)  # unchanged 8.64s profile floor
    assert len(trace.reads) == 51  # admission, then three arrivals after 4.752s
    assert "align 5.00s" in result["timing"]


@pytest.mark.parametrize("already_in_entry", [False, True])
def test_lower_accepts_captured_entry_before_or_after_alignment(
        lower_alignment, already_in_entry):
    bench, trace, _, goal = lower_alignment
    # 2026-12-18 09:16:46Z snapshot, after the MLP canary's alignment timeout.
    # The raw W command selected the narrow penultimate frame: hip20.04,
    # hinge83.23 (robot_abs tibia103.27), not the raw file's wide endpoint.
    trace.arrival = [
        -.17578125, 17.2265625, 100.458984375,
        .17578125, 19.951171875, 103.095703125,
        -.087890625, 18.896484375, 102.392578125,
        -.17578125, 19.16015625, 102.12890625,
        .263671875, 18.369140625, 101.337890625,
        -.17578125, 19.951171875, 103.095703125,
    ]
    if already_in_entry:
        bench.drive._max_delta_vs_present = lambda q: (
            max(abs(g - p) for g, p in zip(q, trace.arrival)), 1)
    result = bench.standup(mode="test", direction="down", speed=.25,
                           force=True, sync_gen=1)
    assert result["ok"], result
    assert trace.starts == [goal]
    assert trace.torques == [700, 1000]
    if already_in_entry:
        assert not trace.reads  # ordinary entry requires no alignment command
        assert trace.stream[0][0] == 0.
    else:
        assert trace.writes[0] == (goal, {"speed": 40, "acc": 8})
        assert len(trace.reads) == 51  # three fresh confirmations after the floor
        assert trace.stream[0][0] == pytest.approx(5.)


def test_lower_entry_uses_absolute_band_without_changing_pose_servo_tolerance(lower_alignment):
    bench, trace, _, goal = lower_alignment
    trace.arrival[1] += 2.
    trace.arrival[2] -= 2.  # abs2deg meets entry; hinge4deg fails ordinary pose
    result = bench.standup(mode="test", direction="down", speed=.25,
                           force=True, sync_gen=1)
    assert result["ok"], result
    assert trace.starts == [goal]
    assert trace.stream[0][0] == pytest.approx(5.)
    assert demos.SETTLE_DEG == 2.5


@pytest.mark.parametrize("fault", ["outside_entry", "repeated", "stale", "partial", "abort"])
@pytest.mark.parametrize("final_read_failure", [False, True])
def test_lower_alignment_failure_keeps_goal_without_stream_rewrite_or_limp(
        lower_alignment, fault, final_read_failure):
    bench, trace, _, goal = lower_alignment

    def corrupt(state, index):
        if fault == "outside_entry":
            state.joint_position[1] += np.deg2rad(5.01)
        elif fault == "repeated":
            state.timing["snapshot_seq"] = 1
        elif fault == "stale":
            state.timing["pos_age_ms"] = 200.
        elif fault == "partial":
            state.bus_ok = False
        else:
            bench._demo_abort.set()
    trace.fault = corrupt
    if final_read_failure:
        def unavailable():
            raise OSError("final snapshot unavailable")
        bench.drive.bus.read_snapshot = unavailable
    result = bench.standup(mode="test", direction="down", speed=.25,
                           force=True, sync_gen=1)
    assert not result["ok"] and not result["limped"]
    assert not result["alignment_verified"] and result["motion_state"] == "unverified"
    assert ("alignment aborted" if fault == "abort" else "arrival unverified") in result["error"]
    if final_read_failure:
        assert result["final_feedback_error"] == "final snapshot unavailable"
    assert trace.writes == [(goal, {"speed": 40, "acc": 8})]
    assert trace.stream == [] and bench.drive.armed and bench.drive.mode == "idle"


@pytest.mark.parametrize("fault", ["repeated", "stale"])
def test_lower_alignment_interruption_restarts_three_fresh_confirmations(lower_alignment, fault):
    bench, trace, _, _ = lower_alignment
    def interrupt(state, index):
        if index == 49:  # second possible confirmation after the duration floor
            if fault == "repeated":
                state.timing["snapshot_seq"] -= 1
            else:
                state.timing["pos_age_ms"] = 200.
    trace.fault = interrupt
    result = bench.standup(mode="test", direction="down", speed=.25,
                           force=True, sync_gen=1)
    assert result["ok"], result
    assert trace.stream[0][0] == pytest.approx(5.2)
    assert len(trace.reads) == 53


@pytest.mark.parametrize("name", ["replant", "adaptive_timing"])
@pytest.mark.parametrize("value", ["false", 0, 1, None, [], {}])
def test_invalid_options_refuse_before_preemption_or_motion(playback, name, value):
    Bench, trace, _ = playback
    bench = Bench({name: value})
    bench._drive_active = lambda: pytest.fail("invalid mode reached job handling")
    result = bench.standup(mode="test", force=True)
    assert result["ok"] is False
    assert f"{name} must be a boolean" in result["error"]
    assert trace.writes == trace.stream == trace.torques == []


@pytest.mark.parametrize("options,replants", [({}, True), ({"replant": True}, True),
                                                ({"replant": False}, False)])
def test_final_replant_is_opt_out_and_hold_remains(playback, options, replants):
    Bench, trace, _ = playback
    result = Bench(options).standup(mode="test", force=True, sync_gen=1)
    assert result["ok"], result
    assert any(kw["speed"] == 400 for _, kw in trace.writes) is replants
    assert trace.writes[-1][1] == {"speed": 300, "acc": 40}
    assert trace.torques[-1] == 1000
    assert trace.guards > 0


@pytest.mark.parametrize("replant,expected_yaw", [(True, 10), (False, 20)])
def test_down_frame_drop_is_opt_out(playback, replant, expected_yaw):
    Bench, trace, _ = playback
    result = Bench({"replant": replant}).standup(
        mode="test", direction="down", force=True, sync_gen=1)
    assert result["ok"], result
    assert trace.starts[0] == servo_relative_to_robot_abs([expected_yaw, 0, 0] * 6)
    assert trace.writes[-1][0] == servo_relative_to_robot_abs([0, 0, 0] * 6)


@pytest.mark.parametrize("replant", [False, True])
def test_down_reseat_is_opt_out(playback, replant):
    Bench, trace, _ = playback
    bench = Bench({"replant": replant})
    # Currently at the wide endpoint, so the legacy down route re-seats.
    bench.drive._max_delta_vs_present = lambda q: (0.0 if q[0] == 20 else 2.0, 0)
    result = bench.standup(mode="test", direction="down", force=True, sync_gen=1)
    assert result["ok"], result
    assert any(kw["speed"] == 400 for _, kw in trace.writes) is replant
    assert trace.starts[0][0] == (10 if replant else 20)


@pytest.mark.parametrize("adaptive", [False, True, None])
@pytest.mark.parametrize("feedback_deg", [None, 100.0])
def test_fixed_timing_preserves_authored_schedule(playback, adaptive, feedback_deg):
    Bench, trace, _ = playback
    trace.feedback_deg = feedback_deg
    options = {"replant": False}
    if adaptive is not None:
        options["adaptive_timing"] = adaptive
    result = Bench(options).standup(
        mode="test", force=True, sync_gen=1)
    assert result["ok"], result
    last_stream_time = trace.stream[-1][0]
    if adaptive is not False:
        if feedback_deg is None:
            assert last_stream_time < 1.5
        else:
            assert last_stream_time > 3.0
    else:
        assert last_stream_time == pytest.approx(1.95)
        for now, q, profile in trace.stream:
            assert q[0] == pytest.approx(min(20, (now + 0.12) * 10))
            assert profile["max_speed"] == 3000
            assert profile["max_acc"] == 200


def test_no_replant_refuses_sagged_down_before_motor_writes(playback):
    Bench, trace, _ = playback
    bench = Bench({"replant": False})
    bench._present_pose18 = lambda: ([0] * 18, [])
    bench._normal_standing_pose = lambda pose: None
    bench._sagged_stance = lambda pose: True
    result = bench.standup(mode="test", direction="down", sync_gen=1)
    assert result["ok"] is False
    assert "mode disables replant" in result["error"]
    assert trace.writes == trace.stream == trace.torques == []


def test_stand_worker_refreshes_snapshot_with_each_sparse_health_sweep(playback):
    Bench, trace, _ = playback
    bench = Bench({"replant": False, "adaptive_timing": False})
    for frame in bench.mode["keyframes"]:
        frame["s"] = 4.0
    result = bench.standup(mode="test", force=True, sync_gen=1)
    assert result["ok"], result
    assert trace.snapshots == trace.health
    assert len(trace.snapshots) > 20
    assert max(b - a for a, b in zip(trace.snapshots, trace.snapshots[1:])) < 0.31
    assert len(trace.snapshots) < len(trace.stream) / 3  # sparse, not every tick


def test_direct_servo_bus_keeps_existing_health_path(playback):
    Bench, trace, _ = playback
    bench = Bench({"replant": False})
    bench.drive.bus = object()  # direct USB bus has no MCU snapshot capability
    result = bench.standup(mode="test", force=True, sync_gen=1)
    assert result["ok"], result
    assert trace.snapshots == []
    assert trace.health


@pytest.mark.parametrize("direction", ["up", "down"])
@pytest.mark.parametrize("replant", [False, True])
def test_health_remains_fresh_during_slow_settle_and_finalization(playback, monkeypatch,
                                                               direction, replant):
    Bench, trace, clock = playback
    bench = Bench({"replant": replant, "adaptive_timing": False})
    released = []
    bench._bus_hot_end = lambda: released.append(clock.now)

    def position_only(q):
        clock.now += .35  # position reads cannot refresh electrical health
        return 5., 0  # exercise the whole arrival wait and optional replant

    def slow_torque_restore(bus, live, torque):
        trace.torques.append(torque)
        clock.now += 1.4  # serial register writes after the mechanical rise
        if trace.stream:
            assert clock.now - trace.health[-1] < 1.6

    bench.drive._max_delta_vs_present = position_only
    monkeypatch.setattr(demos, '_set_torque_limit', slow_torque_restore)
    result = bench.standup(mode='test', force=True, direction=direction, sync_gen=1)
    assert result['ok'], result
    assert trace.torques == ([700, 1000, 1000] if direction == 'up' else [700, 1000])
    assert trace.health == trace.snapshots
    assert max(b - a for a, b in zip(trace.health, trace.health[1:])) < 1.6
    assert released == [trace.health[-1]] == [clock.now]


@pytest.mark.parametrize('when', ['settle', 'finalize'])
def test_failed_terminal_acquisition_cannot_publish_fresh_health_or_success(playback, when):
    Bench, trace, clock = playback
    bench = Bench({'replant': False, 'adaptive_timing': False})
    read_snapshot = bench.drive.bus.read_snapshot
    def fail_after_stream():
        failed = (bool(trace.writes) if when == 'settle'
                  else trace.torques.count(1000) == 2)
        if failed:
            raise OSError('snapshot unavailable')
        return read_snapshot()
    bench.drive.bus.read_snapshot = fail_after_stream
    result = bench.standup(mode='test', force=True, sync_gen=1)
    assert not result['ok'] and 'snapshot unavailable' in result['error']
    assert trace.health == trace.snapshots
    assert trace.torques[-1] == 1000  # read failure does not suppress restoration
    assert bench.drive.armed and bench.drive.mode == 'idle'


def held_entry(bench, index=0):
    """Independent wire goals, including trims, not measured encoder angles."""
    from feetech_bus import robot_pose_to_raw_degrees, raw_degree_to_count
    bench.drive.bus.trims = [0.17578125, -0.087890625, 0.263671875] * 6
    q0 = stand._standup_frames(bench.mode["keyframes"])[index][0]
    raw = robot_pose_to_raw_degrees(q0, bench.drive.bus.trims)
    proof = {"source": "mcu_acknowledged_commands", "revision": 1723,
             "goal_counts": [raw_degree_to_count(j, v) for j, v in enumerate(raw)]}
    bench.drive.bus.acknowledged_hold = lambda: proof
    return q0, proof


def test_continue_held_preserves_goal_seed_despite_encoder_lag(playback, monkeypatch):
    Bench, trace, _ = playback
    bench = Bench({"replant": False, "adaptive_timing": False})
    bench.mode["keyframes"][0]["q_deg"] = [-0.17578125, 11.162109375, 69.873046875] * 6
    q0, proof = held_entry(bench)
    bench.drive._max_delta_vs_present = lambda q: (6.2866, 2)
    # Torque enable can advance provenance without changing any held goal.
    monkeypatch.setattr(demos, "_enable_torque",
                        lambda *a: proof.update(revision=1741))
    result = bench.standup(mode="test", force=True, continue_held=True,
                           torque=1000, sync_gen=1)
    assert result["ok"], result
    assert result["continued_hold_revision"] == 1741
    assert trace.starts == [q0]
    assert trace.guards > 0 and trace.snapshots == trace.health
    assert trace.writes[-1][1] == {"speed": 300, "acc": 40}
    assert trace.torques == [1000, 1000, 1000]


@pytest.mark.parametrize("adaptive_timing", [False, True])
@pytest.mark.parametrize("start_keyframe", [0, 1])
def test_continue_narrow_down_keeps_native_stream_without_mode_copy(
        playback, adaptive_timing, start_keyframe):
    Bench, trace, clock = playback

    def run(continued):
        clock.now = 0.
        for field in ("writes", "stream", "starts", "torques", "snapshots", "health"):
            getattr(trace, field).clear()
        trace.guards = 0
        bench = Bench({"adaptive_timing": adaptive_timing})
        bench.mode["keyframes"] = [
            {"q_deg": [0., hip, hinge] * 6, "s": seconds}
            for hip, hinge, seconds in [(0., 0., .8), (11.89, 93.09, .4),
                                        (20.04, 83.23, .4), (20.87, 82.17, 2.16)]]
        q0, proof = held_entry(bench, -2)
        # The real blocked lower was 5.273deg from its held narrow goal.
        # Pretend it is closer to wide: continuation must use command proof,
        # never re-select the path from measured lag or call a replant.
        bench.drive._max_delta_vs_present = lambda q: (
            5.273 if continued and not trace.stream and q == q0 else 0., 1)
        result = bench.standup(mode="test", direction="down", force=True,
                               continue_held=continued, start_keyframe=start_keyframe,
                               speed=.25, sync_gen=1)
        assert result["ok"], result
        assert trace.starts == [q0]
        assert trace.guards > 0 and trace.health == trace.snapshots
        if continued:
            assert result["continued_hold_revision"] == proof["revision"]
            assert "worst0 5.3deg" in result["timing"]
        return list(trace.stream), list(trace.writes), list(trace.torques)

    ordinary = run(False)
    assert run(True) == ordinary  # exact targets, timestamps and write profiles


@pytest.mark.parametrize("fault", ["wide_goal", "foreign_goal", "stale", "measured",
                                  "bad_revision", "disarmed", "no_narrow_frame"])
def test_continue_narrow_down_refuses_bad_entry_before_any_write(playback, fault):
    Bench, trace, _ = playback
    bench = Bench({})
    _, proof = held_entry(bench, -1 if fault == "wide_goal" else -2)
    if fault == "foreign_goal":
        proof["goal_counts"][17] += 1  # all eighteen counts must agree
    elif fault == "stale":
        bench.drive.bus.acknowledged_hold = lambda: None
    elif fault == "measured":
        proof["source"] = "measured_preload"
    elif fault == "bad_revision":
        proof["revision"] = True
    elif fault == "disarmed":
        bench.drive.armed = False
    bench._drive_active = lambda: pytest.fail("refusal must precede preemption")
    result = bench.standup(mode="test", direction="down", force=True,
                           continue_held=True,
                           start_keyframe=2 if fault == "no_narrow_frame" else 0)
    assert not result["ok"] and "continue_held" in result["error"]
    assert trace.writes == trace.stream == trace.torques == []


@pytest.mark.parametrize("proof_call", [2, 3, 4, 5])
@pytest.mark.parametrize("fault", ["foreign_goal", "stale", "bad_revision"])
def test_continue_narrow_down_rechecks_before_first_goal_write(playback, proof_call, fault):
    Bench, trace, _ = playback
    bench = Bench({})
    _, proof = held_entry(bench, -2)
    calls = 0

    def current_proof():
        nonlocal calls
        calls += 1
        if calls >= proof_call:
            if fault == "stale":
                return None
            if fault == "bad_revision":
                return {**proof, "revision": None}
            return {**proof, "goal_counts": [proof["goal_counts"][0] + 1,
                                             *proof["goal_counts"][1:]]}
        return proof

    bench.drive.bus.acknowledged_hold = current_proof
    result = bench.standup(mode="test", direction="down", force=True,
                           continue_held=True, sync_gen=1)
    assert not result["ok"] and "continue_held" in result["error"]
    assert trace.writes == trace.stream == []
    # Setup may already have happened; a failed proof never restores/increases torque.
    assert trace.torques == ([] if proof_call <= 3 else [700])


def test_encoder_lag_still_aligns_without_explicit_continuation(playback, monkeypatch):
    Bench, trace, _ = playback
    bench = Bench({"replant": False})
    q0, _ = held_entry(bench)
    bench.drive._max_delta_vs_present = lambda q: (6.2866, 2)
    aligned = []
    monkeypatch.setattr(demos, "ease_to_pose",
                        lambda bus, q, **kw: aligned.append(list(q)) or True)
    assert bench.standup(mode="test", force=True, sync_gen=1)["ok"]
    assert aligned == [q0]


@pytest.mark.parametrize("fault", ["wrong_goal", "no_proof", "measured", "disarmed"])
def test_continue_held_refuses_without_independent_matching_hold(playback, fault):
    Bench, trace, _ = playback
    bench = Bench({"replant": False})
    _, proof = held_entry(bench)
    if fault == "wrong_goal":
        proof["goal_counts"][2] += 1
    elif fault == "no_proof":
        bench.drive.bus.acknowledged_hold = lambda: None
    elif fault == "measured":
        proof["source"] = "measured_preload"
    else:
        bench.drive.armed = False
    bench._drive_active = lambda: pytest.fail("refusal must precede preemption")
    result = bench.standup(mode="test", force=True, continue_held=True)
    assert not result["ok"] and "continue_held" in result["error"]
    assert trace.writes == trace.stream == trace.torques == []


def test_continue_held_rechecks_proof_in_worker(playback):
    Bench, trace, _ = playback
    bench = Bench({"replant": False})
    _, proof = held_entry(bench)
    proofs = iter([proof, None])
    bench.drive.bus.acknowledged_hold = lambda: next(proofs)
    result = bench.standup(mode="test", force=True, continue_held=True, sync_gen=1)
    assert not result["ok"] and "continue_held" in result["error"]
    assert trace.writes == trace.stream == trace.torques == []


def test_continue_held_rechecks_after_torque_setup(playback, monkeypatch):
    Bench, trace, _ = playback
    bench = Bench({"replant": False})
    _, proof = held_entry(bench)
    monkeypatch.setattr(demos, "_enable_torque",
                        lambda *a: proof["goal_counts"].__setitem__(
                            2, proof["goal_counts"][2] + 1))
    result = bench.standup(mode="test", force=True, continue_held=True, sync_gen=1)
    assert not result["ok"] and "held goals" in result["error"]
    assert trace.writes == trace.stream == []
    assert trace.torques == [700]  # failed proof cannot increase torque in cleanup


def test_continue_held_lost_before_setup_cannot_change_torque(playback):
    Bench, trace, _ = playback
    bench = Bench({"replant": False})
    _, proof = held_entry(bench)
    proofs = iter([proof, proof, None])
    bench.drive.bus.acknowledged_hold = lambda: next(proofs)
    result = bench.standup(mode="test", force=True, continue_held=True, sync_gen=1)
    assert not result["ok"] and "continue_held" in result["error"]
    assert trace.writes == trace.stream == trace.torques == []


@pytest.mark.parametrize("options", [{"continue_held": "true", "force": True},
                                     {"continue_held": True, "force": False},
                                     {"continue_held": True, "force": True,
                                      "direction": "down"}])
def test_continue_held_is_explicit_and_cannot_acquire_or_rewrite_entry(playback, options):
    Bench, trace, _ = playback
    bench = Bench({})
    held_entry(bench)
    result = bench.standup(mode="test", **options)
    assert not result["ok"] and "continue_held" in result["error"]
    assert trace.writes == trace.stream == trace.torques == []
