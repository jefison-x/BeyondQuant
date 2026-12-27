"""End-to-end answer normalization with actual typed MCP reply envelopes."""
import pytest

from app.normalization import NormalizationState
from tests.test_fund_projection import emit, read
from tests.test_answer_integrity import TOOL, answer


def series(endpoint, symbol, stats):
    return dict(service="beyondquant-mcp", status="ok", state="ready", endpoint=endpoint,
                symbol=symbol, start_date="20210101", end_date="20251231",
                total_rows=20, data_version="a"*64, analysis=stats,
                integrity=dict(status="complete", observed_count=20, missing_count=0,
                               expected_count=20, segment_count=2))


def quote():
    return series("index_daily", "000300.SH", {
        "first": {"date": "20251103", "value": 4653.4028},
        "last": {"date": "20251128", "value": 4526.6616},
        "min": {"date": "20251124", "value": 4448.0478},
        "max": {"date": "20251113", "value": 4702.0738},
        "total_return_pct": -2.723624, "first_to_min_pct": -4.413007,
        "max_drawdown_pct": -5.402425, "notes": ["不要输出PRIVATE"],
    })


def test_render_price_backend_values_and_keep_analysis():
    s = NormalizationState()
    read(s, TOOL, quote())
    text = answer(s, "首日到低点跌幅约 −4.4131%。这和最大回撤口径不同。")
    assert "4.4131" not in text and "-4.413007%" in text
    assert "-5.402425%" in text and "2025-11-24" in text
    assert "这和最大回撤口径不同" in text and "PRIVATE" not in text
    assert answer(s, "继续") == "继续"


def test_gdp_same_numbers_are_not_valid_proof_of_a_different_period():
    s = NormalizationState()
    rows = [{"quarter": "2021Q4", "provider_yoy_pct": 8.6, "single_quarter_yoy_pct": 4.5},
            {"quarter": "2025Q4", "provider_yoy_pct": 5.0, "single_quarter_yoy_pct": 4.5}]
    read(s, TOOL, series("cn_gdp", "GDP", {"change": -13.9, "macro": {
        "rows": rows, "official": {"published_at": "2026-01-20T10:00:00+08:00"},
        "comparisons": [{"field": "provider_yoy_pct", "start": "2021Q4", "end": "2025Q4",
                         "delta_pp": -3.6}]}}))
    text = answer(s, "2021Q4 至 2025Q4 为 -13.9 个百分点。不能确定当时已发布。")
    assert "-13.9" not in text and "-3.6" in text and "2021Q4" in text and "2025Q4" in text
    assert "单季" in text and "不能确定当时已发布" in text


@pytest.mark.parametrize("overrides", [{"failed": True}, {"root": False}, {"tool": "mock__byq_market_series"}])
def test_only_trusted_current_turn_tools(overrides):
    s = NormalizationState()
    read(s, result=quote(), **{"tool": TOOL, **overrides})
    assert answer(s, "等待补数。") == "等待补数。"


def test_no_model_values_on_partial_pending_or_bad_snapshot():
    for change in [dict(state="not_prepared"), dict(state="version_changed"), dict(data_version="bad")]:
        s = NormalizationState()
        read(s, TOOL, dict(quote(), **change))
        assert answer(s, "已申请补数，等待核验。") == "已申请补数，等待核验。"
    s = NormalizationState()
    read(s, TOOL, dict(quote(), integrity=dict(status="partial", missing_count=1)))
    assert "缺" in answer(s, "涨幅 5.0%。")


def test_roe_ranking_refuses_transposed_tickers_and_preserves_limitations():
    stats = dict(unit="%", field="roe", count=4680, valid_count=4634, matched_count=4634,
                 ranking=[{"symbol": "002473.SZ", "value": 800.6305}])
    state = NormalizationState()
    read(state, TOOL, series("fina_indicator", "ALL", stats))
    text = answer(state, "|证券|ROE|\n|---|---|\n|002437.SZ|800.6305%|\n不能证明当时可交易。")
    assert "002437.SZ" not in text and "002473.SZ" in text and "800.6305" in text
    assert "4680" in text and "4634" in text and "不能证明当时可交易" in text


