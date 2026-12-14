"""Phase 9 predictive analytics tests (verified-record fixtures, no providers)."""
import json
import os

import pytest
from fastapi.testclient import TestClient

import api as api_module
from api import app
from renderer import agent, predictive

client = TestClient(app)
OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
WORKER = "b" * 32
KEY = {"X-API-Key": "test-secret"}


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "test-secret")
    monkeypatch.setattr(api_module, "WORKDIR", tmp_path)
    return tmp_path


def record(idx=0, platform="youtube", rate=0.05, topics=None, duration=30.0,
           published=1_700_000_000, hour=10, views=1000, completion=None, alias=False):
    metrics = {"views": views, "likes": round(rate * views), "comments": 0, "shares": 0}
    if completion is not None:
        metrics["completion_rate"] = completion
    if alias:
        metrics = {"view_count": views, "like_count": round(rate * views),
                   "comment_count": 0, "share_count": 0}
    return {
        "platform": platform,
        "clip_key": f"job/{idx}",
        "provider_post_id": f"post-{idx}",
        "metrics": metrics,
        "topics": topics or [],
        "duration_seconds": duration,
        "published_at": published,
        "retrieved_at": published + 90000 + idx * 3600,
        "publish_hour_local": hour,
        "timezone": "UTC",
        "source": "fixture_provider",
    }


def ingest(workdir, rows, owner=OWNER):
    return predictive.ingest_records(workdir, owner, rows)


# ----------------------------------------------------------------------
# Normalization / ingestion
# ----------------------------------------------------------------------

def test_normalize_aliases_and_unavailable_stay_none():
    rec = predictive.normalize_record(record(alias=True))
    assert rec["metrics"]["views"] == 1000
    assert rec["metrics"]["likes"] == 50
    assert rec["metrics"]["watch_time_seconds"] is None
    assert rec["metric_availability"]["watch_time_seconds"] == "unavailable"
    assert rec["metric_availability"]["views"] == "measured"
    assert rec["engagement_basis"] == "engagement_per_view"
    assert rec["is_estimated"] is False


def test_rejects_estimated_invalid_and_unidentified():
    with pytest.raises(predictive.PredictiveError, match="estimated"):
        predictive.normalize_record({**record(), "estimated": True})
    bad = record(); bad["metrics"]["views"] = -5
    with pytest.raises(predictive.PredictiveError, match="non-negative"):
        predictive.normalize_record(bad)
    with pytest.raises(predictive.PredictiveError, match="requires"):
        predictive.normalize_record({"platform": "youtube", "views": 10})
    with pytest.raises(predictive.PredictiveError, match="platform"):
        predictive.normalize_record({**record(), "platform": "myspace"})


def test_ingest_idempotent_and_partial_rejection(workdir):
    rows = [record(i) for i in range(3)]
    first = ingest(workdir, rows)
    assert first["accepted"] == 3 and first["total_stored"] == 3
    again = ingest(workdir, rows)  # identical sync must not duplicate
    assert again["accepted"] == 3 and again["total_stored"] == 3
    mixed = ingest(workdir, [record(9), {"platform": "youtube"}])
    assert mixed["accepted"] == 1 and len(mixed["rejected"]) == 1
    assert mixed["rejected"][0]["index"] == 1


def test_list_pagination_platform_filter_owner_isolation(workdir):
    ingest(workdir, [record(i, platform="youtube") for i in range(4)] +
           [record(10 + i, platform="tiktok") for i in range(2)])
    page = predictive.list_records(workdir, OWNER, limit=2, offset=1)
    assert page["total"] == 6 and len(page["records"]) == 2
    tt = predictive.list_records(workdir, OWNER, platform="tiktok")
    assert tt["total"] == 2 and all(r["platform"] == "tiktok" for r in tt["records"])
    other = predictive.list_records(workdir, OTHER)
    assert other["total"] == 0


# ----------------------------------------------------------------------
# Prediction
# ----------------------------------------------------------------------

def test_predict_insufficient_data_is_explicit(workdir):
    ingest(workdir, [record(i) for i in range(3)])
    result = predictive.predict(workdir, OWNER, {"platform": "youtube"})
    assert result["status"] == "insufficient_data"
    assert result["confidence"] == "none"
    assert result["prediction"] is None
    assert any("need 7 more" in m for m in result["missing_data"])


