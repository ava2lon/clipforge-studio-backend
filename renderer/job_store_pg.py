"""Postgres/Supabase-backed job metadata store (Phase 17).

Mirrors the SQLite JobStore contract in renderer/job_store.py exactly
(same methods, error messages, and state-transition rules) so worker code
in renderer/jobs.py is persistence-independent.

Connection model: a direct Postgres connection string
(CLIPFORGE_POSTGRES_URL, falling back to DATABASE_URL) is expected to point
at Supabase's pooler (transaction mode) in production, which provides
server-side pooling; locally a small psycopg pool is used when available.
Credentials are server-side only and never reach the frontend.

Timestamps are exchanged as UTC "%Y-%m-%d %H:%M:%S" strings (the same
format SQLite's CURRENT_TIMESTAMP produced) so both adapters — and data
migrated between them — compare and compute identically. On Postgres they
are cast into timestamptz columns by the server.

A connection_factory may be injected (used by tests with a DB-API fake);
in that case no psycopg import is required.
"""
from __future__ import annotations

import json
import os
import shutil
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from renderer.failure_policy import UNKNOWN, classify_failure, is_retryable

# Re-exported transition rules keep both adapters from drifting apart.
from renderer.job_store import JOB_STATES, _ALLOWED_TRANSITIONS, _TERMINAL_STATES

_TABLE = "worker_jobs"
_ADVISORY_LOCK_KEY = 727_271  # serializes queue-admission checks across workers
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _now_str() -> str:
    return _now().strftime(_TS_FORMAT)


def _fmt_ts(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None).strftime(_TS_FORMAT) if value.tzinfo else value.strftime(_TS_FORMAT)
    return str(value)


def _parse_ts(value: Any) -> datetime | None:
    text = _fmt_ts(value)
    if text is None:
        return None
    try:
        return datetime.strptime(text[:19], _TS_FORMAT)
    except ValueError:
        return None


def _rowdict(row: Any, cursor: Any = None) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, Mapping):
        return dict(row)
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {key: row[key] for key in keys()}
    description = getattr(cursor, "description", None) or []
    return {description[index][0]: value for index, value in enumerate(row)}


def _one(cur: Any, sql: str, params: tuple = ()) -> dict[str, Any]:
    cur.execute(sql, params)
    row = cur.fetchone()
    return _rowdict(row, cur) if row is not None else {}


