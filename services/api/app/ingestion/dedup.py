"""Shared canonical deduplication & conflict detection (M1a).

Strict M1a invariants:
- Cross-file exact duplicate matches ONLY on `(owner_id, account_id, external_ref, kind)`.
- If `external_ref` matches an existing record whose symbol/currency/quantity/price/time/status
  differs -> `'conflict'` (requires manual review / blocked from auto-commit!).
- Two trades in the same minute with the same amount and **different `external_ref`** are BOTH kept!
- Without a reliable `external_ref`, NEVER auto-skip or auto-merge on minute/amount — emit
  `'suspected'` hint only so the user reviews explicitly!
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any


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


def _utc_sec(val: Any) -> int | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val if val.tzinfo else val.replace(tzinfo=timezone.utc)
        return int(dt.astimezone(timezone.utc).timestamp())
    s = str(val).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            return None
        return int(dt.astimezone(timezone.utc).timestamp())
    except ValueError:
        return None


def check_cross_file_duplicate(
    cand: dict[str, Any],
    *,
    existing_by_ref: dict[tuple[str, str], dict[str, Any]],
    existing_suspected_index: dict[tuple[str, str, str], list[dict[str, Any]]],
) -> tuple[str, str | None]:
    """Compare a single candidate against existing records within `(owner_id, account_id)`.

    Returns `(duplicate_status, reason)` where status is `'none' | 'exact' | 'conflict' | 'suspected'`.
    """
    ext_ref = str(cand.get('external_ref') or '').strip()
    kind = str(cand.get('kind') or '').strip().upper()
    sym = str(cand.get('symbol') or '').strip().upper()
    cur = str(cand.get('trade_currency') or cand.get('currency') or '').strip().upper()
    qty = _d(cand.get('quantity'))
    px = _d(cand.get('price'))
    ts_sec = _utc_sec(cand.get('occurred_at_utc'))

    if ext_ref:
        hit = existing_by_ref.get((ext_ref, kind))
        if hit is None:
            # Check if same external_ref exists with a DIFFERENT kind!
            for (ref_k, kind_k), rec in existing_by_ref.items():
                if ref_k == ext_ref and kind_k != kind:
                    return 'conflict', f'外部编号 {ext_ref} 已存在但交易类型不一致（已有 {kind_k} vs 当前 {kind}）。'
            return 'none', None
        if not hit.get('active', True):
            return 'reimport', f'历史同编号记录（{ext_ref}）已撤销，本次为重新导入（将保留原撤销记录与审计链）。'
        same_sym = str(hit.get('symbol') or '').strip().upper() == sym
        same_cur = str(hit.get('currency') or '').strip().upper() == cur
        hit_qty = _d(hit.get('quantity'))
        hit_px = _d(hit.get('price'))
        hit_fee = _d(hit.get('fee'))
        cand_fee = _d(cand.get('fee'))
        hit_ts = _utc_sec(hit.get('occurred_at'))
        same_qty = (qty is not None and hit_qty is not None and qty == hit_qty)
        same_px = (px is not None and hit_px is not None and px == hit_px)
        same_fee = (hit_fee is None or cand_fee is None or hit_fee == cand_fee)
        same_ts = (ts_sec is not None and hit_ts is not None and ts_sec == hit_ts)
        if same_sym and same_cur and same_qty and same_px and same_fee and same_ts:
            return 'exact', f'外部编号 {ext_ref} 与已有生效记录完全一致。'
        return 'conflict', f'外部编号 {ext_ref} 与已有记录内容冲突（标的/数量/价格/费用或时间不同）。'

    # No reliable `external_ref`: ONLY hint suspected duplicate on same (symbol, currency, kind) + same UTC date & qty/price.
    # NEVER auto-skip or auto-merge!
    bucket = existing_suspected_index.get((sym, cur, kind), [])
    cand_day = datetime.fromtimestamp(ts_sec, tz=timezone.utc).date().isoformat() if ts_sec is not None else str(cand.get('raw_occurred_at') or '')[:10]
    for rec in bucket:
        rec_ts = _utc_sec(rec.get('occurred_at'))
        rec_day = datetime.fromtimestamp(rec_ts, tz=timezone.utc).date().isoformat() if rec_ts is not None else ''
        rec_qty = _d(rec.get('quantity'))
        rec_px = _d(rec.get('price'))
        if cand_day and rec_day == cand_day and qty is not None and rec_qty == qty and (px is None or rec_px == px):
            return 'suspected', f'缺少可靠成交号；同日同方向同数量/价格已存在记录，请人工确认是否为重复录入。'
    return 'none', None
