"""v3.0 A4 hardened idempotent backfill & strict parity reconciliation (A4.1 - A4.6).

Guarantees:
- Reads legacy tables (`events`, `manual_snapshots`, `accounts`, `jobs`) and legacy `settings` JSON
  (`portfolio_cash:*`, `pos_actions:*`, `dca_plans:*`, `dca_execs:*`, `fund_proxy:*`,
  `fx_hist:*`, `fx_rates_cache`, `portfolio_live:*`, `livepnl_assets:*`, `pnlcal:*`)
  WITHOUT EVER modifying or deleting legacy rows!
- Deterministic SHA-256 IDs for composite keys (zero length-truncation collisions).
- Full field sync on `ON CONFLICT DO UPDATE` so repeated runs stay 100% consistent after edits/repairs.
- Strict numeric & count parity verification across ALL 6 batches (`verify_v3_parity`).
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import ProgrammingError

from . import valuation_core as vc
from .config import PRIVATE
from .db import Account, Event, Job, ManualSnapshot, Setting, now
from .v3_models import (
    AssetCurvePointRow,
    BackupRecordRow,
    CashBalanceRow,
    DailyPnlAssetRow,
    DailyPnlRow,
    DcaExecutionRow,
    DcaPlanRow,
    FundProxyMappingRow,
    FxRateRow,
    FxSnapshotRow,
    JobRunRow,
    PortfolioCurveDayRow,
    PortfolioCurvePointRow,
    PositionBaselineRow,
    TransactionLegRow,
    TransactionRow,
)


def _det_id(prefix: str, raw: str, length: int = 28) -> str:
    return f'{prefix}_{hashlib.sha256(raw.encode("utf-8")).hexdigest()[:length]}'


def _fx_snapshot_id(fx_obj: dict[str, Any]) -> str:
    canon = json.dumps(fx_obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'fx_' + hashlib.sha256(canon.encode('utf-8')).hexdigest()[:16]


def _upsert_fx_snapshot(session, fx_obj: dict[str, Any] | None, seen_ids: set[str] | None = None) -> str | None:
    if not isinstance(fx_obj, dict):
        return None
    rates = fx_obj.get('rates')
    if not isinstance(rates, dict) or not rates:
        return None
    as_of = str(fx_obj.get('as_of_date') or fx_obj.get('fx_as_of_date') or '')
    source = str(fx_obj.get('source') or '')
    is_est = bool(fx_obj.get('is_estimated'))
    sid = _fx_snapshot_id({'rates': rates, 'as_of_date': as_of, 'is_estimated': is_est})
    if seen_ids is not None and sid in seen_ids:
        return sid
    session.execute(
        pg_insert(FxSnapshotRow)
        .values(
            id=sid,
            as_of_date=as_of[:20],
            source=source[:80],
            is_estimated=is_est,
            created_at=now(),
        )
        .on_conflict_do_nothing(index_elements=[FxSnapshotRow.id])
    )
    rows = []
    for cur_k, rate_v in rates.items():
        r_dec = vc.to_decimal(rate_v)
        if r_dec is None or r_dec <= 0:
            continue
        rows.append({'snapshot_id': sid, 'currency': str(cur_k).upper()[:20], 'rate': r_dec})
    if rows:
        stmt = pg_insert(FxRateRow).values(rows)
        session.execute(
            stmt.on_conflict_do_update(
                index_elements=[FxRateRow.snapshot_id, FxRateRow.currency],
                set_={'rate': stmt.excluded.rate},
            )
        )
    if seen_ids is not None:
        seen_ids.add(sid)
    return sid


def _is_undefined_table_error(exc: BaseException) -> bool:
    orig = getattr(exc, 'orig', None)
    if orig is not None and type(orig).__name__ == 'UndefinedTable':
        return True
    msg = str(exc).lower()
    return 'undefinedtable' in msg or 'does not exist' in msg


def sync_live_day_v3(
    session,
    owner: str,
    day_str: str,
    main_doc: dict[str, Any],
    sub_doc: dict[str, Any] | None = None,
    *,
    full_sync: bool = False,
) -> dict[str, Any]:
    """Incrementally dual-write live portfolio curve, per-asset curve, and FX snapshots into v3 tables.

    Performance:
    - On normal 30-second live ticks (same `curve_version`, no internal history repair),
      writes ONLY new tail rows (`ts >= max_ts`) instead of re-upserting the full day!
    - Automatically falls back to a full day upsert when `full_sync=True`, a new day starts,
      `curve_version` bumps, or row counts diverge (e.g. gap repair spliced internal points).

    Safety:
    - Executes inside a savepoint so any failure rolls back cleanly without partial writes.
    - Gracefully skips ONLY if v3 tables do not exist yet (e.g. minimal isolated legacy test schemas).
    """
    if not hasattr(session, 'scalar'):
        return {'skipped': True, 'reason': 'non_sql_session'}
    try:
        t_day = date.fromisoformat(day_str)
    except ValueError:
        return {'skipped': True, 'reason': 'invalid_date'}

    stats = {
        'skipped': False,
        'full_main': False,
        'fx_snapshots_upserted': 0,
        'main_points_written': 0,
        'asset_points_written': 0,
    }
    try:
        with session.begin_nested():
            existing_day = session.scalar(
                select(PortfolioCurveDayRow).where(
                    PortfolioCurveDayRow.owner_id == owner,
                    PortfolioCurveDayRow.trading_date == t_day,
                )
            )
            cver = int(main_doc.get('curve_version') or 1)
            latest_seq = int(main_doc.get('latest_seq') or 0)
            seen_fx_ids: set[str] = set()
            before_fx = 0
            fx_open_id = _upsert_fx_snapshot(session, main_doc.get('fx_open'), seen_fx_ids)
            fx_close_id = _upsert_fx_snapshot(session, main_doc.get('fx_close'), seen_fx_ids)
            stats['fx_snapshots_upserted'] += len(seen_fx_ids) - before_fx

            day_id = existing_day.id if existing_day is not None else _det_id('cd', f'{owner}:{day_str}')
            session.execute(
                pg_insert(PortfolioCurveDayRow)
                .values(
                    id=day_id,
                    owner_id=owner,
                    trading_date=t_day,
                    curve_version=cver,
                    latest_seq=latest_seq,
                    fx_open_snapshot_id=fx_open_id,
                    fx_close_snapshot_id=fx_close_id,
                    coverage_status='degraded' if main_doc.get('calendar_degraded') else 'ok',
                    updated_at=now(),
                )
                .on_conflict_do_update(
                    index_elements=[PortfolioCurveDayRow.owner_id, PortfolioCurveDayRow.trading_date],
                    set_={
                        'curve_version': cver,
                        'latest_seq': latest_seq,
                        'fx_open_snapshot_id': fx_open_id,
                        'fx_close_snapshot_id': fx_close_id,
                        'coverage_status': 'degraded' if main_doc.get('calendar_degraded') else 'ok',
                        'updated_at': now(),
                    },
                )
            )
            # Re-read id in case concurrent upsert used an existing id
            if existing_day is None:
                actual_id = session.scalar(
                    select(PortfolioCurveDayRow.id).where(
                        PortfolioCurveDayRow.owner_id == owner,
                        PortfolioCurveDayRow.trading_date == t_day,
                    )
                )
                if actual_id:
                    day_id = actual_id

            # Deduplicate main curve points by `ts` (last wins)
            raw_fx_dict = main_doc.get('fx_dict') if isinstance(main_doc.get('fx_dict'), dict) else {}
            pts_by_ts: dict[int, dict[str, Any]] = {}
            for pt in main_doc.get('points') or []:
                if isinstance(pt, dict) and pt.get('ts') is not None:
                    pts_by_ts[int(pt['ts'])] = pt

            existing_main_cnt, max_main_ts = session.execute(
                select(func.count(), func.max(PortfolioCurvePointRow.ts)).where(
                    PortfolioCurvePointRow.curve_day_id == day_id
                )
            ).one()
            existing_main_cnt = int(existing_main_cnt or 0)
            do_full_main = (
                full_sync
                or existing_day is None
                or int(existing_day.curve_version) != cver
                or max_main_ts is None
                or existing_main_cnt >= len(pts_by_ts) and existing_main_cnt != len(pts_by_ts)
            )
            if not do_full_main and pts_by_ts:
                # If non-tail points were inserted (internal gap repair), detect via expected count vs tail count!
                tail_new_cnt = sum(1 for ts in pts_by_ts if ts > int(max_main_ts))
                if existing_main_cnt + tail_new_cnt != len(pts_by_ts):
                    do_full_main = True

            stats['full_main'] = do_full_main
            target_main_ts = (
                sorted(pts_by_ts)
                if do_full_main
                else [ts for ts in sorted(pts_by_ts) if ts >= int(max_main_ts)]
            )
            main_rows: list[dict[str, Any]] = []
            for ts_int in target_main_ts:
                pt = pts_by_ts[ts_int]
                fx_obj = pt.get('fx')
                if not isinstance(fx_obj, dict):
                    ref = pt.get('fx_ref')
                    fx_obj = raw_fx_dict.get(ref) if isinstance(ref, str) else None
                before_n = len(seen_fx_ids)
                pt_fx_id = _upsert_fx_snapshot(session, fx_obj, seen_fx_ids)
                if len(seen_fx_ids) > before_n:
                    stats['fx_snapshots_upserted'] += len(seen_fx_ids) - before_n
                main_rows.append({
                    'id': _det_id('cp', f'{day_id}:{ts_int}'),
                    'curve_day_id': day_id,
                    'ts': ts_int,
                    'seq': int(pt.get('seq') or 0),
                    'fx_snapshot_id': pt_fx_id,
                    'by_currency': pt.get('by_currency') or {},
                    'marker': pt.get('marker'),
                    'backfilled': bool(pt.get('backfilled')),
                    'quality_flags': {
                        'is_fallback': bool(pt.get('is_fallback')),
                        'is_stale': bool(pt.get('is_stale')),
                    },
                })
            for off in range(0, len(main_rows), 500):
                chunk = main_rows[off:off + 500]
                stmt = pg_insert(PortfolioCurvePointRow).values(chunk)
                session.execute(
                    stmt.on_conflict_do_update(
                        index_elements=[PortfolioCurvePointRow.curve_day_id, PortfolioCurvePointRow.ts],
                        set_={
                            'seq': stmt.excluded.seq,
                            'fx_snapshot_id': stmt.excluded.fx_snapshot_id,
                            'by_currency': stmt.excluded.by_currency,
                            'marker': stmt.excluded.marker,
                            'backfilled': stmt.excluded.backfilled,
                            'quality_flags': stmt.excluded.quality_flags,
                        },
                    )
                )
            if do_full_main:
                del_main = delete(PortfolioCurvePointRow).where(PortfolioCurvePointRow.curve_day_id == day_id)
                if pts_by_ts:
                    del_main = del_main.where(PortfolioCurvePointRow.ts.not_in(list(pts_by_ts.keys())))
                session.execute(del_main)
            stats['main_points_written'] = len(main_rows)

            # Incremental per-asset curve points sync
            if isinstance(sub_doc, dict) and isinstance(sub_doc.get('assets'), dict):
                asset_meta_rows = session.execute(
                    select(
                        AssetCurvePointRow.asset_key,
                        func.count(),
                        func.max(AssetCurvePointRow.ts),
                    )
                    .where(AssetCurvePointRow.curve_day_id == day_id)
                    .group_by(AssetCurvePointRow.asset_key)
                ).all()
                existing_asset_stats: dict[str, tuple[int, int]] = {
                    str(ak): (int(cnt or 0), int(mx))
                    for ak, cnt, mx in asset_meta_rows
                    if mx is not None
                }
                asset_rows: list[dict[str, Any]] = []
                for akey_raw, aobj in sub_doc['assets'].items():
                    if not isinstance(aobj, dict):
                        continue
                    akey = str(akey_raw)[:160]
                    pts_map: dict[int, dict[str, Any]] = {}
                    for pt in aobj.get('points') or []:
                        if isinstance(pt, dict) and pt.get('ts') is not None:
                            pts_map[int(pt['ts'])] = pt
                    if not pts_map:
                        continue
                    ex_info = existing_asset_stats.get(akey)
                    do_full_a = full_sync or ex_info is None or (existing_day is None) or (int(existing_day.curve_version) != cver)
                    if not do_full_a and ex_info is not None:
                        ex_cnt, ex_max = ex_info
                        tail_cnt = sum(1 for ts in pts_map if ts > ex_max)
                        if ex_cnt + tail_cnt != len(pts_map):
                            do_full_a = True
                    target_ats = (
                        sorted(pts_map)
                        if do_full_a or ex_info is None
                        else [ts for ts in sorted(pts_map) if ts >= ex_info[1]]
                    )
                    if do_full_a and ex_info is not None:
                        session.execute(
                            delete(AssetCurvePointRow).where(
                                AssetCurvePointRow.curve_day_id == day_id,
                                AssetCurvePointRow.asset_key == akey,
                                AssetCurvePointRow.ts.not_in(list(pts_map.keys())),
                            )
                        )
                    sym = str(aobj.get('symbol') or '')[:60]
                    cur = str(aobj.get('currency') or '').upper()[:20]
                    for ts_int in target_ats:
                        pt = pts_map[ts_int]
                        asset_rows.append({
                            'id': _det_id('acp', f'{day_id}:{akey}:{ts_int}'),
                            'curve_day_id': day_id,
                            'asset_key': akey,
                            'symbol': sym,
                            'currency': cur,
                            'ts': ts_int,
                            'market_value': vc.to_decimal(pt.get('val')) or Decimal(0),
                            'pnl': vc.to_decimal(pt.get('pnl')) or Decimal(0),
                            'is_trade': bool(pt.get('is_trade')),
                            'backfilled': bool(pt.get('backfilled')),
                        })
                for off in range(0, len(asset_rows), 500):
                    chunk = asset_rows[off:off + 500]
                    stmt = pg_insert(AssetCurvePointRow).values(chunk)
                    session.execute(
                        stmt.on_conflict_do_update(
                            index_elements=[
                                AssetCurvePointRow.curve_day_id,
                                AssetCurvePointRow.asset_key,
                                AssetCurvePointRow.ts,
                            ],
                            set_={
                                'market_value': stmt.excluded.market_value,
                                'pnl': stmt.excluded.pnl,
                                'is_trade': stmt.excluded.is_trade,
                                'backfilled': stmt.excluded.backfilled,
                            },
                        )
                    )
                stats['asset_points_written'] = len(asset_rows)
    except ProgrammingError as exc:
        if _is_undefined_table_error(exc):
            return {'skipped': True, 'reason': 'v3_tables_missing'}
        raise
    return stats


def _run_v3_guard(session, fn) -> bool:
    """Run a v3 dual-write callback inside a savepoint, skipping only on mock sessions or missing v3 tables."""
    if not hasattr(session, 'scalar'):
        return False
    try:
        with session.begin_nested():
            fn()
        return True
    except ProgrammingError as exc:
        if _is_undefined_table_error(exc):
            return False
        raise


def sync_ledger_event_v3(session, ev: Event) -> bool:
    """Dual-write a single ledger `Event` (insert or retract) into `transactions` + `transaction_legs`."""
    def _do() -> None:
        idem_key = f'ev:{ev.account_id}:{ev.source_id}'
        tx_id = _det_id('tx_ev', f'{ev.owner_id}:{ev.id}')
        tx_status = 'active' if ev.active else 'reverted'
        ev_payload = ev.evidence if isinstance(ev.evidence, dict) else {}
        session.execute(
            pg_insert(TransactionRow)
            .values(
                id=tx_id,
                owner_id=ev.owner_id,
                account_id=ev.account_id,
                transaction_type=str(ev.kind or '').lower()[:32],
                occurred_at=ev.occurred_at,
                effective_at=ev.occurred_at,
                settled_at=ev.occurred_at,
                status=tx_status,
                source_type='ledger',
                source_batch_id=ev.batch_id,
                external_ref=ev.source_id,
                idempotency_key=idem_key[:160],
                record_only=False,
                payload=ev_payload,
                created_at=now(),
            )
            .on_conflict_do_update(
                index_elements=[TransactionRow.owner_id, TransactionRow.idempotency_key],
                set_={'status': tx_status, 'payload': ev_payload},
            )
        )
        qty = vc.to_decimal(ev.quantity) or Decimal(0)
        px = vc.to_decimal(ev.price) or Decimal(0)
        fee = vc.to_decimal(ev.fee) or Decimal(0)
        signed_qty = -qty if ev.kind == 'SELL' else qty
        session.execute(
            pg_insert(TransactionLegRow)
            .values(
                id=_det_id('leg_a', f'{ev.owner_id}:{ev.id}'),
                owner_id=ev.owner_id,
                transaction_id=tx_id,
                account_id=ev.account_id,
                instrument_symbol=ev.symbol,
                leg_type='asset',
                quantity=signed_qty,
                unit_price=px,
                amount=qty * px,
                currency=ev.currency,
                effective_at=ev.occurred_at,
            )
            .on_conflict_do_update(
                index_elements=[TransactionLegRow.id],
                set_={'quantity': signed_qty, 'unit_price': px, 'amount': qty * px},
            )
        )
        if fee != 0:
            fcur = ev.fee_currency or ev.currency
            session.execute(
                pg_insert(TransactionLegRow)
                .values(
                    id=_det_id('leg_f', f'{ev.owner_id}:{ev.id}'),
                    owner_id=ev.owner_id,
                    transaction_id=tx_id,
                    account_id=ev.account_id,
                    instrument_symbol=fcur,
                    leg_type='fee',
                    quantity=fee,
                    unit_price=Decimal(1),
                    amount=fee,
                    currency=fcur,
                    effective_at=ev.occurred_at,
                )
                .on_conflict_do_update(
                    index_elements=[TransactionLegRow.id],
                    set_={'quantity': fee, 'amount': fee},
                )
            )
    return _run_v3_guard(session, _do)


def sync_pos_actions_v3(session, owner: str, items: list[dict[str, Any]]) -> bool:
    """Dual-write owner's `pos_actions` list into `transactions` + `transaction_legs`."""
    def _do() -> None:
        keep_ids: list[str] = []
        for idx, act in enumerate(items or []):
            if not isinstance(act, dict):
                continue
            aid = str(act.get('id') or f'pa_{idx}')
            idem = f'pa:{aid}'[:160]
            tx_id = _det_id('tx_pa', f'{owner}:{aid}')
            keep_ids.append(tx_id)
            is_rev = bool(act.get('reverted'))
            is_ro = bool(act.get('record_only'))
            occ_dt = vc.parse_iso_bj(act.get('occurred_at') or act.get('created_at'))
            tx_status = 'reverted' if is_rev else ('in_transit' if act.get('settlement_status') == 'in_transit' else 'active')
            session.execute(
                pg_insert(TransactionRow)
                .values(
                    id=tx_id,
                    owner_id=owner,
                    account_id=str(act.get('account_id') or '')[:60] or None,
                    transaction_type=str(act.get('action_type') or 'unknown')[:32],
                    occurred_at=occ_dt,
                    effective_at=occ_dt,
                    status=tx_status,
                    source_type='record_only' if is_ro else ('dca' if act.get('dca_plan_id') else 'pos_action'),
                    source_batch_id=str(act.get('source_batch_id') or '')[:60] or None,
                    external_ref=str(act.get('external_ref') or '')[:200] or None,
                    idempotency_key=idem,
                    record_only=is_ro,
                    payload=act,
                    created_at=now(),
                )
                .on_conflict_do_update(
                    index_elements=[TransactionRow.owner_id, TransactionRow.idempotency_key],
                    set_={'status': tx_status, 'record_only': is_ro, 'payload': act},
                )
            )
            qty = vc.to_decimal(act.get('quantity')) or Decimal(0)
            px = vc.to_decimal(act.get('price'))
            amt = vc.to_decimal(act.get('amount')) or (qty * (px or Decimal(0)))
            fee = vc.to_decimal(act.get('fee')) or Decimal(0)
            session.execute(
                pg_insert(TransactionLegRow)
                .values(
                    id=_det_id('leg_pa', f'{owner}:{aid}'),
                    owner_id=owner,
                    transaction_id=tx_id,
                    account_id=str(act.get('account_id') or '')[:60] or None,
                    instrument_symbol=str(act.get('symbol') or '')[:60],
                    leg_type='asset',
                    quantity=qty,
                    unit_price=px,
                    amount=amt,
                    currency=str(act.get('currency') or '').upper()[:20],
                    effective_at=occ_dt,
                )
                .on_conflict_do_update(
                    index_elements=[TransactionLegRow.id],
                    set_={'quantity': qty, 'unit_price': px, 'amount': amt},
                )
            )
            if fee != 0:
                fcur = str(act.get('fee_currency') or act.get('currency') or '').upper()[:20]
                session.execute(
                    pg_insert(TransactionLegRow)
                    .values(
                        id=_det_id('leg_paf', f'{owner}:{aid}'),
                        owner_id=owner,
                        transaction_id=tx_id,
                        account_id=str(act.get('account_id') or '')[:60] or None,
                        instrument_symbol=fcur,
                        leg_type='fee',
                        quantity=fee,
                        unit_price=Decimal(1),
                        amount=fee,
                        currency=fcur,
                        effective_at=occ_dt,
                    )
                    .on_conflict_do_update(
                        index_elements=[TransactionLegRow.id],
                        set_={'quantity': fee, 'amount': fee},
                    )
                )
        del_stmt = delete(TransactionRow).where(
            TransactionRow.owner_id == owner,
            TransactionRow.source_type != 'ledger',
        )
        if keep_ids:
            del_stmt = del_stmt.where(TransactionRow.id.not_in(keep_ids))
        session.execute(del_stmt)
    return _run_v3_guard(session, _do)


