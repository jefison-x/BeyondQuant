import io
import json
from pathlib import Path
import subprocess
import sys
import unittest

from byq_dsh_turn_metrics import evaluate
from byq_mcp_call_metrics import TOOL


class NativeSession:
    def __init__(self, session_id="private-session", depth=0):
        self.rows = [{"type": "session", "version": 4, "id": session_id, "delegationDepth": depth}]

    def record(self, kind, turn=1, time=0, **data):
        self.rows.append({"type": kind, "seq": len(self.rows), "time": time,
                          "data": {"turn": turn, **data}})

    def call(self, call_id, tool, **arguments):
        name = "mcp__byq__" + tool
        assert TOOL.fullmatch(name)
        self.record("tool/call", name=name, callId=call_id, arguments=json.dumps(arguments))

    def result(self, call_id, body=None, *, error=False):
        self.record("tool/result", message={
            "toolCallId": call_id, "isError": error,
            "source": {"kind": "tool", "callId": call_id},
            "content": [{"type": "text", "text": json.dumps(body or {"status": "ok"})}],
        })

    def grant(self, call_id, action, *, resource_id="secret-resource", outcome="allowed"):
        self.call(call_id, "byq_agent_authorize", run_id="secret-run", action=action,
                  resource_type="market_data", resource_id=resource_id)
        if outcome is not None:
            self.result(call_id, {"authorization": {
                "decision": outcome, "authorized": outcome == "allowed", "run_id": "secret-run",
                "action": action,
            }})

    def assistant(self, step, message_id="private-message", *, turn=1, **usage):
        self.record("assistant/message", turn=turn, step=step,
                    message={"id": message_id, "content": ["private reasoning"]}, usage=usage)

    def stream(self):
        return "".join(json.dumps(row) + "\n" for row in self.rows)

    def report(self, **options):
        return evaluate([io.StringIO(self.stream())], **options)


