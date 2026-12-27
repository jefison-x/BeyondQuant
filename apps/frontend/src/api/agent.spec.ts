import { afterEach, describe, expect, it, vi } from "vitest";
import {
  AgentRequestError, cancelSession, createAgentSession, deleteAgentSession, getAgentExecutionOptions,
  getAgentSession, listAgentSessions, streamWorkflowEvents, submitTurn, updateAgentExecutionOptions, updateAgentSession,
} from "./agent";

describe("agent api client", () => {
  afterEach(() => vi.restoreAllMocks());

  it("preserves an unknown prompt receipt as distinct from rejection", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ error: {
      code: "prompt_outcome_unknown", message: "请先核对原会话，勿重复发送。",
    } }), { status: 502 })));
    const failure = await submitTurn("s1", "原问题", "").catch(error => error);
    expect(failure.code).toBe("prompt_outcome_unknown");
    expect(failure.message).toContain("勿重复发送");
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("preserves the safe maintenance code and message from Product API", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({error: {
      code: "chat_maintenance", message: "小巴正在维护，输入已保留，请稍后重试。",
    }}), {status: 503})));
    const failure = await submitTurn("s1", "保留输入", "").catch(error => error);
    expect(failure).toBeInstanceOf(AgentRequestError);
    expect(failure.status).toBe(503);
    expect(failure.code).toBe("chat_maintenance");
    expect(failure.message).toContain("输入已保留");
  });

  it("creates a product session with the session cookie", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ session_id: "s1", trace_id: "t1", status: "ready" }), { status: 201 }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const session = await createAgentSession("test-token");
    expect(session.session_id).toBe("s1");
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/agent/sessions",
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("submits only prompt content to the product turn boundary", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ accepted: true }), { status: 202 }));
    vi.stubGlobal("fetch", fetchMock);
    await submitTurn("s1", "hello", "test-token");
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/agent/sessions/s1/turns",
      expect.objectContaining({ body: JSON.stringify({ content: "hello" }) }),
    );
  });

  it("binds a confirmed same-session retry to the failed terminal", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ accepted: true }), { status: 202 }));
    vi.stubGlobal("fetch", fetchMock);
    await submitTurn("s1", "原问题", "", 42);
    expect(fetchMock).toHaveBeenCalledWith("/v1/agent/sessions/s1/turns",
      expect.objectContaining({ body: JSON.stringify({ content: "原问题", retry_terminal_sequence: 42 }) }));
  });

  it("sends the cancellation mode without exposing provider or DSH details", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ status: "cancelled" }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await cancelSession("s1", "soft", "test-token");
    expect(String(fetchMock.mock.calls[0][1]?.body)).not.toContain("deepseek");
  });

  it("reads authoritative user execution options through Product API", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      schema_version: "agent-execution-options.v1", scope: "user",
      owner_principal: "alice", revision: 0,
      options: { auto_continue: true }, updated_at: null,
    })));
    vi.stubGlobal("fetch", fetchMock);

    await getAgentExecutionOptions("test-token");

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/product/settings/agent-execution-options",
      expect.objectContaining({ credentials: "include" }),
    );
  });

  it("updates the complete execution options at the expected revision", async () => {
    const payload = {
      schema_version: "agent-execution-options.v1" as const,
      expected_revision: 4,
      options: {
        auto_continue: false,
        max_provider_calls: 12,
        max_provider_attempts: null,
        max_tool_calls: null,
        max_concurrent_provider_calls: null,
        max_input_bytes_per_call: null,
        max_input_bytes_total: null,
        max_output_tokens_per_call: null,
        max_output_tokens_total: null,
        max_tool_payload_bytes_per_call: null,
        max_tool_payload_bytes_total: null,
        max_continuations: null,
        max_runtime_seconds: null,
        max_no_progress_seconds: null,
        max_child_runtime_seconds: null,
        max_child_no_progress_seconds: null,
      },
    };
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({
      schema_version: "agent-execution-options.v1", scope: "user",
      owner_principal: "alice", revision: 5,
      options: payload.options, updated_at: "2026-10-15T00:00:00Z",
    })));
    vi.stubGlobal("fetch", fetchMock);

    await updateAgentExecutionOptions(payload, "test-token");

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/product/settings/agent-execution-options",
      expect.objectContaining({
        method: "PUT",
        credentials: "include",
        body: JSON.stringify(payload),
      }),
    );
  });

  it("deletes a durable conversation instead of treating deletion as archive", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ session_id: "c1", status: "deleted" }), { status: 200 }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await deleteAgentSession("c1", "token");

    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/agent/sessions/c1",
      expect.objectContaining({ method: "DELETE", credentials: "include" }),
    );
  });

  it("loads and updates only the durable conversation projection", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ sessions: [], total: 0, limit: 20, offset: 0 })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ conversation: { session_id: "c1" }, messages: [], events: [] })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ session: { session_id: "c1", title: "新标题" } })));
    vi.stubGlobal("fetch", fetchMock);
    await listAgentSessions("token", { status: "archived", search: "动量", limit: 20 });
    await getAgentSession("c1", "token");
    await updateAgentSession("c1", { title: "新标题", pinned: true }, "token");

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/agent/sessions?status=archived&search=%E5%8A%A8%E9%87%8F&limit=20");
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/agent/sessions/c1");
    expect(fetchMock.mock.calls[2][1]).toEqual(expect.objectContaining({ method: "PATCH" }));
    expect(String(fetchMock.mock.calls[2][1]?.body)).not.toContain("runtime");
  });

  it("reports an unexpected workflow stream end so the caller can reconnect", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(
      'id: 3\nevent: workflow-trace\ndata: {"session_id":"s1","sequence":3,"kind":"session.result","payload":{}}\n\n',
      { status: 200, headers: { "content-type": "text/event-stream" } },
    )));
    const events: unknown[] = [];
    await expect(streamWorkflowEvents("s1", "token", (event) => events.push(event), "2"))
      .rejects.toThrow("workflow stream ended");
    expect(events).toHaveLength(1);
  });

  it("preserves a workflow stream status so authorization failures are not retried", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 403 })));
    const failure = await streamWorkflowEvents("s1", "token", () => undefined).catch((error) => error);
    expect(failure).toBeInstanceOf(AgentRequestError);
    expect(failure.status).toBe(403);
  });

  it("preserves the Product code for an ended session without treating every 409 alike", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      error: { code: "agent_session_interrupted", message: "Start a new Agent session" },
    }), { status: 409, headers: { "content-type": "application/json" } })));
    const failure = await streamWorkflowEvents("s1", "token", () => undefined).catch((error) => error);
    expect(failure).toBeInstanceOf(AgentRequestError);
    expect(failure.code).toBe("agent_session_interrupted");
    expect(failure.status).toBe(409);
  });
});
