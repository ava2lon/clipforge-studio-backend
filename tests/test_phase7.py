"""Phase 7 professional-production tests (pure/deterministic, no media rendering)."""
import json
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from api import app
from renderer import jobs
from renderer.pipeline import _speaker_ranges
from renderer.production import (
    apply_editing_preset, build_pause_cut_filter, callout_windows, compute_pause_cuts,
    kept_segments, remap_captions, remap_keyframes, remap_placements,
    suggest_broll_with_reasons, suggest_callout_text, validate_production_settings,
    zoom_segments_for_captions,
)
from renderer.render_config import build_audio_filters, build_music_mix_filter

client = TestClient(app)

CAPS = [
    {"start": 0.0, "end": 2.0, "text": "Welcome to the office tour today"},
    {"start": 2.0, "end": 4.0, "text": "Our team builds rockets for launch days"},
    {"start": 7.0, "end": 9.0, "text": "The rocket test passed every check"},
    {"start": 9.0, "end": 11.0, "text": "Remember this finally"},
]


# ---------------------------------------------------------------- presets

def test_preset_fills_only_default_fields():
    settings = {"editing_preset": "fast-paced"}
    apply_editing_preset(settings)
    assert settings["caption_style"] == "bold"
    assert settings["zoom_intensity"] == 0.70
    assert settings["remove_pauses"] is True


def test_preset_explicit_non_defaults_win():
    settings = {"editing_preset": "podcast", "caption_style": "minimal",
                "transition": "fade", "transition_duration": 0.9, "zoom_intensity": 0.5}
    apply_editing_preset(settings)
    assert settings["caption_style"] == "minimal"
    assert settings["transition_duration"] == 0.9
    assert settings["zoom_intensity"] == 0.5


def test_unknown_preset_rejected():
    with pytest.raises(ValueError, match="editing_preset"):
        validate_production_settings({"editing_preset": "cinematic-epic"}, 20.0)


def test_production_settings_validation_ranges():
    with pytest.raises(ValueError, match="zoom_intensity"):
        validate_production_settings({"zoom_intensity": 1.4}, 20.0)
    with pytest.raises(ValueError, match="music_volume"):
        validate_production_settings({"music_volume": -0.1}, 20.0)
    with pytest.raises(ValueError, match="leave at least 1 second"):
        validate_production_settings(
            {"brand_intro_text": "Hi", "brand_outro_text": "Bye",
             "brand_intro_seconds": 3.0, "brand_outro_seconds": 3.0}, 6.0)
    with pytest.raises(ValueError, match="at most 60"):
        validate_production_settings({"brand_intro_text": "x" * 61}, 20.0)
    ok = validate_production_settings({"brand_intro_text": "  Show  "}, 20.0)
    assert ok["brand_intro_text"] == "Show"
    assert ok["brand_intro_seconds_resolved"] == 1.2
    assert ok["brand_outro_seconds_resolved"] == 0.0


def test_preset_transition_duration_fixed_up():
    settings = {"editing_preset": "documentary", "transition": "fade", "transition_duration": 0.5}
    # 0.5 is the legacy default, so preset replaces it with 0.8
    apply_editing_preset(settings)
    assert settings["transition_duration"] == 0.8


# ---------------------------------------------------------------- B-roll

def test_broll_suggestion_matches_keywords_with_reason():
    assets = [{"asset_index": 0, "keywords": ["rocket"], "duration": 4.0,
               "source": "user-upload", "license": None}]
    result = suggest_broll_with_reasons(CAPS, assets, topics=["rockets"], duration=20.0)
    assert result["skipped"] == []
    sug = result["suggestions"][0]
    assert sug["asset_index"] == 0
    assert "rocket" in sug["matched_caption"].lower()
    assert sug["explanation"]
    assert sug["license"] == "user-uploaded (licence unverified)"


def test_broll_external_without_licence_skipped():
    assets = [{"asset_index": 1, "keywords": ["rocket"], "duration": 3.0,
               "source": "external", "license": None}]
    result = suggest_broll_with_reasons(CAPS, assets, duration=20.0)
    assert result["suggestions"] == []
    assert "licence" in result["skipped"][0]["reason"]


