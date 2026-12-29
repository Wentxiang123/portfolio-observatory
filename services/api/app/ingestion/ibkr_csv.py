"""IBKR English & Chinese Activity Statement multi-section CSV extractor (M1b, experimental).

Design & safety invariants:
- Experimental (`l1_certified=False`, `extractor_layer='L2'`): ALWAYS requires human review;
  NEVER eligible for auto-commit until verified against real sanitized user statements.
- Recognizes IBKR multi-section format: `<Section>,Header/表头,...` / `<Section>,Data/数据,...`
  across both English and Chinese section names and column headers (all alias keys normalized).
- Multi-account guard: detects multiple distinct account IDs across `Account Information`
  and `Trades.Account` and emits an immutable `multi_account_statement` hard block.
- Granularity guard: detects mixed `Order` + `Execution` rows in `Trades` and emits an
  immutable `mixed_order_execution` hard block (zero double-counting).
- Preserves distinct fills sharing the same `OrderID` when `TradeID`/`ExecutionID` differ.
- Handles IBKR sign conventions:
  - Positive `Quantity` -> `BUY`; negative `Quantity` -> `SELL` (stored positive `abs(qty)`).
  - `Proceeds` sign checked against direction (BUY <= 0, SELL >= 0) -> hard block on mismatch.
  - Negative `Comm/Fee` (`佣金/税`, `佣金/费用`) = fee paid (`abs(fee)`); blank = `fee_missing=True`
    (NEVER 0); explicit `0` = zero fee; positive `Comm/Fee` = rebate (flagged warning, NOT inverted!).
- Unknown/unsupported asset categories (Options, Futures, Bonds, Warrants, etc.) stay
  `role='unresolved'` and emit a hard block until explicitly resolved/excluded.
- Forex trades become `kind='FX_CONVERT'` and require both legs to pair (single leg blocked).
- Extracts per-currency `Starting Cash` / `Ending Cash` from `Cash Report` (strictly excluding
  `Base Currency Summary` / `本位币汇总` rows!).
- Preserves raw text, exact 1-based CSV row locator, section name, and discriminator on EVERY row.
"""
from __future__ import annotations

import csv
from decimal import Decimal
import io
from pathlib import Path
import re
from typing import Any

from .time_fee import parse_canonical_fee, parse_canonical_timestamp, parse_decimal_opt, preserve_raw_symbol


def _norm_tok(raw: Any) -> str:
    return re.sub(r'[\s\-_/\\.:：&]+', '', str(raw or '').strip().lower())


def _build_norm_map(raw_map: dict[str, str]) -> dict[str, str]:
    return {_norm_tok(k): v for k, v in raw_map.items()}


_IBKR_SECTION_ALIASES: dict[str, str] = _build_norm_map({
    'statement': 'statement',
    '报表信息': 'statement',
    '账单信息': 'statement',
    '对账单': 'statement',
    '活动账单': 'statement',
    'account information': 'account_info',
    '账户信息': 'account_info',
    'trades': 'trades',
    '交易': 'trades',
    'cash report': 'cash_report',
    '现金报告': 'cash_report',
    'deposits & withdrawals': 'deposits_withdrawals',
    'deposits and withdrawals': 'deposits_withdrawals',
    '存款及取款': 'deposits_withdrawals',
    '存款和取款': 'deposits_withdrawals',
    '入金与出金': 'deposits_withdrawals',
    'dividends': 'dividends',
    '股息': 'dividends',
    '分红': 'dividends',
    'withholding tax': 'withholding_tax',
    '代扣税': 'withholding_tax',
    '预扣税': 'withholding_tax',
    'codes': 'codes',
    '代码': 'codes',
    'interest': 'interest',
    '利息': 'interest',
    'interest accruals': 'interest',
    'change in interest accruals': 'interest',
    '应计利息': 'interest',
    '应计利息的变化': 'interest',
    'open positions': 'open_positions',
    '未平仓持仓': 'open_positions',
    '未平仓头寸': 'open_positions',
    '持仓': 'open_positions',
    'net asset value': 'nav',
    '净资产值': 'nav',
    'change in nav': 'nav_change',
    '净资产值变更': 'nav_change',
    '净资产值变动': 'nav_change',
    'mark-to-market performance summary': 'mtm',
    '按市值计算的表现总结': 'mtm',
    '按市值计算的业绩摘要': 'mtm',
    '盯市业绩摘要': 'mtm',
    'realized & unrealized performance summary': 'perf_summary',
    'realized and unrealized performance summary': 'perf_summary',
    '已实现和未实现的表现总结': 'perf_summary',
    '已实现及未实现的表现总结': 'perf_summary',
    '已实现及未实现业绩摘要': 'perf_summary',
    'change in dividend accruals': 'dividend_accruals',
    'open dividend accruals': 'dividend_accruals',
    '应计股息的变化': 'dividend_accruals',
    '应计股息变动': 'dividend_accruals',
    '开放式股息应计': 'dividend_accruals',
    'forex balances': 'fx_balances',
    '外汇余额': 'fx_balances',
    '虚拟外汇持仓': 'fx_balances',
    'transaction fees': 'other_fees',
    'other fees': 'other_fees',
    '其他费用': 'other_fees',
    '交易费用': 'other_fees',
    'corporate actions': 'corporate_actions',
    '公司行动': 'corporate_actions',
    'financial instrument information': 'instrument_info',
    '金融产品信息': 'instrument_info',
    '金融工具信息': 'instrument_info',
    'notes': 'notes',
    'notes/legal notes': 'notes',
    '注释/法律注释': 'notes',
    '注释': 'notes',
    '法律注释': 'notes',
    '说明': 'notes',
})

