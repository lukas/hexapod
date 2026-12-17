"""Pose software failures retain command provenance without torque writes."""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

import inplace_demos
from api.core import CoreApi
from async_bus_guard import quarantine_bus, clear_bus_quarantine


class _Bus:
    def __init__(self):
        self.calls = []
        self.hold = {"source": "mcu_acknowledged_commands", "revision": 1,
                     "goal_deg": [0.0, 9.0, 79.0] * 6}
        self.hold_reads = 0

    def acknowledged_hold(self):
        self.hold_reads += 1
        return self.hold

    def target(self, goal):
        self.calls.append(("target", tuple(goal)))
        self.hold = {"source": "mcu_acknowledged_commands", "revision": 2,
                     "goal_deg": list(goal)}

    def enable_all_torque(self, on):
        self.calls.append(("torque", on))
        if not on:
            self.hold = None


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEXAPOD_MODEL_FAMILY", "hexapod2")
    bus = _Bus()
    drive = SimpleNamespace(
        bus=bus, dry_run=False, armed=True, mode="idle", status="ready",
        _lock=threading.RLock(), gait=SimpleNamespace(stop=lambda: None),
        _torque_all=bus.enable_all_torque)
    api = CoreApi(drive)
    monkeypatch.setattr(api, "_delta_vs_present", lambda _q: (1.0, 1),
                        raising=False)
    monkeypatch.setattr(api, "robot_state", lambda: {"armed": drive.armed})
    monkeypatch.setattr(inplace_demos, "_live_robot_ids", lambda _b: set(range(1, 19)))
    monkeypatch.setattr(inplace_demos, "_set_torque_limit", lambda *_a: None)
    monkeypatch.setattr(inplace_demos, "_enable_torque", lambda *_a: None)
    monkeypatch.setattr(inplace_demos, "_limp_all",
                        lambda b, _live: b.enable_all_torque(False))
    return api, drive, bus, [0.0, 10.0, 80.0] * 6


def _fail(*_a, **_kw):
    raise ValueError("software failure")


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
        assert bus.hold_reads == 0 and bus.calls == []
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


def test_failure_before_bus_hot_does_not_release_another_owner(rig, monkeypatch):
    api, drive, bus, goal = rig
    api._bus_hot = 2
    monkeypatch.setattr(drive.gait, "stop", _fail)
    result = api.command_pose(goal)
    assert result["ok"] is False and api._bus_hot == 2
    assert drive.armed is True and bus.calls == []
