"""Fund catalog coverage, version history and publication fences."""

from datetime import datetime, timezone

import pytest
from sqlalchemy.exc import SQLAlchemyError

from app import data_provider as dp
from app import fund_catalog as catalog


class Provider:
    _access_observer = None

    def __init__(self, rows, managers=()):
        self.rows = rows
        self.managers = managers
        self.calls = []

    def _fetch_bounded_dataset(self, endpoint, params, fields, maximum):
        self.calls.append((endpoint, params.copy()))
        if endpoint == "fund_basic":
            rows = [row for row in self.rows if (row["market"], row["status"]) == (
                params["market"], params["status"])]
        else:
            rows = [row for row in self.managers if row["ts_code"] == params["ts_code"]]
        start = int(params["offset"])
        items = [[row.get(field) for field in fields] for row in rows[start:start + maximum]]
        return list(fields), items, dp.Provenance("tushare", endpoint, str(len(self.calls)),
                                                  datetime.now(timezone.utc).isoformat(), False, len(items))


def _row(ts_code, market, status, **fields):
    return {
        "ts_code": ts_code, "market": market, "status": status, "name": "示例证券基金",
        "found_date": "20200102", "management": "示例管理", "fund_type": "股票型", **fields,
    }


def _universe():
    return [
        _row("510001.SH", "E", "L", name="示例医药 ETF", m_fee=0.2, delist_date="20251108"),
        _row("5100021.SH", "E", "D"),
        _row("000001.OF", "O", "L", name="示例医药混合A", fund_type="混合型"),
        _row("000002.OF", "O", "L", name="示例医药混合C", fund_type="混合型"),
        _row("000003.OF", "O", "D"),
    ]


def test_provider_pagination_complete_and_market_validated(monkeypatch):
    monkeypatch.setattr(catalog, "PAGE_SIZE", 1)
    rows = _universe()
    provider = Provider(rows)
    observations = []
    provider._access_observer = lambda *observation: observations.append(observation)
    fetched, coverage = catalog.fetch_catalog(provider, lambda: None)
    assert observations == [("fund_basic", "observed", len(rows))]
    assert set(fetched) == {row["ts_code"] for row in rows}
    assert coverage["missing_fields"]["list_date"] == 5
    assert [(row["market"], row["status"], row["row_count"]) for row in coverage["shards"]] == [
        ("E", "L", 1), ("E", "D", 1), ("E", "I", 0), ("O", "L", 2), ("O", "D", 1), ("O", "I", 0),
    ]
    assert ("fund_basic", {"market": "O", "status": "L", "limit": 1, "offset": 2}) in provider.calls
    assert fetched["510001.SH"]["categories"] == ["ETF", "equity"]
    assert coverage["lifecycle_warnings"] == {"listed_status_with_delist_date": 1, "historical_provider_code": 1}
    assert fetched["510001.SH"]["lifecycle_warnings"] == ["listed_status_with_delist_date"]
    assert fetched["510001.SH"]["found_date"] == "2020-01-02"
    with pytest.raises(dp.ProviderProtocolError):
        catalog.fetch_catalog(Provider([*rows, _row("123456.SH", "O", "L")]), lambda: None)
    with pytest.raises(dp.ProviderProtocolError):
        catalog.fetch_catalog(Provider([*rows, _row("1234561.OF", "O", "L")]), lambda: None)
    with pytest.raises(catalog.IncompleteFundCatalog):
        catalog.fetch_catalog(Provider([*rows, rows[0]]), lambda: None)


def test_catalog_rejects_short_page_with_remaining_source_rows():
    class ShortPageProvider(Provider):
        def _fetch_bounded_dataset(self, endpoint, params, fields, maximum):
            columns, records, proof = super()._fetch_bounded_dataset(endpoint, params, fields, maximum)
            if params["market"] == "O" and params["status"] == "L" and params["offset"] == 0:
                return columns, records[:1], proof
            return columns, records, proof

    with pytest.raises(catalog.IncompleteFundCatalog, match="short terminal page"):
        catalog.fetch_catalog(ShortPageProvider(_universe()), lambda: None)


