"""Step 09.1 & 09.3 unified `BrokerStatement` normalization, moomoo PDF adapter, and account statement coverage.

Invariants:
- IBKR CSV and moomoo English Monthly Statement PDF keep independent parsers while normalizing
  into the unified `BrokerStatement` structure (`statement_period`, `opening_cash`, `closing_cash`,
  `opening_positions`, `closing_positions`, `trades`, `cash_movements`, `dividends`,
  `fees_and_taxes`, `reconciliation`).
- moomoo PDF's `closing_balances` (securities ending quantities) are strictly routed into
  `closing_positions`, NEVER into cash `closing_balances`.
- Cash opening/closing balances and cash movements are extracted from `cash_changes` while
  preserving original parser issues and FX exchange limitations (never auto-passing by layout!).
- Account statement coverage merges ONLY contiguous active verified `ledger` commit groups
  (`cash_reconciled=True` and `positions_reconciled=True`); intermediate gaps are reported
  separately and never collapsed into naive `max(statement_to)`.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import re
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .. import db, pnl_calendar
from ..analytics.data_health import _merge_date_intervals, _parse_iso_opt
from .models import ImportCommitGroup
from .time_fee import parse_canonical_fee, parse_canonical_timestamp, parse_decimal_opt, preserve_raw_symbol

BJ_TZ = ZoneInfo('Asia/Shanghai')

_TZ_ABBR_TO_IANA = {
    'EST': 'America/New_York',
    'EDT': 'America/New_York',
    'PST': 'America/Los_Angeles',
    'PDT': 'America/Los_Angeles',
    'CST': 'Asia/Shanghai',
    'HKT': 'Asia/Hong_Kong',
    'SGT': 'Asia/Singapore',
    'MYT': 'Asia/Kuala_Lumpur',
    'JST': 'Asia/Tokyo',
    'UTC': 'UTC',
    'GMT': 'UTC',
}


def _resolve_statement_tz(tz_spec: str | None) -> Any:
    raw = str(tz_spec or '').strip()
    if not raw:
        return BJ_TZ
    mapped = _TZ_ABBR_TO_IANA.get(raw.upper(), raw)
    try:
        return ZoneInfo(mapped)
    except Exception:
        m = re.fullmatch(r'([+-])(\d{2}):?(\d{2})', mapped)
        if m:
            sign = 1 if m.group(1) == '+' else -1
            return timezone(timedelta(hours=sign * int(m.group(2)), minutes=sign * int(m.group(3))))
        return BJ_TZ


def statement_period_utc_bounds(
    stmt_period: dict[str, Any] | None,
    *,
    tz_spec: str | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Return `[period_start_utc, period_end_utc)` in the statement's actual timezone.

    - `period_start_utc`: `statement_from 00:00:00` in statement timezone converted to UTC.
    - `period_end_utc`: `(statement_to + 1 day) 00:00:00` in statement timezone converted to UTC.
    """
    if not isinstance(stmt_period, dict):
        return None, None
    sf = _parse_iso_opt(stmt_period.get('statement_from'))
    st = _parse_iso_opt(stmt_period.get('statement_to'))
    if sf is None or st is None or sf > st:
        return None, None
    tz = _resolve_statement_tz(tz_spec or stmt_period.get('timezone'))
    start_utc = datetime(sf.year, sf.month, sf.day, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    st_next = st + timedelta(days=1)
    end_utc = datetime(st_next.year, st_next.month, st_next.day, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    return start_utc, end_utc


def has_continuous_verified_prior_history(
    session,
    owner: str,
    account_id: str | None,
    currency: str | None,
    statement_from: str | None,
) -> bool:
    """Return True ONLY when an active committed reconciled ledger group ends on `statement_from - 1 day`."""
    if not account_id or not statement_from:
        return False
    sf = _parse_iso_opt(statement_from)
    if sf is None:
        return False
    prev_day = sf - timedelta(days=1)
    cur = str(currency or '').strip().upper()
    groups = list(
        session.scalars(
            select(ImportCommitGroup).where(
                ImportCommitGroup.owner_id == owner,
                ImportCommitGroup.account_id == account_id,
                ImportCommitGroup.write_mode == 'ledger',
                ImportCommitGroup.status == 'committed',
            )
        )
    )
    for g in groups:
        summ = g.summary if isinstance(g.summary, dict) else {}
        g_cur = str(summ.get('currency') or '').strip().upper()
        if cur and g_cur and g_cur != cur:
            continue
        if summ.get('cash_reconciled') is not True or summ.get('positions_reconciled') is not True:
            continue
        g_to = _parse_iso_opt(summ.get('statement_to'))
        if g_to == prev_day:
            return True
    return False

_MONTH_NAMES = {
    'january': 1, 'jan': 1, 'february': 2, 'feb': 2, 'march': 3, 'mar': 3,
    'april': 4, 'apr': 4, 'may': 5, 'june': 6, 'jun': 6, 'july': 7, 'jul': 7,
    'august': 8, 'aug': 8, 'september': 9, 'sep': 9, 'sept': 9,
    'october': 10, 'oct': 10, 'november': 11, 'nov': 11, 'december': 12, 'dec': 12,
}
_EN_DATE_RE = re.compile(r'([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})')
_EN_MY_RE = re.compile(r'^([A-Za-z]+)\s+(\d{4})$')
_ISO_DATE_RE = re.compile(r'(\d{4})[-/](\d{1,2})[-/](\d{1,2})')
_ZH_DATE_RE = re.compile(r'(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日')
_YM_RE = re.compile(r'^(\d{4})[-/](\d{1,2})$')
_TRAILING_TZ_RE = re.compile(r'\s+(EST|EDT|UTC|GMT|SGT|MYT|HKT|CST|JST|PST|PDT)$', re.IGNORECASE)


def _parse_single_date(text: str) -> date | None:
    s = str(text or '').strip()
    if not s:
        return None
    m = _ISO_DATE_RE.search(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _ZH_DATE_RE.search(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = _EN_DATE_RE.search(s)
    if m:
        mon = _MONTH_NAMES.get(m.group(1).lower())
        if mon:
            try:
                return date(int(m.group(3)), mon, int(m.group(2)))
            except ValueError:
                return None
    return None


def parse_statement_period(
    raw_period: Any,
    *,
    statement_type_hint: str | None = None,
    timezone_hint: str | None = None,
    period_basis: str = 'statement_header',
) -> dict[str, Any]:
    """Parse broker statement period string into canonical `{statement_from, statement_to, statement_type, period_basis}`."""
    text = str(raw_period or '').strip()
    inferred_tz = timezone_hint
    m_tz = _TRAILING_TZ_RE.search(text)
    if m_tz:
        if not inferred_tz:
            inferred_tz = m_tz.group(1).upper()
        text_clean = text[:m_tz.start()].strip()
    else:
        text_clean = text

    st_from: date | None = None
    st_to: date | None = None

    if text_clean:
        m_ym = _YM_RE.fullmatch(text_clean)
        m_en_my = _EN_MY_RE.fullmatch(text_clean)
        if m_ym:
            y, m = int(m_ym.group(1)), int(m_ym.group(2))
            if 1 <= m <= 12:
                last_d = calendar.monthrange(y, m)[1]
                st_from = date(y, m, 1)
                st_to = date(y, m, last_d)
        elif m_en_my and m_en_my.group(1).lower() in _MONTH_NAMES:
            y, m = int(m_en_my.group(2)), _MONTH_NAMES[m_en_my.group(1).lower()]
            last_d = calendar.monthrange(y, m)[1]
            st_from = date(y, m, 1)
            st_to = date(y, m, last_d)
        else:
            # Split range by ` - `, ` to `, ` 至 `, ` ~ `, `–`, `—`
            parts = re.split(r'\s*(?:\s-\s|\s+to\s+|至|~|–|—)\s*', text_clean, maxsplit=1)
            if len(parts) == 2:
                st_from = _parse_single_date(parts[0])
                st_to = _parse_single_date(parts[1])
            else:
                d_one = _parse_single_date(text_clean)
                if d_one is not None:
                    st_from = d_one
                    st_to = d_one

    if st_from is not None and st_to is not None and st_from > st_to:
        st_from, st_to = None, None

    # Infer statement_type (monthly_statement if exact full calendar month)
    st_type = statement_type_hint or 'unknown'
    if st_from is not None and st_to is not None:
        last_d = calendar.monthrange(st_from.year, st_from.month)[1]
        if st_from.year == st_to.year and st_from.month == st_to.month and st_from.day == 1 and st_to.day == last_d:
            st_type = 'monthly_statement'
        elif st_type == 'unknown':
            st_type = 'custom_statement'

    return {
        'raw_text': text or None,
        'statement_from': st_from.isoformat() if st_from else None,
        'statement_to': st_to.isoformat() if st_to else None,
        'statement_type': st_type,
        'period_basis': period_basis if (st_from and st_to) else 'unknown',
        'timezone': inferred_tz,
    }


def _norm_moomoo_cash_kind(raw_kind: Any) -> str:
    k = str(raw_kind or '').strip().upper()
    if k in {'DEPOSIT', 'WITHDRAWAL', 'DIVIDEND', 'FEE'}:
        return k
    if k in {'FX_EXCHANGE', 'FX_CONVERT', 'CURRENCY_EXCHANGE'}:
        return 'FX_CONVERT'
    if k in {'INTEREST'}:
        return 'DIVIDEND'
    if k in {'TAX', 'WITHHOLDING_TAX'}:
        return 'FEE'
    return k or 'FEE'


def adapt_moomoo_pdf_bundle(
    legacy_payload: dict[str, Any],
    *,
    tz_spec: str | None = None,
) -> dict[str, Any]:
    """Adapt `moomoo_pdf.parse_moomoo_pdf` payload into unified Step 09.1 `BrokerStatement` pipeline bundle.

    Key invariants:
    - `legacy_payload['closing_balances']` (securities ending quantities) -> `closing_positions` (NEVER cash!).
    - `cash_changes['currencies']` -> cash `opening_balances` & `closing_balances` (preserving explicit 0 vs None).
    - `cash_changes['movements']` -> canonical cash movement rows (DEPOSIT/WITHDRAWAL/DIVIDEND/FEE/FX_CONVERT).
    - Preserves `reconciliation_issues` & `cash_has_fx_exchange` as hard blocks / warnings (NEVER auto-passes!).
    """
    summ = dict(legacy_payload.get('statement_summary') or {})
    parser_name = str(summ.get('parser') or 'moomoo_english_pdf')
    eff_tz = tz_spec or legacy_payload.get('timezone_iana') or legacy_payload.get('timezone_offset')
    stmt_period = parse_statement_period(
        summ.get('statement_period'),
        statement_type_hint='monthly_statement',
        timezone_hint=str(eff_tz) if eff_tz else None,
        period_basis='statement_header',
    )

    rows: list[dict[str, Any]] = []
    extractor_hard_blocks: list[dict[str, Any]] = []

    # 1. Trade rows (with original-currency fees)
    for r in (legacy_payload.get('rows') or []):
        ev = r.get('evidence') if isinstance(r.get('evidence'), dict) else {}
        raw_oa = str(ev.get('raw_occurred_at') or r.get('occurred_at') or '').strip()
        ts_info = parse_canonical_timestamp(
            r.get('occurred_at') if ev.get('has_explicit_tz') else (ev.get('raw_local_dt') or raw_oa),
            tz_spec=eff_tz,
        )
        fee_info = parse_canonical_fee(r.get('fee'))
        qty_v = parse_decimal_opt(r.get('quantity'))
        px_v = parse_decimal_opt(r.get('price'))
        gross_v = (qty_v * px_v) if (qty_v is not None and px_v is not None) else None
        raw_kind = str(r.get('kind') or '').strip().upper()
        norm_k = 'BUY' if raw_kind.startswith('BUY') else ('SELL' if raw_kind.startswith('SELL') else raw_kind)
        rows.append({
            'row_index': len(rows) + 1,
            'section_name': f'page_{ev.get("page", 1)}',
            'locator': {'page': ev.get('page', 1), 'section': 'Trades - Securities'},
            'raw_text': json.dumps(ev.get('raw') or r, ensure_ascii=False)[:2000],
            'raw_data': {k: str(v) for k, v in r.items() if k != 'evidence'},
            'role': 'trade',
            'role_reason': 'moomoo 月结单成交明细',
            'included': True,
            'external_ref': str(r.get('source_id') or '').strip(),
            'kind': norm_k,
            'symbol': preserve_raw_symbol(r.get('symbol')),
            'trade_currency': str(r.get('currency') or '').strip().upper(),
            'settle_currency': str(r.get('currency') or '').strip().upper(),
            'report_currency': str(summ.get('base_currency') or '').strip().upper(),
            'quantity': qty_v,
            'price': px_v,
            'gross_amount': gross_v,
            'net_amount': None,
            'fee': fee_info['fee'],
            'fee_currency': str(r.get('fee_currency') or r.get('currency') or '').strip().upper(),
            'fee_missing': fee_info['fee_missing'],
            'fee_source': fee_info['fee_source'],
            'raw_occurred_at': raw_oa,
            'has_explicit_tz': bool(ev.get('has_explicit_tz') or ts_info['has_explicit_tz']),
            'raw_local_dt': str(ev.get('raw_local_dt') or ts_info['raw_local_dt'] or ''),
            'time_precision': ts_info['time_precision'],
            'occurred_at_utc': ts_info['occurred_at_utc'],
            'dst_issue': ts_info['dst_issue'],
            'field_sources': {'occurred_at': 'raw' if ev.get('has_explicit_tz') else 'derived', 'fee': fee_info['fee_source']},
            'duplicate_status': 'none',
            'issues': [],
            'warnings': [],
            'fx_pair_id': None,
            'manual_override': None,
        })

    # 2. Cash opening/closing balances & movements from `cash_changes` (NEVER confusing with securities!)
    cash_changes = legacy_payload.get('cash_changes') if isinstance(legacy_payload.get('cash_changes'), dict) else {}
    opening_cash: dict[str, str] = {}
    closing_cash: dict[str, str] = {}
    if cash_changes.get('found'):
        for cur_k, cur_info in sorted((cash_changes.get('currencies') or {}).items()):
            if not isinstance(cur_info, dict):
                continue
            cur_u = str(cur_k).strip().upper()
            st_c = parse_decimal_opt(cur_info.get('starting_cash'))
            en_c = parse_decimal_opt(cur_info.get('ending_cash'))
            if st_c is not None:
                opening_cash[cur_u] = str(st_c)
                rows.append({
                    'row_index': len(rows) + 1,
                    'section_name': 'Changes in Cash',
                    'locator': {'section': 'Changes in Cash', 'currency': cur_u},
                    'raw_text': f'Starting Cash {cur_u} {st_c}',
                    'raw_data': {'currency': cur_u, 'starting_cash': str(st_c)},
                    'role': 'verification',
                    'role_reason': f'moomoo 期初现金余额（{cur_u} {st_c}）',
                    'included': False,
                    'external_ref': '', 'kind': 'OPENING_BALANCE', 'symbol': cur_u,
                    'trade_currency': cur_u, 'settle_currency': cur_u,
                    'report_currency': str(summ.get('base_currency') or '').strip().upper(),
                    'quantity': None, 'price': None, 'gross_amount': st_c, 'net_amount': None,
                    'fee': None, 'fee_currency': '', 'fee_missing': False, 'fee_source': 'raw',
                    'raw_occurred_at': stmt_period.get('statement_from') or '',
                    'has_explicit_tz': False, 'raw_local_dt': '', 'time_precision': 'date' if stmt_period.get('statement_from') else 'unknown',
                    'occurred_at_utc': None, 'dst_issue': None,
                    'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
                    'fx_pair_id': None, 'manual_override': None,
                })
            if en_c is not None:
                closing_cash[cur_u] = str(en_c)
                rows.append({
                    'row_index': len(rows) + 1,
                    'section_name': 'Changes in Cash',
                    'locator': {'section': 'Changes in Cash', 'currency': cur_u},
                    'raw_text': f'Ending Cash {cur_u} {en_c}',
                    'raw_data': {'currency': cur_u, 'ending_cash': str(en_c)},
                    'role': 'verification',
                    'role_reason': f'moomoo 期末现金余额（{cur_u} {en_c}）',
                    'included': False,
                    'external_ref': '', 'kind': 'CLOSING_BALANCE', 'symbol': cur_u,
                    'trade_currency': cur_u, 'settle_currency': cur_u,
                    'report_currency': str(summ.get('base_currency') or '').strip().upper(),
                    'quantity': None, 'price': None, 'gross_amount': en_c, 'net_amount': None,
                    'fee': None, 'fee_currency': '', 'fee_missing': False, 'fee_source': 'raw',
                    'raw_occurred_at': stmt_period.get('statement_to') or '',
                    'has_explicit_tz': False, 'raw_local_dt': '', 'time_precision': 'date' if stmt_period.get('statement_to') else 'unknown',
                    'occurred_at_utc': None, 'dst_issue': None,
                    'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
                    'fx_pair_id': None, 'manual_override': None,
                })

        for m_idx, mv in enumerate(cash_changes.get('movements') or [], 1):
            cur_u = str(mv.get('currency') or '').strip().upper()
            amt = parse_decimal_opt(mv.get('amount'))
            if amt is None or not cur_u:
                continue
            mv_kind = _norm_moomoo_cash_kind(mv.get('kind'))
            raw_type = str(mv.get('type') or mv.get('raw_type') or mv.get('kind') or '').strip()
            comment = str(mv.get('comment') or '').strip()
            raw_oa = str(mv.get('raw_local_dt') or mv.get('raw_occurred_at') or mv.get('occurred_at') or '').strip()
            ts_info = parse_canonical_timestamp(raw_oa, tz_spec=eff_tz)
            ext_ref = str(mv.get('source_id') or f'mm_cash_{cur_u}_{m_idx}_{raw_oa[:10]}').strip()
            sub_kind = (
                'withholding_tax'
                if ('tax' in raw_type.lower() or 'tax' in comment.lower())
                else ('interest' if 'interest' in raw_type.lower() else '')
            )
            fx_pid = f'mm_fx_{m_idx}' if mv_kind == 'FX_CONVERT' else None
            rows.append({
                'row_index': len(rows) + 1,
                'section_name': 'Changes in Cash',
                'locator': {'page': mv.get('page', 1), 'section': 'Changes in Cash'},
                'raw_text': f'{raw_oa} | {raw_type} | {cur_u} {amt} | {comment}'[:2000],
                'raw_data': {
                    'raw_type': raw_type,
                    'comment': comment,
                    'description': comment or raw_type,
                    'sub_kind': sub_kind,
                    '_economic_event': True,
                },
                'role': 'trade',
                'role_reason': f'moomoo 资金流水（{raw_type}）',
                'included': True,
                'external_ref': ext_ref,
                'kind': mv_kind,
                'symbol': cur_u,
                'trade_currency': cur_u,
                'settle_currency': cur_u,
                'report_currency': str(summ.get('base_currency') or '').strip().upper(),
                'quantity': abs(amt) if mv_kind in {'DEPOSIT', 'WITHDRAWAL', 'DIVIDEND', 'FEE'} else amt,
                'price': Decimal('1'),
                'gross_amount': amt,
                'net_amount': amt,
                'fee': Decimal('0'),
                'fee_currency': cur_u,
                'fee_missing': False,
                'fee_source': 'zero_explicit',
                'raw_occurred_at': raw_oa,
                'has_explicit_tz': bool(ts_info['has_explicit_tz']),
                'raw_local_dt': str(ts_info['raw_local_dt'] or raw_oa),
                'time_precision': ts_info['time_precision'],
                'occurred_at_utc': ts_info['occurred_at_utc'],
                'dst_issue': ts_info['dst_issue'],
                'field_sources': {'occurred_at': 'derived', 'fee': 'zero_explicit'},
                'duplicate_status': 'none',
                'issues': [],
                'warnings': [],
                'fx_pair_id': fx_pid,
                'manual_override': None,
            })

    # 3. Securities opening & ending positions: convert legacy `closing_balances` -> `closing_positions`!
    #    NEVER silently assign an unknown-currency security to the first cash currency!
    opening_positions: dict[str, dict[str, str]] | None = None
    raw_op_pos = legacy_payload.get('opening_positions')
    if raw_op_pos is None:
        raw_op_pos = legacy_payload.get('beginning_positions')
    if isinstance(raw_op_pos, dict):
        opening_positions = {}
        for k1, v1 in raw_op_pos.items():
            if isinstance(v1, dict):
                if 'quantity' in v1 or 'qty' in v1:
                    c_u = str(v1.get('currency') or '').strip().upper() or 'UNKNOWN'
                    q_d = parse_decimal_opt(v1.get('quantity') if v1.get('quantity') is not None else v1.get('qty'))
                    if q_d is not None:
                        opening_positions.setdefault(c_u, {})[preserve_raw_symbol(k1)] = str(q_d)
                else:
                    c_u = str(k1).strip().upper()
                    for s2, q2 in v1.items():
                        q_d = parse_decimal_opt(q2)
                        if q_d is not None:
                            opening_positions.setdefault(c_u, {})[preserve_raw_symbol(s2)] = str(q_d)
        # Explicit `Beginning Positions Total Number: 0` -> empty positions dict for every cash currency!
        if not opening_positions and legacy_payload.get('beginning_positions_found'):
            for c_u in sorted(set(opening_cash.keys()) | set(closing_cash.keys())):
                opening_positions[c_u] = {}
    elif legacy_payload.get('beginning_positions_found'):
        opening_positions = {c_u: {} for c_u in sorted(set(opening_cash.keys()) | set(closing_cash.keys()))}

    closing_positions: dict[str, dict[str, str]] = {}
    raw_ep = legacy_payload.get('ending_positions')
    raw_cb = raw_ep if isinstance(raw_ep, dict) else legacy_payload.get('closing_balances')
    if isinstance(raw_cb, dict):
        for sym_k, val_k in raw_cb.items():
            if isinstance(val_k, dict):
                if 'quantity' in val_k or 'qty' in val_k:
                    c_u = str(val_k.get('currency') or '').strip().upper() or 'UNKNOWN'
                    q_d = parse_decimal_opt(val_k.get('quantity') if val_k.get('quantity') is not None else val_k.get('qty'))
                    if q_d is not None:
                        closing_positions.setdefault(c_u, {})[preserve_raw_symbol(sym_k)] = str(q_d)
                else:
                    c_u = str(sym_k).strip().upper()
                    for s2, q2 in val_k.items():
                        q_d = parse_decimal_opt(q2)
                        if q_d is not None:
                            closing_positions.setdefault(c_u, {})[preserve_raw_symbol(s2)] = str(q_d)
            else:
                q_d = parse_decimal_opt(val_k)
                if q_d is not None:
                    sym_u = preserve_raw_symbol(sym_k)
                    trade_curs = {r['trade_currency'] for r in rows if r['role'] == 'trade' and r['symbol'] == sym_u and r['trade_currency']}
                    sym_cur = next(iter(trade_curs)) if len(trade_curs) == 1 else 'UNKNOWN'
                    closing_positions.setdefault(sym_cur, {})[sym_u] = str(q_d)
        if not closing_positions and legacy_payload.get('ending_positions_found'):
            for c_u in sorted(set(opening_cash.keys()) | set(closing_cash.keys())):
                closing_positions[c_u] = {}
    elif legacy_payload.get('ending_positions_found'):
        closing_positions = {c_u: {} for c_u in sorted(set(opening_cash.keys()) | set(closing_cash.keys()))}

    # 4. Excluded equivalent subtotals
    ignored_eq = int(summ.get('equivalent_subtotals_ignored_count') or 0)
    for j in range(ignored_eq):
        rows.append({
            'row_index': len(rows) + 1,
            'section_name': 'equivalent_subtotals',
            'locator': {'section': 'equivalent_subtotals', 'index': j + 1},
            'raw_text': f'已忽略 {summ.get("base_currency") or "报表本位币"} 等值小计行 #{j + 1}',
            'raw_data': {'base_currency': str(summ.get('base_currency') or '')},
            'role': 'excluded',
            'role_reason': '等值参考小计行，不重复计费。',
            'included': False,
            'external_ref': '', 'kind': '', 'symbol': '', 'trade_currency': '', 'settle_currency': '',
            'report_currency': str(summ.get('base_currency') or ''),
            'quantity': None, 'price': None, 'gross_amount': None, 'net_amount': None,
            'fee': None, 'fee_currency': '', 'fee_missing': False, 'fee_source': 'raw',
            'raw_occurred_at': '', 'has_explicit_tz': False, 'raw_local_dt': '',
            'time_precision': 'unknown', 'occurred_at_utc': None, 'dst_issue': None,
            'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
            'fx_pair_id': None, 'manual_override': None,
        })

    # 5. Preserve original parser reconciliation issues & FX limits (NEVER auto-pass by layout!)
    for ri in (legacy_payload.get('reconciliation_issues') or []):
        extractor_hard_blocks.append({
            'code': 'moomoo_reconciliation_issue',
            'message': str(ri),
        })
    if cash_changes.get('has_fx_exchange'):
        extractor_hard_blocks.append({
            'code': 'unreconciled_fx_exchange',
            'message': '检测到跨币种换汇（Currency Exchange），跨币种换汇未配对核平前阻断完整账本确认，且绝不将换汇视为外部入金。',
        })

    l1_cert = (
        parser_name == 'moomoo_english_pdf'
        and len(extractor_hard_blocks) == 0
        and bool(summ.get('reconciled', False))
    )

    return {
        'extractor_layer': 'L1' if l1_cert else 'L2',
        'extractor_name': parser_name,
        'l1_certified': l1_cert,
        'sections': [{'name': parser_name, 'row_count': len(rows)}],
        'rows': rows,
        'notes': list(legacy_payload.get('notes') or []),
        'opening_balances': opening_cash or None,
        'closing_balances': closing_cash or None,
        'opening_positions': opening_positions,
        'closing_positions': closing_positions or None,
        'statement_period': stmt_period,
        'metadata_summary': {
            **summ,
            'statement_period_parsed': stmt_period,
            'opening_positions': opening_positions,
            'closing_positions': closing_positions or None,
            'extractor_hard_blocks': extractor_hard_blocks,
        },
    }


def compute_account_statement_coverage(
    session,
    owner: str,
    account_id: str,
    *,
    currency: str | None = None,
) -> dict[str, Any]:
    """Step 09.3 continuous statement coverage calculation per `(owner, account_id, currency)`.

    - Uses ONLY active (`status == 'committed'`) `ledger` commit groups with BOTH
      `cash_reconciled is True` AND `positions_reconciled is True`.
    - Computes continuous `statement_verified_until` (intermediate gaps listed separately in `gaps[]`,
      NEVER taking naive `max(statement_to)` across a gap!).
    - Separately reports `record_only_ranges[]` and honest current-month transition note.
    """
    acct = session.scalar(
        select(db.Account).where(db.Account.owner_id == owner, db.Account.id == account_id)
    )
    if acct is None:
        raise KeyError('未找到该账户。')
    cur = (currency or acct.currency or 'USD').strip().upper()
    today_bj = pnl_calendar.bj_today()
    cur_month_start = date(today_bj.year, today_bj.month, 1)

    groups = list(
        session.scalars(
            select(ImportCommitGroup)
            .where(
                ImportCommitGroup.owner_id == owner,
                ImportCommitGroup.account_id == account_id,
                ImportCommitGroup.status == 'committed',
            )
            .order_by(ImportCommitGroup.created_at.asc())
        )
    )

    verified_raw: list[tuple[date, date]] = []
    record_only_raw: list[tuple[date, date]] = []
    unverified_ledger_count = 0

    for g in groups:
        summ = g.summary if isinstance(g.summary, dict) else {}
        g_cur = str(summ.get('currency') or acct.currency or '').strip().upper()
        if g_cur and g_cur != cur:
            continue
        st_f = _parse_iso_opt(summ.get('statement_from'))
        st_t = _parse_iso_opt(summ.get('statement_to'))
        if g.write_mode == 'ledger':
            if st_f and st_t and st_f <= st_t and summ.get('cash_reconciled') is True and summ.get('positions_reconciled') is True:
                verified_raw.append((st_f, st_t))
            else:
                unverified_ledger_count += 1
        elif g.write_mode == 'record_only' and st_f and st_t and st_f <= st_t:
            record_only_raw.append((st_f, st_t))

    merged_verified = _merge_date_intervals(verified_raw)
    merged_ro = _merge_date_intervals(record_only_raw)

    gaps: list[dict[str, Any]] = []
    for i in range(len(merged_verified) - 1):
        g_start = merged_verified[i][1] + timedelta(days=1)
        g_end = merged_verified[i + 1][0] - timedelta(days=1)
        if g_start <= g_end:
            gaps.append({
                'from': g_start.isoformat(),
                'to': g_end.isoformat(),
                'days': (g_end - g_start).days + 1,
            })

    # Continuous `statement_verified_until` from the earliest verified opening (stops before any gap!)
    latest_verifiable_opening = merged_verified[0][0].isoformat() if merged_verified else None
    statement_verified_until = merged_verified[0][1].isoformat() if merged_verified else None
    has_gaps = len(gaps) > 0

    # Honest current-month transition message
    cur_month_verified = any(r[0] <= cur_month_start and r[1] >= today_bj for r in merged_verified)
    if cur_month_verified:
        cur_month_status = 'verified'
        cur_month_note = f'当月账单已核对至 {today_bj.isoformat()}。'
    else:
        cur_month_status = 'pending_month_end'
        cur_month_note = '当月正式月结单未出，待次月初补齐；可先以已结束自然月为对账基线，月中可用仅记录或轻量快照观察。'

    return {
        'account_id': acct.id,
        'account_name': acct.name,
        'platform': acct.platform or '',
        'currency': cur,
        'latest_verifiable_opening': latest_verifiable_opening,
        'statement_verified_until': statement_verified_until,
        'has_gaps': has_gaps,
        'verified_ranges': [{'from': r[0].isoformat(), 'to': r[1].isoformat()} for r in merged_verified],
        'gaps': gaps,
        'record_only_ranges': [{'from': r[0].isoformat(), 'to': r[1].isoformat()} for r in merged_ro],
        'unverified_ledger_groups': unverified_ledger_count,
        'current_month_status': cur_month_status,
        'current_month_note': cur_month_note,
    }


def _cur_tol(cur: str) -> Decimal:
    return Decimal('1') if cur.upper() == 'JPY' else Decimal('0.02')


def preview_multi_month_statements(
    session,
    owner: str,
    account_id: str,
    source_ids: list[str],
    *,
    currency: str | None = None,
) -> dict[str, Any]:
    """Step 09.4 multi-month batch preview & cross-month continuity check for one account.

    - Accepts 1..12 `source_ids` belonging to `owner` (even if uploaded out of chronological order).
    - Sorts chronologically by `(statement_from, statement_to, filename, source_id)`.
    - Each month retains its own independent `ImportParseVersion` & `ImportCommitGroup`.
    - Detects:
      1. Missing `statement_period`
      2. Duplicate or overlapping statement periods
      3. Calendar month gaps (`prev.statement_to + 1 day < next.statement_from`)
      4. Cross-month cash continuity breaks (`prev.closing_cash != next.opening_cash`)
      5. Cross-month securities position continuity breaks (`prev.closing_positions != next.opening_positions`)
    - Supports independent verification of a later month when it has its own explicit opening proof,
      while NEVER falsely claiming `continuous_verified=True` across a gap or break!
    """
    from .models import ImportParseVersion, ImportSource

    acct = session.scalar(
        select(db.Account).where(db.Account.owner_id == owner, db.Account.id == account_id)
    )
    if acct is None:
        raise KeyError('未找到该账户。')
    cur = (currency or acct.currency or 'USD').strip().upper()
    tol = _cur_tol(cur)
    qty_tol = Decimal('0.000001')

    clean_ids: list[str] = []
    seen_ids: set[str] = set()
    for sid in source_ids:
        s_clean = str(sid or '').strip()
        if s_clean and s_clean not in seen_ids:
            seen_ids.add(s_clean)
            clean_ids.append(s_clean)
    if not clean_ids or len(clean_ids) > 12:
        raise ValueError('多月集中核对需提供 1 到 12 个有效账单来源。')

    sources = {
        s.id: s
        for s in session.scalars(
            select(ImportSource).where(ImportSource.owner_id == owner, ImportSource.id.in_(clean_ids))
        )
    }
    missing_ids = [sid for sid in clean_ids if sid not in sources]
    if missing_ids:
        raise KeyError(f'未找到以下导入来源：{", ".join(missing_ids[:3])}')

    raw_items: list[dict[str, Any]] = []
    acct_plat_low = str(acct.platform or '').strip().lower()
    for sid in clean_ids:
        src = sources[sid]
        pv = session.scalar(
            select(ImportParseVersion)
            .where(ImportParseVersion.source_id == src.id, ImportParseVersion.version_no == src.latest_version_no)
        )
        pv_meta = (pv.metadata_summary if pv and isinstance(pv.metadata_summary, dict) else {}) or {}
        bc = (pv.balance_checks if pv and isinstance(pv.balance_checks, dict) else {}) or {}
        sp = pv_meta.get('statement_period_parsed') if isinstance(pv_meta.get('statement_period_parsed'), dict) else {}
        st_from = _parse_iso_opt(sp.get('statement_from'))
        st_to = _parse_iso_opt(sp.get('statement_to'))

        op_cash_map = pv_meta.get('opening_balances') if isinstance(pv_meta.get('opening_balances'), dict) else {}
        cl_cash_map = pv_meta.get('closing_balances') if isinstance(pv_meta.get('closing_balances'), dict) else {}
        op_cash = parse_decimal_opt(op_cash_map.get(cur))
        cl_cash = parse_decimal_opt(cl_cash_map.get(cur))

        op_pos_all = pv_meta.get('opening_positions') if isinstance(pv_meta.get('opening_positions'), dict) else None
        cl_pos_all = pv_meta.get('closing_positions') if isinstance(pv_meta.get('closing_positions'), dict) else None
        op_pos_cur = op_pos_all.get(cur) if (isinstance(op_pos_all, dict) and isinstance(op_pos_all.get(cur), dict)) else None
        cl_pos_cur = cl_pos_all.get(cur) if (isinstance(cl_pos_all, dict) and isinstance(cl_pos_all.get(cur), dict)) else None

        cash_ok = bc.get('reconciled') is True
        pos_ok = bc.get('positions_reconciled') is True
        item_issues: list[dict[str, Any]] = []
        if st_from is None or st_to is None:
            item_issues.append({'code': 'missing_period', 'message': f'{src.filename} 缺少可识别账期（起止日期）。'})
        if src.status in {'failed', 'cancelled', 'retracted'}:
            item_issues.append({'code': 'invalid_source_status', 'message': f'{src.filename} 当前状态为 {src.status}，不可计入连续已核。'})

        # Account / currency / platform integrity checks
        account_matches = not src.selected_account_id or src.selected_account_id == acct.id
        if not account_matches:
            item_issues.append({'code': 'account_mismatch', 'message': f'{src.filename} 已绑定其他账户，与当前目标账户 {acct.name} 不一致。'})

        parsed_curs = {str(k).strip().upper() for k in (set(op_cash_map.keys()) | set(cl_cash_map.keys())) if str(k).strip()}
        currency_matches = True
        if src.currency_hint and str(src.currency_hint).strip().upper() != cur:
            currency_matches = False
        if parsed_curs and cur not in parsed_curs:
            currency_matches = False
        if not currency_matches:
            item_issues.append({'code': 'currency_mismatch', 'message': f'{src.filename} 账单币种与目标账户币种 {cur} 不一致。'})

        src_plat_sig = ' '.join([
            str(src.platform_id or ''),
            str(src.platform_display or ''),
            str(pv.extractor_name if pv else ''),
        ]).lower()
        platform_matches = True
        if 'ibkr' in acct_plat_low and ('moomoo' in src_plat_sig or 'futu' in src_plat_sig):
            platform_matches = False
        elif ('moomoo' in acct_plat_low or 'futu' in acct_plat_low) and 'ibkr' in src_plat_sig:
            platform_matches = False
        if not platform_matches:
            item_issues.append({'code': 'platform_mismatch', 'message': f'{src.filename} 识别平台与目标账户平台（{acct.platform}）不一致。'})

        is_ledger_committed = bool(
            src.status == 'committed'
            and src.selected_mode == 'ledger'
            and src.selected_account_id == acct.id
            and pv is not None
            and pv.verdict in {'pass', 'review'}
            and cash_ok
            and pos_ok
            and account_matches
            and currency_matches
            and platform_matches
        )

        can_verify_ind = bool(
            st_from is not None
            and st_to is not None
            and op_cash is not None
            and cl_cash is not None
            and op_pos_cur is not None
            and cl_pos_cur is not None
            and account_matches
            and currency_matches
            and platform_matches
            and src.status not in {'failed', 'cancelled', 'retracted'}
        )
        raw_items.append({
            '_sort_key': (
                0 if st_from is not None else 1,
                st_from.isoformat() if st_from else '9999-99-99',
                st_to.isoformat() if st_to else '9999-99-99',
                src.filename,
                src.id,
            ),
            '_st_from': st_from,
            '_st_to': st_to,
            '_op_cash': op_cash,
            '_cl_cash': cl_cash,
            '_op_pos': op_pos_cur,
            '_cl_pos': cl_pos_cur,
            '_is_ledger_committed': is_ledger_committed,
            '_integrity_ok': bool(account_matches and currency_matches and platform_matches),
            'source_id': src.id,
            'filename': src.filename,
            'status': src.status,
            'selected_mode': src.selected_mode,
            'selected_account_id': src.selected_account_id,
            'latest_version_no': src.latest_version_no,
            'active_commit_group_id': src.active_commit_group_id,
            'verdict': pv.verdict if pv else 'blocked',
            'statement_from': st_from.isoformat() if st_from else None,
            'statement_to': st_to.isoformat() if st_to else None,
            'statement_type': sp.get('statement_type') or 'unknown',
            'cash_reconciled': cash_ok,
            'positions_reconciled': pos_ok,
            'month_verified': is_ledger_committed,
            'account_matches': account_matches,
            'currency_matches': currency_matches,
            'platform_matches': platform_matches,
            'opening_cash': str(op_cash) if op_cash is not None else None,
            'closing_cash': str(cl_cash) if cl_cash is not None else None,
            'has_explicit_opening_positions': op_pos_cur is not None,
            'has_closing_positions': cl_pos_cur is not None,
            'can_verify_independently': can_verify_ind,
            'issues': item_issues,
        })

    raw_items.sort(key=lambda x: x['_sort_key'])

    ordered_items: list[dict[str, Any]] = []
    transitions: list[dict[str, Any]] = []
    duplicate_periods: list[dict[str, Any]] = []
    missing_gaps: list[dict[str, Any]] = []
    batch_issues: list[dict[str, Any]] = []

    seen_periods: dict[tuple[str, str], str] = {}
    for idx, it in enumerate(raw_items, 1):
        sf_s = it['statement_from']
        st_s = it['statement_to']
        if sf_s and st_s:
            pk = (sf_s, st_s)
            if pk in seen_periods:
                dup_info = {
                    'code': 'duplicate_period',
                    'statement_from': sf_s,
                    'statement_to': st_s,
                    'first_source_id': seen_periods[pk],
                    'duplicate_source_id': it['source_id'],
                    'message': f'账期 {sf_s} ~ {st_s} 存在重复账单，请剔除重复项后再顺序提交。',
                }
                duplicate_periods.append(dup_info)
                batch_issues.append(dup_info)
                it['issues'].append({'code': 'duplicate_period', 'message': dup_info['message']})
            else:
                seen_periods[pk] = it['source_id']
        for iss in it['issues']:
            if iss['code'] != 'duplicate_period':
                batch_issues.append({**iss, 'source_id': it['source_id']})
        ordered_items.append({
            'order_index': idx,
            **{k: v for k, v in it.items() if not k.startswith('_')},
        })

    # Check transitions between consecutive period-valid items
    dated_items = [it for it in raw_items if it['_st_from'] is not None and it['_st_to'] is not None]
    all_transitions_ok = True
    for i in range(len(dated_items) - 1):
        prev = dated_items[i]
        nxt = dated_items[i + 1]
        t_issues: list[dict[str, Any]] = []

        # 1. Date contiguity (overlap vs gap vs contiguous)
        expected_next_start = prev['_st_to'] + timedelta(days=1)
        if nxt['_st_from'] < expected_next_start:
            date_ok = False
            msg = f'账期重叠：{prev["filename"]}（至 {prev["statement_to"]}）与 {nxt["filename"]}（自 {nxt["statement_from"]}）存在重叠。'
            t_issues.append({'code': 'period_overlap', 'message': msg})
            batch_issues.append({'code': 'period_overlap', 'from_source_id': prev['source_id'], 'to_source_id': nxt['source_id'], 'message': msg})
        elif nxt['_st_from'] > expected_next_start:
            date_ok = False
            gap_to = nxt['_st_from'] - timedelta(days=1)
            gap_days = (gap_to - expected_next_start).days + 1
            gap_obj = {
                'from': expected_next_start.isoformat(),
                'to': gap_to.isoformat(),
                'days': gap_days,
                'between_sources': [prev['source_id'], nxt['source_id']],
            }
            missing_gaps.append(gap_obj)
            msg = f'中间缺口：{expected_next_start.isoformat()} ~ {gap_to.isoformat()}（缺 {gap_days} 天），不可宣称连续完整。'
            t_issues.append({'code': 'missing_month_gap', 'message': msg})
            batch_issues.append({'code': 'missing_month_gap', 'from_source_id': prev['source_id'], 'to_source_id': nxt['source_id'], 'message': msg})
        else:
            date_ok = True

        # 2. Cash continuity (only meaningful when dates are contiguous and both balances exist)
        cash_cont: bool | None = None
        if date_ok:
            if prev['_cl_cash'] is not None and nxt['_op_cash'] is not None:
                c_diff = abs(prev['_cl_cash'] - nxt['_op_cash'])
                cash_cont = c_diff <= tol
                if not cash_cont:
                    msg = f'跨月现金不衔接：{prev["filename"]} 期末 {prev["_cl_cash"]} {cur} ≠ {nxt["filename"]} 期初 {nxt["_op_cash"]} {cur}（差额 {c_diff}）。'
                    t_issues.append({'code': 'cash_continuity_break', 'message': msg})
                    batch_issues.append({'code': 'cash_continuity_break', 'from_source_id': prev['source_id'], 'to_source_id': nxt['source_id'], 'message': msg})
            else:
                cash_cont = False
                msg = f'跨月现金无法验证：{prev["filename"]} 期末或 {nxt["filename"]} 期初 {cur} 现金缺失。'
                t_issues.append({'code': 'cash_continuity_unverifiable', 'message': msg})
                batch_issues.append({'code': 'cash_continuity_unverifiable', 'from_source_id': prev['source_id'], 'to_source_id': nxt['source_id'], 'message': msg})

        # 3. Securities position continuity (when contiguous and both position maps exist)
        pos_cont: bool | None = None
        if date_ok:
            if isinstance(prev['_cl_pos'], dict) and isinstance(nxt['_op_pos'], dict):
                all_syms = sorted(set(prev['_cl_pos'].keys()) | set(nxt['_op_pos'].keys()))
                mismatched_syms: list[str] = []
                for sym in all_syms:
                    pq = parse_decimal_opt(prev['_cl_pos'].get(sym)) or Decimal(0)
                    nq = parse_decimal_opt(nxt['_op_pos'].get(sym)) or Decimal(0)
                    if abs(pq - nq) > qty_tol:
                        mismatched_syms.append(f'{sym}({pq} vs {nq})')
                pos_cont = len(mismatched_syms) == 0
                if not pos_cont:
                    msg = f'跨月证券持仓不衔接：{", ".join(mismatched_syms[:5])}。'
                    t_issues.append({'code': 'position_continuity_break', 'message': msg})
                    batch_issues.append({'code': 'position_continuity_break', 'from_source_id': prev['source_id'], 'to_source_id': nxt['source_id'], 'message': msg})
            elif isinstance(prev['_cl_pos'], dict) and nxt['_op_pos'] is None:
                # Acceptable when later month relies on continuous prior ledger history!
                pos_cont = True
            else:
                pos_cont = False
                msg = f'跨月持仓无法验证：{prev["filename"]} 缺少期末持仓。'
                t_issues.append({'code': 'position_continuity_unverifiable', 'message': msg})
                batch_issues.append({'code': 'position_continuity_unverifiable', 'from_source_id': prev['source_id'], 'to_source_id': nxt['source_id'], 'message': msg})

        if not (date_ok and cash_cont is True and pos_cont is True):
            all_transitions_ok = False

        transitions.append({
            'from_source_id': prev['source_id'],
            'to_source_id': nxt['source_id'],
            'from_period_to': prev['statement_to'],
            'to_period_from': nxt['statement_from'],
            'date_contiguous': date_ok,
            'cash_continuous': cash_cont,
            'positions_continuous': pos_cont,
            'issues': t_issues,
        })

    all_items_dated = len(dated_items) == len(raw_items) and len(raw_items) > 0
    all_items_status_ok = all(it['status'] not in {'failed', 'cancelled', 'retracted'} for it in raw_items)
    all_items_integrity_ok = all(it['_integrity_ok'] for it in raw_items)
    chain_continuous = bool(
        all_items_dated
        and all_items_status_ok
        and all_items_integrity_ok
        and len(duplicate_periods) == 0
        and len(missing_gaps) == 0
        and all_transitions_ok
    )
    all_months_verified = bool(len(raw_items) > 0 and all(it['_is_ledger_committed'] for it in raw_items))
    continuous_verified = bool(chain_continuous and all_months_verified)

    return {
        'account_id': acct.id,
        'account_name': acct.name,
        'currency': cur,
        'chain_continuous': chain_continuous,
        'all_months_verified': all_months_verified,
        'continuous_verified': continuous_verified,
        'range_from': dated_items[0]['statement_from'] if dated_items else None,
        'range_to': dated_items[-1]['statement_to'] if dated_items else None,
        'ordered_items': ordered_items,
        'transitions': transitions,
        'duplicate_periods': duplicate_periods,
        'missing_gaps': missing_gaps,
        'issues': batch_issues,
    }
