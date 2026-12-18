# Experiment execution and ownership

`run_rl_walk_trial` keeps the existing controller, recorder and health guard.
One process owns the bounded execution and writes a compact `checkpoint.json`;
read that file at a decision boundary instead of repeatedly reconstructing the
run from full telemetry. It contains identities, phase, last source timestamp,
health, elapsed time, usage, budgets and logging errors. It is historical
evidence, never authority to resume motion after a pause or restart.

At the end, read `result.json` or `brief.md` first. These are projections of the
existing `summary.json`, which retains the full results and importer contract.
The compact result separates completed/failed/incomplete execution from the
hardware outcome, links existing evidence, and reports elapsed time, sample and
HTTP counts, measured response bytes, and up to three deterministic improvement
recommendations. `stdout_bytes` counts event messages, excluding readiness and
result-path markers. Missing observations and external model usage stay unknown.
The recorded last observation is historical, not a fresh claim about the robot.
Health-sample counters cover the instrumented host job/assessment observer only.
The normal cycle's legacy health checks and onboard guards remain active but
are not included in these counters; uninstrumented totals are reported as unknown.
Walking trials automatically reuse `hardware_walk_benchmark.analyze_trial` after
recording ends. `walk_metrics.json` retains full bound-trace analysis; `result.json`
includes cadence, current and body-motion measurements for up to eight episodes.
Missing or damaged evidence stays explicit. These descriptive measurements do
not establish calibrated foot slip, impact, displacement or hardware qualification.

Finalization stops the existing recording owner, collects communication evidence,
closes files and publishes one final lifecycle event. Repeated finalization on
the same runner does not repeat cleanup, review, counters or publication. A
recorder cleanup error is retained without suppressing the other cleanup steps
or replacing an earlier controller error. Finalization sends no motor commands.
Review camera evidence for feet, body support and actual task outcome before
the explicit support/release handoff; a completed runner does not establish a
safe torque release. No unattended release or physical retry is introduced.

Campaign authorization comes from the current operator instructions. A saved
checkpoint or this implementation guide does not grant motion admission.

## Component boundaries

| Responsibility | Existing owner | Boundary |
| --- | --- | --- |
| Select a hypothesis and experiment | Interactive assessment owner, or the RL campaign orchestrator for simulation training | Chooses bounded work; does not implement a second servo loop |
| Run a physical trial | This runner, or Robot Lab v2's queued runner | Owns the requested sequence, monitoring and final artifacts |
| Admit and execute robot motion | Onboard controller worker and bus guards | Owns live robot state, stop behavior and physical protection |
| Capture camera input | Existing preview service, or runner-owned native capture | `--vision-frame-url` reuses the service; omitting it selects native capture |
| Publish evidence | Local run files, then the independent Labbook ingester | Recording, ingestion and review do not authorize motion |
| Review progress and costs | Offline efficiency review and the advisory metaagent | Reports findings; does not dispatch hardware work |

The cloud RL orchestrator, Robot Lab v2's experiment queue, and the fleet/pose
service in `robot-lab` are different components. A paused queue does not stop an
independently launched assessment runner. Labbook and W&B preserve different
evidence: physical source-timed records and training metrics respectively.

The normal command path is experiment owner → bounded runner → onboard
controller → servo bus. This guide describes that path; it does not introduce a
new coordinator or prerequisite for an experiment.

## Status reads

`wait_job()` reads the existing `/api/calibrate` worker result/progress endpoint
and separately samples health. It does not poll the dashboard aggregate
`/api/rl/state`, whose `pose()` scans all 18 joint positions and which also
rebuilds plant, IMU and robot metadata already included in `/api/calibrate`.
The dashboard endpoint remains available for its UI callers.

Drive, course and joystick trials use the stop response's terminal result when
the controller explicitly reports an inactive session and a valid result.
Pending or incomplete responses use the existing worker wait. A failed terminal
result remains a failure. Camera checks, health sampling, source freshness and
original-error precedence are retained.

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
Without an outbox the runner writes its local checkpoint without constructing
an unused publication event.
The local Labbook observer consumes `/Users/lukas/.hexapod/labbook-outbox`; that
directory can be supplied as the outbox for an authorized runner. Lifecycle
records link to existing local checkpoint/review/audit files.
These are local evidence paths, not cloud-hosted or playable media assets.
Final events also link the compact result, brief and full summary when written.
The compact result distinguishes a local outbox publication from confirmed
Labbook delivery; it never claims the independent ingester has delivered it.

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

The checkpoint separates HTTP response bytes from review response bytes. Its
default review budgets (6 decisions, 8 summaries, 64 KiB responses and 48,000
context tokens) are diagnostic counters; they do not terminate safety sampling
or control. External model usage comes from measured execution metadata. Zero
runner decision calls does not mean the surrounding chat used no model.
All event details remain in `events.csv`; default stdout emits short lifecycle
and error messages plus a final result path. `--verbose` restores detailed event
transitions, while high-rate drive samples remain file-only. `stdout_bytes` and
suppressed summary counts make the reduction inspectable without deleting evidence.

For measured external usage, mark an explicit log window once, then collect its
appended usage counters after the run (the receipt tool is supplied alongside
this runner):

```sh
uv run python -m rl_move.scripts.record_experiment_usage mark /absolute/rollout.jsonl --run-id WINDOW --output /absolute/window-start.json
uv run python -m rl_move.scripts.record_experiment_usage collect /absolute/window-start.json --output /absolute/usage-receipt.json
```

Collection reads appended bytes only and exports counters, not chat content.
The immutable baseline can be recollected idempotently. Its scope is one log,
not an entire multi-agent campaign; dollar cost remains unknown. Pass
`--usage-receipt /absolute/usage-receipt.json` to link that receipt in the compact
result. The link may name a later collection; its availability at finalization
is recorded explicitly, and no unobserved usage total is inferred from it.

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

Backlog entries contain stable rule IDs and bounded evidence references.
Repeated reads, plans and documentation are advisory findings, not new trial
gates or automatically queued repair tasks. Safety observations are exempt from
polling deduplication. The review does not create model tasks, edit the live
controller, deploy, or change campaign authorization. Routine sampling,
checkpoints and ingestion stay in code; interpretation belongs at experiment
boundaries.

The synthetic benchmark compares the same 151 fresh safety acquisitions over
30 seconds. Its explicit per-sample external-bookkeeping baseline has 151
decisions and 151 summaries; reusable assessment has zero model decisions and
one result summary. No safety sample is removed. This proves the mechanics of
the fixture, not measured savings from a historical campaign or hardware
readiness. Test results and generated reports belong outside Git.
