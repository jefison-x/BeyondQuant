"""Shared market metadata. No task IDs, caller identities, error text or credentials leave this projection."""

from .db import execute, fetch_one


_ERRORS = frozenset(("credentials_missing", "authorization_failed", "rate_limited", "provider_protocol_error",
                     "provider_unavailable", "sync_failed", "security_master_sync_failed"))
_STATUSES = frozenset(("queued", "running", "completed", "failed", "partial", "retrying", "retry_wait",
                       "cancelled", "waiting", "blocked"))


def _recent_syncs(connection):
    # These are the shared system feeds. Never project user-scoped research/repair requests.
    jobs = execute(connection, """SELECT * FROM (
        (SELECT 'stock_basic' AS kind,status,updated_at,records_received AS received,records_imported AS imported,
            records_quarantined AS quarantined,error_code FROM security_master_sync_jobs
            WHERE provider='tushare' ORDER BY updated_at DESC,job_id DESC LIMIT 3)
        UNION ALL
        (SELECT 'daily',status,updated_at,rows_received,rows_inserted,0,error_code FROM data_sync_jobs
            WHERE provider='tushare' ORDER BY updated_at DESC,job_id DESC LIMIT 3)
        UNION ALL
        (SELECT 'fund_basic',r.status,coalesce(r.completed_at,r.started_at,r.requested_at) AS updated_at,
            coalesce(v.row_count,0),
            CASE WHEN r.run_id=v.version_id THEN (v.changes->>'added')::int +
                (v.changes->>'updated')::int + (v.changes->>'status_changed')::int ELSE 0 END,
            0,r.error FROM fund_catalog_runs r LEFT JOIN fund_catalog_versions v USING(version_id)
            ORDER BY updated_at DESC,r.run_id DESC LIMIT 3)
        UNION ALL
        (SELECT 'market_session',status,updated_at,rows_received,rows_inserted,0,error_code FROM market_session_sync_jobs
            ORDER BY updated_at DESC,job_id DESC LIMIT 3)
    ) AS feeds ORDER BY updated_at DESC,kind""")
    for job in jobs:
        if job["status"] not in _STATUSES:
            job["status"] = "unknown"
        if job["error_code"] is not None and job["error_code"] not in _ERRORS:
            job["error_code"] = "other"
    return jobs


def _stock_catalog(connection):
    # Use the same latest snapshot + member relation as the data center. The denormalized symbol
    # lookup may retain securities which disappeared from a later snapshot.
    snapshot = fetch_one(connection, """WITH latest AS (
        SELECT snapshot_id,retrieved_at,quarantined_count FROM security_master_snapshots
        WHERE provider='tushare' AND endpoint='stock_basic'
        ORDER BY retrieved_at DESC,created_at DESC,snapshot_id DESC LIMIT 1
    ) SELECT count(m.symbol) AS total,
             count(*) FILTER (WHERE m.list_status='L') AS listed,
             count(*) FILTER (WHERE m.list_status='P') AS paused,
             count(*) FILTER (WHERE m.list_status='D') AS delisted,
             coalesce(max(s.quarantined_count),0) AS quarantined,
             max(s.retrieved_at) AS last_sync_at
      FROM latest s LEFT JOIN security_master_snapshot_members m USING(snapshot_id)""")
    completed = fetch_one(connection, """SELECT j.completed_at AS checked_at,j.records_received AS row_count
        FROM security_master_sync_jobs j JOIN security_master_snapshots s USING(snapshot_id)
        WHERE j.provider='tushare' AND s.provider='tushare' AND s.endpoint='stock_basic'
          AND j.status='completed' AND j.completed_at IS NOT NULL
        ORDER BY j.completed_at DESC,j.job_id DESC LIMIT 1""")
    if completed and (not snapshot["last_sync_at"] or completed["checked_at"] > snapshot["last_sync_at"]):
        snapshot["last_sync_at"] = completed["checked_at"]
    return snapshot, completed


def market_assets(connection, *, checked_at, credential, endpoints):
    master, completed = _stock_catalog(connection)
    funds = fetch_one(connection, """SELECT count(*) AS total,
        count(*) FILTER (WHERE market='E' AND status='L') AS listed,
        count(*) FILTER (WHERE market='O' AND status='L') AS otc,
        count(*) FILTER (WHERE market='E' AND status='L' AND jsonb_exists(payload->'categories','ETF')) AS etf,
        count(*) FILTER (WHERE market='E' AND status='L' AND jsonb_exists(payload->'categories','LOF')) AS lof,
        count(*) FILTER (WHERE status='I') AS issuing, count(*) FILTER (WHERE status='D') AS delisted,
        (SELECT max(completed_at) FROM fund_catalog_runs WHERE status='completed') AS last_sync_at
        FROM fund_catalog_current""")
    recent = _recent_syncs(connection)
    current = {}
    for item in execute(connection, """SELECT DISTINCT ON (endpoint)
            endpoint,status,source,checked_at,row_count,credential_id,credential_version
        FROM provider_access_observations WHERE checked_at<=now()
        ORDER BY endpoint,checked_at DESC,observation_id DESC"""):
        identifier = item.pop("credential_id")
        version = item.pop("credential_version")
        item["credential_binding"] = (
            "unverified" if identifier is None else
            "current" if (identifier, version) == credential else "historical")
        current[item["endpoint"]] = item
    historical_probe = fetch_one(connection, """SELECT endpoint,status,source,checked_at,row_count,
        'unverified' AS credential_binding FROM provider_access_observations
        WHERE source='access_log' AND checked_at<=now() ORDER BY checked_at DESC LIMIT 1""")
    # A pre-upgrade sync proves a historical response, never the identity of the current credential.
    if "stock_basic" not in current and completed:
        current["stock_basic"] = {"endpoint": "stock_basic", "source": "sync",
            "status": "observed" if completed["row_count"] else "empty",
            "credential_binding": "unverified", **completed}
    return {
        "schema_version": "market-assets.v1", "checked_at": checked_at,
        "fund_basic": funds, "stock_basic": master, "historical_probe": historical_probe, "recent_syncs": recent,
        "interfaces": [current.get(endpoint, {"endpoint": endpoint, "status": "unknown",
            "credential_binding": "unverified", "row_count": None, "checked_at": None, "source": None})
            for endpoint in dict.fromkeys(("stock_basic", *endpoints, "fund_basic", "fund_share"))],
    }
