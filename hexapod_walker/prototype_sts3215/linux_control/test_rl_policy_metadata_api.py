"""Metadata reads omit actor weights without changing full-file exports."""
from io import BytesIO
import json

import pytest

from api.rl import RlApi
import event_log
import web_drive


def _get(monkeypatch, api, path):
    monkeypatch.setattr(web_drive, "BENCH", api)
    monkeypatch.setattr(event_log, "emit_http", lambda *a, **kw: None)
    monkeypatch.setattr(event_log, "emit_api_error", lambda *a, **kw: None)
    handler = web_drive.Handler.__new__(web_drive.Handler)
    handler.path, handler.command = path, "GET"
    handler._peer = lambda: "test"
    handler.wfile = BytesIO()
    headers = {}
    handler.send_response = lambda code: setattr(handler, "_code", code)
    handler.send_header = lambda key, value: headers.__setitem__(key, value)
    handler.end_headers = lambda: None
    handler.do_GET()
    return handler._code, headers, handler.wfile.getvalue()


@pytest.fixture
def policy_files(tmp_path):
    api = RlApi()
    api.UPLOAD_POLICIES_DIR = tmp_path / "uploads"
    api.POLICIES_DIR = tmp_path / "repo"
    api.UPLOAD_POLICIES_DIR.mkdir()
    api.POLICIES_DIR.mkdir()
    name = "selected.json"
    meta = {"name": "selected transformer", "obs_dim": 74 * 16,
            "tf_n_frames": 16, "training_hz": 50., "phase_hz": 1.3}
    # Exercise real lookup precedence: the same name in uploads shadows repo.
    (api.POLICIES_DIR / name).write_text('{"meta":{"name":"wrong repo actor"}}')
    text = json.dumps({"meta": meta, "transformer": {"weights": "X" * 1_000_000}}, indent=1) + "\n"
    (api.UPLOAD_POLICIES_DIR / name).write_text(text)
    return api, name, meta, text


def test_metadata_route_preserves_selected_metadata_and_omits_large_actor(monkeypatch, policy_files):
    api, name, meta, full_text = policy_files
    code, headers, body = _get(monkeypatch, api,
                              f"/api/rl/policies/{name}?metadata_only=1")
    assert code == 200
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body) == {"ok": True, "file": name, "meta": meta}
    assert len(body) < 300 and len(full_text) > 1_000_000
    assert int(headers["Content-Length"]) == len(body)


@pytest.mark.parametrize("suffix", ["", "?metadata_only=0"])
def test_full_export_default_is_byte_for_byte_unchanged(monkeypatch, policy_files, suffix):
    api, name, _, full_text = policy_files
    code, _, body = _get(monkeypatch, api, f"/api/rl/policies/{name}{suffix}")
    assert code == 200 and body == full_text.encode()
    assert api.get_rl_policy(name) == full_text


@pytest.mark.parametrize("query", ["metadata_only=", "metadata_only=true",
                                  "metadata_only=1&metadata_only=0"])
def test_invalid_metadata_option_never_returns_weights(monkeypatch, policy_files, query):
    api, name, _, _ = policy_files
    code, _, body = _get(monkeypatch, api, f"/api/rl/policies/{name}?{query}")
    assert code == 400
    assert json.loads(body)["error"] == "metadata_only must be 0 or 1"


@pytest.mark.parametrize("payload", ["not json", "{}", '{"meta":null}', "[]"])
def test_metadata_read_refuses_bad_artifact_without_full_export(monkeypatch, policy_files, payload):
    api, name, _, _ = policy_files
    (api.UPLOAD_POLICIES_DIR / name).write_text(payload)
    code, _, body = _get(monkeypatch, api, f"/api/rl/policies/{name}?metadata_only=1")
    assert code == 400 and json.loads(body)["ok"] is False
    assert api.get_rl_policy(name) == payload


def test_missing_selected_file_stays_missing(monkeypatch, policy_files):
    api, _, _, _ = policy_files
    code, _, body = _get(monkeypatch, api,
                        "/api/rl/policies/missing.json?metadata_only=1")
    assert code == 404 and json.loads(body)["ok"] is False
