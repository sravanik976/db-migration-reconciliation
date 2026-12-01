"""
Maps reflected source column types to target types.

The target is PostgreSQL. Sources can be PostgreSQL or Oracle; anything
else falls back to the SQLAlchemy generic type of the reflected column.
"""
from __future__ import annotations

from sqlalchemy import types as T
from sqlalchemy.dialects import oracle as ORA
from sqlalchemy.dialects import postgresql as PG


def _integer_for_precision(precision: int | None) -> T.TypeEngine | None:
    """NUMBER(p,0) / NUMERIC(p,0): pick the smallest integer type that fits."""
    if precision is None:
        return None
    if precision <= 4:
        return T.SmallInteger()
    if precision <= 9:
        return T.Integer()
    if precision <= 18:
        return T.BigInteger()
    return None  # wider than bigint: keep numeric


def map_type(src: T.TypeEngine) -> T.TypeEngine:
    # Oracle first: several Oracle types subclass the generic ones
    if isinstance(src, ORA.NUMBER) or (isinstance(src, T.Numeric) and not isinstance(src, T.Float)):
        precision = getattr(src, "precision", None)
        scale = getattr(src, "scale", None)
        if scale in (0, None) and precision is not None:
            as_int = _integer_for_precision(precision)
            if as_int is not None:
                return as_int
        if precision is None:
            return T.Numeric()  # Oracle bare NUMBER: arbitrary precision
        return T.Numeric(precision, scale or 0)

    if isinstance(src, T.Integer):
        if isinstance(src, T.BigInteger):
            return T.BigInteger()
        if isinstance(src, T.SmallInteger):
            return T.SmallInteger()
        return T.Integer()

    if isinstance(src, (ORA.BINARY_DOUBLE, ORA.BINARY_FLOAT, T.Float)):
        return PG.DOUBLE_PRECISION()

    # Oracle DATE carries a time component
    if isinstance(src, ORA.DATE):
        return T.TIMESTAMP()
    if isinstance(src, ORA.TIMESTAMP) and getattr(src, "timezone", False):
        return T.TIMESTAMP(timezone=True)

    if isinstance(src, (ORA.NCLOB, T.CLOB)) or type(src).__name__ in ("CLOB", "NCLOB", "LONG"):
        return T.Text()
    if isinstance(src, (ORA.RAW, ORA.BLOB, T.LargeBinary)) or type(src).__name__ in ("BLOB", "RAW", "LONG RAW"):
        return PG.BYTEA()

    if isinstance(src, (ORA.VARCHAR2, ORA.NVARCHAR2, T.NVARCHAR)):
        return T.VARCHAR(src.length)
    if isinstance(src, (T.CHAR, T.NCHAR)):
        return T.CHAR(src.length)
    if isinstance(src, T.String):
        return T.VARCHAR(src.length) if src.length else T.Text()

    if isinstance(src, T.Boolean):
        return T.Boolean()
    if isinstance(src, T.DateTime):
        return T.TIMESTAMP(timezone=bool(getattr(src, "timezone", False)))
    if isinstance(src, T.Date):
        return T.Date()
    if isinstance(src, T.Time):
        return T.Time()
    if isinstance(src, T.Interval):
        return T.Interval()
    if isinstance(src, T.JSON):
        return PG.JSONB()
    if isinstance(src, T.Uuid) or type(src).__name__ == "UUID":
        return PG.UUID()

    # PostgreSQL-specific types the target understands as-is
    if src.__class__.__module__.startswith("sqlalchemy.dialects.postgresql"):
        return src

    return src.as_generic()
