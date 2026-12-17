"""Off-robot checks for gait-survey soft versus hard safety handling."""
from __future__ import annotations

from types import SimpleNamespace
import sys
import time

import cv2
import numpy as np
import pytest

from rl_move.scripts import run_scripted_gait_suite as survey
from rl_move.scripts.analyze_apriltag_gait_motion import (
    _body_yaw_deg, _reference_axis,
)
from rl_move.scripts.analyze_scripted_gait_comparison import _motion_groups
from rl_move.scripts.analyze_scripted_gait_comparison import (
    _trusted_hardware_tilt,
)


class _Recorder:
    def assert_live(self) -> None:
        pass


def _args() -> SimpleNamespace:
    return SimpleNamespace(
        robot_url="http://unused.invalid",
        temp_trip_c=55.0,
        temp_trip_samples=3,
        temp_clear_samples=3,
        thermal_cooldown_timeout_s=2.0,
        thermal_cooldown_poll_s=0.0,
        voltage_trip_v=9.5,
        current_hard_a=3.0,
        current_sustained_a=2.4,
        tilt_trip_deg=22.0,
        tilt_trip_samples=3,
        soft_recovery=True,
        current_pause_a=1.8,
        tilt_pause_deg=14.0,
        temp_pause_c=50.0,
        voltage_pause_v=10.5,
        center_target_floor_m=None,
    )


def _feedback(*, current: float = 0.2, temp: float = 30.0,
              voltage: float = 12.0, roll: float = 0.0,
              pitch: float = 0.0, gyro: tuple[float, float, float] = (0, 0, 0),
              stamp: float | None = None) -> dict:
    return {
        "ok": True,
        "t_unix": time.time() if stamp is None else stamp,
        "live": 18,
        "roll_deg": roll,
        "pitch_deg": pitch,
        "gyro_dps": list(gyro),
        "joints": [
            {
                "deg": 0.0,
                "cur_a": current,
                "temp_c": temp,
                "load_pct": 0.0,
                "volt": voltage,
            }
            for _ in range(18)
        ],
    }


def test_raw_video_cadence_uses_wall_clock_not_capture_rate():
    next_t = 10.0
    emitted = []
    # Model one second of a camera that ignores the 30 fps request and
    # produces at 120 fps.  The MP4 must still contain 31 presentation frames
    # including t=0, not 121 sensor frames played back at quarter speed.
    for index in range(121):
        due, next_t = survey._due_video_frame_times(
            next_t, 10.0 + index / 120.0, 30.0,
        )
        emitted.extend(due)
    assert len(emitted) == 31
    assert emitted[0] == pytest.approx(10.0)
    assert emitted[-1] == pytest.approx(11.0)


def test_raw_video_cadence_repeats_slots_after_capture_stall():
    due, next_t = survey._due_video_frame_times(5.0, 5.101, 30.0)
    assert due == pytest.approx([5.0, 5.0 + 1 / 30, 5.0 + 2 / 30,
                                5.1])
    assert next_t == pytest.approx(5.0 + 4 / 30)


def test_pretrip_current_pauses_only_after_confirmation(tmp_path, monkeypatch):
    monkeypatch.setattr(survey, "_request", lambda *_args, **_kwargs: _feedback(
        current=1.9
    ))
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        suite.sample_feedback()
        suite.sample_feedback()
        with pytest.raises(survey.SoftSafetyPause, match="pre-trip current"):
            suite.sample_feedback()
    finally:
        suite.close()


def test_hard_current_never_enters_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(survey, "_request", lambda *_args, **_kwargs: _feedback(
        current=3.1
    ))
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        suite.sample_feedback()
        suite.sample_feedback()
        with pytest.raises(survey.HardSafetyTrip, match="hard trip"):
            suite.sample_feedback()
    finally:
        suite.close()


def test_temperature_trip_requires_three_same_joint_samples(
        tmp_path, monkeypatch):
    monkeypatch.setattr(
        survey, "_request", lambda *_args, **_kwargs: _feedback(temp=83.0)
    )
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        suite.sample_feedback()
        suite.sample_feedback()
        with pytest.raises(
            survey.ThermalSafetyTrip, match="3 consecutive samples"
        ):
            suite.sample_feedback()
    finally:
        suite.close()


