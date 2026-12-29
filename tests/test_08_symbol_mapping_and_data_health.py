"""Step 08.1 & 08.2 isolated regression tests (synthetic data only):
- 08.1: Per-account Instrument symbol mapping (`BRK B` -> `BRK-B`, no global space replace),
  same-symbol different-mapping across two accounts, known account never borrowing another
  account's owner_unique mapping, same-asset alias unification with real computed holdings/valuation/PnL,
  provably-equivalent-only legacy bar key compatibility (with currency check & no cross-remap leakage),
  single-trade replay parity, and mapping_digest binding on preview / enqueue / claim / reclaim /
  mid-fetch commit lock (for BOTH confirmed and ordinary unconfirmed jobs).
- 08.2: Per-symbol upstream failure does NOT swallow other symbols' successful bars,
  cross-chunk missing_price is never overwritten by later ok, fetch_prices=False retains symbol_reports,
  contiguous-range actionable diagnosis items, and Data Health & Todo Center (`GET /api/analytics/data-health`)
  with honest unknown statement period and concurrent multi-issue reporting.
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

from app import db, main, pnl_calendar, research_jobs  # noqa: E402
from app.analytics import backfill as bf, price_evidence as pe, symbol_mapping as sm  # noqa: E402


@pytest.fixture
def env_08(monkeypatch):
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
        source='synth_test',
        is_official=True,
        is_estimated=False,
        available_at=datetime(day.year, day.month, day.day, 23, 0, tzinfo=timezone.utc),
    )


def test_08_1_brk_b_mapping_alias_unification_two_account_split_and_real_pnl(env_08, monkeypatch):
    """Covers 08.1:
    1) IBKR `BRK B` -> `BRK-B` + moomoo `BRK-B` -> `BRK-B` unify to one fetch, 5 shares total,
       real computed market_value=2000 & day PnL without double pricing!
    2) Two accounts holding `DUAL` mapped to `DUAL-A` vs `DUAL-B` resolve per-account, fetch BOTH,
       and compute real holdings & PnL separately (`DUAL-A` +5, `DUAL-B` +10).
    3) Known account `acct_unmapped` with NO Instrument NEVER borrows `acct_ibkr`'s mapping!
    4) Unmapped spaced symbol `UNMAP B` stays `missing` (never globally replacing space with `-`).
    5) Legacy bar key compatibility: provably equivalent `BRK B` bar is readable for `BRK-B`,
       currency-checked (HKD bar ignored for USD), while non-equivalent `BRK-X` or `DUAL-A` NEVER
       falls back to legacy `BRK B` / `DUAL` bars!
    6) Monthly highlights +7 replay for IBKR `BRK B` uses unified `BRK-B` mapping (+10%).
    """
    client, owner = env_08
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 11, 20))
    acct_ibkr = str(uuid4())
    acct_moomoo = str(uuid4())
    acct_other = str(uuid4())

    with db.Session.begin() as s:
        s.add(db.Account(id=acct_ibkr, owner_id=owner, name='IBKR USD', platform='ibkr', currency='USD'))
        s.add(db.Account(id=acct_moomoo, owner_id=owner, name='Moomoo USD', platform='moomoo', currency='USD'))
        s.add(db.Account(id=acct_other, owner_id=owner, name='Other USD', platform='futu', currency='USD'))
        b1 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_ibkr, filename='ibkr.csv', sha256='1' * 64, storage_key='ibkr.csv', status='committed', version=2, payload={})
        b2 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_moomoo, filename='mm.pdf', sha256='2' * 64, storage_key='mm.pdf', status='committed', version=2, payload={})
        s.add_all([b1, b2])
        s.flush()

        s.add_all([
            db.Instrument(id=str(uuid4()), owner_id=owner, account_id=acct_ibkr, symbol='BRK B', currency='USD', asset_type='stock', market='US', provider_symbol='BRK-B', enabled=1),
            db.Instrument(id=str(uuid4()), owner_id=owner, account_id=acct_moomoo, symbol='BRK-B', currency='USD', asset_type='stock', market='US', provider_symbol='BRK-B', enabled=1),
            db.Instrument(id=str(uuid4()), owner_id=owner, account_id=acct_ibkr, symbol='DUAL', currency='USD', asset_type='stock', market='US', provider_symbol='DUAL-A', enabled=1),
            db.Instrument(id=str(uuid4()), owner_id=owner, account_id=acct_moomoo, symbol='DUAL', currency='USD', asset_type='stock', market='US', provider_symbol='DUAL-B', enabled=1),
        ])

        t0 = datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
        s.add_all([
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_ibkr, batch_id=b1.id, source_id='o1', occurred_at=t0, kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('5000'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_ibkr, batch_id=b1.id, source_id='ib_brk', occurred_at=t1, kind='BUY', symbol='BRK B', currency='USD', quantity=Decimal('2'), price=Decimal('400'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_ibkr, batch_id=b1.id, source_id='ib_dual', occurred_at=t1, kind='BUY', symbol='DUAL', currency='USD', quantity=Decimal('1'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_ibkr, batch_id=b1.id, source_id='ib_unmap', occurred_at=t1, kind='BUY', symbol='UNMAP B', currency='USD', quantity=Decimal('1'), price=Decimal('50'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_moomoo, batch_id=b2.id, source_id='o2', occurred_at=t0, kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('5000'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_moomoo, batch_id=b2.id, source_id='mm_brk', occurred_at=t1, kind='BUY', symbol='BRK-B', currency='USD', quantity=Decimal('3'), price=Decimal('400'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_moomoo, batch_id=b2.id, source_id='mm_dual', occurred_at=t1, kind='BUY', symbol='DUAL', currency='USD', quantity=Decimal('1'), price=Decimal('200'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
        ])
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))

        # Seed USD bars + a legacy `BRK B` bar on 2026-11-03 + a legacy `DUAL` bar + a wrong-currency HKD bar!
        pe.persist_price_bars(s, [
            _bar('US', 'BRK-B', date(2026, 11, 2), '400', 'USD'),
            _bar('US', 'BRK B', date(2026, 11, 3), '410', 'USD'),
            _bar('US', 'BRK-B', date(2026, 11, 11), '440', 'USD'),
            _bar('US', 'BRK-B', date(2026, 11, 4), '999', 'HKD'),
            _bar('US', 'DUAL-A', date(2026, 11, 2), '105', 'USD'),
            _bar('US', 'DUAL-B', date(2026, 11, 2), '210', 'USD'),
            _bar('US', 'DUAL', date(2026, 11, 3), '777', 'USD'),
        ])

    # 1) Discovered assets & fetch keys
    with db.Session() as s:
        specs, _evs, _acts, _ms = bf._discover_owner_currency_assets(s, owner, 'USD', date(2026, 11, 11))
    fetch_syms: list[str] = []
    bf.ensure_price_evidence_for_assets(specs, date(2026, 11, 2), date(2026, 11, 11), fetch_bars_fn=lambda sp, f, t: (fetch_syms.append(sp.market_symbol) or []))
    assert fetch_syms.count('BRK-B') == 1
    assert 'DUAL-A' in fetch_syms
    assert 'DUAL-B' in fetch_syms
    assert 'UNMAP-B' not in fetch_syms

    # 2) Real computed holdings, market_value & daily PnL via replay_daily_close_range!
    with db.Session() as s:
        rep = bf.replay_daily_close_range(s, owner, 'USD', date(2026, 11, 2), date(2026, 11, 3), input_version='lv:1', ledger_version=1)
    d2_assets = {a['market_symbol'] or a['symbol']: a for a in rep['docs_by_day']['2026-11-02']['assets']}
    # BRK-B unified 2 + 3 = 5 shares, valued ONCE at 400 -> market_value = 2000, pnl = 0
    assert Decimal(d2_assets['BRK-B']['quantity']) == Decimal('5')
    assert Decimal(d2_assets['BRK-B']['market_value']) == Decimal('2000')
    assert Decimal(d2_assets['BRK-B']['pnl']) == Decimal('0')
    # DUAL-A (1 share bought@100, close@105 -> pnl=+5) & DUAL-B (1 share bought@200, close@210 -> pnl=+10)
    assert Decimal(d2_assets['DUAL-A']['pnl']) == Decimal('5')
    assert Decimal(d2_assets['DUAL-B']['pnl']) == Decimal('10')
    # UNMAP B has missing valuation (not fabricated as 0)
    assert d2_assets['UNMAP B']['status'] == 'missing'

    # On 2026-11-03: BRK-B reads provably-equivalent legacy `BRK B` bar (410 -> +50 PnL on 5 shares),
    # while DUAL-A and DUAL-B MUST NOT fall back to legacy `DUAL` (777)!
    d3_assets = {a['market_symbol'] or a['symbol']: a for a in rep['docs_by_day']['2026-11-03']['assets']}
    assert Decimal(d3_assets['BRK-B']['market_value']) == Decimal('2050')
    assert Decimal(d3_assets['BRK-B']['pnl']) == Decimal('50')
    assert d3_assets['DUAL-A']['status'] == 'missing'
    assert d3_assets['DUAL-B']['status'] == 'missing'

    # 3) Known account `acct_other` NEVER borrows `acct_ibkr`'s `BRK B` -> `BRK-B` mapping!
    #    And currency check rejects HKD bar on 2026-11-04 for USD!
    with db.Session() as s:
        idx = sm.load_owner_symbol_mapping_index(s, owner)
        res_other = idx.resolve(account_id=acct_other, raw_symbol='BRK B', currency='USD')
        assert res_other.mapping_status == 'missing'
        assert res_other.provider_symbol is None
        res_ibkr = idx.resolve(account_id=acct_ibkr, raw_symbol='BRK B', currency='USD')
        bars_usd = sm.load_bars_for_mapping(
            s,
            market=res_ibkr.market,
            provider_symbol=res_ibkr.provider_symbol,
            legacy_bar_symbols=res_ibkr.legacy_bar_symbols,
            currency='USD',
            date_from=date(2026, 11, 2),
            date_to=date(2026, 11, 4),
        )
        assert date(2026, 11, 2) in bars_usd and date(2026, 11, 3) in bars_usd
        assert date(2026, 11, 4) not in bars_usd  # HKD bar excluded!

    # 4) Monthly highlights +7 replay for IBKR `BRK B` uses unified `BRK-B` mapping (+10%)
    mh = client.get('/api/agent/reviews/monthly-highlights', params={
        'from': '2026-11-01', 'to': '2026-11-15', 'currency': 'USD',
    }).json()
    brk_h = next(h for h in mh['highlights'] if h['symbol'] == 'BRK B')
    rep7 = next(r for r in brk_h['replays'] if r['horizon_trading_days'] == 7)
    assert rep7['status'] == 'available'
    assert Decimal(rep7['return_pct']) == Decimal('0.1')


def test_08_1_mapping_change_invalidates_token_reclaim_and_mid_fetch_commit(env_08, monkeypatch):
    """Covers 08.1 mapping_digest fencing across ALL paths (confirmed AND ordinary unconfirmed jobs):
    1) Mutating `Instrument.provider_symbol` (ledger_version unchanged!) invalidates old preview token (409).
    2) Reclaiming a stale/expired running job after mapping changed aborts with `mapping_changed`.
    3) Mutating `Instrument.provider_symbol` MID-FETCH (inside `fetch_bars_fn`) on an ordinary job
       without confirmation token aborts inside commit lock with `mapping_changed` and writes ZERO daily closes!
    4) Remapping `BRK B` -> `BRK-X` does NOT allow fallback to legacy `BRK B` bar!
    """
    client, owner = env_08
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 11, 20))
    acct_id = str(uuid4())
    inst_id = str(uuid4())

    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='MapTok USD', platform='ibkr', currency='USD'))
        b1 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_id, filename='mt.csv', sha256='3' * 64, storage_key='mt.csv', status='committed', version=2, payload={})
        s.add(b1)
        s.flush()
        s.add(db.Instrument(id=inst_id, owner_id=owner, account_id=acct_id, symbol='BRK B', currency='USD', asset_type='stock', market='US', provider_symbol='BRK-B', enabled=1))
        s.add_all([
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='mt_o', occurred_at=datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc), kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('1000'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='mt_b', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc), kind='BUY', symbol='BRK B', currency='USD', quantity=Decimal('1'), price=Decimal('400'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
        ])
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        pe.persist_price_bars(s, [_bar('US', 'BRK B', date(2026, 11, 2), '405', 'USD')])

    # 1) Preview -> enqueue ordinary job -> mutate mapping MID-FETCH -> commit lock MUST abort & write 0 daily closes!
    enq_mid = client.post('/api/analytics/backfills', json={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD', 'fetch_prices': True,
    })
    assert enq_mid.status_code == 202, enq_mid.text
    mid_job_id = enq_mid.json()['id']

    def _mutate_during_fetch(spec, d_from, d_to):
        with db.Session.begin() as s_mut:
            inst = s_mut.get(db.Instrument, inst_id)
            inst.provider_symbol = 'BRK-X'
        return [_bar('US', 'BRK-B', date(2026, 11, 2), '400', 'USD'), _bar('US', 'BRK-B', date(2026, 11, 3), '410', 'USD')]

    assert research_jobs.run_research_job_once(job_id_filter=mid_job_id, fetch_bars_fn=_mutate_during_fetch)
    mid_job = client.get(f'/api/research/jobs/{mid_job_id}').json()
    assert mid_job['status'] == 'failed'
    assert mid_job['error_code'] == 'mapping_changed'
    # Verify ZERO daily closes written for 2026-11-02..03!
    from app import daily_pnl_repo
    with db.Session() as s:
        _src, loaded_docs = daily_pnl_repo.load_daily_pnl_range(s, owner, 'USD', date(2026, 11, 2), date(2026, 11, 3))
        assert all(v is None for v in loaded_docs.values())
        # Also verify BRK B -> BRK-X does NOT fall back to legacy `BRK B` bar (not provably equivalent!)
        idx_x = sm.load_owner_symbol_mapping_index(s, owner)
        res_x = idx_x.resolve(account_id=acct_id, raw_symbol='BRK B', currency='USD')
        assert res_x.provider_symbol == 'BRK-X'
        assert res_x.legacy_bar_symbols == ()

    # 2) Preview with BRK-X -> enqueue confirmed job -> simulate expired lease (reclaim!) -> mutate back to BRK-B
    prev = client.post('/api/analytics/backfills/preview', json={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD', 'include_trial': True,
    })
    assert prev.status_code == 200, prev.text
    p_data = prev.json()
    assert p_data['mapping_digest']
    assert any(sd['provider_symbol'] == 'BRK-X' for sd in p_data['symbol_diagnostics'])
    old_iv = p_data['input_version']
    old_tev = p_data['target_evidence_version']
    old_tok = p_data['confirmation_token']

    enq_rec = client.post('/api/analytics/backfills', json={
        'from': '2026-11-02',
        'to': '2026-11-03',
        'currency': 'USD',
        'confirmed_input_version': old_iv,
        'confirmed_target_evidence_version': old_tev,
        'confirmation_token': old_tok,
    })
    assert enq_rec.status_code == 202, enq_rec.text
    rec_job_id = enq_rec.json()['id']

    # Simulate worker crash leaving running job with expired lease, THEN mutate mapping
    with db.Session.begin() as s:
        j_row = s.get(db.ResearchJob, rec_job_id)
        j_row.status = 'running'
        j_row.lease_token = 'dead-lease'
        j_row.lease_until = datetime.now(timezone.utc) - timedelta(minutes=5)
        inst = s.get(db.Instrument, inst_id)
        inst.provider_symbol = 'BRK-B'

    # Old confirmation token rejected with 409 (ledger_version unchanged!)
    enq_409 = client.post('/api/analytics/backfills', json={
        'from': '2026-11-02',
        'to': '2026-11-03',
        'currency': 'USD',
        'confirmed_input_version': old_iv,
        'confirmed_target_evidence_version': old_tev,
        'confirmation_token': old_tok,
    })
    assert enq_409.status_code == 409, enq_409.text

    # Reclaiming expired job fails cleanly with mapping_changed!
    assert research_jobs.run_research_job_once(job_id_filter=rec_job_id, fetch_bars_fn=lambda *a, **kw: [])
    rec_job = client.get(f'/api/research/jobs/{rec_job_id}').json()
    assert rec_job['status'] == 'failed'
    assert rec_job['error_code'] == 'mapping_changed'


def test_08_2_per_symbol_failure_chunk_merge_fetch_false_and_data_health(env_08, monkeypatch):
    """Covers 08.2:
    1) Upstream failure on `BADSYM` does NOT swallow successful bars fetched for `GOODSYM`.
    2) Multi-chunk merge: earlier chunk `missing_price` is NOT overwritten by later chunk `ok`.
    3) `fetch_prices=False` still populates `symbol_reports` with local missing_price diagnostics.
    4) `GET /api/analytics/data-health` returns honest `unknown` statement period (never fabricating
       from last trade date!), concurrent issues, and actionable buttons.
    """
    client, owner = env_08
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2026, 11, 10))
    acct_id = str(uuid4())

    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Health IBKR', platform='ibkr', currency='USD'))
        b1 = db.Batch(id=str(uuid4()), owner_id=owner, account_id=acct_id, filename='h.csv', sha256='4' * 64, storage_key='h.csv', status='committed', version=2, payload={})
        s.add(b1)
        s.flush()
        s.add_all([
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='h_o', occurred_at=datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc), kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('2000'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='h_g', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc), kind='BUY', symbol='GOODSYM', currency='USD', quantity=Decimal('2'), price=Decimal('100'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='h_b', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc), kind='BUY', symbol='BADSYM', currency='USD', quantity=Decimal('1'), price=Decimal('50'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
        ])
        s.merge(db.Setting(key=f'ledger:{owner}', value={'n': 1}))

    # 1) fetch_prices=False preserves missing_price in symbol_reports
    enq_nf = client.post('/api/analytics/backfills', json={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD', 'fetch_prices': False,
    })
    assert enq_nf.status_code == 202, enq_nf.text
    nf_job_id = enq_nf.json()['id']
    assert research_jobs.run_research_job_once(job_id_filter=nf_job_id)
    nf_job = client.get(f'/api/research/jobs/{nf_job_id}').json()
    nf_reports = {r['symbol']: r for r in (nf_job['result_summary'].get('symbol_reports') or [])}
    assert nf_reports['GOODSYM']['status'] == 'missing_price'
    assert nf_reports['BADSYM']['status'] == 'missing_price'

    # 2) Multi-chunk (chunk_days=1): GOODSYM missing on 11-02, ok on 11-03 -> final status MUST stay missing_price!
    #    Meanwhile BADSYM raises upstream error -> GOODSYM's 11-03 bar MUST still be persisted!
    enq = client.post('/api/analytics/backfills', json={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD', 'chunk_days': 1, 'fetch_prices': True, 'force': True,
    })
    assert enq.status_code == 202, enq.text
    job_id = enq.json()['id']

    def _partial_fetch(spec, d_from, d_to):
        if spec.market_symbol == 'BADSYM':
            raise RuntimeError('upstream timeout for BADSYM')
        if d_from == date(2026, 11, 2):
            return []  # chunk 1 missing_price for GOODSYM
        return [_bar('US', 'GOODSYM', date(2026, 11, 3), '104', 'USD')]

    assert research_jobs.run_research_job_once(job_id_filter=job_id, fetch_bars_fn=_partial_fetch)
    job = client.get(f'/api/research/jobs/{job_id}').json()
    sym_reports = {r['symbol']: r for r in (job['result_summary'].get('symbol_reports') or [])}
    assert sym_reports['GOODSYM']['status'] == 'missing_price'  # NOT overwritten by chunk 2 ok!
    assert sym_reports['GOODSYM']['bars_fetched'] == 1
    assert sym_reports['BADSYM']['status'] == 'upstream_failed'
    with db.Session() as s:
        loaded = pe.load_best_price_bars_by_bj_day(s, 'US', 'GOODSYM', date(2026, 11, 2), date(2026, 11, 3))
        assert date(2026, 11, 3) in loaded and loaded[date(2026, 11, 3)].close_price == Decimal('104')

    # 3) Data Health & Todo Center endpoint + per-account isolation + strict statement verification + mixed action_items + mapping_review_needed
    empty_acct_id = str(uuid4())
    liq_acct_id = str(uuid4())
    liq_inst_id = str(uuid4())
    src_id = str(uuid4())
    pv_id = str(uuid4())
    from app.ingestion.models import ImportCommitGroup, ImportParseVersion, ImportSource
    with db.Session.begin() as s:
        s.add(db.Account(id=empty_acct_id, owner_id=owner, name='Empty USD', platform='ibkr', currency='USD'))
        s.add(db.Account(id=liq_acct_id, owner_id=owner, name='Liq USD', platform='ibkr', currency='USD'))
        b_liq = db.Batch(id=str(uuid4()), owner_id=owner, account_id=liq_acct_id, filename='liq.csv', sha256='5' * 64, storage_key='liq.csv', status='committed', version=2, payload={})
        s.add(b_liq)
        s.add(ImportSource(id=src_id, owner_id=owner, filename='stmt.csv', sha256='6' * 64, storage_key='stmt.csv', status='committed'))
        s.flush()
        s.add(ImportParseVersion(id=pv_id, owner_id=owner, source_id=src_id, version_no=1))
        s.flush()
        s.add(db.Instrument(id=liq_inst_id, owner_id=owner, account_id=liq_acct_id, symbol='OLD', currency='USD', asset_type='stock', market='US', provider_symbol='OLD-1', enabled=1))
        # Seed `BRK B` -> `BRK-B` and settle a daily close on 2026-11-02, THEN remap `BRK B` -> `BRK-X`
        # so daily_close has symbol='BRK-B' & account_raw_symbols=[{acct_id, 'BRK B'}] -> triggers mapping_review_needed!
        brk_inst_id = str(uuid4())
        s.add(db.Instrument(id=brk_inst_id, owner_id=owner, account_id=acct_id, symbol='BRK B', currency='USD', asset_type='stock', market='US', provider_symbol='BRK-B', enabled=1, mapping_revision=0))
        s.add(db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='h_brk', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc), kind='BUY', symbol='BRK B', currency='USD', quantity=Decimal('1'), price=Decimal('400'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}))
        pe.persist_price_bars(s, [_bar('US', 'BRK-B', date(2026, 11, 2), '405', 'USD')])
        # Bought & fully sold in October (liquidated BEFORE 2026-11-01!)
        s.add_all([
            db.Event(id=str(uuid4()), owner_id=owner, account_id=liq_acct_id, batch_id=b_liq.id, source_id='lq_b', occurred_at=datetime(2026, 10, 5, 15, 0, tzinfo=timezone.utc), kind='BUY', symbol='OLD', currency='USD', quantity=Decimal('1'), price=Decimal('10'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            db.Event(id=str(uuid4()), owner_id=owner, account_id=liq_acct_id, batch_id=b_liq.id, source_id='lq_s', occurred_at=datetime(2026, 10, 10, 15, 0, tzinfo=timezone.utc), kind='SELL', symbol='OLD', currency='USD', quantity=Decimal('1'), price=Decimal('12'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # Unmapped spaced symbol on acct_id so same day has BOTH missing_mapping AND missing_price!
            db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=b1.id, source_id='h_unm', occurred_at=datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc), kind='BUY', symbol='UNMAP X', currency='USD', quantity=Decimal('1'), price=Decimal('20'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}),
            # Commit group with cash_reconciled=True but MISSING positions_reconciled -> MUST NOT count as verified!
            ImportCommitGroup(id=str(uuid4()), owner_id=owner, source_id=src_id, parse_version_id=pv_id, idempotency_key=str(uuid4()), account_id=acct_id, write_mode='ledger', status='committed', summary={'statement_from': '2026-11-01', 'statement_to': '2026-11-10', 'cash_reconciled': True}),
        ])

    # Settle 2026-11-02 with BRK B -> BRK-B, then remap BRK B -> BRK-X!
    enq_brk = client.post('/api/analytics/backfills', json={
        'from': '2026-11-02', 'to': '2026-11-02', 'currency': 'USD', 'fetch_prices': False, 'force': True,
    })
    assert enq_brk.status_code == 202, enq_brk.text
    assert research_jobs.run_research_job_once(job_id_filter=enq_brk.json()['id'])
    with db.Session.begin() as s:
        bi = s.get(db.Instrument, brk_inst_id)
        bi.provider_symbol = 'BRK-X'
        bi.mapping_revision = 1

    # Unrelated liquidated symbol `OLD` MUST NOT appear in November `symbol_diagnostics`,
    # MUST NOT be fetched during November backfill, AND mutating it MUST NOT change November `mapping_digest`!
    prev_before = client.post('/api/analytics/backfills/preview', json={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD', 'include_trial': True,
    }).json()
    assert all(sd['symbol'] != 'OLD' for sd in prev_before['symbol_diagnostics'])
    # Mixed same-day missing_mapping (`UNMAP X`) + missing_price (`GOODSYM`/`BADSYM`) MUST emit TWO separate action_items!
    act_types = {a['issue_type'] for a in prev_before['action_items']}
    assert 'missing_mapping' in act_types
    assert 'missing_price' in act_types
    with db.Session.begin() as s:
        s.get(db.Instrument, liq_inst_id).provider_symbol = 'OLD-2'
    prev_after = client.post('/api/analytics/backfills/preview', json={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD', 'include_trial': True,
    }).json()
    assert prev_after['mapping_digest'] == prev_before['mapping_digest']

    dh = client.get('/api/analytics/data-health', params={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD',
    })
    assert dh.status_code == 200, dh.text
    body = dh.json()
    assert body['currency'] == 'USD'
    rows_by_id = {r['account_id']: r for r in body['rows']}
    # Empty account & liquidated account distinguished cleanly (never 'complete' or 'missing'!)
    assert rows_by_id[empty_acct_id]['price_coverage_status'] == 'empty'
    assert rows_by_id[liq_acct_id]['price_coverage_status'] == 'liquidated'
    row = rows_by_id[acct_id]
    # Missing positions_reconciled -> MUST stay honest unknown!
    assert row['statement_period_status'] == 'unknown'
    assert row['statement_verified_until'] is None
    assert row['price_coverage_status'] in {'missing', 'partial'}
    assert 'UNMAP X' in row['unmapped_symbols']
    assert len(row['actions']) >= 1
    assert any(i['code'] == 'statement_period_unverified' for i in row['issues'])
    assert any(i['code'] == 'missing_mapping' for i in row['issues'])
    assert any(i['code'] == 'missing_price' for i in row['issues'])
    # Existing daily doc settled `BRK B` under `BRK-B` vs updated `BRK-X` -> mapping_review_needed with `BRK B` & 2026-11-02!
    mr_issue = next((i for i in row['issues'] if i['code'] == 'mapping_review_needed'), None)
    assert mr_issue is not None
    assert 'BRK B' in mr_issue['symbols']
    assert mr_issue['date_from'] == '2026-11-02'

    # 4) Gapped verified statements (11-01..11-03 + 11-07..11-10 for 11-01..11-10) MUST be `partial`
    #    with continuous `verified_until='2026-11-03'` (NEVER 'verified' or '2026-11-10'!)
    gap_acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=gap_acct_id, owner_id=owner, name='GapStmt USD', platform='ibkr', currency='USD'))
        b_gap = db.Batch(id=str(uuid4()), owner_id=owner, account_id=gap_acct_id, filename='gap.csv', sha256='7' * 64, storage_key='gap.csv', status='committed', version=2, payload={})
        s.add(b_gap)
        s.flush()
        s.add(db.Event(id=str(uuid4()), owner_id=owner, account_id=gap_acct_id, batch_id=b_gap.id, source_id='g_o', occurred_at=datetime(2026, 11, 1, 14, 0, tzinfo=timezone.utc), kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('500'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={}))
        s.add_all([
            ImportCommitGroup(id=str(uuid4()), owner_id=owner, source_id=src_id, parse_version_id=pv_id, idempotency_key=str(uuid4()), account_id=gap_acct_id, write_mode='ledger', status='committed', summary={'statement_from': '2026-11-01', 'statement_to': '2026-11-03', 'cash_reconciled': True, 'positions_reconciled': True}),
            ImportCommitGroup(id=str(uuid4()), owner_id=owner, source_id=src_id, parse_version_id=pv_id, idempotency_key=str(uuid4()), account_id=gap_acct_id, write_mode='ledger', status='committed', summary={'statement_from': '2026-11-07', 'statement_to': '2026-11-10', 'cash_reconciled': True, 'positions_reconciled': True}),
        ])
    dh_gap = client.get('/api/analytics/data-health', params={
        'from': '2026-11-01', 'to': '2026-11-10', 'currency': 'USD',
    }).json()
    gap_row = next(r for r in dh_gap['rows'] if r['account_id'] == gap_acct_id)
    assert gap_row['statement_period_status'] == 'partial'
    assert gap_row['statement_verified_until'] == '2026-11-03'
    assert any(i['code'] == 'statement_period_unverified' and '断档' in i['title'] for i in gap_row['issues'])

    # 5) Backfill job for November MUST NOT fetch liquidated `OLD-2`!
    enq_nov = client.post('/api/analytics/backfills', json={
        'from': '2026-11-02', 'to': '2026-11-03', 'currency': 'USD', 'fetch_prices': True, 'force': True,
    })
    assert enq_nov.status_code == 202, enq_nov.text
    nov_fetched: list[str] = []
    assert research_jobs.run_research_job_once(
        job_id_filter=enq_nov.json()['id'],
        fetch_bars_fn=lambda sp, f, t: (nov_fetched.append(sp.market_symbol) or []),
    )
    assert 'OLD-2' not in nov_fetched and 'OLD' not in nov_fetched
