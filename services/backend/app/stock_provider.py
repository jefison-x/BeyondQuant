"""ADR-0140 read-only stock history. Only named endpoints and bounded periods."""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from . import data_provider as dp
from .financial_evidence import EVIDENCE_FIELDS, fetch_evidence

# A stock-shaped identifier is a routing constraint, not evidence of listing.
# Include historical Beijing codes; do not remap identifiers across exchanges.
STOCK_CODE = re.compile(
    r"(?:(?:60[0135]|68[89])[0-9]{3}\.SH|(?:00[0-3]|30[0-2])[0-9]{3}\.SZ|"
    r"(?:430|83[0-9]|87[0-9]|88[0-9]|920)[0-9]{3}\.BJ)"
)
_NONSTANDARD_BJ = re.compile(r"(?:[0-9]{6}![0-9]|[0-9]{7})\.BJ")

DAILY_DAYS = 5500  # Below 6,000 rows even if every calendar day has a bar.
INDICATOR_PERIODS = 20
TRADE_FIELDS = {
    "daily": ("ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
              "pct_chg", "vol", "amount"),
    "daily_basic": ("ts_code", "trade_date", "close", "pe", "pb", "pe_ttm", "ps", "ps_ttm",
                    "dv_ratio", "dv_ttm", "total_mv", "circ_mv", "turnover_rate"),
    "adj_factor": ("ts_code", "trade_date", "adj_factor"),
}
_REPORT = ("ts_code", "end_date", "ann_date", "update_flag")
_STATEMENT = (*_REPORT, "f_ann_date", "report_type", "comp_type")
FINANCIAL_FIELDS = {
    "fina_indicator": (*_REPORT, "roe", "roe_dt", "eps", "bps", "debt_to_assets", "netprofit_yoy",
                       "or_yoy", "grossprofit_margin", "netprofit_margin", "roic", "roa", "roe_waa",
                       "profit_dedt", "extra_item", "dt_netprofit_yoy", "current_ratio", "quick_ratio",
                       "cash_ratio", "ar_turn", "assets_turn", "assets_to_eqt", "dp_assets_to_eqt",
                       "ocf_to_debt", "ocf_to_shortdebt", "ocfps", "ocf_yoy", "q_roe", "q_dt_roe",
                       "q_ocf_to_sales", "q_sales_yoy", "q_op_qoq", "ebit", "ebitda", "interestdebt", "netdebt"),
    "income": (*_STATEMENT, "revenue", "total_revenue", "n_income", "n_income_attr_p",
               "basic_eps", "operate_profit", "oper_cost", "total_profit", "sell_exp", "admin_exp",
               "fin_exp", "rd_exp", "income_tax"),
    "balancesheet": (*_STATEMENT, "total_assets", "total_liab", "total_hldr_eqy_exc_min_int", "money_cap",
                     "total_hldr_eqy_inc_min_int", "total_cur_assets", "total_cur_liab", "accounts_receiv",
                     "inventories", "goodwill", "st_borr", "lt_borr"),
    "cashflow": (*_STATEMENT, "n_cashflow_act", "n_cashflow_inv_act", "n_cash_flows_fnc_act", "free_cashflow",
                 "net_profit", "c_fr_sale_sg", "c_pay_acq_const_fiolta"),
}
STOCK_FIELDS = {**TRADE_FIELDS, **FINANCIAL_FIELDS, **EVIDENCE_FIELDS}


def _row(ep, values, symbol, start, end, periods):
    code = values["ts_code"]
    if (not isinstance(code, str) or not STOCK_CODE.fullmatch(code)
            or symbol != "ALL" and symbol != code):
        raise dp.ProviderProtocolError("stock series identity mismatch")
    date_field = "trade_date" if ep in TRADE_FIELDS else "end_date"
    day = dp._provider_date(values[date_field], date_field)
    if not start <= day <= end or ep in FINANCIAL_FIELDS and day not in periods.values():
        raise dp.ProviderProtocolError("stock series date outside requested scope")
    row = {"symbol": code, "ts_code": code, "date": day, date_field: day}
    if symbol == "ALL":
        row["universe"] = "ALL"
    first_measure = 2
    if ep in FINANCIAL_FIELDS:
        first_measure = len(_REPORT)
        flag = values["update_flag"]
        if flag not in (None, "", "1", "0", 0, 1) or isinstance(flag, bool):
            raise dp.ProviderProtocolError("invalid update flag")
        row["update_flag"] = str(flag) if flag not in (None, "") else None
        row["ann_date"] = dp._provider_date(values["ann_date"], "ann_date")
        if ep != "fina_indicator":
            first_measure = len(_STATEMENT)
            if str(values["report_type"]) != "1":
                raise dp.ProviderProtocolError("expected cumulative consolidated statement")
            row["report_type"] = "1"
            category = values["comp_type"]
            # Real statements also contain code 7. Preserve the identifier
            # without assigning it a standard industrial-company interpretation.
            if category not in (None, "") and str(category) not in ("1", "2", "3", "4", "7"):
                raise dp.ProviderProtocolError("unexpected financial company type")
            row["comp_type"] = str(category) if category not in ("", None) else None
            actual = values["f_ann_date"]
            row["f_ann_date"] = dp._provider_date(actual, "f_ann_date") if actual not in (None, "") else None
        today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
        if any(not day <= d <= today for d in (row["ann_date"], row.get("f_ann_date")) if d):
            raise dp.ProviderProtocolError("invalid disclosure chronology")
    numbers = dp._finite_values(values, STOCK_FIELDS[ep][first_measure:])
    if all(v is None for v in numbers.values()):
        raise dp.ProviderProtocolError("missing stock measurements")
    if ep in TRADE_FIELDS:
        if any(numbers.get(key) is not None and numbers[key] <= 0
               for key in ("open", "high", "low", "close", "adj_factor")):
            raise dp.ProviderProtocolError("non-positive price or factor")
        if ep == "daily":
            if numbers["close"] is None or any(numbers[k] is not None and numbers[k] < 0 for k in ("vol", "amount")):
                raise dp.ProviderProtocolError("invalid stock bar")
            lo, hi = numbers["low"], numbers["high"]
            if any((lo is not None and price < lo) or (hi is not None and price > hi)
                   for price in (numbers["close"], numbers["open"]) if price is not None):
                raise dp.ProviderProtocolError("inconsistent stock bar")
    return {**row, **numbers}


