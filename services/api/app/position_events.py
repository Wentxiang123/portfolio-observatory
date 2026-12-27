"""Structured position add/reduce actions (with exact trade time & cash linkage) and DCA plans."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from .db import ManualSnapshot, Setting, Session, now, uid
from .manual_holdings import (
    AssetCode,
    CurrencyCode,
    Nonnegative,
    Positive,
    cash_key,
    decimal_text,
    latest_snapshots,
    source_free_discriminator,
    unassigned_account_id,
)
from . import market_sessions
from .news_desk import require_active_owner

router = APIRouter()

BJ_TZ = ZoneInfo('Asia/Shanghai')
POS_ACTIONS_PREFIX = 'pos_actions:'
DCA_PLANS_PREFIX = 'dca_plans:'
DCA_EXECS_PREFIX = 'dca_execs:'

ActionType = Literal[
    'buy_external',        # 外部资金加仓 (F > 0, 现金不变)
    'buy_cash',            # 组合内现金加仓 (F = 0, 扣减现金)
    'sell_cash',           # 减仓转回组合内现金 (F = 0, 增加现金)
    'sell_withdraw',       # 减仓并提现转出 (F < 0, 现金不变)
    'baseline_correction', # 首次建基线 / 录入纠错 (F = 0, 不计收益)
]

SettlementStatus = Literal['settled', 'in_transit']


def _d(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool) or val == '':
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _upsert_setting(session, key: str, value: dict[str, Any]) -> None:
    stmt = (
        pg_insert(Setting)
        .values(key=key, value=value)
        .on_conflict_do_update(index_elements=[Setting.key], set_={'value': value})
    )
    session.execute(stmt)


def _actions_key(owner: str) -> str:
    return f'{POS_ACTIONS_PREFIX}{owner}'


def _plans_key(owner: str) -> str:
    return f'{DCA_PLANS_PREFIX}{owner}'


def _execs_key(owner: str) -> str:
    return f'{DCA_EXECS_PREFIX}{owner}'


def load_position_actions(session, owner: str) -> list[dict[str, Any]]:
    row = session.get(Setting, _actions_key(owner))
    if not row or not isinstance(row.value, dict):
        return []
    items = row.value.get('items')
    return list(items) if isinstance(items, list) else []


def save_position_actions(session, owner: str, items: list[dict[str, Any]]) -> None:
    _upsert_setting(session, _actions_key(owner), {'items': items, 'updated_at': now().isoformat()})
    from . import v3_relational as _v3r
    _v3r.sync_pos_actions_v3(session, owner, items)


def load_dca_plans(session, owner: str) -> list[dict[str, Any]]:
    row = session.get(Setting, _plans_key(owner))
    if not row or not isinstance(row.value, dict):
        return []
    items = row.value.get('items')
    return list(items) if isinstance(items, list) else []


def save_dca_plans(session, owner: str, items: list[dict[str, Any]]) -> None:
    _upsert_setting(session, _plans_key(owner), {'items': items, 'updated_at': now().isoformat()})
    from . import v3_relational as _v3r
    _v3r.sync_dca_plans_v3(session, owner, items)


def load_dca_execs(session, owner: str) -> list[dict[str, Any]]:
    row = session.get(Setting, _execs_key(owner))
    if not row or not isinstance(row.value, dict):
        return []
    items = row.value.get('items')
    return list(items) if isinstance(items, list) else []


def save_dca_execs(session, owner: str, items: list[dict[str, Any]]) -> None:
    _upsert_setting(session, _execs_key(owner), {'items': items, 'updated_at': now().isoformat()})
    from . import v3_relational as _v3r
    _v3r.sync_dca_execs_v3(session, owner, items)


def is_market_trading_day(market: str, d: date) -> bool:
    return market_sessions.is_trading_day(market, d)


def next_trading_day(market: str, d: date, *, inclusive: bool = True) -> date:
    cur = d if inclusive else (d + timedelta(days=1))
    for _ in range(30):
        if is_market_trading_day(market, cur):
            return cur
        cur += timedelta(days=1)
    return cur


def compute_fund_cn_nav_date(occurred_at: datetime) -> date:
    """CN mutual fund 15:00 Beijing Time cutoff: before 15:00 -> T (or next trading day), >=15:00 -> T+1 trading day."""
    bj = occurred_at.astimezone(BJ_TZ)
    base_day = bj.date()
    if not is_market_trading_day('FUND_CN', base_day):
        return next_trading_day('FUND_CN', base_day, inclusive=False)
    if bj.hour >= 15:
        return next_trading_day('FUND_CN', base_day, inclusive=False)
    return base_day


def _adjust_manual_cash(session, currency: str, delta: Decimal) -> Decimal:
    """Adjust owner's manual cash balance by `delta` and return new balance."""
    if delta == 0:
        row = session.get(Setting, cash_key())
        cur_val = _d((row.value or {}).get(currency)) if row and isinstance(row.value, dict) else None
        return cur_val or Decimal(0)

    ck = cash_key()
    row = session.get(Setting, ck)
    balances = dict(row.value) if row and isinstance(row.value, dict) else {}
    current = _d(balances.get(currency))
    if current is None:
        # Seed from current ledger cash if manual cash wasn't set yet
        from .main import snapshot
        port = snapshot(session, 'all')
        ledger_cash = Decimal(0)
        for g in (port.get('groups') or [port]):
            if str(g.get('currency') or '').upper() == currency:
                ledger_cash += _d(g.get('cash')) or Decimal(0)
        current = ledger_cash
    updated = max(Decimal(0), current + delta)
    balances[currency] = decimal_text(updated)
    _upsert_setting(session, ck, balances)
    from . import v3_relational as _v3r
    _v3r.sync_cash_balance_v3(session, ck[len('portfolio_cash:'):], currency, updated)
    return updated


