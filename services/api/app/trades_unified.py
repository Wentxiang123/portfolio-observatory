"""Unified trades view & safe CSV export across ledger `events`, `pos_actions`, and `dca_execs` (A2).

Strict accounting invariants:
- Deduplicates `dca_execs` against `pos_actions` strictly by `action_id` so executed DCA plans
  are NEVER double-counted.
- Explicitly labels `record_only`, `reverted`, `in_transit`, `pending`/`skipped`/`awaiting_nav`,
  and `baseline_correction` rows.
- Excludes non-executed DCA states (`pending`, `skipped`, `awaiting_nav`, `failed`, `reverted`)
  from executed cash-flow totals!
- Summarizes amounts & fees STRICTLY per currency (never mixes currencies or non-monetary fee units!).
- Converts timestamps to Beijing Time (`Asia/Shanghai`) for both sorting and `date_from`/`date_to`
  filtering (e.g. `2026-12-15T19:00:00Z` -> `2026-12-16` BJ).
- Exports ALL matching rows without pagination cap when `include_all=True`, preserving full decimal
  precision and neutralizing CSV formula injection (`=`, `+`, `-`, `@`, `\t`, `\r`).
"""
from __future__ import annotations

import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import io
import re
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .db import Account, Batch, Event, request_owner
from .manual_holdings import decimal_text
from .position_events import load_dca_execs, load_position_actions

BJ_TZ = ZoneInfo('Asia/Shanghai')
_CUR_CODE_RE = re.compile(r'^[A-Z]{2,10}$')
_NON_EXECUTED_DCA_STATUSES = frozenset({'pending', 'skipped', 'awaiting_nav', 'failed', 'cancelled', 'canceled', 'reverted'})


