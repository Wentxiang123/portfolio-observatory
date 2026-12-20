import uuid, csv, io
import pytest
from sqlalchemy import text, select
from fastapi.testclient import TestClient
from app.db import engine, Base, Session, Setting, Account, Quote, Batch, Job
from app.main import app
from app import local_mode
from app.worker import run_once
from app.domain import FIELDS
from test_domain import deposit, row


@pytest.fixture
def isolated_uploads(tmp_path, monkeypatch):
    from app import main, worker

    monkeypatch.setattr(main, 'PRIVATE', tmp_path)
    monkeypatch.setattr(worker, 'PRIVATE', tmp_path)


@pytest.fixture
def client(monkeypatch, isolated_uploads):
    monkeypatch.delenv('LOCAL_OWNER', raising=False)
    local_mode.reset_throttles()
    # Each test owns an isolated schema. No production rows are changed or truncated.
    schema = 'test_' + uuid.uuid4().hex
    with engine.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    isolated = engine.execution_options(schema_translate_map={None: schema})
    Base.metadata.create_all(isolated)
    Session.configure(bind=isolated)
    with Session.begin() as s:
        s.add_all([
            Setting(key='ledger_version', value={'n': 0}),
            Account(id='test', name='test', platform='Other', currency='USD'),
        ])
    try:
        with TestClient(app, client=('127.0.0.1', 50000)) as c:
            yield c
    finally:
        local_mode.reset_throttles()
        Session.configure(bind=engine)
        Base.metadata.drop_all(isolated)
        with engine.begin() as c:
            c.execute(text(f'DROP SCHEMA {schema}'))


def upload(c, rows, filename='test.csv'):
    f = io.StringIO()
    w = csv.DictWriter(f, FIELDS, extrasaction='ignore')
    w.writeheader()
    w.writerows(rows)
    r = c.post('/api/import/test', files={'file': (filename, f.getvalue(), 'text/csv')})
    assert r.status_code == 200, r.text
    run_once()
    return r.json()['id']


def test_no_auth_direct_workbench_and_disabled_auth_routes(client, tmp_path, monkeypatch):
    from app import auth_store
    unused_auth = tmp_path / 'unused-auth'
    monkeypatch.setattr(auth_store, 'AUTH_DIR', unused_auth)
    c = client
    assert not c.cookies

    health = c.get('/api/health')
    assert health.status_code == 200
    assert health.json()['mode'] == 'local-single-user'
    assert health.json()['authentication'] == 'none'

    accounts = c.get('/api/accounts')
    assert accounts.status_code == 200 and accounts.json()[0]['id'] == 'test'
    assert c.get('/api/dashboard/all').status_code == 200
    assert c.get('/api/dashboard/test').status_code == 200
    assert c.get('/api/batches').status_code == 200
    assert c.get('/api/audit').status_code == 200
    assert c.get('/api/instruments').status_code == 200
    assert c.get('/api/quotes/status').status_code == 200
    assert c.get('/api/news/overview').status_code == 200
    assert c.get('/api/research/reports').status_code == 200
    assert c.get('/api/template?currency=USD').status_code == 200
    assert not unused_auth.exists()

    assert c.get('/api/auth').status_code == 404
    for path in [
        '/api/auth/login',
        '/api/auth/login/verify',
        '/api/auth/enroll/start',
        '/api/auth/enroll/confirm',
        '/api/auth/recover',
        '/api/auth/recovery-codes/rotate',
        '/api/auth/mode',
        '/api/auth/setup',
        '/api/auth/code',
        '/api/auth/register',
        '/api/auth/reset',
        '/api/auth/bind',
        '/api/logout',
    ]:
        assert c.post(path, json={}).status_code == 404, path


