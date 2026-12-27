"""A5 look-through constituents (migration 0009), multi-asset scenario & 250-day volatility tests."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import math
from pathlib import Path
import sys
from uuid import uuid4

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event, inspect, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import backup_service as bs, db, main, pg_ephemeral as ep, pnl_calendar
from app.analytics import price_evidence as pe
from app.analytics.tools import LOCAL_ANALYTICS_TOOLS, invoke_local_tool
from app.v3_models import FundProxyMappingRow


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


def _seed_manual_holding(
    session,
    owner: str,
    account_id: str,
    *,
    currency: str,
    symbol: str,
    value: str,
    asset_type: str = 'stock',
    market: str = 'US',
    platform: str = 'IBKR',
) -> None:
    if not session.get(db.Account, account_id):
        session.add(
            db.Account(
                id=account_id,
                owner_id=owner,
                name=f'{platform} {currency}',
                platform=platform,
                currency=currency,
            )
        )
    session.add(
        db.ManualSnapshot(
            id=str(uuid4()),
            owner_id=owner,
            account_id=account_id,
            symbol=symbol,
            value=Decimal(value),
            profit_kind='unspecified',
            asset_type=asset_type,
            market=market,
            market_symbol=symbol,
            note='',
            source_choice='manual',
            archived=False,
            as_of=datetime.now(timezone.utc),
        )
    )


def _seed_cash(session, owner: str, currency: str, amount: str) -> None:
    k = f'portfolio_cash:{owner}'
    row = session.get(db.Setting, k)
    cur_map = dict(row.value) if row and isinstance(row.value, dict) else {}
    cur_map[currency.upper()] = str(amount)
    if row:
        row.value = cur_map
    else:
        session.add(db.Setting(key=k, value=cur_map))


def _seed_daily_calendar_snapshot(
    session,
    owner: str,
    currency: str,
    day_iso: str,
    *,
    closing_total: str,
    assets: list[dict],
    ledger_version: int = 1,
) -> None:
    lv = session.get(db.Setting, f'ledger:{owner}')
    if lv:
        lv.value = {'n': ledger_version}
    else:
        session.add(db.Setting(key=f'ledger:{owner}', value={'n': ledger_version}))
    doc = {
        'schema': 3,
        'granularity': 'daily_close',
        'currency': currency,
        'date': day_iso,
        'timezone': 'Asia/Shanghai',
        'status': 'final',
        'calculation_version': 2,
        'ledger_version': ledger_version,
        'is_estimated': False,
        'is_provisional': False,
        'missing_count': 0,
        'cash_conflict': False,
        'settlement_allowed': True,
        'opening_total': str(closing_total),
        'closing_total': str(closing_total),
        'net_flow': '0',
        'net_pnl': '0',
        'pnl': '0',
        'unattributed_pnl': '0',
        'assets': assets,
    }
    k = pnl_calendar.day_setting_key(owner, currency, day_iso)
    existing = session.get(db.Setting, k)
    if existing:
        existing.value = doc
    else:
        session.add(db.Setting(key=k, value=doc))


# ---------------------------------------------------------------------------
# 1. Migration 0009 ORM parity (fresh + upgrade from 0006) & Backup/Restore
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('fresh', [True, False], ids=['fresh-install', 'upgrade-from-0006'])
def test_a5_migration_0009_matches_orm(fresh):
    scripts = ScriptDirectory.from_config(Config(str(ROOT / 'migrations' / 'alembic.ini')))
    rev09 = scripts.get_revision('0009')
    assert rev09.down_revision == '0008'
    assert scripts.get_current_head() == '0011'
    assert scripts.get_revision('0011').down_revision == '0010'
    assert 'instrument_constituents' in db.Base.metadata.tables

    schema = 'a5_mig_' + uuid4().hex
    with db.engine.connect() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
        conn.exec_driver_sql(f'SET LOCAL search_path TO {schema}')
        context = MigrationContext.configure(
            conn,
            opts={
                'compare_type': True,
                'include_object': lambda obj, name, kind, reflected, compare_to:
                    kind != 'table' or name == 'instrument_constituents',
            },
        )
        with Operations.context(context):
            if fresh:
                for step in reversed(list(scripts.iterate_revisions('0008', 'base'))):
                    step.module.upgrade()
            else:
                tables = [
                    table
                    for name, table in db.Base.metadata.tables.items()
                    if name not in {
                        'research_jobs',
                        'historical_price_bars',
                        'analytics_recalc_marks',
                        'instrument_constituents',
                        'news_items',
                        'research_events',
                        'research_event_evidences',
                        'profile_event_matches',
                        'profile_refresh_states',
                    }
                ]
                db.Base.metadata.create_all(conn, tables=tables)
                scripts.get_revision('0007').module.upgrade()
                scripts.get_revision('0008').module.upgrade()
            rev09.module.upgrade()
            # Idempotency check
            rev09.module.upgrade()

        diffs = compare_metadata(context, db.Base.metadata)
        assert diffs == [], f'Migration 0009 drifted from ORM: {diffs}'

        idx_names = {idx['name'] for idx in inspect(conn).get_indexes('instrument_constituents', schema=schema)}
        assert {
            'uq_inst_const_public_key',
            'uq_inst_const_private_key',
            'ix_inst_const_parent_report',
            'ix_inst_const_parent_disclosed',
            'ix_inst_const_owner_scope',
        } <= idx_names
        conn.rollback()


def test_a5_backup_restore_drill_includes_instrument_constituents(tmp_path):
    """Isolated backup + restore drill must verify per-owner `instrument_constituents` baseline counts."""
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
        eng = create_engine(src_url, future=True)
        try:
            db.Base.metadata.create_all(eng)
        finally:
            eng.dispose()

        conn_url = src_url.replace('postgresql+psycopg://', 'postgresql://')
        with psycopg.connect(conn_url, autocommit=True) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL);
                DELETE FROM alembic_version;
                INSERT INTO alembic_version VALUES ('0009');
                INSERT INTO instrument_constituents
                (id, scope, owner_id, parent_key, child_key, child_symbol, child_name, weight, report_date, disclosed_at, source, version, payload, created_at)
                VALUES
                ('c1', 'private', 'owner_a', 'etf:US:USD:SPY', 'stock:US:USD:AAPL', 'AAPL', 'Apple', 0.1, '2026-09-30', '2026-10-15T00:00:00+00:00', 'user_csv', 1, '{}'::json, NOW()),
                ('c2', 'private', 'owner_b', 'etf:US:USD:QQQ', 'stock:US:USD:MSFT', 'MSFT', 'Microsoft', 0.2, '2026-09-30', '2026-10-15T00:00:00+00:00', 'user_csv', 1, '{}'::json, NOW()),
                ('c3', 'public', NULL, 'etf:US:USD:VT', 'stock:US:USD:NVDA', 'NVDA', 'NVIDIA', 0.05, '2026-09-30', '2026-10-15T00:00:00+00:00', 'static', 1, '{}'::json, NOW());
                """
            )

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
        assert m['database']['alembic_revision'] == '0009'
        assert m['database']['table_counts']['instrument_constituents'] == 3
        assert m['database']['owner_baseline']['owner_a']['instrument_constituents_count'] == 1
        assert m['database']['owner_baseline']['owner_b']['instrument_constituents_count'] == 1

        assert bs.verify_backup(backup_out, pg_bin=pg_bin)['ok'] is True
        drill = bs.drill_restore(
            backup_dir=backup_out,
            restore_files_dir=restore_dir,
            pg_bin=pg_bin,
            keep_restored_files=False,
        )
        assert drill['ok'] is True
        assert drill['table_counts']['instrument_constituents'] == 3
    finally:
        src_cluster.cleanup(keep_dir=False)


