import json
from datetime import date

import pytest

from app import fund_screen as fs
from app import data_provider as dp

QUERY = dict(endpoint="fund_screen", symbol="生物医药", start_date="20240101", end_date="20240930")


def basic(code, name, found="20200101"):
    return [code, name, "测试管理", "混合型", found, None, "L", "O", None, None, None]


class Provider:
    _access_observer = None

    def __init__(self):
        self.calls = []
        self.catalog = [
            basic("100001.OF", "甲医疗混合-C"), basic("100002.OF", "甲医疗混合-A"),
            basic("100003.OF", "乙医疗指数-A"), basic("100004.OF", "乙创新药股票"),
            basic("100005.OF", "丙医疗混合", "20241001"), basic("100006.OF", "其他股票"),
        ]
        self.managers = [
            ["100002.OF", "张三", "20210101", "20210102", " "],
            ["100004.OF", "李四", "20200303", "20200303", None],
            ["100004.OF", "离任", "20200101", "20200101", "20230101"],
            ["100004.OF", "未披露", "20241001", "20200101", None],
        ]

    def _fetch_bounded_dataset(self, ep, params, fields, limit):
        self.calls.append((ep, params))
        if ep == "fund_basic":
            assert params["market"] == "O" and params["status"] == "L"
            records = self.catalog
        else:
            assert ep == "fund_manager"
            requested = set(params["ts_code"].split(","))
            records = [row for row in self.managers if row[0] in requested]
        offset = params["offset"]
        return list(fields), records[offset:offset + limit], None


def chunk(q):
    start, end = q["start_date"], q["end_date"]
    assert (date.fromisoformat(end) - date.fromisoformat(start)).days < 60
    if q["endpoint"] == "fund_nav":
        nav = [("20240102", 1), ("20240103", 2), ("20240104", 1.5), ("20240930", 5)]
        return [dict(ts_code=q["symbol"], adj_nav=v, nav_date=d, ann_date=d if d != "20240930" else "20241001")
                for d, v in nav if start <= d <= end]
    assert q["endpoint"] == "fund_portfolio" and start == end
    return [dict(ts_code=q["symbol"], symbol=str(i), end_date=end, mkv=i,
                 ann_date="20241001" if end == "20240930" else "20240801", stk_mkv_ratio=i)
            for i in range(1, 12)]


def test_paging_dedup_tenure_nav_and_holdings_cutoff(monkeypatch):
    p = Provider()
    monkeypatch.setattr(fs, "_PAGE", 5)
    rows, proof = fs.build_screen(QUERY, lambda: p, lambda: False, chunk=chunk)
    assert proof["catalog_pages"] == 2 and proof["matching_classes"] == 3 and proof["distinct_products"] == 2
    assert [r["fund_code"] for r in rows] == ["100004.OF", "100002.OF"]
    assert p.calls[-1][1]["ts_code"] == "100002.OF,100004.OF"
    assert [m["name"] for m in rows[0]["managers"]] == ["李四"]
    nav = rows[0]["nav"]
    assert nav["count"] == 3 and nav["return_pct"] == 50 and nav["max_drawdown_pct"] == -25
    assert nav["observed_volatility_pct"] == pytest.approx(88.3883)
    holdings = rows[0]["holdings"]
    assert holdings["period"] == "20240630" and holdings["top10_stock_pct"] == 65
    assert holdings["largest"][0]["code"] == "11"
    assert fs.analyze_screen(rows, proof)["count"] == 2
    assert all("ts_code" not in r for r in rows)


def test_single_code_strict_identity_and_missing_disclosures():
    p = Provider()
    scoped = {**QUERY, "symbol": "100002.OF"}
    with pytest.raises(dp.ProviderProtocolError):
        fs.build_screen(scoped, lambda: p, lambda: False, chunk=chunk)
    p.catalog = [p.catalog[1]]
    p.managers = []
    rows, _ = fs.build_screen(scoped, lambda: p, lambda: False, chunk=lambda q: [])
    assert len(rows) == 1 and rows[0]["nav"] is None and rows[0]["holdings"] is None
    assert rows[0]["managers"] == [] and len(rows[0]["gaps"]) == 3


