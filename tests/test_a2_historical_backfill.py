"""A2 historical daily-close backfill acceptance & 1/3/12-month benchmark tests (isolated PG)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import time as time_mod
import tracemalloc
from uuid import uuid4

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event, inspect, select, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import backup_service as bs
from app import daily_pnl_repo, db, fx, main, pg_ephemeral as ep, pnl_calendar, research_jobs as jobs
from app.analytics import backfill as bf, price_evidence as pe
from app.analytics.tools import LOCAL_ANALYTICS_TOOLS

BJ_TZ = pe.BJ_TZ


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


def _seed_bars(
    session,
    *,
    market: str,
    symbol: str,
    start: date,
    end: date,
    price_fn,
    currency: str = 'USD',
    price_basis: str = 'unadjusted_close',
    source: str = 'synthetic',
    split_on: dict[date, tuple[Decimal, Decimal]] | None = None,
    skip_dates: set[date] | None = None,
) -> list[pe.PriceBarRecord]:
    bars: list[pe.PriceBarRecord] = []
    cur = start
    while cur <= end:
        if skip_dates and cur in skip_dates:
            cur += timedelta(days=1)
            continue
        is_closed, _half, close_utc, _deg = pe.inspect_market_day(market, cur)
        if not is_closed:
            sp = (split_on or {}).get(cur)
            bars.append(
                pe.PriceBarRecord(
                    market=market,
                    symbol=symbol,
                    trading_date=cur,
                    business_date_bj=cur,
                    price_basis=price_basis,
                    source=source,
                    close_price=Decimal(str(price_fn(cur))),
                    currency=currency,
                    split_numerator=sp[0] if sp else None,
                    split_denominator=sp[1] if sp else None,
                    is_official=True,
                    is_estimated=False,
                    available_at=close_utc or datetime.combine(cur, time(22, 0), tzinfo=BJ_TZ).astimezone(timezone.utc),
                )
            )
        cur += timedelta(days=1)
    pe.persist_price_bars(session, bars)
    return bars


# ---------------------------------------------------------------------------
# 1. Migration 0008 + ORM match + Isolated Backup/Restore Drill
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('fresh', [True, False], ids=['fresh-install', 'upgrade-from-0006'])
def test_a2_migration_0008_matches_orm(fresh):
    scripts = ScriptDirectory.from_config(Config(str(ROOT / 'migrations' / 'alembic.ini')))
    rev08 = scripts.get_revision('0008')
    assert rev08.down_revision == '0007'
    assert {'historical_price_bars', 'analytics_recalc_marks'} <= set(db.Base.metadata.tables.keys())

    schema = 'a2_mig_' + uuid4().hex
    with db.engine.connect() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
        conn.exec_driver_sql(f'SET LOCAL search_path TO {schema}')
        context = MigrationContext.configure(
            conn,
            opts={
                'compare_type': True,
                'include_object': lambda obj, name, kind, reflected, compare_to:
                    kind != 'table' or name in {'historical_price_bars', 'analytics_recalc_marks'},
            },
        )
        with Operations.context(context):
            if fresh:
                for step in reversed(list(scripts.iterate_revisions('0007', 'base'))):
                    step.module.upgrade()
            else:
                tables = [
                    table
                    for name, table in db.Base.metadata.tables.items()
                    if name not in {'research_jobs', 'historical_price_bars', 'analytics_recalc_marks'}
                ]
                db.Base.metadata.create_all(conn, tables=tables)
                scripts.get_revision('0007').module.upgrade()
            rev08.module.upgrade()
            rev08.module.upgrade()  # idempotent re-run
        insp = inspect(conn)
        assert insp.has_table('historical_price_bars')
        assert insp.has_table('analytics_recalc_marks')
        assert compare_metadata(context, db.Base.metadata) == []


def test_a2_backup_and_restore_drill_includes_price_bars_and_recalc_marks(tmp_path):
    import psycopg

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
                INSERT INTO alembic_version VALUES ('0008');
                INSERT INTO historical_price_bars (
                    id, market, symbol, trading_date, business_date_bj, price_basis, source, version,
                    close_price, currency, is_official, is_estimated, fetched_at, payload
                ) VALUES
                    ('bar_1', 'US', 'SGOV', '2026-11-03', '2026-11-03', 'unadjusted_close', 'yahoo', 1,
                     100.00, 'USD', true, false, NOW(), '{}'::json);
                INSERT INTO analytics_recalc_marks (
                    owner_id, id, currency, earliest_affected_date, reason, input_version,
                    calculation_version, invalidated_summaries, created_at
                ) VALUES
                    ('owner_a', 'rm_a1', 'USD', '2026-11-01', 'import_revoke', 'lv:2|mr:abc|cv:2', 2, '{}'::json, NOW()),
                    ('owner_a', 'rm_a2', 'CNY', '2026-11-05', 'manual_edit', 'lv:2|mr:def|cv:2', 2, '{}'::json, NOW()),
                    ('owner_b', 'rm_b1', 'USD', '2026-11-10', 'split_event', 'lv:1|mr:xyz|cv:2', 2, '{}'::json, NOW());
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
        m = b_res['manifest']
        assert m['database']['alembic_revision'] == '0008'
        assert m['database']['table_counts']['historical_price_bars'] == 1
        assert m['database']['table_counts']['analytics_recalc_marks'] == 3
        assert m['database']['owner_baseline']['owner_a']['analytics_recalc_marks_count'] == 2
        assert m['database']['owner_baseline']['owner_b']['analytics_recalc_marks_count'] == 1

        assert bs.verify_backup(backup_out, pg_bin=pg_bin)['ok'] is True
        d_res = bs.drill_restore(
            backup_dir=backup_out,
            restore_files_dir=restore_dir,
            pg_bin=pg_bin,
            keep_restored_files=False,
        )
        assert d_res['ok'] is True
        assert d_res['table_counts']['historical_price_bars'] == 1
        assert d_res['table_counts']['analytics_recalc_marks'] == 3
    finally:
        src_cluster.cleanup(keep_dir=False)


# ---------------------------------------------------------------------------
# 2. Price Evidence Adapters, Market Sessions & FX Guard
# ---------------------------------------------------------------------------

def test_a2_price_evidence_adapters_and_fx_guard(owner, monkeypatch):
    # 2a. Yahoo unadjusted close (NOT adjclose) + split + dividend + versioned revision
    t1 = int(datetime(2026, 11, 2, 21, 0, tzinfo=timezone.utc).timestamp())
    t2 = int(datetime(2026, 11, 3, 21, 0, tzinfo=timezone.utc).timestamp())
    yahoo_payload = {
        'chart': {
            'result': [{
                'timestamp': [t1, t2],
                'indicators': {
                    'quote': [{'close': [400.0, 102.0]}],
                    'adjclose': [{'adjclose': [99.0, 101.5]}],
                },
                'events': {
                    'splits': {'s1': {'date': t2, 'numerator': 4, 'denominator': 1}},
                    'dividends': {'d1': {'date': t2, 'amount': 0.5}},
                },
            }]
        }
    }
    monkeypatch.setattr(pe.gw, 'fetch_json', lambda url, **kw: yahoo_payload)
    y_bars = pe.fetch_yahoo_daily_bars('SPLT', market='US', date_from=date(2026, 11, 1), date_to=date(2026, 11, 5))
    assert len(y_bars) == 2
    assert y_bars[0].close_price == Decimal('400.0')  # unadjusted, never adjclose 99.0!
    assert y_bars[1].split_numerator == Decimal('4') and y_bars[1].split_denominator == Decimal('1')
    assert y_bars[1].cash_dividend == Decimal('0.5')

    # 2b. Eastmoney paginated lsjz & official NAV superseding estimated/proxy bar
    def fake_lsjz(code, *, page_index=1, page_size=20, **kw):
        if page_index == 1:
            return {'Data': {'LSJZList': [{'FSRQ': '2026-11-04', 'DWJZ': '1.2500'}]}}
        return {'Data': {'LSJZList': []}}

    monkeypatch.setattr(pe.gw, 'fetch_eastmoney_lsjz', fake_lsjz)
    monkeypatch.setattr(pe.gw, 'fetch_eastmoney_pingzhong', lambda *a, **kw: '')
    f_bars, _w = pe.fetch_eastmoney_fund_nav_bars('000001', date_from=date(2026, 11, 1), date_to=date(2026, 11, 5), max_pages=2)
    assert len(f_bars) == 1 and f_bars[0].price_basis == 'official_nav' and f_bars[0].is_official is True

    with db.Session.begin() as s:
        # Store an estimated proxy bar first, then persist official NAV -> official supersedes!
        pe.persist_price_bars(s, [
            pe.PriceBarRecord(
                market='FUND_CN', symbol='000001', trading_date=date(2026, 11, 4),
                business_date_bj=date(2026, 11, 4), price_basis='proxy_estimate',
                source='proxy_estimate', close_price=Decimal('1.2300'), currency='CNY',
                is_official=False, is_estimated=True,
            )
        ])
        pe.persist_price_bars(s, f_bars)
        best = pe.load_best_price_bars_by_bj_day(s, 'FUND_CN', '000001', date(2026, 11, 1), date(2026, 11, 5))
        assert best[date(2026, 11, 4)].close_price == Decimal('1.2500')
        assert best[date(2026, 11, 4)].is_official is True

    # 2c. OKX bar=1D Beijing boundary adapter
    ts_bj_ms = int(datetime(2026, 11, 3, 0, 0, tzinfo=BJ_TZ).timestamp() * 1000)
    monkeypatch.setattr(
        pe.gw,
        'fetch_json',
        lambda url, **kw: {'code': '0', 'data': [[str(ts_bj_ms), '100', '105', '99', '104.5', '10', '0', '0', '1']]},
    )
    okx_bars, _ow = pe.fetch_okx_daily_bars('SOL', date_from=date(2026, 11, 1), date_to=date(2026, 11, 5), currency='USDT')
    assert len(okx_bars) == 1
    assert okx_bars[0].symbol == 'SOL-USDT'
    assert okx_bars[0].business_date_bj == date(2026, 11, 3)
    assert okx_bars[0].close_price == Decimal('104.5')

    # 2d. Market sessions: closed weekend carries forward, missing trading day stays missing (NEVER zero!)
    with db.Session.begin() as s:
        _seed_bars(
            s, market='US', symbol='TESTMKT',
            start=date(2026, 11, 2), end=date(2026, 11, 10),
            price_fn=lambda d: '50',
            skip_dates={date(2026, 11, 9)},  # Monday missing!
        )
        bars_map = pe.load_best_price_bars_by_bj_day(s, 'US', 'TESTMKT', date(2026, 11, 2), date(2026, 11, 10))
        sat_res = pe.resolve_price_for_day(bars_map, 'US', date(2026, 11, 7))  # Saturday
        assert sat_res.status == 'closed' and sat_res.price == Decimal('50') and sat_res.carried_from_date == date(2026, 11, 6)
        mon_res = pe.resolve_price_for_day(bars_map, 'US', date(2026, 11, 9))  # Monday trading day missing!
        assert mon_res.status == 'missing' and mon_res.price is None

    # 2e. FX guard blocks future snapshot & post-valuation snapshot & reports beyond-window
    with db.Session.begin() as s:
        bad_fixing = {
            'date': '2026-10-10', 'fx_as_of_date': '2026-10-12',  # illegally future!
            'base': 'USD', 'rates': {'USD': '1', 'CNY': '7.10'}, 'source': 'bad',
        }
        with pytest.raises(ValueError):
            fx.save_historical_fx_day(s, date(2026, 10, 10), bad_fixing)
        # Simulate an invalid pre-validation legacy cache row for the read-side guard.
        s.merge(db.Setting(key=fx.FX_HIST_PREFIX + '2026-10-10', value=bad_fixing))
        fx.save_historical_fx_day(s, date(2026, 10, 1), {
            'date': '2026-10-01', 'fx_as_of_date': '2026-10-01',
            'as_of': '2026-10-01T00:00:00+00:00',
            'base': 'USD', 'rates': {'USD': '1', 'CNY': '7.12'}, 'source': 'ok',
        })
    with db.Session() as s:
        snap_bad, err_bad = pe.get_verified_historical_fx(s, date(2026, 10, 10))
        assert snap_bad is None and err_bad == 'future_fx_snapshot_rejected'
        snap_fb, err_fb = pe.get_verified_historical_fx(s, date(2026, 10, 4))
        assert err_fb is None and snap_fb['fx_as_of_date'] == '2026-10-01' and snap_fb['is_estimated'] is True
        snap_far, err_far = pe.get_verified_historical_fx(s, date(2026, 10, 20))
        assert snap_far is None and err_far == 'missing_fx_beyond_window'


# ---------------------------------------------------------------------------
# 3. End-to-End SGOV Month + Split + Dry-Run + Fine Protection + Lock + Resume
# ---------------------------------------------------------------------------

def test_a2_sgov_month_dryrun_fine_protection_lock_and_resume(owner):
    acct_id = str(uuid4())
    batch_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR', platform='IBKR', currency='USD'))
        s.add(db.Batch(
            id=batch_id, owner_id=owner, account_id=acct_id, filename='sgov.csv',
            sha256=uuid4().hex, storage_key='sgov.csv', status='committed', version=1, payload={},
        ))
        for sid, dt, kind, sym, qty, px, fee, ev in [
            ('o1', datetime(2026, 11, 1, 0, 0, tzinfo=BJ_TZ), 'OPENING', 'USD', Decimal('1000'), Decimal('1'), Decimal('0'), {}),
            ('b1', datetime(2026, 11, 3, 10, 0, tzinfo=BJ_TZ), 'BUY', 'SGOV', Decimal('5'), Decimal('100'), Decimal('1'), {}),
            ('d1', datetime(2026, 11, 15, 10, 0, tzinfo=BJ_TZ), 'DIVIDEND', 'USD', Decimal('4.20'), Decimal('1'), Decimal('0'), {'related_symbol': 'SGOV'}),
            ('t1', datetime(2026, 11, 16, 10, 0, tzinfo=BJ_TZ), 'FEE', 'USD', Decimal('0.63'), Decimal('1'), Decimal('0'), {'related_symbol': 'SGOV', 'sub_kind': 'withholding_tax'}),
        ]:
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=batch_id,
                source_id=sid, occurred_at=dt, kind=kind, symbol=sym, currency='USD',
                quantity=qty, price=px, fee=fee, fee_currency='USD', active=1, evidence=ev,
            ))
        _seed_bars(s, market='US', symbol='SGOV', start=date(2026, 10, 25), end=date(2026, 11, 30), price_fn=lambda _: '100')

        # Seed a valid fine settlement on 2026-11-29 (must NEVER be overwritten by daily_close!)
        fine_doc = {
            'schema': 3, 'currency': 'USD', 'date': '2026-11-29', 'timezone': 'Asia/Shanghai',
            'status': 'final', 'calculation_version': 2, 'ledger_version': 1,
            'is_estimated': False, 'is_provisional': False, 'missing_count': 0,
            'cash_conflict': False, 'settlement_allowed': True,
            'opening_total': '1002.57', 'closing_total': '1002.57', 'net_flow': '0',
            'net_pnl': '0', 'pnl': '0', 'unattributed_pnl': '0',
            'ledger_components': {'trade_fees': '0', 'dividends': '0', 'standalone_fees': '0', 'withholding_tax': '0', 'opening_cash': '0'},
            'total_count': 1, 'covered_count': 0, 'closed_count': 1,
            'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'status': 'closed', 'pnl': '0', 'market_value': '500', 'points': [{'t': '09:30', 'price': '100', 'pnl': '0'}]}],
            'points': [{'t': '09:30', 'pnl': '0'}],
        }
        pnl_calendar.write_daily_pnl_backfill_shard(s, owner, [('USD', '2026-11-29', fine_doc)])

    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # 1. Read-only dry-run preview (SQL write guard asserts ZERO writes!)
    def sql_ro(conn, cursor, statement, parameters, context, many):
        assert statement.strip().split()[0].upper() in {'SELECT', 'SHOW', 'SET', 'BEGIN'}

    event.listen(db.engine, 'before_cursor_execute', sql_ro)
    try:
        prev = client.post('/api/analytics/backfills/preview', json={
            'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD', 'include_trial': True,
        })
        assert prev.status_code == 200, prev.text
        pdata = prev.json()
        assert pdata['dry_run'] is True
        assert pdata['counts']['existing_fine'] == 1
        assert pdata['counts']['missing'] == 29
        assert pdata['trial_summary']['final_days'] == 30
        assert any(d['date'] == '2026-11-29' and 'granularity_fine_vs_daily_close' in d['reasons'] for d in pdata['overlap_diffs'])
    finally:
        event.remove(db.engine, 'before_cursor_execute', sql_ro)

    # 2. Enqueue 202 backfill job with 15-day chunks -> test interruption after 1 chunk & resumption!
    resp202 = client.post('/api/analytics/backfills', json={
        'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD',
        'chunk_days': 15, 'fetch_prices': False,
    })
    assert resp202.status_code == 202, resp202.text
    job_id = resp202.json()['id']

    # Run 1 chunk, pause, resume -> finishes both chunks!
    assert jobs.run_research_job_once(job_id_filter=job_id, max_chunks_per_run=1)
    mid = jobs.get_research_job(owner, job_id)
    assert mid.status == 'queued' and mid.cursor['chunks_done'] == 1 and mid.cursor['next_date'] == '2026-11-16'

    assert jobs.run_research_job_once(job_id_filter=job_id)
    done = jobs.get_research_job(owner, job_id)
    assert done.status == 'succeeded'
    assert done.result_summary['written_days'] == 29
    assert done.result_summary['protected_fine_days'] == 1

    # Verify fine doc on 2026-11-29 was NOT overwritten, while other days are daily_close with points=[]
    with db.Session() as s:
        d29 = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', '2026-11-29')).value
        assert d29.get('points') == [{'t': '09:30', 'pnl': '0'}]  # fine preserved!
        d15 = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', '2026-11-15')).value
        assert d15['granularity'] == 'daily_close' and d15['points'] == []

        # Verify H4 legacy vs v3 parity across the entire backfilled month!
        leg = daily_pnl_repo.load_all_daily_pnl_legacy(s, owner, currency='USD')
        v3 = daily_pnl_repo.load_all_daily_pnl_v3(s, owner, currency='USD')
        cmp = daily_pnl_repo.compare_daily_pnl_datasets(leg, v3)
        assert cmp['ok'] is True and cmp['diff_count'] == 0, cmp

    # Verify A1/H3 attribution reads the backfilled month cleanly: 1000 -> 1002.57, net_pnl = 2.57!
    attr = client.get('/api/analytics/attribution', params={'from': '2026-11-01', 'to': '2026-11-30', 'currency': 'USD'}).json()
    assert attr['status'] == 'complete' and attr['quality']['reconciled'] is True
    assert Decimal(attr['data']['opening']) == Decimal('1000')
    assert Decimal(attr['data']['closing']) == Decimal('1002.57')
    assert Decimal(attr['data']['net_pnl']) == Decimal('2.57')

    # 3. Idempotent re-run skips all 30 days (29 same_input + 1 fine_protected)!
    with db.Session.begin() as s:
        rep = bf.replay_daily_close_range(s, owner, 'USD', date(2026, 11, 1), date(2026, 11, 30))
        res_idem = bf.commit_backfill_shard(s, owner, 'USD', rep['docs_by_day'])
        assert res_idem['written'] == 0
        assert res_idem['skipped_same_input'] == 29
        assert res_idem['skipped_fine_protected'] == 1

    # 4. Shared advisory lock conflict backs off cleanly without blocking or corrupting!
    with db.engine.begin() as holder_conn:
        lock_key = pnl_calendar.meta_setting_key(owner)
        assert holder_conn.execute(
            text('SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))'), {'key': lock_key}
        ).scalar_one() is True
        with db.Session.begin() as s:
            res_busy = bf.commit_backfill_shard(s, owner, 'USD', rep['docs_by_day'])
            assert res_busy['ok'] is False and res_busy['lock_conflict'] is True

    # 5. Invalidate fine record via AnalyticsRecalcMark: protected by default, archived on explicit recalc!
    with db.Session.begin() as s:
        bf.record_recalc_invalidation(s, owner, 'USD', date(2026, 11, 29), 'manual_edit', latest_date=date(2026, 11, 30))
    with db.Session.begin() as s:
        r_block = bf.commit_backfill_shard(s, owner, 'USD', {'2026-11-29': rep['docs_by_day']['2026-11-29']}, allow_overwrite_invalidated_fine=False)
        assert r_block['written'] == 0 and r_block['skipped_needs_explicit_recalc'] == 1
        r_exp = bf.commit_backfill_shard(s, owner, 'USD', {'2026-11-29': rep['docs_by_day']['2026-11-29']}, allow_overwrite_invalidated_fine=True)
        assert r_exp['written'] == 1
        d29_new = s.get(db.Setting, pnl_calendar.day_setting_key(owner, 'USD', '2026-11-29')).value
        assert d29_new['superseded_fine_evidence']['net_pnl'] == '0'

    # Backfill routes are NEVER registered as local analytics model tools
    assert {'get_coverage', 'get_attribution'} <= set(LOCAL_ANALYTICS_TOOLS.keys())
    assert not any('backfill' in k or 'refresh' in k for k in LOCAL_ANALYTICS_TOOLS)


def test_a2_split_continuity_liquidated_deleted_asset_and_manual_current_only(owner):
    # 1. 4:1 split on 2026-11-04: pre-split close 400 (10 sh = 4000) -> post-split close 102 (40 sh = 4080), PnL = +80!
    acct_id = str(uuid4())
    batch_id = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR', platform='IBKR', currency='USD'))
        s.add(db.Batch(
            id=batch_id, owner_id=owner, account_id=acct_id, filename='split.csv',
            sha256=uuid4().hex, storage_key='split.csv', status='committed', version=1, payload={},
        ))
        for sid, dt, kind, sym, qty, px in [
            ('o_c', datetime(2026, 11, 2, 0, 0, tzinfo=BJ_TZ), 'OPENING', 'USD', Decimal('5000'), Decimal('1')),
            ('b_sp', datetime(2026, 11, 2, 10, 0, tzinfo=BJ_TZ), 'BUY', 'SPLT', Decimal('10'), Decimal('400')),
        ]:
            s.add(db.Event(
                id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=batch_id,
                source_id=sid, occurred_at=dt, kind=kind, symbol=sym, currency='USD',
                quantity=qty, price=px, fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
            ))
        _seed_bars(
            s, market='US', symbol='SPLT', start=date(2026, 10, 30), end=date(2026, 11, 6),
            price_fn=lambda d: '400' if d < date(2026, 11, 4) else '102',
            split_on={date(2026, 11, 4): (Decimal('4'), Decimal('1'))},
        )
        rep = bf.replay_daily_close_range(s, owner, 'USD', date(2026, 11, 2), date(2026, 11, 6))
        d4 = rep['docs_by_day']['2026-11-04']
        assert Decimal(d4['opening_total']) == Decimal('5000')
        assert Decimal(d4['closing_total']) == Decimal('5080')
        assert Decimal(d4['net_pnl']) == Decimal('80')
        bf.commit_backfill_shard(s, owner, 'USD', rep['docs_by_day'])

    # Delete/retract the SPLT trade, bump ledger_version -> re-backfill leaves ZERO stale SPLT assets!
    with db.Session.begin() as s:
        for ev in s.scalars(select(db.Event).where(db.Event.owner_id == owner, db.Event.symbol == 'SPLT')).all():
            ev.active = 0
        s.get(db.Setting, f'ledger:{owner}').value = {'n': 2}
        rep2 = bf.replay_daily_close_range(s, owner, 'USD', date(2026, 11, 2), date(2026, 11, 6))
        bf.commit_backfill_shard(s, owner, 'USD', rep2['docs_by_day'])
        v3_after = daily_pnl_repo.load_daily_pnl_range_v3(s, owner, 'USD', date(2026, 11, 4), date(2026, 11, 4))
        assert v3_after['2026-11-04']['assets'] == []

    # 2. Manual current-value-only user CANNOT extrapolate earlier dates!
    m_owner = str(uuid4())
    m_acct = str(uuid4())
    with db.Session.begin() as s:
        s.add(db.Account(id=m_acct, owner_id=m_owner, name='Manual', platform='manual', currency='CNY'))
        s.add(db.ManualSnapshot(
            id=str(uuid4()), owner_id=m_owner, account_id=m_acct, symbol='000001',
            value=Decimal('10000'), profit_kind='holding', asset_type='fund',
            market='FUND_CN', market_symbol='000001', note='', archived=False,
            as_of=datetime(2026, 12, 20, 12, 0, tzinfo=BJ_TZ),
        ))
    prev_m = bf.preview_backfill(m_owner, currency='CNY', date_from=date(2026, 1, 1), date_to=date(2026, 12, 20))
    assert prev_m['first_verifiable_date'] == '2026-12-20'
    assert prev_m['counts']['unrecoverable_days'] == 353
    assert any(u['code'] == 'manual_current_only_no_history' for u in prev_m['unrecoverable_openings'])


# ---------------------------------------------------------------------------
# 4. Synthetic 1 / 3 / 12-Month Performance Benchmark (A2 item 6)
# ---------------------------------------------------------------------------

def test_a2_performance_benchmark_1_3_12_months(owner):
    acct_id = str(uuid4())
    batch_id = str(uuid4())
    start_12m = date(2026, 1, 1)
    end_12m = date(2026, 12, 20)
    with db.Session.begin() as s:
        s.add(db.Setting(key=f'ledger:{owner}', value={'n': 1}))
        s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR', platform='IBKR', currency='USD'))
        s.add(db.Batch(
            id=batch_id, owner_id=owner, account_id=acct_id, filename='bench.csv',
            sha256=uuid4().hex, storage_key='bench.csv', status='committed', version=1, payload={},
        ))
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=batch_id,
            source_id='bench-open', occurred_at=datetime(2026, 1, 1, 0, 0, tzinfo=BJ_TZ),
            kind='OPENING', symbol='USD', currency='USD', quantity=Decimal('10000'),
            price=Decimal('1'), fee=Decimal('0'), fee_currency='USD', active=1, evidence={},
        ))
        s.add(db.Event(
            id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=batch_id,
            source_id='bench-buy', occurred_at=datetime(2026, 1, 2, 10, 0, tzinfo=BJ_TZ),
            kind='BUY', symbol='BENCH', currency='USD', quantity=Decimal('50'),
            price=Decimal('100'), fee=Decimal('1'), fee_currency='USD', active=1, evidence={},
        ))
        _seed_bars(
            s, market='US', symbol='BENCH',
            start=date(2025, 12, 20), end=end_12m,
            price_fn=lambda d: f'{100 + ((d - start_12m).days % 10) * 0.25:.2f}',
        )

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    windows = [
        ('1m', date(2026, 1, 1), date(2026, 1, 31)),
        ('3m', date(2026, 1, 1), date(2026, 3, 31)),
        ('12m', start_12m, end_12m),
    ]
    records: list[dict[str, object]] = []
    for label, d_from, d_to in windows:
        tracemalloc.start()
        t0 = time_mod.perf_counter()
        with db.Session.begin() as s:
            rep = bf.replay_daily_close_range(s, owner, 'USD', d_from, d_to)
            bf.commit_backfill_shard(s, owner, 'USD', rep['docs_by_day'], force=True)
        elapsed_ms = (time_mod.perf_counter() - t0) * 1000.0
        _cur_mem, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        # Foreground read p95 across 5 read-only attribution queries
        read_latencies: list[float] = []
        for _ in range(5):
            rt0 = time_mod.perf_counter()
            r = client.get('/api/analytics/attribution', params={
                'from': d_from.isoformat(), 'to': d_to.isoformat(), 'currency': 'USD',
            })
            assert r.status_code == 200
            assert r.json()['status'] == 'complete'
            read_latencies.append((time_mod.perf_counter() - rt0) * 1000.0)
        read_latencies.sort()
        p95_ms = read_latencies[min(len(read_latencies) - 1, int(len(read_latencies) * 0.95))]
        records.append({
            'window': label,
            'days': (d_to - d_from).days + 1,
            'fetch_calls': 0,  # cached in historical_price_bars
            'elapsed_ms': round(elapsed_ms, 1),
            'peak_kib': round(peak_bytes / 1024.0, 1),
            'read_p95_ms': round(p95_ms, 1),
        })
    assert len(records) == 3
    print('\n[A2-BENCH]', records)
