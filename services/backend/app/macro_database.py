"""ADR-0148. Versioned, admin-synchronised economic observations for read-only research."""
from datetime import datetime
from decimal import Decimal
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from . import data_provider as dp
from .db import PgStoreMixin, execute, fetch_one, transaction
from .macro_analysis import enrich_macro, official_gdp_cutoff, official_gdp_releases
from .macro_dataset import DATASETS, DERIVED, amount, day_key, derive, period_end, refresh, rounded
from .market_readiness import _hash
from .macro_releases_cn import releases
from .series_provider import period_ends


_catalog_summaries = {}
MACRO_SYMBOLS = {k: v.symbol for k, v in DATASETS.items()}


class MacroSyncBusy(RuntimeError):
    pass


def quality_tier(endpoint):
    if endpoint in ("cn_schedule", "eco_cal"):
        return "auxiliary"
    return "structured" if DATASETS[endpoint].source == "Tushare" else "archive"


def metric_unit(endpoint, field):
    from .macro_dataset import rate_fields
    if field in rate_fields(endpoint):
        return "%"
    label = _metadata(endpoint)["fields"][field]
    unit = re.search(r"（([^（）]+)）$", label)
    if unit:
        return unit[1]
    return "指数点" if endpoint == "cn_pmi" else "原单位"


def _metadata(endpoint):
    spec = DATASETS[endpoint]
    return dict(endpoint=endpoint, name=spec.name, frequency=spec.frequency, symbol=spec.symbol,
                source=spec.source, quality_tier=quality_tier(endpoint),
                contract_version="data-center.v2", formula_version="macro.v2",
                baseline_metrics=["stock_yoy_pct", "monthly_increment_yoy_delta_100m"] if endpoint=="sf_month" else [],
                supports_release_cutoff=quality_tier(endpoint)=="archive", fields={**spec.fields, **DERIVED.get(endpoint, {})})


def _identity(endpoint, rows):
    return _hash({"schema": "macro-observations.v1", "endpoint": endpoint, "rows": rows})


def _require_preserved(previous, rows):
    # A full refresh can revise observations, never withdraw a period or
    # replace a previously verified official vintage with another release.
    keys = {(r["period_end"], r.get("published_at")) for r in rows}
    if len(keys) != len(rows) or any((r["period_end"], r.get("published_at")) not in keys for r in previous):
        raise dp.ProviderProtocolError("inconsistent macro refresh coverage")


def _slice(endpoint, rows, cutoff=None):
    if endpoint == "nbs_gdp":
        eligible = [r for r in rows if not cutoff or r["published_at"][:10].replace("-", "") <= cutoff]
        if not eligible:
            return []
        latest = max(eligible, key=lambda r: r["published_at"])["version"]
        return sorted([r for r in eligible if r["version"] == latest], key=lambda r: r["period_end"])
    if endpoint in ("pbc_credit", "nbs_activity") and cutoff:
        return [r for r in rows if r["published_at"][:10].replace("-", "") <= cutoff]
    return rows


def _integrity(endpoint, rows, start=None, end=None):
    spec = DATASETS[endpoint]
    days = [r["period_end"] for r in rows]
    if days != sorted(set(days)):
        raise ValueError("invalid observations")
    result = dict(status="observed_only", segment_count=1, missing_count=None, dates_sha256=_hash(days),
                  observed_count=len(days), basis="observed_dates",
                  valid_counts={k: sum(r.get(k) is not None for r in rows)
                                for k in _metadata(endpoint)["fields"]})
    if spec.key in ("quarter", "month") and days:
        expected = set(period_ends(start or days[0], end or days[-1], spec.key == "quarter").values())
        missing = sorted(expected.difference(days))
        if not expected.issuperset(days):
            raise ValueError("invalid macro dates")
        result.update(status="partial" if missing else "complete", basis="statistical_period_end",
                      missing_count=len(missing), missing_sample=missing[:10], expected_count=len(expected))
    return result


