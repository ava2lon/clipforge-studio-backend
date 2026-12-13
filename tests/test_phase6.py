"""Phase 6 advanced-AI-intelligence tests (deterministic, no media/models)."""
import json

import pytest
from fastapi.testclient import TestClient

from api import app
from renderer.highlights import parse_prompt, rank_candidates
from renderer.intelligence import attach_visual_intelligence, build_clip_intelligence, classify_storytelling
from renderer.metadata_gen import generate_local_metadata, validate_generated_metadata
from renderer.orchestration import Orchestrator

client = TestClient(app)


def timeline(sentences, start=0.0, step=3.0, length=2.5, speakers=None, words=False):
    segments = []
    for i, text in enumerate(sentences):
        seg = {"start": start + i * step, "end": start + i * step + length, "text": text}
        if speakers:
            seg["speaker"] = speakers[i % len(speakers)]
        if words:
            span = length / max(1, len(text.split()))
            seg["words"] = [
                {"start": seg["start"] + j * span, "end": seg["start"] + (j + 1) * span, "text": token}
                for j, token in enumerate(text.split())
            ]
        segments.append(seg)
    return segments


EDU = [
    "How does compound interest actually work for beginners everywhere?",
    "First you save a small amount because the balance grows every year steadily.",
    "For example a weekly deposit became thousands within five years of practice.",
    "The reason is simple: interest earns interest on previous interest earned.",
    "Step one is to track every number so the evidence is clear to you.",
    "This lesson explains the concept with data from a careful study report.",
    "Finally the results show why patience beats guessing in every example here.",
    "So remember this rule and understand each step before you invest money.",
]

HOOKY = [
    "Stop scrolling and watch this shocking truth about daily habits today?",
    "Nobody tells you the secret mistake that wastes your mornings every day.",
    "Imagine waking up with energy because one small change transformed everything.",
    "Listen carefully: the warning is simple and the answer surprises everyone here.",
    "Why do successful people never skip this tiny routine in the morning?",
    "The biggest mistake is trying everything at once without a clear plan.",
    "Here is the truth about focus that the experts rarely explain to beginners.",
    "Finally remember this lesson and start tomorrow with one clear step.",
]


def test_intelligence_block_aligns_to_clip_timestamps():
    clips = rank_candidates(timeline(EDU, words=True), [3.0], 30.0, aspect_ratio="9:16")
    assert clips
    clip = clips[0]
    assert 0.0 <= clip["start"] < clip["end"] <= 30.0
    intel = clip["intelligence"]
    assert intel["narrative"]["type"] in {"hook", "advice", "educational", "story", "question_answer",
                                          "revelation", "humour", "controversy", "conclusion", "general"}
    assert intel["topics"]
    assert set(intel["audience_scores"]) == {"entrepreneurs", "business_professionals", "students",
                                             "creators", "technology", "entertainment"}
    assert intel["platform_suitability"]["aspect_ratio"] == "9:16"
    # word timestamps present, no scenes beyond the one boundary, no speakers
    assert "word_timestamps" not in intel["missing_signals"]
    assert "speaker_diarization" in intel["missing_signals"]
    assert clip["confidence"] == intel["confidence"]
    assert 0.0 <= clip["confidence"] <= 1.0


def test_speaker_and_scene_relationship_reported():
    segments = timeline(EDU, speakers=["SPEAKER_00", "SPEAKER_01"], words=True)
    clips = rank_candidates(segments, [6.0, 15.0], 30.0)
    assert clips
    intel = clips[0]["intelligence"]
    assert intel["speakers"]["diarization_available"] is True
    assert intel["speakers"]["labels"]
    assert "speaker_diarization" not in intel["missing_signals"]
    assert "scene_boundaries" not in intel["missing_signals"]


def test_visual_intelligence_attaches_only_with_samples():
    clip = {"start": 0.0, "end": 10.0,
            "intelligence": {"confidence": 0.4, "missing_signals": ["visual_analysis"], "visual": {"available": False}}}
    attach_visual_intelligence(clip, [])
    assert clip["intelligence"]["visual"]["available"] is False
    assert "visual_analysis" in clip["intelligence"]["missing_signals"]
    attach_visual_intelligence(clip, [
        {"t": 1.0, "face_present": True, "activity": 0.2},
        {"t": 5.0, "face_present": False, "activity": 0.4},
        {"t": 50.0, "face_present": True, "activity": 0.9},
    ])
    visual = clip["intelligence"]["visual"]
    assert visual["available"] is True
    assert visual["face_presence_ratio"] == 0.5
    assert visual["samples"] == 2
    assert "visual_analysis" not in clip["intelligence"]["missing_signals"]
    assert clip["intelligence"]["confidence"] == pytest.approx(0.6)


