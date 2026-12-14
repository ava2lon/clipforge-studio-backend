"""Phase 11 observability and enterprise runtime controls.

Single home for:
- correlation-id propagation (contextvar + header helpers),
- structured, redacted JSON logging (never logs secrets, tokens, or
  signed URLs),
- startup environment validation,
- a small in-memory per-client rate limiter for job submission,
- workload-class / capacity configuration surfaced in /ops/status.

Deliberately dependency-free: the deployment is a single-process worker
with a bounded thread pool (see renderer/jobs.py), and introducing a
metrics stack is out of scope until scale measurements justify it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from contextvars import ContextVar
from typing import Any

logger = logging.getLogger("clipforge")

_correlation_id: ContextVar[str] = ContextVar("clipforge_correlation_id", default="-")
_STARTED_AT = time.time()

_CORRELATION_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SECRET_PATTERNS = [
    (re.compile(r"(?i)(x-api-key|api[_-]?key|authorization|token|secret|password)([\"' :=]+)[^\s,\"']+"), r"\1\2<redacted>"),
    (re.compile(r"https?://[^\s\"']+"), "<url-redacted>"),
]


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:16]


def sanitise_correlation_id(value: str | None) -> str:
    if value and _CORRELATION_RE.match(value.strip()):
        return value.strip()
    return new_correlation_id()


def set_correlation_id(value: str) -> None:
    _correlation_id.set(value)


def get_correlation_id() -> str:
    return _correlation_id.get()


def redact(text: str) -> str:
    """Strip URLs (which may carry signed tokens) and credential-looking pairs."""
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def log_event(event: str, **fields: Any) -> None:
    """Emit one structured JSON log line with the correlation id attached."""
    payload: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "level": "INFO",
        "event": event,
        "correlation_id": get_correlation_id(),
    }
    for key, value in fields.items():
        payload[key] = redact(str(value))[:500] if isinstance(value, str) else value
    try:
        logger.info(json.dumps(payload, default=str))
    except Exception:
        logger.info("event=%s correlation_id=%s", event, get_correlation_id())


def uptime_seconds() -> float:
    return round(time.time() - _STARTED_AT, 3)


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default


def workload_classes() -> dict[str, Any]:
    """Configurable capacity classes.

    The worker is a single bounded pool today: ingestion/transcription/
    clipping share job slots (backpressure via the store's max_active gate)
    and rendering additionally respects a global render concurrency cap.
    These knobs exist so operators can bound each class without code
    changes; separate pools are introduced only when measured queueing
    justifies them (documented in docs/phase11-audit.md).
    """
    max_workers = _int_env("CLIPFORGE_MAX_WORKERS", 1)
    return {
        "ingestion_transcription_clipping": {
            "max_active_jobs": _int_env("CLIPFORGE_MAX_ACTIVE_JOBS", max_workers * 3),
            "note": "bounded by the job store gate; excess submissions are rejected, never queued unboundedly",
        },
        "rendering": {
            "max_concurrent_renders": _int_env("CLIPFORGE_MAX_RENDER_CONCURRENCY", max_workers * 3),
            "max_active_per_job": 3,
        },
    }


def enterprise_capabilities() -> dict[str, Any]:
    return {
        "observability": {
            "correlation_id_header": "X-Correlation-ID",
            "structured_logs": "json lines via renderer.observability.log_event (secrets and URLs redacted)",
            "ops_status_endpoint": "GET /ops/status (API key required)",
            "health_endpoints": ["/health", "/healthz"],
        },
        "workload_classes": workload_classes(),
        "rate_limits": {
            "job_submission_per_minute_per_ip": _int_env("CLIPFORGE_JOB_SUBMIT_RATE_PER_MINUTE", 60),
        },
        "reliability": {
            "max_attempts": 3,
            "backoff": "exponential with jitter (renderer.failure_policy)",
            "stalled_job_detection": "enabled (CLIPFORGE_STALLED_JOB_SECONDS)",
            "idempotent_submission": "client_job_id reconciliation in renderer.jobs.create_job",
        },
    }


def validate_runtime_env() -> list[str]:
    """Return configuration problems; raises only in production when the API key is missing."""
    problems: list[str] = []
    if not os.getenv("AVA2LON_STUDIO_API_KEY"):
        problems.append("AVA2LON_STUDIO_API_KEY is not set (authenticated endpoints return 503)")
    environment = os.getenv("CLIPFORGE_ENV", "").strip().lower()
    if environment == "production" and problems:
        raise RuntimeError("Refusing to start in production with invalid configuration: " + "; ".join(problems))
    return problems


class RateLimiter:
    """Fixed-window per-key limiter (in-memory; single-process deployment)."""

    def __init__(self, limit_per_minute: int, window_seconds: float = 60.0) -> None:
        self.limit = max(1, limit_per_minute)
        self.window = window_seconds
        self._hits: dict[str, tuple[float, int]] = {}

    def allow(self, key: str, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        window_start, count = self._hits.get(key, (current, 0))
        if current - window_start >= self.window:
            window_start, count = current, 0
        count += 1
        self._hits[key] = (window_start, count)
        return count <= self.limit


def build_ops_status(runtime: dict[str, Any]) -> dict[str, Any]:
    """Operator-facing summary. Carries counts/rates only — no user data, no secrets."""
    operations = runtime.get("operations") or {}
    queue = runtime.get("queue") or {}
    storage = runtime.get("storage") or {}
    return {
        "status": "ok",
        "uptime_seconds": uptime_seconds(),
        "correlation_id": get_correlation_id(),
        "config_problems": validate_runtime_env() if os.getenv("CLIPFORGE_ENV", "").lower() != "production" else [],
        "jobs_by_state": runtime.get("jobs_by_state") or {},
        "queue": queue,
        "operations": operations,
        "workload_classes": workload_classes(),
        "storage": {
            "free_bytes": storage.get("free_bytes"),
            "used_bytes": storage.get("used_bytes"),
            "retention_seconds": storage.get("retention_seconds"),
        },
        "alerts": _derive_alerts(runtime),
    }


def _derive_alerts(runtime: dict[str, Any]) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    queue = runtime.get("queue") or {}
    active = int(queue.get("active_jobs") or 0)
    max_active = int(queue.get("max_active_jobs") or 0)
    if max_active and active >= max_active:
        alerts.append({"level": "warning", "code": "queue_saturated", "detail": "Active jobs at configured maximum; new submissions will be rejected until slots free."})
    storage = runtime.get("storage") or {}
    total = int(storage.get("total_bytes") or 0)
    free = int(storage.get("free_bytes") or 0)
    if total and free / total < 0.1:
        alerts.append({"level": "critical", "code": "disk_low", "detail": "Less than 10% of the workdir filesystem is free."})
    operations = runtime.get("operations") or {}
    stalled = operations.get("stalled_jobs")
    if isinstance(stalled, int) and stalled > 0:
        alerts.append({"level": "warning", "code": "stalled_jobs", "detail": f"{stalled} job(s) exceeded the stalled threshold."})
    return alerts
