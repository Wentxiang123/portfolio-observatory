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
B3_DOMAINS: tuple[str, ...] = ('trades', 'daily_pnl', 'history_curves', 'live_today')
B3_ENABLED_DOMAINS: frozenset[str] = frozenset({'trades', 'daily_pnl'})
B3_DISABLED_DOMAINS: frozenset[str] = frozenset({'history_curves', 'live_today'})
B3_VALID_MODES: frozenset[str] = frozenset({'legacy', 'shadow', 'v3'})
B3_VALID_CHECK_SCOPES: frozenset[str] = frozenset({'full', 'sample'})
GRADUATION_TARGET_DAYS = 7
LEGACY_UNVERSIONED_COMPARISON_VERSION = 0
DOMAIN_COMPARISON_VERSIONS: dict[str, int] = {
    'trades': 1,
    'daily_pnl': 1,
    'history_curves': 0,
    'live_today': 0,
}
SWITCH_KEY_PREFIX = 'v3_b3_read_switches:'
LEDGER_KEY_PREFIX = 'v3_b3_shadow_ledger:'
MAX_LATENCY_SAMPLES = 50
MAX_DIFF_SAMPLES = 20
MAX_DIFF_HISTORY = 50


def _switch_key(owner: str) -> str:
    return f'{SWITCH_KEY_PREFIX}{owner}'


def _ledger_key(owner: str) -> str:
    return f'{LEDGER_KEY_PREFIX}{owner}'


def get_domain_comparison_version(domain: str) -> int:
    dom = str(domain or '').strip().lower()
    return int(DOMAIN_COMPARISON_VERSIONS.get(dom, 1))


def _lock_and_get_setting_dict(session, key: str) -> tuple[Setting | None, dict[str, Any]]:
    """Ensure `settings` row exists and acquire `FOR UPDATE` row lock to prevent concurrent lost updates."""
    if hasattr(session, 'scalar'):
        session.execute(
            pg_insert(Setting)
            .values(key=key, value={})
            .on_conflict_do_nothing(index_elements=['key'])
        )
        row = session.scalar(select(Setting).where(Setting.key == key).with_for_update())
        if row is not None:
            return row, dict(row.value) if isinstance(row.value, dict) else {}
    row = session.get(Setting, key)
    return row, dict(row.value) if (row is not None and isinstance(row.value, dict)) else {}


def _save_locked_setting_dict(session, key: str, row: Setting | None, value: dict[str, Any]) -> None:
    if row is not None:
        row.value = value
        if hasattr(session, 'flush'):
            session.flush()
    else:
        session.execute(
            pg_insert(Setting)
            .values(key=key, value=value)
            .on_conflict_do_update(index_elements=['key'], set_={'value': value})
        )


