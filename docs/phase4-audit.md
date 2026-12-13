# Phase 4 audit — production infrastructure

Baseline: backend `phase-2-ai-editing-rendering` @ `d3674a2` (Phase 1 PR #3,
Phase 2 PR #4 stacked, both open, none merged). Frontend Phase 3 @ `fdee445`
(PRs #29/#30/#31). Deployment is unchanged: **not deployed**; merging is
deliberately avoided because it triggers production Space sync / prod E2E.

## Traced job lifecycle (submission → download)

1. `POST /clips` (`api.py`) — API-key auth, SSRF/source validation, then
   `jobs.create_job`: validates Phase 1 selection config, derives the worker
   job ID from the quota-managed `client_job_id` when present (**idempotent
   resubmission**: existing row returns the same ID, no second workspace or
   worker), writes `clipforge-options.json` atomically, reserves an admission
   slot inside `JobStore.create` (`BEGIN IMMEDIATE`, counts PENDING+RUNNING
   including active edit renders), submits `_run_job` to a bounded
   `ThreadPoolExecutor` (`CLIPFORGE_MAX_WORKERS`, default 1; admission cap
   workers×3). Source URLs are never stored in SQLite (bearer credentials).
2. `_run_job` (`renderer/jobs.py`) — stages the source to `source.media.part`
   then `os.replace` (size-capped download, `CLIPFORGE_MAX_SOURCE_BYTES`
   default 500 MB), probes duration, enforces the per-job reserved ceiling
   (`max_source_duration_seconds` from ClipForge billing), runs the Phase 1/2
   pipeline, validates renders (Phase 2 `_validate_rendered_output`), writes
   `clips.zip` + manifest, marks COMPLETED with `artifact_path`. Any exception
   → FAILED with truncated `failure_reason`.
3. Browser disconnect never cancels work: execution is server-side on the
   executor; quota is reserved/settled by the frontend/Supabase layer before
   submission and is not released on disconnect. Verified by code path.
4. Startup recovery: `JobStore.recover_interrupted` requeues PENDING/RUNNING
   jobs whose fully staged `source.media` survives; others are FAILED.
   Edit renders in `edit.json` are resumed under the same admission limit.
5. Retention: hourly sweep (`CLIPFORGE_CLEANUP_INTERVAL_SECONDS`, min 300s)
   deletes terminal jobs older than `CLIPFORGE_JOB_RETENTION_SECONDS`
   (min 3600s, default 7d), workspace first, then the row re-checked by state.
6. Manual retry: `POST /retry/{id}` → `retry_job` requires a complete staged
   source (and staged B-roll), rejects quota-managed jobs direct retries,
   atomically increments `attempt_count` (max 3) via `retry_failed`.
7. Downloads: backend serves the artifact only when the job is COMPLETED and
   the file exists; the frontend proxy (`/api/studio/**`) mints a fresh
   short-lived Supabase signed URL per request, so signed-URL refresh is
   inherent and expired URLs are never reused. Ownership/quota checks live in
   the frontend/Supabase layer; the backend key check is the trust boundary
   between the two services.
8. Observability today: key-protected `GET /metrics` returns jobs-by-state,
   queue occupancy, disk retention info. Stdlib `logging` is used in a few
   failure paths without job correlation in most lines.

## Weaknesses found

W1. **Blind state transitions.** `JobStore.update` accepts any state jump
(e.g. COMPLETED→PENDING, COMPLETED without an artifact) and any state string.
W2. **No failure classification.** Failures are free text; manual retry allows
retrying permanently-invalid inputs (bad media, duration-ceiling breach,
no-clips) up to the attempt cap, wasting worker slots. No retryable/permanent
signal is stored or surfaced.
3. **No stalled-job detection at runtime.** Recovery runs only at startup. A
RUNNING job whose thread died without an exception handler firing (or hung
in a long subprocess) occupies an admission slot forever.
4. **No timing data.** Only `created_at`/`updated_at` exist; queue wait and
processing duration cannot be reported, so `/metrics` lacks operational
signal (retry counts, failure categories, durations).
5. **Orphan workspaces leak.** A crash between `mkdir` and `JobStore.create`
leaves a job directory with no DB row; retention cleanup only iterates DB
rows, so orphans (and stale `.part` files inside them) are never removed.
6. **No global source-duration ceiling.** Only the per-job billing reservation
is enforced; operators cannot set a deployment-wide cap.
7. **Weak completion integrity at the API boundary.** Download checks
`is_file()` but not non-empty; a zero-byte artifact would be served as a
valid zip.
8. **Cancellation is not safely supportable** for running jobs (pipeline
subprocesses have no handle; a queued callable would still execute). Not
implemented; documented instead of faked.

## Plan (additive, backward-compatible)

- `renderer/failure_policy.py`: pure failure classifier
  (permanent: invalid_media, quota_duration, no_clips; retryable:
  interrupted, worker_unavailable, download_transient, timeout, unknown).
- `JobStore`: validated transitions (known states; terminal states immutable
  through `update`; FAILED→PENDING only via `retry_failed`; COMPLETED
  requires an artifact reference), new columns `failure_category`,
  `started_at`, `finished_at` (additive migration), `operational_stats()`
  aggregates, `fail_stalled()` sweep. `get()` gains additive fields:
  `failure_category`, `failure_retryable`.
- `jobs.py`: structured-ish logs with job correlation (no URLs/secrets),
  permanent-failure rejection in `retry_job`, archive non-empty check before
  COMPLETED, global `CLIPFORGE_MAX_SOURCE_DURATION_SECONDS` ceiling (0=off),
  periodic stalled sweep + orphan-workspace sweep in the cleanup thread,
  richer `runtime_metrics` (failure categories, retry counts, average queue
  wait/processing durations from real timestamps, configured limits).
- `api.py`: zero-byte artifact → 409 on download endpoints; status payload
  gains the additive fields automatically.
- `capabilities.py`: expose configured processing limits (non-secret).
- Tests: `tests/test_phase4_infrastructure.py` plus minimal adjustments to
  two existing store tests that completed jobs without an artifact path.
- Frontend: no change required — additive fields are ignored by existing
  clients; polling/retry/signed-URL refresh already verified in Phase 3.
  Frontend typecheck/build re-run as regression.

Explicitly not done: no queue/storage replacement (evidence does not justify
migration), no multi-process executor (single-container deployment model),
no automatic background retries beyond bounded manual retry (non-idempotent
render submissions are reconciled by the existing client-job-id idempotency),
no job cancellation endpoint (W8).
