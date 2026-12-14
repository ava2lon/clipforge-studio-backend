# ClipForge Phase 12 — Developer Platform Audit and Implementation Plan

Status: written before contract changes (per Phase 12 execution instructions).
Scope: Phase 12 only. Phases 1–11 behaviour is preserved; Phase 13 is not started.

## 1. Existing architecture (verified by inspection)

### Backend (`clipforge-studio-backend`, FastAPI worker)
- Entry `api.py`; pure service modules under `renderer/`; SQLite job store
  `renderer/job_store.py`; bounded `ThreadPoolExecutor` (`CLIPFORGE_MAX_WORKERS`,
  default 1) created in `renderer/jobs.py`.
- Internal auth only: `X-API-Key` compared constant-time against
  `AVA2LON_STUDIO_API_KEY` (fail-closed 503 when unset). This is a
  **service-to-service** credential shared with the Next.js server. It must
  never become a public developer credential, and the worker surface
  (`/clips`, `/status/{id}`, `/ops/status`, `/metrics`, `/media/probe`, agent
  and predictive routes) must not be exposed directly to developers.
- Job submission `POST /clips` (202) → `create_job(...)`, idempotent via the
  deterministic 32-hex worker ID derived from the Supabase job UUID
  (`client_job_id`). The Supabase UUID / worker-ID distinction is load-bearing
  for quota reservations, reconciler recovery, and publishing clip loads.
- Strong ingestion SSRF posture already exists (`renderer/ingestion.py`,
  `renderer/security.py`): HTTPS-only, default port, no credentials/fragments,
  IP-literal rejection, DNS answers pinned and required globally routable,
  bounded redirects/bytes; Supabase signed-URL redirects only inside allowed
  storage. Phase 12 webhook validation reuses the same *rules* (shape in
  Python + DNS re-validation and pinned-IP delivery in TypeScript).
- `GET /capabilities` is public and already advertises ffmpeg/modules/limits,
  export/editing presets, AI providers, audiences, agent templates,
  collaboration, predictive analytics and enterprise sections. Phase 12 adds
  a `developer_platform` section describing only implemented behaviour.
- No developer API keys, no public `/api/v1`, no webhook subsystem, and no
  OpenAPI document exist today. FastAPI's built-in `/docs` describes the
  *internal* worker API only.

### Frontend (`clipforge`, Next.js)
- Browser never calls the worker directly. `src/services/ava2lon-studio.ts`
  is server-only; every operation goes through proxy routes under
  `src/app/api/**` that authenticate the Supabase session, load the `jobs`
  row, check project/workspace access (`src/lib/workspaces/access.ts`,
  Phase 10), then call the worker with the internal key.
- Job creation (`POST /api/studio/jobs`) is the canonical submission path:
  client-supplied UUID v4 → `jobs` row → `reserve_clipforge_job_quota` RPC →
  deterministic worker ID prelinked into `studio_usage_reservations` →
  `submitAutoClipJob(...)` → ambiguous-acceptance recovery via
  `getStudioJob(workerId)` before any quota release. Status polling
  (`GET /api/studio/jobs/[id]`) syncs row state, persists the completed
  artifact zip to private `generated-clips` storage (50 MB cap), and settles
  quota for the project owner; `POST /api/cron/reconcile-usage` settles
  terminal reservations the UI never polled.
- Publishing (Phase 5) lives in `src/lib/publishing/service.ts` with atomic
  claim transitions and idempotency keys; cron tick
  `/api/cron/publishing` processes due posts and refreshes insights.
  Agent (Phase 8) and predictive analytics (Phase 9) proxy to existing
  backend services; they are reused, not duplicated.
- Quota is **per user** (`profiles`, reservation ledger). Multiple API keys
  belonging to one user must share that user's quota — keys are never
  separate billing identities.
- Dashboard pages live under `src/app/(app)/dashboard/**` with the sidebar in
  `src/components/app/app-sidebar.tsx`; workspace switcher already exists.
  Phase 10 migration (`workspace_phase10.sql`) is **not yet applied to
  production**: workspace routes degrade to `503 WORKSPACE_MIGRATION_PENDING`
  and personal/owner behaviour is unchanged. Phase 12 inherits exactly this
  posture for its own migration.

## 2. Weaknesses / gaps for a developer platform

1. No developer credential system: the only backend credential is the shared
   internal key; handing it to developers would expose worker internals and
   bypass Supabase/RLS/quota entirely.
2. No versioned public contract: internal proxy payloads mix UI concerns
   (`success`, `trackingPending`, stage strings) and expose worker IDs
   opportunistically; there is no stable error envelope, pagination, or
   correlation-id contract for external clients.
