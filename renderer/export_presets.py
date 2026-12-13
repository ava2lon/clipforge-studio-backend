"""Platform export presets (Phase 5).

Canonical server-side catalog mirroring the frontend preset IDs in
``src/features/editor/export-presets.ts``. Presets describe ClipForge's
configured export limits derived from public platform documentation; they
are **guidance**, not a platform-compliance guarantee (``verified`` is
always False — re-check provider specs before publishing). Validation
enforces these configured limits against measured render metadata; it
never claims a platform will accept the upload.
"""
from __future__ import annotations

import math
from typing import Any

# max_duration_seconds / max_file_bytes are None when no reliable public cap
# is enforced here (validation skips that check rather than inventing one).
EXPORT_PRESETS: dict[str, dict[str, Any]] = {
    "tiktok": {
        "id": "tiktok",
        "label": "TikTok · Vertical",
        "platform": "TikTok",
        "aspect_ratio": "9:16",
        "width": 1080,
        "height": 1920,
        "max_fps": 60,
        "video_bitrate_mbps": {"min": 1.0, "max": 10.0},
        "audio": {"codec": "aac", "bitrate_kbps": 128},
        "max_duration_seconds": 600,
        "max_file_bytes": 2_000_000_000,
        "caption_safe_margin_percent": {"top": 14, "bottom": 20},
        "specification_sources": ["https://ads.tiktok.com/business/en/guides/video-advertising-guide"],
        "verified": False,
    },
    "youtube-shorts": {
        "id": "youtube-shorts",
        "label": "YouTube Shorts",
        "platform": "YouTube",
        "aspect_ratio": "9:16",
        "width": 1080,
        "height": 1920,
        "max_fps": 60,
        "video_bitrate_mbps": {"min": 1.0, "max": 16.0},
        "audio": {"codec": "aac", "bitrate_kbps": 128},
        "max_duration_seconds": 180,
        "max_file_bytes": None,
        "caption_safe_margin_percent": {"top": 10, "bottom": 22},
        "specification_sources": ["https://support.google.com/youtube/answer/12779649"],
        "verified": False,
    },
    "instagram-reels": {
        "id": "instagram-reels",
        "label": "Instagram Reels",
        "platform": "Instagram",
        "aspect_ratio": "9:16",
        "width": 1080,
        "height": 1920,
        "max_fps": 60,
        "video_bitrate_mbps": {"min": 1.0, "max": 12.0},
        "audio": {"codec": "aac", "bitrate_kbps": 128},
        "max_duration_seconds": 1200,
        "max_file_bytes": None,
        "caption_safe_margin_percent": {"top": 14, "bottom": 24},
        "specification_sources": ["https://www.facebook.com/business/ads-guide/update/video/instagram-reels/outcome-engagement"],
        "verified": False,
    },
    "instagram-feed-square": {
        "id": "instagram-feed-square",
        "label": "Instagram Feed · Square",
        "platform": "Instagram",
        "aspect_ratio": "1:1",
        "width": 1080,
        "height": 1080,
        "max_fps": 60,
        "video_bitrate_mbps": {"min": 1.0, "max": 12.0},
        "audio": {"codec": "aac", "bitrate_kbps": 128},
        "max_duration_seconds": 600,
        "max_file_bytes": None,
        "caption_safe_margin_percent": {"top": 8, "bottom": 12},
        "specification_sources": ["https://www.facebook.com/business/ads-guide"],
        "verified": False,
    },
    "youtube-landscape": {
        "id": "youtube-landscape",
        "label": "YouTube · Landscape",
        "platform": "YouTube",
        "aspect_ratio": "16:9",
        "width": 1920,
        "height": 1080,
        "max_fps": 60,
        "video_bitrate_mbps": {"min": 1.0, "max": 35.0},
        "audio": {"codec": "aac", "bitrate_kbps": 192},
        "max_duration_seconds": None,
        "max_file_bytes": None,
        "caption_safe_margin_percent": {"top": 6, "bottom": 8},
        "specification_sources": ["https://support.google.com/youtube/answer/1722171"],
        "verified": False,
    },
}


def get_export_preset(preset_id: Any) -> dict[str, Any] | None:
    if not isinstance(preset_id, str):
        return None
    preset = EXPORT_PRESETS.get(preset_id)
    return dict(preset) if preset else None


def list_export_presets() -> list[dict[str, Any]]:
    return [dict(preset) for preset in EXPORT_PRESETS.values()]


def validate_export_preset_for_edit(preset_id: Any, aspect_ratio: Any) -> dict[str, Any]:
    """Validate a preset selection against an edit's aspect ratio.

    Returns the preset on success; raises ValueError otherwise. ``None``
    (legacy edits) returns an empty dict so callers can store it uniformly.
    """
    if preset_id is None:
        return {}
    preset = get_export_preset(preset_id)
    if preset is None:
        raise ValueError(f"Unknown export preset: {preset_id!r}")
    if aspect_ratio is not None and preset["aspect_ratio"] != aspect_ratio:
        raise ValueError(
            f"Export preset {preset_id} requires aspect ratio {preset['aspect_ratio']}, "
            f"but the edit uses {aspect_ratio}"
        )
    return preset


def _finite_positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def validate_render_against_preset(preset_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Compare measured render metadata against a preset's configured limits.

    ``compliant`` means "within ClipForge's configured preset limits" — it
    is not a claim that any platform will accept the file.
    """
    preset = get_export_preset(preset_id)
    if preset is None:
        raise ValueError(f"Unknown export preset: {preset_id!r}")
    violations: list[str] = []
    width = metadata.get("width")
    height = metadata.get("height")
    if width != preset["width"] or height != preset["height"]:
        violations.append(
            f"dimensions {width}x{height} do not match preset {preset['width']}x{preset['height']}"
        )
    fps = _finite_positive(metadata.get("fps"))
    if fps is not None and fps > preset["max_fps"]:
        violations.append(f"frame rate {fps:g} exceeds preset maximum {preset['max_fps']}")
    duration = _finite_positive(metadata.get("duration_seconds"))
    if preset["max_duration_seconds"] is not None:
        if duration is None:
            violations.append("duration is unavailable for preset validation")
        elif duration > preset["max_duration_seconds"]:
            violations.append(
                f"duration {duration:.1f}s exceeds preset maximum {preset['max_duration_seconds']}s"
            )
    file_bytes = _finite_positive(metadata.get("file_bytes"))
    if preset["max_file_bytes"] is not None and file_bytes is not None and file_bytes > preset["max_file_bytes"]:
        violations.append(f"file size {int(file_bytes)} exceeds preset maximum {preset['max_file_bytes']} bytes")
    bitrate = _finite_positive(metadata.get("video_bitrate_mbps"))
    bitrate_range = preset["video_bitrate_mbps"]
    if bitrate is not None and not (bitrate_range["min"] <= bitrate <= bitrate_range["max"]):
        violations.append(
            f"video bitrate {bitrate:.2f} Mbps is outside the preset guidance range "
            f"{bitrate_range['min']}-{bitrate_range['max']} Mbps"
        )
    return {
        "preset_id": preset_id,
        "platform": preset["platform"],
        "compliant_with_preset_limits": not violations,
        "compliance_claim": "within ClipForge configured preset limits; not a platform acceptance guarantee",
        "violations": violations,
        "measured": {
            "width": width,
            "height": height,
            "fps": fps,
            "duration_seconds": duration,
            "file_bytes": int(file_bytes) if file_bytes is not None else None,
            "video_bitrate_mbps": bitrate,
        },
    }
