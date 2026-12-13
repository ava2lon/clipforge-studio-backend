"""Phase 7 professional-production planning: pure, dependency-free helpers.

Editing presets, contextual B-roll suggestions, pause-cut computation and
caption/placement remapping, emphasis zooms and callouts. No I/O, no media
decoding: pipeline/jobs glue supplies detected signals (captions, topics,
scene times, staged asset metadata) and this module decides placements.

Licensing rule: external assets must declare a licence; without one they are
skipped with a recorded reason, never silently used. User-uploaded assets are
labelled as such (licence unverified) rather than assumed licensed.
"""
from __future__ import annotations

import math
import re
from typing import Any, Mapping, Sequence

from renderer.highlights import _HOOK_LEXICON, _stem, _tokens

# --------------------------------------------------------------------------
# Editing presets
# --------------------------------------------------------------------------

EDITING_PRESETS: dict[str, dict[str, Any]] = {
    "podcast": {
        "label": "Podcast", "caption_style": "karaoke", "caption_position": "bottom",
        "transition": "fade", "transition_duration": 0.4, "audio_cleanup": True,
        "audio_loudness_target": -16.0, "audio_noise_reduction": True,
        "zoom_intensity": 0.15, "callouts_enabled": False, "remove_pauses": True,
    },
    "interview": {
        "label": "Interview", "caption_style": "bold", "caption_position": "bottom",
        "transition": "none", "transition_duration": 0.0, "audio_cleanup": True,
        "audio_loudness_target": -16.0, "audio_noise_reduction": True,
        "zoom_intensity": 0.10, "callouts_enabled": True, "remove_pauses": False,
    },
    "educational": {
        "label": "Educational", "caption_style": "karaoke", "caption_position": "bottom",
        "transition": "fade", "transition_duration": 0.3, "audio_cleanup": True,
        "audio_loudness_target": -16.0, "audio_noise_reduction": True,
        "zoom_intensity": 0.25, "callouts_enabled": True, "remove_pauses": True,
    },
    "documentary": {
        "label": "Documentary", "caption_style": "minimal", "caption_position": "bottom",
        "transition": "fade", "transition_duration": 0.8, "audio_cleanup": True,
        "audio_loudness_target": -18.0, "audio_noise_reduction": True,
        "zoom_intensity": 0.20, "callouts_enabled": True, "remove_pauses": False,
    },
    "business": {
        "label": "Business", "caption_style": "bold", "caption_position": "bottom",
        "transition": "fade", "transition_duration": 0.3, "audio_cleanup": True,
        "audio_loudness_target": -16.0, "audio_noise_reduction": True,
        "zoom_intensity": 0.35, "callouts_enabled": True, "remove_pauses": True,
    },
    "entertainment": {
        "label": "Entertainment", "caption_style": "karaoke", "caption_position": "bottom",
        "transition": "fade", "transition_duration": 0.25, "audio_cleanup": True,
        "audio_loudness_target": -14.0, "audio_noise_reduction": True,
        "zoom_intensity": 0.55, "callouts_enabled": True, "remove_pauses": True,
    },
    "fast-paced": {
        "label": "Fast-paced social", "caption_style": "bold", "caption_position": "bottom",
        "transition": "fade", "transition_duration": 0.15, "audio_cleanup": True,
        "audio_loudness_target": -14.0, "audio_noise_reduction": True,
        "zoom_intensity": 0.70, "callouts_enabled": True, "remove_pauses": True,
    },
}

# Legacy defaults a setting holds when the caller did not choose it. A preset
# fills only fields still at their default; explicit non-default values win.
SETTING_DEFAULTS: dict[str, Any] = {
    "caption_style": "karaoke", "caption_position": "bottom",
    "transition": "none", "transition_duration": 0.5,
    "audio_cleanup": None, "audio_loudness_target": -16.0,
    "audio_noise_reduction": True, "zoom_intensity": 0.0,
    "callouts_enabled": False, "remove_pauses": False,
}
_PRESET_MANAGED_KEYS = tuple(SETTING_DEFAULTS.keys())


def list_editing_presets() -> list[dict[str, Any]]:
    return [{"id": name, **params} for name, params in EDITING_PRESETS.items()]