def _analysis(endpoint, rows, integrity, metric=None):
    from .macro_dataset import rate_fields
    spec = DATASETS[endpoint]
    complete = integrity["status"] == "complete"
    result = dict(count=len(rows), date_field=spec.key, notes=[
        "统计期覆盖与指标有效数独立核验；波动、差额与分位仅针对返回的观测。",
        "原始数据可能经过修订，采集日期不等于首次发布日期。" if spec.source == "Tushare" else
        "仅按核实的发布表及发布时间引用，不推断为首次公布或实时数据。"])
    if quality_tier(endpoint) == "auxiliary":
        result["notes"].append("日程与事件仅作辅助证据。日期为事件日期，非统计期或发布证明。空值、冲突及预测值不得填补正式序列。")
    if endpoint == "cn_m":
        result["notes"].append("2025年起 M1 定义调整；未经同口径核验，不作跨定义 M1 水平增长比较。")
    if endpoint == "sf_month":
        result["notes"].append("存量同比按库中万亿元读数复算，可能受舍入和口径变更影响，非官方发布增速。")
    if endpoint == "shibor_lpr":
        result["notes"].append("2019年8月 LPR 形成机制改革，旧报价与新机制分列观察。")
    if endpoint == "fx_midrate":
        result["notes"].append("供应商 CNYUSD 原值为每100美元的人民币中间价；cny_per_usd 是每美元人民币元。")
    summary = {}
    for field, label in _metadata(endpoint)["fields"].items():
        if metric and metric != field:
            continue
        points = [(r[spec.key], amount(r, field)) for r in rows if r.get(field) is not None]
        if not points:
            continue
        stats = {"label": label, "valid": len(points), "last_period": points[-1][0], "last": float(points[-1][1])}
        if endpoint == "cn_gdp" or endpoint == "cn_m" and field.startswith("m1") and rows[0]["month"] < "202501" <= rows[-1]["month"]:
            summary[field] = stats
            continue
        if endpoint == "shibor_lpr" and rows[0]["date"] < "20190820" <= rows[-1]["date"]:
            summary[field] = stats
            continue
        if (len(points) == len(rows) or integrity["status"] == "observed_only") and integrity["status"] != "partial" and len(points) > 1:
            first, last = points[0], points[-1]
            low, high = min(points, key=lambda p: p[1]), max(points, key=lambda p: p[1])
            factor = 100 if field in rate_fields(endpoint) else 1
            unit = "基点" if factor == 100 else "百分点" if "（%）" in label else "同指标单位"
            stats.update(first_period=first[0], first=float(first[1]), delta=rounded((last[1]-first[1])*factor),
                         delta_unit=unit, min_period=low[0], min=float(low[1]), max_period=high[0], max=float(high[1]),
                         latest_percentile_pct=rounded(Decimal(100)*sum(x[1] <= last[1] for x in points)/len(points)))
        summary[field] = stats
    if endpoint == "nbs_gdp" and not metric:
        field = "single_quarter_yoy_pct"
        comparisons = []
        pairs = set()
        for n in range(1, 5):
            group = [r for r in rows if r["quarter"].endswith(str(n))]
            if len(group) < 2:
                continue
            for first, last in [*zip(group, group[1:]), (group[0], group[-1])]:
                pair = first["quarter"], last["quarter"]
                if pair in pairs:
                    continue
                pairs.add(pair)
                comparisons.append({"field": field, "start": pair[0], "end": pair[1],
                                    "start_value": first[field], "end_value": last[field],
                                    "delta_pp": rounded(amount(last, field)-amount(first, field))})
        result["macro"] = {"comparisons": comparisons, "single_quarter_count": len(rows),
                           "official": {k: rows[-1][k] for k in ("version", "published_at", "release_quarter",
                                                               "source_url", "source_sha256")}}
    if endpoint == "nbs_activity":
        result["notes"].append("工业增加值按可比价，其余按公布口径；外贸取国家统计局转列海关数据。1至2月合报不拆作单月。")
    result["field_statistics"] = summary
    if not metric and endpoint in ("cn_pmi", "cn_cpi", "cn_ppi", "cn_gdp"):
        cutoff = rows[0].get("official_gdp_cutoff", "1900-01-01T00:00:00+08:00")
        enrich_macro(endpoint, rows, result, complete=complete, official_cutoff=cutoff)
    return result