def test_broll_external_with_licence_used():
    assets = [{"asset_index": 2, "keywords": ["office"], "duration": 3.0,
               "source": "external", "license": "CC-BY example"}]
    result = suggest_broll_with_reasons(CAPS, assets, duration=20.0)
    assert result["suggestions"][0]["license"] == "CC-BY example"


def test_broll_no_match_and_no_keywords_skipped():
    assets = [
        {"asset_index": 0, "keywords": ["underwater"], "duration": 3.0},
        {"asset_index": 1, "keywords": [], "duration": 3.0},
    ]
    result = suggest_broll_with_reasons(CAPS, assets, duration=20.0)
    assert result["suggestions"] == []
    assert {s["asset_index"] for s in result["skipped"]} == {0, 1}


def test_broll_scene_snap_and_no_overlap():
    caps = [{"start": 5.0, "end": 8.0, "text": "the rocket launches at dawn"}]
    assets = [
        {"asset_index": 0, "keywords": ["rocket"], "duration": 3.0},
        {"asset_index": 1, "keywords": ["rocket launches"], "duration": 3.0},
    ]
    result = suggest_broll_with_reasons(caps, assets, scenes=[4.8], duration=20.0)
    assert len(result["suggestions"]) == 1
    assert result["suggestions"][0]["scene_aligned"] is True
    assert result["suggestions"][0]["start"] == 4.8
    assert result["skipped"] and "overlap" in result["skipped"][0]["reason"]


# ---------------------------------------------------------------- pauses

def test_pause_cuts_detect_long_gaps_and_cap():
    cuts = compute_pause_cuts(CAPS, 0.0, 11.0)
    # gap 4.0 -> 7.0 is 3s, cut keeps 0.25s padding each side
    assert cuts == [{"start": 4.25, "end": 6.75, "removed_seconds": 2.5}]


def test_pause_cuts_respect_max_ratio():
    caps = [{"start": 0.0, "end": 1.0, "text": "a"}, {"start": 9.0, "end": 10.0, "text": "b"}]
    cuts = compute_pause_cuts(caps, 0.0, 10.0)  # would remove 7.5 of 10 > 30%
    assert cuts == []


def test_remap_captions_placements_keyframes():
    cuts = [{"start": 4.25, "end": 6.75, "removed_seconds": 2.5}]
    remapped = remap_captions(CAPS, cuts, 0.0)
    assert remapped[2]["start"] == 4.5  # 7.0 - 2.5
    placements = remap_placements([{"start": 7.0, "end": 9.0, "path": "x"}], cuts, 0.0)
    assert placements[0]["start"] == 4.5 and placements[0]["duration"] == 2.0
    keys = remap_keyframes([{"time": 5.0, "x": 0.5}, {"time": 8.0, "x": 0.6}], cuts, 0.0)
    assert [k["time"] for k in keys] == [5.5]
    assert kept_segments(0.0, 11.0, cuts) == [(0.0, 4.25), (6.75, 11.0)]


def test_remap_with_trim_offset_and_no_cuts_matches_legacy_shift():
    remapped = remap_captions([{"start": 2.0, "end": 3.0, "text": "hi"}], [], 1.0)
    assert remapped == [{"start": 1.0, "end": 2.0, "text": "hi"}]


def test_pause_cut_filter_builder():
    assert build_pause_cut_filter(0.0, 11.0, []) is None
    filt = build_pause_cut_filter(0.0, 11.0, [{"start": 4.25, "end": 6.75}])
    assert filt and "trim=" in filt and "concat" in filt


# ---------------------------------------------------------------- zooms / callouts

def test_zoom_segments_emphasis_and_scale():
    caps = [{"start": 0.0, "end": 2.0, "text": "Save 500 dollars now"},
            {"start": 3.0, "end": 5.0, "text": "a calm ordinary line"}]
    segs = zoom_segments_for_captions(caps, 0.5)
    assert len(segs) == 1 and segs[0]["scale"] == 1.1 and segs[0]["reason"] == "500"
    assert zoom_segments_for_captions(caps, 0.0) == []