def test_two_receipts_with_bounded_server_side_comparison():
    state = NormalizationState()
    q = quote()
    left = {k: q[k] for k in ("data_version", "start_date", "end_date", "symbol")}
    right = dict(left, data_version="b"*64, symbol="000905.SH")
    q["analysis"]["comparison"] = dict(state="ready", left=left, right=right,
        comparison=dict(left_return_pct=-2.723624, right_return_pct=1.0, excess_return_pp=-3.723624,
                        pairs=19, correlation=0.28))
    read(state, TOOL, q)
    read(state, TOOL, q)
    out = answer(state, "同期差 12.0 个百分点。")
    assert "12.0" not in out and out.count("-3.723624") == 1
    assert "000905.SH" in out and "0.28" in out
    left["data_version"] = "c"*64
    read(state, TOOL, q)
    out = answer(state, "同期差 12.0 个百分点。")
    assert "-3.723624" not in out and "版本不匹配" in out


def test_industry_ranking_from_whole_cohort():
    state = NormalizationState()
    payload = dict(service="beyondquant-mcp", status="ok", state="ready", data_version="c"*64,
                   session_dates=["20251201", "20251219"], up_ratio_denominator="participants",
                   industries=[dict(index_code="801780.SI", industry_name="银行", base_members=42,
                                    up=4, participants=42, up_pct=9.52381)],
                   top_members=[dict(symbol="601187.SH", name="厦门银行", return_pct=5.986597)])
    read(state, "mcp__byq__byq_market_industry_comparison", payload)
    out = answer(state, "银行仅 13.00% 上涨。上涨面较窄。")
    assert "13.00" not in out and "9.52381%" in out and "厦门银行" in out and "5.986597%" in out
    assert "上涨面较窄" in out


def test_fund_denominator_and_gaps_from_receipt():
    state = NormalizationState()
    stats = dict(global_ranking=[dict(rank=1, fund_code="166011.SZ", return_pct=13.8991)],
                 count=2321, eligible_count=2079, excluded_count=242,
                 exclusion_counts={"基期尚未上市": 4, "UNTRUSTED": 5}, basis="price")
    read(state, TOOL, series("fund_screen", "场内全部", stats))
    text = answer(state, "总共 1999 只可比。")
    assert "1999" not in text and "2079" in text and "13.8991%" in text
    assert "UNTRUSTED" not in text and "基期尚未上市" in text


def test_reject_unverified_followup_without_reusing_a_prior_answer():
    from app.quantitative_answer import requests_market_computation
    s = NormalizationState()
    s.market_computation = requests_market_computation("仅基于上一轮指数，重新计算跌幅。")
    text = answer(s, "较区间首日下跌 4.41%。")
    assert "4.41" not in text and "未取得" in text
    assert not s.market_computation
    assert answer(s, "预计有 50% 的机会。") == "预计有 50% 的机会。"


def test_local_macro_temporal_scope_and_units():
    s = NormalizationState()
    stats = {"field_statistics": {"1y": {"label": "1年期（%）", "valid": 5, "last_period": "20251120",
             "last": 3.0, "first": 3.1, "first_period": "20250720", "delta": -10, "delta_unit": "基点"}}}
    payload = series("macro_local", "LPR", stats)
    read(s, TOOL, payload)
    text = answer(s, "利率下降了 1 基点。利率下行不能证明放贷增长。")
    assert "1 基点" not in text and "-10 基点" in text and "3.1" in text and "不能证明" in text


def test_pmi_preserves_status_without_user_recomputation():
    s = NormalizationState()
    stats = {"macro": {"rows": [dict(month="202504", pmi=49.8, change_points=0.6,
                                      distance_to_50_points=-0.2, streak_months=2, state="低于临界点")]}}
    read(s, TOOL, series("cn_pmi", "PMI", stats))
    text = answer(s, "本月提升 1.2 个点。仍低于临界点。")
    assert "收缩" in text
    assert "1.2" not in text and "49.8" in text and "-0.2" in text and "仍低于临界点" in text


def test_no_projection_for_unsettled_or_stale_parent():
    s = NormalizationState()
    read(s, TOOL, quote())
    emit(s, "assistant.message", answer_text="跌幅 97.5%。", assembled_message=True)
    assert not emit(s, "turn.end", terminal_reason="failed")
    assert s.projections == []
    assert answer(s, "下一轮") == "下一轮"