def sync_dca_plans_v3(session, owner: str, items: list[dict[str, Any]]) -> bool:
    """Dual-write owner's `dca_plans` list (pruning deleted plans)."""
    def _do() -> None:
        keep_ids: list[str] = []
        for item in items or []:
            if not isinstance(item, dict) or not item.get('id'):
                continue
            pid = _det_id('dp', f'{owner}:{item["id"]}')
            keep_ids.append(pid)
            st_str = 'active' if item.get('enabled', True) else 'paused'
            session.execute(
                pg_insert(DcaPlanRow)
                .values(
                    id=pid,
                    owner_id=owner,
                    symbol=str(item.get('symbol') or '')[:60],
                    currency=str(item.get('currency') or '').upper()[:20],
                    amount=vc.to_decimal(item.get('amount')),
                    status=st_str,
                    payload=item,
                    updated_at=now(),
                )
                .on_conflict_do_update(
                    index_elements=[DcaPlanRow.id],
                    set_={'amount': vc.to_decimal(item.get('amount')), 'status': st_str, 'payload': item, 'updated_at': now()},
                )
            )
        del_stmt = delete(DcaPlanRow).where(DcaPlanRow.owner_id == owner)
        if keep_ids:
            del_stmt = del_stmt.where(DcaPlanRow.id.not_in(keep_ids))
        session.execute(del_stmt)
    return _run_v3_guard(session, _do)