class PositionActionInput(BaseModel):
    account_id: str | None = Field(default=None, max_length=36)
    asset_key: str = Field(default='', max_length=160)
    currency: CurrencyCode
    symbol: AssetCode
    asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] = 'other'
    market: str = Field(default='', max_length=30)
    market_symbol: str = Field(default='', max_length=60)
    action_type: ActionType
    occurred_at: AwareDatetime
    quantity: Nonnegative | None = None
    price: Positive | None = None
    amount: Nonnegative | None = None
    fee: Nonnegative = Decimal('0')
    note: str = Field(default='', max_length=300)
    intent_tag: str = Field(default='', max_length=32)
    dca_plan_id: str | None = None
    dca_execution_id: str | None = None
    is_estimated_fill: bool = False
    settlement_status: SettlementStatus = 'settled'
    effective_nav_date: str | None = Field(default=None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    deducted_at: AwareDatetime | None = None
    settled_at: AwareDatetime | None = None


class PositionActionSettleInput(BaseModel):
    quantity: Positive | None = None
    price: Positive | None = None
    amount: Positive | None = None
    fee: Nonnegative | None = None
    settled_at: AwareDatetime | None = None
    note: str = Field(default='', max_length=300)


def _resolve_trade_triple(
    quantity: Decimal | None,
    price: Decimal | None,
    amount: Decimal | None,
) -> tuple[Decimal, Decimal, Decimal]:
    """Resolve any 2 of (quantity, price, amount) into all 3 positive/non-negative decimals."""
    with localcontext() as ctx:
        ctx.prec = 48
        if quantity is not None and price is not None and amount is not None:
            return quantity, price, amount
        if quantity is not None and price is not None:
            return quantity, price, (quantity * price).quantize(Decimal('0.00000001'))
        if amount is not None and price is not None and price > 0:
            q = (amount / price).quantize(Decimal('0.00000001'))
            return q, price, amount
        if amount is not None and quantity is not None and quantity > 0:
            p = (amount / quantity).quantize(Decimal('0.00000001'))
            return quantity, p, amount
    raise HTTPException(422, '请至少填写「数量、成交价、成交金额」中的任意两项。')


def record_position_action(
    session,
    owner: str,
    body: PositionActionInput,
    *,
    extra_meta: dict[str, Any] | None = None,
    skip_cash_adjustment: bool = False,
) -> dict[str, Any]:
    """Record a structured add/reduce/correction action (settled or in_transit), updating snapshot & cash atomically."""
    from .analytics.backfill import acquire_owner_input_lock

    acquire_owner_input_lock(session, owner)
    fee = body.fee or Decimal(0)
    cur = body.currency.upper()
    sym = body.symbol.upper()
    mkt = (body.market or '').strip().upper()
    msym = (body.market_symbol or '').strip().upper()
    settlement_status: SettlementStatus = body.settlement_status

    is_buy = body.action_type in {'buy_external', 'buy_cash'}
    is_sell = body.action_type in {'sell_cash', 'sell_withdraw'}
    is_in_transit = settlement_status == 'in_transit'

    qty: Decimal | None
    price: Decimal | None
    amount: Decimal | None
    if is_in_transit and is_buy:
        if body.amount is None or body.amount <= 0:
            raise HTTPException(422, '在途申购/定投扣款记录必须填写大于 0 的扣款金额。')
        qty = body.quantity
        price = body.price
        amount = body.amount
    elif is_in_transit and is_sell:
        if body.quantity is None or body.quantity <= 0:
            raise HTTPException(422, '在途赎回记录必须填写大于 0 的赎回份额。')
        if body.price is not None or body.amount is not None:
            qty, price, amount = _resolve_trade_triple(body.quantity, body.price, body.amount)
        else:
            qty, price, amount = body.quantity, None, None
    else:
        qty, price, amount = _resolve_trade_triple(body.quantity, body.price, body.amount)

    # Locate target manual snapshot (existing or unassigned slot)
    snaps = latest_snapshots(session)
    target_account_id = body.account_id
    prev_snap: ManualSnapshot | None = None
    if target_account_id:
        prev_snap = snaps.get((target_account_id, sym))
    else:
        # Match existing active manual snapshot for same currency + symbol
        candidates = [
            s for (aid, s_sym), s in snaps.items()
            if s_sym == sym and not s.archived and (aid.startswith(f'unassigned:{cur}') or (mkt and s.market == mkt))
        ]
        if len(candidates) == 1:
            prev_snap = candidates[0]
            target_account_id = prev_snap.account_id
        elif len(candidates) > 1:
            narrowed = [
                s for s in candidates
                if (mkt and s.market == mkt) or (body.asset_type != 'other' and s.asset_type == body.asset_type)
            ]
            if len(narrowed) == 1:
                prev_snap = narrowed[0]
                target_account_id = prev_snap.account_id
            else:
                disc = source_free_discriminator(body.asset_type, mkt, msym, sym, cur)
                target_account_id = unassigned_account_id(cur, disc)
                prev_snap = snaps.get((target_account_id, sym))
        else:
            disc = source_free_discriminator(body.asset_type, mkt, msym, sym, cur)
            target_account_id = unassigned_account_id(cur, disc)
            prev_snap = snaps.get((target_account_id, sym))

    eff_asset_type = prev_snap.asset_type if (prev_snap and body.asset_type == 'other') else body.asset_type
    eff_market = prev_snap.market if (prev_snap and not mkt) else mkt
    eff_msym = prev_snap.market_symbol if (prev_snap and not msym) else msym

    today_bj = now().astimezone(BJ_TZ).date()
    occ_bj = body.occurred_at.astimezone(BJ_TZ)
    ded_dt = (body.deducted_at or body.occurred_at).astimezone(BJ_TZ) if is_buy else None
    set_dt = None if is_in_transit else (body.settled_at or body.occurred_at).astimezone(BJ_TZ)

    if body.effective_nav_date:
        nav_date_str: str | None = body.effective_nav_date
    elif eff_market == 'FUND_CN':
        nav_date_str = compute_fund_cn_nav_date(body.occurred_at).isoformat()
    else:
        nav_date_str = None
    eff_nav_d = date.fromisoformat(nav_date_str) if nav_date_str else occ_bj.date()

    # Chronological & future-date guards
    if is_in_transit:
        if occ_bj.date() > today_bj:
            raise HTTPException(422, '在途记录的发生日期不能晚于今日。')
        if is_buy and ded_dt is not None:
            if ded_dt.date() > today_bj:
                raise HTTPException(422, '扣款日期不能晚于今日。')
            if eff_nav_d < ded_dt.date():
                raise HTTPException(422, f'生效净值日（{eff_nav_d.isoformat()}）不能早于扣款日期（{ded_dt.date().isoformat()}）。')
        if is_sell:
            if eff_nav_d < occ_bj.date():
                raise HTTPException(422, f'赎回生效净值日（{eff_nav_d.isoformat()}）不能早于提交日期（{occ_bj.date().isoformat()}）。')
            if eff_nav_d > today_bj:
                raise HTTPException(
                    422,
                    f'赎回生效净值日（{eff_nav_d.isoformat()}）在未来交易日，不能提前扣减持仓或生成应收，请在生效交易日及之后提交。',
                )
    else:
        if set_dt is not None and set_dt < occ_bj:
            raise HTTPException(422, '结算/到账时间不能早于发生时间。')
        if ded_dt is not None and set_dt is not None and set_dt < ded_dt:
            raise HTTPException(422, '结算/到账时间不能早于扣款时间。')
        if is_sell and eff_market == 'FUND_CN' and eff_nav_d > today_bj:
            raise HTTPException(
                422,
                f'赎回生效净值日（{eff_nav_d.isoformat()}）在未来交易日，不能提前扣减持仓。',
            )

    old_qty_raw = _d(prev_snap.quantity) if prev_snap else None
    old_qty = old_qty_raw or Decimal(0)
    old_cost = _d(prev_snap.cost) if prev_snap else Decimal(0)
    old_cost = old_cost or Decimal(0)
    old_val = _d(prev_snap.value) if prev_snap else Decimal(0)
    old_val = old_val or Decimal(0)

    cash_delta = Decimal(0)
    external_flow = Decimal(0)
    realized_pnl: Decimal | None = None
    receivable_amount: Decimal | None = None
    new_qty = old_qty
    new_cost = old_cost
    new_val = old_val
    archived = bool(prev_snap.archived) if prev_snap else False
    create_snapshot = True

    with localcontext() as ctx:
        ctx.prec = 48
        if is_buy and is_in_transit:
            # Deducted but unconfirmed: retain principal in in-transit asset, NEVER increase holding shares yet!
            total_outlay = (amount or Decimal(0)) + fee
            create_snapshot = False
            if body.action_type == 'buy_external':
                external_flow = total_outlay
            else:
                cash_delta = -total_outlay
        elif is_buy:
            assert qty is not None and price is not None and amount is not None
            total_outlay = amount + fee
            new_qty = old_qty + qty
            new_cost = old_cost + total_outlay
            new_val = (new_qty * price).quantize(Decimal('0.00000001'))
            archived = False
            if body.action_type == 'buy_external':
                external_flow = total_outlay
            else:
                cash_delta = -total_outlay
        elif is_sell and is_in_transit:
            # Redemption submitted / effective: strictly require known positive position; never fabricate receivable from 0/unknown!
            assert qty is not None
            if prev_snap is None or prev_snap.archived:
                raise HTTPException(422, '当前无有效持仓，不能发起在途赎回。')
            if old_qty_raw is None or old_qty <= 0:
                raise HTTPException(422, '当前持仓份额未知或为 0，不能发起在途赎回，请先补填持仓份额。')
            if qty > old_qty + Decimal('0.000001'):
                raise HTTPException(422, f'赎回份额 ({decimal_text(qty)}) 超过当前持仓份额 ({decimal_text(old_qty)})。')
            sell_qty = min(qty, old_qty)
            net_proceeds = max(Decimal(0), amount - fee) if amount is not None else None
            receivable_amount = net_proceeds
            if old_cost > 0:
                avg_cost = old_cost / old_qty
                cost_reduced = avg_cost * sell_qty
                if net_proceeds is not None:
                    realized_pnl = (net_proceeds - cost_reduced).quantize(Decimal('0.00000001'))
                new_cost = max(Decimal(0), old_cost - cost_reduced)
            elif amount is not None:
                new_cost = max(Decimal(0), old_cost - amount)
            new_qty = max(Decimal(0), old_qty - sell_qty)
            if price is not None:
                new_val = (new_qty * price).quantize(Decimal('0.00000001'))
            else:
                new_val = (old_val * new_qty / old_qty).quantize(Decimal('0.00000001'))
            archived = new_qty == 0
            # Cash / external withdrawal NOT booked yet while in-transit (will book once on arrival/settle!)
            cash_delta = Decimal(0)
            external_flow = Decimal(0)
        elif is_sell:
            assert qty is not None and price is not None and amount is not None
            if old_qty > 0 and qty > old_qty + Decimal('0.000001'):
                raise HTTPException(422, f'减仓数量 ({decimal_text(qty)}) 超过当前持仓数量 ({decimal_text(old_qty)})。')
            sell_qty = min(qty, old_qty) if old_qty > 0 else qty
            net_proceeds = max(Decimal(0), amount - fee)
            if old_qty > 0 and old_cost > 0:
                avg_cost = old_cost / old_qty
                cost_reduced = avg_cost * sell_qty
                realized_pnl = (net_proceeds - cost_reduced).quantize(Decimal('0.00000001'))
                new_cost = max(Decimal(0), old_cost - cost_reduced)
            else:
                new_cost = max(Decimal(0), old_cost - amount)
            new_qty = max(Decimal(0), old_qty - sell_qty)
            new_val = (new_qty * price).quantize(Decimal('0.00000001'))
            archived = new_qty == 0
            if body.action_type == 'sell_cash':
                cash_delta = net_proceeds
            else:
                external_flow = -net_proceeds
        else:
            # baseline_correction: set exact baseline without generating external flow or PnL
            assert qty is not None and price is not None and amount is not None
            new_qty = qty
            new_cost = amount + fee
            new_val = (new_qty * price).quantize(Decimal('0.00000001'))
            archived = False

    new_profit = (new_val - new_cost) if (new_cost is not None and not archived) else Decimal(0)

    snap_row: ManualSnapshot | None = None
    if create_snapshot:
        snap_created_at = now()
        if prev_snap is not None and prev_snap.created_at is not None:
            min_next = prev_snap.created_at + timedelta(microseconds=1000)
            if snap_created_at <= min_next:
                snap_created_at = min_next

        snap_row = ManualSnapshot(
            account_id=target_account_id,
            symbol=sym,
            value=new_val,
            profit=new_profit,
            cost=new_cost,
            quantity=new_qty,
            profit_kind='holding',
            asset_type=eff_asset_type,
            market=eff_market,
            market_symbol=eff_msym,
            note=body.note or f'仓位变动：{body.action_type}',
            source_choice=prev_snap.source_choice if prev_snap else None,
            archived=archived,
            as_of=body.occurred_at.astimezone(timezone.utc),
            created_at=snap_created_at,
        )
        session.add(snap_row)
        session.flush()
        from . import v3_relational as _v3r
        _v3r.sync_position_baseline_v3(session, snap_row, currency=cur)

    new_cash: Decimal | None = None
    if cash_delta != 0 and not skip_cash_adjustment:
        new_cash = _adjust_manual_cash(session, cur, cash_delta)

    action_id = uid()
    action_doc: dict[str, Any] = {
        'id': action_id,
        'account_id': target_account_id,
        'asset_key': body.asset_key,
        'currency': cur,
        'symbol': sym,
        'asset_type': eff_asset_type,
        'market': eff_market,
        'market_symbol': eff_msym,
        'action_type': body.action_type,
        'settlement_status': settlement_status,
        'occurred_at': body.occurred_at.astimezone(BJ_TZ).isoformat(),
        'deducted_at': ded_dt.isoformat() if ded_dt is not None else None,
        'settled_at': set_dt.isoformat() if set_dt is not None else None,
        'nav_date': nav_date_str,
        'effective_nav_date': nav_date_str,
        'quantity': decimal_text(qty) if qty is not None else None,
        'price': decimal_text(price) if price is not None else None,
        'amount': decimal_text(amount) if amount is not None else None,
        'fee': decimal_text(fee),
        'cash_delta': decimal_text(Decimal(0) if skip_cash_adjustment else cash_delta),
        'external_flow': decimal_text(external_flow),
        'receivable_amount': decimal_text(receivable_amount) if receivable_amount is not None else None,
        'realized_pnl': decimal_text(realized_pnl) if realized_pnl is not None else None,
        'prev_snapshot_id': prev_snap.id if prev_snap else None,
        'snapshot_id': snap_row.id if snap_row is not None else None,
        'prev_state': {
            'quantity': decimal_text(old_qty),
            'cost': decimal_text(old_cost),
            'value': decimal_text(old_val),
            'archived': bool(prev_snap.archived) if prev_snap else False,
        },
        'new_state': {
            'quantity': decimal_text(new_qty),
            'cost': decimal_text(new_cost),
            'value': decimal_text(new_val),
            'archived': archived,
            'cash': decimal_text(new_cash) if new_cash is not None else None,
        },
        'dca_plan_id': body.dca_plan_id,
        'dca_execution_id': body.dca_execution_id,
        'is_estimated_fill': bool(body.is_estimated_fill),
        'already_deducted': bool(is_buy and (is_in_transit or skip_cash_adjustment)),
        'intent_tag': (body.intent_tag or '').strip() or ('dca' if body.dca_plan_id else ''),
        'note': body.note,
        'reverted': False,
        'created_at': now().isoformat(),
    }
    if extra_meta:
        action_doc.update(extra_meta)

    actions = load_position_actions(session, owner)
    actions.append(action_doc)
    save_position_actions(session, owner, actions)
    if not action_doc.get('record_only'):
        from .analytics.backfill import try_record_recalc_invalidation

        try_record_recalc_invalidation(
            session,
            owner,
            cur,
            min(occ_bj.date(), eff_nav_d),
            'position_action_record',
        )
    return action_doc


def settle_position_action(
    session,
    owner: str,
    action_id: str,
    body: PositionActionSettleInput | None = None,
) -> dict[str, Any]:
    """Settle an `in_transit` subscription (confirm shares) or redemption (confirm proceeds arrival) without double-counting."""
    from .analytics.backfill import acquire_owner_input_lock

    acquire_owner_input_lock(session, owner)
    req = body or PositionActionSettleInput()
    actions = load_position_actions(session, owner)
    act = next((a for a in actions if a.get('id') == action_id), None)
    if act is None:
        raise HTTPException(404, '未找到对应的仓位变动记录。')
    if act.get('reverted'):
        raise HTTPException(422, '已撤销的记录不能确认结算。')
    if (act.get('settlement_status') or 'settled') == 'settled':
        return act

    cur = str(act.get('currency') or '').upper()
    sym = str(act.get('symbol') or '').upper()
    at = act.get('action_type')
    today_bj = now().astimezone(BJ_TZ).date()
    settled_dt = (req.settled_at or now()).astimezone(BJ_TZ)
    fee = req.fee if req.fee is not None else (_d(act.get('fee')) or Decimal(0))

    if settled_dt.date() > today_bj:
        raise HTTPException(422, '结算/到账日期不能晚于今日。')
    occ_raw = act.get('occurred_at')
    if occ_raw:
        try:
            occ_dt = datetime.fromisoformat(str(occ_raw).replace('Z', '+00:00')).astimezone(BJ_TZ)
            if settled_dt < occ_dt:
                raise HTTPException(422, '结算/到账时间不能早于原记录发生时间。')
        except ValueError:
            pass
    ded_raw = act.get('deducted_at')
    if ded_raw:
        try:
            ded_dt_chk = datetime.fromisoformat(str(ded_raw).replace('Z', '+00:00')).astimezone(BJ_TZ)
            if settled_dt < ded_dt_chk:
                raise HTTPException(422, '结算/确认时间不能早于扣款时间。')
        except ValueError:
            pass
    eff_nav_raw = act.get('effective_nav_date') or act.get('nav_date')
    if at in {'sell_cash', 'sell_withdraw'} and eff_nav_raw:
        try:
            if settled_dt.date() < date.fromisoformat(str(eff_nav_raw)):
                raise HTTPException(422, f'赎回到账日期不能早于赎回生效净值日（{eff_nav_raw}）。')
        except ValueError:
            pass

    if at in {'buy_external', 'buy_cash'}:
        raw_amt = req.amount if req.amount is not None else _d(act.get('amount'))
        raw_qty = req.quantity if req.quantity is not None else _d(act.get('quantity'))
        raw_px = req.price if req.price is not None else _d(act.get('price'))
        qty, price, amount = _resolve_trade_triple(raw_qty, raw_px, raw_amt)

        old_outlay = (_d(act.get('amount')) or Decimal(0)) + (_d(act.get('fee')) or Decimal(0))
        new_outlay = amount + fee
        outlay_diff = new_outlay - old_outlay

        # Update manual snapshot shares now that subscription is confirmed
        snaps = latest_snapshots(session)
        target_account_id = act['account_id']
        prev_snap = snaps.get((target_account_id, sym))
        old_qty = (_d(prev_snap.quantity) if prev_snap else Decimal(0)) or Decimal(0)
        old_cost = (_d(prev_snap.cost) if prev_snap else Decimal(0)) or Decimal(0)
        new_qty = old_qty + qty
        new_cost = old_cost + new_outlay
        with localcontext() as ctx:
            ctx.prec = 48
            new_val = (new_qty * price).quantize(Decimal('0.00000001'))
        new_profit = new_val - new_cost

        snap_created_at = now()
        if prev_snap is not None and prev_snap.created_at is not None and snap_created_at <= prev_snap.created_at:
            snap_created_at = prev_snap.created_at + timedelta(microseconds=1000)

        # Anchor snapshot as_of to effective_nav_date 15:00 for FUND_CN so historical/next-day lookups stay exact
        eff_nav_str = act.get('effective_nav_date') or act.get('nav_date')
        if act.get('market') == 'FUND_CN' and eff_nav_str:
            eff_d = date.fromisoformat(eff_nav_str)
            snap_as_of = datetime(eff_d.year, eff_d.month, eff_d.day, 15, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc)
        else:
            snap_as_of = settled_dt.astimezone(timezone.utc)

        snap_row = ManualSnapshot(
            account_id=target_account_id,
            symbol=sym,
            value=new_val,
            profit=new_profit,
            cost=new_cost,
            quantity=new_qty,
            profit_kind='holding',
            asset_type=act.get('asset_type') or 'other',
            market=act.get('market') or '',
            market_symbol=act.get('market_symbol') or '',
            note=req.note or act.get('note') or f'在途申购确认：{at}',
            source_choice=prev_snap.source_choice if prev_snap else None,
            archived=False,
            as_of=snap_as_of,
            created_at=snap_created_at,
        )
        session.add(snap_row)
        session.flush()
        from . import v3_relational as _v3r
        _v3r.sync_position_baseline_v3(session, snap_row, currency=cur)

        # NEVER deduct cash twice or duplicate external inflow! Only adjust delta if confirmed outlay changed.
        if at == 'buy_cash' and outlay_diff != 0:
            _adjust_manual_cash(session, cur, -outlay_diff)
            act['cash_delta'] = decimal_text(-new_outlay)
        elif at == 'buy_external':
            act['external_flow'] = decimal_text(new_outlay)

        act['settlement_status'] = 'settled'
        act['settled_at'] = settled_dt.isoformat()
        act['quantity'] = decimal_text(qty)
        act['price'] = decimal_text(price)
        act['amount'] = decimal_text(amount)
        act['fee'] = decimal_text(fee)
        act['snapshot_id'] = snap_row.id
        act['prev_snapshot_id'] = prev_snap.id if prev_snap else None
        act['prev_state'] = {
            'quantity': decimal_text(old_qty),
            'cost': decimal_text(old_cost),
            'value': decimal_text((_d(prev_snap.value) if prev_snap else Decimal(0)) or Decimal(0)),
            'archived': bool(prev_snap.archived) if prev_snap else False,
        }
        act['new_state'] = {
            'quantity': decimal_text(new_qty),
            'cost': decimal_text(new_cost),
            'value': decimal_text(new_val),
            'archived': False,
            'cash': None,
        }
        if req.note:
            act['note'] = req.note
        save_position_actions(session, owner, actions)
        if not act.get('record_only'):
            from .analytics.backfill import _parse_iso_bj, try_record_recalc_invalidation

            cands: list[date] = [settled_dt.date()]
            for raw_d in (act.get('effective_nav_date'), act.get('nav_date'), act.get('occurred_at')):
                dt_c = _parse_iso_bj(raw_d)
                if dt_c is not None:
                    cands.append(dt_c.date())
            try_record_recalc_invalidation(session, owner, cur, min(cands), 'position_action_settle')
        return act

    if at in {'sell_cash', 'sell_withdraw'}:
        raw_qty = req.quantity if req.quantity is not None else _d(act.get('quantity'))
        raw_px = req.price if req.price is not None else _d(act.get('price'))
        raw_amt = req.amount if req.amount is not None else _d(act.get('amount'))
        qty, price, amount = _resolve_trade_triple(raw_qty, raw_px, raw_amt)
        net_proceeds = max(Decimal(0), amount - fee)

        new_cash: Decimal | None = None
        if at == 'sell_cash':
            new_cash = _adjust_manual_cash(session, cur, net_proceeds)
            act['cash_delta'] = decimal_text(net_proceeds)
            act['external_flow'] = '0'
        else:
            act['cash_delta'] = '0'
            act['external_flow'] = decimal_text(-net_proceeds)

        act['settlement_status'] = 'settled'
        act['settled_at'] = settled_dt.isoformat()
        act['quantity'] = decimal_text(qty)
        act['price'] = decimal_text(price)
        act['amount'] = decimal_text(amount)
        act['fee'] = decimal_text(fee)
        act['receivable_amount'] = '0'
        act['settled_proceeds'] = decimal_text(net_proceeds)
        if isinstance(act.get('new_state'), dict):
            act['new_state']['cash'] = decimal_text(new_cash) if new_cash is not None else None
        if req.note:
            act['note'] = req.note
        save_position_actions(session, owner, actions)
        if not act.get('record_only'):
            from .analytics.backfill import _parse_iso_bj, try_record_recalc_invalidation

            cands_s: list[date] = [settled_dt.date()]
            for raw_d in (act.get('effective_nav_date'), act.get('nav_date'), act.get('occurred_at')):
                dt_c = _parse_iso_bj(raw_d)
                if dt_c is not None:
                    cands_s.append(dt_c.date())
            try_record_recalc_invalidation(session, owner, cur, min(cands_s), 'position_action_settle')
        return act

    raise HTTPException(422, '该仓位变动类型不支持在途结算确认。')


def revert_position_action(session, owner: str, action_id: str) -> dict[str, Any]:
    from .analytics.backfill import acquire_owner_input_lock

    acquire_owner_input_lock(session, owner)
    actions = load_position_actions(session, owner)
    target = next((a for a in actions if a.get('id') == action_id), None)
    if target is None:
        raise HTTPException(404, '未找到对应的仓位变动记录。')
    if target.get('reverted'):
        return target

    if not target.get('record_only'):
        if target.get('snapshot_id') is not None:
            prev = target.get('prev_state') or {}
            snaps = latest_snapshots(session)
            cur_snap = snaps.get((target['account_id'], target['symbol']))
            rev_created = now()
            if cur_snap is not None and cur_snap.created_at is not None and rev_created <= cur_snap.created_at:
                rev_created = cur_snap.created_at + timedelta(microseconds=1000)
            snap_row = ManualSnapshot(
                account_id=target['account_id'],
                symbol=target['symbol'],
                value=_d(prev.get('value')) or Decimal(0),
                profit=(_d(prev.get('value')) or Decimal(0)) - (_d(prev.get('cost')) or Decimal(0)),
                cost=_d(prev.get('cost')) or Decimal(0),
                quantity=_d(prev.get('quantity')) or Decimal(0),
                profit_kind='holding',
                asset_type=target.get('asset_type') or 'other',
                market=target.get('market') or '',
                market_symbol=target.get('market_symbol') or '',
                note=f'撤销变动 {action_id[:8]}',
                source_choice=None,
                archived=bool(prev.get('archived', False)),
                as_of=now(),
                created_at=rev_created,
            )
            session.add(snap_row)
            session.flush()
            target['revert_snapshot_id'] = snap_row.id
            from . import v3_relational as _v3r
            _v3r.sync_position_baseline_v3(session, snap_row, currency=target.get('currency'))

        cd = _d(target.get('cash_delta')) or Decimal(0)
        if cd != 0:
            _adjust_manual_cash(session, target['currency'], -cd)

    target['reverted'] = True
    target['reverted_at'] = now().isoformat()
    save_position_actions(session, owner, actions)
    if not target.get('record_only') and target.get('currency'):
        from .analytics.backfill import _parse_iso_bj, try_record_recalc_invalidation

        cands_r: list[date] = []
        for raw_d in (target.get('effective_nav_date'), target.get('nav_date'), target.get('occurred_at')):
            dt_c = _parse_iso_bj(raw_d)
            if dt_c is not None:
                cands_r.append(dt_c.date())
        earliest_r = min(cands_r) if cands_r else now().astimezone(BJ_TZ).date()
        try_record_recalc_invalidation(
            session,
            owner,
            str(target['currency']),
            earliest_r,
            'position_action_revert',
        )
    return target


@router.post('/api/position-actions/batch/{batch_id}/revert')
def api_revert_position_action_batch(batch_id: str):
    owner = require_active_owner()
    reverted_count = 0
    with Session.begin() as s:
        from .ingestion.models import ImportCommitGroup
        from .ingestion.committer import CommitConflictError, retract_commit_group
        linked_grp = s.scalar(
            select(ImportCommitGroup).where(ImportCommitGroup.batch_id == batch_id, ImportCommitGroup.owner_id == owner)
        )
        if linked_grp is not None:
            try:
                return retract_commit_group(s, linked_grp.id)
            except CommitConflictError as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        actions = load_position_actions(s, owner)
        batch_ids = [
            a['id'] for a in reversed(actions)
            if a.get('import_batch_id') == batch_id and not a.get('reverted')
        ]
        if not batch_ids:
            raise HTTPException(404, '未找到可撤销的导入批次记录。')
        for aid in batch_ids:
            revert_position_action(s, owner, aid)
            reverted_count += 1
    return {'ok': True, 'batch_id': batch_id, 'reverted': reverted_count}


# ===== DCA Plan Engine =====

class DcaPlanCreateInput(BaseModel):
    asset_key: str = Field(min_length=1, max_length=160)
    account_id: str | None = Field(default=None, max_length=36)
    symbol: AssetCode
    display_name: str = Field(default='', max_length=120)
    currency: CurrencyCode
    asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] = 'other'
    market: str = Field(default='', max_length=30)
    market_symbol: str = Field(default='', max_length=60)
    amount: Positive
    frequency: Literal['daily', 'weekly', 'biweekly', 'monthly'] = 'weekly'
    day_of_week: int = Field(default=0, ge=0, le=6)   # 0=Mon .. 6=Sun
    day_of_month: int = Field(default=1, ge=1, le=28)
    funding_source: Literal['external', 'cash'] = 'external'
    holiday_policy: Literal['next_trading_day', 'skip'] = 'next_trading_day'
    fee_rate: Nonnegative = Decimal('0')
    start_date: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')
    end_date: str | None = Field(default=None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    max_periods: int | None = Field(default=None, ge=1, le=5000)


class DcaPlanPatchInput(BaseModel):
    status: Literal['active', 'paused', 'ended'] | None = None
    amount: Positive | None = None
    funding_source: Literal['external', 'cash'] | None = None
    holiday_policy: Literal['next_trading_day', 'skip'] | None = None
    fee_rate: Nonnegative | None = None
    end_date: str | None = None


class DcaConfirmInput(BaseModel):
    price: Positive | None = None
    quantity: Positive | None = None
    amount: Positive | None = None
    fee: Nonnegative | None = None
    occurred_at: AwareDatetime | None = None
    is_estimated_fill: bool | None = None
    note: str = Field(default='', max_length=300)


class DcaDeductInput(BaseModel):
    deducted_at: AwareDatetime | None = None
    amount: Positive | None = None
    funding_source: Literal['external', 'cash'] | None = None
    effective_nav_date: str | None = Field(default=None, pattern=r'^\d{4}-\d{2}-\d{2}$')
    note: str = Field(default='', max_length=300)


def generate_plan_schedule(plan: dict[str, Any], up_to: date) -> list[tuple[date, date]]:
    """Return list of (scheduled_date, effective_date) up to `up_to`, honoring holiday_policy."""
    start = date.fromisoformat(plan['start_date'])
    end = date.fromisoformat(plan['end_date']) if plan.get('end_date') else up_to
    horizon = min(up_to, end)
    if start > horizon:
        return []

    freq = plan['frequency']
    market = plan.get('market') or ''
    policy = plan.get('holiday_policy') or 'next_trading_day'
    max_periods = plan.get('max_periods')

    raw_dates: list[date] = []
    if freq == 'daily':
        cur = start
        while cur <= horizon and len(raw_dates) < 400:
            raw_dates.append(cur)
            cur += timedelta(days=1)
    elif freq in {'weekly', 'biweekly'}:
        dow = int(plan.get('day_of_week') or 0)
        delta_days = (dow - start.weekday()) % 7
        cur = start + timedelta(days=delta_days)
        step = 7 if freq == 'weekly' else 14
        while cur <= horizon and len(raw_dates) < 400:
            raw_dates.append(cur)
            cur += timedelta(days=step)
    else:  # monthly
        dom = int(plan.get('day_of_month') or 1)
        y, m = start.year, start.month
        while len(raw_dates) < 400:
            cand = date(y, m, min(dom, 28))
            if cand >= start:
                if cand > horizon:
                    break
                raw_dates.append(cand)
            m += 1
            if m > 12:
                m = 1
                y += 1

    out: list[tuple[date, date]] = []
    for sched in raw_dates:
        if max_periods and len(out) >= max_periods:
            break
        if is_market_trading_day(market, sched):
            eff = sched
        elif policy == 'skip':
            continue
        else:
            eff = next_trading_day(market, sched, inclusive=False)
            if eff > up_to:
                continue
        out.append((sched, eff))
    return out


def _estimate_dca_price(plan: dict[str, Any], effective_day: date, *, allow_network: bool = False) -> tuple[Decimal | None, str]:
    """Return (price, status_hint) where status_hint is 'pending' or 'awaiting_nav'."""
    if not allow_network:
        return None, ('awaiting_nav' if plan.get('market') == 'FUND_CN' else 'pending')

    from . import pnl_calendar
    mkt = (plan.get('market') or '').upper()
    sym = plan.get('market_symbol') or plan.get('symbol') or ''
    if mkt == 'FUND_CN':
        try:
            navs = pnl_calendar.fetch_eastmoney_fund_nav_history(sym)
            nav_map = dict(navs)
            if effective_day in nav_map:
                return nav_map[effective_day], 'pending'
            return None, 'awaiting_nav'
        except Exception:
            return None, 'awaiting_nav'
    elif mkt == 'CRYPTO':
        try:
            inst = pnl_calendar._resolve_okx_inst_id(plan)
            if inst:
                bars = pnl_calendar.fetch_okx_intraday_for_day(inst, effective_day)
                if bars:
                    return bars[-1][1], 'pending'
        except Exception:
            pass
        return None, 'pending'
    else:
        try:
            yf_sym = pnl_calendar._resolve_yahoo_symbol(plan)
            if yf_sym:
                bars, prev_close = pnl_calendar.fetch_yahoo_intraday(yf_sym, range_str='10d')
                ref, day_bars = pnl_calendar._slice_day_bars(bars, effective_day, fallback_prev_close=prev_close)
                if day_bars:
                    return day_bars[-1][1], 'pending'
                if ref is not None:
                    return ref, 'pending'
        except Exception:
            pass
        return None, 'pending'


def scan_dca_executions(
    session,
    owner: str,
    *,
    up_to: date | None = None,
    allow_network: bool = False,
) -> dict[str, Any]:
    """Scan active DCA plans for due & offline-missed periods; idempotent by (plan_id, scheduled_date)."""
    today = up_to or now().astimezone(BJ_TZ).date()
    plans = load_dca_plans(session, owner)
    execs = load_dca_execs(session, owner)
    existing_keys = {(e['plan_id'], e['scheduled_date']): e for e in execs}

    created = 0
    updated = 0

    for plan in plans:
        if plan.get('status') != 'active':
            continue
        schedule = generate_plan_schedule(plan, today)
        amount = _d(plan.get('amount')) or Decimal(0)
        fee_rate = _d(plan.get('fee_rate')) or Decimal(0)

        for sched, eff in schedule:
            k = (plan['id'], sched.isoformat())
            existing = existing_keys.get(k)
            if existing is None:
                est_price, st = _estimate_dca_price(plan, eff, allow_network=allow_network)
                est_fee = (amount * fee_rate).quantize(Decimal('0.00000001')) if fee_rate > 0 else Decimal(0)
                net_amt = max(Decimal(0), amount - est_fee)
                est_qty = (net_amt / est_price).quantize(Decimal('0.00000001')) if (est_price and est_price > 0) else None
                ex = {
                    'id': uid(),
                    'plan_id': plan['id'],
                    'asset_key': plan['asset_key'],
                    'symbol': plan['symbol'],
                    'display_name': plan.get('display_name') or plan['symbol'],
                    'currency': plan['currency'],
                    'market': plan.get('market') or '',
                    'funding_source': plan['funding_source'],
                    'scheduled_date': sched.isoformat(),
                    'effective_date': eff.isoformat(),
                    'status': st,
                    'deducted': False,
                    'deducted_at': None,
                    'deducted_amount': None,
                    'effective_nav_date': eff.isoformat() if (plan.get('market') or '').upper() == 'FUND_CN' else None,
                    'cash_delta': '0',
                    'external_flow': '0',
                    'amount': decimal_text(amount),
                    'fee': decimal_text(est_fee),
                    'estimated_price': decimal_text(est_price) if est_price is not None else None,
                    'estimated_quantity': decimal_text(est_qty) if est_qty is not None else None,
                    'confirmed_price': None,
                    'confirmed_quantity': None,
                    'action_id': None,
                    'is_estimated_fill': True,
                    'created_at': now().isoformat(),
                }
                execs.append(ex)
                existing_keys[k] = ex
                created += 1
            elif existing.get('status') in {'awaiting_nav', 'pending', 'in_transit'} and existing.get('estimated_price') is None and allow_network:
                est_price, st = _estimate_dca_price(plan, eff, allow_network=True)
                if est_price is not None and est_price > 0:
                    est_fee = _d(existing.get('fee')) or Decimal(0)
                    net_amt = max(Decimal(0), amount - est_fee)
                    est_qty = (net_amt / est_price).quantize(Decimal('0.00000001'))
                    existing['estimated_price'] = decimal_text(est_price)
                    existing['estimated_quantity'] = decimal_text(est_qty)
                    if existing.get('status') != 'in_transit':
                        existing['status'] = st
                    updated += 1

    if created > 0 or updated > 0:
        save_dca_execs(session, owner, execs)
    return {'created': created, 'updated': updated, 'total_executions': len(execs)}


def mark_dca_deducted(
    session,
    owner: str,
    exec_id: str,
    body: DcaDeductInput | None = None,
) -> dict[str, Any]:
    """Explicitly mark a scheduled DCA execution as deducted & in-transit (unconfirmed shares).

    Auto-generated `pending` / `awaiting_nav` executions are NEVER treated as deducted until this
    explicit deduction evidence is recorded.
    """
    req = body or DcaDeductInput()
    plans = {p['id']: p for p in load_dca_plans(session, owner)}
    execs = load_dca_execs(session, owner)
    ex = next((e for e in execs if e.get('id') == exec_id), None)
    if ex is None:
        raise HTTPException(404, '未找到该期定投执行记录。')
    if ex.get('status') == 'confirmed':
        raise HTTPException(422, '该期定投已确认入账，无需再标记扣款在途。')
    if ex.get('status') == 'skipped':
        raise HTTPException(422, '该期定投已标记跳过，不能标记扣款在途。')
    if ex.get('status') == 'in_transit' and ex.get('deducted'):
        return ex

    plan = plans.get(ex['plan_id'])
    if plan is None:
        raise HTTPException(404, '关联定投计划不存在。')

    amt = req.amount if req.amount is not None else _d(ex.get('amount'))
    if amt is None or amt <= 0:
        raise HTTPException(422, '定投扣款金额必须大于 0。')
    fs = req.funding_source or ex.get('funding_source') or plan.get('funding_source')
    if fs not in {'external', 'cash'}:
        raise HTTPException(422, '缺少有效的定投资金来源（external / cash）。')

    today_bj = now().astimezone(BJ_TZ).date()
    ded_dt = (req.deducted_at or now()).astimezone(BJ_TZ)
    if ded_dt.date() > today_bj:
        raise HTTPException(422, '定投扣款日期不能晚于今日。')
    cur = str(plan.get('currency') or ex.get('currency') or '').upper()
    mkt = str(plan.get('market') or ex.get('market') or '').upper()
    if req.effective_nav_date:
        eff_nav_str = req.effective_nav_date
    elif mkt == 'FUND_CN':
        eff_nav_str = compute_fund_cn_nav_date(ded_dt).isoformat()
    else:
        eff_nav_str = ded_dt.date().isoformat()
    if date.fromisoformat(eff_nav_str) < ded_dt.date():
        raise HTTPException(422, f'定投生效净值日（{eff_nav_str}）不能早于扣款日期（{ded_dt.date().isoformat()}）。')

    cash_delta = Decimal(0)
    external_flow = Decimal(0)
    if fs == 'cash':
        _adjust_manual_cash(session, cur, -amt)
        cash_delta = -amt
    else:
        external_flow = amt

    ex['status'] = 'in_transit'
    ex['deducted'] = True
    ex['deducted_at'] = ded_dt.isoformat()
    ex['deducted_amount'] = decimal_text(amt)
    ex['amount'] = decimal_text(amt)
    ex['funding_source'] = fs
    ex['effective_nav_date'] = eff_nav_str
    ex['cash_delta'] = decimal_text(cash_delta)
    ex['external_flow'] = decimal_text(external_flow)
    if req.note:
        ex['note'] = req.note
    save_dca_execs(session, owner, execs)
    return ex


def confirm_dca_execution(
    session,
    owner: str,
    exec_id: str,
    body: DcaConfirmInput | None = None,
) -> dict[str, Any]:
    req = body or DcaConfirmInput()
    plans = {p['id']: p for p in load_dca_plans(session, owner)}
    execs = load_dca_execs(session, owner)
    ex = next((e for e in execs if e.get('id') == exec_id), None)
    if ex is None:
        raise HTTPException(404, '未找到该期定投执行记录。')
    if ex.get('status') == 'confirmed':
        return ex
    if ex.get('status') == 'skipped':
        raise HTTPException(422, '该期定投已标记跳过，不能重复确认。')

    plan = plans.get(ex['plan_id'])
    if plan is None:
        raise HTTPException(404, '关联定投计划不存在。')

    was_in_transit = bool(ex.get('deducted') or ex.get('status') == 'in_transit')
    amt = req.amount if req.amount is not None else _d(ex.get('deducted_amount') or ex.get('amount'))
    fee = req.fee if req.fee is not None else (_d(ex.get('fee')) or Decimal(0))
    price = req.price if req.price is not None else _d(ex.get('estimated_price'))
    qty = req.quantity if req.quantity is not None else _d(ex.get('estimated_quantity'))

    if price is None and (qty is None or amt is None):
        raise HTTPException(422, '该期定投尚未获取到净值/参考价，请手动填写实际成交价或份额后再确认。')

    eff_nav_str = ex.get('effective_nav_date') or ex['effective_date']
    eff_day = date.fromisoformat(eff_nav_str)
    occ = req.occurred_at or datetime(eff_day.year, eff_day.month, eff_day.day, 14, 30, 0, tzinfo=BJ_TZ)
    is_est = req.is_estimated_fill if req.is_estimated_fill is not None else (req.price is None and req.quantity is None)

    fs = ex.get('funding_source') or plan['funding_source']
    action_type: ActionType = 'buy_cash' if fs == 'cash' else 'buy_external'

    ded_dt: datetime | None = None
    if was_in_transit and ex.get('deducted_at'):
        try:
            ded_dt = datetime.fromisoformat(str(ex['deducted_at']).replace('Z', '+00:00')).astimezone(BJ_TZ)
        except ValueError:
            ded_dt = None

    if ded_dt is not None:
        if req.occurred_at is not None and req.occurred_at.astimezone(BJ_TZ) < ded_dt:
            raise HTTPException(422, '定投确认时间不能早于扣款时间。')
        if req.occurred_at is None and occ < ded_dt:
            occ = ded_dt

    # If already deducted while in_transit, NEVER deduct cash a second time (only adjust any outlay diff)!
    extra_meta: dict[str, Any] | None = None
    if was_in_transit:
        ded_amt = _d(ex.get('deducted_amount') or ex.get('amount')) or Decimal(0)
        resolved_qty, resolved_px, resolved_amt = _resolve_trade_triple(qty, price, amt)
        new_outlay = resolved_amt + fee
        if fs == 'cash' and new_outlay != ded_amt:
            _adjust_manual_cash(session, plan['currency'].upper(), -(new_outlay - ded_amt))
        extra_meta = {
            'already_deducted': True,
            'deducted_cash_delta': decimal_text(-new_outlay) if fs == 'cash' else '0',
            'deducted_amount': decimal_text(ded_amt),
        }

    settled_ts = now().astimezone(BJ_TZ)
    if settled_ts < occ:
        settled_ts = occ
    if ded_dt is not None and settled_ts < ded_dt:
        settled_ts = ded_dt

    act_in = PositionActionInput(
        account_id=plan.get('account_id'),
        asset_key=plan['asset_key'],
        currency=plan['currency'],
        symbol=plan['symbol'],
        asset_type=plan.get('asset_type') or 'other',
        market=plan.get('market') or '',
        market_symbol=plan.get('market_symbol') or '',
        action_type=action_type,
        occurred_at=occ,
        quantity=qty,
        price=price,
        amount=amt,
        fee=fee,
        note=req.note or f'定投执行（{eff_nav_str}）',
        dca_plan_id=plan['id'],
        dca_execution_id=ex['id'],
        is_estimated_fill=is_est,
        settlement_status='settled',
        effective_nav_date=eff_nav_str if (plan.get('market') or '').upper() == 'FUND_CN' else None,
        deducted_at=ded_dt or occ,
        settled_at=settled_ts,
    )
    action_doc = record_position_action(
        session,
        owner,
        act_in,
        extra_meta=extra_meta,
        skip_cash_adjustment=was_in_transit,
    )

    ex['status'] = 'confirmed'
    ex['confirmed_price'] = action_doc['price']
    ex['confirmed_quantity'] = action_doc['quantity']
    ex['amount'] = action_doc['amount']
    ex['fee'] = action_doc['fee']
    ex['action_id'] = action_doc['id']
    ex['is_estimated_fill'] = is_est
    ex['confirmed_at'] = now().isoformat()
    save_dca_execs(session, owner, execs)
    return {'execution': ex, 'action': action_doc}


# ===== API Endpoints =====

@router.get('/api/position-actions')
def api_list_position_actions(
    asset_key: str | None = Query(default=None),
    currency: str | None = Query(default=None),
):
    owner = require_active_owner()
    with Session() as s:
        items = load_position_actions(s, owner)
    if asset_key:
        items = [a for a in items if a.get('asset_key') == asset_key]
    if currency:
        cur = currency.strip().upper()
        items = [a for a in items if str(a.get('currency') or '').upper() == cur]
    items.sort(key=lambda a: a.get('occurred_at') or '', reverse=True)
    return {'items': items}


@router.post('/api/position-actions')
def api_create_position_action(body: PositionActionInput):
    owner = require_active_owner()
    with Session.begin() as s:
        doc = record_position_action(s, owner, body)
    return {'ok': True, 'action': doc}


@router.post('/api/position-actions/{action_id}/settle')
def api_settle_position_action(action_id: str, body: PositionActionSettleInput | None = None):
    owner = require_active_owner()
    with Session.begin() as s:
        doc = settle_position_action(s, owner, action_id, body)
    return {'ok': True, 'action': doc}


@router.post('/api/position-actions/{action_id}/revert')
def api_revert_position_action(action_id: str):
    owner = require_active_owner()
    with Session.begin() as s:
        actions = load_position_actions(s, owner)
        target = next((a for a in actions if a.get('id') == action_id), None)
        if target is not None and target.get('commit_group_id'):
            from .ingestion.models import ImportCommitGroup
            grp = s.scalar(
                select(ImportCommitGroup).where(
                    ImportCommitGroup.id == str(target['commit_group_id']),
                    ImportCommitGroup.owner_id == owner,
                )
            )
            if grp is not None and grp.status == 'committed':
                raise HTTPException(409, '该持仓操作属于已提交的导入组，请使用撤销提交组整组撤销以保持一致性。')
        doc = revert_position_action(s, owner, action_id)
    return {'ok': True, 'action': doc}


@router.get('/api/dca/plans')
def api_list_dca_plans():
    owner = require_active_owner()
    with Session.begin() as s:
        # Lightweight local-only scan on read (never blocks on network)
        scan_dca_executions(s, owner, allow_network=False)
        plans = load_dca_plans(s, owner)
        execs = load_dca_execs(s, owner)
    execs.sort(key=lambda e: (e.get('effective_date') or '', e.get('created_at') or ''), reverse=True)
    pending_count = sum(1 for e in execs if e.get('status') in {'pending', 'awaiting_nav', 'in_transit'})
    return {'plans': plans, 'executions': execs, 'pending_count': pending_count}


@router.post('/api/dca/plans')
def api_create_dca_plan(body: DcaPlanCreateInput):
    owner = require_active_owner()
    plan_doc: dict[str, Any] = {
        'id': uid(),
        'asset_key': body.asset_key,
        'account_id': body.account_id,
        'symbol': body.symbol.upper(),
        'display_name': body.display_name or body.symbol.upper(),
        'currency': body.currency.upper(),
        'asset_type': body.asset_type,
        'market': (body.market or '').strip().upper(),
        'market_symbol': (body.market_symbol or '').strip().upper(),
        'amount': decimal_text(body.amount),
        'frequency': body.frequency,
        'day_of_week': body.day_of_week,
        'day_of_month': body.day_of_month,
        'funding_source': body.funding_source,
        'holiday_policy': body.holiday_policy,
        'fee_rate': decimal_text(body.fee_rate),
        'start_date': body.start_date,
        'end_date': body.end_date,
        'max_periods': body.max_periods,
        'status': 'active',
        'created_at': now().isoformat(),
        'updated_at': now().isoformat(),
    }
    with Session.begin() as s:
        plans = load_dca_plans(s, owner)
        plans.append(plan_doc)
        save_dca_plans(s, owner, plans)
        scan_dca_executions(s, owner, allow_network=False)
    return {'ok': True, 'plan': plan_doc}


@router.patch('/api/dca/plans/{plan_id}')
def api_patch_dca_plan(plan_id: str, body: DcaPlanPatchInput):
    owner = require_active_owner()
    with Session.begin() as s:
        plans = load_dca_plans(s, owner)
        plan = next((p for p in plans if p.get('id') == plan_id), None)
        if plan is None:
            raise HTTPException(404, '未找到该定投计划。')
        if body.status is not None:
            plan['status'] = body.status
        if body.amount is not None:
            plan['amount'] = decimal_text(body.amount)
        if body.funding_source is not None:
            plan['funding_source'] = body.funding_source
        if body.holiday_policy is not None:
            plan['holiday_policy'] = body.holiday_policy
        if body.fee_rate is not None:
            plan['fee_rate'] = decimal_text(body.fee_rate)
        if body.end_date is not None:
            plan['end_date'] = body.end_date or None
        plan['updated_at'] = now().isoformat()
        save_dca_plans(s, owner, plans)
    return {'ok': True, 'plan': plan}


@router.delete('/api/dca/plans/{plan_id}')
def api_delete_dca_plan(plan_id: str):
    owner = require_active_owner()
    with Session.begin() as s:
        plans = load_dca_plans(s, owner)
        next_plans = [p for p in plans if p.get('id') != plan_id]
        if len(next_plans) == len(plans):
            raise HTTPException(404, '未找到该定投计划。')
        save_dca_plans(s, owner, next_plans)
    return {'ok': True}


@router.post('/api/dca/scan')
def api_scan_dca():
    owner = require_active_owner()
    with Session.begin() as s:
        res = scan_dca_executions(s, owner, allow_network=True)
    return {'ok': True, **res}


@router.post('/api/dca/executions/{exec_id}/deduct')
def api_deduct_dca_execution(exec_id: str, body: DcaDeductInput | None = None):
    owner = require_active_owner()
    with Session.begin() as s:
        ex = mark_dca_deducted(s, owner, exec_id, body)
    return {'ok': True, 'execution': ex}


@router.post('/api/dca/executions/{exec_id}/confirm')
def api_confirm_dca_execution(exec_id: str, body: DcaConfirmInput | None = None):
    owner = require_active_owner()
    with Session.begin() as s:
        res = confirm_dca_execution(s, owner, exec_id, body)
    return {'ok': True, **res}


@router.post('/api/dca/executions/{exec_id}/skip')
def api_skip_dca_execution(exec_id: str):
    owner = require_active_owner()
    with Session.begin() as s:
        execs = load_dca_execs(s, owner)
        ex = next((e for e in execs if e.get('id') == exec_id), None)
        if ex is None:
            raise HTTPException(404, '未找到该期定投执行记录。')
        if ex.get('status') == 'confirmed':
            raise HTTPException(422, '已确认入账的定投期数不能标记跳过。')
        if ex.get('status') == 'in_transit' or ex.get('deducted'):
            raise HTTPException(422, '该期定投已显式扣款在途，不能直接标记跳过。')
        ex['status'] = 'skipped'
        ex['skipped_at'] = now().isoformat()
        save_dca_execs(session=s, owner=owner, items=execs)
    return {'ok': True, 'execution': ex}


@router.post('/api/dca/executions/confirm-batch')
def api_confirm_dca_batch():
    owner = require_active_owner()
    confirmed = 0
    skipped_unpriced = 0
    with Session.begin() as s:
        execs = load_dca_execs(s, owner)
        ready_ids = [
            e['id'] for e in execs
            if e.get('status') in {'pending', 'in_transit'} and e.get('estimated_price') is not None
        ]
        skipped_unpriced = sum(
            1 for e in execs
            if e.get('status') in {'pending', 'awaiting_nav', 'in_transit'} and e.get('estimated_price') is None
        )
        for eid in ready_ids:
            confirm_dca_execution(s, owner, eid, DcaConfirmInput())
            confirmed += 1
    return {'ok': True, 'confirmed': confirmed, 'skipped_unpriced': skipped_unpriced}
