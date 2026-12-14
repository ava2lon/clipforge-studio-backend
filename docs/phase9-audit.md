# Phase 9 Audit — Predictive Analytics and Content Optimization

## Existing assets inspected

### Publishing / analytics ingestion (frontend, Phase 5)
- `publish_posts` (Supabase): provider, preset, caption, timezone, scheduled/published
  timestamps, `provider_post_id`, status lifecycle. Owned via `user_id`, RLS-enforced.
- `performance_snapshots` (Supabase, append-only): `(post_id, provider, metric, value,
  source, retrieved_at)`. A missing metric is *no row*, never a fabricated zero.
- Provider insights actually implemented:
  - YouTube Analytics API v2 — `views, likes, comments, shares` per video.
  - TikTok Display API v2 `video/list` — `view_count, like_count, comment_count, share_count`.
  - Instagram/Facebook — publishing disabled by documented boundary (no public media URL);
    no insights source exists. **Not assumed.**
- Cron refresh (`src/lib/publishing/service.ts`) pulls snapshots for recently published
  posts with bounded volume; failures are classified (rate limit / reauth / provider error).
- Analytics page renders latest-per-metric snapshots with source + retrieval time and a
  totals card explicitly labelled as snapshot sums, plus the backend feedback overlay.

### Backend feedback (Phase 5)
- `renderer/feedback.py::evaluate_feedback` — per-platform engagement-rate percentiles,
  maturity filter (default ≥1 day), minimum 10 mature posts per platform before any
  adjustment, bounded (±10 default), skipped-reason accounting. Deterministic.
- Phase 8 `strategy_recommendations` reuses it but the UI sends `records: []`, so the
  measured-feedback section is honestly empty today.

### Agent (Phase 8)
- `renderer/agent.py` — deterministic tools, approval gates, JSON stores under workdir,
  `strategy` endpoint separating recommendations from measured feedback.
- Clip features live in job manifests (`clipforge_manifest.json`): Phase 1 scores/factors,
  Phase 6 intelligence (topics, narrative), durations, transcripts. Publishing records
  today carry **no** topic/duration/editing-style features — predictions by those features
  are only possible where features are supplied with a record.

## Gaps for Phase 9

1. No normalized, queryable performance-record layer in the backend: records exist only as
   Supabase snapshot rows; nothing dedupes/syncs them into the intelligence layer, and
   watch-time/retention/impressions/saves/CTR have no provider source at all.
2. No predictive model: feedback.py quantifies *past* percentile position, it does not
   estimate future per-platform performance ranges with confidence.
3. No experiment tracking or statistical evaluation.
4. No governed optimization-feedback loop: insights cannot be proposed, approved,
   versioned, applied to agent ranking, or rolled back.
5. Frontend analytics page is read-only display; no sync/predict/insights/experiment/profile UX.

## Implementation plan (this phase, incremental)

Backend (`renderer/predictive.py`, additive `/agent/analytics/*` endpoints):
- Owner-scoped record store (JSON, atomic writes, lock) with idempotent upsert keyed by
  `(platform, provider_post_id|clip_key, retrieved_at)`; canonical normalization mapping
  provider aliases (view_count→views, etc.), preserving `None` for unavailable metrics and
  provenance (`source`, `retrieved_at`, reporting `window`), platform definitions kept via
  `metric_definitions` per platform. Pagination (limit/offset, capped).
- Baseline predictive model: per-platform engagement-rate distribution from verified
  records; feature-conditioned subsets (topic, duration bucket, publish hour-of-day in the
  record's timezone) used only when they meet minimum-sample thresholds; otherwise falls
  back to platform-wide with lower confidence, or `insufficient_data` below threshold.
  Output: expected engagement-rate p25–p75 range when sufficient, confidence level,
  evidence counts, plain-language explanations. Predictions never presented as guarantees
  and stored/returned separately from measured performance.
- Content intelligence: topic/duration/hour/platform aggregates with sample-size labels;
  fatigue signal (first-half vs second-half median engagement for topics with enough
  samples in both halves); underperformers vs platform median.
- Publishing optimization: best hour buckets and posting frequency from actual records,
  each with n and basis; no automatic rescheduling anywhere.
- Experiments: hypothesis/metric/variants/min-sample/platform/window definitions;
  idempotent observations; evaluation with Welch's t-test (normal approximation, method
  labelled), effect size, and explicit `inconclusive_*` states. Significance claimed only
  when sample minimums, platform match, and p<0.05 all hold.
- Optimization profiles: evidence-backed drafts (preferred duration bucket, topic boosts,
  best hours) that are **never auto-applied**; explicit apply/rollback with version history.
  The agent reads an active profile only when a workflow explicitly enables it
  (`use_optimization_profile`), applying bounded ordering adjustments recorded in history.
- Agent analytics review endpoint: one report separating verified facts, predictions, and
  recommendations, plus proposed experiments/profiles — applying anything still requires
  the explicit profile endpoints (human approval).

Frontend:
- Service functions + session-authenticated proxy routes under `/api/studio/agent/analytics/*`.
  A server-side sync reads the user's published posts + latest snapshots (existing RLS/admin
  pattern) and upserts normalized records into the backend — no new provider calls, no
  fabricated metrics. Records carry only features actually known (platform, clip key,
  publish hour/timezone, preset); topic/duration enter predictions only when supplied.
- Predictive panel on the analytics page: sync status, prediction form (platform/duration/
  topic → range + confidence + explanations or insufficient-data notice), insights list,
  experiment create/observe/evaluate, profile propose/apply/rollback with version history.
  Loading/empty/stale/unavailable/error states; every figure shows source/period.

Out of scope / honest limitations:
- No new provider metric sources: watch time, retention, impressions, saves, CTR remain
  `unavailable` until a provider API exposes them to us. Normalization preserves them as
  nulls.
- Experiments compare values recorded with provenance (provider snapshots or labelled
  manual entries); no platform-side randomization is claimed.
- No automatic publishing/rescheduling changes; profiles affect agent clip ordering only
  when explicitly enabled per workflow and approved by the user.
