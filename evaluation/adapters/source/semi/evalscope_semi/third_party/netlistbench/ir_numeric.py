#!/usr/bin/env python3

from __future__ import annotations

from decimal import Decimal, InvalidOperation


SUFFIX_SCALE = {
    "f": Decimal("1e-15"),
    "p": Decimal("1e-12"),
    "n": Decimal("1e-9"),
    "u": Decimal("1e-6"),
    "m": Decimal("1e-3"),
    "k": Decimal("1e3"),
    "meg": Decimal("1e6"),
    "g": Decimal("1e9"),
}


def parse_numeric_literal(text: str) -> Decimal | None:
    normalized = text.strip().lower()
    if not normalized:
        return None

    for suffix in ("meg", "f", "p", "n", "u", "m", "k", "g"):
        if normalized.endswith(suffix):
            raw = normalized[:-len(suffix)]
            if not raw:
                return None
            try:
                return Decimal(raw) * SUFFIX_SCALE[suffix]
            except InvalidOperation:
                return None

    try:
        return Decimal(normalized)
    except InvalidOperation:
        return None


def normalize_scalar(value: str) -> dict:
    numeric = parse_numeric_literal(value)
    result = {"raw": value.strip().lower()}
    if numeric is not None:
        result["numeric"] = str(numeric.normalize())
    return result
