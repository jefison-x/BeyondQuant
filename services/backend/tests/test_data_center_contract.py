from contextlib import nullcontext
from copy import deepcopy
import pytest
from app.data_center import DataCenterClient, LocalTransport
from app.macro_database import MacroDatabaseStore
from app.research_calculations import local_series


def client():
    rows = [dict(period_end=f"{year}0131", month=f"{year}01", inc_month=inc,
                 inc_cumval=inc, stk_endval=stk) for year, inc, stk in [(2024, 200, 100), (2025, 300, 110)]]
    store = object.__new__(MacroDatabaseStore)
    store._transaction = nullcontext
    store._load = lambda *args: dict(data_version="1"*64, observations=deepcopy(rows), status="ready", stored_at="20260101")
    return DataCenterClient(LocalTransport(store, None))


def test_versioned_transport_and_no_implicit_scope_expansion():
    c = client()
    scope = dict(start="20250101",end="20250131")
    v1 = c.read("sf_month", **scope)
    assert v1["rows"][0]["stock_yoy_pct"] is None
    assert "contract_version" not in v1
    v2 = c.read("sf_month", **scope, metric="stock_yoy_pct", include_baseline=True)
    assert v2["data_version"] == v1["data_version"]
    assert v2["contract_version"] == "data-center.v2"
    assert v2["rows"] == [{"month":"202501","period_end":"20250131","stock_yoy_pct":10}]
    assert v2["analysis"]["selected_metric"]["points"] == [dict(period_end="20250131", value=10)]
    with pytest.raises(ValueError):
        c.read("sf_month", **scope, metric="private")
    with pytest.raises(ValueError):
        c.transport.call("v9", "read", {})
    with pytest.raises(ValueError):
        c.transport.call("v1", "read", dict(endpoint="sf_month",metric="stock_yoy_pct"))
    with pytest.raises(ValueError):
        c.read("cn_cpi", **scope, include_baseline=True)


def test_client_replacement():
    class FakeTransport:
        def call(self, version, operation, payload):
            assert (version,operation,payload["endpoint"]) == ("v2","read","sf_month")
            return {"state":"empty","data_version":None}
    assert local_series(DataCenterClient(FakeTransport()),dict(endpoint="macro_local",symbol="SOCIAL_FINANCING",
        start_date="20250101",end_date="20250131",metric="inc_month"))["state"]=="empty"


def test_schedule_fencing_and_interval(byq_test_engine):
    from app.data_schedule import ScheduleStore
    from app.research_calculations import CalculationStore
    from app.user_auth import UserAuthStore

    UserAuthStore()
    CalculationStore()
    s = ScheduleStore()
    s._execute("""INSERT INTO users(user_id,username,display_name,password_hash,status,role,created_at,updated_at)
                VALUES ('schedule','schedule','test','unused','active','admin',now(),now())""")
    assert not s.current()["enabled"]
    s.configure("schedule", dict(enabled=True, interval_hours=12))
    due = "UPDATE data_center_schedule SET next_run_at=now()"
    s._execute(due)

    def finish(task_id, actor, force):
        assert not s.claim()
        s._execute("UPDATE macro_update_tasks SET status='partial' WHERE task_id=:id", dict(id=task_id))
        return "partial"

    s.tick(finish)
    assert s._fetch_one("SELECT next_run_at>now()+interval '11 hours' AS ok FROM data_center_schedule")["ok"]
    s._execute(due)

    def changed(*args):
        s.configure("schedule", dict(enabled=False, interval_hours=6))
        return finish(*args)

    s.tick(changed)
    assert s.current()["last_status"] is None and not s.current()["enabled"]
    s.configure("schedule", dict(enabled=True, interval_hours=6))
    s._execute(due)
    s._execute("UPDATE users SET role='user' WHERE username='schedule'")
    assert not s.claim() and s.current()["last_status"] == "denied"


def test_missing_measurement_is_not_zero():
    from app.series_comparison import _registered_pair

    def side(ep, values):
        rows = [dict(period_end=f"2026110{i}", weight=v) for i,v in enumerate(values,1)]
        return dict(endpoint=ep, state="ready", data_version="1"*64, metric="weight", fields={"weight":"利率"},
                    rows=rows,total_rows=len(rows),integrity=dict(status="observed_only"),
                    start_date="20261101",end_date="20261130")

    result = _registered_pair(side("repo_r007",[1, None, 1.4]), side("repo_dr007",[1,2,1.3]), 0)
    assert result["missing_left"] == result["unmatched_right"] == 1
    assert result["latest_difference"] == 10 and result["difference_unit"] == "基点"
    assert result["funding_groups"]["month_end"] == {"mean_bp": 10, "count": 1}
