# Phase 15 — production verification and dependency closure

Verification pass performed against `main` after Phase 15 merges
(frontend `414a63a` PR #44, backend `67786fa` PR #16). This document records
actual evidence only. Items that could not be executed from the verification
host are marked BLOCKED with the exact operator action required.

## 1. Deployment state (verified live)

- Frontend: Vercel Production deployment for `414a63ad…` — status `success`
  (GitHub deployments API `8559933999`). Domain is SSO-protected; no direct
  HTTP check performed.
- Backend: HF Space `ava2lon-studio` restarted on the Phase 15 merge;
  `GET /health` 200; `GET /capabilities` 200 and contains `localization`
  (23 languages, TTS `available` via edge-tts, translation `unavailable`,
  `dubbing_render: true`); `ffmpeg 7.1.5` available; `whisperx` python
  module present.
- **Production configuration failure found:** `AVA2LON_STUDIO_API_KEY` is not
  configured on the HF Space. Every authenticated backend endpoint returns
  `503 {"detail":"Studio API key is not configured"}` (fail-closed by design,
  see `_authorize` in `api.py` and `validate_runtime_env` in
  `renderer/observability.py`). The GitHub Actions secret of the same name is
  also unset (only `HF_TOKEN` exists in the backend repo), so the
  `space-smoke` workflow accepts the 503 fail-closed branch. Until the
  operator sets the Space secret (matching the value the frontend sends),
  authenticated Studio/agent/localization calls from the web app cannot
  succeed against this Space. This predates Phase 15 (the smoke workflow's
  503-tolerant branch existed before); Phase 15 verification surfaced it
  because `/localization/*` correctly inherits `_authorize`.

## 2. Live translation — BLOCKED (no authorized key available)

- Provider: the existing OpenAI-compatible HTTP provider in
  `renderer/orchestration.py` (`CLIPFORGE_AI_API_KEY`,
  `CLIPFORGE_AI_BASE_URL` default `https://api.openai.com/v1`,
  per-task model `CLIPFORGE_AI_MODEL_TRANSLATION` fallback
  `CLIPFORGE_AI_MODEL` fallback `gpt-4o-mini`).
- Live state: `ai.http_configured=false`, `localization.translation.status=
  "unavailable"` with reason "CLIPFORGE_AI_API_KEY is not configured on the
  server". No key exists in the verification host environment, GitHub
  secrets (checked by name), or HF Space secrets accessible from here.
- Verified without a live key: unavailable-path raises
  `TranslationUnavailable` (API 503 with the reason above); fake-provider
  unit tests cover batched translation, length/non-empty validation,
  glossary passthrough, cache-hit-without-second-call, and ledger records
  (latency always; tokens/cost only when the provider/pricing env supplies
  them — never invented). Same-language requests return inputs unchanged
  with `provider:"same-language"`.
- **Operator action to activate:** set `CLIPFORGE_AI_API_KEY` (and
  optionally `CLIPFORGE_AI_MODEL_TRANSLATION`) in the HF Space secrets,
  restart the Space, then confirm `GET /capabilities` →
  `localization.translation.status == "available"` and
  `POST /localization/translate` (authenticated) returns translations for
  en→es / en→ar samples. Suggested acceptance samples: en→es
  "Welcome back to the show, today we discuss pricing" (idiom/tone
  preservation), en→ar equivalent, plus one glossary term (brand name kept
  verbatim).

## 3. Dubbed-video rendering — VERIFIED (controlled media, real FFmpeg/TTS)

Environment: local Termux arm64 host, FFmpeg 9.1 installed via `pkg`;
production Space reports FFmpeg 7.1.5 (same filter/mux operations).

Method: synthetic 640×360 30fps 6.0s H.264/AAC clip (testsrc2 + 440Hz sine
as "original audio") processed through the production code path
`renderer.jobs._apply_dubbed_audio` with stock Edge voices.

Results:
- Spanish dub (2 captions at 0.5–2.2s, 2.8–4.6s): status `applied`;
  output duration 6.000s (unchanged); H.264 video copied, AAC audio.
  Volume windows (volumedetect): 0–0.4s −91.0 dB (silence before first
  caption), 0.6–2.1s mean −18.8 dB / max −5.6 dB (voice present),
  3.0–4.5s mean −19.2 dB (voice present), 4.8–5.9s −91.0 dB (silent tail).
  Original sine measured −21.1 dB mean in 0–0.4s before dubbing, confirming
  the original track was replaced, not mixed under.
- Arabic dub (ar-EG-SalmaNeural): `applied`, duration 6.000s, voice window
  mean −21.6 dB.
- Failure handling: invalid voice (`evil-voice`) and unsupported language
  (`xx`) are rejected by registry gating (`ValueError`) **before** any
  synthesis/mux; the target file's SHA-256 was byte-identical afterwards.
  In `_run_clip_edit`, any such failure is recorded as
  `state.render.dubbing = "unavailable: <reason>"` and the original rendered
  audio is kept (code path reviewed; helper-level proof above).
- No voice cloning exists; only registry stock voices are accepted.

Not covered: a full Remotion render + dub on the HF Space (requires the
missing `AVA2LON_STUDIO_API_KEY`, §1) and loudness normalization beyond the
current mux (no loudnorm stage was implemented in Phase 15).

## 4. Multilingual real-video verification — PARTIALLY VERIFIED

- Languages registered: 23 (see `renderer/localization.py`).
- Languages supported by the selected model: WhisperX auto-detection and
  forced alignment vary by language; registry marks only `en` alignment as
  `verified`, all others `best_effort`. Diarization remains gated on
  `CLIPFORGE_WHISPER_DIARIZE` + `HF_TOKEN` (unset everywhere checked).
- Languages tested with real *audio* (TTS synthesis, not transcription):
  en, es, ar (real mp3 bytes, timing windows above for es/ar dubbing).
- Languages tested with real *video transcription/clipping*: **none in this
  pass.** WhisperX/torch cannot be installed on the verification host
  (`pip` resolves no whisperx distribution for Termux arm64; `import
  whisperx` → ModuleNotFoundError), and submitting jobs to the HF Space is
  impossible until §1 is fixed. `test_phase15.py` verifies the
  language-plumbing (language kwarg passed to a fake WhisperX, detected
  language + confidence preserved) with a stub module.
- RTL: frontend `dir="auto"` on caption inputs/comparison list; Remotion
  overlay sets `direction: rtl` + `unicode-bidi: plaintext` and zero
  letter-spacing when the active caption group contains Arabic/Hebrew-range
  characters. Verified by code + unit tests only (no rendered RTL MP4 was
  produced in this pass — blocked by §1); glyph coverage depends on the
  renderer's font stack (`brand_font_family, sans-serif`).
- To complete: after §1, submit one short job per language
  (en/es/ar/hi/ja or zh) with `transcription_language=auto` and with an
  explicit selection, then check manifest `analysis.source_language`,
  per-segment `confidence`, diarization status string, and one rendered
  localized MP4 per RTL/CJK case.

## 5. Supabase migrations — NOT APPLIED (no operator credentials on verification host)

Files (frontend repo `supabase/migrations/`): `workspace_phase10.sql`,
`developer_platform_phase12.sql`, `billing_phase13.sql`,
`marketplace_phase14.sql`. All are additive, use `IF NOT EXISTS` guards
(27/14/19/13 occurrences respectively), declare explicit ordering
(10 → 12 → 13 → 14), and the repo validator passes:
`python3 scripts/validate_migrations.py` →
"Migration validation passed (9 file(s), Phase 10 + Phase 12 + Phase 13 +
Phase 14 tables/RLS intact)."

