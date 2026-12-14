"""Phase 12 developer-platform primitives: signing, retry schedule, SSRF shape."""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from renderer.developer_platform import (
    EVENT_TYPES,
    MAX_DELIVERY_ATTEMPTS,
    developer_capabilities,
    retry_delay_seconds,
    sign_payload,
    signature_header,
    validate_webhook_url_shape,
    verify_signature,
)

BODY = b'{"event_id":"evt_1","type":"job.completed"}'
SECRET = "whsec_test_secret_for_signing_only"


def test_sign_verify_roundtrip():
    header = signature_header(SECRET, BODY, timestamp=1_800_000_000)
    assert header.startswith("t=1800000000,v1=")
    assert verify_signature(SECRET, BODY, header, now=1_800_000_000)


def test_verify_rejects_tampered_body_and_wrong_secret():
    header = signature_header(SECRET, BODY, timestamp=1_800_000_000)
    assert not verify_signature(SECRET, BODY + b"x", header, now=1_800_000_000)
    assert not verify_signature("other-secret", BODY, header, now=1_800_000_000)


def test_verify_rejects_stale_and_future_timestamps():
    header = signature_header(SECRET, BODY, timestamp=1_800_000_000)
    assert not verify_signature(SECRET, BODY, header, now=1_800_000_000 + 301)
    assert not verify_signature(SECRET, BODY, header, now=1_800_000_000 - 301)
    assert verify_signature(SECRET, BODY, header, now=1_800_000_000 + 300)


def test_verify_rejects_malformed_headers():
    assert not verify_signature(SECRET, BODY, "", now=1_800_000_000)
    assert not verify_signature(SECRET, BODY, "v1=abc", now=1_800_000_000)
    assert not verify_signature("", BODY, "t=1,v1=abc", now=1)
    assert not verify_signature(SECRET, BODY, "t=notanumber,v1=abc", now=1)


def test_signature_is_deterministic_and_matches_manual_hmac():
    import hashlib
    import hmac as hmac_mod

    expected = hmac_mod.new(SECRET.encode(), b"42." + BODY, hashlib.sha256).hexdigest()
    assert sign_payload(SECRET, 42, BODY) == expected
    assert sign_payload(SECRET, 42, BODY) == sign_payload(SECRET, 42, BODY)


def test_current_timestamp_header_verifies_now():
    header = signature_header(SECRET, BODY)
    assert verify_signature(SECRET, BODY, header)


def test_retry_schedule_bounded_and_increasing():
    delays = [retry_delay_seconds(a) for a in range(1, MAX_DELIVERY_ATTEMPTS)]
    assert delays == sorted(delays)
    assert all(d is not None and d > 0 for d in delays)
    assert retry_delay_seconds(MAX_DELIVERY_ATTEMPTS) is None
    assert retry_delay_seconds(0) is None


def test_webhook_url_shape_accepts_public_https():
    assert validate_webhook_url_shape("https://hooks.example.com/clipforge?x=1")
    assert validate_webhook_url_shape("https://EN.example.com:443/hook")
    assert validate_webhook_url_shape("https://a.b.co/hook")


def test_webhook_url_shape_rejects_unsafe_destinations():
    assert not validate_webhook_url_shape("http://hooks.example.com/hook")
    assert not validate_webhook_url_shape("https://127.0.0.1/hook")
    assert not validate_webhook_url_shape("https://[::1]/hook")
    assert not validate_webhook_url_shape("https://169.254.169.254/latest/meta-data/")
    assert not validate_webhook_url_shape("https://metadata.google.internal/hook")
    assert not validate_webhook_url_shape("https://hooks.example.com:8443/hook")
    assert not validate_webhook_url_shape("https://user:pass@hooks.example.com/hook")
    assert not validate_webhook_url_shape("https://hooks.example.com/hook#frag")
    assert not validate_webhook_url_shape("https://localhost/hook")
    assert not validate_webhook_url_shape("https://internal.example.internal/hook")
    assert not validate_webhook_url_shape("")
    assert not validate_webhook_url_shape("not a url")


def test_event_catalogue_covers_prompt_events():
    for event in (
        "job.created", "job.completed", "job.failed", "clips.generated",
        "render.completed", "export.completed", "publishing.completed",
        "analytics.updated", "approval.required",
    ):
        assert event in EVENT_TYPES


def test_capabilities_describe_only_real_behaviour():
    caps = developer_capabilities()
    assert caps["api_base"] == "/api/v1"
    assert "at-least-once" in caps["webhooks"]["delivery"]
    assert caps["webhooks"]["max_attempts"] == MAX_DELIVERY_ATTEMPTS


def test_capabilities_endpoint_includes_developer_platform():
    os.environ.setdefault("AVA2LON_STUDIO_API_KEY", "test-key")
    import importlib

    import api as api_module

    importlib.reload(api_module)
    client_caps = api_module.capabilities()
    assert "developer_platform" in client_caps
    assert client_caps["developer_platform"]["api_base"] == "/api/v1"
    _ = time.time()
