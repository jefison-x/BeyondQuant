"""ADR-0148/0149. Fixed contracts for the shared macro library.

The symbol is BYQ's public identity. Provider code and units are independent.
A statistical period, including a rate observation, is not publication proof.
"""
import re
from calendar import monthrange
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite

from . import data_provider as dp
from .series_history import windows
from .series_provider import period_ends
from .macro_events import event, finish_events
from .macro_registry import (
    CALENDARS, FOREX, REPOS, RESERVES, US_EVENTS, Dataset, additional_datasets, domestic_metrics,
)


_INDICATORS = domestic_metrics()
DATASETS = {
    "cn_gdp": Dataset("GDP", "GDP 总量及三次产业", "quarterly", "quarter", {
        "gdp": "累计现价 GDP（亿元）", "gdp_yoy": "Tushare gdp_yoy（%，单季或累计口径待核）",
        "pi": "第一产业累计（亿元）", "pi_yoy": "第一产业同比（%）",
        "si": "第二产业累计（亿元）", "si_yoy": "第二产业同比（%）",
        "ti": "第三产业累计（亿元）", "ti_yoy": "第三产业同比（%）"}),
    "cn_cpi": Dataset("CPI", "居民消费价格", "monthly", "month", _INDICATORS["cn_cpi"]),
    "cn_ppi": Dataset("PPI", "工业生产者出厂价格", "monthly", "month", _INDICATORS["cn_ppi"]),
    "cn_pmi": Dataset("PMI", "采购经理指数", "monthly", "month", _INDICATORS["cn_pmi"], 2005),
    "cn_m": Dataset("MONEY", "货币供应量", "monthly", "month", {
        f"m{i}{suffix}": f"M{i}{label}" for i in (2, 1, 0)
        for suffix, label in (("", "（亿元）"), ("_yoy", "同比（%）"), ("_mom", "环比（%）"))}),
    "sf_month": Dataset("SOCIAL_FINANCING", "社会融资规模", "monthly", "month", {
        "inc_month": "当月增量（亿元）", "inc_cumval": "年内累计增量（亿元）",
        "stk_endval": "期末存量（万亿元）"}, 2002),
    "shibor": Dataset("SHIBOR", "上海银行间同业拆放利率", "daily", "date", {
        "on": "隔夜（%）", "1w": "1周（%）", "2w": "2周（%）", "1m": "1月（%）",
        "3m": "3月（%）", "6m": "6月（%）", "9m": "9月（%）", "1y": "1年（%）"}, 2006),
    "shibor_lpr": Dataset("LPR", "贷款市场报价利率", "event", "date", {
        "1y": "1年期（%）", "5y": "5年期以上（%）"}, 2013),
    "fx_midrate": Dataset("USDCNY", "人民币汇率中间价", "daily", "trade_date", {
        "mid_rate": "中间价（元人民币/100美元）"}, 1994),
    "pbc_credit": Dataset("CREDIT", "人民币贷款余额", "monthly", "month", {
        "loan_balance_trillion": "人民币贷款余额（万亿元）",
        "loan_balance_yoy_pct": "人民币贷款余额同比（%）"}, source="中国人民银行"),
    "nbs_activity": Dataset("ACTIVITY", "工业、投资、消费与外贸", "monthly", "month", {
        "industry_yoy_pct": "规上工业增加值实际同比（%）", "industry_ytd_yoy_pct": "规上工业增加值累计实际同比（%）",
        "investment_ytd_100m": "固定资产投资（不含农户）累计（亿元）",
        "investment_ytd_yoy_pct": "固定资产投资（不含农户）累计同比（%）",
        **{k+suffix: label+title for k, label in [("retail", "社会消费品零售总额"), ("trade", "货物进出口"),
                                                 ("exports", "货物出口"), ("imports", "货物进口")]
           for suffix, title in [("_100m", "当月（亿元）"), ("_yoy_pct", "当月同比（%）"),
                                 ("_ytd_100m", "累计（亿元）"), ("_ytd_yoy_pct", "累计同比（%）")]},
        }, source="国家统计局"),
    "nbs_gdp": Dataset("NBS_GDP", "国家统计局 GDP 核算发布表", "quarterly", "quarter", {
        "single_quarter_yoy_pct": "单季实际同比（%）", "seasonally_adjusted_qoq_pct": "季调环比（%）",
        "cumulative_yoy_pct": "累计实际同比（%）", "cumulative_100m_cny": "累计现价 GDP（亿元）",
        "single_quarter_100m_cny": "单季现价 GDP（亿元）"}, source="国家统计局"),
}


