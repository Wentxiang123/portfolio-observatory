"""M1a-R atomic commit coordinator & unified group retract.

Invariants:
- Draft cancellation creates ZERO financial `Account` / `Batch` / `Event` / `pos_actions`.
- New financial `Account` is created ONLY inside the commit transaction when explicitly confirmed.
- Commit NEVER overrides previewed `account_id`, `mode`, or `create_account` (HTTP 409).
- `idempotency_key` is strictly bound to `(source_id, version_no, preview_digest, mode, account_id, create_account)`.
- Inside the commit lock (`ledger_state` + `ImportSource` + target `Account`), live deduplication
  re-runs by `(owner_id, account_id, external_ref, kind)` across sequential & concurrent drafts.
- `position_action` reuses real `record_position_action` / `revert_position_action` (with dependency guard).
- `record_only` never mutates holdings, snapshots, or cash.
- Strict `ledger` requires verified opening + closing balance reconciliation (`balance_checks.reconciled == True`).
- Retracting a strict `ledger` commit archives `Event.source_id` (preserving `evidence.original_source_id`),
  so the same `external_ref` can be cleanly re-imported while retaining full audit history.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from contextlib import ExitStack
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .. import v3_relational as _v3r
from ..db import Account, Audit, Batch, Event, Setting, ledger_key, now, request_owner, uid
from ..domain import compute
from ..manual_holdings import latest_snapshots
from ..position_events import (
    PositionActionInput,
    load_position_actions,
    record_position_action,
    revert_position_action,
    save_position_actions,
)
from .dedup import check_cross_file_duplicate
from .models import ImportCommitGroup, ImportCommitItem, ImportParseVersion, ImportSource, ImportSourceRow
from .platforms import resolve_platform_hint
from .pipeline import _build_existing_lookup, _fmt_dec, _opening_conflict, get_source_detail
from .security import resolve_safe_storage_path
from .verifier import _currency_tolerance


class CommitConflictError(ValueError):
    """HTTP 409 conflict (stale/overridden binding, idempotency reuse, duplicate conflict, dependency guard)."""


def _ledger_version_lock(session) -> Setting:
    k = ledger_key()
    session.execute(
        pg_insert(Setting)
        .values(key=k, value={'n': 0})
        .on_conflict_do_nothing(index_elements=[Setting.key])
    )
    return session.scalar(select(Setting).where(Setting.key == k).with_for_update())


def _canonical_asset_key(symbol: str, currency: str, platform: str) -> tuple[str, str, str]:
    sym = symbol.strip().upper()
    cur = currency.strip().upper()
    plat = platform.strip().upper()
    if plat in {'OKX', 'BINANCE'} or cur in {'USDT', 'USDC'}:
        return 'crypto', 'CRYPTO', f'crypto:CRYPTO:{cur}:{sym}'
    if plat in {'ALIPAY', '天天基金'} or (cur == 'CNY' and sym.isdigit() and len(sym) == 6):
        return 'fund', 'FUND_CN', f'fund:FUND_CN:{cur}:{sym}'
    mkt = {'USD': 'US', 'HKD': 'HK', 'CNY': 'CN_SH', 'MYR': 'MY', 'JPY': 'JP', 'GBP': 'GB'}.get(cur, 'US')
    if mkt == 'US':
        sym = re.sub(r'[\s.]+', '-', sym)
    return 'stock', mkt, f'stock:{mkt}:{cur}:{sym}'


def _norm_new_account_spec(spec: dict[str, Any] | None) -> dict[str, Any] | None:
    if not spec:
        return None
    return {
        'name': str(spec.get('name') or '').strip()[:100],
        'platform': str(spec.get('platform') or '').strip()[:120],
        'currency': str(spec.get('currency') or '').strip().upper(),
        'confirm_create': bool(spec.get('confirm_create')),
    }


def _request_fingerprint(
    *,
    source_id: str,
    version_no: int,
    preview_digest: str,
    mode: str | None,
    account_id: str | None,
    create_account: dict[str, Any] | None,
    snapshot_currency: str | None = None,
    excluded_row_indices: list[int] | None = None,
) -> str:
    payload: dict[str, Any] = {
        'source_id': str(source_id),
        'version_no': int(version_no),
        'preview_digest': str(preview_digest or '').strip(),
        'mode': (mode.strip().lower() if mode is not None else None),
        'account_id': (account_id.strip() if account_id is not None else None),
        'create_account': _norm_new_account_spec(create_account),
    }
    if snapshot_currency is not None or excluded_row_indices is not None:
        payload['snapshot_currency'] = str(snapshot_currency or '').strip().upper() or None
        payload['excluded_row_indices'] = sorted(int(i) for i in (excluded_row_indices or []))
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def preview_source_draft(session, source_id: str) -> dict[str, Any]:
    detail = get_source_detail(session, source_id)
    return {
        'source_id': detail['id'],
        'version_no': detail['latest_version_no'],
        'verdict': detail['verdict'],
        'preview_digest': detail['preview_digest'],
        'coverage_counts': detail['coverage_counts'],
        'hard_blocks': detail['hard_blocks'],
        'warnings': detail['warnings'],
        'balance_checks': detail['balance_checks'],
        'impact_preview': detail['impact_preview'],
        'account_candidates': detail['account_candidates'],
        'selected_account_id': detail['selected_account_id'],
        'new_account_spec': detail['new_account_spec'],
        'selected_mode': detail['selected_mode'],
        'auto_commit_eligible': detail['auto_commit_eligible'],
    }


def cancel_source_draft(session, source_id: str, *, private_dir: Path | None = None) -> dict[str, Any]:
    """Cancel an uncommitted draft cleanly with ZERO financial writes or orphan accounts."""
    from .packages import cleanup_expired_draft_attachments

    owner = request_owner.get() or 'legacy'
    src = session.scalar(
        select(ImportSource)
        .where(ImportSource.id == source_id, ImportSource.owner_id == owner)
        .with_for_update()
    )
    if src is None:
        raise KeyError('未找到该导入草稿。')
    if src.status == 'committed':
        raise CommitConflictError('已提交的来源不能取消，请使用撤销提交组。')
    if src.status == 'extracting':
        raise CommitConflictError('当前包正在识别中，请先取消识别后再取消草稿。')
    src.status = 'cancelled'
    session.add(Audit(owner_id=owner, action='ingestion_cancel', target=src.id, details={'filename': src.filename}))
    if private_dir is not None and src.source_kind == 'package':
        cleanup_expired_draft_attachments(session, src.id, private_dir=private_dir)
    return {'ok': True, 'source_id': src.id, 'status': src.status}


def _store_voucher(src: ImportSource, private_dir: Path, rollback_files: ExitStack) -> None:
    """Copy only the verified bytes. A retry may already have a valid voucher."""
    source = resolve_safe_storage_path(private_dir / 'ingestion', src.storage_key)
    if not source or not source.is_file() or source.stat().st_size != src.byte_size:
        raise CommitConflictError('导入原件缺失或大小已变化，无法提交。')
    data = source.read_bytes()
    if hashlib.sha256(data).hexdigest() != src.sha256:
        raise CommitConflictError('导入原件内容已变化，无法提交。')
    uploads = private_dir / 'uploads'
    uploads.mkdir(parents=True, exist_ok=True)
    dest = resolve_safe_storage_path(uploads, src.storage_key)
    if not dest:
        raise CommitConflictError('备份凭证路径无效。')
    try:
        handle = dest.open('xb')
    except FileExistsError:
        if not dest.is_file() or dest.read_bytes() != data:
            raise CommitConflictError('同名凭证内容不一致，无法提交。')
        return
    with handle:
        rollback_files.callback(dest.unlink, missing_ok=True)
        handle.write(data)


def commit_source_draft(
    session,
    source_id: str,
    *,
    version_no: int,
    preview_digest: str,
    idempotency_key: str,
    mode: str | None = None,
    account_id: str | None = None,
    create_account: dict[str, Any] | None = None,
    snapshot_currency: str | None = None,
    excluded_row_indices: list[int] | None = None,
    private_dir: Path,
    rollback_files: ExitStack,
) -> dict[str, Any]:
    """Atomically commit a reviewed `ImportSource` parse version into legacy + v3 structures."""
    owner = request_owner.get() or 'legacy'
    idem = str(idempotency_key or '').strip()[:120]
    if not idem:
        raise ValueError('缺少提交幂等键 idempotency_key。')

    digest_clean = str(preview_digest or '').strip()

    # 1. Serialize owner mutations FIRST (prevents concurrent race across two drafts!).
    ledger_state = _ledger_version_lock(session)

    # 2. Idempotency check bound strictly to the request (source + version + digest + mode + account).
    existing_grp = session.scalar(
        select(ImportCommitGroup)
        .where(ImportCommitGroup.owner_id == owner, ImportCommitGroup.idempotency_key == idem)
    )
    if existing_grp is not None:
        stored_summ = existing_grp.summary or {}
        stored_fp = stored_summ.get('request_fingerprint')
        req_fp_exact = _request_fingerprint(
            source_id=source_id,
            version_no=version_no,
            preview_digest=digest_clean,
            mode=mode,
            account_id=account_id,
            create_account=create_account,
            snapshot_currency=snapshot_currency,
            excluded_row_indices=excluded_row_indices,
        )
        same_source = existing_grp.source_id == source_id
        same_digest = existing_grp.preview_digest == digest_clean
        same_mode = mode is None or mode.strip().lower() == existing_grp.write_mode
        same_acct = account_id is None or account_id.strip() == existing_grp.account_id
        same_create = create_account is None or stored_summ.get('new_account_spec') == _norm_new_account_spec(create_account)
        same_fp = (stored_fp is None) or (stored_fp == req_fp_exact)
        if not (same_source and same_digest and same_mode and same_acct and same_create and same_fp):
            raise CommitConflictError('该幂等键已绑定到其他草稿或不同的提交参数，禁止跨草稿或改参复用。')
        return {
            'ok': True,
            'already_committed': True,
            'commit_group_id': existing_grp.id,
            'batch_id': existing_grp.batch_id,
            'account_id': existing_grp.account_id,
            'write_mode': existing_grp.write_mode,
            'summary': stored_summ,
        }

    src = session.scalar(
        select(ImportSource)
        .where(ImportSource.id == source_id, ImportSource.owner_id == owner)
        .with_for_update()
    )
    if src is None:
        raise KeyError('未找到该导入草稿。')
    if src.status == 'committed':
        raise CommitConflictError('该来源已通过其他请求提交，请勿重复操作。')
    if src.status == 'extracting':
        raise CommitConflictError('当前包正在识别中，禁止提交。')
    if src.status == 'cancelled':
        raise CommitConflictError('已取消的草稿不可提交。')

    if int(version_no) != int(src.latest_version_no):
        raise CommitConflictError(f'预览版本已过期（提交版本 {version_no} != 最新版本 {src.latest_version_no}），请重新预览确认。')

    pv = session.scalar(
        select(ImportParseVersion)
        .where(ImportParseVersion.source_id == src.id, ImportParseVersion.version_no == int(version_no))
    )
    if pv is None:
        raise ValueError('未找到对应解析版本。')

    if not digest_clean or digest_clean != pv.preview_digest:
        raise CommitConflictError('预览摘要（preview_digest）已过期或不匹配，请重新预览核对后再提交。')

    # Check package manifest version, extract_generation & latest extraction job status
    pv_meta = pv.metadata_summary if isinstance(pv.metadata_summary, dict) else {}
    if src.source_kind == 'package':
        from .models import ImportExtractionJob

        if src.status == 'failed':
            raise CommitConflictError('导入包最近一次识别失败，旧解析版本已失效，禁止提交，请重新识别。')
        if (
            pv_meta.get('manifest_version') is None
            or int(pv_meta['manifest_version']) != int(src.package_manifest_version or 0)
            or pv_meta.get('extract_generation') is None
            or int(pv_meta['extract_generation']) != int(src.extract_generation or 0)
            or (src.package_fingerprint and pv_meta.get('manifest_fingerprint') != src.package_fingerprint)
        ):
            raise CommitConflictError('导入包附件或识别代次已变化（可能已改包或重识别失败/取消），旧预览已失效，请重新识别并预览后再提交。')
        latest_job = session.scalar(
            select(ImportExtractionJob)
            .where(
                ImportExtractionJob.owner_id == owner,
                ImportExtractionJob.source_id == src.id,
                ImportExtractionJob.generation == int(src.extract_generation or 0),
            )
            .limit(1)
        )
        if latest_job is not None and latest_job.status in {'failed', 'cancelled'}:
            raise CommitConflictError('最近一次识别已失败或取消，禁止提交旧版本，请重新完成识别。')

    # 3. Forbid commit-time override of previewed mode, account_id, or create_account!
    eff_mode = (src.selected_mode or 'record_only').strip().lower()
    if mode is not None and mode.strip().lower() != eff_mode:
        raise CommitConflictError('提交模式与当前预览模式不一致，请先保存核对并重新预览。')
    if eff_mode not in {'record_only', 'position_action', 'ledger', 'manual_snapshot'}:
        raise ValueError('写入模式仅支持 record_only、position_action、ledger 或 manual_snapshot。')

    if account_id is not None and account_id.strip() != (src.selected_account_id or ''):
        raise CommitConflictError('提交账户与当前预览绑定的账户不一致，禁止提交时覆盖账户。请先在核对台重新保存并预览。')

    preview_new_spec = _norm_new_account_spec(src.new_account_spec)
    if create_account is not None:
        req_new_spec = _norm_new_account_spec(create_account)
        if src.selected_account_id or req_new_spec != preview_new_spec:
            raise CommitConflictError('提交的新建账户参数与预览不一致，禁止提交时覆盖。请先在核对台重新保存并预览。')

    # Hard blocks CANNOT be overridden!
    if pv.hard_blocks:
        msgs = '；'.join(str(b.get('message') or b.get('code')) for b in pv.hard_blocks[:3])
        raise ValueError(f'存在硬阻断错误，禁止提交：{msgs}')

    # Branch BEFORE generic Batch creation for `manual_snapshot`!
    if eff_mode == 'manual_snapshot':
        from .snapshot_commit import commit_manual_snapshot_source

        req_fp_snap = _request_fingerprint(
            source_id=source_id,
            version_no=version_no,
            preview_digest=digest_clean,
            mode=mode,
            account_id=account_id,
            create_account=create_account,
            snapshot_currency=snapshot_currency,
            excluded_row_indices=excluded_row_indices,
        )
        return commit_manual_snapshot_source(
            session,
            src,
            pv,
            account_id=account_id or src.selected_account_id,
            idem=idem,
            digest_clean=digest_clean,
            req_fp=req_fp_snap,
            snapshot_currency=snapshot_currency,
            excluded_row_indices=excluded_row_indices,
            private_dir=private_dir,
            rollback_files=rollback_files,
        )

    # Strict ledger requires verified opening + closing balance reconciliation!
    if eff_mode == 'ledger':
        bc = pv.balance_checks if isinstance(pv.balance_checks, dict) else {}
        if bc.get('status') != 'reconciled' or bc.get('reconciled') is not True:
            reason = str(bc.get('reason') or '期初/期末余额未完整核平')
            raise ValueError(f'严格账本阻断：{reason}。无法验证余额平账时禁止入账。')

    # Resolve/bind explicit account from PREVIEW state only (create new ONLY if explicitly confirmed in preview!)
    created_account = False
    target_acct: Account | None = None
    if src.selected_account_id:
        target_acct = session.scalar(
            select(Account)
            .where(Account.id == src.selected_account_id, Account.owner_id == owner)
            .with_for_update()
        )
        if target_acct is None:
            raise ValueError('绑定账户不存在或不属于当前用户。')
    elif preview_new_spec and preview_new_spec.get('confirm_create'):
        cur = preview_new_spec['currency']
        if not re.fullmatch(r'[A-Z]{2,10}', cur):
            raise ValueError('新建账户币种无效。')
        plat_raw = preview_new_spec['platform'] or src.platform_display or 'Custom'
        plat_info = resolve_platform_hint(plat_raw)
        legacy_plat = plat_info['legacy_platform'] or plat_raw
        if len(legacy_plat) > 30:
            raise ValueError(f'旧账户平台标识超过 30 字符（{len(legacy_plat)}），禁止静默截断，请指定简短内部标识。')
        target_acct = Account(
            owner_id=owner,
            name=preview_new_spec['name'] or f'{plat_raw} · {cur}',
            platform=legacy_plat,
            currency=cur,
        )
        session.add(target_acct)
        session.flush()
        src.selected_account_id = target_acct.id
        created_account = True
    else:
        raise ValueError('尚未明确绑定入账账户，或未勾选确认新建账户。')

    all_pv_rows = list(
        session.scalars(
            select(ImportSourceRow)
            .where(ImportSourceRow.parse_version_id == pv.id)
            .order_by(ImportSourceRow.row_index)
        )
    )
    if eff_mode == 'ledger':
        for ar in all_pv_rows:
            rd = ar.raw_data if isinstance(ar.raw_data, dict) else {}
            if rd.get('_economic_event') is True and (ar.role != 'trade' or not ar.included) and ar.duplicate_status != 'exact':
                raise ValueError(
                    f'严格账本阻断：第 {ar.row_index} 行账单经济事件（{ar.section_name or ar.kind}）未纳入提交，禁止按不完整严格账本入账。'
                )

    rows = [ar for ar in all_pv_rows if ar.role == 'trade' and bool(ar.included)]
    allow_zero_trade_pre = bool(
        eff_mode == 'ledger'
        and isinstance(pv.balance_checks, dict)
        and pv.balance_checks.get('zero_trade_verified') is True
    )
    if not rows and not allow_zero_trade_pre:
        raise ValueError('没有纳入提交的有效交易行。')

    # Re-verify every row inside the locked transaction!
    for r in rows:
        if r.dst_issue:
            raise ValueError(f'第 {r.row_index} 行存在夏令时异常，禁止提交。')
        date_cf_ok = (
            r.time_precision == 'date'
            and r.kind in {'DEPOSIT', 'WITHDRAWAL', 'DIVIDEND', 'FEE'}
            and bool((r.field_sources or {}).get('date_only_cashflow_confirmed'))
            and r.occurred_at_utc is not None
            and bool(src.timezone_confirmed)
        )
        if (r.time_precision == 'date' and not date_cf_ok) or r.occurred_at_utc is None:
            raise ValueError(f'第 {r.row_index} 行缺少可靠的绝对时刻（纯日期不编造 15:00），禁止提交。')
        if not r.has_explicit_tz and not bool((r.field_sources or {}).get('manual_explicit_tz')) and not src.timezone_confirmed:
            raise ValueError(f'第 {r.row_index} 行时间无显式时区偏移，尚未人工勾选确认原时区，禁止提交。')
        if eff_mode in {'ledger', 'position_action'} and r.trade_currency.upper() != target_acct.currency.upper():
            raise ValueError(f'第 {r.row_index} 行币种 {r.trade_currency} 与绑定账户币种 {target_acct.currency} 不一致。')
        if eff_mode in {'ledger', 'position_action'} and (r.fee_missing or r.fee is None):
            raise ValueError(f'第 {r.row_index} 行费用缺失，{eff_mode} 模式禁止将缺失费用当作 0 入账。')
        if eff_mode == 'position_action' and Decimal(str(r.fee)) != 0 and r.fee_currency and r.fee_currency.upper() != r.trade_currency.upper():
            raise ValueError(f'第 {r.row_index} 行手续费币种 {r.fee_currency} 与成交币种 {r.trade_currency} 不一致，禁止异币直接入账。')

    # 4. In-lock live deduplication by (owner_id, account_id, external_ref, kind)!
    live_by_ref, live_suspected = _build_existing_lookup(
        session,
        owner,
        target_acct.id,
        ignore_record_only=(eff_mode == 'ledger'),
    )
    seen_in_commit: set[tuple[str, str]] = set()
    rows_to_write: list[ImportSourceRow] = []
    skipped_exact_count = 0

    ordered_rows = sorted(rows, key=lambda r: (r.occurred_at_utc.astimezone(timezone.utc), r.row_index))
    for r in ordered_rows:
        ext_ref = str(r.external_ref or '').strip()
        if ext_ref:
            key = (ext_ref, str(r.kind).upper())
            if key in seen_in_commit:
                raise CommitConflictError(f'批次内外部编号重复：{ext_ref}（{r.kind}）。')
            seen_in_commit.add(key)

        dup_st, dup_reason = check_cross_file_duplicate(
            {
                'external_ref': ext_ref,
                'kind': r.kind,
                'symbol': r.symbol,
                'trade_currency': r.trade_currency,
                'quantity': r.quantity,
                'price': r.price,
                'fee': r.fee,
                'occurred_at_utc': r.occurred_at_utc,
                'raw_occurred_at': r.raw_occurred_at,
            },
            existing_by_ref=live_by_ref,
            existing_suspected_index=live_suspected,
        )
        if dup_st == 'conflict':
            raise CommitConflictError(f'提交前复核发现重复冲突（第 {r.row_index} 行）：{dup_reason}')
        if dup_st == 'exact':
            skipped_exact_count += 1
            continue
        rows_to_write.append(r)

    zero_trade_verified = bool(
        eff_mode == 'ledger'
        and isinstance(pv.balance_checks, dict)
        and pv.balance_checks.get('zero_trade_verified') is True
        and skipped_exact_count == 0
    )
    if not rows_to_write and not zero_trade_verified:
        raise CommitConflictError('所有交易行均已存在于目标账户（重复提交已拦截，未创建空批次）。')

    req_fp = _request_fingerprint(
        source_id=source_id,
        version_no=version_no,
        preview_digest=digest_clean,
        mode=mode,
        account_id=account_id,
        create_account=create_account,
    )

    # Create compatible legacy Batch linked to the bound Account (NEVER created during draft/cancel!)
    legacy_batch = Batch(
        owner_id=owner,
        account_id=target_acct.id,
        filename=src.filename,
        sha256=src.sha256,
        storage_key=src.storage_key,
        status='committed',
        version=2,
        payload={
            'commit_mode': eff_mode,
            'ingestion_source_id': src.id,
            'ingestion_parse_version': pv.version_no,
            'platform_display': src.platform_display,
            'rows': [
                {
                    'source_id': r.external_ref or f'ing_{src.id[:8]}_{r.row_index}',
                    'occurred_at': r.occurred_at_utc.astimezone(timezone.utc).isoformat(),
                    'kind': r.kind,
                    'symbol': r.symbol,
                    'currency': r.trade_currency,
                    'quantity': _fmt_dec(r.quantity) or '0',
                    'price': _fmt_dec(r.price) or '0',
                    'fee': _fmt_dec(r.fee) or '',
                    'fee_currency': r.fee_currency or r.trade_currency,
                    'fee_missing': bool(r.fee_missing),
                    'raw_occurred_at': r.raw_occurred_at,
                    'has_explicit_tz': bool(r.has_explicit_tz),
                    'related_symbol': str((r.raw_data or {}).get('related_symbol') or '').strip().upper()[:40],
                    'sub_kind': str((r.raw_data or {}).get('sub_kind') or '').strip().lower()[:32],
                    'description': str((r.raw_data or {}).get('description') or '').strip()[:240],
                }
                for r in rows_to_write
            ],
            'notes': list(pv.notes or []),
        },
    )
    session.add(legacy_batch)
    session.flush()

    grp = ImportCommitGroup(
        owner_id=owner,
        source_id=src.id,
        parse_version_id=pv.id,
        account_id=target_acct.id,
        batch_id=legacy_batch.id,
        write_mode=eff_mode,
        status='committed',
        idempotency_key=idem,
        preview_digest=pv.preview_digest,
        created_account=created_account,
    )
    session.add(grp)
    session.flush()

    committed_count = 0
    commit_items: list[ImportCommitItem] = []

    if eff_mode == 'record_only':
        actions = load_position_actions(session, owner)
        for r in rows_to_write:
            atype, eff_mkt, akey = _canonical_asset_key(r.symbol, r.trade_currency, target_acct.platform)
            qty_d = Decimal(str(r.quantity or 0))
            px_d = Decimal(str(r.price or 0))
            fee_str = _fmt_dec(r.fee) if (r.fee is not None and not r.fee_missing) else None
            act_id = uid()
            rd = r.raw_data if isinstance(r.raw_data, dict) else {}
            row_intent = str(rd.get('intent_tag') or '').strip()[:32]
            actions.append({
                'id': act_id,
                'action_type': 'buy_external' if r.kind == 'BUY' else 'sell_withdraw',
                'record_only': True,
                'source': 'ingestion_record_only',
                'source_batch_id': legacy_batch.id,
                'import_batch_id': legacy_batch.id,
                'commit_group_id': grp.id,
                'ingestion_source_id': src.id,
                'source_filename': src.filename,
                'external_ref': r.external_ref or '',
                'platform': target_acct.platform,
                'platform_display': src.platform_display,
                'account_id': target_acct.id,
                'symbol': r.symbol,
                'currency': r.trade_currency,
                'market': eff_mkt,
                'asset_type': atype,
                'asset_key': akey,
                'quantity': _fmt_dec(qty_d) or '0',
                'price': _fmt_dec(px_d) or '0',
                'amount': _fmt_dec(qty_d * px_d) or '0',
                'fee': fee_str,
                'fee_missing': bool(r.fee_missing),
                'fee_currency': r.fee_currency or r.trade_currency,
                'occurred_at': r.occurred_at_utc.astimezone(timezone.utc).isoformat(),
                'raw_occurred_at': r.raw_occurred_at,
                'has_explicit_tz': bool(r.has_explicit_tz),
                'settlement_status': 'settled',
                'intent_tag': row_intent,
                'reverted': False,
                'note': f'来自来源 {src.filename}（仅记录交易明细）',
                'created_at': now().isoformat(),
            })
            commit_items.append(ImportCommitItem(
                owner_id=owner,
                commit_group_id=grp.id,
                source_row_id=r.id,
                external_ref=r.external_ref or '',
                target_kind='record_only',
                target_id=act_id,
                status='active',
            ))
            committed_count += 1
        if committed_count > 0:
            save_position_actions(session, owner, actions)

    elif eff_mode == 'position_action':
        # Reuse the REAL position_events service (mutates ManualSnapshot qty/cost/value + fee + v3 baseline!)
        for r in rows_to_write:
            atype, eff_mkt, akey = _canonical_asset_key(r.symbol, r.trade_currency, target_acct.platform)
            qty_d = Decimal(str(r.quantity or 0))
            px_d = Decimal(str(r.price or 0))
            fee_d = Decimal(str(r.fee))
            rd = r.raw_data if isinstance(r.raw_data, dict) else {}
            row_intent = str(rd.get('intent_tag') or '').strip()[:32]
            action_input = PositionActionInput(
                account_id=target_acct.id,
                asset_key=akey,
                currency=r.trade_currency,
                symbol=r.symbol,
                asset_type=atype,
                market=eff_mkt,
                market_symbol=r.symbol,
                action_type='buy_external' if r.kind == 'BUY' else 'sell_withdraw',
                occurred_at=r.occurred_at_utc.astimezone(timezone.utc),
                quantity=qty_d,
                price=px_d,
                amount=None,
                fee=fee_d,
                intent_tag=row_intent,
                note=f'来自来源 {src.filename}（持仓操作）'[:300],
            )
            doc = record_position_action(
                session,
                owner,
                action_input,
                extra_meta={
                    'source': 'ingestion_position_action',
                    'source_batch_id': legacy_batch.id,
                    'import_batch_id': legacy_batch.id,
                    'commit_group_id': grp.id,
                    'ingestion_source_id': src.id,
                    'source_filename': src.filename,
                    'external_ref': r.external_ref or '',
                    'platform': target_acct.platform,
                    'platform_display': src.platform_display,
                    'raw_occurred_at': r.raw_occurred_at,
                    'has_explicit_tz': bool(r.has_explicit_tz),
                    'fee_missing': False,
                    'fee_currency': r.fee_currency or r.trade_currency,
                    'record_only': False,
                },
            )
            commit_items.append(ImportCommitItem(
                owner_id=owner,
                commit_group_id=grp.id,
                source_row_id=r.id,
                external_ref=r.external_ref or '',
                target_kind='pos_action',
                target_id=doc['id'],
                status='active',
            ))
            committed_count += 1
        if committed_count > 0:
            ledger_state.value = {'n': int(ledger_state.value.get('n') or 0) + 1}
            earliest_occ = min((r.occurred_at_utc for r in rows_to_write if r.occurred_at_utc is not None), default=None)
            if earliest_occ is not None:
                from ..analytics.backfill import try_record_recalc_invalidation

                try_record_recalc_invalidation(
                    session,
                    owner,
                    target_acct.currency,
                    earliest_occ,
                    'ingestion_commit_position_action',
                )

    else:
        # Strict ledger mode: use the statement's actual timezone `[start, end)` bounds
        # so back-filling / partial-overlap same-month re-uploads see opening baseline cleanly
        # AND `post_state` reconciles `opening_baseline + in_period_existing + new_rows`!
        from .broker_statement import statement_period_utc_bounds

        pv_meta = pv.metadata_summary or {}
        sp_meta = pv_meta.get('statement_period_parsed') if isinstance(pv_meta.get('statement_period_parsed'), dict) else {}
        eff_period_tz = (
            (src.timezone_spec if src.timezone_mode == 'manual_override' else None)
            or pv_meta.get('timezone_hint_iana')
            or sp_meta.get('timezone')
        )
        period_start_utc, period_end_utc = statement_period_utc_bounds(sp_meta, tz_spec=eff_period_tz)

        all_existing_ev_rows = list(
            session.scalars(select(Event).where(Event.owner_id == owner, Event.account_id == target_acct.id, Event.active == 1))
        )
        opening_baseline_rows = []
        in_period_rows = []
        for e in all_existing_ev_rows:
            ev_utc = e.occurred_at.astimezone(timezone.utc)
            if period_start_utc is None:
                opening_baseline_rows.append(e)
            elif ev_utc < period_start_utc:
                opening_baseline_rows.append(e)
            elif period_end_utc is not None and period_start_utc <= ev_utc < period_end_utc:
                if e.kind == 'OPENING':
                    opening_baseline_rows.append(e)
                else:
                    in_period_rows.append(e)

        def _ev_to_dict(e: Event) -> dict[str, Any]:
            return {
                'source_id': e.source_id,
                'occurred_at': e.occurred_at.astimezone(timezone.utc).isoformat(),
                'kind': e.kind,
                'symbol': e.symbol,
                'currency': e.currency,
                'quantity': str(e.quantity),
                'price': str(e.price),
                'fee': str(e.fee),
                'fee_currency': e.fee_currency,
            }

        existing_evs = [_ev_to_dict(e) for e in opening_baseline_rows]
        in_period_evs = [_ev_to_dict(e) for e in in_period_rows]
        acct_cur_u = target_acct.currency.upper()
        cur_tol = _currency_tolerance(acct_cur_u)
        prev_cash = Decimal(str(compute(existing_evs, {}, target_acct.currency)['cash'])) if existing_evs else Decimal(0)
        op_map = pv_meta.get('opening_balances') or {}
        cl_map = pv_meta.get('closing_balances') or {}
        if acct_cur_u not in op_map or acct_cur_u not in cl_map:
            raise ValueError(f'严格账本阻断：缺少账户币种 {acct_cur_u} 的完整期初与期末余额证据。')
        op_v = Decimal(str(op_map[acct_cur_u]))
        cl_v = Decimal(str(cl_map[acct_cur_u]))
        batch_opening_cash = sum(
            (
                Decimal(str(r.quantity or 0))
                for r in rows_to_write
                if r.kind == 'OPENING' and (not r.symbol or r.symbol.strip().upper() == acct_cur_u)
            ),
            Decimal(0),
        )
        if sum(1 for r in rows_to_write if r.kind == 'OPENING' and (not r.symbol or r.symbol.strip().upper() == acct_cur_u)) > 1:
            raise ValueError('同一批次只能有一条期初现金基线。')
        if batch_opening_cash > 0 and _opening_conflict(session, owner, target_acct.id):
            raise ValueError('目标账户存在手填持仓、持仓操作或在途定投，请重新核对。')
        any_existing_ev_id = session.scalar(
            select(Event.id)
            .where(Event.owner_id == owner, Event.account_id == target_acct.id, Event.active == 1)
            .limit(1)
        )
        if batch_opening_cash > 0 and (existing_evs or any_existing_ev_id is not None):
            raise ValueError('严格账本阻断：目标账户已有历史或更晚账期账本流水，禁止重复写入第二个期初现金（OPENING）基线以防双倍期初。')
        eff_prev_cash = prev_cash + batch_opening_cash
        if abs(op_v - eff_prev_cash) > cur_tol:
            raise ValueError(f'严格账本阻断：期初余额 {op_v} 与账户当前账本现金 {eff_prev_cash} {acct_cur_u} 不衔接。')
        new_event_dicts: list[dict[str, Any]] = []
        new_rows_obj: list[ImportSourceRow] = []
        for r in rows_to_write:
            sid = r.external_ref or f'ing_{src.id[:8]}_{r.row_index}'
            eff_qty = r.quantity if r.quantity is not None else Decimal(0)
            eff_px = r.price if r.price is not None else Decimal(1)
            is_cash_event = r.kind in {'DEPOSIT', 'WITHDRAWAL', 'DIVIDEND', 'FEE'} or (r.kind == 'OPENING' and (not r.symbol or r.symbol == acct_cur_u))
            if is_cash_event:
                if r.price is not None and r.price != Decimal(1):
                    raise ValueError(f'第 {r.row_index} 行（{r.kind}）单价须为 1 或留空（domain.compute 按 quantity 记账）。')
                if r.quantity is not None and r.gross_amount is not None and abs(abs(eff_qty) - abs(r.gross_amount)) > cur_tol:
                    raise ValueError(f'第 {r.row_index} 行（{r.kind}）数量与原文金额不一致，禁止入账。')
            new_event_dicts.append({
                'source_id': sid,
                'occurred_at': r.occurred_at_utc.astimezone(timezone.utc).isoformat(),
                'kind': r.kind,
                'symbol': r.symbol,
                'currency': r.trade_currency,
                'quantity': str(eff_qty),
                'price': str(eff_px),
                'fee': str(r.fee),
                'fee_currency': r.fee_currency or r.trade_currency,
            })
            new_rows_obj.append(r)

        post_all_evs = existing_evs + in_period_evs + new_event_dicts
        post_state = compute(post_all_evs, {}, target_acct.currency) if post_all_evs else {'cash': Decimal(0), 'positions': []}
        post_cash = Decimal(str(post_state['cash']))
        if abs(post_cash - cl_v) > cur_tol:
            raise ValueError(
                f'严格账本阻断：compute 计算后的实际现金 {post_cash} 与期末余额 {cl_v} {acct_cur_u} 不一致（容差 {cur_tol}）。'
            )
        cl_pos_map = (pv_meta.get('closing_positions') or {}).get(acct_cur_u) if isinstance(pv_meta.get('closing_positions'), dict) else None
        if isinstance(cl_pos_map, dict):
            qty_tol = Decimal('0.000001')
            post_holdings: dict[str, Decimal] = {}
            for _p in (post_state.get('positions') or []):
                if isinstance(_p, dict) and _p.get('symbol'):
                    post_holdings[str(_p['symbol']).strip().upper()] = Decimal(str(_p.get('quantity') or 0))
            all_h_syms = set(cl_pos_map.keys()) | set(post_holdings.keys())
            for h_sym in sorted(all_h_syms):
                exp_q = Decimal(str(cl_pos_map.get(h_sym, '0')))
                act_q = post_holdings.get(h_sym, Decimal(0))
                if abs(act_q - exp_q) > qty_tol:
                    raise ValueError(
                        f'严格账本阻断：标的 {h_sym} 实际期末持仓 {act_q} 与账单期末持仓 {exp_q} 不一致（即使现金已平也禁止入账）。'
                    )

        for r, ev_d in zip(new_rows_obj, new_event_dicts):
            rd = r.raw_data if isinstance(r.raw_data, dict) else {}
            ev_evidence: dict[str, Any] = {
                'ingestion_source_id': src.id,
                'parse_version': pv.version_no,
                'source_row_id': r.id,
                'original_source_id': ev_d['source_id'],
                'raw_occurred_at': r.raw_occurred_at,
                'has_explicit_tz': bool(r.has_explicit_tz),
                'locator': r.locator or {},
            }
            rel_sym = str(rd.get('related_symbol') or '').strip().upper()[:40]
            sub_kind = str(rd.get('sub_kind') or '').strip().lower()[:32]
            desc_txt = str(rd.get('description') or '').strip()[:240]
            intent_tag = str(rd.get('intent_tag') or '').strip()[:32]
            if rel_sym:
                ev_evidence['related_symbol'] = rel_sym
            if sub_kind:
                ev_evidence['sub_kind'] = sub_kind
            if desc_txt:
                ev_evidence['description'] = desc_txt
            if intent_tag:
                ev_evidence['intent_tag'] = intent_tag
            ev_row = Event(
                owner_id=owner,
                account_id=target_acct.id,
                batch_id=legacy_batch.id,
                source_id=ev_d['source_id'],
                occurred_at=datetime.fromisoformat(ev_d['occurred_at']),
                kind=ev_d['kind'],
                symbol=ev_d['symbol'],
                currency=ev_d['currency'],
                quantity=Decimal(ev_d['quantity']),
                price=Decimal(ev_d['price']),
                fee=Decimal(ev_d['fee']),
                fee_currency=ev_d['fee_currency'],
                active=1,
                evidence=ev_evidence,
            )
            session.add(ev_row)
            session.flush()
            _v3r.sync_ledger_event_v3(session, ev_row)
            commit_items.append(ImportCommitItem(
                owner_id=owner,
                commit_group_id=grp.id,
                source_row_id=r.id,
                external_ref=ev_d['source_id'],
                target_kind='event',
                target_id=ev_row.id,
                status='active',
            ))
            committed_count += 1

        # Step 09.2: Strict 1-to-1 exact promotion of matching active `record_only` actions to ledger!
        # Requires exact UTC timestamp (to second), account, symbol, currency, kind, qty, price, fee,
        # and consistent external_ref; ambiguous multi-matches are NEVER auto-superseded!
        promoted_ro_ids: list[str] = []
        if new_rows_obj:
            actions_all = load_position_actions(session, owner)
            actions_dirty = False
            used_act_ids: set[str] = set()
            for r, ev_d in zip(new_rows_obj, new_event_dicts):
                if r.kind not in {'BUY', 'SELL'}:
                    continue
                r_ref = (r.external_ref or '').strip()
                r_sym = str(r.symbol or '').strip().upper()
                r_cur = str(r.trade_currency or '').strip().upper()
                r_qty = Decimal(str(ev_d['quantity']))
                r_px = Decimal(str(ev_d['price']))
                r_fee = Decimal(str(ev_d['fee']))
                r_dt = datetime.fromisoformat(ev_d['occurred_at']).astimezone(timezone.utc).replace(microsecond=0)

                exact_cands: list[dict[str, Any]] = []
                for act in actions_all:
                    aid_str = str(act.get('id') or '')
                    if not aid_str or aid_str in used_act_ids:
                        continue
                    if not act.get('record_only') or act.get('reverted') or act.get('user_reverted_at'):
                        continue
                    if str(act.get('account_id') or '') != target_acct.id:
                        continue
                    a_kind = 'BUY' if str(act.get('action_type') or '').lower().startswith('buy') else 'SELL'
                    if a_kind != r.kind:
                        continue
                    if str(act.get('symbol') or '').strip().upper() != r_sym:
                        continue
                    if str(act.get('currency') or '').strip().upper() != r_cur:
                        continue
                    if abs(Decimal(str(act.get('quantity') or 0)) - r_qty) > Decimal('0.000001'):
                        continue
                    if abs(Decimal(str(act.get('price') or 0)) - r_px) > Decimal('0.0001'):
                        continue
                    if not act.get('fee_missing') and act.get('fee') not in (None, ''):
                        if abs(Decimal(str(act.get('fee'))) - r_fee) > Decimal('0.01'):
                            continue
                    a_ref = str(act.get('external_ref') or '').strip()
                    if r_ref and a_ref and r_ref != a_ref:
                        continue
                    try:
                        a_dt = datetime.fromisoformat(str(act.get('occurred_at') or '').replace('Z', '+00:00')).astimezone(timezone.utc).replace(microsecond=0)
                    except ValueError:
                        continue
                    if a_dt != r_dt:
                        continue
                    exact_cands.append(act)

                if len(exact_cands) == 1:
                    chosen = exact_cands[0]
                    cid_str = str(chosen['id'])
                    used_act_ids.add(cid_str)
                    chosen['reverted'] = True
                    chosen['superseded_by_commit_group_id'] = grp.id
                    chosen['superseded_by_ledger_batch_id'] = legacy_batch.id
                    promoted_ro_ids.append(cid_str)
                    actions_dirty = True
            if actions_dirty:
                save_position_actions(session, owner, actions_all)

        if committed_count > 0:
            ledger_state.value = {'n': int(ledger_state.value.get('n') or 0) + 1}
            earliest_occ = min((r.occurred_at_utc for r in new_rows_obj if r.occurred_at_utc is not None), default=None)
            if earliest_occ is not None:
                from ..analytics.backfill import try_record_recalc_invalidation

                try_record_recalc_invalidation(
                    session,
                    owner,
                    target_acct.currency,
                    earliest_occ,
                    'ingestion_commit_ledger',
                )

    for ci in commit_items:
        session.add(ci)

    pv_meta_fin = pv.metadata_summary if isinstance(pv.metadata_summary, dict) else {}
    sp_fin = pv_meta_fin.get('statement_period_parsed') if isinstance(pv_meta_fin.get('statement_period_parsed'), dict) else {}
    bc_fin = pv.balance_checks if isinstance(pv.balance_checks, dict) else {}
    cash_rec_fin = bool(bc_fin.get('reconciled')) if eff_mode == 'ledger' else None
    pos_rec_fin = (
        bool(bc_fin.get('positions_reconciled'))
        if (eff_mode == 'ledger' and isinstance(bc_fin.get('positions'), dict))
        else None
    )
    has_valid_sp_fin = bool(sp_fin.get('statement_from') and sp_fin.get('statement_to'))
    if eff_mode == 'ledger' and cash_rec_fin and pos_rec_fin and has_valid_sp_fin:
        cov_status_fin = 'complete'
    elif eff_mode == 'ledger' and cash_rec_fin:
        cov_status_fin = 'partial'
    elif eff_mode == 'record_only':
        cov_status_fin = 'observe_only'
    else:
        cov_status_fin = 'pending_review'

    summary = {
        'committed_count': committed_count,
        'skipped_exact_count': skipped_exact_count,
        'account_id': target_acct.id,
        'account_name': target_acct.name,
        'currency': target_acct.currency.upper(),
        'created_account': created_account,
        'batch_id': legacy_batch.id,
        'write_mode': eff_mode,
        'statement_from': sp_fin.get('statement_from'),
        'statement_to': sp_fin.get('statement_to'),
        'original_statement_from': sp_fin.get('statement_from'),
        'original_statement_to': sp_fin.get('statement_to'),
        'statement_type': sp_fin.get('statement_type') or ('trade_only' if eff_mode == 'record_only' else 'unknown'),
        'period_basis': sp_fin.get('period_basis') or 'unknown',
        'cash_reconciled': cash_rec_fin,
        'positions_reconciled': pos_rec_fin,
        'coverage_status': cov_status_fin,
        'zero_trade_verified': zero_trade_verified,
        'promoted_record_only_action_ids': locals().get('promoted_ro_ids', []),
        'request_fingerprint': req_fp,
        'new_account_spec': preview_new_spec,
    }
    grp.summary = summary
    src.status = 'committed'
    src.active_commit_group_id = grp.id
    session.add(Audit(owner_id=owner, action='ingestion_commit', target=src.id, details=summary))
    session.flush()
    if src.source_kind == 'package':
        from .snapshot_commit import archive_package_attachments_for_commit
        from .packages import cleanup_expired_draft_attachments

        m_key, m_meta, arc_atts = archive_package_attachments_for_commit(session, src, private_dir, rollback_files)
        grp.archived_manifest_key = m_key
        grp.archived_attachments = arc_atts
        if m_meta:
            grp.summary = {
                **dict(grp.summary or {}),
                'archived_manifest_sha256': m_meta['sha256'],
                'archived_manifest_byte_size': m_meta['byte_size'],
            }
        session.flush()
        cleanup_expired_draft_attachments(session, src.id, private_dir=private_dir)
    else:
        _store_voucher(src, private_dir, rollback_files)
    return {'ok': True, 'already_committed': False, 'commit_group_id': grp.id, **{k: v for k, v in summary.items() if k not in {'request_fingerprint', 'new_account_spec'}}}


def retract_commit_group(session, group_id: str) -> dict[str, Any]:
    """Atomically retract a commit group and all linked targets (unified across new & legacy endpoints)."""
    owner = request_owner.get() or 'legacy'
    ledger_state = _ledger_version_lock(session)
    grp = session.scalar(
        select(ImportCommitGroup)
        .where(ImportCommitGroup.id == group_id, ImportCommitGroup.owner_id == owner)
        .with_for_update()
    )
    if grp is None:
        raise KeyError('未找到该提交组。')
    if grp.status == 'retracted':
        return {'ok': True, 'already_retracted': True, 'commit_group_id': grp.id}

    src = session.get(ImportSource, grp.source_id)

    # Branch for `manual_snapshot` commit group retract!
    if grp.write_mode == 'manual_snapshot':
        from .snapshot_commit import retract_manual_snapshot_group

        return retract_manual_snapshot_group(session, grp, src)

    # Parent trade group retract: block if committed derived child snapshot group exists; invalidate uncommitted child drafts!
    child_committed_grp = session.scalar(
        select(ImportCommitGroup).where(
            ImportCommitGroup.owner_id == owner,
            ImportCommitGroup.parent_commit_group_id == grp.id,
            ImportCommitGroup.status == 'committed',
        )
    )
    if child_committed_grp is not None:
        raise CommitConflictError('存在已提交的派生持仓快照子组，请先撤销派生快照子组后再撤销父交易提交组。')

    uncommitted_children = list(
        session.scalars(
            select(ImportSource).where(
                ImportSource.owner_id == owner,
                ImportSource.source_kind == 'derived_snapshot',
                ImportSource.parent_commit_group_id == grp.id,
                ImportSource.status.in_(('draft', 'review', 'blocked')),
            )
        )
    )
    for child_src in uncommitted_children:
        child_src.status = 'cancelled'

    batch = session.get(Batch, grp.batch_id) if grp.batch_id else None
    items = list(session.scalars(select(ImportCommitItem).where(ImportCommitItem.commit_group_id == grp.id)))
    stamp = now().isoformat()

    if grp.write_mode == 'ledger':
        # Guard against retracting an earlier overlapping same-period ledger group while a later
        # supplemental/partial-overlap ledger group for the same period is still committed!
        grp_summ = grp.summary if isinstance(grp.summary, dict) else {}
        grp_sf = str(grp_summ.get('statement_from') or '').strip()
        grp_st = str(grp_summ.get('statement_to') or '').strip()
        if grp.account_id and grp_sf and grp_st:
            other_ledger_grps = list(
                session.scalars(
                    select(ImportCommitGroup).where(
                        ImportCommitGroup.owner_id == owner,
                        ImportCommitGroup.account_id == grp.account_id,
                        ImportCommitGroup.write_mode == 'ledger',
                        ImportCommitGroup.status == 'committed',
                        ImportCommitGroup.id != grp.id,
                    )
                )
            )
            for og in other_ledger_grps:
                og_s = og.summary if isinstance(og.summary, dict) else {}
                og_sf = str(og_s.get('statement_from') or '').strip()
                og_st = str(og_s.get('statement_to') or '').strip()
                if og_sf and og_st and og_sf <= grp_st and grp_sf <= og_st and og.created_at >= grp.created_at:
                    raise CommitConflictError(
                        f'存在同账期更晚提交的补录批次（{og.id[:8]}），请先撤销更晚的补录提交组，防止剩余批次形成假完整账期。'
                    )

        # Guard against downstream dependent sells/events!
        acct = session.get(Account, grp.account_id)
        if acct is not None and grp.batch_id:
            remaining = [
                {
                    'source_id': e.source_id,
                    'occurred_at': e.occurred_at.astimezone(timezone.utc).isoformat(),
                    'kind': e.kind,
                    'symbol': e.symbol,
                    'currency': e.currency,
                    'quantity': str(e.quantity),
                    'price': str(e.price),
                    'fee': str(e.fee),
                    'fee_currency': e.fee_currency,
                }
                for e in session.scalars(
                    select(Event).where(Event.owner_id == owner, Event.account_id == acct.id, Event.active == 1, Event.batch_id != grp.batch_id)
                )
            ]
            compute(remaining, {}, acct.currency)
            retracted_dts: list[datetime] = []
            for e in session.scalars(select(Event).where(Event.owner_id == owner, Event.batch_id == grp.batch_id)):
                if e.occurred_at is not None:
                    retracted_dts.append(e.occurred_at)
                ev_meta = dict(e.evidence) if isinstance(e.evidence, dict) else {}
                orig_sid = str(ev_meta.get('original_source_id') or e.source_id)
                ev_meta['original_source_id'] = orig_sid
                ev_meta['retracted_at'] = stamp
                e.evidence = ev_meta
                e.source_id = f'{orig_sid[:160]}__ret_{e.id[:8]}'
                e.active = 0
                _v3r.sync_ledger_event_v3(session, e)
            # Step 09.2: Restore ONLY `record_only` actions superseded by this group (NEVER resurrect user-retracted!)
            promoted_ids = set(
                str(x) for x in ((grp.summary or {}).get('promoted_record_only_action_ids') or []) if x
            )
            if promoted_ids:
                actions_all = load_position_actions(session, owner)
                restored_any = False
                for act in actions_all:
                    if (
                        str(act.get('id') or '') in promoted_ids
                        and act.get('superseded_by_commit_group_id') == grp.id
                        and not act.get('user_reverted_at')
                    ):
                        act['reverted'] = False
                        act.pop('superseded_by_commit_group_id', None)
                        act.pop('superseded_by_ledger_batch_id', None)
                        restored_any = True
                if restored_any:
                    save_position_actions(session, owner, actions_all)
            ledger_state.value = {'n': int(ledger_state.value.get('n') or 0) + 1}
            if retracted_dts:
                from ..analytics.backfill import try_record_recalc_invalidation

                try_record_recalc_invalidation(
                    session,
                    owner,
                    acct.currency,
                    min(retracted_dts),
                    'ingestion_retract_ledger',
                )

    elif grp.write_mode == 'position_action':
        # Dependency guard: refuse retracting if later active actions or unchained manual snapshots exist!
        # Recognizes trusted restore chains (e.g. retracting Group 2 created revert_snapshot_id, then retracting Group 1!).
        actions = load_position_actions(session, owner)
        target_ids = {i.target_id for i in items if i.target_kind == 'pos_action'}
        group_indices = [idx for idx, a in enumerate(actions) if a.get('id') in target_ids or a.get('commit_group_id') == grp.id]
        group_acts = [actions[idx] for idx in group_indices if not actions[idx].get('reverted')]
        group_keys = {(a.get('account_id'), a.get('symbol')) for a in group_acts}
        trusted_snaps_by_key: dict[tuple[str, str], set[str]] = {}
        for a in group_acts:
            ak = (a.get('account_id'), a.get('symbol'))
            if a.get('snapshot_id'):
                trusted_snaps_by_key.setdefault(ak, set()).add(str(a['snapshot_id']))
        earliest_idx = min(group_indices) if group_indices else len(actions)

        for idx, a in enumerate(actions):
            if idx <= earliest_idx or a.get('record_only'):
                continue
            if a.get('id') in target_ids or a.get('commit_group_id') == grp.id:
                continue
            ak = (a.get('account_id'), a.get('symbol'))
            if ak not in group_keys:
                continue
            if not a.get('reverted'):
                raise CommitConflictError(
                    f'持仓 {a.get("symbol")} 在该批次后存在新的有效持仓操作（{a.get("id", "")[:8]}），禁止直接撤销以防数据错乱。'
                )
            # Reverted later action: trust its revert_snapshot_id ONLY if it chains cleanly onto our trusted set!
            rev_sid = a.get('revert_snapshot_id')
            prev_sid = a.get('prev_snapshot_id')
            act_sid = a.get('snapshot_id')
            tset = trusted_snaps_by_key.setdefault(ak, set())
            if rev_sid and prev_sid and str(prev_sid) in tset:
                if act_sid:
                    tset.add(str(act_sid))
                tset.add(str(rev_sid))

        snaps = latest_snapshots(session)
        for ak in group_keys:
            cur_snap = snaps.get(ak)
            tset = trusted_snaps_by_key.get(ak, set())
            if cur_snap is not None and str(cur_snap.id) not in tset:
                raise CommitConflictError(
                    f'持仓 {ak[1]} 在该批次后已有更新的持仓快照，禁止直接撤销覆盖。'
                )

        # Revert in reverse order using the REAL position_events service!
        for act in reversed(group_acts):
            try:
                revert_position_action(session, owner, act['id'])
            except HTTPException as exc:
                raise CommitConflictError(str(exc.detail)) from exc
        if group_acts:
            ledger_state.value = {'n': int(ledger_state.value.get('n') or 0) + 1}
            from ..analytics.backfill import _parse_iso_bj, try_record_recalc_invalidation

            earliest_by_cur: dict[str, datetime] = {}
            for act in group_acts:
                act_cur = str(act.get('currency') or '').strip().upper()
                dt = _parse_iso_bj(act.get('occurred_at') or act.get('created_at'))
                if act_cur and dt is not None:
                    prev_dt = earliest_by_cur.get(act_cur)
                    if prev_dt is None or dt < prev_dt:
                        earliest_by_cur[act_cur] = dt
            for act_cur, min_dt in earliest_by_cur.items():
                try_record_recalc_invalidation(
                    session,
                    owner,
                    act_cur,
                    min_dt,
                    'ingestion_retract_position_action',
                )

    else:
        actions = load_position_actions(session, owner)
        target_ids = {i.target_id for i in items if i.target_kind == 'record_only'}
        changed = False
        for act in actions:
            if act.get('id') in target_ids or act.get('commit_group_id') == grp.id:
                act['reverted'] = True
                act['reverted_at'] = stamp
                act['user_reverted_at'] = stamp
                act['revert_reason'] = 'commit_group_retracted'
                act.pop('superseded_by_commit_group_id', None)
                act.pop('superseded_by_ledger_batch_id', None)
                changed = True
        if changed:
            save_position_actions(session, owner, actions)

    for ci in items:
        ci.status = 'reverted'
    grp.status = 'retracted'
    grp.retracted_at = now()
    if batch is not None:
        batch.status = 'retracted'
        batch.version += 1
    if src is not None:
        src.status = 'retracted'
    session.add(Audit(owner_id=owner, action='ingestion_retract', target=grp.id, details={'source_id': grp.source_id, 'batch_id': grp.batch_id, 'write_mode': grp.write_mode}))
    return {'ok': True, 'commit_group_id': grp.id, 'source_id': grp.source_id, 'batch_id': grp.batch_id, 'status': 'retracted'}
