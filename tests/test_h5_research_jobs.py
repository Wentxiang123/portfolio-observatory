"""H5 acceptance using isolated PostgreSQL and synthetic provider data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))
from app import db, fx, main, research_jobs as jobs
from app.outbound_http import OutboundHttpError

BASE = '/api/research/jobs'
DAY = date(2019, 3, 4)


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


def enqueue(owner, day=DAY, **options):
    return jobs.enqueue_fx_history_refresh_job(
        owner, date_from=day.isoformat(), date_to=day.isoformat(), force=True, **options
    )[0]


def sample(day):
    return {'base': 'USD', 'date': day.isoformat(), 'fx_as_of_date': day.isoformat(),
            'as_of': day.isoformat() + 'T00:00:00+00:00', 'fetched_at': db.now().isoformat(),
            'rates': {'USD': '1', 'CNY': '7.12'}, 'source': 'synthetic'}


def test_http_dedup_scope_cancel_and_refresh(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    body = {'from': DAY.isoformat(), 'to': DAY.isoformat(), 'force': True}
    for invalid in [{'owner': 'someone'}, {'url': 'https://example.org'}, {'to': '2999-12-31'},
                    {'from': '20190304'}, {'chunk_days': 0}]:
        assert client.post(BASE + '/fx-history', json={**body, **invalid}).status_code == 422
    created = client.post(BASE + '/fx-history', json=body)
    assert created.status_code == 202, created.text
    job_id = created.json()['id']
    path = BASE + '/' + job_id
    repeated = client.post(BASE + '/fx-history', json={**body, 'chunk_days': 1}).json()
    assert repeated['deduplicated'] and repeated['id'] == job_id
    assert 'lease_token' not in repeated and 'owner_id' not in repeated
    with pytest.MonkeyPatch.context() as other:
        other.setenv('LOCAL_OWNER', str(uuid4()))
        assert client.get(path).status_code == 404
        assert client.post(path + '/cancel').status_code == 404
    assert jobs.run_research_job_once(job_id_filter=job_id, fetch_day_fn=sample)
    assert client.get(path).json()['status'] == 'succeeded'
    new = client.post(BASE + '/fx-history', json=body).json()
    assert new['id'] != job_id
    assert client.post(BASE + '/' + new['id'] + '/cancel').json()['status'] == 'cancelled'


def test_parallel_enqueue_and_process_takeover(owner):
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: enqueue(owner).id, range(6)))
    assert len(set(ids)) == 1
    job_id = ids[0]
    assert os.environ['TEST_DATABASE_URL'] == os.environ['DATABASE_URL']
    # Two short-lived processes race for the same lease, then both exit without committing results.
    code = """
import sys
from app.research_jobs import claim_research_job
print('ready', flush=True)
input()
_, claim = claim_research_job(job_id_filter=sys.argv[1], lease_sec=60)
print('claimed' if claim else 'busy')
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT / 'services' / 'api'), os.environ.get('PYTHONPATH', '')]))
    workers = [subprocess.Popen([sys.executable, '-c', code, job_id], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, env=env) for _ in range(2)]
    try:
        for worker in workers:
            assert worker.stdout.readline().strip() == 'ready'
        for worker in workers:
            worker.stdin.write('go\n')
            worker.stdin.flush()
        assert sorted(p.communicate(timeout=30)[0].strip() for p in workers) == ['busy', 'claimed']
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    abandoned = jobs.get_research_job(owner, job_id)
    assert abandoned.status == 'running' and abandoned.attempts == 1
    later = abandoned.lease_until + timedelta(seconds=1)
    assert jobs.run_research_job_once(job_id_filter=job_id, clock=lambda: later, fetch_day_fn=sample)
    assert jobs.get_research_job(owner, job_id).status == 'succeeded'


