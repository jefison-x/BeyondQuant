"""ADR-0148. Reuse only exact, successful series receipts of this conversation."""
import re

from .db import PgStoreMixin
from .market_series import series_scope
from .series_provider import validate_dates


class CalculationStore(PgStoreMixin):
    SCHEMA_DDL = ["""CREATE TABLE IF NOT EXISTS research_series_inputs(
        observation TEXT NOT NULL, root_id TEXT NOT NULL, endpoint TEXT NOT NULL,
        symbol TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
        version TEXT NOT NULL, PRIMARY KEY(root_id,observation))""",
        "ALTER TABLE research_series_inputs ADD COLUMN IF NOT EXISTS metric TEXT",
        "CREATE INDEX IF NOT EXISTS research_series_inputs_version ON research_series_inputs(version)",
        """CREATE TABLE IF NOT EXISTS macro_update_tasks(
        task_id TEXT PRIMARY KEY, actor TEXT NOT NULL, status TEXT NOT NULL,
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(), finished_at TIMESTAMPTZ)"""]

    def remember(self, scope, observation, payload, result):
        if result.get("state") != "ready" or any(k in payload for k in ("as_of_date", "screen", "compare_version", "include_baseline")):
            return
        self._execute("""INSERT INTO research_series_inputs
            (root_id,observation,endpoint,symbol,start_date,end_date,version,metric)
            VALUES (:root,:obs,:endpoint,:symbol,:start_date,:end_date,:version,:metric)
            ON CONFLICT DO NOTHING RETURNING observation""",
            {**payload, "metric":payload.get("metric"), "root": scope["root"], "obs": observation, "version": result["data_version"]})

    def previous(self, scope, payload, sealed):
        # Each row is provisional until the original grant, result audit and settlement have succeeded.
        from .series_history import FINANCE
        finance = payload.get("endpoint") in FINANCE
        rows = self._execute("""SELECT r.* FROM research_series_inputs r
            JOIN agent_acp_tool_ingress_observations i ON i.root_run_id=r.root_id AND i.mcp_request_id=r.observation
            JOIN agent_audit a ON a.run_id=i.agent_run_id AND a.action=i.tool_name
              AND a.detail_json->'acp_verified_read'->>'mcp_request_id'=i.mcp_request_id
              AND a.detail_json->'acp_verified_read'->>'event_sha256'=i.event_sha256
              AND a.detail_json->'acp_verified_read'->>'arguments_sha256'=i.arguments_sha256
            WHERE i.owner_principal=:owner AND i.workspace_id=:workspace AND i.actor_principal=:actor
              AND i.session_id=:session AND i.trace_id=:trace AND i.origin='root' AND i.depth=0
              AND i.tool_name='byq_market_series' AND a.outcome='success'
              AND i.status='settled' AND i.settlement_json->>'outcome'='settled'
              AND ((NOT :sealed AND NOT jsonb_exists(i.settlement_json, 'series_data_version'))
                   OR i.settlement_json->>'series_data_version'=r.version)
              AND r.metric IS NOT DISTINCT FROM CAST(:metric AS TEXT)
              AND r.start_date=:start AND r.end_date=:end
              AND ((NOT :sealed AND r.version=:version) OR (:sealed AND EXISTS (
                SELECT 1 FROM research_data_continuations x JOIN research_data_continuations y
                ON x.source_root_id=y.source_root_id AND x.conversation_id=y.conversation_id
                WHERE x.dispatch_root_id=:root AND y.dispatch_root_id=r.root_id
                  AND x.status='bound' AND y.status='succeeded' AND y.ready_input_sha256=r.version))
                OR (:sealed AND :finance AND EXISTS (
                  SELECT 1 FROM research_data_continuations x
                  WHERE x.dispatch_root_id=:root AND x.source_root_id=r.root_id AND x.status='bound')))
            ORDER BY i.created_at DESC LIMIT :receipt_limit""",
            {**scope, "finance": finance, "receipt_limit": 8 if sealed else 1, "metric":payload.get("compare_metric"), "start": payload["start_date"], "end": payload["end_date"], "sealed": sealed,
             "version": payload.get("compare_version", "")})

        if not rows:
            return None
        if sealed:
            # A warm read in the source turn can supply a bound financial version too.
            if finance:
                from .financial_analysis import financial_pair_priority
                def rank(other):
                    return financial_pair_priority(payload["endpoint"], payload["symbol"],
                                                   other["endpoint"], other["symbol"])
                best = max(rows, key=rank)
                return best if rank(best) else None
        return rows[0]


