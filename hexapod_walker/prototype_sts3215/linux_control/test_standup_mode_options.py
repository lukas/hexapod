"""Mode controls run the real stand worker against a fake bus and clock."""
from threading import Event, RLock
from types import SimpleNamespace

import pytest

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
                            feedback_deg=None, snapshots=[], health=[])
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
