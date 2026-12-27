"""Hostile comparison scopes and projection units (ADR-0148)."""
from unittest.mock import Mock

import pytest

from app.backtest import build_backtest_analysis
from app.research_calculations import attach_calculations, local_series


def test_backtest_projection_matches_research_units_without_rewriting_result():
    raw = dict(max_drawdown=0.0525, benchmark_return=-0.025, total_return=0.0125, excess_return=0.0375)
    metrics = build_backtest_analysis(raw)["summary"]["research_metrics"]
    assert metrics["max_drawdown_pct"] == -5.25 and raw["max_drawdown"] == 0.0525
    assert metrics["benchmark_return_pct"] == -2.5 and metrics["total_return_pct"] == 1.25
    assert metrics["excess_return_pp"] == 3.75 and metrics["annualized_return_pct"] is None


@pytest.mark.parametrize("bad", [None, 4, "forged", "a"*65])
def test_invalid_comparison_id_never_loads_right_side(bad):
    store = Mock()
    with pytest.raises(ValueError):
        attach_calculations(store, None, None, {}, "observation", {"compare_version": bad}, {}, False)
    store.previous.assert_not_called()


def test_sealed_read_cannot_select_its_own_other_scope():
    with pytest.raises(ValueError):
        attach_calculations(None, None, None, {}, "obs", {"compare_version": "b"*64}, {}, True)


def test_version_without_matching_approved_read_is_not_an_authority():
    store = Mock()
    store.previous.return_value = None
    result = attach_calculations(store, None, None, {}, "obs", {"compare_version": "a"*64},
                                 {"state": "ready", "analysis": {}}, False)
    assert result["analysis"]["comparison"]["reason"] == "no_verified_prior_read"


def test_local_versions_and_unknown_symbols():
    args = dict(endpoint="macro_local", symbol="BAD", start_date="20220101", end_date="20221231")
    for update in [{}, {"symbol": "PMI", "offset": 1}, {"symbol": "PMI", "screen": {}}]:
        with pytest.raises(ValueError):
            local_series(None, {**args, **update})
