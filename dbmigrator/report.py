"""Writes reconciliation results as JSON (for machines) and Markdown + HTML (for people)."""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path

from .reconcile import TableReport


def summary(reports: list[TableReport]) -> dict:
    checks = [c for r in reports for c in r.checks]
    return {
        "tables": len(reports),
        "tables_passed": sum(r.passed for r in reports),
        "checks": len(checks),
        "checks_failed": sum(not c.passed for c in checks),
        "passed": all(r.passed for r in reports),
    }


def to_markdown(reports: list[TableReport], meta: dict) -> str:
    s = summary(reports)
    lines = [
        "# Migration reconciliation report",
        "",
        f"- Generated: {meta['generated_at']}",
        f"- Source: `{meta['source']}`",
        f"- Target: `{meta['target']}`",
        f"- Result: **{'PASS' if s['passed'] else 'FAIL'}** "
        f"({s['tables_passed']}/{s['tables']} tables, {s['checks_failed']} failed checks of {s['checks']})",
        "",
        "| Table | Target | Rows (src / tgt) | Checksum | Profile checks | PII leak checks | Result |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        rc = next(c for c in r.checks if c.name == "row_count")
        cs = next((c for c in r.checks if c.name == "checksum"), None)
        prof = [c for c in r.checks if c.name.startswith("profile.")]
        leak = [c for c in r.checks if c.name == "pii_leak"]
        lines.append(
            f"| {r.table} | {r.target_table} | {rc.source:,} / {rc.target:,} | "
            f"{'n/a' if cs is None else ('match' if cs.passed else 'MISMATCH')} | "
            f"{sum(c.passed for c in prof)}/{len(prof)} | "
            f"{sum(c.passed for c in leak)}/{len(leak)} | {'PASS' if r.passed else '**FAIL**'} |"
        )
    failures = [(r.table, c) for r in reports for c in r.checks if not c.passed]
    if failures:
        lines += ["", "## Failed checks", ""]
        for table, c in failures:
            col = f".{c.column}" if c.column else ""
            lines.append(f"- `{table}{col}` **{c.name}**: source={c.source} target={c.target}"
                         + (f" - {c.detail}" if c.detail else ""))
    return "\n".join(lines) + "\n"


def to_html(markdown_text: str, passed: bool) -> str:
    # small hand-rolled renderer, enough for the table and bullet list above
    body, in_table = [], False
    for line in markdown_text.splitlines():
        esc = html.escape(line)
        if line.startswith("# "):
            body.append(f"<h1>{html.escape(line[2:])}</h1>")
        elif line.startswith("## "):
            body.append(f"<h2>{html.escape(line[3:])}</h2>")
        elif line.startswith("|---"):
            continue
        elif line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            tag = "th" if not in_table else "td"
            if not in_table:
                body.append("<table>")
                in_table = True
            row = "".join(f"<{tag}>{_inline(c)}</{tag}>" for c in cells)
            body.append(f"<tr>{row}</tr>")
        else:
            if in_table:
                body.append("</table>")
                in_table = False
            if line.startswith("- "):
                body.append(f"<p class='item'>{_inline(line[2:])}</p>")
            elif esc:
                body.append(f"<p>{_inline(line)}</p>")
    if in_table:
        body.append("</table>")
    colour = "#1a7f37" if passed else "#cf222e"
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Reconciliation report</title>
<style>
 body {{ font-family: -apple-system, Segoe UI, Helvetica, Arial, sans-serif; margin: 2rem; color: #1f2328; }}
 h1 {{ border-bottom: 4px solid {colour}; padding-bottom: .3rem; }}
 table {{ border-collapse: collapse; margin: 1rem 0; }}
 th, td {{ border: 1px solid #d0d7de; padding: .35rem .7rem; font-size: .9rem; text-align: left; }}
 th {{ background: #f6f8fa; }}
 code {{ background: #f6f8fa; padding: 0 .25rem; }}
 .item {{ margin: .2rem 0 .2rem 1rem; font-size: .9rem; }}
</style></head><body>
{chr(10).join(body)}
</body></html>
"""


def _inline(s: str) -> str:
    s = html.escape(s)
    while "**" in s:
        s = s.replace("**", "<strong>", 1).replace("**", "</strong>", 1)
    while "`" in s:
        s = s.replace("`", "<code>", 1).replace("`", "</code>", 1)
    return s


def write(reports: list[TableReport], out_dir: str, source: str, target: str) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc)
    meta = {"generated_at": stamp.isoformat(timespec="seconds"), "source": source, "target": target}
    s = summary(reports)

    base = out / f"reconciliation_{stamp.strftime('%Y%m%dT%H%M%SZ')}"
    md = to_markdown(reports, meta)
    paths = {
        "json": base.with_suffix(".json"),
        "md": base.with_suffix(".md"),
        "html": base.with_suffix(".html"),
    }
    paths["json"].write_text(json.dumps(
        {**meta, "summary": s, "tables": [r.to_dict() for r in reports]}, indent=2, default=str))
    paths["md"].write_text(md)
    paths["html"].write_text(to_html(md, s["passed"]))
    return paths
