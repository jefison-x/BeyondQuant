from __future__ import annotations

import json

import pytest

from app.data_provider import (
    DailyRequest,
    FundBasicRequest,
    FundAdjRequest,
    FundDailyRequest,
    FundDivRequest,
    FundNavRequest,
    FundPortfolioRequest,
    FundShareRequest,
    IndexDailyBasicRequest,
    ProviderAuthorizationError,
    ProviderCredentialsMissing,
    ProviderProtocolError,
    ProviderRateLimited,
    ProviderUnavailable,
    SecurityMasterRequest,
    TradingCalendarRequest,
    TransportResponse,
    TushareConfig,
    TushareProvider,
)


def envelope(items: list[list[object]], *, fields: list[str] | None = None) -> bytes:
    return json.dumps(
        {
            "code": 0,
            "msg": "",
            "data": {
                "fields": fields or [
                    "ts_code",
                    "trade_date",
                    "open",
                    "high",
                    "low",
                    "close",
                    "pre_close",
                    "change",
                    "pct_chg",
                    "vol",
                    "amount",
                ],
                "items": items,
            },
        }
    ).encode()


class FakeTransport:
    def __init__(self, responses: list[TransportResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, object], float]] = []

    def post(self, url: str, payload: dict[str, object], timeout: float) -> TransportResponse:
        self.calls.append((url, payload, timeout))
        return self.responses.pop(0)


def provider(transport: FakeTransport, **kwargs: object) -> TushareProvider:
    return TushareProvider(
        TushareConfig(token="fixture-token", **kwargs),
        transport=transport,
        sleep=lambda _seconds: None,
    )


def test_sw2021_adapter_limits_the_daily_snapshot_to_verified_level_one() -> None:
    codes = [f"{801010 + index * 10:06d}.SI" for index in range(31)]
    catalogue_rows = [[code, f"行业 {index}", "L1", "SW2021"] for index, code in enumerate(codes)]
    transport = FakeTransport([
        TransportResponse(200, envelope(catalogue_rows, fields=["index_code", "industry_name", "level", "src"])),
        TransportResponse(200, envelope([
            ["850001.SI", "20261203", 10, 20, 12, 3],
            [codes[0], "20261203", 100, 200, None, -3],
        ], fields=["ts_code", "trade_date", "close", "amount", "pe", "pb"])),
    ])
    client = provider(transport, request_interval_seconds=0)
    catalogue = client.fetch_sw2021_level1()
    daily = client.fetch_sw2021_level1_daily("20261203", catalogue)

    assert len(catalogue.industries) == 31
    assert transport.calls[0][1]["params"] == {"level": "L1", "src": "SW2021"}
    assert transport.calls[1][1]["params"] == {"trade_date": "20261203"}
    assert daily.provenance.endpoint == "sw_daily"
    assert len(daily.bars) == 1
    assert daily.bars[0].index_code == codes[0]
    assert daily.bars[0].amount_ten_thousand_cny == 200
    assert daily.bars[0].pe is None
    assert daily.bars[0].pb == -3


def test_sw2021_adapter_rejects_duplicate_level_one_identity() -> None:
    transport = FakeTransport([TransportResponse(200, envelope(
        [["801010.SI", "农林牧渔", "L1", "SW2021"]] * 31,
        fields=["index_code", "industry_name", "level", "src"],
    ))])
    with pytest.raises(ProviderProtocolError, match="duplicate"):
        provider(transport).fetch_sw2021_level1()


def test_daily_request_requires_bounded_symbol_or_exact_date() -> None:
    assert DailyRequest(ts_code="000001.sz", start_date="20240101", end_date="20240102").normalized() == DailyRequest(
        ts_code="000001.SZ", start_date="20240101", end_date="20240102"
    )
    DailyRequest(trade_date="20240102").normalized()

    with pytest.raises(ValueError, match="exact trade_date"):
        DailyRequest().normalized()
    with pytest.raises(ValueError, match="bounded date range"):
        DailyRequest(ts_code="000001.SZ").normalized()
    with pytest.raises(ValueError, match="requires ts_code"):
        DailyRequest(start_date="20240101", end_date="20240102").normalized()
    with pytest.raises(ValueError, match="calendar date"):
        DailyRequest(trade_date="20240231").normalized()
    with pytest.raises(ValueError, match="cannot be combined"):
        DailyRequest(ts_code="000001.SZ", trade_date="20240102", start_date="20240101", end_date="20240103").normalized()


def test_provider_translates_daily_rows_and_redacts_token_from_provenance() -> None:
    transport = FakeTransport(
        [
            TransportResponse(
                200,
                envelope([["000001.SZ", "20240102", 10, 11, 9, 10.5, 10.2, 0.3, 2.94, 100, 2000]]),
            )
        ]
    )
    result = provider(transport).fetch_daily(DailyRequest(ts_code="000001.SZ", trade_date="20240102"))

    assert result.bars[0].close == 10.5
    assert result.provenance.provider == "tushare"
    assert result.provenance.cache_hit is False
    assert result.provenance.row_count == 1
    assert "fixture-token" not in json.dumps(result.provenance.as_dict())
    assert transport.calls[0][1]["token"] == "fixture-token"
    assert transport.calls[0][1]["fields"] == "ts_code,trade_date,open,high,low,close,pre_close,change,pct_chg,vol,amount"


def test_provider_caches_success_and_marks_cache_hit() -> None:
    transport = FakeTransport(
        [TransportResponse(200, envelope([["000001.SZ", "20240102", 10, 11, 9, 10.5, 10.2, 0.3, 2.94, 100, 2000]]))]
    )
    provider_instance = provider(transport, cache_ttl_seconds=60)
    request = DailyRequest(ts_code="000001.SZ", trade_date="20240102")

    first = provider_instance.fetch_daily(request)
    second = provider_instance.fetch_daily(request)

    assert len(transport.calls) == 1
    assert first.provenance.cache_hit is False
    assert second.provenance.cache_hit is True
    assert second.bars == first.bars


def test_provider_retries_http_rate_limit_with_bounded_backoff() -> None:
    transport = FakeTransport(
        [
            TransportResponse(429, b"{}"),
            TransportResponse(200, envelope([])),
        ]
    )
    sleeps: list[float] = []
    provider_instance = TushareProvider(
        TushareConfig(token="fixture-token", max_retries=1, backoff_seconds=0.5),
        transport=transport,
        sleep=sleeps.append,
    )

    result = provider_instance.fetch_daily(DailyRequest(trade_date="20240102"))

    assert result.bars == ()
    assert len(transport.calls) == 2
    assert sleeps == [0.5]


