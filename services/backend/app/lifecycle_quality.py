"""Read-only lifecycle diagnostics over published, shared market evidence."""

from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from .db import execute, fetch_one
from .index_catalog import INDEX_NAMES
from .industry_breadth import membership_checks
from .market_readiness import MarketReadinessStore, _hash


class QualityVersionChanged(Exception):
    pass


def _date(day):
    return str(day).replace("-", "") if day else None


def _row(code, name, group, dates, problems):
    if not problems:
        return None
    return {"code": code, "name": name, "group": group,
            "dates": {k: _date(v) for k, v in dates.items() if v},
            "severity": "conflict" if "conflict" in problems.values() else "review",
            "reasons": sorted(problems)}


def _listing(row, day, fund=False):
    problems = {}
    listed, delisted = (_date(row.get(key)) for key in ("list_date", "delist_date"))
    dates = {"list_date": listed, "delist_date": delisted}
    status = row["status"]
    if fund:
        if "historical_provider_code" in (row.get("lifecycle_warnings") or []):
            problems["historical_provider_code"] = "review"
        found, due = (_date(row.get(key)) for key in ("found_date", "due_date"))
        dates.update(found_date=found, due_date=due)
        if not found and status != "I":
            problems["missing_found"] = "review"
        if found and due and due <= found:
            problems["invalid_term"] = "conflict"
        if found and listed and listed < found:
            problems["listed_before_found"] = "review"
        if status == "L" and found and found > day:
            problems["future_found"] = "conflict"
        if status == "D" and not due and not delisted:
            problems["missing_end"] = "review"
        if status == "L" and due and due < day:
            problems["past_due"] = "review"
    if (not fund or row["market"] == "E") and not listed and status != "I":
        problems["missing_listing"] = "review"
    if listed and delisted and delisted <= listed:
        problems["invalid_listing"] = "conflict"
    if status == "L" and listed and day < listed:
        problems["future_listing"] = "review"
    if status == "L" and delisted and day >= delisted:
        problems["past_delisting"] = "conflict"
    if not fund and status == "D" and not delisted:
        problems["missing_end"] = "review"
    if row.get("quarantined"):
        problems["quarantined"] = "review"
    return _row(row["code"], row["name"], status, dates, problems)


def _stocks(conn):
    version = fetch_one(conn, """SELECT snapshot_id,retrieved_at FROM security_master_snapshots
        WHERE provider='tushare' AND endpoint='stock_basic'
        ORDER BY retrieved_at DESC,created_at DESC,snapshot_id DESC LIMIT 1""")
    if not version:
        return None, []
    rows = execute(conn, """SELECT symbol AS code,name,list_status AS status,list_date,delist_date,false AS quarantined
        FROM security_master_snapshot_members WHERE snapshot_id=:id
        UNION ALL SELECT provider_symbol,name,list_status,list_date,delist_date,true
        FROM security_master_snapshot_quarantine WHERE snapshot_id=:id ORDER BY code""", {"id": version["snapshot_id"]})
    return version, rows


def _indices(conn):
    stock, stocks = _stocks(conn)
    master = {r["code"]: r for r in stocks if not r["quarantined"]}
    snapshots = execute(conn, """SELECT DISTINCT ON(index_symbol) *
        FROM market_index_weight_snapshots WHERE status='verified'
        ORDER BY index_symbol,snapshot_date DESC""")
    evidence, issues, dates = [], [], []
    total = 0
    for snap in snapshots:
        code, day = snap["index_symbol"], snap["snapshot_date"]
        if code not in INDEX_NAMES:
            continue
        weights = execute(conn, """SELECT constituent_symbol,weight,data_source,provenance_json
            FROM market_index_weights WHERE index_symbol=:code AND snapshot_date=:day
            ORDER BY constituent_symbol""", {"code": code, "day": day})
        verified = MarketReadinessStore._verified_index_snapshot(code, day, weights, snap["provenance_json"])
        if (any(verified[k] != snap[k] for k in ("member_count", "content_sha256", "weight_sum"))
                or any(w["data_source"] != "tushare" or w["provenance_json"] != snap["provenance_json"] for w in weights)):
            raise ValueError("index evidence changed")
        total += len(weights)
        evidence.append((code, day, snap["content_sha256"]))
        dates.append(day)
        for w in weights:
            symbol = w["constituent_symbol"]
            member = master.get(symbol, {})
            listed, delisted = member.get("list_date"), member.get("delist_date")
            flags = {}
            if not listed:
                flags["lifecycle_unverified"] = "review"
            elif day < listed or (delisted and day >= delisted):
                flags["outside_snapshot"] = "conflict"
            issues.append(_row(symbol, member.get("name"), INDEX_NAMES[code],
                               dict(snapshot_date=day, list_date=listed, delist_date=delisted), flags))
    version = _hash([stock["snapshot_id"] if stock else None, evidence]) if evidence else None
    return version, sorted(set(dates)), total, issues


