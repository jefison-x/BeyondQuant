"""Bounded data preparation for SW2021 comparisons and breadth."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .index_history import INDEX_PUBLICATION_EARLIEST_TIME
from .market_automation import _sync_missing_index_daily
from .market_readiness import _hash, _research_date


INDUSTRY_REPAIR_KIND = "sw2021_comparison"
BREADTH_REPAIR_KIND = "sw2021_breadth"
INDUSTRY_REPAIR_KINDS = (INDUSTRY_REPAIR_KIND, BREADTH_REPAIR_KIND)
COMPARISON_INDEXES = ("000300.SH", "000905.SH", "000852.SH")
MAX_COMPARISON_SESSIONS = 20
SW2021_SYMBOL = "SW2021"
COMPARISON_FIELDS = ("close", "amount_ten_thousand_cny", "pe", "pb")
INDUSTRY_CODE = re.compile(r"[0-9]{6}\.SI")
# Bound calendar verification and provider calls even on malformed or sparse calendars.
MAX_INDUSTRY_CALENDAR_DAYS = 60


def industry_preparation_requirement(payload: dict) -> dict:
    if set(payload) != {"scope_kind", "start_date", "end_date"} or payload["scope_kind"] not in INDUSTRY_REPAIR_KINDS:
        raise ValueError("SW2021 preparation requires only scope_kind, start_date and end_date")
    start, end = (_research_date(payload[key], key) for key in ("start_date", "end_date"))
    if start > end:
        raise ValueError("SW2021 preparation requires an ordered interval")
    kind = payload["scope_kind"]
    requirement = {
        "kind": kind,
        "schema_version": kind.replace("_", "-") + "-preparation.v1",
        "start_date": start,
        "end_date": end,
    }
    return {**requirement, "requirement_sha256": _hash(requirement)}


def industry_conversation_scope(kind: str, payload: dict) -> tuple[dict, dict]:
    requirement = industry_preparation_requirement({
        "scope_kind": kind, "start_date": payload.get("start_date"), "end_date": payload.get("end_date"),
    })
    if payload.get("symbols") != [SW2021_SYMBOL]:
        raise ValueError("industry preparation requires only SW2021")
    scope = {
        "asset_type": "industry", "capability_id": kind, "symbols": [SW2021_SYMBOL],
        "use_case": "research", "start_date": requirement["start_date"], "end_date": requirement["end_date"],
    }
    if kind == INDUSTRY_REPAIR_KIND:
        fields = payload.get("fields")
        if (not isinstance(fields, list) or not fields or any(field not in COMPARISON_FIELDS for field in fields)
                or len(set(fields)) != len(fields)):
            raise ValueError("select one or more unique SW2021 research fields")
        scope["fields"] = [field for field in COMPARISON_FIELDS if field in fields]
    elif payload.get("industry_code") is not None:
        code = payload["industry_code"]
        if not isinstance(code, str) or not INDUSTRY_CODE.fullmatch(code):
            raise ValueError("industry_code must be a canonical SW2021 industry code")
        scope["industry_code"] = code
    return scope, requirement


def _calendar_windows(start, end):
    first, last = (datetime.strptime(day, "%Y%m%d") for day in (start, end))
    while first <= last:
        right = first + timedelta(days=min(MAX_INDUSTRY_CALENDAR_DAYS - 1, (last - first).days))
        yield first.strftime("%Y%m%d"), right.strftime("%Y%m%d")
        if right == last:
            break
        first = right + timedelta(days=1)


def _daily_inputs(provider, industry, catalogue, days, sessions):
    """Fetch only contiguous holes. For a long hole, request by industry rather than by day."""
    from .data_provider import Provenance, SwIndustryDailyResult, ProviderProtocolError
    from .research_progress import checkpoint

    if len(days) <= len(catalogue.industries):
        for day in days:
            yield day, provider.fetch_sw2021_level1_daily(day, catalogue)
        return

    rows = {day: [] for day in days}
    proofs = []
    for i, item in enumerate(catalogue.industries):
        checkpoint(i, len(catalogue.industries), "industries")
        series = industry.range_input(provider, item.index_code, days, sessions)
        for bar in series.bars:
            if bar.trade_date not in rows:
                raise ProviderProtocolError("SW2021 observation outside verified calendar")
            rows[bar.trade_date].append(bar)
        proofs.append(series.provenance)
    # The aggregate is the digest of the exact provider receipts. Keep every component
    # receipt in the immutable session so future reads can verify its lineage.
    evidence = Provenance("tushare", "sw_daily", _hash([p.as_dict() for p in proofs]),
                          max(p.retrieved_at for p in proofs), False, sum(p.row_count for p in proofs))
    for day, bars in rows.items():
        if len(bars) != len(catalogue.industries):
            # Recheck sparse range returns once, using an independent single-day query.
            yield day, provider.fetch_sw2021_level1_daily(day, catalogue)
        else:
            yield day, SwIndustryDailyResult(tuple(bars), evidence, tuple(proofs))


def _missing_runs(dates, snapshots):
    # 2,000 is below the provider's 4,000 row cap, even over ten years.
    run = []
    for day in dates:
        if (snapshots[day] or {}).get("state") != "ready":
            run.append(day)
            if len(run) < 2000:
                continue
        if run:
            yield run
            run = []
    if run:
        yield run


def prepare_industry_comparison(
    requirement: dict, *, automation, readiness, industry, provider_factory,
) -> str | None:
    """Prepare one claimed repair using the existing worker and provider budget."""
    start, end = requirement.get("start_date"), requirement.get("end_date")
    if industry_preparation_requirement({
        "scope_kind": requirement.get("kind"), "start_date": start, "end_date": end,
    }) != requirement:
        raise ValueError("SW2021 preparation scope does not match its frozen requirement")
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now.strftime("%Y%m%d")
    if end > today or (end == today and now.strftime("%H:%M") <
                       max(INDEX_PUBLICATION_EARLIEST_TIME, automation.get_config()["schedule_time"])):
        return "sw2021_not_published"

    from .research_progress import checkpoint

    provider = None
    sessions = industry.open_sessions(start, end)
    if sessions is None:
        provider = provider_factory()
        windows = list(_calendar_windows(start, end))
        for i, (left, right) in enumerate(windows):
            checkpoint(i, len(windows), "segments")
            automation.refresh_calendar(provider, start_date=left, end_date=right, only_missing=True)
        sessions = industry.open_sessions(start, end)
    if sessions is None:
        return "sw2021_calendar_incomplete"
    if not sessions:
        return "sw2021_no_sessions"
    if requirement["kind"] == BREADTH_REPAIR_KIND and len(sessions) < 2:
        return "sw2021_breadth_requires_two_sessions"
    snapshots = industry.latest_sessions(sessions)
    catalogue = None
    complete = sum((s or {}).get("state") == "ready" for s in snapshots.values())
    for days in _missing_runs(sessions, snapshots):
        if provider is None:
            provider = provider_factory()
        if catalogue is None:
            catalogue = provider.fetch_sw2021_level1()
        inputs = _daily_inputs(provider, industry, catalogue, days, sessions)
        for offset in range(0, len(days), MAX_COMPARISON_SESSIONS):
            checkpoint(complete, len(sessions), "sessions")
            for day in days[offset:offset + MAX_COMPARISON_SESSIONS]:
                received, result = next(inputs)
                if received != day:
                    raise ValueError("SW2021 date assembly failed")
                snapshots[day] = industry.import_session(day, catalogue, result)
                complete += 1
    checkpoint(complete, len(sessions), "sessions")
    baseline = snapshots[next(iter(sessions))]
    if any(snapshot is not None and snapshot["calendar"]["content_sha256"] != sessions[day]
           for day, snapshot in snapshots.items()):
        return "sw2021_calendar_incomplete"
    if baseline is None or any(
        snapshot is None or snapshot["missing_rows"] or snapshot["industries"] != baseline["industries"]
        for snapshot in snapshots.values()
    ):
        return "sw2021_coverage_incomplete"

    if requirement["kind"] == BREADTH_REPAIR_KIND:
        if industry.read_breadth(start, end)["state"] == "ready":
            return None
        return industry.prepare_breadth(start, end, sessions, provider or provider_factory())

    for index, symbol in enumerate(COMPARISON_INDEXES):
        checkpoint(index, len(COMPARISON_INDEXES), "segments")
        if readiness.index_daily_missing_ranges(symbol, start, end):
            if provider is None:
                provider = provider_factory()
            _sync_missing_index_daily(symbol, start, end, provider=provider, readiness_store=readiness)
    if any(readiness.index_daily_missing_ranges(symbol, start, end) for symbol in COMPARISON_INDEXES):
        return "sw2021_benchmark_incomplete"
    if industry.open_sessions(start, end) != sessions:
        return "sw2021_calendar_incomplete"
    return None
