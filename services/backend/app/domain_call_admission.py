"""BYQ-owned private domain-call evidence; no model or domain execution queue."""
import json
import hashlib
import math
import re
import uuid
import logging
from datetime import datetime
from contextlib import nullcontext

from packages.contracts.domain_call_admission import call_evidence_receipt, request_evidence, validate_call_evidence
from .db import execute, fetch_one
from .fund_event_research import FUND_EVENT_DISCLOSURES, FUND_EVENT_SYMBOLS
from .fund_research import FUND_NAV_KIND, FUND_RESEARCH_SYMBOLS
from .industry_preparation import BREADTH_REPAIR_KIND, INDUSTRY_REPAIR_KIND
from .macro_releases import MACRO_KIND, MACRO_TOOL
from .market_series import SERIES_TOOL, series_scope


_ACP_SESSION_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
_ACP_REQUEST_ID = re.compile(r"^[0-9a-f]{32}$")
_ACP_ROOT_ID = re.compile(r"^[0-9a-f]{32}$")
_ACP_TOOL_NAME = re.compile(r"^byq_[a-z0-9_]{1,96}$")
_ACP_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ACP_AUDIT_REFUSAL_SCHEMA = "byq-acp-audit-validation-refusal.v1"
_ACP_AUDIT_MARKER_SCHEMA = "byq-acp-audit-validation-marker.v1"
_RESEARCH_CONTINUATION_READ_TOOLS = frozenset({
    "byq_market_daily", "byq_market_valuation", "byq_market_fundamentals",
})
_INDEX_HISTORY_TOOL = "byq_market_index_daily"
_FUND_NAV_TOOL = "byq_market_fund_research"
_INDUSTRY_RESEARCH_TOOL = "byq_market_industry_comparison"
_RESEARCH_CONTINUATION_BOOTSTRAP_TOOLS = frozenset({
    "byq_health", "byq_agent_roles", "byq_agent_context",
})
_RESEARCH_CONTINUATION_SYMBOL = re.compile(r"^\d{6}\.(?:SZ|SH|BJ)$")
_RESEARCH_CONTINUATION_AGENT_RUN = re.compile(r"^agent_run_[0-9a-f]{32}$")


def _research_continuation_date(value: object) -> str | None:
    if not isinstance(value, str) or re.fullmatch(r"\d{8}", value) is None:
        return None
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return None
    return value


def _verified_series_requirement(scope: dict) -> dict:
    """Recompute the archived demand using the same contract as initial submission."""
    canonical, requirement = series_scope({
        key: scope.get(key) for key in ("symbols", "fields", "start_date", "end_date")
    })
    if scope != {"kind": "conversation_research", **canonical}:
        raise ValueError("series continuation projection differs from the submitted scope")
    return requirement


def _require_research_continuation_arguments(
    scope: object, tool_name: str, arguments: object, *, data_version: str | None = None,
) -> None:
    """Limit an automatically resumed root to reads inside its sealed demand."""
    from .agent_research import AgentUnauthorized

    def denied() -> None:
        raise AgentUnauthorized("automatic research continuation is outside its verified data scope")

    index_history = isinstance(scope, dict) and scope.get("asset_type") == "index"
    fund_scope = isinstance(scope, dict) and scope.get("asset_type") == "fund"
    fund_kind = None
    if fund_scope:
        if "capability_id" in scope:
            fund_kind = scope["capability_id"]
            if not isinstance(fund_kind, str) or scope.get("symbols") != [FUND_EVENT_SYMBOLS.get(fund_kind)] or fund_kind not in FUND_EVENT_SYMBOLS:
                denied()
        else:
            fund_kind = next((kind for kind, symbol in FUND_RESEARCH_SYMBOLS.items()
                              if scope.get("symbols") == [symbol]), None)
            if fund_kind is None:
                denied()
    industry_scope = isinstance(scope, dict) and scope.get("asset_type") == "industry"
    macro = isinstance(scope, dict) and scope.get("asset_type") == "macro"
    series = isinstance(scope, dict) and scope.get("asset_type") == "series"
    if series:
        try:
            series_request = _verified_series_requirement(scope)
        except (TypeError, ValueError):
            denied()
        read_tools = {SERIES_TOOL}
    elif macro:
        read_tools = {MACRO_TOOL}
    elif industry_scope:
        read_tools = {_INDUSTRY_RESEARCH_TOOL}
    elif fund_scope:
        read_tools = {_FUND_NAV_TOOL}
    elif index_history:
        read_tools = {_INDEX_HISTORY_TOOL}
    else:
        read_tools = _RESEARCH_CONTINUATION_READ_TOOLS

    def resource_type_matches(action: str, resource_type: object) -> bool:
        if series:
            return resource_type == "market_data"
        if not isinstance(resource_type, (str, type(None))):
            return False
        return resource_type in {None, "market_data", action.removeprefix("byq_")} or (
            fund_scope and action == _FUND_NAV_TOOL and resource_type == fund_kind
        ) or (
            industry_scope and action == _INDUSTRY_RESEARCH_TOOL and resource_type == scope.get("capability_id")
        )

    def resource_id_matches(action: str, value: object) -> bool:
        if series:
            return value == series_request["symbol"]
        if value is None:
            return True
        if not isinstance(scope, dict) or not isinstance(scope.get("symbols"), list):
            return False
        symbols = scope["symbols"]
        if (index_history and action == _INDEX_HISTORY_TOOL and len(symbols) > 1
                and all(isinstance(symbol, str) for symbol in symbols) and value == ",".join(symbols)):
            return True
        return value in symbols or (industry_scope and value == scope.get("industry_code"))

    # Discovery is supplemental. It cannot satisfy a version-pinned research read.
    if (tool_name == "byq_agent_authorize" and isinstance(arguments, dict)
            and arguments.get("action") == "byq_market_data_capabilities"):
        if (set(arguments) != {"run_id", "action", "resource_type", "resource_id"}
                or not isinstance(arguments["run_id"], str)
                or not _RESEARCH_CONTINUATION_AGENT_RUN.fullmatch(arguments["run_id"])
                or arguments["resource_type"] != "market_data" or arguments["resource_id"] != "catalog"):
            denied()
        return
    if tool_name == "byq_market_data_capabilities":
        from .local_catalog import validate_catalog
        if not isinstance(arguments, dict) or set(arguments) != {"catalog"}:
            denied()
        try:
            validate_catalog(arguments["catalog"])
        except ValueError:
            denied()
        return

    if tool_name in _RESEARCH_CONTINUATION_BOOTSTRAP_TOOLS:
        if arguments != {}:
            denied()
        return

    if tool_name == "byq_agent_authorize":
        if (not isinstance(arguments, dict)
                or set(arguments) - {"run_id", "action", "resource_type", "resource_id"}
                or not isinstance(arguments.get("run_id"), str)
                or _RESEARCH_CONTINUATION_AGENT_RUN.fullmatch(arguments["run_id"]) is None
                or arguments.get("action") not in read_tools
                or not resource_type_matches(arguments["action"], arguments.get("resource_type"))):
            denied()
        if not resource_id_matches(arguments["action"], arguments.get("resource_id")):
            denied()
        return

    if tool_name == "byq_agent_audit":
        if (not isinstance(arguments, dict)
                or set(arguments) - {"run_id", "action", "outcome", "resource_type", "resource_id", "detail"}
                or not isinstance(arguments.get("run_id"), str)
                or _RESEARCH_CONTINUATION_AGENT_RUN.fullmatch(arguments["run_id"]) is None
                or arguments.get("action") not in read_tools
                or not isinstance(arguments.get("outcome"), str)
                or not resource_type_matches(arguments["action"], arguments.get("resource_type"))):
            denied()
        if not resource_id_matches(arguments["action"], arguments.get("resource_id")):
            denied()
        return

    if tool_name not in read_tools or not isinstance(scope, dict):
        denied()

    if series:
        expected = {key: series_request[key] for key in ("endpoint", "symbol", "start_date", "end_date")}
        # Screening changes only the projection of the already sealed ALL snapshot.
        if isinstance(arguments, dict) and "screen" in arguments and series_request["symbol"] == "ALL":
            from .stock_analysis import validate_screen
            try:
                validate_screen(series_request["endpoint"], "ALL", arguments["screen"])
            except ValueError:
                denied()
            expected["screen"] = arguments["screen"]
        if isinstance(arguments, dict) and "offset" in arguments:
            if type(arguments["offset"]) is not int or arguments["offset"] < 0:
                denied()
            expected["offset"] = arguments["offset"]
        if (not isinstance(data_version, str) or _ACP_SHA256.fullmatch(data_version) is None
                or arguments != {**expected, "data_version": data_version}):
            denied()
        return

    if fund_scope:
        date_fields = ("start_date", "end_date")
        fields = {"scope_kind", "symbol", "data_version", *date_fields}
        if fund_kind == FUND_NAV_KIND or fund_kind in FUND_EVENT_DISCLOSURES:
            date_fields += ("as_of_date",)
            fields.add("as_of_date")
        if fund_kind == FUND_NAV_KIND:
            fields.add("nav_basis")
        if (not isinstance(arguments, dict)
                or set(arguments) != fields or arguments["scope_kind"] != fund_kind
                or [arguments["symbol"]] != scope["symbols"]
                or not data_version or arguments["data_version"] != data_version):
            denied()
        if fund_kind == FUND_NAV_KIND and (
            arguments["nav_basis"] != scope.get("nav_basis") or arguments["nav_basis"] != "unit_nav"
            or scope.get("as_of_date") != scope.get("end_date")
        ):
            denied()
        for key in date_fields:
            day = arguments.get(key)
            canonical = _research_continuation_date(day.replace("-", "")) if isinstance(day, str) else None
            if canonical is None or canonical != scope.get(key):
                denied()
        return

    if macro:
        if (scope.get("capability_id") != MACRO_KIND or not isinstance(arguments, dict)
                or set(arguments) != {"as_of_date", "data_version"}
                or not isinstance(arguments["as_of_date"], str)
                or _research_continuation_date(arguments["as_of_date"].replace("-", "")) != scope.get("as_of_date")
                or not data_version or arguments["data_version"] != data_version):
            denied()
        return

    if industry_scope:
        dates = ("start_date", "end_date")
        required = {*dates, "data_version"}
        allowed = set(required)
        kind = scope.get("capability_id")
        if kind == INDUSTRY_REPAIR_KIND:
            required.add("fields")
            allowed.add("fields")
        elif kind == BREADTH_REPAIR_KIND:
            required.add("mode")
            allowed.add("mode")
            if "industry_code" in scope:
                required.add("industry_code")
                allowed.update(("industry_code", "offset", "limit"))
        else:
            denied()
        if (not isinstance(arguments, dict) or not required <= arguments.keys() <= allowed
                or not data_version or arguments["data_version"] != data_version):
            denied()
        for key in dates:
            day = arguments[key]
            canonical = _research_continuation_date(day.replace("-", "")) if isinstance(day, str) else None
            if canonical is None or canonical != scope.get(key):
                denied()
        if kind == INDUSTRY_REPAIR_KIND:
            fields = arguments["fields"]
            expected_fields = scope.get("fields")
            if (not isinstance(fields, list) or not isinstance(expected_fields, list)
                    or len(fields) != len(expected_fields) or any(field not in fields for field in expected_fields)):
                denied()
        elif arguments["mode"] != "breadth" or arguments.get("industry_code") != scope.get("industry_code"):
            denied()
        return

    if index_history:
        declared = scope.get("data_requirements", {})
        if not isinstance(declared, dict) or set(declared) - {"index_valuation"}:
            denied()
        allowed_fields = {"symbols", "start_date", "end_date", "data_version", "offset", "limit"}
        if "index_valuation" in declared:
            from .index_valuation import build_index_valuation_requirement

            allowed_fields.add("fields")
            if not isinstance(arguments, dict):
                denied()
            try:
                selection = build_index_valuation_requirement(
                    arguments.get("symbols"), arguments.get("start_date"), arguments.get("end_date"),
                    arguments.get("fields"),
                )
            except ValueError:
                denied()
            if selection["declared"] != declared:
                denied()
        if (not isinstance(arguments, dict)
                or set(arguments) - allowed_fields
                or not isinstance(arguments.get("symbols"), list)
                or any(not isinstance(symbol, str) for symbol in arguments["symbols"])
                or sorted(arguments["symbols"]) != scope.get("symbols")
                or type(arguments.get("offset", 0)) is not int or arguments.get("offset", 0) < 0
                or type(arguments.get("limit", 20)) is not int or not 1 <= arguments.get("limit", 20) <= 200
                or not isinstance(data_version, str) or _ACP_SHA256.fullmatch(data_version) is None
                or arguments.get("data_version") != data_version
                or any(not isinstance(arguments.get(field), str)
                       or arguments[field].replace("-", "") != scope.get(field)
                       for field in ("start_date", "end_date"))):
            denied()
        return

    symbols = scope.get("symbols")
    start = _research_continuation_date(scope.get("start_date"))
    end = _research_continuation_date(scope.get("end_date"))
    declared = scope.get("data_requirements")
    if (not isinstance(symbols, list) or not symbols or len(symbols) > 20
            or any(not isinstance(symbol, str) or _RESEARCH_CONTINUATION_SYMBOL.fullmatch(symbol) is None
                   for symbol in symbols)
            or len(set(symbols)) != len(symbols)
            or start is None or end is None or start > end
            or not isinstance(declared, dict)
            or set(declared) - {"daily_basic", "fundamentals"}):
        denied()

    if tool_name == "byq_market_daily":
        if (not isinstance(arguments, dict)
                or arguments.get("ts_code") not in symbols
                or set(arguments) not in ({"ts_code", "trade_date"},
                                           {"ts_code", "start_date", "end_date"})):
            denied()
        if "trade_date" in arguments:
            exact = _research_continuation_date(arguments.get("trade_date"))
            if exact is None or not start <= exact <= end:
                denied()
        else:
            first = _research_continuation_date(arguments.get("start_date"))
            last = _research_continuation_date(arguments.get("end_date"))
            if first is None or last is None or first > last or first < start or last > end:
                denied()
        return

    if (not isinstance(arguments, dict)
            or set(arguments) != {"symbols", "fields", "trade_date" if tool_name == "byq_market_valuation" else "as_of_date"}):
        denied()
    selected_symbols = arguments.get("symbols")
    fields = arguments.get("fields")
    date_field = "trade_date" if tool_name == "byq_market_valuation" else "as_of_date"
    selected_date = _research_continuation_date(arguments.get(date_field))
    declared_key = "daily_basic" if tool_name == "byq_market_valuation" else "fundamentals"
    declared_fields = declared.get(declared_key, [])
    if (not isinstance(selected_symbols, list) or not selected_symbols or len(selected_symbols) > 20
            or any(not isinstance(symbol, str) or symbol not in symbols for symbol in selected_symbols)
            or len(set(selected_symbols)) != len(selected_symbols)
            or not isinstance(fields, list) or not fields or len(fields) > 12
            or any(not isinstance(field, str) for field in fields)
            or len(set(fields)) != len(fields)
            or not isinstance(declared_fields, list)
            or any(not isinstance(field, str) for field in declared_fields)
            or not set(fields) <= set(declared_fields)
            or selected_date is None or not start <= selected_date <= end):
        denied()


def acp_binding_sha256(value: dict) -> str:
    """Hash only the bounded identity fields; never include tool arguments or secrets."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                     allow_nan=False).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def _acp_session_id(value: object, field: str) -> str:
    if not isinstance(value, str) or _ACP_SESSION_ID.fullmatch(value) is None:
        raise ValueError(f"{field} must be a lowercase UUIDv4 session id")
    return value


def _acp_binding_fields(identity: dict, scope: dict, *, agent_run_id: str, parent_run_id: str | None) -> dict:
    return {
        "root_run_id": identity["root_run_id"],
        "runtime_boot_id": identity["runtime_boot_id"],
        "native_root_session_id": identity["native_root_session_id"],
        "native_agent_session_id": identity["native_agent_session_id"],
        "native_parent_session_id": identity["native_parent_session_id"],
        "origin": identity["origin"],
        "depth": identity["depth"],
        "agent_run_id": agent_run_id,
        "parent_run_id": parent_run_id,
        "owner_principal": scope["owner"],
        "workspace_id": scope["workspace"],
        "actor_principal": scope["actor"],
        "session_id": scope["session"],
        "trace_id": scope["trace"],
        "dsh_run_id": scope["generation"],
    }


def _canonical_acp_arguments(arguments: object) -> tuple[str, int]:
    """Return a bounded canonical JSON digest without retaining caller arguments."""
    if not isinstance(arguments, dict):
        raise ValueError("ACP tool arguments must be a JSON object")

    nodes = 0

    def validate(value: object, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > 20_000 or depth > 32:
            raise ValueError("ACP tool arguments exceed the bounded JSON shape")
        if value is None or type(value) in {str, bool, int}:
            return
        if type(value) is float:
            if not math.isfinite(value):
                raise ValueError("ACP tool arguments must contain finite JSON numbers")
            return
        if isinstance(value, list):
            for child in value:
                validate(child, depth + 1)
            return
        if isinstance(value, dict):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValueError("ACP tool argument object keys must be strings")
                validate(child, depth + 1)
            return
        raise ValueError("ACP tool arguments must contain only JSON values")

    validate(arguments, 0)
    try:
        encoded = json.dumps(arguments, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=True, allow_nan=False).encode("ascii")
    except (TypeError, ValueError, UnicodeError) as error:
        raise ValueError("ACP tool arguments are not canonical JSON") from error
    if len(encoded) > 32 * 1024 * 1024:
        raise ValueError("ACP tool arguments exceed the bounded JSON size")
    return hashlib.sha256(encoded).hexdigest(), len(encoded)


def _historical_audit_unknown_coverage(connection, root_run_id: str,
                                       receipt: dict) -> tuple[list[dict], list[dict]]:
    """Validate the exact immutable eight-row ingress history covered by ADR-0113."""
    from .agent_research import (
        AgentConflict, _HISTORICAL_AUDIT_INGRESS, _HISTORICAL_AUDIT_UNKNOWN,
        _historical_ingress_rows_sha256,
    )

    rows = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
        WHERE root_run_id=:root ORDER BY sequence""", {"root": root_run_id})
    if len(rows) != len(_HISTORICAL_AUDIT_INGRESS):
        raise AgentConflict("historical audit reconciliation ingress set changed")
    if _historical_ingress_rows_sha256(rows) != receipt.get("original_ingress_rows_sha256"):
        raise AgentConflict("historical audit reconciliation ingress snapshot changed")

    unknown_rows: list[dict] = []
    for row, (sequence, request_id, tool_name, event_sha256) in zip(
            rows, _HISTORICAL_AUDIT_INGRESS, strict=True):
        event, expected_receipt = DomainCallEvidenceMixin._acp_audit_ingress_event_and_receipt(row)
        if (row.get("sequence") != sequence
                or row.get("mcp_request_id") != request_id
                or row.get("tool_name") != tool_name
                or row.get("event_sha256") != event_sha256
                or row.get("receipt_json") != expected_receipt
                or acp_binding_sha256(event) != event_sha256
                or row.get("owner_principal") != receipt["scope"].get("owner_principal")
                or row.get("workspace_id") != receipt["scope"].get("workspace_id")
                or row.get("session_id") != receipt["scope"].get("session_id")
                or row.get("trace_id") != receipt["scope"].get("trace_id")
                or row.get("runtime_boot_id") != receipt["scope"].get("runtime_boot_id")
                or row.get("root_run_id") != root_run_id):
            raise AgentConflict("historical audit reconciliation ingress identity changed")
        selected = request_id in _HISTORICAL_AUDIT_UNKNOWN
        if selected:
            if row.get("status") != "unknown" or not isinstance(row.get("settlement_json"), dict):
                raise AgentConflict("historical audit uncertainty is no longer the exact unknown state")
            unknown_rows.append(row)
        elif row.get("status") != "settled" or not isinstance(row.get("settlement_json"), dict):
            raise AgentConflict("another unresolved ingress prevents historical audit reconciliation")

    expected_unknowns = [{
        "mcp_request_id": row["mcp_request_id"],
        "sequence": row["sequence"],
        "event_sha256": row["event_sha256"],
        "arguments_sha256": row["arguments_sha256"],
        "settlement_sha256": acp_binding_sha256(row["settlement_json"]),
        "status": "unknown",
    } for row in unknown_rows]
    if (len(unknown_rows) != 2
            or receipt.get("unknown_ingresses") != expected_unknowns
            or receipt.get("unknown_count") != 2):
        raise AgentConflict("historical audit receipt does not match the exact unknown rows")
    return rows, unknown_rows


