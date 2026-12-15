"""Phase 15: multilingual registry, caption helpers, and optional TTS.

Provider-independent capability registry. Translation itself lives in the
model orchestrator (LLM-backed when CLIPFORGE_AI_API_KEY is configured);
this module never fabricates translations. Speech synthesis uses optional
``edge_tts`` (Microsoft Edge stock voices) — voice cloning is deliberately
not offered: stock voices only, so consent rules are satisfied by absence.
"""
from __future__ import annotations

import asyncio
import os
import re
import tempfile
from pathlib import Path
from typing import Any

# code, english name, native name, direction, default Edge stock voice
_LANGUAGES: list[dict[str, str]] = [
    {"code": "en", "name": "English", "native_name": "English", "direction": "ltr", "tts_voice": "en-US-ChristopherNeural"},
    {"code": "es", "name": "Spanish", "native_name": "Español", "direction": "ltr", "tts_voice": "es-ES-AlvaroNeural"},
    {"code": "fr", "name": "French", "native_name": "Français", "direction": "ltr", "tts_voice": "fr-FR-HenriNeural"},
    {"code": "de", "name": "German", "native_name": "Deutsch", "direction": "ltr", "tts_voice": "de-DE-ConradNeural"},
    {"code": "it", "name": "Italian", "native_name": "Italiano", "direction": "ltr", "tts_voice": "it-IT-DiegoNeural"},
    {"code": "pt", "name": "Portuguese", "native_name": "Português", "direction": "ltr", "tts_voice": "pt-BR-AntonioNeural"},
    {"code": "nl", "name": "Dutch", "native_name": "Nederlands", "direction": "ltr", "tts_voice": "nl-NL-MaartenNeural"},
    {"code": "sv", "name": "Swedish", "native_name": "Svenska", "direction": "ltr", "tts_voice": "sv-SE-MattiasNeural"},
    {"code": "pl", "name": "Polish", "native_name": "Polski", "direction": "ltr", "tts_voice": "pl-PL-MarekNeural"},
    {"code": "uk", "name": "Ukrainian", "native_name": "Українська", "direction": "ltr", "tts_voice": "uk-UA-OstapNeural"},
    {"code": "ru", "name": "Russian", "native_name": "Русский", "direction": "ltr", "tts_voice": "ru-RU-DmitryNeural"},
    {"code": "tr", "name": "Turkish", "native_name": "Türkçe", "direction": "ltr", "tts_voice": "tr-TR-EmreNeural"},
    {"code": "ar", "name": "Arabic", "native_name": "العربية", "direction": "rtl", "tts_voice": "ar-EG-SalmaNeural"},
    {"code": "fa", "name": "Persian", "native_name": "فارسی", "direction": "rtl", "tts_voice": "fa-IR-FaridNeural"},
    {"code": "he", "name": "Hebrew", "native_name": "עברית", "direction": "rtl", "tts_voice": "he-IL-AvriNeural"},
    {"code": "ur", "name": "Urdu", "native_name": "اردو", "direction": "rtl", "tts_voice": "ur-PK-AsadNeural"},
    {"code": "hi", "name": "Hindi", "native_name": "हिन्दी", "direction": "ltr", "tts_voice": "hi-IN-MadhurNeural"},
    {"code": "id", "name": "Indonesian", "native_name": "Bahasa Indonesia", "direction": "ltr", "tts_voice": "id-ID-ArdianNeural"},
    {"code": "vi", "name": "Vietnamese", "native_name": "Tiếng Việt", "direction": "ltr", "tts_voice": "vi-VN-NamMinhNeural"},
    {"code": "th", "name": "Thai", "native_name": "ไทย", "direction": "ltr", "tts_voice": "th-TH-NiwatNeural"},
    {"code": "ja", "name": "Japanese", "native_name": "日本語", "direction": "ltr", "tts_voice": "ja-JP-KeitaNeural"},
    {"code": "ko", "name": "Korean", "native_name": "한국어", "direction": "ltr", "tts_voice": "ko-KR-InJoonNeural"},
    {"code": "zh", "name": "Chinese", "native_name": "中文", "direction": "ltr", "tts_voice": "zh-CN-YunxiNeural"},
]

