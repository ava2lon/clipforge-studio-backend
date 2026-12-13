# Phase 5 audit — publishing and growth

Baseline: backend `phase-4-production-infrastructure` @ `c695b2e` (PR #5),
frontend `phase-3-studio-editor` @ `fdee445` (PRs #29–#31). Nothing deployed.

## What already exists (reuse, do not duplicate)

- **Export presets (frontend only).** `src/features/editor/export-presets.ts`
  defines 5 aspect/dimension presets (TikTok, YouTube Shorts, IG Reels,
  IG square, YouTube landscape) with an explicit "does not validate codec,
  fps, bitrate, duration, safe zones" disclaimer. The Studio editor already
  lets users pick one (sets aspect ratio). Backend has no preset concept.
- **OAuth tables/routes (frontend, fail-closed).** Migration
  `oauth_integrations.sql` (provider ∈ tiktok/youtube/instagram/facebook,
  tokens in plain columns, owner-RLS policies that let the *client* read its
  own tokens). Routes: `authorize` and `disconnect` deliberately return 503
  "not enabled yet"; `status` reads non-token columns. The shared callback
  `src/app/api/auth/callback/[provider]` also serves Supabase google/github
  sign-in (see `src/features/auth/auth-card.tsx`) and, for publishing
  providers, exchanges codes via the google/github-only `OAuthService`
  **without validating `state`** (explicit TODO) and stores tokens with the
  service-role client. This must be split: publishing branch gets signed-state
  verification; google/github branch stays untouched.
- **Analytics pages.** `/dashboard/analytics` (sidebar-linked) is honestly
  "data unavailable". `/(app)/analytics` is an unlinked legacy page with
  fabricated mock numbers — must be replaced with an honest unavailable
  state; no metric may be invented.
- **Cron pattern.** `src/app/api/cron/reconcile-usage/route.ts` shows the
  established server-side worker-tick pattern: `CRON_SECRET` bearer auth with
  `timingSafeEqual`, admin client, bounded work. Scheduling reuses this.
- **Ownership pattern.** Studio proxy routes verify `jobs.project_id →
  projects.user_id == session user` (plus RLS). Publishing reuses it.
- **Backend render pipeline (Phases 1–4).** Aspect dims in
  `renderer/render_config.py`; post-render ffprobe validation exists;
  job lifecycle/failure classification from Phase 4 is reused for feedback
  endpoint errors. Backend has no DB credentials and no provider code.
- **Brand Kit.** Private bucket + signed URL resolution in the Studio proxy;
  publishing thumbnails reuse clip frames only where a provider accepts a
  file upload (see provider notes).

## Provider reality (no credentials, no approved apps available)

No provider client secrets are configured in any environment we can test
against, and Meta/TikTok apps require platform app review. Therefore Phase 5
implements **real, official-API code paths that fail closed when a provider
is not configured**, with capability flags surfaced to the UI. Nothing is
marked publishable unless its provider is configured:

- **YouTube** — OAuth2 + Data API v3 resumable upload + Analytics API v2.
  Direct file upload; fully implementable behind env config
  (`YOUTUBE_CLIENT_ID/SECRET`). Upload quota is the binding constraint.
- **TikTok** — OAuth + Content Posting API (`FILE_UPLOAD`, chunked).
  Unaudited apps may only post privately; document, gate on config.
- **Instagram / Facebook (Meta)** — Graph API media containers require a
  *publicly reachable* media URL; rendered clips live in private backend
  storage. Implementing an upload that cannot work would be fabrication, so
  Meta is a documented boundary: capability `publishing: false` with reason,
  OAuth connect still possible once a Meta app is configured. Revisit when
  clips gain signed public URLs or Meta allows direct container upload for
  the app type.

## Weaknesses to fix in Phase 5

W1. `oauth_integrations` RLS lets clients read their own access tokens via
PostgREST. Phase 5 migration: drop client policies on the token table
(service-role only); connection *status* continues via the server route.
W2. Callback does not verify OAuth `state` (CSRF/login-confusion risk).
W3. No publishing data model (posts, schedules, idempotency, history),
no analytics snapshot model distinguishing *unavailable* from *zero*.
W4. No feedback path from observed performance to the Phase 1 scorer;
weights must never auto-mutate on small samples.
W5. Export presets carry no duration/size/fps/bitrate limits and no
backend validation; a preset-violating render is indistinguishable from a
compliant one.
W6. Mock analytics page fabricates numbers (unlinked, but present).

## Plan

Backend (`clipforge-studio-backend`):
- `renderer/export_presets.py` — canonical preset catalog mirroring the
  frontend IDs; each preset: aspect, dims, fps cap, recommended video
  bitrate range, audio codec/bitrate, max duration, max file bytes, caption
  safe margins, `specification_source` URLs, and `verified: false` (we do
  not claim platform compliance; validation enforces *ClipForge preset
  limits*). `validate_render_against_preset(metadata)` reports violations.
- `ClipEditRequest.export_preset` (additive, optional): validated in
  `create_clip_edit`; preset aspect must match the edit aspect; post-render
  ffprobe metadata is checked and an additive `export_preset` result block
  recorded on the edit. Legacy edits without the field render identically.
- `renderer/feedback.py` — pure, deterministic feedback evaluation:
  per-platform normalization (log engagement-rate when audience size is
  known, else within-platform percentile), post-age handling, minimum-sample
  gate (configurable, default 10 posts/platform) below which **no**
  adjustment is produced; bounded additive adjustment (±10) on top of the
  unchanged Phase 1 AI score, returned separately with explanations.
  `POST /feedback/evaluate` (API-key auth) accepts verified snapshot records
  from the frontend server and returns per-clip adjustments. No weight
  auto-mutation; rollback = revert config (documented).
- `/capabilities` gains the preset catalog summary.

Frontend (`clipforge`):
- Migration `publishing_phase5.sql`: harden oauth RLS; `publish_posts`
  (owner RLS, unique `idempotency_key`, status enum, scheduled/published
  timestamptz, provider + connection refs, attempt/failure fields,
  timezone); `performance_snapshots` (post ref, metric, value, source,
  retrieved_at; *missing metric = no row*, never zero-filled).
- `src/lib/publishing/`: provider registry with capability flags
  (fail-closed when env missing), YouTube + TikTok official-API clients
  (injectable fetch for tests), Meta boundary, signed OAuth state,
  token refresh (mark `needs_reauth` on failure), publish service with an
  atomic state-machine guard (scheduled→publishing once), idempotency,
  bounded retry classification, insights ingestion (pagination + rate-limit
  aware), and a pure timezone-conversion helper (IANA → UTC) shared by UI
  and cron.
- Routes: upgraded `authorize` (real URLs when configured else 503),
  publishing branch in callback (state-verified), real `disconnect`
  (provider revoke where supported + row delete), `/api/publishing/posts`
  CRUD + publish/cancel/retry, `/api/cron/publishing` (CRON_SECRET pattern:
  due scheduled posts, bounded; analytics refresh for published posts).
- UI: new `/dashboard/publishing` (accounts, schedule form with preset +
  timezone-aware scheduling, posts table with cancel/retry, history);
  `/dashboard/analytics` becomes snapshot-driven (source + retrieved_at per
  metric, honest empty states); legacy mock analytics page neutered to an
  honest unavailable state; sidebar gains Publishing; Studio preset select
  sends `export_preset` through the existing adapter.
- Tests: backend pytest (presets, validation, feedback gates/normalization/
  determinism, API compat); frontend pure-module tests compiled and run
  locally (state machine, timezone, dedupe) + a Playwright spec for CI;
  typecheck + production build.

Explicitly out of scope / not fabricated: no real provider calls without
credentials, no Meta publishing claim, no platform-compliance claim for
presets, no auto weight learning, no publishing from tests to real accounts.
