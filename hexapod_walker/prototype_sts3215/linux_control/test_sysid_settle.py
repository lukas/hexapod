"""After a sysid run the runner holds the present pose; the API decides:
belly → limp as before, standing → STEP down then limp, standing but the
step-down failed or the operator aborted → keep holding (never drop it).
2026-09-11: every stand protocol had been ending by limping a standing robot."""
from __future__ import annotations

import threading

import pytest

from bench_api import BenchAPI

STAND = [0.0, 21.0, 82.0] * 6
BELLY = [0.0] * 18
COMPLETION = {"kind": "sit_then_hold", "mode": "step_margin2",
              "speed": 0.25, "torque": 700}


class _Gait:
    def stop(self) -> None:
        pass


class _PoseBus:
    def __init__(self, pose):
        self.pose = list(pose)
        self.calls: list[tuple] = []

    def read_snapshot(self):
        return {"seq": 1, "pos_age_ms": 1, "imu_age_ms": 1, "imu": None,
                "pos_deg": {j: v for j, v in enumerate(self.pose)}}

    def read_position_deg(self, joint: int):
        return self.pose[joint]

    def read_all_feedback(self):
        return {}

    def enable_all_torque(self, on: bool):
        self.calls.append(("enable_all_torque", on))


class _Drive:
    def __init__(self, bus):
        self.bus = bus
        self.dry_run = False
        self.port = "fake"
        self.armed = False
        self.mode = "idle"
        self.status = "test"
        self.gait = _Gait()
        self._lock = threading.RLock()

    def scripted_contract_state(self) -> dict:
        return {"supported": False}

    def _torque_all(self, on: bool) -> None:
        self.bus.enable_all_torque(on)


def _run(monkeypatch, pose, *, runner_result, standup=None, abort=False,
         completion=None, lower_disarms=False):
    import sysid_protocol
    import sysid_runner

    bus = _PoseBus(pose)
    api = BenchAPI(_Drive(bus))
    if completion is not None:
        monkeypatch.setattr(api, "_load_standup", lambda: {
            "modes": {"step_margin2": {"keyframes": [{"q_deg": BELLY, "s": 1.0}]}}})
    monkeypatch.setattr(sysid_protocol, "validate", lambda _p: [])
    monkeypatch.setattr(sysid_protocol, "duration_s", lambda _p: 1.0)

    def runner(*_a, **_k):
        if abort:
            api._demo_abort.set()
        return dict(runner_result)

    monkeypatch.setattr(sysid_runner, "run_sysid_protocol", runner)
    downs: list[dict] = []
    if standup is not None:
        def fake_standup(**kw):
            downs.append(kw)
            if isinstance(standup, Exception):
                raise standup
            api._cal_result = dict(standup)  # Actual inline standup shares this slot.
            if lower_disarms:
                api.drive.armed = False
            return standup
        monkeypatch.setattr(api, "standup", fake_standup)
    protocol = {"name": "t", "segments": []}
    if completion is not None:
        protocol["completion"] = completion
    assert api.sysid_run(protocol)["ok"] is True
    api._demo_thread.join(timeout=3.0)
    assert not api._demo_thread.is_alive()
    return api, bus, downs


def test_belly_pose_still_limps(monkeypatch):
    api, bus, downs = _run(monkeypatch, BELLY, runner_result={"ok": True, "torque_left_on": True},
                           standup={"ok": True})
    assert downs == []
    assert bus.calls == [("enable_all_torque", False)]
    assert api._cal_result["settle"]["standing"] is False
    assert api._cal_result["torque_state"] == "off" and api._activity == "limp"


def test_standing_robot_steps_down_then_limps(monkeypatch):
    api, bus, downs = _run(monkeypatch, STAND, runner_result={"ok": True, "torque_left_on": True},
                           standup={"ok": True})
    assert downs == [{"mode": "step", "direction": "down", "sync_gen": api._demo_gen}]
    assert bus.calls == [("enable_all_torque", False)]
    s = api._cal_result["settle"]
    assert s["standing"] is True and s["lowered"] is True
    assert api._cal_result["torque_state"] == "off"


