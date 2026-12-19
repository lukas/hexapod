#!/usr/bin/env python3
"""Record short hardware walks for a deployed RL policy.

The timed legs use ``/api/rl/walk``. The optional course uses the persistent
drive API with translation-only heartbeats; it never sends yaw. A
normal trial starts from verified logical zero, runs the known STEP transition
to the simulator walk-ready pose, records each policy episode, then performs a
planned STEP lower. ``--learned-rise`` selects learned rise and lower roles
together. ``--standup-mode NAME --standup-speed 0.25`` explicitly selects a
reviewed deployed STEP variant and tempo for both rise and planned lower.
Job completion preserves the controller output; it does not verify
landing or request limp. Robot-side policy guards remain authoritative.

``--job stand|lower|walk --recover-from-present`` explicitly requests the
selected role's evaluated measured-entry path, with no automatic transition.
Measured walk defaults to forward speeds in (0, 0.08] m/s for 3 s without rot60.
``--measured-walk-entry-version 2`` explicitly permits a backward phase too,
after checking the selected role's version and exact command without bus reads.
That flag expresses intent, not certification: the controller remains
authoritative for the selected artifact's command and physical admission.
"""
from __future__ import annotations

import argparse
import csv
from contextvars import ContextVar
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np


from hexapod_core.joint_frame import FRAME_ROBOT_ABS, JOINT_CONTRACT
from linux_control.rl_policy import _policy_walk_speed_band, policy_training_hz
from rl_move.deployed_policy import WALK_OBS_DIMS, WALK_PHASE_OBS_DIMS
from rl_move.np_policy import ARCH_DUAL_GRU, MODE_ONEHOT_ORDER, tick_obs_width
from rl_move.scripts.experiment_run import RunJournal, actual_policies, atomic_json
from rl_move.scripts.workspace_guard import WorkspaceTrackingFault


# Only the caller awaiting an accepted stop may acknowledge this exact fault.
# Composed camera checks still run, and the capture thread keeps its latch.
_STOP_TRACKING_FAULT = ContextVar("stop_tracking_fault", default=None)


DIRECTIONS = {
    "forward": (1.0, 0.0),
    "backward": (-1.0, 0.0),
    "left": (0.0, 1.0),
    "right": (0.0, -1.0),
}
COURSE = ("forward", "left", "backward", "right")
DRIVE_STARTUP_ALLOWANCE_S = 3.0
JOYSTICK_RESPONSE_SEQUENCE = (
    ("forward", 3.0, 0.08, 0.0, 0.0),
    ("release_after_forward", 2.0, 0.0, 0.0, 0.0),
    ("reverse", 3.0, -0.08, 0.0, 0.0),
    ("release_after_reverse", 2.0, 0.0, 0.0, 0.0),
    ("gentle_left_arc", 3.0, 0.08, 0.0, 0.2),
    ("release_after_left_arc", 2.0, 0.0, 0.0, 0.0),
    ("gentle_right_arc", 3.0, 0.08, 0.0, -0.2),
    ("release_after_right_arc", 2.0, 0.0, 0.0, 0.0),
)


def reviewed_standup_payload(args: argparse.Namespace, direction: str) -> dict | None:
    """Select a reviewed deployed variant without substituting another transition."""
    mode = getattr(args, "standup_mode", None)
    speed = getattr(args, "standup_speed", None)
    if mode is None:
        if getattr(args, "continue_held_lower", False):
            raise ValueError("--continue-held-lower requires --standup-mode")
        if speed is not None:
            raise ValueError("--standup-speed requires --standup-mode")
        return None
    if not mode.strip():
        raise ValueError("--standup-mode must name a reviewed deployed variant")
    if (args.learned_rise or args.job or args.recover_from_present
            or args.resume_walk_ready or args.acquire_current
            or args.tuck_recovery or args.keep_current_walk_ready):
        raise ValueError(
            "--standup-mode requires a normal cycle from verified logical zero; "
            "it cannot combine with --learned-rise, --job, or recovery/resume options")
    if speed is not None and (not math.isfinite(speed) or not 0.25 <= speed <= 1.0):
        raise ValueError("--standup-speed must be finite and in [0.25, 1]")
    payload = {"mode": mode, "direction": direction,
               "speed": speed if speed is not None else 1.0, "torque": 700}
    if direction == "up":
        # The normal cycle has already checked logical zero and fresh health.
        payload["force"] = True
    return payload


def single_job_request(args: argparse.Namespace) -> tuple[str, dict] | None:
    """Build an explicit job request without reads, motion, or start fallbacks."""
    hold_s = getattr(args, "observe_hold_s", 0.)
    if (not math.isfinite(hold_s) or not 0 <= hold_s <= 120
            or (hold_s and args.job != "observe")):
        raise ValueError("--observe-hold-s requires --job observe and a finite duration in [0, 120]")
    measured = args.recover_from_present
    version = getattr(args, "measured_walk_entry_version", 1)
    if version not in (1, 2):
        raise ValueError("--measured-walk-entry-version must be 1 or 2")
    if version == 2 and not (measured and args.job == "walk"):
        raise ValueError("--measured-walk-entry-version 2 requires --job walk --recover-from-present")
    if measured:
        if args.job not in ("stand", "lower", "walk"):
            raise ValueError("--recover-from-present requires --job stand, lower, or walk")
        conflicts = [flag for flag in (
            "learned_rise", "resume_walk_ready", "acquire_current", "tuck_recovery",
            "keep_current_walk_ready", "joystick_response", "joystick_start_phase",
        ) if getattr(args, flag)]
        if (conflicts or args.walk_transport != "timed"
                or args.velocity_filter_alpha is not None
                or args.learned_rise_tilt_trip_deg != 8.0
                or args.course_segment_s != 2.0):
            raise ValueError(
                "--recover-from-present cannot combine with posture transitions, "
                "drive/joystick options, filter overrides, or rise/course overrides")
        speed_valid = (math.isfinite(args.speed_m_s) and 0 < args.speed_m_s <= 0.08
                       if args.job == "walk" else args.speed_m_s == 0.08)
        direction_valid = (args.phases in (["forward"], ["backward"])
                           if version == 2 else args.phases == ["forward"])
        if (not direction_valid or not speed_valid
                or args.duration_s != 3.0):
            raise ValueError(
                "--recover-from-present requires one forward phase (or backward with "
                "--measured-walk-entry-version 2) and --duration-s 3; "
                "walk speed must be finite in (0, 0.08] m/s; stand/lower retain "
                "--speed-m-s 0.08 and use their artifact's evaluated duration")
    if args.job in (None, "observe", "assess"):
        return None
    body: dict = {"learned": True}
    if args.job == "walk":
        if len(args.phases) != 1 or args.phases[0] not in DIRECTIONS:
            raise ValueError("--job walk requires one directional --phases value")
        vx, vy = DIRECTIONS[args.phases[0]]
        body = {"vx": vx * args.speed_m_s, "vy": vy * args.speed_m_s,
                "duration_s": args.duration_s}
        if measured:
            body["rot60"] = False
    if measured:
        body["recover_from_present"] = True
    return f"/api/rl/{args.job}", body


def selected_walk_metadata(request) -> tuple[str | None, dict | None]:
    """Resolve the same selected role as the controller, without bus traffic."""
    roles = request("/api/rl/roles")
    role_map = roles.get("roles") if isinstance(roles, dict) else None
    role = role_map.get("walk") if isinstance(role_map, dict) else None
    if (not isinstance(roles, dict) or not roles.get("ok")
            or not isinstance(role, dict) or "file" not in role
            or (role["file"] is not None and not isinstance(role["file"], str))):
        raise ValueError("cannot resolve selected walk role")
    name = role["file"]
    if name == "walk":
        raise ValueError("selected walk role uses the hold-only 'walk' alias")
    if name:
        payload = request("/api/rl/policies/" + urllib.parse.quote(name, safe="")
                          + "?metadata_only=1")
        if (not isinstance(payload, dict) or payload.get("ok") is not True
                or payload.get("file") != name or not isinstance(payload.get("meta"), dict)):
            raise ValueError(
                "selected walk metadata-only response is missing or mismatched; "
                "deploy the matching policy metadata API; no live-slot fallback")
        meta = payload["meta"]
    else:
        payload = request("/api/rl/policy")
        meta = (payload.get("walk") if isinstance(payload, dict)
                and payload.get("ok") else None)
    return name, meta if isinstance(meta, dict) else None


def measured_walk_v2_intent(request, body: dict) -> dict:
    """Check selected-role metadata only; runtime admission remains authoritative."""
    name, meta = selected_walk_metadata(request)
    entry = meta.get("measured_walk_entry") if isinstance(meta, dict) else None
    command = {key: body[key] for key in ("vx", "vy", "duration_s", "rot60")}
    if (not isinstance(entry, dict) or entry.get("version") != 2 or entry.get("mode") != "walk"
            or entry.get("command") != command):
        raise ValueError("selected walk artifact does not match explicit v2 command intent")
    return {"role_file": name, "entry_version": 2, "command": command}


def _request(
    base: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    text_body: str | None = None,
    timeout: float = 5.0,
) -> Any:
    """Issue one bounded robot HTTP request without shell interpolation."""
    data = None
    headers: dict[str, str] = {}
    method = "GET"
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
        method = "POST"
    elif text_body is not None:
        data = text_body.encode()
        headers["Content-Type"] = "text/plain; charset=utf-8"
        method = "POST"
    request = urllib.request.Request(
        base.rstrip("/") + path, data=data, headers=headers, method=method,
    )
    # This endpoint is always the robot's direct LAN address.  Inherited
    # HTTP(S)_PROXY settings can otherwise route RFC1918 traffic off-host and
    # produce a misleading "No route to host" before motion.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read()
            content_type = response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        raw = error.read()
        raise RuntimeError(
            f"{method} {path} -> HTTP {error.code}: "
            f"{raw.decode('utf-8', 'replace')[:500]}"
        ) from error
    if "json" in content_type:
        return json.loads(raw)
    text = raw.decode("utf-8", "replace").strip()
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text

# Saved guarded canaries allow at most 100 ms beyond the requested wall clock.
DRIVE_ACTIVE_OVERRUN_TOLERANCE_S = 0.1