class _AmbiguousFinancialRevision(dp.ProviderProtocolError):
    """No trustworthy latest record for one symbol and report period."""


def _select(ep, versions):
    if ep in TRADE_FIELDS:
        if len(versions) != 1:
            raise dp.ProviderProtocolError("conflicting stock observations")
        return versions[0]
    # Use the most recent observed disclosure, preferring an explicit revision
    # on equal dates. Never treat update_flag as a correction publication date.
    def rank(row):
        return row.get("f_ann_date") or row["ann_date"], row["ann_date"], row["update_flag"] == "1"

    ordered = sorted(versions, key=rank, reverse=True)
    if len(ordered) > 1 and rank(ordered[0]) == rank(ordered[1]):
        raise _AmbiguousFinancialRevision("ambiguous financial revisions")
    return {**ordered[0], "revision_count": len(ordered) - 1}


def fetch_stock(provider, ep, symbol, start, end, params, periods, limit):
    """One validated segment. VIP endpoints may cap pages below the requested limit."""
    if ep in EVIDENCE_FIELDS:
        if not STOCK_CODE.fullmatch(symbol) or len(periods) != 1:
            raise ValueError("financial evidence requires a single security and period")
        return fetch_evidence(provider, ep, symbol, next(iter(periods.values())), limit)
    api = ep + "_vip" if symbol == "ALL" else ep
    contract = STOCK_FIELDS[ep]

    @dp._observe_access(api)
    def verified(client):
        grouped = {}
        offset = 0
        excluded = 0
        excluded_codes = set()
        while True:
            paged = symbol == "ALL" or ep == "fina_indicator" or offset > 0
            page = {**params, "limit": limit, "offset": offset} if paged else params
            fields, raw, proof = client._fetch_bounded_dataset(api, page, contract, limit)
            if not raw:
                break
            if len(fields) != len(contract) or not all(isinstance(f, str) for f in fields) or set(fields) != set(contract):
                raise dp.ProviderProtocolError("unexpected stock response schema")
            added = False
            for item in raw:
                try:
                    values = dict(zip(fields, item, strict=True))
                    code = values["ts_code"]
                    # Some VIP reports include noncanonical Beijing identifiers.
                    # Never repair or attribute them to another security.
                    if symbol == "ALL" and isinstance(code, str) and _NONSTANDARD_BJ.fullmatch(code):
                        excluded += 1
                        if code not in excluded_codes:
                            excluded_codes.add(code)
                            added = True
                        continue
                    row = _row(ep, values, symbol, start, end, periods)
                except (OverflowError, ValueError) as exc:
                    raise dp.ProviderProtocolError("invalid stock observation") from exc
                versions = grouped.setdefault((row["date"], row["symbol"]), [])
                if row not in versions:
                    versions.append(row)
                    added = True
            if not added:
                raise dp.ProviderProtocolError("repeated stock page")
            offset += len(raw)
            if not paged and len(raw) < limit:
                break
            if offset >= 50000:
                raise dp.ProviderProtocolError("stock pagination exceeded safety bound")
        rows = []
        ambiguous = 0
        for k in sorted(grouped):
            try:
                rows.append(_select(ep, grouped[k]))
            except _AmbiguousFinancialRevision:
                if symbol != "ALL":
                    raise
                # Never resolve conflicts by response order or mix fields from
                # incompatible revisions. Preserve the count on every slice.
                ambiguous += 1
        if ambiguous:
            if not rows:
                raise dp.ProviderProtocolError("market screen contains no unambiguous reports")
            for row in rows:
                row["excluded_ambiguous_companies"] = ambiguous
        if excluded:
            if not rows:
                raise dp.ProviderProtocolError("market screen returned only nonstandard identifiers")
            # A market screen always spans one entire quarter-end. Keep the
            # exclusion count with every result through cache and page slicing.
            for row in rows:
                row["excluded_nonstandard_rows"] = excluded
        return rows, replace(proof, row_count=len(rows))

    rows = verified(provider)[0]
    if ep == "daily" and rows:
        factors = fetch_stock(provider, "adj_factor", symbol, start, end, params, periods, limit)
        by_date = {r["date"]: r["adj_factor"] for r in factors}
        for row in rows:
            row["adj_factor"] = by_date.get(row["date"])
    return rows
