"""Multi-format trade record parser & batch importer for structured position add/reduce actions.

Supports:
- CSV / TSV / TXT (auto encoding UTF-8/UTF-8-SIG/GB18030/GBK, auto delimiter, auto header-row detection)
- Excel .xlsx (openpyxl) & .xls (xlrd)
- JSON (array or {trades|items|data|rows|orders: [...]})
- PDF (pdfplumber: OKX unified two-leg statements + generic tabular trade confirmations)
- Direct pasted table text (tab/comma/semicolon separated)
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, Field

from .db import Account, ManualSnapshot, Session, now, uid
from .manual_holdings import (
    AssetCode,
    CurrencyCode,
    EQUITY_MARKETS,
    Nonnegative,
    Positive,
    RECOGNIZED_CRYPTO_ASSETS,
    decimal_text,
    latest_snapshots,
    parse_unassigned_currency,
    source_free_discriminator,
    unassigned_account_id,
)
from .news_desk import require_active_owner
from .position_events import (
    ActionType,
    BJ_TZ,
    PositionActionInput,
    _resolve_trade_triple,
    compute_fund_cn_nav_date,
    load_position_actions,
    record_position_action,
    save_position_actions,
)

router = APIRouter()

MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_IMPORT_ROWS = 2000

SUPPORTED_EXTENSIONS = {'.csv', '.tsv', '.txt', '.xlsx', '.xls', '.json', '.pdf'}

CURRENCY_ALIASES: dict[str, str] = {
    'CNY': 'CNY', 'RMB': 'CNY', 'CNH': 'CNY', '人民币': 'CNY', '元': 'CNY', '¥': 'CNY', '￥': 'CNY',
    'USD': 'USD', 'US$': 'USD', '$': 'USD', '美元': 'USD', '美金': 'USD',
    'HKD': 'HKD', 'HK$': 'HKD', '港币': 'HKD', '港元': 'HKD',
    'MYR': 'MYR', 'RM': 'MYR', '马币': 'MYR', '林吉特': 'MYR', '马来西亚林吉特': 'MYR',
    'USDT': 'USDT', 'USDC': 'USDC',
    'SGD': 'SGD', 'S$': 'SGD', '新元': 'SGD', '新加坡元': 'SGD',
    'EUR': 'EUR', '€': 'EUR', '欧元': 'EUR',
    'GBP': 'GBP', '£': 'GBP', '英镑': 'GBP',
    'JPY': 'JPY', '日元': 'JPY',
    'AUD': 'AUD', '澳元': 'AUD', 'CAD': 'CAD', '加元': 'CAD',
}

CRYPTO_QUOTES = ('USDT', 'USDC', 'USD', 'BUSD', 'FDUSD', 'BTC', 'ETH', 'EUR', 'TRY', 'CNY')

# Header aliases -> canonical internal column name
HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    'symbol': (
        'symbol', 'code', 'ticker', 'instrument', 'instid', 'pair', 'asset', 'coin', 'stock',
        '代码', '标的代码', '证券代码', '股票代码', '基金代码', '产品代码', '标的', '交易对',
        '币种代码', '品种代码', '合约代码', '资产代码', '交易品种',
    ),
    'name': (
        'name', 'securityname', 'stockname', 'fundname', 'assetname', 'title',
        '名称', '证券名称', '股票名称', '基金名称', '标的名称', '产品名称', '资产名称',
    ),
    'action': (
        'action_type', 'actiontype', 'action', 'side', 'direction', 'type', 'kind', 'tradetype',
        'orderaction', 'bs', 'buysell', 'operation',
        '方向', '买卖', '买卖方向', '交易方向', '交易类型', '变动类型', '操作', '操作类型',
        '业务名称', '业务类型', '委托方向', '摘要',
    ),
    'occurred_at': (
        'occurred_at', 'occurredat', 'datetime', 'timestamp', 'tradetime', 'trade_time',
        'filltime', 'fill_time', 'executedat', 'executed_at', 'ordertime', 'time', 'date_time',
        '成交时间', '交易时间', '发生时间', '委托时间', '下单时间', '确认时间', '时间',
        '交易日期时间', '成交日期时间',
    ),
    'trade_date': (
        'date', 'tradedate', 'trade_date', 'settledate', 'orderdate', 'confirmdate',
        '日期', '交易日期', '成交日期', '发生日期', '下单日期', '确认日期', '委托日期',
    ),
    'trade_clock': (
        'clock', 'timeofday', '成交时刻', '交易时刻', '时刻', '委托时刻',
    ),
    'quantity': (
        'quantity', 'qty', 'shares', 'volume', 'size', 'units', 'filledqty', 'filled_qty',
        'execqty', 'amount_base',
        '数量', '成交数量', '成交股数', '股数', '份额', '确认份额', '发生数量', '变动数量',
        '成交量', '买入份额', '卖出份额',
    ),
    'price': (
        'price', 'avgprice', 'avg_price', 'fillprice', 'fill_price', 'execprice', 'unitprice',
        'nav', 'tradeprice', 'trade_price', 'dealprice',
        '价格', '成交价', '成交均价', '成交单价', '单价', '均价', '确认净值', '单位净值', '净值',
    ),
    'amount': (
        'amount', 'total', 'notional', 'value', 'proceeds', 'cost', 'grossamount', 'netamount',
        'turnover', 'tradeamount', 'trade_amount', 'dealamount', 'quoteqty', 'quote_qty',
        '金额', '成交金额', '交易金额', '成交额', '确认金额', '发生金额', '发生额', '总金额',
        '申请金额', '总价',
    ),
    'fee': (
        'fee', 'commission', 'charge', 'fees', 'totalfee', 'servicefee', 'tax', 'stampduty',
        '手续费', '佣金', '费用', '交易费用', '净手续费', '申购费', '赎回费', '税费',
    ),
    'currency': (
        'currency', 'ccy', 'quotecurrency', 'quote_currency', 'settlementcurrency', 'settleccy',
        '币种', '货币', '结算币种', '计价币种', '报价币种', '交易币种',
    ),
    'asset_type': (
        'asset_type', 'assettype', 'category', 'sectype', 'securitytype', 'instrumenttype',
        '品种', '资产类型', '资产类别', '品类', '证券类型',
    ),
    'market': (
        'market', 'exchange', 'venue', 'mic', '市场', '交易所', '交易市场',
    ),
    'market_symbol': (
        'market_symbol', 'marketsymbol', 'yahoosymbol', 'quote_symbol', '行情代码',
    ),
    'note': (
        'note', 'memo', 'remark', 'remarks', 'comment', 'description', '备注', '说明', '附言',
    ),
    'external_ref': (
        'external_ref', 'orderid', 'order_id', 'tradeid', 'trade_id', 'source_id', 'sourceid',
        'dealid', 'execid', 'id', '订单号', '成交编号', '委托编号', '流水号', '关联订单id',
    ),
    'status': (
        'status', 'state', 'orderstatus', '状态', '委托状态', '成交状态', '交易状态',
    ),
}

SKIP_ACTION_WORDS = (
    '分红', '股息', '红利', '利息', '派息', '拆股', '合股', '撤单', '已撤', '废单', '失败',
    '转入资金', '转出资金', '银证转入', '银证转出', '入金', '出金', '充值', '提币', '提现', '划转',
    'dividend', 'interest', 'tax', 'withholding', 'deposit', 'withdrawal', 'transfer',
    'cancel', 'cancelled', 'canceled', 'rejected', 'expired', 'failed', 'split',
)

SKIP_STATUS_WORDS = (
    '已撤', '撤单', '已取消', '取消', '废单', '失败', '未成交', '待成交', '委托中',
    'cancelled', 'canceled', 'rejected', 'failed', 'expired', 'open', 'pending', 'unfilled',
)

BUY_WORDS = (
    'buy', 'bought', 'purchase', 'long', 'subscribe', 'dca', 'bot',
    '买入', '买', '证券买入', '股票买入', '现货买入', '申购', '认购', '定投', '加仓', '建仓', '补仓', '基金申购',
)

SELL_WORDS = (
    'sell', 'sold', 'redeem', 'short', 'close',
    '卖出', '卖', '证券卖出', '股票卖出', '现货卖出', '赎回', '减仓', '清仓', '止盈', '止损', '基金赎回',
)


def _norm_header(raw: Any) -> str:
    text = str(raw or '').strip().lower()
    # Strip trailing parenthesized unit like "(usd)" or "（元）"
    text = re.sub(r'[\(（][^\)）]{0,24}[\)）]', '', text)
    text = re.sub(r'[\s\-_/:：·.]+', '', text)
    return text


_ALIAS_LOOKUP: dict[str, str] = {}
for _canon, _aliases in HEADER_ALIASES.items():
    for _alias in _aliases:
        _ALIAS_LOOKUP[_norm_header(_alias)] = _canon


def _match_header_column(raw: Any) -> str | None:
    norm = _norm_header(raw)
    if not norm:
        return None
    if norm in _ALIAS_LOOKUP:
        return _ALIAS_LOOKUP[norm]
    # Soft substring fallback for broker exports like "成交价格(港币)" or "实际成交数量"
    for alias_norm, canon in _ALIAS_LOOKUP.items():
        if len(alias_norm) >= 2 and alias_norm in norm:
            return canon
    return None


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, (int, float)):
        try:
            d = Decimal(str(raw))
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    text = str(raw).strip()
    if not text or text in {'-', '--', '—', 'N/A', 'n/a', 'null', 'None', 'nan', 'NaN'}:
        return None
    # Strip currency prefixes/suffixes, commas, spaces, quotes
    cleaned = text.replace(',', '').replace(' ', '').replace('\u00a0', '')
    cleaned = re.sub(r'^(US\$|HK\$|S\$|RM|CNY|USD|HKD|MYR|USDT|USDC|[¥￥$€£])', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'(股|份|元|美元|港币|马币|CNY|USD|HKD|MYR|USDT|USDC)$', '', cleaned, flags=re.IGNORECASE)
    # Handle accounting negative "(123.45)"
    if cleaned.startswith('(') and cleaned.endswith(')'):
        cleaned = '-' + cleaned[1:-1]
    try:
        d = Decimal(cleaned)
    except InvalidOperation:
        return None
    return d if d.is_finite() else None


def _parse_currency(raw: Any) -> str | None:
    text = str(raw or '').strip()
    if not text:
        return None
    upper = text.upper()
    if upper in CURRENCY_ALIASES:
        return CURRENCY_ALIASES[upper]
    if text in CURRENCY_ALIASES:
        return CURRENCY_ALIASES[text]
    m = re.search(r'\b(CNY|RMB|USD|HKD|MYR|USDT|USDC|SGD|EUR|GBP|JPY|AUD|CAD)\b', upper)
    if m:
        return CURRENCY_ALIASES.get(m.group(1), m.group(1))
    return None


def _parse_asset_type(raw: Any) -> Literal['stock', 'etf', 'fund', 'crypto', 'other'] | None:
    text = str(raw or '').strip().lower()
    if not text:
        return None
    if text in {'stock', 'equity', 'stk', '股票', '美股', '港股', 'a股', '个股', '马股'}:
        return 'stock'
    if 'etf' in text:
        return 'etf'
    if text in {'fund', 'mutual_fund', 'mutualfund', '基金', '场外基金', '公募基金', '开放式基金', '联接基金'}:
        return 'fund'
    if text in {'crypto', 'cryptocurrency', 'coin', 'token', 'spot', '加密货币', '数字货币', '虚拟货币', '现货', '币币'}:
        return 'crypto'
    if text in {'other', '其他'}:
        return 'other'
    return None


def _parse_market(raw: Any) -> str | None:
    text = str(raw or '').strip().upper()
    if not text:
        return None
    mapping = {
        'US': 'US', 'USA': 'US', 'NASDAQ': 'US', 'NYSE': 'US', 'AMEX': 'US', 'ARCA': 'US', '美股': 'US',
        'HK': 'HK', 'HKEX': 'HK', 'SEHK': 'HK', '港股': 'HK',
        'CN_SH': 'CN_SH', 'SH': 'CN_SH', 'SSE': 'CN_SH', 'SHANGHAI': 'CN_SH', '沪市': 'CN_SH', '上交所': 'CN_SH',
        'CN_SZ': 'CN_SZ', 'SZ': 'CN_SZ', 'SZSE': 'CN_SZ', 'SHENZHEN': 'CN_SZ', '深市': 'CN_SZ', '深交所': 'CN_SZ',
        'FUND_CN': 'FUND_CN', 'CN_FUND': 'FUND_CN', '场外基金': 'FUND_CN', '国内基金': 'FUND_CN', '天天基金': 'FUND_CN', '支付宝': 'FUND_CN',
        'CRYPTO': 'CRYPTO', 'OKX': 'CRYPTO', 'BINANCE': 'CRYPTO', 'COINBASE': 'CRYPTO', '加密': 'CRYPTO',
        'MY': 'MY', 'KLSE': 'MY', 'BURSA': 'MY', 'MYX': 'MY', '马股': 'MY',
        'JP': 'JP', 'TSE': 'JP', 'GB': 'GB', 'LSE': 'GB',
    }
    return mapping.get(text, text if text in EQUITY_MARKETS or text in {'FUND_CN', 'CRYPTO'} else None)


def _infer_symbol_and_market(
    raw_symbol: str,
    explicit_currency: str | None,
    explicit_market: str | None,
    explicit_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] | None,
) -> tuple[str, str | None, str, Literal['stock', 'etf', 'fund', 'crypto', 'other'], str]:
    """Clean broker symbol formats like SOL-USDT, BTC/USDT, 600519.SS, 0700.HK, US.AAPL, 1155.KL."""
    sym = str(raw_symbol or '').strip().upper()
    sym = re.sub(r'\s+', '', sym)
    cur = explicit_currency
    mkt = explicit_market or ''
    atype: Literal['stock', 'etf', 'fund', 'crypto', 'other'] = explicit_type or 'other'
    msym = ''

    # Prefix formats like "US.AAPL", "HK.00700", "SH.600519", "SZ.000001", "MY.1155"
    prefix_m = re.fullmatch(r'(US|HK|SH|SZ|MY|JP|GB)[:.]([A-Z0-9._-]+)', sym)
    if prefix_m:
        pfx, rest = prefix_m.group(1), prefix_m.group(2)
        sym = rest
        if pfx == 'US':
            mkt = mkt or 'US'
            cur = cur or 'USD'
        elif pfx == 'HK':
            mkt = mkt or 'HK'
            cur = cur or 'HKD'
            msym = f'{sym.zfill(4)}.HK' if sym.isdigit() else f'{sym}.HK'
        elif pfx == 'SH':
            mkt = mkt or 'CN_SH'
            cur = cur or 'CNY'
            msym = f'{sym}.SS'
        elif pfx == 'SZ':
            mkt = mkt or 'CN_SZ'
            cur = cur or 'CNY'
            msym = f'{sym}.SZ'
        elif pfx == 'MY':
            mkt = mkt or 'MY'
            cur = cur or 'MYR'
            msym = f'{sym}.KL'
        elif pfx == 'JP':
            mkt = mkt or 'JP'
            cur = cur or 'JPY'
            msym = f'{sym}.T'
        elif pfx == 'GB':
            mkt = mkt or 'GB'
            cur = cur or 'GBP'
            msym = f'{sym}.L'

    # Crypto pair formats like SOL-USDT, SOL/USDT, SOL_USDT
    pair_m = re.fullmatch(r'([A-Z0-9]{2,15})[-/_](USDT|USDC|USD|BUSD|FDUSD|EUR|BTC|ETH)', sym)
    if pair_m:
        base, quote = pair_m.group(1), pair_m.group(2)
        sym = base
        cur = cur or quote
        mkt = mkt or 'CRYPTO'
        atype = explicit_type or 'crypto'
        msym = f'{base}-{quote}'
        return sym, cur, mkt, atype, msym

    # Concatenated Binance-style crypto pair like BTCUSDT, SOLUSDT, ETHUSDC
    for q in ('USDT', 'USDC', 'FDUSD', 'BUSD'):
        if sym.endswith(q) and len(sym) > len(q) + 1:
            base = sym[:-len(q)]
            if base in RECOGNIZED_CRYPTO_ASSETS or re.fullmatch(r'[A-Z0-9]{2,10}', base):
                sym = base
                cur = cur or q
                mkt = mkt or 'CRYPTO'
                atype = explicit_type or 'crypto'
                msym = f'{base}-{q}'
                return sym, cur, mkt, atype, msym

    # Yahoo / exchange suffix formats like 600519.SS, 000001.SZ, 0700.HK, 1155.KL
    suffix_m = re.fullmatch(r'([A-Z0-9-]+)\.(SS|SH|SZ|HK|KL|T|L)', sym)
    if suffix_m:
        code, sfx = suffix_m.group(1), suffix_m.group(2)
        sym = code
        if sfx in {'SS', 'SH'}:
            mkt = mkt or 'CN_SH'
            cur = cur or 'CNY'
            msym = f'{code}.SS'
        elif sfx == 'SZ':
            mkt = mkt or 'CN_SZ'
            cur = cur or 'CNY'
            msym = f'{code}.SZ'
        elif sfx == 'HK':
            mkt = mkt or 'HK'
            cur = cur or 'HKD'
            msym = f'{code}.HK'
        elif sfx == 'KL':
            mkt = mkt or 'MY'
            cur = cur or 'MYR'
            msym = f'{code}.KL'
        elif sfx == 'T':
            mkt = mkt or 'JP'
            cur = cur or 'JPY'
            msym = f'{code}.T'
        elif sfx == 'L':
            mkt = mkt or 'GB'
            cur = cur or 'GBP'
            msym = f'{code}.L'

    # Recognized bare crypto ticker with USDT/USDC currency
    if not mkt and sym in RECOGNIZED_CRYPTO_ASSETS and (cur in {'USDT', 'USDC'} or explicit_type == 'crypto'):
        mkt = 'CRYPTO'
        atype = explicit_type or 'crypto'
        if cur:
            msym = f'{sym}-{cur}'

    # 6-digit CN fund / stock heuristic when currency is CNY or empty
    if re.fullmatch(r'\d{6}', sym) and not mkt:
        cur = cur or 'CNY'
        if explicit_type == 'fund':
            mkt = 'FUND_CN'
            msym = sym
        elif sym.startswith(('60', '68', '51', '56', '58')):
            mkt = 'CN_SH'
            msym = f'{sym}.SS'
        elif sym.startswith(('00', '30', '15', '16')):
            # Ambiguous between CN_SZ stock/ETF and FUND_CN; existing holding match will override if already in portfolio
            mkt = 'FUND_CN' if explicit_type == 'fund' else ''

    return sym, cur, mkt, atype, msym


def _parse_occurred_at(
    raw_dt: Any,
    raw_date: Any,
    raw_clock: Any,
    default_tz: ZoneInfo,
) -> datetime | None:
    """Parse timestamps from Excel datetime/date/serial, ISO-8601, Chinese date strings, or Unix epoch."""
    if isinstance(raw_dt, datetime):
        return raw_dt if raw_dt.tzinfo else raw_dt.replace(tzinfo=default_tz)
    if isinstance(raw_dt, date) and not isinstance(raw_dt, datetime):
        clock_str = str(raw_clock or '').strip()
        if clock_str:
            return _parse_occurred_at(f'{raw_dt.isoformat()} {clock_str}', None, None, default_tz)
        return datetime.combine(raw_dt, dt_time(15, 0, 0), tzinfo=default_tz)

    combined = ''
    if raw_dt is not None and str(raw_dt).strip():
        combined = str(raw_dt).strip()
        if raw_clock is not None and str(raw_clock).strip() and len(combined) <= 10:
            combined = f'{combined} {str(raw_clock).strip()}'
    elif raw_date is not None and str(raw_date).strip():
        if isinstance(raw_date, datetime):
            return raw_date if raw_date.tzinfo else raw_date.replace(tzinfo=default_tz)
        if isinstance(raw_date, date):
            d_str = raw_date.isoformat()
        else:
            d_str = str(raw_date).strip()
        clock_str = str(raw_clock or '').strip()
        combined = f'{d_str} {clock_str}'.strip() if clock_str else d_str
    else:
        return None

    # Numeric epoch or Excel serial date
    if re.fullmatch(r'\d+(\.\d+)?', combined):
        num = float(combined)
        if num > 1_000_000_000_000:  # Unix ms
            return datetime.fromtimestamp(num / 1000.0, tz=timezone.utc).astimezone(default_tz)
        if num > 1_000_000_000:  # Unix s
            return datetime.fromtimestamp(num, tz=timezone.utc).astimezone(default_tz)
        if 20000 <= num <= 80000:  # Excel serial date (1900 epoch)
            base = datetime(1899, 12, 30, tzinfo=default_tz)
            return base + timedelta(days=num)
        if len(combined) == 8:  # YYYYMMDD
            try:
                d = datetime.strptime(combined, '%Y%m%d').date()
                return datetime.combine(d, dt_time(15, 0, 0), tzinfo=default_tz)
            except ValueError:
                pass
        if len(combined) == 14:  # YYYYMMDDHHMMSS
            try:
                return datetime.strptime(combined, '%Y%m%d%H%M%S').replace(tzinfo=default_tz)
            except ValueError:
                pass

    # Normalize Chinese date format like 2026年12月17日 14:30:00
    text = combined.replace('年', '-').replace('月', '-').replace('日', ' ').replace('时', ':').replace('分', ':').replace('秒', '')
    text = re.sub(r'\s+', ' ', text).strip()
    # Strip trailing timezone label words like "CST" / "BJ" / "UTC+8"
    tz_override: ZoneInfo | None = None
    if re.search(r'\b(EST|EDT|ET|US/EASTERN)\b', text, re.IGNORECASE):
        tz_override = ZoneInfo('America/New_York')
        text = re.sub(r'\s*\b(EST|EDT|ET|US/EASTERN)\b', '', text, flags=re.IGNORECASE).strip()
    elif re.search(r'\b(UTC|GMT)\b', text, re.IGNORECASE) and not text.endswith('Z') and '+' not in text[-6:]:
        tz_override = ZoneInfo('UTC')
        text = re.sub(r'\s*\b(UTC|GMT)\b', '', text, flags=re.IGNORECASE).strip()

    # ISO-8601 attempt
    iso_cand = text.replace('/', '-')
    if iso_cand.endswith('Z'):
        iso_cand = iso_cand[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(iso_cand)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz_override or default_tz)
        return dt
    except ValueError:
        pass

    fmts = (
        '%Y-%m-%d %H:%M:%S.%f',
        '%Y-%m-%d %H:%M:%S',
        '%Y-%m-%d %H:%M',
        '%Y-%m-%d',
        '%Y/%m/%d %H:%M:%S',
        '%Y/%m/%d %H:%M',
        '%Y/%m/%d',
        '%m/%d/%Y %H:%M:%S',
        '%m/%d/%Y %H:%M',
        '%m/%d/%Y',
        '%d/%m/%Y %H:%M:%S',
        '%d/%m/%Y',
        '%Y.%m.%d %H:%M:%S',
        '%Y.%m.%d %H:%M',
        '%Y.%m.%d',
    )
    for fmt in fmts:
        try:
            dt = datetime.strptime(text, fmt)
            if fmt in {'%Y-%m-%d', '%Y/%m/%d', '%m/%d/%Y', '%d/%m/%Y', '%Y.%m.%d'}:
                # Date-only records default to 14:30 local time (safely before CN fund 15:00 cutoff)
                dt = dt.replace(hour=14, minute=30, second=0)
            return dt.replace(tzinfo=tz_override or default_tz)
        except ValueError:
            continue
    return None


def _parse_action_type(
    raw_action: Any,
    raw_status: Any,
    raw_qty: Decimal | None,
    default_buy: ActionType,
    default_sell: ActionType,
) -> tuple[ActionType | None, str | None]:
    """Return (action_type, skip_reason). If both None, action could not be recognized."""
    status_text = str(raw_status or '').strip().lower()
    if status_text and any(w in status_text for w in SKIP_STATUS_WORDS):
        return None, f'订单状态为「{raw_status}」，已跳过'

    text = str(raw_action or '').strip()
    low = text.lower()
    if low in {'buy_external', 'buy_cash', 'sell_cash', 'sell_withdraw', 'baseline_correction'}:
        return low, None  # type: ignore[return-value]

    if low and any(w in low for w in SKIP_ACTION_WORDS):
        return None, f'非买卖交易类型「{text}」，已跳过'

    if any(k in low for k in ('baseline', '基线', '建基线', '纠错', '期初')):
        return 'baseline_correction', None

    # Explicit buy/sell qualifiers
    if any(w in low for w in BUY_WORDS) or low == 'b':
        if any(k in low for k in ('现金', 'cash', '余额', '内部')):
            return 'buy_cash', None
        if any(k in low for k in ('外部', 'external', '新资金', '转入')):
            return 'buy_external', None
        return default_buy, None

    if any(w in low for w in SELL_WORDS) or low == 's':
        if any(k in low for k in ('提现', '转出', 'withdraw', 'external')):
            return 'sell_withdraw', None
        if any(k in low for k in ('现金', 'cash', '余额', '转回')):
            return 'sell_cash', None
        return default_sell, None

    # Signed quantity fallback when action column is omitted
    if not low and raw_qty is not None and raw_qty != 0:
        return (default_buy if raw_qty > 0 else default_sell), None

    return None, None


def _decode_text_bytes(blob: bytes) -> str:
    for enc in ('utf-8-sig', 'utf-8', 'gb18030', 'gbk', 'utf-16'):
        try:
            return blob.decode(enc)
        except UnicodeDecodeError:
            continue
    try:
        from charset_normalizer import from_bytes
        best = from_bytes(blob).best()
        if best is not None:
            return str(best)
    except Exception:
        pass
    return blob.decode('utf-8', errors='replace')


def _find_header_row(matrix: list[list[Any]]) -> tuple[int, dict[int, str]]:
    """Scan first 30 rows to locate the true table header row (skips broker banners/metadata)."""
    best_idx = -1
    best_map: dict[int, str] = {}
    best_score = 0
    for idx, row in enumerate(matrix[:30]):
        col_map: dict[int, str] = {}
        seen_canons: set[str] = set()
        for c_idx, cell in enumerate(row):
            canon = _match_header_column(cell)
            if canon and canon not in seen_canons:
                col_map[c_idx] = canon
                seen_canons.add(canon)
        # Prefer headers with core trade fields
        core_hits = sum(
            1 for k in ('symbol', 'action', 'occurred_at', 'trade_date', 'quantity', 'price', 'amount')
            if k in seen_canons
        )
        score = core_hits * 3 + len(seen_canons)
        if core_hits >= 2 and score > best_score:
            best_score = score
            best_idx = idx
            best_map = col_map
    return best_idx, best_map


def _matrix_to_records(matrix: list[list[Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    notes: list[str] = []
    header_idx, col_map = _find_header_row(matrix)
    if header_idx < 0:
        return [], ['未能自动识别表头列，请确认文件包含「代码、买卖方向、交易时间、数量/单价/金额」等列，或下载标准模板。']
    if header_idx > 0:
        notes.append(f'已自动跳过前 {header_idx} 行说明/抬头，从第 {header_idx + 1} 行识别表头。')
    records: list[dict[str, Any]] = []
    for r_idx in range(header_idx + 1, len(matrix)):
        row = matrix[r_idx]
        if not any(cell is not None and str(cell).strip() != '' for cell in row):
            continue
        rec: dict[str, Any] = {'_row_no': r_idx + 1}
        for c_idx, canon in col_map.items():
            if c_idx < len(row):
                rec[canon] = row[c_idx]
        # Skip repeated page headers inside exported tables
        if str(rec.get('symbol') or '').strip() and _match_header_column(rec.get('symbol')) == 'symbol':
            continue
        records.append(rec)
    return records, notes


def _extract_ibkr_activity_csv(text: str, *, default_timezone: str | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract equity/ETF BUY/SELL rows from an IBKR multi-section Activity Statement CSV."""
    from .ingestion.ibkr_csv import parse_ibkr_activity_csv_text

    probe = parse_ibkr_activity_csv_text(text, tz_spec=None)
    meta = probe.get('metadata_summary') if isinstance(probe.get('metadata_summary'), dict) else {}
    hard_blocks = meta.get('extractor_hard_blocks') if isinstance(meta.get('extractor_hard_blocks'), list) else []
    if hard_blocks:
        msg = '；'.join(str(b.get('message') or '') for b in hard_blocks if isinstance(b, dict) and b.get('message'))
        raise HTTPException(422, msg or 'IBKR 账单存在阻断性结构问题，请改用「导入草稿与核对台」核验。')

    tz_hint_iana = meta.get('timezone_hint_iana')
    eff_tz = str(tz_hint_iana or default_timezone or 'America/New_York').strip()
    bundle = parse_ibkr_activity_csv_text(text, tz_spec=eff_tz)
    is_zh = bundle.get('extractor_name') == 'ibkr_activity_csv_zh'
    try:
        tz_obj = ZoneInfo(eff_tz)
    except Exception:
        tz_obj = BJ_TZ

    records: list[dict[str, Any]] = []
    skipped_cashflow_count = 0
    unsupported_count = 0
    rebate_warning_count = 0

    for row in bundle.get('rows') or []:
        role = row.get('role')
        raw_d = row.get('raw_data') if isinstance(row.get('raw_data'), dict) else {}
        line_no = int((row.get('locator') or {}).get('row') or row.get('row_index') or 0)
        if role == 'unresolved' and (raw_d.get('_unsupported_product') or raw_d.get('_trade_unresolved')):
            unsupported_count += 1
            records.append({
                '_row_no': line_no,
                'symbol': str(raw_d.get('symbol') or row.get('symbol') or '').strip(),
                'currency': str(raw_d.get('currency') or row.get('trade_currency') or '').strip().upper(),
                'action': str(raw_d.get('asset_category') or 'unsupported'),
                'occurred_at': str(raw_d.get('occurred_at') or '').strip(),
                'quantity': str(raw_d.get('quantity') or '').strip(),
                'price': str(raw_d.get('price') or '').strip(),
                'amount': str(raw_d.get('proceeds') or '').strip(),
                'note': str(row.get('role_reason') or '暂不支持的 IBKR 产品类别'),
            })
            continue
        if role != 'trade':
            continue
        kind = str(row.get('kind') or '').upper()
        if kind not in {'BUY', 'SELL'}:
            skipped_cashflow_count += 1
            continue

        occ_utc = row.get('occurred_at_utc')
        if isinstance(occ_utc, datetime):
            occ_str = occ_utc.astimezone(tz_obj).isoformat()
        else:
            occ_str = str(row.get('raw_occurred_at') or '').strip()

        asset_cat = str(raw_d.get('asset_category') or '').strip().lower()
        inferred_asset_type = 'etf' if ('etf' in asset_cat or '交易所交易基金' in asset_cat) else 'stock'
        if any('返佣' in str(w) for w in (row.get('warnings') or [])):
            rebate_warning_count += 1

        records.append({
            '_row_no': line_no,
            'symbol': str(row.get('symbol') or '').strip(),
            'currency': str(row.get('trade_currency') or '').strip().upper(),
            'asset_type': inferred_asset_type,
            'action': 'buy' if kind == 'BUY' else 'sell',
            'occurred_at': occ_str,
            'quantity': str(row.get('quantity')) if row.get('quantity') is not None else '',
            'price': str(row.get('price')) if row.get('price') is not None else '',
            'amount': str(row.get('gross_amount')) if row.get('gross_amount') is not None else '',
            'fee': str(row.get('fee')) if (row.get('fee') is not None and not row.get('fee_missing')) else '',
            'external_ref': str(row.get('external_ref') or '').strip(),
            'note': f'IBKR 活动账单（第 {line_no} 行）',
        })

    tz_note = (
        f'已按账单原文时区证据（{eff_tz}）换算成交时间'
        if tz_hint_iana
        else f'未检测到显式时区声明，已按所选时区（{eff_tz}）换算成交时间'
    )
    notes: list[str] = [
        f'识别为 IBKR 官方活动账单多段 CSV（{"中文版" if is_zh else "英文版"}），已提取 {len(records) - unsupported_count} 笔股票/ETF 买卖成交；{tz_note}。',
    ]
    if skipped_cashflow_count > 0:
        notes.append(
            f'检测到 {skipped_cashflow_count} 条非买卖现金流水（存款/取款/股息/代扣税/换汇）；快捷导入仅处理股票/ETF 买卖，如需完整现金账本与余额核平请使用「交易管理 → 导入批次 → 导入草稿与核对台」。'
        )
    if unsupported_count > 0:
        notes.append(f'检测到 {unsupported_count} 条非股票/ETF 产品记录（如期权/期货等），已标红拦截，未套用现货公式。')
    if rebate_warning_count > 0:
        notes.append(f'检测到 {rebate_warning_count} 条正数佣金/返佣记录，未静默按费用支出处理，请人工核对。')
    return records, notes