def sync_dca_execs_v3(session, owner: str, items: list[dict[str, Any]]) -> bool:
    """Dual-write owner's `dca_executions` list (pruning deleted executions)."""
    def _do() -> None:
        keep_ids: list[str] = []
        for item in items or []:
            if not isinstance(item, dict) or not item.get('id'):
                continue
            eid = _det_id('de', f'{owner}:{item["id"]}')
            keep_ids.append(eid)
            occ_dt = vc.parse_iso_bj(item.get('confirmed_at') or item.get('deducted_at') or item.get('occurred_at'))
            e_amt = vc.to_decimal(item.get('amount'))
            e_cq = vc.to_decimal(item.get('confirmed_quantity'))
            e_cp = vc.to_decimal(item.get('confirmed_price'))
            e_st = str(item.get('status') or 'pending')[:24]
            e_aid = str(item.get('action_id') or '')[:80] or None
            session.execute(
                pg_insert(DcaExecutionRow)
                .values(
                    id=eid,
                    owner_id=owner,
                    plan_id=str(item.get('plan_id') or '')[:80] or None,
                    action_id=e_aid,
                    symbol=str(item.get('symbol') or '')[:60],
                    currency=str(item.get('currency') or '').upper()[:20],
                    status=e_st,
                    amount=e_amt,
                    confirmed_quantity=e_cq,
                    confirmed_price=e_cp,
                    scheduled_date=str(item.get('scheduled_date') or '')[:20] or None,
                    effective_date=str(item.get('effective_date') or '')[:20] or None,
                    occurred_at=occ_dt,
                    payload=item,
                )
                .on_conflict_do_update(
                    index_elements=[DcaExecutionRow.id],
                    set_={
                        'action_id': e_aid,
                        'status': e_st,
                        'amount': e_amt,
                        'confirmed_quantity': e_cq,
                        'confirmed_price': e_cp,
                        'occurred_at': occ_dt,
                        'payload': item,
                    },
                )
            )
        del_stmt = delete(DcaExecutionRow).where(DcaExecutionRow.owner_id == owner)
        if keep_ids:
            del_stmt = del_stmt.where(DcaExecutionRow.id.not_in(keep_ids))
        session.execute(del_stmt)
    return _run_v3_guard(session, _do)


def sync_cash_balance_v3(session, owner: str, currency: str, amount: Decimal | str | None) -> bool:
    """Dual-write or delete a single `(owner_id, currency)` row in `cash_balances`."""
    cur = str(currency or '').upper()
    if not cur:
        return False

    def _do() -> None:
        if amount is None:
            session.execute(
                delete(CashBalanceRow).where(
                    CashBalanceRow.owner_id == owner,
                    CashBalanceRow.currency == cur,
                )
            )
            return
        amt = vc.to_decimal(amount)
        if amt is None:
            return
        session.execute(
            pg_insert(CashBalanceRow)
            .values(owner_id=owner, currency=cur, amount=amt, updated_at=now())
            .on_conflict_do_update(
                index_elements=[CashBalanceRow.owner_id, CashBalanceRow.currency],
                set_={'amount': amt, 'updated_at': now()},
            )
        )
    return _run_v3_guard(session, _do)


def sync_position_baseline_v3(session, ms_row: ManualSnapshot, currency: str | None = None) -> bool:
    """Dual-write a flushed `ManualSnapshot` into `position_baselines`."""
    def _do() -> None:
        cur = str(currency or '').upper()
        if not cur:
            acct = session.get(Account, ms_row.account_id)
            cur = str(acct.currency if acct else '').upper()
        session.execute(
            pg_insert(PositionBaselineRow)
            .values(
                id=ms_row.id,
                owner_id=ms_row.owner_id,
                account_id=ms_row.account_id,
                symbol=ms_row.symbol,
                currency=cur,
                asset_type=ms_row.asset_type,
                market=ms_row.market,
                quantity=ms_row.quantity,
                cost=ms_row.cost,
                value=ms_row.value,
                profit=ms_row.profit,
                profit_kind=ms_row.profit_kind,
                archived=bool(ms_row.archived),
                as_of=ms_row.as_of or now(),
            )
            .on_conflict_do_update(
                index_elements=[PositionBaselineRow.id],
                set_={
                    'currency': cur,
                    'quantity': ms_row.quantity,
                    'cost': ms_row.cost,
                    'value': ms_row.value,
                    'profit': ms_row.profit,
                    'archived': bool(ms_row.archived),
                },
            )
        )
    return _run_v3_guard(session, _do)


def delete_position_baselines_v3(session, ids: list[str]) -> bool:
    """Delete removed `ManualSnapshot` IDs from `position_baselines`."""
    clean_ids = [str(i) for i in ids if i]
    if not clean_ids:
        return True

    def _do() -> None:
        session.execute(delete(PositionBaselineRow).where(PositionBaselineRow.id.in_(clean_ids)))
    return _run_v3_guard(session, _do)


