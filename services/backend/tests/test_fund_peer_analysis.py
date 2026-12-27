"""ADR-0152. Fixed-day, exact-sample and sealed projection checks."""
from decimal import Decimal
import json
import unittest

from app.fund_peer_analysis import build_peers, peer_analysis


DAYS = ["20240301", "20240304", "20240305"]
INDEX = dict(zip(DAYS, [100, 100, 110]))


def fund(code, values, company="示例管理人", managers=None):
    return dict(symbol=code, name="示例基金", management=company, managers=managers or [],
                nav=dict(zip(DAYS, values)))


class PeerTests(unittest.TestCase):
    def test_signed_tracking_and_sample_risk(self):
        row, = build_peers([fund("123456.SZ", [10, 12, 9])], INDEX, DAYS, "123456.SZ")
        self.assertEqual(row["return_pct"], -10)
        self.assertEqual(row["max_drawdown_pct"], -25)
        self.assertEqual(row["benchmark_return_pct"], 10)
        self.assertEqual(row["excess_return_pp"], -20)
        self.assertEqual(row["tracking_deviation_pp"], -7.5)
        self.assertAlmostEqual(row["tracking_error_pct"], (126 ** .5) * 55, places=6)
        self.assertAlmostEqual(row["annualized_volatility_pct"], (126 ** .5) * 45, places=6)
        self.assertIsNone(row["rank"])
        self.assertEqual(json.loads(json.dumps(row))["return_pct"], -10)
        self.assertEqual(peer_analysis([row], {})["eligible_count"], 1)
        self.assertIsNone(row["percentile_pct"])

    def test_exact_before_rounding_and_tie_order(self):
        inputs = [fund("000003.OF", [1, 1, 1]), fund("000002.OF", [1, 1, 1]),
                  fund("000001.OF", [1, 1, Decimal("1.000000001")]), fund("000004.OF", [2, 2, 1])]
        rows = build_peers(inputs, None, DAYS, "000004.OF")
        self.assertEqual([r["rank"] for r in rows], [1, 2, 2, 4])
        self.assertEqual([r["percentile_pct"] for r in rows], [100, 75, 75, 25])
        self.assertEqual(rows[0]["return_pct"], rows[1]["return_pct"])
        self.assertEqual(rows[-1]["company"]["mean_return_pct"], -12.5)
        self.assertIsNone(rows[0]["excess_return_pp"])
        self.assertNotIn("nav", rows[0])
        self.assertEqual(build_peers(inputs[::-1], None, DAYS, "000004.OF"), rows)
        answer = peer_analysis(rows, {})
        self.assertEqual(answer["financial_tables"][1]["rows"][0][0], "000004.OF")
        json.dumps(answer, allow_nan=False)

    def test_invalid_days_do_not_drift_or_fill(self):
        for missing in (None, 0, True, -1, float("nan")):
            incomplete, = build_peers([fund("000001.OF", [1, missing, 2])], INDEX, DAYS, None)
            self.assertEqual(incomplete["missing_count"], 1)
            for field in ("return_pct", "rank", "tracking_error_pct", "max_drawdown_pct"):
                self.assertIsNone(incomplete[field])
        row, = build_peers([fund("000001.OF", [1, 2, 3])], {DAYS[0]: 1, DAYS[2]: 2}, DAYS, None)
        self.assertEqual(row["return_pct"], 200)
        self.assertEqual(row["benchmark_missing"], 1)
        self.assertIsNone(row["tracking_error_pct"])
        self.assertIsNone(row["excess_return_pp"])

    def test_manager_overlap_only_no_personal_attribution(self):
        managers = [dict(name="甲", begin_date="20240101", end_date=DAYS[-1]),
                    dict(name="乙", begin_date=DAYS[-1], end_date=None),
                    dict(name="丙", begin_date="20240401", end_date=None)]
        rows = build_peers([fund("123456.SZ", [10, 11, 30], managers=managers)], None, DAYS, None)
        records = {r["name"]: r for r in rows[0]["managers"]}
        self.assertEqual(set(records), {"甲", "乙"})
        self.assertEqual(records["甲"]["product_return_pct"], 10)
        self.assertIsNone(records["乙"]["product_return_pct"])
        self.assertEqual(records["甲"]["sessions"], 2)
        self.assertIn("非个人归因", peer_analysis(rows, {})["financial_tables"][-1]["title"])

    def test_short_sample_and_duplicate_rejection(self):
        f = fund("123456.SZ", [10, 11])
        row, = build_peers([f], {DAYS[0]: 2, DAYS[1]: 3}, DAYS[:2], None)
        self.assertIsNone(row["tracking_error_pct"])
        self.assertIsNone(row["annualized_volatility_pct"])
        for dates in (DAYS[::-1], DAYS * 2, ["20240231"], []):
            with self.assertRaises(ValueError):
                build_peers([f], None, dates, None)
        with self.assertRaises(ValueError):
            build_peers([f, f], None, DAYS, None)

    def test_report_preserves_denominator_across_display_limit(self):
        inputs = [fund(f"{i:06d}.OF", [1, 1, i]) for i in range(1, 17)]
        inputs.append(fund("000017.OF", [1, None, 200]))
        rows = build_peers(inputs, None, DAYS, "000001.OF")
        for row in rows:
            row["code"], row["symbol"] = row["symbol"], "000001.OF"
        read = peer_analysis(rows, {})
        self.assertTrue(read["truncated"])
        self.assertEqual(read["count"], 17)
        self.assertEqual(read["eligible_count"], 16)
        summary, ranking, firms = read["financial_tables"]
        self.assertEqual(summary["rows"][0][3:6], [17, 16, 1])
        self.assertEqual(len(ranking["rows"]), 12)
        self.assertEqual(ranking["rows"][0][0], "000001.OF")
        self.assertEqual(ranking["rows"][0][-2:], [16, 6.25])
        self.assertEqual(firms["rows"][0][2:], [17, 16, 750, 15])
        with self.assertRaises(ValueError):
            peer_analysis(rows[:4], {})

    def test_incomplete_manager_metadata_and_timing(self):
        schedules = [dict(name="甲", begin_date=DAYS[0], ann_date="20240306"),
                     dict(name="乙", begin_date=DAYS[0], end_date=DAYS[0]),
                     dict(name="丙", begin_date="bad"),
                     dict(name="丁", begin_date=DAYS[0], ann_date=DAYS[0]),
                     dict(name="丁", begin_date=DAYS[0], ann_date=DAYS[0])]
        row, = build_peers([fund("123456.SZ", [1, None, 3], managers=schedules)], None, DAYS, None)
        m, = row["managers"]
        self.assertEqual(m["name"], "丁")
        self.assertEqual(m["coverage_pct"], 100)
        self.assertEqual(m["missing_count"], 1)
        self.assertIsNone(m["product_return_pct"])

    def test_zero_tracking_error_is_not_missing(self):
        rows = build_peers([fund("123456.SZ", [1, 1, 1.1])], INDEX, DAYS, None)
        for key in ("tracking_error_pct", "tracking_deviation_pp", "excess_return_pp"):
            self.assertEqual(rows[0][key], 0)
