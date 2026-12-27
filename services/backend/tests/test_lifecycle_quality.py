from fastapi.testclient import TestClient

from app import main
from app.db import execute
from app.lifecycle_quality import _listing
from app.market_readiness import _hash


def test_date_checks_respect_fund_venue_and_term():
    row = dict(code="000101.OF", name="A", market="O", status="L", found_date="2021-01-02")
    assert _listing(row, "20240201", True) is None
    historical = _listing(dict(row, lifecycle_warnings=["historical_provider_code"]), "20240201", True)
    assert historical["reasons"] == ["historical_provider_code"] and historical["severity"] == "review"
    row["market"] = "E"
    assert _listing(row, "20240201", True)["reasons"] == ["missing_listing"]
    row.update(list_date="2021-01-01", due_date="2020-12-31")
    issue = _listing(row, "20240201", True)
    assert issue["severity"] == "conflict"
    assert issue["reasons"] == ["invalid_term", "listed_before_found", "past_due"]


def test_quality_read_is_authenticated_versioned_and_projected(byq_test_engine, monkeypatch):
    monkeypatch.setattr(main, "GATEWAY_SERVICE_TOKEN", "g" * 48)
    client = TestClient(main.app)
    path = "/v1/data/lifecycle-quality?dataset=industries"
    assert client.get(path).status_code == 401
    client.headers.update({"Authorization": "Bearer " + "g" * 48})
    assert client.get(path).status_code == 401
    client.headers.update({"x-byq-actor-principal": "reader"})
    result = client.get(path)
    assert result.status_code == 200, result.text
    assert result.json()["source_version"] is None
    assert client.post(path).status_code == 405
    assert client.get(path + "&offset=1").status_code == 409
    symbols = [f"{n:06d}.SZ" for n in range(1, 28)]
    doc = {
        "industries": [{"index_code": "801010.SI", "industry_name": "测试"}],
        "session_dates": ["20250115", "20250131"],
        "security_lifecycle": {s: ["20250120", None] for s in symbols},
        "membership": {"801010.SI": [dict(ts_code=s, in_date="20250101", out_date=None) for s in symbols]},
        "private": "not-public",
    }
    with byq_test_engine.begin() as conn:
        execute(conn, """INSERT INTO market_sw2021_breadth_snapshots(data_version,start_date,end_date,snapshot_json)
            VALUES (:version,'20250115','20250131',:doc)""", {"version": _hash(doc), "doc": doc})
    result = client.get(path)
    assert result.status_code == 200 and "not-public" not in result.text
    page = result.json()
    assert page["total"] == page["matches"] == page["reviews"] == 27
    assert page["conflicts"] == 0 and len(page["items"]) == 25
    assert page["items"][0]["reasons"] == ["entered_before_listing"]
    assert client.get(path + "&q=000027").json()["matches"] == 1
    assert client.get(path + "&severity=conflict").json()["matches"] == 0
    assert client.get(path + "&offset=25&version=" + page["version"]).json()["items"][1]["code"] == symbols[-1]
    assert client.get(path + "&offset=25&q=X&version=" + page["version"]).status_code == 409
    with byq_test_engine.begin() as conn:
        execute(conn, "UPDATE market_sw2021_breadth_snapshots SET snapshot_json='{}'::jsonb")
    assert client.get(path).status_code == 503
