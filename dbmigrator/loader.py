"""
Copies table data source -> target in primary-key order using keyset
pagination (WHERE pk > :last ORDER BY pk LIMIT n). Unlike OFFSET paging this
costs the same for the last page as the first, and the last key is a natural
resume point.

Each batch insert and its checkpoint commit in one target transaction, so
after a crash the target and the checkpoint always agree.
"""
from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass

from sqlalchemy import and_, or_, select, text
from sqlalchemy.engine import Engine

from . import state
from .plan import TablePlan

log = logging.getLogger(__name__)


@dataclass
class LoadResult:
    table: str
    rows: int
    seconds: float
    resumed: bool

    @property
    def rows_per_second(self) -> float:
        return self.rows / self.seconds if self.seconds else 0.0


def _after(cols, last: list):
    """Row-value comparison (a, b) > (x, y) spelled out so it works on any database."""
    clauses = []
    for i in range(len(cols)):
        eq = [cols[j] == last[j] for j in range(i)]
        clauses.append(and_(*eq, cols[i] > last[i]))
    return or_(*clauses)


def copy_table(src: Engine, tgt: Engine, plan: TablePlan, batch_size: int,
               run_id: str | None = None, resume: bool = False) -> LoadResult:
    if not plan.source_pk:
        raise ValueError(f"{plan.name}: no primary key; keyset copy needs one")

    pk_cols = [plan.source.c[c] for c in plan.source_pk]
    src_cols = [plan.source.c[c.source] for c in plan.columns]
    # the transform may need columns that aren't copied (e.g. a date_shift key)
    extra = [c for c in plan.source.columns if c.name not in {x.source for x in plan.columns}]

    last_pk, copied, resumed = None, 0, False
    previous = state.resumable(tgt, plan.name) if resume else None
    if previous:
        run_id, copied, last_pk = previous
        resumed = True
        log.info("%s: resuming run %s after key %s (%d rows already copied)", plan.name, run_id, last_pk, copied)
    else:
        run_id = run_id or uuid.uuid4().hex[:12]
        with tgt.begin() as conn:
            conn.execute(text(f'TRUNCATE TABLE "{plan.target.schema}"."{plan.target.name}" CASCADE'))
        state.start(tgt, run_id, plan.name)

    started = time.monotonic()
    insert = plan.target.insert()
    try:
        with src.connect() as sconn:
            while True:
                q = select(*src_cols, *extra).order_by(*pk_cols).limit(batch_size)
                if plan.rule.where:
                    q = q.where(text(plan.rule.where))
                if last_pk is not None:
                    q = q.where(_after(pk_cols, last_pk))
                rows = [dict(r._mapping) for r in sconn.execute(q)]
                if not rows:
                    break

                out = [plan.transform(r) for r in rows]
                last_pk = [rows[-1][c] for c in plan.source_pk]
                copied += len(out)
                with tgt.begin() as tconn:
                    tconn.execute(insert, out)
                    state.checkpoint(tconn, run_id, plan.name, copied, last_pk)
                log.debug("%s: %d rows", plan.name, copied)
    except Exception as e:
        state.finish(tgt, run_id, plan.name, "failed", error=str(e)[:2000])
        raise

    state.finish(tgt, run_id, plan.name, "done")
    elapsed = time.monotonic() - started
    log.info("%s: copied %d rows in %.1fs", plan.name, copied, elapsed)
    return LoadResult(plan.name, copied, elapsed, resumed)