class MacroDatabaseStore(PgStoreMixin):
    SCHEMA_DDL = [
        """CREATE TABLE IF NOT EXISTS macro_economic_versions(
            endpoint TEXT NOT NULL, data_version TEXT NOT NULL, observations JSONB NOT NULL,
            stored_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(endpoint,data_version))""",
        """CREATE TABLE IF NOT EXISTS macro_economic_head(
            endpoint TEXT PRIMARY KEY, data_version TEXT, checked_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            status TEXT NOT NULL, FOREIGN KEY(endpoint,data_version)
                REFERENCES macro_economic_versions(endpoint,data_version))""",
        """CREATE TABLE IF NOT EXISTS macro_economic_sync_log(
            run_id TEXT PRIMARY KEY, actor TEXT NOT NULL, full_refresh BOOLEAN NOT NULL,
            started_at TIMESTAMPTZ NOT NULL, completed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            outcome JSONB NOT NULL)""",
    ]

    @staticmethod
    def _load(conn, endpoint, version=None):
        row = fetch_one(conn, """SELECT h.status,h.checked_at,v.data_version,v.observations,v.stored_at
            FROM macro_economic_head h LEFT JOIN macro_economic_versions v
            ON v.endpoint=h.endpoint AND v.data_version=COALESCE(:v,h.data_version)
            WHERE h.endpoint=:k""", {"v": version, "k": endpoint})
        if row and row["data_version"] and _identity(endpoint, row["observations"]) != row["data_version"]:
            raise ValueError("macro version verification failed")
        return row

    def sync(self, provider, *, actor, endpoints=None, full=False):
        selected = list(DATASETS) if endpoints is None else endpoints
        if (type(full) is not bool or not isinstance(actor, str) or not actor.strip() or len(actor) > 256
                or type(selected) is not list or not selected
                or any(type(k) is not str or k not in DATASETS for k in selected)
                or len(selected) != len(set(selected))):
            raise ValueError("invalid macro sync request")
        outcome = dict(datasets=[], run_id=uuid4().hex)
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        with transaction(self.engine) as conn:
            if not fetch_one(conn, "SELECT pg_try_advisory_xact_lock(hashtextextended('macro-sync.v1',0)) AS ok")["ok"]:
                raise MacroSyncBusy()
            for endpoint in selected:
                old = self._load(conn, endpoint)
                previous = (old or {}).get("observations") or []
                version = (old or {}).get("data_version")
                status, changed, count = "ready", 0, len(previous)
                try:
                    if endpoint == "nbs_gdp":
                        rows = [dict(r, period_end=period_end("quarter", r["quarter"]))
                                for r in official_gdp_releases() if datetime.fromisoformat(r["published_at"]) <= now]
                    elif endpoint in ("pbc_credit", "nbs_activity"):
                        rows = [dict(r, period_end=period_end("month", r["month"])) for r in releases(endpoint)
                                if r["published_at"][:10] <= now.date().isoformat()]
                    else:
                        rows = refresh(provider, endpoint, [] if full and endpoint != "cn_schedule" else previous, now.date())
                    if endpoint == "cn_gdp":
                        cutoff = official_gdp_cutoff()
                        rows = [dict(row, official_gdp_cutoff=cutoff) for row in rows]
                    if not rows:
                        status = "empty"
                    else:
                        _require_preserved(previous, rows)
                        _integrity(endpoint, _slice(endpoint, rows))
                        version = _identity(endpoint, rows)
                        count = len(rows)
                        prior = {_hash(r) for r in previous}
                        changed = sum(_hash(r) not in prior for r in rows)
                        execute(conn, """INSERT INTO macro_economic_versions(endpoint,data_version,observations)
                            VALUES (:k,:v,:rows) ON CONFLICT DO NOTHING""", {"k": endpoint, "v": version, "rows": rows})
                except dp.ProviderAuthorizationError:
                    status = "denied"
                except dp.ProviderRateLimited:
                    status = "rate_limited"
                except (ValueError, dp.ProviderProtocolError):
                    status = "invalid_response"
                except dp.ProviderError:
                    status = "unavailable"
                execute(conn, """INSERT INTO macro_economic_head(endpoint,data_version,status) VALUES (:k,:v,:status)
                    ON CONFLICT(endpoint) DO UPDATE SET status=EXCLUDED.status,data_version=EXCLUDED.data_version,
                    checked_at=EXCLUDED.checked_at""", {"k": endpoint, "v": version, "status": status})
                outcome["datasets"].append(dict(endpoint=endpoint, status=status, data_version=version,
                                                count=count, changed=changed))
            good = sum(item["status"] == "ready" for item in outcome["datasets"])
            outcome["status"] = "succeeded" if good == len(selected) else "partial" if good else "failed"
            execute(conn, """INSERT INTO macro_economic_sync_log(run_id,actor,full_refresh,started_at,outcome)
                VALUES (:id,:actor,:full,:started,:result)""",
                {"id": outcome["run_id"], "actor": actor, "full": full, "started": now, "result": outcome})
        return outcome

    @classmethod
    def catalog(cls, conn):
        # The cache is for discovery only. Every data read still verifies the
        # entire immutable snapshot, including when the caller pins a version.
        from copy import deepcopy
        heads = {r["endpoint"]:r for r in execute(conn, "SELECT * FROM macro_economic_head")}
        items = []
        for endpoint in DATASETS:
            head = heads.get(endpoint, {})
            version = head.get("data_version")
            cache = _catalog_summaries.get(endpoint)
            if cache is None or cache[0] != version:
                doc = cls._load(conn, endpoint, version) if version else {}
                rows = _slice(endpoint, doc.get("observations") or [])
                stats = _integrity(endpoint, rows)
                if rows:
                    derive(endpoint, rows[-14:])
                latest = rows[-1] if rows else {}
                summary = dict(count=len(rows), first=rows[0]["period_end"] if rows else None,
                               last=latest.get("period_end"),missing_count=stats["missing_count"],
                               latest={k:v for k,v in latest.items() if k not in ("events","quotes")})
                if version:
                    _catalog_summaries[endpoint] = (version,summary)
            else:
                summary = cache[1]
            items.append(dict(**_metadata(endpoint), **deepcopy(summary), data_version=version,
                              status=head.get("status","not_prepared"), checked_at=head.get("checked_at")))
        return items

    def overview(self):
        items = []
        with self._transaction() as conn:
            versions = dict((r["endpoint"], r["n"]) for r in execute(conn, """SELECT endpoint, count(*) AS n
                           FROM macro_economic_versions GROUP BY endpoint"""))
            history = {}
            for item in execute(conn, """SELECT endpoint,data_version,stored_at FROM (
                    SELECT endpoint,data_version,stored_at,row_number() OVER
                    (PARTITION BY endpoint ORDER BY stored_at DESC) AS seq FROM macro_economic_versions
                ) snapshots WHERE seq<=20 ORDER BY seq"""):
                history.setdefault(item["endpoint"], []).append(dict(data_version=item["data_version"], stored_at=item["stored_at"]))
            items = self.catalog(conn)
            for item in items:
                item.update(versions=history.get(item["endpoint"], []), version_count=versions.get(item["endpoint"],0))
        return {"datasets": items, "source": "Tushare / 国家统计局 / 中国人民银行"}

    def read(self, endpoint, *, start=None, end=None, data_version=None, offset=0, limit=40, as_of_date=None, metric=None, include_baseline=False):
        if type(limit) is not int or not 1 <= limit <= 40:
            raise ValueError("invalid macro page size")
        return self._read(endpoint, start, end, data_version, offset, limit, as_of_date, metric, include_baseline)

    def comparison_input(self, endpoint, *, start, end, data_version, as_of_date=None, metric=None):
        from .series_comparison import _MEASURES
        if (endpoint not in DATASETS or quality_tier(endpoint) == "auxiliary"
                or (not metric and endpoint not in _MEASURES)
                or not data_version or not start or not end):
            raise ValueError("exact version and bounded statistical series required")
        return self._read(endpoint, start, end, data_version, 0, None, as_of_date, metric, False)

    def _read(self, endpoint, start, end, data_version, offset, limit, as_of_date, metric, include_baseline):
        if (not isinstance(endpoint, str) or endpoint not in DATASETS or type(offset) is not int or offset < 0
                or offset and not data_version
                or data_version is not None and (not isinstance(data_version, str)
                                                 or not re.fullmatch("[0-9a-f]{64}", data_version))):
            raise ValueError("invalid macro query")
        if metric is not None and (not isinstance(metric, str) or metric not in _metadata(endpoint)["fields"]):
            raise ValueError("unknown registered metric")
        if type(include_baseline) is not bool or (include_baseline and (endpoint != "sf_month" or not start
                or not end or metric not in (None, "stock_yoy_pct", "monthly_increment_yoy_delta_100m"))):
            raise ValueError("unsupported calculation baseline")
        if start is not None:
            day_key(start)
        if end is not None:
            day_key(end)
        if start and end and start > end:
            raise ValueError("inverted macro request")
        if as_of_date is not None and (DATASETS[endpoint].source == "Tushare"
                or day_key(as_of_date) > datetime.now(ZoneInfo("Asia/Shanghai")).date()):
            raise ValueError("official release dates only")
        with self._transaction() as conn:
            doc = self._load(conn, endpoint, data_version)
        meta = _metadata(endpoint)
        if not doc or not doc.get("data_version"):
            return {**meta, "state": "version_changed" if data_version else "not_prepared", "data_version": None}
        rows = [r for r in doc["observations"]
                if (not start or r["period_end"] >= start) and (not end or r["period_end"] <= end)]
        rows = _slice(endpoint, rows, as_of_date)
        if offset and offset >= len(rows):
            raise ValueError("macro offset outside available observations")
        limit = len(rows) if limit is None else limit
        prior = []
        if include_baseline:
            needed = {str(int(r["month"][:4])-1)+r["month"][4:] for r in rows}
            prior = [r for r in doc["observations"] if r["month"] in needed and r["period_end"] < start]
        derive(endpoint, prior + rows)
        integrity = _integrity(endpoint, rows, start, end)
        analysis = _analysis(endpoint, rows, integrity, metric) if rows else None
        page = [{k:v for k,v in r.items() if k != "quotes"} for r in rows[offset:offset+limit]]
        if include_baseline:
            meta["include_baseline"] = True
            if analysis:
                analysis["notes"].append("已采用同版本上年同月作为计算基期，未输出窗口外观测。")
        if metric:
            label = meta["fields"][metric]
            meta.update(metric=metric, fields={metric: label})
            integrity["valid_counts"] = {metric: integrity["valid_counts"][metric]}
            keep = {metric, DATASETS[endpoint].key, "period_end", "ann_date", "published_at",
                    "version", "source_url", "source_sha256", "release_quarter"}
            page = [{k:v for k,v in r.items() if k in keep} for r in page]
            if analysis:
                analysis["selected_metric"] = dict(metric=metric, label=label, unit=metric_unit(endpoint, metric),
                    points=[dict(period_end=r["period_end"],value=r.get(metric)) for r in page],
                    truncated=len(rows)>len(page))
        return {**meta, "state": "ready" if rows else "empty", "data_version": doc["data_version"],
                "checked_at": doc["stored_at"], "refresh_status": doc["status"], "offset": offset,
                "as_of_date": as_of_date, "total_rows": len(rows), "rows": page,
                "next_offset": offset+limit if offset+limit < len(rows) else None, "integrity": integrity,
                "point_in_time_verified": bool(rows) and DATASETS[endpoint].source != "Tushare",
                "analysis": analysis}
