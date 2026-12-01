"""YAML config loading with ${VAR} / ${VAR:-default} expansion."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


class ConfigError(ValueError):
    pass


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def repl(m):
            name, default = m.group(1), m.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            raise ConfigError(f"environment variable {name} is not set and has no default")
        return _ENV.sub(repl, value)
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    return value


@dataclass
class Endpoint:
    url: str
    schema: str


@dataclass
class ColumnRule:
    rename: str | None = None
    mask: dict | None = None
    convert: str | None = None


@dataclass
class TableRule:
    name: str
    target_name: str
    columns: dict[str, ColumnRule] = field(default_factory=dict)
    exclude_columns: list[str] = field(default_factory=list)
    where: str | None = None  # optional source filter, e.g. to drop purged rows


@dataclass
class ReconcileOptions:
    checksum: bool = True
    profile: bool = True
    pii_leak_sample: int = 200
    max_mismatches_reported: int = 20


@dataclass
class Config:
    source: Endpoint
    target: Endpoint
    batch_size: int
    masking_secret: str
    tables: dict[str, TableRule]          # explicit rules; empty means "all tables, no rules"
    include_all: bool
    reconcile: ReconcileOptions
    report_dir: str

    def rule_for(self, table: str) -> TableRule:
        return self.tables.get(table) or TableRule(name=table, target_name=table)


def load(path: str | Path) -> Config:
    raw = yaml.safe_load(Path(path).read_text())
    raw = expand_env(raw)

    try:
        source = Endpoint(raw["source"]["url"], raw["source"].get("schema", "public"))
        target = Endpoint(raw["target"]["url"], raw["target"].get("schema", "public"))
    except KeyError as e:
        raise ConfigError(f"missing required key: {e}") from None

    opts = raw.get("options", {}) or {}
    secret_env = opts.get("masking_secret_env", "MASKING_SECRET")
    secret = os.getenv(secret_env, "")

    tables: dict[str, TableRule] = {}
    for name, spec in (raw.get("tables") or {}).items():
        spec = spec or {}
        cols = {}
        for col, cspec in (spec.get("columns") or {}).items():
            unknown = set(cspec or {}) - {"rename", "mask", "convert"}
            if unknown:
                raise ConfigError(f"{name}.{col}: unknown keys {sorted(unknown)}")
            cols[col] = ColumnRule(**(cspec or {}))
        tables[name] = TableRule(
            name=name,
            target_name=spec.get("rename", name),
            columns=cols,
            exclude_columns=spec.get("exclude_columns", []),
            where=spec.get("where"),
        )

    needs_secret = any(c.mask for t in tables.values() for c in t.columns.values())
    if needs_secret and len(secret) < 16:
        raise ConfigError(
            f"masking rules are configured but {secret_env} is missing or shorter than 16 characters"
        )

    rec = raw.get("reconciliation", {}) or {}
    return Config(
        source=source,
        target=target,
        batch_size=int(opts.get("batch_size", 5000)),
        masking_secret=secret,
        tables=tables,
        include_all=bool(opts.get("include_all_tables", True)),
        reconcile=ReconcileOptions(**rec),
        report_dir=opts.get("report_dir", "reports"),
    )
