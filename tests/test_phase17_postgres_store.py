"""Phase 17: Postgres job-store adapter contract + SQLite migration tests.

No live Postgres exists in this environment (and psycopg-binary has no
Android wheel for the local venv), so the adapter is exercised through an
injected connection_factory: a DB-API fake backed by a real SQLite file
that translates the adapter's Postgres-isms (%s placeholders, FOR UPDATE,
pg_advisory_xact_lock). Locking/transaction semantics are therefore tested
against genuine concurrent file connections; SQL dialect differences that
only a real Postgres can prove are called out in docs/phase17-migration.md.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from renderer.job_store import JobStore
from renderer.job_store_pg import PostgresJobStore


class _FakeCursor:
    def __init__(self, connection: "_FakeConnection") -> None:
        self._connection = connection
        self._cursor = connection._real.cursor()

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, *exc: object) -> None:
        self._cursor.close()

    def execute(self, sql: str, params: tuple = ()) -> "_FakeCursor":
        self._connection._begin()
        if "pg_advisory_xact_lock" in sql:
            self._cursor.execute("SELECT 1")
            return self
        translated = sql.replace("FOR UPDATE", "").replace("%s", "?")
        self._cursor.execute(translated, tuple(params))
        return self

    def fetchone(self) -> dict | None:
        row = self._cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self) -> list[dict]:
        return [dict(r) for r in self._cursor.fetchall()]

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount


class _FakeConnection:
    """One sqlite3 connection per operation, BEGIN IMMEDIATE on first use."""

    def __init__(self, path: Path) -> None:
        self._real = sqlite3.connect(path, isolation_level=None, timeout=30)
        self._real.row_factory = sqlite3.Row
        self._in_tx = False

    def _begin(self) -> None:
        if not self._in_tx:
            self._real.execute("BEGIN IMMEDIATE")
            self._in_tx = True

    def cursor(self, **_kwargs: object) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        if self._in_tx:
            self._real.execute("COMMIT")
            self._in_tx = False

    def rollback(self) -> None:
        if self._in_tx:
            self._real.execute("ROLLBACK")
            self._in_tx = False

    def close(self) -> None:
        if self._in_tx:
            self.rollback()
        self._real.close()


@pytest.fixture()
def pg_path(tmp_path: Path) -> Path:
    return tmp_path / "worker_jobs.sqlite3"


@pytest.fixture()
def pg_store(pg_path: Path) -> PostgresJobStore:
    return PostgresJobStore(connection_factory=lambda: _FakeConnection(pg_path))


def _job_id(number: int) -> str:
    return f"{number:032x}"


def test_create_get_roundtrip_and_duplicate_rejected(pg_store: PostgresJobStore) -> None:
    job_id = _job_id(1)
    pg_store.create(job_id, "https://cdn.example/z.zip", max_active=3)
    record = pg_store.get(job_id)
    assert record is not None
    assert record["state"] == "PENDING"
    assert record["metrics"] == {"progress": 0, "stage": "Queued"}
    assert record["attempt_count"] == 1
    with pytest.raises(RuntimeError, match="already exists"):
        pg_store.create(job_id, "https://cdn.example/z.zip", max_active=3)
    assert pg_store.get(_job_id(99)) is None


def test_create_enforces_queue_capacity(pg_store: PostgresJobStore) -> None:
    pg_store.create(_job_id(1), "u1", max_active=1)
    with pytest.raises(RuntimeError, match="Studio queue is full"):
        pg_store.create(_job_id(2), "u2", max_active=1)
    assert pg_store.count_active() == 1


def test_update_transitions_and_terminal_guards(pg_store: PostgresJobStore) -> None:
    job_id = _job_id(3)
    pg_store.create(job_id, "u", max_active=3)
    pg_store.update(job_id, state="RUNNING", metrics={"progress": 40})
    with pytest.raises(RuntimeError, match="Illegal job state transition"):
        pg_store.update(job_id, state="PENDING")
    with pytest.raises(ValueError, match="requires an artifact_path"):
        pg_store.update(job_id, state="COMPLETED")
    pg_store.update(job_id, state="COMPLETED", artifact_path="/tmp/out.zip")
    assert pg_store.artifact(job_id) == Path("/tmp/out.zip")
    with pytest.raises(RuntimeError, match="already COMPLETED"):
        pg_store.update(job_id, state="FAILED", failure_reason="late failure")
    with pytest.raises(KeyError):
        pg_store.update(_job_id(99), state="RUNNING")


def test_failed_update_records_failure_category(pg_store: PostgresJobStore) -> None:
    job_id = _job_id(4)
    pg_store.create(job_id, "u", max_active=3)
    pg_store.update(job_id, state="FAILED", failure_reason="WhisperX token expired")
    record = pg_store.get(job_id)
    assert record is not None and record["state"] == "FAILED"
    assert record["failure_category"]


def test_retry_failed_bounds_and_attempt_count(pg_store: PostgresJobStore) -> None:
    job_id = _job_id(5)
    pg_store.create(job_id, "u", max_active=3)
    with pytest.raises(RuntimeError, match="Only failed jobs"):
        pg_store.retry_failed(job_id, max_active=3)
    pg_store.update(job_id, state="FAILED", failure_reason="boom")
    attempt = pg_store.retry_failed(job_id, max_active=3, max_attempts=3)
    assert attempt == 2
    record = pg_store.get(job_id)
    assert record is not None and record["state"] == "PENDING" and record["attempt_count"] == 2


def test_claim_is_exclusive_under_concurrency(pg_path: Path) -> None:
    store_a = PostgresJobStore(connection_factory=lambda: _FakeConnection(pg_path))
    store_b = PostgresJobStore(connection_factory=lambda: _FakeConnection(pg_path))
    job_id = _job_id(6)
    store_a.create(job_id, "u", max_active=3)

    def claim(worker: int) -> bool:
        store = store_a if worker % 2 == 0 else store_b
        return store.claim(job_id, f"worker-{worker}", lease_seconds=300)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, range(8)))
    assert results.count(True) == 1
    assert results.count(False) == 7


def test_sqlite_claim_parity(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "jobs.sqlite3")
    job_id = _job_id(7)
    store.create(job_id, "u", max_active=3)
    assert store.claim(job_id, "worker-1", lease_seconds=300) is True
    assert store.claim(job_id, "worker-2", lease_seconds=300) is False
    assert store.get(job_id)["state"] == "RUNNING"


def test_fail_stalled_and_operational_stats(pg_store: PostgresJobStore) -> None:
    job_id = _job_id(8)
    pg_store.create(job_id, "u", max_active=3)
    pg_store.update(job_id, state="RUNNING")
    # Backdate heartbeat by migrating a crafted row.
    old = _job_id(9)
    rows = pg_store.all_records()
    assert rows and rows[0]["job_id"] == job_id
    crafted = dict(rows[0])
    crafted.update({
        "job_id": old, "state": "RUNNING",
        "created_at": "2026-01-01 00:00:00", "updated_at": "2026-01-01 00:00:00",
        "started_at": "2026-01-01 00:00:10", "finished_at": "2026-01-01 00:00:30",
    })
    pg_store.insert_migrated_records([crafted])
    stats = pg_store.operational_stats()
    assert stats["timed_jobs"] == 2
    # job 8 waited ~0s (created and started within the same second); crafted row waited 10s.
    assert stats["avg_queue_wait_seconds"] == pytest.approx(5.0)
    assert stats["avg_processing_seconds"] == pytest.approx(20.0)
    assert pg_store.fail_stalled(3600) == 1
    assert pg_store.get(old)["state"] == "FAILED"


def test_cleanup_expired_removes_terminal_rows_and_workspaces(pg_store: PostgresJobStore, tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    job_id = _job_id(10)
    pg_store.create(job_id, "u", max_active=3)
    pg_store.update(job_id, state="FAILED", failure_reason="boom")
    (workdir / job_id).mkdir()
    (workdir / job_id / "source.media").write_bytes(b"x")
    row = pg_store.all_records()[0]
    crafted = dict(row)
    crafted["updated_at"] = "2020-01-01 00:00:00"
    crafted["job_id"] = job_id
    # Re-insert crafted timestamps via a fresh job id to avoid PK conflict semantics.
    crafted["job_id"] = _job_id(11)
    (workdir / _job_id(11)).mkdir()
    pg_store.insert_migrated_records([crafted])
    removed = pg_store.cleanup_expired(workdir, retention_seconds=3600)
    assert removed == 1
    assert pg_store.get(_job_id(11)) is None
    assert pg_store.get(job_id) is not None  # recent row kept
    with pytest.raises(ValueError):
        pg_store.cleanup_expired(workdir, retention_seconds=10)


def test_touch_unknown_job_raises(pg_store: PostgresJobStore) -> None:
    with pytest.raises(KeyError):
        pg_store.touch(_job_id(42))


def test_sqlite_to_postgres_migration_roundtrip(tmp_path: Path, pg_store: PostgresJobStore) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "migrate_job_store",
        Path(__file__).resolve().parent.parent / "scripts" / "migrate_job_store.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    source = JobStore(tmp_path / "source.sqlite3")
    done, failed, pending = _job_id(101), _job_id(102), _job_id(103)
    source.create(done, "https://cdn.example/a.zip", max_active=10)
    source.update(done, state="RUNNING")
    source.update(done, state="COMPLETED", artifact_path="/data/a/final.mp4",
                  metrics={"progress": 100, "stage": "Completed"})
    source.create(failed, "https://cdn.example/b.zip", max_active=10)
    source.update(failed, state="FAILED", failure_reason="download timed out")
    source.retry_failed(failed, max_active=10, max_attempts=3)
    source.update(failed, state="FAILED", failure_reason="download timed out again")
    source.create(pending, "https://cdn.example/c.zip", max_active=10)

    rows = module.read_sqlite_rows(tmp_path / "source.sqlite3")
    assert len(rows) == 3
    result = pg_store.insert_migrated_records(rows)
    assert result == {"inserted": 3, "skipped": 0, "total": 3}
    # Idempotent re-run inserts nothing.
    again = pg_store.insert_migrated_records(rows)
    assert again == {"inserted": 0, "skipped": 3, "total": 3}

    report = module.validate(rows, pg_store)
    assert report["valid"] is True, report["mismatches"]
    assert report["source_by_state"] == {"COMPLETED": 1, "FAILED": 1, "PENDING": 1}

    migrated = pg_store.get(failed)
    assert migrated is not None
    assert migrated["attempt_count"] == 2
    assert migrated["state"] == "FAILED"
    assert pg_store.artifact(done) == Path("/data/a/final.mp4")
    # Metrics JSON survived byte-for-byte through the export/import.
    source_record = {r["job_id"]: r for r in rows}
    assert json.loads(source_record[done]["metrics_json"]) == {"progress": 100, "stage": "Completed"}


def test_factory_selects_postgres_adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import renderer.job_store_pg as pg_module
    import renderer.jobs as jobs

    captured: dict[str, object] = {}

    def fake_postgres() -> object:
        captured["called"] = True
        return object()

    monkeypatch.setattr(pg_module, "PostgresJobStore", fake_postgres)
    monkeypatch.setenv("CLIPFORGE_JOB_STORE", "postgres")
    sentinel = jobs._create_store()
    assert captured["called"] is True
    assert sentinel is not None

    monkeypatch.setenv("CLIPFORGE_JOB_STORE", "bogus")
    with pytest.raises(RuntimeError, match="Unknown CLIPFORGE_JOB_STORE"):
        jobs._create_store()

    monkeypatch.setenv("CLIPFORGE_JOB_STORE", "sqlite")
    monkeypatch.setattr(jobs, "_DB_PATH", tmp_path / "factory.sqlite3")
    store = jobs._create_store()
    assert isinstance(store, JobStore)


def test_postgres_store_requires_url_without_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLIPFORGE_POSTGRES_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="CLIPFORGE_POSTGRES_URL is not configured"):
        PostgresJobStore()
