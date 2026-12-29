"""Step 08.4 isolated regression tests (synthetic data only):
- Unchanged holding (2 shares 100 -> 105) -> holding_estimate +10, zero daily_close written.
- Mid-week confirmed SELL segmented cleanly when reliable trade price exists.
- Stock split (2-for-1) synchronized qty & price adjustment (no fake loss).
- Ex-dividend week disclosure ("除息周...未含派息") & unknown flows remain None (never 0).
- Missing price degrades missing symbol while keeping covered_estimate_subtotal.
- Weekend/post-window manual snapshot NEVER retroactively extrapolates earlier period.
- record_only trade inside window emits "可能发生持仓变化" and degrades symbol to observe_only.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import daily_pnl_repo, db, main, pnl_calendar  # noqa: E402
from app.analytics import price_evidence as pe  # noqa: E402


@pytest.fixture
def env_08_4(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 11, 20))
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    return client, owner


def _bar(
    market: str,
    symbol: str,
    day: date,
    close: str,
    *,
    currency: str = 'USD',
    split_num: str = '1',
    split_den: str = '1',
    cash_div: str = '0',
) -> pe.PriceBarRecord:
    return pe.PriceBarRecord(
        market=market,
        symbol=symbol,
        currency=currency,
        trading_date=day,
        business_date_bj=day,
        close_price=Decimal(close),
        price_basis='unadjusted_close',
        source='synth_test',
        split_numerator=Decimal(split_num),
        split_denominator=Decimal(split_den),
        cash_dividend=Decimal(cash_div),
        is_official=True,
        is_estimated=False,
        available_at=datetime(day.year, day.month, day.day, 23, 0, tzinfo=timezone.utc),
    )


def test_08_4_unchanged_holding_midweek_sell_split_exdiv_and_missing_price(env_08_4):
    client, owner = env_08_4
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Est IBKR', platform='ibkr', currency='USD'))
        b1 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_id, filename='est.csv', sha256='a' * 64, storage_key='est.csv', status='committed', version=2, payload={})
        s.add(b1)
        s.flush()
        pre_t = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)  # Friday before week 11-09..11-13
        mid_t = datetime(2026, 11, 11, 15, 0, tzinfo=timezone.utc)  # Wednesday
        s.add_all([
            # 1) CORE: 2 shares held unchanged, 100 -> 105 => +10
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='c_o', occurred_at=pre_t, kind='OPENING', symbol='CORE', currency='USD', quantity=Decimal('2'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # 2) MIDSELL: 2 shares at 100 -> sell 1 share Wed @104 -> remaining 1 share closes Fri @106 => 2*(104-100) + 1*(106-104) = +10
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='m_o', occurred_at=pre_t, kind='OPENING', symbol='MIDSELL', currency='USD', quantity=Decimal('2'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='m_s', occurred_at=mid_t, kind='SELL', symbol='MIDSELL', currency='USD', quantity=Decimal('1'), price=Decimal('104'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # 3) SPLT: 2 shares at 200 -> 2-for-1 split Wed -> 4 shares closing Fri @105 => 4*(105 - 100) = +20
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='sp_o', occurred_at=pre_t, kind='OPENING', symbol='SPLT', currency='USD', quantity=Decimal('2'), price=Decimal('200'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # 4) EXDIV: 1 share at 50 -> ex-div 2 on Thu -> closes Fri @49 => -1 + ex-div warning
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='ex_o', occurred_at=pre_t, kind='OPENING', symbol='EXDIV', currency='USD', quantity=Decimal('1'), price=Decimal('50'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # 5) NOPX: 1 share missing Fri price -> degraded to observe_only
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='np_o', occurred_at=pre_t, kind='OPENING', symbol='NOPX', currency='USD', quantity=Decimal('1'), price=Decimal('30'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
        ])
        pe.persist_price_bars(s, [
            # Full trading-day continuity (Fri 11-06 + Mon..Fri 11-09..11-13) for CORE, MIDSELL, SPLT, EXDIV
            _bar('US', 'CORE', date(2026, 11, 6), '100'),
            _bar('US', 'CORE', date(2026, 11, 9), '101'),
            _bar('US', 'CORE', date(2026, 11, 10), '102'),
            _bar('US', 'CORE', date(2026, 11, 11), '103'),
            _bar('US', 'CORE', date(2026, 11, 12), '104'),
            _bar('US', 'CORE', date(2026, 11, 13), '105'),
            _bar('US', 'MIDSELL', date(2026, 11, 6), '100'),
            _bar('US', 'MIDSELL', date(2026, 11, 9), '101'),
            _bar('US', 'MIDSELL', date(2026, 11, 10), '102'),
            _bar('US', 'MIDSELL', date(2026, 11, 11), '104'),
            _bar('US', 'MIDSELL', date(2026, 11, 12), '105'),
            _bar('US', 'MIDSELL', date(2026, 11, 13), '106'),
            _bar('US', 'SPLT', date(2026, 11, 6), '200'),
            _bar('US', 'SPLT', date(2026, 11, 9), '202'),
            _bar('US', 'SPLT', date(2026, 11, 10), '204'),
            _bar('US', 'SPLT', date(2026, 11, 11), '102', split_num='2', split_den='1'),
            _bar('US', 'SPLT', date(2026, 11, 12), '103'),
            _bar('US', 'SPLT', date(2026, 11, 13), '105'),
            _bar('US', 'EXDIV', date(2026, 11, 6), '50'),
            _bar('US', 'EXDIV', date(2026, 11, 9), '50'),
            _bar('US', 'EXDIV', date(2026, 11, 10), '50'),
            _bar('US', 'EXDIV', date(2026, 11, 11), '50'),
            _bar('US', 'EXDIV', date(2026, 11, 12), '48.5', cash_div='2'),
            _bar('US', 'EXDIV', date(2026, 11, 13), '49'),
            _bar('US', 'NOPX', date(2026, 11, 6), '30'),
        ])

    resp = client.get('/api/analytics/holding-estimate', params={
        'from': '2026-11-09', 'to': '2026-11-13', 'currency': 'USD',
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data['report_status'] == 'holding_estimate'
    assert data['holdings_basis_date'] == '2026-11-06'
    assert data['price_as_of_date'] == '2026-11-13'
    assert data['statement_verified_until'] is None
    # Unknown cash flows MUST stay None (never coerced to 0!)
    assert data['confirmed_flows']['dividends'] is None
    assert data['confirmed_flows']['interest'] is None
    assert data['confirmed_flows']['withholding_tax'] is None
    assert data['confirmed_flows']['fees'] is None

    by_sym = {it['symbol']: it for it in data['items']}
    assert Decimal(by_sym['CORE']['estimated_price_pnl']) == Decimal('10')
    assert Decimal(by_sym['MIDSELL']['estimated_price_pnl']) == Decimal('10')
    assert Decimal(by_sym['MIDSELL']['end_quantity']) == Decimal('1')
    assert Decimal(by_sym['SPLT']['estimated_price_pnl']) == Decimal('20')
    assert Decimal(by_sym['SPLT']['end_quantity']) == Decimal('4')
    assert Decimal(by_sym['EXDIV']['estimated_price_pnl']) == Decimal('-1')
    assert by_sym['EXDIV']['has_ex_dividend'] is True
    assert any('除息' in n and '未含派息' in n for n in by_sym['EXDIV']['notes'])
    assert by_sym['NOPX']['status'] == 'observe_only'
    assert by_sym['NOPX']['estimated_price_pnl'] is None
    assert 'NOPX' in data['missing_symbols']
    # Covered subtotal = 10 + 10 + 20 - 1 = 39
    assert Decimal(data['covered_estimate_subtotal']) == Decimal('39')
    # Estimate NEVER writes into daily_close!
    with db.Session() as s:
        _src, docs = daily_pnl_repo.load_daily_pnl_range(s, owner, 'USD', date(2026, 11, 9), date(2026, 11, 13))
        assert all(v is None for v in docs.values())


def test_08_4_weekend_snapshot_no_retroactive_and_record_only_degrades(env_08_4):
    """Anti-examples:
    1) Weekend-only manual snapshot AFTER date_from MUST NOT retroactively estimate earlier week!
    2) record_only trade inside window emits '可能发生持仓变化' and degrades that symbol to observe_only!
    """
    client, owner = env_08_4
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Edge IBKR', platform='ibkr', currency='USD'))
        b1 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_id, filename='edge.csv', sha256='b' * 64, storage_key='edge.csv', status='committed', version=2, payload={})
        s.add(b1)
        s.flush()
        # Weekend snapshot on Sunday 2026-11-15 for WKND (after week 11-09..11-13 -> no earlier estimate!)
        s.add(db.ManualSnapshot(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, symbol='WKND',
            value=Decimal('500'), quantity=Decimal('5'), profit_kind='unrealized',
            asset_type='stock', market='US', market_symbol='WKND',
            note='', source_choice='manual', archived=0,
            as_of=datetime(2026, 11, 14, 10, 0, tzinfo=timezone.utc),
        ))
        # RECSYM has pre-window holding BUT a record_only trade inside window -> must degrade!
        s.add_all([
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='r_o', occurred_at=datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc), kind='OPENING', symbol='RECSYM', currency='USD', quantity=Decimal('2'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='r_ro', occurred_at=datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc), kind='SELL', symbol='RECSYM', currency='USD', quantity=Decimal('1'), price=Decimal('105'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={'record_only': True}),
        ])
        pe.persist_price_bars(s, [
            _bar('US', 'WKND', date(2026, 11, 6), '90'),
            _bar('US', 'WKND', date(2026, 11, 13), '100'),
            _bar('US', 'RECSYM', date(2026, 11, 6), '100'),
            _bar('US', 'RECSYM', date(2026, 11, 13), '105'),
        ])

    resp = client.get('/api/analytics/holding-estimate', params={
        'from': '2026-11-09', 'to': '2026-11-15', 'currency': 'USD',
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data['report_status'] == 'observe_only'
    assert data['covered_estimate_subtotal'] is None
    by_sym = {it['symbol']: it for it in data['items']}
    assert by_sym['WKND']['status'] == 'observe_only'
    assert by_sym['WKND']['degrade_reason'] == 'post_window_snapshot_only'
    assert by_sym['WKND']['estimated_price_pnl'] is None
    assert by_sym['RECSYM']['status'] == 'observe_only'
    assert by_sym['RECSYM']['degrade_reason'] == 'record_only_holdings_uncertain'
    assert by_sym['RECSYM']['estimated_price_pnl'] is None
    assert any('可能发生持仓变化' in u for u in data['unconfirmed_items'])


def test_08_4_strict_friday_bar_no_old_fallback_withholding_tax_oversell_and_cross_acct_stmt(env_08_4):
    """Covers review points:
    1) Weekend end (Sun 11-15) with Friday 11-13 missing MUST NOT fall back to Thursday 11-12!
    2) FEE with evidence.sub_kind='withholding_tax' is classified strictly as tax (not fee, no double count).
    3) Oversell degrades symbol to observe_only (`oversell_or_holdings_conflict`).
    4) Cross-account statements: Acct A verified + Acct B unverified -> `statement_verified_until` is None!
    """
    client, owner = env_08_4
    acct_a = str(uuid4())
    acct_b = str(uuid4())
    src_id = str(uuid4())
    pv_id = str(uuid4())
    from app.ingestion.models import ImportCommitGroup, ImportParseVersion, ImportSource
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_a, owner_id=owner, name='AcctA', platform='ibkr', currency='USD'))
        s.add(db.Account(id=acct_b, owner_id=owner, name='AcctB', platform='moomoo', currency='USD'))
        ba = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_a, filename='a.csv', sha256='c' * 64, storage_key='a.csv', status='committed', version=2, payload={})
        bb = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_b, filename='b.csv', sha256='d' * 64, storage_key='b.csv', status='committed', version=2, payload={})
        s.add_all([ba, bb])
        s.add(ImportSource(id=src_id, owner_id=owner, filename='a_stmt.csv', sha256='e' * 64, storage_key='a_stmt.csv', status='committed'))
        s.flush()
        s.add(ImportParseVersion(id=pv_id, owner_id=owner, source_id=src_id, version_no=1))
        s.flush()
        # Only AcctA has verified statement! AcctB has none -> portfolio MUST NOT union as verified!
        s.add(ImportCommitGroup(
            id=str(uuid4()), owner_id=owner, source_id=src_id, parse_version_id=pv_id,
            idempotency_key=str(uuid4()), account_id=acct_a, write_mode='ledger', status='committed',
            summary={'statement_from': '2026-11-09', 'statement_to': '2026-11-15', 'cash_reconciled': True, 'positions_reconciled': True},
        ))
        pre_t = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)
        mid_t = datetime(2026, 11, 10, 15, 0, tzinfo=timezone.utc)
        s.add_all([
            # AcctA holds NOFRI (has Thu 11-12 bar, MISSING Fri 11-13 bar!)
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_a, batch_id=ba.id, source_id='nf_o', occurred_at=pre_t, kind='OPENING', symbol='NOFRI', currency='USD', quantity=Decimal('2'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # FEE with sub_kind=withholding_tax -> tax=3, NOT fees!
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_a, batch_id=ba.id, source_id='wt_1', occurred_at=mid_t, kind='FEE', symbol='USD', currency='USD', quantity=Decimal('-3'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={'sub_kind': 'withholding_tax'}),
            # AcctB oversells OVER (holds 1, sells 3!)
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_b, batch_id=bb.id, source_id='ov_o', occurred_at=pre_t, kind='OPENING', symbol='OVER', currency='USD', quantity=Decimal('1'), price=Decimal('50'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_b, batch_id=bb.id, source_id='ov_s', occurred_at=mid_t, kind='SELL', symbol='OVER', currency='USD', quantity=Decimal('3'), price=Decimal('55'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
        ])
        pe.persist_price_bars(s, [
            _bar('US', 'NOFRI', date(2026, 11, 6), '100'),
            _bar('US', 'NOFRI', date(2026, 11, 12), '108'),  # Thu exists, Fri 11-13 missing!
            _bar('US', 'OVER', date(2026, 11, 6), '50'),
            _bar('US', 'OVER', date(2026, 11, 9), '51'),
            _bar('US', 'OVER', date(2026, 11, 10), '52'),
            _bar('US', 'OVER', date(2026, 11, 11), '53'),
            _bar('US', 'OVER', date(2026, 11, 12), '54'),
            _bar('US', 'OVER', date(2026, 11, 13), '55'),
        ])

    resp = client.get('/api/analytics/holding-estimate', params={
        'from': '2026-11-09', 'to': '2026-11-15', 'currency': 'USD',
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data['statement_verified_until'] is None  # AcctB unverified -> NO cross-account union!
    assert Decimal(data['confirmed_flows']['withholding_tax']) == Decimal('3')
    assert data['confirmed_flows']['fees'] is None  # NOT double-counted into fees!
    by_sym = {it['symbol']: it for it in data['items']}
    assert by_sym['NOFRI']['status'] == 'observe_only'
    assert by_sym['NOFRI']['degrade_reason'] == 'missing_price'
    assert by_sym['OVER']['status'] == 'observe_only'
    assert by_sym['OVER']['degrade_reason'] == 'oversell_or_holdings_conflict'


def test_08_4_reconciled_positive_actual_vs_estimate(env_08_4):
    """Positive case: full coverage + verified statement + settled reconciled daily closes ->
    report_status == 'reconciled' and `actual_vs_estimate` populated cleanly."""
    client, owner = env_08_4
    acct_id = str(uuid4())
    src_id = str(uuid4())
    pv_id = str(uuid4())
    from app import research_jobs
    from app.ingestion.models import ImportCommitGroup, ImportParseVersion, ImportSource
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Rec IBKR', platform='ibkr', currency='USD'))
        b1 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_id, filename='rec.csv', sha256='f' * 64, storage_key='rec.csv', status='committed', version=2, payload={})
        s.add(b1)
        s.add(ImportSource(id=src_id, owner_id=owner, filename='rec_s.csv', sha256='9' * 64, storage_key='rec_s.csv', status='committed'))
        s.flush()
        s.add(ImportParseVersion(id=pv_id, owner_id=owner, source_id=src_id, version_no=1))
        s.flush()
        s.add(ImportCommitGroup(
            id=str(uuid4()), owner_id=owner, source_id=src_id, parse_version_id=pv_id,
            idempotency_key=str(uuid4()), account_id=acct_id, write_mode='ledger', status='committed',
            summary={'statement_from': '2026-11-09', 'statement_to': '2026-11-10', 'cash_reconciled': True, 'positions_reconciled': True},
        ))
        pre_t = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)
        s.add_all([
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='rc_c', occurred_at=pre_t, kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('1000'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='rc_s', occurred_at=pre_t, kind='OPENING', symbol='REC1', currency='USD', quantity=Decimal('2'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
        ])
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        pe.persist_price_bars(s, [
            _bar('US', 'REC1', date(2026, 11, 6), '100'),
            _bar('US', 'REC1', date(2026, 11, 9), '102'),
            _bar('US', 'REC1', date(2026, 11, 10), '105'),
        ])

    # Settle daily closes for 2026-11-09..10 via backfill job
    enq = client.post('/api/analytics/backfills', json={
        'from': '2026-11-09', 'to': '2026-11-10', 'currency': 'USD', 'fetch_prices': False,
    })
    assert enq.status_code == 202, enq.text
    assert research_jobs.run_research_job_once(job_id_filter=enq.json()['id'])

    resp = client.get('/api/analytics/holding-estimate', params={
        'from': '2026-11-09', 'to': '2026-11-10', 'currency': 'USD',
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data['report_status'] == 'reconciled'
    assert data['statement_verified_until'] == '2026-11-10'
    assert data['actual_vs_estimate'] is not None
    assert Decimal(data['actual_vs_estimate']['estimated_price_pnl']) == Decimal('10')
    assert Decimal(data['actual_vs_estimate']['actual_net_pnl']) == Decimal('10')
    assert Decimal(data['actual_vs_estimate']['unexplained_diff']) == Decimal('0')
    assert '回算对比' in data['actual_vs_estimate']['comparison_note']


def test_08_4_no_resurrect_liquidated_pre_conflict_visible_and_missing_mid_day_degrades(env_08_4):
    """Covers 08.4 final review:
    1) Ledger bought & liquidated to 0 before `date_from` + older manual snapshot MUST NOT resurrect position!
    2) Pre-window oversell (`start_q == 0`, in `pre_conflict_syms`) MUST still appear as observe_only!
    3) Missing intermediate trading day (Wed 11-11 missing between Fri 11-06 and Fri 11-13) degrades
       to `missing_intermediate_trading_day_bar` so an uncached split is never silently missed!
    """
    client, owner = env_08_4
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='FinRev IBKR', platform='ibkr', currency='USD'))
        b1 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_id, filename='fr.csv', sha256='8' * 64, storage_key='fr.csv', status='committed', version=2, payload={})
        s.add(b1)
        s.flush()
        # 1) LIQ: older manual snapshot on 11-02 (5 shares), then ledger buys 5 on 11-03 & sells 5 on 11-05 -> 0!
        s.add(db.ManualSnapshot(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, symbol='LIQ',
            value=Decimal('500'), quantity=Decimal('5'), profit_kind='unrealized',
            asset_type='stock', market='US', market_symbol='LIQ',
            note='', source_choice='manual', archived=0,
            as_of=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc),
        ))
        s.add_all([
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='lq_b', occurred_at=datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc), kind='BUY', symbol='LIQ', currency='USD', quantity=Decimal('5'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='lq_s', occurred_at=datetime(2026, 11, 5, 15, 0, tzinfo=timezone.utc), kind='SELL', symbol='LIQ', currency='USD', quantity=Decimal('5'), price=Decimal('105'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # 2) PREOV: pre-window oversell (sell 2 with 0 balance -> start_q=0, pre_conflict_syms)
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='po_s', occurred_at=datetime(2026, 11, 5, 15, 0, tzinfo=timezone.utc), kind='SELL', symbol='PREOV', currency='USD', quantity=Decimal('2'), price=Decimal('50'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # 3) MIDGAP: held 2 shares, has Fri 11-06 & Fri 11-13 bars ONLY (missing Mon..Thu intermediate trading days!)
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='mg_o', occurred_at=datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc), kind='OPENING', symbol='MIDGAP', currency='USD', quantity=Decimal('2'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
        ])
        pe.persist_price_bars(s, [
            _bar('US', 'LIQ', date(2026, 11, 6), '105'),
            _bar('US', 'LIQ', date(2026, 11, 13), '110'),
            _bar('US', 'MIDGAP', date(2026, 11, 6), '100'),
            _bar('US', 'MIDGAP', date(2026, 11, 13), '105'),
        ])

    resp = client.get('/api/analytics/holding-estimate', params={
        'from': '2026-11-09', 'to': '2026-11-13', 'currency': 'USD',
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    by_sym = {it['symbol']: it for it in data['items']}
    assert 'LIQ' not in by_sym  # Liquidated position NEVER resurrected by older manual snapshot!
    assert by_sym['PREOV']['status'] == 'observe_only'
    assert by_sym['PREOV']['degrade_reason'] == 'oversell_or_holdings_conflict'
    assert by_sym['MIDGAP']['status'] == 'observe_only'
    assert by_sym['MIDGAP']['degrade_reason'] == 'missing_intermediate_trading_day_bar'

    # 4) Unofficial bar (`is_official=False`) & intermediate `price_basis` mismatch must degrade!
    with db.Session.begin() as s:
        b_u = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_id, filename='unoff.csv', sha256='0' * 64, storage_key='unoff.csv', status='committed', version=2, payload={})
        s.add(b_u)
        s.flush()
        s.add(db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b_u.id, source_id='un_o', occurred_at=datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc), kind='OPENING', symbol='UNOFF', currency='USD', quantity=Decimal('1'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}))
        unoff_end = pe.PriceBarRecord(
            market='US', symbol='UNOFF', currency='USD', trading_date=date(2026, 11, 13), business_date_bj=date(2026, 11, 13),
            close_price=Decimal('105'), price_basis='unadjusted_close', source='synth_test', is_official=False, is_estimated=False,
            available_at=datetime(2026, 11, 13, 23, 0, tzinfo=timezone.utc),
        )
        pe.persist_price_bars(s, [
            _bar('US', 'UNOFF', date(2026, 11, 6), '100'),
            _bar('US', 'UNOFF', date(2026, 11, 9), '101'),
            _bar('US', 'UNOFF', date(2026, 11, 10), '102'),
            _bar('US', 'UNOFF', date(2026, 11, 11), '103'),
            _bar('US', 'UNOFF', date(2026, 11, 12), '104'),
            unoff_end,
        ])
    resp_u = client.get('/api/analytics/holding-estimate', params={'from': '2026-11-09', 'to': '2026-11-13', 'currency': 'USD'}).json()
    by_sym_u = {it['symbol']: it for it in resp_u['items']}
    assert by_sym_u['UNOFF']['status'] == 'observe_only'
    assert by_sym_u['UNOFF']['degrade_reason'] == 'missing_price'
