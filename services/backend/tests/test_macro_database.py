"""Public research contracts for the versioned domestic macro database."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import date
import unittest
from unittest.mock import Mock, patch

from app import data_provider as dp
from app import macro_database as db
from app.macro_dataset import DATASETS, derive, observations, period_end, refresh
from app.macro_releases_cn import import_activity, releases


class MacroLibrary(unittest.TestCase):
    def reader(self, rows):
        store = object.__new__(db.MacroDatabaseStore)
        store._transaction = nullcontext
        store._load = lambda conn, endpoint, version: {
            "data_version": "a"*64, "status": "ready", "stored_at": "2026-11-03T00:00:00+08:00",
            "observations": deepcopy(rows)}
        return store

    def test_manifest(self):
        for endpoint in ("pbc_credit", "nbs_activity"):
            rows = releases(endpoint)
            self.assertGreater(len(rows), 1)
            for row in rows:
                self.assertTrue(set(DATASETS[endpoint].fields) <= set(row))
                self.assertRegex(row["source_url"], r"^https://www\.(stats|pbc)\.gov\.cn/")
            self.assertEqual([row["month"] for row in rows], sorted(set(row["month"] for row in rows)))

    def test_official_activity_requires_reconciliation(self):
        with self.assertRaises(ValueError):
            import_activity("https://www.stats.gov.cn/sj/zxfb/202607/t20260701_123456.html",
                            "2026-07-01", "202606", [[1, 1, 123, 1]]*6)

    def test_observation_and_field_coverage_are_separate(self):
        rows = [{"month": "202401", "period_end": "20240131", "m1_yoy": None, "m2_yoy": 6},
                {"month": "202402", "period_end": "20240229", "m1_yoy": 1.1, "m2_yoy": 6.5}]
        result = self.reader(rows).read("cn_m")
        self.assertEqual(result["integrity"]["status"], "complete")
        self.assertEqual(result["integrity"]["valid_counts"]["m1_yoy"], 1)
        self.assertIsNone(result["rows"][0]["m1_minus_m2_pp"])
        self.assertEqual(result["rows"][1]["m1_minus_m2_pp"], -5.4)
        self.assertNotIn("delta", result["analysis"]["field_statistics"]["m1_yoy"])
        self.assertFalse(result["point_in_time_verified"])
        incomplete = self.reader(rows).read("cn_m", end="20240331")
        self.assertEqual(incomplete["integrity"]["missing_count"], 1)
        self.assertNotIn("delta", incomplete["analysis"]["field_statistics"]["m2_yoy"])

    def test_same_quarter_revisions(self):
        rows = [{**row, "period_end": period_end("quarter", row["quarter"])} for row in db.official_gdp_releases()]
        store = self.reader(rows)
        args = dict(start="20230101", end="20241231")
        before = store.read("nbs_gdp", **args, as_of_date="20240119")
        after = store.read("nbs_gdp", **args, as_of_date="20260121")
        self.assertEqual(before["rows"][-1]["single_quarter_yoy_pct"], 5.2)
        self.assertEqual(after["rows"][-1]["same_quarter_delta_pp"], 0.1)
        self.assertEqual(after["rows"][-1]["same_quarter_direction"], "加速")
        self.assertEqual(len({r["version"] for r in after["rows"]}), 1)
        self.assertTrue(any(x["start"] == "2023Q4" and x["end"] == "2024Q4" and x["delta_pp"] == 0.1
                            for x in after["analysis"]["macro"]["comparisons"]))
        earlier = store.read("nbs_gdp", start="20200101", end="20201231")
        self.assertEqual(earlier["total_rows"], 4)
        self.assertTrue(earlier["point_in_time_verified"])

    def test_monthly_versions_and_paging(self):
        rows = [{"month": f"{year}{month:02}", "period_end": period_end("month", f"{year}{month:02}"),
                 "m1_yoy": 3, "m2_yoy": 1} for year in range(2019, 2025) for month in range(1, 13)]
        store = self.reader(rows)
        args = dict(start="20190101", end="20241231", data_version="a"*64)
        self.assertEqual(store.read("cn_m", **args)["next_offset"], 40)
        all_rows = store.comparison_input("cn_m", **args)
        self.assertEqual(len(all_rows["rows"]), 72)
        self.assertIsNone(all_rows["next_offset"])
        self.assertEqual(all_rows["analysis"], store.read("cn_m", offset=40, **args)["analysis"])
        for bad in ({"limit": 50}, {"offset": 40}, {"as_of_date": "20210101"}, {"data_version": "notvalid"}):
            with self.assertRaises(ValueError):
                store.read("cn_m", **bad)
        with self.assertRaises(ValueError):
            store.comparison_input("fx_midrate", **args)

    def test_unbound_gdp_does_not_borrow_new_evidence(self):
        row = {"quarter": "2021Q1", "period_end": "20210331", "gdp_yoy": 18.9, "gdp": 1}
        result = self.reader([row]).read("cn_gdp")
        self.assertEqual(result["analysis"]["macro"]["single_quarter_count"], 0)

    def test_compare_stock_and_flow(self):
        rows = [{"month": "202402", "period_end": "20240229", "inc_month": -340, "stk_endval": 100},
                {"month": "202502", "period_end": "20250228", "inc_month": 10, "stk_endval": 105}]
        derive("sf_month", rows)
        self.assertEqual(rows[1]["stock_yoy_pct"], 5)
        self.assertEqual(rows[1]["monthly_increment_yoy_delta_100m"], 350)
        self.assertIsNone(rows[0]["stock_yoy_pct"])

    def test_verified_sources(self):
        client = Mock(_access_observer=None)
        fields = ["trade_date", "ts_code", "mid_rate"]
        for invalid in ([["20250301", "USDCNY", 700]], [["20250301", "CNYUSD", 7]],
                        [["20250301", "CNYUSD", 700]]*2, [["20250228", "CNYUSD", 700]],
                        [["20250301", "CNYUSD", float("inf")]]):
            client._fetch_bounded_dataset.return_value = (fields, invalid, None)
            with self.assertRaises(dp.ProviderProtocolError):
                observations(client, "fx_midrate", "20250301", "20250331")
        client._fetch_bounded_dataset.return_value = (fields, [["20250301", "CNYUSD", 705.12]], None)
        rows = observations(client, "fx_midrate", "20250301", "20250331")
        derive("fx_midrate", rows)
        self.assertEqual(rows[0]["cny_per_usd"], 7.0512)

    def test_nonempty_incremental_refresh_cannot_drop_existing_observations(self):
        old = [{"period_end": "20241231"}]
        with patch("app.macro_dataset.observations", return_value=[{"period_end": "20250131"}]):
            with self.assertRaises(dp.ProviderProtocolError):
                refresh(None, "cn_m", old, date(2025, 3, 10))

    def test_full_refresh_preserves_historical_periods_and_vintages(self):
        with self.assertRaises(dp.ProviderProtocolError):
            db._require_preserved([{"period_end": "20241231"}], [{"period_end": "20250331"}])
        before = {"period_end": "20241231", "published_at": "2025-01-18"}
        after = {"period_end": "20241231", "published_at": "2025-04-17"}
        with self.assertRaises(dp.ProviderProtocolError):
            db._require_preserved([before], [after])
        db._require_preserved([before], [before, after])

    def test_reject_tampered_snapshot(self):
        with patch("app.macro_database.fetch_one", return_value={"observations": [], "data_version": "b"*64}):
            with self.assertRaises(ValueError):
                db.MacroDatabaseStore._load(None, "cn_m")
