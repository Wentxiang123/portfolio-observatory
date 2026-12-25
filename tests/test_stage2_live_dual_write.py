"""Stage 2 Step 1 tests: incremental dual-write for live curve, per-asset curve & FX snapshots (isolated PG)."""
from __future__ import annotations

import os
from pathlib import Path
import sys

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker
import uuid

ROOT = Path(__file__).resolve().parents[1]
API_DIR = ROOT / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from app import db as app_db  # noqa: E402
from app import v3_models as v3m  # noqa: E402
from app import v3_relational as v3r  # noqa: E402


def _make_doc(day: str, cver: int, pts: list[dict], fx_close: dict) -> dict:
    return {
        'schema': 2,
        'date': day,
        'curve_version': cver,
        'latest_seq': max((int(p['seq']) for p in pts), default=0),
        'fx_open': {'rates': {'USD': '1', 'CNY': '7.20'}, 'as_of_date': '2026-12-19'},
        'fx_close': fx_close,
        'points': pts,
    }


def _make_sub(day: str, cver: int, asset_pts: list[dict]) -> dict:
    return {
        'schema': 2,
        'date': day,
        'curve_version': cver,
        'latest_seq': len(asset_pts),
        'assets': {
            'stock:US:USD:AAPL': {
                'symbol': 'AAPL',
                'currency': 'USD',
                'points': asset_pts,
            }
        },
    }


