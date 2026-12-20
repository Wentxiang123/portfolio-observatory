"""Shared public decimal, time, FX, valuation & cross-page reconciliation core (A3).

Provides canonical public helpers so `live_quote_engine`, `portfolio_live`,
`portfolio_subportfolio`, `pnl_calendar`, and `feeder_error_review` share one
accounting & parsing contract without reaching into cross-module `_private` symbols.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from . import fx as fx_mod
from .manual_holdings import decimal_text

BJ_TZ = ZoneInfo('Asia/Shanghai')


def to_decimal(val: Any) -> Decimal | None:
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if val is None or isinstance(val, bool) or val == '':
        return None
    try:
        d = Decimal(str(val).replace(',', '').strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def fmt_money(val: Any, places: int = 2) -> str | None:
    d = to_decimal(val)
    if d is None:
        return None
    q = Decimal('1') if places <= 0 else Decimal('1').scaleb(-places)
    return decimal_text(d.quantize(q))


def parse_iso_bj(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(BJ_TZ) if raw.tzinfo else raw.replace(tzinfo=BJ_TZ)
    s = str(raw or '').strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
    except ValueError:
        try:
            d = date.fromisoformat(s[:10])
            return datetime(d.year, d.month, d.day, tzinfo=BJ_TZ)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BJ_TZ)
    return dt.astimezone(BJ_TZ)


def parse_date(raw: Any) -> date:
    """Strict ISO date parser (YYYY-MM-DD)."""
    if isinstance(raw, datetime):
        return raw.astimezone(BJ_TZ).date() if raw.tzinfo else raw.date()
    if isinstance(raw, date):
        return raw
    return date.fromisoformat(str(raw or '').strip()[:10])


def divide_fixed_shares(amount: Any, price: Any) -> Decimal | None:
    amt = to_decimal(amount)
    px = to_decimal(price)
    if amt is None or px is None or px <= 0:
        return None
    return amt / px


def convert_currency_value(
    amount: Any,
    src_currency: str,
    dst_currency: str,
    fx_rates: dict[str, Any] | None,
) -> Decimal | None:
    amt = to_decimal(amount)
    if amt is None:
        return None
    src = (src_currency or '').strip().upper()
    dst = (dst_currency or '').strip().upper()
    if not src or not dst:
        return None
    if src == dst:
        return amt
    rate = fx_mod.cross_rate(src, dst, fx_rates or {})
    if rate is None:
        return None
    return amt * rate


def compute_cross_currency_pnl_components(
    *,
    open_val_orig: Decimal,
    close_val_orig: Decimal,
    flow_orig: Decimal,
    rate_open: Decimal,
    rate_close: Decimal,
    rate_flow: Decimal | None = None,
) -> dict[str, Decimal]:
    """Canonical accounting identity (shared across full portfolio, sub-portfolio & calendar):

        net_pnl   = close_disp - open_disp - flow_disp
        price_pnl = (close_val_orig - open_val_orig - flow_orig) * rate_close
        fx_pnl    = net_pnl - price_pnl

    Guarantees EXACT additivity: `price_pnl + fx_pnl == net_pnl`!
    """
    eff_r_flow = rate_flow if rate_flow is not None else rate_close
    open_disp = open_val_orig * rate_open
    close_disp = close_val_orig * rate_close
    flow_disp = flow_orig * eff_r_flow
    net_pnl = close_disp - open_disp - flow_disp
    price_pnl = (close_val_orig - open_val_orig - flow_orig) * rate_close
    fx_pnl = net_pnl - price_pnl
    return {
        'open_disp': open_disp,
        'close_disp': close_disp,
        'flow_disp': flow_disp,
        'net_pnl': net_pnl,
        'price_pnl': price_pnl,
        'fx_pnl': fx_pnl,
    }


def reconcile_cross_page_totals(
    *,
    overview_total: Any,
    holdings_total: Any,
    live_total: Any | None = None,
    calendar_pnl: Any | None = None,
    live_pnl: Any | None = None,
    tolerance: Decimal = Decimal('0.05'),
) -> dict[str, Any]:
    """Cross-page reconciliation check verifying Overview, Holdings, Live Chart & Calendar agree."""
    diffs: list[dict[str, str]] = []

    def _check(label: str, a_raw: Any, b_raw: Any) -> None:
        a = to_decimal(a_raw)
        b = to_decimal(b_raw)
        if a is None or b is None:
            return
        d = abs(a - b)
        if d > tolerance:
            diffs.append({'check': label, 'a': decimal_text(a), 'b': decimal_text(b), 'diff': decimal_text(d)})

    _check('overview_vs_holdings_total', overview_total, holdings_total)
    if live_total is not None:
        _check('overview_vs_live_total', overview_total, live_total)
    if calendar_pnl is not None and live_pnl is not None:
        _check('calendar_vs_live_pnl', calendar_pnl, live_pnl)

    return {'ok': len(diffs) == 0, 'tolerance': decimal_text(tolerance), 'diffs': diffs}