def validate_editing_preset(name: Any) -> str | None:
    if name is None:
        return None
    if not isinstance(name, str) or name not in EDITING_PRESETS:
        raise ValueError(f"editing_preset must be one of {sorted(EDITING_PRESETS)} or null")
    return name


def apply_editing_preset(settings: dict[str, Any]) -> dict[str, Any]:
    """Fill default-valued managed fields from the named preset (in place)."""
    name = validate_editing_preset(settings.get("editing_preset"))
    settings["editing_preset"] = name
    if name is None:
        return settings
    preset = EDITING_PRESETS[name]
    for key in _PRESET_MANAGED_KEYS:
        if settings.get(key, SETTING_DEFAULTS[key]) == SETTING_DEFAULTS[key]:
            settings[key] = preset[key]
    if settings.get("transition") == "fade" and float(settings.get("transition_duration", 0.5)) <= 0:
        settings["transition_duration"] = preset["transition_duration"]
    return settings


# --------------------------------------------------------------------------
# Settings validation
# --------------------------------------------------------------------------

def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _require_bool(settings: Mapping[str, Any], key: str, default: bool) -> bool:
    value = settings.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be true or false")
    return value


def validate_production_settings(settings: dict[str, Any], trim_duration: float) -> dict[str, Any]:
    """Validate/normalize Phase 7 production fields in ``settings`` (in place)."""
    apply_editing_preset(settings)
    zoom = _finite(settings.get("zoom_intensity", 0.0))
    if zoom is None or not 0.0 <= zoom <= 1.0:
        raise ValueError("zoom_intensity must be between 0 and 1")
    settings["zoom_intensity"] = float(zoom)
    settings["callouts_enabled"] = _require_bool(settings, "callouts_enabled", False)
    settings["remove_pauses"] = _require_bool(settings, "remove_pauses", False)
    settings["audio_clarity"] = _require_bool(settings, "audio_clarity", False)
    for key, limit in (("callout_text", 80), ("brand_intro_text", 60), ("brand_outro_text", 60)):
        value = settings.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > limit):
            raise ValueError(f"{key} must be a string of at most {limit} characters")
        settings[key] = value.strip() if isinstance(value, str) and value.strip() else None
    intro_seconds = settings.get("brand_intro_seconds")
    outro_seconds = settings.get("brand_outro_seconds")
    for key, value in (("brand_intro_seconds", intro_seconds), ("brand_outro_seconds", outro_seconds)):
        if value is not None:
            parsed = _finite(value)
            if parsed is None or not 0.0 <= parsed <= 3.0:
                raise ValueError(f"{key} must be between 0 and 3 seconds")
            settings[key] = float(parsed)
    intro_dur = float(settings["brand_intro_seconds"]) if settings.get("brand_intro_seconds") is not None else (1.2 if settings.get("brand_intro_text") else 0.0)
    outro_dur = float(settings["brand_outro_seconds"]) if settings.get("brand_outro_seconds") is not None else (1.5 if settings.get("brand_outro_text") else 0.0)
    settings["brand_intro_seconds_resolved"] = round(intro_dur, 3)
    settings["brand_outro_seconds_resolved"] = round(outro_dur, 3)
    if intro_dur + outro_dur >= max(0.25, trim_duration - 1.0) and (intro_dur or outro_dur):
        raise ValueError("Intro/outro cards must leave at least 1 second of clip content")
    volume = _finite(settings.get("music_volume", 0.25))
    if volume is None or not 0.0 <= volume <= 1.0:
        raise ValueError("music_volume must be between 0 and 1")
    settings["music_volume"] = float(volume)
    settings["music_ducking"] = _require_bool(settings, "music_ducking", True)
    for key in ("music_fade_in_seconds", "music_fade_out_seconds"):
        parsed = _finite(settings.get(key, 0.5))
        if parsed is None or not 0.0 <= parsed <= 3.0:
            raise ValueError(f"{key} must be between 0 and 3 seconds")
        settings[key] = float(parsed)
    return settings


# --------------------------------------------------------------------------
# Contextual B-roll suggestions
# --------------------------------------------------------------------------

