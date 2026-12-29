"""8A server-side import commit receipt builder (`GET /api/agent/reviews/imports/{group_id}`).

Strict invariants:
- Strictly owner-isolated (`owner_id` checked on every query); cross-owner returns 404.
- Traverses `ImportCommitGroup -> ImportCommitItem -> source_row_id -> ImportSourceRow -> ImportParseVersion/Source`.
- NEVER returns raw file bytes or filesystem paths.
- Clearly distinguishes `ledger`, `position_action`, `record_only`, `manual_snapshot`, and `retracted` states.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..db import Account, request_owner
from ..ingestion.models import (
    ImportCommitGroup,
    ImportCommitItem,
    ImportParseVersion,
    ImportSource,
    ImportSourceRow,
)

BJ_TZ = ZoneInfo('Asia/Shanghai')


def _parse_iso_bj_month(raw_dt: datetime | str | None) -> tuple[str | None, str | None]:
    """Extract Beijing ISO timestamp and YYYY-MM month ONLY from timezone-aware timestamps (never guess naive strings)."""
    if raw_dt is None:
        return None, None
    dt: datetime | None = None
    if isinstance(raw_dt, datetime):
        if raw_dt.tzinfo is None:
            return None, None
        dt = raw_dt
    elif isinstance(raw_dt, str):
        s = raw_dt.strip()
        if not s:
            return None, None
        try:
            parsed = datetime.fromisoformat(s.replace('Z', '+00:00'))
            if parsed.tzinfo is None:
                return None, None
            dt = parsed
        except ValueError:
            return None, None
    if dt is None:
        return None, None
    bj = dt.astimezone(BJ_TZ)
    return bj.isoformat(), bj.strftime('%Y-%m')


def _build_impact_explanation(write_mode: str, status: str, written: int, record_only: int) -> str:
    if status == 'retracted':
        return '该提交组已撤回（历史状态），原件与审计链已保留，不再作为当期有效交易或持仓。'
    if write_mode == 'record_only':
        return f'已仅记录 {record_only} 条交易明细，不修改持仓、现金或组合净收益；如需计入组合净收益请改用严格账本模式。'
    if write_mode == 'manual_snapshot':
        return f'已更新 {written} 项真实账户持仓快照（无成交流水与批次），不从持仓快照倒推中间交易。'
    if write_mode == 'position_action':
        return f'已写入 {written} 条持仓操作并同步持仓状态；对应日期的收益日结更新并核平后将反映到区间复盘。'
    return f'已提交 {written} 条严格账本流水；若对应月份收益日结尚未更新或存在手填来源冲突，请在日结覆盖齐全后查看月报。'


def get_import_commit_receipt(session, group_id: str) -> dict[str, Any]:
    """Load owner-isolated structured receipt for a committed or retracted `ImportCommitGroup`."""
    owner = request_owner.get() or 'legacy'
    grp = session.scalar(
        select(ImportCommitGroup).where(
            ImportCommitGroup.id == group_id,
            ImportCommitGroup.owner_id == owner,
        )
    )
    if grp is None:
        raise KeyError('未找到该导入提交组。')

    src = session.scalar(
        select(ImportSource).where(
            ImportSource.id == grp.source_id,
            ImportSource.owner_id == owner,
        )
    )
    acct = (
        session.scalar(
            select(Account).where(Account.id == grp.account_id, Account.owner_id == owner)
        )
        if grp.account_id
        else None
    )
    derived_child = session.scalar(
        select(ImportSource)
        .where(
            ImportSource.owner_id == owner,
            ImportSource.source_kind == 'derived_snapshot',
            ImportSource.parent_commit_group_id == grp.id,
            ImportSource.status.notin_(('cancelled',)),
        )
        .order_by(ImportSource.created_at.desc())
        .limit(1)
    )

    commit_items = list(
        session.scalars(
            select(ImportCommitItem)
            .where(
                ImportCommitItem.commit_group_id == grp.id,
                ImportCommitItem.owner_id == owner,
            )
            .order_by(ImportCommitItem.id.asc())
        )
    )

    pv_rows = list(
        session.scalars(
            select(ImportSourceRow)
            .where(
                ImportSourceRow.parse_version_id == grp.parse_version_id,
                ImportSourceRow.owner_id == owner,
            )
            .order_by(ImportSourceRow.row_index.asc())
        )
    )
    row_by_id = {r.id: r for r in pv_rows}

    summary = grp.summary if isinstance(grp.summary, dict) else {}
    skipped_exact = int(summary.get('skipped_exact_count') or 0)
    excluded_idx_set = {
        int(i)
        for i in (summary.get('excluded_row_indices') or [])
        if isinstance(i, int) or (isinstance(i, str) and i.isdigit())
    }
    excluded_cnt = sum(
        1
        for r in pv_rows
        if r.role == 'excluded'
        or (r.role == 'trade' and (not r.included or r.row_index in excluded_idx_set))
    )
    unresolved_cnt = sum(1 for r in pv_rows if r.role == 'unresolved')
    verification_cnt = sum(1 for r in pv_rows if r.role == 'verification')

    currencies: set[str] = set()
    months: set[str] = set()
    month_cur_pairs: set[tuple[str, str]] = set()
    snap_cur = str(summary.get('snapshot_currency') or '').strip().upper()
    if snap_cur:
        currencies.add(snap_cur)
    if acct and acct.currency:
        currencies.add(str(acct.currency).strip().upper())

    # Step 09.3: Include verified statement period month even for zero-trade months so receipt jumps cleanly!
    stmt_to_str = str(summary.get('statement_to') or '').strip()
    if len(stmt_to_str) >= 7:
        st_mon = stmt_to_str[:7]
        months.add(st_mon)
        eff_acct_cur = str(summary.get('currency') or (acct.currency if acct else '') or '').strip().upper()
        if eff_acct_cur:
            currencies.add(eff_acct_cur)
            month_cur_pairs.add((st_mon, eff_acct_cur))

    # Deterministic ordering strictly by source row_index (then item id)
    commit_items.sort(
        key=lambda ci: (
            row_by_id[ci.source_row_id].row_index if (ci.source_row_id and ci.source_row_id in row_by_id) else 10**9,
            ci.id,
        )
    )

    items_out: list[dict[str, Any]] = []
    record_only_cnt = 0
    written_cnt = 0

    for ci in commit_items:
        sr = row_by_id.get(ci.source_row_id) if ci.source_row_id else None
        if ci.target_kind == 'record_only':
            record_only_cnt += 1
        else:
            written_cnt += 1

        sym = str(ci.symbol or (sr.symbol if sr else '') or '').strip().upper()
        kind = str((sr.kind if sr else '') or ci.target_kind).strip().upper()
        cur = str((sr.trade_currency if sr else '') or (acct.currency if acct else '') or '').strip().upper()
        if cur:
            currencies.add(cur)

        raw_d = (sr.raw_data if (sr and isinstance(sr.raw_data, dict)) else {})
        dt_src: datetime | str | None = None
        if sr is not None:
            dt_src = sr.occurred_at_utc or raw_d.get('snapshot_as_of')
        occ_bj, mon_bj = _parse_iso_bj_month(dt_src)
        if mon_bj:
            months.add(mon_bj)
            if cur:
                month_cur_pairs.add((mon_bj, cur))

        loc = sr.locator if (sr and isinstance(sr.locator, dict)) else {}
        has_loc = bool(loc.get('attachment_id') or loc.get('row') or loc.get('sheet'))

        items_out.append({
            'item_id': ci.id,
            'source_row_id': ci.source_row_id,
            'target_kind': ci.target_kind,
            'target_id': ci.target_id,
            'symbol': sym,
            'kind': kind,
            'currency': cur,
            'occurred_at_bj': occ_bj,
            'month_bj': mon_bj,
            'status': ci.status,
            'has_original_locator': has_loc,
        })

    sorted_currencies = sorted(currencies)
    sorted_months = sorted(months)
    sorted_pairs = [{'month': m, 'currency': c} for m, c in sorted(month_cur_pairs)]
    write_mode = str(grp.write_mode or 'record_only').strip().lower()
    if write_mode not in {'record_only', 'position_action', 'ledger', 'manual_snapshot'}:
        write_mode = 'record_only'
    grp_status = 'retracted' if grp.status == 'retracted' else 'committed'
    is_retracted = grp_status == 'retracted'
    default_pair = sorted_pairs[-1] if sorted_pairs else None

    return {
        'commit_group_id': grp.id,
        'source_id': grp.source_id,
        'source_kind': src.source_kind if src else 'file',
        'filename': src.filename if src else '(未知来源)',
        'batch_id': grp.batch_id,
        'account_id': grp.account_id,
        'account_name': acct.name if acct else None,
        'account_currency': str(acct.currency).strip().upper() if (acct and acct.currency) else None,
        'write_mode': write_mode,
        'status': grp_status,
        'is_retracted': is_retracted,
        'created_at': grp.created_at.astimezone(BJ_TZ).isoformat() if grp.created_at else '',
        'retracted_at': grp.retracted_at.astimezone(BJ_TZ).isoformat() if grp.retracted_at else None,
        'parent_commit_group_id': grp.parent_commit_group_id,
        'derived_snapshot_source_id': derived_child.id if derived_child else None,
        'counts': {
            'written': written_cnt,
            'record_only': record_only_cnt,
            'skipped_exact': skipped_exact,
            'excluded': excluded_cnt,
            'unresolved': unresolved_cnt,
            'verification': verification_cnt,
            'total_source_rows': len(pv_rows),
        },
        'currencies': sorted_currencies,
        'affected_months': sorted_months,
        'month_currency_pairs': sorted_pairs,
        'statement_period': {
            'statement_from': summary.get('statement_from'),
            'statement_to': summary.get('statement_to'),
            'original_statement_from': summary.get('original_statement_from'),
            'original_statement_to': summary.get('original_statement_to'),
            'statement_type': summary.get('statement_type'),
            'period_basis': summary.get('period_basis'),
            'cash_reconciled': summary.get('cash_reconciled'),
            'positions_reconciled': summary.get('positions_reconciled'),
            'coverage_status': summary.get('coverage_status'),
            'zero_trade_verified': bool(summary.get('zero_trade_verified')),
            'promoted_record_only_count': len(summary.get('promoted_record_only_action_ids') or []),
        },
        'impact_explanation': _build_impact_explanation(write_mode, grp_status, written_cnt, record_only_cnt),
        'items': items_out,
        'actions': {
            'can_view_trades': (not is_retracted) and bool(grp.batch_id) and write_mode != 'manual_snapshot',
            'can_view_portfolio': (not is_retracted) and write_mode == 'manual_snapshot',
            'can_review_months': bool(sorted_pairs or sorted_months or sorted_currencies),
            'can_open_original': bool(src.storage_available) if (src and src.source_kind == 'file') else False,
            'default_month': default_pair['month'] if default_pair else (sorted_months[-1] if sorted_months else None),
            'default_currency': default_pair['currency'] if default_pair else (sorted_currencies[0] if sorted_currencies else None),
        },
    }