DATASETS.update(additional_datasets())


def provider_api(endpoint):
    if endpoint in FOREX:
        return "fx_midrate"
    if endpoint in REPOS:
        return "repo_daily"
    return endpoint


def rate_fields(endpoint):
    if endpoint in REPOS:
        return frozenset(("weight", "close"))
    if endpoint == "shibor_quote":
        return frozenset(("on_a_mean", "on_b_mean"))
    if endpoint in {"shibor", "shibor_lpr", "hibor", "us_tycr", "us_trycr"}:
        return frozenset(DATASETS[endpoint].fields)
    return frozenset()


def day_key(day):
    if not isinstance(day, str) or len(day) != 8 or not day.isascii() or not day.isdigit():
        raise ValueError("expected YYYYMMDD")
    return datetime.strptime(day, "%Y%m%d").date()


def period_end(key, period):
    if key not in ("quarter", "month"):
        day_key(period)
        return period
    if not isinstance(period, str) or not period.isascii() or len(period) != 6:
        raise ValueError("invalid macro period")
    if key == "quarter":
        if period[4:] not in ("Q1", "Q2", "Q3", "Q4"):
            raise ValueError("invalid macro quarter")
        period = period[:4] + f"{int(period[-1]) * 3:02}"
    start = day_key(period + "01")
    return period + str(monthrange(start.year, start.month)[1])


_QUOTE_FIELDS = tuple(term + side for term in ("on", "1w", "2w", "1m", "3m", "6m", "9m", "1y")
                      for side in ("_a", "_b"))
_CAPS = {"shibor_quote": 4000, "eco_cal": 100, "cn_schedule": 3000, **dict.fromkeys(US_EVENTS, 300)}
_DAYS = {"shibor_quote": 190, "eco_cal": 56, "us_unemployment": 640, "cn_schedule": 36500}


def _numbers(row, fields, *, pmi=False):
    values = [row[k] for k in fields if row[k] is not None]
    if not values or any(type(v) not in (int, float) or not isfinite(v) or abs(v) > 1e16
                         or (pmi and not 0 <= v <= 100) for v in values):
        raise dp.ProviderProtocolError("invalid macro measurement")


def _contract(endpoint, spec, start, end):
    """Separate trusted provider dimensions from stable client-facing field names."""
    params = {"start_date": start, "end_date": end}
    fields = (spec.key, *spec.fields)
    cap = _CAPS.get(endpoint, 2000)
    if endpoint in US_EVENTS:
        fields = ("trade_date", "category", "unit", "value")
        if endpoint == "us_unemployment":
            fields += ("frequency",)
    elif endpoint == "cn_schedule":
        # This endpoint ignores date ranges and returns the available calendar.
        params = {}
        fields = ("month", "publish_date", "title", "issuing_org", "data_api")
    elif endpoint == "eco_cal":
        params["country"] = "中国"
        fields = ("date", "country", "event", "value")
    elif endpoint == "shibor_quote":
        fields = ("date", "bank", *_QUOTE_FIELDS)
    elif endpoint in FOREX or endpoint in REPOS:
        fields = (spec.key, "ts_code", *spec.fields)
        params["ts_code"] = REPOS[endpoint] if endpoint in REPOS else "CNY" + FOREX[endpoint][0]
    elif spec.key in ("month", "quarter"):
        quarterly = spec.key == "quarter"
        periods = period_ends(start, end, quarterly)
        if not periods:
            return None
        if endpoint in RESERVES:
            params = {"start_date": min(periods), "end_date": max(periods)}
            fields += ("ann_date",)
        else:
            suffix = "q" if quarterly else "m"
            params = {"start_" + suffix: min(periods), "end_" + suffix: max(periods)}
        cap = min(cap, len(periods) + 1)
    if endpoint not in _CAPS and spec.key not in ("month", "quarter"):
        cap = min(cap, (day_key(end) - day_key(start)).days + 2)
    return params, fields, cap


