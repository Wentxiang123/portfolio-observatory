"""Shared public decimal, time, FX, valuation & cross-page reconciliation core (A3).

Provides canonical public helpers so `live_quote_engine`, `portfolio_live`,
`portfolio_subportfolio`, `pnl_calendar`, and `feeder_error_review` share one
accounting & parsing contract without reaching into cross-module `_private` symbols.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    flow_disp_override: Decimal | None = None,
) -> dict[str, Decimal]:
    """Canonical accounting identity (shared across full portfolio, sub-portfolio & calendar):

        net_pnl   = close_disp - open_disp - flow_disp
        price_pnl = (close_val_orig - open_val_orig - flow_orig) * rate_close
        fx_pnl    = net_pnl - price_pnl

    Guarantees EXACT additivity: `price_pnl + fx_pnl == net_pnl`!
    When `flow_disp_override` is supplied (per-flow converted sum), per-flow FX gains/losses
    `sum(f_i * (rate_close - rate_i))` are folded strictly into `fx_pnl`.
    """
    eff_r_flow = rate_flow if rate_flow is not None else rate_close
    open_disp = open_val_orig * rate_open
    close_disp = close_val_orig * rate_close
    flow_disp = flow_disp_override if flow_disp_override is not None else (flow_orig * eff_r_flow)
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


def resolve_day_external_flows_in_display(
    *,
    raw_flows: Sequence[Mapping[str, Any]] | None,
    net_flow_orig: Decimal,
    src_currency: str,
    dst_currency: str,
    rate_close: Decimal,
    tolerance: Decimal,
) -> dict[str, Any]:
    """Convert a day's external flows from `src_currency` to `dst_currency` per flow.

    Contract for each flow item:
    - `amount`: signed original-currency amount (Decimal-compatible)
    - `fx_rate`: optional positive Decimal, units of `dst_currency` per 1 unit of `src_currency`
    - `fx_currency`: optional display currency code matching `dst_currency`
    - preserves `occurred_at` / `t` / `source` without fabricating timestamps.

    Rules:
    - Verifies `sum(external_flows.amount)` matches `net_flow_orig` within `tolerance`.
    - When `raw_flows` is `None` (legacy day doc with only `net_flow`), falls back to
      `net_flow_orig * rate_close` and marks `is_estimated=True, is_legacy_net_flow_only=True`
      whenever `net_flow_orig != 0` and `src != dst`.
    - When a day has >= 2 non-zero external flows (including offsetting net-zero flows) and any
      flow lacks an evidenced `fx_rate` for `dst_currency`, returns `ok=False` with
      `reason_code='multi_flow_fx_unverifiable'` so callers can disable conversion safely.
    - When a day has 1 non-zero flow lacking per-flow `fx_rate`, estimates using `rate_close`
      with `is_estimated=True`.
    """
    src = (src_currency or '').strip().upper()
    dst = (dst_currency or '').strip().upper()
    r_close_dec = to_decimal(rate_close)
    net_flow_dec = to_decimal(net_flow_orig)
    tol_dec = to_decimal(tolerance)
    if r_close_dec is None or r_close_dec <= 0 or net_flow_dec is None or tol_dec is None or tol_dec < 0:
        return {
            'ok': False,
            'reason_code': 'external_flows_reconcile_mismatch',
            'flow_disp': None,
            'used_evidenced_count': 0,
            'used_estimated_count': 0,
            'is_estimated': False,
            'is_legacy_net_flow_only': False,
            'converted_flows': [],
        }

    if raw_flows is None:
        if net_flow_dec == 0:
            return {
                'ok': True,
                'reason_code': None,
                'flow_disp': Decimal(0),
                'used_evidenced_count': 0,
                'used_estimated_count': 0,
                'is_estimated': False,
                'is_legacy_net_flow_only': False,
                'converted_flows': [],
            }
        eff_r = Decimal(1) if src == dst else r_close_dec
        is_est = src != dst
        return {
            'ok': True,
            'reason_code': None,
            'flow_disp': net_flow_dec * eff_r,
            'used_evidenced_count': 0 if is_est else 1,
            'used_estimated_count': 1 if is_est else 0,
            'is_estimated': is_est,
            'is_legacy_net_flow_only': is_est,
            'converted_flows': [],
        }

    if not isinstance(raw_flows, (list, tuple)):
        return {
            'ok': False,
            'reason_code': 'external_flows_reconcile_mismatch',
            'flow_disp': None,
            'used_evidenced_count': 0,
            'used_estimated_count': 0,
            'is_estimated': False,
            'is_legacy_net_flow_only': False,
            'converted_flows': [],
        }

    parsed: list[tuple[Mapping[str, Any], Decimal]] = []
    flows_sum = Decimal(0)
    for item in raw_flows:
        if not isinstance(item, Mapping):
            return {
                'ok': False,
                'reason_code': 'external_flows_reconcile_mismatch',
                'flow_disp': None,
                'used_evidenced_count': 0,
                'used_estimated_count': 0,
                'is_estimated': False,
                'is_legacy_net_flow_only': False,
                'converted_flows': [],
            }
        if 'currency' in item and item.get('currency') is not None:
            raw_item_cur = item.get('currency')
            if not isinstance(raw_item_cur, str):
                return {
                    'ok': False,
                    'reason_code': 'external_flows_reconcile_mismatch',
                    'flow_disp': None,
                    'used_evidenced_count': 0,
                    'used_estimated_count': 0,
                    'is_estimated': False,
                    'is_legacy_net_flow_only': False,
                    'converted_flows': [],
                }
            clean_item_cur = raw_item_cur.strip().upper()
            if clean_item_cur and clean_item_cur != src:
                return {
                    'ok': False,
                    'reason_code': 'external_flows_reconcile_mismatch',
                    'flow_disp': None,
                    'used_evidenced_count': 0,
                    'used_estimated_count': 0,
                    'is_estimated': False,
                    'is_legacy_net_flow_only': False,
                    'converted_flows': [],
                }
        amt = to_decimal(item.get('amount'))
        if amt is None:
            return {
                'ok': False,
                'reason_code': 'external_flows_reconcile_mismatch',
                'flow_disp': None,
                'used_evidenced_count': 0,
                'used_estimated_count': 0,
                'is_estimated': False,
                'is_legacy_net_flow_only': False,
                'converted_flows': [],
            }
        parsed.append((item, amt))
        flows_sum += amt

    if abs(flows_sum - net_flow_dec) > tol_dec:
        return {
            'ok': False,
            'reason_code': 'external_flows_reconcile_mismatch',
            'flow_disp': None,
            'used_evidenced_count': 0,
            'used_estimated_count': 0,
            'is_estimated': False,
            'is_legacy_net_flow_only': False,
            'converted_flows': [],
        }

    nonzero = [(item, amt) for item, amt in parsed if amt != 0]
    if not nonzero:
        return {
            'ok': True,
            'reason_code': None,
            'flow_disp': Decimal(0),
            'used_evidenced_count': 0,
            'used_estimated_count': 0,
            'is_estimated': False,
            'is_legacy_net_flow_only': False,
            'converted_flows': [],
        }

    resolved_items: list[dict[str, Any]] = []
    missing_fx_count = 0
    for item, amt in nonzero:
        if src == dst:
            eff_r: Decimal | None = Decimal(1)
            evidenced = True
        else:
            raw_fx_cur = item.get('fx_currency')
            f_fx_cur = raw_fx_cur.strip().upper() if isinstance(raw_fx_cur, str) else ''
            f_fx_rate = to_decimal(item.get('fx_rate'))
            if f_fx_cur == dst and f_fx_rate is not None and f_fx_rate > 0:
                eff_r = f_fx_rate
                evidenced = True
            else:
                eff_r = None
                evidenced = False
                missing_fx_count += 1
        resolved_items.append({
            'item': item,
            'amount': amt,
            'eff_fx_rate': eff_r,
            'fx_evidenced': evidenced,
        })

    if len(nonzero) >= 2 and missing_fx_count > 0:
        return {
            'ok': False,
            'reason_code': 'multi_flow_fx_unverifiable',
            'flow_disp': None,
            'used_evidenced_count': len(nonzero) - missing_fx_count,
            'used_estimated_count': 0,
            'is_estimated': False,
            'is_legacy_net_flow_only': False,
            'converted_flows': [],
        }

    flow_disp = Decimal(0)
    used_evidenced = 0
    used_estimated = 0
    converted_flows: list[dict[str, Any]] = []
    for entry in resolved_items:
        amt = entry['amount']
        eff_r = entry['eff_fx_rate']
        evidenced = entry['fx_evidenced']
        if eff_r is None:
            eff_r = r_close_dec
            used_estimated += 1
        else:
            used_evidenced += 1
        conv_amt = amt * eff_r
        flow_disp += conv_amt
        converted_flows.append({
            'item': entry['item'],
            'amount': amt,
            'eff_fx_rate': eff_r,
            'converted_amount': conv_amt,
            'fx_evidenced': evidenced,
        })

    return {
        'ok': True,
        'reason_code': None,
        'flow_disp': flow_disp,
        'used_evidenced_count': used_evidenced,
        'used_estimated_count': used_estimated,
        'is_estimated': used_estimated > 0,
        'is_legacy_net_flow_only': False,
        'converted_flows': converted_flows,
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
