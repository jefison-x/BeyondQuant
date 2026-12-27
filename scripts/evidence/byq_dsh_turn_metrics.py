#!/usr/bin/env python3
"""Measure native DSH turn performance and explicit BYQ authorization pairing."""

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
import math
import sys

from byq_mcp_call_metrics import TOOL, as_json, classify_result, obj, rate, read_sources, result_blocks


AUTHORIZE = "byq_agent_authorize"
LEGACY_READS = {
    "byq_market_data_capabilities", "byq_market_session_context",
    "byq_market_series", "byq_market_fund_research",
}
MARKET = LEGACY_READS | {
    "byq_market_index_daily", "byq_market_macro_releases",
    "byq_market_industry_comparison", "byq_data_demand_create",
}
USAGE = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",
    "cache_read_tokens": "cacheReadTokens",
    "cache_write_tokens": "cacheWriteTokens",
    "reasoning_tokens": "reasoningTokens",
    "total_tokens": "totalTokens",
}
AUTH_STATES = ("consumed", "unpaired", "uncertain", "not_granted")
MARKET_STATES = ("explicit_grant_consumed", "internal_policy_expected", "unpaired", "uncertain")
TURN_STATES = ("completed", "failed", "cancelled", "incomplete", "unknown")


def uint(value):
    return value if type(value) is int and value >= 0 else None


def identifier(value):
    return value if isinstance(value, str) and value else None


def string_fields(fields, *keys):
    return tuple(identifier(fields.get(key)) for key in keys)


@dataclass
class Call:
    tool: str | None
    position: int
    arguments: dict = field(default_factory=dict, repr=False)
    result_position: int | None = None
    outcome: str = "unresolved"
    grant: str = "unknown"

    @property
    def grant_scope(self):
        return string_fields(self.arguments, "run_id", "action", "resource_type", "resource_id")


def grant_status(call, texts):
    """Require an exact allowed result for the originating action and AgentRun."""
    run, action, _, _ = call.grant_scope
    decisions = set()
    for body in (obj(as_json(text)) for text in texts):
        auth = obj(body.get("authorization"))
        if not run or not action or string_fields(auth, "run_id", "action") != (run, action):
            continue
        if auth.get("authorized") is True and auth.get("decision") == "allowed":
            decisions.add("allowed")
        elif auth.get("authorized") is False and auth.get("decision") in ("denied", "approval_required"):
            decisions.add("not_granted")
    if decisions == {"allowed"} and call.outcome == "success":
        return "allowed"
    if decisions == {"not_granted"} or call.outcome in ("permission_error", "parameter_validation"):
        return "not_granted"
    return "unknown"


def internal_scope(call):
    if call.tool != "byq_data_demand_create":
        return call.tool in MARKET
    return (call.arguments.get("purpose") == "research"
            and call.arguments.get("scope_kind") == "capability")


def legacy_scope_matches(grant, call):
    _, _, kind, target = grant.grant_scope
    if call.tool == "byq_market_session_context":
        # Backend checks the exact action and bound AgentRun for this read.
        return True
    if call.tool == "byq_market_data_capabilities":
        return "catalog" not in call.arguments or (kind, target) == ("market_data", "catalog")
    symbol = identifier(call.arguments.get("symbol"))
    return bool(symbol and target == symbol
                and (call.tool != "byq_market_series" or kind == "market_data"))


def has_internal_policy(call, mode, depth):
    return mode == "internal-root" and depth == 0 and internal_scope(call)


