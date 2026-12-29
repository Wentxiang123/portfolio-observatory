"""Step 10.1, 10.2 & 10.5 isolated backend tests (synthetic data & temp PostgreSQL only).

Covers:
- 10.1: Market classification NEVER infers US equity from USD or fund from CNY; unassigned holdings
  and global `portfolio_cash:{owner}` are explicitly separated from single accounts.
- 10.2: Single-account read-only reconstruction filters by `owner + account_id + Event.currency`
  (NOT hard-locked to `Account.currency`), NEVER mixes in global `portfolio_cash:{owner}`, NEVER
  writes to `DailyPnlRow`, and rejects cross-owner access.
- 10.5a: Manual internal transfer pairing CRUD, double-pairing rejection, side-retraction invalidation,
  single-account scope NOT offsetting out-of-scope leg, and suspected unconfirmed transfer pausing
  merged metrics while keeping single-account trustworthy.
- 10.5b: Exact cross-day in-transit acceptance test from spec:
  * Two cash-only USD accounts: Day 10 A transfers out 1,000 USD -> Day 11 B receives 1,000 USD
    (no fee: Day 10 in-transit +1,000, Day 11 in-transit 0, merged NAV constant, net_flow=0, net_pnl=0).
  * Separate 2 USD fee (counted ONCE, net_pnl=-2).
  * Cross-month arrival (Oct 31 -> Nov 1) & query starting on arrival day Nov 1 carries opening in-transit 1,000!
  * Retracting pair returns both sides to pending/external flow.
- 10.5c: IBKR + moomoo USD holding same symbol:
  * One incomplete (missing opening/statement) -> complete account gives trustworthy return, incomplete
    account listed in `pending_accounts`, `partial_us_coverage=True` (never pretends to be full US equity!).
  * Both complete -> exact merged TWR & drawdown computed from merged NAV path (NOT averaged!).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import db  # noqa: E402
from app.analytics import price_evidence as pe  # noqa: E402
from app.analytics.internal_transfers import (  # noqa: E402
    create_transfer_pair,
    list_transfer_pairs_with_liveness,
    retract_transfer_pair,
)
from app.analytics.scoped_replay import (  # noqa: E402
    build_us_equity_usd_light_merge,
    list_available_scopes,
    replay_single_account_daily_range,
)
from app.v3_models import DailyPnlRow  # noqa: E402


def _utc(y: int, m: int, d: int, hh: int = 12) -> datetime:
    # 12:00 Beijing = 04:00 UTC (same calendar date in Beijing!)
    return datetime(y, m, d, hh - 8, 0, 0, tzinfo=timezone.utc)


def _mk_event(
    owner: str,
    account_id: str,
    *,
    kind: str,
    symbol: str,
    currency: str,
    qty: str,
    price: str = '1',
    fee: str = '0',
    occurred_at: datetime,
) -> db.Event:
    return db.Event(
        id=str(uuid4()),
        owner_id=owner,
        account_id=account_id,
        batch_id=str(uuid4()),
        source_id=f'src_{uuid4().hex[:10]}',
        occurred_at=occurred_at,
        kind=kind,
        symbol=symbol,
        currency=currency,
        quantity=Decimal(qty),
        price=Decimal(price),
        fee=Decimal(fee),
        fee_currency=currency,
        active=1,
    )


def _mk_bar(symbol: str, day: date, close: str, *, market: str = 'US', currency: str = 'USD') -> pe.PriceBarRecord:
    return pe.PriceBarRecord(
        market=market,
        symbol=symbol,
        trading_date=day,
        business_date_bj=day,
        price_basis='close',
        source='synthetic',
        close_price=Decimal(close),
        currency=currency,
    )


def test_10_1_2_scope_classification_event_currency_global_cash_isolation_and_cross_owner():
    db.Base.metadata.create_all(db.engine)
    owner_a = str(uuid4())
    owner_b = str(uuid4())
    acct_ibkr = str(uuid4())
    acct_bank_usd = str(uuid4())

    with db.Session.begin() as s:
        # IBKR account whose default Account.currency is HKD, yet holds USD events (must follow Event.currency!)
        s.add(db.Account(id=acct_ibkr, owner_id=owner_a, name='IBKR Multi', platform='ibkr', currency='HKD'))
        # Custom bank account in USD: MUST NOT be inferred as US equity solely from USD!
        s.add(db.Account(id=acct_bank_usd, owner_id=owner_a, name='Bank USD', platform='custom_bank', currency='USD'))
        # Polluting global portfolio_cash:{owner_a} MUST NEVER leak into single-account reconstruction!
        s.add(db.Setting(key=f'portfolio_cash:{owner_a}', value={'USD': '999999'}))
        s.add(_mk_event(owner_a, acct_ibkr, kind='OPENING', symbol='USD', currency='USD', qty='1000', occurred_at=_utc(2026, 10, 1)))
        s.add(_mk_event(owner_a, acct_ibkr, kind='BUY', symbol='AAPL', currency='USD', qty='5', price='100', fee='1', occurred_at=_utc(2026, 10, 1)))

    bars = [
        _mk_bar('AAPL', date(2026, 10, 1), '102'),
        _mk_bar('AAPL', date(2026, 10, 2), '104'),
    ]
    with db.Session() as s:
        scopes = list_available_scopes(s, owner_a)
        assert scopes['us_equity_usd_account_ids'] == [acct_ibkr]
        assert acct_bank_usd not in scopes['us_equity_usd_account_ids']
        assert 'USD' in scopes['unassigned_and_global_cash']['global_portfolio_cash_currencies']

        # Single-account replay for IBKR in USD (even though Account.currency is HKD!)
        rep = replay_single_account_daily_range(s, owner_a, acct_ibkr, 'USD', date(2026, 10, 1), date(2026, 10, 2), extra_bars=bars)
        assert rep['is_complete_for_range'] is True
        # Opening 1000 (NOT 1000 + 999999!), bought 5 @ 100 + fee 1 -> cash 499, shares 5 @ 102 = 510 -> closing 1009, pnl +9
        d1 = rep['docs_by_day']['2026-10-01']
        assert d1['opening_total'] == '1000'
        assert d1['closing_total'] == '1009'
        assert d1['net_pnl'] == '9'
        # Day 2: shares 5 @ 104 = 520 + cash 499 = 1019, pnl +10
        d2 = rep['docs_by_day']['2026-10-02']
        assert d2['closing_total'] == '1019'
        assert d2['net_pnl'] == '10'

        # Pure read-only: NEVER wrote any DailyPnlRow!
        assert s.query(DailyPnlRow).filter_by(owner_id=owner_a).count() == 0

        # Cross-owner strictly rejected!
        with pytest.raises(KeyError):
            replay_single_account_daily_range(s, owner_b, acct_ibkr, 'USD', date(2026, 10, 1), date(2026, 10, 2))

    # First BUY without prior OPENING/DEPOSIT MUST NOT assume opening cash = 0!
    acct_no_open = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_no_open, owner_id=owner_a, name='NoOpen USD', platform='ibkr', currency='USD'))
        s.add(_mk_event(owner_a, acct_no_open, kind='BUY', symbol='AAPL', currency='USD', qty='2', price='100', occurred_at=_utc(2026, 10, 1)))
    with db.Session() as s:
        rep_bad = replay_single_account_daily_range(s, owner_a, acct_no_open, 'USD', date(2026, 10, 1), date(2026, 10, 2), extra_bars=bars)
        assert rep_bad['is_complete_for_range'] is False
        assert len(rep_bad['unrecoverable_openings']) >= 1


def test_10_5_cross_day_in_transit_zero_fee_separate_fee_cross_month_and_retract():
    """Exact cross-day in-transit acceptance test from Step 10.5 spec."""
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    acct_a = str(uuid4())
    acct_b = str(uuid4())

    ev_wd_10 = _mk_event(owner, acct_a, kind='WITHDRAWAL', symbol='USD', currency='USD', qty='1000', occurred_at=_utc(2026, 10, 10))
    ev_dep_11 = _mk_event(owner, acct_b, kind='DEPOSIT', symbol='USD', currency='USD', qty='1000', occurred_at=_utc(2026, 10, 11))

    # Cross-month transfer with separate 2 USD fee: Oct 31 out 1000 (+ 2 fee), Nov 1 in 1000
    ev_wd_31 = _mk_event(owner, acct_a, kind='WITHDRAWAL', symbol='USD', currency='USD', qty='1000', occurred_at=_utc(2026, 10, 31))
    ev_fee_31 = _mk_event(owner, acct_a, kind='FEE', symbol='USD', currency='USD', qty='2', occurred_at=_utc(2026, 10, 31))
    ev_dep_01 = _mk_event(owner, acct_b, kind='DEPOSIT', symbol='USD', currency='USD', qty='1000', occurred_at=_utc(2026, 11, 1))

    with db.Session.begin() as s:
        s.add(db.Account(id=acct_a, owner_id=owner, name='IBKR USD', platform='ibkr', currency='USD'))
        s.add(db.Account(id=acct_b, owner_id=owner, name='moomoo USD', platform='moomoo', currency='USD'))
        s.add(_mk_event(owner, acct_a, kind='OPENING', symbol='USD', currency='USD', qty='5000', occurred_at=_utc(2026, 10, 9)))
        s.add(_mk_event(owner, acct_b, kind='OPENING', symbol='USD', currency='USD', qty='2000', occurred_at=_utc(2026, 10, 9)))
        s.add_all([ev_wd_10, ev_dep_11, ev_wd_31, ev_fee_31, ev_dep_01])

    # 1) BEFORE manual pairing: suspected unconfirmed transfer MUST pause merged metrics while single-account stays trustworthy!
    with db.Session() as s:
        m_unpaired = build_us_equity_usd_light_merge(s, owner, date(2026, 10, 10), date(2026, 10, 11))
        assert m_unpaired['merge_metrics_paused'] is True
        assert len(m_unpaired['suspected_transfers']) >= 1
        assert m_unpaired['summary']['merged_twr'] is None
        assert m_unpaired['summary']['total_net_flow'] is None
        assert m_unpaired['summary']['total_net_pnl'] is None
        # Single-account A still shows real -1000 outflow on Oct 10 (never offsets out-of-scope B!)
        assert m_unpaired['per_account'][acct_a]['docs_by_day']['2026-10-10']['net_flow'] == '-1000'

    # 2) Manually pair Oct 10 -> Oct 11 (zero fee) AND Oct 31 -> Nov 1 (separate 2 USD fee)
    with db.Session.begin() as s:
        p1 = create_transfer_pair(s, owner, from_event_id=ev_wd_10.id, to_event_id=ev_dep_11.id, note='Wire A->B')
        # Duplicate pairing MUST be rejected!
        with pytest.raises(ValueError):
            create_transfer_pair(s, owner, from_event_id=ev_wd_10.id, to_event_id=ev_dep_01.id)
        p2 = create_transfer_pair(
            s, owner, from_event_id=ev_wd_31.id, to_event_id=ev_dep_01.id, fee_event_id=ev_fee_31.id, note='Month-end wire',
        )
        p1_id = p1['pair_id']
        assert p2['fee'] == '2'

    # 3) Verify Oct 10-11 (zero fee): Day 10 in-transit +1000, Day 11 in-transit 0, merged NAV constant 7000, net_flow=0, net_pnl=0!
    with db.Session() as s:
        m_oct = build_us_equity_usd_light_merge(s, owner, date(2026, 10, 10), date(2026, 10, 11))
        assert m_oct['merge_metrics_paused'] is False
        d10 = m_oct['docs_by_day']['2026-10-10']
        d11 = m_oct['docs_by_day']['2026-10-11']
        assert d10['opening_total'] == '7000'
        assert d10['closing_total'] == '7000'
        assert d10['closing_in_transit'] == '1000'
        assert d10['net_flow'] == '0'
        assert d10['net_pnl'] == '0'
        assert d11['opening_in_transit'] == '1000'
        assert d11['closing_in_transit'] == '0'
        assert d11['opening_total'] == '7000'
        assert d11['closing_total'] == '7000'
        assert d11['net_flow'] == '0'
        assert d11['net_pnl'] == '0'
        assert m_oct['summary']['total_net_flow'] == '0'
        assert m_oct['summary']['total_net_pnl'] == '0'
        assert m_oct['summary']['merged_twr'] == '0'

        # 4) Cross-month Oct 31 -> Nov 1 (separate 2 USD fee): fee counted ONCE (-2 on Oct 31, 0 on Nov 1)!
        m_cm = build_us_equity_usd_light_merge(s, owner, date(2026, 10, 31), date(2026, 11, 1))
        assert m_cm['docs_by_day']['2026-10-31']['closing_in_transit'] == '1000'
        assert m_cm['docs_by_day']['2026-10-31']['closing_total'] == '6998'
        assert m_cm['docs_by_day']['2026-10-31']['net_flow'] == '0'
        assert m_cm['docs_by_day']['2026-10-31']['net_pnl'] == '-2'
        assert m_cm['docs_by_day']['2026-11-01']['opening_in_transit'] == '1000'
        assert m_cm['docs_by_day']['2026-11-01']['closing_in_transit'] == '0'
        assert m_cm['docs_by_day']['2026-11-01']['net_flow'] == '0'
        assert m_cm['docs_by_day']['2026-11-01']['net_pnl'] == '0'

        # 5) Query starting ON arrival day (Nov 1 only) MUST carry opening in-transit 1,000!
        m_nov1 = build_us_equity_usd_light_merge(s, owner, date(2026, 11, 1), date(2026, 11, 1))
        assert m_nov1['docs_by_day']['2026-11-01']['opening_in_transit'] == '1000'
        assert m_nov1['docs_by_day']['2026-11-01']['opening_total'] == '6998'
        assert m_nov1['docs_by_day']['2026-11-01']['closing_total'] == '6998'
        assert m_nov1['docs_by_day']['2026-11-01']['net_flow'] == '0'
        assert m_nov1['docs_by_day']['2026-11-01']['net_pnl'] == '0'

    # 6) Retract p1 -> Oct 10-11 returns to suspected unconfirmed & pauses merged metrics!
    with db.Session.begin() as s:
        retract_transfer_pair(s, owner, p1_id)
    with db.Session() as s:
        m_ret = build_us_equity_usd_light_merge(s, owner, date(2026, 10, 10), date(2026, 10, 11))
        assert m_ret['merge_metrics_paused'] is True
        assert len(m_ret['suspected_transfers']) >= 1

    # 7) Retracting an underlying Event automatically invalidates p2 (`broken_side_retracted`)!
    with db.Session.begin() as s:
        ev = s.get(db.Event, ev_wd_31.id)
        ev.active = 0
    with db.Session() as s:
        pairs_live = list_transfer_pairs_with_liveness(s, owner, currency='USD')
        p2_live = next(x for x in pairs_live if x['from_event_id'] == ev_wd_31.id)
        assert p2_live['effective_status'] == 'broken_side_retracted'
        assert p2_live['is_effective'] is False


def test_10_5_ibkr_and_moomoo_same_symbol_partial_coverage_and_merged_twr():
    """IBKR + moomoo holding same symbol: partial coverage splits verified vs pending; full merge computes
    true path TWR (NEVER averages account returns!)."""
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    acct_ibkr = str(uuid4())
    acct_moomoo = str(uuid4())

    with db.Session.begin() as s:
        s.add(db.Account(id=acct_ibkr, owner_id=owner, name='IBKR USD', platform='ibkr', currency='USD'))
        s.add(db.Account(id=acct_moomoo, owner_id=owner, name='moomoo USD', platform='moomoo', currency='USD'))
        # IBKR has complete opening + AAPL position: 1000 USD -> buys 10 AAPL @ 100 -> goes to 110 (+10%)
        s.add(_mk_event(owner, acct_ibkr, kind='OPENING', symbol='USD', currency='USD', qty='1000', occurred_at=_utc(2026, 10, 1)))
        s.add(_mk_event(owner, acct_ibkr, kind='BUY', symbol='AAPL', currency='USD', qty='10', price='100', occurred_at=_utc(2026, 10, 1)))
        # moomoo initially has NO opening / NO events -> incomplete!

    bars = [
        _mk_bar('AAPL', date(2026, 10, 1), '100'),
        _mk_bar('AAPL', date(2026, 10, 2), '110'),
    ]

    # 1) Partial coverage: IBKR verified, moomoo pending -> MUST NOT pretend to be full US equity!
    with db.Session() as s:
        m_part = build_us_equity_usd_light_merge(s, owner, date(2026, 10, 1), date(2026, 10, 2), extra_bars=bars)
        assert m_part['full_us_coverage'] is False
        assert m_part['partial_us_coverage'] is True
        assert [a['account_id'] for a in m_part['verified_accounts']] == [acct_ibkr]
        assert [a['account_id'] for a in m_part['pending_accounts']] == [acct_moomoo]
        assert '部分覆盖' in m_part['coverage_scope_label']
        assert m_part['summary']['total_net_pnl'] == '100'
        assert m_part['summary']['merged_twr'] == '0.1'

    # 2) Complete moomoo with 9000 USD cash (0% return):
    #    IBKR return = +10%, moomoo return = 0% -> simple average would be +5%,
    #    TRUE merged equity path return = (10100 - 10000) / 10000 = +1% (0.01)!
    with db.Session.begin() as s:
        s.add(_mk_event(owner, acct_moomoo, kind='OPENING', symbol='USD', currency='USD', qty='9000', occurred_at=_utc(2026, 10, 1)))

    with db.Session() as s:
        m_full = build_us_equity_usd_light_merge(s, owner, date(2026, 10, 1), date(2026, 10, 2), extra_bars=bars)
        assert m_full['full_us_coverage'] is True
        assert m_full['partial_us_coverage'] is False
        assert len(m_full['verified_accounts']) == 2
        assert m_full['pending_accounts'] == []
        assert m_full['summary']['total_net_pnl'] == '100'
        assert m_full['summary']['merged_twr'] == '0.01'  # 1%, NOT 5% average!
