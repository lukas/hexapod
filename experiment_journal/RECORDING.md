# Passive recording

`Recorder` reads only `GET /preview/0.jpg` and `GET /preview/1.jpg` from the existing camera HTTP service. It opens no capture device and reads no robot API. The UI receives cached JPEGs from `preview(id)` so additional viewers do not increase camera traffic. The default is two polls per second per camera, each with an 800ms timeout, and one ffmpeg encoding thread. No active camera or fleet service configuration is changed.

`Recorder(data_dir, camera_base='http://127.0.0.1:8766', fps=2.0, segment_seconds=30, routine_budget_bytes=1024**3, notable_budget_bytes=2*1024**3, telemetry_path=None, min_free_bytes=3*1024**3)` provides `start()`, `stop()`, `status()`, `preview(id)`, `recordings()`, and `mark_event(event)`. Install ffmpeg before `start()`; absence is an explicit startup error.

Ordinary clips are 640px wide. Event clips retain the JPEG's original preview resolution (currently1280×720 close view and1280×960 overhead); they are not native4K recordings. The ring retains up to90seconds /64MiB of source previews. Queued encoding jobs are capped at four /64MiB. A notable event has five seconds of lead-in and ten seconds of aftermath. Call `mark_event` promptly with `id`, `occurred_at`, `title`, and optional `ended_at`; the event interval must be at most60seconds. Historical events outside the ring return an explicit unavailable result. The returned queue acknowledgement is not a claim that clips have finished encoding; inspect `recordings()` for matching `event_id`.

Every frame retains `X-Frame-Captured-Unix`, `X-Frame-Sequence`, and separately its local receipt time. Missing headers, repeated frames, stale clocks and HTTP failures become explicit gaps. `.frames.json` maps source time to video time; VFR output preserves source intervals with40ms video timestamp precision. During a gap the previous image remains on screen, with the gap recorded for the viewer to label. A bounded8MiB two-file `observer-gaps*.jsonl` log also preserves failures when no video can be created. This low-rate sampling intentionally omits intervening camera frames; only unexpectedly long intervals or failed polls are recording gaps.

After a journal restart, the first frame from each camera is compared with the last finalized recording's final source-frame timestamp. An unexpectedly long interval is persisted as a restart gap. Missing historical source timestamps leave the gap's start unknown; receipt times, file modification times and container durations are never substituted.

The source camera implementation sets its advertised capture clock during publication, after image processing, and obtains the JPEG and headers through separate reads. This provides the original service timestamp, not exact sensor exposure time; JPEG/header identity can differ by one publication. Receipt time is never silently substituted. `status()` and sidecars disclose this limitation.

Routine storage deletes only the oldest journal-created `assets/recordings` groups to keep its1GiB budget. Notable `assets/clips` are preserved: reaching their2GiB limit refuses new clips visibly. Imported evidence is outside these retention rules. Less than3GiB free disk pauses saving while leaving cached preview observation available. The caller must include imported storage in any overall journal usage display.

Optional passive telemetry comes from a bounded2MiB tail of the configured controller JSONL file. Rows require a source timestamp; per-sensor `health_t_unix`, `position_t_unix`, and `imu_t_unix` remain separate. Missing telemetry stays empty. No live bus read is used to fill it.

## Native capture integration point

The running tracker `src/hexapod_tracker/camera_server.py` provides `/snapshot/{id}.jpg` at processing resolution, not necessarily native capture resolution. Its `/native-frame/{id}.nv12` and `/native-luma/{id}.png` expose true native planes and dimensions but do not expose frame timestamp or sequence. Polling those endpoints now would create expensive, unsynchronized footage, so this recorder never requests them.

A future native integration must change `CameraWorker._publish`, the `native_nv12_snapshot` return tuple and the `/native-frame/` handler together so pixels, dimensions, original publication timestamp and sequence are read atomically under the same condition lock. The preview handler needs the same coherent tuple fix. Record native sensor exposure time separately if the capture backend supplies it. Stage and test such a tracker change independently, then apply only when the camera owner can safely restart the service; this journal does not apply it. The present1280px notable-clip path already works without that service change.

Validate mechanics without cameras:

```sh
uv run python -m pytest experiment_journal/tests/test_recorder.py -q
```

The tests cover timestamp rejection, duplicate/gap accounting, source-based event windows, retention boundaries, passive telemetry, actual ffmpeg output and a synthetic HTTP-only capture lifecycle.