def pairing(calls, *, complete, reliable, mode, depth):
    auth = Counter()
    market = Counter()
    consumed_positions = set()
    earlier_actions = set()
    for index, grant in enumerate(calls):
        if grant.tool != AUTHORIZE:
            continue
        _, action, _, _ = grant.grant_scope
        if grant.grant != "allowed":
            auth["not_granted" if grant.grant == "not_granted" else "uncertain"] += 1
            continue
        if not reliable:
            auth["uncertain"] += 1
            continue
        successor = calls[index + 1] if index + 1 < len(calls) else None
        settled_first = successor is not None and grant.result_position < successor.position
        if settled_first and successor.tool == action:
            if (mode == "legacy" and action in LEGACY_READS and successor.outcome == "success"
                    and legacy_scope_matches(grant, successor)):
                # The legacy Backend route only settles a successful read with its exact
                # preceding durable authorization. SQL remains the audit source of truth.
                auth["consumed"] += 1
                consumed_positions.add(successor.position)
            else:
                auth["uncertain"] += 1
        elif successor is not None and successor.tool == AUTHORIZE:
            following = calls[index + 2] if index + 2 < len(calls) else None
            successor_settled = successor.grant == "allowed" and (
                following is None or successor.result_position < following.position
            )
            # No observed business call between these sequential grants. This
            # describes their position in the trace and requires no argument comparison.
            auth["unpaired" if complete and settled_first and successor_settled else "uncertain"] += 1
        elif complete and not any(call.tool in (None, action) for call in calls[index + 1:]):
            auth["unpaired"] += 1
        else:
            auth["uncertain"] += 1

    for call in calls:
        if call.tool == AUTHORIZE and call.grant != "not_granted":
            earlier_actions.add(call.grant_scope[1])
        if call.tool not in MARKET:
            continue
        if call.position in consumed_positions:
            market["explicit_grant_consumed"] += 1
        elif has_internal_policy(call, mode, depth):
            market["internal_policy_expected"] += 1
        elif mode == "legacy" and call.tool in LEGACY_READS and complete and not (
            call.tool in earlier_actions or None in earlier_actions
        ):
            market["unpaired"] += 1
        else:
            market["uncertain"] += 1
    return auth, market


@dataclass
class Turn:
    starts: list = field(default_factory=list)
    ends: list = field(default_factory=list)
    steps: set = field(default_factory=set)
    usage_rows: dict = field(default_factory=dict, repr=False)
    calls: dict = field(default_factory=dict, repr=False)
    coverage: Counter = field(default_factory=Counter)

    def observe(self, kind, data, row, position):
        if kind == "turn/start":
            self.starts.append(uint(row.get("time")))
        if kind == "turn/end":
            reason = obj(data.get("reason")).get("kind")
            self.ends.append((uint(row.get("time")), reason))
        if kind == "step/start":
            step = uint(data.get("step"))
            if step is not None:
                self.steps.add(step)
        if kind == "assistant/message":
            step, message_id = uint(data.get("step")), identifier(obj(data.get("message")).get("id"))
            if step is None or message_id is None:
                self.coverage["unkeyed_assistant_messages"] += 1
                return
            usage = obj(data.get("usage"))
            values = tuple(uint(usage.get(key)) for key in USAGE.values())
            key = (step, message_id)
            if key in self.usage_rows and self.usage_rows[key] != values:
                self.usage_rows[key] = (None,) * len(USAGE)
                self.coverage["conflicting_usage_records"] += 1
            elif key not in self.usage_rows:
                self.usage_rows[key] = values
        if kind == "tool/call":
            name, call_id = string_fields(data, "name", "callId")
            if call_id is None or call_id in self.calls:
                self.coverage["invalid_tool_calls"] += 1
                return
            arguments = data.get("arguments")
            if isinstance(arguments, str):
                arguments = as_json(arguments)
            byq_tool = name.removeprefix("mcp__byq__") if name and TOOL.fullmatch(name) else None
            # Retain only fields needed for pairing. None of these enter the report.
            needed = ("run_id", "action", "resource_type", "resource_id") if byq_tool == AUTHORIZE else (
                "catalog", "symbol", "purpose", "scope_kind",
            )
            self.calls[call_id] = Call(byq_tool, position, {
                key: obj(arguments)[key] if key != "catalog" else True
                for key in needed if key in obj(arguments)
            })
        if kind == "tool/result":
            message = obj(data.get("message"))
            for call_id, failed, texts in result_blocks(message):
                call_id = identifier(call_id) or identifier(message.get("toolCallId"))
                call = self.calls.get(call_id)
                if call is None or call.tool is None:
                    continue
                if call.result_position is not None:
                    self.coverage["duplicate_byq_results"] += 1
                    call.outcome, call.grant = "unresolved", "unknown"
                    continue
                call.result_position = position
                call.outcome, _ = classify_result(call.tool, failed, texts)
                if call.tool == AUTHORIZE:
                    call.grant = grant_status(call, texts)

    def report(self, *, mode, depth, source_uncertain):
        duration = None
        status = "incomplete" if not self.ends else "unknown"
        if len(self.starts) == len(self.ends) == 1:
            start, (end, reason) = self.starts[0], self.ends[0]
            if start is not None and end is not None and start <= end:
                duration = end - start
            if reason == "completed":
                status = "completed"
            elif reason == "aborted":
                status = "cancelled"
            elif reason in ("error", "failed", "refusal", "max-tokens"):
                status = "failed"
        reliable = not self.coverage["invalid_tool_calls"] and not source_uncertain
        auth, market = pairing(
            list(self.calls.values()), complete=duration is not None and reliable,
            reliable=reliable, mode=mode, depth=depth,
        )
        byq_calls = Counter(call.outcome for call in self.calls.values() if call.tool is not None)
        observed_steps = {step for (step, _), values in self.usage_rows.items() if any(
            value is not None for value in values
        )}
        usage = {
            field: [value for values in self.usage_rows.values() if (value := values[index]) is not None]
            for index, field in enumerate(USAGE)
        }
        return {
            "status": status,
            "elapsed_ms": duration,
            "model_steps_started": len(self.steps),
            "model_steps_with_usage": len(observed_steps),
            "assistant_messages": len(self.usage_rows),
            "tokens": {key: sum(values) if values else None for key, values in usage.items()},
            "token_observations": {key: len(values) for key, values in usage.items()},
            "byq_calls": call_report(byq_calls),
            "authorizations": {**{key: auth[key] for key in AUTH_STATES}, "redundant": None},
            "market_calls": {key: market[key] for key in MARKET_STATES},
        }