def test_early_stop_and_overlap_never_publish():
    p = Provider()
    with pytest.raises(InterruptedError):
        fs.build_screen(QUERY, lambda: p, lambda: True, chunk=chunk)
    assert not p.calls
    p.catalog.append(p.catalog[0])
    with pytest.raises(dp.ProviderProtocolError, match="overlap"):
        fs.build_screen(QUERY, lambda: p, lambda: False, chunk=chunk)


def test_screen_stops_after_permission_denial_but_keeps_nav():
    p = Provider()
    calls = []

    def read(q):
        if q["endpoint"] == "fund_portfolio":
            calls.append(q)
            raise dp.ProviderAuthorizationError("denied")
        return chunk(q)

    rows, _ = fs.build_screen(QUERY, lambda: p, lambda: False, chunk=read)
    assert len(calls) == 1
    assert all(row["nav"] and not row["holdings"] and "fund_portfolio 权限未通过" in row["gaps"] for row in rows)


def test_screen_pin_and_cache(byq_test_engine, monkeypatch):
    from app import series_provider
    from app.market_series import MarketSeriesStore, series_scope

    p = Provider()
    calls = []

    def fetch(provider, **q):
        calls.append(q)
        return chunk(q)

    monkeypatch.setattr(series_provider, "fetch_series", fetch)
    scope, req = series_scope(dict(symbols=[QUERY["symbol"]], fields=[QUERY["endpoint"]],
                                  start_date=QUERY["start_date"], end_date=QUERY["end_date"]))
    store = MarketSeriesStore()
    try:
        assert store.read(req)["state"] == "not_prepared"
        assert store.prepare(req, lambda: p) is None
        assert len(calls) == 14
        version = store.assess(req, scope)["ready_input_sha256"]
        assert version and store.read(req, version)["analysis"]["count"] == 2
        assert store.read(req, "0" * 64)["state"] == "version_changed"
        assert store.prepare(req, lambda: p) is None
        assert len(calls) == 14 and len(p.calls) == 2
    finally:
        store.close()


def test_requested_count_ranks_beyond_former_manager_pool():
    p = Provider()
    p.catalog = [basic(f"{i:06d}.OF", f"医疗成长{i}号") for i in range(1, 276)]
    p.managers = [[r[0], "经理", "20200101", "20220101" if i < 256 else "20210101", None]
                  for i, r in enumerate(p.catalog)]
    rows, stats = fs.build_screen({**QUERY, "symbol": "生物医药#1-11"}, lambda: p, lambda: False, chunk=chunk)
    assert stats["manager_pool"] == stats["with_manager_records"] == 275
    assert len([call for call in p.calls if call[0] == "fund_manager"]) == 18
    assert [r["fund_code"] for r in rows] == [f"{i:06d}.OF" for i in range(257, 268)]
    assert stats["batch"]["screened_end"] == 11
    assert stats["batch"]["next_selector"] == "生物医药#12-22"


def test_bare_category_limits_manager_and_detail_work_to_the_batch():
    p = Provider()
    p.catalog = [basic(f"{i:06d}.OF", f"医疗成长{i}号") for i in range(1, 276)]
    reads = []

    def read(scope):
        reads.append(scope)
        return chunk(scope)

    rows, info = fs.build_screen({**QUERY, "symbol": "混合型"}, lambda: p, lambda: False, chunk=read)
    assert info["distinct_products"] == 275 and info["selection_order"] == "founded_date"
    assert info["manager_pool"] == len(rows) == 8
    assert info["batch"]["next_selector"] == "混合型#9-16"
    assert {scope["symbol"] for scope in reads} == {f"{i:06d}.OF" for i in range(1, 9)}

    p.calls.clear()
    rows, info = fs.build_screen({**QUERY, "symbol": "混合型#256-264"}, lambda: p, lambda: False, chunk=chunk)
    assert [row["fund_code"] for row in rows] == [f"{i:06d}.OF" for i in range(256, 265)]
    assert [params["ts_code"].split(",") for ep, params in p.calls if ep == "fund_manager"] == [
        [f"{i:06d}.OF" for i in range(256, 265)],
    ]
    assert info["manager_pool"] == 9


