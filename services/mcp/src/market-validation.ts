import { z } from "zod";

// Backend validation details may include rejected input or provider messages.
// Only transmit named constraints and a valid historical cutoff to the model.
const hints = {
  historical_date_required: "仅在用户未指定截止日时使用 latest_allowed_date，保持起始日不变。用户明确指定日期时说明限制，不擅自改期。",
  invalid_date_range: "核对起止日期和日期格式，不反复缩短区间试探。",
  period_end_required: "区间应覆盖对应的月末或季末。全市场财务筛选仅允许一个季末。",
  invalid_symbol: "请按能力目录核对接口与标的类型，不通过修改日期重试。",
  unsupported_symbol: "当前接口不支持此类标的，请核对能力目录。",
  unsupported_endpoint: "当前接口不在可用范围内，请核对能力目录。",
  invalid_screen: "仅对单季全市场财务数据使用 screen，并核对字段及上下限。",
};
const fields = z.enum(["start_date", "end_date", "as_of_date", "trade_date", "symbol", "symbols", "endpoint", "fields", "screen"]);
const detailSchema = z.discriminatedUnion("code", [
  z.object({
    code: z.literal("historical_date_required"),
    field: z.enum(["as_of_date", "end_date", "trade_date"]),
    latest_allowed_date: z.string().regex(/^(?!0000)\d{8}$/).refine(day =>
      z.iso.date().safeParse(day.slice(0, 4) + "-" + day.slice(4, 6) + "-" + day.slice(6)).success),
  }),
  z.object({ code: z.enum(["invalid_symbol", "unsupported_symbol", "unsupported_endpoint",
    "invalid_date_range", "invalid_screen", "period_end_required"]), field: fields }),
]);

export function marketValidation(status: number, payload: object) {
  if (status !== 422) return {};
  const detail = detailSchema.safeParse((payload as {detail?: unknown}).detail);
  if (!detail.success) {
    return { retry_same_request: false, guidance: "核对能力目录与参数，无法确定原因时停止尝试并说明缺口。" };
  }
  return { retry_same_request: false, validation: detail.data, guidance: hints[detail.data.code] };
}
