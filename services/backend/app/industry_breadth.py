"""Build a fixed-basis SW2021 cohort from versioned provider observations."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import asdict
from decimal import Decimal
import re
from statistics import median

from .data_provider import MAX_SESSION_STATUS_ROWS, ProviderProtocolError
from .market_readiness import _hash, _source_provenance


_SYMBOL = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
METHODOLOGY = "sw2021-base-members-adjusted-close.v1"


def _session_inputs(provider, day):
    closes, close_proof = provider.fetch_sw2021_breadth_closes(day)
    factors = provider.fetch_adjustment_factors(day)
    if not factors.factors or len(factors.factors) >= MAX_SESSION_STATUS_ROWS:
        raise ProviderProtocolError("provider returned an empty or possibly truncated adjustment-factor session")
    suspensions = provider.fetch_suspensions(day)
    if len(suspensions.suspensions) >= MAX_SESSION_STATUS_ROWS:
        raise ProviderProtocolError("provider returned a possibly truncated suspension session")
    proofs = [
        _source_provenance(asdict(proof), endpoint=api)
        for api, proof in (("daily", close_proof), ("adj_factor", factors.provenance),
                           ("suspend_d", suspensions.provenance))
    ]
    return (closes, {row.ts_code: row.adj_factor for row in factors.factors},
            {row.ts_code for row in suspensions.suspensions if row.suspend_type == "S"}, proofs)


def prepare_breadth_snapshot(provider, catalogue, calendar):
    days = sorted(calendar)
    base, end = days[0], days[-1]
    members, membership_proofs = {}, {}
    for entry in catalogue.industries:
        rows, proofs = provider.fetch_sw2021_level1_members(entry.index_code)
        members[entry.index_code] = sorted(
            rows, key=lambda row: (row["ts_code"], row["in_date"], row["out_date"] or "",
                                   row["l2_code"], row["l3_code"]),
        )
        membership_proofs[entry.index_code] = [
            _source_provenance(asdict(proof), endpoint="index_member_all") for proof in proofs
        ]
    security = provider.fetch_security_master()
    security_rows = {row.symbol: (row.list_date, row.delist_date) for row in security.records}
    first, last = _session_inputs(provider, base), _session_inputs(provider, end)
    by_industry = calculate_breadth(members, security_rows, first, last, base, end)
    observed_members = {row["symbol"] for item in by_industry.values() for row in item["members"]}
    return {
        "methodology": METHODOLOGY,
        "session_dates": days,
        "calendar": calendar,
        "industries": [asdict(item) for item in catalogue.industries],
        "membership": members,
        "statistics": by_industry,
        "security_lifecycle": {symbol: security_rows[symbol] for symbol in sorted(observed_members & security_rows.keys())},
        "member_session_inputs": {
            day: {
                "close": {symbol: observed[0][symbol] for symbol in sorted(observed_members & observed[0].keys())},
                "adj_factor": {symbol: observed[1][symbol] for symbol in sorted(observed_members & observed[1].keys())},
                "suspended": sorted(observed_members & observed[2]),
            }
            for day, observed in ((base, first), (end, last))
        },
        "source": {
            "catalogue": _source_provenance(asdict(catalogue.provenance), endpoint="index_classify"),
            "membership": membership_proofs,
            "security_master": {
                "dataset_id": security.dataset_id,
                "request": _source_provenance(asdict(security.provenance), endpoint="stock_basic"),
            },
            "session_inputs": {
                day: {"requests": observed[3], "input_sha256": _hash(
                    [observed[0], observed[1], sorted(observed[2])])}
                for day, observed in ((base, first), (end, last))
            },
        },
    }


def _cohorts(members, date):
    cohorts = {}
    for industry, rows in members.items():
        by_symbol = defaultdict(set)
        for row in rows:
            entered, removed = row["in_date"], row["out_date"] or None
            if entered <= date and (removed is None or date < removed):
                by_symbol[row["ts_code"]].add((entered, removed, row["l2_code"], row["l3_code"]))
        cohorts[industry] = by_symbol
    return cohorts


def calculate_breadth(members, lifecycle, first, last, base, end):
    """Evaluate actual endpoint closes with no forward fill or synthetic flat returns."""
    initial = _cohorts(members, base)
    final = _cohorts(members, end)
    base_industries = Counter(symbol for symbols in initial.values() for symbol in symbols)

    def measure(symbol):
        listing = lifecycle.get(symbol)
        if not _SYMBOL.fullmatch(symbol) or listing is None:
            return None, "identity_unverified"
        listed, delisted = listing
        if listed > base or (delisted is not None and delisted <= end):
            return None, "outside_listed_lifecycle"
        if symbol not in first[0] or symbol not in last[0]:
            suspended = any(symbol not in obs[0] and symbol in obs[2] for obs in (first, last))
            return None, "suspended_without_close" if suspended else "missing_close"
        if symbol not in first[1] or symbol not in last[1]:
            return None, "missing_adjustment_factor"
        initial_price = Decimal(str(first[0][symbol])) * Decimal(str(first[1][symbol]))
        final_price = Decimal(str(last[0][symbol])) * Decimal(str(last[1][symbol]))
        return final_price / initial_price - 1, None

    statistics = {}
    for industry, cohort in initial.items():
        details, returns = [], []
        exclusions = Counter()
        for symbol, intervals in sorted(cohort.items()):
            if len(intervals) != 1 or base_industries[symbol] != 1:
                result, reason, entered, removed = None, "ambiguous_membership", None, None
            else:
                (entered, removed, _, _), = intervals
                result, reason = measure(symbol)
            if reason:
                exclusions[reason] += 1
            else:
                returns.append(result)
            details.append({
                "symbol": symbol, "in_date": entered, "out_date": removed,
                "return": None if result is None else float(result), "exclusion_reason": reason,
            })
        up = sum(value > 0 for value in returns)
        down = sum(value < 0 for value in returns)
        statistics[industry] = {
            "base_members": len(cohort), "participants": len(returns), "excluded": sum(exclusions.values()),
            "exclusion_reasons": dict(exclusions),
            "up": up, "down": down, "flat": len(returns)-up-down,
            "up_ratio": up/len(returns) if returns else None,
            "median_return": float(median(returns)) if returns else None,
            "added_by_end": len(final[industry].keys()-cohort.keys()),
            "removed_by_end": len(cohort.keys()-final[industry].keys()),
            "members": details,
        }
    return statistics
