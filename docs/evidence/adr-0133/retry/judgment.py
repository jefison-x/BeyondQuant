"""Qualification only. Exercise the existing decision function without dispatch."""
from packages.contracts.research_judgment import STAGE_MODEL_CALL_LIMITS
from packages.contracts.research_request_budget import JUDGMENT_STAGES, request_budget_decision, stage_request_limits


assert __debug__ and len(JUDGMENT_STAGES) == 4
for stage in sorted(JUDGMENT_STAGES):
    assert STAGE_MODEL_CALL_LIMITS[stage] is None
    limits = stage_request_limits(stage, request_id="offline-"+stage, started_at_ms=1000)
    usage = dict(provider_calls=3, attempts=3, input_bytes=1024, declared_max_output_tokens=512,
                 tool_payload_bytes=32, concurrent=1, now_ms=1001, cancelled=False)
    assert request_budget_decision(limits, usage)["remaining_provider_calls"] == 0
    probes = [
        (dict(provider_calls=4, attempts=4), "attempt_limit"),
        (dict(now_ms=181000), "deadline_exceeded"),
        (dict(concurrent=2), "concurrency_limit"),
        (dict(input_bytes=131073), "input_bytes_limit"),
        (dict(declared_max_output_tokens=8193), "output_tokens_limit"),
        (dict(tool_payload_bytes=65537), "tool_payload_limit"),
        (dict(cancelled=True), "cancelled"),
    ]
    for changes, reason in probes:
        decision = request_budget_decision(limits, {**usage, **changes})
        assert not decision["admit"] and decision["reason"] == reason
    print(f"PASS {stage} stage=unlimited legacy-v1 requests=3 fourth=blocked deadline=180s concurrency=1 sizes=bounded cancel=blocked")
