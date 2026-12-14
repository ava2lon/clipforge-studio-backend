# ClipForge Phase 13 — Monetization Audit and Architecture Plan

Status: written before modifying billing behaviour. Scope: Phase 13 only.

## 1. Audit findings (verified by inspection)

### Existing quota (the system Phase 13 must preserve)
- `profiles` has `plan` (Postgres enum `'Free' | 'Creator' | 'Pro' | 'Agency'`),
  `usage_quota_minutes` (default **30**), `used_minutes`, `reserved_minutes`.
  Counters are **lifetime** totals — there is no monthly reset anywhere.
- Atomic reservation/settlement lives in
  `reserve_clipforge_job_quota` / `settle_clipforge_job_quota`
  (`supabase/schema.sql` + `studio_clipping_storage.sql`), service-role only,
  advisory-locked per job. Settlement bills `ceil(source_seconds/60)` minutes
  on completion and releases on failure; `studio_usage_reservations` is the
  ledger. Quota is **per user**; Phase 10 shared projects still reserve
  against the submitting user, and the reconciler cron backstops settlement.
  Phase 12 developer keys draw on the same owner allocation (no bypass).
- The FastAPI worker is quota-aware only via `max_source_duration_seconds`
  (= reserved minutes × 60) computed server-side in the Next.js tier.

### Existing billing surface
- `/billing` page (Phase ≤11): read-only plan/usage display from `profiles`.
  No checkout, no subscriptions table, no invoices, no payment code.
- Marketing `/pricing`: hard-coded tiers with invented `$29`/`$99` prices and
  feature claims that no backend enforces. **These amounts are not real
  prices** and must not be charged or advertised as set. Phase 13 replaces
  them with DB-configured plans (price unset ⇒ not purchasable, shown as such).
- `.env.example` lists vestigial `STRIPE_SECRET_KEY`/`STRIPE_WEBHOOK_SECRET`
  with zero code usage. No Paystack/Flutterwave/Stripe integration exists.
  No provider credentials are configured in any audited file.

### Usage today
- Processing: reservation ledger above (reserved/settled/released, per job).
- API requests: `developer_api_usage` (Phase 12, per key/user/workspace).
- Storage/render duration/bandwidth: not metered (no trustworthy source);
  Phase 13 reports these as unavailable, never as zero or estimates.

## 2. Provider selection (Nigerian merchant)

| Provider | Nigeria merchant | NGN settlement | Recurring | Webhook signing | Verdict |
|---|---|---|---|---|---|
| **Paystack** | Yes (NG company) | Yes, to NG bank; intl cards | Native subscriptions + txns | HMAC-SHA512 over raw body (`x-paystack-signature`) | **Primary adapter** |
| **Flutterwave** | Yes (NG-origin, pan-African) | Yes | Payment plans / tokens | `verif-hash` SHA-256 header | **Secondary adapter** |
| Stripe | **No** (not in supported merchant countries; requires foreign entity) | No NGN payout to NG | Yes | `Stripe-Signature` HMAC | **Rejected for now** (revisit if a supported entity exists) |

Selection is by server env `BILLING_PROVIDER=paystack|flutterwave` (default
`disabled` ⇒ checkout returns 503, free/manual flows unaffected). Provider
secrets are server-only env vars; raw card data never touches ClipForge.

Key principle: **our DB is the subscription ledger.** A payment activates
entitlements only after server-side verification (provider verify endpoint
cross-checked against our `payment_transactions` row: amount in integer minor
units, currency, reference) or a signature-verified provider webhook, both
idempotent. Browser redirects never activate anything.

## 3. Monthly allowances without replacing the quota RPCs (migration strategy)

The RPCs stay byte-identical. Monthly semantics are implemented by keeping
`profiles.usage_quota_minutes` synchronised as:

```
usage_quota_minutes = quota_offset_minutes + plan_monthly_minutes + credit_balance
quota_offset_minutes = profiles.used_minutes at current period start (stored on the subscription)
```

RPC remaining (`quota − used − reserved`) then equals
`plan_monthly − period_used + credits − reserved` exactly, including after
credit consumption (balance and `used_minutes` move together). On period
rollover the offset snapshot advances to current lifetime `used_minutes`.
Unlimited plans set quota `0`, which the RPC already treats as unlimited.
Rollback = stop the Phase 13 cron/entitlement sync; RPCs and data unchanged.