def _asset_terms(asset: Mapping[str, Any]) -> set[str]:
    terms: set[str] = set()
    for phrase in asset.get("keywords") or []:
        terms.update(_tokens(str(phrase)))
    for topic in asset.get("topics") or []:
        terms.update(_tokens(str(topic)))
    return {term for term in terms if len(term) >= 3}


def suggest_broll_with_reasons(
    captions: Sequence[Mapping[str, Any]],
    assets: Sequence[Mapping[str, Any]],
    *,
    topics: Sequence[str] | None = None,
    scenes: Sequence[float] | None = None,
    duration: float = 0.0,
    max_placements: int = 4,
) -> dict[str, Any]:
    """Match assets to caption moments by stems/topics; snap to scene cuts.

    Returns {"suggestions": [...], "skipped": [{asset_index, reason}]}.
    Suggestions are in caption/clip coordinates with explanations; licensing
    gate: external assets without a licence declaration are skipped.
    """
    topic_stems = {_stem(t) for t in (topics or [])}
    scene_points = sorted(float(s) for s in (scenes or []) if math.isfinite(float(s)))
    norm_captions = []
    for item in captions or []:
        try:
            start, end = float(item.get("start", 0)), float(item.get("end", 0))
        except (TypeError, ValueError):
            continue
        if end > start:
            norm_captions.append((start, end, str(item.get("text", ""))))
    suggestions: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    taken: list[tuple[float, float]] = []
    for asset in assets or []:
        asset_index = asset.get("asset_index")
        source = str(asset.get("source") or "user-upload")
        licence = asset.get("license")
        if source == "external" and not (isinstance(licence, str) and licence.strip()):
            skipped.append({"asset_index": asset_index,
                            "reason": "External asset has no licence declaration; not used"})
            continue
        terms = _asset_terms(asset)
        if not terms:
            skipped.append({"asset_index": asset_index,
                            "reason": "Asset declares no keywords or topics to match"})
            continue
        term_stems = {_stem(t) for t in terms}
        best: tuple[float, float, float, str, list[str]] | None = None  # score,start,end,text,matched
        for start, end, text in norm_captions:
            stems = {_stem(t) for t in _tokens(text)}
            matched = sorted(term_stems & stems)
            if not matched:
                continue
            topic_hit = len(topic_stems & stems & term_stems)
            score = len(matched) + 0.5 * topic_hit
            if best is None or score > best[0]:
                best = (score, start, end, text, matched)
        if best is None:
            skipped.append({"asset_index": asset_index,
                            "reason": "No caption moment matches the asset keywords/topics"})
            continue
        _score, cap_start, _cap_end, cap_text, matched = best
        asset_duration = _finite(asset.get("duration")) or 3.0
        if asset_duration < 1.2:
            skipped.append({"asset_index": asset_index,
                            "reason": "Asset is too short for a B-roll overlay (minimum 1.2 seconds)"})
            continue
        overlay = max(1.2, min(5.0, asset_duration))
        start = max(0.0, cap_start - 0.35)
        scene_aligned = False
        for point in scene_points:
            if abs(point - start) <= 0.6 and point >= 0:
                start = float(point)
                scene_aligned = True
                break
        end = start + overlay
        if duration and end > duration:
            end = float(duration)
            if end - start < 1.2:
                skipped.append({"asset_index": asset_index,
                                "reason": "Matching moment is too close to the clip end"})
                continue
        if any(start < used_end and end > used_start for used_start, used_end in taken):
            skipped.append({"asset_index": asset_index,
                            "reason": "Best matching moment overlaps an already suggested placement"})
            continue
        taken.append((start, end))
        suggestions.append({
            "asset_index": asset_index,
            "start": round(start, 3),
            "end": round(end, 3),
            "duration": round(end - start, 3),
            "source_start": 0.0,
            "matched_terms": matched,
            "matched_caption": " ".join(cap_text.split())[:160],
            "explanation": (f"Keywords {', '.join(matched)} appear in the transcript at this moment"
                            + ("; start snapped to a scene boundary" if scene_aligned else "")),
            "scene_aligned": scene_aligned,
            "source": source,
            "license": licence if isinstance(licence, str) and licence.strip() else "user-uploaded (licence unverified)",
        })
        if len(suggestions) >= max_placements:
            break
    suggestions.sort(key=lambda item: item["start"])
    return {"suggestions": suggestions, "skipped": skipped}


