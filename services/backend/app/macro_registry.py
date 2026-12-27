"""Closed dataset and metric registry. Endpoints are logical series, not arbitrary API names."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Dataset:
    symbol: str
    name: str
    frequency: str
    key: str
    fields: dict[str, str]
    first_year: int = 1990
    source: str = "Tushare"


REPOS = {"repo_" + code.lower(): code + ".IB" for code in ("DR001", "DR007", "R001", "R007")}
REPOS["repo_gc007"] = "204007.SH"
# Only these direct quotes were checked against the supplier's scale. Never infer
# direction from ts_code or reuse this conversion for indirect quotations.
FOREX = {"fx_midrate": ("USD", "美元", 100, 2000), "fx_eur": ("EUR", "欧元", 100, 2500),
         "fx_gbp": ("GBP", "英镑", 100, 3000), "fx_hkd": ("HKD", "港元", 10, 300),
         "fx_jpy": ("JPY", "日元", 1, 20)}
RESERVES = {"fx_reserves", "gold_reserves", "sdr_reserves"}
CALENDARS = {"eco_cal", "cn_schedule"}
US_EVENTS = {
    "us_pmi": {"Manufacturing PMI": ("manufacturing", "制造业PMI", "points"),
               "Services PMI": ("services", "服务业PMI", "points"),
               "Composite PMI": ("composite", "综合PMI", "points")},
    "us_pce": {"Core PCE Price Index Annual Change": ("core_yoy", "核心PCE同比（%）", "percent")},
    "us_unemployment": {
        "Unemployment Rate": ("unemployment_rate", "失业率（%）", "percent"),
        "Long Term Unemployment Rate": ("long_term_rate", "长期失业率（%）", "percent"),
        "Non Farm Payrolls": ("nonfarm_payrolls", "非农就业变化（千人）", "Thousand"),
        "Initial Jobless Claims": ("initial_claims", "初请失业金人数（周度，千人）", "Thousand"),
    },
}


def domestic_metrics():
    cpi = {scope + key: place + metric for scope, place in (("nt_", "全国"), ("town_", "城市"), ("cnt_", "农村"))
           for key, metric in (("yoy", "同比（%）"), ("mom", "环比（%）"), ("val", "指数"), ("accu", "累计指数"))}
    ppi = {scope + key: name + metric
           for key, metric in (("_yoy", "同比（%）"), ("_mom", "环比（%）"), ("_accu", "累计同比（%）"))
           for scope, name in (("ppi", "全部"), ("ppi_mp", "生产资料"), ("ppi_cg", "生活资料"),
                               ("ppi_mp_qm", "采掘业"), ("ppi_mp_rm", "原料业"), ("ppi_mp_p", "加工业"),
                               ("ppi_cg_f", "食品"), ("ppi_cg_c", "衣着"), ("ppi_cg_adu", "一般日用品"),
                               ("ppi_cg_dcg", "耐用消费品"))}
    pmi = {}
    for i, metric in enumerate(("制造业PMI", "生产", "新订单", "供应商配送时间", "原材料库存", "从业人员")):
        for n, scale in enumerate(("", "大型企业", "中型企业", "小型企业")):
            code = n * 100 if i == 0 else (i + 3) * 100 + n
            pmi[f"pmi01{code:04}"] = scale + metric
    pmi.update({f"pmi01{i:02}00": metric for i, metric in enumerate(
        ("新出口订单", "进口", "采购量", "主要原材料购进价格", "出厂价格", "产成品库存",
         "在手订单", "生产经营活动预期", "装备制造业PMI", "高技术制造业PMI", "基础原材料制造业PMI", "消费品制造业PMI"), 9)})
    for i, metric in enumerate(("商务活动", "新订单", "投入品价格", "销售价格", "从业人员", "业务活动预期",
                                "新出口订单", "在手订单", "存货", "供应商配送时间"), 1):
        for n, sector in enumerate(("非制造业", "建筑业", "服务业") if i <= 6 else ("非制造业",)):
            pmi[f"pmi02{i:02}0{n}"] = sector + metric
    pmi["pmi030000"] = "综合PMI产出指数"
    return {"cn_cpi": cpi, "cn_ppi": ppi, "cn_pmi": pmi}


def additional_datasets():
    items = {}
    for key in REPOS:
        symbol = key[5:].upper()
        name = "交易所回购" if key == "repo_gc007" else "银行间回购"
        items[key] = Dataset(symbol, name + symbol, "daily", "trade_date",
                             {"weight": "加权利率（%）", "close": "收盘利率（%）", "amount": "成交金额（万元）"}, 2020)
    for key, (code, name, _, _) in FOREX.items():
        if key != "fx_midrate":
            items[key] = Dataset(code + "CNY", "人民币对" + name + "中间价", "daily", "trade_date",
                                 {"mid_rate": "中间价（元人民币/100" + name + "）"}, 2000)
    items["hibor"] = Dataset("HIBOR", "香港银行间拆借利率", "daily", "date", {
        "on": "隔夜（%）", "1w": "1周（%）", "2w": "2周（%）", "1m": "1月（%）", "2m": "2月（%）",
        "3m": "3月（%）", "6m": "6月（%）", "12m": "12月（%）"}, 2002)
    items["shibor_quote"] = Dataset("SHIBOR_QUOTE", "Shibor报价行分布", "daily", "date",
                                     {"bank_count": "报价行数", "on_a_count": "隔夜拆出有效报价数",
                                      "on_a_mean": "隔夜拆出报价均值（%）", "on_a_range_bp": "隔夜拆出极差（基点）",
                                      "on_b_mean": "隔夜拆入报价均值（%）", "on_b_range_bp": "隔夜拆入极差（基点）"}, 2020)
    for key, tag, title, year in (("fx_reserves", "fc_res", "外汇储备", 1999),
                                  ("gold_reserves", "gold", "黄金储备", 2015),
                                  ("sdr_reserves", "sdr", "特别提款权储备", 2015)):
        fields = {tag + "_usd": title + "（亿美元）", tag + "_sdr": title + "（亿SDR）",
                  "usd_sdr": "美元折算SDR汇率"}
        if key == "gold_reserves":
            fields["gold_oz"] = "黄金持有量（万盎司）"
        items[key] = Dataset(key.upper(), title, "monthly", "month", fields, year)
    for key, title in (("us_tycr", "美国国债名义收益率"), ("us_trycr", "美国国债实际收益率")):
        fields = {} if key == "us_trycr" else {f"m{i}": f"{i}个月（%）" for i in (1, 2, 3, 4, 6)}
        years = (5, 7, 10, 20, 30) if key == "us_trycr" else (1, 2, 3, 5, 7, 10, 20, 30)
        fields.update({f"y{i}": f"{i}年（%）" for i in years})
        items[key] = Dataset(key.upper(), title, "daily", "date", fields, 2003 if key == "us_trycr" else 1990)
    for key, title in (("us_pmi", "美国采购经理指数"), ("us_pce", "美国核心PCE"),
                       ("us_unemployment", "美国就业（月度与周度）")):
        mixed = key == "us_unemployment"
        items[key] = Dataset(key.upper(), title, "event" if mixed else "monthly", "date" if mixed else "month",
                             {col: name for col, name, _ in US_EVENTS[key].values()}, 2020)
    for key, title in (("cn_schedule", "中国经济发布日程（仅预期）"), ("eco_cal", "中国财经日历（仅辅助）")):
        fields = {"event_count": "已登记事件数"}
        if key == "eco_cal":
            fields.update(missing_count="缺失实际值条数", conflict_count="同一指标统计期冲突条数")
        items[key] = Dataset(key.upper(), title, "event", "date", fields, 2020)
    return items