def test_predict_platform_wide_range_and_confidence(workdir):
    rates = [0.02, 0.03, 0.04, 0.05, 0.06, 0.07, 0.08, 0.09, 0.10, 0.11, 0.12, 0.13]
    ingest(workdir, [record(i, rate=r) for i, r in enumerate(rates)])
    result = predictive.predict(workdir, OWNER, {"platform": "youtube"})
    assert result["status"] == "ok"
    assert result["confidence"] == "low"
    pred = result["prediction"]
    assert pred["subset"] == "platform_wide" and pred["sample_size"] == 12
    assert pred["engagement_rate_median"] == pytest.approx(0.075, abs=0.002)
    assert pred["engagement_rate_p25"] < pred["engagement_rate_median"] < pred["engagement_rate_p75"]
    assert pred["completion_rate"] is None
    assert any("completion rate is unavailable" in m for m in result["missing_data"])
    assert result["kind"] == "prediction" and "guarantee" in result["disclaimer"]


def test_predict_topic_subset_and_platform_separation(workdir):
    rows = [record(i, rate=0.20, topics=["gardening"]) for i in range(10)]
    rows += [record(20 + i, rate=0.02, topics=["rockets"]) for i in range(10)]
    rows += [record(40 + i, platform="tiktok", rate=0.50) for i in range(10)]
    ingest(workdir, rows)
    yt = predictive.predict(workdir, OWNER, {"platform": "youtube", "topics": ["gardening"]})
    assert yt["prediction"]["subset"] == "topic"
    assert yt["prediction"]["engagement_rate_median"] == pytest.approx(0.20, abs=0.002)
    tk = predictive.predict(workdir, OWNER, {"platform": "tiktok"})
    assert tk["prediction"]["engagement_rate_median"] == pytest.approx(0.50, abs=0.002)
    # Unknown platform topic falls back to platform-wide with downgrade note.
    fb = predictive.predict(workdir, OWNER, {"platform": "facebook"})
    assert fb["status"] == "insufficient_data"


def test_predict_completion_reported_when_measured(workdir):
    ingest(workdir, [record(i, completion=0.4) for i in range(12)])
    result = predictive.predict(workdir, OWNER, {"platform": "youtube"})
    assert result["prediction"]["completion_rate_p25"] == pytest.approx(0.4)


# ----------------------------------------------------------------------
# Intelligence + publishing optimization
# ----------------------------------------------------------------------

def test_insights_thresholds_best_windows_and_frequency(workdir):
    rows = [record(i, rate=0.10, topics=["gardening"], hour=18,
                   published=1_700_000_000 + i * 3 * 86400) for i in range(6)]
    rows += [record(10 + i, rate=0.03, topics=["rockets"], hour=9,
                    published=1_700_000_000 + i * 3 * 86400) for i in range(4)]  # below topic threshold
    ingest(workdir, rows)
    intel = predictive.content_intelligence(workdir, OWNER)
    assert "gardening" in intel["by_topic"]
    assert "rockets" not in intel["by_topic"]  # n=4 < 5: not reported as a pattern
    assert intel["publishing"]["best_windows_local"][0]["hour_local"] == 18
    assert intel["publishing"]["frequency"]["posts_per_week"] is not None
    assert any("below 5 records" in text for text in intel["limitations"])


def test_insights_empty_store_is_honest(workdir):
    intel = predictive.content_intelligence(workdir, OWNER)
    assert intel["totals"]["usable_records"] == 0
    assert intel["by_platform"] == {}
    assert any("No usable verified" in text for text in intel["limitations"])


def test_topic_fatigue_signal(workdir):
    rows = []
    base = 1_700_000_000
    for i in range(6):
        rows.append(record(i, rate=0.20, topics=["news"], published=base + i * 86400))
    for i in range(6):
        rows.append(record(10 + i, rate=0.08, topics=["news"], published=base + (10 + i) * 86400))
    ingest(workdir, rows)
    intel = predictive.content_intelligence(workdir, OWNER)
    assert intel["fatigue_signals"] and intel["fatigue_signals"][0]["topic"] == "news"
    assert any(f["kind"] == "possible_topic_fatigue" for f in intel["findings"])


# ----------------------------------------------------------------------
# Experiments
# ----------------------------------------------------------------------

