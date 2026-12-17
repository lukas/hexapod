import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from experiment_journal.server import Handler, Journal
from experiment_journal.store import append_event, read_events, safe_asset, validate_event


def event():
    return {"id": "trial-1", "title": "A trial", "summary": "Observed evidence", "kind": "experiment", "environment": "hardware", "status": "completed", "occurred_at": "2026-12-16T20:00:00-08:00"}


def test_event_idempotency_and_immutable_corrections(tmp_path):
    path = tmp_path / "events.jsonl"
    assert append_event(path, event())
    assert not append_event(path, event())
    with pytest.raises(ValueError, match="different content"):
        append_event(path, dict(event(), summary="Changed"))
    assert len(read_events(path)[0]) == 1


def test_source_time_cannot_be_invented_and_partial_append_is_visible(tmp_path):
    with pytest.raises(ValueError, match="timezone"):
        validate_event(dict(event(), occurred_at="2026-12-16T20:00:00"))
    with pytest.raises(ValueError, match="timestamp_note"):
        validate_event(dict(event(), occurred_at=None))
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(event()))
    records, warnings = read_events(path)
    assert not records and "incomplete" in warnings[0]


def test_asset_traversal_and_symlink_escape_are_rejected(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    secret = tmp_path / "ingest-token"
    secret.write_text("secret")
    (assets / "escape").symlink_to(secret)
    for url in ("/assets/../ingest-token", "/assets/escape"):
        with pytest.raises(FileNotFoundError):
            safe_asset(tmp_path, url)


@pytest.mark.parametrize("fields", [{"media": [None]}, {"evidence": [42]}, {"tags": [{}]}, {"occurred_at": 1e300}, {"status": []}, {"media": [{"url": 42}]}])
def test_bad_direct_append_does_not_poison_history(tmp_path, fields):
    path = tmp_path / "events.jsonl"
    path.write_text(json.dumps(dict(event(), **fields)) + "\n" + json.dumps(event()) + "\n")
    records, warnings = read_events(path)
    assert len(records) == 1 and len(warnings) == 1


def test_http_ingest_auth_host_origin_and_media_ranges(tmp_path):
    app = Journal(tmp_path, record=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.journal = app
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        request = urllib.request.Request(base + "/api/events", json.dumps(event()).encode(), {"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 401
        request.add_header("Authorization", f"Bearer {app.token}")
        request.add_header("Origin", "https://attacker.invalid")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 403
        request.remove_header("Origin")
        assert urllib.request.urlopen(request).status == 201
        assert urllib.request.urlopen(request).status == 200
        invalid = urllib.request.Request(base + "/api/events", headers={"Host": "attacker.invalid"})
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(invalid)
        assert error.value.code == 403
        (tmp_path / "assets").mkdir(exist_ok=True)
        (tmp_path / "assets/video.mp4").write_bytes(b"0123456789")
        request = urllib.request.Request(base + "/assets/video.mp4", headers={"Range": "bytes=2-5"})
        response = urllib.request.urlopen(request)
        assert response.status == 206 and response.read() == b"2345"
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(base + "/assets/%2e%2e/ingest-token")
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        app.close()


def test_cloud_replica_never_accepts_writes(tmp_path):
    app = Journal(tmp_path, readonly=True)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.journal = app
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/events", json.dumps(event()).encode())
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 403
    finally:
        server.shutdown()
        server.server_close()
