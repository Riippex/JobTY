"""Versioned, idempotent SQLite migrations for JobTY.

Migrations preserve existing profiles, CVs, and job history without ever
requiring the user to delete ``back/data`` or Docker volumes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from app.services.url_normalizer import normalize_job_url

logger = logging.getLogger(__name__)

_VALID_VACANCY_STATUSES = {"saved", "shortlisted", "rejected", "manual_required", "applied"}

_M1_JOB_COLUMNS: list[tuple[str, str]] = [
    ("normalized_url", "TEXT NOT NULL DEFAULT ''"),
    ("source", "TEXT NOT NULL DEFAULT 'legacy'"),
    ("description", "TEXT NOT NULL DEFAULT ''"),
    ("location", "TEXT"),
    ("salary_text", "TEXT"),
    ("salary_min", "INTEGER"),
    ("salary_max", "INTEGER"),
    ("salary_currency", "TEXT"),
    ("salary_period", "TEXT"),
    ("remote", "BOOLEAN"),
    ("job_type", "TEXT"),
    ("evaluation_status", "TEXT NOT NULL DEFAULT 'pending'"),
    ("evaluation_json", "JSON"),
    ("evaluation_fingerprint", "TEXT"),
    ("last_error", "TEXT"),
    ("legacy_status", "TEXT"),
    ("application_provenance", "TEXT"),
    ("updated_at", "DATETIME"),
]


def _backup_sqlite_file(engine: AsyncEngine, migration_name: str) -> Path | None:
    """Create a consistent sibling backup of an on-disk SQLite DB before migrating.

    Uses SQLite's online backup API rather than raw file copy so committed frames
    in active ``-wal`` files are always included in the backup snapshot.
    """
    db_path_str = engine.url.database
    if not db_path_str or db_path_str == ":memory:":
        return None
    db_path = Path(db_path_str)
    if not db_path.exists() or db_path.stat().st_size == 0:
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    backup_path = db_path.with_name(f"{db_path.name}.pre_{migration_name}_{stamp}.bak")
    with (
        closing(sqlite3.connect(db_path)) as src_conn,
        closing(sqlite3.connect(backup_path)) as dst_conn,
    ):
        src_conn.backup(dst_conn)
    logger.info("Created consistent SQLite pre-migration backup at %s", backup_path)
    return backup_path


def _ensure_migrations_table(conn: Connection) -> None:
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )
    )


def _applied_versions(conn: Connection) -> set[int]:
    rows = conn.execute(text("SELECT version FROM schema_migrations")).fetchall()
    return {int(row[0]) for row in rows}


def _table_exists(conn: Connection, table_name: str) -> bool:
    row = conn.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name"),
        {"name": table_name},
    ).fetchone()
    return row is not None


def _table_columns(conn: Connection, table_name: str) -> set[str]:
    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {str(row[1]) for row in rows}


def _valid_score(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if 0 <= parsed <= 100:
        return parsed
    return None


def _read_job_rows(conn: Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        text(
            """
            SELECT id, profile_id, url, normalized_url, source, company, title,
                   description, location, salary_text, salary_min, salary_max,
                   salary_currency, salary_period, remote, job_type, score,
                   status, evaluation_status, evaluation_json, evaluation_fingerprint,
                   last_error, legacy_status, application_provenance, applied_at, created_at
            FROM jobs
            ORDER BY id ASC
            """
        )
    ).mappings().all()
    return [dict(row) for row in rows]


def _migrate_001_m1_jobs(conn: Connection) -> None:
    """Add M1 evaluation/identity columns, migrate legacy statuses, merge duplicates."""
    if not _table_exists(conn, "jobs"):
        return

    existing_cols = _table_columns(conn, "jobs")
    for col_name, col_ddl in _M1_JOB_COLUMNS:
        if col_name not in existing_cols:
            conn.execute(text(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_ddl}"))

    rows = _read_job_rows(conn)
    for row in rows:
        row["normalized_url"] = (
            row["normalized_url"]
            if row["normalized_url"]
            else normalize_job_url(row["url"] or "")
        )
        if not row["source"]:
            row["source"] = "legacy"
        if row["description"] is None:
            row["description"] = ""

        raw_status = str(row["status"] or "")
        eval_json = row["evaluation_json"]
        if isinstance(eval_json, str):
            try:
                eval_json = json.loads(eval_json)
            except (json.JSONDecodeError, TypeError):
                eval_json = None

        eval_status = row["evaluation_status"] or "pending"
        score = _valid_score(row["score"])
        score_was_out_of_bounds = row["score"] is not None and score is None
        last_error = row["last_error"]
        legacy_status = row["legacy_status"]
        provenance = row["application_provenance"]
        new_status = raw_status

        if raw_status == "applied":
            new_status = "applied"
            if not provenance:
                provenance = "legacy_unverified"
            if score_was_out_of_bounds:
                eval_status = "failed"
                last_error = last_error or "Legacy score out of valid 0..100 range"
            elif score is not None and eval_status == "pending":
                eval_status = "scored"
                if eval_json is None:
                    eval_json = {
                        "score": score,
                        "reasons": [],
                        "concerns": [],
                        "recommendation": None,
                        "legacy": True,
                    }
        elif raw_status in _VALID_VACANCY_STATUSES:
            new_status = raw_status
            if score_was_out_of_bounds:
                eval_status = "failed"
                last_error = last_error or "Legacy score out of valid 0..100 range"
        elif raw_status == "pending":
            legacy_status = legacy_status or raw_status
            new_status = "saved"
            if score_was_out_of_bounds:
                eval_status = "failed"
                last_error = last_error or "Legacy score out of valid 0..100 range"
        elif raw_status == "skipped":
            legacy_status = legacy_status or raw_status
            new_status = "rejected"
            if score_was_out_of_bounds:
                eval_status = "failed"
                last_error = last_error or "Legacy score out of valid 0..100 range"
        elif raw_status == "error":
            legacy_status = legacy_status or raw_status
            new_status = "saved"
            eval_status = "failed"
            score = None
            last_error = last_error or "Migrated from legacy error state"
        else:
            # Try extracting legacy job_scorer JSON embedded in jobs.status
            parsed_status: Any = None
            try:
                parsed_status = json.loads(raw_status)
            except (json.JSONDecodeError, TypeError):
                parsed_status = None

            legacy_status = legacy_status or raw_status
            new_status = "saved"  # reviewable state, never applied

            if isinstance(parsed_status, dict):
                candidate_score = _valid_score(parsed_status.get("score", row["score"]))
                reasons = (
                    [str(x) for x in parsed_status.get("reasons", []) if x]
                    if isinstance(parsed_status.get("reasons"), list)
                    else []
                )
                concerns = (
                    [str(x) for x in parsed_status.get("concerns", []) if x]
                    if isinstance(parsed_status.get("concerns"), list)
                    else []
                )
                recommendation = parsed_status.get("recommendation")
                if not isinstance(recommendation, str):
                    recommendation = None

                if candidate_score is not None:
                    score = candidate_score
                    eval_status = "scored"
                    eval_json = {
                        "score": candidate_score,
                        "reasons": reasons,
                        "concerns": concerns,
                        "recommendation": recommendation,
                        "legacy": True,
                    }
                else:
                    score = None
                    eval_status = "failed"
                    last_error = last_error or "Legacy score JSON had invalid or missing 0..100 score"
            else:
                if score_was_out_of_bounds:
                    eval_status = "failed"
                    last_error = last_error or "Legacy score out of valid 0..100 range"

        row["status"] = new_status
        row["score"] = score
        row["evaluation_status"] = eval_status
        row["evaluation_json"] = json.dumps(eval_json) if eval_json is not None else None
        row["last_error"] = last_error
        row["legacy_status"] = legacy_status
        row["application_provenance"] = provenance

    _merge_and_persist_job_rows(conn, rows)

    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_profile_normalized_url
            ON jobs (profile_id, normalized_url)
            """
        )
    )


