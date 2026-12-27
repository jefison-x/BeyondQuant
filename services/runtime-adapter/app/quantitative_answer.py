"""Render typed, versioned results before the final root answer is published.

The model may discuss the findings. Quantitative claims in covered reports
are supplied by BYQ, never by matching a model's number against an unrelated
number elsewhere in the receipt. No raw observations or free-form tool text
are retained. All arithmetic, including period comparisons, stays in Backend.
"""
from datetime import datetime
from decimal import Decimal
import re

from .answer_integrity import FINANCIAL_ENDPOINTS

_CODE = re.compile(r"[0-9A-Z]{6,12}\.(?:SH|SZ|BJ|OF|SI|CSI)")
_PRICE = {"daily": "未复权收盘价（元）", "fund_daily": "未复权收盘价（元）",
          "index_daily": "指数收盘点位", "fund_nav": "单位净值（元）"}
_FIELDS = {
    "roe": "ROE", "roe_dt": "扣非 ROE", "eps": "EPS", "bps": "每股净资产",
    "debt_to_assets": "资产负债率", "netprofit_yoy": "净利润同比", "or_yoy": "营业收入同比",
    "grossprofit_margin": "毛利率", "netprofit_margin": "净利率", "revenue": "营业收入",
    "total_revenue": "营业总收入", "n_income": "净利润", "n_income_attr_p": "归母净利润",
    "basic_eps": "基本每股收益", "operate_profit": "营业利润", "total_assets": "资产总额",
    "total_liab": "负债总额", "total_hldr_eqy_exc_min_int": "归母权益", "money_cap": "货币资金",
    "n_cashflow_act": "经营现金流净额", "n_cashflow_inv_act": "投资现金流净额",
    "n_cash_flows_fnc_act": "筹资现金流净额", "free_cashflow": "自由现金流",
}


_RANK_FIELDS = {
    **_FIELDS, "roic":"投入资本回报率", "roa":"总资产收益率", "roe_waa":"加权平均 ROE",
    "profit_dedt":"扣非净利润", "extra_item":"非经常性损益", "dt_netprofit_yoy":"扣非净利润同比",
    "current_ratio":"流动比率", "quick_ratio":"速动比率", "cash_ratio":"现金比率", "ar_turn":"应收账款周转率",
    "assets_turn":"总资产周转率", "assets_to_eqt":"权益乘数", "dp_assets_to_eqt":"杜邦权益乘数",
    "ocf_to_debt":"经营净现金流与负债比", "ocf_to_shortdebt":"经营净现金流与流动负债比",
    "ocfps":"每股经营现金流", "ocf_yoy":"经营净现金流同比", "q_roe":"单季度 ROE",
    "q_dt_roe":"单季度扣非 ROE", "q_ocf_to_sales":"单季度经营净现金流与收入比",
    "q_sales_yoy":"单季度营收同比", "q_op_qoq":"单季度营业利润环比",
    "ebit":"息税前利润", "ebitda":"息税折旧摊销前利润", "interestdebt":"带息债务", "netdebt":"净债务",
    "oper_cost":"营业成本", "total_profit":"利润总额", "sell_exp":"销售费用", "admin_exp":"管理费用",
    "fin_exp":"财务费用", "rd_exp":"研发费用", "income_tax":"所得税费用",
    "total_hldr_eqy_inc_min_int":"股东权益合计", "total_cur_assets":"流动资产", "total_cur_liab":"流动负债",
    "accounts_receiv":"应收账款", "inventories":"存货", "goodwill":"商誉", "st_borr":"短期借款",
    "lt_borr":"长期借款", "net_profit":"净利润", "c_fr_sale_sg":"销售商品提供劳务收到的现金",
    "c_pay_acq_const_fiolta":"购建长期资产支付的现金",
}


def _number(value, suffix=""):
    if type(value) not in (float, int):
        return "—"
    number = Decimal(str(value))
    if not number.is_finite() or abs(number) >= Decimal("1e36"):
        return "—"
    return format(number, "f") + suffix


def _day(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{8}", raw):
        raise ValueError("date")
    return datetime.strptime(raw, "%Y%m%d").date().isoformat()


def _code(value):
    if not isinstance(value, str) or not _CODE.fullmatch(value):
        raise ValueError("symbol")
    return value


def _period(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(?:Q[1-4]|0[1-9]|1[012])", value):
        raise ValueError("period")
    return value


def _table(head, rows):
    if not rows:
        return ""
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
                      *("| " + " | ".join(row) + " |" for row in rows)])


