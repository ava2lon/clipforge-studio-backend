# Phase 11 audit — enterprise infrastructure, security, scalability

## Audited architecture

- Frontend: Next.js 16 (App Router) on Vercel; server proxy routes hold all
  secrets; Supabase browser client only with anon key. No security headers
  were configured in `next.config.ts`, and no server-env validation existed.
- Backend: single FastAPI process on Hugging Face Spaces; jobs run on a
  bounded `ThreadPoolExecutor` (`CLIPFORGE_MAX_WORKERS`, default 1) backed
  by a SQLite job store with idempotent `client_job_id` submission,
  max-active backpressure, stalled-job failure, bounded retries with
  failure classification, retention cleanup, and operational stats
  (queue wait / processing averages, failure categories, retry counts).
- Media security (already strong, verified in code): direct-URL downloads
  pin validated IPs (no DNS rebinding), reject private/link-local/metadata
  targets, cap redirects, and enforce byte limits; Supabase signed-URL
  downloads only redirect within Supabase Storage; brand-logo fetching
  rejects redirects and re-encodes rasters; uploads are size/type checked
  at the Next.js layer. FFmpeg is invoked with argument lists, never shells.
- Auth: constant-time API-key comparison; missing key yields 503 (fail
  closed). Phase 10 added workspace RLS + server-side role checks.
- CI: backend runs the full pytest suite plus a real Remotion/FFmpeg render
  test; frontend runs typecheck + Playwright discovery. No dependency
  vulnerability scanning existed in either pipeline.
- Backups: none documented or automated for Supabase in-repo; no restore
  test had ever been performed. HF Space storage diagnostics already avoid
  claiming durability from mountpoints.

## Bottlenecks and risks found

1. No correlation IDs or structured logs on the backend; operators could
   not trace a request across API/worker boundaries, and nothing prevented
   accidental secret logging.
2. No rate limiting on job submission at the API layer — abuse relied
   solely on the in-store max-active gate.
3. Render concurrency was bounded only indirectly (shared queue size);
   no dedicated, configurable render cap.
4. No HTTP security headers from the frontend; no startup env validation.
5. No dependency scanning; no migration validation gate.
6. No backup/restore runbook; RPO/RTO undefined.
7. Single-process worker: scaling is vertical (raise `CLIPFORGE_MAX_WORKERS`
   within CPU/RAM). Separate pools per workload class were assessed and
   deferred — with one bounded executor plus backpressure, measured queue
   behaviour does not yet justify the operational complexity. The knobs
   (`CLIPFORGE_MAX_ACTIVE_JOBS`, `CLIPFORGE_MAX_RENDER_CONCURRENCY`) now
   exist to introduce them safely when load data says so.

## Implemented in Phase 11

Backend:
- `renderer/observability.py`: correlation-id context, redacting structured
  JSON logs, `/ops/status` aggregation with derived alerts (queue
  saturation, low disk), workload-class capacity config, per-IP submission
  rate limiter, production env validation (refuses to start in production
  without `AVA2LON_STUDIO_API_KEY`).
- `api.py`: HTTP middleware adds `X-Correlation-ID` (echoes a sanitized
  client value, otherwise generates), security headers
  (`nosniff`, `DENY` framing, `no-referrer`, `no-store`), per-request
  structured latency logs (path only, never query strings), 429 rate
  limiting on `POST /clips` and `POST /agent/workflows`, `GET /ops/status`
  (API-key protected), `/health` uptime, `/capabilities.enterprise`.
- `renderer/jobs.py`: configurable global render concurrency cap
  (`CLIPFORGE_MAX_RENDER_CONCURRENCY`, default = max active jobs), surfaced
  in runtime metrics.
- `scripts/load_probe.py`: read-only HTTP probe for staging baselines.
- CI: non-blocking `pip-audit` reporting step (see runbook for why it is
  not yet a hard gate).

Frontend:
- Security headers in `next.config.ts` including a conservative CSP
  (script-src limited to self + unsafe-inline, which Next.js' inline
  bootstrap requires; documented residual risk in the runbook).
- `src/middleware.ts`: per-request correlation id propagated to routes and
  echoed in responses.
- `src/lib/env.ts` + `src/instrumentation.ts`: server env validation at
  startup (warns; never crashes a request path).
- `scripts/validate_migrations.py` + CI step: fails if Phase 10 migration
  tables/policies disappear or destructive statements appear.
- `scripts/backup_supabase.sh`: `pg_dump` wrapper with checksum + local
  retention pruning; refuses to run without `DATABASE_URL`. Not executed
  against production from this environment (no credentials) — see runbook.

## Local load baseline (measured, not a production claim)

In-process ASGI probe on the development device (not staging hardware):
90 requests, concurrency 6, `/health` + `/capabilities`, 0 failures,
p50 40.58 ms, p95 109.33 ms, mean 52.69 ms (`/capabilities` mean 84.1 ms).
This establishes only that the read paths are cheap; production capacity
must be measured with `scripts/load_probe.py` against staging. Media
processing remains bound by `CLIPFORGE_MAX_WORKERS` and CPU/RAM —
WhisperX transcription dominates job latency and is the first bottleneck
to relieve (more workers or a GPU host) when queue wait alerts fire.

## Explicitly not implemented / not verified

- Multi-process/multi-host worker fleet, separate stage pools, Redis queue:
  deferred with justification above; single bounded executor retained.
- Prometheus/Grafana and external alerting: `/ops/status` exposes the same
  signals in JSON for an external poller; no vendor was added.
- Backup execution/restoration against production: script + procedure
  written and syntax/config-checked only; first real restore drill is an
  operator task (runbook §4). No RPO/RTO is claimed.
- Staging load test against real infrastructure: probe script delivered
  and run locally; staging run pending an environment.
- Hard dependency-scan gate: scans report in CI but do not block merges
  until the existing vulnerability baseline is triaged.
- CSP without `unsafe-inline`: requires nonce plumbing through Next.js
  middleware; documented as residual risk, revisit when feasible.
