"""Phase 1 AI clipping engine: highlight detection, explainable scoring,
prompt-based discovery and deterministic ranking.

This module is pure transcript/scene/audio-signal logic. It accepts the
WhisperX segments produced by ``renderer.pipeline._transcribe``, PySceneDetect
scene times and Auto-Editor active ranges, and returns ranked clip
candidates. It never fabricates engagement metrics: scores are transparent
lexical/temporal heuristics, explicitly not a prediction of virality.
"""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

SCORE_DISCLAIMER = (
    "Heuristic ranking score from transcript, scene and audio signals; "
    "it is not a prediction of virality or engagement."
)

FACTOR_NAMES: tuple[str, ...] = (
    "speech_density",
    "hook_strength",
    "emotional_intensity",
    "information_value",
    "context_completeness",
    "standalone_context",
    "ending_strength",
    "scene_alignment",
    "audio_activity",
    "duration_suitability",
    "prompt_relevance",
)

DEFAULT_SCORE_WEIGHTS: dict[str, float] = {
    "speech_density": 10.0,
    "hook_strength": 16.0,
    "emotional_intensity": 12.0,
    "information_value": 12.0,
    "context_completeness": 10.0,
    "standalone_context": 8.0,
    "ending_strength": 10.0,
    "scene_alignment": 6.0,
    "audio_activity": 6.0,
    "duration_suitability": 4.0,
    "prompt_relevance": 6.0,
}

_TOKEN_RE = re.compile(r"[\w']+")
_SENTENCE_END_RE = re.compile(r"[.!?…]+[\"'”’)]*\s*$")

_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "best", "clip", "clips",
    "find", "for", "from", "in", "into", "is", "it", "me", "of", "on",
    "or", "please", "show", "that", "the", "this", "to", "video", "with",
    "moment", "moments", "statement", "statements", "part", "parts",
    "segment", "segments", "about", "that", "those", "these",
    "most", "story", "stories", "quote", "quotes", "line", "lines",
    "strongest", "stronger", "weakest", "greatest", "top",
}

_WEAK_OPENERS = {"and", "but", "so", "because", "then", "well", "actually", "like", "also"}
_PRONOUN_OPENERS = {"it", "this", "that", "they", "he", "she", "we", "its", "their", "there"}
_TRAILING_WEAK = {"and", "but", "because", "to", "of", "the", "a", "an", "or", "with"}

_HOOK_LEXICON = {
    "how", "why", "secret", "secrets", "mistake", "mistakes", "never", "stop",
    "truth", "surprising", "shocking", "imagine", "watch", "listen", "biggest",
    "worst", "best-kept", "important", "nobody", "everyone", "always", "warning",
    "danger", "insane", "crazy", "free", "money", "rich", "fail", "failed",
    "breakthrough", "game-changer", "game", "changer", "question", "answer",
}
_IMPERATIVE_OPENERS = {
    "stop", "watch", "imagine", "listen", "remember", "look", "never", "try",
    "do", "don", "don't", "learn", "discover", "avoid", "start", "build",
}

# Transparent lexical cues only. Categories are used for the emotional
# intensity factor and for intent matching; they do not measure true emotion.
_EMOTION_CATEGORIES: dict[str, set[str]] = {
    "anger": {"angry", "furious", "hate", "hates", "hated", "damn", "ridiculous", "stupid", "unfair", "annoyed", "rage", "outraged"},
    "joy": {"love", "loved", "amazing", "hilarious", "funny", "happy", "wonderful", "brilliant", "delighted", "joy", "fantastic", "incredible"},
    "sadness": {"sad", "cry", "cried", "crying", "tears", "heartbroken", "grief", "lonely", "miss", "sorry", "painful", "sorrow"},
    "fear_awe": {"afraid", "scared", "terrified", "worried", "worry", "anxious", "shocking", "unbelievable", "wow", "stunning", "speechless", "insane"},
    "surprise": {"surprised", "surprising", "unexpected", "suddenly", "actually", "turns", "plot", "twist", "guess", "believe"},
}
_EMOTION_LEXICON = set().union(*_EMOTION_CATEGORIES.values())

_INFO_MARKERS = {
    "how", "why", "because", "reason", "explain", "explains", "step", "steps",
    "first", "second", "third", "finally", "example", "study", "research",
    "data", "number", "numbers", "percent", "evidence", " fact", "rule", "rules",
}
_ACTIONABLE_VERBS = {
    "try", "use", "build", "create", "sell", "buy", "save", "invest", "learn",
    "practice", "focus", "plan", "start", "avoid", "pay", "grow", "hire",
    "post", "write", "read", "exercise", "sleep", "eat", "cook", "track",
}
_BUSINESS_TERMS = {
    "business", "money", "profit", "revenue", "sales", "customer", "customers",
    "market", "marketing", "startup", "brand", "product", "price", "pricing",
    "invest", "investment", "career", "job", "company", "income", "budget",
    "advice", "tip", "tips", "strategy", "growth", "sell", "buy",
}