class HttpFrameRecorder:
    """Record the already-running local Vision JPEG stream.

    This is the fallback for app/uv processes that cannot import PyObjC's
    native AVFoundation bindings. It intentionally has the same small
    interface as ``RawRecorder`` so motion still fails closed on a stale or
    unavailable camera.
    """

    OUTPUT_FPS = 10.0
    MAX_CAPTURE_AGE_S = 2.0

    def __init__(self, output: Path, timestamps: Path, frame_url: str,
                 *, output_fps: float | None = None) -> None:
        self.output = output
        self.timestamps = timestamps
        self.frame_url = frame_url
        self.output_fps = self.OUTPUT_FPS if output_fps is None else float(output_fps)
        if not math.isfinite(self.output_fps) or not 1 <= self.output_fps <= 60:
            raise ValueError("HTTP recording output_fps must be finite and between 1 and 60")
        self.source_headers: dict[str, str] = {}
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.error: str | None = None
        self.frames = 0
        self.latest_lock = threading.Lock()
        self.latest_frame: Any | None = None
        self.latest_frame_unix_s: float | None = None
        self.latest_received_unix_s: float | None = None
        self.frame_observer = None
        self.frame_observer_error: Exception | None = None

    def start(self) -> None:
        self.thread.start()
        if not self.ready.wait(10.0):
            raise RuntimeError("HTTP camera recorder did not become ready")
        if self.error:
            raise RuntimeError(self.error)

    def stop(self) -> None:
        self.stop_event.set()
        self.thread.join(timeout=8.0)

    def snapshot(self) -> tuple[Any, float]:
        with self.latest_lock:
            if self.latest_frame is None or self.latest_frame_unix_s is None:
                raise RuntimeError("camera has not produced a frame")
            return self.latest_frame.copy(), self.latest_frame_unix_s

    def observe_frames(self, observer) -> None:
        """Seed once, then observe every recorded publication on its capture thread.

        The callback receives (BGR copy, source time, receive time). Save that
        seed and its times: the ready image can precede the first video frame.
        Seed runs on the caller thread under the publication lock; callbacks
        must not call back into this recorder. Later calls use the capture thread.
        A fault
        latches for assert_live(); recording continues to preserve evidence.
        This subscribes to the existing recorder, never opens another camera.
        """
        with self.latest_lock:
            if self.frame_observer is not None:
                raise RuntimeError("frame observer already installed; use a new recording")
            if not callable(observer) or self.latest_frame is None:
                raise RuntimeError("start the recorder before installing a frame observer")
            if self.error or self.stop_event.is_set():
                raise RuntimeError(f"cannot observe a failed or stopped recorder: {self.error}")
            now = time.time()
            stamps = (self.latest_frame_unix_s, self.latest_received_unix_s)
            if any(stamp is None or not math.isfinite(stamp)
                   or not -.25 <= now - stamp <= self.MAX_CAPTURE_AGE_S
                   for stamp in stamps):
                raise RuntimeError("frame observer needs a fresh source and receive timestamp")
            observer(self.latest_frame.copy(), self.latest_frame_unix_s,
                     self.latest_received_unix_s)
            self.frame_observer = observer

    def _publish_frame(self, frame, captured_unix_s, received_unix_s) -> None:
        with self.latest_lock:
            self.latest_frame = frame
            self.latest_frame_unix_s = captured_unix_s
            self.latest_received_unix_s = received_unix_s
            observer = self.frame_observer if self.frame_observer_error is None else None
        if observer is not None:
            try:
                observer(frame.copy(), captured_unix_s, received_unix_s)
            except Exception as issue:
                with self.latest_lock:
                    self.frame_observer_error = issue

    def assert_live(self, max_age_s: float = 2.0) -> None:
        if self.error:
            raise RuntimeError(f"recorder failed: {self.error}")
        with self.latest_lock:
            latest_unix_s = self.latest_frame_unix_s
            observer_error = self.frame_observer_error
        if observer_error is not None and observer_error is not _STOP_TRACKING_FAULT.get():
            raise observer_error
        if latest_unix_s is None:
            raise RuntimeError("recorder has not produced its first frame")
        age_s = time.time() - latest_unix_s
        if age_s > max_age_s:
            raise RuntimeError(f"recorder frame is stale by {age_s:.2f} s")

    def _read_frame(self) -> tuple[Any, float]:
        with urllib.request.urlopen(self.frame_url, timeout=3.0) as response:
            payload = response.read()
            # Keep sequence and timestamp provenance from this exact response.
            # The legacy capture header alone does not establish sensor time.
            self.source_headers = dict(response.headers.items())
            raw_capture_times = [response.headers[name] for name in (
                "X-Frame-Captured-Unix", "X-Capture-Unix-S"
            ) if response.headers.get(name) is not None]
        try:
            capture_times = [float(value) for value in raw_capture_times]
            capture_unix_s = capture_times[0]
        except (IndexError, TypeError, ValueError) as exc:
            raise RuntimeError(
                "HTTP camera lacks X-Frame-Captured-Unix or X-Capture-Unix-S; receipt time cannot "
                "prove the camera is live") from exc
        if any(value != capture_unix_s for value in capture_times[1:]):
            raise RuntimeError("HTTP camera capture timestamp headers disagree")
        age_s = time.time() - capture_unix_s
        if (not math.isfinite(capture_unix_s)
                or not -0.25 <= age_s <= self.MAX_CAPTURE_AGE_S):
            raise RuntimeError("HTTP camera capture timestamp is stale or invalid")
        frame = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise RuntimeError("Vision frame endpoint returned an invalid JPEG")
        return frame, capture_unix_s

    def _run(self) -> None:
        writer: cv2.VideoWriter | None = None
        csv_file = None
        try:
            frame, frame_unix_s = self._read_frame()
            received_unix_s = time.time()
            height, width = frame.shape[:2]
            for codec in ("avc1", "mp4v"):
                candidate = cv2.VideoWriter(
                    str(self.output), cv2.VideoWriter_fourcc(*codec),
                    self.output_fps, (width, height),
                )
                if candidate.isOpened():
                    writer = candidate
                    break
                candidate.release()
            if writer is None:
                raise RuntimeError("could not open an H.264/mp4v video writer")
            csv_file = self.timestamps.open("w", newline="")
            rows = csv.writer(csv_file)
            rows.writerow([
                "frame", "elapsed_s", "unix_s", "capture_unix_s",
                "width", "height", "output_fps", "http_headers_json",
            ])
            started_monotonic = time.monotonic()
            self._publish_frame(frame, frame_unix_s, received_unix_s)
            self.ready.set()
            next_frame = started_monotonic
            while not self.stop_event.is_set():
                now = time.monotonic()
                if now < next_frame:
                    self.stop_event.wait(next_frame - now)
                    continue
                frame, frame_unix_s = self._read_frame()
                received_unix_s = time.time()
                writer.write(frame)
                rows.writerow([
                    self.frames,
                    round(time.monotonic() - started_monotonic, 6),
                    round(received_unix_s, 6),
                    round(frame_unix_s, 6),
                    width,
                    height,
                    self.output_fps,
                    json.dumps(self.source_headers, sort_keys=True),
                ])
                self.frames += 1
                if self.frames % int(self.output_fps) == 0:
                    csv_file.flush()
                self._publish_frame(frame, frame_unix_s, received_unix_s)
                next_frame += 1.0 / self.output_fps
        except Exception as error:
            self.error = str(error)
            self.ready.set()
        finally:
            if writer is not None:
                writer.release()
            if csv_file is not None:
                csv_file.close()


class ConfirmedHealthTrip(RuntimeError):
    """Three fresh scans confirmed a hard health fault."""


class TelemetryLost(RuntimeError):
    """Three consecutive invalid/unavailable observations; health is unknown."""


def learned_job_completed(job: str, demo: dict, terminal: dict) -> bool:
    """A historical calibration report is never a learned-job result."""
    result = terminal.get("result") or {}
    label = {"stand": "learned RL rise", "lower": "learned RL lower",
             "walk": "RL walk"}[job]
    expected_name = f"rl_policy_{job}"
    return bool(
        demo.get("name") == terminal.get("name") == expected_name
        and result.get("mode") == job
        and result.get("ok") is True
        and result.get("stood") is not False
        # The worker publishes result and this explicit done status together.
        # Abort/preemption statuses cannot inherit an old ok calibration.
        and str(demo.get("status") or "").startswith(f"{label} done")
    )


class JobHealthGuard:
    """Validate the entire observation before resetting failures or voting."""

    def __init__(self, *, temp_c=55.0, current_a=2.4, tilt_deg=30.0):
        self.temp_c, self.current_a, self.tilt_deg = temp_c, current_a, tilt_deg
        self.failures = 0
        self.last_stamp = -math.inf
        self.counts: dict[str, int] = {}

    def failed(self, reason: Any) -> None:
        self.failures += 1
        if self.failures >= 3:
            raise TelemetryLost(f"three invalid telemetry observations: {reason}")

    def observe(self, feedback: Any, now: float) -> dict | None:
        try:
            if not isinstance(feedback, dict) or feedback.get("ok") is not True:
                raise ValueError("feedback not ok")
            def number(value):
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError("non-finite telemetry")
                return value
            stamp = number(feedback["t_unix"])
            if not -0.5 <= now - stamp <= 2.0:
                raise ValueError("stale or future telemetry timestamp")
            if feedback.get("cached") or feedback.get("busy"):
                if feedback.get("source") != "controller_snapshot":
                    raise ValueError("busy telemetry lacks controller source identity")
                sources = [number(feedback[key]) for key in (
                    "health_t_unix", "position_t_unix", "imu_t_unix")]
                if abs(stamp - min(sources)) > 0.002:
                    raise ValueError("combined timestamp does not match oldest source")
                if any(not -0.5 <= now - value <= 2.0 for value in sources):
                    raise ValueError("stale controller telemetry source")
                if number(feedback["age_s"]) > 2.0:
                    raise ValueError("controller telemetry age exceeds two seconds")
            roll, pitch = (number(feedback[key]) for key in ("roll_deg", "pitch_deg"))
            gyro = feedback["gyro_dps"]
            if len(gyro) != 3:
                raise ValueError("incomplete gyro")
            for value in gyro:
                number(value)
            joints = feedback["joints"]
            if len(joints) != 18:
                raise ValueError("feedback must contain 18 joint slots")
            missing = {j for j, record in enumerate(joints) if record is None}
            if int(feedback["live"]) != 18 - len(missing):
                raise ValueError("live count disagrees with joint slots")
            faults = {f"missing joint {j}" for j in missing}
            for j, record in enumerate(joints):
                if record is None:
                    continue
                values = {key: number(record[key]) for key in (
                    "deg", "cur_a", "temp_c", "load_pct", "volt")}
                if abs(values["cur_a"]) >= self.current_a:
                    faults.add(f"joint {j} overcurrent")
                if values["temp_c"] >= self.temp_c:
                    faults.add(f"joint {j} hot")
                if values["volt"] < 9.5:
                    faults.add(f"joint {j} low voltage")
            if max(abs(roll), abs(pitch)) >= self.tilt_deg:
                faults.add("excessive tilt")
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            self.failed(error)
            return None
        if stamp <= self.last_stamp:
            return None  # duplicate acquisitions neither vote nor clear failures
        self.last_stamp = stamp
        if not missing:
            self.failures = 0  # only after all fields and attitude validated
        self.counts = {fault: self.counts.get(fault, 0) + 1 for fault in faults}
        confirmed = [fault for fault, count in self.counts.items() if count >= 3]
        if confirmed:
            raise ConfirmedHealthTrip("; ".join(confirmed))
        return {"t_unix": stamp, "healthy": not faults, "faults": sorted(faults),
                "roll_deg": roll, "pitch_deg": pitch, "live": 18 - len(missing)}


def read_only_assessment(read_feedback, read_robot, assert_live, guard, *,
                         duration_s=30.0, record=lambda *_: None, clock=time) -> dict:
    """Observe for elapsed wall time. Never issue a command or authorize recovery.

    An active worker is refused, including one that starts during assessment.
    Every scheduled feedback read still passes through the existing health guard;
    duplicates cannot vote, and sample count never substitutes for elapsed time.
    """
    if not math.isfinite(duration_s) or not 30.0 <= duration_s <= 120.0:
        raise ValueError("assessment duration must be finite and in [30, 120] seconds")
    def require_stopped():
        robot = read_robot()
        demo = robot.get("demo") if isinstance(robot, dict) else None
        if not isinstance(demo, dict) or demo.get("running") is not False:
            raise RuntimeError("read-only assessment requires a verified stopped worker; no command sent")
    require_stopped()
    started = clock.monotonic()
    samples = fresh = invalid = healthy_streak = 0
    source_start = source_end = None
    faults: set[str] = set()
    camera_errors: set[str] = set()
    while True:
        require_stopped()
        try:
            assert_live()
        except Exception as error:
            if len(camera_errors) < 8:
                camera_errors.add(str(error)[:200])
        try:
            feedback = read_feedback()
        except Exception as error:
            feedback = {"ok": False, "error": str(error)}
        samples += 1
        prior_stamp = guard.last_stamp
        observation = None
        try:
            observation = guard.observe(feedback, clock.time())
        except ConfirmedHealthTrip as error:
            faults.update(str(error).split("; "))
            observation = {"t_unix": guard.last_stamp, "healthy": False,
                           "faults": str(error).split("; ")}
        except TelemetryLost:
            pass  # complete the elapsed observation window; never turn off support
        if guard.last_stamp > prior_stamp:
            fresh += 1
            source_start = guard.last_stamp if source_start is None else source_start
            source_end = guard.last_stamp
            healthy_streak = healthy_streak + 1 if observation and observation["healthy"] else 0
        elif guard.failures:
            invalid += 1
            healthy_streak = 0
        record(feedback, observation)
        elapsed = clock.monotonic() - started
        if elapsed >= duration_s:
            break
        clock.sleep(min(0.2, duration_s - elapsed))
    return {"elapsed_s": elapsed, "required_elapsed_s": duration_s,
            "safety_samples": samples, "fresh_safety_samples": fresh,
            "invalid_samples": invalid, "first_source_unix_s": source_start,
            "last_source_unix_s": source_end,
            "source_span_s": source_end - source_start if source_start is not None else None,
            "final_healthy_streak": healthy_streak, "confirmed_faults": sorted(faults),
            "camera_errors": sorted(camera_errors),
            "status": ("fault_observed" if faults else "evidence_incomplete"
                       if invalid or camera_errors or healthy_streak < 3 else "observed_healthy"),
            "read_only": True, "motion_authority": False}


