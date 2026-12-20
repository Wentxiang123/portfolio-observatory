"""Independent holding timeline & FUND_CN valuation domain core (A3).

ZERO imports from `pnl_calendar` (strictly acyclic dependency graph).
Canonical implementations shared across:
- `pnl_calendar` (thin backward-compatible delegation wrappers)
- `live_quote_engine` (feeder fund live estimate & daily settlement)
- `portfolio_live` / `portfolio_subportfolio`
- `manual_holdings` (`_aggregate_assets` profit/return calculation)
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from . import valuation_core as vc
from .db import Event
from .manual_holdings import decimal_text

BJ_TZ = ZoneInfo('Asia/Shanghai')


def ledger_quantity_timeline(
    session,
    account_id: str,
    symbol: str,
    day_start: datetime,
    day_end: datetime,
) -> tuple[Decimal, list[tuple[datetime, Decimal, Decimal | None]]]:
    """Return (qty_at_day_start, [(event_dt_bj, qty_delta, price_or_none), ...]) for a ledger holding."""
    rows = session.scalars(
        select(Event)
        .where(
            Event.active == 1,
            Event.account_id == account_id,
            Event.symbol == symbol,
            Event.occurred_at < day_end,
            Event.kind.in_(['BUY', 'SELL', 'OPENING']),
        )
        .order_by(Event.occurred_at.asc())
    ).all()
    start_qty = Decimal(0)
    intraday_deltas: list[tuple[datetime, Decimal, Decimal | None]] = []
    for ev in rows:
        qty = vc.to_decimal(ev.quantity) or Decimal(0)
        delta = -qty if ev.kind == 'SELL' else qty
        if ev.fee_currency == symbol:
            delta -= ev.fee
        ev_dt = ev.occurred_at.astimezone(BJ_TZ)
        if ev_dt < day_start:
            start_qty += delta
        else:
            intraday_deltas.append((ev_dt, delta, ev.price if ev.kind != 'OPENING' else None))
    return max(start_qty, Decimal(0)), intraday_deltas


def compute_asset_intraday_pnl(
    ref_price: Decimal,
    day_bars: list[tuple[datetime, Decimal]],
    start_qty: Decimal,
    intraday_deltas: list[tuple[Any, ...]] | None = None,
) -> tuple[Decimal, Decimal, list[dict[str, str]]]:
    """Compute mark-to-market intraday cumulative PnL without counting principal changes as profit.

    Supports deltas as (dt, dq), (dt, dq, price), or (dt, dq, price, fee).
    Returns (final_pnl, end_price, points=[{'t': 'HH:MM', 'price': ..., 'pnl': ..., 'qty': ..., 'val': ...}]).
    """
    deltas = sorted(intraday_deltas or [], key=lambda change: change[0])
    delta_idx = 0
    cur_qty = start_qty
    prev_price = ref_price
    cum_pnl = Decimal(0)
    points: list[dict[str, str]] = []

    def _apply_delta(event: tuple[Any, ...]) -> None:
        nonlocal cur_qty, prev_price, cum_pnl
        ev_price = event[2] if len(event) > 2 else None
        ev_fee = event[3] if len(event) > 3 and event[3] is not None else Decimal(0)
        if ev_price is not None:
            cum_pnl += (ev_price - prev_price) * cur_qty
            prev_price = ev_price
        if ev_fee:
            cum_pnl -= ev_fee
        cur_qty = max(cur_qty + event[1], Decimal(0))

    for dt_bj, price in day_bars:
        while delta_idx < len(deltas) and deltas[delta_idx][0] <= dt_bj:
            _apply_delta(deltas[delta_idx])
            delta_idx += 1
        cum_pnl += (price - prev_price) * cur_qty
        prev_price = price
        points.append({
            't': dt_bj.strftime('%H:%M'),
            'price': decimal_text(price),
            'pnl': vc.fmt_money(cum_pnl, 6) or '0',
            'qty': decimal_text(cur_qty),
            'val': vc.fmt_money(cur_qty * price, 6) or '0',
        })

    # Drain any intraday trade events occurring AFTER the final market bar on target_day
    while delta_idx < len(deltas):
        ev = deltas[delta_idx]
        _apply_delta(ev)
        delta_idx += 1
        points.append({
            't': ev[0].strftime('%H:%M'),
            'price': decimal_text(prev_price),
            'pnl': vc.fmt_money(cum_pnl, 6) or '0',
            'qty': decimal_text(cur_qty),
            'val': vc.fmt_money(cur_qty * prev_price, 6) or '0',
        })

    return cum_pnl, prev_price, points


def evaluate_fund_cn_day_position(
    *,
    start_qty: Decimal,
    ref_nav: Decimal,
    cur_nav: Decimal,
    adj: dict[str, Any],
) -> tuple[Decimal, Decimal, Decimal, Decimal, dict[str, Decimal]]:
    """Shared FUND_CN opening/closing/PnL calculator honoring effective-day subscriptions & redemptions.

    Returns (open_v, close_v, asset_pnl, end_qty, effective_day_sell_proceeds_map).
    """
    open_v = ref_nav * start_qty
    day_sells: list[dict[str, Any]] = adj.get('day_sells') or []
    sell_qty_total = sum((s['qty'] for s in day_sells), Decimal(0))
    rem_qty = max(Decimal(0), start_qty - sell_qty_total)

    rem_pnl = (cur_nav - ref_nav) * rem_qty
    sell_pnl = Decimal(0)
    sell_proceeds_map: dict[str, Decimal] = {}
    for s in day_sells:
        sq: Decimal = s['qty']
        sfee: Decimal = s['fee']
        if s['amount'] is not None:
            s_gross = s['amount']
            s_net = max(Decimal(0), s_gross - sfee)
            sell_pnl += (s_gross - ref_nav * sq) - sfee
        elif s['price'] is not None:
            s_gross = sq * s['price']
            s_net = max(Decimal(0), s_gross - sfee)
            sell_pnl += (s_gross - ref_nav * sq) - sfee
        else:
            s_gross = sq * cur_nav
            s_net = max(Decimal(0), s_gross - sfee)
            sell_pnl += (s_gross - ref_nav * sq) - sfee
        if s.get('id'):
            sell_proceeds_map[str(s['id'])] = s_net

    buy_qty = adj.get('day_buy_qty') or Decimal(0)
    buy_amt = adj.get('day_buy_amount') or Decimal(0)
    buy_fee = adj.get('day_buy_fee') or Decimal(0)

    asset_pnl = rem_pnl + sell_pnl - buy_fee
    close_v = rem_qty * cur_nav + buy_amt
    end_qty = max(Decimal(0), rem_qty + buy_qty)
    return open_v, close_v, asset_pnl, end_qty, sell_proceeds_map


def compute_holding_pnl_and_return(
    *,
    rows: list[dict[str, Any]],
    total_value: Decimal | None,
    total_cost: Decimal | None,
    value_complete: bool,
    all_cost: bool,
) -> tuple[str | None, str | None, str]:
    """Shared holding-level profit/return aggregation preserving manual_holdings semantics."""
    if len(rows) == 1:
        first = rows[0]
        return first['profit'], first['return'], first['profit_kind']
    if all(r['profit_kind'] == 'holding' and r['profit'] is not None for r in rows):
        pnl = sum((vc.to_decimal(r['profit']) or Decimal(0) for r in rows), Decimal(0))
        ret = decimal_text(pnl / total_cost) if (all_cost and total_cost is not None and total_cost > 0) else None
        return decimal_text(pnl), ret, 'holding'
    if value_complete and all_cost and total_value is not None and total_cost is not None:
        pnl = total_value - total_cost
        ret = decimal_text(pnl / total_cost) if total_cost > 0 else None
        return decimal_text(pnl), ret, 'holding'
    return None, None, rows[0]['profit_kind']
