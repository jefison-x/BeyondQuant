"""Read-only catalogue of supported market-data queries and observed storage."""

from datetime import datetime, timezone

from .data_provider import DAILY_BASIC_FIELDS, FINANCIAL_INDICATOR_FIELDS
from .db import execute, fetch_one
from .index_history import (
    INDEX_PAGE_DEFAULT,
    INDEX_PAGE_MAX,
    INDEX_PAGE_MAX_OFFSET,
    INDEX_PUBLICATION_EARLIEST_TIME,
    SUPPORTED_INDEX_HISTORY_SYMBOLS,
)
from .index_valuation import INDEX_VALUATION_FIELDS, INDEX_VALUATION_SYMBOL
from .industry_preparation import COMPARISON_INDEXES, MAX_COMPARISON_SESSIONS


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
        "id": "sw2021_comparison", "label": "申万一级与宽基对照", "endpoint": "sw_daily",
        "market": "申万一级、沪深 300、中证 500、中证 1000", "asset_type": "index", "modes": ["series"],
        "symbols": list(COMPARISON_INDEXES),
        "fields": ["close", "amount_ten_thousand_cny", "pe", "pb"],
        "units": {"close": "index_point", "amount_ten_thousand_cny": "ten_thousand_cny", "pe": "ratio", "pb": "ratio"},
        "read_tool": "byq_market_industry_comparison", "backtest_use": "not_eligible",
        "max_verified_sessions": MAX_COMPARISON_SESSIONS,
        "benchmark_fields": ["close"],
        "breadth": {
            "mode": "breadth", "min_verified_sessions": 2, "member_detail_max_page": 200,
            "preparation_scope": "sw2021_breadth", "preparation_role": "admin",
            "measure": "fixed base-date membership, adjusted closing returns",
        },
    },
)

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
                     "conversation_index_history", "conversation_index_valuation",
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
        "sw2021_comparison": ("trade_date", fetch_one(connection, """
            SELECT min(trade_date) AS start_date, max(trade_date) AS end_date
            FROM market_sw2021_level1_sessions
        """)),
    }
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
    observations["index_daily"] = {"date_field": "trade_date", "windows": index_windows}
    checked_at = datetime.now(timezone.utc).isoformat()

    def catalog_entry(dataset: dict[str, object]) -> dict[str, object]:
        observed = observations[dataset["id"]]
        generic_scope = capability_preparation_scope(dataset["id"])
        index_contract = {}
        if generic_scope:
            valuation = generic_scope == "conversation_index_valuation"
            index_contract = {
                "research_contract": {
                    **_INDEX_RESEARCH_CONTRACT,
                    "publication": {
                        "applies_to": ["preparation", "unsealed_read"] if valuation else ["preparation"],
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