def _extract_csv_or_text(text: str, *, default_timezone: str | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    from .ingestion.ibkr_csv import is_ibkr_activity_csv_text

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return [], ['文件内容为空。']
    if is_ibkr_activity_csv_text(text):
        return _extract_ibkr_activity_csv(text, default_timezone=default_timezone)
    sample = '\n'.join(lines[:30])
    delimiter = ','
    # Prefer explicit tab if present in multiple lines (Excel copy/paste or TSV)
    if sum(1 for ln in lines[:10] if '\t' in ln) >= 2:
        delimiter = '\t'
    else:
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=',;\t|')
            delimiter = dialect.delimiter
        except csv.Error:
            counts = {',': sample.count(','), '\t': sample.count('\t'), ';': sample.count(';')}
            delimiter = max(counts, key=counts.get)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    matrix = [list(row) for row in reader]
    if len(matrix) > MAX_IMPORT_ROWS + 50:
        raise HTTPException(422, f'单次最多支持导入 {MAX_IMPORT_ROWS} 条交易记录，请分批上传。')
    return _matrix_to_records(matrix)


def _extract_xlsx(blob: bytes) -> tuple[list[dict[str, Any]], list[str]]:
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(blob), read_only=True, data_only=True)
    try:
        notes: list[str] = []
        best_records: list[dict[str, Any]] = []
        best_notes: list[str] = []
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            matrix: list[list[Any]] = []
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx > MAX_IMPORT_ROWS + 50:
                    raise HTTPException(422, f'工作表「{sheet_name}」超过 {MAX_IMPORT_ROWS} 行上限，请分批上传。')
                matrix.append(list(row))
            recs, s_notes = _matrix_to_records(matrix)
            if len(recs) > len(best_records):
                best_records = recs
                best_notes = [f'已从工作表「{sheet_name}」读取 {len(recs)} 行原始记录。'] + s_notes
        if best_records:
            return best_records, best_notes
        return [], notes or ['Excel 文件中未识别到可解析的交易表头，请下载标准模板核对列名。']
    finally:
        wb.close()