def _pivot(endpoint, row, group):
    definition = US_EVENTS[endpoint].get(row["category"])
    if not definition or row["unit"] != definition[2]:
        raise dp.ProviderProtocolError("unexpected category or unit")
    key = definition[0]
    if endpoint == "us_unemployment":
        if row["frequency"] != ("weekly" if key == "initial_claims" else "monthly"):
            raise dp.ProviderProtocolError("unexpected employment frequency")
    if key in group:
        raise dp.ProviderProtocolError("duplicate US series")
    if row["value"] is not None:
        _numbers(row, ("value",), pmi=endpoint == "us_pmi")
    group[key] = row["value"]


def _quote_summary(group):
    quotes = group["quotes"]
    group["quotes"] = [quotes[k] for k in sorted(quotes)]
    group["bank_count"] = len(quotes)
    for field in ("on_a", "on_b"):
        values = [amount(q, field) for q in quotes.values() if q[field] is not None]
        if field == "on_a":
            group["on_a_count"] = len(values)
        group[field + "_mean"] = rounded(sum(values) / len(values)) if values else None
        group[field + "_range_bp"] = rounded(100 * (max(values)-min(values))) if len(values) > 1 else None


def _normalize(endpoint, spec, params, columns, items, start, end):
    result = {}
    for item in items:
        row = dict(zip(columns, item, strict=True))
        if endpoint in US_EVENTS:
            period = row["trade_date"]
            day_key(period)
            if spec.key == "month":
                if not period.endswith("01"):
                    raise dp.ProviderProtocolError("misaligned month")
                period = period[:6]
        else:
            period = row["publish_date" if endpoint == "cn_schedule" else spec.key]
        day = period_end(spec.key, period)
        if not start <= day <= end:
            if endpoint == "cn_schedule":
                continue
            raise dp.ProviderProtocolError("out-of-range macro observation")
        if endpoint in CALENDARS:
            entry = event(endpoint, day, row)
            if entry is not None:
                events = result.setdefault(day, dict(date=day, period_end=day, events=[]))["events"]
                if entry not in events:
                    events.append(entry)
        elif endpoint in US_EVENTS:
            group = result.setdefault(day, {spec.key: period, "period_end": day})
            _pivot(endpoint, row, group)
        elif endpoint == "shibor_quote":
            bank = row["bank"]
            quotes = result.setdefault(day, dict(date=day, period_end=day, quotes={}))["quotes"]
            if not isinstance(bank, str) or not re.fullmatch(r"[一-鿿A-Za-z（）()]{2,30}", bank) or bank in quotes:
                raise dp.ProviderProtocolError("invalid quotation bank")
            _numbers(row, _QUOTE_FIELDS)
            quotes[bank] = {k: v for k, v in row.items() if k != "date"}
        else:
            if day in result:
                raise dp.ProviderProtocolError("duplicate macro observation")
            # A nominal US curve can have an explicit date but no tenors
            # (e.g. a market holiday). Preserve the missing observation. It
            # counts against validity and cannot be interpreted as a zero.
            if endpoint not in ("us_tycr", "us_trycr") or any(row[k] is not None for k in spec.fields):
                _numbers(row, spec.fields, pmi=endpoint == "cn_pmi")
            if endpoint in REPOS or endpoint in FOREX:
                if row["ts_code"] != params["ts_code"]:
                    raise dp.ProviderProtocolError("unexpected instrument")
            if endpoint in FOREX and not FOREX[endpoint][2] <= row["mid_rate"] < FOREX[endpoint][3]:
                raise dp.ProviderProtocolError("unexpected FX scaling")
            if endpoint in RESERVES:
                stamp = row["ann_date"]
                if stamp is not None:
                    day_key(stamp)
                # Supplier backfills may have a release date predating the statistic.
                # Keep raw dates for traceability, never infer point-in-time visibility.
                row["announcement_after_period"] = bool(stamp and stamp > day)
            result[day] = {**row, "period_end": day}
    rows = [result[k] for k in sorted(result)]
    if endpoint in CALENDARS:
        return finish_events(rows, schedule=endpoint == "cn_schedule")
    if endpoint in US_EVENTS:
        for group in rows:
            for key in spec.fields:
                group.setdefault(key, None)
    if endpoint == "shibor_quote":
        for group in rows:
            _quote_summary(group)
    return rows


