"""Phase 4 production-infrastructure tests: lifecycle validation, failure
classification, stalled/orphan sweeps, operational metrics, and limits."""
from __future__ import annotations

import json
import os
import time
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api
import renderer.jobs as jobs
from renderer.failure_policy import (
    INTERRUPTED, INVALID_MEDIA, NO_CLIPS, QUOTA_DURATION, UNKNOWN,
    WORKER_UNAVAILABLE, classify_failure, is_retryable,
)
from renderer.job_store import JobStore


class ImmediateExecutor:
    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


# --- Failure classification -------------------------------------------------

@pytest.mark.parametrize("reason,category", [
    ("Source media has no valid finite positive duration", INVALID_MEDIA),
    ("Source duration exceeds the remaining plan allocation; upgrade your plan", QUOTA_DURATION),
    ("Source duration exceeds the configured maximum source duration", QUOTA_DURATION),
    ("No suitable speech-led clips were found in this source", NO_CLIPS),
    ("Processing was interrupted by a backend restart; resubmit the source.", INTERRUPTED),
    ("Processing stalled with no progress heartbeat; retry", INTERRUPTED),
    ("Studio worker is unavailable", WORKER_UNAVAILABLE),
    ("something unexpected exploded", UNKNOWN),
    ("", UNKNOWN),
    (None, UNKNOWN),
])
def test_classify_failure(reason, category):
    assert classify_failure(reason) == category


def test_retryable_mapping():
    assert is_retryable(INVALID_MEDIA) is False
    assert is_retryable(QUOTA_DURATION) is False
    assert is_retryable(NO_CLIPS) is False
    assert is_retryable(INTERRUPTED) is True
    assert is_retryable(WORKER_UNAVAILABLE) is True
    assert is_retryable(UNKNOWN) is True
    assert is_retryable(None) is None


# --- Validated lifecycle transitions ---------------------------------------

