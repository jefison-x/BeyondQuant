"""Read-only catalogue of supported market-data queries and observed storage."""

import os
from datetime import datetime, timezone

from packages.contracts.market_inventory import inventory_answer
from .series_provider import SERIES_FIELDS
from .fund_study import STUDIES
from .market_series import SERIES_KIND, SERIES_TOOL
from .market_assets import market_assets
from .market_evidence import FUND_SCOPES, MACRO_PERIODS, MACRO_RELEASE_WINDOW
from .data_provider import DAILY_BASIC_FIELDS, FINANCIAL_INDICATOR_FIELDS
from .db import execute, fetch_one
from .macro_releases import MACRO_KIND, MACRO_SYMBOL, MACRO_TOOL, macro_evidence_digest
from .fund_event_research import (
    DIVIDEND_ANNOUNCEMENT_DATE,
    DIVIDEND_KIND,
    DIVIDEND_SYMBOL,
    HOLDINGS_KIND,
    HOLDINGS_REPORT_DATE,
    HOLDINGS_SYMBOL,
    SPLIT_END_DATE,
    SPLIT_KIND,
    SPLIT_START_DATE,
    SPLIT_SYMBOL,
)
from .fund_research import ETF_PRICE_SHARE_KIND, FUND_NAV_KIND, MAX_FUND_CALENDAR_DAYS, MAX_FUND_SESSIONS
from .index_catalog import SUPPORTED_INDEX_SYMBOLS
from .ml_regime import BENCHMARK_SYMBOL
from .index_history import (
    INDEX_PAGE_DEFAULT,
    INDEX_PAGE_MAX,
    INDEX_PAGE_MAX_OFFSET,
    INDEX_PUBLICATION_EARLIEST_TIME,
    SUPPORTED_INDEX_HISTORY_SYMBOLS,
)
from .index_valuation import INDEX_VALUATION_FIELDS, INDEX_VALUATION_SYMBOL
from .industry_preparation import (
    BREADTH_REPAIR_KIND, COMPARISON_FIELDS, COMPARISON_INDEXES, INDUSTRY_REPAIR_KIND, INDUSTRY_REPAIR_KINDS,
    MAX_COMPARISON_SESSIONS, MAX_INDUSTRY_CALENDAR_DAYS, SW2021_SYMBOL,
)


