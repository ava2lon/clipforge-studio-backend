from __future__ import annotations

"""Phase 10 collaboration: canonical workspace role/permission matrix.

This module is the single source of truth for workspace authorization
semantics on the backend. The frontend mirrors it in
``src/lib/workspaces/roles.ts`` for display/gating only — every protected
operation is enforced server-side (Supabase RLS plus the Next.js API
routes) regardless of what the UI shows.

Roles (lowest to highest privilege):

- viewer: read-only access to explicitly permitted resources.
- reviewer: viewer plus commenting and review decisions.
- editor: create/edit projects, process video, prepare deliverables.
- admin: manage members/settings/projects within the workspace.
- owner: full control including billing visibility and ownership transfer.

Permissions are expressed as the minimum role required. ``reviews.decide``
is granted to admins/owners by role; an assigned reviewer may also decide
on requests assigned to them (enforced by the API layer, which knows the
assignee).
"""

import re
from typing import Any

ROLE_RANK: dict[str, int] = {
    "viewer": 1,
    "reviewer": 2,
    "editor": 3,
    "admin": 4,
    "owner": 5,
}

ROLES: tuple[str, ...] = ("owner", "admin", "editor", "reviewer", "viewer")

# Roles that may be granted through an invitation. Ownership is never
# transferred by invitation; it changes only through an explicit,
# owner-initiated transfer recorded in the audit activity log.
INVITABLE_ROLES: tuple[str, ...] = ("admin", "editor", "reviewer", "viewer")

# Minimum role required for each permission.
PERMISSIONS: dict[str, str] = {
    "workspace.read": "viewer",
    "workspace.settings.manage": "admin",
    "workspace.archive": "owner",
    "members.read": "viewer",
    "members.manage": "admin",
    "invites.manage": "admin",
    "projects.read": "viewer",
    "projects.create": "editor",
    "projects.edit": "editor",
    "projects.assign": "editor",
    "collaborators.manage": "admin",
    "clients.read": "viewer",
    "clients.manage": "admin",
    "comments.create": "reviewer",
    "comments.moderate": "admin",
    "reviews.request": "editor",
    "reviews.decide": "admin",
    "jobs.create": "editor",
    "brand.read": "viewer",
    "brand.manage": "editor",
    "publishing.prepare": "editor",
    "usage.read": "admin",
    "activity.read": "viewer",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def is_workspace_role(value: Any) -> bool:
    return isinstance(value, str) and value in ROLE_RANK


def role_rank(role: Any) -> int:
    """Numeric rank for a role; unknown roles rank 0 (no access)."""
    if not isinstance(role, str):
        return 0
    return ROLE_RANK.get(role, 0)


def can(role: Any, permission: str) -> bool:
    """Return True when ``role`` meets the minimum role for ``permission``."""
    minimum = PERMISSIONS.get(permission)
    if minimum is None:
        return False
    return role_rank(role) >= ROLE_RANK[minimum]


def can_manage_role(actor_role: Any, target_role: Any) -> bool:
    """Whether an actor may change/remove a member holding ``target_role``.

    Owners manage everyone except they cannot be demoted/removed by anyone
    but another owner (and never the last owner — enforced by the API and a
    database trigger). Admins may manage non-owner members only, and may
    not grant the owner or admin role unless they are the owner... admin
    granting admin is allowed; granting owner is never allowed here.
    """
    if not is_workspace_role(actor_role) or not is_workspace_role(target_role):
        return False
    if target_role == "owner":
        return actor_role == "owner"
    return role_rank(actor_role) >= ROLE_RANK["admin"]


def can_grant_role(actor_role: Any, new_role: Any) -> bool:
    """Whether an actor may assign ``new_role`` to a member/invitee."""
    if not is_workspace_role(new_role) or new_role == "owner":
        return False
    if actor_role == "owner":
        return True
    if actor_role == "admin":
        return new_role != "owner"
    return False


def normalize_email(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    if not email or len(email) > 254 or not _EMAIL_RE.match(email):
        return None
    return email


def invite_email_matches(invite_email: Any, user_email: Any) -> bool:
    """Invitation acceptance requires the authenticated email to match."""
    invite = normalize_email(invite_email)
    user = normalize_email(user_email)
    return invite is not None and user is not None and invite == user


def is_uuid(value: Any) -> bool:
    return isinstance(value, str) and bool(_UUID_RE.match(value))


def collaboration_capabilities() -> dict[str, Any]:
    """Machine-readable Phase 10 capability summary for ``/capabilities``."""
    return {
        "available": True,
        "roles": list(ROLES),
        "invitable_roles": list(INVITABLE_ROLES),
        "role_rank": dict(ROLE_RANK),
        "permissions": dict(PERMISSIONS),
        "workspace_kinds": ["personal", "team", "agency", "client"],
        "invitation": {
            "token": "single-use, stored as SHA-256 hash only",
            "expiry_days": 7,
            "email_match_required": True,
            "resend_limit_per_hour": 3,
            "create_limit_per_day": 20,
        },
        "reviews": {
            "decisions": ["approved", "rejected", "changes_requested"],
            "approval_authorizes_publishing": False,
        },
        "usage": "attribution_only_existing_per_user_quota",
    }
