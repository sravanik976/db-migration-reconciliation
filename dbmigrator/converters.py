"""Value conversions applied while copying (independent of masking)."""
from __future__ import annotations

from typing import Any, Callable

from sqlalchemy import types as T


class ConversionError(ValueError):
    pass


def yn_to_bool(v: Any) -> bool | None:
    if v is None:
        return None
    s = str(v).strip().upper()
    if s in ("Y", "YES", "T", "TRUE", "1"):
        return True
    if s in ("N", "NO", "F", "FALSE", "0"):
        return False
    raise ConversionError(f"cannot convert {v!r} to boolean")


def trim(v: Any) -> Any:
    return v.strip() if isinstance(v, str) else v


def upper(v: Any) -> Any:
    return v.upper() if isinstance(v, str) else v


def empty_to_null(v: Any) -> Any:
    return None if isinstance(v, str) and v.strip() == "" else v


CONVERTERS: dict[str, tuple[Callable[[Any], Any], T.TypeEngine | None]] = {
    # name: (function, target type override or None to keep the mapped type)
    "yn_to_bool": (yn_to_bool, T.Boolean()),
    "trim": (trim, None),
    "upper": (upper, None),
    "empty_to_null": (empty_to_null, None),
}


def get(name: str):
    if name not in CONVERTERS:
        raise ConversionError(f"unknown converter {name!r}; choose from {sorted(CONVERTERS)}")
    return CONVERTERS[name]