_DATASETS = (
    {
        "id": "stock_daily", "label": "A 股日线", "endpoint": "daily",
        "market": "沪深 A 股", "asset_type": "stock", "modes": ["trade_date", "series"],
        "fields": ["open", "high", "low", "close", "volume", "amount"],
        "units": {"price": "cny", "volume": "lots", "amount": "thousand_cny"},
        "read_tool": "byq_market_daily", "backtest_use": "bars",
    },
    {
        "id": "stock_valuation", "label": "A 股单日估值", "endpoint": "daily_basic",
        "market": "沪深 A 股", "asset_type": "stock", "modes": ["trade_date"],
        "fields": list(DAILY_BASIC_FIELDS[2:]),
        "units": {
            **dict.fromkeys(("turnover_rate", "turnover_rate_f", "dv_ratio", "dv_ttm"), "percent"),
            **dict.fromkeys(("volume_ratio", "pe", "pe_ttm", "pb", "ps", "ps_ttm"), "ratio"),
            **dict.fromkeys(("total_share", "float_share", "free_share"), "ten_thousand_shares"),
            **dict.fromkeys(("total_mv", "circ_mv"), "ten_thousand_cny"),
        },
        "read_tool": "byq_market_valuation", "backtest_use": "declared_fields",
    },
    {
        "id": "stock_fundamentals", "label": "A 股时点财务", "endpoint": "fina_indicator",
        "market": "沪深 A 股", "asset_type": "stock", "modes": ["as_of"],
        "fields": list(FINANCIAL_INDICATOR_FIELDS[3:-1]),
        "units": {
            **dict.fromkeys(FINANCIAL_INDICATOR_FIELDS[3:-1], "percent"),
            "eps": "cny_per_share",
        },
        "read_tool": "byq_market_fundamentals", "backtest_use": "declared_fields",
    },
    {
        "id": "index_daily", "label": "宽基指数日线", "endpoint": "index_daily",
        "market": "沪深 300、中证 500", "asset_type": "index", "modes": ["series"],
        "symbols": sorted(SUPPORTED_INDEX_HISTORY_SYMBOLS),
        "fields": ["open", "high", "low", "close", "pre_close", "volume", "amount"],
        "units": {"price": "index_point", "volume": "lots", "amount": "thousand_cny"},
        "read_tool": "byq_market_index_daily", "backtest_use": "benchmark",
        "preparation_scope": "conversation_index_history",
    },
    {
        "id": "index_valuation", "label": "指数历史估值", "endpoint": "index_dailybasic",
        "market": "中证 500", "asset_type": "index", "modes": ["series"], "symbols": [INDEX_VALUATION_SYMBOL],
        "fields": sorted(INDEX_VALUATION_FIELDS), "units": dict.fromkeys(sorted(INDEX_VALUATION_FIELDS), "ratio"),
        "read_tool": "byq_market_index_daily", "backtest_use": "declared_fields",
        "preparation_scope": "conversation_index_valuation",
    },
    {
        "id": FUND_NAV_KIND, "label": FUND_SCOPES[FUND_NAV_KIND]["label"], "endpoint": "fund_nav",
        "market": "场外基金", "asset_type": "fund", "modes": ["series", "as_of"],
        "symbols": [FUND_SCOPES[FUND_NAV_KIND]["symbol"]],
        "read_bases": ["unit_nav", "adj_nav"], "preparation_bases": ["unit_nav"],
        "preparation_cutoff": "end_date",
        "fields": ["nav_date", "ann_date", "unit_nav", "accum_nav", "adj_nav",
                   "return_ratio", "maximum_drawdown_ratio"],
        "units": {"nav": "cny_per_share", "return_ratio": "ratio", "maximum_drawdown_ratio": "ratio"},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": FUND_NAV_KIND, "preparation_scope": FUND_NAV_KIND,
        "max_calendar_days": MAX_FUND_CALENDAR_DAYS, "max_verified_sessions": MAX_FUND_SESSIONS,
    },
    {
        "id": ETF_PRICE_SHARE_KIND, "label": FUND_SCOPES[ETF_PRICE_SHARE_KIND]["label"],
        "endpoint": "fund_daily", "market": "上交所 ETF", "asset_type": "fund", "modes": ["series"],
        "symbols": [FUND_SCOPES[ETF_PRICE_SHARE_KIND]["symbol"]],
        "fields": ["trade_date", "etf_close", "benchmark_close", "share_ten_thousand",
                   "etf_price_return_ratio", "benchmark_price_return_ratio", "share_change_ten_thousand",
                   "share_change_ratio"],
        "units": {"etf_close": "cny_per_share", "benchmark_close": "index_point",
                  "share_ten_thousand": "ten_thousand_shares", "share_change_ten_thousand": "ten_thousand_shares",
                  "etf_price_return_ratio": "ratio", "benchmark_price_return_ratio": "ratio",
                  "share_change_ratio": "ratio"},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": ETF_PRICE_SHARE_KIND, "preparation_scope": ETF_PRICE_SHARE_KIND,
        "max_calendar_days": MAX_FUND_CALENDAR_DAYS, "max_verified_sessions": MAX_FUND_SESSIONS,
    },
    {
        "id": HOLDINGS_KIND, "label": FUND_SCOPES[HOLDINGS_KIND]["label"], "endpoint": "fund_portfolio",
        "market": "上交所 ETF", "asset_type": "fund", "modes": ["as_of"], "symbols": [HOLDINGS_SYMBOL],
        "fields": ["report_period", "report_announcement_date", "report_scope", "positions",
                   "concentration_denominator", "index_top10_nav_ratio_percent", "official_sector_summary"],
        "units": {"market_value_cny": "cny", "amount": "shares", "index_top10_nav_ratio_percent": "percent"},
        "qualification_window": {"start_date": HOLDINGS_REPORT_DATE, "end_date": HOLDINGS_REPORT_DATE},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": HOLDINGS_KIND, "preparation_scope": HOLDINGS_KIND,
    },
    {
        "id": DIVIDEND_KIND, "label": FUND_SCOPES[DIVIDEND_KIND]["label"], "endpoint": "fund_div",
        "market": "上交所 ETF", "asset_type": "fund", "modes": ["as_of"], "symbols": [DIVIDEND_SYMBOL],
        "fields": ["ann_date", "record_date", "ex_date", "pay_date", "div_cash", "timeline"],
        "units": {"div_cash": "cny_per_share"},
        "qualification_window": {"start_date": DIVIDEND_ANNOUNCEMENT_DATE, "end_date": DIVIDEND_ANNOUNCEMENT_DATE},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": DIVIDEND_KIND, "preparation_scope": DIVIDEND_KIND,
    },
    {
        "id": SPLIT_KIND, "label": FUND_SCOPES[SPLIT_KIND]["label"], "endpoint": "fund_adj",
        "market": "上交所 ETF", "asset_type": "fund", "modes": ["series"], "symbols": [SPLIT_SYMBOL],
        "fields": ["trade_date", "raw_close_cny", "adj_factor", "factor_adjusted_close_cny",
                   "split_adjusted_price_reference_return", "share_ten_thousand"],
        "units": {"raw_close_cny": "cny_per_share", "share_ten_thousand": "ten_thousand_shares",
                  "adj_factor": "ratio", "split_adjusted_price_reference_return": "ratio"},
        "qualification_window": {"start_date": SPLIT_START_DATE, "end_date": SPLIT_END_DATE},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": SPLIT_KIND, "preparation_scope": SPLIT_KIND,
    },
    {
        "id": INDUSTRY_REPAIR_KIND, "label": "申万一级与宽基对照", "endpoint": "sw_daily",
        "market": "申万一级、沪深 300、中证 500、中证 1000", "asset_type": "index", "modes": ["series"],
        "symbols": list(COMPARISON_INDEXES),
        "fields": list(COMPARISON_FIELDS),
        "units": {"close": "index_point", "amount_ten_thousand_cny": "ten_thousand_cny", "pe": "ratio", "pb": "ratio"},
        "read_tool": "byq_market_industry_comparison", "backtest_use": "not_eligible",
        "segment_sessions": MAX_COMPARISON_SESSIONS, "calendar_segment_days": MAX_INDUSTRY_CALENDAR_DAYS,
        "date_semantics": "整个研究区间一次提交，按交易日历自动分段，按全区间核验与计算，长区间明细只展示首尾。",
        "benchmark_fields": ["close"], "preparation_scope": INDUSTRY_REPAIR_KIND,
        "preparation_symbols": [SW2021_SYMBOL],
        "breadth": {
            "mode": "breadth", "min_verified_sessions": 2, "member_detail_max_page": 200,
            "preparation_scope": BREADTH_REPAIR_KIND, "preparation_role": "research",
            "preparation_symbols": [SW2021_SYMBOL],
            "measure": "fixed base-date membership, adjusted closing returns",
        },
    },
    {
        "id": BREADTH_REPAIR_KIND, "label": "申万一级历史成分与行业广度",
        "endpoint": "index_member_all", "market": "申万一级", "asset_type": "industry", "modes": ["breadth"],
        "symbols": [SW2021_SYMBOL], "preparation_symbols": [SW2021_SYMBOL],
        "fields": ["industries", "members", "up_ratio", "median_return"],
        "units": {"up_ratio": "ratio", "median_return": "ratio"},
        "read_tool": "byq_market_industry_comparison", "backtest_use": "not_eligible",
        "preparation_scope": BREADTH_REPAIR_KIND, "calendar_segment_days": MAX_INDUSTRY_CALENDAR_DAYS,
        "date_semantics": "整个研究区间一次提交，按交易日历自动分段，按全区间核验与计算，长区间明细只展示首尾。",
        "min_verified_sessions": 2, "segment_sessions": MAX_COMPARISON_SESSIONS,
        "member_detail_max_page": 200,
    },
)