Workspace subscriptions govern workspace entitlements (seats, projects, API
and webhook limits, features, concurrency). Processing minutes remain
per-user per Phase 10/11 rules; a workspace subscription additionally syncs
the workspace **owner's** profile quota (the billing owner), which is the
documented attribution for workspace minutes in this phase.

`profiles.plan` enum has no `Enterprise` value; it remains a legacy display
field synced to the closest enum value (Enterprise plans map to `'Agency'`).
Canonical plan identity lives in `billing_plans`/`subscriptions`.

## 4. Plans and entitlements (no invented prices)

Seeded, DB-configurable plans: `free`, `creator`, `professional`, `agency`,
`enterprise` (monthly/annual prices **NULL** until an admin sets integer
minor-unit amounts + currency in the admin dashboard/env-reviewed seed),
plus top-up credit packs (processing-minutes credits, also unpriced until
configured). Entitlements per plan (JSONB, admin-editable, enforced
server-side): monthly processing minutes, max upload MB, concurrent jobs,
renders/month, storage MB (reported, not yet hard-enforced — no trustworthy
storage meter exists), max projects, max team members, API requests/month,
webhook endpoints, and feature flags (advanced AI, advanced analytics,
automation/API access). Resolution precedence: workspace subscription (for
workspace ops) → personal subscription → lazily created Free subscription.
Every resolution that changes quota/entitlements writes an audit row.

Enforcement points (all server-side): job submission (concurrency + period
minutes, via the existing reservation RPC as backstop), developer API auth
(monthly API cap), webhook endpoint creation (endpoint cap), workspace
invites (seat cap), project creation APIs (project cap), checkout (admin/
owner only, server-set amounts).

## 5. Lifecycle and money integrity

- States: `trialing`, `active`, `past_due` (grace: entitlements until
  `current_period_end + grace_days`, default 3, configurable), `canceled`
  (entitled until period end), `expired` (downgraded to Free; data/projects
  preserved, active jobs never terminated).
- Upgrades: immediate on verified payment (new period from payment time).
  Downgrades: scheduled (`pending_plan_key`) applied at period end.
  Proration is provider/ledger-recorded as an explicit adjustment row using
  integer minor-unit arithmetic — never floats (no `float` money anywhere;
  JS `number` only for integers < 2^53, formatted via string math).
- Idempotency: unique `(provider, provider_reference)`, unique
  `(provider, provider_event_id)` for webhooks, unique credit/usage dedupe
  keys, guarded status transitions; duplicate deliveries are no-ops.
- Refunds: admin-initiated through the provider adapter, recorded in
  `billing_refunds`, synchronized by webhook; refund of a subscription
  payment schedules cancellation at period end (no instant entitlement
  theft mid-job) unless an admin explicitly expires it (audited).

## 6. Dependencies that block what

- Operator must apply, in order: `workspace_phase10.sql`,
  `developer_platform_phase12.sql`, then `billing_phase13.sql`, and set
  `BILLING_PROVIDER` + provider keys + plan prices before any paid checkout
  can be used. Until then: Free/manual entitlements work, paid checkout
  fails closed (503), nothing is charged.
- Carried forward, still open: production backup/restore drill, staging load
  test, nonce-based CSP, dependency-vulnerability triage, external
  monitoring/alerting. None block merging this code; all block calling
  payments “production-ready” — sandbox/mock verification only is claimed.

## 7. Implementation sequence
1. Backend pure helpers + capabilities (`renderer/billing.py`, tests).
2. Migration + validator extension.
3. Pure TS policy (periods, money, entitlement resolution math) + provider
   adapters (Paystack, Flutterwave) with mock-fetch tests.
4. Server services: entitlements, usage metering, subscriptions/credits/refunds.
5. Session billing routes + provider webhook + cron tick; entitlement
   enforcement patches (jobs, API auth, webhooks, invites, projects).
6. Public API billing endpoints + Phase 12 event catalogue extensions.
7. Billing dashboard (user + admin), marketing pricing from DB plans.
8. Tests (pure + backend), typecheck, build; PRs, merge, deploy verification.