# Prompt intents: trigger terms found in the *prompt* -> lexical cues searched
# in candidate transcripts, plus the display name returned to clients.
_INTENT_TRIGGERS: dict[str, dict[str, Any]] = {
    "controversial": {
        "triggers": {"controversial", "controversy", "debate", "debated", "disagree", "disagreement",
                     "heated", "polarizing", "polarising", "unpopular", "arguments", "argue", "hot"},
        "lexicon": {"wrong", "ridiculous", "stupid", "hate", "disagree", "unfair", "controversy", "controversial",
                    "argue", "argument", "debate", "nonsense", "angry", "outraged", "shut", "crazy", "insane", "absurd"},
    },
    "funny": {
        "triggers": {"funny", "funniest", "funnier", "hilarious", "comedy", "humor", "humour", "laugh", "laughs", "joke", "jokes", "silly", "amusing"},
        "lexicon": {"funny", "hilarious", "laugh", "laughs", "laughing", "laughed", "joke", "jokes", "lol", "haha",
                    "hahaha", "ha", "comedy", "silly", "smile", "smiled", "grin", "grinning", "giggles", "giggling"},
    },
    "emotional": {
        "triggers": {"emotional", "emotion", "emotions", "touching", "sad", "cry", "crying", "cried", "heartfelt", "moving", "feelings", "tearjerker"},
        "lexicon": set(_EMOTION_LEXICON),
    },
    "actionable_business": {
        "triggers": {"business", "advice", "actionable", "tips", "tip", "money", "marketing", "sales",
                     "startup", "entrepreneur", "entrepreneurship", "productivity", "how"},
        "lexicon": set(_BUSINESS_TERMS) | set(_ACTIONABLE_VERBS) | {"step", "steps", "mistake", "mistakes", "avoid", "learn", "practice"},
    },
    "educational": {
        "triggers": {"educational", "education", "explain", "explains", "explanation", "learning", "lesson", "lessons",
                     "teach", "teaches", "teaching", "tutorial", "lecture", "understand", "concept", "concepts"},
        "lexicon": (set(_INFO_MARKERS) | {"learn", "study", "understand", "concept", "lesson", "teach", "example",
                                          "because", "reason", "means", "step", "steps", "first", "second", "finally"}),
    },
    "hooks": {
        "triggers": {"hook", "hooks", "opening", "openings", "opener", "openers", "grabby", "attention"},
        "lexicon": set(_HOOK_LEXICON) | {"imagine", "watch", "listen", "never", "warning", "secret", "mistake", "nobody"},
    },
    "revelation": {
        "triggers": {"revelation", "revelations", "surprising", "surprise", "surprised", "unexpected", "twist",
                     "reveal", "reveals", "revealed", "discovered", "discovery", "secret", "secrets"},
        "lexicon": {"surprising", "surprised", "unexpected", "suddenly", "actually", "turns", "turned", "twist",
                    "guess", "believe", "discovered", "realized", "realised", "secret", "secrets", "truth", "revealed"},
    },
    "questions": {
        "triggers": {"question", "questions", "ask", "asks", "asked", "asking", "answer", "answers", "answered"},
        "lexicon": {"question", "answer", "ask", "asked", "why", "how", "because", "reason", "means"},
    },
}

# Deterministic small synonym map (Phase 6): prompt term -> transcript terms
# that count as partial matches. Literal exact matches are never altered;
# synonym hits are labelled in prompt explanations.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "kids": ("children", "child", "baby"),
    "kid": ("children", "child"),
    "child": ("children", "kid", "kids"),
    "children": ("child", "kids"),
    "happy": ("joy", "love", "hilarious", "wonderful"),
    "happiness": ("happy", "joy", "love"),
    "fear": ("afraid", "scared", "worried", "terrified"),
    "afraid": ("fear", "scared", "worried"),
    "scared": ("afraid", "fear", "worried"),
    "work": ("job", "career", "office"),
    "job": ("work", "career", "office"),
    "career": ("job", "work"),
    "food": ("eat", "cooking", "recipe", "dinner"),
    "cooking": ("food", "recipe", "cook", "eat"),
    "health": ("exercise", "diet", "sleep", "healthy"),
    "healthy": ("health", "exercise", "diet"),
    "success": ("successful", "win", "achievement", "grow"),
    "successful": ("success", "win"),
    "fail": ("failure", "mistake", "wrong", "failed"),
    "failure": ("fail", "mistake", "failed"),
    "learn": ("study", "understand", "lesson", "learning"),
    "learning": ("learn", "study", "lesson"),
    "love": ("relationship", "married", "dating", "feelings"),
    "relationship": ("love", "married", "dating"),
    "money": ("profit", "revenue", "income", "sales"),
    "rich": ("money", "wealth", "profit"),
    "price": ("cost", "pricing", "charge"),
    "pricing": ("price", "cost"),
    "customer": ("customers", "clients", "client"),
    "customers": ("customer", "clients"),
    "startup": ("company", "business", "founder"),
    "company": ("business", "startup"),
    "idea": ("ideas", "concept"),
    "ideas": ("idea", "concept"),
    "problem": ("issue", "challenge", "trouble"),
    "challenge": ("problem", "difficulty"),
    "important": ("key", "critical", "major"),
    "big": ("large", "huge", "major"),
    "fast": ("quick", "quickly", "rapid"),
    "quick": ("fast", "quickly"),
}

_UNSUPPORTED_VISUAL_RE = re.compile(
    r"\b(find|show|locate|identify)\b[^.?]*\b(speaking|person|speaker|man|woman|face)\b"
    r"|\bwho is (?:the )?(?:speaking|person|speaker)\b",
    re.I,
)


def _finite_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _tokens(text: str) -> list[str]:
    return [token.lower().strip("'") for token in _TOKEN_RE.findall(text.lower()) if token.strip("'")]