_DATASETS += ({
    "id": MACRO_KIND, "label": "中国宏观官方历史发布样本", "endpoint": "nbs_dated_release",
    "market": "中国全国", "asset_type": "macro", "modes": ["as_of"], "symbols": [MACRO_SYMBOL],
    "fields": ["gdp_annual", "gdp_quarter", "cpi", "ppi", "manufacturing_pmi"],
    "units": {"nominal_cny_100m": "cny_100m", "yoy_pct": "percent", "mom_pct": "percent", "index_points": "index_points"},
    "read_tool": MACRO_TOOL, "backtest_use": "not_eligible", "preparation_scope": MACRO_KIND,
    "data_source": "National Bureau of Statistics of China dated official releases",
    "qualification_periods": MACRO_PERIODS,
},)

_DATASETS += ({
    "id": SERIES_KIND, "label": "个股、基金、指数与宏观序列", "endpoint": SERIES_KIND,
    "market": "境内个股、基金、ETF、指数及中国宏观指标", "asset_type": "series", "modes": ["series"],
    "fields": [*SERIES_FIELDS, *STUDIES, "fund_screen"], "endpoints": [*SERIES_FIELDS, *STUDIES, "fund_screen"],
    "endpoint_fields": {**SERIES_FIELDS, **STUDIES, "fund_screen": ["fund_basic", "fund_manager", "fund_nav", "fund_portfolio", "fund_daily"]},
    "read_tool": SERIES_TOOL, "backtest_use": "not_eligible", "preparation_scope": SERIES_KIND,
    "units": {"fd_share": "万份", "gdp": "累计亿元", "nt_yoy": "%", "ppi_yoy": "%", "pmi010000": "指数点"},
    "date_semantics": "另可用 byq_market_series 的 macro_local 只读已同步宏观数据。先用 catalog 的 macro 查询实际覆盖和 symbol；NBS_GDP 可指定 as_of_date。旧官方发布样本不代表同步库覆盖。macro_local 不可申请补数。上海日期截至昨日。查清单、统计或翻页用能力工具 catalog，无需日期。区间研究用 fund_screen，场内全部、场外全部或主题及类别加 #全部 自动全量分批，#深度 另核验经理净值和持仓。仅指定序号 #起序-止序 时单批最多40只，按实际预算披露缺口，symbol 为2至12字中文主题，可加 ETF/LOF/QDII/股票型/混合型/债券型/货币型 后缀或仅用类别，场内在最前加场内，单只用六位.OF/.SH/.SZ。场外单项可查 fund_nav、fund_portfolio（含季末）、fund_div。行情、份额及复权因子仅限上市基金。观测日或期末日，分红按公告日。非历史发布版本。长区间自动分段，个股按接口容量分段，基金与指数每段60天、宏观366天。个股财务按报告期查询，ALL 仅限财务指标及三大报表单季筛选。披露日程、预告、快报、审计意见、主营构成限单股，事件不保证连续覆盖。基期须明确包含在请求区间。个股资金、龙虎榜、两融、持股、质押、解禁、增减持及回购按单股查询。margin 按 SSE/SZSE/BSE，moneyflow_hsgt 用 HSGT。没有事件记录不等于无风险。fund_peer 按单只基金代码找同指数或同类并统计。fund_benchmark 按代码或 ALL 读当前关联或基准库。fund_filing 按上报日期，ALL 或中文关键词，不代表已发行。",
},)

