"""Phase 2 rendering configuration: pure, validated, dependency-free helpers.

This module is the single validated source for aspect-ratio dimensions,
frame-rate snapping, crop maths, caption/audio/transition/B-roll settings,
and active-subject tracking.  It has no I/O so every rule can be unit-tested
without FFmpeg, OpenCV or Remotion.  Pipeline/jobs glue code calls these
validators before any render starts.
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

ASPECT_DIMENSIONS: dict[str, tuple[int, int]] = {
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "16:9": (1920, 1080),
}

STANDARD_FPS = (24.0, 25.0, 30.0, 48.0, 50.0, 60.0)
DEFAULT_FPS = 30.0
MIN_FPS = 12.0
MAX_FPS = 60.0

HEX_COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")

CAPTION_FONT_SCALE_MIN = 0.7
CAPTION_FONT_SCALE_MAX = 1.6
LOUDNESS_MIN = -24.0
LOUDNESS_MAX = -9.0
TRANSITION_MAX_SECONDS = 1.5
MAX_BROLL_PLACEMENTS = 8

# Fraction of output height kept clear below bottom captions, per aspect
# ratio.  Mirrored in remotion/src/Composition.tsx (CaptionOverlay).
CAPTION_BOTTOM_OFFSETS: dict[str, float] = {"9:16": 0.15, "1:1": 0.10, "16:9": 0.08}


def aspect_dimensions(aspect_ratio: str) -> tuple[int, int]:
    try:
        return ASPECT_DIMENSIONS[aspect_ratio]
    except (KeyError, TypeError) as exc:
        raise ValueError("Aspect ratio must be one of 9:16, 1:1, or 16:9") from exc


def caption_bottom_offset(aspect_ratio: str) -> float:
    return CAPTION_BOTTOM_OFFSETS.get(aspect_ratio, 0.12)


def snap_fps(value: Any) -> float:
    """Snap a probed frame rate to a standard rate, tolerating 29.97/23.976 etc."""
    try:
        fps = float(value)
    except (TypeError, ValueError):
        return DEFAULT_FPS
    if not math.isfinite(fps) or fps <= 0:
        return DEFAULT_FPS
    for standard in STANDARD_FPS:
        if abs(fps - standard) <= max(0.75, standard * 0.02):
            return standard
    return float(min(MAX_FPS, max(MIN_FPS, round(fps))))


def clamp01(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


def crop_position_percent(focus_x: float, focus_y: float, source_width: int,
                          source_height: int, output_width: int,
                          output_height: int) -> tuple[float, float]:
    """Mirror the Remotion ``cropPosition`` maths (object-fit: cover, no distortion)."""
    if source_width <= 0 or source_height <= 0 or output_width <= 0 or output_height <= 0:
        return (50.0, 50.0)
    source_aspect = source_width / source_height
    output_aspect = output_width / output_height
    x = 50.0
    y = 50.0
    if source_aspect > output_aspect + 0.001:
        x = min(100.0, max(0.0, ((focus_x * source_aspect - output_aspect / 2)
                                  / (source_aspect - output_aspect)) * 100))
    elif source_aspect < output_aspect - 0.001:
        overflow_ratio = output_aspect / source_aspect
        y = min(100.0, max(0.0, ((focus_y * overflow_ratio - 0.5)
                                  / (overflow_ratio - 1)) * 100))
    return (round(x, 2), round(y, 2))


def _as_finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def validate_hex_color(value: Any, *, allow_transparent: bool = False) -> str:
    if allow_transparent and isinstance(value, str) and value.lower() == "transparent":
        return "transparent"
    if isinstance(value, str) and HEX_COLOR_PATTERN.fullmatch(value):
        return value
    suffix = " or 'transparent'" if allow_transparent else ""
    raise ValueError(f"Caption color must be a six-digit HEX color{suffix}")


def validate_caption_settings(caption_font_scale: Any = None,
                              caption_text_color: Any = None,
                              caption_background_color: Any = None
                              ) -> tuple[float, str | None, str | None]:
    """Validate caption presentation settings; None colours keep the template palette."""
    if caption_font_scale is None:
        scale = 1.0
    else:
        parsed = _as_finite_number(caption_font_scale)
        if parsed is None:
            raise ValueError("caption_font_scale must be a number")
        scale = parsed
    if not CAPTION_FONT_SCALE_MIN <= scale <= CAPTION_FONT_SCALE_MAX:
        raise ValueError(
            f"caption_font_scale must be between {CAPTION_FONT_SCALE_MIN} and {CAPTION_FONT_SCALE_MAX}")
    text_color = None if caption_text_color is None else validate_hex_color(caption_text_color)
    background_color = (None if caption_background_color is None
                        else validate_hex_color(caption_background_color, allow_transparent=True))
    return scale, text_color, background_color


def build_audio_filters(loudness_target: float = -16.0, noise_reduction: bool = True,
                        clarity: bool = False) -> str:
    """Build the FFmpeg audio chain; defaults reproduce the pre-Phase-2 chain exactly.

    ``clarity`` adds a modest presence-band EQ for speech intelligibility;
    with it off the returned chain is byte-identical to the legacy chain.
    """
    parsed = _as_finite_number(loudness_target)
    if parsed is None:
        raise ValueError("audio_loudness_target must be a number")
    if not LOUDNESS_MIN <= parsed <= LOUDNESS_MAX:
        raise ValueError(
            f"audio_loudness_target must be between {LOUDNESS_MIN:g} and {LOUDNESS_MAX:g} LUFS")
    parts = ["aresample=48000", "highpass=f=80", "lowpass=f=12000"]
    if noise_reduction:
        parts.append("afftdn=nr=10:nf=-25:tn=1")
    if clarity:
        if not isinstance(clarity, bool):
            raise ValueError("audio_clarity must be true or false")
        parts.append("equalizer=f=3000:width_type=o:width=1.2:g=4")
        parts.append("equalizer=f=5000:width_type=o:width=1.2:g=3")
    parts.append(f"loudnorm=I={parsed:g}:TP=-1.5:LRA=11")
    return ",".join(parts)


def build_music_mix_filter(*, duration: float, music_volume: float = 0.25,
                           ducking: bool = True, fade_in: float = 0.5,
                           fade_out: float = 0.5) -> str:
    """filter_complex mixing input 1 (music) under input 0 (speech/video).

    With ducking, the speech signal sidechains the music (sidechaincompress)
    so narration stays intelligible; without it a plain amix is used. Music
    loops and is trimmed to ``duration`` with fade in/out. Output labels are
    [vout] (video passed through) and [aout] (mixed audio).
    """
    dur = _as_finite_number(duration)
    vol = _as_finite_number(music_volume)
    fi = _as_finite_number(fade_in)
    fo = _as_finite_number(fade_out)
    if dur is None or dur <= 0:
        raise ValueError("music mix duration must be positive")
    if vol is None or not 0.0 <= vol <= 1.0:
        raise ValueError("music_volume must be between 0 and 1")
    if fi is None or not 0.0 <= fi <= 3.0:
        raise ValueError("music_fade_in_seconds must be between 0 and 3")
    if fo is None or not 0.0 <= fo <= 3.0:
        raise ValueError("music_fade_out_seconds must be between 0 and 3")
    if not isinstance(ducking, bool):
        raise ValueError("music_ducking must be true or false")
    fade_out_start = max(0.0, dur - fo)
    music_chain = (
        f"[1:a]aloop=loop=-1:size=2e9,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
        f"afade=t=in:st=0:d={fi:.3f},afade=t=out:st={fade_out_start:.3f}:d={fo:.3f},"
        f"volume={vol:g}[music]")
    if ducking:
        return ("[0:v]null[vout];[0:a]asplit=2[voice][sc];" + music_chain + ";"
                "[music][sc]sidechaincompress=threshold=0.03:ratio=8:attack=200:release=500[ducked];"
                "[voice][ducked]amix=inputs=2:duration=first:normalize=0[aout]")
    return ("[0:v]null[vout];" + music_chain + ";"
            "[0:a][music]amix=inputs=2:duration=first:normalize=0[aout]")


def validate_transition_options(transition: Any, duration: Any,
                                clip_duration: float | None = None) -> float:
    """Validate a fade; a fade may not exceed half the clip (Remotion clamps there)."""
    if transition not in {"none", "fade"}:
        raise ValueError("Transition must be none or fade")
    parsed = _as_finite_number(duration)
    if parsed is None or not 0.0 <= parsed <= TRANSITION_MAX_SECONDS:
        raise ValueError("Transition duration must be between 0 and 1.5 seconds")
    if transition == "fade" and clip_duration is not None and parsed > clip_duration / 2:
        raise ValueError("Transition duration must not exceed half the clip duration")
    return 0.0 if transition == "none" else float(parsed)


def validate_broll_placements(placements: Any, trim_duration: float,
                              asset_durations: dict[int, float | None] | None = None
                              ) -> list[dict[str, Any]] | None:
    """Validate explicit B-roll placements in trimmed-output coordinates.

    ``None`` means "use the automatic manifest placements"; ``[]`` disables
    B-roll.  ``asset_durations`` maps asset_index to probed duration (or None
    when probing was unavailable) and is enforced only when known.
    """
    if placements is None:
        return None
    if not isinstance(placements, list):
        raise ValueError("broll_placements must be a list or null")
    if len(placements) > MAX_BROLL_PLACEMENTS:
        raise ValueError(f"A maximum of {MAX_BROLL_PLACEMENTS} B-roll placements is allowed")
    normalized: list[dict[str, Any]] = []
    for item in placements:
        if not isinstance(item, dict):
            raise ValueError("Each B-roll placement must be an object")
        asset_index = item.get("asset_index")
        if isinstance(asset_index, bool) or not isinstance(asset_index, int) or asset_index < 0:
            raise ValueError("B-roll asset_index must be a non-negative integer")
        start = _as_finite_number(item.get("start"))
        end = _as_finite_number(item.get("end"))
        source_start = _as_finite_number(item.get("source_start", 0.0))
        if start is None or end is None or source_start is None:
            raise ValueError("B-roll start, end and source_start must be numbers")
        if start < 0 or end <= start:
            raise ValueError("B-roll placement end must be after its start")
        if end > trim_duration + 1e-9:
            raise ValueError("B-roll placement must end within the trimmed clip")
        if source_start < 0:
            raise ValueError("B-roll source_start must not be negative")
        asset_duration = (asset_durations or {}).get(asset_index)
        if asset_duration is not None and source_start + (end - start) > asset_duration + 0.05:
            raise ValueError("B-roll placement exceeds the source asset duration")
        muted = item.get("muted", True)
        if not isinstance(muted, bool):
            raise ValueError("B-roll muted must be true or false")
        volume = _as_finite_number(item.get("volume", 0.0))
        if volume is None or not 0.0 <= volume <= 1.0:
            raise ValueError("B-roll volume must be between 0 and 1")
        normalized.append({
            "asset_index": asset_index,
            "start": round(start, 3),
            "end": round(end, 3),
            "source_start": round(source_start, 3),
            "muted": muted,
            "volume": 0.0 if muted else round(volume, 3),
        })
    normalized.sort(key=lambda entry: entry["start"])
    for previous, current in zip(normalized, normalized[1:]):
        if current["start"] < previous["end"]:
            raise ValueError("B-roll placements must not overlap")
    return normalized


# ---------------------------------------------------------------------------
# Active-subject tracking (pure; detections are supplied by the pipeline)
# ---------------------------------------------------------------------------

Detection = tuple[float, float, float]  # normalized cx, cy, area fraction
Sample = tuple[float, list[Detection]]


def track_subject_keyframes(
    samples: Iterable[Sample],
    speech_ranges: Iterable[tuple[float, float]] | None = None,
    *,
    max_jump: float = 0.25,
    retire_seconds: float = 1.5,
    hysteresis_ratio: float = 1.35,
    hysteresis_samples: int = 3,
    speech_hysteresis_factor: float = 0.63,
    deadband: float = 0.04,
    slew_per_second: float = 0.35,
) -> list[dict[str, float]]:
    """Track faces across samples and emit stable focus keyframes.

    Detections are matched to tracks by greedy nearest-centroid assignment.
    The primary subject is scored by presence-weighted face area.  A
    challenger must beat the current subject by ``hysteresis_ratio`` for
    ``hysteresis_samples`` consecutive samples before a switch, which stops
    jitter between two similar-sized faces.  Diarization says *that* someone
    is speaking, not *where* they are on screen, so speech-active samples
    only relax the switch barrier (``speech_hysteresis_factor``) instead of
    pretending to locate the speaker.  Emitted movement is limited by a
    deadband and a slew-rate clamp so the crop never jumps.

    Returns ``[]`` when no face is ever detected (centre-crop fallback).
    """
    ranges = sorted(
        (float(start), float(end)) for start, end in (speech_ranges or []) if end > start)

    def speech_active(moment: float) -> bool:
        return any(start <= moment < end for start, end in ranges)

    tracks: list[dict[str, Any]] = []
    next_track_id = 0
    active_id: int | None = None
    challenger_id: int | None = None
    streak = 0
    emitted: list[dict[str, float]] = []
    last_position: tuple[float, float] | None = None
    last_time = 0.0

    def emit(position: tuple[float, float], moment: float) -> None:
        nonlocal last_position, last_time
        emitted.append({
            "time": round(float(moment), 3),
            "x": round(clamp01(position[0]), 4),
            "y": round(clamp01(position[1]), 4),
        })
        last_position = position
        last_time = float(moment)

    def track_score(track: dict[str, Any], moment: float) -> float:
        age_factor = 1.0 + 0.5 * min(1.0, max(0.0, moment - track["first_seen"]) / 8.0)
        return float(track["area"]) * age_factor

    for moment_raw, raw_detections in samples:
        moment = float(moment_raw)
        detections = [
            (clamp01(cx), clamp01(cy), max(0.0, float(area)))
            for cx, cy, area in raw_detections
        ]
        pairs: list[tuple[float, int, int]] = []
        for track_index, track in enumerate(tracks):
            for detection_index, (cx, cy, _area) in enumerate(detections):
                distance = math.hypot(cx - track["x"], cy - track["y"])
                if distance <= max_jump:
                    pairs.append((distance, track_index, detection_index))
        pairs.sort(key=lambda pair: pair[0])
        used_tracks: set[int] = set()
        used_detections: set[int] = set()
        for _distance, track_index, detection_index in pairs:
            if track_index in used_tracks or detection_index in used_detections:
                continue
            used_tracks.add(track_index)
            used_detections.add(detection_index)
            track = tracks[track_index]
            cx, cy, area = detections[detection_index]
            track["x"], track["y"] = cx, cy
            track["area"] = 0.6 * track["area"] + 0.4 * area if track["area"] else area
            track["last_seen"] = moment
        for detection_index, (cx, cy, area) in enumerate(detections):
            if detection_index not in used_detections:
                tracks.append({
                    "id": next_track_id, "x": cx, "y": cy, "area": area,
                    "first_seen": moment, "last_seen": moment,
                })
                next_track_id += 1
        tracks = [track for track in tracks if moment - track["last_seen"] <= retire_seconds]
        if not tracks:
            active_id = None
            challenger_id = None
            streak = 0
            continue

        active = next((track for track in tracks if track["id"] == active_id), None)
        forced = False
        if active is None:
            active = max(tracks, key=lambda track: track_score(track, moment))
            active_id = active["id"]
            forced = True
            challenger_id = None
            streak = 0
        else:
            challenger = max(
                (track for track in tracks if track["id"] != active_id),
                key=lambda track: track_score(track, moment), default=None)
            barrier = hysteresis_ratio * (speech_hysteresis_factor if speech_active(moment) else 1.0)
            if challenger is not None and track_score(challenger, moment) > track_score(active, moment) * barrier:
                if challenger_id == challenger["id"]:
                    streak += 1
                else:
                    challenger_id = challenger["id"]
                    streak = 1
                if streak >= hysteresis_samples:
                    active = challenger
                    active_id = challenger["id"]
                    forced = True
                    challenger_id = None
                    streak = 0
            else:
                challenger_id = None
                streak = 0

        position = (float(active["x"]), float(active["y"]))
        if last_position is None:
            emit(position, moment)
            continue
        distance = math.hypot(position[0] - last_position[0], position[1] - last_position[1])
        if distance < deadband and not forced:
            continue
        max_step = slew_per_second * max(0.0, moment - last_time)
        if distance > max_step > 0:
            scale = max_step / distance
            position = (
                last_position[0] + (position[0] - last_position[0]) * scale,
                last_position[1] + (position[1] - last_position[1]) * scale,
            )
        emit(position, moment)
    return emitted