@pytest.mark.parametrize('event', ['cancel', 'revoke', 'first_ledger', 'takeover'])
def test_old_worker_cannot_publish(owner, event):
    day = DAY + timedelta(days=10 + ['cancel', 'revoke', 'first_ledger', 'takeover'].index(event))
    key = 'ledger:' + owner
    if event == 'revoke':
        with db.Session.begin() as session:
            session.add(db.Setting(key=key, value={'n': 1}))
    job = enqueue(owner, day)
    _, claim = jobs.claim_research_job(job_id_filter=job.id)
    outcome = jobs.execute_fx_history_chunk(claim, fetch_day_fn=sample)
    if event == 'cancel':
        jobs.cancel_research_job(owner, job.id)
    elif event == 'takeover':
        stamp = claim.lease_until + timedelta(seconds=1)
        _, new_claim = jobs.claim_research_job(job_id_filter=job.id, clock=lambda: stamp)
        assert new_claim.lease_token != claim.lease_token
    else:
        with db.Session.begin() as session:
            session.merge(db.Setting(key=key, value={'n': 2}))
    state, _ = jobs.commit_research_job_chunk(claim, outcome)
    assert state in ('lost_lease', 'ledger_changed', 'cancelled')
    with db.Session() as session:
        assert session.get(db.Setting, fx.FX_HIST_PREFIX + day.isoformat()) is None


def test_retry_after_checkpoint_and_resume(owner):
    start = DAY + timedelta(days=20)
    end = start + timedelta(days=1)
    job, _ = jobs.enqueue_fx_history_refresh_job(owner, date_from=start.isoformat(), date_to=end.isoformat(),
                                                 chunk_days=1, force=True)
    calls = []
    stamp = db.now()
    before = db.engine.pool.checkedout()

    def fetch(day):
        assert db.request_owner.get() == owner and db.engine.pool.checkedout() == before
        calls.append(day)
        if len(calls) == 2:
            raise OutboundHttpError(domain='fx', kind='rate_limited', safe_message='rate',
                                    retryable=True, retry_after_sec=7200)
        return sample(day)

    def run():
        return jobs.run_research_job_once(job_id_filter=job.id, fetch_day_fn=fetch, clock=lambda: stamp)

    assert run()
    queued = jobs.get_research_job(owner, job.id)
    assert queued.status == 'queued' and queued.cursor['completed_days'] == 1
    assert queued.next_run_at >= stamp + timedelta(seconds=7200)
    assert not run()
    stamp = queued.next_run_at + timedelta(seconds=1)
    assert run() and calls == [start, end, end]
    assert jobs.get_research_job(owner, job.id).status == 'succeeded'


def test_network_retries_are_bounded_and_redacted(owner):
    job = enqueue(owner, max_attempts=2)
    def disconnected(day):
        raise ConnectionError('sensitive-marker')
    for attempt in (1, 2):
        stamp = jobs.get_research_job(owner, job.id).next_run_at + timedelta(seconds=1)
        assert jobs.run_research_job_once(job_id_filter=job.id, fetch_day_fn=disconnected, clock=lambda: stamp)
        row = jobs.get_research_job(owner, job.id)
        assert row.attempts == attempt and 'sensitive-marker' not in row.error_message
    assert row.status == 'failed'


def test_shutdown_resume_and_format_change_preserve_previous_value(owner):
    start = DAY + timedelta(days=25)
    end = start + timedelta(days=1)
    with db.Session.begin() as session:
        fx.save_historical_fx_day(session, end, sample(end))
    job, _ = jobs.enqueue_fx_history_refresh_job(owner, date_from=start.isoformat(), date_to=end.isoformat(),
                                                 chunk_days=1, force=True)
    assert jobs.run_research_job_once(job_id_filter=job.id, fetch_day_fn=sample, max_chunks_per_run=1)
    row = jobs.get_research_job(owner, job.id)
    assert row.status == 'queued' and row.cursor['next_date'] == end.isoformat()
    assert jobs.run_research_job_once(job_id_filter=job.id, fetch_day_fn=lambda _: {})
    assert jobs.get_research_job(owner, job.id).status == 'partial'
    with db.Session() as session:
        assert session.get(db.Setting, fx.FX_HIST_PREFIX + end.isoformat()).value['rates']['CNY'] == '7.12'