def observations(provider, endpoint, start, end):
    spec = DATASETS[endpoint]
    if spec.source != "Tushare":
        raise ValueError("not a provider dataset")
    api = provider_api(endpoint)
    contract = _contract(endpoint, spec, start, end)
    if not contract:
        return []
    params, fields, cap = contract

    @dp._observe_access(api)
    def fetch(client):
        columns, items, proof = client._fetch_bounded_dataset(api, params, fields, cap)
        if len(items) >= cap or (items and (len(columns) != len(fields) or set(columns) != set(fields))):
            raise dp.ProviderProtocolError("ambiguous provider cap or unexpected fields")
        try:
            return _normalize(endpoint, spec, params, columns, items, start, end), proof
        except (ValueError, KeyError, TypeError, ArithmeticError):
            raise dp.ProviderProtocolError("invalid macro observation") from None

    return fetch(provider)[0]


def _ranges(endpoint, spec, start, end):
    if endpoint in US_EVENTS and spec.key == "month":
        # A provider row is dated the first day but represents a full month.
        # Bound by month ends, never split one period or include a partial one.
        months = list(period_ends(start, end, False).values())
        for i in range(0, len(months), 96):
            block = months[i:i+96]
            yield block[0][:6] + "01", block[-1]
    elif spec.key in ("quarter", "month"):
        yield start, end
    else:
        yield from windows(start, end, _DAYS.get(endpoint, 1461))


def refresh(provider, endpoint, previous, today):
    """Overlap revisions, repopulate newly registered fields, never lose old dates."""
    spec = DATASETS[endpoint]
    start = f"{spec.first_year}0101"
    end = (today - timedelta(days=1)).strftime("%Y%m%d")
    if previous and endpoint != "cn_schedule" and all(spec.fields.keys() <= row.keys() for row in previous):
        overlap = 1096 if spec.key == "quarter" else 366
        if endpoint in ("eco_cal", "shibor_quote"):
            overlap = 55
        start = max(start, (day_key(previous[-1]["period_end"]) - timedelta(days=overlap)).strftime("%Y%m%d"))
    rows = [r for a, b in _ranges(endpoint, spec, start, end)
            for r in observations(provider, endpoint, a, b)]
    if not rows:
        return []
    if endpoint == "cn_schedule":
        # The provider may rotate out entire years. Only carry over completed
        # years before the current calendar, as past plans, never release facts.
        # Losing a day within a returned year still fails the preservation check.
        first_year = rows[0]["period_end"][:4]
        start = first_year + "0101"
    if not {r["period_end"] for r in previous if r["period_end"] >= start}.issubset(r["period_end"] for r in rows):
        raise dp.ProviderProtocolError("provider lost previously verified macro periods")
    combined = [r for r in previous if r["period_end"] < start] + rows
    if endpoint == "cn_schedule":
        for row in rows:
            row["archived_schedule"] = False
        return [dict(row, archived_schedule=True) if row["period_end"] < start else row for row in combined]
    if endpoint == "eco_cal":
        return finish_events(deepcopy(combined), schedule=False)
    return combined


