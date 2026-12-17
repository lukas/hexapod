"""Passive HTTP preview recorder. Never opens camera devices or robot endpoints.

Routine video is 640 px wide. Event clips retain the existing preview resolution,
not native capture resolution. Only source-timestamped frames enter either video.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import math
import queue
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from urllib.request import urlopen

GIB = 1024 ** 3
MAX_FRAME_BYTES = 2 * 1024 ** 2
RING_BUDGET_BYTES = 64 * 1024 ** 2
QUEUE_BUDGET_BYTES = 64 * 1024 ** 2


def iso(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def epoch(value) -> float:
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("Source timestamps must include a timezone")
        result = parsed.timestamp()
    if not math.isfinite(result):
        raise ValueError("Source timestamp must be finite")
    return result


def jpeg_size(data: bytes) -> tuple[int, int]:
    """Read SOF dimensions without decompressing a JPEG."""
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("Camera did not return JPEG")
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 255:
            pos += 1
            continue
        marker = data[pos + 1]
        pos += 2
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        length = struct.unpack(">H", data[pos:pos + 2])[0]
        if length < 2 or pos + length > len(data):
            raise ValueError("Truncated JPEG")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height, width = struct.unpack(">HH", data[pos + 3:pos + 7])
            return width, height
        pos += length
    raise ValueError("JPEG dimensions unavailable")


@dataclass(frozen=True)
class Frame:
    captured: float
    sequence: int
    received: float
    width: int
    height: int
    jpeg: bytes


def frame_from_response(data: bytes, headers, received: float, max_age: float) -> Frame:
    try:
        captured = epoch(float(headers["X-Frame-Captured-Unix"]))
        sequence = int(headers["X-Frame-Sequence"])
        header_age = float(headers["X-Frame-Age-Seconds"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Missing or invalid source timestamp, sequence, or age header") from exc
    if not math.isfinite(header_age) or header_age < 0 or header_age > max_age:
        raise ValueError("Camera reports stale frame")
    if received - captured > max_age or captured - received > 2:
        raise ValueError("Source clock is stale or ahead of receipt clock")
    width, height = jpeg_size(data)
    return Frame(captured, sequence, received, width, height, data)


class Recorder:
    def __init__(self, data_dir: Path, camera_base: str = "http://127.0.0.1:8766",
                 fps: float = 2.0, segment_seconds: float = 30,
                 routine_budget_bytes: int = GIB, notable_budget_bytes: int = 2 * GIB,
                 telemetry_path: Path | None = None, min_free_bytes: int = 3 * GIB):
        if not 0.2 <= fps <= 3:
            raise ValueError("Recorder fps must be 0.2–3 to bound passive camera traffic")
        if segment_seconds < 2 or segment_seconds > 120:
            raise ValueError("segment_seconds must be 2–120")
        self.data_dir = Path(data_dir)
        self.camera_base = camera_base.rstrip("/")
        self.fps, self.segment_seconds = fps, segment_seconds
        self.routine_budget_bytes = routine_budget_bytes
        self.notable_budget_bytes = notable_budget_bytes
        self.min_free_bytes = min_free_bytes
        self.telemetry_path = Path(telemetry_path) if telemetry_path else None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._encoder_stop = threading.Event()
        self._running = False
        self._thread = self._encoder = None
        self._jobs = queue.Queue(maxsize=4)
        self._ring = {i: deque(maxlen=math.ceil(fps * 90)) for i in (0, 1)}
        self._segments = {i: [] for i in (0, 1)}
        self._preview = {}
        self._gaps = deque(maxlen=200)
        self._pending = {}
        self._last_seq = {}
        self._frames = 0
        self._gap_count = 0
        self._last_sample = None
        self._error = None
        self._camera_errors = {}
        self._storage_blocked = False
        self._last_cleanup = 0.0
        for folder in ("assets/recordings", "assets/clips", ".spool"):
            (self.data_dir / folder).mkdir(parents=True, exist_ok=True)
        self._ffmpeg = shutil.which("ffmpeg")
        self._prior_source_times = self._saved_source_times()

    def start(self):
        if self._running:
            return
        if not self._ffmpeg:
            raise RuntimeError("ffmpeg is required for journal recording; install ffmpeg then restart only the journal")
        self._stop.clear()
        self._encoder_stop.clear()
        self._running = True
        self._encoder = threading.Thread(target=self._encode_loop, name="journal-encoder", daemon=True)
        self._thread = threading.Thread(target=self._capture_loop, name="journal-observer", daemon=True)
        self._encoder.start()
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        with self._lock:
            for camera in (0, 1):
                self._flush(camera)
        self._encoder_stop.set()
        if self._encoder:
            self._encoder.join(timeout=20)
        self._running = False

    def preview(self, camera_id: int):
        with self._lock:
            frame = self._preview.get(camera_id)
            if frame is None:
                return None, {"error": "No source-timestamped frame received"}
            return frame.jpeg, self._camera_metadata(camera_id, frame)

    def _camera_metadata(self, camera, frame):
        return {"id": camera, "name": "Close view" if camera == 0 else "Overhead",
                "width": frame.width, "height": frame.height,
                "captured_at": iso(frame.captured), "captured_unix": frame.captured,
                "age_seconds": round(max(0, time.time() - frame.captured), 3),
                "sequence": frame.sequence}

    def status(self):
        with self._lock:
            cameras = [self._camera_metadata(i, f) for i, f in self._preview.items()]
            state = {"recording": {"enabled": self._running and not self._storage_blocked,
                     "last_sample_at": iso(self._last_sample) if self._last_sample else None,
                     "frames": self._frames, "gaps": self._gap_count, "error": self._error,
                     "fps": self.fps, "pending_clips": len(self._pending),
                     "recent_gaps": list(self._gaps)[-10:]}, "cameras": cameras}
        routine = self._folder_bytes(self.data_dir / "assets/recordings")
        notable = self._folder_bytes(self.data_dir / "assets/clips")
        state["storage"] = {"bytes": routine + notable,
            "budget_bytes": self.routine_budget_bytes + self.notable_budget_bytes,
            "routine_bytes": routine, "routine_budget_bytes": self.routine_budget_bytes,
            "notable_bytes": notable, "notable_budget_bytes": self.notable_budget_bytes,
            "free_bytes": shutil.disk_usage(self.data_dir).free, "min_free_bytes": self.min_free_bytes}
        state["high_resolution"] = {"enabled": True, "width": 1280,
            "reason": "Event clips retain 1280px previews; routine video is 640px. Native 4K recording is unavailable: existing native HTTP endpoints lack coherent source timestamp and sequence headers.",
            "native_enabled": False, "lead_in_seconds": 5, "aftermath_seconds": 10,
            "ring_seconds": 90, "ring_budget_bytes": RING_BUDGET_BYTES}
        state["warnings"] = ([self._error] if self._error else []) + list(self._camera_errors.values()) + [
            "Preview JPEG and source headers are separate reads in the current camera service; frame identity may differ by one publication. Native 4K timestamps are unavailable."]
        return state

    def recordings(self):
        result = []
        for folder in ("recordings", "clips"):
            for path in (self.data_dir / "assets" / folder).glob("*.meta.json"):
                try:
                    result.append(json.loads(path.read_text()))
                except (OSError, ValueError):
                    continue
        return sorted(result, key=lambda x: x["start_at"], reverse=True)

    def _saved_source_times(self):
        """Recover only final source-frame clocks, never container duration/mtime."""
        latest = {}
        assets = (self.data_dir / "assets").resolve()
        for recording in self.recordings():
            camera = recording.get("camera")
            if camera not in self._ring:
                continue
            try:
                video = (self.data_dir / recording["url"].lstrip("/")).resolve()
                frames_path = (self.data_dir / recording["frames_url"].lstrip("/")).resolve()
                if not video.is_relative_to(assets) or not frames_path.is_relative_to(assets) or not video.is_file():
                    continue
                latest.setdefault(camera, None)
                frames = json.loads(frames_path.read_text())["frames"]
                source_at = epoch(frames[-1]["captured_at"])
                if latest[camera] is None or source_at > latest[camera]:
                    latest[camera] = source_at
            except (OSError, ValueError, TypeError, KeyError, IndexError):
                continue
        return latest

    def mark_event(self, event: dict):
        event_id = str(event["id"])
        try:
            at = epoch(event["occurred_at"])
            end = epoch(event.get("ended_at") or event["occurred_at"])
        except (ValueError, TypeError, KeyError):
            return {"queued": False, "reason": "Event has no valid source time"}
        if end < at or end - at > 60:
            return {"queued": False, "reason": "Event clip interval must be 0–60s; split longer trials into bounded events"}
        with self._lock:
            earliest = min((frames[0].captured for frames in self._ring.values() if frames), default=time.time())
            if end + 10 < earliest or at > time.time() + 30:
                return {"queued": False, "reason": "Event time is outside the retained preview ring"}
            if any(r.get("event_id") == event_id for r in self.recordings()):
                return {"queued": False, "reason": "Event clips already exist"}
            if len(self._pending) >= 16 and event_id not in self._pending:
                return {"queued": False, "reason": "Event queue is full; retry when encoder catches up"}
            self._pending[event_id] = {"event_id": event_id, "start": at - 5,
                                        "end": end + 10, "label": str(event.get("title", "Notable event"))}
        return {"queued": True, "event_id": event_id, "lead_in_seconds": 5, "aftermath_seconds": 10}

    @staticmethod
    def _folder_bytes(folder):
        total = 0
        for path in folder.glob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except FileNotFoundError:
                pass  # A completed retention pass may remove an old asset.
        return total

    def _cleanup(self):
        with self._lock:
            self._cleanup_locked()

    def _cleanup_locked(self):
        folder = self.data_dir / "assets/recordings"
        size = self._folder_bytes(folder)
        for meta in sorted(folder.glob("*.meta.json"), key=lambda p: p.name):
            if size <= self.routine_budget_bytes:
                break
            stem = meta.name.removesuffix(".meta.json")
            for path in folder.glob(stem + ".*"):
                size -= path.stat().st_size
                path.unlink()
        free = shutil.disk_usage(self.data_dir).free
        self._storage_blocked = free < self.min_free_bytes
        if self._storage_blocked:
            self._error = "Recording paused: less than the configured free-disk reserve remains. Free disk space to resume; notable clips are preserved."
        elif self._error and self._error.startswith("Recording paused:"):
            self._error = None

    def _gap(self, camera, reason, start=None, end=None):
        with self._lock:
            self._gap_count += 1
            gap = {"camera": camera, "start_at": iso(start) if start else None,
                "end_at": iso(end) if end else None, "observed_at": iso(time.time()), "reason": reason}
            self._gaps.append(gap)
            path = self.data_dir / "observer-gaps.jsonl"
            try:
                if path.exists() and path.stat().st_size > 4 * 1024 * 1024:
                    path.replace(self.data_dir / "observer-gaps.previous.jsonl")
                with path.open("a") as handle:
                    handle.write(json.dumps(gap) + "\n")
            except OSError as exc:
                self._error = f"Cannot persist recording gap: {exc}"

    def _capture_loop(self):
        while not self._stop.is_set():
            began = time.monotonic()
            if began - self._last_cleanup > 5:
                with self._lock:
                    self._cleanup()
                self._last_cleanup = began
            for camera in (0, 1):
                if self._stop.is_set():
                    break
                try:
                    with urlopen(f"{self.camera_base}/preview/{camera}.jpg", timeout=0.8) as response:
                        data = response.read(MAX_FRAME_BYTES + 1)
                        if len(data) > MAX_FRAME_BYTES:
                            raise ValueError("Preview exceeds the 2MiB per-frame limit")
                        frame = frame_from_response(data, response.headers, time.time(), 3.0)
                    self._accept(camera, frame)
                except Exception as exc:
                    self._gap(camera, str(exc))
                    with self._lock:
                        self._camera_errors[camera] = f"Camera {camera}: {exc}"
            self._finish_events()
            self._stop.wait(max(0, 1 / self.fps - (time.monotonic() - began)))

    def _accept(self, camera, frame):
        with self._lock:
            previous = self._preview.get(camera)
            if previous is None and camera in self._prior_source_times:
                saved_at = self._prior_source_times.pop(camera)
                if saved_at is None:
                    self._gap(camera, "Journal restarted; previous final source timestamp unavailable", end=frame.captured)
                elif frame.captured - saved_at > max(1.5, 2.5 / self.fps):
                    self._gap(camera, "Journal restarted; no observations during this interval", saved_at, frame.captured)
            if previous and (frame.captured <= previous.captured or frame.sequence == previous.sequence):
                self._gap(camera, "Repeated or out-of-order source frame", previous.captured, frame.captured)
                return
            if previous and frame.captured - previous.captured > max(1.5, 2.5 / self.fps):
                self._gap(camera, "Missing source frames between polls", previous.captured, frame.captured)
            self._preview[camera] = frame
            self._frames += 1
            self._last_sample = frame.captured
            self._camera_errors.pop(camera, None)
            if self._storage_blocked:
                return
            self._ring[camera].append(frame)
            ring_bytes = sum(len(f.jpeg) for ring in self._ring.values() for f in ring)
            while ring_bytes > RING_BUDGET_BYTES:
                oldest = min((i for i in self._ring if self._ring[i]), key=lambda i: self._ring[i][0].captured)
                ring_bytes -= len(self._ring[oldest].popleft().jpeg)
            frames = self._segments[camera]
            if frames and (frame.captured - frames[0].captured >= self.segment_seconds or
                           (frame.width, frame.height) != (frames[0].width, frames[0].height)):
                self._flush(camera)
            self._segments[camera].append(frame)

    def _flush(self, camera):
        frames = self._segments[camera]
        self._segments[camera] = []
        if len(frames) < 2:
            return
        self._queue({"camera": camera, "frames": frames, "notable": False,
                     "label": ("Close view" if camera == 0 else "Overhead") + " · ordinary activity"})

    def _queue(self, job):
        try:
            with self._jobs.mutex:
                queued_bytes = sum(len(f.jpeg) for j in self._jobs.queue for f in j["frames"])
            if queued_bytes + sum(len(f.jpeg) for f in job["frames"]) > QUEUE_BUDGET_BYTES:
                raise queue.Full
            self._jobs.put_nowait(job)
        except queue.Full:
            frames = job["frames"]
            self._gap(job["camera"], "Encoder backlog: segment not saved", frames[0].captured, frames[-1].captured)
            self._error = "Encoder queue full; unsaved interval recorded as a gap"

    def _finish_events(self):
        with self._lock:
            ready = [key for key, event in self._pending.items() if time.time() >= event["end"]]
            for key in ready:
                event = self._pending.pop(key)
                for camera, ring in self._ring.items():
                    frames = [f for f in ring if event["start"] <= f.captured <= event["end"]]
                    if len(frames) < 2:
                        self._gap(camera, f"Notable clip {key}: no timestamped frames in requested interval", event["start"], event["end"])
                        continue
                    self._queue({**event, "camera": camera, "frames": frames, "notable": True})

    def _encode_loop(self):
        while not self._encoder_stop.is_set() or not self._jobs.empty():
            try:
                job = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self._encode(job)
            except Exception as exc:
                with self._lock:
                    self._error = f"Recording encoder failed: {exc}"
                frames = job["frames"]
                self._gap(job["camera"], self._error, frames[0].captured, frames[-1].captured)
            finally:
                self._jobs.task_done()

    def _encode(self, job):
        frames = job["frames"]
        first = frames[0]
        notable = job["notable"]
        folder_name = "clips" if notable else "recordings"
        folder = self.data_dir / "assets" / folder_name
        if notable and self._folder_bytes(folder) >= self.notable_budget_bytes:
            raise RuntimeError("Notable clip budget reached; existing notable clips are preserved. Increase budget or explicitly archive clips.")
        if shutil.disk_usage(self.data_dir).free < self.min_free_bytes:
            raise RuntimeError("Free disk reserve reached; segment not saved")
        event_suffix = "-" + hashlib.sha256(job["event_id"].encode()).hexdigest()[:12] if notable else ""
        stem = f"{int(first.captured * 1000):013d}-cam{job['camera']}{event_suffix}"
        output = folder / f"{stem}.mp4"
        final_interval = 1 / self.fps
        duration = frames[-1].captured - first.captured + final_interval
        target_width = first.width if notable else min(640, first.width)
        with tempfile.TemporaryDirectory(prefix="encode-", dir=self.data_dir / ".spool") as temporary:
            temporary = Path(temporary)
            lines = []
            for i, frame in enumerate(frames):
                (temporary / f"{i:04d}.jpg").write_bytes(frame.jpeg)
                delta = frames[i + 1].captured - frame.captured if i + 1 < len(frames) else final_interval
                lines += [f"file '{i:04d}.jpg'", f"duration {delta:.6f}"]
            lines += [f"file '{len(frames) - 1:04d}.jpg'"]
            (temporary / "frames.txt").write_text("\n".join(lines) + "\n")
            partial = temporary / "out.mp4"
            command = [self._ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-f", "concat", "-safe", "1", "-i", str(temporary / "frames.txt"),
                "-vf", f"scale={target_width}:-2", "-fps_mode", "vfr", "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "25" if notable else "30", "-threads", "1",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-t", f"{duration:.6f}", str(partial)]
            completed = subprocess.run(command, capture_output=True, timeout=90)
            if completed.returncode:
                raise RuntimeError(completed.stderr.decode(errors="replace")[-1200:])
            if notable and self._folder_bytes(folder) + partial.stat().st_size >= self.notable_budget_bytes:
                raise RuntimeError("Notable budget would be exceeded; existing clips preserved")
            partial.replace(output)
        with self._lock:
            recent_gaps = list(self._gaps)
        gaps = [dict(g) for g in recent_gaps if g["camera"] == job["camera"] and
                ((g["start_at"] and first.captured <= epoch(g["start_at"]) <= first.captured + duration) or
                 first.captured <= epoch(g["observed_at"]) <= first.captured + duration)]
        if notable and first.captured > job["start"] + 1 / self.fps:
            gaps.append({"start_at": iso(job["start"]), "end_at": iso(first.captured), "reason": "Requested lead-in predates retained frames"})
        if notable and frames[-1].captured < job["end"] - 1 / self.fps:
            gaps.append({"start_at": iso(frames[-1].captured), "end_at": iso(job["end"]), "reason": "Requested aftermath has no source frames"})
        mapping = {"frames": [{"video_time_seconds": round((f.captured - first.captured) * 25) / 25,
                    "offset_seconds": f.captured - first.captured, "captured_at": iso(f.captured),
                    "sequence": f.sequence, "received_at": iso(f.received)} for f in frames],
                   "gaps": gaps, "timestamp_precision_seconds": 0.04,
                   "timestamp_note": "JPEG/header identity may differ by one camera publication; source intervals preserved, video timestamps quantized to 1/25s. Gaps hold the preceding image and are flagged in this sidecar."}
        self._atomic_json(folder / f"{stem}.frames.json", mapping)
        telemetry = self._read_telemetry(first.captured, first.captured + duration)
        self._atomic_json(folder / f"{stem}.telemetry.json", {"samples": telemetry,
            "source": str(self.telemetry_path) if self.telemetry_path else None,
            "note": "No direct robot reads. Missing passive telemetry is explicitly empty."})
        metadata = {"id": stem, "url": f"/assets/{folder_name}/{stem}.mp4", "label": job["label"],
            "camera": job["camera"], "width": target_width,
            "height": round(first.height * target_width / first.width / 2) * 2,
            "source_width": first.width, "source_height": first.height,
            "start_at": iso(first.captured), "duration_seconds": duration,
            "frames_url": f"/assets/{folder_name}/{stem}.frames.json",
            "telemetry_url": f"/assets/{folder_name}/{stem}.telemetry.json", "gaps": gaps,
            "notable": notable, "event_id": job.get("event_id"), "fps": self.fps,
            "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            "quality": "source preview" if notable else "low resolution", "native_capture": False}
        self._atomic_json(folder / f"{stem}.meta.json", metadata)
        self._cleanup()

    @staticmethod
    def _atomic_json(path, data):
        temporary = path.with_suffix(path.suffix + ".partial")
        temporary.write_text(json.dumps(data, indent=2) + "\n")
        temporary.replace(path)

    def _read_telemetry(self, start, end):
        if not self.telemetry_path or not self.telemetry_path.is_file():
            return []
        # A bounded tail prevents a growing controller log from consuming RAM.
        with self.telemetry_path.open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - 2 * 1024 * 1024))
            if size > 2 * 1024 * 1024:
                handle.readline()
            lines = handle.read().splitlines()
        samples = []
        for line in lines:
            try:
                row = json.loads(line)
                feedback = row.get("feedback", row)
                source = feedback.get("source_at") or feedback.get("t_unix") or feedback.get("unix_s")
                at = epoch(source)
                if not start <= at <= end:
                    continue
                sample = {"source_at": iso(at)}
                for field in ("roll_deg", "pitch_deg", "voltage", "current_ma", "max_temp_c", "health_t_unix", "position_t_unix", "imu_t_unix"):
                    if feedback.get(field) is not None:
                        sample[field] = feedback[field]
                joints = feedback.get("joints") or []
                if joints:
                    values = lambda field: [float(j[field]) for j in joints if j.get(field) is not None]
                    if values("volt"):
                        sample["voltage"] = min(values("volt"))
                    if values("cur_a"):
                        sample["current_ma"] = max(abs(v) for v in values("cur_a")) * 1000
                    if values("temp_c"):
                        sample["max_temp_c"] = max(values("temp_c"))
                samples.append(sample)
            except (ValueError, TypeError, KeyError):
                continue
        return samples