@pytest.mark.parametrize("fault,match", [
    ({"voltage": 9.0}, "voltage"),
    ({"voltage": 0.0}, "voltage"),
    ({"current": 2.5}, "current"),
    ({"temp": 80.0}, "temperature"),
])
def test_fault_confirmation_ignores_cached_samples_and_resets_on_clear(
        tmp_path, monkeypatch, fault, match):
    now = time.time()
    stamps = [now - .6, now - .6, now - .5, now - .4,
              now - .3, now - .2, now - .1]
    samples = [_feedback(stamp=stamp, **({} if i == 3 else fault))
               for i, stamp in enumerate(stamps)]
    replies = iter(samples)
    monkeypatch.setattr(survey, "_request", lambda *_a, **_k: next(replies))
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        for _ in range(6):
            suite.sample_feedback(allow_soft_pause=False)
        with pytest.raises(survey.HardSafetyTrip, match=match):
            suite.sample_feedback(allow_soft_pause=False)
    finally:
        suite.close()


def test_one_persistently_missing_servo_requires_three_fresh_samples(
        tmp_path, monkeypatch):
    def feedback(*_a, **_k):
        row = _feedback()
        row["live"] = 17
        row["joints"][4] = None
        return row
    monkeypatch.setattr(survey, "_request", feedback)
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        suite.sample_feedback()
        suite.sample_feedback()
        with pytest.raises(survey.HardSafetyTrip, match="17/18"):
            suite.sample_feedback()
    finally:
        suite.close()


@pytest.mark.parametrize("timestamp", [None, float("nan"), -100.0])
def test_invalid_feedback_timestamp_becomes_observability_fault(
        tmp_path, monkeypatch, timestamp):
    sample = _feedback()
    sample["t_unix"] = timestamp
    monkeypatch.setattr(survey, "_request", lambda *_a, **_k: sample)
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        assert suite.sample_feedback() == {}
        assert suite.sample_feedback() == {}
        with pytest.raises(survey.HardSafetyTrip, match="telemetry failures"):
            suite.sample_feedback()
    finally:
        suite.close()


@pytest.mark.parametrize("fault", ["busy_cache", "age", "missing_attitude"])
def test_regenerated_response_time_cannot_reset_observability_failures(
        tmp_path, monkeypatch, fault):
    now = time.time()
    replies = []
    for index in range(3):
        sample = _feedback(stamp=now - 0.3 + index * 0.1)
        if fault == "busy_cache":
            sample.update(cached=True, busy=True, age_s=2 + 5 * index)
            sample.pop("roll_deg")
            sample.pop("pitch_deg")
        elif fault == "age":
            sample["age_s"] = 2.1 + index
        else:
            sample.pop("pitch_deg")
        replies.append(sample)
    reply_iter = iter(replies)
    monkeypatch.setattr(survey, "_request", lambda *_a, **_k: next(reply_iter))
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        assert suite.sample_feedback() == {}
        assert suite.feedback_failures == 1
        assert suite.sample_feedback() == {}
        assert suite.feedback_failures == 2
        with pytest.raises(survey.HardSafetyTrip, match="telemetry failures"):
            suite.sample_feedback()
        assert suite.feedback_failures == 3
        assert suite.last_feedback_timestamp is None
    finally:
        suite.close()


def test_health_check_ignores_one_fresh_missing_servo_scan(
        tmp_path, monkeypatch):
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    states = iter([
        {
            "armed": True,
            "demo": {"running": False},
            "servo": {"live": 17, "missing": [1], "ts": 1.0,
                      "tripped": [], "max_temp_c": 30.0},
        },
        {
            "armed": True,
            "demo": {"running": False},
            "servo": {"live": 18, "missing": [], "ts": 2.0,
                      "tripped": [], "max_temp_c": 30.0},
        },
    ])
    monkeypatch.setattr(suite, "robot_state", lambda: next(states))
    try:
        suite.assert_robot_health(require_armed=True)
    finally:
        suite.close()