def test_production_entrypoint_does_not_import_legacy_auth():
    import os, subprocess, sys
    from pathlib import Path
    env = {**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'services' / 'api')}
    code = (
        "import sys, app.main; "
        "loaded = [m for m in ('app.auth','app.auth_store','app.auth_migration','app.auth_email_legacy') if m in sys.modules]; "
        "assert not loaded, loaded"
    )
    res = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_local_boundary_host_forwarded_and_cross_origin_blocked(client):
    c = client
    with TestClient(app, client=('192.168.1.10', 50000)) as remote:
        assert remote.get('/api/accounts').status_code == 403
        assert remote.get('/api/health').status_code == 403
        assert remote.post('/api/accounts', json={'name': 'x', 'platform': 'Other', 'currency': 'USD'}).status_code == 403

    for header in [
        {'X-Forwarded-For': '127.0.0.1'},
        {'Forwarded': 'for=127.0.0.1'},
        {'X-Real-IP': '127.0.0.1'},
        {'X-Forwarded-Host': '127.0.0.1:8000'},
        {'X-Forwarded-Proto': 'https'},
    ]:
        assert c.get('/api/accounts', headers=header).status_code == 403, header

    assert c.get('/api/accounts', headers={'Host': 'evil.invalid'}).status_code == 400
    assert c.get('/api/accounts', headers={'Origin': 'https://evil.invalid'}).status_code == 403
    assert c.post('/api/accounts', json={'name': 'x', 'platform': 'Other', 'currency': 'USD'}, headers={'Origin': 'https://evil.invalid'}).status_code == 403
    assert c.post('/api/accounts', json={'name': 'x', 'platform': 'Other', 'currency': 'USD'}, headers={'Origin': 'null'}).status_code == 403
    assert c.post('/api/accounts', json={'name': 'x', 'platform': 'Other', 'currency': 'USD'}, headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert c.get('/api/accounts', headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert c.post('/api/accounts', json={'name': 'x', 'platform': 'Other', 'currency': 'USD'}, headers={'Referer': 'https://evil.invalid/page'}).status_code == 403
    assert c.post('/api/accounts', json={}, headers={'Referer': 'http://['}).status_code == 403

    local_headers = {
        'Origin': 'http://127.0.0.1:5173',
        'Referer': 'http://127.0.0.1:5173/',
        'Sec-Fetch-Site': 'same-origin',
    }
    assert c.get('/api/accounts', headers=local_headers).status_code == 200
    assert c.post('/api/accounts', json={'name': 'local-ok', 'platform': 'moomoo', 'currency': 'USD'}, headers=local_headers).status_code == 200


def test_owner_resolution_single_uuid_and_multi_owner_isolation(client, monkeypatch):
    c = client
    uuid_owner_1 = str(uuid.uuid4())
    uuid_owner_2 = str(uuid.uuid4())

    # Replace legacy row with a single UUID owner to verify auto-detection without LOCAL_OWNER.
    with Session.begin() as s:
        s.delete(s.get(Account, 'test'))
        s.add(Account(id='test', owner_id=uuid_owner_1, name='UUID Ledger', platform='Other', currency='USD'))

    assert c.get('/api/accounts').json()[0]['name'] == 'UUID Ledger'
    bid = upload(c, [deposit(), row()])
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    d1 = c.get('/api/dashboard/all').json()
    assert d1['event_count'] == 2 and d1['ledger_version'] == 1
    rid = c.post('/api/reports/all').json()['id']
    assert c.get(f'/api/reports/{rid}/download').status_code == 200
    assert len(c.get('/api/audit').json()) == 1
    with Session() as s:
        assert s.get(Setting, 'ledger:' + uuid_owner_1).value['n'] == 1
        assert s.get(Setting, 'ledger_version').value['n'] == 0

    # Adding a second owner makes default owner ambiguous: must fail closed without merging.
    with Session.begin() as s:
        s.add(Account(id='other-acc', owner_id=uuid_owner_2, name='Second Ledger', platform='moomoo', currency='USD'))

    ambiguous = c.get('/api/accounts')
    assert ambiguous.status_code == 503 and 'LOCAL_OWNER' in ambiguous.json()['detail']
    assert c.get('/api/dashboard/all').status_code == 503
    assert c.get('/api/health').status_code == 200
    assert c.get('/api/auth').status_code == 404

    # Invalid LOCAL_OWNER must also fail closed.
    monkeypatch.setenv('LOCAL_OWNER', 'invalid owner!')
    assert c.get('/api/accounts').status_code == 503

    # Explicit LOCAL_OWNER strictly isolates each ledger without modifying data.
    monkeypatch.setenv('LOCAL_OWNER', uuid_owner_2)
    accs2 = c.get('/api/accounts').json()
    assert [a['id'] for a in accs2] == ['other-acc']
    d2 = c.get('/api/dashboard/all').json()
    assert d2['event_count'] == 0 and d2['ledger_version'] == 0
    assert c.get('/api/batches').json() == []
    assert c.get('/api/audit').json() == []
    rep2 = c.get('/api/research/reports').json()
    assert rep2['items'] == [] and rep2['total'] == 0 and rep2['legacy_excerpts'] == []
    for path in ['/api/dashboard/test', f'/api/batches/{bid}/source', f'/api/reports/{rid}/download', '/api/research/sol-history']:
        assert c.get(path).status_code == 404
    assert c.post(f'/api/batches/{bid}/retract', json={'version': 2}).status_code == 404
    assert c.put(f'/api/batches/{bid}', json={'version': 1, 'rows': []}).status_code == 404

    monkeypatch.setenv('LOCAL_OWNER', uuid_owner_1)
    assert [a['id'] for a in c.get('/api/accounts').json()] == ['test']
    assert c.get('/api/dashboard/all').json()['event_count'] == 2
    assert c.get(f'/api/reports/{rid}/download').status_code == 200


def test_review_atomic_commit_duplicate_and_report(client):
    c = client
    bid = upload(c, [deposit(), row()])
    assert c.get('/api/dashboard/test').json()['event_count'] == 0
    assert c.post(f'/api/batches/{bid}/preview').json()['new_count'] == 2
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 99}).status_code == 409
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).json()['already_committed']
    assert upload(c, [deposit(), row()]) == bid
    assert c.post('/api/quotes', json={'symbol': 'AAA', 'currency': 'USD', 'price': '110', 'as_of': '2026-10-20T12:00:00+08:00', 'source': 'test'}).status_code == 200
    d = c.get('/api/dashboard/test').json()
    assert d['event_count'] == 2 and float(d['unrealized']) == 10
    r = c.post('/api/reports/test').json()
    content = c.get(f"/api/reports/{r['id']}/download").text
    assert '盈利与亏损原因' in content and '冻结数据快照' in content
    assert c.post(f'/api/batches/{bid}/retract', json={'version': 2}).status_code == 200
    assert c.get('/api/dashboard/test').json()['event_count'] == 0
    assert c.get(f"/api/reports/{r['id']}/download").text == content


