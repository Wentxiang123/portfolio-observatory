"""M1a unified L0 -> L1/L2 -> L4 extraction coordinator & draft lifecycle.

Key invariants:
- Uploading a draft NEVER creates any financial `Account` or writes `Event` / `pos_actions`.
- Re-parsing creates a NEW immutable `ImportParseVersion` (keeping prior versions intact).
- Every source row is preserved with locator evidence and classified into 1 of 4 buckets:
  `trade` | `verification` | `excluded` | `unresolved`.
- Platform display names are open hints only; L1 certification requires real structural match.
- Subtotal rows, reference-equivalent rows, and FX conversion legs are explicitly classified
  so totals/references never inflate cash or duplicate trades.
"""
from __future__ import annotations

import csv
from datetime import timezone
import io
import json
from pathlib import Path
import re
from typing import Any

from sqlalchemy import select

from ..config import PRIVATE
from ..db import Account, Event, request_owner, uid
from ..position_events import load_position_actions
from ..statement_detector import detect_statement_metadata, normalize_tz_spec
from .generic_table import MAPPABLE_FIELDS, extract_generic_table_bundle
from .ibkr_csv import is_ibkr_activity_csv, parse_ibkr_activity_csv
from .models import ImportParseVersion, ImportSource, ImportSourceRow
from .platforms import resolve_platform_hint
from .security import L0Error, resolve_safe_storage_path, validate_and_inspect_upload
from .time_fee import parse_canonical_fee, parse_canonical_timestamp, parse_decimal_opt, preserve_raw_symbol
from .verifier import verify_parse_version

RULE_VERSION = 'm1a.1'

_SUBTOTAL_WORDS = ('subtotal', 'sub-total', 'total', 'summary', '小计', '合计', '汇总', '总计')
_EQUIV_WORDS = ('equivalent', 'base currency equivalent', '折算', '等值', '参考折算', 'base equiv')
_HEADER_SYNONYMS: dict[str, tuple[str, ...]] = {
    'external_ref': ('source_id', 'external_ref', 'trade_id', 'order_id', 'exec_id', 'deal_id', 'id', '成交号', '成交编号', '订单号', '流水号'),
    'occurred_at': ('occurred_at', 'timestamp', 'datetime', 'trade_time', 'executed_at', 'time', '成交时间', '交易时间', '时间'),
    'trade_date': ('date', 'trade_date', 'settle_date', '日期', '交易日期', '成交日期'),
    'trade_clock': ('clock', 'time_of_day', '成交时刻', '时刻'),
    'kind': ('kind', 'action', 'side', 'direction', 'type', 'tradetype', '方向', '类型', '买卖方向', '交易类型'),
    'symbol': ('symbol', 'code', 'ticker', 'instrument', 'asset', '代码', '标的代码', '证券代码', '标的'),
    'currency': ('currency', 'ccy', 'trade_currency', 'settlement_currency', '币种', '计价币', '结算币种'),
    'settle_currency': ('settle_currency', 'settlement_currency', '交收币种'),
    'report_currency': ('report_currency', 'base_currency', '折算币种'),
    'quantity': ('quantity', 'qty', 'shares', 'volume', 'size', '数量', '股数', '份额', '成交数量'),
    'price': ('price', 'avg_price', 'fill_price', 'unit_price', '成交价', '单价', '均价', '净值'),
    'gross_amount': ('gross_amount', 'amount', 'notional', 'proceeds', 'total', '金额', '成交金额', '毛额'),
    'net_amount': ('net_amount', 'net', '净额', '实付金额', '实收金额'),
    'fee': ('fee', 'commission', 'charge', 'fees', 'tax', '手续费', '佣金', '费用'),
    'fee_currency': ('fee_currency', 'commission_currency', '费用币种', '手续费币种'),
    'fx_pair_id': ('fx_pair_id', 'pair_id', '换汇编号', '配对编号'),
    'row_type': ('row_type', 'record_type', 'line_type', '行类型'),
}

_NORM_ALIAS_MAP: dict[str, str] = {}
for _canon, _aliases in _HEADER_SYNONYMS.items():
    for _al in _aliases:
        _NORM_ALIAS_MAP[re.sub(r'[\s\-_/:：]+', '', _al.lower())] = _canon


def _norm_kind(raw: Any) -> str:
    s = str(raw or '').strip().upper()
    if s in {'BUY', 'BOUGHT', 'BOT', 'LONG', '买入', '买', '申购', '定投', '加仓', 'BUY_EXTERNAL', 'BUY_CASH'}:
        return 'BUY'
    if s in {'SELL', 'SOLD', 'SHORT', '卖出', '卖', '赎回', '减仓', 'SELL_CASH', 'SELL_WITHDRAW'}:
        return 'SELL'
    if s in {'DEPOSIT', '入金', '转入', '充值', '划入'}:
        return 'DEPOSIT'
    if s in {'WITHDRAWAL', 'WITHDRAW', '出金', '转出', '提现', '划出'}:
        return 'WITHDRAWAL'
    if s in {'OPENING', '期初'}:
        return 'OPENING'
    if s in {'DIVIDEND', '分红', '股息', '利息', '派息'}:
        return 'DIVIDEND'
    if s in {'FEE', '手续费', '费用'}:
        return 'FEE'
    if s in {'FX_CONVERT', 'FX', 'EXCHANGE', 'CONVERT', '换汇', '兑换'}:
        return 'FX_CONVERT'
    return s


def _build_existing_lookup(
    session,
    owner: str,
    account_id: str | None,
    *,
    ignore_record_only: bool = False,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str, str], list[dict[str, Any]]]]:
    """Build live lookup preferring active records over retracted ones (supports re-import of retracted refs!)."""
    by_ref_active: dict[tuple[str, str], dict[str, Any]] = {}
    by_ref_retracted: dict[tuple[str, str], dict[str, Any]] = {}
    suspected: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

    if account_id:
        for ev in session.scalars(select(Event).where(Event.owner_id == owner, Event.account_id == account_id)):
            ev_meta = ev.evidence if isinstance(ev.evidence, dict) else {}
            orig_sid = str(ev_meta.get('original_source_id') or ev.source_id)
            rec = {
                'active': bool(ev.active),
                'symbol': ev.symbol,
                'currency': ev.currency,
                'kind': ev.kind,
                'quantity': ev.quantity,
                'price': ev.price,
                'fee': ev.fee,
                'occurred_at': ev.occurred_at,
            }
            if ev.active:
                by_ref_active[(str(ev.source_id), str(ev.kind).upper())] = rec
                suspected.setdefault((ev.symbol.upper(), ev.currency.upper(), ev.kind.upper()), []).append(rec)
            else:
                by_ref_retracted.setdefault((orig_sid, str(ev.kind).upper()), rec)

    for act in load_position_actions(session, owner):
        if account_id and str(act.get('account_id') or '') not in {'', account_id}:
            continue
        if ignore_record_only and bool(act.get('record_only')):
            continue
        raw_t = str(act.get('action_type') or '').upper()
        norm_k = _norm_kind(raw_t)
        is_active = not bool(act.get('reverted'))
        rec = {
            'active': is_active,
            'symbol': str(act.get('symbol') or ''),
            'currency': str(act.get('currency') or ''),
            'kind': norm_k,
            'quantity': act.get('quantity'),
            'price': act.get('price'),
            'occurred_at': act.get('occurred_at'),
        }
        ext = str(act.get('external_ref') or '').strip()
        if ext:
            if is_active:
                by_ref_active.setdefault((ext, norm_k), rec)
            else:
                by_ref_retracted.setdefault((ext, norm_k), rec)
        if is_active:
            suspected.setdefault((rec['symbol'].upper(), rec['currency'].upper(), norm_k), []).append(rec)

    by_ref: dict[tuple[str, str], dict[str, Any]] = {**by_ref_retracted, **by_ref_active}
    return by_ref, suspected


def _match_account_candidates(session, owner: str, platform_id: str, legacy_platform: str, currency_hint: str | None) -> list[dict[str, Any]]:
    accts = list(session.scalars(select(Account).where(Account.owner_id == owner).order_by(Account.name, Account.id)))
    matched: list[dict[str, Any]] = []
    for a in accts:
        a_info = resolve_platform_hint(a.platform)
        plat_match = bool(
            (platform_id not in {'unknown', ''} and a_info['platform_id'] == platform_id)
            or (legacy_platform and a.platform.lower() == legacy_platform.lower())
        )
        cur_match = bool(currency_hint and str(a.currency or '').upper() == currency_hint.upper())
        if plat_match and (cur_match or not currency_hint):
            matched.append({
                'id': a.id,
                'name': a.name,
                'platform': a.platform,
                'currency': a.currency,
                'match_reason': '平台与币种匹配' if cur_match else '平台匹配（请确认币种）',
            })
        elif not plat_match and cur_match and platform_id == 'unknown':
            matched.append({
                'id': a.id,
                'name': a.name,
                'platform': a.platform,
                'currency': a.currency,
                'match_reason': '币种匹配（平台待确认）',
            })
    return matched