def test_health_check_requires_three_fresh_missing_servo_scans(
        tmp_path, monkeypatch):
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    states = iter([
        {
            "armed": True,
            "demo": {"running": False},
            "servo": {"live": 17, "missing": [1], "ts": float(index),
                      "tripped": [], "max_temp_c": 30.0},
        }
        for index in range(3)
    ])
    monkeypatch.setattr(suite, "robot_state", lambda: next(states))
    try:
        with pytest.raises(RuntimeError, match="three fresh scans"):
            suite.assert_robot_health(require_armed=True)
    finally:
        suite.close()


def test_nonhard_stationary_failure_preserves_armed_pose(
        tmp_path, monkeypatch):
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    monkeypatch.setattr(suite, "robot_state", lambda: {
        "armed": True, "mode": "idle", "activity": "armed",
        "demo": {"running": False},
    })
    monkeypatch.setattr(
        suite, "emergency_stop",
        lambda _reason: pytest.fail("stationary pause must not limp"),
    )
    try:
        suite.pause_without_posture_change("camera unavailable")
    finally:
        suite.close()


def test_nonhard_walking_failure_uses_phase_aware_stop(
        tmp_path, monkeypatch):
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    monkeypatch.setattr(suite, "robot_state", lambda: {
        "armed": True, "mode": "walk", "activity": "walking",
        "demo": {"running": False},
    })
    stopped = []
    monkeypatch.setattr(suite, "stop_walk", lambda label: stopped.append(label))
    monkeypatch.setattr(
        suite, "emergency_stop",
        lambda _reason: pytest.fail("successful gait stop must not limp"),
    )
    try:
        suite.pause_without_posture_change("camera unavailable")
        assert stopped == ["failure pause"]
    finally:
        suite.close()


