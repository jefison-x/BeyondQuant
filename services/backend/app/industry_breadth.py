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
LEGACY_METHODOLOGY = "sw2021-base-members-adjusted-close.v1"
METHODOLOGY = "sw2021-base-members-adjusted-close.v2"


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
    from .research_progress import checkpoint

    for i, entry in enumerate(catalogue.industries):
        checkpoint(i, len(catalogue.industries), "industries")
        rows, proofs = provider.fetch_sw2021_level1_members(entry.index_code)
        members[entry.index_code] = sorted(
            rows, key=lambda row: (row["ts_code"], row["in_date"], row["out_date"] or "",
                                   row["l2_code"], row["l3_code"]),
        )
        membership_proofs[entry.index_code] = [
            _source_provenance(asdict(proof), endpoint="index_member_all") for proof in proofs
        ]
    checkpoint(len(catalogue.industries), len(catalogue.industries), "industries")
    security = provider.fetch_security_master()
    security_rows = {row.symbol: (row.list_date, row.delist_date) for row in security.records}
    first, last = _session_inputs(provider, base), _session_inputs(provider, end)
    by_industry = calculate_breadth(members, security_rows, first, last, base, end)
    observed_members = {row["symbol"] for item in by_industry.values() for row in item["members"]}
    window_symbols = {row["ts_code"] for rows in members.values() for row in rows
                      if row["in_date"] <= end and (not row["out_date"] or row["out_date"] > base)}
    return {
        "methodology": METHODOLOGY,
        "session_dates": days,
        "calendar": calendar,
        "industries": [asdict(item) for item in catalogue.industries],
        "membership": members,
        "statistics": by_industry,
        "security_lifecycle": {symbol: security_rows[symbol] for symbol in sorted(window_symbols & security_rows.keys())},
        "security_names": {row.symbol: row.name for row in security.records if row.symbol in observed_members},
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


def effective_interval(row, lifecycle):
    """Intersect two half-open observations. Never change a provider date."""
    symbol = row["ts_code"]
    listing = lifecycle.get(symbol)
    if not _SYMBOL.fullmatch(symbol) or not listing or not listing[0]:
        return None, None, "identity_unverified"
    start = max(row["in_date"], listing[0])
    end = min((day for day in (row["out_date"], listing[1]) if day), default=None)
    if end and start >= end:
        return None, None, "empty_effective_interval"
    return start, end, None


def _eligibility(cohorts, lifecycle, day):
    # Evaluate uniqueness across all industries before applying a detail-page filter.
    counts = Counter(symbol for cohort in cohorts.values() for symbol in cohort)
    eligible, reasons = {}, {}
    for industry, cohort in cohorts.items():
        allowed, rejected = set(), {}
        for symbol, intervals in cohort.items():
            if len(intervals) != 1 or counts[symbol] != 1:
                rejected[symbol] = "ambiguous_membership"
                continue
            (entered, removed, _, _), = intervals
            start, stop, reason = effective_interval(
                {"ts_code": symbol, "in_date": entered, "out_date": removed}, lifecycle)
            if reason:
                rejected[symbol] = reason
            elif start > day:
                rejected[symbol] = "not_yet_listed"
            elif stop and stop <= day:
                rejected[symbol] = "already_delisted"
            else:
                allowed.add(symbol)
        eligible[industry], reasons[industry] = allowed, rejected
    return eligible, reasons


def calculate_breadth(members, lifecycle, first, last, base, end):
    """Evaluate actual endpoint closes with no forward fill or synthetic flat returns."""
    initial = _cohorts(members, base)
    final = _cohorts(members, end)
    effective_base, rejected = _eligibility(initial, lifecycle, base)
    effective_end, rejected_end = _eligibility(final, lifecycle, end)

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
            entered = removed = start = stop = None
            reason = rejected[industry].get(symbol)
            if len(intervals) == 1:
                (entered, removed, _, _), = intervals
                if reason != "ambiguous_membership":
                    start, stop, _ = effective_interval(
                        {"ts_code": symbol, "in_date": entered, "out_date": removed}, lifecycle)
            result = None
            if reason is None:
                # Hold the effective opening cohort fixed even if a symbol changes
                # industry before the final session. Delisted shares have no end return.
                result, reason = measure(symbol)
                if reason:
                    exclusions[reason] += 1
                else:
                    returns.append(result)
            details.append({
                "symbol": symbol, "in_date": entered, "out_date": removed,
                "effective_in_date": start, "effective_out_date": stop,
                "eligible_at_base": symbol in effective_base[industry],
                "eligible_at_end": symbol in effective_end[industry],
                "return": None if result is None else float(result), "exclusion_reason": reason,
            })
        up = sum(value > 0 for value in returns)
        down = sum(value < 0 for value in returns)
        statistics[industry] = {
            "raw_base_members": len(cohort), "raw_end_members": len(final[industry]),
            "raw_added_by_end": len(final[industry].keys()-cohort.keys()),
            "raw_removed_by_end": len(cohort.keys()-final[industry].keys()),
            "ineligible_at_base": len(rejected[industry]),
            "ineligible_reasons": dict(Counter(rejected[industry].values())),
            "ineligible_at_end": len(rejected_end[industry]),
            "end_ineligible_reasons": dict(Counter(rejected_end[industry].values())),
            "base_members": len(effective_base[industry]), "end_members": len(effective_end[industry]),
            "participation_ratio": len(returns)/len(effective_base[industry]) if effective_base[industry] else None,
            "participants": len(returns), "excluded": sum(exclusions.values()),
            "exclusion_reasons": dict(exclusions),
            "up": up, "down": down, "flat": len(returns)-up-down,
            "up_ratio": up/len(returns) if returns else None,
            "median_return": float(median(returns)) if returns else None,
            "added_by_end": len(effective_end[industry] - effective_base[industry]),
            "removed_by_end": len(effective_base[industry] - effective_end[industry]),
            "members": details,
        }
    return statistics


def project_legacy_breadth(snapshot):
    """Derive only from a verified v1 snapshot. Missing identities stay quarantined."""
    base, end = snapshot["session_dates"][0], snapshot["session_dates"][-1]
    inputs = snapshot["member_session_inputs"]

    def endpoint(day):
        row = inputs[day]
        return row["close"], row["adj_factor"], set(row["suspended"])

    return calculate_breadth(snapshot["membership"], snapshot["security_lifecycle"],
                             endpoint(base), endpoint(end), base, end)


def membership_checks(members, lifecycle, base, end):
    """Check observed intervals intersecting the window, without inferring unobserved events."""
    intervals = defaultdict(list)
    checks = {industry: defaultdict(set) for industry in members}
    for industry, rows in members.items():
        for row in rows:
            if not row.get("ts_code"):
                continue
            symbol = row["ts_code"]
            entered, removed = row["in_date"], row["out_date"] or "99999999"
            if entered > end or removed <= base:
                continue
            intervals[symbol].append((entered, removed, industry))
            if symbol not in lifecycle:
                checks[industry][symbol].add("lifecycle_unverified")
                continue
            listed, delisted = lifecycle[symbol]
            if min(removed, delisted or "99999999") <= max(entered, listed):
                checks[industry][symbol].add("empty_effective_interval")
            if entered < listed:
                checks[industry][symbol].add("entered_before_listing")
            if delisted and delisted <= end and removed > delisted:
                checks[industry][symbol].add("active_after_delisting")

    for symbol, events in intervals.items():
        if len(events) < 2:
            continue
        events.sort()
        # A conflicting interval cannot support a unique industry transfer.
        _, latest_stop, owner = events[0]
        conflict = False
        for start, stop, industry in events[1:]:
            if start < latest_stop:
                checks[owner][symbol].add("overlap")
                checks[industry][symbol].add("overlap")
                conflict = True
            if stop > latest_stop:
                latest_stop, owner = stop, industry
        if conflict:
            continue
        for (_, stop, previous), (start, _, current) in zip(events, events[1:]):
            if stop < start:
                checks[previous][symbol].add("interval_gap")
                checks[current][symbol].add("interval_gap")
            elif previous != current:
                checks[previous][symbol].add("transferred_out")
                checks[current][symbol].add("transferred_in")
    return checks
