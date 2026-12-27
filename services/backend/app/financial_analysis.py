"""ADR-0150. Only fixed formulas on explicitly supplied snapshots, no lookups."""
from collections import defaultdict
from datetime import date
import re

from .quant_metrics import decimal, delta, display

EVENT_ENDPOINTS = frozenset({"disclosure_date", "forecast", "express", "fina_audit", "fina_mainbz"})
_REPORTS = frozenset({"income", "cashflow", "balancesheet", "fina_indicator"})
FINANCIAL_ENDPOINTS = EVENT_ENDPOINTS | _REPORTS
_PRIORITY = {"cashflow": 8, "balancesheet": 7, "fina_indicator": 6, "express": 5,
             "forecast": 4, "disclosure_date": 3, "fina_audit": 2}


def financial_pair_priority(endpoint, symbol, other_endpoint, other_symbol):
    if not symbol or not other_symbol or "ALL" in (symbol, other_symbol):
        return 0
    if symbol != other_symbol:
        return int(endpoint == other_endpoint and endpoint in _REPORTS)
    if "income" in (endpoint, other_endpoint):
        return _PRIORITY.get(other_endpoint if endpoint == "income" else endpoint, 0)
    return 0


def _table(title, headers, rows):
    return dict(title=title, headers=headers.split(), rows=rows[-12:])


def _ratio(num, den, factor=100):
    a, b = decimal(num), decimal(den)
    return display(a*factor/b) if a is not None and b is not None and b > 0 else None


def _days(first, last):
    return (date.fromisoformat(last) - date.fromisoformat(first)).days if first and last else None


def _business(rows):
    # Never add parallel disclosure dimensions, totals, adjustments or currencies.
    if not rows:
        return []
    latest = rows[-1]
    groups = defaultdict(list)
    for item in latest["items"]:
        groups[item["type"], item.get("curr_type") or "未核"].append(item)
    tables = []
    for key, label in (("P","产品"), ("D","地区"), ("I","行业")):
        lines = []
        for (kind, currency), items in sorted(groups.items()):
            if kind != key:
                continue
            totals = [item for item in items if item["bz_item"] in (label, "合计", "总计")]
            total = totals[0].get("bz_sales") if len(totals) == 1 and currency != "未核" else None
            parts = [i for i in items if i not in totals and "调整" not in i["bz_item"]
                     and not re.search("[:：]", i["bz_item"]) and "合计" not in i["bz_item"] and "小计" not in i["bz_item"]]
            parts.sort(key=lambda i: (i.get("bz_sales") is None, -(i.get("bz_sales") or 0), i["bz_item"]))
            for item in parts:
                sales, profit = item.get("bz_sales"), item.get("bz_profit")
                lines.append([latest["end_date"], currency, item["bz_item"], sales, profit,
                              item.get("bz_cost"), _ratio(profit, sales), _ratio(sales, total)])
        if lines:
            tables.append(_table("最新主营" + label + "分项（同币种合计口径）",
                                 "报告期 币种 项目 收入（原币） 利润（原币） 成本（原币） 利润率（%） 收入占比（%）",
                                 lines[:12]))
    return tables