def local_series(store, payload, *, complete=False):
    from .macro_database import MACRO_SYMBOLS
    query = {k: payload.get(k) for k in ("endpoint", "symbol", "start_date", "end_date")}
    validate_dates(query["start_date"], query["end_date"])
    endpoint = next((k for k, v in MACRO_SYMBOLS.items() if v == query["symbol"]), None)
    if not endpoint or "screen" in payload:
        raise ValueError("unknown local macro series")
    offset = payload.get("offset", 0)
    if type(offset) is not int or offset < 0 or (offset and not payload.get("data_version")):
        raise ValueError("pinned version required")
    if complete:
        data = store.comparison_input(endpoint, start=query["start_date"], end=query["end_date"],
                                      data_version=payload["data_version"], metric=payload.get("metric"))
    else:
        for key in ("metric", "compare_metric"):
            if key in payload and (not isinstance(payload[key],str) or not re.fullmatch("[a-z0-9_]{1,48}",payload[key])):
                raise ValueError("invalid metric")
        if "compare_metric" in payload and not (payload.get("metric") and payload.get("compare_version")):
            raise ValueError("comparison field requires two scoped reads")
        if "include_baseline" in payload and (payload["include_baseline"] is not True or "compare_version" in payload):
            raise ValueError("invalid baseline")
        data = store.read(endpoint, start=query["start_date"], end=query["end_date"], offset=offset, limit=40,
                          data_version=payload.get("data_version"), as_of_date=payload.get("as_of_date"),
                          metric=payload.get("metric"),include_baseline=payload.get("include_baseline"))
    if "compare_metric" in payload:
        query["compare_metric"] = payload["compare_metric"]
    if data["state"] != "ready":
        state = "version_changed" if payload.get("data_version") else "empty"
        return {**query, "state": state, "data_version": None}
    return {**data, **query, "endpoint": endpoint if complete else "macro_local", "offset": 0 if complete else offset}


def attach_calculations(store, series, macro, scope, observation, payload, result, sealed):
    from .flow_provider import FLOW_FIELDS
    from .fund_study import STUDIES
    if payload.get("endpoint") in FLOW_FIELDS or payload.get("endpoint") in STUDIES:
        if "compare_version" in payload:
            raise ValueError("independent flow receipts only")
        # Do not implicitly pair two unrelated events merely because their dates coincide.
        return result
    version = payload.get("compare_version")
    if "compare_version" in payload and (sealed or not isinstance(version, str)
            or not re.fullmatch(r"[0-9a-f]{64}", version) or "as_of_date" in payload or "screen" in payload):
        raise ValueError("comparison requires two independent ordinary reads")
    if result.get("state") != "ready":
        return result
    if version or sealed:
        previous = store.previous(scope, payload, sealed)
        if previous:
            from .series_comparison import compare_observations

            def source(args, digest):
                if args["endpoint"] == "macro_local":
                    return local_series(macro, {**args, "data_version": digest}, complete=True)
                _, req = series_scope({"symbols": [args["symbol"]], "fields": [args["endpoint"]],
                                       "start_date": args["start_date"], "end_date": args["end_date"]})
                return series.series_input(req, digest)

            try:
                pair = compare_observations(source(payload, result["data_version"]),
                                            source(previous, previous["version"]))
            except ValueError:
                pair = {"state": "incomparable", "reason": "incompatible_or_expired"}
            result["analysis"]["comparison"] = pair
        elif version:
            result["analysis"]["comparison"] = {"state": "incomparable", "reason": "no_verified_prior_read"}
    store.remember(scope, observation, payload, result)
    return result