_TRADE_COL_ALIASES: dict[str, str] = _build_norm_map({
    'DataDiscriminator': 'discriminator',
    '数据鉴别器': 'discriminator',
    '数据区分': 'discriminator',
    '类型标识': 'discriminator',
    'Asset Category': 'asset_category',
    '资产类别': 'asset_category',
    '资产分类': 'asset_category',
    'Account': 'account',
    'Account ID': 'account',
    'Acct': 'account',
    '账户': 'account',
    '账户编号': 'account',
    'Currency': 'currency',
    '币种': 'currency',
    '货币': 'currency',
    'Symbol': 'symbol',
    '代码': 'symbol',
    '标的': 'symbol',
    '股票代码': 'symbol',
    'Date/Time': 'occurred_at',
    'DateTime': 'occurred_at',
    '日期/时间': 'occurred_at',
    '日期时间': 'occurred_at',
    '成交时间': 'occurred_at',
    'Quantity': 'quantity',
    '数量': 'quantity',
    'T. Price': 'price',
    'Trade Price': 'price',
    '成交价': 'price',
    '成交价格': 'price',
    '交易价格': 'price',
    'C. Price': 'close_price',
    '收盘价': 'close_price',
    '收盘价格': 'close_price',
    'Proceeds': 'proceeds',
    '收益': 'proceeds',
    '成交金额': 'proceeds',
    '收入': 'proceeds',
    '金额': 'proceeds',
    'Comm/Fee': 'comm_fee',
    'Comm/Tax': 'comm_fee',
    'Commission': 'comm_fee',
    '佣金/费用': 'comm_fee',
    '佣金/税费': 'comm_fee',
    '佣金/税': 'comm_fee',
    '手续费': 'comm_fee',
    'Comm Currency': 'fee_currency',
    '佣金币种': 'fee_currency',
    'Basis': 'basis',
    '基础': 'basis',
    '成本基础': 'basis',
    'Realized P/L': 'realized_pnl',
    '已实现的损益': 'realized_pnl',
    '已实现损益': 'realized_pnl',
    '已实现盈亏': 'realized_pnl',
    'MTM P/L': 'mtm_pnl',
    '按市值计算的损益': 'mtm_pnl',
    '按市值计算损益': 'mtm_pnl',
    'Code': 'code',
    '交易代码': 'code',
    '标识': 'code',
    'TradeID': 'trade_id',
    'Trade ID': 'trade_id',
    '交易编号': 'trade_id',
    '成交编号': 'trade_id',
    '成交号': 'trade_id',
    'OrderID': 'order_id',
    'Order ID': 'order_id',
    '订单编号': 'order_id',
    '订单号': 'order_id',
    'ExecutionID': 'execution_id',
    'Execution ID': 'execution_id',
    '执行编号': 'execution_id',
})

_CASH_REPORT_COL_ALIASES: dict[str, str] = _build_norm_map({
    'Currency Summary': 'item',
    'Currency Description': 'item',
    '货币总结': 'item',
    '货币摘要': 'item',
    '项目': 'item',
    'Currency': 'currency',
    '币种': 'currency',
    '货币': 'currency',
    'Total': 'total',
    '总数': 'total',
    '总计': 'total',
    '总额': 'total',
    'Securities': 'securities',
    '证券': 'securities',
    'Futures': 'futures',
    '期货': 'futures',
})

_CASH_FLOW_COL_ALIASES: dict[str, str] = _build_norm_map({
    'Currency': 'currency',
    '币种': 'currency',
    '货币': 'currency',
    'Settle Date': 'settle_date',
    '交收日期': 'settle_date',
    '结算日期': 'settle_date',
    '日期': 'settle_date',
    'Date': 'settle_date',
    'Description': 'description',
    '描述': 'description',
    '说明': 'description',
    'Amount': 'amount',
    '金额': 'amount',
    'Code': 'code',
    '代码': 'code',
    'Transaction ID': 'external_ref',
    '交易编号': 'external_ref',
})

_SUPPORTED_EQUITY_CATS = frozenset({'stocks', 'stock', 'etf', 'etfs', '股票', '交易所交易基金'})
_FX_CATS = frozenset({'forex', 'fx', '外汇'})
_ORDER_DISCS = frozenset({'order', '订单'})
_EXEC_DISCS = frozenset({'execution', 'trade', '执行', '成交'})
_SUBTOTAL_DISCS = frozenset({'subtotal', 'total', '小计', '合计', '总计', '汇总', '总数'})
_NOTE_REC_TYPES = frozenset({'notes', 'note', '注释', '说明'})
_EXCLUDED_DISCS = frozenset({'closedlot', 'washsale', '已平仓批次', '冲洗交易'})
_SUMMARY_VERIFICATION_SECTIONS = frozenset({
    'open_positions', 'nav', 'nav_change', 'mtm', 'perf_summary',
    'dividend_accruals', 'fx_balances', 'interest', 'other_fees',
})
_SUMMARY_EXCLUDED_SECTIONS = frozenset({
    'codes', 'notes', 'instrument_info', 'corporate_actions',
})
_SUMMARY_SECTIONS = _SUMMARY_VERIFICATION_SECTIONS | _SUMMARY_EXCLUDED_SECTIONS
_BASE_SUMMARY_TOKENS = (
    'base currency summary',
    'base summary',
    '基础货币总结',
    '基础货币汇总',
    '本位币总结',
    '本位币汇总',
)
_CASH_FLOW_TOTAL_TOKENS = (
    'total',
    'subtotal',
    '总数',
    '总计',
    '合计',
    '小计',
    '汇总',
    '基础货币',
    '本位币',
    'base currency',
)
_CHINESE_MARKERS = frozenset({
    '交易', '报表信息', '账单信息', '账户信息', '现金报告', '存款和取款', '代扣税',
    '未平仓持仓', '注释/法律注释', '资产分类', '货币总结', '股票', '订单', '小计', '合计', '净资产值', '表头', '数据',
})


def _decode_csv_text(path: Path) -> str:
    blob = path.read_bytes()
    for enc in ('utf-8-sig', 'utf-8', 'gb18030'):
        try:
            return blob.decode(enc)
        except UnicodeDecodeError:
            continue
    return blob.decode('utf-8', errors='replace')


def _canon_section(raw_sec: str) -> str:
    return _IBKR_SECTION_ALIASES.get(_norm_tok(raw_sec), 'unknown')