def test_failed_ledger_does_not_partially_post(client):
    c = client
    bid = upload(c, [row()])
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 422
    assert c.get('/api/dashboard/test').json()['event_count'] == 0
    assert c.get('/api/batches?aid=test').json()[0]['status'] == 'review'


def test_source_conflict_and_retraction_dependencies(client):
    c = client
    first = upload(c, [deposit()])
    assert c.post(f'/api/batches/{first}/commit', json={'version': 1}).status_code == 200
    second = upload(c, [row()])
    assert c.post(f'/api/batches/{second}/commit', json={'version': 1}).status_code == 200
    assert c.post(f'/api/batches/{first}/retract', json={'version': 2}).status_code == 422
    conflict = upload(c, [row(p='101')])
    assert c.post(f'/api/batches/{conflict}/preview').status_code == 422
    assert c.get('/api/dashboard/test').json()['event_count'] == 2


def test_invalid_review_preserves_version_and_worker_recovery(client):
    c = client
    bid = upload(c, [deposit(), row()])
    bad = row()
    bad['fee'] = ''
    assert c.put(f'/api/batches/{bid}', json={'version': 1, 'rows': [bad]}).status_code == 422
    assert c.get('/api/batches?aid=test').json()[0]['version'] == 1
    from app.db import now
    from datetime import timedelta
    with Session.begin() as s:
        job = s.scalar(select(Job).where(Job.batch_id == bid))
        job.status = 'running'
        job.lease_until = now() - timedelta(seconds=1)
        s.get(Batch, bid).status = 'parsing'
    assert run_once()
    assert c.get('/api/batches?aid=test').json()[0]['status'] == 'review'


