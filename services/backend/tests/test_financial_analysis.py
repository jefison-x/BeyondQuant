"""ADR-0150 financial calculations are reproducible on two pinned reads."""
import pytest

from app.financial_analysis import compare_financial, financial_pair_priority
from app.series_analysis import analyze_series


def series(ep, *rows, code="600000.SH"):
    return dict(endpoint=ep, symbol=code, state="ready", start_date="20230101", end_date="20241231",
                offset=0, next_offset=None, total_rows=len(rows), data_version="a"*64,
                integrity={"status":"observed_only"}, rows=[dict(symbol=code, **r) for r in rows])


def test_cash_conversion_and_wrong_or_missing_scope():
    left = series("income", dict(end_date="20231231", n_income=-2), dict(end_date="20241231", n_income=4))
    right = series("cashflow", dict(end_date="20231231", n_cashflow_act=6),
                   dict(end_date="20241231", n_cashflow_act=3))
    stats = compare_financial(left, right)
    assert stats["financial_tables"][0]["rows"][0][3] is None
    assert stats["financial_tables"][0]["rows"][1][3:5] == [75, -1]
    assert compare_financial(right, left)["financial_tables"] == stats["financial_tables"]
    for changes in [dict(offset=40), dict(start_date="20240101"), dict(data_version=""),
                    dict(symbol="000001.SZ"), dict(symbol="ALL"), dict(rows=[right["rows"][0]]*2)]:
        with pytest.raises(ValueError):
            compare_financial(left, {**right, **changes})
    assert not financial_pair_priority("income", "ALL", "cashflow", "ALL")


def test_dupont_uses_opening_and_closing_total_equity_and_no_missing_base_substitution():
    a = series("income", dict(end_date="20241231", revenue=100, n_income=12, n_income_attr_p=7))
    b = series("balancesheet", dict(end_date="20231231", total_assets=150, total_hldr_eqy_inc_min_int=60),
               dict(end_date="20241231", total_assets=250, total_hldr_eqy_inc_min_int=100))
    row = compare_financial(a,b)["financial_tables"][0]["rows"][0]
    assert row[1:5] == [12,0.5,2.5,15]
    del b["rows"][0]["total_assets"]
    assert compare_financial(a,b)["financial_tables"][0]["rows"][0][2:5] == [None]*3


def test_event_numbers_and_company_comparability():
    f = dict(end_date="20241231", net_profit_min=10, net_profit_max=20, type="预增")
    a = series("income", dict(end_date="20241231", n_income_attr_p=150000))
    row = compare_financial(a, series("forecast", f))["financial_tables"][0]["rows"][0]
    assert row[1:4] == [100000,200000,150000]
    assert analyze_series("disclosure_date", [dict(end_date="20241231", pre_date="20250301",
                          actual_date="20250228")])["financial_tables"][0]["rows"][0][-1] == -1
    assert analyze_series("fina_audit", [dict(end_date="20241231", audit_result="标准无保留意见")])[
        "financial_tables"][0]["rows"][0][2] == "标准无保留意见"
    peer = series("income", dict(end_date="20241231", n_income_attr_p=200000), code="000001.SZ")
    assert compare_financial(a,peer)["financial_tables"][0]["rows"][0][-1] == -50000


def test_main_business_excludes_duplicate_totals_and_keeps_currencies_separate():
    items = [dict(type="P", curr_type=ccy, bz_item=name, bz_sales=value, bz_profit=3) for ccy,name,value in
             [("CNY","产品",100),("CNY","粮",30),("CNY","油",60),("CNY","合计特别调整",10),("USD","粮",2)]]
    tables = analyze_series("fina_mainbz", [dict(end_date="20241231", items=items)])["financial_tables"]
    data = tables[0]["rows"]
    assert len(data) == 3
    assert data[0][-1] == 60
    assert data[-1][-1] is None


def test_roic_and_quarter_cash_quality():
    sample = [dict(end_date="20241231", symbol="000001.SZ", roic=8)]
    assert analyze_series("fina_indicator", sample, symbol="ALL",
                          screen={"field":"roic"})["ranking"][0]["value"] == 8
    reports = [dict(end_date="20240331", n_cashflow_act=42, net_profit=6),
               dict(end_date="20240630", n_cashflow_act=50, net_profit=10)]
    result = analyze_series("cashflow", reports)
    assert result["latest"]["n_cashflow_act_single_quarter"] == 8
    assert result["latest"]["net_profit_single_quarter"] == 4
    assert result["latest"]["cash_conversion_pct"] == 500


def test_long_history_preserves_annual_pairs_and_conflicting_revisions():
    reports = [dict(end_date=f"{year}{quarter}", n_income=2, roic=5, roe_dt=3)
               for year in range(2020,2025) for quarter in ("0331","0630","0930","1231")]
    def full(ep, code="000001.SZ"):
        return {**series(ep, *reports, code=code), "start_date": "20200101"}
    stats = compare_financial(full("fina_indicator"), full("fina_indicator", "000002.SZ"))
    assert len(stats["financial_tables"][0]["rows"]) == 12
    assert len(stats["financial_tables"][1]["rows"]) == 5
    assert stats["financial_tables"][2]["rows"][0][-1] == 0
    cash = full("cashflow")
    cash["rows"][-1].update(net_profit=7,n_cashflow_act=6)
    assert compare_financial(full("income"),cash)["financial_tables"][0]["rows"][-1][3:] == [None,None]