class DomainValidationRejected(ValueError):
    """Only a trusted domain/schema validator may classify a repairable failure."""

    def __init__(self, message, *, validation_error=None):
        from .factor_research import FactorValidationError
        from .ml_validation import MLValidationError
        from .strategy_artifact import StrategyValidationError
        super().__init__(message)
        # Never accept an arbitrary diagnostic dict or serialize exception text.
        self.validation = (MLValidationError("", field=validation_error.field,
            code=validation_error.code).public_problem()
            if isinstance(validation_error, MLValidationError) else None)
        if isinstance(validation_error, FactorValidationError):
            self.validation = FactorValidationError("", field=validation_error.field,
                code=validation_error.code).public_problem()
        if isinstance(validation_error, StrategyValidationError):
            self.validation = StrategyValidationError("", field=validation_error.field,
                code=validation_error.code).public_problem()


DOMAIN_CALL_DDL = [
    """CREATE TABLE IF NOT EXISTS agent_domain_call_evidence (
        owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL, session_id TEXT NOT NULL,
        trace_id TEXT NOT NULL, sequence BIGINT NOT NULL CHECK (sequence > 0),
        root_run_id TEXT NOT NULL REFERENCES agent_runtime_turns(root_run_id),
        generation TEXT NOT NULL, agent_run_id TEXT NOT NULL REFERENCES agent_runs(run_id),
        task_id TEXT NOT NULL, action TEXT NOT NULL,
        idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL, input_sha256 TEXT NOT NULL,
        evidence_json JSONB NOT NULL, receipt_json JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (owner_principal, workspace_id, session_id, sequence)
    )""",
    """CREATE INDEX IF NOT EXISTS agent_domain_call_request
        ON agent_domain_call_evidence(root_run_id, task_id, action, idempotency_key, request_sha256)""",
    """CREATE TABLE IF NOT EXISTS agent_acp_native_agent_registrations (
        root_run_id TEXT NOT NULL REFERENCES agent_runtime_turns(root_run_id),
        native_agent_session_id TEXT NOT NULL,
        native_root_session_id TEXT NOT NULL,
        native_parent_session_id TEXT,
        owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
        actor_principal TEXT NOT NULL, session_id TEXT NOT NULL, trace_id TEXT NOT NULL,
        dsh_run_id TEXT NOT NULL, runtime_boot_id TEXT NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('root','subagent')),
        depth SMALLINT NOT NULL CHECK(depth IN (0,1)),
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(run_id),
        parent_run_id TEXT REFERENCES agent_runs(run_id),
        status TEXT NOT NULL CHECK(status IN ('pending','bound')),
        receipt_json JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(root_run_id,native_agent_session_id),
        UNIQUE(root_run_id,agent_run_id),
        CHECK ((origin='root' AND depth=0 AND native_parent_session_id IS NULL AND parent_run_id IS NULL)
            OR (origin='subagent' AND depth=1 AND native_parent_session_id IS NOT NULL AND parent_run_id IS NOT NULL))
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS agent_acp_one_native_root
        ON agent_acp_native_agent_registrations(root_run_id) WHERE origin='root'""",
    """CREATE INDEX IF NOT EXISTS agent_acp_registrations_run
        ON agent_acp_native_agent_registrations(agent_run_id,status)""",
    """CREATE TABLE IF NOT EXISTS agent_acp_domain_call_observations (
        mcp_request_id TEXT PRIMARY KEY CHECK(mcp_request_id ~ '^[0-9a-f]{32}$'),
        owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
        actor_principal TEXT NOT NULL, session_id TEXT NOT NULL, trace_id TEXT NOT NULL,
        dsh_run_id TEXT NOT NULL, runtime_boot_id TEXT NOT NULL,
        root_run_id TEXT NOT NULL REFERENCES agent_runtime_turns(root_run_id),
        native_agent_session_id TEXT NOT NULL,
        sequence BIGINT NOT NULL CHECK(sequence > 0), evidence_sequence BIGINT NOT NULL CHECK(evidence_sequence > 0),
        agent_run_id TEXT NOT NULL REFERENCES agent_runs(run_id),
        task_id TEXT NOT NULL, action TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        request_sha256 TEXT NOT NULL, input_sha256 TEXT NOT NULL,
        event_sha256 TEXT NOT NULL, receipt_json JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(root_run_id,sequence),
        UNIQUE(owner_principal,workspace_id,session_id,evidence_sequence),
        FOREIGN KEY(owner_principal,workspace_id,session_id,evidence_sequence)
            REFERENCES agent_domain_call_evidence(owner_principal,workspace_id,session_id,sequence)
    )""",
    """CREATE INDEX IF NOT EXISTS agent_acp_observations_root_cursor
        ON agent_acp_domain_call_observations(root_run_id,sequence)""",
    """CREATE TABLE IF NOT EXISTS agent_acp_tool_ingress_observations (
        mcp_request_id TEXT PRIMARY KEY CHECK(mcp_request_id ~ '^[0-9a-f]{32}$'),
        owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
        actor_principal TEXT NOT NULL, session_id TEXT NOT NULL, trace_id TEXT NOT NULL,
        dsh_run_id TEXT NOT NULL, runtime_boot_id TEXT NOT NULL,
        root_run_id TEXT NOT NULL REFERENCES agent_runtime_turns(root_run_id),
        native_root_session_id TEXT NOT NULL, native_agent_session_id TEXT NOT NULL,
        native_parent_session_id TEXT,
        origin TEXT NOT NULL CHECK(origin IN ('root','subagent')),
        depth SMALLINT NOT NULL CHECK(depth IN (0,1)),
        agent_run_id TEXT REFERENCES agent_runs(run_id),
        tool_name TEXT NOT NULL, arguments_sha256 TEXT NOT NULL,
        sequence BIGINT NOT NULL CHECK(sequence > 0), event_sha256 TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','settled','unknown')),
        settlement_json JSONB, settled_at TIMESTAMPTZ,
        receipt_json JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(root_run_id,sequence)
    )""",
    "ALTER TABLE agent_acp_tool_ingress_observations ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending'",
    "ALTER TABLE agent_acp_tool_ingress_observations ADD COLUMN IF NOT EXISTS settlement_json JSONB",
    "ALTER TABLE agent_acp_tool_ingress_observations ADD COLUMN IF NOT EXISTS settled_at TIMESTAMPTZ",
    "ALTER TABLE agent_acp_tool_ingress_observations ADD COLUMN IF NOT EXISTS research_demand_key_sha256 TEXT",
    """CREATE INDEX IF NOT EXISTS agent_acp_tool_ingress_root_cursor
        ON agent_acp_tool_ingress_observations(root_run_id,sequence)""",
    """CREATE TABLE IF NOT EXISTS agent_domain_correction_buckets (
        root_run_id TEXT NOT NULL REFERENCES agent_runtime_turns(root_run_id),
        task_id TEXT NOT NULL, action TEXT NOT NULL,
        owner_principal TEXT NOT NULL, workspace_id TEXT NOT NULL,
        failed_input_sha256 TEXT, repair_used BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY(root_run_id,task_id,action)
    )""",
    """CREATE TABLE IF NOT EXISTS agent_domain_call_claims (
        claim_id TEXT PRIMARY KEY, root_run_id TEXT NOT NULL, task_id TEXT NOT NULL, action TEXT NOT NULL,
        idempotency_key TEXT NOT NULL, request_sha256 TEXT NOT NULL, input_sha256 TEXT NOT NULL,
        evidence_sequence BIGINT NOT NULL, agent_run_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('claimed','executing','succeeded','correctable_failure')),
        result_json JSONB, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(root_run_id,task_id,action,idempotency_key),
        FOREIGN KEY(root_run_id,task_id,action)
            REFERENCES agent_domain_correction_buckets(root_run_id,task_id,action)
    )""",
]