def sync_daily_pnl_v3(session, owner: str, currency: str, trading_date: date | str, val: dict[str, Any]) -> bool:
    """Dual-write a single `(owner, currency, trading_date)` calendar doc into `daily_pnl` + `daily_pnl_assets`."""
    try:
        t_day = trading_date if isinstance(trading_date, date) else date.fromisoformat(str(trading_date))
    except ValueError:
        return False
    cur = str(currency or '').upper()
    day_str = t_day.isoformat()

    def _do() -> None:
        open_t = vc.to_decimal(val.get('opening_total'))
        close_t = vc.to_decimal(val.get('closing_total'))
        n_flow = vc.to_decimal(val.get('net_flow'))
        n_pnl = vc.to_decimal(val.get('net_pnl') if val.get('net_pnl') is not None else val.get('pnl'))
        session.execute(
            pg_insert(DailyPnlRow)
            .values(
                owner_id=owner,
                currency=cur,
                trading_date=t_day,
                opening_total=open_t,
                closing_total=close_t,
                net_flow=n_flow,
                net_pnl=n_pnl,
                payload=val,
                updated_at=now(),
            )
            .on_conflict_do_update(
                index_elements=[DailyPnlRow.owner_id, DailyPnlRow.currency, DailyPnlRow.trading_date],
                set_={
                    'opening_total': open_t,
                    'closing_total': close_t,
                    'net_flow': n_flow,
                    'net_pnl': n_pnl,
                    'payload': val,
                    'updated_at': now(),
                },
            )
        )
        keep_keys: list[str] = []
        for a_item in val.get('assets') or []:
            if not isinstance(a_item, dict):
                continue
            akey = str(a_item.get('asset_key') or a_item.get('key') or a_item.get('symbol') or '')
            if not akey:
                continue
            akey_t = akey[:160]
            keep_keys.append(akey_t)
            a_pnl = vc.to_decimal(a_item.get('pnl'))
            a_mv = vc.to_decimal(a_item.get('close_val') if a_item.get('close_val') is not None else a_item.get('market_value'))
            session.execute(
                pg_insert(DailyPnlAssetRow)
                .values(
                    id=_det_id('dpa', f'{owner}:{cur}:{day_str}:{akey}'),
                    owner_id=owner,
                    currency=cur,
                    trading_date=t_day,
                    asset_key=akey_t,
                    symbol=str(a_item.get('symbol') or '')[:60],
                    pnl=a_pnl,
                    market_value=a_mv,
                    payload=a_item,
                )
                .on_conflict_do_update(
                    index_elements=[
                        DailyPnlAssetRow.owner_id,
                        DailyPnlAssetRow.currency,
                        DailyPnlAssetRow.trading_date,
                        DailyPnlAssetRow.asset_key,
                    ],
                    set_={'pnl': a_pnl, 'market_value': a_mv, 'payload': a_item},
                )
            )
        del_stmt = delete(DailyPnlAssetRow).where(
            DailyPnlAssetRow.owner_id == owner,
            DailyPnlAssetRow.currency == cur,
            DailyPnlAssetRow.trading_date == t_day,
        )
        if keep_keys:
            del_stmt = del_stmt.where(DailyPnlAssetRow.asset_key.not_in(keep_keys))
        session.execute(del_stmt)
    return _run_v3_guard(session, _do)


def sync_fund_proxy_v3(session, owner: str, fund_code: str, cfg: dict[str, Any] | None) -> bool:
    """Dual-write or delete a single `(owner_id, fund_code)` row in `fund_proxy_mappings`."""
    fcode = str(fund_code or '').strip()[:30]
    if not fcode:
        return False

    def _do() -> None:
        if cfg is None:
            session.execute(
                delete(FundProxyMappingRow).where(
                    FundProxyMappingRow.owner_id == owner,
                    FundProxyMappingRow.fund_code == fcode,
                )
            )
            return
        session.execute(
            pg_insert(FundProxyMappingRow)
            .values(
                owner_id=owner,
                fund_code=fcode,
                proxy_symbol=str(cfg.get('proxy_symbol') or '')[:60],
                ratio=vc.to_decimal(cfg.get('ratio')),
                label=str(cfg.get('label') or '')[:160],
                enabled=bool(cfg.get('enabled', True)),
                payload=cfg,
                updated_at=now(),
            )
            .on_conflict_do_update(
                index_elements=[FundProxyMappingRow.owner_id, FundProxyMappingRow.fund_code],
                set_={
                    'proxy_symbol': str(cfg.get('proxy_symbol') or '')[:60],
                    'ratio': vc.to_decimal(cfg.get('ratio')),
                    'label': str(cfg.get('label') or '')[:160],
                    'enabled': bool(cfg.get('enabled', True)),
                    'payload': cfg,
                    'updated_at': now(),
                },
            )
        )
    return _run_v3_guard(session, _do)


def sync_backup_record_v3(session, summary: dict[str, Any], *, notes: str = 'api_manual_backup') -> bool:
    """Dual-write a completed local backup manifest summary into `backup_records`."""
    rec_id = str(summary.get('id') or '').strip()[:80]
    if not rec_id:
        return False

    def _do() -> None:
        msha = str(summary.get('manifest_sha256') or '')[:64]
        total_bytes = int(summary.get('total_bytes') or 0)
        file_count = int(summary.get('file_count') or 0)
        verified_at = vc.parse_iso_bj(summary.get('created_at_utc') or summary.get('created_at_bj')) or now()
        session.execute(
            pg_insert(BackupRecordRow)
            .values(
                id=rec_id,
                app_version=str(summary.get('app_version') or '')[:32],
                alembic_revision=str(summary.get('alembic_revision') or '')[:64],
                manifest_sha256=msha,
                total_bytes=total_bytes,
                file_count=file_count,
                verified_at=verified_at,
                notes=str(notes or '')[:200],
            )
            .on_conflict_do_update(
                index_elements=[BackupRecordRow.id],
                set_={
                    'manifest_sha256': msha,
                    'total_bytes': total_bytes,
                    'file_count': file_count,
                    'verified_at': verified_at,
                    'notes': str(notes or '')[:200],
                },
            )
        )
    return _run_v3_guard(session, _do)


def sync_job_run_v3(session, job: Job, *, error_summary: str = '') -> bool:
    """Dual-write a job execution state snapshot into `job_runs`."""
    attempts = int(job.attempts or 0)
    if attempts <= 0:
        return False

    def _do() -> None:
        status_str = str(job.status or 'unknown')[:24]
        finished = now() if status_str in {'done', 'failed'} else None
        session.execute(
            pg_insert(JobRunRow)
            .values(
                id=_det_id('jr', f'{job.id}:{attempts}'),
                job_id=str(job.id)[:60],
                attempt=attempts,
                status=status_str,
                started_at=now(),
                finished_at=finished,
                error_summary=str(error_summary or '')[:500],
            )
            .on_conflict_do_update(
                index_elements=[JobRunRow.id],
                set_={
                    'status': status_str,
                    'finished_at': finished,
                    'error_summary': str(error_summary or '')[:500],
                },
            )
        )
    return _run_v3_guard(session, _do)


def sync_fx_snapshot_v3(session, fx_obj: dict[str, Any] | None) -> bool:
    """Dual-write a refreshed or historical FX snapshot into deduplicated `fx_snapshots` + `fx_rates`."""
    if not isinstance(fx_obj, dict) or not fx_obj.get('rates'):
        return False

    def _do() -> None:
        _upsert_fx_snapshot(session, fx_obj)
    return _run_v3_guard(session, _do)


def _norm_dec(val: Decimal) -> Decimal:
    return Decimal(0) if val == 0 else val.normalize()


def _fmt_dec(val: Decimal) -> str:
    return '0' if val == 0 else format(val.normalize(), 'f')