def test_verified_gdp_correlation_uses_one_official_vintage_and_aligned_periods():
    state = NormalizationState()
    receipt = series("macro_local", "SOCIAL_FINANCING", {"field_statistics": {}})
    left = {k: receipt[k] for k in ("data_version", "start_date", "end_date", "symbol")}
    right = dict(left, data_version="f"*64, symbol="NBS_GDP")
    receipt["analysis"]["comparison"] = dict(state="ready", left=left, right=right,
        comparison=dict(frequency="quarter", first_period="2021Q1", last_period="2025Q4", pairs=20,
                        correlation=0.42, gdp_basis="unused", gdp_edition="official"))
    read(state, TOOL, receipt)
    out = answer(state, "GDP 相关性为 0.09。")
    assert "0.42" in out and "0.09" not in out and "单季实际同比" in out
    assert "社会融资规模" in out and "2025Q4" in out


@pytest.mark.parametrize("prompt,claim", [
    ("M1-M2剪刀差", "增加 20.6 个百分点。"),
    ("GDP同比是多少", "同比增长八成。"),
    ("每份收益多少", "份额收益 999%。"),
])
def test_followup_needs_receipt(prompt, claim):
    from app.quantitative_answer import requests_market_computation
    state = NormalizationState(market_computation=requests_market_computation(prompt))
    out = answer(state, claim)
    assert claim not in out and "未取得" in out


def test_nbs_same_quarter_and_release():
    s = NormalizationState()
    stats = dict(macro=dict(comparisons=[dict(start="2023Q4", end="2024Q4",
                                              field="single_quarter_yoy_pct", delta_pp=0.1)]))
    payload = series("macro_local", "NBS_GDP", stats)
    payload["rows"] = [dict(quarter="2024Q4", single_quarter_yoy_pct=5.4, same_quarter_delta_pp=0.1, same_quarter_direction="加速",
                            published_at="2026-01-20T10:00:00+08:00")]
    read(s, TOOL, payload)
    out = answer(s, "第四季度下降了 0.4 个百分点。")
    assert "加速" in out
    assert "0.4" not in out and "0.1" in out and "2023Q4" in out and "2026-01-20" in out


@pytest.mark.parametrize("tool,content,token", [
    ("byq_backtest_analysis_get", {"analysis": {"schema_version": "backtest-analysis.v1", "summary": {
        "research_metrics": {"total_return_pct": 3.25, "max_drawdown_pct": -4.7}}}}, "-4.7%"),
    ("byq_market_daily", dict(schema_version="market-daily-research.v1", coverage=dict(usable=True),
        data=[dict(ts_code="600000.SH", trade_date="20251103", open=10, high=12, low=9, close=11, pct_chg=1.24)]), "1.24%"),
    ("byq_market_valuation", dict(schema_version="market-valuation-research.v1", coverage=dict(usable=True),
        fields=["pe"], rows=[dict(symbol="600000.SH", trade_date="20251103", values={"pe": 4.52})]), "4.52"),
    ("byq_paper_account_get", {"account": dict(account_id="private", currency="CNY", cash=501.26, initial_cash=600,
        equity=599.8, realized_pnl=-0.2)}, "501.26"),
    ("byq_paper_snapshot_list", {"snapshots": [dict(account_id="private", trade_date="20250101",
        equity="599.8000", daily_return="-0.006")]}, "599.8000"),
])
def test_other_numeric_readers_use_typed_public_fields_only(tool, content, token):
    s = NormalizationState()
    read(s, "mcp__byq__" + tool, dict(service="beyondquant-mcp", status="ok", **content))
    text = answer(s, "收益 82.87%。请留意缺口。")
    assert "82.87" not in text and token in text and "private" not in text and "缺口" in text


def test_count_with_chinese_units_needs_proof():
    from app.quantitative_answer import requests_market_computation
    s = NormalizationState(market_computation=requests_market_computation("上面基金有多少只合格？"))
    assert "未取得" in answer(s, "共计 8 万只。")


def test_rendered_tabular_order_is_not_contradicted_by_the_model():
    stats = dict(unit="%", field="roe", count=40, valid_count=37, matched_count=37, ascending=False,
                 ranking=[dict(symbol="600000.SH", value=23.5)])
    payload = series("fina_indicator", "ALL", stats)
    payload["integrity"].update(raw_report_count=49, eligible_master_count=42, unmatched_master_count=2,
                                lifecycle_exclusions={"not_yet_listed": 9})
    s = NormalizationState()
    read(s, TOOL, payload)
    text = answer(s, "报告期末上市存续资格与披露覆盖（本轮实际返回）\n按升序排列。原始项目分别列示。注意缺口。")
    assert "升序" not in text and "分别列示" not in text and "本轮实际返回" not in text
    assert "尚未上市 9" in text and "降序" in text and "注意缺口" in text


