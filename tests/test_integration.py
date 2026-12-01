import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine, text

from dbmigrator.cli import main

CONFIG = str(Path(__file__).resolve().parent.parent / "config" / "migration.yaml")


def dbmig(*args, expect=0):
    result = CliRunner().invoke(main, ["-c", CONFIG, *args], catch_exceptions=False)
    assert result.exit_code == expect, result.output
    return result.output


def latest_report(folder: Path) -> dict:
    return json.loads(sorted(folder.glob("*.json"))[-1].read_text())


def failed(report: dict) -> set[tuple[str, str, str | None]]:
    return {(t["table"], c["name"], c["column"]) for t in report["tables"] for c in t["checks"] if not c["passed"]}


@pytest.fixture
def migrated(env, tmp_path):
    dbmig("run", "--recreate")
    return env


def test_inspect_reports_all_pii_masked(env):
    out = dbmig("inspect")
    assert "0 without a masking rule" in out


def test_full_run_reconciles_clean(migrated, tmp_path):
    out = dbmig("reconcile", "--out", str(tmp_path))
    assert "**PASS**" in out
    rep = latest_report(tmp_path)
    assert rep["summary"]["passed"] and rep["summary"]["tables"] == 5


def test_target_has_no_clear_text_pii(migrated):
    src, tgt = create_engine(migrated["source"]), create_engine(migrated["target"])
    with src.connect() as s, tgt.connect() as t:
        src_ssn = {r[0] for r in s.execute(text("select ssn from crm.customers where ssn is not null"))}
        src_email = {r[0] for r in s.execute(text("select email from crm.customers where email is not null"))}
        tgt_email = {r[0] for r in t.execute(text("select email from core.customers where email is not null"))}
        is_active = t.execute(text("select distinct is_active from core.customers")).scalars().all()
        tgt_rows = t.execute(text("select customer_id, ssn from core.customers where ssn is not null")).all()
        src_rows = dict(s.execute(text("select cust_id, ssn from crm.customers where ssn is not null")).all())
    assert not (src_email & tgt_email)
    assert all(e.endswith("@example.com") for e in tgt_email)
    assert all(ssn != src_rows[cid] and ssn[-4:] == src_rows[cid][-4:] for cid, ssn in tgt_rows)
    assert len(src_ssn) > 0
    assert set(is_active) <= {True, False}


def test_rerun_is_idempotent(migrated, tmp_path):
    dbmig("migrate-data")
    dbmig("reconcile", "--out", str(tmp_path))


def test_reconcile_detects_changed_missing_and_leaked_rows(migrated, tmp_path):
    tgt = create_engine(migrated["target"])
    src = create_engine(migrated["source"])
    with src.connect() as s:
        cid, clear_ssn = s.execute(text(
            "select cust_id, ssn from crm.customers where ssn is not null order by cust_id limit 1")).one()
    with tgt.begin() as t:
        t.execute(text("update core.transactions set amount = amount + 0.01 "
                       "where transaction_id = (select min(transaction_id) from core.transactions)"))
        t.execute(text("delete from core.transactions "
                       "where transaction_id = (select max(transaction_id) from core.transactions)"))
        t.execute(text("update core.customers set ssn = :s where customer_id = :c"), {"s": clear_ssn, "c": cid})

    dbmig("reconcile", "--out", str(tmp_path), expect=1)
    f = failed(latest_report(tmp_path))
    assert ("transactions", "row_count", None) in f
    assert ("transactions", "checksum", None) in f
    assert ("transactions", "profile.sum", "amount") in f
    assert ("customers", "pii_leak", "ssn") in f
    assert ("customers", "checksum", None) in f
    assert not any(t == "accounts" for t, _, _ in f)


def test_interrupted_load_resumes_from_checkpoint(migrated, tmp_path, monkeypatch):
    from dbmigrator import plan as plan_mod

    monkeypatch.setenv("DBMIG_BATCH_SIZE", "500")
    original = plan_mod.TablePlan.transform
    calls = {"n": 0}

    def flaky(self, row):
        if self.name == "transactions":
            calls["n"] += 1
            if calls["n"] == 2300:
                raise ConnectionError("simulated network drop")
        return original(self, row)

    monkeypatch.setattr(plan_mod.TablePlan, "transform", flaky)
    result = CliRunner().invoke(main, ["-c", CONFIG, "migrate-data", "--tables", "transactions"])
    assert result.exit_code != 0

    tgt = create_engine(migrated["target"])
    with tgt.connect() as t:
        copied = t.execute(text("select count(*) from core.transactions")).scalar()
        status = t.execute(text("select status from _dbmig.table_runs where table_name = 'transactions' "
                                "order by started_at desc limit 1")).scalar()
    assert status == "failed"
    assert copied == 2000  # four committed batches of 500; the fifth rolled back

    monkeypatch.setattr(plan_mod.TablePlan, "transform", original)
    out = dbmig("migrate-data", "--tables", "transactions", "--resume")
    assert "(resumed)" in out
    dbmig("reconcile", "--out", str(tmp_path))