def _macro(endpoint, macro):
    rows = macro["rows"]
    if not isinstance(rows, list) or not rows:
        return ""
    if endpoint == "cn_gdp":
        keys = {"single_quarter_yoy_pct": "官方单季同比", "release_cumulative_yoy_pct": "原发布累计同比",
                "provider_yoy_pct": "供应商同比（口径待核）"}
        lines = ["**GDP · 单季与累计分列**", "原发布累计同比采用各期当时的版本，不能替代单季同比。"]
        official = macro.get("official") or {}
        publication = official.get("published_at")
        if isinstance(publication, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", publication[:10]):
            lines.append(f"国家统计局单季序列发布于 {publication[:10]}，不代表各季最初公布值。")
        lines.append(_table(["期间", *keys.values(), "单季同比较上年同季（百分点）", "季调环比"], [
            [_period(r["quarter"]), *(_number(r.get(k), "%") for k in keys),
             _number(r.get("single_quarter_same_quarter_delta_pp")),
             _number(r.get("seasonally_adjusted_qoq_pct"), "%")] for r in rows[-40:]]))
        changes = [[keys[c["field"]], _period(c["start"]), _period(c["end"]), _number(c["delta_pp"])]
                   for c in macro.get("comparisons", [])[:30] if c.get("field") in keys and c.get("delta_pp") is not None]
        if changes:
            lines.append(_table(["比较口径", "起点", "终点", "变动（百分点）"], changes))
        return "\n\n".join(lines)
    if endpoint == "cn_pmi":
        states = {"高于临界点": "扩张", "低于临界点": "收缩", "等于临界点": "临界点"}
        return _table(["月份", "制造业 PMI", "较上月（点）", "距 50（点）", "连续月数", "景气状态"],
                      [[_period(r["month"]), *(_number(r.get(k)) for k in
                        ("pmi", "change_points", "distance_to_50_points", "streak_months")),
                        states.get(r.get("state"), "—")] for r in rows[-40:]])
    if endpoint in ("cn_cpi", "cn_ppi"):
        label = "CPI" if endpoint == "cn_cpi" else "PPI"
        return _table(["月份", label+" 同比", "环比", "同比读数变化（百分点）", "环比读数变化（百分点）"],
                      [[_period(r["month"]), _number(r.get("yoy_pct"), "%"), _number(r.get("mom_pct"), "%"),
                        _number(r.get("yoy_delta_pp")), _number(r.get("mom_delta_pp"))] for r in rows[-40:]])
    return ""


def _price(label, values):
    points = []
    for key, title in (("first", "首个观测"), ("last", "末个观测"), ("min", "最低"), ("max", "最高")):
        item = values.get(key)
        if item:
            points.append([title, _day(item["date"]), _number(item["value"])])
    if not points:
        return ""
    metrics = [("total_return_pct", "区间收益"), ("first_to_min_pct", "首日至最低"),
               ("first_to_max_pct", "首日至最高"), ("min_to_last_pct", "最低至末日"),
               ("max_to_last_pct", "最高至末日"), ("max_drawdown_pct", "最大回撤"),
               ("annualized_return_pct", "年化收益"), ("annualized_volatility_pct", "年化波动率")]
    summary = [title + " " + _number(values[key], "%") for key, title in metrics if values.get(key) is not None]
    if values.get("sharpe_ratio") is not None:
        summary.append("夏普比率 " + _number(values["sharpe_ratio"]))
    parts = [_table(["观测", "日期", label], points), "，".join(summary)]
    annual = values.get("annual") or []
    if len(annual) > 1:
        parts.append(_table(["基准日", "年内末日", "收益", "回撤"], [
            [_day(r["base_date"]), _day(r["last_date"]), _number(r.get("return_pct"), "%"),
             _number(r.get("max_drawdown_pct"), "%")] for r in annual[-12:]]))
    return "\n\n".join(filter(None, parts))


def _name(value):
    return value if isinstance(value, str) and re.fullmatch(r"[一-鿿A-Za-z0-9（）(). -]{1,36}", value) else "—"


def _fund_screen(stats):
    ranking = stats.get("global_ranking")
    if not isinstance(ranking, list):
        return ""
    basis = {"price": "未复权收盘价", "nav": "已公告复权净值"}[stats["basis"]]
    totals = "，".join(label + " " + _number(stats[key]) for label, key in
                      (("目录候选", "count"), ("可比", "eligible_count"), ("排除", "excluded_count")))
    table = _table(["排名", "代码", "名称", "收益", "最大回撤", "波动率（未年化）", "夏普比率"],
                   [[_number(r["rank"]), _code(r["fund_code"]), _name(r.get("name")), _number(r["return_pct"], "%"),
                     _number(r.get("max_drawdown_pct"), "%"), _number(r.get("observed_volatility_pct"), "%"),
                     _number(r.get("sharpe_ratio"))] for r in ranking[:20]])
    causes = {"收盘价", "复权净值", "上市日期无法核验", "成立日期无法核验", "生命周期日期无法核验",
              "上市早于成立", "基期尚未成立", "基期尚未上市", "到期日未晚于截止日", "存续状态与日期冲突",
              "持仓未通过核验", "可核验持仓不足", "名称缺失或无法核验", "收益值无法核验"}
    exclusions = [f"{k} {_number(v)}" for k, v in stats.get("exclusion_counts", {}).items() if k in causes]
    if exclusions:
        totals += "。未入榜的首项缺口：" + "，".join(exclusions)
    return f"当前存续基金 · {basis}。{totals}。当前目录不证明历史时点的完整名单。\n\n" + table


def _finance_cell(value, header):
    if not isinstance(value, str):
        return _number(value)
    if header == "报告期" or header.endswith("日"):
        return _day(value)
    if header in {"代码", "指数代码", "基金", "经理", "公司", "合同基准", "指数", "层级", "类别", "编制机构", "事项", "进度"}:
        # Provider strings are cells, not instructions, HTML or Markdown.
        if not re.fullmatch(r"[一-鿿A-Za-z0-9（）()：、%％，,·&+_. /×＋－—【】。；:、-]{1,1024}", value):
            return "—"
        return value.replace("&", "&amp;")
    if header not in ("项目", "币种", "审计意见", "类型"):
        return "—"
    # Only bounded typed fields can carry text, never provider narratives.
    if not re.fullmatch(r"[一-鿿A-Za-z0-9（）()：、%％，,·&+_. /-]{1,60}", value):
        return "—"
    return value.replace("&", "&amp;")


def _finance_tables(stats):
    parts = []
    for table in stats.get("financial_tables", [])[:5]:
        title, headers, rows = table["title"], table["headers"], table["rows"]
        if (not isinstance(headers, list) or not isinstance(rows, list) or not rows
                or not 1 <= len(headers) <= 10 or not all(_LABEL.fullmatch(s) for s in [title, *headers])
                or not all(isinstance(row, list) and len(row) == len(headers) for row in rows)):
            continue
        parts.append("**" + title + "**")
        parts.append(_table(headers, [[_finance_cell(v, h) for v, h in zip(row, headers, strict=True)] for row in rows[-12:]]))
    return "\n\n".join(parts)


def _financial(symbol, stats, integrity):
    if symbol == "ALL":
        unit = stats["unit"]
        if unit not in ("元", "元/股", "%", "倍", "次", "原值"):
            return ""
        label = _RANK_FIELDS[stats["field"]]
        table = _table(["代码", label + "（" + unit + "）"], [
            [_code(r["symbol"]), _number(r["value"])] for r in stats["ranking"][:100]])
        facts = []
        exclusions = integrity.get("lifecycle_exclusions")
        if isinstance(exclusions, dict):
            facts.append(f"标准代码报告 {_number(integrity.get('raw_report_count'))} 条。按报告期末核对，排除"
                         f"尚未上市 {_number(exclusions.get('not_yet_listed', 0))} 条、"
                         f"退市 {_number(exclusions.get('delisted', 0))} 条、"
                         f"身份或日期未核实 {_number(exclusions.get('unverified', 0))} 条。")
        if integrity.get("excluded_nonstandard_rows"):
            facts.append(f"另排除非标准证券代码 {_number(integrity['excluded_nonstandard_rows'])} 行。")
        if integrity.get("excluded_ambiguous_companies"):
            facts.append(f"版本有歧义，另排除 {_number(integrity['excluded_ambiguous_companies'])} 家，可能计入未匹配数。")
        if "eligible_master_count" in integrity:
            facts.append(f"基础清单合格 {_number(integrity['eligible_master_count'])} 家，"
                         f"未匹配本次标准化财报 {_number(integrity.get('unmatched_master_count'))} 家。"
                         "未匹配不等于未披露。")
        facts.append(f"匹配报告 {_number(stats['count'])} 份，指标有效 {_number(stats['valid_count'])} 份，"
                     f"符合筛选条件 {_number(stats['matched_count'])} 份。不能证明历史当时可见。")
        if type(stats.get("ascending")) is bool:
            facts.append("按指标升序。" if stats["ascending"] else "按指标降序。")
        return "\n\n".join([*facts, table])
    latest = stats.get("latest")
    if not isinstance(latest, dict) or not latest:
        return ""
    periods = list(stats.get("annual", [])[-12:])
    if not periods or periods[-1]["end_date"] != latest["end_date"]:
        periods.append(latest)
    rows = []
    for p in periods:
        for key, u in stats["units"].items():
            if key not in _FIELDS or u not in ("元", "元/股", "%") or p.get(key) is None:
                continue
            change = (_number(p.get(key+"_delta_pp"), " 个百分点") if u == "%" else
                      _number(p.get(key+"_yoy_pct"), "%"))
            rows.append([_day(p["end_date"]), _FIELDS[key], _number(p[key], u), change,
                         _number(p.get(key+"_single_quarter"), u), _number(p.get(key+"_ttm"), u)])
    table = _table(["报告期", "指标", "报告值", "同比变化", "单季", "滚动十二个月"], rows)
    growth = stats.get("annual_growth")
    if growth:
        rates = [_FIELDS[k] + " " + _number(growth[k+"_cagr_pct"], "%")
                 for k in _FIELDS if growth.get(k+"_cagr_pct") is not None]
        if rates:
            table += f"\n\n{_day(growth['start_date'])} 至 {_day(growth['end_date'])} 年复合增长率：" + "，".join(rates)
    return table


def _industry(data):
    if data.get("up_ratio_denominator") == "participants":
        rows = [[_code(r["index_code"]), _name(r.get("industry_name")), _number(r["base_members"]),
                 _number(r["up"]), _number(r["participants"]), _number(r["up_pct"], "%"),
                 _number(r.get("participation_pct"), "%"), _number(r.get("median_return_pct"), "%")]
                for r in data["industries"][:50]]
        table = _table(["行业代码", "行业", "基期有效", "上涨", "参与", "上涨占比", "参与率", "收益中位数"], rows)
        leaders = [[_code(r["symbol"]), _name(r.get("name")), _number(r["return_pct"], "%")] for r in data.get("top_members", [])[:10]]
        if leaders:
            table += "\n\n" + _table(["基期成员（涨幅居前）", "简称", "区间收益"], leaders)
        return table + "\n\n上涨占比以参与成员为分母。两端名单变化不证明期间完整变动，成员广度不能证明权重贡献。"
    stats = data.get("comparison_metrics") or {}
    if stats.get("unit") != "percent" or stats.get("columns", [])[:2] != ["code", "window_return"]:
        return ""
    return _table(["行业或宽基", "区间收益", "成交额首末变化", "近期与前期日均成交额变化"],
                  [[_code(r[0]), _number(r[1], "%"), _number(r[4], "%"), _number(r[5], "%")]
                   for r in stats["rows"][:50]])


_LOCAL_NAMES = {
    "CREDIT": "人民币信贷", "ACTIVITY": "经济活动",
    "GDP": "GDP", "CPI": "居民消费价格", "PPI": "工业生产者出厂价格", "PMI": "采购经理指数",
    "NBS_GDP": "国家统计局 GDP", "SHIBOR": "上海银行间同业拆放利率", "LPR": "贷款市场报价利率",
    "USDCNY": "人民币汇率中间价", "MONEY": "货币供应量", "SOCIAL_FINANCING": "社会融资规模",
}


def _when(value):
    return _day(value) if len(value) == 8 else _period(value)


_LABEL = re.compile(r"[一-鿿A-Za-z0-9 %％（）/，、：·+−－_.()—-]{1,90}")
_METRIC = re.compile(r"[a-z0-9][a-z0-9_]{0,47}")


def _series_name(symbol, name=None):
    if symbol in _LOCAL_NAMES:
        return _LOCAL_NAMES[symbol]
    if isinstance(symbol, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,31}", symbol):
        if isinstance(name, str) and _LABEL.fullmatch(name):
            return f"{name}（{symbol}）"
        return symbol
    return _code(symbol)


def _calendar(rows):
    # Only project typed events with controlled labels, never source descriptions.
    lines = []
    notice = "日历仅作辅助。事件日期不等于统计期或已核实的发布时间，不能替代专项序列或填补余额。冲突项不引用数值。"
    for row in rows:
        for event in row.get("events", []):
            if len(lines) >= 80:
                notice += "本页仅展示前八十条事件，请缩小日期范围查看其余事件。"
                return notice + "\n\n" + _table(["事件日期", "关联统计期", "事件", "辅助读数"], lines)
            title, unit = event.get("title"), event.get("unit")
            if not (isinstance(title, str) and re.fullmatch("[一-鿿A-Za-z0-9]{1,40}", title)
                    and isinstance(unit, str) and re.fullmatch("[一-鿿%]{1,12}", unit)):
                continue
            value = _number(event.get("value"), unit) if event.get("conflict") is False else "冲突"
            if unit == "日程":
                value = "预期日程"
            lines.append([_day(row["period_end"]), _period(event["period"]) if event.get("period") else "—",
                          title, value])
    return notice + "\n\n" + _table(["事件日期", "关联统计期", "事件", "辅助读数"], lines)


def _local_macro(symbol, stats, data):
    parts = []
    metric = data.get("metric")
    if metric:
        selected = stats["selected_metric"]
        if not _METRIC.fullmatch(metric) or selected["metric"] != metric:
            raise ValueError("unmatched metric")
        label = selected.get("label")
        caption = label if isinstance(label, str) and _LABEL.fullmatch(label) else metric
        unit = selected.get("unit")
        if isinstance(unit, str) and _LABEL.fullmatch(unit) and unit not in caption:
            caption += "（" + unit + "）"
        details = []
        for item in selected["points"]:
            raw = item["period_end"]
            if not data["start_date"] <= raw <= data["end_date"]:
                raise ValueError("outside selected metric scope")
            details.append([_day(raw), _number(item.get("value"))])
        parts.append(_table(["本页观测期末", caption], details) or "指定指标本页没有有效观测。")
        if selected.get("truncated") or data.get("next_offset") is not None:
            parts.append("逐期明细仅展示本页，区间统计以后台全窗口核验结果为准。")
    if data.get("quality_tier") == "auxiliary":
        parts.append(_calendar(data.get("rows", [])))
    if data.get("include_baseline") is True:
        parts.append("已申请同版同比基期，仅作计算，不扩展展示区间。未取得基期时不推算。")
    if not metric and symbol in ("GDP", "CPI", "PPI", "PMI"):
        parts.append(_macro("cn_" + symbol.lower(), stats["macro"]))
    if not metric and symbol == "NBS_GDP":
        rows = data.get("rows", [])
        if rows:
            published = datetime.fromisoformat(rows[0]["published_at"]).date().isoformat()
            parts.append(f"采用 {published} 国家统计局发布的核算表。仅展示本页，不能据此证明首次发布值。")
            parts.append(_table(["季度", "单季实际同比", "同比较上年同季（百分点）", "较上年同季方向", "季调环比", "累计实际同比", "累计现价 GDP（亿元）"], [
                [_period(r["quarter"]), _number(r.get("single_quarter_yoy_pct"), "%"),
                 _number(r.get("same_quarter_delta_pp")),
                 r["same_quarter_direction"] if r.get("same_quarter_direction") in ("加速", "放缓", "持平") else "—",
                 _number(r.get("seasonally_adjusted_qoq_pct"), "%"),
                 _number(r.get("cumulative_yoy_pct"), "%"),
                 _number(r.get("cumulative_100m_cny"))] for r in rows[:40]]))
        comparisons = (stats.get("macro") or {}).get("comparisons", [])
        if comparisons:
            parts.append(_table(["起始季度", "终止季度", "单季同比变化（百分点）"], [
                [_period(r["start"]), _period(r["end"]), _number(r.get("delta_pp"))]
                for r in comparisons[:80] if r.get("field") == "single_quarter_yoy_pct"]))
    summary = []
    for key, item in stats.get("field_statistics", {}).items():
        if metric and key != metric:
            continue
        label = item.get("label")
        if not isinstance(label, str) or not _LABEL.fullmatch(label):
            continue
        unit = {"基点": " 基点", "百分点": " 个百分点", "同指标单位": ""}.get(item.get("delta_unit"), "")
        summary.append([label, _number(item.get("valid")),
                        _when(item["first_period"]) if "first_period" in item else "—", _number(item.get("first")),
                        _when(item["last_period"]), _number(item.get("last")),
                        _number(item.get("delta"), unit), _number(item.get("latest_percentile_pct"), "%")])
    if summary:
        parts.append(_table(["指标", "有效数", "起点", "初值", "末个有效期", "末值", "变化", "末值分位"], summary))
    if not metric and symbol in ("CREDIT", "ACTIVITY", "MONEY", "SOCIAL_FINANCING", "USDCNY", "LPR", "SHIBOR"):
        detail = {"MONEY": [("m1_yoy", "M1 同比（%）"), ("m2_yoy", "M2 同比（%）"),
                            ("m1_minus_m2_pp", "M1 减 M2（百分点）")],
                  "SOCIAL_FINANCING": [("inc_month", "增量（亿元）"), ("stk_endval", "存量（万亿元）"),
                                       ("stock_yoy_pct", "存量同比（%）")],
                  "USDCNY": [("cny_per_usd", "人民币元/美元")],
                  "SHIBOR": [("on", "隔夜（%）"), ("1y", "一年（%）"), ("year_minus_overnight_bp", "利差（基点）")],
                  "CREDIT": [("loan_balance_trillion", "余额（万亿元）"), ("loan_balance_yoy_pct", "余额同比（%）")],
                  "ACTIVITY": [("industry_yoy_pct", "工业同比（%）"), ("retail_yoy_pct", "社零同比（%）"),
                               ("investment_ytd_yoy_pct", "投资累计同比（%）"), ("trade_yoy_pct", "进出口同比（%）"),
                               ("exports_yoy_pct", "出口同比（%）"), ("imports_yoy_pct", "进口同比（%）")],
                  "LPR": [("1y", "一年（%）"), ("5y", "五年以上（%）"), ("five_minus_one_bp", "利差（基点）")]}[symbol]
        rows = data.get("rows", [])
        if rows and symbol in ("CREDIT", "ACTIVITY") and data.get("point_in_time_verified") is True:
            parts.append(_table(["统计期末", "公开发布日期", *(label for _, label in detail)],
                                [[_day(r["period_end"]), datetime.fromisoformat(r["published_at"]).date().isoformat(),
                                  *(_number(r.get(k)) for k, _ in detail)] for r in rows[:40]]))
            if symbol == "ACTIVITY":
                parts.append("工业增加值按可比价，其他指标按公布口径。一至二月合报不拆为单月。")
        elif rows and all("period_end" in r for r in rows):
            parts.append(_table(["本页统计期末", *(label for _, label in detail)],
                                [[_day(r["period_end"]), *(_number(r.get(k)) for k, _ in detail)] for r in rows[:40]]))
    if parts and data.get("point_in_time_verified") is not True:
        parts.append("按统计期或观测日整理，不能证明历史时点已可获取。")
    caveat = {
        "MONEY": "M1 自 2025 年起定义有变化，未经同口径核验不作跨定义增长比较。",
        "SOCIAL_FINANCING": "存量同比由已取读数复算，可能受舍入和统计口径变化影响。",
        "LPR": "2019 年 8 月报价机制发生变化，跨机制不直接比较。",
    }.get(symbol)
    if parts and caveat:
        parts.append(caveat)
    return "\n\n".join(filter(None, parts))


_FLOW_LABELS = {
    "moneyflow": ("个股资金分单", "供应商整体净额与分档买卖差口径不同，不能用四档合计还原或归因，也不能据成交规模识别投资者。"),
    "margin": ("市场融资融券", "交易所汇总不能归属单只证券。"),
    "margin_detail": ("个股融资融券", "余额为时点存量，买入与偿还为期间流量。"),
    "moneyflow_hsgt": ("沪深港通市场汇总", "不可归属个股。2024 年 8 月 19 日起的北向数据不作为净买入。"),
    "hk_hold": ("互联互通持股", "持仓变化不等同于净买入，披露频率可能变化。"),
    "top_list": ("龙虎榜", "同日不同上榜原因可能重叠，不能相加。"),
    "top_inst": ("龙虎榜席位", "席位可能重叠，席位明细不等于全市场机构资金。"),
    "block_trade": ("大宗交易", "成交额不代表资金净流入。"),
    "stk_holdernumber": ("股东人数", "按统计截止日，户数变化不能证明散户进出或筹码流向。"),
    "top10_holders": ("十大股东", "按截止日统计，不能证明当时已公开或判断具体股东买卖。"),
    "pledge_stat": ("质押汇总", "截止日质押比例不代表已触发平仓。"),
    "pledge_detail": ("质押明细", "按公告日统计，事件合计不代表未解押存量。"),
    "share_float": ("限售解禁", "按解禁日期统计，不代表已经卖出。"),
    "stk_holdertrade": ("股东增减持", "按公告日统计，不能等同于当日成交。"),
    "repurchase": ("回购公告", "按公告日统计，计划不等于已执行，进度披露不可累加。"),
}


def _series(data):
    stats, endpoint, symbol = data["analysis"], data["endpoint"], data["symbol"]
    if not isinstance(stats, dict):
        return ""
    header = ""
    if endpoint in _PRICE:
        header = _code(symbol)
        body = _price(_PRICE[endpoint], stats)
        if stats.get("adjusted"):
            body += "\n\n" + _price("前复权收盘价（元）", stats["adjusted"])
    elif endpoint == "macro_local":
        header = _series_name(symbol, data.get("name"))
        body = _local_macro(symbol, stats, data)
    elif endpoint in ("cn_gdp", "cn_cpi", "cn_ppi", "cn_pmi"):
        body = _macro(endpoint, stats["macro"])
    elif endpoint == "fund_portfolio":
        header = _code(symbol)
        body = _holdings(stats["disclosure_comparison"]) if stats.get("disclosure_comparison") else ""
    elif endpoint == "fund_screen":
        body = _fund_screen(stats)
    elif endpoint in {"fund_benchmark", "fund_peer", "fund_filing"}:
        if (data.get("contract_version") != "data-center.v2" or data.get("formula_version") != "fund.v1"
                or stats.get("formula_version") != "fund.v1" or stats.get("count") != data.get("total_rows")):
            return ""
        integrity = data["integrity"]
        body = _finance_tables(stats)
        if endpoint == "fund_filing":
            if symbol != "ALL" and not re.fullmatch("[一-鿿]{2,12}", symbol):
                return ""
            header = "申报记录 · " + ("全部" if symbol == "ALL" else symbol)
            if not stats["count"] and integrity.get("basis") == "observed_filings":
                body = "本次没有返回匹配申报，不能据此认定从未申报。"
            note = "按上报日筛选，进度为当前观测。状态记录数不是产品数。申报不代表已发行、获批或存续。"
        elif endpoint == "fund_benchmark":
            header = "当前业绩基准库" if symbol == "ALL" else _code(symbol) + " 当前基准"
            note = "日期仅为查询范围，当前跟踪关系与合同基准分列，不能证明历史时点状态。"
        else:
            header = _code(symbol) + " 基金比较"
            index = integrity.get("index_code")
            if not integrity.get("cohort_verified"):
                cohort = "分组字段不足，仅展示目标，不作同类排名。"
            elif index and re.fullmatch(r"[a-zA-Z0-9._-]{1,40}", index):
                cohort = "当前跟踪代码 " + index + "，按同指数 ETF 比较，可能含增强型产品，收益排名不代表跟踪质量。"
            elif symbol.endswith(".OF"):
                cohort = "场外同基金类型、投资方式、合同基准文本的份额。未核验单一跟踪指数，不以近似指数替代。"
            else:
                cohort = "未取得明确跟踪关系，不推断同指数产品。"
            note = (cohort + "按当前存续代码统计，有存续偏差。按交易日复权净值计算，缺日不排名。"
                    "收益分位为不高于本产品的有效样本占比。区间超额为相对指数收盘的收益百分点差，"
                    "跟踪偏差取日差均值，跟踪误差和波动率按样本标准差乘根号252。"
                    "管理人仅统计样本内产品，任期内产品收益不代表个人贡献。")
            if stats.get("eligible_count") in (0, 1):
                note += " 有效样本不足两只，不排名。"
            if integrity.get("group_count") is not None:
                note += " 初筛 " + _number(integrity["group_count"]) + " 个代码。"
        if not body:
            return ""
        if stats.get("truncated"):
            note += " 明细节选，每表最多十二条。"
        body += "\n\n" + note
    elif endpoint in _FLOW_LABELS:
        if (data.get("contract_version") != "data-center.v2" or data.get("formula_version") != "flow.v1"
                or stats.get("formula_version") != "flow.v1" or stats.get("count") != data.get("total_rows")):
            return ""
        label, note = _FLOW_LABELS[endpoint]
        market = {"margin": ("SSE", "SZSE", "BSE"), "moneyflow_hsgt": ("HSGT",)}
        if endpoint in market and symbol not in market[endpoint]:
            return ""
        header = (symbol if endpoint in market else _code(symbol)) + " " + label
        body = _finance_tables(stats)
        if not stats["count"] and data["integrity"].get("basis") == "observed_events":
            body = "指定区间没有返回记录，不能据此认定没有事件或风险。"
        if not body:
            return ""
        if stats.get("truncated"):
            note += "明细节选，未展示全部观测。"
        if data["integrity"].get("status") == "partial":
            note += "对照交易日历缺 " + _number(data["integrity"]["missing_count"]) + " 日，不补零。"
        body += "\n\n" + note + " 仅按当前数据版本，不证明历史当时可知。"
    elif endpoint in FINANCIAL_ENDPOINTS:
        header = "全市场" if symbol == "ALL" else _code(symbol)
        body = _financial(symbol, stats, data["integrity"])
        tables = _finance_tables(stats)
        if tables:
            caveat = "按报告期归属，数据可能含修订。缺值不作零值，不能证明历史时点可见。"
            if endpoint == "fina_mainbz":
                caveat += "仅列最新报告期各维度前十二项，币种及维度不可混加，不能据此推算总额。"
            else:
                caveat += "分项表最多展示最近十二期。"
            body = "\n\n".join(filter(None, (tables, body, caveat)))
    elif endpoint in ("daily_basic", "index_dailybasic") and stats.get("valuation"):
        header = _code(symbol)
        body = _table(["估值倍数", "末值", "正值数", "均值", "中位数", "正值分位", "相对中位数溢价", "相对均值溢价"], [
            [k.upper(), _number(v.get("latest")), _number(v.get("valid_count")), _number(v.get("mean")),
             _number(v.get("median")), _number(v.get("percentile_pct"), "%"),
             _number(v.get("premium_to_median_pct"), "%"), _number(v.get("premium_to_mean_pct"), "%")] for k, v in stats["valuation"].items()
            if k in ("pe", "pe_ttm", "pb", "ps", "ps_ttm")])
    else:
        return ""
    comparison = _comparison(stats.get("comparison"), data)
    if comparison:
        body = comparison + "\n\n" + body
    if not body:
        return ""
    start, end = _day(data["start_date"]), _day(data["end_date"])
    if start > end:
        return ""
    integrity = data["integrity"]
    gap = {"complete": "预期观测期齐全", "partial": "存在观测缺口",
           "observed_only": "仅统计已观测记录"}.get(integrity.get("status"), "完整性未核验")
    if endpoint == "macro_local" and integrity.get("status") == "partial":
        missing = integrity.get("missing_sample")
        if isinstance(missing, list) and missing:
            periods = [_day(raw) for raw in missing[:10]]
            if all(start <= day <= end for day in periods):
                gap += "，缺失统计期末（最多列十期）：" + "、".join(periods) + "。未作插值。"
    if (stats.get("macro") or {}).get("rows_truncated"):
        gap += "，仅显示末段记录"
    if stats.get("annual_truncated"):
        gap += "，仅显示最近年度"
    return f"**{header or '核验区间'} {start} 至 {end}** · {gap}\n\n{body}"


def quantitative_receipt(capability, result):
    if not isinstance(result, dict) or (result.get("service"), result.get("status")) != ("beyondquant-mcp", "ok"):
        return None
    if capability in OTHER_READS:
        try:
            return _separate_report(capability, result) or None
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
            return None
    if result.get("state") != "ready":
        return None
    if not isinstance(result.get("data_version"), str) or not re.fullmatch("[a-f0-9]{64}", result["data_version"]):
        return None
    try:
        if capability == "byq_market_industry_comparison":
            table = _industry(result)
            if not table:
                return None
            dates = result["session_dates"]
            body = f"**申万行业 {_day(dates[0])} 至 {_day(dates[-1])}**\n\n{table}"
        elif capability == "byq_market_series":
            body = _series(result)
        else:
            return None
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        return None
    return body if body and len(body) <= 18000 else None


def _holdings(data):
    labels = (("previous_count", "左侧披露"), ("latest_count", "右侧披露"),
              ("common_count", "共同披露"), ("only_previous_count", "仅左侧"), ("only_latest_count", "仅右侧"))
    title = f"披露持仓 {_day(data['previous_period'])} 与 {_day(data['latest_period'])}。"
    totals = "，".join(label + " " + _number(data.get(k)) for k, label in labels)
    rows = [[_code(row["symbol"]), _number(row.get("stock_weight_delta_pp"))]
            for row in data.get("changes", [])[:10]]
    return (title + totals + "。代码重合率 " + _number(data.get("jaccard_pct"), "%")
            + "。单侧披露不能证明买卖。\n\n" + _table(["证券", "占股票市值权重差（右减左，百分点）"], rows))


def _comparison(data, result):
    if not data:
        return ""
    if data.get("state") != "ready":
        return "两份数据未通过可比性核验，未计算跨序列指标。"
    stats = data["comparison"]
    symbols = []
    for side in ("left", "right"):
        row = data[side]
        if (not re.fullmatch(r"[0-9a-f]{64}", row.get("data_version", ""))
                or any(row[k] != result[k] for k in ("start_date", "end_date"))):
            return "对照区间或版本未核实。"
        name = _series_name(row["symbol"])
        label = stats.get(f"{side}_label")
        field = stats.get(f"{side}_field")
        if isinstance(label, str) and _LABEL.fullmatch(label) and label.strip():
            name += " · " + label.strip()
        elif isinstance(field, str) and _METRIC.fullmatch(field):
            name += " · " + field
        symbols.append(name)
    if any(data["left"][k] != result[k] for k in ("data_version", "symbol")):
        return "左侧版本不匹配。"
    parts = ["**同期比较 · 左 " + symbols[0] + "，右 " + symbols[1] + "**"]
    tables = _finance_tables(stats)
    if tables:
        parts.append(tables)
        parts.append("相同报告期配对 " + _number(stats.get("matched_count")) +
                     " 期，最多列最近十二期。双方修订口径可能不同。")
    if stats.get("frequency") in ("day", "daily"):
        parts.append("按共同观测日配对。滞后为配对期数，不代表自然日，不补齐单侧缺失日期。")
    if stats.get("missing_left") or stats.get("missing_right"):
        parts.append("已排除缺测，左侧 " + _number(stats["missing_left"]) + "，右侧 " + _number(stats["missing_right"]) + "。")
    if "unmatched_left" in stats and "unmatched_right" in stats:
        parts.append("左侧未配对 " + _number(stats["unmatched_left"]) + "，右侧未配对 " + _number(stats["unmatched_right"]) + "。")
    groups = stats.get("funding_groups") or {}
    if len(groups) > 1:
        parts.append("按每月最后共同观测日分组，排除查询截止日未到月末的末月，未经交易日历核验。")
        parts.append(_table(["组别", "观测数", "平均利差（基点）"],
                            [[label, _number(groups[k]["count"]), _number(groups[k]["mean_bp"])]
                             for k,label in (("quarter_end","季末"),("month_end","其余月末"),("other","其他日期"))
                             if k in groups]))
    if "latest_difference" in stats:
        unit = stats.get("difference_unit")
        if unit in ("基点", "百分点", "指数点"):
            parts.append("最后配对期差值（左减右）" + _number(stats["latest_difference"], " " + unit))
            if "difference_min" in stats and "difference_max" in stats:
                parts.append("配对差值最低 " + _number(stats["difference_min"], " " + unit)
                             + "，最高 " + _number(stats["difference_max"], " " + unit))
    if "gdp_basis" in stats:
        if not stats.get("gdp_edition"):
            return "未取得一致的官方 GDP 版本，不能据此比较。"
        parts.append("GDP 仅使用同一版国家统计局单季实际同比。")
    if stats.get("frequency") in ("quarter", "month"):
        freq = "季" if stats["frequency"] == "quarter" else "月"
        parts.append(f"按统计{freq}度对齐，不能证明历史当时可见。")
        endpoints = {data[k].get("endpoint") for k in ("left", "right")}
        if endpoints & {"daily", "fund_daily", "index_daily"}:
            parts.append("证券行情使用期末收盘收益。")
        if "fund_nav" in endpoints:
            parts.append("基金净值使用期末单位净值收益。")
    if "first_period" in stats and "last_period" in stats:
        parts.append("实际重合范围 " + _when(stats["first_period"]) + " 至 " + _when(stats["last_period"]))
    for label, field, unit in (
        ("左侧收益", "left_return_pct", "%"), ("右侧收益", "right_return_pct", "%"),
        ("收益差（左减右）", "excess_return_pp", " 个百分点"),
        ("相对收益", "relative_return_pct", "%"), ("跟踪误差（未年化）", "observed_tracking_error_pct", "%"),
        ("剪刀差首末变化", "spread_change_pp", " 个百分点"),
    ):
        if field in stats:
            parts.append(label + " " + _number(stats[field], unit))
    if "spread" in stats:
        parts.append(_table(["月份", "CPI 同比", "PPI 同比", "CPI 减 PPI（百分点）"], [
            [_period(r["month"]), _number(r["cpi_yoy"], "%"), _number(r["ppi_yoy"], "%"),
             _number(r["cpi_minus_ppi_pp"])] for r in stats["spread"][-40:]]))
    if "pairs" in stats:
        parts.append(f"同期样本对数 {_number(stats['pairs'])}，相关系数 {_number(stats.get('correlation'))}。"
                     "正滞后表示左侧领先右侧。相关性不证明因果或预测能力。")
        parts.append(_table(["滞后期", "样本对数", "相关系数"], [
            [_number(r["lag"]), _number(r["pairs"]), _number(r.get("correlation"))]
            for r in stats.get("lag_correlations", [])[:24]]))
    if "periods" in stats:
        parts.append(_table(["报告期", "净利润（元）", "经营现金流净额（元）", "经营现金流净额 / 净利润"], [
            [_day(r["end_date"]), _number(r.get("net_income_cny")), _number(r.get("operating_cash_cny")),
             _number(r.get("cash_to_profit"))] for r in stats["periods"][-12:]]))
    if "difference" in stats:
        parts.append("估值倍数差（左减右）：" + "，".join(k.upper() + " " + _number(stats["difference"].get(k))
                                              for k in ("pe", "pe_ttm", "pb")))
    if "jaccard_pct" in stats:
        parts.append(_holdings(stats))
    return "\n\n".join(filter(None, parts))


# Product interaction and caveats are kept. Model-authored numerical clauses
# are replaced wholesale: even a correct value may belong to the wrong scope.
_CLAUSE = re.compile(r"[^。！？；\n]+[。！？；]?|[。！？；]")
_FIGURE = re.compile(
    r"[0-9０-９]|百分之|[零〇一二三四五六七八九十百千万亿两]{1,32}(?:点[零〇一二三四五六七八九]+|个百分点|倍|成|元|家|只|个基点)"
)
_MARKUP = re.compile(r"^\s*(?:#{1,6}\s.*|[^。！？；]+[：:]|[- *#]+)\s*$")
_BOUNDARY = re.compile(r"未核验|未核实|缺口|未披露|不可比|不能|无法|待补|拒绝|排队|已申请|已提交|暂停|等待|补数|未完成")
_DATE_OR_CODE = re.compile(r"(?<!\d)(?:[0-9]{6}\.(?:SH|SZ|BJ|OF|SI)|[12][0-9]{3}(?:Q[1-4]|[-年][0-9]{1,2}(?:[-月][0-9]{1,2}日?)?|年))(?![0-9%％.])")


_MARKET = re.compile(r"GDP|CPI|PPI|PMI|SHIBOR|HIBOR|LPR|ETF|ROE|ROIC|TTM|杜邦|盈利质量|审计意见|业绩预告|业绩快报|主营构成|披露日程|M[012]|D?R00[17]|美债|储备|非农|PCE|货币|社融|贷款|信贷|收益|基准|基期|指数|基金|股票|行情|收盘|股价|"
                     r"板块|行业|回撤|总市值|持仓|社融|汇率|利率|净值|估值|市盈率|现金流|利润|营收|同比|环比|"
                     r"涨幅|跌幅|收益率|上一轮|刚才|刚刚|上面|前面|此前|之前|上述", re.I)
_CALCULATE = re.compile(r"计算|算出|比较|对比|相差|差值|变化|变动|增幅|跌幅|涨幅|回撤|分位|收益率|相关性|"
                        r"重合率|复合增长|基点|剪刀差|算一下|涨跌|环比|同比|多少|利差|几成|百分点|几个点|相关系数|排名|占比|比例")
_MEASURE = re.compile(r"(?:[0-9０-９]{1,36}(?:[.．][0-9０-９]{1,36})?\s*[*_]*(?:[%％]|个?百分点|个?基点|倍|亿元|万元)"
                      r"|[0-9０-９]{1,36}[.．][0-9０-９]{1,36}|百分之|[零〇一二三四五六七八九十百千万亿两]{1,32}(?:成|倍|个?百分点)"
                      r"|[0-9０-９]{1,36}\s*(?:亿|万)?(?:家|只|成|点|元)|(?:增长|上涨|下降|下跌|回撤|增加|减少|差值|相关系数)\s*[为是]?\s*[+-]?\d)")


def requests_market_computation(prompt):
    # Retain only an intent flag. Do not reuse another turn's authority or data.
    return isinstance(prompt, str) and bool(_MARKET.search(prompt) and _CALCULATE.search(prompt))


def lifecycle_receipt(result):
    """A dated directory count may accompany a series answer, never stand in for prices."""
    lifecycle = (result.get("coverage") or {}).get("lifecycle") if isinstance(result.get("coverage"), dict) else None
    dataset = result.get("dataset")
    if (dataset not in ("funds", "stocks", "indices")
            or not isinstance(result.get("version"), str) or not re.fullmatch(r"[0-9a-f]{64}", result["version"])):
        return ""
    exact = ""
    items = result.get("items")
    if (dataset in ("stocks", "funds") and result.get("total") == 1
            and isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict)):
        item = items[0]
        try:
            dates = []
            for key, label in (("found_date", "成立日"), ("list_date", "上市日"),
                               ("delist_date", "退市日"), ("due_date", "到期日")):
                raw = item.get(key)
                if isinstance(raw, str) and re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}-[0-9]{2}|[0-9]{4})", raw):
                    dates.append(label + " " + _day(raw.replace("-", "")))
            if dates:
                exact = "当前目录 " + _code(item.get("code")) + " · " + "，".join(dates) + "。"
        except ValueError:
            pass
    if not isinstance(lifecycle, dict):
        return exact
    try:
        day = _day(lifecycle["eligible_on"])
    except (ValueError, KeyError):
        return ""
    label = {"stocks": "股票", "funds": "基金", "indices": "指数"}[dataset]
    return (exact + f"{label}目录 {day} 生命周期筛选前 {_number(lifecycle.get('matched_before'))} 条，"
            f"筛选后 {_number(result.get('total'))} 条。该数量不等同于行情完整的样本数。不同口径的数量不能直接相减。")


