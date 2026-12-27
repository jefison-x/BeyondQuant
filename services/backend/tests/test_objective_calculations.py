"""Independent prices, disclosure timestamps, statement and alignment checks."""
import unittest

from app.series_analysis import analyze_series


def prices(values):
    return [{"trade_date": f"202511{i:02}", "close": v} for i, v in enumerate(values, 1)]


class CalculationTests(unittest.TestCase):
    def test_extremes_use_first_not_drawdown_peak(self):
        r = analyze_series("index_daily", prices([4653.4028, 4702.0738, 4448.0478, 4526.6616]), complete=True)
        self.assertEqual(r["first_to_min_pct"], -4.413007)
        self.assertEqual(r["first_to_min_change"], -205.355)
        self.assertEqual(r["max_drawdown_pct"], -5.402425)
        self.assertEqual(r["annual"][0]["max_drawdown_pct"], -5.402425)
        self.assertEqual(r["annual"][0]["base"], 4653.4028)
        self.assertEqual(r["annual"][0]["change"], -126.7412)

    def test_missing_price_never_moves_start(self):
        r = analyze_series("fund_daily", prices([None, 100, 60]), complete=True)
        self.assertIsNone(r["first_to_min_pct"])
        self.assertIsNone(r["change"])
        self.assertEqual(r["field_coverage"]["close"]["missing"], 1)

    def test_adjusted_extremes_and_units(self):
        r = analyze_series("daily", [dict(row, adj_factor=f) for row, f in
                           zip(prices([10, 5, 6]), [1, 2, 2])], complete=True)
        self.assertEqual(r["first_to_min_pct"], -50)
        self.assertEqual(r["adjusted"]["first_to_min_pct"], 0)
        self.assertEqual(r["adjusted"]["first_to_max_pct"], 20)
        self.assertEqual(r["adjusted"]["max"]["value"], 6)
        self.assertEqual(r["risk_basis"]["annualization_periods"], 252)

    def test_valuation_positive_metrics_and_current_observation(self):
        r = analyze_series("index_dailybasic", [dict(row, pe=v, pb=p) for row, v, p in
                           zip(prices([1, 2, 3]), [10, -1, 20], [10, 20, None])])
        self.assertEqual(r["valuation"]["pe"]["premium_to_median_pct"], 33.333333)
        self.assertIsNone(r["valuation"]["pb"]["premium_to_median_pct"])
        self.assertEqual(r["valuation"]["pe"]["percentile_pct"], 100)
        self.assertEqual(r["field_coverage"]["pb"]["missing"], 1)

    def test_reports_no_blind_sums_or_nonpositive_cagr(self):
        rows = [{"end_date": d, "revenue": v, "n_income_attr_p": -v, "basic_eps": v} for d, v in
                [("20221231", 100), ("20230930", 80), ("20231231", 110), ("20240630", 55),
                 ("20240930", 90), ("20241231", 121), ("20250331", 35)]]
        result = analyze_series("income", rows)
        self.assertEqual(result["latest"]["revenue_single_quarter"], 35)
        self.assertIsNone(result["latest"]["revenue_ttm"])
        self.assertEqual(result["annual"][-1]["revenue_single_quarter"], 31)
        self.assertEqual(result["annual"][-1]["revenue_ttm"], 121)
        self.assertEqual(result["annual_growth"]["revenue_cagr_pct"], 10)
        self.assertIsNone(result["annual_growth"]["n_income_attr_p_cagr_pct"])
        self.assertNotIn("basic_eps_ttm", result["annual"][-1])
        r = analyze_series("income", rows[:-2])
        self.assertEqual(r["latest"]["revenue_ttm"], 120)
        self.assertEqual(r["latest"]["revenue_single_quarter"], 35)
        b = analyze_series("balancesheet", [dict(end_date="20241231", total_assets=90, total_liab=60)])
        self.assertNotIn("total_assets_ttm", b["latest"])
        self.assertEqual(b["latest"]["debt_assets_pct"], 66.666667)

    def test_disclosed_holdings_use_latest_announcement_per_period(self):
        rows = [dict(end_date=day, ann_date=ann, symbol=symbol, stk_mkv_ratio=weight)
                for day, ann, symbol, weight in [
                    ("20240331", "20240430", "B", 6), ("20240331", "20240430", "A", 4),
                    ("20240630", "20240710", "D", 8), ("20240630", "20240730", "A", 8),
                    ("20240630", "20240730", "C", 3)]]
        r = analyze_series("fund_portfolio", rows)["disclosure_comparison"]
        self.assertEqual(r["only_previous"], ["B"])
        self.assertEqual(r["only_latest"], ["C"])
        self.assertEqual(r["common_count"], 1)
        self.assertEqual(r["jaccard_pct"], 33.333333)
        self.assertEqual(r["changes"][0]["stock_weight_delta_pp"], 4)


