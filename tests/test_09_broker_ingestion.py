"""Step 09.1-09.3 isolated regression tests (synthetic IBKR CSV & moomoo PDF only, ZERO real/private data):
- 09.1: Unified BrokerStatement normalization for IBKR Activity CSV (statement_period + opening/closing_positions)
  and moomoo English PDF (`closing_balances` securities -> `closing_positions`, `cash_changes` -> cash
  opening/closing + movements, preserving reconciliation_issues & FX exchange hard blocks).
- 09.2: Separate cash & securities position reconciliation (cash OK + position mismatch -> blocked!;
  missing opening positions on empty account -> unverifiable, NEVER fabricated 0!),
  unreconciled FX exchange blocked, `record_only` -> `ledger` promotion with strict 1-to-1 dedup,
  retract restoration (never resurrecting user-retracted `record_only`), and multi-fill ambiguity safety.
- 09.3: Statement period metadata in `ImportCommitGroup.summary` & receipt, continuous account coverage
  (`GET /api/ingestion/accounts/{account_id}/coverage`), zero-trade verified month commit (no fake trades),
  back-filling earlier month without later-month cash pollution, and retract rolling back verified cutoff.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path
import sys
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import db, main, pnl_calendar, position_events  # noqa: E402
from app.ingestion.broker_statement import adapt_moomoo_pdf_bundle  # noqa: E402


@pytest.fixture
def env_09(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', owner)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: date(2027, 1, 15))
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    return client, owner


def _make_ibkr_nov_trade_only_csv() -> bytes:
    """Synthetic mid-month trade-only CSV for `record_only` observation (different sha256 from full monthly statement)."""
    lines = [
        'Statement,Header,Field Name,Field Value',
        'Statement,Data,BrokerName,Interactive Brokers',
        'Statement,Data,Title,Trade Confirmation',
        'Account Information,Header,Field Name,Field Value',
        'Account Information,Data,Account,U9999999',
        'Account Information,Data,Base Currency,USD',
        'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code',
        'Trades,Data,Order,Stocks,USD,SYNTH,"2026-11-10, 10:30:00",2,400,-800,-1,O',
    ]
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _make_ibkr_nov_csv(
    *,
    closing_qty: str = '2',
    closing_cash: str = '4199',
    include_mtm_prior: bool = True,
    prior_qty: str = '0',
) -> bytes:
    """Synthetic IBKR Activity Statement CSV for Nov 2026:
    Opening cash 5000 USD, BUY 2 SYNTH @ 400 with commission -1 -> Closing cash 4199 USD, Open Position SYNTH=2.
    """
    lines = [
        'Statement,Header,Field Name,Field Value',
        'Statement,Data,BrokerName,Interactive Brokers',
        'Statement,Data,Title,Activity Statement',
        'Statement,Data,Period,"November 1, 2026 - November 30, 2026 EST"',
        'Account Information,Header,Field Name,Field Value',
        'Account Information,Data,Account,U9999999',
        'Account Information,Data,Base Currency,USD',
        'Cash Report,Header,Currency Summary,Currency,Total',
        'Cash Report,Data,Starting Cash,USD,5000',
        f'Cash Report,Data,Ending Cash,USD,{closing_cash}',
        'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code',
        'Trades,Data,Order,Stocks,USD,SYNTH,"2026-11-10, 10:30:00",2,400,-800,-1,O',
        'Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Close Price,Value',
        f'Open Positions,Data,Summary,Stocks,USD,SYNTH,{closing_qty},410,820',
    ]
    if include_mtm_prior:
        lines.extend([
            'Mark-to-Market Performance Summary,Header,Asset Category,Symbol,Prior Quantity,Current Quantity,Prior Price,Current Price',
            f'Mark-to-Market Performance Summary,Data,Stocks,SYNTH,{prior_qty},{closing_qty},0,410',
        ])
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _make_ibkr_oct_csv() -> bytes:
    """Synthetic IBKR Activity Statement CSV for Oct 2026 (earlier month back-fill test):
    Starting cash 4000 USD, Deposit 1000 USD -> Ending cash 5000 USD, 0 shares.
    """
    lines = [
        'Statement,Header,Field Name,Field Value',
        'Statement,Data,BrokerName,Interactive Brokers',
        'Statement,Data,Title,Activity Statement',
        'Statement,Data,Period,"October 1, 2026 - October 31, 2026"',
        'Account Information,Header,Field Name,Field Value',
        'Account Information,Data,Account,U9999999',
        'Account Information,Data,Base Currency,USD',
        'Cash Report,Header,Currency Summary,Currency,Total',
        'Cash Report,Data,Starting Cash,USD,4000',
        'Cash Report,Data,Ending Cash,USD,5000',
        'Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount',
        'Deposits & Withdrawals,Data,USD,2026-10-15,Wire In,1000',
        'Mark-to-Market Performance Summary,Header,Asset Category,Symbol,Prior Quantity,Current Quantity,Prior Price,Current Price',
        'Mark-to-Market Performance Summary,Data,Stocks,SYNTH,0,0,0,0',
    ]
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _make_ibkr_dec_zero_trade_csv() -> bytes:
    """Synthetic IBKR Activity Statement CSV for Dec 2026 with ZERO trades & verified balances."""
    lines = [
        'Statement,Header,Field Name,Field Value',
        'Statement,Data,BrokerName,Interactive Brokers',
        'Statement,Data,Title,Activity Statement',
        'Statement,Data,Period,"December 1, 2026 - December 31, 2026"',
        'Account Information,Header,Field Name,Field Value',
        'Account Information,Data,Account,U9999999',
        'Account Information,Data,Base Currency,USD',
        'Cash Report,Header,Currency Summary,Currency,Total',
        'Cash Report,Data,Starting Cash,USD,4199',
        'Cash Report,Data,Ending Cash,USD,4199',
        'Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Close Price,Value',
        'Open Positions,Data,Summary,Stocks,USD,SYNTH,2,415,830',
        'Mark-to-Market Performance Summary,Header,Asset Category,Symbol,Prior Quantity,Current Quantity,Prior Price,Current Price',
        'Mark-to-Market Performance Summary,Data,Stocks,SYNTH,2,2,410,415',
    ]
    return ('\n'.join(lines) + '\n').encode('utf-8')


def test_09_1_2_3_ibkr_full_cycle_zero_trade_reupload_record_only_promote_and_retract(env_09):
    client, owner = env_09
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR USD', platform='ibkr', currency='USD'))

    # 1) First upload & commit the EXACT SAME Nov CSV as `record_only` (mid-month / initial observation)
    #    Then re-upload the EXACT SAME bytes to promote to strict `ledger` while preserving the original record_only source!
    up_ro = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_nov_ro.csv', _make_ibkr_nov_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert up_ro.status_code == 200, up_ro.text
    src_ro = up_ro.json()['id']
    rev_ro = client.put(f'/api/ingestion/sources/{src_ro}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'record_only',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
    })
    assert rev_ro.status_code == 200, rev_ro.text
    d_ro = rev_ro.json()
    com_ro = client.post(f'/api/ingestion/sources/{src_ro}/commit', json={
        'version_no': d_ro['latest_version_no'],
        'preview_digest': d_ro['preview_digest'],
        'idempotency_key': f'ro-{uuid4()}',
    })
    assert com_ro.status_code == 200, com_ro.text
    with db.Session() as s:
        ro_acts = [a for a in position_events.load_position_actions(s, owner) if a.get('record_only') and not a.get('reverted')]
        assert len(ro_acts) == 1

    # 2) Upload full IBKR Nov CSV & promote to strict `ledger` (with seed_opening_cash on empty ledger!)
    up_nov = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_nov.csv', _make_ibkr_nov_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert up_nov.status_code == 200, up_nov.text
    src_nov = up_nov.json()['id']
    assert src_nov != src_ro
    rev_nov = client.put(f'/api/ingestion/sources/{src_nov}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'seed_opening_cash': True,
    })
    assert rev_nov.status_code == 200, rev_nov.text
    d_nov = rev_nov.json()
    assert d_nov['verdict'] in {'pass', 'review'}, d_nov['hard_blocks']
    assert d_nov['balance_checks']['reconciled'] is True
    assert d_nov['balance_checks']['positions_reconciled'] is True

    com_nov = client.post(f'/api/ingestion/sources/{src_nov}/commit', json={
        'version_no': d_nov['latest_version_no'],
        'preview_digest': d_nov['preview_digest'],
        'idempotency_key': f'nov-{uuid4()}',
    })
    assert com_nov.status_code == 200, com_nov.text
    grp_nov = com_nov.json()['commit_group_id']

    # Verify record_only action was promoted/superseded (single-count!)
    with db.Session() as s:
        ro_acts_after = [a for a in position_events.load_position_actions(s, owner) if a.get('record_only') and not a.get('reverted')]
        assert len(ro_acts_after) == 0

    # Verify receipt has 09.3 statement_period metadata & jumps to 2026-11
    rec_nov = client.get(f'/api/agent/reviews/imports/{grp_nov}').json()
    assert rec_nov['statement_period']['statement_from'] == '2026-11-01'
    assert rec_nov['statement_period']['statement_to'] == '2026-11-30'
    assert rec_nov['statement_period']['cash_reconciled'] is True
    assert rec_nov['statement_period']['positions_reconciled'] is True
    assert rec_nov['statement_period']['promoted_record_only_count'] == 1
    assert rec_nov['actions']['default_month'] == '2026-11'

    # 3) Zero-trade Dec 2026 statement with formal verified balances commits cleanly without fabricating trades!
    up_dec = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_dec_zero.csv', _make_ibkr_dec_zero_trade_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert up_dec.status_code == 200, up_dec.text
    src_dec = up_dec.json()['id']
    rev_dec = client.put(f'/api/ingestion/sources/{src_dec}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
    })
    assert rev_dec.status_code == 200, rev_dec.text
    d_dec = rev_dec.json()
    assert d_dec['balance_checks']['zero_trade_verified'] is True
    assert d_dec['verdict'] in {'pass', 'review'}, d_dec['hard_blocks']

    com_dec = client.post(f'/api/ingestion/sources/{src_dec}/commit', json={
        'version_no': d_dec['latest_version_no'],
        'preview_digest': d_dec['preview_digest'],
        'idempotency_key': f'dec-{uuid4()}',
    })
    assert com_dec.status_code == 200, com_dec.text
    assert com_dec.json()['committed_count'] == 0
    assert com_dec.json()['zero_trade_verified'] is True
    grp_dec = com_dec.json()['commit_group_id']

    # Continuous coverage extends cleanly through 2026-12-31!
    cov1 = client.get(f'/api/ingestion/accounts/{acct_id}/coverage', params={'currency': 'USD'}).json()
    assert cov1['latest_verifiable_opening'] == '2026-11-01'
    assert cov1['statement_verified_until'] == '2026-12-31'
    assert cov1['has_gaps'] is False
    assert '待次月初补齐' in cov1['current_month_note']

    # 4) Retract Dec then Nov -> coverage rolls back & original `record_only` action is RESTORED!
    assert client.post(f'/api/ingestion/commit-groups/{grp_dec}/retract').status_code == 200
    cov2 = client.get(f'/api/ingestion/accounts/{acct_id}/coverage', params={'currency': 'USD'}).json()
    assert cov2['statement_verified_until'] == '2026-11-30'

    assert client.post(f'/api/ingestion/commit-groups/{grp_nov}/retract').status_code == 200
    cov3 = client.get(f'/api/ingestion/accounts/{acct_id}/coverage', params={'currency': 'USD'}).json()
    assert cov3['statement_verified_until'] is None
    with db.Session() as s:
        ro_restored = [a for a in position_events.load_position_actions(s, owner) if a.get('record_only') and not a.get('reverted')]
        assert len(ro_restored) == 1


def test_09_1_2_position_mismatch_missing_opening_and_moomoo_pdf_adapter(env_09):
    client, owner = env_09
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='PosCheck USD', platform='ibkr', currency='USD'))

    # 1) Cash reconciled (5000 - 801 = 4199) BUT Open Positions says 3 shares instead of 2 -> MUST block!
    up_bad = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_pos_bad.csv', _make_ibkr_nov_csv(closing_qty='3', closing_cash='4199'), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert up_bad.status_code == 200
    src_bad = up_bad.json()['id']
    rev_bad = client.put(f'/api/ingestion/sources/{src_bad}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'seed_opening_cash': True,
    })
    assert rev_bad.status_code == 200
    d_bad = rev_bad.json()
    assert d_bad['balance_checks']['reconciled'] is True  # Cash IS reconciled
    assert d_bad['balance_checks']['positions_reconciled'] is False  # Positions mismatch!
    assert d_bad['verdict'] == 'blocked'
    assert any(b['code'] == 'position_mismatch' for b in d_bad['hard_blocks'])

    # 2) Missing opening positions on empty account (no MTM Prior Quantity & no prior ledger) -> NEVER fabricate 0!
    up_no_op = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_no_op.csv', _make_ibkr_nov_csv(include_mtm_prior=False), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert up_no_op.status_code == 200
    src_no_op = up_no_op.json()['id']
    rev_no_op = client.put(f'/api/ingestion/sources/{src_no_op}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'seed_opening_cash': True,
    })
    assert rev_no_op.status_code == 200
    d_no_op = rev_no_op.json()
    assert d_no_op['balance_checks']['positions_reconciled'] is False
    assert d_no_op['balance_checks']['positions']['status'] == 'unverifiable'

    # 3) moomoo PDF adapter: securities `closing_balances` -> `closing_positions`, `cash_changes` -> cash + movements,
    #    unknown currency marked UNKNOWN (never silently bound to USD), and `has_fx_exchange=True` hard-blocks!
    synth_moomoo_payload = {
        'rows': [{
            'source_id': 'mm_t1',
            'occurred_at': '2026-11-12T15:00:00+00:00',
            'kind': 'BUY',
            'symbol': 'AAPL',
            'currency': 'USD',
            'quantity': '2',
            'price': '200',
            'fee': '1.5',
            'fee_currency': 'USD',
            'evidence': {'page': 2, 'has_explicit_tz': True, 'raw_occurred_at': '2026/11/12 10:00:00 EST'},
        }],
        'closing_balances': {'AAPL': '2', 'MYSTERY': '5'},
        'cash_changes': {
            'found': True,
            'reconciled': True,
            'has_fx_exchange': True,
            'currencies': {'USD': {'starting_cash': '1000', 'ending_cash': '1098.5'}},
            'movements': [{
                'currency': 'USD',
                'kind': 'DEPOSIT',
                'raw_type': 'Deposit',
                'amount': '500',
                'raw_occurred_at': '2026/11/05 09:00:00',
                'comment': 'Wire In',
                'page': 3,
            }],
        },
        'reconciliation_issues': [],
        'statement_summary': {
            'parser': 'moomoo_english_pdf',
            'base_currency': 'USD',
            'statement_period': '2026/11',
            'reconciled': True,
            'equivalent_subtotals_ignored_count': 1,
        },
        'notes': [],
    }
    adapted = adapt_moomoo_pdf_bundle(synth_moomoo_payload, tz_spec='America/New_York')
    assert adapted['opening_balances'] == {'USD': '1000'}
    assert adapted['closing_balances'] == {'USD': '1098.5'}
    assert adapted['closing_positions']['USD'] == {'AAPL': '2'}
    assert adapted['closing_positions']['UNKNOWN'] == {'MYSTERY': '5'}
    assert adapted['statement_period']['statement_from'] == '2026-11-01'
    assert adapted['statement_period']['statement_to'] == '2026-11-30'
    assert any(r['kind'] == 'DEPOSIT' and r['trade_currency'] == 'USD' for r in adapted['rows'])
    assert any(b['code'] == 'unreconciled_fx_exchange' for b in adapted['metadata_summary']['extractor_hard_blocks'])
    assert adapted['l1_certified'] is False


def test_09_2_3_user_retracted_record_only_not_resurrected_and_backfill_earlier_month(env_09):
    client, owner = env_09
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Backfill USD', platform='ibkr', currency='USD'))

    # 1) User commits record_only, then commits ledger (which supersedes record_only),
    #    then user explicitly retracts the original record_only commit group, then retracts ledger ->
    #    the user-retracted record_only MUST NOT be resurrected!
    up_ro = client.post(
        '/api/ingestion/sources',
        files={'file': ('ro2.csv', _make_ibkr_nov_trade_only_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    src_ro = up_ro.json()['id']
    d_ro = client.put(f'/api/ingestion/sources/{src_ro}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'record_only',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
    }).json()
    grp_ro = client.post(f'/api/ingestion/sources/{src_ro}/commit', json={
        'version_no': d_ro['latest_version_no'],
        'preview_digest': d_ro['preview_digest'],
        'idempotency_key': f'ro2-{uuid4()}',
    }).json()['commit_group_id']

    up_nov = client.post(
        '/api/ingestion/sources',
        files={'file': ('nov2.csv', _make_ibkr_nov_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    src_nov = up_nov.json()['id']
    d_nov = client.put(f'/api/ingestion/sources/{src_nov}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'seed_opening_cash': True,
    }).json()
    grp_nov = client.post(f'/api/ingestion/sources/{src_nov}/commit', json={
        'version_no': d_nov['latest_version_no'],
        'preview_digest': d_nov['preview_digest'],
        'idempotency_key': f'nov2-{uuid4()}',
    }).json()['commit_group_id']

    assert client.post(f'/api/ingestion/commit-groups/{grp_ro}/retract').status_code == 200
    assert client.post(f'/api/ingestion/commit-groups/{grp_nov}/retract').status_code == 200
    with db.Session() as s:
        active_ro = [a for a in position_events.load_position_actions(s, owner) if a.get('record_only') and not a.get('reverted')]
        assert len(active_ro) == 0

    # 2) Back-filling Oct 2026 AFTER Nov 2026 is already committed with an OPENING baseline:
    #    MUST block inserting a second OPENING baseline (`duplicate_opening_baseline`) so cash is NEVER double-counted!
    up_nov_b = client.post(
        '/api/ingestion/sources',
        files={'file': ('nov_b.csv', _make_ibkr_nov_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    src_nov_b = up_nov_b.json()['id']
    d_nov_b = client.put(f'/api/ingestion/sources/{src_nov_b}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'seed_opening_cash': True,
    }).json()
    assert client.post(f'/api/ingestion/sources/{src_nov_b}/commit', json={
        'version_no': d_nov_b['latest_version_no'],
        'preview_digest': d_nov_b['preview_digest'],
        'idempotency_key': f'novb-{uuid4()}',
    }).status_code == 200

    up_oct = client.post(
        '/api/ingestion/sources',
        files={'file': ('oct_backfill.csv', _make_ibkr_oct_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    src_oct = up_oct.json()['id']
    # Requesting seed_opening_cash=True when a later month already has active ledger events is immediately rejected (422)!
    resp_oct_seed = client.put(f'/api/ingestion/sources/{src_oct}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'seed_opening_cash': True,
    })
    assert resp_oct_seed.status_code == 422, resp_oct_seed.text
    # Reviewing without seed_opening_cash is blocked by strict_opening_mismatch (cannot commit a second baseline)
    resp_oct = client.put(f'/api/ingestion/sources/{src_oct}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
    })
    assert resp_oct.status_code == 200, resp_oct.text
    d_oct = resp_oct.json()
    assert d_oct['verdict'] == 'blocked'
    com_oct = client.post(f'/api/ingestion/sources/{src_oct}/commit', json={
        'version_no': d_oct['latest_version_no'],
        'preview_digest': d_oct['preview_digest'],
        'idempotency_key': f'oct-{uuid4()}',
    })
    assert com_oct.status_code == 422
    # Verify only 1 OPENING event exists (no double-counted opening cash!)
    with db.Session() as s:
        openings = s.query(db.Event).filter_by(owner_id=owner, account_id=acct_id, active=1, kind='OPENING').all()
        assert len(openings) == 1


def _make_ibkr_nov_broken_open_csv() -> bytes:
    """Synthetic Nov 2026 CSV with Starting Cash 4900 (breaks continuity with Oct Ending Cash 5000)."""
    lines = [
        'Statement,Header,Field Name,Field Value',
        'Statement,Data,BrokerName,Interactive Brokers',
        'Statement,Data,Title,Activity Statement',
        'Statement,Data,Period,"November 1, 2026 - November 30, 2026"',
        'Account Information,Header,Field Name,Field Value',
        'Account Information,Data,Account,U9999999',
        'Account Information,Data,Base Currency,USD',
        'Cash Report,Header,Currency Summary,Currency,Total',
        'Cash Report,Data,Starting Cash,USD,4900',
        'Cash Report,Data,Ending Cash,USD,4099',
        'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code',
        'Trades,Data,Order,Stocks,USD,SYNTH,"2026-11-10, 10:30:00",2,400,-800,-1,O',
        'Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Close Price,Value',
        'Open Positions,Data,Summary,Stocks,USD,SYNTH,2,410,820',
        'Mark-to-Market Performance Summary,Header,Asset Category,Symbol,Prior Quantity,Current Quantity,Prior Price,Current Price',
        'Mark-to-Market Performance Summary,Data,Stocks,SYNTH,0,2,0,410',
    ]
    return ('\n'.join(lines) + '\n').encode('utf-8')


def test_09_4_multi_month_out_of_order_gaps_duplicates_breaks_and_retract_middle(env_09):
    client, owner = env_09
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='MultiMonth USD', platform='ibkr', currency='USD'))

    # Upload 3 months OUT OF ORDER: Dec, Oct, Nov
    src_dec = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_dec.csv', _make_ibkr_dec_zero_trade_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    src_oct = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_oct.csv', _make_ibkr_oct_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    src_nov = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_nov.csv', _make_ibkr_nov_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']

    # 1) Multi-month preview sorts into [Oct, Nov, Dec] and checks draft cross-month continuity
    #    (`chain_continuous=True`), while `continuous_verified` MUST remain False until all months are
    #    actually committed as reconciled `ledger`!
    mm_ok = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': acct_id,
        'source_ids': [src_dec, src_oct, src_nov],
        'currency': 'USD',
    })
    assert mm_ok.status_code == 200, mm_ok.text
    d_ok = mm_ok.json()
    assert d_ok['chain_continuous'] is True, d_ok['issues']
    assert d_ok['all_months_verified'] is False
    assert d_ok['continuous_verified'] is False
    assert d_ok['range_from'] == '2026-10-01'
    assert d_ok['range_to'] == '2026-12-31'
    assert [it['source_id'] for it in d_ok['ordered_items']] == [src_oct, src_nov, src_dec]
    assert len(d_ok['transitions']) == 2
    assert all(t['date_contiguous'] and t['cash_continuous'] and t['positions_continuous'] for t in d_ok['transitions'])

    # Wrong currency / wrong platform account MUST NOT show continuous!
    other_acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=other_acct_id, owner_id=owner, name='moomoo HKD', platform='moomoo', currency='HKD'))
    mm_wrong = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': other_acct_id,
        'source_ids': [src_oct, src_nov],
        'currency': 'HKD',
    }).json()
    assert mm_wrong['chain_continuous'] is False
    assert mm_wrong['continuous_verified'] is False
    assert any(i['code'] == 'currency_mismatch' for i in mm_wrong['issues'])
    assert any(i['code'] == 'platform_mismatch' for i in mm_wrong['issues'])

    # 2) Missing middle month (Oct + Dec only) -> continuous_verified=False, gap reported, Dec independently verifiable!
    mm_gap = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': acct_id,
        'source_ids': [src_dec, src_oct],
        'currency': 'USD',
    }).json()
    assert mm_gap['continuous_verified'] is False
    assert len(mm_gap['missing_gaps']) == 1
    assert mm_gap['missing_gaps'][0]['from'] == '2026-11-01'
    assert mm_gap['missing_gaps'][0]['to'] == '2026-11-30'
    dec_item = next(it for it in mm_gap['ordered_items'] if it['source_id'] == src_dec)
    assert dec_item['can_verify_independently'] is True

    # 3) Cross-month balance break (Oct ending 5000 vs Nov broken starting 4900) AND position break -> flagged!
    src_nov_bad = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_nov_bad.csv', _make_ibkr_nov_broken_open_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    mm_brk = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': acct_id,
        'source_ids': [src_oct, src_nov_bad],
        'currency': 'USD',
    }).json()
    assert mm_brk['continuous_verified'] is False
    assert any(i['code'] == 'cash_continuity_break' for i in mm_brk['issues'])

    src_nov_pos_brk = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_nov_pos_brk.csv', _make_ibkr_nov_csv(prior_qty='1', closing_qty='3'), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    mm_pos_brk = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': acct_id,
        'source_ids': [src_oct, src_nov_pos_brk],
        'currency': 'USD',
    }).json()
    assert mm_pos_brk['continuous_verified'] is False
    assert any(i['code'] == 'position_continuity_break' for i in mm_pos_brk['issues'])

    # 4) Same-month duplicate in batch (Nov + Nov_bad both cover 2026-11) -> duplicate_periods flagged!
    mm_dup = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': acct_id,
        'source_ids': [src_nov, src_nov_bad],
        'currency': 'USD',
    }).json()
    assert mm_dup['continuous_verified'] is False
    assert len(mm_dup['duplicate_periods']) == 1

    # 5) Sequential commit in returned chronological order [Oct -> Nov -> Dec], then retract middle (Nov) ->
    #    coverage rolls back continuous cutoff to Oct 31 and exposes Nov gap!
    grp_ids: dict[str, str] = {}
    for idx, sid in enumerate([src_oct, src_nov, src_dec]):
        rev_body: dict = {
            'selected_account_id': acct_id,
            'selected_mode': 'ledger',
            'timezone_mode': 'manual_override',
            'timezone_spec': 'America/New_York',
            'timezone_confirmed': True,
            'confirm_date_only_cashflows': True,
        }
        if idx == 0:
            rev_body['seed_opening_cash'] = True
        r_rev = client.put(f'/api/ingestion/sources/{sid}/review', json=rev_body)
        assert r_rev.status_code == 200, r_rev.text
        dv = r_rev.json()
        assert dv['verdict'] in {'pass', 'review'}, dv['hard_blocks']
        r_com = client.post(f'/api/ingestion/sources/{sid}/commit', json={
            'version_no': dv['latest_version_no'],
            'preview_digest': dv['preview_digest'],
            'idempotency_key': f'mm-{idx}-{uuid4()}',
        })
        assert r_com.status_code == 200, r_com.text
        grp_ids[sid] = r_com.json()['commit_group_id']

    assert len(set(grp_ids.values())) == 3
    cov_full = client.get(f'/api/ingestion/accounts/{acct_id}/coverage', params={'currency': 'USD'}).json()
    assert cov_full['latest_verifiable_opening'] == '2026-10-01'
    assert cov_full['statement_verified_until'] == '2026-12-31'
    assert cov_full['has_gaps'] is False

    # Now ALL 3 months are committed as reconciled ledger -> `continuous_verified` becomes True!
    mm_verified = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': acct_id,
        'source_ids': [src_dec, src_oct, src_nov],
        'currency': 'USD',
    }).json()
    assert mm_verified['chain_continuous'] is True
    assert mm_verified['all_months_verified'] is True
    assert mm_verified['continuous_verified'] is True

    # Retract middle month (Nov): continuous verified cutoff rolls back to Oct 31, exposes Nov gap,
    # and multi-month preview immediately drops `continuous_verified` & `chain_continuous` to False!
    assert client.post(f'/api/ingestion/commit-groups/{grp_ids[src_nov]}/retract').status_code == 200
    cov_mid_retracted = client.get(f'/api/ingestion/accounts/{acct_id}/coverage', params={'currency': 'USD'}).json()
    assert cov_mid_retracted['statement_verified_until'] == '2026-10-31'
    assert cov_mid_retracted['has_gaps'] is True
    assert cov_mid_retracted['gaps'][0]['from'] == '2026-11-01'
    assert cov_mid_retracted['gaps'][0]['to'] == '2026-11-30'

    mm_after_retract = client.post('/api/ingestion/multi-month/preview', json={
        'account_id': acct_id,
        'source_ids': [src_dec, src_oct, src_nov],
        'currency': 'USD',
    }).json()
    assert mm_after_retract['continuous_verified'] is False
    assert mm_after_retract['chain_continuous'] is False


def _make_ibkr_nov_with_tid_csv(*, fee: str = '-1', extra_deposit: bool = False, closing_cash: str = '4199') -> bytes:
    """Synthetic IBKR Nov 2026 CSV with explicit TradeID for exact-dedup & fee-conflict tests."""
    lines = [
        'Statement,Header,Field Name,Field Value',
        'Statement,Data,BrokerName,Interactive Brokers',
        'Statement,Data,Title,Activity Statement',
        'Statement,Data,Period,"November 1, 2026 - November 30, 2026 EST"',
        'Account Information,Header,Field Name,Field Value',
        'Account Information,Data,Account,U9999999',
        'Account Information,Data,Base Currency,USD',
        'Cash Report,Header,Currency Summary,Currency,Total',
        'Cash Report,Data,Starting Cash,USD,5000',
        f'Cash Report,Data,Ending Cash,USD,{closing_cash}',
        'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code,TradeID',
        f'Trades,Data,Order,Stocks,USD,SYNTH,"2026-11-10, 10:30:00",2,400,-800,{fee},O,IB_T1',
    ]
    if extra_deposit:
        lines.extend([
            'Deposits & Withdrawals,Header,Currency,Settle Date,Description,Amount,Transaction ID',
            'Deposits & Withdrawals,Data,USD,2026-11-20,Wire Topup,500,IB_D1',
        ])
    lines.extend([
        'Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Close Price,Value',
        'Open Positions,Data,Summary,Stocks,USD,SYNTH,2,410,820',
        'Mark-to-Market Performance Summary,Header,Asset Category,Symbol,Prior Quantity,Current Quantity,Prior Price,Current Price',
        'Mark-to-Market Performance Summary,Data,Stocks,SYNTH,0,2,0,410',
    ])
    return ('\n'.join(lines) + '\n').encode('utf-8')


def test_09_2_ibkr_partial_overlap_supplemental_retract_order_and_fee_conflict(env_09):
    client, owner = env_09
    acct_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=acct_id, owner_id=owner, name='Overlap USD', platform='ibkr', currency='USD'))

    # 1) Commit initial Nov 2026 CSV (OPENING 5000 + BUY 2 SYNTH with TradeID=IB_T1)
    s1 = client.post(
        '/api/ingestion/sources',
        files={'file': ('nov_base.csv', _make_ibkr_nov_with_tid_csv(), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    d1 = client.put(f'/api/ingestion/sources/{s1}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'seed_opening_cash': True,
    }).json()
    c1 = client.post(f'/api/ingestion/sources/{s1}/commit', json={
        'version_no': d1['latest_version_no'],
        'preview_digest': d1['preview_digest'],
        'idempotency_key': f'ov1-{uuid4()}',
    })
    assert c1.status_code == 200, c1.text
    g1 = c1.json()['commit_group_id']

    # 2) Supplemental Nov CSV with same TradeID=IB_T1 + new Deposit +500:
    #    keeps existing OPENING + BUY once, writes ONLY the new Deposit (+500), cash reconciles to 4699!
    s2 = client.post(
        '/api/ingestion/sources',
        files={'file': ('nov_supp.csv', _make_ibkr_nov_with_tid_csv(extra_deposit=True, closing_cash='4699'), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    r2 = client.put(f'/api/ingestion/sources/{s2}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'confirm_date_only_cashflows': True,
    })
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert not d2['hard_blocks'], d2['hard_blocks']
    c2 = client.post(f'/api/ingestion/sources/{s2}/commit', json={
        'version_no': d2['latest_version_no'],
        'preview_digest': d2['preview_digest'],
        'idempotency_key': f'ov2-{uuid4()}',
    })
    assert c2.status_code == 200, c2.text
    assert c2.json()['committed_count'] == 1
    g2 = c2.json()['commit_group_id']

    with db.Session() as s:
        evs = s.query(db.Event).filter_by(owner_id=owner, account_id=acct_id, active=1).all()
        assert len([e for e in evs if e.kind == 'OPENING']) == 1
        assert len([e for e in evs if e.kind == 'BUY']) == 1
        assert len([e for e in evs if e.kind == 'DEPOSIT']) == 1

    # 3) Revised statement changing fee (-2 instead of -1) on same TradeID=IB_T1 MUST be `conflict`, NEVER `exact`!
    s_fee_chg = client.post(
        '/api/ingestion/sources',
        files={'file': ('nov_fee_chg.csv', _make_ibkr_nov_with_tid_csv(fee='-2', closing_cash='4198'), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    ).json()['id']
    d_fee = client.put(f'/api/ingestion/sources/{s_fee_chg}/review', json={
        'selected_account_id': acct_id,
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
    }).json()
    assert d_fee['verdict'] == 'blocked'
    assert any(r['duplicate_status'] == 'conflict' for r in d_fee['rows'])

    # 4) Retracting g1 BEFORE g2 MUST be blocked (409) so g2 cannot pretend to be a complete month!
    ret_early = client.post(f'/api/ingestion/commit-groups/{g1}/retract')
    assert ret_early.status_code == 409

    # 5) Retract g2 then g1 cleanly succeeds
    assert client.post(f'/api/ingestion/commit-groups/{g2}/retract').status_code == 200
    assert client.post(f'/api/ingestion/commit-groups/{g1}/retract').status_code == 200