# ---------------------------------------------------------------------------
# 2. Private CSV Import Validation & Owner Isolation
# ---------------------------------------------------------------------------

def test_a5_private_csv_import_validation_and_owner_isolation(owner, monkeypatch):
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # Duplicate row -> 422
    dup_csv = (
        'parent_key,child_key,child_symbol,child_name,weight,report_date,disclosed_at\n'
        'etf:US:USD:TESTETF,stock:US:USD:AAPL,AAPL,Apple,30%,2026-09-30,2026-10-10T00:00:00Z\n'
        'etf:US:USD:TESTETF,stock:US:USD:AAPL,AAPL,Apple,20%,2026-09-30,2026-10-10T00:00:00Z\n'
    )
    r_dup = client.post('/api/analytics/constituents/import', json={'csv_text': dup_csv})
    assert r_dup.status_code == 422
    assert '重复' in r_dup.text

    # Weight sum > 100% -> 422
    over_csv = (
        'parent_key,child_key,child_symbol,weight,report_date\n'
        'etf:US:USD:TESTETF,stock:US:USD:AAPL,AAPL,60%,2026-09-30\n'
        'etf:US:USD:TESTETF,stock:US:USD:MSFT,MSFT,50%,2026-09-30\n'
    )
    r_over = client.post('/api/analytics/constituents/import', json={'csv_text': over_csv})
    assert r_over.status_code == 422
    assert '100%' in r_over.text

    # Self-loop -> 422
    self_csv = (
        'parent_key,child_key,weight,report_date\n'
        'etf:US:USD:LOOP,etf:US:USD:LOOP,50%,2026-09-30\n'
    )
    r_self = client.post('/api/analytics/constituents/import', json={'csv_text': self_csv})
    assert r_self.status_code == 422
    assert '自循环' in r_self.text

    # Valid partial disclosure (60% disclosed -> 40% undisclosed explicitly visible!)
    ok_csv = (
        'parent_key,child_key,child_symbol,child_name,weight,report_date,disclosed_at\n'
        'etf:US:USD:MYETF,stock:US:USD:AAPL,AAPL,Apple Inc.,40%,2026-09-30,2026-10-10T00:00:00Z\n'
        'etf:US:USD:MYETF,stock:US:USD:MSFT,MSFT,Microsoft Corp.,0.20,2026-09-30,2026-10-10T00:00:00Z\n'
    )
    r_ok = client.post('/api/analytics/constituents/import', json={'csv_text': ok_csv, 'source': 'my_csv'})
    assert r_ok.status_code == 200, r_ok.text
    imp = r_ok.json()
    assert imp['imported_rows'] == 2
    assert Decimal(imp['batches'][0]['disclosed_weight_sum']) == Decimal('0.6')
    assert Decimal(imp['batches'][0]['undisclosed_weight']) == Decimal('0.4')

    # Owner A sees it in GET /constituents; Owner B MUST NOT see or delete Owner A's private batch!
    list_a = client.get('/api/analytics/constituents', params={'parent_key': 'etf:US:USD:MYETF'}).json()
    assert len(list_a['batches']) == 1 and list_a['batches'][0]['scope'] == 'private'

    other_owner = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', other_owner)
    list_b = client.get('/api/analytics/constituents', params={'parent_key': 'etf:US:USD:MYETF'}).json()
    assert list_b['batches'] == []
    del_b = client.request(
        'DELETE',
        '/api/analytics/constituents',
        json={'parent_key': 'etf:US:USD:MYETF', 'report_date': '2026-09-30', 'source': 'my_csv', 'version': 1},
    ).json()
    assert del_b['deleted_rows'] == 0

    # Import endpoint MUST NOT be exposed as a read-only local analytics tool!
    assert 'import_constituents' not in LOCAL_ANALYTICS_TOOLS


