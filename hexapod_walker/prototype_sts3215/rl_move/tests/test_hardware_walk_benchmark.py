"""Saved evidence only: no robot, model rollout or network is required."""
import csv
import json
import math

import pytest

from rl_move.scripts import hardware_walk_benchmark as benchmark
from rl_move.scripts.hardware_walk_benchmark import analyze_trial


def save_trial(path, *, policy=None, rows=None, results=None):
    log = "robot_rl_drive_saved.csv"
    if rows is None:
        rows = [
            {"phase": "waiting", "mono_s": 10, "learned_policy_active": 0},
            {"phase": "walk", "mono_s": 10.1, "learned_policy_active": 1},
            {"phase": "walk", "mono_s": 10.2, "learned_policy_active": 1},
        ]
    with (path / log).open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)
    entry = {"phase": "backward", "request": {"vx": -.06, "vy": 0},
             "result": {"ok": True, "mode": "drive", "fell": False}, "robot_logs": [log]}
    (path / "summary.json").write_text(json.dumps({
        "ok": True, "policy": policy, "results": results if results is not None else [entry],
    }))
    return entry


@pytest.mark.parametrize("policy,source", [
    ([{"phase": "backward", "name": "walk-v2", "file": "/policies/walk-v2.json",
       "source": "robot_debug.jsonl:debug_start"}], "robot_debug.jsonl:debug_start"),
    ({"walk": {"run": "walk-v2"}}, "legacy summary.policy.walk; not controller-confirmed"),
    (None, None),
])
def test_current_and_legacy_policy_identity_excludes_lower(tmp_path, policy, source):
    entry = save_trial(tmp_path)
    lower = {"phase": "planned_lower", "result": {"mode": "step_margin2", "ok": True}}
    save_trial(tmp_path, policy=policy, results=[entry, lower])
    report = analyze_trial(tmp_path)
    assert [ep["phase"] for ep in report["episodes"]] == ["backward"]
    assert report["policy"] == ("walk-v2" if policy else None)
    identity = report["episodes"][0]["policy_identity"]
    assert (identity["source"] if identity else None) == source
    assert report["excluded_results"] == [{"phase": "planned_lower", "reason": "Not a drive/walk result."}]
    assert report["episodes"][0]["engaged_wall"]["seconds"] == pytest.approx(.1)
    assert not report["episodes"][0]["motion"]["available"]


def test_unique_trace_binding_and_phase_identity(tmp_path):
    entry = save_trial(tmp_path)
    missing = {**entry, "phase": "forward", "robot_logs": []}
    duplicate = {**entry, "phase": "left"}
    policy = [{"phase": phase, "name": name} for phase, name in
              (("backward", "backward-policy"), ("forward", "other-policy"))]
    save_trial(tmp_path, policy=policy, results=[entry, missing, duplicate])
    report = analyze_trial(tmp_path)
    assert report["policy"] is None
    assert len(report["episodes"]) == 1
    assert report["episodes"][0]["policy"] == "backward-policy"
    assert [ep["phase"] for ep in report["excluded_results"]] == ["forward", "left"]


def test_file_only_controller_identity_is_preserved(tmp_path):
    identity = {"phase": "backward", "name": None, "file": "/policies/exact.json",
                "source": "robot_debug.jsonl:debug_start"}
    save_trial(tmp_path, policy=[identity])
    report = analyze_trial(tmp_path)
    assert report["policy"] == "/policies/exact.json"
    assert report["episodes"][0]["policy_identity"] == identity


@pytest.mark.parametrize("name", [None, "same-display-name"])
def test_repeat_groups_do_not_pool_unknown_or_different_policy_files(tmp_path, monkeypatch, name):
    def trial(path):
        return {"episodes": [{"continuous_60s_evidence": True, "recorded_success": True,
            "recorded_fell": False, "motion": {"available": True}, "policy": name,
            "policy_identity": {"name": name, "file": str(path)} if name else None,
            "phase": "backward", "request": {"vx": -.06, "vy": 0}, "trace_sha256": path.name}]}
    monkeypatch.setattr(benchmark, "analyze_trial", trial)
    report = benchmark.analyze([tmp_path / str(i) for i in range(3)])
    assert not report["three_repeat_duration_and_pose_evidence"]
    assert len(report["matched_repeat_groups"]) == (3 if name else 0)