def test_standing_robot_whose_step_down_fails_keeps_torque(monkeypatch):
    api, bus, downs = _run(monkeypatch, STAND, runner_result={"ok": False, "error": "joint 8 tracking error",
                                                              "torque_left_on": True},
                           standup={"ok": False, "error": "stall"})
    assert len(downs) == 1
    assert bus.calls == []                       # never limped
    assert api._cal_result["torque_state"] == "on"
    assert api._cal_result["limped"] is False
    assert api.drive.armed is True and api._activity == "armed"
    assert "standing" in api.drive.status


def test_default_failed_lower_does_not_hide_behind_successful_probe(monkeypatch):
    api, bus, downs = _run(monkeypatch, STAND,
                           runner_result={"ok": True, "csv": "probe.csv", "torque_left_on": True},
                           standup={"ok": False, "error": "stall"})
    assert len(downs) == 1 and bus.calls == []
    assert api._cal_result["ok"] is False and api._cal_result["error"] == "stall"
    assert api._cal_result["csv"] == "probe.csv"


def test_operator_abort_leaves_a_standing_robot_holding(monkeypatch):
    api, bus, downs = _run(monkeypatch, STAND, runner_result={"ok": False, "aborted": True, "torque_left_on": True},
                           standup={"ok": True}, abort=True)
    assert downs == []
    assert bus.calls == []
    assert api._cal_result["settle"]["route"] == "hold_after_abort"
    assert api._cal_result["torque_state"] == "on"


def test_runner_that_limped_itself_is_left_alone(monkeypatch):
    api, bus, downs = _run(monkeypatch, STAND, runner_result={"ok": True, "torque_left_on": False},
                           standup={"ok": True})
    assert downs == [] and bus.calls == [("enable_all_torque", False)]
    assert "settle" not in api._cal_result


def test_selected_sit_holds_and_preserves_original_probe_result(monkeypatch):
    result = {"ok": True, "mode": "sysid", "torque_left_on": True,
              "csv": "probe.csv", "ticks_done": 350, "ticks_planned": 350}
    api, bus, downs = _run(monkeypatch, STAND, runner_result=result,
                           completion=COMPLETION, standup={"ok": True, "keyframes_done": 17})
    assert downs == [{"mode": "step_margin2", "speed": 0.25, "torque": 700,
                      "direction": "down", "sync_gen": api._demo_gen}]
    assert bus.calls == [] and api.drive.armed is True
    assert api._cal_result.items() >= result.items()
    assert api._cal_result["settle"]["result"] == {"ok": True, "keyframes_done": 17}
    assert api._cal_result["settle"]["lowered"] is True
    assert api._cal_result["torque_state"] == "on" and not api._cal_result["limped"]


@pytest.mark.parametrize("result,event,route", [
    ({"ok": False, "aborted": True}, False, "hold_after_abort"),
    ({"ok": True}, True, "hold_after_abort"),
    ({"ok": False, "error": "tracking error"}, False, "hold_after_failure"),
])
def test_selected_completion_never_lowers_after_failed_or_aborted_probe(monkeypatch, result, event, route):
    api, bus, downs = _run(monkeypatch, STAND,
                           runner_result={**result, "csv": "probe.csv", "torque_left_on": True},
                           completion=COMPLETION, abort=event, standup={"ok": True})
    assert downs == [] and bus.calls == []
    assert api._cal_result["ok"] is False
    assert api._cal_result["csv"] == "probe.csv"
    assert api._cal_result["settle"]["route"] == route
    assert api._cal_result["torque_state"] == "on" and api.drive.armed


@pytest.mark.parametrize("lower", [{"ok": False, "error": "stall"}, RuntimeError("lost lower")])
def test_selected_lower_failure_keeps_hold_and_reports_failure(monkeypatch, lower):
    api, bus, downs = _run(monkeypatch, STAND,
                           runner_result={"ok": True, "error": None, "csv": "probe.csv", "torque_left_on": True},
                           completion=COMPLETION, standup=lower)
    assert len(downs) == 1 and bus.calls == []
    assert api._cal_result["ok"] is False and api._cal_result["error"]
    assert api._cal_result["csv"] == "probe.csv"
    assert api._cal_result["torque_state"] == "on" and api.drive.armed


def test_selected_completion_respects_runner_torque_off(monkeypatch):
    api, bus, downs = _run(monkeypatch, STAND,
                           runner_result={"ok": False, "error": "hard fault", "torque_left_on": False},
                           completion=COMPLETION, standup={"ok": True})
    assert downs == [] and bus.calls == [("enable_all_torque", False)]
    assert api._cal_result["torque_state"] == "off" and not api.drive.armed