def test_sync_live_day_v3_incremental_tail_fx_dedup_and_gap_repair():
    assert os.environ.get('TEST_DB_ISOLATED_RUNNER') == '1'
    admin_eng = create_engine(os.environ['TEST_DATABASE_URL'])
    schema = 'test_s2l_' + uuid.uuid4().hex[:10]
    with admin_eng.begin() as c:
        c.execute(text(f'CREATE SCHEMA {schema}'))
    eng = create_engine(os.environ['TEST_DATABASE_URL'] + f'?options=-csearch_path%3D{schema}')
    TestSession = sessionmaker(eng, expire_on_commit=False)
    app_db.Base.metadata.create_all(eng)
    owner = 'owner_s2_live'
    day = '2026-12-20'
    fx1 = {'rates': {'USD': '1', 'CNY': '7.20'}, 'as_of_date': '2026-12-20'}
    fx2 = {'rates': {'USD': '1', 'CNY': '7.25'}, 'as_of_date': '2026-12-20'}

    try:
        # 1. Initial day write (3 points sharing 1 FX snapshot)
        pts1 = [
            {'ts': 1766190000, 'seq': 1, 'fx': fx1, 'by_currency': {'USD': {'total_assets': '1000'}}},
            {'ts': 1766190060, 'seq': 2, 'fx': fx1, 'by_currency': {'USD': {'total_assets': '1005'}}},
            {'ts': 1766190120, 'seq': 3, 'fx': fx1, 'by_currency': {'USD': {'total_assets': '1010'}}},
        ]
        apts1 = [
            {'ts': 1766190000, 'val': '1000', 'pnl': '0'},
            {'ts': 1766190060, 'val': '1005', 'pnl': '5'},
            {'ts': 1766190120, 'val': '1010', 'pnl': '10'},
        ]
        with TestSession.begin() as s:
            st1 = v3r.sync_live_day_v3(s, owner, day, _make_doc(day, 1, pts1, fx1), _make_sub(day, 1, apts1))
        assert st1['skipped'] is False
        assert st1['full_main'] is True
        assert st1['main_points_written'] == 3
        assert st1['asset_points_written'] == 3
        assert st1['fx_snapshots_upserted'] == 2  # fx_open (12-19) + fx1 (12-20), deduplicated across 3 pts!

        # 2. Normal 30s tick appends 1 new tail point -> MUST ONLY write tail (`ts >= max_ts`), NOT full day!
        pts2 = pts1 + [
            {'ts': 1766190180, 'seq': 4, 'fx': fx1, 'by_currency': {'USD': {'total_assets': '1015'}}},
        ]
        apts2 = apts1 + [
            {'ts': 1766190180, 'val': '1015', 'pnl': '15'},
        ]
        with TestSession.begin() as s:
            st2 = v3r.sync_live_day_v3(s, owner, day, _make_doc(day, 1, pts2, fx1), _make_sub(day, 1, apts2))
        assert st2['full_main'] is False
        assert st2['main_points_written'] == 2  # existing max_ts refresh + 1 new tail point!
        assert st2['asset_points_written'] == 2
        with TestSession() as s:
            day_id = s.scalar(
                select(v3m.PortfolioCurveDayRow.id).where(
                    v3m.PortfolioCurveDayRow.owner_id == owner,
                    v3m.PortfolioCurveDayRow.trading_date == v3r.date.fromisoformat(day),
                )
            )
            assert s.execute(select(func.count()).select_from(v3m.PortfolioCurvePointRow).where(v3m.PortfolioCurvePointRow.curve_day_id == day_id)).scalar() == 4
            assert s.execute(select(func.count()).select_from(v3m.AssetCurvePointRow).where(v3m.AssetCurvePointRow.curve_day_id == day_id)).scalar() == 4
            fx_ids = {
                fid for (fid,) in s.execute(
                    select(v3m.PortfolioCurvePointRow.fx_snapshot_id).where(v3m.PortfolioCurvePointRow.curve_day_id == day_id)
                ).all() if fid
            }
            day_row = s.get(v3m.PortfolioCurveDayRow, day_id)
            fx_ids.update(x for x in (day_row.fx_open_snapshot_id, day_row.fx_close_snapshot_id) if x)
            assert len(fx_ids) == 2

        # 3. Internal gap repair inserts a historical point in the middle with new FX -> auto-switches to full sync!
        pts3 = [
            pts1[0],
            {'ts': 1766190030, 'seq': 5, 'fx': fx2, 'by_currency': {'USD': {'total_assets': '1002'}}, 'backfilled': True},
            pts1[1], pts1[2], pts2[3],
        ]
        apts3 = [
            apts1[0],
            {'ts': 1766190030, 'val': '1002', 'pnl': '2', 'backfilled': True},
            apts1[1], apts1[2], apts2[3],
        ]
        with TestSession.begin() as s:
            st3 = v3r.sync_live_day_v3(s, owner, day, _make_doc(day, 1, pts3, fx2), _make_sub(day, 1, apts3))
        assert st3['full_main'] is True
        assert st3['main_points_written'] == 5
        assert st3['asset_points_written'] == 5
        with TestSession() as s:
            assert s.execute(select(func.count()).select_from(v3m.PortfolioCurvePointRow).where(v3m.PortfolioCurvePointRow.curve_day_id == day_id)).scalar() == 5
            assert s.execute(select(func.count()).select_from(v3m.AssetCurvePointRow).where(v3m.AssetCurvePointRow.curve_day_id == day_id)).scalar() == 5
            fx_ids3 = {
                fid for (fid,) in s.execute(
                    select(v3m.PortfolioCurvePointRow.fx_snapshot_id).where(v3m.PortfolioCurvePointRow.curve_day_id == day_id)
                ).all() if fid
            }
            day_row3 = s.get(v3m.PortfolioCurveDayRow, day_id)
            fx_ids3.update(x for x in (day_row3.fx_open_snapshot_id, day_row3.fx_close_snapshot_id) if x)
            assert len(fx_ids3) == 3

        # 4. Write matching legacy settings docs -> `verify_v3_parity` MUST return ok=True with zero diffs!
        with TestSession.begin() as s:
            s.add(app_db.Setting(key=f'portfolio_live:{owner}:{day}', value=_make_doc(day, 1, pts3, fx2)))
            s.add(app_db.Setting(key=f'livepnl_assets:{owner}:{day}', value=_make_sub(day, 1, apts3)))
        with TestSession() as s:
            parity = v3r.verify_v3_parity(s, owner_filter=owner)
        assert parity['ok'] is True, parity
        assert parity['counts']['portfolio_curve_points'] == 5
        assert parity['counts']['asset_curve_points'] == 5
        assert parity['counts']['fx_snapshots'] >= 3
        # 5. Trim/coalesce removes a stale point -> MUST prune ghost row so v3 never exceeds legacy!
        pts4 = [pts3[0], pts3[2], pts3[3], pts3[4]]
        apts4 = [apts3[0], apts3[2], apts3[3], apts3[4]]
        with TestSession.begin() as s:
            st4 = v3r.sync_live_day_v3(s, owner, day, _make_doc(day, 1, pts4, fx2), _make_sub(day, 1, apts4))
        assert st4['full_main'] is True
        with TestSession.begin() as s:
            s.get(app_db.Setting, f'portfolio_live:{owner}:{day}').value = _make_doc(day, 1, pts4, fx2)
            s.get(app_db.Setting, f'livepnl_assets:{owner}:{day}').value = _make_sub(day, 1, apts4)
        with TestSession() as s:
            p4 = v3r.verify_v3_parity(s, owner_filter=owner)
        assert p4['ok'] is True, p4
        assert p4['counts']['portfolio_curve_points'] == 4
        assert p4['counts']['asset_curve_points'] == 4
    finally:
        eng.dispose()
        with admin_eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        admin_eng.dispose()