def _all(cur: Any, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
    cur.execute(sql, params)
    return [_rowdict(r, cur) for r in cur.fetchall()]


class PostgresJobStore:
    """JobStore-compatible persistence on Postgres (table `worker_jobs`)."""

    def __init__(
        self,
        database_url: str | None = None,
        *,
        connection_factory: Callable[[], Any] | None = None,
        table: str = _TABLE,
    ) -> None:
        if table != _TABLE:
            raise ValueError(f"Unsupported worker jobs table: {table}")
        self.table = table
        self._factory = connection_factory
        self._pool = None
        self._url: str | None = None
        if connection_factory is None:
            self._url = (
                database_url
                or os.getenv("CLIPFORGE_POSTGRES_URL")
                or os.getenv("DATABASE_URL")
                or ""
            ).strip()
            if not self._url:
                raise RuntimeError(
                    "CLIPFORGE_POSTGRES_URL is not configured (required when CLIPFORGE_JOB_STORE=postgres)"
                )
            self._pool = self._open_pool()
        self._initialize()

    # -- connection handling -------------------------------------------------
    def _open_pool(self) -> Any:
        try:
            from psycopg_pool import ConnectionPool
        except Exception:
            return None
        try:
            return ConnectionPool(self._url, min_size=1, max_size=4)
        except Exception:
            return None

    def _connect(self) -> Any:
        if self._factory is not None:
            return self._factory()
        if self._pool is not None:
            return _PooledConnection(self._pool)
        import psycopg

        return psycopg.connect(self._url)

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        conn = self._connect()
        try:
            try:
                from psycopg.rows import dict_row

                cursor = conn.cursor(row_factory=dict_row)
            except Exception:
                cursor = conn.cursor()
            with cursor as cur:
                yield cur
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._tx() as cur:
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.table} (
                    job_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL CHECK (state IN ('PENDING','RUNNING','COMPLETED','FAILED')),
                    metrics_json TEXT NOT NULL,
                    failure_reason TEXT,
                    failure_category TEXT,
                    download_url TEXT NOT NULL,
                    artifact_path TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    claimed_by TEXT,
                    lease_expires_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    started_at TIMESTAMPTZ,
                    finished_at TIMESTAMPTZ
                )
            """)
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.table}_state ON {self.table}(state)")
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.table}_updated_at ON {self.table}(updated_at)")
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{self.table}_lease ON {self.table}(lease_expires_at)")

    # -- lifecycle ------------------------------------------------------------
    def create(self, job_id: str, download_url: str, max_active: int) -> None:
        now = _now_str()
        with self._tx() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            cur.fetchone()
            active = _one(cur,
                f"SELECT COUNT(*) AS n FROM {self.table} WHERE state IN ('PENDING','RUNNING')"
            )["n"]
            if int(active) >= max_active:
                raise RuntimeError("Studio queue is full; retry later")
            existing = _one(cur,
                f"SELECT job_id FROM {self.table} WHERE job_id=%s", (job_id,)
            )
            if existing:
                raise RuntimeError(f"job already exists: {job_id}")
            cur.execute(
                f"INSERT INTO {self.table}(job_id,state,metrics_json,download_url,attempt_count,created_at,updated_at) "
                "VALUES(%s,'PENDING',%s,%s,1,%s,%s)",
                (job_id, json.dumps({"progress": 0, "stage": "Queued"}), download_url, now, now),
            )

    def update(self, job_id: str, **values: Any) -> None:
        allowed = {"state", "metrics", "failure_reason", "artifact_path"}
        if set(values) - allowed:
            raise ValueError("Unsupported job fields")
        new_state = values.get("state")
        if new_state is not None and new_state not in JOB_STATES:
            raise ValueError(f"Unknown job state: {new_state}")
        now = _now_str()
        with self._tx() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            cur.fetchone()
            row = _one(cur,
                f"SELECT * FROM {self.table} WHERE job_id=%s FOR UPDATE", (job_id,)
            )
            if not row:
                raise KeyError(f"Unknown job: {job_id}")
            current_state = str(row["state"])
            if current_state in _TERMINAL_STATES:
                raise RuntimeError(f"Job {job_id} is already {current_state} and cannot be updated")
            if new_state is not None and new_state not in _ALLOWED_TRANSITIONS.get(current_state, frozenset()):
                raise RuntimeError(f"Illegal job state transition {current_state} -> {new_state}")
            if new_state == "COMPLETED" and not values.get("artifact_path") and not row.get("artifact_path"):
                raise ValueError("A completed job requires an artifact_path")

            assignments: dict[str, Any] = {}
            for key, value in values.items():
                column = "metrics_json" if key == "metrics" else key
                assignments[column] = json.dumps(value) if key == "metrics" else (
                    str(value) if key == "artifact_path" and value is not None else value
                )
            if new_state == "FAILED":
                if "failure_reason" in values:
                    reason = values.get("failure_reason")
                else:
                    reason = row.get("failure_reason")
                assignments["failure_category"] = classify_failure(str(reason)) if reason is not None else UNKNOWN
                assignments["finished_at"] = now
            elif new_state == "COMPLETED":
                assignments["finished_at"] = now
                assignments["failure_category"] = None
            elif new_state == "RUNNING":
                assignments["started_at"] = _fmt_ts(row.get("started_at")) or now
            if values.get("failure_reason") is None and "failure_reason" in values and new_state != "FAILED":
                assignments["failure_category"] = None
            assignments["updated_at"] = now

            columns = list(assignments)
            cur.execute(
                f"UPDATE {self.table} SET " + ", ".join(f"{c}=%s" for c in columns) + " WHERE job_id=%s",
                [assignments[c] for c in columns] + [job_id],
            )
            if cur.rowcount != 1:
                raise KeyError(f"Unknown job: {job_id}")

    def claim(self, job_id: str, worker_id: str, lease_seconds: int = 900) -> bool:
        """Atomically claim a PENDING job for one worker (multi-process use).

        Returns True only for the single caller that transitions the job to
        RUNNING; concurrent claims for the same job all but one return False.
        The in-process executor in renderer/jobs.py does not need claim(),
        but the lease (claimed_by/lease_expires_at) makes multi-process
        workers safe without changing that flow.
        """
        now = _now()
        lease_expires = (now + timedelta(seconds=int(lease_seconds))).strftime(_TS_FORMAT)
        with self._tx() as cur:
            cur.execute(
                f"UPDATE {self.table} SET state='RUNNING', claimed_by=%s, lease_expires_at=%s, "
                "started_at=COALESCE(started_at,%s), updated_at=%s WHERE job_id=%s AND state='PENDING'",
                (worker_id, lease_expires, _fmt_ts(now), _fmt_ts(now), job_id),
            )
            return cur.rowcount == 1

    def retry_failed(self, job_id: str, max_active: int, max_attempts: int = 3) -> int:
        now = _now_str()
        with self._tx() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            cur.fetchone()
            row = _one(cur,
                f"SELECT state, attempt_count FROM {self.table} WHERE job_id=%s FOR UPDATE", (job_id,)
            )
            if not row:
                raise KeyError(f"Unknown job: {job_id}")
            if row["state"] != "FAILED":
                raise RuntimeError("Only failed jobs can be retried")
            attempt_count = int(row["attempt_count"] or 1)
            if attempt_count >= max_attempts:
                raise RuntimeError(f"Job reached the maximum of {max_attempts} attempts")
            active = _one(cur,
                f"SELECT COUNT(*) AS n FROM {self.table} WHERE state IN ('PENDING','RUNNING')"
            )["n"]
            if int(active) >= max_active:
                raise RuntimeError("Studio queue is full; retry later")
            next_attempt = attempt_count + 1
            cur.execute(
                f"UPDATE {self.table} SET state='PENDING', failure_reason=NULL, failure_category=NULL, "
                "started_at=NULL, finished_at=NULL, claimed_by=NULL, lease_expires_at=NULL, attempt_count=%s, "
                "metrics_json=%s, updated_at=%s WHERE job_id=%s",
                (next_attempt, json.dumps({"progress": 5, "stage": "Retry queued"}), now, job_id),
            )
            return next_attempt

    def touch(self, job_id: str) -> None:
        """Refresh retention age / heartbeat after user or worker activity."""
        with self._tx() as cur:
            cur.execute(
                f"UPDATE {self.table} SET updated_at=%s WHERE job_id=%s", (_now_str(), job_id)
            )
            if cur.rowcount != 1:
                raise KeyError(f"Unknown job: {job_id}")

    # -- reads -----------------------------------------------------------------
    def _fetchone(self, sql: str, params: tuple = ()) -> dict[str, Any]:
        with self._tx() as cur:
            return _one(cur, sql, params)

    def _fetchall(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._tx() as cur:
            return _all(cur, sql, params)

    def get(self, job_id: str) -> dict[str, Any] | None:
        row = self._fetchone(f"SELECT * FROM {self.table} WHERE job_id=%s", (job_id,))
        if not row:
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
        row = self._fetchone(f"SELECT artifact_path FROM {self.table} WHERE job_id=%s", (job_id,))
        if not row or not row.get("artifact_path"):
            return None
        return Path(row["artifact_path"])

    def counts_by_state(self) -> dict[str, int]:
        rows = self._fetchall(f"SELECT state, COUNT(*) AS n FROM {self.table} GROUP BY state")
        return {str(r["state"]): int(r["n"]) for r in rows}

    def count_active(self) -> int:
        row = self._fetchone(
            f"SELECT COUNT(*) AS n FROM {self.table} WHERE state IN ('PENDING','RUNNING')"
        )
        return int(row["n"])

    def all_records(self) -> list[dict[str, Any]]:
        """All rows (migration validation / operational inspection)."""
        rows = self._fetchall(f"SELECT * FROM {self.table} ORDER BY created_at, job_id")
        for row in rows:
            for key in ("created_at", "updated_at", "started_at", "finished_at", "lease_expires_at"):
                row[key] = _fmt_ts(row.get(key))
        return rows

    # -- recovery / lifecycle ---------------------------------------------------
    def recover_interrupted(self, workdir: str | Path) -> list[str]:
        root = Path(workdir).resolve()
        resumed: list[str] = []
        now = _now_str()
        with self._tx() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            cur.fetchone()
            rows = _all(cur,
                f"SELECT job_id FROM {self.table} WHERE state IN ('PENDING','RUNNING')"
            )
            for row in rows:
                job_id = row["job_id"]
                source = root / job_id / "source.media"
                if source.is_file() and source.stat().st_size > 0:
                    cur.execute(
                        f"UPDATE {self.table} SET state='PENDING', failure_reason=NULL, failure_category=NULL, "
                        "started_at=NULL, finished_at=NULL, claimed_by=NULL, lease_expires_at=NULL, "
                        "metrics_json=%s, updated_at=%s WHERE job_id=%s",
                        (json.dumps({"progress": 5, "stage": "Recovering staged source"}), now, job_id),
                    )
                    resumed.append(job_id)
                else:
                    reason = ("Processing was interrupted before the source was fully staged; "
                              "resubmit the source.")
                    cur.execute(
                        f"UPDATE {self.table} SET state='FAILED', failure_reason=%s, failure_category=%s, "
                        "finished_at=%s, metrics_json=%s, updated_at=%s WHERE job_id=%s",
                        (reason, classify_failure(reason), now,
                         json.dumps({"progress": 100, "stage": "Interrupted during source staging"}), now, job_id),
                    )
        return resumed

    def cleanup_expired(self, workdir: str | Path, retention_seconds: int) -> int:
        if retention_seconds < 3600:
            raise ValueError("retention_seconds must be at least one hour")
        root = Path(workdir).resolve()
        cutoff = (_now() - timedelta(seconds=int(retention_seconds))).strftime(_TS_FORMAT)
        rows = self._fetchall(
            f"SELECT job_id FROM {self.table} WHERE state IN ('COMPLETED','FAILED') AND updated_at < %s",
            (cutoff,),
        )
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
            with self._tx() as cur:
                cur.execute(
                    f"DELETE FROM {self.table} WHERE job_id=%s AND state IN ('COMPLETED','FAILED') AND updated_at < %s",
                    (job_id, cutoff),
                )
                removed += cur.rowcount
        return removed

    def operational_stats(self) -> dict[str, Any]:
        category_rows = self._fetchall(
            f"SELECT failure_category, COUNT(*) AS n FROM {self.table} "
            "WHERE failure_category IS NOT NULL GROUP BY failure_category"
        )
        retry_row = self._fetchone(
            f"SELECT COUNT(*) AS retried, COALESCE(SUM(attempt_count - 1), 0) AS extra_attempts "
            f"FROM {self.table} WHERE attempt_count > 1"
        )
        timing_rows = self._fetchall(
            f"SELECT created_at, started_at, finished_at FROM {self.table}"
        )
        waits: list[float] = []
        processing: list[float] = []
        timed = 0
        for row in timing_rows:
            created, started, finished = _parse_ts(row.get("created_at")), _parse_ts(row.get("started_at")), _parse_ts(row.get("finished_at"))
            if started is not None:
                timed += 1
                if created is not None:
                    waits.append((started - created).total_seconds())
                if finished is not None:
                    processing.append((finished - started).total_seconds())

        def _avg(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 3) if values else None

        return {
            "failure_categories": {str(r["failure_category"]): int(r["n"]) for r in category_rows},
            "retried_jobs": int(retry_row.get("retried") or 0),
            "retry_attempts": int(retry_row.get("extra_attempts") or 0),
            "timed_jobs": timed,
            "avg_queue_wait_seconds": _avg(waits),
            "avg_processing_seconds": _avg(processing),
        }

    def fail_stalled(self, threshold_seconds: int) -> int:
        if threshold_seconds < 300:
            raise ValueError("stalled threshold must be at least 300 seconds")
        reason = ("Processing stalled with no progress heartbeat; "
                  "retry this job to resume from the staged source.")
        now = _now_str()
        cutoff = (_now() - timedelta(seconds=int(threshold_seconds))).strftime(_TS_FORMAT)
        with self._tx() as cur:
            cur.execute(
                f"UPDATE {self.table} SET state='FAILED', failure_reason=%s, failure_category=%s, "
                "finished_at=%s, metrics_json=%s, updated_at=%s "
                "WHERE state='RUNNING' AND updated_at < %s",
                (reason, classify_failure(reason), now,
                 json.dumps({"progress": 100, "stage": "Processing stalled"}), now, cutoff),
            )
            return cur.rowcount

    def fail_interrupted(self) -> int:
        reason = "Processing was interrupted by a backend restart; resubmit the source."
        now = _now_str()
        with self._tx() as cur:
            cur.execute(
                f"UPDATE {self.table} SET state='FAILED', failure_reason=%s, failure_category=%s, "
                "finished_at=%s, metrics_json=%s, updated_at=%s WHERE state IN ('PENDING','RUNNING')",
                (reason, classify_failure(reason), now,
                 json.dumps({"progress": 100, "stage": "Interrupted by restart"}), now),
            )
            return cur.rowcount

    # -- migration -------------------------------------------------------------
    def insert_migrated_records(self, rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
        """Insert SQLite-exported rows preserving every field; idempotent.

        Rows already present (same job_id) are skipped, so the migration
        utility can be safely re-run. Returns inserted/skipped counts.
        """
        columns = (
            "job_id", "state", "metrics_json", "failure_reason", "failure_category",
            "download_url", "artifact_path", "attempt_count", "claimed_by",
            "lease_expires_at", "created_at", "updated_at", "started_at", "finished_at",
        )
        inserted = 0
        skipped = 0
        materialized = list(rows)
        with self._tx() as cur:
            for row in materialized:
                cur.execute(
                    f"INSERT INTO {self.table}(" + ",".join(columns) + ") VALUES("
                    + ",".join(["%s"] * len(columns))
                    + ") ON CONFLICT (job_id) DO NOTHING",
                    tuple(row.get(c) for c in columns),
                )
                if cur.rowcount == 1:
                    inserted += 1
                else:
                    skipped += 1
        return {"inserted": inserted, "skipped": skipped, "total": len(materialized)}


class _PooledConnection:
    """Adapts a psycopg pool lease to the plain connection interface."""

    def __init__(self, pool: Any) -> None:
        self._cm = pool.connection()
        self._conn = self._cm.__enter__()

    def cursor(self, **kwargs: Any) -> Any:
        return self._conn.cursor(**kwargs)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._cm.__exit__(None, None, None)
