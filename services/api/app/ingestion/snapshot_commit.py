"""M2 manual_snapshot commit/retract & per-attachment archiving (Batch 7).

Strict invariants:
- `manual_snapshot` MUST bind an existing, currency-matching real `Account` (NEVER `unassigned:{CUR}`).
- Single currency per commit group; cross-currency mixing is rejected (422); excluded rows remain evidence.
- Uses ONLY `ImportCommitGroup.idempotency_key` (up to 120 chars, non-UUID allowed) and calls
  `manual_holdings.commit_manual_snapshots_in_tx` directly — NEVER writes `ManualSubmission`.
- Uses `ImportCommitGroup.batch_id = None` (creates ZERO cash/trade `Batch`).
- Archives manifest + EVERY active attachment to `var/private/uploads/` via temp-file + verify + no-overwrite;
  on rollback removes ONLY newly created files, never pre-existing vouchers.
- Retract verifies no subsequent manual edits, recomputes live ledger conflict under lock
  (clearing `source_choice` if conflict vanished, restoring if still valid, blocking if new conflict appeared),
  and is idempotent on repeat calls.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
from decimal import Decimal
import hashlib
import os
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select

from ..db import Account, Audit, Event, ManualSnapshot, now, request_owner, uid
from ..domain import compute
from ..manual_holdings import (
    ManualInput,
    commit_manual_snapshots_in_tx,
    latest_snapshots,
    parse_unassigned_currency,
)
from .models import (
    ImportCommitGroup,
    ImportCommitItem,
    ImportParseVersion,
    ImportSource,
    ImportSourceAttachment,
    ImportSourceRow,
)
from .security import resolve_safe_storage_path


def _load_account_events(session, account_id: str) -> list[dict[str, Any]]:
    from datetime import timezone as _tz

    owner = request_owner.get() or 'legacy'
    evs = list(
        session.scalars(
            select(Event)
            .where(Event.owner_id == owner, Event.account_id == account_id, Event.active == 1)
            .order_by(Event.occurred_at.asc(), Event.id.asc())
        )
    )
    return [
        {
            'source_id': e.source_id,
            'occurred_at': (
                e.occurred_at.astimezone(_tz.utc).isoformat()
                if e.occurred_at.tzinfo is not None
                else e.occurred_at.replace(tzinfo=_tz.utc).isoformat()
            ),
            'kind': e.kind,
            'symbol': e.symbol,
            'currency': e.currency,
            'quantity': str(e.quantity),
            'price': str(e.price),
            'fee': str(e.fee),
            'fee_currency': e.fee_currency,
        }
        for e in evs
    ]


def _archive_file_no_overwrite(
    src_path: Path,
    uploads_dir: Path,
    dest_key: str,
    expected_size: int,
    expected_sha256: str,
    rollback_files: ExitStack,
) -> None:
    """Copy verified bytes via temp file in same dir + verify -> exclusive os.link no-overwrite placement."""
    from .committer import CommitConflictError

    if not src_path.is_file() or src_path.stat().st_size != expected_size:
        raise CommitConflictError(f'导入原件缺失或大小已变化（{dest_key}），无法归档提交。')
    data = src_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise CommitConflictError(f'导入原件内容指纹已变化（{dest_key}），无法归档提交。')

    uploads_dir.mkdir(parents=True, exist_ok=True)
    dest = resolve_safe_storage_path(uploads_dir, dest_key)
    if dest is None:
        raise CommitConflictError('归档凭证路径无效。')
    dest.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = dest.parent / f'.ta_{uid().replace("-", "")[:12]}.tmp'
    try:
        with tmp_path.open('wb') as f:
            f.write(data)
            f.flush()
        if tmp_path.stat().st_size != expected_size or hashlib.sha256(tmp_path.read_bytes()).hexdigest() != expected_sha256:
            raise CommitConflictError('归档临时文件完整性核验失败。')
        try:
            os.link(tmp_path, dest)
        except FileExistsError:
            if (
                dest.is_file()
                and dest.stat().st_size == expected_size
                and hashlib.sha256(dest.read_bytes()).hexdigest() == expected_sha256
            ):
                # Reused pre-existing identical file -> NEVER register rollback deletion!
                return
            raise CommitConflictError(f'归档目录同名文件（{dest_key}）内容不一致，无法覆盖。') from None
        # Only register rollback unlink when THIS call created `dest`!
        rollback_files.callback(dest.unlink, missing_ok=True)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def archive_package_attachments_for_commit(
    session,
    src: ImportSource,
    private_dir: Path,
    rollback_files: ExitStack,
) -> tuple[str | None, dict[str, Any] | None, list[dict[str, Any]]]:
    """Archive manifest + every active attachment of a package (or reuse parent's for derived_snapshot)."""
    from .committer import CommitConflictError

    owner = request_owner.get() or 'legacy'
    if src.source_kind == 'derived_snapshot':
        if not src.parent_commit_group_id:
            raise CommitConflictError('派生草稿缺少父提交组引用。')
        parent_grp = session.scalar(
            select(ImportCommitGroup).where(
                ImportCommitGroup.id == src.parent_commit_group_id,
                ImportCommitGroup.owner_id == owner,
            )
        )
        if parent_grp is None or parent_grp.status != 'committed':
            raise CommitConflictError('父提交组不存在或已撤销，无法提交派生快照。')
        uploads_dir = private_dir / 'uploads'
        parent_summ = parent_grp.summary if isinstance(parent_grp.summary, dict) else {}
        manifest_meta: dict[str, Any] | None = None
        if parent_grp.archived_manifest_key:
            pm = resolve_safe_storage_path(uploads_dir, parent_grp.archived_manifest_key)
            if pm is None or not pm.is_file():
                raise CommitConflictError('父提交组已归档清单文件缺失，无法提交派生快照。')
            pm_bytes = pm.read_bytes()
            pm_sha = hashlib.sha256(pm_bytes).hexdigest()
            exp_p_sha = str(parent_summ.get('archived_manifest_sha256') or '').strip()
            exp_p_size = parent_summ.get('archived_manifest_byte_size')
            if exp_p_size is not None and len(pm_bytes) != int(exp_p_size):
                raise CommitConflictError('父提交组已归档清单大小核验失败。')
            if exp_p_sha and pm_sha != exp_p_sha:
                raise CommitConflictError('父提交组已归档清单指纹核验失败。')
            manifest_meta = {
                'storage_key': parent_grp.archived_manifest_key,
                'sha256': pm_sha,
                'byte_size': len(pm_bytes),
            }
        arc_list = list(parent_grp.archived_attachments or [])
        for item in arc_list:
            if not isinstance(item, dict) or not item.get('storage_key'):
                continue
            pf = resolve_safe_storage_path(uploads_dir, str(item['storage_key']))
            if pf is None or not pf.is_file():
                raise CommitConflictError(f'父提交组已归档附件缺失（{item.get("filename") or item["storage_key"]}），无法提交派生快照。')
            data = pf.read_bytes()
            if item.get('byte_size') is not None and len(data) != int(item['byte_size']):
                raise CommitConflictError('父提交组已归档附件大小核验失败。')
            if item.get('sha256') and hashlib.sha256(data).hexdigest() != str(item['sha256']):
                raise CommitConflictError('父提交组已归档附件指纹核验失败。')
        return parent_grp.archived_manifest_key, manifest_meta, arc_list

    if src.source_kind != 'package':
        return None, None, []

    uploads_dir = private_dir / 'uploads'
    ing_dir = private_dir / 'ingestion'
    active_atts = list(
        session.scalars(
            select(ImportSourceAttachment)
            .where(
                ImportSourceAttachment.owner_id == owner,
                ImportSourceAttachment.source_id == src.id,
                ImportSourceAttachment.active_in_manifest.is_(True),
            )
            .order_by(ImportSourceAttachment.sort_order.asc(), ImportSourceAttachment.created_at.asc())
        )
    )
    if not active_atts:
        raise CommitConflictError('导入包缺少有效附件，无法归档提交。')

    # Manifest MUST exist on disk and match frozen `src.sha256` (never compute expected sha from disk!)
    m_src = resolve_safe_storage_path(ing_dir, src.storage_key)
    if m_src is None or not m_src.is_file():
        raise CommitConflictError('导入包冻结清单文件缺失，无法归档提交。')
    m_bytes = m_src.read_bytes()
    if hashlib.sha256(m_bytes).hexdigest() != src.sha256:
        raise CommitConflictError('导入包冻结清单内容指纹已变化，无法归档提交。')
    if int(src.byte_size or 0) > 0 and len(m_bytes) != int(src.byte_size):
        raise CommitConflictError('导入包冻结清单大小已变化，无法归档提交。')
    _archive_file_no_overwrite(m_src, uploads_dir, src.storage_key, len(m_bytes), src.sha256, rollback_files)
    manifest_key = src.storage_key
    manifest_meta = {
        'storage_key': manifest_key,
        'sha256': src.sha256,
        'byte_size': len(m_bytes),
    }

    archived_meta: list[dict[str, Any]] = []
    for att in active_atts:
        a_src = resolve_safe_storage_path(ing_dir, att.storage_key)
        if a_src is None:
            raise CommitConflictError(f'附件存储路径无效：{att.filename}')
        _archive_file_no_overwrite(
            a_src,
            uploads_dir,
            att.storage_key,
            int(att.byte_size),
            att.sha256,
            rollback_files,
        )
        att.archived_storage_key = att.storage_key
        att.storage_status = 'archived'
        archived_meta.append({
            'attachment_id': att.id,
            'storage_key': att.storage_key,
            'sha256': att.sha256,
            'byte_size': int(att.byte_size),
            'filename': att.filename,
            'mime_type': att.mime_type,
        })
    return manifest_key, manifest_meta, archived_meta


def commit_manual_snapshot_source(
    session,
    src: ImportSource,
    pv: ImportParseVersion,
    *,
    account_id: str | None,
    idem: str,
    digest_clean: str,
    req_fp: str,
    snapshot_currency: str | None,
    excluded_row_indices: list[int] | None,
    private_dir: Path,
    rollback_files: ExitStack,
) -> dict[str, Any]:
    """Commit snapshot candidate rows into `manual_snapshots` without creating any `Batch` or `ManualSubmission`."""
    from .committer import CommitConflictError
    from .packages import cleanup_expired_draft_attachments

    owner = request_owner.get() or 'legacy'
    eff_acct_id = str(account_id or src.selected_account_id or '').strip()
    if not eff_acct_id or parse_unassigned_currency(eff_acct_id) is not None:
        raise ValueError('持仓快照导入必须选择已有的真实账户，禁止使用未分配账户（unassigned）。')

    acc = session.scalar(
        select(Account)
        .where(Account.id == eff_acct_id, Account.owner_id == owner)
        .with_for_update()
    )
    if acc is None:
        raise ValueError('选中的目标真实账户不存在。')

    pv_meta = pv.metadata_summary if isinstance(pv.metadata_summary, dict) else {}
    bound_cur = str(pv_meta.get('review_snapshot_currency') or '').strip().upper() or None
    eff_cur = str(snapshot_currency or bound_cur or acc.currency or '').strip().upper()
    if bound_cur is not None and snapshot_currency is not None and eff_cur != bound_cur:
        raise CommitConflictError(f'提交的快照币种（{eff_cur}）与核对预览绑定币种（{bound_cur}）不一致，禁止改参提交。请先保存核对并重新预览。')
    if eff_cur != str(acc.currency or '').strip().upper():
        raise ValueError(f'快照提交币种（{eff_cur}）与所选账户币种（{acc.currency}）不一致，请按单一币种分别提交。')

    bound_excl_raw = pv_meta.get('review_excluded_row_indices')
    bound_excl = sorted({int(i) for i in bound_excl_raw}) if isinstance(bound_excl_raw, list) else []
    if excluded_row_indices is not None:
        req_excl = sorted({int(i) for i in excluded_row_indices})
        if req_excl != bound_excl:
            raise CommitConflictError('提交的排除行集合（excluded_row_indices）与核对预览绑定不一致，禁止改参提交。请先保存核对并重新预览。')
        excluded_set = set(req_excl)
    else:
        excluded_set = set(bound_excl)
    rows = list(
        session.scalars(
            select(ImportSourceRow)
            .where(ImportSourceRow.parse_version_id == pv.id, ImportSourceRow.owner_id == owner)
            .order_by(ImportSourceRow.row_index.asc())
        )
    )
    included_rows: list[ImportSourceRow] = []
    excluded_rows: list[ImportSourceRow] = []
    for r in rows:
        if r.row_index in excluded_set or not r.included or r.role != 'trade':
            excluded_rows.append(r)
            continue
        if str(r.kind or '').strip().upper() != 'HOLDING_SNAPSHOT':
            raise ValueError(f'第 {r.row_index + 1} 行类型为 {r.kind or "空"}，manual_snapshot 模式仅允许持仓快照行（HOLDING_SNAPSHOT），交易行不能冒充快照。')
        r_cur = str(r.trade_currency or '').strip().upper()
        if not r_cur:
            raise ValueError(f'第 {r.row_index + 1} 行缺少币种，请补录或明确排除后再提交。')
        if r_cur != eff_cur:
            raise ValueError(f'检测到跨币种混提（第 {r.row_index + 1} 行币种为 {r_cur}，当前仅提交 {eff_cur}），请先勾选排除非目标币种行。')
        included_rows.append(r)

    if not included_rows:
        raise ValueError('没有勾选可提交的持仓快照行。')

    # Archive attachments BEFORE DB commit (failure rolls back newly created files only)
    archived_manifest_key, archived_manifest_meta, archived_attachments = archive_package_attachments_for_commit(
        session, src, private_dir, rollback_files
    )

    # Capture current latest snapshots for before_snapshot_id, expected_id drift guard & prior_source_choice traceability
    latest_by_key = latest_snapshots(session)
    expected_snap_map = pv_meta.get('review_expected_manual_snapshot_ids')
    manual_inputs: list[ManualInput] = []
    before_trace: list[tuple[ImportSourceRow, str | None, str | None]] = []
    for r in included_rows:
        raw_d = r.raw_data if isinstance(r.raw_data, dict) else {}
        val = r.gross_amount if r.gross_amount is not None else r.net_amount
        if val is None:
            raise ValueError(f'第 {r.row_index + 1} 行（{r.symbol}）缺少市值，不能作为持仓快照写入。')
        as_of_raw = str(raw_d.get('snapshot_as_of') or r.raw_occurred_at or '').strip()
        if not as_of_raw:
            raise ValueError(f'第 {r.row_index + 1} 行（{r.symbol}）缺少带时区时点（as_of），不能作为持仓快照写入。')
        try:
            as_of_dt = datetime.fromisoformat(as_of_raw.replace('Z', '+00:00'))
        except ValueError as exc:
            raise ValueError(f'第 {r.row_index + 1} 行时点格式无效：{as_of_raw}') from exc
        if as_of_dt.tzinfo is None:
            raise ValueError(f'第 {r.row_index + 1} 行时点缺少时区偏移，请补全带时区时间。')

        sym = str(r.symbol or '').strip().upper()
        prev_snap = latest_by_key.get((acc.id, sym))
        before_id = prev_snap.id if prev_snap is not None else None
        if isinstance(expected_snap_map, dict) and sym in expected_snap_map:
            if expected_snap_map[sym] != before_id:
                raise CommitConflictError(
                    f'标的 {sym} 在核对预览后已有新的手填快照变动（expected_id 不匹配），禁止覆盖，请刷新重新核对后再提交。'
                )
        prior_choice = prev_snap.source_choice if prev_snap is not None else None
        explicit_choice = raw_d.get('source_choice') or prior_choice
        cost_val = Decimal(str(raw_d['snapshot_cost'])) if raw_d.get('snapshot_cost') not in (None, '') else None

        manual_inputs.append(
            ManualInput(
                account_id=acc.id,
                currency=eff_cur,
                symbol=sym,
                value=Decimal(str(val)),
                as_of=as_of_dt,
                cost=cost_val,
                quantity=Decimal(str(r.quantity)) if r.quantity is not None else None,
                asset_type=str(raw_d.get('asset_type') or 'stock') if str(raw_d.get('asset_type') or 'stock') in {'stock', 'etf', 'fund', 'crypto', 'other'} else 'stock',
                market=str(raw_d.get('market') or ''),
                market_symbol=str(raw_d.get('market_symbol') or ''),
                note=f'导入快照({src.filename[:40]})',
                expected_id=UUID(before_id) if before_id else None,
                source_choice=explicit_choice if explicit_choice in {'manual', 'ledger'} else None,
                archived=False,
            )
        )
        before_trace.append((r, before_id, prior_choice))

    created_snap_ids = commit_manual_snapshots_in_tx(session, manual_inputs, _load_account_events)

    grp_id = uid()
    summary = {
        'request_fingerprint': req_fp,
        'snapshot_currency': eff_cur,
        'committed_snapshot_ids': created_snap_ids,
        'committed_count': len(created_snap_ids),
        'excluded_count': len(excluded_rows),
        'excluded_row_indices': sorted(r.row_index for r in excluded_rows),
        **(
            {
                'archived_manifest_sha256': archived_manifest_meta['sha256'],
                'archived_manifest_byte_size': archived_manifest_meta['byte_size'],
            }
            if archived_manifest_meta
            else {}
        ),
    }
    grp = ImportCommitGroup(
        id=grp_id,
        owner_id=owner,
        source_id=src.id,
        parse_version_id=pv.id,
        account_id=acc.id,
        batch_id=None,  # NEVER creates a cash/trade Batch!
        write_mode='manual_snapshot',
        status='committed',
        idempotency_key=idem,
        preview_digest=digest_clean,
        created_account=False,
        archived_manifest_key=archived_manifest_key,
        archived_attachments=archived_attachments,
        parent_commit_group_id=src.parent_commit_group_id,
        summary=summary,
    )
    session.add(grp)
    session.flush()

    for (r, before_id, prior_choice), new_snap_id in zip(before_trace, created_snap_ids):
        session.add(
            ImportCommitItem(
                id=uid(),
                owner_id=owner,
                commit_group_id=grp_id,
                source_row_id=r.id,
                external_ref='',
                target_kind='manual_snapshot',
                target_id=new_snap_id,
                before_snapshot_id=before_id,
                after_snapshot_id=new_snap_id,
                prior_source_choice=prior_choice,
                symbol=str(r.symbol or '').strip().upper(),
                status='active',
            )
        )

    src.status = 'committed'
    src.active_commit_group_id = grp_id
    session.add(Audit(owner_id=owner, action='ingestion_commit_snapshot', target=grp_id, details=summary))
    cleanup_expired_draft_attachments(session, src.id, private_dir=private_dir)
    return {
        'ok': True,
        'already_committed': False,
        'commit_group_id': grp_id,
        'batch_id': None,
        'account_id': acc.id,
        'write_mode': 'manual_snapshot',
        'snapshot_ids': created_snap_ids,
        'summary': summary,
    }


def retract_manual_snapshot_group(session, grp: ImportCommitGroup, src: ImportSource | None) -> dict[str, Any]:
    """Safely retract a `manual_snapshot` commit group with subsequent-edit guard & live ledger conflict recompute."""
    from .committer import CommitConflictError
    from ..analytics.backfill import acquire_owner_input_lock, try_record_recalc_invalidation
    from .. import v3_relational as _v3r

    owner = request_owner.get() or 'legacy'
    if grp.status == 'retracted':
        return {'ok': True, 'already_retracted': True, 'commit_group_id': grp.id, 'write_mode': 'manual_snapshot'}

    acquire_owner_input_lock(session, owner)
    acc = session.scalar(
        select(Account)
        .where(Account.id == grp.account_id, Account.owner_id == owner)
        .with_for_update()
    )
    if acc is None:
        raise CommitConflictError('原账户不存在，无法撤销持仓快照组。')

    items = list(
        session.scalars(
            select(ImportCommitItem).where(
                ImportCommitItem.commit_group_id == grp.id,
                ImportCommitItem.owner_id == owner,
                ImportCommitItem.target_kind == 'manual_snapshot',
            )
        )
    )
    latest_by_key = latest_snapshots(session)

    # 1. Verify NO subsequent manual modification happened after this commit group!
    for it in items:
        sym = str(it.symbol or '').strip().upper()
        cur_latest = latest_by_key.get((grp.account_id, sym))
        if cur_latest is None or cur_latest.id != it.after_snapshot_id:
            raise CommitConflictError(
                f'标的 {sym} 在本次导入后已有新的手填修改，拒绝覆盖后续记录，请人工核对后处理。'
            )

    # 2. Recompute live ledger holdings INSIDE the lock (covers trades imported or retracted since commit!)
    live_ledger_symbols = {
        str(p['symbol']).upper()
        for p in compute(_load_account_events(session, acc.id), {}, acc.currency)['positions']
    }

    restored_ids: list[str] = []
    earliest_as_of: datetime | None = None
    for it in items:
        sym = str(it.symbol or '').strip().upper()
        after_snap = session.get(ManualSnapshot, it.after_snapshot_id)
        before_snap = session.get(ManualSnapshot, it.before_snapshot_id) if it.before_snapshot_id else None
        in_live_ledger = sym in live_ledger_symbols

        if before_snap is not None and not before_snap.archived:
            if in_live_ledger:
                if it.prior_source_choice in {'manual', 'ledger'}:
                    restored_choice = it.prior_source_choice
                else:
                    raise CommitConflictError(
                        f'标的 {sym} 当前在账本中存在新增持仓冲突且原快照无来源选择，请先人工确认来源冲突后再撤销。'
                    )
            else:
                # Conflict disappeared (e.g. ledger trade was retracted) -> clear source_choice!
                restored_choice = None

            restored = ManualSnapshot(
                owner_id=owner,
                account_id=acc.id,
                symbol=sym,
                value=before_snap.value,
                profit=before_snap.profit,
                profit_kind=before_snap.profit_kind,
                cost=before_snap.cost,
                quantity=before_snap.quantity,
                asset_type=before_snap.asset_type,
                market=before_snap.market,
                market_symbol=before_snap.market_symbol,
                note=before_snap.note,
                as_of=before_snap.as_of,
                source_choice=restored_choice,
                archived=False,
            )
            session.add(restored)
            session.flush()
            _v3r.sync_position_baseline_v3(session, restored, currency=acc.currency)
            restored_ids.append(restored.id)
            ref_dt = min(before_snap.as_of, after_snap.as_of) if after_snap else before_snap.as_of
        else:
            # First snapshot created by this commit -> append archived tombstone
            tombstone = ManualSnapshot(
                owner_id=owner,
                account_id=acc.id,
                symbol=sym,
                value=Decimal('0'),
                profit=None,
                profit_kind='unspecified',
                cost=None,
                quantity=None,
                asset_type=after_snap.asset_type if after_snap else 'other',
                market=after_snap.market if after_snap else '',
                market_symbol=after_snap.market_symbol if after_snap else '',
                note='撤销导入持仓快照',
                as_of=after_snap.as_of if after_snap else now(),
                source_choice=None,
                archived=True,
            )
            session.add(tombstone)
            session.flush()
            _v3r.sync_position_baseline_v3(session, tombstone, currency=acc.currency)
            restored_ids.append(tombstone.id)
            ref_dt = tombstone.as_of

        if ref_dt is not None and (earliest_as_of is None or ref_dt < earliest_as_of):
            earliest_as_of = ref_dt
        it.status = 'reverted'

    grp.status = 'retracted'
    grp.retracted_at = now()
    if src is not None:
        src.status = 'retracted'
        src.active_commit_group_id = None
    if earliest_as_of is not None:
        try_record_recalc_invalidation(session, owner, acc.currency, earliest_as_of, 'ingestion_snapshot_retract')
    session.add(Audit(owner_id=owner, action='ingestion_retract_snapshot', target=grp.id, details={'restored_ids': restored_ids}))
    return {
        'ok': True,
        'already_retracted': False,
        'commit_group_id': grp.id,
        'write_mode': 'manual_snapshot',
        'restored_snapshot_ids': restored_ids,
    }