class TurnMetricsTest(unittest.TestCase):
    def test_native_usage_latency_and_outcomes(self):
        session = NativeSession()
        session.record("turn/start", time=100)
        session.record("step/start", step=1)
        session.assistant(1, inputTokens=15, outputTokens=5, cacheReadTokens=100,
                          cacheWriteTokens=3, totalTokens=123)
        session.record("step/start", step=2)
        session.assistant(2, "other-message", inputTokens=9, outputTokens=2,
                          cacheReadTokens=110, cacheWriteTokens=0, totalTokens=121)
        session.rows.append(session.rows[-1])  # identical persisted message counted once
        session.record("turn/end", time=300, reason={"kind": "completed"})
        session.record("turn/start", turn=2, time=1000)
        session.record("step/start", turn=2, step=1)
        session.assistant(1, turn=2, outputTokens=0)
        session.record("turn/end", turn=2, time=1400, reason={"kind": "max-tokens"})
        session.record("turn/start", turn=3, time=2000)

        report = session.report()
        overall = report["overall"]
        self.assertEqual(overall["turn_status"], {
            "completed": 1, "failed": 1, "cancelled": 0, "incomplete": 1, "unknown": 0,
        })
        self.assertEqual(overall["turn_success_rate"], 1 / 3)
        self.assertEqual(overall["elapsed_ms"], {
            "measured_turns": 2, "sum": 600, "wall_span": 1300, "mean": 300, "p50": 200, "p95": 400,
        })
        self.assertEqual(overall["tokens"], {
            "input_tokens": 24, "output_tokens": 7, "cache_read_tokens": 210,
            "cache_write_tokens": 3, "reasoning_tokens": None, "total_tokens": 244,
        })
        self.assertEqual(overall["token_observations"]["output_tokens"], 3)
        self.assertEqual(overall["token_observations"]["total_tokens"], 2)
        self.assertEqual(report["sessions"][0]["turns"][0]["elapsed_ms"], 200)
        self.assertEqual(overall["model_steps_with_usage"], 3)
        self.assertNotIn("private", json.dumps(report))

    def test_legacy_grants_require_exact_action_resource_order_and_result(self):
        series = "byq_market_series"
        fund = "byq_market_fund_research"
        session = NativeSession()
        session.record("turn/start", time=1)
        session.grant("old", series)
        session.grant("used", series)
        session.call("paired", series, symbol="secret-resource")
        session.result("paired")
        session.grant("mismatch", series)
        session.call("wrong-symbol", series, symbol="different-secret")
        session.result("wrong-symbol")
        session.grant("known-late-result", series, outcome=None)
        session.call("premature", series, symbol="secret-resource")
        session.result("known-late-result", {"authorization": {
            "authorized": True, "decision": "allowed", "run_id": "secret-run", "action": series,
        }})
        session.result("premature")
        session.grant("denied", "byq_market_session_context", outcome="approval_required")
        session.call("missing-grant", fund, symbol="secret-resource")
        session.result("missing-grant", {"backend": {"http_status": 403}}, error=True)
        session.grant("no-result", "byq_data_demand_create", outcome=None)
        session.grant("unused", "byq_market_data_capabilities", resource_id="catalog")
        session.record("turn/end", time=10, reason={"kind": "completed"})

        overall = session.report()["overall"]
        self.assertEqual(overall["authorizations"], {
            "consumed": 1, "redundant": None, "unpaired": 2, "uncertain": 3, "not_granted": 1,
        })
        self.assertEqual(overall["market_calls"], {
            "explicit_grant_consumed": 1, "internal_policy_expected": 0, "unpaired": 1, "uncertain": 2,
        })
        self.assertEqual(overall["byq_calls"], {
            "attempts": 11, "succeeded": 8, "failed": 2, "unresolved": 1, "success_rate": 8 / 11,
        })
        for bounded in ("secret-run", "secret-resource", "wrong-symbol", "byq_market_series"):
            self.assertNotIn(bounded, json.dumps(session.report()))

    def test_internal_scope_requires_ordinary_root_and_only_qualified_demand(self):
        demand = "byq_data_demand_create"
        market = "byq_market_data_capabilities"
        root = NativeSession()
        root.record("turn/start", time=1)
        root.call("native-direct", market, catalog={})
        root.result("native-direct")
        root.grant("old-style", demand)
        root.call("demand", demand, purpose="research", scope_kind="capability")
        root.result("demand")
        root.grant("other-old-style", demand)
        root.call("other-demand", demand, purpose="research", scope_kind="other")
        root.result("other-demand")
        root.record("turn/end", time=2, reason={"kind": "completed"})
        delegated = NativeSession("another", depth=1)
        delegated.record("turn/start", time=3)
        delegated.call("delegated-direct", market)
        delegated.result("delegated-direct")
        delegated.record("turn/end", time=4, reason={"kind": "completed"})
        report = evaluate([io.StringIO(root.stream() + delegated.stream())], mode="internal-root")
        self.assertEqual(report["overall"]["market_calls"]["internal_policy_expected"], 2)
        self.assertEqual(report["overall"]["market_calls"]["uncertain"], 2)
        self.assertIsNone(report["overall"]["authorizations"]["redundant"])
        self.assertEqual(report["overall"]["authorizations"]["uncertain"], 2)

    def test_missing_closure_or_overlapping_authorizations_are_uncertain(self):
        series = "byq_market_series"
        session = NativeSession()
        session.record("turn/start", time=1)
        session.grant("first", series)
        session.grant("second", series, outcome=None)
        session.call("potential-read", series, symbol="secret-resource")
        session.result("second", {"authorization": {
            "authorized": True, "decision": "allowed", "run_id": "secret-run", "action": series,
        }})
        session.result("potential-read")
        session.record("turn/end", time=2, reason={"kind": "completed"})
        auth = session.report()["overall"]["authorizations"]
        self.assertEqual(auth["uncertain"], 2)
        self.assertEqual(auth["unpaired"], 0)
        self.assertIsNone(auth["redundant"])

        session = NativeSession()
        session.record("turn/start", time=3)
        session.grant("first", series)
        session.grant("second", series)
        auth = session.report()["overall"]["authorizations"]
        self.assertEqual(auth["uncertain"], 2)
        self.assertEqual(auth["unpaired"], 0)

    def test_uncertain_capture_does_not_report_unused_grant(self):
        session = NativeSession()
        session.record("turn/start", time=10)
        session.grant("last", "byq_market_session_context")
        self.assertEqual(session.report()["overall"]["authorizations"]["uncertain"], 1)
        session.record("turn/end", time=20, reason={"kind": "completed"})
        dirty = session.stream().replace('"type": "turn/end"', '"type": 4')
        report = evaluate([io.StringIO(dirty)])
        self.assertEqual(report["coverage"]["invalid_records"], 1)
        self.assertEqual(report["overall"]["authorizations"]["uncertain"], 1)

    def test_cli_exits_nonzero_on_empty_or_invalid_capture_without_echoing_input(self):
        script = Path(__file__).with_name("byq_dsh_turn_metrics.py")
        result = subprocess.run(
            [sys.executable, str(script)], input="private-raw-content", text=True, capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["coverage"]["invalid_records"], 1)
        self.assertNotIn("private-raw-content", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
