"""Phase 5 backend tests: export presets, preset validation, feedback scoring."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api import app
from renderer.export_presets import (
    EXPORT_PRESETS, get_export_preset, list_export_presets,
    validate_export_preset_for_edit, validate_render_against_preset,
)
from renderer.feedback import FeedbackConfig, evaluate_feedback
from tests.test_editor import _fixture_job, _settings
from renderer import jobs

client = TestClient(app)


def test_preset_catalog_mirrors_frontend_ids_and_never_claims_verified():
    ids = [p["id"] for p in list_export_presets()]
    assert ids == ["tiktok", "youtube-shorts", "instagram-reels", "instagram-feed-square", "youtube-landscape"]
    for preset in list_export_presets():
        assert preset["verified"] is False
        assert preset["specification_sources"], preset["id"]
        assert preset["width"] > 0 and preset["height"] > 0
        assert preset["audio"]["codec"] == "aac"


def test_preset_aspect_must_match_edit_aspect():
    assert validate_export_preset_for_edit(None, "9:16") == {}
    assert validate_export_preset_for_edit("tiktok", "9:16")["id"] == "tiktok"
    with pytest.raises(ValueError, match="requires aspect ratio"):
        validate_export_preset_for_edit("tiktok", "16:9")
    with pytest.raises(ValueError, match="Unknown export preset"):
        validate_export_preset_for_edit("myspace", "9:16")


def test_render_validation_reports_violations_without_compliance_claim():
    result = validate_render_against_preset("youtube-shorts", {
        "width": 1080, "height": 1920, "fps": 30,
        "duration_seconds": 200, "file_bytes": 10_000_000, "video_bitrate_mbps": 2.0,
    })
    assert result["compliant_with_preset_limits"] is False
    assert len(result["violations"]) == 1
    assert "not a platform acceptance guarantee" in result["compliance_claim"]

    ok = validate_render_against_preset("youtube-shorts", {
        "width": 1080, "height": 1920, "fps": 30, "duration_seconds": 60,
    })
    assert ok["compliant_with_preset_limits"] is True
    assert ok["violations"] == []


def test_render_validation_skips_unset_caps_and_flags_missing_duration():
    # youtube-landscape has no duration/file caps configured: huge file is fine.
    result = validate_render_against_preset("youtube-landscape", {
        "width": 1920, "height": 1080, "fps": 120, "duration_seconds": 99999,
        "file_bytes": 10**12,
    })
    assert any("frame rate" in v for v in result["violations"])
    assert not any("duration" in v for v in result["violations"])

    missing = validate_render_against_preset("tiktok", {"width": 1080, "height": 1920})
    assert any("duration is unavailable" in v for v in missing["violations"])


def test_create_clip_edit_accepts_matching_preset_and_rejects_mismatch(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    settings = _settings() | {"export_preset": "tiktok"}
    state = jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, settings)
    assert state["settings"]["export_preset"] == "tiktok"

    mismatched = _settings() | {"export_preset": "youtube-landscape"}
    with pytest.raises(ValueError, match="requires aspect ratio"):
        jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, mismatched)

    legacy = _settings()
    state = jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, legacy)
    assert state["settings"]["export_preset"] is None


def _records(count=12, platform="youtube"):
    return [{
        "clip_key": f"clip-{i:02d}", "platform": platform,
        "views": 1000, "likes": i * 10, "comments": 0, "shares": 0,
        "audience_size": 10_000, "post_age_days": 5,
    } for i in range(count)]


def test_feedback_below_minimum_sample_applies_no_adjustment():
    result = evaluate_feedback(_records(3))
    assert all(v["adjustment"] == 0.0 for v in result["adjustments"].values())
    assert result["adjustments"]["clip-02"]["observed_performance_index"] is None
    assert result["platform_status"]["youtube"]["qualifying"] is False


def test_feedback_qualifying_platform_produces_bounded_deterministic_adjustment():
    first = evaluate_feedback(_records(12))
    second = evaluate_feedback(list(reversed(_records(12))))
    assert first == second  # deterministic regardless of input order
    assert first["adjustments"]["clip-11"]["adjustment"] == 10.0
    assert first["adjustments"]["clip-00"]["adjustment"] == -10.0
    assert first["adjustments"]["clip-11"]["observed_performance_index"] == 100.0
    explanations = first["adjustments"]["clip-11"]["explanations"]
    assert any("association only" in text for text in explanations)


def test_feedback_skips_immature_and_denominatorless_without_zero_filling():
    records = _records(12) + [
        {"clip_key": "fresh", "platform": "youtube", "views": 500, "likes": 5, "post_age_days": 0.2},
        {"clip_key": "no-views", "platform": "youtube", "likes": 5, "post_age_days": 9},
        {"clip_key": "", "platform": "youtube", "views": 1},
        {"clip_key": "negative", "platform": "youtube", "views": -3, "post_age_days": 9},
    ]
    result = evaluate_feedback(records)
    assert result["skipped"] == {"immature_posts": 1, "missing_denominator": 1, "invalid_records": 2}
    assert "fresh" not in result["adjustments"]
    assert result["platform_status"]["youtube"]["mature_usable_posts"] == 12


def test_feedback_uses_audience_normalization_when_available():
    records = [
        {"clip_key": f"c{i}", "platform": "tiktok", "views": 100, "likes": 1,
         "audience_size": 1000 if i < 11 else 10, "post_age_days": 3}
        for i in range(12)
    ]
    result = evaluate_feedback(records)
    # c11 has the same raw likes but 100x smaller audience -> highest rate.
    assert result["adjustments"]["c11"]["observed_performance_index"] == 100.0
    assert result["adjustments"]["c11"]["platforms"]["tiktok"]["basis"] == "engagement_per_audience_member"


def test_feedback_config_bounds_validated():
    with pytest.raises(ValueError):
        FeedbackConfig(min_posts_per_platform=0)
    with pytest.raises(ValueError):
        FeedbackConfig(max_adjustment=99)


def test_feedback_endpoint_requires_key_and_returns_overlay(monkeypatch):
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "phase5-secret")
    assert client.post("/feedback/evaluate", json={"records": _records(12)}).status_code == 401
    response = client.post(
        "/feedback/evaluate", headers={"X-API-Key": "phase5-secret"},
        json={"records": _records(12)},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["feedback_version"] == 1
    assert body["adjustments"]["clip-11"]["adjustment"] == 10.0


def test_capabilities_include_export_presets():
    body = client.get("/capabilities").json()
    assert {p["id"] for p in body["export_presets"]} == set(EXPORT_PRESETS)