# ---------------------------------------------------------------------------
# 3. Look-Through: Dedup, Multi-Layer, Point-in-Time, Cycle, Depth & FundProxy
# ---------------------------------------------------------------------------

def test_a5_lookthrough_dedup_multilayer_pit_cycle_depth_and_fund_proxy(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    # --- Case A: Direct + ETF deduplication matching exact N3 formula: (500 + 2000 * 5%) / 10000 = 6% ---
    with db.Session.begin() as s:
        acct = f'acct_lt_usd_{uuid4().hex[:6]}'
        _seed_manual_holding(s, owner, acct, currency='USD', symbol='AAPL', value='500', asset_type='stock', market='US')
        _seed_manual_holding(s, owner, acct, currency='USD', symbol='CUSTOMETF', value='2000', asset_type='etf', market='US')
        _seed_cash(s, owner, 'USD', '7500')
        # Seed genuine point-in-time historical calendar snapshots for the historical as_of dates!
        hist_assets_usd = [
            {'asset_key': 'stock:US:USD:AAPL', 'symbol': 'AAPL', 'asset_type': 'stock', 'market': 'US', 'market_value': '500', 'status': 'ok'},
            {'asset_key': 'stock:US:USD:CUSTOMETF', 'symbol': 'CUSTOMETF', 'asset_type': 'etf', 'market': 'US', 'market_value': '2000', 'status': 'ok'},
        ]
        for d_iso in ('2026-06-01', '2026-09-01', '2026-10-20'):
            _seed_daily_calendar_snapshot(s, owner, 'USD', d_iso, closing_total='10000', assets=hist_assets_usd)

    # Import two point-in-time disclosures for CUSTOMETF:
    # Q2 disclosed on 2026-07-15: AAPL 10%
    # Q3 disclosed on 2026-10-15: AAPL 5%
    for rd, da, w in [
        ('2026-06-30', '2026-07-15T00:00:00Z', '0.10'),
        ('2026-09-30', '2026-10-15T00:00:00Z', '0.05'),
    ]:
        r = client.post(
            '/api/analytics/constituents/import',
            json={
                'items': [
                    {
                        'parent_key': 'etf:US:USD:CUSTOMETF',
                        'child_key': 'stock:US:USD:AAPL',
                        'child_symbol': 'AAPL',
                        'child_name': 'Apple Inc.',
                        'weight': w,
                        'report_date': rd,
                        'disclosed_at': da,
                    }
                ],
                'source': 'pit_test',
            },
        )
        assert r.status_code == 200, r.text

    # Query as_of 2026-10-20 -> uses 2026-10-20 holdings + Q3 (5%) -> AAPL = 500 + 100 = 600 (6% of 10,000), undisclosed = 1900!
    lt_q3 = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-10-20'}).json()
    assert lt_q3['historical_holdings_available'] is True
    assert lt_q3['holdings_source'] == 'daily_calendar'
    assert lt_q3['weight_conserved'] is True
    assert Decimal(lt_q3['valued_market_value']) == Decimal('2500')
    assert Decimal(lt_q3['cash']) == Decimal('7500')
    assert Decimal(lt_q3['undisclosed_value']) == Decimal('1900')
    aapl_exp = next(e for e in lt_q3['exposures'] if e['symbol'] == 'AAPL')
    assert Decimal(aapl_exp['direct_value']) == Decimal('500')
    assert Decimal(aapl_exp['lookthrough_value']) == Decimal('100')
    assert Decimal(aapl_exp['total_value']) == Decimal('600')
    assert Decimal(aapl_exp['weight_of_portfolio']) == Decimal('0.06')

    # Historical point-in-time query as_of 2026-09-01 MUST NOT see 2026-10-15 disclosure! Uses Q2 (10%) -> 500 + 200 = 700 (7%)!
    lt_q2 = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-09-01'}).json()
    aapl_q2 = next(e for e in lt_q2['exposures'] if e['symbol'] == 'AAPL')
    assert Decimal(aapl_q2['total_value']) == Decimal('700')
    assert Decimal(aapl_q2['weight_of_portfolio']) == Decimal('0.07')

    # Even earlier as_of 2026-06-01 -> neither disclosed yet -> CUSTOMETF (pooled ETF) is explicitly 100% undisclosed (2000)!
    lt_early = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': '2026-06-01'}).json()
    assert lt_early['weight_conserved'] is True
    assert Decimal(lt_early['undisclosed_value']) == Decimal('2000')
    assert any(u['parent_symbol'] == 'CUSTOMETF' and Decimal(u['undisclosed_weight']) == Decimal('1') for u in lt_early['undisclosed_items'])
    assert any(e['symbol'] == 'AAPL' and Decimal(e['direct_value']) == Decimal('500') for e in lt_early['exposures'])

    # --- Case B: CN Feeder Fund -> Target ETF -> Stock + FundProxyMappingRow proxy-only + Cycle + Depth ---
    with db.Session.begin() as s:
        acct_cn = f'acct_lt_cn_{uuid4().hex[:6]}'
        _seed_manual_holding(s, owner, acct_cn, currency='CNY', symbol='000001', value='1000', asset_type='fund', market='FUND_CN', platform='支付宝')
        _seed_manual_holding(s, owner, acct_cn, currency='CNY', symbol='009999', value='1000', asset_type='fund', market='FUND_CN', platform='支付宝')
        _seed_manual_holding(s, owner, acct_cn, currency='CNY', symbol='510888', value='1000', asset_type='etf', market='CN_SH', platform='华泰')
        _seed_daily_calendar_snapshot(
            s,
            owner,
            'CNY',
            '2026-10-20',
            closing_total='3000',
            assets=[
                {'asset_key': 'fund:FUND_CN:CNY:000001', 'symbol': '000001', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_value': '1000', 'status': 'ok'},
                {'asset_key': 'fund:FUND_CN:CNY:009999', 'symbol': '009999', 'asset_type': 'fund', 'market': 'FUND_CN', 'market_value': '1000', 'status': 'ok'},
                {'asset_key': 'stock:CN_SH:CNY:510888.SS', 'symbol': '510888', 'asset_type': 'etf', 'market': 'CN_SH', 'market_value': '1000', 'status': 'ok'},
            ],
        )
        # FundProxyMappingRow for 009999 (NO actual constituent disclosure!) -> MUST NOT become actual weight!
        s.add(
            FundProxyMappingRow(
                owner_id=owner,
                fund_code='009999',
                proxy_symbol='510300',
                ratio=Decimal('0.95'),
                label='沪深300估值代理',
                enabled=True,
                payload={},
            )
        )

    # Import multi-layer CN feeder (000001 -> 90% 510300 -> 50% 600519) AND a cycle (510888.SS -> 60% CYCB -> 50% 510888.SS)
    r_cn = client.post(
        '/api/analytics/constituents/import',
        json={
            'items': [
                {'parent_key': 'fund:FUND_CN:CNY:000001', 'child_key': 'etf:CN_SH:CNY:510300.SS', 'child_symbol': '510300', 'weight': '0.90', 'report_date': '2026-09-30', 'disclosed_at': '2026-10-15T00:00:00Z'},
                {'parent_key': 'etf:CN_SH:CNY:510300.SS', 'child_key': 'stock:CN_SH:CNY:600519.SS', 'child_symbol': '600519', 'child_name': '贵州茅台', 'weight': '0.50', 'report_date': '2026-09-30', 'disclosed_at': '2026-10-15T00:00:00Z'},
                {'parent_key': 'stock:CN_SH:CNY:510888.SS', 'child_key': 'etf:CN_SH:CNY:CYCB', 'child_symbol': 'CYCB', 'weight': '0.60', 'report_date': '2026-09-30', 'disclosed_at': '2026-10-15T00:00:00Z'},
                {'parent_key': 'etf:CN_SH:CNY:CYCB', 'child_key': 'stock:CN_SH:CNY:510888.SS', 'child_symbol': '510888', 'weight': '0.50', 'report_date': '2026-09-30', 'disclosed_at': '2026-10-15T00:00:00Z'},
            ],
            'source': 'cn_test',
        },
    )
    assert r_cn.status_code == 200, r_cn.text

    lt_cn = client.get('/api/analytics/lookthrough', params={'currency': 'CNY', 'as_of': '2026-10-20'}).json()
    assert lt_cn['weight_conserved'] is True
    # 000001 -> 510300 (90%) -> 600519 (50%) = 450 CNY!
    moutai = next(e for e in lt_cn['exposures'] if e['symbol'] == '600519')
    assert Decimal(moutai['lookthrough_value']) == Decimal('450')
    # Cycle 510888.SS -> CYCB -> 510888.SS blocked cleanly & reported!
    assert len(lt_cn['cycles_detected']) >= 1
    assert any('510888' in c and 'CYCB' in c for c in lt_cn['cycles_detected'])
    # FundProxyMappingRow for 009999 appears ONLY in proxy_associations, NOT as 510300 lookthrough weight!
    assert len(lt_cn['proxy_associations']) == 1
    pa = lt_cn['proxy_associations'][0]
    assert pa['fund_code'] == '009999' and pa['proxy_symbol'] == '510300'
    assert pa['is_valuation_proxy_only'] is True and pa['has_actual_disclosure'] is False
    # 009999 (pooled fund without disclosure) is explicitly 100% undisclosed (1000 CNY)!
    assert any(u['parent_symbol'] == '009999' and Decimal(u['undisclosed_value']) == Decimal('1000') for u in lt_cn['undisclosed_items'])

    # Depth limit test: max_depth=1 stops at 510300 without expanding to 600519!
    lt_d1 = client.get('/api/analytics/lookthrough', params={'currency': 'CNY', 'as_of': '2026-10-20', 'max_depth': 1}).json()
    assert 'etf:CN_SH:CNY:510300.SS' in lt_d1['depth_limited_keys']
    assert any(e['symbol'] == '510300' and Decimal(e['total_value']) == Decimal('900') for e in lt_d1['exposures'])
    assert not any(e['symbol'] == '600519' for e in lt_d1['exposures'])


# ---------------------------------------------------------------------------
# 4. Multi-Asset Scenario Simulation (Actual vs Lookthrough, Single Shock)
# ---------------------------------------------------------------------------

def test_a5_multi_asset_scenario_actual_vs_lookthrough_single_shock(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    with db.Session.begin() as s:
        acct = f'acct_sc_{uuid4().hex[:6]}'
        _seed_manual_holding(s, owner, acct, currency='USD', symbol='AAPL', value='500', asset_type='stock', market='US')
        _seed_manual_holding(s, owner, acct, currency='USD', symbol='SCETF', value='2000', asset_type='etf', market='US')
        _seed_cash(s, owner, 'USD', '1000')

    r_imp = client.post(
        '/api/analytics/constituents/import',
        json={
            'items': [
                {'parent_key': 'etf:US:USD:SCETF', 'child_key': 'stock:US:USD:AAPL', 'child_symbol': 'AAPL', 'weight': '0.25', 'report_date': '2026-09-30', 'disclosed_at': '2026-10-10T00:00:00Z'},
                {'parent_key': 'etf:US:USD:SCETF', 'child_key': 'stock:US:USD:MSFT', 'child_symbol': 'MSFT', 'weight': '0.25', 'report_date': '2026-09-30', 'disclosed_at': '2026-10-10T00:00:00Z'},
            ],
            'source': 'sc_test',
        },
    )
    assert r_imp.status_code == 200

    # Actual mode: AAPL -10% (-50) & SCETF +5% (+100) => net delta +50; cash 1000 untouched!
    sc_act = client.post(
        '/api/analytics/scenario',
        json={
            'currency': 'USD',
            'mode': 'actual',
            'shocks': [
                {'target_key': 'stock:US:USD:AAPL', 'shock_pct': '-10'},
                {'target_key': 'etf:US:USD:SCETF', 'shock_pct': '5'},
            ],
        },
    )
    assert sc_act.status_code == 200, sc_act.text
    b_act = sc_act.json()
    assert b_act['cash_untouched'] is True
    assert b_act['single_shock_per_principal'] is True
    assert b_act['principal_conservation_ok'] is True
    assert Decimal(b_act['total_delta']) == Decimal('50')
    assert Decimal(b_act['post_valued_market_value']) == Decimal('2550')
    assert Decimal(b_act['post_total_with_cash']) == Decimal('3550')

    # Lookthrough mode (current holdings -> omit historical as_of): AAPL total = 500 + 2000*0.25 = 1000 (-10% => -100), MSFT = 500 (+20% => +100) => net delta 0!
    sc_lt = client.post(
        '/api/analytics/scenario',
        json={
            'currency': 'USD',
            'mode': 'lookthrough',
            'shocks': [
                {'target_key': 'stock:US:USD:AAPL', 'shock_pct': '-10'},
                {'target_key': 'stock:US:USD:MSFT', 'shock_pct': '20'},
            ],
        },
    )
    assert sc_lt.status_code == 200, sc_lt.text
    b_lt = sc_lt.json()
    assert b_lt['principal_conservation_ok'] is True
    assert Decimal(b_lt['total_delta']) == Decimal('0')
    assert Decimal(b_lt['post_total_with_cash']) == Decimal('3500')

    # Double-shock guard: shocking already-expanded parent SCETF in lookthrough mode MUST return 422!
    sc_bad = client.post(
        '/api/analytics/scenario',
        json={
            'currency': 'USD',
            'mode': 'lookthrough',
            'shocks': [
                {'target_key': 'etf:US:USD:SCETF', 'shock_pct': '-10'},
                {'target_key': 'stock:US:USD:AAPL', 'shock_pct': '-10'},
            ],
        },
    )
    assert sc_bad.status_code == 422
    assert '重复冲击' in sc_bad.text


# ---------------------------------------------------------------------------
# 5. 250-Day Volatility Percentile, Strict Read-Only SQL, Zero Network & Tools
# ---------------------------------------------------------------------------

def test_a5_volatility_250d_percentile_facts_only_readonly_and_tools(owner, monkeypatch):
    fixed_today = date(2026, 11, 20)
    monkeypatch.setattr(pnl_calendar, 'bj_today', lambda: fixed_today)

    with db.Session.begin() as s:
        acct = f'acct_vol_{uuid4().hex[:6]}'
        _seed_manual_holding(s, owner, acct, currency='USD', symbol='VOLHI', value='5000', asset_type='stock', market='US')
        _seed_manual_holding(s, owner, acct, currency='USD', symbol='VOLSHORT', value='1000', asset_type='stock', market='US')

        # Seed 80 trading days for VOLHI: first 60 days calm (+/- 0.2%), last 20 days high vol (+/- 3.0%)!
        bars_hi: list[pe.PriceBarRecord] = []
        px = Decimal('100')
        cur_d = fixed_today - timedelta(days=130)
        day_idx = 0
        while cur_d <= fixed_today and day_idx < 85:
            if cur_d.weekday() < 5:
                step = Decimal('0.002') if day_idx < 62 else Decimal('0.03')
                sign = Decimal('1') if day_idx % 2 == 0 else Decimal('-1')
                px = (px * (Decimal('1') + sign * step)).quantize(Decimal('0.0001'))
                bars_hi.append(
                    pe.PriceBarRecord(
                        market='US',
                        symbol='VOLHI',
                        trading_date=cur_d,
                        business_date_bj=cur_d,
                        price_basis='unadjusted_close',
                        source='synthetic',
                        close_price=px,
                        currency='USD',
                    )
                )
                day_idx += 1
            cur_d += timedelta(days=1)

        # Seed only 12 trading days for VOLSHORT (insufficient sample!)
        bars_short: list[pe.PriceBarRecord] = []
        cur_d2 = fixed_today - timedelta(days=20)
        for i in range(12):
            td = cur_d2 + timedelta(days=i)
            bars_short.append(
                pe.PriceBarRecord(
                    market='US',
                    symbol='VOLSHORT',
                    trading_date=td,
                    business_date_bj=td,
                    price_basis='unadjusted_close',
                    source='synthetic',
                    close_price=Decimal(str(100 + i)),
                    currency='USD',
                )
            )
        pe.persist_price_bars(s, [*bars_hi, *bars_short])

    # Strict zero-network & read-only SQL probes!
    orig_send = httpx.Client.send

    def _forbid_net(self, request, *args, **kwargs):
        if request.url.host != 'testserver':
            raise AssertionError(f'A5 read-only endpoint MUST NOT make network calls: {request.url}')
        return orig_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, 'send', _forbid_net)

    executed_sql: list[str] = []

    def _on_sql(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement.strip().upper())

    event.listen(db.engine, 'before_cursor_execute', _on_sql)
    try:
        client = TestClient(main.app, client=('127.0.0.1', 50000))
        vol_resp = client.get('/api/analytics/volatility', params={'currency': 'USD', 'as_of': fixed_today.isoformat()})
        assert vol_resp.status_code == 200, vol_resp.text
        vbody = vol_resp.json()

        assert vbody['window_trading_days'] == 250
        assert '不输出任何买卖' in vbody['facts_only_disclosure']
        # Ensure zero buy/sell recommendation wording in status notes
        by_sym = {a['label']: a for a in vbody['asset_series']}

        hi = by_sym['VOLHI']
        assert hi['sufficient_sample'] is True
        assert hi['sample_size'] >= 80
        assert hi['current_vol_20d'] is not None
        assert Decimal(hi['percentile_250d']) >= Decimal('90')  # high recent vol sits at top of 250d window!

        short = by_sym['VOLSHORT']
        assert short['sufficient_sample'] is False
        assert short['sample_size'] == 11
        assert short['percentile_250d'] is None
        assert '样本不足' in short['status_note']

        # Tool parity check for `get_lookthrough` and `get_volatility`
        lt_http = client.get('/api/analytics/lookthrough', params={'currency': 'USD', 'as_of': fixed_today.isoformat()}).json()
        tok = db.request_owner.set(owner)
        try:
            assert invoke_local_tool('get_lookthrough', {'currency': 'USD', 'as_of': fixed_today.isoformat()}) == lt_http
            assert invoke_local_tool('get_volatility', {'currency': 'USD', 'as_of': fixed_today.isoformat()}) == vbody
        finally:
            db.request_owner.reset(tok)
    finally:
        event.remove(db.engine, 'before_cursor_execute', _on_sql)

    assert executed_sql
    for stmt in executed_sql:
        assert stmt.split()[0] in {'SELECT', 'SHOW', 'SET', 'BEGIN'}, f'Non-readonly SQL executed: {stmt}'
