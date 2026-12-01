from datetime import date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import Column, ForeignKey, MetaData, Numeric, Table
from sqlalchemy import types as T
from sqlalchemy.dialects import oracle as ORA

from dbmigrator import config as cfgmod
from dbmigrator import converters, pii
from dbmigrator.introspect import load_order
from dbmigrator.reconcile import norm, row_hash
from dbmigrator.typemap import map_type


@pytest.mark.parametrize("src, expected", [
    (ORA.NUMBER(4, 0), T.SmallInteger),
    (ORA.NUMBER(9), T.Integer),
    (ORA.NUMBER(15, 0), T.BigInteger),
    (ORA.NUMBER(25, 0), T.Numeric),
    (ORA.NUMBER(14, 2), T.Numeric),
    (ORA.VARCHAR2(30), T.VARCHAR),
    (ORA.DATE(), T.TIMESTAMP),
    (ORA.CLOB(), T.Text),
    (ORA.BINARY_DOUBLE(), T.Float),
    (T.NUMERIC(10, 0), T.BigInteger),
    (T.CHAR(1), T.CHAR),
])
def test_type_mapping(src, expected):
    assert isinstance(map_type(src), expected)


def test_oracle_number_keeps_precision_and_scale():
    t = map_type(ORA.NUMBER(14, 2))
    assert (t.precision, t.scale) == (14, 2)


def test_load_order_parents_first_and_ignores_self_reference():
    md = MetaData()
    a = Table("a", md, Column("id", Numeric(5), primary_key=True))
    b = Table("b", md, Column("id", Numeric(5), primary_key=True), Column("a_id", ForeignKey("a.id")),
              Column("parent_id", ForeignKey("b.id")))
    c = Table("c", md, Column("id", Numeric(5), primary_key=True), Column("b_id", ForeignKey("b.id")))
    order = load_order({"c": c, "b": b, "a": a})
    assert order.index("a") < order.index("b") < order.index("c")


def test_yn_to_bool():
    assert converters.yn_to_bool("Y") is True
    assert converters.yn_to_bool("n ") is False
    assert converters.yn_to_bool(None) is None
    with pytest.raises(converters.ConversionError):
        converters.yn_to_bool("maybe")


def test_norm_makes_equivalent_values_equal():
    assert norm(Decimal("1000001")) == norm(1000001) == "1000001"
    assert norm(Decimal("10.50")) == norm(Decimal("10.5")) == "10.5"
    assert norm(True) == "true"
    assert norm(date(2024, 1, 2)) == "2024-01-02"
    assert norm(datetime(2024, 1, 2, 3, 4, 5)) == "2024-01-02 03:04:05"
    assert row_hash([None, "a"]) != row_hash(["", "a"])


def test_pii_classifier():
    assert pii.classify("ssn") == "ssn / national id"
    assert pii.classify("cust_email_addr") == "email"
    assert pii.classify("first_nm") == "person name"
    assert pii.classify("acct_no") == "account / card number"
    assert pii.classify("branch_nm") is None
    assert pii.classify("amount") is None


def test_config_env_expansion_and_secret_check(tmp_path, monkeypatch):
    p = tmp_path / "c.yaml"
    p.write_text("""
source: {url: "${SRC:-postgresql://a@b/c}", schema: s}
target: {url: "${TGT}", schema: t}
tables:
  people:
    columns:
      ssn: {mask: {strategy: hash}}
""")
    monkeypatch.setenv("TGT", "postgresql://x@y/z")
    monkeypatch.delenv("MASKING_SECRET", raising=False)
    with pytest.raises(cfgmod.ConfigError, match="MASKING_SECRET"):
        cfgmod.load(p)

    monkeypatch.setenv("MASKING_SECRET", "s" * 20)
    c = cfgmod.load(p)
    assert c.source.url == "postgresql://a@b/c"
    assert c.target.url == "postgresql://x@y/z"
    assert c.tables["people"].columns["ssn"].mask == {"strategy": "hash"}


def test_config_rejects_unknown_column_keys(tmp_path, monkeypatch):
    p = tmp_path / "c.yaml"
    p.write_text("""
source: {url: "postgresql://a@b/c"}
target: {url: "postgresql://a@b/d"}
tables:
  people:
    columns:
      ssn: {masking: hash}
""")
    with pytest.raises(cfgmod.ConfigError, match="unknown keys"):
        cfgmod.load(p)
