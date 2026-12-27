"""Frozen, bounded requirements for the approved CSI 500 valuation dataset."""

from __future__ import annotations

from datetime import date

from packages.contracts.market_scopes import INDEX_VALUATION

from .index_history import _date, _requirement_hash


INDEX_VALUATION_REQUIREMENT_SCHEMA = "index-valuation-requirement.v1"
INDEX_VALUATION_SYMBOL, = INDEX_VALUATION
INDEX_VALUATION_FIELDS = frozenset({"pe", "pe_ttm", "pb"})


def build_index_valuation_requirement(
    symbols: object, start_date: object, end_date: object, fields: object,
) -> dict[str, object]:
    """Build one immutable, five-calendar-year CSI 500 valuation requirement."""
    if (not isinstance(symbols, list) or len(symbols) != 1
            or not isinstance(symbols[0], str)
            or symbols[0].strip().upper() != INDEX_VALUATION_SYMBOL):
        raise ValueError(f"symbols must contain only {INDEX_VALUATION_SYMBOL}")
    if (not isinstance(fields, list) or not 1 <= len(fields) <= len(INDEX_VALUATION_FIELDS)
            or any(not isinstance(field, str) for field in fields)):
        raise ValueError("fields must contain one or more supported valuation fields")
    normalized_fields = sorted(field.strip().lower() for field in fields)
    if len(set(normalized_fields)) != len(normalized_fields) or not set(normalized_fields) <= INDEX_VALUATION_FIELDS:
        raise ValueError("fields must contain only unique PE, PE TTM or PB fields")
    first, last = _date(start_date, "start_date"), _date(end_date, "end_date")
    if first > last:
        raise ValueError("start_date must not be after end_date")
    try:
        earliest = last.replace(year=last.year - 5)
    except ValueError:
        # A Feb 29 endpoint has a Feb 28 five-year lower-bound anniversary.
        earliest = last.replace(year=last.year - 5, day=28)
    if first < earliest:
        raise ValueError("index valuation range must not exceed five calendar years")
    declared_fields = list(normalized_fields)
    requirement: dict[str, object] = {
        "schema_version": INDEX_VALUATION_REQUIREMENT_SCHEMA,
        "kind": "index_valuation",
        "symbols": [INDEX_VALUATION_SYMBOL],
        "start_date": first.strftime("%Y%m%d"),
        "end_date": last.strftime("%Y%m%d"),
        "datasets": ["trade_calendar", "index_daily_basic"],
        "fields": normalized_fields,
        "declared": {"index_valuation": declared_fields},
    }
    requirement["requirement_sha256"] = _requirement_hash(requirement)
    return requirement


def validate_index_valuation_requirement(requirement: object) -> dict[str, object]:
    """Validate a persisted requirement and return its canonical frozen copy."""
    if not isinstance(requirement, dict):
        raise ValueError("index valuation requirement must be an object")
    try:
        expected = build_index_valuation_requirement(
            requirement.get("symbols"), requirement.get("start_date"),
            requirement.get("end_date"), requirement.get("fields"),
        )
    except (TypeError, ValueError) as error:
        raise ValueError("index valuation requirement is invalid") from error
    if requirement != expected:
        raise ValueError("index valuation requirement does not match its frozen scope")
    return expected