def event_analysis(ep, rows):
    rows = sorted(rows, key=lambda r: r["end_date"])
    if len({r["end_date"] for r in rows}) != len(rows):
        raise ValueError("ambiguous reporting period")
    notes = ["仅列实际观测，按报告期归属，缺失不能证明事件未发生。公告不证明首次可见，数据可能修订。"]
    recent = rows[-12:]
    if ep == "disclosure_date":
        tables = [_table("实际披露减预约日期（自然日）", "报告期 公告日 预约日 实际日 相差天数",
                         [[r["end_date"], r.get("ann_date"), r.get("pre_date"), r.get("actual_date"),
                           _days(r.get("pre_date"), r.get("actual_date"))] for r in recent])]
    elif ep == "forecast":
        notes.append("预告上下限单位为万元，未核实与正式净利润的归属口径，不能当作实际利润。")
        tables = [_table("业绩预告（净利润归属口径待核）", "报告期 公告日 首次公告日 类型 下限（万元） 上限（万元） 变动下限（%） 变动上限（%）",
                         [[r.get(f) for f in ("end_date","ann_date","first_ann_date","type","net_profit_min",
                           "net_profit_max","p_change_min","p_change_max")] for r in recent])]
    elif ep == "express":
        tables = [_table("业绩快报（净利润归属口径待核）", "报告期 公告日 营业收入（元） 营业利润（元） 利润总额（元） 净利润（元） 摊薄ROE（%）",
                         [[r.get(f) for f in ("end_date","ann_date","revenue","operate_profit",
                          "total_profit","n_income","diluted_roe")] for r in recent])]
    elif ep == "fina_audit":
        tables = [_table("财务审计", "报告期 公告日 审计意见 审计费用（元）",
                         [[r["end_date"], r.get("ann_date"), r.get("audit_result"), r.get("audit_fees")] for r in recent])]
    elif ep == "fina_mainbz":
        notes.append("每类只列最新期前十二项，币种分开。只用同类同币种明确合计作分母，剔除合计和调整行，维度不可相加。")
        tables = _business(rows)
    else:
        raise ValueError("unsupported financial event")
    return dict(count=len(rows), date_field="end_date", notes=notes, financial_tables=tables,
                formula_version="finance.v2", latest=rows[-1]["end_date"] if rows else None,
                truncated=len(rows) > (1 if ep == "fina_mainbz" else 12))


def _periods(source):
    rows = source.get("rows")
    if (source.get("state") != "ready" or not rows or source.get("total_rows") != len(rows)
            or source.get("offset", 0) != 0 or source.get("next_offset") is not None
            or not re.fullmatch("[0-9a-f]{64}", str(source.get("data_version")))
            or source.get("integrity", {}).get("status") not in ("observed_only","complete","partial")):
        raise ValueError("full_snapshot_required")
    periods = {}
    for row in rows:
        day = row["end_date"]
        if (row.get("symbol") != source["symbol"] or row.get("ts_code", source["symbol"]) != source["symbol"]
                or not source["start_date"] <= day <= source["end_date"]
                or not re.fullmatch(r"[0-9]{4}(0331|0630|0930|1231)", day)
                or day in periods or row.get("report_type", "1") != "1"):
            raise ValueError("invalid_report_identity")
        periods[day] = row
    return periods


def _dupont(inc, balance, prior):
    # Consolidated YTD net income / average total equity, without annualization.
    profit = decimal(inc.get("n_income"))
    revenue = decimal(inc.get("revenue"))
    def average(key):
        a, b = decimal(prior.get(key)), decimal(balance.get(key))
        return (a+b)/2 if None not in (a,b) and min(a,b)>0 else None
    assets = average("total_assets")
    equity = average("total_hldr_eqy_inc_min_int")
    margin = _ratio(profit, revenue)
    roe = _ratio(profit, equity) if margin is not None and assets is not None else None
    return [margin, _ratio(revenue, assets, 1), _ratio(assets, equity, 1), roe, display(assets), display(equity)]


_PEERS = {
    "income": ("营业收入（元）","revenue","归母净利润（元）","n_income_attr_p"),
    "fina_indicator": ("ROE（%）","roe","ROIC（%）","roic"),
    "cashflow": ("经营现金流（元）","n_cashflow_act","自由现金流（元）","free_cashflow"),
    "balancesheet": ("资产（元）","total_assets","负债（元）","total_liab"),
}


def _peer(ep, a, b, days, metrics=None):
    title1, key1, title2, key2 = metrics or _PEERS[ep]
    def diff(title):
        return "差（百分点）" if "（%）" in title else "差" + title[title.index("（"):]
    head = f"报告期 左{title1} 右{title1} {diff(title1)} 左{title2} 右{title2} {diff(title2)}"
    rows = []
    for day in days:
        row = [day]
        for key in (key1, key2):
            x, y = a[day].get(key), b[day].get(key)
            row.extend([x,y,delta(y,x)])
        rows.append(row)
    return _table("指定公司比较（左减右·行业归属未核）", head, rows)


