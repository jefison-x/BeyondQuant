import { randomBytes } from "node:crypto";
import type { AcpAgentClaims } from "./acp-auth.js";
import {
  abortAcpToolIngressBeforeDispatch, fetchAcpAgentAuthorize, getAcpAgentBindingStatus,
  observeAcpToolIngress, settleAcpToolIngress, type AcpToolIngressReceipt,
} from "./acp-bridge.js";

export const metadataRead = (tool: string) =>
  tool === "byq_market_data_capabilities" || tool === "byq_market_session_context";

export function managedResearch(tool: string, args: Record<string, unknown>) {
  return metadataRead(tool) || ["byq_market_series", "byq_market_fund_research", "byq_market_index_daily",
    "byq_market_industry_comparison", "byq_market_macro_releases"].includes(tool)
    || (tool === "byq_data_demand_create" && args.purpose === "research" && args.scope_kind === "capability");
}

function resourceId(tool: string, args: Record<string, unknown>): string | undefined {
  if (metadataRead(tool)) return "catalog";
  if (tool === "byq_market_macro_releases") return "CN_MACRO";
  if (tool === "byq_market_industry_comparison") return "SW2021";
  if (tool === "byq_market_series" || tool === "byq_market_fund_research") {
    return typeof args.symbol === "string" ? args.symbol : undefined;
  }
  return Array.isArray(args.symbols) && args.symbols.every(s => typeof s === "string")
    ? (tool === "byq_market_index_daily" ? [...args.symbols].sort() : args.symbols).join(",") : undefined;
}

type Grant = { status: "allowed"; receipt: AcpToolIngressReceipt } | { status: "denied" | "unknown" };

// There is no shared grant cache. Every invocation obtains a new, independently
// settled authorization under the active Backend binding, including page reads.
export async function authorizeResearch(url: string, proof: string, claims: AcpAgentClaims,
  tool: string, args: Record<string, unknown>): Promise<Grant> {
  const unknown = { status: "unknown" } as const;
  if (claims.origin !== "root" || claims.depth !== 0 || !managedResearch(tool, args)) return unknown;
  const resource_id = resourceId(tool, args);
  if (!resource_id) return unknown;
  const binding = await getAcpAgentBindingStatus(url, proof, claims);
  if (binding?.status !== "bound" || binding.receipt.parent_run_id !== null) return unknown;
  const request = { run_id: binding.receipt.agent_run_id, action: tool, resource_type: "market_data", resource_id };
  const id = randomBytes(16).toString("hex");
  const action = "byq_agent_authorize";
  const receipt = await observeAcpToolIngress(url, proof, claims, action, request, fetch, id);
  if (!receipt) {
    await abortAcpToolIngressBeforeDispatch(url, proof, claims, action, request, id);
    return unknown;
  }
  const result = await fetchAcpAgentAuthorize(url, proof, claims, receipt, request);
  const denied = result?.status === "denied";
  const allowed = result?.status === "ok" && result.authorization.authorized === true
    && result.authorization.decision === "allowed";
  const settled = await settleAcpToolIngress(url, proof, claims, receipt,
    denied ? "denied" : allowed ? "settled" : "unknown", fetch, denied ? result.refusal_receipt : undefined);
  if (!settled) return unknown;
  if (allowed) return { status: "allowed", receipt };
  return denied ? { status: "denied" } : unknown;
}
