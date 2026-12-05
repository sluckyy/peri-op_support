"""Tracked database migrations, applied by the app itself at startup.

Until now migrations were applied by hand with a one-off Container Apps
Job (docs/ops/azure-deployment.md), which needed a fresh registry token
each time and knew nothing about what was already applied. Now each file
in db/migrations/ is applied once, in filename order, and recorded in
`schema_migrations`; a Postgres advisory lock stops two app replicas
starting at once from racing.

Databases migrated by hand before tracking existed (the live demo
database had everything up to BASELINE) are recognised by having the
schema but no `schema_migrations` table: those files are recorded as
already applied rather than run again.
"""
from __future__ import annotations

import logging
import pathlib

import psycopg

from periop_core.dataset import REPO_ROOT

log = logging.getLogger(__name__)

MIGRATIONS_DIR = REPO_ROOT / "db" / "migrations"
BASELINE = "0009_audit_trail_escalation_events.sql"  # last file applied by hand before tracking
_LOCK_KEY = 7_270_417  # arbitrary, app-wide


def migration_files(directory: pathlib.Path = MIGRATIONS_DIR) -> list[pathlib.Path]:
    return sorted(directory.glob("*.sql"))


def _applied(conn: psycopg.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT filename FROM schema_migrations").fetchall()}


def status(conninfo: str, directory: pathlib.Path = MIGRATIONS_DIR) -> dict:
    """Which migrations are applied and which are still pending."""
    files = [f.name for f in migration_files(directory)]
    with psycopg.connect(conninfo, connect_timeout=5) as conn:
        tracked = conn.execute("SELECT to_regclass('public.schema_migrations')").fetchone()[0]
        applied = _applied(conn) if tracked else set()
    return {"latest_applied": max(applied) if applied else None,
            "pending": [f for f in files if f not in applied]}


def migrate(conninfo: str, directory: pathlib.Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every pending migration; returns the filenames applied."""
    files = migration_files(directory)
    done: list[str] = []
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
        try:
            if conn.execute("SELECT to_regclass('public.schema_migrations')").fetchone()[0] is None:
                had_schema = conn.execute("SELECT to_regclass('public.session')").fetchone()[0] is not None
                conn.execute(
                    "CREATE TABLE schema_migrations ("
                    " filename TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
                )
                if had_schema:
                    for f in files:
                        if f.name <= BASELINE:
                            conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (f.name,))
                    log.info("existing schema recorded as migrated up to %s", BASELINE)
            applied = _applied(conn)
            for f in files:
                if f.name in applied:
                    continue
                with conn.transaction():
                    conn.execute(f.read_text())
                    conn.execute("INSERT INTO schema_migrations (filename) VALUES (%s)", (f.name,))
                log.info("applied migration %s", f.name)
                done.append(f.name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
    return done
