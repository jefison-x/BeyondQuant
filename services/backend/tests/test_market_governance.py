"""An inventory is not provider permission, and is not a data read."""
import pytest
from app.data_capabilities import market_data_capabilities
from app import main  # noqa: F401  register the domain tables in the isolated test database


@pytest.mark.parametrize("configured,expected", [(False, "missing"), (True, "configured")])
def test_inventory_is_not_permission(byq_test_engine, monkeypatch, configured, expected):
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    if configured:
        monkeypatch.setenv("TUSHARE_TOKEN", "never-send-this-test-value")
    with byq_test_engine.begin() as conn:
        body = market_data_capabilities(conn)
    assert "never-send-this-test-value" not in str(body)
    rows = {d["id"]: d for d in body["datasets"]}
    assert len(rows) == 14
    endpoints = rows["market_series"]["endpoints"]
    expected_endpoints = {
        "daily", "adj_factor", "daily_basic", "fina_indicator", "income", "balancesheet", "cashflow",
        "disclosure_date", "forecast", "express", "fina_audit", "fina_mainbz",
        "moneyflow", "margin", "margin_detail", "moneyflow_hsgt", "block_trade", "top_list", "top_inst",
        "hk_hold", "stk_holdernumber", "top10_holders", "pledge_stat", "pledge_detail", "share_float",
        "stk_holdertrade", "repurchase", "fund_screen", "fund_peer", "fund_filing", "fund_benchmark",
        "fund_nav", "fund_daily", "fund_share", "fund_portfolio", "fund_div", "fund_adj",
        "index_daily", "index_dailybasic", "cn_gdp", "cn_cpi", "cn_ppi", "cn_pmi",
    }
    assert len(endpoints) == len(expected_endpoints) and set(endpoints) == expected_endpoints
    assert rows["market_series"]["fields"] == endpoints
    assert "symbols" not in rows["market_series"]
    assert "通用查询" in body["answer_guidance"]
    assert rows["stock_daily"]["availability"]["credential"]["status"] == expected
    assert rows["stock_daily"]["availability"]["provider_access"]["status"] == "unknown"
    assert rows["stock_daily"]["availability"]["persisted_coverage"]["status"] == "no_rows_observed"
    assert rows["cn_macro_release_research"]["source_kind"] == "embedded_official"
    assert rows["cn_macro_release_research"]["availability"]["credential"]["status"] == "not_required"
    assert rows["fund_nav_research"]["scope_type"] == "qualified_sample"
    assert rows["fund_nav_research"]["preparation_bases"] == ["unit_nav"]
    assert "未配置" in body["answer_guidance"] if not configured else "权限尚未核验" in body["answer_guidance"]
    assert [len(item["symbols"]) for item in body["index_uses"]] == [6, 2, 1, 3, 1]


def test_historical_probe_is_not_current_access(byq_test_engine):
    from app.db import execute

    with byq_test_engine.begin() as conn:
        for _ in range(2):
            execute(conn, """INSERT INTO provider_access_observations(endpoint,status,source,checked_at)
                VALUES ('daily','passed','access_log','2026-12-25T06:51:19+00:00') ON CONFLICT DO NOTHING""")
        assert len(execute(conn, "SELECT * FROM provider_access_observations")) == 1
    with byq_test_engine.begin() as conn:
        body = market_data_capabilities(conn)
    status = body["asset_status"]
    assert status["historical_probe"]["row_count"] is None
    assert status["historical_probe"]["credential_binding"] == "unverified"
    assert status["stock_basic"]["total"] == 0
    assert body["datasets"][0]["availability"]["provider_access"]["status"] == "unknown"
    assert "历史连接测试通过" in body["answer_guidance"]