def _stem(token: str) -> str:
    """Small deterministic suffix stemmer for topic matching only."""
    word = token.lower().strip("'")
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 5 and word.endswith("ing"):
        return word[:-3]
    if len(word) > 4 and word.endswith("ed"):
        return word[:-2]
    if len(word) > 3 and word.endswith("es") and not word.endswith("ss"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word

_HOOK_STEMS = {_stem(term) for term in _HOOK_LEXICON}
_EMOTION_STEMS = {_stem(term) for term in _EMOTION_LEXICON}
_EMOTION_CATEGORY_STEMS = [{_stem(term) for term in terms} for terms in _EMOTION_CATEGORIES.values()]
_INFO_STEMS = {_stem(term.strip()) for term in _INFO_MARKERS}
_ACTIONABLE_STEMS = {_stem(term) for term in (_ACTIONABLE_VERBS | _BUSINESS_TERMS)}
_PROGRESSION_STEMS = {_stem(term) for term in ("first", "then", "because", "so", "finally", "after", "before", "result", "lesson")}
for _spec in _INTENT_TRIGGERS.values():
    _spec["lexicon_stems"] = {_stem(term) for term in _spec["lexicon"]}


def _stems(text: str) -> list[str]:
    return [_stem(token) for token in _tokens(text)]


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def validate_score_weights(weights: Mapping[str, Any] | None) -> dict[str, float]:
    """Merge partial ``weights`` over defaults; reject unknown/invalid values."""
    merged = dict(DEFAULT_SCORE_WEIGHTS)
    if weights:
        for name, raw in weights.items():
            if name not in DEFAULT_SCORE_WEIGHTS:
                raise ValueError(f"Unknown score factor: {name}")
            if isinstance(raw, bool):
                raise ValueError(f"Score weight for {name} must be a number")
            value = _finite_float(raw)
            if value is None or value < 0:
                raise ValueError(f"Score weight for {name} must be a finite number >= 0")
            merged[name] = float(value)
    if sum(merged.values()) <= 0:
        raise ValueError("At least one score weight must be positive")
    return merged


def load_score_weights(explicit: Mapping[str, Any] | None = None) -> dict[str, float]:
    """Explicit weights win; otherwise ``CLIPFORGE_SCORE_WEIGHTS_JSON``; else defaults.

    An invalid environment value falls back to defaults (a config typo must
    not fail jobs), while invalid explicit weights raise ``ValueError``.
    """
    if explicit:
        return validate_score_weights(explicit)
    raw_env = os.getenv("CLIPFORGE_SCORE_WEIGHTS_JSON", "").strip()
    if raw_env:
        try:
            parsed = json.loads(raw_env)
            if isinstance(parsed, dict):
                return validate_score_weights(parsed)
        except (ValueError, TypeError):
            return dict(DEFAULT_SCORE_WEIGHTS)
    return dict(DEFAULT_SCORE_WEIGHTS)


def normalized_weights(weights: Mapping[str, float]) -> dict[str, float]:
    """Return weights rescaled to sum to 100 points."""
    total = sum(max(0.0, float(weights.get(name, 0.0))) for name in FACTOR_NAMES)
    if total <= 0:
        return {name: DEFAULT_SCORE_WEIGHTS[name] for name in FACTOR_NAMES}
    return {name: round(100.0 * max(0.0, float(weights.get(name, 0.0))) / total, 4) for name in FACTOR_NAMES}


@dataclass(frozen=True)
class SelectionConfig:
    min_seconds: float
    max_seconds: float
    target_seconds: float
    max_clips: int


def validate_clip_config(min_seconds: float | None, max_seconds: float | None,
                         target_seconds: float | None, max_clips: int | None) -> None:
    """Validate optional per-job clip bounds (raises ``ValueError``)."""
    for label, value in (("min_clip_seconds", min_seconds), ("max_clip_seconds", max_seconds),
                         ("target_duration_seconds", target_seconds)):
        if value is not None:
            number = _finite_float(value)
            if number is None or number <= 0 or number > 600:
                raise ValueError(f"{label} must be between 0 and 600 seconds")
    if min_seconds is not None and max_seconds is not None and float(min_seconds) >= float(max_seconds):
        raise ValueError("min_clip_seconds must be less than max_clip_seconds")
    if target_seconds is not None:
        if min_seconds is not None and float(target_seconds) < float(min_seconds):
            raise ValueError("target_duration_seconds must be within min/max clip seconds")
        if max_seconds is not None and float(target_seconds) > float(max_seconds):
            raise ValueError("target_duration_seconds must be within min/max clip seconds")
    if max_clips is not None:
        if isinstance(max_clips, bool) or int(max_clips) != max_clips or not 1 <= int(max_clips) <= 20:
            raise ValueError("max_clips must be between 1 and 20")


def resolve_selection_config(duration: float, min_seconds: float | None = None,
                             max_seconds: float | None = None,
                             target_seconds: float | None = None,
                             max_clips: int | None = None) -> SelectionConfig:
    """Resolve env defaults + per-job overrides against a source duration."""
    resolved_min = float(min_seconds) if min_seconds is not None else float(os.getenv("CLIP_MIN_SECONDS", "20"))
    resolved_max = float(max_seconds) if max_seconds is not None else float(os.getenv("CLIP_MAX_SECONDS", "60"))
    if not (0 < resolved_min < resolved_max):
        # Broken server env falls back to the historical defaults.
        resolved_min, resolved_max = 20.0, 60.0
    resolved_count = int(max_clips) if max_clips is not None else max(1, int(os.getenv("CLIP_MAX_COUNT", "8")))
    resolved_target = float(target_seconds) if target_seconds is not None else (resolved_min + resolved_max) / 2.0
    resolved_target = max(resolved_min, min(resolved_max, resolved_target))
    return SelectionConfig(min_seconds=resolved_min, max_seconds=resolved_max,
                           target_seconds=resolved_target, max_clips=resolved_count)


@dataclass
class PromptQuery:
    literal_terms: dict[str, str] = field(default_factory=dict)  # stem -> display term
    intents: list[str] = field(default_factory=list)
    synonym_expansions: dict[str, list[str]] = field(default_factory=dict)  # prompt stem -> transcript terms
    unsupported_requests: list[str] = field(default_factory=list)


def prompt_terms(prompt: str | None) -> set[str]:
    """Legacy literal prompt tokens (kept for the existing helper contract)."""
    if not prompt:
        return set()
    return {token.lower() for token in _TOKEN_RE.findall(prompt)
            if len(token) > 2 and token.lower() not in _STOPWORDS}


def parse_prompt(prompt: str | None) -> PromptQuery:
    """Split a discovery prompt into literal topic terms and known intents.

    Intent trigger words (e.g. "funny", "controversial") are not treated as
    literal topic terms, because they rarely occur verbatim in transcripts.
    """
    query = PromptQuery()
    if not prompt:
        return query
    if _UNSUPPORTED_VISUAL_RE.search(prompt):
        query.unsupported_requests.append(
            "Visual person/speaker identification is not supported; matching uses transcript and measured visual presence only, never identity."
        )
    raw_tokens = _tokens(prompt)
    raw_set = set(raw_tokens)
    raw_stems = {_stem(token) for token in raw_tokens}
    for intent, spec in _INTENT_TRIGGERS.items():
        # "how" alone only signals actionable intent with a following verb-ish
        # topic; treating bare "how to X" via topic terms still works, and the
        # intent triggers on {how} only when advice/business vocabulary co-occurs
        # or the prompt is exactly a how-to request. Keep it simple/deterministic:
        triggers = set(spec["triggers"])
        if intent == "actionable_business":
            co_terms = raw_set & (triggers - {"how"})
            if "how" in triggers and "how" in raw_set and not co_terms:
                triggers = triggers - {"how"}
        if (raw_set & triggers) or (raw_stems & {_stem(term) for term in triggers}):
            query.intents.append(intent)
    trigger_words = set().union(*(set(spec["triggers"]) for spec in _INTENT_TRIGGERS.values())) if _INTENT_TRIGGERS else set()
    trigger_stems = {_stem(word) for word in trigger_words}
    for token in raw_tokens:
        if len(token) <= 2 or token in _STOPWORDS or token in trigger_words or _stem(token) in trigger_stems:
            continue
        query.literal_terms.setdefault(_stem(token), token)
    for stem, display in list(query.literal_terms.items()):
        key = display.lower()
        expansions = _SYNONYMS.get(key) or _SYNONYMS.get(stem)
        if expansions:
            query.synonym_expansions[stem] = list(expansions)
    return query


def _sentence_units_from_words(words: list[dict[str, Any]], speaker: str | None) -> list[dict[str, Any]]:
    units: list[dict[str, Any]] = []
    buffer: list[dict[str, Any]] = []

    def flush() -> None:
        if not buffer:
            return
        text = re.sub(r"\s+([.!?,;:])", r"\1", " ".join(str(w["text"]).strip() for w in buffer)).strip()
        if text:
            speakers = [w.get("speaker") or speaker for w in buffer]
            unit_speaker = next((s for s in speakers if s), speaker)
            units.append({
                "start": float(buffer[0]["start"]), "end": float(buffer[-1]["end"]),
                "text": text, "words": list(buffer), "speaker": unit_speaker,
            })
        buffer.clear()

    for word in words:
        buffer.append(word)
        if _SENTENCE_END_RE.search(str(word["text"]).rstrip()):
            flush()
    flush()
    return units


def _sentence_units_from_text(seg_start: float, seg_end: float, text: str,
                              speaker: str | None) -> list[dict[str, Any]]:
    parts = [match.group(0).strip() for match in re.finditer(r"[^.!?…]+(?:[.!?…]+)?", text)]
    parts = [part for part in parts if part.strip()]
    if not parts:
        parts = [text.strip()]
    counts = [max(1, len(_tokens(part))) for part in parts]
    total = sum(counts) or 1
    span = max(0.0, seg_end - seg_start)
    units: list[dict[str, Any]] = []
    cursor = seg_start
    for index, (part, count) in enumerate(zip(parts, counts)):
        if index == len(parts) - 1:
            unit_end = seg_end
        else:
            unit_end = cursor + span * count / total
        units.append({
            "start": round(cursor, 3), "end": round(unit_end, 3), "text": part,
            "words": [], "speaker": speaker,
        })
        cursor = unit_end
    return units


def normalize_segments(segments: Iterable[Any], duration: float) -> list[dict[str, Any]]:
    """Validate WhisperX segments and split them into sentence units.

    Malformed entries (non-dict, non-finite or reversed times, empty text)
    are skipped; times are clamped to ``[0, duration]``. Units are sorted
    deterministically, so input order does not affect ranking.
    """
    if not math.isfinite(duration) or duration <= 0:
        return []
    units: list[dict[str, Any]] = []
    seen: set[tuple[float, float, str]] = set()
    for segment in segments or []:
        if not isinstance(segment, Mapping):
            continue
        start = _finite_float(segment.get("start"))
        end = _finite_float(segment.get("end"))
        text = str(segment.get("text") or "").strip()
        if start is None or end is None or not text:
            continue
        start = max(0.0, min(start, duration))
        end = max(0.0, min(end, duration))
        if end <= start:
            continue
        speaker_raw = segment.get("speaker") or segment.get("speaker_id")
        speaker = str(speaker_raw) if speaker_raw not in (None, "") else None
        words: list[dict[str, Any]] = []
        for word in segment.get("words") or []:
            if not isinstance(word, Mapping):
                continue
            w_start = _finite_float(word.get("start"))
            w_end = _finite_float(word.get("end"))
            w_text = str(word.get("word") or word.get("text") or "").strip()
            if w_start is None or w_end is None or not w_text or w_end <= w_start:
                continue
            w_start = max(start, min(w_start, end))
            w_end = max(w_start, min(w_end, end))
            if w_end <= w_start:
                continue
            w_speaker_raw = word.get("speaker") or word.get("speaker_id")
            words.append({
                "start": float(w_start), "end": float(w_end), "text": w_text,
                "speaker": str(w_speaker_raw) if w_speaker_raw not in (None, "") else speaker,
            })
        words.sort(key=lambda item: (item["start"], item["end"], item["text"]))
        sent_units = _sentence_units_from_words(words, speaker) if words else _sentence_units_from_text(start, end, text, speaker)
        for unit in sent_units:
            if unit["end"] <= unit["start"] or not unit["text"].strip():
                continue
            key = (round(float(unit["start"]), 3), round(float(unit["end"]), 3), unit["text"])
            if key in seen:
                continue
            seen.add(key)
            unit["tokens"] = _tokens(unit["text"])
            unit["stems"] = [_stem(token) for token in unit["tokens"]]
            units.append(unit)
    units.sort(key=lambda unit: (unit["start"], unit["end"], unit["text"]))
    return units


def _active_ratio(start: float, end: float, ranges: Sequence[tuple[float, float]]) -> float:
    if not ranges or end <= start:
        return 0.5
    active = sum(max(0.0, min(end, right) - max(start, left)) for left, right in ranges)
    return min(1.0, active / (end - start))


def _cap_words_ratio(text: str, tokens: list[str]) -> float:
    if not tokens:
        return 0.0
    raw = _TOKEN_RE.findall(text)
    caps = sum(1 for token in raw if len(token) >= 3 and token.isupper())
    return caps / len(raw)


def _intent_signal(intent: str, stem_set: set[str], token_set: set[str],
                   emotional: float, information: float,
                   factors: Mapping[str, float] | None = None) -> tuple[float, list[str]]:
    lexicon = _INTENT_TRIGGERS[intent].get("lexicon_stems") or {_stem(term) for term in _INTENT_TRIGGERS[intent]["lexicon"]}
    matched = sorted(lexicon & stem_set)
    count_signal = min(1.0, len(matched) / 3.0)
    extras = factors or {}
    if intent == "emotional":
        signal = max(count_signal, emotional)
    elif intent == "actionable_business":
        signal = max(count_signal, 0.7 * information if matched else 0.0)
    elif intent == "educational":
        signal = max(count_signal, 0.7 * information if matched else 0.0)
    elif intent == "funny":
        laughter = len(token_set & {"ha", "haha", "hahaha", "lol", "hehe"})
        signal = max(count_signal, min(1.0, laughter / 2.0))
    elif intent == "hooks":
        signal = max(count_signal, 0.85 * float(extras.get("hook_strength", 0.0)))
    elif intent == "questions":
        signal = max(count_signal, float(extras.get("question_presence", 0.0)))
    elif intent == "revelation":
        signal = max(count_signal, 0.5 * float(extras.get("emotional_intensity", emotional))) if matched else 0.0
    else:  # controversial
        signal = count_signal
    return _clamp01(signal), matched


def _score_window(units: list[dict[str, Any]], start: float, end: float,
                  scenes: list[float], active_ranges: list[tuple[float, float]],
                  query: PromptQuery, config: SelectionConfig
                  ) -> tuple[dict[str, float], dict[str, float], dict[str, Any]]:
    """Return (normalized factors 0..1, prompt info, extras)."""
    text = " ".join(unit["text"] for unit in units)
    tokens = [token for unit in units for token in unit["tokens"]]
    stems = [stem for unit in units for stem in unit["stems"]]
    stem_set = set(stems)
    token_set = set(tokens)
    wall = max(end - start, 0.001)
    speech_time = sum(max(0.0, float(unit["end"]) - float(unit["start"])) for unit in units)
    gaps = [max(0.0, float(units[i + 1]["start"]) - float(units[i]["end"])) for i in range(len(units) - 1)]
    longest_gap = max(gaps, default=0.0)
    silence_ratio = _clamp01(1.0 - (speech_time / wall)) if units else 1.0

    # speech_density
    wpm = len(tokens) / (wall / 60.0) if wall else 0.0
    gap_factor = _clamp01(1.0 - max(0.0, longest_gap - 1.0) / 4.0)
    speech_density = _clamp01(min(1.0, wpm / 165.0) * (0.65 + 0.35 * gap_factor) * (1.0 - 0.25 * silence_ratio))

    # hook_strength: opening sentence/unit only
    first_text = units[0]["text"] if units else ""
    first_tokens = units[0]["tokens"] if units else []
    first_stems = set(units[0]["stems"]) if units else set()
    hook = 0.0
    if first_text.rstrip().endswith("?"):
        hook += 0.35
    hook += min(0.4, 0.13 * len(first_stems & _HOOK_STEMS))
    if any(token.isdigit() for token in first_tokens):
        hook += 0.15
    if "you" in first_tokens or "your" in first_tokens:
        hook += 0.10
    if first_tokens and first_tokens[0].strip("'") in _IMPERATIVE_OPENERS:
        hook += 0.20
    if first_tokens and first_tokens[0] in _WEAK_OPENERS:
        hook -= 0.35
    if first_tokens and first_tokens[0] in _PRONOUN_OPENERS:
        hook -= 0.18
    hook_strength = _clamp01(hook)

    # emotional_intensity
    emotion_hits = sum(1 for stem in stems if stem in _EMOTION_STEMS)
    categories = sum(1 for term_stems in _EMOTION_CATEGORY_STEMS if stem_set & term_stems)
    count_norm = _clamp01(emotion_hits / max(4.0, len(tokens) * 0.06)) if tokens else 0.0
    punct_norm = _clamp01(text.count("!") * 0.15 + text.count("?") * 0.08)
    caps_norm = _clamp01(_cap_words_ratio(text, tokens) * 2.0)
    emotional_intensity = _clamp01(0.5 * count_norm + 0.25 * _clamp01(categories / 3.0)
                                   + 0.15 * punct_norm + 0.10 * caps_norm)

    # information_value
    info_hits = len(stem_set & _INFO_STEMS)
    actionable_hits = len(stem_set & _ACTIONABLE_STEMS)
    has_number = any(any(ch.isdigit() for ch in token) for token in tokens) or bool(re.search(r"\d", text))
    unique_ratio = (len(stem_set) / len(stems)) if stems else 0.0
    vocab_score = _clamp01(1.0 - abs(unique_ratio - 0.55) / 0.45)
    proper_nouns = 0
    for unit in units:
        words_in_unit = unit["text"].split()
        proper_nouns += sum(1 for idx, word in enumerate(words_in_unit)
                            if idx > 0 and word[:1].isupper() and len(word.strip(".,!?")) > 1)
    information_value = _clamp01(
        0.30 * _clamp01(info_hits / 3.0)
        + 0.30 * _clamp01(actionable_hits / 4.0)
        + 0.15 * (1.0 if has_number else 0.0)
        + 0.15 * vocab_score
        + 0.10 * _clamp01(proper_nouns / 3.0)
    )

    # context_completeness (narrative arc)
    progression = len(stem_set & _PROGRESSION_STEMS)
    context = 0.0
    if len(units) >= 2:
        context += 0.35
    if len(tokens) >= 25:
        context += 0.25
    elif len(tokens) >= 12:
        context += 0.12
    context += min(0.25, 0.08 * progression)
    if len(units) >= 3:
        context += 0.15
    context_completeness = _clamp01(context)

    # standalone_context
    standalone = 0.0
    if first_tokens and first_tokens[0] not in _WEAK_OPENERS and first_tokens[0] not in _PRONOUN_OPENERS:
        standalone += 0.35
    if len(first_tokens) >= 6:
        standalone += 0.25
    pronouns = {"i", "you", "he", "she", "it", "we", "they", "this", "that", "those", "these"}
    pronoun_ratio = (sum(1 for token in first_tokens if token in pronouns) / len(first_tokens)) if first_tokens else 1.0
    standalone += 0.20 * _clamp01(1.0 - pronoun_ratio * 2.0)
    if first_text.rstrip().endswith((".", "?", "!")):
        standalone += 0.20
    standalone_context = _clamp01(standalone)

    # ending_strength
    last_text = units[-1]["text"] if units else ""
    last_tokens = units[-1]["tokens"] if units else []
    ending = 0.30
    if last_text.rstrip().endswith((".", "?", "!")):
        ending += 0.35
    if re.search(r"\b(therefore|that'?s why|in conclusion|the point is|so remember|remember this|finally|lesson is)\b", text, re.I):
        ending += 0.25
    if last_text.rstrip().endswith("?"):
        ending += 0.10
    if last_tokens and last_tokens[-1] in _TRAILING_WEAK:
        ending -= 0.35
    if re.search(r"\b(and then|but anyway|to be continued)\s*$", text, re.I):
        ending -= 0.30
    if "..." in last_text[-12:] or last_text.rstrip().endswith("…"):
        ending -= 0.20
    ending_strength = _clamp01(ending)

    # scene_alignment / visual engagement
    if not scenes:
        scene_alignment = 0.5
    else:
        near_start = any(abs(point - start) <= 2.0 for point in scenes)
        inside = sum(1 for point in scenes if start < point < end)
        scene_alignment = _clamp01((0.55 if near_start else 0.0) + min(0.45, 0.15 * inside))

    audio_activity = _clamp01(_active_ratio(start, end, active_ranges))

    duration_value = float(end - start)
    closeness = _clamp01(1.0 - abs(duration_value - config.target_seconds) / max(config.target_seconds, 1.0))
    duration_suitability = _clamp01(0.4 + 0.6 * closeness)

    # prompt relevance
    prompt_info: dict[str, Any] = {
        "prompt_match": 1.0, "prompt_terms_matched": [], "prompt_intents": list(query.intents),
        "prompt_explanation": [], "prompt_relevance_norm": 0.5,
        "prompt_synonyms_matched": [], "prompt_unsupported_requests": list(query.unsupported_requests),
    }
    if query.literal_terms or query.intents:
        matched_stems = [stem for stem in query.literal_terms if stem in stem_set]
        matched_display = sorted(query.literal_terms[stem] for stem in matched_stems)
        literal_ratio = (len(matched_stems) / len(query.literal_terms)) if query.literal_terms else 0.0
        # Synonym expansion (Phase 6): partial credit only for prompt terms
        # with no literal stem match; labelled, never silently conflated.
        synonym_hits: list[str] = []
        synonym_stems: list[str] = []
        for stem_key, display in sorted(query.literal_terms.items()):
            if stem_key in stem_set:
                continue
            for expansion in query.synonym_expansions.get(stem_key, []):
                if _stem(expansion) in stem_set:
                    synonym_hits.append(f"{display} ~ {expansion}")
                    synonym_stems.append(stem_key)
                    break
        synonym_ratio = (len(set(synonym_stems)) / len(query.literal_terms)) if query.literal_terms else 0.0
        question_presence = _clamp01(min(1.0, text.count("?") * 0.6)
                                     + (0.3 if token_set & {"question", "answer", "ask"} else 0.0))
        intent_factors = {
            "hook_strength": hook_strength,
            "emotional_intensity": emotional_intensity,
            "information_value": information_value,
            "question_presence": question_presence,
        }
        intent_signals: dict[str, float] = {}
        intent_evidence: dict[str, list[str]] = {}
        for intent in query.intents:
            signal, evidence = _intent_signal(intent, stem_set, token_set, emotional_intensity, information_value, intent_factors)
            intent_signals[intent] = signal
            intent_evidence[intent] = evidence
        max_intent = max(intent_signals.values(), default=0.0)
        if query.literal_terms and query.intents:
            relevance = 0.55 * max(literal_ratio, 0.5 * synonym_ratio) + 0.45 * max_intent
            passes = literal_ratio > 0 or synonym_ratio > 0
        elif query.literal_terms:
            relevance = max(literal_ratio, 0.5 * synonym_ratio) if literal_ratio == 0 else literal_ratio
            passes = literal_ratio > 0 or synonym_ratio > 0
        else:
            relevance = max_intent
            passes = max_intent > 0
        prompt_match_value = literal_ratio if query.literal_terms else max_intent
        if query.literal_terms and literal_ratio == 0 and synonym_ratio > 0:
            prompt_match_value = 0.5 * synonym_ratio
        prompt_info.update({
            "prompt_match": round(prompt_match_value, 3),
            "prompt_terms_matched": matched_display,
            "prompt_synonyms_matched": synonym_hits,
            "prompt_relevance_norm": _clamp01(relevance),
            "_passes_prompt": passes,
            "_intent_signals": intent_signals,
            "_intent_evidence": intent_evidence,
        })
        explanation: list[str] = []
        if matched_display:
            explanation.append("matched topic terms: " + ", ".join(matched_display))
        if synonym_hits:
            explanation.append("synonym matches: " + ", ".join(synonym_hits))
        for intent in query.intents:
            evidence = intent_evidence.get(intent) or []
            if evidence:
                explanation.append(f"intent '{intent}': lexical cues {', '.join(evidence[:5])}")
            elif intent_signals.get(intent, 0.0) > 0:
                explanation.append(f"intent '{intent}': signal present in transcript delivery")
        prompt_info["prompt_explanation"] = explanation
    else:
        prompt_info["_passes_prompt"] = True

    factors = {
        "speech_density": speech_density,
        "hook_strength": hook_strength,
        "emotional_intensity": emotional_intensity,
        "information_value": information_value,
        "context_completeness": context_completeness,
        "standalone_context": standalone_context,
        "ending_strength": ending_strength,
        "scene_alignment": scene_alignment,
        "audio_activity": audio_activity,
        "duration_suitability": duration_suitability,
        "prompt_relevance": float(prompt_info["prompt_relevance_norm"]),
    }
    speakers = [unit.get("speaker") for unit in units if unit.get("speaker")]
    speaker_changes = sum(1 for prev, cur in zip(speakers, speakers[1:]) if prev != cur)
    extras = {
        "text": text,
        # Word-trigram sequence signature: near-duplicate *moments* share
        # sequences, while distinct clips about the same topic do not.
        "stem_set": {tuple(stems[i:i + 3]) for i in range(max(0, len(stems) - 2))} or {tuple(stems)},
        "speaker_labels": sorted(set(speakers)),
        "speaker_change_count": speaker_changes,
        "longest_gap_seconds": round(longest_gap, 3),
        "active_ratio": round(_active_ratio(start, end, active_ranges), 3),
    }
    return factors, prompt_info, extras


_TONES = ("informative", "entertaining", "motivational", "neutral")


def audience_weight_points() -> float:
    """Configurable audience adjustment magnitude (points, default 6)."""
    raw = os.getenv("CLIPFORGE_AUDIENCE_WEIGHT_POINTS", "").strip()
    if not raw:
        return 6.0
    try:
        value = float(raw)
    except ValueError:
        return 6.0
    if not math.isfinite(value):
        return 6.0
    return max(0.0, min(20.0, value))


def rank_candidates(segments: Iterable[Any], scenes: Sequence[float], duration: float,
                    active_ranges: Sequence[tuple[float, float]] | None = None,
                    prompt: str | None = None,
                    weights: Mapping[str, float] | None = None,
                    min_seconds: float | None = None, max_seconds: float | None = None,
                    target_seconds: float | None = None, max_clips: int | None = None
                    , audience: str | None = None, tone: str | None = None,
                    aspect_ratio: str | None = None
                    ) -> list[dict[str, Any]]:
    """Generate, score and deterministically rank highlight candidates.

    Windows are contiguous sentence units. Short sources relax the minimum
    clip length. Ranking is score-descending with deterministic tie-breaks;
    selection then suppresses temporal overlaps and near-duplicate
    transcripts (token Jaccard >= 0.85), and returns clips in time order.

    Phase 6: optional ``audience``/``tone``/``aspect_ratio``. Audience never
    changes the Phase 1 ``score`` field; its adjustment (reported separately
    as ``audience_adjustment``) only influences selection order, and is 0
    when no audience is given, preserving legacy behaviour exactly.
    """
    duration_value = _finite_float(duration)
    if duration_value is None or duration_value <= 0:
        return []
    # Import here to avoid a module-load cycle (intelligence imports helpers
    # from this module).
    from renderer.intelligence import AUDIENCES, build_clip_intelligence
    if audience is not None and audience not in AUDIENCES:
        return []
    if tone is not None and tone not in _TONES:
        return []
    if aspect_ratio is not None and aspect_ratio not in ("9:16", "1:1", "16:9"):
        return []
    try:
        validate_clip_config(min_seconds, max_seconds, target_seconds, max_clips)
        resolved_weights = load_score_weights(weights)
    except ValueError:
        return []
    config = resolve_selection_config(duration_value, min_seconds, max_seconds, target_seconds, max_clips)
    effective_min = config.min_seconds
    if duration_value < effective_min:
        effective_min = max(2.0, min(duration_value * 0.6, config.min_seconds))
    effective_max = min(config.max_seconds, duration_value) if duration_value >= config.min_seconds else duration_value
    if effective_max < effective_min:
        effective_max = duration_value
    effective_config = SelectionConfig(
        min_seconds=effective_min, max_seconds=effective_max,
        target_seconds=max(effective_min, min(effective_max, config.target_seconds)),
        max_clips=config.max_clips,
    )

    units = normalize_segments(segments, duration_value)
    if not units:
        return []
    valid_scenes = sorted(point for point in (_finite_float(scene) for scene in (scenes or []))
                         if point is not None and 0.0 <= point <= duration_value)
    valid_ranges = [(lo, hi) for lo, hi in (active_ranges or [])
                    if math.isfinite(lo) and math.isfinite(hi) and hi > lo]
    query = parse_prompt(prompt)
    points = normalized_weights(resolved_weights)

    candidates: list[dict[str, Any]] = []
    for left in range(len(units)):
        first_start = float(units[left]["start"])
        for right in range(left, len(units)):
            unit = units[right]
            if float(unit["end"]) - first_start > effective_max:
                break
            if right > left and float(unit["start"]) - float(units[right - 1]["end"]) > 3.0:
                break  # do not build a clip across a long silence/gap
            window_units = units[left:right + 1]
            # Boundary snapping: small pads, never bleeding into neighbours.
            start = max(0.0, first_start - 0.3)
            if left > 0 and start < float(units[left - 1]["end"]):
                start = first_start
            start = max(0.0, min(start, first_start))
            end = min(duration_value, float(unit["end"]) + 0.4)
            if right + 1 < len(units) and end > float(units[right + 1]["start"]):
                end = float(unit["end"])
            if end - start > effective_max and end > float(unit["end"]):
                end = float(unit["end"])
            if end - start < effective_min or float(unit["end"]) - first_start > effective_max:
                continue
            start_r = round(start, 3)
            end_r = round(end, 3)
            if end_r <= start_r or end_r > duration_value:
                continue
            factors, prompt_info, extras = _score_window(
                window_units, start_r, end_r, valid_scenes, valid_ranges, query, effective_config)
            if not prompt_info.get("_passes_prompt", True):
                continue
            contributions = {name: round(points[name] * factors[name], 2) for name in FACTOR_NAMES}
            score = round(min(100.0, sum(contributions.values())), 1)
            reasons = [name.replace("_", " ") for name in FACTOR_NAMES
                       if factors[name] >= 0.7]
            reasons.sort(key=lambda name: (-contributions[name.replace(" ", "_")], name))
            strongest = reasons[:3]
            explanation = (
                f"Score {score}/100" + (f"; strongest signals: {', '.join(strongest)}" if strongest else "")
                + f". {SCORE_DISCLAIMER}"
            )
            caption_items: list[dict[str, Any]] = []
            for win_unit in window_units:
                if win_unit.get("words"):
                    for word in win_unit["words"]:
                        ws, we = float(word["start"]), float(word["end"])
                        if we > start_r and ws < end_r:
                            caption_items.append({
                                "start": round(max(0.0, ws - start_r), 3),
                                "end": round(max(0.0, min(end_r, we) - start_r), 3),
                                "text": str(word["text"]),
                            })
                else:
                    caption_items.append({
                        "start": round(max(0.0, float(win_unit["start"]) - start_r), 3),
                        "end": round(max(0.0, min(end_r, float(win_unit["end"])) - start_r), 3),
                        "text": str(win_unit["text"]),
                    })
            caption_items = [item for item in caption_items if item["end"] > item["start"]]
            intelligence = build_clip_intelligence(
                text=extras["text"],
                factors=factors,
                first_text=str(window_units[0]["text"]) if window_units else "",
                last_text=str(window_units[-1]["text"]) if window_units else "",
                longest_gap=float(extras["longest_gap_seconds"]),
                has_word_timestamps=any(bool(unit.get("words")) for unit in window_units),
                has_speakers=bool(extras["speaker_labels"]),
                has_speaker_changes=int(extras["speaker_change_count"]) > 0,
                has_scenes=bool(valid_scenes),
                speaker_labels=extras["speaker_labels"],
                speaker_change_count=int(extras["speaker_change_count"]),
                aspect_ratio=aspect_ratio,
                duration=round(end_r - start_r, 2),
            )
            if audience is not None:
                audience_score = float(intelligence["audience_scores"].get(audience, 0.0))
                audience_adjustment = round(audience_weight_points() * (audience_score - 0.5) * 2.0, 2)
            else:
                audience_adjustment = 0.0
            candidates.append({
                "start": start_r, "end": end_r,
                "duration": round(end_r - start_r, 2),
                "score": score, "virality_score": score,
                "score_factors": contributions,
                "score_factor_details": {
                    name: {"normalized": round(factors[name], 4),
                           "weight": points[name],
                           "contribution": contributions[name]}
                    for name in FACTOR_NAMES
                },
                "score_reasons": reasons,
                "score_explanation": explanation,
                "prompt_match": prompt_info["prompt_match"],
                "prompt_terms_matched": prompt_info["prompt_terms_matched"],
                "prompt_synonyms_matched": prompt_info.get("prompt_synonyms_matched", []),
                "prompt_unsupported_requests": prompt_info.get("prompt_unsupported_requests", []),
                "prompt_intents": prompt_info["prompt_intents"],
                "prompt_explanation": prompt_info["prompt_explanation"],
                "active_ratio": extras["active_ratio"],
                "speaker_labels": extras["speaker_labels"],
                "speaker_change_count": extras["speaker_change_count"],
                "longest_gap_seconds": extras["longest_gap_seconds"],
                "transcript": extras["text"][:3000],
                "captions": caption_items,
                "intelligence": intelligence,
                "confidence": intelligence["confidence"],
                "audience": audience,
                "audience_adjustment": audience_adjustment,
                "tone": tone,
                "_stem_set": extras["stem_set"],
                "_prompt_relevance_norm": factors["prompt_relevance"],
                "_rank_score": round(score + audience_adjustment, 4),
            })

    candidates.sort(key=lambda item: (-item["_rank_score"], -item["score"], -item["_prompt_relevance_norm"],
                                      item["start"], item["end"], item["transcript"]))
    selected: list[dict[str, Any]] = []
    for candidate in candidates:
        duplicate = False
        for chosen in selected:
            if candidate["start"] < chosen["end"] and candidate["end"] > chosen["start"]:
                duplicate = True
                break
            a, b = candidate["_stem_set"], chosen["_stem_set"]
            if a and b:
                jaccard = len(a & b) / len(a | b)
                if jaccard >= 0.85:
                    duplicate = True
                    break
        if duplicate:
            continue
        selected.append(candidate)
        if len(selected) >= effective_config.max_clips:
            break
    for candidate in selected:
        candidate.pop("_stem_set", None)
        candidate.pop("_prompt_relevance_norm", None)
        candidate.pop("_rank_score", None)
    return sorted(selected, key=lambda item: (item["start"], item["end"], item["transcript"]))