def test_detail_budget_reports_exact_unfinished_range(monkeypatch):
    p = Provider()
    p.catalog = [basic(f"{i:06d}.OF", f"医疗成长{i}号") for i in range(1, 21)]
    p.managers = []
    monkeypatch.setattr(fs, "_DETAIL_SEGMENT_BUDGET", 17)
    rows, info = fs.build_screen({**QUERY, "symbol": "生物医药#4-10"}, lambda: p, lambda: False, chunk=chunk)
    assert [r["fund_code"] for r in rows] == ["000004.OF", "000005.OF"]
    assert info["batch"] == dict(explicit=True, requested_start=4, requested_end=10,
        screened_start=4, screened_end=5, next_selector="生物医药#6-10", shortfall_reason="segment_budget")


def test_screen_later_batches_use_the_same_verified_roster(byq_test_engine, monkeypatch):
    from app import series_provider
    from app.market_series import MarketSeriesStore, series_scope

    p = Provider()
    p.catalog = [basic(f"{i:06d}.OF", f"医疗成长{i}号") for i in range(1, 13)]
    p.managers = []
    monkeypatch.setattr(series_provider, "fetch_series", lambda provider, **q: chunk(q))

    def request(selector):
        return series_scope(dict(symbols=[selector], fields=["fund_screen"],
                                start_date=QUERY["start_date"], end_date=QUERY["end_date"]))[1]

    store = MarketSeriesStore()
    try:
        first = request("生物医药#1-6")
        assert store.prepare(first, lambda: p) is None
        result = store.read(first)
        assert [row["fund_code"] for row in result["rows"]] == [f"{i:06d}.OF" for i in range(1, 7)]
        assert result["integrity"]["batch"]["next_selector"] == "生物医药#7-12"
        before = len(p.calls)
        p.managers = [["000012.OF", "经理", "20200101", "20200101", None]]
        second = request("生物医药#7-12")
        assert store.prepare(second, lambda: p) is None
        later = store.read(second)
        assert len(p.calls) == before
        assert [row["fund_code"] for row in later["rows"]] == [f"{i:06d}.OF" for i in range(7, 13)]
        assert later["integrity"]["ranking_version"] == result["integrity"]["ranking_version"]
        assert later["data_version"] != result["data_version"]

        out_of_range = request("生物医药#13-18")
        assert store.prepare(out_of_range, lambda: pytest.fail("empty batch fetched data")) is None
        exhausted = store.read(out_of_range)
        assert exhausted["state"] == "ready" and exhausted["rows"] == []
        assert exhausted["integrity"]["distinct_products"] == 12
        assert exhausted["integrity"]["batch"]["shortfall_reason"] == "catalog_exhausted"
    finally:
        store.close()


def test_batch_demand_and_continuation_preserve_the_exact_selector(byq_test_engine):
    from app.agent_research import AgentUnauthorized
    from app.conversation_catalog import ConversationCatalogStore
    from app.data_demand import DataDemandStore
    from app.domain_call_admission import _require_research_continuation_arguments
    from app.market_automation import MarketAutomationStore
    from app.market_series import SERIES_TOOL, _query, series_scope
    from app.research_data_continuation import ResearchDataContinuationStore
    from tests.test_data_demand import _context

    selector = "场内医药ETF#9-16"
    scope, requirement = series_scope(dict(symbols=[selector], fields=["fund_screen"],
                                           start_date=QUERY["start_date"], end_date=QUERY["end_date"]))
    context = _context("user")
    catalog, demands, automation = ConversationCatalogStore(), DataDemandStore(), MarketAutomationStore()
    try:
        catalog.create(context["owner_principal"], context["session_id"], context["trace_id"])
        _, created = demands.submit_conversation_preparation(context=context, scope=scope, requirement=requirement,
            automation_store=automation, idempotency_key="screen-batch")
        assert created
        assert automation.claim_data_repair()["requirement_json"] == requirement
    finally:
        for store in (catalog, demands, automation):
            store.close()

    scope = {"kind": "conversation_research", **scope}
    version = "a" * 64
    prompt = ResearchDataContinuationStore._instruction(scope, version, continuation_id="rdcontinuation_" + "1" * 32)
    args = {**_query(requirement), "data_version": version}
    assert args["symbol"] == selector
    assert "MCP 逐次授权和审计" in prompt and "本轮只复读精确回执" in prompt
    assert "byq_agent_authorize" not in prompt and "byq_agent_audit" not in prompt
    payload = prompt.split(f"调用 {SERIES_TOOL}，精确参数 ", 1)[1]
    assert json.JSONDecoder().raw_decode(payload)[0] == args
    _require_research_continuation_arguments(scope, SERIES_TOOL, args, data_version=version)
    for changed in ["场内医药ETF", "场内医药ETF#17-24"]:
        with pytest.raises(AgentUnauthorized):
            _require_research_continuation_arguments(scope, SERIES_TOOL, {**args, "symbol": changed},
                                                     data_version=version)


