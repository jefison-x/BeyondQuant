"""Product discovery only projects shared catalog evidence."""

import pytest

from app.db import execute
from app.local_catalog import LocalCatalogVersionError, query_catalog, validate_catalog


@pytest.mark.parametrize("given", [
    {}, {"dataset": "demands"}, {"dataset": "funds", "limit": True},
    {"dataset": "funds", "limit": 101}, {"dataset": "funds", "offset": 20},
    {"dataset": "funds", "version": None}, {"dataset": "funds", "q": "\n"},
    {"dataset": "funds", "q": " "}, {"dataset": "funds", "workspace_id": "private"},
    {"dataset": "funds", "name_contains": None}, {"dataset": "funds", "name_contains": " "},
    {"dataset": "funds", "name_contains": "名" * 129}, {"dataset": "funds", "name_contains": "例\x00"},
])
def test_invalid_queries(given):
    with pytest.raises(ValueError):
        validate_catalog(given)


def _query(engine, **catalog):
    with engine.begin() as connection:
        execute(connection, "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        return query_catalog(connection, catalog)


def _fund(connection, code, name, group, categories, market="E"):
    execute(connection, """INSERT INTO fund_catalog_current (code,market,status,name,management,share_group,payload)
        VALUES(:code,:market,'L',:name,'示例资产管理',:group,:payload)""",
        dict(code=code, market=market, name=name, group=group,
             payload=dict(ts_code=code, management="示例资产管理", categories=categories)))


def test_funds_facets_exact_detail_and_pinned_pagination(byq_test_engine):
    with byq_test_engine.begin() as connection:
        execute(connection, """INSERT INTO fund_catalog_versions(version_id,row_count,mode,coverage,changes)
            VALUES ('hidden-run',5,'full','{}','{}')""")
        _fund(connection, "510001.SH", "示例ETF", None, ["ETF", "equity"])
        _fund(connection, "160002.SZ", "示例LOF", None, ["LOF", "mixed"])
        _fund(connection, "160003.SZ", "示例上市基金", None, [])
        _fund(connection, "001001.OF", "示例债券A", "example-group", ["bond"], market="O")
        _fund(connection, "001002.OF", "示例债券C", "example-group", ["bond"], market="O")
        execute(connection, """INSERT INTO fund_catalog_managers(code,items)
            VALUES ('001001.OF',:manager)""",
            {"manager": [
                {"ts_code": "001001.OF", "name": "示例经理", "begin_date": "2024-01-01",
                 "person_id": "private-projection-marker"},
                {"ts_code": "001001.OF", "name": None, "begin_date": "2023-01-01"},
            ]})

    first = _query(byq_test_engine, dataset="funds", market="e", limit=1)
    assert first["total"] == 3 and first["next_offset"] == 1
    assert first["counts"] == {"market": {"E": 3}, "status": {"L": 3}, "exchange": {"SH": 1, "SZ": 2},
                                "category": {"LOF": 1, "mixed": 1, "ETF": 1, "equity": 1}}
    chinese = _query(byq_test_engine, dataset="funds", market="场内", status="存续", category="混合型")
    assert chinese == _query(byq_test_engine, dataset="funds", market="E", status="L", category="mixed")
    assert _query(byq_test_engine, dataset="funds", status="到期或终止") == _query(
        byq_test_engine, dataset="funds", status="D")
    assert chinese["total"] == 1 and chinese["items"][0]["code"] == "160002.SZ"
    second = _query(byq_test_engine, dataset="funds", market="E", limit=2, offset=1, version=first["version"])
    assert second["next_offset"] is None
    assert [item["code"] for item in second["items"]] == ["160003.SZ", "510001.SH"]
    assert _query(byq_test_engine, dataset="funds", market="E", exchange="SZ", category="etf")["total"] == 0
    assert _query(byq_test_engine, dataset="funds", q="示例资产管理")["total"] == 5
    assert _query(byq_test_engine, dataset="funds", name_contains="示例资产管理")["total"] == 0
    assert _query(byq_test_engine, dataset="funds", name_contains="160002.SZ")["total"] == 0
    selected = _query(byq_test_engine, dataset="funds", q="示例资产管理", name_contains="示例lof")
    assert [item["code"] for item in selected["items"]] == ["160002.SZ"]
    assert _query(byq_test_engine, dataset="funds", name_contains="示例%")["total"] == 0
    name_page = _query(byq_test_engine, dataset="funds", name_contains="债券", limit=1)
    next_name_page = _query(byq_test_engine, dataset="funds", name_contains="债券",
                            offset=1, version=name_page["version"])
    assert [item["code"] for item in next_name_page["items"]] == ["001002.OF"]
    with pytest.raises(LocalCatalogVersionError):
        _query(byq_test_engine, dataset="funds", name_contains="例债券", offset=1, version=name_page["version"])
    exact = _query(byq_test_engine, dataset="funds", q="001001.of")
    asset, = exact["items"]
    assert [manager["name"] for manager in asset["managers"]] == ["示例经理", None]
    assert [row["code"] for row in asset["share_classes"]] == ["001002.OF"]
    assert "private-projection-marker" not in str(exact) and "hidden-run" not in str(exact)
    with pytest.raises(LocalCatalogVersionError):
        _query(byq_test_engine, dataset="funds", market="O", offset=1, version=first["version"])
    with byq_test_engine.begin() as connection:
        execute(connection, """INSERT INTO fund_catalog_versions(version_id,row_count,mode,coverage,changes)
            VALUES ('new-release',5,'incremental','{}','{}')""")
    with pytest.raises(LocalCatalogVersionError):
        _query(byq_test_engine, dataset="funds", market="E", offset=1, version=first["version"])


def test_stock_catalog_uses_latest_verified_members_and_ignores_private_fields(byq_test_engine):
    with byq_test_engine.begin() as connection:
        for key, stamp, code in (("old", "2024-01-01", "600000.SH"), ("new", "2024-01-02", "000001.SZ")):
            execute(connection, """INSERT INTO security_master_snapshots
                (snapshot_id,provider,endpoint,dataset_id,request_fingerprint,statuses_json,row_count,retrieved_at,requested_by)
                VALUES(:key,'tushare','stock_basic',:key,'private-fingerprint','["L","D"]',1,:stamp,'private-actor')""",
                dict(key=key, stamp=stamp))
            execute(connection, """INSERT INTO security_master_snapshot_members
                (snapshot_id,symbol,local_symbol,name,industry,market,exchange,list_status,list_date,asset_type,content_sha256)
                VALUES(:key,:code,:symbol,'示例股票','银行','主板','SZSE','L','20200101','stock','private-hash')""",
                dict(key=key, code=code, symbol=code[:6]))
    catalog = _query(byq_test_engine, dataset="stocks", q="示例", category="银行", exchange="szse")
    item, = catalog["items"]
    assert item["code"] == "000001.SZ" and item["category"] == ["银行"]
    assert _query(byq_test_engine, dataset="stocks", status="上市")["total"] == 1
    assert catalog["coverage"]["requested_statuses"] == ["L", "D"]
    assert "private-" not in str(catalog)


def test_history_ignores_request_snapshots(byq_test_engine):
    with byq_test_engine.begin() as connection:
        execute(connection, """INSERT INTO market_series_snapshots
            (data_version,endpoint,symbol,start_date,end_date,rows_json)
            VALUES ('private-digest','fund_nav','999999.OF','20240103','20240704',:rows)""",
            {"rows": [{"private": True}]})
        execute(connection, """INSERT INTO market_daily_group_symbol_coverage
            (data_source,asset_type,symbol,row_count,date_min,date_max)
            VALUES ('tushare','stock','000001.SZ',3,'20240101','20240105')""")
    body = _query(byq_test_engine, dataset="history", q="daily")
    item, = body["items"]
    assert (item["code"], item["start_date"], item["end_date"], item["row_count"]) == (
        "000001.SZ", "20240101", "20240105", 3)
    assert body["coverage"]["scope"] == "observed_bounds_not_contiguous"
    assert _query(byq_test_engine, dataset="history", q="999999.OF")["total"] == 0
    assert _query(byq_test_engine, dataset="history", q="fund_nav")["total"] == 0

    no_stock_results = _query(byq_test_engine, dataset="history", q="GDP")
    with byq_test_engine.begin() as connection:
        execute(connection, "UPDATE market_daily_group_symbol_coverage SET row_count=4")
    with pytest.raises(LocalCatalogVersionError):
        _query(byq_test_engine, dataset="history", q="GDP", version=no_stock_results["version"])


def test_indices_and_macro_describe_qualified_scope_without_provider_calls(byq_test_engine):
    indices = _query(byq_test_engine, dataset="indices", q="沪深300")
    assert [item["code"] for item in indices["items"]] == ["000300.SH"]
    assert indices["items"][0]["status"] == "registered"
    macro = _query(byq_test_engine, dataset="macro", q="GDP")
    assert [item["code"] for item in macro["items"]] == ["gdp_annual", "gdp_quarter"]
    assert macro["coverage"]["scope"] == "official_release_samples"
    industry = _query(byq_test_engine, dataset="industries")
    assert industry["items"] == [] and industry["coverage"]["status"] == "no_rows_observed"


def test_industry_requires_an_intact_snapshot_and_matching_calendar(byq_test_engine):
    from app.market_readiness import _hash

    calendar = dict(trade_date="20240105", exchange="SSE", is_open=True, previous_open_date="20240104")
    calendar.update(content_sha256=_hash(calendar), data_source="tushare", request_fingerprint="a" * 64,
                    retrieved_at="2024-01-05T12:00:00+00:00")
    proof = dict(provider="tushare", request_fingerprint="b" * 64,
                 retrieved_at=calendar["retrieved_at"], cache_hit=False, row_count=1)
    snapshot = dict(trade_date="20240105", calendar=calendar, source={
        "catalogue": {**proof, "endpoint": "index_classify"},
        "daily": {**proof, "endpoint": "sw_daily"},
    }, industries=[{"index_code": "801010.SI", "industry_name": "农业"}])
    with byq_test_engine.begin() as connection:
        execute(connection, """INSERT INTO market_trading_sessions
            (trade_date,exchange,is_open,previous_open_date,data_source,request_fingerprint,
             retrieved_at,content_sha256,updated_at)
            VALUES (:trade_date,:exchange,:is_open,:previous_open_date,:data_source,:request_fingerprint,
                    :retrieved_at,:content_sha256,now())""", calendar)
        execute(connection, """INSERT INTO market_sw2021_level1_sessions (data_version, trade_date, snapshot_json)
            VALUES (:version,'20240105',:snapshot)""", dict(version=_hash(snapshot), snapshot=snapshot))
    body = _query(byq_test_engine, dataset="industries", q="农业")
    assert body["items"][0]["code"] == "801010.SI"
    assert body["provenance"]["source_version"] == _hash(snapshot)
    with byq_test_engine.begin() as connection:
        execute(connection, """UPDATE market_sw2021_level1_sessions
            SET snapshot_json=jsonb_set(snapshot_json,'{industries,0,industry_name}',to_jsonb(CAST(:name AS text)))""",
            {"name": "篡改行业"})
    with pytest.raises(ValueError, match="snapshot could not be verified"):
        _query(byq_test_engine, dataset="industries")


@pytest.mark.parametrize("extra", [
    {"eligible_on": "20260229"}, {"eligible_on": "2025-01-01"}, {"eligible_on": "29990101"},
    {"eligible_on": "20251231", "status": "L"}, {"dataset": "macro", "eligible_on": "20251231"},
])
def test_historical_catalog_rejects_invalid_boundaries(extra):
    with pytest.raises(ValueError):
        validate_catalog({"dataset": "stocks", **extra})


def test_eligibility_is_versioned_and_checked_before_paging(monkeypatch):
    from app import local_catalog as catalog
    rows = [
        catalog._item(str(i), "sample", market, status, [], list_date=start, found_date=found,
                      delist_date=end, managers=[{"name": "future"}])
        for i, (market, status, start, found, end) in enumerate([
            ("E", "L", "2025-01-02", "2024-12-01", None),
            ("E", "D", "2025-01-01", "2024-12-01", "2025-03-01"),
            ("O", "L", None, "2025-01-01", None),
            ("E", "L", None, "2024-12-01", None),
            ("O", "D", None, "2024-12-01", "2025-01-01"),
            ("O", "D", None, "2024-12-01", None),
        ])]
    monkeypatch.setitem(catalog._LOADERS, "funds", lambda *_: (rows, {}, {}, "test"))
    args = dict(dataset="funds", eligible_on="20250101", limit=1)
    page = query_catalog(None, args)
    assert page["total"] == 2 and page["items"][0]["code"] == "1"
    assert "managers" not in page["items"][0]
    assert page["coverage"]["lifecycle"]["excluded"] == {
        "not_started": 1, "start_unknown": 1, "ended": 1, "end_unknown": 1}
    args.update(offset=1, version=page["version"])
    assert query_catalog(None, args)["items"][0]["code"] == "2"
    with pytest.raises(LocalCatalogVersionError):
        query_catalog(None, dict(args, eligible_on="20250102"))


def test_historical_stock_boundaries_and_index_evidence(monkeypatch, byq_test_engine):
    from app import local_catalog as catalog
    rows = [catalog._item("600000.SH", "A", "CN", "D", [], list_date="20240101", delist_date="20240201")]
    monkeypatch.setitem(catalog._LOADERS, "stocks", lambda *_: (rows, {}, {}, "test"))
    assert query_catalog(None, dict(dataset="stocks", eligible_on="20240101"))["total"] == 1
    assert query_catalog(None, dict(dataset="stocks", eligible_on="20240201"))["total"] == 0
    first = _query(byq_test_engine, dataset="indices", eligible_on="20240101")
    assert first["total"] == 0 and first["coverage"]["lifecycle"]["excluded"]["no_observation"] > 0


def test_legacy_code_is_unverified_identity_not_date_conflict(monkeypatch):
    from app import local_catalog as catalog
    row = catalog._item("1000001.OF", "legacy", "O", "D", [], found_date="2010-01-01",
                        due_date="2018-01-01", lifecycle_warnings=["historical_provider_code"])
    monkeypatch.setitem(catalog._LOADERS, "funds", lambda *_: ([row], {}, {}, "test"))
    result = query_catalog(None, dict(dataset="funds", eligible_on="20150101"))
    assert result["total"] == 0
    assert result["coverage"]["lifecycle"]["excluded"] == {"historical_provider_code": 1}
