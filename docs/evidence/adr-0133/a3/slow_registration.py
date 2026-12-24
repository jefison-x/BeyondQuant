"""Delay only the disposable Backend's active-root delivery. Never forge a response."""
import threading
from pathlib import Path


def install(main):
    store = main.agent_store
    consume = store.consume_runtime_lifecycle_event
    start = store.start_run
    armed = Path("/ledger/slow-root")
    release = threading.Event()
    refusals = []

    def delayed(event, **kwargs):
        if event["outcome"] == "active" and armed.exists():
            assert release.wait(25), "missing pre-registration conflicts"
        return consume(event, **kwargs)

    def observed(payload, **kwargs):
        try:
            return start(payload, **kwargs)
        except main.AgentConflict as exc:
            if armed.exists() and str(exc) == "ACP root is not yet registered by Backend":
                refusals.append((payload["idempotency_key"], kwargs["trusted_root_run_id"]))
                assert len(set(refusals)) == 1
                if len(refusals) == 4:
                    print("SLOW_ROOT four pre-effect refusals, same root and key", flush=True)
                    release.set()
            raise

    store.consume_runtime_lifecycle_event = delayed
    store.start_run = observed
