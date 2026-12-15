"""Phase 15 localization: registry, translation layer, TTS gating, agent/API validation."""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from renderer import localization as loc
from renderer.orchestration import Orchestrator, TranslationUnavailable


def test_language_normalization_aliases_and_regions():
    assert loc.normalize_language_code("en-US") == "en"
    assert loc.normalize_language_code("EN_gb") == "en"
    assert loc.normalize_language_code("English") == "en"
    assert loc.normalize_language_code("arabic") == "ar"
    assert loc.normalize_language_code("pt-BR") == "pt"
    assert loc.normalize_language_code("zh-Hans") == "zh"
    assert loc.normalize_language_code("klingon") is None
    assert loc.normalize_language_code("auto") is None
    assert loc.normalize_language_code(None) is None
    assert loc.normalize_language_code(42) is None


def test_registry_rtl_and_voices():
    langs = loc.list_languages()
    assert len(langs) >= 20
    by_code = {lang["code"]: lang for lang in langs}
    assert by_code["ar"]["rtl"] is True and by_code["fa"]["rtl"] is True
    assert by_code["he"]["rtl"] is True and by_code["ur"]["rtl"] is True
    assert by_code["en"]["rtl"] is False
    assert by_code["en"]["alignment"] == "verified"
    assert by_code["es"]["alignment"] == "best_effort"
    assert all(lang["tts_voice"] for lang in langs)
    assert loc.is_rtl("ar-EG") is True and loc.is_rtl("de") is False


def test_validation_bounds():
    assert loc.validate_transcription_language(None) is None
    assert loc.validate_transcription_language("auto") is None
    assert loc.validate_transcription_language("es-ES") == "es"
    with pytest.raises(ValueError):
        loc.validate_transcription_language("xx")
    assert loc.validate_target_languages(["es", "ES-es", "fr"]) == ["es", "fr"]
    assert loc.validate_target_languages(None) == []
    with pytest.raises(ValueError):
        loc.validate_target_languages(["es", "fr", "de", "it"])
    with pytest.raises(ValueError):
        loc.validate_target_languages("es")


def test_caption_wrap_and_sanitize():
    assert loc.wrap_caption_text("hello world this is a long line", 11) == [
        "hello world", "this is a", "long line"]
    assert loc.wrap_caption_text("日本語テストです", 4, language="ja") == ["日本語テ", "ストです"]
    assert loc.wrap_caption_text("") == []
    assert loc.sanitize_caption_text("a\x00b   c\n") == "a b c"
    assert len(loc.sanitize_caption_text("x" * 500)) == 300
    # RTL text preserved in logical order
    assert loc.wrap_caption_text("مرحبا بالعالم هذا اختبار", 10, language="ar")


def test_translation_unavailable_without_provider(monkeypatch):
    monkeypatch.delenv("CLIPFORGE_AI_API_KEY", raising=False)
    orchestrator = Orchestrator()
    with pytest.raises(TranslationUnavailable):
        orchestrator.translate_texts(["hello"], source_language="en", target_language="es")
    assert orchestrator.ledger[-1].task == "translation"


def test_translation_fake_provider_cache_and_validation(monkeypatch):
    monkeypatch.setenv("CLIPFORGE_AI_API_KEY", "test-key")
    orchestrator = Orchestrator()
    calls = {"n": 0}

    def fake(task, payload, system=None):
        calls["n"] += 1
        assert task == "translation"
        return {"translations": ["hola", "mundo"]}, {"prompt_tokens": 10, "completion_tokens": 4}

    orchestrator._http_complete_json = fake  # type: ignore[method-assign]
    result = orchestrator.translate_texts(["hello", "world"], source_language="en", target_language="es")
    assert result["translations"] == ["hola", "mundo"] and result["provider"] == "http"
    again = orchestrator.translate_texts(["hello", "world"], source_language="en", target_language="es")
    assert calls["n"] == 1  # cache hit, no second provider call

    def bad(task, payload, system=None):
        return {"translations": ["only"]}, {}

    orchestrator._http_complete_json = bad  # type: ignore[method-assign]
    with pytest.raises(TranslationUnavailable):
        orchestrator.translate_texts(["a", "b"], source_language="en", target_language="fr")


def test_tts_voice_gating_and_unavailable_path(monkeypatch):
    assert loc.resolve_tts_voice("es") == "es-ES-AlvaroNeural"
    assert loc.resolve_tts_voice("es", "es-es-alvaroneural") == "es-ES-AlvaroNeural"
    with pytest.raises(ValueError):
        loc.resolve_tts_voice("es", "en-US-ChristopherNeural")  # wrong-language voice
    with pytest.raises(ValueError):
        loc.resolve_tts_voice("es", "arbitrary-evil-voice")
    with pytest.raises(ValueError):
        loc.resolve_tts_voice("xx")
    if not loc.tts_available():
        with pytest.raises(loc.TtsUnavailable):
            loc.synthesize_speech("hello", "en")


def test_capabilities_shape():
    caps = loc.localization_capabilities()
    assert caps["translation"]["status"] in {"available", "unavailable"}
    assert caps["tts"]["voice_cloning"] is False
    assert caps["dubbing_render"] == loc.tts_available()
    assert any(lang["code"] == "ar" and lang["rtl"] for lang in caps["languages"])


