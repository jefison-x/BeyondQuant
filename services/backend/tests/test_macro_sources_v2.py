"""ADR-0149 contract fixtures for field shape, exact dimensions, and auxiliary events."""
from datetime import date
from unittest.mock import Mock, patch

import pytest

from app import data_provider as dp
from app.macro_dataset import DATASETS, derive, observations, refresh, rate_fields


def provider(*rows):
    client = Mock(_access_observer=None)
    fields = list(rows[0])
    client._fetch_bounded_dataset.return_value = (fields, [[r[k] for k in fields] for r in rows], None)
    return client


def read(endpoint, *rows):
    return observations(provider(*rows), endpoint, '20250201', '20250228')


def test_extended_indicators_and_partial_cohorts():
    assert [len(DATASETS[k].fields) for k in ('cn_cpi', 'cn_ppi', 'cn_pmi')] == [12, 30, 59]
    row = dict(period_end='20250228', pmi010100=52.4, pmi010300=48, pmi010500=53.7,
               pmi010400=52, pmi011200=50, pmi011300=49)
    derive('cn_pmi', [row])
    assert row['large_minus_small'] == 4.4
    assert row['orders_minus_production'] == 1.7
    assert row['input_minus_output'] == 1
    assert row['services_minus_construction'] is None


def test_schema_upgrade_requires_backfill():
    old = [{'period_end': '20241231', 'month': '202412', 'nt_yoy': 1}]
    with patch('app.macro_dataset.observations', return_value=old) as fetch:
        refresh(None, 'cn_cpi', old, date(2025, 3, 5))
    assert fetch.call_args.args[2] == '19900101'


def test_repo_code_and_field_identity():
    row = dict(trade_date='20250210', ts_code='DR007.IB', weight=1.4, close=1.6, amount=123)
    assert read('repo_dr007', row)[0]['weight'] == 1.4
    assert 'amount' not in rate_fields('repo_dr007')
    for other in [dict(ts_code='R007.IB'), dict(weight=float('nan')), dict(weight=False)]:
        with pytest.raises(dp.ProviderProtocolError):
            read('repo_dr007', {**row, **other})


def test_pivot_and_validate_series_measurements():
    row = dict(trade_date='20250201', category='Manufacturing PMI', unit='points', value=50.1)
    monthly = read('us_pmi', row, dict(row, category='Composite PMI', value=51.3))
    assert len(monthly) == 1 and monthly[0]['period_end'] == '20250228'
    assert monthly[0]['services'] is None
    for invalid in [dict(unit='percent'), dict(value=104), dict(category='arbitrary')]:
        with pytest.raises(dp.ProviderProtocolError):
            read('us_pmi', {**row, **invalid})


def test_event_contract_does_not_trust_forecast_or_arbitrary_text():
    row = dict(date='20250214', country='中国', event='中国未偿还贷款增长年率(%)(年度)(一月)', value='7.5%')
    got = read('eco_cal', row, row, dict(row, value=None), dict(row, value='7.6%'),
               dict(row, event='不允许的自由输入'), dict(row, date='20250215', value=None))
    assert len(got) == 2 and got[0]['event_count'] == 3
    assert got[0]['missing_count'] == 1
    assert all(e['period'] == '202501' and e['conflict'] for e in got[0]['events'])
    assert got[1]['events'][0]['value'] is None
    assert '不允许' not in repr(got)


def test_calendar_month_is_not_an_observation_or_announcement_proof():
    row = dict(month='202502', publish_date='20250203', title='居民消费价格指数月度报告',
               issuing_org='国家统计局', data_api='cn_cpi')
    entries = read('cn_schedule', row, dict(row, month='202503', publish_date='20250303'))
    assert len(entries) == 1
    assert entries[0]['events'][0]['value'] is None
    assert entries[0]['events'][0]['period'] is None


def test_fx_unit_and_yield_curve():
    r = read('fx_jpy', dict(trade_date='20250211', ts_code='CNYJPY', mid_rate=4.22))
    derive('fx_jpy', r)
    assert r[0]['cny_per_jpy'] == .0422
    us = dict(period_end='20250211', y2=4.51, y10=4.08)
    derive('us_tycr', [us])
    assert us['ten_minus_two_bp'] == -43


def test_calendar_december_rollover_preserves_plans_only():
    prior = [dict(date='20251212', period_end='20251212', event_count=1, events=[])]
    client = provider(dict(month='202601', publish_date='20260105', title='采购经理指数月度报告',
                           issuing_org='国家统计局', data_api='cn_pmi'))
    rows = refresh(client, 'cn_schedule', prior, date(2026, 1, 7))
    assert [r["archived_schedule"] for r in rows] == [True, False]
    assert not any("published_at" in r for r in rows)
    assert "archived_schedule" not in prior[0]


def test_quotes_are_aggregated_by_day_with_exact_distinct_banks():
    row = dict(date="20250203", bank="甲银行",
               **{term + side: 1.02 for term in ("on", "1w", "2w", "1m", "3m", "6m", "9m", "1y")
                  for side in ("_a", "_b")})
    other = dict(row, bank="乙银行", on_a=1.08)
    got = read("shibor_quote", other, row)
    assert len(got) == 1 and got[0]["bank_count"] == 2
    assert got[0]["on_a_mean"] == 1.05 and got[0]["on_a_range_bp"] == 6
    assert got == read("shibor_quote", row, other)
    with pytest.raises(dp.ProviderProtocolError):
        read("shibor_quote", row, row)


def test_reserve_publication_metadata_stays_distinct_from_period():
    row = dict(month="202502", gold_oz=100, gold_usd=25, gold_sdr=18, usd_sdr=.72,
               ann_date="20250307")
    data = read('gold_reserves', row)
    assert data[0]['period_end'] == "20250228" and data[0]['ann_date'] == "20250307"
    assert 'published_at' not in data[0]
    derive('gold_reserves', data)
    assert data[0]['implied_usd_per_oz'] == 2500
    with pytest.raises(dp.ProviderProtocolError):
        read("gold_reserves", dict(row, ann_date="20250231"))


def test_missing_us_market_day_not_a_zero_yield():
    row = dict(date="20250203", **{field: None for field in DATASETS["us_tycr"].fields})
    result = read("us_tycr", row)
    derive("us_tycr", result)
    assert result[0]["ten_minus_two_bp"] is None
    with pytest.raises(dp.ProviderProtocolError):
        read("us_tycr", dict(row, y2=True))