def _extract_xls(blob: bytes) -> tuple[list[dict[str, Any]], list[str]]:
    import xlrd
    wb = xlrd.open_workbook(file_contents=blob)
    best_records: list[dict[str, Any]] = []
    best_notes: list[str] = []
    for sheet in wb.sheets():
        if sheet.nrows > MAX_IMPORT_ROWS + 50:
            raise HTTPException(422, f'工作表「{sheet.name}」超过 {MAX_IMPORT_ROWS} 行上限，请分批上传。')
        matrix: list[list[Any]] = []
        for r in range(sheet.nrows):
            row_vals: list[Any] = []
            for c in range(sheet.ncols):
                cell = sheet.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    dt_tuple = xlrd.xldate_as_tuple(cell.value, wb.datemode)
                    row_vals.append(datetime(*dt_tuple))
                else:
                    row_vals.append(cell.value)
            matrix.append(row_vals)
        recs, s_notes = _matrix_to_records(matrix)
        if len(recs) > len(best_records):
            best_records = recs
            best_notes = [f'已从旧版 Excel (.xls) 工作表「{sheet.name}」读取 {len(recs)} 行原始记录。'] + s_notes
    if best_records:
        return best_records, best_notes
    return [], ['未能从 .xls 文件中识别交易表头，请确认内容或另存为 .xlsx/.csv 后重试。']


