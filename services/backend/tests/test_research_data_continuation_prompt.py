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
