"""L4 deterministic server-side verifier & impact preview digest (M1a).

Guarantees:
- Every source row is classified into exactly 1 of 4 coverage buckets:
  `trade` | `verification` | `excluded` | `unresolved`.
- Distinguishes hard blocks (`hard_blocks`, NEVER overridable by user checkbox!) from review
  warnings (`warnings`, overridable only with explicit human review).
- Missing fees stay flagged as `fee_missing` (NEVER coerced to zero).
- Date-only timestamps block write paths requiring absolute timestamps until resolved.
- Explicit `Z` / `±HH:MM` timestamps are verified intact; DST issues always hard-block.
- Arithmetic check: `qty * price` vs `gross_amount` and buy/sell/fee/tax/rebate vs `net_amount`
  using explicit currency tolerance.
- FX conversion pairs check completeness (single orphan leg blocks reconciliation!).
- Missing opening/closing balance reports `unverifiable` (NEVER falsely marks `reconciled=True`!).
- Produces deterministic `preview_digest` bound to rows, account, mode, timezone, and rules.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import hashlib
import json
from typing import Any

from .dedup import check_cross_file_duplicate

VALID_ROLES = frozenset({'trade', 'verification', 'excluded', 'unresolved'})
ALLOWED_MODES = frozenset({'record_only', 'position_action', 'ledger', 'manual_snapshot'})


def _d(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool) or val == '':
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    try:
        d = Decimal(str(val))
        return d if d.is_finite() else None
    except Exception:
        return None


def _currency_tolerance(currency: str) -> Decimal:
    cur = (currency or '').upper()
    if cur in {'JPY', 'KRW'}:
        return Decimal('1')
    if cur in {'BTC', 'ETH', 'USDT', 'USDC'}:
        return Decimal('0.000001')
    return Decimal('0.02')


def compute_preview_digest(
    *,
    source_id: str,
    version_no: int,
    selected_account_id: str | None,
    new_account_spec: dict[str, Any] | None,
    selected_mode: str,
    timezone_mode: str,
    timezone_spec: str | None,
    timezone_confirmed: bool,
    rows_snapshot: list[dict[str, Any]],
    manifest_version: int = 0,
    package_fingerprint: str | None = None,
    extract_generation: int = 0,
    overlap_resolutions: dict[str, str] | None = None,
    snapshot_currency: str | None = None,
    excluded_row_indices: list[int] | None = None,
    expected_manual_snapshot_ids: dict[str, str | None] | None = None,
) -> str:
    payload: dict[str, Any] = {
        'source_id': source_id,
        'version_no': version_no,
        'account_id': selected_account_id,
        'new_account_spec': new_account_spec or {},
        'mode': selected_mode,
        'tz_mode': timezone_mode,
        'tz_spec': timezone_spec,
        'tz_confirmed': bool(timezone_confirmed),
        'rows': [
            {
                'idx': r.get('row_index'),
                'role': r.get('role'),
                'inc': bool(r.get('included')),
                'ref': r.get('external_ref') or '',
                'kind': r.get('kind') or '',
                'sym': r.get('symbol') or '',
                'cur': r.get('trade_currency') or '',
                'qty': str(r.get('quantity')) if r.get('quantity') is not None else None,
                'px': str(r.get('price')) if r.get('price') is not None else None,
                'gross': str(r.get('gross_amount')) if r.get('gross_amount') is not None else None,
                'net': str(r.get('net_amount')) if r.get('net_amount') is not None else None,
                'fee': str(r.get('fee')) if r.get('fee') is not None else None,
                'fee_currency': str(r.get('fee_currency') or '').strip().upper(),
                'attribution': {
                    key: str((r.get('raw_data') or {}).get(key) or '').strip()
                    for key in ('related_symbol', 'sub_kind', 'intent_tag', 'snapshot_as_of', 'source_choice')
                },
                'fee_missing': bool(r.get('fee_missing')),
                'utc': r['occurred_at_utc'].isoformat() if hasattr(r.get('occurred_at_utc'), 'isoformat') else (r.get('occurred_at_utc') or None),
                'prec': r.get('time_precision') or 'unknown',
                'raw_dt': r.get('raw_occurred_at') or '',
            }
            for r in sorted(rows_snapshot, key=lambda x: int(x.get('row_index') or 0))
        ],
    }
    if manifest_version or package_fingerprint or extract_generation:
        payload['manifest_version'] = int(manifest_version or 0)
        payload['package_fingerprint'] = package_fingerprint or ''
        payload['extract_generation'] = int(extract_generation or 0)
    if overlap_resolutions:
        payload['overlap_resolutions'] = dict(sorted(overlap_resolutions.items()))
    if snapshot_currency or excluded_row_indices:
        payload['snapshot_currency'] = str(snapshot_currency or '').strip().upper()
        payload['excluded_row_indices'] = sorted(int(i) for i in (excluded_row_indices or []))
    if expected_manual_snapshot_ids is not None:
        payload['expected_manual_snapshot_ids'] = {
            str(k).strip().upper(): (str(v) if v is not None else None)
            for k, v in sorted(expected_manual_snapshot_ids.items())
        }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'sha256:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()[:32]


def verify_parse_version(
    *,
    source_id: str,
    version_no: int,
    extractor_layer: str,
    l1_certified: bool,
    rows: list[dict[str, Any]],
    account_candidates: list[dict[str, Any]],
    selected_account_id: str | None,
    new_account_spec: dict[str, Any] | None,
    selected_mode: str,
    timezone_mode: str,
    timezone_spec: str | None,
    timezone_confirmed: bool,
    existing_by_ref: dict[tuple[str, str], dict[str, Any]],
    existing_suspected_index: dict[tuple[str, str, str], list[dict[str, Any]]],
    closing_balances: dict[str, Any] | None = None,
    opening_balances: dict[str, Any] | None = None,
    opening_positions: dict[str, dict[str, Any]] | None = None,
    closing_positions: dict[str, dict[str, Any]] | None = None,
    existing_account_positions: dict[str, Decimal] | None = None,
    statement_period: dict[str, Any] | None = None,
    has_manual_edits: bool = False,
    selected_account_currency: str | None = None,
    existing_account_cash: Decimal | None = None,
    has_existing_ledger_events: bool = False,
    has_continuous_verified_prior_history: bool = False,
    period_start_utc: Any = None,
    period_end_utc: Any = None,
    ambiguous_columns: list[dict[str, Any]] | None = None,
    extractor_hard_blocks: list[dict[str, Any]] | None = None,
    manifest_version: int = 0,
    package_fingerprint: str | None = None,
    extract_generation: int = 0,
    overlap_resolutions: dict[str, str] | None = None,
    snapshot_currency: str | None = None,
    excluded_row_indices: list[int] | None = None,
    expected_manual_snapshot_ids: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Run L4 deterministic checks across all rows and compute verdict + digest."""
    hard_blocks: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    coverage = {'trade': 0, 'verification': 0, 'excluded': 0, 'unresolved': 0}

    eff_mode = (selected_mode or 'record_only').strip().lower()
    if eff_mode not in ALLOWED_MODES:
        hard_blocks.append({'code': 'invalid_mode', 'message': f'不支持的写入模式：{selected_mode}'})

    if extractor_hard_blocks:
        for eb in extractor_hard_blocks:
            if isinstance(eb, dict) and eb.get('message'):
                hard_blocks.append(dict(eb))

    # 1. Account binding validation (NEVER guess when ambiguous or multiple accounts exist!)
    has_explicit_new = bool(new_account_spec and new_account_spec.get('confirm_create') and new_account_spec.get('currency'))
    if not selected_account_id and not has_explicit_new:
        if len(account_candidates) > 1:
            hard_blocks.append({
                'code': 'account_ambiguous',
                'message': f'匹配到 {len(account_candidates)} 个同平台/同币种账户，禁止自动猜测，请明确选择目标账户。',
            })
        else:
            hard_blocks.append({
                'code': 'account_unbound',
                'message': '尚未绑定入账账户，请从已有账户中选择或明确确认新建账户。',
            })

    # 2. Per-row classification, time, fee, arithmetic, FX pair, and duplicate verification
    included_trades: list[dict[str, Any]] = []
    seen_batch_refs: dict[tuple[str, str], int] = {}
    fx_pairs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    cash_delta_by_cur: dict[str, Decimal] = defaultdict(Decimal)
    opening_seed_by_cur: dict[str, Decimal] = defaultdict(Decimal)
    external_flow_by_cur: dict[str, Decimal] = defaultdict(Decimal)
    qty_delta_by_sym: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    trade_currencies: set[str] = set()
    any_fee_missing = False
    any_suspected_dup = False
    any_naive_unconfirmed = False

    for r in rows:
        role = str(r.get('role') or 'unresolved')
        if role not in VALID_ROLES:
            role = 'unresolved'
            r['role'] = role
        coverage[role] += 1

        row_idx = int(r.get('row_index') or 0)
        raw_d = r.get('raw_data') if isinstance(r.get('raw_data'), dict) else {}
        ext_issues = list(r.get('issues') or []) + list(raw_d.get('_extractor_issues') or [])
        ext_warns = list(r.get('warnings') or []) + list(raw_d.get('_extractor_warnings') or [])
        # Deduplicate while preserving order
        row_issues: list[str] = list(dict.fromkeys(str(x) for x in ext_issues if x))
        row_warns: list[str] = list(dict.fromkeys(str(x) for x in ext_warns if x))

        if role == 'unresolved':
            u_msg = str(r.get('role_reason') or '未能可靠分类的源行，需人工归类或排除')
            if u_msg not in row_warns:
                row_warns.append(u_msg)
            warnings.append({'code': 'unresolved_row', 'row_index': row_idx, 'message': f'第 {row_idx} 行未决：{u_msg}'})
            is_trade_like = bool(
                raw_d.get('_unsupported_product')
                or raw_d.get('_trade_unresolved')
                or r.get('symbol')
                or r.get('quantity') is not None
                or r.get('gross_amount') is not None
            )
            if is_trade_like:
                hard_blocks.append({
                    'code': 'unresolved_trade_row',
                    'row_index': row_idx,
                    'message': f'第 {row_idx} 行：{u_msg}（须明确排除或人工处理后方可提交）',
                })
        for em in row_issues:
            hard_blocks.append({'code': 'extractor_issue', 'row_index': row_idx, 'message': f'第 {row_idx} 行：{em}'})
        for wm in row_warns:
            if not (role == 'unresolved' and wm == str(r.get('role_reason') or '')):
                warnings.append({'code': 'extractor_warning', 'row_index': row_idx, 'message': f'第 {row_idx} 行：{wm}'})
        r['issues'] = row_issues
        r['warnings'] = row_warns

        if role != 'trade' or not r.get('included'):
            if eff_mode == 'ledger' and raw_d.get('_economic_event') is True and r.get('duplicate_status') != 'exact':
                inc_msg = (
                    f'严格账本阻断：第 {row_idx} 行账单经济事件（{r.get("section_name") or r.get("kind") or "流水"}）未纳入提交，'
                    f'禁止漏记代扣税/股息/出入金/成交后按不完整账本入账（如仅导入股票买卖明细，请改用 record_only）。'
                )
                hard_blocks.append({'code': 'strict_ledger_incomplete', 'row_index': row_idx, 'message': inc_msg})
            continue

        included_trades.append(r)
        kind = str(r.get('kind') or '').strip().upper()
        sym = str(r.get('symbol') or '').strip().upper()
        cur = str(r.get('trade_currency') or '').strip().upper()
        if cur:
            trade_currencies.add(cur)

        if not sym:
            msg = f'第 {row_idx} 行缺少有效标的代码'
            row_issues.append(msg)
            hard_blocks.append({'code': 'missing_symbol', 'row_index': row_idx, 'message': msg})
        if not cur:
            msg = f'第 {row_idx} 行缺少交易计价币种'
            row_issues.append(msg)
            hard_blocks.append({'code': 'missing_currency', 'row_index': row_idx, 'message': msg})
        allowed_kinds = (
            {'HOLDING_SNAPSHOT'}
            if eff_mode == 'manual_snapshot'
            else {'BUY', 'SELL', 'DEPOSIT', 'WITHDRAWAL', 'OPENING', 'DIVIDEND', 'FEE', 'FX_CONVERT'}
        )
        if kind not in allowed_kinds:
            msg = f'第 {row_idx} 行交易类型不支持：{kind or "空"}'
            row_issues.append(msg)
            hard_blocks.append({'code': 'invalid_kind', 'row_index': row_idx, 'message': msg})

        # Track FX conversion pairs
        fx_pid = str(r.get('fx_pair_id') or '').strip()
        if kind == 'FX_CONVERT' or fx_pid:
            if fx_pid:
                fx_pairs[fx_pid].append(r)
            else:
                msg = f'第 {row_idx} 行换汇记录缺少配对编号，无法核验另一端。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'fx_pair_incomplete', 'row_index': row_idx, 'message': msg})

        # Time rules (strict B0 + M1a invariants!)
        dst_err = r.get('dst_issue')
        t_prec = str(r.get('time_precision') or 'unknown')
        has_exp = bool(r.get('has_explicit_tz'))
        utc_dt = r.get('occurred_at_utc')
        if dst_err:
            label = '歧义重叠' if dst_err == 'ambiguous' else ('不存在时刻' if dst_err == 'nonexistent' else '格式无法解析')
            msg = f'第 {row_idx} 行时间属于夏令时{label}（{r.get("raw_occurred_at")}），禁止提交。'
            row_issues.append(msg)
            hard_blocks.append({'code': f'dst_{dst_err}', 'row_index': row_idx, 'message': msg})
        elif t_prec == 'date':
            date_cf_ok = (
                kind in {'DEPOSIT', 'WITHDRAWAL', 'DIVIDEND', 'FEE'}
                and bool((r.get('field_sources') or {}).get('date_only_cashflow_confirmed'))
                and utc_dt is not None
                and timezone_confirmed
            )
            if date_cf_ok:
                row_warns.append(f'纯日期现金流（{r.get("raw_occurred_at")}）已由用户显式确认按结算日 00:00 归属入账。')
                warnings.append({
                    'code': 'date_only_cashflow_confirmed',
                    'row_index': row_idx,
                    'message': f'第 {row_idx} 行（{kind} {r.get("raw_occurred_at")}）已显式确认按结算日归属入账。',
                })
            else:
                msg = f'第 {row_idx} 行仅有日期（{r.get("raw_occurred_at")}），系统不编造 15:00；需补充具体时刻与时区后再入账。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'date_only_time', 'row_index': row_idx, 'message': msg})
        elif t_prec == 'unknown' or utc_dt is None:
            if not has_exp and t_prec == 'datetime' and r.get('raw_local_dt'):
                any_naive_unconfirmed = True
                msg = f'第 {row_idx} 行时间无明确时区偏移（{r.get("raw_local_dt")}），请指定时区并确认。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'missing_timezone', 'row_index': row_idx, 'message': msg})
            else:
                msg = f'第 {row_idx} 行缺少有效时间（{r.get("raw_occurred_at") or "空"}）。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'missing_time', 'row_index': row_idx, 'message': msg})
        elif not has_exp and not bool((r.get('field_sources') or {}).get('manual_explicit_tz')) and not timezone_confirmed:
            any_naive_unconfirmed = True
            msg = f'第 {row_idx} 行无显式时区偏移，请确认原账单时区并勾选确认后再提交。'
            row_issues.append(msg)
            hard_blocks.append({'code': 'timezone_unconfirmed', 'row_index': row_idx, 'message': msg})

        if eff_mode == 'ledger' and kind != 'OPENING' and period_start_utc is not None and period_end_utc is not None and utc_dt is not None:
            occ_check = utc_dt if getattr(utc_dt, 'tzinfo', None) is not None else utc_dt.replace(tzinfo=timezone.utc)
            if occ_check < period_start_utc or occ_check >= period_end_utc:
                msg = f'第 {row_idx} 行交易时间不在当前账单账期范围内，禁止混入当期严格账本。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'out_of_statement_period', 'row_index': row_idx, 'message': msg})

        # Fee rules (missing fee != zero!)
        fee_val = _d(r.get('fee'))
        fee_missing = bool(r.get('fee_missing')) or fee_val is None
        fee_cur_u = str(r.get('fee_currency') or cur).strip().upper()
        if fee_missing:
            any_fee_missing = True
            row_warns.append('费用缺失（未视作 0，请核对是否明确为零或补填）')
            warnings.append({'code': 'fee_missing', 'row_index': row_idx, 'message': f'第 {row_idx} 行（{sym}）费用留空，系统不会自动当作 0。'})
        elif eff_mode == 'position_action' and fee_val != 0 and cur and fee_cur_u and fee_cur_u != cur:
            msg = f'第 {row_idx} 行（{sym}）手续费币种 {fee_cur_u} 与成交币种 {cur} 不一致，持仓操作模式禁止将异币费用直接相加减。'
            row_issues.append(msg)
            hard_blocks.append({'code': 'fee_currency_mismatch', 'row_index': row_idx, 'message': msg})

        # Amount arithmetic check for spot BUY/SELL
        qty = _d(r.get('quantity'))
        px = _d(r.get('price'))
        gross = _d(r.get('gross_amount'))
        net = _d(r.get('net_amount'))
        tol = _currency_tolerance(cur)

        if kind in {'BUY', 'SELL'}:
            if qty is None or qty <= 0:
                msg = f'第 {row_idx} 行（{sym}）数量缺失或非正数。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'invalid_quantity', 'row_index': row_idx, 'message': msg})
            if px is None or px <= 0:
                msg = f'第 {row_idx} 行（{sym}）成交单价缺失或非正数。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'invalid_price', 'row_index': row_idx, 'message': msg})
            if qty is not None and px is not None and qty > 0 and px > 0:
                calc_gross = qty * px
                if gross is not None and abs(calc_gross - abs(gross)) > tol:
                    msg = f'第 {row_idx} 行（{sym}）数量×单价={calc_gross.normalize():f} 与原文毛额 {abs(gross).normalize():f} 偏差超过容差 {tol}。'
                    row_issues.append(msg)
                    hard_blocks.append({'code': 'gross_mismatch', 'row_index': row_idx, 'message': msg})
                eff_fee = fee_val if (fee_val is not None and not fee_missing) else None
                if net is not None and eff_fee is not None:
                    expected_net = (calc_gross + eff_fee) if kind == 'BUY' else (calc_gross - eff_fee)
                    if abs(abs(net) - abs(expected_net)) > tol:
                        msg = f'第 {row_idx} 行（{sym}）毛额/费用计算净额 {expected_net.normalize():f} 与原文净额 {abs(net).normalize():f} 不符（容差 {tol}）。'
                        row_issues.append(msg)
                        hard_blocks.append({'code': 'net_mismatch', 'row_index': row_idx, 'message': msg})
                # Impact deltas (strictly by currency & symbol)
                sign = Decimal(1) if kind == 'BUY' else Decimal(-1)
                qty_delta_by_sym[(cur, sym)] += sign * qty
                if eff_fee is not None:
                    cash_delta_by_cur[cur] += (-calc_gross - eff_fee) if kind == 'BUY' else (calc_gross - eff_fee)
                    external_flow_by_cur[cur] += (calc_gross + eff_fee) if kind == 'BUY' else -max(Decimal(0), calc_gross - eff_fee)
                else:
                    cash_delta_by_cur[cur] += (-calc_gross) if kind == 'BUY' else calc_gross
                    external_flow_by_cur[cur] += calc_gross if kind == 'BUY' else -calc_gross
        elif kind in {'DEPOSIT', 'WITHDRAWAL', 'OPENING', 'DIVIDEND'}:
            is_cash_event = (kind != 'OPENING') or (not sym) or (sym == cur)
            if is_cash_event:
                if px is not None and px != Decimal(1):
                    msg = f'第 {row_idx} 行（{kind}）单价={px.normalize():f} 不为 1，domain.compute 按 quantity 记账，禁止非 1 单价导致核平与入账金额不一致。'
                    row_issues.append(msg)
                    hard_blocks.append({'code': 'cash_price_not_one', 'row_index': row_idx, 'message': msg})
                if qty is not None and gross is not None and abs(abs(qty) - abs(gross)) > tol:
                    msg = f'第 {row_idx} 行（{kind}）数量 {abs(qty).normalize():f} 与原文金额 {abs(gross).normalize():f} 不一致，domain.compute 按 quantity 记账。'
                    row_issues.append(msg)
                    hard_blocks.append({'code': 'cash_amount_mismatch', 'row_index': row_idx, 'message': msg})
                eff_amt = abs(qty) if qty is not None else (abs(gross) if gross is not None else Decimal(0))
            else:
                eff_qty = abs(qty) if qty is not None else Decimal(0)
                eff_px = abs(px) if px is not None else Decimal(1)
                qty_amt = eff_qty * eff_px if qty is not None else None
                if qty_amt is not None and gross is not None and abs(qty_amt - abs(gross)) > tol:
                    msg = f'第 {row_idx} 行（{kind}）数量×单价={qty_amt.normalize():f} 与原文金额 {abs(gross).normalize():f} 不一致。'
                    row_issues.append(msg)
                    hard_blocks.append({'code': 'cash_amount_mismatch', 'row_index': row_idx, 'message': msg})
                eff_amt = qty_amt if qty_amt is not None else (abs(gross) if gross is not None else Decimal(0))
            if eff_amt <= 0:
                msg = f'第 {row_idx} 行（{kind}）金额缺失或非正数。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'invalid_amount', 'row_index': row_idx, 'message': msg})
            sign = Decimal(-1) if kind == 'WITHDRAWAL' else Decimal(1)
            if cur and is_cash_event:
                if kind == 'OPENING':
                    if cur in opening_seed_by_cur:
                        msg = f'{cur} 同一批次只能有一条期初现金基线。'
                        row_issues.append(msg)
                        hard_blocks.append({'code': 'duplicate_opening_cash', 'row_index': row_idx, 'message': msg})
                    opening_seed_by_cur[cur] += eff_amt
                    if has_existing_ledger_events:
                        dup_op_msg = f'第 {row_idx} 行：目标账户已有历史账本流水，禁止重复写入期初现金（OPENING）基线。'
                        row_issues.append(dup_op_msg)
                        hard_blocks.append({'code': 'duplicate_opening_cash', 'row_index': row_idx, 'message': dup_op_msg})
                else:
                    cash_delta_by_cur[cur] += sign * eff_amt
        elif kind == 'FEE':
            if px is not None and px != Decimal(1):
                msg = f'第 {row_idx} 行（FEE）单价={px.normalize():f} 不为 1，domain.compute 按 quantity 记账。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'cash_price_not_one', 'row_index': row_idx, 'message': msg})
            if qty is not None and gross is not None and abs(abs(qty) - abs(gross)) > tol:
                msg = f'第 {row_idx} 行（FEE）数量 {abs(qty).normalize():f} 与原文金额 {abs(gross).normalize():f} 不一致。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'cash_amount_mismatch', 'row_index': row_idx, 'message': msg})
            eff_amt = abs(qty) if qty is not None else (abs(gross) if gross is not None else Decimal(0))
            if cur:
                cash_delta_by_cur[cur] -= eff_amt

        # In-batch duplicate ref check
        ext_ref = str(r.get('external_ref') or '').strip()
        if ext_ref:
            dup_key = (ext_ref, kind)
            if dup_key in seen_batch_refs:
                msg = f'批次内外部编号重复：{ext_ref}（第 {seen_batch_refs[dup_key]} 行与第 {row_idx} 行）。'
                row_issues.append(msg)
                hard_blocks.append({'code': 'in_batch_duplicate_ref', 'row_index': row_idx, 'message': msg})
            else:
                seen_batch_refs[dup_key] = row_idx

        # Cross-file duplicate check (strictly by external_ref + kind; suspected hint only when ref missing!)
        dup_st, dup_reason = check_cross_file_duplicate(
            r,
            existing_by_ref=existing_by_ref,
            existing_suspected_index=existing_suspected_index,
        )
        r['duplicate_status'] = dup_st
        if dup_st == 'conflict':
            msg = f'第 {row_idx} 行重复冲突：{dup_reason}'
            row_issues.append(msg)
            hard_blocks.append({'code': 'duplicate_conflict', 'row_index': row_idx, 'message': msg})
        elif dup_st == 'suspected':
            any_suspected_dup = True
            row_warns.append(dup_reason or '疑似重复，请人工核对')
            warnings.append({'code': 'suspected_duplicate', 'row_index': row_idx, 'message': f'第 {row_idx} 行疑似重复：{dup_reason}'})
        elif dup_st == 'reimport':
            row_warns.append(dup_reason or '历史同编号记录已撤销，本次为重新导入（保留审计）')
            warnings.append({'code': 'reimport_retracted', 'row_index': row_idx, 'message': f'第 {row_idx} 行：{dup_reason}'})
        elif dup_st == 'exact':
            row_warns.append(dup_reason or '与已有生效记录完全一致，提交时将幂等跳过')

        # Mode compatibility check
        if eff_mode in {'record_only', 'position_action'} and kind not in {'BUY', 'SELL'}:
            msg = f'第 {row_idx} 行类型 {kind} 不支持 {eff_mode} 模式（仅支持 BUY/SELL 成交）。'
            row_issues.append(msg)
            hard_blocks.append({'code': 'mode_kind_mismatch', 'row_index': row_idx, 'message': msg})

    # 3. Verify FX conversion pairs (both legs required!)
    for fx_pid, legs in sorted(fx_pairs.items()):
        if len(legs) < 2:
            msg = f'换汇配对 {fx_pid} 仅识别到 {len(legs)} 端（缺少对应另一币种腿），禁止自动平账。'
            hard_blocks.append({'code': 'fx_pair_incomplete', 'message': msg})
        else:
            currencies = {str(x.get('trade_currency') or '').upper() for x in legs}
            if len(currencies) < 2:
                hard_blocks.append({
                    'code': 'fx_pair_same_currency',
                    'message': f'换汇配对 {fx_pid} 两端币种相同，无法核验换汇。',
                })

    # Multi-currency atomic ledger guard + account currency match
    if eff_mode == 'ledger' and len(trade_currencies) > 1:
        hard_blocks.append({
            'code': 'ledger_multi_currency_guard',
            'message': f'检测到多币种交易（{", ".join(sorted(trade_currencies))}），严格账本单账户模式暂不支持跨币种混写，请改用 record_only 或按单币种拆分。',
        })
    if eff_mode in {'ledger', 'position_action'} and selected_account_currency:
        acct_cur_u = selected_account_currency.strip().upper()
        bad_curs = sorted(c for c in trade_currencies if c != acct_cur_u)
        if bad_curs:
            hard_blocks.append({
                'code': 'ledger_account_currency_mismatch' if eff_mode == 'ledger' else 'account_currency_mismatch',
                'message': f'{eff_mode} 阻断：交易币种（{", ".join(bad_curs)}）与绑定账户币种（{acct_cur_u}）不一致。',
            })

    # 4. Opening / Closing balance checks (NEVER mark reconciled=True when missing!)
    balance_checks: dict[str, Any] = {
        'status': 'unverifiable',
        'reconciled': False,
        'currencies': {},
    }
    if opening_balances and closing_balances:
        all_ok = True
        for cur in sorted(set(opening_balances.keys()) | set(closing_balances.keys()) | set(cash_delta_by_cur.keys())):
            op_v = _d(opening_balances.get(cur))
            cl_v = _d(closing_balances.get(cur))
            delta_v = cash_delta_by_cur.get(cur, Decimal(0))
            if op_v is None or cl_v is None:
                balance_checks['currencies'][cur] = {
                    'status': 'unverifiable',
                    'opening': str(op_v) if op_v is not None else None,
                    'delta': str(delta_v),
                    'closing': str(cl_v) if cl_v is not None else None,
                    'diff': None,
                }
                all_ok = False
                continue
            diff = (op_v + delta_v) - cl_v
            ok_c = abs(diff) <= _currency_tolerance(cur)
            if not ok_c:
                all_ok = False
                warnings.append({
                    'code': 'balance_mismatch',
                    'currency': cur,
                    'message': f'{cur} 余额核对差异：期初 {op_v} + 净变动 {delta_v} ≠ 期末 {cl_v}（差额 {diff}）。',
                })
                if eff_mode == 'ledger':
                    hard_blocks.append({
                        'code': 'balance_mismatch',
                        'currency': cur,
                        'message': f'严格账本阻断：{cur} 期初+变动与期末不平（差额 {diff}）。',
                    })
            balance_checks['currencies'][cur] = {
                'status': 'reconciled' if ok_c else 'mismatch',
                'opening': str(op_v),
                'delta': str(delta_v),
                'closing': str(cl_v),
                'expected_closing': str(op_v + delta_v),
                'diff': str(diff),
            }
        balance_checks['status'] = 'reconciled' if all_ok else 'mismatch'
        balance_checks['reconciled'] = all_ok
    elif closing_balances:
        balance_checks['status'] = 'unverifiable'
        balance_checks['reconciled'] = False
        balance_checks['reason'] = '缺少期初余额，仅保留期末参考余额（不可标记为已平账）。'
    else:
        balance_checks['status'] = 'unverifiable'
        balance_checks['reconciled'] = False
        balance_checks['reason'] = '缺少期初或期末余额，无法自动平账（严禁标记为已平账）。'

    # 4b. Step 09.2 separate securities position reconciliation (NEVER masked by reconciled cash!)
    qty_tol = Decimal('0.000001')
    target_pos_cur = (selected_account_currency or '').strip().upper()
    pos_checks: dict[str, Any] = {
        'status': 'unverifiable',
        'reconciled': False,
        'symbols': {},
    }
    cl_pos_for_cur: dict[str, Any] = {}
    if isinstance(closing_positions, dict):
        if target_pos_cur and isinstance(closing_positions.get(target_pos_cur), dict):
            cl_pos_for_cur = dict(closing_positions[target_pos_cur])
        elif not target_pos_cur and len(closing_positions) == 1:
            sole_cur = next(iter(closing_positions.keys()))
            target_pos_cur = str(sole_cur).strip().upper()
            if isinstance(closing_positions[sole_cur], dict):
                cl_pos_for_cur = dict(closing_positions[sole_cur])
    op_pos_for_cur: dict[str, Any] = {}
    if isinstance(opening_positions, dict) and target_pos_cur and isinstance(opening_positions.get(target_pos_cur), dict):
        op_pos_for_cur = dict(opening_positions[target_pos_cur])

    has_explicit_opening_pos = isinstance(opening_positions, dict)
    has_unknown_cur_pos = isinstance(closing_positions, dict) and 'UNKNOWN' in closing_positions
    has_closing_pos_section = (
        isinstance(closing_positions, dict)
        and (
            (target_pos_cur and target_pos_cur in closing_positions)
            or (not target_pos_cur and len(closing_positions) > 0)
        )
    )
    traded_syms_for_cur = {
        sym for (c, sym), qd in qty_delta_by_sym.items()
        if (not target_pos_cur or c == target_pos_cur) and qd != 0
    }
    existing_pos_map = {str(k).strip().upper(): v for k, v in (existing_account_positions or {}).items()}
    all_pos_syms = sorted(set(cl_pos_for_cur.keys()) | set(op_pos_for_cur.keys()) | traded_syms_for_cur | set(existing_pos_map.keys()))

    if has_unknown_cur_pos:
        pos_checks['status'] = 'unverifiable'
        pos_checks['reconciled'] = False
        pos_checks['reason'] = '存在无法确定币种的期末持仓标的（禁止静默归入首个现金币种），证券数量待核。'
    elif has_closing_pos_section:
        pos_all_ok = True
        any_unverifiable = False
        for sym in all_pos_syms:
            cl_q = _d(cl_pos_for_cur.get(sym)) if sym in cl_pos_for_cur else Decimal(0)
            # ONLY accept opening quantity when backed by EXPLICIT opening_positions evidence OR
            # continuous verified prior ledger history (NEVER assume 0 just because cash==0!)
            if sym in op_pos_for_cur:
                op_q = _d(op_pos_for_cur.get(sym))
            elif has_explicit_opening_pos:
                op_q = Decimal(0)
            elif has_continuous_verified_prior_history:
                op_q = existing_pos_map.get(sym, Decimal(0))
            else:
                op_q = None
            delta_q = qty_delta_by_sym.get((target_pos_cur, sym), Decimal(0)) if target_pos_cur else Decimal(0)
            if op_q is None or cl_q is None:
                pos_checks['symbols'][sym] = {
                    'status': 'unverifiable',
                    'opening': str(op_q) if op_q is not None else None,
                    'delta': str(delta_q),
                    'closing': str(cl_q) if cl_q is not None else None,
                    'diff': None,
                }
                pos_all_ok = False
                any_unverifiable = True
                continue
            p_diff = (op_q + delta_q) - cl_q
            p_ok = abs(p_diff) <= qty_tol
            if not p_ok:
                pos_all_ok = False
                warnings.append({
                    'code': 'position_mismatch',
                    'symbol': sym,
                    'message': f'{sym} 证券持仓核对差异：期初 {op_q} + 净变动 {delta_q} ≠ 期末 {cl_q}（差额 {p_diff}）。',
                })
                if eff_mode == 'ledger':
                    hard_blocks.append({
                        'code': 'position_mismatch',
                        'symbol': sym,
                        'message': f'严格账本阻断：{sym} 期初数量+变动与期末持仓不平（差额 {p_diff}），即使现金已平也禁止标为完整对账。',
                    })
            pos_checks['symbols'][sym] = {
                'status': 'reconciled' if p_ok else 'mismatch',
                'opening': str(op_q),
                'delta': str(delta_q),
                'closing': str(cl_q),
                'expected_closing': str(op_q + delta_q),
                'diff': str(p_diff),
            }
        pos_checks['status'] = 'reconciled' if pos_all_ok else ('unverifiable' if any_unverifiable and not any(v['status'] == 'mismatch' for v in pos_checks['symbols'].values()) else 'mismatch')
        pos_checks['reconciled'] = pos_all_ok
        if any_unverifiable:
            pos_checks['reason'] = '缺少期初持仓数量证据且无连续已核历史可推导，证券数量暂为待核（不可标为完整对账）。'
    else:
        pos_checks['status'] = 'unverifiable'
        pos_checks['reconciled'] = False
        pos_checks['reason'] = '账单未提供期末持仓数量核验节，证券数量暂为待核（不可凭现金平账直接判完整）。'

    balance_checks['positions'] = pos_checks
    balance_checks['positions_reconciled'] = bool(pos_checks['reconciled'])

    # Step 09.3: Allow zero-trade month commit ONLY when formal statement period, cash, AND securities positions are ALL verified!
    has_valid_stmt_period = bool(
        isinstance(statement_period, dict)
        and statement_period.get('statement_from')
        and statement_period.get('statement_to')
    )
    zero_trade_verified = bool(
        not included_trades
        and eff_mode == 'ledger'
        and balance_checks.get('reconciled')
        and pos_checks.get('reconciled')
        and has_valid_stmt_period
    )
    balance_checks['zero_trade_verified'] = zero_trade_verified
    if not included_trades and not zero_trade_verified:
        hard_blocks.append({'code': 'no_trade_rows', 'message': '当前没有纳入提交的有效交易行。'})

    # M1a-R: Strict ledger MUST have verified opening + closing balance reconciliation AND continuity with existing account cash!
    if eff_mode == 'ledger':
        if not balance_checks.get('reconciled'):
            reason = str(balance_checks.get('reason') or '期初/期末余额核验未通过')
            if not any(b.get('code') == 'balance_mismatch' for b in hard_blocks):
                hard_blocks.append({
                    'code': 'ledger_balance_unverified',
                    'message': f'严格账本阻断：{reason}（可在文件中补充 opening_balance 与 closing_balance 核验行，或改用 record_only / position_action）。',
                })
        elif existing_account_cash is not None and selected_account_currency:
            acct_cur_u = selected_account_currency.strip().upper()
            op_chk = _d((opening_balances or {}).get(acct_cur_u))
            seeded_op = opening_seed_by_cur.get(acct_cur_u, Decimal(0))
            eff_existing_cash = existing_account_cash + seeded_op
            if op_chk is not None and abs(op_chk - eff_existing_cash) > _currency_tolerance(acct_cur_u):
                seed_hint = (
                    '（空账户/新建账户可在核对中启用 seed_opening_cash 一键建立期初现金基线）'
                    if (not has_existing_ledger_events and existing_account_cash == 0 and seeded_op == 0 and op_chk > 0)
                    else ''
                )
                hard_blocks.append({
                    'code': 'strict_opening_mismatch',
                    'message': f'严格账本阻断：期初余额 {op_chk.normalize():f} 与账户当前账本现金 {eff_existing_cash.normalize():f} {acct_cur_u} 不衔接{seed_hint}。',
                })

    if ambiguous_columns:
        for amb in ambiguous_columns:
            cands = ', '.join(str(x) for x in (amb.get('candidates') or []))
            warnings.append({
                'code': 'ambiguous_column_mapping',
                'message': f'列映射存在歧义：{amb.get("canonical")} 候选列 [{cands}]，请在手工列映射中确认后再提交。',
            })

    if overlap_resolutions:
        unresolved_ov = [
            cid for cid, res in overlap_resolutions.items()
            if str(res or 'pending').strip().lower() not in {'same_row', 'two_trades'}
        ]
        if unresolved_ov and not any(b.get('code') == 'unresolved_image_overlap' for b in hard_blocks):
            hard_blocks.append({
                'code': 'unresolved_image_overlap',
                'message': f'仍有 {len(unresolved_ov)} 处相邻截图重叠候选未决（待裁决或暂不确定），请确认后再提交。',
            })

    # Verdict computation
    if hard_blocks:
        verdict = 'blocked'
    elif warnings or coverage['unresolved'] > 0 or not l1_certified or has_manual_edits or any_fee_missing or any_suspected_dup or any_naive_unconfirmed:
        verdict = 'review'
    else:
        verdict = 'pass'

    digest = compute_preview_digest(
        source_id=source_id,
        version_no=version_no,
        selected_account_id=selected_account_id,
        new_account_spec=new_account_spec,
        selected_mode=eff_mode,
        timezone_mode=timezone_mode,
        timezone_spec=timezone_spec,
        timezone_confirmed=timezone_confirmed,
        rows_snapshot=rows,
        manifest_version=manifest_version,
        package_fingerprint=package_fingerprint,
        extract_generation=extract_generation,
        overlap_resolutions=overlap_resolutions,
        snapshot_currency=snapshot_currency,
        excluded_row_indices=excluded_row_indices,
        expected_manual_snapshot_ids=expected_manual_snapshot_ids,
    )

    return {
        'verdict': verdict,
        'preview_digest': digest,
        'coverage_counts': coverage,
        'hard_blocks': hard_blocks,
        'warnings': warnings,
        'balance_checks': balance_checks,
        'impact_preview': {
            'mode': eff_mode,
            'included_trade_count': len(included_trades),
            'opening_seed_by_currency': {c: str(v) for c, v in opening_seed_by_cur.items()} if eff_mode == 'ledger' else {},
            'period_cash_delta_by_currency': {c: str(v) for c, v in cash_delta_by_cur.items()} if eff_mode == 'ledger' else {},
            'cash_delta_by_currency': (
                {
                    c: str((cash_delta_by_cur.get(c, Decimal(0)) + opening_seed_by_cur.get(c, Decimal(0))).normalize())
                    for c in sorted(set(cash_delta_by_cur.keys()) | set(opening_seed_by_cur.keys()))
                }
                if eff_mode == 'ledger'
                else {}
            ),
            'external_flow_by_currency': (
                {c: str(v.normalize()) for c, v in sorted(external_flow_by_cur.items())}
                if eff_mode == 'position_action'
                else {}
            ),
            'quantity_delta_by_symbol': (
                {} if eff_mode == 'record_only' else {f'{c}:{s}': str(v.normalize()) for (c, s), v in sorted(qty_delta_by_sym.items())}
            ),
            'fee_missing_count': sum(1 for r in included_trades if r.get('fee_missing') or r.get('fee') is None),
            'suspected_duplicate_count': sum(1 for r in included_trades if r.get('duplicate_status') == 'suspected'),
            'exact_duplicate_count': sum(1 for r in included_trades if r.get('duplicate_status') == 'exact'),
        },
        'auto_commit_eligible': (
            verdict == 'pass'
            and l1_certified
            and not has_manual_edits
            and not any_fee_missing
            and not any_suspected_dup
            and not any_naive_unconfirmed
            and coverage['unresolved'] == 0
            and bool(selected_account_id)
            and len(account_candidates) <= 1
            and (eff_mode != 'ledger' or balance_checks['reconciled'])
        ),
    }