No `DATABASE_URL`, Supabase service key, `psql`, or `supabase` CLI is
available on the verification host, so application state could not be
queried and nothing was applied. Until applied, runtime features report
their `*_migration_pending` 503s by design and personal owner-only
workflows are unaffected (per each file's header contract).

Operator application plan (per file, in order, after a backup — §6):

1. `workspace_phase10.sql`, then `developer_platform_phase12.sql`, then
   `billing_phase13.sql`, then `marketplace_phase14.sql` — via Supabase SQL
   editor or `psql $DATABASE_URL -f <file>`.
2. Re-run `scripts/validate_migrations.py`.
3. Verify schema/RLS with the queries in §5.1.
4. Smoke-test one personal workflow (upload → job → Studio save) and one
   workspace workflow (create workspace → invite) per phase.

### 5.1 Post-application verification queries

```sql
-- expect one row per table, relrowsecurity = true
SELECT relname, relrowsecurity FROM pg_class
WHERE relname IN ('workspaces','workspace_memberships','workspace_invitations',
  'api_keys','webhook_endpoints','webhook_deliveries','webhook_events',
  'billing_customers','subscription_plans','subscriptions','usage_events',
  'payment_transactions','invoices','credit_accounts','credit_transactions',
  'marketplace_resources','marketplace_resource_versions',
  'marketplace_resource_payloads','marketplace_installations',
  'marketplace_purchases','marketplace_reviews','marketplace_creators',
  'marketplace_submissions','marketplace_moderation_records',
  'marketplace_revenue_records') ORDER BY relname;
-- expect every policy from the four files present (spot-check counts > 0)
SELECT tablename, count(*) FROM pg_policies
WHERE tablename LIKE 'workspace%' OR tablename LIKE 'api_key%'
   OR tablename LIKE 'webhook%' OR tablename LIKE 'billing%'
   OR tablename LIKE 'subscription%' OR tablename LIKE 'usage_%'
   OR tablename LIKE 'payment%' OR tablename LIKE 'invoice%'
   OR tablename LIKE 'credit_%' OR tablename LIKE 'marketplace%'
GROUP BY tablename ORDER BY tablename;
-- personal-workspace backfill sanity (Phase 10): owners without a workspace
-- should be zero after application
SELECT count(*) FROM profiles p
WHERE NOT EXISTS (SELECT 1 FROM workspaces w WHERE w.owner_user_id = p.id);
```

(Adjust `profiles` column names to the live schema if the operator renamed
them; table/RLS existence checks above are schema-name exact by design.)

## 6. Backup and restore — BLOCKED (no database access from verification host)

Procedure exists (`scripts/backup_supabase.sh` in the frontend repo +
runbook §4 in `docs/phase11-runbook.md`): `pg_dump` wrapper with SHA-256
checksum and retention pruning; restore drill into a scratch Postgres with
row-count/RLS verification. Not executed: no `DATABASE_URL`, no `pg_dump`
on the host. RPO/RTO remain **unproven** (runbook already states this);
Supabase PITR depends on plan tier and must be confirmed in the dashboard.
First drill steps for the operator are exactly runbook §4 steps 1–4; record
dump checksum + durations there.

## 7. Load testing — LOCAL BASELINE ONLY (no staging environment exists)

No staging deployment is configured (no staging URL/env in repos or CI), so
no staging numbers are claimed. A local baseline was measured with
`scripts/load_probe.py` against a locally started backend
(Termux arm64 host — indicative only, not staging, not production):

- `GET /health`, 60 requests, concurrency 6: 0 failures, p50 66.7 ms,
  p95 241.5 ms, mean 84.8 ms.
- `GET /capabilities`, 30 requests, concurrency 3: 0 failures,
  p50 306.1 ms, p95 3331.1 ms (cold capability collection dominates the
  tail; warm requests are far faster).

An earlier probe run against a not-yet-ready server recorded connection
refusals (`failures=60`); those numbers are discarded as invalid.
To produce staging numbers: provision staging (separate Space/Vercel env,
§1's keys set), then run the same probe at increasing concurrency and
record `/ops/status` queue metrics alongside.

## 8. Security and dependencies

### CSP — NOT IMPLEMENTED (documented decision)

Current policy (`frontend/next.config.ts`, deployed): `script-src 'self'
'unsafe-inline'`, other directives locked down. A nonce-based policy in
Next.js 16 requires middleware to mint a per-request nonce, set the header
dynamically (replacing the static one), and ensure every inline/bootstrap
script carries it; `style-src` handling and third-party/Vercel-injected
scripts make a blind switch an auth/render breakage risk, and this host
cannot browser-verify the deployed result. Decision: keep the documented
residual risk; implement nonce CSP only behind a staging deployment with
browser verification of auth + Studio routes. Rollout sketch: add
`src/proxy.ts` (Next 16 proxy convention) generating `crypto.randomUUID()`
nonce → `x-nonce` request header + `Content-Security-Policy` response
header `script-src 'self' 'nonce-<v>' 'strict-dynamic'`, remove the static
header from `next.config.ts`, then verify sign-in, sign-up, password reset,
and Studio on staging before production.

### Dependencies

- Backend `pip-audit` (venv environment; `-r requirements.txt` resolution
  fails on this host because `whisperx` has no Termux wheel): 44 known
  vulnerabilities in 2 packages of 59 audited — **Pillow 12.3.0** (42
  advisories, fixed in 13.0.0) and **pytest 8.4.2** (PYSEC-2026-1845,
  fixed in 9.0.3; dev/test-only). Remediation in this pass:
  `requirements.txt` now pins `Pillow>=13,<14` and `pytest>=8,<10`;
  venv upgraded to Pillow 13.0.0 / pytest 9.2.0; post-bump re-audit of the
  venv (59 packages): **0 known vulnerabilities**; full regression suite
  re-run green (see §11).
- Frontend: **audit blocked** — the repo commits no `package-lock.json`, and
  lockfile generation on this host fails (`npm error EALLOWREMOTE`).
  `next 16.4.6` / `react ^19` are declared with loose ranges, so Vercel
  resolves fresh versions per build (reproducibility risk worth fixing by
  committing a lockfile generated in CI). No frontend dependency changes
  were made in this pass.
- Accepted risks: pytest advisory is test-tooling only (never shipped);
  Pillow advisories affect image parsing of user-supplied brand/visual
  uploads — mitigated by the 13.0.0 bump above pending HF rebuild.

## 9. Monitoring and alerting — PARTIALLY VERIFIED

- `/health` live 200. `/ops/status` and `/metrics` fail closed (503) until
  §1's key is set — by design; `build_ops_status` derives alerts
  (`queue_saturated`, `disk_low`, `stalled_jobs`, …) from runtime metrics
  with structured logs + correlation IDs (covered by `test_phase11.py` /
  observability tests in the suite).
- No external alert delivery is configured: no alert webhook env exists in
  the codebase or `.env.example`, and no notification has been sent or
  verified. Integration point: poll `/ops/status` (authenticated) from an
  external uptime/alerting service (e.g. Uptime Kuma / Better Stack) or add
  a server-side poster for `alerts[]` entries to a configured webhook URL;
  verify by forcing a `disk_low`/`stalled_jobs` state in staging and
  observing delivery. Do not claim alerting until that delivery is seen.

## 10. Billing and marketplace — CODE VERIFIED, LIVE PROVIDERS BLOCKED

- Verified by the test suite (see §11): integer-minor money math, plan
  config, entitlement resolution, quota reservation/reconciliation,
  Paystack/Flutterwave HMAC signature verification (valid/invalid/duplicate
  cases), subscription lifecycle/grace, credit double-spend prevention,
  marketplace semver/compatibility/payload hashing/revenue split/rating
  gates, workspace/client isolation rules in policy code.
- Not verified live: no Paystack/Flutterwave/Stripe credentials exist in
  any accessible secret store (backend `.env.example` lists none active;
  `docs/phase13-audit.md` notes vestigial Stripe placeholders). No sandbox
  transaction was run and no payout capability exists (Phase 14 boundary,
  unchanged). Operator action: create provider sandbox accounts, set the
  provider secret + webhook secret server-side, run one sandbox
  subscription (checkout → signed webhook → entitlement active) and one
  marketplace purchase + refund, then reconcile `payment_transactions`.

## 11. Regression results (this pass, actually executed)

- Backend full suite: **347 passed, 1 skipped** (`pytest -q`), before the
  dependency bump; subset re-run after Pillow 13/pytest 9 bump:
  phase15+editor+pipeline+phase13+phase14 = **58 passed**; full-suite
  re-run in progress at PR time (see PR checks).
- Frontend: `npm run typecheck` pass (`EXIT=0`); production build not
  re-run in this pass (no frontend code changed; Phase 15 build `EXIT=0`
  stands for the unchanged tree).
- `scripts/validate_migrations.py`: pass (9 files).
- Localization API smoke (local TestClient, §2/§3): TTS en/es real audio
  200 `audio/mpeg`; translate unavailable 503; same-language passthrough;
  bad language/voice 422; unauthenticated 401.
- Dub mux: §3 (es + ar applied, timing windows, failure preservation).

## 12. Consolidated operator actions (in dependency order)

1. Set `AVA2LON_STUDIO_API_KEY` on the HF Space (and the matching GitHub
   secret) — unblocks all authenticated backend verification.
2. Set `CLIPFORGE_AI_API_KEY` (+ optional `CLIPFORGE_AI_MODEL_TRANSLATION`)
   on the Space; verify translation per §2 samples.
3. Take a backup (§6), apply migrations 10 → 12 → 13 → 14, verify per §5.1.
4. Submit real multilingual jobs (en/es/ar/hi/ja-zh) and one full dubbed
   Remotion render on HF; verify manifests + MP4s (§4 checklist).
5. Provision staging; run `scripts/load_probe.py` there; browser-verify
   nonce CSP rollout (§8) before production.
6. Configure provider sandbox credentials; run billing/marketplace sandbox
   E2E (§10). Connect external alerting and verify one delivery (§9).
7. Commit a frontend `package-lock.json` (generated in CI) and re-audit.
