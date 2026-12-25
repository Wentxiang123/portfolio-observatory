"""B3 Read-Only Parallel Shadow-Read Engine, Per-Domain Switches & Independent v3 Trades Reader.

Design invariants:
1. Independent v3 `trades` reader (`collect_unified_trades_v3`) reads STRICTLY from v3 relational
   tables (`transactions`, `transaction_legs`, `dca_executions`) + `accounts`/`import_batches`
   metadata — NEVER queries legacy `events` or `pos_actions:*` / `dca_execs:*` settings!
2. Shadow comparison (`run_readonly_trades_shadow_check`) runs inside a PostgreSQL
   `REPEATABLE READ READ ONLY` transaction (verified via `SHOW transaction_read_only`),
   guaranteeing zero business writes and identical MVCC snapshot visibility for legacy vs v3.
3. Cross-restart observation ledger (`v3_b3_shadow_ledger:<owner>`) tracks per-domain check counts,
   diffs, unique observed Beijing dates (for the 7-day graduation gate), and P95 latency ratios.
4. Per-domain read switches (`trades`, `history_curves`, `live_today`) default to `'legacy'` and
   support `'legacy' | 'shadow' | 'v3'` with instant rollback.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import os
import time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session as SqlSession

from .db import Account, Batch, Setting, now, request_owner
from .trades_unified import (
    _NON_EXECUTED_DCA_STATUSES,
    _canonical_asset_key,
    _d,
    _fmt_exact,
    _normalize_action,
    _to_bj_datetime,
    collect_unified_trades,
    filter_and_summarize_unified_trades,
)
from .v3_models import DcaExecutionRow, TransactionLegRow, TransactionRow

BJ_TZ = ZoneInfo('Asia/Shanghai')
B3_DOMAINS: tuple[str, ...] = ('trades', 'history_curves', 'live_today')
B3_VALID_MODES: frozenset[str] = frozenset({'legacy', 'shadow', 'v3'})
SWITCH_KEY_PREFIX = 'v3_b3_read_switches:'
LEDGER_KEY_PREFIX = 'v3_b3_shadow_ledger:'
MAX_LATENCY_SAMPLES = 50
MAX_DIFF_SAMPLES = 20


def _switch_key(owner: str) -> str:
    return f'{SWITCH_KEY_PREFIX}{owner}'


def _ledger_key(owner: str) -> str:
    return f'{LEDGER_KEY_PREFIX}{owner}'


def get_b3_read_switches(session, owner: str | None = None) -> dict[str, str]:
    """Return effective per-domain B3 read switches (`legacy` | `shadow` | `v3`)."""
    eff_owner = owner or request_owner.get() or 'legacy'
    stored: dict[str, Any] = {}
    row = session.get(Setting, _switch_key(eff_owner))
    if row is not None and isinstance(row.value, dict):
        stored = row.value
    out: dict[str, str] = {}
    for dom in B3_DOMAINS:
        env_name = f'V3_READ_MODE_{dom.upper()}'
        env_val = str(os.environ.get(env_name) or '').strip().lower()
        raw = env_val or str(stored.get(dom) or 'legacy').strip().lower()
        out[dom] = raw if raw in B3_VALID_MODES else 'legacy'
    return out


def set_b3_read_switch(session, owner: str, domain: str, mode: str) -> dict[str, str]:
    """Persist a per-domain B3 read switch (`legacy` | `shadow` | `v3`)."""
    dom = str(domain or '').strip().lower()
    m = str(mode or '').strip().lower()
    if dom not in B3_DOMAINS:
        raise ValueError(f'不支持的 B3 域：{domain}（仅支持 {", ".join(B3_DOMAINS)}）。')
    if m not in B3_VALID_MODES:
        raise ValueError(f'不支持的读源模式：{mode}（仅支持 legacy、shadow、v3）。')
    cur = get_b3_read_switches(session, owner)
    cur[dom] = m
    key = _switch_key(owner)
    session.execute(
        pg_insert(Setting)
        .values(key=key, value=cur)
        .on_conflict_do_update(index_elements=['key'], set_={'value': cur})
    )
    return cur


def collect_unified_trades_v3(session, owner: str | None = None) -> list[dict[str, Any]]:
    """Independent v3 unified trades reader using ONLY `transactions`, `transaction_legs`, and `dca_executions`.

    Strictly forbids reading legacy `events`, `pos_actions:*`, or `dca_execs:*`.
    """
    eff_owner = owner or request_owner.get() or 'legacy'
    accounts = {a.id: a for a in session.scalars(select(Account).where(Account.owner_id == eff_owner))}
    batches = {b.id: b for b in session.scalars(select(Batch).where(Batch.owner_id == eff_owner))}

    tx_rows = list(
        session.scalars(
            select(TransactionRow)
            .where(TransactionRow.owner_id == eff_owner)
            .order_by(TransactionRow.occurred_at.desc().nullslast(), TransactionRow.id)
        )
    )
    tx_ids = [t.id for t in tx_rows]
    legs_by_tx: dict[str, list[TransactionLegRow]] = defaultdict(list)
    if tx_ids:
        for leg in session.scalars(
            select(TransactionLegRow)
            .where(TransactionLegRow.owner_id == eff_owner, TransactionLegRow.transaction_id.in_(tx_ids))
        ):
            legs_by_tx[leg.transaction_id].append(leg)

    dca_rows = list(
        session.scalars(
            select(DcaExecutionRow).where(DcaExecutionRow.owner_id == eff_owner)
        )
    )
    dca_by_action_id: dict[str, DcaExecutionRow] = {}
    for de in dca_rows:
        aid = str(de.action_id or '').strip()
        if aid:
            dca_by_action_id[aid] = de

    rows: list[dict[str, Any]] = []
    seen_action_ids: set[str] = set()

    for tx in tx_rows:
        legs = legs_by_tx.get(tx.id, [])
        asset_leg = next((lg for lg in legs if lg.leg_type == 'asset'), None)
        cash_leg = next((lg for lg in legs if lg.leg_type == 'cash'), None)
        fee_leg = next((lg for lg in legs if lg.leg_type == 'fee'), None)
        primary_leg = asset_leg or cash_leg
        payload = tx.payload if isinstance(tx.payload, dict) else {}

        if tx.source_type == 'ledger':
            acct = accounts.get(tx.account_id) if tx.account_id else None
            batch = batches.get(tx.source_batch_id) if tx.source_batch_id else None
            sym = str(primary_leg.instrument_symbol if primary_leg else '').strip()
            ev_cur = str(primary_leg.currency if primary_leg else (acct.currency if acct else '')).upper()
            qty = abs(_d(primary_leg.quantity)) if primary_leg is not None else Decimal(0)
            px = _d(primary_leg.unit_price) if (primary_leg is not None and primary_leg.unit_price is not None) else Decimal(0)
            if asset_leg is not None and px > 0:
                amt = qty * px
            elif primary_leg is not None:
                amt = abs(_d(primary_leg.amount))
            else:
                amt = Decimal(0)
            fee = abs(_d(fee_leg.amount)) if fee_leg is not None else Decimal(0)
            fee_cur = str(fee_leg.currency if fee_leg is not None else ev_cur).upper()
            is_reverted = str(tx.status or '').lower() == 'reverted'
            dt_bj = _to_bj_datetime(tx.occurred_at)
            ev_asset_key = (
                _canonical_asset_key(
                    symbol=sym,
                    currency=ev_cur,
                    platform=acct.platform if acct else '',
                )
                if sym != ev_cur
                else f'cash:{ev_cur}'
            )
            rows.append({
                'id': f'tx:{tx.id}',
                'asset_key': ev_asset_key,
                'source_kind': 'ledger',
                'source_label': '账本流水',
                'occurred_at': dt_bj.isoformat() if dt_bj else '',
                'occurred_date_bj': dt_bj.date().isoformat() if dt_bj else '',
                '_sort_ts': dt_bj.timestamp() if dt_bj else 0.0,
                'action': _normalize_action(tx.transaction_type),
                'raw_kind': tx.transaction_type,
                'symbol': sym,
                'currency': ev_cur,
                'quantity': _fmt_exact(qty),
                'price': _fmt_exact(px),
                'amount': _fmt_exact(amt),
                'fee': _fmt_exact(fee),
                'fee_currency': fee_cur,
                'platform': acct.platform if acct else '',
                'account_name': acct.name if acct else '',
                'batch_id': tx.source_batch_id,
                'source_filename': batch.filename if batch else '',
                'external_ref': tx.external_ref or '',
                'note': '',
                'is_record_only': False,
                'is_reverted': is_reverted,
                'is_in_transit': False,
                'is_baseline': tx.transaction_type == 'OPENING',
                'is_executed': not is_reverted,
                'status': 'reverted' if is_reverted else 'active',
            })
        else:
            aid = str(payload.get('id') or '').strip()
            if not aid and str(tx.idempotency_key or '').startswith('pa:'):
                aid = str(tx.idempotency_key)[3:].strip()
            if aid:
                seen_action_ids.add(aid)
            linked_dca = dca_by_action_id.get(aid) if aid else None
            raw_type = str(payload.get('action_type') or payload.get('kind') or tx.transaction_type or '')
            norm_act = _normalize_action(raw_type)
            is_ro = bool(tx.record_only or payload.get('record_only'))
            tx_st_low = str(tx.status or '').lower()
            is_rev = tx_st_low == 'reverted' or bool(payload.get('reverted'))
            is_transit = tx_st_low == 'in_transit' or str(payload.get('settlement_status') or '').lower() == 'in_transit'
            is_base = norm_act == 'baseline'
            sym = str((asset_leg.instrument_symbol if asset_leg else None) or payload.get('symbol') or '')
            cur = str((asset_leg.currency if asset_leg else None) or payload.get('currency') or '').upper()
            qty = abs(_d(asset_leg.quantity)) if asset_leg is not None else _d(payload.get('quantity'))
            px = (
                _d(asset_leg.unit_price)
                if (asset_leg is not None and asset_leg.unit_price is not None)
                else _d(payload.get('price'))
            )
            amt = (
                abs(_d(asset_leg.amount))
                if asset_leg is not None
                else (_d(payload.get('amount')) if payload.get('amount') not in (None, '') else qty * px)
            )
            fee = abs(_d(fee_leg.amount)) if fee_leg is not None else _d(payload.get('fee'))
            fee_cur = str(
                (fee_leg.currency if fee_leg is not None else None)
                or payload.get('fee_currency')
                or cur
            ).upper()
            if is_ro:
                src_kind = 'record_only'
                src_label = '仅交易明细'
            elif linked_dca is not None or payload.get('dca_plan_id') or tx.source_type == 'dca':
                src_kind = 'dca'
                src_label = '定投执行'
            else:
                src_kind = 'pos_action'
                src_label = '持仓操作'
            status = 'reverted' if is_rev else ('in_transit' if is_transit else 'active')
            dt_bj = _to_bj_datetime(tx.occurred_at or payload.get('occurred_at') or payload.get('created_at'))
            act_asset_key = _canonical_asset_key(
                raw_key=payload.get('asset_key'),
                symbol=sym,
                currency=cur,
                market=payload.get('market'),
                platform=payload.get('platform'),
                asset_type=payload.get('asset_type'),
            )
            rows.append({
                'id': f'pa:{aid or tx.id}',
                'action_id': aid or None,
                'asset_key': act_asset_key,
                'source_kind': src_kind,
                'source_label': src_label,
                'occurred_at': dt_bj.isoformat() if dt_bj else str(payload.get('occurred_at') or ''),
                'occurred_date_bj': dt_bj.date().isoformat() if dt_bj else '',
                '_sort_ts': dt_bj.timestamp() if dt_bj else 0.0,
                'action': norm_act,
                'raw_kind': raw_type,
                'symbol': sym,
                'currency': cur,
                'quantity': _fmt_exact(qty),
                'price': _fmt_exact(px),
                'amount': _fmt_exact(amt),
                'fee': _fmt_exact(fee),
                'fee_currency': fee_cur,
                'platform': str(payload.get('platform') or ''),
                'account_name': '',
                'batch_id': tx.source_batch_id or payload.get('source_batch_id'),
                'source_filename': str(payload.get('source_filename') or ''),
                'external_ref': str(tx.external_ref or payload.get('external_ref') or ''),
                'note': str(payload.get('note') or ''),
                'is_record_only': is_ro,
                'is_reverted': is_rev,
                'is_in_transit': is_transit,
                'is_baseline': is_base,
                'is_executed': not is_rev,
                'dca_plan_id': payload.get('dca_plan_id') or (linked_dca.plan_id if linked_dca else None),
                'status': status,
            })

    # Standalone DCA executions not already represented in `transactions`
    for de in dca_rows:
        aid = str(de.action_id or '').strip()
        if aid and aid in seen_action_ids:
            continue
        p = de.payload if isinstance(de.payload, dict) else {}
        raw_st = str(de.status or p.get('status') or '').strip().lower()
        is_rev = bool(p.get('reverted') or raw_st == 'reverted')
        is_transit = (raw_st == 'awaiting_nav') or (str(p.get('settlement_status') or '').lower() == 'in_transit')
        is_non_exec = raw_st in _NON_EXECUTED_DCA_STATUSES
        qty = _d(de.confirmed_quantity if de.confirmed_quantity is not None else (p.get('quantity') or p.get('shares')))
        px = _d(de.confirmed_price if de.confirmed_price is not None else (p.get('price') or p.get('nav')))
        fee = _d(p.get('fee'))
        amt = _d(de.amount) if de.amount is not None else (qty * px)
        dt_raw = (
            de.occurred_at
            or p.get('confirmed_at')
            or p.get('deducted_at')
            or p.get('occurred_at')
            or p.get('executed_at')
            or de.effective_date
            or de.scheduled_date
            or p.get('trade_date')
        )
        dt_bj = _to_bj_datetime(dt_raw)
        if is_rev:
            status = 'reverted'
        elif raw_st in {'pending', 'skipped', 'awaiting_nav', 'failed'}:
            status = raw_st
        elif is_transit:
            status = 'in_transit'
        else:
            status = 'active'
        rows.append({
            'id': f'dca:{p.get("id") or de.id}',
            'action_id': aid or None,
            'asset_key': str(p.get('asset_key') or de.symbol or ''),
            'source_kind': 'dca',
            'source_label': '定投执行',
            'occurred_at': dt_bj.isoformat() if dt_bj else str(dt_raw or ''),
            'occurred_date_bj': dt_bj.date().isoformat() if dt_bj else '',
            '_sort_ts': dt_bj.timestamp() if dt_bj else 0.0,
            'action': 'buy',
            'raw_kind': raw_st or 'dca_exec',
            'symbol': str(de.symbol or p.get('symbol') or ''),
            'currency': str(de.currency or p.get('currency') or '').upper(),
            'quantity': _fmt_exact(qty),
            'price': _fmt_exact(px),
            'amount': _fmt_exact(amt),
            'fee': _fmt_exact(fee),
            'fee_currency': str(p.get('fee_currency') or de.currency or '').upper(),
            'platform': str(p.get('platform') or ''),
            'account_name': '',
            'batch_id': None,
            'source_filename': '',
            'external_ref': str(p.get('external_ref') or ''),
            'note': str(p.get('note') or ''),
            'is_record_only': bool(p.get('record_only')),
            'is_reverted': is_rev,
            'is_in_transit': is_transit,
            'is_baseline': False,
            'is_executed': not is_non_exec and not is_rev,
            'dca_plan_id': de.plan_id or p.get('plan_id'),
            'scheduled_date': de.scheduled_date,
            'effective_date': de.effective_date,
            'status': status,
        })

    rows.sort(key=lambda r: float(r.get('_sort_ts') or 0.0), reverse=True)
    for r in rows:
        r.pop('_sort_ts', None)
    return rows


_COMPARE_FIELDS: tuple[str, ...] = (
    'source_kind',
    'occurred_at',
    'action',
    'symbol',
    'currency',
    'quantity',
    'price',
    'amount',
    'fee',
    'fee_currency',
    'status',
    'is_record_only',
    'is_reverted',
    'is_in_transit',
    'batch_id',
    'external_ref',
)


def _row_signature(r: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(r.get(f) for f in _COMPARE_FIELDS)


def _row_key(r: dict[str, Any]) -> str:
    return '|'.join([
        str(r.get('source_kind') or ''),
        str(r.get('external_ref') or r.get('action_id') or r.get('occurred_at') or ''),
        str(r.get('symbol') or ''),
        str(r.get('currency') or ''),
    ])


def compare_trades_responses(
    legacy_resp: dict[str, Any],
    v3_resp: dict[str, Any],
) -> dict[str, Any]:
    """Compare filtered legacy vs v3 unified trades payloads field-by-field."""
    diffs: list[dict[str, Any]] = []
    if legacy_resp.get('total') != v3_resp.get('total'):
        diffs.append({
            'kind': 'total_mismatch',
            'field': 'total',
            'legacy': legacy_resp.get('total'),
            'v3': v3_resp.get('total'),
        })
    if legacy_resp.get('summary_by_currency') != v3_resp.get('summary_by_currency'):
        diffs.append({
            'kind': 'summary_mismatch',
            'field': 'summary_by_currency',
            'legacy': legacy_resp.get('summary_by_currency'),
            'v3': v3_resp.get('summary_by_currency'),
        })

    leg_items = legacy_resp.get('items') or []
    v3_items = v3_resp.get('items') or []
    leg_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    v3_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in leg_items:
        leg_by_key[_row_key(it)].append(it)
    for it in v3_items:
        v3_by_key[_row_key(it)].append(it)

    for k in sorted(set(leg_by_key.keys()) | set(v3_by_key.keys())):
        if len(diffs) >= MAX_DIFF_SAMPLES:
            break
        l_list = sorted(leg_by_key.get(k, []), key=_row_signature)
        v_list = sorted(v3_by_key.get(k, []), key=_row_signature)
        if len(l_list) != len(v_list):
            diffs.append({
                'kind': 'row_count_mismatch',
                'key': k,
                'legacy_count': len(l_list),
                'v3_count': len(v_list),
            })
            continue
        for lr, vr in zip(l_list, v_list):
            for fld in _COMPARE_FIELDS:
                if lr.get(fld) != vr.get(fld):
                    diffs.append({
                        'kind': 'field_mismatch',
                        'key': k,
                        'field': fld,
                        'legacy': lr.get(fld),
                        'v3': vr.get(fld),
                    })
                    if len(diffs) >= MAX_DIFF_SAMPLES:
                        break
            if len(diffs) >= MAX_DIFF_SAMPLES:
                break

    return {
        'ok': len(diffs) == 0,
        'status': 'pass' if len(diffs) == 0 else 'diff',
        'diff_count': len(diffs),
        'diffs': diffs,
        'total_legacy': legacy_resp.get('total', 0),
        'total_v3': v3_resp.get('total', 0),
    }


def _p95(samples: list[float]) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, int(len(ordered) * 0.95) - (1 if len(ordered) * 0.95 == int(len(ordered) * 0.95) else 0)))
    return round(ordered[idx], 3)


def record_shadow_observation(
    session,
    owner: str,
    domain: str,
    *,
    ok: bool,
    diff_count: int,
    diffs: list[dict[str, Any]],
    legacy_ms: float,
    v3_ms: float,
) -> dict[str, Any]:
    """Persist cross-restart B3 shadow observation metrics in `settings`."""
    key = _ledger_key(owner)
    row = session.get(Setting, key)
    doc = dict(row.value) if (row is not None and isinstance(row.value, dict)) else {}
    dom_doc = dict(doc.get(domain) or {})

    today_bj = now().astimezone(BJ_TZ).date().isoformat()
    obs_dates = sorted(set(dom_doc.get('observed_dates') or []) | {today_bj})[-30:]
    leg_samples = (list(dom_doc.get('legacy_ms_samples') or []) + [round(legacy_ms, 3)])[-MAX_LATENCY_SAMPLES:]
    v3_samples = (list(dom_doc.get('v3_ms_samples') or []) + [round(v3_ms, 3)])[-MAX_LATENCY_SAMPLES:]
    leg_p95 = _p95(leg_samples)
    v3_p95 = _p95(v3_samples)
    p95_ratio = round(v3_p95 / leg_p95, 3) if (leg_p95 and leg_p95 > 0 and v3_p95 is not None) else None

    dom_doc.update({
        'domain': domain,
        'total_checks': int(dom_doc.get('total_checks') or 0) + 1,
        'pass_count': int(dom_doc.get('pass_count') or 0) + (1 if ok else 0),
        'diff_count': int(dom_doc.get('diff_count') or 0) + (0 if ok else 1),
        'observed_dates': obs_dates,
        'observed_days_count': len(obs_dates),
        'graduation_target_days': 7,
        'legacy_ms_samples': leg_samples,
        'v3_ms_samples': v3_samples,
        'legacy_p95_ms': leg_p95,
        'v3_p95_ms': v3_p95,
        'p95_ratio': p95_ratio,
        'last_checked_at': now().astimezone(BJ_TZ).isoformat(),
        'last_status': 'pass' if ok else 'diff',
        'last_diff_count': int(diff_count),
        'last_diffs': diffs[:10],
    })
    doc[domain] = dom_doc
    session.execute(
        pg_insert(Setting)
        .values(key=key, value=doc)
        .on_conflict_do_update(index_elements=['key'], set_={'value': doc})
    )
    return dom_doc


def get_b3_shadow_status(session, owner: str | None = None) -> dict[str, Any]:
    eff_owner = owner or request_owner.get() or 'legacy'
    switches = get_b3_read_switches(session, eff_owner)
    row = session.get(Setting, _ledger_key(eff_owner))
    ledger_doc = dict(row.value) if (row is not None and isinstance(row.value, dict)) else {}
    domains: dict[str, Any] = {}
    for dom in B3_DOMAINS:
        d = dict(ledger_doc.get(dom) or {})
        obs_days = int(d.get('observed_days_count') or len(d.get('observed_dates') or []))
        domains[dom] = {
            'mode': switches[dom],
            'total_checks': int(d.get('total_checks') or 0),
            'pass_count': int(d.get('pass_count') or 0),
            'diff_count': int(d.get('diff_count') or 0),
            'observed_days_count': obs_days,
            'graduation_target_days': 7,
            'ready_for_cutover': (
                obs_days >= 7
                and int(d.get('diff_count') or 0) == 0
                and int(d.get('total_checks') or 0) > 0
            ),
            'legacy_p95_ms': d.get('legacy_p95_ms'),
            'v3_p95_ms': d.get('v3_p95_ms'),
            'p95_ratio': d.get('p95_ratio'),
            'last_checked_at': d.get('last_checked_at'),
            'last_status': d.get('last_status') or 'unverified',
            'last_diff_count': int(d.get('last_diff_count') or 0),
            'last_diffs': d.get('last_diffs') or [],
        }
    return {
        'switches': switches,
        'domains': domains,
    }


def run_readonly_trades_shadow_check(
    engine,
    owner: str,
    **filters: Any,
) -> dict[str, Any]:
    """Execute a strict `REPEATABLE READ READ ONLY` parallel legacy-vs-v3 trades comparison."""
    with engine.connect() as conn:
        conn = conn.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
        with conn.begin():
            ro_flag = conn.execute(text('SHOW transaction_read_only')).scalar()
            assert str(ro_flag or '').lower() == 'on', f'Expected READ ONLY transaction, got {ro_flag!r}'
            with SqlSession(bind=conn) as s:
                t0 = time.perf_counter()
                leg_rows = collect_unified_trades(s, owner)
                leg_resp = filter_and_summarize_unified_trades(leg_rows, include_all=True, **filters)
                legacy_ms = (time.perf_counter() - t0) * 1000.0

                t1 = time.perf_counter()
                v3_rows = collect_unified_trades_v3(s, owner)
                v3_resp = filter_and_summarize_unified_trades(v3_rows, include_all=True, **filters)
                v3_ms = (time.perf_counter() - t1) * 1000.0

    cmp_res = compare_trades_responses(leg_resp, v3_resp)
    return {
        **cmp_res,
        'domain': 'trades',
        'read_only_verified': True,
        'legacy_ms': round(legacy_ms, 3),
        'v3_ms': round(v3_ms, 3),
        'checked_at': now().astimezone(BJ_TZ).isoformat(),
    }


def query_unified_trades_with_switch(
    session,
    owner: str,
    *,
    q: str = '',
    source_kind: str = 'all',
    currency: str = 'all',
    action: str = 'all',
    status: str = 'all',
    batch_id: str = '',
    date_from: str = '',
    date_to: str = '',
    page: int = 1,
    page_size: int = 50,
    include_all: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Serve unified trades respecting the owner's B3 `trades` read switch (`legacy` | `shadow` | `v3`).

    Returns `(response_payload, shadow_metrics_or_none)` without writing inside the read session.
    """
    mode = get_b3_read_switches(session, owner)['trades']
    filter_kwargs = dict(
        q=q,
        source_kind=source_kind,
        currency=currency,
        action=action,
        status=status,
        batch_id=batch_id,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
        include_all=include_all,
    )
    if mode == 'v3':
        v3_rows = collect_unified_trades_v3(session, owner)
        return filter_and_summarize_unified_trades(v3_rows, **filter_kwargs), None

    t0 = time.perf_counter()
    leg_rows = collect_unified_trades(session, owner)
    leg_resp = filter_and_summarize_unified_trades(leg_rows, **filter_kwargs)
    legacy_ms = (time.perf_counter() - t0) * 1000.0

    if mode != 'shadow':
        return leg_resp, None

    t1 = time.perf_counter()
    v3_rows = collect_unified_trades_v3(session, owner)
    v3_resp = filter_and_summarize_unified_trades(v3_rows, **filter_kwargs)
    v3_ms = (time.perf_counter() - t1) * 1000.0
    cmp_res = compare_trades_responses(leg_resp, v3_resp)
    return leg_resp, {
        **cmp_res,
        'legacy_ms': round(legacy_ms, 3),
        'v3_ms': round(v3_ms, 3),
    }
