import type { MarketDataCapabilities } from "@/api/types";
import { formatChinaTime } from "@/time";

export function evidenceTime(value: string | null | undefined) {
  if (!value || !Number.isFinite(Date.parse(value))) return "";
  return formatChinaTime(value);
}

type Access = MarketDataCapabilities["datasets"][number]["availability"]["provider_access"];

export function evidenceLabel(record: Access | undefined) {
  if (!record || !evidenceTime(record.checked_at) || !record.source) return "接口权限未核验";
  if (record.source === "access_log") {
    return record.status === "passed" ? "当时连接通过，返回行数未知" : "接口权限未核验";
  }
  switch (record.status) {
    case "observed": return "该次请求已返回数据";
    case "empty": return "接口已响应，未返回数据";
    case "denied": return "该次请求被拒绝";
    case "rate_limited": return "该次请求触发限流";
    case "unavailable": return "该次请求未能完成";
    default: return "接口权限未核验";
  }
}

export function dailyConnectionLabel(result: Record<string, unknown>) {
  if (result.endpoint !== "daily" || result.status !== "passed") return "连接结果待核对";
  if (result.row_count === 0) return "日线接口已响应，未返回数据";
  if (typeof result.row_count === "number" && Number.isSafeInteger(result.row_count) && result.row_count > 0) {
    return "日线接口已返回数据";
  }
  return "日线接口已响应，返回行数未知";
}
