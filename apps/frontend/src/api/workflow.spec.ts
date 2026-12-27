import { describe, expect, it } from "vitest";
import { foldWorkflowCards, workflowActivities, workflowOutcomes, workflowRunState, workflowWaiting } from "./workflow";
import type { WorkflowTraceEvent } from "./types";

function event(sequence: number, kind: string, payload: Record<string, unknown>): WorkflowTraceEvent {
  return {
    trace_id: "trace-1",
    session_id: "session-1",
    sequence,
    timestamp: "2026-08-22T00:00:00Z",
    kind,
    source: "runtime-adapter",
    payload,
  };
}

describe("workflow projections", () => {
  it.each([
    ["model-service-unavailable", "暂时不可用"],
    ["model-service-rate-limited", "请求频率"],
    ["model-initial-connection-failed", "首个模型请求未发出"],
    ["model-connection-failed", "未能连接模型服务"],
    ["model-balance-insufficient", "余额不足"],
    ["model-service-auth-failed", "验证未通过"],
  ])("describes %s with a stable diagnostic reference and no automatic retry", (code, label) => {
    const events = [event(1, "session.started", { run_id: "run-1" }),
      event(2, "session.failed", { code, run_id: "run-1", retryable: false, error: "private upstream body" })];
    const outcome = workflowOutcomes(events, "session-1")[0];
    expect(outcome.message).toContain(label);
    expect(outcome.message).toContain("不会自动重发");
    expect(outcome.diagnosticId).toBe("trace-1:2");
    expect(JSON.stringify(outcome)).not.toContain("private upstream body");
    expect(workflowRunState(events).retryable).toBe(false);
  });
  it("shows provider rejection without exposing upstream details or suggesting blind retry", () => {
    const events = [event(1, "session.started", {}), event(2, "session.failed", {
      code: "model-request-rejected", retryable: false, error: "secret upstream body",
    })];
    const message = workflowOutcomes(events, "session-1")[0].message;
    expect(message).toContain("检查模型接入配置");
    expect(message).not.toContain("secret");
    expect(workflowRunState(events).retryable).toBe(false);
  });
  it.each(["domain-correction-stopped", "domain-call-reference-unproven", "domain-call-retention-bound"])(
    "keeps %s as a stopped outcome without blind retry", code => {
      const events = [event(1, "session.started", {}), event(2, "session.failed", { code, retryable: false })];
      expect(workflowOutcomes(events, "session-1")[0].message).toContain("停止");
      expect(workflowOutcomes(events, "session-1")[0].message).not.toContain("直接重试");
      expect(workflowRunState(events).retryable).toBe(false);
    });
  it("shows bounded waiting separately and clears it on terminal or next turn", () => {
    const wait = event(2, "session.waiting", { run_id: "run", elapsed_seconds: 60, last_activity_seconds: 20 });
    expect(workflowWaiting([event(1, "session.started", {}), wait], "session-1")).toEqual({ elapsed: 60, quiet: 20 });
    expect(workflowWaiting([wait], "other")).toBeNull();
    expect(workflowWaiting([wait, event(3, "session.result", {})], "session-1")).toBeNull();
    expect(workflowWaiting([wait, event(3, "session.started", {})], "session-1")).toBeNull();
    expect(workflowWaiting([event(2, "session.waiting", { elapsed_seconds: -1, last_activity_seconds: 20 })], "session-1")).toBeNull();
  });
  it("keeps the current run's waiting state when an older run settles late", () => {
    expect(workflowWaiting([
      event(1, "session.started", { run_id: "run-current" }),
      event(2, "session.waiting", { run_id: "run-current", elapsed_seconds: 60, last_activity_seconds: 20 }),
      event(3, "session.result.discarded", { run_id: "run-old" }),
    ], "session-1")).toEqual({ elapsed: 60, quiet: 20 });
  });
  it("replays every historical outcome after later success without raw errors or duplicates", () => {
    const failure = event(2, "session.failed", { code: "runtime-subagent-timeout", error: "private-secret" });
    const events = [
      event(1, "session.started", {}), failure, event(3, "session.ready", {}),
      event(4, "session.started", {}), event(5, "session.cancelled", {}),
      event(6, "session.result.discarded", { reason: "private-secret" }),
      event(7, "session.started", {}), event(8, "session.result", {}), failure,
      { ...event(9, "session.failed", {}), session_id: "other-session" },
    ];
    const outcomes = workflowOutcomes([...events].reverse(), "session-1");
    expect(outcomes.map(item => item.sequence)).toEqual([2, 5, 6]);
    expect(outcomes.every(item => item.laterTurnStarted)).toBe(true);
    expect(outcomes[0].message).toContain("专项分析");
    expect(JSON.stringify(outcomes)).not.toContain("private-secret");
    expect(workflowOutcomes(events, "missing-session")).toEqual([]);
    expect(workflowOutcomes([failure, event(3, "session.resumed", {})], "session-1")[0].laterTurnStarted).toBe(false);
    for (const code of ["unknown-private-secret", "constructor", "__proto__"]) {
      expect(workflowOutcomes([event(2, "session.failed", { code })], "session-1")[0].message).toContain("本轮运行未能完成");
    }
  });

  it("permits an explicit new instruction after a known budget exhaustion without a blind retry", () => {
    const events = [event(1, "session.started", {}),
      event(2, "session.failed", { code: "budget-exhausted", retryable: false })];
    const message = workflowOutcomes(events, "session-1")[0].message;
    expect(message).toContain("预算");
    expect(message).toContain("明确重述");
    expect(message).not.toContain("直接重试");
    expect(workflowRunState(events)).toEqual(expect.objectContaining({
      running: false, failed: true, retryable: false, failureCode: "budget-exhausted",
    }));
  });

  it("explains a transport failure without claiming the failed request will be replayed", () => {
    const message = workflowOutcomes([event(2, "session.failed", {
      code: "runtime-transport-failed", reason: "private-secret", retryable: false,
    })], "session-1")[0].message;
    expect(message).toContain("运行连接异常");
    expect(message).toContain("不会自动重发");
    expect(message).toContain("先核实上一轮状态");
    expect(message).not.toContain("private-secret");
  });

  it("folds cards by stable identity and highest revision", () => {
    const common = {
      schema_version: "workflow-card.v1",
      card_id: `card_${"a".repeat(64)}`,
      authority: "proposal",
      title: "草稿",
      truncated: false,
      name: "双均线",
      summary: "趋势",
    };
    const cards = foldWorkflowCards([
      event(1, "agent.card.strategy_draft", { ...common, revision: 1 }),
      event(2, "agent.card.strategy_draft", { ...common, revision: 2, title: "更新草稿" }),
    ]);
    expect(cards).toHaveLength(1);
    expect(cards[0].payload.title).toBe("更新草稿");
  });

  it("reads only normalized public activities", () => {
    const activities = workflowActivities([
      event(1, "agent.activity", {
        schema_version: "workflow-activity.v1",
        activity_id: `activity_${"b".repeat(64)}`,
        phase: "strategy",
        state: "started",
        label: "校验策略",
      }),
      event(2, "private.reasoning", { text: "hidden" }),
    ]);
    expect(activities).toHaveLength(1);
    expect(JSON.stringify(activities)).not.toContain("hidden");
  });

  it("closes orphaned public activities when the run has a terminal event", () => {
    const activities = workflowActivities([
      event(1, "agent.activity", {
        schema_version: "workflow-activity.v1",
        activity_id: `activity_${"c".repeat(64)}`,
        phase: "understand",
        state: "started",
        label: "理解请求",
      }),
      event(2, "session.failed", { code: "model-run-failed", retryable: true }),
    ]);
    expect(activities[0].payload.state).toBe("failed");
  });
  it("does not close a current activity for a late terminal event from an older run", () => {
    const activities = workflowActivities([
      event(1, "session.started", { run_id: "run-current" }),
      event(2, "agent.activity", {
        schema_version: "workflow-activity.v1", activity_id: "current-activity",
        phase: "understand", state: "started", label: "理解请求",
      }),
      event(3, "session.failed", { run_id: "run-old", code: "model-run-failed" }),
    ]);
    expect(activities[0].payload.state).toBe("started");
  });

  it("derives a replay-safe running state from lifecycle events", () => {
    expect(workflowRunState([event(3, "session.started", {})])).toEqual(expect.objectContaining({
      running: true, answerStarted: false,
    }));
    expect(workflowRunState([
      event(3, "session.started", {}), event(5, "agent.output.delta", { delta: "最终回答" }),
    ])).toEqual(expect.objectContaining({ running: true, answerStarted: true }));
    expect(workflowRunState([
      event(3, "session.started", {}), event(5, "agent.output.delta", { delta: "最终回答" }),
      event(7, "session.result", {}),
    ])).toEqual(expect.objectContaining({ running: false, answerStarted: false }));
    expect(workflowRunState([
      event(3, "session.started", {}), event(5, "agent.output.delta", { delta: "上一轮回答" }),
      event(7, "session.cancelled", {}), event(9, "session.started", {}),
    ])).toEqual(expect.objectContaining({ running: true, answerStarted: false }));
    expect(workflowRunState([
      event(3, "session.started", {}), event(7, "session.failed", { code: "model-run-failed", retryable: true }),
    ])).toEqual(expect.objectContaining({ running: false, failed: true, retryable: true }));
    expect(workflowRunState([
      event(3, "session.started", {}), event(7, "session.failed", { code: "model-run-failed", retryable: true }),
      event(8, "session.ready", { status: "ready" }),
      event(9, "session.resumed", { status: "ready" }),
    ])).toEqual(expect.objectContaining({
      running: false, failed: true, retryable: true, failureCode: "model-run-failed",
    }));
    expect(workflowRunState([
      event(3, "session.started", {}), event(7, "session.failed", { code: "model-run-failed", retryable: true }),
      event(8, "session.ready", { status: "ready" }), event(9, "session.started", {}),
    ])).toEqual(expect.objectContaining({ running: true, failed: false, retryable: false }));
  });

  it("does not let an old run's late discarded result settle the current run after replay", () => {
    expect(workflowRunState([
      event(1, "session.started", { run_id: "run-old" }),
      event(2, "session.cancelled", { mode: "soft", run_id: "run-old" }),
      event(3, "session.started", { run_id: "run-current" }),
      event(4, "session.result.discarded", { reason: "soft-cancelled", run_id: "run-old" }),
    ])).toEqual(expect.objectContaining({ running: true, answerStarted: false, failed: false }));
  });
});

