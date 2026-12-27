from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.market_series import series_scope
from app.series_provider import SERIES_FIELDS


@pytest.mark.parametrize("endpoint", [*SERIES_FIELDS, "fund_screen"])
def test_historical_cutoff_precedes_all_series_io(endpoint):
    from app.main import _research_error_detail
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    with pytest.raises(ValueError) as exc:
        series_scope(dict(symbols=["医疗" if endpoint == "fund_screen" else "000001.OF"],
                          fields=[endpoint], start_date="20200101", end_date=today.strftime("%Y%m%d")))
    assert _research_error_detail(exc.value) == {
        "code": "historical_date_required", "field": "end_date",
        "latest_allowed_date": (today-timedelta(days=1)).strftime("%Y%m%d")}


@pytest.mark.parametrize("ep", ["fund_nav", "fund_portfolio", "fund_div"])
def test_admit_otc_series(ep):
    _, req = series_scope(dict(symbols=["123456.OF"], fields=[ep], start_date="20200101", end_date="20250331"))
    assert req["endpoint"] == ep and req["symbol"] == "123456.OF"


@pytest.mark.parametrize("ep,code,reason", [
    ("fund_daily", "123456.OF", "unsupported_symbol"), ("fund_adj", "123456.OF", "unsupported_symbol"),
    ("fund_share", "123456.OF", "unsupported_symbol"), ("fund_portfolio", "123456.OF", "period_end_required"),
    ("cn_gdp", "GDP", "period_end_required"), ("cn_ppi", "CPI", "invalid_symbol"),
    ("income", "ALL", "period_end_required"), ("fund_screen", "医药;多余", "unsupported_symbol")])
def test_market_refusal_guidance(ep, code, reason):
    from app.main import _research_error_detail
    with pytest.raises(ValueError) as exc:
        series_scope(dict(symbols=[code], fields=[ep], start_date="20250301", end_date="20250315"))
    assert _research_error_detail(exc.value)["code"] == reason
