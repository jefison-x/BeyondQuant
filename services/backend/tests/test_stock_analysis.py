"""ADR-0140 stock observations, restated reports and cross-sectional screens."""
import json
import unittest

from app.series_analysis import analyze_series
from app.stock_analysis import validate_screen


class StockAnalysisTests(unittest.TestCase):
    def test_adjustment_is_end_anchored_and_requires_every_factor(self):
        rows = [dict(trade_date=d, close=c, adj_factor=f) for d, c, f in [
            ("20240102", 55, 2), ("20230102", 100, 1), ("20231229", 52, 2)]]
        a = analyze_series("daily", rows, complete=True)
        self.assertEqual(a["total_return_pct"], -45)
        self.assertEqual(a["adjusted"]["first"]["value"], 50)
        self.assertEqual(a["adjusted"]["total_return_pct"], 10)
        self.assertEqual(a["adjusted"]["annual"][0]["return_pct"], 4)
        self.assertIsNotNone(a["adjusted"]["annualized_volatility_pct"])
        b = analyze_series("daily", rows, complete=False)
        self.assertIsNone(b["adjusted"]["annualized_volatility_pct"])
        self.assertIsNone(b["annualized_volatility_pct"])
        rows[-1]["adj_factor"] = None
        c = analyze_series("daily", rows)
        self.assertIsNone(c["adjusted"])
        self.assertEqual(c["total_return_pct"], -45)
        self.assertEqual(c["invalid_factor_count"], 1)

    def test_percentile_inclusive_ties_missing_final_never_roll_back(self):
        rows = [dict(trade_date=f"2025010{i}", pe=p, pb=b) for i, (p, b) in enumerate(
            [(10, 1), (20, 2), (None, 2), (-3, 2), (10, None)], 1)]
        analysis = analyze_series("daily_basic", rows)
        v = analysis["valuation"]
        self.assertEqual(analysis["valuation_year_ends"], [
            dict(date="20250105", pe=10, pe_ttm=None, pb=None)])
        self.assertAlmostEqual(v["pe"]["percentile_pct"], 66.666667)
        self.assertEqual(v["pe"]["valid_count"], 3)
        self.assertIsNone(v["pb"]["percentile_pct"])
        self.assertIsNone(v["pb"]["latest"])
        with self.assertRaises(ValueError):
            analyze_series("daily_basic", rows + [rows[0]])

    def test_financials_yoy_respects_period_and_unit(self):
        rows = [dict(end_date=day, ann_date=pub, revenue=x, roe=y, revision_count=1)
                for day, pub, x, y in [
                    ("20221231", "20230330", 80, 12),
                    ("20230930", "20231030", 70, 7),
                    ("20231231", "20240330", 100, 14.5),
                    ("20240930", "20241030", 84, 9)]]
        a = analyze_series("income", rows)
        self.assertEqual(len(a["annual"]), 2)
        self.assertEqual(a["annual"][-1]["revenue_yoy_pct"], 25)
        self.assertEqual(a["latest"]["revenue_yoy_pct"], 20)
        self.assertEqual(a["latest"]["ann_date"], "20241030")
        self.assertEqual(analyze_series("fina_indicator", rows)["annual"][-1]["roe_delta_pp"], 2.5)
        rows[1]["revenue"] = -70
        self.assertIsNone(analyze_series("income", rows)["latest"]["revenue_yoy_pct"])
        self.assertIsNone(analyze_series("income", rows[2:])["latest"]["revenue_yoy_pct"])
        with self.assertRaises(ValueError):
            analyze_series("income", rows + [rows[-1]])

    def test_all_reports_rank_after_filter_before_limit(self):
        rows = [dict(end_date="20231231", symbol=f"{i:06}.SZ", roe=x, ann_date="20240330")
                for i, x in enumerate([1, None, 2, 2, 4, -1, 9], 1)]
        result = analyze_series("fina_indicator", rows[::-1], symbol="ALL",
                                screen=dict(field="roe", min=2, max=4, ascending=True, limit=2))
        self.assertEqual(result["count"], 7)
        self.assertEqual(result["valid_count"], 6)
        self.assertEqual(result["matched_count"], 3)
        self.assertEqual([item["symbol"] for item in result["ranking"]], ["000003.SZ", "000004.SZ"])
        self.assertEqual(analyze_series("fina_indicator", rows, symbol="ALL")["ranking"][0]["value"], 9)
        with self.assertRaises(ValueError):
            analyze_series("fina_indicator", rows + [rows[0]], symbol="ALL")
        rows[0]["end_date"] = "20230930"
        with self.assertRaises(ValueError):
            analyze_series("fina_indicator", rows, symbol="ALL")

    def test_invalid_screens_fail_closed(self):
        for screen in ([], {}, dict(field="ann_date"), dict(field="roe", ascending=0),
                       dict(field="roe", min=0, max=-1), dict(field="roe", min=True),
                       dict(field="roe", limit=True), dict(field="roe", limit=21),
                       dict(field="roe", max=float("nan")), dict(field="roe", future=True)):
            with self.subTest(screen=screen), self.assertRaises(ValueError):
                validate_screen("fina_indicator", "ALL", screen)
        for ep, sym in (("income", "ALL"), ("fina_indicator", "000001.SZ"), ("daily", "ALL")):
            with self.assertRaises(ValueError):
                analyze_series(ep, [], symbol=sym, screen=dict(field="roe"))

    def test_bounded_and_json_safe(self):
        for ep in ("fina_indicator", "income", "balancesheet", "cashflow"):
            rows = [dict(end_date=f"{y}1231", ann_date=f"{y+1}0401", n_cashflow_act=float("nan"))
                    for y in range(1990, 2020)]
            result = analyze_series(ep, rows)
            self.assertEqual(len(result["annual"]), 12)
            self.assertTrue(result["annual_truncated"])
            json.dumps(result, allow_nan=False)

    def test_late_decline_below_two_earlier_years(self):
        rows = [dict(end_date=f"{y}1231", n_cashflow_act=n)
                for y, n in enumerate([10, None, 14, 17, 12], 2018)]
        result = analyze_series("cashflow", rows)["annual_comparisons"]["n_cashflow_act"]
        self.assertEqual(result["higher_than"], ["20181231"])
        self.assertEqual(result["lower_than"], ["20201231", "20211231"])


def test_report_lifecycle_frozen_before_metrics_and_ranking():
    from app.stock_analysis import bind_report_lifecycle
    reports = [dict(symbol=str(i), end_date="20241231", revenue=i) for i in range(6)]
    master = [dict(snapshot_id="s1", symbol=str(i), list_date=day, delist_date=end, list_status=status)
              for i, (day, end, status) in enumerate([
                  ("20241231", None, "L"), ("20250101", None, "L"), ("20200101", "20241231", "D"),
                  ("20200101", "20250101", "D"), ("20200101", None, "D"),
              ])]
    rows, meta = bind_report_lifecycle(reports, master, "20241231")
    assert [r["symbol"] for r in rows] == ["0", "3"]
    assert meta["raw_report_count"] == 6 and meta["lifecycle_policy"] == "v1"
    assert meta["lifecycle_exclusions"] == {"not_yet_listed": 1, "delisted": 1, "unverified": 2}
    assert reports[0].get("list_date") is None
    assert meta["eligible_master_count"] == 2 and meta["unmatched_master_count"] == 0
    _, unmatched = bind_report_lifecycle(reports[1:], master, "20241231")
    assert unmatched["eligible_master_count"] == 2 and unmatched["unmatched_master_count"] == 1
    assert unmatched["lifecycle_exclusions"] == meta["lifecycle_exclusions"]
