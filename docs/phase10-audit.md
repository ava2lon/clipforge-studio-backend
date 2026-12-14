# Phase 10 audit — Collaboration and agency workspace

## Existing architecture (audited)

- Auth/profiles: Supabase Auth; `public.profiles` provisioned by trigger
  (`plan`, per-user `usage_quota_minutes`/`used_minutes`/`reserved_minutes`).
  Quota reservations live in `studio_usage_reservations` and are mutated only
  via SECURITY INVOKER RPCs (`reserve_/settle_clipforge_job_quota`).
- Projects: `projects(id,user_id,title,source_url,storage_path,status,
  duration,team_id)`. RLS is strictly owner-only for projects/clips/jobs/
  studio edits. Legacy `teams`/`team_members` tables (roles
  owner/admin/editor/viewer) exist in the schema snapshot but are unused by
  the application; new workspaces are a separate, additive model.
- Jobs: Supabase UUID is the public job id; a separate 32-hex worker id maps
  to the FastAPI backend (`renderer/jobs.py`). There is no `jobs.created_by`
  today, so job creation cannot be attributed inside shared projects.
- Storage: private buckets with owner-folder policies (`<uid>/...`); brand
  assets use `<uid>/brand-kit/...` (5 MB raster). Brand Kit settings are
  personal, stored in auth user_metadata (`clipforge_brand_kit`).
- Frontend proxies: ~16 server routes under `src/app/api/studio/**` repeat
  the pattern session user -> jobs row -> project ownership
  (`.eq("user_id", user.id)`) -> backend service. Shared-project access
  therefore requires a shared access helper, not per-route reinvention.
- Publishing (Phase 5), agent (Phase 8) and analytics (Phase 9) already
  enforce ownership server-side with the admin client; Phase 10 reuses that
  pattern. The FastAPI worker needs no workspace logic: this layer is
  Supabase/Next.js tier, like publishing.
- Billing/quota is per-user. Phase 10 keeps it unchanged and provides
  workspace usage as attribution/overview only — no new billing is invented.

## Gaps addressed by Phase 10

1. No workspace/membership/invitation model; no roles beyond legacy teams.
2. Projects cannot be shared; collaborators, reviewers, clients cannot be
   scoped; no cross-workspace isolation guarantees.
3. No comments, review requests, notifications, or activity feed.
4. No workspace/client Brand Kit profiles; brand storage is owner-folder only.
5. No per-user attribution on jobs for shared projects.
6. No optimistic-concurrency/version history beyond existing edit.updated_at.

## Migration plan (additive, backward-compatible)

`supabase/migrations/workspace_phase10.sql`:

- New tables: `workspaces`, `workspace_members`, `workspace_invites`
  (SHA-256 token hash only, 7-day expiry, resend counters), `clients`,
  `project_collaborators`, `project_activity`, `studio_comments`,
  `review_requests` (one pending request per deliverable),
  `notifications` (per-user dedupe key), `notification_preferences`,
  `workspace_brand_profiles`.
- Additive columns: `projects.workspace_id/client_id/access_restricted`,
  `jobs.created_by` (backfilled from project owner; trigger defaults to
  `auth.uid()`).
- Backfill: one personal workspace + owner membership per existing profile;
  existing projects mapped to their owner's personal workspace. Existing
  personal workflows and RLS owner policies are untouched; shared-access
  policies are added beside them (permissive OR), never replacing them.
- Helpers: `workspace_role()`, `role_rank()`, `can_access_project()`
  (SECURITY DEFINER, stable) encode restricted-project, collaborator and
  external-client isolation. A trigger blocks demoting/removing the last
  workspace owner.
- Storage: additional `brand-assets` policies for
  `workspaces/<uuid>/brand-kit/...` gated by membership role, using an
  exception-safe path parser function.

## Activation

The migration is delivered as SQL and must be applied by an operator with
Supabase credentials (SQL editor or psql) after backup. Until it is applied,
all Phase 10 APIs return HTTP 503 `WORKSPACE_MIGRATION_PENDING` and the
frontend shows a setup notice; owner-only behavior is unchanged (the shared
access helper falls back to owner checks when workspace columns are absent).

## Explicit non-goals / limitations

- No email delivery exists in the stack: invitation links are returned to
  the inviter to share through their own channel.
- No real-time collaborative editing; concurrency protection relies on the
  existing edit version/`updated_at` behavior plus role gating.
- Review approval never authorizes public publishing (`publishes: false`).
- Workspace usage is attribution over the existing per-user quota, not a
  new billing system.
