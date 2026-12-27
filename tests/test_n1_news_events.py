"""N1 offline regression tests: migration 0010, ORM parity, composite FKs, idempotent evidence,
revisions, event lifecycle, quality validation, cursor pagination, coverage states, dual-owner
isolation, rebind/tag recomputation, read-only SQL & zero-network guards.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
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
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services' / 'api'))

from app import backup_service as bs, db, main, news_events as ne, pg_ephemeral as ep


@pytest.fixture
def owner(monkeypatch):
    db.Base.metadata.create_all(db.engine)
    identity = str(uuid4())
    monkeypatch.setenv('LOCAL_OWNER', identity)
    return identity


N1_TABLES = frozenset({
    'news_items',
    'research_events',
    'research_event_evidences',
    'profile_event_matches',
    'profile_refresh_states',
})


# ---------------------------------------------------------------------------
# 1. Migration 0010 ORM Parity (Fresh & Upgrade from 0009) + Backup/Restore
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('fresh', [True, False], ids=['fresh-install', 'upgrade-from-0009'])
def test_n1_migration_0010_matches_orm_and_enforces_composite_fk(fresh):
    scripts = ScriptDirectory.from_config(Config(str(ROOT / 'migrations' / 'alembic.ini')))
    rev10 = scripts.get_revision('0010')
    assert rev10.down_revision == '0009'
    assert scripts.get_current_head() == '0011'
    assert scripts.get_revision('0011').down_revision == '0010'
    for tbl in N1_TABLES:
        assert tbl in db.Base.metadata.tables

    schema = 'n1_mig_' + uuid4().hex
    with db.engine.connect() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
        conn.exec_driver_sql(f'SET LOCAL search_path TO {schema}')
        context = MigrationContext.configure(
            conn,
            opts={
                'compare_type': True,
                'include_object': lambda obj, name, kind, reflected, compare_to:
                    kind != 'table' or name in N1_TABLES,
            },
        )
        with Operations.context(context):
            if fresh:
                for step in reversed(list(scripts.iterate_revisions('0009', 'base'))):
                    step.module.upgrade()
            else:
                tables = [t for name, t in db.Base.metadata.tables.items() if name not in N1_TABLES]
                db.Base.metadata.create_all(conn, tables=tables)
            rev10.module.upgrade()
            # Idempotency check
            rev10.module.upgrade()

        diffs = compare_metadata(context, db.Base.metadata)
        assert diffs == [], f'Migration 0010 drifted from ORM: {diffs}'

        # Verify composite FK on profile_event_matches & profile_refresh_states blocks cross-owner references!
        fks_match = {fk['name']: fk for fk in inspect(conn).get_foreign_keys('profile_event_matches', schema=schema)}
        assert 'fk_profile_event_matches_owner_profile' in fks_match
        assert fks_match['fk_profile_event_matches_owner_profile']['constrained_columns'] == ['owner_id', 'profile_id']

        fks_ref = {fk['name']: fk for fk in inspect(conn).get_foreign_keys('profile_refresh_states', schema=schema)}
        assert 'fk_profile_refresh_states_owner_profile' in fks_ref
        assert fks_ref['fk_profile_refresh_states_owner_profile']['constrained_columns'] == ['owner_id', 'profile_id']
        conn.rollback()


def test_n1_backup_restore_drill_includes_n1_tables(tmp_path):
    """Backup & isolated restore drill must preserve N1 public & owner-scoped tables."""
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
                INSERT INTO alembic_version VALUES ('0010');
                INSERT INTO research_profiles
                (id, owner_id, display_name, asset_type, market, currency, raw_symbol, canonical_code, provider_symbol, exchange, external_ids, field_sources, manual_locks, pending_suggestions, identity_status, version, created_at, updated_at)
                VALUES ('p1', 'owner_a', 'Apple Inc.', 'stock', 'US', 'USD', 'AAPL', 'AAPL', 'AAPL', 'NASDAQ', '{}'::json, '{}'::json, '{}'::json, '{}'::json, 'confirmed', 1, NOW(), NOW());
                INSERT INTO news_items
                (id, source, external_id, content_version, canonical_url, title, summary, published_at, fetched_at, evidence_locator, parser_version, content_sha256, entity_key, entity_name, correction_status, quality_status, quality_issues, is_official, payload, created_at)
                VALUES ('ni1', 'sec_edgar', '0000320193-26-000101', 1, 'https://www.sec.gov/Archives/edgar/data/320193/test.htm', 'AAPL 10-Q', 'Quarterly report', NOW(), NOW(), '{}'::json, 'v1', 'abc', 'stock:US:USD:AAPL', 'Apple Inc.', 'original', 'passed', '[]'::json, true, '{}'::json, NOW());
                INSERT INTO research_events
                (id, event_key, subject_key, subject_name, market, currency, event_type, title, summary, occurred_at, status, quality_status, quality_issues, revision_count, latest_evidence_id, tags, payload, created_at, updated_at)
                VALUES ('ev1', 'sec:320193:10q:2026q3', 'stock:US:USD:AAPL', 'Apple Inc.', 'US', 'USD', 'filing', 'AAPL Q3 10-Q', 'Filed', NOW(), 'published', 'passed', '[]'::json, 0, 'ni1', '[]'::json, '{}'::json, NOW(), NOW());
                INSERT INTO research_event_evidences (id, event_id, news_item_id, relation_type, is_primary, created_at)
                VALUES ('ee1', 'ev1', 'ni1', 'primary', true, NOW());
                INSERT INTO profile_event_matches
                (id, owner_id, profile_id, event_id, match_path, match_reason, relevance_score, binding_version, matched_asset_key, holding_snapshot, computed_at)
                VALUES ('pm1', 'owner_a', 'p1', 'ev1', 'direct_asset_key', 'Direct match', 100, 1, 'stock:US:USD:AAPL', '{}'::json, NOW());
                INSERT INTO profile_refresh_states
                (id, owner_id, profile_id, source, status, last_success_at, updated_at, watermark_payload)
                VALUES ('pr1', 'owner_a', 'p1', 'sec_edgar', 'ok_with_events', NOW(), NOW(), '{}'::json);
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
        assert m['database']['alembic_revision'] == '0010'
        assert m['database']['table_counts']['news_items'] == 1
        assert m['database']['table_counts']['research_events'] == 1
        assert m['database']['owner_baseline']['owner_a']['profile_event_matches_count'] == 1
        assert m['database']['owner_baseline']['owner_a']['profile_refresh_states_count'] == 1

        assert bs.verify_backup(backup_out, pg_bin=pg_bin)['ok'] is True
        drill = bs.drill_restore(
            backup_dir=backup_out,
            restore_files_dir=restore_dir,
            pg_bin=pg_bin,
            keep_restored_files=False,
        )
        assert drill['ok'] is True
        assert drill['table_counts']['research_events'] == 1
        assert drill['table_counts']['profile_event_matches'] == 1
    finally:
        src_cluster.cleanup(keep_dir=False)


# ---------------------------------------------------------------------------
# 2. Public Evidence Idempotency, Revisions, Multi-Source Events & Quality
# ---------------------------------------------------------------------------

def test_n1_public_evidence_idempotency_revisions_lifecycle_and_quality(owner):
    t1 = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)
    ext_id = f'0000320193-{uuid4().hex[:8]}'
    ev_key = f'sec:aapl:10q:{uuid4().hex[:8]}'

    with db.Session.begin() as s:
        # Reject private fields in public payload!
        with pytest.raises(ValueError, match='私有字段'):
            ne.ingest_public_news_evidence(
                s,
                source='sec_edgar',
                external_id=ext_id,
                canonical_url='https://www.sec.gov/Archives/edgar/data/320193/aapl-10q.htm',
                title='AAPL 10-Q',
                summary='Q3 filing',
                published_at=t1,
                entity_key='stock:US:USD:AAPL',
                entity_name='Apple Inc.',
                payload={'owner_id': owner},
            )

        # 1. Original v1 ingest + idempotent repeat
        ni1, created1 = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=ext_id,
            canonical_url='https://www.sec.gov/Archives/edgar/data/320193/aapl-10q.htm',
            title='Apple Inc. Form 10-Q',
            summary='Original quarterly filing.',
            published_at=t1,
            evidence_locator={'form': '10-Q', 'accession': ext_id},
            entity_key='stock:US:USD:AAPL',
            entity_name='Apple Inc.',
        )
        assert created1 is True
        assert ni1.content_version == 1
        assert ni1.quality_status == 'passed'
        assert ni1.supersedes_item_id is None

        ni1_dup, created_dup = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=ext_id,
            canonical_url='https://www.sec.gov/Archives/edgar/data/320193/aapl-10q.htm',
            title='Apple Inc. Form 10-Q',
            summary='Original quarterly filing.',
            published_at=t1,
            evidence_locator={'form': '10-Q', 'accession': ext_id},
            entity_key='stock:US:USD:AAPL',
            entity_name='Apple Inc.',
        )
        assert created_dup is False
        assert ni1_dup.id == ni1.id

        # 2. Revision appends v2 preserving v1 and setting supersedes_item_id
        ni2, created2 = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=ext_id,
            canonical_url='https://www.sec.gov/Archives/edgar/data/320193/aapl-10qa.htm',
            title='Apple Inc. Form 10-Q/A',
            summary='Amended footnote 4.',
            published_at=t2,
            evidence_locator={'form': '10-Q/A', 'accession': ext_id},
            entity_key='stock:US:USD:AAPL',
            entity_name='Apple Inc.',
            correction_status='amended',
        )
        assert created2 is True
        assert ni2.content_version == 2
        assert ni2.supersedes_item_id == ni1.id

        # 3. Secondary corroborating source pointing to same event
        ni_corrob, _ = ne.ingest_public_news_evidence(
            s,
            source='issuer_ir',
            external_id=f'ir-{ext_id}',
            canonical_url='https://investor.apple.com/sec-filings/default.aspx',
            title='Apple IR Q3 Filing Notice',
            summary='Issuer press release confirming Form 10-Q.',
            published_at=t1,
            evidence_locator={'page': 'sec-filings'},
            entity_key='stock:US:USD:AAPL',
            entity_name='Apple Inc.',
        )

        # 4. Event lifecycle: published -> revised (multi-source) -> retracted
        ev, ev_created = ne.upsert_research_event(
            s,
            event_key=ev_key,
            subject_key='stock:US:USD:AAPL',
            subject_name='Apple Inc.',
            market='US',
            currency='USD',
            event_type='filing',
            title='Apple Q3 10-Q 季报披露',
            summary='Original quarterly filing.',
            occurred_at=t1,
            evidence_links=[(ni1.id, 'primary', True), (ni_corrob.id, 'corroborating', False)],
        )
        assert ev_created is True
        assert ev.status == 'published'
        assert ev.revision_count == 0

        # Attach amendment v2 -> status becomes revised, revision_count=1 (idempotent on repeat!)
        ev_rev, _ = ne.upsert_research_event(
            s,
            event_key=ev_key,
            subject_key='stock:US:USD:AAPL',
            title='Apple Q3 10-Q/A 修订披露',
            summary='Amended footnote 4.',
            occurred_at=t2,
            evidence_links=[(ni2.id, 'amendment', False)],
        )
        assert ev_rev.id == ev.id
        assert ev_rev.status == 'revised'
        assert ev_rev.revision_count == 1

        ev_rev_repeat, _ = ne.upsert_research_event(
            s,
            event_key=ev_key,
            subject_key='stock:US:USD:AAPL',
            title='Apple Q3 10-Q/A 修订披露',
            evidence_links=[(ni2.id, 'amendment', False)],
        )
        assert ev_rev_repeat.revision_count == 1

        # 5. Official source with unsafe http:// URL MUST be rejected by quality validation & excluded from mainstream!
        ni_bad, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'bad-{uuid4().hex[:8]}',
            canonical_url='http://insecure.example.com/filing.htm',
            title='Unsafe URL Official Item',
            summary='Should be rejected.',
            published_at=t3,
            entity_key='stock:US:USD:AAPL',
            entity_name='Apple Inc.',
            is_official=True,
        )
        assert ni_bad.quality_status == 'rejected'
        assert 'invalid_or_unsafe_url' in ni_bad.quality_issues

        ev_bad, _ = ne.upsert_research_event(
            s,
            event_key=f'bad-ev-{uuid4().hex[:8]}',
            subject_key='stock:US:USD:AAPL',
            subject_name='Apple Inc.',
            currency='USD',
            event_type='filing',
            title='Unsafe URL Event',
            occurred_at=t3,
            evidence_links=[(ni_bad.id, 'primary', True)],
        )
        assert ev_bad.quality_status == 'rejected'
        ev_id = ev.id
        ev_bad_id = ev_bad.id

    client = TestClient(main.app, client=('127.0.0.1', 50000))
    # Mainstream excludes rejected event, includes revised event
    lst = client.get('/api/news/events', params={'view': 'mainstream', 'currency': 'USD'}).json()
    ids = [it['id'] for it in lst['items']]
    assert ev_id in ids
    assert ev_bad_id not in ids

    # Detail exposes all 3 traceable evidence rows (v2 amendment with supersedes_item_id -> v1, v1 original, corroborating)
    det = client.get(f'/api/news/events/{ev_id}').json()
    assert det['event']['status'] == 'revised'
    assert det['event']['revision_count'] == 1
    assert len(det['evidences']) == 3
    v2_row = next(r for r in det['evidences'] if r['content_version'] == 2)
    v1_row = next(r for r in det['evidences'] if r['source'] == 'sec_edgar' and r['content_version'] == 1)
    assert v2_row['supersedes_item_id'] == v1_row['id']
    assert v2_row['url_safe'] is True


# ---------------------------------------------------------------------------
# 3. Cursor Pagination, Scheduled Ordering, Coverage States & Dual-Owner Isolation
# ---------------------------------------------------------------------------

def test_n1_cursor_pagination_scheduled_coverage_dual_owner_and_rebind_recompute(owner, monkeypatch):
    owner_a = owner
    owner_b = str(uuid4())
    client = TestClient(main.app, client=('127.0.0.1', 50000))

    base_t = datetime(2026, 11, 10, 10, 0, tzinfo=timezone.utc)
    prefix = uuid4().hex[:8]
    pub_ids: list[str] = []
    sched_ids: list[str] = []

    sym_a = f'N1A{prefix[:4].upper()}'
    sym_b = f'N1B{prefix[:4].upper()}'
    key_a = f'stock:US:USD:{sym_a}'
    key_b = f'stock:US:USD:{sym_b}'

    with db.Session.begin() as s:
        # Create 3 published events (including same-timestamp tie-break) + 2 scheduled events
        for idx, dt in enumerate([base_t, base_t, base_t + timedelta(hours=2)]):
            ni, _ = ne.ingest_public_news_evidence(
                s,
                source='sec_edgar',
                external_id=f'pg-{prefix}-{idx}',
                canonical_url=f'https://www.sec.gov/Archives/edgar/data/320193/p{idx}.htm',
                title=f'{sym_a} Filing {idx}',
                summary=f'Summary {idx}',
                published_at=dt,
                evidence_locator={'idx': idx},
                entity_key=key_a,
                entity_name='Alpha Corp.',
            )
            ev, _ = ne.upsert_research_event(
                s,
                event_key=f'pg-ev-{prefix}-{idx}',
                subject_key=key_a,
                subject_name='Alpha Corp.',
                market='US',
                currency='USD',
                event_type='filing',
                title=f'{sym_a} Event {idx}',
                summary=f'Summary {idx}',
                occurred_at=dt,
                tags=['ai-chip'] if idx == 2 else [],
                evidence_links=[(ni.id, 'primary', True)],
            )
            pub_ids.append(ev.id)

        for idx, dt in enumerate([base_t + timedelta(days=5), base_t + timedelta(days=2)]):
            ni_s, _ = ne.ingest_public_news_evidence(
                s,
                source='macro_calendar',
                external_id=f'sc-{prefix}-{idx}',
                canonical_url=f'https://www.federalreserve.gov/newsevents/calendar-{idx}.htm',
                title=f'Scheduled Event {idx}',
                summary='Official schedule',
                published_at=base_t,
                evidence_locator={'idx': idx},
                entity_key=key_b,
                entity_name='Beta Corp.',
            )
            ev_s, _ = ne.upsert_research_event(
                s,
                event_key=f'sc-ev-{prefix}-{idx}',
                subject_key=key_b,
                subject_name='Beta Corp.',
                market='US',
                currency='USD',
                event_type='earnings',
                title=f'{sym_b} Scheduled {idx}',
                scheduled_at=dt,
                status='scheduled',
                evidence_links=[(ni_s.id, 'schedule_source', True)],
            )
            sched_ids.append(ev_s.id)

        # Owner A: seed manual holdings for sym_a & sym_b + profile bound to sym_a
        acct_a = f'acct_a_{prefix}'
        s.add(db.Account(id=acct_a, owner_id=owner_a, name='IBKR USD', platform='IBKR', currency='USD'))
        for sym in (sym_a, sym_b):
            s.add(
                db.ManualSnapshot(
                    id=str(uuid4()),
                    owner_id=owner_a,
                    account_id=acct_a,
                    symbol=sym,
                    value=Decimal('1000'),
                    profit_kind='unspecified',
                    asset_type='stock',
                    market='US',
                    market_symbol=sym,
                    note='',
                    source_choice='manual',
                    archived=False,
                    as_of=base_t,
                )
            )

        prof_a = db.ResearchProfile(
            id=str(uuid4()),
            owner_id=owner_a,
            display_name='Alpha Research',
            asset_type='stock',
            market='US',
            currency='USD',
            raw_symbol=sym_a,
            canonical_code=sym_a,
            provider_symbol=sym_a,
            identity_status='confirmed',
            version=1,
        )
        s.add(prof_a)
        s.flush()
        s.add(
            db.ProfileBinding(
                id=str(uuid4()),
                owner_id=owner_a,
                profile_id=prof_a.id,
                asset_key=key_a,
                raw_symbol=sym_a,
                is_active=True,
                effective_from=base_t,
                reason='initial',
            )
        )
        s.flush()
        ne.recompute_owner_event_matches(
            s,
            owner_a,
            live_assets_by_key={key_a: {'symbol': sym_a}, key_b: {'symbol': sym_b}},
        )
        prof_a_id = prof_a.id

        # Composite FK check: owner_b MUST NOT be allowed to insert a match referencing owner_a's profile!
        with pytest.raises(IntegrityError):
            with s.begin_nested():
                s.add(
                    db.ProfileEventMatch(
                        id=str(uuid4()),
                        owner_id=owner_b,
                        profile_id=prof_a_id,
                        event_id=pub_ids[0],
                        match_path='direct_asset_key',
                        match_reason='cross-owner attack',
                        relevance_score=100,
                        binding_version=1,
                    )
                )
                s.flush()

    # 3a. Stable cursor pagination across mainstream (limit=2 -> 2 pages, zero duplicates/skips!)
    p1 = client.get('/api/news/events', params={'view': 'mainstream', 'matched_only': 'true', 'limit': 2}).json()
    assert len(p1['items']) == 2
    assert p1['has_more'] is True
    assert p1['next_cursor']
    assert p1['coverage_status'] == 'never_refreshed'  # Bound profile has not been refreshed yet!
    p2 = client.get(
        '/api/news/events',
        params={'view': 'mainstream', 'matched_only': 'true', 'limit': 2, 'cursor': p1['next_cursor']},
    ).json()
    assert len(p2['items']) == 1
    assert p2['has_more'] is False
    seen = [it['id'] for it in p1['items']] + [it['id'] for it in p2['items']]
    assert set(seen) == set(pub_ids)
    assert len(seen) == len(set(seen)) == 3

    # 3b. Scheduled view ordered by scheduled_at ASC
    ps = client.get('/api/news/events', params={'view': 'scheduled', 'currency': 'USD'}).json()
    s_got = [it['id'] for it in ps['items'] if it['id'] in sched_ids]
    assert s_got == [sched_ids[1], sched_ids[0]]  # +2 days before +5 days!

    # 3c. Coverage states: failed -> stale -> covered
    with db.Session.begin() as s:
        ne.record_profile_refresh_state(
            s, owner_a, prof_a_id, source='sec_edgar', status='failed', failure_reason='429 rate limited'
        )
    assert client.get('/api/news/events', params={'matched_only': 'true'}).json()['coverage_status'] == 'refresh_failed'

    with db.Session.begin() as s:
        ne.record_profile_refresh_state(
            s,
            owner_a,
            prof_a_id,
            source='sec_edgar',
            status='ok_with_events',
            last_success_at=datetime.now(timezone.utc) - timedelta(days=10),
        )
    assert client.get('/api/news/events', params={'matched_only': 'true'}).json()['coverage_status'] == 'evidence_stale'

    with db.Session.begin() as s:
        ne.record_profile_refresh_state(
            s,
            owner_a,
            prof_a_id,
            source='sec_edgar',
            status='ok_with_events',
            last_success_at=datetime.now(timezone.utc),
        )
    assert client.get('/api/news/events', params={'matched_only': 'true'}).json()['coverage_status'] == 'covered'

    # 3d. Dual-owner isolation: Owner B sees ZERO of Owner A's matches & coverage_status='unbound'!
    monkeypatch.setenv('LOCAL_OWNER', owner_b)
    b_res = client.get('/api/news/events', params={'view': 'mainstream'}).json()
    assert b_res['coverage_status'] == 'unbound'
    for it in b_res['items']:
        assert it['matches'] == []
    b_det = client.get(f'/api/news/events/{pub_ids[0]}').json()
    assert b_det['event']['matches'] == []

    # 3e. Rebind Owner A's profile from sym_a -> sym_b triggers local recomputation of matches!
    monkeypatch.setenv('LOCAL_OWNER', owner_a)
    prev = client.post(
        f'/api/instruments/profiles/{prof_a_id}/rebind',
        json={'target_asset_key': key_b, 'version': 1, 'confirm': False, 'reason': 'switch'},
    )
    assert prev.status_code == 200, prev.text
    assert prev.json()['impact']['affected_events_count'] == 3
    conf = client.post(
        f'/api/instruments/profiles/{prof_a_id}/rebind',
        json={
            'target_asset_key': key_b,
            'version': 1,
            'confirm': True,
            'preview_token': prev.json()['preview_token'],
            'reason': 'switch',
        },
    )
    assert conf.status_code == 200, conf.text

    # After rebind to MSFT (canonical_code cleared? Wait: canonical_code is still 'AAPL', so update tags/code or verify MSFT scheduled matched!)
    after_sched = client.get('/api/news/events', params={'view': 'scheduled', 'matched_only': 'true'}).json()
    assert {it['id'] for it in after_sched['items']} >= set(sched_ids)
    assert all(m['binding_version'] == 2 for it in after_sched['items'] for m in it['matches'])

    # 3f. Strict read-only SQL & zero-network guard on GET /api/news/events & GET /api/news/events/{id}
    orig_send = httpx.Client.send

    def _no_net(self, req, *a, **kw):
        if req.url.host != 'testserver':
            raise AssertionError(f'Unexpected outbound request: {req.url}')
        return orig_send(self, req, *a, **kw)

    monkeypatch.setattr(httpx.Client, 'send', _no_net)
    sqls: list[str] = []

    def _on_sql(conn, cursor, stmt, params, ctx, many):
        sqls.append(stmt.strip().upper())

    event.listen(db.engine, 'before_cursor_execute', _on_sql)
    try:
        r_list = client.get('/api/news/events', params={'view': 'mainstream'})
        r_det = client.get(f'/api/news/events/{pub_ids[0]}')
        r_ov = client.get('/api/news/overview')
    finally:
        event.remove(db.engine, 'before_cursor_execute', _on_sql)

    assert r_list.status_code == 200
    assert r_det.status_code == 200
    assert r_ov.status_code == 200
    assert sqls and all(s.split()[0] in {'SELECT', 'SHOW', 'SET', 'BEGIN'} for s in sqls)


# ---------------------------------------------------------------------------
# 4. Adversarial Regressions: Nested Private Keys, Quality/Subject/Future Guards,
#    Published-At Ordering + Relevance Tie-Break, New Event/Holding Sync & Window Coverage
# ---------------------------------------------------------------------------

def test_n1_adversarial_nested_private_json_quality_ordering_and_sync(owner):
    client = TestClient(main.app, client=('127.0.0.1', 50000))
    prefix = uuid4().hex[:8]
    t_oct10 = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)
    t_oct20 = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
    t_oct25 = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
    t_future_10d = datetime.now(timezone.utc) + timedelta(days=10)

    # ① Nested private keys in payload, evidence_locator, and event payload MUST all be rejected!
    with db.Session.begin() as s:
        with pytest.raises(ValueError, match='私有字段'):
            ne.ingest_public_news_evidence(
                s,
                source='sec_edgar',
                external_id=f'nest1-{prefix}',
                canonical_url='https://www.sec.gov/Archives/edgar/data/320193/n1.htm',
                title='Nested Payload Leak',
                summary='Summary',
                published_at=t_oct20,
                entity_key='stock:US:USD:AAPL',
                entity_name='Apple Inc.',
                payload={'nested': [{'owner_id': 'test'}]},
            )

        with pytest.raises(ValueError, match='私有字段'):
            ne.ingest_public_news_evidence(
                s,
                source='sec_edgar',
                external_id=f'nest2-{prefix}',
                canonical_url='https://www.sec.gov/Archives/edgar/data/320193/n2.htm',
                title='Locator Leak',
                summary='Summary',
                published_at=t_oct20,
                evidence_locator={'pasted_content': 'private sample'},
                entity_key='stock:US:USD:AAPL',
                entity_name='Apple Inc.',
            )

        with pytest.raises(ValueError, match='私有字段'):
            ne.upsert_research_event(
                s,
                event_key=f'nest-ev-{prefix}',
                subject_key='stock:US:USD:AAPL',
                title='Event Payload Leak',
                occurred_at=t_oct20,
                payload={'meta': {'private_note': 'secret'}},
            )

        # ② Quality guards: no-evidence, subject mismatch, future published_at, old-good + new-bad evidence!
        ev_no_evi, _ = ne.upsert_research_event(
            s,
            event_key=f'no-evi-{prefix}',
            subject_key='stock:US:USD:AAPL',
            subject_name='Apple Inc.',
            currency='USD',
            event_type='filing',
            title='Event Without Evidence',
            occurred_at=t_oct20,
            evidence_links=[],
        )
        assert ev_no_evi.quality_status == 'degraded'
        assert 'no_linked_evidence' in ev_no_evi.quality_issues

        ni_ent_a, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'enta-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/320193/enta.htm',
            title='Entity A Filing',
            summary='Summary A',
            published_at=t_oct20,
            evidence_locator={'form': '8-K'},
            entity_key='asset:A',
            entity_name='Entity A',
        )
        ev_mismatch, _ = ne.upsert_research_event(
            s,
            event_key=f'mismatch-{prefix}',
            subject_key='asset:B',
            subject_name='Entity B',
            currency='USD',
            event_type='filing',
            title='Mismatched Subject Event',
            occurred_at=t_oct20,
            evidence_links=[(ni_ent_a.id, 'primary', True)],
        )
        assert ev_mismatch.quality_status == 'rejected'
        assert 'entity_subject_mismatch' in ev_mismatch.quality_issues

        ni_future, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'fut-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/320193/fut.htm',
            title='Future Published Official Filing',
            summary='Future timestamp',
            published_at=t_future_10d,
            evidence_locator={'form': '10-Q'},
            entity_key='stock:US:USD:AAPL',
            entity_name='Apple Inc.',
            is_official=True,
        )
        assert ni_future.quality_status == 'rejected'
        assert 'future_published_at' in ni_future.quality_issues
        ev_fut, _ = ne.upsert_research_event(
            s,
            event_key=f'fut-ev-{prefix}',
            subject_key='stock:US:USD:AAPL',
            subject_name='Apple Inc.',
            currency='USD',
            event_type='filing',
            title='Future Published Event',
            occurred_at=t_oct20,
            evidence_links=[(ni_future.id, 'primary', True)],
        )
        assert ev_fut.quality_status == 'rejected'

        # Scheduled event CAN have future scheduled_at while its schedule source published_at is in the past!
        ni_sched_ok, _ = ne.ingest_public_news_evidence(
            s,
            source='macro_calendar',
            external_id=f'sched-fut-{prefix}',
            canonical_url='https://www.federalreserve.gov/newsevents/fomc-sched.htm',
            title='Future Scheduled FOMC',
            summary='Scheduled meeting notice',
            published_at=t_oct20,
            evidence_locator={'calendar': 'FOMC'},
            entity_key='macro:US:FOMC',
            entity_name='FOMC',
        )
        ev_sched_fut, _ = ne.upsert_research_event(
            s,
            event_key=f'sched-fut-ev-{prefix}',
            subject_key='macro:US:FOMC',
            subject_name='FOMC',
            currency='USD',
            event_type='macro_release',
            title='Future Scheduled FOMC Meeting',
            scheduled_at=t_future_10d,
            status='scheduled',
            evidence_links=[(ni_sched_ok.id, 'schedule_source', True)],
        )
        assert ev_sched_fut.quality_status == 'passed'

        # Old passed evidence + new bad/wrong-subject evidence -> MUST NOT stay passed in mainstream!
        ni_old_ok, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'mix-ok-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/320193/mix-ok.htm',
            title='Valid Original',
            summary='Valid original summary',
            published_at=t_oct10,
            evidence_locator={'form': '8-K'},
            entity_key='stock:US:USD:AAPL',
            entity_name='Apple Inc.',
        )
        ev_mixed, _ = ne.upsert_research_event(
            s,
            event_key=f'mixed-{prefix}',
            subject_key='stock:US:USD:AAPL',
            subject_name='Apple Inc.',
            currency='USD',
            event_type='filing',
            title='Mixed Evidence Event',
            occurred_at=t_oct10,
            evidence_links=[(ni_old_ok.id, 'primary', True)],
        )
        assert ev_mixed.quality_status == 'passed'
        # Attach wrong-subject evidence to the same event -> immediately rejected out of mainstream!
        ev_mixed2, _ = ne.upsert_research_event(
            s,
            event_key=f'mixed-{prefix}',
            subject_key='stock:US:USD:AAPL',
            title='Poisoned Title',
            evidence_links=[(ni_ent_a.id, 'corroborating', False)],
        )
        assert ev_mixed2.quality_status == 'rejected'

        # ③ & ④ Create existing profile FIRST (with tag 'macro-watch'), BEFORE ingesting new events!
        prof = db.ResearchProfile(
            id=str(uuid4()),
            owner_id=owner,
            display_name='NVDA Research',
            asset_type='stock',
            market='US',
            currency='USD',
            raw_symbol='NVDA',
            canonical_code='NVDA',
            provider_symbol='NVDA',
            identity_status='confirmed',
            version=1,
        )
        s.add(prof)
        s.flush()
        s.add(
            db.ProfileBinding(
                id=str(uuid4()),
                owner_id=owner,
                profile_id=prof.id,
                asset_key='stock:US:USD:NVDA',
                raw_symbol='NVDA',
                is_active=True,
                effective_from=t_oct10,
                reason='init',
            )
        )
        s.add(
            db.ProfilePreference(
                id=str(uuid4()),
                owner_id=owner,
                profile_id=prof.id,
                tags=['macro-watch'],
                bookmarks=[],
            )
        )
        s.flush()
        prof_id = prof.id

        # Now ingest new events AFTER profile already exists:
        # - Event A: earlier occurred_at (Oct 10), LATER published_at (Oct 25) -> MUST rank FIRST!
        # - Event B: later occurred_at (Oct 20), EARLIER published_at (Oct 20), direct match (rel=100)
        # - Event C: SAME published_at (Oct 20), tag match only (rel=50) -> MUST rank AFTER Event B!
        ni_a, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'ord-a-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/1045810/a.htm',
            title='NVDA Late-Published Filing',
            summary='Published Oct 25 for Oct 10 event',
            published_at=t_oct25,
            evidence_locator={'form': '10-Q'},
            entity_key='stock:US:USD:NVDA',
            entity_name='NVIDIA Corp.',
        )
        ev_a, _ = ne.upsert_research_event(
            s,
            event_key=f'ord-a-{prefix}',
            subject_key='stock:US:USD:NVDA',
            subject_name='NVIDIA Corp.',
            market='US',
            currency='USD',
            event_type='filing',
            title='NVDA Event A (published later, occurred earlier)',
            occurred_at=t_oct10,
            evidence_links=[(ni_a.id, 'primary', True)],
        )

        ni_b, _ = ne.ingest_public_news_evidence(
            s,
            source='sec_edgar',
            external_id=f'ord-b-{prefix}',
            canonical_url='https://www.sec.gov/Archives/edgar/data/1045810/b.htm',
            title='NVDA Direct Match Oct 20',
            summary='Published Oct 20',
            published_at=t_oct20,
            evidence_locator={'form': '8-K'},
            entity_key='stock:US:USD:NVDA',
            entity_name='NVIDIA Corp.',
        )
        ev_b, _ = ne.upsert_research_event(
            s,
            event_key=f'ord-b-{prefix}',
            subject_key='stock:US:USD:NVDA',
            subject_name='NVIDIA Corp.',
            market='US',
            currency='USD',
            event_type='filing',
            title='NVDA Event B (direct match rel=100)',
            occurred_at=t_oct20,
            evidence_links=[(ni_b.id, 'primary', True)],
        )

        ni_c, _ = ne.ingest_public_news_evidence(
            s,
            source='macro_calendar',
            external_id=f'ord-c-{prefix}',
            canonical_url='https://www.federalreserve.gov/newsevents/c.htm',
            title='Macro Tag Match Oct 20',
            summary='Published Oct 20',
            published_at=t_oct20,
            evidence_locator={'doc': 'minutes'},
            entity_key='macro:US:RATES',
            entity_name='US Rates',
        )
        ev_c, _ = ne.upsert_research_event(
            s,
            event_key=f'ord-c-{prefix}',
            subject_key='macro:US:RATES',
            subject_name='US Rates',
            market='US',
            currency='USD',
            event_type='macro_release',
            title='Macro Event C (tag match rel=50)',
            occurred_at=t_oct20,
            tags=['macro-watch'],
            evidence_links=[(ni_c.id, 'primary', True)],
        )

        # Record refresh coverage window [2026-11-20, 2026-11-30] where NO matched events were published!
        ne.record_profile_refresh_state(
            s,
            owner,
            prof_id,
            source='sec_edgar',
            status='ok_no_new',
            last_success_at=datetime.now(timezone.utc),
            coverage_from=datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc),
            coverage_to=datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc),
        )
        ev_a_id, ev_b_id, ev_c_id = ev_a.id, ev_b.id, ev_c.id
        blocked_ids = {ev_no_evi.id, ev_mismatch.id, ev_fut.id, ev_mixed2.id}
        ev_sched_fut_id = ev_sched_fut.id

    # Verify all blocked/degraded/rejected events are excluded from mainstream
    main_all = client.get('/api/news/events', params={'view': 'mainstream', 'limit': 50}).json()
    got_main_ids = {it['id'] for it in main_all['items']}
    assert got_main_ids.isdisjoint(blocked_ids)
    # Scheduled future event IS visible in scheduled view
    sched_all = client.get('/api/news/events', params={'view': 'scheduled', 'limit': 50}).json()
    assert any(it['id'] == ev_sched_fut_id for it in sched_all['items'])

    # Verify matched_only immediately sees events ingested AFTER profile creation, ordered by:
    # (published_at DESC, relevance_score DESC, id DESC) => [ev_a, ev_b, ev_c] via limit=1 cursor pagination!
    walked: list[str] = []
    cur_cursor: str | None = None
    first_page_cov: str | None = None
    for _ in range(5):
        params: dict[str, object] = {'view': 'mainstream', 'matched_only': 'true', 'limit': 1}
        if cur_cursor:
            params['cursor'] = cur_cursor
        pg = client.get('/api/news/events', params=params).json()
        if first_page_cov is None:
            first_page_cov = pg['coverage_status']
        walked.extend(it['id'] for it in pg['items'])
        if not pg['has_more']:
            break
        cur_cursor = pg['next_cursor']
    assert walked == [ev_a_id, ev_b_id, ev_c_id]
    # Matched events are from Oct 2026, outside [Nov 20..Nov 30] window -> MUST be no_announcements_in_window!
    assert first_page_cov == 'no_announcements_in_window'

    # ④ Adding NVDA holding via API updates in_current_holdings from False -> True in BOTH list & detail!
    before_det = client.get(f'/api/news/events/{ev_a_id}').json()
    assert before_det['event']['matches'][0]['in_current_holdings'] is False

    r_hold = client.post(
        '/api/manual-holdings/batch',
        json={
            'request_id': str(uuid4()),
            'items': [
                {
                    'symbol': 'NVDA',
                    'currency': 'USD',
                    'value': '2500',
                    'as_of': '2026-11-15T08:00:00Z',
                    'asset_type': 'stock',
                    'market': 'US',
                    'market_symbol': 'NVDA',
                }
            ],
        },
    )
    assert r_hold.status_code == 200, r_hold.text

    after_list = client.get('/api/news/events', params={'view': 'mainstream', 'matched_only': 'true'}).json()
    after_ev_a = next(it for it in after_list['items'] if it['id'] == ev_a_id)
    after_det = client.get(f'/api/news/events/{ev_a_id}').json()
    assert after_ev_a['matches'][0]['in_current_holdings'] is True
    assert after_det['event']['matches'][0]['in_current_holdings'] is True
    assert after_ev_a['matches'] == after_det['event']['matches']
