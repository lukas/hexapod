"""Synthetic offline workload comparison, not a measurement of a past campaign."""
from __future__ import annotations

import json

from rl_move.scripts.run_rl_walk_trial import JobHealthGuard, read_only_assessment


class FixtureClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return 1000.0 + self.now

    def sleep(self, seconds):
        self.now = round(self.now + seconds, 9)


def healthy_feedback(stamp):
    return {"ok": True, "t_unix": stamp, "live": 18,
            "roll_deg": 1., "pitch_deg": 2., "gyro_dps": [0.] * 3,
            "joints": [{"deg": 5., "cur_a": .1, "temp_c": 30.,
                        "load_pct": 4., "volt": 12.} for _ in range(18)]}


def benchmark() -> dict:
    clock = FixtureClock()
    recorded = []
    automated = read_only_assessment(
        lambda: healthy_feedback(clock.time()),
        lambda: {"demo": {"running": False}}, lambda: None,
        JobHealthGuard(), clock=clock,
        record=lambda feedback, _: recorded.append(feedback))
    # Explicit baseline: the same acquisitions each require one external
    # decision and summary. This is a workload assumption, not recovered usage.
    baseline_guard = JobHealthGuard()
    baseline_fresh = sum(baseline_guard.observe(sample, sample["t_unix"]) is not None
                         for sample in recorded)
    return {"fixture": "30-second healthy stopped-worker assessment",
            "comparison_basis": "synthetic per-sample decision/summary baseline",
            "baseline": {"decision_calls": len(recorded), "summary_calls": len(recorded),
                         "safety_samples": len(recorded), "fresh_safety_samples": baseline_fresh},
            "automated": {"decision_calls": 0, "summary_calls": 1,
                          "safety_samples": automated["safety_samples"],
                          "fresh_safety_samples": automated["fresh_safety_samples"],
                          "elapsed_s": automated["elapsed_s"]},
            "safety_samples_removed": 0, "network_calls": 0, "camera_owners_created": 0}


if __name__ == "__main__":
    print(json.dumps(benchmark(), indent=2))