# --------------------------------------------------------------------------
# Pause cuts + remapping
# --------------------------------------------------------------------------

def compute_pause_cuts(captions: Sequence[Mapping[str, Any]], trim_start: float,
                       trim_end: float, *, min_pause: float = 1.2,
                       max_removed_ratio: float = 0.30) -> list[dict[str, float]]:
    """Internal caption gaps >= min_pause become cuts (0.25s padding kept)."""
    span = max(0.0, float(trim_end) - float(trim_start))
    if span <= 0:
        return []
    ordered = sorted(
        (float(c["start"]), float(c["end"])) for c in captions or []
        if float(c.get("end", 0)) > float(c.get("start", 0)))
    candidates: list[dict[str, float]] = []
    for (_ps, prev_end), (next_start, _ne) in zip(ordered, ordered[1:]):
        if next_start - prev_end < min_pause:
            continue
        cut_start = prev_end + 0.25
        cut_end = next_start - 0.25
        if cut_end - cut_start < 0.3:
            continue
        cut_start = max(cut_start, float(trim_start))
        cut_end = min(cut_end, float(trim_end))
        if cut_end - cut_start >= 0.3:
            candidates.append({"start": round(cut_start, 3), "end": round(cut_end, 3),
                               "removed_seconds": round(cut_end - cut_start, 3)})
    max_removed = span * max_removed_ratio
    kept: list[dict[str, float]] = []
    removed = 0.0
    for cand in sorted(candidates, key=lambda c: -c["removed_seconds"]):
        if removed + cand["removed_seconds"] <= max_removed:
            kept.append(cand)
            removed += cand["removed_seconds"]
    return sorted(kept, key=lambda c: c["start"])


def _offset_before(t: float, cuts: Sequence[Mapping[str, Any]]) -> float:
    removed = 0.0
    for cut in cuts:
        cs, ce = float(cut["start"]), float(cut["end"])
        if t >= ce:
            removed += ce - cs
        elif t > cs:
            removed += t - cs
    return removed


def remap_point(t: float, cuts: Sequence[Mapping[str, Any]], trim_start: float) -> float:
    """Map an original-clip timestamp to pause-cut trimmed-output time."""
    return round(max(0.0, float(t) - float(trim_start) - _offset_before(float(t), cuts)), 3)


