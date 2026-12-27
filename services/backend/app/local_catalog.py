"""Read-only discovery of shared, locally verified market catalogs."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import re

from .db import execute, fetch_one
from .fund_catalog import BASIC_FIELDS, CATEGORIES, CATEGORY_LABELS, MANAGER_FIELDS
from .index_catalog import INDEX_CATALOG_CONTRACT, SUPPORTED_INDEXES
from .market_evidence import MACRO_EVIDENCE_SHA256, MACRO_RELEASES
from .market_readiness import _hash, _source_provenance, _verified_calendar_document, _verified_index_daily_document


_SCHEMA = "local-catalog.v1"
_SEARCH_FIELDS = ("q", "name_contains")
_FACETS = ("market", "status", "category", "exchange")
_VERSION = re.compile(r"[0-9a-f]{64}")
_FUND_CODE = re.compile(r"[0-9]{6,7}\.(?:SH|SZ|OF)", re.IGNORECASE)
_MAX_OFFSET = 2**31 - 1
_MACRO_NAMES = {
    "gdp_annual": ("国内生产总值（年度 GDP）", "cn_gdp"),
    "gdp_quarter": ("国内生产总值（季度 GDP）", "cn_gdp"),
    "manufacturing_pmi": ("制造业采购经理指数（PMI）", "cn_pmi"),
    "cpi": ("居民消费价格指数（CPI）", "cn_cpi"),
    "ppi": ("工业生产者出厂价格指数（PPI）", "cn_ppi"),
}


class LocalCatalogVersionError(ValueError):
    """The same catalog query has a different current inventory."""


def _item(code, name, market, status, category, exchange=None, **details):
    categories = [category] if isinstance(category, str) else category
    return dict(code=code, name=name, market=market, status=status, category=categories,
                exchange=exchange, **details)


def _source(source, endpoint, source_version=None, observed_at=None):
    return dict(source=source, endpoint=endpoint, source_version=source_version, observed_at=observed_at)


def _public_tallies(value, keys):
    if not isinstance(value, dict):
        return {}
    return {key: count for key, count in value.items() if key in keys and type(count) is int and count >= 0}


def _fund_item(row):
    payload = row["payload"]
    categories = [label for label in CATEGORIES if label in (payload.get("categories") or [])]
    details = {key: payload.get(key) for key in BASIC_FIELDS if key not in {"name", "market", "status"}}
    warnings = ("listed_status_with_delist_date", "historical_provider_code")
    return _item(row["code"], row["name"], row["market"], row["status"], categories,
                 row["code"].rsplit(".", 1)[-1], **details, categories=categories,
                 missing_fields=[key for key in BASIC_FIELDS if details.get(key, row.get(key)) is None],
                 lifecycle_warnings=[key for key in warnings if key in (payload.get("lifecycle_warnings") or [])])


def _funds(connection, q):
    version = fetch_one(connection, """SELECT version_id,published_at,coverage
        FROM fund_catalog_versions ORDER BY sequence DESC LIMIT 1""")
    provenance = _source("tushare", "fund_basic", _hash(version["version_id"]) if version else None,
                         version["published_at"] if version else None)
    coverage = {}
    if not version:
        return [], provenance, coverage, "published_fund_directory"
    rows = execute(connection, """SELECT code,name,market,status,share_group,payload
        FROM fund_catalog_current ORDER BY code""")
    items = [_fund_item(row) for row in rows]
    evidence = version["coverage"]
    coverage = {
        "shards": [{key: item[key] for key in ("market", "status", "row_count", "page_count")}
                   for item in evidence.get("shards", [])],
        "missing_fields": _public_tallies(evidence.get("missing_fields"), BASIC_FIELDS),
        "lifecycle_warnings": _public_tallies(evidence.get("lifecycle_warnings"),
                                             ("listed_status_with_delist_date", "historical_provider_code")),
    }
    if _FUND_CODE.fullmatch(q):
        exact = next(((item, row) for item, row in zip(items, rows, strict=True) if item["code"].casefold() == q), None)
        if exact:
            _add_fund_detail(connection, *exact, rows)
    return items, provenance, coverage, "published_fund_directory"


def _add_fund_detail(connection, item, row, inventory):
    group = row["share_group"]
    classes = [{key: other[key] for key in ("code", "name", "market", "status")}
               for other in inventory if group and other["share_group"] == group and other["code"] != row["code"]]
    manager = fetch_one(connection, """SELECT retrieved_at,items FROM fund_catalog_managers
        WHERE code=:code""", {"code": row["code"]})
    managers = [{key: record.get(key) for key in (*MANAGER_FIELDS, "date_conflict")}
                for record in manager["items"][:50] if record.get("ts_code") == row["code"]] if manager else []
    item.update(
        share_classes=classes[:50],
        share_class_coverage=("name_match_truncated" if len(classes) > 50 else "name_match_only"
                              if classes else "unverified"),
        managers=managers,
        manager_coverage=("not_observed" if not manager else "truncated" if len(manager["items"]) > 50
                          else "observed" if managers else "observed_empty"),
        manager_observed_at=manager["retrieved_at"] if manager else None,
    )


def _stocks(connection, q):
    snapshot = fetch_one(connection, """SELECT snapshot_id,retrieved_at,statuses_json,quarantined_count
        FROM security_master_snapshots WHERE provider='tushare' AND endpoint='stock_basic'
        ORDER BY retrieved_at DESC,created_at DESC,snapshot_id DESC LIMIT 1""")
    provenance = _source("tushare", "stock_basic", _hash(snapshot["snapshot_id"]) if snapshot else None,
                         snapshot["retrieved_at"] if snapshot else None)
    coverage = dict(quarantined=0, requested_statuses=[])
    if not snapshot:
        return [], provenance, coverage, "latest_stock_master_snapshot"
    coverage.update(quarantined=snapshot["quarantined_count"], requested_statuses=snapshot["statuses_json"])
    rows = execute(connection, """SELECT symbol,local_symbol,name,area,industry,market,exchange,
            list_status,list_date,delist_date,is_hs,asset_type
        FROM security_master_snapshot_members WHERE snapshot_id=:id
        ORDER BY symbol""", {"id": snapshot["snapshot_id"]})
    items = [_item(row["symbol"], row.pop("name"), row.pop("market") or row["exchange"], row["list_status"],
                   row["industry"] or [], row.pop("exchange"), **row) for row in rows]
    return items, provenance, coverage, "latest_stock_master_snapshot"


def _indices(connection, q):
    items = [_item(row["index_symbol"], row["name"], "CN", "registered", row["family"],
                   row["index_symbol"].rsplit(".", 1)[-1], index_symbol=row["index_symbol"], family=row["family"])
             for row in SUPPORTED_INDEXES]
    return items, _source("byq_registry", INDEX_CATALOG_CONTRACT, _hash(SUPPORTED_INDEXES)), {}, "registered_indices"


def _industries(connection, q):
    snapshot = fetch_one(connection, """SELECT s.data_version,s.trade_date,s.snapshot_json
        FROM market_sw2021_level1_sessions s JOIN market_trading_sessions c USING (trade_date)
        WHERE c.is_open AND s.snapshot_json->'calendar'->>'content_sha256'=c.content_sha256
        ORDER BY s.trade_date DESC,s.imported_at DESC,s.data_version DESC LIMIT 1""")
    provenance = _source("tushare", "index_classify")
    if not snapshot:
        return [], provenance, {}, "verified_sw2021_level1"
    document = snapshot["snapshot_json"]
    calendar = _verified_calendar_document(document["calendar"])
    if (_hash(document) != snapshot["data_version"] or document["trade_date"] != snapshot["trade_date"]
            or not calendar or calendar["trade_date"] != snapshot["trade_date"] or not calendar["is_open"]):
        raise ValueError("industry catalog snapshot could not be verified")
    proof = _source_provenance(document["source"]["catalogue"], endpoint="index_classify")
    _source_provenance(document["source"]["daily"], endpoint="sw_daily")
    items = [_item(row["index_code"], row["industry_name"], "CN", "observed", "SW2021_L1", "SI",
                   index_code=row["index_code"]) for row in document["industries"]]
    provenance.update(source_version=snapshot["data_version"], observed_at=proof["retrieved_at"])
    return items, provenance, {}, "verified_sw2021_level1"


def _macro_items():
    now = datetime.now(timezone.utc)
    groups = {}
    for row in MACRO_RELEASES:
        if datetime.fromisoformat(row["published_at"]) <= now:
            groups.setdefault(row["series"], []).append(row)
    items = []
    for code, rows in sorted(groups.items()):
        name, endpoint = _MACRO_NAMES[code]
        dates = [row["published_at"][:10].replace("-", "") for row in rows]
        items.append(_item(code, name, "CN", "observed", "macro", endpoint=endpoint,
                           periods=sorted({row["period"] for row in rows}),
                           start_date=min(dates), end_date=max(dates), row_count=len(rows)))
    return items


def _macro(connection, q):
    from .macro_database import MacroDatabaseStore

    samples = _macro_items()
    if not fetch_one(connection, "SELECT to_regclass('macro_economic_head') AS name")["name"]:
        return samples, _source("embedded_official", "nbs_releases", MACRO_EVIDENCE_SHA256), {}, "official_release_samples"
    versions = {}
    synced = []
    for doc in MacroDatabaseStore.catalog(connection):
        if not doc["data_version"] or not doc["count"]:
            continue
        key, symbol = doc["endpoint"], doc["symbol"]
        versions[key] = doc["data_version"]
        synced.append(_item("local_" + symbol, doc["name"] + " · " + doc["source"],
                            "US" if key.startswith("us_") else "HK" if key == "hibor" else "CN",
                            doc["status"], "macro", endpoint="macro_local", symbol=symbol,
                            fields=doc["fields"], quality_tier=doc["quality_tier"],
                            start_date=doc["first"], end_date=doc["last"], row_count=doc["count"]))
    if not synced:
        return samples, _source("embedded_official", "nbs_releases", MACRO_EVIDENCE_SHA256), {}, "official_release_samples"
    return (synced + samples, _source("byq_shared_data_plane", "macro_local",
                                      _hash([MACRO_EVIDENCE_SHA256, versions])), {},
            "synced_observation_bounds_and_official_release_samples")


def _history(connection, q):
    # These tables contain canonical Data Plane observations. Request-cache tables
    # include another workspace's selected symbols and date windows and are excluded.
    index_codes = [row["index_symbol"] for row in SUPPORTED_INDEXES]
    rows = execute(connection, """WITH latest_stock_master AS (
            SELECT snapshot_id FROM security_master_snapshots WHERE provider='tushare' AND endpoint='stock_basic'
            ORDER BY retrieved_at DESC,created_at DESC,snapshot_id DESC LIMIT 1
        )
        SELECT observed.symbol AS code,member.name,'daily' AS endpoint,'stock' AS category,
            observed.date_min AS start_date,observed.date_max AS end_date,observed.row_count
        FROM market_daily_group_symbol_coverage observed
        LEFT JOIN security_master_snapshot_members member ON member.symbol=observed.symbol
            AND member.snapshot_id=(SELECT snapshot_id FROM latest_stock_master)
        WHERE observed.data_source='tushare' AND observed.asset_type='stock'
            AND observed.symbol ~ '^[0-9]{6}[.](SH|SZ|BJ)$' AND observed.row_count>0
        UNION ALL
        SELECT index_symbol,NULL,'index_daily','index',min(trade_date),max(trade_date),count(*)
        FROM market_index_daily WHERE data_source='tushare'
            AND jsonb_exists(CAST(:indices AS jsonb),index_symbol) GROUP BY index_symbol
        UNION ALL
        SELECT index_symbol,NULL,'index_dailybasic','index',min(trade_date),max(trade_date),count(*)
        FROM market_index_daily_basic WHERE data_source='tushare'
            AND jsonb_exists(CAST(:indices AS jsonb),index_symbol) GROUP BY index_symbol
        ORDER BY endpoint,code""", {"indices": index_codes})
    names = {row["index_symbol"]: row["name"] for row in SUPPORTED_INDEXES}
    items = [_item(row["code"], row["name"] or names.get(row["code"], row["code"]), "CN", "observed", row["category"],
                   row["code"].rsplit(".", 1)[-1], **{key: row[key] for key in (
                       "endpoint", "start_date", "end_date", "row_count")}) for row in rows]
    items.extend(_macro(connection, q)[0])
    return items, _source("byq_shared_data_plane", "shared_history"), {}, "observed_bounds_not_contiguous"


_LOADERS = {
    "funds": _funds, "stocks": _stocks, "indices": _indices, "industries": _industries,
    "macro": _macro, "history": _history,
}


def _parse(catalog):
    if not isinstance(catalog, dict) or set(catalog) - {"dataset", *_SEARCH_FIELDS, *_FACETS, "eligible_on", "limit", "offset", "version"}:
        raise ValueError("invalid catalog fields")
    dataset = catalog.get("dataset")
    if not isinstance(dataset, str) or dataset not in _LOADERS:
        raise ValueError("invalid catalog dataset")
    scope = {"dataset": dataset}
    for key in (*_SEARCH_FIELDS, *_FACETS):
        value = catalog.get(key, "")
        if (type(value) is not str or len(value) > (128 if key in _SEARCH_FIELDS else 64)
                or any(ord(char) < 32 or ord(char) == 127 for char in value)
                or (key in catalog and not value.strip())):
            raise ValueError("invalid catalog search or filter")
        scope[key] = value.strip().casefold()
    if dataset == "funds":
        scope["category"] = CATEGORY_LABELS.get(scope["category"], scope["category"]).casefold()
        scope["market"] = {"场内": "e", "场外": "o"}.get(scope["market"], scope["market"])
        fund_status = {"存续": "l", "发行中": "i", "已到期": "d", "到期": "d",
                       "到期或终止": "d", "已终止": "d", "终止": "d"}
        scope["status"] = fund_status.get(scope["status"], scope["status"])
    elif dataset == "stocks":
        scope["status"] = {"上市": "l", "暂停上市": "p", "退市": "d"}.get(scope["status"], scope["status"])
    if "eligible_on" in catalog:
        day = catalog["eligible_on"]
        if (dataset not in {"stocks", "funds", "indices"} or scope["status"]
                or not isinstance(day, str) or not re.fullmatch(r"[0-9]{8}", day)
                or datetime.strptime(day, "%Y%m%d").date() >= datetime.now(timezone(timedelta(hours=8))).date()):
            raise ValueError("require a past lifecycle date without a present status")
        scope["eligible_on"] = day
    offset, limit, version = catalog.get("offset", 0), catalog.get("limit", 20), catalog.get("version")
    if type(offset) is not int or not 0 <= offset <= _MAX_OFFSET or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid catalog pagination")
    if ("version" in catalog and (type(version) is not str or not _VERSION.fullmatch(version))) or (offset and not version):
        raise ValueError("catalog pagination requires a valid version")
    return scope, offset, limit, version


def validate_catalog(catalog: dict) -> None:
    """Validate the closed request before admitting a read-only tool call."""
    _parse(catalog)


def _values(item, facet):
    return item[facet] if facet == "category" else [item[facet]] if item[facet] is not None else []


def _matches(item, scope):
    if scope["name_contains"] not in item["name"].casefold():
        return False
    q = scope["q"]
    fields = ("code", "name", "management", "fund_type", "invest_type", "industry", "local_symbol", "endpoint")
    if q and not any(q in (item.get(field) or "").casefold() for field in fields):
        metrics = item.get("fields", {}) if item.get("endpoint") == "macro_local" else {}
        if not any(q in label.casefold() for label in (*item["category"], *metrics, *metrics.values())):
            return False
    return all(not scope[facet] or any(scope[facet] == label.casefold() for label in _values(item, facet))
               for facet in _FACETS)


def _eligibility(item, dataset, day):
    """Reconstruct lifecycle bounds only. Neither availability nor tradability follows."""
    def date(key):
        value = item.get(key)
        if not value:
            return None
        return datetime.fromisoformat(value).strftime("%Y%m%d")

    fund = dataset == "funds"
    if fund and item["status"] == "I":
        return "unissued"
    start = date("found_date" if fund and item["market"] == "O" else "list_date")
    if not start:
        return "start_unknown"
    if fund:
        found = date("found_date")
        if not found:
            return "start_unknown"
        if "historical_provider_code" in (item.get("lifecycle_warnings") or []):
            return "historical_provider_code"
        if (start < found or item.get("lifecycle_warnings")
                or (item["status"] == "L" and date("delist_date"))):
            return "date_conflict"
    ends = [value for value in (date("delist_date"), date("due_date") if fund else None) if value]
    if ends and min(ends) <= start:
        return "date_conflict"
    if start > day:
        return "not_started"
    if item["status"] == "D" and not ends:
        return "end_unknown"
    if ends and min(ends) <= day:
        return "ended"
    return None


def _dated_candidates(connection, matches, scope):
    day, dataset = scope["eligible_on"], scope["dataset"]
    observed = {}
    if dataset == "indices":
        calendar = fetch_one(connection, "SELECT * FROM market_trading_sessions WHERE trade_date=:day", {"day": day})
        if calendar and _verified_calendar_document(calendar) and calendar["is_open"]:
            for row in execute(connection, "SELECT * FROM market_index_daily WHERE trade_date=:day", {"day": day}):
                if _verified_index_daily_document(row):
                    observed[row["index_symbol"]] = row["content_sha256"]
    excluded = Counter()
    eligible = []
    for item in matches:
        if dataset == "indices":
            reason = None if item["code"] in observed else "no_observation"
        else:
            try:
                reason = _eligibility(item, dataset, day)
            except (ValueError, TypeError):
                reason = "date_conflict"
        if reason:
            excluded[reason] += 1
            continue
        # Today's sibling classes and managers cannot be projected into a past screen.
        eligible.append({k: v for k, v in item.items() if k not in {
            "managers", "manager_coverage", "manager_observed_at", "share_classes", "share_class_coverage"}})
    return eligible, dict(eligible_on=day, matched_before=len(matches), excluded=dict(excluded),
                          basis="verified_index_bar" if dataset == "indices" else "current_directory_dates",
                          historical_inventory_verified=False,
                          observation_digest=_hash(observed) if dataset == "indices" else None)


def query_catalog(connection, catalog: dict) -> dict:
    """Read a page in the caller's repeatable-read transaction without fetching providers."""
    scope, offset, limit, expected_version = _parse(catalog)
    dataset = scope["dataset"]
    inventory, provenance, evidence, coverage_scope = _LOADERS[dataset](connection, scope["q"])
    matches = [item for item in inventory if _matches(item, scope)]
    if "eligible_on" in scope:
        matches, lifecycle = _dated_candidates(connection, matches, scope)
        evidence = {**evidence, "lifecycle": lifecycle}
    total = len(matches)
    coverage = dict(status="observed" if inventory else "no_rows_observed",
                    scope=coverage_scope, inventory_total=len(inventory), **evidence)
    counts = {facet: dict(Counter(label for item in matches for label in _values(item, facet))) for facet in _FACETS}
    version = _hash([_SCHEMA, scope, provenance, coverage, inventory])
    if expected_version is not None and version != expected_version:
        raise LocalCatalogVersionError("catalog version changed; retry from the first page")
    return dict(schema_version=_SCHEMA, dataset=dataset, version=version, total=total, offset=offset,
                limit=limit, next_offset=offset + limit if offset + limit < total else None,
                items=matches[offset:offset + limit], counts=counts, provenance=provenance, coverage=coverage)
