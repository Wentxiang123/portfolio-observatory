"""moomoo English Monthly Statement PDF parser (A1).

Key invariants:
- Recognizes `Monthly Statement of Universal Account` / `Trades - Securities` English layout.
- Handles cross-page wraps cleanly (trade header/row on page N, `<CUR> Total Subtotal:` and
  `<BASE> Equivalent Subtotal:` continuing at the top of page N+1).
- Extracts fees strictly from original-currency `<CUR> Total Subtotal:` lines.
- NEVER double-counts `<BASE> Equivalent Subtotal:` or `<BASE> Equivalent` grand-total rows
  (stores them strictly as informational `equivalent_totals` metadata).
- Reconciles trade count, transaction amount, total fee, net transaction amount against the
  statement's `<CUR> Total` grand total AND ending positions (when present).
- Never fabricates or silently assumes a timezone when the PDF omits one: sets
  `requires_timezone_confirm=True`, `timezone_confirmed=False`, and emits a warning so
  silent commit is blocked until the user explicitly confirms the timezone.
- Never logs or persists raw personal account headers unnecessarily; extracts structured
  trade rows & anonymized reconciliation metrics cleanly.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal as D, InvalidOperation
import hashlib
import re
from typing import Any

_TRADE_LINE_RE = re.compile(
    r'^(?P<direction>Buy to Open|Buy to Close|Sell to Close|Sell to Open|Buy|Sell)\s+'
    r'(?P<market>[A-Z]{2,10})\s+'
    r'(?P<currency>[A-Z]{3})\s+'
    r'(?P<price>[0-9,]+\.[0-9]+|[0-9,]+)\s+'
    r'(?P<qty>[0-9,]+\.[0-9]+|[0-9,]+)\s+'
    r'(?P<amount>[0-9,]+\.[0-9]+|[0-9,]+)\s*$'
)
_DATE_TAIL_RE = re.compile(r'(\d{4}/\d{2}/\d{2})\s*$')
_TIME_TAIL_RE = re.compile(r'^(?P<symbol>[A-Za-z0-9][A-Za-z0-9._-]{0,20})\s+(?P<time>\d{2}:\d{2}:\d{2})\s*$')
_SUBTOTAL_RE = re.compile(
    r'^(?P<cur>[A-Z]{3})\s+(?P<kind>Total|Equivalent)\s+Subtotal:\s*(?P<fee>-?[0-9,]+\.?[0-9]*)'
    r'.*?Number of Transactions:\s*(?P<cnt>\d+)'
    r'.*?Transaction Amount:\s*(?P<amt>-?[0-9,]+\.?[0-9]*)'
    r'(?:.*?Net Transaction Amount:\s*(?P<net>-?[0-9,]+\.?[0-9]*))?'
    r'(?:.*?Platform Fees:\s*(?P<pf>-?[0-9,]+\.?[0-9]*))?'
    r'(?:.*?Stamp Duty:\s*(?P<sd>-?[0-9,]+\.?[0-9]*))?'
    r'(?:.*?Settlement Date:\s*(?P<settle>\d{4}/\d{2}/\d{2}))?',
    re.IGNORECASE,
)
_GRAND_TOTAL_CUR_RE = re.compile(r'^(?P<cur>[A-Z]{3})\s+(?P<kind>Total|Equivalent)\s*$')
_GRAND_FEE_RE = re.compile(
    r'Total of Transaction\s+Fee:\s*(?P<fee>-?[0-9,]+\.?[0-9]*)'
    r'.*?Number of Transactions:\s*(?P<cnt>\d+)'
    r'(?:.*?Number of Orders:\s*(?P<orders>\d+))?'
    r'.*?Transactions Amount:\s*(?P<amt>-?[0-9,]+\.?[0-9]*)'
    r'(?:.*?Net Transactions Amount:\s*(?P<net>-?[0-9,]+\.?[0-9]*))?',
    re.IGNORECASE,
)
_BASE_CUR_RE = re.compile(r'Base Currency:\s*([A-Z]{3})', re.IGNORECASE)
_EXPLICIT_TZ_RE = re.compile(r'\b(UTC(?:[+-]\d{1,2}(?::\d{2})?)?|GMT(?:[+-]\d{1,2}(?::\d{2})?)?|EST|EDT|MYT|SGT|HKT|CST|JST)\b')
_POS_ROW_RE = re.compile(
    r'(?P<market>US|HK|SG|MY|CN)\s+'
    r'(?P<cur>[A-Z]{3})\s+'
    r'(?P<settled>[0-9,]+\.?[0-9]*)\s+'
    r'(?P<unsettled>[0-9,]+\.?[0-9]*)\s+'
    r'(?P<total>[0-9,]+\.?[0-9]*)\s+'
    r'(?P<mult>[0-9,]+\.?[0-9]*)\s+'
    r'(?P<close_px>[0-9,]+\.?[0-9]*)\s+'
    r'(?P<mkt_val>[0-9,]+\.?[0-9]*)',
)
_POS_SYMBOL_RE = re.compile(r'^(?P<symbol>[A-Z][A-Z0-9._-]{0,19})\b')
_CASH_CUR_RE = re.compile(r'^[A-Z]{3}$')
_CASH_NUM_RE = re.compile(r'^[+-]?[0-9,]+\.[0-9]+$|^[+-]?[0-9,]+$')
_CASH_DT_RE = re.compile(r'^(?P<dt>\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2})$')
_CASH_TOTAL_RE = re.compile(r'^(?P<cur>[A-Z]{3})\s+Total$', re.IGNORECASE)
_CASH_HORIZ_HDR_RE = re.compile(r'^(?P<cur>[A-Z]{3})\s+Date/Time\s+Type\s+Amount\s+Comment\b')
_CASH_HORIZ_BAL_RE = re.compile(
    r'^(?P<label>Starting Cash|Ending Cash|Ending Settled Cash|Ending Unsettled Cash)\s+'
    r'(?P<val>[+-]?[0-9,]+\.?[0-9]*)\b'
)
_CASH_HORIZ_SUM_RE = re.compile(
    r'^-\s+(?P<label>Buy Amount|Buy Fee|Sell Amount|Sell Fee)\s+(?P<val>[+-]?[0-9,]+\.?[0-9]*)\b'
)
_CASH_HORIZ_ROW_RE = re.compile(
    r'^(?P<dt>\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2})\s+'
    r'(?P<type>[A-Za-z][A-Za-z /&_-]{0,40}?)\s+'
    r'(?P<amt>[+-]?[0-9,]+\.?[0-9]*)'
    r'(?:\s+(?P<comment>.*))?$'
)
_CASH_HORIZ_TOTAL_RE = re.compile(r'^(?P<cur>[A-Z]{3})\s+Total\s+(?P<val>[+-]?[0-9,]+\.?[0-9]*)\b')
_CASH_SUMMARY_LABELS = {
    'Buy Amount': 'buy_amount',
    'Buy Fee': 'buy_fee',
    'Sell Amount': 'sell_amount',
    'Sell Fee': 'sell_fee',
}
_CASH_MOVE_KIND_MAP = {
    'deposit': 'DEPOSIT',
    'withdrawal': 'WITHDRAWAL',
    'dividend': 'DIVIDEND',
    'interest': 'DIVIDEND',
    'currency exchange': 'FX_EXCHANGE',
    'auto currency exchange': 'FX_EXCHANGE',
    'fee': 'FEE',
    'tax': 'FEE',
}


def _is_cash_noise_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if _is_noise_line(s):
        return True
    if s in {'Page', 'of', 'Date/Time', 'Type', 'Amount', 'Comment'}:
        return True
    if s.startswith('Client Name:') or s.startswith('Account Number:') or s.startswith('Number:'):
        return True
    if re.fullmatch(r'\d{1,3}', s):
        return False  # Could be a balance number like `0`
    return False


def _parse_changes_in_cash(
    page_texts: list[str],
    by_cur_trades: dict[str, dict[str, D]],
) -> dict[str, Any]:
    """Parse detailed `Changes in Cash` section (after `Trades - Securities`) and reconcile per currency."""
    lines: list[str] = []
    seen_trades = False
    in_cash = False
    for txt in page_texts:
        for raw_line in (txt or '').splitlines():
            s = raw_line.strip()
            if 'Trades - Securities' in s:
                seen_trades = True
                continue
            if not in_cash:
                # Match standalone `Changes in Cash` header (NOT Page 1 `+ Changes in Cash` summary)
                if seen_trades and s == 'Changes in Cash':
                    in_cash = True
                continue
            if s.startswith('Ending Positions') or s.startswith('Corporate Actions') or s.startswith('Asset Details'):
                in_cash = False
                break
            if not _is_cash_noise_line(s):
                lines.append(s)
        if seen_trades and not in_cash and lines:
            break

    if not lines:
        return {'found': False, 'currencies': {}, 'reconciled': False, 'issues': [], 'has_fx_exchange': False, 'movements': []}

    currencies: dict[str, dict[str, Any]] = {}
    all_movements: list[dict[str, Any]] = []
    issues: list[str] = []
    has_fx = False

    i = 0
    current_cur: str | None = None
    has_horiz = any(_CASH_HORIZ_HDR_RE.match(ln) for ln in lines)
    if has_horiz:
        bal_keys = {
            'Starting Cash': 'starting_cash',
            'Ending Cash': 'ending_cash',
            'Ending Settled Cash': 'ending_settled_cash',
            'Ending Unsettled Cash': 'ending_unsettled_cash',
        }
        bal_seen: dict[str, set[str]] = defaultdict(set)
        for s in lines:
            mh = _CASH_HORIZ_HDR_RE.match(s)
            if mh:
                cur = mh.group('cur').upper()
                currencies[cur] = {
                    'currency': cur,
                    'starting_cash': D(0),
                    'ending_cash': D(0),
                    'ending_settled_cash': D(0),
                    'ending_unsettled_cash': D(0),
                    'buy_amount': D(0),
                    'buy_fee': D(0),
                    'sell_amount': D(0),
                    'sell_fee': D(0),
                    'movements_sum': D(0),
                    'movement_count': 0,
                    'has_fx_exchange': False,
                    'balances_parsed': False,
                }
                current_cur = cur
                continue
            if current_cur is None:
                continue
            mt = _CASH_HORIZ_TOTAL_RE.match(s)
            if mt and mt.group('cur').upper() == current_cur:
                # Note: `Starting/Ending Cash` lines appear AFTER `<CUR> Total` for empty currencies in pdfplumber!
                continue
            mb = _CASH_HORIZ_BAL_RE.match(s)
            if mb:
                lbl = mb.group('label')
                val = _dec(mb.group('val'))
                if val is not None:
                    currencies[current_cur][bal_keys[lbl]] = val
                    bal_seen[current_cur].add(lbl)
                    currencies[current_cur]['balances_parsed'] = (
                        'Starting Cash' in bal_seen[current_cur] and 'Ending Cash' in bal_seen[current_cur]
                    )
                continue
            ms = _CASH_HORIZ_SUM_RE.match(s)
            if ms:
                val = _dec(ms.group('val'))
                if val is not None:
                    currencies[current_cur][_CASH_SUMMARY_LABELS[ms.group('label')]] = val
                continue
            mr = _CASH_HORIZ_ROW_RE.match(s)
            if mr:
                m_type = mr.group('type').strip()
                m_amt = _dec(mr.group('amt'))
                if m_amt is not None:
                    is_fx = 'exchange' in m_type.lower()
                    if is_fx:
                        has_fx = True
                        currencies[current_cur]['has_fx_exchange'] = True
                    kind = _CASH_MOVE_KIND_MAP.get(m_type.lower(), 'OTHER')
                    currencies[current_cur]['movements_sum'] += m_amt
                    currencies[current_cur]['movement_count'] += 1
                    all_movements.append({
                        'currency': current_cur,
                        'raw_local_dt': mr.group('dt'),
                        'type': m_type,
                        'kind': kind,
                        'amount': _fmt_d(m_amt),
                        'comment': (mr.group('comment') or '').strip()[:240],
                    })
                continue
    else:
        while i < len(lines):
            s = lines[i]
            # Detect start of a currency block: `<CUR>` followed by `Starting Cash`
            if _CASH_CUR_RE.fullmatch(s) and i + 1 < len(lines) and lines[i + 1] == 'Starting Cash':
                cur = s.upper()
                nums: list[D] = []
                for back in range(1, 5):
                    if i - back >= 0 and _CASH_NUM_RE.fullmatch(lines[i - back]):
                        d = _dec(lines[i - back])
                        if d is not None:
                            nums.append(d)
                    else:
                        break
                nums.reverse()
                starting = nums[0] if len(nums) >= 4 else D(0)
                ending = nums[1] if len(nums) >= 4 else D(0)
                ending_settled = nums[2] if len(nums) >= 4 else ending
                ending_unsettled = nums[3] if len(nums) >= 4 else D(0)
                currencies[cur] = {
                    'currency': cur,
                    'starting_cash': starting,
                    'ending_cash': ending,
                    'ending_settled_cash': ending_settled,
                    'ending_unsettled_cash': ending_unsettled,
                    'buy_amount': D(0),
                    'buy_fee': D(0),
                    'sell_amount': D(0),
                    'sell_fee': D(0),
                    'movements_sum': D(0),
                    'movement_count': 0,
                    'has_fx_exchange': False,
                    'balances_parsed': len(nums) >= 4,
                }
                current_cur = cur
                # Skip header labels `Starting Cash`, `Ending Cash`, `Ending Settled Cash`, `Ending Unsettled Cash`
                i += 1
                while i < len(lines) and lines[i] in {'Starting Cash', 'Ending Cash', 'Ending Settled Cash', 'Ending Unsettled Cash'}:
                    i += 1
                continue

            if current_cur is None:
                i += 1
                continue

            m_tot = _CASH_TOTAL_RE.match(s)
            if m_tot and m_tot.group('cur').upper() == current_cur:
                current_cur = None
                i += 1
                continue

            if s in _CASH_SUMMARY_LABELS and i + 1 < len(lines):
                val = _dec(lines[i + 1])
                if val is not None:
                    currencies[current_cur][_CASH_SUMMARY_LABELS[s]] = val
                    i += 2
                    continue

            m_dt = _CASH_DT_RE.match(s)
            if m_dt and i + 2 < len(lines):
                m_type = lines[i + 1].strip()
                m_amt = _dec(lines[i + 2])
                if m_amt is not None:
                    j = i + 3
                    comment_parts: list[str] = []
                    while j < len(lines):
                        nxt = lines[j]
                        if _CASH_DT_RE.match(nxt) or _CASH_TOTAL_RE.match(nxt):
                            break
                        if _CASH_CUR_RE.fullmatch(nxt) and j + 1 < len(lines) and lines[j + 1] == 'Starting Cash':
                            break
                        if _CASH_NUM_RE.fullmatch(nxt) and j + 1 < len(lines) and _CASH_CUR_RE.fullmatch(lines[j + 1]):
                            break
                        if nxt != '-':
                            comment_parts.append(nxt)
                        j += 1
                    comment = ' '.join(comment_parts)[:240]
                    is_fx = 'exchange' in m_type.lower()
                    if is_fx:
                        has_fx = True
                        currencies[current_cur]['has_fx_exchange'] = True
                    kind = _CASH_MOVE_KIND_MAP.get(m_type.lower(), 'OTHER')
                    currencies[current_cur]['movements_sum'] += m_amt
                    currencies[current_cur]['movement_count'] += 1
                    all_movements.append({
                        'currency': current_cur,
                        'raw_local_dt': m_dt.group('dt'),
                        'type': m_type,
                        'kind': kind,
                        'amount': _fmt_d(m_amt),
                        'comment': comment,
                    })
                    i = j
                    continue

            i += 1

    # Reconcile every parsed currency block!
    out_curs: dict[str, dict[str, Any]] = {}
    all_ok = bool(currencies)
    for cur, st in currencies.items():
        computed_end = (
            st['starting_cash']
            + st['buy_amount']
            + st['buy_fee']
            + st['sell_amount']
            + st['sell_fee']
            + st['movements_sum']
        )
        diff = computed_end - st['ending_cash']
        cur_ok = bool(st['balances_parsed']) and abs(diff) <= D('0.02')
        if not cur_ok:
            all_ok = False
            issues.append(
                f'{cur} 现金流水未平账：期初 {_fmt_d(st["starting_cash"])} + 变动合计 {_fmt_d(computed_end - st["starting_cash"])} = {_fmt_d(computed_end)} vs 期末 {_fmt_d(st["ending_cash"])}。'
            )
        # Cross-check against `Trades - Securities` totals when trades exist for this currency
        t_acc = by_cur_trades.get(cur)
        if t_acc and t_acc.get('count', 0) > 0:
            trade_net_cash = st['buy_amount'] + st['sell_amount'] + st['buy_fee'] + st['sell_fee']
            if abs(trade_net_cash - t_acc['net']) > D('0.02'):
                all_ok = False
                issues.append(
                    f'{cur} 现金买卖净额 {_fmt_d(trade_net_cash)} 与成交明细净额 {_fmt_d(t_acc["net"])} 不一致。'
                )
        out_curs[cur] = {
            'currency': cur,
            'starting_cash': _fmt_d(st['starting_cash']),
            'ending_cash': _fmt_d(st['ending_cash']),
            'ending_settled_cash': _fmt_d(st['ending_settled_cash']),
            'ending_unsettled_cash': _fmt_d(st['ending_unsettled_cash']),
            'buy_amount': _fmt_d(st['buy_amount']),
            'buy_fee': _fmt_d(st['buy_fee']),
            'sell_amount': _fmt_d(st['sell_amount']),
            'sell_fee': _fmt_d(st['sell_fee']),
            'movements_sum': _fmt_d(st['movements_sum']),
            'movement_count': st['movement_count'],
            'has_fx_exchange': st['has_fx_exchange'],
            'reconciled': cur_ok,
        }

    return {
        'found': bool(out_curs),
        'currencies': out_curs,
        'reconciled': all_ok,
        'issues': issues,
        'has_fx_exchange': has_fx,
        'movements': all_movements,
    }


def _dec(val: str | None) -> D | None:
    if val is None or val == '':
        return None
    try:
        return D(val.replace(',', '').strip())
    except InvalidOperation:
        return None


def _fmt_d(val: D) -> str:
    s = format(val.normalize(), 'f')
    return '0' if s in {'-0', ''} else s


def is_moomoo_english_statement(page_texts: list[str]) -> bool:
    joined = '\n'.join(page_texts)
    has_header = ('Monthly Statement of Universal Account' in joined) or ('moomoo' in joined.lower() and 'Monthly Statement' in joined)
    has_trades = 'Trades - Securities' in joined
    has_subtotal = bool(re.search(r'[A-Z]{3}\s+Total\s+Subtotal:', joined))
    return bool((has_header and (has_trades or 'Ending Positions' in joined)) or (has_trades and has_subtotal))


def _is_noise_line(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if s.startswith('Preparation Date:'):
        return True
    if s.startswith('Monthly Statement of Universal Account'):
        return True
    if re.fullmatch(r'Page\s+\d+\s+of\s+\d+', s, re.IGNORECASE):
        return True
    if s.startswith('Direction Symbol Exchange/Market'):
        return True
    if re.match(r'^Moomoo Securities\b', s, re.IGNORECASE):
        return True
    if re.match(r'^[A-Za-z]+\s+20\d{2}$', s):
        return True
    return False


def _detect_explicit_tz(page_texts: list[str]) -> str | None:
    for txt in page_texts:
        # Ignore generic words; require explicit TZ label near Date/Time or explicit offset
        for line in txt.splitlines():
            if any(k in line.lower() for k in ('time zone', 'timezone', 'date/time', 'all times', 'times are')):
                m = _EXPLICIT_TZ_RE.search(line)
                if m:
                    return m.group(1)
    return None


def parse_moomoo_english_statement_pages(
    page_texts: list[str],
    *,
    account_currency: str = 'USD',
    default_tz_offset: str = '+08:00',
) -> dict[str, Any]:
    """Parse extracted text lines from a moomoo English Monthly Statement PDF.

    Accepts `page_texts: list[str]` (1 string per page) so tests can run cleanly with
    100% synthetic page content without ever storing personal PDFs.
    """
    notes: list[str] = []
    reconciliation_issues: list[str] = []
    base_currency = 'MYR'
    for txt in page_texts:
        m = _BASE_CUR_RE.search(txt)
        if m:
            base_currency = m.group(1).upper()
            break

    explicit_tz = _detect_explicit_tz(page_texts)
    timezone_confirmed = explicit_tz is not None
    tz_offset = default_tz_offset
    if explicit_tz:
        tz_map = {
            'UTC': '+00:00', 'GMT': '+00:00', 'MYT': '+08:00', 'SGT': '+08:00',
            'HKT': '+08:00', 'CST': '+08:00', 'JST': '+09:00', 'EST': '-05:00', 'EDT': '-04:00',
        }
        tz_offset = tz_map.get(explicit_tz.upper(), default_tz_offset)

    # Build a flat sequence of `(page_no, line)` inside `Trades - Securities` -> `Changes in Cash`
    # while skipping repeated page headers/footers so cross-page wraps stitch seamlessly!
    trade_lines: list[tuple[int, str]] = []
    in_trades = False
    for pno, txt in enumerate(page_texts, 1):
        for raw_line in (txt or '').splitlines():
            line = raw_line.strip()
            if 'Trades - Securities' in line:
                in_trades = True
                continue
            if in_trades and ('Changes in Cash' in line or 'Ending Positions' in line):
                in_trades = False
                continue
            if not in_trades:
                continue
            if _is_noise_line(line):
                continue
            trade_lines.append((pno, line))

    # Extract trades, pairing each trade with its ORIGINAL-CURRENCY `<CUR> Total Subtotal:`
    # across page boundaries and storing `<BASE> Equivalent Subtotal:` ONLY as metadata!
    parsed_trades: list[dict[str, Any]] = []
    equivalent_subtotals: list[dict[str, Any]] = []
    grand_totals: dict[str, dict[str, Any]] = {}
    equivalent_grand_totals: dict[str, dict[str, Any]] = {}

    last_date: str | None = None
    last_name: str = ''
    pending_trade: dict[str, Any] | None = None
    pending_grand_kind: tuple[str, str] | None = None  # (cur, 'Total'|'Equivalent')
    # Scan next line ahead for `<CUR> Total` / `<CUR> Equivalent` grand total header
    i = 0
    while i < len(trade_lines):
        pno, line = trade_lines[i]

        # 1. Grand total fee summary line (possibly preceded by `<CUR> Total` or `<CUR> Equivalent`)
        m_gf = _GRAND_FEE_RE.search(line)
        if m_gf:
            gt_cur, gt_kind = pending_grand_kind or ('UNKNOWN', 'Total')
            if gt_cur == 'UNKNOWN':
                # Peek nearby lines (pdfplumber occasionally puts `MYR Equivalent` on the line AFTER `Total of Transaction Fee`)
                for offset in (1, 2):
                    if i + offset < len(trade_lines):
                        m_near = _GRAND_TOTAL_CUR_RE.match(trade_lines[i + offset][1])
                        if m_near:
                            gt_cur, gt_kind = m_near.group('cur').upper(), m_near.group('kind').capitalize()
                            break
            gt_obj = {
                'currency': gt_cur,
                'fee_total': _dec(m_gf.group('fee')),
                'tx_count': int(m_gf.group('cnt')),
                'order_count': int(m_gf.group('orders')) if m_gf.group('orders') else None,
                'amount_total': _dec(m_gf.group('amt')),
                'net_total': _dec(m_gf.group('net')),
                'page': pno,
            }
            if gt_kind == 'Equivalent':
                equivalent_grand_totals[gt_cur] = gt_obj
            else:
                grand_totals[gt_cur] = gt_obj
            pending_grand_kind = None
            i += 1
            continue

        # 2. Grand total currency header line (`USD Total` / `MYR Equivalent`)
        m_gh = _GRAND_TOTAL_CUR_RE.match(line)
        if m_gh:
            pending_grand_kind = (m_gh.group('cur').upper(), m_gh.group('kind').capitalize())
            i += 1
            continue

        # 3. Per-trade subtotal line (`USD Total Subtotal:` vs `MYR Equivalent Subtotal:`)
        m_sub = _SUBTOTAL_RE.match(line)
        if m_sub:
            sub_cur = m_sub.group('cur').upper()
            sub_kind = m_sub.group('kind').capitalize()
            sub_fee = _dec(m_sub.group('fee'))
            sub_amt = _dec(m_sub.group('amt'))
            sub_net = _dec(m_sub.group('net'))
            sub_pf = _dec(m_sub.group('pf'))
            sub_sd = _dec(m_sub.group('sd'))
            sub_settle = m_sub.group('settle')
            if sub_kind == 'Equivalent':
                # NEVER double-count base-currency equivalent lines!
                eq_info = {
                    'currency': sub_cur,
                    'fee': _fmt_d(sub_fee) if sub_fee is not None else None,
                    'amount': _fmt_d(sub_amt) if sub_amt is not None else None,
                    'net_amount': _fmt_d(sub_net) if sub_net is not None else None,
                    'page': pno,
                }
                equivalent_subtotals.append(eq_info)
                if parsed_trades and parsed_trades[-1].get('equivalent') is None:
                    parsed_trades[-1]['equivalent'] = eq_info
            else:
                if pending_trade is not None:
                    pending_trade['fee'] = sub_fee if sub_fee is not None else D(0)
                    pending_trade['fee_currency'] = sub_cur
                    pending_trade['net_amount'] = sub_net
                    pending_trade['platform_fee'] = sub_pf
                    pending_trade['stamp_duty'] = sub_sd
                    pending_trade['settlement_date'] = sub_settle
                    pending_trade['subtotal_page'] = pno
                    pending_trade['subtotal_amount'] = sub_amt
                    # Check per-trade subtotal currency matches trade currency
                    if sub_cur != pending_trade['currency']:
                        reconciliation_issues.append(
                            f"交易 {pending_trade.get('symbol')} 小计币种 {sub_cur} 与成交币种 {pending_trade['currency']} 不一致。"
                        )
                    parsed_trades.append(pending_trade)
                    pending_trade = None
                elif parsed_trades and parsed_trades[-1].get('fee_currency') is None:
                    parsed_trades[-1]['fee'] = sub_fee if sub_fee is not None else D(0)
                    parsed_trades[-1]['fee_currency'] = sub_cur
                else:
                    reconciliation_issues.append(f'第 {pno} 页出现无法匹配交易行的小计行：{sub_cur} Total Subtotal。')
            i += 1
            continue

        # 4. Trade main line (`Buy to Open US USD 252.6500 0.0791 19.98`)
        m_tr = _TRADE_LINE_RE.match(line)
        if m_tr:
            if pending_trade is not None:
                # Previous trade had no subtotal before this trade started!
                reconciliation_issues.append(
                    f"交易 {pending_trade.get('symbol')}（{pending_trade.get('date')}）缺少原币种 Total Subtotal 费用行。"
                )
                parsed_trades.append(pending_trade)
            dir_raw = m_tr.group('direction').lower()
            kind = 'BUY' if dir_raw.startswith('buy') else 'SELL'
            pending_trade = {
                'page': pno,
                'name': last_name,
                'date': last_date,
                'time': None,
                'symbol': None,
                'kind': kind,
                'direction': m_tr.group('direction'),
                'market': m_tr.group('market').upper(),
                'currency': m_tr.group('currency').upper(),
                'price': _dec(m_tr.group('price')) or D(0),
                'quantity': _dec(m_tr.group('qty')) or D(0),
                'amount': _dec(m_tr.group('amount')) or D(0),
                'fee': None,
                'fee_currency': None,
                'net_amount': None,
                'equivalent': None,
            }
            last_date = None
            last_name = ''
            i += 1
            continue

        # 5. Ticker + Time line right after trade main line (`AAPL 21:30:11`)
        if pending_trade is not None and pending_trade.get('symbol') is None:
            m_tt = _TIME_TAIL_RE.match(line)
            if m_tt:
                pending_trade['symbol'] = m_tt.group('symbol').upper()
                pending_trade['time'] = m_tt.group('time')
                i += 1
                continue

        # 6. Line with trailing date right before trade main line (`APPLE INC 2026/10/06`)
        m_dt = _DATE_TAIL_RE.search(line)
        if m_dt:
            last_date = m_dt.group(1)
            last_name = line[:m_dt.start()].strip()
            i += 1
            continue

        i += 1

    if pending_trade is not None:
        reconciliation_issues.append(
            f"交易 {pending_trade.get('symbol') or '?'}（{pending_trade.get('date') or '?'}）缺少原币种 Total Subtotal 费用行。"
        )
        parsed_trades.append(pending_trade)

    # Extract Beginning Positions (handles `Total Number: 0` empty-position proof & multiline entries!)
    beginning_positions: dict[str, dict[str, Any]] = {}
    expected_beg_pos_count: int | None = None
    in_beg_pos = False
    pending_beg_pos: dict[str, Any] | None = None
    for pno, txt in enumerate(page_texts, 1):
        for raw_line in (txt or '').splitlines():
            line = raw_line.strip()
            if line == 'Beginning Positions':
                in_beg_pos = True
                pending_beg_pos = None
                continue
            if not in_beg_pos:
                continue
            if line in {'Trades - Securities', 'Changes in Cash', 'Ending Positions'}:
                in_beg_pos = False
                pending_beg_pos = None
                continue
            m_tot = re.match(r'^Total Number:\s*(\d+)', line)
            if m_tot:
                expected_beg_pos_count = int(m_tot.group(1))
                in_beg_pos = False
                pending_beg_pos = None
                continue
            if _is_noise_line(line) or line.startswith('Symbol Exchange/Market'):
                continue
            m_pos = _POS_ROW_RE.search(line)
            if m_pos:
                pending_beg_pos = {
                    'currency': m_pos.group('cur').upper(),
                    'market': m_pos.group('market').upper(),
                    'quantity': _dec(m_pos.group('total')) or D(0),
                    'closing_price': _dec(m_pos.group('close_px')),
                    'market_value': _dec(m_pos.group('mkt_val')),
                    'page': pno,
                }
                continue
            if pending_beg_pos is not None:
                m_sym = _POS_SYMBOL_RE.match(line)
                if m_sym and len(line.split()) == 1:
                    sym = m_sym.group('symbol').upper()
                    beginning_positions[sym] = pending_beg_pos
                    pending_beg_pos = None

    if expected_beg_pos_count is not None and len(beginning_positions) != expected_beg_pos_count:
        reconciliation_issues.append(
            f'期初持仓笔数不平：解析 {len(beginning_positions)} 项 vs 账单 Total Number {expected_beg_pos_count} 项。'
        )

    # Extract Ending Positions (handles multiline names & ticker symbol on the line AFTER the numeric row!)
    ending_positions: dict[str, dict[str, Any]] = {}
    expected_end_pos_count: int | None = None
    in_end_pos = False
    pending_pos: dict[str, Any] | None = None
    for pno, txt in enumerate(page_texts, 1):
        for raw_line in (txt or '').splitlines():
            line = raw_line.strip()
            if line == 'Ending Positions':
                in_end_pos = True
                pending_pos = None
                continue
            if not in_end_pos:
                continue
            m_tot = re.match(r'^Total Number:\s*(\d+)', line)
            if m_tot:
                expected_end_pos_count = int(m_tot.group(1))
                in_end_pos = False
                pending_pos = None
                continue
            if _is_noise_line(line) or line.startswith('Symbol Exchange/Market'):
                continue
            m_pos = _POS_ROW_RE.search(line)
            if m_pos:
                pending_pos = {
                    'currency': m_pos.group('cur').upper(),
                    'market': m_pos.group('market').upper(),
                    'quantity': _dec(m_pos.group('total')) or D(0),
                    'closing_price': _dec(m_pos.group('close_px')),
                    'market_value': _dec(m_pos.group('mkt_val')),
                    'page': pno,
                }
                continue
            if pending_pos is not None:
                m_sym = _POS_SYMBOL_RE.match(line)
                if m_sym and len(line.split()) == 1:
                    sym = m_sym.group('symbol').upper()
                    ending_positions[sym] = pending_pos
                    pending_pos = None

    if expected_end_pos_count is not None and len(ending_positions) != expected_end_pos_count:
        reconciliation_issues.append(
            f'期末持仓笔数不平：解析 {len(ending_positions)} 项 vs 账单 Total Number {expected_end_pos_count} 项。'
        )

    # Build canonical ledger rows (with stable deterministic source_ids!)
    rows: list[dict[str, Any]] = []
    by_cur_totals: dict[str, dict[str, Any]] = defaultdict(lambda: {
        'count': 0, 'amount': D(0), 'fee': D(0), 'net': D(0),
    })
    for idx, tr in enumerate(parsed_trades, 1):
        cur = tr['currency']
        sym = tr.get('symbol') or ''
        dt_part = (tr.get('date') or '').replace('/', '-')
        tm_part = tr.get('time') or '00:00:00'
        if not dt_part:
            reconciliation_issues.append(f'第 {idx} 笔交易（{sym or "未知标的"}）缺少成交日期。')
            dt_part = '1970-01-01'
        if not sym:
            reconciliation_issues.append(f'第 {idx} 笔交易（{dt_part} {tm_part}）缺少证券代码。')
        fee_val = tr['fee'] if tr['fee'] is not None else D(0)
        if tr['fee'] is None:
            reconciliation_issues.append(f'交易 {sym or idx} 缺少原币种手续费小计。')
        fee_cur = tr['fee_currency'] or cur
        qty = tr['quantity']
        px = tr['price']
        amt = tr['amount']
        # Verify quantity * price matches printed trade amount (tolerance for broker fractional rounding)
        calc_amt = qty * px
        if abs(calc_amt - amt) > D('0.05'):
            reconciliation_issues.append(
                f'交易 {sym}（{dt_part} {tm_part}）金额不平：数量×价格 ({_fmt_d(calc_amt.quantize(D("0.01")))}) vs 账单金额 ({_fmt_d(amt)})。'
            )
        # Signed net amount: BUY is negative cash flow, SELL is positive cash flow
        expected_net = -(amt + fee_val) if tr['kind'] == 'BUY' else (amt - fee_val)
        if tr.get('net_amount') is not None and abs(tr['net_amount'] - expected_net) > D('0.02'):
            reconciliation_issues.append(
                f'交易 {sym}（{dt_part} {tm_part}）净额不平：账单净额 {tr["net_amount"]} vs 计算净额 {expected_net}。'
            )

        raw_local_dt = f'{dt_part}T{tm_part}'
        raw_occurred_at = f"{tr['date']} {tm_part}" if tr.get('date') else raw_local_dt
        sig_raw = f"moomoo:{cur}:{sym}:{raw_local_dt}:{tr['kind']}:{_fmt_d(qty)}:{_fmt_d(px)}:{_fmt_d(fee_val)}:{idx}"
        source_id = 'mm-' + hashlib.sha256(sig_raw.encode('utf-8')).hexdigest()[:16]
        rows.append({
            'source_id': source_id,
            'occurred_at': f'{raw_local_dt}{tz_offset}',
            'kind': tr['kind'],
            'symbol': sym,
            'currency': cur,
            'quantity': _fmt_d(qty),
            'price': _fmt_d(px),
            'fee': _fmt_d(fee_val),
            'fee_currency': fee_cur,
            'evidence': {
                'source': 'moomoo_english_pdf',
                'raw_occurred_at': raw_occurred_at,
                'has_explicit_tz': False,
                'raw_local_dt': raw_local_dt,
                'page': tr['page'],
                'subtotal_page': tr.get('subtotal_page'),
                'direction': tr['direction'],
                'market': tr['market'],
                'amount': _fmt_d(amt),
                'net_amount': _fmt_d(tr['net_amount']) if tr.get('net_amount') is not None else None,
                'platform_fee': _fmt_d(tr['platform_fee']) if tr.get('platform_fee') is not None else None,
                'stamp_duty': _fmt_d(tr['stamp_duty']) if tr.get('stamp_duty') is not None else None,
                'settlement_date': tr.get('settlement_date'),
                'equivalent_ignored': tr.get('equivalent'),
            },
        })
        acc = by_cur_totals[cur]
        acc['count'] += 1
        acc['amount'] += amt
        acc['fee'] += fee_val
        acc['net'] += (tr['net_amount'] if tr.get('net_amount') is not None else expected_net)

    # Require an original-currency grand total summary for every traded currency (no missing-total silent pass!)
    for cur in sorted(by_cur_totals.keys()):
        if cur not in grand_totals:
            reconciliation_issues.append(f'缺少 {cur} 原币种汇总（Total of Transaction Fee）块，无法自动对账，请人工核对。')

    # Reconcile against statement grand totals (ORIGINAL CURRENCY ONLY — never MYR Equivalent!)
    for cur, gt in grand_totals.items():
        if cur == 'UNKNOWN':
            continue
        acc = by_cur_totals.get(cur, {'count': 0, 'amount': D(0), 'fee': D(0), 'net': D(0)})
        if acc['count'] != gt['tx_count']:
            reconciliation_issues.append(
                f'{cur} 交易笔数不平：解析 {acc["count"]} 笔 vs 账单汇总 {gt["tx_count"]} 笔。'
            )
        if gt['amount_total'] is not None and abs(acc['amount'] - gt['amount_total']) > D('0.02'):
            reconciliation_issues.append(
                f'{cur} 成交金额合计不平：解析 {_fmt_d(acc["amount"])} vs 账单汇总 {_fmt_d(gt["amount_total"])}。'
            )
        if gt['fee_total'] is not None and abs(acc['fee'] - gt['fee_total']) > D('0.02'):
            reconciliation_issues.append(
                f'{cur} 手续费合计不平：解析 {_fmt_d(acc["fee"])} vs 账单汇总 {_fmt_d(gt["fee_total"])}。'
            )
        if gt['net_total'] is not None and abs(acc['net'] - gt['net_total']) > D('0.02'):
            reconciliation_issues.append(
                f'{cur} 净成交金额合计不平：解析 {_fmt_d(acc["net"])} vs 账单汇总 {_fmt_d(gt["net_total"])}。'
            )

    # Reconcile net bought/sold quantities vs ending positions ONLY if no starting positions existed
    # (when statement includes trades only, report mismatches explicitly instead of silent pass)
    closing_balances: dict[str, str] = {}
    if ending_positions:
        net_qty: dict[str, D] = defaultdict(D)
        for tr in parsed_trades:
            if tr.get('symbol'):
                net_qty[tr['symbol']] += tr['quantity'] if tr['kind'] == 'BUY' else -tr['quantity']
        for sym, pos in ending_positions.items():
            closing_balances[sym] = _fmt_d(pos['quantity'])
            if abs(net_qty.get(sym, D(0)) - pos['quantity']) > D('1e-6'):
                reconciliation_issues.append(
                    f'期末持仓 {sym} 数量需核对：本月净买卖 {_fmt_d(net_qty.get(sym, D(0)))} vs 期末持仓 {_fmt_d(pos["quantity"])}（若存在期初持仓或转入转出请核对补齐）。'
                )

    # Check currency mismatch against selected account currency
    parsed_curs = sorted({r['currency'] for r in rows})
    if parsed_curs and account_currency.upper() not in parsed_curs:
        reconciliation_issues.append(
            f'账单实际交易币种为 {", ".join(parsed_curs)}，与当前选择的计价币 {account_currency.upper()} 不一致，请切换至对应币种导入。'
        )

    notes.append(
        f'识别为 moomoo 英文月结单 PDF，已提取 {len(rows)} 笔证券成交（基础币种 {base_currency}）。'
    )
    if equivalent_subtotals or equivalent_grand_totals:
        notes.append(
            f'已仅采用原币种 Total Subtotal 费用（如 USD），已自动忽略 {len(equivalent_subtotals)} 条 {base_currency} Equivalent 等值行，避免重复统计。'
        )
    # Parse detailed `Changes in Cash` section for cash balance & cross-section reconciliation
    cash_changes = _parse_changes_in_cash(page_texts, by_cur_totals)
    if cash_changes['found']:
        if cash_changes['issues']:
            notes.append('现金流水核对提示：' + '；'.join(cash_changes['issues'][:3]))
        elif cash_changes['reconciled']:
            notes.append(
                f'已核对 Changes in Cash 现金变动（{len(cash_changes["currencies"])} 个币种，{len(cash_changes["movements"])} 条流水，期初期末平账通过）。'
            )
        if cash_changes['has_fx_exchange']:
            notes.append(
                '月结单包含跨币种换汇流水（如 MYR -> USD）；单币种严格账本暂不自动拆分换汇入金，建议保持默认「仅记录交易明细」导入。'
            )

    # 3-layer evidence-based statement & timezone detection (explicit -> entity -> market hours)
    from .statement_detector import detect_statement_metadata, resolve_naive_local_dt_in_tz
    meta = detect_statement_metadata(
        page_texts,
        rows,
        trades_reconciled=len(reconciliation_issues) == 0,
        cash_reconciled=cash_changes['reconciled'] if cash_changes['found'] else None,
        cash_has_fx_exchange=bool(cash_changes['has_fx_exchange']),
        fallback_offset=tz_offset,
    )
    tz_info = dict(meta['timezone_detection'])
    tz_iana: str | None = tz_info.get('iana') or None
    dst_issues: list[dict[str, str]] = list(tz_info.get('dst_issues') or [])
    if dst_issues:
        dst_by_sid = {d.get('source_id'): d.get('dst_issue') for d in dst_issues if d.get('source_id')}
        for r in rows:
            ev = r.get('evidence') if isinstance(r.get('evidence'), dict) else {}
            di = dst_by_sid.get(r.get('source_id'))
            if di:
                ev['dst_issue'] = di
                r['evidence'] = ev
                reconciliation_issues.append(
                    f"交易 {r.get('symbol')}（{ev.get('raw_local_dt')}）落入夏令时{'歧义重叠' if di == 'ambiguous' else '不存在跳变'}时段，禁止自动入账，请人工核实。"
                )

    if tz_info['auto_confirm'] and (tz_info.get('iana') or tz_info.get('offset')):
        tz_spec = str(tz_info.get('iana') or tz_info.get('offset'))
        tz_offset = str(tz_info.get('offset') or tz_offset)
        row_dst_failures: list[dict[str, str]] = []
        # Resolve every naive row individually so mixed EST/EDT statements use exact per-row offsets!
        for r in rows:
            ev = r.get('evidence') if isinstance(r.get('evidence'), dict) else {}
            raw_local = ev.get('raw_local_dt')
            if isinstance(raw_local, str) and raw_local.strip() and ev.get('has_explicit_tz') is False:
                resolved_iso, dst_err = resolve_naive_local_dt_in_tz(raw_local.strip(), tz_spec)
                if dst_err:
                    ev['dst_issue'] = dst_err
                    r['evidence'] = ev
                    row_dst_failures.append({
                        'source_id': str(r.get('source_id') or ''),
                        'raw_local_dt': raw_local.strip(),
                        'dst_issue': dst_err,
                    })
                elif resolved_iso:
                    ev.pop('dst_issue', None)
                    r['occurred_at'] = resolved_iso
                    r['evidence'] = ev
        if row_dst_failures:
            dst_issues.extend(row_dst_failures)
            tz_info['auto_confirm'] = False
            tz_info['confidence'] = 'conflict'
            tz_info['dst_issues'] = dst_issues
            timezone_confirmed = False
            for d in row_dst_failures:
                di = d['dst_issue']
                reconciliation_issues.append(
                    f"时间 {d['raw_local_dt']} 在时区 {tz_spec} 下存在夏令时{'歧义重叠' if di == 'ambiguous' else '不存在跳变'}，禁止自动入账。"
                )
        else:
            timezone_confirmed = True
            if tz_info.get('source') != 'explicit':
                notes.append(
                    f'已自动识别时区为 {tz_iana or tz_offset}（高置信度）：' + '；'.join(tz_info.get('reasons') or []) + '。'
                )
    elif not timezone_confirmed:
        # Remove the older generic warning when detector provides richer evidence reasons
        reason_txt = '；'.join(tz_info.get('reasons') or [])
        notes.append(
            f'原 PDF 未能高置信度自动确定时区（{tz_info.get("confidence")}）；当前暂按 {tz_iana or tz_offset} 预览。{("依据：" + reason_txt + "。") if reason_txt else ""}入账前请人工确认时区。'
        )
    if cash_changes['found'] and not cash_changes['reconciled']:
        reconciliation_issues.append('Changes in Cash 现金流水未平账，禁止自动入账，请人工核对。')
    if reconciliation_issues:
        notes.append('存在未平账或待核对差异，已阻断静默入账，请修正或核对后再确认。')

    statement_summary = {
        'parser': 'moomoo_english_pdf',
        'base_currency': base_currency,
        'detected_platform': meta.get('detected_platform'),
        'statement_period': meta.get('statement_period'),
        'recommended_mode': meta.get('recommended_mode'),
        'timezone_detection': tz_info,
        'trade_count': len(rows),
        'trade_currencies': parsed_curs,
        'by_currency': {
            cur: {
                'count': d['count'],
                'amount_sum': _fmt_d(d['amount']),
                'fee_sum': _fmt_d(d['fee']),
                'net_sum': _fmt_d(d['net']),
            }
            for cur, d in sorted(by_cur_totals.items())
        },
        'grand_totals': {
            cur: {
                'tx_count': gt['tx_count'],
                'amount_total': _fmt_d(gt['amount_total']) if gt['amount_total'] is not None else None,
                'fee_total': _fmt_d(gt['fee_total']) if gt['fee_total'] is not None else None,
                'net_total': _fmt_d(gt['net_total']) if gt['net_total'] is not None else None,
            }
            for cur, gt in sorted(grand_totals.items())
        },
        'equivalent_totals_ignored': {
            cur: {
                'tx_count': gt['tx_count'],
                'amount_total': _fmt_d(gt['amount_total']) if gt['amount_total'] is not None else None,
                'fee_total': _fmt_d(gt['fee_total']) if gt['fee_total'] is not None else None,
                'net_total': _fmt_d(gt['net_total']) if gt['net_total'] is not None else None,
            }
            for cur, gt in sorted(equivalent_grand_totals.items())
        },
        'equivalent_subtotals_ignored_count': len(equivalent_subtotals),
        'ending_position_count': len(ending_positions),
        'explicit_timezone': explicit_tz,
        'reconciled': len(reconciliation_issues) == 0,
        'cash_changes': cash_changes['currencies'] if cash_changes['found'] else {},
        'cash_movement_count': len(cash_changes['movements']),
        'cash_reconciled': cash_changes['reconciled'] if cash_changes['found'] else None,
        'cash_has_fx_exchange': cash_changes['has_fx_exchange'],
        'ledger_ready': bool(
            len(reconciliation_issues) == 0
            and cash_changes['found']
            and cash_changes['reconciled']
            and not cash_changes['has_fx_exchange']
        ),
    }

    payload: dict[str, Any] = {
        'rows': rows,
        'notes': notes,
        'issues': [],
        'reconciliation_issues': reconciliation_issues,
        'reconciled': len(reconciliation_issues) == 0,
        'requires_timezone_confirm': not timezone_confirmed,
        'timezone_confirmed': timezone_confirmed,
        'timezone_offset': tz_offset,
        'timezone_iana': tz_iana,
        'dst_issues': dst_issues,
        'statement_summary': statement_summary,
    }
    if cash_changes['found']:
        payload['cash_changes'] = cash_changes
    if closing_balances:
        payload['closing_balances'] = closing_balances
    if ending_positions or expected_end_pos_count is not None:
        payload['ending_positions'] = {
            sym: {'currency': v['currency'], 'quantity': _fmt_d(v['quantity'])}
            for sym, v in ending_positions.items()
        }
        payload['ending_positions_found'] = expected_end_pos_count is not None or bool(ending_positions)
    if beginning_positions or expected_beg_pos_count is not None:
        payload['beginning_positions'] = {
            sym: {'currency': v['currency'], 'quantity': _fmt_d(v['quantity'])}
            for sym, v in beginning_positions.items()
        }
        payload['beginning_positions_found'] = expected_beg_pos_count is not None or bool(beginning_positions)
    if rows:
        raw_close_candidates = [
            r.get('evidence', {}).get('raw_local_dt')
            for r in rows
            if isinstance(r.get('evidence'), dict) and r['evidence'].get('raw_local_dt')
        ]
        if raw_close_candidates:
            payload['raw_closing_at'] = max(raw_close_candidates)
            payload['closing_has_explicit_tz'] = False
        else:
            payload['closing_has_explicit_tz'] = True
        payload['closing_at'] = max(r['occurred_at'] for r in rows)
    return payload
