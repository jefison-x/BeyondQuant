"""Run the production Gateway v3 consumer against isolated Backend and Runtime.

Only service transports and normalized trace inputs are supplied by the
qualification harness. The Gateway registry, validation, claim, dispatch and
receipt decisions execute in the production implementation.
"""
from urllib.parse import urlsplit

from actual_gateway.app import main as gateway


def consume(runtime, context, client, transcript, before_submit=None, *, project_only=False):
    """Project verified history or consume one peek and return any submitted IDs.

    context uses Gateway keys owner, workspace_id, conversation_id, session_id,
    trace_id. before_submit(instruction) starts the synthetic model endpoint.
    """
    assert __debug__
    g = gateway
    session_id = context["session_id"]
    cid = context["conversation_id"]
    epoch = runtime.require_current_backend_authority()
    g._set_runtime_authority_state(ready=True, boot_id=runtime.boot_id, authority_epoch=epoch)
    session = g.ProductSession(cid, session_id, context["trace_id"], g.Principal(subject=context["owner"]),
                               workspace_id=context["workspace_id"], boot_id=runtime.boot_id)
    g.product_sessions.add(session)
    # Bind just the transport to the private Backend socket. The Gateway
    # constructs and validates all Backend requests and authority headers.
    original_http = g.httpx
    original_get = g._continuation_adapter_get
    original_post = g._adapter_post
    result = {}

    class Transport:
        HTTPError = original_http.HTTPError
        HTTPStatusError = original_http.HTTPStatusError
        Request = original_http.Request
        Response = original_http.Response

        @staticmethod
        def get(url, **kwargs):
            assert url == g.RUNTIME_ADAPTER_URL + g.RUNTIME_ADAPTER_AUTHORITY_PATH
            return original_http.Response(200, json=runtime.authority_identity(),
                                          request=original_http.Request("GET", url))

        @staticmethod
        def request(method, url, **kwargs):
            return client.request(method, urlsplit(url).path, **kwargs)

    def adapter_get(path, params=None):
        prefix = f"/internal/runtime/sessions/{session_id}/"
        assert path.startswith(prefix)
        suffix = path[len(prefix):]
        if suffix == "continuation-qualification":
            return {"task_ready_qualified": runtime.task_ready_qualified(runtime._get(session_id))}
        if suffix.startswith("continuation-receipt/"):
            return runtime.continuation_receipt(session_id, suffix.split("/")[-1])
        if suffix == "prompts/reconcile":
            return runtime.reconcile_prompt(session_id, params["idempotency_key"], params["content_sha256"])
        raise AssertionError(suffix)

    def adapter_post(path, *, payload=None, timeout=20.0):
        assert path == f"/internal/runtime/sessions/{session_id}/prompt"
        assert before_submit is not None and not result
        assert payload["conversation_context"] == transcript
        before_submit(payload["content"])
        root = runtime.submit_prompt(session_id, payload["content"],
            conversation_context=payload["conversation_context"],
            idempotency_key=payload["idempotency_key"], require_model_key=payload["require_model_key"],
            continuation_budget=payload["continuation_budget"])
        result.update(run_id=root, reservation_id=payload["idempotency_key"])
        return {"accepted": True, "run_id": root}

    try:
        g.httpx = Transport()
        g._continuation_adapter_get = adapter_get
        g._adapter_post = adapter_post
        g.require_runtime_authority()
        if project_only:
            verified = g._runtime_conversation_payload(session)["conversation_context"]
            assert verified == transcript
            print("PASS Gateway attested history", len(verified))
            return verified
        g._consume_admitted_task_continuation(context, allow_legacy=False)
        return result
    finally:
        g.httpx = original_http
        g._continuation_adapter_get = original_get
        g._adapter_post = original_post
        g.product_sessions.remove_owned(cid, session.principal)


def acknowledge(runtime, context, previous, recovered):
    """Replay exact public events through Gateway before ACKing the durable boundary."""
    g = gateway
    session_id = context["session_id"]
    session = g.ProductSession(context["conversation_id"], session_id, context["trace_id"],
                               g.Principal(subject=context["owner"]),
                               workspace_id=context["workspace_id"], boot_id=runtime.boot_id)
    for event in previous["events"]:
        projected = g.project_workflow_event(event, backend_get=lambda path: None,
            revision_for=lambda card_id: g.trace_store.next_card_revision(session_id, card_id))
        g.trace_store.append(projected)
    tail = g.trace_store.read(session_id)[-1]
    assert tail["sequence"] == previous["sequence"] and tail["kind"] == "session.closed"

    def recover(path, *, payload, timeout):
        assert path == f"/internal/runtime/sessions/{session_id}/recover"
        return runtime.recover_acp_session(session_id, **payload)

    original = g._adapter_post
    try:
        g._adapter_post = recover
        g._append_and_ack_recovery_boundary(session, recovered, previous["receipt"],
                                            runtime.recovery_binding(session_id))
    finally:
        g._adapter_post = original
    tail = g.trace_store.read(session_id)[-1]
    assert tail["sequence"] == previous["sequence"] + 1 and tail["kind"] == "session.reattached"
    print("PASS Gateway persisted release and reattachment before ACK")
