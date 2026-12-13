"""Failure classification for ClipForge jobs.

Categories are derived from the pipeline's own stable error messages.
Permanent failures describe inputs that deterministically cannot succeed on
retry with the same source and options; retryable failures are transient or
unknown (bounded by the existing attempt cap in ``JobStore.retry_failed``).
"""
from __future__ import annotations

INVALID_MEDIA = "invalid_media"
QUOTA_DURATION = "quota_duration"
NO_CLIPS = "no_clips"
INTERRUPTED = "interrupted"
WORKER_UNAVAILABLE = "worker_unavailable"
DOWNLOAD_TRANSIENT = "download_transient"
TIMEOUT = "timeout"
UNKNOWN = "unknown"

RETRYABLE_CATEGORIES = frozenset({INTERRUPTED, WORKER_UNAVAILABLE, DOWNLOAD_TRANSIENT, TIMEOUT, UNKNOWN})
PERMANENT_CATEGORIES = frozenset({INVALID_MEDIA, QUOTA_DURATION, NO_CLIPS})

_PERMANENT_PATTERNS: tuple[tuple[str, str], ...] = (
    (QUOTA_DURATION, "exceeds the remaining plan allocation"),
    (QUOTA_DURATION, "configured maximum source duration"),
    (QUOTA_DURATION, "ceiling is invalid"),
    (NO_CLIPS, "No suitable speech-led clips"),
    (INVALID_MEDIA, "finite positive duration"),
    (INVALID_MEDIA, "must contain a video stream"),
    (INVALID_MEDIA, "Unsupported source content type"),
    (INVALID_MEDIA, "exceeds configured maximum source size"),
    (INVALID_MEDIA, "Downloaded source is empty"),
    (INVALID_MEDIA, "redirected outside"),
    (INVALID_MEDIA, "empty or missing"),
    (INVALID_MEDIA, "has no valid"),
)

_RETRYABLE_PATTERNS: tuple[tuple[str, str], ...] = (
    (WORKER_UNAVAILABLE, "worker is unavailable"),
    (WORKER_UNAVAILABLE, "Worker submission failed"),
    (WORKER_UNAVAILABLE, "worker submission failed"),
    (WORKER_UNAVAILABLE, "worker queue is full"),
    (WORKER_UNAVAILABLE, "queue is full"),
    (INTERRUPTED, "interrupted"),
    (INTERRUPTED, "stalled"),
    (TIMEOUT, "timed out"),
    (TIMEOUT, "timeout"),
    (DOWNLOAD_TRANSIENT, "urlopen error"),
    (DOWNLOAD_TRANSIENT, "Temporary"),
    (DOWNLOAD_TRANSIENT, "temporary"),
    (DOWNLOAD_TRANSIENT, "Connection"),
)


def classify_failure(reason: str | None) -> str:
    """Return the failure category for a failure reason (UNKNOWN when unclear)."""
    text = reason or ""
    for category, needle in _PERMANENT_PATTERNS:
        if needle in text:
            return category
    for category, needle in _RETRYABLE_PATTERNS:
        if needle in text:
            return category
    return UNKNOWN


def is_retryable(category: str | None) -> bool | None:
    """Whether a stored category permits retry; None when no category is stored."""
    if category is None:
        return None
    if category in PERMANENT_CATEGORIES:
        return False
    return category in RETRYABLE_CATEGORIES
