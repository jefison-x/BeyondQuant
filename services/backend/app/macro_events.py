"""Bounded, non-authoritative event observations. Free provider text is never projected."""
from collections import defaultdict
from decimal import Decimal
import re

from .data_provider import ProviderProtocolError


_SCHEDULE = {
    "居民消费价格指数月度报告": ("cn_cpi", "居民消费价格"),
    "工业生产者价格指数月度报告": ("cn_ppi", "工业生产者价格"),
    "采购经理指数月度报告": ("cn_pmi", "采购经理指数"),
    "国民经济运行情况": ("economic_activity", "国民经济运行情况"),
    "规模以上工业生产月度报告": ("industry", "规模以上工业生产"),
    "固定资产投资（不含农户）月度报告": ("investment", "固定资产投资不含农户"),
    "社会消费品零售总额月度报告": ("retail", "社会消费品零售总额"),
    "工业经济效益月度报告": ("industry_profit", "工业经济效益"),
}
# Match whole known titles only. Do not infer a reporting month from a date alone.
_EVENTS = {
    "中国未偿还贷款增长年率(%)(年度)": ("loan_growth", "未偿还贷款同比", "%"),
    "中国新增人民币贷款(人民币)": ("new_loans", "新增人民币贷款", "亿元"),
    "中国社会融资规模(人民币十亿元)": ("financing", "社会融资规模", "亿元"),
    "中国规模以上工业增加值年率(%)(年度)": ("industry_yoy", "规模以上工业增加值同比", "%"),
    "中国年初至今规模以上工业增加值年率(%)(年度)": ("industry_ytd", "规模以上工业增加值累计同比", "%"),
    "中国社会消费品零售总额年率(%)(年度)": ("retail_yoy", "社会消费品零售总额同比", "%"),
    "中国年初至今社会消费品零售总额年率(%)(年度)": ("retail_ytd", "社会消费品零售总额累计同比", "%"),
    "中国城镇固定资产投资年率-YTD(年度)": ("investment_ytd", "城镇固定资产投资累计同比", "%"),
    "中国贸易帐(美元)": ("trade_usd", "贸易差额", "亿美元"),
    "中国贸易帐(人民币)": ("trade_cny", "贸易差额", "亿元"),
}
_MONTHS = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")
_VALUE = re.compile(r"(-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,12})(?:\.[0-9]{1,8})?)(B|%)")


def _actual(value, unit):
    if not isinstance(value, str) or len(value) > 32:
        return None
    match = _VALUE.fullmatch(value.strip())
    if not match or (match[2] == "%") != (unit == "%"):
        return None
    return float(Decimal(match[1].replace(",", "")) * (1 if unit == "%" else 10))


def event(endpoint, day, raw):
    if endpoint == "cn_schedule":
        if raw["month"] != day[:6] or raw["issuing_org"] != "国家统计局":
            return None
        item = _SCHEDULE.get(raw["title"])
        if not item:
            return None
        code, title = item
        if code.startswith("cn_") and raw["data_api"] != code:
            return None
        return dict(code=code, title=title, period=None, unit="日程", value=None, conflict=False)
    if raw["country"] != "中国":
        raise ProviderProtocolError("unexpected calendar scope")
    name = raw["event"]
    if not isinstance(name, str) or len(name) > 100:
        return None
    month = re.search(r"\(([一二三四五六七八九十]{1,2})月\)$", name)
    item = _EVENTS.get(name[:month.start()] if month else name)
    if not item:
        return None
    code, title, unit = item
    period = None
    if month and month[1] in _MONTHS:
        n = _MONTHS.index(month[1]) + 1
        year = int(day[:4]) - int(n > int(day[4:6]))
        if 1 <= (int(day[:4]) - year) * 12 + int(day[4:6]) - n <= 3:
            period = f"{year:04}{n:02}"
    return dict(code=code, title=title, period=period, unit=unit, value=_actual(raw["value"], unit), conflict=False)


def finish_events(rows, *, schedule):
    """Exact duplicates collapse. Contradictory actuals on different days remain visible."""
    values = defaultdict(set)
    for row in rows:
        for e in row["events"]:
            if e["period"] and e["value"] is not None:
                values[e["code"], e["period"]].add(e["value"])
    for row in rows:
        events = row["events"]
        if len(events) > 100:
            raise ProviderProtocolError("excess calendar observations")
        events.sort(key=lambda e: (e["code"], e["period"] or "", e["value"] is None, e["value"]))
        row["event_count"] = len(events)
        if not schedule:
            for e in events:
                e["conflict"] = len(values[e["code"], e["period"]]) > 1
            row["missing_count"] = sum(e["value"] is None for e in events)
            row["conflict_count"] = sum(e["conflict"] for e in events)
    return rows
