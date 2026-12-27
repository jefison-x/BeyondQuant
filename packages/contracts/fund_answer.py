"""Render public fund research answers from verified Backend result values.

The renderer deliberately accepts only complete, versioned fund NAV and ETF
price/share results. It derives every displayed metric from the returned rows
and never includes model-authored or other free-form fields.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any

from .market_scopes import FUND_SCOPES


_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_NAV_SYMBOL = FUND_SCOPES["fund_nav_research"]["symbol"]
_ETF_SYMBOL = FUND_SCOPES["etf_price_share_research"]["symbol"]
_BENCHMARK_SYMBOL = FUND_SCOPES["etf_price_share_research"]["benchmark_symbol"]
_MAX_ROWS = 40
_MAX_ABS_VALUE = Decimal("1e15")
_TOLERANCE = Decimal("1e-10")
_PERCENT_QUANTUM = Decimal("0.0001")


def render_fund_answer(result: dict[str, Any]) -> str | None:
    """Return a bounded Chinese answer for a complete, internally consistent result.

    Unknown, partial, malformed, or inconsistent values return ``None`` so a
    caller can leave answer generation to its existing safe failure handling.
    All output values are derived from validated dates, numbers, and enums.
    """

    try:
        if not isinstance(result, dict) or result.get("state") != "ready":
            return None
        if result.get("scope_kind") == "fund_nav_research":
            answer = _render_nav(result)
        elif result.get("scope_kind") == "etf_price_share_research":
            answer = _render_etf(result)
        else:
            return None
        if answer is None:
            return None
        return answer if len(answer.encode("utf-8")) <= 8192 else None
    except (ArithmeticError, InvalidOperation, KeyError, TypeError, ValueError, OverflowError):
        return None


def _render_nav(result: dict[str, Any]) -> str | None:
    if result.get("symbol") != _NAV_SYMBOL:
        return None
    basis = result.get("nav_basis")
    if basis not in {"unit_nav", "adj_nav"}:
        return None
    if result.get("units") != {
        "nav": "CNY_per_share", "return_ratio": "ratio", "maximum_drawdown_ratio": "ratio"
    }:
        return None
    source = result.get("source")
    if not isinstance(source, dict) or source.get("provider") != "Tushare" or source.get("nav_endpoint") != "fund_nav":
        return None
    if result.get("visibility") != "end_of_day":
        return None

    version = _version(result.get("data_version"))
    _version(result.get("snapshot_version"))
    start = _day(result.get("start_date"))
    requested_end = _day(result.get("end_date"))
    as_of = _day(result.get("as_of_date"))
    inclusive_calendar_days = (date.fromisoformat(requested_end) - date.fromisoformat(start)).days + 1
    if as_of < start or not 1 <= inclusive_calendar_days <= 60:
        return None
    sessions = _days(result.get("session_dates"), maximum=_MAX_ROWS)
    if len(sessions) < 2 or sessions != sorted(sessions) or len(set(sessions)) != len(sessions):
        return None
    if sessions[0] < start or sessions[-1] > min(requested_end, as_of):
        return None
    if any(result.get(key) != [] for key in (
        "missing_nav_dates", "unpublished_nav_dates", "missing_announcement_dates"
    )):
        return None
    if result.get("eligible_session_count") != len(sessions):
        return None
    if result.get("visible_nav_count") != len(sessions) or result.get("visible_value_count") != len(sessions):
        return None

    rows = result.get("rows")
    if not isinstance(rows, list) or len(rows) != len(sessions):
        return None
    values: list[Decimal] = []
    announcements: list[str] = []
    for expected_day, row in zip(sessions, rows, strict=True):
        if not isinstance(row, dict) or _day(row.get("nav_date")) != expected_day:
            return None
        ann = _day(row.get("ann_date"))
        if ann < expected_day or ann > as_of:
            return None
        value = _number(row.get("value"), positive=True)
        basis_value = _number(row.get(basis), positive=True)
        if not _close(value, basis_value):
            return None
        # Keep every supplied NAV basis coherent when it is present.
        for other_basis in ("unit_nav", "accum_nav", "adj_nav"):
            if row.get(other_basis) is not None:
                _number(row[other_basis], positive=True)
        values.append(value)
        announcements.append(ann)

    expected_return = values[-1] / values[0] - Decimal(1)
    expected_drawdown, peak_index, trough_index = _drawdown(values)
    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        return None
    if not _close(_number(metrics.get("return_ratio")), expected_return):
        return None
    if not _close(_number(metrics.get("maximum_drawdown_ratio")), expected_drawdown):
        return None
    peak_date = sessions[peak_index]
    trough_date = sessions[trough_index]
    if _day(metrics.get("maximum_drawdown_peak_date")) != peak_date:
        return None
    if _day(metrics.get("maximum_drawdown_trough_date")) != trough_date:
        return None

    selected_name = "单位净值" if basis == "unit_nav" else "复权单位净值"
    lines = [
        f"### {_NAV_SYMBOL} 净值研究",
        f"查询区间：{_iso(start)} 至 {_iso(requested_end)}；数据截止：{_iso(as_of)} 日终。",
        f"净值口径：{selected_name}，单位为元/份。可见净值 {len(sessions)} 个交易日。",
        "",
        f"| 净值日期 | 公告日期 | {selected_name}（元/份） |",
        "| --- | --- | ---: |",
    ]
    for day, ann, value in zip(sessions, announcements, values, strict=True):
        lines.append(f"| {_iso(day)} | {_iso(ann)} | {_format(value)} |")
    lines.extend([
        "",
        f"区间变化：从 {_format(values[0])} 元/份至 {_format(values[-1])} 元/份，"
        f"收益率 {_percent(expected_return)}。",
        f"最大回撤：{_percent(expected_drawdown)}，回撤幅度 {_percent(abs(expected_drawdown))}；"
        f"峰值日 {_iso(sessions[peak_index])}（{_format(values[peak_index])} 元/份），"
        f"谷底日 {_iso(sessions[trough_index])}（{_format(values[trough_index])} 元/份）。",
        f"期末净值相对回撤起点：{_relation(values[-1], values[peak_index])}。",
        "可见性说明：按公告日期筛选至数据截止日终。公告时刻和历史修订链未核验。",
        "",
        f"数据来源：Tushare {source['nav_endpoint']}，由 BYQ 持久化读取。",
        f"版本 {version}。",
    ])
    return "\n".join(lines)


def _render_etf(result: dict[str, Any]) -> str | None:
    if result.get("symbol") != _ETF_SYMBOL or result.get("benchmark_symbol") != _BENCHMARK_SYMBOL:
        return None
    if result.get("units") != {
        "etf_close": "CNY_per_share", "benchmark_close": "index_point",
        "share_ten_thousand": "ten_thousand_shares", "price_return_ratio": "ratio",
        "share_change_ten_thousand": "ten_thousand_shares", "share_change_ratio": "ratio",
    }:
        return None
    if result.get("price_return_includes_dividend_reinvestment") is not False:
        return None
    if result.get("share_change_is_cash_flow") is not False:
        return None
    if result.get("share_observation_visibility") != "historical_completed_window_only":
        return None
    source = result.get("source")
    if not isinstance(source, dict) or source != {
        "provider": "Tushare", "price_endpoint": "fund_daily",
        "benchmark_endpoint": "index_daily", "share_endpoint": "fund_share",
    }:
        return None

    version = _version(result.get("data_version"))
    _version(result.get("snapshot_version"))
    start = _day(result.get("start_date"))
    end = _day(result.get("end_date"))
    sessions = _days(result.get("session_dates"), maximum=_MAX_ROWS)
    common_dates = _days(result.get("price_common_dates"), maximum=_MAX_ROWS)
    share_dates = _days(result.get("share_observation_dates"), maximum=_MAX_ROWS)
    if (not 0 <= (date.fromisoformat(end) - date.fromisoformat(start)).days < 60
            or len(sessions) < 2 or sessions != sorted(sessions)
            or len(set(sessions)) != len(sessions) or sessions[0] < start or sessions[-1] > end
            or common_dates != sessions or share_dates != sessions):
        return None
    missing = result.get("missing")
    if not isinstance(missing, dict) or any(missing.get(key) != [] for key in (
        "etf_price_dates", "benchmark_dates", "share_dates"
    )):
        return None

    rows = result.get("rows")
    share_rows = result.get("share_rows")
    if not isinstance(rows, list) or not isinstance(share_rows, list):
        return None
    if len(rows) != len(sessions) or len(share_rows) != len(sessions):
        return None
    etf_values: list[Decimal] = []
    benchmark_values: list[Decimal] = []
    share_values: list[Decimal] = []
    for day, row, share_row in zip(sessions, rows, share_rows, strict=True):
        if not isinstance(row, dict) or _day(row.get("trade_date")) != day:
            return None
        if not isinstance(share_row, dict) or _day(share_row.get("trade_date")) != day:
            return None
        etf_close = _number(row.get("etf_close"), positive=True)
        benchmark_close = _number(row.get("benchmark_close"), positive=True)
        share = _number(row.get("share_ten_thousand"), nonnegative=True)
        share_copy = _number(share_row.get("share_ten_thousand"), nonnegative=True)
        if not _close(share, share_copy):
            return None
        etf_values.append(etf_close)
        benchmark_values.append(benchmark_close)
        share_values.append(share)

    etf_return = etf_values[-1] / etf_values[0] - Decimal(1)
    benchmark_return = benchmark_values[-1] / benchmark_values[0] - Decimal(1)
    share_change = share_values[-1] - share_values[0]
    share_return = share_values[-1] / share_values[0] - Decimal(1) if share_values[0] else None
    if share_return is None:
        return None
    metrics = result.get("metrics")
    if not isinstance(metrics, dict):
        return None
    if (not _close(_number(metrics.get("etf_price_return_ratio")), etf_return)
            or not _close(_number(metrics.get("benchmark_price_return_ratio")), benchmark_return)
            or not _close(_number(metrics.get("share_change_ten_thousand")), share_change)
            or not _close(_number(metrics.get("share_change_ratio")), share_return)):
        return None

    spread = etf_return - benchmark_return
    lines = [
        f"### {_ETF_SYMBOL} 与 {_BENCHMARK_SYMBOL} 区间对照",
        f"查询区间：{_iso(start)} 至 {_iso(end)}；共同交易日 {len(sessions)} 个。",
        "ETF 使用未复权收盘价，指数使用收盘点位；比较同期涨跌幅，不表示 ETF 是指数成分。",
        "",
        f"核心结论：ETF 区间涨跌幅 {_percent(etf_return)}，沪深 300 指数 {_percent(benchmark_return)}，"
        f"ETF 相对指数 {_percentage_points(spread)} 个百分点；ETF 份额净变化 "
        f"{_format(share_change)} 万份。",
        "",
        f"| 交易日 | {_ETF_SYMBOL} 收盘价（元/份） | {_BENCHMARK_SYMBOL} 收盘（点） | ETF 份额（万份） |",
        "| --- | ---: | ---: | ---: |",
    ]
    for day, etf_close, benchmark_close, shares in zip(
        sessions, etf_values, benchmark_values, share_values, strict=True
    ):
        lines.append(
            f"| {_iso(day)} | {_format(etf_close)} | "
            f"{_format(benchmark_close)} | {_format(shares)} |"
        )
    lines.extend([
        "",
        f"区间涨跌幅：ETF {_percent(etf_return)}；指数 {_percent(benchmark_return)}；"
        f"ETF 减指数 {_percentage_points(spread)} 个百分点。",
        f"ETF 份额：从 {_format(share_values[0])} 万份至 "
        f"{_format(share_values[-1])} 万份，净变化 "
        f"{_format(share_change)} 万份，变化率 {_percent(share_return)}。",
        "份额变化不代表资金流入或流出；收盘价收益不含分红再投资。",
        "份额仅代表已完成历史窗口观测，未核验盘中可见性。",
        "",
        "数据来源：Tushare fund_daily、index_daily、fund_share，由 BYQ 持久化读取。",
        f"版本 {version}。",
    ])
    return "\n".join(lines)


def _day(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid date")
    if re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:]}"
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value or not 1900 <= parsed.year <= 2100:
        raise ValueError("invalid date")
    return parsed.isoformat()


def _days(value: object, *, maximum: int) -> list[str]:
    if not isinstance(value, list) or not 2 <= len(value) <= maximum:
        raise ValueError("invalid date list")
    return [_day(item) for item in value]


def _version(value: object) -> str:
    if not isinstance(value, str) or not _HEX64.fullmatch(value):
        raise ValueError("invalid version")
    return value


def _number(value: object, *, positive: bool = False, nonnegative: bool = False) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("invalid numeric value")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("invalid numeric value") from None
    if not number.is_finite() or abs(number) > _MAX_ABS_VALUE:
        raise ValueError("invalid numeric value")
    if positive and number <= 0 or nonnegative and number < 0:
        raise ValueError("invalid numeric value")
    return number


def _close(actual: Decimal, expected: Decimal) -> bool:
    return abs(actual - expected) <= _TOLERANCE * max(Decimal(1), abs(expected))


def _drawdown(values: list[Decimal]) -> tuple[Decimal, int, int]:
    peak = values[0]
    peak_index = 0
    worst = Decimal(0)
    worst_peak_index = 0
    worst_trough_index = 0
    for index, value in enumerate(values):
        if value > peak:
            peak, peak_index = value, index
        drawdown = value / peak - Decimal(1)
        if drawdown < worst:
            worst, worst_peak_index, worst_trough_index = drawdown, peak_index, index
    return worst, worst_peak_index, worst_trough_index


def _quantized(value: Decimal, quantum: Decimal) -> str:
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    return format(rounded, "f")


def _format(value: Decimal) -> str:
    """Keep the backend's represented price/share magnitude without rounding."""
    return format(value, "f")


def _percent(ratio: Decimal) -> str:
    return f"{_quantized(ratio * Decimal(100), _PERCENT_QUANTUM)}%"


def _percentage_points(ratio: Decimal) -> str:
    return _quantized(ratio * Decimal(100), _PERCENT_QUANTUM)


def _relation(left: Decimal, right: Decimal) -> str:
    if left > right:
        return "高于"
    if left < right:
        return "低于"
    return "等于"


def _iso(day: str) -> str:
    return day