def _normalize_version_entry(domain: str, version: int, raw: Any) -> dict[str, Any]:
    d = dict(raw) if isinstance(raw, dict) else {}
    ver_int = int(version)
    is_legacy_unversioned = ver_int <= LEGACY_UNVERSIONED_COMPARISON_VERSION
    sample_dates = sorted({str(x).strip() for x in (d.get('sample_observed_dates') or []) if str(x).strip()})[-30:]
    if is_legacy_unversioned:
        # Legacy unversioned records may mix GET samples and MUST NEVER count as full cutover days.
        full_dates: list[str] = []
        legacy_dates = sorted({str(x).strip() for x in (d.get('observed_dates') or d.get('full_observed_dates') or []) if str(x).strip()})[-30:]
    else:
        full_dates = sorted({str(x).strip() for x in (d.get('full_observed_dates') or []) if str(x).strip()})[-30:]
        legacy_dates = list(full_dates)

    total_checks = int(d.get('total_checks') or 0)
    pass_count = int(d.get('pass_count') or 0)
    diff_count = int(d.get('diff_count') or 0)
    sample_checks = int(d.get('sample_checks') or 0)
    sample_pass_count = int(d.get('sample_pass_count') or 0)
    sample_diff_count = int(d.get('sample_diff_count') or 0)
    if is_legacy_unversioned:
        full_checks = 0
        full_pass_count = 0
        full_diff_count = 0
    elif 'full_checks' in d:
        full_checks = int(d.get('full_checks') or 0)
        full_pass_count = int(d.get('full_pass_count') or 0)
        full_diff_count = int(d.get('full_diff_count') or 0)
    else:
        full_checks = 0
        full_pass_count = 0
        full_diff_count = 0

    leg_samples = [float(x) for x in (d.get('legacy_ms_samples') or [])][-MAX_LATENCY_SAMPLES:]
    v3_samples = [float(x) for x in (d.get('v3_ms_samples') or [])][-MAX_LATENCY_SAMPLES:]
    diff_history = [dict(x) for x in (d.get('diff_history') or []) if isinstance(x, dict)][-MAX_DIFF_HISTORY:]
    last_diffs = list(d.get('last_diffs') or [])[:10]
    if not diff_history and diff_count > 0 and last_diffs:
        diff_history.append({
            'checked_at': d.get('last_checked_at'),
            'observed_date_bj': legacy_dates[-1] if legacy_dates else None,
            'check_scope': d.get('last_check_scope') or ('legacy_unversioned' if is_legacy_unversioned else 'full'),
            'comparison_version': ver_int,
            'diff_count': int(d.get('last_diff_count') or len(last_diffs)),
            'diffs': last_diffs,
        })

    return {
        'domain': domain,
        'comparison_version': ver_int,
        'total_checks': total_checks,
        'pass_count': pass_count,
        'diff_count': diff_count,
        'full_checks': full_checks,
        'full_pass_count': full_pass_count,
        'full_diff_count': full_diff_count,
        'full_observed_dates': full_dates,
        'full_observed_days_count': len(full_dates),
        'sample_checks': sample_checks,
        'sample_pass_count': sample_pass_count,
        'sample_diff_count': sample_diff_count,
        'sample_observed_dates': sample_dates,
        'observed_dates': legacy_dates,
        'observed_days_count': len(full_dates),
        'graduation_target_days': GRADUATION_TARGET_DAYS,
        'legacy_ms_samples': leg_samples,
        'v3_ms_samples': v3_samples,
        'legacy_p95_ms': d.get('legacy_p95_ms') if d.get('legacy_p95_ms') is not None else _p95(leg_samples),
        'v3_p95_ms': d.get('v3_p95_ms') if d.get('v3_p95_ms') is not None else _p95(v3_samples),
        'p95_ratio': d.get('p95_ratio'),
        'last_checked_at': d.get('last_checked_at'),
        'last_full_checked_at': d.get('last_full_checked_at'),
        'last_check_scope': d.get('last_check_scope'),
        'last_status': d.get('last_status') or 'unverified',
        'last_diff_count': int(d.get('last_diff_count') or 0),
        'last_diffs': last_diffs,
        'diff_history': diff_history,
    }


def _normalize_domain_ledger(domain: str, raw_dom: Any) -> dict[str, Any]:
    cur_ver = get_domain_comparison_version(domain)
    if not isinstance(raw_dom, dict) or not raw_dom:
        return {
            'domain': domain,
            'current_comparison_version': cur_ver,
            'versions': {},
        }
    versions_out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_dom.get('versions'), dict):
        for vk, vraw in raw_dom['versions'].items():
            try:
                vi = int(vk)
            except (TypeError, ValueError):
                continue
            versions_out[str(vi)] = _normalize_version_entry(domain, vi, vraw)
    elif any(k in raw_dom for k in ('total_checks', 'observed_dates', 'full_checks', 'diff_count', 'last_checked_at')):
        # Unversioned legacy flat records are preserved strictly as historical version 0
        # and can NEVER satisfy the current version's cutover gate.
        raw_ver = raw_dom.get('comparison_version')
        if raw_ver is None:
            legacy_ver = LEGACY_UNVERSIONED_COMPARISON_VERSION
        else:
            try:
                parsed_v = int(raw_ver)
                legacy_ver = parsed_v if parsed_v > 0 else LEGACY_UNVERSIONED_COMPARISON_VERSION
            except (TypeError, ValueError):
                legacy_ver = LEGACY_UNVERSIONED_COMPARISON_VERSION
        versions_out[str(legacy_ver)] = _normalize_version_entry(domain, legacy_ver, raw_dom)
    return {
        'domain': domain,
        'current_comparison_version': cur_ver,
        'versions': versions_out,
    }


