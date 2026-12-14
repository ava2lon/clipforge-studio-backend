"""Phase 8 autonomous content agent tests (deterministic fakes, no rendering/models)."""
import json
import time

import pytest
from fastapi.testclient import TestClient

import api
from api import app
from renderer import agent, jobs

client = TestClient(app)
OWNER = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
WORKER = "a" * 32


def _manifest(tmp_path):
    job_dir = tmp_path / WORKER
    (job_dir / "clips").mkdir(parents=True)
    clips = []
    for i, (score, topic) in enumerate([(90, "rockets"), (70, "gardening"), (50, "rockets")], 1):
        clips.append({
            "name": f"clip-{i:02d}.mp4", "duration": 10.0, "score": score,
            "transcript": f"Episode part {i} about {topic} today",
            "captions": [{"start": 0.0, "end": 2.0, "text": f"Talking about {topic}"}],
            "intelligence": {"topics": [topic]},
            "generated_metadata": {"title": f"Clip {i} title about {topic}"},
        })
    (job_dir / "clipforge_manifest.json").write_text(
        json.dumps({"job_id": WORKER, "clips": clips, "analysis": {"aspect_ratio": "9:16"}}), encoding="utf-8")


@pytest.fixture
def harness(tmp_path, monkeypatch):
    _manifest(tmp_path)
    monkeypatch.setenv("CLIPFORGE_AGENT_POLL_SECONDS", "0.01")
    monkeypatch.setattr(jobs, "_WORKDIR", tmp_path)
    monkeypatch.setattr(api, "WORKDIR", tmp_path)
    monkeypatch.setattr(jobs, "get_job", lambda wid: {"state": "COMPLETED"} if wid == WORKER else None)
    calls = {"metadata": [], "edits": [], "renders": []}

    def fake_metadata(job_id, filename, preset_id=None, tone=None):
        calls["metadata"].append(filename)
        return {"metadata": {"title": f"Title {filename}", "description": "A description",
                             "hashtags": ["clipforge", "test"], "hook": "Hook"},
                "validation": {"valid": True, "errors": []}, "model_usage": {"calls": 1}}

    def fake_create_edit(job_id, filename, workdir, settings):
        calls["edits"].append((filename, dict(settings)))
        return {"edit_id": "e" * 32, "state": "SAVED"}

    def fake_render(job_id, edit_id, workdir):
        calls["renders"].append(edit_id)
        return {"edit_id": edit_id, "state": "QUEUED"}

    monkeypatch.setattr(jobs, "regenerate_clip_metadata", fake_metadata)
    monkeypatch.setattr(jobs, "create_clip_edit", fake_create_edit)
    monkeypatch.setattr(jobs, "render_clip_edit", fake_render)
    monkeypatch.setattr(jobs, "get_clip_edit",
                        lambda job_id, edit_id, workdir: {"edit_id": edit_id, "state": "COMPLETED", "settings": {}})
    return tmp_path, calls


def _config(**overrides):
    config = {
        "source": {"type": "existing_job", "worker_job_id": WORKER,
                   "supabase_job_id": "33333333-3333-4333-8333-333333333333"},
        "target_count": 2,
        "approval_policy": "auto_publish_explicit",
        "publish_authorized": True,
        "editing_preset": "business",
        "export_preset": "tiktok",
        "publish": {"provider": "tiktok", "preset_id": "tiktok", "timezone": "UTC"},
    }
    config.update(overrides)
    return config


