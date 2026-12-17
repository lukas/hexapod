# Hexapod experiment journal

A passive, local-first website for reviewing physical experiments, simulation results, interventions and corrections. It retires the need to browse scattered `/tmp` videos or manually upload each trial. It is additive because the existing control tools do not provide a passive, timestamped review journal.

## Run

From this checkout, after `uv sync --frozen` and installing ffmpeg:

```sh
uv run python -m experiment_journal.server --port 8770
```

Open <http://127.0.0.1:8770>. Local access binds only loopback. The Mac installation uses `com.lukas.hexapod-journal` in the user's LaunchAgents directory so capture continues after the chat closes. Restart only that journal agent after code changes. Do not restart cameras, fleet observers or robot services to operate the journal.

Data lives in `~/.hexapod/journal`, outside Git. `events.jsonl` is the append-only event history; `assets/imported` preserves finalized historical evidence and source hashes; `assets/recordings` contains ordinary 640px activity; `assets/clips` preserves notable 1280px preview clips. The source camera is sampled twice per second. Actual encoded dimensions are shown; this is not native 4K capture. See [RECORDING.md](RECORDING.md) for timing precision, memory/storage caps and the concrete native-camera integration point.

Storage budgets are 1 GiB ordinary, 2 GiB notable, and 1 GiB imported. Ordinary clips expire oldest first. Notable evidence is retained; new notable capture is refused visibly when full. Saving pauses below 3 GiB free disk. Events and provenance remain available after ordinary footage expires. Ingestion caps the event history and telemetry stream at64MiB each and rejects further writes with an archive/rotation instruction; direct file writers must respect the same limit.

## Append an event

Write one concise **public decision summary**, with source timestamps and evidence. Do not record private model reasoning. The contract is executable in `store.validate_event`; obtain the current example at `GET /api/manifest` or the website's **Agent integration** button.

```sh
uv run python -m experiment_journal.ingest /absolute/path/to/event.json
```

Required fields: `id`, timezone-bearing `occurred_at`, `title`, `summary`, `kind`, `environment`, `status`. Unknown source time may be `null` only with a `timestamp_note`; receipt or filesystem modification time must not substitute for source time. Kinds: `experiment`, `intervention`, `correction`, `observation`. Environments: `hardware`, `simulation`, `analysis`, `planned`. Statuses: `completed`, `incomplete`, `planned`, `failed`. Completion describes the trial's execution, not success of the robot capability; state the observed outcome and confounds explicitly.

Useful fields: `hypothesis`, `action`, `expected`, `observed`, `correction`, `tags`, `evidence`, `media`, `supersedes`. Each evidence item contains `path`, `label` and preferably `sha256`. Media URLs must be journal `/assets/` paths, with actual `width`, `height`, `duration_seconds`, source `start_at`, `frames_url`, and `telemetry_url` when available. Imported summaries explicitly identify retrospective reconstruction.

Identical IDs/content are idempotent. A changed conclusion is a new event with a new ID and `supersedes`; never rewrite history. The CLI uses `flock`, validation and `fsync`. A direct writer must acquire an exclusive `flock` on `events.jsonl`, append one complete JSON object plus newline, flush and release. Invalid or partial rows produce visible warnings and are not treated as events.

HTTP alternative: `POST /api/events` with JSON and `Authorization: Bearer <token>`. Read the token locally from `~/.hexapod/journal/ingest-token` (mode0600); never put it in URLs, Git or the cloud replica. The API rejects cross-origin ingestion. An existing id returns200; new event201; conflicting content400.

Set `notable:true` (also automatic for intervention/correction) to preserve a clip around the event: 5 seconds before `occurred_at`, 10 seconds after `ended_at` or `occurred_at`. Send the event promptly; the ring holds at most90seconds/64MiB. The event interval must be≤60seconds; split a longer trial into bounded markers. An ingestion acknowledgement does not mean encoding is done. `event.clip_status` explains unavailable/queued capture; finalized `event.media` entries carry the actual coverage, source-time frame map and gaps. Historical markers outside the ring cannot reconstruct absent footage.

## Passive telemetry

The controller may append source-stamped telemetry to `~/.hexapod/journal/telemetry.jsonl`, or `POST /api/telemetry` with the same token. Each row has `source_at` with timezone, and optional `voltage`, `current_ma` (**maximum single-servo current**, not bus total), `max_temp_c`, `roll_deg`, `pitch_deg`. Raw feedback envelopes with `t_unix`, per-sensor timestamps and joints are accepted by the recorder's file reader. It reads only a bounded tail; no robot endpoint is polled. Keep per-sensor times when different, and rotate this controller stream as needed; completed clip sidecars preserve their interval.

The viewer maps playback to per-frame source timestamps before finding telemetry. It withholds measurements more than3seconds from the source frame and labels recording gaps. Missing source timestamps remain unsynchronized. Camera publication times are retained as supplied; the current camera service does not expose sensor exposure timestamps and reads JPEG/header metadata separately, so identity may differ by one publication.

## Historical import

```sh
uv run python -m experiment_journal.import_evidence
```

The importer checks open files, stability, valid finalized video metadata and source SHA-256s before copying. It does not move or remove originals. The December16 campaign seed is evidence-specific; future experiments should use the ingestion interface. Source changes are preserved under hash-suffixed filenames rather than replacing older evidence. Import a new finalized controller directory with `--root /absolute/path/to/trial --no-seed`, then attach its returned `/assets/imported/` URLs to a new event.

## Private GCP replica

The Dockerfile runs only the read-only server on Cloud Run with a read-only dedicated GCS volume. It has no camera URL forwarding, robot routes, ingestion token or robot credentials. `cloud_sync.py` uploads completed assets before index snapshots using the computer's normal gcloud session. Its dedicated bucket must enforce public-access prevention, uniform access and no versioning/soft-delete accumulation. Retention deletions mirror only this journal's assets. A failed sync leaves the local journal working and the last uploaded replica dated visibly.

```sh
uv run python -m experiment_journal.cloud_sync \
  --gcloud /Users/lukas/.local/google-cloud-sdk/bin/gcloud \
  --bucket gs://l2k-infra-2026-hexapod-journal
```

The service uses Cloud Run IAM authentication. Browser access can use `gcloud run services proxy hexapod-journal --port=8771 --region=us-central1 --project=l2k-infra-2026 --account=lukeab@gmail.com`, then <http://127.0.0.1:8771>. A direct browser sign-in requires a dedicated IAP OAuth client; do not reuse the Family Agent client. Deployment details and current status are recorded outside Git in `~/.hexapod/journal/deployment.json` and the campaign's `journal-integration.json`.

## Validate

```sh
uv run python -m pytest experiment_journal/tests experiment_journal/test_import_evidence.py -q
node --check experiment_journal/static/app.js
```

Tests cover append-only identity, timestamp validation, malformed ingestion isolation, path/host/origin/auth boundaries, media byte ranges, read-only cloud writes, retention, passive telemetry, source-time event windows and real ffmpeg output using synthetic HTTP feeds. No hardware tests are needed or invoked by this website.
