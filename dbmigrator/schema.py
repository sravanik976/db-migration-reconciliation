"""Target DDL: tables first, then (after the load) foreign keys and indexes."""
from __future__ import annotations

import logging

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.schema import AddConstraint, CreateSchema, CreateTable

from .plan import TablePlan

log = logging.getLogger(__name__)


def table_ddl(plans: list[TablePlan], dialect) -> list[str]:
    stmts = [str(CreateTable(p.target).compile(dialect=dialect)).strip() + ";" for p in plans]
    for p in plans:
        for fk in p.deferred_fks:
            stmts.append(
                f"ALTER TABLE {p.target.schema}.{p.target.name} ADD CONSTRAINT {fk.name} "
                f"FOREIGN KEY ({', '.join(fk.column_keys)}) REFERENCES "
                f"{fk.elements[0].target_fullname.rsplit('.', 1)[0]} "
                f"({', '.join(e.target_fullname.rsplit('.', 1)[1] for e in fk.elements)});"
            )
        for name, cols, unique in p.deferred_indexes:
            stmts.append(
                f"CREATE {'UNIQUE ' if unique else ''}INDEX {name} ON {p.target.schema}.{p.target.name} "
                f"({', '.join(cols)});"
            )
    return stmts


def create_tables(engine: Engine, plans: list[TablePlan], schema: str, recreate: bool = False) -> None:
    with engine.begin() as conn:
        conn.execute(CreateSchema(schema, if_not_exists=True))
        existing = set(inspect(conn).get_table_names(schema=schema))
        if recreate:
            # children first
            for p in reversed(plans):
                if p.target.name in existing:
                    conn.execute(text(f'DROP TABLE IF EXISTS "{schema}"."{p.target.name}" CASCADE'))
            existing = set()
        for p in plans:
            if p.target.name in existing:
                log.info("table %s.%s exists, leaving it", schema, p.target.name)
                continue
            conn.execute(CreateTable(p.target))
            log.info("created %s.%s", schema, p.target.name)


def create_constraints(engine: Engine, plans: list[TablePlan]) -> None:
    with engine.begin() as conn:
        insp = inspect(conn)
        for p in plans:
            existing_idx = {i["name"] for i in insp.get_indexes(p.target.name, schema=p.target.schema)}
            existing_fk = {f["name"] for f in insp.get_foreign_keys(p.target.name, schema=p.target.schema)}
            for spec in p.deferred_indexes:
                if spec[0] not in existing_idx:
                    p.build_index(spec).create(conn)
                    log.info("created index %s", spec[0])
            for fk in p.deferred_fks:
                if fk.name not in existing_fk:
                    p.target.append_constraint(fk)
                    conn.execute(AddConstraint(fk))
                    log.info("created foreign key %s", fk.name)
