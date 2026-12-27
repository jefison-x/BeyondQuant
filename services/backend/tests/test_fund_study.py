import pytest
from app.market_series import MarketSeriesStore, series_scope
from app.data_center import DataCenterClient, LocalTransport
from app import fund_study as study


def req(ep, sym):
    return series_scope(dict(fields=[ep], symbols=[sym], start_date="20240101", end_date="20240131"))[1]


@pytest.mark.parametrize("ep,sym", [("fund_peer","ALL"),("fund_peer","510300.HK"),
    ("fund_filing","A"), ("fund_filing","基金;"), ("fund_benchmark","科技"), ("fund_peer","沪深300")])
def test_closed_scope(ep,sym):
    with pytest.raises(ValueError):
        req(ep,sym)


def test_unmatched_not_a_peer_group():
    target = dict(ts_code="510300.SH",market="E")
    assert not study.same_group(target, dict(target, ts_code="510301.SH"), {})
    target.update(market="O", benchmark=None)
    assert not study.same_group(target, dict(target), {})
    target.update(benchmark="甲指数×95%+存款×5%",invest_type="被动指数",fund_type="股票")
    assert not study.same_group(target, dict(target, benchmark="甲指数×100%"), {})
    assert study.same_group(target,dict(target),{})


def test_filing_empty_pinned(byq_test_engine,monkeypatch):
    store=MarketSeriesStore()
    client=DataCenterClient(LocalTransport(None,store))
    monkeypatch.setattr(study,"fetch_reference",lambda *args,**kwargs: [])
    q=req("fund_filing","测试")
    assert store.prepare(q,lambda:None) is None
    data=client.history(q,None,0,None)
    assert data["state"]=="ready" and not data["total_rows"]
    assert data["analysis"]["financial_tables"]==[]
    assert client.history(q,data["data_version"],0,None)==data
    with pytest.raises(ValueError):
        client.transport.call("v1","history",dict(requirement=q))
    with pytest.raises(ValueError):
        client.series_input(q,data["data_version"])


def test_manager_cache_only_keeps_observable_overlapping_sessions(monkeypatch):
    active = dict(begin_date="2024-01-01", end_date=None, ann_date="2024-01-01", date_conflict=False)
    records = [active, dict(active, begin_date=None), dict(active, date_conflict=True),
               dict(active, end_date="2024-01-05"), dict(active, begin_date="2024-01-09"),
               dict(active, ann_date="2024-01-09"), dict(active, begin_date="2024-01-06", end_date="2024-01-08")]
    monkeypatch.setattr(study, "fetch_managers", lambda *_: records)
    assert study._window_managers(None, "510300.SH", ["20240105", "20240108"]) == [active]


def test_unknown_index_has_no_verified_count():
    bundle = {"etfs": [dict(ts_code="510300.SH", index_code=None)], "benchmarks": []}
    assert study._link(bundle, "510300.SH")["matched_count"] is None


def test_manager_suffix_matches_whole_company_only():
    row = dict(company="示例", fund_name="科技混合型", type="混合")
    assert study.filing_match("示例基金", row)
    assert study.filing_match("示例基金管理有限公司", row)
    assert not study.filing_match("示例基金", dict(row, company="新示例"))
    assert not study.filing_match("科技基金", row)
    assert not study.filing_match("基金", dict(row, company=None))
