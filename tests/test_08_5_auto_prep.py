"""Step 08.5 real-path isolated regression tests (synthetic data only, mocks ONLY underlying fetchers!):
- Default ALL sources disabled (`enabled=False`), zero calls to `pe.fetch_yahoo_daily_bars`.
- Local macro calendar (`macro_calendar_local`) and networked macro indicators (`macro_indicators_network`)
  have SEPARATE switches and SEPARATE success states (enabling local calendar NEVER triggers network!).
- Per-symbol real trading-day gap detection: returning ONLY first & last day (missing interior
  trading day) MUST NOT advance `coverage_until` to `target_end` and stays `stale`!
- Offline / warning in `macro_indicators_network` MUST NOT record `last_success_at` or today's `coverage_until`!
- SEC filings: enqueue != success (`queued` until real `ProfileRefreshState` succeeds); >10 profiles rotate.
- Single-source 429 rate-limit backoff isolates failure; post-success cooldown skips repeat ticks;
  disable & stop event abort cleanly.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from threading import Event
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import auto_prep, daily_pnl_repo, db, main, research_jobs  # noqa: E402
from app.analytics import price_evidence as pe  # noqa: E402


@pytest.fixture
def env_08_5(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    monkeypatch.setattr(research_jobs, 'signal_research_job_ready', lambda: None)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    return client, owner


def _bar(market: str, symbol: str, day: date, close: str, currency: str = 'USD') -> pe.PriceBarRecord:
    return pe.PriceBarRecord(
        market=market,
        symbol=symbol,
        currency=currency,
        trading_date=day,
        business_date_bj=day,
        close_price=Decimal(close),
        price_basis='unadjusted_close',
        source='synth_yahoo',
        is_official=True,
        is_estimated=False,
        available_at=datetime(day.year, day.month, day.day, 23, 0, tzinfo=timezone.utc),
    )


def test_08_5_interior_gap_not_complete_full_fill_cooldown_and_disable(env_08_5, monkeypatch):
    client, owner = env_08_5
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Prep IBKR', platform='ibkr', currency='USD'))
        s.add(db.Instrument(
            id=str(uuid4()), owner_id=owner, account_id=acct_id,
            symbol='PREP B', currency='USD', asset_type='stock', market='US', provider_symbol='PREP-B', enabled=1,
        ))

    t_now = datetime(2026, 11, 18, 22, 0, tzinfo=timezone.utc)
    expected_tds = auto_prep._expected_us_trading_days(date(2026, 11, 4), date(2026, 11, 18))
    assert expected_tds and len(expected_tds) >= 5

    # 1) Default ALL disabled -> ZERO calls; unconnected sources rejected (422)
    st0 = client.get('/api/system/auto-prep')
    assert st0.status_code == 200
    assert all(s['enabled'] is False for s in st0.json()['sources'])
    assert client.put('/api/system/auto-prep/sources/earnings_dividend_schedule', json={'enabled': True}).status_code == 422
    assert client.put('/api/system/auto-prep/sources/okx_daily_prices', json={'enabled': True}).status_code == 422
    assert client.put('/api/system/auto-prep/sources/cn_fund_nav', json={'enabled': True}).status_code == 422

    # 2) First run returns ONLY first & last trading day (missing interior days!) -> coverage_until MUST NOT reach 11-18!
    calls: list[str] = []

    def _first_last_only(symbol: str, *, market: str = 'US', date_from: date, date_to: date, currency: str = 'USD', timeout: float = 8.0):
        calls.append(symbol)
        return [_bar(market, symbol, expected_tds[0], '400', currency), _bar(market, symbol, expected_tds[-1], '420', currency)]

    monkeypatch.setattr(pe, 'fetch_yahoo_daily_bars', _first_last_only)
    assert client.put('/api/system/auto-prep/sources/us_prices_benchmarks', json={'enabled': True}).status_code == 200
    r1 = auto_prep.run_auto_prep_tick(owner, now_utc=t_now)
    us1 = next(s for s in r1.status.sources if s.source_key == 'us_prices_benchmarks')
    # Interior gap exists -> coverage_until stops at expected_tds[0] (NOT 2026-11-18!) and freshness stays `stale`!
    assert us1.coverage_until == expected_tds[0].isoformat()
    assert us1.freshness_status == 'stale'

    # 3) Second run fills ALL trading days -> coverage_until advances to 2026-11-18 & cooldown skips next tick!
    calls.clear()
    monkeypatch.setattr(
        pe,
        'fetch_yahoo_daily_bars',
        lambda symbol, *, market='US', date_from, date_to, currency='USD', timeout=8.0: (
            calls.append(symbol) or [_bar(market, symbol, d, '420', currency) for d in expected_tds if date_from <= d <= date_to]
        ),
    )
    r2 = auto_prep.run_auto_prep_tick(owner, now_utc=t_now + timedelta(minutes=2))
    us2 = next(s for s in r2.status.sources if s.source_key == 'us_prices_benchmarks')
    assert us2.coverage_until == '2026-11-18'
    assert us2.freshness_status == 'up_to_date'

    # Cooldown skips immediate repeat tick
    calls.clear()
    r3 = auto_prep.run_auto_prep_tick(owner, now_utc=t_now + timedelta(minutes=5))
    assert 'us_prices_benchmarks' in r3.skipped_sources
    assert calls == []

    # ZERO daily_close rows written!
    with db.Session() as s:
        _src, docs = daily_pnl_repo.load_daily_pnl_range(s, owner, 'USD', date(2026, 11, 4), date(2026, 11, 18))
        assert all(v is None for v in docs.values())

    # Disable stops execution even after cooldown
    assert client.put('/api/system/auto-prep/sources/us_prices_benchmarks', json={'enabled': False}).status_code == 200
    r4 = auto_prep.run_auto_prep_tick(owner, now_utc=t_now + timedelta(hours=4))
    assert 'us_prices_benchmarks' in r4.skipped_sources


def test_08_5_separate_macro_switches_offline_no_fake_success_and_sec_rotation(env_08_5, monkeypatch, tmp_path):
    client, owner = env_08_5
    # Create 12 confirmed SEC profiles
    with db.Session.begin() as s:
        for i in range(12):
            cik = f'{1000000 + i:010d}'
            s.add(db.ResearchProfile(
                id=str(uuid4()),
                owner_id=owner,
                raw_symbol=f'SYM{i}',
                canonical_code=f'SYM{i}',
                provider_symbol=f'SYM{i}',
                market='US',
                currency='USD',
                asset_type='stock',
                display_name=f'Synth {i}',
                external_ids={'cik': cik},
                field_sources={'_sec_binding': {'cik': cik, 'confirmed': True, 'entity_kind': 'issuer', 'entity_name': f'Synth {i}'}},
            ))

    cal_file = tmp_path / 'macro_calendar.json'
    cal_file.write_text(json.dumps({
        'schema_version': 1,
        'updated_at': '2026-11-18T08:00:00+08:00',
        'events': [],
    }), encoding='utf-8')

    # 1) Enable ONLY `macro_calendar_local` -> MUST NEVER trigger network fetch!
    net_calls: list[str] = []
    monkeypatch.setattr(
        pe,
        'fetch_yahoo_daily_bars',
        lambda symbol, **kw: (net_calls.append(symbol) or (_ for _ in ()).throw(RuntimeError('offline'))),
    )
    assert client.put('/api/system/auto-prep/sources/macro_calendar_local', json={'enabled': True}).status_code == 200
    t0 = datetime(2026, 11, 18, 22, 0, tzinfo=timezone.utc)
    r_loc = auto_prep.run_auto_prep_tick(owner, now_utc=t0, calendar_path=cal_file)
    assert net_calls == []  # Local calendar opt-in NEVER upgraded to network!
    ml = next(s for s in r_loc.status.sources if s.source_key == 'macro_calendar_local')
    assert ml.freshness_status == 'no_events'
    assert ml.maintained_at == '2026-11-18T08:00:00+08:00'

    # 2) Enable `macro_indicators_network` while offline + `sec_company_filings`:
    #    - offline macro indicators MUST fail (last_success_at=None, coverage_until=None!)
    #    - SEC enqueues 10 profiles -> status is `queued` (NOT `up_to_date`!)
    assert client.put('/api/system/auto-prep/sources/macro_indicators_network', json={'enabled': True}).status_code == 200
    assert client.put('/api/system/auto-prep/sources/sec_company_filings', json={'enabled': True}).status_code == 200
    r_net = auto_prep.run_auto_prep_tick(owner, now_utc=t0 + timedelta(minutes=1), calendar_path=cal_file)
    by_k = {s.source_key: s for s in r_net.status.sources}
    assert by_k['macro_indicators_network'].freshness_status == 'failed'
    assert by_k['macro_indicators_network'].last_success_at is None
    assert by_k['macro_indicators_network'].coverage_until is None
    assert by_k['sec_company_filings'].freshness_status == 'queued'
    assert by_k['sec_company_filings'].last_success_at is None
    assert by_k['sec_company_filings'].items_count == 10

    # 3) Rotate SEC after 20m -> all 12 profiles queued across 2 ticks; stop event aborts cleanly
    r_rot = auto_prep.run_auto_prep_tick(owner, now_utc=t0 + timedelta(minutes=20), calendar_path=cal_file)
    assert 'sec_company_filings' in r_rot.executed_sources
    with db.Session() as s:
        assert s.query(db.ResearchJob).filter_by(owner_id=owner, kind=research_jobs.KIND_SEC_FILINGS_REFRESH).count() == 12

    stop_ev = Event()
    stop_ev.set()
    r_stop = auto_prep.run_auto_prep_tick(owner, now_utc=t0 + timedelta(hours=8), stop=stop_ev, calendar_path=cal_file)
    assert r_stop.executed_sources == []


def test_08_5_us_early_close_dst_holiday_and_real_429_rate_limit(env_08_5, monkeypatch):
    """Covers final review:
    1) Post-Thanksgiving Friday 2026-11-27 early close (13:00 ET = 18:00 UTC):
       - 18:20 UTC -> closed -> returns 2026-11-27
       - 18:05 UTC (<15m buffer) -> returns 2026-11-25 (skipping Thanksgiving holiday 2026-11-26!)
    2) Thanksgiving holiday 2026-11-26 22:00 UTC -> returns 2026-11-25
    3) Summer DST 2026-07-15 (16:00 EDT = 20:00 UTC):
       - 20:20 UTC -> returns 2026-07-15
       - 19:50 UTC -> returns 2026-07-14
    4) Real HTTP 429 on `us_prices_benchmarks` -> `rate_limited`, `backoff_until` set, next tick skipped!
    """
    client, owner = env_08_5
    # 1) Early close & holiday
    assert auto_prep.latest_closed_us_trading_day(datetime(2026, 11, 27, 18, 20, tzinfo=timezone.utc)) == date(2026, 11, 27)
    assert auto_prep.latest_closed_us_trading_day(datetime(2026, 11, 27, 18, 5, tzinfo=timezone.utc)) == date(2026, 11, 25)
    assert auto_prep.latest_closed_us_trading_day(datetime(2026, 11, 26, 22, 0, tzinfo=timezone.utc)) == date(2026, 11, 25)
    # 2) Summer DST
    assert auto_prep.latest_closed_us_trading_day(datetime(2026, 7, 15, 20, 20, tzinfo=timezone.utc)) == date(2026, 7, 15)
    assert auto_prep.latest_closed_us_trading_day(datetime(2026, 7, 15, 19, 50, tzinfo=timezone.utc)) == date(2026, 7, 14)

    # 3) Real 429 rate-limit backoff assertion on `us_prices_benchmarks`
    assert client.put('/api/system/auto-prep/sources/us_prices_benchmarks', json={'enabled': True}).status_code == 200
    monkeypatch.setattr(
        pe,
        'fetch_yahoo_daily_bars',
        lambda symbol, **kw: (_ for _ in ()).throw(RuntimeError('HTTP 429 Too Many Requests')),
    )
    t_rl = datetime(2026, 11, 27, 18, 20, tzinfo=timezone.utc)
    r_rl = auto_prep.run_auto_prep_tick(owner, now_utc=t_rl)
    us_rl = next(s for s in r_rl.status.sources if s.source_key == 'us_prices_benchmarks')
    assert us_rl.freshness_status == 'rate_limited'
    assert us_rl.last_error_code == 'rate_limited'
    assert us_rl.backoff_until is not None
    # Immediate repeat tick inside backoff window MUST skip!
    r_skip = auto_prep.run_auto_prep_tick(owner, now_utc=t_rl + timedelta(minutes=2))
    assert 'us_prices_benchmarks' in r_skip.skipped_sources