_INDEX_RESEARCH_CONTRACT = {
    "date_range": "inclusive_trade_dates",
    "pagination": {
        "default_limit": INDEX_PAGE_DEFAULT, "max_limit": INDEX_PAGE_MAX,
        "max_offset": INDEX_PAGE_MAX_OFFSET,
    },
    "version": {
        "parameter": "data_version", "format": "sha256",
        "required_after_first_page": True,
        "scope": ["symbols", "start_date", "end_date", "fields"],
        "on_mismatch": "version_changed",
    },
}


def capability_preparation_scope(capability_id: object) -> str | None:
    """Only registered capabilities with an accepted conversation scope may prepare data."""
    if not isinstance(capability_id, str):
        return None
    return next((item["preparation_scope"] for item in _DATASETS
                 if item["id"] == capability_id
                 and item.get("preparation_scope") in {
                     "conversation_index_history", "conversation_index_valuation", FUND_NAV_KIND, ETF_PRICE_SHARE_KIND,
                     *INDUSTRY_REPAIR_KINDS, HOLDINGS_KIND, DIVIDEND_KIND, SPLIT_KIND, MACRO_KIND, SERIES_KIND,
                 }), None)


def _credential_state(connection, *, cipher_ready: bool) -> tuple[str, tuple[str, int] | None]:
    # Do not select envelopes or decrypt a credential just to list capabilities.
    rows = execute(connection, """SELECT credential_id,version FROM credentials
        WHERE provider='tushare' AND purpose='tushare_token' AND scope='system' AND status='active' LIMIT 2""")
    if rows:
        if len(rows) == 1 and cipher_ready:
            return "configured", (rows[0]["credential_id"], rows[0]["version"])
        return "unavailable", None
    return ("configured" if os.environ.get("TUSHARE_TOKEN", "").strip() else "missing"), None


