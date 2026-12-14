"""Phase 12 developer-platform primitives (pure, dependency-free).

Canonical webhook signing scheme, retry schedule, event catalogue and
URL-shape validation shared with the Next.js tier. The TypeScript
implementations (src/lib/developer/crypto.ts + policy.ts) must agree
byte-for-byte; both are covered by tests.

Signing: header ``ClipForge-Signature: t=<unix_seconds>,v1=<hex>`` where
``v1 = HMAC-SHA256(secret, "{t}.{raw_body}")``. Verification rejects stale
timestamps (default tolerance 300s) to bound replay, and compares in
constant time. Delivery is at-least-once: consumers must dedupe on event id.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import re
import time
from urllib.parse import urlsplit

EVENT_TYPES = (
    "source.received",
    "job.created",
    "job.started",
    "job.completed",
    "job.failed",
    "clips.generated",
    "render.started",
    "render.completed",
    "render.failed",
    "export.completed",
    "publishing.completed",
    "publishing.failed",
    "analytics.updated",
    "approval.required",
    "approval.completed",
    "test.ping",
)

API_VERSION = "2026-12-14"
SIGNATURE_HEADER = "ClipForge-Signature"
DEFAULT_TOLERANCE_SECONDS = 300

# Bounded delivery retry schedule (seconds before attempts 2..6).
RETRY_DELAYS_SECONDS = (60, 120, 300, 900, 3600, 14400)
MAX_DELIVERY_ATTEMPTS = 6

_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata",
    "instance-data",
}


def sign_payload(secret: str, timestamp: int, raw_body: bytes) -> str:
    """Return the hex HMAC-SHA256 signature for ``"{timestamp}.{body}"``."""
    message = f"{timestamp}.".encode() + raw_body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def signature_header(secret: str, raw_body: bytes, timestamp: int | None = None) -> str:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    return f"t={ts},v1={sign_payload(secret, ts, raw_body)}"


def verify_signature(
    secret: str,
    raw_body: bytes,
    header_value: str,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: int | None = None,
) -> bool:
    """Verify a ``t=...,v1=...`` header. Accepts comma-separated extra fields."""
    if not secret or not header_value:
        return False
    fields: dict[str, str] = {}
    try:
        for part in header_value.split(","):
            key, _, value = part.strip().partition("=")
            if key:
                fields[key.strip()] = value.strip()
        timestamp = int(fields["t"])
        provided = fields["v1"]
    except (KeyError, ValueError):
        return False
    current = int(time.time()) if now is None else int(now)
    if abs(current - timestamp) > tolerance_seconds:
        return False
    expected = sign_payload(secret, timestamp, raw_body)
    return hmac.compare_digest(expected, provided.lower())


_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")


def validate_webhook_url_shape(value: str) -> bool:
    """Registration-time shape check for webhook destinations.

    HTTPS on the default port only, no credentials/fragment/IP literals.
    Well-known cloud metadata hostnames rejected. DNS answers are (re)
    validated as globally routable at delivery time in the TS worker —
    shape alone is never sufficient.
    """
    if not value or len(value) > 2048:
        return False
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not host:
        return False
    if port not in (None, 443):
        return False
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return False
    if host in _METADATA_HOSTS or host.endswith(".internal"):
        return False
    try:
        ipaddress.ip_address(host)
        return False  # IP-literal destinations are not accepted
    except ValueError:
        pass
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):
        return False
    return bool(_HOST_RE.fullmatch(ascii_host))


def retry_delay_seconds(attempt: int) -> int | None:
    """Delay before the next attempt after ``attempt`` failures (1-based).

    Returns None when the attempt budget is exhausted.
    """
    if attempt < 1 or attempt >= MAX_DELIVERY_ATTEMPTS:
        return None
    return RETRY_DELAYS_SECONDS[attempt - 1]


def developer_capabilities() -> dict:
    return {
        "version": API_VERSION,
        "api_base": "/api/v1",
        "authentication": "Developer API key (Authorization: Bearer cf_live_... or X-API-Key); hash-only storage; scopes: read, execute",
        "scopes": ["read", "execute"],
        "events": list(EVENT_TYPES),
        "webhooks": {
            "signing": "ClipForge-Signature: t=<unix>,v1=<HMAC-SHA256 hex over '{t}.{rawBody}'>",
            "tolerance_seconds": DEFAULT_TOLERANCE_SECONDS,
            "delivery": "at-least-once, asynchronous; consumers dedupe on event_id",
            "max_attempts": MAX_DELIVERY_ATTEMPTS,
            "retry_delays_seconds": list(RETRY_DELAYS_SECONDS),
        },
        "rate_limit_header": "X-RateLimit-Limit / X-RateLimit-Remaining; 429 with Retry-After",
        "idempotency": "Idempotency-Key header on POST /api/v1/jobs derives a deterministic job UUID",
    }