def _merge_and_persist_job_rows(conn: Connection, rows: list[dict[str, Any]]) -> None:
    # Conservatively merge duplicates on (profile_id, normalized_url)
    grouped: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[(int(row["profile_id"]), str(row["normalized_url"]))].append(row)

    duplicate_ids_to_delete: list[int] = []
    surviving_rows: list[dict[str, Any]] = []

    for group in grouped.values():
        if len(group) == 1:
            surviving_rows.append(group[0])
            continue

        # Prefer applied rows with applied_at, then scored rows, then earliest id
        group.sort(
            key=lambda r: (
                0 if r["status"] == "applied" else 1,
                0 if r["applied_at"] is not None else 1,
                0 if r["evaluation_status"] == "scored" else 1,
                int(r["id"]),
            )
        )
        survivor = group[0]
        for dup in group[1:]:
            duplicate_ids_to_delete.append(int(dup["id"]))
            if dup["status"] == "applied":
                survivor["status"] = "applied"
                if survivor["applied_at"] is None and dup["applied_at"] is not None:
                    survivor["applied_at"] = dup["applied_at"]
                if not survivor["application_provenance"]:
                    survivor["application_provenance"] = (
                        dup["application_provenance"] or "legacy_unverified"
                    )
            for field in (
                "company",
                "title",
                "description",
                "location",
                "salary_text",
                "salary_min",
                "salary_max",
                "salary_currency",
                "salary_period",
                "remote",
                "job_type",
                "legacy_status",
            ):
                if survivor[field] in (None, "") and dup[field] not in (None, ""):
                    survivor[field] = dup[field]
            if survivor["evaluation_status"] != "scored" and dup["evaluation_status"] == "scored":
                survivor["evaluation_status"] = dup["evaluation_status"]
                survivor["score"] = dup["score"]
                survivor["evaluation_json"] = dup["evaluation_json"]
                survivor["evaluation_fingerprint"] = dup["evaluation_fingerprint"]
        surviving_rows.append(survivor)

    for dup_id in duplicate_ids_to_delete:
        conn.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": dup_id})

    for row in surviving_rows:
        conn.execute(
            text(
                """
                UPDATE jobs
                SET normalized_url = :normalized_url,
                    source = :source,
                    company = :company,
                    title = :title,
                    description = :description,
                    location = :location,
                    salary_text = :salary_text,
                    salary_min = :salary_min,
                    salary_max = :salary_max,
                    salary_currency = :salary_currency,
                    salary_period = :salary_period,
                    remote = :remote,
                    job_type = :job_type,
                    score = :score,
                    status = :status,
                    evaluation_status = :evaluation_status,
                    evaluation_json = :evaluation_json,
                    evaluation_fingerprint = :evaluation_fingerprint,
                    last_error = :last_error,
                    legacy_status = :legacy_status,
                    application_provenance = :application_provenance,
                    applied_at = :applied_at
                WHERE id = :id
                """
            ),
            row,
        )


