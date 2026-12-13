"""Feedback-based clip scoring (Phase 5, Step 7).

Consumes *verified* performance records ingested from provider APIs and
produces a bounded, explainable adjustment that sits **alongside** — never
inside — the Phase 1 AI score. Design rules enforced here:

- Original AI scoring is untouched; adjustments are returned separately so
  the two signals can always be told apart and the adjustment rolled back
  by configuration (revert env, re-evaluate).
- No adjustment below a configurable minimum mature-sample threshold per
  platform (default 10): small samples produce explanations only.
- Normalization is per-platform (percentile of engagement rate), using
  audience size when available, else views; post-age maturity filtering
  avoids comparing a 1-hour-old post with a 30-day-old one.
- Correlation is not causation: output language says "observed performance
  association", never predicted virality uplift.
- Fully deterministic for identical inputs and configuration.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

FEEDBACK_VERSION = 1
DEFAULT_MIN_POSTS_PER_PLATFORM = 10
DEFAULT_MAX_ADJUSTMENT = 10.0
DEFAULT_MIN_POST_AGE_DAYS = 1.0


@dataclass(frozen=True)
class FeedbackConfig:
    min_posts_per_platform: int = DEFAULT_MIN_POSTS_PER_PLATFORM
    max_adjustment: float = DEFAULT_MAX_ADJUSTMENT
    min_post_age_days: float = DEFAULT_MIN_POST_AGE_DAYS

    def __post_init__(self) -> None:
        if self.min_posts_per_platform < 1:
            raise ValueError("min_posts_per_platform must be at least 1")
        if not (0 < self.max_adjustment <= 25):
            raise ValueError("max_adjustment must be in (0, 25]")
        if self.min_post_age_days < 0:
            raise ValueError("min_post_age_days must not be negative")


def _engagement_rate(record: dict[str, Any]) -> tuple[float, str] | None:
    engagement = sum(float(record.get(k) or 0) for k in ("likes", "comments", "shares"))
    audience = record.get("audience_size")
    if audience is not None and float(audience) > 0:
        return engagement / float(audience), "engagement_per_audience_member"
    views = record.get("views")
    if views is not None and float(views) > 0:
        return engagement / float(views), "engagement_per_view"
    return None


def _percentiles(values: list[float]) -> list[float]:
    """Deterministic average-rank percentiles in [0, 1] (ties share a rank)."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    result = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        percentile = 1.0 if len(values) == 1 else ((i + j) / 2) / (len(values) - 1)
        for k in range(i, j + 1):
            result[order[k]] = percentile
        i = j + 1
    return result


def evaluate_feedback(
    records: list[dict[str, Any]],
    config: FeedbackConfig | None = None,
) -> dict[str, Any]:
    """Evaluate verified performance records into per-clip adjustments.

    Each record: {clip_key, platform, views?, likes?, comments?, shares?,
    audience_size?, post_age_days}. Records missing a usable denominator or
    younger than ``min_post_age_days`` are excluded from platform statistics
    and counted in ``skipped`` — never treated as zero performance.
    """
    cfg = config or FeedbackConfig()
    usable: dict[str, list[tuple[dict[str, Any], float, str]]] = {}
    skipped = {"immature_posts": 0, "missing_denominator": 0, "invalid_records": 0}
    for record in records:
        clip_key = record.get("clip_key")
        platform = record.get("platform")
        if not isinstance(clip_key, str) or not clip_key.strip() or not isinstance(platform, str) or not platform.strip():
            skipped["invalid_records"] += 1
            continue
        numeric_bad = any(
            record.get(k) is not None and (not _is_nonnegative_finite(record.get(k)))
            for k in ("views", "likes", "comments", "shares", "audience_size", "post_age_days")
        )
        if numeric_bad:
            skipped["invalid_records"] += 1
            continue
        age = record.get("post_age_days")
        if age is not None and float(age) < cfg.min_post_age_days:
            skipped["immature_posts"] += 1
            continue
        rate = _engagement_rate(record)
        if rate is None:
            skipped["missing_denominator"] += 1
            continue
        usable.setdefault(platform.strip(), []).append((record, rate[0], rate[1]))

    qualifying = {p for p, rows in usable.items() if len(rows) >= cfg.min_posts_per_platform}
    per_clip: dict[str, dict[str, Any]] = {}
    for platform in sorted(usable):
        rows = usable[platform]
        pcts = _percentiles([r[1] for r in rows])
        basis = rows[0][2]
        is_qualifying = platform in qualifying
        for (record, rate, _), percentile in zip(rows, pcts):
            clip_key = str(record["clip_key"])
            entry = per_clip.setdefault(clip_key, {"percentiles": [], "platforms": {}})
            platform_note = (
                f"{platform}: {basis} {rate:.4f} at percentile {percentile:.2f} "
                f"among {len(rows)} mature posts"
            )
            if is_qualifying:
                entry["percentiles"].append(percentile)
                entry["platforms"][platform] = {
                    "status": "qualifying",
                    "engagement_rate": round(rate, 6),
                    "percentile": round(percentile, 4),
                    "basis": basis,
                    "mature_posts": len(rows),
                }
            else:
                entry["platforms"][platform] = {
                    "status": "insufficient_data",
                    "engagement_rate": round(rate, 6),
                    "percentile": round(percentile, 4),
                    "basis": basis,
                    "mature_posts": len(rows),
                    "required_minimum": cfg.min_posts_per_platform,
                }
            entry.setdefault("notes", []).append(platform_note)

    adjustments: dict[str, Any] = {}
    for clip_key in sorted(per_clip):
        entry = per_clip[clip_key]
        percentiles = entry["percentiles"]
        if percentiles:
            mean_percentile = sum(percentiles) / len(percentiles)
            adjustment = (mean_percentile - 0.5) * 2 * cfg.max_adjustment
            adjustment = max(-cfg.max_adjustment, min(cfg.max_adjustment, adjustment))
            explanations = [
                "Observed-performance adjustment associates this clip's mature posts "
                f"with the {mean_percentile:.0%} mean engagement percentile across "
                "qualifying platforms; association only, not a causal or predictive claim.",
                *entry.get("notes", []),
            ]
            adjustments[clip_key] = {
                "adjustment": round(adjustment, 3),
                "observed_performance_index": round(mean_percentile * 100, 2),
                "basis": "verified provider performance snapshots",
                "explanations": explanations,
                "platforms": entry["platforms"],
            }
        else:
            adjustments[clip_key] = {
                "adjustment": 0.0,
                "observed_performance_index": None,
                "basis": "insufficient mature data; no adjustment applied",
                "explanations": [
                    "No platform met the minimum mature-post threshold for this clip; "
                    "the Phase 1 AI score is unchanged.",
                    *entry.get("notes", []),
                ],
                "platforms": entry["platforms"],
            }

    return {
        "feedback_version": FEEDBACK_VERSION,
        "config": {
            "min_posts_per_platform": cfg.min_posts_per_platform,
            "max_adjustment": cfg.max_adjustment,
            "min_post_age_days": cfg.min_post_age_days,
        },
        "adjustments": adjustments,
        "platform_status": {
            platform: {
                "mature_usable_posts": len(usable.get(platform, [])),
                "qualifying": platform in qualifying,
            }
            for platform in sorted(usable)
        },
        "skipped": skipped,
        "rollback": "Set CLIPFORGE_FEEDBACK_MAX_ADJUSTMENT to re-evaluate with different bounds; "
                    "adjustments are additive overlays and never mutate Phase 1 weights.",
    }


def _is_nonnegative_finite(value: Any) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(number) and number >= 0
