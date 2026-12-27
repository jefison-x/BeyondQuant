"""Release-specific GDP, CPI/PPI and PMI checks for ADR-0148."""
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from app import macro_analysis as m


class MacroAnalysisTests(TestCase):
    def test_importer_rejects_unknown_layout_and_non_nbs_sources(self):
        for source in ("https://www.stats.gov.cn/sj/zxfb/202601/t20260120_1962349.html",
                       "https://example.com/sj/zxfb/202601/t20260120_1962349.html"):
            with self.assertRaises(ValueError):
                m.parse_gdp_release(source, b"<title>GDP</title>")

    def test_fail_closed_if_evidence_mutated(self):
        with patch.object(m, "_DIGEST", "bad"):
            with self.assertRaises(ValueError):
                m.official_gdp_releases()

    def test_official_tables_unique_consistent_and_same_vintage_only(self):
        records = m.official_gdp_releases()
        self.assertEqual(len({(r["version"], r["quarter"]) for r in records}), len(records))
        self.assertEqual(m.official_gdp_cutoff(), records[-1]["published_at"])
        for record in records:
            if record["release_quarter"] != record["quarter"]:
                self.assertIsNone(record["cumulative_yoy_pct"])
        # 2023 Q4 was revised later. A single as-of snapshot must not use 5.3.
        result = {}
        rows = [{"quarter": "2023Q4", "gdp_yoy": 5.4, "gdp": 1}]
        m.enrich_macro("cn_gdp", rows, result, official_cutoff="2024-01-18T09:29:59+08:00")
        self.assertIsNone(result["macro"]["official"])
        m.enrich_macro("cn_gdp", rows, result, official_cutoff="2024-01-18T09:30:00+08:00")
        self.assertEqual(result["macro"]["rows"][0]["single_quarter_yoy_pct"], 5.2)
        self.assertEqual(result["macro"]["rows"][0]["release_cumulative_yoy_pct"], 5.2)
        with self.assertRaises(ValueError):
            m.enrich_macro("cn_gdp", rows, result, official_cutoff="2024-01-18")

    def test_20_quarters_separate_amended_single_and_unverified_provider(self):
        raw = [[18.9, 13, 10.2, 8.6], [4.8, 2.7, 3.2, 3.1], [4.7, 5.7, 5.4, 5.4],
               [5.3, 5, 4.8, 5], [5.4, 5.3, 5.2, 5]]
        ordered = [{"quarter": f"{year}Q{q}", "gdp_yoy": value} for year, values in enumerate(raw, 2021)
                   for q, value in enumerate(values, 1)]
        result = {"change": -13.9}
        m.enrich_macro("cn_gdp", ordered, result, official_cutoff="2026-01-20T09:30:00+08:00")
        self.assertNotIn("change", result)
        macro = result["macro"]
        self.assertEqual(macro["single_quarter_count"], 20)
        self.assertEqual(macro["official"]["release_quarter"], "2025Q4")
        self.assertEqual(macro["rows"][15]["single_quarter_same_quarter_delta_pp"], .1)
        self.assertEqual(macro["rows"][15]["provider_same_quarter_delta_pp"], -.4)
        self.assertEqual(macro["rows"][-1]["single_quarter_yoy_pct"], 4.5)
        self.assertEqual(macro["rows"][-1]["release_cumulative_yoy_pct"], 5)
        self.assertEqual(macro["rows"][-1]["value_match"], "cumulative")
        self.assertEqual(sum(r["provider_minus_single_pp"] != 0 for r in macro["rows"]), 15)
        deltas = {(x["field"], x["start"], x["end"]): x["delta_pp"] for x in macro["comparisons"]}
        self.assertEqual(deltas["provider_yoy_pct", "2021Q4", "2025Q4"], -3.6)
        self.assertEqual(deltas["provider_yoy_pct", "2021Q1", "2025Q4"], -13.9)
        self.assertEqual(deltas["single_quarter_yoy_pct", "2021Q4", "2025Q4"], 0)
        for pair in macro["comparisons"]:
            self.assertEqual(Decimal(str(pair["end_value"])) - Decimal(str(pair["start_value"])),
                             Decimal(str(pair["delta_pp"])))

    def test_missing_gdp_quarter_does_not_change_next_minus_previous(self):
        rows = [{"quarter": "2024Q1", "gdp_yoy": 5}, {"quarter": "2024Q3", "gdp_yoy": 4}]
        result = {}
        m.enrich_macro("cn_gdp", rows, result)
        self.assertIsNone(result["macro"]["rows"][-1]["single_quarter_delta_pp"])
        self.assertEqual(result["macro"]["missing_internal_periods"], 1)

    def test_inflation_mom_independent_of_yoy_and_field_validity(self):
        for endpoint, prefix in (("cn_cpi", "nt"), ("cn_ppi", "ppi")):
            rows = [{"month": f"20250{i}", f"{prefix}_yoy": y, f"{prefix}_mom": mm}
                    for i, (y, mm) in enumerate(((None, .2), (1.1, .4), (1.2, .6)), 1)]
            result = {"change": .1}
            m.enrich_macro(endpoint, rows, result)
            self.assertNotIn("change", result)
            macro = result["macro"]
            self.assertTrue(macro["period_complete"])
            self.assertFalse(macro["field_complete"][prefix + "_yoy"])
            self.assertTrue(macro["field_complete"][prefix + "_mom"])
            self.assertEqual(macro["valid_counts"][prefix + "_yoy"], 2)
            self.assertIsNone(macro["rows"][1]["yoy_delta_pp"])
            self.assertEqual(macro["rows"][2]["yoy_delta_pp"], .1)
            self.assertEqual(macro["rows"][2]["mom_pct"], .6)
            self.assertEqual(macro["rows"][2]["mom_delta_pp"], .2)

    def test_pmi_change_and_gap_reset(self):
        rows = [{"month": month, "pmi010000": v} for month, v in
                (("202412", 49.2), ("202501", 49.8), ("202503", 49), ("202504", 50), ("202505", 51))]
        result = {}
        m.enrich_macro("cn_pmi", rows, result)
        a = result["macro"]["rows"]
        self.assertEqual(a[1]["distance_to_50_points"], -.2)
        self.assertEqual(a[1]["change_points"], .6)
        self.assertEqual(a[1]["state"], "低于临界点")
        self.assertEqual(a[1]["streak_months"], 2)
        self.assertEqual(a[2]["streak_months"], 1)
        self.assertIsNone(a[2]["change_points"])
        self.assertEqual(a[3]["state"], "等于临界点")
        self.assertEqual(a[4]["state"], "高于临界点")
        for wrong in (rows[::-1], rows + rows[-1:], [{"month": "202513"}]):
            with self.assertRaises(ValueError):
                m.enrich_macro("cn_pmi", wrong, {})

    def test_large_series_bounded_display_but_full_statistics(self):
        rows = [{"month": f"{year}{month:02}", "pmi010000": 51} for year in range(2010, 2025)
                for month in range(1, 13)]
        result = {}
        m.enrich_macro("cn_pmi", rows, result, complete=False)
        macro = result["macro"]
        self.assertTrue(macro["rows_truncated"])
        self.assertFalse(macro["period_complete"])
        self.assertEqual(len(macro["rows"]), 40)
        self.assertEqual(macro["rows"][-1]["streak_months"], 180)

    def test_pmi_outside_domain_cannot_anchor_an_average_or_range(self):
        result = {"mean": 100, "min": 50, "max": 150, "change": 100, "annual": [{"year": "2025"}]}
        m.enrich_macro("cn_pmi", [{"month": "202501", "pmi010000": 50},
                                  {"month": "202502", "pmi010000": 150}], result)
        self.assertEqual(result["valid_count"], 1)
        self.assertEqual(result["annual"], [])
        for key in ("mean", "min", "max", "change"):
            self.assertNotIn(key, result)
        self.assertIsNone(result["macro"]["rows"][-1]["state"])

    def test_offline_importer_requires_matching_headline_and_quarter(self):
        source = "https://www.stats.gov.cn/sj/zxfb/202601/t20260120_1962349.html"
        template = """<title>2025年四季度和全年国内生产总值初步核算结果</title>
        2026/01/20 09:30
        <table><tr><td>绝对额（亿元）</td></tr>
        <tr><td>GDP</td><td>387911</td><td>1401879</td><td>4.5</td><td>5.0</td></tr></table>
        <table><tr><td>2025</td><td>5.4</td><td>5.2</td><td>4.8</td><td>4.5</td></tr>
        <tr><td>同比增长速度</td></tr></table>
        <table><tr><td>2025</td><td>1.2</td><td>1.0</td><td>1.1</td><td>1.2</td></tr>
        <tr><td>季节调整</td></tr></table>"""
        release = m.parse_gdp_release(source, template.encode())
        self.assertEqual(release["observations"][-1], ["2025Q4", 4.5, 1.2])
        self.assertEqual(release["cumulative_yoy_pct"], 5)
        with self.assertRaises(ValueError):
            m.parse_gdp_release(source, template.replace("4.5", "5.0", 1).encode())