def call_report(counts):
    calls = sum(counts.values())
    return {
        "attempts": calls,
        "succeeded": counts["success"],
        "failed": calls - counts["success"] - counts["unresolved"],
        "unresolved": counts["unresolved"],
        "success_rate": rate(counts["success"], calls),
    }


def summarize(turns, bounds):
    elapsed = sorted(turn["elapsed_ms"] for turn in turns if turn["elapsed_ms"] is not None)
    status = Counter(turn["status"] for turn in turns)
    calls = Counter()
    for turn in turns:
        row = turn["byq_calls"]
        calls.update(success=row["succeeded"], failed=row["failed"], unresolved=row["unresolved"])
    return {
        "turns": len(turns),
        "turn_status": {key: status[key] for key in TURN_STATES},
        "turn_success_rate": rate(status["completed"], len(turns)),
        "elapsed_ms": {
            "measured_turns": len(elapsed),
            "sum": sum(elapsed) if elapsed else None,
            "wall_span": max(end for _, end in bounds) - min(start for start, _ in bounds) if bounds else None,
            "mean": rate(sum(elapsed), len(elapsed)),
            "p50": elapsed[math.ceil(len(elapsed) * .50) - 1] if elapsed else None,
            "p95": elapsed[math.ceil(len(elapsed) * .95) - 1] if elapsed else None,
        },
        **{field: sum(turn[field] for turn in turns) for field in (
            "model_steps_started", "model_steps_with_usage", "assistant_messages",
        )},
        "tokens": {
            key: sum(turn["tokens"][key] or 0 for turn in turns)
            if any(turn["tokens"][key] is not None for turn in turns) else None for key in USAGE
        },
        "token_observations": {
            key: sum(turn["token_observations"][key] for turn in turns) for key in USAGE
        },
        "byq_calls": call_report(calls),
        "authorizations": {
            **{key: sum(turn["authorizations"][key] for turn in turns) for key in AUTH_STATES},
            "redundant": None,
        },
        "market_calls": {key: sum(turn["market_calls"][key] for turn in turns) for key in MARKET_STATES},
    }


EVENTS = {"turn/start", "turn/end", "step/start", "assistant/message", "tool/call", "tool/result"}


