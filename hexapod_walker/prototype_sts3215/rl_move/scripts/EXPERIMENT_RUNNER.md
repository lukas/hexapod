# Bounded experiment execution and review

`run_rl_walk_trial` keeps the existing controller, recorder and health guard.
One process owns the bounded execution and writes a compact `checkpoint.json`;
read that file at a decision boundary instead of repeatedly reconstructing the
run from full telemetry. It contains identities, phase, last source timestamp,
health, elapsed time, usage, budgets and logging errors. It is historical
evidence, never authority to resume motion after a pause or restart.

Campaign authorization comes from the current operator instructions. A saved
checkpoint or this implementation guide does not grant motion admission.

## Assessment and support

The explicit `--job assess` mode collects at least 30 seconds of elapsed
read-only evidence (up to 120 with `--assessment-s`). It refuses an active or
unverifiable worker and sends no stop, pose, marker or recorder-control request
to the robot. It reuses the selected camera recorder. Each feedback acquisition
passes through `JobHealthGuard`; duplicate timestamps do not vote, stale data
does not certify health, and three fresh confirming samples still establish a
hard fault. It records confirmed faults and camera gaps throughout the window.
An assessment never starts recovery or grants motion permission. The ordinary
single-job path retains its verified-hold versus confirmed-hard-fault behavior.

## Evidence and budgets

Optional `--labbook-outbox DIR` publishes one source-timed shared-schema event
per `runner-<hash>.json`, using fsync and atomic rename. Lifecycle records are
created at the runner's event time, never restamped by ingestion. The independent
Labbook ingester owns delivery and receipts. Outbox/checkpoint write failures are
reported and counted; they do not remove physical support. No additional live
preflight reads or camera owners are added, and no clip is implicitly requested.
The local Labbook observer consumes `/Users/lukas/.hexapod/labbook-outbox`; that
directory can be supplied as the outbox for an authorized runner. Lifecycle
records link to existing local checkpoint/review/audit files.
These are local evidence paths, not cloud-hosted or playable media assets.

For a bounded close/overhead recording around a supervised recovery, use
`uv run python -m rl_move.scripts.record_existing_views --output NEW_DIRECTORY
--seconds 180` from the prototype directory. This reuses the existing preview
service, captures source timestamps, enforces the disk reserve and stops on stale
frames. Touch `NEW_DIRECTORY/STOP` to finalize early. It sends no motor commands
and is not a motion watchdog. This replaces copying a new dual-view recorder
script for every recovery stage.
Add `--extra-view http://127.0.0.1:PORT/preview/INDEX.jpg` for another existing
camera service; repeat it for additional views. The recorder assigns these
`camera2`, `camera3`, and subsequent filenames and saves each source URL in its
metadata. It does not restart or take ownership of any camera.

Supply campaign, robot and deployed commit identities with `--campaign-id`,
`--robot-id` and `--code-commit` when known. An IP is not robot identity and host
HEAD is not proof of deployed code. The run defaults to its unique output name;
`--run-id` is an explicit correlation label. Actual policy identity comes only
from controller results or their bound, already downloaded debug header. Missing
identity stays unknown. Summaries no longer reread a generic configured slot.

The checkpoint separates HTTP response bytes from review response bytes. Review
budgets default to 6 decisions, 8 summaries, 64 KiB responses and 48,000 context
tokens per run. These are workflow budgets, not thresholds that terminate safety
sampling or control. The runner records its own summary and request counters;
external model usage must come from measured public execution metadata. Zero
runner decision calls does not claim that the surrounding chat used no model.
High-rate drive samples remain in `events.csv`; stdout emits bounded transition
messages, not one full telemetry dump per poll. `stdout_bytes` and suppressed
sample-summary counts make that reduction inspectable without deleting evidence.

## Offline improvement loop

At completion or failure, after control and recorder cleanup, the runner performs
one bounded deterministic review automatically. It writes
`efficiency_audit.jsonl` (public labels, fingerprints and counters only) and
`efficiency_review.json` (deduplicated backlog). Optional `--efficiency-audit`
merges measured external agent usage; invalid or oversized external input is
visibly rejected without discarding the runner's own report. Review/logging
failures cannot issue control commands or remove support.

To review a separate bounded metadata batch or replay the synthetic benchmark:

```sh
uv run python -m rl_move.scripts.review_experiment_efficiency audit.jsonl --output backlog.json
uv run python -m rl_move.scripts.benchmark_experiment_runner
```

The audit schema is enforced by `validate_event`: event/run IDs, occurrence
timestamp, kind, operation label, optional SHA-256 content/state fingerprints,
measured usage counters, and a safety-sample flag. Never export raw prompts,
private reasoning, conversation text or tool/document bodies into this input.
The reader refuses unknown fields, lines above 16 KiB, inputs above 2 MiB, or
more than 2,000 events. Runner metadata collection also caps at 2,000 events,
counts dropped metadata, and marks report coverage; it never drops safety reads.
Review has no network/model invocation or automatic edit.

Each backlog item has a stable rule ID, count, bounded evidence IDs, affected
runs and a reusable-code or best-practice proposal. Repeated unchanged reads,
plans, unnecessary polling, duplicate documentation and budget overruns are
deduplicated. Safety observations are exempt from polling/read deduplication.

Machine-owned routine work is health sampling/voting, elapsed assessment,
checkpoint updates, lifecycle timestamps, outbox persistence, identity extraction,
usage arithmetic and deduplication. A model is needed at a new hypothesis or
interpretation boundary, not for each read, unchanged plan or copied summary.

Run the review once after a bounded batch. Three identical non-safety reads or
plans, four consecutive polls with unchanged state, two copies of a document,
or any per-run budget overrun qualify an item for one small refactor task.
Review the evidence IDs first; implement a reusable function for repeated
operations or one canonical best-practice entry for a repeated procedural rule.
Future edits stay in an isolated offline branch with fixture replay and ordinary
review. The reviewer does not create recursive model tasks, auto-edit the live
controller, deploy, or change campaign authorization. The elapsed assessment,
compact checkpoint, local lifecycle outbox and local policy-summary extraction
are the concrete simplifications implemented in this change.

The synthetic benchmark compares the same 151 fresh safety acquisitions over
30 seconds. Its explicit per-sample external-bookkeeping baseline has 151
decisions and 151 summaries; reusable assessment has zero model decisions and
one result summary. No safety sample is removed. This proves the mechanics of
the fixture, not measured savings from a historical campaign or hardware
readiness. Test results and generated reports belong outside Git.