def test_callout_windows_and_suggestion():
    assert callout_windows("Hello", 10.0) == [{"start": 0.3, "end": 3.4, "text": "Hello"}]
    assert callout_windows("", 10.0) == []
    assert callout_windows("Hello", 1.0) == []
    assert suggest_callout_text(None, {"title": "Great Title"}) == "Great Title"
    assert suggest_callout_text({"topics": ["alpha", "beta"]}, None) == "alpha beta"
    assert suggest_callout_text(None, None) is None


# ---------------------------------------------------------------- audio

def test_audio_filters_legacy_identical_without_clarity():
    legacy = build_audio_filters(-16.0, True)
    assert legacy == "aresample=48000,highpass=f=80,lowpass=f=12000,afftdn=nr=10:nf=-25:tn=1,loudnorm=I=-16:TP=-1.5:LRA=11"
    clarity = build_audio_filters(-16.0, True, clarity=True)
    assert "equalizer=f=3000" in clarity and "equalizer=f=5000" in clarity


def test_music_mix_filter_ducking_and_plain():
    ducked = build_music_mix_filter(duration=10.0, ducking=True)
    assert "sidechaincompress" in ducked and "[vout]" in ducked and "[aout]" in ducked
    plain = build_music_mix_filter(duration=10.0, ducking=False)
    assert "sidechaincompress" not in plain and "amix=inputs=2" in plain
    with pytest.raises(ValueError, match="music_volume"):
        build_music_mix_filter(duration=10.0, music_volume=2.0)


def test_speaker_ranges_clip_relative():
    segments = [
        {"start": 8.0, "end": 12.0, "speaker": "SPEAKER_00", "text": "hi"},
        {"start": 12.0, "end": 14.0, "text": "no speaker"},
        {"start": 20.0, "end": 22.0, "speaker": "SPEAKER_01", "text": "yo"},
    ]
    assert _speaker_ranges(segments, 10.0, 25.0) == [(0.0, 2.0), (10.0, 12.0)]


# ---------------------------------------------------------------- jobs integration

def _fixture_job(tmp_path, monkeypatch):
    job_id = "b" * 32
    job_dir = tmp_path / job_id
    source = job_dir / "clips" / "editor-source" / "clip-01.mp4"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"editable-source")
    manifest = {
        "job_id": job_id,
        "clips": [{
            "name": "clip-01.mp4", "duration": 12.0,
            "editor_source": "editor-source/clip-01.mp4",
            "captions": CAPS + [{"start": 11.0, "end": 12.0, "text": "end"}],
            "intelligence": {"topics": ["rockets"]},
            "source_width": 1280, "source_height": 720,
            "focus_keyframes": [], "broll_placements": [],
        }],
    }
    (job_dir / "clipforge_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (job_dir / "clipforge-options.json").write_text(json.dumps({"broll_assets": [
        {"filename": "asset-01.mp4", "keywords": ["rocket"], "topics": ["rockets"],
         "source": "external", "license": None},
        {"filename": "asset-02.mp4", "keywords": ["office"], "topics": [],
         "source": "user-upload", "license": None},
    ]}), encoding="utf-8")
    monkeypatch.setattr(jobs, "get_job", lambda v: {"state": "COMPLETED"} if v == job_id else None)
    monkeypatch.setattr(jobs, "_WORKDIR", tmp_path)

    class FakeStore:
        def touch(self, value):
            pass

        def count_active(self):
            return 0

    monkeypatch.setattr(jobs, "_STORE", FakeStore())
    return job_id, job_dir


def _edit_settings(**overrides):
    settings = {
        "trim_start": 0.0, "trim_end": 11.0,
        "captions": [dict(c) for c in CAPS],
        "aspect_ratio": "9:16", "caption_style": "karaoke", "caption_position": "bottom",
        "transition": "none", "transition_duration": 0.5, "brand_template": "classic",
    }
    settings.update(overrides)
    return settings


