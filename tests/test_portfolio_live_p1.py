"""Isolated regression tests for Portfolio Live PnL Chart P1 (Sections 4, 5, 6 of 组合实时收益图方案_v1.md).

Covers:
1. Near-30-day CN ETF-feeder estimation error review:
   - Strict closing quote rules: rejects 14:40/14:45/14:50 feed drops and unfinished 14:55 candles;
     accepts only post-close (>=15:00 BJ) completed closing quotes for `live_estimate`.
   - Prioritizes unadjusted official daily closes (`daily_unadjusted`) for `backtest_close`, skips
     daily-vs-intraday close conflicts (>0.5%), and never overwrites `live_estimate`.
   - Raw vs ex-dividend-adjusted comparison in percentage points (pp / 百分点), pure bond exclusion,
     missing-data non-padding, dedupe by (fund_code, date), fixed 0.95 (no auto-tuning).
   - Non-blocking GET endpoints (0 network) & non-blocking sampling even if daily close fetch stalls.
2. Fund detail quote_time vs sampled_at, active-session delay-freeze vs lunch/closed/holiday/weekend,
   and curve gap detection (true active-session gaps marked with breakpoints vs trusted backfill vs
   closed/lunch/normal cadence without false breaks).
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import time
from uuid import uuid4

from test_api import client, isolated_uploads
from app import feeder_error_review as fer, fx as fx_mod, pnl_calendar, portfolio_live
from app.db import Session, Setting
from app.pnl_calendar import BJ_TZ


def _seed_fx_days(days: list[date], cny: str = '7.00'):
    with Session.begin() as s:
        for d in days:
            ts = datetime(d.year, d.month, d.day, 12, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
            fx_mod.save_historical_fx_day(s, d, {
                'date': d.isoformat(),
                'fx_as_of_date': d.isoformat(),
                'base': 'USD',
                'rates': {'USD': '1', 'USDT': '1', 'CNY': cny},
                'source': 'TestFX',
                'as_of': ts.isoformat(),
                'fetched_at': ts.isoformat(),
                'is_estimated': False,
                'estimated_currencies': [],
            })


def _add_cn_fund(client, symbol: str, quantity: str, value: str, as_of: str):
    r = client.post('/api/manual-holdings/batch', json={
        'request_id': str(uuid4()),
        'items': [{
            'account_id': None,
            'currency': 'CNY',
            'symbol': symbol,
            'value': value,
            'quantity': quantity,
            'asset_type': 'fund',
            'market': 'FUND_CN',
            'market_symbol': symbol,
            'as_of': as_of,
        }],
    })
    assert r.status_code == 200, r.text


def test_p1_closing_quote_strictness_1445_drop_1455_unfinished_and_daily_conflict(client, monkeypatch):
    """Verify review-hardened closing quote rules:
    - 14:45 feed drop (sampled at 15:05) is NEVER treated as close (neither live_estimate nor backtest_close).
    - 14:55 unfinished candle (14:57 bar OR 14:55:00 bar observed at 14:57 before 15:00) is NEVER treated as close.
    - Completed 14:55/14:59:59 close observed at 15:05 IS accepted as live_estimate & paired on NAV arrival.
    - Official unadjusted daily close takes priority over intraday bar for backtest_close.
    - Daily vs intraday close conflict (>0.5%) skips that day instead of polluting error metrics.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()

    d16 = date(2026, 12, 16)
    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)

    # 1. Direct unit checks on is_verifiable_close_bar
    assert fer.is_verifiable_close_bar(
        datetime(2026, 12, 17, 14, 45, 0, tzinfo=BJ_TZ), d17, datetime(2026, 12, 17, 15, 5, 0, tzinfo=BJ_TZ)
    ) is False
    assert fer.is_verifiable_close_bar(
        datetime(2026, 12, 17, 14, 50, 0, tzinfo=BJ_TZ), d17, datetime(2026, 12, 17, 15, 5, 0, tzinfo=BJ_TZ)
    ) is False
    # 14:55 candle still running at 14:57 -> NOT completed!
    assert fer.is_verifiable_close_bar(
        datetime(2026, 12, 17, 14, 55, 0, tzinfo=BJ_TZ), d17, datetime(2026, 12, 17, 14, 57, 0, tzinfo=BJ_TZ)
    ) is False
    assert fer.is_verifiable_close_bar(
        datetime(2026, 12, 17, 14, 57, 0, tzinfo=BJ_TZ), d17, datetime(2026, 12, 17, 15, 5, 0, tzinfo=BJ_TZ)
    ) is False
    # Completed 14:55 candle observed after 15:00 -> VALID!
    assert fer.is_verifiable_close_bar(
        datetime(2026, 12, 17, 14, 55, 0, tzinfo=BJ_TZ), d17, datetime(2026, 12, 17, 15, 1, 0, tzinfo=BJ_TZ)
    ) is True
    assert fer.is_verifiable_close_bar(
        datetime(2026, 12, 17, 14, 59, 59, 999999, tzinfo=BJ_TZ), d17, datetime(2026, 12, 17, 15, 0, 1, tzinfo=BJ_TZ)
    ) is True

    owner = 'legacy'
    fund_details = [{
        'asset_key': 'fund:FUND_CN:CNY:021550',
        'fund_code': '021550',
        'symbol': '021550',
        'proxy_symbol': '159307.SZ',
        'proxy_ratio': '0.95',
    }]

    # 2. 14:45 feed drop sampled at 15:05 -> rejected from pending_close_estimates AND backtest_close
    t_after_close = datetime(2026, 12, 17, 15, 5, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_after_close)
    pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (
        t_after_close,
        {'dividends': {d17: {'amount': Decimal('0.0117'), 'source': 'yahoo'}}, 'splits': {}},
    )
    with Session.begin() as s:
        store = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d17, fund_details=fund_details,
            close_estimate_metas=[{
                'fund_code': '021550', 'symbol': '021550', 'date': '2026-12-17',
                'prev_nav_date': '2026-12-16', 'proxy_symbol': '159307.SZ', 'ratio': '0.95',
                'est_adj_ret_pct': '-0.72', 'est_raw_ret_pct': '-1.75',
                'ex_div_amount': '0.0117', 'ex_div_source': 'yahoo',
                'proxy_close': '1.068', 'proxy_prev_close': '1.088',
                'proxy_last_time': datetime(2026, 12, 17, 14, 45, 0, tzinfo=BJ_TZ).isoformat(),
                'chained_days': 0,
            }],
            fund_cache={'021550': [(d16, Decimal('1.0686')), (d17, Decimal('1.0607'))]},
            yahoo_cache={'159307.SZ': ([
                (datetime(2026, 12, 16, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.088')),
                (datetime(2026, 12, 17, 14, 45, 0, tzinfo=BJ_TZ), Decimal('1.068')),
            ], Decimal('1.088'))},
        )
        assert store['pending_close_estimates'].get('021550', {}) == {}
        assert store['samples'].get('021550', {}) == {}

    # 3. 14:55 unfinished bar sampled at 14:57 -> rejected!
    t_1457 = datetime(2026, 12, 17, 14, 57, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_1457)
    with Session.begin() as s:
        store = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d17, fund_details=fund_details,
            close_estimate_metas=[{
                'fund_code': '021550', 'symbol': '021550', 'date': '2026-12-17',
                'prev_nav_date': '2026-12-16', 'proxy_symbol': '159307.SZ', 'ratio': '0.95',
                'est_adj_ret_pct': '-0.70', 'est_raw_ret_pct': '-1.70',
                'ex_div_amount': '0.0117', 'ex_div_source': 'yahoo',
                'proxy_close': '1.068', 'proxy_prev_close': '1.088',
                'proxy_last_time': datetime(2026, 12, 17, 14, 55, 0, tzinfo=BJ_TZ).isoformat(),
                'chained_days': 0,
            }],
            fund_cache={'021550': [(d16, Decimal('1.0686'))]},
            yahoo_cache={'159307.SZ': ([
                (datetime(2026, 12, 16, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.088')),
                (datetime(2026, 12, 17, 14, 57, 0, tzinfo=BJ_TZ), Decimal('1.068')),
            ], Decimal('1.088'))},
        )
        assert store['pending_close_estimates'].get('021550', {}) == {}
        assert store['samples'].get('021550', {}) == {}

    # 4. Completed close bar observed at 15:05 -> captured as pending, paired as live_estimate when NAV arrives!
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_after_close)
    with Session.begin() as s:
        store = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d17, fund_details=fund_details,
            close_estimate_metas=[{
                'fund_code': '021550', 'symbol': '021550', 'date': '2026-12-17',
                'prev_nav_date': '2026-12-16', 'proxy_symbol': '159307.SZ', 'ratio': '0.95',
                'est_adj_ret_pct': '-0.7247', 'est_raw_ret_pct': '-1.7463',
                'ex_div_amount': '0.0117', 'ex_div_source': 'yahoo',
                'proxy_close': '1.068', 'proxy_prev_close': '1.088',
                'proxy_last_time': datetime(2026, 12, 17, 14, 59, 59, 999999, tzinfo=BJ_TZ).isoformat(),
                'chained_days': 0,
            }],
            fund_cache={'021550': [(d16, Decimal('1.0686'))]},
            yahoo_cache={},
        )
        assert '2026-12-17' in store['pending_close_estimates']['021550']
        assert store['samples'].get('021550', {}) == {}

    # Evening official NAV arrives -> pairs into `live_estimate` and NEVER gets overwritten by backtest!
    t_evening = datetime(2026, 12, 17, 21, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_evening)
    with Session.begin() as s:
        store = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d17, fund_details=fund_details,
            close_estimate_metas=[],
            fund_cache={'021550': [(d16, Decimal('1.0686')), (d17, Decimal('1.0607'))]},
            yahoo_cache={},
            daily_closes_by_symbol={'159307.SZ': {d16: Decimal('1.088'), d17: Decimal('1.068')}},
        )
        s17 = store['samples']['021550']['2026-12-17']
        assert s17['sample_source'] == 'live_estimate'
        assert s17['price_basis'] == 'live_close_quote'
        assert '2026-12-17' not in store['pending_close_estimates'].get('021550', {})

    # 5. Daily vs intraday close conflict (>0.5% divergence) on 2026-12-18 -> skipped & recorded in skipped_conflicts!
    t_18 = datetime(2026, 12, 18, 21, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_18)
    with Session.begin() as s:
        store = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d18, fund_details=fund_details,
            close_estimate_metas=[],
            fund_cache={'021550': [(d16, Decimal('1.0686')), (d17, Decimal('1.0607')), (d18, Decimal('1.0570'))]},
            yahoo_cache={'159307.SZ': ([
                (datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.068')),
                # Intraday says 1.095 while official daily unadjusted says 1.064 (~2.9% conflict!)
                (datetime(2026, 12, 18, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.095')),
            ], Decimal('1.068'))},
            daily_closes_by_symbol={'159307.SZ': {d16: Decimal('1.088'), d17: Decimal('1.068'), d18: Decimal('1.064')}},
        )
        assert '2026-12-18' not in store['samples']['021550']
        assert '2026-12-18' in store['skipped_conflicts']['021550']
        # Live estimate on 12-17 stays intact and is NOT overwritten!
        assert store['samples']['021550']['2026-12-17']['sample_source'] == 'live_estimate'

        review = fer.build_feeder_error_review(store, fund_details, as_of_day=d18, window_days=30)
        item = review['items'][0]
        assert item['sample_count'] == 1
        assert item['live_sample_count'] == 1
        assert item['backtest_sample_count'] == 0
        assert item['skipped_conflict_count'] == 1

    # 6. When daily unadjusted close agrees with intraday bar, daily_unadjusted takes strict priority!
    with Session.begin() as s:
        store = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d18, fund_details=fund_details,
            close_estimate_metas=[],
            fund_cache={'021550': [(d16, Decimal('1.0686')), (d17, Decimal('1.0607')), (d18, Decimal('1.0570'))]},
            yahoo_cache={'159307.SZ': ([
                (datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.068')),
                (datetime(2026, 12, 18, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.0641')),
            ], Decimal('1.068'))},
            daily_closes_by_symbol={'159307.SZ': {d16: Decimal('1.088'), d17: Decimal('1.068'), d18: Decimal('1.064')}},
        )
        s18 = store['samples']['021550']['2026-12-18']
        assert s18['sample_source'] == 'backtest_close'
        assert s18['price_basis'] == 'daily_unadjusted'
        assert s18['proxy_close'] == '1.064'
        assert '2026-12-18' not in store['skipped_conflicts'].get('021550', {})


def test_p1_intraday_backtest_purged_with_next_day_baseline_when_daily_conflicts(client, monkeypatch):
    """Counterexample regression test:
    A fund is first backtested purely from intraday completed bars (both 12-17 and 12-18 saved,
    where 12-18 uses 12-17's intraday close as its previous-day baseline).
    Later, official unadjusted daily closes arrive and reveal a severe conflict (>0.5%) on 12-17.
    BOTH 12-17 AND 12-18 (whose baseline was 12-17) MUST be purged from `samples` instead of
    leaving stale biased backtest samples behind — even if yahoo_cache no longer has 12-17 intraday bars!
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()

    d15 = date(2026, 12, 15)
    d16 = date(2026, 12, 16)
    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    t_now = datetime(2026, 12, 18, 21, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_now)
    pnl_calendar._YAHOO_EVENTS_CACHE['510580.SS'] = (t_now, {'dividends': {}, 'splits': {}})

    owner = 'legacy'
    fund_details = [{
        'asset_key': 'fund:FUND_CN:CNY:007028',
        'fund_code': '007028',
        'symbol': '007028',
        'proxy_symbol': '510580.SS',
        'proxy_ratio': '0.95',
    }]
    navs = [
        (d15, Decimal('1.5000')),
        (d16, Decimal('1.5150')),  # +1.00%
        (d17, Decimal('1.5000')),  # -0.99%
        (d18, Decimal('1.5075')),  # +0.50%
    ]

    # Step 1: Initial intraday-only backtest (no official daily closes yet).
    # Intraday bar on 12-17 is severely corrupted (1.590 vs real 1.500), poisoning BOTH 12-17 and 12-18!
    with Session.begin() as s:
        store1 = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d18, fund_details=fund_details,
            close_estimate_metas=[],
            fund_cache={'007028': navs},
            yahoo_cache={'510580.SS': ([
                (datetime(2026, 12, 15, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.500')),
                (datetime(2026, 12, 16, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.516')),
                (datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.590')),  # bad intraday close!
                (datetime(2026, 12, 18, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.508')),
            ], Decimal('1.500'))},
        )
        assert set(store1['samples']['007028'].keys()) == {'2026-12-16', '2026-12-17', '2026-12-18'}
        assert store1['samples']['007028']['2026-12-17']['price_basis'] == 'intraday_completed_close'
        assert store1['samples']['007028']['2026-12-18']['price_basis'] == 'intraday_completed_close'
        assert store1['samples']['007028']['2026-12-18']['prev_nav_date'] == '2026-12-17'

    # Step 2: Official unadjusted daily closes arrive later (even with empty yahoo_cache!),
    # revealing 12-17 daily=1.500 vs previously stored intraday=1.590 (~6% conflict!).
    with Session.begin() as s:
        store2 = fer.accumulate_feeder_review_samples(
            s, owner, target_day=d18, fund_details=fund_details,
            close_estimate_metas=[],
            fund_cache={'007028': navs},
            yahoo_cache={},
            daily_closes_by_symbol={'510580.SS': {
                d15: Decimal('1.500'),
                d16: Decimal('1.516'),
                d17: Decimal('1.500'),  # conflicts severely with stored intraday 1.590!
                d18: Decimal('1.508'),
            }},
        )
        # 12-16 stays clean and upgrades to daily_unadjusted; BOTH 12-17 AND 12-18 MUST be purged!
        assert set(store2['samples']['007028'].keys()) == {'2026-12-16'}
        assert store2['samples']['007028']['2026-12-16']['price_basis'] == 'daily_unadjusted'
        assert '2026-12-17' in store2['skipped_conflicts']['007028']
        assert '2026-12-18' in store2['skipped_conflicts']['007028']

        review = fer.build_feeder_error_review(store2, fund_details, as_of_day=d18, window_days=30)
        item = review['items'][0]
        assert item['sample_count'] == 1
        assert item['skipped_conflict_count'] == 2
        assert Decimal(item['mean_abs_error_pp']) < Decimal('0.10')  # poisoned ~5pp errors are completely gone!


def test_p1_30d_feeder_error_review_exdiv_comparison_pure_bond_and_nonblocking(client, monkeypatch):
    """Verify full Section 4 30-day review:
    - Exact raw vs ex-div comparison for 021550 (Dec 15-18 + Dec 17 159307.SZ div 0.0117), unit pp.
    - Pure bond 007169 excluded (`no_proxy`), missing days never padded, dedupe guaranteed, fixed 0.95.
    - GET /api/portfolio/live-pnl and GET /api/portfolio/feeder-error-review make ZERO network calls.
    - Slow/hanging fetch_yahoo_daily_closes does NOT block sample_and_persist_live_day.
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()

    d14 = date(2026, 12, 14)
    d15 = date(2026, 12, 15)
    d16 = date(2026, 12, 16)
    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    _seed_fx_days([d14, d15, d16, d17, d18], cny='7.00')

    # Add both feeder fund 021550 and pure bond 007169
    _add_cn_fund(client, '021550', '500', '530.35', '2026-12-17T15:00:00+08:00')
    _add_cn_fund(client, '007169', '1000', '1120.00', '2026-12-17T15:00:00+08:00')

    fixed_now = datetime(2026, 12, 18, 21, 10, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: fixed_now)
    monkeypatch.setattr(fx_mod, 'now', lambda: fixed_now)

    # Pre-warm 2mo unadjusted daily closes & ex-div events for 159307.SZ (including missing d11 NAV day test)
    pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (
        fixed_now,
        {'dividends': {d17: {'amount': Decimal('0.0117'), 'source': 'yahoo'}}, 'splits': {}},
    )
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE['159307.SZ'] = (
        fixed_now,
        {
            d14: Decimal('1.094'),
            d15: Decimal('1.084'),
            d16: Decimal('1.088'),
            d17: Decimal('1.068'),
            d18: Decimal('1.064'),
        },
    )

    nav_hist_021550 = [
        (d14, Decimal('1.0742')),
        (d15, Decimal('1.0649')),  # official -0.8658%, ETF -0.9141% * 0.95 = -0.8684%
        (d16, Decimal('1.0686')),  # official +0.3475%, ETF +0.3690% * 0.95 = +0.3506%
        (d17, Decimal('1.0607')),  # official -0.7393%, raw est -1.7463% (err -1.007pp), adj est -0.7247% (err +0.015pp)
        (d18, Decimal('1.0570')),  # official -0.3488%, ETF -0.3745% * 0.95 = -0.3558%
    ]
    nav_hist_007169 = [
        (d16, Decimal('1.1200')),
        (d17, Decimal('1.1205')),
        (d18, Decimal('1.1210')),
    ]

    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: nav_hist_021550 if code == '021550' else nav_hist_007169,
    )
    monkeypatch.setattr(
        pnl_calendar, 'fetch_yahoo_intraday',
        lambda sym, range_str='10d': ([
            (datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.068')),
            (datetime(2026, 12, 18, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.064')),
        ], Decimal('1.068')),
    )

    # Refresh twice to verify strict (fund_code, date) dedupe
    r1 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY')
    assert r1.status_code == 200, r1.text
    r2 = client.post('/api/portfolio/live-pnl/refresh?display_currency=CNY')
    assert r2.status_code == 200, r2.text

    # Now forbid ALL network calls and verify GET endpoints are 100% pure DB reads!
    def _boom(*args, **kwargs):
        raise AssertionError('GET endpoint MUST NOT trigger network calls!')

    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', _boom)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', _boom)
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_daily_closes', _boom)

    live_res = client.get('/api/portfolio/live-pnl?display_currency=CNY&allow_sample=false')
    assert live_res.status_code == 200
    review = live_res.json()['feeder_error_review']
    assert review is not None
    assert review['window_days'] == 30
    assert review['unit'] == 'pp'
    assert review['auto_tuned'] is False

    by_code = {it['fund_code']: it for it in review['items']}
    assert set(by_code.keys()) == {'021550', '007169'}

    # Pure bond 007169 is NEVER padded as a sample
    bond = by_code['007169']
    assert bond['eligible'] is False
    assert bond['status'] == 'no_proxy'
    assert bond['sample_count'] == 0
    assert bond['auto_tuned'] is False

    # 021550 exact 4-day deduped review with dramatic Dec 17 raw vs ex-div comparison
    f50 = by_code['021550']
    assert f50['eligible'] is True
    assert f50['status'] == 'ready'
    assert f50['proxy_symbol'] == '159307.SZ'
    assert f50['model_ratio'] == '0.95'
    assert f50['auto_tuned'] is False
    assert f50['sample_count'] == 4  # deduped across 2 refreshes!
    assert f50['backtest_sample_count'] == 4
    assert f50['live_sample_count'] == 0
    assert f50['source_mode'] == 'backtest_only'
    assert f50['ex_div_sample_count'] == 1
    # Raw max error is ~1.007 pp on 2026-12-17; ex-div adjusted MAE is tiny (< 0.02 pp)!
    assert f50['raw_max_abs_error_date'] == '2026-12-17'
    assert Decimal(f50['raw_max_abs_error_pp']) > Decimal('0.95')
    assert Decimal(f50['mean_abs_error_pp']) < Decimal('0.03')
    assert Decimal(f50['raw_mean_abs_error_pp']) > Decimal('0.20')
    assert Decimal(f50['ex_div_mae_delta_pp']) > Decimal('0.20')

    # Standalone read-only endpoint returns identical review with 0 network calls
    rev_ep = client.get('/api/portfolio/feeder-error-review?window_days=30')
    assert rev_ep.status_code == 200
    assert rev_ep.json()['items'][0]['sample_count'] in {0, 4}
    ep_by_code = {it['fund_code']: it for it in rev_ep.json()['items']}
    assert ep_by_code['021550']['mean_abs_error_pp'] == f50['mean_abs_error_pp']
    assert ep_by_code['007169']['status'] == 'no_proxy'

    # Non-blocking verification: even if daily close fetch hangs/sleeps, sample_and_persist_live_day returns immediately!
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()
    monkeypatch.setattr(
        pnl_calendar, 'fetch_eastmoney_fund_nav_history',
        lambda code: nav_hist_021550 if code == '021550' else nav_hist_007169,
    )
    monkeypatch.setattr(
        pnl_calendar, 'fetch_yahoo_intraday',
        lambda sym, range_str='10d': ([
            (datetime(2026, 12, 18, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.064')),
        ], Decimal('1.068')),
    )

    def _slow_daily(*args, **kwargs):
        time.sleep(2.0)
        return {}

    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_daily_closes', _slow_daily)
    t0 = time.monotonic()
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f'sample_and_persist_live_day blocked on daily closes ({elapsed:.2f}s)'


def test_p1_quote_time_vs_sampled_at_delay_freeze_vs_closed_markets(client, monkeypatch):
    """Verify fund detail timing & state separation:
    1. Active CN session with >5m stale quote -> `delayed_frozen`, `delay_frozen=True`, quote_time != sampled_at.
    2. Right after lunch break (13:02 BJ) with 11:30 quote -> lunch-excluded lag = 2m -> `live`, NOT frozen!
    3. Lunch break (12:15), post-close (15:20), weekend (2026-12-19), and CN public holiday (2026-10-01) -> `closed`!
    """
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()

    d17 = date(2026, 12, 17)
    d18 = date(2026, 12, 18)
    d19 = date(2026, 12, 19)  # Saturday
    _seed_fx_days([d17, d18, d19], cny='7.00')
    _add_cn_fund(client, '021550', '500', '530.35', '2026-12-17T15:00:00+08:00')

    # Helper to run a live refresh at a chosen Beijing timestamp with a given last ETF bar timestamp
    def _sample_at(sample_dt_bj: datetime, bar_dt_bj: datetime | None, day_override: date | None = None):
        portfolio_live._clear_shared_quote_cache()
        now_utc = sample_dt_bj.astimezone(timezone.utc)
        monkeypatch.setattr(pnl_calendar, 'now', lambda: now_utc)
        monkeypatch.setattr(fx_mod, 'now', lambda: now_utc)
        monkeypatch.setattr(portfolio_live, 'now', lambda: now_utc)
        pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (now_utc, {'dividends': {}, 'splits': {}})
        monkeypatch.setattr(
            pnl_calendar, 'fetch_eastmoney_fund_nav_history',
            lambda code: [(d17, Decimal('1.0607'))],
        )
        bars = [(datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.068'))]
        if bar_dt_bj is not None:
            bars.append((bar_dt_bj, Decimal('1.072')))
        monkeypatch.setattr(
            pnl_calendar, 'fetch_yahoo_intraday',
            lambda sym, range_str='10d': (bars, Decimal('1.068')),
        )
        with Session.begin() as s:
            doc = portfolio_live.sample_and_persist_live_day(
                s, 'legacy', target_day=day_override or sample_dt_bj.date(),
                force_live=True, allow_network=True, reset_opening_baseline=True,
            )
            return portfolio_live._convert_stored_live_doc(doc, 'CNY')

    # Case 1: Active session 10:15 BJ with 10:02 quote (13 min lag > 5m) -> delayed_frozen!
    res_frozen = _sample_at(
        datetime(2026, 12, 18, 10, 15, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 10, 2, 0, tzinfo=BJ_TZ),
    )
    fd1 = res_frozen['fund_details'][0]
    assert fd1['quote_state'] == 'delayed_frozen'
    assert fd1['delay_frozen'] is True
    assert fd1['quote_lag_sec'] == 780
    assert fd1['quote_time'] != fd1['sampled_at']
    assert '延迟' in fd1['quote_state_label'] and '冻结' in fd1['quote_state_label']

    # Case 2: Right after lunch 13:02 BJ with 11:30 bar -> lunch-excluded lag = 120s -> live (NOT frozen!)
    res_post_lunch = _sample_at(
        datetime(2026, 12, 18, 13, 2, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 11, 30, 0, tzinfo=BJ_TZ),
    )
    fd2 = res_post_lunch['fund_details'][0]
    assert fd2['quote_state'] == 'live'
    assert fd2['delay_frozen'] is False
    assert fd2['quote_lag_sec'] == 120

    # Case 3: Lunch break 12:15 BJ -> closed (NOT delayed_frozen!)
    res_lunch = _sample_at(
        datetime(2026, 12, 18, 12, 15, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 11, 30, 0, tzinfo=BJ_TZ),
    )
    fd3 = res_lunch['fund_details'][0]
    assert fd3['quote_state'] == 'closed'
    assert fd3['delay_frozen'] is False
    assert '午间休市' in fd3['quote_state_label']

    # Case 4: Post-close 15:20 BJ -> closed (NOT delayed_frozen!)
    res_post_close = _sample_at(
        datetime(2026, 12, 18, 15, 20, 0, tzinfo=BJ_TZ),
        datetime(2026, 12, 18, 14, 59, 59, tzinfo=BJ_TZ),
    )
    fd4 = res_post_close['fund_details'][0]
    assert fd4['quote_state'] == 'closed'
    assert fd4['delay_frozen'] is False
    assert '收盘' in fd4['quote_state_label']

    # Case 5: Weekend (Saturday 2026-12-19 10:30 BJ) -> closed!
    res_wknd = _sample_at(
        datetime(2026, 12, 19, 10, 30, 0, tzinfo=BJ_TZ),
        None,
        day_override=d19,
    )
    fd5 = res_wknd['fund_details'][0]
    assert fd5['quote_state'] == 'closed'
    assert fd5['delay_frozen'] is False
    assert '休市' in fd5['quote_state_label']

    # Case 6: Direct check on CN public holiday (National Day 2026-10-01 10:30 BJ) -> closed!
    st_hol = portfolio_live._classify_cn_fund_quote_state(
        valuation_tier='carry_nav',
        target_day=date(2026, 10, 1),
        now_bj=datetime(2026, 10, 1, 10, 30, 0, tzinfo=BJ_TZ),
        is_today=True,
        proxy_symbol='159307.SZ',
        quote_dt_bj=None,
    )
    assert st_hol['quote_state'] == 'closed'
    assert st_hol['delay_frozen'] is False
    assert '休市' in st_hol['quote_state_label']


def test_p1_curve_gap_breakpoints_vs_trusted_backfill_and_closed_sessions(client, monkeypatch):
    """Verify curve gap annotation:
    1. Active CN session 45-min unbacked blackout (10:00 -> 10:45) -> gap_before=True & 1 gap_segment.
    2. Active CN session 45-min offline WITH 5m bars backfilled -> gap_before=False, backfilled_count>=7.
    3. Normal 5m cadence, pre-open (00:00->09:35), lunch (11:30->13:05), evening NAV (14:55->20:30),
       weekend, and pure-bond-only portfolio -> ZERO false gap breakpoints!
    """
    d18 = date(2026, 12, 18)  # Friday (CN trading day)
    d19 = date(2026, 12, 19)  # Saturday (weekend)

    def _mk_pts(times_hm: list[tuple[int, int]], day_d: date = d18, backfilled: bool = False):
        pts = []
        for idx, (hh, mm) in enumerate(times_hm, start=1):
            ts = int(datetime(day_d.year, day_d.month, day_d.day, hh, mm, 0, tzinfo=BJ_TZ).timestamp())
            pts.append({'seq': idx, 'ts': ts, 't': f'{hh:02d}:{mm:02d}', 'backfilled': backfilled and idx > 1})
        return pts

    # 1. Unbacked 45m active-session blackout (10:00 -> 10:45) -> TRUE gap breakpoint!
    pts_gap = _mk_pts([(0, 0), (9, 35), (9, 40), (9, 50), (10, 0), (10, 45), (10, 50)])
    segs_gap = portfolio_live._annotate_curve_gaps(pts_gap, d18, {'CN'})
    assert len(segs_gap) == 1
    assert segs_gap[0]['from_t'] == '10:00'
    assert segs_gap[0]['to_t'] == '10:45'
    assert segs_gap[0]['active_sec'] == 45 * 60
    assert pts_gap[5]['gap_before'] is True
    assert all(pts_gap[i]['gap_before'] is False for i in [0, 1, 2, 3, 4, 6])

    # 2. Pre-open (00:00->09:35), lunch (11:30->13:05), evening NAV (14:55->20:30) -> ZERO false gaps!
    pts_normal = _mk_pts([
        (0, 0), (9, 35), (9, 40), (9, 45), (11, 25), (11, 30),
        (13, 5), (13, 10), (14, 50), (14, 55), (20, 30),
    ])
    # Wait: 09:45 -> 11:25 WOULD be a real gap; let's test realistic continuous morning + lunch + afternoon!
    pts_clean = _mk_pts(
        [(0, 0)]
        + [(9, m) for m in range(35, 60, 5)]
        + [(10, m) for m in range(0, 60, 5)]
        + [(11, m) for m in range(0, 35, 5)]
        + [(13, m) for m in range(5, 60, 5)]
        + [(14, m) for m in range(0, 60, 5)]
        + [(20, 30)]
    )
    segs_clean = portfolio_live._annotate_curve_gaps(pts_clean, d18, {'CN'})
    assert segs_clean == []
    assert all(p['gap_before'] is False for p in pts_clean)

    # 3. Weekend closed & pure-bond-only portfolio (active_markets=empty) -> ZERO false gaps!
    pts_wknd = _mk_pts([(0, 0), (10, 0), (14, 0), (20, 0)], day_d=d19)
    assert portfolio_live._annotate_curve_gaps(pts_wknd, d19, {'CN'}) == []
    assert portfolio_live._annotate_curve_gaps(pts_gap, d18, set()) == []

    # 4. End-to-end persistence check: 45-min offline WITH 5m bars recovered -> backfilled_count >= 7, gap_segments == []
    portfolio_live._clear_shared_quote_cache()
    pnl_calendar._YAHOO_EVENTS_CACHE.clear()
    pnl_calendar._YAHOO_DAILY_CLOSE_CACHE.clear()
    d17 = date(2026, 12, 17)
    _seed_fx_days([d17, d18], cny='7.00')
    _add_cn_fund(client, '021550', '500', '530.35', '2026-12-17T15:00:00+08:00')

    t_1000 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_1000)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_1000)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_1000)
    pnl_calendar._YAHOO_EVENTS_CACHE['159307.SZ'] = (t_1000, {'dividends': {}, 'splits': {}})
    monkeypatch.setattr(pnl_calendar, 'fetch_eastmoney_fund_nav_history', lambda code: [(d17, Decimal('1.0607'))])
    bars_1000 = [
        (datetime(2026, 12, 17, 14, 59, 59, tzinfo=BJ_TZ), Decimal('1.068')),
        (datetime(2026, 12, 18, 9, 35, 0, tzinfo=BJ_TZ), Decimal('1.069')),
        (datetime(2026, 12, 18, 9, 45, 0, tzinfo=BJ_TZ), Decimal('1.070')),
        (datetime(2026, 12, 18, 9, 55, 0, tzinfo=BJ_TZ), Decimal('1.071')),
        (datetime(2026, 12, 18, 10, 0, 0, tzinfo=BJ_TZ), Decimal('1.072')),
    ]
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': (bars_1000, Decimal('1.068')))
    with Session.begin() as s:
        portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)

    # Backend comes back at 10:45 WITH 5m bars from 10:05..10:45 -> trusted backfill, zero breakpoints!
    t_1045 = datetime(2026, 12, 18, 10, 45, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_1045)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_1045)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_1045)
    bars_1045 = list(bars_1000) + [
        (datetime(2026, 12, 18, 10, m, 0, tzinfo=BJ_TZ), Decimal('1.072') + Decimal('0.001') * (m // 10))
        for m in range(5, 50, 5)
    ]
    portfolio_live._clear_shared_quote_cache()
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': (bars_1045, Decimal('1.068')))
    with Session.begin() as s:
        doc_bf = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)
        view_bf = portfolio_live._convert_stored_live_doc(doc_bf, 'CNY')
    assert view_bf['data_quality']['gap_segments'] == []
    assert view_bf['data_quality']['backfilled_count'] >= 7
    assert any(p['backfilled'] for p in view_bf['points'])
    assert all(p['gap_before'] is False for p in view_bf['points'])

    # Now backend goes offline again from 10:45 -> 11:25 with NO bars recovered in 10:50..11:20.
    # P3-A: If upstream ONLY returns stale 10:45 cache, backend MUST NOT fabricate a fake 11:25 point!
    t_1125 = datetime(2026, 12, 18, 11, 25, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
    monkeypatch.setattr(pnl_calendar, 'now', lambda: t_1125)
    monkeypatch.setattr(fx_mod, 'now', lambda: t_1125)
    monkeypatch.setattr(portfolio_live, 'now', lambda: t_1125)
    portfolio_live._clear_shared_quote_cache()
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': (bars_1045, Decimal('1.068')))
    with Session.begin() as s:
        doc_stale = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)
        view_stale = portfolio_live._convert_stored_live_doc(doc_stale, 'CNY')
    assert view_stale['points'][-1]['ts'] == int(t_1045.timestamp())
    assert view_stale['data_quality']['gap_segments'] == []
    assert any('未生成虚假行情点' in w for w in view_stale['data_quality']['stale_warnings'])

    # Now upstream resumes with a FRESH quote at 11:25 (still missing 10:50..11:20) -> genuine 40m gap breakpoint!
    bars_1125_gap = list(bars_1045) + [
        (datetime(2026, 12, 18, 11, 25, 0, tzinfo=BJ_TZ), Decimal('1.080')),
    ]
    portfolio_live._clear_shared_quote_cache()
    monkeypatch.setattr(pnl_calendar, 'fetch_yahoo_intraday', lambda sym, range_str='10d': (bars_1125_gap, Decimal('1.068')))
    with Session.begin() as s:
        doc_gap = portfolio_live.sample_and_persist_live_day(s, 'legacy', target_day=d18, force_live=True, allow_network=True)
        view_gap = portfolio_live._convert_stored_live_doc(doc_gap, 'CNY')
    assert len(view_gap['data_quality']['gap_segments']) == 1
    assert view_gap['points'][-1]['gap_before'] is True
    assert view_gap['points'][-1]['gap_active_sec'] >= 35 * 60
