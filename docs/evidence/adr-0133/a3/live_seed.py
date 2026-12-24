"""Synthetic research fixture for an isolated database only."""
import os
from app import main
from app.market_data import MarketDataStore
from tests.test_market_data import _row
from tests.test_market_scoped_data import _import_calendar

assert os.environ["BYQ_DATABASE_URL"] == (
    "postgresql+psycopg://byq_test:probe@127.0.0.1:5432/byq_domain_test"
)
main.user_store.create_user({
    "username": "live-research", "password": "test-password-123",
    "display_name": "隔离研究测试", "role": "user",
}, actor_role="admin")
calendar = _import_calendar(["20241118", "20241119"])
calendar.close()
store = MarketDataStore()
try:
    rows = [
        _row(symbol="600036.SH", trade_date="20241118", open=10, high=12, low=9, close=11.25),
        _row(symbol="600036.SH", trade_date="20241119", open=11, high=14, low=10, close=12.75),
        _row(symbol="000001.SZ", trade_date="20241118", open=9, high=11, low=8, close=9.50),
    ]
    assert store.import_bars(rows)["inserted"] == len(rows)
finally:
    store.close()