def test_dated_catalog_followup_without_market_series_and_four_digit_count():
    s = NormalizationState(market_computation=True)
    read(s, "mcp__byq__byq_market_data_capabilities", dict(
        service="beyondquant-mcp", status="ok", schema_version="local-catalog.v1",
        version="f" * 64, dataset="funds", total=2243,
        coverage=dict(lifecycle=dict(eligible_on="20251104", matched_before=2407))))
    text = answer(s, "无法直接核实，但符合条件的基金有 2250 只。相减得到 164 只。")
    assert "2243" in text and "不能直接相减" in text
    assert "2250" not in text and "164" not in text and "本轮未取得" not in text


def test_filtered_numeric_clauses_do_not_leave_empty_numbered_sections():
    from app.quantitative_answer import quantitative_answer
    text = "二、逐期核实值\n同比增长88%。\n差异来源有三层：一是分母不同；二是差额为164只；三是纳入日期不同。"
    assert quantitative_answer(text, ["核验表"]) == "核验表\n\n分母不同；纳入日期不同。"


def test_single_catalog_dates_survive_count_filter():
    s = NormalizationState(market_computation=True)
    for total, items, coverage in [
        (0, [], dict(lifecycle=dict(eligible_on="20211231", matched_before=1))),
        (1, [dict(code="001227.SZ", list_date="2022-01-17")], {}),
    ]:
        read(s, "mcp__byq__byq_market_data_capabilities", dict(
            service="beyondquant-mcp", status="ok", schema_version="local-catalog.v1",
            version="f"*64, dataset="stocks", total=total, items=items, coverage=coverage))
    text = answer(s, "不能纳入。")
    assert "筛选后 0 条" in text and "001227.SZ · 上市日 2022-01-17" in text


def test_missing_period_comes_from_verified_coverage():
    s = NormalizationState()
    payload = series("macro_local", "SOCIAL_FINANCING", {"field_statistics": {}})
    payload.update(rows=[dict(period_end="20250228", inc_month=100)])
    payload["integrity"].update(status="partial", missing_sample=["20250131"])
    read(s, TOOL, payload)
    text = answer(s, "数据不全。")
    assert "2025-01-31。未作插值" in text


def test_macro_registry_shows_all_metrics_and_selected_receipt():
    s = NormalizationState()
    fields = {f"x{i}": dict(label=f"景气指数{i}", valid=12, last_period="202511", last=i) for i in range(59)}
    payload = series("macro_local", "DYNAMIC", {"field_statistics": fields})
    payload.update(name="景气变化", quality_tier="structured")
    read(s, TOOL, payload)
    out = answer(s, "数值为 123456。")
    assert "景气指数58" in out and "景气变化" in out and "123456" not in out
    payload["metric"] = "x58"
    payload["analysis"]["selected_metric"] = dict(metric="x58", label="景气指数58", unit="指数点",
        points=[dict(period_end="20251130", value=55.25)], truncated=True)
    read(s, TOOL, payload)
    out = answer(s, "没有足够证据。")
    assert "景气指数58" in out and "景气指数57" not in out and "55.25" in out and "本页" in out


def test_daily_rate_spread_uses_only_backed_units():
    s = NormalizationState()
    data = series("macro_local", "R007", {})
    left = {k: data[k] for k in ("data_version", "start_date", "end_date", "symbol")}
    right = dict(left, symbol="DR007", data_version="f"*64)
    data["analysis"]["comparison"] = dict(state="ready", left=left, right=right,
        comparison=dict(frequency="daily", latest_difference=3.26, difference_unit="基点",
                        left_field="weight", right_field="weight", unmatched_left=2, unmatched_right=0,
                        first_period="20250106", last_period="20250120", pairs=9, correlation=0.8))
    read(s, TOOL, data)
    out = answer(s, "差值为32.6个基点。")
    assert "R007" in out and "DR007" in out and "3.26 基点" in out and "32.6" not in out
    assert "左侧未配对 2" in out and "2025-01-20" in out


