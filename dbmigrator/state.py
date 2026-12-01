"""
Per-table progress log kept in the target database (_dbmig.table_runs).
Lets an interrupted load resume from the last committed primary key
instead of starting over.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import Column, DateTime, Integer, MetaData, String, Table, Text, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateSchema

STATE_SCHEMA = "_dbmig"
md = MetaData(schema=STATE_SCHEMA)

table_runs = Table(
    "table_runs", md,
    Column("run_id", String(40), primary_key=True),
    Column("table_name", String(128), primary_key=True),
    Column("status", String(16), nullable=False),          # running | done | failed
    Column("rows_copied", Integer, nullable=False, default=0),
    Column("last_pk", Text),                               # JSON list of the last committed key
    Column("started_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("error", Text),
)


def now():
    return datetime.now(timezone.utc)


def ensure(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(CreateSchema(STATE_SCHEMA, if_not_exists=True))
        md.create_all(conn)


def start(engine: Engine, run_id: str, table: str) -> None:
    with engine.begin() as conn:
        conn.execute(table_runs.delete().where(
            (table_runs.c.run_id == run_id) & (table_runs.c.table_name == table)))
        conn.execute(table_runs.insert().values(
            run_id=run_id, table_name=table, status="running", rows_copied=0, started_at=now()))


def checkpoint(conn, run_id: str, table: str, rows_copied: int, last_pk: list) -> None:
    """Called inside the same transaction as the batch insert, so they commit together."""
    conn.execute(update(table_runs)
                 .where((table_runs.c.run_id == run_id) & (table_runs.c.table_name == table))
                 .values(rows_copied=rows_copied, last_pk=json.dumps(last_pk, default=str)))


def finish(engine: Engine, run_id: str, table: str, status: str, error: str | None = None) -> None:
    with engine.begin() as conn:
        conn.execute(update(table_runs)
                     .where((table_runs.c.run_id == run_id) & (table_runs.c.table_name == table))
                     .values(status=status, finished_at=now(), error=error))


def resumable(engine: Engine, table: str) -> tuple[str, int, list] | None:
    """Latest unfinished run for the table: (run_id, rows_copied, last_pk)."""
    with engine.connect() as conn:
        row = conn.execute(
            select(table_runs.c.run_id, table_runs.c.rows_copied, table_runs.c.last_pk, table_runs.c.status)
            .where(table_runs.c.table_name == table)
            .order_by(table_runs.c.started_at.desc())
            .limit(1)
        ).first()
    if row is None or row.status == "done" or row.last_pk is None:
        return None
    return row.run_id, row.rows_copied, json.loads(row.last_pk)