def _wait_state(workflow_id, workdir, states, timeout=10.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = agent.get_workflow(OWNER, workflow_id, workdir)
        if last["state"] in states:
            return last
        time.sleep(0.05)
    raise AssertionError(f"Workflow did not reach {states}; last={last and last.get('state')}/{last and last.get('stage')}")


def test_config_validation_rejects_bad_values(harness):
    tmp_path, _ = harness
    with pytest.raises(ValueError, match="approval_policy"):
        agent.create_workflow(OWNER, "x", _config(approval_policy="sometimes"), tmp_path)
    with pytest.raises(ValueError, match="target_count"):
        agent.create_workflow(OWNER, "x", _config(target_count=99), tmp_path)
    with pytest.raises(ValueError, match="provider is required"):
        agent.create_workflow(OWNER, "x", _config(publish={"preset_id": "tiktok"}), tmp_path)
    with pytest.raises(ValueError, match="requires aspect ratio"):
        agent.create_workflow(OWNER, "x", _config(aspect_ratio="16:9"), tmp_path)  # tiktok preset is 9:16
    with pytest.raises(ValueError, match="editing_preset"):
        agent.create_workflow(OWNER, "x", _config(editing_preset="nope"), tmp_path)
    with pytest.raises(ValueError, match="UUID"):
        agent.create_workflow("not-a-user", "x", _config(), tmp_path)


def test_auto_workflow_end_to_end_prepares_publication(harness):
    tmp_path, calls = harness
    workflow = agent.create_workflow(OWNER, "Launch batch", _config(), tmp_path)
    agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    final = _wait_state(workflow["workflow_id"], tmp_path, {"COMPLETED", "FAILED"})
    assert final["state"] == "COMPLETED", final
    assert [s["status"] for s in final["steps"]] == ["completed"] * len(final["steps"])
    assert len(final["clips"]) == 2
    assert [f for f, _ in calls["edits"]] == ["clip-01.mp4", "clip-02.mp4"]
    assert calls["edits"][0][1]["editing_preset"] == "business"
    assert calls["edits"][0][1]["export_preset"] == "tiktok"
    assert len(calls["renders"]) == 2
    for clip in final["clips"]:
        assert clip["render_status"] == "completed"
        assert clip["publish_payload"]["status"] == "prepared_not_published"
        assert clip["publish_payload"]["provider"] == "tiktok"
        assert clip["publish_payload"]["hashtags"] == ["clipforge", "test"]
    assert final["usage"]["metadata_calls"] == 2
    assert final["usage"]["renders_submitted"] == 2


def test_auto_without_authorization_never_prepares_publish(harness):
    tmp_path, _ = harness
    workflow = agent.create_workflow(OWNER, "No auth", _config(publish_authorized=False), tmp_path)
    agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    final = _wait_state(workflow["workflow_id"], tmp_path, {"COMPLETED", "FAILED"})
    assert final["state"] == "COMPLETED"
    assert all(c["publish_payload"] is None for c in final["clips"])
    assert all(c.get("publish_status") == "not_authorized" for c in final["clips"])


def test_manual_approval_gates_and_subset_approval(harness):
    tmp_path, calls = harness
    workflow = agent.create_workflow(OWNER, "Manual", _config(
        approval_policy="manual", target_count=3), tmp_path)
    agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    pending = _wait_state(workflow["workflow_id"], tmp_path, {"APPROVAL_PENDING", "FAILED"})
    assert pending["stage"] == "approve_clips"
    assert calls["renders"] == []  # nothing renders before approval
    agent.approve_workflow(OWNER, workflow["workflow_id"], tmp_path,
                           approved=["clip-01.mp4"], rejected=["clip-02.mp4", "clip-03.mp4"])
    pending2 = _wait_state(workflow["workflow_id"], tmp_path, {"APPROVAL_PENDING", "FAILED", "COMPLETED"})
    assert pending2["stage"] == "approve_publish"
    assert len(calls["renders"]) == 1  # only the approved clip rendered
    agent.approve_workflow(OWNER, workflow["workflow_id"], tmp_path, approved=["clip-01.mp4"], rejected=[])
    final = _wait_state(workflow["workflow_id"], tmp_path, {"COMPLETED", "FAILED"})
    assert final["state"] == "COMPLETED"
    by_name = {c["filename"]: c for c in final["clips"]}
    assert by_name["clip-01.mp4"]["publish_payload"] is not None
    assert by_name["clip-02.mp4"]["status"] == "rejected"
    assert by_name["clip-02.mp4"]["publish_payload"] is None


def test_reject_all_completes_without_renders(harness):
    tmp_path, calls = harness
    workflow = agent.create_workflow(OWNER, "Reject all", _config(approval_policy="pre_render"), tmp_path)
    agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    _wait_state(workflow["workflow_id"], tmp_path, {"APPROVAL_PENDING", "FAILED"})
    result = agent.approve_workflow(OWNER, workflow["workflow_id"], tmp_path, approved=[], rejected=["clip-01.mp4", "clip-02.mp4"])
    assert result["state"] == "COMPLETED"
    assert result["stage"] == "completed_no_approved_clips"
    assert calls["renders"] == []


def test_prompt_selection_filters_by_transcript(harness):
    tmp_path, _ = harness
    workflow = agent.create_workflow(OWNER, "Gardening", _config(
        approval_policy="auto_publish_explicit", publish_authorized=False, prompt="gardening", target_count=3), tmp_path)
    agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    final = _wait_state(workflow["workflow_id"], tmp_path, {"COMPLETED", "FAILED"})
    assert [c["filename"] for c in final["clips"]] == ["clip-02.mp4"]


def test_budgets_cap_metadata_and_renders(harness):
    tmp_path, calls = harness
    workflow = agent.create_workflow(OWNER, "Budgeted", _config(
        target_count=3, budget={"max_metadata_calls": 1, "max_renders": 1}), tmp_path)
    agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    final = _wait_state(workflow["workflow_id"], tmp_path, {"COMPLETED", "FAILED"})
    assert final["usage"]["metadata_calls"] == 1
    assert len(calls["renders"]) == 1
    statuses = sorted(c["metadata_status"] for c in final["clips"])
    assert statuses == ["completed", "skipped_budget", "skipped_budget"]


def test_cancel_and_duplicate_start(harness, monkeypatch):
    tmp_path, _ = harness
    submitted = []
    monkeypatch.setattr(agent, "_submit", lambda wid, wd: submitted.append(wid))
    workflow = agent.create_workflow(OWNER, "Dup", _config(), tmp_path)
    first = agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    second = agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    assert first["state"] == second["state"] == "RUNNING"
    assert submitted == [workflow["workflow_id"]]  # submitted exactly once
    cancelled = agent.cancel_workflow(OTHER, workflow["workflow_id"], tmp_path) if False else None
    with pytest.raises(PermissionError):
        agent.cancel_workflow(OTHER, workflow["workflow_id"], tmp_path)
    # cooperative cancel: flag persists; engine boundary applies it
    result = agent.cancel_workflow(OWNER, workflow["workflow_id"], tmp_path)
    assert result["cancel_requested"] is True
    agent._run_workflow(workflow["workflow_id"], tmp_path)
    final = agent.get_workflow(OWNER, workflow["workflow_id"], tmp_path)
    assert final["state"] == "CANCELLED"
    with pytest.raises(ValueError, match="cannot be started"):
        agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)