class DomainCallEvidenceMixin:
    def _require_acp_root_terminal_safe(self, connection, root_run_id: str) -> None:
        """Reject terminal ACK while ACP bind, tool dispatch, or domain claim is unresolved."""
        from .agent_research import (AgentConflict, AgentResearchStore, _historical_reconciliation_row,
            _local_validation_final_from_audit_row, _local_validation_final_audit_id,
            _local_validation_reservation_from_audit_row, local_validation_reconciliation_audit_id,
            _local_validation_unknown_ingress_digest, local_validation_callback_exit_audit_id,
            _require_local_validation_root_unfenced)

        from .readonly_market_reconciliation import readonly_market_reconciliation_row, readonly_unknown_coverage

        local_final = None
        try:
            _require_local_validation_root_unfenced(connection, root_run_id)
        except AgentConflict:
            final_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id""",
                {"id": _local_validation_final_audit_id(root_run_id, "terminal")})
            local_final = _local_validation_final_from_audit_row(final_row, root_run_id)
            reservation_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id""",
                {"id": local_validation_reconciliation_audit_id(root_run_id)})
            reservation = _local_validation_reservation_from_audit_row(reservation_row, root_run_id)
            if (local_final is None or reservation is None
                    or local_final["reservation_sha256"] != reservation["reservation_sha256"]
                    or local_final["scope"]["root_run_id"] != root_run_id
                    or any(local_final["scope"][k] != reservation["scope"][v] for k, v in {
                        "owner_principal":"owner_principal", "workspace_id":"workspace_id",
                        "session_id":"session_id", "trace_id":"trace_id",
                        "generation_id":"generation"}.items())):
                raise AgentConflict("fenced Root lacks an exact local terminal reservation")
            frozen = AgentResearchStore._local_validation_frozen_snapshot(
                connection, root_run_id, local_final["task_id"], reservation["idempotency_key"])
            frozen_claim = next((row for row in frozen["agent_domain_call_claims"]
                                 if row["claim_id"] == local_final["claim_id"]), None)
            callback_id = local_validation_callback_exit_audit_id(local_final["claim_id"])
            callback_fact = next((row for row in frozen["agent_audit"]
                                  if row["audit_id"] == callback_id), None)
            source_sha = acp_binding_sha256({"claim": frozen_claim,
                "business_facts": frozen["local_validation_business_facts"], "callback_exit": callback_fact})
            raw_unknown = execute(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                WHERE root_run_id=:root AND status IN ('pending','unknown') ORDER BY sequence""",
                {"root": root_run_id})
            if (source_sha != local_final["source_rows_sha256"] or len(raw_unknown) != 1
                    or raw_unknown[0]["status"] != "unknown"
                    or local_final["unknown_ingress_count"] != 1
                    or local_final["unknown_ingress_sha256"] != _local_validation_unknown_ingress_digest(raw_unknown)):
                raise AgentConflict("local final receipt does not cover the exact frozen source rows")

        pending_registration = fetch_one(connection, """SELECT count(*) AS count
            FROM agent_acp_native_agent_registrations
            WHERE root_run_id=:root AND status='pending'""", {"root": root_run_id})
        if pending_registration["count"]:
            raise AgentConflict("pending ACP native registration prevents root close")

        unsettled_rows = execute(connection, """SELECT *
            FROM agent_acp_tool_ingress_observations
            WHERE root_run_id=:root AND status IN ('pending','unknown') ORDER BY sequence""",
            {"root": root_run_id})
        if any(row.get("status") == "pending" for row in unsettled_rows):
            raise AgentConflict("pending ACP tool ingress prevents root close")
        if any(row.get("status") == "unknown" for row in unsettled_rows):
            from .rejected_preparation_receipt import verified_closed_rejection
            audit_row = _historical_reconciliation_row(connection, root_run_id)
            receipt = (audit_row.get("detail_json", {}).get("acp_control")
                       if audit_row is not None else None)
            readonly_row = readonly_market_reconciliation_row(connection, root_run_id)
            if isinstance(receipt, dict):
                _historical_audit_unknown_coverage(connection, root_run_id, receipt)
            elif readonly_row is not None:
                readonly_unknown_coverage(connection, root_run_id, readonly_row["receipt"])
            elif verified_closed_rejection(connection, root_run_id):
                pass  # Readback only. Active turns cannot satisfy this check.
            else:
                local_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id""",
                    {"id": _local_validation_final_audit_id(root_run_id, "terminal")})
                local = local_final or _local_validation_final_from_audit_row(local_row, root_run_id)
                if (local is None or len(unsettled_rows) != 1 or local["unknown_ingress_count"] != 1
                        or local["unknown_ingress_sha256"] != _local_validation_unknown_ingress_digest(unsettled_rows)):
                    raise AgentConflict("unknown ACP tool ingress prevents root close")
                terminal_snapshot = self._acp_terminal_evidence_snapshot(connection, root_run_id)
                if any(local[key] != terminal_snapshot[source] for key, source in {
                    "terminal_acp_ingress_sequence": "terminal_acp_ingress_sequence",
                    "terminal_acp_ingress_sha256": "terminal_acp_ingress_sha256",
                    "terminal_unknown_claim_count": "terminal_unknown_claim_count",
                    "terminal_unknown_claims_sha256": "terminal_unknown_claims_sha256",
                }.items()):
                    raise AgentConflict("local terminal receipt differs from unchanged raw terminal counts")
                covered_claim = fetch_one(connection, """SELECT claim_id,root_run_id,task_id,action,
                    idempotency_key,status FROM agent_domain_call_claims WHERE claim_id=:claim""",
                    {"claim": local["claim_id"]})
                if (covered_claim is None or covered_claim["root_run_id"] != root_run_id
                        or covered_claim["task_id"] != local["task_id"]
                        or covered_claim["action"] != "byq_strategy_validate"
                        or hashlib.sha256(covered_claim["idempotency_key"].encode()).hexdigest()
                           != local["idempotency_key_sha256"]
                        or (local["disposition"] == "uncommitted"
                            and (covered_claim["status"] != local["claim_status"]
                                 or local["claim_status"] not in {"executing", "correctable_failure"}))
                        or (local["disposition"] == "committed"
                            and (local["claim_status"] != "succeeded" or covered_claim["status"] != "succeeded"))):
                    raise AgentConflict("local terminal receipt does not cover the exact unknown claim")

        acp_marker = fetch_one(connection, """SELECT
            (SELECT count(*) FROM agent_acp_native_agent_registrations WHERE root_run_id=:root)
            + (SELECT count(*) FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root)
            + (SELECT count(*) FROM agent_acp_domain_call_observations WHERE root_run_id=:root)
            AS count""", {"root": root_run_id})
        if acp_marker["count"]:
            unresolved_claims = fetch_one(connection, """SELECT count(*) AS count
                FROM agent_domain_call_claims
                WHERE root_run_id=:root AND status IN ('claimed','executing')""", {"root": root_run_id})
            if unresolved_claims["count"]:
                local = None
                local_row = fetch_one(connection, """SELECT a.*,r.root_run_id AS audit_root_run_id
                    FROM agent_audit a LEFT JOIN agent_runs r ON r.run_id=a.run_id WHERE a.audit_id=:id""",
                    {"id": _local_validation_final_audit_id(root_run_id, "terminal")})
                if local_row is not None:
                    local = _local_validation_final_from_audit_row(local_row, root_run_id)
                exact = fetch_one(connection, """SELECT claim_id,task_id,idempotency_key,status
                    FROM agent_domain_call_claims WHERE root_run_id=:root
                    AND status IN ('claimed','executing') ORDER BY claim_id""", {"root": root_run_id})
                if (unresolved_claims["count"] != 1 or local is None
                        or local["disposition"] != "uncommitted" or exact is None
                        or exact["status"] != "executing" or exact["claim_id"] != local["claim_id"]
                        or exact["task_id"] != local["task_id"]
                        or hashlib.sha256(exact["idempotency_key"].encode()).hexdigest()
                           != local["idempotency_key_sha256"]):
                    raise AgentConflict("unresolved ACP domain call claim prevents root close")

    def _require_judgment_root_result_before_close(self, connection, root_run_id: str,
                                                    outcome: str) -> None:
        """Require the exact result or pre-result settlement before terminal ACK."""
        from .agent_research import AgentConflict

        lookup = fetch_one(connection, """SELECT task_id,call_identity
            FROM research_judgment_acp_roots WHERE root_run_id=:root""",
            {"root": root_run_id})
        if lookup is None:
            return
        fetch_one(connection, """SELECT task_id FROM research_tasks
            WHERE task_id=:task FOR SHARE""", {"task": lookup["task_id"]})
        call = fetch_one(connection, """SELECT status,outcome,result_json FROM research_judgment_stage_calls
            WHERE task_id=:task AND call_identity=:identity FOR SHARE""",
            {"task": lookup["task_id"], "identity": lookup["call_identity"]})
        binding = fetch_one(connection, """SELECT *
            FROM research_judgment_acp_roots WHERE root_run_id=:root FOR SHARE""",
            {"root": root_run_id})
        if binding is None or (binding["task_id"], binding["call_identity"]) != (
                lookup["task_id"], lookup["call_identity"]):
            raise AgentConflict("judgment root binding changed during terminal admission")
        if outcome == "completed":
            if (binding["status"] != "agent_bound" or not binding["agent_run_id"]
                    or binding.get("settlement_digest") is not None):
                raise AgentConflict("judgment root requires a completed result and bound Agent before close")
            if (not isinstance(binding["result_request_sha256"], str)
                    or not binding["result_request_sha256"].startswith("sha256:")
                    or _ACP_SHA256.fullmatch(binding["result_request_sha256"][7:]) is None
                    or call is None or call["status"] != "completed"
                    or not isinstance(call["result_json"], dict)
                    or call["result_json"].get("schema_version") != "research-judgment-result-receipt.v1"):
                raise AgentConflict("judgment root result is not durably committed")
            return

        receipt = binding.get("settlement_receipt_json")
        digest = binding.get("settlement_digest")
        evidence = receipt.get("evidence") if isinstance(receipt, dict) else None
        backend_evidence = receipt.get("backend_ingress_evidence") if isinstance(receipt, dict) else None
        if (outcome not in {"failed", "cancelled", "interrupted"}
                or binding.get("settlement_kind") not in {
                    "never_dispatched", "cancelled_after_dispatch", "outcome_unknown"}
                or call is None or call["status"] != "settled"
                or call["outcome"] != outcome or call["result_json"] is not None
                or binding.get("result_request_sha256") is not None
                or not isinstance(digest, str) or not digest.startswith("sha256:")
                or _ACP_SHA256.fullmatch(digest[7:]) is None
                or not isinstance(receipt, dict)
                or receipt.get("schema_version") != "byq-research-judgment-acp-settlement-receipt.v1"
                or receipt.get("status") != "settled"
                or receipt.get("task_id") != binding["task_id"]
                or receipt.get("call_identity") != binding["call_identity"]
                or receipt.get("root_run_id") != root_run_id
                or receipt.get("settlement_digest") != digest
                or receipt.get("settlement_kind") != binding.get("settlement_kind")
                or receipt.get("terminal_outcome") != outcome
                or not isinstance(evidence, dict)
                or evidence != binding.get("settlement_evidence_json")
                or evidence.get("process_fence") != "stopped"
                or not isinstance(evidence.get("process_fence_sha256"), str)
                or not evidence["process_fence_sha256"].startswith("sha256:")
                or _ACP_SHA256.fullmatch(evidence["process_fence_sha256"][7:]) is None
                or not isinstance(backend_evidence, dict)
                or backend_evidence.get("schema_version") != "byq-acp-terminal-evidence-snapshot.v1"
                or type(backend_evidence.get("terminal_acp_ingress_sequence")) is not int
                or backend_evidence.get("terminal_acp_ingress_sequence") < 0
                or not isinstance(backend_evidence.get("terminal_acp_ingress_sha256"), str)
                or _ACP_SHA256.fullmatch(backend_evidence["terminal_acp_ingress_sha256"]) is None
                or type(backend_evidence.get("terminal_unknown_claim_count")) is not int
                or backend_evidence.get("terminal_unknown_claim_count") < 0
                or not isinstance(backend_evidence.get("terminal_unknown_claims_sha256"), str)
                or _ACP_SHA256.fullmatch(backend_evidence["terminal_unknown_claims_sha256"]) is None):
            raise AgentConflict("judgment root requires a matching durable pre-result settlement before close")
        if outcome == "cancelled":
            cancel_receipt = evidence.get("cancellation_intent_receipt")
            if (not isinstance(cancel_receipt, dict)
                    or cancel_receipt != binding.get("cancel_intent_receipt_json")
                    or binding.get("cancel_intent_actor_principal") != binding.get("owner_principal")
                    or cancel_receipt.get("task_id") != binding["task_id"]
                    or cancel_receipt.get("owner_principal") != binding["owner_principal"]
                    or cancel_receipt.get("workspace_id") != binding["workspace_id"]
                    or cancel_receipt.get("call_identity") != binding["call_identity"]
                    or cancel_receipt.get("root_run_id") != root_run_id
                    or cancel_receipt.get("intent_sha256") != binding.get("cancel_intent_request_sha256")):
                raise AgentConflict("cancelled judgment root requires the exact persisted owner intent receipt")
        if binding.get("settlement_kind") == "never_dispatched" and (
                backend_evidence["terminal_acp_ingress_sequence"] != 0
                or backend_evidence["terminal_unknown_claim_count"] != 0):
            raise AgentConflict("never_dispatched settlement lacks an empty Backend ingress proof")
        if binding.get("settlement_kind") == "never_dispatched":
            current = self._acp_terminal_evidence_snapshot(connection, root_run_id)
            current_backend_evidence = {
                "schema_version": "byq-acp-terminal-evidence-snapshot.v1",
                **current,
            }
            if current_backend_evidence != backend_evidence:
                raise AgentConflict("never_dispatched Backend ingress snapshot changed before root close")
        if binding.get("settlement_kind") == "cancelled_after_dispatch" and (
                outcome != "cancelled"
                or evidence.get("cancellation_intent_receipt") is None
                or backend_evidence["terminal_unknown_claim_count"] != 0):
            raise AgentConflict("cancelled_after_dispatch settlement lacks its exact intent or claim proof")

    @staticmethod
    def _require_judgment_tool_scope(connection, identity: dict, trusted_scope: dict,
                                     tool_name: str, arguments: object | None,
                                     *, new_dispatch: bool) -> None:
        """Separate Product proof from task-bound judgment proof before ingress."""
        from .agent_research import AgentConflict, AgentForbidden

        binding = fetch_one(connection, """SELECT * FROM research_judgment_acp_roots
            WHERE root_run_id=:root FOR SHARE""", {"root": identity["root_run_id"]})
        judgment = trusted_scope.get("judgment_task_id") is not None
        if binding is None:
            if judgment:
                raise AgentForbidden("judgment proof cannot authorize a Product ACP root")
            return
        if not judgment:
            raise AgentForbidden("Product ACP proof cannot authorize a judgment root")
        expected = {
            "task_id": trusted_scope.get("judgment_task_id"),
            "call_identity": trusted_scope.get("judgment_call_identity"),
            "owner_principal": trusted_scope["owner"],
            "workspace_id": trusted_scope["workspace"],
            "actor_principal": trusted_scope["actor"],
            "session_id": trusted_scope["session"],
            "trace_id": trusted_scope["trace"],
            "dsh_run_id": trusted_scope["generation"],
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
        }
        if (binding["status"] != "agent_bound" or binding["agent_run_id"] is None
                or any(binding.get(key) != value for key, value in expected.items())
                or identity["origin"] != "root" or identity["depth"] != 0
                or identity["native_parent_session_id"] is not None
                or identity["native_agent_session_id"] != identity["native_root_session_id"]):
            raise AgentConflict("judgment tool ingress does not match its exact bound root")
        if not new_dispatch:
            return
        # Serialize new tool dispatch against the task's terminal transition.
        # Existing ingress settlements remain possible after revocation.
        task = fetch_one(connection, """SELECT status FROM research_tasks
            WHERE task_id=:task AND owner_principal=:owner AND workspace_id=:workspace
            FOR SHARE""", {"task": binding["task_id"], "owner": binding["owner_principal"],
                            "workspace": binding["workspace_id"]})
        if task is None or task["status"] in {"cancelled", "failed", "completed"}:
            raise AgentConflict("terminal research task cannot authorize judgment tools")
        call = fetch_one(connection, """SELECT status FROM research_judgment_stage_calls
            WHERE task_id=:task AND call_identity=:identity""",
            {"task": binding["task_id"], "identity": binding["call_identity"]})
        if call is None or call["status"] != "admitted":
            raise AgentConflict("judgment tool ingress requires an admitted unfinished call")
        from packages.contracts.research_judgment import STAGE_ALLOWED_TOOLS
        if tool_name not in STAGE_ALLOWED_TOOLS.get(binding["stage"], frozenset()):
            raise AgentForbidden("research-judgment stage is not authorized for this MCP tool")
        stage_input = (binding.get("begin_receipt_json") or {}).get("stage_input")
        evidence = stage_input.get("evidence") if isinstance(stage_input, dict) else None
        if not isinstance(evidence, list) or not isinstance(arguments, dict):
            raise AgentConflict("judgment tool admission lacks frozen stage evidence")
        task_id = binding["task_id"]
        allowed = False
        if tool_name == "byq_agent_context":
            allowed = arguments == {}
        elif tool_name == "byq_research_get":
            allowed = arguments == {"entity_type": "research_task", "entity_id": task_id}
        elif tool_name == "byq_research_stage_input_get":
            allowed = arguments == {"task_id": task_id}
        elif tool_name == "byq_backtest_task_get":
            allowed = (set(arguments) == {"backtest_task_id"}
                and any(item.get("kind") == "backtest_task"
                    and item.get("id") == arguments["backtest_task_id"]
                    for item in evidence if isinstance(item, dict)))
        elif tool_name == "byq_backtest_analysis_get":
            job_id = arguments.get("job_id")
            allowed = (set(arguments) <= {"job_id", "section", "limit", "offset"}
                and isinstance(job_id, str)
                and arguments.get("section", "summary") in {
                    "summary", "trades", "blocked_trades", "logs"}
                and type(arguments.get("limit", 20)) is int
                and 1 <= arguments.get("limit", 20) <= 20
                and type(arguments.get("offset", 0)) is int
                and arguments.get("offset", 0) == 0
                and any(item.get("kind") == "backtest_job" and item.get("id") == job_id
                    for item in evidence if isinstance(item, dict)))
        if not allowed:
            raise AgentForbidden("judgment tool arguments exceed the admitted task evidence")

    def _require_current_acp_boot(self, connection, boot_id: str):
        from .agent_research import AgentConflict, AgentUnauthorized

        try:
            return self._require_current_runtime_boot(connection, boot_id, required=True)
        except AgentUnauthorized as error:
            raise AgentConflict("ACP runtime boot is no longer current Backend authority") from error

    def _acp_tool_ingress_agent_run(self, connection, identity: dict, scope: dict,
                                    tool_name: str, *, bootstrap: bool, arguments=None) -> str | None:
        """Resolve the exact bound AgentRun admission shared by observe and abort."""
        from .agent_research import (AgentConflict, AgentForbidden, RESEARCH_JUDGMENT_ROLE_ID,
            _ALL_ROLE_BY_ID)

        if identity["origin"] == "subagent":
            if identity["native_parent_session_id"] != identity["native_root_session_id"]:
                raise AgentConflict("Product ACP child must have its exact root native parent")
            parent = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND native_agent_session_id=:parent FOR SHARE""",
                {"root": identity["root_run_id"], "parent": identity["native_parent_session_id"]})
            if (parent is None or parent["status"] != "bound" or parent["origin"] != "root"
                    or parent["depth"] != 0
                    or parent["native_agent_session_id"] != parent["native_root_session_id"]
                    or parent["runtime_boot_id"] != identity["runtime_boot_id"]
                    or parent["native_root_session_id"] != identity["native_root_session_id"]
                    or any(parent.get(key) != value for key, value in {
                        "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                        "actor_principal": scope["actor"], "session_id": scope["session"],
                        "trace_id": scope["trace"], "dsh_run_id": scope["generation"]}.items())):
                raise AgentConflict("ACP tool ingress child has no exact bound root native parent")
            parent_run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run FOR SHARE",
                                   {"run": parent["agent_run_id"]})
            if (parent_run is None or parent_run["status"] != "active"
                    or parent_run.get("authority_status", "active") != "active"
                    or parent_run.get("authority_boot_id") != identity["runtime_boot_id"]):
                raise AgentConflict("ACP tool ingress child parent AgentRun is no longer active")

        binding = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
            WHERE root_run_id=:root AND native_agent_session_id=:native_agent FOR SHARE""",
            {"root": identity["root_run_id"], "native_agent": identity["native_agent_session_id"]})
        if binding is not None:
            expected_binding = {"native_root_session_id": identity["native_root_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "runtime_boot_id": identity["runtime_boot_id"],
                "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                "actor_principal": scope["actor"], "session_id": scope["session"],
                "trace_id": scope["trace"], "dsh_run_id": scope["generation"]}
            if any(binding.get(key) != value for key, value in expected_binding.items()):
                raise AgentConflict("ACP tool ingress conflicts with the durable native Agent lineage")

        judgment_root = fetch_one(connection, """SELECT * FROM research_judgment_acp_roots
            WHERE root_run_id=:root FOR SHARE""", {"root": identity["root_run_id"]})
        if judgment_root is not None:
            if (identity["origin"] != "root" or identity["depth"] != 0
                    or identity["native_parent_session_id"] is not None
                    or identity["native_agent_session_id"] != identity["native_root_session_id"]):
                raise AgentForbidden("research-judgment root does not delegate native Agent authority")
            if (judgment_root["status"] != "agent_bound"
                    or judgment_root["native_root_session_id"] != identity["native_root_session_id"]
                    or judgment_root["agent_run_id"] is None):
                raise AgentConflict("research-judgment root requires its trusted native AgentRun before ingress")
            from packages.contracts.research_judgment import STAGE_ALLOWED_TOOLS
            if tool_name not in STAGE_ALLOWED_TOOLS.get(judgment_root["stage"], frozenset()):
                raise AgentForbidden("research-judgment stage is not authorized for this MCP tool")

        if binding is None or binding["status"] != "bound":
            if not bootstrap:
                raise AgentConflict("ACP business tool ingress requires a bound native AgentRun")
            return None

        run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run FOR SHARE",
                        {"run": binding["agent_run_id"]})
        expected_run = {"root_run_id": identity["root_run_id"],
            "parent_run_id": binding["parent_run_id"], "owner_principal": scope["owner"],
            "workspace_id": scope["workspace"], "actor_principal": scope["actor"],
            "session_id": scope["session"], "trace_id": scope["trace"],
            "dsh_run_id": scope["generation"], "authority_boot_id": identity["runtime_boot_id"],
            "status": "active"}
        if (run is None or any(run.get(key) != value for key, value in expected_run.items())
                or run.get("authority_status", "active") != "active"):
            raise AgentConflict("ACP tool ingress AgentRun is no longer active under this authority")
        role = _ALL_ROLE_BY_ID.get(run["role_id"])
        if role is None or (not bootstrap and tool_name not in role.allowed_tools):
            raise AgentForbidden("ACP Agent role is not authorized for this MCP tool")
        # ML roots need the approval protocol for an exact prepared submission.
        # This does not add decision or execution authority to any role.
        if (run["role_id"] == "ml_researcher"
                and identity["origin"] == "root" and judgment_root is None
                and tool_name in {"byq_agent_approval_request", "byq_agent_approval_get", "byq_ml_training_create"}):
            from .acp_task_access import require_training_approval_scope
            require_training_approval_scope(connection, run, tool_name, arguments)
        if judgment_root is not None and run["run_id"] != judgment_root["agent_run_id"]:
            raise AgentConflict("research-judgment ingress AgentRun does not match its root binding")
        return run["run_id"]

    def authorize_acp_backtest_task_submission(
        self,
        connection,
        *,
        mcp_request_id: object,
        arguments: object,
        task_id: object,
        trusted_scope: dict,
        trusted_identity: dict,
        existing_job: dict | None = None,
    ) -> dict:
        """Bind one backtest Job admission to its exact persisted ACP tool ingress.

        This runs on SignalJobStore's acceptance connection: the current root,
        native AgentRun, tool request, Product task and Job origin therefore
        share one transaction.  It returns only identity/role facts; the
        caller evaluates mutable owner policy under that same connection.
        """
        from .agent_research import AgentConflict, AgentForbidden, AgentNotFound, AgentUnauthorized
        from .agent_research import _entity_id, _text

        if not isinstance(mcp_request_id, str) or _ACP_REQUEST_ID.fullmatch(mcp_request_id) is None:
            raise AgentUnauthorized("exact ACP tool ingress identity is required")
        request_task = _entity_id(task_id, field="task_id", prefix="task")
        if not isinstance(arguments, dict) or arguments.get("task_id") != request_task:
            raise AgentConflict("backtest Job arguments do not match the exact Product task")
        idempotency_key = _text(arguments.get("idempotency_key"), field="idempotency_key", max_length=128)
        arguments_sha256, _ = _canonical_acp_arguments(arguments)
        identity = self._normalize_acp_agent_identity(trusted_identity)
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
                 "actor": trusted_scope["actor"], "session": trusted_scope["session"],
                 "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]
                or scope["actor"] != "byq-product-agent-" + scope["session"]
                or scope["actor"] == scope["owner"]):
            raise AgentUnauthorized("ACP backtest admission does not match its signed Agent identity")

        # Match the lock order used by observe/settle: boot authority, active
        # owner workspace, exact request, then exact root.
        self._lifecycle_lock(connection, "runtime-authority:current")
        self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
        authority = self._require_current_acp_boot(connection, identity["runtime_boot_id"])
        self._lifecycle_lock(connection, "acp-mcp-request:" + mcp_request_id)
        self._lifecycle_lock(connection, "root:" + identity["root_run_id"])

        root = fetch_one(connection, """SELECT * FROM agent_runtime_turns
            WHERE root_run_id=:root FOR SHARE""", {"root": identity["root_run_id"]})
        if root is None:
            raise AgentNotFound("ACP Backend root not found")
        if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                scope["owner"], scope["workspace"], scope["session"], scope["trace"]):
            raise AgentUnauthorized("ACP backtest admission does not match the exact Backend root scope")

        ingress = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
            WHERE mcp_request_id=:id FOR UPDATE""", {"id": mcp_request_id})
        if ingress is None:
            raise AgentNotFound("ACP tool ingress receipt not found")
        expected = {
            "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
            "actor_principal": scope["actor"], "session_id": scope["session"],
            "trace_id": scope["trace"], "dsh_run_id": scope["generation"],
            "runtime_boot_id": identity["runtime_boot_id"], "root_run_id": identity["root_run_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "tool_name": "byq_backtest_task_create", "arguments_sha256": arguments_sha256,
        }
        if any(ingress.get(key) != value for key, value in expected.items()):
            raise AgentConflict("ACP tool ingress does not match this exact backtest request")
        if ingress.get("agent_run_id") is None:
            raise AgentForbidden("backtest task creation requires a bound native AgentRun")

        event = {"sequence": ingress["sequence"], "owner_principal": scope["owner"],
            "workspace_id": scope["workspace"], "actor_principal": scope["actor"],
            "session_id": scope["session"], "trace_id": scope["trace"],
            "dsh_run_id": scope["generation"], "agent_run_id": ingress["agent_run_id"],
            "root_run_id": identity["root_run_id"],
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "tool_name": "byq_backtest_task_create", "arguments_sha256": arguments_sha256}
        event_sha256 = acp_binding_sha256(event)
        receipt = {"schema_version": "byq-acp-tool-ingress-receipt.v1",
            "mcp_request_id": mcp_request_id, "root_run_id": identity["root_run_id"],
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "tool_name": "byq_backtest_task_create", "agent_run_id": ingress["agent_run_id"],
            "sequence": ingress["sequence"], "event_sha256": event_sha256}
        if ingress.get("event_sha256") != event_sha256 or ingress.get("receipt_json") != receipt:
            raise AgentConflict("ACP tool ingress receipt is inconsistent with its durable event")

        task = fetch_one(connection, """SELECT t.task_id,t.owner_principal,t.workspace_id,t.status AS task_status,
                t.conversation_id,u.user_id,c.runtime_session_id,c.trace_id AS conversation_trace_id,
                c.status AS conversation_status
            FROM research_tasks t
            JOIN users u ON u.username=t.owner_principal
            JOIN workspaces w ON w.workspace_id=t.workspace_id AND w.owner_user_id=u.user_id
            JOIN workspace_memberships m ON m.workspace_id=w.workspace_id
                AND m.user_id=u.user_id AND m.role='owner'
            JOIN product_conversations c ON c.conversation_id=t.conversation_id
                AND c.owner_principal=t.owner_principal AND c.workspace_id=t.workspace_id
            WHERE t.task_id=:task AND t.owner_principal=:owner AND t.workspace_id=:workspace
              AND c.runtime_session_id=:session AND c.trace_id=:trace
              AND u.status='active' AND w.status='active' AND w.kind='personal'
              AND m.status='active'
            FOR SHARE OF t,u,w,m,c""",
            {"task": request_task, "owner": scope["owner"], "workspace": scope["workspace"],
             "session": scope["session"], "trace": scope["trace"]})
        if task is None:
            raise AgentForbidden("backtest task is not bound to the exact ACP conversation")

        bound_run = fetch_one(connection, """SELECT run_id,role_id,owner_principal,workspace_id,
                actor_principal,session_id,trace_id,dsh_run_id,authority_boot_id,root_run_id
            FROM agent_runs WHERE run_id=:run FOR SHARE""", {"run": ingress["agent_run_id"]})
        if (bound_run is None or (bound_run["owner_principal"], bound_run["workspace_id"],
                bound_run["actor_principal"], bound_run["session_id"], bound_run["trace_id"],
                bound_run["dsh_run_id"], bound_run["authority_boot_id"], bound_run["root_run_id"])
                != (scope["owner"], scope["workspace"], scope["actor"], scope["session"],
                    scope["trace"], scope["generation"], identity["runtime_boot_id"],
                    identity["root_run_id"])):
            raise AgentConflict("ACP tool ingress no longer has its exact durable AgentRun")

        base_origin = {
            "schema_version": "signal-job-submission-origin.v2", "kind": "authorized_agent",
            "action": "byq_backtest_task_create", "authorization_decision": "allowed",
            "user_id": task["user_id"], "owner_principal": scope["owner"],
            "workspace_id": scope["workspace"], "task_id": request_task,
            "conversation_id": task["conversation_id"], "actor_principal": scope["actor"],
            "session_id": scope["session"], "trace_id": scope["trace"],
            "dsh_run_id": scope["generation"], "root_run_id": identity["root_run_id"],
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "agent_run_id": ingress["agent_run_id"], "role_id": bound_run["role_id"],
            "mcp_request_id": mcp_request_id, "idempotency_key": idempotency_key,
            "arguments_sha256": arguments_sha256, "event_sha256": event_sha256,
        }

        if (authority["boot_id"] != identity["runtime_boot_id"]
                or root["status"] != "active" or root.get("authority_status", "active") != "active"
                or root.get("authority_boot_id") != authority["boot_id"]):
            raise AgentConflict("ACP backtest creation requires an active current Backend root")
        if existing_job is None:
            if ingress["status"] != "pending" or ingress.get("settlement_json") is not None:
                raise AgentConflict("new backtest Job requires the exact pending ACP tool ingress")
        elif ingress["status"] not in {"pending", "settled"} or (
                ingress["status"] == "settled"
                and (ingress.get("settlement_json") or {}).get("outcome") != "settled"):
            # Unknown, denied, and abort tombstones cannot authorize a create
            # replay. Closed roots remain recoverable only through read routes.
            raise AgentConflict("existing backtest Job requires its exact pending or settled ingress")
        self._require_judgment_tool_scope(
            connection, identity, trusted_scope, "byq_backtest_task_create", arguments,
            new_dispatch=existing_job is None)
        agent_run_id = self._acp_tool_ingress_agent_run(
            connection, identity, scope, "byq_backtest_task_create", bootstrap=False)
        if agent_run_id != ingress["agent_run_id"]:
            raise AgentConflict("ACP tool ingress AgentRun binding changed before Job admission")
        authorization, _, denied = self._authorize_agent_action_in_transaction(
            connection,
            {"run_id": agent_run_id, "action": "byq_backtest_task_create",
             "resource_type": "research_task", "resource_id": request_task},
            trusted_owner=scope["owner"], trusted_actor=scope["actor"],
            trusted_session_id=scope["session"], trusted_dsh_run_id=scope["generation"],
            trusted_boot_id=identity["runtime_boot_id"],
        )
        if denied or authorization.get("authorized") is not True or authorization.get("decision") != "allowed":
            raise AgentForbidden("ACP Agent role is not authorized to create this backtest task")
        if authorization.get("role_id") != bound_run["role_id"]:
            raise AgentConflict("ACP role changed between ingress and backtest Job admission")
        if task.get("conversation_status") != "active":
            raise AgentConflict("backtest Job requires its original active Product conversation")
        if existing_job is None and task.get("task_status") in {"completed", "failed", "cancelled"}:
            raise AgentConflict("terminal Product task cannot admit a new backtest Job")
        if existing_job is not None:
            existing_origin = existing_job.get("submission_origin")
            if (not isinstance(existing_origin, dict)
                    or existing_origin.get("kind") != "authorized_agent"
                    or any(existing_origin.get(key) != value for key, value in base_origin.items()
                           if key != "authorization_decision")
                    or existing_origin.get("authorization_decision") != "allowed"
                    or not isinstance(existing_origin.get("policy_snapshot_sha256"), str)
                    or _ACP_SHA256.fullmatch(existing_origin["policy_snapshot_sha256"]) is None):
                raise AgentConflict("existing Job is not the exact previously admitted ACP request")
            return {"kind": "existing", "origin": existing_origin,
                    "authorization": authorization}
        return {"kind": "new", "origin": base_origin, "authorization": authorization}

    @staticmethod
    def _normalize_acp_agent_identity(identity: object) -> dict:
        from .agent_research import _entity_id, _runtime_boot_id

        keys = {"root_run_id", "runtime_boot_id", "native_root_session_id",
                "native_agent_session_id", "native_parent_session_id", "origin", "depth"}
        if not isinstance(identity, dict) or set(identity) != keys:
            raise ValueError("exact ACP native Agent registration identity required")
        if not isinstance(identity["root_run_id"], str) or _ACP_ROOT_ID.fullmatch(identity["root_run_id"]) is None:
            raise ValueError("root_run_id must be 32 lowercase hexadecimal characters")
        boot_id = _runtime_boot_id(identity["runtime_boot_id"])
        root_native = _acp_session_id(identity["native_root_session_id"], "native_root_session_id")
        agent_native = _acp_session_id(identity["native_agent_session_id"], "native_agent_session_id")
        parent_native = identity["native_parent_session_id"]
        if parent_native is not None:
            parent_native = _acp_session_id(parent_native, "native_parent_session_id")
        origin, depth = identity["origin"], identity["depth"]
        if (origin == "root" and (depth != 0 or parent_native is not None)
                or origin == "subagent" and (depth != 1 or parent_native is None)
                or origin not in {"root", "subagent"} or type(depth) is not int):
            raise ValueError("invalid bounded ACP Agent origin/depth lineage")
        if origin == "root" and agent_native != root_native:
            raise ValueError("root ACP Agent session must equal its native root session")
        return {"root_run_id": identity["root_run_id"], "runtime_boot_id": boot_id,
                "native_root_session_id": root_native, "native_agent_session_id": agent_native,
                "native_parent_session_id": parent_native, "origin": origin, "depth": depth}

    def _derive_acp_parent_run(self, connection, identity: dict, *, owner: str, workspace: str,
                               actor: str, session: str, trace: str, generation: str,
                               root_run_id: str) -> str | None:
        """Resolve only an already bound direct parent from this exact current root."""
        if identity["root_run_id"] != root_run_id:
            from .agent_research import AgentConflict
            raise AgentConflict("ACP registration root does not match the current Backend root")
        roots = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
            WHERE root_run_id=:root AND origin='root'""", {"root": root_run_id})
        if roots is not None and roots["native_root_session_id"] != identity["native_root_session_id"]:
            from .agent_research import AgentConflict
            raise AgentConflict("ACP native root session changed within one Backend root")
        if identity["origin"] == "root":
            if roots is not None and roots["native_agent_session_id"] != identity["native_agent_session_id"]:
                from .agent_research import AgentConflict
                raise AgentConflict("Backend root already has a different native root Agent")
            return None
        parent = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
            WHERE root_run_id=:root AND native_agent_session_id=:native_parent""",
            {"root": root_run_id, "native_parent": identity["native_parent_session_id"]})
        if parent is None:
            from .agent_research import AgentConflict
            raise AgentConflict("ACP native parent has no durable Backend Agent binding")
        exact_parent_scope = {
            "owner_principal": owner, "workspace_id": workspace, "actor_principal": actor,
            "session_id": session, "trace_id": trace, "dsh_run_id": generation,
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "origin": "root", "depth": 0, "status": "bound",
        }
        if any(parent.get(field) != expected for field, expected in exact_parent_scope.items()):
            from .agent_research import AgentConflict
            raise AgentConflict("ACP native parent binding is not exact and active")
        run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run FOR SHARE",
                        {"run": parent["agent_run_id"]})
        if (run is None or run["status"] != "active" or run.get("authority_status", "active") != "active"
                or run.get("authority_boot_id") != identity["runtime_boot_id"]):
            from .agent_research import AgentConflict
            raise AgentConflict("ACP native parent AgentRun is not active")
        return parent["agent_run_id"]

    def _insert_acp_pending_registration(self, connection, identity: dict, *, scope: dict,
                                         agent_run_id: str, parent_run_id: str | None) -> None:
        execute(connection, """INSERT INTO agent_acp_native_agent_registrations
            (root_run_id,native_agent_session_id,native_root_session_id,native_parent_session_id,
             owner_principal,workspace_id,actor_principal,session_id,trace_id,dsh_run_id,runtime_boot_id,
             origin,depth,agent_run_id,parent_run_id,status)
            VALUES (:root,:native_agent,:native_root,:native_parent,:owner,:workspace,:actor,:session,:trace,
             :generation,:boot,:origin,:depth,:agent_run,:parent_run,'pending')""",
            {"root": identity["root_run_id"], "native_agent": identity["native_agent_session_id"],
             "native_root": identity["native_root_session_id"], "native_parent": identity["native_parent_session_id"],
             **scope, "boot": identity["runtime_boot_id"], "origin": identity["origin"],
             "depth": identity["depth"], "agent_run": agent_run_id, "parent_run": parent_run_id})

    @staticmethod
    def _acp_registration_matches(row: dict, identity: dict, *, scope: dict,
                                  agent_run_id: str, parent_run_id: str | None) -> bool:
        expected = {"root_run_id": identity["root_run_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "runtime_boot_id": identity["runtime_boot_id"], "origin": identity["origin"],
            "depth": identity["depth"], "agent_run_id": agent_run_id, "parent_run_id": parent_run_id,
            "owner_principal": scope["owner"], "workspace_id": scope["workspace"],
            "actor_principal": scope["actor"], "session_id": scope["session"],
            "trace_id": scope["trace"], "dsh_run_id": scope["generation"]}
        return all(row.get(key) == value for key, value in expected.items())

    def bind_acp_agent(self, payload: object, *, trusted_scope: dict, _connection=None) -> dict:
        from .agent_research import (AgentConflict, AgentNotFound, AgentUnauthorized,
            _entity_id, _runtime_boot_id)

        fields = {"schema_version", "root_run_id", "runtime_boot_id", "native_root_session_id",
                  "native_agent_session_id", "native_parent_session_id", "origin", "depth",
                  "agent_run_id", "parent_run_id"}
        if not isinstance(payload, dict) or set(payload) != fields or payload.get("schema_version") != "byq-acp-agent-bind.v1":
            raise ValueError("exact ACP Agent bind request required")
        identity = self._normalize_acp_agent_identity({key: payload[key] for key in (
            "root_run_id", "runtime_boot_id", "native_root_session_id", "native_agent_session_id",
            "native_parent_session_id", "origin", "depth")})
        agent_run_id = _entity_id(payload["agent_run_id"], field="agent_run_id", prefix="agent_run")
        parent_run_id = payload["parent_run_id"]
        if parent_run_id is not None:
            parent_run_id = _entity_id(parent_run_id, field="parent_run_id", prefix="agent_run")
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP Agent bind body does not match trusted runtime scope")
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
                 "actor": trusted_scope["actor"], "session": trusted_scope["session"],
                 "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}
        with (nullcontext(_connection) if _connection is not None else self._transaction()) as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
            authority = self._require_current_acp_boot(connection, identity["runtime_boot_id"])
            self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                              {"root": identity["root_run_id"]})
            if root is None:
                raise AgentNotFound("ACP Backend root not found")
            if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                    scope["owner"], scope["workspace"], scope["session"], scope["trace"]):
                raise AgentUnauthorized("ACP Agent bind does not match the exact Backend root scope")
            if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                    or root.get("authority_boot_id") != authority["boot_id"]):
                raise AgentConflict("ACP Agent bind root is no longer active under this boot")
            registration = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND native_agent_session_id=:native_agent FOR UPDATE""",
                {"root": identity["root_run_id"], "native_agent": identity["native_agent_session_id"]})
            if registration is None:
                raise AgentNotFound("ACP native Agent registration not found")
            if not self._acp_registration_matches(registration, identity, scope=scope,
                    agent_run_id=agent_run_id, parent_run_id=parent_run_id):
                raise AgentConflict("ACP Agent bind conflicts with its exact pending native registration")
            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run FOR SHARE",
                             {"run": agent_run_id})
            if (run is None or run.get("root_run_id") != identity["root_run_id"]
                    or run.get("parent_run_id") != parent_run_id
                    or run.get("authority_boot_id") != identity["runtime_boot_id"]
                    or run.get("owner_principal") != scope["owner"]
                    or run.get("workspace_id") != scope["workspace"]
                    or run.get("actor_principal") != scope["actor"]
                    or run.get("session_id") != scope["session"]
                    or run.get("trace_id") != scope["trace"]
                    or run.get("dsh_run_id") != scope["generation"]):
                raise AgentConflict("ACP Agent bind AgentRun does not match its native registration")
            if registration["status"] == "bound":
                if run["status"] != "active" or registration["receipt_json"] is None:
                    raise AgentConflict("ACP Agent binding is no longer an active exact registration")
                return registration["receipt_json"]
            if run["status"] != "active":
                raise AgentConflict("ACP AgentRun is not active for native binding")
            if identity["origin"] == "subagent":
                parent = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                    WHERE root_run_id=:root AND native_agent_session_id=:native_parent""",
                    {"root": identity["root_run_id"], "native_parent": identity["native_parent_session_id"]})
                if (parent is None or parent["status"] != "bound" or parent["agent_run_id"] != parent_run_id
                        or parent["runtime_boot_id"] != identity["runtime_boot_id"]):
                    raise AgentConflict("ACP Agent bind parent is not durably bound")
            binding_fields = _acp_binding_fields(identity, scope, agent_run_id=agent_run_id,
                                                 parent_run_id=parent_run_id)
            receipt = {"schema_version": "byq-acp-agent-bind-receipt.v1",
                "root_run_id": identity["root_run_id"], "runtime_boot_id": identity["runtime_boot_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "agent_run_id": agent_run_id, "parent_run_id": parent_run_id,
                "origin": identity["origin"], "depth": identity["depth"], "status": "bound",
                "binding_sha256": acp_binding_sha256(binding_fields)}
            execute(connection, """UPDATE agent_acp_native_agent_registrations
                SET status='bound',receipt_json=CAST(:receipt AS jsonb),updated_at=CURRENT_TIMESTAMP
                WHERE root_run_id=:root AND native_agent_session_id=:native_agent AND status='pending'""",
                {"receipt": json.dumps(receipt, allow_nan=False), "root": identity["root_run_id"],
                 "native_agent": identity["native_agent_session_id"]})
            if identity["origin"] == "subagent":
                from .acp_task_access import assign_created_task
                assign_created_task(connection, run, identity["runtime_boot_id"])
            return receipt

    def get_acp_agent_binding(self, *, root_run_id: object, native_agent_session_id: object,
                              trusted_scope: dict) -> dict:
        from .agent_research import AgentNotFound, _runtime_boot_id

        if not isinstance(root_run_id, str) or _ACP_ROOT_ID.fullmatch(root_run_id) is None:
            raise ValueError("root_run_id must be 32 lowercase hexadecimal characters")
        native_agent = _acp_session_id(native_agent_session_id, "native_agent_session_id")
        if root_run_id != trusted_scope["root"]:
            raise AgentNotFound("ACP native Agent binding not found")
        boot_id = _runtime_boot_id(trusted_scope["boot_id"])
        with self._transaction() as connection:
            row = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND native_agent_session_id=:native_agent""",
                {"root": root_run_id, "native_agent": native_agent})
            if row is None or any(row.get(field) != value for field, value in {
                    "owner_principal": trusted_scope["owner"], "workspace_id": trusted_scope["workspace"],
                    "actor_principal": trusted_scope["actor"], "session_id": trusted_scope["session"],
                    "trace_id": trusted_scope["trace"], "dsh_run_id": trusted_scope["generation"],
                    "runtime_boot_id": boot_id}.items()):
                raise AgentNotFound("ACP native Agent binding not found")
            result = {"schema_version": "byq-acp-agent-binding-status.v1", "root_run_id": root_run_id,
                "runtime_boot_id": boot_id, "native_agent_session_id": native_agent,
                "status": row["status"]}
            if row["status"] == "bound":
                result["receipt"] = row["receipt_json"]
            return result

    def observe_acp_tool_ingress(self, payload: object, *, trusted_scope: dict) -> dict:
        """Persist proof that one verified ACP Agent reached a BYQ MCP tool callback."""
        from .agent_research import AgentConflict, AgentNotFound, AgentUnauthorized

        fields = {"schema_version", "mcp_request_id", "root_run_id", "runtime_boot_id",
                  "native_root_session_id", "native_agent_session_id", "native_parent_session_id",
                  "origin", "depth", "tool_name", "arguments"}
        if (not isinstance(payload, dict) or set(payload) != fields
                or payload.get("schema_version") != "byq-acp-tool-ingress-observe.v1"):
            raise ValueError("exact ACP tool ingress observation required")
        request_id = payload["mcp_request_id"]
        if not isinstance(request_id, str) or _ACP_REQUEST_ID.fullmatch(request_id) is None:
            raise ValueError("mcp_request_id must be 32 lowercase hexadecimal characters")
        tool_name = payload["tool_name"]
        if not isinstance(tool_name, str) or _ACP_TOOL_NAME.fullmatch(tool_name) is None:
            raise ValueError("tool_name must be a bounded BYQ MCP tool name")
        if tool_name == "byq_agent_run_start":
            raise ValueError("AgentRun registration uses its durable native bind flow")
        identity = self._normalize_acp_agent_identity({key: payload[key] for key in (
            "root_run_id", "runtime_boot_id", "native_root_session_id", "native_agent_session_id",
            "native_parent_session_id", "origin", "depth")})
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP tool ingress body does not match trusted runtime scope")
        arguments_sha256, _ = _canonical_acp_arguments(payload["arguments"])
        bootstrap = tool_name in {"byq_health", "byq_agent_roles", "byq_agent_context"}
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
                 "actor": trusted_scope["actor"], "session": trusted_scope["session"],
                 "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}
        identity_fields = {"root_run_id": identity["root_run_id"],
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "tool_name": tool_name, "arguments_sha256": arguments_sha256}
        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
            authority = self._require_current_acp_boot(connection, identity["runtime_boot_id"])
            self._lifecycle_lock(connection, "acp-mcp-request:" + request_id)
            self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
            from .agent_research import _require_local_validation_root_unfenced
            _require_local_validation_root_unfenced(connection, identity["root_run_id"])
            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                              {"root": identity["root_run_id"]})
            if root is None:
                raise AgentNotFound("ACP Backend root not found")
            if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                    scope["owner"], scope["workspace"], scope["session"], scope["trace"]):
                raise AgentUnauthorized("ACP tool ingress does not match the exact Backend root scope")
            if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                    or root.get("authority_boot_id") != authority["boot_id"]):
                raise AgentConflict("ACP tool ingress root is not active under current Backend authority")

            self._require_judgment_tool_scope(
                connection, identity, trusted_scope, tool_name, payload["arguments"],
                new_dispatch=True)

            research_continuation = fetch_one(connection, """SELECT owner_principal,workspace_id,session_id,
                trace_id,scope_json,ready_input_sha256 FROM research_data_continuations
                WHERE dispatch_root_id=:root FOR SHARE""",
                {"root": identity["root_run_id"]})
            if research_continuation is not None:
                if (identity["origin"] != "root" or identity["depth"] != 0
                        or (research_continuation["owner_principal"], research_continuation["workspace_id"],
                            research_continuation["session_id"], research_continuation["trace_id"])
                        != (scope["owner"], scope["workspace"], scope["session"], scope["trace"])):
                    raise AgentUnauthorized("automatic research continuation has the wrong Agent identity")
                _require_research_continuation_arguments(
                    research_continuation["scope_json"], tool_name, payload["arguments"],
                    data_version=research_continuation["ready_input_sha256"],
                )

            prior = fetch_one(connection, "SELECT * FROM agent_acp_tool_ingress_observations WHERE mcp_request_id=:id",
                              {"id": request_id})
            if prior is not None:
                expected_prior = {"owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                    "actor_principal": scope["actor"], "session_id": scope["session"],
                    "trace_id": scope["trace"], "dsh_run_id": scope["generation"],
                    **identity_fields}
                if any(prior.get(key) != value for key, value in expected_prior.items()):
                    raise AgentConflict("ACP tool ingress request id was reused for changed input or identity")
                if prior["status"] == "pending" and prior.get("settlement_json") is not None:
                    raise AgentConflict("pending ACP tool ingress with a settlement marker cannot be redispatched")
                if self._acp_audit_refusal_marker(prior) is not None:
                    raise AgentConflict("ACP audit validation refusal already consumed this request")
                if (prior.get("settlement_json") or {}).get("outcome") == "aborted_before_dispatch":
                    raise AgentConflict("ACP tool ingress request was aborted before dispatch")
                return prior["receipt_json"]

            agent_run_id = self._acp_tool_ingress_agent_run(
                connection, identity, scope, tool_name, bootstrap=bootstrap, arguments=payload["arguments"])
            if identity["origin"] == "subagent" and not bootstrap:
                from .acp_task_access import require_task
                require_task(connection, agent_run_id, authority["boot_id"], tool_name, payload["arguments"])

            demand_key_sha256 = None
            arguments = payload["arguments"]
            if (tool_name == "byq_data_demand_create" and identity["origin"] == "root"
                    and arguments.get("purpose") == "research" and arguments.get("scope_kind") == "capability"):
                demand_scope = {"root": identity["root_run_id"]}
                unresolved = fetch_one(connection, """SELECT 1 FROM agent_acp_tool_ingress_observations
                    WHERE root_run_id=:root AND tool_name='byq_data_demand_create'
                      AND status IN ('pending', 'unknown') LIMIT 1""", demand_scope)
                if unresolved is not None:
                    raise AgentConflict("unresolved ACP data demand prevents a new research capability demand")
                demand_key = arguments.get("idempotency_key")
                if isinstance(demand_key, str) and demand_key:
                    demand_key_sha256 = acp_binding_sha256({"idempotency_key": demand_key})
                    settled = fetch_one(connection, """SELECT 1 FROM agent_acp_tool_ingress_observations
                        WHERE root_run_id=:root AND tool_name='byq_data_demand_create'
                          AND status='settled' AND settlement_json->>'outcome'='settled'
                          AND (research_demand_key_sha256=:key OR
                               (research_demand_key_sha256 IS NULL AND arguments_sha256=:arguments)) LIMIT 1""",
                        {**demand_scope, "key": demand_key_sha256, "arguments": arguments_sha256})
                    if settled is not None:
                        raise AgentConflict("settled ACP research capability demand already consumed this key")

            sequence_row = fetch_one(connection, """SELECT GREATEST(
                COALESCE((SELECT MAX(sequence) FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root),0),
                COALESCE((SELECT MAX(sequence) FROM agent_acp_domain_call_observations WHERE root_run_id=:root),0)
                )+1 AS sequence""", {"root": identity["root_run_id"]})
            sequence = sequence_row["sequence"]
            if type(sequence) is not int or not 1 <= sequence < 2**63:
                raise AgentConflict("ACP root ingress evidence sequence is exhausted")
            event = {"sequence": sequence, "owner_principal": scope["owner"],
                "workspace_id": scope["workspace"], "actor_principal": scope["actor"],
                "session_id": scope["session"], "trace_id": scope["trace"],
                "dsh_run_id": scope["generation"], "agent_run_id": agent_run_id, **identity_fields}
            event_sha256 = acp_binding_sha256(event)
            receipt = {"schema_version": "byq-acp-tool-ingress-receipt.v1",
                "mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                "runtime_boot_id": identity["runtime_boot_id"],
                "native_root_session_id": identity["native_root_session_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "tool_name": tool_name, "agent_run_id": agent_run_id,
                "sequence": sequence, "event_sha256": event_sha256}
            execute(connection, """INSERT INTO agent_acp_tool_ingress_observations
                (mcp_request_id,owner_principal,workspace_id,actor_principal,session_id,trace_id,dsh_run_id,
                 runtime_boot_id,root_run_id,native_root_session_id,native_agent_session_id,
                 native_parent_session_id,origin,depth,agent_run_id,tool_name,arguments_sha256,
                 research_demand_key_sha256,sequence,event_sha256,receipt_json)
                VALUES (:mcp_request_id,:owner,:workspace,:actor,:session,:trace,:generation,
                 :boot,:root,:native_root,:native_agent,:native_parent,:origin,:depth,:agent_run,
                 :tool,:arguments_sha256,:demand_key_sha256,:sequence,:event_sha256,CAST(:receipt AS jsonb))""",
                {"mcp_request_id": request_id, "owner": scope["owner"], "workspace": scope["workspace"],
                 "actor": scope["actor"], "session": scope["session"], "trace": scope["trace"],
                 "generation": scope["generation"], "boot": identity["runtime_boot_id"],
                 "root": identity["root_run_id"], "native_root": identity["native_root_session_id"],
                 "native_agent": identity["native_agent_session_id"],
                 "native_parent": identity["native_parent_session_id"], "origin": identity["origin"],
                 "depth": identity["depth"], "agent_run": agent_run_id, "tool": tool_name,
                 "arguments_sha256": arguments_sha256, "demand_key_sha256": demand_key_sha256, "sequence": sequence,
                 "event_sha256": event_sha256, "receipt": json.dumps(receipt, allow_nan=False)})
            return receipt

    def abort_acp_tool_ingress_before_dispatch(self, payload: object, *, trusted_scope: dict) -> dict:
        """Durably prove an observe request will not dispatch its handler."""
        from .agent_research import AgentConflict, AgentNotFound, AgentUnauthorized

        fields = {"schema_version", "mcp_request_id", "root_run_id", "runtime_boot_id",
                  "native_root_session_id", "native_agent_session_id", "native_parent_session_id",
                  "origin", "depth", "tool_name", "arguments"}
        if (not isinstance(payload, dict) or set(payload) != fields
                or payload.get("schema_version") != "byq-acp-tool-ingress-abort.v1"):
            raise ValueError("exact ACP tool ingress abort request required")
        request_id = payload["mcp_request_id"]
        if not isinstance(request_id, str) or _ACP_REQUEST_ID.fullmatch(request_id) is None:
            raise ValueError("mcp_request_id must be 32 lowercase hexadecimal characters")
        tool_name = payload["tool_name"]
        if (not isinstance(tool_name, str) or _ACP_TOOL_NAME.fullmatch(tool_name) is None
                or tool_name == "byq_agent_run_start"):
            raise ValueError("tool_name must be a non-registration BYQ MCP tool")
        identity = self._normalize_acp_agent_identity({key: payload[key] for key in (
            "root_run_id", "runtime_boot_id", "native_root_session_id", "native_agent_session_id",
            "native_parent_session_id", "origin", "depth")})
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP tool ingress abort does not match trusted runtime scope")
        arguments_sha256, _ = _canonical_acp_arguments(payload["arguments"])
        bootstrap = tool_name in {"byq_health", "byq_agent_roles", "byq_agent_context"}
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
                 "actor": trusted_scope["actor"], "session": trusted_scope["session"],
                 "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}
        identity_fields = {"root_run_id": identity["root_run_id"],
            "runtime_boot_id": identity["runtime_boot_id"],
            "native_root_session_id": identity["native_root_session_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "native_parent_session_id": identity["native_parent_session_id"],
            "origin": identity["origin"], "depth": identity["depth"],
            "tool_name": tool_name, "arguments_sha256": arguments_sha256}

        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
            authority = self._require_current_acp_boot(connection, identity["runtime_boot_id"])
            self._lifecycle_lock(connection, "acp-mcp-request:" + request_id)
            self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
            from .agent_research import _require_local_validation_root_unfenced
            _require_local_validation_root_unfenced(connection, identity["root_run_id"])
            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                              {"root": identity["root_run_id"]})
            if root is None:
                raise AgentNotFound("ACP Backend root not found")
            if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                    scope["owner"], scope["workspace"], scope["session"], scope["trace"]):
                raise AgentUnauthorized("ACP tool ingress abort does not match the exact Backend root scope")
            self._require_judgment_tool_scope(
                connection, identity, trusted_scope, tool_name, payload["arguments"],
                new_dispatch=False)

            prior = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                WHERE mcp_request_id=:id FOR UPDATE""", {"id": request_id})
            expected_prior = {"owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                "actor_principal": scope["actor"], "session_id": scope["session"],
                "trace_id": scope["trace"], "dsh_run_id": scope["generation"], **identity_fields}
            if prior is not None:
                if any(prior.get(key) != value for key, value in expected_prior.items()):
                    raise AgentConflict("ACP tool ingress abort conflicts with the exact request identity")
                if prior["status"] == "pending" and prior.get("settlement_json") is not None:
                    raise AgentConflict("pending ACP tool ingress with a settlement marker cannot be overwritten")
                if self._acp_audit_refusal_marker(prior) is not None:
                    raise AgentConflict("ACP audit validation refusal cannot be overwritten by an abort")
                previous_abort = prior.get("settlement_json")
                if (prior["status"] == "settled" and isinstance(previous_abort, dict)
                        and previous_abort.get("outcome") == "aborted_before_dispatch"):
                    expected_receipt = self._acp_ingress_abort_receipt(prior)
                    if previous_abort != expected_receipt:
                        raise AgentConflict("ACP tool ingress abort receipt is not internally consistent")
                    return previous_abort
                if prior["status"] != "pending":
                    raise AgentConflict("ACP tool ingress is already settled or unknown and cannot be aborted")
                if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                        or root.get("authority_boot_id") != authority["boot_id"]):
                    raise AgentConflict("ACP tool ingress abort root is not active under current authority")
                receipt = self._acp_ingress_abort_receipt(prior)
                execute(connection, """UPDATE agent_acp_tool_ingress_observations
                    SET status='settled',settlement_json=CAST(:settlement AS jsonb),settled_at=CURRENT_TIMESTAMP
                    WHERE mcp_request_id=:id AND status='pending'""",
                    {"settlement": json.dumps(receipt, allow_nan=False), "id": request_id})
                return receipt

            if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                    or root.get("authority_boot_id") != authority["boot_id"]):
                raise AgentConflict("ACP tool ingress abort root is not active under current authority")
            agent_run_id = self._acp_tool_ingress_agent_run(
                connection, identity, scope, tool_name, bootstrap=bootstrap, arguments=payload["arguments"])
            sequence_row = fetch_one(connection, """SELECT GREATEST(
                COALESCE((SELECT MAX(sequence) FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root),0),
                COALESCE((SELECT MAX(sequence) FROM agent_acp_domain_call_observations WHERE root_run_id=:root),0)
                )+1 AS sequence""", {"root": identity["root_run_id"]})
            sequence = sequence_row["sequence"]
            if type(sequence) is not int or not 1 <= sequence < 2**63:
                raise AgentConflict("ACP root ingress evidence sequence is exhausted")
            event = {"sequence": sequence, "owner_principal": scope["owner"],
                "workspace_id": scope["workspace"], "actor_principal": scope["actor"],
                "session_id": scope["session"], "trace_id": scope["trace"],
                "dsh_run_id": scope["generation"], "agent_run_id": agent_run_id,
                **identity_fields}
            event_sha256 = acp_binding_sha256(event)
            observed_receipt = {"schema_version": "byq-acp-tool-ingress-receipt.v1",
                "mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                "runtime_boot_id": identity["runtime_boot_id"],
                "native_root_session_id": identity["native_root_session_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "tool_name": tool_name, "agent_run_id": agent_run_id,
                "sequence": sequence, "event_sha256": event_sha256}
            base = {"schema_version": "byq-acp-tool-ingress-abort-receipt.v1",
                "mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                "runtime_boot_id": identity["runtime_boot_id"],
                "native_root_session_id": identity["native_root_session_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "tool_name": tool_name, "arguments_sha256": arguments_sha256,
                "sequence": sequence, "event_sha256": event_sha256,
                "outcome": "aborted_before_dispatch"}
            receipt = {**base, "abort_sha256": acp_binding_sha256(base)}
            execute(connection, """INSERT INTO agent_acp_tool_ingress_observations
                (mcp_request_id,owner_principal,workspace_id,actor_principal,session_id,trace_id,dsh_run_id,
                 runtime_boot_id,root_run_id,native_root_session_id,native_agent_session_id,
                 native_parent_session_id,origin,depth,agent_run_id,tool_name,arguments_sha256,
                 sequence,event_sha256,status,settlement_json,settled_at,receipt_json)
                VALUES (:mcp_request_id,:owner,:workspace,:actor,:session,:trace,:generation,
                 :boot,:root,:native_root,:native_agent,:native_parent,:origin,:depth,:agent_run,
                 :tool,:arguments_sha256,:sequence,:event_sha256,'settled',CAST(:settlement AS jsonb),
                 CURRENT_TIMESTAMP,CAST(:receipt AS jsonb))""",
                {"mcp_request_id": request_id, "owner": scope["owner"], "workspace": scope["workspace"],
                 "actor": scope["actor"], "session": scope["session"], "trace": scope["trace"],
                 "generation": scope["generation"], "boot": identity["runtime_boot_id"],
                 "root": identity["root_run_id"], "native_root": identity["native_root_session_id"],
                 "native_agent": identity["native_agent_session_id"],
                 "native_parent": identity["native_parent_session_id"], "origin": identity["origin"],
                 "depth": identity["depth"], "agent_run": agent_run_id, "tool": tool_name,
                 "arguments_sha256": arguments_sha256, "sequence": sequence,
                 "event_sha256": event_sha256,
                 "settlement": json.dumps(receipt, allow_nan=False),
                 "receipt": json.dumps(observed_receipt, allow_nan=False)})
            return receipt

    @staticmethod
    def _acp_ingress_abort_receipt(row: dict) -> dict:
        base = {"schema_version": "byq-acp-tool-ingress-abort-receipt.v1",
            "mcp_request_id": row["mcp_request_id"], "root_run_id": row["root_run_id"],
            "runtime_boot_id": row["runtime_boot_id"],
            "native_root_session_id": row["native_root_session_id"],
            "native_agent_session_id": row["native_agent_session_id"],
            "native_parent_session_id": row["native_parent_session_id"],
            "origin": row["origin"], "depth": row["depth"], "tool_name": row["tool_name"],
            "arguments_sha256": row["arguments_sha256"], "sequence": row["sequence"],
            "event_sha256": row["event_sha256"], "outcome": "aborted_before_dispatch"}
        return {**base, "abort_sha256": acp_binding_sha256(base)}

    @staticmethod
    def _acp_audit_refusal_marker(row: dict) -> dict | None:
        """Return an internal audit refusal marker, including malformed markers for fail-closed handling."""
        settlement = row.get("settlement_json")
        if not isinstance(settlement, dict):
            return None
        if settlement.get("schema_version") == _ACP_AUDIT_MARKER_SCHEMA:
            return settlement
        if "audit_validation_refusal_marker" in settlement:
            marker = settlement.get("audit_validation_refusal_marker")
            return marker if isinstance(marker, dict) else {"schema_version": _ACP_AUDIT_MARKER_SCHEMA}
        return None

    @staticmethod
    def _acp_audit_ingress_event_and_receipt(row: dict) -> tuple[dict, dict]:
        event = {"sequence": row["sequence"], "owner_principal": row["owner_principal"],
            "workspace_id": row["workspace_id"], "actor_principal": row["actor_principal"],
            "session_id": row["session_id"], "trace_id": row["trace_id"],
            "dsh_run_id": row["dsh_run_id"], "agent_run_id": row["agent_run_id"],
            "root_run_id": row["root_run_id"], "runtime_boot_id": row["runtime_boot_id"],
            "native_root_session_id": row["native_root_session_id"],
            "native_agent_session_id": row["native_agent_session_id"],
            "native_parent_session_id": row["native_parent_session_id"],
            "origin": row["origin"], "depth": row["depth"],
            "tool_name": row["tool_name"], "arguments_sha256": row["arguments_sha256"]}
        receipt = {"schema_version": "byq-acp-tool-ingress-receipt.v1",
            "mcp_request_id": row["mcp_request_id"], "root_run_id": row["root_run_id"],
            "runtime_boot_id": row["runtime_boot_id"],
            "native_root_session_id": row["native_root_session_id"],
            "native_agent_session_id": row["native_agent_session_id"],
            "native_parent_session_id": row["native_parent_session_id"],
            "origin": row["origin"], "depth": row["depth"],
            "tool_name": row["tool_name"], "agent_run_id": row["agent_run_id"],
            "sequence": row["sequence"], "event_sha256": row["event_sha256"]}
        return event, receipt

    def _verify_acp_audit_validation_refusal(self, receipt: object, row: dict) -> tuple[dict, dict]:
        """Verify a deterministic no-insert receipt against its immutable locked ingress marker."""
        from .agent_research import AgentConflict

        marker = self._acp_audit_refusal_marker(row)
        marker_fields = {"schema_version", "refusal_receipt", "marker_sha256"}
        if not isinstance(marker, dict) or set(marker) != marker_fields:
            raise AgentConflict("ACP audit validation refusal has no exact persisted marker")
        marker_base = {key: value for key, value in marker.items() if key != "marker_sha256"}
        if (marker.get("schema_version") != _ACP_AUDIT_MARKER_SCHEMA
                or not isinstance(marker.get("marker_sha256"), str)
                or _ACP_SHA256.fullmatch(marker["marker_sha256"]) is None
                or acp_binding_sha256(marker_base) != marker["marker_sha256"]):
            raise AgentConflict("ACP audit validation refusal marker is invalid")

        fields = {"schema_version", "mcp_request_id", "owner_principal", "workspace_id",
            "actor_principal", "session_id", "trace_id", "dsh_run_id", "root_run_id",
            "runtime_boot_id", "native_root_session_id", "native_agent_session_id",
            "native_parent_session_id", "origin", "depth", "agent_run_id", "tool_name",
            "arguments_sha256", "sequence", "event_sha256", "reason", "outcome", "receipt_sha256"}
        if not isinstance(receipt, dict) or set(receipt) != fields:
            raise AgentConflict("ACP audit validation refusal is not a closed exact object")
        expected = {"schema_version": _ACP_AUDIT_REFUSAL_SCHEMA,
            "mcp_request_id": row["mcp_request_id"], "owner_principal": row["owner_principal"],
            "workspace_id": row["workspace_id"], "actor_principal": row["actor_principal"],
            "session_id": row["session_id"], "trace_id": row["trace_id"],
            "dsh_run_id": row["dsh_run_id"], "root_run_id": row["root_run_id"],
            "runtime_boot_id": row["runtime_boot_id"],
            "native_root_session_id": row["native_root_session_id"],
            "native_agent_session_id": row["native_agent_session_id"],
            "native_parent_session_id": row["native_parent_session_id"],
            "origin": row["origin"], "depth": row["depth"], "agent_run_id": row["agent_run_id"],
            "tool_name": "byq_agent_audit", "arguments_sha256": row["arguments_sha256"],
            "sequence": row["sequence"], "event_sha256": row["event_sha256"],
            "outcome": "denied"}
        if (row.get("tool_name") != "byq_agent_audit" or not row.get("agent_run_id")
                or any(receipt.get(key) != value for key, value in expected.items())
                or receipt.get("reason") not in {"invalid_audit_payload", "invalid_audit_detail"}
                or type(receipt.get("sequence")) is not int
                or not isinstance(receipt.get("arguments_sha256"), str)
                or _ACP_SHA256.fullmatch(receipt["arguments_sha256"]) is None
                or not isinstance(receipt.get("event_sha256"), str)
                or _ACP_SHA256.fullmatch(receipt["event_sha256"]) is None
                or not isinstance(receipt.get("receipt_sha256"), str)
                or _ACP_SHA256.fullmatch(receipt["receipt_sha256"]) is None):
            raise AgentConflict("ACP audit validation refusal does not match its exact ingress")

        event, observed_receipt = self._acp_audit_ingress_event_and_receipt(row)
        receipt_base = {key: value for key, value in receipt.items() if key != "receipt_sha256"}
        if (acp_binding_sha256(event) != row["event_sha256"]
                or row.get("receipt_json") != observed_receipt
                or receipt.get("receipt_sha256") != acp_binding_sha256(receipt_base)
                or marker.get("refusal_receipt") != receipt):
            raise AgentConflict("ACP audit validation refusal hash or persisted proof is invalid")
        return receipt, marker

    @staticmethod
    def _public_acp_tool_ingress_settlement(settlement: dict) -> dict:
        """Keep the pre-insert proof private while preserving the existing wire projection."""
        return {key: value for key, value in settlement.items()
                if key not in {"audit_validation_refusal_marker", "fund_demand_refusal_marker"}}

    def _verify_acp_authorization_denial_receipt(self, connection, receipt: object,
                                                ingress: dict) -> dict:
        """Verify a role-denial receipt against its exact ingress and durable audit row."""
        from .agent_research import AgentConflict

        fields = {"schema_version", "mcp_request_id", "root_run_id", "runtime_boot_id",
            "native_agent_session_id", "agent_run_id", "tool_name", "arguments_sha256",
            "event_sha256", "reason", "outcome", "audit_id", "receipt_sha256"}
        if not isinstance(receipt, dict) or set(receipt) != fields:
            raise AgentConflict("ACP authorization denial receipt is not a closed exact object")
        expected = {"schema_version": "byq-acp-authorization-denial-receipt.v1",
            "mcp_request_id": ingress["mcp_request_id"], "root_run_id": ingress["root_run_id"],
            "runtime_boot_id": ingress["runtime_boot_id"],
            "native_agent_session_id": ingress["native_agent_session_id"],
            "agent_run_id": ingress["agent_run_id"], "tool_name": "byq_agent_authorize",
            "arguments_sha256": ingress["arguments_sha256"], "event_sha256": ingress["event_sha256"],
            "reason": "role_tool_not_allowed", "outcome": "denied"}
        if (not expected["agent_run_id"]
                or any(receipt.get(key) != value for key, value in expected.items())
                or not isinstance(receipt.get("audit_id"), str)
                or re.fullmatch(r"agent_audit_[0-9a-f]{32}", receipt["audit_id"]) is None
                or not isinstance(receipt.get("receipt_sha256"), str)
                or _ACP_SHA256.fullmatch(receipt["receipt_sha256"]) is None):
            raise AgentConflict("ACP authorization denial receipt does not match its exact ingress")
        expected_hash = acp_binding_sha256({key: value for key, value in receipt.items()
            if key != "receipt_sha256"})
        if receipt["receipt_sha256"] != expected_hash:
            raise AgentConflict("ACP authorization denial receipt hash is invalid")
        audit = fetch_one(connection, """SELECT * FROM agent_audit
            WHERE audit_id=:audit_id FOR SHARE""", {"audit_id": receipt["audit_id"]})
        if audit is None:
            raise AgentConflict("ACP authorization denial audit is not durable")
        detail = audit.get("detail_json") or {}
        binding = detail.get("acp_control") if isinstance(detail, dict) else None
        binding_expected = {key: expected[key] for key in (
            "mcp_request_id", "root_run_id", "runtime_boot_id", "native_agent_session_id",
            "agent_run_id", "tool_name", "arguments_sha256", "event_sha256")}
        result = binding.get("result") if isinstance(binding, dict) else None
        if (audit["run_id"] != ingress["agent_run_id"]
                or audit["owner_principal"] != ingress["owner_principal"]
                or audit["actor_principal"] != ingress["actor_principal"]
                or audit["outcome"] != "denied"
                or audit["action"] != (result.get("action") if isinstance(result, dict) else None)
                or detail.get("reason") != "role_tool_not_allowed"
                or not isinstance(binding, dict)
                or any(binding.get(key) != value for key, value in binding_expected.items())
                or binding.get("refusal_receipt") != receipt
                or not isinstance(result, dict)
                or result.get("authorized") is not False
                or result.get("decision") != "denied"):
            raise AgentConflict("ACP authorization denial audit does not bind the exact receipt")
        return receipt

    def settle_acp_tool_ingress(self, payload: object, *, trusted_scope: dict) -> dict:
        """Close one exact MCP dispatch receipt without classifying business success."""
        from .agent_research import AgentConflict, AgentNotFound, AgentUnauthorized, _runtime_boot_id

        fields = {"schema_version", "mcp_request_id", "root_run_id", "runtime_boot_id",
                  "native_root_session_id", "native_agent_session_id", "native_parent_session_id",
                  "origin", "depth", "tool_name", "sequence", "event_sha256", "outcome"}
        if not isinstance(payload, dict) or payload.get("schema_version") != "byq-acp-tool-ingress-settle.v1":
            raise ValueError("exact ACP tool ingress settlement required")
        outcome = payload.get("outcome")
        expected_fields = fields | ({"refusal_receipt"} if outcome == "denied" else set())
        versions = {}
        version_tools = {
            "index_data_version": _INDEX_HISTORY_TOOL, "fund_data_version": _FUND_NAV_TOOL,
            "industry_data_version": _INDUSTRY_RESEARCH_TOOL, "macro_data_version": MACRO_TOOL,
            "series_data_version": SERIES_TOOL,
        }
        for key, version_tool in version_tools.items():
            if key in payload:
                version = payload[key]
                if (payload.get("tool_name") != version_tool or outcome != "settled"
                        or not isinstance(version, str) or _ACP_SHA256.fullmatch(version) is None):
                    raise ValueError("data version requires its corresponding settled market read")
                versions[key] = version
        expected_fields.update(versions)
        if set(payload) != expected_fields:
            raise ValueError("exact ACP tool ingress settlement required")
        request_id = payload["mcp_request_id"]
        if not isinstance(request_id, str) or _ACP_REQUEST_ID.fullmatch(request_id) is None:
            raise ValueError("mcp_request_id must be 32 lowercase hexadecimal characters")
        identity = self._normalize_acp_agent_identity({key: payload[key] for key in (
            "root_run_id", "runtime_boot_id", "native_root_session_id", "native_agent_session_id",
            "native_parent_session_id", "origin", "depth")})
        tool_name = payload["tool_name"]
        if not isinstance(tool_name, str) or _ACP_TOOL_NAME.fullmatch(tool_name) is None:
            raise ValueError("tool_name must be a bounded BYQ MCP tool name")
        sequence = payload["sequence"]
        if type(sequence) is not int or not 1 <= sequence < 2**63:
            raise ValueError("sequence must be a positive signed 64-bit integer")
        event_sha256 = payload["event_sha256"]
        if not isinstance(event_sha256, str) or _ACP_SHA256.fullmatch(event_sha256) is None:
            raise ValueError("event_sha256 must be 64 lowercase hexadecimal characters")
        if outcome not in {"settled", "unknown", "denied"}:
            raise ValueError("ACP tool ingress outcome must be settled, denied, or unknown")
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP tool ingress settlement does not match trusted runtime scope")
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
                 "actor": trusted_scope["actor"], "session": trusted_scope["session"],
                 "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}
        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
            self._require_current_acp_boot(connection, identity["runtime_boot_id"])
            self._lifecycle_lock(connection, "acp-mcp-request:" + request_id)
            self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
            from .agent_research import _require_local_validation_root_unfenced
            _require_local_validation_root_unfenced(connection, identity["root_run_id"])
            self._require_judgment_tool_scope(
                connection, identity, trusted_scope, tool_name, None, new_dispatch=False)
            row = fetch_one(connection, """SELECT * FROM agent_acp_tool_ingress_observations
                WHERE mcp_request_id=:id FOR UPDATE""", {"id": request_id})
            if row is None:
                raise AgentNotFound("ACP tool ingress receipt not found")
            expected = {"owner_principal": scope["owner"], "workspace_id": scope["workspace"],
                "actor_principal": scope["actor"], "session_id": scope["session"],
                "trace_id": scope["trace"], "dsh_run_id": scope["generation"],
                "runtime_boot_id": identity["runtime_boot_id"], "root_run_id": identity["root_run_id"],
                "native_root_session_id": identity["native_root_session_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "native_parent_session_id": identity["native_parent_session_id"],
                "origin": identity["origin"], "depth": identity["depth"],
                "tool_name": tool_name, "sequence": sequence, "event_sha256": event_sha256}
            if any(row.get(key) != value for key, value in expected.items()):
                raise AgentConflict("ACP tool ingress settlement does not match the exact receipt")
            if row["status"] == "unknown" and outcome == "denied":
                raise AgentConflict("unknown ACP tool ingress cannot be rewritten as a known denial")
            from .fund_demand_refusal import _MARKER as fund_marker_key, _validate_marker as verify_fund_marker
            stored = row.get("settlement_json")
            fund_marker = stored.get(fund_marker_key) if isinstance(stored, dict) else None
            if isinstance(stored, dict) and fund_marker_key in stored:
                verify_fund_marker(row, fund_marker)
                if outcome == "denied":
                    raise AgentConflict("fund preparation refusal cannot use another denial type")
            audit_marker = self._acp_audit_refusal_marker(row)
            if audit_marker is not None:
                stored_refusal = (audit_marker.get("refusal_receipt")
                                  if isinstance(audit_marker, dict) else None)
                _, audit_marker = self._verify_acp_audit_validation_refusal(stored_refusal, row)
            denial_receipt = None
            if outcome == "denied":
                if tool_name == "byq_agent_authorize":
                    denial_receipt = self._verify_acp_authorization_denial_receipt(
                        connection, payload["refusal_receipt"], row)
                elif tool_name == "byq_agent_audit":
                    denial_receipt, audit_marker = self._verify_acp_audit_validation_refusal(
                        payload["refusal_receipt"], row)
                else:
                    raise AgentConflict("known denial settlement is limited to exact ACP refusals")
            elif audit_marker is not None and row["status"] == "pending" and outcome != "unknown":
                raise AgentConflict("ACP audit validation refusal cannot be settled as a success")
            if row["status"] in {"settled", "unknown"}:
                if (row["status"] != ("settled" if outcome == "denied" else outcome)
                        or row["settlement_json"] is None
                        or row["settlement_json"].get("outcome") != outcome
                        or any(row["settlement_json"].get(key) != versions.get(key)
                               for key in version_tools)
                        or (outcome == "denied" and row["settlement_json"].get("refusal_receipt_sha256")
                            != denial_receipt["receipt_sha256"])):
                    raise AgentConflict("ACP tool ingress settlement outcome is already fixed")
                return self._public_acp_tool_ingress_settlement(row["settlement_json"])
            root = fetch_one(connection, """SELECT status,authority_status,authority_boot_id
                FROM agent_runtime_turns WHERE root_run_id=:root""", {"root": identity["root_run_id"]})
            if (root is None or root["status"] != "active" or root["authority_status"] != "active"
                    or root["authority_boot_id"] != identity["runtime_boot_id"]):
                raise AgentConflict("ACP tool ingress cannot settle after root authority closes")
            settlement_payload = {"mcp_request_id": request_id,
                "root_run_id": identity["root_run_id"], "runtime_boot_id": identity["runtime_boot_id"],
                "native_agent_session_id": identity["native_agent_session_id"], "tool_name": tool_name,
                "sequence": sequence, "event_sha256": event_sha256, "outcome": outcome}
            if denial_receipt is not None:
                settlement_payload["refusal_receipt_sha256"] = denial_receipt["receipt_sha256"]
            settlement_payload.update(versions)
            settlement_sha256 = acp_binding_sha256(settlement_payload)
            receipt = {"schema_version": "byq-acp-tool-ingress-settle-receipt.v1",
                "mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                "runtime_boot_id": identity["runtime_boot_id"],
                "native_agent_session_id": identity["native_agent_session_id"],
                "tool_name": tool_name, "sequence": sequence, "event_sha256": event_sha256,
                "outcome": outcome, "settlement_sha256": settlement_sha256}
            if denial_receipt is not None:
                receipt["refusal_receipt_sha256"] = denial_receipt["receipt_sha256"]
            receipt.update(versions)
            stored_status = "settled" if outcome == "denied" else outcome
            stored_receipt = {**receipt}
            if audit_marker is not None:
                stored_receipt["audit_validation_refusal_marker"] = audit_marker
            if fund_marker is not None:
                stored_receipt[fund_marker_key] = fund_marker
            execute(connection, """UPDATE agent_acp_tool_ingress_observations
                SET status=:status,settlement_json=CAST(:settlement AS jsonb),settled_at=CURRENT_TIMESTAMP
                WHERE mcp_request_id=:id AND status='pending'""",
                {"status": stored_status, "settlement": json.dumps(stored_receipt, allow_nan=False), "id": request_id})
            return receipt

    def _acp_terminal_evidence_snapshot(self, connection, root_run_id: str) -> dict[str, object]:
        """Freeze the shared ingress cursor and raw-free unknown claim summary under the root lock."""
        from .agent_research import (
            AgentConflict, _historical_ingress_rows_sha256,
            _historical_reconciliation_row,
        )

        events = execute(connection, """SELECT sequence,event_sha256,event_kind,status,outcome,settlement_sha256 FROM (
                SELECT sequence,event_sha256,'domain_call'::text AS event_kind,
                    'observed'::text AS status,NULL::text AS outcome,NULL::text AS settlement_sha256
                FROM agent_acp_domain_call_observations WHERE root_run_id=:root
                UNION ALL
                SELECT sequence,event_sha256,'tool_ingress'::text AS event_kind,status,
                    settlement_json->>'outcome' AS outcome,
                    COALESCE(settlement_json->>'settlement_sha256',settlement_json->>'abort_sha256')
                        AS settlement_sha256
                FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root
            ) evidence ORDER BY sequence""", {"root": root_run_id})
        if any(row["sequence"] != index for index, row in enumerate(events, 1)):
            raise AgentConflict("ACP root ingress evidence cursor is not contiguous")
        ingress_sequence = len(events)
        ingress_sha256 = acp_binding_sha256({"schema_version": "byq-acp-root-ingress-cursor.v1",
            "root_run_id": root_run_id, "sequence": ingress_sequence,
            "events": [{"sequence": row["sequence"], "event_sha256": row["event_sha256"],
                        "kind": row["event_kind"], "status": row["status"],
                        "outcome": row["outcome"], "settlement_sha256": row["settlement_sha256"]}
                       for row in events]})
        claims = execute(connection, """SELECT claim_id,task_id,action,idempotency_key,request_sha256,
                    input_sha256,agent_run_id,evidence_sequence,status
                FROM agent_domain_call_claims WHERE root_run_id=:root AND status IN ('claimed','executing')
                ORDER BY claim_id""", {"root": root_run_id})
        unknown_claims = [{"claim_id": row["claim_id"], "task_id": row["task_id"],
            "action": row["action"], "idempotency_key_sha256": hashlib.sha256(
                row["idempotency_key"].encode("utf-8")).hexdigest(),
            "request_sha256": row["request_sha256"], "input_sha256": row["input_sha256"],
            "agent_run_id": row["agent_run_id"], "evidence_sequence": row["evidence_sequence"],
            "status": row["status"]} for row in claims]
        reconciliation_row = _historical_reconciliation_row(connection, root_run_id)
        if reconciliation_row is not None:
            reconciliation = reconciliation_row["detail_json"]["acp_control"]
            ingress_rows, _unknown_rows = _historical_audit_unknown_coverage(
                connection, root_run_id, reconciliation)
            ingress_sha256 = acp_binding_sha256({
                "schema_version": "byq-acp-root-ingress-reconciliation-snapshot.v1",
                "root_run_id": root_run_id,
                "sequence": ingress_sequence,
                "original_cursor_sha256": ingress_sha256,
                "original_ingress_rows_sha256": _historical_ingress_rows_sha256(ingress_rows),
                "audit_unknown_count": reconciliation["unknown_count"],
                "audit_unknown_disposition": reconciliation["unknown_disposition"],
                "reconciliation_receipt_sha256": reconciliation["receipt_sha256"],
            })
        from .readonly_market_reconciliation import readonly_market_reconciliation_row, readonly_unknown_coverage
        readonly_row = readonly_market_reconciliation_row(connection, root_run_id)
        if readonly_row is not None:
            reconciliation = readonly_row["receipt"]
            readonly_unknown_coverage(connection, root_run_id, reconciliation)
            ingress_sha256 = acp_binding_sha256({
                "schema_version": "byq-acp-readonly-ingress-reconciliation-snapshot.v1",
                "root_run_id": root_run_id, "sequence": ingress_sequence,
                "original_cursor_sha256": ingress_sha256,
                "original_ingress_rows_sha256": reconciliation["original_ingress_rows_sha256"],
                "readonly_unknown_count": reconciliation["unknown_count"],
                "readonly_unknown_disposition": reconciliation["unknown_disposition"],
                "reconciliation_receipt_sha256": reconciliation["receipt_sha256"],
            })
        return {"terminal_acp_ingress_sequence": ingress_sequence,
            "terminal_acp_ingress_sha256": ingress_sha256,
            "terminal_unknown_claim_count": len(unknown_claims),
            "terminal_unknown_claims_sha256": acp_binding_sha256({
                "schema_version": "byq-acp-unknown-claims.v1", "root_run_id": root_run_id,
                "claims": unknown_claims})}

    def observe_acp_domain_call(self, payload: object, *, trusted_scope: dict) -> dict:
        from .agent_research import AgentConflict, AgentNotFound, AgentUnauthorized, _runtime_boot_id

        fields = {"schema_version", "mcp_request_id", "root_run_id", "runtime_boot_id",
                  "native_agent_session_id", "action", "arguments"}
        if (not isinstance(payload, dict) or set(payload) != fields
                or payload.get("schema_version") != "byq-acp-domain-call-observe.v1"):
            raise ValueError("exact ACP domain call observation required")
        request_id = payload["mcp_request_id"]
        if not isinstance(request_id, str) or _ACP_REQUEST_ID.fullmatch(request_id) is None:
            raise ValueError("mcp_request_id must be 32 lowercase hexadecimal characters")
        if (not isinstance(payload["root_run_id"], str)
                or _ACP_ROOT_ID.fullmatch(payload["root_run_id"]) is None):
            raise ValueError("root_run_id must be 32 lowercase hexadecimal characters")
        identity = {"root_run_id": payload["root_run_id"],
                    "runtime_boot_id": _runtime_boot_id(payload["runtime_boot_id"]),
                    "native_agent_session_id": _acp_session_id(payload["native_agent_session_id"],
                                                                "native_agent_session_id")}
        if (identity["root_run_id"] != trusted_scope["root"]
                or identity["runtime_boot_id"] != trusted_scope["boot_id"]):
            raise AgentUnauthorized("ACP observation body does not match trusted runtime scope")
        arguments = payload["arguments"]
        evidence = request_evidence(payload["action"], arguments, trace_id=trusted_scope["trace"])
        scope = {"owner": trusted_scope["owner"], "workspace": trusted_scope["workspace"],
                 "actor": trusted_scope["actor"], "session": trusted_scope["session"],
                 "trace": trusted_scope["trace"], "generation": trusted_scope["generation"]}
        context = {"owner": scope["owner"], "workspace": scope["workspace"],
                   "session": scope["session"], "trace": scope["trace"],
                   "root": identity["root_run_id"], "boot_id": identity["runtime_boot_id"]}
        replay_identity = {"mcp_request_id": request_id, "owner_principal": scope["owner"],
            "workspace_id": scope["workspace"], "actor_principal": scope["actor"],
            "session_id": scope["session"], "trace_id": scope["trace"],
            "dsh_run_id": scope["generation"], "runtime_boot_id": identity["runtime_boot_id"],
            "root_run_id": identity["root_run_id"],
            "native_agent_session_id": identity["native_agent_session_id"],
            "agent_run_id": evidence["agent_run_id"], "task_id": evidence["task_id"],
            "action": evidence["action"], "idempotency_key": evidence["idempotency_key"],
            "request_sha256": evidence["request_sha256"], "input_sha256": evidence["input_sha256"]}
        with self._transaction() as connection:
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, scope["owner"], scope["workspace"])
            self._lifecycle_lock(connection, "root:" + identity["root_run_id"])
            from .agent_research import _require_local_validation_root_unfenced
            _require_local_validation_root_unfenced(connection, identity["root_run_id"])
            authority = self._require_current_acp_boot(connection, identity["runtime_boot_id"])
            prior = fetch_one(connection, "SELECT * FROM agent_acp_domain_call_observations WHERE mcp_request_id=:id",
                              {"id": request_id})
            if prior is not None:
                if any(prior.get(key) != value for key, value in replay_identity.items()):
                    raise AgentConflict("ACP MCP request id was reused for changed input or identity")
                binding = fetch_one(connection, """SELECT status FROM agent_acp_native_agent_registrations
                    WHERE root_run_id=:root AND native_agent_session_id=:native_agent AND agent_run_id=:run""",
                    {"root": identity["root_run_id"], "native_agent": identity["native_agent_session_id"],
                     "run": evidence["agent_run_id"]})
                if binding is None or binding["status"] != "bound":
                    raise AgentConflict("exact ACP observation no longer has its durable Agent binding")
                return prior["receipt_json"]

            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                              {"root": identity["root_run_id"]})
            if root is None:
                raise AgentNotFound("ACP Backend root not found")
            if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                    scope["owner"], scope["workspace"], scope["session"], scope["trace"]):
                raise AgentUnauthorized("ACP observation does not match the exact Backend root scope")
            if (root["status"] != "active" or root.get("authority_status", "active") != "active"
                    or root.get("authority_boot_id") != authority["boot_id"]):
                raise AgentConflict("ACP observation root is not active under current Backend authority")
            binding = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND native_agent_session_id=:native_agent FOR SHARE""",
                {"root": identity["root_run_id"], "native_agent": identity["native_agent_session_id"]})
            root_binding = fetch_one(connection, """SELECT * FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND origin='root' FOR SHARE""",
                {"root": identity["root_run_id"]})
            if (binding is None or binding["status"] != "bound"
                    or binding["runtime_boot_id"] != identity["runtime_boot_id"]
                    or root_binding is None or root_binding["status"] != "bound"
                    or root_binding["native_agent_session_id"] != root_binding["native_root_session_id"]
                    or binding["native_root_session_id"] != root_binding["native_root_session_id"]
                    or binding["agent_run_id"] != evidence["agent_run_id"]):
                raise AgentConflict("ACP observation requires the exact bound native AgentRun")
            self._domain_identity(connection, {**evidence, "generation": scope["generation"]},
                                  context, active=True)

            self._lifecycle_lock(connection, "domain-call-session:" + scope["session"])
            sequence_row = fetch_one(connection, """SELECT GREATEST(
                COALESCE((SELECT MAX(sequence) FROM agent_acp_tool_ingress_observations WHERE root_run_id=:root),0),
                COALESCE((SELECT MAX(sequence) FROM agent_acp_domain_call_observations WHERE root_run_id=:root),0)
                )+1 AS sequence""",
                {"root": identity["root_run_id"]})
            evidence_sequence_row = fetch_one(connection, """SELECT COALESCE(MAX(sequence),0)+1 AS sequence
                FROM agent_domain_call_evidence WHERE owner_principal=:owner
                  AND workspace_id=:workspace AND session_id=:session""",
                {"owner": scope["owner"], "workspace": scope["workspace"], "session": scope["session"]})
            sequence, evidence_sequence = sequence_row["sequence"], evidence_sequence_row["sequence"]
            if (type(sequence) is not int or not 1 <= sequence < 2**63
                    or type(evidence_sequence) is not int or not 1 <= evidence_sequence < 2**63):
                raise AgentConflict("ACP observation sequence is exhausted")
            stored_evidence = {"schema_version": "domain-call-observed.v1", "sequence": evidence_sequence,
                "root_run_id": identity["root_run_id"], "generation": scope["generation"],
                "call_id": "acp-" + request_id, **evidence}
            stored_receipt = call_evidence_receipt(stored_evidence)
            event = {**replay_identity, "sequence": sequence,
                     "evidence_sequence": evidence_sequence}
            event_sha256 = acp_binding_sha256(event)
            receipt = {"schema_version": "byq-acp-domain-call-observation-receipt.v1",
                "mcp_request_id": request_id, "root_run_id": identity["root_run_id"],
                "sequence": sequence, "event_sha256": event_sha256}
            execute(connection, """INSERT INTO agent_domain_call_evidence
                (owner_principal,workspace_id,session_id,trace_id,sequence,root_run_id,generation,agent_run_id,
                 task_id,action,idempotency_key,request_sha256,input_sha256,evidence_json,receipt_json)
                VALUES (:owner,:workspace,:session,:trace,:sequence,:root,:generation,:agent_run_id,
                 :task_id,:action,:idempotency_key,:request_sha256,:input_sha256,
                 CAST(:evidence AS jsonb),CAST(:stored_receipt AS jsonb))""",
                {**evidence, "owner": scope["owner"], "workspace": scope["workspace"],
                 "session": scope["session"], "trace": scope["trace"], "sequence": evidence_sequence,
                 "root": identity["root_run_id"], "generation": scope["generation"],
                 "evidence": json.dumps(stored_evidence, allow_nan=False),
                 "stored_receipt": json.dumps(stored_receipt, allow_nan=False)})
            execute(connection, """INSERT INTO agent_acp_domain_call_observations
                (mcp_request_id,owner_principal,workspace_id,actor_principal,session_id,trace_id,dsh_run_id,
                 runtime_boot_id,root_run_id,native_agent_session_id,sequence,evidence_sequence,agent_run_id,
                 task_id,action,idempotency_key,request_sha256,input_sha256,event_sha256,receipt_json)
                VALUES (:mcp_request_id,:owner_principal,:workspace_id,:actor_principal,:session_id,:trace_id,
                 :dsh_run_id,:runtime_boot_id,:root_run_id,:native_agent_session_id,:sequence,:evidence_sequence,
                 :agent_run_id,:task_id,:action,:idempotency_key,:request_sha256,:input_sha256,:event_sha256,
                 CAST(:receipt AS jsonb))""",
                {**replay_identity, "sequence": sequence, "evidence_sequence": evidence_sequence,
                 "event_sha256": event_sha256, "receipt": json.dumps(receipt, allow_nan=False)})
            return receipt

    def get_acp_domain_call_observation(self, *, mcp_request_id: object,
                                        trusted_scope: dict) -> dict:
        from .agent_research import AgentNotFound

        if not isinstance(mcp_request_id, str) or _ACP_REQUEST_ID.fullmatch(mcp_request_id) is None:
            raise ValueError("mcp_request_id must be 32 lowercase hexadecimal characters")
        row = self._fetch_one("SELECT * FROM agent_acp_domain_call_observations WHERE mcp_request_id=:id",
                              {"id": mcp_request_id})
        if row is None or any(row.get(field) != value for field, value in {
                "owner_principal": trusted_scope["owner"], "workspace_id": trusted_scope["workspace"],
                "actor_principal": trusted_scope["actor"], "session_id": trusted_scope["session"],
                "trace_id": trusted_scope["trace"], "dsh_run_id": trusted_scope["generation"],
                "runtime_boot_id": trusted_scope["boot_id"], "root_run_id": trusted_scope["root"]}.items()):
            raise AgentNotFound("ACP observation receipt not found")
        return row["receipt_json"]

    def _domain_identity(self, connection, evidence, context, *, active):
        from .agent_research import AgentConflict, AgentUnauthorized, _ALL_ROLE_BY_ID

        self._lifecycle_lock(connection, "runtime-authority:current")
        self._require_lifecycle_workspace(connection, context["owner"], context["workspace"])
        self._lifecycle_lock(connection, "root:" + context["root"])
        from .agent_research import _require_local_validation_root_unfenced
        _require_local_validation_root_unfenced(connection, context["root"])
        root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root", context)
        if root is None:
            raise AgentConflict("runtime root binding is not yet confirmed")
        if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                context["owner"], context["workspace"], context["session"], context["trace"]):
            raise AgentUnauthorized("private call does not match its runtime root")
        run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run FOR SHARE", {"run": evidence["agent_run_id"]})
        if run is None or any(run[field] != expected for field, expected in {
                "owner_principal": context["owner"], "workspace_id": context["workspace"],
                "actor_principal": "byq-product-agent-" + context["session"], "session_id": context["session"],
                "trace_id": context["trace"], "root_run_id": context["root"], "dsh_run_id": evidence["generation"],
        }.items()):
            raise AgentUnauthorized("private call does not match its registered agent")
        role = _ALL_ROLE_BY_ID.get(run["role_id"])
        if role is None or evidence["action"] not in role.allowed_tools:
            raise AgentUnauthorized("private call action is outside the registered role")
        task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id=:task FOR SHARE", {"task": evidence["task_id"]})
        conversation = fetch_one(connection, "SELECT * FROM product_conversations WHERE runtime_session_id=:session FOR SHARE", context)
        if (conversation is None or task is None
                or (task["owner_principal"], task.get("workspace_id"), task.get("conversation_id")) != (
                    context["owner"], context["workspace"], conversation["conversation_id"])
                or (conversation["owner_principal"], conversation["workspace_id"], conversation["trace_id"]) != (
                    context["owner"], context["workspace"], context["trace"])):
            raise AgentUnauthorized("private call does not match the original conversation task")
        if active and (root["status"] != "active" or run["status"] != "active"
                       or root.get("authority_status", "active") != "active"
                       or run.get("authority_status", "active") != "active"
                       or task["status"] in {"cancelled", "failed", "completed"} or conversation["status"] != "active"):
            raise AgentConflict("domain call execution authority is no longer active")
        if active and run["parent_run_id"] and fetch_one(connection, """
                SELECT 1 FROM agent_acp_native_agent_registrations
                WHERE root_run_id=:root AND agent_run_id=:run AND origin='subagent'""",
                {"root": context["root"], "run": run["run_id"]}):
            # Domain observation and execution have a separate proof path.
            from .acp_task_access import require_task
            require_task(connection, run["run_id"], context["boot_id"], evidence["action"], evidence)
        if active:
            authority = self._require_current_runtime_boot(connection, context.get("boot_id"))
            if authority is not None and (
                    root.get("authority_boot_id") != authority["boot_id"]
                    or run.get("authority_boot_id") != authority["boot_id"]):
                raise AgentConflict("domain call belongs to a superseded runtime boot")
        return conversation["conversation_id"]

    def claim_domain_call(self, action, payload, *, trusted_owner, trusted_workspace,
                          trusted_session_id, trusted_trace_id, trusted_generation, trusted_root,
                          trusted_boot_id=None, trusted_acp_observation_id=None):
        """Persist the idempotent claim before validation; proof arrival never executes."""
        from .agent_research import AgentConflict, _principal, _trace
        value = request_evidence(action, payload, trace_id=trusted_trace_id)
        # Reuse the closed proof identity validator, not a model-provided root.
        validate_call_evidence({**value, "schema_version": "domain-call-observed.v1", "sequence": 1,
            "root_run_id": trusted_root, "generation": trusted_generation, "call_id": "request"})
        if trusted_boot_id is not None:
            from .agent_research import _runtime_boot_id
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
        context = {"owner": _principal(trusted_owner, field="owner_principal"),
            "workspace": _trace(trusted_workspace, field="workspace_id"),
            "session": _trace(trusted_session_id, field="session_id"), "trace": trusted_trace_id,
            "root": trusted_root, "boot_id": trusted_boot_id}
        scope = {**value, **context}
        acp_observation_id = None
        with self._transaction() as connection:
            # No proof means no claim and no execution, including when the
            # root/registration delivery itself is still pending. Do not turn
            # that ordering window into an ambiguous domain-write conflict.
            self._lifecycle_lock(connection, "runtime-authority:current")
            self._require_lifecycle_workspace(connection, context["owner"], context["workspace"])
            self._lifecycle_lock(connection, "root:" + context["root"])
            acp_marker = fetch_one(connection, """SELECT native_agent_session_id,status
                FROM agent_acp_native_agent_registrations WHERE root_run_id=:root
                ORDER BY native_agent_session_id LIMIT 1""", {"root": context["root"]})
            if acp_marker is not None:
                if not isinstance(trusted_acp_observation_id, str) or _ACP_REQUEST_ID.fullmatch(
                        trusted_acp_observation_id) is None:
                    raise AgentConflict("ACP domain call requires its exact Backend observation receipt")
                observation = fetch_one(connection, """SELECT * FROM agent_acp_domain_call_observations
                    WHERE mcp_request_id=:id""", {"id": trusted_acp_observation_id})
                expected_observation = {
                    "owner_principal": context["owner"], "workspace_id": context["workspace"],
                    "actor_principal": "byq-product-agent-" + context["session"],
                    "session_id": context["session"], "trace_id": context["trace"],
                    "dsh_run_id": trusted_generation, "runtime_boot_id": trusted_boot_id,
                    "root_run_id": context["root"], "agent_run_id": value["agent_run_id"],
                    "task_id": value["task_id"], "action": value["action"],
                    "idempotency_key": value["idempotency_key"],
                    "request_sha256": value["request_sha256"], "input_sha256": value["input_sha256"],
                }
                if observation is None or any(observation.get(key) != expected
                        for key, expected in expected_observation.items()):
                    raise AgentConflict("ACP observation receipt does not match this exact domain call")
                binding = fetch_one(connection, """SELECT status,runtime_boot_id,agent_run_id
                    FROM agent_acp_native_agent_registrations WHERE root_run_id=:root
                      AND native_agent_session_id=:native_agent""",
                    {"root": context["root"], "native_agent": observation["native_agent_session_id"]})
                if (binding is None or binding["status"] != "bound"
                        or binding["runtime_boot_id"] != trusted_boot_id
                        or binding["agent_run_id"] != value["agent_run_id"]):
                    raise AgentConflict("ACP observation does not have a bound native AgentRun")
                acp_observation_id = trusted_acp_observation_id
                proof = fetch_one(connection, """SELECT * FROM agent_domain_call_evidence
                    WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session
                      AND trace_id=:trace AND sequence=:sequence AND root_run_id=:root
                      AND agent_run_id=:agent_run_id AND task_id=:task_id AND action=:action
                      AND idempotency_key=:idempotency_key AND request_sha256=:request_sha256
                      AND input_sha256=:input_sha256 AND generation=:generation""",
                    {**scope, "generation": trusted_generation, "sequence": observation["evidence_sequence"]})
                if proof is None:
                    raise AgentConflict("ACP observation evidence row is missing or changed")
            else:
                if trusted_acp_observation_id is not None:
                    raise AgentConflict("ACP observation receipt cannot authorize a non-ACP root")
                proof = fetch_one(connection, """SELECT * FROM agent_domain_call_evidence
                    WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session AND trace_id=:trace
                    AND root_run_id=:root AND task_id=:task_id AND action=:action AND idempotency_key=:idempotency_key
                    AND request_sha256=:request_sha256 AND input_sha256=:input_sha256
                    AND generation=:generation AND agent_run_id=:agent_run_id ORDER BY sequence LIMIT 1""",
                    {**scope, "generation": trusted_generation})
            if proof is None:
                return {"state": "blocked", "reason": "call_evidence_pending"}
            self._domain_identity(connection, {**value, "generation": trusted_generation}, context, active=False)
            # Root lock serializes both correction claims and terminal revocation.
            existing = fetch_one(connection, """SELECT * FROM agent_domain_call_claims
                WHERE root_run_id=:root AND task_id=:task_id AND action=:action AND idempotency_key=:idempotency_key""", scope)
            if existing:
                if existing["request_sha256"] != value["request_sha256"]:
                    raise AgentConflict("domain call idempotency key was reused")
                return {"state": "unknown"} if existing["status"] in {"claimed", "executing"} else existing["result_json"]
            self._domain_identity(connection, {**value, "generation": trusted_generation}, context, active=True)
            execute(connection, """INSERT INTO agent_domain_correction_buckets
                (root_run_id,task_id,action,owner_principal,workspace_id) VALUES (:root,:task_id,:action,:owner,:workspace)
                ON CONFLICT DO NOTHING""", scope)
            bucket = fetch_one(connection, """SELECT * FROM agent_domain_correction_buckets
                WHERE root_run_id=:root AND task_id=:task_id AND action=:action FOR UPDATE""", scope)
            unresolved = fetch_one(connection, """SELECT claim_id FROM agent_domain_call_claims
                WHERE root_run_id=:root AND task_id=:task_id AND action=:action AND status IN ('claimed','executing') LIMIT 1""", scope)
            if unresolved:
                return {"state": "blocked", "reason": "prior_call_outcome_unknown"}
            failed_input = fetch_one(connection, """SELECT claim_id FROM agent_domain_call_claims
                WHERE root_run_id=:root AND task_id=:task_id AND action=:action
                  AND status='correctable_failure' AND input_sha256=:input_sha256 LIMIT 1""",
                {**scope, "input_sha256": value["input_sha256"]})
            # Keep the bucket hash as a conservative fallback for records created
            # before every failed input was retained in the claim ledger.
            if bucket["failed_input_sha256"] == value["input_sha256"] or failed_input:
                return {"state": "blocked", "reason": "unchanged_failed_input"}
            claim_id = uuid.uuid4().hex
            execute(connection, """INSERT INTO agent_domain_call_claims
                (claim_id,root_run_id,task_id,action,idempotency_key,request_sha256,input_sha256,evidence_sequence,agent_run_id,status)
                VALUES (:claim,:root,:task_id,:action,:idempotency_key,:request_sha256,:input_sha256,:sequence,:agent_run_id,'claimed')""",
                {**scope, "claim": claim_id, "sequence": proof["sequence"]})
        # Internal capability, never an HTTP/model-facing result. No raw request
        # is persisted. Caller alone may execute this newly claimed operation.
        return {"state": "claimed", "claim_id": claim_id, "context": context,
                "evidence": proof["evidence_json"],
                **({"acp_observation_id": acp_observation_id} if acp_observation_id is not None else {})}

    def execute_domain_call(self, claim, operation):
        """Artifact and success receipt share one transaction; crashes stay charged."""
        from .agent_research import AgentConflict
        if claim.get("state") != "claimed":
            return claim
        context, evidence = claim["context"], claim["evidence"]
        with self._transaction() as connection:
            self._domain_identity(connection, evidence, context, active=True)
            row = fetch_one(connection, "SELECT * FROM agent_domain_call_claims WHERE claim_id=:id FOR UPDATE", {"id": claim["claim_id"]})
            if row is None:
                raise AgentConflict("domain call claim is missing")
            if row["status"] != "claimed":
                return {"state": "unknown"} if row["status"] == "executing" else row["result_json"]
            execute(connection, "UPDATE agent_domain_call_claims SET status='executing' WHERE claim_id=:id", {"id": claim["claim_id"]})
        owns_callback = True
        try:
            with self._transaction() as connection:
                self._domain_identity(connection, evidence, context, active=True)
                row = fetch_one(connection, "SELECT * FROM agent_domain_call_claims WHERE claim_id=:id FOR UPDATE", {"id": claim["claim_id"]})
                if row is None or row["status"] != "executing":
                    raise AgentConflict("domain call claim is no longer executable")
                # This is a BYQ validation/artifact transaction, never a model,
                # provider, training job, or general-purpose task callback.
                from .acp_task_access import new_resource_candidate
                fresh = bool(claim.get("acp_observation_id")) and new_resource_candidate(connection, row)
                result = {"state": "succeeded", "result": operation(connection)}
                execute(connection, "UPDATE agent_domain_call_claims SET status='succeeded',fresh_resource=:fresh,result_json=CAST(:result AS jsonb) WHERE claim_id=:id",
                        {"id": claim["claim_id"], "fresh": fresh, "result": json.dumps(result, allow_nan=False)})
            return result
        except DomainValidationRejected as error:
            # The failed artifact transaction has rolled back. Persist only a
            # closed error; raw Python/schema diagnostics never enter the ledger.
            with self._transaction() as connection:
                self._lifecycle_lock(connection, "runtime-authority:current")
                self._lifecycle_lock(connection, "root:" + context["root"])
                from .agent_research import _require_local_validation_root_unfenced
                _require_local_validation_root_unfenced(connection, context["root"])
                authority = self._current_authority_row(connection)
                root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root",
                                 {"root": context["root"]})
                if authority is not None and (
                        context.get("boot_id") != authority["boot_id"] or root is None
                        or root.get("authority_status") != "active"
                        or root.get("authority_boot_id") != authority["boot_id"]):
                    # If rotation won after the failed artifact transaction
                    # rolled back, retain the in-flight claim as unknown.
                    return {"state": "unknown"}
                row = fetch_one(connection, "SELECT * FROM agent_domain_call_claims WHERE claim_id=:id FOR UPDATE", {"id": claim["claim_id"]})
                if row is None or row["status"] != "executing":
                    raise AgentConflict("domain call claim cannot be completed twice")
                result = {"state": "correctable_failure", "reason": "domain_validation_failed"}
                if error.validation is not None:
                    result["validation"] = error.validation
                execute(connection, """UPDATE agent_domain_correction_buckets SET failed_input_sha256=COALESCE(failed_input_sha256,:input)
                    WHERE root_run_id=:root AND task_id=:task AND action=:action""",
                    {"root": row["root_run_id"], "task": row["task_id"], "action": row["action"], "input": row["input_sha256"]})
                execute(connection, "UPDATE agent_domain_call_claims SET status='correctable_failure',result_json=CAST(:result AS jsonb) WHERE claim_id=:id",
                        {"id": claim["claim_id"], "result": json.dumps(result)})
            return result
        finally:
            # This exact callback receipt is written only by the invocation
            # that committed claimed -> executing. It says the local callback
            # exited; it does not classify its business outcome.
            if (owns_callback and evidence.get("action") == "byq_strategy_validate"
                    and isinstance(claim.get("acp_observation_id"), str)):
                try:
                    self._record_local_validation_callback_exit(
                        claim["claim_id"], claim["acp_observation_id"])
                except Exception:
                    logging.getLogger(__name__).warning(
                        "local validation callback-exit proof missing",
                        extra={"root_run_id": claim["context"]["root"],
                               "claim_id": claim["claim_id"],
                               "reason": "local_validation_callback_exit_proof_missing"})

    def consume_domain_call_evidence(self, value, *, trusted_owner, trusted_workspace,
                                    trusted_session_id, trusted_trace_id, conversation_id,
                                    trusted_boot_id=None):
        from .agent_research import AgentConflict, AgentUnauthorized, _ALL_ROLE_BY_ID, _principal, _trace

        evidence = validate_call_evidence(value)
        receipt = call_evidence_receipt(evidence)
        if trusted_boot_id is not None:
            from .agent_research import _runtime_boot_id
            trusted_boot_id = _runtime_boot_id(trusted_boot_id)
        context = {"owner": _principal(trusted_owner, field="owner_principal"),
                   "workspace": _trace(trusted_workspace, field="workspace_id"),
                   "session": _trace(trusted_session_id, field="session_id"),
                   "trace": _trace(trusted_trace_id, field="trace_id"),
                   "sequence": evidence["sequence"], "root": evidence["root_run_id"],
                   "boot_id": trusted_boot_id}
        with self._transaction() as connection:
            # Preserve all original ingestion checks below. Replays also
            # require the same catalog binding; an existing sequence is not
            # authority to accept a different conversation argument.
            if self._domain_identity(connection, evidence, context, active=False) != conversation_id:
                raise AgentUnauthorized("private call does not match the original conversation")
            self._require_lifecycle_workspace(connection, context["owner"], context["workspace"])
            self._lifecycle_lock(connection, "root:" + context["root"])
            from .agent_research import _require_local_validation_root_unfenced
            _require_local_validation_root_unfenced(connection, context["root"])
            self._lifecycle_lock(connection, "domain-call-session:" + context["session"])
            existing = fetch_one(connection, """SELECT * FROM agent_domain_call_evidence
                WHERE owner_principal=:owner AND workspace_id=:workspace AND session_id=:session AND sequence=:sequence""", context)
            if existing:
                if existing["trace_id"] != context["trace"] or existing["evidence_json"] != evidence:
                    raise AgentConflict("private call sequence conflicts with its durable evidence")
                return existing["receipt_json"]
            # Evidence is an inert observation. A late exact proof may establish
            # an existing claim's receipt after terminal/revocation; new claims
            # and execution still require active authority below.
            root = fetch_one(connection, "SELECT * FROM agent_runtime_turns WHERE root_run_id=:root", context)
            if root is None:
                raise AgentConflict("runtime root binding is not yet confirmed")
            if (root["owner_principal"], root["workspace_id"], root["session_id"], root["trace_id"]) != (
                    context["owner"], context["workspace"], context["session"], context["trace"]):
                raise AgentUnauthorized("private call does not match its runtime root")
            run = fetch_one(connection, "SELECT * FROM agent_runs WHERE run_id=:run", {"run": evidence["agent_run_id"]})
            if run is None or any(run[field] != expected for field, expected in {
                    "owner_principal": context["owner"], "workspace_id": context["workspace"],
                    "actor_principal": "byq-product-agent-" + context["session"], "session_id": context["session"],
                    "trace_id": context["trace"], "root_run_id": context["root"], "dsh_run_id": evidence["generation"],
            }.items()):
                raise AgentUnauthorized("private call does not match its registered agent")
            role = _ALL_ROLE_BY_ID.get(run["role_id"])
            if role is None or evidence["action"] not in role.allowed_tools:
                raise AgentUnauthorized("private call action is outside the registered role")
            task = fetch_one(connection, "SELECT * FROM research_tasks WHERE task_id=:task", {"task": evidence["task_id"]})
            if task is None or (task["owner_principal"], task.get("workspace_id"), task.get("conversation_id")) != (
                    context["owner"], context["workspace"], conversation_id):
                raise AgentUnauthorized("private call does not match the original conversation task")
            execute(connection, """INSERT INTO agent_domain_call_evidence
                (owner_principal,workspace_id,session_id,trace_id,sequence,root_run_id,generation,agent_run_id,
                 task_id,action,idempotency_key,request_sha256,input_sha256,evidence_json,receipt_json)
                VALUES (:owner,:workspace,:session,:trace,:sequence,:root,:generation,:agent_run_id,
                    :task_id,:action,:idempotency_key,:request_sha256,:input_sha256,CAST(:evidence AS jsonb),CAST(:receipt AS jsonb))""",
                {**evidence, **context, "evidence": json.dumps(evidence), "receipt": json.dumps(receipt)})
        return receipt
