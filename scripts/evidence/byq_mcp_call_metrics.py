#!/usr/bin/env python3
"""Evaluate BYQ MCP calls in decompressed native DSH session JSONL."""

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import re
import sys


TOOL = re.compile(r"mcp__byq__byq_[a-z0-9_]+")
SCHEMA_ERROR = re.compile(
    r"(?:Error: )?(?:(?:MCP error -32602\b[^\n]*: )?"
    r"Input validation error: Invalid arguments for tool\b|MCP error -32602\b)",
    re.IGNORECASE,
)
PERMISSION_ERROR = re.compile(
    r"(?:Error: )?(?:Permission denied|Access denied|Unauthorized|Forbidden|"
    r"Tool (?:call|execution) (?:denied|not permitted))\b",
    re.IGNORECASE,
)
POLL_STATE_PATHS = {
    "byq_backtest_get": (("job", "status"),),
    "byq_backtest_task_get": (("task", "phase"),),
    "byq_data_demand_get": (
        ("demand", "status"), ("demand", "job", "status"), ("business_job", "status"),
    ),
    "byq_factor_job_get": (("job", "status"),),
    "byq_ml_training_get": (
        ("training_run", "status"), ("business_job", "status"), ("receipt_watch", "state"),
    ),
    "byq_optimization_get": (("job", "status"), ("business_job", "status")),
    "byq_research_get": (("status",), ("entity", "status"), ("handoff", "state")),
}
PENDING = {
    "awaiting_receipt", "queued", "running", "syncing",
    "producing_signals", "waiting_for_approval", "waiting_for_data", "waiting_job",
}
OUTCOMES = ("success", "parameter_validation", "permission_error", "business_error",
            "other_error", "unresolved")
REPEATS = ("changed_arguments", "identical_after_pending", "identical_after_success",
           "identical_after_error", "identical_before_result", "arguments_unavailable")


def obj(value):
    return value if isinstance(value, dict) else {}


def as_json(value):
    try:
        return json.loads(value)
    except (ValueError, RecursionError):
        return None


def arg_fingerprint(value):
    if isinstance(value, str):
        decoded = as_json(value)
        value = ("json", decoded) if isinstance(decoded, dict) else ("raw", value)
    elif isinstance(value, dict):
        value = ("json", value)
    else:
        return None
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).digest()


def text_blocks(content):
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [item["text"] for item in content if isinstance(item, dict)
                and item.get("type") == "text" and isinstance(item.get("text"), str)]
    return []


def result_blocks(message):
    content = message.get("content")
    blocks = [item for item in content if obj(item).get("type") == "tool-result"] if isinstance(content, list) else []
    for block in blocks:
        failed = block.get("isError", message.get("isError") if len(blocks) == 1 else None)
        call_id = block.get("toolCallId")
        if not call_id and len(blocks) == 1:
            call_id = obj(message.get("source")).get("callId")
        yield call_id, failed, text_blocks(block.get("content"))
    if not blocks:
        yield obj(message.get("source")).get("callId"), message.get("isError"), text_blocks(content)


def strings(fields, *keys):
    return {fields[key] for key in keys if isinstance(fields.get(key), str)}


def is_pending(tool, body):
    for path in POLL_STATE_PATHS.get(tool, ()):
        value = body
        for key in path:
            value = obj(value).get(key)
        if isinstance(value, str) and value.casefold() in PENDING:
            return True
    return False


def classify_result(tool, failed, texts):
    validation = permission = business = declared_error = pending = False
    for text in texts:
        line = text.strip()
        body = obj(as_json(line))
        if not body and line.startswith("Error: {"):
            body = obj(as_json(line[7:].splitlines()[0]))
        backend = obj(body.get("backend"))
        rpc_error = obj(body.get("error"))
        statuses = strings(body, "status", "code")
        codes = statuses | strings(backend, "status", "code")
        http = backend.get("http_status", body.get("http_status"))
        http = http if type(http) is int else 0
        auth = obj(body.get("authorization"))
        decisions = strings(auth, "decision", "authorization_decision") | strings(body, "authorization_decision")
        permission |= (
            http in (401, 403)
            or bool(codes & {"forbidden", "unauthorized", "permission_denied", "access_denied"})
            or any(code.endswith(("_forbidden", "_unauthorized", "_permission_denied", "_approval_required"))
                   for code in codes)
            or bool(decisions & {"denied", "approval_required"})
        )
        validation |= (rpc_error.get("code") == -32602 or bool(obj(backend.get("validation")))
                       or bool(codes & {"invalid_arguments", "invalid_params", "schema_validation_failed"}))
        business |= 400 <= http < 500 and http != 429
        declared_error |= "error" in statuses or bool(rpc_error)
        if failed is True or failed is None:
            validation |= bool(SCHEMA_ERROR.match(line))
            permission |= bool(PERMISSION_ERROR.match(line))
        pending |= is_pending(tool, body)

    if permission:
        return "permission_error", False
    if validation:
        return "parameter_validation", False
    if business:
        return "business_error", False
    if failed is True or declared_error:
        # A BYQ service error without evidence of its cause stays unclassified.
        return "other_error", False
    if failed is False:
        return "success", pending
    return "unresolved", False