def _cross(ep, income, other, days):
    lines = []
    for day in days:
        i, r = income[day], other[day]
        published = i.get("f_ann_date") or i.get("ann_date")
        if i.get("comp_type") and r.get("comp_type") and i["comp_type"] != r["comp_type"]:
            raise ValueError("inconsistent_company_type")
        if ep == "cashflow":
            title = "经营现金流对合并净利润（年内累计·净利润冲突不计算）"
            head = "报告期 经营现金流（元） 合并净利润（元） 净现比（%） 现金流减利润（元）"
            cash, profit = r.get("n_cashflow_act"), i.get("n_income")
            agrees = r.get("net_profit") is None or r["net_profit"] == profit
            line = [cash, profit, _ratio(cash, profit) if agrees else None,
                    delta(profit, cash) if agrees else None]
        elif ep == "balancesheet":
            title = "杜邦分解（合并口径·年内累计未年化）"
            head = "报告期 净利率（%） 资产周转（次） 权益乘数（倍） ROE（%） 平均资产（元） 平均权益（元）"
            base = str(int(day[:4])-1) + "1231"
            line = _dupont(i, r, other.get(base, {}))
        elif ep == "fina_indicator":
            title = "归母利润与扣非质量"
            head = "报告期 归母（元） 扣非（元） 扣非占比（%） 归母减扣非（元）"
            profit, core = i.get("n_income_attr_p"), r.get("profit_dedt")
            line = [profit,core,_ratio(core,profit),delta(core,profit)]
        elif ep == "forecast":
            title = "预告与归母参照（口径待核·不判命中）"
            head = "报告期 预告下限（元） 预告上限（元） 归母（元） 归母减下限（元） 归母减上限（元） 预告日 报表公告日"
            lo, hi = (decimal(r.get(k)) for k in ("net_profit_min","net_profit_max"))
            lo, hi = (v*10000 if v is not None else None for v in (lo,hi))
            p = i.get("n_income_attr_p")
            line = [display(lo), display(hi), p, delta(lo,p), delta(hi,p), r.get("ann_date"), published]
        elif ep == "express":
            title = "正式报表减快报"
            head = "报告期 正式营业利润（元） 快报营业利润（元） 差（元） 正式利润总额（元） 快报利润总额（元） 差（元） 快报日 报表公告日"
            line = []
            for key in ("operate_profit","total_profit"):
                x, y = i.get(key), r.get(key)
                line.extend([x,y,delta(y,x)])
            line.extend([r.get("ann_date"),published])
        elif ep == "disclosure_date":
            title = "报表公告日减实际披露日"
            head = "报告期 报表公告日 实际披露日 相差天数"
            line = [published, r.get("actual_date"), _days(r.get("actual_date"),published)]
        elif ep == "fina_audit":
            title = "审计与合并损益"
            head = "报告期 报表公告日 审计公告日 审计意见 合并净利润（元）"
            line = [published, r.get("ann_date"), r.get("audit_result"), i.get("n_income")]
        else:
            raise ValueError("unsupported_financial_pair")
        lines.append([day, *line])
    return _table(title, head, lines)


def compare_financial(left, right):
    ep, other = left["endpoint"], right["endpoint"]
    if not financial_pair_priority(ep, left["symbol"], other, right["symbol"]):
        raise ValueError("unsupported_financial_pair")
    if any(left[k] != right[k] for k in ("start_date","end_date")):
        raise ValueError("different_requested_intervals")
    a,b = _periods(left),_periods(right)
    days = sorted(a.keys() & b.keys())
    if not days:
        raise ValueError("no_overlapping_periods")
    def primary(selected):
        if ep == other:
            return _peer(ep, a, b, selected)
        return _cross(other, a, b, selected) if ep == "income" else _cross(ep, b, a, selected)

    tables = [primary(days)]
    annual = [day for day in days if day.endswith("1231")]
    if annual and annual[0] < days[-12:][0]:
        extra = primary(annual)
        extra["title"] += "（年报）"
        tables.append(extra)
    if ep == other == "fina_indicator":
        selected = sorted(set(annual + [days[-1]]))
        for metrics in (("净利率（%）","netprofit_margin","扣非ROE（%）","roe_dt"),
                        ("资产周转（次）","assets_turn","负债率（%）","debt_to_assets"),
                        ("流动比率（倍）","current_ratio","速动比率（倍）","quick_ratio")):
            if any(x[d].get(k) is not None for x in (a,b) for d in selected for k in metrics[1::2]):
                tab = _peer(ep, a, b, selected, metrics)
                tab["title"] = "年报与末个共同报告期（左减右）"
                tables.append(tab)
    return dict(financial_tables=tables, formula_version="finance.v2", matched_count=len(days),
                unmatched_left=len(a)-len(days), unmatched_right=len(b)-len(days),
                basis="仅配对相同报告期，最多展示最近十二期。各表独立选版，修订口径可能不同，不证明当时可见。")