@pytest.mark.parametrize('fresh', [True, False], ids=['fresh-install', 'upgrade-from-0006'])
def test_research_migration_matches_orm(fresh):
    scripts = ScriptDirectory.from_config(Config(str(ROOT / 'migrations' / 'alembic.ini')))
    revision = scripts.get_revision('0007')
    assert revision.down_revision == '0006'
    assert 'research_jobs' in db.Base.metadata.tables
    schema = 'research_' + uuid4().hex
    with db.engine.connect() as conn:
        # Transactional DDL, including schema creation, rolls back at connection close.
        conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
        conn.exec_driver_sql(f'SET LOCAL search_path TO {schema}')
        context = MigrationContext.configure(conn, opts={
            'compare_type': True,
            'include_object': lambda obj, name, kind, reflected, compare_to:
                kind != 'table' or name == 'research_jobs',
        })
        with Operations.context(context):
            if fresh:
                for step in reversed(list(scripts.iterate_revisions('0006', 'base'))):
                    step.module.upgrade()
            else:
                tables = [table for name, table in db.Base.metadata.tables.items() if name != 'research_jobs']
                db.Base.metadata.create_all(conn, tables=tables)
                assert not inspect(conn).has_table('research_jobs')
            conn.exec_driver_sql("""INSERT INTO settings (key, value) VALUES ('h5_sentinel', '{}')""")
            revision.module.upgrade()
            revision.module.upgrade()
        assert conn.exec_driver_sql("SELECT value FROM settings WHERE key='h5_sentinel'").scalar_one() == {}
        assert inspect(conn).has_table('research_jobs')
        assert compare_metadata(context, db.Base.metadata) == []


def test_stop_and_active_cancel_halt_multi_day_fetch_immediately(owner):
    from threading import Event as ThreadEvent

    start = DAY + timedelta(days=30)
    end = start + timedelta(days=2)

    # 1. Graceful shutdown via stop event halts after day 1 without wasting an attempt
    job1, _ = jobs.enqueue_fx_history_refresh_job(
        owner, date_from=start.isoformat(), date_to=end.isoformat(), chunk_days=3, force=True
    )
    stop = ThreadEvent()
    fetched1: list[date] = []

    def fetch_and_stop(day: date):
        fetched1.append(day)
        stop.set()
        return sample(day)

    assert jobs.run_research_job_once(job_id_filter=job1.id, stop=stop, fetch_day_fn=fetch_and_stop)
    assert fetched1 == [start]
    paused = jobs.get_research_job(owner, job1.id)
    assert paused.status == 'queued'
    assert paused.attempts == 0
    assert paused.cursor['next_date'] == (start + timedelta(days=1)).isoformat()

    assert jobs.run_research_job_once(job_id_filter=job1.id, fetch_day_fn=sample)
    assert jobs.get_research_job(owner, job1.id).status == 'succeeded'

    # 2. Active cancel mid-run halts before fetching remaining days
    start2 = DAY + timedelta(days=35)
    end2 = start2 + timedelta(days=2)
    job2, _ = jobs.enqueue_fx_history_refresh_job(
        owner, date_from=start2.isoformat(), date_to=end2.isoformat(), chunk_days=3, force=True
    )
    fetched2: list[date] = []

    def fetch_and_cancel(day: date):
        fetched2.append(day)
        jobs.cancel_research_job(owner, job2.id)
        return sample(day)

    assert jobs.run_research_job_once(job_id_filter=job2.id, fetch_day_fn=fetch_and_cancel)
    assert fetched2 == [start2]
    cancelled = jobs.get_research_job(owner, job2.id)
    assert cancelled.status == 'cancelled'
    assert cancelled.cancel_requested is True


def test_failure_and_missing_table_do_not_block_queries_or_tools(owner, monkeypatch):
    from threading import Event as ThreadEvent
    from sqlalchemy.exc import ProgrammingError
    from app.analytics.tools import LOCAL_ANALYTICS_TOOLS

    # Research job routes are NEVER registered as local analytics model tools
    assert {'get_coverage', 'get_attribution'} <= set(LOCAL_ANALYTICS_TOOLS.keys())
    assert not any('job' in k or 'refresh' in k or 'backfill' in k for k in LOCAL_ANALYTICS_TOOLS)

    # Failing research job does not affect page queries or analytics reads
    job = enqueue(owner, DAY + timedelta(days=40), max_attempts=1)
    assert jobs.run_research_job_once(
        job_id_filter=job.id,
        fetch_day_fn=lambda _: (_ for _ in ()).throw(RuntimeError('upstream down')),
    )
    assert jobs.get_research_job(owner, job.id).status == 'failed'

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    assert client.get('/api/dashboard/all').status_code == 200
    cov = client.get('/api/analytics/coverage', params={'from': '2026-11-01', 'to': '2026-11-02', 'currency': 'USD'})
    assert cov.status_code == 200

    # Old DB schema (pre-0007): HTTP returns 503 cleanly and consumer loop does not crash
    class _FakeUndefinedTable(Exception):
        pass

    _FakeUndefinedTable.__name__ = 'UndefinedTable'
    missing_err = ProgrammingError(
        'SELECT * FROM research_jobs', {}, _FakeUndefinedTable('relation "research_jobs" does not exist')
    )

    monkeypatch.setattr(jobs, 'enqueue_fx_history_refresh_job', lambda *a, **kw: (_ for _ in ()).throw(missing_err))
    res503 = client.post(BASE + '/fx-history', json={'from': DAY.isoformat(), 'to': DAY.isoformat()})
    assert res503.status_code == 503

    stop = ThreadEvent()

    def _fail_bounded(**_kw):
        stop.set()
        raise missing_err

    monkeypatch.setattr(jobs, 'run_research_jobs_bounded', _fail_bounded)
    jobs.run_research_job_loop(stop, poll_interval_sec=0.05)


