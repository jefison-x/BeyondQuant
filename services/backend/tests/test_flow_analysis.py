"""Numerical and projection invariants for the ADR-0151 bounded tables."""
import json
import re
import unittest

from app.flow_analysis import flow_analysis


def row(day=1, **fields):
    return dict(date=f"202301{day:02}", **fields)


def tables(endpoint, *rows):
    return [item["rows"] for item in flow_analysis(endpoint, rows)["financial_tables"]]


class FlowTests(unittest.TestCase):
    def test_moneyflow_missing_not_zero_and_decimal(self):
        rows = (row(2, net_mf_amount=0.2), row(net_mf_amount=0.1, buy_lg_amount=0.18,
                sell_lg_amount=0.06, buy_elg_amount=0.05, sell_elg_amount=0.15))
        summary, recent = tables("moneyflow", *rows)[:2]
        self.assertEqual(summary[0][1:4], [2, 0, 0.3])
        self.assertEqual(summary[1][1:4], [1, 1, 0.02])
        self.assertEqual(recent[0][0], "20230101")
        self.assertIsNone(recent[-1][-1])

    def test_no_implicit_extrapolation_or_pooling(self):
        for rows in ((row(), row()), (row(symbol="a"), row(2, symbol="b"))):
            with self.assertRaises(ValueError):
                flow_analysis("margin", rows)
        with self.assertRaises(ValueError):
            flow_analysis("sql", [])

    def test_margin_balance_and_flows_separate(self):
        for ep in ["margin", "margin_detail"]:
            balance, flows, recent = tables(ep, row(rzye=22, rqye=4, rzmre=2, rzche=5),
                                            row(3, rzye=24, rqye=1, rzmre=1, rzche=4))
            self.assertEqual(balance[0][3:6], [22, 24, 2])
            self.assertEqual(flows[0][3], -6)
            self.assertIsNone(recent[-1][-1])

    def test_block_multi_row_vwap(self):
        summary = tables("block_trade", row(vol=2, amount=12), row(vol=1, amount=3))[0]
        self.assertEqual(summary[0][-3:], [3, 15, 5])
        self.assertIsNone(tables("block_trade", row(vol=0, amount=13))[0][0][-1])

    def test_holder_concentration_and_ambiguity(self):
        rows = [row(hold_ratio=i, holder_id=str(i), ann_date="20230405") for i in range(1, 11)]
        recent = tables("top10_holders", *rows)[-1][0]
        self.assertIn(55, recent)
        for bad in (rows[:-1], rows+rows[:1], rows[:-1]+rows[:1]):
            self.assertNotIn(55, tables("top10_holders", *bad)[-1][0])

    def test_entire_range_used_even_when_evidence_is_bounded(self):
        rows = [row(i, net_mf_amount=i) for i in range(1, 21)]
        data = flow_analysis("moneyflow", rows)
        self.assertTrue(data["truncated"])
        self.assertEqual(data["financial_tables"][0]["rows"][0][3], 210)
        self.assertEqual(len(data["financial_tables"][1]["rows"]), 12)

    def test_safe_output_for_all_contracts(self):
        for ep in ("moneyflow margin margin_detail block_trade top_list top_inst moneyflow_hsgt hk_hold "
                   "stk_holdernumber top10_holders pledge_stat pledge_detail share_float stk_holdertrade repurchase").split():
            self.assertEqual(tables(ep), [])
            values = flow_analysis(ep, [row(holder_name="unsafe", proc="unsafe", exalter="unsafe")])
            self.assertNotIn("unsafe", json.dumps(values, allow_nan=False))
            self.assertTrue(0 < len(values["financial_tables"]) <= 5)
            for table in values["financial_tables"]:
                self.assertTrue(0 < len(table["headers"]) <= 10)
                for token in (table["title"], *table["headers"]):
                    self.assertTrue(re.fullmatch(r"[一-鿿A-Za-z0-9 %％（）/，、：·+−－_.()—-]{1,90}", token), token)
                for line in table["rows"]:
                    self.assertEqual(len(line), len(table["headers"]))

    def test_cash_flow_peak_ties_and_year_split(self):
        rows = [row(i, net_mf_amount=0) for i in range(1, 5)] + [dict(date="20240101", net_mf_amount=10)]
        summary, _, peaks, years = tables("moneyflow", *rows)
        self.assertEqual(summary[0][6:8], ["20230101", 0])
        self.assertEqual(peaks[0][2:], ["20240101", 10, 2, 4, 2, 1])
        self.assertEqual(years[0][2:], [4, 4, 0, 0, None])
        self.assertEqual(years[1][2:], [1, 1, 10, 0, None])

    def test_hsgt_disclosure_break(self):
        snapshots = [dict(date="20240816", north_money=-3), dict(date="20240819", north_money=550)]
        before, _, after, _ = tables("moneyflow_hsgt", *snapshots)
        self.assertEqual(before[0][3], -3)
        self.assertEqual(after[0][3], 550)
        self.assertIsNone(after[1][3])
        levels, _ = tables("hk_hold", row(vol=100, ratio=0.5), row(4, vol=40, ratio=0.2))
        self.assertEqual(levels[1][5], -0.3)

    def test_no_double_counting_leaderboard_reasons_or_seats(self):
        records = [row(net_amount=-20), row(net_amount=-20), row(2, net_amount=12)]
        self.assertEqual(tables("top_list", *records)[0][0][1:], [3, 2, 3, "20230101", -20])
        seats = [row(is_institution=False, net_buy=100), row(is_institution=True, net_buy=4)]
        self.assertEqual(tables("top_inst", *seats)[0][1][1:], [1, 1, 1, "20230101", 4])

    def test_balance_quantity_not_confused_with_turnover(self):
        rows = [row(1, rqyl=100, rqmcl=30, rqchl=5), row(2, rqyl=70, rqmcl=10, rqchl=30)]
        result = tables("margin_detail", *rows)
        self.assertEqual(result[3][2][3], 5)
        self.assertEqual(result[4][-1][1:], [70, 10, 30, -20])

    def test_holder_latest_announcement_or_ambiguous(self):
        rows = [row(holder_num=100, ann_date="20230104"), row(holder_num=150, ann_date="20230105"),
                row(3, holder_num=120, ann_date="20230106")]
        self.assertEqual(tables("stk_holdernumber", *rows)[1][1][1:], [120, "20230106", -30, -20])
        self.assertIsNone(tables("stk_holdernumber", *rows, rows[-1])[1][1][1])

    def test_pledge_status_and_individual_event_size_never_summed(self):
        changes, _ = tables("pledge_stat", row(pledge_ratio=3), row(2, pledge_ratio=5))
        self.assertEqual(changes[0][5], 2)
        stats, lines = tables("pledge_detail", row(pledge_amount=500, is_release="1"), row(pledge_amount=300))
        self.assertEqual(stats[0][-1], 500)
        self.assertEqual(lines[0][2], "已解押")
        self.assertEqual(tables("share_float", row(float_share=4500), row(float_share=5000))[0][0][-1], 5000)

    def test_repurchases_not_cumulative_or_imputed(self):
        stats, lines = tables("repurchase", row(proc="预案", amount=1000, vol=20),
                             row(2, proc="完成", amount=750, vol=25))
        self.assertEqual(len(stats), 2)
        self.assertIsNone(lines[0][-1])
        self.assertEqual(lines[1][-1], 30)

    def test_holder_trade_actual_direction(self):
        summary, _ = tables("stk_holdertrade", row(in_de="DE", change_vol=120),
                            row(in_de="IN", change_vol=50), row(in_de=None, change_vol=400))
        self.assertEqual(summary[0][1:4], [2, 1, -70])