@pytest.mark.parametrize("current", [0.2, 3.1])
def test_neutral_stop_survives_camera_failure_and_interrupt_but_keeps_guards(
        tmp_path, monkeypatch, current):
    clock = [1000.0]
    monkeypatch.setattr(survey.time, "time", lambda: clock[0])
    monkeypatch.setattr(survey.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(survey.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    commands = []
    def request(_base, path, **kw):
        if path == "/cmd":
            commands.append(kw["text_body"])
            return "gaitstop_s=0.5" if commands[-1] == "GAITSTOP" else "J"
        assert path == "/api/feedback"
        return _feedback(current=current)
    monkeypatch.setattr(survey, "_request", request)
    recorder = SimpleNamespace(assert_live=lambda: pytest.fail("failed camera must not prevent the controlled stop"))
    suite = survey.Suite(_args(), tmp_path, recorder)
    suite.stop_requested = True
    try:
        if current > 3.0:
            with pytest.raises(survey.HardSafetyTrip, match="hard trip"):
                suite.stop_walk("test")
            assert commands == ["GAITSTOP"]
        else:
            suite.stop_walk("test")
            assert commands == ["GAITSTOP", "J 0 0 0"]
    finally:
        suite.close()


@pytest.mark.parametrize("ready", [False, True])
def test_suite_requires_current_walk_ready_and_finishes_holding(
        tmp_path, monkeypatch, ready):
    args = _args()
    args.gaits = [9]
    args.center_gait = 11
    args.center_only = args.return_to_camera_center = args.adaptive_centering = False
    args.headings_deg = [0.0]
    args.speed_mm_s = 20.0
    commands, requests, directions = [], [], []
    def request(_base, path, **kw):
        requests.append((path, kw))
        assert path == "/api/rl/preflight?mode=walk"
        assert "json_body" not in kw
        return {"ok": ready}
    monkeypatch.setattr(survey, "_request", request)
    suite = survey.Suite(args, tmp_path, _Recorder())
    monkeypatch.setattr(suite, "assert_robot_health", lambda **kw: None)
    monkeypatch.setattr(suite, "sample_feedback", lambda: {})
    monkeypatch.setattr(suite, "wait_guarded", lambda *_a: None)
    monkeypatch.setattr(suite, "command", lambda line: commands.append(line) or "selected")
    monkeypatch.setattr(suite, "run_direction", lambda *args: directions.append(args))
    try:
        if ready:
            suite.run()
            assert suite.completed and suite.phase == "hold"
            assert commands == ["GAIT 9"]
            assert directions == [(9, "heading_000", 20.0, 0.0)]
        else:
            with pytest.raises(RuntimeError, match="establish a verified stance separately"):
                suite.run()
            assert not suite.motion_started
            assert commands == directions == []
        assert len(requests) == 1
    finally:
        suite.close()


def test_walk_readiness_cannot_exceed_shared_preflight_budget(tmp_path, monkeypatch):
    args = _args()
    args.gaits = [1]
    args.center_gait = 11
    clock = [1000.0]
    monkeypatch.setattr(survey.time, "monotonic", lambda: clock[0])
    suite = survey.Suite(args, tmp_path, _Recorder())
    initial = {"armed": True, "servo": {"live": 18}, "demo": {"running": False}}

    def request(_base, path, **kwargs):
        assert path == "/api/rl/preflight?mode=walk"
        assert kwargs["timeout"] == 0.5
        clock[0] += 0.6
        return {"ok": True}

    monkeypatch.setattr(survey, "_request", request)
    try:
        with pytest.raises(RuntimeError, match="10-second budget"):
            suite.run(initial_state=initial, preflight_deadline=1000.5)
        assert not suite.motion_started
    finally:
        suite.close()


def test_http_recorder_failure_never_opens_camera_or_moves_robot(tmp_path, monkeypatch):
    class FailedRemoteRecorder:
        frames = 0
        error = "missing capture timestamp"
        def __init__(self, _output, _timestamps, url):
            assert url == "http://camera/frame.jpg"
        def start(self):
            raise RuntimeError(self.error)
        def stop(self):
            pass
    monkeypatch.setattr(survey, "HttpFrameRecorder", FailedRemoteRecorder)
    monkeypatch.setattr(survey, "RawRecorder", lambda *_a: pytest.fail("must not fall back to a device"))
    monkeypatch.setattr(survey, "_request", lambda *_a, **_k: pytest.fail("camera failed before robot admission"))
    monkeypatch.setattr(survey.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(sys, "argv", ["suite", "--output-dir", str(tmp_path),
        "--vision-frame-url", "http://camera/frame.jpg"])
    assert survey.main() == 1


def test_soft_warning_retries_twice_without_posture_transition(
        tmp_path, monkeypatch):
    args = _args()
    args.max_recoveries = 2
    args.recovery_pause_s = 0.0
    args.recovery_clear_timeout_s = 1.0
    args.gait1_alpha = 0.75
    suite = survey.Suite(args, tmp_path, _Recorder())
    stopped = []
    commands = []
    clear = {
        "max_current_a": 0.2,
        "tilt_deg": 1.0,
        "max_temp_c": 30.0,
        "min_voltage_v": 12.0,
    }
    monkeypatch.setattr(survey.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        suite, "stop_walk", lambda label: stopped.append(label)
    )
    monkeypatch.setattr(suite, "sample_feedback", lambda **_kwargs: clear)
    monkeypatch.setattr(
        suite, "assert_robot_health", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        suite, "command",
        lambda line: commands.append(line) or "gait selected",
    )
    try:
        suite.recover_and_retry("pre-trip warning", 9)
        suite.recover_and_retry("pre-trip warning", 9)
        with pytest.raises(RuntimeError, match=r"limit reached \(2\)"):
            suite.recover_and_retry("pre-trip warning", 9)
        assert stopped == ["soft recovery", "soft recovery"]
        assert commands == ["GAIT 9", "GAIT 9"]
    finally:
        suite.close()


def test_tilt_trip_requires_three_valid_samples(tmp_path, monkeypatch):
    monkeypatch.setattr(
        survey, "_request", lambda *_args, **_kwargs: _feedback(roll=30.0)
    )
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        suite.sample_feedback(allow_soft_pause=False)
        suite.sample_feedback(allow_soft_pause=False)
        with pytest.raises(
            survey.HardSafetyTrip, match="3 valid samples"
        ):
            suite.sample_feedback(allow_soft_pause=False)
    finally:
        suite.close()


def test_impossible_180_tilt_jump_with_quiet_gyro_is_ignored(
        tmp_path, monkeypatch):
    samples = iter([
        _feedback(roll=0.6, pitch=1.6),
        _feedback(roll=-179.87, pitch=20.11, gyro=(-2.24, -0.73, -1.07)),
        _feedback(roll=-179.87, pitch=20.11, gyro=(-2.24, -0.73, -1.07)),
        _feedback(roll=-179.87, pitch=20.11, gyro=(-2.24, -0.73, -1.07)),
        _feedback(roll=-2.9, pitch=-3.5),
    ])
    monkeypatch.setattr(
        survey, "_request", lambda *_args, **_kwargs: next(samples)
    )
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    try:
        for _ in range(5):
            suite.sample_feedback()
        assert suite.high_tilt_count == 0
    finally:
        suite.close()


def test_thermal_cooldown_records_until_three_clear_samples(
        tmp_path, monkeypatch):
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    samples = iter([
        {"live": 18, "max_temp_c": 60.0},
        {"live": 18, "max_temp_c": 49.0},
        {"live": 18, "max_temp_c": 48.0},
        {"live": 18, "max_temp_c": 47.0},
    ])
    monkeypatch.setattr(suite, "sample_feedback", lambda **_kwargs: next(samples))
    events = []
    monkeypatch.setattr(
        suite, "log_event", lambda event, detail="": events.append((event, detail))
    )
    try:
        assert suite.monitor_thermal_cooldown("test heat")
        assert events[-1][0] == "thermal_cooldown_complete"
        assert events[-1][1]["clear_samples"] == 3
    finally:
        suite.close()


def test_comparison_uses_longest_contiguous_attempt_after_recovery():
    rows = [
        {"phase": "gait_11_forward", "elapsed_s": str(value)}
        for value in (1.0, 1.2, 1.4, 10.0, 10.2, 10.4, 10.6)
    ]
    grouped = _motion_groups(rows)
    assert [row["elapsed_s"] for row in grouped["gait_11_forward"]] == [
        "10.0", "10.2", "10.4", "10.6"
    ]


def test_comparison_rejects_quiet_impossible_euler_jump():
    # Trusted chassis tilt comes from the mount-corrected body_* columns.
    rows = [
        {
            "elapsed_s": "0.0", "body_roll_deg": "1.0", "body_pitch_deg": "2.0",
            "gyro_xyz_dps": "[0,0,0]",
        },
        {
            "elapsed_s": "0.1", "body_roll_deg": "-179.0",
            "body_pitch_deg": "20.0", "gyro_xyz_dps": "[1,1,1]",
        },
        {
            "elapsed_s": "0.2", "body_roll_deg": "3.0", "body_pitch_deg": "4.0",
            "gyro_xyz_dps": "[1,1,1]",
        },
    ]
    roll, pitch, rejected, uncalibrated = _trusted_hardware_tilt(rows)
    assert uncalibrated is False
    assert rejected == 1
    assert roll.tolist() == [1.0, 3.0]
    assert pitch.tolist() == [2.0, 4.0]


def test_trusted_hardware_tilt_flags_uncalibrated_and_ignores_sensor():
    # No body_* values -> uncalibrated; the raw uncal_*/roll_deg columns are
    # never substituted as chassis tilt.
    rows = [
        {"elapsed_s": "0.0", "uncal_roll_deg": "1.0", "uncal_pitch_deg": "2.0",
         "roll_deg": "1.0", "pitch_deg": "2.0",
         "body_roll_deg": "", "body_pitch_deg": "", "gyro_xyz_dps": "[0,0,0]"},
    ]
    _roll, _pitch, _rejected, uncalibrated = _trusted_hardware_tilt(rows)
    assert uncalibrated is True


def test_camera_center_anchor_uses_operator_approved_start(tmp_path, monkeypatch):
    suite = survey.Suite(_args(), tmp_path, _Recorder())
    observation = {
        "chassis_px": [1317.9, 868.9],
        "image_size_px": [1920, 1440],
        "floor_tag_ids": [12, 13, 15],
        "floor_fit_rms_mm": 0.7,
    }
    monkeypatch.setattr(
        suite, "camera_center_observation", lambda: observation
    )
    try:
        suite.capture_camera_center_anchor()
        assert suite.center_target_px.tolist() == [1317.9, 868.9]
    finally:
        suite.close()


def test_camera_center_anchor_preserves_explicit_floor_target(
        tmp_path, monkeypatch):
    args = _args()
    args.center_target_floor_m = [0.285, 0.697]
    suite = survey.Suite(args, tmp_path, _Recorder())
    observation = {
        "target_px": [421.5, 166.6],
        "target_floor_m": [0.285, 0.697],
        "image_size_px": [1280, 720],
        "floor_tag_ids": [100, 101, 103],
        "floor_fit_rms_mm": 1.2,
    }
    monkeypatch.setattr(
        suite, "camera_center_observation", lambda: observation
    )
    try:
        suite.capture_camera_center_anchor()
        assert suite.center_target_px is None
        assert suite.center_target_floor.tolist() == [0.285, 0.697]
    finally:
        suite.close()


def test_floor_homography_rejects_duplicate_id_at_wrong_location():
    size = 0.04
    specs = {
        "12": {"world_from_tag": {
            "translation_m": [0.0, 0.0, 0.0],
            "euler_xyz_deg": [0.0, 0.0, 0.0],
        }},
        "13": {"world_from_tag": {
            "translation_m": [0.6, 0.7, 0.0],
            "euler_xyz_deg": [0.0, 0.0, 3.0],
        }},
        "15": {"world_from_tag": {
            "translation_m": [0.6, 0.0, 0.0],
            "euler_xyz_deg": [0.0, 0.0, 180.0],
        }},
    }
    half = size / 2.0
    local = np.asarray([
        [-half, half], [half, half], [half, -half], [-half, -half]
    ], dtype=np.float32)
    floor_corners = {}
    for marker_id, entry in specs.items():
        tx, ty, _ = entry["world_from_tag"]["translation_m"]
        yaw = np.deg2rad(entry["world_from_tag"]["euler_xyz_deg"][2])
        rot = np.asarray([
            [np.cos(yaw), -np.sin(yaw)],
            [np.sin(yaw), np.cos(yaw)],
        ])
        floor_corners[int(marker_id)] = local @ rot.T + [tx, ty]
    floor_to_image = np.asarray([
        [900.0, 120.0, 300.0],
        [50.0, 820.0, 240.0],
        [0.2, 0.1, 1.0],
    ])
    correct = {
        marker_id: cv2.perspectiveTransform(
            corners.astype(np.float32).reshape(1, -1, 2), floor_to_image
        )[0]
        for marker_id, corners in floor_corners.items()
    }
    decoy_13 = correct[13] + np.asarray([700.0, -120.0])
    fit = survey._select_floor_homography(
        {12: [correct[12]], 13: [decoy_13, correct[13]], 15: [correct[15]]},
        specs,
        size,
    )
    assert fit is not None
    selected, _ids, _transform, _image, _floor, rms_mm = fit
    assert np.allclose(selected[13], correct[13])
    assert rms_mm < 0.01


def test_floor_motion_uses_gait9_axis_when_gait0_is_absent():
    phases = {
        "gait_9_forward": {
            "floor_projected_body_delta_xy_m": [0.01, 0.10],
        },
        "gait_9_backward": {
            "floor_projected_body_delta_xy_m": [-0.01, -0.08],
        },
        "gait_14_forward": {
            "floor_projected_body_delta_xy_m": [0.0, 0.11],
        },
    }
    axis, gait = _reference_axis(phases)
    assert gait == 9
    assert axis is not None
    assert axis[1] > 0.99


def test_floor_projected_body_yaw_applies_mount_offset():
    corners = np.asarray([
        [0.0, 1.0], [1.0, 1.0], [1.0, 0.0], [0.0, 0.0],
    ], dtype=np.float32)
    yaw = _body_yaw_deg(corners, np.eye(3), 0.0)
    assert yaw == pytest.approx(0.0)


def test_current_floor_tag_map_loads_in_metres():
    specs, size = survey._load_floor_tag_map(
        survey.LINUX_CONTROL / "floor_tag_map_20260903.json"
    )
    assert sorted(map(int, specs)) == [100, 101, 102, 103, 104, 105, 112]
    assert size == pytest.approx(0.0272)
    assert specs["103"]["world_from_tag"]["translation_m"] == pytest.approx(
        [0.6096, 0.0, 0.0]
    )