def _classify_csv_row(
    raw_dict: dict[str, Any],
    mapped: dict[str, Any],
    *,
    tz_spec: str | None,
    row_index: int,
    section_name: str,
) -> dict[str, Any]:
    raw_text = ' | '.join(f'{k}={v}' for k, v in raw_dict.items() if v is not None and str(v).strip())
    low_all = raw_text.lower()
    row_type_raw = str(mapped.get('row_type') or '').strip().lower()
    sym_raw = preserve_raw_symbol(mapped.get('symbol'))
    kind_raw = _norm_kind(mapped.get('kind'))

    # 1. Explicit opening / closing balance evidence rows -> verification (NEVER trade!)
    if row_type_raw in {'opening_balance', 'opening', '期初余额', '期初'}:
        amt = parse_decimal_opt(mapped.get('gross_amount'))
        if amt is None:
            amt = parse_decimal_opt(mapped.get('net_amount'))
        if amt is None:
            amt = parse_decimal_opt(mapped.get('quantity'))
        return {
            'row_index': row_index,
            'section_name': section_name,
            'locator': {'row': row_index + 1, 'section': section_name},
            'raw_text': raw_text[:2000],
            'raw_data': {str(k): ('' if v is None else str(v)) for k, v in raw_dict.items()},
            'role': 'verification',
            'role_reason': '期初余额核验行，仅用于严格账本余额核平。',
            'included': False,
            'external_ref': str(mapped.get('external_ref') or '').strip(),
            'kind': 'OPENING_BALANCE',
            'symbol': sym_raw,
            'trade_currency': str(mapped.get('currency') or '').strip().upper(),
            'settle_currency': str(mapped.get('settle_currency') or '').strip().upper(),
            'report_currency': str(mapped.get('report_currency') or '').strip().upper(),
            'quantity': None, 'price': None, 'gross_amount': amt, 'net_amount': None,
            'fee': None, 'fee_currency': '', 'fee_missing': False, 'fee_source': 'raw',
            'raw_occurred_at': str(mapped.get('occurred_at') or mapped.get('trade_date') or '').strip(),
            'has_explicit_tz': False, 'raw_local_dt': '', 'time_precision': 'unknown',
            'occurred_at_utc': None, 'dst_issue': None,
            'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
            'fx_pair_id': None, 'manual_override': None,
        }
    if row_type_raw in {'closing_balance', 'closing', '期末余额', '期末'}:
        amt = parse_decimal_opt(mapped.get('gross_amount'))
        if amt is None:
            amt = parse_decimal_opt(mapped.get('net_amount'))
        if amt is None:
            amt = parse_decimal_opt(mapped.get('quantity'))
        return {
            'row_index': row_index,
            'section_name': section_name,
            'locator': {'row': row_index + 1, 'section': section_name},
            'raw_text': raw_text[:2000],
            'raw_data': {str(k): ('' if v is None else str(v)) for k, v in raw_dict.items()},
            'role': 'verification',
            'role_reason': '期末余额核验行，仅用于严格账本余额核平。',
            'included': False,
            'external_ref': str(mapped.get('external_ref') or '').strip(),
            'kind': 'CLOSING_BALANCE',
            'symbol': sym_raw,
            'trade_currency': str(mapped.get('currency') or '').strip().upper(),
            'settle_currency': str(mapped.get('settle_currency') or '').strip().upper(),
            'report_currency': str(mapped.get('report_currency') or '').strip().upper(),
            'quantity': None, 'price': None, 'gross_amount': amt, 'net_amount': None,
            'fee': None, 'fee_currency': '', 'fee_missing': False, 'fee_source': 'raw',
            'raw_occurred_at': str(mapped.get('occurred_at') or mapped.get('trade_date') or '').strip(),
            'has_explicit_tz': False, 'raw_local_dt': '', 'time_precision': 'unknown',
            'occurred_at_utc': None, 'dst_issue': None,
            'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
            'fx_pair_id': None, 'manual_override': None,
        }

    # 2. Explicit subtotal / summary / equivalent rows -> verification or excluded (NEVER trade!)
    is_equiv = (
        row_type_raw in {'equivalent', 'fx_ref', 'reference', '折算', '等值'}
        or any(w in low_all for w in _EQUIV_WORDS)
    )
    is_subtotal = (
        row_type_raw in {'subtotal', 'total', 'summary', '小计', '合计', '汇总'}
        or sym_raw in {'TOTAL', 'SUBTOTAL', '小计', '合计', '汇总'}
        or kind_raw in {'TOTAL', 'SUBTOTAL', 'SUMMARY', '小计', '合计'}
    )
    if is_equiv:
        return {
            'row_index': row_index,
            'section_name': section_name,
            'locator': {'row': row_index + 1, 'section': section_name},
            'raw_text': raw_text[:2000],
            'raw_data': {str(k): ('' if v is None else str(v)) for k, v in raw_dict.items()},
            'role': 'excluded',
            'role_reason': '折算/等值参考行，不计入现金或成交。',
            'included': False,
            'external_ref': str(mapped.get('external_ref') or '').strip(),
            'kind': kind_raw,
            'symbol': sym_raw,
            'trade_currency': str(mapped.get('currency') or '').strip().upper(),
            'settle_currency': str(mapped.get('settle_currency') or '').strip().upper(),
            'report_currency': str(mapped.get('report_currency') or '').strip().upper(),
            'quantity': None, 'price': None, 'gross_amount': parse_decimal_opt(mapped.get('gross_amount')),
            'net_amount': parse_decimal_opt(mapped.get('net_amount')),
            'fee': None, 'fee_currency': '', 'fee_missing': False, 'fee_source': 'raw',
            'raw_occurred_at': str(mapped.get('occurred_at') or mapped.get('trade_date') or '').strip(),
            'has_explicit_tz': False, 'raw_local_dt': '', 'time_precision': 'unknown',
            'occurred_at_utc': None, 'dst_issue': None,
            'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
            'fx_pair_id': None, 'manual_override': None,
        }
    if is_subtotal or (not sym_raw and any(w in low_all for w in _SUBTOTAL_WORDS)):
        return {
            'row_index': row_index,
            'section_name': section_name,
            'locator': {'row': row_index + 1, 'section': section_name},
            'raw_text': raw_text[:2000],
            'raw_data': {str(k): ('' if v is None else str(v)) for k, v in raw_dict.items()},
            'role': 'verification',
            'role_reason': '小计/汇总行，仅保留作辅助核验，不重复入账。',
            'included': False,
            'external_ref': str(mapped.get('external_ref') or '').strip(),
            'kind': kind_raw,
            'symbol': sym_raw,
            'trade_currency': str(mapped.get('currency') or '').strip().upper(),
            'settle_currency': str(mapped.get('settle_currency') or '').strip().upper(),
            'report_currency': str(mapped.get('report_currency') or '').strip().upper(),
            'quantity': parse_decimal_opt(mapped.get('quantity')),
            'price': None,
            'gross_amount': parse_decimal_opt(mapped.get('gross_amount')),
            'net_amount': parse_decimal_opt(mapped.get('net_amount')),
            'fee': parse_decimal_opt(mapped.get('fee')),
            'fee_currency': str(mapped.get('fee_currency') or mapped.get('currency') or '').strip().upper(),
            'fee_missing': False,
            'fee_source': 'raw',
            'raw_occurred_at': str(mapped.get('occurred_at') or mapped.get('trade_date') or '').strip(),
            'has_explicit_tz': False, 'raw_local_dt': '', 'time_precision': 'unknown',
            'occurred_at_utc': None, 'dst_issue': None,
            'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
            'fx_pair_id': None, 'manual_override': None,
        }

    # 2. Trade / cash / FX candidate row
    ts_info = parse_canonical_timestamp(
        mapped.get('occurred_at'),
        raw_date=mapped.get('trade_date'),
        raw_clock=mapped.get('trade_clock'),
        tz_spec=tz_spec,
    )
    fee_info = parse_canonical_fee(mapped.get('fee'))
    qty = parse_decimal_opt(mapped.get('quantity'))
    px = parse_decimal_opt(mapped.get('price'))
    gross = parse_decimal_opt(mapped.get('gross_amount'))
    net = parse_decimal_opt(mapped.get('net_amount'))
    cur = str(mapped.get('currency') or '').strip().upper()
    fee_cur = str(mapped.get('fee_currency') or cur).strip().upper()
    ext_ref = str(mapped.get('external_ref') or '').strip()
    fx_pid = str(mapped.get('fx_pair_id') or '').strip() or None

    recognized_kind = kind_raw in {'BUY', 'SELL', 'DEPOSIT', 'WITHDRAWAL', 'OPENING', 'DIVIDEND', 'FEE', 'FX_CONVERT'}
    if recognized_kind and (sym_raw or cur):
        role = 'trade'
        role_reason = '识别为交易/现金/换汇候选行'
        included = True
    else:
        role = 'unresolved'
        role_reason = '无法可靠识别交易类型或标的，已保留待人工分类（未静默跳过）。'
        included = False

    return {
        'row_index': row_index,
        'section_name': section_name,
        'locator': {'row': row_index + 1, 'section': section_name},
        'raw_text': raw_text[:2000],
        'raw_data': {str(k): ('' if v is None else str(v)) for k, v in raw_dict.items()},
        'role': role,
        'role_reason': role_reason,
        'included': included,
        'external_ref': ext_ref,
        'kind': kind_raw,
        'symbol': sym_raw,
        'trade_currency': cur,
        'settle_currency': str(mapped.get('settle_currency') or cur).strip().upper(),
        'report_currency': str(mapped.get('report_currency') or '').strip().upper(),
        'quantity': qty,
        'price': px,
        'gross_amount': gross,
        'net_amount': net,
        'fee': fee_info['fee'],
        'fee_currency': fee_cur,
        'fee_missing': fee_info['fee_missing'],
        'fee_source': fee_info['fee_source'],
        'raw_occurred_at': ts_info['raw_occurred_at'],
        'has_explicit_tz': ts_info['has_explicit_tz'],
        'raw_local_dt': ts_info['raw_local_dt'],
        'time_precision': ts_info['time_precision'],
        'occurred_at_utc': ts_info['occurred_at_utc'],
        'dst_issue': ts_info['dst_issue'],
        'field_sources': {
            'occurred_at': 'raw' if ts_info['has_explicit_tz'] else ('derived' if ts_info['occurred_at_utc'] else 'raw'),
            'fee': fee_info['fee_source'],
        },
        'duplicate_status': 'none',
        'issues': [],
        'warnings': [],
        'fx_pair_id': fx_pid,
        'manual_override': None,
    }


def _extract_tabular_records(path: Path, suffix: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, str, bool]:
    """Extract records from CSV/TSV/TXT/XLSX/JSON without executing macros or formulas.

    Returns `(records, sections, extractor_layer, extractor_name, l1_certified)`.
    """
    if suffix in {'.csv', '.tsv', '.txt'}:
        blob = path.read_bytes()
        try:
            text = blob.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = blob.decode('gb18030')
        delim = '\t' if suffix == '.tsv' else ','
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=',;\t')
            delim = dialect.delimiter
        except Exception:
            pass
        reader = csv.DictReader(io.StringIO(text), delimiter=delim)
        headers = list(reader.fieldnames or [])
        norm_headers = {re.sub(r'[\s\-_/:：]+', '', h.strip().lower()) for h in headers if h}
        is_std = {'sourceid', 'occurredat', 'kind', 'symbol', 'currency', 'quantity', 'price', 'fee', 'feecurrency'}.issubset(norm_headers)
        recs = [{'_section': 'csv', '_raw': dict(r)} for r in reader if any(v is not None and str(v).strip() for v in r.values())]
        return (
            recs,
            [{'name': 'csv', 'row_count': len(recs), 'headers': headers}],
            'L1' if is_std else 'L2',
            'standard_template_csv' if is_std else 'generic_table_csv',
            bool(is_std),
        )
    if suffix == '.xlsx':
        from openpyxl import load_workbook
        wb = load_workbook(path, read_only=True, data_only=False)
        try:
            recs: list[dict[str, Any]] = []
            sections: list[dict[str, Any]] = []
            all_std = False
            for idx, sname in enumerate(wb.sheetnames):
                ws = wb[sname]
                it = ws.iter_rows(values_only=True)
                try:
                    header_row = next(it)
                except StopIteration:
                    continue
                headers = [str(c).strip() if c is not None else f'col_{i}' for i, c in enumerate(header_row)]
                count = 0
                for vals in it:
                    if not any(v is not None and str(v).strip() != '' for v in vals):
                        continue
                    # Never execute formulas (keep literal string if formula cell!)
                    row_d = dict(zip(headers, vals))
                    recs.append({'_section': sname, '_raw': row_d})
                    count += 1
                sections.append({'name': sname, 'row_count': count, 'headers': headers})
                if idx == 0:
                    norm_h = {re.sub(r'[\s\-_/:：]+', '', h.lower()) for h in headers}
                    all_std = {'sourceid', 'occurredat', 'kind', 'symbol', 'currency', 'quantity', 'price', 'fee', 'feecurrency'}.issubset(norm_h)
            return recs, sections, ('L1' if all_std else 'L2'), ('standard_template_xlsx' if all_std else 'generic_xlsx'), bool(all_std)
        finally:
            wb.close()
    if suffix == '.json':
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        items = data if isinstance(data, list) else (
            next((data[k] for k in ('trades', 'items', 'rows', 'data', 'orders') if isinstance(data.get(k), list)), [])
            if isinstance(data, dict) else []
        )
        recs = [{'_section': 'json', '_raw': x} for x in items if isinstance(x, dict)]
        return recs, [{'name': 'json', 'row_count': len(recs)}], 'L2', 'generic_json', False
    return [], [], 'L2', 'unsupported_generic', False


