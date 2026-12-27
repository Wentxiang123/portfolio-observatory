"""A4 trade behavior checkup tests: FIFO lot pairing, buckets, record_only isolation, replay & read-only guard."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import db, main, market_sessions, pnl_calendar
from app.analytics import behavior as behavior_mod, price_evidence as pe
from app.analytics.tools import invoke_local_tool
from app.position_events import save_dca_execs, save_position_actions


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


def _seed_ledger_version(owner: str, version: int = 1) -> None:
    with db.Session.begin() as s:
        row = s.get(db.Setting, f'ledger:{owner}')
        if row:
            row.value = {'n': version}
        else:
            s.add(db.Setting(key=f'ledger:{owner}', value={'n': version}))


def _seed_calendar_days(owner: str, currency: str, start: date, end: date, *, ledger_version: int = 1) -> None:
    _seed_ledger_version(owner, ledger_version)
    with db.Session.begin() as s:
        cur = start
        while cur <= end:
            d_iso = cur.isoformat()
            doc = {
                'schema': 3,
                'granularity': 'daily_close',
                'currency': currency,
                'date': d_iso,
                'timezone': 'Asia/Shanghai',
                'status': 'final',
                'calculation_version': 2,
                'ledger_version': ledger_version,
                'is_estimated': False,
                'is_provisional': False,
                'missing_count': 0,
                'cash_conflict': False,
                'settlement_allowed': True,
                'opening_total': '1000',
                'closing_total': '1000',
                'net_flow': '0',
                'net_pnl': '0',
                'pnl': '0',
                'unattributed_pnl': '0',
                'ledger_components': {
                    'trade_fees': '0',
                    'dividends': '0',
                    'standalone_fees': '0',
                    'withholding_tax': '0',
                    'opening_cash': '0',
                },
                'assets': [],
            }
            k = pnl_calendar.day_setting_key(owner, currency, d_iso)
            existing = s.get(db.Setting, k)
            if existing:
                existing.value = doc
            else:
                s.add(db.Setting(key=k, value=doc))
            cur += timedelta(days=1)


def _seed_price_bar(
    market: str,
    symbol: str,
    trading_day: date,
    close_price: str,
    *,
    currency: str = 'USD',
    price_basis: str = 'unadjusted_close',
) -> None:
    with db.Session.begin() as s:
        pe.persist_price_bars(
            s,
            [
                pe.PriceBarRecord(
                    market=market,
                    symbol=symbol,
                    trading_date=trading_day,
                    business_date_bj=trading_day,
                    price_basis=price_basis,
                    source='yahoo',
                    close_price=Decimal(close_price),
                    currency=currency,
                )
            ],
        )


def test_a4_multi_account_fifo_partial_unmatched_and_win_loss_holding_days(owner):
    """FIFO must isolate accounts, keep partial sells & unmatched sell quantities, and split win vs loss holding days."""
    _seed_calendar_days(owner, 'USD', date(2026, 9, 1), date(2026, 9, 30))

    with db.Session.begin() as s:
        acct_a = f'acct_a_{uuid4().hex[:6]}'
        acct_b = f'acct_b_{uuid4().hex[:6]}'
        batch_a = f'batch_a_{uuid4().hex[:6]}'
        batch_b = f'batch_b_{uuid4().hex[:6]}'
        s.add(db.Account(id=acct_a, owner_id=owner, name='Broker A', platform='IBKR', currency='USD'))
        s.add(db.Account(id=acct_b, owner_id=owner, name='Broker B', platform='IBKR', currency='USD'))
        s.add(
            db.Batch(
                id=batch_a,
                owner_id=owner,
                account_id=acct_a,
                filename='SECRET_BILL_A.csv',
                sha256=uuid4().hex,
                storage_key='SECRET_BILL_A.csv',
                status='committed',
                version=1,
                payload={},
            )
        )
        s.add(
            db.Batch(
                id=batch_b,
                owner_id=owner,
                account_id=acct_b,
                filename='SECRET_BILL_B.csv',
                sha256=uuid4().hex,
                storage_key='SECRET_BILL_B.csv',
                status='committed',
                version=1,
                payload={},
            )
        )

        # Account A buys 10 @ 100 (fee 2) on Aug 1, and 10 @ 120 (fee 2) on Aug 11
        # Account B buys 5 @ 150 (fee 1) on Aug 2 (SAME symbol AAPL, different account!)
        # In Sep window:
        #   Account A sells 15 @ 130 (fee 3) on Sep 10 ->
        #     Slice 1: 10 shares from Aug 1 lot (40 days held), cost = 1002, sell_proceeds = 1300 - 2 = 1298 -> PnL = +296 (win)
        #     Slice 2: 5 shares from Aug 11 lot (30 days held, partial), cost = 601, sell_proceeds = 650 - 1 = 649 -> PnL = +48 (win)
        #   Account B sells 8 @ 140 (fee 4) on Sep 12 ->
        #     Slice 3: 5 shares from Aug 2 lot (41 days held, partial), cost = 751, sell_proceeds = 700 - 2.5 = 697.5 -> PnL = -53.5 (loss)
        #     Unmatched: 3 shares (MUST NOT cross-pair with Account A's remaining 5 shares @ 120!)
        rows = [
            (acct_a, batch_a, 'a-buy-1', datetime(2026, 8, 1, 2, 0, tzinfo=timezone.utc), 'BUY', '10', '100', '2', {'intent_tag': 'rebalance', 'note': 'SECRET_NOTE_ALPHA'}),
            (acct_a, batch_a, 'a-buy-2', datetime(2026, 8, 11, 2, 0, tzinfo=timezone.utc), 'BUY', '10', '120', '2', {'intent_tag': 'rebalance'}),
            (acct_b, batch_b, 'b-buy-1', datetime(2026, 8, 2, 2, 0, tzinfo=timezone.utc), 'BUY', '5', '150', '1', {'intent_tag': 'momentum'}),
            (acct_a, batch_a, 'a-sell-1', datetime(2026, 9, 10, 2, 0, tzinfo=timezone.utc), 'SELL', '15', '130', '3', {'intent_tag': 'rebalance', 'note': 'SECRET_NOTE_BETA'}),
            (acct_b, batch_b, 'b-sell-1', datetime(2026, 9, 12, 2, 0, tzinfo=timezone.utc), 'SELL', '8', '140', '4', {'intent_tag': 'momentum'}),
        ]
        for aid, bid, sid, dt, kind, qty, px, fee, ev in rows:
            s.add(
                db.Event(
                    id=str(uuid4()),
                    owner_id=owner,
                    account_id=aid,
                    batch_id=bid,
                    source_id=sid,
                    occurred_at=dt,
                    kind=kind,
                    symbol='AAPL',
                    currency='USD',
                    quantity=Decimal(qty),
                    price=Decimal(px),
                    fee=Decimal(fee),
                    fee_currency='USD',
                    active=1,
                    evidence=ev,
                )
            )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    resp = client.get('/api/analytics/behavior', params={'from': '2026-09-01', 'to': '2026-09-30', 'currency': 'USD'})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body['tool'] == 'get_behavior'
    assert body['status'] == 'partial'  # due to unmatched sell quantity
    assert 'unmatched_sell_lots' in body['reason_codes']

    data = body['data']
    assert data['cost_basis_method'] == 'fifo_lot_matching'
    assert 'FIFO' in data['cost_basis_note']
    assert '均价' in data['cost_basis_note']

    assert data['total_executed_trades'] == 2
    assert data['manual_trade_count'] == 2
    assert data['dca_trade_count'] == 0
    assert data['closed_lot_count'] == 3
    assert data['win_lot_count'] == 2
    assert data['loss_lot_count'] == 1
    assert Decimal(data['total_fees']) == Decimal('7')
    # Total realized PnL = 296 + 48 - 53.5 = +290.5
    assert Decimal(data['total_realized_pnl']) == Decimal('290.5')
    # Positive total profit -> fee_to_profit_ratio is shown (= 7 / 290.5)
    assert data['fee_to_profit_ratio'] is not None
    assert abs(Decimal(data['fee_to_profit_ratio']) - (Decimal('7') / Decimal('290.5'))) < Decimal('0.000002')
    assert data['fee_ratio_hidden_reason'] is None

    # Win holding days = (40 + 30) / 2 = 35; Loss holding days = 41
    assert Decimal(data['avg_holding_days_win']) == Decimal('35')
    assert Decimal(data['avg_holding_days_loss']) == Decimal('41')

    # Unmatched sell & partial sells preserved explicitly!
    inc = data['incomplete']
    assert inc['unmatched_sell_count'] == 1
    assert Decimal(inc['unmatched_sell_quantity']) == Decimal('3')
    assert inc['partial_sell_count'] >= 2

    # Check intent grouping: `rebalance` (positive PnL -> ratio shown) vs `momentum` (negative PnL -> ratio HIDDEN!)
    by_intent = {g['group_key']: g for g in data['by_intent']}
    assert set(by_intent.keys()) == {'rebalance', 'momentum'}
    assert Decimal(by_intent['rebalance']['realized_pnl']) == Decimal('344')
    assert by_intent['rebalance']['fee_to_profit_ratio'] is not None
    assert Decimal(by_intent['momentum']['total_fees']) == Decimal('4')
    assert Decimal(by_intent['momentum']['realized_pnl']) == Decimal('-53.5')
    assert by_intent['momentum']['fee_to_profit_ratio'] is None
    assert by_intent['momentum']['fee_ratio_hidden_reason'] == 'realized_pnl_non_positive'

    # Privacy check: zero raw note or bill filename leakage!
    dumped = json.dumps(body, ensure_ascii=False)
    assert 'SECRET_NOTE_ALPHA' not in dumped
    assert 'SECRET_NOTE_BETA' not in dumped
    assert 'SECRET_BILL_A.csv' not in dumped
    assert 'SECRET_BILL_B.csv' not in dumped


def test_a4_exclusions_dca_dedup_record_only_and_untagged_group(owner):
    """Verify reverted/non-executed/baseline exclusions, DCA action_id dedup, manual vs dca buckets, record_only isolation & untagged group."""
    _seed_calendar_days(owner, 'USD', date(2026, 10, 1), date(2026, 10, 31))

    with db.Session.begin() as s:
        acct_id = f'acct_ex_{uuid4().hex[:6]}'
        batch_id = f'batch_ex_{uuid4().hex[:6]}'
        s.add(db.Account(id=acct_id, owner_id=owner, name='Main', platform='IBKR', currency='USD'))
        s.add(
            db.Batch(
                id=batch_id,
                owner_id=owner,
                account_id=acct_id,
                filename='ex_batch.csv',
                sha256=uuid4().hex,
                storage_key='ex_batch.csv',
                status='committed',
                version=1,
                payload={},
            )
        )
        # Reverted ledger event & baseline OPENING event
        s.add(
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='ev-rev',
                occurred_at=datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc),
                kind='BUY',
                symbol='MSFT',
                currency='USD',
                quantity=Decimal('5'),
                price=Decimal('400'),
                fee=Decimal('10'),
                fee_currency='USD',
                active=0,
                evidence={},
            )
        )
        s.add(
            db.Event(
                id=str(uuid4()),
                owner_id=owner,
                account_id=acct_id,
                batch_id=batch_id,
                source_id='ev-open',
                occurred_at=datetime(2026, 10, 1, 2, 0, tzinfo=timezone.utc),
                kind='OPENING',
                symbol='MSFT',
                currency='USD',
                quantity=Decimal('10'),
                price=Decimal('380'),
                fee=Decimal('0'),
                fee_currency='USD',
                active=1,
                evidence={},
            )
        )

        # Position actions:
        # 1. Manual untagged buy + manual untagged losing sell (no intent_tag -> grouped under 'untagged')
        # 2. DCA-linked action_id='dca-act-1' (MUST dedup with dca_execs!)
        # 3. record_only buy & sell with huge fake fee 999 (MUST NOT enter financials!)
        # 4. in_transit buy (excluded non-executed)
        # 5. reverted action (excluded reverted)
        # 6. missing price/cost action (counted in missing_cost_or_time_count)
        save_position_actions(
            s,
            owner,
            [
                {
                    'id': 'man-buy-1',
                    'account_id': 'man1',
                    'symbol': 'VOO',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-10-03T10:00:00+08:00',
                    'quantity': '2',
                    'price': '500',
                    'fee': '1',
                    'note': 'PRIVATE_PA_NOTE',
                },
                {
                    'id': 'man-sell-1',
                    'account_id': 'man1',
                    'symbol': 'VOO',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'sell_cash',
                    'occurred_at': '2026-10-10T10:00:00+08:00',
                    'quantity': '2',
                    'price': '490',
                    'fee': '1',
                },
                {
                    'id': 'dca-act-1',
                    'account_id': 'dca1',
                    'symbol': 'QQQ',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-10-05T10:00:00+08:00',
                    'quantity': '1',
                    'price': '450',
                    'fee': '0.5',
                    'dca_plan_id': 'plan-1',
                },
                {
                    'id': 'ro-buy',
                    'account_id': 'man1',
                    'symbol': 'VOO',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-10-06T10:00:00+08:00',
                    'quantity': '100',
                    'price': '1',
                    'fee': '999',
                    'record_only': True,
                },
                {
                    'id': 'ro-sell',
                    'account_id': 'man1',
                    'symbol': 'VOO',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'sell_cash',
                    'occurred_at': '2026-10-07T10:00:00+08:00',
                    'quantity': '100',
                    'price': '200',
                    'fee': '888',
                    'record_only': True,
                },
                {
                    'id': 'transit-1',
                    'account_id': 'man1',
                    'symbol': 'VOO',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-10-08T10:00:00+08:00',
                    'quantity': '1',
                    'price': '500',
                    'settlement_status': 'in_transit',
                },
                {
                    'id': 'rev-pa-1',
                    'account_id': 'man1',
                    'symbol': 'VOO',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-10-09T10:00:00+08:00',
                    'quantity': '1',
                    'price': '500',
                    'reverted': True,
                },
                {
                    'id': 'missing-px-1',
                    'account_id': 'man1',
                    'symbol': 'VOO',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-10-11T10:00:00+08:00',
                    'quantity': '1',
                    'price': '',
                },
            ],
        )

        # DCA execs:
        # 1. Duplicate of action_id='dca-act-1' (MUST be deduplicated!)
        # 2. Standalone confirmed DCA exec (counted once in dca bucket)
        # 3. Pending & awaiting_nav DCA execs (excluded non-executed)
        save_dca_execs(
            s,
            owner,
            [
                {
                    'id': 'de-dup',
                    'action_id': 'dca-act-1',
                    'symbol': 'QQQ',
                    'market': 'US',
                    'currency': 'USD',
                    'status': 'confirmed',
                    'confirmed_at': '2026-10-05T10:00:00+08:00',
                    'confirmed_quantity': '1',
                    'confirmed_price': '450',
                    'fee': '0.5',
                },
                {
                    'id': 'de-standalone',
                    'symbol': 'QQQ',
                    'market': 'US',
                    'currency': 'USD',
                    'status': 'confirmed',
                    'confirmed_at': '2026-10-15T10:00:00+08:00',
                    'confirmed_quantity': '2',
                    'confirmed_price': '460',
                    'fee': '0.5',
                },
                {
                    'id': 'de-pending',
                    'symbol': 'QQQ',
                    'market': 'US',
                    'currency': 'USD',
                    'status': 'pending',
                    'scheduled_date': '2026-10-20',
                    'amount': '500',
                },
                {
                    'id': 'de-nav',
                    'symbol': 'QQQ',
                    'market': 'US',
                    'currency': 'USD',
                    'status': 'awaiting_nav',
                    'effective_date': '2026-10-21',
                    'amount': '500',
                },
            ],
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    resp = client.get('/api/analytics/behavior', params={'from': '2026-10-01', 'to': '2026-10-31', 'currency': 'USD'})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    data = body['data']

    # Executed: 2 manual (VOO buy+sell) + 2 dca (dca-act-1 deduped + de-standalone) = 4
    assert data['total_executed_trades'] == 4
    assert data['manual_trade_count'] == 2
    assert data['dca_trade_count'] == 2
    assert Decimal(data['total_fees']) == Decimal('3')  # 1 + 1 + 0.5 + 0.5 (record_only 999+888 excluded!)

    # VOO sell lost: (2*490 - 1) - (2*500 + 1) = -22 -> ratio MUST be hidden!
    assert Decimal(data['total_realized_pnl']) == Decimal('-22')
    assert data['fee_to_profit_ratio'] is None
    assert data['fee_ratio_hidden_reason'] == 'realized_pnl_non_positive'

    # record_only completely isolated
    ro = data['record_only']
    assert ro['count'] == 2
    assert ro['buy_count'] == 1
    assert ro['sell_count'] == 1
    assert ro['excluded_from_financials'] is True

    # Incomplete & exclusion counters
    inc = data['incomplete']
    assert inc['excluded_reverted_count'] == 2  # ev-rev + rev-pa-1
    assert inc['excluded_non_executed_count'] == 3  # transit-1 + de-pending + de-nav
    assert inc['excluded_baseline_count'] == 1  # ev-open
    assert inc['missing_cost_or_time_count'] == 1  # missing-px-1

    # Buckets: manual & dca separated
    by_bucket = {b['group_key']: b for b in data['by_bucket']}
    assert by_bucket['manual']['trade_count'] == 2
    assert by_bucket['dca']['trade_count'] == 2

    # Untagged grouped independently from 'dca'
    by_intent = {g['group_key']: g for g in data['by_intent']}
    assert 'untagged' in by_intent
    assert by_intent['untagged']['label'] == '未标注动机'
    assert by_intent['untagged']['trade_count'] == 2
    assert 'dca' in by_intent
    assert by_intent['dca']['trade_count'] == 2
    assert 'PRIVATE_PA_NOTE' not in json.dumps(body, ensure_ascii=False)


def test_a4_post_trade_7_and_30_trading_day_replay_price_basis_and_unmatured(owner, monkeypatch):
    """Verify +7/+30 valid trading-day replay, consistent price_basis enforcement, unmatured separation & hindsight disclosure."""
    # Anchor 'today_bj' deterministically so we can test both matured (+7/+30) and unmatured samples!
    fixed_today = date(2026, 5, 25)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_today)

    # Trade 1 (matured for both +7 and +30): US BUY AAPL on 2026-03-02 (Monday)
    # Trade 2 (matured for +7 only, unmatured for +30): US BUY AAPL on 2026-05-04 (Monday)
    # Trade 3 (mismatched price_basis on +7): US SELL MSFT on 2026-03-02
    t1_day = date(2026, 3, 2)
    t1_p7 = behavior_mod._nth_valid_trading_day('US', t1_day, 7)
    t1_p30 = behavior_mod._nth_valid_trading_day('US', t1_day, 30)
    assert t1_p7 < t1_p30 <= fixed_today
    assert market_sessions.is_trading_day('US', t1_p7)
    assert market_sessions.is_trading_day('US', t1_p30)

    t2_day = date(2026, 5, 4)
    t2_p7 = behavior_mod._nth_valid_trading_day('US', t2_day, 7)
    t2_p30 = behavior_mod._nth_valid_trading_day('US', t2_day, 30)
    assert t2_p7 <= fixed_today
    assert t2_p30 > fixed_today  # unmatured!

    _seed_price_bar('US', 'AAPL', t1_day, '100', price_basis='unadjusted_close')
    _seed_price_bar('US', 'AAPL', t1_p7, '110', price_basis='unadjusted_close')   # +10%
    _seed_price_bar('US', 'AAPL', t1_p30, '125', price_basis='unadjusted_close')  # +25%

    _seed_price_bar('US', 'AAPL', t2_day, '200', price_basis='unadjusted_close')
    _seed_price_bar('US', 'AAPL', t2_p7, '190', price_basis='unadjusted_close')   # -5%

    # MSFT sell has mismatched price basis between trade day (unadjusted_close) and +7 day (adjusted_close)
    _seed_price_bar('US', 'MSFT', t1_day, '300', price_basis='unadjusted_close')
    _seed_price_bar('US', 'MSFT', t1_p7, '330', price_basis='adjusted_close')

    _seed_ledger_version(owner, 1)
    with db.Session.begin() as s:
        save_position_actions(
            s,
            owner,
            [
                {
                    'id': 'r-buy-1',
                    'account_id': 'a1',
                    'symbol': 'AAPL',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-03-02T15:00:00+08:00',
                    'quantity': '1',
                    'price': '100',
                },
                {
                    'id': 'r-buy-2',
                    'account_id': 'a1',
                    'symbol': 'AAPL',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'buy_external',
                    'occurred_at': '2026-05-04T15:00:00+08:00',
                    'quantity': '1',
                    'price': '200',
                },
                {
                    'id': 'r-sell-msft',
                    'account_id': 'a1',
                    'symbol': 'MSFT',
                    'market': 'US',
                    'currency': 'USD',
                    'asset_type': 'stock',
                    'action_type': 'sell_cash',
                    'occurred_at': '2026-03-02T15:00:00+08:00',
                    'quantity': '1',
                    'price': '300',
                },
            ],
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    resp = client.get('/api/analytics/behavior', params={'from': '2026-03-01', 'to': '2026-05-20', 'currency': 'USD'})
    assert resp.status_code == 200, resp.text
    data = resp.json()['data']
    assert '事后' in data['hindsight_disclosure']
    assert '动机' in data['hindsight_disclosure']

    replays = {(r['action'], r['horizon_trading_days']): r for r in data['replay_summaries']}

    # BUY +7: both AAPL buys evaluated (+10% and -5% -> avg +2.5%, positive_rate 0.5)
    b7 = replays[('buy', 7)]
    assert b7['eligible_count'] == 2
    assert b7['evaluated_count'] == 2
    assert b7['unmatured_count'] == 0
    assert b7['missing_price_count'] == 0
    assert b7['price_basis_used'] == ['unadjusted_close']
    assert Decimal(b7['avg_return']) == Decimal('0.025')
    assert Decimal(b7['positive_rate']) == Decimal('0.5')

    # BUY +30: trade 1 evaluated (+25%), trade 2 unmatured!
    b30 = replays[('buy', 30)]
    assert b30['eligible_count'] == 2
    assert b30['evaluated_count'] == 1
    assert b30['unmatured_count'] == 1
    assert b30['missing_price_count'] == 0
    assert Decimal(b30['avg_return']) == Decimal('0.25')

    # SELL +7: MSFT had mismatched price_basis -> rejected into missing_price_count!
    s7 = replays[('sell', 7)]
    assert s7['eligible_count'] == 1
    assert s7['evaluated_count'] == 0
    assert s7['missing_price_count'] == 1
    assert s7['avg_return'] is None


def test_a4_readonly_sql_zero_network_tool_parity_and_cross_owner_isolation(owner, monkeypatch):
    """Behavior query must run strictly READ ONLY, make zero network calls, match get_behavior tool, and isolate owners."""
    _seed_calendar_days(owner, 'USD', date(2026, 11, 1), date(2026, 11, 10))

    orig_send = httpx.Client.send

    def _forbid_net(self, request, *args, **kwargs):
        if request.url.host != 'testserver':
            raise AssertionError(f'A4 behavior query MUST NOT make any outbound network call: {request.url}')
        return orig_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, 'send', _forbid_net)

    executed_sql: list[str] = []

    def _on_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement.strip().upper())

    event.listen(db.engine, 'before_cursor_execute', _on_sql)
    try:
        client = TestClient(main.app, client=('127.0.0.1', 50000))
        http_resp = client.get(
            '/api/analytics/behavior',
            params={'from': '2026-11-01', 'to': '2026-11-10', 'currency': 'USD'},
        )
        assert http_resp.status_code == 200, http_resp.text
        http_body = http_resp.json()

        # Tool parity on same frozen snapshot
        tok = db.request_owner.set(owner)
        try:
            tool_body = invoke_local_tool(
                'get_behavior',
                {
                    'from': '2026-11-01',
                    'to': '2026-11-10',
                    'currency': 'USD',
                    'snapshot_id': http_body['snapshot_id'],
                },
            )
        finally:
            db.request_owner.reset(tok)
        assert tool_body == http_body
    finally:
        event.remove(db.engine, 'before_cursor_execute', _on_sql)

    assert executed_sql, 'Expected SQL queries to be recorded'
    for stmt in executed_sql:
        first_kw = stmt.split()[0]
        assert first_kw in {'SELECT', 'SHOW', 'SET', 'BEGIN'}, f'Non-readonly SQL executed: {stmt}'

    # Cross-owner snapshot_id reuse MUST return 404
    other_owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', other_owner)
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    cross = client.get(
        '/api/analytics/behavior',
        params={
            'from': '2026-11-01',
            'to': '2026-11-10',
            'currency': 'USD',
            'snapshot_id': http_body['snapshot_id'],
        },
    )
    assert cross.status_code == 404
