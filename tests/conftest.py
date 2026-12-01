"""
Integration tests need a PostgreSQL server. Point TEST_PG_URL at a role
that can create databases; each test session creates and drops its own
source and target databases.
"""
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent
ADMIN_URL = os.getenv("TEST_PG_URL", "postgresql+psycopg2://postgres:postgres@localhost:5432/postgres")
SECRET = "integration-test-secret-xyz123"


def _pg_available() -> bool:
    try:
        with create_engine(ADMIN_URL).connect():
            return True
    except Exception:
        return False


@pytest.fixture(scope="session")
def pg_dbs():
    if not _pg_available():
        pytest.skip("PostgreSQL not reachable at TEST_PG_URL")
    admin = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    suffix = uuid.uuid4().hex[:6]
    names = {"source": f"dbmig_src_{suffix}", "target": f"dbmig_tgt_{suffix}"}
    with admin.connect() as c:
        for n in names.values():
            c.execute(text(f"create database {n}"))
    urls = {k: make_url(ADMIN_URL).set(database=v).render_as_string(hide_password=False) for k, v in names.items()}

    src = create_engine(urls["source"])
    with src.begin() as c:
        c.exec_driver_sql((ROOT / "source_init" / "01_legacy_schema.sql").read_text())
    src.dispose()
    subprocess.run([sys.executable, str(ROOT / "scripts" / "seed_source.py"), "--url", urls["source"],
                    "--customers", "300"], check=True, capture_output=True)

    yield urls

    with admin.connect() as c:
        for n in names.values():
            c.execute(text(f"drop database if exists {n} with (force)"))


@pytest.fixture
def env(pg_dbs, monkeypatch):
    monkeypatch.setenv("SOURCE_DB_URL", pg_dbs["source"])
    monkeypatch.setenv("TARGET_DB_URL", pg_dbs["target"])
    monkeypatch.setenv("MASKING_SECRET", SECRET)
    return pg_dbs