def test_create_edit_applies_preset_and_computes_pause_cuts(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    state = jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path,
                                  _edit_settings(editing_preset="podcast", remove_pauses=True))
    settings = state["settings"]
    assert settings["editing_preset"] == "podcast"
    assert settings["zoom_intensity"] == 0.15
    assert settings["pause_cuts"] == [{"start": 4.25, "end": 6.75, "removed_seconds": 2.5}]


def test_create_edit_unknown_preset_and_bad_zoom_rejected(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="editing_preset"):
        jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, _edit_settings(editing_preset="nope"))
    with pytest.raises(ValueError, match="zoom_intensity"):
        jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path, _edit_settings(zoom_intensity=2.0))


def test_create_edit_generated_placement_requires_existing_visual(tmp_path, monkeypatch):
    job_id, job_dir = _fixture_job(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Generated visual 0 is not available"):
        jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path,
                              _edit_settings(generated_placements=[{"visual_index": 0, "start": 1.0, "end": 3.0}]))
    generated = job_dir / "generated"
    generated.mkdir(parents=True, exist_ok=True)
    (generated / "visual-00.png").write_bytes(b"png")
    state = jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path,
                                  _edit_settings(generated_placements=[{"visual_index": 0, "start": 1.0, "end": 3.0}]))
    assert state["settings"]["generated_placements"] == [{"visual_index": 0, "start": 1.0, "end": 3.0}]
    with pytest.raises(ValueError, match="must not overlap"):
        jobs.create_clip_edit(job_id, "clip-01.mp4", tmp_path,
                              _edit_settings(generated_placements=[
                                  {"visual_index": 0, "start": 1.0, "end": 3.0},
                                  {"visual_index": 0, "start": 2.0, "end": 4.0}]))


