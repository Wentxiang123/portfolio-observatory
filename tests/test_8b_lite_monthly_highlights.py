"""8B-Lite isolated regression tests: monthly highlights, 4-tier selection, ReviewTradeFact fidelity,
DCA dedup & in-transit exclusion, snapshot reuse/mismatch guard, and 5-status +7/+30 replay.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import db, main, market_sessions, pnl_calendar  # noqa: E402
from app.analytics import behavior as behavior_mod  # noqa: E402
from app.ingestion.models import (  # noqa: E402
    ImportCommitGroup,
    ImportCommitItem,
    ImportParseVersion,
    ImportSource,
    ImportSourceRow,
)
from app.position_events import save_dca_execs, save_position_actions  # noqa: E402


@pytest.fixture
def env_8b(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    return client, owner


def _add_bar(
    s,
    *,
    market: str,
    symbol: str,
    currency: str,
    day: date,
    close_price: str,
    price_basis: str = 'unadjusted_close',
) -> None:
    s.add(db.HistoricalPriceBar(
        market=market,
        symbol=symbol,
        currency=currency,
        trading_date=day,
        business_date_bj=day,
        close_price=Decimal(close_price),
        price_basis=price_basis,
        source='synth_test',
        version=1,
        is_official=1,
        is_estimated=0,
        available_at=datetime(day.year, day.month, day.day, 23, 0, tzinfo=timezone.utc),
    ))


def test_8b_highlights_four_tier_selection_fidelity_dca_dedup_and_isolation(env_8b, monkeypatch):
    """Covers:
    - Unreliable/missing attribution still returns highlights (max 8 + total_trades > 8)
    - Tier 1 focus_group_id > focus_batch_id (mutually exclusive), Tier 3 notional, Tier 4 recent
    - ImportSourceRow fee_missing=True -> fee=None (never 0) + '缺少手续费' badge, time_precision preserved
    - Legacy Event without ImportSourceRow -> time_precision='unknown'
    - record_only trade included with source_kind='record_only' & '仅记录' badge
    - dca_execs deduped by action_id; skipped/reverted/baseline/in_transit excluded from executed replay
    - Cross-owner isolation (other owner sees 0 trades & 404 on snapshot_id)
    """
    client, owner = env_8b
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 12, 20))
    acct_id = str(uuid4())
    bat_focus_id = str(uuid4())
    bat_other_id = str(uuid4())
    src_id = str(uuid4())
    pv_id = str(uuid4())
    grp_id = str(uuid4())

    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='8B USD', platform='ibkr', currency='USD'))
        s.add(db.Batch(
            id=bat_focus_id, owner_id=owner, account_id=acct_id,
            filename='focus.csv', sha256='a' * 64, storage_key='focus.csv',
            status='committed', version=2, payload={},
        ))
        s.add(db.Batch(
            id=bat_other_id, owner_id=owner, account_id=acct_id,
            filename='other.csv', sha256='b' * 64, storage_key='other.csv',
            status='committed', version=2, payload={},
        ))
        s.add(ImportSource(
            id=src_id, owner_id=owner, filename='focus.csv',
            sha256='a' * 64, storage_key='focus.csv', status='committed',
        ))
        s.flush()
        s.add(ImportParseVersion(
            id=pv_id, owner_id=owner, source_id=src_id, version_no=1,
        ))
        s.flush()
        s.add(ImportCommitGroup(
            id=grp_id, owner_id=owner, source_id=src_id, parse_version_id=pv_id,
            account_id=acct_id, batch_id=bat_focus_id, write_mode='ledger',
            status='committed', idempotency_key='8b-grp-1',
        ))
        s.flush()

        # Focused trade with fee_missing=True and explicit datetime precision via ImportSourceRow
        ev_focus_id = str(uuid4())
        sr_focus_id = str(uuid4())
        occ_focus = datetime(2026, 11, 5, 14, 30, tzinfo=timezone.utc)
        s.add(ImportSourceRow(
            id=sr_focus_id, owner_id=owner, source_id=src_id, parse_version_id=pv_id,
            row_index=1, fee_missing=True, fee_source='missing',
            has_explicit_tz=True, time_precision='datetime', occurred_at_utc=occ_focus,
        ))
        s.add(db.Event(
            id=ev_focus_id, owner_id=owner, account_id=acct_id, batch_id=bat_focus_id,
            source_id='focus_buy_1', occurred_at=occ_focus,
            kind='BUY', symbol='AAPL', currency='USD', quantity=Decimal('10'), price=Decimal('150'),
            fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))
        s.add(ImportCommitItem(
            id=str(uuid4()), owner_id=owner, commit_group_id=grp_id,
            source_row_id=sr_focus_id, target_kind='event', target_id=ev_focus_id,
        ))

        # 8 more legacy Events (no ImportSourceRow -> time_precision='unknown') so total_trades > 8
        for i in range(1, 9):
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_other_id,
                source_id=f'leg_buy_{i}',
                occurred_at=datetime(2026, 11, 6 + i, 15, 0, tzinfo=timezone.utc),
                kind='BUY', symbol=f'SYM{i}', currency='USD',
                quantity=Decimal(str(i * 10)), price=Decimal('100'),
                fee=Decimal('1'), fee_currency='USD', active=1, evidence={},
            ))
        # Reverted Event & Baseline Event -> MUST be excluded!
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_other_id,
            source_id='rev_buy', occurred_at=datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc),
            kind='BUY', symbol='REVS', currency='USD', quantity=Decimal('999'), price=Decimal('100'),
            fee=Decimal('1'), fee_currency='USD', active=0, evidence={},
        ))
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_other_id,
            source_id='base_ev', occurred_at=datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc),
            kind='BASELINE', symbol='BASE', currency='USD', quantity=Decimal('999'), price=Decimal('100'),
            fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))

        # Position actions: 1 record_only, 1 DCA-linked, 1 in_transit (excluded!), 1 reverted (excluded!)
        dca_shared_aid = 'pa_dca_shared_1'
        save_position_actions(s, owner, [
            {
                'id': 'pa_ro_1', 'currency': 'USD', 'symbol': 'NVDA', 'market': 'US',
                'action_type': 'buy_external', 'occurred_at': '2026-11-18T14:30:00Z',
                'quantity': '100', 'price': '200', 'fee': None, 'record_only': True,
            },
            {
                'id': dca_shared_aid, 'currency': 'USD', 'symbol': 'QQQ', 'market': 'US',
                'action_type': 'buy_external', 'occurred_at': '2026-11-17T14:30:00Z',
                'quantity': '5', 'price': '400', 'fee': '0', 'dca_plan_id': 'plan1',
            },
            {
                'id': 'pa_transit_1', 'currency': 'USD', 'symbol': 'TSLA', 'market': 'US',
                'action_type': 'buy_external', 'occurred_at': '2026-11-19T14:30:00Z',
                'quantity': '10', 'price': '300', 'fee': '1', 'settlement_status': 'in_transit',
            },
            {
                'id': 'pa_reverted_1', 'currency': 'USD', 'symbol': 'META', 'market': 'US',
                'action_type': 'buy_external', 'occurred_at': '2026-11-19T14:30:00Z',
                'quantity': '10', 'price': '500', 'fee': '1', 'reverted': True,
            },
        ])
        # DCA execs: 1 duplicate matching `dca_shared_aid`, 1 standalone confirmed, 1 skipped (excluded), 1 in_transit (excluded)
        save_dca_execs(s, owner, [
            {
                'id': 'de_dup_1', 'action_id': dca_shared_aid, 'currency': 'USD', 'symbol': 'QQQ',
                'market': 'US', 'status': 'confirmed', 'confirmed_at': '2026-11-17T14:30:00Z',
                'confirmed_quantity': '5', 'confirmed_price': '400', 'fee': '0',
            },
            {
                'id': 'de_solo_1', 'action_id': '', 'currency': 'USD', 'symbol': 'VOO',
                'market': 'US', 'status': 'confirmed', 'confirmed_at': '2026-11-20T14:30:00Z',
                'confirmed_quantity': '2', 'confirmed_price': '500', 'fee': '',
            },
            {
                'id': 'de_skip_1', 'action_id': '', 'currency': 'USD', 'symbol': 'SKIP',
                'market': 'US', 'status': 'skipped', 'scheduled_date': '2026-11-20',
                'amount': '500',
            },
            {
                'id': 'de_tr_1', 'action_id': '', 'currency': 'USD', 'symbol': 'TRNS',
                'market': 'US', 'status': 'in_transit', 'deducted_at': '2026-11-21T14:30:00Z',
                'amount': '500',
            },
        ])

    # Query with BOTH focus_group_id and focus_batch_id -> focus_group_id wins!
    resp = client.get('/api/agent/reviews/monthly-highlights', params={
        'from': '2026-11-01',
        'to': '2026-11-30',
        'currency': 'USD',
        'focus_group_id': grp_id,
        'focus_batch_id': bat_other_id,
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['attribution_reliable'] is False  # No calendar days seeded, yet trades returned!
    assert body['focus_group_id'] == grp_id
    assert body['focus_batch_id'] is None  # Mutually exclusive!
    # Total valid executed/record_only trades = 1 (focus) + 8 (legacy) + 1 (ro) + 1 (dca_shared, deduped!) + 1 (de_solo) = 12
    assert body['total_trades'] == 12
    assert body['selected_count'] == 8
    assert body['excluded_in_transit_count'] == 2
    assert body['fetched_at']

    # First highlight MUST be the focused AAPL trade with fee_missing=True (fee=None, NOT '0')
    first = body['highlights'][0]
    assert first['symbol'] == 'AAPL'
    assert first['from_focus_import'] is True
    assert first['selection_tier'] == 1
    assert first['fee_missing'] is True
    assert first['fee'] is None
    assert first['time_precision'] == 'datetime'
    assert '本次导入' in first['selection_reasons']
    assert '缺少手续费' in first['selection_reasons']

    # NVDA record_only trade (large notional 20000) should be selected with source_kind='record_only' & '仅记录'
    nvda = next(h for h in body['highlights'] if h['symbol'] == 'NVDA')
    assert nvda['source_kind'] == 'record_only'
    assert nvda['fee_missing'] is True
    assert nvda['fee'] is None
    assert '仅记录' in nvda['selection_reasons']

    # Legacy Event without ImportSourceRow must have time_precision='unknown'
    legacy_items = [h for h in body['highlights'] if h['symbol'].startswith('SYM')]
    assert legacy_items and all(h['time_precision'] == 'unknown' for h in legacy_items)

    # Snapshot reuse & mismatch guard
    snap_id = body['snapshot_id']
    assert snap_id
    ok_reuse = client.get('/api/agent/reviews/monthly-highlights', params={
        'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD', 'snapshot_id': snap_id,
    })
    assert ok_reuse.status_code == 200
    assert ok_reuse.json()['snapshot_id'] == snap_id

    mismatch_cur = client.get('/api/agent/reviews/monthly-highlights', params={
        'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'CNY', 'snapshot_id': snap_id,
    })
    assert mismatch_cur.status_code == 409

    # Cross-owner isolation: Owner B sees 0 trades and 404 on Owner A's snapshot_id
    other_owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', other_owner)
    r_other = client.get('/api/agent/reviews/monthly-highlights', params={
        'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD', 'focus_group_id': grp_id,
    })
    assert r_other.status_code == 200
    assert r_other.json()['total_trades'] == 0
    assert r_other.json()['highlights'] == []
    assert client.get('/api/agent/reviews/monthly-highlights', params={
        'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD', 'snapshot_id': snap_id,
    }).status_code == 404


def test_8b_single_trade_replay_all_five_statuses_and_calendar_failure_guard(env_8b, monkeypatch):
    """Verify all 5 replay statuses (`available`, `not_matured`, `missing_price`, `basis_mismatch`,
    `unknown_anchor`) and prove non-crypto calendar failure NEVER falls back to calendar days (crypto excepted)."""
    client, owner = env_8b
    today = date(2026, 11, 20)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: today)
    acct_id = str(uuid4())

    # Exact +7 US trading day after 2026-11-02 (Mon) -> 2026-11-11 (Wed)
    t_anchor = date(2026, 11, 2)
    t_plus7 = behavior_mod._nth_valid_trading_day_strict('US', t_anchor, 7)
    assert t_plus7 is not None and t_plus7 <= today

    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Replay USD', platform='ibkr', currency='USD'))
        bat_id = str(uuid4())
        s.add(db.Batch(
            id=bat_id, owner_id=owner, account_id=acct_id,
            filename='replay.csv', sha256='c' * 64, storage_key='replay.csv',
            status='committed', version=2, payload={},
        ))
        # 1) AVAIL: +7 available, +30 not_matured (future!)
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_id,
            source_id='rep_avail', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
            kind='BUY', symbol='AVAIL', currency='USD', quantity=Decimal('10'), price=Decimal('100'),
            fee=Decimal('1'), fee_currency='USD', active=1, evidence={},
        ))
        # 2) MISS: no bars -> missing_price
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_id,
            source_id='rep_miss', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
            kind='BUY', symbol='MISS', currency='USD', quantity=Decimal('10'), price=Decimal('100'),
            fee=Decimal('1'), fee_currency='USD', active=1, evidence={},
        ))
        # 3) MISMATCH: anchor unadjusted_close, target adjusted_close -> basis_mismatch
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_id,
            source_id='rep_mm', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
            kind='BUY', symbol='MISMATCH', currency='USD', quantity=Decimal('10'), price=Decimal('100'),
            fee=Decimal('1'), fee_currency='USD', active=1, evidence={},
        ))
        _add_bar(s, market='US', symbol='AVAIL', currency='USD', day=t_anchor, close_price='100')
        _add_bar(s, market='US', symbol='AVAIL', currency='USD', day=t_plus7, close_price='110')
        # Even if a future bar somehow existed in DB, replay MUST stay not_matured and never read it!
        t_plus30 = behavior_mod._nth_valid_trading_day_strict('US', t_anchor, 30)
        assert t_plus30 is not None and t_plus30 > today
        _add_bar(s, market='US', symbol='AVAIL', currency='USD', day=t_plus30, close_price='999')

        _add_bar(s, market='US', symbol='MISMATCH', currency='USD', day=t_anchor, close_price='100', price_basis='unadjusted_close')
        _add_bar(s, market='US', symbol='MISMATCH', currency='USD', day=t_plus7, close_price='115', price_basis='adjusted_close')

    res = client.get('/api/agent/reviews/monthly-highlights', params={
        'from': '2026-11-01', 'to': '2026-11-20', 'currency': 'USD',
    }).json()
    by_sym = {h['symbol']: {r['horizon_trading_days']: r for r in h['replays']} for h in res['highlights']}

    assert by_sym['AVAIL'][7]['status'] == 'available'
    assert Decimal(by_sym['AVAIL'][7]['return_pct']) == Decimal('0.1')
    assert by_sym['AVAIL'][7]['price_basis'] == 'unadjusted_close'
    assert by_sym['AVAIL'][30]['status'] == 'not_matured'
    assert by_sym['AVAIL'][30]['return_pct'] is None

    assert by_sym['MISS'][7]['status'] == 'missing_price'
    assert by_sym['MISMATCH'][7]['status'] == 'basis_mismatch'
    assert by_sym['MISMATCH'][7]['return_pct'] is None

    # Non-trading-day anchor (Sunday 2026-11-01 for US) MUST return `unknown_anchor`
    rep_sunday = behavior_mod.compute_single_trade_replay(
        market='US',
        occurred_at=datetime(2026, 11, 1, 15, 0, tzinfo=timezone.utc),
        occurred_date=date(2026, 11, 1),
        horizon_trading_days=7,
        sym_bars={},
        today_bj=today,
    )
    assert rep_sunday.status == 'unknown_anchor'

    # 4) Calendar failure guard: non-crypto MUST return `unknown_anchor` (NEVER calendar days!),
    # while CRYPTO still uses 24/7 natural days!
    def _boom(_mkt, _day):
        raise RuntimeError('exchange calendar unavailable')

    monkeypatch.setattr(market_sessions, 'is_trading_day_detailed', _boom)
    rep_us = behavior_mod.compute_single_trade_replay(
        market='US',
        occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
        occurred_date=date(2026, 11, 2),
        horizon_trading_days=7,
        sym_bars={},
        today_bj=today,
    )
    assert rep_us.status == 'unknown_anchor'
    assert rep_us.target_date is None

    rep_crypto = behavior_mod.compute_single_trade_replay(
        market='CRYPTO',
        occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
        occurred_date=date(2026, 11, 2),
        horizon_trading_days=7,
        sym_bars={},
        today_bj=today,
    )
    assert rep_crypto.status == 'missing_price'
    assert rep_crypto.target_date == date(2026, 11, 9)


def test_8b_trade_side_cross_currency_news_direct_lookthrough_macro_and_timing(env_8b, monkeypatch):
    """Covers Step 04:
    - Direct path (liquidated AAPL + SEC explicit acceptanceDateTime before/after trade)
    - Lookthrough path (CNY fund 000001 -> disclosed constituent AAPL -> USD Apple SEC filing!)
    - Macro path (confirmed standard exposure `us_rates` -> Fed rate event; never matches unrelated SEC)
    - Naive SEC acceptanceDateTime -> date + sec_filing_date_only -> order_uncertain (never forced UTC!)
    - Retracted event -> is_retracted=True; post-trade revised without original -> published_after_trade
    - Scheduled future event -> is_scheduled_future=True
    """
    from app import sec_client  # noqa: E402

    client, owner = env_8b
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 11, 30))

    # 1) Verify sec_client._parse_sec_timestamp precision/basis directly
    _, _, p_exp, b_exp, leg_exp = sec_client._parse_sec_timestamp('2026-11-10T10:00:00.000Z', '2026-11-10')
    assert (p_exp, b_exp, leg_exp) == ('datetime', 'sec_acceptance_datetime', None)
    _, dt_naive_new, p_naive, b_naive, leg_naive = sec_client._parse_sec_timestamp('2026-11-10T10:00:00', '2026-11-10')
    assert (p_naive, b_naive) == ('date', 'sec_filing_date_only')
    assert dt_naive_new == datetime(2026, 11, 10, 0, 0, 0, tzinfo=timezone.utc)
    assert leg_naive == datetime(2026, 11, 10, 10, 0, 0, tzinfo=timezone.utc)

    acct_usd = str(uuid4())
    acct_cny = str(uuid4())
    syn_cik = f'000088{uuid4().int % 10000:04d}'
    unrel_cik = f'000099{uuid4().int % 10000:04d}'
    trade_dt = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
    created_event_ids: list[str] = []

    try:
        with db.Session.begin() as s:
            s.add(db.Account(id=acct_usd, owner_id=owner, name='News USD', platform='ibkr', currency='USD'))
            s.add(db.Account(id=acct_cny, owner_id=owner, name='News CNY', platform='alipay', currency='CNY'))
            bat_usd = str(uuid4())
            bat_cny = str(uuid4())
            s.add(db.Batch(
                id=bat_usd, owner_id=owner, account_id=acct_usd,
                filename='n_usd.csv', sha256='d' * 64, storage_key='n_usd.csv',
                status='committed', version=2, payload={},
            ))
            s.add(db.Batch(
                id=bat_cny, owner_id=owner, account_id=acct_cny,
                filename='n_cny.csv', sha256='e' * 64, storage_key='n_cny.csv',
                status='committed', version=2, payload={},
            ))
            s.flush()

            # Liquidated US holding (BUY then SELL AAPL) with explicit datetime precision
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_usd, batch_id=bat_usd,
                source_id='aapl_buy', occurred_at=trade_dt,
                kind='BUY', symbol='AAPL', currency='USD', quantity=Decimal('10'), price=Decimal('200'),
                fee=Decimal('1'), fee_currency='USD', active=1,
                evidence={'time_precision': 'datetime', 'has_explicit_tz': True},
            ))
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_usd, batch_id=bat_usd,
                source_id='aapl_sell', occurred_at=datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc),
                kind='SELL', symbol='AAPL', currency='USD', quantity=Decimal('10'), price=Decimal('205'),
                fee=Decimal('1'), fee_currency='USD', active=1,
                evidence={'time_precision': 'datetime', 'has_explicit_tz': True},
            ))
            # CNY QDII fund holding (000001) buying on same day -> cross-currency lookthrough to AAPL!
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_cny, batch_id=bat_cny,
                source_id='qdii_buy', occurred_at=trade_dt,
                kind='BUY', symbol='000001', currency='CNY', quantity=Decimal('1000'), price=Decimal('1.5'),
                fee=Decimal('1'), fee_currency='CNY', active=1,
                evidence={'time_precision': 'datetime', 'has_explicit_tz': True},
            ))

            # ResearchProfiles: AAPL (confirmed CIK + confirmed macro exposure `us_rates`)
            s.add(db.ResearchProfile(
                id=str(uuid4()), owner_id=owner, display_name='Apple Inc', asset_type='stock',
                market='US', currency='USD', raw_symbol='AAPL', canonical_code='AAPL',
                external_ids={'cik': syn_cik},
                field_sources={
                    '_sec_binding': {'cik': syn_cik, 'confirmed': True, 'entity_kind': 'issuer'},
                    '_standard_exposures': ['us_rates'],
                },
            ))
            # Disclosed fund holding: CNY fund 000001 -> AAPL (disclosed BEFORE trade!)
            s.add(db.InstrumentConstituent(
                scope='private', owner_id=owner, parent_key='FUND_CN:000001',
                child_key='US:AAPL', child_symbol='AAPL', child_name='Apple Inc',
                weight=Decimal('0.12'), report_date=date(2026, 9, 30),
                disclosed_at=datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc),
                source='manual', version=1,
            ))

            def _add_ev(**kw):
                eid = str(uuid4())
                created_event_ids.append(eid)
                s.add(db.ResearchEvent(id=eid, **kw))

            # E1: Direct AAPL SEC 8-K BEFORE trade (explicit sec_acceptance_datetime)
            _add_ev(
                event_key=f'sec:{syn_cik}:pre', subject_key=f'cik:{syn_cik}',
                subject_name='Apple Inc', market='US', currency='USD', event_type='sec_8_k',
                title='Apple Pre-Trade 8-K', summary='Pre-trade filing',
                occurred_at=datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc),
                status='published', tags=['sec_filing', '8-K'],
                payload={
                    'external_ids': {'cik': syn_cik},
                    'timestamp_precision': 'datetime',
                    'timestamp_basis': 'sec_acceptance_datetime',
                },
            )
            # E2: Direct AAPL SEC 10-Q AFTER trade -> published_after_trade (anti-hindsight!)
            _add_ev(
                event_key=f'sec:{syn_cik}:post', subject_key=f'cik:{syn_cik}',
                subject_name='Apple Inc', market='US', currency='USD', event_type='sec_10_q',
                title='Apple Post-Trade 10-Q', summary='Post-trade filing',
                occurred_at=datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc),
                status='published', tags=['sec_filing', '10-Q'],
                payload={
                    'external_ids': {'cik': syn_cik},
                    'timestamp_precision': 'datetime',
                    'timestamp_basis': 'sec_acceptance_datetime',
                },
            )
            # E3: Direct AAPL date-only SEC filing -> order_uncertain
            _add_ev(
                event_key=f'sec:{syn_cik}:dateonly', subject_key=f'cik:{syn_cik}',
                subject_name='Apple Inc', market='US', currency='USD', event_type='sec_8_k',
                title='Apple Date-Only Filing', summary='Date only',
                occurred_at=datetime(2026, 11, 9, 0, 0, tzinfo=timezone.utc),
                status='published', tags=['sec_filing'],
                payload={
                    'external_ids': {'cik': syn_cik},
                    'timestamp_precision': 'date',
                    'timestamp_basis': 'sec_filing_date_only',
                },
            )
            # E4: Scheduled future Fed rate decision (`macro` + `us_rates`) -> is_scheduled_future
            _add_ev(
                event_key=f'macro:fed:sched:{syn_cik}', subject_key='macro:us_rates',
                subject_name='Federal Reserve', market='US', currency='USD', event_type='macro_fomc',
                title='FOMC Rate Decision', summary='Scheduled FOMC',
                scheduled_at=datetime(2026, 11, 13, 19, 0, tzinfo=timezone.utc),
                status='scheduled', tags=['macro', 'us_rates'],
                payload={'timestamp_basis': 'scheduled_future', 'exposure_tags': ['us_rates']},
            )
            # E5: Unrelated company SEC filing carrying `us_rates` tag -> MUST NOT match macro path!
            _add_ev(
                event_key=f'sec:{unrel_cik}:unrel', subject_key=f'cik:{unrel_cik}',
                subject_name='Unrelated Corp', market='US', currency='USD', event_type='sec_8_k',
                title='Unrelated Corp 8-K', summary='Should never match macro',
                occurred_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
                status='published', tags=['sec_filing', 'us_rates'],
                payload={'external_ids': {'cik': unrel_cik}, 'timestamp_precision': 'datetime', 'timestamp_basis': 'sec_acceptance_datetime'},
            )
            # E6: Retracted CNY fund announcement on 000001 -> is_retracted=True & order_uncertain
            _add_ev(
                event_key=f'cnfund:000001:ret:{syn_cik}', subject_key='fund:000001',
                subject_name='QDII Nasdaq Fund', market='FUND_CN', currency='CNY', event_type='cn_fund_dividend',
                title='Retracted Fund Notice', summary='Withdrawn',
                occurred_at=datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc),
                status='retracted', tags=['cn_fund'],
                payload={'fund_code': '000001', 'timestamp_precision': 'date', 'timestamp_basis': 'fund_estimated_date'},
            )

        # Check USD AAPL BUY highlight
        usd_res = client.get('/api/agent/reviews/monthly-highlights', params={
            'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD',
        }).json()
        aapl_buy = next(h for h in usd_res['highlights'] if h['symbol'] == 'AAPL' and h['action'] == 'buy')
        links = aapl_buy['event_links']
        titles = {lk['title']: lk for lk in links}
        assert 'Unrelated Corp 8-K' not in titles
        assert titles['Apple Pre-Trade 8-K']['match_path'] == 'direct'
        assert titles['Apple Pre-Trade 8-K']['timing_relation'] == 'published_before_trade'
        assert titles['Apple Post-Trade 10-Q']['timing_relation'] == 'published_after_trade'
        assert titles['Apple Date-Only Filing']['timing_relation'] == 'order_uncertain'
        assert titles['FOMC Rate Decision']['match_path'] == 'macro'
        assert titles['FOMC Rate Decision']['is_scheduled_future'] is True

        # Check CNY 000001 BUY highlight -> cross-currency lookthrough to USD Apple SEC filings + retracted direct notice!
        cny_res = client.get('/api/agent/reviews/monthly-highlights', params={
            'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'CNY',
        }).json()
        qdii_buy = next(h for h in cny_res['highlights'] if h['symbol'] == '000001')
        cny_titles = {lk['title']: lk for lk in qdii_buy['event_links']}
        assert cny_titles['Apple Pre-Trade 8-K']['match_path'] == 'lookthrough'
        assert cny_titles['Apple Pre-Trade 8-K']['timing_relation'] == 'published_before_trade'
        assert cny_titles['Apple Post-Trade 10-Q']['match_path'] == 'lookthrough'
        assert cny_titles['Apple Post-Trade 10-Q']['timing_relation'] == 'published_after_trade'
        assert cny_titles['Retracted Fund Notice']['match_path'] == 'direct'
        assert cny_titles['Retracted Fund Notice']['is_retracted'] is True
        assert cny_titles['Retracted Fund Notice']['timing_relation'] == 'order_uncertain'
    finally:
        if created_event_ids:
            with db.Session.begin() as s:
                s.query(db.ResearchEvent).filter(db.ResearchEvent.id.in_(created_event_ids)).delete(synchronize_session=False)


def test_8b_review_hardening_calendar_degraded_us_crossday_tier2_latest_lt_and_naive_sec_refresh(env_8b, monkeypatch):
    """Covers review hardening items from msg_ba32d724b27a & msg_c17d0c7877b2:
    1) is_trading_day_detailed calendar_degraded=True -> unknown_anchor
    2) US cross-day trade missing US anchor bar never falls back to BJ next-day bar; empty price_basis -> basis_mismatch
    3) Reliable attribution Tier 2 picks `kind=='asset'` by (market, symbol)
    4) Lookthrough uses ONLY latest disclosed report_date (not historical union)
    5) Exact-same-timestamp & revised-without-verifiable-time -> order_uncertain
    6) Real SEC ingest + re-refresh with naive acceptanceDateTime -> zero v1 digest conflict / zero fake revision
    """
    from app import news_events, sec_client  # noqa: E402
    from zoneinfo import ZoneInfo  # noqa: E402

    client, owner = env_8b
    today = date(2026, 11, 25)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: today)

    # 1) calendar_degraded=True -> unknown_anchor
    orig_det = market_sessions.is_trading_day_detailed
    monkeypatch.setattr(
        market_sessions,
        'is_trading_day_detailed',
        lambda m, d: {
            'is_trading_day': True,
            'calendar_out_of_bounds': False,
            'calendar_degraded': True,
            'settlement_allowed': False,
            'is_anomaly': True,
            'source': 'degraded',
        },
    )
    rep_deg = behavior_mod.compute_single_trade_replay(
        market='US',
        occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
        occurred_date=date(2026, 11, 2),
        horizon_trading_days=7,
        sym_bars={},
        today_bj=today,
    )
    assert rep_deg.status == 'unknown_anchor'
    monkeypatch.setattr(market_sessions, 'is_trading_day_detailed', orig_det)

    # 2) US cross-day trade: 2026-11-03 02:00+08:00 == 2026-11-02 13:00 EST -> anchor MUST be 2026-11-02!
    # Even if 2026-11-03 bar exists, missing 2026-11-02 bar MUST return missing_price (never substitute BJ next day!)
    bar_bj_next = db.HistoricalPriceBar(
        market='US', symbol='AAPL', currency='USD',
        trading_date=date(2026, 11, 3), business_date_bj=date(2026, 11, 3),
        close_price=Decimal('100'), price_basis='unadjusted_close',
    )
    bar_t7 = db.HistoricalPriceBar(
        market='US', symbol='AAPL', currency='USD',
        trading_date=date(2026, 11, 11), business_date_bj=date(2026, 11, 11),
        close_price=Decimal('110'), price_basis='unadjusted_close',
    )
    rep_cross = behavior_mod.compute_single_trade_replay(
        market='US',
        occurred_at=datetime(2026, 11, 3, 2, 0, tzinfo=ZoneInfo('Asia/Shanghai')),
        occurred_date=date(2026, 11, 3),
        horizon_trading_days=7,
        sym_bars={date(2026, 11, 3): bar_bj_next, date(2026, 11, 11): bar_t7},
        today_bj=today,
    )
    assert rep_cross.status == 'missing_price'
    assert rep_cross.anchor_date == date(2026, 11, 2)

    # Empty price_basis -> basis_mismatch
    bar_empty0 = db.HistoricalPriceBar(
        market='US', symbol='AAPL', currency='USD',
        trading_date=date(2026, 11, 2), business_date_bj=date(2026, 11, 2),
        close_price=Decimal('100'), price_basis='',
    )
    bar_empty1 = db.HistoricalPriceBar(
        market='US', symbol='AAPL', currency='USD',
        trading_date=date(2026, 11, 11), business_date_bj=date(2026, 11, 11),
        close_price=Decimal('110'), price_basis='',
    )
    rep_empty_basis = behavior_mod.compute_single_trade_replay(
        market='US',
        occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
        occurred_date=date(2026, 11, 2),
        horizon_trading_days=7,
        sym_bars={date(2026, 11, 2): bar_empty0, date(2026, 11, 11): bar_empty1},
        today_bj=today,
    )
    assert rep_empty_basis.status == 'basis_mismatch'

    # 3) Reliable attribution Tier 2 + 4) Lookthrough latest-only + 5) exact-same-time & revised + 6) naive SEC re-refresh
    syn_cik = f'000077{uuid4().int % 10000:04d}'
    old_cik = f'000066{uuid4().int % 10000:04d}'
    acct_id = str(uuid4())
    bat_id = str(uuid4())
    created_ev_ids: list[str] = []
    created_ni_ids: list[str] = []
    try:
        with db.Session.begin() as s:
            s.add(db.Account(id=acct_id, owner_id=owner, name='Hard USD', platform='ibkr', currency='USD'))
            s.add(db.Batch(
                id=bat_id, owner_id=owner, account_id=acct_id,
                filename='hard.csv', sha256='f' * 64, storage_key='hard.csv',
                status='committed', version=2, payload={},
            ))
            s.flush()
            # Seed a single reconciled final day (2026-11-10) with AAA (+500) and BBB (-300)
            s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
            s.merge(db.Setting(
                key=pnl_calendar.day_setting_key(owner, 'USD', '2026-11-10'),
                value={
                    'schema': 3, 'granularity': 'intraday_fine', 'data_source': 'pnl_calendar',
                    'fee_attribution_version': 1, 'currency': 'USD', 'date': '2026-11-10',
                    'timezone': 'Asia/Shanghai', 'status': 'final', 'calculation_version': 2,
                    'ledger_version': 1, 'is_estimated': False, 'is_provisional': False,
                    'missing_count': 0, 'cash_conflict': False, 'settlement_allowed': True,
                    'opening_total': '10000', 'closing_total': '10200', 'net_flow': '0',
                    'net_pnl': '200', 'pnl': '200', 'unattributed_pnl': '0',
                    'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0'},
                    'assets': [
                        {'asset_key': 'stock:US:USD:AAA', 'symbol': 'AAA', 'market': 'US', 'pnl': '500', 'fee_attribution_version': 1, 'fee_basis': 'zero_fee', 'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '0', 'fee_evidence_keys': []},
                        {'asset_key': 'stock:US:USD:BBB', 'symbol': 'BBB', 'market': 'US', 'pnl': '-300', 'fee_attribution_version': 1, 'fee_basis': 'zero_fee', 'embedded_cash_fee': '0', 'separate_ledger_cash_fee': '0', 'fee_evidence_keys': []},
                    ],
                },
            ))
            trade_dt = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_id,
                source_id='h_aaa', occurred_at=trade_dt,
                kind='BUY', symbol='AAA', currency='USD', quantity=Decimal('10'), price=Decimal('50'),
                fee=Decimal('0'), fee_currency='USD', active=1,
                evidence={'time_precision': 'datetime', 'fee_missing': True},
            ))
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_id,
                source_id='h_bbb', occurred_at=trade_dt,
                kind='BUY', symbol='BBB', currency='USD', quantity=Decimal('10'), price=Decimal('30'),
                fee=Decimal('1'), fee_currency='USD', active=1,
                evidence={'time_precision': 'datetime'},
            ))
            # Profile for AAA with confirmed CIK; older disclosure for BBB had OLDCO, newer disclosure has AAA only
            s.add(db.ResearchProfile(
                id=str(uuid4()), owner_id=owner, display_name='AAA Corp', asset_type='stock',
                market='US', currency='USD', raw_symbol='AAA', canonical_code='AAA',
                external_ids={'cik': syn_cik},
                field_sources={'_sec_binding': {'cik': syn_cik, 'confirmed': True, 'entity_kind': 'issuer'}},
            ))
            s.add(db.ResearchProfile(
                id=str(uuid4()), owner_id=owner, display_name='Old Corp', asset_type='stock',
                market='US', currency='USD', raw_symbol='OLDCO', canonical_code='OLDCO',
                external_ids={'cik': old_cik},
                field_sources={'_sec_binding': {'cik': old_cik, 'confirmed': True, 'entity_kind': 'issuer'}},
            ))
            s.add(db.InstrumentConstituent(
                scope='private', owner_id=owner, parent_key='US:BBB',
                child_key='US:OLDCO', child_symbol='OLDCO', child_name='Old Corp',
                weight=Decimal('0.2'), report_date=date(2026, 6, 30),
                disclosed_at=datetime(2026, 7, 15, 0, 0, tzinfo=timezone.utc),
                source='manual', version=1,
            ))
            s.add(db.InstrumentConstituent(
                scope='private', owner_id=owner, parent_key='US:BBB',
                child_key='US:AAA', child_symbol='AAA', child_name='AAA Corp',
                weight=Decimal('0.25'), report_date=date(2026, 9, 30),
                disclosed_at=datetime(2026, 10, 15, 0, 0, tzinfo=timezone.utc),
                source='manual', version=1,
            ))

            # Exact-same-timestamp event on AAA -> order_uncertain
            e_same_id = str(uuid4())
            created_ev_ids.append(e_same_id)
            s.add(db.ResearchEvent(
                id=e_same_id, event_key=f'sec:{syn_cik}:same', subject_key=f'cik:{syn_cik}',
                subject_name='AAA Corp', market='US', currency='USD', event_type='sec_8_k',
                title='AAA Exact Same Timestamp', summary='Same second',
                occurred_at=trade_dt, status='published', tags=['sec_filing'],
                payload={'external_ids': {'cik': syn_cik}, 'timestamp_precision': 'datetime', 'timestamp_basis': 'sec_acceptance_datetime'},
            ))
            # Event on OLDCO (must NOT match BBB via lookthrough because 2026-09-30 snapshot replaced 2026-06-30!)
            e_old_id = str(uuid4())
            created_ev_ids.append(e_old_id)
            s.add(db.ResearchEvent(
                id=e_old_id, event_key=f'sec:{old_cik}:old', subject_key=f'cik:{old_cik}',
                subject_name='Old Corp', market='US', currency='USD', event_type='sec_8_k',
                title='OLDCO Stale Constituent Filing', summary='Old constituent',
                occurred_at=datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc),
                status='published', tags=['sec_filing'],
                payload={'external_ids': {'cik': old_cik}, 'timestamp_precision': 'datetime', 'timestamp_basis': 'sec_acceptance_datetime'},
            ))

            # Real SEC ingestion + re-refresh with naive acceptanceDateTime:
            # (a) Brand-new naive filing -> stored at filing_date midnight UTC (never forcing naive as UTC!)
            naive_sub = {
                'cik': syn_cik,
                'name': 'AAA Corp',
                'tickers': ['AAA'],
                'filings': {
                    'recent': {
                        'accessionNumber': [f'{syn_cik}-26-000001'],
                        'filingDate': ['2026-11-10'],
                        'acceptanceDateTime': ['2026-11-10T10:30:00'],  # naive!
                        'form': ['8-K'],
                        'primaryDocument': ['aaa-8k.htm'],
                    }
                },
            }
            _, parsed_filings = sec_client.parse_sec_submissions_filings(
                syn_cik, naive_sub, window_from=date(2026, 11, 1), window_to=date(2026, 11, 20),
            )
            assert len(parsed_filings) == 1
            assert parsed_filings[0].published_at == datetime(2026, 11, 10, 0, 0, 0, tzinfo=timezone.utc)
            assert parsed_filings[0].timestamp_precision == 'date'
            assert parsed_filings[0].timestamp_basis == 'sec_filing_date_only'
            st1 = news_events.ingest_sec_filings_batch(
                s, cik=syn_cik, entity_name='AAA Corp', filings=parsed_filings,
            )
            st2 = news_events.ingest_sec_filings_batch(
                s, cik=syn_cik, entity_name='AAA Corp', filings=parsed_filings,
            )
            assert st1['ingested_items'] == 1
            assert st2['deduplicated_items'] == 1
            assert st2['amendments_count'] == 0

            # (b) Pre-existing legacy naive DB row (non-zero 10:30:00Z) re-ingested -> preserves 10:30:00Z, zero fake revision!
            legacy_acc = f'{syn_cik}-26-000002'
            legacy_naive_sub = {
                'cik': syn_cik,
                'name': 'AAA Corp',
                'tickers': ['AAA'],
                'filings': {
                    'recent': {
                        'accessionNumber': [legacy_acc],
                        'filingDate': ['2026-11-10'],
                        'acceptanceDateTime': ['2026-11-10T10:30:00'],
                        'form': ['8-K'],
                        'primaryDocument': ['aaa-leg.htm'],
                    }
                },
            }
            _, parsed_leg = sec_client.parse_sec_submissions_filings(
                syn_cik, legacy_naive_sub, window_from=date(2026, 11, 1), window_to=date(2026, 11, 20),
            )
            # Simulate legacy pre-8B row already stored with non-zero naive 10:30:00Z
            news_events.ingest_public_news_evidence(
                s,
                source=sec_client.SEC_SOURCE,
                external_id=legacy_acc,
                canonical_url=parsed_leg[0].canonical_url,
                title=parsed_leg[0].title,
                summary=parsed_leg[0].summary,
                published_at=datetime(2026, 11, 10, 10, 30, 0, tzinfo=timezone.utc),
                evidence_locator=parsed_leg[0].evidence_locator(),
                parser_version=sec_client.SEC_PARSER_VERSION,
                entity_key=f'cik:{syn_cik}',
                entity_name='AAA Corp',
                correction_status='original',
                content_version=1,
                is_official=True,
                payload={'cik': syn_cik, 'form': '8-K'},
            )
            st_leg = news_events.ingest_sec_filings_batch(
                s, cik=syn_cik, entity_name='AAA Corp', filings=parsed_leg,
            )
            assert st_leg['deduplicated_items'] == 1
            assert st_leg['amendments_count'] == 0

            # (c) Legacy pos_action using `source_batch_id` -> focus_batch_id matches & returns batch_id!
            legacy_ro_batch = str(uuid4())
            save_position_actions(s, owner, [
                {
                    'id': 'pa_src_batch_1', 'currency': 'USD', 'symbol': 'TSLA', 'market': 'US',
                    'action_type': 'buy_external', 'occurred_at': '2026-11-10T15:00:00Z',
                    'quantity': '2', 'price': '250', 'fee': '1', 'record_only': True,
                    'source_batch_id': legacy_ro_batch,
                }
            ])

            for ev_row in s.query(db.ResearchEvent).filter(db.ResearchEvent.subject_key == f'cik:{syn_cik}').all():
                if ev_row.id not in created_ev_ids:
                    created_ev_ids.append(ev_row.id)
            for ni_row in s.query(db.NewsItem).filter(db.NewsItem.entity_key == f'cik:{syn_cik}').all():
                created_ni_ids.append(ni_row.id)

        r_focus_pa = client.get('/api/agent/reviews/monthly-highlights', params={
            'from': '2026-11-10', 'to': '2026-11-10', 'currency': 'USD', 'focus_batch_id': legacy_ro_batch,
        }).json()
        tsla_h = next(h for h in r_focus_pa['highlights'] if h['symbol'] == 'TSLA')
        assert tsla_h['from_focus_import'] is True
        assert tsla_h['batch_id'] == legacy_ro_batch
        assert '本次导入' in tsla_h['selection_reasons']

        r = client.get('/api/agent/reviews/monthly-highlights', params={
            'from': '2026-11-10', 'to': '2026-11-10', 'currency': 'USD',
        }).json()
        assert r['attribution_reliable'] is True
        by_sym = {h['symbol']: h for h in r['highlights']}
        assert '主要盈利标的' in by_sym['AAA']['selection_reasons']
        assert by_sym['AAA']['fee_missing'] is True
        assert by_sym['AAA']['fee'] is None
        assert '主要亏损标的' in by_sym['BBB']['selection_reasons']
        # Exact-same-timestamp event MUST be order_uncertain (not published_before_trade!)
        aaa_links = {lk['title']: lk for lk in by_sym['AAA']['event_links']}
        assert aaa_links['AAA Exact Same Timestamp']['timing_relation'] == 'order_uncertain'
        # Lookthrough on BBB MUST NOT include OLDCO from superseded 2026-06-30 disclosure!
        bbb_titles = {lk['title'] for lk in by_sym['BBB']['event_links']}
        assert 'OLDCO Stale Constituent Filing' not in bbb_titles
    finally:
        with db.Session.begin() as s:
            if created_ev_ids:
                s.query(db.ResearchEvent).filter(db.ResearchEvent.id.in_(created_ev_ids)).delete(synchronize_session=False)
            if created_ni_ids:
                s.query(db.NewsItem).filter(db.NewsItem.id.in_(created_ni_ids)).delete(synchronize_session=False)


def test_8b_final_polish_amendment_window_url_distance_priority_and_static_disclosed_at(env_8b, monkeypatch):
    """Covers msg_a34fd73620c9:
    1) Original event occurred outside ±7d window, amendment NewsItem published inside ±7d window ->
       matched via EXISTS, classified as published_after_trade, and uses amendment's canonical_url.
    2) Closer macro event (2h before trade) beats distant direct event (6d before trade) on closest pre-trade slot.
    3) Static constituent entry with disclosed_at=None is strictly ignored (never treated as disclosed).
    """
    from types import SimpleNamespace  # noqa: E402
    from app.analytics import lookthrough as lt_mod  # noqa: E402

    client, owner = env_8b
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 11, 30))
    syn_cik = f'000055{uuid4().int % 10000:04d}'
    ghost_cik = f'000044{uuid4().int % 10000:04d}'
    acct_id = str(uuid4())
    bat_id = str(uuid4())
    trade_dt = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
    created_ev_ids: list[str] = []
    created_ni_ids: list[str] = []

    # Static catalog with missing disclosed_at -> MUST NOT be treated as disclosed!
    fake_static = {
        'US:AAA': [
            SimpleNamespace(
                report_date=date(2026, 9, 30),
                disclosed_at=None,
                children=(('US:GHOST', 'GHOST', 'Ghost Inc', Decimal('0.10')),),
            )
        ]
    }
    monkeypatch.setattr(lt_mod, 'load_static_constituent_catalog', lambda: fake_static)

    try:
        with db.Session.begin() as s:
            s.add(db.Account(id=acct_id, owner_id=owner, name='Pol USD', platform='ibkr', currency='USD'))
            s.add(db.Batch(
                id=bat_id, owner_id=owner, account_id=acct_id,
                filename='pol.csv', sha256='1' * 64, storage_key='pol.csv',
                status='committed', version=2, payload={},
            ))
            s.flush()
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=bat_id,
                source_id='pol_buy', occurred_at=trade_dt,
                kind='BUY', symbol='AAA', currency='USD', quantity=Decimal('10'), price=Decimal('100'),
                fee=Decimal('1'), fee_currency='USD', active=1,
                evidence={'time_precision': 'datetime'},
            ))
            s.add(db.ResearchProfile(
                id=str(uuid4()), owner_id=owner, display_name='AAA Corp', asset_type='stock',
                market='US', currency='USD', raw_symbol='AAA', canonical_code='AAA',
                external_ids={'cik': syn_cik},
                field_sources={
                    '_sec_binding': {'cik': syn_cik, 'confirmed': True, 'entity_kind': 'issuer'},
                    '_standard_exposures': ['us_rates'],
                },
            ))
            s.add(db.ResearchProfile(
                id=str(uuid4()), owner_id=owner, display_name='Ghost Inc', asset_type='stock',
                market='US', currency='USD', raw_symbol='GHOST', canonical_code='GHOST',
                external_ids={'cik': ghost_cik},
                field_sources={'_sec_binding': {'cik': ghost_cik, 'confirmed': True, 'entity_kind': 'issuer'}},
            ))

            # 1) Out-of-window original macro event (Oct 10), IN-window amendment NewsItem (Nov 12, +2d)
            ev_rev_id = str(uuid4())
            ni_orig_id = str(uuid4())
            ni_amend_id = str(uuid4())
            created_ev_ids.append(ev_rev_id)
            created_ni_ids.extend([ni_orig_id, ni_amend_id])
            s.add(db.NewsItem(
                id=ni_orig_id, source='bls', external_id=f'cpi_orig_{syn_cik}', content_version=1,
                canonical_url='https://www.bls.gov/cpi/original.htm',
                title='CPI Original Release', summary='Orig',
                published_at=datetime(2026, 10, 10, 12, 30, tzinfo=timezone.utc),
                correction_status='original', is_official=1,
                payload={'timestamp_precision': 'datetime', 'timestamp_basis': 'official_published_at'},
            ))
            s.add(db.NewsItem(
                id=ni_amend_id, source='bls', external_id=f'cpi_amend_{syn_cik}', content_version=2,
                canonical_url='https://www.bls.gov/cpi/revised.htm',
                title='CPI Revised Release', summary='Revised',
                published_at=datetime(2026, 11, 12, 12, 30, tzinfo=timezone.utc),
                correction_status='amended', is_official=1,
                payload={'timestamp_basis': 'official_revised_at'},
            ))
            s.flush()
            s.add(db.ResearchEvent(
                id=ev_rev_id, event_key=f'macro:cpi:rev:{syn_cik}', subject_key='macro:us_rates',
                subject_name='BLS', market='US', currency='USD', event_type='macro_cpi',
                title='CPI Revised Post-Trade', summary='Revised CPI',
                occurred_at=datetime(2026, 10, 10, 12, 30, tzinfo=timezone.utc),  # outside ±7d!
                status='revised', revision_count=1, latest_evidence_id=ni_amend_id,
                tags=['macro', 'us_rates'],
                payload={'timestamp_basis': 'official_published_at', 'exposure_tags': ['us_rates']},
            ))
            s.flush()
            s.add(db.ResearchEventEvidence(event_id=ev_rev_id, news_item_id=ni_orig_id, relation_type='primary'))
            s.add(db.ResearchEventEvidence(event_id=ev_rev_id, news_item_id=ni_amend_id, relation_type='amendment'))

            # 2) Distant direct event (6 days before trade) vs Closer macro event (2 hours before trade)
            ev_far_dir = str(uuid4())
            ev_near_mac = str(uuid4())
            ev_ghost = str(uuid4())
            created_ev_ids.extend([ev_far_dir, ev_near_mac, ev_ghost])
            s.add(db.ResearchEvent(
                id=ev_far_dir, event_key=f'sec:{syn_cik}:fardir', subject_key=f'cik:{syn_cik}',
                subject_name='AAA Corp', market='US', currency='USD', event_type='sec_8_k',
                title='Distant Direct Filing', summary='6 days earlier',
                occurred_at=datetime(2026, 11, 4, 15, 0, tzinfo=timezone.utc),
                status='published', tags=['sec_filing'],
                payload={'external_ids': {'cik': syn_cik}, 'timestamp_precision': 'datetime', 'timestamp_basis': 'sec_acceptance_datetime'},
            ))
            s.add(db.ResearchEvent(
                id=ev_near_mac, event_key=f'macro:near:{syn_cik}', subject_key='macro:us_rates',
                subject_name='Fed', market='US', currency='USD', event_type='macro_fomc',
                title='Closer Macro Announcement', summary='2 hours earlier',
                occurred_at=datetime(2026, 11, 10, 13, 0, tzinfo=timezone.utc),
                status='published', tags=['macro', 'us_rates'],
                payload={'timestamp_precision': 'datetime', 'timestamp_basis': 'official_published_at', 'exposure_tags': ['us_rates']},
            ))
            # 3) Ghost event on static constituent whose disclosed_at is None -> MUST NOT match!
            s.add(db.ResearchEvent(
                id=ev_ghost, event_key=f'sec:{ghost_cik}:g', subject_key=f'cik:{ghost_cik}',
                subject_name='Ghost Inc', market='US', currency='USD', event_type='sec_8_k',
                title='Ghost Undisclosed Filing', summary='No disclosed_at',
                occurred_at=datetime(2026, 11, 10, 14, 0, tzinfo=timezone.utc),
                status='published', tags=['sec_filing'],
                payload={'external_ids': {'cik': ghost_cik}, 'timestamp_precision': 'datetime', 'timestamp_basis': 'sec_acceptance_datetime'},
            ))

        res = client.get('/api/agent/reviews/monthly-highlights', params={
            'from': '2026-11-10', 'to': '2026-11-10', 'currency': 'USD',
        }).json()
        aaa = next(h for h in res['highlights'] if h['symbol'] == 'AAA')
        by_title = {lk['title']: lk for lk in aaa['event_links']}

        # 1) Out-of-window original + in-window amendment matched & uses amendment URL!
        assert 'CPI Revised Post-Trade' in by_title
        assert by_title['CPI Revised Post-Trade']['timing_relation'] == 'published_after_trade'
        assert by_title['CPI Revised Post-Trade']['is_revised_post_trade'] is True
        assert by_title['CPI Revised Post-Trade']['official_url'] == 'https://www.bls.gov/cpi/revised.htm'

        # 2) Closer macro (2h before) beats distant direct (6d before) for closest pre-trade slot!
        assert 'Closer Macro Announcement' in by_title
        assert 'Distant Direct Filing' not in by_title

        # 3) Static constituent lacking disclosed_at MUST NOT match!
        assert 'Ghost Undisclosed Filing' not in by_title
    finally:
        with db.Session.begin() as s:
            if created_ev_ids:
                s.query(db.ResearchEvent).filter(db.ResearchEvent.id.in_(created_ev_ids)).delete(synchronize_session=False)
            if created_ni_ids:
                s.query(db.NewsItem).filter(db.NewsItem.id.in_(created_ni_ids)).delete(synchronize_session=False)