def _industry(conn):
    snap = fetch_one(conn, """SELECT data_version,snapshot_json FROM market_sw2021_breadth_snapshots
        ORDER BY imported_at DESC,data_version DESC LIMIT 1""")
    if not snap:
        return None, [], 0, []
    data = snap["snapshot_json"]
    if _hash(data) != snap["data_version"]:
        raise ValueError("industry evidence changed")
    base, end = data["session_dates"][0], data["session_dates"][-1]
    life = data["security_lifecycle"]
    names = data.get("security_names", {})
    industries = {row["index_code"]: row["industry_name"] for row in data["industries"]}
    members = data["membership"]
    checks = membership_checks(members, life, base, end)
    total, issues = 0, []
    for code, rows in sorted(members.items()):
        for row in rows:
            symbol = row["ts_code"]
            entered, removed = row["in_date"], row["out_date"]
            if entered > end or (removed and removed <= base):
                continue
            total += 1
            listed, delisted = life.get(symbol, (None, None))
            flags = {key: "review" for key in checks[code].get(symbol, ()) if key in ("interval_gap", "overlap")}
            if not listed:
                flags["lifecycle_unverified"] = "review"
            else:
                if entered < listed:
                    flags["entered_before_listing"] = "review"
                if delisted and delisted <= end and (not removed or removed > delisted):
                    flags["active_after_delisting"] = "review"
                if max(entered, listed) >= min(removed or "99999999", delisted or "99999999"):
                    flags["empty_effective_interval"] = "conflict"
            issues.append(_row(symbol, names.get(symbol), industries[code],
                               dict(in_date=entered, out_date=removed, list_date=listed, delist_date=delisted), flags))
    return snap["data_version"], [base, end], total, issues


def report(conn, dataset, q="", severity="", offset=0, version=None):
    execute(conn, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    if dataset == "industries":
        source = "index_member_all · stock_basic"
        key, dates, total, issues = _industry(conn)
    elif dataset == "indices":
        source = "index_weight · stock_basic"
        key, dates, total, issues = _indices(conn)
    else:
        if dataset == "stocks":
            source = "stock_basic"
            evidence, rows = _stocks(conn)
        else:
            source = "fund_basic"
            evidence = fetch_one(conn, """SELECT version_id AS snapshot_id,published_at AS retrieved_at
                FROM fund_catalog_versions ORDER BY sequence DESC LIMIT 1""")
            rows = execute(conn, """SELECT code,name,market,status,payload->>'found_date' AS found_date,
                payload->>'due_date' AS due_date,payload->>'list_date' AS list_date, payload->'lifecycle_warnings' AS lifecycle_warnings,
                payload->>'delist_date' AS delist_date FROM fund_catalog_current
                WHERE market=:market ORDER BY code""", {"market": "E" if dataset == "listed" else "O"}) if evidence else []
        key = _hash(evidence["snapshot_id"]) if evidence else None
        dates = []
        if evidence:
            observed = datetime.fromisoformat(str(evidence["retrieved_at"]).replace("Z", "+00:00"))
            dates.append(observed.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d"))
        total = len(rows)
        issues = [_listing(row, dates[0], dataset != "stocks") for row in rows]
    q = q.strip().casefold()
    digest = _hash([dataset, key, q, severity]) if key else None
    if (version and version != digest) or (offset and not version):
        raise QualityVersionChanged
    problems = [item for item in issues if item]
    counts = Counter(item["severity"] for item in problems)
    rows = [r for r in problems if (not severity or r["severity"] == severity)
            and any(q in (r[field] or "").casefold() for field in ("code", "name", "group"))]
    return dict(source=source, source_version=key, version=digest, dates=dates, total=total, conflicts=counts["conflict"],
                reviews=counts["review"], matches=len(rows), offset=offset, items=rows[offset:offset + 25])