def _extract_json(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise HTTPException(422, f'JSON 格式解析失败：{exc.msg}（第 {exc.lineno} 行）。')
    raw_list: list[Any] | None = None
    if isinstance(payload, list):
        raw_list = payload
    elif isinstance(payload, dict):
        for key in ('trades', 'items', 'data', 'rows', 'orders', 'records', 'actions'):
            if isinstance(payload.get(key), list):
                raw_list = payload[key]
                break
        if raw_list is None:
            raw_list = [payload]
    if not raw_list:
        return [], ['JSON 文件中未包含交易数组。']
    if len(raw_list) > MAX_IMPORT_ROWS:
        raise HTTPException(422, f'JSON 交易记录超过单批 {MAX_IMPORT_ROWS} 条上限，请分批导入。')
    records: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_list, 1):
        if not isinstance(item, dict):
            continue
        rec: dict[str, Any] = {'_row_no': idx}
        for k, v in item.items():
            canon = _match_header_column(k)
            if canon and canon not in rec:
                rec[canon] = v
        records.append(rec)
    return records, [f'已从 JSON 读取 {len(records)} 条记录。']


def _extract_pdf(blob: bytes, default_currency: str) -> tuple[list[dict[str, Any]], list[str]]:
    import pdfplumber
    from .moomoo_pdf import is_moomoo_english_statement, parse_moomoo_english_statement_pages
    notes: list[str] = []
    with pdfplumber.open(io.BytesIO(blob)) as pdf:
        if len(pdf.pages) > 60:
            raise HTTPException(422, '单次 PDF 最多支持 60 页，请拆分后导入。')
        page_texts = [p.extract_text() or '' for p in pdf.pages if hasattr(p, 'extract_text')]
        if page_texts and is_moomoo_english_statement(page_texts):
            mm = parse_moomoo_english_statement_pages(page_texts, account_currency=default_currency)
            out: list[dict[str, Any]] = []
            for idx, r in enumerate(mm.get('rows') or [], 1):
                ev = r.get('evidence') or {}
                out.append({
                    '_row_no': idx,
                    'symbol': r['symbol'],
                    'currency': r['currency'],
                    'asset_type': 'stock',
                    'market': str(ev.get('market') or 'US'),
                    'action': 'buy' if r['kind'] == 'BUY' else 'sell',
                    'occurred_at': r['occurred_at'],
                    'quantity': r['quantity'],
                    'price': r['price'],
                    'amount': str(ev.get('amount') or ''),
                    'fee': r['fee'],
                    'external_ref': r['source_id'],
                    'note': f"moomoo PDF {ev.get('direction') or r['kind']} (page {ev.get('page')})",
                })
            mm_notes = list(mm.get('notes') or [])
            for ri in mm.get('reconciliation_issues') or []:
                mm_notes.append(f'核对警告：{ri}')
            return out, mm_notes
        okx_records: list[dict[str, Any]] = []
        generic_matrices: list[list[list[Any]]] = []
        for page_no, page in enumerate(pdf.pages, 1):
            tables = page.extract_tables() or []
            for table in tables:
                if not table:
                    continue
                clean = [[''.join((x or '').splitlines()).strip() for x in line] for line in table]
                if not clean:
                    continue
                header = clean[0]
                if '交易账户余额单位' in header and '关联订单id' in header:
                    for line in clean[1:]:
                        if line == header or len(line) != len(header):
                            continue
                        r = dict(zip(header, line))
                        r['_page'] = page_no
                        okx_records.append(r)
                else:
                    generic_matrices.append(clean)

        if okx_records:
            orders: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for r in okx_records:
                if r.get('账单类型') == '币币' and r.get('关联订单id'):
                    orders[r['关联订单id']].append(r)
            out: list[dict[str, Any]] = []
            idx = 0
            for order_id, legs in orders.items():
                if len(legs) != 2:
                    continue
                quote_ccy = default_currency if any(l.get('交易账户余额单位') == default_currency for l in legs) else 'USDT'
                cash = next((l for l in legs if l.get('交易账户余额单位') == quote_ccy), None)
                asset = next((l for l in legs if l.get('交易账户余额单位') != quote_ccy), None)
                if not cash or not asset:
                    continue
                idx += 1
                cash_delta = _parse_decimal(cash.get('交易账户余额变动')) or Decimal(0)
                qty = abs(_parse_decimal(asset.get('数量')) or Decimal(0))
                price = abs(_parse_decimal(asset.get('成交价')) or Decimal(0))
                fee = abs(_parse_decimal(asset.get('手续费')) or Decimal(0))
                out.append({
                    '_row_no': idx,
                    'symbol': asset.get('交易账户余额单位'),
                    'currency': quote_ccy,
                    'asset_type': 'crypto',
                    'market': 'CRYPTO',
                    'action': 'buy' if cash_delta < 0 else 'sell',
                    'occurred_at': str(asset.get('时间') or '').strip(),
                    'quantity': str(qty),
                    'price': str(price),
                    'amount': str((qty * price).quantize(Decimal('0.00000001'))),
                    'fee': str(fee),
                    'external_ref': order_id,
                    'note': f'OKX PDF 订单 {order_id}',
                })
            notes.append(f'识别为 OKX 统一交易 PDF 账单，已合并 {len(out)} 笔币币买卖订单（已自动忽略划转行）。')
            return out, notes

        # Generic PDF trade table extraction across pages
        all_records: list[dict[str, Any]] = []
        active_col_map: dict[int, str] | None = None
        row_counter = 0
        for matrix in generic_matrices:
            h_idx, c_map = _find_header_row(matrix)
            if h_idx >= 0:
                active_col_map = c_map
                data_rows = matrix[h_idx + 1:]
            elif active_col_map is not None:
                data_rows = matrix
            else:
                continue
            for line in data_rows:
                if not any(cell for cell in line):
                    continue
                row_counter += 1
                rec: dict[str, Any] = {'_row_no': row_counter}
                for c_idx, canon in active_col_map.items():
                    if c_idx < len(line):
                        rec[canon] = line[c_idx]
                if str(rec.get('symbol') or '').strip() and _match_header_column(rec.get('symbol')) == 'symbol':
                    continue
                all_records.append(rec)
        if all_records:
            notes.append(f'已从 PDF 表格提取 {len(all_records)} 行交易记录，请在下方核对时间、币种与方向。')
            return all_records, notes
        return [], ['未能从该 PDF 中识别出结构化交易表格（扫描版图片 PDF 暂不支持自动 OCR），建议导出 CSV / Excel 格式上传。']


