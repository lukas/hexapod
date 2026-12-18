"""Measured walk entry keeps training observations separate from motor holds."""
import json
import time
import threading
from io import BytesIO
from types import SimpleNamespace

import numpy as np
import pytest

import rl_policy as p
import web_drive
from api.rl import RlApi
from hexapod_core.joint_frame import walk_start_pose_degrees
from rl_move.robot_state import RobotState
from rl_move.action_decoder import JointActionDecoder, joint_action_decoder_from_cfg


def _post_walk(monkeypatch, api, body):
    """Exercise the real HTTP adapter without sockets or event-log writes."""
    import command_journal
    import event_log
    monkeypatch.setattr(web_drive, "BENCH", api)
    monkeypatch.setattr(web_drive, "SETUP", None)
    monkeypatch.setattr(event_log, "emit_http", lambda *a, **kw: None)
    monkeypatch.setattr(command_journal, "record", lambda *a, **kw: None)
    handler = web_drive.Handler.__new__(web_drive.Handler)
    raw = json.dumps(body).encode()
    handler.path = "/api/rl/walk"
    handler.command = "POST"
    handler.headers = {"Content-Length": str(len(raw))}
    handler.rfile = BytesIO(raw)
    handler._peer = lambda: "test"
    handler._reject_quarantined_bus = lambda: False
    response = []
    handler._json = lambda code, result: response.append((code, result))
    handler.do_POST()
    return response[0]


@pytest.fixture
def http_api(artifact, monkeypatch):
    path, _, _ = artifact
    api = RlApi()
    api.drive = SimpleNamespace(bus=object(), dry_run=False,
                                _lock=threading.RLock(), mode="idle", armed=True)
    api._lock = threading.RLock()
    api._demo_thread = None
    api._demo_gen = 0
    api._demo_abort = threading.Event()
    for name in ("_bus_hot_begin", "_bus_hot_end", "_set_activity"):
        monkeypatch.setattr(api, name, lambda *a: None, raising=False)
    monkeypatch.setattr(api, "_bus_admission_error", lambda: None, raising=False)
    monkeypatch.setattr(api, "_role_weights", lambda mode: path)
    monkeypatch.setattr(api, "calibrate_state", lambda: {}, raising=False)
    monkeypatch.setattr(p, "preflight", lambda *a, **kw: (True, "", {}))
    calls = []

    def run(_drive, mode, **kwargs):
        calls.append((mode, kwargs))
        return {"ok": True, "held_pose": True, "limped": False}

    class ImmediateThread:
        def __init__(self, *, target, daemon): self.target = target
        def start(self): self.target()
        def is_alive(self): return False

    monkeypatch.setattr(p, "run_policy_move", run)
    monkeypatch.setattr(threading, "Thread", ImmediateThread)
    return api, calls


@pytest.mark.parametrize("flag", [True, False, "absent"])
def test_http_walk_forwards_measured_intent_to_policy_worker(http_api, monkeypatch, flag):
    api, calls = http_api
    body = dict(vx=.08, vy=0., duration_s=3., rot60=False)
    if flag != "absent": body["recover_from_present"] = flag
    code, result = _post_walk(monkeypatch, api, body)
    assert code == 200 and result["ok"]
    assert len(calls) == 1 and calls[0][0] == "walk"
    assert calls[0][1].get("recover_from_present", False) is (flag is True)
    assert calls[0][1]["duration_s"] == 3.
    assert calls[0][1]["rot60"] is False


def test_http_measured_walk_refusal_does_not_fall_back_to_normal_walk(http_api, monkeypatch):
    api, calls = http_api
    code, result = _post_walk(monkeypatch, api, dict(
        vx=.08, vy=0., duration_s=2., rot60=False, recover_from_present=True))
    assert code == 200 and not result["ok"]
    assert "exact evaluated command" in result["error"]
    assert calls == []


@pytest.mark.parametrize("flag", ["true", "false", 1, 0, None])
def test_http_walk_rejects_ambiguous_measured_flag(http_api, monkeypatch, flag):
    api, calls = http_api
    code, result = _post_walk(monkeypatch, api, dict(recover_from_present=flag))
    assert code == 400 and not result["ok"]
    assert "JSON boolean" in result["error"]
    assert calls == []


