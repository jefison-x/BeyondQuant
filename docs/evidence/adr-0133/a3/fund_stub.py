"""Deterministic offline model. Derive each answer from the signed MCP read."""
import http.server
import json
import os
import re
import sys
from live_stub import Server


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.path == "/v1/chat/completions"
        messages = body["messages"]
        prompt = " ".join(str(m["content"]) for m in messages if m["role"] == "user")
        nav = "015915.OF" in prompt
        assert nav != ("512480.SH" in prompt)
        symbol = "015915.OF" if nav else "512480.SH"
        results = [str(m["content"]) for m in messages if m["role"] == "tool"]
        # Negative release probe. Only the first case introduces a parallel
        # catalog request without the required per-action receipts.
        catalog_probe = nav and os.environ.get("BYQ_TEST_CATALOG_GAP") == "1"
        if catalog_probe and len(results) >= 2:
            response = results.pop(1)
            received = "market-data-capabilities.v1" in response
            if len(results) == 1:
                print("CATALOG_RETURNED", received, re.findall(r'"http_status"\s*:\s*(\d+)', response), flush=True)
                assert not received and re.search(r'"http_status"\s*:\s*403', response)
        # In the positive control only NAV self-reports its successful
        # auxiliary read. Both actions must have one durable outcome.
        metadata = os.environ.get("BYQ_TEST_METADATA") == "1"
        action = "market_data_capabilities" if nav else "market_session_context"
        extra = (3 if nav else 2) if metadata else 0
        call_number = len(results) + 1
        if extra and len(results) > extra:
            print("METADATA_RESULT", action, re.findall(r'"(?:http_status|status)"\s*:\s*"?([a-z_0-9]+)', results[2])[:3], flush=True)
            assert ("market-data-capabilities.v1" if nav else "current_session") in results[2]
            if nav:
                assert '"error"' not in results[3]
            del results[1:1 + extra]
        starts = 1 if nav else 2
        steps = len(results) + 1
        print("FUND_STEP", symbol, steps, flush=True)
        assert steps <= 5
        name = None
        if steps == 1:
            name = "agent_run_start"
            args = {"role_id": "quant_orchestrator", "idempotency_key": "fund-" + symbol}
        else:
            run = re.search(r"agent_run_[0-9a-f]{32}", results[0])
            assert run
            args = dict(run_id=run[0], action="byq_market_fund_research",
                        resource_type="market_data", resource_id=symbol)
            if extra and call_number <= 1 + extra:
                args.update(action="byq_" + action, resource_id="catalog" if nav else "clock")
                if steps == 2:
                    name = "agent_authorize"
                elif steps == 3:
                    assert re.search(r'"authorized"\s*:\s*true', results[1])
                    name, args = action, {}
                else:
                    name = "agent_audit"
                    args["outcome"] = "success"
            elif steps == 2:
                name = "agent_authorize"
            elif steps == 3:
                assert re.search(r'"authorized"\s*:\s*true', results[1])
                name = "market_fund_research"
                args = dict(scope_kind="fund_nav_research" if nav else "etf_price_share_research",
                            start_date="2026-12-01", end_date="2026-12-03")
                if nav:
                    args.update(as_of_date=args["end_date"], nav_basis="unit_nav")
            elif steps == 4:
                assert "data_version" in results[2]
                name = "agent_audit"
                args["outcome"] = "success"
            else:
                report = json.loads(results[2])
                if "metrics" not in report:
                    report = next(v for v in report.values() if isinstance(v, dict) and "metrics" in v)
                assert report["symbol"] == symbol and report["state"] == "ready"
                metrics = report["metrics"]
                if nav:
                    answer = f"单位净值最大回撤 {metrics['maximum_drawdown_ratio']:.0%}。"
                else:
                    assert report["benchmark_symbol"] == "000300.SH"
                    answer = (f"行情 {metrics['etf_price_return_ratio']:.0%}，"
                              f"沪深300 {metrics['benchmark_price_return_ratio']:.0%}，"
                              f"份额变化 {metrics['share_change_ten_thousand']:g} 万份。")
                answer += "版本 " + report["data_version"]
                if os.environ.get("BYQ_TEST_CONTRADICT_FUND") == "1":
                    answer = ("回撤 80%，末值低于期初。" if nav else
                              "份额减少 2,000 万份，ETF 是沪深300成分，资金净流出 2 亿元。")
        if name:
            delta = {"tool_calls":[{"index":0,"id":f"call-{starts}-{call_number}","type":"function",
                "function":{"name":"mcp__byq__byq_"+name,"arguments":json.dumps(args)}}]}
        else:
            delta = {"content":answer}
        if catalog_probe and steps == 1:
            delta["tool_calls"].append({
                "index": 1, "id": "call-catalog", "type": "function",
                "function": {"name": "mcp__byq__byq_market_data_capabilities", "arguments": "{}"},
            })
        if name == "market_fund_research" and os.environ.get("BYQ_TEST_CONTRADICT_FUND") == "1":
            delta["content"] = "未读取前猜测份额减少 2,000 万份。"
        parts = [{"choices":[{"index":0,"delta":{"role":"assistant"},"finish_reason":None}]},
            {"choices":[{"index":0,"delta":delta,"finish_reason":None}]},
            {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls" if name else "stop"}],
             "usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"prompt_tokens_details":{"cached_tokens":2}}}]
        data = b"".join(("data: "+json.dumps(p,ensure_ascii=False)+"\n\n").encode() for p in parts)+b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


with Server(sys.argv[1], Handler) as server:
    os.chmod(sys.argv[1],0o666)
    server.serve_forever()
