"""AI-generated clip metadata (Phase 6, Step 7).

Extractive-by-default generation from the clip's own transcript: titles and
hooks are traceable to the speaker's words — never fabricated quotations.
When an HTTP model provider is configured (see orchestration.py), its
output passes the same fidelity validation; failures fall back to the
extractive generator. Generated metadata is advisory text the user can
edit; Phase 1 scores and transcripts are never modified by generation.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from renderer.export_presets import list_export_presets
from renderer.highlights import _ACTIONABLE_VERBS, _EMOTION_LEXICON, _INFO_MARKERS, _stem, _tokens
from renderer.intelligence import extract_topics

METADATA_VERSION = 1
_TONES = ("informative", "entertaining", "motivational", "neutral")


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?…])\s+", (text or "").strip())
    return [p.strip() for p in parts if len(p.strip()) >= 12]


def _truncate_words(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:") 
    return cut


def _cue_score(sentence: str, lexicon_stems: set[str]) -> int:
    return sum(1 for token in _tokens(sentence) if _stem(token) in lexicon_stems)


def generate_local_metadata(
    transcript: str,
    *,
    duration: float = 0.0,
    audience_scores: Mapping[str, float] | None = None,
    narrative_type: str | None = None,
    tone: str | None = None,
    aspect_ratio: str | None = None,
) -> dict[str, Any]:
    """Deterministic extractive metadata from the transcript itself."""
    tone_name = tone if tone in _TONES else "neutral"
    sentences = _sentences(transcript)
    if not sentences:
        sentences = [" ".join((transcript or "").split())[:200]] if transcript.strip() else []
    hook_sentence = sentences[0] if sentences else ""
    emotion_stems = {_stem(w) for w in _EMOTION_LEXICON}
    info_stems = {_stem(w.strip()) for w in _INFO_MARKERS}
    actionable_stems = {_stem(w) for w in _ACTIONABLE_VERBS}

    if tone_name == "entertaining" and sentences:
        strongest = max(sentences, key=lambda s: (_cue_score(s, emotion_stems), -sentences.index(s)))
    elif tone_name == "motivational" and sentences:
        imperative = [s for s in sentences if _cue_score(s, actionable_stems) >= 1]
        strongest = imperative[0] if imperative else hook_sentence
    elif tone_name == "informative" and sentences:
        strongest = max(sentences, key=lambda s: (_cue_score(s, info_stems), -sentences.index(s)))
    else:
        strongest = hook_sentence

    title_source = hook_sentence or strongest
    title = _truncate_words(title_source.rstrip(".!?"), 80)
    description_parts: list[str] = []
    for candidate in (hook_sentence, strongest):
        cleaned = " ".join(candidate.split())[:300]
        if cleaned and cleaned not in description_parts:
            description_parts.append(cleaned)
    description = " ".join(description_parts)[:500]

    topics = extract_topics(transcript, limit=6)
    hashtags = [f"#{re.sub(r'[^A-Za-z0-9_]', '', topic.lower())}" for topic in topics]
    hashtags = [tag for tag in hashtags if len(tag) > 1][:5]

    suggested_audience = "general"
    if audience_scores:
        best = max(audience_scores.items(), key=lambda item: (item[1], item[0]))
        if best[1] >= 0.5:
            suggested_audience = best[0]

    summary_parts = [s for s in (sentences[0] if sentences else "", sentences[-1] if len(sentences) > 1 else "") if s]
    summary = " ".join(" ".join(s.split())[:300] for s in summary_parts)[:500]

    platform_copy: dict[str, Any] = {}
    for preset in list_export_presets():
        if aspect_ratio is not None and preset["aspect_ratio"] != aspect_ratio:
            continue
        caption = description or title
        tag_text = " ".join(hashtags)
        platform_copy[preset["id"]] = {
            "caption": (f"{caption} {tag_text}".strip())[: (2200 if preset["platform"] == "TikTok" else 500)],
            "hashtags": hashtags,
            "basis": "generated from the clip transcript; edit freely before posting",
        }

    return {
        "metadata_version": METADATA_VERSION,
        "title": title,
        "hook": _truncate_words(hook_sentence, 140),
        "description": description,
        "summary": summary,
        "topics": topics,
        "hashtags": hashtags,
        "suggested_audience": suggested_audience,
        "narrative_type": narrative_type or "general",
        "tone": tone_name,
        "platform_copy": platform_copy,
        "generation": {
            "provider": "local-extractive",
            "model": None,
            "duration_seconds": round(float(duration), 3) if duration else None,
        },
    }


def validate_generated_metadata(metadata: Mapping[str, Any], transcript: str) -> dict[str, Any]:
    """Fidelity validation: generated text must trace to the transcript."""
    errors: list[str] = []
    transcript_tokens = {token.lower() for token in _tokens(transcript)}
    stopwords = {"a", "an", "the", "and", "or", "of", "to", "in", "is", "it", "you", "your", "i", "we", "this", "that"}
    for field in ("title", "hook"):
        value = str(metadata.get(field) or "")
        if not value.strip():
            errors.append(f"{field} is empty")
            continue
        tokens = [t.lower() for t in _tokens(value) if t.lower() not in stopwords]
        if tokens:
            covered = sum(1 for t in tokens if t in transcript_tokens or len(t) <= 3)
            if covered / len(tokens) < 0.9:
                errors.append(f"{field} contains words not present in the transcript")
    if len(str(metadata.get("title") or "")) > 100:
        errors.append("title exceeds 100 characters")
    if len(str(metadata.get("description") or "")) > 600:
        errors.append("description exceeds 600 characters")
    for tag in metadata.get("hashtags") or []:
        if not re.fullmatch(r"#[A-Za-z0-9_]{1,30}", str(tag)):
            errors.append(f"invalid hashtag: {tag}")
            break
    for topic in metadata.get("topics") or []:
        if str(topic).lower() not in transcript_tokens and len(str(topic)) > 3:
            errors.append(f"topic not in transcript: {topic}")
            break
    return {"valid": not errors, "errors": errors}