@pytest.fixture
def artifact(tmp_path, monkeypatch):
    monkeypatch.setenv("HEXAPOD_MODEL_FAMILY", "sts3215")
    entry = {"version": 1, "mode": "walk", "q_anchor_deg": [0, 22, 110] * 6,
             "q_radius_deg": .5, "max_tilt_deg": 8.,
             "command": {"vx": .08, "vy": 0., "duration_s": 3., "rot60": False},
             "policy_contract": {"obs_dim": 75, "training_hz": 50.,
                                 "write_speed": 400, "write_acc": 20,
                                 "max_delta_q_deg": .75},
             "source_policy_sha256": "a" * 64, "evaluation_sha256": "b" * 64}
    entry["initial_hold"] = {"source": "measured_preload",
                             "q_anchor_deg": list(entry["q_anchor_deg"]), "q_radius_deg": .5}
    meta = {"name": "mechanics fixture", "architecture": "mlp", "obs_dim": 75,
            "act_dim": 18, "training_hz": 50., "control_hz": 50.,
            "bus_write_speed": 400, "bus_write_acc": 20, "phase_hz": 1.,
            "walk_speed_min_m_s": .08, "walk_speed_max_m_s": .12,
            "joint_frame": p.FRAME_ROBOT_ABS, "joint_contract": p.JOINT_CONTRACT,
            "safety": {"max_delta_q_deg": .75}, "measured_walk_entry": entry}
    meta["action_decoder"] = joint_action_decoder_from_cfg({})
    entry["policy_contract"]["action_decoder"] = meta["action_decoder"]
    path = tmp_path / "evaluated.json"
    path.write_text(json.dumps({"meta": meta}))
    return path, meta, entry


def state(entry, seq):
    q = np.radians(entry["q_anchor_deg"])
    return RobotState(timestamp=time.monotonic(), joint_position=q,
        joint_velocity=np.zeros(18), commanded_position=q.copy(),
        imu_roll=0., imu_pitch=0., imu_yaw=0., imu_gyro=np.zeros(3), imu_accel=np.array([0., 0., 1.]),
        servo_current=np.full(18, .1), servo_load=np.full(18, 5.),
        servo_temperature=np.full(18, 30.), bus_ok=True, imu_ok=True,
        timing={"snapshot_seq": seq, "feedback_sample_seq": seq,
                "feedback_sample_fresh": True, "pos_age_ms": 1., "imu_age_ms": 1.,
                "full_feedback_complete": True, "full_feedback_count": 18,
                "full_feedback_ids": list(range(18)), "full_feedback": True,
                "feedback_complete": True, "feedback_valid_count": 18,
                "feedback_valid_ids": list(range(18)), "feedback_missing_ids": []})


def test_contract_and_normal_preflight(artifact, monkeypatch):
    path, _, entry = artifact
    assert p.measured_walk_entry(path) == entry
    q = np.array(entry["q_anchor_deg"], dtype=float)
    monkeypatch.setattr(p, "_read_q_deg", lambda _bus: (q, ""))
    bus = SimpleNamespace(read_imu=lambda **kw: {"ax_g": 0., "ay_g": 0., "az_g": 1.})
    assert p.preflight(bus, "walk")[2]["start_pose"] == "sim_walk_start"
    assert p.preflight(bus, "walk", walk_entry=entry)[0]
    q[2] += .51
    assert p.preflight(bus, "walk")[0]
    assert not p.preflight(bus, "walk", walk_entry=entry)[0]
    assert not p.preflight(bus, "walk", walk_entry=entry, allow_step_stand=True)[0]


@pytest.mark.parametrize("vx", [-.08, -.02, .02, .08])
def test_v2_admits_exact_bounded_signed_command(artifact, vx):
    path, meta, entry = artifact
    entry["version"] = 2
    entry["command"]["vx"] = vx
    path.write_text(json.dumps({"meta": meta}))
    assert p.measured_walk_entry(path) == entry
    assert meta["walk_speed_min_m_s"] == .08  # source training band is unchanged


