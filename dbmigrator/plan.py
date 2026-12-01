"""
Builds the migration plan: for every source table, the target table
definition and the per-column transformation (rename, convert, mask).

The same plan is used by the loader and by reconciliation, so "what the
target should contain" is defined in exactly one place.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy import Column, ForeignKeyConstraint, Index, MetaData, PrimaryKeyConstraint, Table, UniqueConstraint
from sqlalchemy import types as T

from . import converters, masking
from .config import Config, TableRule
from .typemap import map_type


@dataclass
class ColumnPlan:
    source: str
    target: str
    convert: Callable[[Any], Any] | None = None
    mask: Callable[[Any, dict], Any] | None = None
    mask_spec: dict | None = None

    @property
    def is_masked(self) -> bool:
        return self.mask is not None

    @property
    def is_transformed(self) -> bool:
        return self.mask is not None or self.convert is not None


@dataclass
class TablePlan:
    source: Table
    target: Table
    columns: list[ColumnPlan]
    source_pk: list[str]
    target_pk: list[str]
    rule: TableRule
    deferred_fks: list[ForeignKeyConstraint] = field(default_factory=list)
    deferred_indexes: list[tuple[str, list[str], bool]] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.source.name

    def build_index(self, spec: tuple[str, list[str], bool]) -> Index:
        name, cols, unique = spec
        return Index(name, *[self.target.c[c] for c in cols], unique=unique)

    @property
    def masked_columns(self) -> list[ColumnPlan]:
        return [c for c in self.columns if c.is_masked]

    def transform(self, row: dict) -> dict:
        """Source row (keyed by source column name) -> target row (keyed by target name)."""
        out = {}
        for c in self.columns:
            v = row[c.source]
            if c.convert:
                v = c.convert(v)
            if c.mask:
                v = c.mask(v, row)
            out[c.target] = v
        return out


def _target_type(src_col: Column, rule_convert: str | None, mask_spec: dict | None) -> T.TypeEngine:
    typ = map_type(src_col.type)
    if rule_convert:
        _, override = converters.get(rule_convert)
        if override is not None:
            typ = override
    if mask_spec and isinstance(typ, T.String):
        needed = masking.output_length(mask_spec, getattr(typ, "length", None))
        if needed and typ.length and needed > typ.length:
            typ = T.VARCHAR(needed)
        if mask_spec.get("strategy") == "hash" and isinstance(typ, T.CHAR):
            typ = T.VARCHAR(needed)
    return typ


def build_plans(cfg: Config, source_tables: dict[str, Table], order: list[str]) -> list[TablePlan]:
    target_md = MetaData(schema=cfg.target.schema)
    plans: dict[str, TablePlan] = {}

    selected = [t for t in order if cfg.include_all or t in cfg.tables]
    unknown = set(cfg.tables) - set(source_tables)
    if unknown:
        raise ValueError(f"tables in config not found in source schema: {sorted(unknown)}")

    for name in selected:
        src = source_tables[name]
        rule = cfg.rule_for(name)
        unknown_cols = set(rule.columns) - {c.name for c in src.columns}
        if unknown_cols:
            raise ValueError(f"{name}: columns in config not found in source: {sorted(unknown_cols)}")

        col_plans, target_cols = [], []
        for col in src.columns:
            if col.name in rule.exclude_columns:
                continue
            cr = rule.columns.get(col.name)
            tgt_name = (cr.rename if cr and cr.rename else col.name).lower()
            convert = converters.get(cr.convert)[0] if cr and cr.convert else None
            mask_fn = masking.build(cr.mask, cfg.masking_secret) if cr and cr.mask else None
            if cr and cr.mask and col.primary_key:
                raise ValueError(f"{name}.{col.name}: masking a primary key column is not supported")

            col_plans.append(ColumnPlan(col.name, tgt_name, convert, mask_fn, cr.mask if cr else None))
            target_cols.append(Column(
                tgt_name,
                _target_type(col, cr.convert if cr else None, cr.mask if cr else None),
                nullable=col.nullable or bool(cr and cr.mask and cr.mask.get("strategy") == "null"),
                autoincrement=False,  # keys are copied as-is, not generated
            ))

        rename = {c.source: c.target for c in col_plans}
        src_pk = [c.name for c in src.primary_key.columns]
        tgt_pk = [rename[c] for c in src_pk if c in rename]

        target = Table(rule.target_name.lower(), target_md, *target_cols)
        if tgt_pk:
            target.append_constraint(PrimaryKeyConstraint(*tgt_pk, name=f"pk_{target.name}"))

        plans[name] = TablePlan(src, target, col_plans, src_pk, tgt_pk, rule)

    # FKs and secondary indexes are created after the data load
    for name, plan in plans.items():
        rename = {c.source: c.target for c in plan.columns}
        for fk in plan.source.foreign_key_constraints:
            parent = fk.referred_table.name
            if parent not in plans or not all(c.name in rename for c in fk.columns):
                continue
            parent_plan = plans[parent]
            parent_rename = {c.source: c.target for c in parent_plan.columns}
            plan.deferred_fks.append(ForeignKeyConstraint(
                [rename[c.name] for c in fk.columns],
                [f"{parent_plan.target.schema}.{parent_plan.target.name}.{parent_rename[e.column.name]}"
                 for e in fk.elements],
                name=f"fk_{plan.target.name}_{'_'.join(rename[c.name] for c in fk.columns)}"[:63],
            ))
        uniques = [(list(u.columns), True) for u in plan.source.constraints if isinstance(u, UniqueConstraint)]
        for cols, unique in [(list(i.columns), i.unique) for i in plan.source.indexes] + uniques:
            names = [rename.get(c.name) for c in cols]
            if all(names):
                prefix = "ux" if unique else "ix"
                # Index() binds to the table, so it is built later with build_index()
                plan.deferred_indexes.append((f"{prefix}_{plan.target.name}_{'_'.join(names)}"[:63], names, unique))

    return [plans[n] for n in selected]