def _d(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val if val.is_finite() else Decimal(0)
    if val is None or isinstance(val, bool) or val == '':
        return Decimal(0)
    try:
        d = Decimal(str(val).replace(',', '').strip())
        return d if d.is_finite() else Decimal(0)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _fmt_exact(val: Decimal) -> str:
    """Format Decimal preserving full precision without truncating sub-cent digits."""
    if val == 0:
        return '0'
    return decimal_text(val.normalize())


def csv_safe_cell(val: Any) -> str:
    """Protect exported CSV cells from Excel formula injection."""
    s = '' if val is None else str(val)
    if s and s[0] in {'=', '+', '-', '@', '\t', '\r'}:
        return "'" + s
    return s


def _normalize_action(raw_kind: str) -> str:
    k = (raw_kind or '').strip().lower()
    if k in {'buy', 'buy_external', 'buy_cash'}:
        return 'buy'
    if k in {'sell', 'sell_cash', 'sell_withdraw'}:
        return 'sell'
    if k == 'baseline_correction':
        return 'baseline'
    return k or 'other'


def _to_bj_datetime(val: Any) -> datetime | None:
    if isinstance(val, datetime):
        dt = val if val.tzinfo else val.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    if isinstance(val, date):
        return datetime(val.year, val.month, val.day, tzinfo=BJ_TZ)
    s = str(val or '').strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    except ValueError:
        try:
            d = date.fromisoformat(s[:10])
            return datetime(d.year, d.month, d.day, tzinfo=BJ_TZ)
        except ValueError:
            return None


def _to_bj_date(val: Any) -> date | None:
    dt = _to_bj_datetime(val)
    return dt.date() if dt is not None else None


def _parse_filter_date(val: str) -> date | None:
    s = (val or '').strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _canonical_asset_key(
    *,
    raw_key: str | None = None,
    symbol: str,
    currency: str,
    market: str | None = None,
    platform: str | None = None,
    asset_type: str | None = None,
) -> str:
    """Return canonical 4-part `asset_key` (`{type}:{market}:{currency}:{symbol}`) matching `manual_holdings`."""
    rk = str(raw_key or '').strip()
    if rk and rk.count(':') == 3:
        if rk.lower().startswith('etf:'):
            return f'stock:{rk[4:]}'
        return rk
    sym = str(symbol or '').strip().upper()
    cur = str(currency or '').strip().upper()
    if not sym:
        return rk
    plat = str(platform or '').strip().upper()
    mkt = str(market or '').strip().upper()
    atype = str(asset_type or '').strip().lower()
    if atype == 'crypto' or mkt == 'CRYPTO' or plat in {'OKX', 'BINANCE'} or cur in {'USDT', 'USDC'}:
        return f'crypto:CRYPTO:{cur}:{sym}'
    if atype == 'fund' or mkt == 'FUND_CN' or plat in {'ALIPAY', '支付宝', '天天基金'}:
        return f'fund:FUND_CN:{cur}:{sym}'
    if not mkt:
        mkt = {'USD': 'US', 'HKD': 'HK', 'CNY': 'CN_SH', 'MYR': 'MY', 'JPY': 'JP', 'GBP': 'GB'}.get(cur, 'US')
    if mkt == 'US':
        sym = re.sub(r'[\s.]+', '-', sym)
    # Align with `manual_holdings.source_free_discriminator`: equities & ETFs share canonical `stock:` prefix.
    return f'stock:{mkt}:{cur}:{sym}'


def collect_unified_trades(session, owner: str | None = None) -> list[dict[str, Any]]:
    """Load, normalize, and deduplicate all trade rows strictly scoped to `owner`."""
    eff_owner = owner or request_owner.get() or 'legacy'
    accounts = {a.id: a for a in session.scalars(select(Account).where(Account.owner_id == eff_owner))}
    batches = {b.id: b for b in session.scalars(select(Batch).where(Batch.owner_id == eff_owner))}

    rows: list[dict[str, Any]] = []
    seen_action_ids: set[str] = set()

    # 1. Ledger events (`events` table, explicitly owner-scoped!)
    for ev in session.scalars(select(Event).where(Event.owner_id == eff_owner)):
        acct = accounts.get(ev.account_id)
        batch = batches.get(ev.batch_id)
        qty = _d(ev.quantity)
        px = _d(ev.price)
        fee = _d(ev.fee)
        amt = qty * px if px > 0 else Decimal(0)
        is_reverted = not bool(ev.active)
        dt_bj = _to_bj_datetime(ev.occurred_at)
        ev_cur = str(ev.currency or '').upper()
        ev_meta = ev.evidence if isinstance(ev.evidence, dict) else {}
        rel_sym = str(ev_meta.get('related_symbol') or '').strip().upper()
        sub_kind = str(ev_meta.get('sub_kind') or '').strip().lower()
        intent_tag = str(ev_meta.get('intent_tag') or '').strip()
        ev_note = str(ev_meta.get('note') or ev_meta.get('description') or '').strip()
        plat_str = acct.platform if acct else ''
        ev_asset_key = (
            _canonical_asset_key(
                symbol=ev.symbol,
                currency=ev_cur,
                platform=plat_str,
            )
            if ev.symbol != ev_cur
            else f'cash:{ev_cur}'
        )
        rel_asset_key = (
            _canonical_asset_key(symbol=rel_sym, currency=ev_cur, platform=plat_str)
            if rel_sym and rel_sym != ev_cur
            else ''
        )
        rows.append({
            'id': f'ev:{ev.id}',
            'asset_key': ev_asset_key,
            'related_symbol': rel_sym,
            'related_asset_key': rel_asset_key,
            'sub_kind': sub_kind,
            'intent_tag': intent_tag,
            'source_kind': 'ledger',
            'source_label': '账本流水',
            'occurred_at': dt_bj.isoformat() if dt_bj else '',
            'occurred_date_bj': dt_bj.date().isoformat() if dt_bj else '',
            '_sort_ts': dt_bj.timestamp() if dt_bj else 0.0,
            'action': _normalize_action(ev.kind),
            'raw_kind': ev.kind,
            'symbol': ev.symbol,
            'currency': ev_cur,
            'quantity': _fmt_exact(qty),
            'price': _fmt_exact(px),
            'amount': _fmt_exact(amt),
            'fee': _fmt_exact(fee),
            'fee_currency': str(ev.fee_currency or ev.currency or '').upper(),
            'platform': plat_str,
            'account_name': acct.name if acct else '',
            'batch_id': ev.batch_id,
            'source_filename': batch.filename if batch else '',
            'external_ref': ev.source_id,
            'note': ev_note,
            'is_record_only': False,
            'is_reverted': is_reverted,
            'is_in_transit': False,
            'is_baseline': ev.kind == 'OPENING',
            'is_executed': not is_reverted,
            'status': 'reverted' if is_reverted else 'active',
        })

    # 2. Position actions (`pos_actions:{owner}`) — manual actions, DCA actions, and `record_only` imports
    dca_execs = load_dca_execs(session, eff_owner)
    dca_by_action_id: dict[str, dict[str, Any]] = {}
    for de in dca_execs:
        aid = str(de.get('action_id') or '').strip()
        if aid:
            dca_by_action_id[aid] = de

    pos_actions = load_position_actions(session, eff_owner)
    for act in pos_actions:
        aid = str(act.get('id') or '').strip()
        if aid:
            seen_action_ids.add(aid)
        linked_dca = dca_by_action_id.get(aid) if aid else None
        raw_type = str(act.get('action_type') or act.get('kind') or '')
        norm_act = _normalize_action(raw_type)
        is_ro = bool(act.get('record_only'))
        is_rev = bool(act.get('reverted'))
        is_transit = str(act.get('settlement_status') or '').lower() == 'in_transit'
        is_base = norm_act == 'baseline'
        qty = _d(act.get('quantity'))
        px = _d(act.get('price'))
        fee = _d(act.get('fee'))
        amt = _d(act.get('amount')) if act.get('amount') not in (None, '') else (qty * px)
        if is_ro:
            src_kind = 'record_only'
            src_label = '仅交易明细'
        elif linked_dca is not None or act.get('dca_plan_id'):
            src_kind = 'dca'
            src_label = '定投执行'
        else:
            src_kind = 'pos_action'
            src_label = '持仓操作'
        status = 'reverted' if is_rev else ('in_transit' if is_transit else 'active')
        dt_bj = _to_bj_datetime(act.get('occurred_at') or act.get('created_at'))
        act_asset_key = _canonical_asset_key(
            raw_key=act.get('asset_key'),
            symbol=str(act.get('symbol') or ''),
            currency=str(act.get('currency') or '').upper(),
            market=act.get('market'),
            platform=act.get('platform'),
            asset_type=act.get('asset_type'),
        )
        act_rel_sym = str(act.get('related_symbol') or '').strip().upper()
        act_cur_u = str(act.get('currency') or '').upper()
        act_plat = str(act.get('platform') or '')
        act_rel_akey = (
            _canonical_asset_key(symbol=act_rel_sym, currency=act_cur_u, platform=act_plat)
            if act_rel_sym and act_rel_sym != act_cur_u
            else ''
        )
        act_intent = str(
            act.get('intent_tag')
            or ('dca' if (linked_dca is not None or act.get('dca_plan_id')) else '')
        ).strip()
        rows.append({
            'id': f'pa:{aid or len(rows)}',
            'action_id': aid or None,
            'asset_key': act_asset_key,
            'related_symbol': act_rel_sym,
            'related_asset_key': act_rel_akey,
            'sub_kind': str(act.get('sub_kind') or '').strip().lower(),
            'intent_tag': act_intent,
            'source_kind': src_kind,
            'source_label': src_label,
            'occurred_at': dt_bj.isoformat() if dt_bj else str(act.get('occurred_at') or ''),
            'occurred_date_bj': dt_bj.date().isoformat() if dt_bj else '',
            '_sort_ts': dt_bj.timestamp() if dt_bj else 0.0,
            'action': norm_act,
            'raw_kind': raw_type,
            'symbol': str(act.get('symbol') or ''),
            'currency': str(act.get('currency') or '').upper(),
            'quantity': _fmt_exact(qty),
            'price': _fmt_exact(px),
            'amount': _fmt_exact(amt),
            'fee': _fmt_exact(fee),
            'fee_currency': str(act.get('fee_currency') or act.get('currency') or '').upper(),
            'platform': str(act.get('platform') or ''),
            'account_name': '',
            'batch_id': act.get('source_batch_id'),
            'source_filename': str(act.get('source_filename') or ''),
            'external_ref': str(act.get('external_ref') or ''),
            'note': str(act.get('note') or ''),
            'is_record_only': is_ro,
            'is_reverted': is_rev,
            'is_in_transit': is_transit,
            'is_baseline': is_base,
            'is_executed': not is_rev,
            'dca_plan_id': act.get('dca_plan_id') or (linked_dca.get('plan_id') if linked_dca else None),
            'status': status,
        })

    # 3. Standalone DCA executions whose `action_id` is NOT already present in `pos_actions`
    for de in dca_execs:
        aid = str(de.get('action_id') or '').strip()
        if aid and aid in seen_action_ids:
            continue
        raw_st = str(de.get('status') or '').strip().lower()
        is_rev = bool(de.get('reverted') or raw_st == 'reverted')
        is_transit = (raw_st == 'awaiting_nav') or (str(de.get('settlement_status') or '').lower() == 'in_transit')
        is_non_exec = raw_st in _NON_EXECUTED_DCA_STATUSES
        raw_qty = de.get('confirmed_quantity') if de.get('confirmed_quantity') not in (None, '') else (de.get('quantity') or de.get('shares'))
        raw_px = de.get('confirmed_price') if de.get('confirmed_price') not in (None, '') else (de.get('price') or de.get('nav'))
        qty = _d(raw_qty)
        px = _d(raw_px)
        fee = _d(de.get('fee'))
        amt = _d(de.get('amount')) if de.get('amount') not in (None, '') else (qty * px)
        dt_raw = (
            de.get('confirmed_at')
            or de.get('deducted_at')
            or de.get('occurred_at')
            or de.get('executed_at')
            or de.get('effective_date')
            or de.get('scheduled_date')
            or de.get('trade_date')
        )
        dt_bj = _to_bj_datetime(dt_raw)
        if is_rev:
            status = 'reverted'
        elif raw_st in {'pending', 'skipped', 'awaiting_nav', 'failed'}:
            status = raw_st
        elif is_transit:
            status = 'in_transit'
        else:
            status = 'active'
        dca_cur_u = str(de.get('currency') or '').upper()
        dca_plat = str(de.get('platform') or '')
        dca_akey = _canonical_asset_key(
            raw_key=de.get('asset_key'),
            symbol=str(de.get('symbol') or ''),
            currency=dca_cur_u,
            market=de.get('market'),
            platform=dca_plat,
            asset_type=de.get('asset_type'),
        )
        rows.append({
            'id': f'dca:{de.get("id") or aid or len(rows)}',
            'action_id': aid or None,
            'asset_key': dca_akey,
            'related_symbol': '',
            'related_asset_key': '',
            'sub_kind': '',
            'intent_tag': str(de.get('intent_tag') or 'dca').strip(),
            'source_kind': 'dca',
            'source_label': '定投执行',
            'occurred_at': dt_bj.isoformat() if dt_bj else str(dt_raw or ''),
            'occurred_date_bj': dt_bj.date().isoformat() if dt_bj else '',
            '_sort_ts': dt_bj.timestamp() if dt_bj else 0.0,
            'action': 'buy',
            'raw_kind': raw_st or 'dca_exec',
            'symbol': str(de.get('symbol') or ''),
            'currency': str(de.get('currency') or '').upper(),
            'quantity': _fmt_exact(qty),
            'price': _fmt_exact(px),
            'amount': _fmt_exact(amt),
            'fee': _fmt_exact(fee),
            'fee_currency': str(de.get('fee_currency') or de.get('currency') or '').upper(),
            'platform': str(de.get('platform') or ''),
            'account_name': '',
            'batch_id': None,
            'source_filename': '',
            'external_ref': str(de.get('external_ref') or ''),
            'note': str(de.get('note') or ''),
            'is_record_only': bool(de.get('record_only')),
            'is_reverted': is_rev,
            'is_in_transit': is_transit,
            'is_baseline': False,
            'is_executed': not is_non_exec and not is_rev,
            'dca_plan_id': de.get('plan_id'),
            'scheduled_date': de.get('scheduled_date'),
            'effective_date': de.get('effective_date'),
            'status': status,
        })

    rows.sort(key=lambda r: float(r.get('_sort_ts') or 0.0), reverse=True)
    for r in rows:
        r.pop('_sort_ts', None)
    return rows


def filter_and_summarize_unified_trades(
    all_rows: list[dict[str, Any]],
    *,
    q: str = '',
    source_kind: str = 'all',
    currency: str = 'all',
    action: str = 'all',
    status: str = 'all',
    batch_id: str = '',
    date_from: str = '',
    date_to: str = '',
    page: int = 1,
    page_size: int = 50,
    include_all: bool = False,
) -> dict[str, Any]:
    q_low = (q or '').strip().lower()
    sk = (source_kind or 'all').strip().lower()
    cur_f = (currency or 'all').strip().upper()
    act_f = (action or 'all').strip().lower()
    st_f = (status or 'all').strip().lower()
    bid_f = (batch_id or '').strip()
    d_from = _parse_filter_date(date_from)
    d_to = _parse_filter_date(date_to)

    filtered: list[dict[str, Any]] = []
    for r in all_rows:
        if sk != 'all' and r['source_kind'] != sk:
            continue
        if cur_f != 'ALL' and r['currency'] != cur_f:
            continue
        if act_f != 'all' and r['action'] != act_f:
            continue
        if st_f != 'all' and r['status'] != st_f:
            continue
        if bid_f and str(r.get('batch_id') or '').strip() != bid_f:
            continue
        if d_from or d_to:
            rd = _parse_filter_date(str(r.get('occurred_date_bj') or '')) or _to_bj_date(r.get('occurred_at'))
            if rd is None:
                continue
            if d_from and rd < d_from:
                continue
            if d_to and rd > d_to:
                continue
        if q_low:
            hay = ' '.join([
                str(r.get('symbol') or ''),
                str(r.get('related_symbol') or ''),
                str(r.get('intent_tag') or ''),
                str(r.get('note') or ''),
                str(r.get('external_ref') or ''),
                str(r.get('source_filename') or ''),
                str(r.get('platform') or ''),
            ]).lower()
            if q_low not in hay:
                continue
        filtered.append(r)

    # Strictly per-currency summaries (never mix currencies or non-monetary fee units!)
    by_cur: dict[str, dict[str, Any]] = {}
    for r in filtered:
        c = r['currency'] or 'UNKNOWN'
        b = by_cur.setdefault(c, {
            'currency': c,
            'count': 0,
            'active_count': 0,
            'record_only_count': 0,
            'reverted_count': 0,
            'in_transit_count': 0,
            'pending_count': 0,
            'buy_amount': Decimal(0),
            'sell_amount': Decimal(0),
            'fee_sum': Decimal(0),
            'dividend_sum': Decimal(0),
            'standalone_fee_sum': Decimal(0),
            'withholding_tax_sum': Decimal(0),
        })
        b['count'] += 1
        if r['is_record_only']:
            b['record_only_count'] += 1
        if r['is_reverted']:
            b['reverted_count'] += 1
            continue
        if r['status'] in {'pending', 'skipped', 'awaiting_nav', 'failed'}:
            b['pending_count'] += 1
            if r['is_in_transit']:
                b['in_transit_count'] += 1
            continue
        if r['is_in_transit']:
            b['in_transit_count'] += 1
        if r['is_baseline']:
            continue
        b['active_count'] += 1
        if not r['is_record_only'] and r.get('is_executed', True):
            amt = _d(r.get('amount'))
            if r['action'] == 'buy':
                b['buy_amount'] += amt
            elif r['action'] == 'sell':
                b['sell_amount'] += amt
            elif r['action'] == 'dividend':
                b['dividend_sum'] += _d(r.get('quantity'))
            elif r['action'] == 'fee':
                charge = _d(r.get('quantity'))
                b['standalone_fee_sum'] += charge
                if r.get('sub_kind') == 'withholding_tax':
                    b['withholding_tax_sum'] += charge
            fc = str(r.get('fee_currency') or '').upper()
            # Only sum same-currency monetary fees (never mix e.g. SOL fee into USDT total!)
            if fc == c and _CUR_CODE_RE.fullmatch(fc):
                b['fee_sum'] += _d(r.get('fee'))

    summary_by_currency = {
        c: {
            'currency': c,
            'count': b['count'],
            'active_count': b['active_count'],
            'record_only_count': b['record_only_count'],
            'reverted_count': b['reverted_count'],
            'in_transit_count': b['in_transit_count'],
            'pending_count': b['pending_count'],
            'buy_amount': _fmt_exact(b['buy_amount']),
            'sell_amount': _fmt_exact(b['sell_amount']),
            'fee_sum': _fmt_exact(b['fee_sum']),
            'dividend_sum': _fmt_exact(b['dividend_sum']),
            'standalone_fee_sum': _fmt_exact(b['standalone_fee_sum']),
            'withholding_tax_sum': _fmt_exact(b['withholding_tax_sum']),
        }
        for c, b in sorted(by_cur.items())
    }

    currencies = sorted({r['currency'] for r in all_rows if r['currency']})
    total = len(filtered)
    if include_all:
        return {
            'items': filtered,
            'total': total,
            'page': 1,
            'page_size': total,
            'total_pages': 1,
            'currencies': currencies,
            'summary_by_currency': summary_by_currency,
        }
    p_sz = max(1, min(500, int(page_size or 50)))
    total_pages = max(1, (total + p_sz - 1) // p_sz)
    cur_page = max(1, min(total_pages, int(page or 1)))
    start = (cur_page - 1) * p_sz
    items = filtered[start:start + p_sz]

    return {
        'items': items,
        'total': total,
        'page': cur_page,
        'page_size': p_sz,
        'total_pages': total_pages,
        'currencies': currencies,
        'summary_by_currency': summary_by_currency,
    }


def render_unified_trades_csv(rows: list[dict[str, Any]]) -> str:
    """Render UTF-8-BOM CSV with full precision & formula-injection neutralization."""
    buf = io.StringIO()
    buf.write('\ufeff')
    w = csv.writer(buf)
    w.writerow([
        '时间(北京时间)', '日期(BJ)', '来源口径', '类型', '状态', '标的', '币种', '数量', '价格', '成交金额',
        '手续费', '费用币种', '仅记录明细', '在途', '已撤销', '基线', '平台', '来源文件', '外部引用ID', '备注',
    ])
    for r in rows:
        w.writerow([
            csv_safe_cell(r.get('occurred_at')),
            csv_safe_cell(r.get('occurred_date_bj')),
            csv_safe_cell(r.get('source_label')),
            csv_safe_cell(r.get('action')),
            csv_safe_cell(r.get('status')),
            csv_safe_cell(r.get('symbol')),
            csv_safe_cell(r.get('currency')),
            csv_safe_cell(r.get('quantity')),
            csv_safe_cell(r.get('price')),
            csv_safe_cell(r.get('amount')),
            csv_safe_cell(r.get('fee')),
            csv_safe_cell(r.get('fee_currency')),
            '是' if r.get('is_record_only') else '否',
            '是' if r.get('is_in_transit') else '否',
            '是' if r.get('is_reverted') else '否',
            '是' if r.get('is_baseline') else '否',
            csv_safe_cell(r.get('platform')),
            csv_safe_cell(r.get('source_filename')),
            csv_safe_cell(r.get('external_ref')),
            csv_safe_cell(r.get('note')),
        ])
    return buf.getvalue()


def render_holdings_and_cash_csv(holding_view: dict[str, Any]) -> str:
    """Render full-scope holdings & cash balances as UTF-8-BOM CSV with formula-injection neutralization."""
    buf = io.StringIO()
    buf.write('\ufeff')
    w = csv.writer(buf)
    w.writerow([
        '记录类型', '来源', '资产类型', '市场', '代码', '币种', '数量', '估值/余额', '成本', '浮盈', '估值时间', '状态/备注',
    ])
    for g in holding_view.get('groups') or []:
        cur = str(g.get('currency') or '').upper()
        cash_val = g.get('cash')
        if cash_val not in (None, '', '0'):
            w.writerow([
                '现金', '组合现金', 'cash', '', cur, cur, '',
                csv_safe_cell(cash_val), '', '', '', '可用现金余额',
            ])
    for p in holding_view.get('positions') or []:
        w.writerow([
            '持仓',
            csv_safe_cell(p.get('source') or p.get('platform') or ''),
            csv_safe_cell(p.get('asset_type') or ''),
            csv_safe_cell(p.get('market') or ''),
            csv_safe_cell(p.get('symbol') or ''),
            csv_safe_cell(p.get('currency') or ''),
            csv_safe_cell(p.get('quantity') or ''),
            csv_safe_cell(p.get('value') or ''),
            csv_safe_cell(p.get('cost') or ''),
            csv_safe_cell(p.get('pnl') or ''),
            csv_safe_cell(p.get('as_of') or ''),
            csv_safe_cell(p.get('note') or ''),
        ])
    return buf.getvalue()