def _build_fingerprint(
    symbol: str,
    currency: str,
    action_type: str,
    occurred_at: datetime,
    quantity: Decimal,
    price: Decimal,
    amount: Decimal,
    external_ref: str = '',
) -> str:
    if external_ref.strip():
        raw = f'ref|{symbol.upper()}|{currency.upper()}|{action_type}|{external_ref.strip()}'
    else:
        ts_min = occurred_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M')
        raw = (
            f'fp|{symbol.upper()}|{currency.upper()}|{action_type}|{ts_min}|'
            f'{quantity.normalize():f}|{price.normalize():f}|{amount.normalize():f}'
        )
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:20]


def _load_holding_lookup(session) -> tuple[dict[tuple[str, str], list[ManualSnapshot]], dict[str, list[ManualSnapshot]], dict[str, str]]:
    """Build lookups for existing manual holdings so imported rows inherit account_id & instrument metadata."""
    snaps = latest_snapshots(session)
    acct_currencies: dict[str, str] = {}
    for acct in session.query(Account).all():
        acct_currencies[acct.id] = str(acct.currency or '').upper()

    by_cur_sym: dict[tuple[str, str], list[ManualSnapshot]] = defaultdict(list)
    by_sym: dict[str, list[ManualSnapshot]] = defaultdict(list)
    for (aid, sym), snap in snaps.items():
        if snap.archived:
            continue
        cur = parse_unassigned_currency(aid) or acct_currencies.get(aid, '')
        if cur:
            by_cur_sym[(cur, sym.upper())].append(snap)
        by_sym[sym.upper()].append(snap)
    return by_cur_sym, by_sym, acct_currencies