def remap_captions(captions: Sequence[Mapping[str, Any]], cuts: Sequence[Mapping[str, Any]],
                   trim_start: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in captions or []:
        start, end = float(item["start"]), float(item["end"])
        new_start = remap_point(start, cuts, trim_start)
        new_end = remap_point(end, cuts, trim_start)
        if new_end - new_start < 0.05:
            continue
        out.append({"start": new_start, "end": new_end, "text": str(item.get("text", ""))})
    return out


def remap_placements(placements: Sequence[Mapping[str, Any]], cuts: Sequence[Mapping[str, Any]],
                     trim_start: float, *, input_is_trimmed: bool = True) -> list[dict[str, Any]]:
    """Remap placements; trimmed-input starts are converted to clip coords first."""
    out: list[dict[str, Any]] = []
    for item in placements or []:
        start = float(item["start"]) + (float(trim_start) if input_is_trimmed else 0.0)
        if "end" in item:
            end = float(item["end"]) + (float(trim_start) if input_is_trimmed else 0.0)
        else:
            end = start + float(item.get("duration", 0))
        new_start, new_end = remap_point(start, cuts, trim_start), remap_point(end, cuts, trim_start)
        if new_end - new_start < 0.25:
            continue
        entry = dict(item)
        entry["start"] = new_start
        entry["end"] = new_end
        entry["duration"] = round(new_end - new_start, 3)
        out.append(entry)
    return sorted(out, key=lambda e: e["start"])


def remap_keyframes(keyframes: Sequence[Mapping[str, Any]], cuts: Sequence[Mapping[str, Any]],
                    trim_start: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in keyframes or []:
        t = float(item.get("time", 0))
        if any(float(c["start"]) < t < float(c["end"]) for c in cuts):
            continue
        out.append({**dict(item), "time": remap_point(t, cuts, trim_start)})
    return out


def kept_segments(trim_start: float, trim_end: float,
                  cuts: Sequence[Mapping[str, Any]]) -> list[tuple[float, float]]:
    segments: list[tuple[float, float]] = []
    cursor = float(trim_start)
    for cut in sorted(cuts, key=lambda c: float(c["start"])):
        cs, ce = float(cut["start"]), float(cut["end"])
        if cs > cursor:
            segments.append((round(cursor, 3), round(min(cs, trim_end), 3)))
        cursor = max(cursor, ce)
    if cursor < trim_end:
        segments.append((round(cursor, 3), round(float(trim_end), 3)))
    return [(s, e) for s, e in segments if e - s >= 0.1]


def build_pause_cut_filter(trim_start: float, trim_end: float,
                           cuts: Sequence[Mapping[str, Any]]) -> str | None:
    """FFmpeg filter_complex keeping kept_segments; None when no cuts."""
    segments = kept_segments(trim_start, trim_end, cuts)
    if not segments or len(segments) == len(kept_segments(trim_start, trim_end, [])):
        return None
    parts: list[str] = []
    for i, (s, e) in enumerate(segments):
        parts.append(f"[0:v]trim=start={s}:end={e},setpts=PTS-STARTPTS[v{i}]")
        parts.append(f"[0:a]atrim=start={s}:end={e},asetpts=PTS-STARTPTS[a{i}]")
    labels = "".join(f"[v{i}][a{i}]" for i in range(len(segments)))
    parts.append(f"{labels}concat=n={len(segments)}:v=1:a=1[vout][aout]")
    return ";".join(parts)


# --------------------------------------------------------------------------
# Emphasis zooms + callouts
# --------------------------------------------------------------------------

_HOOK_STEMS = {_stem(t) for t in _HOOK_LEXICON}


def zoom_segments_for_captions(captions: Sequence[Mapping[str, Any]], intensity: float,
                               *, max_segments: int = 12) -> list[dict[str, Any]]:
    """Zoom windows on emphasis words: digits, ALL-CAPS, hook lexicon, '!'. """
    if intensity <= 0:
        return []
    scale = round(1.0 + 0.20 * max(0.0, min(1.0, float(intensity))), 3)
    out: list[dict[str, Any]] = []
    for item in captions or []:
        text = str(item.get("text", ""))
        words = text.split()
        emphasis = None
        for word in words:
            clean = word.strip(".,!?\"'")
            if (any(ch.isdigit() for ch in clean)
                    or (len(clean) >= 3 and clean.isupper())
                    or _stem(clean.lower()) in _HOOK_STEMS):
                emphasis = clean
                break
        if emphasis is None and "!" in text:
            emphasis = words[-1].strip(".,!?") if words else "!"
        if emphasis:
            out.append({"start": round(float(item["start"]), 3), "end": round(float(item["end"]), 3),
                        "scale": scale, "reason": emphasis})
    merged: list[dict[str, Any]] = []
    for seg in out:
        if merged and seg["start"] <= merged[-1]["end"] + 0.3:
            merged[-1]["end"] = max(merged[-1]["end"], seg["end"])
        else:
            merged.append(dict(seg))
    return merged[:max_segments]


def callout_windows(text: str | None, duration: float) -> list[dict[str, Any]]:
    clean = " ".join(str(text or "").split())[:80]
    if not clean or duration < 2.0:
        return []
    return [{"start": 0.3, "end": round(min(3.4, duration * 0.35), 3), "text": clean}]


def suggest_callout_text(intelligence: Mapping[str, Any] | None,
                         generated_metadata: Mapping[str, Any] | None) -> str | None:
    """Opening lower-third text: generated title, else top topic, else None."""
    if generated_metadata and generated_metadata.get("title"):
        return " ".join(str(generated_metadata["title"]).split())[:80]
    topics = ((intelligence or {}).get("topics") or []) if intelligence else []
    if topics:
        return " ".join(str(t) for t in topics[:3])[:80]
    return None