def test_selected_completion_respects_lower_torque_off(monkeypatch):
    api, bus, downs = _run(monkeypatch, STAND,
                           runner_result={"ok": True, "torque_left_on": True},
                           completion=COMPLETION, lower_disarms=True,
                           standup={"ok": False, "error": "hard fault"})
    assert len(downs) == 1 and bus.calls == [("enable_all_torque", False)]
    assert api._cal_result["torque_state"] == "off" and not api.drive.armed


@pytest.mark.parametrize("left_on", [False, None, True])
def test_hard_fault_never_selects_sit_or_hold(monkeypatch, left_on):
    fault = {"kind": "over_temperature"}
    api, bus, downs = _run(monkeypatch, STAND,
                           runner_result={"ok": False, "csv": "probe.csv", "hard_fault": fault,
                                          "torque_left_on": left_on, "torque_off_acknowledged": left_on is False},
                           completion=COMPLETION, standup={"ok": True})
    assert downs == [] and bus.calls == [("enable_all_torque", False)]
    assert api._cal_result["hard_fault"] == fault
    assert api._cal_result["csv"] == "probe.csv"
    assert api._cal_result["torque_state"] == "off" and not api.drive.armed


def test_hard_fault_failed_off_retry_is_unverified_never_held(monkeypatch):
    def fail_off(self, on):
        self.calls.append(("enable_all_torque", on))
        raise RuntimeError("off acknowledgement missing")
    monkeypatch.setattr(_PoseBus, "enable_all_torque", fail_off)
    api, bus, downs = _run(monkeypatch, STAND,
                           runner_result={"ok": False, "error": "over_temperature",
                                          "hard_fault": {"kind": "over_temperature"},
                                          "torque_left_on": None, "torque_off_acknowledged": False},
                           completion=COMPLETION, standup={"ok": True})
    assert downs == [] and bus.calls == [("enable_all_torque", False)]
    assert api._cal_result["torque_state"] == "unverified"
    assert api._cal_result["limped"] is False and api._activity == "error"
    assert api._cal_result["error"].startswith("over_temperature; torque disable unverified:")


@pytest.mark.parametrize("completion", [
    None, [], {}, {**COMPLETION, "kind": "limp"}, {**COMPLETION, "force": True},
    {**COMPLETION, "mode": "missing"}, {**COMPLETION, "mode": "plant"},
    *[{**COMPLETION, "speed": value} for value in (True, "0.25", 0.24, 11, float("nan"), float("inf"))],
    *[{**COMPLETION, "torque": value} for value in (True, "700", 700.5, 299, 1001)],
])
def test_invalid_completion_rejected_before_preemption_or_motion(monkeypatch, completion):
    bus = _PoseBus(STAND)
    api = BenchAPI(_Drive(bus))
    monkeypatch.setattr(api, "_load_standup", lambda: {
        "modes": {"step_margin2": {"keyframes": [{"q_deg": BELLY, "s": 1.0}]}}})
    import types
    api._demo_thread = types.SimpleNamespace(is_alive=lambda: True)
    monkeypatch.setattr(api, "_preempt_demo_thread", lambda **kw: pytest.fail("preempted before validation"))
    protocol = {"sysid_protocol": 1, "segments": [{"kind": "step", "joint": 2, "amp_deg": 4}],
                "completion": completion}
    result = api.sysid_run(protocol)
    assert result["ok"] is False and "invalid sysid completion" in result["error"]
    assert bus.calls == [] and not api.drive.armed


def _held_protocol():
    return {'sysid_protocol': 1, 'name': 'held_entry', 'hz': 10,
            'entry': {'kind': 'continue_held'},
            'segments': [{'kind': 'rel_traj', 'active': [2], 't_s': [0., .1],
                          'q_deg': [[0.] * 18, [0.] * 18]}]}


def _held_api(monkeypatch):
    from copy import deepcopy
    from feetech_bus import robot_pose_to_raw_degrees, raw_degree_to_count
    bus = _PoseBus(STAND)
    bus.trims = [0.] * 18
    bus.write_joint = lambda *a, **k: bus.calls.append(('joint', a, k))
    raw = robot_pose_to_raw_degrees(STAND, bus.trims)
    proof = dict(source='mcu_acknowledged_commands', revision=4, goal_deg=list(STAND),
                 goal_counts=[raw_degree_to_count(j, value) for j, value in enumerate(raw)])
    bus.acknowledged_hold = lambda: deepcopy(proof)
    drive = _Drive(bus)
    drive.armed = True
    api = BenchAPI(drive)
    monkeypatch.setattr(api, '_preempt_demo_thread', lambda **k: pytest.fail('held entry preempted a job'))
    return api, bus, proof