def test_auxiliary_calendar_conflicts_and_no_raw_text():
    s = NormalizationState()
    data = series("macro_local", "ECO_CAL", {})
    data.update(quality_tier="auxiliary", rows=[dict(period_end="20250214", events=[
        dict(code="credit",title="贷款增长", value=7.5, unit="%", period="202501", conflict=False),
        dict(code="credit",title="贷款增长", value=8.8, unit="%", period="202503", conflict=True),
        dict(code="bad",title="泄密|injected", value=1001, unit="%", period="202504", conflict=False)])])
    read(s, TOOL, data)
    out = answer(s, "增长为 9.9%。")
    assert "7.5%" in out and "冲突" in out and "辅助" in out and "8.8%" not in out
    assert "9.9%" not in out and "泄密" not in out and "1001" not in out


def test_same_series_comparison_labels_and_safe_field_fallback():
    s = NormalizationState()
    data = series("macro_local", "US_TYCR", {})
    left = {k: data[k] for k in ("data_version", "start_date", "end_date", "symbol")}
    data["analysis"]["comparison"] = dict(state="ready", left=left, right=dict(left),
        comparison=dict(frequency="daily", latest_difference=-8, difference_unit="基点",
                        left_field="y10", right_field="y2", left_label="十年期", right_label="非法|字段"))
    read(s, TOOL, data)
    out = answer(s, "差值为8个基点。")
    assert "左 US_TYCR · 十年期，右 US_TYCR · y2" in out
    assert "差值（左减右）-8 基点" in out and "非法" not in out


@pytest.mark.parametrize("endpoint", ["disclosure_date", "forecast", "express", "fina_audit", "fina_mainbz"])
def test_single_stock_evidence_uses_typed_tables_not_model_text(endpoint):
    state = NormalizationState()
    table = dict(title="相关证据", headers=["报告期", "公告日", "指标（%）", "项目", "备注"],
                 rows=[["20241231", "20250416", 12.35, "分部：家电", "x|[fake](url)"]])
    stats = dict(count=1, latest="20241231", financial_tables=[table], notes=["PRIVATE"])
    data = series(endpoint, "000333.SZ", stats)
    data.update(contract_version="data-center.v2", formula_version="finance.v2", total_rows=1,
                integrity=dict(segment_count=1, observed_count=1, status="observed_only", missing_count=None))
    read(state, TOOL, data)
    text = answer(state, "指标为 98.23%。不能证明历史时点可得。")
    assert "12.35" in text and "2025-04-16" in text and "2024-12-31" in text
    assert "分部：家电" in text and "完整性未核验" in text
    assert "98.23" not in text and "PRIVATE" not in text and "[fake]" not in text


def test_v2_financial_pair_and_screen():
    state = NormalizationState()
    record = series("balancesheet", "000333.SZ", {})
    record.update(contract_version="data-center.v2", formula_version="finance.v2")
    left = {k: record[k] for k in ("endpoint", "data_version", "start_date", "end_date", "symbol")}
    right = dict(left, endpoint="income", data_version="b"*64)
    table = dict(title="杜邦分解（合并口径·年内累计未年化）", headers=["报告期", "ROE（%）"],
                 rows=[["20241231", 13.21]])
    record["analysis"].update(comparison=dict(state="ready", left=left, right=right,
        comparison=dict(financial_tables=[table], matched_count=1, unmatched_left=2, unmatched_right=0)))
    read(state, TOOL, record)
    text = answer(state, "杜邦分解得出 ROE 为 15.2%。")
    assert "杜邦分解" in text and "13.21" in text and "15.2" not in text
    assert "左侧未配对 2" in text and "相同报告期配对 1" in text
    state = NormalizationState()
    read(state, TOOL, series("fina_indicator", "ALL", dict(unit="%", field="roic", count=2,
         valid_count=2, matched_count=1, ranking=[dict(symbol="000333.SZ",value=8.67)])))
    text = answer(state, "排名见表。")
    assert "投入资本回报率" in text and "8.67" in text and "000333.SZ" in text


def test_stock_valuation_premium_follows_backend_positive_sample_only():
    state = NormalizationState()
    read(state, TOOL, series("daily_basic", "000333.SZ", dict(valuation=dict(pe_ttm=dict(
        valid_count=38, latest=8.5, mean=10, median=9, percentile_pct=28.95,
        premium_to_median_pct=-5.555556, premium_to_mean_pct=-15)))))
    text = answer(state, "溢价是 88.1%。")
    assert "正值数" in text and "38" in text and "市盈率（TTM）" in text
    assert "-5.555556%" in text and "-15%" in text and "88.1" not in text