def evaluate(sources, *, mode="legacy"):
    coverage = Counter()
    sessions = []
    bounds = []
    seen = set()
    for lines in sources:
        turns = None
        depth = None
        source_uncertain = False

        def finish_session():
            if turns is None:
                return
            rows = []
            for number, turn in sorted(turns.items()):
                coverage.update(turn.coverage)
                report = turn.report(
                    mode=mode, depth=depth, source_uncertain=source_uncertain,
                )
                if report["elapsed_ms"] is not None:
                    bounds.append((turn.starts[0], turn.ends[0][0]))
                rows.append({"turn": number, **report})
            sessions.append({"session": len(sessions) + 1, "turns": rows})

        for position, line in enumerate(lines, 1):
            if not line.strip():
                continue
            row = obj(as_json(line))
            kind = row.get("type")
            if not isinstance(kind, str):
                coverage["invalid_records"] += 1
                source_uncertain = True
                continue
            if kind == "session":
                finish_session()
                turns = None
                source_uncertain = False
                session_id = identifier(row.get("id"))
                if session_id is None:
                    coverage["invalid_records"] += 1
                elif session_id in seen:
                    coverage["duplicate_sessions"] += 1
                else:
                    seen.add(session_id)
                    turns = {}
                    depth = uint(row.get("delegationDepth"))
                continue
            if kind not in EVENTS:
                continue
            if turns is None:
                coverage["unscoped_records"] += 1
                continue
            data = obj(row.get("data"))
            turn = uint(data.get("turn"))
            if turn is None:
                coverage["invalid_records"] += 1
                source_uncertain = True
                continue
            turns.setdefault(turn, Turn()).observe(kind, data, row, position)
        finish_session()
    turns = [turn for session in sessions for turn in session["turns"]]
    return {
        "schema": "byq-dsh-turn-metrics.v1",
        "market_authorization_mode": mode,
        "coverage": {
            "sessions": len(sessions),
            **{key: coverage[key] for key in (
                "invalid_records", "unscoped_records", "duplicate_sessions", "invalid_tool_calls",
                "duplicate_byq_results", "unkeyed_assistant_messages", "conflicting_usage_records",
            )},
        },
        "overall": summarize(turns, bounds),
        "sessions": sessions,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Supply decompressed, chronologically ordered session JSONL, once per
session. Reports contain only ordinal sessions, native turn numbers and metrics.
Elapsed time uses native turn start/end milliseconds. Overall wall span runs
from the earliest measured start to the latest measured end and includes idle
time. The sum adds observed turn durations. Percentiles use nearest ranks.
Turn success means native
completion. BYQ tool success uses MCP results. Rates use every observed attempt.
Token totals sum per-message native usage. Native totalTokens already includes
cache. Null means unavailable; token_observations identifies partial coverage.

Use legacy for baseline captures. Consumed means a successful legacy read with
the immediately preceding exact allowed authorization as required by its
Backend contract. Sequential, settled authorizations with no intervening
business call leave the first grant unpaired in a complete trace. Overlapping
or incomplete evidence stays uncertain. Redundancy is unavailable (null)
from native logs alone. Use internal-root only for qualified ordinary Product
root sessions running the internal authorization build. Internal-policy counts
describe expected routing for attempted calls. Durable audit verification
requires Backend evidence. An empty or structurally invalid capture exits 2.""",
    )
    parser.add_argument("--market-authorization", choices=("legacy", "internal-root"), default="legacy")
    parser.add_argument("jsonl", nargs="*", default=["-"], help="UTF-8 JSONL file(s), or - for stdin")
    args = parser.parse_args(argv)
    if args.jsonl.count("-") > 1:
        parser.error("provide standard input once")
    try:
        report = evaluate(read_sources(args.jsonl), mode=args.market_authorization)
    except (OSError, UnicodeError, RecursionError):
        print("Unable to read DSH JSONL input.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    errors = (value for key, value in report["coverage"].items() if key != "sessions")
    return 2 if any(errors) or not report["overall"]["turns"] else 0


if __name__ == "__main__":
    sys.exit(main())