def test_narrative_completeness_flags_weak_boundaries():
    factors = {"hook_strength": 0.1, "information_value": 0.2, "context_completeness": 0.2,
               "standalone_context": 0.1, "ending_strength": 0.1, "emotional_intensity": 0.1}
    info = classify_storytelling("And then it happened somehow.", factors,
                                 "And then it happened somehow.", "And then it happened somehow.", 4.0)
    assert "starts_with_weak_opener" in info["completeness_issues"]
    assert "insufficient_context_words" in info["completeness_issues"]
    assert "long_internal_silence" in info["completeness_issues"]
    strong = build_clip_intelligence(
        text=" ".join(EDU[:3]), factors={**factors, "context_completeness": 0.9,
                                         "standalone_context": 0.8, "ending_strength": 0.9},
        first_text=EDU[0], last_text=EDU[2], longest_gap=0.5,
        has_word_timestamps=True, has_speakers=False, has_speaker_changes=False,
        has_scenes=True, speaker_labels=[], speaker_change_count=0,
        aspect_ratio=None, duration=8.0)
    assert strong["narrative"]["completeness_score"] > info["completeness_score"]
    assert strong["platform_suitability"] is None


def test_audience_adjustment_does_not_change_phase1_score_and_is_deterministic():
    segments = timeline(EDU + HOOKY)
    legacy = rank_candidates(segments, [], 60.0)
    students = rank_candidates(segments, [], 60.0, audience="students")
    students_again = rank_candidates(segments, [], 60.0, audience="students")
    key = lambda clips: [(c["start"], c["end"], c["score"]) for c in clips]
    assert key(students) == key(students_again)
    legacy_scores = {(c["start"], c["end"]): c["score"] for c in legacy}
    for clip in students:
        assert clip["score"] == legacy_scores.get((clip["start"], clip["end"]), clip["score"])
        assert isinstance(clip["audience_adjustment"], float)
    assert all(c["audience_adjustment"] == 0.0 for c in legacy)
    assert rank_candidates(segments, [], 60.0, audience="aliens") == []


def test_new_prompt_intents_and_synonym_expansion():
    edu_query = parse_prompt("Find educational explanations for students")
    assert "educational" in edu_query.intents
    clips = rank_candidates(timeline(EDU), [], 30.0, prompt="Find educational explanations")
    assert clips and all("educational" in c["prompt_intents"] for c in clips)

    hook_query = parse_prompt("Find the strongest opening hooks")
    assert "hooks" in hook_query.intents
    clips = rank_candidates(timeline(HOOKY), [], 30.0, prompt="Find the strongest opening hooks")
    assert clips and all("hooks" in c["prompt_intents"] for c in clips)

    revelation = [s.replace("truth", "revelation").replace("surprises", "surprising") for s in EDU]
    clips = rank_candidates(timeline(revelation), [], 30.0, prompt="Find surprising revelations")
    assert clips and all("revelation" in c["prompt_intents"] for c in clips)

    clips = rank_candidates(timeline(EDU), [], 30.0, prompt="Find questions and answers")
    assert clips and all("questions" in c["prompt_intents"] for c in clips)

    kids = [
        "The children quickly learned the rhythm and played together beautifully today.",
        "Every child joined in singing while the teacher smiled at the class.",
        "Children laughed and danced through the whole joyful music lesson together.",
        "One youngster found a shining drum and started tapping it with delight.",
        "The babies waved their tiny hands as the joyful song played on.",
        "Children clapped along while the baby bounced happily in her arms.",
        "Each child took a turn drumming while friends cheered them on loudly.",
        "The younger children sang together until the joyful lesson ended warmly.",
    ]
    query = parse_prompt("Find moments about kids")
    assert query.synonym_expansions
    clips = rank_candidates(timeline(kids), [], 30.0, prompt="Find moments about kids")
    assert clips
    assert any(c["prompt_synonyms_matched"] for c in clips)


def test_person_identification_prompt_is_labelled_unsupported_not_guessed():
    query = parse_prompt("Find the person speaking about jazz")
    assert query.unsupported_requests
    clips = rank_candidates(timeline(EDU), [], 30.0, prompt="Find the person speaking about interest")
    # topic term explained the match; the unsupported notice rides along
    for clip in clips:
        assert clip["prompt_unsupported_requests"]


def test_generated_metadata_is_traceable_and_validated():
    transcript = " ".join(EDU)
    metadata = generate_local_metadata(transcript, duration=25.0, aspect_ratio="9:16", tone="informative")
    assert metadata["title"]
    assert validate_generated_metadata(metadata, transcript)["valid"]
    assert metadata["platform_copy"]
    fabricated = dict(metadata, title="Quantum blockchain dolphins conquered Mars yesterday completely")
    result = validate_generated_metadata(fabricated, transcript)
    assert not result["valid"]
    assert any("not present in the transcript" in e for e in result["errors"])


