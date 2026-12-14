"""Phase 13 billing primitives (pure, dependency-free, integer money only).

Cross-language contract with the Next.js tier (src/lib/billing/policy.ts):
- money is always integer minor units (kobo/cents); formatting uses string
  math, never floats;
- subscription periods are calendar months/years with day clamping;
- entitlement is active through period end plus a configurable grace window;
- provider webhook signatures: Paystack HMAC-SHA512(secret, rawBody),
  Flutterwave SHA-256(secret) compared against the `verif-hash` header.
"""
from __future__ import annotations

import calendar
import hashlib
import hmac
from datetime import datetime, timezone

BILLING_EVENTS = (
    "subscription.created",
    "subscription.updated",
    "subscription.canceled",
    "subscription.expired",
    "payment.succeeded",
    "payment.failed",
    "invoice.created",
    "usage.threshold_reached",
    "entitlement.updated",
)

PLAN_KEYS = ("free", "creator", "professional", "agency", "enterprise")
PROFILE_PLAN_MAP = {
    "free": "Free",
    "creator": "Creator",
    "professional": "Pro",
    "agency": "Agency",
    "enterprise": "Agency",  # legacy enum has no Enterprise value (documented)
}


def format_minor_units(amount_minor: int, currency: str) -> str:
    """Exact decimal rendering of integer minor units (no float arithmetic)."""
    if amount_minor < 0:
        raise ValueError("amount_minor must be non-negative")
    major, minor = divmod(int(amount_minor), 100)
    code = (currency or "").upper()
    return f"{code} {major}.{minor:02d}"


def add_months(moment: datetime, months: int) -> datetime:
    """Calendar month addition with day clamping (Jan 31 + 1mo -> Feb 28/29)."""
    month_index = (moment.year * 12 + (moment.month - 1)) + months
    year, month0 = divmod(month_index, 12)
    month = month0 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def period_end(start: datetime, interval: str) -> datetime:
    if interval == "monthly":
        return add_months(start, 1)
    if interval == "annual":
        return add_months(start, 12)
    raise ValueError(f"unknown interval: {interval}")


def is_entitled(status: str, period_end_iso: str | None, grace_days: int, now: datetime) -> bool:
    """Entitlement holds for active/trialing; past_due holds through grace."""
    if status in ("expired", "canceled"):
        # canceled still entitled until period end (handled by caller passing
        # status 'canceled' with future period end below)
        pass
    if status not in ("active", "trialing", "past_due", "canceled"):
        return False
    if not period_end_iso:
        return status in ("active", "trialing")
    end = datetime.fromisoformat(period_end_iso.replace("Z", "+00:00"))
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    if now < end:
        return True
    if status == "past_due" and grace_days > 0:
        from datetime import timedelta

        return now < end + timedelta(days=int(grace_days))
    return False


def proration_credit_minor(price_minor: int, period_start: datetime, period_end_dt: datetime, change_at: datetime) -> int:
    """Unused-portion credit in integer minor units (floor). Pure arithmetic."""
    total = int((period_end_dt - period_start).total_seconds())
    remaining = int((period_end_dt - change_at).total_seconds())
    if total <= 0 or remaining <= 0:
        return 0
    remaining = min(remaining, total)
    return (int(price_minor) * remaining) // total


def verify_paystack_signature(secret: str, raw_body: bytes, header_value: str | None) -> bool:
    if not secret or not header_value:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, header_value.strip().lower())


def verify_flutterwave_signature(secret: str, header_value: str | None) -> bool:
    if not secret or not header_value:
        return False
    digest = hashlib.sha256(secret.encode()).hexdigest()
    return hmac.compare_digest(digest, header_value.strip().lower())


def billing_capabilities() -> dict:
    return {
        "plans": list(PLAN_KEYS),
        "intervals": ["monthly", "annual"],
        "providers": ["paystack", "flutterwave"],
        "money": "integer minor units only; no floating-point financial arithmetic",
        "events": list(BILLING_EVENTS),
        "checkout_requires": "server-side provider verification; browser redirects never activate entitlements",
        "prices_configured_by_admin": True,
    }