def _extract_source_rows(
    path: Path,
    suffix: str,
    currency_hint: str | None,
    platform_hint: str | None,
    tz_spec: str | None,
    *,
    section_mappings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run L1/L2 extraction (IBKR Activity CSV, multi-section/multi-sheet CSV/XLSX, JSON, PDF)."""
    # 1. IBKR Activity Statement multi-section CSV (English & Chinese, experimental: l1_certified=False!)
    if not section_mappings and is_ibkr_activity_csv(path, suffix):
        bundle = parse_ibkr_activity_csv(path, tz_spec=tz_spec)
        # Keep extractor-level warnings/issues inside raw_data so they survive review re-verification!
        for r in bundle['rows']:
            if r.get('issues') or r.get('warnings'):
                rd = dict(r.get('raw_data') or {})
                if r.get('issues'):
                    rd['_extractor_issues'] = list(r['issues'])
                if r.get('warnings'):
                    rd['_extractor_warnings'] = list(r['warnings'])
                r['raw_data'] = rd
        det_rows = [
            {'occurred_at': r['raw_occurred_at'], 'symbol': r['symbol'], 'currency': r['trade_currency']}
            for r in bundle['rows'] if r['role'] == 'trade'
        ]
        tz_det = detect_statement_metadata(
            [f'{platform_hint or ""} {bundle.get("metadata_summary", {}).get("timezone_hint") or ""}'.strip()],
            det_rows,
        )
        bundle['metadata_summary']['timezone_detection'] = tz_det
        bundle['metadata_summary']['detected_platform'] = 'IBKR'
        return bundle

    # 2. Generic multi-section CSV/TSV/TXT & multi-sheet XLSX with semantic mapping & manual overrides
    if suffix in {'.csv', '.tsv', '.txt', '.xlsx'}:
        gt = extract_generic_table_bundle(path, suffix, section_mappings=section_mappings)
        rows: list[dict[str, Any]] = []
        opening_balances: dict[str, str] = {}
        closing_balances: dict[str, str] = {}
        amb_all: list[dict[str, Any]] = []
        for sec in gt['sections']:
            for a in sec.get('ambiguous_columns') or []:
                amb_all.append({**a, 'section_id': sec['section_id'], 'section_name': sec['name']})
        for idx, rec in enumerate(gt['records'], 1):
            if rec.get('skip_section'):
                crow = {
                    'row_index': idx,
                    'section_name': str(rec['section_name'])[:80],
                    'locator': {
                        'row': rec['row_no'],
                        'header_row': rec['header_row'],
                        'section': rec['section_name'],
                        'section_id': rec['section_id'],
                        'sheet': rec['sheet'],
                    },
                    'raw_text': ' | '.join(f'{k}={v}' for k, v in rec['raw'].items() if v)[:2000],
                    'raw_data': {str(k): str(v) for k, v in rec['raw'].items()},
                    'role': 'excluded',
                    'role_reason': '用户手工标记忽略该分段/工作表（未静默丢弃）。',
                    'included': False,
                    'external_ref': '', 'kind': '', 'symbol': '', 'trade_currency': '', 'settle_currency': '', 'report_currency': '',
                    'quantity': None, 'price': None, 'gross_amount': None, 'net_amount': None,
                    'fee': None, 'fee_currency': '', 'fee_missing': False, 'fee_source': 'raw',
                    'raw_occurred_at': '', 'has_explicit_tz': False, 'raw_local_dt': '', 'time_precision': 'unknown',
                    'occurred_at_utc': None, 'dst_issue': None,
                    'field_sources': {}, 'duplicate_status': 'none', 'issues': [], 'warnings': [],
                    'fx_pair_id': None, 'manual_override': None,
                }
                rows.append(crow)
                continue
            crow = _classify_csv_row(
                rec['raw'],
                rec['mapped'],
                tz_spec=tz_spec,
                row_index=idx,
                section_name=str(rec['section_name'])[:80],
            )
            crow['locator'] = {
                'row': rec['row_no'],
                'header_row': rec['header_row'],
                'section': rec['section_name'],
                'section_id': rec['section_id'],
                'sheet': rec['sheet'],
            }
            if rec.get('has_formula'):
                rd = dict(crow.get('raw_data') or {})
                rd['_extractor_warnings'] = ['检测到公式单元格，已按安全策略保留原文不执行计算，请人工核对数值。']
                crow['raw_data'] = rd
                crow['warnings'] = list(rd['_extractor_warnings'])
            if crow['kind'] == 'OPENING_BALANCE' and crow['trade_currency'] and crow['gross_amount'] is not None:
                opening_balances[crow['trade_currency']] = str(crow['gross_amount'])
            elif crow['kind'] == 'CLOSING_BALANCE' and crow['trade_currency'] and crow['gross_amount'] is not None:
                closing_balances[crow['trade_currency']] = str(crow['gross_amount'])
            rows.append(crow)
        det_rows_for_tz = [
            {'occurred_at': r['raw_occurred_at'], 'symbol': r['symbol'], 'currency': r['trade_currency']}
            for r in rows if r['role'] == 'trade'
        ]
        tz_det = detect_statement_metadata(
            [f'{platform_hint or ""} {currency_hint or ""}'.strip()],
            det_rows_for_tz,
        )
        notes = [f'提取路径：{gt["extractor_layer"]} / {gt["extractor_name"]}（规则版本 {RULE_VERSION}）。', *gt['notes']]
        if not gt['l1_certified']:
            notes.append('通用提取模式：需人工核对账户、字段映射、费用与时间后再提交。')
        return {
            'extractor_layer': gt['extractor_layer'],
            'extractor_name': gt['extractor_name'],
            'l1_certified': gt['l1_certified'],
            'sections': gt['sections'],
            'rows': rows,
            'notes': notes,
            'opening_balances': opening_balances or None,
            'closing_balances': closing_balances or None,
            'metadata_summary': {
                'timezone_detection': tz_det,
                'detected_platform': platform_hint or None,
                'ambiguous_columns': amb_all,
                'saved_section_mappings': section_mappings or [],
                'formula_cells': gt.get('formula_cells', 0),
            },
        }

    # 3. JSON tabular/structured source
    if suffix == '.json':
        recs, sections, layer, ext_name, l1_cert = _extract_tabular_records(path, suffix)
        rows = []
        opening_balances = {}
        closing_balances = {}
        try:
            jdata = json.loads(path.read_text(encoding='utf-8-sig'))
            if isinstance(jdata, dict):
                if isinstance(jdata.get('opening_balances'), dict):
                    opening_balances = {str(k).upper(): str(v) for k, v in jdata['opening_balances'].items() if v is not None}
                if isinstance(jdata.get('closing_balances'), dict):
                    closing_balances = {str(k).upper(): str(v) for k, v in jdata['closing_balances'].items() if v is not None}
        except Exception:
            pass
        for idx, entry in enumerate(recs, 1):
            raw_d = entry['_raw']
            mapped: dict[str, Any] = {}
            for k, v in raw_d.items():
                nk = re.sub(r'[\s\-_/:：]+', '', str(k or '').strip().lower())
                canon = _NORM_ALIAS_MAP.get(nk)
                if canon and (canon not in mapped or not mapped[canon]):
                    mapped[canon] = v
            crow = _classify_csv_row(raw_d, mapped, tz_spec=tz_spec, row_index=idx, section_name=entry['_section'])
            if crow['kind'] == 'OPENING_BALANCE' and crow['trade_currency'] and crow['gross_amount'] is not None:
                opening_balances[crow['trade_currency']] = str(crow['gross_amount'])
            elif crow['kind'] == 'CLOSING_BALANCE' and crow['trade_currency'] and crow['gross_amount'] is not None:
                closing_balances[crow['trade_currency']] = str(crow['gross_amount'])
            rows.append(crow)
        det_rows_for_tz = [
            {'occurred_at': r['raw_occurred_at'], 'symbol': r['symbol'], 'currency': r['trade_currency']}
            for r in rows if r['role'] == 'trade'
        ]
        tz_det = detect_statement_metadata(
            [f'{platform_hint or ""} {currency_hint or ""}'.strip()],
            det_rows_for_tz,
        )
        notes = [f'提取路径：{layer} / {ext_name}（规则版本 {RULE_VERSION}）。', '通用提取模式：需人工核对账户、字段映射、费用与时间后再提交。']
        return {
            'extractor_layer': layer,
            'extractor_name': ext_name,
            'l1_certified': l1_cert,
            'sections': sections,
            'rows': rows,
            'notes': notes,
            'opening_balances': opening_balances or None,
            'closing_balances': closing_balances or None,
            'metadata_summary': {
                'timezone_detection': tz_det,
                'detected_platform': platform_hint or None,
            },
        }

    if suffix == '.pdf':
        from ..adapters import parse_file
        from .broker_statement import adapt_moomoo_pdf_bundle

        legacy_payload = parse_file(path, currency_hint or 'USD', platform_hint)
        summ = legacy_payload.get('statement_summary') or {}
        parser_name = str(summ.get('parser') or 'pdf_generic')
        if parser_name == 'moomoo_english_pdf':
            return adapt_moomoo_pdf_bundle(legacy_payload, tz_spec=tz_spec)
        l1_cert = parser_name in {'okx_unified_pdf', 'moomoo_english_pdf'}
        rows = []
        for idx, r in enumerate(legacy_payload.get('rows') or [], 1):
            ev = r.get('evidence') if isinstance(r.get('evidence'), dict) else {}
            raw_oa = str(ev.get('raw_occurred_at') or r.get('occurred_at') or '').strip()
            ts_info = parse_canonical_timestamp(
                r.get('occurred_at') if ev.get('has_explicit_tz') else (ev.get('raw_local_dt') or raw_oa),
                tz_spec=tz_spec or legacy_payload.get('timezone_iana') or legacy_payload.get('timezone_offset'),
            )
            fee_info = parse_canonical_fee(r.get('fee'))
            rows.append({
                'row_index': idx,
                'section_name': f'page_{ev.get("page", 1)}',
                'locator': {'page': ev.get('page', 1), 'section': parser_name},
                'raw_text': json.dumps(ev.get('raw') or r, ensure_ascii=False)[:2000],
                'raw_data': {k: str(v) for k, v in r.items() if k != 'evidence'},
                'role': 'trade',
                'role_reason': f'由 {parser_name} 解析提取',
                'included': True,
                'external_ref': str(r.get('source_id') or '').strip(),
                'kind': _norm_kind(r.get('kind')),
                'symbol': preserve_raw_symbol(r.get('symbol')),
                'trade_currency': str(r.get('currency') or '').strip().upper(),
                'settle_currency': str(r.get('currency') or '').strip().upper(),
                'report_currency': str(summ.get('base_currency') or '').strip().upper(),
                'quantity': parse_decimal_opt(r.get('quantity')),
                'price': parse_decimal_opt(r.get('price')),
                'gross_amount': None,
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
        return {
            'extractor_layer': 'L1' if l1_cert else 'L2',
            'extractor_name': parser_name,
            'l1_certified': l1_cert,
            'sections': [{'name': parser_name, 'row_count': len(rows)}],
            'rows': rows,
            'notes': list(legacy_payload.get('notes') or []),
            'opening_balances': None,
            'closing_balances': legacy_payload.get('closing_balances'),
            'metadata_summary': summ,
        }

    # Images: saved safely for human review (no OCR in M1a!)
    return {
        'extractor_layer': 'L2',
        'extractor_name': 'image_manual_only',
        'l1_certified': False,
        'sections': [{'name': 'image', 'row_count': 0}],
        'rows': [],
        'notes': ['图片已安全保存供原图核对；M1a 不执行自动 OCR，请人工对照补录或上传 CSV/XLSX/PDF。'],
        'opening_balances': None,
        'closing_balances': None,
        'metadata_summary': {'ocr_enabled': False},
    }


def _opening_conflict(session, owner: str, account_id: str) -> bool:
    from ..manual_holdings import latest_snapshots
    from ..position_events import load_position_actions, load_dca_execs, load_dca_plans
    if any(not snap.archived for snap in latest_snapshots(session, {account_id}).values()):
        return True
    if any(a.get('account_id') == account_id and not a.get('reverted') and not a.get('record_only')
           for a in load_position_actions(session, owner)):
        return True
    plans = {p['id'] for p in load_dca_plans(session, owner) if p.get('account_id') == account_id and p.get('id')}
    return any((e.get('account_id') == account_id or e.get('plan_id') in plans)
               and e.get('status') in {'pending', 'awaiting_nav'} for e in load_dca_execs(session, owner))


def _persist_parse_version(
    session,
    src: ImportSource,
    extracted: dict[str, Any],
    *,
    owner: str,
    manual_edits: list[dict[str, Any]] | None = None,
) -> ImportParseVersion:
    next_ver = int(src.latest_version_no or 0) + 1
    src.latest_version_no = next_ver

    rows = extracted['rows']
    acct_cands = _match_account_candidates(
        session, owner, src.platform_id,
        resolve_platform_hint(src.platform_display)['legacy_platform'],
        src.currency_hint,
    )
    by_ref, suspected = _build_existing_lookup(
        session,
        owner,
        src.selected_account_id,
        ignore_record_only=(src.selected_mode == 'ledger'),
    )
    meta_in = dict(extracted.get('metadata_summary') or {})
    stmt_period_in = extracted.get('statement_period') or meta_in.get('statement_period_parsed')
    closing_pos_in = extracted.get('closing_positions') or meta_in.get('closing_positions')
    opening_pos_in = extracted.get('opening_positions') or meta_in.get('opening_positions')

    from .broker_statement import has_continuous_verified_prior_history, statement_period_utc_bounds

    eff_period_tz = (
        (src.timezone_spec if src.timezone_mode == 'manual_override' else None)
        or meta_in.get('timezone_hint_iana')
        or (stmt_period_in.get('timezone') if isinstance(stmt_period_in, dict) else None)
    )
    period_start_utc, period_end_utc = statement_period_utc_bounds(stmt_period_in, tz_spec=eff_period_tz)

    sel_acct_cur: str | None = None
    existing_cash: Any = None
    existing_positions: dict[str, Any] = {}
    has_existing_evs = False
    has_any_active_evs = False
    has_cont_prior_hist = False
    if src.selected_account_id:
        from decimal import Decimal as _Dec
        from datetime import timezone as _tz
        from ..domain import compute as _compute
        sel_acct = session.scalar(select(Account).where(Account.id == src.selected_account_id, Account.owner_id == owner))
        if sel_acct is not None:
            sel_acct_cur = sel_acct.currency
            all_acct_evs = list(
                session.scalars(
                    select(Event).where(Event.owner_id == owner, Event.account_id == sel_acct.id, Event.active == 1)
                )
            )
            has_any_active_evs = bool(all_acct_evs)
            has_cont_prior_hist = has_continuous_verified_prior_history(
                session,
                owner,
                sel_acct.id,
                sel_acct.currency,
                stmt_period_in.get('statement_from') if isinstance(stmt_period_in, dict) else None,
            )
            # Opening baseline events strictly BEFORE period_start_utc, PLUS any OPENING event already
            # established for this exact period (so same-month partial-overlap backfill sees opening cash!).
            baseline_rows = []
            for e in all_acct_evs:
                ev_utc = e.occurred_at.astimezone(_tz.utc)
                if period_start_utc is None:
                    baseline_rows.append(e)
                elif ev_utc < period_start_utc:
                    baseline_rows.append(e)
                elif period_end_utc is not None and e.kind == 'OPENING' and period_start_utc <= ev_utc < period_end_utc:
                    baseline_rows.append(e)
            active_evs = [
                {
                    'source_id': e.source_id,
                    'occurred_at': e.occurred_at.astimezone(_tz.utc).isoformat(),
                    'kind': e.kind,
                    'symbol': e.symbol,
                    'currency': e.currency,
                    'quantity': str(e.quantity),
                    'price': str(e.price),
                    'fee': str(e.fee),
                    'fee_currency': e.fee_currency,
                }
                for e in baseline_rows
            ]
            has_existing_evs = bool(active_evs)
            try:
                if active_evs:
                    dom_st = _compute(active_evs, {}, sel_acct.currency)
                    existing_cash = _Dec(str(dom_st['cash']))
                    for _p in (dom_st.get('positions') or []):
                        if isinstance(_p, dict) and _p.get('symbol'):
                            _q = parse_decimal_opt(_p.get('quantity'))
                            if _q is not None and _q != 0:
                                existing_positions[str(_p['symbol']).strip().upper()] = _q
                else:
                    existing_cash = _Dec(0)
            except Exception:
                existing_cash = None
    elif src.new_account_spec and src.new_account_spec.get('currency'):
        from decimal import Decimal as _Dec
        sel_acct_cur = str(src.new_account_spec['currency']).upper()
        existing_cash = _Dec(0)

    review_snap_cur = str(meta_in.get('review_snapshot_currency') or '').strip().upper() or None
    if src.selected_mode == 'manual_snapshot' and not review_snap_cur and sel_acct_cur:
        review_snap_cur = str(sel_acct_cur).strip().upper() or None
    review_excl_raw = meta_in.get('review_excluded_row_indices')
    review_excl = sorted({int(i) for i in review_excl_raw}) if isinstance(review_excl_raw, list) else []

    expected_snap_ids: dict[str, str | None] | None = None
    if src.selected_mode == 'manual_snapshot' and src.selected_account_id:
        from ..manual_holdings import latest_snapshots as _latest_snaps

        latest_by_key = _latest_snaps(session)
        excl_set_v = set(review_excl)
        expected_snap_ids = {}
        for r in rows:
            if int(r.get('row_index', -1)) in excl_set_v:
                continue
            if not r.get('included') or r.get('role') != 'trade':
                continue
            if str(r.get('kind') or '').strip().upper() != 'HOLDING_SNAPSHOT':
                continue
            sym_u = str(r.get('symbol') or '').strip().upper()
            if not sym_u:
                continue
            prev_s = latest_by_key.get((src.selected_account_id, sym_u))
            expected_snap_ids[sym_u] = prev_s.id if prev_s is not None else None

    overlap_res_map: dict[str, str] = {}
    for oc in (meta_in.get('overlap_candidates') or []):
        if isinstance(oc, dict) and oc.get('id'):
            overlap_res_map[str(oc['id'])] = str(oc.get('resolution') or 'pending')

    verdict_info = verify_parse_version(
        source_id=src.id,
        version_no=next_ver,
        extractor_layer=extracted['extractor_layer'],
        l1_certified=bool(extracted['l1_certified']),
        rows=rows,
        account_candidates=acct_cands,
        selected_account_id=src.selected_account_id,
        new_account_spec=src.new_account_spec,
        selected_mode=src.selected_mode,
        timezone_mode=src.timezone_mode,
        timezone_spec=src.timezone_spec,
        timezone_confirmed=bool(src.timezone_confirmed),
        existing_by_ref=by_ref,
        existing_suspected_index=suspected,
        closing_balances=extracted.get('closing_balances'),
        opening_balances=extracted.get('opening_balances'),
        opening_positions=opening_pos_in,
        closing_positions=closing_pos_in,
        existing_account_positions=existing_positions or None,
        statement_period=stmt_period_in,
        has_manual_edits=bool(manual_edits),
        selected_account_currency=sel_acct_cur,
        existing_account_cash=existing_cash,
        has_existing_ledger_events=has_existing_evs,
        has_continuous_verified_prior_history=has_cont_prior_hist,
        period_start_utc=period_start_utc,
        period_end_utc=period_end_utc,
        ambiguous_columns=meta_in.get('ambiguous_columns'),
        extractor_hard_blocks=meta_in.get('extractor_hard_blocks'),
        manifest_version=int(src.package_manifest_version or 0),
        package_fingerprint=src.package_fingerprint,
        extract_generation=int(src.extract_generation or 0),
        overlap_resolutions=overlap_res_map or None,
        snapshot_currency=review_snap_cur if src.selected_mode == 'manual_snapshot' else None,
        excluded_row_indices=review_excl if (src.selected_mode == 'manual_snapshot' and review_excl) else None,
        expected_manual_snapshot_ids=expected_snap_ids,
    )

    if src.selected_mode == 'ledger' and sel_acct_cur and not has_existing_evs:
        preview = verdict_info['impact_preview']
        conflict = bool(src.selected_account_id and _opening_conflict(session, owner, src.selected_account_id))
        if has_any_active_evs and preview['opening_seed_by_currency']:
            verdict_info['hard_blocks'].append({
                'code': 'duplicate_opening_baseline',
                'message': '目标账户已有更晚账期的账本流水，禁止向前补录时插入第二个期初现金基线（防双倍期初）；请先撤回更晚账期或按时间顺序导入。',
            })
            verdict_info['verdict'] = 'blocked'
            verdict_info['auto_commit_eligible'] = False
        if conflict and preview['opening_seed_by_currency']:
            verdict_info['hard_blocks'].append({'code': 'opening_conflict', 'message': '账户已有手填持仓、持仓操作或在途定投，不能建立期初现金。'})
            verdict_info['verdict'] = 'blocked'
            verdict_info['auto_commit_eligible'] = False
        opening = parse_decimal_opt((extracted.get('opening_balances') or {}).get(sel_acct_cur))
        if (not conflict and not has_any_active_evs and not preview['opening_seed_by_currency'] and opening is not None and opening > 0
                and any(b['code'] == 'strict_opening_mismatch' for b in verdict_info['hard_blocks'])):
            preview['seed_currency'] = sel_acct_cur

    pv = ImportParseVersion(
        owner_id=owner,
        source_id=src.id,
        version_no=next_ver,
        extractor_layer=extracted['extractor_layer'],
        extractor_name=extracted['extractor_name'],
        rule_version=RULE_VERSION,
        verdict=verdict_info['verdict'],
        l1_certified=bool(extracted['l1_certified']),
        preview_digest=verdict_info['preview_digest'],
        coverage_counts=verdict_info['coverage_counts'],
        sections=extracted['sections'],
        notes=extracted['notes'],
        hard_blocks=verdict_info['hard_blocks'],
        warnings=verdict_info['warnings'],
        account_candidates=acct_cands,
        balance_checks=verdict_info['balance_checks'],
        manual_edits=list(manual_edits or []),
        metadata_summary={
            **meta_in,
            'review_snapshot_currency': review_snap_cur if src.selected_mode == 'manual_snapshot' else None,
            'review_excluded_row_indices': review_excl if src.selected_mode == 'manual_snapshot' else [],
            'review_expected_manual_snapshot_ids': expected_snap_ids,
            'opening_balances': extracted.get('opening_balances'),
            'closing_balances': extracted.get('closing_balances'),
            'opening_positions': opening_pos_in,
            'closing_positions': closing_pos_in,
            'statement_period_parsed': stmt_period_in,
            'impact_preview': verdict_info['impact_preview'],
            'auto_commit_eligible': verdict_info['auto_commit_eligible'],
        },
    )
    session.add(pv)
    session.flush()

    for r in rows:
        session.add(ImportSourceRow(
            owner_id=owner,
            source_id=src.id,
            parse_version_id=pv.id,
            row_index=int(r['row_index']),
            section_name=str(r.get('section_name') or 'default')[:80],
            locator=r.get('locator') or {},
            raw_text=str(r.get('raw_text') or ''),
            raw_data=r.get('raw_data') or {},
            role=str(r.get('role') or 'unresolved'),
            role_reason=str(r.get('role_reason') or '')[:240],
            included=bool(r.get('included')),
            external_ref=str(r.get('external_ref') or '')[:200],
            kind=str(r.get('kind') or '')[:32],
            symbol=str(r.get('symbol') or '')[:60],
            trade_currency=str(r.get('trade_currency') or '')[:20],
            settle_currency=str(r.get('settle_currency') or '')[:20],
            report_currency=str(r.get('report_currency') or '')[:20],
            quantity=r.get('quantity'),
            price=r.get('price'),
            gross_amount=r.get('gross_amount'),
            net_amount=r.get('net_amount'),
            fee=r.get('fee'),
            fee_currency=str(r.get('fee_currency') or '')[:40],
            fee_missing=bool(r.get('fee_missing')),
            fee_source=str(r.get('fee_source') or 'missing'),
            raw_occurred_at=str(r.get('raw_occurred_at') or '')[:80],
            has_explicit_tz=bool(r.get('has_explicit_tz')),
            raw_local_dt=str(r.get('raw_local_dt') or '')[:80],
            time_precision=str(r.get('time_precision') or 'unknown'),
            occurred_at_utc=r.get('occurred_at_utc'),
            dst_issue=r.get('dst_issue'),
            field_sources=r.get('field_sources') or {},
            duplicate_status=str(r.get('duplicate_status') or 'none'),
            issues=list(r.get('issues') or []),
            warnings=list(r.get('warnings') or []),
            fx_pair_id=r.get('fx_pair_id'),
            manual_override=r.get('manual_override'),
        ))

    if src.status not in {'committed', 'retracted', 'cancelled'}:
        src.status = 'blocked' if verdict_info['verdict'] == 'blocked' else 'review'
    return pv


def _fmt_dec(val: Any) -> str | None:
    if val is None:
        return None
    s = format(val, 'f')
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return s or '0'


def _row_to_dict(r: ImportSourceRow) -> dict[str, Any]:
    return {
        'id': r.id,
        'row_index': r.row_index,
        'section_name': r.section_name,
        'locator': r.locator or {},
        'raw_text': r.raw_text,
        'raw_data': r.raw_data or {},
        'role': r.role,
        'role_reason': r.role_reason,
        'included': bool(r.included),
        'external_ref': r.external_ref,
        'kind': r.kind,
        'symbol': r.symbol,
        'trade_currency': r.trade_currency,
        'settle_currency': r.settle_currency,
        'report_currency': r.report_currency,
        'quantity': _fmt_dec(r.quantity),
        'price': _fmt_dec(r.price),
        'gross_amount': _fmt_dec(r.gross_amount),
        'net_amount': _fmt_dec(r.net_amount),
        'fee': _fmt_dec(r.fee),
        'fee_currency': r.fee_currency,
        'fee_missing': bool(r.fee_missing),
        'fee_source': r.fee_source,
        'raw_occurred_at': r.raw_occurred_at,
        'has_explicit_tz': bool(r.has_explicit_tz),
        'raw_local_dt': r.raw_local_dt,
        'time_precision': r.time_precision,
        'occurred_at_utc': r.occurred_at_utc.astimezone(timezone.utc).isoformat() if r.occurred_at_utc else None,
        'dst_issue': r.dst_issue,
        'field_sources': r.field_sources or {},
        'duplicate_status': r.duplicate_status,
        'issues': list(r.issues or []),
        'warnings': list(r.warnings or []),
        'fx_pair_id': r.fx_pair_id,
        'manual_override': r.manual_override,
    }


def _source_summary_dict(src: ImportSource, pv: ImportParseVersion | None) -> dict[str, Any]:
    meta = (pv.metadata_summary if pv else {}) or {}
    return {
        'id': src.id,
        'filename': src.filename,
        'suffix': src.suffix,
        'sha256': src.sha256,
        'byte_size': src.byte_size,
        'storage_available': bool(src.storage_available),
        'platform_hint_display': src.platform_hint_display,
        'platform_id': src.platform_id,
        'platform_display': src.platform_display,
        'currency_hint': src.currency_hint,
        'status': src.status,
        'latest_version_no': src.latest_version_no,
        'active_commit_group_id': src.active_commit_group_id,
        'selected_account_id': src.selected_account_id,
        'new_account_spec': src.new_account_spec,
        'selected_mode': src.selected_mode,
        'timezone_mode': src.timezone_mode,
        'timezone_spec': src.timezone_spec,
        'timezone_confirmed': bool(src.timezone_confirmed),
        'created_at': src.created_at.isoformat() if src.created_at else '',
        'updated_at': src.updated_at.isoformat() if src.updated_at else '',
        'extractor_layer': pv.extractor_layer if pv else None,
        'extractor_name': pv.extractor_name if pv else None,
        'l1_certified': bool(pv.l1_certified) if pv else False,
        'verdict': pv.verdict if pv else 'review',
        'preview_digest': pv.preview_digest if pv else '',
        'coverage_counts': (pv.coverage_counts if pv else {}) or {},
        'hard_blocks_count': len((pv.hard_blocks if pv else []) or []),
        'warnings_count': len((pv.warnings if pv else []) or []),
        'auto_commit_eligible': bool(meta.get('auto_commit_eligible')),
        'impact_preview': meta.get('impact_preview') or {},
    }


def create_source_draft(
    session,
    *,
    filename: str,
    blob: bytes,
    platform_hint: str | None = None,
    currency_hint: str | None = None,
    mime_hint: str = '',
    private_dir: Path | None = None,
) -> dict[str, Any]:
    """Run L0 -> L1/L2 -> L4 and save an account-independent `ImportSource` draft (ZERO Account writes!)."""
    owner = request_owner.get() or 'legacy'
    insp = validate_and_inspect_upload(filename, blob)

    # Same SHA-256 non-retracted draft/source -> return existing source cleanly (idempotent!)
    existing = session.scalar(
        select(ImportSource)
        .where(
            ImportSource.owner_id == owner,
            ImportSource.sha256 == insp['sha256'],
            ImportSource.status.notin_(['retracted', 'cancelled']),
        )
        .order_by(ImportSource.created_at.desc())
    )
    # If the same file was previously committed as `record_only`, preserve that original record intact
    # and allow deriving a fresh draft so the user can promote/upgrade it to strict `ledger`!
    if existing and not (existing.status == 'committed' and existing.selected_mode == 'record_only'):
        detail = get_source_detail(session, existing.id)
        return {**detail, 'reused_existing': True}

    plat = resolve_platform_hint(platform_hint)
    cur_clean = str(currency_hint or '').strip().upper() or None
    if cur_clean and not re.fullmatch(r'[A-Z]{2,10}', cur_clean):
        raise L0Error(f'计价币格式无效：{currency_hint}', code='l0_bad_currency')

    base_dir = (private_dir or PRIVATE) / 'ingestion'
    base_dir.mkdir(parents=True, exist_ok=True)
    storage_key = f'{uid()}{insp["suffix"]}'
    dest = resolve_safe_storage_path(base_dir, storage_key)
    if dest is None:
        raise L0Error('私有存储路径不合法。', code='l0_bad_path')
    dest.write_bytes(blob)

    src = ImportSource(
        owner_id=owner,
        filename=insp['filename'],
        suffix=insp['suffix'],
        mime_hint=str(mime_hint or '')[:120],
        sha256=insp['sha256'],
        byte_size=insp['byte_size'],
        storage_key=storage_key,
        storage_available=True,
        platform_hint_display=plat['hint_display'],
        platform_id=plat['platform_id'],
        platform_display=plat['display_name'],
        currency_hint=cur_clean,
        status='draft',
        selected_mode='record_only',
        timezone_mode='auto',
        timezone_confirmed=False,
    )
    session.add(src)
    session.flush()

    try:
        extracted = _extract_source_rows(dest, insp['suffix'], cur_clean, plat['display_name'] or None, None)
    except Exception as exc:
        src.status = 'failed'
        pv = ImportParseVersion(
            owner_id=owner,
            source_id=src.id,
            version_no=1,
            extractor_layer='L0',
            extractor_name='extraction_failed',
            rule_version=RULE_VERSION,
            verdict='blocked',
            l1_certified=False,
            coverage_counts={'trade': 0, 'verification': 0, 'excluded': 0, 'unresolved': 0},
            notes=[f'解析失败：{exc}'],
            hard_blocks=[{'code': 'extract_error', 'message': str(exc)}],
        )
        src.latest_version_no = 1
        session.add(pv)
        session.flush()
        return {**get_source_detail(session, src.id), 'reused_existing': False}

    _persist_parse_version(session, src, extracted, owner=owner)
    return {**get_source_detail(session, src.id), 'reused_existing': False}


def list_sources(session) -> list[dict[str, Any]]:
    owner = request_owner.get() or 'legacy'
    sources = list(
        session.scalars(
            select(ImportSource)
            .where(ImportSource.owner_id == owner)
            .order_by(ImportSource.created_at.desc())
        )
    )
    out: list[dict[str, Any]] = []
    for src in sources:
        pv = session.scalar(
            select(ImportParseVersion)
            .where(ImportParseVersion.source_id == src.id, ImportParseVersion.version_no == src.latest_version_no)
        )
        out.append(_source_summary_dict(src, pv))
    return out


def get_source_detail(session, source_id: str) -> dict[str, Any]:
    owner = request_owner.get() or 'legacy'
    src = session.scalar(select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner))
    if src is None:
        raise KeyError('未找到该导入草稿。')
    pv = session.scalar(
        select(ImportParseVersion)
        .where(ImportParseVersion.source_id == src.id, ImportParseVersion.version_no == src.latest_version_no)
    )
    rows: list[ImportSourceRow] = []
    if pv is not None:
        rows = list(
            session.scalars(
                select(ImportSourceRow)
                .where(ImportSourceRow.parse_version_id == pv.id)
                .order_by(ImportSourceRow.row_index)
            )
        )
    all_accounts = [
        {
            'id': a.id,
            'name': a.name,
            'platform': a.platform,
            'currency': a.currency,
            'match_reason': next(
                (c['match_reason'] for c in ((pv.account_candidates if pv else []) or []) if c.get('id') == a.id),
                '其他已有账户（请核对平台与币种）',
            ),
        }
        for a in session.scalars(select(Account).where(Account.owner_id == owner).order_by(Account.name, Account.id))
    ]
    base = _source_summary_dict(src, pv)
    attachments: list[dict[str, Any]] = []
    if src.source_kind in {'package', 'derived_snapshot'}:
        from .packages import list_source_attachments

        attachments = list_source_attachments(session, src.id)
    meta_sum = (pv.metadata_summary if pv else {}) or {}
    return {
        **base,
        'source_kind': src.source_kind,
        'package_manifest_version': int(src.package_manifest_version or 0),
        'package_fingerprint': src.package_fingerprint,
        'extract_generation': int(src.extract_generation or 0),
        'parent_source_id': src.parent_source_id,
        'parent_commit_group_id': src.parent_commit_group_id,
        'attachments': attachments,
        'overlap_candidates': list(meta_sum.get('overlap_candidates') or []),
        'rule_version': pv.rule_version if pv else RULE_VERSION,
        'sections': (pv.sections if pv else []) or [],
        'notes': (pv.notes if pv else []) or [],
        'hard_blocks': (pv.hard_blocks if pv else []) or [],
        'warnings': (pv.warnings if pv else []) or [],
        'account_candidates': (pv.account_candidates if pv else []) or [],
        'all_accounts': all_accounts,
        'balance_checks': (pv.balance_checks if pv else {}) or {},
        'manual_edits': (pv.manual_edits if pv else []) or [],
        'metadata_summary': meta_sum,
        'rows': [_row_to_dict(r) for r in rows],
    }


def _verify_original_integrity(path: Path, expected_sha256: str, expected_bytes: int = 0) -> None:
    import hashlib
    from .committer import CommitConflictError
    blob = path.read_bytes()
    if expected_bytes > 0 and len(blob) != expected_bytes:
        raise CommitConflictError('原文件大小与入库记录不一致，已拒绝基于被篡改的原件重算。')
    actual = hashlib.sha256(blob).hexdigest()
    if expected_sha256 and actual != expected_sha256:
        raise CommitConflictError('原文件校验摘要与入库记录不一致，已拒绝基于被篡改的原件重算。')


def reparse_source_draft(session, source_id: str, *, private_dir: Path | None = None, reset_mapping: bool = False) -> dict[str, Any]:
    owner = request_owner.get() or 'legacy'
    src = session.scalar(select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner).with_for_update())
    if src is None:
        raise KeyError('未找到该导入草稿。')
    if src.source_kind in {'package', 'derived_snapshot'}:
        raise ValueError('图片/扫描导入包及派生快照草稿不支持普通文件重解析，请使用包识别入口。')
    if src.status == 'extracting':
        from .committer import CommitConflictError

        raise CommitConflictError('当前包正在识别中，禁止重解析。')
    if src.status in {'committed', 'cancelled', 'retracted'}:
        raise ValueError('已提交、已撤销或已取消的来源不能直接重解析。')
    base_dir = (private_dir or PRIVATE) / 'ingestion'
    path = resolve_safe_storage_path(base_dir, src.storage_key)
    if path is None or not path.is_file():
        path = resolve_safe_storage_path((private_dir or PRIVATE) / 'uploads', src.storage_key)
    if path is None or not path.is_file():
        src.storage_available = False
        raise ValueError('原文件已不可用，无法重新解析。')
    _verify_original_integrity(path, src.sha256, src.byte_size)
    prev_pv = session.scalar(
        select(ImportParseVersion)
        .where(ImportParseVersion.source_id == src.id, ImportParseVersion.version_no == src.latest_version_no)
    )
    saved_map = None if reset_mapping else ((prev_pv.metadata_summary or {}).get('saved_section_mappings') if prev_pv else None)
    tz_spec = src.timezone_spec if src.timezone_mode == 'manual_override' else None
    extracted = _extract_source_rows(path, src.suffix, src.currency_hint, src.platform_display or None, tz_spec, section_mappings=saved_map or None)
    _persist_parse_version(session, src, extracted, owner=owner, manual_edits=[{'type': 'reparse', 'reset_mapping': reset_mapping}] if saved_map else None)
    return get_source_detail(session, src.id)


def apply_source_mapping(
    session,
    source_id: str,
    *,
    section_mappings: list[dict[str, Any]],
    edit_reason: str = '',
    private_dir: Path | None = None,
) -> dict[str, Any]:
    """Re-extract strictly from the immutable ORIGINAL file using validated manual column mappings.

    Creates a NEW immutable `ImportParseVersion`, immediately invalidating any prior `preview_digest`.
    """
    from ..db import Audit
    owner = request_owner.get() or 'legacy'
    src = session.scalar(select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner).with_for_update())
    if src is None:
        raise KeyError('未找到该导入草稿。')
    if src.source_kind in {'package', 'derived_snapshot'}:
        raise ValueError('图片/扫描导入包及派生快照草稿不支持通用表格列映射。')
    if src.status == 'extracting':
        from .committer import CommitConflictError

        raise CommitConflictError('当前包正在识别中，禁止重解析。')
    if src.status in {'committed', 'cancelled', 'retracted'}:
        raise ValueError('已提交、已撤销或已取消的来源不可修改列映射。')
    if src.suffix not in {'.csv', '.tsv', '.txt', '.xlsx'}:
        raise ValueError('手工列映射仅适用于 CSV / TSV / TXT / XLSX 表格文件。')
    if not section_mappings:
        raise ValueError('请至少提供一个分段/工作表的列映射配置。')

    base_dir = (private_dir or PRIVATE) / 'ingestion'
    path = resolve_safe_storage_path(base_dir, src.storage_key)
    if path is None or not path.is_file():
        path = resolve_safe_storage_path((private_dir or PRIVATE) / 'uploads', src.storage_key)
    if path is None or not path.is_file():
        src.storage_available = False
        raise ValueError('原文件已不可用，无法应用列映射并重算。')
    _verify_original_integrity(path, src.sha256, src.byte_size)
    if is_ibkr_activity_csv(path, src.suffix):
        raise ValueError('IBKR 活动账单不允许通过通用列映射绕过专属核验规则。')

    tz_spec = src.timezone_spec if src.timezone_mode == 'manual_override' else None
    extracted = _extract_source_rows(
        path,
        src.suffix,
        src.currency_hint,
        src.platform_display or None,
        tz_spec,
        section_mappings=section_mappings,
    )
    edit_rec = [{
        'type': 'manual_column_mapping',
        'section_count': len(section_mappings),
        'section_mappings': section_mappings,
        'reason': str(edit_reason or '手工列映射重算')[:200],
    }]
    pv = _persist_parse_version(session, src, extracted, owner=owner, manual_edits=edit_rec)
    session.add(Audit(
        owner_id=owner,
        action='ingestion_mapping',
        target=src.id,
        details={'version_no': pv.version_no, 'sections': len(section_mappings), 'reason': str(edit_reason or '')[:120]},
    ))
    return get_source_detail(session, src.id)


def update_source_review(
    session,
    source_id: str,
    *,
    platform_display: str | None = None,
    selected_account_id: str | None = None,
    clear_account: bool = False,
    new_account_spec: dict[str, Any] | None = None,
    selected_mode: str | None = None,
    timezone_mode: str | None = None,
    timezone_spec: str | None = None,
    timezone_confirmed: bool | None = None,
    confirm_date_only_cashflows: bool = False,
    exclude_non_trade_cashflows: bool = False,
    seed_opening_cash: bool = False,
    snapshot_currency: str | None = None,
    excluded_row_indices: list[int] | None = None,
    row_edits: list[dict[str, Any]] | None = None,
    edit_reason: str = '',
) -> dict[str, Any]:
    """Save review choices & field edits (preserving immutable raw evidence!) and re-run L4 verification."""
    owner = request_owner.get() or 'legacy'
    src = session.scalar(select(ImportSource).where(ImportSource.id == source_id, ImportSource.owner_id == owner).with_for_update())
    if src is None:
        raise KeyError('未找到该导入草稿。')
    if src.status == 'extracting':
        from .committer import CommitConflictError

        raise CommitConflictError('当前包正在识别中，禁止修改或保存核对状态。')
    if src.status in {'committed', 'cancelled'}:
        raise ValueError('已提交或已取消的来源不可修改。')

    if platform_display is not None:
        pinfo = resolve_platform_hint(platform_display)
        src.platform_id = pinfo['platform_id']
        src.platform_display = pinfo['display_name']

    previous_target = (src.selected_account_id, src.new_account_spec)
    if clear_account:
        src.selected_account_id = None
        src.new_account_spec = None
    elif selected_account_id is not None:
        acct = session.scalar(select(Account).where(Account.id == selected_account_id, Account.owner_id == owner))
        if acct is None:
            raise ValueError('所选账户不存在或不属于当前用户。')
        src.selected_account_id = acct.id
        src.new_account_spec = None
    elif new_account_spec is not None:
        cur = str(new_account_spec.get('currency') or '').strip().upper()
        if not re.fullmatch(r'[A-Z]{2,10}', cur):
            raise ValueError('新建账户币种格式无效。')
        src.selected_account_id = None
        src.new_account_spec = {
            'name': str(new_account_spec.get('name') or f'{src.platform_display or "自定义"} · {cur}').strip()[:100],
            'platform': str(new_account_spec.get('platform') or src.platform_display or 'Custom').strip()[:120],
            'currency': cur,
            'confirm_create': bool(new_account_spec.get('confirm_create')),
        }

    if selected_mode is not None:
        m_low = selected_mode.strip().lower()
        if m_low not in {'record_only', 'position_action', 'ledger', 'manual_snapshot'}:
            raise ValueError('写入模式仅支持 record_only、position_action、ledger 或 manual_snapshot。')
        src.selected_mode = m_low

    if timezone_mode is not None:
        tm = timezone_mode.strip().lower()
        if tm not in {'auto', 'manual_override'}:
            raise ValueError('时区模式仅支持 auto 或 manual_override。')
        src.timezone_mode = tm
    if timezone_spec is not None:
        canon_tz, _kind = normalize_tz_spec(timezone_spec)
        src.timezone_spec = canon_tz
    if timezone_confirmed is not None:
        src.timezone_confirmed = bool(timezone_confirmed)

    prev_pv = session.scalar(
        select(ImportParseVersion)
        .where(ImportParseVersion.source_id == src.id, ImportParseVersion.version_no == src.latest_version_no)
    )
    if prev_pv is None:
        raise ValueError('缺少解析版本，请先重新解析。')

    if src.source_kind == 'package':
        from .committer import CommitConflictError
        from .models import ImportExtractionJob

        prev_meta_chk = prev_pv.metadata_summary if isinstance(prev_pv.metadata_summary, dict) else {}
        if (
            src.status == 'failed'
            or prev_meta_chk.get('extract_generation') is None
            or int(prev_meta_chk['extract_generation']) != int(src.extract_generation or 0)
            or prev_meta_chk.get('manifest_version') is None
            or int(prev_meta_chk['manifest_version']) != int(src.package_manifest_version or 0)
            or (src.package_fingerprint and prev_meta_chk.get('manifest_fingerprint') != src.package_fingerprint)
        ):
            raise CommitConflictError('导入包识别代次或附件清单已失效（可能已改包或重识别失败/取消），禁止沿用旧解析版本保存核对，请重新识别。')
        latest_job = session.scalar(
            select(ImportExtractionJob)
            .where(
                ImportExtractionJob.owner_id == owner,
                ImportExtractionJob.source_id == src.id,
                ImportExtractionJob.generation == int(src.extract_generation or 0),
            )
            .limit(1)
        )
        if latest_job is not None and latest_job.status in {'failed', 'cancelled'}:
            raise CommitConflictError('最近一次识别已失败或取消，旧解析版本已失效，禁止通过保存核对生成新版本，请重新完成识别。')
    prev_rows = list(
        session.scalars(
            select(ImportSourceRow)
            .where(ImportSourceRow.parse_version_id == prev_pv.id)
            .order_by(ImportSourceRow.row_index)
        )
    )

    edits_log = list(prev_pv.manual_edits or [])
    edit_by_idx = {int(e['row_index']): e for e in edits_log if isinstance(e, dict) and 'row_index' in e}
    incoming_by_idx = {int(e['row_index']): e for e in (row_edits or []) if isinstance(e, dict) and 'row_index' in e}

    cloned_rows: list[dict[str, Any]] = []
    tz_eff = src.timezone_spec if src.timezone_mode == 'manual_override' else None
    if confirm_date_only_cashflows and (not src.timezone_confirmed or not tz_eff):
        raise ValueError('确认纯日期现金流按结算日归属前，请先选择 IANA 时区并勾选确认原时区。')
    confirmed_date_cf_indices: list[int] = []
    excluded_non_trade_indices: list[int] = []
    for row in prev_rows:
        d: dict[str, Any] = {
            'row_index': row.row_index,
            'section_name': row.section_name,
            'locator': dict(row.locator or {}),
            'raw_text': row.raw_text,
            'raw_data': dict(row.raw_data or {}),
            'role': row.role,
            'role_reason': row.role_reason,
            'included': bool(row.included),
            'external_ref': row.external_ref,
            'kind': row.kind,
            'symbol': row.symbol,
            'trade_currency': row.trade_currency,
            'settle_currency': row.settle_currency,
            'report_currency': row.report_currency,
            'quantity': row.quantity,
            'price': row.price,
            'gross_amount': row.gross_amount,
            'net_amount': row.net_amount,
            'fee': row.fee,
            'fee_currency': row.fee_currency,
            'fee_missing': bool(row.fee_missing),
            'fee_source': row.fee_source,
            'raw_occurred_at': row.raw_occurred_at,
            'has_explicit_tz': bool(row.has_explicit_tz),
            'raw_local_dt': row.raw_local_dt,
            'time_precision': row.time_precision,
            'occurred_at_utc': row.occurred_at_utc,
            'dst_issue': row.dst_issue,
            'field_sources': dict(row.field_sources or {}),
            'duplicate_status': row.duplicate_status,
            'issues': [],
            'warnings': [],
            'fx_pair_id': row.fx_pair_id,
            'manual_override': dict(row.manual_override) if isinstance(row.manual_override, dict) else None,
        }

        # Re-apply timezone ONLY to naive datetime rows (explicit Z / ±HH:MM NEVER rewritten!)
        if not d['has_explicit_tz'] and d['time_precision'] == 'datetime' and d['raw_local_dt'] and tz_eff:
            ts_re = parse_canonical_timestamp(d['raw_local_dt'], tz_spec=tz_eff)
            d['occurred_at_utc'] = ts_re['occurred_at_utc']
            d['dst_issue'] = ts_re['dst_issue']

        # Optional explicit user action: exclude non-BUY/SELL cashflows (e.g. DEPOSIT/DIVIDEND/FEE in record_only)
        if exclude_non_trade_cashflows and d['role'] == 'trade' and d['included'] and d['kind'] not in {'BUY', 'SELL'}:
            d['included'] = False
            d['manual_override'] = {
                **(d['manual_override'] or {}),
                'before': {**((d['manual_override'] or {}).get('before') or {}), 'included': True},
                'after': {**((d['manual_override'] or {}).get('after') or {}), 'included': False},
                'reason': str(edit_reason or '仅记录买卖成交模式，一键跳过非成交现金流')[:200],
            }
            excluded_non_trade_indices.append(row.row_index)

        # Optional explicit user confirmation: assign confirmed-timezone 00:00 settlement date to date-only cashflows
        # (Strictly restricted to DEPOSIT/WITHDRAWAL/DIVIDEND/FEE; BUY/SELL NEVER eligible!)
        is_date_cf = (
            d['role'] == 'trade'
            and d['included']
            and d['kind'] in {'DEPOSIT', 'WITHDRAWAL', 'DIVIDEND', 'FEE'}
            and d['time_precision'] == 'date'
            and bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}', str(d['raw_occurred_at'] or '').strip()))
        )
        if is_date_cf and (confirm_date_only_cashflows or bool(d['field_sources'].get('date_only_cashflow_confirmed'))):
            if tz_eff and src.timezone_confirmed:
                raw_d_str = str(d['raw_occurred_at']).strip()
                ts_cf = parse_canonical_timestamp(f'{raw_d_str} 00:00:00', tz_spec=tz_eff)
                d['occurred_at_utc'] = ts_cf['occurred_at_utc']
                d['dst_issue'] = ts_cf['dst_issue']
                d['field_sources']['occurred_at'] = 'settlement_date_confirmed'
                d['field_sources']['date_only_cashflow_confirmed'] = True
                if confirm_date_only_cashflows:
                    confirmed_date_cf_indices.append(row.row_index)
            else:
                d['occurred_at_utc'] = None
                d['field_sources'].pop('date_only_cashflow_confirmed', None)

        patch = incoming_by_idx.get(row.row_index)
        if patch:
            before_vals: dict[str, Any] = {}
            after_vals: dict[str, Any] = {}
            for fld in ('role', 'included', 'kind', 'symbol', 'trade_currency', 'quantity', 'price', 'gross_amount', 'net_amount', 'fee', 'fee_currency', 'external_ref', 'occurred_at'):
                if fld not in patch:
                    continue
                if fld == 'role':
                    nv = str(patch[fld]).strip().lower()
                    if nv in {'trade', 'verification', 'excluded', 'unresolved'}:
                        before_vals['role'] = d['role']
                        d['role'] = nv
                        after_vals['role'] = nv
                elif fld == 'included':
                    before_vals['included'] = d['included']
                    d['included'] = bool(patch[fld])
                    after_vals['included'] = d['included']
                elif fld == 'kind':
                    before_vals['kind'] = d['kind']
                    d['kind'] = _norm_kind(patch[fld])
                    after_vals['kind'] = d['kind']
                elif fld == 'symbol':
                    before_vals['symbol'] = d['symbol']
                    d['symbol'] = preserve_raw_symbol(patch[fld])
                    after_vals['symbol'] = d['symbol']
                elif fld == 'trade_currency':
                    before_vals['trade_currency'] = d['trade_currency']
                    d['trade_currency'] = str(patch[fld] or '').strip().upper()
                    after_vals['trade_currency'] = d['trade_currency']
                elif fld in {'quantity', 'price', 'gross_amount', 'net_amount'}:
                    before_vals[fld] = str(d[fld]) if d[fld] is not None else None
                    d[fld] = parse_decimal_opt(patch[fld])
                    after_vals[fld] = str(d[fld]) if d[fld] is not None else None
                    if fld == 'gross_amount' and str(d.get('kind') or '').upper() == 'HOLDING_SNAPSHOT':
                        d['net_amount'] = d['gross_amount']
                        d['raw_data']['snapshot_value'] = str(d['gross_amount']) if d['gross_amount'] is not None else None
                elif fld == 'fee':
                    before_vals['fee'] = str(d['fee']) if d['fee'] is not None else None
                    fi = parse_canonical_fee(patch[fld], source_if_present='manual')
                    d['fee'] = fi['fee']
                    d['fee_missing'] = fi['fee_missing']
                    d['fee_source'] = fi['fee_source']
                    d['field_sources']['fee'] = fi['fee_source']
                    after_vals['fee'] = str(d['fee']) if d['fee'] is not None else None
                elif fld == 'fee_currency':
                    before_vals['fee_currency'] = d['fee_currency']
                    d['fee_currency'] = str(patch[fld] or '').strip().upper()
                    after_vals['fee_currency'] = d['fee_currency']
                elif fld == 'external_ref':
                    before_vals['external_ref'] = d['external_ref']
                    d['external_ref'] = str(patch[fld] or '').strip()
                    after_vals['external_ref'] = d['external_ref']
                elif fld == 'occurred_at':
                    # Explicit original timestamp remains immutable in `raw_occurred_at`!
                    before_vals['occurred_at_utc'] = d['occurred_at_utc'].isoformat() if d['occurred_at_utc'] else None
                    ts_m = parse_canonical_timestamp(patch[fld], tz_spec=tz_eff)
                    d['occurred_at_utc'] = ts_m['occurred_at_utc']
                    d['time_precision'] = ts_m['time_precision']
                    d['dst_issue'] = ts_m['dst_issue']
                    d['field_sources']['occurred_at'] = 'manual'
                    d['field_sources']['manual_explicit_tz'] = bool(ts_m['has_explicit_tz'])
                    if str(d.get('kind') or '').upper() == 'HOLDING_SNAPSHOT':
                        d['raw_data']['snapshot_as_of'] = str(patch[fld] or '').strip()
                        if ts_m['has_explicit_tz']:
                            d['has_explicit_tz'] = True
                    after_vals['occurred_at_utc'] = d['occurred_at_utc'].isoformat() if d['occurred_at_utc'] else None
            if 'source_choice' in patch and patch['source_choice'] is not None:
                sc_val = str(patch['source_choice']).strip().lower()
                if sc_val not in {'', 'manual', 'ledger'}:
                    raise ValueError('来源选择 source_choice 仅支持 manual、ledger 或留空。')
                before_vals['source_choice'] = d['raw_data'].get('source_choice')
                if sc_val:
                    d['raw_data']['source_choice'] = sc_val
                else:
                    d['raw_data'].pop('source_choice', None)
                d['field_sources']['source_choice'] = 'manual'
                after_vals['source_choice'] = sc_val or None
            for meta_fld in ('related_symbol', 'intent_tag'):
                if meta_fld in patch and patch[meta_fld] is not None:
                    before_vals[meta_fld] = d['raw_data'].get(meta_fld)
                    clean_mv = (
                        preserve_raw_symbol(patch[meta_fld])[:40]
                        if meta_fld == 'related_symbol'
                        else re.sub(r'[\x00-\x1f]+', '', str(patch[meta_fld]).strip())[:32]
                    )
                    d['raw_data'].setdefault('_original_' + meta_fld, before_vals[meta_fld])
                    d['field_sources'][meta_fld] = 'manual'
                    d['raw_data'][meta_fld] = clean_mv
                    after_vals[meta_fld] = clean_mv
            if before_vals:
                rec_edit = {
                    'row_index': row.row_index,
                    'before': before_vals,
                    'after': after_vals,
                    'reason': str(patch.get('reason') or edit_reason or '人工核对修订')[:200],
                }
                d['manual_override'] = rec_edit
                edit_by_idx[row.row_index] = rec_edit
        cloned_rows.append(d)

    new_edits = list(edit_by_idx.values())
    if excluded_non_trade_indices:
        new_edits.append({
            'type': 'exclude_non_trade_cashflows',
            'row_indices': excluded_non_trade_indices,
            'reason': str(edit_reason or '仅记录买卖成交模式，一键跳过非成交现金流')[:200],
        })
    if confirmed_date_cf_indices:
        new_edits.append({
            'type': 'confirm_date_only_cashflows',
            'tz_spec': tz_eff,
            'row_indices': confirmed_date_cf_indices,
            'reason': str(edit_reason or '用户显式确认纯日期现金流按结算日 00:00 归属入账')[:200],
        })
    prev_meta = dict(prev_pv.metadata_summary or {})
    if snapshot_currency is not None:
        prev_meta['review_snapshot_currency'] = str(snapshot_currency).strip().upper() or None
    if excluded_row_indices is not None:
        prev_meta['review_excluded_row_indices'] = sorted({int(i) for i in excluded_row_indices})
    elif src.selected_mode == 'manual_snapshot':
        # Keep review_excluded_row_indices in sync if not explicitly passed
        prev_meta.setdefault('review_excluded_row_indices', [])
    # Confirmation belongs to one account only. A different target must opt in again.
    if previous_target != (src.selected_account_id, src.new_account_spec):
        cloned_rows = [r for r in cloned_rows if not r['raw_data'].get('_opening_cash_seeded')]
        for r in cloned_rows:
            if r['field_sources'].pop('opening_cash_seeded', False):
                r.update(role='verification', included=False, kind='OPENING_BALANCE',
                         role_reason='已更换账户，需重新确认期初现金。')
    if seed_opening_cash:
        if src.selected_mode != 'ledger':
            raise ValueError('仅严格账本模式支持建立期初现金。')
        if src.selected_account_id and _opening_conflict(session, owner, src.selected_account_id):
            raise ValueError('账户已有手填持仓、持仓操作或在途定投，不能建立期初现金。')
        from datetime import timedelta as _td
        from decimal import Decimal as _Dec
        target_cur: str | None = None
        if src.selected_account_id:
            sel_acct_chk = session.scalar(select(Account).where(Account.id == src.selected_account_id, Account.owner_id == owner))
            if sel_acct_chk is None:
                raise ValueError('绑定账户不存在或不属于当前用户。')
            target_cur = sel_acct_chk.currency.strip().upper()
            has_evs_chk = session.scalar(
                select(Event.id).where(Event.owner_id == owner, Event.account_id == sel_acct_chk.id, Event.active == 1).limit(1)
            )
            if has_evs_chk is not None:
                raise ValueError('目标账户已有历史账本流水，不能重复注入期初现金（OPENING）基线。')
        elif src.new_account_spec and src.new_account_spec.get('currency'):
            target_cur = str(src.new_account_spec['currency']).strip().upper()
        if not target_cur:
            raise ValueError('建立期初现金基线前，请先选择目标空账户或确认新建账户币种。')

        op_map_raw = prev_meta.get('opening_balances') or {}
        op_amt = parse_decimal_opt(op_map_raw.get(target_cur))
        if op_amt is None:
            raise ValueError(f'账单缺少币种 {target_cur} 的期初现金证据，无法自动建立期初现金基线。')
        if op_amt < 0:
            raise ValueError(f'账单币种 {target_cur} 期初现金为负数（{op_amt}），暂不支持按现货期初现金自动建基线。')
        already_seeded = any(
            r['role'] == 'trade'
            and r['included']
            and r['kind'] == 'OPENING'
            and str(r.get('symbol') or '').upper() == target_cur
            for r in cloned_rows
        )
        if op_amt > 0 and not already_seeded:
            trade_utcs = [
                r['occurred_at_utc'].astimezone(timezone.utc)
                for r in cloned_rows
                if r['role'] == 'trade' and r['included'] and r.get('occurred_at_utc') is not None
            ]
            if not trade_utcs:
                raise ValueError('建立期初现金基线前，请先确认账单时区及纯日期流水的结算归属时刻，以确保期初基线排在首笔流水之前。')
            opening_utc = min(trade_utcs) - _td(seconds=1)
            op_ref = f'opening_cash_{src.id[:12]}_{target_cur}'
            target_op_row = next(
                (
                    r for r in cloned_rows
                    if r['role'] == 'verification'
                    and str(r.get('kind') or '').upper() in {'OPENING_BALANCE', 'OPENING'}
                    and str((r.get('raw_data') or {}).get('currency') or r.get('trade_currency') or '').strip().upper() == target_cur
                ),
                None,
            )
            if target_op_row is not None:
                prev_role = target_op_row['role']
                target_op_row.update({
                    'role': 'trade',
                    'role_reason': f'已确认将账单期初现金（{target_cur} {op_amt}）作为空账户期初基线（OPENING）入账。',
                    'included': True,
                    'external_ref': target_op_row.get('external_ref') or op_ref,
                    'kind': 'OPENING',
                    'symbol': target_cur,
                    'trade_currency': target_cur,
                    'settle_currency': target_cur,
                    'quantity': op_amt,
                    'price': _Dec(1),
                    'gross_amount': op_amt,
                    'net_amount': op_amt,
                    'fee': _Dec(0),
                    'fee_currency': target_cur,
                    'fee_missing': False,
                    'fee_source': 'raw',
                    'raw_occurred_at': target_op_row.get('raw_occurred_at') or opening_utc.isoformat(),
                    'has_explicit_tz': True,
                    'time_precision': 'datetime',
                    'occurred_at_utc': opening_utc,
                    'dst_issue': None,
                    'field_sources': {
                        **dict(target_op_row.get('field_sources') or {}),
                        'occurred_at': 'opening_baseline_confirmed',
                        'fee': 'raw',
                        'opening_cash_seeded': True,
                    },
                    'manual_override': {
                        'row_index': target_op_row['row_index'],
                        'before': {'role': prev_role, 'included': False},
                        'after': {'role': 'trade', 'included': True, 'kind': 'OPENING', 'quantity': str(op_amt)},
                        'reason': str(edit_reason or '用户确认按账单期初余额建立空账户期初现金基线')[:200],
                    },
                })
                seeded_idx = target_op_row['row_index']
            else:
                seeded_idx = max((int(r['row_index']) for r in cloned_rows), default=0) + 1
                cloned_rows.append({
                    'row_index': seeded_idx,
                    'section_name': 'Cash Report',
                    'locator': {'section': 'Cash Report', 'discriminator': 'opening_cash_seed'},
                    'raw_text': f'OPENING,{target_cur},{op_amt}',
                    'raw_data': {'currency': target_cur, 'amount': str(op_amt), '_opening_cash_seeded': True},
                    'role': 'trade',
                    'role_reason': f'已确认将账单期初现金（{target_cur} {op_amt}）作为空账户期初基线（OPENING）入账。',
                    'included': True,
                    'external_ref': op_ref,
                    'kind': 'OPENING',
                    'symbol': target_cur,
                    'trade_currency': target_cur,
                    'settle_currency': target_cur,
                    'report_currency': target_cur,
                    'quantity': op_amt,
                    'price': _Dec(1),
                    'gross_amount': op_amt,
                    'net_amount': op_amt,
                    'fee': _Dec(0),
                    'fee_currency': target_cur,
                    'fee_missing': False,
                    'fee_source': 'raw',
                    'raw_occurred_at': opening_utc.isoformat(),
                    'has_explicit_tz': True,
                    'raw_local_dt': '',
                    'time_precision': 'datetime',
                    'occurred_at_utc': opening_utc,
                    'dst_issue': None,
                    'field_sources': {'occurred_at': 'opening_baseline_confirmed', 'fee': 'raw', 'opening_cash_seeded': True},
                    'duplicate_status': 'none',
                    'issues': [],
                    'warnings': [],
                    'fx_pair_id': None,
                    'manual_override': {
                        'row_index': seeded_idx,
                        'before': None,
                        'after': {'role': 'trade', 'included': True, 'kind': 'OPENING', 'quantity': str(op_amt)},
                        'reason': str(edit_reason or '用户确认按账单期初余额建立空账户期初现金基线')[:200],
                    },
                })
            new_edits.append({
                'type': 'seed_opening_cash',
                'currency': target_cur,
                'amount': str(op_amt),
                'row_index': seeded_idx,
                'occurred_at_utc': opening_utc.isoformat(),
                'reason': str(edit_reason or '用户确认按账单期初余额建立空账户期初现金基线')[:200],
            })

    extracted = {
        'extractor_layer': prev_pv.extractor_layer,
        'extractor_name': prev_pv.extractor_name,
        'l1_certified': bool(prev_pv.l1_certified),
        'sections': list(prev_pv.sections or []),
        'rows': cloned_rows,
        'notes': list(prev_pv.notes or []),
        'opening_balances': prev_meta.get('opening_balances'),
        'closing_balances': prev_meta.get('closing_balances'),
        'metadata_summary': {k: v for k, v in prev_meta.items() if k not in {'impact_preview', 'auto_commit_eligible', 'opening_balances', 'closing_balances'}},
    }
    _persist_parse_version(session, src, extracted, owner=owner, manual_edits=new_edits)
    return get_source_detail(session, src.id)