def _evaluate_cutover_gate(domain: str, vdoc: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if domain not in B3_ENABLED_DOMAINS:
        reasons.append('domain_disabled_unimplemented')
        return False, reasons
    cur_ver = get_domain_comparison_version(domain)
    ver = int(vdoc.get('comparison_version') or 0)
    if ver <= LEGACY_UNVERSIONED_COMPARISON_VERSION or ver != cur_ver:
        reasons.append(f'stale_comparison_version:v{ver}!=v{cur_ver}')
    full_checks = int(vdoc.get('full_checks') or 0)
    full_obs_days = len(vdoc.get('full_observed_dates') or [])
    total_diffs = int(vdoc.get('diff_count') or 0)
    full_diffs = int(vdoc.get('full_diff_count') or 0)
    if full_checks <= 0:
        reasons.append('no_full_shadow_checks')
    if full_obs_days < GRADUATION_TARGET_DAYS:
        reasons.append(f'insufficient_full_observed_days:{full_obs_days}/{GRADUATION_TARGET_DAYS}')
    if total_diffs > 0 or full_diffs > 0:
        reasons.append(f'unresolved_shadow_diffs:{max(total_diffs, full_diffs)}')
    return len(reasons) == 0, reasons


def _is_domain_cutover_ready(ledger_doc: dict[str, Any], domain: str) -> bool:
    if domain not in B3_ENABLED_DOMAINS:
        return False
    dom_ledger = _normalize_domain_ledger(domain, ledger_doc.get(domain))
    cur_ver = get_domain_comparison_version(domain)
    vdoc = _normalize_version_entry(domain, cur_ver, dom_ledger['versions'].get(str(cur_ver)))
    ready, _reasons = _evaluate_cutover_gate(domain, vdoc)
    return ready


def get_b3_read_switches(session, owner: str | None = None) -> dict[str, str]:
    """Return effective per-domain B3 read switches (`legacy` | `shadow` | `v3`).

    Invariants:
    - Disabled/unimplemented domains always return `'legacy'`.
    - Explicit `'legacy'` rollback persisted in `settings` takes priority over `V3_READ_MODE_*` env vars.
    - Neither `V3_READ_MODE_*` env vars nor a previously persisted `'v3'` switch may bypass
      the server-side cutover gate (7 distinct full-check Beijing dates & 0 diffs on current version).
    """
    eff_owner = owner or request_owner.get() or 'legacy'
    stored: dict[str, Any] = {}
    row = session.get(Setting, _switch_key(eff_owner))
    if row is not None and isinstance(row.value, dict):
        stored = row.value

    ledger_doc: dict[str, Any] | None = None
    out: dict[str, str] = {}
    for dom in B3_DOMAINS:
        if dom in B3_DISABLED_DOMAINS:
            out[dom] = 'legacy'
            continue
        stored_val = str(stored.get(dom) or '').strip().lower()
        if stored_val == 'legacy':
            # Explicit rollback to legacy always takes priority over environment variables.
            out[dom] = 'legacy'
            continue
        env_name = f'V3_READ_MODE_{dom.upper()}'
        env_val = str(os.environ.get(env_name) or '').strip().lower()
        if stored_val in B3_VALID_MODES:
            candidate = stored_val
        elif env_val in B3_VALID_MODES:
            candidate = env_val
        else:
            candidate = 'legacy'

        if candidate == 'v3':
            if ledger_doc is None:
                l_row = session.get(Setting, _ledger_key(eff_owner))
                ledger_doc = dict(l_row.value) if (l_row is not None and isinstance(l_row.value, dict)) else {}
            if not _is_domain_cutover_ready(ledger_doc, dom):
                candidate = 'legacy'
        out[dom] = candidate
    return out


def set_b3_read_switch(
    session,
    owner: str,
    domain: str,
    mode: str,
    *,
    comparison_version: int | None = None,
) -> dict[str, str]:
    """Persist a per-domain B3 read switch (`legacy` | `shadow` | `v3`) with server-side cutover gates."""
    dom = str(domain or '').strip().lower()
    m = str(mode or '').strip().lower()
    if dom not in B3_DOMAINS:
        raise ValueError(f'不支持的 B3 域：{domain}（仅支持 {", ".join(B3_DOMAINS)}）。')
    if m not in B3_VALID_MODES:
        raise ValueError(f'不支持的读源模式：{mode}（仅支持 legacy、shadow、v3）。')
    if dom in B3_DISABLED_DOMAINS and m != 'legacy':
        raise ValueError(f'B3 域 {dom} 尚未实现独立读取器，当前禁止切换到 {m}（仅允许保持 legacy）。')

    s_key = _switch_key(owner)
    s_row, stored_switches = _lock_and_get_setting_dict(session, s_key)

    if m == 'v3':
        cur_ver = get_domain_comparison_version(dom)
        if comparison_version is not None and int(comparison_version) != cur_ver:
            raise ValueError(
                f'禁止使用旧或非当前比较版本 v{comparison_version} 切入 v3'
                f'（当前有效比较版本为 v{cur_ver}）。'
            )
        l_key = _ledger_key(owner)
        _l_row, ledger_doc = _lock_and_get_setting_dict(session, l_key)
        dom_ledger = _normalize_domain_ledger(dom, ledger_doc.get(dom))
        vdoc = _normalize_version_entry(dom, cur_ver, dom_ledger['versions'].get(str(cur_ver)))
        ready, reasons = _evaluate_cutover_gate(dom, vdoc)
        if not ready:
            full_days = int(vdoc.get('full_observed_days_count') or 0)
            diff_cnt = int(vdoc.get('diff_count') or 0)
            raise ValueError(
                f'B3 域 {dom}（比较版本 v{cur_ver}）尚未满足切入 v3 的服务端门禁：'
                f'需至少 {GRADUATION_TARGET_DAYS} 个不同北京时间全量比对日且累计差异为 0'
                f'（当前全量观察 {full_days}/{GRADUATION_TARGET_DAYS} 日，全量检查 {vdoc["full_checks"]} 次，累计差异 {diff_cnt} 次；'
                f'阻断项：{", ".join(reasons)}）。'
            )

    new_stored: dict[str, str] = {}
    for d in B3_DOMAINS:
        if d in B3_DISABLED_DOMAINS:
            continue
        raw = str(stored_switches.get(d) or '').strip().lower()
        if raw in B3_VALID_MODES:
            new_stored[d] = raw
    if dom not in B3_DISABLED_DOMAINS:
        new_stored[dom] = m
    _save_locked_setting_dict(session, s_key, s_row, new_stored)
    return get_b3_read_switches(session, owner)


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
            plat_str = acct.platform if acct else ''
            rel_sym = str(payload.get('related_symbol') or '').strip().upper()
            sub_kind = str(payload.get('sub_kind') or '').strip().lower()
            intent_tag = str(payload.get('intent_tag') or '').strip()
            ev_note = str(payload.get('note') or payload.get('description') or '').strip()
            ev_asset_key = (
                _canonical_asset_key(
                    symbol=sym,
                    currency=ev_cur,
                    platform=plat_str,
                )
                if sym != ev_cur
                else f'cash:{ev_cur}'
            )
            rel_asset_key = (
                _canonical_asset_key(symbol=rel_sym, currency=ev_cur, platform=plat_str)
                if rel_sym and rel_sym != ev_cur
                else ''
            )
            rows.append({
                'id': f'tx:{tx.id}',
                'asset_key': ev_asset_key,
                'related_symbol': rel_sym,
                'related_asset_key': rel_asset_key,
                'sub_kind': sub_kind,
                'intent_tag': intent_tag,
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
                'platform': plat_str,
                'account_name': acct.name if acct else '',
                'batch_id': tx.source_batch_id,
                'source_filename': batch.filename if batch else '',
                'external_ref': tx.external_ref or '',
                'note': ev_note,
                'is_record_only': False,
                'is_reverted': is_reverted,
                'is_in_transit': False,
                'is_baseline': tx.transaction_type.upper() == 'OPENING',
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
            act_plat = str(payload.get('platform') or '')
            act_rel_sym = str(payload.get('related_symbol') or '').strip().upper()
            act_rel_akey = (
                _canonical_asset_key(symbol=act_rel_sym, currency=cur, platform=act_plat)
                if act_rel_sym and act_rel_sym != cur
                else ''
            )
            act_intent = str(
                payload.get('intent_tag')
                or ('dca' if (linked_dca is not None or payload.get('dca_plan_id') or tx.source_type == 'dca') else '')
            ).strip()
            rows.append({
                'id': f'pa:{aid or tx.id}',
                'action_id': aid or None,
                'asset_key': act_asset_key,
                'related_symbol': act_rel_sym,
                'related_asset_key': act_rel_akey,
                'sub_kind': str(payload.get('sub_kind') or '').strip().lower(),
                'intent_tag': act_intent,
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
        dca_sym = str(de.symbol or p.get('symbol') or '')
        dca_cur = str(de.currency or p.get('currency') or '').upper()
        dca_plat = str(p.get('platform') or '')
        dca_akey = _canonical_asset_key(
            raw_key=p.get('asset_key'),
            symbol=dca_sym,
            currency=dca_cur,
            market=p.get('market'),
            platform=dca_plat,
            asset_type=p.get('asset_type'),
        )
        rows.append({
            'id': f'dca:{p.get("id") or de.id}',
            'action_id': aid or None,
            'asset_key': dca_akey,
            'related_symbol': '',
            'related_asset_key': '',
            'sub_kind': '',
            'intent_tag': str(p.get('intent_tag') or 'dca').strip(),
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
    'asset_key',
    'related_asset_key',
    'is_executed',
    'is_baseline',
    'note',
    'source_kind',
    'occurred_at',
    'action',
    'symbol',
    'related_symbol',
    'sub_kind',
    'intent_tag',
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
    return tuple(str(r.get(f) or '') for f in _COMPARE_FIELDS)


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
                        'legacy': '[redacted]' if fld == 'note' else lr.get(fld),
                        'v3': '[redacted]' if fld == 'note' else vr.get(fld),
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
    check_scope: str = 'full',
    comparison_version: int | None = None,
    observed_date_bj: str | None = None,
) -> dict[str, Any]:
    """Persist cross-restart B3 shadow observation metrics in `settings` with row-lock & version retention."""
    dom = str(domain or '').strip().lower()
    if dom not in B3_DOMAINS:
        raise ValueError(f'不支持的 B3 域：{domain}（仅支持 {", ".join(B3_DOMAINS)}）。')
    scope = str(check_scope or 'full').strip().lower()
    if scope not in B3_VALID_CHECK_SCOPES:
        raise ValueError(f'不支持的比对范围：{check_scope}（仅支持 full、sample）。')

    eff_ver = int(comparison_version) if comparison_version is not None else get_domain_comparison_version(dom)
    if eff_ver <= LEGACY_UNVERSIONED_COMPARISON_VERSION:
        raise ValueError(f'比较版本必须为正整数，不能写入历史无版本桶：{eff_ver}。')
    now_bj = now().astimezone(BJ_TZ)
    checked_at_iso = now_bj.isoformat()
    obs_date = str(observed_date_bj or now_bj.date().isoformat()).strip()

    key = _ledger_key(owner)
    row, doc = _lock_and_get_setting_dict(session, key)
    dom_ledger = _normalize_domain_ledger(dom, doc.get(dom))
    ver_key = str(eff_ver)
    vdoc = _normalize_version_entry(dom, eff_ver, dom_ledger['versions'].get(ver_key))

    leg_samples = (list(vdoc.get('legacy_ms_samples') or []) + [round(float(legacy_ms), 3)])[-MAX_LATENCY_SAMPLES:]
    v3_samples = (list(vdoc.get('v3_ms_samples') or []) + [round(float(v3_ms), 3)])[-MAX_LATENCY_SAMPLES:]
    leg_p95 = _p95(leg_samples)
    v3_p95 = _p95(v3_samples)
    p95_ratio = round(v3_p95 / leg_p95, 3) if (leg_p95 and leg_p95 > 0 and v3_p95 is not None) else None

    full_dates = list(vdoc.get('full_observed_dates') or [])
    sample_dates = list(vdoc.get('sample_observed_dates') or [])
    full_checks = int(vdoc.get('full_checks') or 0)
    full_pass = int(vdoc.get('full_pass_count') or 0)
    full_diff = int(vdoc.get('full_diff_count') or 0)
    sample_checks = int(vdoc.get('sample_checks') or 0)
    sample_pass = int(vdoc.get('sample_pass_count') or 0)
    sample_diff = int(vdoc.get('sample_diff_count') or 0)
    last_full_checked_at = vdoc.get('last_full_checked_at')

    is_ok = bool(ok) and int(diff_count) == 0
    if scope == 'full':
        full_checks += 1
        full_pass += (1 if is_ok else 0)
        full_diff += (0 if is_ok else 1)
        full_dates = sorted(set(full_dates) | {obs_date})[-30:]
        last_full_checked_at = checked_at_iso
    else:
        sample_checks += 1
        sample_pass += (1 if is_ok else 0)
        sample_diff += (0 if is_ok else 1)
        sample_dates = sorted(set(sample_dates) | {obs_date})[-30:]

    diff_history = list(vdoc.get('diff_history') or [])
    if not is_ok:
        diff_history = (
            diff_history
            + [{
                'checked_at': checked_at_iso,
                'observed_date_bj': obs_date,
                'check_scope': scope,
                'comparison_version': eff_ver,
                'diff_count': int(diff_count),
                'diffs': list(diffs[:10]),
            }]
        )[-MAX_DIFF_HISTORY:]

    vdoc.update({
        'domain': dom,
        'comparison_version': eff_ver,
        'total_checks': int(vdoc.get('total_checks') or 0) + 1,
        'pass_count': int(vdoc.get('pass_count') or 0) + (1 if is_ok else 0),
        'diff_count': int(vdoc.get('diff_count') or 0) + (0 if is_ok else 1),
        'full_checks': full_checks,
        'full_pass_count': full_pass,
        'full_diff_count': full_diff,
        'full_observed_dates': full_dates,
        'full_observed_days_count': len(full_dates),
        'sample_checks': sample_checks,
        'sample_pass_count': sample_pass,
        'sample_diff_count': sample_diff,
        'sample_observed_dates': sample_dates,
        'observed_dates': list(full_dates),
        'observed_days_count': len(full_dates),
        'graduation_target_days': GRADUATION_TARGET_DAYS,
        'legacy_ms_samples': leg_samples,
        'v3_ms_samples': v3_samples,
        'legacy_p95_ms': leg_p95,
        'v3_p95_ms': v3_p95,
        'p95_ratio': p95_ratio,
        'last_checked_at': checked_at_iso,
        'last_full_checked_at': last_full_checked_at,
        'last_check_scope': scope,
        'last_status': 'pass' if is_ok else 'diff',
        'last_diff_count': int(diff_count),
        'last_diffs': list(diffs[:10]),
        'diff_history': diff_history,
    })

    versions = dict(dom_ledger['versions'])
    versions[ver_key] = vdoc
    dom_ledger['versions'] = versions
    dom_ledger['current_comparison_version'] = get_domain_comparison_version(dom)

    new_doc = dict(doc)
    new_doc[dom] = dom_ledger
    _save_locked_setting_dict(session, key, row, new_doc)
    return vdoc


def get_b3_shadow_status(
    session,
    owner: str | None = None,
    *,
    comparison_version: int | None = None,
) -> dict[str, Any]:
    eff_owner = owner or request_owner.get() or 'legacy'
    switches = get_b3_read_switches(session, eff_owner)
    row = session.get(Setting, _ledger_key(eff_owner))
    ledger_doc = dict(row.value) if (row is not None and isinstance(row.value, dict)) else {}
    domains: dict[str, Any] = {}
    for dom in B3_DOMAINS:
        dom_ledger = _normalize_domain_ledger(dom, ledger_doc.get(dom))
        eff_ver = int(comparison_version) if comparison_version is not None else get_domain_comparison_version(dom)
        vdoc = _normalize_version_entry(dom, eff_ver, dom_ledger['versions'].get(str(eff_ver)))
        ready, block_reasons = _evaluate_cutover_gate(dom, vdoc)
        enabled = dom in B3_ENABLED_DOMAINS

        version_history: dict[str, dict[str, Any]] = {}
        for vk, vraw in sorted(dom_ledger['versions'].items(), key=lambda kv: int(kv[0])):
            vn = _normalize_version_entry(dom, int(vk), vraw)
            version_history[vk] = {
                'comparison_version': vn['comparison_version'],
                'total_checks': vn['total_checks'],
                'pass_count': vn['pass_count'],
                'diff_count': vn['diff_count'],
                'full_checks': vn['full_checks'],
                'full_pass_count': vn['full_pass_count'],
                'full_diff_count': vn['full_diff_count'],
                'full_observed_days_count': vn['full_observed_days_count'],
                'full_observed_dates': vn['full_observed_dates'],
                'observed_dates': vn['observed_dates'],
                'sample_checks': vn['sample_checks'],
                'sample_pass_count': vn['sample_pass_count'],
                'sample_diff_count': vn['sample_diff_count'],
                'legacy_p95_ms': vn['legacy_p95_ms'],
                'v3_p95_ms': vn['v3_p95_ms'],
                'p95_ratio': vn['p95_ratio'],
                'last_checked_at': vn['last_checked_at'],
                'last_full_checked_at': vn['last_full_checked_at'],
                'last_status': vn['last_status'],
                'last_diff_count': vn['last_diff_count'],
                'diff_history': vn['diff_history'],
            }

        domains[dom] = {
            'mode': switches[dom],
            'enabled': enabled,
            'disabled_reason': None if enabled else '独立 v3 读取器尚未实现，已禁用切换',
            'comparison_version': eff_ver,
            'total_checks': vdoc['total_checks'],
            'pass_count': vdoc['pass_count'],
            'diff_count': vdoc['diff_count'],
            'full_checks': vdoc['full_checks'],
            'full_pass_count': vdoc['full_pass_count'],
            'full_diff_count': vdoc['full_diff_count'],
            'full_observed_days_count': vdoc['full_observed_days_count'],
            'full_observed_dates': vdoc['full_observed_dates'],
            'sample_checks': vdoc['sample_checks'],
            'sample_pass_count': vdoc['sample_pass_count'],
            'sample_diff_count': vdoc['sample_diff_count'],
            'observed_days_count': vdoc['full_observed_days_count'],
            'graduation_target_days': GRADUATION_TARGET_DAYS,
            'ready_for_cutover': ready,
            'cutover_block_reasons': block_reasons,
            'legacy_p95_ms': vdoc['legacy_p95_ms'],
            'v3_p95_ms': vdoc['v3_p95_ms'],
            'p95_ratio': vdoc['p95_ratio'],
            'last_checked_at': vdoc['last_checked_at'],
            'last_full_checked_at': vdoc['last_full_checked_at'],
            'last_check_scope': vdoc['last_check_scope'],
            'last_status': vdoc['last_status'],
            'last_diff_count': vdoc['last_diff_count'],
            'last_diffs': vdoc['last_diffs'],
            'diff_history': vdoc['diff_history'],
            'version_history': version_history,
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
    token = request_owner.set(owner)
    try:
        with engine.connect() as conn:
            conn = conn.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
            with conn.begin():
                ro_flag = conn.execute(text('SHOW transaction_read_only')).scalar()
                if str(ro_flag or '').lower() != 'on':
                    raise RuntimeError(f'Expected READ ONLY transaction, got {ro_flag!r}')
                with SqlSession(bind=conn, autoflush=False, expire_on_commit=False) as s:
                    t0 = time.perf_counter()
                    leg_rows = collect_unified_trades(s, owner)
                    leg_resp = filter_and_summarize_unified_trades(leg_rows, include_all=True, **filters)
                    legacy_ms = (time.perf_counter() - t0) * 1000.0

                    t1 = time.perf_counter()
                    v3_rows = collect_unified_trades_v3(s, owner)
                    v3_resp = filter_and_summarize_unified_trades(v3_rows, include_all=True, **filters)
                    v3_ms = (time.perf_counter() - t1) * 1000.0
    finally:
        request_owner.reset(token)

    cmp_res = compare_trades_responses(leg_resp, v3_resp)
    return {
        **cmp_res,
        'domain': 'trades',
        'read_only_verified': True,
        'legacy_ms': round(legacy_ms, 3),
        'v3_ms': round(v3_ms, 3),
        'checked_at': now().astimezone(BJ_TZ).isoformat(),
    }


def run_readonly_b3_shadow_check(
    engine,
    owner: str,
    *,
    domain: str = 'trades',
    **kwargs: Any,
) -> dict[str, Any]:
    """Dispatch a strict read-only full shadow check for an enabled B3 domain (`trades` | `daily_pnl`)."""
    dom = str(domain or 'trades').strip().lower()
    if dom not in B3_DOMAINS:
        raise ValueError(f'不支持的 B3 域：{domain}（仅支持 {", ".join(B3_DOMAINS)}）。')
    if dom in B3_DISABLED_DOMAINS:
        raise ValueError(f'B3 域 {dom} 尚未实现独立读取器，当前禁止执行影子比对。')
    if dom == 'trades':
        return run_readonly_trades_shadow_check(engine, owner, **kwargs)
    if dom == 'daily_pnl':
        from .daily_pnl_repo import run_readonly_daily_pnl_shadow_check

        return run_readonly_daily_pnl_shadow_check(engine, owner, **kwargs)
    raise ValueError(f'未配置比对器的 B3 域：{dom}。')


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