def test_blank_primary_engagement_uses_the_same_explicit_flag(tmp_path):
    rows = [{"phase": "walk", "mono_s": 10 + i * .1, "learned_policy_active": "",
             "walk_engaged": 1, "gyro_x_dps": 3, "gyro_y_dps": 4, "gyro_z_dps": 0}
            for i in range(2)]
    save_trial(tmp_path, rows=rows)
    episode = analyze_trial(tmp_path)["episodes"][0]
    assert episode["engaged_wall"]["flag"] == "walk_engaged"
    assert episode["attitude"]["gyro_vector_dps"] == {"n": 2, "rms": 5, "peak": 5}


def test_attitude_known_values_use_only_active_valid_body_samples(tmp_path):
    rows = []
    for i, (phase, active, gyro, roll, pitch, stale, imu_ok) in enumerate([
        ("waiting", 0, 900, 900, 900, 0, 1),
        ("walk", 1, 3, 1, 2, 0, 1),
        ("walk", 1, 900, 900, 900, 1, 1),
        ("walk", 1, 900, 900, 900, 0, 0),
        ("walk", 1, 6, 3, 6, 0, 1),
        ("tail", 0, 900, 900, 900, 0, 1),
    ]):
        rows.append({"phase": phase, "learned_policy_active": active,
                     "mono_s": 10 + i * .1, "t_s": i / 100,
                     "gyro_x_dps": gyro, "gyro_y_dps": gyro * 4 / 3, "gyro_z_dps": 0,
                     "body_roll_deg": roll, "body_pitch_deg": pitch,
                     "uncal_roll_deg": 999, "uncal_pitch_deg": 999,
                     "stale_feedback": stale, "imu_ok": imu_ok, "imu_age_ms": 12,
                     "snapshot_seq": i})
    save_trial(tmp_path, rows=rows)
    episode = analyze_trial(tmp_path)["episodes"][0]
    attitude = episode["attitude"]
    assert episode["engaged_wall"]["seconds"] == pytest.approx(.3)
    assert episode["nominal_trace_span_s"] == pytest.approx(.03)
    assert attitude["gyro_vector_dps"] == {"n": 2, "rms": math.sqrt(62.5), "peak": 10}
    assert attitude["body_tilt"] == {
        "roll": {"n": 2, "peak_to_peak_deg": 2, "std_deg": 1},
        "pitch": {"n": 2, "peak_to_peak_deg": 4, "std_deg": 2},
    }
    assert attitude["excluded_invalid_feedback_rows"] == 2
    assert attitude["freshness_unknown_rows"] == 0
    assert attitude["imu_age_ms"]["max"] == 12


@pytest.mark.parametrize("missing", ["mono_s", "learned_policy_active", "body_tilt"])
def test_missing_evidence_stays_unknown(tmp_path, missing):
    rows = [{"phase": "run", "mono_s": 10 + i * .1, "t_s": i * .1,
             "learned_policy_active": 1, "gyro_x_dps": 3, "gyro_y_dps": 4, "gyro_z_dps": 0,
             "uncal_roll_deg": i * 100, "uncal_pitch_deg": i * 100,
             "body_roll_deg": i, "body_pitch_deg": i} for i in range(2)]
    for row in rows:
        for key in (("body_roll_deg", "body_pitch_deg") if missing == "body_tilt" else (missing,)):
            del row[key]
    save_trial(tmp_path, rows=rows)
    attitude = analyze_trial(tmp_path)["episodes"][0]["attitude"]
    if missing == "body_tilt":
        assert attitude["body_tilt"]["roll"]["peak_to_peak_deg"] is None
        assert attitude["body_tilt"]["pitch"]["std_deg"] is None
        assert attitude["freshness_unknown_rows"] == 2
    else:
        assert attitude["available"] is False