class ComparisonTests(unittest.TestCase):
    @staticmethod
    def receipt(endpoint, rows):
        return dict(endpoint=endpoint, symbol="s", start_date="20250101", end_date="20251130",
                    data_version="a"*64, state="ready", integrity=dict(status="complete", dates_sha256="b"*64),
                    rows=rows, total_rows=len(rows))

    def test_price_correlation_excess_and_alignment(self):
        from app.series_comparison import compare_observations
        a, b = [self.receipt("index_daily", prices(v)) for v in
                ([100, 110, 90, 140], [100, 105, 95, 120])]
        c = compare_observations(a, b)["comparison"]
        self.assertEqual(c["left_return_pct"], 40)
        self.assertEqual(c["right_return_pct"], 20)
        self.assertEqual(c["excess_return_pp"], 20)
        self.assertEqual(c["relative_return_pct"], 16.666667)
        self.assertGreater(c["correlation"], .99)
        for change in (dict(next_offset=2), dict(total_rows=6), dict(start_date="20250301"),
                       dict(integrity=dict(status="partial")), dict(endpoint="fund_nav"), dict(rows=prices([100, 1, None, 140]))):
            self.assertEqual(compare_observations(a, {**b, **change})["state"], "incomparable")
        with self.assertRaises(ValueError):
            compare_observations(a, b, max_lag=True)

    def test_price_index_spread_fixed_direction_and_lags(self):
        from app.series_comparison import compare_observations
        a = self.receipt("cn_cpi", [dict(month=f"20250{i}", nt_yoy=x) for i, x in enumerate([2, 4, 3, 2, 1], 1)])
        b = self.receipt("cn_ppi", [dict(month=f"20250{i}", ppi_yoy=x) for i, x in enumerate([0, -2, 0, -1, -2], 1)])
        c = compare_observations(a, b)["comparison"]
        self.assertEqual(c["latest_spread"]["cpi_minus_ppi_pp"], 3)
        self.assertEqual(c["spread_change_pp"], 1)
        self.assertNotIn("收盘", c["basis"])
        nav = self.receipt("fund_nav", [dict(nav_date=f"20250{i}28", unit_nav=i) for i in range(1, 6)])
        basis = compare_observations(a, nav)["comparison"]["basis"]
        self.assertIn("单位净值", basis)
        self.assertNotIn("收盘", basis)
        self.assertEqual([row for row in c["lag_correlations"] if row["lag"] == 1],
                         [{"lag": 1, "pairs": 4, "correlation": 1.0}])
        self.assertEqual(compare_observations(b, a)["comparison"]["spread"], c["spread"])
        a["rows"][1]["nt_yoy"] = None
        self.assertEqual(compare_observations(a, b)["reason"], "missing_measurement")
        a["rows"].pop(1)
        a["total_rows"] -= 1
        self.assertEqual(compare_observations(a, b)["reason"], "nonconsecutive_periods")

    def test_operating_cash_requires_same_issuer_and_end_date(self):
        from app.series_comparison import compare_observations
        a = self.receipt("income", [dict(end_date="20250630", n_income=50)])
        b = self.receipt("cashflow", [dict(end_date="20250630", n_cashflow_act=80)])
        self.assertEqual(compare_observations(a, b)["comparison"]["periods"][0]["cash_to_profit"], 1.6)
        b["symbol"] = "x"
        self.assertEqual(compare_observations(a, b)["reason"], "different_issuers")

    def test_full_cohort_before_paging(self):
        from app.quant_metrics import return_ranking
        rows = [{"symbol": str(i), "return": i / 100} for i in range(100)]
        rows.extend([{"symbol": "x", "return": None}, {"symbol": "y", "return": 4, "exclusion_reason": "missing"}])
        top = return_ranking(rows, {"99": "sample"})
        self.assertEqual(len(top), 10)
        self.assertEqual(top[0], {"symbol": "99", "return": .99, "return_pct": 99, "name": "sample"})

    def test_quarterly_gdp_uses_pinned_official_single_quarter_only(self):
        from app.series_comparison import compare_observations
        a = self.receipt("cn_gdp", [dict(quarter=f"2025Q{i}", gdp_yoy=1) for i in range(1, 4)])
        b = self.receipt("cn_pmi", [dict(month=f"20250{i}", pmi010000=50+i) for i in range(1, 10)])
        self.assertEqual(compare_observations(a, b)["reason"], "official_quarterly_gdp_required")
        a["analysis"] = {"macro": {"official": {"version": "v1"}, "rows":
                         [dict(quarter=f"2025Q{i}", single_quarter_yoy_pct=i) for i in range(1, 4)]}}
        c = compare_observations(a, b)["comparison"]
        self.assertEqual(c["correlation"], 1)
        self.assertEqual(c["pairs"], 3)
        self.assertEqual(c["gdp_edition"], "v1")

    def test_valuation_and_same_period_holdings(self):
        from app.series_comparison import compare_observations
        a = self.receipt("index_dailybasic", [dict(trade_date="20250331", pe=10, pb=-1)])
        b = self.receipt("index_dailybasic", [dict(trade_date="20250331", pe=12, pb=1)])
        self.assertEqual(compare_observations(a, b)["comparison"]["difference"],
                         {"pe": -2, "pb": None, "pe_ttm": None})
        a = self.receipt("fund_portfolio", [dict(end_date="20250331", symbol="A")])
        b = self.receipt("fund_portfolio", [dict(end_date="20250331", symbol="B")])
        self.assertEqual(compare_observations(a, b)["comparison"]["jaccard_pct"], 0)
        b["rows"][0]["end_date"] = "20250630"
        self.assertEqual(compare_observations(a, b)["reason"], "different_disclosure_periods")