def test_observed_rankings_keep_ties_and_skip_missing():
    rows = [
        {"fund_code": code, "nav": {"max_drawdown_pct": dd, "return_pct": ret},
         "holdings": {"top10_stock_pct": pct}}
        for code, dd, ret, pct in (("A", -32, 0, 40), ("B", -29, 1, 70),
                                   ("C", -32, 2, None), ("D", None, None, 0))
    ]
    notes = fs.analyze_screen(rows, {})["notes"]
    assert any("收益从高到低为C（2%）、B（1%）、A（0%）" in n for n in notes)
    assert any("越负越深）为B（-29%）、A与C（-32%）" in n for n in notes)
    assert any("股票市值从低到高为D（0%）、A（40%）、B（70%）" in n for n in notes)


@pytest.mark.parametrize("selector", [
    "场内", "场内医", "场内AI", "abc", "医药ETF\n", "医疗.SH", "100001.BJ",
    "生物医药#0-8", "生物医药#01-8", "生物医药#8-7", "生物医药#1-41",
    "场内ETF#1-2\n", "123456.SH#1-1", "场内ETF#12345678-12345678",
])
def test_screen_selector_rejects_ambiguous_or_unsupported(selector):
    with pytest.raises(ValueError):
        fs.screen_selector(selector)


@pytest.mark.parametrize(("selector", "market", "category"), [
    ("医疗", "O", None), ("债券LOF", "O", "LOF"), ("QDII", "O", "QDII"),
    ("场内ETF", "E", "ETF"), ("场内医药ETF", "E", "ETF"), ("123456.SZ", "E", None),
    ("场内医药ETF#1-8", "E", "ETF"), ("生物医药#257-296", "O", None),
])
def test_screen_selector_contract(selector, market, category):
    assert fs.screen_selector(selector)[::3] == (market, category)


def test_local_listed_screen_never_redownloads_directory():
    p = Provider()
    p.managers = [["100001.SH", "张三", "20210101", "20210102", None]]
    data = [dict(ts_code=code, name=name, management="甲基金", fund_type="股票型", invest_type=None, found_date="2020-01-01", list_date="2020-01-03",
                 status="L", market="E") for code, name in [
        ("100001.SH", "甲医药ETF"), ("100002.SZ", "乙医药LOF"), ("100003.SH", "丙科技ETF")]]
    def local(symbol, market):
        assert (symbol, market) == (None, "E")
        return data, {"version_id": "version_a"}

    def prices(q):
        if q["endpoint"] == "fund_daily":
            return [dict(trade_date=d, close=x) for d, x in [("20240103", 1), ("20240201", 1.25)]
                    if q["start_date"] <= d <= q["end_date"]]
        return chunk(q)

    query = {**QUERY, "symbol": "场内医药ETF"}
    rows, info = fs.build_screen(query, lambda: p, lambda: False, chunk=prices, local=local)
    assert [r["fund_code"] for r in rows] == ["100001.SH"]
    assert rows[0]["price"]["return_pct"] == 25 and rows[0]["nav"]["return_pct"] == 50
    assert info["catalog_version"] == "version_a" and info["catalog_source"] == "local"
    assert info["catalog_pages"] == 0 and info["market"] == "E" and info["category"] == "ETF"
    assert [e for e, _ in p.calls] == ["fund_manager"]
    assert "本地基金目录" in fs.analyze_screen(rows, info)["notes"][0]
    data[0]["market"] = "O"
    with pytest.raises(dp.ProviderProtocolError):
        fs.build_screen(query, lambda: p, lambda: False, chunk=prices, local=local)


def test_local_empty_match_is_not_a_provider_fallback():
    p = Provider()
    rows, info = fs.build_screen(QUERY, lambda: p, lambda: False,
                                 local=lambda *_: ([], {"version_id": "version_b"}))
    assert not rows and not p.calls and info["catalog_source"] == "local"