3. No idempotency surface for API clients beyond the UI's client-chosen UUID
   (undocumented externally, tied to the browser flow).
4. No outbound eventing: job/render/publish completions are observable only
   by polling UI-shaped endpoints.
5. Rate limiting exists only as an in-process per-IP limiter on two backend
   submission routes; there is no per-key accounting, usage history, or
   `429` contract for API clients.
6. No SSRF-validated outbound webhook delivery, signing, retry, or
   redelivery anywhere in the codebase.

## 3. Architecture decision

**Host the public API at the Next.js server tier** (`/api/v1/*`), exactly
like publishing/agent/analytics. Developer keys authenticate there, are
resolved to (user, optional workspace, scopes), and then reuse the existing
server-side services (quota RPCs, `ava2lon-studio` client, publishing
service, workspace access helpers). The FastAPI worker keeps its single
internal key and is never reachable with a developer credential.

Consequences:
- Existing auth, RLS, ownership, quota reservation/reconciliation, storage
  and job-ID semantics are reused rather than reimplemented.
- The backend gains only pure, testable platform primitives (webhook
  signing/verification, backoff schedule, URL-shape validation, event
  catalogue) and a truthful `/capabilities` section — no new public worker
  routes, no duplicate pipelines.
- Key management (mint/revoke/rotate) is session-only (`/api/studio/developer/**`,
  Supabase session required). An API key can never mint or alter keys.

### Authentication and permissions
- Key format `cf_live_<base64url(32 random bytes)>`; only the SHA-256 hash
  (optionally peppered via server env `CLIPFORGE_API_KEY_PEPPER`) and a
  short display prefix are stored. The secret is returned once at creation.
- Scopes: `read` (GET) and `execute` (GET + mutating). Read-only keys
  receive `403 insufficient_scope` on mutations.
- Keys bind to the creating user and optionally one workspace. For
  workspace keys, membership is re-checked on every request; losing
  membership immediately ends access (in addition to revocation/expiry).
- presented via `Authorization: Bearer cf_live_…` or `X-API-Key`.
- Cannot be used as browser session auth; dashboard management always uses
  the Supabase session.

### Rate limits, usage, quota
- Per-key fixed-window limit (env `CLIPFORGE_API_RATE_PER_MINUTE`, default
  120) enforced by counting `developer_api_usage` rows in the window plus an
  in-process limiter; responses carry `X-RateLimit-*` and `Retry-After` on
  `429`. Usage rows record key/user/workspace/method/route-template/status/
  correlation id — never bodies, secrets, or signed URLs.
- Job creation reserves quota against the key's **owner user** through the
  existing RPC, identically to the UI path; multiple keys cannot multiply
  a user's allocation.

### Idempotency
- `POST /api/v1/jobs` accepts `Idempotency-Key`. The job UUID is derived
  deterministically (SHA-256 of user+key, UUID-shaped), so replays —
  including lost responses — reconcile to the existing `jobs` row exactly
  like the UI's client-chosen UUID flow (insert-conFLICT → fetch → return).
  A mapping row is also stored in `developer_idempotency_keys` for audit.
- Publishing reuses the Phase 5 deterministic idempotency key.

### Events and webhooks (outbox)
- Durable tables (new additive migration `developer_platform_phase12.sql`):
  `developer_api_keys`, `developer_api_usage`,
  `developer_idempotency_keys`, `developer_events` (outbox),
  `webhook_endpoints`, `webhook_deliveries`.
- `emitDeveloperEvent(...)` inserts an outbox row with a unique
  `dedupe_key` (replays are no-ops), then fans out one delivery row per
  subscribed endpoint of the same user/workspace. Emission is best-effort at
  call sites: an eventing failure must never fail a job/publish operation,
  and the delivery worker tick (`/api/cron/webhooks`, `CRON_SECRET`, same
  pattern as publishing/reconcile crons) drains the outbox asynchronously.
  Delivery never blocks processing. Guarantees: **at-least-once**, no
  ordering claim; consumers dedupe on `event_id`.
- Signing: `ClipForge-Signature: t=<unix>,v1=<hex>` over
  `"{t}.{rawBody}"` with HMAC-SHA256 and the per-endpoint secret; secrets
  are stored **AES-256-GCM encrypted** (env
  `CLIPFORGE_WEBHOOK_ENCRYPTION_KEY`, 32-byte hex/base64) and shown once.
  Rotation keeps the previous secret verifiable for 24 h (stored hash +
  `rotated_at`); consumers should accept current+previous during rotation.
  Python and TypeScript implementations must agree byte-for-byte (tested).
