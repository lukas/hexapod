import json

import pytest

from rl_move.scripts import record_experiment_usage as usage


def record(response="r1", **overrides):
    return {"type": "token_usage_record", "timestamp": "2026-12-18T01:00:00Z",
            "payload": {"response_id": response, "thread_id": "parent",
                        "usage": {"input_tokens": 100, "cached_input_tokens": 80,
                                  "output_tokens": 10, "reasoning_output_tokens": 4,
                                  **overrides}}}


def append(path, *records):
    with path.open("a") as stream:
        for value in records:
            stream.write(json.dumps(value) + "\n")


def test_incremental_deduplication_and_private_content_exclusion(tmp_path):
    source = tmp_path / "rollout.jsonl"
    append(source, record("old"))
    cursor = usage.mark(source, "experiment")
    append(source, {"type": "response_item", "payload": "PRIVATE CONTENT"},
           record(), record(), record("r2"))
    result = usage.collect(cursor)
    assert result["observed_model_responses"] == 2
    assert result["duplicate_usage_records"] == 1
    assert result["uncached_input_tokens"] == 40
    assert result["total_tokens"] == 220  # reasoning already included in output
    assert result["actual_cost_usd"] is None
    assert result["bytes_read"] == source.stat().st_size - cursor["offset"]
    assert "PRIVATE CONTENT" not in json.dumps(result)
    assert result["motion_authority"] is False
    assert usage.collect(cursor)["tokens"] == result["tokens"]


def test_partial_lines_and_later_collect(tmp_path):
    source = tmp_path / "rollout.jsonl"
    source.write_text('{"partial":')
    cursor = usage.mark(source, "experiment")
    with source.open("a") as stream:
        stream.write('"before baseline"}\n' + json.dumps(record()))
    result = usage.collect(cursor)
    assert result["observed_model_responses"] == 0
    assert result["trailing_incomplete_record"] is True
    with source.open("a") as stream:
        stream.write("\n")
    assert usage.collect(cursor)["observed_model_responses"] == 1


@pytest.mark.parametrize("mutation", ["truncate", "replace", "rewrite"])
def test_changed_source_refused(tmp_path, mutation):
    source = tmp_path / "rollout.jsonl"
    append(source, record())
    cursor = usage.mark(source, "experiment")
    if mutation == "truncate":
        source.write_text("")
    elif mutation == "replace":
        replacement = tmp_path / "other"
        replacement.write_bytes(source.read_bytes())
        replacement.replace(source)
    else:
        source.write_text(source.read_text().replace('r1', 'r2'))
    with pytest.raises(ValueError, match="source changed"):
        usage.collect(cursor)


@pytest.mark.parametrize("values", [{"input_tokens": -1}, {"output_tokens": True},
                                   {"cached_input_tokens": 101}])
def test_invalid_counters_refused(tmp_path, values):
    source = tmp_path / "rollout.jsonl"
    source.touch()
    cursor = usage.mark(source, "experiment")
    append(source, record(**values))
    with pytest.raises(ValueError):
        usage.collect(cursor)


def test_conflicting_receipts_not_silently_counted(tmp_path):
    source = tmp_path / "rollout.jsonl"
    source.touch()
    cursor = usage.mark(source, "experiment")
    append(source, record(), record(output_tokens=11))
    with pytest.raises(ValueError, match="conflicting duplicate"):
        usage.collect(cursor)


def test_window_is_bounded(tmp_path, monkeypatch):
    source = tmp_path / "rollout.jsonl"
    source.touch()
    cursor = usage.mark(source, "experiment")
    append(source, record())
    monkeypatch.setattr(usage, "MAX_WINDOW_BYTES", 1)
    with pytest.raises(ValueError, match="window exceeds"):
        usage.collect(cursor)


def test_oversized_record_not_silently_omitted(tmp_path, monkeypatch):
    source = tmp_path / "rollout.jsonl"
    source.touch()
    cursor = usage.mark(source, "experiment")
    append(source, record())
    monkeypatch.setattr(usage, "MAX_LINE_BYTES", 1)
    with pytest.raises(ValueError, match="receipt incomplete"):
        usage.collect(cursor)


@pytest.mark.parametrize("target,alias", [
    ("source", None), ("cursor", None), ("source", "symlink"),
    ("cursor", "symlink"), ("source", "hardlink"), ("cursor", "hardlink"),
])
def test_cli_output_cannot_replace_input(tmp_path, monkeypatch, target, alias):
    import os
    source = tmp_path / "rollout.jsonl"
    append(source, record())
    cursor = tmp_path / "cursor.json"
    cursor.write_text(json.dumps(usage.mark(source, "experiment")))
    append(source, record("r2"))
    original = {p: p.read_bytes() for p in (source, cursor)}
    protected = source if target == "source" else cursor
    output = protected
    if alias:
        output = tmp_path / "alias.json"
        if alias == "symlink":
            output.symlink_to(protected)
        else:
            os.link(protected, output)
    monkeypatch.setattr("sys.argv", ["usage", "collect", str(cursor), "--output", str(output)])
    with pytest.raises(SystemExit) as result:
        usage.main()
    assert result.value.code == 2
    assert {p: p.read_bytes() for p in original} == original
