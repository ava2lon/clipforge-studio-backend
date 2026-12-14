"""Phase 9: predictive analytics and content optimization.

Turns *verified* provider performance records into (a) baseline predictions
with confidence and explanations, (b) content-intelligence aggregates,
(c) publishing-time recommendations, (d) controlled A/B experiments with
honest statistical evaluation, and (e) versioned optimization profiles that
a human must explicitly apply before they influence the agent.

Rules enforced here:
- Only measured values are accepted. Records flagged as estimated are
  rejected; unavailable metrics stay ``None`` (never zero-filled).
- Predictions require minimum mature samples per platform (default 10,
  mirroring Phase 5 feedback thresholds). Below that the answer is
  ``insufficient_data`` with the shortfall named — never a fabricated number.
- Predictions live in their own namespace (`prediction`), separate from
  measured performance (`measured`), and are never guarantees.
- Optimization profiles are drafts until a user explicitly applies them;
  every apply/rollback is versioned and recorded. Nothing here schedules,
  publishes, or reschedules content.
- Deterministic for identical inputs and configuration.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PLATFORMS = {"youtube", "tiktok", "instagram", "facebook"}

CANONICAL_METRICS = [
    "views", "impressions", "watch_time_seconds", "avg_view_duration_seconds",
    "retention_rate", "completion_rate", "likes", "comments", "shares",
    "saves", "audience_size", "follower_growth", "ctr",
]

# Provider-reported names -> canonical names. Only mappings with a real
# provider source today (Phase 5 ingestion) plus documented aliases for
# future sources; unmapped provider fields are preserved under `extra`.
METRIC_ALIASES = {
    "view_count": "views",
    "viewCount": "views",
    "like_count": "likes",
    "likeCount": "likes",
    "comment_count": "comments",
    "commentCount": "comments",
    "share_count": "shares",
    "shareCount": "shares",
    "impression_count": "impressions",
    "impressions_count": "impressions",
    "watch_time": "watch_time_seconds",
    "watchTime": "watch_time_seconds",
    "average_view_duration": "avg_view_duration_seconds",
    "averageViewDuration": "avg_view_duration_seconds",
    "retention": "retention_rate",
    "completion": "completion_rate",
    "save_count": "saves",
    "subscribers_gained": "follower_growth",
    "follower_count_delta": "follower_growth",
}

METRIC_DEFINITIONS = {
    "youtube": {
        "views": "YouTube Analytics API v2: views for the video in the reporting window",
        "likes": "YouTube Analytics API v2: likes",
        "comments": "YouTube Analytics API v2: comments",
        "shares": "YouTube Analytics API v2: shares",
    },
    "tiktok": {
        "views": "TikTok Display API v2 video/list: view_count",
        "likes": "TikTok Display API v2 video/list: like_count",
        "comments": "TikTok Display API v2 video/list: comment_count",
        "shares": "TikTok Display API v2 video/list: share_count",
    },
    "instagram": {},
    "facebook": {},
}

DEFAULT_MIN_SAMPLES = 10
_TOPIC_MIN_REPORT = 5
_HOUR_MIN_REPORT = 3
_MAX_RECORDS_PER_OWNER = 5000

_USER_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_LOCK = threading.RLock()


class PredictiveError(ValueError):
    """Permanent validation error (bad input, insufficient evidence)."""


# --------------------------------------------------------------------------
# Store
# --------------------------------------------------------------------------

def _validate_owner(owner: Any) -> str:
    if not isinstance(owner, str) or not _USER_RE.fullmatch(owner):
        raise PredictiveError("owner_user_id must be a Supabase user UUID")
    return owner


def _store_path(workdir: Path, owner: str) -> Path:
    directory = (Path(workdir) / "analytics").resolve()
    directory.relative_to(Path(workdir).resolve())
    return directory / f"{_validate_owner(owner)}.json"


def _empty_store(owner: str) -> dict[str, Any]:
    return {"owner_user_id": owner, "records": {}, "experiments": {}, "profiles": []}


def _load_store(workdir: Path, owner: str) -> dict[str, Any]:
    path = _store_path(workdir, owner)
    if not path.is_file():
        return _empty_store(owner)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_store(owner)
    if not isinstance(data, dict) or data.get("owner_user_id") != owner:
        return _empty_store(owner)
    data.setdefault("records", {})
    data.setdefault("experiments", {})
    data.setdefault("profiles", [])
    return data


def _save_store(workdir: Path, owner: str, store: dict[str, Any]) -> None:
    path = _store_path(workdir, owner)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.part")
    tmp.write_text(json.dumps(store, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# Normalization
# --------------------------------------------------------------------------

def _parse_timestamp(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            raise PredictiveError(f"{field} must be an ISO-8601 timestamp or epoch seconds") from None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    raise PredictiveError(f"{field} must be an ISO-8601 timestamp or epoch seconds")


def _finite_nonnegative(value: Any, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PredictiveError(f"metric {field} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise PredictiveError(f"metric {field} must be a finite non-negative number")
    return number


def _engagement(metrics: dict[str, Any]) -> tuple[float, str] | None:
    engagement = sum(float(metrics.get(k) or 0) for k in ("likes", "comments", "shares"))
    audience = metrics.get("audience_size")
    if audience is not None and float(audience) > 0:
        return engagement / float(audience), "engagement_per_audience_member"
    views = metrics.get("views")
    if views is not None and float(views) > 0:
        return engagement / float(views), "engagement_per_view"
    return None


def normalize_record(raw: Any) -> dict[str, Any]:
    """Validate and canonicalize one provider performance record."""
    if not isinstance(raw, dict):
        raise PredictiveError("record must be an object")
    if raw.get("estimated") is True:
        raise PredictiveError("estimated records are rejected; submit measured provider values only")
    platform = str(raw.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        raise PredictiveError(f"platform must be one of {sorted(PLATFORMS)}")

    provider_post_id = raw.get("provider_post_id")
    if provider_post_id is not None:
        provider_post_id = str(provider_post_id).strip() or None
    clip_key = raw.get("clip_key")
    if clip_key is not None:
        clip_key = str(clip_key).strip() or None
    if not clip_key and raw.get("job_id") and raw.get("clip_filename"):
        clip_key = f"{raw['job_id']}/{raw['clip_filename']}"
    if not clip_key and not provider_post_id:
        raise PredictiveError("record requires clip_key, provider_post_id, or job_id+clip_filename")

    raw_metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
    merged: dict[str, Any] = {}
    for source in (raw, raw_metrics):
        for key, value in source.items():
            if key in CANONICAL_METRICS or key in METRIC_ALIASES:
                merged[key] = value
    metrics: dict[str, float | None] = {name: None for name in CANONICAL_METRICS}
    extra: dict[str, Any] = {}
    for key, value in merged.items():
        canonical = METRIC_ALIASES.get(key, key)
        parsed = _finite_nonnegative(value, canonical)
        if parsed is not None:
            metrics[canonical] = parsed
        elif canonical in metrics and metrics[canonical] is None:
            metrics[canonical] = None
        if key not in CANONICAL_METRICS:
            extra[key] = value

    retrieved = _parse_timestamp(raw.get("retrieved_at"), "retrieved_at")
    if retrieved is None:
        retrieved = time.time()
    published = _parse_timestamp(raw.get("published_at"), "published_at")
    window_hours = raw.get("window_hours")
    if window_hours is not None:
        window_hours = _finite_nonnegative(window_hours, "window_hours")
    elif published is not None:
        window_hours = round(max(0.0, retrieved - published) / 3600.0, 4)

    topics = raw.get("topics") or []
    if not isinstance(topics, list) or any(not isinstance(t, str) for t in topics):
        raise PredictiveError("topics must be a list of strings")
    topics = [t.strip().lower() for t in topics if t.strip()][:20]

    duration = raw.get("duration_seconds")
    if duration is not None:
        duration = _finite_nonnegative(duration, "duration_seconds")

    publish_hour = raw.get("publish_hour_local")
    if publish_hour is not None:
        if isinstance(publish_hour, bool) or not isinstance(publish_hour, int) or not 0 <= publish_hour <= 23:
            raise PredictiveError("publish_hour_local must be an integer 0-23")
    elif published is not None:
        publish_hour = datetime.fromtimestamp(published, tz=timezone.utc).hour

    rate = _engagement(metrics)
    dedupe_key = f"{platform}|{provider_post_id or clip_key}|{retrieved:.0f}"
    retrieved_iso = datetime.fromtimestamp(retrieved, tz=timezone.utc).isoformat()
    return {
        "record_id": hashlib.sha256(dedupe_key.encode()).hexdigest()[:16],
        "dedupe_key": dedupe_key,
        "platform": platform,
        "clip_key": clip_key,
        "provider_post_id": provider_post_id,
        "job_id": str(raw["job_id"]) if raw.get("job_id") else None,
        "clip_filename": str(raw["clip_filename"]) if raw.get("clip_filename") else None,
        "preset_id": str(raw["preset_id"]) if raw.get("preset_id") else None,
        "editing_preset": str(raw["editing_preset"]) if raw.get("editing_preset") else None,
        "duration_seconds": duration,
        "topics": topics,
        "publish_hour_local": publish_hour,
        "timezone": str(raw.get("timezone") or "UTC")[:40],
        "published_at": published,
        "retrieved_at": retrieved_iso,
        "retrieved_ts": retrieved,
        "window_hours": window_hours,
        "metrics": metrics,
        "metric_availability": {
            name: ("measured" if metrics[name] is not None else "unavailable")
            for name in CANONICAL_METRICS
        },
        "engagement_rate": rate[0] if rate else None,
        "engagement_basis": rate[1] if rate else None,
        "is_estimated": False,
        "source": str(raw.get("source") or f"{platform}_provider_api")[:120],
        "extra": extra,
    }


def ingest_records(workdir: Path, owner: str, raw_records: Any) -> dict[str, Any]:
    """Idempotent upsert of a batch; bad rows are reported, never fabricated."""
    owner = _validate_owner(owner)
    if not isinstance(raw_records, list) or not raw_records:
        raise PredictiveError("records must be a non-empty list")
    if len(raw_records) > 500:
        raise PredictiveError("records batch exceeds 500 entries; paginate the sync")
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_records):
        try:
            normalized.append(normalize_record(raw))
        except PredictiveError as exc:
            rejected.append({"index": index, "error": str(exc)})
    with _LOCK:
        store = _load_store(workdir, owner)
        for record in normalized:
            store["records"][record["dedupe_key"]] = record
            accepted.append(record)
        if len(store["records"]) > _MAX_RECORDS_PER_OWNER:
            raise PredictiveError("analytics record store limit reached for this account")
        _save_store(workdir, owner, store)
    return {"accepted": len(accepted), "rejected": rejected, "records": accepted,
            "total_stored": len(store["records"])}


def list_records(workdir: Path, owner: str, platform: str | None = None,
                 limit: int = 100, offset: int = 0) -> dict[str, Any]:
    owner = _validate_owner(owner)
    if platform is not None and platform.lower() not in PLATFORMS:
        raise PredictiveError(f"platform must be one of {sorted(PLATFORMS)}")
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    with _LOCK:
        store = _load_store(workdir, owner)
    rows = sorted(store["records"].values(), key=lambda r: (r["retrieved_ts"], r["record_id"]))
    if platform:
        rows = [r for r in rows if r["platform"] == platform.lower()]
    total = len(rows)
    return {"records": rows[offset:offset + limit], "total": total, "limit": limit, "offset": offset}


# --------------------------------------------------------------------------
# Statistics helpers (deterministic, stdlib only)
# --------------------------------------------------------------------------

def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        raise ValueError("percentile of empty list")
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = pct * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[int(rank)]
    fraction = rank - low
    return sorted_values[low] * (1 - fraction) + sorted_values[high] * fraction


def _median(values: list[float]) -> float:
    return _percentile(sorted(values), 0.5)


def duration_bucket(duration: float | None) -> str | None:
    if duration is None:
        return None
    if duration < 15:
        return "under_15s"
    if duration < 30:
        return "15_30s"
    if duration < 60:
        return "30_60s"
    if duration < 180:
        return "60_180s"
    return "over_180s"


def _usable_records(store: dict[str, Any], platform: str) -> list[dict[str, Any]]:
    return [r for r in store["records"].values()
            if r["platform"] == platform and r.get("engagement_rate") is not None]


def _min_samples() -> int:
    try:
        return max(3, int(os.getenv("CLIPFORGE_PREDICTIVE_MIN_SAMPLES", DEFAULT_MIN_SAMPLES)))
    except ValueError:
        return DEFAULT_MIN_SAMPLES


def _confidence_for(n: int, downgraded: bool) -> str:
    if n >= 50:
        level = "high"
    elif n >= 25:
        level = "medium"
    else:
        level = "low"
    if downgraded and level == "high":
        return "medium"
    if downgraded and level == "medium":
        return "low"
    return level


# --------------------------------------------------------------------------
# Predictive model (baseline, per platform)
# --------------------------------------------------------------------------

def predict(workdir: Path, owner: str, features: dict[str, Any],
            min_samples: int | None = None) -> dict[str, Any]:
    owner = _validate_owner(owner)
    if not isinstance(features, dict):
        raise PredictiveError("features must be an object")
    platform = str(features.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        raise PredictiveError(f"platform must be one of {sorted(PLATFORMS)}")
    minimum = min_samples if min_samples is not None else _min_samples()
    if isinstance(minimum, bool) or not isinstance(minimum, int) or not 3 <= minimum <= 1000:
        raise PredictiveError("min_samples must be an integer between 3 and 1000")
    duration = features.get("duration_seconds")
    if duration is not None:
        duration = _finite_nonnegative(duration, "duration_seconds")
    topics = [str(t).strip().lower() for t in (features.get("topics") or []) if str(t).strip()]
    hour = features.get("publish_hour_local")
    if hour is not None and (isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23):
        raise PredictiveError("publish_hour_local must be an integer 0-23")
    expected_views = features.get("expected_views")
    if expected_views is not None:
        expected_views = _finite_nonnegative(expected_views, "expected_views")

    with _LOCK:
        store = _load_store(workdir, owner)
    rows = _usable_records(store, platform)
    bucket = duration_bucket(duration)

    def _subset(topic: bool, dur: bool, hr: bool) -> list[dict[str, Any]]:
        out = rows
        if topic and topics:
            wanted = set(topics)
            out = [r for r in out if wanted & set(r.get("topics") or [])]
        if dur and bucket:
            out = [r for r in out if duration_bucket(r.get("duration_seconds")) == bucket]
        if hr and hour is not None:
            out = [r for r in out if r.get("publish_hour_local") == hour]
        return out

    candidates: list[tuple[str, list[dict[str, Any]], bool]] = []
    if topics and bucket and hour is not None:
        candidates.append(("topic+duration+hour", _subset(True, True, True), True))
    if topics and bucket:
        candidates.append(("topic+duration", _subset(True, True, False), True))
    if topics:
        candidates.append(("topic", _subset(True, False, False), True))
    if bucket:
        candidates.append(("duration", _subset(False, True, False), True))
    if hour is not None:
        candidates.append(("publish_hour", _subset(False, False, True), True))
    candidates.append(("platform_wide", rows, False))
    tried = {label: len(sub) for label, sub, _ in candidates}
    missing: list[str] = []
    metrics_with_source = sorted(METRIC_DEFINITIONS.get(platform, {}))
    if not metrics_with_source:
        missing.append(f"no provider insights source is configured for {platform}; predictions use only supplied verified records")

    chosen_label, chosen, narrowed = next(
        ((label, sub, narrowed) for label, sub, narrowed in candidates if len(sub) >= minimum),
        (None, [], False),
    )
    base = {
        "kind": "prediction",
        "platform": platform,
        "model": "baseline_platform_distribution_v1",
        "minimum_samples": minimum,
        "subsets_tried": tried,
        "metric_definitions": METRIC_DEFINITIONS.get(platform, {}),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    if chosen_label is None:
        return {
            **base,
            "status": "insufficient_data",
            "confidence": "none",
            "prediction": None,
            "explanations": [
                f"{platform} has {len(rows)} usable verified record(s) with an engagement denominator; "
                f"at least {minimum} are required before any estimate is produced.",
                "No prediction is shown rather than inventing one from too little data.",
            ],
            "missing_data": missing + [f"need {minimum - len(rows)} more usable {platform} record(s)"],
            "measured": {"usable_records": len(rows)},
        }

    rates = sorted(float(r["engagement_rate"]) for r in chosen)
    basis_labels = sorted({str(r.get("engagement_basis")) for r in chosen if r.get("engagement_basis")})
    prediction: dict[str, Any] = {
        "engagement_rate_p25": _percentile(rates, 0.25),
        "engagement_rate_median": _percentile(rates, 0.5),
        "engagement_rate_p75": _percentile(rates, 0.75),
        "engagement_basis": basis_labels,
        "subset": chosen_label,
        "sample_size": len(chosen),
    }
    completion = sorted(float(r["metrics"]["completion_rate"]) for r in chosen
                          if r["metrics"].get("completion_rate") is not None)
    if len(completion) >= minimum:
        prediction["completion_rate_p25"] = _percentile(completion, 0.25)
        prediction["completion_rate_p75"] = _percentile(completion, 0.75)
    else:
        prediction["completion_rate"] = None
        missing.append("completion rate is unavailable: fewer than the minimum records report it")
    if expected_views:
        prediction["expected_engagements_from_expected_views"] = {
            "p25": prediction["engagement_rate_p25"] * expected_views,
            "median": prediction["engagement_rate_median"] * expected_views,
            "p75": prediction["engagement_rate_p75"] * expected_views,
            "note": "Arithmetic on caller-supplied expected views; not a view forecast.",
        }
    explanations = [
        f"Range is the middle 50% of observed engagement rates from {len(chosen)} verified {platform} "
        f"record(s) in subset '{chosen_label}' (median {prediction['engagement_rate_median']:.4f}).",
    ]
    if narrowed:
        explanations.append("Feature-specific subsets were too small, so a broader evidence pool was used and confidence was reduced.")
    if topics:
        explanations.append(f"Requested topics: {', '.join(topics)}; matches counted in subsets_tried.")
    return {
        **base,
        "status": "ok",
        "confidence": _confidence_for(len(chosen), narrowed),
        "prediction": prediction,
        "explanations": explanations,
        "missing_data": missing,
        "measured": {"usable_records": len(rows), "platform_records_total": len(rows)},
        "disclaimer": "Estimate from historical verified records only. Not a guarantee of future performance.",
    }


# --------------------------------------------------------------------------
# Content intelligence + publishing optimization
# --------------------------------------------------------------------------

def _group_stats(rows: list[dict[str, Any]], key_fn) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[float]] = {}
    counts: dict[str, int] = {}
    for row in rows:
        key = key_fn(row)
        if key is None:
            continue
        groups.setdefault(str(key), []).append(float(row["engagement_rate"]))
        counts[str(key)] = counts.get(str(key), 0) + 1
    return {
        key: {"n": counts[key], "median_engagement_rate": _median(values)}
        for key, values in sorted(groups.items())
    }


def content_intelligence(workdir: Path, owner: str) -> dict[str, Any]:
    owner = _validate_owner(owner)
    with _LOCK:
        store = _load_store(workdir, owner)
    all_rows = [r for r in store["records"].values() if r.get("engagement_rate") is not None]
    findings: list[dict[str, Any]] = []
    limitations: list[str] = []

    by_platform = _group_stats(all_rows, lambda r: r["platform"])
    by_topic_rows: dict[str, list[dict[str, Any]]] = {}
    for row in all_rows:
        for topic in row.get("topics") or []:
            by_topic_rows.setdefault(topic, []).append(row)
    by_topic = {t: {"n": len(rs), "median_engagement_rate": _median([float(r["engagement_rate"]) for r in rs])}
                for t, rs in sorted(by_topic_rows.items()) if len(rs) >= _TOPIC_MIN_REPORT}
    small_topics = [t for t, rs in sorted(by_topic_rows.items()) if len(rs) < _TOPIC_MIN_REPORT]
    if small_topics:
        limitations.append(f"Topics below {_TOPIC_MIN_REPORT} records are not reported as patterns: {', '.join(small_topics[:10])}.")

    by_duration = {k: v for k, v in _group_stats(all_rows, lambda r: duration_bucket(r.get("duration_seconds"))).items()
                   if v["n"] >= _TOPIC_MIN_REPORT}
    by_hour_all = _group_stats(all_rows, lambda r: r.get("publish_hour_local"))
    by_hour = {k: v for k, v in by_hour_all.items() if v["n"] >= _HOUR_MIN_REPORT}
    by_editing = {k: v for k, v in _group_stats(all_rows, lambda r: r.get("editing_preset")).items()
                  if v["n"] >= _TOPIC_MIN_REPORT}
    by_preset = {k: v for k, v in _group_stats(all_rows, lambda r: r.get("preset_id")).items()
                 if v["n"] >= _TOPIC_MIN_REPORT}

    for topic, stats in by_topic.items():
        platforms = {r["platform"] for r in by_topic_rows[topic]}
        for platform in sorted(platforms):
            platform_rows = [r for r in by_topic_rows[topic] if r["platform"] == platform]
            if len(platform_rows) < _TOPIC_MIN_REPORT or platform not in by_platform:
                continue
            topic_median = _median([float(r["engagement_rate"]) for r in platform_rows])
            platform_median = by_platform[platform]["median_engagement_rate"]
            if platform_median > 0 and topic_median < 0.7 * platform_median:
                findings.append({
                    "kind": "underperforming_topic",
                    "detail": f"Topic '{topic}' on {platform} medians {topic_median:.4f} vs platform median {platform_median:.4f}.",
                    "evidence_n": len(platform_rows),
                })

    fatigue: list[dict[str, Any]] = []
    for topic, rows in sorted(by_topic_rows.items()):
        if len(rows) < 10:
            continue
        ordered = sorted(rows, key=lambda r: (r.get("published_at") or r["retrieved_ts"], r["record_id"]))
        half = len(ordered) // 2
        first = [float(r["engagement_rate"]) for r in ordered[:half]]
        second = [float(r["engagement_rate"]) for r in ordered[half:]]
        if len(first) < 5 or len(second) < 5:
            continue
        first_median, second_median = _median(first), _median(second)
        if first_median > 0 and second_median < 0.85 * first_median:
            entry = {
                "topic": topic,
                "first_half_median": first_median,
                "second_half_median": second_median,
                "n_first": len(first),
                "n_second": len(second),
            }
            fatigue.append(entry)
            findings.append({
                "kind": "possible_topic_fatigue",
                "detail": f"Topic '{topic}' engagement median fell from {first_median:.4f} (first {len(first)} posts) "
                          f"to {second_median:.4f} (next {len(second)}). Association over time, not proof of audience fatigue.",
                "evidence_n": len(first) + len(second),
            })

    best_windows = sorted(
        ({"hour_local": int(hour), **stats} for hour, stats in by_hour.items()),
        key=lambda item: (-item["median_engagement_rate"], item["hour_local"]),
    )[:3]
    published_ts = [r["published_at"] for r in all_rows if r.get("published_at") is not None]
    frequency: dict[str, Any] = {"posts_per_week": None}
    if len(published_ts) >= 3:
        span_days = (max(published_ts) - min(published_ts)) / 86400.0
        if span_days >= 7:
            frequency = {
                "posts_per_week": round(len(published_ts) / span_days * 7, 2),
                "span_days": round(span_days, 1),
                "posts_counted": len(published_ts),
            }
        else:
            limitations.append("Posting frequency needs at least a 7-day observation span; current span is too short.")

    if not all_rows:
        limitations.append("No usable verified performance records yet: sync analytics from Publishing before any pattern is reported.")

    return {
        "kind": "measured_intelligence",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "totals": {
            "records_stored": len(store["records"]),
            "usable_records": len(all_rows),
            "reporting_thresholds": {"topic_or_group_min_n": _TOPIC_MIN_REPORT, "hour_min_n": _HOUR_MIN_REPORT},
        },
        "by_platform": by_platform,
        "by_topic": by_topic,
        "by_duration_bucket": by_duration,
        "by_publish_hour_local": by_hour,
        "by_editing_preset": by_editing,
        "by_preset": by_preset,
        "fatigue_signals": fatigue,
        "findings": findings,
        "publishing": {"best_windows_local": best_windows, "frequency": frequency},
        "limitations": limitations,
        "note": "All figures are medians of measured engagement rates from synced provider records. "
                "Missing provider metrics (watch time, retention,CTR, saves) are unavailable, not zero.",
    }


# --------------------------------------------------------------------------
# Controlled experiments
# --------------------------------------------------------------------------

def _normal_two_sided_p(z: float) -> float:
    return max(0.0, min(1.0, 1.0 - math.erf(abs(z) / math.sqrt(2.0))))


def create_experiment(workdir: Path, owner: str, raw: Any) -> dict[str, Any]:
    owner = _validate_owner(owner)
    if not isinstance(raw, dict):
        raise PredictiveError("experiment must be an object")
    name = str(raw.get("name") or "").strip()
    if not name or len(name) > 120:
        raise PredictiveError("experiment name is required (max 120 characters)")
    hypothesis = str(raw.get("hypothesis") or "").strip()
    if not hypothesis or len(hypothesis) > 500:
        raise PredictiveError("experiment hypothesis is required (max 500 characters)")
    metric = str(raw.get("metric") or "").strip().lower()
    if metric not in CANONICAL_METRICS and metric != "engagement_rate":
        raise PredictiveError(f"metric must be one of {CANONICAL_METRICS} or engagement_rate")
    platform = str(raw.get("platform") or "").strip().lower()
    if platform not in PLATFORMS:
        raise PredictiveError(f"platform must be one of {sorted(PLATFORMS)}")
    variants = raw.get("variants")
    if (not isinstance(variants, list) or len(variants) != 2
            or any(not isinstance(v, str) or not v.strip() for v in variants)
            or len({v.strip() for v in variants}) != 2):
        raise PredictiveError("variants must be exactly two distinct labels (e.g. ['A','B'])")
    min_sample = raw.get("min_sample_per_variant", 30)
    if isinstance(min_sample, bool) or not isinstance(min_sample, int) or not 5 <= min_sample <= 10000:
        raise PredictiveError("min_sample_per_variant must be an integer between 5 and 10000")
    experiment = {
        "experiment_id": uuid.uuid4().hex,
        "owner_user_id": owner,
        "name": name,
        "hypothesis": hypothesis,
        "metric": metric,
        "platform": platform,
        "window_id": str(raw["window_id"]) if raw.get("window_id") else None,
        "variants": [v.strip() for v in variants],
        "min_sample_per_variant": min_sample,
        "status": "collecting",
        "observations": {},
        "created_at": time.time(),
        "last_evaluation": None,
    }
    with _LOCK:
        store = _load_store(workdir, owner)
        store["experiments"][experiment["experiment_id"]] = experiment
        _save_store(workdir, owner, store)
    return experiment


def _load_experiment(store: dict[str, Any], experiment_id: str) -> dict[str, Any]:
    experiment = store["experiments"].get(experiment_id)
    if experiment is None:
        raise FileNotFoundError("Experiment not found")
    return experiment


def get_experiment(workdir: Path, owner: str, experiment_id: str) -> dict[str, Any]:
    owner = _validate_owner(owner)
    with _LOCK:
        store = _load_store(workdir, owner)
    return _load_experiment(store, experiment_id)


def add_observation(workdir: Path, owner: str, experiment_id: str, raw: Any) -> dict[str, Any]:
    owner = _validate_owner(owner)
    if not isinstance(raw, dict):
        raise PredictiveError("observation must be an object")
    variant = str(raw.get("variant") or "").strip()
    value = raw.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise PredictiveError("observation value must be a finite number")
    observation_id = str(raw["observation_id"])[:120] if raw.get("observation_id") else uuid.uuid4().hex
    with _LOCK:
        store = _load_store(workdir, owner)
        experiment = _load_experiment(store, experiment_id)
        if variant not in experiment["variants"]:
            raise PredictiveError(f"variant must be one of {experiment['variants']}")
        if observation_id in experiment["observations"]:
            return {"observation": experiment["observations"][observation_id], "deduplicated": True}
        observation = {
            "observation_id": observation_id,
            "variant": variant,
            "value": float(value),
            "platform": str(raw.get("platform") or experiment["platform"]).strip().lower(),
            "window_id": str(raw["window_id"]) if raw.get("window_id") else experiment.get("window_id"),
            "source": str(raw.get("source") or "manual_measurement")[:120],
            "recorded_at": time.time(),
        }
        experiment["observations"][observation_id] = observation
        _save_store(workdir, owner, store)
    return {"observation": observation, "deduplicated": False}


def evaluate_experiment(workdir: Path, owner: str, experiment_id: str) -> dict[str, Any]:
    owner = _validate_owner(owner)
    with _LOCK:
        store = _load_store(workdir, owner)
        experiment = _load_experiment(store, experiment_id)
        observations = list(experiment["observations"].values())
        excluded_platform = 0
        excluded_window = 0
        groups: dict[str, list[float]] = {v: [] for v in experiment["variants"]}
        for obs in observations:
            if obs["platform"] != experiment["platform"]:
                excluded_platform += 1
                continue
            if experiment.get("window_id") and obs.get("window_id") != experiment["window_id"]:
                excluded_window += 1
                continue
            groups[obs["variant"]].append(float(obs["value"]))
        counts = {v: len(vals) for v, vals in groups.items()}
        minimum = experiment["min_sample_per_variant"]
        evaluation: dict[str, Any] = {
            "experiment_id": experiment_id,
            "metric": experiment["metric"],
            "platform": experiment["platform"],
            "method": "Welch two-sample t-test, normal approximation (math.erf); two-sided",
            "counts": counts,
            "min_sample_per_variant": minimum,
            "excluded_platform_mismatch": excluded_platform,
            "excluded_window_mismatch": excluded_window,
            "evaluated_at": time.time(),
        }
        if any(n < minimum for n in counts.values()):
            evaluation.update({
                "status": "inconclusive_insufficient_sample",
                "significant": False,
                "recommendation": "Keep collecting comparable observations per variant; no winner is declared.",
            })
        else:
            a_label, b_label = experiment["variants"]
            a_vals, b_vals = groups[a_label], groups[b_label]
            mean_a = sum(a_vals) / len(a_vals)
            mean_b = sum(b_vals) / len(b_vals)
            var_a = sum((v - mean_a) ** 2 for v in a_vals) / (len(a_vals) - 1)
            var_b = sum((v - mean_b) ** 2 for v in b_vals) / (len(b_vals) - 1)
            se = math.sqrt(var_a / len(a_vals) + var_b / len(b_vals))
            if se == 0:
                t_stat = 0.0 if mean_a == mean_b else math.inf
            else:
                t_stat = (mean_b - mean_a) / se
            p_value = 0.0 if math.isinf(t_stat) else _normal_two_sided_p(t_stat)
            significant = p_value < 0.05
            evaluation.update({
                "status": "significant" if significant else "not_significant",
                "significant": significant,
                "means": {a_label: mean_a, b_label: mean_b},
                "effect_b_minus_a": mean_b - mean_a,
                "effect_relative": ((mean_b - mean_a) / mean_a if mean_a else None),
                "t_statistic": t_stat,
                "p_value": p_value,
                "winner": (b_label if mean_b > mean_a else a_label) if significant else None,
                "recommendation": (
                    f"Variant {(b_label if mean_b > mean_a else a_label)} shows a statistically significant "
                    f"difference at p={p_value:.3g} for {experiment['metric']}. Confirm practical impact "
                    "and audience comparability before adopting."
                    if significant else
                    "No statistically significant difference at the 0.05 level with current comparable samples. "
                    "Treat variants as indistinguishable for now."
                ),
            })
        experiment["last_evaluation"] = evaluation
        _save_store(workdir, owner, store)
    return evaluation


# --------------------------------------------------------------------------
# Optimization profiles (versioned, human-applied only)
# --------------------------------------------------------------------------

def _active_profile(store: dict[str, Any]) -> dict[str, Any] | None:
    for profile in reversed(store.get("profiles", [])):
        if profile.get("status") == "active":
            return profile
    return None


def get_active_profile(workdir: Path, owner: str) -> dict[str, Any] | None:
    owner = _validate_owner(owner)
    with _LOCK:
        store = _load_store(workdir, owner)
    return _active_profile(store)


def propose_profile(workdir: Path, owner: str) -> dict[str, Any]:
    owner = _validate_owner(owner)
    intelligence = content_intelligence(workdir, owner)
    if intelligence["totals"]["usable_records"] == 0:
        raise PredictiveError(
            "No usable verified performance records yet; sync analytics before proposing an optimization profile.")
    by_platform = intelligence["by_platform"]
    topic_boosts: dict[str, float] = {}
    for topic, stats in intelligence["by_topic"].items():
        # Use the strongest platform relationship available for the topic.
        best_boost = 0.0
        for platform, platform_stats in by_platform.items():
            median = platform_stats["median_engagement_rate"]
            if median > 0:
                best_boost = max(best_boost, min(0.5, max(0.0, stats["median_engagement_rate"] / median - 1.0)))
        if best_boost > 0:
            topic_boosts[topic] = round(best_boost, 4)
    preferred_buckets = []
    for bucket, stats in intelligence["by_duration_bucket"].items():
        medians = [p["median_engagement_rate"] for p in by_platform.values() if p["median_engagement_rate"] > 0]
        reference = _median(medians) if medians else 0
        if reference and stats["median_engagement_rate"] >= reference:
            preferred_buckets.append(bucket)
    profile = {
        "version": 0,  # assigned under lock below
        "status": "draft",
        "created_at": time.time(),
        "adjustments": {
            "topic_boosts": topic_boosts,
            "preferred_duration_buckets": sorted(preferred_buckets),
            "best_hours_local": [w["hour_local"] for w in intelligence["publishing"]["best_windows_local"]],
        },
        "evidence": {
            "usable_records": intelligence["totals"]["usable_records"],
            "by_topic": intelligence["by_topic"],
            "by_duration_bucket": intelligence["by_duration_bucket"],
            "findings": intelligence["findings"],
            "limitations": intelligence["limitations"],
        },
        "history": [{"ts": time.time(), "event": "proposed"}],
    }
    with _LOCK:
        store = _load_store(workdir, owner)
        profile["version"] = len(store["profiles"]) + 1
        store["profiles"].append(profile)
        _save_store(workdir, owner, store)
    return profile


def list_profiles(workdir: Path, owner: str) -> dict[str, Any]:
    owner = _validate_owner(owner)
    with _LOCK:
        store = _load_store(workdir, owner)
    active = _active_profile(store)
    return {"profiles": store.get("profiles", []),
            "active_version": active["version"] if active else None}


def apply_profile(workdir: Path, owner: str, version: int) -> dict[str, Any]:
    owner = _validate_owner(owner)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise PredictiveError("version must be a positive integer")
    with _LOCK:
        store = _load_store(workdir, owner)
        target = next((p for p in store["profiles"] if p["version"] == version), None)
        if target is None:
            raise FileNotFoundError("Optimization profile version not found")
        if target["status"] != "draft":
            raise PredictiveError(f"Profile v{version} is {target['status']}; only drafts can be applied")
        for profile in store["profiles"]:
            if profile["status"] == "active":
                profile["status"] = "superseded"
                profile["history"].append({"ts": time.time(), "event": f"superseded_by_v{version}"})
        target["status"] = "active"
        target["history"].append({"ts": time.time(), "event": "applied"})
        _save_store(workdir, owner, store)
    return target


def rollback_profile(workdir: Path, owner: str) -> dict[str, Any]:
    owner = _validate_owner(owner)
    with _LOCK:
        store = _load_store(workdir, owner)
        active = _active_profile(store)
        if active is None:
            raise PredictiveError("No active optimization profile to roll back")
        previous = None
        for profile in reversed(store["profiles"]):
            if profile["status"] == "superseded":
                previous = profile
                break
        if previous is None:
            raise PredictiveError("No superseded profile version to roll back to")
        active["status"] = "rolled_back"
        active["history"].append({"ts": time.time(), "event": f"rolled_back_to_v{previous['version']}"})
        previous["status"] = "active"
        previous["history"].append({"ts": time.time(), "event": "reactivated_by_rollback"})
        _save_store(workdir, owner, store)
    return previous