def test_api_request_validation():
    pytest.importorskip("api")
    import api

    req = api.ClipRequest(media="https://example.com/v.mp4", transcription_language="es-ES",
                          target_languages=["ar", "fr"])
    assert req.transcription_language == "es" and req.target_languages == ["ar", "fr"]
    with pytest.raises(Exception):
        api.ClipRequest(media="https://example.com/v.mp4", transcription_language="xx")
    with pytest.raises(Exception):
        api.ClipRequest(media="https://example.com/v.mp4", target_languages=["es", "fr", "de", "it"])

    caption = api.CaptionEdit(start=0, end=1, text="x" * 250)  # relaxed 100 -> 300
    assert len(caption.text) == 250

    edit = api.ClipEditRequest(trim_start=0, trim_end=10, captions=[{"start": 0, "end": 1, "text": "hi"}],
                               aspect_ratio="9:16", caption_style="karaoke", caption_position="bottom",
                               transition="none", transition_duration=0.5,
                               brand_template="classic", brand_primary_color="#080b12",
                               brand_accent_color="#FDE047", brand_font_family="Arial",
                               subtitle_language="ar-EG", dubbing_enabled=True, dubbing_language="ar")
    assert edit.subtitle_language == "ar" and edit.dubbing_language == "ar"
    with pytest.raises(Exception):
        api.ClipEditRequest(trim_start=0, trim_end=10, captions=[{"start": 0, "end": 1, "text": "hi"}],
                            aspect_ratio="9:16", caption_style="karaoke", caption_position="bottom",
                            transition="none", transition_duration=0.5,
                            brand_template="classic", brand_primary_color="#080b12",
                            brand_accent_color="#FDE047", brand_font_family="Arial",
                            dubbing_enabled=True)  # no language for dubbing
    with pytest.raises(Exception):
        api.TranslateRequest(texts=["hi"], source_language="en", target_language="xx")
    with pytest.raises(Exception):
        api.TtsRequest(text="hi", language="en", voice="not-a-voice")


def test_agent_config_and_memory_localization():
    from renderer.agent import AgentError, validate_memory_preferences, validate_workflow_config

    config = validate_workflow_config({
        "source": {"type": "media_url", "url": "https://example.com/v.mp4"},
        "transcription_language": "es-ES", "target_languages": ["ar", "fr"], "dubbing": True,
        "approval_policy": "manual",
    })
    assert config["transcription_language"] == "es"
    assert config["target_languages"] == ["ar", "fr"]
    assert config["dubbing"] is True
    assert config["approval_policy"] == "manual"  # approval gates unchanged
    with pytest.raises(AgentError):
        validate_workflow_config({
            "source": {"type": "media_url", "url": "https://example.com/v.mp4"},
            "target_languages": ["xx"]})
    prefs = validate_memory_preferences({"target_languages": ["EN-us"], "dubbing": True})
    assert prefs["target_languages"] == ["en"] and prefs["dubbing"] is True


def test_agent_edit_settings_use_localized_track():
    from renderer.agent import _edit_settings

    workflow = {"config": {
        "aspect_ratio": "9:16", "caption_style": "karaoke", "caption_position": "bottom",
        "brand": {"template": "classic", "primary_color": "#080b12", "accent_color": "#FDE047",
                  "font_family": "Arial"},
        "target_languages": ["ar"], "dubbing": True,
    }}
    clip = {"duration": 10, "captions": [{"start": 0, "end": 2, "text": "hello"}],
            "localized": {"ar": {"captions": [{"start": 0, "end": 2, "text": "مرحبا"}]}}}
    settings = _edit_settings(workflow, {}, clip)
    assert settings["captions"][0]["text"] == "مرحبا"
    assert settings["subtitle_language"] == "ar"
    assert settings["dubbing_enabled"] is True and settings["dubbing_language"] == "ar"


def test_transcribe_passes_language_and_preserves_confidence(monkeypatch):
    """WhisperX is replaced by a fake module: language kwarg + confidence flow."""
    import types

    from renderer import pipeline

    seen = {}

    class FakeModel:
        def transcribe(self, audio, batch_size=4, language=None):
            seen["language"] = language
            return {"language": language or "es", "segments": [
                {"start": 0.0, "end": 1.5, "text": " hola mundo ", "score": -0.21,
                 "words": [{"start": 0.0, "end": 0.5, "word": "hola"}]}]}

    fake = types.ModuleType("whisperx")
    fake.load_model = lambda *a, **k: FakeModel()
    fake.load_audio = lambda path: []
    fake.load_align_model = lambda **k: (_ for _ in ()).throw(RuntimeError("no align"))
    monkeypatch.setitem(sys.modules, "whisperx", fake)
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=types.SimpleNamespace(is_available=lambda: False)))

    segments, meta = pipeline._transcribe(pipeline.Path("dummy.mp4"), "es")
    assert seen["language"] == "es"
    assert meta["requested_language"] == "es" and meta["detected_language"] == "es"
    assert meta["alignment"] == "unavailable"
    assert segments[0]["confidence"] == pytest.approx(-0.21)