@pytest.mark.parametrize('refusal', ['disarmed', 'busy', 'pending', 'mode', 'hot', 'missing',
                                     'foreign', 'malformed', 'counts', 'revision', 'no_force',
                                     'caller_pose', 'belly'])
def test_held_api_refuses_before_claim_or_write(monkeypatch, refusal):
    import sysid_runner
    api, bus, proof = _held_api(monkeypatch)
    protocol = _held_protocol()
    monkeypatch.setattr(sysid_runner, 'run_sysid_protocol', lambda *a, **k: pytest.fail('runner entered'))
    if refusal == 'disarmed': api.drive.armed = False
    elif refusal in ('busy', 'pending'):
        api._demo_thread = threading.Thread(target=lambda: None)
        if refusal == 'busy': monkeypatch.setattr(api._demo_thread, 'is_alive', lambda: True)
    elif refusal == 'mode': api.drive.mode = 'demo'
    elif refusal == 'hot': api._bus_hot = 1
    elif refusal == 'missing': bus.acknowledged_hold = lambda: None
    elif refusal == 'foreign': proof['source'] = 'encoders'
    elif refusal == 'malformed': proof['goal_deg'] = [0.] * 17
    elif refusal == 'counts': proof['goal_counts'][2] += 1
    elif refusal == 'revision': proof['revision'] = None
    elif refusal == 'caller_pose': protocol['entry']['goal_deg'] = list(STAND)
    elif refusal == 'belly':
        from feetech_bus import robot_pose_to_raw_degrees, raw_degree_to_count
        proof['goal_deg'] = list(BELLY)
        proof['goal_counts'] = [raw_degree_to_count(j, v) for j, v in enumerate(
            robot_pose_to_raw_degrees(BELLY, bus.trims))]
    generation, hot = api._demo_gen, api._bus_hot
    result = api.sysid_run(protocol, force=refusal != 'no_force')
    assert not result['ok'], result
    assert not bus.calls and api._demo_gen == generation and api._bus_hot == hot


@pytest.mark.parametrize('handoff', ['early_refusal', 'setup_abort', 'setup_disarm',
                                    'setup_revision', 'setup_generation'])
def test_held_api_rechecks_handoff_and_never_limps_refused_entry(monkeypatch, handoff):
    import sysid_runner
    api, bus, proof = _held_api(monkeypatch)
    # A historical, completed driving command is not an active owner.
    api._drive_cmd = object()

    def runner(*a, held_entry, **k):
        if handoff == 'early_refusal':
            return {'ok': False, 'error': 'telemetry admission failed'}
        try:
            with held_entry() as (_proof, recheck):
                if handoff == 'setup_abort': api._demo_abort.set()
                elif handoff == 'setup_disarm': api.drive.armed = False
                elif handoff == 'setup_revision': proof['revision'] += 1
                elif handoff == 'setup_generation': api._demo_gen += 1
                recheck()
                pytest.fail('changed handoff was accepted')
        except RuntimeError:
            return {'ok': False, 'error': 'entry refused', 'entry_started': False}

    monkeypatch.setattr(sysid_runner, 'run_sysid_protocol', runner)
    assert api.sysid_run(_held_protocol(), force=True)['ok']
    api._demo_thread.join(2.)
    assert not api._demo_thread.is_alive()
    assert not bus.calls and api._bus_hot == 0
    if handoff != 'setup_generation':
        assert not api._cal_result['ok']
        assert api._cal_result['torque_state'] == ('unverified' if handoff == 'setup_disarm' else 'on')
        assert not api._cal_result['limped']


