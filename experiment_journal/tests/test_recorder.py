import io
import json
import shutil
import time
from pathlib import Path

import pytest
from PIL import Image

from experiment_journal.recorder import Frame, Recorder, frame_from_response, iso, jpeg_size


def jpeg(width=32, height=24):
    output = io.BytesIO()
    Image.new("RGB", (width, height), "green").save(output, "JPEG")
    return output.getvalue()


def frame(at, seq=1):
    return Frame(at, seq, at + 0.1, 32, 24, jpeg())


def test_source_time_required_receipt_time_never_substituted():
    now = time.time()
    data = jpeg()
    assert jpeg_size(data) == (32, 24)
    headers = {"X-Frame-Captured-Unix": str(now - 0.5), "X-Frame-Sequence": "25", "X-Frame-Age-Seconds": "0.5"}
    parsed = frame_from_response(data, headers, now, 3)
    assert parsed.captured == now - 0.5
    assert parsed.received == now
    del headers["X-Frame-Captured-Unix"]
    with pytest.raises(ValueError, match="source timestamp"):
        frame_from_response(data, headers, now, 3)


def test_duplicate_frames_and_gaps_do_not_enter_video(tmp_path):
    recorder = Recorder(tmp_path, min_free_bytes=0)
    recorder._accept(0, frame(100, 1))
    recorder._accept(0, frame(100, 1))
    recorder._accept(0, frame(105, 2))
    assert len(recorder._ring[0]) == 2
    assert recorder.status()["recording"]["gaps"] == 2
    assert recorder.preview(0)[1]["captured_unix"] == 105


def saved_segment(tmp_path, camera, source_at):
    folder = tmp_path / "assets/recordings"
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"prior-cam{camera}"
    (folder / f"{stem}.mp4").write_bytes(b"finalized video")
    (folder / f"{stem}.frames.json").write_text(json.dumps({"frames": [
        {"captured_at": iso(source_at), "received_at": iso(999)}]}))
    (folder / f"{stem}.meta.json").write_text(json.dumps({
        "camera": camera, "url": f"/assets/recordings/{stem}.mp4",
        "frames_url": f"/assets/recordings/{stem}.frames.json",
        "start_at": iso(10), "duration_seconds": 5000}))


def test_restart_gap_uses_last_saved_source_time_and_is_persisted_once(tmp_path):
    saved_segment(tmp_path, 0, 100)
    saved_segment(tmp_path, 1, 109.5)
    recorder = Recorder(tmp_path, min_free_bytes=0)
    recorder._accept(0, frame(110))
    recorder._accept(0, frame(110.5, 2))
    recorder._accept(1, frame(110))
    gaps = [json.loads(line) for line in (tmp_path / "observer-gaps.jsonl").read_text().splitlines()]
    assert len(gaps) == 1
    assert gaps[0]["camera"] == 0
    assert gaps[0]["start_at"] == iso(100)
    assert gaps[0]["end_at"] == iso(110)
    assert "Journal restarted" in gaps[0]["reason"]


def test_restart_does_not_invent_missing_source_timestamp(tmp_path):
    saved_segment(tmp_path, 0, 100)
    (tmp_path / "assets/recordings/prior-cam0.frames.json").write_text(json.dumps({
        "frames": [{"received_at": iso(999)}]}))
    recorder = Recorder(tmp_path, min_free_bytes=0)
    recorder._accept(0, frame(110))
    gap = recorder.status()["recording"]["recent_gaps"][0]
    assert gap["start_at"] is None
    assert gap["end_at"] == iso(110)
    assert "source timestamp unavailable" in gap["reason"]


def test_retention_only_removes_routine_assets(tmp_path):
    recorder = Recorder(tmp_path, routine_budget_bytes=30, notable_budget_bytes=10, min_free_bytes=0)
    routine = tmp_path / "assets/recordings"
    notable = tmp_path / "assets/clips"
    (routine / "001.mp4").write_bytes(b"a" * 40)
    (routine / "001.meta.json").write_text("{}")
    (notable / "001.mp4").write_bytes(b"a" * 40)
    (notable / "001.meta.json").write_text("{}")
    recorder._cleanup()
    assert not (routine / "001.mp4").exists()
    assert (notable / "001.mp4").exists()


def test_event_window_is_source_based_and_old_events_are_rejected(tmp_path):
    now = time.time()
    recorder = Recorder(tmp_path, min_free_bytes=0)
    recorder._accept(0, frame(now - 4))
    result = recorder.mark_event({"id": "new-event", "occurred_at": iso(now), "title": "Correction"})
    assert result["queued"]
    assert recorder._pending["new-event"]["start"] == pytest.approx(now - 5)
    assert recorder._pending["new-event"]["end"] == pytest.approx(now + 10)
    assert not recorder.mark_event({"id": "old", "occurred_at": iso(now - 100)})["queued"]


def test_passive_telemetry_uses_source_and_keeps_sensor_times(tmp_path):
    telemetry = tmp_path / "controller.jsonl"
    telemetry.write_text(json.dumps({"received": 999, "feedback": {"t_unix": 101,
        "health_t_unix": 98, "position_t_unix": 101,
        "joints": [{"volt": 11.7, "cur_a": -0.1, "temp_c": 35}]}}) + "\n" +
        json.dumps({"received": 102, "feedback": {"joints": []}}) + "\n")
    recorder = Recorder(tmp_path, telemetry_path=telemetry, min_free_bytes=0)
    samples = recorder._read_telemetry(100, 105)
    assert len(samples) == 1
    assert samples[0]["source_at"] == iso(101)
    assert samples[0]["health_t_unix"] == 98
    assert samples[0]["current_ma"] == pytest.approx(100)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required for encoder integration")
def test_encode_preserves_source_interval_and_retains_preview_for_events(tmp_path):
    recorder = Recorder(tmp_path, min_free_bytes=0)
    now = time.time()
    frames = [frame(now, 1), frame(now + 0.5, 2), frame(now + 2, 3)]
    recorder._gap(0, "Missing source frames", now + 0.5, now + 2)
    recorder._encode({"camera": 0, "frames": frames, "notable": True, "event_id": "event-1",
                      "label": "Event", "start": now - 5, "end": now + 2})
    recording = recorder.recordings()[0]
    assert recording["width"] == 32
    assert recording["duration_seconds"] == 2.5
    assert recording["native_capture"] is False
    mapping = json.loads((tmp_path / recording["frames_url"].lstrip("/")).read_text())
    assert mapping["frames"][2]["offset_seconds"] == 2
    assert mapping["frames"][2]["video_time_seconds"] == 2
    assert mapping["gaps"]
    assert (tmp_path / recording["url"].lstrip("/")).is_file()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required for recorder lifecycle")
def test_passive_http_capture_and_stop_flush(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path in ("/preview/0.jpg", "/preview/1.jpg")
            data = jpeg()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Frame-Captured-Unix", str(time.time()))
            self.send_header("X-Frame-Sequence", str(time.monotonic_ns()))
            self.send_header("X-Frame-Age-Seconds", "0.01")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    recorder = Recorder(tmp_path, camera_base=f"http://127.0.0.1:{server.server_port}", min_free_bytes=0)
    try:
        recorder.start()
        deadline = time.monotonic() + 2
        while recorder.status()["recording"]["frames"] < 4 and time.monotonic() < deadline:
            time.sleep(0.02)
        recorder.stop()
        assert len(recorder.recordings()) == 2
        assert recorder.preview(0)[0]
    finally:
        recorder.stop()
        server.shutdown()
        thread.join(timeout=1)
