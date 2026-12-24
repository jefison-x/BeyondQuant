"""Run the Data Worker in a child process, substituting only its provider factory."""
import os
import subprocess
import sys
import time

from app.data_provider import (
    AdjustmentFactor, AdjustmentFactorResult, CorporateActionResult, DailyBar,
    DailyResult, PriceLimit, PriceLimitResult, Provenance, SuspensionResult,
    IndexDailyBar, IndexDailyResult, IndexWeightResult, DailyBasicResult,
)
from app.market_readiness import MarketReadinessStore

SYMBOL, DAY = "600036.SH", "20241118"


def provenance(endpoint, count):
    return Provenance(
        provider="tushare", endpoint=endpoint, request_fingerprint="a" * 64,
        retrieved_at="2024-11-19T00:00:00+00:00", cache_hit=False, row_count=count,
    )


class SyntheticProvider:
    def fetch_adjustment_factors(self, day):
        assert day == DAY
        return AdjustmentFactorResult((AdjustmentFactor(SYMBOL, DAY, 1.0),),
                                      provenance("adj_factor", 1))

    def fetch_corporate_actions(self, day):
        assert day == DAY
        return CorporateActionResult((), provenance("dividend", 0))


    def fetch_daily(self, request):
        assert request.trade_date == DAY
        print("FETCH_DAILY", flush=True)
        return DailyResult((DailyBar(SYMBOL, DAY, 10, 11, 9, 10, 9.5, 0.5, 5.26, 100, 1000),),
                           provenance("daily", 1))

    def fetch_price_limits(self, day, *, symbols):
        assert day == DAY and symbols == {SYMBOL}
        return PriceLimitResult((PriceLimit(day, SYMBOL, 9.5, 11, 9),), provenance("stk_limit", 1))

    def fetch_suspensions(self, day):
        assert day == DAY
        return SuspensionResult((), provenance("suspend_d", 0))

    def fetch_daily_basic(self, day):
        assert day == DAY
        return DailyBasicResult((), provenance("daily_basic", 0))

    def fetch_index_weights(self, symbol, start_date, end_date):
        assert end_date == DAY
        return IndexWeightResult((), provenance("index_weight", 0))

    def fetch_index_daily(self, symbol, start_date, end_date):
        assert start_date == end_date == DAY
        return IndexDailyResult((IndexDailyBar(symbol, DAY, 100, 102, 99, 101, 100, 1, 1, 1000, 100000),),
                                provenance("index_daily", 1))


def complete():
    store = MarketReadinessStore()
    try:
        repair, = store._execute("SELECT * FROM market_data_repair_requests")
        requirement = repair["requirement_json"]
        assert repair["status"] == "queued" and requirement["symbols"] == [SYMBOL]
        assert requirement["start_date"] == requirement["end_date"] == DAY
        assert store.assess(requirement)["state"] != "ready"
        env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "BYQ_DATABASE_URL")}
        env["BYQ_DATA_POLL_SECONDS"] = "1"
        with subprocess.Popen([sys.executable, __file__], env=env, stdout=subprocess.PIPE, text=True) as child:
            try:
                deadline = time.monotonic() + 45
                while time.monotonic() < deadline:
                    assert child.poll() is None, "Data Worker terminated early"
                    row, = store._execute("SELECT status FROM market_data_repair_requests")
                    demand, = store._execute("SELECT status FROM data_demands")
                    assert row["status"] != "failed", store._execute("SELECT * FROM market_data_repair_requests")
                    if row["status"] == "completed" and demand["status"] == "ready":
                        break
                    time.sleep(0.5)
                else:
                    raise AssertionError((row, demand))
            finally:
                child.terminate()
                try:
                    output, _ = child.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    raise
            assert child.returncode == 0 and output.splitlines().count("FETCH_DAILY") == 1, output
        assert store.assess(requirement)["state"] == "ready"
        print("PASS Data Worker main loop imported one synthetic daily response and settled verified demand")
    finally:
        store.close()


if __name__ == "__main__":
    from workers.data import worker
    worker.resolved_tushare_provider = lambda credentials: (SyntheticProvider(), None)
    sys.exit(worker.main())