def is_ibkr_activity_csv_text(text: str) -> bool:
    """Detect real multi-section IBKR Activity Statement CSV structure from decoded text."""
    reader = csv.reader(io.StringIO(text[:65536]))
    has_header = False
    has_data = False
    known_secs: set[str] = set()
    trades_header_seen = False
    for row_idx, cols in enumerate(reader):
        if row_idx > 250:
            break
        if len(cols) < 3:
            continue
        sec_raw = cols[0].strip()
        rec_type = cols[1].strip().lower()
        if rec_type in {'header', '标头', '表头', '标题'}:
            has_header = True
            cs = _canon_section(sec_raw)
            if cs != 'unknown':
                known_secs.add(cs)
            if cs == 'trades':
                norm_h = {_norm_tok(c) for c in cols[2:]}
                if any(k in norm_h for k in {'datadiscriminator', '数据鉴别器', '数据区分', 'assetcategory', '资产类别', '资产分类'}):
                    trades_header_seen = True
        elif rec_type in {'data', '数据'}:
            has_data = True
            cs = _canon_section(sec_raw)
            if cs != 'unknown':
                known_secs.add(cs)
    return bool(has_header and has_data and (trades_header_seen or len(known_secs & {'statement', 'account_info', 'trades', 'cash_report', 'nav'}) >= 2))


def is_ibkr_activity_csv(path: Path, suffix: str) -> bool:
    """Detect real multi-section IBKR Activity Statement CSV structure (never trusts filename/hint!)."""
    if suffix not in {'.csv', '.tsv', '.txt'}:
        return False
    try:
        text = _decode_csv_text(path)
    except Exception:
        return False
    return is_ibkr_activity_csv_text(text)


def _row_text(cols: list[str]) -> str:
    return ' | '.join(c.strip() for c in cols if c is not None and c.strip())[:2000]


def _empty_row(
    *,
    row_index: int,
    line_no: int,
    sec_raw: str,
    disc: str,
    cols: list[str],
    role: str,
    role_reason: str,
    kind: str = '',
    raw_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        'row_index': row_index,
        'section_name': sec_raw[:80] or 'default',
        'locator': {'row': line_no, 'section': sec_raw[:80] or 'default', 'discriminator': disc},
        'raw_text': _row_text(cols),
        'raw_data': raw_data if raw_data is not None else {'cols': cols},
        'role': role,
        'role_reason': role_reason[:240],
        'included': False,
        'external_ref': '',
        'kind': kind,
        'symbol': '',
        'trade_currency': '',
        'settle_currency': '',
        'report_currency': '',
        'quantity': None,
        'price': None,
        'gross_amount': None,
        'net_amount': None,
        'fee': None,
        'fee_currency': '',
        'fee_missing': False,
        'fee_source': 'raw',
        'raw_occurred_at': '',
        'has_explicit_tz': False,
        'raw_local_dt': '',
        'time_precision': 'unknown',
        'occurred_at_utc': None,
        'dst_issue': None,
        'field_sources': {},
        'duplicate_status': 'none',
        'issues': [],
        'warnings': [],
        'fx_pair_id': None,
        'manual_override': None,
    }


