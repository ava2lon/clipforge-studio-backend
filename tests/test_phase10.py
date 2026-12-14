"""Phase 10 collaboration: role matrix, capabilities, agent config scoping."""

import pytest

from renderer import agent
from renderer.capabilities import collect_capabilities
from renderer.workspaces import (
    INVITABLE_ROLES,
    PERMISSIONS,
    ROLE_RANK,
    can,
    can_grant_role,
    can_manage_role,
    collaboration_capabilities,
    invite_email_matches,
    is_uuid,
    normalize_email,
    role_rank,
)

BASE_CONFIG = {"source": {"type": "media_url", "url": "https://example.com/video.mp4"}}


def test_role_rank_ordering_and_unknown_roles():
    assert role_rank("owner") > role_rank("admin") > role_rank("editor")
    assert role_rank("editor") > role_rank("reviewer") > role_rank("viewer")
    assert role_rank("superuser") == 0
    assert role_rank(None) == 0
    assert ROLE_RANK == {"viewer": 1, "reviewer": 2, "editor": 3, "admin": 4, "owner": 5}


def test_permission_matrix_minimum_roles():
    assert can("viewer", "projects.read") is True
    assert can("viewer", "projects.create") is False
    assert can("reviewer", "comments.create") is True
    assert can("reviewer", "reviews.request") is False
    assert can("editor", "reviews.request") is True
    assert can("editor", "jobs.create") is True
    assert can("editor", "members.manage") is False
    assert can("admin", "members.manage") is True
    assert can("admin", "workspace.archive") is False
    assert can("owner", "workspace.archive") is True
    assert can("owner", "usage.read") is True
    assert can("editor", "usage.read") is False
    assert can("owner", "does.not.exist") is False
    assert can(None, "projects.read") is False


def test_every_permission_uses_a_known_minimum_role():
    for minimum in PERMISSIONS.values():
        assert minimum in ROLE_RANK


def test_owner_cannot_be_granted_or_managed_by_non_owners():
    assert "owner" not in INVITABLE_ROLES
    assert can_grant_role("owner", "admin") is True
    assert can_grant_role("owner", "owner") is False
    assert can_grant_role("admin", "editor") is True
    assert can_grant_role("admin", "owner") is False
    assert can_grant_role("editor", "viewer") is False
    assert can_manage_role("admin", "owner") is False
    assert can_manage_role("owner", "owner") is True
    assert can_manage_role("admin", "editor") is True
    assert can_manage_role("editor", "viewer") is False


def test_invite_email_matching_is_normalized_and_strict():
    assert normalize_email("  User@Example.COM ") == "user@example.com"
    assert normalize_email("not-an-email") is None
    assert normalize_email("") is None
    assert normalize_email(42) is None
    assert invite_email_matches("User@Example.com", "user@example.com") is True
    assert invite_email_matches("user@example.com", "other@example.com") is False
    assert invite_email_matches("bad", "user@example.com") is False


def test_uuid_validation():
    assert is_uuid("123e4567-e89b-12d3-a456-426614174000") is True
    assert is_uuid("not-a-uuid") is False
    assert is_uuid(None) is False


def test_capabilities_expose_collaboration_matrix():
    caps = collect_capabilities()
    collab = caps["collaboration"]
    assert collab["available"] is True
    assert collab["roles"] == ["owner", "admin", "editor", "reviewer", "viewer"]
    assert collab["permissions"]["members.manage"] == "admin"
    assert collab["reviews"]["approval_authorizes_publishing"] is False
    assert collab["invitation"]["email_match_required"] is True
    assert collab["invitation"]["token"] == "single-use, stored as SHA-256 hash only"
    assert collaboration_capabilities()["role_rank"] == ROLE_RANK


def test_agent_config_accepts_optional_workspace_id():
    config = agent.validate_workflow_config(
        {**BASE_CONFIG, "workspace_id": "123e4567-e89b-12d3-a456-426614174000"}
    )
    assert config["workspace_id"] == "123e4567-e89b-12d3-a456-426614174000"


def test_agent_config_workspace_id_defaults_to_none_for_compatibility():
    config = agent.validate_workflow_config(dict(BASE_CONFIG))
    assert config["workspace_id"] is None


def test_agent_config_rejects_malformed_workspace_id():
    with pytest.raises(agent.AgentError):
        agent.validate_workflow_config({**BASE_CONFIG, "workspace_id": "not-a-uuid"})