def test_update_rejects_unknown_state(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    store.create("job-1", "/download/job-1", max_active=3)
    with pytest.raises(ValueError, match="Unknown job state"):
        store.update("job-1", state="EXPLODED")


def test_terminal_states_are_immutable(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    store.create("job-1", "/download/job-1", max_active=3)
    store.update("job-1", state="FAILED", failure_reason="temporary failure")
    with pytest.raises(RuntimeError, match="already FAILED"):
        store.update("job-1", state="PENDING")
    with pytest.raises(RuntimeError, match="already FAILED"):
        store.update("job-1", metrics={"progress": 1})


def test_completed_requires_artifact_path(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    store.create("job-1", "/download/job-1", max_active=3)
    with pytest.raises(ValueError, match="requires an artifact_path"):
        store.update("job-1", state="COMPLETED",
                     metrics={"progress": 100, "stage": "Clips ready"})
    artifact = tmp_path / "clips.zip"
    artifact.write_bytes(b"zip")
    store.update("job-1", state="COMPLETED", artifact_path=artifact)
    with pytest.raises(RuntimeError, match="already COMPLETED"):
        store.update("job-1", state="FAILED", failure_reason="late failure")


def test_failure_category_stored_and_cleared_on_retry(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    store.create("job-1", "/download/job-1", max_active=3)
    store.update("job-1", state="FAILED",
                 failure_reason="Source media has no valid finite positive duration")
    job = store.get("job-1")
    assert job["failure_category"] == INVALID_MEDIA
    assert job["failure_retryable"] is False

    assert store.retry_failed("job-1", max_active=3, max_attempts=3) == 2
    job = store.get("job-1")
    assert job["state"] == "PENDING"
    assert job["failure_category"] is None
    assert job["failure_retryable"] is None


# --- Stalled sweep ----------------------------------------------------------

def test_fail_stalled_only_fails_old_running_jobs(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    store.create("job-stalled", "/download/job-stalled", max_active=5)
    store.create("job-fresh", "/download/job-fresh", max_active=5)
    store.create("job-done", "/download/job-done", max_active=5)
    store.update("job-stalled", state="RUNNING")
    store.update("job-fresh", state="RUNNING")
    store.update("job-done", state="RUNNING")
    store.update("job-done", state="COMPLETED", artifact_path="done.zip")
    with closing(store._connect()) as conn, conn:
        conn.execute("UPDATE jobs SET updated_at=datetime('now','-3 hours'), started_at=datetime('now','-3 hours') WHERE job_id='job-stalled'")

    assert store.fail_stalled(7200) == 1
    stalled = store.get("job-stalled")
    assert stalled["state"] == "FAILED"
    assert stalled["failure_category"] == INTERRUPTED
    assert stalled["failure_retryable"] is True
    assert "stalled" in stalled["failure_reason"]
    assert store.get("job-fresh")["state"] == "RUNNING"
    assert store.get("job-done")["state"] == "COMPLETED"

    with pytest.raises(ValueError, match="at least 300"):
        store.fail_stalled(60)


# --- Operational stats ------------------------------------------------------

def test_operational_stats_aggregate_stored_data(tmp_path):
    store = JobStore(tmp_path / "db.sqlite3")
    store.create("job-a", "/download/job-a", max_active=5)
    store.create("job-b", "/download/job-b", max_active=5)
    store.update("job-a", state="FAILED", failure_reason="temporary failure")
    store.retry_failed("job-a", max_active=5, max_attempts=3)
    store.update("job-b", state="FAILED",
                 failure_reason="Source media has no valid finite positive duration")

    stats = store.operational_stats()
    assert stats["failure_categories"] == {INVALID_MEDIA: 1}
    assert stats["retried_jobs"] == 1
    assert stats["retry_attempts"] == 1
    assert stats["timed_jobs"] == 0
    assert stats["avg_queue_wait_seconds"] is None
    assert stats["avg_processing_seconds"] is None


def test_runtime_metrics_include_operations_and_limits(tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    store = JobStore(tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(jobs, "_STORE", store)
    monkeypatch.setattr(jobs, "_WORKDIR", workdir)
    expected = jobs.runtime_metrics()
    assert "operations" in expected
    assert expected["operations"]["failure_categories"] == {}
    assert expected["processing_limits"]["max_attempts"] == 3
    assert expected["processing_limits"]["stalled_job_seconds"] >= 300
    assert expected["processing_limits"]["max_source_bytes"] > 0


# --- Orphan workspace sweep -------------------------------------------------

def test_orphan_workspace_sweep_removes_only_old_unregistered_dirs(tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    store = JobStore(tmp_path / "jobs.sqlite3")
    registered = "a" * 32
    old_orphan = "b" * 32
    fresh_orphan = "c" * 32
    for name in (registered, old_orphan, fresh_orphan):
        directory = workdir / name
        directory.mkdir()
        (directory / "stale.part").write_bytes(b"data")
    store.create(registered, f"/download/{registered}", max_active=3)
    old_time = time.time() - 30 * 24 * 3600
    os.utime(workdir / old_orphan, (old_time, old_time))
    os.utime(workdir / registered, (old_time, old_time))

    monkeypatch.setattr(jobs, "_STORE", store)
    monkeypatch.setattr(jobs, "_WORKDIR", workdir)
    assert jobs._sweep_orphan_workspaces() == 1
    assert not (workdir / old_orphan).exists()
    assert (workdir / fresh_orphan).exists()
    assert (workdir / registered).exists()


# --- Retry policy at the jobs layer ----------------------------------------

def _staged_failed_job(tmp_path, monkeypatch, failure_reason):
    workdir = tmp_path / "work"
    job_id = "a" * 32
    job_dir = workdir / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "source.media").write_bytes(b"staged-source")
    (job_dir / "clipforge-options.json").write_text(json.dumps({"quota_managed": False, "broll_assets": []}))
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create(job_id, f"/download/{job_id}", max_active=3)
    store.update(job_id, state="FAILED", failure_reason=failure_reason)
    monkeypatch.setattr(jobs, "_WORKDIR", workdir)
    monkeypatch.setattr(jobs, "_STORE", store)
    return job_id, store


def test_retry_job_rejects_permanent_failure(tmp_path, monkeypatch):
    job_id, store = _staged_failed_job(
        tmp_path, monkeypatch,
        "Source media has no valid finite positive duration")
    with pytest.raises(ValueError, match="failed permanently"):
        jobs.retry_job(job_id)
    assert store.get(job_id)["state"] == "FAILED"
    assert store.get(job_id)["attempt_count"] == 1


def test_retry_job_allows_retryable_failure(tmp_path, monkeypatch):
    job_id, store = _staged_failed_job(
        tmp_path, monkeypatch,
        "Processing was interrupted by a backend restart; resubmit the source.")
    monkeypatch.setattr(jobs, "_EXECUTOR", ImmediateExecutor())

    def analysis_must_not_run(*_args, **_kwargs):
        raise RuntimeError("synthetic transient stop")

    monkeypatch.setattr(jobs, "probe_media", lambda _s: (_ for _ in ()).throw(AssertionError("probe must not run")))
    monkeypatch.setattr(jobs, "_download", lambda *_a: (_ for _ in ()).throw(AssertionError("download must not run")))
    result = jobs.retry_job(job_id)
    assert result["attempt_count"] == 2
    assert store.get(job_id)["attempt_count"] == 2


# --- Global source-duration ceiling ----------------------------------------

def test_global_duration_ceiling_rejects_long_source(tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    store = JobStore(tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(jobs, "_STORE", store)
    monkeypatch.setattr(jobs, "_EXECUTOR", ImmediateExecutor())
    monkeypatch.setattr(jobs, "_MAX_SOURCE_DURATION_SECONDS", 30.0)
    monkeypatch.setattr(jobs, "_download", lambda _u, t: t.write_bytes(b"source"))
    monkeypatch.setattr(jobs, "probe_media", lambda _s: {"format": {"duration": "42.0"}})
    monkeypatch.setattr(jobs, "analyze_and_extract",
                        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("analysis must not run")))

    job_id = jobs.create_job("https://cdn.example.net/source.mp4", workdir)
    state = jobs.get_job(job_id)
    assert state["state"] == "FAILED"
    assert state["failure_category"] == QUOTA_DURATION
    assert state["failure_retryable"] is False


# --- Artifact integrity at the API boundary --------------------------------

def test_download_rejects_zero_byte_artifact(tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    job_id = "d" * 32
    artifact = workdir / job_id / "clips.zip"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"")
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create(job_id, f"/download/{job_id}", max_active=3)
    store.update(job_id, state="COMPLETED", artifact_path=artifact)

    monkeypatch.setattr(api, "WORKDIR", workdir)
    monkeypatch.setattr(api, "job_artifact", lambda _id: artifact)
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "phase4-secret")
    client = TestClient(api.app)
    response = client.get(f"/download/{job_id}", headers={"X-API-Key": "phase4-secret"})
    assert response.status_code == 409


def test_status_surfaces_failure_classification(tmp_path, monkeypatch):
    workdir = tmp_path / "work"
    workdir.mkdir()
    job_id = "e" * 32
    store = JobStore(tmp_path / "jobs.sqlite3")
    store.create(job_id, f"/download/{job_id}", max_active=3)
    store.update(job_id, state="FAILED", failure_reason="temporary failure")
    monkeypatch.setattr(api, "get_job", store.get)
    monkeypatch.setenv("AVA2LON_STUDIO_API_KEY", "phase4-secret")
    client = TestClient(api.app)
    body = client.get(f"/status/{job_id}", headers={"X-API-Key": "phase4-secret"}).json()
    assert body["failure_category"] == "download_transient"
    assert body["failure_retryable"] is True
