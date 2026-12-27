import io
import json
from pathlib import Path
import subprocess
import sys
import unittest

from byq_mcp_call_metrics import evaluate


MARKET = "mcp__byq__byq_market_series"
POLL = "mcp__byq__byq_factor_job_get"


class NativeLog:
    def __init__(self, session="private-native-session"):
        self.rows = [{"type": "session", "version": 4, "id": session, "cwd": "/private/cwd"}]

    def event(self, kind, turn, **data):
        self.rows.append({"type": kind, "seq": len(self.rows) - 1, "data": {"turn": turn, **data}})

    def call(self, call_id, arguments="{}", *, turn=1, tool=MARKET):
        self.event("tool/call", turn, step=1, name=tool, callId=call_id, arguments=arguments)

    def result(self, call_id, value=None, *, turn=1, failed=False):
        text = value if isinstance(value, str) else json.dumps(value)
        block = {
            "type": "tool-result", "toolCallId": call_id, "isError": failed,
            "content": [{"type": "text", "text": text}],
        }
        self.event("tool/result", turn, step=1,
                   message={"source": {"kind": "tool", "callId": call_id}, "content": [block]})

    def stream(self):
        return "".join(json.dumps(row) + "\n" for row in self.rows)


class CallMetricsTest(unittest.TestCase):
    def test_metrics_scope_and_error_classes(self):
        first = NativeLog()
        first.event("turn/start", 1)
        first.call("secret-call-ID", '{"secret-field":"private-argument"}')
        first.result("secret-call-ID",
                     "Error: Input validation error: Invalid arguments for tool byq_market_series: private-error",
                     failed=True)
        first.call("fixed", '{"instrument":"private-value"}')
        first.result("fixed")
        first.call("other-validation", "{}", tool=POLL)
        first.result("other-validation", {"backend": {"http_status": 422, "validation": {"field": "date"}}},
                     failed=True)
        first.call("bad-business")
        first.result("bad-business", {"status": "error", "backend": {"http_status": 422}}, failed=True)
        first.call("bad-permission")
        first.result("bad-permission", {"status": "error", "backend": {"http_status": 403}}, failed=True)
        first.call("unknown-error")
        first.result("unknown-error", "an unknown private runtime failure", failed=True)
        first.call("ignored", tool="byq_delegate_market_research")
        first.call("ignored-alias", tool="mcp__other__byq_market_series")
        first.result("ignored", {"error": {"code": -32602}}, failed=True)
        first.call("unfinished", turn=2)
        first.event("turn/start", 3)

        second = NativeLog("another-native-session")
        second.call("unfinished")
        second.result("unfinished", {})
        report = evaluate([io.StringIO(first.stream() + second.stream())])
        overall = report["overall"]
        self.assertEqual(report["coverage"]["sessions"], 2)
        self.assertEqual(report["coverage"]["turns"], 4)
        self.assertEqual(overall["outcomes"], {
            "success": 2, "parameter_validation": 2, "permission_error": 1,
            "business_error": 1, "other_error": 1, "unresolved": 1,
        })
        self.assertEqual(overall["first_call_in_turn"], {"attempts": 3, "successes": 1, "rate": 1 / 3})
        self.assertEqual(overall["first_call_per_tool_in_turn"],
                         {"attempts": 4, "successes": 1, "rate": 0.25})
        self.assertEqual(overall["parameter_validation_failure_rate"], 0.25)
        self.assertEqual(overall["validation_recovery"], {"episodes": 2, "recovered": 1, "rate": 0.5})
        self.assertEqual(report["sessions"][0]["turns"][2]["first_call_in_turn"]["rate"], None)
        rendered = json.dumps(report)
        for secret in ("private-", "secret-", "unfinished", "another-native-session", MARKET):
            self.assertNotIn(secret, rendered)

    def test_reasonable_repeats_and_duplicate_fingerprints(self):
        log = NativeLog()
        log.call("first", '{"b": 2, "a": 1}', tool=POLL)
        log.result("first", {"job": {"status": "running"}})
        log.call("poll", {"a": 1, "b": 2}, tool=POLL)
        log.result("poll", {"job": {"status": "SUCCEEDED"}})
        log.call("redundant", '{"a":1,"b":2}', tool=POLL)
        log.call("parallel", '{"a":1,"b":2}', tool=POLL)
        log.result("parallel", "Permission denied", failed=True)
        log.result("redundant", {}, failed=True)
        log.call("retry", '{"a":1,"b":2}', tool=POLL)
        log.call("page-one", '{"offset":0}')
        log.result("page-one")
        log.call("page-two", '{"offset":20}')
        log.result("page-two")
        log.call("missing", None)
        log.call("other-turn", '{"offset":0}', turn=2)
        report = evaluate([io.StringIO(log.stream())])
        self.assertEqual(report["overall"]["repeats"], {
            "total": 6, "changed_arguments": 1, "identical_after_pending": 1,
            "identical_after_success": 1, "identical_after_error": 1, "identical_before_result": 1,
            "arguments_unavailable": 1,
        })
        self.assertEqual(report["overall"]["outcomes"]["permission_error"], 1)

    def test_polling_recognizes_byq_jobs_and_pending_task_phases(self):
        cases = [
            ("data_demand_get", {"demand": {"status": "syncing"}, "status": "ok"}),
            ("data_demand_get", {"demand": {"job": {"status": "QUEUED"}}, "status": "ok"}),
            ("data_demand_get", {"business_job": {"status": "RUNNING"}, "status": "ok"}),
            ("factor_job_get", {"job": {"status": "RUNNING"}}),
            ("optimization_get", {"job": {"status": "QUEUED"}, "business_job": {"status": "QUEUED"}}),
            ("ml_training_get", {"training_run": {"status": "waiting_for_data"}}),
            ("ml_training_get", {"receipt_watch": {"state": "awaiting_receipt"}}),
            ("backtest_get", {"job": {"status": "running"}}),
            ("backtest_task_get", {"task": {"phase": "producing_signals"}}),
            ("research_get", {"status": "running"}),
        ]
        for name, payload in cases:
            with self.subTest(tool=name, payload=payload):
                tool = f"mcp__byq__byq_{name}"
                log = NativeLog()
                log.call("first", tool=tool)
                log.result("first", payload)
                log.call("poll", tool=tool)
                repeats = evaluate([io.StringIO(log.stream())])["overall"]["repeats"]
                self.assertEqual(repeats["identical_after_pending"], 1)
                self.assertEqual(repeats["identical_after_success"], 0)

    def test_polling_requires_an_active_status_in_the_tool_response_contract(self):
        log = NativeLog()
        demand = "mcp__byq__byq_data_demand_get"
        log.call("finished", tool=demand)
        log.result("finished", {
            "demand": {"status": "ready", "job": {"status": "SUCCEEDED"}},
            "business_job": {"status": "SUCCEEDED"},
            "unrelated": {"status": "RUNNING"},
        })
        log.call("repeat", tool=demand)
        log.call("market")
        log.result("market", {"job": {"status": "RUNNING"}})
        log.call("not-a-poll")
        repeats = evaluate([io.StringIO(log.stream())])["overall"]["repeats"]
        self.assertEqual(repeats["identical_after_pending"], 0)
        self.assertEqual(repeats["identical_after_success"], 2)

    def test_research_polling_uses_the_handoff_of_a_planned_task(self):
        tool = "mcp__byq__byq_research_get"
        log = NativeLog()
        arguments = {"entity_type": "research_task", "entity_id": "task_private"}
        planned = {"status": "planned", "task_id": "task_private"}
        log.call("unstarted", arguments, tool=tool)
        log.result("unstarted", planned)
        log.call("waiting", arguments, tool=tool)
        log.result("waiting", {
            **planned,
            "handoff": {
                "schema_version": "research-task-handoff.v1", "task_id": "task_private",
                "state": "waiting_job", "reason": None,
            },
        })
        log.call("poll", arguments, tool=tool)
        repeats = evaluate([io.StringIO(log.stream())])["overall"]["repeats"]
        self.assertEqual(repeats["identical_after_pending"], 1)
        self.assertEqual(repeats["identical_after_success"], 1)

    def test_correction_requires_result_before_retry_and_changed_arguments(self):
        log = NativeLog()
        log.call("failed", '{"a":0}')
        log.call("parallel", '{"a":1}')
        log.result("failed", {"error": {"code": -32602}}, failed=True)
        log.result("parallel")
        log.call("same", '{"a":0}')
        log.result("same")
        log.call("second-failure", '{"a":2}')
        log.result("second-failure", "MCP error -32602: private details", failed=True)
        log.call("new-turn", '{"a":3}', turn=2)
        log.result("new-turn", turn=2)
        log.call("corrected", '{"a":3}')
        log.result("corrected")
        log.call("new-episode", '{"a":4}')
        log.result("new-episode", {"error": {"code": -32602}}, failed=True)
        stats = evaluate([io.StringIO(log.stream())])["overall"]
        self.assertEqual(stats["validation_recovery"], {"episodes": 2, "recovered": 1, "rate": 0.5})

    def test_direct_message_and_multiple_result_blocks(self):
        log = NativeLog()
        log.call("direct")
        log.call("first-block")
        log.call("second-block")
        log.event("tool/result", 1, message={
            "source": {"kind": "tool", "callId": "direct"}, "isError": True,
            "content": [{"type": "text", "text": "Error: Forbidden"}],
        })
        log.event("tool/result", 1, message={
            "content": [
                {"type": "tool-result", "toolCallId": "second-block", "isError": False, "content": []},
                {"type": "tool-result", "toolCallId": "first-block", "isError": True,
                 "content": "Error: MCP error -32602: private data"},
            ],
        })
        self.assertEqual(evaluate([io.StringIO(log.stream())])["overall"]["outcomes"], {
            "success": 1, "parameter_validation": 1, "permission_error": 1, "business_error": 0,
            "other_error": 0, "unresolved": 0,
        })

    def test_cli_reports_bad_input_without_echoing_it(self):
        log = NativeLog()
        log.call("one")
        log.result("one")
        log.result("one")
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("byq_mcp_call_metrics.py"))],
            input=log.stream() + "private-invalid-line\n" + log.stream(),
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(proc.returncode, 2)
        coverage = json.loads(proc.stdout)["coverage"]
        self.assertEqual(coverage, {
            "sessions": 1, "turns": 1, "invalid_records": 1, "unscoped_records": 3,
            "duplicate_session_headers": 1, "duplicate_byq_results": 1,
        })
        self.assertNotIn("private-", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