def test_new_version_invalidates_only_unpinned_screens(byq_test_engine, monkeypatch):
    from app import fund_catalog, series_provider
    from app.market_series import MarketSeriesStore, series_scope

    p = Provider()
    version = {"version_id": "first"}
    monkeypatch.setattr(fund_catalog, "screen_rows", lambda *_: (
        [dict(zip(fs._BASIC, row, strict=True)) for row in p.catalog], version))
    monkeypatch.setattr(fund_catalog, "read_version", lambda *_: version)
    monkeypatch.setattr(series_provider, "fetch_series", lambda provider, **q: chunk(q))
    _, req = series_scope(dict(symbols=[QUERY["symbol"]], fields=["fund_screen"],
                               start_date=QUERY["start_date"], end_date=QUERY["end_date"]))
    store = MarketSeriesStore()
    try:
        assert store.prepare(req, lambda: p) is None
        pinned = store.read(req)["data_version"]
        version["version_id"] = "second"
        assert store.read(req)["state"] == "not_prepared"
        assert store.read(req, pinned)["integrity"]["catalog_version"] == "first"
        assert store.prepare(req, lambda: p) is None
        assert store.read(req)["data_version"] != pinned
    finally:
        store.close()


@pytest.mark.parametrize(("selector", "category"), [
    ("债券型", "bond"), ("科技股票型", "equity"), ("货币型", "money_market"), ("混合型", "mixed")])
def test_local_category_uses_metadata_not_name(selector, category):
    data = [dict(ts_code="100001.SH", name="甲科技", management="甲基金", found_date="2020-01-01", list_date="2020-01-03",
                 categories=[category], status="L", market="E"),
            dict(ts_code="100002.SH", name=selector, management="甲基金", found_date="2020-01-01", list_date="2020-01-03",
                 categories=[], status="L", market="E")]
    rows, info = fs._catalog("场内" + selector, "20251231", None, lambda: False,
                             lambda *_: (data, {"version_id": "version_b"}))
    assert info["matching_classes"] == 1
    assert rows[0]["fund_code"] == "100001.SH"


def test_observed_empty_local_screen_is_pinned_without_fetch(byq_test_engine, monkeypatch):
    from app import fund_catalog
    from app.market_series import MarketSeriesStore, series_scope
    _, req = series_scope(dict(symbols=["场内科技ETF"], fields=["fund_screen"],
                               start_date="20250101", end_date="20251231"))
    version = {"version_id": "catalog_one"}
    conflict = {"ts_code": "100001.SH", "status": "L", "market": "E",
                "lifecycle_warnings": ["listed_status_with_delist_date"]}
    monkeypatch.setattr(fund_catalog, "screen_rows", lambda *_: ([conflict], version))
    monkeypatch.setattr(fund_catalog, "read_version", lambda *_: version)
    store = MarketSeriesStore()
    try:
        assert store.prepare(req, lambda: pytest.fail("unnecessary remote directory read")) is None
        result = store.read(req)
        assert result["state"] == "ready" and result["total_rows"] == 0
        assert result["integrity"]["skipped_lifecycle"] == 1
        assert result["analysis"]["count"] == 0
        assert result["data_version"] and store.read(req, result["data_version"])["rows"] == []
    finally:
        store.close()


@pytest.mark.parametrize(("market", "change"), [
    ("E", {"list_date": "20240102"}), ("O", {"found_date": "20240102"}),
    ("E", {"list_date": None}), ("O", {"due_date": "20240930"}),
    ("E", {"delist_date": "20240801"}), ("O", {"found_date": None}),
    ("E", {"list_date": "20191231"}),
])
def test_detail_rejects_unknown_and_ineligible_before_manager_or_price(market, change):
    code = "100001.SH" if market == "E" else "100001.OF"
    candidate = dict(ts_code=code, name="甲医疗", found_date="20200101", list_date="20200202",
                     market=market, status="L", management="甲基金")
    candidate.update(change)
    rows, stats = fs.build_screen({**QUERY, "symbol": code}, lambda: pytest.fail("unexpected remote read"),
                                  lambda: False, local=lambda *_: ([candidate], {"version_id": "sealed"}))
    assert rows == [] and stats["lifecycle_policy"] == "v1"
    assert sum(stats["lifecycle_exclusions"].values()) == 1