def test_backup_and_restore_drill_includes_research_jobs_by_owner(tmp_path):
    import psycopg
    from sqlalchemy import create_engine
    from app import backup_service as bs
    from app import pg_ephemeral as ep

    pg_bin = ep.find_pg_bin()
    ascii_root, _ = ep.resolve_ascii_safe_temp_root(None)
    port = ep.pick_free_loopback_port()
    src_cluster = ep.IsolatedPostgresCluster(pg_bin=pg_bin, temp_root=ascii_root, port=port)

    uploads_dir = tmp_path / 'uploads'
    uploads_dir.mkdir()
    backup_out = tmp_path / 'backup_out'
    restore_dir = tmp_path / 'restore_files'

    try:
        src_url = src_cluster.start()
        engine = create_engine(src_url)
        try:
            db.Base.metadata.create_all(engine)
        finally:
            engine.dispose()

        conn_url = src_url.replace('postgresql+psycopg://', 'postgresql://')
        with psycopg.connect(conn_url, autocommit=True) as conn:
            conn.execute("""
                CREATE TABLE alembic_version (version_num TEXT NOT NULL);
                INSERT INTO alembic_version VALUES ('0007');
                INSERT INTO research_jobs (
                    owner_id, id, kind, scope_key, scope_payload, input_version, dedup_key,
                    status, cursor, result_summary, next_run_at, attempts, max_attempts,
                    cancel_requested, created_at, updated_at
                ) VALUES
                    ('owner_a', 'rj_a1', 'fx_history_refresh', '2025-01-01..2025-01-01', '{}'::json, 'ledger:none', 'dk_a1',
                     'succeeded', '{}'::json, '{}'::json, NOW(), 1, 3, false, NOW(), NOW()),
                    ('owner_a', 'rj_a2', 'fx_history_refresh', '2025-01-02..2025-01-02', '{}'::json, 'ledger:none', 'dk_a2',
                     'queued', '{}'::json, '{}'::json, NOW(), 0, 3, false, NOW(), NOW()),
                    ('owner_b', 'rj_b1', 'fx_history_refresh', '2025-01-01..2025-01-01', '{}'::json, 'ledger:none', 'dk_b1',
                     'failed', '{}'::json, '{}'::json, NOW(), 2, 3, false, NOW(), NOW());
            """)

        b_res = bs.run_backup(
            db_url=src_url,
            out_dir=backup_out,
            uploads_dir=uploads_dir,
            data_sources_dir=tmp_path / 'missing_sources',
            supplements_file=tmp_path / 'missing_supp.json',
            pg_bin=pg_bin,
            allow_custom_dir=True,
        )
        manifest = b_res['manifest']
        assert manifest['database']['alembic_revision'] == '0007'
        assert manifest['database']['table_counts']['research_jobs'] == 3
        assert manifest['database']['owner_baseline']['owner_a']['research_jobs_count'] == 2
        assert manifest['database']['owner_baseline']['owner_b']['research_jobs_count'] == 1

        assert bs.verify_backup(backup_out, pg_bin=pg_bin)['ok'] is True
        d_res = bs.drill_restore(
            backup_dir=backup_out,
            restore_files_dir=restore_dir,
            pg_bin=pg_bin,
            keep_restored_files=False,
        )
        assert d_res['ok'] is True
        assert d_res['table_counts']['research_jobs'] == 3
        assert sorted(d_res['reconciled_owners']) == ['owner_a', 'owner_b']
    finally:
        src_cluster.cleanup(keep_dir=False)

