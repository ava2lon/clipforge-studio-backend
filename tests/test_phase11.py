"""Phase 11 enterprise foundations: correlation, headers, ops status, limits."""

import pytest
from fastapi.testclient import TestClient

from api import app
from renderer.observability import (
    RateLimiter,
    build_ops_status,
    enterprise_capabilities,
    redact,
    sanitise_correlation_id,
    validate_runtime_env,
    workload_classes,
)

client = TestClient(app)


def test_correlation_id_is_echoed_and_generated():
    generated = client.get("/health")
    assert generated.status_code == 200
    assert generated.headers.get("X-Correlation-ID")

    echoed = client.get("/health", headers={"X-Correlation-ID": "trace-123"})
    assert echoed.headers["X-Correlation-ID"] == "trace-123"

    hostile = client.get("/health", headers={"X-Correlation-ID": "bad id with spaces <script>"})
    assert "bad id" not in hostile.headers["X-Correlation-ID"]
    assert "<script>" not in hostile.headers["X-Correlation-ID"]


def test_security_headers_present_on_api_responses():
    response = client.get("/health")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_health_reports_uptime_without_breaking_shape():
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["version"]
    assert isinstance(body["uptime_seconds"], (int, float))


def test_correlation_id_sanitisation():
    assert sanitise_correlation_id("abc-123_X.y") == "abc-123_X.y"
    assert sanitise_correlation_id("has space") != "has space"
    assert sanitise_correlation_id(None)
    assert sanitise_correlation_id("")


def test_ops_status_requires_api_key(monkeypatch):
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    assert client.get("/ops/status").status_code == 401
    response = client.get("/ops/status", headers={"X-API-Key": "test-secret"})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert "jobs_by_state" in body
    assert "queue" in body
    assert "workload_classes" in body
    assert "storage" in body
    # No secrets or signed URLs may leak into operator status.
    assert "test-secret" not in response.text


def test_capabilities_expose_enterprise_section():
    body = client.get("/capabilities").json()
    enterprise = body["enterprise"]
    assert enterprise["observability"]["correlation_id_header"] == "X-Correlation-ID"
    assert enterprise["reliability"]["max_attempts"] == 3
    assert "rendering" in enterprise["workload_classes"]
    assert enterprise["rate_limits"]["job_submission_per_minute_per_ip"] >= 1


def test_rate_limiter_burst_and_window_reset():
    limiter = RateLimiter(limit_per_minute=3)
    assert [limiter.allow("ip", now=1000.0) for _ in range(3)] == [True, True, True]
    assert limiter.allow("ip", now=1001.0) is False
    assert limiter.allow("other-ip", now=1001.0) is True
    assert limiter.allow("ip", now=1061.0) is True


def test_redaction_strips_secrets_and_signed_urls():
    sample = (
        "token=abc123secret https://proj.supabase.co/storage/v1/object/sign/videos/a.mp4?token=zzz "
        "X-API-Key: hunter2 Authorization: Bearer q"
    )
    result = redact(sample)
    for leaked in ("abc123secret", "zzz", "hunter2", "supabase.co"):
        assert leaked not in result


def test_runtime_env_validation(monkeypatch):
    monkeypatch.delenv("AVA2LON_STUDIO_API_KEY", raising=False)
    monkeypatch.delenv("CLIPFORGE_ENV", raising=False)
    assert validate_runtime_env()  # reported, not fatal outside production

    monkeypatch.setenv("CLIPFORGE_ENV", "production")
    with pytest.raises(RuntimeError):
        validate_runtime_env()

    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "present")
    assert validate_runtime_env() == []


def test_workload_classes_and_ops_alerts():
    classes = workload_classes()
    assert classes["rendering"]["max_concurrent_renders"] >= 1
    assert classes["rendering"]["max_active_per_job"] == 3
    assert enterprise_capabilities()["workload_classes"] == classes

    saturated = build_ops_status({
        "jobs_by_state": {},
        "queue": {"active_jobs": 3, "max_active_jobs": 3},
        "operations": {},
        "storage": {"total_bytes": 100, "free_bytes": 5, "retention_seconds": 3600},
    })
    codes = {alert["code"] for alert in saturated["alerts"]}
    assert "queue_saturated" in codes
    assert "disk_low" in codes

    healthy = build_ops_status({
        "jobs_by_state": {},
        "queue": {"active_jobs": 0, "max_active_jobs": 3},
        "operations": {},
        "storage": {"total_bytes": 100, "free_bytes": 90, "retention_seconds": 3600},
    })
    assert healthy["alerts"] == []
