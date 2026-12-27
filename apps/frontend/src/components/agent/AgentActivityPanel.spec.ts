import { shallowMount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import type { WorkflowActivityPayload } from "@/api/types";
import AgentActivityPanel from "./AgentActivityPanel.vue";

describe("AgentActivityPanel", () => {
  it("keeps the public failure reason and counts only adjacent identical failures from the same turn", () => {
    const failure = "历史查询的截止日期须早于今天";
    const activity = (sequence: number, runId: string, label: string, state: WorkflowActivityPayload["state"] = "failed") => ({
      sequence, timestamp: "2026-08-26T00:00:00Z", runId,
      payload: { schema_version: "workflow-activity.v1" as const, activity_id: String(sequence),
        phase: "select" as const, state, label, arguments: "never-display" },
    });
    const wrapper = shallowMount(AgentActivityPanel, {
      global: { stubs: { ElTag: { template: "<span><slot /></span>" }, ElEmpty: true } },
      props: { activities: [
        activity(1, "a", failure), activity(2, "a", failure),
        activity(3, "a", "请检查基金代码"), activity(4, "a", failure),
        activity(5, "b", failure), activity(6, "b", "读取净值", "completed"),
      ] },
    });
    const steps = wrapper.findAll("li");
    expect(steps).toHaveLength(5);
    expect(steps[0].text()).toContain(failure);
    expect(steps[0].text()).toContain("失败 2 次");
    expect(steps[1].text()).toContain("请检查基金代码");
    expect(steps[4].text()).toContain("步骤已完成");
    expect(wrapper.text()).not.toContain("never-display");
  });

  it("distinguishes rejected parameters, correction, queued work and actual execution failures", () => {
    const states = ["failed", "completed", "waiting", "failed"] as const;
    const labels = ["查询（参数校验未通过，未执行）", "查询（已自动纠正参数）", "补数已排队", "补数执行失败"];
    const activities = states.map((state, sequence) => ({
      sequence, timestamp: "2026-08-26T00:00:00Z",
      payload: { schema_version: "workflow-activity.v1" as const, activity_id: String(sequence),
        phase: "select" as const, state, label: labels[sequence] },
    }));
    const wrapper = shallowMount(AgentActivityPanel, {
      global: { stubs: { ElTag: { template: "<span><slot /></span>" }, ElEmpty: true } },
      props: { activities },
    });
    const steps = wrapper.findAll("li");
    expect(steps[0].text()).not.toContain("失败");
    expect(steps[0].text()).toContain("未执行");
    expect(steps[1].text()).toContain("已自动纠正参数");
    expect(steps[2].text()).toContain("等待补数");
    expect(steps[3].text()).toContain("补数执行失败");
  });

  it("renders public Chinese phase and state labels without internal terminology", () => {
    const wrapper = shallowMount(AgentActivityPanel, {
      global: {
        stubs: {
          ElTag: { template: "<span><slot /></span>" },
          ElEmpty: true,
        },
      },
      props: {
        activities: [
          {
            sequence: 2,
            timestamp: "2026-08-26T00:00:00Z",
            payload: {
              schema_version: "workflow-activity.v1",
              activity_id: `activity_${"a".repeat(64)}`,
              phase: "select",
              state: "completed",
              label: "读取估值数据",
              agent_label: "市场研究 Agent",
              plugin_label: "BeyondQuant MCP",
              skill_label: "市场研究 Skill",
            },
          },
        ],
      },
    });

    expect(wrapper.text()).toContain("读取估值数据");
    expect(wrapper.text()).toContain("研究数据");
    expect(wrapper.text()).toContain("已完成");
    expect(wrapper.text()).toContain("Agent · 市场研究 Agent");
    expect(wrapper.text()).toContain("插件 · BeyondQuant MCP");
    expect(wrapper.text()).toContain("Skill · 市场研究 Skill");
    expect(wrapper.text()).not.toContain("select");
    expect(wrapper.text()).not.toContain("completed");
    expect(wrapper.text()).not.toContain("arguments");
  });
});