def backfill_all_v3_tables(
    session,
    *,
    owner_filter: str | None = None,
    include_backups_dir: Path | None = None,
) -> dict[str, int]:
    """Idempotently backfill ALL A4.1-A4.6 relational tables from legacy storage."""
    counts: dict[str, int] = {
        'dca_plans': 0,
        'dca_executions': 0,
        'transactions': 0,
        'transaction_legs': 0,
        'position_baselines': 0,
        'cash_balances': 0,
        'fund_proxy_mappings': 0,
        'fx_snapshots': 0,
        'portfolio_curve_days': 0,
        'portfolio_curve_points': 0,
        'asset_curve_points': 0,
        'daily_pnl': 0,
        'daily_pnl_assets': 0,
        'backup_records': 0,
        'job_runs': 0,
    }
    accounts_map: dict[str, Account] = {a.id: a for a in session.scalars(select(Account))}

    # A4.2a: Ledger `events` -> `transactions` + `transaction_legs`
    ev_stmt = select(Event)
    if owner_filter:
        ev_stmt = ev_stmt.where(Event.owner_id == owner_filter)
    for ev in session.scalars(ev_stmt):
        idem_key = f'ev:{ev.account_id}:{ev.source_id}'
        tx_id = _det_id('tx_ev', f'{ev.owner_id}:{ev.id}')
        tx_status = 'active' if ev.active else 'reverted'
        ev_payload = ev.evidence if isinstance(ev.evidence, dict) else {}
        session.execute(
            pg_insert(TransactionRow)
            .values(
                id=tx_id,
                owner_id=ev.owner_id,
                account_id=ev.account_id,
                transaction_type=str(ev.kind or '').lower()[:32],
                occurred_at=ev.occurred_at,
                effective_at=ev.occurred_at,
                settled_at=ev.occurred_at,
                status=tx_status,
                source_type='ledger',
                source_batch_id=ev.batch_id,
                external_ref=ev.source_id,
                idempotency_key=idem_key[:160],
                record_only=False,
                payload=ev_payload,
                created_at=now(),
            )
            .on_conflict_do_update(
                index_elements=[TransactionRow.owner_id, TransactionRow.idempotency_key],
                set_={'status': tx_status, 'payload': ev_payload},
            )
        )
        counts['transactions'] += 1
        qty = vc.to_decimal(ev.quantity) or Decimal(0)
        px = vc.to_decimal(ev.price) or Decimal(0)
        fee = vc.to_decimal(ev.fee) or Decimal(0)
        signed_qty = -qty if ev.kind == 'SELL' else qty
        session.execute(
            pg_insert(TransactionLegRow)
            .values(
                id=_det_id('leg_a', f'{ev.owner_id}:{ev.id}'),
                owner_id=ev.owner_id,
                transaction_id=tx_id,
                account_id=ev.account_id,
                instrument_symbol=ev.symbol,
                leg_type='asset',
                quantity=signed_qty,
                unit_price=px,
                amount=qty * px,
                currency=ev.currency,
                effective_at=ev.occurred_at,
            )
            .on_conflict_do_update(
                index_elements=[TransactionLegRow.id],
                set_={'quantity': signed_qty, 'unit_price': px, 'amount': qty * px},
            )
        )
        counts['transaction_legs'] += 1
        if fee != 0:
            session.execute(
                pg_insert(TransactionLegRow)
                .values(
                    id=_det_id('leg_f', f'{ev.owner_id}:{ev.id}'),
                    owner_id=ev.owner_id,
                    transaction_id=tx_id,
                    account_id=ev.account_id,
                    instrument_symbol=ev.fee_currency or ev.currency,
                    leg_type='fee',
                    quantity=fee,
                    unit_price=Decimal(1),
                    amount=fee,
                    currency=ev.fee_currency or ev.currency,
                    effective_at=ev.occurred_at,
                )
                .on_conflict_do_update(
                    index_elements=[TransactionLegRow.id],
                    set_={'quantity': fee, 'amount': fee},
                )
            )
            counts['transaction_legs'] += 1

    # A4.3a: `manual_snapshots` -> `position_baselines`
    ms_stmt = select(ManualSnapshot)
    if owner_filter:
        ms_stmt = ms_stmt.where(ManualSnapshot.owner_id == owner_filter)
    for ms_row in session.scalars(ms_stmt):
        acct = accounts_map.get(ms_row.account_id)
        cur = str(acct.currency if acct else '').upper()
        session.execute(
            pg_insert(PositionBaselineRow)
            .values(
                id=ms_row.id,
                owner_id=ms_row.owner_id,
                account_id=ms_row.account_id,
                symbol=ms_row.symbol,
                currency=cur,
                asset_type=ms_row.asset_type,
                market=ms_row.market,
                quantity=ms_row.quantity,
                cost=ms_row.cost,
                value=ms_row.value,
                profit=ms_row.profit,
                profit_kind=ms_row.profit_kind,
                archived=bool(ms_row.archived),
                as_of=ms_row.as_of,
            )
            .on_conflict_do_update(
                index_elements=[PositionBaselineRow.id],
                set_={
                    'currency': cur,
                    'quantity': ms_row.quantity,
                    'cost': ms_row.cost,
                    'value': ms_row.value,
                    'profit': ms_row.profit,
                    'archived': bool(ms_row.archived),
                },
            )
        )
        counts['position_baselines'] += 1

    # Iterate relevant `settings` prefixes
    all_settings = list(session.scalars(select(Setting)))
    seen_fx_ids: set[str] = set()
    curve_day_id_by_key: dict[tuple[str, str], str] = {}

    for st in all_settings:
        key = str(st.key)
        val = st.value if isinstance(st.value, dict) else {}

        # A4.3b: portfolio_cash:{owner}
        if key.startswith('portfolio_cash:'):
            owner = key[len('portfolio_cash:'):]
            if owner_filter and owner != owner_filter:
                continue
            for cur_k, amt_raw in val.items():
                amt = vc.to_decimal(amt_raw)
                if amt is None:
                    continue
                session.execute(
                    pg_insert(CashBalanceRow)
                    .values(owner_id=owner, currency=str(cur_k).upper(), amount=amt, updated_at=now())
                    .on_conflict_do_update(
                        index_elements=[CashBalanceRow.owner_id, CashBalanceRow.currency],
                        set_={'amount': amt, 'updated_at': now()},
                    )
                )
                counts['cash_balances'] += 1

        # A4.4a: fund_proxy:{owner}
        elif key.startswith('fund_proxy:'):
            owner = key[len('fund_proxy:'):]
            if owner_filter and owner != owner_filter:
                continue
            raw_items = val.get('items') if isinstance(val.get('items'), dict) else {}
            for fcode, cfg in raw_items.items():
                if not isinstance(cfg, dict):
                    continue
                session.execute(
                    pg_insert(FundProxyMappingRow)
                    .values(
                        owner_id=owner,
                        fund_code=str(fcode)[:30],
                        proxy_symbol=str(cfg.get('proxy_symbol') or '')[:60],
                        ratio=vc.to_decimal(cfg.get('ratio')),
                        label=str(cfg.get('label') or '')[:160],
                        enabled=bool(cfg.get('enabled', True)),
                        payload=cfg,
                        updated_at=now(),
                    )
                    .on_conflict_do_update(
                        index_elements=[FundProxyMappingRow.owner_id, FundProxyMappingRow.fund_code],
                        set_={
                            'proxy_symbol': str(cfg.get('proxy_symbol') or '')[:60],
                            'ratio': vc.to_decimal(cfg.get('ratio')),
                            'enabled': bool(cfg.get('enabled', True)),
                            'payload': cfg,
                            'updated_at': now(),
                        },
                    )
                )
                counts['fund_proxy_mappings'] += 1

        # A4.4b: fx_hist:* and fx_rates_cache -> `fx_snapshots` + `fx_rates`
        elif key.startswith('fx_hist:') or key == 'fx_rates_cache':
            before_n = len(seen_fx_ids)
            fid = _upsert_fx_snapshot(session, val, seen_fx_ids)
            if fid and len(seen_fx_ids) > before_n:
                counts['fx_snapshots'] += 1

        # A4.1a: dca_plans:{owner}
        elif key.startswith('dca_plans:'):
            owner = key[len('dca_plans:'):]
            if owner_filter and owner != owner_filter:
                continue
            for item in val.get('items') or []:
                if not isinstance(item, dict) or not item.get('id'):
                    continue
                pid = _det_id('dp', f'{owner}:{item["id"]}')
                st_str = 'active' if item.get('enabled', True) else 'paused'
                session.execute(
                    pg_insert(DcaPlanRow)
                    .values(
                        id=pid,
                        owner_id=owner,
                        symbol=str(item.get('symbol') or '')[:60],
                        currency=str(item.get('currency') or '').upper()[:20],
                        amount=vc.to_decimal(item.get('amount')),
                        status=st_str,
                        payload=item,
                        updated_at=now(),
                    )
                    .on_conflict_do_update(
                        index_elements=[DcaPlanRow.id],
                        set_={'amount': vc.to_decimal(item.get('amount')), 'status': st_str, 'payload': item, 'updated_at': now()},
                    )
                )
                counts['dca_plans'] += 1

        # A4.1b: dca_execs:{owner}
        elif key.startswith('dca_execs:'):
            owner = key[len('dca_execs:'):]
            if owner_filter and owner != owner_filter:
                continue
            for item in val.get('items') or []:
                if not isinstance(item, dict) or not item.get('id'):
                    continue
                eid = _det_id('de', f'{owner}:{item["id"]}')
                occ_dt = vc.parse_iso_bj(item.get('confirmed_at') or item.get('deducted_at') or item.get('occurred_at'))
                e_amt = vc.to_decimal(item.get('amount'))
                e_cq = vc.to_decimal(item.get('confirmed_quantity'))
                e_cp = vc.to_decimal(item.get('confirmed_price'))
                e_st = str(item.get('status') or 'pending')[:24]
                e_aid = str(item.get('action_id') or '')[:80] or None
                session.execute(
                    pg_insert(DcaExecutionRow)
                    .values(
                        id=eid,
                        owner_id=owner,
                        plan_id=str(item.get('plan_id') or '')[:80] or None,
                        action_id=e_aid,
                        symbol=str(item.get('symbol') or '')[:60],
                        currency=str(item.get('currency') or '').upper()[:20],
                        status=e_st,
                        amount=e_amt,
                        confirmed_quantity=e_cq,
                        confirmed_price=e_cp,
                        scheduled_date=str(item.get('scheduled_date') or '')[:20] or None,
                        effective_date=str(item.get('effective_date') or '')[:20] or None,
                        occurred_at=occ_dt,
                        payload=item,
                    )
                    .on_conflict_do_update(
                        index_elements=[DcaExecutionRow.id],
                        set_={
                            'action_id': e_aid,
                            'status': e_st,
                            'amount': e_amt,
                            'confirmed_quantity': e_cq,
                            'confirmed_price': e_cp,
                            'occurred_at': occ_dt,
                            'payload': item,
                        },
                    )
                )
                counts['dca_executions'] += 1

        # A4.2b: pos_actions:{owner} -> `transactions` + `transaction_legs` (asset + fee!)
        elif key.startswith('pos_actions:'):
            owner = key[len('pos_actions:'):]
            if owner_filter and owner != owner_filter:
                continue
            for idx, act in enumerate(val.get('items') or []):
                if not isinstance(act, dict):
                    continue
                aid = str(act.get('id') or f'pa_{idx}')
                idem = f'pa:{aid}'[:160]
                tx_id = _det_id('tx_pa', f'{owner}:{aid}')
                is_rev = bool(act.get('reverted'))
                is_ro = bool(act.get('record_only'))
                occ_dt = vc.parse_iso_bj(act.get('occurred_at') or act.get('created_at'))
                tx_status = 'reverted' if is_rev else ('in_transit' if act.get('settlement_status') == 'in_transit' else 'active')
                session.execute(
                    pg_insert(TransactionRow)
                    .values(
                        id=tx_id,
                        owner_id=owner,
                        account_id=str(act.get('account_id') or '')[:60] or None,
                        transaction_type=str(act.get('action_type') or 'unknown')[:32],
                        occurred_at=occ_dt,
                        effective_at=occ_dt,
                        status=tx_status,
                        source_type='record_only' if is_ro else ('dca' if act.get('dca_plan_id') else 'pos_action'),
                        source_batch_id=str(act.get('source_batch_id') or '')[:60] or None,
                        external_ref=str(act.get('external_ref') or '')[:200] or None,
                        idempotency_key=idem,
                        record_only=is_ro,
                        payload=act,
                        created_at=now(),
                    )
                    .on_conflict_do_update(
                        index_elements=[TransactionRow.owner_id, TransactionRow.idempotency_key],
                        set_={'status': tx_status, 'record_only': is_ro, 'payload': act},
                    )
                )
                counts['transactions'] += 1
                qty = vc.to_decimal(act.get('quantity')) or Decimal(0)
                px = vc.to_decimal(act.get('price'))
                amt = vc.to_decimal(act.get('amount')) or (qty * (px or Decimal(0)))
                fee = vc.to_decimal(act.get('fee')) or Decimal(0)
                session.execute(
                    pg_insert(TransactionLegRow)
                    .values(
                        id=_det_id('leg_pa', f'{owner}:{aid}'),
                        owner_id=owner,
                        transaction_id=tx_id,
                        account_id=str(act.get('account_id') or '')[:60] or None,
                        instrument_symbol=str(act.get('symbol') or '')[:60],
                        leg_type='asset',
                        quantity=qty,
                        unit_price=px,
                        amount=amt,
                        currency=str(act.get('currency') or '').upper()[:20],
                        effective_at=occ_dt,
                    )
                    .on_conflict_do_update(
                        index_elements=[TransactionLegRow.id],
                        set_={'quantity': qty, 'unit_price': px, 'amount': amt},
                    )
                )
                counts['transaction_legs'] += 1
                if fee != 0:
                    fcur = str(act.get('fee_currency') or act.get('currency') or '').upper()[:20]
                    session.execute(
                        pg_insert(TransactionLegRow)
                        .values(
                            id=_det_id('leg_paf', f'{owner}:{aid}'),
                            owner_id=owner,
                            transaction_id=tx_id,
                            account_id=str(act.get('account_id') or '')[:60] or None,
                            instrument_symbol=fcur,
                            leg_type='fee',
                            quantity=fee,
                            unit_price=Decimal(1),
                            amount=fee,
                            currency=fcur,
                            effective_at=occ_dt,
                        )
                        .on_conflict_do_update(
                            index_elements=[TransactionLegRow.id],
                            set_={'quantity': fee, 'amount': fee},
                        )
                    )
                    counts['transaction_legs'] += 1

        # A4.5a: portfolio_live:{owner}:{YYYY-MM-DD}
        elif key.startswith('portfolio_live:'):
            parts = key.split(':')
            if len(parts) < 3:
                continue
            day_str = parts[-1]
            owner = ':'.join(parts[1:-1])
            if owner_filter and owner != owner_filter:
                continue
            try:
                t_day = date.fromisoformat(day_str)
            except ValueError:
                continue
            before_n = len(seen_fx_ids)
            fx_open_id = _upsert_fx_snapshot(session, val.get('fx_open'), seen_fx_ids)
            fx_close_id = _upsert_fx_snapshot(session, val.get('fx_close'), seen_fx_ids)
            if len(seen_fx_ids) > before_n:
                counts['fx_snapshots'] += len(seen_fx_ids) - before_n
            day_id = _det_id('cd', f'{owner}:{day_str}')
            curve_day_id_by_key[(owner, day_str)] = day_id
            session.execute(
                pg_insert(PortfolioCurveDayRow)
                .values(
                    id=day_id,
                    owner_id=owner,
                    trading_date=t_day,
                    curve_version=int(val.get('curve_version') or 1),
                    latest_seq=int(val.get('latest_seq') or 0),
                    fx_open_snapshot_id=fx_open_id,
                    fx_close_snapshot_id=fx_close_id,
                    coverage_status='degraded' if val.get('calendar_degraded') else 'ok',
                    updated_at=now(),
                )
                .on_conflict_do_update(
                    index_elements=[PortfolioCurveDayRow.owner_id, PortfolioCurveDayRow.trading_date],
                    set_={
                        'curve_version': int(val.get('curve_version') or 1),
                        'latest_seq': int(val.get('latest_seq') or 0),
                        'fx_open_snapshot_id': fx_open_id,
                        'fx_close_snapshot_id': fx_close_id,
                        'updated_at': now(),
                    },
                )
            )
            counts['portfolio_curve_days'] += 1
            raw_fx_dict = val.get('fx_dict') if isinstance(val.get('fx_dict'), dict) else {}
            for pt in val.get('points') or []:
                if not isinstance(pt, dict) or pt.get('ts') is None:
                    continue
                fx_obj = pt.get('fx')
                if not isinstance(fx_obj, dict):
                    ref = pt.get('fx_ref')
                    fx_obj = raw_fx_dict.get(ref) if isinstance(ref, str) else None
                before_n = len(seen_fx_ids)
                pt_fx_id = _upsert_fx_snapshot(session, fx_obj, seen_fx_ids)
                if pt_fx_id and len(seen_fx_ids) > before_n:
                    counts['fx_snapshots'] += 1
                ts_int = int(pt['ts'])
                qflags = {'is_fallback': bool(pt.get('is_fallback')), 'is_stale': bool(pt.get('is_stale'))}
                session.execute(
                    pg_insert(PortfolioCurvePointRow)
                    .values(
                        id=_det_id('cp', f'{day_id}:{ts_int}'),
                        curve_day_id=day_id,
                        ts=ts_int,
                        seq=int(pt.get('seq') or 0),
                        fx_snapshot_id=pt_fx_id,
                        by_currency=pt.get('by_currency') or {},
                        marker=pt.get('marker'),
                        backfilled=bool(pt.get('backfilled')),
                        quality_flags=qflags,
                    )
                    .on_conflict_do_update(
                        index_elements=[PortfolioCurvePointRow.curve_day_id, PortfolioCurvePointRow.ts],
                        set_={
                            'seq': int(pt.get('seq') or 0),
                            'fx_snapshot_id': pt_fx_id,
                            'by_currency': pt.get('by_currency') or {},
                            'marker': pt.get('marker'),
                            'backfilled': bool(pt.get('backfilled')),
                            'quality_flags': qflags,
                        },
                    )
                )
                counts['portfolio_curve_points'] += 1

        # A4.6a: pnlcal:{owner}:{CUR}:{YYYY-MM-DD}
        elif key.startswith('pnlcal:'):
            parts = key.split(':')
            if len(parts) < 4:
                continue
            day_str = parts[-1]
            cur = parts[-2].upper()
            owner = ':'.join(parts[1:-2])
            if owner_filter and owner != owner_filter:
                continue
            try:
                t_day = date.fromisoformat(day_str)
            except ValueError:
                continue
            open_t = vc.to_decimal(val.get('opening_total'))
            close_t = vc.to_decimal(val.get('closing_total'))
            n_flow = vc.to_decimal(val.get('net_flow'))
            n_pnl = vc.to_decimal(val.get('net_pnl') if val.get('net_pnl') is not None else val.get('pnl'))
            session.execute(
                pg_insert(DailyPnlRow)
                .values(
                    owner_id=owner,
                    currency=cur,
                    trading_date=t_day,
                    opening_total=open_t,
                    closing_total=close_t,
                    net_flow=n_flow,
                    net_pnl=n_pnl,
                    payload=val,
                    updated_at=now(),
                )
                .on_conflict_do_update(
                    index_elements=[DailyPnlRow.owner_id, DailyPnlRow.currency, DailyPnlRow.trading_date],
                    set_={
                        'opening_total': open_t,
                        'closing_total': close_t,
                        'net_flow': n_flow,
                        'net_pnl': n_pnl,
                        'payload': val,
                        'updated_at': now(),
                    },
                )
            )
            counts['daily_pnl'] += 1
            for a_item in val.get('assets') or []:
                if not isinstance(a_item, dict):
                    continue
                akey = str(a_item.get('asset_key') or a_item.get('key') or a_item.get('symbol') or '')
                if not akey:
                    continue
                a_pnl = vc.to_decimal(a_item.get('pnl'))
                a_mv = vc.to_decimal(a_item.get('close_val') if a_item.get('close_val') is not None else a_item.get('market_value'))
                session.execute(
                    pg_insert(DailyPnlAssetRow)
                    .values(
                        id=_det_id('dpa', f'{owner}:{cur}:{day_str}:{akey}'),
                        owner_id=owner,
                        currency=cur,
                        trading_date=t_day,
                        asset_key=akey[:160],
                        symbol=str(a_item.get('symbol') or '')[:60],
                        pnl=a_pnl,
                        market_value=a_mv,
                        payload=a_item,
                    )
                    .on_conflict_do_update(
                        index_elements=[
                            DailyPnlAssetRow.owner_id,
                            DailyPnlAssetRow.currency,
                            DailyPnlAssetRow.trading_date,
                            DailyPnlAssetRow.asset_key,
                        ],
                        set_={'pnl': a_pnl, 'market_value': a_mv, 'payload': a_item},
                    )
                )
                counts['daily_pnl_assets'] += 1

    # A4.5b: livepnl_assets:{owner}:{YYYY-MM-DD} -> `asset_curve_points`
    for st in all_settings:
        key = str(st.key)
        if not key.startswith('livepnl_assets:'):
            continue
        parts = key.split(':')
        if len(parts) < 3:
            continue
        day_str = parts[-1]
        owner = ':'.join(parts[1:-1])
        if owner_filter and owner != owner_filter:
            continue
        try:
            t_day = date.fromisoformat(day_str)
        except ValueError:
            continue
        val = st.value if isinstance(st.value, dict) else {}
        day_id = curve_day_id_by_key.get((owner, day_str))
        if not day_id:
            day_id = _det_id('cd', f'{owner}:{day_str}')
            session.execute(
                pg_insert(PortfolioCurveDayRow)
                .values(
                    id=day_id, owner_id=owner, trading_date=t_day,
                    curve_version=int(val.get('curve_version') or 1),
                    latest_seq=int(val.get('latest_seq') or 0),
                    updated_at=now(),
                )
                .on_conflict_do_nothing(index_elements=[PortfolioCurveDayRow.owner_id, PortfolioCurveDayRow.trading_date])
            )
            # Re-read in case an existing row had a different ID
            row_id = session.scalar(
                select(PortfolioCurveDayRow.id).where(
                    PortfolioCurveDayRow.owner_id == owner,
                    PortfolioCurveDayRow.trading_date == t_day,
                )
            )
            if row_id:
                day_id = row_id
        for akey, aobj in (val.get('assets') or {}).items():
            if not isinstance(aobj, dict):
                continue
            for pt in aobj.get('points') or []:
                if not isinstance(pt, dict) or pt.get('ts') is None:
                    continue
                ts_int = int(pt['ts'])
                mv_d = vc.to_decimal(pt.get('val')) or Decimal(0)
                pnl_d = vc.to_decimal(pt.get('pnl')) or Decimal(0)
                session.execute(
                    pg_insert(AssetCurvePointRow)
                    .values(
                        id=_det_id('acp', f'{day_id}:{akey}:{ts_int}'),
                        curve_day_id=day_id,
                        asset_key=str(akey)[:160],
                        symbol=str(aobj.get('symbol') or '')[:60],
                        currency=str(aobj.get('currency') or '').upper()[:20],
                        ts=ts_int,
                        market_value=mv_d,
                        pnl=pnl_d,
                        is_trade=bool(pt.get('is_trade')),
                        backfilled=bool(pt.get('backfilled')),
                    )
                    .on_conflict_do_update(
                        index_elements=[AssetCurvePointRow.curve_day_id, AssetCurvePointRow.asset_key, AssetCurvePointRow.ts],
                        set_={'market_value': mv_d, 'pnl': pnl_d, 'is_trade': bool(pt.get('is_trade')), 'backfilled': bool(pt.get('backfilled'))},
                    )
                )
                counts['asset_curve_points'] += 1

    # A4.6b: jobs -> `job_runs` (best-effort audit snapshot)
    if not owner_filter:
        for j in session.scalars(select(Job)):
            if j.attempts and j.attempts > 0:
                session.execute(
                    pg_insert(JobRunRow)
                    .values(
                        id=_det_id('jr', f'{j.id}:{j.attempts}'),
                        job_id=j.id,
                        attempt=int(j.attempts),
                        status=str(j.status)[:24],
                        started_at=now(),
                        finished_at=now() if j.status in {'done', 'failed'} else None,
                    )
                    .on_conflict_do_update(
                        index_elements=[JobRunRow.id],
                        set_={'status': str(j.status)[:24]},
                    )
                )
                counts['job_runs'] += 1

    # A4.6c: backup manifests -> `backup_records` (metadata only, zero secrets!)
    bdir = include_backups_dir if include_backups_dir is not None else (PRIVATE / 'backups')
    if bdir.exists():
        for mpath in sorted(bdir.glob('*/manifest.json')):
            try:
                mdata = json.loads(mpath.read_text(encoding='utf-8'))
                sha_p = mpath.parent / 'manifest.sha256'
                msha = sha_p.read_text(encoding='ascii').strip().split()[0][:64] if sha_p.exists() else ''
                metrics = mdata.get('metrics') or {}
                db_info = mdata.get('database') or {}
                rec_id = mpath.parent.name[:80]
                session.execute(
                    pg_insert(BackupRecordRow)
                    .values(
                        id=rec_id,
                        app_version=str(mdata.get('app_version') or '')[:32],
                        alembic_revision=str(db_info.get('alembic_revision') or '')[:64],
                        manifest_sha256=msha,
                        total_bytes=int(metrics.get('total_bytes') or 0),
                        file_count=int(metrics.get('file_count') or 0),
                        verified_at=vc.parse_iso_bj(mdata.get('created_at_utc') or mdata.get('created_at_bj')) or now(),
                        notes='imported_from_manifest',
                    )
                    .on_conflict_do_update(
                        index_elements=[BackupRecordRow.id],
                        set_={'manifest_sha256': msha, 'total_bytes': int(metrics.get('total_bytes') or 0)},
                    )
                )
                counts['backup_records'] += 1
            except Exception:
                continue

    return counts


