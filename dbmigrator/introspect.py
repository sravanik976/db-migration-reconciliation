"""Reads source table definitions and works out a safe load order."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter

from sqlalchemy import MetaData, Table, func, select
from sqlalchemy.engine import Engine


def reflect(engine: Engine, schema: str, only: list[str] | None = None) -> MetaData:
    md = MetaData(schema=schema)
    md.reflect(bind=engine, schema=schema, only=only, resolve_fks=True)
    return md


def source_tables(md: MetaData, schema: str) -> dict[str, Table]:
    return {t.name: t for t in md.tables.values() if t.schema == schema}


def load_order(tables: dict[str, Table]) -> list[str]:
    """Parents before children. Self-references are ignored (handled by loading FKs last)."""
    graph: dict[str, set[str]] = {name: set() for name in tables}
    for name, t in tables.items():
        for fk in t.foreign_keys:
            parent = fk.column.table.name
            if parent != name and parent in tables:
                graph[name].add(parent)
    try:
        return list(TopologicalSorter(graph).static_order())
    except CycleError as e:
        raise RuntimeError(f"circular foreign keys between tables: {e.args[1]}") from None


def row_count(engine: Engine, table: Table, where: str | None = None) -> int:
    q = select(func.count()).select_from(table)
    if where:
        from sqlalchemy import text
        q = q.where(text(where))
    with engine.connect() as conn:
        return conn.execute(q).scalar_one()
