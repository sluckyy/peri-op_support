"""Tracked migrations applied by the app at startup (periop_core.migrations):
a fresh database gets everything; the live database, migrated by hand up
to BASELINE before tracking existed, gets only what came after."""
import psycopg
import pytest

from periop_core import migrations
from tests.conftest import ADMIN_CONNINFO, MIGRATIONS_DIR, _postgres_reachable

SCRATCH = "periop_migrate_test"


@pytest.fixture()
def scratch_db():
    if not _postgres_reachable():
        pytest.skip("No local Postgres reachable")
    with psycopg.connect(ADMIN_CONNINFO, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH}")
        admin.execute(f"CREATE DATABASE {SCRATCH}")
    conninfo = ADMIN_CONNINFO.replace("dbname=postgres", f"dbname={SCRATCH}")
    if "dbname=" not in conninfo:
        conninfo += f" dbname={SCRATCH}"
    yield conninfo
    with psycopg.connect(ADMIN_CONNINFO, autocommit=True) as admin:
        admin.execute(f"DROP DATABASE IF EXISTS {SCRATCH}")


def test_a_fresh_database_gets_every_migration_once(scratch_db):
    names = [f.name for f in migrations.migration_files(MIGRATIONS_DIR)]
    assert migrations.migrate(scratch_db) == names
    assert migrations.migrate(scratch_db) == []  # idempotent: a restart applies nothing
    assert migrations.status(scratch_db) == {"latest_applied": names[-1], "pending": []}


def test_a_hand_migrated_database_only_gets_the_newer_migrations(scratch_db):
    files = migrations.migration_files(MIGRATIONS_DIR)
    with psycopg.connect(scratch_db, autocommit=True) as conn:  # the old way: run by hand, untracked
        for f in files:
            if f.name <= migrations.BASELINE:
                conn.execute(f.read_text())
    newer = [f.name for f in files if f.name > migrations.BASELINE]
    assert migrations.status(scratch_db)["pending"] == [f.name for f in files]  # nothing tracked yet
    assert migrations.migrate(scratch_db) == newer
    assert migrations.status(scratch_db)["pending"] == []


def test_health_reports_a_migrated_database(client_for_health):
    resp = client_for_health.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["schema"] == migrations.migration_files(MIGRATIONS_DIR)[-1].name


@pytest.fixture()
def client_for_health(db_conninfo, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("PERIOP_DATABASE_URL", db_conninfo)
    from periop_api.app import app

    with TestClient(app) as c:
        yield c
