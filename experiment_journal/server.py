"""Loopback journal and read-only cloud replica. Deliberately no robot API client."""
from __future__ import annotations

import argparse
import base64
import hmac
import json
import mimetypes
import os
import secrets
import signal
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from .store import MAX_EVENT_BYTES, MAX_STREAM_BYTES, append_event, atomic_json, manifest, read_events, safe_asset, timestamp

STATIC = Path(__file__).parent / "static"


class Journal:
    def __init__(self, data_dir, *, readonly=False, record=True, camera_base="http://127.0.0.1:8766"):
        self.data_dir, self.readonly = data_dir, readonly
        self.recorder = None
        self.stop_event = threading.Event()
        try:
            self.seen = set(json.loads((data_dir / "seen-events.json").read_text()))
        except FileNotFoundError:
            self.seen = {event["id"] for event in read_events(data_dir / "events.jsonl")[0]}
        self.token = None
        self.error = None
        try:
            self.clip_status = json.loads((data_dir / "clip-status.json").read_text())
        except FileNotFoundError:
            self.clip_status = {}
        if not readonly:
            data_dir.mkdir(parents=True, exist_ok=True)
            token_file = data_dir / "ingest-token"
            if not token_file.exists():
                fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as stream:
                    stream.write(secrets.token_urlsafe(32))
            os.chmod(token_file, 0o600)
            self.token = token_file.read_text().strip()
            if record:
                from .recorder import Recorder
                self.recorder = Recorder(data_dir, camera_base=camera_base, telemetry_path=data_dir / "telemetry.jsonl")
                self.recorder.start()
            self.worker = threading.Thread(target=self.observe, name="journal-index", daemon=True)
            self.worker.start()

    def events(self):
        events, _ = read_events(self.data_dir / "events.jsonl")
        clips = self.recordings()
        for event in events:
            if event["id"] in self.clip_status:
                event["clip_status"] = self.clip_status[event["id"]]
            known = {m["url"] for m in event.get("media", [])}
            for clip in clips:
                if (clip.get("event_id") == event["id"] or event["id"] in clip.get("event_ids", [])) and clip["url"] not in known:
                    event.setdefault("media", []).append(clip)
                    known.add(clip["url"])
        return events

    def recordings(self):
        recordings = self.recorder.recordings() if self.recorder else []
        names = ["imported-recordings.json"] if self.recorder else ["recordings.json", "imported-recordings.json"]
        for name in names:
            try:
                value = json.loads((self.data_dir / name).read_text())
                recordings += value.get("recordings", []) if isinstance(value, dict) else value
            except FileNotFoundError:
                pass
        # Link archived library entries to their experiment context without
        # rewriting the append-only seed or the imported source metadata.
        linked = {media["url"]: event for event in read_events(self.data_dir / "events.jsonl")[0] for media in event.get("media", [])}
        for item in recordings:
            event = linked.get(item["url"])
            if event:
                item.setdefault("event_id", event["id"])
        return sorted({item["url"]: item for item in recordings}.values(), key=lambda item: item.get("start_at") or "", reverse=True)

    def status(self):
        if self.readonly:
            try:
                status = json.loads((self.data_dir / "status.json").read_text())
            except FileNotFoundError:
                status = {"warnings": ["No synchronized journal snapshot yet"]}
            status["mode"] = "cloud-replica"
            status["warnings"] = status.get("warnings", []) + ["Private cloud replica; cameras and telemetry are recorded snapshots, not live control. See snapshot source time."]
            return status
        status = self.recorder.status() if self.recorder else {"recording": {"enabled": False}, "cameras": [], "warnings": []}
        events, warnings = read_events(self.data_dir / "events.jsonl")
        urls = {m["url"] for e in events for m in e.get("media", [])} | {m["url"] for m in self.recordings()}
        status.update(mode="local", snapshot_at=datetime.now(timezone.utc).isoformat(), summary={"events": len(events), "clips": len(urls)})
        status.setdefault("warnings", []).extend(warnings)
        if self.error:
            status["warnings"].append(self.error)
        status["telemetry"] = {"source": "Controller append-only passive stream", "configured": (self.data_dir / "telemetry.jsonl").exists(), "note": "No direct robot polling; historical telemetry is attached to trials."}
        imported = self.data_dir / "import-manifest.json"
        if imported.exists():
            # Imported evidence has its own 1GiB cap. Include it in overall usage.
            total = sum(path.stat().st_size for path in (self.data_dir / "assets/imported").rglob("*") if path.is_file())
            storage = status.setdefault("storage", {})
            storage["imported_bytes"] = total
            storage["bytes"] = storage.get("bytes", 0) + total
            storage["budget_bytes"] = storage.get("budget_bytes", 0) + 1024 ** 3
        return status

    def observe(self):
        while not self.stop_event.is_set():
            try:
                events, _ = read_events(self.data_dir / "events.jsonl")
                for event in events:
                    if event["id"] not in self.seen:
                        if self.recorder and (event.get("notable", False) or event["kind"] in {"intervention", "correction"}):
                            self.clip_status[event["id"]] = self.recorder.mark_event(event)
                            atomic_json(self.data_dir / "clip-status.json", self.clip_status)
                        self.seen.add(event["id"])
                atomic_json(self.data_dir / "seen-events.json", sorted(self.seen))
                atomic_json(self.data_dir / "status.json", self.status())
                atomic_json(self.data_dir / "recordings.json", {"recordings": self.recordings()})
                if self.recorder:
                    for camera in (0, 1):
                        preview = self.recorder.preview(camera)
                        if preview:
                            body, metadata = preview
                            if body:
                                target = self.data_dir / "assets" / "latest" / f"camera{camera}.json"
                                atomic_json(target, {"metadata": metadata, "jpeg_base64": base64.b64encode(body).decode()})
                self.error = None
            except Exception as exc:
                self.error = f"Journal indexing failed: {type(exc).__name__}: {exc}"
                print(self.error, flush=True)
            self.stop_event.wait(2)

    def close(self):
        self.stop_event.set()
        if self.recorder:
            self.recorder.stop()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass  # A viewer closing or seeking a video is a normal disconnect.

    @property
    def journal(self):
        return self.server.journal

    def log_message(self, format, *args):
        if not args or str(args[1] if len(args) > 1 else "200") not in ("200", "206", "304"):
            super().log_message(format, *args)

    def send_headers(self, status, length, content_type="application/json", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        for key, value in (extra or {}).items():
            self.send_header(key, str(value))
        self.end_headers()

    def respond(self, status, value):
        data = json.dumps(value, allow_nan=False).encode()
        self.send_headers(status, len(data))
        if self.command != "HEAD":
            self.wfile.write(data)

    def local_host_ok(self):
        if self.journal.readonly:
            return True  # Cloud Run IAM is the ingress authentication boundary.
        host = self.headers_in_host()
        return host in {"127.0.0.1", "localhost", "::1"}

    def headers_in_host(self):
        try:
            return urlparse("http://" + self.headers.get("Host", "")).hostname
        except ValueError:
            return None

    def send_file(self, path):
        # Hold the descriptor across response headers: retention may unlink the
        # pathname, but an in-progress playback remains readable.
        with path.open("rb") as stream:
            self.send_open_file(path, stream)

    def send_open_file(self, path, stream):
        size = os.fstat(stream.fileno()).st_size
        start, end, status = 0, size - 1, 200
        extra = {"Accept-Ranges": "bytes"}
        value = self.headers.get("Range")
        if value:
            import re
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
            if not match or not any(match.groups()):
                self.respond(416, {"error": "Only one byte range is supported"})
                return
            left, right = match.groups()
            if left:
                start = int(left)
                end = min(int(right), end) if right else end
            else:
                start = max(0, size - int(right))
            if start > end or start >= size:
                self.send_headers(416, 0, extra={"Content-Range": f"bytes */{size}"})
                return
            status = 206
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        self.send_headers(status, max(0, end - start + 1), mimetypes.guess_type(path)[0] or "application/octet-stream", extra)
        if self.command == "HEAD":
            return
        stream.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            data = stream.read(min(256 * 1024, remaining))
            if not data:
                break
            self.wfile.write(data)
            remaining -= len(data)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self.local_host_ok():
            return self.respond(403, {"error": "Local journal accepts loopback hosts only"})
        path = unquote(urlparse(self.path).path)
        try:
            if path == "/api/status":
                return self.respond(200, self.journal.status())
            if path == "/api/events":
                return self.respond(200, {"events": self.journal.events()})
            if path == "/api/recordings":
                return self.respond(200, {"recordings": self.journal.recordings()})
            if path == "/api/manifest":
                value = manifest(self.journal.data_dir)
                if self.journal.readonly:
                    value.update(events_file="Local controller only", telemetry_file="Local controller only")
                return self.respond(200, value)
            if path in {"/api/preview/0.jpg", "/api/preview/1.jpg"}:
                camera = int(path[-5])
                body, meta = None, {}
                if self.journal.recorder:
                    result = self.journal.recorder.preview(camera)
                    if result:
                        body, meta = result
                else:
                    snapshot = json.loads(safe_asset(self.journal.data_dir, f"/assets/latest/camera{camera}.json").read_text())
                    body, meta = base64.b64decode(snapshot["jpeg_base64"]), snapshot["metadata"]
                if not body:
                    return self.respond(503, {"error": "No source-timestamped preview yet"})
                self.send_headers(200, len(body), "image/jpeg", {"X-Frame-Captured-Unix": meta["captured_unix"], "X-Frame-Sequence": meta["sequence"], "X-Frame-Age-Seconds": max(0, time.time() - meta["captured_unix"])})
                if self.command != "HEAD":
                    self.wfile.write(body)
                return
            if path.startswith("/api/events/") and path.endswith("/telemetry"):
                event_id = path.split("/")[3]
                event = next((e for e in self.journal.events() if e["id"] == event_id), None)
                if not event:
                    return self.respond(404, {"error": "Unknown event"})
                samples = event.get("telemetry", [])
                for media in event.get("media", []):
                    if media.get("telemetry_url"):
                        value = json.loads(safe_asset(self.journal.data_dir, media["telemetry_url"]).read_text())
                        samples = value.get("samples", [])
                        break
                return self.respond(200, {"samples": samples})
            if path.startswith("/assets/"):
                return self.send_file(safe_asset(self.journal.data_dir, path))
            static = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/style.css": "style.css"}.get(path)
            if static:
                return self.send_file(STATIC / static)
            return self.respond(404, {"error": "Unknown journal route"})
        except (FileNotFoundError, KeyError):
            return self.respond(404, {"error": "Recording or asset is unavailable; it may have expired under retention"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            return self.respond(500, {"error": f"Journal read failed: {type(exc).__name__}: {exc}"})

    def do_POST(self):
        if self.journal.readonly:
            return self.respond(403, {"error": "Cloud replica is read-only"})
        if not self.local_host_ok():
            return self.respond(403, {"error": "Loopback host required"})
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self.respond(403, {"error": "Cross-origin ingestion rejected"})
        authorization = self.headers.get("Authorization", "")
        if not hmac.compare_digest(authorization, f"Bearer {self.journal.token}"):
            return self.respond(401, {"error": "Provide the local ingest-token as Bearer authorization"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > MAX_EVENT_BYTES:
                return self.respond(413, {"error": "JSON body must be 1–262144 bytes"})
            value = json.loads(self.rfile.read(length))
            path = urlparse(self.path).path
            if path == "/api/events":
                added = append_event(self.journal.data_dir / "events.jsonl", value)
                return self.respond(201 if added else 200, {"id": value["id"], "appended": added})
            if path == "/api/telemetry":
                import fcntl
                value["source_at"] = timestamp(value.get("source_at"))
                encoded = json.dumps(value, allow_nan=False)
                with (self.journal.data_dir / "telemetry.jsonl").open("a") as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                    if stream.tell() + len(encoded.encode()) > MAX_STREAM_BYTES:
                        raise ValueError("Passive telemetry reached 64MiB; rotate the controller stream before appending. Clip sidecars preserve completed intervals.")
                    stream.write(encoded + "\n")
                return self.respond(201, {"appended": True})
            return self.respond(404, {"error": "Unknown ingestion route"})
        except (ValueError, TypeError, KeyError) as exc:
            return self.respond(400, {"error": str(exc)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(os.getenv("JOURNAL_DATA_DIR", str(Path.home() / ".hexapod/journal"))))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8770")))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--readonly", action="store_true")
    parser.add_argument("--no-record", action="store_true")
    parser.add_argument("--camera-base", default="http://127.0.0.1:8766")
    args = parser.parse_args()
    if not args.readonly and args.host not in {"127.0.0.1", "localhost"}:
        parser.error("Local ingestion/recording must bind loopback; use --readonly for a private cloud replica")
    journal = Journal(args.data_dir, readonly=args.readonly, record=not args.no_record, camera_base=args.camera_base)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.journal = journal
    def shutdown(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    print(f"Journal listening at http://{args.host}:{args.port} ({'read-only replica' if args.readonly else 'passive observer'})", flush=True)
    try:
        server.serve_forever()
    finally:
        journal.close()
        server.server_close()


if __name__ == "__main__":
    main()