- Delivery SSRF: HTTPS, port 443, no credentials/fragments/IP literals,
  hostname shape + metadata hostnames rejected at registration; at delivery
  time DNS is resolved, every answer must be globally routable, connection
  pinned to a validated address, redirects never followed (3xx = failure),
  10 s timeout, body capped. Authorisation via endpoint ownership plus
  per-request workspace re-check for workspace endpoints.
- Retries: bounded (6 attempts) exponential backoff with jitter
  (1m → 2m → 5m → 15m → 60m → 4h schedule in code); terminal failures become
  `dead` and remain manually redeliverable. A `delivering` lease (10 min)
  makes worker-crash recovery safe (at-least-once redelivery).

### Events actually emitted (only wired lifecycle points)
`source.received`, `job.created`, `job.completed`, `job.failed`,
`clips.generated` (with `job.completed`, deduped), `render.started`,
`render.completed`, `render.failed`, `export.completed` (render download
metadata retrieval is *not* an event; `export.completed` fires when a
render completes and is downloadable), `publishing.completed`,
`publishing.failed`, `analytics.updated` (per refreshed post in the Phase 5
insights batch), `approval.required`, `approval.completed`, plus
`test.ping` for dashboard/API test deliveries (never auto-emitted).
Events emitted by the UI polling path are deduped by key, so public-API
polling and UI polling cannot double-notify.

### API surface (only implemented operations)
`/api/v1/projects`, `/projects/{id}`, `/sources`, `/sources/upload-url`,
`/jobs`, `/jobs/{id}`, `/jobs/{id}/clips`, `/jobs/{id}/clips/{filename}`,
`.../metadata` (GET + regenerate), `/renders`, `/renders/{jobId}/{editId}`,
`/renders/{jobId}/{editId}/download`, `/exports`, `/exports/{jobId}/{editId}`,
`/studio/capabilities`, `/publishing/posts`, `/publishing/posts/{id}`,
`/analytics`, `/workspaces`, `/workspaces/{id}/projects`, `/webhooks`,
`/webhooks/{id}`, `/webhook-deliveries`, `/events`, `/usage`,
`/openapi.json`. Consistent envelope + error taxonomy
(`unauthorized`, `insufficient_scope`, `forbidden`, `not_found`,
`validation_error`, `conflict`, `rate_limited`, `quota_exceeded`,
`migration_pending`, `upstream_unavailable`, `internal_error`), pagination
(`limit`/`offset` + `meta`), correlation IDs echoed and included in errors.

### Dashboard, docs, SDK, automation
- Dashboard `/dashboard/developers`: keys (create shows secret once,
  revoke/rotate, expiry, scopes, last used), webhook endpoints
  (create/rotate secret/delete/test), delivery log with redelivery, usage
  summary, links/docs. Secrets live only in component state at creation —
  never localStorage/sessionStorage.
- Docs: `DEVELOPER_API.md` (frontend root) + this audit; quickstart
  (project → source URL → job → webhook/poll → clips → render → export),
  error/rate-limit/versioning sections, n8n/Make HTTP-module examples.
  No marketplace availability is claimed for n8n/Make/Zapier.
- SDK: a small dependency-free TypeScript client (`src/lib/developer/client.ts`,
  Node fetch) with typed models, idempotency + pagination helpers and
  webhook verification, covered by pure tests; copy-ready Python/cURL
  examples in docs share the same signing scheme (Python verifier tested in
  backend tests). A standalone published Python SDK package is **not**
  claimed — only the tested example client in docs.

## 4. Outstanding operational dependencies (carried forward, not closed)

- `workspace_phase10.sql` must be applied by an operator before
  workspace-scoped keys/webhooks/projects become live (personal scope works
  after the Phase 12 migration; both report `migration_pending` until
  applied). Phase 12 code degrades identically.
- Production backup/restore drill, staging load test, nonce-based CSP,
  dependency-vulnerability baseline triage, and external
  monitoring/alerting integration remain open from Phases 10/11. None block
  merging this code; all block any “production-ready” claim until done.
- Webhook delivery requires an external scheduler ticking
  `/api/cron/webhooks` (same operational pattern as the publishing cron,
  which is not in `vercel.json`); Vercel cron frequency limits are not
  silently assumed.

## 5. Implementation sequence
1. Backend pure primitives + capabilities + tests (`test_phase12.py`).
2. Frontend migration + migration validator extension.
3. Pure TS crypto/policy/client + Playwright pure spec.
4. Server libs: auth/usage/rate-limit, events, delivery worker, key/webhook admin.
5. `/api/v1/*` routes reusing existing services; session developer routes; cron tick.
6. Dashboard + sidebar; docs/examples; event wiring at real lifecycle points.
7. Typecheck, backend tests, pure-spec verification by compilation, production
   build, migration validation; PRs to `main` in both repos; deploy verification
   via `/capabilities` (`developer_platform` section) and Vercel status.