def _existing_fingerprints(session, owner: str) -> set[str]:
    fps: set[str] = set()
    for act in load_position_actions(session, owner):
        if act.get('reverted'):
            continue
        if act.get('fingerprint'):
            fps.add(str(act['fingerprint']))
        try:
            occ = datetime.fromisoformat(str(act.get('occurred_at')))
            q = _parse_decimal(act.get('quantity')) or Decimal(0)
            p = _parse_decimal(act.get('price')) or Decimal(0)
            a = _parse_decimal(act.get('amount')) or Decimal(0)
            fps.add(_build_fingerprint(
                str(act.get('symbol') or ''),
                str(act.get('currency') or ''),
                str(act.get('action_type') or ''),
                occ, q, p, a,
                str(act.get('external_ref') or ''),
            ))
            # Also add content-based fingerprint even when external_ref was set
            if act.get('external_ref'):
                fps.add(_build_fingerprint(
                    str(act.get('symbol') or ''),
                    str(act.get('currency') or ''),
                    str(act.get('action_type') or ''),
                    occ, q, p, a, '',
                ))
        except Exception:
            continue
    return fps


def _normalize_preview_rows(
    session,
    owner: str,
    raw_records: list[dict[str, Any]],
    *,
    default_currency: str,
    default_buy_action: ActionType,
    default_sell_action: ActionType,
    default_tz: ZoneInfo,
    target_symbol: str | None = None,
    target_account_id: str | None = None,
    target_currency: str | None = None,
    target_asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] | None = None,
    target_market: str | None = None,
    target_market_symbol: str | None = None,
) -> list[dict[str, Any]]:
    by_cur_sym, by_sym, acct_currencies = _load_holding_lookup(session)
    existing_fps = _existing_fingerprints(session, owner)
    seen_in_file: set[str] = set()
    rows: list[dict[str, Any]] = []

    for idx, rec in enumerate(raw_records, 1):
        row_no = int(rec.get('_row_no') or idx)
        issues: list[str] = []
        warnings: list[str] = []

        raw_sym = str(rec.get('symbol') or '').strip()
        if not raw_sym and target_symbol:
            raw_sym = target_symbol.strip()

        raw_cur = _parse_currency(rec.get('currency'))
        raw_mkt = _parse_market(rec.get('market'))
        raw_type = _parse_asset_type(rec.get('asset_type'))

        sym, inferred_cur, inferred_mkt, inferred_type, inferred_msym = _infer_symbol_and_market(
            raw_sym, raw_cur, raw_mkt, raw_type,
        )

        # Resolve quantity / price / amount / fee first (also helps signed-qty action inference)
        raw_qty = _parse_decimal(rec.get('quantity'))
        raw_price = _parse_decimal(rec.get('price'))
        raw_amount = _parse_decimal(rec.get('amount'))
        raw_fee = _parse_decimal(rec.get('fee'))
        fee_missing = raw_fee is None
        fee = abs(raw_fee) if raw_fee is not None else None

        action_type, skip_reason = _parse_action_type(
            rec.get('action'),
            rec.get('status'),
            raw_qty,
            default_buy_action,
            default_sell_action,
        )
        if skip_reason:
            rows.append({
                'row_no': row_no,
                'selected': False,
                'status': 'skipped',
                'symbol': sym or raw_sym,
                'currency': inferred_cur or target_currency or default_currency,
                'asset_type': inferred_type,
                'market': inferred_mkt,
                'market_symbol': inferred_msym,
                'account_id': None,
                'asset_key': '',
                'action_type': None,
                'occurred_at': None,
                'quantity': decimal_text(abs(raw_qty)) if raw_qty is not None else None,
                'price': decimal_text(abs(raw_price)) if raw_price is not None else None,
                'amount': decimal_text(abs(raw_amount)) if raw_amount is not None else None,
                'fee': decimal_text(fee) if fee is not None else None,
                'fee_missing': fee_missing,
                'note': str(rec.get('note') or '').strip(),
                'external_ref': str(rec.get('external_ref') or '').strip(),
                'matched_holding': None,
                'fingerprint': None,
                'issues': [],
                'warnings': [skip_reason],
            })
            continue

        if not sym or not re.fullmatch(r'[A-Z0-9._:/-]{1,40}', sym):
            issues.append('缺少有效标的代码')

        if action_type is None:
            issues.append(f'无法识别买卖方向（原值：{rec.get("action") or "空"}）')

        # M1a shared canonical time parsing: NEVER fabricate 15:00 on date-only, NEVER rewrite explicit Z/±HH:MM!
        from .ingestion.time_fee import parse_canonical_timestamp as _parse_canon_ts
        ts_meta = _parse_canon_ts(
            rec.get('occurred_at'),
            raw_date=rec.get('trade_date'),
            raw_clock=rec.get('trade_clock'),
            tz_spec=getattr(default_tz, 'key', None) or str(default_tz),
        )
        occurred_dt: datetime | None = None
        if ts_meta['dst_issue']:
            issues.append(f'时间异常（{ts_meta["dst_issue"]}：{ts_meta["raw_occurred_at"]}）')
        elif ts_meta['time_precision'] == 'date':
            issues.append(f'仅有日期（{ts_meta["raw_occurred_at"]}），系统不编造 15:00；请补充具体时刻与时区后再入账')
        elif ts_meta['occurred_at_utc'] is not None:
            occurred_dt = ts_meta['occurred_at_utc'].astimezone(BJ_TZ)
        else:
            issues.append('无法识别交易时间')
        if fee_missing:
            warnings.append('费用缺失（未视作 0，请核对是否明确为零或补填）')

        qty_abs = abs(raw_qty) if raw_qty is not None and raw_qty != 0 else None
        price_abs = abs(raw_price) if raw_price is not None and raw_price > 0 else None
        amount_abs = abs(raw_amount) if raw_amount is not None and raw_amount != 0 else None

        resolved_qty: Decimal | None = qty_abs
        resolved_price: Decimal | None = price_abs
        resolved_amount: Decimal | None = amount_abs
        if qty_abs is not None or price_abs is not None or amount_abs is not None:
            try:
                resolved_qty, resolved_price, resolved_amount = _resolve_trade_triple(qty_abs, price_abs, amount_abs)
            except HTTPException:
                issues.append('数量、成交单价、成交金额至少需填两项有效正数')
        else:
            issues.append('缺少数量、成交单价与成交金额')

        # Match existing holding to inherit account_id / currency / market / asset_type
        matched_snap: ManualSnapshot | None = None
        if target_account_id and target_symbol and sym == target_symbol.upper():
            for cand in by_sym.get(sym, []):
                if cand.account_id == target_account_id:
                    matched_snap = cand
                    break

        cur = inferred_cur
        if matched_snap is None and sym:
            if cur and len(by_cur_sym.get((cur, sym), [])) == 1:
                matched_snap = by_cur_sym[(cur, sym)][0]
            elif cur and len(by_cur_sym.get((cur, sym), [])) > 1:
                # Narrow by market or asset_type
                narrowed = [
                    s for s in by_cur_sym[(cur, sym)]
                    if (inferred_mkt and s.market == inferred_mkt)
                    or (inferred_type != 'other' and s.asset_type == inferred_type)
                ]
                if len(narrowed) == 1:
                    matched_snap = narrowed[0]
            elif not cur and len(by_sym.get(sym, [])) == 1:
                matched_snap = by_sym[sym][0]

        if matched_snap is not None:
            snap_cur = parse_unassigned_currency(matched_snap.account_id) or acct_currencies.get(matched_snap.account_id, '')
            cur = cur or snap_cur or target_currency or default_currency
            eff_type = matched_snap.asset_type if inferred_type == 'other' else inferred_type
            eff_mkt = inferred_mkt or matched_snap.market or ''
            eff_msym = inferred_msym or str(rec.get('market_symbol') or '').strip().upper() or matched_snap.market_symbol or ''
            account_id = matched_snap.account_id
            matched_label = f'已匹配现有持仓（{matched_snap.symbol} · {cur}，当前数量 {decimal_text(matched_snap.quantity) if matched_snap.quantity is not None else "未填"}）'
        else:
            cur = cur or target_currency or default_currency
            eff_type = target_asset_type if (target_asset_type and inferred_type == 'other' and target_symbol and sym == target_symbol.upper()) else inferred_type
            eff_mkt = inferred_mkt or (target_market or '' if (target_symbol and sym == target_symbol.upper()) else '')
            eff_msym = inferred_msym or str(rec.get('market_symbol') or '').strip().upper() or (target_market_symbol or '' if (target_symbol and sym == target_symbol.upper()) else '')
            account_id = target_account_id if (target_account_id and target_symbol and sym == target_symbol.upper()) else None
            matched_label = '将自动归入未指定来源持仓（新标的自动建仓）'

        if not cur or not re.fullmatch(r'[A-Z]{2,10}', cur):
            issues.append('币种格式不正确')

        # Build canonical asset_key hint
        if eff_type in {'stock', 'etf'} and eff_mkt and cur and sym:
            asset_key = f'stock:{eff_mkt}:{cur}:{sym}'
        elif eff_type == 'fund' and eff_mkt and cur and sym:
            asset_key = f'fund:{eff_mkt}:{cur}:{sym}'
        elif eff_type == 'crypto' and cur and sym:
            asset_key = f'crypto:CRYPTO:{cur}:{sym}'
        else:
            asset_key = ''

        ext_ref = str(rec.get('external_ref') or '').strip()
        note = str(rec.get('note') or '').strip()
        if not note and rec.get('name'):
            note = str(rec.get('name')).strip()[:120]

        # M1a canonical duplicate check:
        # - With reliable `external_ref`: exact match strictly on ref+symbol+currency+action (different refs in same minute BOTH kept!).
        # - Without `external_ref`: suspected hint ONLY (NEVER auto-skip / auto-merge on minute + equal amount!).
        fp: str | None = None
        is_duplicate = False
        suspected_duplicate = False
        if not issues and occurred_dt and action_type and resolved_qty is not None and resolved_price is not None and resolved_amount is not None:
            fp = _build_fingerprint(sym, cur, action_type, occurred_dt, resolved_qty, resolved_price, resolved_amount, ext_ref)
            if ext_ref.strip():
                if fp in existing_fps:
                    is_duplicate = True
                    warnings.append('外部编号与已有仓位变动流水重复（默认不勾选，可手动核对）')
                elif fp in seen_in_file:
                    is_duplicate = True
                    warnings.append('与本文件内上方记录外部编号重复（默认不勾选）')
                else:
                    seen_in_file.add(fp)
            else:
                if fp in existing_fps or fp in seen_in_file:
                    suspected_duplicate = True
                    warnings.append('缺少可靠成交号，检测到同分钟同金额疑似重复（仅提示，未自动合并或跳过）')
                seen_in_file.add(fp)

        if eff_mkt == 'FUND_CN' and occurred_dt is not None:
            nav_d = compute_fund_cn_nav_date(occurred_dt)
            warnings.append(f'场外基金 15:00 截点：净值归属交易日 {nav_d.isoformat()}')

        if issues:
            row_status = 'error'
            selected = False
        elif is_duplicate:
            row_status = 'duplicate'
            selected = False
        elif warnings:
            row_status = 'warning'
            selected = True
        else:
            row_status = 'ready'
            selected = True

        rows.append({
            'row_no': row_no,
            'selected': selected,
            'status': row_status,
            'symbol': sym,
            'currency': cur,
            'asset_type': eff_type,
            'market': eff_mkt,
            'market_symbol': eff_msym,
            'account_id': account_id,
            'asset_key': asset_key,
            'action_type': action_type or default_buy_action,
            'occurred_at': occurred_dt.astimezone(BJ_TZ).isoformat() if occurred_dt else None,
            'raw_occurred_at': ts_meta['raw_occurred_at'],
            'has_explicit_tz': ts_meta['has_explicit_tz'],
            'time_precision': ts_meta['time_precision'],
            'quantity': decimal_text(resolved_qty) if resolved_qty is not None else None,
            'price': decimal_text(resolved_price) if resolved_price is not None else None,
            'amount': decimal_text(resolved_amount) if resolved_amount is not None else None,
            'fee': decimal_text(fee) if fee is not None else None,
            'fee_missing': fee_missing,
            'suspected_duplicate': suspected_duplicate,
            'note': note[:300],
            'external_ref': ext_ref[:120],
            'matched_holding': matched_label,
            'fingerprint': fp,
            'issues': issues,
            'warnings': warnings,
        })

    return rows