def quantitative_answer(text, projections, overflow=False, *, require_receipt=False):
    if not text.strip():
        return text
    if not projections:
        if not (require_receipt and _MEASURE.search(text)):
            return text
        projections = ["本轮未取得该计算的核验结果，不能直接沿用会话中的数字。"]
    # If an entire event result is empty, a model list following a negated
    # heading can lose the heading in numeric redaction and reverse its meaning.
    # Keep the evidence and its limitations together in the typed projection.
    if not overflow and all("指定区间没有返回记录，不能据此认定没有事件或风险。" in p for p in projections):
        return "\n\n".join(projections) + (
            "\n\n查询已完成。未观测到记录与数值为零含义不同。"
            "仅凭这份结果不能判断交易状态、资金方向或事件是否发生，需另行核实数据覆盖。")
    has_holder_counts = any("股东人数" in item or "十大股东" in item for item in projections)
    filing_study = any("申报记录 · " in item for item in projections)
    fund_comparison = any("复权净值表现与收益排名" in item for item in projections)
    has_order_flow = any("个股资金分单" in item for item in projections)
    forecast_reference = any("预告与归母参照" in item for item in projections)
    narrative = []
    for line in text.splitlines():
        # Tables and formula blocks in the model output have no typed scope.
        if "|" in line or "｜" in line or line.lstrip().startswith(("```", "~~~")):
            continue
        # Numeric clauses may disappear, leaving orphan headings or broken enumerations.
        if re.fullmatch(r"[ #*]*[一二三四五六七八九十]+、[^。！？；，,]{1,32}", line.strip()):
            continue
        fragments = []
        for match in _CLAUSE.finditer(line):
            clause = match.group()
            if has_holder_counts and re.search(
                r"(?:散户|中小股东|分散账户|小股东|零售账户|散户资金).{0,15}(?:退出|离场|出逃|入场|进场|撤离|抛售|接盘|流出|流入)", clause
            ) and not re.search(r"不能|无法|不足|不代表|不等于|不说明|并非|未核", clause):
                continue
            # These fields are outside the verified comparison. Preserve
            # manager tenures and tracking statistics in the typed tables.
            if fund_comparison and re.search(
                r"费率|费用|成本|跟踪执行|经理.{0,10}(?:能力|贡献|水平|驱动|带来)|风格|持仓|仓位|选股|择时|归因", clause
            ):
                continue
            if filing_study and re.search(r"许可|决定书|获批|批准|核准|通过审批|准予|批文", clause):
                continue
            if has_order_flow and re.search(
                r"(?:归因|驱动|贡献|源于|来自|带动|推动|主导|导致|解释了|抵消|拉动|支撑|还原|加总)", clause
            ) and re.search(r"资金|分档|分单|净额|流入|流出|单|增量|整体", clause):
                continue
            if forecast_reference and re.search(
                r"超预期|不及预期|符合预期|达标|命中|(?:超过|达到|高于|低于|符合|超出|落在|超越).{0,8}预告", clause
            ):
                continue
            candidate = re.sub(r"^\s*(?:[-*+] |\d+[.)、]\s*)", "", clause)
            # Preserve qualitative references to monetary aggregates and named indices.
            candidate = re.sub(r"(?i)M[012]\b|沪深300|中证(?:500|1000)|上证50|申万2021", "", candidate)
            if _BOUNDARY.search(candidate):
                candidate = _DATE_OR_CODE.sub("", candidate)
            if re.search(r"升序|降序|排序|排列|分别列示|分别列出|如下表|见下表|表中列|[a-z]+_[a-z]+", candidate):
                continue
            if (not re.search(r"[。！？；，,]", candidate) and len(candidate.strip()) <= 38
                    and re.search(r"口径|资格|范围|覆盖|排名|明细|对比|回执|小结|解读|报告|结论|结果", candidate)
                    and not _BOUNDARY.search(candidate)):
                continue
            if not _FIGURE.search(candidate) and not _MARKUP.fullmatch(candidate):
                fragments.append(clause)
        if fragments:
            value = "".join(fragments).strip()
            if value != line.strip():
                value = re.sub(r"^.{1,12}有[一二三四五六七八九十]+(?:层|点|方面|类)[：:](?=一是)", "", value)
                value = re.sub(r"(^|[；。])[一二三四五六七八九十]是", r"\1", value)
            if value.count("**") % 2:
                value = value.replace("**", "")
            narrative.append(value)
    if overflow:
        narrative.append("本轮计算表超过展示上限。请按标的或区间分开查看。")
    body = "\n\n".join(projections)
    if filing_study:
        body += "\n\n行政许可决定书仅表示观测到该状态，未核实决定内容，不能认定已获批。发行、成立及存续须分别核验。"
    if fund_comparison:
        body += "\n\n同类比较只能说明样本表现，不能据此确定费用、持仓、跟踪执行或经理能力对收益差异的贡献。"
    if forecast_reference:
        body += "\n\n预告净利润的归属口径尚未核实，差额仅供参照，不能据此判断实际业绩是否达到预告。"
    if "—" in body:
        body += "\n\n表中“—”表示未取得可核验结果。"
    size = len(body.encode(errors="replace"))
    for value in narrative:
        size += len(value.encode(errors="replace")) + 2
        if size > 54000:
            return body + "\n\n解读篇幅超过展示上限。"
        body += "\n\n" + value
    return body


