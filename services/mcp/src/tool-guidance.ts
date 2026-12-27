import { researchDates } from "./research-dates.js";
import { z } from "zod";

// The SDK exposes Standard Schema issues to the model. Never forward caller-supplied
// values, unknown key names, arbitrary record paths or a raw validator message.
const identity = "Supply exactly one identity: ";
const taskKey = " alone or the original task_id and idempotency_key together.";
const job = identity + "job_id" + taskKey;
const guidance: Record<string, string> = {
  byq_workflow_card_propose: "Use only fields of one kind: strategy_draft, stock_candidates or optimization. Candidate symbols must be unique.",
  byq_ml_strategy_create: "Match one strategy schema version. For expert routing use unique expert keys, unique training regimes per expert and a fallback referencing an expert key.",
  byq_feedback_get: identity + "feedback_id alone, create + idempotency_key, or update/submit/withdraw + feedback_id + idempotency_key.",
  byq_pool_get: identity + "pool_id alone or creation_kind and idempotency_key together.",
  byq_paper_account_get: identity + "account_id alone or operation + idempotency_key. Include account_id for operations other than create/import.",
  byq_learning_run_get: identity + "run_id" + taskKey,
  byq_evaluation_signal_get: identity + "signal_id" + taskKey,
  byq_lesson_get: identity + "lesson_id" + taskKey,
  byq_data_demand_get: identity + "demand_id, job_id or idempotency_key.",
  byq_index_pool_status: identity + "pool_id or the original idempotency_key.",
  byq_ml_training_get: identity + "training_run_id or the original idempotency_key.",
  byq_factor_job_get: job,
  byq_backtest_get: job,
  byq_optimization_get: job,
  byq_backtest_task_get: identity + "backtest_task_id" + taskKey,
  byq_research_get: identity + "entity_id, watch_id or idempotency_key. Add task_id only for experiment/artifact key reconciliation.",
  byq_market_data_capabilities: "Nest filters under catalog with dataset. For eligible_on use a past YYYYMMDD, omit status, and choose stocks, funds or indices. A positive offset requires the original catalog.version. Limit 1-100.",
  byq_market_index_daily: "Use unique symbols and YYYY-MM-DD dates. For valuation use one qualified index and unique fields. Positive offset requires data_version.",
  byq_market_series: "Check endpoint, exact symbol and YYYYMMDD interval including required period ends. Only single-quarter ALL fina_indicator, income, balancesheet, cashflow allow screen with an endpoint-specific numeric field and min <= max. Financial evidence requires one stock. For flows use one stock except margin (SSE/SZSE/BSE) or moneyflow_hsgt (HSGT). Omit compare_version, metric and screen for these flows. Positive offset requires data_version. Use a single fund code for fund_peer or fund_benchmark, or ALL for the benchmark catalog. fund_filing takes ALL or 2–12 Han characters. Omit compare_version, metric and screen for these three. For fund_screen omit screen. Use .OF/.SH/.SZ codes, a 2–12 Han character theme, category or 场内全部/场外全部. Use #全部 for full scans by theme/category, #深度 for enriched scans or #start-end for 1–40 explicit positions starting at 1.",
  byq_market_fund_research: "Verify the qualified window and symbol. Include as_of_date only and always for NAV, holdings or dividends. nav_basis is NAV-only.",
  byq_market_industry_comparison: "Use YYYY-MM-DD dates. For index comparison supply unique fields and omit mode, industry_code, limit and offset. For mode=breadth omit fields. For aggregate breadth omit industry_code, limit and offset. Only member pages take one six-digit .SI industry_code and optional limit 1-200. Positive offset requires the same data_version.",
  byq_data_demand_create: "Match one preparation schema. Preserve the original idempotency_key (1-128 ASCII letters, digits or ._:- starting with a letter or digit). For capability research match symbols and dates. market_series uses YYYYMMDD and fields=[endpoint]. SW2021 uses YYYY-MM-DD and either unique fields for comparison or industry_code (aggregate or one .SI code) for breadth. Omit paging.",
};

// Reject unknown top-level raw-shape fields. Preserve, JSON schema discovery, parsed defaults,
// refinements and rejection before any tool handler can run.
export function withToolGuidance(name: string, input: z.ZodType | z.ZodRawShape) {
  const schema = input instanceof z.ZodType ? input : z.strictObject(input);
  const standard = schema["~standard"];
  return {
    "~standard": {
      ...standard,
      async validate(value: unknown) {
        const result = await standard.validate(researchDates(name, value));
        if (!result.issues?.length) return result;
        const fields = new Set<string>();
        let unknown = false;
        for (const issue of result.issues) {
          const field = issue.path?.[0];
          if (typeof field === "string" && schema instanceof z.ZodObject && Object.hasOwn(schema.shape, field)) {
            fields.add(field);
          }
          if ("code" in issue && issue.code === "unrecognized_keys") unknown = true;
        }
        const prefix = (unknown ? "Remove unrecognized keys. " : "")
          + (fields.size ? "Check " + [...fields].slice(0, 6).join(", ") + ". " : "");
        const hint = guidance[name] ?? "Check required fields, types, formats and bounds against this tool's input schema.";
        return { issues: [{ message: prefix + hint }] };
      },
    },
  };
}
