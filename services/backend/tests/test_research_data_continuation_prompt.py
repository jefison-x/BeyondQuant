import pytest

from app.fund_research import ETF_SYMBOL
from app.market_series import series_scope
from app.research_data_continuation import ResearchDataContinuationStore


def _prompt(data_requirements: dict[str, list[str]]) -> str:
    scope = {
        "symbols": ["600036.SH"],
        "start_date": "20261201",
        "end_date": "20261203",
        "data_requirements": data_requirements,
    }
    return ResearchDataContinuationStore._instruction(
        scope, "a" * 64, continuation_id="rdcontinuation_" + "1" * 32,
    )


def test_stock_continuation_does_not_request_unprepared_valuation_or_fundamentals():
    prompt = _prompt({})

    assert "byq_market_daily" in prompt
    assert "ts_code" in prompt
    assert "byq_market_valuation" not in prompt
    assert "byq_market_fundamentals" not in prompt
    assert "resource_type=market_data" in prompt
    assert "byq_agent_authorize" in prompt and "byq_agent_audit" in prompt
    assert "不得调用上述清单之外的数据工具" in prompt


def test_stock_continuation_accepts_older_scope_without_data_requirements():
    scope = {"symbols": ["600036.SH"], "start_date": "20261201", "end_date": "20261203"}

    prompt = ResearchDataContinuationStore._instruction(
        scope, "a" * 64, continuation_id="rdcontinuation_" + "1" * 32,
    )

    assert "byq_market_daily" in prompt
    assert "byq_market_valuation" not in prompt
    assert "byq_market_fundamentals" not in prompt


def test_stock_continuation_limits_optional_reads_to_declared_fields():
    prompt = _prompt({"daily_basic": ["pe_ttm"], "fundamentals": ["roe"]})

    assert "byq_market_daily" in prompt
    assert "byq_market_valuation" in prompt
    assert "byq_market_fundamentals" in prompt
    assert "fields 必须与上方 data_requirements.daily_basic 完全相同" in prompt
    assert "fields 必须与上方 data_requirements.fundamentals 完全相同" in prompt
    assert prompt.count('["pe_ttm"]') == 1
    assert prompt.count('["roe"]') == 1


def test_stock_continuation_suppresses_internal_error_tokens_and_guessed_names():
    prompt = _prompt({})

    assert "不得向用户复述错误码" in prompt
    assert "只用简明中文说明未能核验的数据" in prompt
    assert "没有返回名称时使用证券代码" in prompt
    assert "日线收盘价用元表示" in prompt
    assert "股票按股计价" in prompt and "不得使用基金的每份或元/份" in prompt
    assert "不得根据代码猜测或改写名称" in prompt


def test_maximum_research_scope_stays_within_prompt_limit():
    scope = {
        "symbols": [f"{index:06d}.SH" for index in range(20)],
        "start_date": "20261201",
        "end_date": "20261203",
        "data_requirements": {
            "daily_basic": [f"field_{index}" for index in range(12)],
            "fundamentals": [f"metric_{index}" for index in range(12)],
        },
    }

    prompt = ResearchDataContinuationStore._instruction(
        scope, "a" * 64, continuation_id="rdcontinuation_" + "1" * 32,
    )

    assert len(prompt.encode("utf-8")) <= 4096


def test_industry_comparison_requires_full_population_before_uniqueness():
    prompt = ResearchDataContinuationStore._instruction(
        {"asset_type": "industry", "capability_id": "sw2021_comparison",
         "start_date": "20261102", "end_date": "20261112", "fields": ["close", "amount_ten_thousand_cny"]},
        "a" * 64, continuation_id="rdcontinuation_" + "1" * 32,
    )
    assert "核对全样本" in prompt and "日均成交额" in prompt
    assert "不能从指数推断上涨家数" in prompt and "亿元值" in prompt


def test_breadth_recheck_distinguishes_empty_history_and_missing_observations():
    scope = dict(asset_type="industry", capability_id="sw2021_breadth",
                 start_date="20250101", end_date="20251231")
    prompt = ResearchDataContinuationStore._instruction(
        scope, "a" * 64, continuation_id="rdcontinuation_" + "1" * 32,
    )
    assert "raw_base_members" in prompt and "ineligible_at_base" in prompt
    assert "历史分区为空" in prompt and "完整性未核实" in prompt
    assert "confirmed_missing_inputs" in prompt and "上市" in prompt
    assert '"limit"' not in prompt and '"industry_code"' not in prompt
    assert "不得扩大范围" in prompt


@pytest.mark.parametrize(("scope", "tool"), [
    ({"asset_type": "macro", "as_of_date": "20261201"}, "byq_market_macro_releases"),
    ({"asset_type": "fund", "symbols": [ETF_SYMBOL], "start_date": "20261201",
      "end_date": "20261203"}, "byq_market_fund_research"),
    ({"asset_type": "index", "symbols": ["000300.SH"], "start_date": "20261201",
      "end_date": "20261203"}, "byq_market_index_daily"),
    ({"asset_type": "industry", "capability_id": "sw2021_comparison", "start_date": "20261201",
      "end_date": "20261203", "fields": ["close"]}, "byq_market_industry_comparison"),
])
def test_managed_market_continuation_registers_then_reads_the_sealed_version(scope, tool):
    version = "a" * 64
    prompt = ResearchDataContinuationStore._instruction(
        scope, version, continuation_id="rdcontinuation_" + "1" * 32,
    )

    assert prompt.index("byq_agent_run_start") < prompt.index(tool)
    assert "MCP 逐次授权和审计" in prompt and version in prompt
    assert "byq_agent_authorize" not in prompt and "byq_agent_audit" not in prompt


@pytest.mark.parametrize(("symbol", "endpoint"), [
    ("510300.SH", "fund_daily"),
    ("场内医药ETF", "fund_screen"),
    ("场内全部", "fund_screen"),
])
def test_series_continuation_modes_share_the_managed_read_flow(symbol, endpoint):
    scope, _ = series_scope({"symbols": [symbol], "fields": [endpoint],
                             "start_date": "20251201", "end_date": "20251203"})
    version = "a" * 64
    prompt = ResearchDataContinuationStore._instruction(
        {"kind": "conversation_research", **scope}, version,
        continuation_id="rdcontinuation_" + "1" * 32,
    )

    assert prompt.index("byq_agent_run_start") < prompt.index("byq_market_series")
    assert "MCP 逐次授权和审计" in prompt and version in prompt
    assert "byq_agent_authorize" not in prompt and "byq_agent_audit" not in prompt
