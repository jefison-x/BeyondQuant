"""ADR-0151. Stock flow and ownership events in native Tushare units.

Names, counterparties and leaderboard reasons are identity dimensions only.
Raw provider narrative never enters a research snapshot. Date filters are per
endpoint, not inferred from the presence of an announcement column.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
import re
from zoneinfo import ZoneInfo

from . import data_provider as dp
from .stock_provider import STOCK_CODE

FLOW_DAYS = 60
_TRADE = ("ts_code", "trade_date")
_MARGIN = ("rzye", "rzmre", "rzche", "rqye", "rqmcl", "rzrqye", "rqyl")
_ANN = ("ts_code", "ann_date")
FLOW_FIELDS = {
    "moneyflow": (*_TRADE, *(f"{side}_{size}_{measure}" for size in ("sm", "md", "lg", "elg")
                             for side in ("buy", "sell") for measure in ("vol", "amount")),
                  "net_mf_vol", "net_mf_amount"),
    "margin": ("exchange_id", "trade_date", *_MARGIN),
    "margin_detail": (*_TRADE, *_MARGIN, "rqchl"),
    "block_trade": (*_TRADE, "price", "vol", "amount", "buyer", "seller"),
    "top_list": (*_TRADE, "close", "pct_change", "turnover_rate", "amount", "l_sell", "l_buy",
                 "l_amount", "net_amount", "net_rate", "amount_rate", "float_values", "reason"),
    "top_inst": (*_TRADE, "exalter", "buy", "buy_rate", "sell", "sell_rate", "net_buy", "side", "reason"),
    "moneyflow_hsgt": ("trade_date", "ggt_ss", "ggt_sz", "hgt", "sgt", "north_money", "south_money"),
    "hk_hold": (*_TRADE, "vol", "ratio", "exchange"),
    "stk_holdernumber": (*_ANN, "end_date", "holder_num"),
    "top10_holders": (*_ANN, "end_date", "holder_name", "hold_amount", "hold_ratio", "hold_float_ratio", "hold_change"),
    "pledge_stat": ("ts_code", "end_date", "pledge_count", "unrest_pledge", "rest_pledge", "total_share", "pledge_ratio"),
    "pledge_detail": (*_ANN, "holder_name", "pledge_amount", "start_date", "end_date", "is_release",
                      "release_date", "pledgor", "holding_amount", "pledged_amount", "p_total_ratio", "h_total_ratio"),
    "share_float": (*_ANN, "float_date", "float_share", "float_ratio", "holder_name", "share_type"),
    "stk_holdertrade": (*_ANN, "holder_name", "in_de", "change_vol", "change_ratio", "after_share",
                        "after_ratio", "avg_price", "total_share"),
    "repurchase": (*_ANN, "end_date", "proc", "exp_date", "vol", "amount", "high_limit", "low_limit"),
}
FLOW_DATE = {ep: "trade_date" for ep in FLOW_FIELDS if "trade_date" in FLOW_FIELDS[ep]}
FLOW_DATE.update(stk_holdernumber="end_date", top10_holders="end_date", pledge_stat="end_date",
                 pledge_detail="ann_date", share_float="float_date", stk_holdertrade="ann_date", repurchase="ann_date")
_MARKETS = {"margin": {"SSE", "SZSE", "BSE"}, "moneyflow_hsgt": {"HSGT"}}
_SINGLE = {"moneyflow", "margin", "margin_detail", "moneyflow_hsgt", "hk_hold", "pledge_stat"}
# holder numbers filter on announcement date. Pledge statistics interpret
# end_date as equality and silently return zero when the end is not a Friday.
# Retrieve a bounded symbol snapshot for these two; expose only requested dates.
_BY_SYMBOL = {"stk_holdernumber", "pledge_stat"}
_PAGED = _BY_SYMBOL | {"share_float", "block_trade", "pledge_detail", "stk_holdertrade", "top10_holders"}
_IDENTITIES = {"buyer", "seller", "exalter", "reason", "holder_name", "pledgor", "share_type"}
_ENUMS = {"in_de": {"IN", "DE"}, "is_release": {"0", "1"}, "side": {"0", "1"},
          "proc": {"预案", "股东大会通过", "实施", "完成", "停止实施", "股东大会未通过", "终止"}}
_KEYS = {"ts_code", "exchange_id", "exchange"}
_SIGNED = {"net_mf_amount", "net_mf_vol", "net_amount", "net_buy", "net_rate", "pct_change",
           "hold_change", "ggt_ss", "ggt_sz", "hgt", "sgt", "north_money", "south_money"}


def validate_flow(endpoint: str, symbol: str) -> None:
    if endpoint not in FLOW_FIELDS or not isinstance(symbol, str):
        raise ValueError("unknown flow endpoint or symbol")
    if endpoint in _MARKETS:
        if symbol not in _MARKETS[endpoint]:
            raise ValueError("incorrect flow market")
    elif not STOCK_CODE.fullmatch(symbol):
        raise ValueError("one domestic stock required")


def _record(ep, symbol, values):
    if ("ts_code" in values and values["ts_code"] != symbol
            or ep == "margin" and values["exchange_id"] != symbol
            or ep == "hk_hold" and values["exchange"] != symbol[-2:]):
        raise dp.ProviderProtocolError("flow identity mismatch")
    day = dp._provider_date(values[FLOW_DATE[ep]], FLOW_DATE[ep])
    row = {"symbol": symbol, "date": day}
    numeric = []
    for key, value in values.items():
        if key in _KEYS:
            row[key] = value
        elif key.endswith("_date"):
            row[key] = dp._provider_date(value, key) if value not in (None, "") else None
        elif key in _IDENTITIES:
            if value is not None and (not isinstance(value, str) or len(value) > 1024):
                raise dp.ProviderProtocolError("invalid event label")
            label = (value or "").strip()
            field = "holder_id" if key == "holder_name" else key + "_id"
            row[field] = sha256(label.encode()).hexdigest() if label else None
            if key == "exalter":
                row["is_institution"] = label == "机构专用" if label else None
        elif key in _ENUMS:
            if value not in (None, "") and str(value) not in _ENUMS[key]:
                raise dp.ProviderProtocolError("unknown event classification")
            row[key] = str(value) if value not in (None, "") else None
        else:
            numeric.append(key)
    numbers = dp._finite_values(values, tuple(numeric))
    for key, value in numbers.items():
        if value is not None and (key not in _SIGNED and value < 0
                                  or key in {"holder_num", "pledge_count"} and not value.is_integer()):
            raise dp.ProviderProtocolError("invalid flow amount or count")
    row.update(numbers)
    if ep in ("stk_holdernumber", "top10_holders"):
        if not row["ann_date"] or not day <= row["ann_date"] <= datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d"):
            raise dp.ProviderProtocolError("inconsistent holder publication date")
        if ep == "top10_holders" and not row["holder_id"]:
            raise dp.ProviderProtocolError("holder identity missing")
    return row


def _queries(ep, symbol, first, last):
    if ep in {"top_list", "top_inst"}:
        # These two APIs require a trade_date, even when ts_code is supplied.
        day = first
        while day <= last:
            if day.weekday() < 5:
                yield {"ts_code": symbol, "trade_date": day.strftime("%Y%m%d")}
            day += timedelta(days=1)
        return
    scope = {} if ep == "moneyflow_hsgt" else {"exchange_id" if ep == "margin" else "ts_code": symbol}
    if ep not in _BY_SYMBOL:
        scope.update(start_date=first.strftime("%Y%m%d"), end_date=last.strftime("%Y%m%d"))
    yield scope


def _pages(client, ep, params, symbol, start, end):
    contract = FLOW_FIELDS[ep]
    limit = 500
    seen = set()
    records = []
    offset = 0
    while True:
        page = dict(params, limit=limit, offset=offset) if ep in _PAGED else params
        fields, raw, proof = client._fetch_bounded_dataset(ep, page, contract, limit)
        if len(fields) != len(contract) or set(fields) != set(contract):
            raise dp.ProviderProtocolError("unexpected flow response schema")
        if not raw:
            return records, proof
        fresh = set()
        for item in raw:
            try:
                row = _record(ep, symbol, dict(zip(fields, item, strict=True)))
            except (OverflowError, ValueError) as error:
                raise dp.ProviderProtocolError("invalid flow observation") from error
            if ep not in _BY_SYMBOL and not start <= row["date"] <= end:
                raise dp.ProviderProtocolError("flow date outside scope")
            if "trade_date" in params and row["date"] != params["trade_date"]:
                raise dp.ProviderProtocolError("flow session mismatch")
            identity = tuple(sorted(row.items()))
            if identity in seen:
                raise dp.ProviderProtocolError("overlapping flow pages")
            # No transaction ID: identical events may be distinct executions.
            # Neither dropping nor adding them proves a reliable amount.
            if identity in fresh and ep in {"block_trade", "stk_holdertrade"}:
                raise dp.ProviderProtocolError("ambiguous additive flow records")
            if identity not in fresh:
                fresh.add(identity)
                records.append(row)
        seen.update(fresh)
        offset += len(raw)
        if offset > 50000:
            raise dp.ProviderProtocolError("ambiguous flow pagination")
        # _decode rejects provider has_more on non-paginated requests. For
        # offset-capable endpoints a short page is not proof of completion.
        if ep not in _PAGED:
            if len(raw) >= limit:
                raise dp.ProviderProtocolError("flow reached ambiguous page cap")
            return records, proof


def fetch_flow(provider, ep, symbol, start, end, *, cache=None):
    validate_flow(ep, symbol)
    if not all(isinstance(x, str) and re.fullmatch("[0-9]{8}", x) for x in (start, end)):
        raise ValueError("invalid flow date")
    first, last = (datetime.strptime(x, "%Y%m%d").date() for x in (start, end))
    if not 0 <= (last-first).days < FLOW_DAYS or last >= datetime.now(ZoneInfo("Asia/Shanghai")).date():
        raise ValueError("invalid flow history segment")
    key = (ep, symbol)
    if ep in _BY_SYMBOL and cache is not None and key in cache:
        return [dict(r) for r in cache[key] if start <= r["date"] <= end]

    @dp._observe_access(ep)
    def verified(client):
        rows, proofs = [], []
        for params in _queries(ep, symbol, first, last):
            records, proof = _pages(client, ep, params, symbol, start, end)
            rows.extend(records)
            proofs.append(replace(proof, row_count=len(records)))
        rows.sort(key=lambda r: (r["date"], r.get("ann_date") or "", repr(sorted(r.items()))))
        if ep in _SINGLE and len({r["date"] for r in rows}) != len(rows):
            raise dp.ProviderProtocolError("conflicting daily flow records")
        if ep in _BY_SYMBOL:
            if cache is not None:
                cache[key] = [dict(r) for r in rows]
            rows = [r for r in rows if start <= r["date"] <= end]
            proofs = [replace(proofs[0], row_count=len(rows))]
        return rows, proofs

    return verified(provider)[0]