def test_provider_applies_configured_request_budget_between_calls() -> None:
    transport = FakeTransport([TransportResponse(200, envelope([])), TransportResponse(200, envelope([]))])
    now = [100.0]
    sleeps: list[float] = []

    def advance(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    provider_instance = TushareProvider(
        TushareConfig(token="fixture-token", request_interval_seconds=0.34),
        transport=transport, clock=lambda: now[0], sleep=advance,
    )
    provider_instance.fetch_daily(DailyRequest(trade_date="20240102"))
    provider_instance.fetch_daily(DailyRequest(trade_date="20240103"))

    assert sleeps == pytest.approx([0.34])
    assert len(transport.calls) == 2


def test_provider_retries_http_server_error_then_reports_unavailable() -> None:
    transport = FakeTransport(
        [
            TransportResponse(503, b"{}"),
            TransportResponse(503, b"{}"),
        ]
    )
    provider_instance = TushareProvider(
        TushareConfig(token="fixture-token", max_retries=1, backoff_seconds=0.5),
        transport=transport,
        sleep=lambda _seconds: None,
    )

    with pytest.raises(ProviderUnavailable):
        provider_instance.fetch_daily(DailyRequest(trade_date="20240102"))
    assert len(transport.calls) == 2


def test_provider_does_not_retry_permission_failure() -> None:
    transport = FakeTransport(
        [TransportResponse(200, json.dumps({"code": 2002, "msg": "permission denied"}).encode())]
    )
    with pytest.raises(ProviderAuthorizationError):
        provider(transport).fetch_daily(DailyRequest(trade_date="20240102"))
    assert len(transport.calls) == 1


def test_provider_requires_credentials_before_transport() -> None:
    transport = FakeTransport([])
    provider_instance = TushareProvider(TushareConfig(token=""), transport=transport)

    with pytest.raises(ProviderCredentialsMissing):
        provider_instance.fetch_daily(DailyRequest(trade_date="20240102"))
    assert transport.calls == []


def test_provider_code_rate_limit_is_retried() -> None:
    transport = FakeTransport(
        [
            TransportResponse(200, json.dumps({"code": 429, "msg": "too fast"}).encode()),
            TransportResponse(200, envelope([])),
        ]
    )
    provider_instance = TushareProvider(
        TushareConfig(token="fixture-token", max_retries=1, backoff_seconds=0),
        transport=transport,
        sleep=lambda _seconds: None,
    )

    result = provider_instance.fetch_daily(DailyRequest(trade_date="20240102"))

    assert result.bars == ()
    assert len(transport.calls) == 2


def test_trading_calendar_is_bounded_normalized_and_secret_free() -> None:
    transport = FakeTransport([TransportResponse(200, envelope(
        [
            ["SSE", "20240831", 0, "20240830"],
            ["SSE", "20240830", 1, "20240829"],
        ],
        fields=["exchange", "cal_date", "is_open", "pretrade_date"],
    ))])

    result = provider(transport).fetch_trading_calendar(
        TradingCalendarRequest("20240830", "20240831"),
    )

    assert [item.trade_date for item in result.sessions] == ["20240830", "20240831"]
    assert result.sessions[0].is_open is True
    assert result.sessions[1].is_open is False
    assert result.provenance.endpoint == "trade_cal"
    assert transport.calls[0][1]["params"] == {
        "exchange": "SSE", "start_date": "20240830", "end_date": "20240831",
    }
    assert "fixture-token" not in json.dumps(result.provenance.as_dict())


def test_trading_calendar_rejects_duplicate_and_invalid_rows() -> None:
    duplicate = ["SSE", "20240830", 1, "20240829"]
    transport = FakeTransport([TransportResponse(200, envelope(
        [duplicate, duplicate], fields=["exchange", "cal_date", "is_open", "pretrade_date"],
    ))])
    with pytest.raises(ProviderProtocolError, match="duplicate"):
        provider(transport).fetch_trading_calendar(TradingCalendarRequest("20240830", "20240831"))

    with pytest.raises(ValueError, match="401 days"):
        TradingCalendarRequest("20240101", "20250205").normalized()


def security_envelope(items: list[list[object]]) -> bytes:
    return envelope(items, fields=[
        "ts_code", "symbol", "name", "area", "industry", "market",
        "exchange", "list_status", "list_date", "delist_date", "is_hs",
    ])


def test_security_master_fetches_all_lifecycle_states_and_is_content_addressed() -> None:
    transport = FakeTransport([
        TransportResponse(200, security_envelope([
            ["600000.SH", "600000", "浦发银行", "上海", "银行", "主板", "SSE", "L", "19991110", None, "H"],
        ])),
        TransportResponse(200, security_envelope([
            ["000001.SZ", "000001", "平安银行", "深圳", "银行", "主板", "SZSE", "P", "19910403", None, "S"],
        ])),
        TransportResponse(200, security_envelope([
            ["430001.BJ", "430001", "历史样本", "北京", None, "北交所", "BSE", "D", "20120101", "20200101", "N"],
            ["T600018.SH", "T600018", "上港集箱(退)", None, None, None, "SSE", "D", "20000719", "20061020", "N"],
        ])),
    ])

    result = provider(transport).fetch_security_master()

    assert [item.symbol for item in result.records] == ["000001.SZ", "430001.BJ", "600000.SH"]
    assert result.statuses == ("L", "P", "D")
    assert [item.provider_symbol for item in result.quarantined] == ["T600018.SH"]
    assert result.quarantined[0].reason == "tushare_historical_alias"
    assert len(result.dataset_id) == 64
    assert result.provenance.endpoint == "stock_basic"
    assert result.provenance.row_count == 4
    assert [call[1]["params"]["list_status"] for call in transport.calls] == ["L", "P", "D"]
    assert "fixture-token" not in json.dumps({
        "records": [item.as_dict() for item in result.records],
        "provenance": result.provenance.as_dict(),
    }, ensure_ascii=False)


def test_security_master_request_and_rows_fail_closed() -> None:
    with pytest.raises(ValueError, match="unique L, P, or D"):
        SecurityMasterRequest(("L", "L")).normalized()

    wrong_status = FakeTransport([
        TransportResponse(200, security_envelope([
            ["600000.SH", "600000", "浦发银行", "上海", "银行", "主板", "SSE", "D", "19991110", None, "H"],
        ])),
    ])
    with pytest.raises(ProviderProtocolError, match="outside the requested status"):
        provider(wrong_status).fetch_security_master(SecurityMasterRequest(("L",)))

    wrong_exchange = FakeTransport([
        TransportResponse(200, security_envelope([
            ["600000.SH", "600000", "浦发银行", "上海", "银行", "主板", "SZSE", "L", "19991110", None, "H"],
        ])),
    ])
    with pytest.raises(ProviderProtocolError, match="mismatched security exchange"):
        provider(wrong_exchange).fetch_security_master(SecurityMasterRequest(("L",)))

    unknown_identity = FakeTransport([
        TransportResponse(200, security_envelope([
            ["X600000.SH", "X600000", "未知别名", "上海", None, None, "SSE", "L", "19991110", None, "N"],
        ])),
    ])
    with pytest.raises(ProviderProtocolError, match="non-canonical security symbol"):
        provider(unknown_identity).fetch_security_master(SecurityMasterRequest(("L",)))


def test_security_master_rejects_duplicate_identity_across_statuses() -> None:
    row = ["600000.SH", "600000", "浦发银行", "上海", "银行", "主板", "SSE", "L", "19991110", None, "H"]
    duplicate = row.copy()
    duplicate[7] = "D"
    transport = FakeTransport([
        TransportResponse(200, security_envelope([row])),
        TransportResponse(200, security_envelope([duplicate])),
    ])

    with pytest.raises(ProviderProtocolError, match="duplicate security-master identities"):
        provider(transport).fetch_security_master(SecurityMasterRequest(("L", "D")))


def test_exact_session_status_contracts_are_closed_and_validated() -> None:
    transport = FakeTransport([
        TransportResponse(200, envelope(
            [["20240102", "000001.SZ", 10, 11, 9]],
            fields=["trade_date", "ts_code", "pre_close", "up_limit", "down_limit"],
        )),
        TransportResponse(200, envelope(
            [["000002.SZ", "20240102", "全天", "S"]],
            fields=["ts_code", "trade_date", "suspend_timing", "suspend_type"],
        )),
    ])
    instance = provider(transport)
    limits = instance.fetch_price_limits("20240102", symbols={"000001.SZ"})
    suspensions = instance.fetch_suspensions("20240102")

    assert limits.limits[0].up_limit == 11
    assert suspensions.suspensions[0].suspend_type == "S"
    assert [call[1]["api_name"] for call in transport.calls] == ["stk_limit", "suspend_d"]
    assert all(call[1]["params"] == {"trade_date": "20240102"} for call in transport.calls)


def test_suspensions_preserve_distinct_intraday_suspend_and_resume_events() -> None:
    fields = ["ts_code", "trade_date", "suspend_timing", "suspend_type"]
    rows = [
        ["870204.BJ", "20220118", None, "R"],
        ["870204.BJ", "20220118", "09:59:32-10:09:32", "S"],
    ]
    result = provider(FakeTransport([
        TransportResponse(200, envelope(rows, fields=fields)),
    ])).fetch_suspensions("20220118")

    assert [(item.suspend_type, item.suspend_timing) for item in result.suspensions] == [
        ("R", None), ("S", "09:59:32-10:09:32"),
    ]

    duplicate = provider(FakeTransport([
        TransportResponse(200, envelope([rows[1], rows[1]], fields=fields)),
    ]))
    with pytest.raises(ProviderProtocolError, match="duplicate suspension rows"):
        duplicate.fetch_suspensions("20220118")


def test_price_limits_filter_bounded_mixed_asset_response_to_daily_stock_set() -> None:
    rows = [
        ["20240102", f"{number:06d}.SZ", 1, 1.1, .9]
        for number in range(100000, 107755)
    ]
    rows.append(["20240102", "000001.SZ", 10, 11, 9])
    transport = FakeTransport([TransportResponse(200, envelope(
        rows,
        fields=["trade_date", "ts_code", "pre_close", "up_limit", "down_limit"],
    ))])

    result = provider(transport).fetch_price_limits(
        "20240102", symbols={"000001.SZ", "600000.SH"},
    )

    assert [item.ts_code for item in result.limits] == ["000001.SZ"]
    assert result.provenance.row_count == 7756


def test_price_limits_keep_raw_provider_response_bounded() -> None:
    rows = [
        ["20240102", f"{number:06d}.SZ", 1, 1.1, .9]
        for number in range(100000, 110001)
    ]
    transport = FakeTransport([TransportResponse(200, envelope(
        rows,
        fields=["trade_date", "ts_code", "pre_close", "up_limit", "down_limit"],
    ))])

    with pytest.raises(ProviderProtocolError, match="too many session-status rows"):
        provider(transport).fetch_price_limits("20240102", symbols={"000001.SZ"})


def test_adjustment_and_implemented_action_contracts_are_exact_and_secret_free() -> None:
    transport = FakeTransport([
        TransportResponse(200, envelope(
            [["000001.SZ", "20240103", 2.0]],
            fields=["ts_code", "trade_date", "adj_factor"],
        )),
        TransportResponse(200, envelope(
            [["000001.SZ", "20231231", "20230301", "实施", 1.0, 0.4, 0.6,
              0.2, 0.25, "20240102", "20240103", "20240104", "20240105", "20231220"]],
            fields=["ts_code", "end_date", "ann_date", "div_proc", "stk_div",
                    "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
                    "record_date", "ex_date", "pay_date", "div_listdate", "imp_ann_date"],
        )),
    ])
    instance = provider(transport)

    factors = instance.fetch_adjustment_factors("20240103")
    actions = instance.fetch_corporate_actions("20240103")

    assert factors.factors[0].adj_factor == 2
    assert actions.actions[0].cash_dividend_net == 0.2
    assert actions.actions[0].cash_dividend_gross == 0.25
    assert actions.actions[0].as_dict()["share_ratio"] == 1
    assert [call[1]["api_name"] for call in transport.calls] == ["adj_factor", "dividend"]
    assert transport.calls[0][1]["params"] == {"trade_date": "20240103"}
    assert transport.calls[1][1]["params"] == {"ex_date": "20240103"}
    assert "fixture-token" not in json.dumps([
        factors.provenance.as_dict(), actions.provenance.as_dict(), actions.actions[0].as_dict(),
    ], ensure_ascii=False)


def test_adjustment_actions_fail_closed_and_non_implemented_actions_are_ignored() -> None:
    bad_factor = FakeTransport([TransportResponse(200, envelope(
        [["000001.SZ", "20240103", 0]], fields=["ts_code", "trade_date", "adj_factor"],
    ))])
    with pytest.raises(ProviderProtocolError, match="invalid adjustment factor"):
        provider(bad_factor).fetch_adjustment_factors("20240103")

    proposal = FakeTransport([TransportResponse(200, envelope(
        [["000001.SZ", "20231231", "20230301", "预案", 0, 0, 0, 0.2, 0.25,
          "20240102", "20240103", "20240104", None, None]],
        fields=["ts_code", "end_date", "ann_date", "div_proc", "stk_div",
                "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
                "record_date", "ex_date", "pay_date", "div_listdate", "imp_ann_date"],
    ))])
    assert provider(proposal).fetch_corporate_actions("20240103").actions == ()


def test_corporate_actions_keep_only_implemented_lifecycle_row() -> None:
    fields = [
        "ts_code", "end_date", "ann_date", "div_proc", "stk_div",
        "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
        "record_date", "ex_date", "pay_date", "div_listdate", "imp_ann_date",
    ]
    transport = FakeTransport([TransportResponse(200, envelope([
        ["601318.SH", "20211231", "20220430", "实施", 0, None, None, 1.5, 1.5,
         "20220617", "20220620", "20220620", None, "20220610"],
        ["601318.SH", "20211231", "20220318", "股东大会通过", 0, None, None, 0, 1.5,
         "20220617", "20220620", "20220620", None, None],
        ["601318.SH", "20211231", "20220318", "预案", 0, None, None, 0, 1.5,
         "20220617", "20220620", "20220620", None, None],
    ], fields=fields))])

    actions = provider(transport).fetch_corporate_actions("20220620").actions

    assert len(actions) == 1
    assert actions[0].cash_dividend_net == 1.5


def test_corporate_actions_canonicalize_duplicate_economic_event() -> None:
    fields = [
        "ts_code", "end_date", "ann_date", "div_proc", "stk_div",
        "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
        "record_date", "ex_date", "pay_date", "div_listdate", "imp_ann_date",
    ]
    transport = FakeTransport([TransportResponse(200, envelope([
        ["000651.SZ", "20210630", "20210823", "实施", 0, None, None, 1, 1,
         "20220407", "20220408", "20220408", None, "20220331"],
        ["000651.SZ", "20210630", "20220301", "实施", 0, None, None, 1, 1,
         "20220407", "20220408", "20220408", None, "20220331"],
    ], fields=fields))])

    actions = provider(transport).fetch_corporate_actions("20220408").actions

    assert len(actions) == 1
    assert actions[0].announcement_date == "20220301"
    assert actions[0].cash_dividend_gross == 1


def test_corporate_actions_reject_conflicting_duplicate_economic_event() -> None:
    fields = [
        "ts_code", "end_date", "ann_date", "div_proc", "stk_div",
        "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
        "record_date", "ex_date", "pay_date", "div_listdate", "imp_ann_date",
    ]
    transport = FakeTransport([TransportResponse(200, envelope([
        ["000651.SZ", "20210630", "20220301", "实施", 0, None, None, 1, 1,
         "20220407", "20220408", "20220408", None, "20220331"],
        ["000651.SZ", "20210630", "20220301", "实施", 0, None, None, 0.8, 1,
         "20220407", "20220408", "20220408", None, "20220331"],
    ], fields=fields))])

    with pytest.raises(ProviderProtocolError, match="conflicting corporate-action rows"):
        provider(transport).fetch_corporate_actions("20220408")


def test_corporate_actions_keep_latest_revised_implemented_event() -> None:
    fields = [
        "ts_code", "end_date", "ann_date", "div_proc", "stk_div",
        "stk_bo_rate", "stk_co_rate", "cash_div", "cash_div_tax",
        "record_date", "ex_date", "pay_date", "div_listdate", "imp_ann_date",
    ]
    transport = FakeTransport([TransportResponse(200, envelope([
        ["600989.SH", "20231231", "20240622", "实施", 0, None, None, .3158, .3158,
         "20240723", "20240724", "20240724", None, "20240718"],
        ["600989.SH", "20231231", "20240322", "实施", 0, None, None, .265, .265,
         "20240723", "20240724", "20240724", None, "20240718"],
    ], fields=fields))])

    actions = provider(transport).fetch_corporate_actions("20240724").actions

    assert len(actions) == 1
    assert actions[0].announcement_date == "20240622"
    assert actions[0].cash_dividend_gross == .3158


def test_declared_research_input_contracts_are_bounded_and_point_in_time() -> None:
    transport = FakeTransport([
        TransportResponse(200, envelope(
            [["000300.SH", "20240102", 3500, 3520, 3490, 3510, 3480, 30, .86, 100, 2000]],
            fields=["ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
                    "change", "pct_chg", "vol", "amount"],
        )),
        TransportResponse(200, envelope(
            [["000300.SH", "000001.SZ", "20240102", 1.5]],
            fields=["index_code", "con_code", "trade_date", "weight"],
        )),
        TransportResponse(200, envelope(
            [["000001.SZ", "20240102", 1, 1.1, 1.2, 10, 9, 1, 2, 2.1, .5, .6, 100, 80, 70, 1000, 800]],
            fields=["ts_code", "trade_date", "turnover_rate", "turnover_rate_f", "volume_ratio",
                    "pe", "pe_ttm", "pb", "ps", "ps_ttm", "dv_ratio", "dv_ttm",
                    "total_share", "float_share", "free_share", "total_mv", "circ_mv"],
        )),
        TransportResponse(200, envelope(
            [["000001.SZ", "20240420", "20240331", 1.0, 12.0, 1.1, 30.0, 40.0, 5.0, 6.0, "1"]],
            fields=["ts_code", "ann_date", "end_date", "eps", "roe", "roa",
                    "grossprofit_margin", "debt_to_assets", "or_yoy", "netprofit_yoy", "update_flag"],
        )),
    ])
    instance = provider(transport)

    assert instance.fetch_index_daily("000300.SH", "20240102", "20240102").bars[0].close == 3510
    assert instance.fetch_index_weights("000300.SH", "20240101", "20240131").weights[0].weight == 1.5
    assert instance.fetch_daily_basic("20240102").rows[0].values["pe_ttm"] == 9
    assert instance.fetch_financial_indicators("000001.SZ", "20230101", "20241231").rows[0].announcement_date == "20240420"
    assert [call[1]["api_name"] for call in transport.calls] == [
        "index_daily", "index_weight", "daily_basic", "fina_indicator",
    ]
    assert transport.calls[3][1]["params"] == {
        "ts_code": "000001.SZ", "start_date": "20230101", "end_date": "20241231",
    }


def test_fund_catalogue_nav_and_daily_translate_and_scan_the_request() -> None:
    transport = FakeTransport([
        TransportResponse(200, envelope(
            [["510330.SH", "沪深300ETF", "华夏基金", None, "指数型", None, None, "20121204", None,
              None, None, None, None, None, None, None, None, None, "L", None, None, None, None, None, "E"]],
            fields=["ts_code", "name", "management", "custodian", "fund_type", "found_date",
                    "due_date", "list_date", "issue_date", "delist_date", "issue_amount",
                    "m_fee", "c_fee", "duration_year", "p_value", "min_amount", "exp_return",
                    "benchmark", "status", "invest_type", "type", "trustee", "purc_startdate",
                    "redm_startdate", "market"],
        )),
        TransportResponse(200, envelope(
            [["001753.OF", "20240330", "20240329", 1.2345, 2.5, None, None, None, 1.9]],
            fields=["ts_code", "ann_date", "nav_date", "unit_nav", "accum_nav", "accum_div",
                    "net_asset", "total_netasset", "adj_nav"],
        )),
        TransportResponse(200, envelope(
            [["510330.SH", "20240102", 3.5, 3.6, 3.4, 3.55, 3.5, 0.05, 1.43, 100000, 355000]],
            fields=["ts_code", "trade_date", "open", "high", "low", "close", "pre_close",
                    "change", "pct_chg", "vol", "amount"],
        )),
    ])
    instance = provider(transport)

    catalogue = instance.fetch_fund_basic()
    assert catalogue.rows[0].ts_code == "510330.SH" and catalogue.rows[0].market == "E"
    nav = instance.fetch_fund_nav(FundNavRequest(ts_code="001753.OF", start_date="20240101", end_date="20240331"))
    assert nav.rows[0].unit_nav == 1.2345 and nav.rows[0].nav_date == "20240329"
    assert nav.rows[0].ann_date == "20240330"
    assert nav.rows[0].as_dict()["ann_date"] == "20240330"
    daily = instance.fetch_fund_daily(FundDailyRequest("510330.SH", "20240102", "20240102"))
    assert daily.bars[0].close == 3.55
    assert daily.bars[0].as_dict()["pre_close"] == 3.5
    assert daily.bars[0].as_dict()["pct_chg"] == 1.43
    assert [call[1]["api_name"] for call in transport.calls] == ["fund_basic", "fund_nav", "fund_daily"]
    assert transport.calls[0][1]["params"] == {"market": "E"}
    assert "fixture-token" not in catalogue.provenance.request_fingerprint


def test_fund_requests_reject_unbounded_or_invalid_input() -> None:
    with pytest.raises(ValueError):
        FundBasicRequest(market="X").normalized()
    with pytest.raises(ValueError):
        FundNavRequest().normalized()
    with pytest.raises(ValueError):
        FundDailyRequest("510330.SH", "20250101", "20230101").normalized()
    with pytest.raises(ValueError):
        FundDailyRequest("510330.SH", "20230101", "20250101").normalized()
    with pytest.raises(ValueError):
        FundDailyRequest("BADCODE", "20240101", "20240102").normalized()
    with pytest.raises(ValueError):
        FundNavRequest(market="X", nav_date="20240102").normalized()
    with pytest.raises(ValueError):
        FundBasicRequest(market="O", ts_code="512480.SH").normalized()
    with pytest.raises(ValueError):
        FundBasicRequest(ts_code="not-a-fund").normalized()
    with pytest.raises(ValueError):
        FundShareRequest("001753.OF", "20240101", "20240102").normalized()
    with pytest.raises(ValueError):
        FundShareRequest("512480.SH", "20240103", "20240102").normalized()


def test_fund_basic_exact_symbol_and_share_history_translate_and_validate() -> None:
    basic_fields = [
        "ts_code", "name", "management", "custodian", "fund_type", "found_date",
        "due_date", "list_date", "issue_date", "delist_date", "issue_amount",
        "m_fee", "c_fee", "duration_year", "p_value", "min_amount", "exp_return",
        "benchmark", "status", "invest_type", "type", "trustee", "purc_startdate",
        "redm_startdate", "market",
    ]
    basic_row = [
        "512480.SH", "半导体ETF", "基金公司", None, "指数型", None, None, "20160516",
        None, None, None, None, None, None, None, None, None, None, "L", None, None, None,
        None, None, "E",
    ]
    share_fields = ["ts_code", "trade_date", "fd_share"]
    transport = FakeTransport([
        TransportResponse(200, envelope([basic_row], fields=basic_fields)),
        TransportResponse(200, envelope([
            ["512480.SH", "20241129", 2_366_300.36],
            ["512480.SH", "20241202", 2_370_000.0],
        ], fields=share_fields)),
    ])
    instance = provider(transport)

    basic = instance.fetch_fund_basic(FundBasicRequest(ts_code="512480.SH"))
    shares = instance.fetch_fund_share(FundShareRequest("512480.SH", "20241129", "20241202"))

    assert basic.rows[0].ts_code == "512480.SH"
    assert transport.calls[0][1]["params"] == {"market": "E", "ts_code": "512480.SH"}
    assert [row.trade_date for row in shares.rows] == ["20241129", "20241202"]
    assert shares.rows[0].share_ten_thousand == 2_366_300.36
    assert shares.rows[0].as_dict() == {
        "ts_code": "512480.SH", "trade_date": "20241129", "share_ten_thousand": 2_366_300.36,
    }
    assert shares.provenance.endpoint == "fund_share"
    assert transport.calls[1][1]["params"] == {
        "ts_code": "512480.SH", "start_date": "20241129", "end_date": "20241202",
    }


def test_fund_provider_rejects_disclosure_before_nav_and_scope_or_share_violations() -> None:
    basic_fields = [
        "ts_code", "name", "management", "custodian", "fund_type", "found_date",
        "due_date", "list_date", "issue_date", "delist_date", "issue_amount",
        "m_fee", "c_fee", "duration_year", "p_value", "min_amount", "exp_return",
        "benchmark", "status", "invest_type", "type", "trustee", "purc_startdate",
        "redm_startdate", "market",
    ]
    wrong_basic_symbol = FakeTransport([TransportResponse(200, envelope([[
        "512000.SH", "wrong ETF", None, None, "指数型", None, None, None, None, None,
        None, None, None, None, None, None, None, None, "L", None, None, None, None, None, "E",
    ]], fields=basic_fields))])
    with pytest.raises(ProviderProtocolError, match="outside the request"):
        provider(wrong_basic_symbol).fetch_fund_basic(FundBasicRequest(ts_code="512480.SH"))

    nav_fields = [
        "ts_code", "ann_date", "nav_date", "unit_nav", "accum_nav", "accum_div",
        "net_asset", "total_netasset", "adj_nav",
    ]
    early_nav = FakeTransport([TransportResponse(200, envelope(
        [["001753.OF", "20240328", "20240329", 1.2, 1.2, None, None, None, 1.2]],
        fields=nav_fields,
    ))])
    with pytest.raises(ProviderProtocolError, match="before its nav date"):
        provider(early_nav).fetch_fund_nav(
            FundNavRequest(ts_code="001753.OF", nav_date="20240329"),
        )

    share_fields = ["ts_code", "trade_date", "fd_share"]
    wrong_symbol = FakeTransport([TransportResponse(200, envelope(
        [["512000.SH", "20241202", 100.0]], fields=share_fields,
    ))])
    with pytest.raises(ProviderProtocolError, match="outside the request"):
        provider(wrong_symbol).fetch_fund_share(
            FundShareRequest("512480.SH", "20241201", "20241203"),
        )

    duplicate_date = FakeTransport([TransportResponse(200, envelope([
        ["512480.SH", "20241202", 100.0],
        ["512480.SH", "20241202", 101.0],
    ], fields=share_fields))])
    with pytest.raises(ProviderProtocolError, match="duplicate fund-share"):
        provider(duplicate_date).fetch_fund_share(
            FundShareRequest("512480.SH", "20241201", "20241203"),
        )

    zero_shares = FakeTransport([TransportResponse(200, envelope(
        [["512480.SH", "20241202", 0]], fields=share_fields,
    ))])
    with pytest.raises(ProviderProtocolError, match="invalid fund share count"):
        provider(zero_shares).fetch_fund_share(
            FundShareRequest("512480.SH", "20241201", "20241203"),
        )


def test_fund_portfolio_keeps_report_versions_and_provider_units() -> None:
    fields = [
        "ts_code", "ann_date", "end_date", "symbol", "mkv", "amount",
        "stk_mkv_ratio", "stk_float_ratio",
    ]
    transport = FakeTransport([TransportResponse(200, envelope([
        ["512480.SH", "20250122", "20241231", "688981.SH", 2_113_914_219.66, 22_341_093, 8.89, 1.12],
        ["512480.SH", "20250331", "20241231", "688981.SH", 2_200_000_000, 23_000_000, 9.25, 1.2],
        ["512480.SH", "20250331", "20241231", "688615.SH", 47_910.42, 289, 0, None],
    ], fields=fields))])
    instance = provider(transport)

    result = instance.fetch_fund_portfolio(FundPortfolioRequest("512480.SH", "20241231"))

    assert [(row.ann_date, row.symbol) for row in result.rows] == [
        ("20250122", "688981.SH"),
        ("20250331", "688615.SH"),
        ("20250331", "688981.SH"),
    ]
    assert result.rows[0].mkv == 2_113_914_219.66
    assert result.rows[0].amount == 22_341_093
    assert result.rows[0].stk_mkv_ratio == 8.89
    assert result.rows[1].stk_float_ratio is None
    assert result.provenance.endpoint == "fund_portfolio"
    assert transport.calls[0][1]["params"] == {"ts_code": "512480.SH", "period": "20241231"}


def test_fund_div_filters_announcement_date_but_keeps_raw_provenance_and_net_ex_rows() -> None:
    fields = [
        "ts_code", "ann_date", "imp_anndate", "base_date", "record_date", "ex_date",
        "pay_date", "div_cash", "earpay_date", "net_ex_date",
    ]
    transport = FakeTransport([TransportResponse(200, envelope([
        ["510880.SH", "20260116", "20260116", "20251231", "20260120", "20260121", "20260126", 0.143, None, None],
        ["510880.SH", "20260116", "20260116", "20251231", "20260120", "20260121", "20260126", 0.143, None, "20260121"],
        ["510880.SH", "20251218", "20251218", "20250930", "bad unrelated date", "20251223", "20251229", 0.12, None, "20251223"],
    ], fields=fields))])
    instance = provider(transport)

    result = instance.fetch_fund_div(FundDivRequest("510880.SH", "20260116"))

    assert len(result.rows) == 2
    assert [row.net_ex_date for row in result.rows] == [None, "20260121"]
    assert all(row.ann_date == "20260116" for row in result.rows)
    assert all(row.div_cash == 0.143 for row in result.rows)
    assert result.rows[0].as_dict()["ex_date"] == "20260121"
    assert result.provenance.endpoint == "fund_div"
    assert result.provenance.row_count == 3
    assert transport.calls[0][1]["params"] == {"ts_code": "510880.SH"}


def test_fund_adj_uses_bounded_exact_symbol_window_and_orders_rows() -> None:
    fields = ["ts_code", "trade_date", "adj_factor"]
    transport = FakeTransport([TransportResponse(200, envelope([
        ["512480.SH", "20260703", 3.9276],
        ["512480.SH", "20260629", 1.9638],
        ["512480.SH", "20260702", 1.9638],
    ], fields=fields))])
    instance = provider(transport)

    result = instance.fetch_fund_adj(FundAdjRequest("512480.SH", "20260629", "20260708"))

    assert [row.trade_date for row in result.rows] == ["20260629", "20260702", "20260703"]
    assert [row.adj_factor for row in result.rows] == [1.9638, 1.9638, 3.9276]
    assert result.provenance.endpoint == "fund_adj"
    assert transport.calls[0][1]["params"] == {
        "ts_code": "512480.SH", "start_date": "20260629", "end_date": "20260708",
    }


def test_fund_disclosure_requests_and_responses_reject_scope_errors_but_preserve_dividend_duplicates() -> None:
    with pytest.raises(ValueError):
        FundPortfolioRequest("512480.SH", "20250230").normalized()
    with pytest.raises(ValueError):
        FundDivRequest("510880.SH", "20250230").normalized()
    with pytest.raises(ValueError):
        FundAdjRequest("512480.SH", "20260708", "20260629").normalized()
    with pytest.raises(ValueError):
        FundAdjRequest("015915.OF", "20260629", "20260708").normalized()

    portfolio_fields = [
        "ts_code", "ann_date", "end_date", "symbol", "mkv", "amount",
        "stk_mkv_ratio", "stk_float_ratio",
    ]
    wrong_portfolio = FakeTransport([TransportResponse(200, envelope([[
        "512000.SH", "20250122", "20241231", "688981.SH", 10.0, 10, 1.0, 1.0,
    ]], fields=portfolio_fields))])
    with pytest.raises(ProviderProtocolError, match="outside the request"):
        provider(wrong_portfolio).fetch_fund_portfolio(
            FundPortfolioRequest("512480.SH", "20241231"),
        )

    dividend_fields = [
        "ts_code", "ann_date", "imp_anndate", "base_date", "record_date", "ex_date",
        "pay_date", "div_cash", "earpay_date", "net_ex_date",
    ]
    duplicate_dividend = FakeTransport([TransportResponse(200, envelope([
        ["510880.SH", "20260116", "20260116", "20251231", "20260120", "20260121", "20260126", 0.143, None, None],
        ["510880.SH", "20260116", "20260116", "20251231", "20260120", "20260121", "20260126", 0.143, None, None],
    ], fields=dividend_fields))])
    duplicate_result = provider(duplicate_dividend).fetch_fund_div(
        FundDivRequest("510880.SH", "20260116"),
    )
    assert len(duplicate_result.rows) == 2
    assert duplicate_result.rows[0] == duplicate_result.rows[1]
    assert duplicate_result.provenance.row_count == 2

    wrong_dividend_symbol = FakeTransport([TransportResponse(200, envelope([[
        "510720.SH", "20260116", "20260116", "20251231", "20260120", "20260121",
        "20260126", 0.143, None, None,
    ]], fields=dividend_fields))])
    with pytest.raises(ProviderProtocolError, match="another fund"):
        provider(wrong_dividend_symbol).fetch_fund_div(FundDivRequest("510880.SH", "20260116"))

    adjustment_fields = ["ts_code", "trade_date", "adj_factor"]
    outside_adjustment = FakeTransport([TransportResponse(200, envelope([[
        "512480.SH", "20260628", 1.9638,
    ]], fields=adjustment_fields))])
    with pytest.raises(ProviderProtocolError, match="outside the request"):
        provider(outside_adjustment).fetch_fund_adj(
            FundAdjRequest("512480.SH", "20260629", "20260708"),
        )


INDEX_DAILY_BASIC_TEST_FIELDS = [
    "ts_code", "trade_date", "total_mv", "float_mv", "total_share",
    "float_share", "free_share", "turnover_rate", "turnover_rate_f",
    "pe", "pe_ttm", "pb",
]


def index_daily_basic_row(
    ts_code: str = "000300.SH",
    trade_date: str = "20240102",
    *,
    total_mv: object = 3.0e13,
    turnover_rate: object = 0.85,
    pe: object = 11.2,
) -> list[object]:
    return [ts_code, trade_date, total_mv, 2.0e13, 1.5e11, 1.0e11, 8.0e10,
            turnover_rate, 0.9, pe, 11.0, 1.35]


def test_index_daily_basic_translates_and_scans_the_request() -> None:
    transport = FakeTransport([
        TransportResponse(200, envelope(
            [index_daily_basic_row()], fields=INDEX_DAILY_BASIC_TEST_FIELDS,
        )),
    ])
    instance = provider(transport)

    result = instance.fetch_index_daily_basic(IndexDailyBasicRequest(trade_date="20240102"))
    assert result.rows[0].ts_code == "000300.SH"
    assert result.rows[0].values["pe"] == 11.2
    assert result.rows[0].values["total_mv"] == 3.0e13
    assert result.provenance.endpoint == "index_dailybasic"
    assert transport.calls[0][1]["api_name"] == "index_dailybasic"
    assert transport.calls[0][1]["params"] == {"trade_date": "20240102"}
    assert "fixture-token" not in result.provenance.request_fingerprint


def test_index_daily_basic_request_rejects_unbounded_or_invalid_input() -> None:
    with pytest.raises(ValueError, match="requires ts_code"):
        IndexDailyBasicRequest().normalized()
    with pytest.raises(ValueError, match="invalid format"):
        IndexDailyBasicRequest(ts_code="BADCODE").normalized()
    with pytest.raises(ValueError, match="both start_date and end_date"):
        IndexDailyBasicRequest(ts_code="000300.SH", start_date="20240101").normalized()
    with pytest.raises(ValueError, match="at most 401 days"):
        IndexDailyBasicRequest(ts_code="000300.SH", start_date="20230101", end_date="20250101").normalized()
    with pytest.raises(ValueError, match="either trade_date or a date range"):
        IndexDailyBasicRequest(trade_date="20240102", start_date="20240101", end_date="20240105").normalized()
    assert IndexDailyBasicRequest(ts_code="000300.sh", trade_date="20240102").normalized() == (
        IndexDailyBasicRequest("000300.SH", "20240102")
    )


def test_index_daily_basic_rejects_provider_rows_outside_the_contract() -> None:
    def instance_with(items: list[list[object]]) -> TushareProvider:
        return provider(FakeTransport([
            TransportResponse(200, envelope(items, fields=INDEX_DAILY_BASIC_TEST_FIELDS)),
        ]))

    with pytest.raises(ProviderProtocolError, match="outside the session"):
        instance_with([index_daily_basic_row(trade_date="20240103")]).fetch_index_daily_basic(
            IndexDailyBasicRequest(trade_date="20240102")
        )
    with pytest.raises(ProviderProtocolError, match="invalid index-daily-basic symbol"):
        instance_with([index_daily_basic_row(ts_code="BADCODE")]).fetch_index_daily_basic(
            IndexDailyBasicRequest(trade_date="20240102")
        )
    with pytest.raises(ProviderProtocolError, match="for another index"):
        instance_with([index_daily_basic_row(ts_code="000905.SH")]).fetch_index_daily_basic(
            IndexDailyBasicRequest(ts_code="000300.SH", trade_date="20240102")
        )
    with pytest.raises(ProviderProtocolError, match="duplicate"):
        row = index_daily_basic_row()
        instance_with([row, row]).fetch_index_daily_basic(IndexDailyBasicRequest(trade_date="20240102"))
    with pytest.raises(ProviderProtocolError, match="non-finite"):
        instance_with([index_daily_basic_row(pe=float("inf"))]).fetch_index_daily_basic(
            IndexDailyBasicRequest(trade_date="20240102")
        )
    with pytest.raises(ProviderProtocolError, match="outside the requested range"):
        instance_with([index_daily_basic_row(trade_date="20240110")]).fetch_index_daily_basic(
            IndexDailyBasicRequest(ts_code="000300.SH", start_date="20240101", end_date="20240105")
        )

@pytest.mark.parametrize("reverse", [False, True])
def test_financial_revisions_select_explicit_revised_row_without_merging_announcements(reverse):
    from app.data_provider import FINANCIAL_INDICATOR_FIELDS
    original = ["000001.SZ", "20260829", "20260630", 1.0, 5.0, 1.1, None, 40.0, 2.0, 3.0, "0"]
    revised = [*original[:3], 1.1, 5.1, 1.1, None, 40.0, 2.1, 3.1, "1"]
    earlier = [*original[:1], "20260820", *original[2:]]
    rows = [original, revised, earlier]
    if reverse:
        rows.reverse()
    result = provider(FakeTransport([TransportResponse(
        200, envelope(rows, fields=list(FINANCIAL_INDICATOR_FIELDS)),
    )])).fetch_financial_indicators("000001.SZ", "20260101", "20261113")
    assert len(result.rows) == 2
    assert result.rows[-1].announcement_date == "20260829"
    assert result.rows[-1].values["eps"] == 1.1
    assert result.rows[-1].update_flag == "1"
    from datetime import datetime
    from zoneinfo import ZoneInfo
    assert result.rows[-1].revision_observed_date == datetime.fromisoformat(
        result.provenance.retrieved_at,
    ).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    assert result.rows[0].revision_observed_date is None
    assert result.rows[0].announcement_date == "20260820"
    assert result.provenance.row_count == 3


@pytest.mark.parametrize("flags", [("0", "0"), ("1", "1"), ("1", None), ("1", "2")])
def test_financial_revisions_reject_ambiguous_or_unmarked_versions(flags):
    from app.data_provider import FINANCIAL_INDICATOR_FIELDS
    rows = [["000001.SZ", "20260829", "20260630", 1.0, 5.0, 1.1, None, 40.0, 2.0, 3.0, flag]
            for flag in flags]
    with pytest.raises(ProviderProtocolError, match="ambiguous financial-indicator revisions"):
        provider(FakeTransport([TransportResponse(
            200, envelope(rows, fields=list(FINANCIAL_INDICATOR_FIELDS)),
        )])).fetch_financial_indicators("000001.SZ", "20260101", "20261113")


def test_sw2021_members_include_both_partitions_and_reject_repeated_pages() -> None:
    code = "801010.SI"
    fields = ["l1_code", "l2_code", "l3_code", "ts_code", "in_date", "out_date", "is_new"]

    def row(symbol, end=None):
        return [code, "802010.SI", "851010.SI", symbol, "20261126", end, "N" if end else "Y"]

    responses = FakeTransport([
        TransportResponse(200, envelope([row("600001.SH")], fields=fields)),
        TransportResponse(200, envelope([row("600002.SH", "20261203")], fields=fields)),
    ])
    members, proofs = provider(responses).fetch_sw2021_level1_members(code)
    assert [row["out_date"] for row in members] == [None, "20261203"]
    assert [proof.row_count for proof in proofs] == [1, 1]
    assert [call[1]["params"] for call in responses.calls] == [
        {"l1_code": code, "is_new": status, "limit": "2000", "offset": "0"} for status in ("Y", "N")
    ]

    full = [row(f"{600000 + n:06d}.SH") for n in range(2000)]
    repeated = FakeTransport([
        TransportResponse(200, envelope(full, fields=fields)),
        TransportResponse(200, envelope(full[:1], fields=fields)),
    ])
    with pytest.raises(ProviderProtocolError, match="overlapping"):
        provider(repeated, request_interval_seconds=0).fetch_sw2021_level1_members(code)
    assert repeated.calls[1][1]["params"]["offset"] == "2000"


@pytest.mark.parametrize("bad", ["wrong_code", "wrong_day", "duplicate", "truncated", None])
def test_sw2021_code_range_integrity(bad):
    code = "801010.SI"
    fields = ["ts_code", "trade_date", "close", "amount", "pe", "pb"]
    first = [code, "20261202", 110.0, 1234.5, None, 1.2]
    last = [code, "20261203", 120.0, 5678.0, 15.0, 1.3]
    rows = [last, first]
    if bad == "wrong_code":
        last[0] = "801020.SI"
    if bad == "wrong_day":
        first[1] = "20261201"
    if bad == "duplicate":
        rows.append(first)
    if bad == "truncated":
        rows *= 2000
    transport = FakeTransport([TransportResponse(200, envelope(rows, fields=fields))])
    client = provider(transport, request_interval_seconds=0)
    if bad:
        with pytest.raises(ProviderProtocolError):
            client.fetch_sw2021_level1_range(code, "20261202", "20261203")
        return
    series = client.fetch_sw2021_level1_range(code, "20261202", "20261203")
    assert [bar.trade_date for bar in series.bars] == ["20261202", "20261203"]
    assert series.bars[0].pe is None and series.bars[-1].close == 120
    assert transport.calls[0][1]["params"] == {"ts_code": code, "start_date": "20261202", "end_date": "20261203"}


def test_sw2021_empty_history_has_a_receipt_but_unavailable_history_fails():
    code = "801010.SI"
    fields = ["l1_code", "l2_code", "l3_code", "ts_code", "in_date", "out_date", "is_new"]
    current = TransportResponse(200, envelope(
        [[code, "802010.SI", "851010.SI", "600001.SH", "20260101", None, "Y"]], fields=fields))
    empty = TransportResponse(200, envelope([], fields=fields))
    rows, proofs = provider(FakeTransport([current, empty])).fetch_sw2021_level1_members(code)
    assert len(rows) == 1 and [proof.row_count for proof in proofs] == [1, 0]
    unavailable = FakeTransport([current, TransportResponse(503, b"{}")])
    with pytest.raises(ProviderUnavailable):
        provider(unavailable, max_retries=0).fetch_sw2021_level1_members(code)
    assert unavailable.calls[-1][1]["params"]["is_new"] == "N"