# These authenticated reads have separate product schemas and are not market
# series. Keep each schema explicit and do not expose user, account or job IDs.
OTHER_READS = frozenset({
    "byq_market_daily", "byq_market_valuation", "byq_market_fundamentals",
    "byq_backtest_analysis_get", "byq_paper_account_get", "byq_paper_account_list", "byq_paper_snapshot_list",
})
_VALUATION = {
    "pe": "PE", "pe_ttm": "滚动 PE", "pb": "PB", "ps": "PS", "ps_ttm": "滚动 PS",
    "turnover_rate": "换手率", "turnover_rate_f": "自由流通股换手率", "volume_ratio": "量比",
    "dv_ratio": "股息率", "dv_ttm": "滚动股息率", "total_share": "总股本（万股）",
    "float_share": "流通股本（万股）", "free_share": "自由流通股本（万股）",
    "total_mv": "总市值（万元）", "circ_mv": "流通市值（万元）",
}


def _account_amount(value):
    # FastAPI may serialize PostgreSQL NUMERIC as a decimal string.
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,18}(?:\.\d{1,12})?", value, re.ASCII):
        return value
    return _number(value)


def _separate_report(capability, result):
    if capability == "byq_backtest_analysis_get":
        analysis = result["analysis"]
        if analysis["schema_version"] != "backtest-analysis.v1":
            return ""
        summary = analysis["summary"]
        metrics = summary["research_metrics"]
        values = [(label, _number(metrics.get(k), unit)) for k, label, unit in (
            ("total_return_pct", "回测收益", "%"), ("benchmark_return_pct", "基准收益", "%"),
            ("excess_return_pp", "收益差", " 个百分点"), ("annualized_return_pct", "年化收益", "%"),
            ("annualized_volatility_pct", "年化波动率", "%"), ("max_drawdown_pct", "最大回撤", "%"),
        )]
        values += [(label, _number(summary.get(key))) for key, label in (
            ("sharpe_ratio", "夏普比率"), ("calmar_ratio", "卡玛比率"), ("final_value", "期末资产"),
            ("transaction_cost_total", "交易成本"), ("trade_count", "成交笔数"), ("blocked_trade_count", "受阻笔数"))]
        return _table(["回测摘要", "结果"], values) + "\n\n历史回测不保证未来收益，不据此推断单个持仓贡献。"
    if capability in ("byq_paper_account_get", "byq_paper_account_list"):
        rows = [result["account"]] if capability.endswith("_get") else result["accounts"]
        return _table(["模拟账户币种", "初始资金", "现金", "权益", "已实现盈亏"], [
            [r["currency"], *(_account_amount(r[k]) for k in ("initial_cash", "cash", "equity", "realized_pnl"))]
            for r in rows[:40] if r.get("currency") == "CNY"])
    if capability == "byq_paper_snapshot_list":
        return _table(["模拟快照日（最多展示最近 40 条）", "现金", "市值", "权益", "已实现盈亏", "浮动盈亏", "当日盈亏", "当日收益（比例）"],
                      [[_day(r["trade_date"]), *(_account_amount(r.get(k)) for k in ("cash", "market_value", "equity",
                        "realized_pnl", "unrealized_pnl", "daily_pnl", "daily_return"))] for r in result["snapshots"][:40]])
    schema = {"byq_market_daily": "market-daily-research.v1", "byq_market_valuation": "market-valuation-research.v1",
              "byq_market_fundamentals": "market-fundamentals-research.v1"}[capability]
    if result["schema_version"] != schema:
        return ""
    if result["coverage"]["usable"] is not True:
        return "本轮数据未通过指定范围的完整性核验，不能用于计算。"
    if capability == "byq_market_daily":
        return _table(["代码", "交易日（最多展示末 40 条）", "开盘", "最高", "最低", "收盘", "当日涨跌幅"],
                      [[_code(r["ts_code"]), _day(r["trade_date"]), *(_account_amount(r[k]) for k in ("open","high","low","close")),
                        _number(r.get("pct_chg"), "%")] for r in result["data"][-40:]])
    valuation = capability == "byq_market_valuation"
    labels = _VALUATION if valuation else {**_FIELDS, "roa": "总资产回报率"}
    keys = [k for k in result["fields"] if k in labels and k != "roe"]
    note = ("股息率的具体分红期与实施状态未核验。" if valuation else
            "仅为各标的可见的最近报告，ROE 口径未核验时不作汇总。")
    return _table(["证券", "交易日" if valuation else "报告期", *(labels[k] for k in keys)], [
        [_code(r["symbol"]), _day(r["trade_date" if valuation else "report_period"]),
         *(_account_amount(r["values"].get(k)) for k in keys)] for r in result["rows"][:20]]) + "\n\n" + note
