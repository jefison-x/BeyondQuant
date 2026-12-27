"""Versioned Tushare observations for conversation research (ADR-0138)."""
from datetime import datetime, timedelta, timezone
from itertools import groupby

from . import series_provider, fund_study
from .series_history import segments, coverage, windows, SESSION_SERIES, FINANCE, FINANCE_SCHEMA
from .series_analysis import analyze_series
from .series_history import FLOW_FIELDS, FLOW_EVENTS, FLOW_SCHEMA
from .stock_analysis import bind_report_lifecycle, validate_screen
from .db import PgStoreMixin, execute, fetch_one
from .market_readiness import _hash, _research_date

SERIES_KIND = "market_series"
SERIES_TOOL = "byq_market_series"
PAGE = 40
_FUND_ROSTER = "fund_screen_roster_lifecycle_v1"
_LATEST_MASTER = """SELECT snapshot_id FROM security_master_snapshots
    WHERE provider='tushare' AND endpoint='stock_basic'
    ORDER BY retrieved_at DESC,created_at DESC,snapshot_id DESC LIMIT 1"""


def series_scope(payload):
    if set(payload) != {"symbols", "fields", "start_date", "end_date"} or any(
        not isinstance(payload[key], list) or len(payload[key]) != 1 for key in ("symbols", "fields")
    ):
        raise ValueError("one research series and one symbol required")
    symbol, endpoint = payload["symbols"][0], payload["fields"][0]
    dates = {key: _research_date(payload[key], key) for key in ("start_date", "end_date")}
    if isinstance(endpoint, str) and endpoint in fund_study.STUDIES:
        fund_study.validate(endpoint, symbol)
        series_provider.validate_dates(**dates)
    elif endpoint == "fund_screen":
        from .fund_screen import screen_selector
        screen_selector(symbol)
        series_provider.validate_dates(**dates)
    else:
        series_provider.validate_history(endpoint, symbol, **dates)
    scope = {**payload, **dates, "asset_type": "series", "capability_id": SERIES_KIND, "use_case": "research"}
    req = {"kind": SERIES_KIND, "symbol": symbol, "endpoint": endpoint, **dates}
    return scope, {**req, "requirement_sha256": _hash(req)}


def validated(req):
    scope, expected = series_scope(dict(symbols=[req.get("symbol")], fields=[req.get("endpoint")],
                                        start_date=req.get("start_date"), end_date=req.get("end_date")))
    if req != expected:
        raise ValueError("series requirement mismatch")
    return scope


def _query(req):
    return {key: req[key] for key in ("endpoint", "symbol", "start_date", "end_date")}


def _verified_rows(record, query):
    rows = record["rows_json"]
    document = {**query, "rows": rows}
    if record.get("integrity_json") is not None:
        document["integrity"] = record["integrity_json"]
    if _hash(document) != record["data_version"]:
        raise ValueError("series version mismatch")
    return rows


def observed_empty_screen(query, integrity):
    # A sealed empty event response is evidence of absence in this feed only.
    if query["endpoint"] == "fund_filing" and isinstance(integrity, dict):
        return (integrity.get("fund_schema") == fund_study.SCHEMA and integrity.get("basis") == "observed_filings"
                and integrity.get("status") == "observed_only" and integrity.get("observed_count") == 0
                and integrity.get("dates_sha256") == _hash([]) and integrity.get("segment_count", 0) > 0)
    if query["endpoint"] in FLOW_EVENTS and isinstance(integrity, dict):
        return (integrity.get("flow_schema") == FLOW_SCHEMA and integrity.get("basis") == "observed_events"
                and integrity.get("status") == "observed_only" and integrity.get("observed_count") == 0
                and integrity.get("dates_sha256") == _hash([]) and integrity.get("segment_count", 0) > 0)
    if not (query["endpoint"] == "fund_screen" and isinstance(integrity, dict)
            and integrity.get("status") == "observed_only" and integrity.get("market") in ("E", "O")
            and integrity.get("catalog_source") in ("local", "provider") and integrity.get("detail_count") == 0):
        return False
    if integrity.get("distinct_products") == integrity.get("matching_classes") == 0:
        return True
    from .fund_screen import _screen_batch

    _, bounds = _screen_batch(query["symbol"])
    total, batch = integrity.get("distinct_products"), integrity.get("batch")
    return (bounds is not None and type(total) is int and 0 < total < bounds[0]
            and isinstance(batch, dict) and batch.get("explicit") is True
            and (batch.get("requested_start"), batch.get("requested_end")) == bounds
            and batch.get("screened_start") is None and batch.get("screened_end") is None
            and batch.get("next_selector") is None and batch.get("shortfall_reason") == "catalog_exhausted")