def _experiment(workdir, **over):
    raw = {"name": "Hook test", "hypothesis": "Bold hook lifts engagement",
           "metric": "engagement_rate", "platform": "youtube",
           "variants": ["A", "B"], "min_sample_per_variant": 10}
    raw.update(over)
    return predictive.create_experiment(workdir, OWNER, raw)


def test_experiment_insufficient_then_significant(workdir):
    exp = _experiment(workdir)
    eid = exp["experiment_id"]
    for i in range(5):
        predictive.add_observation(workdir, OWNER, eid, {"variant": "A", "value": 1.0, "observation_id": f"a{i}"})
    early = predictive.evaluate_experiment(workdir, OWNER, eid)
    assert early["status"] == "inconclusive_insufficient_sample"
    for i in range(5, 40):
        predictive.add_observation(workdir, OWNER, eid, {"variant": "A", "value": 1.0 + (0.05 if i % 2 else -0.05), "observation_id": f"a{i}"})
        predictive.add_observation(workdir, OWNER, eid, {"variant": "B", "value": 2.0 + (0.05 if i % 2 else -0.05), "observation_id": f"b{i}"})
    result = predictive.evaluate_experiment(workdir, OWNER, eid)
    assert result["status"] == "significant" and result["significant"] is True
    assert result["winner"] == "B" and result["p_value"] < 0.05
    assert result["counts"] == {"A": 40, "B": 35}


def test_experiment_not_significant_and_platform_exclusion(workdir):
    exp = _experiment(workdir)
    eid = exp["experiment_id"]
    for i in range(15):
        jitter = 0.2 if i % 2 else -0.2
        predictive.add_observation(workdir, OWNER, eid, {"variant": "A", "value": 1.0 + jitter, "observation_id": f"a{i}"})
        predictive.add_observation(workdir, OWNER, eid, {"variant": "B", "value": 1.03 + jitter, "observation_id": f"b{i}"})
    # Wrong-platform observations are excluded and counted, never pooled.
    predictive.add_observation(workdir, OWNER, eid,
                               {"variant": "A", "value": 9.9, "observation_id": "x1", "platform": "tiktok"})
    dup = predictive.add_observation(workdir, OWNER, eid, {"variant": "A", "value": 1.0, "observation_id": "a0"})
    assert dup["deduplicated"] is True
    result = predictive.evaluate_experiment(workdir, OWNER, eid)
    assert result["excluded_platform_mismatch"] == 1
    assert result["status"] == "not_significant" and result["winner"] is None


# ----------------------------------------------------------------------
# Optimization profiles + agent feedback loop safety
# ----------------------------------------------------------------------

def _strong_gardening(workdir):
    rows = [record(i, rate=0.20, topics=["gardening"], duration=45) for i in range(8)]
    rows += [record(20 + i, rate=0.04, topics=["rockets"], duration=45) for i in range(8)]
    ingest(workdir, rows)


def test_profile_lifecycle_draft_apply_supersede_rollback(workdir):
    _strong_gardening(workdir)
    v1 = predictive.propose_profile(workdir, OWNER)
    assert v1["status"] == "draft" and v1["version"] == 1
    assert predictive.get_active_profile(workdir, OWNER) is None  # never auto-applied
    applied = predictive.apply_profile(workdir, OWNER, 1)
    assert applied["status"] == "active"
    assert applied["adjustments"]["topic_boosts"].get("gardening", 0) > 0
    v2 = predictive.propose_profile(workdir, OWNER)
    predictive.apply_profile(workdir, OWNER, v2["version"])
    profiles = predictive.list_profiles(workdir, OWNER)["profiles"]
    assert [p["status"] for p in profiles] == ["superseded", "active"]
    rolled = predictive.rollback_profile(workdir, OWNER)
    assert rolled["version"] == 1 and rolled["status"] == "active"
    with pytest.raises(predictive.PredictiveError):
        predictive.apply_profile(workdir, OWNER, 1)  # no longer a draft


def test_profile_requires_records(workdir):
    with pytest.raises(predictive.PredictiveError, match="No usable verified"):
        predictive.propose_profile(workdir, OWNER)