@dataclass
class Call:
    tool: str
    arguments: bytes | None
    line: int
    result_line: int | None = None
    outcome: str = "unresolved"
    pending: bool = False


def repeat_type(call, previous, identical):
    if call.arguments is None or previous.arguments is None and identical is None:
        return "arguments_unavailable"
    if identical is None:
        return "changed_arguments"
    if identical.result_line is None or identical.result_line >= call.line or identical.outcome == "unresolved":
        return "identical_before_result"
    if identical.outcome != "success":
        return "identical_after_error"
    if identical.pending:
        return "identical_after_pending"
    return "identical_after_success"


def turn_counts(calls):
    counts = Counter()
    last_tool = {}
    last_identical = {}
    if calls:
        counts["turns_with_calls"] = 1
        counts["successful_first_turn_calls"] = int(calls[0].outcome == "success")
    for call in calls:
        counts["calls"] += 1
        counts[call.outcome] += 1
        key = (call.tool, call.arguments)
        if call.tool in last_tool:
            counts["repeated_tool_calls"] += 1
            counts[repeat_type(call, last_tool[call.tool], last_identical.get(key))] += 1
        else:
            counts["first_tool_calls"] += 1
            counts["successful_first_tool_calls"] += int(call.outcome == "success")
        last_tool[call.tool] = call
        last_identical[key] = call

    failures = {}
    for call in sorted((call for call in calls if call.result_line is not None),
                       key=lambda call: (call.result_line, call.line)):
        if call.outcome == "parameter_validation":
            if call.tool not in failures:
                counts["validation_episodes"] += 1
                failures[call.tool] = (call.result_line, set())
            arguments = failures[call.tool][1]
            arguments.add(call.arguments)
            failures[call.tool] = (call.result_line, arguments)
        elif call.outcome == "success" and call.tool in failures:
            failure_line, invalid_arguments = failures[call.tool]
            if (call.line > failure_line and call.arguments is not None
                    and None not in invalid_arguments and call.arguments not in invalid_arguments):
                counts["recovered_validation_episodes"] += 1
                del failures[call.tool]
    return counts


def rate(numerator, denominator):
    return numerator / denominator if denominator else None


def metrics(counts):
    return {
        "calls": counts["calls"],
        "outcomes": {key: counts[key] for key in OUTCOMES},
        "first_call_in_turn": {
            "attempts": counts["turns_with_calls"],
            "successes": counts["successful_first_turn_calls"],
            "rate": rate(counts["successful_first_turn_calls"], counts["turns_with_calls"]),
        },
        "first_call_per_tool_in_turn": {
            "attempts": counts["first_tool_calls"],
            "successes": counts["successful_first_tool_calls"],
            "rate": rate(counts["successful_first_tool_calls"], counts["first_tool_calls"]),
        },
        "parameter_validation_failure_rate": rate(counts["parameter_validation"], counts["calls"]),
        "validation_recovery": {
            "episodes": counts["validation_episodes"],
            "recovered": counts["recovered_validation_episodes"],
            "rate": rate(counts["recovered_validation_episodes"], counts["validation_episodes"]),
        },
        "repeats": {
            "total": counts["repeated_tool_calls"],
            **{key: counts[key] for key in REPEATS},
        },
    }