def rounded(value):
    return float(value.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def amount(row, key):
    return Decimal(str(row[key])) if row.get(key) is not None else None


def derive(endpoint, rows):
    """Only compare co-observed quantities; never bridge statistical breaks."""
    by_period = {row["period_end"]: row for row in rows}
    for row in rows:
        def spread(left, right, name, factor=1):
            a, b = amount(row, left), amount(row, right)
            row[name] = rounded((a-b)*factor) if None not in (a, b) else None

        if endpoint == "nbs_gdp":
            quarter = row["quarter"]
            prior = by_period.get(period_end("quarter", str(int(quarter[:4])-1)+quarter[4:]), {})
            a, b = amount(row, "single_quarter_yoy_pct"), amount(prior, "single_quarter_yoy_pct")
            row["same_quarter_delta_pp"] = rounded(a-b) if None not in (a, b) else None
            change = row["same_quarter_delta_pp"]
            row["same_quarter_direction"] = (None if change is None else
                                             "加速" if change > 0 else "放缓" if change < 0 else "持平")
        elif endpoint == "cn_m":
            spread("m1_yoy", "m2_yoy", "m1_minus_m2_pp")
        elif endpoint == "sf_month":
            month = row["month"]
            prior = by_period.get(period_end("month", str(int(month[:4])-1)+month[4:]), {})
            a, b = amount(row, "stk_endval"), amount(prior, "stk_endval")
            row["stock_yoy_pct"] = rounded((a/b-1)*100) if a is not None and b and b > 0 else None
            x, y = amount(row, "inc_month"), amount(prior, "inc_month")
            row["monthly_increment_yoy_delta_100m"] = rounded(x-y) if None not in (x, y) else None
        elif endpoint == "shibor_lpr":
            spread("5y", "1y", "five_minus_one_bp", 100)
        elif endpoint == "shibor":
            spread("1y", "on", "year_minus_overnight_bp", 100)
        elif endpoint in FOREX:
            value = amount(row, "mid_rate")
            row["cny_per_" + FOREX[endpoint][0].lower()] = rounded(value/100) if value else None
        elif endpoint == "us_tycr":
            spread("y10", "y2", "ten_minus_two_bp", 100)
            spread("y10", "m3", "ten_minus_three_month_bp", 100)
        elif endpoint == "hibor":
            spread("12m", "on", "year_minus_overnight_bp", 100)
        elif endpoint == "gold_reserves":
            market, quantity = amount(row, "gold_usd"), amount(row, "gold_oz")
            row["implied_usd_per_oz"] = rounded(market*10000/quantity) if market and quantity else None
        elif endpoint == "cn_cpi":
            spread("town_yoy", "cnt_yoy", "town_minus_rural_pp")
        elif endpoint == "cn_ppi":
            spread("ppi_mp_yoy", "ppi_cg_yoy", "production_minus_consumer_pp")
        elif endpoint == "cn_pmi":
            spread("pmi010500", "pmi011400", "orders_minus_finished_inventory")
            spread("pmi010100", "pmi010300", "large_minus_small")
            spread("pmi010500", "pmi010400", "orders_minus_production")
            spread("pmi011200", "pmi011300", "input_minus_output")
            spread("pmi020102", "pmi020101", "services_minus_construction")


DERIVED = {
    "nbs_gdp": {"same_quarter_delta_pp": "单季同比较上年同季度变化（百分点）"},
    "cn_m": {"m1_minus_m2_pp": "M1 同比减 M2 同比（百分点）"},
    "sf_month": {"stock_yoy_pct": "由存量计算的同比（%）",
                 "monthly_increment_yoy_delta_100m": "当月增量较上年同期差额（亿元）"},
    "shibor_lpr": {"five_minus_one_bp": "5年期以上减1年期（基点）"},
    "shibor": {"year_minus_overnight_bp": "1年期减隔夜（基点）"},
    **{key: {"cny_per_" + value[0].lower(): "人民币元/" + value[1]} for key, value in FOREX.items()},
    "hibor": {"year_minus_overnight_bp": "1年期减隔夜（基点）"},
    "gold_reserves": {"implied_usd_per_oz": "储备市值折算（美元/盎司）"},
    "us_tycr": {"ten_minus_two_bp": "十年减二年（基点）", "ten_minus_three_month_bp": "十年减三个月（基点）"},
    "cn_cpi": {"town_minus_rural_pp": "城市同比减农村同比（百分点）"},
    "cn_ppi": {"production_minus_consumer_pp": "生产资料同比减生活资料同比（百分点）"},
    "cn_pmi": {"orders_minus_finished_inventory": "新订单减产成品库存（指数点）",
               "large_minus_small": "大型减小型企业（指数点）", "orders_minus_production": "新订单减生产（指数点）",
               "input_minus_output": "原材料购进减出厂价格（指数点）", "services_minus_construction": "服务业减建筑业业务活动指数（指数点）"},
}
