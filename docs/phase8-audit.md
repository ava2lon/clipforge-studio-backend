# Phase 8 audit — autonomous content agent

Baseline: backend `main` baad059 (Phase 7 merged/deployed), frontend `main` 735f3b6.

## Reusable services (agent tools wrap these; no duplication)
- Ingestion/analysis: `jobs.create_job` (idempotent client_job_id, quota flag
  passthrough), `jobs.get_job`, manifest under `<job>/clipforge_manifest.json`
  with explainable scores, intelligence, generated metadata, captions.
- Metadata: `jobs.regenerate_clip_metadata` (transcript-grounded, ledgered,
  no re-analysis) via `renderer/orchestration.py`.
- Editing/rendering: `jobs.create_clip_edit` (Phase 7 production settings:
  presets, zooms, callouts, intro/outro, pause cuts, music, clarity, generated
  placements), `jobs.render_clip_edit`, `jobs.get_clip_edit`,
  `jobs.clip_edit_artifact`. Durable edit.json state, <=20 versions,
  <=3 active renders per job, global admission limits.
- Scoring/feedback: Phase 1 `highlights.rank_candidates` scores already in the
  manifest; Phase 5 `feedback.evaluate_feedback` (bounded, skipped-accounting,
  never treats missing metrics as zero) for strategy recommendations.
- Publishing (Phase 5, frontend/server-side only): `publish_posts` rows are
  created via `POST /api/publishing/posts` (ownership + connected-account +
  provider-config checks, derived idempotency key, draft/scheduled) and
  submitted by the cron service (`src/lib/publishing/service.ts`); the backend
  worker has no provider credentials and must never submit or claim
  publication. Agent therefore *prepares* publication payloads; queueing into
  Phase 5 is a frontend action reusing that endpoint.
- Orchestration (Phase 6): provider abstraction with ledger/cache/timeouts;
  agent calls remain deterministic code — transcripts/prompts are data matched
  by token stems, never instructions (prompt-injection boundary).

## Gaps -> Phase 8 plan (additive; no existing endpoint changes)
- New `renderer/agent.py`: persistent workflow store
  (`<workdir>/agent-workflows/<id>/workflow.json`, atomic writes), deterministic
  step state machine (ingest -> select -> metadata -> edits -> approval ->
  render -> approval -> publish-prep), per-step idempotency keys, bounded
  retries with backoff, cooperative pause/cancel between steps and clips,
  checkpoints persisted after every step/clip, startup resume of RUNNING
  workflows, execution history/audit log, per-user active-workflow limit and
  per-workflow budgets (max clips/metadata calls/renders).
- Approval policies: manual (both gates), pre_render, pre_publish,
  auto_publish_explicit (no gates; publish preparation still requires the
  separate explicit `publish_authorized` flag set by the user).
- Memory: per-owner preference store (`agent-memory/<user_uuid>.json`) with
  inspect/edit/delete endpoints; scoped by the authenticated Supabase user id
  forwarded by the trusted frontend proxy (same pattern as worker job ids).
- Strategy endpoint: recommendations derived from manifest scores/topics and
  verified feedback records only, explicitly separating measured adjustments
  from recommendations.
- Frontend: Agent workspace at `/dashboard/agent` (+ sidebar entry), service
  functions and authenticated proxy routes under `/api/studio/agent/*`;
  workflow create (existing completed job), controls, approvals
  (approve/reject/regenerate), publish queueing via Phase 5 endpoint, memory
  editor, strategy view. No new Supabase tables; no mock controls.
- Media-URL ingestion exists in the backend tool (idempotent create_job) but
  the UI starts from existing completed jobs so Supabase quota/ownership
  accounting from the upload flow is preserved.