def evaluate(sources):
    coverage = Counter()
    total = Counter()
    sessions = []
    seen_sessions = set()
    for lines in sources:
        turns = None

        def finish_session():
            if turns is None:
                return
            counts = Counter()
            turn_rows = []
            for turn, calls in sorted(turns.items()):
                stats = turn_counts(list(calls.values()))
                counts.update(stats)
                turn_rows.append({"turn": turn, **metrics(stats)})
            total.update(counts)
            sessions.append({"session": len(sessions) + 1, **metrics(counts), "turns": turn_rows})

        for line_number, line in enumerate(lines, 1):
            if not line.strip():
                continue
            row = obj(as_json(line))
            kind = row.get("type")
            if not isinstance(kind, str):
                coverage["invalid_records"] += 1
                continue
            if kind == "session":
                finish_session()
                turns = None
                session_id = row.get("id")
                if not isinstance(session_id, str) or not session_id:
                    coverage["invalid_records"] += 1
                elif session_id in seen_sessions:
                    coverage["duplicate_session_headers"] += 1
                else:
                    seen_sessions.add(session_id)
                    turns = {}
                continue
            if turns is None:
                coverage["unscoped_records"] += 1
                continue
            if kind not in ("turn/start", "turn/end", "tool/call", "tool/result"):
                continue
            data = obj(row.get("data"))
            turn = data.get("turn")
            if type(turn) is not int or turn < 0:
                coverage["invalid_records"] += 1
                continue
            calls = turns.setdefault(turn, {})
            if kind == "tool/call":
                name, call_id = data.get("name"), data.get("callId")
                if not isinstance(name, str):
                    coverage["invalid_records"] += 1
                elif TOOL.fullmatch(name):
                    if not isinstance(call_id, str) or not call_id or call_id in calls:
                        coverage["invalid_records"] += 1
                        continue
                    calls[call_id] = Call(name.removeprefix("mcp__byq__"),
                                          arg_fingerprint(data.get("arguments")), line_number)
            elif kind == "tool/result":
                message = obj(data.get("message"))
                for call_id, failed, texts in result_blocks(message):
                    call = calls.get(call_id) if isinstance(call_id, str) else None
                    if call is None:
                        continue
                    if call.result_line is not None:
                        coverage["duplicate_byq_results"] += 1
                        continue
                    call.result_line = line_number
                    call.outcome, call.pending = classify_result(call.tool, failed, texts)
        finish_session()
    return {
        "schema": "byq-mcp-call-metrics.v1",
        "coverage": {
            "sessions": len(sessions),
            "turns": sum(len(session["turns"]) for session in sessions),
            **{key: coverage[key] for key in ("invalid_records", "unscoped_records",
                                             "duplicate_session_headers", "duplicate_byq_results")},
        },
        "overall": metrics(total),
        "sessions": sessions,
    }


def read_sources(paths):
    for path in paths:
        if path == "-":
            yield sys.stdin
        else:
            with open(path, encoding="utf-8") as source:
                yield source


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Provide session headers and chronologically ordered events. Multiple native
session streams can be concatenated. Supply each session once. Session numbers
are assigned in input order. Only the mcp__byq__byq_* namespace is counted.

First-call rates use all first attempts, including unresolved calls. The
parameter failure rate uses all BYQ MCP attempts. Validation covers explicit MCP
invalid-argument errors and structured BYQ parameter validation. A 422 without
that evidence is a business error. Permission and unknown errors are counted
separately. Success means the tool completed without a detected error.

A validation episode starts at a validation failure or after the last recovery
for the same tool in the same turn. A later successful same-tool call must have
started after the latest validation result and changed the failed arguments.
This is an observable correction signal. Zero denominators produce null rates.

A repeat is any later invocation of the same tool in a turn. Canonically equal
JSON arguments identify identical requests. Changed arguments can represent
pagination, distinct requests, or corrections. Identical reads on known status
tools after a pending result are polling. Identical calls after a settled success
are possible redundancies. Retries after errors and calls before an earlier result
are counted separately. Raw inputs and identifiers never enter the report.""",
    )
    parser.add_argument("jsonl", metavar="JSONL", nargs="*", default=["-"],
                        help="decompressed UTF-8 JSONL file(s), or - for stdin (default)")
    args = parser.parse_args(argv)
    if args.jsonl.count("-") > 1:
        parser.error("provide standard input once")
    try:
        report = evaluate(read_sources(args.jsonl))
    except (OSError, UnicodeError, RecursionError):
        print("Unable to read DSH JSONL input.", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    coverage = report["coverage"]
    incomplete = not coverage["sessions"] or any(
        coverage[key] for key in ("invalid_records", "unscoped_records",
                                  "duplicate_session_headers", "duplicate_byq_results")
    )
    return 2 if incomplete else 0


if __name__ == "__main__":
    sys.exit(main())
