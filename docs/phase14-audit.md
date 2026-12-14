# ClipForge Phase 14 — Marketplace Audit and Architecture Plan

Status: written before modifying existing systems. Scope: Phase 14 only.

## 1. Audit findings (verified by inspection)

### Reusable production resources already in the stack
- **Editing presets** (`frontend/src/features/editor/editing-presets.ts`, mirrored
  in backend `renderer/production.py`): 7 data presets applied to the canonical
  `ClipEditDraft` via `applyEditingPresetToDraft`, then serialized by the existing
  adapter. Marketplace editing resources reuse exactly this field set.
- **Export presets** (5 platform presets, backend-validated limits): reusable as
  `export_config` payloads (aspect ratio + preset id only).
- **Brand templates** (`classic|creator|clean|neon` + colors/fonts/intro/outro
  fields on the draft): reusable as `brand_kit` payloads; workspace Brand Kits
  (Phase 10) remain the storage/permission authority — marketplace installs
  never overwrite a workspace Brand Kit automatically.
- **Agent workflow templates** (backend `renderer/agent.py`
  `list_workflow_templates`: 4 templates; creation accepts a validated config
  object, approval policies enforced by the agent): marketplace `agent_workflow`
  resources reuse the same config keys; the agent templates route merges
  installed marketplace workflows so existing creation/approval flows apply.
- **Billing (Phase 13)**: provider adapters (Paystack primary, Flutterwave
  secondary), integer minor units, server-side verification, webhook dedupe in
  `billing_webhook_events`, audit log. Marketplace purchases reuse the adapters
  and dedupe table with separate `mp_` references and revenue split recorded on
  the purchase row — subscription revenue stays separate.
- **Public API (Phase 12)**: developer keys, scopes, outbox events, signed
  webhook delivery. Marketplace API operations reuse key auth; moderation and
  financial administration stay session-only behind the admin allowlist.
- **Workspaces (Phase 10)**: membership/roles gate workspace libraries;
  personal libraries are per-user; RLS + server checks both apply.

### Gaps to build
No marketplace tables, creator model, installation/purchase/review model,
payload validation/integrity, moderation queue, or Studio apply path for
installed resources existed. Executable/code resources are out of scope:
marketplace payloads are validated JSON data only, never executed.

## 2. Architecture

- Tables (additive migration `marketplace_phase14.sql`): creators, resources
  (metadata), versions (metadata + integrity hash), payloads (**service-role
  only** so paid payloads never leak through RLS/anon reads), installations
  (pinned versions, partial-unique one active per scope), purchases (revenue
  split snapshot, dedupe key), reviews (one per user/resource, verified-purchase
  flag), moderation records. RLS owner-scoped; writes via server services.
- Seed: official free resources derived from the existing catalogues only
  (7 editing presets + 4 agent workflow templates, v1.0.0). No ratings,
  downloads, or popularity are seeded; counts are computed from real rows and
  a rating average is displayed only with ≥3 reviews.
- Compatibility: semantic versions, `min_client_version`, required-capability
  lists per category; installs pin a version; updates/rollback are explicit;
  existing projects keep their pinned version payload.
- Monetization: free / one-time / subscription-included. Prices live on the
  resource row (creator-set within platform limits, server-validated);
  commission bps comes from `MARKETPLACE_COMMISSION_BPS` env (never hardcoded,
  unset ⇒ 0). No payouts are implemented or claimed.
- Moderation: creator submissions land as `pending_review`; only allowlisted
  admins (session) can publish/reject/hide; every action is audit-logged.
  Withdrawn resources block new installs but preserve installed access.

## 3. Rollback
Stop reading/writing marketplace routes (feature is additive tables + new
routes); existing Studio/agent/billing flows are untouched. Payloads for
seeded official resources duplicate existing in-code catalogues, so removing
marketplace apply paths needs no data migration.
