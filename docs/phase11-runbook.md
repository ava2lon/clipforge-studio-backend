# ClipForge operations runbook (Phase 11)

## 1. Architecture in one paragraph

Next.js on Vercel (browser + server proxy routes, Supabase Auth/RLS/Storage)
calls a single FastAPI worker on Hugging Face with an API key. Jobs run on a
bounded thread pool over a SQLite store; artifacts persist to private
Supabase Storage from the frontend tier. Correlation IDs (`X-Correlation-ID`)
flow through backend requests and structured JSON logs carry them.

## 2. Environment reference (backend)

| Variable | Default | Purpose |
|---|---|---|
| `AVA2LON_STUDIO_API_KEY` | — (required) | API auth; missing = 503 fail-closed, refuses production startup |
| `CLIPFORGE_ENV` | unset | `production` enables fail-fast env validation |
| `CLIPFORGE_WORKDIR` | `/tmp/clipforge` | job files + SQLite; use durable disk in production |
| `CLIPFORGE_DB_PATH` | `$WORKDIR/clipforge.sqlite3` | job store |
| `CLIPFORGE_MAX_WORKERS` | 1 | concurrent media jobs (raise with CPU/RAM) |
| `CLIPFORGE_MAX_ACTIVE_JOBS` | workers × 3 | backpressure gate; excess submissions rejected with retry-later |
| `CLIPFORGE_MAX_RENDER_CONCURRENCY` | max active jobs | global concurrent edit renders |
| `CLIPFORGE_JOB_SUBMIT_RATE_PER_MINUTE` | 60 | per-IP submission rate limit (429) |
| `CLIPFORGE_MAX_SOURCE_BYTES` | 500 MB | ingestion ceiling |
| `CLIPFORGE_MAX_SOURCE_DURATION_SECONDS` | 0 = unset | optional duration ceiling |
| `CLIPFORGE_JOB_RETENTION_SECONDS` | 7 days | job/workspace retention |
| `CLIPFORGE_STALLED_JOB_SECONDS` | 7200 | heartbeat stall threshold |

Frontend server env: `NEXT_PUBLIC_SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_ANON_KEY`,
`SUPABASE_SERVICE_ROLE_KEY` (server-only), `AVA2LON_STUDIO_API_KEY` (server-only),
plus provider OAuth secrets where configured. Startup validation warns on
missing values (`src/instrumentation.ts`); nothing secret is ever exposed to
the browser bundle.

## 3. Health, metrics, alerts

- `GET /health` — liveness + uptime (unauthenticated, safe).
- `GET /ops/status` — API-key protected: jobs by state, queue saturation,
  workload caps, storage headroom, derived alerts
  (`queue_saturated`, `disk_low` <10% free, `stalled_jobs`).
- Logs: one JSON line per request/event via `renderer.observability.log_event`;
  URLs and credential-looking values are redacted before emission.
- Suggested external alerts: `disk_low` critical; `queue_saturated` >10 min;
  5xx rate spike; failed deployment health check (§6).

## 4. Backup and restore (operator procedure)

Tooling: `scripts/backup_supabase.sh` (frontend repo) wraps `pg_dump` with a
SHA-256 checksum and prunes local copies older than `BACKUP_RETENTION_DAYS`.

1. Set `DATABASE_URL` (Supabase connection string, sslmode=require) in the
   operator shell only — never in CI or the repo.
2. Run `./scripts/backup_supabase.sh /secure/backups`. Store the dump +
   `.sha256` off-host (encrypted bucket/object storage).
3. Restore drill (quarterly, staging first): create a scratch Postgres,
   `pg_restore --clean --if-exists -d $SCRATCH_URL clipforge-<ts>.dump`,
   then verify: row counts for `profiles/projects/jobs`, `SELECT` your
   workspaces, and run the frontend against the scratch URL in staging.
4. Record: date, dump checksum, restore duration, verification queries.
   Until this drill has been run once successfully, treat RPO/RTO as
   unproven — Supabase PITR availability depends on the project plan and
   must be confirmed in the Supabase dashboard, not assumed.

Storage objects (private buckets) are not covered by `pg_dump`: export them
with your storage tooling on the same schedule if artifact-only recovery is
required; job metadata in Postgres references artifact paths, so DB and
storage backups must be taken close together.

## 5. Incident response (short form)

1. Check `/health` and `/ops/status` first; note correlation IDs from user
   reports and grep backend logs for them.
2. Queue saturated → raise `CLIPFORGE_MAX_WORKERS` only if CPU/RAM headroom
   exists (check `runtime_metrics` disk + host metrics); otherwise shed load
   (429s are already bounded and retryable by design).
3. Disk low → verify retention cleanup is running; oldest job dirs are
   removed after `CLIPFORGE_JOB_RETENTION_SECONDS`.
4. Worker crash → jobs stuck `RUNNING` are detected by the stalled-job path
   and can be retried from staged sources; pending submissions are
   reconciled by `client_job_id`, never duplicated.
5. Suspected credential leak → rotate `AVA2LON_STUDIO_API_KEY` (backend +
   Vercel env together), then Supabase service-role/OAuth secrets; revoke
   sessions if account compromise is suspected.

## 6. Deployment and rollback

- Backend CI runs the full pytest suite (incl. a real FFmpeg/Remotion render
  test) before merge; deploy is the HF Space sync from `main`.
  Post-deploy verify: `curl $SPACE/capabilities` (expect `enterprise` key)
  and `/health`.
- Frontend CI runs typecheck + Playwright discovery; Vercel deploys `main`.
  Post-deploy verify the deployment status is `success` and affected routes
  return expected responses.
- Rollback: revert the merge commit on `main` (or redeploy the previous
  HF/Vercel revision) and re-verify health. Database migrations are
  additive-only by policy (`scripts/validate_migrations.py` rejects
  destructive statements); rollbacks never need schema down-migrations.
- Phase 10 migration note: `workspace_phase10.sql` still awaits a one-time
  operator apply in Supabase; until then workspace APIs report
  `WORKSPACE_MIGRATION_PENDING` by design.

## 7. Capacity and cost guidance

- First bottleneck: WhisperX transcription CPU time per source minute.
  Watch `avg_queue_wait_seconds` vs `avg_processing_seconds` in
  `/ops/status`; raise workers only while CPU headroom (>30% idle) remains.
- Render cap prevents caption/remotion pile-ups from starving ingestion.
- Costs scale with workers × hours, storage retention, and model calls
  (agent budgets already cap metadata calls per workflow). No billing
  behaviour changes in Phase 11.
