from __future__ import annotations

import pytest

from app.index_valuation import (
    INDEX_VALUATION_REQUIREMENT_SCHEMA,
    build_index_valuation_requirement,
    validate_index_valuation_requirement,
)


def test_index_valuation_requirement_is_canonical_and_binds_declared_fields() -> None:
    first = build_index_valuation_requirement(
        ["000905.sh"], "2021-11-29", "2026-11-24", ["pe_ttm", "pb", "pe"],
    )
    replay = build_index_valuation_requirement(
        ["000905.SH"], "20211129", "20261124", ["pe", "pe_ttm", "pb"],
    )

    assert first == replay
    assert first["schema_version"] == INDEX_VALUATION_REQUIREMENT_SCHEMA
    assert first["kind"] == "index_valuation"
    assert first["symbols"] == ["000905.SH"]
    assert first["fields"] == ["pb", "pe", "pe_ttm"]
    assert first["declared"] == {"index_valuation": ["pb", "pe", "pe_ttm"]}
    assert first["datasets"] == ["trade_calendar", "index_daily_basic"]
    assert validate_index_valuation_requirement(first) == first
    leap_endpoint = build_index_valuation_requirement(
        ["000905.SH"], "2023-02-28", "2028-02-29", ["pe"],
    )
    assert leap_endpoint["start_date"] == "20230228"


@pytest.mark.parametrize(
    ("symbols", "start", "end", "fields"),
    [
        (["000300.SH"], "2021-11-29", "2021-12-01", ["pe"]),
        (["000905.SH", "000905.SH"], "2021-11-29", "2021-12-01", ["pe"]),
        (["000905.SH"], "2021-11-29", "2026-11-30", ["pe"]),
        (["000905.SH"], "2020-02-29", "2025-03-01", ["pe"]),
        (["000905.SH"], "2024-01-01", "2024-01-02", ["close"]),
        (["000905.SH"], "2024-01-01", "2024-01-02", ["pe", "pe"]),
    ],
)
def test_index_valuation_requirement_rejects_scope_expansion(symbols, start, end, fields) -> None:
    with pytest.raises(ValueError):
        build_index_valuation_requirement(symbols, start, end, fields)


def test_index_valuation_validator_rejects_mutated_frozen_scope() -> None:
    requirement = build_index_valuation_requirement(
        ["000905.SH"], "2024-01-01", "2024-01-03", ["pe"],
    )
    requirement["declared"] = {"index_valuation": ["pb"]}
    with pytest.raises(ValueError, match="frozen scope"):
        validate_index_valuation_requirement(requirement)
