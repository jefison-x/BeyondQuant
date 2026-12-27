from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256
from functools import wraps
from typing import Any, Callable, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError

from .tushare_budget import Budget, DailyLimit, shared_store


DAILY_FIELDS = (
    "ts_code",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "change",
    "pct_chg",
    "vol",
    "amount",
)
TRADE_CALENDAR_FIELDS = (
    "exchange",
    "cal_date",
    "is_open",
    "pretrade_date",
)
SECURITY_MASTER_FIELDS = (
    "ts_code",
    "symbol",
    "name",
    "area",
    "industry",
    "market",
    "exchange",
    "list_status",
    "list_date",
    "delist_date",
    "is_hs",
)
PRICE_LIMIT_FIELDS = ("trade_date", "ts_code", "pre_close", "up_limit", "down_limit")
SUSPENSION_FIELDS = ("ts_code", "trade_date", "suspend_timing", "suspend_type")
ADJUSTMENT_FACTOR_FIELDS = ("ts_code", "trade_date", "adj_factor")
CORPORATE_ACTION_FIELDS = (
    "ts_code", "end_date", "ann_date", "div_proc", "stk_div", "stk_bo_rate",
    "stk_co_rate", "cash_div", "cash_div_tax", "record_date", "ex_date",
    "pay_date", "div_listdate", "imp_ann_date",
)
INDEX_DAILY_FIELDS = (
    "ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
    "change", "pct_chg", "vol", "amount",
)
INDEX_WEIGHT_FIELDS = ("index_code", "con_code", "trade_date", "weight")
SW2021_LEVEL1_FIELDS = ("index_code", "industry_name", "level", "src")
SW_DAILY_RESEARCH_FIELDS = ("ts_code", "trade_date", "close", "amount", "pe", "pb")
SW2021_LEVEL1_COUNT = 31
MAX_SW_DAILY_ROWS = 4_000
_SW_INDEX_CODE = re.compile(r"[0-9]{6}\.SI")
DAILY_BASIC_FIELDS = (
    "ts_code", "trade_date", "turnover_rate", "turnover_rate_f", "volume_ratio",
    "pe", "pe_ttm", "pb", "ps", "ps_ttm", "dv_ratio", "dv_ttm",
    "total_share", "float_share", "free_share", "total_mv", "circ_mv",
)
FINANCIAL_INDICATOR_FIELDS = (
    "ts_code", "ann_date", "end_date", "eps", "roe", "roa",
    "grossprofit_margin", "debt_to_assets", "or_yoy", "netprofit_yoy", "update_flag",
)
MAX_DAILY_ROWS = 6000
MAX_TRADE_CALENDAR_ROWS = 800
MAX_SECURITY_MASTER_ROWS = 10_000
MAX_SESSION_STATUS_ROWS = 6_000
MAX_PRICE_LIMIT_ROWS = 10_000
MAX_INDEX_DAILY_ROWS = 500
MAX_INDEX_WEIGHT_ROWS = 2_000
MAX_FINANCIAL_INDICATOR_ROWS = 100
MAX_QUARANTINED_SECURITY_MASTER_ROWS = 100
FUND_BASIC_FIELDS = (
    "ts_code", "name", "management", "custodian", "fund_type", "found_date",
    "due_date", "list_date", "issue_date", "delist_date", "issue_amount",
    "m_fee", "c_fee", "duration_year", "p_value", "min_amount", "exp_return",
    "benchmark", "status", "invest_type", "type", "trustee", "purc_startdate",
    "redm_startdate", "market",
)
FUND_NAV_FIELDS = (
    "ts_code", "ann_date", "nav_date", "unit_nav", "accum_nav", "accum_div",
    "net_asset", "total_netasset", "adj_nav",
)
FUND_DAILY_FIELDS = (
    "ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
    "change", "pct_chg", "vol", "amount",
)
FUND_SHARE_FIELDS = ("ts_code", "trade_date", "fd_share")
FUND_PORTFOLIO_FIELDS = (
    "ts_code", "ann_date", "end_date", "symbol", "mkv", "amount",
    "stk_mkv_ratio", "stk_float_ratio",
)
FUND_DIV_FIELDS = (
    "ts_code", "ann_date", "imp_anndate", "base_date", "record_date", "ex_date",
    "pay_date", "div_cash", "earpay_date", "net_ex_date",
)
MAX_FUND_BASIC_ROWS = 15_000
MAX_FUND_NAV_ROWS = 10_000
MAX_FUND_DAILY_ROWS = 5_000
MAX_FUND_SHARE_ROWS = 2_000
MAX_FUND_PORTFOLIO_ROWS = 2_000
MAX_FUND_DIV_ROWS = 2_000
MAX_FUND_ADJ_ROWS = 2_000
_MAX_FUND_RANGE_DAYS = 400
_FUND_SYMBOL_PATTERN = re.compile(r"^[0-9]{6}\.(?:SH|SZ|OF)$")
_LISTED_FUND_SYMBOL_PATTERN = re.compile(r"^[0-9]{6}\.(?:SH|SZ)$")
_FUND_MARKETS = {"E", "O"}
# Tushare index_dailybasic: canonical index identity/date plus valuation and
# capital figures. Tushare documents money in yuan and shares in shares, so the
# BYQ contract stores those units explicitly rather than the daily_basic 万元/
# 万股 convention. Rates are percentages; valuation ratios are dimensionless.
INDEX_DAILY_BASIC_FIELDS = (
    "ts_code", "trade_date", "total_mv", "float_mv", "total_share",
    "float_share", "free_share", "turnover_rate", "turnover_rate_f",
    "pe", "pe_ttm", "pb",
)
INDEX_DAILY_BASIC_UNITS = {
    "total_mv": "cny",
    "float_mv": "cny",
    "total_share": "share",
    "float_share": "share",
    "free_share": "share",
    "turnover_rate": "percent",
    "turnover_rate_f": "percent",
    "pe": "ratio",
    "pe_ttm": "ratio",
    "pb": "ratio",
}
MAX_INDEX_DAILY_BASIC_ROWS = 3_000
_MAX_INDEX_DAILY_BASIC_RANGE_DAYS = 400
_SYMBOL_PATTERN = re.compile(r"^[0-9]{6}\.(?:SH|SZ|BJ)$")
_INDEX_SYMBOL_PATTERN = re.compile(r"^[0-9A-Z]{6,12}\.(?:SH|SZ|CSI)$")
_TUSHARE_HISTORICAL_ALIAS_PATTERN = re.compile(r"^T[0-9]{6}\.(?:SH|SZ|BJ)$")
_DATE_PATTERN = re.compile(r"^[0-9]{8}$")
_SECURITY_STATUSES = ("L", "P", "D")
_EXCHANGE_BY_SUFFIX = {"SH": "SSE", "SZ": "SZSE", "BJ": "BSE"}


class ProviderError(RuntimeError):
    """Safe internal base class for provider failures."""


class ProviderCredentialsMissing(ProviderError):
    pass


class ProviderAuthorizationError(ProviderError):
    pass


class ProviderRateLimited(ProviderError):
    pass


class ProviderUnavailable(ProviderError):
    pass


class ProviderProtocolError(ProviderError):
    pass


class ProviderTransport(Protocol):
    def post(self, url: str, payload: dict[str, object], timeout: float) -> "TransportResponse":
        ...


@dataclass(frozen=True)
class TransportResponse:
    status_code: int
    body: bytes