def _map_cols(headers: list[str], values: list[str], alias_map: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for idx, h in enumerate(headers):
        val = values[idx].strip() if idx < len(values) else ''
        nk = _norm_tok(h)
        canon = alias_map.get(nk)
        if canon and (canon not in out or out[canon] == ''):
            out[canon] = val
    return out


def _detect_trade_header_mapping(headers: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    seen_symbol_col = False
    for h in headers:
        nk = _norm_tok(h)
        canon = _TRADE_COL_ALIASES.get(nk)
        if not canon:
            continue
        if canon == 'symbol':
            if not seen_symbol_col:
                seen_symbol_col = True
                out['symbol'] = h
            elif 'code' not in out:
                out['code'] = h
            continue
        out.setdefault(canon, h)
    return out


def _map_trade_cols(headers: list[str], values: list[str]) -> dict[str, Any]:
    """Map IBKR Trades columns while preserving 1st `代码` as `symbol` and 2nd `代码` as `code`."""
    out: dict[str, Any] = {}
    seen_symbol_col = False
    for idx, h in enumerate(headers):
        val = values[idx].strip() if idx < len(values) else ''
        nk = _norm_tok(h)
        canon = _TRADE_COL_ALIASES.get(nk)
        if not canon:
            continue
        if canon == 'symbol':
            if not seen_symbol_col:
                seen_symbol_col = True
                out['symbol'] = val
            else:
                if 'code' not in out or out['code'] == '':
                    out['code'] = val
            continue
        if canon not in out or out[canon] == '':
            out[canon] = val
    return out


_CASHFLOW_NON_TICKERS = frozenset({
    'USD', 'HKD', 'CNY', 'CNH', 'EUR', 'GBP', 'JPY', 'SGD', 'MYR', 'AUD', 'CAD', 'CHF',
    'CASH', 'DIVIDEND', 'PAYMENT', 'ELECTRONIC', 'WIRE', 'TRANSFER', 'WITHHOLDING', 'TAX', 'US',
})
_IBKR_ISIN_SYM_RE = re.compile(
    r'^\s*([A-Z0-9][A-Z0-9.\- ]{0,15}?)\s*\([A-Z]{2}[A-Z0-9]{9}\d\)',
)
_IBKR_PLAIN_DIV_SYM_RE = re.compile(
    r'^\s*([A-Z0-9]{1,10}(?:[.\s][A-Z0-9]{1,4})?)\s+'
    r'(?:Cash\s+Dividend|Payment\s+in\s+Lieu|Special\s+Dividend|Withholding|US\s+Tax|'
    r'现金(?:红利|股息)|代替股息|特别股息|预扣税|代扣税|股息|红利)',
    re.IGNORECASE,
)


def _extract_ibkr_cashflow_symbol(desc: str | None) -> str:
    """Extract payer ticker symbol from IBKR Dividend / Withholding Tax description without guessing."""
    txt = str(desc or '').strip()
    if not txt:
        return ''
    m = _IBKR_ISIN_SYM_RE.match(txt)
    if not m:
        m = _IBKR_PLAIN_DIV_SYM_RE.match(txt)
    if not m:
        return ''
    cand = preserve_raw_symbol(re.sub(r'\s+', ' ', m.group(1)).strip().upper())
    if not cand or cand in _CASHFLOW_NON_TICKERS:
        return ''
    if not all(ch.isalnum() or ch in {'.', '-', ' ', '_'} for ch in cand):
        return ''
    return cand


def _extract_ibkr_timezone_evidence(
    statement_meta: dict[str, str],
    note_texts: list[str],
) -> tuple[str | None, str | None, str | None]:
    """Extract `(timezone_hint, timezone_hint_iana, timezone_hint_evidence)` without auto-confirming."""
    period = statement_meta.get('Period') or statement_meta.get('期间') or ''
    when_gen = statement_meta.get('WhenGenerated') or statement_meta.get('生成时间') or ''
    meta_blob = ' '.join(x for x in (period, when_gen, *statement_meta.values()) if x).strip()
    abbr_m = re.search(r'\b(EST|EDT|UTC(?:[+-]\d{1,2})?|GMT(?:[+-]\d{1,2})?|HKT|CST|MYT|SGT)\b', f'{period} {when_gen}')
    abbr = abbr_m.group(1) if abbr_m else None

    iana_by_abbr = {
        'EST': 'America/New_York',
        'EDT': 'America/New_York',
        'HKT': 'Asia/Hong_Kong',
        'SGT': 'Asia/Singapore',
        'MYT': 'Asia/Kuala_Lumpur',
        'UTC': 'UTC',
        'GMT': 'UTC',
    }

    eastern_pat = re.compile(
        r'(交易执行时间以东部时间显示[。.]?|交易时间以东部时间显示[。.]?|以(?:北美|美国)?东部时间显示[。.]?'
        r'|东部时间|美东时间|Eastern\s+Time|America/New_York|US/Eastern)',
        re.IGNORECASE,
    )
    for txt in (*note_texts, meta_blob):
        if not txt:
            continue
        m = eastern_pat.search(txt)
        if m:
            ev = txt.strip()[:200]
            return (abbr or 'America/New_York'), 'America/New_York', ev

    shanghai_pat = re.compile(r'(北京时间|中国标准时间|Asia/Shanghai)', re.IGNORECASE)
    for txt in (*note_texts, meta_blob):
        if txt and shanghai_pat.search(txt):
            return (abbr or 'Asia/Shanghai'), 'Asia/Shanghai', txt.strip()[:200]

    hk_pat = re.compile(r'(香港时间|香港标准时间|Asia/Hong_Kong)', re.IGNORECASE)
    for txt in (*note_texts, meta_blob):
        if txt and hk_pat.search(txt):
            return (abbr or 'Asia/Hong_Kong'), 'Asia/Hong_Kong', txt.strip()[:200]

    if abbr:
        iana = iana_by_abbr.get(abbr.upper())
        if iana is None and (abbr.upper().startswith('UTC') or abbr.upper().startswith('GMT')):
            iana = 'UTC' if abbr.upper() in {'UTC', 'GMT'} else None
        return abbr, iana, f'{period} {when_gen}'.strip()[:200]
    return None, None, None


def parse_ibkr_activity_csv(path: Path, *, tz_spec: str | None = None) -> dict[str, Any]:
    """Parse an IBKR English or Chinese Activity Statement CSV into M1a/M1b canonical bundle."""
    return parse_ibkr_activity_csv_text(_decode_csv_text(path), tz_spec=tz_spec)


def parse_ibkr_activity_csv_text(text: str, *, tz_spec: str | None = None) -> dict[str, Any]:
    """Parse decoded IBKR English or Chinese Activity Statement CSV text into canonical bundle."""
    reader = csv.reader(io.StringIO(text))

    is_chinese = any(tok in text[:10000] for tok in _CHINESE_MARKERS)
    extractor_name = 'ibkr_activity_csv_zh' if is_chinese else 'ibkr_activity_csv_en'

    headers_by_sec: dict[str, list[str]] = {}
    section_stats: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    statement_meta: dict[str, str] = {}
    account_meta: dict[str, str] = {}
    distinct_accounts: set[str] = set()
    opening_balances: dict[str, str] = {}
    closing_balances: dict[str, str] = {}
    opening_positions: dict[str, dict[str, str]] = {}
    closing_positions: dict[str, dict[str, str]] = {}
    has_explicit_opening_pos_section = False
    explicit_cash_report_currencies: set[str] = set()
    base_summary_opening: tuple[int, Decimal] | None = None
    base_summary_closing: tuple[int, Decimal] | None = None
    observed_non_summary_currencies: set[str] = set()
    note_texts: list[str] = []
    seen_order_disc = False
    seen_exec_disc = False
    extractor_hard_blocks: list[dict[str, Any]] = []
    notes: list[str] = [
        f'识别为 IBKR 活动账单多段 CSV（{"中文版" if is_chinese else "英文版"}，实验性适配器：未认证版式，强制人工核对，禁止自动入账）。',
    ]

    for line_no, cols in enumerate(reader, 1):
        if not cols or not any(c.strip() for c in cols):
            continue
        sec_raw = cols[0].strip()
        rec_type = cols[1].strip().lower() if len(cols) > 1 else ''
        rec_norm = _norm_tok(rec_type)
        sec_key = _canon_section(sec_raw)
        sec_stat = section_stats.setdefault(sec_raw, {
            'section_id': f'ibkr_{len(section_stats) + 1}',
            'name': sec_raw,
            'section_type': sec_key,
            'header_row': None,
            'row_count': 0,
            'headers': [],
            'detected_mapping': {},
            'ambiguous_columns': [],
            'unmapped_columns': [],
            'extraction_mode': 'ibkr_activity_csv',
        })

        if rec_type in {'header', '标头', '表头', '标题'}:
            hdrs = [c.strip() for c in cols[2:]]
            headers_by_sec[sec_raw] = hdrs
            if sec_stat['header_row'] is None:
                sec_stat['header_row'] = line_no
            sec_stat['headers'] = hdrs
            if sec_key == 'trades':
                sec_stat['detected_mapping'] = _detect_trade_header_mapping(hdrs)
            continue

        sec_stat['row_count'] += 1
        row_index = len(rows) + 1
        vals = cols[2:] if len(cols) > 2 else []
        hdrs = headers_by_sec.get(sec_raw, [])

        if rec_norm in _SUBTOTAL_DISCS:
            rows.append(_empty_row(
                row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=rec_type,
                cols=cols, role='verification', role_reason='IBKR 分段汇总/小计行，仅保留核验不重复计入。',
                kind='SUBTOTAL',
            ))
            continue

        if rec_norm in _NOTE_REC_TYPES or sec_key == 'notes':
            note_line = ' '.join(v.strip() for v in vals if v is not None and v.strip())
            if note_line:
                note_texts.append(note_line)
            rows.append(_empty_row(
                row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=rec_type or 'notes',
                cols=cols, role='excluded',
                role_reason=f'IBKR 注释/说明分段（{sec_raw}），提取核对提示后不计入成交或现金。',
            ))
            continue

        if sec_key == 'statement':
            k = vals[0].strip() if len(vals) > 0 else ''
            v = vals[1].strip() if len(vals) > 1 else ''
            if k:
                statement_meta[k] = v
            rows.append(_empty_row(
                row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='metadata',
                cols=cols, role='excluded', role_reason=f'报表元信息：{k}={v}',
                raw_data={'field': k, 'value': v},
            ))
            continue

        if sec_key == 'account_info':
            k = vals[0].strip() if len(vals) > 0 else ''
            v = vals[1].strip() if len(vals) > 1 else ''
            if k:
                account_meta[k] = v
                if _norm_tok(k) in {'account', 'accountid', '账户', '账户编号'} and v:
                    distinct_accounts.add(v)
            rows.append(_empty_row(
                row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='account_hint',
                cols=cols, role='excluded', role_reason='账户元信息（仅作核对提示，不自动绑定或创建账户）。',
                raw_data={'field': k, 'value': v},
            ))
            continue

        if sec_key == 'cash_report':
            mapped = _map_cols(hdrs, vals, _CASH_REPORT_COL_ALIASES)
            item_name = str(mapped.get('item') or (vals[0] if vals else '')).strip()
            item_low = item_name.lower()
            ccy_raw = str(mapped.get('currency') or (vals[1] if len(vals) > 1 else '')).strip()
            ccy = ccy_raw.upper()
            tot_val = parse_decimal_opt(mapped.get('total') if mapped.get('total') not in {None, ''} else (vals[2] if len(vals) > 2 else None))
            is_base_summary = (
                any(tok in item_low for tok in _BASE_SUMMARY_TOKENS)
                or any(tok in ccy_raw.lower() for tok in _BASE_SUMMARY_TOKENS)
            )
            if is_base_summary:
                if item_low in {'starting cash', '期初现金', '期初余额'} and tot_val is not None:
                    base_summary_opening = (len(rows), tot_val)
                elif item_low in {'ending cash', '期末现金', '期末余额'} and tot_val is not None:
                    base_summary_closing = (len(rows), tot_val)
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='base_summary',
                    cols=cols, role='excluded', role_reason='本位币折算汇总行，不计入原币余额核验。',
                    raw_data={'item': item_name, 'currency': ccy_raw, 'total': str(tot_val) if tot_val is not None else ''},
                ))
            elif item_low in {'starting cash', '期初现金', '期初余额'} and re.fullmatch(r'[A-Z]{2,10}', ccy) and tot_val is not None:
                explicit_cash_report_currencies.add(ccy)
                opening_balances[ccy] = str(tot_val)
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='opening_balance',
                    cols=cols, role='verification', role_reason=f'期初现金余额（{ccy} {tot_val}），用于严格账本核平。',
                    kind='OPENING_BALANCE', raw_data={'item': item_name, 'currency': ccy, 'amount': str(tot_val)},
                ))
            elif item_low in {'ending cash', '期末现金', '期末余额'} and re.fullmatch(r'[A-Z]{2,10}', ccy) and tot_val is not None:
                explicit_cash_report_currencies.add(ccy)
                closing_balances[ccy] = str(tot_val)
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='closing_balance',
                    cols=cols, role='verification', role_reason=f'期末现金余额（{ccy} {tot_val}），用于严格账本核平。',
                    kind='CLOSING_BALANCE', raw_data={'item': item_name, 'currency': ccy, 'amount': str(tot_val)},
                ))
            else:
                if re.fullmatch(r'[A-Z]{2,10}', ccy):
                    explicit_cash_report_currencies.add(ccy)
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='cash_report',
                    cols=cols, role='verification', role_reason='现金报告明细/小计，仅保留作辅助核验。',
                    raw_data={'item': item_name, 'currency': ccy_raw, 'total': str(tot_val) if tot_val is not None else ''},
                ))
            continue

        if sec_key in {'deposits_withdrawals', 'dividends', 'withholding_tax'}:
            mapped = _map_cols(hdrs, vals, _CASH_FLOW_COL_ALIASES)
            ccy_raw = str(mapped.get('currency') or '').strip()
            ccy = ccy_raw.upper()
            desc = str(mapped.get('description') or '').strip()
            code_val = str(mapped.get('code') or '').strip()
            # Strictly read Amount/金额 by mapped column name!
            amt = parse_decimal_opt(mapped.get('amount'))
            raw_d = str(mapped.get('settle_date') or '').strip()
            ccy_low = ccy_raw.lower()
            desc_low = desc.lower()
            is_summary_row = (
                any(tok in ccy_low for tok in _CASH_FLOW_TOTAL_TOKENS)
                or (not ccy_raw and any(tok in desc_low for tok in _CASH_FLOW_TOTAL_TOKENS))
            )
            if is_summary_row:
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='summary',
                    cols=cols, role='verification',
                    role_reason=f'{sec_raw} 汇总/小计行，仅作核验不重复记账。',
                    kind='SUBTOTAL',
                    raw_data={
                        'headers': hdrs, 'values': vals, 'currency_or_label': ccy_raw,
                        'description': desc, 'amount': str(amt) if amt is not None else '',
                        'code': code_val, 'ibkr_section': sec_key,
                    },
                ))
                continue
            if not re.fullmatch(r'[A-Z]{2,10}', ccy) or amt is None:
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='unresolved',
                    cols=cols, role='unresolved',
                    role_reason=f'{sec_raw} 行缺少有效币种或金额列，保留待核对。',
                    raw_data={'headers': hdrs, 'values': vals, 'ibkr_section': sec_key},
                ))
                continue
            if amt == 0:
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc='zero_adjustment',
                    cols=cols, role='verification',
                    role_reason=f'{sec_raw} 零金额记录，仅保留作核验不入账。',
                    raw_data={'headers': hdrs, 'values': vals, 'currency': ccy, 'amount': '0', 'ibkr_section': sec_key},
                ))
                continue
            ts_info = parse_canonical_timestamp(raw_d, tz_spec=tz_spec)
            cf_issues: list[str] = []
            if sec_key == 'dividends':
                rel_sym = _extract_ibkr_cashflow_symbol(desc)
                sub_kind = 'dividend'
                if amt > 0:
                    kind = 'DIVIDEND'
                    reason_label = '股息'
                else:
                    kind = 'DIVIDEND_REVERSAL'
                    reason_label = '股息冲正（负金额）'
                    cf_issues.append(f'股息行出现负金额（{amt}），请人工核对冲正处理。')
            elif sec_key == 'withholding_tax':
                rel_sym = _extract_ibkr_cashflow_symbol(desc)
                sub_kind = 'withholding_tax'
                if amt < 0:
                    kind = 'FEE'
                    reason_label = '代扣税'
                else:
                    kind = 'WITHHOLDING_TAX_REFUND'
                    reason_label = '代扣税退税/冲回（正金额）'
                    cf_issues.append(f'代扣税行出现正金额（+{amt}，可能为退税/冲回），禁止静默按扣税支出入账，请人工核对。')
            else:
                rel_sym = ''
                kind = 'DEPOSIT' if amt > 0 else 'WITHDRAWAL'
                sub_kind = 'deposit' if kind == 'DEPOSIT' else 'withdrawal'
                reason_label = '入金' if kind == 'DEPOSIT' else '出金'
            rows.append({
                'row_index': row_index,
                'section_name': sec_raw[:80],
                'locator': {'row': line_no, 'section': sec_raw[:80], 'discriminator': sec_key},
                'raw_text': _row_text(cols),
                'raw_data': {
                    'headers': hdrs,
                    'values': vals,
                    'currency': ccy,
                    'date': raw_d,
                    'description': desc,
                    'amount': str(amt),
                    'raw_amount_signed': str(amt),
                    'code': code_val,
                    'ibkr_section': sec_key,
                    'sub_kind': sub_kind,
                    'related_symbol': rel_sym,
                    '_economic_event': True,
                },
                'role': 'trade',
                'role_reason': f'识别为 {reason_label} 记录（保留完整核验证据；record_only 模式下可由用户明确取消勾选）',
                'included': True,
                'external_ref': str(mapped.get('external_ref') or '').strip(),
                'kind': kind,
                'symbol': ccy,
                'trade_currency': ccy,
                'settle_currency': ccy,
                'report_currency': str(account_meta.get('Base Currency') or account_meta.get('基础货币') or '').strip().upper(),
                'quantity': abs(amt),
                'price': Decimal(1),
                'gross_amount': abs(amt),
                'net_amount': abs(amt),
                'fee': Decimal(0),
                'fee_currency': ccy,
                'fee_missing': False,
                'fee_source': 'raw',
                'raw_occurred_at': ts_info['raw_occurred_at'],
                'has_explicit_tz': ts_info['has_explicit_tz'],
                'raw_local_dt': ts_info['raw_local_dt'],
                'time_precision': ts_info['time_precision'],
                'occurred_at_utc': ts_info['occurred_at_utc'],
                'dst_issue': ts_info['dst_issue'],
                'field_sources': {'occurred_at': 'raw' if ts_info['has_explicit_tz'] else 'derived', 'fee': 'raw'},
                'duplicate_status': 'none',
                'issues': cf_issues,
                'warnings': [],
                'fx_pair_id': None,
                'manual_override': None,
            })
            continue

        if sec_key == 'trades':
            mapped = _map_trade_cols(hdrs, vals)
            disc_raw = str(mapped.get('discriminator') or (vals[0] if vals else '')).strip()
            disc_low = _norm_tok(disc_raw)
            asset_cat = str(mapped.get('asset_category') or '').strip()
            cat_low = _norm_tok(asset_cat)
            acct_col = str(mapped.get('account') or '').strip()
            if acct_col:
                distinct_accounts.add(acct_col)

            if disc_low in _SUBTOTAL_DISCS:
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=disc_raw,
                    cols=cols, role='verification', role_reason='IBKR Trades 小计/合计行，仅作核验不重复计入。',
                    kind='SUBTOTAL', raw_data=mapped,
                ))
                continue
            if disc_low in _EXCLUDED_DISCS:
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=disc_raw,
                    cols=cols, role='excluded', role_reason=f'IBKR 附属明细（{disc_raw}），不重复计入成交。',
                    raw_data=mapped,
                ))
                continue
            if disc_low in _ORDER_DISCS:
                seen_order_disc = True
            elif disc_low in _EXEC_DISCS:
                seen_exec_disc = True
            else:
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=disc_raw,
                    cols=cols, role='unresolved', role_reason=f'未识别的 IBKR DataDiscriminator：{disc_raw or "空"}，保留待核对。',
                    raw_data={**mapped, '_trade_unresolved': True},
                ))
                continue

            # Unknown/unsupported product category (Options, Futures, Bonds, etc.) -> NEVER apply spot formula!
            if cat_low not in _SUPPORTED_EQUITY_CATS and cat_low not in _FX_CATS:
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=disc_raw,
                    cols=cols, role='unresolved',
                    role_reason=f'暂不支持的产品类别（{asset_cat or "未知"}），禁止套用现货公式自动入账。',
                    raw_data={**mapped, '_unsupported_product': True},
                ))
                continue

            raw_dt = str(mapped.get('occurred_at') or '').strip()
            ts_info = parse_canonical_timestamp(raw_dt, tz_spec=tz_spec)
            raw_qty = parse_decimal_opt(mapped.get('quantity'))
            raw_px = parse_decimal_opt(mapped.get('price'))
            raw_proceeds = parse_decimal_opt(mapped.get('proceeds'))
            raw_comm_d = parse_decimal_opt(mapped.get('comm_fee'))
            cur = str(mapped.get('currency') or '').strip().upper()
            fee_cur = str(mapped.get('fee_currency') or cur).strip().upper()
            sym = preserve_raw_symbol(mapped.get('symbol'))
            # Preserve distinct fills sharing OrderID: prefer TradeID/ExecutionID over OrderID!
            ext_ref = str(mapped.get('trade_id') or mapped.get('execution_id') or mapped.get('order_id') or '').strip()

            row_warns: list[str] = []
            row_issues: list[str] = []
            if raw_comm_d is None:
                fee_info = {'fee': None, 'fee_missing': True, 'fee_source': 'missing'}
            elif raw_comm_d > 0:
                fee_info = {'fee': None, 'fee_missing': True, 'fee_source': 'missing'}
                row_warns.append(f'检测到正数 Comm/Fee（+{raw_comm_d.normalize():f}，可能为返佣），未静默转为费用支出，请人工核对。')
            else:
                fee_info = parse_canonical_fee(abs(raw_comm_d))

            if cat_low in _FX_CATS:
                kind = 'FX_CONVERT'
                qty_abs = abs(raw_qty) if raw_qty is not None else None
                fx_pair_id = ext_ref or None
                role_reason = 'IBKR 外汇成交（FX_CONVERT），须核验配对两端。'
            else:
                if raw_qty is None or raw_qty == 0:
                    kind = ''
                    qty_abs = None
                    role_reason = '数量缺失或为 0'
                elif raw_qty > 0:
                    kind = 'BUY'
                    qty_abs = raw_qty
                    role_reason = 'IBKR 正数量识别为买入（BUY）'
                    if raw_proceeds is not None and raw_proceeds > 0:
                        row_issues.append(f'买入方向（Quantity > 0）但 Proceeds 为正值（{raw_proceeds}），请核对符号。')
                else:
                    kind = 'SELL'
                    qty_abs = abs(raw_qty)
                    role_reason = 'IBKR 负数量识别为卖出（SELL）'
                    if raw_proceeds is not None and raw_proceeds < 0:
                        row_issues.append(f'卖出方向（Quantity < 0）但 Proceeds 为负值（{raw_proceeds}），请核对符号。')
                fx_pair_id = None

            if raw_px is not None and raw_px <= 0:
                row_issues.append(f'成交单价须大于 0（当前值：{raw_px}），禁止自动取绝对值入账。')

            gross_abs = abs(raw_proceeds) if raw_proceeds is not None else None

            rows.append({
                'row_index': row_index,
                'section_name': sec_raw[:80],
                'locator': {'row': line_no, 'section': sec_raw[:80], 'discriminator': disc_raw},
                'raw_text': _row_text(cols),
                'raw_data': {
                    **{k: str(v) for k, v in mapped.items()},
                    'raw_quantity_signed': str(raw_qty) if raw_qty is not None else '',
                    'raw_proceeds_signed': str(raw_proceeds) if raw_proceeds is not None else '',
                    'raw_comm_fee_signed': str(raw_comm_d) if raw_comm_d is not None else '',
                    'ibkr_section': 'trades',
                    '_economic_event': True,
                },
                'role': 'trade',
                'role_reason': role_reason,
                'included': True,
                'external_ref': ext_ref,
                'kind': kind,
                'symbol': sym,
                'trade_currency': cur,
                'settle_currency': cur,
                'report_currency': str(account_meta.get('Base Currency') or account_meta.get('基础货币') or '').strip().upper(),
                'quantity': qty_abs,
                'price': raw_px,
                'gross_amount': gross_abs,
                'net_amount': None,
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
                'issues': row_issues,
                'warnings': row_warns,
                'fx_pair_id': fx_pair_id,
                'manual_override': None,
            })
            continue

        if sec_key in {'mtm', 'open_positions'} and rec_type in {'data', '数据'}:
            col_map = {hdrs[i].strip().lower(): (vals[i].strip() if i < len(vals) else '') for i in range(len(hdrs))}
            disc_p = (col_map.get('datadiscriminator') or col_map.get('数据鉴别器') or '').strip().lower()
            pos_cur = (col_map.get('currency') or col_map.get('货币') or col_map.get('币种') or '').strip().upper()
            pos_sym = preserve_raw_symbol(col_map.get('symbol') or col_map.get('代码') or col_map.get('标的') or '')
            if sec_key == 'open_positions':
                pos_qty = parse_decimal_opt(col_map.get('quantity') or col_map.get('数量'))
                if disc_p in {'', 'summary', '汇总', '总计'} and pos_sym and pos_cur and re.fullmatch(r'[A-Z]{2,10}', pos_cur) and pos_qty is not None:
                    closing_positions.setdefault(pos_cur, {})[pos_sym] = str(pos_qty)
                    observed_non_summary_currencies.add(pos_cur)
                rows.append(_empty_row(
                    row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=rec_type or 'summary',
                    cols=cols, role='verification',
                    role_reason=f'IBKR 期末持仓核验行（{pos_sym} {pos_qty} {pos_cur}）' if (pos_sym and pos_qty is not None) else f'IBKR 辅助/摘要分段（{sec_raw}），不重复计入成交或现金。',
                    raw_data={'currency': pos_cur, 'symbol': pos_sym, 'quantity': str(pos_qty) if pos_qty is not None else ''},
                ))
                continue
            # Mark-to-Market Performance Summary: extract Prior Quantity (opening_positions) & Current Quantity
            cat_m = (col_map.get('asset category') or col_map.get('资产分类') or '').strip().lower()
            prior_q = parse_decimal_opt(col_map.get('prior quantity') or col_map.get('先前数量') or col_map.get('期初数量'))
            curr_q = parse_decimal_opt(col_map.get('current quantity') or col_map.get('当前数量') or col_map.get('期末数量'))
            if cat_m in {'stocks', '股票', 'equity and index options', 'etfs', ''} and pos_sym and prior_q is not None:
                has_explicit_opening_pos_section = True
                eff_cur_m = pos_cur or (str(account_meta.get('Base Currency') or account_meta.get('基础货币') or '').strip().upper() if len(observed_non_summary_currencies) <= 1 else '')
                if eff_cur_m and re.fullmatch(r'[A-Z]{2,10}', eff_cur_m):
                    opening_positions.setdefault(eff_cur_m, {})[pos_sym] = str(prior_q)
                    if curr_q is not None and pos_sym not in closing_positions.get(eff_cur_m, {}):
                        closing_positions.setdefault(eff_cur_m, {})[pos_sym] = str(curr_q)
            rows.append(_empty_row(
                row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=rec_type or 'summary',
                cols=cols, role='verification',
                role_reason=f'IBKR 盯市表现期初/期末数量核验（{pos_sym} {prior_q}→{curr_q}）' if (pos_sym and prior_q is not None) else f'IBKR 辅助/摘要分段（{sec_raw}），不重复计入成交或现金。',
                raw_data={'currency': pos_cur, 'symbol': pos_sym, 'prior_quantity': str(prior_q) if prior_q is not None else '', 'current_quantity': str(curr_q) if curr_q is not None else ''},
            ))
            continue

        if sec_key in _SUMMARY_SECTIONS:
            rows.append(_empty_row(
                row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=rec_type or 'summary',
                cols=cols, role='verification' if sec_key in _SUMMARY_VERIFICATION_SECTIONS else 'excluded',
                role_reason=f'IBKR 辅助/摘要分段（{sec_raw}），不重复计入成交或现金。',
            ))
            continue

        rows.append(_empty_row(
            row_index=row_index, line_no=line_no, sec_raw=sec_raw, disc=rec_type or 'unknown',
            cols=cols, role='unresolved', role_reason=f'未知 IBKR 分段（{sec_raw}），保留待人工核对。',
        ))

    if len(distinct_accounts) > 1:
        extractor_hard_blocks.append({
            'code': 'multi_account_statement',
            'message': f'检测到同一份 IBKR 账单包含多个账户（{", ".join(sorted(distinct_accounts))}），禁止混写入单个账户，请按账户拆分。',
        })
    if seen_order_disc and seen_exec_disc:
        extractor_hard_blocks.append({
            'code': 'mixed_order_execution',
            'message': '检测到 IBKR Trades 同时包含 Order 与 Execution 行，存在双计风险，禁止直接入账，请只保留一种粒度。',
        })

    # Strict single-currency IBKR fallback: when an IBKR account holds ONLY its Base Currency,
    # IBKR's Cash Report omits per-currency rows and emits ONLY Base Currency Summary (基础货币总结).
    # Only map it when zero other currencies exist anywhere in the statement (multi-currency ALWAYS stays excluded!).
    base_ccy = str(account_meta.get('Base Currency') or account_meta.get('基础货币') or '').strip().upper()
    for r in rows:
        rc = str(r.get('trade_currency') or '').strip().upper()
        if r.get('role') == 'trade' and re.fullmatch(r'[A-Z]{2,10}', rc):
            observed_non_summary_currencies.add(rc)
        elif str(r.get('locator', {}).get('section') or '').strip() in {'Open Positions', '未平仓持仓', '未平仓头寸', '持仓'}:
            rd_cur = str((r.get('raw_data') or {}).get('currency') or '').strip().upper()
            if re.fullmatch(r'[A-Z]{2,10}', rd_cur):
                observed_non_summary_currencies.add(rd_cur)

    if (
        not opening_balances
        and not closing_balances
        and not explicit_cash_report_currencies
        and re.fullmatch(r'[A-Z]{2,10}', base_ccy)
        and observed_non_summary_currencies == {base_ccy}
        and base_summary_opening is not None
        and base_summary_closing is not None
    ):
        op_pos, op_val = base_summary_opening
        cl_pos, cl_val = base_summary_closing
        opening_balances[base_ccy] = str(op_val)
        closing_balances[base_ccy] = str(cl_val)
        rows[op_pos]['role'] = 'verification'
        rows[op_pos]['kind'] = 'OPENING_BALANCE'
        rows[op_pos]['role_reason'] = f'单币种账户（{base_ccy}）唯一本位币期初现金余额（{base_ccy} {op_val}），用于严格账本核平。'
        rows[cl_pos]['role'] = 'verification'
        rows[cl_pos]['kind'] = 'CLOSING_BALANCE'
        rows[cl_pos]['role_reason'] = f'单币种账户（{base_ccy}）唯一本位币期末现金余额（{base_ccy} {cl_val}），用于严格账本核平。'
        notes.append(
            f'单币种账单核平：全账单仅含基础货币 {base_ccy} 且现金报告无其他币种分项，已将本位币期初/期末现金（{op_val} → {cl_val} {base_ccy}）用于余额核验。'
        )

    tz_hint, tz_hint_iana, tz_hint_evidence = _extract_ibkr_timezone_evidence(statement_meta, note_texts)
    if tz_hint or tz_hint_iana:
        if tz_hint_iana == 'America/New_York':
            ev_txt = f'（「{tz_hint_evidence}」）' if tz_hint_evidence else ''
            notes.append(
                f'账单时区提示：检测到东部时间证据{ev_txt} → 建议选择 America/New_York 并人工勾选确认原时区（系统不会默认自动确认）。'
            )
        else:
            notes.append(
                f'账单元信息中出现时区提示 {tz_hint_iana or tz_hint}（仅作核对提示，成交时间未自带偏移时仍需人工选择并勾选确认）。'
            )
    if distinct_accounts:
        notes.append('已读取账户信息提示，请在核对台手动绑定目标账户（系统不自动创建或猜测账户）。')

    from .broker_statement import parse_statement_period

    raw_period = statement_meta.get('Period') or statement_meta.get('时期') or statement_meta.get('期间')
    stmt_period = parse_statement_period(
        raw_period,
        timezone_hint=tz_hint_iana or tz_hint,
        period_basis='statement_header',
    )

    return {
        'extractor_layer': 'L2',
        'extractor_name': extractor_name,
        'l1_certified': False,
        'sections': list(section_stats.values()),
        'rows': rows,
        'notes': notes,
        'opening_balances': opening_balances or None,
        'closing_balances': closing_balances or None,
        'opening_positions': opening_positions if (opening_positions or has_explicit_opening_pos_section) else None,
        'closing_positions': closing_positions or None,
        'statement_period': stmt_period,
        'metadata_summary': {
            'statement_meta': statement_meta,
            'statement_period_parsed': stmt_period,
            'opening_positions': opening_positions if (opening_positions or has_explicit_opening_pos_section) else None,
            'closing_positions': closing_positions or None,
            'account_hint': {
                k: v for k, v in account_meta.items()
                if k.lower() in {'account type', 'base currency', '账户类型', '基础货币'}
            },
            'distinct_accounts': sorted(distinct_accounts),
            'experimental_adapter': True,
            'timezone_hint': tz_hint,
            'timezone_hint_iana': tz_hint_iana,
            'timezone_hint_evidence': tz_hint_evidence,
            'extractor_hard_blocks': extractor_hard_blocks,
        },
    }
