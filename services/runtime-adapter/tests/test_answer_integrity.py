"""Regression tests at the root answer boundary, before persistence."""
from copy import deepcopy

import pytest

from tests.test_fund_projection import emit, read
from app.normalization import NormalizationState

TOOL = "mcp__byq__byq_market_series"
RECEIPT = dict(service="beyondquant-mcp", status="ok", state="ready", endpoint="cashflow",
               symbol="600519.SH", start_date="20211225", end_date="20261224",
               total_rows=20, data_version="b"*64, point_in_time_verified=False,
               integrity=dict(status="complete", segment_count=20, observed_count=20,
                              expected_count=20, missing_count=0, dates_sha256="a"*64))


def answer(state, text):
    assert not emit(state, "assistant.message", answer_text=text, assembled_message=True)
    return emit(state, "turn.end", terminal_reason="completed")


def test_corrupt_negation_is_not_guessed_or_silently_joined():
    text = "原文可读。也\ufffd\ufffd能确定修订。年报 ROE 为 18.01%。"
    out = answer(NormalizationState(), text)
    assert "原文可读。" in out and "18.01%" in out
    assert "能确定" not in out and "\ufffd" not in out and "受损" in out


def test_corrupted_value_not_fused_and_valid_symbols_preserved():
    valid = "区间 −5.01% 📈，现金流同比 1.05%。"
    assert answer(NormalizationState(), valid) == valid
    out = answer(NormalizationState(), "金额为１\ufffd２亿元。")
    assert "１" not in out and "２" not in out and "受损" in out


@pytest.mark.parametrize("claim", [
    "与该股同区间的其他财务表使用同一组报告期。",
    "三大报表均已覆盖20期，数据完整。", "利润表也无缺口。",
    "资产负债表、利润表、现金流量表均完整。", "该公司其余报表同样齐全。",
])
def test_no_extension_of_cashflow_receipt(claim):
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    out = answer(state, "年报净额 3.2 亿元。" + claim)
    assert claim not in out and "3.2 亿元" in out
    assert "600519.SH" in out and "现金流量表" in out and "20 期" in out
    assert "未核验" in out
    assert answer(state, "继续。") == "继续。"


@pytest.mark.parametrize("changes", [
    dict(tool="fake__byq_market_series"), dict(root=False), dict(failed=True),
    dict(result=dict(RECEIPT, state="not_prepared")), dict(result=dict(RECEIPT, data_version=None)),
])
def test_untrusted_data_cannot_establish_coverage(changes):
    state = NormalizationState()
    read(state, **({"tool": TOOL, "result": RECEIPT} | changes))
    assert "20 期" not in answer(state, "正在等待。")


def test_single_receipt_only_applies_to_its_own_stock_and_dates():
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    read(state, TOOL, dict(RECEIPT, endpoint="income", symbol="000333.SZ"))
    out = answer(state, "600519.SH 利润表已覆盖20期。")
    assert "600519.SH 利润表已覆盖" not in out
    assert "000333.SZ" in out and "600519.SH" in out


def test_a_missing_period_and_unverified_version_do_not_prove_complete():
    state = NormalizationState()
    partial = deepcopy(RECEIPT)
    partial["total_rows"] = 19
    partial["integrity"].update(observed_count=19, missing_count=1, status="partial")
    read(state, TOOL, partial)
    out = answer(state, "现金流量表数据完整。")
    assert "数据完整" not in out and "缺 1 期" in out


def test_all_three_read_does_not_discard_ordinary_analysis():
    state = NormalizationState()
    for ep in ("cashflow", "income", "balancesheet"):
        read(state, TOOL, dict(RECEIPT, endpoint=ep))
    out = answer(state, "三大报表均完整。经营净额同比下降 3.1%。")
    assert "3.1%" in out and all(name in out for name in ("现金流量表", "利润表", "资产负债表"))


@pytest.mark.parametrize("text", [
    "利润表尚未完整，我已经提交补数申请，入库后自动回复。",
    "仅凭现金流量表不能判断资产负债表是否完整，所以无法给出资产负债率。",
    "未查询利润表，无法确认是否覆盖同期。",
    "经营现金流量净额同比下降 3%。",
])
def test_keep_limitations_and_job_status(text):
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    assert text in answer(state, text)


@pytest.mark.parametrize("text", [
    "其他两表也完整。", "利润表也都有数据。", "现金流量表2020年到2026年共28期，全部齐全。",
    "资产负债表也有20个报告期。", "现金流量表覆盖 2010-01-01 到 2019-12-31。",
])
def test_unverified_coverage_removed(text):
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    assert text not in answer(state, text)


def test_no_prior_receipt_reused_in_a_followup():
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    answer(state, "现金流量表覆盖20期。")
    result = answer(state, "本轮三大报表均完整。")
    assert "均完整" not in result and "未取得" in result


def test_corrupted_code_is_not_returned_as_a_runnable_subset():
    out = answer(NormalizationState(), "前文。\n```python\nif \ufffd:\n    trade()\n```\n后文。")
    assert "trade" not in out and "受损" in out and "后文" in out


@pytest.mark.parametrize("claim", [
    "与该股同区间的其他财务表使用同一组报告期。",
    "利润表和资产负债表均覆盖完整。",
    "虽然未查询利润表，资产负债表也无缺口。",
    "另外两张报表也有相同的 20 个报告期。",
    "其他两表都是 20 期。",
])
def test_followup_cannot_assume_shared_calendar_proves_joint_coverage(claim):
    assert claim not in answer(NormalizationState(), claim)


def test_not_prepared_does_not_swallow_job_or_limitations():
    state = NormalizationState()
    read(state, TOOL, dict(RECEIPT, state="not_prepared", data_version=None))
    text = "现金流量表尚未完整，已提交申请。不能推断其余报表是否完整。"
    assert answer(state, text) == text


def test_filter_does_not_leave_an_open_markdown_emphasis():
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    out = answer(state, "**不能沿用。**其他两张报表已全部覆盖。\n**其他未核验**")
    assert "不能沿用。" in out and "**其他未核验**" in out and out.count("**") % 2 == 0


def test_no_read_capability_description_is_not_a_coverage_claim():
    text = "现在支持利润表与现金流量表查缺口。"
    assert answer(NormalizationState(), text) == text


def test_preserve_markdown_header_and_verified_rows_only():
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    header = "| 报表 | 覆盖范围 | 完整性 | 缺口 |\n|---|---|---|---|"
    ok = "| 现金流量表 | 20 | complete | 0 |"
    bad = "| 资产负债表 | 20 | complete | 0 |"
    text = answer(state, header + "\n" + ok + "\n" + bad)
    assert header in text and ok in text and bad not in text


def test_report_identifiers_are_rendered_from_receipts_not_model_transcription():
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    wrong = "b"*30 + "f" + "b"*33
    out = answer(state, f"现金流量表版本 {wrong}，简写 bbbbbbbb…bbbf。")
    assert wrong not in out and "bbbbbbbb…bbbf" not in out
    assert "bbbbbbbbbbbb…bbbbbb" in out
    assert answer(NormalizationState(), wrong) == wrong


def test_numeric_date_ranges_are_not_version_digests():
    state = NormalizationState()
    read(state, TOOL, RECEIPT)
    assert "20210101…20251231" in answer(state, "比较区间 20210101…20251231。")