def test_pause_resume_and_interrupted_recovery(harness, monkeypatch):
    tmp_path, _ = harness
    submitted = []
    monkeypatch.setattr(agent, "_submit", lambda wid, wd: submitted.append(wid))
    workflow = agent.create_workflow(OWNER, "PauseMe", _config(publish_authorized=False), tmp_path)
    agent.start_workflow(OWNER, workflow["workflow_id"], tmp_path)
    stored = agent.get_workflow(OWNER, workflow["workflow_id"], tmp_path)
    stored["pause_requested"] = True
    agent._save(tmp_path, stored)
    agent._run_workflow(workflow["workflow_id"], tmp_path)
    paused = agent.get_workflow(OWNER, workflow["workflow_id"], tmp_path)
    assert paused["state"] == "PAUSED"
    resumed = agent.resume_workflow(OWNER, workflow["workflow_id"], tmp_path)
    assert resumed["state"] == "RUNNING"
    agent._run_workflow(workflow["workflow_id"], tmp_path)
    final = agent.get_workflow(OWNER, workflow["workflow_id"], tmp_path)
    assert final["state"] == "COMPLETED"
    # interrupted RUNNING workflow: running step returns to pending + resubmitted
    other = agent.create_workflow(OWNER, "Interrupted", _config(), tmp_path)
    stored = agent.get_workflow(OWNER, other["workflow_id"], tmp_path)
    stored["state"] = "RUNNING"
    stored["steps"][0]["status"] = "running"
    agent._save(tmp_path, stored)
    assert agent.resume_interrupted_workflows() >= 1
    recovered = agent.get_workflow(OWNER, other["workflow_id"], tmp_path)
    assert recovered["steps"][0]["status"] == "pending"