# English-name / native-name / common-alias lookup (lower-cased keys).
_ALIASES: dict[str, str] = {}


def _build_aliases() -> None:
    extra = {
        "english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it",
        "portuguese": "pt", "dutch": "nl", "swedish": "sv", "polish": "pl", "ukrainian": "uk",
        "russian": "ru", "turkish": "tr", "arabic": "ar", "persian": "fa", "farsi": "fa",
        "hebrew": "he", "urdu": "ur", "hindi": "hi", "indonesian": "id", "vietnamese": "vi",
        "thai": "th", "japanese": "ja", "korean": "ko", "chinese": "zh", "mandarin": "zh",
    }
    for lang in _LANGUAGES:
        _ALIASES[lang["code"]] = lang["code"]
        _ALIASES[lang["name"].lower()] = lang["code"]
        _ALIASES[lang["native_name"].lower()] = lang["code"]
    _ALIASES.update(extra)


_build_aliases()

_CJK = {"ja", "ko", "zh", "th"}
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class TtsUnavailable(RuntimeError):
    """Raised when no TTS package is installed or synthesis fails."""


def list_languages() -> list[dict[str, Any]]:
    return [
        {
            "code": lang["code"],
            "name": lang["name"],
            "native_name": lang["native_name"],
            "direction": lang["direction"],
            "rtl": lang["direction"] == "rtl",
            "tts_voice": lang["tts_voice"],
            # Forced-alignment coverage varies by language in WhisperX;
            # English is the verified set, others are best-effort.
            "alignment": "verified" if lang["code"] == "en" else "best_effort",
        }
        for lang in _LANGUAGES
    ]


def normalize_language_code(value: Any) -> str | None:
    """Canonicalise inputs like ``en-US``, ``English`` or ``AR`` to a registry code."""
    if not isinstance(value, str):
        return None
    raw = value.strip().lower()
    if not raw or raw == "auto":
        return None
    if raw in _ALIASES:
        return _ALIASES[raw]
    primary = re.split(r"[-_]", raw, maxsplit=1)[0].strip()
    return _ALIASES.get(primary)


def validate_transcription_language(value: Any) -> str | None:
    """None/``auto`` -> auto-detect (None); anything else must be a known code."""
    if value is None:
        return None
    if isinstance(value, str) and value.strip().lower() in ("", "auto"):
        return None
    code = normalize_language_code(value)
    if code is None:
        raise ValueError(f"Unsupported transcription language: {value!r}")
    return code


def validate_target_languages(value: Any, *, max_languages: int = 3) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError("target_languages must be a list of language codes")
    result: list[str] = []
    for item in value:
        code = normalize_language_code(item)
        if code is None:
            raise ValueError(f"Unsupported target language: {item!r}")
        if code not in result:
            result.append(code)
    if len(result) > max_languages:
        raise ValueError(f"target_languages supports at most {max_languages} languages")
    return result


def language_info(code: str | None) -> dict[str, Any] | None:
    if not code:
        return None
    canonical = normalize_language_code(code)
    for lang in list_languages():
        if lang["code"] == canonical:
            return lang
    return None


def is_rtl(code: str | None) -> bool:
    info = language_info(code)
    return bool(info and info["rtl"])


def tts_available() -> bool:
    try:
        import edge_tts  # noqa: F401
        return True
    except Exception:
        return False


