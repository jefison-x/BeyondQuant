"""Render only registered, public catalogue facts. Never copy tool text into chat."""

UNCONFIRMED = "暂时无法确认数据源状态和本地覆盖，请在数据中心核对后重试。"


def _asset_summary(assets: object) -> list[str]:
    if not isinstance(assets, dict) or assets.get("schema_version") != "market-assets.v1":
        return []
    master = assets.get("stock_basic")
    result = []
    if isinstance(master, dict):
        values = [master.get(k) for k in ("total", "listed", "delisted", "paused", "quarantined")]
        if all(type(n) is int and 0 <= n <= 1000000 for n in values):
            total, listed, delisted, paused, quarantined = values
            if total and total == listed + delisted + paused:
                result.append(f"本地股票名录共 {total} 条，上市 {listed}、退市 {delisted}、暂停上市 {paused}，"
                              f"另有 {quarantined} 条隔离。股票名录与历史行情分开同步。")
            elif total == listed == delisted == paused == 0:
                result.append("股票名录暂无记录。")
    funds = assets.get("fund_basic")
    if isinstance(funds, dict):
        values = [funds.get(k) for k in ("total", "listed", "otc", "etf", "lof", "issuing", "delisted")]
        if all(type(n) is int and 0 <= n <= 10000000 for n in values):
            total, listed, otc, etf, lof, issuing, delisted = values
            if total == listed + otc + issuing + delisted and max(etf, lof) <= listed and total:
                result.append(f"本地基金清单共 {total} 条，存续场内 {listed}（其中 ETF {etf}、LOF {lof}）、"
                              f"场外 {otc}，发行中 {issuing}，已到期 {delisted}。查清单无需指定历史区间。")
    probe = assets.get("historical_probe")
    if (isinstance(probe, dict) and probe.get("source") == "access_log" and probe.get("status") == "passed"
            and probe.get("endpoint") == "daily" and probe.get("credential_binding") in ("historical", "unverified")):
        result.append("历史连接测试通过（日线接口），未留存返回行数和凭据版本，不能据此确认当前权限。")
    messages = {"observed": "曾返回数据", "empty": "返回空结果", "denied": "请求被拒绝",
                "rate_limited": "请求受限流", "unavailable": "未能正常返回"}
    entries = assets.get("interfaces")
    for item in entries if isinstance(entries, list) else ():
        if not isinstance(item, dict) or item.get("credential_binding") != "current":
            continue
        endpoint = item.get("endpoint")
        if endpoint not in ("stock_basic", "daily", "daily_basic", "fina_indicator", "adj_factor",
                            "income", "balancesheet", "cashflow", "income_vip", "balancesheet_vip",
                            "cashflow_vip", "fina_indicator_vip", "disclosure_date", "forecast", "express",
                            "fina_audit", "fina_mainbz", "moneyflow", "margin_detail", "margin",
                            "moneyflow_hsgt", "block_trade", "top_list", "top_inst", "hk_hold",
                            "stk_holdernumber", "top10_holders", "pledge_stat", "pledge_detail",
                            "share_float", "stk_holdertrade", "repurchase", "index_daily",
                            "index_dailybasic", "etf_basic", "mkt_idx_bmk", "csrc_fund_new",
                            "fund_nav", "fund_daily", "fund_portfolio", "fund_div",
                            "cn_gdp", "cn_cpi", "cn_pmi", "cn_ppi", "fund_adj", "fund_basic", "fund_manager", "fund_share", "index_member_all", "sw_daily"):
            continue
        status = item.get("status")
        if isinstance(status, str) and status in messages:
            result.append(f"当前凭据最近一次 {endpoint} 请求{messages[status]}。")
    return result


