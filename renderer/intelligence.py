"""Multimodal intelligence layer (Phase 6).

Combines the signals the pipeline already produces — WhisperX transcript
(words, timestamps, speakers when diarization ran), PySceneDetect scene
boundaries, Auto-Editor speech-activity ranges — into timestamped,
explainable per-clip intelligence metadata. Everything here is computed
from those signals with transparent deterministic heuristics: no invented
observations, no emotion certainty, no person identification. Signals that
are unavailable are reported as missing (see ``confidence``), never filled
with fabricated values.
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any, Mapping, Sequence

from renderer.highlights import _ACTIONABLE_VERBS, _BUSINESS_TERMS, _IMPERATIVE_OPENERS, _INFO_MARKERS, _stem, _tokens

AUDIENCES = ("entrepreneurs", "business_professionals", "students", "creators", "technology", "entertainment")

_AUDIENCE_LEXICONS: dict[str, set[str]] = {
    "entrepreneurs": set(_BUSINESS_TERMS) | {"startup", "founder", "investor", "pitch", "bootstrap", "scale"},
    "business_professionals": set(_BUSINESS_TERMS) | {"management", "leadership", "strategy", "productivity", "team", "meeting"},
    "students": {"learn", "study", "exam", "school", "university", "teacher", "homework", "concept", "lesson", "knowledge", "understand"},
    "creators": {"content", "creator", "audience", "viral", "algorithm", "post", "video", "channel", "subscribe", "followers", "engagement", "thumbnail"},
    "technology": {"technology", "tech", "software", "ai", "data", "code", "computer", "internet", "platform", "system", "digital", "machine"},
    "entertainment": {"funny", "hilarious", "story", "movie", "music", "game", "play", "watch", "show", "audience", "laugh", "joke"},
}

_STORY_CUES = {"when", "remember", "ago", "used", "childhood", "grew", "story", "told", "happened", "moment", "day", "night", "young"}
_REVELATION_CUES = {"actually", "turns", "turned", "surprising", "unexpected", "suddenly", "realized", "realised", "discovered", "truth", "secret"}
_HUMOUR_CUES = {"funny", "hilarious", "joke", "laugh", "laughs", "laughing", "haha", "hahaha", "lol", "silly", "ridiculous"}
_CONTROVERSY_CUES = {"wrong", "ridiculous", "stupid", "hate", "disagree", "unfair", "controversial", "absurd", "nonsense", "angry", "outraged"}
_CONCLUSION_RE = re.compile(r"\b(therefore|in conclusion|the point is|remember this|lesson is|that's why|thats why|so remember|finally)\b", re.I)
_ANSWER_CUES = {"because", "reason", "means", "therefore", "answer", "answer is", "that's", "thats"}

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "but", "by", "for",
    "from", "had", "has", "have", "he", "her", "his", "i", "in", "is", "it", "its",
    "me", "my", "of", "on", "or", "our", "she", "so", "that", "the", "their", "them",
    "then", "there", "these", "they", "this", "those", "to", "was", "we", "were",
    "what", "when", "where", "which", "who", "will", "with", "you", "your", "just",
    "like", "get", "got", "really", "very", "much", "more", "about", "would", "could", "first", "second", "third", "make", "makes", "way", "thing", "things", "one", "also", "even",
}

_WEAK_OPENERS = {"and", "but", "so", "because", "then", "well", "actually", "like", "also"}
_PRONOUN_OPENERS = {"it", "this", "that", "they", "he", "she", "we", "its", "their", "there"}
_TRAILING_WEAK = {"and", "but", "because", "to", "of", "the", "a", "an", "or", "with"}


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def stem_set_for(text: str) -> set[str]:
    return {_stem(token) for token in _tokens(text)}


def extract_topics(text: str, limit: int = 6) -> list[str]:
    """Top content terms by frequency in the window (surface forms)."""
    surface: dict[str, Counter] = {}
    counts: Counter[str] = Counter()
    for token in _tokens(text):
        lowered = token.lower()
        if len(lowered) < 4 or lowered in _STOPWORDS or any(ch.isdigit() for ch in lowered):
            continue
        stem = _stem(lowered)
        counts[stem] += 1
        surface.setdefault(stem, Counter())[lowered] += 1
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    topics = []
    for stem, _count in ranked[:limit]:
        topics.append(surface[stem].most_common(1)[0][0])
    return topics


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?…])\s+", text.strip())
    return [p.strip() for p in parts if p.strip()]


def classify_storytelling(
    text: str,
    factors: Mapping[str, float],
    first_text: str,
    last_text: str,
    longest_gap: float,
) -> dict[str, Any]:
    """Narrative classification + completeness from transcript signals."""
    tokens = _tokens(text)
    token_set = set(tokens)
    stems = {_stem(t) for t in tokens}
    sentences = _sentences(text)
    signals: dict[str, float] = {}

    hook_cues = sum(1 for s in stems if s in {_stem(w) for w in ("how", "why", "secret", "mistake", "never", "truth", "imagine", "watch", "listen", "warning", "biggest", "nobody")})
    signals["hook"] = _clamp01(0.45 * factors.get("hook_strength", 0.0) + min(0.55, 0.14 * hook_cues))

    question_count = text.count("?")
    answer_cues = sum(1 for cue in _ANSWER_CUES if cue in text.lower())
    signals["question_answer"] = _clamp01(0.3 * question_count + 0.25 * answer_cues) if question_count else 0.0

    actionable = len(stems & {_stem(w) for w in _ACTIONABLE_VERBS})
    imperative = bool(tokens and tokens[0].strip("'") in _IMPERATIVE_OPENERS)
    signals["advice"] = _clamp01(min(1.0, actionable / 3.0) * 0.8 + (0.4 if imperative else 0.0))

    story_hits = len(token_set & _STORY_CUES)
    past_markers = len(re.findall(r"\b(I|we) (was|were|had|used|remember|tried|went|did|thought)\b", text))
    signals["story"] = _clamp01(min(1.0, story_hits / 4.0) * 0.6 + min(0.4, past_markers * 0.2))

    signals["revelation"] = _clamp01(min(1.0, len(token_set & _REVELATION_CUES) / 2.0))
    signals["humour"] = _clamp01(min(1.0, len(token_set & _HUMOUR_CUES) / 2.0))
    signals["controversy"] = _clamp01(min(1.0, len(token_set & _CONTROVERSY_CUES) / 2.0) * 0.7 + 0.3 * factors.get("emotional_intensity", 0.0))

    info_hits = len(stems & {_stem(w.strip()) for w in _INFO_MARKERS})
    signals["educational"] = _clamp01(min(1.0, info_hits / 3.0) * 0.7 + 0.3 * factors.get("information_value", 0.0))

    signals["conclusion"] = _clamp01(
        (0.6 if _CONCLUSION_RE.search(text) else 0.0)
        + 0.4 * factors.get("ending_strength", 0.0)
    )

    order = ["hook", "advice", "educational", "story", "question_answer", "revelation", "humour", "controversy", "conclusion"]
    primary = max(order, key=lambda name: (signals[name], -order.index(name)))
    if signals[primary] < 0.25:
        primary = "general"

    issues: list[str] = []
    first_tokens = _tokens(first_text)
    last_tokens = _tokens(last_text)
    if not first_tokens or first_tokens[0] in _WEAK_OPENERS:
        issues.append("starts_with_weak_opener")
    if first_tokens and first_tokens[0] in _PRONOUN_OPENERS:
        issues.append("starts_with_unresolved_pronoun")
    if len(tokens) < 12:
        issues.append("insufficient_context_words")
    if len(sentences) < 2:
        issues.append("single_fragment")
    if last_tokens and last_tokens[-1] in _TRAILING_WEAK:
        issues.append("ends_mid_phrase")
    if last_text.rstrip().endswith(("...", "…")):
        issues.append("ends_with_ellipsis")
    if longest_gap > 2.5:
        issues.append("long_internal_silence")
    if last_text.rstrip().endswith("?") and answer_cues == 0 and len(sentences) < 2:
        issues.append("ends_on_unanswered_question")

    completeness = _clamp01(
        0.45 * factors.get("context_completeness", 0.0)
        + 0.30 * factors.get("standalone_context", 0.0)
        + 0.25 * factors.get("ending_strength", 0.0)
        - 0.08 * len(issues)
    )
    return {
        "type": primary,
        "signals": {name: round(value, 4) for name, value in signals.items()},
        "completeness_score": round(completeness, 4),
        "completeness_issues": issues,
    }


def audience_scores(text: str, factors: Mapping[str, float]) -> dict[str, float]:
    """Deterministic audience affinity in [0,1] per supported audience."""
    stems = stem_set_for(text)
    token_count = max(1, len(stems))
    factor_affinity = {
        "entrepreneurs": 0.5 * factors.get("information_value", 0.0) + 0.5 * factors.get("hook_strength", 0.0),
        "business_professionals": 0.6 * factors.get("information_value", 0.0) + 0.4 * factors.get("context_completeness", 0.0),
        "students": 0.8 * factors.get("information_value", 0.0) + 0.2 * factors.get("context_completeness", 0.0),
        "creators": 0.7 * factors.get("hook_strength", 0.0) + 0.3 * factors.get("emotional_intensity", 0.0),
        "technology": 0.7 * factors.get("information_value", 0.0) + 0.3 * factors.get("speech_density", 0.0),
        "entertainment": 0.5 * factors.get("emotional_intensity", 0.0) + 0.5 * factors.get("hook_strength", 0.0),
    }
    scores: dict[str, float] = {}
    for audience in AUDIENCES:
        lexicon_stems = {_stem(term) for term in _AUDIENCE_LEXICONS[audience]}
        hits = len(stems & lexicon_stems)
        lexical = _clamp01(hits / 5.0)
        scores[audience] = round(_clamp01(0.55 * lexical + 0.45 * factor_affinity[audience]), 4)
    return scores


def platform_suitability(aspect_ratio: str | None, duration_seconds: float) -> dict[str, Any] | None:
    if aspect_ratio not in ("9:16", "1:1", "16:9"):
        return None
    mapping = {
        "9:16": ["tiktok", "youtube-shorts", "instagram-reels"],
        "1:1": ["instagram-feed-square"],
        "16:9": ["youtube-landscape"],
    }
    return {
        "aspect_ratio": aspect_ratio,
        "suitable_presets": mapping[aspect_ratio],
        "note": "Shape suitability only; preset duration/size limits are validated after rendering.",
    }


def build_clip_intelligence(
    *,
    text: str,
    factors: Mapping[str, float],
    first_text: str,
    last_text: str,
    longest_gap: float,
    has_word_timestamps: bool,
    has_speakers: bool,
    has_speaker_changes: bool,
    has_scenes: bool,
    speaker_labels: Sequence[str],
    speaker_change_count: int,
    aspect_ratio: str | None,
    duration: float,
) -> dict[str, Any]:
    """Assemble the Phase 6 intelligence block for one candidate clip."""
    narrative = classify_storytelling(text, factors, first_text, last_text, longest_gap)
    missing: list[str] = []
    confidence = 0.35
    if has_word_timestamps:
        confidence += 0.15
    else:
        missing.append("word_timestamps")
    if has_speakers:
        confidence += 0.15
    else:
        missing.append("speaker_diarization")
    if has_speaker_changes:
        confidence += 0.05
    if has_scenes:
        confidence += 0.10
    else:
        missing.append("scene_boundaries")
    missing.append("visual_analysis")  # replaced/removed by pipeline visual pass when available
    if not speaker_labels:
        speakers_block: dict[str, Any] = {"labels": [], "change_count": 0, "diarization_available": False}
    else:
        speakers_block = {
            "labels": list(speaker_labels),
            "change_count": int(speaker_change_count),
            "diarization_available": True,
        }
    return {
        "narrative": narrative,
        "topics": extract_topics(text),
        "audience_scores": audience_scores(text, factors),
        "confidence": round(_clamp01(confidence), 4),
        "missing_signals": missing,
        "speakers": speakers_block,
        "platform_suitability": platform_suitability(aspect_ratio, duration),
        "signals_note": "Lexical/visual-presence heuristics over measured signals; not measured emotion, identity, or guaranteed engagement.",
    }


def attach_visual_intelligence(
    clip: dict[str, Any],
    samples: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Attach measured visual presence/activity for a clip window (in place + returned).

    ``samples`` items: {"t": float, "face_present": bool, "activity": float 0..1}.
    With no overlapping samples the visual signal stays missing — never invented.
    """
    start, end = float(clip["start"]), float(clip["end"])
    inside = [s for s in samples if start <= float(s["t"]) < end]
    intel = clip.setdefault("intelligence", {})
    if not inside:
        intel["visual"] = {"available": False, "reason": "no sampled frames inside clip window"}
        return clip
    face_ratio = sum(1 for s in inside if s.get("face_present")) / len(inside)
    activity = sum(float(s.get("activity", 0.0)) for s in inside) / len(inside)
    intel["visual"] = {
        "available": True,
        "face_presence_ratio": round(face_ratio, 4),
        "mean_activity": round(_clamp01(activity), 4),
        "samples": len(inside),
        "note": "Face presence/activity from sampled frames; no person identification is performed.",
    }
    missing = intel.get("missing_signals")
    if isinstance(missing, list) and "visual_analysis" in missing:
        missing.remove("visual_analysis")
        intel["confidence"] = round(_clamp01(float(intel.get("confidence", 0.0)) + 0.20), 4)
    return clip