def test_live_provider_receipts_follow_the_exact_credential_version(byq_test_engine, monkeypatch):
    import json
    from app.credentials import CredentialCipher, CredentialStore
    from app.data_provider import DailyRequest, TransportResponse, UrlLibTransport, DAILY_FIELDS
    from app.db import execute
    from app.provider_runtime import resolved_tushare_provider

    store = CredentialStore(cipher=CredentialCipher.for_test({"test": bytes(range(32))}, "test"))
    created = store.create_credential(
        "admin", {"purpose": "tushare_token", "provider": "tushare", "scope": "system",
                  "label": "private name", "secret": "never-send-this-secret", "idempotency_key": "access-1"},
        actor="admin", actor_role="admin",
    )
    responses = []
    monkeypatch.setattr(UrlLibTransport, "post", lambda *a, **kw: responses.pop(0))
    provider, _ = resolved_tushare_provider(store, source="connection_test")
    request = DailyRequest(ts_code="000001.SZ", trade_date="20240102")
    responses.append(TransportResponse(200, json.dumps({"code": 0, "data": {
        "fields": list(DAILY_FIELDS),
        "items": [["000001.SZ", "20240102", 10, 11, 9, 10, 10, 0, 0, 200, 2000]],
    }}).encode()))
    provider.fetch_daily(request)
    assert provider.fetch_daily(request).provenance.cache_hit
    with byq_test_engine.begin() as conn:
        body = market_data_capabilities(conn, cipher_ready=True)
        assert len(execute(conn, "SELECT * FROM provider_access_observations")) == 1
    assert "never-send-this-secret" not in str(body) and created["credential_id"] not in str(body)
    access = body["datasets"][0]["availability"]["provider_access"]
    assert access["status"] == "observed" and access["source"] == "connection_test"
    assert body["datasets"][1]["availability"]["provider_access"]["status"] == "unknown"
    assert body["datasets"][0]["availability"]["persisted_coverage"]["status"] == "no_rows_observed"
    with byq_test_engine.begin() as conn:
        execute(conn, "UPDATE credentials SET version=version+1 WHERE credential_id=:id",
                {"id": created["credential_id"]})
    with byq_test_engine.begin() as conn:
        rotated = market_data_capabilities(conn, cipher_ready=True)
    assert rotated["datasets"][0]["availability"]["provider_access"]["status"] == "unknown"
    daily = next(v for v in rotated["asset_status"]["interfaces"] if v["endpoint"] == "daily")
    assert daily["credential_binding"] == "historical"
    store.close()


@pytest.mark.parametrize("code,expected", [(403, "denied"), (429, "rate_limited"), (0, "empty")])
def test_no_rows_are_not_access_proof(byq_test_engine, monkeypatch, code, expected):
    import json
    from app.credentials import CredentialStore
    from app.data_provider import DailyRequest, ProviderError, TransportResponse, UrlLibTransport
    from app.provider_runtime import resolved_tushare_provider

    monkeypatch.setenv("TUSHARE_TOKEN", "test-environment-only")
    store = CredentialStore()
    provider, _ = resolved_tushare_provider(store, source="connection_test")
    monkeypatch.setattr(UrlLibTransport, "post", lambda *a, **kw: TransportResponse(
        200, json.dumps({"code": code, "data": None}).encode()))
    monkeypatch.setattr(provider, "_sleep", lambda _: None)
    request = DailyRequest(ts_code="000001.SZ", trade_date="20240102")
    if code:
        with pytest.raises(ProviderError):
            provider.fetch_daily(request)
    else:
        provider.fetch_daily(request)
    with byq_test_engine.begin() as conn:
        body = market_data_capabilities(conn)
    daily = next(v for v in body["asset_status"]["interfaces"] if v["endpoint"] == "daily")
    assert daily["credential_binding"] == "unverified"
    assert daily["status"] == expected
    assert body["datasets"][0]["availability"]["provider_access"]["status"] == "unknown"
    store.close()


def test_catalog_denies_actor_only_request():
    request = main.Request({"type": "http", "headers": [(b"x-byq-actor-principal", b"admin")]})
    with pytest.raises(main.HTTPException) as error:
        main.data_center_catalog({"catalog": {"dataset": "funds"}}, request)
    assert error.value.status_code == 401