def resolve_tts_voice(language: str, voice: str | None = None) -> str:
    """Registry-gated voice resolution: arbitrary voices are rejected."""
    info = language_info(language)
    if info is None:
        raise ValueError(f"Unsupported TTS language: {language!r}")
    if voice:
        candidate = voice.strip()
        # Only the registry voice for this language is accepted (stock
        # voices for other languages are equally rejected).
        if candidate.lower() == info["tts_voice"].lower():
            return info["tts_voice"]
        raise ValueError(f"Voice {voice!r} is not an available stock voice for language {info['code']}")
    return info["tts_voice"]


def synthesize_speech(text: str, language: str, voice: str | None = None) -> bytes:
    """Synthesize one utterance with edge_tts stock voices. Raises TtsUnavailable."""
    resolved = resolve_tts_voice(language, voice)
    try:
        import edge_tts
    except Exception as exc:
        raise TtsUnavailable("Text-to-speech package (edge_tts) is not installed on the server") from exc
    clean = sanitize_caption_text(text, max_chars=1000)
    if not clean:
        raise ValueError("TTS text must not be empty")
    fd, name = tempfile.mkstemp(suffix=".mp3", prefix="clipforge-tts-")
    os.close(fd)
    path = Path(name)
    try:
        async def _run() -> None:
            communicate = edge_tts.Communicate(clean, resolved)
            await communicate.save(str(path))

        asyncio.run(_run())
        if not path.is_file() or path.stat().st_size == 0:
            raise TtsUnavailable("TTS provider returned no audio")
        return path.read_bytes()
    except TtsUnavailable:
        raise
    except Exception as exc:
        raise TtsUnavailable(f"Speech synthesis failed: {exc}") from exc
    finally:
        path.unlink(missing_ok=True)


def sanitize_caption_text(text: Any, *, max_chars: int = 300) -> str:
    value = _CONTROL_RE.sub(" ", str(text or ""))
    value = re.sub(r"\s+", " ", value).strip()
    return value[:max_chars]


def wrap_caption_text(text: str, max_chars: int = 42, *, language: str | None = None) -> list[str]:
    """Word-wrap for Latin-style scripts; character-wrap fallback for CJK/Thai.

    RTL text is preserved in logical order (rendering applies bidi shaping).
    """
    clean = sanitize_caption_text(text, max_chars=2000)
    if not clean:
        return []
    code = normalize_language_code(language) or ""
    if code in _CJK:
        return [clean[index:index + max_chars] for index in range(0, len(clean), max_chars)]
    lines: list[str] = []
    current = ""
    for word in clean.split(" "):
        if len(word) > max_chars:
            if current:
                lines.append(current)
                current = ""
            lines.extend(wrap_caption_text(word, max_chars, language=language))
            continue
        candidate = f"{current} {word}".strip()
        if len(candidate) <= max_chars:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def localization_capabilities() -> dict[str, Any]:
    llm_configured = bool(os.getenv("CLIPFORGE_AI_API_KEY", "").strip())
    tts = tts_available()
    return {
        "languages": list_languages(),
        "transcription": {
            "provider": "WhisperX",
            "auto_detect": True,
            "user_selectable_language": True,
            "diarization": "gated by CLIPFORGE_WHISPER_DIARIZE + HF_TOKEN",
            "note": "WhisperX detects one dominant language per job; mixed-language speech uses that dominant language",
        },
        "translation": {
            "provider": "llm via model orchestrator" if llm_configured else None,
            "status": "available" if llm_configured else "unavailable",
            "reason": None if llm_configured else "CLIPFORGE_AI_API_KEY is not configured on the server",
            "context_aware": llm_configured,
            "word_level_timing": False,
            "note": "Segment timestamps are preserved from transcription; translated word-level timing is not available",
        },
        "tts": {
            "provider": "edge-tts (Edge stock voices)" if tts else None,
            "status": "available" if tts else "unavailable",
            "reason": None if tts else "edge_tts package is not installed on the server",
            "voice_cloning": False,
            "note": "Only registry stock voices are offered; voice cloning is not supported",
        },
        "dubbing_render": tts,
    }