def inventory_answer(datasets: object, asset_status: object = None) -> str:
    if not isinstance(datasets, list) or not datasets:
        return UNCONFIRMED
    credentials, coverage, kinds = set(), set(), set()
    for item in datasets:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            return UNCONFIRMED
        kinds.add(item["id"])
        if item.get("source_kind") == "embedded_official":
            continue
        if item.get("source_kind") != "tushare":
            return UNCONFIRMED
        status = item.get("availability")
        if not isinstance(status, dict):
            return UNCONFIRMED
        for key, seen in (("credential", credentials), ("persisted_coverage", coverage)):
            field = status.get(key)
            if not isinstance(field, dict) or not isinstance(field.get("status"), str):
                return UNCONFIRMED
            if key == "credential" or item["id"] in {"stock_daily", "stock_valuation", "stock_fundamentals"}:
                seen.add(field["status"])
    if not {"stock_daily", "stock_valuation", "stock_fundamentals"} <= kinds:
        return UNCONFIRMED
    facts = _asset_summary(asset_status)
    if credentials == {"missing"}:
        access = "当前未配置 Tushare，无法从该数据源新增或补齐数据。请联系管理员在数据中心配置 Token。"
    elif credentials == {"configured"}:
        access = ("已配置 Tushare，已记录的请求仅能说明当次结果，其他范围权限尚未核验。"
                  if any(fact.startswith("当前凭据") for fact in facts)
                  else "已配置 Tushare，当前凭据的具体接口权限尚未核验。")
    else:
        access = "当前无法确认 Tushare 凭据是否可用，不能保证可以补数。"
    local = ("本次目录未观察到股票日线、估值或财务指标的本地研究记录。"
             if coverage == {"no_rows_observed"} else
             "本地有部分历史记录，仍需按标的、日期和字段核对完整性。"
             if "bounds_observed" in coverage else "本地覆盖尚未确认。")
    summary = [
        access, *facts, local,
        "BYQ 登记的股票研究范围包括沪深 A 股日线（开高低收、成交量和成交额）、"
        "单日估值（市盈率、市净率、换手率等）和按公告可见日期查询的财务指标（每股收益、净资产收益率等）。",
    ]
    if "market_series" in kinds:
        fields = next((d.get("fields") for d in datasets if d["id"] == "market_series"), None)
        if isinstance(fields, list):
            if "fund_benchmark" in fields:
                summary.append("可以核对基金业绩比较基准及 ETF 当前跟踪指数，当前关系不能证明历史关系。")
            if "fund_peer" in fields:
                summary.append("可以按单只基金比较同指数 ETF 或场外同类基金，核对收益、排名、跟踪误差及经理任期。")
            if "fund_filing" in fields:
                summary.append("可按上报日期查询基金申报进度，申报不等于发行或上市。")
        summary.append("个股可按区间研究资金流向、融资融券明细、大宗交易、龙虎榜及机构交易、沪深股通持股、"
                       "股东人数、十大股东、质押统计及明细、限售解禁、股东增减持与回购。"
                       "交易所融资融券汇总和沪深港通资金流向是市场数据。事件查询未返回记录不能证明事件未发生。")
        summary.append("通用查询可按代码申请个股多年日线、复权、历史估值、财务指标及三大报表，可按单季筛选财务数据。也支持境内基金净值、ETF 日线、份额、持仓、分红和复权因子，"
                       "以及境内指数日线与估值。中国宏观可查询 GDP、CPI、PPI 和制造业 PMI。"
                       "支持多年区间，后台自动分段，合并后核对缺口并按全区间计算指标。"
                       "场内外基金可用本地目录按主题初筛，查询经理任职、净值、披露持仓和分红。历史序列截至昨日。专项研究及内置历史参考的标的和期次不限制通用查询。")
    elif {"index_daily", "sw2021_comparison"} <= kinds:
        summary.append("另有指定宽基指数和申万一级行业研究。基金与 ETF 仅限已核验的标的和事件窗口。")
    if "cn_macro_release_research" in kinds and "market_series" not in kinds:
        summary.append("宏观资料为单独收录的历史发布样本，仅覆盖指定期次。")
    return "\n\n".join(summary)