def test_public_quote_success_failure_and_stale_rejection(client, monkeypatch):
    import json
    from app import main
    from app.db import now
    c = client
    with Session.begin() as s:
        a = s.get(Account, 'test')
        a.platform = 'OKX'
        a.currency = 'USDT'
    rows = [deposit(), row()]
    for r in rows:
        r['currency'] = 'USDT'
        r['fee_currency'] = 'USDT'
        if r['symbol'] == 'USD':
            r['symbol'] = 'USDT'
    bid = upload(c, rows)
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    def _mock_client(ts=None, exc=None):
        from unittest.mock import MagicMock
        client = MagicMock()
        if exc is not None:
            client.get.side_effect = exc
        else:
            raw = json.dumps({'code': '0', 'data': [{'last': '110', 'open24h': '105', 'ts': str(ts)}]}).encode()
            resp = MagicMock(status_code=200, content=raw)
            resp.raise_for_status = lambda: None
            client.get.return_value = resp
        return client
    from app.market_data import gateway as gw
    gw.reset_gateway_state()
    monkeypatch.setattr(gw, 'get_http_client', lambda: _mock_client(int(now().timestamp() * 1000)))
    assert c.post('/api/quotes/okx/test').json()['updated'] == 1
    before = c.get('/api/dashboard/test').json()['positions'][0]['quote']
    gw.reset_gateway_state()
    monkeypatch.setattr(gw, 'get_http_client', lambda: _mock_client(0))
    assert c.post('/api/quotes/okx/test').status_code == 502
    assert c.get('/api/dashboard/test').json()['positions'][0]['quote'] == before
    gw.reset_gateway_state()
    monkeypatch.setattr(gw, 'get_http_client', lambda: _mock_client(exc=TimeoutError()))
    assert c.post('/api/quotes/okx/test').status_code == 502
    assert c.get('/api/dashboard/test').json()['positions'][0]['quote'] == before


def test_quote_time_validation(client):
    c = client
    assert c.post('/api/quotes', json={'symbol': 'AAA', 'currency': 'USD', 'price': '100', 'as_of': '2026-01-01T12:00:00', 'source': 'test'}).status_code == 422
    assert c.post('/api/quotes', json={'symbol': 'AAA', 'currency': 'USD', 'price': 'NaN', 'as_of': '2026-01-01T12:00:00Z', 'source': 'test'}).status_code == 422


def test_statement_balance_control_blocks_missing_opening(client):
    c = client
    bid = upload(c, [deposit(), row()])
    with Session.begin() as s:
        b = s.get(Batch, bid)
        b.payload = {**b.payload, 'closing_balances': {'USD': '900', 'AAA': '2'}, 'closing_at': '2026-10-01T10:00:00+08:00'}
    response = c.post(f'/api/batches/{bid}/commit', json={'version': 1})
    assert response.status_code == 422 and '期末余额' in response.json()['detail']
    assert c.get('/api/dashboard/test').json()['event_count'] == 0


def source_upload(c, platform, currency, quantity='1'):
    rows = [deposit(), row(q=quantity)]
    for r in rows:
        if r['symbol'] == 'USD':
            r['symbol'] = currency
        r['currency'] = currency
        r['fee_currency'] = currency
    f = io.StringIO()
    w = csv.DictWriter(f, FIELDS, extrasaction='ignore')
    w.writeheader()
    w.writerows(rows)
    response = c.post('/api/import-source', data={'platform': platform, 'currency': currency}, files={'file': ('statement.csv', f.getvalue(), 'text/csv')})
    assert response.status_code == 200, response.text
    bid = response.json()['id']
    run_once()
    assert c.post(f'/api/batches/{bid}/commit', json={'version': 1}).status_code == 200
    return bid


