"""
Source-vs-target reconciliation.

Checks per table:
  row_count     COUNT(*) on both sides
  checksum      both sides streamed in key order and merge-joined; every row
                is hashed after applying the plan's transform to the source
                row, so masked and converted columns are compared exactly
  profile       per-column null count, distinct count, min / max / sum
                computed in SQL on each side (cheap; catches truncation,
                type and rounding problems even when checksum is off)
  pii_leak      samples clear-text values from masked source columns and
                looks for them in the target
"""
from __future__ import annotations

import hashlib
import logging
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Iterator

from sqlalchemy import Table, func, select, text
from sqlalchemy import types as T
from sqlalchemy.engine import Engine

from .config import ReconcileOptions
from .plan import ColumnPlan, TablePlan

log = logging.getLogger(__name__)

# masking strategies that keep one output per distinct input
DISTINCT_PRESERVING = {"hash", "tokenize"}
# masking strategies where a sampled clear value showing up in the target means a leak
LEAK_CHECKABLE = {"hash", "tokenize", "partial", "redact"}


@dataclass
class Check:
    name: str
    passed: bool
    source: Any = None
    target: Any = None
    column: str | None = None
    detail: str | None = None


@dataclass
class TableReport:
    table: str
    target_table: str
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.checks)

    def to_dict(self) -> dict:
        return {"table": self.table, "target_table": self.target_table, "passed": self.passed,
                "checks": [asdict(c) for c in self.checks]}


# --- normalisation ---------------------------------------------------------

