"""Phase 14 marketplace primitives (pure, dependency-free).

Cross-language contract with the Next.js tier (src/lib/marketplace/policy.ts):
- resources are validated JSON-data payloads, never executable code;
- payload integrity is SHA-256 of canonical (sorted-key) JSON;
- revenue split is integer minor units (basis points, floor);
- a rating average is only meaningful with >= 3 real reviews.
"""
from __future__ import annotations

import hashlib
import json

MARKETPLACE_APP_VERSION = "1.14.0"

MARKETPLACE_EVENTS = (
    "marketplace.resource.published",
    "marketplace.resource.updated",
    "marketplace.resource.removed",
    "marketplace.purchase.completed",
    "marketplace.purchase.refunded",
    "marketplace.review.created",
)

RESOURCE_CATEGORIES = (
    "editing_preset", "caption_style", "brand_kit", "export_config", "agent_workflow",
    "ai_clipping_profile", "broll_package", "motion_graphics", "intro_outro",
    "remotion_template", "automation_integration",
)

STUDIO_APPLIABLE = ("editing_preset", "caption_style", "brand_kit", "export_config")

CATEGORY_CAPABILITIES = {
    "editing_preset": ["studio"],
    "caption_style": ["studio"],
    "brand_kit": ["studio"],
    "export_config": ["studio"],
    "agent_workflow": ["agent.workflows"],
    "ai_clipping_profile": ["ai.clipping"],
    "broll_package": ["studio.broll"],
    "motion_graphics": ["studio"],
    "intro_outro": ["studio"],
    "remotion_template": ["render.remotion"],
    "automation_integration": ["api"],
}

MIN_REVIEWS_FOR_RATING = 3


def _parse_semver(value: str):
    parts = str(value).strip().split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def compare_semver(a: str, b: str) -> int:
    pa = _parse_semver(a) or (0, 0, 0)
    pb = _parse_semver(b) or (0, 0, 0)
    return (pa > pb) - (pa < pb)


def is_compatible(client_version: str, min_version) -> bool:
    if min_version is None:
        return True
    if not isinstance(min_version, str) or _parse_semver(min_version) is None:
        return False
    return compare_semver(client_version, min_version) >= 0


def canonical_stringify(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_sha256(payload) -> str:
    return hashlib.sha256(canonical_stringify(payload).encode()).hexdigest()


def split_revenue(amount_minor: int, commission_bps: int) -> dict:
    if amount_minor < 0:
        raise ValueError("amount_minor must be non-negative")
    bps = max(0, min(10000, int(commission_bps)))
    platform = (int(amount_minor) * bps) // 10000
    return {"creator_minor": int(amount_minor) - platform, "platform_minor": platform}


def rating_display(review_count: int, average) -> dict:
    count = max(0, int(review_count))
    sufficient = count >= MIN_REVIEWS_FOR_RATING and isinstance(average, (int, float))
    return {"average": average if sufficient else None, "count": count, "sufficient": sufficient}


def marketplace_capabilities() -> dict:
    return {
        "categories": list(RESOURCE_CATEGORIES),
        "studio_appliable": list(STUDIO_APPLIABLE),
        "app_version": MARKETPLACE_APP_VERSION,
        "events": list(MARKETPLACE_EVENTS),
        "executable_code": False,
        "payouts": "not implemented; revenue is ledgered per purchase only",
    }
