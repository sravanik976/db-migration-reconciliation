"""
dbmig: schema + data migration with PII masking and reconciliation.

    dbmig -c config/migration.yaml inspect
    dbmig -c config/migration.yaml plan            # print target DDL, change nothing
    dbmig -c config/migration.yaml migrate-schema
    dbmig -c config/migration.yaml migrate-data [--tables customers accounts] [--resume]
    dbmig -c config/migration.yaml reconcile
    dbmig -c config/migration.yaml run             # all of the above, fails on any problem
"""
from __future__ import annotations

import logging
import sys
import uuid

import click
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from . import __version__, config as config_mod, introspect, loader, pii, reconcile, report, schema, state
from .plan import build_plans


class Ctx:
    def __init__(self, path: str):
        self.cfg = config_mod.load(path)
        self.src = create_engine(self.cfg.source.url, pool_pre_ping=True)
        self.tgt = create_engine(self.cfg.target.url, pool_pre_ping=True)
        self._plans = None
        self._tables = None

    @property
    def source_tables(self):
        if self._tables is None:
            md = introspect.reflect(self.src, self.cfg.source.schema)
            self._tables = introspect.source_tables(md, self.cfg.source.schema)
        return self._tables

    def plans(self, only: tuple[str, ...] = ()):
        if self._plans is None:
            order = introspect.load_order(self.source_tables)
            self._plans = build_plans(self.cfg, self.source_tables, order)
        if only:
            missing = set(only) - {p.name for p in self._plans}
            if missing:
                raise click.UsageError(f"unknown table(s): {', '.join(sorted(missing))}")
            return [p for p in self._plans if p.name in only]
        return self._plans


def _safe_url(url: str) -> str:
    return make_url(url).render_as_string(hide_password=True)


@click.group()
@click.option("-c", "--config", "config_path", default="config/migration.yaml", show_default=True,
              type=click.Path(exists=True, dir_okay=False))
@click.option("-v", "--verbose", is_flag=True)
@click.version_option(__version__)
@click.pass_context
def main(ctx, config_path, verbose):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-5s %(name)s - %(message)s", datefmt="%H:%M:%S")
    try:
        ctx.obj = Ctx(config_path)
    except config_mod.ConfigError as e:
        raise click.ClickException(str(e))


@main.command()
@click.pass_obj
def inspect(obj: Ctx):
    """Source tables, row counts, load order and PII scan."""
    plans = obj.plans()
    click.echo(f"source: {_safe_url(obj.cfg.source.url)}  schema={obj.cfg.source.schema}\n")
    click.echo(f"{'#':>2}  {'table':<16}{'rows':>10}  {'pk':<12}{'-> target':<24}masked")
    for i, p in enumerate(plans, 1):
        n = introspect.row_count(obj.src, p.source, p.rule.where)
        masked = ", ".join(c.source for c in p.masked_columns) or "-"
        click.echo(f"{i:>2}  {p.name:<16}{n:>10,}  {','.join(p.source_pk):<12}"
                   f"{p.target.schema + '.' + p.target.name:<24}{masked}")

    findings = pii.scan(obj.cfg, {p.name: p.source for p in plans})
    unprotected = [f for f in findings if not f["protected"]]
    click.echo(f"\nPII scan: {len(findings)} column(s) look like PII, {len(unprotected)} without a masking rule")
    for f in findings:
        mark = "ok  " if f["protected"] else "WARN"
        name = f"{f['table']}.{f['column']}"
        click.echo(f"  {mark} {name:<28} {f['looks_like']:<24} {f['how'] or 'NOT MASKED'}")
    if unprotected:
        sys.exit(2)


@main.command()
@click.pass_obj
def plan(obj: Ctx):
    """Print the target DDL without running it."""
    for stmt in schema.table_ddl(obj.plans(), obj.tgt.dialect):
        click.echo(stmt + "\n")


@main.command("migrate-schema")
@click.option("--recreate", is_flag=True, help="drop and recreate target tables")
@click.pass_obj
def migrate_schema(obj: Ctx, recreate):
    """Create target tables (constraints and indexes are added after the data load)."""
    schema.create_tables(obj.tgt, obj.plans(), obj.cfg.target.schema, recreate=recreate)


@main.command("migrate-data")
@click.option("--tables", multiple=True, help="limit to these source tables (repeatable)")
@click.option("--resume", is_flag=True, help="continue unfinished tables from their last checkpoint")
@click.option("--skip-constraints", is_flag=True)
@click.pass_obj
def migrate_data(obj: Ctx, tables, resume, skip_constraints):
    """Copy data with masking applied, then add foreign keys and indexes."""
    state.ensure(obj.tgt)
    run_id = uuid.uuid4().hex[:12]
    total = 0
    for p in obj.plans(tables):
        r = loader.copy_table(obj.src, obj.tgt, p, obj.cfg.batch_size, run_id=run_id, resume=resume)
        total += r.rows
        click.echo(f"  {p.name:<16}{r.rows:>10,} rows  {r.seconds:6.1f}s  {r.rows_per_second:>10,.0f} rows/s"
                   + ("  (resumed)" if r.resumed else ""))
    if not skip_constraints:
        schema.create_constraints(obj.tgt, obj.plans())
    click.echo(f"copied {total:,} rows (run {run_id})")


@main.command("reconcile")
@click.option("--tables", multiple=True)
@click.option("--out", "out_dir", default=None, help="report folder (default from config)")
@click.pass_obj
def reconcile_cmd(obj: Ctx, tables, out_dir):
    """Compare source and target; exit code 1 if any check fails."""
    _reconcile(obj, tables, out_dir)


def _reconcile(obj: Ctx, tables=(), out_dir=None) -> bool:
    reports = [reconcile.reconcile_table(obj.src, obj.tgt, p, obj.cfg.reconcile, obj.cfg.batch_size)
               for p in obj.plans(tables)]
    paths = report.write(reports, out_dir or obj.cfg.report_dir,
                         _safe_url(obj.cfg.source.url), _safe_url(obj.cfg.target.url))
    s = report.summary(reports)
    click.echo(paths["md"].read_text())
    click.echo(f"reports: {paths['html']}  {paths['json']}")
    if not s["passed"]:
        click.echo(f"FAILED: {s['checks_failed']} check(s)", err=True)
        sys.exit(1)
    return True


@main.command()
@click.option("--recreate", is_flag=True)
@click.pass_context
def run(ctx, recreate):
    """migrate-schema + migrate-data + reconcile."""
    ctx.invoke(migrate_schema, recreate=recreate)
    ctx.invoke(migrate_data)
    _reconcile(ctx.obj)


if __name__ == "__main__":
    main()