@pytest.mark.parametrize("change", [
    {"vx": 0.}, {"vx": -.080001}, {"vx": .080001},
    {"vx": float("nan")}, {"vx": float("inf")}, {"vx": -float("inf")},
    {"vy": .001}, {"duration_s": 2.99}, {"duration_s": 3.01},
    {"rot60": True}, {"rot60": 0},
])
def test_v2_refuses_unevaluated_command_domain(artifact, change):
    path, meta, entry = artifact
    entry["version"] = 2
    entry["command"].update({"vx": -.02, **change})
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError, match="evaluated signed"):
        p.measured_walk_entry(path)


def test_v1_forward_and_rotation_metadata_contract_is_unchanged(artifact):
    path, meta, entry = artifact
    entry["command"]["rot60"] = True
    path.write_text(json.dumps({"meta": meta}))
    assert p.measured_walk_entry(path) == entry
    entry["command"]["vx"] = -.02
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError, match="evaluated forward"):
        p.measured_walk_entry(path)


@pytest.mark.parametrize("version", [0, 3, "2", None])
def test_unknown_entry_version_is_not_an_opt_in(artifact, version):
    path, meta, entry = artifact
    entry["version"] = version
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError, match="evaluated measured_walk_entry"):
        p.measured_walk_entry(path)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("field,value", [("q_radius_deg", .51), ("max_tilt_deg", 9.),
    ("q_anchor_deg", [0, -6, 100] * 6), ("evaluation_sha256", "missing")])
def test_metadata_cannot_expand_entry(artifact, field, value, version):
    path, meta, entry = artifact
    entry["version"] = version
    entry[field] = value
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_walk_entry(path)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("field,value", [("bus_write_speed", 4096), ("bus_write_acc", 1000),
    ("control_hz", 100), ("architecture", "gru"), ("obs_dim", 93),
    ("training_hz", 0), ("safety_max_delta_q_deg", -1)])
def test_unmatched_or_clamped_motor_contract_refused(artifact, field, value, version):
    path, meta, entry = artifact
    entry["version"] = version
    meta[field] = value
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError):
        p.measured_walk_entry(path)


@pytest.mark.parametrize("version", [1, 2])
def test_entry_is_bound_to_the_evaluated_action_decoder(artifact, version):
    path, meta, entry = artifact
    entry["version"] = version
    meta["action_decoder"] = joint_action_decoder_from_cfg({"goal": {
        "joint_action_bias_hip_deg": 40., "joint_action_bias_knee_deg": 35.}})
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError, match="evaluated policy/motor contract"):
        p.measured_walk_entry(path)


@pytest.mark.parametrize("version", [1, 2])
def test_walk_artifact_cannot_omit_initial_hold_evaluation(artifact, version):
    path, meta, entry = artifact
    entry["version"] = version
    del entry["initial_hold"]
    path.write_text(json.dumps({"meta": meta}))
    with pytest.raises(ValueError, match="initial_hold"):
        p.measured_walk_entry(path)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("change", ["duplicate", "cached", "old", "missing_imu", "nan_tilt",
                                    "tilt", "gyro", "missing_joint", "hot", "drift", "envelope"])
def test_warmup_refuses_stale_unhealthy_or_moved_pose(artifact, change, version):
    _, meta, entry = artifact
    entry["version"] = version
    safety = p.SafetyLayer(p.load_config())
    p._apply_policy_envelope(safety, SimpleNamespace(meta=meta), host="hexapod2")
    previous, sampled = state(entry, 1), state(entry, 2)
    assert not p._measured_walk_sample_error(sampled, previous, entry, safety)
    if change == "duplicate": sampled.timing["snapshot_seq"] = 1
    elif change == "cached": sampled.timing["feedback_sample_fresh"] = False
    elif change == "old": sampled.timing["pos_age_ms"] = 2000.
    elif change == "missing_imu": sampled.imu_ok = False
    elif change == "nan_tilt": sampled.imu_pitch = float("nan")
    elif change == "tilt": sampled.imu_pitch = np.radians(8.01)
    elif change == "gyro": sampled.imu_gyro[1] = np.radians(30.01)
    elif change == "missing_joint": sampled.timing.update(feedback_complete=False,
        full_feedback_complete=False, feedback_valid_count=17, full_feedback_count=17)
    elif change == "hot": sampled.servo_temperature[2] = 100.
    elif change == "drift": sampled.joint_position[2] += np.radians(.51)
    elif change == "envelope": sampled.joint_position[1:3] = np.radians([-52., 100.])
    assert p._measured_walk_sample_error(sampled, previous, entry, safety)