def _migrate_002_job_url_identity(conn: Connection) -> None:
    """Refresh rows normalized before fragment and query identities were preserved."""
    if not _table_exists(conn, "jobs"):
        return

    rows = _read_job_rows(conn)
    prefix = f"migration-002:{uuid4().hex}:"
    temporary_keys = []
    for row in rows:
        normalized = normalize_job_url(row["url"])
        if normalized != row["normalized_url"]:
            temporary_keys.append({"id": row["id"], "key": f"{prefix}{row['id']}"})
            row["normalized_url"] = normalized

    if temporary_keys:
        # Release old keys before assigning new ones, keeping the unique index active.
        conn.execute(text("UPDATE jobs SET normalized_url = :key WHERE id = :id"), temporary_keys)
        _merge_and_persist_job_rows(conn, rows)


def _migrate_003_m2_runs_and_attempts(conn: Connection) -> None:
    """Create durable agent_runs and application_attempts tables and active-claim index."""
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL REFERENCES profiles(id),
                profile_name TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'assisted',
                status TEXT NOT NULL DEFAULT 'running',
                policy_json JSON NOT NULL DEFAULT '{}',
                candidate_snapshot_json JSON NOT NULL DEFAULT '{}',
                jobs_discovered INTEGER NOT NULL DEFAULT 0,
                jobs_evaluated INTEGER NOT NULL DEFAULT 0,
                jobs_applied INTEGER NOT NULL DEFAULT 0,
                jobs_skipped INTEGER NOT NULL DEFAULT 0,
                jobs_manual_required INTEGER NOT NULL DEFAULT 0,
                errors_json JSON NOT NULL DEFAULT '[]',
                last_error TEXT,
                started_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                stopped_at DATETIME,
                updated_at DATETIME
            )
            """
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_agent_runs_profile_id ON agent_runs (profile_id)"
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS application_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER NOT NULL REFERENCES jobs(id),
                profile_id INTEGER NOT NULL REFERENCES profiles(id),
                run_id INTEGER REFERENCES agent_runs(id),
                mode TEXT NOT NULL DEFAULT 'assisted',
                state TEXT NOT NULL DEFAULT 'awaiting_approval',
                outcome TEXT,
                approval_fingerprint TEXT,
                answers_json JSON NOT NULL DEFAULT '{}',
                approved_at DATETIME,
                submitted_at DATETIME,
                completed_at DATETIME,
                diagnostic TEXT,
                evidence_json JSON,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                updated_at DATETIME
            )
            """
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_application_attempts_job_id ON application_attempts (job_id)"
        )
    )
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_application_attempts_profile_id ON application_attempts (profile_id)"
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_attempts_active_submitting_per_job
            ON application_attempts (job_id)
            WHERE state = 'submitting'
            """
        )
    )


MIGRATIONS: list[tuple[int, str, Any]] = [
    (1, "001_m1_jobs_evaluation_and_identity", _migrate_001_m1_jobs),
    (2, "002_preserve_job_url_identity", _migrate_002_job_url_identity),
    (3, "003_m2_runs_and_attempts", _migrate_003_m2_runs_and_attempts),
]


async def reconcile_interrupted_state(engine: AsyncEngine) -> dict[str, int]:
    """On startup/restart, mark active runs interrupted and in-flight submits unknown."""
    now_iso = datetime.now(UTC).isoformat()

    def _reconcile(conn: Connection) -> dict[str, int]:
        runs_interrupted = 0
        attempts_marked_unknown = 0

        if _table_exists(conn, "agent_runs"):
            res_runs = conn.execute(
                text(
                    """
                    UPDATE agent_runs
                    SET status = 'interrupted',
                        stopped_at = COALESCE(stopped_at, :now),
                        updated_at = :now,
                        last_error = COALESCE(last_error, 'Run interrupted by process restart')
                    WHERE status IN ('running', 'stopping')
                    """
                ),
                {"now": now_iso},
            )
            runs_interrupted = int(res_runs.rowcount or 0)

        if _table_exists(conn, "application_attempts"):
            res_attempts = conn.execute(
                text(
                    """
                    UPDATE application_attempts
                    SET state = 'unknown',
                        outcome = 'unknown',
                        updated_at = :now,
                        diagnostic = COALESCE(
                            diagnostic,
                            'Submission was in progress when the process restarted — reconcile before retrying'
                        )
                    WHERE state = 'submitting'
                    """
                ),
                {"now": now_iso},
            )
            attempts_marked_unknown = int(res_attempts.rowcount or 0)

        return {
            "runs_interrupted": runs_interrupted,
            "attempts_marked_unknown": attempts_marked_unknown,
        }

    async with engine.begin() as conn:
        counts = await conn.run_sync(_reconcile)
    if counts["runs_interrupted"] or counts["attempts_marked_unknown"]:
        logger.warning(
            "Reconciled interrupted startup state: runs_interrupted=%d attempts_unknown=%d",
            counts["runs_interrupted"],
            counts["attempts_marked_unknown"],
        )
    return counts


async def run_migrations(engine: AsyncEngine) -> list[int]:
    """Run any pending versioned migrations against *engine*.

    Returns the list of newly applied migration versions.
    """
    applied_now: list[int] = []

    def _inspect_pending(conn: Connection) -> list[tuple[int, str, Any]]:
        _ensure_migrations_table(conn)
        done = _applied_versions(conn)
        return [m for m in MIGRATIONS if m[0] not in done]

    async with engine.begin() as conn:
        pending = await conn.run_sync(_inspect_pending)

    if not pending:
        return applied_now

    # Back up existing on-disk SQLite DB once before applying pending migrations
    await asyncio.to_thread(_backup_sqlite_file, engine, pending[0][1])

    for version, name, migrate_fn in pending:
        def _apply_one(conn: Connection, fn=migrate_fn, v=version, n=name) -> None:
            _ensure_migrations_table(conn)
            if v in _applied_versions(conn):
                return
            fn(conn)
            conn.execute(
                text(
                    "INSERT INTO schema_migrations (version, name, applied_at) "
                    "VALUES (:version, :name, :applied_at)"
                ),
                {
                    "version": v,
                    "name": n,
                    "applied_at": datetime.now(UTC).isoformat(),
                },
            )

        async with engine.begin() as conn:
            await conn.run_sync(_apply_one)
        applied_now.append(version)
        logger.info("Applied database migration %03d (%s)", version, name)

    return applied_now
