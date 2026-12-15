"""SQLite-backed job metadata store for single-container deployments."""
from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from renderer.failure_policy import UNKNOWN, classify_failure, is_retryable

JOB_STATES = frozenset({"PENDING", "RUNNING", "COMPLETED", "FAILED"})
_TERMINAL_STATES = frozenset({"COMPLETED", "FAILED"})
# COMPLETED is reachable from PENDING as well as RUNNING for backward
# compatibility with direct-completion callers and existing tests; terminal
# states are immutable through update() and FAILED->PENDING goes only
# through retry_failed().
_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"PENDING", "RUNNING", "COMPLETED", "FAILED"}),
    "RUNNING": frozenset({"RUNNING", "COMPLETED", "FAILED"}),
    "COMPLETED": frozenset(),
    "FAILED": frozenset(),
}


class JobStore:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _initialize(self) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    metrics_json TEXT NOT NULL,
                    failure_reason TEXT,
                    download_url TEXT NOT NULL,
                    artifact_path TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_updated_at ON jobs(updated_at)")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)")}
            if "attempt_count" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 1")
            if "failure_category" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN failure_category TEXT")
            if "started_at" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN started_at TEXT")
            if "finished_at" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN finished_at TEXT")
            if "claimed_by" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN claimed_by TEXT")
            if "lease_expires_at" not in columns:
                conn.execute("ALTER TABLE jobs ADD COLUMN lease_expires_at TEXT")

    def create(self, job_id: str, download_url: str, max_active: int) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE state IN ('PENDING','RUNNING')"
            ).fetchone()["n"]
            if int(active) >= max_active:
                raise RuntimeError("Studio queue is full; retry later")
            conn.execute(
                "INSERT INTO jobs(job_id,state,metrics_json,download_url,attempt_count) VALUES(?,?,?,?,1)",
                (job_id, "PENDING", json.dumps({"progress": 0, "stage": "Queued"}), download_url),
            )

    def update(self, job_id: str, **values: Any) -> None:
        allowed = {"state", "metrics", "failure_reason", "artifact_path"}
        if set(values) - allowed:
            raise ValueError("Unsupported job fields")
        new_state = values.get("state")
        if new_state is not None and new_state not in JOB_STATES:
            raise ValueError(f"Unknown job state: {new_state}")
        fields = []
        params: list[Any] = []
        for key, value in values.items():
            if key == "metrics":
                fields.append("metrics_json=?")
                params.append(json.dumps(value))
            else:
                fields.append(f"{key}=?")
                params.append(str(value) if key == "artifact_path" and value is not None else value)
        if new_state == "FAILED":
            reason = values.get("failure_reason")
            fields.append("failure_category=?")
            params.append(classify_failure(str(reason)) if reason is not None else UNKNOWN)
            fields.append("finished_at=CURRENT_TIMESTAMP")
        elif new_state == "COMPLETED":
            fields.append("finished_at=CURRENT_TIMESTAMP")
            fields.append("failure_category=NULL")
        elif new_state == "RUNNING":
            fields.append("started_at=COALESCE(started_at, CURRENT_TIMESTAMP)")
        if values.get("failure_reason") is None and "failure_reason" in values and new_state != "FAILED":
            fields.append("failure_category=NULL")
        if not fields:
            return
        fields.append("updated_at=CURRENT_TIMESTAMP")
        params.append(job_id)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT state, artifact_path, failure_reason FROM jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown job: {job_id}")
            current_state = str(row["state"])
            if current_state in _TERMINAL_STATES:
                raise RuntimeError(f"Job {job_id} is already {current_state} and cannot be updated")
            if new_state is not None and new_state not in _ALLOWED_TRANSITIONS.get(current_state, frozenset()):
                raise RuntimeError(f"Illegal job state transition {current_state} -> {new_state}")
            if new_state == "COMPLETED" and not values.get("artifact_path") and not row["artifact_path"]:
                raise ValueError("A completed job requires an artifact_path")
            if new_state == "FAILED" and "failure_reason" not in values and row["failure_reason"]:
                category_index = fields.index("failure_category=?")
                params[category_index] = classify_failure(str(row["failure_reason"]))
            cursor = conn.execute(f"UPDATE jobs SET {','.join(fields)} WHERE job_id=?", params)
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown job: {job_id}")

    def retry_failed(self, job_id: str, max_active: int, max_attempts: int = 3) -> int:
        """Atomically admit one retry for a failed job and increment its attempt count."""
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT state, attempt_count FROM jobs WHERE job_id=?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown job: {job_id}")
            if row["state"] != "FAILED":
                raise RuntimeError("Only failed jobs can be retried")
            attempt_count = int(row["attempt_count"] or 1)
            if attempt_count >= max_attempts:
                raise RuntimeError(f"Job reached the maximum of {max_attempts} attempts")
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE state IN ('PENDING','RUNNING')"
            ).fetchone()["n"]
            if int(active) >= max_active:
                raise RuntimeError("Studio queue is full; retry later")
            next_attempt = attempt_count + 1
            conn.execute(
                """UPDATE jobs SET state='PENDING', failure_reason=NULL, failure_category=NULL,
                   started_at=NULL, finished_at=NULL, attempt_count=?,
                   metrics_json=?, updated_at=CURRENT_TIMESTAMP WHERE job_id=?""",
                (next_attempt, json.dumps({"progress": 5, "stage": "Retry queued"}), job_id),
            )
            return next_attempt

    def claim(self, job_id: str, worker_id: str, lease_seconds: int = 900) -> bool:
        """Atomically claim a PENDING job for one worker (multi-process use).

        Returns True only for the single caller that transitions the job to
        RUNNING. Mirrors PostgresJobStore.claim; the in-process executor in
        renderer/jobs.py does not need it, but the lease makes multi-process
        workers safe without changing that flow.
        """
        modifier = f"+{int(lease_seconds)} seconds"
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """UPDATE jobs SET state='RUNNING', claimed_by=?, lease_expires_at=datetime('now', ?),
                   started_at=COALESCE(started_at, CURRENT_TIMESTAMP), updated_at=CURRENT_TIMESTAMP
                   WHERE job_id=? AND state='PENDING'""",
                (worker_id, modifier, job_id),
            )
            return cursor.rowcount == 1

    def all_records(self) -> list[dict[str, Any]]:
        """All rows as dicts (migration validation / operational inspection)."""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY created_at, job_id").fetchall()
        return [dict(row) for row in rows]

    def touch(self, job_id: str) -> None:
        """Refresh retention age after a user creates or renders an edit."""
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE jobs SET updated_at=CURRENT_TIMESTAMP WHERE job_id=?",
                (job_id,),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Unknown job: {job_id}")

    def get(self, job_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "state": row["state"],
            "metrics": json.loads(row["metrics_json"]),
            "failure_reason": row["failure_reason"],
            "failure_category": row["failure_category"],
            "failure_retryable": is_retryable(row["failure_category"]),
            "download_url": row["download_url"],
            "attempt_count": int(row["attempt_count"] or 1),
        }

    def artifact(self, job_id: str) -> Path | None:
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT artifact_path FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None or not row["artifact_path"]:
            return None
        return Path(row["artifact_path"])

    def counts_by_state(self) -> dict[str, int]:
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS n FROM jobs GROUP BY state"
            ).fetchall()
        return {str(row["state"]): int(row["n"]) for row in rows}

    def count_active(self) -> int:
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE state IN ('PENDING','RUNNING')"
            ).fetchone()
        return int(row["n"])

    def recover_interrupted(self, workdir: str | Path) -> list[str]:
        """Requeue interrupted jobs only when their fully staged source still exists."""
        root = Path(workdir).resolve()
        resumed: list[str] = []
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT job_id FROM jobs WHERE state IN ('PENDING','RUNNING')"
            ).fetchall()
            for row in rows:
                job_id = row["job_id"]
                source = root / job_id / "source.media"
                if source.is_file() and source.stat().st_size > 0:
                    conn.execute(
                        """UPDATE jobs SET state='PENDING', failure_reason=NULL, failure_category=NULL,
                           started_at=NULL, finished_at=NULL,
                           metrics_json=?, updated_at=CURRENT_TIMESTAMP WHERE job_id=?""",
                        (json.dumps({"progress": 5, "stage": "Recovering staged source"}), job_id),
                    )
                    resumed.append(job_id)
                else:
                    reason = ("Processing was interrupted before the source was fully staged; "
                              "resubmit the source.")
                    conn.execute(
                        """UPDATE jobs SET state='FAILED', failure_reason=?, failure_category=?,
                           finished_at=CURRENT_TIMESTAMP,
                           metrics_json=?, updated_at=CURRENT_TIMESTAMP WHERE job_id=?""",
                        (reason, classify_failure(reason),
                         json.dumps({"progress": 100, "stage": "Interrupted during source staging"}), job_id),
                    )
        return resumed

    def cleanup_expired(self, workdir: str | Path, retention_seconds: int) -> int:
        """Delete terminal jobs and their workspaces after the configured retention period."""
        if retention_seconds < 3600:
            raise ValueError("retention_seconds must be at least one hour")
        root = Path(workdir).resolve()
        modifier = f"-{int(retention_seconds)} seconds"
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """SELECT job_id FROM jobs
                   WHERE state IN ('COMPLETED','FAILED')
                     AND updated_at < datetime('now', ?)""",
                (modifier,),
            ).fetchall()

        removed = 0
        for row in rows:
            job_id = row["job_id"]
            job_dir = (root / job_id).resolve()
            try:
                job_dir.relative_to(root)
            except ValueError:
                continue
            try:
                shutil.rmtree(job_dir, ignore_errors=False)
            except FileNotFoundError:
                pass
            except OSError:
                continue

            with closing(self._connect()) as conn, conn:
                cursor = conn.execute(
                    """DELETE FROM jobs
                       WHERE job_id=? AND state IN ('COMPLETED','FAILED')
                         AND updated_at < datetime('now', ?)""",
                    (job_id, modifier),
                )
                removed += cursor.rowcount
        return removed

    def operational_stats(self) -> dict[str, Any]:
        """Aggregate operational counters computed from stored job data only."""
        with closing(self._connect()) as conn:
            category_rows = conn.execute(
                "SELECT failure_category, COUNT(*) AS n FROM jobs "
                "WHERE failure_category IS NOT NULL GROUP BY failure_category"
            ).fetchall()
            retry_row = conn.execute(
                "SELECT COUNT(*) AS retried, COALESCE(SUM(attempt_count - 1), 0) AS extra_attempts "
                "FROM jobs WHERE attempt_count > 1"
            ).fetchone()
            timing_row = conn.execute(
                """SELECT
                     AVG((julianday(started_at) - julianday(created_at)) * 86400.0) AS avg_queue_wait,
                     AVG((julianday(finished_at) - julianday(started_at)) * 86400.0) AS avg_processing,
                     SUM(CASE WHEN started_at IS NOT NULL THEN 1 ELSE 0 END) AS timed
                   FROM jobs"""
            ).fetchone()
        def _seconds(value: Any) -> float | None:
            return round(float(value), 3) if value is not None else None
        return {
            "failure_categories": {str(r["failure_category"]): int(r["n"]) for r in category_rows},
            "retried_jobs": int(retry_row["retried"] or 0),
            "retry_attempts": int(retry_row["extra_attempts"] or 0),
            "timed_jobs": int(timing_row["timed"] or 0),
            "avg_queue_wait_seconds": _seconds(timing_row["avg_queue_wait"]),
            "avg_processing_seconds": _seconds(timing_row["avg_processing"]),
        }

    def fail_stalled(self, threshold_seconds: int) -> int:
        """Fail RUNNING jobs with no heartbeat (updated_at) for longer than the threshold.

        Stalled jobs keep their staged source, so the existing bounded manual
        retry path can resume them; they are never auto-resubmitted here,
        which prevents duplicate execution if the original worker is alive.
        """
        if threshold_seconds < 300:
            raise ValueError("stalled threshold must be at least 300 seconds")
        reason = ("Processing stalled with no progress heartbeat; "
                  "retry this job to resume from the staged source.")
        modifier = f"-{int(threshold_seconds)} seconds"
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """UPDATE jobs SET state='FAILED', failure_reason=?, failure_category=?,
                   finished_at=CURRENT_TIMESTAMP, metrics_json=?, updated_at=CURRENT_TIMESTAMP
                   WHERE state='RUNNING' AND updated_at < datetime('now', ?)""",
                (reason, classify_failure(reason),
                 json.dumps({"progress": 100, "stage": "Processing stalled"}), modifier),
            )
            return cursor.rowcount

    def fail_interrupted(self) -> int:
        reason = "Processing was interrupted by a backend restart; resubmit the source."
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """UPDATE jobs SET state='FAILED', failure_reason=?, failure_category=?,
                   finished_at=CURRENT_TIMESTAMP,
                   metrics_json=?, updated_at=CURRENT_TIMESTAMP
                   WHERE state IN ('PENDING','RUNNING')""",
                (reason, classify_failure(reason),
                 json.dumps({"progress": 100, "stage": "Interrupted by restart"})),
            )
            return cursor.rowcount
