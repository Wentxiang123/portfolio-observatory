"""Step 10.5 manual internal transfer pairing & cross-day in-transit accounting.

Invariants:
- Owner-isolated persistence in `db.Setting` (`internal_transfers:{owner}`).
- Only pairs `WITHDRAWAL` (from_account) and `DEPOSIT` (to_account) belonging to the same `owner`,
  same `currency`, and DIFFERENT accounts (`from_account_id != to_account_id`).
- Forbids double-pairing any active event across active pairs.
- Preserves original `Event` rows untouched; retracting either underlying `Event` automatically
  invalidates the pair (status -> `broken_side_retracted`) so the remaining side returns to pending.
- Cross-day in-transit adjustments apply ONLY when BOTH accounts are inside the queried scope.
  Single-account or single-side subtotals ALWAYS treat their leg as real inflow/outflow.
- Suspected unconfirmed internal transfers (same currency, cross-account, 0..5 days apart, matching
  amount within fee tolerance) are surfaced explicitly so merged net_flow / TWR / drawdown can pause
  while single-account results remain trustworthy.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from .. import db

BJ_TZ = ZoneInfo('Asia/Shanghai')
SUSPECTED_WINDOW_DAYS = 5


def _dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    s = str(raw).strip()
    if not s:
        return None
    try:
        v = Decimal(s)
    except InvalidOperation:
        return None
    return v if v.is_finite() else None


def _fmt_d(v: Decimal) -> str:
    if v == 0:
        return '0'
    s = format(v, 'f')
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return s or '0'


def _setting_key(owner: str) -> str:
    return f'internal_transfers:{owner}'


def load_transfer_pairs(session, owner: str) -> list[dict[str, Any]]:
    row = session.scalar(select(db.Setting).where(db.Setting.key == _setting_key(owner)))
    if row is None or not isinstance(row.value, dict):
        return []
    items = row.value.get('pairs')
    if not isinstance(items, list):
        return []
    return [dict(x) for x in items if isinstance(x, dict)]


def save_transfer_pairs(session, owner: str, pairs: list[dict[str, Any]]) -> None:
    key = _setting_key(owner)
    row = session.scalar(select(db.Setting).where(db.Setting.key == key))
    payload = {'pairs': pairs, 'updated_at': datetime.now(timezone.utc).isoformat()}
    if row is None:
        session.add(db.Setting(key=key, value=payload))
    else:
        row.value = payload


def list_transfer_pairs_with_liveness(session, owner: str, *, currency: str | None = None) -> list[dict[str, Any]]:
    """Return pairs enriched with live `Event.active` checks (auto-flagging broken sides)."""
    cur_filter = str(currency or '').strip().upper()
    pairs = load_transfer_pairs(session, owner)
    if not pairs:
        return []
    ev_ids = set()
    for p in pairs:
        if p.get('from_event_id'):
            ev_ids.add(str(p['from_event_id']))
        if p.get('to_event_id'):
            ev_ids.add(str(p['to_event_id']))
        if p.get('fee_event_id'):
            ev_ids.add(str(p['fee_event_id']))

    ev_map = {
        e.id: e
        for e in session.scalars(
            select(db.Event).where(db.Event.owner_id == owner, db.Event.id.in_(list(ev_ids)))
        )
    } if ev_ids else {}

    out: list[dict[str, Any]] = []
    for p in pairs:
        p_cur = str(p.get('currency') or '').strip().upper()
        if cur_filter and p_cur != cur_filter:
            continue
        rec = dict(p)
        if rec.get('status') == 'active':
            fe = ev_map.get(str(rec.get('from_event_id') or ''))
            te = ev_map.get(str(rec.get('to_event_id') or ''))
            fee_ev_id = str(rec.get('fee_event_id') or '')
            fee_ev = ev_map.get(fee_ev_id) if fee_ev_id else None
            if fe is None or fe.active != 1 or te is None or te.active != 1 or (fee_ev_id and (fee_ev is None or fee_ev.active != 1)):
                rec['effective_status'] = 'broken_side_retracted'
                rec['is_effective'] = False
            else:
                rec['effective_status'] = 'active'
                rec['is_effective'] = True
        else:
            rec['effective_status'] = str(rec.get('status') or 'retracted')
            rec['is_effective'] = False
        out.append(rec)
    return out


def _acquire_transfer_lock(session, owner: str) -> None:
    """Serialize concurrent pair/retract mutations per owner to prevent double-pairing."""
    try:
        session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {'k': _setting_key(owner)})
    except Exception:
        pass


def create_transfer_pair(
    session,
    owner: str,
    *,
    from_event_id: str,
    to_event_id: str,
    fee: str | Decimal | None = None,
    fee_event_id: str | None = None,
    note: str = '',
) -> dict[str, Any]:
    """Manually confirm an internal transfer pair between two accounts of the same owner."""
    _acquire_transfer_lock(session, owner)
    fid = str(from_event_id or '').strip()
    tid = str(to_event_id or '').strip()
    fe_id = str(fee_event_id or '').strip() or None
    if not fid or not tid or fid == tid:
        raise ValueError('必须选择不同的转出流水与转入流水。')

    from_ev = session.scalar(select(db.Event).where(db.Event.owner_id == owner, db.Event.id == fid, db.Event.active == 1))
    to_ev = session.scalar(select(db.Event).where(db.Event.owner_id == owner, db.Event.id == tid, db.Event.active == 1))
    if from_ev is None or to_ev is None:
        raise KeyError('未找到对应的有效转出或转入流水（或不属于当前用户）。')

    if from_ev.kind != 'WITHDRAWAL':
        raise ValueError(f'转出侧必须是 WITHDRAWAL 流水（当前为 {from_ev.kind}）。')
    if to_ev.kind != 'DEPOSIT':
        raise ValueError(f'转入侧必须是 DEPOSIT 流水（当前为 {to_ev.kind}）。')
    if from_ev.account_id == to_ev.account_id:
        raise ValueError('内部划转必须在同一用户的两个不同账户之间进行。')

    f_cur = str(from_ev.currency or '').strip().upper()
    t_cur = str(to_ev.currency or '').strip().upper()
    if not f_cur or f_cur != t_cur:
        raise ValueError(f'跨币种换汇暂不支持直接配对为同币种内部划转（{f_cur} vs {t_cur}）。')

    from_dt_bj = from_ev.occurred_at.astimezone(BJ_TZ)
    to_dt_bj = to_ev.occurred_at.astimezone(BJ_TZ)
    if to_dt_bj.date() < from_dt_bj.date():
        raise ValueError('转入到账日期不能早于转出日期。')

    from_amt = _dec(from_ev.quantity)
    to_amt = _dec(to_ev.quantity)
    if from_amt is None or to_amt is None or from_amt <= 0 or to_amt <= 0:
        raise ValueError('转出与转入金额必须为正数。')

    # Determine explicit fee & principal:
    # Case A: separate FEE event linked (`fee_event_id`): principal == to_amt == from_amt, fee == fee_ev.quantity
    # Case B: fee deducted in transit (from_amt = principal + fee, to_amt = principal): fee = from_amt - to_amt
    explicit_fee_ev: db.Event | None = None
    if fe_id:
        explicit_fee_ev = session.scalar(
            select(db.Event).where(db.Event.owner_id == owner, db.Event.id == fe_id, db.Event.active == 1)
        )
        if explicit_fee_ev is None or explicit_fee_ev.kind != 'FEE' or str(explicit_fee_ev.currency).upper() != f_cur:
            raise ValueError('指定的划转费用流水无效或币种不匹配。')
        fee_val = _dec(explicit_fee_ev.quantity) or Decimal(0)
        if abs(from_amt - to_amt) > Decimal('0.02'):
            raise ValueError('关联独立费用流水时，转出本金与转入本金须一致。')
        principal = to_amt
    else:
        fee_in = _dec(fee) if fee is not None else None
        implied_fee = from_amt - to_amt
        if implied_fee < -Decimal('0.02'):
            raise ValueError(f'转入金额（{to_amt}）大于转出金额（{from_amt}），无法确认为同币种内部划转。')
        if fee_in is not None:
            if fee_in < 0:
                raise ValueError('划转费用不能为负数。')
            if abs(implied_fee - fee_in) > Decimal('0.02'):
                raise ValueError(f'填写的费用（{fee_in}）与转出减转入差额（{implied_fee}）不一致。')
            fee_val = fee_in
        else:
            fee_val = max(Decimal(0), implied_fee)
        principal = to_amt

    # Forbid double-pairing any event currently used in an effective active pair!
    existing = list_transfer_pairs_with_liveness(session, owner)
    used_ev_ids: set[str] = set()
    for p in existing:
        if p.get('is_effective'):
            used_ev_ids.add(str(p.get('from_event_id') or ''))
            used_ev_ids.add(str(p.get('to_event_id') or ''))
            if p.get('fee_event_id'):
                used_ev_ids.add(str(p['fee_event_id']))
    if fid in used_ev_ids or tid in used_ev_ids or (fe_id and fe_id in used_ev_ids):
        raise ValueError('所选转出/转入或费用流水已参与其他有效内部划转配对，禁止重复配对。')

    pair_id = str(uuid4())
    new_pair = {
        'pair_id': pair_id,
        'owner_id': owner,
        'currency': f_cur,
        'from_account_id': from_ev.account_id,
        'from_event_id': from_ev.id,
        'from_date_bj': from_dt_bj.date().isoformat(),
        'from_amount': _fmt_d(from_amt),
        'to_account_id': to_ev.account_id,
        'to_event_id': to_ev.id,
        'to_date_bj': to_dt_bj.date().isoformat(),
        'to_amount': _fmt_d(to_amt),
        'principal': _fmt_d(principal),
        'fee': _fmt_d(fee_val),
        'fee_event_id': fe_id,
        'fee_deducted_from_withdrawal': bool(not fe_id and fee_val > 0),
        'note': str(note or '').strip()[:240],
        'status': 'active',
        'created_at': datetime.now(timezone.utc).isoformat(),
        'retracted_at': None,
    }
    raw_pairs = load_transfer_pairs(session, owner)
    raw_pairs.append(new_pair)
    save_transfer_pairs(session, owner, raw_pairs)
    return {**new_pair, 'effective_status': 'active', 'is_effective': True}


def retract_transfer_pair(session, owner: str, pair_id: str) -> dict[str, Any]:
    _acquire_transfer_lock(session, owner)
    raw_pairs = load_transfer_pairs(session, owner)
    target: dict[str, Any] | None = None
    for p in raw_pairs:
        if str(p.get('pair_id') or '') == pair_id:
            target = p
            break
    if target is None:
        raise KeyError('未找到该内部划转配对记录。')
    if target.get('status') == 'retracted':
        return {**target, 'effective_status': 'retracted', 'is_effective': False}
    target['status'] = 'retracted'
    target['retracted_at'] = datetime.now(timezone.utc).isoformat()
    save_transfer_pairs(session, owner, raw_pairs)
    return {**target, 'effective_status': 'retracted', 'is_effective': False}


def detect_suspected_transfers(
    session,
    owner: str,
    account_ids: set[str],
    currency: str,
    date_from: date,
    date_to: date,
) -> list[dict[str, Any]]:
    """Detect unconfirmed cross-account same-currency WITHDRAWAL -> DEPOSIT pairs in `[date_from - 5d, date_to]`."""
    if len(account_ids) < 2:
        return []
    cur = currency.strip().upper()
    active_pairs = [p for p in list_transfer_pairs_with_liveness(session, owner, currency=cur) if p.get('is_effective')]
    paired_ids: set[str] = set()
    for p in active_pairs:
        paired_ids.add(str(p.get('from_event_id') or ''))
        paired_ids.add(str(p.get('to_event_id') or ''))

    lookback_start = date_from - timedelta(days=SUSPECTED_WINDOW_DAYS)
    evs = list(
        session.scalars(
            select(db.Event).where(
                db.Event.owner_id == owner,
                db.Event.account_id.in_(list(account_ids)),
                db.Event.currency == cur,
                db.Event.active == 1,
                db.Event.kind.in_(['WITHDRAWAL', 'DEPOSIT']),
            )
        )
    )
    withdrawals: list[tuple[date, db.Event, Decimal]] = []
    deposits: list[tuple[date, db.Event, Decimal]] = []
    for e in evs:
        if e.id in paired_ids:
            continue
        d_bj = e.occurred_at.astimezone(BJ_TZ).date()
        if d_bj < lookback_start or d_bj > date_to:
            continue
        amt = _dec(e.quantity)
        if amt is None or amt <= 0:
            continue
        if e.kind == 'WITHDRAWAL':
            withdrawals.append((d_bj, e, amt))
        else:
            deposits.append((d_bj, e, amt))

    suspected: list[dict[str, Any]] = []
    for wd, w_ev, w_amt in withdrawals:
        for dd, d_ev, d_amt in deposits:
            if w_ev.account_id == d_ev.account_id:
                continue
            delta_days = (dd - wd).days
            if delta_days < 0 or delta_days > SUSPECTED_WINDOW_DAYS:
                continue
            # Must affect the queried window `[date_from, date_to]`
            if dd < date_from and wd < date_from:
                continue
            diff = w_amt - d_amt
            max_fee_tol = max(Decimal('50'), w_amt * Decimal('0.02'))
            if Decimal('-0.02') <= diff <= max_fee_tol:
                suspected.append({
                    'from_account_id': w_ev.account_id,
                    'from_event_id': w_ev.id,
                    'from_date_bj': wd.isoformat(),
                    'from_amount': _fmt_d(w_amt),
                    'to_account_id': d_ev.account_id,
                    'to_event_id': d_ev.id,
                    'to_date_bj': dd.isoformat(),
                    'to_amount': _fmt_d(d_amt),
                    'implied_fee': _fmt_d(max(Decimal(0), diff)),
                    'currency': cur,
                    'reason': '同币种跨账户近距转出与转入金额接近，疑似内部划转但尚未人工确认。',
                })
    return suspected


def compute_in_transit_adjustments(
    pairs: list[dict[str, Any]],
    *,
    scope_account_ids: set[str],
    currency: str,
    date_from: date,
    date_to: date,
) -> dict[date, dict[str, Decimal]]:
    """Compute per-day merged adjustments for effective pairs where BOTH accounts are in `scope_account_ids`.

    Returns `{day: {'opening_in_transit', 'closing_in_transit', 'net_flow_adj', 'fee_adj'}}`.
    - On withdrawal day `D1`:
      - Raw sum of accounts has `net_flow -= from_amount`, `closing_total -= from_amount`.
      - With internal transfer: `principal` moves into `in_transit` (NOT external outflow!), while
        `fee` (if deducted from withdrawal, i.e. `from_amount = principal + fee`) is a real cost (NOT external outflow!).
      - Therefore `net_flow_adj += from_amount` (cancels the full withdrawal from external net_flow:
        external net_flow becomes 0, and `closing_total` with `in_transit += principal` drops only by `fee`,
        so `net_pnl = closing - opening - net_flow = -fee`!).
      - If `fee` was recorded as a separate `FEE` event (`fee_event_id` set), `from_amount == principal`,
        the separate `FEE` event already reduced `closing_total` by `fee` with `net_flow = 0`, so `net_flow_adj += principal`
        and `net_pnl = -fee` (counted EXACTLY ONCE!).
    - On intermediate days `D1 < d < D2`:
      - `opening_in_transit += principal`, `closing_in_transit += principal`, `net_flow_adj += 0`, `net_pnl` unchanged!
    - On arrival day `D2`:
      - If `D2 > D1`: `opening_in_transit += principal`, `closing_in_transit += 0`.
      - Raw sum of accounts has `net_flow += to_amount` (`principal`), `closing_total += principal`.
      - `net_flow_adj -= principal` (cancels deposit from external net_flow).
      - Result on `D2`: `opening_total` includes `opening_in_transit (+principal)`, `closing_total` includes
        account B cash `(+principal)` and `closing_in_transit (0)` -> `closing - opening - net_flow = 0`!
    """
    cur = currency.strip().upper()
    adj: dict[date, dict[str, Decimal]] = defaultdict(
        lambda: {
            'opening_in_transit': Decimal(0),
            'closing_in_transit': Decimal(0),
            'net_flow_adj': Decimal(0),
            'fee_adj': Decimal(0),
        }
    )
    if len(scope_account_ids) < 2 or date_to < date_from:
        return adj

    for p in pairs:
        if not p.get('is_effective'):
            continue
        if str(p.get('currency') or '').strip().upper() != cur:
            continue
        fa = str(p.get('from_account_id') or '')
        ta = str(p.get('to_account_id') or '')
        if fa not in scope_account_ids or ta not in scope_account_ids:
            continue
        try:
            d1 = date.fromisoformat(str(p['from_date_bj'])[:10])
            d2 = date.fromisoformat(str(p['to_date_bj'])[:10])
        except Exception:
            continue
        principal = _dec(p.get('principal')) or Decimal(0)
        from_amt = _dec(p.get('from_amount')) or principal
        fee_val = _dec(p.get('fee')) or Decimal(0)
        fee_from_wd = bool(p.get('fee_deducted_from_withdrawal'))

        cur_d = date_from
        while cur_d <= date_to:
            slot = adj[cur_d]
            if d1 < cur_d <= d2:
                slot['opening_in_transit'] += principal
            if d1 <= cur_d < d2:
                slot['closing_in_transit'] += principal
            if cur_d == d1:
                slot['net_flow_adj'] += from_amt
                if fee_from_wd and fee_val > 0:
                    slot['fee_adj'] += fee_val
            if cur_d == d2:
                slot['net_flow_adj'] -= principal
            cur_d += timedelta(days=1)

    return adj
