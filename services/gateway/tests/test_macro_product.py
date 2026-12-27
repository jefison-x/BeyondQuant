"""Data center schedule and existing macro reads share the Product session."""
from fastapi.testclient import TestClient

from app import main, product_api


def test_macro_product_keeps_v1_and_guards_schedule(monkeypatch):
    user = {"user_id": "user_" + "a" * 32, "username": "viewer", "role": "user"}
    monkeypatch.setattr(product_api, "GATEWAY_SERVICE_TOKEN", "g" * 48)
    monkeypatch.setattr(product_api, "PRODUCT_TOKEN", "p" * 48)
    monkeypatch.setattr(product_api, "resolve_user", lambda request: user)
    monkeypatch.setattr(product_api, "_trusted_agent_headers", lambda request: {})
    calls = []

    def backend(method, path, payload=None, *, headers=None, params=None):
        calls.append((method, path, payload, headers, params))
        return payload or {"datasets": []}

    monkeypatch.setattr(product_api, "_backend_request", backend)
    client = TestClient(main.app)
    path = "/api/product/data-center/macro"
    schedule = {"enabled": True, "interval_hours": 12}
    assert client.post(path + "/schedule", json=schedule).status_code == 401
    client.cookies.set(product_api.SESSION_COOKIE, "opaque-session")
    assert client.post(path + "/schedule", json=schedule,
                       headers={"x-byq-actor-role": "admin"}).status_code == 403
    assert not calls
    assert client.get(path).json() == {"datasets": []}
    for query in ({"endpoint": "cn_cpi"}, {"endpoint": "sf_month", "metric": "stock_yoy_pct",
                                           "include_baseline": "true", "data_version": "1"*64}):
        assert client.get(path + "/history", params=query).status_code == 200
        assert calls[-1][1] == "/v1/data/macro/history"
        assert calls[-1][-1] == query
    user.update(role="admin", username="operator")
    assert client.post(path + "/schedule", json=schedule,
                       headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert len(calls) == 3
    assert client.post(path + "/schedule", json=schedule).json() == schedule
    assert calls[-1][:3] == ("POST", "/v1/data/macro/schedule", schedule)
    assert calls[-1][3]["x-byq-owner-user-id"] == user["user_id"]
    assert calls[-1][3]["x-byq-actor-role"] == "admin"
    assert calls[-1][3]["x-byq-product-human-actor"] == "true"