def test_command_is_bounded_and_explicit(artifact):
    _, _, entry = artifact
    command = {**entry["command"], "turn": None}
    assert not p._measured_walk_command_error(entry, **command)
    for change in ({"duration_s": 4.}, {"vx": .12}, {"rot60": True},
                   {"turn": "left"}, {"allow_step_stand": True}):
        assert p._measured_walk_command_error(entry, **{**command, **change})


def test_api_rejects_wrong_command_before_preempting_existing_drive(artifact, monkeypatch):
    path, _, _ = artifact
    api = RlApi()
    api.drive = SimpleNamespace(bus=object(), dry_run=False)
    api._demo_thread = SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr(api, "_bus_admission_error", lambda: None, raising=False)
    monkeypatch.setattr(api, "_role_weights", lambda mode: path)
    def forbidden(*args, **kwargs): raise AssertionError("invalid request touched active job")
    monkeypatch.setattr(api, "_preempt_demo_thread", forbidden, raising=False)
    monkeypatch.setattr(p, "preflight", forbidden)
    result = api.rl_policy_move(mode="walk", recover_from_present=True,
                               vx=.08, vy=.06, duration_s=3., rot60=False)
    assert not result["ok"] and "exact evaluated command" in result["error"]


@pytest.mark.parametrize("version,recover,request_vx,clamp_expected,preflight_expected", [
    (1, True, .02, True, False),  # v1's trained-band resolution still refuses .02
    (2, False, .02, True, True),  # metadata alone cannot opt in
    (2, True, .03, False, False),  # v2 must match before bypassing the clamp
])
def test_only_exact_opted_in_v2_can_skip_trained_speed_clamp(
        artifact, monkeypatch, version, recover, request_vx,
        clamp_expected, preflight_expected):
    path, meta, entry = artifact
    entry["version"] = version
    entry["command"]["vx"] = .02
    path.write_text(json.dumps({"meta": meta}))
    monkeypatch.setattr(p, "NumpyPolicy", lambda path: SimpleNamespace(meta=meta))
    debug = SimpleNamespace(event=lambda *a, **kw: None,
                            attach=lambda r: None, close=lambda r: None)
    monkeypatch.setattr(p, "_RunDebug", lambda *a: debug)
    clamped, preflights = [], []
    original_clamp = p._drive_clamp_translation
    def clamp(*args):
        result = original_clamp(*args)
        clamped.append(result)
        return result
    monkeypatch.setattr(p, "_drive_clamp_translation", clamp)
    def preflight(*a, **kw):
        preflights.append(True)
        return False, "no-I/O sentinel", {}
    monkeypatch.setattr(p, "preflight", preflight)
    result = p._run_policy_move_impl(SimpleNamespace(bus=object(), dry_run=False),
        "walk", weights_path=path, recover_from_present=recover,
        vx=request_vx, vy=0., duration_s=3., rot60=False)
    assert not result["ok"]
    assert bool(clamped) is clamp_expected
    assert bool(preflights) is preflight_expected
    if clamp_expected:
        assert clamped == [(.08, 0.)]
    else:
        assert "exact evaluated command" in result["error"]