def test_catalog_versions_filter_history_and_manager_cache():
    store = catalog.FundCatalogStore.from_env()
    try:
        assert store.list() == {"version": None, "items": [], "total": 0, "limit": 50, "offset": 0}
        with pytest.raises(catalog.FundCatalogConflict):
            store.enqueue("incremental", actor="operator")
        rows = _universe()
        provider = Provider(rows, [
            {"ts_code": "000001.OF", "name": "经理甲", "ann_date": "20210104", "begin_date": "20210103"},
        ])
        run = store.enqueue("full", actor="operator")
        assert run["status"] == "queued"
        assert store.enqueue("full", actor="operator")["run_id"] == run["run_id"]
        with pytest.raises(catalog.FundCatalogConflict):
            store.enqueue("incremental", actor="operator")
        assert store.run_next(lambda: provider) == run["run_id"]
        first = store.version()
        assert first["changes"] == {"added": 5, "updated": 0, "status_changed": 0}
        assert first["version_id"] == run["run_id"]
        assert store.status()["runs"][0]["status"] == "completed"
        assert store.list(q="医药", market="O", category="mixed", status="L", limit=1, offset=1)["items"][0][
            "ts_code"] == "000002.OF"
        assert store.list(q="%")["total"] == 0
        assert store.list(q="510001.sh")["total"] == 1
        assert store.detail("5100021.SH")["fund"]["status"] == "D"
        assert store.managers("5100021.SH")["coverage"] == "not_applicable"
        with pytest.raises(ValueError):
            store.refresh_managers("5100021.SH", lambda: pytest.fail("historical provider code requested"))
        assert catalog.screen_rows(store, market="E")[0][0]["ts_code"] == "510001.SH"
        assert catalog.screen_rows(store, symbol="000001.OF")[1] == first
        detail = store.detail("000001.OF")
        assert detail["share_class_coverage"] == "name_match_only"
        assert detail["share_classes"][0]["ts_code"] == "000002.OF"
        assert detail["history"][0]["change"] == "added"
        assert store.managers("000001.OF")["coverage"] == "not_loaded"
        refreshed = store.refresh_managers("000001.OF", lambda: provider)
        assert refreshed["coverage"] == "observed_only"
        assert refreshed["items"][0]["begin_date"] == "2021-01-03"
        assert store.managers("000001.OF") == refreshed
        assert store.refresh_managers("000001.OF", lambda: pytest.fail("unexpected provider call")) == refreshed

        rows[2] = {**rows[2], "status": "D", "due_date": "20250103"}
        store.enqueue("incremental", actor="operator")
        store.run_next(lambda: provider)
        detail = store.detail("000001.OF")
        assert detail["version"]["changes"] == {"added": 0, "updated": 0, "status_changed": 1}
        latest = detail["history"][0]
        assert (latest["change"], latest["previous"]["status"], latest["current"]["status"]) == ("status_changed", "L", "D")
        assert store.screen_rows("000001.OF")[0] == []
        assert store.managers("000001.OF") == refreshed

        noop = store.enqueue("incremental", actor="operator")
        store.run_next(lambda: provider)
        assert store.version() == detail["version"]
        assert store.status()["runs"][0]["run_id"] == noop["run_id"]
        assert store.status()["runs"][0]["version_id"] == detail["version"]["version_id"]

        rows.pop(2)
        store.enqueue("incremental", actor="operator")
        store.run_next(lambda: provider)
        assert store.status()["runs"][0]["error"] == "incomplete_catalog"
        assert store.version() == detail["version"]
        assert store.detail("000001.OF") == detail
    finally:
        store.close()


def test_expired_worker_cannot_publish_and_replacement_can_retry():
    store = catalog.FundCatalogStore.from_env()
    try:
        store.enqueue("full", actor="operator")
        stale = store.claim()
        assert store.claim() is None
        store._execute("UPDATE fund_catalog_runs SET lease_until=clock_timestamp()-interval '1 second'")
        replacement = store.claim()
        assert replacement["run_id"] == stale["run_id"]
        assert replacement["claim_id"] != stale["claim_id"]
        rows, coverage = catalog.fetch_catalog(Provider(_universe()), lambda: None)
        with pytest.raises(catalog.FundCatalogLeaseLost):
            store.publish(stale, rows, coverage)
        store.fail(stale, "provider_unavailable")
        assert store.status()["runs"][0]["status"] == "running"
        assert store.version() is None
        store.publish(replacement, rows, coverage)
        assert store.status()["runs"][0]["status"] == "completed"
    finally:
        store.close()


def test_failed_publication_rolls_back_version_and_changes(monkeypatch):
    store = catalog.FundCatalogStore.from_env()
    original_execute = catalog.execute

    def fail_current_write(connection, sql, params=None):
        if "INSERT INTO fund_catalog_current" in sql:
            raise SQLAlchemyError("injected write failure")
        return original_execute(connection, sql, params)

    try:
        store.enqueue("full", actor="operator")
        monkeypatch.setattr(catalog, "execute", fail_current_write)
        store.run_next(lambda: Provider(_universe()))
        assert store.version() is None
        assert store.list()["items"] == []
        assert store._fetch_one("SELECT count(*) AS total FROM fund_catalog_changes")["total"] == 0
        assert store.status()["runs"][0]["error"] == "catalog_storage_unavailable"
    finally:
        store.close()


def test_catalog_api_auth_and_role_boundary(monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    token = "catalog-test-gateway-service-token-long-enough"
    monkeypatch.setattr(main, "GATEWAY_SERVICE_TOKEN", token)
    bearer = {"authorization": f"Bearer {token}"}
    operator_headers = {"x-byq-actor-principal": "operator", "x-byq-actor-role": "admin"}
    operator = {**bearer, **operator_headers}
    user = {**bearer, "x-byq-actor-principal": "member", "x-byq-actor-role": "user"}
    client = TestClient(main.app)
    base = "/v1/data/fund-catalog"
    monkeypatch.setattr(main, "resolved_tushare_provider", lambda *_: pytest.fail("unexpected provider call"))
    for path in (base, base + "/sync", base + "/000001.OF", base + "/000001.OF/managers"):
        assert client.get(path, headers=operator_headers).status_code == 401
    assert client.post(base + "/sync", headers=operator_headers, json={"mode": "full"}).status_code == 401
    assert client.post(base + "/000001.OF/managers", headers=operator_headers).status_code == 401
    assert client.get(base, headers=bearer).status_code == 401
    assert client.get(base, headers=user).json()["version"] is None
    assert client.get(base + "/sync", headers=user).status_code == 403
    assert client.post(base + "/sync", headers=user, json={"mode": "full"}).status_code == 403
    assert client.post(base + "/000001.OF/managers", headers=user).status_code == 403
    assert client.post(base + "/sync", headers=operator, json={"mode": "full", "foo": 1}).status_code == 422
    assert client.post(base + "/sync", headers=operator, json={"mode": "full"}).status_code == 202
    assert client.get(base + "/sync", headers=operator).json()["runs"][0]["status"] == "queued"
