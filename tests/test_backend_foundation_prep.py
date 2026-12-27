"""Regression tests for backend foundation optimizations preparing Analytics, Review & Market Intel:
1. Strict ledger non-zero `Starting Cash` baseline seeding (`seed_opening_cash`) on empty/new accounts
   + duplicate `OPENING` rejection on accounts with existing ledger history.
2. Dividend & withholding tax payer attribution (`related_symbol`, `related_asset_key`, `sub_kind`)
   preserved end-to-end from IBKR CSV -> `Event.evidence` -> `v3.transactions` -> `trades_unified`
   with 100% B3 shadow-read parity.
3. Canonical `asset_key` alignment (`etf:` normalized to `stock:` matching `holding_view`/`news_desk`)
   and lightweight behavioral `intent_tag` end-to-end across `PositionActionInput` & ingestion commits.
4. `market_data.gateway` streaming cumulative size cap (`httpx.MockTransport` mid-stream abort).
5. `app.backup_service` standalone package import without `tests/` or `scripts/` on `sys.path`.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import db as app_db  # noqa: E402
from app import main as app_main  # noqa: E402
from app import position_events as pe  # noqa: E402
from app import trades_unified as tu  # noqa: E402
from app import v3_read_shadow as b3  # noqa: E402
from app.ingestion import routes as ing_routes  # noqa: E402
from app.market_data import gateway as gw  # noqa: E402


@pytest.fixture
def prep_env(tmp_path: Path):
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_prep_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    priv = tmp_path / 'private'
    priv.mkdir(parents=True, exist_ok=True)
    owner = 'prep_owner'
    tok = app_db.request_owner.set(owner)
    try:
        with TestSession.begin() as s:
            s.add(app_db.Account(id='ib_empty', owner_id=owner, name='IBKR Empty', platform='IBKR', currency='USD'))
        with (
            patch.object(app_main, 'Session', TestSession),
            patch.object(ing_routes, 'Session', TestSession),
            patch.object(pe, 'Session', TestSession),
            patch.object(app_main, 'PRIVATE', priv),
            patch.object(ing_routes, 'PRIVATE', priv),
            patch('app.local_mode.resolve_local_owner', return_value=owner),
            TestClient(app_main.app, base_url='http://127.0.0.1:8000', client=('127.0.0.1', 50000)) as client,
        ):
            yield client, TestSession, eng, owner
    finally:
        app_db.request_owner.reset(tok)
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()


def _sgov_statement():
    # Non-zero Starting Cash (1000.00 USD) + Stock BUY (-500 - 1.00) + ISIN Dividend (+4.20) + Withholding Tax (-0.63)
    # Ending Cash = 1000 - 501 + 4.20 - 0.63 = 502.57 USD
    ibkr_csv = '\n'.join([
        'Statement,Header,Field Name,Field Value',
        'Statement,Data,BrokerName,Interactive Brokers',
        'Statement,Data,Period,"November 1, 2026 - November 30, 2026 EST"',
        'Account Information,Header,Field Name,Field Value',
        'Account Information,Data,Account,U8888001',
        'Account Information,Data,Base Currency,USD',
        'Cash Report,Header,Currency Summary,Currency,Total',
        'Cash Report,Data,Starting Cash,USD,1000.00',
        'Cash Report,Data,Ending Cash,USD,502.57',
        'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code,TradeID',
        'Trades,Data,Order,ETFs,USD,SGOV,"2026-11-03, 09:35:00",5,100,-500,-1.00,O,T-SGOV-1',
        'Dividends,Header,Currency,Date,Description,Amount',
        'Dividends,Data,USD,2026-11-15,SGOV(US46436E7186) Cash Dividend USD 0.84 per Share (Ordinary Dividend),4.20',
        'Withholding Tax,Header,Currency,Date,Description,Amount,Code',
        'Withholding Tax,Data,USD,2026-11-15,SGOV(US46436E7186) Cash Dividend USD 0.84 per Share - US Tax,-0.63,',
    ])

    return ibkr_csv


def test_strict_ledger_nonzero_opening_seed_dividend_attribution_and_b3_parity(prep_env):
    client, S, eng, owner = prep_env
    ibkr_csv = _sgov_statement()
    r_up = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_nov.csv', ibkr_csv.encode('utf-8-sig'), 'text/csv')},
        data={'platform_hint': 'IBKR', 'currency_hint': 'USD'},
    )
    assert r_up.status_code == 200, r_up.text
    d0 = r_up.json()
    sid = d0['id']
    assert d0['balance_checks']['reconciled'] is True

    # Without `seed_opening_cash`, strict ledger blocks with `strict_opening_mismatch` (1000 != 0)
    r_blk = client.put(f'/api/ingestion/sources/{sid}/review', json={
        'selected_account_id': 'ib_empty',
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'confirm_date_only_cashflows': True,
    })
    assert r_blk.status_code == 200
    d_blk = r_blk.json()
    assert [b['code'] for b in d_blk['hard_blocks']] == ['strict_opening_mismatch']
    assert 'seed_opening_cash' in d_blk['hard_blocks'][0]['message']
    assert d_blk['impact_preview']['seed_currency'] == 'USD'
    assert client.put(f'/api/ingestion/sources/{sid}/review', json={
        'selected_mode': 'record_only', 'seed_opening_cash': True,
    }).status_code == 422

    # Enable `seed_opening_cash` + tag the SGOV buy row with `intent_tag='long_term'` -> 0 hard blocks!
    buy_row_idx = next(r['row_index'] for r in d_blk['rows'] if r['kind'] == 'BUY')
    r_ok = client.put(f'/api/ingestion/sources/{sid}/review', json={
        'selected_account_id': 'ib_empty',
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'confirm_date_only_cashflows': True,
        'seed_opening_cash': True,
        'row_edits': [{'row_index': buy_row_idx, 'intent_tag': 'long_term', 'reason': '长期底仓配置'}],
    })
    assert r_ok.status_code == 200, r_ok.text
    d_ok = r_ok.json()
    assert d_ok['hard_blocks'] == []
    assert d_ok['balance_checks']['reconciled'] is True
    # Total cash impact on empty account = +1000 opening - 501 buy + 4.20 div - 0.63 tax = +502.57!
    assert Decimal(d_ok['impact_preview']['cash_delta_by_currency']['USD']) == Decimal('502.57')
    assert Decimal(d_ok['impact_preview']['period_cash_delta_by_currency']['USD']) == Decimal('-497.43')
    assert Decimal(d_ok['impact_preview']['opening_seed_by_currency']['USD']) == 1000
    assert Decimal(d_ok['balance_checks']['currencies']['USD']['expected_closing']) == Decimal('502.57')
    repeat = client.put(f'/api/ingestion/sources/{sid}/review', json={'seed_opening_cash': True})
    assert repeat.status_code == 200
    assert sum(r['included'] and r['kind'] == 'OPENING' for r in repeat.json()['rows']) == 1
    assert client.post(f'/api/ingestion/sources/{sid}/commit', json={
        'version_no': d_ok['latest_version_no'], 'preview_digest': d_ok['preview_digest'],
        'idempotency_key': 'stale-opening-preview', 'mode': 'ledger',
    }).status_code == 409
    d_ok = repeat.json()

    r_com = client.post(f'/api/ingestion/sources/{sid}/commit', json={
        'version_no': d_ok['latest_version_no'],
        'preview_digest': d_ok['preview_digest'],
        'idempotency_key': 'idem-nonzero-opening-1',
        'mode': 'ledger',
    })
    assert r_com.status_code == 200, r_com.text
    assert r_com.json()['committed_count'] == 4  # OPENING + BUY + DIVIDEND + FEE(tax)

    # Verify account snapshot cash == 502.57, attribution metadata preserved, and B3 shadow parity == 0 diffs!
    with S() as s:
        snap = app_main.snapshot(s, 'ib_empty')
        assert Decimal(snap['cash']) == Decimal('502.57')

        legacy_trades = tu.collect_unified_trades(s, owner)
        v3_trades = b3.collect_unified_trades_v3(s, owner)
        assert len(legacy_trades) == 4 and len(v3_trades) == 4

        div_row = next(r for r in legacy_trades if r['raw_kind'].upper() == 'DIVIDEND')
        tax_row = next(r for r in legacy_trades if r['sub_kind'] == 'withholding_tax')
        buy_row = next(r for r in legacy_trades if r['action'] == 'buy')

        assert div_row['related_symbol'] == 'SGOV'
        assert div_row['related_asset_key'] == 'stock:US:USD:SGOV'
        assert div_row['sub_kind'] == 'dividend'
        assert 'Cash Dividend' in div_row['note']

        assert tax_row['related_symbol'] == 'SGOV'
        assert tax_row['related_asset_key'] == 'stock:US:USD:SGOV'
        assert Decimal(tax_row['quantity']) == Decimal('0.63')

        assert buy_row['intent_tag'] == 'long_term'
        assert buy_row['asset_key'] == 'stock:US:USD:SGOV'

        # Search by related_symbol ('SGOV') finds BUY + DIVIDEND + WITHHOLDING_TAX!
        found = tu.filter_and_summarize_unified_trades(legacy_trades, q='SGOV')
        assert found['total'] == 3
        sums = tu.filter_and_summarize_unified_trades(legacy_trades, page_size=1)['summary_by_currency']['USD']
        assert {k: Decimal(sums[k]) for k in ('fee_sum', 'dividend_sum', 'standalone_fee_sum', 'withholding_tax_sum')} == {
            'fee_sum': 1, 'dividend_sum': Decimal('4.2'),
            'standalone_fee_sum': Decimal('0.63'), 'withholding_tax_sum': Decimal('0.63'),
        }
        _verify_sgov_calendar(s, owner)

    shadow = b3.run_readonly_trades_shadow_check(eng, owner)
    assert shadow['ok'] is True and shadow['diff_count'] == 0

    # A second statement on the now non-empty account MUST reject `seed_opening_cash=True`!
    ibkr_dec = ibkr_csv.replace('November', 'December').replace('2026-11-', '2026-12-').replace('T-SGOV-1', 'T-SGOV-2')
    r_up2 = client.post(
        '/api/ingestion/sources',
        files={'file': ('ibkr_dec.csv', ibkr_dec.encode('utf-8-sig'), 'text/csv')},
    )
    sid2 = r_up2.json()['id']
    r_dup_seed = client.put(f'/api/ingestion/sources/{sid2}/review', json={
        'selected_account_id': 'ib_empty',
        'selected_mode': 'ledger',
        'timezone_mode': 'manual_override',
        'timezone_spec': 'America/New_York',
        'timezone_confirmed': True,
        'confirm_date_only_cashflows': True,
        'seed_opening_cash': True,
    })
    assert r_dup_seed.status_code == 422
    assert '已有历史账本流水' in r_dup_seed.json()['detail']



def test_opening_account_switch_and_concurrent_commit(prep_env):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    client, S, _, owner = prep_env
    with S.begin() as s:
        s.add(app_db.Account(id='second', owner_id=owner, name='Second', platform='IBKR', currency='USD'))
        pe.save_position_actions(s, owner, [{'id': 'previous', 'account_id': 'second',
                                             'action_type': 'buy_external', 'symbol': 'SGOV'}])
    options = dict(selected_mode='ledger', timezone_mode='manual_override', timezone_spec='America/New_York',
                   timezone_confirmed=True, confirm_date_only_cashflows=True, seed_opening_cash=True)
    requests = []
    for i in range(2):
        csv = _sgov_statement().replace('T-SGOV-1', f'T-SGOV-{i}')
        sid = client.post('/api/ingestion/sources', files={
            'file': (f'new{i}.csv', csv.encode(), 'text/csv'),
        }, data={'platform_hint': 'IBKR', 'currency_hint': 'USD'}).json()['id']
        url = f'/api/ingestion/sources/{sid}'
        review = client.put(url + '/review', json=dict(options, selected_account_id='ib_empty'))
        assert review.status_code == 200, review.text
        if not i:
            changed = client.put(url + '/review', json={'selected_account_id': 'second'}).json()
            assert not changed['impact_preview']['opening_seed_by_currency']
            assert 'seed_currency' not in changed['impact_preview']
            assert client.put(url + '/review', json=options).status_code == 422
            review = client.put(url + '/review', json=dict(options, selected_account_id='ib_empty'))
        d = review.json()
        assert not d['hard_blocks']
        requests.append((url + '/commit', dict(version_no=d['latest_version_no'], preview_digest=d['preview_digest'],
                                               mode='ledger', idempotency_key=f'opening-concurrent-{i}')))

    barrier = Barrier(2)
    def submit(args):
        barrier.wait(timeout=10)
        return client.post(args[0], json=args[1])

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(submit, requests))
    assert sum(r.status_code == 200 for r in replies) == 1
    assert all(r.status_code in {200, 409, 422} for r in replies)
    winner = next(i for i, r in enumerate(replies) if r.status_code == 200)
    url, body = requests[winner]
    assert client.post(url, json=body).json()['already_committed']
    gid = replies[winner].json()['commit_group_id']
    assert client.post(f'/api/ingestion/commit-groups/{gid}/retract').status_code == 200
    with S() as s:
        assert not list(s.scalars(select(app_db.Event).where(app_db.Event.active == 1)))
    other_url, _ = requests[1 - winner]
    d = client.put(other_url.replace('/commit', '/review'), json=options).json()
    assert not d['hard_blocks']
    retry = client.post(other_url, json=dict(version_no=d['latest_version_no'], preview_digest=d['preview_digest'],
                                              mode='ledger', idempotency_key='after-retraction'))
    assert retry.status_code == 200, retry.text
    with S() as s:
        assert Decimal(app_main.snapshot(s, 'ib_empty')['cash']) == Decimal('502.57')


def _verify_sgov_calendar(s, owner):
    from datetime import date, timedelta
    from app import pnl_calendar as cal
    from app.v3_models import DailyPnlRow

    # Move the tax to the next day in this rollback-only transaction.
    tax = s.scalar(select(app_db.Event).where(app_db.Event.kind == 'FEE'))
    tax.occurred_at += timedelta(days=1)
    s.add(app_db.Instrument(owner_id=owner, account_id='ib_empty', symbol='SGOV', currency='USD',
                            asset_type='etf', market='US', provider_symbol='SGOV'))
    s.flush()
    view = app_main.build_holding_view(s, app_main.portfolio_snapshot(s))
    bars = [(datetime(2026, 11, d, 23, tzinfo=cal.BJ_TZ), Decimal('100')) for d in range(1, 18)]
    with patch.object(cal, 'bj_today', return_value=date(2026, 11, 18)), patch.object(
        cal, 'fetch_yahoo_intraday', side_effect=AssertionError('network forbidden')
    ):
        for day, opening, closing, net in [
            (3, '1000', '499', '-1'), (15, '499', '503.20', '4.20'), (16, '503.20', '502.57', '-0.63'),
        ]:
            target = date(2026, 11, day)
            doc = cal.compute_and_store_day(s, owner, target, view, {}, {'SGOV': (bars, Decimal(100))}, force=True)['USD']
            assert Decimal(doc['cash_open']) == Decimal(opening)
            assert Decimal(doc['cash_close']) == Decimal(closing)
            assert Decimal(doc['net_flow']) == 0
            assert Decimal(doc['net_pnl']) == Decimal(net)
            assert s.get(DailyPnlRow, (owner, 'USD', target)).net_pnl == Decimal(net)
        assert Decimal(doc['closing_total']) == Decimal('1002.57')
        assert Decimal(doc['ledger_components']['withholding_tax']) == Decimal('0.63')
        view['groups'][0]['cash'] = '0'
        bad_day = date(2026, 11, 15)
        bad = cal.compute_and_store_day(s, owner, bad_day, view, {}, {'SGOV': (bars, Decimal(100))}, force=True)['USD']
        assert bad['cash_conflict'] and Decimal(bad['cash_open']) < 0
        assert bad['net_pnl'] is None and bad['status'] == 'partial'
        s.expire_all()
        assert s.get(DailyPnlRow, (owner, 'USD', bad_day)).net_pnl is None


def test_preview_attribution_and_duplicate_opening():
    from app.ingestion.verifier import compute_preview_digest, verify_parse_version, _currency_tolerance

    params = dict(source_id='s', version_no=1, selected_account_id='a', new_account_spec=None,
                  selected_mode='ledger', timezone_mode='auto', timezone_spec='UTC', timezone_confirmed=True)
    row = dict(row_index=1, role='trade', included=True, kind='OPENING', symbol='USD', trade_currency='USD',
               price='1', quantity='500', gross_amount='500', fee='0', fee_currency='USD', external_ref='a',
               occurred_at_utc=datetime(2026, 11, 1, tzinfo=timezone.utc), time_precision='datetime')
    baseline = compute_preview_digest(**params, rows_snapshot=[row])
    for patch_row in [{'fee_currency': 'EUR'}, {'raw_data': {'related_symbol': 'SGOV'}},
                      {'raw_data': {'sub_kind': 'dividend'}}, {'raw_data': {'intent_tag': 'dca'}}]:
        assert compute_preview_digest(**params, rows_snapshot=[{**row, **patch_row}]) != baseline
    verdict = verify_parse_version(**params, rows=[row, dict(row, row_index=2, external_ref='b')],
                                   account_candidates=[], extractor_layer='L1', l1_certified=True,
                                   existing_by_ref={}, existing_suspected_index={}, existing_account_cash=Decimal(0),
                                   selected_account_currency='USD', opening_balances={'USD': '1000'},
                                   closing_balances={'USD': '1000'})
    assert 'duplicate_opening_cash' in {b['code'] for b in verdict['hard_blocks']}
    assert [_currency_tolerance(c) for c in ('USD', 'JPY', 'USDT')] == [Decimal('.02'), 1, Decimal('.000001')]


def test_b3_keys_and_note_redaction():
    a = {'items': [{'asset_key': 'old', 'related_asset_key': 'x', 'note': 'secret-a'}]}
    b = {'items': [{'asset_key': 'new', 'related_asset_key': 'y', 'note': 'secret-b'}]}
    result = b3.compare_trades_responses(a, b)
    assert {d['field'] for d in result['diffs']} == {'asset_key', 'related_asset_key', 'note'}
    assert 'secret-' not in str(result)


def test_etf_asset_key_alignment_and_position_action_intent_tag(prep_env):
    _client, S, eng, owner = prep_env
    # `etf:` raw_key and `asset_type='etf'` both normalize to `stock:` matching `holding_view` & `news_desk`
    assert tu._canonical_asset_key(symbol='VOO', currency='USD', market='US', asset_type='etf') == 'stock:US:USD:VOO'
    assert tu._canonical_asset_key(raw_key='etf:US:USD:QQQM', symbol='QQQM', currency='USD') == 'stock:US:USD:QQQM'

    with S.begin() as s:
        doc = pe.record_position_action(
            s,
            owner,
            pe.PositionActionInput(
                currency='USD',
                symbol='QQQM',
                asset_type='etf',
                market='US',
                market_symbol='QQQM',
                action_type='buy_external',
                occurred_at=datetime(2026, 12, 20, 14, 30, tzinfo=timezone.utc),
                quantity=Decimal('2'),
                price=Decimal('210'),
                fee=Decimal('0.5'),
                intent_tag='dip_buy',
                note='回调加仓纳指',
            ),
        )
        assert doc['intent_tag'] == 'dip_buy'

    with S() as s:
        rows = tu.collect_unified_trades(s, owner)
        assert len(rows) == 1
        assert rows[0]['asset_key'] == 'stock:US:USD:QQQM'
        assert rows[0]['intent_tag'] == 'dip_buy'

    shadow = b3.run_readonly_trades_shadow_check(eng, owner)
    assert shadow['ok'] is True and shadow['diff_count'] == 0


def test_gateway_streaming_aborts_mid_stream_before_buffering_unbounded_body(monkeypatch):
    gw.reset_gateway_state()
    monkeypatch.setattr(gw, 'MAX_RESPONSE_BYTES', 1024)

    chunks_emitted = 0

    def _oversized_generator():
        nonlocal chunks_emitted
        for _ in range(20):  # 20 * 256 = 5120 bytes > 1024 cap
            chunks_emitted += 1
            yield b'a' * 256

    def _handler(request: httpx.Request) -> httpx.Response:
        if 'cl-header' in str(request.url):
            return httpx.Response(200, headers={'Content-Length': '999999'}, content=b'tiny')
        if 'ok-small' in str(request.url):
            return httpx.Response(200, content=b'{"ok":true}')
        return httpx.Response(200, stream=httpx.ByteStream(b''.join([])))

    class _ChunkedStream(httpx.SyncByteStream):
        def __iter__(self):
            return _oversized_generator()

    def _stream_handler(request: httpx.Request) -> httpx.Response:
        if 'cl-header' in str(request.url):
            return httpx.Response(200, headers={'Content-Length': '999999'}, content=b'tiny')
        if 'ok-small' in str(request.url):
            return httpx.Response(200, content=b'{"ok":true}')
        return httpx.Response(200, stream=_ChunkedStream())

    with httpx.Client(transport=httpx.MockTransport(_stream_handler)) as real_client:
        # 1. Small response streams and decodes cleanly
        ok_json = gw.fetch_json('https://www.okx.com/api/v5/market/ticker?instId=ok-small', client=real_client, max_retries=0)
        assert ok_json == {'ok': True}

        # 2. Explicit oversized Content-Length header rejected immediately
        with pytest.raises(ValueError, match='过大'):
            gw.fetch_text('https://www.okx.com/api/v5/market/ticker?instId=cl-header', client=real_client, max_retries=0)

        # 3. Chunked stream without Content-Length aborts at chunk 5 (1280 > 1024), NOT reading all 20 chunks!
        with pytest.raises(ValueError, match='过大'):
            gw.fetch_text('https://www.okx.com/api/v5/market/ticker?instId=chunked-huge', client=real_client, max_retries=0)
        assert chunks_emitted == 5


def test_direct_and_factory_session_owner_scope(prep_env):
    from sqlalchemy.orm import Session
    _, factory, engine, owner = prep_env
    token = app_db.request_owner.set('other')
    try:
        with factory.begin() as s:
            s.add(app_db.Account(id='private', name='other', platform='IBKR', currency='USD'))
    finally:
        app_db.request_owner.reset(token)
    with engine.connect() as conn:
        for s in (factory(), Session(bind=conn)):
            with s:
                assert set(s.scalars(select(app_db.Account.id))) == {'ib_empty'}
                assert s.get(app_db.Account, 'private') is None
                s.add(app_db.Account(owner_id='other', name='forbidden', platform='IBKR', currency='USD'))
                with pytest.raises(ValueError):
                    s.flush()
    assert app_db.request_owner.get() == owner


@pytest.mark.parametrize('failure', ['gzip', 'redirect', 'rate', 'timeout', 'disconnect'])
def test_gateway_rejects_bad_response_without_caching(monkeypatch, failure):
    import gzip
    monkeypatch.setattr(gw, 'MAX_RESPONSE_BYTES', 128)
    url = f'https://www.okx.com/api/v5/market/ticker?probe={failure}'
    calls = []
    def respond(request):
        calls.append(request.url)
        if len(calls) > 1:
            return httpx.Response(200, content=b'ok')
        if failure == 'gzip':
            return httpx.Response(200, headers={'Content-Encoding': 'gzip'}, content=gzip.compress(b'x' * 4096))
        if failure == 'redirect':
            return httpx.Response(302, headers={'Location': 'https://example.org/'})
        if failure == 'rate':
            return httpx.Response(429)
        raise (httpx.ReadTimeout if failure == 'timeout' else httpx.ReadError)('interrupted')

    gw.reset_gateway_state()
    try:
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises((httpx.HTTPError, ValueError)):
                gw.fetch_text(url, client=client, cache_ttl=30, max_retries=0)
            assert gw.fetch_text(url, client=client, cache_ttl=30, max_retries=0) == 'ok'
            assert len(calls) == 2
    finally:
        gw.reset_gateway_state()


def test_backup_service_imports_cleanly_without_tests_or_scripts_on_sys_path():
    """Verify `app.backup_service` has zero import coupling to `tests/` or `scripts/`."""
    code = (
        "import sys\n"
        "sys.path = [p for p in sys.path if not p.endswith(('tests', 'scripts'))]\n"
        "import app.backup_service as bs\n"
        "assert not any(p.endswith(('tests', 'scripts')) for p in sys.path), sys.path\n"
        "assert hasattr(bs, 'run_backup') and hasattr(bs, 'IsolatedPostgresCluster')\n"
        "print('CLEAN_IMPORT_OK')\n"
    )
    env = dict(os.environ)
    env['PYTHONPATH'] = str(API_DIR)
    proc = subprocess.run(
        [sys.executable, '-c', code],
        cwd=str(API_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert 'CLEAN_IMPORT_OK' in proc.stdout


def test_us_space_ticker_brk_b_normalization_and_same_account_conflict_no_double_count(prep_env):
    """Verify `BRK B` (IBKR space) normalizes to `stock:US:USD:BRK-B` everywhere and pairs with
    same-account manual `BRK-B` as a conflict instead of silently double-counting both rows!
    """
    from app import manual_holdings as mh
    from app import instrument_resolver as ir

    _client, S, _eng, owner = prep_env

    # 1. Canonical normalization across manual_holdings, trades_unified & instrument_resolver
    assert mh.canonical_instrument('stock', 'US', '', 'BRK B', 'USD') == ('stock:US:USD:BRK-B', 'BRK-B')
    assert mh.canonical_instrument('stock', 'US', 'BRK B', 'BRK B', 'USD') == ('stock:US:USD:BRK-B', 'BRK-B')
    assert tu._canonical_asset_key(symbol='BRK B', currency='USD', market='US') == 'stock:US:USD:BRK-B'
    assert ir._format_yahoo_query('BRK B', 'US') == 'BRK-B'

    # 2. Same-account IBKR ledger `BRK B` + manual snapshot `BRK-B` MUST trigger conflict (zero double-count!)
    t_dep = datetime(2026, 11, 1, 14, 0, tzinfo=timezone.utc)
    t_buy = datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc)
    t_q = datetime(2026, 12, 27, 21, 0, tzinfo=timezone.utc)
    with S.begin() as s:
        s.add(app_db.Batch(
            id='b_brk', owner_id=owner, account_id='ib_empty',
            filename='ibkr_brk.csv', sha256='shabrk', storage_key='brk.csv', status='committed',
        ))
        s.flush()
        s.add_all([
            app_db.Event(
                id='ev_dep_brk', owner_id=owner, account_id='ib_empty', batch_id='b_brk', source_id='dep-brk-1',
                occurred_at=t_dep, kind='DEPOSIT', symbol='USD', currency='USD',
                quantity=Decimal('200'), price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1,
            ),
            app_db.Event(
                id='ev_buy_brk', owner_id=owner, account_id='ib_empty', batch_id='b_brk', source_id='buy-brk-1',
                occurred_at=t_buy, kind='BUY', symbol='BRK B', currency='USD',
                quantity=Decimal('0.0903'), price=Decimal('580'), fee=Decimal('0.50'), fee_currency='USD', active=1,
            ),
            app_db.Instrument(
                id='inst_brk', owner_id=owner, account_id='ib_empty', symbol='BRK B', currency='USD',
                asset_type='stock', market='US', provider_symbol='BRK-B', enabled=1,
            ),
            app_db.Quote(
                id='q_brk', owner_id=owner, instrument_id='inst_brk', symbol='BRK B', currency='USD',
                price=Decimal('586.01'), as_of=t_q, source='Yahoo Finance', extra={},
            ),
            # Manual snapshot in the SAME account entered as `BRK-B` (hyphen)
            app_db.ManualSnapshot(
                id='ms_brk', owner_id=owner, account_id='ib_empty', symbol='BRK-B',
                value=Decimal('52.91'), profit=Decimal('0.50'), cost=Decimal('52.41'),
                quantity=Decimal('0.09'), profit_kind='holding', asset_type='stock',
                market='US', market_symbol='BRK-B', note='manual brk', source_choice=None,
                archived=False, as_of=t_q,
            ),
        ])

    with S() as s:
        port = app_main.portfolio_snapshot(s)
        hv = mh.build_holding_view(s, port)
        brk_assets = [a for a in hv['assets'] if a['key'] == 'stock:US:USD:BRK-B']
        assert len(brk_assets) == 1
        brk = brk_assets[0]
        # Must NOT double-count (0.0903 + 0.09 = 0.1803)! Defaults to ledger (0.0903) with conflict flagged!
        assert brk['conflict'] is True
        assert brk['needs_choice'] is True
        assert brk['row_count'] == 1
        assert Decimal(brk['quantity']) == Decimal('0.0903')
        assert Decimal(brk['known_value']) == Decimal('0.0903') * Decimal('586.01')

