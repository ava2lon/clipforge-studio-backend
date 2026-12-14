"""Phase 13 billing primitives: integer money, periods, grace, signatures."""
from __future__ import annotations

import hashlib
import hmac
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from renderer.billing import (
    BILLING_EVENTS,
    PLAN_KEYS,
    add_months,
    billing_capabilities,
    format_minor_units,
    is_entitled,
    period_end,
    proration_credit_minor,
    verify_flutterwave_signature,
    verify_paystack_signature,
)

UTC = timezone.utc


def test_format_minor_units_exact():
    assert format_minor_units(0, "NGN") == "NGN 0.00"
    assert format_minor_units(5, "ngn") == "NGN 0.05"
    assert format_minor_units(150000, "NGN") == "NGN 1500.00"
    assert format_minor_units(123456789, "USD") == "USD 1234567.89"


def test_format_rejects_negative():
    try:
        format_minor_units(-1, "NGN")
        raise AssertionError("should raise")
    except ValueError:
        pass


def test_add_months_day_clamping():
    assert add_months(datetime(2026, 1, 31, tzinfo=UTC), 1) == datetime(2026, 2, 28, tzinfo=UTC)
    assert add_months(datetime(2027, 1, 31, tzinfo=UTC), 1) == datetime(2027, 2, 28, tzinfo=UTC)
    assert add_months(datetime(2024, 1, 31, tzinfo=UTC), 1) == datetime(2024, 2, 29, tzinfo=UTC)
    assert add_months(datetime(2026, 12, 15, tzinfo=UTC), 12) == datetime(2027, 12, 15, tzinfo=UTC)


def test_period_end_intervals():
    start = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
    assert period_end(start, "monthly") == datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    assert period_end(start, "annual") == datetime(2027, 3, 10, 12, 0, tzinfo=UTC)


def test_entitlement_grace_and_expiry():
    end = "2026-02-01T00:00:00Z"
    assert is_entitled("active", end, 3, datetime(2026, 1, 31, tzinfo=UTC))
    assert not is_entitled("active", end, 3, datetime(2026, 2, 2, tzinfo=UTC))
    assert is_entitled("past_due", end, 3, datetime(2026, 2, 3, tzinfo=UTC))
    assert not is_entitled("past_due", end, 3, datetime(2026, 2, 5, tzinfo=UTC))
    assert is_entitled("canceled", end, 0, datetime(2026, 1, 30, tzinfo=UTC))
    assert not is_entitled("expired", end, 3, datetime(2026, 1, 30, tzinfo=UTC))
    assert not is_entitled("pending", end, 3, datetime(2026, 1, 30, tzinfo=UTC))


def test_proration_integer_math():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 2, 1, tzinfo=UTC)
    mid = datetime(2026, 1, 16, tzinfo=UTC)
    credit = proration_credit_minor(3100, start, end, mid)
    assert 0 < credit < 3100
    assert proration_credit_minor(3100, start, end, end) == 0
    assert proration_credit_minor(3100, start, end, start) == 3100


def test_paystack_signature_roundtrip_and_tamper():
    secret = "sk_test_secret"
    body = b'{"event":"charge.success"}'
    sig = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    assert verify_paystack_signature(secret, body, sig)
    assert not verify_paystack_signature(secret, body + b"x", sig)
    assert not verify_paystack_signature("wrong", body, sig)
    assert not verify_paystack_signature(secret, body, None)


def test_flutterwave_signature():
    secret = "FLWSECK-test"
    digest = hashlib.sha256(secret.encode()).hexdigest()
    assert verify_flutterwave_signature(secret, digest)
    assert not verify_flutterwave_signature(secret, "deadbeef")
    assert not verify_flutterwave_signature(secret, None)


def test_capabilities_and_plan_keys():
    caps = billing_capabilities()
    assert PLAN_KEYS == ("free", "creator", "professional", "agency", "enterprise")
    for event in ("subscription.created", "payment.succeeded", "invoice.created", "usage.threshold_reached"):
        assert event in BILLING_EVENTS
    assert "integer minor units" in caps["money"]


def test_capabilities_endpoint_includes_billing():
    os.environ.setdefault("AVA2LON_STUDIO_API_KEY", "test-key")
    import importlib

    import api as api_module

    importlib.reload(api_module)
    caps = api_module.capabilities()
    assert caps["billing"]["providers"] == ["paystack", "flutterwave"]