def norm(v: Any) -> str | None:
    """Canonical text form so equal values compare equal across drivers and types."""
    if v is None:
        return None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, Decimal, float)):
        d = Decimal(str(v)) if isinstance(v, float) else Decimal(v)
        if d == d.to_integral_value():
            return str(int(d))
        return format(d.normalize(), "f")
    if isinstance(v, datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (date, time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    return str(v)


def row_hash(values: list[Any]) -> bytes:
    h = hashlib.sha256()
    for v in values:
        n = norm(v)
        h.update(b"\x00" if n is None else b"\x01" + n.encode())
        h.update(b"\x1f")
    return h.digest()


# --- checks ----------------------------------------------------------------

def _count(engine: Engine, table: Table, where: str | None = None) -> int:
    q = select(func.count()).select_from(table)
    if where:
        q = q.where(text(where))
    with engine.connect() as c:
        return c.execute(q).scalar_one()


def check_row_count(src: Engine, tgt: Engine, plan: TablePlan) -> Check:
    s, t = _count(src, plan.source, plan.rule.where), _count(tgt, plan.target)
    return Check("row_count", s == t, s, t, detail=None if s == t else f"difference {t - s:+d}")


def _source_rows(engine: Engine, plan: TablePlan, batch: int) -> Iterator[tuple[tuple, list]]:
    pk = [plan.source.c[c] for c in plan.source_pk]
    q = select(plan.source).order_by(*pk)
    if plan.rule.where:
        q = q.where(text(plan.rule.where))
    with engine.connect().execution_options(stream_results=True, yield_per=batch) as c:
        for r in c.execute(q):
            row = dict(r._mapping)
            out = plan.transform(row)
            yield tuple(norm(row[k]) for k in plan.source_pk), [out[cp.target] for cp in plan.columns]


def _target_rows(engine: Engine, plan: TablePlan, batch: int) -> Iterator[tuple[tuple, list]]:
    cols = [plan.target.c[cp.target] for cp in plan.columns]
    pk = [plan.target.c[c] for c in plan.target_pk]
    with engine.connect().execution_options(stream_results=True, yield_per=batch) as c:
        for r in c.execute(select(*cols).order_by(*pk)):
            row = dict(r._mapping)
            yield tuple(norm(row[k]) for k in plan.target_pk), [row[cp.target] for cp in plan.columns]


def _key_lt(a: tuple, b: tuple) -> bool:
    """Compare keys numerically when they are numbers, else as text."""
    def k(x):
        try:
            return (0, Decimal(x), "")
        except Exception:
            return (1, Decimal(0), x)
    return [k(x) for x in a] < [k(x) for x in b]


def check_checksum(src: Engine, tgt: Engine, plan: TablePlan, opts: ReconcileOptions, batch: int) -> Check:
    s_iter, t_iter = _source_rows(src, plan, batch), _target_rows(tgt, plan, batch)
    s, t = next(s_iter, None), next(t_iter, None)
    missing, extra, changed = [], [], []
    s_digest = t_digest = 0
    n_missing = n_extra = n_changed = 0
    limit = opts.max_mismatches_reported

    while s is not None or t is not None:
        if t is None or (s is not None and _key_lt(s[0], t[0])):
            n_missing += 1
            if len(missing) < limit:
                missing.append(list(s[0]))
            s_digest ^= int.from_bytes(row_hash(s[1])[:8], "big")
            s = next(s_iter, None)
        elif s is None or _key_lt(t[0], s[0]):
            n_extra += 1
            if len(extra) < limit:
                extra.append(list(t[0]))
            t_digest ^= int.from_bytes(row_hash(t[1])[:8], "big")
            t = next(t_iter, None)
        else:
            hs, ht = row_hash(s[1]), row_hash(t[1])
            s_digest ^= int.from_bytes(hs[:8], "big")
            t_digest ^= int.from_bytes(ht[:8], "big")
            if hs != ht:
                n_changed += 1
                if len(changed) < limit:
                    diff = [cp.target for cp, a, b in zip(plan.columns, s[1], t[1]) if norm(a) != norm(b)]
                    changed.append({"key": list(s[0]), "columns": diff})
            s, t = next(s_iter, None), next(t_iter, None)

    ok = n_missing == n_extra == n_changed == 0
    detail = None
    if not ok:
        detail = (f"missing in target: {n_missing} {missing}; unexpected in target: {n_extra} {extra}; "
                  f"different: {n_changed} {changed}")
    return Check("checksum", ok, f"{s_digest:016x}", f"{t_digest:016x}", detail=detail)


def _is_numeric(t: T.TypeEngine) -> bool:
    return isinstance(t, (T.Integer, T.Numeric)) and not isinstance(t, T.Boolean)


def _is_ordered(t: T.TypeEngine) -> bool:
    return _is_numeric(t) or isinstance(t, (T.Date, T.DateTime, T.Time))


def _profile(engine: Engine, table: Table, where: str | None, specs: list[tuple[str, list[str]]]) -> dict:
    exprs, labels = [], []
    for col, metrics in specs:
        c = table.c[col]
        for m in metrics:
            label = f"{col}__{m}"
            if m == "nulls":
                exprs.append(func.count().filter(c.is_(None)).label(label))
            elif m == "distinct":
                exprs.append(func.count(c.distinct()).label(label))
            elif m == "min":
                exprs.append(func.min(c).label(label))
            elif m == "max":
                exprs.append(func.max(c).label(label))
            elif m == "sum":
                exprs.append(func.sum(c).label(label))
            labels.append((col, m, label))
    if not exprs:
        return {}
    q = select(*exprs).select_from(table)
    if where:
        q = q.where(text(where))
    with engine.connect() as conn:
        row = conn.execute(q).one()._mapping
    return {(col, m): row[label] for col, m, label in labels}


def _metrics_for(cp: ColumnPlan, src_type: T.TypeEngine) -> list[str]:
    strategy = cp.mask_spec.get("strategy") if cp.mask_spec else None
    if strategy == "null":
        return []
    metrics = ["nulls"]
    if not cp.is_transformed or strategy in DISTINCT_PRESERVING:
        metrics.append("distinct")
    if not cp.is_transformed and _is_ordered(src_type):
        metrics += ["min", "max"]
    if not cp.is_transformed and _is_numeric(src_type):
        metrics.append("sum")
    return metrics


def check_profiles(src: Engine, tgt: Engine, plan: TablePlan) -> list[Check]:
    s_specs, t_specs, pairs = [], [], []
    for cp in plan.columns:
        metrics = _metrics_for(cp, plan.source.c[cp.source].type)
        if metrics:
            s_specs.append((cp.source, metrics))
            t_specs.append((cp.target, metrics))
            pairs.append((cp, metrics))
    s_prof = _profile(src, plan.source, plan.rule.where, s_specs)
    t_prof = _profile(tgt, plan.target, None, t_specs)

    checks = []
    for cp, metrics in pairs:
        for m in metrics:
            a, b = s_prof[(cp.source, m)], t_prof[(cp.target, m)]
            checks.append(Check(f"profile.{m}", norm(a) == norm(b), norm(a), norm(b), column=cp.target))
    return checks


def _leak_hits_sampled(src: Engine, tgt: Engine, sc, tc, target: Table, q, sample: int) -> tuple[int, int]:
    with src.connect() as c:
        values = [r[0] for r in c.execute(q.limit(sample))]
    if not values:
        return 0, 0
    with tgt.connect() as c:
        hits = c.execute(select(func.count()).select_from(target).where(tc.in_(values))).scalar_one()
    return len(values), hits


def _leak_hits_aligned(src: Engine, tgt: Engine, plan: TablePlan, cp: ColumnPlan, batch: int) -> tuple[int, int]:
    """
    Row by row: does the target still hold this row's clear-text source value?
    Exact (no sampling, no false positives from coincidental matches with
    other rows' values), and costs one ordered pass over the key + column.
    """
    min_len = cp.mask_spec.get("keep_last", 4) + 1 if cp.mask_spec.get("strategy") == "partial" else 0
    s_pk = [plan.source.c[c] for c in plan.source_pk]
    t_pk = [plan.target.c[c] for c in plan.target_pk]
    s_q = select(*s_pk, plan.source.c[cp.source]).order_by(*s_pk)
    if plan.rule.where:
        s_q = s_q.where(text(plan.rule.where))
    t_q = select(*t_pk, plan.target.c[cp.target]).order_by(*t_pk)

    checked = hits = 0
    with src.connect().execution_options(stream_results=True, yield_per=batch) as sc, \
            tgt.connect().execution_options(stream_results=True, yield_per=batch) as tc:
        s_it = ((tuple(norm(v) for v in r[:-1]), r[-1]) for r in sc.execute(s_q))
        t_it = ((tuple(norm(v) for v in r[:-1]), r[-1]) for r in tc.execute(t_q))
        a, b = next(s_it, None), next(t_it, None)
        while a is not None and b is not None:
            if _key_lt(a[0], b[0]):
                a = next(s_it, None)
            elif _key_lt(b[0], a[0]):
                b = next(t_it, None)
            else:
                if a[1] is not None and len(str(a[1])) >= min_len:
                    checked += 1
                    hits += norm(a[1]) == norm(b[1])
                a, b = next(s_it, None), next(t_it, None)
    return checked, hits


def check_pii_leak(src: Engine, tgt: Engine, plan: TablePlan, sample: int, batch: int = 5000) -> list[Check]:
    """
    sample > 0: take that many clear-text source values and look for them anywhere in the target.
    sample < 0: every row; fails if a target row still holds its own clear-text source value.
    """
    checks = []
    for cp in plan.masked_columns:
        strategy = cp.mask_spec.get("strategy")
        if strategy not in LEAK_CHECKABLE:
            continue
        sc, tc = plan.source.c[cp.source], plan.target.c[cp.target]
        if sample < 0:
            checked, hits = _leak_hits_aligned(src, tgt, plan, cp, batch)
        else:
            q = select(sc).where(sc.is_not(None)).distinct()
            if strategy == "partial":
                # values no longer than keep_last are fully masked by design; only test longer ones
                q = q.where(func.length(sc) > cp.mask_spec.get("keep_last", 4))
            checked, hits = _leak_hits_sampled(src, tgt, sc, tc, plan.target, q, sample)
        if not checked:
            continue
        checks.append(Check("pii_leak", hits == 0, checked, hits, column=cp.target,
                            detail=None if hits == 0 else f"{hits} clear-text source value(s) found in target"))
    return checks


def reconcile_table(src: Engine, tgt: Engine, plan: TablePlan, opts: ReconcileOptions, batch: int) -> TableReport:
    rep = TableReport(plan.name, f"{plan.target.schema}.{plan.target.name}")
    rep.checks.append(check_row_count(src, tgt, plan))
    if opts.checksum:
        rep.checks.append(check_checksum(src, tgt, plan, opts, batch))
    if opts.profile:
        rep.checks.extend(check_profiles(src, tgt, plan))
    if opts.pii_leak_sample:
        rep.checks.extend(check_pii_leak(src, tgt, plan, opts.pii_leak_sample, batch))
    status = "PASS" if rep.passed else "FAIL"
    log.info("%s: %s (%d checks)", plan.name, status, len(rep.checks))
    return rep