class UrlLibTransport:
    """Small stdlib transport so the provider does not need a new SDK."""

    def post(self, url: str, payload: dict[str, object], timeout: float) -> TransportResponse:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            headers={"content-type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return TransportResponse(response.status, response.read())
        except urllib.error.HTTPError as error:
            return TransportResponse(error.code, error.read())
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ProviderUnavailable("provider transport unavailable") from error


def _validate_date(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    if not _DATE_PATTERN.fullmatch(value):
        raise ValueError(f"{field} must use YYYYMMDD")
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError as error:
        raise ValueError(f"{field} is not a calendar date") from error
    return value


@dataclass(frozen=True)
class DailyRequest:
    """BYQ-owned bounded request semantics for unadjusted A-share daily bars."""

    ts_code: str | None = None
    trade_date: str | None = None
    start_date: str | None = None
    end_date: str | None = None

    def normalized(self) -> "DailyRequest":
        symbol = self.ts_code.upper() if self.ts_code else None
        if symbol is not None and not _SYMBOL_PATTERN.fullmatch(symbol):
            raise ValueError("ts_code must match NNNNNN.SH, NNNNNN.SZ, or NNNNNN.BJ")

        trade_date = _validate_date(self.trade_date, "trade_date")
        start_date = _validate_date(self.start_date, "start_date")
        end_date = _validate_date(self.end_date, "end_date")

        if (start_date is None) != (end_date is None):
            raise ValueError("start_date and end_date must be provided together")
        if trade_date is not None and start_date is not None:
            raise ValueError("trade_date cannot be combined with a date range")
        if start_date is not None and end_date is not None and start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        if symbol is None and trade_date is None:
            if start_date is not None:
                raise ValueError("a date range requires ts_code")
            raise ValueError("an exact trade_date or one ts_code is required")
        if trade_date is None and start_date is None:
            raise ValueError("an exact trade_date or bounded date range is required")

        return DailyRequest(symbol, trade_date, start_date, end_date)

    def provider_params(self) -> dict[str, str]:
        request = self.normalized()
        return {
            key: value
            for key, value in {
                "ts_code": request.ts_code,
                "trade_date": request.trade_date,
                "start_date": request.start_date,
                "end_date": request.end_date,
            }.items()
            if value is not None
        }


@dataclass(frozen=True)
class DailyBar:
    ts_code: str
    trade_date: str
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    pre_close: float | None
    change: float | None
    pct_chg: float | None
    vol: float | None
    amount: float | None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "DailyBar":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider row does not match its fields") from error
        missing = [field for field in DAILY_FIELDS if field not in values]
        if missing:
            raise ProviderProtocolError("provider response omitted daily fields")
        return cls(
            ts_code=str(values["ts_code"]),
            trade_date=str(values["trade_date"]),
            open=_number(values["open"]),
            high=_number(values["high"]),
            low=_number(values["low"]),
            close=_number(values["close"]),
            pre_close=_number(values["pre_close"]),
            change=_number(values["change"]),
            pct_chg=_number(values["pct_chg"]),
            vol=_number(values["vol"]),
            amount=_number(values["amount"]),
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code,
            "trade_date": self.trade_date,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "pre_close": self.pre_close,
            "change": self.change,
            "pct_chg": self.pct_chg,
            "vol": self.vol,
            "amount": self.amount,
        }


def _number(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ProviderProtocolError("provider returned a boolean numeric value")
    try:
        return float(value)
    except (TypeError, ValueError) as error:
        raise ProviderProtocolError("provider returned an invalid numeric value") from error


@dataclass(frozen=True)
class Provenance:
    provider: str
    endpoint: str
    request_fingerprint: str
    retrieved_at: str
    cache_hit: bool
    row_count: int

    def as_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "endpoint": self.endpoint,
            "request_fingerprint": self.request_fingerprint,
            "retrieved_at": self.retrieved_at,
            "cache_hit": self.cache_hit,
            "row_count": self.row_count,
        }


@dataclass(frozen=True)
class DailyResult:
    bars: tuple[DailyBar, ...]
    provenance: Provenance


@dataclass(frozen=True)
class PriceLimit:
    trade_date: str
    ts_code: str
    pre_close: float | None
    up_limit: float
    down_limit: float

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "PriceLimit":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider price-limit row does not match its fields") from error
        if any(field not in values for field in PRICE_LIMIT_FIELDS):
            raise ProviderProtocolError("provider response omitted price-limit fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise ProviderProtocolError("provider returned a non-canonical price-limit symbol")
        trade_date = _validate_date(str(values["trade_date"]), "trade_date")
        up_limit, down_limit = _number(values["up_limit"]), _number(values["down_limit"])
        if trade_date is None or up_limit is None or down_limit is None or up_limit < down_limit:
            raise ProviderProtocolError("provider returned invalid exact price limits")
        return cls(trade_date, symbol, _number(values["pre_close"]), up_limit, down_limit)


@dataclass(frozen=True)
class Suspension:
    ts_code: str
    trade_date: str
    suspend_timing: str | None
    suspend_type: str

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "Suspension":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider suspension row does not match its fields") from error
        if any(field not in values for field in SUSPENSION_FIELDS):
            raise ProviderProtocolError("provider response omitted suspension fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        trade_date = _validate_date(str(values["trade_date"]), "trade_date")
        suspend_type = str(values["suspend_type"] or "").strip().upper()
        if not _SYMBOL_PATTERN.fullmatch(symbol) or trade_date is None or suspend_type not in {"S", "R"}:
            raise ProviderProtocolError("provider returned invalid suspension status")
        timing = str(values["suspend_timing"] or "").strip() or None
        return cls(symbol, trade_date, timing, suspend_type)


@dataclass(frozen=True)
class PriceLimitResult:
    limits: tuple[PriceLimit, ...]
    provenance: Provenance


@dataclass(frozen=True)
class SuspensionResult:
    suspensions: tuple[Suspension, ...]
    provenance: Provenance


@dataclass(frozen=True)
class AdjustmentFactor:
    ts_code: str
    trade_date: str
    adj_factor: float

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "AdjustmentFactor":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider adjustment-factor row does not match its fields") from error
        if any(field not in values for field in ADJUSTMENT_FACTOR_FIELDS):
            raise ProviderProtocolError("provider response omitted adjustment-factor fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        trade_date = _validate_date(str(values["trade_date"]), "trade_date")
        factor = _number(values["adj_factor"])
        if (
            not _SYMBOL_PATTERN.fullmatch(symbol) or trade_date is None or factor is None
            or not math.isfinite(factor) or factor <= 0
        ):
            raise ProviderProtocolError("provider returned an invalid adjustment factor")
        return cls(symbol, trade_date, factor)


@dataclass(frozen=True)
class CorporateAction:
    ts_code: str
    end_date: str
    announcement_date: str | None
    implementation_announcement_date: str | None
    record_date: str | None
    ex_date: str
    pay_date: str | None
    share_listing_date: str | None
    stock_dividend_per_share: float
    bonus_share_ratio: float
    transfer_share_ratio: float
    cash_dividend_net: float
    cash_dividend_gross: float

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "CorporateAction":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider corporate-action row does not match its fields") from error
        if any(field not in values for field in CORPORATE_ACTION_FIELDS):
            raise ProviderProtocolError("provider response omitted corporate-action fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        if not _SYMBOL_PATTERN.fullmatch(symbol) or str(values["div_proc"] or "").strip() != "实施":
            raise ProviderProtocolError("provider returned a non-implemented corporate action")
        try:
            end_date = _validate_date(str(values["end_date"]), "end_date")
            ex_date = _validate_date(str(values["ex_date"]), "ex_date")
            optional_dates = [
                _validate_date(str(values[name]), name) if values[name] not in {None, ""} else None
                for name in ("ann_date", "imp_ann_date", "record_date", "pay_date", "div_listdate")
            ]
        except ValueError as error:
            raise ProviderProtocolError("provider returned an invalid corporate-action date") from error
        amounts = [_number(values[name]) or 0.0 for name in (
            "stk_div", "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
        )]
        if end_date is None or ex_date is None or any(not math.isfinite(item) or item < 0 for item in amounts):
            raise ProviderProtocolError("provider returned invalid corporate-action values")
        if not any(item > 0 for item in amounts):
            raise ProviderProtocolError("provider returned an empty corporate action")
        return cls(symbol, end_date, optional_dates[0], optional_dates[1], optional_dates[2], ex_date,
                   optional_dates[3], optional_dates[4], *amounts)

    def as_dict(self) -> dict[str, object]:
        return {
            "symbol": self.ts_code, "end_date": self.end_date,
            "announcement_date": self.announcement_date,
            "implementation_announcement_date": self.implementation_announcement_date,
            "record_date": self.record_date, "ex_date": self.ex_date,
            "pay_date": self.pay_date, "share_listing_date": self.share_listing_date,
            "cash_dividend_per_share": self.cash_dividend_net or self.cash_dividend_gross,
            "cash_dividend_gross": self.cash_dividend_gross,
            "share_ratio": self.stock_dividend_per_share or (
                self.bonus_share_ratio + self.transfer_share_ratio
            ),
        }


@dataclass(frozen=True)
class AdjustmentFactorResult:
    factors: tuple[AdjustmentFactor, ...]
    provenance: Provenance


@dataclass(frozen=True)
class CorporateActionResult:
    actions: tuple[CorporateAction, ...]
    provenance: Provenance


def _provider_date(value: Any, field: str) -> str:
    try:
        normalized = _validate_date(str(value), field)
    except ValueError as error:
        raise ProviderProtocolError(f"provider returned an invalid {field}") from error
    if normalized is None:
        raise ProviderProtocolError(f"provider omitted {field}")
    return normalized


def _finite_values(values: dict[str, Any], fields: tuple[str, ...]) -> dict[str, float | None]:
    rendered: dict[str, float | None] = {}
    for field in fields:
        number = _number(values[field])
        if number is not None and not math.isfinite(number):
            raise ProviderProtocolError("provider returned a non-finite declared input")
        rendered[field] = number
    return rendered


def _sw_row(fields: list[str], row: list[Any], required: tuple[str, ...]) -> dict[str, Any]:
    try:
        values = dict(zip(fields, row, strict=True))
    except ValueError as error:
        raise ProviderProtocolError("provider SW row does not match its fields") from error
    if len(values) != len(fields) or not set(required).issubset(values):
        raise ProviderProtocolError("provider SW response has missing or duplicate fields")
    return values


@dataclass(frozen=True)
class IndexDailyBar:
    ts_code: str
    trade_date: str
    open: float
    high: float
    low: float
    close: float
    pre_close: float | None
    change: float | None
    pct_chg: float | None
    vol: float | None
    amount: float | None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "IndexDailyBar":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider index-daily row does not match its fields") from error
        if any(field not in values for field in INDEX_DAILY_FIELDS):
            raise ProviderProtocolError("provider response omitted index-daily fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        numbers = _finite_values(values, INDEX_DAILY_FIELDS[2:])
        required = [numbers[name] for name in ("open", "high", "low", "close")]
        if not _INDEX_SYMBOL_PATTERN.fullmatch(symbol) or any(value is None or value <= 0 for value in required):
            raise ProviderProtocolError("provider returned an invalid index-daily row")
        return cls(symbol, _provider_date(values["trade_date"], "trade_date"), *(
            numbers[name] for name in INDEX_DAILY_FIELDS[2:]
        ))


@dataclass(frozen=True)
class IndexWeight:
    index_code: str
    constituent_symbol: str
    trade_date: str
    weight: float

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "IndexWeight":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider index-weight row does not match its fields") from error
        if any(field not in values for field in INDEX_WEIGHT_FIELDS):
            raise ProviderProtocolError("provider response omitted index-weight fields")
        index_code = str(values["index_code"] or "").strip().upper()
        constituent = str(values["con_code"] or "").strip().upper()
        weight = _number(values["weight"])
        if (
            not _INDEX_SYMBOL_PATTERN.fullmatch(index_code)
            or not _SYMBOL_PATTERN.fullmatch(constituent)
            or weight is None or not math.isfinite(weight) or weight < 0
        ):
            raise ProviderProtocolError("provider returned an invalid index weight")
        return cls(index_code, constituent, _provider_date(values["trade_date"], "trade_date"), weight)


@dataclass(frozen=True)
class DailyBasic:
    ts_code: str
    trade_date: str
    values: dict[str, float | None]

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "DailyBasic":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider daily-basic row does not match its fields") from error
        if any(field not in values for field in DAILY_BASIC_FIELDS):
            raise ProviderProtocolError("provider response omitted daily-basic fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise ProviderProtocolError("provider returned an invalid daily-basic symbol")
        return cls(
            symbol,
            _provider_date(values["trade_date"], "trade_date"),
            _finite_values(values, DAILY_BASIC_FIELDS[2:]),
        )


@dataclass(frozen=True)
class FinancialIndicator:
    ts_code: str
    announcement_date: str
    end_date: str
    values: dict[str, float | None]
    update_flag: str | None
    revision_observed_date: str | None = None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FinancialIndicator":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider financial-indicator row does not match its fields") from error
        if any(field not in values for field in FINANCIAL_INDICATOR_FIELDS):
            raise ProviderProtocolError("provider response omitted financial-indicator fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise ProviderProtocolError("provider returned an invalid financial-indicator symbol")
        return cls(
            symbol,
            _provider_date(values["ann_date"], "ann_date"),
            _provider_date(values["end_date"], "end_date"),
            _finite_values(values, FINANCIAL_INDICATOR_FIELDS[3:-1]),
            str(values["update_flag"]).strip() if values["update_flag"] not in {None, ""} else None,
        )


@dataclass(frozen=True)
class IndexDailyResult:
    bars: tuple[IndexDailyBar, ...]
    provenance: Provenance


@dataclass(frozen=True)
class SwIndustry:
    index_code: str
    industry_name: str


@dataclass(frozen=True)
class SwIndustryCatalogue:
    industries: tuple[SwIndustry, ...]
    provenance: Provenance


@dataclass(frozen=True)
class SwIndustryDailyBar:
    index_code: str
    trade_date: str
    close: float
    amount_ten_thousand_cny: float | None
    pe: float | None
    pb: float | None


@dataclass(frozen=True)
class SwIndustryDailyResult:
    bars: tuple[SwIndustryDailyBar, ...]
    provenance: Provenance
    range_proofs: tuple[Provenance, ...] = ()


@dataclass(frozen=True)
class IndexWeightResult:
    weights: tuple[IndexWeight, ...]
    provenance: Provenance


@dataclass(frozen=True)
class DailyBasicResult:
    rows: tuple[DailyBasic, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FinancialIndicatorResult:
    rows: tuple[FinancialIndicator, ...]
    provenance: Provenance


@dataclass(frozen=True)
class TradingCalendarRequest:
    """Bounded SSE session calendar used as the canonical A-share calendar."""

    start_date: str
    end_date: str

    def normalized(self) -> "TradingCalendarRequest":
        start_date = _validate_date(self.start_date, "start_date")
        end_date = _validate_date(self.end_date, "end_date")
        assert start_date is not None and end_date is not None
        if start_date > end_date:
            raise ValueError("start_date must not be after end_date")
        if (datetime.strptime(end_date, "%Y%m%d") - datetime.strptime(start_date, "%Y%m%d")).days > 400:
            raise ValueError("trading calendar range must not exceed 401 days")
        return TradingCalendarRequest(start_date, end_date)


@dataclass(frozen=True)
class TradingSession:
    trade_date: str
    is_open: bool
    previous_open_date: str | None
    exchange: str = "SSE"

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "TradingSession":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider calendar row does not match its fields") from error
        missing = [field for field in TRADE_CALENDAR_FIELDS if field not in values]
        if missing:
            raise ProviderProtocolError("provider response omitted trading-calendar fields")
        exchange = str(values["exchange"] or "").strip().upper()
        if exchange != "SSE":
            raise ProviderProtocolError("provider returned an unexpected trading-calendar exchange")
        try:
            trade_date = _validate_date(str(values["cal_date"]), "cal_date")
            previous = _validate_date(str(values["pretrade_date"]), "pretrade_date") if values["pretrade_date"] else None
        except ValueError as error:
            raise ProviderProtocolError("provider returned an invalid trading-calendar date") from error
        raw_open = values["is_open"]
        if raw_open not in {0, 1, "0", "1"}:
            raise ProviderProtocolError("provider returned an invalid trading-calendar state")
        assert trade_date is not None
        return cls(trade_date, str(raw_open) == "1", previous, exchange)

    def as_dict(self) -> dict[str, object]:
        return {
            "trade_date": self.trade_date,
            "is_open": self.is_open,
            "previous_open_date": self.previous_open_date,
            "exchange": self.exchange,
        }


@dataclass(frozen=True)
class TradingCalendarResult:
    sessions: tuple[TradingSession, ...]
    provenance: Provenance


@dataclass(frozen=True)
class SecurityMasterRequest:
    """Closed, provider-neutral request for the complete A-share stock master."""

    statuses: tuple[str, ...] = _SECURITY_STATUSES

    def normalized(self) -> "SecurityMasterRequest":
        if not isinstance(self.statuses, tuple) or not self.statuses:
            raise ValueError("security master statuses must be a non-empty tuple")
        normalized = tuple(status.upper() for status in self.statuses)
        if len(set(normalized)) != len(normalized) or any(status not in _SECURITY_STATUSES for status in normalized):
            raise ValueError("security master statuses must be unique L, P, or D values")
        return SecurityMasterRequest(tuple(status for status in _SECURITY_STATUSES if status in normalized))


def _bounded_provider_text(value: object, field: str, *, required: bool = False) -> str | None:
    if value is None or str(value).strip() == "":
        if required:
            raise ProviderProtocolError(f"provider returned an empty {field}")
        return None
    text = str(value).strip()
    if len(text) > 128:
        raise ProviderProtocolError(f"provider returned an oversized {field}")
    return text


def _optional_provider_date(value: object, field: str) -> str | None:
    text = _bounded_provider_text(value, field)
    if text is None:
        return None
    try:
        return _validate_date(text, field)
    except ValueError as error:
        raise ProviderProtocolError(f"provider returned an invalid {field}") from error


@dataclass(frozen=True)
class SecurityRecord:
    symbol: str
    local_symbol: str
    name: str
    area: str | None
    industry: str | None
    market: str | None
    exchange: str
    list_status: str
    list_date: str
    delist_date: str | None
    is_hs: str | None
    asset_type: str = "stock"

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any], *, expected_status: str) -> "SecurityRecord":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider security row does not match its fields") from error
        missing = [field for field in SECURITY_MASTER_FIELDS if field not in values]
        if missing:
            raise ProviderProtocolError("provider response omitted security-master fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        if not _SYMBOL_PATTERN.fullmatch(symbol):
            raise ProviderProtocolError("provider returned a non-canonical security symbol")
        local_symbol = str(values["symbol"] or "").strip()
        if local_symbol != symbol[:6]:
            raise ProviderProtocolError("provider returned a mismatched local security symbol")
        exchange = str(values["exchange"] or "").strip().upper()
        if exchange != _EXCHANGE_BY_SUFFIX[symbol[-2:]]:
            raise ProviderProtocolError("provider returned a mismatched security exchange")
        list_status = str(values["list_status"] or "").strip().upper()
        if list_status != expected_status:
            raise ProviderProtocolError("provider returned a security outside the requested status")
        list_date = _optional_provider_date(values["list_date"], "list_date")
        if list_date is None:
            raise ProviderProtocolError("provider returned an empty list_date")
        delist_date = _optional_provider_date(values["delist_date"], "delist_date")
        if delist_date is not None and list_date > delist_date:
            raise ProviderProtocolError("provider returned an invalid security lifecycle")
        return cls(
            symbol=symbol,
            local_symbol=local_symbol,
            name=_bounded_provider_text(values["name"], "name", required=True) or "",
            area=_bounded_provider_text(values["area"], "area"),
            industry=_bounded_provider_text(values["industry"], "industry"),
            market=_bounded_provider_text(values["market"], "market"),
            exchange=exchange,
            list_status=list_status,
            list_date=list_date,
            delist_date=delist_date,
            is_hs=_bounded_provider_text(values["is_hs"], "is_hs"),
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "local_symbol": self.local_symbol,
            "name": self.name,
            "area": self.area,
            "industry": self.industry,
            "market": self.market,
            "exchange": self.exchange,
            "list_status": self.list_status,
            "list_date": self.list_date,
            "delist_date": self.delist_date,
            "is_hs": self.is_hs,
            "asset_type": self.asset_type,
        }


@dataclass(frozen=True)
class QuarantinedSecurityRecord:
    """Bounded evidence for a provider identity outside BYQ's canonical universe."""

    provider_symbol: str
    local_symbol: str
    name: str
    exchange: str
    list_status: str
    list_date: str
    delist_date: str | None
    reason: str = "tushare_historical_alias"

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any], *, expected_status: str) -> "QuarantinedSecurityRecord":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider security row does not match its fields") from error
        missing = [field for field in SECURITY_MASTER_FIELDS if field not in values]
        if missing:
            raise ProviderProtocolError("provider response omitted security-master fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        if not _TUSHARE_HISTORICAL_ALIAS_PATTERN.fullmatch(symbol):
            raise ProviderProtocolError("provider returned a non-canonical security symbol")
        local_symbol = str(values["symbol"] or "").strip().upper()
        if local_symbol != symbol.rsplit(".", 1)[0]:
            raise ProviderProtocolError("provider returned a mismatched local security symbol")
        exchange = str(values["exchange"] or "").strip().upper()
        if exchange != _EXCHANGE_BY_SUFFIX[symbol[-2:]]:
            raise ProviderProtocolError("provider returned a mismatched security exchange")
        list_status = str(values["list_status"] or "").strip().upper()
        if list_status != expected_status:
            raise ProviderProtocolError("provider returned a security outside the requested status")
        list_date = _optional_provider_date(values["list_date"], "list_date")
        if list_date is None:
            raise ProviderProtocolError("provider returned an empty list_date")
        delist_date = _optional_provider_date(values["delist_date"], "delist_date")
        if delist_date is not None and list_date > delist_date:
            raise ProviderProtocolError("provider returned an invalid security lifecycle")
        return cls(
            provider_symbol=symbol,
            local_symbol=local_symbol,
            name=_bounded_provider_text(values["name"], "name", required=True) or "",
            exchange=exchange,
            list_status=list_status,
            list_date=list_date,
            delist_date=delist_date,
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "provider_symbol": self.provider_symbol,
            "local_symbol": self.local_symbol,
            "name": self.name,
            "exchange": self.exchange,
            "list_status": self.list_status,
            "list_date": self.list_date,
            "delist_date": self.delist_date,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SecurityMasterResult:
    records: tuple[SecurityRecord, ...]
    provenance: Provenance
    dataset_id: str
    statuses: tuple[str, ...]
    quarantined: tuple[QuarantinedSecurityRecord, ...] = ()


@dataclass(frozen=True)
class TushareConfig:
    token: str
    api_url: str = "https://api.tushare.pro"
    timeout_seconds: float = 8.0
    max_retries: int = 2
    backoff_seconds: float = 0.25
    cache_ttl_seconds: float = 300.0
    cache_max_entries: int = 128
    # Explicit adapters may opt out for deterministic tests; from_env is conservative.
    request_interval_seconds: float = 0.0
    shared_budget: Budget | None = None

    @classmethod
    def from_env(cls) -> "TushareConfig":
        rules = Budget.from_env()
        return cls(
            token=os.getenv("TUSHARE_TOKEN", "").strip(),
            api_url=os.getenv("TUSHARE_API_URL", "https://api.tushare.pro").strip(),
            timeout_seconds=float(os.getenv("TUSHARE_TIMEOUT_SECONDS", "8")),
            max_retries=int(os.getenv("TUSHARE_MAX_RETRIES", "2")),
            backoff_seconds=float(os.getenv("TUSHARE_BACKOFF_SECONDS", "0.25")),
            cache_ttl_seconds=float(os.getenv("TUSHARE_CACHE_TTL_SECONDS", "300")),
            cache_max_entries=int(os.getenv("TUSHARE_CACHE_MAX_ENTRIES", "128")),
            request_interval_seconds=rules.interval,
            shared_budget=rules,
        )


@dataclass(frozen=True)
class _CacheEntry:
    expires_at: float
    bars: tuple[DailyBar, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FundBasicRequest:
    """Closed request for the ETF (E) or off-exchange (O) fund catalogue."""

    market: str = "E"
    status: str | None = None
    ts_code: str | None = None

    def normalized(self) -> "FundBasicRequest":
        market = str(self.market).strip().upper()
        if market not in _FUND_MARKETS:
            raise ValueError("fund market must be E or O")
        status = None if self.status is None else str(self.status).strip().upper()
        if status is not None and status not in {"D", "I", "L"}:
            raise ValueError("fund status must be D, I or L")
        ts_code = None
        if self.ts_code is not None and str(self.ts_code).strip():
            ts_code = str(self.ts_code).strip().upper()
            if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
                raise ValueError("fund ts_code has invalid format")
            expected_market = "O" if ts_code.endswith(".OF") else "E"
            if market != expected_market:
                raise ValueError("fund ts_code suffix does not match market")
        return FundBasicRequest(market, status, ts_code)

    def provider_params(self) -> dict[str, str]:
        params = {"market": self.market}
        if self.status is not None:
            params["status"] = self.status
        if self.ts_code is not None:
            params["ts_code"] = self.ts_code
        return params


@dataclass(frozen=True)
class FundNavRequest:
    """Bounded fund net-asset-value request for on/off-exchange funds."""

    ts_code: str | None = None
    nav_date: str | None = None
    market: str | None = None
    start_date: str | None = None
    end_date: str | None = None

    def normalized(self) -> "FundNavRequest":
        ts_code = None
        if self.ts_code is not None and str(self.ts_code).strip():
            ts_code = str(self.ts_code).strip().upper()
            if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
                raise ValueError("fund ts_code has invalid format")
        nav_date = _validate_date(self.nav_date, "nav_date")
        start = _validate_date(self.start_date, "start_date")
        end = _validate_date(self.end_date, "end_date")
        if start is not None and end is not None and start > end:
            raise ValueError("start_date must not be after end_date")
        market = None if self.market is None else str(self.market).strip().upper()
        if market is not None and market not in _FUND_MARKETS:
            raise ValueError("fund market must be E or O")
        if ts_code is None and nav_date is None and not (start is not None and end is not None):
            raise ValueError("fund nav requires ts_code, nav_date or a bounded date range")
        return FundNavRequest(ts_code, nav_date, market, start, end)

    def provider_params(self) -> dict[str, str]:
        params: dict[str, str] = {}
        for key in ("ts_code", "nav_date", "market", "start_date", "end_date"):
            value = getattr(self, key)
            if value is not None:
                params[key] = value
        return params


@dataclass(frozen=True)
class FundDailyRequest:
    """Bounded ETF on-exchange daily-bar request for one fund."""

    ts_code: str
    start_date: str
    end_date: str

    def normalized(self) -> "FundDailyRequest":
        ts_code = str(self.ts_code).strip().upper()
        if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ValueError("fund ts_code has invalid format")
        start = _validate_date(self.start_date, "start_date")
        end = _validate_date(self.end_date, "end_date")
        assert start is not None and end is not None
        if start > end or (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > _MAX_FUND_RANGE_DAYS:
            raise ValueError("fund daily range must be ordered and at most 401 days")
        return FundDailyRequest(ts_code, start, end)


@dataclass(frozen=True)
class FundShareRequest:
    """Bounded share-count request for one listed ETF."""

    ts_code: str
    start_date: str
    end_date: str

    def normalized(self) -> "FundShareRequest":
        ts_code = str(self.ts_code).strip().upper()
        if not _LISTED_FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ValueError("fund share ts_code must identify a listed ETF")
        start = _validate_date(self.start_date, "start_date")
        end = _validate_date(self.end_date, "end_date")
        assert start is not None and end is not None
        if start > end or (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > _MAX_FUND_RANGE_DAYS:
            raise ValueError("fund share range must be ordered and at most 401 days")
        return FundShareRequest(ts_code, start, end)

    def provider_params(self) -> dict[str, str]:
        return {"ts_code": self.ts_code, "start_date": self.start_date, "end_date": self.end_date}


@dataclass(frozen=True)
class FundPortfolioRequest:
    """Exact listed-ETF portfolio disclosure request for one report period."""

    ts_code: str
    period: str

    def normalized(self) -> "FundPortfolioRequest":
        ts_code = str(self.ts_code).strip().upper()
        if not _LISTED_FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ValueError("fund portfolio ts_code must identify a listed ETF")
        period = _validate_date(self.period, "period")
        assert period is not None
        return FundPortfolioRequest(ts_code, period)

    def provider_params(self) -> dict[str, str]:
        return {"ts_code": self.ts_code, "period": self.period}


@dataclass(frozen=True)
class FundDivRequest:
    """Exact listed-ETF announcement cohort; the provider request is symbol scoped."""

    ts_code: str
    ann_date: str

    def normalized(self) -> "FundDivRequest":
        ts_code = str(self.ts_code).strip().upper()
        if not _LISTED_FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ValueError("fund dividend ts_code must identify a listed ETF")
        ann_date = _validate_date(self.ann_date, "ann_date")
        assert ann_date is not None
        return FundDivRequest(ts_code, ann_date)

    def provider_params(self) -> dict[str, str]:
        # Keep the raw Tushare request to the known-supported symbol filter.
        # fetch_fund_div applies the exact announcement-date scope locally.
        return {"ts_code": self.ts_code}


@dataclass(frozen=True)
class FundAdjRequest:
    """Bounded adjustment-factor request for one listed ETF."""

    ts_code: str
    start_date: str
    end_date: str

    def normalized(self) -> "FundAdjRequest":
        ts_code = str(self.ts_code).strip().upper()
        if not _LISTED_FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ValueError("fund adjustment ts_code must identify a listed ETF")
        start = _validate_date(self.start_date, "start_date")
        end = _validate_date(self.end_date, "end_date")
        assert start is not None and end is not None
        if start > end or (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > _MAX_FUND_RANGE_DAYS:
            raise ValueError("fund adjustment range must be ordered and at most 401 days")
        return FundAdjRequest(ts_code, start, end)

    def provider_params(self) -> dict[str, str]:
        return {"ts_code": self.ts_code, "start_date": self.start_date, "end_date": self.end_date}


def _fund_values(fields: list[str], row: list[Any], contract: tuple[str, ...], label: str) -> dict[str, Any]:
    try:
        values = dict(zip(fields, row, strict=True))
    except ValueError as error:
        raise ProviderProtocolError(f"provider {label} row does not match its fields") from error
    if any(field not in values for field in contract):
        raise ProviderProtocolError(f"provider response omitted {label} fields")
    return values


@dataclass(frozen=True)
class FundBasicItem:
    ts_code: str
    name: str
    fund_type: str | None
    market: str
    status: str | None
    list_date: str | None
    delist_date: str | None
    management: str | None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FundBasicItem":
        values = _fund_values(fields, row, FUND_BASIC_FIELDS, "fund-basic")
        ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
        assert ts_code is not None
        if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ProviderProtocolError("provider returned an invalid fund ts_code")
        market = _bounded_provider_text(values["market"], "market", required=True)
        assert market is not None
        if market not in _FUND_MARKETS:
            raise ProviderProtocolError("provider returned an invalid fund market")
        try:
            list_date = _optional_provider_date(values.get("list_date"), "list_date")
            delist_date = _optional_provider_date(values.get("delist_date"), "delist_date")
        except ValueError as error:
            raise ProviderProtocolError("provider returned an invalid fund date") from error
        return cls(
            ts_code, _bounded_provider_text(values["name"], "name", required=True),  # type: ignore[arg-type]
            _bounded_provider_text(values.get("fund_type"), "fund_type"), market,
            _bounded_provider_text(values.get("status"), "status"), list_date, delist_date,
            _bounded_provider_text(values.get("management"), "management"),
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code, "name": self.name, "fund_type": self.fund_type,
            "market": self.market, "status": self.status, "list_date": self.list_date,
            "delist_date": self.delist_date, "management": self.management,
        }


@dataclass(frozen=True)
class FundNavRow:
    ts_code: str
    nav_date: str
    unit_nav: float | None
    accum_nav: float | None
    adj_nav: float | None
    ann_date: str | None = None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FundNavRow":
        values = _fund_values(fields, row, FUND_NAV_FIELDS, "fund-nav")
        ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
        assert ts_code is not None
        if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ProviderProtocolError("provider returned an invalid fund ts_code")
        nav_date = _provider_date(values["nav_date"], "nav_date")
        try:
            ann_date = _optional_provider_date(values.get("ann_date"), "ann_date")
        except ProviderProtocolError as error:
            raise ProviderProtocolError("provider returned an invalid fund announcement date") from error
        if ann_date is not None and ann_date < nav_date:
            raise ProviderProtocolError("provider announced fund nav before its nav date")
        unit = _number(values.get("unit_nav"))
        accum = _number(values.get("accum_nav"))
        adj = _number(values.get("adj_nav"))
        for value in (unit, accum, adj):
            if value is not None and not math.isfinite(value):
                raise ProviderProtocolError("provider returned a non-finite fund nav")
        return cls(ts_code, nav_date, unit, accum, adj, ann_date)

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code, "nav_date": self.nav_date,
            "ann_date": self.ann_date, "unit_nav": self.unit_nav,
            "accum_nav": self.accum_nav, "adj_nav": self.adj_nav,
        }


@dataclass(frozen=True)
class FundDailyBar:
    ts_code: str
    trade_date: str
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    vol: float | None
    amount: float | None
    pre_close: float | None = None
    pct_chg: float | None = None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FundDailyBar":
        values = _fund_values(fields, row, FUND_DAILY_FIELDS, "fund-daily")
        ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
        assert ts_code is not None
        if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ProviderProtocolError("provider returned an invalid fund ts_code")
        trade_date = _provider_date(values["trade_date"], "trade_date")
        rendered = _finite_values(values, ("open", "high", "low", "close", "vol", "amount", "pre_close", "pct_chg"))
        return cls(ts_code, trade_date, rendered["open"], rendered["high"], rendered["low"],
                   rendered["close"], rendered["vol"], rendered["amount"],
                   rendered["pre_close"], rendered["pct_chg"])

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code, "trade_date": self.trade_date, "open": self.open,
            "high": self.high, "low": self.low, "close": self.close, "vol": self.vol,
            "amount": self.amount,
            "pre_close": self.pre_close, "pct_chg": self.pct_chg,
        }


@dataclass(frozen=True)
class FundPortfolioRow:
    """One disclosed holding (mkv is yuan, amount is shares, ratios are percent)."""

    ts_code: str
    ann_date: str
    end_date: str
    symbol: str
    mkv: float
    amount: float
    stk_mkv_ratio: float | None
    stk_float_ratio: float | None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FundPortfolioRow":
        values = _fund_values(fields, row, FUND_PORTFOLIO_FIELDS, "fund-portfolio")
        ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
        symbol = _bounded_provider_text(values["symbol"], "symbol", required=True)
        assert ts_code is not None and symbol is not None
        if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ProviderProtocolError("provider returned an invalid fund portfolio symbol")
        if not (_SYMBOL_PATTERN.fullmatch(symbol) or re.fullmatch(r"[0-9]{5}\.HK", symbol)):
            raise ProviderProtocolError("provider returned an invalid portfolio security symbol")
        ann_date = _provider_date(values["ann_date"], "ann_date")
        end_date = _provider_date(values["end_date"], "end_date")
        if ann_date < end_date:
            raise ProviderProtocolError("provider announced fund portfolio before its report date")
        mkv = _number(values["mkv"])
        amount = _number(values["amount"])
        stk_mkv_ratio = _number(values.get("stk_mkv_ratio"))
        stk_float_ratio = _number(values.get("stk_float_ratio"))
        numeric_values = (mkv, amount, stk_mkv_ratio, stk_float_ratio)
        if any(value is not None and (not math.isfinite(value) or value < 0) for value in numeric_values):
            raise ProviderProtocolError("provider returned invalid fund portfolio values")
        if mkv is None or amount is None:
            raise ProviderProtocolError("provider omitted fund portfolio value or share amount")
        return cls(ts_code, ann_date, end_date, symbol, mkv, amount, stk_mkv_ratio, stk_float_ratio)

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code,
            "ann_date": self.ann_date,
            "end_date": self.end_date,
            "symbol": self.symbol,
            "mkv": self.mkv,
            "amount": self.amount,
            "stk_mkv_ratio": self.stk_mkv_ratio,
            "stk_float_ratio": self.stk_float_ratio,
        }


@dataclass(frozen=True)
class FundDivRow:
    """Fund cash-distribution row; div_cash is yuan per fund share."""

    ts_code: str
    ann_date: str
    imp_anndate: str | None
    base_date: str | None
    record_date: str | None
    ex_date: str | None
    pay_date: str | None
    div_cash: float | None
    earpay_date: str | None
    net_ex_date: str | None

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FundDivRow":
        values = _fund_values(fields, row, FUND_DIV_FIELDS, "fund-div")
        ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
        assert ts_code is not None
        if not _FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ProviderProtocolError("provider returned an invalid fund dividend symbol")
        ann_date = _provider_date(values["ann_date"], "ann_date")
        try:
            imp_anndate = _optional_provider_date(values.get("imp_anndate"), "imp_anndate")
            base_date = _optional_provider_date(values.get("base_date"), "base_date")
            record_date = _optional_provider_date(values.get("record_date"), "record_date")
            ex_date = _optional_provider_date(values.get("ex_date"), "ex_date")
            pay_date = _optional_provider_date(values.get("pay_date"), "pay_date")
            earpay_date = _optional_provider_date(values.get("earpay_date"), "earpay_date")
            net_ex_date = _optional_provider_date(values.get("net_ex_date"), "net_ex_date")
        except ProviderProtocolError as error:
            raise ProviderProtocolError("provider returned an invalid fund dividend date") from error
        div_cash = _number(values.get("div_cash"))
        if div_cash is not None and (not math.isfinite(div_cash) or div_cash < 0):
            raise ProviderProtocolError("provider returned an invalid fund dividend amount")
        return cls(
            ts_code, ann_date, imp_anndate, base_date, record_date, ex_date, pay_date,
            div_cash, earpay_date, net_ex_date,
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code,
            "ann_date": self.ann_date,
            "imp_anndate": self.imp_anndate,
            "base_date": self.base_date,
            "record_date": self.record_date,
            "ex_date": self.ex_date,
            "pay_date": self.pay_date,
            "div_cash": self.div_cash,
            "earpay_date": self.earpay_date,
            "net_ex_date": self.net_ex_date,
        }


@dataclass(frozen=True)
class FundAdjRow:
    """ETF adjustment factor, a dimensionless multiplier keyed by trade date."""

    ts_code: str
    trade_date: str
    adj_factor: float

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FundAdjRow":
        values = _fund_values(fields, row, ADJUSTMENT_FACTOR_FIELDS, "fund-adjustment")
        ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
        assert ts_code is not None
        if not _LISTED_FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ProviderProtocolError("provider returned a non-listed fund adjustment symbol")
        trade_date = _provider_date(values["trade_date"], "trade_date")
        adj_factor = _number(values.get("adj_factor"))
        if adj_factor is None or not math.isfinite(adj_factor) or adj_factor <= 0:
            raise ProviderProtocolError("provider returned an invalid fund adjustment factor")
        return cls(ts_code, trade_date, adj_factor)

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code,
            "trade_date": self.trade_date,
            "adj_factor": self.adj_factor,
        }


@dataclass(frozen=True)
class FundShareRow:
    """Listed ETF shares outstanding, expressed in ten-thousand shares."""

    ts_code: str
    trade_date: str
    share_ten_thousand: float

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "FundShareRow":
        values = _fund_values(fields, row, FUND_SHARE_FIELDS, "fund-share")
        ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
        assert ts_code is not None
        if not _LISTED_FUND_SYMBOL_PATTERN.fullmatch(ts_code):
            raise ProviderProtocolError("provider returned a non-listed fund share symbol")
        trade_date = _provider_date(values["trade_date"], "trade_date")
        share = _number(values.get("fd_share"))
        if share is None or not math.isfinite(share) or share <= 0:
            raise ProviderProtocolError("provider returned an invalid fund share count")
        return cls(ts_code, trade_date, share)

    def as_dict(self) -> dict[str, object]:
        return {
            "ts_code": self.ts_code,
            "trade_date": self.trade_date,
            "share_ten_thousand": self.share_ten_thousand,
        }


@dataclass(frozen=True)
class FundBasicResult:
    rows: tuple[FundBasicItem, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FundNavResult:
    rows: tuple[FundNavRow, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FundDailyResult:
    bars: tuple[FundDailyBar, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FundShareResult:
    rows: tuple[FundShareRow, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FundPortfolioResult:
    rows: tuple[FundPortfolioRow, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FundDivResult:
    rows: tuple[FundDivRow, ...]
    provenance: Provenance


@dataclass(frozen=True)
class FundAdjResult:
    rows: tuple[FundAdjRow, ...]
    provenance: Provenance


@dataclass(frozen=True)
class IndexDailyBasicRequest:
    """Closed request for Tushare ``index_dailybasic`` index indicator rows."""

    ts_code: str | None = None
    trade_date: str | None = None
    start_date: str | None = None
    end_date: str | None = None

    def normalized(self) -> "IndexDailyBasicRequest":
        ts_code = None
        if self.ts_code is not None and str(self.ts_code).strip():
            ts_code = str(self.ts_code).strip().upper()
            if not _INDEX_SYMBOL_PATTERN.fullmatch(ts_code):
                raise ValueError("index daily basic ts_code has invalid format")
        trade_date = _validate_date(self.trade_date, "trade_date")
        start = _validate_date(self.start_date, "start_date")
        end = _validate_date(self.end_date, "end_date")
        if (start is None) != (end is None):
            raise ValueError("index daily basic requires both start_date and end_date")
        if start is not None and end is not None:
            if start > end:
                raise ValueError("start_date must not be after end_date")
            if (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > _MAX_INDEX_DAILY_BASIC_RANGE_DAYS:
                raise ValueError("index daily basic range must be ordered and at most 401 days")
            if trade_date is not None:
                raise ValueError("index daily basic accepts either trade_date or a date range")
        if ts_code is None and trade_date is None and start is None:
            raise ValueError("index daily basic requires ts_code, trade_date or a bounded date range")
        return IndexDailyBasicRequest(ts_code, trade_date, start, end)

    def provider_params(self) -> dict[str, str]:
        params: dict[str, str] = {}
        for key in ("ts_code", "trade_date", "start_date", "end_date"):
            value = getattr(self, key)
            if value is not None:
                params[key] = value
        return params


@dataclass(frozen=True)
class IndexDailyBasic:
    ts_code: str
    trade_date: str
    values: dict[str, float | None]

    @classmethod
    def from_row(cls, fields: list[str], row: list[Any]) -> "IndexDailyBasic":
        try:
            values = dict(zip(fields, row, strict=True))
        except ValueError as error:
            raise ProviderProtocolError("provider index-daily-basic row does not match its fields") from error
        if any(field not in values for field in INDEX_DAILY_BASIC_FIELDS):
            raise ProviderProtocolError("provider response omitted index-daily-basic fields")
        symbol = str(values["ts_code"] or "").strip().upper()
        if not _INDEX_SYMBOL_PATTERN.fullmatch(symbol):
            raise ProviderProtocolError("provider returned an invalid index-daily-basic symbol")
        return cls(
            symbol,
            _provider_date(values["trade_date"], "trade_date"),
            _finite_values(values, INDEX_DAILY_BASIC_FIELDS[2:]),
        )

    def as_dict(self) -> dict[str, object]:
        return {"ts_code": self.ts_code, "trade_date": self.trade_date, **self.values}


@dataclass(frozen=True)
class IndexDailyBasicResult:
    rows: tuple[IndexDailyBasic, ...]
    provenance: Provenance


def _observe_access(endpoint: str):
    """Only validated responses are evidence. The observer never sees request arguments or returned rows."""
    def decorate(fetch):
        @wraps(fetch)
        def observed(self, *args, **kwargs):
            if self._access_observer is None:
                return fetch(self, *args, **kwargs)
            try:
                result = fetch(self, *args, **kwargs)
            except ProviderCredentialsMissing:
                raise
            except ProviderError as error:
                outcome = ("denied" if isinstance(error, ProviderAuthorizationError)
                           else "rate_limited" if isinstance(error, ProviderRateLimited) else "unavailable")
                self._access_observer(endpoint, outcome, None)
                raise
            evidence = result[1] if isinstance(result, tuple) else result.provenance
            proofs = evidence if isinstance(evidence, list) else [evidence]
            if proofs and all(not proof.cache_hit and proof.endpoint == endpoint for proof in proofs):
                count = sum(proof.row_count for proof in proofs)
                self._access_observer(endpoint, "observed" if count else "empty", count)
            return result
        return observed
    return decorate


class TushareProvider:
    """Tushare adapter behind the BYQ-owned provider contract."""

    def __init__(
        self,
        config: TushareConfig,
        *,
        transport: ProviderTransport | None = None,
        access_observer: Callable[[str, str, int | None], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        self._access_observer = access_observer
        self._transport = transport or UrlLibTransport()
        self._clock = clock
        self._sleep = sleep
        self._cache: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._cache_lock = threading.RLock()
        self._budget_lock = threading.Lock()
        self._next_request_at = 0.0

    @classmethod
    def from_env(cls) -> "TushareProvider":
        return cls(TushareConfig.from_env())

    @_observe_access("daily")
    def fetch_daily(self, request: DailyRequest) -> DailyResult:
        normalized = request.normalized()
        fingerprint = self._fingerprint(normalized)
        cached = self._get_cached(fingerprint)
        if cached is not None:
            provenance = Provenance(
                provider=cached.provenance.provider,
                endpoint=cached.provenance.endpoint,
                request_fingerprint=fingerprint,
                retrieved_at=cached.provenance.retrieved_at,
                cache_hit=True,
                row_count=len(cached.bars),
            )
            return DailyResult(cached.bars, provenance)

        if not self._config.token:
            raise ProviderCredentialsMissing("Tushare credentials are not configured")

        payload = {
            "api_name": "daily",
            "token": self._config.token,
            "params": normalized.provider_params(),
            "fields": ",".join(DAILY_FIELDS),
        }
        fields, rows = self._request(payload)
        if len(rows) > MAX_DAILY_ROWS:
            raise ProviderProtocolError("provider returned too many daily rows")
        bars = tuple(DailyBar.from_row(fields, row) for row in rows)
        provenance = Provenance(
            provider="tushare",
            endpoint="daily",
            request_fingerprint=fingerprint,
            retrieved_at=datetime.now(timezone.utc).isoformat(),
            cache_hit=False,
            row_count=len(bars),
        )
        self._set_cached(fingerprint, bars, provenance)
        return DailyResult(bars, provenance)

    @_observe_access("trade_cal")
    def fetch_trading_calendar(self, request: TradingCalendarRequest) -> TradingCalendarResult:
        normalized = request.normalized()
        if not self._config.token:
            raise ProviderCredentialsMissing("Tushare credentials are not configured")
        fingerprint = sha256(json.dumps(
            {
                "api_name": "trade_cal",
                "exchange": "SSE",
                "start_date": normalized.start_date,
                "end_date": normalized.end_date,
                "fields": TRADE_CALENDAR_FIELDS,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        fields, rows = self._request({
            "api_name": "trade_cal",
            "token": self._config.token,
            "params": {
                "exchange": "SSE",
                "start_date": normalized.start_date,
                "end_date": normalized.end_date,
            },
            "fields": ",".join(TRADE_CALENDAR_FIELDS),
        })
        if len(rows) > MAX_TRADE_CALENDAR_ROWS:
            raise ProviderProtocolError("provider returned too many trading-calendar rows")
        sessions = tuple(sorted(
            (TradingSession.from_row(fields, row) for row in rows),
            key=lambda item: item.trade_date,
        ))
        if len({item.trade_date for item in sessions}) != len(sessions):
            raise ProviderProtocolError("provider returned duplicate trading-calendar dates")
        if any(not normalized.start_date <= item.trade_date <= normalized.end_date for item in sessions):
            raise ProviderProtocolError("provider returned a trading-calendar date outside the request")
        return TradingCalendarResult(
            sessions,
            Provenance(
                provider="tushare",
                endpoint="trade_cal",
                request_fingerprint=fingerprint,
                retrieved_at=datetime.now(timezone.utc).isoformat(),
                cache_hit=False,
                row_count=len(sessions),
            ),
        )

    @_observe_access("stk_limit")
    def fetch_price_limits(self, trade_date: str, *, symbols: set[str]) -> PriceLimitResult:
        normalized = _validate_date(trade_date, "trade_date")
        assert normalized is not None
        normalized_symbols = {str(symbol).strip().upper() for symbol in symbols}
        if (
            not normalized_symbols
            or len(normalized_symbols) > MAX_DAILY_ROWS
            or any(not _SYMBOL_PATTERN.fullmatch(symbol) for symbol in normalized_symbols)
        ):
            raise ValueError("symbols must be a bounded non-empty canonical stock set")
        fields, rows, provenance = self._fetch_exact_session_dataset(
            "stk_limit", normalized, PRICE_LIMIT_FIELDS, maximum=MAX_PRICE_LIMIT_ROWS,
        )
        if any(field not in fields for field in PRICE_LIMIT_FIELDS):
            raise ProviderProtocolError("provider response omitted price-limit fields")
        selected: list[list[Any]] = []
        for row in rows:
            try:
                values = dict(zip(fields, row, strict=True))
            except ValueError as error:
                raise ProviderProtocolError("provider price-limit row does not match its fields") from error
            if str(values["ts_code"] or "").strip().upper() in normalized_symbols:
                selected.append(row)
        limits = tuple(PriceLimit.from_row(fields, row) for row in selected)
        if any(item.trade_date != normalized for item in limits):
            raise ProviderProtocolError("provider returned a price-limit date outside the request")
        if len({(item.ts_code, item.trade_date) for item in limits}) != len(limits):
            raise ProviderProtocolError("provider returned duplicate price-limit rows")
        return PriceLimitResult(limits, provenance)

    @_observe_access("suspend_d")
    def fetch_suspensions(self, trade_date: str) -> SuspensionResult:
        normalized = _validate_date(trade_date, "trade_date")
        assert normalized is not None
        fields, rows, provenance = self._fetch_exact_session_dataset(
            "suspend_d", normalized, SUSPENSION_FIELDS,
        )
        suspensions = tuple(Suspension.from_row(fields, row) for row in rows)
        if any(item.trade_date != normalized for item in suspensions):
            raise ProviderProtocolError("provider returned a suspension date outside the request")
        # Tushare can legitimately report both an intraday suspension and a
        # resumption for one security/session. Preserve those distinct events;
        # reject only an exact duplicate provider row.
        if len({(
            item.ts_code, item.trade_date, item.suspend_type, item.suspend_timing,
        ) for item in suspensions}) != len(suspensions):
            raise ProviderProtocolError("provider returned duplicate suspension rows")
        return SuspensionResult(suspensions, provenance)

    @_observe_access("adj_factor")
    def fetch_adjustment_factors(self, trade_date: str) -> AdjustmentFactorResult:
        normalized = _validate_date(trade_date, "trade_date")
        assert normalized is not None
        fields, rows, provenance = self._fetch_exact_session_dataset(
            "adj_factor", normalized, ADJUSTMENT_FACTOR_FIELDS,
        )
        factors = tuple(AdjustmentFactor.from_row(fields, row) for row in rows)
        if any(item.trade_date != normalized for item in factors):
            raise ProviderProtocolError("provider returned an adjustment-factor date outside the request")
        if len({(item.ts_code, item.trade_date) for item in factors}) != len(factors):
            raise ProviderProtocolError("provider returned duplicate adjustment-factor rows")
        return AdjustmentFactorResult(factors, provenance)

    @_observe_access("dividend")
    def fetch_corporate_actions(self, ex_date: str) -> CorporateActionResult:
        normalized = _validate_date(ex_date, "ex_date")
        assert normalized is not None
        fields, rows, provenance = self._fetch_exact_session_dataset(
            "dividend", normalized, CORPORATE_ACTION_FIELDS, parameter="ex_date",
        )
        try:
            process_index = fields.index("div_proc")
        except ValueError as error:
            raise ProviderProtocolError("provider response omitted corporate-action fields") from error
        # Tushare's ex_date filter can return proposal and shareholder-approved
        # revisions alongside the implemented event.  Those rows are lifecycle
        # history, not effective corporate actions for price adjustment.
        implemented_rows = [
            row for row in rows
            if len(row) > process_index and str(row[process_index] or "").strip() == "实施"
        ]
        actions = tuple(CorporateAction.from_row(fields, row) for row in implemented_rows)
        if any(item.ex_date != normalized for item in actions):
            raise ProviderProtocolError("provider returned a corporate-action date outside the request")
        canonical: dict[tuple[str, str, str], CorporateAction] = {}
        for action in actions:
            key = (action.ts_code, action.end_date, action.ex_date)
            existing = canonical.get(key)
            if existing is None:
                canonical[key] = action
                continue
            economic_fields = (
                "record_date", "pay_date", "share_listing_date",
                "stock_dividend_per_share", "bonus_share_ratio",
                "transfer_share_ratio", "cash_dividend_net", "cash_dividend_gross",
            )
            action_version = (
                action.announcement_date or "",
                action.implementation_announcement_date or "",
            )
            existing_version = (
                existing.announcement_date or "",
                existing.implementation_announcement_date or "",
            )
            economics_differ = any(
                getattr(existing, field) != getattr(action, field)
                for field in economic_fields
            )
            # An issuer can revise an already implemented event in a later
            # announcement. The newest public version is authoritative. Two
            # conflicting rows for the same disclosure version remain
            # ambiguous and therefore fail closed.
            if economics_differ and action_version == existing_version:
                raise ProviderProtocolError("provider returned conflicting corporate-action rows")
            if action_version >= existing_version:
                canonical[key] = action
        return CorporateActionResult(tuple(canonical[key] for key in sorted(canonical)), provenance)

    @_observe_access("index_daily")
    def fetch_index_daily(self, index_symbol: str, start_date: str, end_date: str) -> IndexDailyResult:
        symbol = str(index_symbol).strip().upper()
        start = _validate_date(start_date, "start_date")
        end = _validate_date(end_date, "end_date")
        if not _INDEX_SYMBOL_PATTERN.fullmatch(symbol):
            raise ValueError("index_symbol has invalid format")
        assert start is not None and end is not None
        if start > end or (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > 400:
            raise ValueError("index daily range must be ordered and at most 401 days")
        fields, rows, provenance = self._fetch_bounded_dataset(
            "index_daily", {"ts_code": symbol, "start_date": start, "end_date": end},
            INDEX_DAILY_FIELDS, MAX_INDEX_DAILY_ROWS,
        )
        bars = tuple(IndexDailyBar.from_row(fields, row) for row in rows)
        if any(item.ts_code != symbol or not start <= item.trade_date <= end for item in bars):
            raise ProviderProtocolError("provider returned index daily data outside the request")
        if len({item.trade_date for item in bars}) != len(bars):
            raise ProviderProtocolError("provider returned duplicate index-daily rows")
        return IndexDailyResult(tuple(sorted(bars, key=lambda item: item.trade_date)), provenance)

    @_observe_access("index_classify")
    def fetch_sw2021_level1(self) -> SwIndustryCatalogue:
        fields, rows, provenance = self._fetch_bounded_dataset(
            "index_classify", {"level": "L1", "src": "SW2021"},
            SW2021_LEVEL1_FIELDS, SW2021_LEVEL1_COUNT,
        )
        industries = {}
        for row in rows:
            values = _sw_row(fields, row, SW2021_LEVEL1_FIELDS)
            code, name = values["index_code"], values["industry_name"]
            if (not isinstance(code, str) or not _SW_INDEX_CODE.fullmatch(code)
                    or not isinstance(name, str) or not name.strip() or len(name) > 80
                    or values["level"] != "L1" or values["src"] != "SW2021" or code in industries):
                raise ProviderProtocolError("provider returned invalid or duplicate SW2021 level-one classifications")
            industries[code] = SwIndustry(code, name.strip())
        if len(industries) != SW2021_LEVEL1_COUNT:
            raise ProviderProtocolError("provider returned an incomplete SW2021 level-one catalogue")
        return SwIndustryCatalogue(tuple(industries[key] for key in sorted(industries)), provenance)

    @_observe_access("index_member_all")
    def fetch_sw2021_level1_members(self, index_code: str):
        """Fetch exact current and historical partitions with a verified page end."""
        if not _SW_INDEX_CODE.fullmatch(index_code):
            raise ValueError("a SW2021 level-one index code is required")
        contract = ("l1_code", "l2_code", "l3_code", "ts_code", "in_date", "out_date", "is_new")
        members, evidence = [], []
        for status in ("Y", "N"):
            params = {"l1_code": index_code, "is_new": status, "limit": "2000", "offset": "0"}
            fields, rows, proof = self._fetch_bounded_dataset("index_member_all", params, contract, 2000)
            evidence.append(proof)
            partition = {}
            # Non-saturated one-shot partitions have the documented endpoint's full result.
            # A full first page needs a second page; fail on ignored offsets or a hard cap.
            for page in range(5):
                for raw in rows:
                    row = _sw_row(fields, raw, contract)
                    start = _provider_date(row["in_date"], "in_date")
                    end = _optional_provider_date(row["out_date"], "out_date")
                    symbol = row["ts_code"]
                    if (row["l1_code"] != index_code or row["is_new"] != status
                            or not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{1,12}\.[A-Z]{2}", symbol)
                            or not all(isinstance(row[key], str) and _SW_INDEX_CODE.fullmatch(row[key])
                                       for key in ("l2_code", "l3_code"))
                            or (end is None) != (status == "Y") or (end is not None and end <= start)):
                        raise ProviderProtocolError("provider returned an invalid SW2021 membership interval")
                    key = (symbol, row["l2_code"], row["l3_code"], start, end)
                    if key in partition:
                        raise ProviderProtocolError("provider returned duplicate or overlapping SW2021 membership pages")
                    partition[key] = {**row, "in_date": start, "out_date": end}
                if len(rows) < 2000:
                    break
                if page == 4:
                    raise ProviderProtocolError("SW2021 membership pagination exceeds the verified bound")
                fields, rows, proof = self._fetch_bounded_dataset(
                    "index_member_all", {**params, "offset": str((page + 1) * 2000)}, contract, 2000,
                )
                evidence.append(proof)
            if status == "Y" and not partition:
                raise ProviderProtocolError("provider returned an empty current SW2021 membership partition")
            members.extend(partition.values())
        return members, evidence

    @_observe_access("daily")
    def fetch_sw2021_breadth_closes(self, trade_date: str):
        date = _validate_date(trade_date, "trade_date")
        assert date is not None
        contract = ("ts_code", "trade_date", "close")
        fields, rows, proof = self._fetch_exact_session_dataset("daily", date, contract, maximum=MAX_DAILY_ROWS)
        if not rows or len(rows) == MAX_DAILY_ROWS:
            raise ProviderProtocolError("provider returned an empty or possibly truncated breadth session")
        closes = {}
        for raw in rows:
            row = _sw_row(fields, raw, contract)
            symbol, close = row["ts_code"], _number(row["close"])
            if (not isinstance(symbol, str) or not _SYMBOL_PATTERN.fullmatch(symbol)
                    or row["trade_date"] != date or close is None or not math.isfinite(close) or close <= 0
                    or symbol in closes):
                raise ProviderProtocolError("provider returned an invalid or duplicate breadth close")
            closes[symbol] = close
        return closes, proof

    @_observe_access("sw_daily")
    def fetch_sw2021_level1_range(self, code: str, start: str, end: str) -> SwIndustryDailyResult:
        """Internal bulk read. Bind each row to the requested series before transposing by day."""
        start, end = _validate_date(start, "start_date"), _validate_date(end, "end_date")
        if not start or not end or start > end or not isinstance(code, str) or not _SW_INDEX_CODE.fullmatch(code):
            raise ValueError("invalid SW2021 range")
        fields, rows, proof = self._fetch_bounded_dataset(
            "sw_daily", {"ts_code": code, "start_date": start, "end_date": end},
            SW_DAILY_RESEARCH_FIELDS, MAX_SW_DAILY_ROWS,
        )
        if len(rows) >= MAX_SW_DAILY_ROWS:
            raise ProviderProtocolError("possibly truncated SW2021 range")
        bars = {}
        for row in rows:
            values = _sw_row(fields, row, SW_DAILY_RESEARCH_FIELDS)
            day = _provider_date(values["trade_date"], "trade_date")
            if values["ts_code"] != code or not start <= day <= end or day in bars:
                raise ProviderProtocolError("invalid or duplicate SW2021 range identity")
            bars[day] = self._sw2021_bar(values, code, day)
        return SwIndustryDailyResult(tuple(bars[key] for key in sorted(bars)), proof)

    @staticmethod
    def _sw2021_bar(values, code, date):
        numbers = _finite_values(values, SW_DAILY_RESEARCH_FIELDS[2:])
        close, amount = numbers["close"], numbers["amount"]
        if close is None or close <= 0 or (amount is not None and amount < 0):
            raise ProviderProtocolError("provider returned invalid SW2021 close or amount")
        return SwIndustryDailyBar(code, date, close, amount, numbers["pe"], numbers["pb"])

    @_observe_access("sw_daily")
    def fetch_sw2021_level1_daily(
        self, trade_date: str, catalogue: SwIndustryCatalogue,
    ) -> SwIndustryDailyResult:
        date = _validate_date(trade_date, "trade_date")
        if date is None:
            raise ValueError("trade_date is required")
        codes = {item.index_code for item in catalogue.industries}
        fields, rows, provenance = self._fetch_bounded_dataset(
            "sw_daily", {"trade_date": date}, SW_DAILY_RESEARCH_FIELDS, MAX_SW_DAILY_ROWS,
        )
        bars = {}
        for row in rows:
            values = _sw_row(fields, row, SW_DAILY_RESEARCH_FIELDS)
            code = values["ts_code"]
            if not isinstance(code, str) or not _SW_INDEX_CODE.fullmatch(code):
                raise ProviderProtocolError("provider returned an invalid SW index code")
            if _provider_date(values["trade_date"], "trade_date") != date:
                raise ProviderProtocolError("provider returned SW industry data outside the requested date")
            if code not in codes:
                continue
            if code in bars:
                raise ProviderProtocolError("provider returned duplicate SW2021 level-one daily rows")
            bars[code] = self._sw2021_bar(values, code, date)
        return SwIndustryDailyResult(tuple(bars[key] for key in sorted(bars)), provenance)

    @_observe_access("index_weight")
    def fetch_index_weights(self, index_symbol: str, start_date: str, end_date: str) -> IndexWeightResult:
        symbol = str(index_symbol).strip().upper()
        start = _validate_date(start_date, "start_date")
        end = _validate_date(end_date, "end_date")
        if not _INDEX_SYMBOL_PATTERN.fullmatch(symbol):
            raise ValueError("index_symbol has invalid format")
        assert start is not None and end is not None
        if start > end or (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > 62:
            raise ValueError("index weight range must be ordered and at most 63 days")
        fields, rows, provenance = self._fetch_bounded_dataset(
            "index_weight", {"index_code": symbol, "start_date": start, "end_date": end},
            INDEX_WEIGHT_FIELDS, MAX_INDEX_WEIGHT_ROWS,
        )
        weights = tuple(IndexWeight.from_row(fields, row) for row in rows)
        if any(item.index_code != symbol or not start <= item.trade_date <= end for item in weights):
            raise ProviderProtocolError("provider returned index weights outside the request")
        if len({(item.constituent_symbol, item.trade_date) for item in weights}) != len(weights):
            raise ProviderProtocolError("provider returned duplicate index-weight rows")
        return IndexWeightResult(tuple(sorted(weights, key=lambda item: (item.trade_date, item.constituent_symbol))), provenance)

    @_observe_access("daily_basic")
    def fetch_daily_basic(self, trade_date: str) -> DailyBasicResult:
        normalized = _validate_date(trade_date, "trade_date")
        assert normalized is not None
        fields, rows, provenance = self._fetch_bounded_dataset(
            "daily_basic", {"trade_date": normalized}, DAILY_BASIC_FIELDS, MAX_SESSION_STATUS_ROWS,
        )
        values = tuple(DailyBasic.from_row(fields, row) for row in rows)
        if any(item.trade_date != normalized for item in values):
            raise ProviderProtocolError("provider returned daily-basic data outside the request")
        if len({item.ts_code for item in values}) != len(values):
            raise ProviderProtocolError("provider returned duplicate daily-basic rows")
        return DailyBasicResult(tuple(sorted(values, key=lambda item: item.ts_code)), provenance)

    @_observe_access("fina_indicator")
    def fetch_financial_indicators(
        self, symbol: str, report_start_date: str, report_end_date: str,
    ) -> FinancialIndicatorResult:
        normalized_symbol = str(symbol).strip().upper()
        start = _validate_date(report_start_date, "report_start_date")
        end = _validate_date(report_end_date, "report_end_date")
        if not _SYMBOL_PATTERN.fullmatch(normalized_symbol):
            raise ValueError("symbol has invalid format")
        assert start is not None and end is not None
        if start > end or (datetime.strptime(end, "%Y%m%d") - datetime.strptime(start, "%Y%m%d")).days > 1_100:
            raise ValueError("financial report range must be ordered and at most 1101 days")
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fina_indicator",
            {"ts_code": normalized_symbol, "start_date": start, "end_date": end},
            FINANCIAL_INDICATOR_FIELDS, MAX_FINANCIAL_INDICATOR_ROWS,
        )
        if len(rows) >= MAX_FINANCIAL_INDICATOR_ROWS:
            raise ProviderProtocolError("financial-indicator response may be truncated")
        values = tuple(FinancialIndicator.from_row(fields, row) for row in rows)
        if any(item.ts_code != normalized_symbol or not start <= item.end_date <= end for item in values):
            raise ProviderProtocolError("provider returned financial indicators outside the report range")
        by_report: dict[tuple[str, str], list[FinancialIndicator]] = {}
        for item in values:
            by_report.setdefault((item.end_date, item.announcement_date), []).append(item)
        selected: list[FinancialIndicator] = []
        for versions in by_report.values():
            if len(versions) == 1:
                selected.append(versions[0])
                continue
            # Tushare marks the revised record 1 and the original record 0.
            revised = [item for item in versions if item.update_flag == "1"]
            if len(revised) != 1 or any(item.update_flag not in {"0", "1"} for item in versions):
                raise ProviderProtocolError("provider returned ambiguous financial-indicator revisions")
            # The flag has no correction publication date. Do not backdate
            # this newly observed revision to its original announcement.
            observed_date = datetime.fromisoformat(provenance.retrieved_at).astimezone(
                ZoneInfo("Asia/Shanghai"),
            ).strftime("%Y%m%d")
            selected.append(replace(revised[0], revision_observed_date=observed_date))
        return FinancialIndicatorResult(
            tuple(sorted(selected, key=lambda item: (item.announcement_date, item.end_date))), provenance,
        )

    def _fetch_bounded_dataset(
        self, endpoint: str, params: dict[str, str], fields_contract: tuple[str, ...], maximum: int,
    ) -> tuple[list[str], list[list[Any]], Provenance]:
        if not self._config.token:
            raise ProviderCredentialsMissing("Tushare credentials are not configured")
        fingerprint = sha256(json.dumps(
            {"api_name": endpoint, "params": params, "fields": fields_contract},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        fields, rows = self._request({
            "api_name": endpoint, "token": self._config.token, "params": params,
            "fields": ",".join(fields_contract),
        })
        if len(rows) > maximum:
            raise ProviderProtocolError(f"provider returned too many {endpoint} rows")
        return fields, rows, Provenance(
            provider="tushare", endpoint=endpoint, request_fingerprint=fingerprint,
            retrieved_at=datetime.now(timezone.utc).isoformat(), cache_hit=False, row_count=len(rows),
        )

    def _fetch_exact_session_dataset(
        self, endpoint: str, trade_date: str, fields_contract: tuple[str, ...],
        *, parameter: str = "trade_date", maximum: int = MAX_SESSION_STATUS_ROWS,
    ) -> tuple[list[str], list[list[Any]], Provenance]:
        if not self._config.token:
            raise ProviderCredentialsMissing("Tushare credentials are not configured")
        fingerprint = sha256(json.dumps(
            {"api_name": endpoint, parameter: trade_date, "fields": fields_contract},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        fields, rows = self._request({
            "api_name": endpoint,
            "token": self._config.token,
            "params": {parameter: trade_date},
            "fields": ",".join(fields_contract),
        })
        if len(rows) > maximum:
            raise ProviderProtocolError("provider returned too many session-status rows")
        provenance = Provenance(
            provider="tushare", endpoint=endpoint, request_fingerprint=fingerprint,
            retrieved_at=datetime.now(timezone.utc).isoformat(), cache_hit=False, row_count=len(rows),
        )
        return fields, rows, provenance

    @_observe_access("stock_basic")
    def fetch_security_master(self, request: SecurityMasterRequest | None = None) -> SecurityMasterResult:
        normalized = (request or SecurityMasterRequest()).normalized()
        if not self._config.token:
            raise ProviderCredentialsMissing("Tushare credentials are not configured")
        fingerprint = sha256(json.dumps(
            {"api_name": "stock_basic", "statuses": normalized.statuses, "fields": SECURITY_MASTER_FIELDS},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        records: list[SecurityRecord] = []
        quarantined: list[QuarantinedSecurityRecord] = []
        seen: set[str] = set()
        rows_seen = 0
        for status in normalized.statuses:
            payload = {
                "api_name": "stock_basic",
                "token": self._config.token,
                "params": {"exchange": "", "list_status": status},
                "fields": ",".join(SECURITY_MASTER_FIELDS),
            }
            fields, rows = self._request(payload)
            rows_seen += len(rows)
            if rows_seen > MAX_SECURITY_MASTER_ROWS:
                raise ProviderProtocolError("provider returned too many security-master rows")
            for row in rows:
                try:
                    values = dict(zip(fields, row, strict=True))
                except ValueError as error:
                    raise ProviderProtocolError("provider security row does not match its fields") from error
                provider_symbol = str(values.get("ts_code") or "").strip().upper()
                if provider_symbol in seen:
                    raise ProviderProtocolError("provider returned duplicate security-master identities")
                seen.add(provider_symbol)
                if not _SYMBOL_PATTERN.fullmatch(provider_symbol):
                    quarantined.append(QuarantinedSecurityRecord.from_row(fields, row, expected_status=status))
                    if len(quarantined) > MAX_QUARANTINED_SECURITY_MASTER_ROWS:
                        raise ProviderProtocolError("provider returned too many quarantined security identities")
                    continue
                record = SecurityRecord.from_row(fields, row, expected_status=status)
                records.append(record)
        ordered = tuple(sorted(records, key=lambda item: item.symbol))
        ordered_quarantine = tuple(sorted(quarantined, key=lambda item: item.provider_symbol))
        dataset_payload: object = [record.as_dict() for record in ordered]
        if ordered_quarantine:
            dataset_payload = {
                "records": dataset_payload,
                "quarantined": [record.as_dict() for record in ordered_quarantine],
            }
        dataset_id = sha256(json.dumps(
            dataset_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        provenance = Provenance(
            provider="tushare",
            endpoint="stock_basic",
            request_fingerprint=fingerprint,
            retrieved_at=datetime.now(timezone.utc).isoformat(),
            cache_hit=False,
            row_count=len(ordered) + len(ordered_quarantine),
        )
        return SecurityMasterResult(ordered, provenance, dataset_id, normalized.statuses, ordered_quarantine)

    def _request(self, payload: dict[str, object]) -> tuple[list[str], list[list[Any]]]:
        endpoint = str(payload["api_name"])
        last_status: int | None = None
        for attempt in range(self._config.max_retries + 1):
            self._wait_for_request_budget(endpoint)
            try:
                response = self._transport.post(
                    self._config.api_url,
                    payload,
                    self._config.timeout_seconds,
                )
            except ProviderUnavailable:
                if attempt >= self._config.max_retries:
                    raise
                self._backoff(attempt)
                continue

            last_status = response.status_code
            if response.status_code == 429:
                self._cooldown(endpoint)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt >= self._config.max_retries:
                    if response.status_code == 429:
                        raise ProviderRateLimited("Tushare request was rate limited")
                    raise ProviderUnavailable("Tushare service is unavailable")
                self._backoff(attempt)
                continue
            if response.status_code in (401, 403):
                raise ProviderAuthorizationError("Tushare rejected the configured credentials")
            if response.status_code >= 400:
                raise ProviderUnavailable("Tushare request returned an HTTP error")
            try:
                return self._decode(response.body, paginated="offset" in payload.get("params", {}))
            except ProviderRateLimited:
                self._cooldown(endpoint)
                if attempt >= self._config.max_retries:
                    raise
                self._backoff(attempt)
                continue

        raise ProviderUnavailable(f"Tushare request failed with status {last_status}")

    def _cooldown(self, endpoint: str) -> None:
        if self._config.shared_budget:
            try:
                shared_store().cooldown(endpoint)
            except SQLAlchemyError:
                raise ProviderUnavailable("Tushare scheduling is unavailable") from None

    def _wait_for_request_budget(self, endpoint: str) -> None:
        if rules := self._config.shared_budget:
            try:
                while delay := shared_store().claim(endpoint, rules):
                    self._sleep(delay)
            except DailyLimit:
                raise ProviderRateLimited("Tushare daily request budget reached") from None
            except SQLAlchemyError:
                raise ProviderUnavailable("Tushare scheduling is unavailable") from None
            return
        interval = self._config.request_interval_seconds
        if not math.isfinite(interval) or interval < 0 or interval > 60:
            raise ValueError("Tushare request interval is invalid")
        with self._budget_lock:
            now = self._clock()
            delay = max(0.0, self._next_request_at - now)
            if delay:
                self._sleep(delay)
                now = self._clock()
            self._next_request_at = max(now, self._next_request_at) + interval

    def _decode(self, body: bytes, *, paginated: bool = False) -> tuple[list[str], list[list[Any]]]:
        try:
            envelope = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ProviderProtocolError("Tushare returned invalid JSON") from error
        if not isinstance(envelope, dict):
            raise ProviderProtocolError("Tushare returned an invalid envelope")

        code = envelope.get("code")
        if code not in (0, None):
            # The provider can use the same application code for permissions
            # and quotas. Only classify the message, never log or return it.
            message = str(envelope.get("msg") or "")
            if code in (429, -429) or any(word in message for word in ("每分钟最多", "每小时最多", "每天最多", "每秒最多", "频率限制")):
                raise ProviderRateLimited("Tushare rejected the request rate")
            if code in (2002, 401, 403) or "权限" in message or "积分不足" in message:
                raise ProviderAuthorizationError("Tushare rejected the configured credentials")
            raise ProviderUnavailable("Tushare rejected the request")

        data = envelope.get("data")
        if data is None:
            return list(DAILY_FIELDS), []
        if not isinstance(data, dict):
            raise ProviderProtocolError("Tushare data is not an object")
        if not paginated and (data.get("has_more") or envelope.get("has_more")):
            raise ProviderProtocolError("Tushare signalled a truncated response")
        fields = data.get("fields")
        items = data.get("items")
        if not isinstance(fields, list) or not all(isinstance(field, str) for field in fields):
            raise ProviderProtocolError("Tushare fields are invalid")
        if not isinstance(items, list) or not all(isinstance(row, list) for row in items):
            raise ProviderProtocolError("Tushare items are invalid")
        return fields, items

    def _backoff(self, attempt: int) -> None:
        self._sleep(min(self._config.backoff_seconds * (2**attempt), 2.0))

    def _fingerprint(self, request: DailyRequest) -> str:
        canonical = json.dumps(
            {
                "api_name": "daily",
                "params": request.provider_params(),
                "fields": DAILY_FIELDS,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return sha256(canonical).hexdigest()

    def _get_cached(self, fingerprint: str) -> _CacheEntry | None:
        now = self._clock()
        with self._cache_lock:
            entry = self._cache.get(fingerprint)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._cache.pop(fingerprint, None)
                return None
            self._cache.move_to_end(fingerprint)
            return entry

    def _set_cached(self, fingerprint: str, bars: tuple[DailyBar, ...], provenance: Provenance) -> None:
        with self._cache_lock:
            self._cache[fingerprint] = _CacheEntry(
                expires_at=self._clock() + self._config.cache_ttl_seconds,
                bars=bars,
                provenance=provenance,
            )
            self._cache.move_to_end(fingerprint)
            while len(self._cache) > self._config.cache_max_entries:
                self._cache.popitem(last=False)

    @_observe_access("fund_basic")
    def fetch_fund_basic(self, request: FundBasicRequest | None = None) -> FundBasicResult:
        normalized = (request or FundBasicRequest()).normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fund_basic", normalized.provider_params(), FUND_BASIC_FIELDS, MAX_FUND_BASIC_ROWS,
        )
        items = tuple(FundBasicItem.from_row(fields, row) for row in rows)
        if any(item.market != normalized.market
               or (normalized.ts_code is not None and item.ts_code != normalized.ts_code)
               for item in items):
            raise ProviderProtocolError("provider returned fund catalogue rows outside the request")
        if len({item.ts_code for item in items}) != len(items):
            raise ProviderProtocolError("provider returned duplicate fund catalogue rows")
        return FundBasicResult(tuple(sorted(items, key=lambda item: item.ts_code)), provenance)

    @_observe_access("fund_nav")
    def fetch_fund_nav(self, request: FundNavRequest) -> FundNavResult:
        normalized = request.normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fund_nav", normalized.provider_params(), FUND_NAV_FIELDS, MAX_FUND_NAV_ROWS,
        )
        items = tuple(FundNavRow.from_row(fields, row) for row in rows)
        if normalized.ts_code is not None and any(item.ts_code != normalized.ts_code for item in items):
            raise ProviderProtocolError("provider returned fund nav for another fund")
        if normalized.nav_date is not None and any(item.nav_date != normalized.nav_date for item in items):
            raise ProviderProtocolError("provider returned fund nav outside the request")
        if normalized.start_date is not None and normalized.end_date is not None and any(
                not normalized.start_date <= item.nav_date <= normalized.end_date for item in items):
            raise ProviderProtocolError("provider returned fund nav outside the request")
        if len({(item.ts_code, item.nav_date) for item in items}) != len(items):
            raise ProviderProtocolError("provider returned duplicate fund nav rows")
        return FundNavResult(tuple(sorted(items, key=lambda item: (item.nav_date, item.ts_code))), provenance)

    @_observe_access("fund_daily")
    def fetch_fund_daily(self, request: FundDailyRequest) -> FundDailyResult:
        normalized = request.normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fund_daily",
            {"ts_code": normalized.ts_code, "start_date": normalized.start_date, "end_date": normalized.end_date},
            FUND_DAILY_FIELDS, MAX_FUND_DAILY_ROWS,
        )
        bars = tuple(FundDailyBar.from_row(fields, row) for row in rows)
        if any(item.ts_code != normalized.ts_code
               or not normalized.start_date <= item.trade_date <= normalized.end_date for item in bars):
            raise ProviderProtocolError("provider returned fund daily data outside the request")
        if len({item.trade_date for item in bars}) != len(bars):
            raise ProviderProtocolError("provider returned duplicate fund-daily rows")
        return FundDailyResult(tuple(sorted(bars, key=lambda item: item.trade_date)), provenance)

    @_observe_access("fund_share")
    def fetch_fund_share(self, request: FundShareRequest) -> FundShareResult:
        normalized = request.normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fund_share", normalized.provider_params(), FUND_SHARE_FIELDS, MAX_FUND_SHARE_ROWS,
        )
        items = tuple(FundShareRow.from_row(fields, row) for row in rows)
        if any(item.ts_code != normalized.ts_code
               or not normalized.start_date <= item.trade_date <= normalized.end_date for item in items):
            raise ProviderProtocolError("provider returned fund shares outside the request")
        if len({(item.ts_code, item.trade_date) for item in items}) != len(items):
            raise ProviderProtocolError("provider returned duplicate fund-share rows")
        return FundShareResult(tuple(sorted(items, key=lambda item: item.trade_date)), provenance)

    @_observe_access("fund_portfolio")
    def fetch_fund_portfolio(self, request: FundPortfolioRequest) -> FundPortfolioResult:
        normalized = request.normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fund_portfolio", normalized.provider_params(),
            FUND_PORTFOLIO_FIELDS, MAX_FUND_PORTFOLIO_ROWS,
        )
        items = tuple(FundPortfolioRow.from_row(fields, row) for row in rows)
        if any(item.ts_code != normalized.ts_code or item.end_date != normalized.period for item in items):
            raise ProviderProtocolError("provider returned fund portfolio outside the request")
        if len({(item.ts_code, item.end_date, item.ann_date, item.symbol) for item in items}) != len(items):
            raise ProviderProtocolError("provider returned duplicate fund portfolio rows")
        return FundPortfolioResult(
            tuple(sorted(items, key=lambda item: (item.ann_date, item.symbol))), provenance,
        )

    @_observe_access("fund_div")
    def fetch_fund_div(self, request: FundDivRequest) -> FundDivResult:
        normalized = request.normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fund_div", normalized.provider_params(), FUND_DIV_FIELDS, MAX_FUND_DIV_ROWS,
        )
        selected: list[FundDivRow] = []
        for row in rows:
            # A symbol-level sweep can contain many unrelated announcement
            # cohorts. Validate each raw identity and announcement date before
            # selection, then validate event-specific optional fields only for
            # the exact requested cohort.
            try:
                values = dict(zip(fields, row, strict=True))
            except ValueError as error:
                raise ProviderProtocolError("provider fund-div row does not match its fields") from error
            if "ts_code" not in values or "ann_date" not in values:
                raise ProviderProtocolError("provider response omitted fund-div identity fields")
            ts_code = _bounded_provider_text(values["ts_code"], "ts_code", required=True)
            assert ts_code is not None
            if not _LISTED_FUND_SYMBOL_PATTERN.fullmatch(ts_code):
                raise ProviderProtocolError("provider returned an invalid fund dividend symbol")
            ann_date = _provider_date(values["ann_date"], "ann_date")
            if ts_code != normalized.ts_code:
                raise ProviderProtocolError("provider returned fund dividends for another fund")
            if ann_date == normalized.ann_date:
                # Preserve raw duplicates. The domain layer merges only after
                # checking economic equality and nonconflicting optional data.
                selected.append(FundDivRow.from_row(fields, row))
        return FundDivResult(
            tuple(sorted(selected, key=lambda item: (
                item.ann_date, item.ex_date or "", item.net_ex_date or "", item.base_date or "",
            ))),
            provenance,
        )

    @_observe_access("fund_adj")
    def fetch_fund_adj(self, request: FundAdjRequest) -> FundAdjResult:
        normalized = request.normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "fund_adj", normalized.provider_params(), ADJUSTMENT_FACTOR_FIELDS, MAX_FUND_ADJ_ROWS,
        )
        items = tuple(FundAdjRow.from_row(fields, row) for row in rows)
        if any(item.ts_code != normalized.ts_code
               or not normalized.start_date <= item.trade_date <= normalized.end_date for item in items):
            raise ProviderProtocolError("provider returned fund adjustment factors outside the request")
        if len({(item.ts_code, item.trade_date) for item in items}) != len(items):
            raise ProviderProtocolError("provider returned duplicate fund adjustment rows")
        return FundAdjResult(tuple(sorted(items, key=lambda item: item.trade_date)), provenance)

    @_observe_access("index_dailybasic")
    def fetch_index_daily_basic(self, request: IndexDailyBasicRequest) -> IndexDailyBasicResult:
        normalized = request.normalized()
        fields, rows, provenance = self._fetch_bounded_dataset(
            "index_dailybasic", normalized.provider_params(),
            INDEX_DAILY_BASIC_FIELDS, MAX_INDEX_DAILY_BASIC_ROWS,
        )
        items = tuple(IndexDailyBasic.from_row(fields, row) for row in rows)
        if normalized.ts_code is not None and any(item.ts_code != normalized.ts_code for item in items):
            raise ProviderProtocolError("provider returned index daily basic data for another index")
        if normalized.trade_date is not None and any(item.trade_date != normalized.trade_date for item in items):
            raise ProviderProtocolError("provider returned index daily basic data outside the session")
        if normalized.start_date is not None and normalized.end_date is not None and any(
                not normalized.start_date <= item.trade_date <= normalized.end_date for item in items):
            raise ProviderProtocolError("provider returned index daily basic data outside the requested range")
        if len({(item.ts_code, item.trade_date) for item in items}) != len(items):
            raise ProviderProtocolError("provider returned duplicate index-daily-basic rows")
        return IndexDailyBasicResult(
            tuple(sorted(items, key=lambda item: (item.trade_date, item.ts_code))), provenance,
        )