def parse_trade_upload(
    session,
    owner: str,
    *,
    file_name: str,
    blob: bytes,
    default_currency: str = 'CNY',
    default_buy_action: ActionType = 'buy_external',
    default_sell_action: ActionType = 'sell_cash',
    default_timezone: str = 'Asia/Shanghai',
    target_symbol: str | None = None,
    target_account_id: str | None = None,
    target_currency: str | None = None,
    target_asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other'] | None = None,
    target_market: str | None = None,
    target_market_symbol: str | None = None,
) -> dict[str, Any]:
    if len(blob) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, '文件大小超过 15MB 上限，请拆分后上传。')
    if not blob:
        raise HTTPException(422, '上传的文件内容为空。')

    suffix = Path(file_name or 'paste.tsv').suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            422,
            f'暂不支持 {suffix or "无后缀"} 格式。支持 CSV、TSV、TXT、Excel (.xlsx/.xls)、JSON、PDF。',
        )

    try:
        tz = ZoneInfo(default_timezone)
    except Exception:
        tz = BJ_TZ

    def_cur = (_parse_currency(default_currency) or 'CNY').upper()

    if suffix in {'.csv', '.tsv', '.txt'}:
        from .ingestion.ibkr_csv import is_ibkr_activity_csv_text

        text = _decode_text_bytes(blob)
        is_ibkr_csv = is_ibkr_activity_csv_text(text)
        raw_records, notes = _extract_csv_or_text(text, default_timezone=default_timezone)
        fmt = 'IBKR_CSV' if is_ibkr_csv else suffix.lstrip('.').upper()
    elif suffix == '.xlsx':
        raw_records, notes = _extract_xlsx(blob)
        fmt = 'XLSX'
    elif suffix == '.xls':
        raw_records, notes = _extract_xls(blob)
        fmt = 'XLS'
    elif suffix == '.json':
        text = _decode_text_bytes(blob)
        raw_records, notes = _extract_json(text)
        fmt = 'JSON'
    elif suffix == '.pdf':
        raw_records, notes = _extract_pdf(blob, def_cur)
        fmt = 'PDF'
    else:
        raise HTTPException(422, '不支持的文件格式。')

    rows = _normalize_preview_rows(
        session,
        owner,
        raw_records,
        default_currency=def_cur,
        default_buy_action=default_buy_action,
        default_sell_action=default_sell_action,
        default_tz=tz,
        target_symbol=target_symbol,
        target_account_id=target_account_id,
        target_currency=target_currency,
        target_asset_type=target_asset_type,
        target_market=target_market,
        target_market_symbol=target_market_symbol,
    )

    summary = {
        'total': len(rows),
        'ready': sum(1 for r in rows if r['status'] == 'ready'),
        'warning': sum(1 for r in rows if r['status'] == 'warning'),
        'duplicate': sum(1 for r in rows if r['status'] == 'duplicate'),
        'error': sum(1 for r in rows if r['status'] == 'error'),
        'skipped': sum(1 for r in rows if r['status'] == 'skipped'),
        'selected': sum(1 for r in rows if r['selected']),
    }
    return {
        'file_name': file_name,
        'detected_format': fmt,
        'notes': notes,
        'summary': summary,
        'rows': rows,
    }


class ImportCommitRow(BaseModel):
    row_no: int = 1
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
    fee: Nonnegative | None = None
    fee_missing: bool = False
    note: str = Field(default='', max_length=300)
    external_ref: str = Field(default='', max_length=120)


class ImportCommitRequest(BaseModel):
    file_name: str = Field(default='', max_length=200)
    apply_to_holdings: bool = True
    items: list[ImportCommitRow] = Field(min_length=1, max_length=MAX_IMPORT_ROWS)


