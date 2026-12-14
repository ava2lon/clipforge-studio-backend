"""Phase 14 marketplace primitives: semver, canonical hash, revenue, ratings."""
from __future__ import annotations
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from renderer.marketplace import (
    MARKETPLACE_EVENTS, MIN_REVIEWS_FOR_RATING, RESOURCE_CATEGORIES,
    canonical_stringify, compare_semver, is_compatible, marketplace_capabilities,
    payload_sha256, rating_display, split_revenue,
)

def test_semver_compare_and_invalid():
    assert compare_semver("1.2.3", "1.2.3") == 0
    assert compare_semver("2.0.0", "1.9.9") == 1
    assert compare_semver("1.0.0", "1.0.1") == -1
    assert compare_semver("bad", "1.0.0") == -1  # invalid compares as 0.0.0
    assert compare_semver("1.2", "0.0.0") == 0

def test_compatibility():
    assert is_compatible("1.14.0", "1.0.0") is True
    assert is_compatible("1.0.0", "2.0.0") is False
    assert is_compatible("1.14.0", None) is True
    assert is_compatible("1.14.0", "not-semver") is False
    assert is_compatible("1.14.0", 42) is False

def test_canonical_hash_key_order_independent():
    a = {"b": 1, "a": {"d": [1, 2], "c": True}}
    b = {"a": {"c": True, "d": [1, 2]}, "b": 1}
    assert canonical_stringify(a) == canonical_stringify(b)
    assert payload_sha256(a) == payload_sha256(b)
    assert payload_sha256(a) != payload_sha256({"b": 2, "a": {"d": [1, 2], "c": True}})
    assert len(payload_sha256(a)) == 64

def test_revenue_split_integer_floor_and_bounds():
    assert split_revenue(10000, 0) == {"creator_minor": 10000, "platform_minor": 0}
    assert split_revenue(10000, 2000) == {"creator_minor": 8000, "platform_minor": 2000}
    assert split_revenue(999, 3333)["platform_minor"] == (999 * 3333) // 10000
    assert split_revenue(100, 99999) == {"creator_minor": 0, "platform_minor": 100}
    assert split_revenue(100, -5) == {"creator_minor": 100, "platform_minor": 0}
    try:
        split_revenue(-1, 0); raise AssertionError("should raise")
    except ValueError:
        pass

def test_rating_display_threshold():
    assert MIN_REVIEWS_FOR_RATING == 3
    assert rating_display(0, None) == {"average": None, "count": 0, "sufficient": False}
    assert rating_display(2, 5.0)["sufficient"] is False  # never fabricate/display early
    assert rating_display(2, 5.0)["average"] is None
    assert rating_display(3, 4.5) == {"average": 4.5, "count": 3, "sufficient": True}
    assert rating_display(10, None)["sufficient"] is False

def test_capabilities_catalogue_no_executable_code_or_payout_claim():
    caps = marketplace_capabilities()
    assert caps["categories"] == list(RESOURCE_CATEGORIES)
    assert caps["executable_code"] is False
    assert "not implemented" in caps["payouts"]
    assert set(MARKETPLACE_EVENTS) <= set(caps["events"])
    for required in ("marketplace.resource.published", "marketplace.purchase.completed", "marketplace.review.created"):
        assert required in caps["events"]