class Trial:
    def __init__(self, args: argparse.Namespace, output_dir: Path) -> None:
        self.args = args
        self.base = args.robot_url.rstrip("/")
        self.output_dir = output_dir
        self.started = time.monotonic()
        self.phase = "preflight"
        self.motion_started = False
        self.completed = False
        self.results: list[dict[str, Any]] = []
        self.journal = RunJournal(
            output_dir, run_id=getattr(args, "run_id", None) or output_dir.name,
            campaign_id=getattr(args, "campaign_id", None),
            robot_id=getattr(args, "robot_id", None),
            code_commit=getattr(args, "code_commit", None),
            outbox=getattr(args, "labbook_outbox", None))
        self.communication_capture: dict[str, Any] = {
            "artifacts": [], "errors": [], "markers": {},
        }
        if args.vision_frame_url:
            self.recorder = HttpFrameRecorder(
                output_dir / "camera_raw.mp4",
                output_dir / "camera_timestamps.csv",
                args.vision_frame_url,
            )
        else:
            from rl_move.scripts.run_scripted_gait_suite import RawRecorder

            self.recorder = RawRecorder(
                output_dir / "camera_raw.mp4",
                output_dir / "camera_timestamps.csv",
                args.camera_index,
            )
        self.events_file = (output_dir / "events.csv").open("w", newline="")
        self.events = csv.writer(self.events_file)
        self.events.writerow(["unix_s", "elapsed_s", "phase", "event", "detail"])
        self.telemetry_file = (output_dir / "telemetry.csv").open("w", newline="")
        self.telemetry = csv.writer(self.telemetry_file)
        self.telemetry.writerow([
            "unix_s", "elapsed_s", "phase", "live", "roll_deg",
            "pitch_deg", "gyro_xyz_dps", "max_current_a", "bus_current_a",
            "max_temp_c", "min_voltage_v", "degrees", "currents_a",
            "temperatures_c", "voltages_v",
        ])

    def timing_phase(self, reason: str, *, expected_s: float | None = None) -> None:
        if getattr(self, "journal", None):
            self.journal.timing_phase(reason, expected_s=expected_s)

    def close(self) -> None:
        self.events_file.close()
        self.telemetry_file.close()

    def stop_monitored_job(self, issue: BaseException) -> dict:
        # Owner exit and physical stop differ for a one-shot servo profile.
        # Preserve that distinction; ordinary software failure is not a motor fault.
        hard = isinstance(issue, ConfirmedHealthTrip)
        event = "EMERGENCY_STOP"
        outcome = {}
        if not hard:
            try:
                stopped = self.request("/api/demo/stop", {})
                robot = stopped.get("robot") or self.request("/api/robot")
                if (robot.get("demo") or {}).get("running") is not False:
                    raise RuntimeError("worker stop could not be verified")
                if stopped.get("motion_state") == "unverified":
                    if stopped.get("worker_stopped") is not True:
                        raise RuntimeError("pose ownership remains unverified")
                    if isinstance(issue, TelemetryLost):
                        raise RuntimeError("health lost while retained servo profile may still move")
                    event = "failure_pause_retained_goal_motion_unverified"
                    outcome = {"motion_state": "unverified", "worker_stopped": True,
                               "stop_response": stopped}
                else:
                    if stopped.get("ok") is False:
                        raise RuntimeError("controller refused stop")
                    if isinstance(issue, TelemetryLost):
                        # Existing stationary-worker path: verify it remains
                        # stopped even when the external feedback schema broke.
                        robot = self.request("/api/robot")
                        if (robot.get("demo") or {}).get("running") is not False:
                            raise RuntimeError("fresh stopped controller state unavailable")
                        if (robot.get("servo") or {}).get("tripped"):
                            raise ConfirmedHealthTrip("controller thermal latch")
                    event = "failure_pause_holding_stationary_pose"
            except Exception:
                hard = True
        if hard:
            _request(self.base, "/cmd", text_body="X", timeout=5.0)
            event = "EMERGENCY_STOP"
            outcome = {"motion_state": "emergency_stop_requested"}
        outcome["event"] = event
        # The stop was handled, including an explicitly unverified retained
        # profile. Nested phase wrappers must not stop/classify it again.
        # This releases runner ownership; outcome still states physical motion.
        self.motion_started = False
        # A broken recorder/disk must never turn retained support into a limp.
        try:
            self.event(event, {"error": str(issue), **outcome} if "stop_response" in outcome else str(issue))
        except Exception:
            pass
        return outcome

    def single_job(self) -> None:
        """One explicit learned job, or attach-only recovery supervision.

        No automatic stand, lower, zero, policy selection, or retries. The
        operator owns posture recovery. ``--job assess`` automates only the
        elapsed thirty-second read-only evidence collection.
        """
        job_request = single_job_request(self.args)
        self.phase = f"job_{self.args.job}"
        self.timing_phase("telemetry")
        if self.args.job == "walk" and not self.args.recover_from_present:
            self.validate_walk_policy()
        guard = JobHealthGuard(temp_c=self.args.temp_trip_c,
                               current_a=self.args.job_current_a,
                               tilt_deg=self.args.job_tilt_deg)
        if self.args.job == "assess":
            self.timing_phase("recovery", expected_s=self.args.assessment_s)
            self.event("assessment_started", {"required_elapsed_s": self.args.assessment_s})
            assessment = read_only_assessment(
                lambda: self.request("/api/feedback"), lambda: self.request("/api/robot"),
                self.recorder.assert_live, guard, duration_s=self.args.assessment_s,
                record=self.record_observation)
            self.results.append({"phase": self.phase, "assessment": assessment})
            self.event("assessment_complete", assessment)
            self.completed = True
            return
        last_robot: dict = {}
        observed_running = False
        state_failures = 0
        active_started: float | None = None
        hold_s = getattr(self.args, "observe_hold_s", 0.)
        hold_started: float | None = None
        hold_deadline: float | None = None
        last_valid_observation: dict | None = None
        raw_file = (self.output_dir / "feedback.jsonl").open("w")
        try:
            if getattr(self.args, "measured_walk_entry_version", 1) == 2:
                intent = measured_walk_v2_intent(self.request, job_request[1])
                self.event("measured_walk_v2_intent", intent)
            self.recorder.assert_live()
            last_robot = self.request("/api/robot")
            active = bool((last_robot.get("demo") or {}).get("running"))
            if self.args.job == "observe":
                self.motion_started = active
            first = self.request("/api/feedback")
            initial = self.observe_feedback(guard, first)
            last_valid_observation = initial
            raw_file.write(json.dumps({"received": time.time(), "feedback": first}) + "\n")
            raw_file.flush()
            if self.args.job != "observe" and (initial is None or not initial["healthy"]):
                raise RuntimeError("initial feedback is incomplete or unhealthy; no job started")
            if self.args.job != "observe":
                if active:
                    raise RuntimeError("a job is already running; use --job observe")
                path, body = job_request
                self.event("job_request", {"path": path, "body": body})
                self.motion_started = True  # a timed-out POST may still start
                response = self.request(path, body)
                self.event("job_start", response)
                if not isinstance(response, dict) or not response.get("ok"):
                    self.motion_started = False
                    raise RuntimeError(f"job refused: {response}")
            else:
                self.motion_started = active
                if active:
                    observed_running = True
                    active_started = time.monotonic()
                    self.timing_phase("controller_active", expected_s=getattr(self.args, "expected_active_s", None))
            ready_announced = initial is not None and initial["healthy"]
            print("MONITOR_READY" if ready_announced else "MONITOR_WAITING_FOR_HEALTH", flush=True)
            deadline = time.monotonic() + self.args.job_timeout_s
            while time.monotonic() < (hold_deadline if hold_deadline is not None else deadline):
                self.recorder.assert_live()
                try:
                    feedback = self.request("/api/feedback")
                except Exception as error:
                    feedback = {"ok": False, "error": str(error)}
                raw_file.write(json.dumps({"received": time.time(), "feedback": feedback}) + "\n")
                raw_file.flush()
                observation = self.observe_feedback(guard, feedback)
                if observation is not None:
                    last_valid_observation = observation
                    if observation["healthy"] and not ready_announced:
                        print("MONITOR_READY", flush=True)
                        ready_announced = True
                try:
                    robot = self.request("/api/robot")
                    if not isinstance(robot, dict) or not isinstance(robot.get("demo"), dict):
                        raise ValueError("invalid robot job state")
                    last_robot = robot
                except Exception as error:
                    state_failures += 1
                    if state_failures >= 3:
                        raise TelemetryLost(f"job state unavailable three times: {error}")
                    time.sleep(0.2)
                    continue
                state_failures = 0
                demo = robot["demo"]
                if getattr(self, "journal", None):
                    self.journal.controller_progress(demo)
                running = bool(demo.get("running"))
                if running and active_started is None:
                    active_started = time.monotonic()
                    self.timing_phase("controller_active", expected_s=(
                        getattr(self.args, "expected_active_s", None)
                        or (self.args.duration_s if self.args.job == "walk" else None)))
                observed_running = observed_running or running
                self.motion_started = self.motion_started or running
                if hold_deadline is not None:
                    if running:
                        raise RuntimeError("a new job started during bounded hold observation")
                    if robot.get("armed") is not True:
                        raise RuntimeError("robot lost armed hold during observation; no re-arm requested")
                if (hold_deadline is None and not running and observation is not None and observation["healthy"]
                        and (observed_running or self.args.job != "observe")):
                    terminal = self.request("/api/calibrate")
                    result = terminal.get("result") or {}
                    learned_complete = (
                        self.args.job != "observe"
                        and learned_job_completed(self.args.job, demo, terminal))
                    self.results.append({"phase": self.phase, "name": demo.get("name"),
                                         "observed_terminal": True,
                                         "learned_completion": learned_complete,
                                         "observed_active_s": (time.monotonic() - active_started
                                                               if active_started is not None else None),
                                         "result": result})
                    self.timing_phase("camera_evidence")
                    self.event("job_terminal", self.results[-1])
                    self.motion_started = False
                    if self.args.job != "observe" and not learned_complete:
                        raise RuntimeError(f"job ended: {result.get('error') or demo.get('status')}")
                    if hold_s:
                        if robot.get("armed") is not True:
                            raise RuntimeError("post-terminal hold requires an armed robot; no command sent")
                        hold_started = time.monotonic()
                        hold_deadline = hold_started + hold_s
                        self.phase = "job_observe_hold"
                        self.timing_phase("planned_dwell", expected_s=hold_s)
                        self.event("hold_observation_started", {"requested_s": hold_s,
                            "motion_timeout_s": self.args.job_timeout_s,
                            "additional_hold_budget_s": hold_s})
                    else:
                        self.completed = True
                        return
                time.sleep(min(0.2, max(0., (hold_deadline if hold_deadline is not None else deadline)
                                         - time.monotonic())))
            if hold_deadline is not None:
                observation = last_valid_observation
                if (observation is None or not observation["healthy"]
                        or time.time() - observation["t_unix"] > 2.):
                    raise RuntimeError("hold observation ended without fresh healthy feedback")
                hold = {"requested_s": hold_s, "observed_s": time.monotonic() - hold_started,
                        "armed": last_robot.get("armed"), "fresh_health_at": observation["t_unix"],
                        "motion_requested": False}
                self.results[-1]["hold_observation"] = hold
                self.event("hold_observation_complete", hold)
                self.timing_phase("camera_evidence")
                self.completed = True
                return
            raise RuntimeError("bounded job monitor timed out")
        except BaseException as issue:
            if self.motion_started or (isinstance(issue, ConfirmedHealthTrip)
                                       and last_robot.get("armed") is True):
                self.stop_monitored_job(issue)
            elif last_robot.get("armed") is True:
                self.event("failure_pause_holding_stationary_pose", str(issue))
            raise
        finally:
            raw_file.close()

    def event(self, name: str, detail: Any = "") -> None:
        elapsed = time.monotonic() - self.started
        clean = detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True)
        if getattr(self, "journal", None):
            self.journal.state["phase"] = self.phase
        try:
            self.events.writerow([
                round(time.time(), 6), round(elapsed, 3), self.phase, name, clean,
            ])
            self.events_file.flush()
        except Exception as error:
            if getattr(self, "journal", None):
                self.journal.error(error)
            else:
                print(f"EVENT_LOG_ERROR: {error}", flush=True)
        lifecycle = {"run_started", "job_request", "job_start", "job_terminal",
                     "assessment_started", "assessment_complete", "trial_complete",
                     "trial_error", "failure_pause_holding_stationary_pose",
                     "failure_pause_retained_goal_motion_unverified", "EMERGENCY_STOP"}
        if name in lifecycle and getattr(self, "journal", None):
            policies = actual_policies(self.results, self.output_dir)
            policy_id = (policies[-1]["name"] or policies[-1]["file"]) if policies else None
            self.journal.lifecycle(name, occurred_unix_s=time.time(), phase=self.phase,
                status="failed" if name in ("trial_error", "EMERGENCY_STOP") else "incomplete",
                summary=clean, policy_id=policy_id)
        # High-rate drive evidence stays in events.csv; unchanged per-sample
        # dumps are not decision-boundary summaries for an external operator.
        journal = getattr(self, "journal", None)
        if name == "drive_live":
            if journal:
                journal.usage["suppressed_live_summaries"] += 1
            return
        verbose = getattr(getattr(self, "args", None), "verbose", False)
        # Compact output is a decision-boundary signal; the CSV retains every
        # event and payload, including setup and post-run evidence collection.
        if not verbose and name not in lifecycle and not any(
                word in name for word in ("error", "failure", "EMERGENCY")):
            if journal:
                journal.usage["suppressed_event_summaries"] += 1
            return
        limit = 1000 if verbose else 180
        display = clean if len(clean) <= limit else clean[:limit] + "… [full detail: events.csv]"
        line = f"[{elapsed:7.2f}s] {self.phase} {name}: {display}"
        if journal:
            journal.usage["stdout_bytes"] += len(line.encode()) + 1
            journal.audit_event("checkpoint", name, payload=detail,
                                response_bytes=len(line.encode()) + 1)
        try:
            print(line, flush=True)
        except OSError as error:
            if journal:
                journal.error(error)

    def record_observation(self, feedback, observation) -> None:
        if getattr(self, "journal", None):
            self.journal.observation(feedback, observation)

    def observe_feedback(self, guard, feedback, *, now=None):
        observation = None
        try:
            observation = guard.observe(feedback, time.time() if now is None else now)
            return observation
        except ConfirmedHealthTrip as error:
            observation = {"t_unix": guard.last_stamp, "healthy": False,
                           "faults": str(error).split("; ")}
            raise
        finally:
            self.record_observation(feedback, observation)

    def request(self, path: str, body: dict[str, Any] | None = None) -> Any:
        journal = getattr(self, "journal", None)
        if journal:
            journal.usage["http_reads" if body is None else "http_writes"] += 1
        request_started, succeeded = time.monotonic(), False
        try:
            result = _request(
                self.base, path, json_body=body,
                timeout=8.0 if body is not None else 5.0,
            )
            succeeded = True
        except Exception:
            if journal:
                journal.usage["http_request_errors"] += 1
            raise
        finally:
            if journal:
                journal.request_timing(path, request_started, write=body is not None, succeeded=succeeded)
        if journal:
            journal.response(path, body, result)
        return result

    def communication_mark(self, label: str) -> dict[str, Any]:
        """Annotate the existing passive recorder without touching the bus."""
        try:
            reply = self.request("/api/telemetry", {
                "action": "mark", "label": label,
                "data": {"trial": self.output_dir.name, "phase": self.phase},
            })
            if not isinstance(reply, dict) or not reply.get("ok"):
                raise RuntimeError(f"marker refused: {reply}")
            self.communication_capture["markers"][label] = reply
            return reply
        except Exception as error:
            self.communication_capture["errors"].append(f"{label}: {error}")
            return {}

    def start_communication_capture(self) -> None:
        """Reuse the service recording, including setup and later recovery."""
        try:
            state = self.request("/api/telemetry")
            self.communication_capture["start"] = state
            if not isinstance(state, dict) or not state.get("communication_capture"):
                raise RuntimeError("robot runtime does not capture raw communication")
            if not state.get("active"):
                state = self.request("/api/telemetry", {
                    "action": "start", "label": self.output_dir.name,
                })
                self.communication_capture["start"] = state
            if not isinstance(state, dict) or not state.get("active"):
                raise RuntimeError(f"recording unavailable: {state}")
            self.communication_mark("run_begin")
        except Exception as error:
            self.communication_capture["errors"].append(str(error))
        self.event("communication_capture_started", self.communication_capture)

    def collect_communication_capture(self) -> None:
        """Copy the exact trial marker range; keep full source logs on the robot."""
        self.timing_phase("camera_evidence")
        markers = self.communication_capture["markers"]
        # A deferred copy must not extend the physical experiment with idle
        # time. Even an invalid recorded end is retained and reported below.
        marker = (markers["run_end"] if "run_end" in markers
                  else self.communication_mark("run_end"))
        try:
            marker_id = marker.get("marker_id") if isinstance(marker, dict) else None
            if not marker_id:
                raise RuntimeError("run_end marker missing; source logs retained on robot")
            query = "/api/telemetry?" + urllib.parse.urlencode({"marker_id": marker_id})
            state = self.request(query)
            deadline = time.monotonic() + 2.0
            while not state.get("marker_ack") and time.monotonic() < deadline:
                time.sleep(0.05)
                state = self.request(query)
            self.communication_capture["end"] = state
            self.communication_capture["source_paths"] = state.get("paths", [])
            end_ack = state.get("marker_ack") or {}
            self.communication_capture["end_marker_flushed"] = end_ack.get("marker_id") == marker_id
            if not self.communication_capture["end_marker_flushed"]:
                raise RuntimeError("end marker was not confirmed flushed; capture may be incomplete; "
                                   "source logs retained on robot, inspect marker acknowledgement")
            begin_id = (self.communication_capture["markers"].get("run_begin") or {}).get("marker_id")
            if not begin_id:
                raise RuntimeError("run_begin marker missing; source logs retained on robot")
            begin_state = self.request("/api/telemetry?" + urllib.parse.urlencode({"marker_id": begin_id}))
            begin_ack = begin_state.get("marker_ack") or {}
            if begin_ack.get("marker_id") != begin_id:
                raise RuntimeError("run_begin acknowledgement unavailable; source logs retained on robot")
            paths = end_ack.get("paths") or []
            first, last = begin_ack.get("path"), end_ack.get("path")
            if first not in paths or last not in paths or paths.index(first) > paths.index(last):
                raise RuntimeError("marker part order is unavailable; source logs retained on robot")
            paths = paths[paths.index(first):paths.index(last) + 1]
            self.communication_capture["range"] = {"from_marker": begin_id, "through_marker": marker_id,
                                                    "source_paths": paths}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for name in dict.fromkeys(Path(path).name for path in paths):
                download_started = time.monotonic()
                try:
                    bounds = {}
                    if name == Path(first).name:
                        bounds["from_marker"] = begin_id
                    if name == Path(last).name:
                        bounds["through_marker"] = marker_id
                    suffix = "?" + urllib.parse.urlencode(bounds) if bounds else ""
                    url = f"{self.base}/api/logs/{urllib.parse.quote(name)}{suffix}"
                    with opener.open(url, timeout=15.0) as response:
                        destination = self.output_dir / f"robot_{name}"
                        with destination.open("wb") as output:
                            while chunk := response.read(1024 * 1024):
                                output.write(chunk)
                    self.communication_capture["artifacts"].append(destination.name)
                    self.communication_capture.setdefault("downloads", []).append({
                        "artifact": destination.name, "bytes": destination.stat().st_size,
                        "actual_s": time.monotonic() - download_started, "bounds": bounds})
                except Exception as error:
                    self.communication_capture["errors"].append(f"{name}: {error}")
        except Exception as error:
            self.communication_capture["errors"].append(f"collect: {error}")
        self.event("communication_capture_collected", self.communication_capture)

    def snapshot(self, label: str) -> Path:
        frame, frame_unix_s = self.recorder.snapshot()
        path = self.output_dir / f"camera_{label}.jpg"
        if not cv2.imwrite(str(path), frame):
            raise RuntimeError(f"could not write {path}")
        self.event("camera_snapshot", {
            "label": label, "path": path.name, "frame_unix_s": frame_unix_s,
        })
        return path

    def sample(self, health_guard=None) -> dict[str, Any]:
        self.recorder.assert_live()
        feedback = self.request("/api/feedback")
        if health_guard is not None:
            self.observe_feedback(health_guard, feedback)
        if not isinstance(feedback, dict) or not feedback.get("ok"):
            raise RuntimeError(f"bad feedback: {feedback}")
        joints = feedback.get("joints") or []
        records = [item for item in joints if isinstance(item, dict)]
        live = int(feedback.get("live", len(records)) or 0)
        currents = [
            None if not isinstance(item, dict) else item.get("cur_a")
            for item in joints
        ]
        temperatures = [
            None if not isinstance(item, dict) else item.get("temp_c")
            for item in joints
        ]
        voltages = [
            None if not isinstance(item, dict) else item.get("volt")
            for item in joints
        ]
        degrees = [
            None if not isinstance(item, dict) else item.get("deg")
            for item in joints
        ]
        current_values = [abs(float(x)) for x in currents if x is not None]
        temperature_values = [float(x) for x in temperatures if x is not None]
        voltage_values = [float(x) for x in voltages if x is not None]
        metrics = {
            "live": live,
            "roll_deg": float(feedback.get("roll_deg", 0.0) or 0.0),
            "pitch_deg": float(feedback.get("pitch_deg", 0.0) or 0.0),
            "max_current_a": max(current_values or [0.0]),
            "bus_current_a": sum(current_values),
            "max_temp_c": max(temperature_values or [0.0]),
            "min_voltage_v": min(voltage_values or [99.0]),
        }
        self.telemetry.writerow([
            round(time.time(), 6), round(time.monotonic() - self.started, 3),
            self.phase, live, metrics["roll_deg"], metrics["pitch_deg"],
            json.dumps(feedback.get("gyro_dps") or []),
            round(metrics["max_current_a"], 4),
            round(metrics["bus_current_a"], 4),
            round(metrics["max_temp_c"], 1),
            round(metrics["min_voltage_v"], 2),
            json.dumps(degrees), json.dumps(currents),
            json.dumps(temperatures), json.dumps(voltages),
        ])
        self.telemetry_file.flush()
        return metrics

    def three_fresh_health_samples(self, *, require_armed: bool) -> list[dict[str, Any]]:
        samples: list[dict[str, Any]] = []
        timestamps: set[Any] = set()
        deadline = time.monotonic() + 8.0
        while len(samples) < 3 and time.monotonic() < deadline:
            robot = self.request("/api/robot")
            if not isinstance(robot, dict):
                time.sleep(0.15)
                continue
            servo = robot.get("servo") or {}
            stamp = servo.get("ts")
            if stamp in timestamps:
                time.sleep(0.12)
                continue
            timestamps.add(stamp)
            sample = {
                "ts": stamp,
                "live": int(servo.get("live", 0) or 0),
                "missing": servo.get("missing") or [],
                "max_temp_c": float(servo.get("max_temp_c", 0.0) or 0.0),
                "tripped": servo.get("tripped") or [],
                "armed": bool(robot.get("armed")),
                "activity": robot.get("activity"),
            }
            samples.append(sample)
            time.sleep(0.12)
        if len(samples) < 3:
            raise RuntimeError(f"could not obtain three fresh health samples: {samples}")
        # One dropped feedback read is expected bus telemetry noise.  Match
        # the robot-side emergency rule: a missing ID is actionable only
        # after three consecutive fresh samples.  Confirmed servo trips,
        # heat, and unexpected torque-off remain immediate failures.
        missing_samples = [
            sample for sample in samples
            if sample["live"] != 18 or sample["missing"]
        ]
        missing_confirmed = len(missing_samples) == len(samples)
        hot_samples = [
            sample for sample in samples
            if sample["max_temp_c"] >= self.args.temp_trip_c
        ]
        hot_confirmed = len(hot_samples) == len(samples)
        bad = [
            sample for sample in samples
            if sample["tripped"]
            or (require_armed and not sample["armed"])
        ]
        if missing_samples and not missing_confirmed:
            self.event("single_missing_feedback_tolerated", missing_samples)
        if missing_confirmed:
            bad.extend(missing_samples)
        if hot_samples and not hot_confirmed:
            self.event("isolated_temperature_sample_tolerated", hot_samples)
        if hot_confirmed:
            bad.extend(hot_samples)
        if bad:
            raise ConfirmedHealthTrip(
                f"health samples not clear: {samples}"
            )
        self.event("three_fresh_health_samples", samples)
        return samples

    def wait_job(self, label: str, timeout_s: float, *, health_guard=None) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        saw_running = False
        self.timing_phase("telemetry")
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            # The worker endpoint already includes demo progress and results.
            # The dashboard aggregate also scans every joint's pose and builds
            # plant/IMU/robot state again; health is sampled separately below.
            state = self.request("/api/calibrate")
            if not isinstance(state, dict):
                raise RuntimeError(f"invalid RL state: {state}")
            last = state
            robot = state.get("robot") or {}
            demo = robot.get("demo") or state.get("demo") or {}
            running = bool(state.get("running") or demo.get("running"))
            if running and not saw_running:
                self.timing_phase("controller_active")
            if getattr(self, "journal", None):
                self.journal.controller_progress(demo)
            saw_running = saw_running or running
            result = state.get("result")
            terminal = not running and (saw_running or result is not None)
            try:
                self.sample() if health_guard is None else self.sample(health_guard)
            except Exception as issue:
                if terminal and isinstance(result, dict):
                    # Keep the original fault type for hold versus hard-stop
                    # handling, without losing the receipt already observed.
                    issue.native_terminal_result = dict(result)
                    self.event(f"{label}_terminal_before_observation_error", result)
                raise
            if terminal:
                self.timing_phase("camera_evidence")
                self.event(f"{label}_terminal", result or state)
                return result if isinstance(result, dict) else {"ok": False, "error": "no result"}
            time.sleep(0.35)
        raise RuntimeError(f"{label} timed out; last state: {last}")

    def drive_stop_result(self, stop: Any, label: str, timeout_s: float,
                          *, observer_fault=None) -> dict[str, Any]:
        """Reuse a completed stop receipt; poll only when completion is unknown."""
        if isinstance(stop, dict) and stop.get("ok") is True and stop.get("active") is False:
            result = stop.get("result")
            if isinstance(result, dict) and isinstance(result.get("ok"), bool):
                return result
        if (isinstance(observer_fault, WorkspaceTrackingFault)
                and isinstance(stop, dict) and stop.get("ok") is True):
            # A failed tracker cannot become valid again in this recording.
            # Keep the original failed trial, but do not let its latch prevent
            # fresh camera/health checks and the already-requested stop receipt.
            guard = JobHealthGuard(temp_c=self.args.temp_trip_c,
                                   current_a=self.args.job_current_a,
                                   tilt_deg=self.args.job_tilt_deg)
            token = _STOP_TRACKING_FAULT.set(observer_fault)
            try:
                return self.wait_job(label, timeout_s, health_guard=guard)
            except Exception as issue:
                self.stop_monitored_job(issue)
                raise
            finally:
                _STOP_TRACKING_FAULT.reset(token)
        return self.wait_job(label, timeout_s)

    def pull_policy_logs(self, after_unix_s: float, prefix: str) -> list[str]:
        listing = self.request("/api/logs")
        entries = None
        if isinstance(listing, dict):
            entries = listing.get("logs") or listing.get("files")
        if not isinstance(entries, list):
            self.event("policy_log_list_unavailable", listing)
            return []
        selected = [
            item for item in entries
            if isinstance(item, dict)
            and str(item.get("name") or "").startswith(prefix)
            and float(item.get("mtime_unix", 0.0) or 0.0) >= after_unix_s - 1.0
        ]
        pulled = []
        for item in selected:
            name = str(item["name"])
            url = f"{self.base}/api/logs/{urllib.parse.quote(name)}"
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({})
            )
            with opener.open(url, timeout=15.0) as response:
                payload = response.read()
            destination = self.output_dir / f"robot_{name}"
            destination.write_bytes(payload)
            pulled.append(destination.name)
        self.event("policy_logs_pulled", pulled)
        return pulled

    def validate_walk_policy(self) -> dict[str, Any]:
        """Fail closed on the deploy contract before moving to stand."""
        try:
            role_file, walk = selected_walk_metadata(self.request)
        except ValueError as issue:
            raise RuntimeError(str(issue)) from issue
        if not isinstance(walk, dict):
            raise RuntimeError(f"walk policy metadata unavailable for role {role_file!r}")
        problems: list[str] = []
        if walk.get("joint_frame") != FRAME_ROBOT_ABS:
            problems.append(
                f"joint_frame={walk.get('joint_frame')!r}, expected "
                f"{FRAME_ROBOT_ABS!r}"
            )
        if walk.get("joint_contract") != JOINT_CONTRACT:
            problems.append(
                f"joint_contract={walk.get('joint_contract')!r}, expected "
                f"{JOINT_CONTRACT!r}"
            )
        obs_dim = tick_obs_width(walk)
        if obs_dim not in WALK_OBS_DIMS:
            problems.append(f"unsupported walk obs_dim={walk.get('obs_dim')!r}")
        selected = SimpleNamespace(meta=walk)
        training_hz = None
        try:
            training_hz = policy_training_hz(selected)
        except ValueError as issue:
            problems.append(str(issue))
        # Reuse the controller's legacy band only when the stamp is absent;
        # a malformed explicit stamp remains a refusal, never a quiet fallback.
        if self.args.speed_m_s > .08 and any(key not in walk for key in (
                "walk_speed_min_m_s", "walk_speed_max_m_s")):
            problems.append("speed above 0.08 m/s requires explicit trained speed min/max metadata")
        for key in ("walk_speed_min_m_s", "walk_speed_max_m_s"):
            if key in walk:
                try:
                    if isinstance(walk[key], bool):
                        raise ValueError
                    value = float(walk[key])
                    if not math.isfinite(value) or value <= 0:
                        raise ValueError
                except (TypeError, ValueError, OverflowError):
                    problems.append(f"{key} is invalid")
        speed_min, speed_max = _policy_walk_speed_band(selected)
        if ("walk_speed_max_m_s" in walk and not problems
                and float(walk["walk_speed_max_m_s"]) < speed_min):
            problems.append("trained walk speed band is reversed")
        if not speed_min <= self.args.speed_m_s <= speed_max:
            problems.append(
                f"requested {self.args.speed_m_s} m/s is outside controller "
                f"band [{speed_min}, {speed_max}]"
            )
        if obs_dim in WALK_PHASE_OBS_DIMS:
            try:
                phase_hz = float(walk["phase_hz"])
            except (KeyError, TypeError, ValueError):
                problems.append("phase-clock policy has no valid phase_hz")
            else:
                if not math.isfinite(phase_hz) or phase_hz <= 0.0:
                    problems.append("phase-clock policy phase_hz is not positive")
        if obs_dim in (75, 81):
            if walk.get("walk_yaw_cmd") is not True:
                problems.append(f"obs-{obs_dim} policy has no yaw-command stamp")
            if not isinstance(walk.get("walk_phase_run_on_yaw"), bool):
                problems.append(
                    f"obs-{obs_dim} policy has no explicit yaw-clock stamp")
        if obs_dim == 81:
            if walk.get("architecture") != ARCH_DUAL_GRU:
                problems.append("obs-81 policy is not a dual_gru export")
            if list(walk.get("mode_onehot_order") or []) != list(
                    MODE_ONEHOT_ORDER):
                problems.append("obs-81 policy has the wrong mode-onehot order")
        self.event("walk_policy_contract", {
            "walk": walk, "problems": problems, "policy_hz": training_hz,
            "role_file": role_file, "tick_obs_dim": obs_dim,
            "effective_speed_band_m_s": [speed_min, speed_max],
            "controller_default_speed_fields": [key for key in (
                "walk_speed_min_m_s", "walk_speed_max_m_s") if key not in walk],
        })
        if problems:
            raise RuntimeError("walk policy contract refused: " + "; ".join(problems))
        return walk

    def stand_walk_ready(self) -> None:
        self.phase = "stand_walk_ready"
        self.validate_walk_policy()
        pose = self.request("/api/pose")
        degrees = pose.get("degrees") if isinstance(pose, dict) else None
        if not isinstance(degrees, list) or len(degrees) != 18:
            raise RuntimeError(f"pose unavailable: {pose}")
        max_abs_deg = max(
            abs(float(value)) for value in degrees if value is not None
        )
        if max_abs_deg > 6.0:
            if self.args.resume_walk_ready:
                preflight = self.request("/api/rl/preflight?mode=walk")
                self.event("resume_walk_ready_preflight", preflight)
                if not isinstance(preflight, dict) or not preflight.get("ok"):
                    raise RuntimeError(
                        "non-zero resume pose is not verified walk-ready: "
                        f"{preflight}"
                    )
            elif self.args.acquire_current:
                self.event(
                    "safe_start_acquisition_requested",
                    {"max_abs_joint_deg": round(max_abs_deg, 2)},
                )
            else:
                raise RuntimeError(
                    f"start is not verified logical zero: {degrees}"
                )
        self.three_fresh_health_samples(
            require_armed=self.args.keep_current_walk_ready
        )
        self.snapshot(
            ("resume_walk_ready" if self.args.resume_walk_ready
             else "current_preflight" if max_abs_deg > 6.0
             else "zero_preflight")
        )
        self.motion_started = True
        if self.args.keep_current_walk_ready:
            if not self.args.resume_walk_ready:
                raise RuntimeError(
                    "--keep-current-walk-ready requires --resume-walk-ready"
                )
            self.event("stand_reused", "armed, verified walk-ready pose")
        else:
            if self.args.tuck_recovery:
                reply = self.request("/api/standup", {
                    "mode": "tuck", "direction": "up", "speed": 1.0,
                    "torque": 700, "force": True,
                })
                self.event("tuck_recovery_start", reply)
                if not isinstance(reply, dict) or not reply.get("ok"):
                    raise RuntimeError(f"tuck recovery refused: {reply}")
                result = self.wait_job("tuck_recovery", 90.0)
                if not result.get("ok"):
                    raise RuntimeError(f"tuck recovery failed: {result}")
                self.snapshot("after_tuck_recovery")
            stand_body: dict[str, Any] = {}
            if self.args.learned_rise:
                stand_body = {
                    "learned": True,
                    "tilt_trip_deg": self.args.learned_rise_tilt_trip_deg,
                }
            reviewed = reviewed_standup_payload(self.args, "up")
            reply = self.request("/api/standup" if reviewed else "/api/rl/stand",
                                 reviewed or stand_body)
            self.event("stand_start", reply)
            if not isinstance(reply, dict) or not reply.get("ok"):
                raise RuntimeError(f"stand refused: {reply}")
            result = self.wait_job("stand", self.args.job_timeout_s if reviewed else 45.0)
            if not result.get("ok"):
                # The stand endpoint applies a strict <=5 deg *start-pose*
                # check before running the learned stance policy.  A guarded
                # tuck recovery can finish a fraction outside that diagnostic
                # threshold while still satisfying the deployment walk
                # preflight's independently defined, hardware-tested envelope.
                # Accept only that exact non-motion refusal, and only after a
                # fresh preflight says the present pose is walk-ready.  Every
                # motion/current/thermal/fault failure still stops here.
                error = str(result.get("error") or "")
                verification_only = (
                    reviewed is None and "walk-ready start failed verification" in error
                )
                post = (self.request("/api/rl/preflight?mode=walk")
                        if verification_only else None)
                if (verification_only and isinstance(post, dict)
                        and post.get("ok")):
                    self.event("stand_start_verification_accepted", {
                        "stand_result": result,
                        "walk_preflight": post,
                    })
                else:
                    raise RuntimeError(f"stand failed: {result}")
            if self.args.learned_rise and result.get("stood") is not True:
                raise RuntimeError(
                    f"learned rise did not finish standing: {result}"
                )
        preflight = self.request("/api/rl/preflight?mode=walk")
        self.event("walk_preflight", preflight)
        if not isinstance(preflight, dict) or not preflight.get("ok"):
            raise RuntimeError(f"walk-ready preflight failed: {preflight}")
        self.three_fresh_health_samples(require_armed=True)
        self.snapshot("walk_ready")

    def timed_leg(self, name: str) -> None:
        unit_x, unit_y = DIRECTIONS[name]
        vx = unit_x * self.args.speed_m_s
        vy = unit_y * self.args.speed_m_s
        self.phase = f"walk_{name}"
        self.event("walk_request", {
            "vx_m_s": vx, "vy_m_s": vy,
            "duration_s": self.args.duration_s, "yaw_command": 0.0,
        })
        started_unix_s = time.time()
        reply = self.request("/api/rl/walk", {
            "vx": vx, "vy": vy, "duration_s": self.args.duration_s,
            "rot60": True,
        })
        if not isinstance(reply, dict) or not reply.get("ok"):
            raise RuntimeError(f"walk {name} refused: {reply}")
        result = self.wait_job(name, self.args.duration_s + 20.0)
        logs = self.pull_policy_logs(started_unix_s, "rl_walk_")
        entry = {
            "phase": name, "request": {"vx": vx, "vy": vy},
            "result": result, "robot_logs": logs,
        }
        self.results.append(entry)
        self.snapshot(f"after_{name}")
        if not result.get("ok"):
            raise RuntimeError(f"walk {name} failed: {result}")
        self.three_fresh_health_samples(require_armed=True)

    def drive_start_payload(
            self, *, active_duration_s: float | None = None) -> dict[str, Any]:
        self._drive_command_owner = uuid.uuid4().hex
        payload = {"vx": 0.0, "vy": 0.0, "wz": 0.0, "dh": 0.0,
                   "command_owner": self._drive_command_owner}
        if active_duration_s is not None:
            # Enforced by the board from first learned-walk engagement;
            # host polling remains supervision/evidence.
            payload["active_duration_s"] = active_duration_s
        alpha = getattr(self.args, "velocity_filter_alpha", None)
        if alpha is not None:
            payload["velocity_filter_alpha"] = alpha
        hold_mode = getattr(self.args, "drive_hold_mode", None)
        if hold_mode is not None:
            payload["hold_mode"] = hold_mode
        return payload

    def drive_leg(self, name: str) -> None:
        """Run one cardinal leg at the selected policy's declared cadence."""
        unit_x, unit_y = DIRECTIONS[name]
        vx = unit_x * self.args.speed_m_s
        vy = unit_y * self.args.speed_m_s
        self.phase = f"drive_{name}"
        started_unix_s = time.time()
        started_monotonic_s = time.monotonic()
        reply = self.request(
            "/api/rl/drive/start",
            self.drive_start_payload(active_duration_s=self.args.duration_s),
        )
        self.event("drive_start", reply)
        if not isinstance(reply, dict) or not reply.get("ok"):
            raise RuntimeError(f"drive start refused: {reply}")
        samples = 0
        stop: Any = None
        command_started_s = time.monotonic()
        activation_s: float | None = None
        activation_unix_s: float | None = None
        last_live_t: float | None = None
        last_live_advanced_s: float | None = None
        duration_details: dict[str, Any] = {}
        loop_error: Exception | None = None
        server_cap_candidate: dict[str, Any] | None = None
        ready_for_command = False
        try:
            startup_deadline = command_started_s + 8.0
            self.event("walk_request", {
                "vx_m_s": vx, "vy_m_s": vy,
                "duration_s": self.args.duration_s,
                "yaw_command": 0.0, "transport": "drive",
                "duration_basis": "confirmed_active_walk_wall_time",
                "startup_timeout_s": 8.0,
            })
            while (activation_s is None
                   or time.monotonic() - activation_s < self.args.duration_s):
                self.recorder.assert_live()
                if activation_s is None and time.monotonic() >= startup_deadline:
                    raise RuntimeError("drive did not engage within 8 seconds")
                response = self.request("/api/rl/drive/cmd", {
                    # Loading/warmup can delay this reply beyond the command
                    # lease. Keep it neutral until the live loop is waiting.
                    "vx": vx if ready_for_command else 0.0,
                    "vy": vy if ready_for_command else 0.0,
                    "wz": 0.0, "dh": 0.0,
                    "command_owner": self._drive_command_owner,
                })
                now = time.monotonic()
                elapsed_active_s = (now - activation_s
                                    if activation_s is not None else None)
                server_cap_complete = (
                    activation_s is not None
                    and response.get("active") is False
                    and elapsed_active_s is not None
                    and elapsed_active_s >= self.args.duration_s - 0.25
                ) if isinstance(response, dict) else False
                if server_cap_complete:
                    server_cap_candidate = {
                        "host_elapsed_active_s": elapsed_active_s,
                        "response": response,
                    }
                    break
                if (not isinstance(response, dict) or not response.get("ok")
                        or response.get("active") is not True):
                    raise RuntimeError(f"drive command refused or session ended: {response}")
                if activation_s is None and now >= startup_deadline:
                    raise RuntimeError("drive did not engage within 8 seconds")
                live = response.get("live") or {}
                if isinstance(response.get("live"), dict):
                    self.event("drive_live", response["live"])
                if live.get("stopping"):
                    raise RuntimeError(f"controller stopped during drive: {live}")
                if (not ready_for_command
                        and live.get("waiting_for_drive_command") is True
                        and live.get("model") == "waiting"
                        and live.get("walk_arming") is False):
                    ready_for_command = True
                    self.event("drive_ready_for_command", live)
                try:
                    live_t = float(live.get("t_s"))
                except (TypeError, ValueError):
                    live_t = float("nan")
                advanced = (math.isfinite(live_t)
                            and (last_live_t is None or live_t > last_live_t))
                if advanced:
                    last_live_t = live_t
                    last_live_advanced_s = now
                # Judge progress using this reply, including a delayed reply
                # whose controller clock has advanced since the previous one.
                if (activation_s is not None and last_live_advanced_s is not None
                        and now - last_live_advanced_s > 0.6):
                    raise RuntimeError("drive live progress stopped advancing")
                # live.t_s is a rounded policy clock, used only as a progress
                # marker. The duration itself uses this host's monotonic clock.
                engaged = (live.get("model") == "walk"
                           and live.get("walk_has_engaged") is True
                           and live.get("learned_policy_active") is True
                           and live.get("walk_arming") is False)
                try:
                    command_matches = all(
                        abs(float(live[key]) - expected) <= 0.00051
                        for key, expected in (("vx_cmd", vx), ("vy_cmd", vy),
                                              ("wz_cmd", 0.0)))
                except (KeyError, TypeError, ValueError):
                    command_matches = False
                if activation_s is None:
                    if ready_for_command and advanced and engaged and command_matches:
                        activation_s = now
                        activation_unix_s = time.time()
                        self.event("drive_walk_activated", {
                            "activation_unix_s": activation_unix_s,
                            "activation_monotonic_s": activation_s,
                            "startup_duration_s": now - started_monotonic_s,
                            "live": live,
                        })
                elif not engaged or not command_matches:
                    raise RuntimeError(f"drive activation or command changed: {live}")
                samples += 1
                time.sleep(0.05)
        except Exception as error:
            loop_error = error
            self.event("drive_command_error", str(error))
        finally:
            stop_requested_s = time.monotonic()
            duration_details = {
                "requested_active_duration_s": self.args.duration_s,
                "activation_unix_s": activation_unix_s,
                "activation_monotonic_s": activation_s,
                "startup_duration_s": (activation_s - started_monotonic_s
                                       if activation_s is not None else None),
                "command_duration_s": stop_requested_s - command_started_s,
                "confirmed_active_window_s": (stop_requested_s - activation_s
                                              if activation_s is not None else 0.0),
                "duration_basis": "host_wall_time_since_confirmed_walk",
            }
            self.event("drive_duration", duration_details)
            try:
                stop = self.request("/api/rl/drive/stop", {})
                self.event("drive_stop", stop)
            except Exception as error:
                self.event("drive_stop_error", str(error))
                if loop_error is None:
                    loop_error = error
        try:
            result = self.drive_stop_result(stop, name, 25.0, observer_fault=loop_error)
        except Exception as error:
            self.event("drive_terminal_error", str(error))
            observed_result = getattr(error, "native_terminal_result", None)
            result = (observed_result if isinstance(observed_result, dict) else
                      {"ok": False, "error": f"terminal result unavailable: {error}"})
            if loop_error is None:
                loop_error = error
        expected_cap_end = (
            f"active walk cap {self.args.duration_s:g}s reached")
        try:
            duration_limit_matches = math.isclose(
                float(result.get("active_duration_limit_s")),
                float(self.args.duration_s), rel_tol=0.0, abs_tol=1e-9)
            active_wall_time_s = float(result.get("active_wall_time_s"))
        except (AttributeError, TypeError, ValueError):
            duration_limit_matches = False
            active_wall_time_s = float("nan")
        duration_evidence_matches = (
            isinstance(result, dict)
            and result.get("ok") is True
            and result.get("ended") in (expected_cap_end, "stopped")
            and duration_limit_matches
            and math.isfinite(active_wall_time_s)
            and active_wall_time_s >= self.args.duration_s
            and active_wall_time_s <= (
                self.args.duration_s + DRIVE_ACTIVE_OVERRUN_TOLERANCE_S)
        )
        duration_detail = {
            **(server_cap_candidate or {}),
            "accepted_active_duration_range_s": [
                self.args.duration_s,
                self.args.duration_s + DRIVE_ACTIVE_OVERRUN_TOLERANCE_S,
            ],
            "result": result,
        }
        if duration_evidence_matches and result.get("ended") == expected_cap_end:
            self.event("drive_server_duration_limit_observed", duration_detail)
        elif duration_evidence_matches:
            self.event("drive_host_duration_stop_confirmed", duration_detail)
        else:
            error = RuntimeError(
                "drive ended without matching controller-side active-duration "
                "evidence inside the accepted wall-clock range "
                f"[{self.args.duration_s:g}, "
                f"{self.args.duration_s + DRIVE_ACTIVE_OVERRUN_TOLERANCE_S:g}] "
                f"seconds: {result}")
            self.event("drive_server_duration_limit_mismatch", duration_detail)
            if loop_error is None:
                loop_error = error
        try:
            logs = self.pull_policy_logs(started_unix_s, "rl_drive_")
        except Exception as error:
            self.event("drive_log_pull_error", str(error))
            logs = []
            if loop_error is None:
                loop_error = error
        self.results.append({
            "phase": name,
            "transport": "drive_combined_snapshot",
            "request": {"vx": vx, "vy": vy},
            "command_samples": samples,
            **duration_details,
            "actual_engaged_duration_s": (
                active_wall_time_s if math.isfinite(active_wall_time_s) else None
            ),
            "last_live_t_s": last_live_t,
            "stop": stop,
            "result": result,
            "robot_logs": logs,
            "trial_error": str(loop_error) if loop_error is not None else None,
        })
        try:
            self.snapshot(f"after_{name}")
        except Exception:
            if loop_error is None:
                raise
        if loop_error is not None:
            raise loop_error
        self.three_fresh_health_samples(require_armed=True)

    def direction_course(self) -> None:
        self.phase = "direction_course"
        started_unix_s = time.time()
        reply = self.request("/api/rl/drive/start", self.drive_start_payload())
        self.event("course_start", reply)
        if not isinstance(reply, dict) or not reply.get("ok"):
            raise RuntimeError(f"drive start refused: {reply}")
        segment_results = []
        try:
            for name in COURSE:
                unit_x, unit_y = DIRECTIONS[name]
                vx = unit_x * self.args.speed_m_s
                vy = unit_y * self.args.speed_m_s
                self.event("course_segment", {
                    "name": name, "vx_m_s": vx, "vy_m_s": vy,
                    "seconds": self.args.course_segment_s, "wz": 0.0,
                })
                deadline = (
                    time.monotonic()
                    + self.args.course_segment_s
                    + DRIVE_STARTUP_ALLOWANCE_S
                )
                samples = 0
                segment_start_t_s: float | None = None
                segment_end_t_s: float | None = None
                reached_active_duration = False
                while time.monotonic() < deadline:
                    self.recorder.assert_live()
                    response = self.request("/api/rl/drive/cmd", {
                        "vx": vx, "vy": vy, "wz": 0.0, "dh": 0.0,
                        "command_owner": self._drive_command_owner,
                    })
                    if not isinstance(response, dict) or not response.get("ok"):
                        raise RuntimeError(f"drive command refused: {response}")
                    live = response.get("live") or {}
                    if isinstance(response.get("live"), dict):
                        self.event("drive_live", response["live"])
                    samples += 1
                    try:
                        candidate_t_s = float(live.get("t_s"))
                    except (TypeError, ValueError):
                        candidate_t_s = math.nan
                    if math.isfinite(candidate_t_s):
                        if segment_start_t_s is None:
                            segment_start_t_s = candidate_t_s
                        segment_end_t_s = candidate_t_s
                        if (
                            segment_end_t_s - segment_start_t_s
                            >= self.args.course_segment_s
                        ):
                            reached_active_duration = True
                            break
                    time.sleep(0.05)
                if not reached_active_duration:
                    active_s = (
                        None
                        if segment_start_t_s is None or segment_end_t_s is None
                        else segment_end_t_s - segment_start_t_s
                    )
                    raise RuntimeError(
                        f"course segment {name} did not reach "
                        f"{self.args.course_segment_s:.1f}s active within "
                        f"{self.args.course_segment_s + DRIVE_STARTUP_ALLOWANCE_S:.1f}s "
                        f"wall time (active={active_s!r})"
                    )
                segment_results.append({
                    "name": name,
                    "samples": samples,
                    "command_samples": samples,
                    "active_s": segment_end_t_s - segment_start_t_s,
                })
        finally:
            stop = self.request("/api/rl/drive/stop", {})
            self.event("course_stop", stop)
        result = self.drive_stop_result(stop, "course", 20.0)
        logs = self.pull_policy_logs(started_unix_s, "rl_drive_")
        self.results.append({
            "phase": "course", "segments": segment_results, "result": result,
            "robot_logs": logs,
        })
        self.snapshot("after_course")
        if not result.get("ok"):
            raise RuntimeError(f"direction course failed: {result}")
        self.three_fresh_health_samples(require_armed=True)

    def joystick_response(self) -> None:
        """Run the fixed 20 s joystick-response panel in one drive session."""
        self.phase = "joystick_response"
        started_unix_s = time.time()
        command_path = self.output_dir / "joystick_commands.csv"
        command_file = command_path.open("w", newline="")
        commands = csv.writer(command_file)
        commands.writerow([
            "unix_s", "elapsed_s", "phase", "phase_elapsed_s",
            "vx_cmd", "vy_cmd", "wz_cmd", "model", "vx_ref",
            "vy_ref", "wz_ref", "roll_deg", "pitch_deg",
            "max_current_a", "learned_policy_active", "walk_has_engaged",
            "stopping", "live_t_s",
        ])
        reply = self.request("/api/rl/drive/start", self.drive_start_payload())
        self.event("joystick_response_start", reply)
        if not isinstance(reply, dict) or not reply.get("ok"):
            command_file.close()
            raise RuntimeError(f"drive start refused: {reply}")

        sequence = JOYSTICK_RESPONSE_SEQUENCE
        start_phase = getattr(self.args, "joystick_start_phase", None)
        if start_phase:
            start_index = next(
                index for index, item in enumerate(sequence)
                if item[0] == start_phase
            )
            sequence = sequence[start_index:]
        segment_results: list[dict[str, Any]] = []
        stop: Any = None
        try:
            for name, duration_s, vx, vy, wz in sequence:
                self.phase = name
                self.event("joystick_phase_start", {
                    "duration_s": duration_s, "vx": vx, "vy": vy,
                    "wz": wz,
                })
                segment_wall_start = time.monotonic()
                segment_live_start: float | None = None
                segment_live_end: float | None = None
                first_hold_wall_s: float | None = None
                samples = 0
                deadline = (
                    segment_wall_start + duration_s
                    + (DRIVE_STARTUP_ALLOWANCE_S if not segment_results else 1.0)
                )
                while time.monotonic() < deadline:
                    sent_monotonic = time.monotonic()
                    response = self.request("/api/rl/drive/cmd", {
                        "vx": vx, "vy": vy, "wz": wz, "dh": 0.0,
                        "command_owner": self._drive_command_owner,
                    })
                    if not isinstance(response, dict) or not response.get("ok"):
                        raise RuntimeError(f"drive command refused: {response}")
                    self.recorder.assert_live()
                    live = response.get("live") or {}
                    try:
                        live_t_s = float(live.get("t_s"))
                    except (TypeError, ValueError):
                        live_t_s = math.nan
                    if math.isfinite(live_t_s):
                        if segment_live_start is None:
                            segment_live_start = live_t_s
                        segment_live_end = live_t_s
                    phase_elapsed_s = (
                        0.0 if segment_live_start is None or segment_live_end is None
                        else segment_live_end - segment_live_start
                    )
                    commands.writerow([
                        round(time.time(), 6),
                        round(time.monotonic() - self.started, 6), name,
                        round(phase_elapsed_s, 6), vx, vy, wz,
                        live.get("model"), live.get("vx_ref"),
                        live.get("vy_ref"), live.get("wz_ref"),
                        live.get("roll_deg"), live.get("pitch_deg"),
                        live.get("max_current_a"),
                        live.get("learned_policy_active"),
                        live.get("walk_has_engaged"), live.get("stopping"),
                        live.get("t_s"),
                    ])
                    command_file.flush()
                    samples += 1
                    if (
                        vx == 0.0 and vy == 0.0 and wz == 0.0
                        and first_hold_wall_s is None
                        and live.get("model") == "hold"
                    ):
                        first_hold_wall_s = sent_monotonic - segment_wall_start
                    if phase_elapsed_s >= duration_s:
                        break
                    time.sleep(max(0.0, 0.1 - (time.monotonic() - sent_monotonic)))
                active_s = (
                    None if segment_live_start is None or segment_live_end is None
                    else segment_live_end - segment_live_start
                )
                if active_s is None or active_s < duration_s:
                    raise RuntimeError(
                        f"joystick phase {name} did not reach {duration_s:.1f}s "
                        f"active time (active={active_s!r})"
                    )
                result = {
                    "name": name, "duration_s": duration_s,
                    "active_s": active_s, "samples": samples,
                    "vx": vx, "vy": vy, "wz": wz,
                    "neutral_to_hold_observed_s": first_hold_wall_s,
                }
                segment_results.append(result)
                self.event("joystick_phase_complete", result)
        finally:
            command_file.close()
            stop = self.request("/api/rl/drive/stop", {})
            self.event("joystick_response_stop", stop)

        result = self.drive_stop_result(stop, "joystick_response", 25.0)
        logs = self.pull_policy_logs(started_unix_s, "rl_drive_")
        self.results.append({
            "phase": "joystick_response",
            "transport": "drive",
            "heartbeat_hz": 10.0,
            "segments": segment_results,
            "stop": stop,
            "result": result,
            "robot_logs": logs,
            "command_log": command_path.name,
        })
        self.snapshot("after_joystick_response")
        if not result.get("ok"):
            raise RuntimeError(f"joystick response failed: {result}")
        self.three_fresh_health_samples(require_armed=True)

    def continue_reviewed_lower(self, result: dict, reviewed: dict | None, *, clock=time) -> dict:
        """Own a retained STEP hold through one explicitly enabled continuation.

        Only the native alignment-timeout receipt admits this path. The native
        controller independently proves all acknowledged goal counts and owns
        the remaining path; the runner never infers a pose from encoders.
        """
        if not getattr(self.args, "continue_held_lower", False):
            return result
        expected = reviewed_standup_payload(self.args, "down")
        if reviewed is None or reviewed != expected:
            raise ValueError("held lower continuation requires the reviewed lower payload")
        signature = (
            result.get("ok") is False
            and result.get("mode") == reviewed["mode"]
            and result.get("direction") == "down"
            and result.get("alignment_verified") is False
            and result.get("limped") is False
            and result.get("motion_state") == "unverified"
            and not result.get("aborted")
            and re.fullmatch(
                re.escape(reviewed["mode"]) + r" align arrival unverified after [0-9]+\.[0-9]+s; last goal retained, motion unverified",
                str(result.get("error") or "")) is not None
        )
        if not signature:
            return result
        self.motion_started = True  # own the retained loaded hold, even with no worker
        guard = JobHealthGuard(temp_c=self.args.temp_trip_c,
                               current_a=self.args.job_current_a,
                               tilt_deg=self.args.job_tilt_deg)
        try:
            self.event("lower_continuation_assessment_started", {"required_elapsed_s": 30.0, "result": result})
            started = clock.monotonic()
            healthy_streak = 0
            while True:
                self.recorder.assert_live()
                try:
                    feedback = self.request("/api/feedback")
                except Exception as error:
                    feedback = {"ok": False, "error": str(error)}
                observation = self.observe_feedback(guard, feedback, now=clock.time())
                robot = self.request("/api/robot")
                if isinstance(robot, dict) and (robot.get("servo") or {}).get("tripped"):
                    raise ConfirmedHealthTrip("controller thermal latch during held lower assessment")
                if (not isinstance(robot, dict)
                        or (robot.get("demo") or {}).get("running") is not False
                        or robot.get("armed") is not True):
                    raise RuntimeError("held lower assessment requires a stopped worker and armed support")
                elapsed = clock.monotonic() - started
                if elapsed >= 30.0:
                    healthy_streak = (healthy_streak + 1 if observation is not None
                                      and observation["healthy"] and observation["live"] == 18 else 0)
                    if healthy_streak == 3:
                        break
                    if elapsed >= 38.0:
                        raise TelemetryLost("held lower assessment lacks three fresh healthy armed 18-ID samples")
                clock.sleep(min(0.2, 30.0 - elapsed) if elapsed < 30.0 else 0.2)
            self.recorder.assert_live()
            payload = dict(reviewed, force=True, continue_held=True)
            self.event("lower_continuation_request", {"elapsed_s": elapsed, "body": payload})
            reply = self.request("/api/standup", payload)
            self.event("lower_continuation_start", reply)
            if not isinstance(reply, dict) or reply.get("ok") is not True:
                raise RuntimeError(f"lower continuation refused: {reply}")
            continued = self.wait_job("lower_continuation", self.args.job_timeout_s, health_guard=guard)
            if continued.get("ok") is not True:
                raise RuntimeError(f"lower continuation failed: {continued}")
            return continued
        except Exception as issue:
            self.stop_monitored_job(issue)
            issue.runner_stop_handled = True
            raise

    def planned_lower(self) -> None:
        self.phase = "planned_lower"
        learned_lower = self.args.learned_rise
        reviewed = reviewed_standup_payload(self.args, "down")
        # A reviewed STEP variant owns its entry checks in /api/standup. The
        # generic lower-role envelope and full-speed re-settle belong only to
        # the existing default route, not this explicitly selected transition.
        lower_preflight = None
        if reviewed is None:
            lower_preflight = self.request("/api/rl/preflight?mode=lower")
            self.event("lower_preflight", lower_preflight)
        if reviewed is None and (not isinstance(lower_preflight, dict)
                                 or not lower_preflight.get("ok")):
            if learned_lower:
                raise RuntimeError(
                    f"learned lower preflight refused; no STEP re-settle: "
                    f"{lower_preflight}"
                )
            # A drive stop hands off to the learned hold policy, whose quiet
            # pose can be a few tenths outside the STEP lower's walk-ready
            # envelope.  Re-settle through the established STEP stand route
            # before lowering instead of forcing lower from an arbitrary gait
            # phase.
            self.event("lower_walk_ready_resettle_requested", lower_preflight)
            stand_reply = self.request("/api/rl/stand", {})
            self.event("lower_resettle_start", stand_reply)
            if (not isinstance(stand_reply, dict)
                    or not stand_reply.get("ok")):
                raise RuntimeError(
                    f"lower re-settle stand refused: {stand_reply}"
                )
            stand_result = self.wait_job("lower_resettle", 45.0)
            if not stand_result.get("ok"):
                error = str(stand_result.get("error") or "")
                verification_only = (
                    "walk-ready start failed verification" in error
                )
                post = (self.request("/api/rl/preflight?mode=lower")
                        if verification_only else None)
                if (verification_only and isinstance(post, dict)
                        and post.get("ok")):
                    self.event("lower_resettle_verification_accepted", {
                        "stand_result": stand_result,
                        "lower_preflight": post,
                    })
                else:
                    raise RuntimeError(
                        f"lower re-settle stand failed: {stand_result}"
                    )
            lower_preflight = self.request("/api/rl/preflight?mode=lower")
            self.event("lower_preflight_after_resettle", lower_preflight)
            if (not isinstance(lower_preflight, dict)
                    or not lower_preflight.get("ok")):
                raise RuntimeError(
                    f"lower preflight still failed after re-settle: "
                    f"{lower_preflight}"
                )
        reply = self.request(
            "/api/standup" if reviewed else "/api/rl/lower",
            reviewed or ({"learned": True} if learned_lower else {}))
        self.event("lower_start", reply)
        if not isinstance(reply, dict) or not reply.get("ok"):
            raise RuntimeError(f"lower refused: {reply}")
        result = self.wait_job("lower", self.args.job_timeout_s if reviewed else 45.0)
        result = self.continue_reviewed_lower(result, reviewed)
        if not result.get("ok"):
            raise RuntimeError(f"lower failed: {result}")
        # A timed worker completing does not establish foot contact or a
        # supported landing. Preserve its output; ordinary completion does not
        # authorize dropping torque. Confirmed-fault stops remain unchanged.
        completion = {
            "phase": self.phase, "learned": learned_lower, "result": result,
            "landing_verified": False, "limp_requested": False,
        }
        self.results.append(completion)
        self.event("planned_lower_complete", completion)
        self.motion_started = False
        self.completed = True

    def write_summary(self, *, error: str | None = None) -> dict | None:
        if getattr(self, "journal", None) and self.journal.final_result is not None:
            return self.journal.final_result
        policy_issues = []
        policies = actual_policies(self.results, self.output_dir, issues=policy_issues)
        execution_ok = error is None and self.completed
        engaged_durations = [
            float(result["actual_engaged_duration_s"])
            for result in self.results
            if result.get("actual_engaged_duration_s") is not None
        ]
        summary = {
            # Compatibility field for existing Robot Lab importers.  This is
            # runner completion, not a claim that commanded chassis motion was
            # achieved.  The explicit records below prevent a clean transport
            # run from being mistaken for locomotion acceptance.
            "ok": execution_ok,
            "execution": {
                "ok": execution_ok,
                "scope": "guarded_runner",
                "meaning": (
                    "ok is true only when the bounded runner completed its "
                    "requested control and safety sequence without a retained "
                    "runner error."
                ),
            },
            "locomotion_assessment": {
                "status": (
                    "requires_evidence_review" if execution_ok
                    else "not_assessed_after_runner_error"
                ),
                "success": None,
                "metric_displacement_available": False,
                "reason": (
                    "Runner completion verifies command delivery and safety "
                    "handling only. Review synchronized video or a calibrated "
                    "phase-bound chassis trajectory to decide whether the "
                    "requested translation or turn was achieved."
                ),
            },
            "error": error,
            "policy": policies or None,
            "policy_identity_status": "controller_evidence" if policies else "unknown",
            "policy_identity_issues": policy_issues,
            "policy_read_error": None,
            "requested_phases": self.args.phases,
            "speed_m_s": self.args.speed_m_s,
            "duration_s": self.args.duration_s,
            "actual_engaged_duration_s": (
                sum(engaged_durations) if engaged_durations else None
            ),
            "course_segment_s": self.args.course_segment_s,
            "yaw_commands": bool(
                self.args.joystick_response
                or getattr(self.args, "commanded_yaw_rad_s", 0.0)
            ),
            "commanded_yaw_rad_s": getattr(
                self.args, "commanded_yaw_rad_s", None),
            "joystick_response": self.args.joystick_response,
            "joystick_start_phase": getattr(
                self.args, "joystick_start_phase", None),
            "results": self.results,
            "communication_capture": getattr(self, "communication_capture", {}),
            "run_checkpoint": self.journal.snapshot() if getattr(self, "journal", None) else None,
            "artifacts": {
                "video": "camera_raw.mp4",
                "camera_timestamps": "camera_timestamps.csv",
                "telemetry": "telemetry.csv",
                "events": "events.csv",
                "communication": getattr(self, "communication_capture", {}).get(
                    "artifacts", []),
            },
        }
        if getattr(self, "journal", None):
            return self.journal.finalize(summary, phase=self.phase,
                external_audit=getattr(self.args, "efficiency_audit", None),
                usage_receipt=getattr(self.args, "usage_receipt", None))
        atomic_json(self.output_dir / "summary.json", summary)
        return None

    def finalize(self, *, error: str | None = None) -> dict | None:
        """Finish existing evidence owners once; logging failure never changes support."""
        if getattr(self, "_finalized", False):
            return self.journal.final_result
        self._finalized = True
        self.journal.timing_phase("camera_evidence")
        try:
            try:
                self.recorder.stop()
                self.event("recorder_stopped", {
                    "frames": self.recorder.frames, "error": self.recorder.error,
                })
            except Exception as issue:
                self.journal.error(issue)
                if error is None:
                    error = f"recorder cleanup failed: {issue}"
            if self.args.job != "assess":
                try:
                    self.collect_communication_capture()
                except Exception as issue:
                    self.journal.error(issue)
                    if error is None:
                        error = f"communication capture cleanup failed: {issue}"
            result = self.write_summary(error=error)
            if result is not None:
                try:
                    print(f"RESULT={self.output_dir / 'result.json'} "
                          f"execution={result['execution']['status']} "
                          f"hardware={result['hardware']['status']}", flush=True)
                except OSError as issue:
                    self.journal.error(issue)
            return result
        finally:
            self.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--robot-url", default="http://192.168.4.39:8080")
    parser.add_argument("--camera-index", type=int, default=1)
    parser.add_argument(
        "--vision-frame-url",
        help=("record a JPEG stream with a trustworthy X-Capture-Unix-S "
              "header instead of opening AVFoundation directly; streams "
              "without capture timestamps are refused before motion"),
    )
    parser.add_argument(
        "--learned-rise", action="store_true",
        help=("opt in to learned rise and planned lower instead of STEP; "
              "requires runnable stand and lower roles"),
    )
    parser.add_argument(
        "--learned-rise-tilt-trip-deg", type=float, default=8.0,
        help="roll/pitch trip for --learned-rise (robot clamps to 5..30 deg)",
    )
    parser.add_argument("--standup-mode",
                        help="reviewed deployed STEP variant for both rise and lower; normal zero-start cycle only")
    parser.add_argument("--standup-speed", type=float,
                        help="tempo in [0.25, 1] for both transitions; requires --standup-mode (default 1)")
    parser.add_argument("--continue-held-lower", action="store_true",
                        help="opt in to one native held-goal continuation after a reviewed STEP lower alignment timeout and 30 s monitored assessment")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--run-id", help="stable identity for this execution, not a resume command")
    parser.add_argument("--campaign-id")
    parser.add_argument("--robot-id", help="explicit robot identity; not inferred from its IP")
    parser.add_argument("--code-commit", help="known deployed code revision; not inferred from host HEAD")
    parser.add_argument("--labbook-outbox", type=Path,
                        help="optional durable local lifecycle event queue; independent ingestion")
    parser.add_argument("--efficiency-audit", type=Path,
                        help="optional bounded public execution metadata merged into the automatic offline post-run review")
    parser.add_argument("--usage-receipt", type=Path,
                        help="optional existing measured agent-usage receipt linked by the compact result")
    parser.add_argument("--verbose", action="store_true",
                        help="print detailed event transitions; complete evidence is always retained on disk")
    parser.add_argument("--assessment-s", type=float, default=30.0)
    parser.add_argument("--job", choices=("stand", "lower", "walk", "observe", "assess"),
                        help="one learned job, or attach-only observation; no automatic posture transitions")
    parser.add_argument(
        "--recover-from-present", action="store_true",
        help=("with --job stand/lower/walk, request the selected artifact's evaluated "
              "measured entry; walk requires positive speed up to 0.08 m/s for 3 s, "
              "forward by default, rot60=false; "
              "stand/lower duration comes from artifact metadata"),
    )
    parser.add_argument(
        "--measured-walk-entry-version", type=int, choices=(1, 2), default=1,
        help=("2 explicitly permits forward/backward measured walk with a matching "
              "selected v2 artifact; requires --job walk --recover-from-present. "
              "This is command intent, not policy or hardware certification"),
    )
    parser.add_argument("--observe-hold-s", type=float, default=0.,
                        help="with --job observe, explicitly add 0..120 s of guarded armed hold after job terminal")
    parser.add_argument("--expected-active-s", type=float,
                        help="diagnostic expected controller-active duration; does not change motion or timeout")
    parser.add_argument("--job-timeout-s", type=float, default=60.0)
    parser.add_argument("--job-current-a", type=float, default=2.4)
    parser.add_argument("--job-tilt-deg", type=float, default=30.0)
    parser.add_argument(
        "--phases", nargs="+", choices=(*DIRECTIONS, "course"),
        default=["forward"],
    )
    parser.add_argument("--speed-m-s", type=float, default=0.08,
                        help="positive speed within the selected walk policy's trained band")
    parser.add_argument("--duration-s", type=float, default=3.0)
    parser.add_argument("--course-segment-s", type=float, default=2.0)
    parser.add_argument("--temp-trip-c", type=float, default=55.0)
    parser.add_argument(
        "--joystick-response", action="store_true",
        help=("run the fixed forward/neutral/reverse/neutral/left-arc/"
              "neutral/right-arc/neutral panel in one drive session"),
    )
    parser.add_argument(
        "--joystick-start-phase",
        choices=[item[0] for item in JOYSTICK_RESPONSE_SEQUENCE],
        help=("start the fixed joystick-response panel at this phase while "
              "retaining one persistent drive session; intended for an exact "
              "saved continuation after earlier phases completed"),
    )
    parser.add_argument(
        "--velocity-filter-alpha", type=float, default=None,
        help="per-session joint-velocity filter alpha in [0, 1]; drive path only",
    )
    parser.add_argument(
        "--walk-transport", choices=("timed", "drive"), default="timed",
        help=("timed uses /api/rl/walk; drive uses the selected policy's live "
              "loop with a combined motor-command/snapshot transaction each tick"),
    )
    parser.add_argument("--drive-hold-mode", choices=("policy", "freeze"),
                        help="explicit drive hold behavior; requires --walk-transport drive (default: controller choice)")
    parser.add_argument(
        "--resume-walk-ready", action="store_true",
        help=("allow a non-zero starting pose only when the robot's "
              "read-only walk preflight confirms it is already near the "
              "sim walk-ready stance; the normal STEP stand route still "
              "re-arms and re-settles it before policy motion"),
    )
    parser.add_argument(
        "--acquire-current", action="store_true",
        help=("allow the robot's guarded start-acquisition routine to "
              "recover a visually checked non-zero pose before STEP stand; "
              "walk motion remains gated by post-acquisition preflight"),
    )
    parser.add_argument(
        "--tuck-recovery", action="store_true",
        help=("from an operator/camera-verified belly-down untrapped pose, "
              "run the guarded tuck stand with force-start before the "
              "normal walk-ready settle; use when grounded safe-zero is "
              "blocked by carpet friction"),
    )
    parser.add_argument(
        "--keep-current-walk-ready", action="store_true",
        help=("reuse an already armed pose after read-only walk preflight and "
              "three fresh health samples; avoids an unnecessary stand "
              "transition during a recoverable retry"),
    )
    args = parser.parse_args()
    if args.expected_active_s is not None and (
            not math.isfinite(args.expected_active_s) or not 0 < args.expected_active_s <= 3600):
        parser.error("--expected-active-s must be finite and in (0, 3600]")
    if not 5.0 <= args.job_timeout_s <= 180.0:
        parser.error("--job-timeout-s must be in [5, 180]")
    if not 0.5 <= args.job_current_a <= 3.0 or not 5.0 <= args.job_tilt_deg <= 30.0:
        parser.error("job guards require current [0.5, 3] A and tilt [5, 30] degrees")
    try:
        reviewed_standup_payload(args, "up")
        single_job_request(args)
    except ValueError as issue:
        parser.error(str(issue))
    if not math.isfinite(args.assessment_s) or not 30 <= args.assessment_s <= 120:
        parser.error("--assessment-s must be finite and in [30, 120]")
    if args.velocity_filter_alpha is not None:
        if (not math.isfinite(args.velocity_filter_alpha)
                or not 0.0 <= args.velocity_filter_alpha <= 1.0):
            parser.error("--velocity-filter-alpha must be finite and in [0, 1]")
        if args.walk_transport != "drive":
            parser.error("--velocity-filter-alpha requires --walk-transport drive")
    if args.drive_hold_mode is not None and (args.walk_transport != "drive" or args.job):
        parser.error("--drive-hold-mode requires a normal cycle with --walk-transport drive")
    if not math.isfinite(args.speed_m_s) or args.speed_m_s <= 0.0:
        parser.error("--speed-m-s must be finite and positive; selected policy metadata sets its bounds")
    if not 3.0 <= args.duration_s <= 20.0:
        parser.error("--duration-s must be in [3, 20]")
    if not 1.0 <= args.course_segment_s <= 5.0:
        parser.error("--course-segment-s must be in [1, 5]")
    if not 5.0 <= args.learned_rise_tilt_trip_deg <= 30.0:
        parser.error("--learned-rise-tilt-trip-deg must be in [5, 30]")
    if args.joystick_start_phase and not args.joystick_response:
        parser.error("--joystick-start-phase requires --joystick-response")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    output_dir = args.output_dir / f"rl_walk_trial_{stamp}"
    output_dir.mkdir(parents=True, exist_ok=False)
    (output_dir / "config.json").write_text(
        json.dumps({**vars(args), "output_dir": str(output_dir)}, default=str, indent=2)
        + "\n"
    )
    print(f"OUTPUT_DIR={output_dir}", flush=True)
    trial = Trial(args, output_dir)
    error: str | None = None
    try:
        trial.event("run_started", {"job": args.job})
        if args.job != "assess":
            trial.start_communication_capture()
        trial.journal.timing_phase("camera_evidence")
        trial.recorder.start()
        trial.event("recorder_ready")
        trial.timing_phase("unknown")
        if args.job:
            trial.single_job()
        else:
            trial.communication_mark("setup_begin")
            trial.stand_walk_ready()
            trial.communication_mark("setup_complete")
            if args.joystick_response:
                trial.joystick_response()
            else:
                for phase in args.phases:
                    if phase == "course":
                        trial.direction_course()
                    elif args.walk_transport == "drive":
                        trial.drive_leg(phase)
                    else:
                        trial.timed_leg(phase)
            trial.communication_mark("planned_lower_begin")
            trial.planned_lower()
            trial.event("trial_complete")
    except Exception as issue:
        trial.timing_phase("recovery")
        error = str(issue)
        trial.event("trial_error", error)
        if args.job:
            return 1  # single_job already selected hold versus hard stop
        stop_handled = bool(getattr(issue, "runner_stop_handled", False))
        limped_for_confirmed_health = stop_handled and isinstance(issue, ConfirmedHealthTrip)
        if isinstance(issue, ConfirmedHealthTrip) and not stop_handled:
            try:
                limped = _request(
                    trial.base, "/cmd", text_body="X", timeout=5.0,
                )
                limped_for_confirmed_health = True
                trial.event("confirmed_health_limp", limped)
            except Exception as limp_error:
                trial.event("confirmed_health_limp_error", str(limp_error))
        elif trial.motion_started and not stop_handled:
            try:
                stopped = trial.request("/api/rl/stop", {})
                trial.event("failure_pause", stopped)
            except Exception as stop_error:
                trial.event("failure_pause_error", str(stop_error))
        trial.communication_mark("recovery_begin")
        try:
            trial.snapshot("failure")
        except Exception as camera_error:
            trial.event("failure_camera_error", str(camera_error))
        try:
            trial.three_fresh_health_samples(require_armed=False)
        except ConfirmedHealthTrip as health_error:
            trial.event("failure_health_error", str(health_error))
            if not limped_for_confirmed_health:
                try:
                    limped = _request(
                        trial.base, "/cmd", text_body="X", timeout=5.0,
                    )
                    trial.event("confirmed_health_limp", limped)
                except Exception as limp_error:
                    trial.event(
                        "confirmed_health_limp_error", str(limp_error)
                    )
        except Exception as health_error:
            # An unavailable health snapshot is not itself proof of a tip,
            # hot motor, or lost servo.  Preserve the paused pose and report;
            # only ConfirmedHealthTrip above authorizes the automatic limp.
            trial.event("failure_health_error", str(health_error))
        return 1
    finally:
        result = trial.finalize(error=error)
    return 0 if result and result["execution"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