def test_orchestrator_fallback_cache_and_ledger(monkeypatch):
    monkeypatch.setenv("CLIPFORGE_AI_API_KEY", "test-key-not-real")
    orchestrator = Orchestrator(sleep=lambda _seconds: None)
    def boom(*_args, **_kwargs):
        raise RuntimeError("provider unavailable in test")
    monkeypatch.setattr(orchestrator, "_http_complete_json", boom)
    transcript = " ".join(EDU)
    first = orchestrator.generate_metadata(transcript, duration=25.0)
    assert first["generation"]["provider"] == "local-extractive"
    second = orchestrator.generate_metadata(transcript, duration=25.0)
    assert second == first
    summary = orchestrator.ledger_summary()
    assert summary["fallbacks"] >= 1
    assert summary["cache_hits"] >= 1
    assert summary["cost_usd_total"] is None  # no pricing configured: never invented
    assert all(r["latency_ms"] >= 0 for r in summary["records"])


def test_orchestrator_http_output_failing_fidelity_falls_back(monkeypatch):
    monkeypatch.setenv("CLIPFORGE_AI_API_KEY", "test-key-not-real")
    orchestrator = Orchestrator(sleep=lambda _seconds: None)
    monkeypatch.setattr(orchestrator, "_http_complete_json",
                        lambda *_a, **_k: ({"title": "Zorblax quixotic nebula fractured moonlight banquet"}, {}))
    result = orchestrator.generate_metadata(" ".join(EDU), duration=25.0)
    assert result["generation"]["provider"] == "local-extractive"
    assert "Zorblax" not in result["title"]


def test_metadata_regenerate_endpoint_auth_validation_and_overrides(monkeypatch, tmp_path):
    import renderer.jobs as jobs

    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    monkeypatch.setattr(jobs, "_WORKDIR", tmp_path)
    job_id = "a" * 32
    job_dir = tmp_path / job_id
    job_dir.mkdir()
    manifest = {
        "job_id": job_id,
        "analysis": {"aspect_ratio": "9:16"},
        "clips": [{
            "name": "clip-01.mp4", "start": 0.0, "end": 25.0, "duration": 25.0,
            "score": 80.0, "transcript": " ".join(EDU),
            "render": {"aspect_ratio": "9:16"},
            "intelligence": {"narrative": {"type": "educational"},
                             "audience_scores": {"students": 0.9}},
        }],
    }
    (job_dir / "clipforge_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    headers = {"X-API-Key": "test-secret"}

    assert client.post("/metadata/regenerate", json={"job_id": job_id, "filename": "clip-01.mp4"}).status_code == 401

    response = client.post("/metadata/regenerate", headers=headers,
                           json={"job_id": job_id, "filename": "clip-01.mp4"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["metadata"]["title"]
    assert body["validation"]["valid"]
    assert body["model_usage"]["calls"] >= 1

    # User override traced to the transcript is applied and labelled.
    response = client.post("/metadata/regenerate", headers=headers, json={
        "job_id": job_id, "filename": "clip-01.mp4",
        "title_override": "How does compound interest actually work",
    })
    assert response.status_code == 200, response.text
    assert response.json()["metadata"]["title"] == "How does compound interest actually work"
    assert response.json()["metadata"]["generation"]["user_overrides"] == ["title"]

    # Fabricated override is rejected, unknown clip is 404, bad preset is 422.
    response = client.post("/metadata/regenerate", headers=headers, json={
        "job_id": job_id, "filename": "clip-01.mp4",
        "title_override": "Zorblax quixotic nebula fractured moonlight banquet",
    })
    assert response.status_code == 422
    response = client.post("/metadata/regenerate", headers=headers,
                           json={"job_id": job_id, "filename": "clip-09.mp4"})
    assert response.status_code == 404
    response = client.post("/metadata/regenerate", headers=headers, json={
        "job_id": job_id, "filename": "clip-01.mp4", "preset_id": "no-such-preset",
    })
    assert response.status_code == 422


def test_capabilities_advertise_ai_providers_and_audiences(monkeypatch):
    monkeypatch.delenv("CLIPFORGE_AI_API_KEY", raising=False)
    body = client.get("/capabilities").json()
    assert body["ai"]["http_configured"] is False
    assert "local-extractive" in body["ai"]["local_provider"]
    assert body["audiences"]


def test_clip_request_accepts_audience_and_tone_and_rejects_unknown(monkeypatch):
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    captured = {}
    def fake_create_job(url, workdir, *args, **kwargs):
        captured.update(kwargs)
        return "b" * 32
    monkeypatch.setattr("api.create_job", fake_create_job)
    response = client.post(
        "/clips", headers={"X-API-Key": "test-secret"},
        json={"media": "https://youtube.com/shorts/_az0sT5IYaE?si=RGARmBuPzvmIVrz3",
              "audience": "students", "tone": "informative"})
    assert response.status_code == 202, response.text
    assert captured.get("audience") == "students"
    assert captured.get("tone") == "informative"

    response = client.post(
        "/clips", headers={"X-API-Key": "test-secret"},
        json={"media": "https://youtube.com/shorts/_az0sT5IYaE?si=RGARmBuPzvmIVrz3",
              "audience": "aliens"})
    assert response.status_code == 422