def test_ownership_isolation(harness):
    tmp_path, _ = harness
    workflow = agent.create_workflow(OWNER, "Mine", _config(), tmp_path)
    with pytest.raises(PermissionError):
        agent.get_workflow(OTHER, workflow["workflow_id"], tmp_path)
    assert agent.list_workflows(OTHER, tmp_path) == []


def test_memory_crud_and_validation(harness):
    tmp_path, _ = harness
    updated = agent.update_memory(OWNER, {"editing_preset": "podcast", "audience": "creators",
                                          "target_count": 4, "content_goals": "Weekly clips"}, tmp_path)
    assert updated["preferences"]["editing_preset"] == "podcast"
    assert agent.get_memory(OWNER, tmp_path)["preferences"]["target_count"] == 4
    with pytest.raises(ValueError, match="Unsupported preference"):
        agent.update_memory(OWNER, {"api_key": "nope"}, tmp_path)
    agent.delete_memory(OWNER, tmp_path)
    assert agent.get_memory(OWNER, tmp_path)["preferences"] == {}


def test_strategy_separates_recommendations_from_measured(harness):
    tmp_path, _ = harness
    result = agent.strategy_recommendations(OWNER, WORKER, tmp_path, records=[
        {"clip_key": "clip-01.mp4", "platform": "tiktok", "views": 100, "likes": 5,
         "comments": 1, "shares": 0, "audience_size": 1000, "post_age_days": 0.1},
    ])
    kinds = {r["kind"] for r in result["recommendations"]}
    assert {"clip_priority", "content_opportunities", "publishing_frequency"} <= kinds
    assert result["measured_feedback"]["skipped"]["immature_posts"] == 1
    assert "Recommendations are planning suggestions" in result["note"]


def test_api_workflow_lifecycle_and_auth(harness):
    tmp_path, _ = harness
    import os
    monkeypatch_secret = os.environ.get("AVA2LON_STUDIO_API_KEY")
    import api as api_module
    api_module.os.environ["AVA2LON_STUDIO_API_KEY"] = "test-secret"
    try:
        assert client.post("/agent/workflows", json={"owner_user_id": OWNER, "name": "x", "config": _config()}).status_code == 401
        bad = client.post("/agent/workflows", headers={"X-API-Key": "test-secret"},
                          json={"owner_user_id": OWNER, "name": "x", "config": _config(approval_policy="nope")})
        assert bad.status_code == 422
        created = client.post("/agent/workflows", headers={"X-API-Key": "test-secret"},
                              json={"owner_user_id": OWNER, "name": "API batch", "config": _config(publish_authorized=False)})
        assert created.status_code == 201, created.text
        workflow_id = created.json()["workflow_id"]
        forbidden = client.get(f"/agent/workflows/{workflow_id}?owner_user_id={OTHER}",
                               headers={"X-API-Key": "test-secret"})
        assert forbidden.status_code == 403
        templates = client.get("/agent/templates", headers={"X-API-Key": "test-secret"})
        assert templates.status_code == 200
        assert {t["id"] for t in templates.json()["templates"]} >= {"clip_batch_manual", "metadata_refresh"}
        memory = client.put(f"/agent/memory/{OWNER}", headers={"X-API-Key": "test-secret"},
                            json={"owner_user_id": OWNER, "preferences": {"tone": "motivational"}})
        assert memory.status_code == 200 and memory.json()["preferences"]["tone"] == "motivational"
    finally:
        if monkeypatch_secret is None:
            api_module.os.environ.pop("AVA2LON_STUDIO_API_KEY", None)
        else:
            api_module.os.environ["AVA2LON_STUDIO_API_KEY"] = monkeypatch_secret