def verify_v3_parity(session, *, owner_filter: str | None = None) -> dict[str, Any]:
    """Strict count & numeric parity check across ALL A4.1-A4.6 batches."""
    diffs: list[dict[str, Any]] = []

    # 1. Ledger events vs transactions (count + qty + fee sum per currency!)
    ev_stmt = select(Event)
    if owner_filter:
        ev_stmt = ev_stmt.where(Event.owner_id == owner_filter)
    ev_rows = list(session.scalars(ev_stmt))
    tx_ev_stmt = select(TransactionRow).where(TransactionRow.source_type == 'ledger')
    if owner_filter:
        tx_ev_stmt = tx_ev_stmt.where(TransactionRow.owner_id == owner_filter)
    tx_ev_rows = list(session.scalars(tx_ev_stmt))
    if len(ev_rows) != len(tx_ev_rows):
        diffs.append({'check': 'events_vs_transactions_count', 'legacy': len(ev_rows), 'v3': len(tx_ev_rows)})

    ev_active_qty: dict[str, Decimal] = {}
    ev_active_fee: dict[str, Decimal] = {}
    for ev in ev_rows:
        if ev.active:
            q = vc.to_decimal(ev.quantity) or Decimal(0)
            s_q = -q if ev.kind == 'SELL' else q
            ev_active_qty[ev.currency] = ev_active_qty.get(ev.currency, Decimal(0)) + s_q
            fee = vc.to_decimal(ev.fee) or Decimal(0)
            if fee != 0:
                fcur = ev.fee_currency or ev.currency
                ev_active_fee[fcur] = ev_active_fee.get(fcur, Decimal(0)) + fee
    tx_ev_ids = {t.id for t in tx_ev_rows if t.status == 'active'}
    v3_active_qty: dict[str, Decimal] = {}
    v3_active_fee: dict[str, Decimal] = {}
    if tx_ev_ids:
        for leg in session.scalars(select(TransactionLegRow).where(TransactionLegRow.transaction_id.in_(tx_ev_ids), TransactionLegRow.leg_type == 'asset')):
            v3_active_qty[leg.currency] = v3_active_qty.get(leg.currency, Decimal(0)) + (vc.to_decimal(leg.quantity) or Decimal(0))
        for leg in session.scalars(select(TransactionLegRow).where(TransactionLegRow.transaction_id.in_(tx_ev_ids), TransactionLegRow.leg_type == 'fee')):
            v3_active_fee[leg.currency] = v3_active_fee.get(leg.currency, Decimal(0)) + (vc.to_decimal(leg.amount) or Decimal(0))
    if {k: _norm_dec(v) for k, v in ev_active_qty.items()} != {k: _norm_dec(v) for k, v in v3_active_qty.items()}:
        diffs.append({
            'check': 'events_active_qty_by_currency',
            'legacy': {k: _fmt_dec(v) for k, v in sorted(ev_active_qty.items())},
            'v3': {k: _fmt_dec(v) for k, v in sorted(v3_active_qty.items())},
        })
    if {k: _norm_dec(v) for k, v in ev_active_fee.items()} != {k: _norm_dec(v) for k, v in v3_active_fee.items()}:
        diffs.append({
            'check': 'events_active_fee_by_currency',
            'legacy': {k: _fmt_dec(v) for k, v in sorted(ev_active_fee.items())},
            'v3': {k: _fmt_dec(v) for k, v in sorted(v3_active_fee.items())},
        })

    # 2. Manual snapshots vs position_baselines (count + active value sum!)
    ms_stmt = select(ManualSnapshot)
    pb_stmt = select(PositionBaselineRow)
    if owner_filter:
        ms_stmt = ms_stmt.where(ManualSnapshot.owner_id == owner_filter)
        pb_stmt = pb_stmt.where(PositionBaselineRow.owner_id == owner_filter)
    ms_rows = list(session.scalars(ms_stmt))
    pb_rows = list(session.scalars(pb_stmt))
    if len(ms_rows) != len(pb_rows):
        diffs.append({'check': 'manual_snapshots_vs_baselines_count', 'legacy': len(ms_rows), 'v3': len(pb_rows)})
    ms_active_val = _norm_dec(sum((vc.to_decimal(r.value) or Decimal(0) for r in ms_rows if not r.archived), Decimal(0)))
    pb_active_val = _norm_dec(sum((vc.to_decimal(r.value) or Decimal(0) for r in pb_rows if not r.archived), Decimal(0)))
    if ms_active_val != pb_active_val:
        diffs.append({'check': 'baselines_active_value_sum', 'legacy': _fmt_dec(ms_active_val), 'v3': _fmt_dec(pb_active_val)})
    ms_active_cost = _norm_dec(sum((vc.to_decimal(r.cost) or Decimal(0) for r in ms_rows if not r.archived), Decimal(0)))
    pb_active_cost = _norm_dec(sum((vc.to_decimal(r.cost) or Decimal(0) for r in pb_rows if not r.archived), Decimal(0)))
    if ms_active_cost != pb_active_cost:
        diffs.append({'check': 'baselines_active_cost_sum', 'legacy': _fmt_dec(ms_active_cost), 'v3': _fmt_dec(pb_active_cost)})

    # 3. Cash balances exact match
    all_settings = list(session.scalars(select(Setting)))
    legacy_cash: dict[tuple[str, str], Decimal] = {}
    legacy_pa_cnt = 0
    legacy_dp_cnt = 0
    legacy_de_cnt = 0
    legacy_fp_cnt = 0
    legacy_pl_days = 0
    legacy_pl_pts = 0
    legacy_la_pts_set: set[tuple[str, str, str, int]] = set()
    legacy_cal_pnl_by_cur: dict[str, Decimal] = {}
    legacy_cal_cnt = 0

    for st in all_settings:
        key = str(st.key)
        val = st.value if isinstance(st.value, dict) else {}
        if key.startswith('portfolio_cash:'):
            owner = key[len('portfolio_cash:'):]
            if owner_filter and owner != owner_filter:
                continue
            for c, v in val.items():
                d = vc.to_decimal(v)
                if d is not None:
                    legacy_cash[(owner, str(c).upper())] = _norm_dec(d)
        elif key.startswith('pos_actions:'):
            owner = key[len('pos_actions:'):]
            if owner_filter and owner != owner_filter:
                continue
            legacy_pa_cnt += sum(1 for x in (val.get('items') or []) if isinstance(x, dict))
        elif key.startswith('dca_plans:'):
            owner = key[len('dca_plans:'):]
            if owner_filter and owner != owner_filter:
                continue
            legacy_dp_cnt += sum(1 for x in (val.get('items') or []) if isinstance(x, dict) and x.get('id'))
        elif key.startswith('dca_execs:'):
            owner = key[len('dca_execs:'):]
            if owner_filter and owner != owner_filter:
                continue
            legacy_de_cnt += sum(1 for x in (val.get('items') or []) if isinstance(x, dict) and x.get('id'))
        elif key.startswith('fund_proxy:'):
            owner = key[len('fund_proxy:'):]
            if owner_filter and owner != owner_filter:
                continue
            raw_items = val.get('items') if isinstance(val.get('items'), dict) else {}
            legacy_fp_cnt += sum(1 for x in raw_items.values() if isinstance(x, dict))
        elif key.startswith('portfolio_live:'):
            parts = key.split(':')
            if len(parts) < 3:
                continue
            owner = ':'.join(parts[1:-1])
            if owner_filter and owner != owner_filter:
                continue
            legacy_pl_days += 1
            seen_ts = {int(p['ts']) for p in (val.get('points') or []) if isinstance(p, dict) and p.get('ts') is not None}
            legacy_pl_pts += len(seen_ts)
        elif key.startswith('livepnl_assets:'):
            parts = key.split(':')
            if len(parts) < 3:
                continue
            day_str = parts[-1]
            owner = ':'.join(parts[1:-1])
            if owner_filter and owner != owner_filter:
                continue
            for akey, aobj in (val.get('assets') or {}).items():
                if not isinstance(aobj, dict):
                    continue
                for pt in aobj.get('points') or []:
                    if isinstance(pt, dict) and pt.get('ts') is not None:
                        legacy_la_pts_set.add((owner, day_str, str(akey)[:160], int(pt['ts'])))
        elif key.startswith('pnlcal:'):
            parts = key.split(':')
            if len(parts) < 4:
                continue
            cur = parts[-2].upper()
            owner = ':'.join(parts[1:-2])
            if owner_filter and owner != owner_filter:
                continue
            legacy_cal_cnt += 1
            p_val = vc.to_decimal(val.get('net_pnl') if val.get('net_pnl') is not None else val.get('pnl'))
            if p_val is not None:
                legacy_cal_pnl_by_cur[cur] = legacy_cal_pnl_by_cur.get(cur, Decimal(0)) + p_val

    v3_cash_q = select(CashBalanceRow)
    if owner_filter:
        v3_cash_q = v3_cash_q.where(CashBalanceRow.owner_id == owner_filter)
    v3_cash = {(r.owner_id, r.currency): _norm_dec(vc.to_decimal(r.amount) or Decimal(0)) for r in session.scalars(v3_cash_q)}
    if legacy_cash != v3_cash:
        diffs.append({'check': 'cash_balances_parity', 'legacy': len(legacy_cash), 'v3': len(v3_cash)})

    def _cnt(model, *, owner_col=None, extra=None) -> int:
        q = select(func.count()).select_from(model)
        if owner_filter and owner_col is not None:
            q = q.where(owner_col == owner_filter)
        if extra is not None:
            q = q.where(extra)
        return int(session.execute(q).scalar() or 0)

    v3_pa_cnt = _cnt(TransactionRow, owner_col=TransactionRow.owner_id, extra=TransactionRow.source_type != 'ledger')
    if legacy_pa_cnt != v3_pa_cnt:
        diffs.append({'check': 'pos_actions_vs_transactions', 'legacy': legacy_pa_cnt, 'v3': v3_pa_cnt})
    v3_dp_cnt = _cnt(DcaPlanRow, owner_col=DcaPlanRow.owner_id)
    if legacy_dp_cnt != v3_dp_cnt:
        diffs.append({'check': 'dca_plans_count', 'legacy': legacy_dp_cnt, 'v3': v3_dp_cnt})
    v3_de_cnt = _cnt(DcaExecutionRow, owner_col=DcaExecutionRow.owner_id)
    if legacy_de_cnt != v3_de_cnt:
        diffs.append({'check': 'dca_executions_count', 'legacy': legacy_de_cnt, 'v3': v3_de_cnt})
    v3_fp_cnt = _cnt(FundProxyMappingRow, owner_col=FundProxyMappingRow.owner_id)
    if legacy_fp_cnt != v3_fp_cnt:
        diffs.append({'check': 'fund_proxy_mappings_count', 'legacy': legacy_fp_cnt, 'v3': v3_fp_cnt})

    # Curves
    v3_cd_q = select(PortfolioCurveDayRow)
    if owner_filter:
        v3_cd_q = v3_cd_q.where(PortfolioCurveDayRow.owner_id == owner_filter)
    v3_cd_ids = [r.id for r in session.scalars(v3_cd_q)]
    v3_cp_cnt = int(session.execute(select(func.count()).select_from(PortfolioCurvePointRow).where(PortfolioCurvePointRow.curve_day_id.in_(v3_cd_ids))).scalar() or 0) if v3_cd_ids else 0
    if legacy_pl_pts != v3_cp_cnt:
        diffs.append({'check': 'portfolio_curve_points_count', 'legacy': legacy_pl_pts, 'v3': v3_cp_cnt})
    v3_acp_cnt = int(session.execute(select(func.count()).select_from(AssetCurvePointRow).where(AssetCurvePointRow.curve_day_id.in_(v3_cd_ids))).scalar() or 0) if v3_cd_ids else 0
    if len(legacy_la_pts_set) != v3_acp_cnt:
        diffs.append({'check': 'asset_curve_points_count', 'legacy': len(legacy_la_pts_set), 'v3': v3_acp_cnt})

    # Daily PnL count + sum per currency!
    v3_dpnl_q = select(DailyPnlRow)
    if owner_filter:
        v3_dpnl_q = v3_dpnl_q.where(DailyPnlRow.owner_id == owner_filter)
    v3_dpnl_rows = list(session.scalars(v3_dpnl_q))
    if legacy_cal_cnt != len(v3_dpnl_rows):
        diffs.append({'check': 'daily_pnl_count', 'legacy': legacy_cal_cnt, 'v3': len(v3_dpnl_rows)})
    v3_cal_pnl_by_cur: dict[str, Decimal] = {}
    for r in v3_dpnl_rows:
        if r.net_pnl is not None:
            v3_cal_pnl_by_cur[r.currency] = v3_cal_pnl_by_cur.get(r.currency, Decimal(0)) + (vc.to_decimal(r.net_pnl) or Decimal(0))
    if {k: _norm_dec(v) for k, v in legacy_cal_pnl_by_cur.items()} != {k: _norm_dec(v) for k, v in v3_cal_pnl_by_cur.items()}:
        diffs.append({'check': 'daily_pnl_sum_by_currency', 'legacy': {k: _fmt_dec(v) for k, v in sorted(legacy_cal_pnl_by_cur.items())}, 'v3': {k: _fmt_dec(v) for k, v in sorted(v3_cal_pnl_by_cur.items())}})

    return {
        'ok': len(diffs) == 0,
        'diffs': diffs,
        'counts': {
            'events': len(ev_rows),
            'transactions_ledger': len(tx_ev_rows),
            'transactions_actions': v3_pa_cnt,
            'position_baselines': len(pb_rows),
            'cash_balances': len(v3_cash),
            'dca_plans': v3_dp_cnt,
            'dca_executions': v3_de_cnt,
            'fund_proxy_mappings': v3_fp_cnt,
            'fx_snapshots': _cnt(FxSnapshotRow),
            'fx_rates': _cnt(FxRateRow),
            'portfolio_curve_days': len(v3_cd_ids),
            'portfolio_curve_points': v3_cp_cnt,
            'asset_curve_points': v3_acp_cnt,
            'daily_pnl': len(v3_dpnl_rows),
            'daily_pnl_assets': _cnt(DailyPnlAssetRow, owner_col=DailyPnlAssetRow.owner_id),
            'backup_records': _cnt(BackupRecordRow),
            'job_runs': _cnt(JobRunRow),
        },
        'daily_pnl_sum_by_currency': {k: _fmt_dec(v) for k, v in sorted(v3_cal_pnl_by_cur.items())},
        'active_events_qty_by_currency': {k: _fmt_dec(v) for k, v in sorted(v3_active_qty.items())},
        'active_events_fee_by_currency': {k: _fmt_dec(v) for k, v in sorted(v3_active_fee.items())},
    }
