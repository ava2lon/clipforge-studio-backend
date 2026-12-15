#!/usr/bin/env python3
"""Migrate worker job records from SQLite to Postgres (Phase 17).

Usage (backend repo root):
    CLIPFORGE_POSTGRES_URL=postgres://... .venv/bin/python \\
        scripts/migrate_job_store.py [--sqlite PATH] [--dry-run]

The source is opened read-only. Target rows are inserted with
ON CONFLICT (job_id) DO NOTHING via PostgresJobStore.insert_migrated_records,
so re-running is safe. Validation compares job counts by state and every
critical field for shared job_ids; exit code is non-zero on any mismatch.

Cutover: after a clean run, set CLIPFORGE_JOB_STORE=postgres on the Space
(CLIPFORGE_POSTGRES_URL secret). Rollback: set CLIPFORGE_JOB_STORE=sqlite
again; the SQLite file is never touched by this script.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from renderer.job_store_pg import PostgresJobStore, _fmt_ts  # noqa: E402

CRITICAL_FIELDS = (
    "state", "metrics_json", "failure_reason", "failure_category",
    "download_url", "artifact_path", "attempt_count",
    "created_at", "updated_at", "started_at", "finished_at",
)


def read_sqlite_rows(path: str | Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{Path(path).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM jobs ORDER BY created_at, job_id").fetchall()
    finally:
        conn.close()
    records = []
    for row in rows:
        record = dict(row)
        record.setdefault("claimed_by", None)
        record.setdefault("lease_expires_at", None)
        for key in ("created_at", "updated_at", "started_at", "finished_at", "lease_expires_at"):
            record[key] = _fmt_ts(record.get(key))
        records.append(record)
    return records


def validate(source_rows: list[dict[str, Any]], target: PostgresJobStore) -> dict[str, Any]:
    target_rows = {row["job_id"]: row for row in target.all_records()}
    source_by_state: dict[str, int] = {}
    for row in source_rows:
        source_by_state[row["state"]] = source_by_state.get(row["state"], 0) + 1
    target_by_state: dict[str, int] = {}
    for row in target_rows.values():
        target_by_state[row["state"]] = target_by_state.get(row["state"], 0) + 1

    mismatches: list[str] = []
    for row in source_rows:
        target_row = target_rows.get(row["job_id"])
        if target_row is None:
            mismatches.append(f"{row['job_id']}: missing in target")
            continue
        for field in CRITICAL_FIELDS:
            source_value = row.get(field)
            target_value = target_row.get(field)
            if field == "attempt_count":
                source_value = int(source_value or 1)
                target_value = int(target_value or 1)
            if field in ("created_at", "updated_at", "started_at", "finished_at"):
                source_value, target_value = _fmt_ts(source_value), _fmt_ts(target_value)
            if source_value != target_value:
                mismatches.append(f"{row['job_id']}.{field}: {source_value!r} != {target_value!r}")
    return {
        "source_count": len(source_rows),
        "target_count": len(target_rows),
        "source_by_state": source_by_state,
        "target_by_state": target_by_state,
        "mismatches": mismatches[:50],
        "mismatch_total": len(mismatches),
        "valid": not mismatches and len(source_rows) == len(target_rows),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sqlite",
        default=os.getenv("CLIPFORGE_DB_PATH") or str(Path(os.getenv("CLIPFORGE_WORKDIR", "/tmp/clipforge")) / "clipforge.sqlite3"),
        help="Path to the source SQLite database (default: $CLIPFORGE_DB_PATH or <$CLIPFORGE_WORKDIR>/clipforge.sqlite3)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Validate only; insert nothing")
    args = parser.parse_args()

    rows = read_sqlite_rows(args.sqlite)
    store = PostgresJobStore()
    result: dict[str, Any] = {"source_rows": len(rows), "dry_run": args.dry_run}
    if not args.dry_run:
        result["insert"] = store.insert_migrated_records(rows)
    report = validate(rows, store)
    result["validation"] = report
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if report["valid"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
