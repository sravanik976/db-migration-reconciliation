import re
from datetime import date
from decimal import Decimal

import pytest

from dbmigrator import masking

SECRET = "unit-test-secret-0123456789"


def m(**spec):
    return masking.build(spec, SECRET)


def test_masks_are_deterministic_and_keyed():
    a = m(strategy="hash", length=32)("123-45-6789", {})
    assert a == m(strategy="hash", length=32)("123-45-6789", {})
    assert a != masking.build({"strategy": "hash", "length": 32}, "another-secret-abcdefgh")("123-45-6789", {})
    assert len(a) == 32


def test_none_stays_none():
    for spec in [{"strategy": s} for s in ("hash", "tokenize", "partial", "redact", "fake_name", "generalize")]:
        assert m(**spec)(None, {}) is None


def test_tokenize_preserves_format_and_tail():
    out = m(strategy="tokenize", keep_last=4)("123-45-6789", {})
    assert re.fullmatch(r"\d{3}-\d{2}-6789", out)
    assert out != "123-45-6789"


def test_tokenize_never_returns_the_input():
    # with a 1-digit head, ~1 in 10 values would map to themselves without the retry
    f = m(strategy="tokenize", keep_last=3)
    for n in range(1000, 2000):
        assert f(str(n), {}) != str(n)


def test_tokenize_letters_keep_case():
    out = m(strategy="tokenize")("AB12cd", {})
    assert re.fullmatch(r"[A-Z]{2}\d{2}[a-z]{2}", out)


def test_tokenize_email_is_case_insensitive():
    f = m(strategy="tokenize", format="email", domain="corp.example.com")
    a, b = f("Jane.Doe@Bank.com", {}), f("jane.doe@bank.com", {})
    assert a == b
    assert re.fullmatch(r"u_[0-9a-f]{10}@corp\.example\.com", a)


def test_partial():
    f = m(strategy="partial", keep_last=4)
    assert f("555-867-5309", {}) == "XXX-XXX-5309"
    assert f("12", {}) == "XX"


def test_fake_name_kinds():
    first = m(strategy="fake_name", kind="first")("Brian", {})
    full = m(strategy="fake_name", kind="full")("Brian Smith", {})
    assert first in masking.FIRST_NAMES
    assert len(full.split()) == 2


def test_generalize():
    assert m(strategy="generalize", to="year")(date(1984, 3, 17), {}) == date(1984, 1, 1)
    assert m(strategy="generalize", to="month")(date(1984, 3, 17), {}) == date(1984, 3, 1)
    assert m(strategy="generalize", to="1000")(Decimal("54321.50"), {}) == Decimal("54000")


def test_date_shift_keyed_on_row_preserves_intervals():
    f = m(strategy="date_shift", max_days=30, key_column="id")
    row = {"id": 7}
    d1, d2 = date(2020, 1, 1), date(2020, 3, 1)
    s1, s2 = f(d1, row), f(d2, row)
    assert s1 != d1
    assert abs((s1 - d1).days) <= 30
    assert (s2 - s1) == (d2 - d1)


def test_unknown_strategy_rejected():
    with pytest.raises(masking.MaskingError):
        m(strategy="rot13")


def test_output_length():
    assert masking.output_length({"strategy": "hash", "length": 32}, 11) == 32
    assert masking.output_length({"strategy": "tokenize", "format": "email"}, 10) == 24
    assert masking.output_length({"strategy": "partial"}, 20) == 20