@pytest.mark.parametrize("version,vx", [(1, .08), (2, .02), (2, -.02)])
@pytest.mark.parametrize("drift", [False, True])
@pytest.mark.parametrize("loaded", [None, "mcu_acknowledged_commands", "servo_register_readback"])
def test_runner_holds_actual_pose_and_preserves_canonical_observations(artifact, monkeypatch, drift, loaded, version, vx):
    path, meta, entry = artifact
    entry["version"] = version
    entry["command"]["vx"] = vx
    writes, streams, nominals, resolved_commands = [], [], [], []
    initial = state(entry, 1)
    initial_target = initial.joint_position.copy()
    if loaded:
        initial_target += np.radians(2.)
        proof = {"source": loaded, "revision": 4,
                 "goal_deg": np.degrees(initial_target).tolist(), "goal_counts": [2100] * 18}
        initial.timing["arm_hold"] = proof
        entry["initial_hold"] = {"source": proof["source"],
                                 "q_anchor_deg": proof["goal_deg"], "q_radius_deg": .5}
    path.write_text(json.dumps({"meta": meta}))
    class Estimator:
        seq = 1
        def set_commanded(self, q): pass
        def reset_episode_filters(self): pass
        def update(self, want_full_feedback=False):
            self.seq += 1
            s = state(entry, self.seq)
            if drift and self.seq == 4: s.joint_position[2] += np.radians(1.)
            return s
    est = Estimator()
    policy = SimpleNamespace(meta=meta, act=lambda obs: np.zeros(18),
                             action_decoder=JointActionDecoder.from_meta(meta))
    bus = SimpleNamespace(write_all=lambda q, **kw: writes.append(np.array(q)))
    if loaded:
        bus.acknowledged_hold = lambda: dict(proof)
    drive = SimpleNamespace(bus=bus, dry_run=False)
    debug = SimpleNamespace(name="fixture.jsonl", event=lambda *a, **kw: None,
                            attach=lambda r: None, close=lambda r: None)
    log = SimpleNamespace(tick=lambda *a, **kw: None, close=lambda r: "fixture.csv")
    monkeypatch.setattr(p, "NumpyPolicy", lambda path: policy)
    monkeypatch.setattr(p, "RobotStateEstimator", lambda *a: est)
    monkeypatch.setattr(p, "_RunDebug", lambda mode, detail:
                        resolved_commands.append(detail["command"]) or debug)
    monkeypatch.setattr(p, "_EpisodeLog", lambda *a, **kw: log)
    monkeypatch.setattr(p, "preflight", lambda *a, **kw: (True, "", {"start_pose": "evaluated_measured_walk"}))
    monkeypatch.setattr(p, "_probe_async_transport", lambda bus: {"async_capable": True})
    monkeypatch.setattr(p, "_arm_present_pose", lambda *a, **kw: initial)
    def forbidden(*a, **kw): raise AssertionError("scripted start must not run")
    monkeypatch.setattr(p, "_refresh_verified_start_pose", forbidden)
    monkeypatch.setattr(p, "tripod_replant", forbidden)
    original_obs = p.build_obs
    def obs(cfg, s, q_nom, *a, **kw):
        nominals.append(q_nom.copy())
        return original_obs(cfg, s, q_nom, *a, **kw)
    monkeypatch.setattr(p, "build_obs", obs)
    def stream(bus, est, q_from, q_to, **kw):
        streams.append((q_from.copy(), q_to.copy()))
        return (state(entry, 6), kw["t_next"], 0, "aborted", 0, 0, {})
    monkeypatch.setattr(p, "_stream_target", stream)
    monkeypatch.setattr(p.time, "sleep", lambda seconds: None)
    result = p._run_policy_move_impl(drive, "walk", weights_path=path,
        recover_from_present=True, vx=vx, vy=0., duration_s=3., rot60=False)
    assert resolved_commands[0]["vx"] == vx
    assert meta["walk_speed_min_m_s"] == .08
    assert result["held_pose"]
    if loaded:
        assert writes == []
    else:
        assert np.allclose(writes, [entry["q_anchor_deg"]])
    if drift:
        assert not streams and not nominals
        assert "drifted" in result["error"]
    else:
        assert np.allclose(nominals[0], np.radians(walk_start_pose_degrees()))
        assert np.allclose(streams[0][0], initial_target)
        assert np.max(np.abs(streams[0][1] - streams[0][0])) <= np.radians(.75) + 1e-12