@pytest.mark.parametrize('outcome', ['success', 'abort', 'hard_fault', 'unknown'])
def test_held_api_preserves_selected_completion_and_fault_semantics(monkeypatch, outcome):
    import sysid_runner
    api, bus, proof = _held_api(monkeypatch)
    monkeypatch.setattr(api, '_load_standup', lambda: {'modes': {
        'step_margin2': {'keyframes': [{'q_deg': BELLY, 's': 1.}]}}})
    lowers = []

    def lower(**kwargs):
        lowers.append(kwargs)
        api._cal_result = {'ok': True, 'csv': 'lower.csv'}
        return {'ok': True}

    monkeypatch.setattr(api, 'standup', lower)
    def runner(*a, **k):
        result = dict(ok=outcome == 'success', entry_started=True, torque_left_on=True,
                      csv='original-probe.csv', ticks_done=350)
        if outcome == 'abort': result.update(aborted=True, error='aborted')
        elif outcome == 'hard_fault': result.update(hard_fault={'kind': 'overcurrent'}, torque_left_on=False)
        elif outcome == 'unknown':
            bus.acknowledged_hold = lambda: None
            result.update(ok=True, torque_left_on=None)
        return result
    monkeypatch.setattr(sysid_runner, 'run_sysid_protocol', runner)
    protocol = _held_protocol()
    if outcome != 'unknown': protocol['completion'] = dict(COMPLETION)
    assert api.sysid_run(protocol, force=True)['ok']
    api._demo_thread.join(2.)
    assert not api._demo_thread.is_alive()
    result = api._cal_result
    assert result['csv'] == 'original-probe.csv' and result['ticks_done'] == 350
    if outcome == 'success':
        assert len(lowers) == 1 and not bus.calls
        assert lowers[0]['mode'] == 'step_margin2' and lowers[0]['speed'] == .25
        assert result['ok'] and result['torque_state'] == 'on'
    elif outcome == 'hard_fault':
        assert not lowers and bus.calls == [('enable_all_torque', False)]
    elif outcome == 'unknown':
        assert not result['ok'] and result['torque_state'] == 'unverified'
        assert not lowers and not bus.calls
    else:
        assert not lowers and not bus.calls and result['torque_state'] == 'on'


@pytest.mark.parametrize('replace_owner', [False, True])
def test_held_api_reserves_pending_owner_and_rechecks_before_drive_mutation(monkeypatch, replace_owner):
    api, bus, _ = _held_api(monkeypatch)
    monkeypatch.setattr(threading.Thread, 'start', lambda thread: None)
    monkeypatch.setattr(api.drive.gait, 'stop', lambda: pytest.fail('stale worker changed gait'))
    assert api.sysid_run(_held_protocol(), force=True)['ok']
    pending = api._demo_thread
    assert pending.ident is None
    assert not api.sysid_run(_held_protocol(), force=True)['ok']
    if replace_owner:
        api._demo_gen += 1
    else:
        api._demo_abort.set()
    pending.run()
    assert api.drive.mode == 'idle' and api.drive.armed
    assert api._bus_hot == 0 and not bus.calls


@pytest.mark.parametrize('starts_during_stop', [False, True])
def test_stop_demo_revokes_pending_held_worker_before_start(monkeypatch, starts_during_stop):
    from api.demos import DemosApi
    api, bus, _ = _held_api(monkeypatch)
    monkeypatch.setattr(api, '_preempt_demo_thread', DemosApi._preempt_demo_thread.__get__(api))
    start = threading.Thread.start
    monkeypatch.setattr(threading.Thread, 'start', lambda thread: None)
    monkeypatch.setattr(api.drive.gait, 'stop', lambda: pytest.fail('cancelled worker changed gait'))
    # State rendering is unrelated to cancelling the actual reserved owner.
    monkeypatch.setattr(api, 'robot_state', lambda **k: {'armed': api.drive.armed})
    assert api.sysid_run(_held_protocol(), force=True)['ok']
    pending = api._demo_thread
    if starts_during_stop:
        is_alive = pending.is_alive
        def release_during_liveness_check():
            monkeypatch.setattr(pending, 'is_alive', is_alive)
            start(pending)
            return False  # The pre-start liveness result raced with start().
        monkeypatch.setattr(pending, 'is_alive', release_during_liveness_check)
    stopped = api.stop_demo()
    assert stopped['ok'] and stopped['worker_stopped']
    if starts_during_stop:
        pending.join(2.)
        assert not pending.is_alive()
    else:
        assert api._demo_thread is None
        pending.run()  # Release paused start after the real Stop action returned.
    assert api.drive.mode == 'idle' and api.drive.armed
    assert api._bus_hot == 0 and not bus.calls
