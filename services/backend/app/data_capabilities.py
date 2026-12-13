"""Read-only catalogue of supported market-data queries and observed storage."""

from datetime import datetime, timezone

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
        "id": FUND_NAV_KIND, "label": "永赢医药创新智选混合 A 净值", "endpoint": "fund_nav",
        "market": "场外基金", "asset_type": "fund", "modes": ["series", "as_of"],
        "symbols": ["015915.OF"],
        "fields": ["nav_date", "ann_date", "unit_nav", "accum_nav", "adj_nav",
                   "return_ratio", "maximum_drawdown_ratio"],
        "units": {"nav": "cny_per_share", "return_ratio": "ratio", "maximum_drawdown_ratio": "ratio"},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": FUND_NAV_KIND, "preparation_scope": FUND_NAV_KIND,
        "max_calendar_days": MAX_FUND_CALENDAR_DAYS, "max_verified_sessions": MAX_FUND_SESSIONS,
    },
    {
        "id": ETF_PRICE_SHARE_KIND, "label": "国联安半导体 ETF 价格、份额与沪深 300",
        "endpoint": "fund_daily", "market": "上交所 ETF", "asset_type": "fund", "modes": ["series"],
        "symbols": ["512480.SH"],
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
        "id": HOLDINGS_KIND, "label": "国联安半导体 ETF 四季报持仓", "endpoint": "fund_portfolio",
        "market": "上交所 ETF", "asset_type": "fund", "modes": ["as_of"], "symbols": [HOLDINGS_SYMBOL],
        "fields": ["report_period", "report_announcement_date", "report_scope", "positions",
                   "concentration_denominator", "index_top10_nav_ratio_percent", "official_sector_summary"],
        "units": {"market_value_cny": "cny", "amount": "shares", "index_top10_nav_ratio_percent": "percent"},
        "qualification_window": {"start_date": HOLDINGS_REPORT_DATE, "end_date": HOLDINGS_REPORT_DATE},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": HOLDINGS_KIND, "preparation_scope": HOLDINGS_KIND,
    },
    {
        "id": DIVIDEND_KIND, "label": "上证红利 ETF 现金分红", "endpoint": "fund_div",
        "market": "上交所 ETF", "asset_type": "fund", "modes": ["as_of"], "symbols": [DIVIDEND_SYMBOL],
        "fields": ["ann_date", "record_date", "ex_date", "pay_date", "div_cash", "timeline"],
        "units": {"div_cash": "cny_per_share"},
        "qualification_window": {"start_date": DIVIDEND_ANNOUNCEMENT_DATE, "end_date": DIVIDEND_ANNOUNCEMENT_DATE},
        "read_tool": "byq_market_fund_research", "backtest_use": "not_eligible",
        "admin_preparation_scope": DIVIDEND_KIND, "preparation_scope": DIVIDEND_KIND,
    },
    {
        "id": SPLIT_KIND, "label": "国联安半导体 ETF 份额拆分", "endpoint": "fund_adj",
        "market": "上交所 ETF", "asset_type": "fund", "modes": ["series"], "symbols": [SPLIT_SYMBOL],
        "fields": ["trade_date", "raw_close_cny", "adj_factor", "factor_adjusted_close_cny",
                   "split_adjusted_price_reference_return_20260702_to_20260703", "share_ten_thousand"],
        "units": {"raw_close_cny": "cny_per_share", "share_ten_thousand": "ten_thousand_shares",
                  "adj_factor": "ratio", "split_adjusted_price_reference_return_20260702_to_20260703": "ratio"},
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
        "max_verified_sessions": MAX_COMPARISON_SESSIONS, "max_calendar_days": MAX_INDUSTRY_CALENDAR_DAYS,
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
        "preparation_scope": BREADTH_REPAIR_KIND, "max_calendar_days": MAX_INDUSTRY_CALENDAR_DAYS,
        "min_verified_sessions": 2, "max_verified_sessions": MAX_COMPARISON_SESSIONS,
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
    "qualification_periods": {"gdp_annual": ["2024"], "gdp_quarter": ["2026Q1"],
                              "cpi": ["2026-03"], "ppi": ["2026-03"], "manufacturing_pmi": ["2026-03"]},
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
                     *INDUSTRY_REPAIR_KINDS, HOLDINGS_KIND, DIVIDEND_KIND, SPLIT_KIND, MACRO_KIND,
                 }), None)


def market_data_capabilities(connection) -> dict[str, object]:
    """Date bounds are observations. Exact scope and provider access require their own checks."""
    execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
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
        [{"start_date": "20250117", "end_date": "20260416"}] if macro_ready else []
    )}
    observations["index_daily"] = {"date_field": "trade_date", "windows": index_windows}
    checked_at = datetime.now(timezone.utc).isoformat()

    def catalog_entry(dataset: dict[str, object]) -> dict[str, object]:
        observed = observations[dataset["id"]]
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
            "observed_coverage": observed,
            "availability": {
                "provider_access": {"status": "unknown", "checked_at": None, "source": None},
                "persisted_coverage": {
                    "status": "bounds_observed" if observed["windows"] else "no_rows_observed",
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

    return {
        "schema_version": "market-data-capabilities.v1",
        "provider": "tushare",
        "provider_access_checked": False,
        "coverage_completeness_claimed": False,
        "datasets": [catalog_entry(dataset) for dataset in _DATASETS],
    }