def test_agent_selection_uses_active_profile_only_when_enabled(workdir, monkeypatch):
    monkeypatch.setattr(api_module, "WORKDIR", workdir)
    job_dir = workdir / WORKER
    (job_dir / "clips").mkdir(parents=True)
    clips = []
    for i, (score, topic) in enumerate([(80, "rockets"), (79, "gardening")], 1):
        clips.append({"name": f"clip-{i:02d}.mp4", "duration": 45.0, "score": score,
                      "transcript": f"about {topic}", "captions": [],
                      "intelligence": {"topics": [topic]}})
    (job_dir / "clipforge_manifest.json").write_text(
        json.dumps({"job_id": WORKER, "clips": clips}), encoding="utf-8")
    _strong_gardening(workdir)
    v1 = predictive.propose_profile(workdir, OWNER)

    def run_selection(enabled):
        wf = agent.create_workflow(OWNER, "sel", {
            "source": {"type": "existing_job", "worker_job_id": WORKER},
            "target_count": 1, "approval_policy": "manual",
            "use_optimization_profile": enabled}, workdir)
        detail = agent.tool_select_clips(wf, workdir)
        return detail, wf["clips"][0]["filename"]

    detail_off, picked_off = run_selection(False)
    assert picked_off == "clip-01.mp4" and "optimization profile" not in detail_off
    # Draft alone must not change ranking.
    detail_draft, picked_draft = run_selection(True)
    assert picked_draft == "clip-01.mp4"
    predictive.apply_profile(workdir, OWNER, v1["version"])
    detail_on, picked_on = run_selection(True)
    assert picked_on == "clip-02.mp4"  # gardening boost (bounded) flips the near-tie
    assert "approved optimization profile v1" in detail_on


def test_analytics_review_separates_facts_predictions_recommendations(workdir):
    _strong_gardening(workdir)
    report = agent.analytics_review(OWNER, workdir)
    assert set(report) >= {"facts", "predictions", "recommendations", "proposed_optimization_profile"}
    assert report["facts"]["usable_records"] == 16
    assert report["predictions"] and "disclaimer" in report["predictions"][0] or report["predictions"][0]["status"] == "insufficient_data"
    assert report["proposed_optimization_profile"]["status"] == "draft"
    # Review must not activate the proposal.
    assert predictive.get_active_profile(workdir, OWNER) is None


# ----------------------------------------------------------------------
# API surface
# ----------------------------------------------------------------------

def test_api_analytics_flow_and_auth(workdir):
    unauth = client.post("/agent/analytics/predict", json={"owner_user_id": OWNER, "platform": "youtube"})
    assert unauth.status_code in (401, 403)
    batch = client.post("/agent/analytics/records", headers=KEY,
                        json={"owner_user_id": OWNER, "records": [record(i) for i in range(12)]})
    assert batch.status_code == 201 and batch.json()["accepted"] == 12
    pred = client.post("/agent/analytics/predict", headers=KEY,
                       json={"owner_user_id": OWNER, "platform": "youtube", "duration_seconds": 30})
    assert pred.status_code == 200 and pred.json()["status"] == "ok"
    listed = client.get(f"/agent/analytics/records?owner_user_id={OTHER}", headers=KEY)
    assert listed.json()["total"] == 0  # isolation
    exp = client.post("/agent/analytics/experiments", headers=KEY, json={
        "owner_user_id": OWNER, "name": "T", "hypothesis": "H", "metric": "views",
        "platform": "youtube", "variants": ["A", "B"], "min_sample_per_variant": 5})
    assert exp.status_code == 201
    eid = exp.json()["experiment_id"]
    obs = client.post(f"/agent/analytics/experiments/{eid}/observations", headers=KEY,
                      json={"owner_user_id": OWNER, "variant": "A", "value": 3})
    assert obs.status_code == 201
    ev = client.post(f"/agent/analytics/experiments/{eid}/evaluate", headers=KEY,
                     json={"owner_user_id": OWNER})
    assert ev.json()["status"] == "inconclusive_insufficient_sample"
    prof = client.post("/agent/analytics/profiles/propose", headers=KEY, json={"owner_user_id": OWNER})
    assert prof.status_code == 201 and prof.json()["status"] == "draft"
    ver = prof.json()["version"]
    applied = client.post(f"/agent/analytics/profiles/{ver}/apply", headers=KEY, json={"owner_user_id": OWNER})
    assert applied.json()["status"] == "active"
    review = client.post("/agent/analytics-review", headers=KEY, json={"owner_user_id": OWNER})
    assert review.status_code == 200 and "facts" in review.json()
    caps = client.get("/capabilities", headers=KEY)
    assert caps.json()["predictive_analytics"]["model"].startswith("baseline")