class MarketSeriesStore(PgStoreMixin):
    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS market_series_snapshots (
            data_version TEXT PRIMARY KEY, endpoint TEXT NOT NULL, symbol TEXT NOT NULL,
            start_date TEXT NOT NULL, end_date TEXT NOT NULL, rows_json JSONB NOT NULL,
            checked_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
        "ALTER TABLE market_series_snapshots ADD COLUMN IF NOT EXISTS integrity_json JSONB",
        """CREATE TABLE IF NOT EXISTS market_series_segments (
           endpoint TEXT NOT NULL, symbol TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
           rows_json JSONB NOT NULL, data_version TEXT NOT NULL, checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
           PRIMARY KEY(endpoint,symbol,start_date,end_date))""",
        "ALTER TABLE market_series_segments ADD COLUMN IF NOT EXISTS financial_schema TEXT",
        """CREATE INDEX IF NOT EXISTS market_series_lookup
            ON market_series_snapshots(endpoint,symbol,start_date,end_date,checked_at DESC)""",
    ]

    def read(self, req, version=None, offset=0, screen=None):
        return self._read(req, version, offset, screen)

    def comparison_input(self, req, version):
        """Internal only. The caller must authorize each required query and exact pinned version."""
        if not isinstance(version, str) or not version:
            raise ValueError("comparison requires a pinned series version")
        return self._read(req, version, 0, None, all_rows=True)

    def _read(self, req, version, offset, screen, *, all_rows=False):
        validated(req)
        validate_screen(req["endpoint"], req["symbol"], screen)
        if type(offset) is not int or offset < 0 or (offset and not version):
            raise ValueError("series pagination requires a pinned version")
        query = _query(req)
        record = self._fetch_one("""SELECT rows_json,data_version,checked_at,integrity_json FROM market_series_snapshots
            WHERE endpoint=:endpoint AND symbol=:symbol AND start_date=:start_date AND end_date=:end_date
              AND ((CAST(:version AS text) IS NOT NULL AND data_version=:version)
                   OR (CAST(:version AS text) IS NULL AND checked_at >= now() -
                      CASE WHEN jsonb_array_length(rows_json)>0 THEN interval '24 hours' ELSE interval '15 minutes' END))
            ORDER BY checked_at DESC LIMIT 1""", {**query, "version": version})
        if record and not version and req["endpoint"] in FINANCE:
            if (record["integrity_json"] or {}).get("financial_schema") != FINANCE_SCHEMA:
                record = None
        if record and req["endpoint"] in fund_study.STUDIES:
            integrity = record["integrity_json"] or {}
            if not version and req["endpoint"] == "fund_filing" and integrity.get("filing_match_version") != 2:
                record = None
            if not version and integrity.get("catalog_version"):
                from .fund_catalog import read_version
                if (read_version(self) or {}).get("version_id") != integrity["catalog_version"]:
                    record = None
        elif record and (req["symbol"] == "ALL" or req["endpoint"] == "fund_screen"):
            integrity = record["integrity_json"] or {}
            if integrity.get("lifecycle_policy") != "v1":
                record = None
            elif not version and req["symbol"] == "ALL":
                latest = self._fetch_one(_LATEST_MASTER)
                if (not latest or "unmatched_master_count" not in integrity
                        or _hash(latest["snapshot_id"]) != integrity.get("lifecycle_source_version")):
                    record = None
        if record and not version and req["endpoint"] == "fund_screen":
            from .fund_catalog import read_version
            from .fund_screen import full_screen
            active = read_version(self)
            integrity = record["integrity_json"] or {}
            if ("batch" not in integrity or integrity.get("catalog_version") != (active or {}).get("version_id")
                    or full_screen(req["symbol"]) != bool(integrity.get("full_scan"))):
                record = None
        if not record:
            return {**query, "state": "version_changed" if version else "not_prepared", "data_version": None}
        rows = _verified_rows(record, query)
        if offset and offset >= len(rows):
            raise ValueError("offset exceeds series length")
        integrity = record["integrity_json"] or coverage(query, rows, 1)
        ready = bool(rows) or observed_empty_screen(query, integrity)
        if req["endpoint"] in fund_study.STUDIES:
            analysis = fund_study.analyze(req["endpoint"], rows, integrity) if ready else None
        elif req["endpoint"] == "fund_screen":
            from .fund_screen import analyze_screen
            analysis = analyze_screen(rows, integrity) if ready else None
        elif ready and not rows and req["endpoint"] in FLOW_EVENTS:
            analysis = dict(count=0, date_field="date", financial_tables=[], formula_version=FLOW_SCHEMA,
                            latest=None, truncated=False, notes=["指定区间无返回观测，不能证明事件未发生或风险为零。"])
        else:
            analysis = analyze_series(req["endpoint"], rows, symbol=req["symbol"],
                                      complete=integrity["status"] == "complete", screen=screen,
                                      # Before ADR-0148 no official edition was pinned. Never
                                      # enrich that snapshot with evidence acquired afterwards.
                                      official_cutoff=integrity.get("official_gdp_cutoff", datetime.min.replace(
                                          tzinfo=timezone.utc))) if rows else None
        if analysis and req["endpoint"] == "fund_portfolio":
            from .fund_screen import portfolio_summary
            last_period = max(r["end_date"] for r in rows)
            summary = portfolio_summary([r for r in rows if r["end_date"] == last_period])
            ratio = summary["top10_stock_pct"]
            concentration = f"{ratio}%" if ratio is not None else "未核实，不用部分权重推算"
            analysis["notes"].insert(0, (
                "stk_mkv_ratio 单位为%，分母为基金持有的全部股票市值，严禁解读为占基金净资产或总资产。"
                "stk_float_ratio 是占流通股本比例。"
                f"最近报告期{last_period}，公告日{summary['announced']}，前十大占股票市值合计{concentration}。"
            ))
        if analysis and req["endpoint"] in series_provider.STOCK_FIELDS:
            # A follow-up can switch endpoints without changing the symbol or
            # dates. The plan belongs to this exact snapshot, not the prior turn.
            analysis["notes"].insert(0, (
                f"本次 {req['endpoint']} 快照共 {len(rows)} 条观测，"
                f"后台逻辑分段数为 {integrity['segment_count']}。"
                "分段数只在用户询问时按本次回执说明，不能沿用上一轮，也不是网络调用次数。"
            ))
        if analysis and req["symbol"] == "ALL" and req["endpoint"] in FINANCE:
            counts = integrity["lifecycle_exclusions"]
            if integrity.get("excluded_ambiguous_companies"):
                analysis["notes"].append(
                    f"另有{integrity['excluded_ambiguous_companies']}家公司同一报告期版本冲突，"
                    "无法确定唯一记录，已排除，可能同时计入基础清单未匹配数。")
            if "unmatched_master_count" in integrity:
                analysis["notes"].append(
                    f"同一基础清单报告期末合格{integrity['eligible_master_count']}家，"
                    f"其中{integrity['unmatched_master_count']}家在本次标准化财报中没有匹配记录，"
                    "不是资格剔除，不推断未披露或供应商漏数。该差额与已匹配但指标为空分开统计。")
            analysis["notes"].append(
                f"按报告期末核对证券存续。标准代码报告{integrity['raw_report_count']}条，"
                f"排除尚未上市{counts.get('not_yet_listed', 0)}条、退市{counts.get('delisted', 0)}条、"
                f"身份或日期未核实{counts.get('unverified', 0)}条。"
                "基于当前取得的基础资料核对，不证明当时可知或可交易。")
        if analysis and integrity["status"] != "complete":
            analysis["notes"].append("未核验为连续完整历史。仅按有效观测计算，缺口会影响结论。")
            for key in ("annualized_volatility_pct", "sharpe_ratio"):
                if key in analysis:
                    analysis[key] = None
        contract = {}
        if req["endpoint"] in fund_study.STUDIES:
            contract = dict(contract_version="data-center.v2", formula_version=fund_study.SCHEMA)
        if req["endpoint"] in FLOW_FIELDS:
            if integrity.get("flow_schema") != FLOW_SCHEMA:
                raise ValueError("unknown flow snapshot schema")
            contract = dict(contract_version="data-center.v2", formula_version=FLOW_SCHEMA)
        if req["endpoint"] in FINANCE and (record["integrity_json"] or {}).get("financial_schema") == FINANCE_SCHEMA:
            contract = dict(contract_version="data-center.v2", formula_version=FINANCE_SCHEMA)
        elif req["endpoint"] in FINANCE and analysis:
            # Pinned pre-upgrade observations must not imply new field coverage.
            analysis.pop("financial_tables", None)
            analysis.pop("formula_version", None)
        return {**query, **contract, "state": "ready" if ready else "empty", "integrity": integrity, "analysis": analysis,
                "rows": rows if all_rows else rows[offset:offset+PAGE],
                "total_rows": len(rows), "offset": offset, "next_offset": offset+PAGE if not all_rows and offset+PAGE < len(rows) else None,
                "data_version": record["data_version"] if ready else None, "checked_at": record["checked_at"],
                "source": "Tushare", "coverage": "observations_only", "point_in_time_verified": False}

    def assess(self, requirement, scope):
        if validated(requirement) != {k: v for k, v in scope.items() if k != "kind"}:
            raise ValueError("series projection mismatch")
        result = self.read(requirement)
        return {"state": result["state"], "required_session_count": 1, "required_cell_count": 1,
                "missing_count": int(result["state"] != "ready"), "ready_input_sha256": result["data_version"]}

    def _chunk(self, query, provider, dividend_cache, guard):
        # A shifted window can overlap multiple earlier segments. Verify their
        # original hashes before slicing. Newer evidence wins on overlapping days.
        cached = self._execute("""SELECT start_date,end_date,rows_json,data_version FROM market_series_segments
            WHERE endpoint=:endpoint AND symbol=:symbol AND start_date<=:end_date AND end_date>=:start_date
            AND checked_at >= now() - CASE WHEN jsonb_array_length(rows_json)>0
                THEN interval '24 hours' ELSE interval '15 minutes' END
            AND financial_schema IS NOT DISTINCT FROM CAST(:schema AS TEXT)
            ORDER BY checked_at DESC, data_version""",
            {**query, "schema": FINANCE_SCHEMA if query["endpoint"] in FINANCE else None})
        if not cached:
            return self._fetch_chunk(query, provider, dividend_cache, guard)
        endpoint = query["endpoint"]
        start, end = query["start_date"], query["end_date"]
        dates = [day for day, _ in windows(start, end, 1)]
        remaining = set(dates)
        records = []
        date_field = {"fund_nav": "nav_date", "fund_portfolio": "end_date", "fund_div": "ann_date"}.get(
            endpoint, "trade_date")
        if endpoint in series_provider.STOCK_FIELDS or endpoint in FLOW_FIELDS:
            date_field = "date"
        for source in cached:
            lo, hi = source["start_date"], source["end_date"]
            used = {day for day in remaining if lo <= day <= hi}
            if not used:
                continue
            rows = _verified_rows(source, {**query, "start_date": lo, "end_date": hi})
            if endpoint in series_provider.MACRO_FIELDS:
                periods = series_provider.period_ends(lo, hi, endpoint == "cn_gdp")
                records.extend(r for r in rows if periods[r.get("quarter") or r.get("month")] in used)
            else:
                records.extend(r for r in rows if r[date_field] in used)
            remaining -= used
            if not remaining:
                break
        for missing, group in groupby(dates, remaining.__contains__):
            if missing:
                gap = list(group)
                for a, b in segments(endpoint, gap[0], gap[-1]):
                    records.extend(self._fetch_chunk({**query, "start_date": a, "end_date": b},
                                                     provider, dividend_cache, guard))
        key = series_provider.MACRO_FIELDS[endpoint][0] if endpoint in series_provider.MACRO_FIELDS else date_field
        return sorted(records, key=lambda row: row[key])

    def _fetch_chunk(self, query, provider, dividend_cache, guard):
        options = {"dividend_cache": dividend_cache} if query["endpoint"] == "fund_div" or query["endpoint"] in FLOW_FIELDS else {}
        rows = series_provider.fetch_series(provider(), **query, **options)
        self._save_chunk(query, rows, guard)
        return rows

    def _save_chunk(self, query, rows, guard):
        # Commit each verified segment independently. Partial jobs never write
        # the public snapshot; a restarted Worker only needs the remaining gaps.
        with self._transaction() as conn:
            if guard:
                guard(conn)
            execute(conn, """INSERT INTO market_series_segments
                (endpoint,symbol,start_date,end_date,rows_json,data_version,financial_schema)
                VALUES (:endpoint,:symbol,:start_date,:end_date,:rows,:version,:schema)
                ON CONFLICT(endpoint,symbol,start_date,end_date) DO UPDATE SET
                    financial_schema=EXCLUDED.financial_schema,
                    rows_json=EXCLUDED.rows_json,data_version=EXCLUDED.data_version,checked_at=now()""",
                {**query, "schema": FINANCE_SCHEMA if query["endpoint"] in FINANCE else None, "rows": rows, "version": _hash({**query, "rows": rows})})

    def _screen_section(self, query, load, guard):
        """Reuse sealed cross-sections across categories, retries and shifted windows."""
        cached = self._fetch_one("""SELECT rows_json,data_version FROM market_series_segments
            WHERE endpoint=:endpoint AND symbol=:symbol AND start_date=:start_date AND end_date=:end_date
              AND checked_at>=now()-CASE WHEN jsonb_array_length(rows_json)>0
                THEN interval '24 hours' ELSE interval '15 minutes' END""", query)
        if cached:
            return _verified_rows(cached, query)
        rows = load()
        self._save_chunk(query, rows, guard)
        return rows

    def _fund_roster(self, query, symbol, load, guard):
        from .fund_catalog import read_version

        def scope(version):
            return {**query, "endpoint": _FUND_ROSTER, "symbol": f"{symbol}#{version or ''}"}

        active = (read_version(self) or {}).get("version_id")
        identity = scope(active)
        lookup = """SELECT rows_json,data_version FROM market_series_segments
            WHERE endpoint=:endpoint AND symbol=:symbol AND start_date=:start_date AND end_date=:end_date"""
        cached = self._fetch_one(lookup + " AND checked_at>=now()-interval '24 hours'", identity)
        if cached:
            roster, = _verified_rows(cached, identity)
            return roster

        roster = load()
        identity = scope(roster["metadata"].get("catalog_version"))
        rows = [roster]
        with self._transaction() as conn:
            if guard:
                guard(conn)
            # Keep the winning roster when preparations for different batches
            # overlap. A new catalogue version opens a new order.
            record = fetch_one(conn, """INSERT INTO market_series_segments
                (endpoint,symbol,start_date,end_date,rows_json,data_version)
                VALUES (:endpoint,:symbol,:start_date,:end_date,:rows,:version)
                ON CONFLICT(endpoint,symbol,start_date,end_date) DO UPDATE SET
                    rows_json=EXCLUDED.rows_json,data_version=EXCLUDED.data_version,checked_at=now()
                WHERE market_series_segments.checked_at<now()-interval '24 hours'
                RETURNING rows_json,data_version""", {**identity, "rows": rows,
                    "version": _hash({**identity, "rows": rows})})
            if record is None:
                record = fetch_one(conn, lookup, identity)
            winner, = _verified_rows(record, identity)
            return winner

    def prepare(self, requirement, provider_factory, *, calendar=None, automation=None, stop=lambda: False, guard=None):
        state = self.read(requirement)["state"]
        if state != "not_prepared":
            return "series_empty" if state == "empty" else None
        query = _query(requirement)
        endpoint = query["endpoint"]
        start, end = query["start_date"], query["end_date"]
        # One adapter per task to preserve pacing, credential and retry budgets.
        client = None

        def provider():
            nonlocal client
            if client is None:
                client = provider_factory()
            return client

        if endpoint in fund_study.STUDIES:
            sessions = set()
            if endpoint == "fund_peer":
                if calendar is None:
                    return "series_calendar_incomplete"
                for a, b in windows(start, end, 366):
                    if stop():
                        return "series_stopped"
                    days = calendar.open_sessions(a, b)
                    if days is None and automation is not None:
                        automation.refresh_calendar(provider(), start_date=a, end_date=b, only_missing=True)
                        days = calendar.open_sessions(a, b)
                    if days is None:
                        return "series_calendar_incomplete"
                    sessions.update(days)
                if not sessions:
                    return "series_calendar_incomplete"
            try:
                rows, integrity = fund_study.prepare(self, provider, query, stop, guard, sorted(sessions))
            except InterruptedError:
                return "series_stopped"
            except fund_study.MissingProduct:
                return "fund_catalog_not_prepared"
            if stop():
                return "series_stopped"
            return self._publish(query, rows, integrity, guard)
        if endpoint == "fund_screen":
            from .fund_catalog import screen_rows
            from .fund_screen import build_screen, full_screen

            def chunk(q):
                if q["endpoint"] not in ("fund_nav", "fund_portfolio", "fund_daily"):
                    raise ValueError("unexpected fund screening input")
                data = []
                for a, b in segments(q["endpoint"], q["start_date"], q["end_date"]):
                    if stop():
                        raise InterruptedError
                    data.extend(self._chunk({**q, "start_date": a, "end_date": b}, provider, {}, guard))
                return data

            try:
                if full_screen(query["symbol"]):
                    from .fund_universe import build_universe
                    from .fund_catalog import read_version
                    if not read_version(self):
                        return "fund_catalog_not_prepared"
                    sessions = {}
                    for a, b in windows(start, end, 366):
                        if stop():
                            return "series_stopped"
                        days = calendar.open_sessions(a, b) if calendar is not None else None
                        if days is None and automation is not None and calendar is not None:
                            automation.refresh_calendar(provider(), start_date=a, end_date=b, only_missing=True)
                            days = calendar.open_sessions(a, b)
                        if days is None:
                            return "series_calendar_incomplete"
                        sessions.update(days)
                    rows, integrity = build_universe(query, provider, stop, sessions, chunk,
                        local=lambda market: screen_rows(self, None, market),
                        cache=lambda identity, load: self._screen_section(identity, load, guard))
                    current_sessions = {}
                    for a, b in windows(start, end, 366):
                        if stop():
                            return "series_stopped"
                        current = calendar.open_sessions(a, b)
                        if current is None:
                            return "series_calendar_incomplete"
                        current_sessions.update(current)
                    if sessions != current_sessions:
                        return "series_calendar_incomplete"
                    if (read_version(self) or {}).get("version_id") != integrity["catalog_version"]:
                        return "fund_catalog_changed"
                else:
                    rows, integrity = build_screen(query, provider, stop, chunk=chunk,
                        local=lambda code, market: screen_rows(self, code, market),
                        roster=lambda symbol, load: self._fund_roster(query, symbol, load, guard))
            except InterruptedError:
                return "series_stopped"
            if stop():
                return "series_stopped"
            return self._publish(query, rows, integrity, guard)

        sessions = None
        if calendar is not None and endpoint in SESSION_SERIES:
            sessions = set()
            for a, b in windows(start, end, 366):
                if stop():
                    return "series_stopped"
                days = calendar.open_sessions(a, b)
                if days is None:
                    automation.refresh_calendar(provider(), start_date=a, end_date=b, only_missing=True)
                    days = calendar.open_sessions(a, b)
                if days is None:
                    return "series_calendar_incomplete"
                sessions.update(days)

        prefix = self._fetch_one("""SELECT rows_json,data_version,end_date,integrity_json FROM market_series_snapshots
            WHERE endpoint=:endpoint AND symbol=:symbol AND start_date=:start_date AND end_date<:end_date
              AND checked_at>=now()-interval '24 hours' AND jsonb_array_length(rows_json)>0
              AND integrity_json->>'status' IS DISTINCT FROM 'partial'
            ORDER BY end_date DESC,checked_at DESC LIMIT 1""", query)
        rows = []
        count = 0
        # A published ALL screen has already excluded companies. Reuse the raw
        # segment, never this filtered prefix, on a new directory version.
        if prefix and endpoint in FINANCE and (prefix["integrity_json"] or {}).get("financial_schema") != FINANCE_SCHEMA:
            prefix = None
        if prefix and query["symbol"] != "ALL":
            start = (datetime.strptime(prefix["end_date"], "%Y%m%d")+timedelta(days=1)).strftime("%Y%m%d")
            rows = _verified_rows(prefix, {**query, "end_date": prefix["end_date"]})
            count = (prefix["integrity_json"] or {}).get("segment_count", 1)
        dividend_cache = {}
        for a, b in segments(endpoint, start, end):
            if stop():
                return "series_stopped"
            rows.extend(self._chunk({**query, "start_date": a, "end_date": b}, provider, dividend_cache, guard))
            count += 1
        if stop():
            return "series_stopped"
        lifecycle = {}
        if query["symbol"] == "ALL":
            master = self._execute(f"""SELECT snapshot_id,symbol,list_date,delist_date,list_status
                FROM security_master_snapshot_members WHERE snapshot_id=({_LATEST_MASTER})""")
            if not master:
                return "security_master_not_prepared"
            period, = series_provider.period_ends(query["start_date"], end, True).values()
            rows, lifecycle = bind_report_lifecycle(rows, master, period)
        integrity = {**coverage(query, rows, count, sessions), **lifecycle}
        return self._publish(query, rows, integrity, guard)

    def _publish(self, query, rows, integrity, guard):
        if query["endpoint"] == "cn_gdp":
            from .macro_analysis import official_gdp_cutoff
            integrity = {**integrity, "official_gdp_cutoff": official_gdp_cutoff()}
        version = _hash({**query, "rows": rows, "integrity": integrity})
        with self._transaction() as conn:
            if guard:
                guard(conn)
            execute(conn, """INSERT INTO market_series_snapshots
                (data_version,endpoint,symbol,start_date,end_date,rows_json,integrity_json)
                VALUES (:version,:endpoint,:symbol,:start_date,:end_date,:rows,:integrity)
                ON CONFLICT(data_version) DO UPDATE SET checked_at=now()""",
                {**query, "version": version, "rows": rows, "integrity": integrity})
        return None if rows or observed_empty_screen(query, integrity) else "series_empty"