def market_data_capabilities(connection, *, cipher_ready: bool = False) -> dict[str, object]:
    """Date bounds are observations. Exact scope and provider access require their own checks."""
    execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    credential, identity = _credential_state(connection, cipher_ready=cipher_ready)
    bounds = {
        "stock_daily": ("trade_date", fetch_one(connection, """
            SELECT min(trade_date) AS start_date, max(trade_date) AS end_date
            FROM market_daily_bars WHERE data_source='tushare'
                AND asset_type='stock' AND adjust='none'
        """)),
        "stock_valuation": ("trade_date", fetch_one(connection, """
            SELECT min(trade_date) AS start_date, max(trade_date) AS end_date
            FROM market_daily_basic_completeness
        """)),
        "stock_fundamentals": ("announcement_date", fetch_one(connection, """
            SELECT min(announcement_date) AS start_date, max(announcement_date) AS end_date
            FROM market_financial_indicators WHERE data_source='tushare'
        """)),
        "index_valuation": ("trade_date", fetch_one(connection, """
            SELECT min(trade_date) AS start_date, max(trade_date) AS end_date
            FROM market_index_daily_basic WHERE index_symbol=:symbol AND data_source='tushare'
        """, {"symbol": INDEX_VALUATION_SYMBOL})),
        INDUSTRY_REPAIR_KIND: ("trade_date", fetch_one(connection, """
            SELECT min(trade_date) AS start_date, max(trade_date) AS end_date
            FROM market_sw2021_level1_sessions
        """)),
        BREADTH_REPAIR_KIND: ("trade_date", fetch_one(connection, """
            SELECT min(start_date) AS start_date, max(end_date) AS end_date
            FROM market_sw2021_breadth_snapshots
        """)),
    }
    for scope_kind, series, date_field in (
        (FUND_NAV_KIND, "nav", "nav_date"), (ETF_PRICE_SHARE_KIND, "fund_daily", "trade_date"),
    ):
        bounds[scope_kind] = (date_field, fetch_one(connection, """
            SELECT min(observation.value ->> CAST(:date_field AS text)) AS start_date,
                   max(observation.value ->> CAST(:date_field AS text)) AS end_date
            FROM market_fund_research_snapshots AS snapshot
            CROSS JOIN LATERAL jsonb_array_elements(
                snapshot.snapshot_json -> 'observations' -> CAST(:series AS text)
            ) AS observation
            WHERE snapshot.scope_kind=:scope_kind
              AND (:series <> 'nav' OR observation.value ->> 'ann_date'
                  < to_char(now() AT TIME ZONE 'Asia/Shanghai', 'YYYYMMDD'))
        """, {"scope_kind": scope_kind, "series": series, "date_field": date_field}))
    for scope_kind, date_field in (
        (HOLDINGS_KIND, "report_period"), (DIVIDEND_KIND, "announcement_date"), (SPLIT_KIND, "trade_date"),
    ):
        bounds[scope_kind] = (date_field, fetch_one(connection, """
            SELECT start_date, end_date FROM market_fund_event_research_snapshots
            WHERE scope_kind=:scope_kind AND snapshot_json->>'coverage_complete'='true'
            ORDER BY imported_at DESC, data_version DESC LIMIT 1
        """, {"scope_kind": scope_kind}))
    index_windows = []
    for symbol in sorted(SUPPORTED_INDEX_HISTORY_SYMBOLS):
        result = fetch_one(connection, """
            SELECT min(trade_date) AS start_date, max(trade_date) AS end_date
            FROM market_index_daily WHERE index_symbol=:symbol AND data_source='tushare'
        """, {"symbol": symbol})
        if result and result["start_date"] is not None:
            index_windows.append({"symbol": symbol, **result})
    observations = {
        dataset: {
            "date_field": date_field,
            "windows": [result] if result and result["start_date"] is not None else [],
        } for dataset, (date_field, result) in bounds.items()
    }
    macro_ready = fetch_one(connection, """SELECT 1 AS present FROM market_macro_release_snapshots
        WHERE data_version=:digest""", {"digest": macro_evidence_digest()})
    observations[MACRO_KIND] = {"date_field": "announcement_date", "windows": (
        [dict(MACRO_RELEASE_WINDOW)] if macro_ready else []
    )}
    observations["index_daily"] = {"date_field": "trade_date", "windows": index_windows}
    checked_at = datetime.now(timezone.utc).isoformat()

    # The directory is shared. Do not disclose symbols, timestamps or precise
    # request windows from another workspace's demand history.
    series_counts = execute(connection, """SELECT endpoint, count(*) AS snapshot_count
        FROM market_series_snapshots WHERE jsonb_array_length(rows_json)>0 GROUP BY endpoint ORDER BY endpoint""")
    observations[SERIES_KIND] = {"date_field": "request_range", "windows": [], "cached_series": series_counts}
    assets = market_assets(connection, checked_at=checked_at, credential=identity,
        endpoints=[*SERIES_FIELDS, "etf_basic", "mkt_idx_bmk", "csrc_fund_new", "fund_manager", "fina_indicator_vip", "income_vip", "balancesheet_vip", "cashflow_vip", *(item["endpoint"] for item in _DATASETS if item["id"] not in (MACRO_KIND, SERIES_KIND))])
    access = {item["endpoint"]: {key: item[key] for key in ("status", "checked_at", "source")}
              for item in assets["interfaces"] if item["credential_binding"] == "current"}

    def catalog_entry(dataset: dict[str, object]) -> dict[str, object]:
        observed = observations[dataset["id"]]
        embedded = dataset["id"] == MACRO_KIND
        sample = embedded or dataset["id"] in FUND_SCOPES
        generic_scope = capability_preparation_scope(dataset["id"])
        index_contract = {}
        if generic_scope in {"conversation_index_history", "conversation_index_valuation"}:
            valuation = generic_scope == "conversation_index_valuation"
            index_contract = {
                "research_contract": {
                    **_INDEX_RESEARCH_CONTRACT,
                    "publication": {
                        "applies_to": ["preparation", "unsealed_read"],
                        "timezone": "Asia/Shanghai",
                        "earliest_scheduled_time": INDEX_PUBLICATION_EARLIEST_TIME,
                        "wait_for_configured_schedule": True,
                        "allow_verified_closed_session": valuation,
                    },
                },
            }
        return {
            **dataset,
            **index_contract,
            "capability_id": dataset["id"],
            "source_kind": "embedded_official" if embedded else "tushare",
            "scope_version": "market-scopes.v1",
            "scope_type": "qualified_sample" if sample else "bounded" if "symbols" in dataset else "general",
            "observed_coverage": observed,
            "availability": {
                "credential": {"status": "not_required" if embedded else credential, "checked_at": checked_at},
                "provider_access": access.get(dataset["endpoint"], {
                    "status": "not_required" if embedded else "unknown", "checked_at": None, "source": None,
                }),
                "persisted_coverage": {
                    "status": ("snapshots_observed" if observed.get("cached_series") else
                               "bounds_observed" if observed["windows"] else "no_rows_observed"),
                    "checked_at": checked_at, "source": "byq_database_snapshot",
                },
                "generic_preparation": {
                    "status": "bounded_scope_registered" if generic_scope else "not_registered",
                    "checked_at": checked_at, "source": "byq_capability_registry",
                },
                "backtest_eligibility": {
                    "status": "not_eligible" if dataset["backtest_use"] == "not_eligible" else "requires_approved_strategy",
                    "checked_at": None,
                    "source": None,
                },
            },
        }

    datasets = [catalog_entry(dataset) for dataset in _DATASETS]
    return {
        "schema_version": "market-data-capabilities.v1",
        "answer_guidance": inventory_answer(datasets, assets),
        "asset_status": assets,
        "index_uses": [
            {"purpose": "指数成分选池", "symbols": list(SUPPORTED_INDEX_SYMBOLS)},
            {"purpose": "专项基准日线（通用查询不限此列）", "symbols": sorted(SUPPORTED_INDEX_HISTORY_SYMBOLS)},
            {"purpose": "策略声明估值（通用查询不限此列）", "symbols": [INDEX_VALUATION_SYMBOL]},
            {"purpose": "行业对照", "symbols": list(COMPARISON_INDEXES)},
            {"purpose": "机器学习市场状态基准", "symbols": [BENCHMARK_SYMBOL]},
        ],
        "provider": "tushare",
        "provider_access_checked": False,
        "coverage_completeness_claimed": False,
        "datasets": datasets,
    }
