"""
PII masking strategies.

Every strategy is deterministic for a given secret: the same input always
produces the same output. That keeps joins and uniqueness working on masked
data, and it lets the reconciliation step recompute the expected masked
value from the source and compare it exactly.

All keyed strategies use HMAC-SHA256 with the project secret, so the output
can't be reversed or rebuilt with a dictionary attack without the key.
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import date, datetime, timedelta
from typing import Any, Callable

FIRST_NAMES = [
    "James", "Mary", "Robert", "Patricia", "John", "Jennifer", "Michael", "Linda", "David", "Elizabeth",
    "William", "Barbara", "Richard", "Susan", "Joseph", "Jessica", "Thomas", "Sarah", "Charles", "Karen",
    "Daniel", "Lisa", "Matthew", "Nancy", "Anthony", "Betty", "Mark", "Sandra", "Steven", "Ashley",
    "Priya", "Wei", "Carlos", "Fatima", "Hiroshi", "Aisha", "Mateo", "Olga", "Ravi", "Ngozi",
]
LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis", "Rodriguez", "Martinez",
    "Hernandez", "Lopez", "Gonzalez", "Wilson", "Anderson", "Thomas", "Taylor", "Moore", "Jackson", "Martin",
    "Lee", "Perez", "Thompson", "White", "Harris", "Sanchez", "Clark", "Ramirez", "Lewis", "Robinson",
    "Patel", "Nguyen", "Kim", "Chen", "Singh", "Okafor", "Kowalski", "Rossi", "Tanaka", "Haddad",
]

MaskFn = Callable[[Any, dict], Any]


class MaskingError(ValueError):
    pass


def _digest(secret: str, purpose: str, value: Any) -> bytes:
    msg = f"{purpose}\x1f{value}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).digest()


def _digits(secret: str, purpose: str, value: Any, n: int) -> str:
    out, counter = "", 0
    while len(out) < n:
        out += "".join(str(b % 10) for b in _digest(secret, f"{purpose}:{counter}", value))
        counter += 1
    return out[:n]


def hash_mask(secret: str, length: int = 64, **_) -> MaskFn:
    if not 8 <= length <= 64:
        raise MaskingError("hash length must be between 8 and 64")

    def fn(value, row):
        if value is None:
            return None
        return _digest(secret, "hash", value).hex()[:length]
    return fn


def tokenize(secret: str, format: str = "preserve", keep_last: int = 0, domain: str = "example.com", **_) -> MaskFn:
    """
    format=preserve: digits -> pseudo-random digits, letters -> pseudo-random
                     letters, punctuation kept ("123-45-6789" -> "804-19-6789"
                     with keep_last=4). Length and shape are unchanged.
    format=email:    "jane.doe@corp.com" -> "u_3f9a1c07be@example.com"
    """
    if format not in ("preserve", "email"):
        raise MaskingError(f"unknown tokenize format {format!r}")

    def fn(value, row):
        if value is None:
            return None
        s = str(value)
        if format == "email":
            return f"u_{_digest(secret, 'email', s.lower()).hex()[:10]}@{domain}"

        head, tail = (s[:-keep_last], s[-keep_last:]) if keep_last and len(s) > keep_last else (s, "")
        if not any(ch.isalnum() for ch in head):
            return s
        # A short head can map onto itself by chance (1 in 10^5 for an SSN),
        # which would leave the real value in the target. Re-derive until it differs.
        for attempt in range(16):
            out = _shape(head, f"tok{attempt}", s)
            if out != head:
                return out + tail
        raise MaskingError("could not tokenize value to something different from the input")

    def _shape(head: str, purpose: str, s: str) -> str:
        stream = _digest(secret, purpose, s)
        digits = _digits(secret, purpose, s, len(head))
        out = []
        for i, ch in enumerate(head):
            if ch.isdigit():
                out.append(digits[i])
            elif ch.isalpha():
                base = "A" if ch.isupper() else "a"
                out.append(chr(ord(base) + stream[i % len(stream)] % 26))
            else:
                out.append(ch)
        return "".join(out)
    return fn


def partial(secret: str, keep_last: int = 4, char: str = "X", **_) -> MaskFn:
    def fn(value, row):
        if value is None:
            return None
        s = str(value)
        if len(s) <= keep_last:
            return char * len(s)
        return "".join(c if not c.isalnum() else char for c in s[:-keep_last]) + s[-keep_last:]
    return fn


def redact(secret: str, value: str = "REDACTED", **_) -> MaskFn:
    replacement = value

    def fn(v, row):
        return None if v is None else replacement
    return fn


def nullify(secret: str, **_) -> MaskFn:
    return lambda value, row: None


def fake_name(secret: str, kind: str = "full", **_) -> MaskFn:
    if kind not in ("first", "last", "full"):
        raise MaskingError(f"fake_name kind must be first, last or full, got {kind!r}")

    def pick(names, purpose, value):
        return names[int.from_bytes(_digest(secret, purpose, value)[:4], "big") % len(names)]

    def fn(value, row):
        if value is None:
            return None
        if kind == "first":
            return pick(FIRST_NAMES, "first", value)
        if kind == "last":
            return pick(LAST_NAMES, "last", value)
        return f"{pick(FIRST_NAMES, 'first', value)} {pick(LAST_NAMES, 'last', value)}"
    return fn


def generalize(secret: str, to: str = "year", **_) -> MaskFn:
    """Reduce precision: dates to the first of the year or month; numbers rounded down to a bucket."""
    def fn(value, row):
        if value is None:
            return None
        if isinstance(value, (date, datetime)):
            d = value.date() if isinstance(value, datetime) else value
            if to == "year":
                return date(d.year, 1, 1)
            if to == "month":
                return date(d.year, d.month, 1)
            raise MaskingError(f"cannot generalize a date to {to!r}")
        if isinstance(value, (int, float)) or hasattr(value, "quantize"):
            bucket = int(to)
            return type(value)((int(value) // bucket) * bucket)
        raise MaskingError(f"generalize does not support {type(value).__name__}")
    return fn


def date_shift(secret: str, max_days: int = 180, key_column: str | None = None, **_) -> MaskFn:
    """
    Shift each date by a pseudo-random number of days (non-zero, within
    +/- max_days). Keyed on another column (usually the PK) when given, so
    all dates of one entity move by the same amount and intervals between
    them are preserved.
    """
    def fn(value, row):
        if value is None:
            return None
        key = row.get(key_column) if key_column else value
        n = int.from_bytes(_digest(secret, "shift", key)[:4], "big") % (2 * max_days) - max_days
        n = n if n != 0 else max_days
        return value + timedelta(days=n)
    return fn


STRATEGIES: dict[str, Callable[..., MaskFn]] = {
    "hash": hash_mask,
    "tokenize": tokenize,
    "partial": partial,
    "redact": redact,
    "null": nullify,
    "fake_name": fake_name,
    "generalize": generalize,
    "date_shift": date_shift,
}


def build(spec: dict, secret: str) -> MaskFn:
    spec = dict(spec)
    name = spec.pop("strategy", None)
    if name not in STRATEGIES:
        raise MaskingError(f"unknown masking strategy {name!r}; choose from {sorted(STRATEGIES)}")
    return STRATEGIES[name](secret, **spec)


def output_length(spec: dict, source_length: int | None) -> int | None:
    """Column length the masked value needs in the target, if it differs from the source."""
    s = spec.get("strategy")
    if s == "hash":
        return spec.get("length", 64)
    if s == "tokenize" and spec.get("format") == "email":
        return max(source_length or 0, 13 + len(spec.get("domain", "example.com")))
    if s == "redact":
        return max(source_length or 0, len(spec.get("value", "REDACTED")))
    if s == "fake_name":
        return max(source_length or 0, 40)
    return source_length