describe("temporary research status", () => {
  const activity = (sequence: number, state: string) => event(sequence, "agent.activity", {
    schema_version: "workflow-activity.v1", activity_id: "step", phase: "tool", label: "核对行情", state,
  });
  const start = event(1, "session.started", { run_id: "current" });
  const wait = event(3, "session.waiting", { run_id: "current", elapsed_seconds: 60, last_activity_seconds: 20 });

  it("does not revive a completed step with late progress", () => {
    const events = [start, activity(2, "started"), activity(4, "completed"), activity(5, "progress")];
    expect(workflowActivities(events.reverse())[0].payload.state).toBe("completed");
  });

  it("preserves the last business receipt without reviving progress after a terminal", () => {
    const events = [start, activity(2, "waiting"), event(4, "session.result", { run_id: "current" }), activity(5, "progress")];
    expect(workflowActivities(events)[0].payload.state).toBe("waiting");
  });

  it("keeps late steps with the old run while the next question waits", () => {
    const next = event(4, "session.started", { run_id: "next" });
    const nextWait = event(5, "session.waiting", { ...wait.payload, run_id: "next" });
    // Public answer fragments carry no run ID. Runtime fences callbacks before
    // publication. A fragment delivered out of order keeps its original sequence.
    const events = [start, activity(2, "started"),
      next, nextWait, activity(6, "progress"), activity(7, "completed"),
      event(3, "agent.output.delta", {
        schema_version: "workflow-answer.v1", channel: "answer", delta: "旧回答", truncated: false,
      })];
    expect(workflowWaiting(events, "session-1")).toEqual({ elapsed: 60, quiet: 20 });
    expect(workflowActivities(events).map(step => step.runId)).toEqual(["current"]);
    const restarted = [...events, activity(9, "started")];
    expect(workflowActivities(restarted).at(-1)).toMatchObject({ runId: "next", payload: { state: "started" } });
    expect(workflowWaiting(restarted, "session-1")).toBeNull();
  });

  it("ignores stale progress after a receipt during a wait", () => {
    expect(workflowWaiting([start, activity(2, "completed"), wait, activity(4, "progress")], "session-1"))
      .toEqual({ elapsed: 60, quiet: 20 });
  });

  it("clears a wait when public progress or an answer resumes", () => {
    for (const next of [activity(4, "progress"), event(4, "agent.output.delta", { delta: "回复" })]) {
      expect(workflowWaiting([start, wait, next], "session-1")).toBeNull();
    }
  });
});
