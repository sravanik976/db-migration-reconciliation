"""
Flags columns that look like PII by name, so a table can't be migrated
with an SSN column in clear text just because nobody wrote a rule for it.
"""
from __future__ import annotations

import re

from .config import Config

PATTERNS = {
    "ssn / national id": r"(^|_)(ssn|sin|nin|tax_?id|national_?id)($|_)",
    "email": r"e_?mail",
    "phone": r"(phone|mobile|cell|fax)",
    "date of birth": r"(^|_)(dob|birth)",
    "person name": r"(^|_)(first|last|full|middle|maiden)_?(nm|name)($|_)",
    "street address": r"(^|_)(addr|address|street)",
    "account / card number": r"(^|_)(acct|account|card|iban|routing)_?(no|num|number|nbr)($|_)",
    "passport / licence": r"(passport|licen[cs]e|dl_?no)",
}
_compiled = {k: re.compile(v, re.I) for k, v in PATTERNS.items()}


def classify(column: str) -> str | None:
    for label, rx in _compiled.items():
        if rx.search(column):
            return label
    return None


def scan(cfg: Config, tables: dict) -> list[dict]:
    """Every PII-looking column, with whether a masking rule covers it."""
    findings = []
    for tname, table in tables.items():
        rule = cfg.rule_for(tname)
        for col in table.columns:
            label = classify(col.name)
            if not label:
                continue
            cr = rule.columns.get(col.name)
            excluded = col.name in rule.exclude_columns
            findings.append({
                "table": tname,
                "column": col.name,
                "looks_like": label,
                "protected": excluded or bool(cr and cr.mask),
                "how": "excluded" if excluded else (cr.mask["strategy"] if cr and cr.mask else None),
            })
    return findings