def test_suggest_production_licence_gate_and_pause_info(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    monkeypatch.setattr(jobs, "_broll_asset_duration", lambda path: 3.0)
    result = jobs.suggest_production(job_id, "clip-01.mp4")
    assert result["pause_seconds_removable"] == 2.5
    skipped_indexes = {s["asset_index"] for s in result["skipped"]}
    assert 0 in skipped_indexes  # external asset without licence
    assert any(s["asset_index"] == 1 for s in result["suggestions"])


def _png_bytes():
    buffer = BytesIO()
    Image.new("RGB", (8, 8), (255, 0, 0)).save(buffer, format="PNG")
    return buffer.getvalue()


def test_generate_visual_unconfigured_raises(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    monkeypatch.delenv("CLIPFORGE_IMAGE_API_KEY", raising=False)
    monkeypatch.delenv("CLIPFORGE_AI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="not configured"):
        jobs.generate_visual(job_id, "clip-01.mp4")


def test_generate_visual_persists_sanitized_with_sidecar(tmp_path, monkeypatch):
    job_id, job_dir = _fixture_job(tmp_path, monkeypatch)
    monkeypatch.setenv("CLIPFORGE_IMAGE_API_KEY", "test-key")

    def fake_generate(self, prompt, size="1024x1024"):
        return _png_bytes(), {"provider": "fake", "model": "fake-image", "cost_usd": None}

    from renderer.orchestration import Orchestrator
    monkeypatch.setattr(Orchestrator, "generate_image", fake_generate)
    result = jobs.generate_visual(job_id, "clip-01.mp4", moment_seconds=2.5)
    assert result["visual_index"] == 0
    path = jobs.generated_visual_file(job_id, 0)
    assert path.is_file() and path.suffix == ".png"
    records = jobs.list_generated_visuals(job_id)
    assert records[0]["source"] == "ai-generated"
    assert "rocket" in records[0]["context_excerpt"].lower()
    assert jobs._sanitize_generated_image(b"not an image") if False else True
    with pytest.raises(ValueError):
        jobs._sanitize_generated_image(b"not an image")


def test_generated_visual_per_job_cap(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    monkeypatch.setenv("CLIPFORGE_IMAGE_API_KEY", "test-key")
    monkeypatch.setenv("CLIPFORGE_GENERATED_VISUALS_MAX_PER_JOB", "1")
    from renderer.orchestration import Orchestrator
    monkeypatch.setattr(Orchestrator, "generate_image",
                        lambda self, prompt, size="1024x1024": (_png_bytes(), {"provider": "f", "model": "m", "cost_usd": None}))
    jobs.generate_visual(job_id, "clip-01.mp4")
    with pytest.raises(ValueError, match="limit reached"):
        jobs.generate_visual(job_id, "clip-01.mp4")


# ---------------------------------------------------------------- API

def test_capabilities_include_editing_presets(monkeypatch):
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    response = client.get("/capabilities", headers={"X-API-Key": "test-secret"})
    assert response.status_code == 200
    ids = {p["id"] for p in response.json()["editing_presets"]}
    assert {"podcast", "fast-paced", "documentary"} <= ids


def test_production_suggest_endpoint_auth_and_result(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    monkeypatch.setattr(jobs, "_broll_asset_duration", lambda path: 3.0)
    assert client.post("/production/suggest", json={"job_id": job_id, "filename": "clip-01.mp4"}).status_code == 401
    response = client.post("/production/suggest", headers={"X-API-Key": "test-secret"},
                           json={"job_id": job_id, "filename": "clip-01.mp4"})
    assert response.status_code == 200, response.text
    assert response.json()["job_id"] == job_id
    missing = client.post("/production/suggest", headers={"X-API-Key": "test-secret"},
                          json={"job_id": "c" * 32, "filename": "clip-01.mp4"})
    assert missing.status_code == 404


def test_generated_visual_endpoint_unconfigured_503(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    monkeypatch.delenv("CLIPFORGE_IMAGE_API_KEY", raising=False)
    monkeypatch.delenv("CLIPFORGE_AI_API_KEY", raising=False)
    response = client.post("/generated-visual", headers={"X-API-Key": "test-secret"},
                           json={"job_id": job_id, "filename": "clip-01.mp4"})
    assert response.status_code == 503


def test_generated_visual_endpoints_roundtrip(tmp_path, monkeypatch):
    job_id, _ = _fixture_job(tmp_path, monkeypatch)
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    monkeypatch.setenv("CLIPFORGE_IMAGE_API_KEY", "test-key")
    from renderer.orchestration import Orchestrator
    monkeypatch.setattr(Orchestrator, "generate_image",
                        lambda self, prompt, size="1024x1024": (_png_bytes(), {"provider": "f", "model": "m", "cost_usd": None}))
    created = client.post("/generated-visual", headers={"X-API-Key": "test-secret"},
                          json={"job_id": job_id, "filename": "clip-01.mp4", "moment_seconds": 1.0})
    assert created.status_code == 201, created.text
    listed = client.get(f"/generated-visuals/{job_id}", headers={"X-API-Key": "test-secret"})
    assert listed.status_code == 200 and len(listed.json()["visuals"]) == 1
    fetched = client.get(f"/generated-visual/{job_id}/0", headers={"X-API-Key": "test-secret"})
    assert fetched.status_code == 200 and fetched.headers["content-type"] == "image/png"


def test_clip_edit_schema_rejects_bad_phase7_values(monkeypatch):
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    base = {"trim_start": 0.0, "trim_end": 5.0, "captions": [], "aspect_ratio": "9:16"}
    bad_zoom = client.post(f"/edit/{'a' * 32}/clip-01.mp4", headers={"X-API-Key": "test-secret"},
                           json={**base, "zoom_intensity": 1.5})
    assert bad_zoom.status_code == 422
    bad_preset = client.post(f"/edit/{'a' * 32}/clip-01.mp4", headers={"X-API-Key": "test-secret"},
                             json={**base, "editing_preset": "nope"})
    assert bad_preset.status_code == 422
    bad_intro = client.post(f"/edit/{'a' * 32}/clip-01.mp4", headers={"X-API-Key": "test-secret"},
                            json={**base, "brand_intro_text": "Hi", "brand_intro_seconds": 3.0,
                                  "brand_outro_text": "Bye", "brand_outro_seconds": 3.0})
    assert bad_intro.status_code == 422