def test_unified_account_multicurrency_import_and_frozen_report(client):
    c = client
    for platform, currency in [('Alipay', 'CNY'), ('moomoo', 'USD'), ('OKX', 'USDT')]:
        source_upload(c, platform, currency)
        assert c.post('/api/quotes', json={'symbol': 'AAA', 'currency': currency, 'price': '110', 'as_of': '2026-10-20T12:00:00Z', 'source': 'fixture'}).status_code == 200
    d = c.get('/api/dashboard/all').json()
    assert d['account']['id'] == 'all' and d['multi_currency']
    assert d['known_value'] is None and d['unrealized'] is None
    assert d['event_count'] == 6 and len(d['positions']) == 3
    assert {g['currency'] for g in d['groups']} == {'CNY', 'USD', 'USDT'}
    assert all(float(g['known_value']) == 1010 and float(g['unrealized']) == 10 for g in d['groups'])
    assert {p['platform'] for p in d['positions']} == {'Alipay', 'moomoo', 'OKX'}
    assert len(c.get('/api/batches').json()) == 3
    before = d['event_count']
    source_upload(c, 'moomoo', 'USD')
    assert c.get('/api/dashboard/all').json()['event_count'] == before
    rid = c.post('/api/reports/all').json()['id']
    content = c.get(f'/api/reports/{rid}/download').text
    assert all(x in content for x in ['全平台报告', '## CNY', '## USD', '## USDT', '盈利与亏损原因'])
    assert c.post('/api/accounts/all/confirm').status_code == 200


def test_unified_same_currency_totals_and_platform_id_collision(client):
    c = client
    source_upload(c, 'moomoo', 'USD')
    source_upload(c, 'Other', 'USD', '2')
    c.post('/api/quotes', json={'symbol': 'AAA', 'currency': 'USD', 'price': '110', 'as_of': '2026-10-20T12:00:00Z', 'source': 'fixture'})
    d = c.get('/api/dashboard/all').json()
    assert not d['multi_currency'] and d['currency'] == 'USD'
    assert float(d['known_value']) == 2030 and float(d['unrealized']) == 30 and float(d['cost']) == 300
    assert d['event_count'] == 4 and len(d['positions']) == 2
    assert len({r['source_account_id'] for r in d['events']}) == 2
    assert d['attribution']['change_24h'] is None


def test_source_reuses_existing_account_and_currency_template(client):
    c = client
    with Session.begin() as s:
        s.add(Account(id='moomoo', name='Existing moomoo', platform='moomoo', currency='USD'))
    bid = source_upload(c, 'moomoo', 'USD')
    with Session() as s:
        assert s.get(Batch, bid).account_id == 'moomoo'
    assert len([a for a in c.get('/api/accounts').json() if a['platform'] == 'moomoo']) == 1
    template = c.get('/api/template?currency=CNY').text
    assert 'CNY' in template and 'USDT' not in template
    assert c.get('/api/template?currency=BAD-CODE').status_code == 422


def test_database_unavailable_returns_fast_503_json_and_engine_has_timeouts(monkeypatch):
    from sqlalchemy.exc import OperationalError, TimeoutError as SATimeoutError
    from app import main as main_mod

    # 1. Engine enforces short fail-fast connect & pool timeouts so a stopped DB never hangs 2+ minutes
    assert engine.pool._timeout == 5

    class BrokenSession:
        def __init__(self, exc):
            self._exc = exc

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            raise self._exc

        def scalars(self, *args, **kwargs):
            raise self._exc

    op_err = OperationalError('SELECT 1', {}, Exception('connection refused'))
    monkeypatch.setattr(main_mod, 'Session', lambda: BrokenSession(op_err))
    monkeypatch.setattr(local_mode, 'Session', lambda: BrokenSession(op_err))
    monkeypatch.delenv('LOCAL_OWNER', raising=False)

    with TestClient(app, client=('127.0.0.1', 50000), raise_server_exceptions=False) as c:
        r_health = c.get('/api/health')
        assert r_health.status_code == 503
        assert '本地数据库' in r_health.json()['detail']

        r_accounts = c.get('/api/accounts')
        assert r_accounts.status_code == 503
        assert '本地数据库' in r_accounts.json()['detail']

        # Also verify SQLAlchemy pool TimeoutError returns clean 503 JSON
        to_err = SATimeoutError('QueuePool limit reached')
        monkeypatch.setattr(main_mod, 'Session', lambda: BrokenSession(to_err))
        monkeypatch.setattr(local_mode, 'Session', lambda: BrokenSession(to_err))
        r_to = c.get('/api/health')
        assert r_to.status_code == 503
        assert '本地数据库' in r_to.json()['detail']