_REPORT_TABLES = {
    "fina_indicator": (
        ("资本回报与盈利质量", "ROE（%） 加权ROE（%） 扣非ROE（%） ROIC（%） ROA（%） 扣非净利润（元） 非经常损益（元） 扣非同比（%）",
         "roe roe_waa roe_dt roic roa profit_dedt extra_item dt_netprofit_yoy"),
        ("周转与偿债能力", "应收周转（次） 资产周转（次） 杜邦权益乘数（倍） 流动比率（倍） 速动比率（倍） 现金比率（倍） 经营现金流与负债比（倍）",
         "ar_turn assets_turn dp_assets_to_eqt current_ratio quick_ratio cash_ratio ocf_to_debt"),
        ("单季指标", "单季ROE（%） 单季扣非ROE（%） 经营现金流收入比（%） 营收同比（%） 营业利润环比（%）",
         "q_roe q_dt_roe q_ocf_to_sales q_sales_yoy q_op_qoq"),
        ("利润与负债", "EBIT（元） EBITDA（元） 带息债务（元） 净债务（元） 每股经营现金流（元/股）",
         "ebit ebitda interestdebt netdebt ocfps"),
    ),
    "income": (
        ("单季及滚动利润", "单季营收（元） 单季营收同比（%） 单季归母（元） 单季归母同比（%） 归母TTM（元） 归母TTM同比（%）",
         "revenue_single_quarter revenue_single_quarter_yoy_pct n_income_attr_p_single_quarter "
         "n_income_attr_p_single_quarter_yoy_pct n_income_attr_p_ttm n_income_attr_p_ttm_yoy_pct"),
        ("累计利润和费用", "毛利率（%） 净利率（%） 研发占营收（%） 销售费用（元） 管理费用（元） 财务费用（元） 研发费用（元）",
         "gross_margin_pct net_profit_margin_pct rd_ratio_pct sell_exp admin_exp fin_exp rd_exp"),
    ),
    "balancesheet": (
        ("资产负债结构", "负债率（%） 流动资产（元） 流动负债（元） 应收（元） 存货（元） 商誉（元） 短期借款（元） 长期借款（元）",
         "debt_assets_pct total_cur_assets total_cur_liab accounts_receiv inventories goodwill st_borr lt_borr"),
    ),
    "cashflow": (
        ("经营现金流与利润（现金流量表口径）", "经营净额（元） 净利润（元） 净现比（%） 购建长期资产付现（元） 经营净额减购建付现（元）",
         "n_cashflow_act net_profit cash_conversion_pct c_pay_acq_const_fiolta cash_after_capex"),
        ("单季和滚动现金流", "单季经营净额（元） 单季经营净额同比（%） 单季净利润（元） 单季净现比（%） 经营净额TTM（元）",
         "n_cashflow_act_single_quarter n_cashflow_act_single_quarter_yoy_pct net_profit_single_quarter "
         "single_cash_conversion_pct n_cashflow_act_ttm"),
    ),
}


def report_tables(ep, rows):
    result = []
    for title, headers, keys in _REPORT_TABLES[ep]:
        fields = keys.split()
        if any(r.get(k) is not None for r in rows for k in fields):
            result.append(_table(title, "报告期 " + headers,
                                 [[r["end_date"], *(r.get(k) for k in fields)] for r in rows]))
    return result