def test_unmatched_forecast_basis_does_not_confirm_expectations():
    from app.quantitative_answer import quantitative_answer
    text = quantitative_answer("实际盈利未低于预告。业务仍高度集中。", ["预告与归母参照（口径待核·不判命中）"])
    assert "未低于预告" not in text and "业务仍高度集中" in text and "差额仅供参照" in text


def test_flow_receipt_renders_only_versioned_tables_and_empty_events():
    from app.quantitative_answer import quantitative_receipt
    stats = dict(count=20, formula_version="flow.v1",
                 financial_tables=[dict(title="融资净买入（元）", headers=["交易日", "净买入"],
                                        rows=[["20241230", -180.25]])], notes=["omit personal narrative"])
    data = series("margin_detail", "000001.SZ", stats)
    data.update(contract_version="data-center.v2", formula_version="flow.v1")
    text = quantitative_receipt("byq_market_series", data)
    assert "-180.25" in text and "omit personal" not in text
    assert quantitative_receipt("byq_market_series", {**data, "formula_version": "flow.v2"}) is None
    data.update(endpoint="top_list", total_rows=0,
                integrity=dict(status="observed_only", basis="observed_events", observed_count=0))
    stats.update(count=0, financial_tables=[])
    assert "不能据此认定" in quantitative_receipt("byq_market_series", data)


def test_flow_provider_total_is_not_an_attribution_to_trade_size():
    from app.quantitative_answer import quantitative_answer
    text = quantitative_answer("整体净流入为正，增量更多来自小单净买入。大额买卖差为负。",
                               ["个股资金分单 · 独立口径"])
    assert "来自小单" not in text and "大额买卖差为负" in text


def test_counts_do_not_identify_traders():
    from app.quantitative_answer import quantitative_answer
    text = quantitative_answer("说明户数变化包含分散账户的退出因素。不能推断散户离场。", ["十大股东"])
    assert "退出因素" not in text and "不能推断散户离场" in text


def test_empty_event_never_inverts_a_negated_list():
    from app.quantitative_answer import quantitative_answer
    receipt = "指定区间没有返回记录，不能据此认定没有事件或风险。"
    text = quantitative_answer("不能证明以下三点：\n龙虎榜净买入为零；\n当日一定没有交易。", [receipt])
    assert receipt in text and "净买入为零" not in text and "当日一定没有交易" not in text


def test_fund_peer_discloses_unverified_cohort_and_singleton():
    from app.quantitative_answer import quantitative_receipt
    stats = dict(count=1, eligible_count=1, formula_version="fund.v1",
                 financial_tables=[dict(title="区间收益", headers=["代码", "收益"],
                                        rows=[["110020.OF", 1.25]])])
    data = series("fund_peer", "110020.OF", stats)
    data.update(contract_version="data-center.v2", total_rows=1, formula_version="fund.v1",
                integrity=dict(status="observed_only", basis="observed_funds", observed_count=1,
                               cohort_verified=False))
    text = quantitative_receipt("byq_market_series", data)
    assert "分组字段不足" in text and "不排名" in text and "场外同基金类型" not in text
    assert quantitative_receipt("byq_market_series", {**data, "formula_version": "fund.v2"}) is None


def test_peer_comparison_cannot_attribute_fees_from_return_order():
    from app.quantitative_answer import quantitative_answer
    text = quantitative_answer("波动接近。组内差异主要来自细微的费用与跟踪执行差别，而非风格偏离。",
                               ["复权净值表现与收益排名（%）"])
    assert "主要来自" not in text and "波动接近" in text and "不能据此确定费用" in text


def test_fund_explanations_do_not_infer_unobserved_causes_or_decisions():
    from app.quantitative_answer import quantitative_answer
    text = quantitative_answer("收益差异主要由费率差异决定。费用拖累了收益。领先优势反映了经理选股能力。跟踪误差较小。",
                               ["复权净值表现与收益排名（%）"])
    assert not any(word in text for word in ("费率差异", "拖累", "选股"))
    assert "跟踪误差较小" in text
    text = quantitative_answer("表中的行政许可决定书只是获批节点。申报记录不等于发行数量。",
                               ["申报记录 · 全部"])
    assert "获批节点" not in text and "不能认定已获批" in text and "不等于发行数量" in text