def commit_imported_actions(session, owner: str, body: ImportCommitRequest) -> dict[str, Any]:
    """Commit imported trade rows atomically in chronological order."""
    batch_id = uid()
    ordered = sorted(
        enumerate(body.items),
        key=lambda pair: (pair[1].occurred_at.astimezone(timezone.utc), pair[1].row_no, pair[0]),
    )

    committed: list[dict[str, Any]] = []
    affected_dates: set[str] = set()
    affected_symbols: set[str] = set()

    for _, row in ordered:
        qty, price, amount = _resolve_trade_triple(row.quantity, row.price, row.amount)
        fp = _build_fingerprint(
            row.symbol, row.currency, row.action_type, row.occurred_at, qty, price, amount, row.external_ref,
        )
        note_text = row.note.strip()
        if body.file_name and not note_text:
            note_text = f'导入自 {body.file_name[:80]}'

        if body.apply_to_holdings:
            if row.fee is None or row.fee_missing:
                raise HTTPException(
                    422,
                    f'第 {row.row_no} 行（{row.symbol}）：费用缺失（未视作 0），请先补填费用或明确填 0。',
                )
            action_input = PositionActionInput(
                account_id=row.account_id,
                asset_key=row.asset_key,
                currency=row.currency,
                symbol=row.symbol,
                asset_type=row.asset_type,
                market=row.market,
                market_symbol=row.market_symbol,
                action_type=row.action_type,
                occurred_at=row.occurred_at,
                quantity=qty,
                price=price,
                amount=amount,
                fee=row.fee,
                note=note_text[:300],
            )
            try:
                doc = record_position_action(
                    session,
                    owner,
                    action_input,
                    extra_meta={
                        'import_batch_id': batch_id,
                        'import_file_name': body.file_name[:200],
                        'external_ref': row.external_ref,
                        'fingerprint': fp,
                        'record_only': False,
                    },
                )
            except HTTPException as exc:
                raise HTTPException(
                    exc.status_code,
                    f'第 {row.row_no} 行（{row.symbol}）：{exc.detail}',
                )
        else:
            # Record-only historical backfill: write flow/quantity-delta log without mutating current holdings/cash
            cur = row.currency.upper()
            sym = row.symbol.upper()
            mkt = (row.market or '').strip().upper()
            msym = (row.market_symbol or '').strip().upper()
            fee_missing = bool(row.fee is None or row.fee_missing)
            fee = None if fee_missing else row.fee
            target_account_id = row.account_id
            if not target_account_id:
                snaps = latest_snapshots(session)
                cands = [
                    s for (aid, s_sym), s in snaps.items()
                    if s_sym == sym and not s.archived and (aid.startswith(f'unassigned:{cur}') or s.market == mkt)
                ]
                if len(cands) == 1:
                    target_account_id = cands[0].account_id
                else:
                    disc = source_free_discriminator(row.asset_type, mkt, msym, sym, cur)
                    target_account_id = unassigned_account_id(cur, disc)

            if fee_missing:
                ext_flow: Decimal | None = None
            else:
                ext_flow = Decimal(0)
                if row.action_type == 'buy_external':
                    ext_flow = amount + fee
                elif row.action_type == 'sell_withdraw':
                    ext_flow = -max(Decimal(0), amount - fee)

            nav_date_str = compute_fund_cn_nav_date(row.occurred_at).isoformat() if mkt == 'FUND_CN' else None
            doc = {
                'id': uid(),
                'account_id': target_account_id,
                'asset_key': row.asset_key,
                'currency': cur,
                'symbol': sym,
                'asset_type': row.asset_type,
                'market': mkt,
                'market_symbol': msym,
                'action_type': row.action_type,
                'occurred_at': row.occurred_at.astimezone(BJ_TZ).isoformat(),
                'nav_date': nav_date_str,
                'quantity': decimal_text(qty),
                'price': decimal_text(price),
                'amount': decimal_text(amount),
                'fee': decimal_text(fee) if fee is not None else None,
                'fee_missing': fee_missing,
                'cash_delta': '0',
                'external_flow': decimal_text(ext_flow) if ext_flow is not None else None,
                'external_flow_incomplete': fee_missing,
                'realized_pnl': None,
                'prev_snapshot_id': None,
                'snapshot_id': None,
                'prev_state': None,
                'new_state': None,
                'dca_plan_id': None,
                'dca_execution_id': None,
                'is_estimated_fill': False,
                'note': note_text[:300],
                'reverted': False,
                'record_only': True,
                'import_batch_id': batch_id,
                'import_file_name': body.file_name[:200],
                'external_ref': row.external_ref,
                'fingerprint': fp,
                'created_at': now().isoformat(),
            }
            actions = load_position_actions(session, owner)
            actions.append(doc)
            save_position_actions(session, owner, actions)

        committed.append(doc)
        affected_dates.add(row.occurred_at.astimezone(BJ_TZ).date().isoformat())
        affected_symbols.add(row.symbol.upper())

    return {
        'ok': True,
        'batch_id': batch_id,
        'imported': len(committed),
        'apply_to_holdings': body.apply_to_holdings,
        'affected_dates': sorted(affected_dates),
        'affected_symbols': sorted(affected_symbols),
        'actions': committed,
    }


def _generate_template_bytes(fmt: str) -> tuple[bytes, str, str]:
    headers = ['交易时间', '标的代码', '变动类型', '数量', '成交单价', '成交金额', '手续费', '币种', '品种', '市场', '备注', '订单号']
    sample_rows = [
        ['2026-12-16 22:35:00', 'AMZN', '加仓（外部资金）', '0.5', '250.20', '125.10', '0.50', 'USD', 'stock', 'US', '分批加仓示例', 'ORD-20261216-001'],
        ['2026-12-17 14:20:00', '007466', '申购', '595.84', '1.6783', '1000.00', '1.50', 'CNY', 'fund', 'FUND_CN', '15点前场外基金申购', 'ORD-20261217-002'],
        ['2026-12-17 16:10:00', 'SOL-USDT', '卖出转回现金', '0.2', '56.00', '11.20', '0.01', 'USDT', 'crypto', 'CRYPTO', '部分止盈示例', 'ORD-20261217-003'],
    ]
    fmt_l = fmt.lower()
    if fmt_l == 'csv':
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(headers)
        writer.writerows(sample_rows)
        return buf.getvalue().encode('utf-8-sig'), 'text/csv; charset=utf-8', 'trade_import_template.csv'
    if fmt_l == 'xlsx':
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = '交易记录模板'
        ws.append(headers)
        for r in sample_rows:
            ws.append(r)
        out = io.BytesIO()
        wb.save(out)
        return out.getvalue(), 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'trade_import_template.xlsx'
    if fmt_l == 'json':
        keys = ['occurred_at', 'symbol', 'action_type', 'quantity', 'price', 'amount', 'fee', 'currency', 'asset_type', 'market', 'note', 'external_ref']
        action_codes = ['buy_external', 'buy_external', 'sell_cash']
        items = []
        for idx, r in enumerate(sample_rows):
            obj = dict(zip(keys, r))
            obj['action_type'] = action_codes[idx]
            items.append(obj)
        payload = json.dumps({'trades': items}, ensure_ascii=False, indent=2).encode('utf-8')
        return payload, 'application/json; charset=utf-8', 'trade_import_template.json'
    raise HTTPException(422, '模板格式仅支持 csv、xlsx、json。')


@router.get('/api/position-actions/import/template')
def api_download_trade_import_template(fmt: str = Query(default='csv')):
    require_active_owner()
    data, media_type, filename = _generate_template_bytes(fmt)
    return Response(
        content=data,
        media_type=media_type,
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@router.post('/api/position-actions/import/preview')
async def api_preview_trade_import(
    file: UploadFile | None = File(default=None),
    pasted_text: str | None = Form(default=None),
    default_currency: str = Form(default='CNY'),
    default_buy_action: ActionType = Form(default='buy_external'),
    default_sell_action: ActionType = Form(default='sell_cash'),
    default_timezone: str = Form(default='Asia/Shanghai'),
    target_symbol: str | None = Form(default=None),
    target_account_id: str | None = Form(default=None),
    target_currency: str | None = Form(default=None),
    target_asset_type: str | None = Form(default=None),
    target_market: str | None = Form(default=None),
    target_market_symbol: str | None = Form(default=None),
):
    owner = require_active_owner()
    if file is not None:
        blob = await file.read()
        file_name = file.filename or 'trades.csv'
    elif pasted_text and pasted_text.strip():
        blob = pasted_text.encode('utf-8')
        file_name = 'pasted_trades.tsv'
    else:
        raise HTTPException(422, '请上传交易记录文件或粘贴交易表格内容。')

    parsed_type = _parse_asset_type(target_asset_type)
    with Session() as s:
        result = parse_trade_upload(
            s,
            owner,
            file_name=file_name,
            blob=blob,
            default_currency=default_currency,
            default_buy_action=default_buy_action,
            default_sell_action=default_sell_action,
            default_timezone=default_timezone,
            target_symbol=target_symbol,
            target_account_id=target_account_id,
            target_currency=target_currency,
            target_asset_type=parsed_type,
            target_market=target_market,
            target_market_symbol=target_market_symbol,
        )
    return result


@router.post('/api/position-actions/import/commit')
def api_commit_trade_import(body: ImportCommitRequest):
    owner = require_active_owner()
    with Session.begin() as s:
        res = commit_imported_actions(s, owner, body)
    return res
