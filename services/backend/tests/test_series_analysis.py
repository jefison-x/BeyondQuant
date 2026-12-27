import json
import math
import unittest

from app.series_analysis import analyze_series


class SeriesAnalysisTests(unittest.TestCase):
    def test_price_performance_sorted_across_years(self):
        rows = [{"trade_date": d, "close": p} for d, p in
                [("20230103", 100), ("20240102", 90), ("20231229", 120), ("20240103", 110)]]
        for endpoint in ("fund_daily", "index_daily"):
            result = analyze_series(endpoint, rows)
            self.assertEqual(result["first"], {"date": "20230103", "value": 100})
            self.assertEqual(result["max"]["date"], "20231229")
            self.assertEqual(result["min"]["date"], "20240102")
            self.assertEqual(result["total_return_pct"], 10)
            self.assertEqual(result["max_drawdown_pct"], -25)
            self.assertAlmostEqual(result["annualized_return_pct"], (1.1 ** (365.25/365)-1)*100, places=5)
            self.assertEqual(result["annual"][0]["return_pct"], 20)
            self.assertAlmostEqual(result["annual"][1]["return_pct"], (110/120-1)*100, places=5)
            self.assertEqual(result["annual"][1]["base_date"], "20231229")
            self.assertEqual(result["annual"][0]["period"], "first_observed_year")
            self.assertEqual(result["annual"][1]["period"], "last_observed_year")

    def test_daily_sample_volatility_and_sharpe(self):
        rows = [{"nav_date": f"2025050{i}", "unit_nav": v} for i, v in enumerate([10, 11, 9.9], 1)]
        result = analyze_series("fund_nav", rows)
        self.assertAlmostEqual(result["annualized_volatility_pct"], math.sqrt(2 * .1**2 * 252)*100, places=5)
        self.assertAlmostEqual(result["sharpe_ratio"], 0)
        for row in rows:
            row["unit_nav"] = 1
        result = analyze_series("fund_nav", rows)
        self.assertEqual(result["annualized_volatility_pct"], 0)
        self.assertIsNone(result["sharpe_ratio"])

    def test_missing_and_invalid_prices_have_no_performance(self):
        self.assertEqual(analyze_series("fund_nav", [])["valid_count"], 0)
        for value in (None, 0, -1, float("nan"), float("inf"), True, 10**400):
            rows = [{"trade_date": f"2025050{i}", "close": v} for i, v in enumerate([10, value, 12], 1)]
            result = analyze_series("fund_daily", rows)
            self.assertEqual(result["valid_count"], 2)
            self.assertIsNone(result["total_return_pct"])
            json.dumps(result, allow_nan=False)
        with self.assertRaises(ValueError):
            analyze_series("fund_daily", rows + [rows[0]])

    def test_monthly_stats_and_year_boundary(self):
        for endpoint, field in [("cn_cpi", "nt_yoy"), ("cn_ppi", "ppi_yoy"), ("cn_pmi", "pmi010000")]:
            center = 50 if endpoint == "cn_pmi" else 0
            rows = [{"month": m, field: center + v} for m, v in [("202312", -1), ("202401", 0), ("202402", 1)]]
            result = analyze_series(endpoint, rows)
            self.assertEqual(result["mean"], center)
            self.assertEqual(result["change"], 2)
            self.assertEqual(result["annual"][-1]["mean"], center + .5)
            self.assertEqual(result["annual"][-1]["count"], 2)
            self.assertNotIn("total_return_pct", result)

    def test_invalid_pmi_is_not_a_rate_or_valid_origin(self):
        rows = [{"month": m, "pmi010000": v} for m, v in [("202312", -1), ("202401", 50), ("202402", 51)]]
        result = analyze_series("cn_pmi", rows, complete=True)
        self.assertNotIn("change", result)
        self.assertFalse(result["macro"]["field_complete"]["pmi010000"])

    def test_gdp_cumulative_last_not_sum(self):
        result = analyze_series("cn_gdp", [{"quarter": "2023Q3", "gdp": 81, "gdp_yoy": 5.1},
                                           {"quarter": "2023Q4", "gdp": 104, "gdp_yoy": 4.2}])
        self.assertEqual(result["annual"][0]["gdp_cumulative_100m_cny"], 104)
        self.assertEqual(result["annual"][0]["last"], 4.2)
        self.assertNotIn("mean", result["annual"][0])

    def test_non_price_endpoints_and_size_bound(self):
        for ep, key in [("fund_adj", "adj_factor"), ("fund_share", "fd_share"), ("index_dailybasic", "pe")]:
            result = analyze_series(ep, [{"trade_date": f"{year}0105", key: 12} for year in range(1990, 2025)])
            self.assertEqual(result["field"], key)
            self.assertEqual(result["valid_count"], 35)
            self.assertTrue(result["annual_truncated"])
            self.assertLessEqual(len(result["annual"]), 12)
        rows = [{"end_date": "20231231", "symbol": s} for s in ("A", "B", "A")]
        self.assertEqual(analyze_series("fund_portfolio", rows)["last"]["value"], 2)
        div = analyze_series("fund_div", [{"ann_date": "20230630", "div_cash": 1},
                                         {"ann_date": "20230920", "div_cash": 2}])
        self.assertEqual(div["annual"][0]["sum_cash_per_share"], 3)
