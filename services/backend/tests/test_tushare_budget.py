"""No provider/network, no credential material. Exercise two independent DB pools."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.data_provider import (ProviderAuthorizationError, ProviderRateLimited, TransportResponse,
                               TushareConfig, TushareProvider)
from app.tushare_budget import Budget, BudgetStore, DailyLimit, provider_budget


def test_points_profile_and_overrides(monkeypatch):
    monkeypatch.delenv("TUSHARE_POINTS", raising=False)
    monkeypatch.delenv("TUSHARE_REQUEST_INTERVAL_SECONDS", raising=False)
    assert TushareConfig.from_env().request_interval_seconds == 0.34
    monkeypatch.setenv("TUSHARE_POINTS", "3000")
    assert Budget.from_env().daily == 100000
    monkeypatch.setenv("TUSHARE_POINTS", "5000")
    assert Budget.from_env().daily is None
    assert Budget.from_env().minute == 500
    assert TushareConfig.from_env().request_interval_seconds == 0.13
    monkeypatch.setenv("TUSHARE_REQUEST_INTERVAL_SECONDS", "0.01")
    assert Budget.from_env().interval == 0.13
    monkeypatch.setenv("TUSHARE_REQUEST_INTERVAL_SECONDS", "0.7")
    assert Budget.from_env().interval == 0.7
    for invalid in ("nan", "-1", "inf", "61"):
        monkeypatch.setenv("TUSHARE_REQUEST_INTERVAL_SECONDS", invalid)
        with pytest.raises(ValueError):
            Budget.from_env()


def test_cross_worker_schedule_and_day(byq_test_engine):
    first, second = BudgetStore(), BudgetStore()
    try:
        rules = Budget(2000, 200, 2, 1.0)
        with ThreadPoolExecutor(2) as pool:
            delays = list(pool.map(lambda s: s.claim("daily", rules), (first, second)))
        assert min(delays) == 0 and 0 < max(delays) <= 1
        assert first.claim("adj_factor", rules) > 0
        first._execute("UPDATE tushare_budget SET next_at=now(), attempts=2")
        with pytest.raises(DailyLimit):
            second.claim("daily", rules)
        assert second.claim("adj_factor", rules) == 0
        second._execute("UPDATE tushare_budget SET next_at=now(), day=day-1")
        assert first.claim("daily", rules) == 0
        assert first.usage() == {"daily": 1}
        second.cooldown("daily")
        assert first.claim("daily", rules) > 0
    finally:
        first.close()
        second.close()


def test_projection_authority_and_receipts(byq_test_engine, monkeypatch):
    monkeypatch.setenv("TUSHARE_POINTS", "5000")
    store = BudgetStore()
    try:
        store._execute("""INSERT INTO provider_access_observations
          (endpoint,status,source,credential_id,credential_version,row_count) VALUES
          ('income_vip','observed','sync','fixture',1,42),
          ('daily','empty','sync','fixture',2,0),
          ('daily_basic','observed','sync','other',2,8)""")
        current = [{"credential_id": "fixture", "version": 2}]
        assert "interfaces" not in provider_budget(current, admin=False)
        data = provider_budget(current, admin=True)
        assert data["actual_credential_tier_detected"] is False
        assert data["official_calls_per_api_per_day"] is None
        assert [(r["endpoint"], r["status"]) for r in data["interfaces"]] == [("daily", "empty")]
        assert provider_budget([], admin=True)["interfaces"] == []
        assert "fixture" not in json.dumps(data)
    finally:
        store.close()


def test_retries_counted_access_denied_not_retried(byq_test_engine, monkeypatch):
    monkeypatch.setenv("TUSHARE_POINTS", "5000")

    class Fake:
        responses = [
            {"code": 429}, {"code": 0, "data": {"fields": [], "items": []}},
            {"code": 2001, "msg": "抱歉，您没有接口访问权限"},
        ]

        def post(self, *args):
            return TransportResponse(200, json.dumps(self.responses.pop(0)).encode())

    provider = TushareProvider(TushareConfig.from_env(), transport=Fake())
    provider._request({"api_name": "income_vip"})
    with pytest.raises(ProviderAuthorizationError):
        provider._request({"api_name": "daily_basic"})
    assert provider_budget([], admin=True)["calls_today"] == {"daily_basic": 1, "income_vip": 2}
    with pytest.raises(ProviderRateLimited):
        provider._decode(json.dumps({"code": 2001, "msg": "每分钟最多访问该接口500次"}).encode())


def test_direct_and_environment_defaults_use_https(monkeypatch):
    from app.data_provider import TushareConfig
    monkeypatch.delenv("TUSHARE_API_URL", raising=False)
    assert TushareConfig("").api_url == TushareConfig.from_env().api_url == "https://api.tushare.pro"
