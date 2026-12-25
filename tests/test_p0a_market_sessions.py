"""Isolated P0-A regression tests for unified `market_sessions` module across:
- `market.py`, `pnl_calendar.py`, `portfolio_live.py`, `live_quote_engine.py`, `calendar_scheduler.py`, `position_events.py`
- Symbol/market identification (`=F`, `=X`, `^GDAXI`, `^KS11`, `BTC-USD`, `.SZ`, `BRK-B`)
- XSHG 2026-12-31 boundary, closed vs anomaly distinction, official local supplement,
  weekday degraded fallback (e.g. 2027-01-04 02:00 UTC) with settlement prohibition,
  no anomaly caching, and 90/30-day daily alerts + API/UI payloads
- HK CAS (+8..+10m incl. half-day), UK closing auction (+5m & evidenced extension),
  original timestamp preservation preferring auction close, polling coverage, anti-post-close pollution,
  and JP/US unchanged
- Fast quote URL encoding, 1m vs 5m distinction, and tick filtering
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_api import client, isolated_uploads
from app import (
    calendar_scheduler,
    fx as fx_mod,
    live_quote_engine as live_eng,
    market as market_mod,
    market_sessions,
    pnl_calendar,
    portfolio_live,
    position_events,
)
from app.db import Session
from app.pnl_calendar import BJ_TZ


@pytest.fixture(autouse=True)
def _clean_market_session_state():
    market_sessions.set_calendar_supplements_override(None)
    market_sessions.clear_session_caches()
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    yield
    market_sessions.set_calendar_supplements_override(None)
    market_sessions.clear_session_caches()
    portfolio_live._clear_shared_quote_cache()


def _seed_fx_days(days: list[date], cny: str = '7.00'):
    with Session.begin() as s:
        for d in days:
            ts = datetime(d.year, d.month, d.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
            fx_mod.save_historical_fx_day(s, d, {
                'date': d.isoformat(),
                'fx_as_of_date': d.isoformat(),
                'base': 'USD',
                'rates': {'USD': '1', 'USDT': '1', 'CNY': cny, 'HKD': '7.80', 'GBP': '0.79'},
                'source': 'TestFX',
                'as_of': ts.isoformat(),
                'fetched_at': ts.isoformat(),
                'is_estimated': False,
                'estimated_currencies': [],
            })


def test_unified_market_inference_futures_fx_indices_crypto_and_sz():
    # =F futures, =X FX, ^GDAXI / ^KS11 indices, BTC-USD crypto, .SZ vs .SS, BRK-B US equity
    cases = [
        ('GC=F', None, 'FUTURES'),
        ('CL=F', 'US', 'FUTURES'),
        ('ES=F', None, 'FUTURES'),
        ('EURUSD=X', None, 'FX'),
        ('USDCNY=X', 'US', 'FX'),
        ('^GDAXI', None, 'DE'),
        ('^KS11', None, 'KR'),
        ('BTC-USD', 'US', 'CRYPTO'),
        ('ETH-USD', None, 'CRYPTO'),
        ('SOL-USDT', None, 'CRYPTO'),
        ('159307.SZ', 'CN_SH', 'CN_SZ'),
        ('000001.SZ', None, 'CN_SZ'),
        ('510580.SS', None, 'CN_SH'),
        ('BRK-B', None, 'US'),
        ('AAPL', None, 'US'),
        ('0700.HK', None, 'HK'),
        ('7203.T', None, 'JP'),
        ('VOD.L', None, 'GB'),
    ]
    for sym, hint, expected in cases:
        assert market_sessions.infer_market(sym, hint) == expected, (sym, hint)
        assert pnl_calendar._infer_yahoo_market(sym, hint_market=hint) == expected
        assert portfolio_live._infer_yahoo_exchange_market(sym, hint) == expected

    # BTC-USD, GC=F, EURUSD=X MUST NOT be cropped to US 09:30-16:00 ET!
    # 2026-12-16 03:00 UTC (22:00 ET prev day - closed for US stocks, OPEN for crypto/FX/futures)
    t_0300_utc = datetime(2026, 12, 16, 3, 0, 0, tzinfo=timezone.utc)
    assert market_sessions.clamp_bar_end_utc(t_0300_utc, mkt='US', interval_sec=300) is None
    assert market_sessions.clamp_bar_end_utc(t_0300_utc, mkt='CRYPTO', interval_sec=300) is not None
    assert market_sessions.clamp_bar_end_utc(t_0300_utc, mkt='FUTURES', interval_sec=300) is not None
    assert market_sessions.clamp_bar_end_utc(t_0300_utc, mkt='FX', interval_sec=300) is not None

    # BTC-USD is 24/7 even on Sunday 12:00 UTC; FX/Futures are closed on Saturday 12:00 UTC
    t_sun = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    t_sat = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    assert market_sessions.clamp_bar_end_utc(t_sun, mkt='CRYPTO', interval_sec=0, is_tick=True) == t_sun
    assert market_sessions.clamp_bar_end_utc(t_sat, mkt='FX', interval_sec=0, is_tick=True) is None
    assert market_sessions.clamp_bar_end_utc(t_sat, mkt='FUTURES', interval_sec=0, is_tick=True) is None

    # ^GDAXI (DE: 08:00-16:30 UTC in winter) & ^KS11 (KR: 00:00-06:30 UTC) follow local exchange hours
    t_dax_open = datetime(2026, 12, 16, 9, 0, 0, tzinfo=timezone.utc)
    t_ks_open = datetime(2026, 12, 16, 2, 0, 0, tzinfo=timezone.utc)
    assert market_sessions.clamp_bar_end_utc(t_dax_open, mkt='DE', interval_sec=300) is not None
    assert market_sessions.clamp_bar_end_utc(t_ks_open, mkt='KR', interval_sec=300) is not None
    assert market_sessions.clamp_bar_end_utc(t_ks_open, mkt='DE', interval_sec=300) is None


def test_xshg_boundary_closed_vs_anomaly_degraded_2027_01_04_and_no_anomaly_cache(client, monkeypatch):
    # Explicitly test unsupplemented exchange_calendars boundary fallback behavior
    market_sessions.set_calendar_supplements_override({})
    cov = market_sessions.get_calendar_coverage_info('XSHG')
    assert cov['xcals_last'] == date(2026, 12, 31)
    assert cov['effective_end'] == date(2026, 12, 31)

    # 1. Weekend after 2026-12-31 (2027-01-02 Sat): closed (NOT anomaly, NOT open)
    t_sat = datetime(2027, 1, 2, 2, 0, 0, tzinfo=timezone.utc)
    cn_inst = SimpleNamespace(asset_type='etf', market='CN_SZ', provider_symbol='159307.SZ', error=None)
    sat_state = market_mod.market_state(cn_inst, t_sat)
    assert '周末休市' in sat_state and '交易中' not in sat_state
    assert market_sessions.get_session_info('CN_SZ', t_sat)['is_open'] is False
    assert market_sessions.get_session_info('CN_SZ', t_sat)['is_anomaly'] is False

    # 2. Non-CN out-of-bounds weekday (2028-01-03 Mon US): anomaly (distinct from closed!)
    t_us_oob = datetime(2028, 1, 3, 15, 0, 0, tzinfo=timezone.utc)
    us_inst = SimpleNamespace(asset_type='stock', market='US', provider_symbol='AAPL', error=None)
    assert market_mod.market_state(us_inst, t_us_oob) == '交易日历超出覆盖范围'
    assert market_sessions.get_session_info('US', t_us_oob)['is_anomaly'] is True

    # 3. CN weekday degraded fallback: 2027-01-04 02:00 UTC (= 10:00 BJ Mon)
    t_cn_oob = datetime(2027, 1, 4, 2, 0, 0, tzinfo=timezone.utc)
    sess_cn = market_sessions.get_session_info('CN_SZ', t_cn_oob)
    assert sess_cn['is_open'] is True
    assert sess_cn['calendar_out_of_bounds'] is True
    assert sess_cn['calendar_degraded'] is True
    assert sess_cn['settlement_allowed'] is False
    assert sess_cn['is_anomaly'] is False
    assert '降级' in market_mod.market_state(cn_inst, t_cn_oob)
    assert market_mod.next_poll(cn_inst, t_cn_oob) == t_cn_oob + timedelta(seconds=60)

    # Lunch on 2027-01-04 (04:00 UTC = 12:00 BJ) -> wakes at 13:00 BJ (05:00 UTC)
    t_cn_lunch = datetime(2027, 1, 4, 4, 0, 0, tzinfo=timezone.utc)
    assert market_mod.next_poll(cn_inst, t_cn_lunch) == datetime(2027, 1, 4, 5, 0, 0, tzinfo=timezone.utc)

    # Intraday fetch allows 2027-01-04 02:00 UTC bar while dropping 12:00 BJ lunch & 15:15 BJ post-close
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_cn_oob + timedelta(hours=6))
    monkeypatch.setattr(fx_mod, 'now', lambda: t_cn_oob + timedelta(hours=6))
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_cn_oob + timedelta(hours=6))
    ts_1000 = int(t_cn_oob.timestamp())
    ts_1200 = int(datetime(2027, 1, 4, 12, 0, 0, tzinfo=BJ_TZ).timestamp())
    ts_1515 = int(datetime(2027, 1, 4, 15, 15, 0, tzinfo=BJ_TZ).timestamp())
    monkeypatch.setattr(
        pnl_calendar,
        '_http_get_json',
        lambda url, timeout=10: {
            'chart': {
                'result': [{
                    'meta': {
                        'symbol': '159307.SZ',
                        'exchangeTimezoneName': 'Asia/Shanghai',
                        'chartPreviousClose': 1.00,
                        'regularMarketPrice': 1.05,
                        'regularMarketTime': ts_1000,
                    },
                    'timestamp': [ts_1000, ts_1200, ts_1515],
                    'indicators': {'quote': [{'close': [1.05, 9.99, 8.88]}]},
                }]
            }
        },
    )
    bars, _ = pnl_calendar.fetch_yahoo_intraday('159307.SZ', range_str='5d')
    assert len(bars) == 1 and bars[0][1] == Decimal('1.05')

    # 4. Degraded day forbids official settlement in BOTH pnl_calendar & portfolio_live, and never caches anomaly/degraded!
    d_prev = date(2027, 1, 3)
    d_degraded = date(2027, 1, 4)
    _seed_fx_days([d_prev, d_degraded], cny='7.00')
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '159307',
            'value': '1000', 'quantity': '1000', 'asset_type': 'etf',
            'market': 'CN_SZ', 'market_symbol': '159307.SZ',
            'as_of': '2027-01-03T15:00:00+08:00',
        }],
    }).status_code == 200

    # Simulate checking historical 2027-01-04 on 2027-01-05 (still degraded without supplement -> MUST NOT settle!)
    t_next_day = datetime(2027, 1, 5, 10, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_next_day)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_next_day)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_next_day)
    monkeypatch.setattr(
        pnl_calendar,
        'fetch_yahoo_intraday',
        lambda sym, range_str='10d': (
            [
                (datetime(2026, 12, 31, 15, 0, 0, tzinfo=BJ_TZ), Decimal('1.00')),
                (datetime(2027, 1, 4, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.05')),
            ],
            Decimal('1.00'),
        ),
    )
    with Session.begin() as s:
        res_cal = pnl_calendar.compute_and_store_day(
            s, owner='legacy', target_day=d_degraded,
            holding_view=pnl_calendar.build_holding_view(s, pnl_calendar._load_portfolio(s)),
            manual_history=pnl_calendar._manual_history(s),
            yahoo_cache={},
        )
        doc_cny = res_cal['CNY']
        assert doc_cny['calendar_degraded'] is True
        assert doc_cny['settlement_allowed'] is False
        assert doc_cny['status'] != 'final'
        assert doc_cny['status'] == 'provisional'
        assert pnl_calendar._should_skip_existing(doc_cny, d_degraded, date(2027, 1, 5), force=False) is False

        live_doc = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d_degraded, force_live=True, allow_network=True)
        live_view = portfolio_live._convert_stored_live_doc(live_doc, 'CNY')
        assert live_view['status'] == 'degraded'
        assert live_view['status'] != 'settled'
        assert live_view['data_quality']['calendar_degraded'] is True
        assert live_view['data_quality']['settlement_allowed'] is False

    # Degraded post-close MUST NOT skip fetch as "verified closed session"
    t_post_oob = datetime(2027, 1, 4, 16, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    with portfolio_live._QUOTE_CACHE_LOCK:
        portfolio_live._LAST_TRUSTED_QUOTES[('yahoo', '159307.SZ')] = (
            t_post_oob,
            datetime(2027, 1, 4, 15, 0, 0, tzinfo=BJ_TZ),
            ([(datetime(2027, 1, 4, 15, 0, 0, tzinfo=BJ_TZ), Decimal('1.05'))], Decimal('1.00')),
        )
    assert portfolio_live._has_verified_closed_session_quote('yahoo', '159307.SZ', 'CN_SZ', t_post_oob, d_degraded) == (False, None)

    # Anomalous empty/failing fetch MUST NOT pollute _QUOTE_CACHE or _LAST_TRUSTED_QUOTES
    portfolio_live._clear_shared_quote_cache()
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': ([], None))
    portfolio_live._get_cached_yahoo('159307.SZ', '5d', force_live=True)
    assert ('yahoo', '159307.SZ') not in portfolio_live._LAST_TRUSTED_QUOTES
    assert ('yahoo', '159307.SZ:5d') not in portfolio_live._QUOTE_CACHE


def test_official_local_supplement_and_90_30_day_daily_alerts_and_api(client, tmp_path, monkeypatch):
    # 1. 90-day / 30-day / expired alert tiers & daily deduplication (unsupplemented baseline)
    market_sessions.set_calendar_supplements_override({})
    t_90d = date(2026, 10, 5)   # 87 days before 2026-12-31
    t_30d = date(2026, 12, 20)  # 11 days before 2026-12-31
    t_exp = date(2027, 1, 4)    # 4 days after 2026-12-31

    a90 = market_sessions.get_calendar_coverage_alerts(t_90d)
    assert len(a90) == 1 and a90[0]['tier'] == 'maintenance' and a90[0]['severity'] == 'info'
    a30 = market_sessions.get_calendar_coverage_alerts(t_30d)
    assert len(a30) == 1 and a30[0]['tier'] == 'reminder' and a30[0]['severity'] == 'warning'
    aexp = market_sessions.get_calendar_coverage_alerts(t_exp)
    assert len(aexp) == 1 and aexp[0]['tier'] == 'expired' and aexp[0]['severity'] == 'critical' and aexp[0]['degraded'] is True

    # Daily alert emits at most once per Beijing day
    market_sessions.reset_daily_alert_state()
    assert len(market_sessions.emit_daily_calendar_alerts_if_needed(t_30d)) == 1
    assert market_sessions.emit_daily_calendar_alerts_if_needed(t_30d) == []
    assert len(market_sessions.emit_daily_calendar_alerts_if_needed(t_30d + timedelta(days=1))) == 1

    # API payloads expose calendar_alerts on 2026-12-20 without breaking non-degraded status
    monkeypatch.setattr(pnl_calendar, 'now', lambda: datetime(2026, 12, 20, 10, 0, tzinfo=BJ_TZ).astimezone(timezone.utc))
    monkeypatch.setattr(market_sessions, 'now', lambda: datetime(2026, 12, 20, 10, 0, tzinfo=BJ_TZ).astimezone(timezone.utc))
    qs = client.get('/api/quotes/status').json()
    assert qs['calendar_alerts'] and qs['calendar_alerts'][0]['tier'] == 'reminder'
    assert qs['calendar_degraded'] is False
    lp = client.get('/api/portfolio/live-pnl?allow_sample=false').json()
    assert lp['data_quality']['calendar_alerts'][0]['tier'] == 'reminder'
    cm = client.get('/api/calendar/month?month=2026-12&scope=portfolio').json()
    assert cm['calendar_alerts'][0]['tier'] == 'reminder'

    # 2. Official local supplement file via MARKET_CALENDAR_SUPPLEMENT_PATH extends XSHG through 2027-12-31
    market_sessions.set_calendar_supplements_override(None)
    supp_path = tmp_path / 'official_supplements.json'
    supp_path.write_text(json.dumps({
        'XSHG': {
            'source': '上交所官方休市安排测试',
            'official_url': 'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
            'coverage_end': '2027-12-31',
            'holidays': ['2027-01-01'],
            'extra_sessions': [],
        }
    }), encoding='utf-8')
    monkeypatch.setenv('MARKET_CALENDAR_SUPPLEMENT_PATH', str(supp_path))

    # 2027-01-01 is official holiday (closed, not degraded); 2027-01-04 is official trading day (settlement allowed!)
    assert position_events.is_market_trading_day('CN_SH', date(2027, 1, 1)) is False
    assert position_events.is_market_trading_day('CN_SZ', date(2027, 1, 4)) is True
    td_04 = market_sessions.is_trading_day_detailed('CN_SZ', date(2027, 1, 4))
    assert td_04['calendar_degraded'] is False
    assert td_04['settlement_allowed'] is True
    assert td_04['source'] == 'official_supplement'
    # Expiry alert clears once official supplement covers >90 days ahead
    assert market_sessions.get_calendar_coverage_alerts(t_30d) == []


def test_hk_cas_and_halfday_uk_auction_with_extension_and_jp_us_unchanged(monkeypatch):
    # 1. HK normal day (2026-12-18): continuous closes 16:00 HKT (08:00 UTC), CAS 16:00-16:10 HKT
    hk_cas_poll_t = datetime(2026, 12, 18, 16, 5, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    hk_sess_during = market_sessions.get_session_info('HK', hk_cas_poll_t)
    assert hk_sess_during['is_open'] is True
    assert hk_sess_during['in_closing_auction'] is True

    hk_post_t = datetime(2026, 12, 18, 16, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    hk_sess_after = market_sessions.get_session_info('HK', hk_post_t)
    assert hk_sess_after['is_open'] is False

    # Preserve original CAS timestamp (16:08:40 HKT) preferring it over 16:00:00,
    # and strictly drop 16:03:00 (non-CAS gap) and 16:15:00 post-close ticks!
    monkeypatch.setattr(pnl_calendar, 'now', lambda: hk_post_t)
    ts_1555 = int(datetime(2026, 12, 18, 15, 55, 0, tzinfo=BJ_TZ).timestamp())
    ts_1600 = int(datetime(2026, 12, 18, 16, 0, 0, tzinfo=BJ_TZ).timestamp())
    ts_1603 = int(datetime(2026, 12, 18, 16, 3, 0, tzinfo=BJ_TZ).timestamp())
    ts_1608_40 = int(datetime(2026, 12, 18, 16, 8, 40, tzinfo=BJ_TZ).timestamp())
    ts_1615 = int(datetime(2026, 12, 18, 16, 15, 0, tzinfo=BJ_TZ).timestamp())
    assert market_sessions.clamp_bar_end_utc(
        datetime(2026, 12, 18, 16, 3, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
        mkt='HK', interval_sec=0, is_tick=True,
    ) is None
    assert market_sessions.clamp_bar_end_utc(
        datetime(2026, 12, 24, 12, 3, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
        mkt='HK', interval_sec=0, is_tick=True,
    ) is None
    monkeypatch.setattr(
        pnl_calendar,
        '_http_get_json',
        lambda url, timeout=10: {
            'chart': {
                'result': [{
                    'meta': {
                        'symbol': '0700.HK',
                        'exchangeTimezoneName': 'Asia/Hong_Kong',
                        'chartPreviousClose': 400.0,
                        'regularMarketPrice': 405.0,
                        'regularMarketTime': ts_1608_40,
                    },
                    'timestamp': [ts_1555, ts_1600, ts_1603, ts_1615],
                    'indicators': {'quote': [{'close': [401.0, 402.0, 488.0, 499.0]}]},
                }]
            }
        },
    )
    hk_bars, _ = pnl_calendar.fetch_yahoo_intraday('0700.HK', range_str='5d')
    assert [dt.isoformat() for dt, _ in hk_bars] == [
        '2026-12-18T15:59:59.999999+08:00',
        '2026-12-18T16:00:00+08:00',
        '2026-12-18T16:08:40+08:00',
    ]
    assert hk_bars[-1][1] == Decimal('405.0')  # 488.0 (16:03) & 499.0 (16:15) dropped, CAS 405.0 wins!

    # Closed-session cache guard: MUST NOT skip before 16:10 HKT; accepts CAS after 16:10; rejects 16:15!
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 18, 16, 8, 40, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 16, 9, 0, tzinfo=BJ_TZ).astimezone(timezone.utc),
        hk_sess_after['session_end_utc'],
        hk_post_t,
        session_close_utc=hk_sess_after['session_close_utc'],
        has_closing_auction=True,
    ) is False
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 18, 16, 8, 40, tzinfo=BJ_TZ),
        hk_post_t,
        hk_sess_after['session_end_utc'],
        hk_post_t,
        session_close_utc=hk_sess_after['session_close_utc'],
        has_closing_auction=True,
    ) is True
    assert portfolio_live._is_completed_session_close_quote(
        datetime(2026, 12, 18, 16, 15, 0, tzinfo=BJ_TZ),
        hk_post_t,
        hk_sess_after['session_end_utc'],
        hk_post_t,
        session_close_utc=hk_sess_after['session_close_utc'],
        has_closing_auction=True,
    ) is False

    # 2. HK half-day (2026-12-24): continuous closes 12:00 HKT, CAS 12:00-12:10 HKT
    hk_hd_poll = datetime(2026, 12, 24, 12, 6, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    assert market_sessions.get_session_info('HK', hk_hd_poll)['is_open'] is True
    assert market_sessions.get_session_info('HK', hk_hd_poll)['in_closing_auction'] is True
    t_hd_cas = datetime(2026, 12, 24, 12, 8, 45, tzinfo=BJ_TZ).astimezone(timezone.utc)
    t_hd_post = datetime(2026, 12, 24, 12, 15, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    assert market_sessions.clamp_bar_end_utc(t_hd_cas, mkt='HK', interval_sec=0, is_tick=True) == t_hd_cas
    assert market_sessions.clamp_bar_end_utc(t_hd_post, mkt='HK', interval_sec=0, is_tick=True) is None

    # 3. UK (XLON, Europe/London) closing auction +5m (16:35) & evidenced extension;
    #    16:32 London post-close tick MUST be rejected (both with and without extension evidence)!
    lon_tz = market_sessions.ZoneInfo('Europe/London')
    t_lon_auc = datetime(2026, 12, 18, 16, 33, 0, tzinfo=lon_tz).astimezone(timezone.utc)
    assert market_sessions.get_session_info('GB', t_lon_auc)['is_open'] is True
    assert market_sessions.get_session_info('GB', t_lon_auc)['in_closing_auction'] is True

    t_lon_32 = datetime(2026, 12, 18, 16, 32, 0, tzinfo=lon_tz).astimezone(timezone.utc)
    t_lon_35 = datetime(2026, 12, 18, 16, 35, 20, tzinfo=lon_tz).astimezone(timezone.utc)
    t_lon_38 = datetime(2026, 12, 18, 16, 38, 0, tzinfo=lon_tz).astimezone(timezone.utc)
    t_lon_50 = datetime(2026, 12, 18, 16, 50, 0, tzinfo=lon_tz).astimezone(timezone.utc)
    assert market_sessions.clamp_bar_end_utc(t_lon_32, mkt='GB', interval_sec=0, is_tick=True) is None
    assert market_sessions.clamp_bar_end_utc(t_lon_35, mkt='GB', interval_sec=0, is_tick=True) == t_lon_35
    # Without evidence, 16:38 London is rejected!
    assert market_sessions.clamp_bar_end_utc(t_lon_38, mkt='GB', interval_sec=0, is_tick=True) is None
    # With upstream evidence (currentTradingPeriod.regular.end = 16:40), 16:38 is accepted while 16:32 and 16:50 stay rejected!
    ext_end = market_sessions.extract_auction_extension_evidence(
        {'currentTradingPeriod': {'regular': {'end': int(datetime(2026, 12, 18, 16, 40, 0, tzinfo=lon_tz).timestamp())}}},
        'GB',
        t_lon_38,
    )
    assert ext_end is not None
    assert market_sessions.clamp_bar_end_utc(t_lon_32, mkt='GB', interval_sec=0, is_tick=True, auction_extension_until_utc=ext_end) is None
    assert market_sessions.clamp_bar_end_utc(t_lon_38, mkt='GB', interval_sec=0, is_tick=True, auction_extension_until_utc=ext_end) == t_lon_38
    assert market_sessions.clamp_bar_end_utc(t_lon_50, mkt='GB', interval_sec=0, is_tick=True, auction_extension_until_utc=ext_end) is None

    # Multi-day bars in pnl_calendar.fetch_yahoo_intraday: 2026-12-18 ext_until MUST NOT extend historical 2026-12-17!
    t_lon_after_18 = datetime(2026, 12, 18, 16, 45, 0, tzinfo=lon_tz).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_lon_after_18)
    d17_1635 = int(datetime(2026, 12, 17, 16, 35, 0, tzinfo=lon_tz).timestamp())
    d17_1638_ah = int(datetime(2026, 12, 17, 16, 38, 0, tzinfo=lon_tz).timestamp())
    d18_1635 = int(datetime(2026, 12, 18, 16, 35, 0, tzinfo=lon_tz).timestamp())
    d18_1638_ext = int(datetime(2026, 12, 18, 16, 38, 0, tzinfo=lon_tz).timestamp())
    d18_1640 = int(datetime(2026, 12, 18, 16, 40, 0, tzinfo=lon_tz).timestamp())
    monkeypatch.setattr(
        pnl_calendar,
        '_http_get_json',
        lambda url, timeout=10: {
            'chart': {
                'result': [{
                    'meta': {
                        'symbol': 'VOD.L',
                        'exchangeTimezoneName': 'Europe/London',
                        'chartPreviousClose': 70.0,
                        'currentTradingPeriod': {'regular': {'end': d18_1640}},
                        'regularMarketPrice': 72.5,
                        'regularMarketTime': d18_1638_ext,
                    },
                    'timestamp': [d17_1635, d17_1638_ah, d18_1635],
                    'indicators': {'quote': [{'close': [71.0, 99.0, 72.0]}]},
                }]
            }
        },
    )
    gb_bars, _ = pnl_calendar.fetch_yahoo_intraday('VOD.L', range_str='5d')
    gb_utcs = [dt.astimezone(timezone.utc) for dt, _ in gb_bars]
    assert datetime.fromtimestamp(d17_1638_ah, timezone.utc) not in gb_utcs  # Historical 12-17 16:38 NOT extended!
    assert datetime.fromtimestamp(d17_1635, timezone.utc) in gb_utcs
    assert datetime.fromtimestamp(d18_1638_ext, timezone.utc) in gb_utcs     # Today 12-18 16:38 extended!

    # 4. JP & US unchanged (no auction extension beyond exact close)
    jp_tz = market_sessions.ZoneInfo('Asia/Tokyo')
    t_jp_35 = datetime(2026, 12, 18, 15, 35, 0, tzinfo=jp_tz).astimezone(timezone.utc)
    assert market_sessions.get_session_info('JP', t_jp_35)['is_open'] is False
    assert market_sessions.clamp_bar_end_utc(t_jp_35, mkt='JP', interval_sec=0, is_tick=True) is None

    ny_tz = market_sessions.ZoneInfo('America/New_York')
    t_us_1605 = datetime(2026, 12, 18, 16, 5, 0, tzinfo=ny_tz).astimezone(timezone.utc)
    assert market_sessions.get_session_info('US', t_us_1605)['is_open'] is False
    assert market_sessions.clamp_bar_end_utc(t_us_1605, mkt='US', interval_sec=0, is_tick=True) is None


def test_fast_yahoo_spot_url_encoding_1m_vs_5m_and_tick_filtering(monkeypatch):
    requested_urls: list[str] = []
    t_now_utc = datetime(2026, 12, 18, 10, 10, 0, tzinfo=timezone.utc)
    t_bar_1005 = int(datetime(2026, 12, 18, 10, 5, 0, tzinfo=timezone.utc).timestamp())

    class _Resp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body

        def json(self):
            return self._body

    class _Client:
        def get(self, url: str, timeout: float = 3.5):
            requested_urls.append(url)
            if '%5EGDAXI' in url:
                return _Resp(200, {
                    'chart': {
                        'result': [{
                            'meta': {'symbol': '^GDAXI', 'exchangeTimezoneName': 'Europe/Berlin'},
                            'timestamp': [t_bar_1005],
                            'indicators': {'quote': [{'close': [20100.5]}]},
                        }]
                    }
                })
            if 'GC%3DF' in url:
                return _Resp(200, {
                    'chart': {
                        'result': [{
                            'meta': {
                                'symbol': 'GC=F',
                                'regularMarketPrice': 2650.2,
                                'regularMarketTime': t_bar_1005,
                            },
                            'timestamp': [t_bar_1005],
                            'indicators': {'quote': [{'close': [2650.2]}]},
                        }]
                    }
                })
            if 'EURUSD%3DX' in url:
                return _Resp(200, {
                    'chart': {
                        'result': [{
                            'meta': {
                                'symbol': 'EURUSD=X',
                                'regularMarketPrice': 1.085,
                                'regularMarketTime': int(datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc).timestamp()),  # Saturday FX -> filtered!
                            },
                            'timestamp': [t_bar_1005],
                            'indicators': {'quote': [{'close': [1.084]}]},
                        }]
                    }
                })
            # AAPL with polluted after-hours regularMarketTime (16:20 ET on 12-17) and no valid today bars
            ny_tz = market_sessions.ZoneInfo('America/New_York')
            ah_rmt = int(datetime(2026, 12, 17, 16, 20, 0, tzinfo=ny_tz).timestamp())
            return _Resp(200, {
                'chart': {
                    'result': [{
                        'meta': {
                            'symbol': 'AAPL',
                            'exchangeTimezoneName': 'America/New_York',
                            'regularMarketPrice': 250.0,
                            'regularMarketTime': ah_rmt,
                        },
                        'timestamp': [ah_rmt],
                        'indicators': {'quote': [{'close': [250.0]}]},
                    }]
                }
            })

    monkeypatch.setattr(pnl_calendar, '_get_http_client', lambda: _Client())

    # 1. URL encoding & 1m vs 5m bar end distinction for ^GDAXI
    hit_1m = live_eng.fetch_fast_yahoo_spot('^GDAXI', interval='1m', now_utc=t_now_utc)
    hit_5m = live_eng.fetch_fast_yahoo_spot('^GDAXI', interval='5m', now_utc=t_now_utc)
    assert any('%5EGDAXI' in u and 'interval=1m' in u for u in requested_urls)
    assert any('%5EGDAXI' in u and 'interval=5m' in u for u in requested_urls)
    assert hit_1m is not None and hit_5m is not None
    assert hit_1m[0] != hit_5m[0]
    assert hit_1m[0] == datetime(2026, 12, 18, 10, 5, 59, 999999, tzinfo=timezone.utc).astimezone(BJ_TZ)
    assert hit_5m[0] == datetime(2026, 12, 18, 10, 9, 59, 999999, tzinfo=timezone.utc).astimezone(BJ_TZ)

    # 2. GC=F URL encoded (%3D) and NOT cropped by US stock 09:30-16:00 ET
    hit_fut = live_eng.fetch_fast_yahoo_spot('GC=F', interval='1m', now_utc=t_now_utc)
    assert any('GC%3DF' in u for u in requested_urls)
    assert hit_fut is not None and hit_fut[1] == Decimal('2650.2')

    # 3. EURUSD=X Saturday regularMarketTime rejected, falls back cleanly to valid weekday bar
    hit_fx = live_eng.fetch_fast_yahoo_spot('EURUSD=X', interval='1m', now_utc=t_now_utc)
    assert any('EURUSD%3DX' in u for u in requested_urls)
    assert hit_fx is not None and hit_fx[1] == Decimal('1.084')

    # 4. AAPL after-hours pollution (16:20 ET) completely filtered -> returns None
    assert live_eng.fetch_fast_yahoo_spot('AAPL', interval='1m', now_utc=t_now_utc) is None


def test_poller_covers_auctions_and_degraded_cn_and_scheduler_daily_alert(client, monkeypatch):
    # Explicitly test unsupplemented degraded CN polling & daily alert deduplication
    market_sessions.set_calendar_supplements_override({})
    # 1. Poller thread covers HK CAS (16:05 HKT), HK half-day CAS (12:05 HKT), UK auction (16:33 London),
    #    and degraded CN weekday (2027-01-04 02:00 UTC), while skipping post-close (16:12 HKT / 16:38 London without evidence)
    assert market_sessions.get_session_info('HK', datetime(2026, 12, 18, 16, 5, tzinfo=BJ_TZ).astimezone(timezone.utc))['is_open'] is True
    assert market_sessions.get_session_info('HK', datetime(2026, 12, 24, 12, 5, tzinfo=BJ_TZ).astimezone(timezone.utc))['is_open'] is True
    assert market_sessions.get_session_info('HK', datetime(2026, 12, 18, 16, 12, tzinfo=BJ_TZ).astimezone(timezone.utc))['is_open'] is False

    lon_tz = market_sessions.ZoneInfo('Europe/London')
    assert market_sessions.get_session_info('GB', datetime(2026, 12, 18, 16, 33, tzinfo=lon_tz).astimezone(timezone.utc))['is_open'] is True
    assert market_sessions.get_session_info('GB', datetime(2026, 12, 18, 16, 38, tzinfo=lon_tz).astimezone(timezone.utc))['is_open'] is False
    # Record UK auction extension evidence (e.g. from PME) -> poller stays open at 16:38 London
    market_sessions.record_auction_extension_evidence(
        'VOD.L',
        date(2026, 12, 18),
        datetime(2026, 12, 18, 16, 40, tzinfo=lon_tz).astimezone(timezone.utc),
    )
    assert market_sessions.get_session_info('GB', datetime(2026, 12, 18, 16, 38, tzinfo=lon_tz).astimezone(timezone.utc), symbol='VOD.L')['is_open'] is True
    assert market_sessions.get_session_info('GB', datetime(2026, 12, 18, 16, 42, tzinfo=lon_tz).astimezone(timezone.utc), symbol='VOD.L')['is_open'] is False

    # Run one real cycle of `_run_yahoo_poller_thread` at 2027-01-04 02:00 UTC (degraded CN open, US closed)
    t_cn_oob = datetime(2027, 1, 4, 2, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_cn_oob)
    live_eng.LIVE_QUOTE_HUB.clear()
    live_eng.LIVE_QUOTE_HUB.set_watched_symbols(
        'legacy',
        okx_insts=set(),
        yahoo_syms={'159307.SZ', 'AAPL', 'BTC-USD'},
        yahoo_markets={'159307.SZ': 'CN_SZ', 'AAPL': 'US', 'BTC-USD': 'CRYPTO'},
    )
    polled_syms: list[str] = []

    def _fake_fast(sym: str, *, interval: str = '1m', market_hint: str | None = None, timeout_sec: float = 3.5, now_utc=None):
        polled_syms.append(sym)
        return t_cn_oob.astimezone(BJ_TZ), Decimal('1.05') if sym == '159307.SZ' else Decimal('90000')

    monkeypatch.setattr(live_eng, 'fetch_fast_yahoo_spot', _fake_fast)

    class _OnceStop:
        def __init__(self):
            self.n = 0

        def is_set(self):
            return self.n > 0

        def wait(self, _delay):
            self.n += 1

    live_eng._run_yahoo_poller_thread(_OnceStop())
    assert set(polled_syms) == {'159307.SZ', 'BTC-USD'}
    assert 'AAPL' not in polled_syms
    assert live_eng.LIVE_QUOTE_HUB.get_yahoo_tick('159307.SZ') is not None
    assert live_eng.LIVE_QUOTE_HUB.get_yahoo_tick('BTC-USD') is not None

    # 2. Active market windows cover HK CAS (+10m) and CN degraded weekday
    hk_wins = portfolio_live._active_market_windows_for_day(date(2026, 12, 18), {'HK'})
    assert len(hk_wins) == 2
    assert hk_wins[-1][1] == int(datetime(2026, 12, 18, 16, 10, tzinfo=BJ_TZ).timestamp())
    cn_oob_wins = portfolio_live._active_market_windows_for_day(date(2027, 1, 4), {'CN'})
    assert len(cn_oob_wins) == 2

    # 3. calendar_scheduler triggers daily calendar alert once per day
    market_sessions.reset_daily_alert_state()
    emitted_days: list[str] = []
    orig_emit = market_sessions.emit_daily_calendar_alerts_if_needed

    def _spy_emit(d=None):
        res = orig_emit(d)
        if res:
            emitted_days.append(res[0]['tier'])
        return res

    monkeypatch.setattr(market_sessions, 'emit_daily_calendar_alerts_if_needed', _spy_emit)

    class _LoopStop:
        idx = 0

        def is_set(self):
            return self.idx >= 2

        def wait(self, _d):
            self.idx += 1

    calendar_scheduler.run_loop(
        _LoopStop(),
        refresh=lambda: None,
        clock=lambda: datetime(2026, 12, 20, 10, 0, tzinfo=BJ_TZ),
        live_sample=lambda: None,
    )
    assert emitted_days == ['reminder']  # Deduplicated to once per Beijing day!


def test_calendar_init_exception_no_500_forbids_settlement_and_retries(client, monkeypatch):
    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    _seed_fx_days([d17, d18], cny='7.00')
    assert client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None, 'currency': 'CNY', 'symbol': '510580',
            'value': '1000', 'quantity': '1000', 'asset_type': 'etf',
            'market': 'CN_SH', 'market_symbol': '510580.SS',
            'as_of': '2026-12-17T15:00:00+08:00',
        }],
    }).status_code == 200

    t_now = datetime(2026, 12, 19, 10, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_now)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_now)
    monkeypatch.setattr(market_sessions, 'now', lambda: t_now)

    real_get_xcals = market_sessions.get_xcals_calendar
    fail_state = {'fail': True}

    def _flaky_xcals(cal_code: str):
        if fail_state['fail']:
            raise RuntimeError('Simulated exchange_calendars init failure')
        return real_get_xcals(cal_code)

    monkeypatch.setattr(market_sessions, 'get_xcals_calendar', _flaky_xcals)

    # 1. Coverage info & alerts mark error/degraded without throwing
    cov = market_sessions.get_calendar_coverage_info('XSHG')
    assert cov['calendar_error'] is True
    alerts = market_sessions.get_calendar_coverage_alerts(d18)
    assert alerts and alerts[0]['tier'] == 'calendar_error' and alerts[0]['settlement_allowed'] is False
    td = market_sessions.is_trading_day_detailed('CN_SH', d18)
    assert td['is_anomaly'] is True and td['settlement_allowed'] is False

    # 2. HTTP endpoints MUST NOT 500 during calendar initialization failure
    r_qs = client.get('/api/quotes/status')
    assert r_qs.status_code == 200
    assert r_qs.json()['calendar_degraded'] is True
    assert r_qs.json()['calendar_alerts'][0]['tier'] == 'calendar_error'

    r_lp = client.get('/api/portfolio/live-pnl?allow_sample=false')
    assert r_lp.status_code == 200
    assert r_lp.json()['data_quality']['calendar_degraded'] is True
    assert r_lp.json()['data_quality']['settlement_allowed'] is False

    r_cm = client.get('/api/calendar/month?month=2026-12&scope=portfolio')
    assert r_cm.status_code == 200
    assert r_cm.json()['calendar_degraded'] is True

    # 3. Calendar & Live persistence forbid official settlement while calendar is failing
    monkeypatch.setattr(
        pnl_calendar,
        'fetch_yahoo_intraday',
        lambda sym, range_str='10d': (
            [
                (datetime(2026, 12, 17, 15, 0, 0, tzinfo=BJ_TZ), Decimal('1.00')),
                (datetime(2026, 12, 18, 15, 0, 0, tzinfo=BJ_TZ), Decimal('1.05')),
            ],
            Decimal('1.00'),
        ),
    )
    with Session.begin() as s:
        res_cal = pnl_calendar.compute_and_store_day(
            s, owner='legacy', target_day=d18,
            holding_view=pnl_calendar.build_holding_view(s, pnl_calendar._load_portfolio(s)),
            manual_history=pnl_calendar._manual_history(s),
            yahoo_cache={},
        )
        assert res_cal['CNY']['calendar_degraded'] is True
        assert res_cal['CNY']['settlement_allowed'] is False
        assert res_cal['CNY']['status'] != 'final'

        live_doc = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)
        live_view = portfolio_live._convert_stored_live_doc(live_doc, 'CNY')
        assert live_view['status'] == 'degraded'
        assert live_view['data_quality']['settlement_allowed'] is False

    # 4. Failure was NOT cached -> once transient error clears, retrying succeeds & allows settlement!
    fail_state['fail'] = False
    cov_ok = market_sessions.get_calendar_coverage_info('XSHG')
    assert cov_ok['calendar_error'] is False
    assert cov_ok['xcals_last'] == date(2026, 12, 31)
    assert client.get('/api/quotes/status').json()['calendar_degraded'] is False
    with Session.begin() as s:
        res_retry = pnl_calendar.compute_and_store_day(
            s, owner='legacy', target_day=d18,
            holding_view=pnl_calendar.build_holding_view(s, pnl_calendar._load_portfolio(s)),
            manual_history=pnl_calendar._manual_history(s),
            yahoo_cache={},
        )
        assert res_retry['CNY']['calendar_degraded'] is False
        assert res_retry['CNY']['settlement_allowed'] is True
        assert res_retry['CNY']['status'] == 'final'


def test_calendar_supplements_put_api_audit_and_system_status_multimarket(client, tmp_path, monkeypatch):
    supp_file = tmp_path / 'calendar_supplements.json'
    supp_file.write_text(json.dumps({'_schema': {'description': 'test'}}), encoding='utf-8')
    monkeypatch.setenv('MARKET_CALENDAR_SUPPLEMENT_PATH', str(supp_file))
    market_sessions._SUPPLEMENT_FILE_CACHE = None
    market_sessions._LAST_VALID_SUPPLEMENTS.clear()

    # 1. Rejects placeholder / invalid supplement payload with 422 without modifying disk
    r_bad = client.put('/api/portfolio/calendar-supplements', json={
        'supplements': {
            'XSHG': {
                'source': 'TBD',
                'official_url': 'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
                'coverage_end': '2027-12-31',
                'holidays': ['2027-01-01'],
                'extra_sessions': [],
                'half_days': {},
            }
        }
    })
    assert r_bad.status_code == 422
    assert 'XSHG' not in json.loads(supp_file.read_text(encoding='utf-8'))

    # 2. Accepts verified official supplement, creates .bak backup, hot-reloads, and writes audit_log
    r_ok = client.put('/api/portfolio/calendar-supplements', json={
        'supplements': {
            'XSHG': {
                'source': '关于上海证券交易所2027年部分节假日休市安排的通知（上交所 2026-12-23 发布）',
                'official_url': 'https://www.sse.com.cn/disclosure/dealinstruc/closed/',
                'coverage_start': '2027-01-01',
                'coverage_end': '2027-12-31',
                'holidays': ['2027-01-01', '2027-02-05'],
                'extra_sessions': [],
                'half_days': {},
            }
        }
    })
    assert r_ok.status_code == 200
    body_ok = r_ok.json()
    assert body_ok['ok'] is True
    assert (tmp_path / 'calendar_supplements.json.bak').exists()
    persisted = json.loads(supp_file.read_text(encoding='utf-8'))
    assert '_schema' in persisted and persisted['XSHG']['coverage_end'] == '2027-12-31'

    # 3. System status surfaces multi-market calendar details & Chinese audit label
    st = client.get('/api/system/status').json()
    cal_details = {d['market']: d for d in st['calendar']['details']}
    assert set(cal_details.keys()) == {'CN_SH', 'US', 'HK', 'JP', 'GB', 'MY'}
    assert cal_details['CN_SH']['coverage_end'] == '2027-12-31'
    assert cal_details['CN_SH']['has_official_supplement'] is True
    assert cal_details['US']['has_official_supplement'] is False
    assert any(a['action'] == 'calendar_supplement' and a['action_label'] == '更新官方补充日历' for a in st['audit'])


