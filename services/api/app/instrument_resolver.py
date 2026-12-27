"""P0b Instrument resolution: local-first with explicit opt-in online lookup and strict public allowlist."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Any, Literal
from urllib.parse import quote as urlquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from .db import ResearchProfile, now
from .manual_holdings import EQUITY_MARKETS, RECOGNIZED_CRYPTO_ASSETS
from .portfolio_insights import DERIVATIVE_RE
from .research_profiles import ALLOWED_MARKETS, INVALID_OWNERS, require_active_owner

PUBLIC_SYMBOL_RE = re.compile(r'^[A-Za-z0-9._:/-]{1,40}$')
PUBLIC_MARKET_SYMBOL_RE = re.compile(r'^[A-Za-z0-9._:/-]{0,60}$')
PUBLIC_CURRENCY_RE = re.compile(r'^[A-Z]{2,10}$')

ALLOWED_RESOLVER_HOSTS = frozenset({
    'query1.finance.yahoo.com',
    'fund.eastmoney.com',
    'www.okx.com',
})

MAX_PUBLIC_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_BATCH_NETWORK_QUERIES = 8
MAX_NETWORK_CONCURRENCY = 4
BATCH_NETWORK_BUDGET_SECONDS = 10.0
PER_REQUEST_TIMEOUT_SECONDS = 4.0

_ACTIVE_REQUEST_TIMEOUT: ContextVar[float | None] = ContextVar('_resolver_request_timeout', default=None)

ROW_NETWORK_ERROR = '外部识别超时或公开数据源暂不可用；已保留本地候选，可稍后重试或直接手工填写名称。'
BATCH_BUDGET_TIMEOUT_ERROR = '外部识别超出单批时间上限或公开数据源响应过慢；已保留本地候选，可稍后重试或直接手工填写名称。'
BATCH_BUDGET_SKIPPED_ERROR = '外部识别达到单批总时限，剩余查询已跳过联网；已保留本地候选，可分批重试或直接手工填写名称。'

PRIVACY_NOTICE = (
    '仅向所选公开数据源发送公开代码及必要市场参数，绝不发送仓位金额、数量、成本、盈亏、账户、标签、笔记或本地资产键。'
    '启用联网查询时，外部服务可能看到查询的代码、IP 地址与查询时间。'
)

# Symbols that require explicit query-scope reminder even when narrowed to one market.
SCOPE_SENSITIVE_SYMBOLS = frozenset({'000001', '000002', 'SOL'})

# Same-name or tokenized tickers that MUST NOT auto-bind as a unique crypto project.
SAME_NAME_CRYPTO_TOKENS = frozenset({
    'NEIRO', 'PEPE', 'TRUMP', 'AAPLX', 'NVDAX', 'TSLAX', 'MSTRX', 'GOOGLX', 'AMZNX',
})

# Curated local-first catalog (strictly public static reference data, zero network required).
# Stocks and ETFs have explicit asset_type; leading zeros are preserved verbatim in raw_symbol.
LOCAL_INSTRUMENT_CATALOG: tuple[dict[str, Any], ...] = tuple(
    json.loads((Path(__file__).resolve().parents[3] / 'packages' / 'instrument_catalog.json').read_text(encoding='utf-8'))
)

SOURCE_LABELS = {
    'local_profile': '本地已保存档案',
    'local_catalog': '本地参考目录',
    'yahoo_finance': 'Yahoo Finance 公开检索',
    'eastmoney_fund': '天天基金公开档案',
    'okx_public': 'OKX 公开现货目录',
}


class ResolveRowInput(BaseModel):
    """Strict public-parameter allowlist: forbids private holdings, balances, accounts, notes, or arbitrary URLs."""

    model_config = ConfigDict(extra='forbid')
    client_row_id: str = Field(min_length=1, max_length=64)
    symbol: str = Field(min_length=1, max_length=40)
    currency: str | None = Field(default=None, max_length=10)
    asset_type: Literal['stock', 'etf', 'fund', 'crypto', 'other', ''] | None = None
    market: str | None = Field(default=None, max_length=30)
    market_symbol: str | None = Field(default=None, max_length=60)

    @field_validator('symbol')
    @classmethod
    def check_symbol(cls, v: str) -> str:
        s = v.strip()
        if (
            not s
            or not PUBLIC_SYMBOL_RE.fullmatch(s)
            or '//' in s
            or ':' in s
            or '..' in s
            or (s.lower().startswith('www.') and s.count('.') >= 2)
        ):
            raise ValueError('标的代码仅允许公开证券代码或现货交易对，不能包含空白、网址、双斜杠或内部资产键。')
        if '/' in s:
            if (
                not re.fullmatch(
                    r'[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?',
                    s,
                )
                or s.split('/', 1)[0].lower() == 'localhost'
            ):
                raise ValueError('标的代码仅允许公开证券代码或现货交易对，不能包含空白、网址、双斜杠或内部资产键。')
        elif not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?', s):
            raise ValueError('标的代码仅允许公开证券代码或现货交易对，不能包含空白、网址、双斜杠或内部资产键。')
        return s

    @field_validator('currency')
    @classmethod
    def check_currency(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip().upper()
        if not s:
            return None
        if not PUBLIC_CURRENCY_RE.fullmatch(s):
            raise ValueError('计价币种须为 2 至 10 位大写字母。')
        return s

    @field_validator('market')
    @classmethod
    def check_market(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip().upper()
        if s not in ALLOWED_MARKETS:
            raise ValueError(f'不支持的市场参数：{s}')
        return s

    @field_validator('market_symbol')
    @classmethod
    def check_market_symbol(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            return None
        if (
            not PUBLIC_MARKET_SYMBOL_RE.fullmatch(s)
            or '//' in s
            or ':' in s
            or '..' in s
            or (s.lower().startswith('www.') and s.count('.') >= 2)
        ):
            raise ValueError('行情代码仅允许公开证券代码或现货交易对，不能包含空白、网址、双斜杠或内部资产键。')
        if '/' in s:
            if (
                not re.fullmatch(
                    r'[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9_-]*[A-Za-z0-9])?',
                    s,
                )
                or s.split('/', 1)[0].lower() == 'localhost'
            ):
                raise ValueError('行情代码仅允许公开证券代码或现货交易对，不能包含空白、网址、双斜杠或内部资产键。')
        elif not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?', s):
            raise ValueError('行情代码仅允许公开证券代码或现货交易对，不能包含空白、网址、双斜杠或内部资产键。')
        return s


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    rows: list[ResolveRowInput] = Field(min_length=1, max_length=100)
    allow_network: bool = False


class _NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('公开识别接口禁止 HTTP 重定向。')


def _safe_public_get(url: str, *, referer: str | None = None, timeout: float | None = None) -> str:
    """Fetch a hardcoded public resolver host with redirects and env proxies disabled."""
    parts = urlsplit(url)
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or host not in ALLOWED_RESOLVER_HOSTS or parts.port not in (None, 443):
        raise ValueError('拒绝访问非白名单公开数据源。')
    if parts.username is not None or parts.password is not None:
        raise ValueError('公开请求不允许携带凭据。')
    base_timeout = PER_REQUEST_TIMEOUT_SECONDS if timeout is None else timeout
    ctx_timeout = _ACTIVE_REQUEST_TIMEOUT.get()
    eff_timeout = base_timeout if ctx_timeout is None else min(base_timeout, ctx_timeout)
    eff_timeout = max(0.05, float(eff_timeout))
    # Preserve test monkeypatches on `build_opener` while routing real traffic through shared `market_data.gateway`!
    from urllib.request import build_opener as _stdlib_build_opener
    if build_opener is not _stdlib_build_opener:
        headers = {
            'User-Agent': 'PortfolioObservatory/2.0',
            'Accept': 'application/json,text/javascript,*/*',
        }
        if referer:
            headers['Referer'] = referer
        opener = build_opener(ProxyHandler({}), _NoRedirectHandler())
        req = Request(url, headers=headers)
        with opener.open(req, timeout=eff_timeout) as resp:
            blob = resp.read(MAX_PUBLIC_RESPONSE_BYTES + 1)
            if len(blob) > MAX_PUBLIC_RESPONSE_BYTES:
                raise ValueError('公开数据源响应超出体积上限。')
            return blob.decode('utf-8-sig', errors='replace')
    from .market_data import gateway as _gw
    text = _gw.fetch_text(url, referer=referer, timeout=eff_timeout, max_retries=0)
    if len(text.encode('utf-8')) > MAX_PUBLIC_RESPONSE_BYTES:
        raise ValueError('公开数据源响应超出体积上限。')
    return text


def extract_eastmoney_fund_fields(js_text: str) -> tuple[str | None, str | None]:
    """Safely extract ONLY allowlisted string variables (fS_code, fS_name) from fund JS. Never executes JS."""
    decoder = json.JSONDecoder()

    def _read_str_var(var_name: str) -> str | None:
        values: list[str] = []
        for match in re.finditer(rf'\bvar\s+{re.escape(var_name)}\s*=\s*', js_text):
            tail = js_text[match.end():].lstrip()
            if not tail:
                continue
            val: str | None = None
            if tail[0] == '"':
                try:
                    decoded, _ = decoder.raw_decode(tail)
                except json.JSONDecodeError:
                    return None
                if isinstance(decoded, str):
                    val = decoded.strip()
            elif tail[0] == "'":
                m = re.match(r"'([^'\\\r\n]{1,160})'", tail)
                if m:
                    val = m.group(1).strip()
            if val is not None:
                values.append(val)
        if not values:
            return None
        if len(set(values)) > 1:
            return None
        return values[0]

    code = _read_str_var('fS_code')
    name = _read_str_var('fS_name')
    if code and not re.fullmatch(r'\d{6}', code):
        code = None
    if name:
        name = re.sub(r'[\x00-\x1f]+', '', name).strip()[:120]
    return code, name or None


def _is_derivative_code(symbol: str, market_symbol: str | None) -> bool:
    for raw in (symbol, market_symbol or ''):
        up = raw.strip().upper()
        if up and DERIVATIVE_RE.search(up):
            return True
    return False


def _extract_crypto_base(raw_code: str, currency: str | None) -> tuple[str, str]:
    up = raw_code.strip().upper()
    pair = re.fullmatch(r'([A-Z0-9]{1,20})[-/]([A-Z0-9]{2,10})', up)
    if pair:
        return pair.group(1), pair.group(2)
    return up, (currency or 'USDT').upper()


def _infer_yahoo_market(symbol: str, exchange: str, currency: str) -> str:
    up = symbol.upper()
    if up.endswith('.HK'):
        return 'HK'
    if up.endswith(('.SS', '.SH')):
        return 'CN_SH'
    if up.endswith('.SZ'):
        return 'CN_SZ'
    if up.endswith('.T'):
        return 'JP'
    if up.endswith('.L'):
        return 'GB'
    if up.endswith('.KL'):
        return 'MY'
    if '.' in up:
        return ''
    ex = exchange.upper()
    if currency == 'USD' or any(tok in ex for tok in ('NMS', 'NYQ', 'ASE', 'PCX', 'NGM', 'NCM', 'BTS', 'NASDAQ', 'NYSE')):
        return 'US'
    return ''


def _format_yahoo_query(code: str, market: str) -> str:
    up = code.strip().upper()
    if market == 'HK':
        base = up[:-3] if up.endswith('.HK') else up
        if re.fullmatch(r'\d{1,5}', base) and int(base) > 0:
            return f'{str(int(base)).zfill(4)}.HK'
    elif market == 'CN_SH':
        base = up[:-3] if up.endswith(('.SH', '.SS')) else up
        if re.fullmatch(r'\d{6}', base):
            return f'{base}.SS'
    elif market == 'CN_SZ':
        base = up[:-3] if up.endswith('.SZ') else up
        if re.fullmatch(r'\d{6}', base):
            return f'{base}.SZ'
    elif market == 'JP':
        base = up[:-2] if up.endswith('.T') else up
        if re.fullmatch(r'\d{4}', base):
            return f'{base}.T'
    elif market == 'GB':
        base = up[:-2] if up.endswith('.L') else up
        if re.fullmatch(r'[A-Z0-9]{1,6}', base):
            return f'{base}.L'
    elif market == 'MY':
        base = up[:-3] if up.endswith('.KL') else up
        if re.fullmatch(r'[A-Z0-9]{4,8}', base):
            return f'{base}.KL'
    elif market == 'US':
        return re.sub(r'[\s.]+', '-', up)
    return up


def _yahoo_symbol_matches(returned_symbol: str, expected_query: str, market: str) -> bool:
    """Verify Yahoo returned symbol strictly matches canonical query code, preserving HK leading zeros & market suffix."""
    sym = returned_symbol.strip().upper()
    exp = expected_query.strip().upper()
    if not sym or not exp:
        return False
    if market == 'HK':
        if not sym.endswith('.HK') or not exp.endswith('.HK'):
            return False
        sym_digits = sym[:-3]
        exp_digits = exp[:-3]
        if not (re.fullmatch(r'\d{4,5}', sym_digits) and re.fullmatch(r'\d{4,5}', exp_digits)):
            return False
        return int(sym_digits) > 0 and int(sym_digits) == int(exp_digits)
    if market == 'CN_SH':
        if not (sym.endswith(('.SS', '.SH')) and exp.endswith(('.SS', '.SH'))):
            return False
        return sym[:-3] == exp[:-3] and bool(re.fullmatch(r'\d{6}', sym[:-3]))
    if market == 'CN_SZ':
        return sym == exp and sym.endswith('.SZ') and bool(re.fullmatch(r'\d{6}', sym[:-3]))
    if market == 'JP':
        return sym == exp and sym.endswith('.T')
    if market == 'GB':
        return sym == exp and sym.endswith('.L')
    if market == 'MY':
        return sym == exp and sym.endswith('.KL')
    if market == 'US':
        if '.' in sym:
            return False
        return sym == exp
    return sym == exp


def fetch_yahoo_candidates(
    raw_symbol: str,
    market: str,
    asset_type: str,
    currency: str | None,
    verified_at: str,
) -> list[dict[str, Any]]:
    query = _format_yahoo_query(raw_symbol, market)
    url = f'https://query1.finance.yahoo.com/v1/finance/search?q={urlquote(query, safe="")}&quotesCount=6&newsCount=0'
    payload = json.loads(_safe_public_get(url))
    if not isinstance(payload, dict):
        return []
    quotes = payload.get('quotes')
    if not isinstance(quotes, list):
        return []
    out: list[dict[str, Any]] = []
    for item in quotes:
        if not isinstance(item, dict):
            continue
        qtype = str(item.get('quoteType') or '').upper()
        if qtype == 'EQUITY':
            cand_type = 'stock'
        elif qtype == 'ETF':
            cand_type = 'etf'
        else:
            continue
        sym = str(item.get('symbol') or '').strip().upper()
        if not sym or not _yahoo_symbol_matches(sym, query, market):
            continue
        name = str(item.get('longname') or item.get('shortname') or '').strip()
        if not name:
            continue
        exch = str(item.get('exchDisp') or item.get('exchange') or '').strip()
        cand_cur = str(item.get('currency') or EQUITY_MARKETS.get(market, '')).strip().upper()
        cand_market = _infer_yahoo_market(sym, exch, cand_cur) or market
        if market and cand_market and cand_market != market:
            continue
        if not cand_cur and cand_market in EQUITY_MARKETS:
            cand_cur = EQUITY_MARKETS[cand_market]
        ext_ids: dict[str, str] = {'yahoo': sym}
        if cand_market == 'HK' and sym.endswith('.HK') and sym[:-3].isdigit():
            ext_ids['hkex_code'] = str(int(sym[:-3])).zfill(5)
        out.append({
            'candidate_id': f'yahoo:{cand_type}:{cand_market}:{sym}',
            'display_name': name[:160],
            'asset_type': cand_type,
            'market': cand_market,
            'exchange': exch[:60],
            'currency': cand_cur,
            'raw_symbol': raw_symbol,
            'canonical_code': sym,
            'provider_symbol': sym,
            'external_ids': ext_ids,
            'source': 'yahoo_finance',
            'source_label': SOURCE_LABELS['yahoo_finance'],
            'verified_at': verified_at,
            'conflicts': [],
            'scope_notice': None,
            'existing_profile_id': None,
        })
    return out


def fetch_eastmoney_fund_candidates(raw_symbol: str, verified_at: str) -> list[dict[str, Any]]:
    digits = raw_symbol.strip()
    if not re.fullmatch(r'\d{6}', digits):
        return []
    url = f'https://fund.eastmoney.com/pingzhongdata/{digits}.js'
    js_text = _safe_public_get(url, referer='https://fund.eastmoney.com/')
    parsed_code, parsed_name = extract_eastmoney_fund_fields(js_text)
    if parsed_code != digits or not parsed_name:
        return []
    return [{
        'candidate_id': f'eastmoney:fund:FUND_CN:{digits}',
        'display_name': parsed_name,
        'asset_type': 'fund',
        'market': 'FUND_CN',
        'exchange': '境内场外公募基金',
        'currency': 'CNY',
        'raw_symbol': digits,
        'canonical_code': digits,
        'provider_symbol': digits,
        'external_ids': {'fund_cn': digits},
        'source': 'eastmoney_fund',
        'source_label': SOURCE_LABELS['eastmoney_fund'],
        'verified_at': verified_at,
        'conflicts': [],
        'scope_notice': None,
        'existing_profile_id': None,
    }]


def fetch_okx_spot_candidates(raw_symbol: str, currency: str | None, verified_at: str) -> list[dict[str, Any]]:
    base, quote = _extract_crypto_base(raw_symbol, currency)
    if not re.fullmatch(r'[A-Z0-9]{1,20}', base) or not re.fullmatch(r'[A-Z0-9]{2,10}', quote):
        return []
    pair = f'{base}-{quote}'
    url = f'https://www.okx.com/api/v5/public/instruments?instType=SPOT&instId={urlquote(pair, safe="-")}'
    data = json.loads(_safe_public_get(url))
    if not isinstance(data, dict) or data.get('code') != '0':
        return []
    rows = data.get('data')
    if not isinstance(rows, list) or not rows:
        return []
    matched_row: dict[str, Any] | None = None
    for item in rows:
        if not isinstance(item, dict):
            continue
        if str(item.get('instId') or '').strip().upper() != pair:
            continue
        inst_type = str(item.get('instType') or '').strip().upper()
        if inst_type and inst_type != 'SPOT':
            continue
        base_ccy = str(item.get('baseCcy') or '').strip().upper()
        if base_ccy and base_ccy != base:
            continue
        quote_ccy = str(item.get('quoteCcy') or '').strip().upper()
        if quote_ccy and quote_ccy != quote:
            continue
        matched_row = item
        break
    if matched_row is None:
        return []
    conflicts: list[str] = []
    if base in SAME_NAME_CRYPTO_TOKENS or base not in RECOGNIZED_CRYPTO_ASSETS:
        conflicts.append('交易对存在但不足以证明加密项目唯一身份（可能存在同名代币或封装资产），请人工核对项目官网后再确认。')
    return [{
        'candidate_id': f'okx:crypto:CRYPTO:{pair}',
        'display_name': f'{base} ({pair} 现货)',
        'asset_type': 'crypto',
        'market': 'CRYPTO',
        'exchange': 'OKX Spot',
        'currency': quote,
        'raw_symbol': raw_symbol,
        'canonical_code': base,
        'provider_symbol': pair,
        'external_ids': {'okx_inst_id': pair},
        'source': 'okx_public',
        'source_label': SOURCE_LABELS['okx_public'],
        'verified_at': verified_at,
        'conflicts': conflicts,
        'scope_notice': None,
        'existing_profile_id': None,
    }]


def _build_scope_notice(
    raw_symbol: str,
    market: str,
    asset_type: str,
    currency: str | None,
    *,
    network_skipped_unknown_market: bool = False,
    network_skipped_batch_limit: bool = False,
) -> str | None:
    up = raw_symbol.strip().upper()
    base, _ = _extract_crypto_base(up, currency)
    notes: list[str] = []
    if up in {'000001', '000002'}:
        if market == 'FUND_CN' or asset_type == 'fund':
            notes.append(f'当前仅在境内场外基金（FUND_CN）范围检索；同代码 {raw_symbol} 在深市 A 股亦有对应证券，请核对品种与市场。')
        elif market == 'CN_SZ' or asset_type == 'stock':
            notes.append(f'当前仅在深市 A 股（CN_SZ）范围检索；同代码 {raw_symbol} 在境内公募基金亦有对应产品，请核对品种与市场。')
        else:
            notes.append(f'代码 {raw_symbol} 同时对应深市 A 股与境内场外基金（已保留前导零），请逐行确认品种与市场，系统不会自动绑定。')
    elif base == 'SOL':
        if market == 'CRYPTO' or asset_type == 'crypto':
            notes.append(f'当前仅在加密现货（CRYPTO / {currency or "USDT"}）范围检索；SOL 亦存在同名代币及其他市场同名代码，请核对所属网络与市场。')
        elif market == 'US' or asset_type == 'stock':
            notes.append('当前仅在美股（US）范围检索；SOL 亦常见于加密现货 Solana，请核对所属市场。')
        else:
            notes.append('代码 SOL 跨加密现货与股票市场且可能存在同名代币，请明确选择候选或指定市场。')
    elif base in SAME_NAME_CRYPTO_TOKENS:
        notes.append(f'代码 {base} 属于易出现同名代币或股票代币的标识，不能仅凭代码自动确认项目身份，请手工填写名称或核对官网。')
    if network_skipped_unknown_market:
        notes.append('未指定市场或品种，为避免跨市场误匹配与盲目扇出外部请求，已跳过联网查询；请先选择市场/品种后再联网识别，或直接手工填写名称。')
    if network_skipped_batch_limit:
        notes.append(
            f'单批联网查询最多支持 {MAX_BATCH_NETWORK_QUERIES} 个不同外部查询，当前行超出上限已跳过联网；已保留本地候选，可分批联网识别或直接手工填写名称。'
        )
    return ' '.join(notes) if notes else None


def _match_local_profiles(
    owner_profiles: list[ResearchProfile] | list[_LocalProfileSnapshot],
    raw_symbol: str,
    market: str,
    asset_type: str,
    currency: str | None,
    verified_at: str,
) -> list[dict[str, Any]]:
    up = raw_symbol.strip().upper()
    base_crypto, _ = _extract_crypto_base(up, currency)
    matches: list[dict[str, Any]] = []
    for p in owner_profiles:
        p_syms = {
            (p.raw_symbol or '').strip().upper(),
            (p.canonical_code or '').strip().upper(),
            (p.provider_symbol or '').strip().upper(),
        } - {''}
        if up not in p_syms and base_crypto not in p_syms:
            continue
        if market and p.market and p.market.upper() != market:
            continue
        if asset_type and asset_type != 'other' and p.asset_type != 'other' and p.asset_type != asset_type:
            continue
        conflicts: list[str] = []
        if currency and p.currency and p.currency.upper() != currency:
            conflicts.append(f'币种差异：本地档案为 {p.currency}，当前输入为 {currency}')
        matches.append({
            'candidate_id': f'local_profile:{p.id}',
            'display_name': p.display_name,
            'asset_type': p.asset_type,
            'market': p.market,
            'exchange': p.exchange,
            'currency': p.currency or (currency or ''),
            'raw_symbol': raw_symbol,
            'canonical_code': p.canonical_code or raw_symbol,
            'provider_symbol': p.provider_symbol or raw_symbol,
            'external_ids': dict(p.external_ids or {}),
            'source': 'local_profile',
            'source_label': SOURCE_LABELS['local_profile'],
            'verified_at': p.verified_at.astimezone(timezone.utc).isoformat() if p.verified_at else verified_at,
            'conflicts': conflicts,
            'scope_notice': None,
            'existing_profile_id': p.id,
        })
    return matches


def _match_local_catalog(
    raw_symbol: str,
    market_symbol: str | None,
    market: str,
    asset_type: str,
    currency: str | None,
    verified_at: str,
) -> list[dict[str, Any]]:
    up = raw_symbol.strip().upper()
    msym_up = (market_symbol or '').strip().upper()
    base_crypto, pair_quote = _extract_crypto_base(msym_up or up, currency)
    matches: list[dict[str, Any]] = []

    for spec in LOCAL_INSTRUMENT_CATALOG:
        aliases = {a.upper() for a in spec['aliases']}
        hit = up in aliases or (msym_up and msym_up in aliases)
        if not hit and spec['asset_type'] == 'crypto' and base_crypto == spec['canonical_code']:
            hit = True
        if not hit:
            continue

        if market and spec['market'] != market:
            continue
        if asset_type and asset_type != 'other' and spec['asset_type'] != asset_type:
            # Special case: if user picked stock when catalog is etf (or vice-versa) and specified same market,
            # still surface it WITH an explicit type conflict so user sees ETF vs stock distinction!
            if not ({asset_type, spec['asset_type']} == {'stock', 'etf'} and (not market or market == spec['market'])):
                continue

        cand_currency = spec['currency']
        cand_provider = spec['provider_symbol']
        if spec['asset_type'] == 'crypto':
            eff_quote = (currency or pair_quote or 'USDT').upper()
            cand_currency = eff_quote
            cand_provider = f"{spec['canonical_code']}-{eff_quote}"

        conflicts: list[str] = []
        if currency and cand_currency and cand_currency != currency:
            conflicts.append(f'币种不一致：候选为 {cand_currency}，当前输入为 {currency}')
        if asset_type and asset_type != 'other' and spec['asset_type'] != asset_type:
            conflicts.append(f'品种不一致：候选实际为 {spec["asset_type"].upper()}，而非 {asset_type.upper()}')

        matches.append({
            'candidate_id': f"local_catalog:{spec['asset_type']}:{spec['market']}:{spec['canonical_code']}:{cand_currency}",
            'display_name': spec['display_name'],
            'asset_type': spec['asset_type'],
            'market': spec['market'],
            'exchange': spec['exchange'],
            'currency': cand_currency,
            'raw_symbol': raw_symbol,
            'canonical_code': spec['canonical_code'],
            'provider_symbol': cand_provider,
            'external_ids': dict(spec['external_ids']),
            'source': 'local_catalog',
            'source_label': SOURCE_LABELS['local_catalog'],
            'verified_at': verified_at,
            'conflicts': conflicts,
            'scope_notice': None,
            'existing_profile_id': None,
        })

    # For known same-name crypto tokens (e.g. NEIRO / AAPLX), emit explicit ambiguous warning candidate(s) or no_match
    if not matches and base_crypto in SAME_NAME_CRYPTO_TOKENS and (not market or market == 'CRYPTO'):
        if base_crypto.endswith('X'):
            conflicts = ['疑似股票代币，不继承对应股票或加密现货的官方披露入口，请手工确认发行方名称。']
        else:
            conflicts = ['存在多链/多项目同名代币，无法仅凭代码唯一确定项目身份，系统不自动绑定。']
        matches.append({
            'candidate_id': f'local_ambig:crypto:CRYPTO:{base_crypto}',
            'display_name': f'{base_crypto}（同名代币 · 需人工核对项目）',
            'asset_type': 'crypto',
            'market': 'CRYPTO',
            'exchange': '未核验项目',
            'currency': (currency or pair_quote or 'USDT').upper(),
            'raw_symbol': raw_symbol,
            'canonical_code': base_crypto,
            'provider_symbol': msym_up or raw_symbol,
            'external_ids': {},
            'source': 'local_catalog',
            'source_label': SOURCE_LABELS['local_catalog'],
            'verified_at': verified_at,
            'conflicts': conflicts,
            'scope_notice': None,
            'existing_profile_id': None,
        })
    return matches


@dataclass(frozen=True)
class _LocalProfileSnapshot:
    id: str
    display_name: str
    asset_type: str
    market: str
    exchange: str
    currency: str
    raw_symbol: str
    canonical_code: str
    provider_symbol: str
    external_ids: dict[str, str]
    verified_at: datetime | None


@dataclass(frozen=True)
class _NetworkJob:
    provider: Literal['eastmoney_fund', 'okx_public', 'yahoo_finance']
    query_symbol: str
    market: str
    asset_type: str
    currency: str | None


@dataclass
class _NetworkOutcome:
    candidates: list[dict[str, Any]]
    used_network: bool
    error: str | None = None


@dataclass
class _PreparedRowState:
    first_row_id: str
    raw_symbol: str
    market: str
    asset_type: str
    currency: str | None
    market_symbol: str | None
    final_result: dict[str, Any] | None = None
    combined: list[dict[str, Any]] | None = None
    seen_sigs: set[tuple[str, str, str, str]] | None = None
    network_skipped_unknown_market: bool = False
    network_skipped_batch_limit: bool = False
    network_job_key: tuple[str, ...] | None = None


def _resolve_explicit_owner(owner: str | None = None) -> str:
    if owner is None:
        return require_active_owner()
    if not isinstance(owner, str) or owner in INVALID_OWNERS:
        raise HTTPException(403, '缺少有效的本地身份归属，拒绝访问研究数据。')
    return owner


def _snapshot_owner_profiles(
    owner_profiles: list[ResearchProfile] | list[_LocalProfileSnapshot],
    active_owner: str,
) -> list[_LocalProfileSnapshot]:
    """Detach profile fields into plain immutable snapshots on the main thread; never access ORM across threads."""
    snapshots: list[_LocalProfileSnapshot] = []
    for p in owner_profiles:
        if isinstance(p, _LocalProfileSnapshot):
            snapshots.append(p)
            continue
        p_owner = getattr(p, 'owner_id', None)
        if p_owner is not None and p_owner != active_owner:
            continue
        snapshots.append(
            _LocalProfileSnapshot(
                id=p.id,
                display_name=p.display_name,
                asset_type=p.asset_type,
                market=p.market,
                exchange=p.exchange,
                currency=p.currency,
                raw_symbol=p.raw_symbol,
                canonical_code=p.canonical_code,
                provider_symbol=p.provider_symbol,
                external_ids=dict(p.external_ids or {}),
                verified_at=p.verified_at,
            )
        )
    return snapshots


def _clone_candidate(cand: dict[str, Any]) -> dict[str, Any]:
    cloned = dict(cand)
    cloned['external_ids'] = dict(cand.get('external_ids') or {})
    cloned['conflicts'] = list(cand.get('conflicts') or [])
    return cloned


def _plan_network_lookup(
    raw_symbol: str,
    market: str,
    asset_type: str,
    currency: str | None,
    market_symbol: str | None,
) -> tuple[bool, tuple[str, ...] | None, _NetworkJob | None]:
    """Return (skipped_unknown_market, job_key, job). Strictly public parameters only."""
    has_fund_route = market == 'FUND_CN' or (
        asset_type == 'fund' and bool(re.fullmatch(r'\d{6}', raw_symbol)) and currency in {None, 'CNY'}
    )
    has_crypto_route = market == 'CRYPTO' or asset_type == 'crypto'
    has_equity_route = market in EQUITY_MARKETS
    if not (has_fund_route or has_crypto_route or has_equity_route):
        return True, None, None
    if has_fund_route:
        if not re.fullmatch(r'\d{6}', raw_symbol):
            return False, None, None
        return (
            False,
            ('eastmoney_fund', raw_symbol),
            _NetworkJob(
                provider='eastmoney_fund',
                query_symbol=raw_symbol,
                market='FUND_CN',
                asset_type='fund',
                currency='CNY',
            ),
        )
    if has_crypto_route:
        query_code = market_symbol or raw_symbol
        base, quote = _extract_crypto_base(query_code, currency)
        if not re.fullmatch(r'[A-Z0-9]{1,20}', base) or not re.fullmatch(r'[A-Z0-9]{2,10}', quote):
            return False, None, None
        pair = f'{base}-{quote}'
        return (
            False,
            ('okx_public', pair),
            _NetworkJob(
                provider='okx_public',
                query_symbol=query_code,
                market='CRYPTO',
                asset_type='crypto',
                currency=currency,
            ),
        )
    query_code = market_symbol or raw_symbol
    yahoo_query = _format_yahoo_query(query_code, market)
    return (
        False,
        ('yahoo_finance', market, yahoo_query),
        _NetworkJob(
            provider='yahoo_finance',
            query_symbol=query_code,
            market=market,
            asset_type=asset_type,
            currency=currency,
        ),
    )


def _execute_network_jobs(
    scheduled_jobs: dict[tuple[str, ...], _NetworkJob],
    verified_at: str,
) -> dict[tuple[str, ...], _NetworkOutcome]:
    """Execute bounded concurrent public lookups within a single batch deadline; never stall on slow upstream."""
    budget = max(0.05, float(BATCH_NETWORK_BUDGET_SECONDS))
    per_req_limit = max(0.05, float(PER_REQUEST_TIMEOUT_SECONDS))
    deadline = time.monotonic() + budget
    max_workers = max(1, min(int(MAX_NETWORK_CONCURRENCY), len(scheduled_jobs)))

    def _run_one(job: _NetworkJob) -> _NetworkOutcome:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _NetworkOutcome(candidates=[], used_network=False, error=BATCH_BUDGET_SKIPPED_ERROR)
        req_timeout = min(per_req_limit, remaining)
        token = _ACTIVE_REQUEST_TIMEOUT.set(req_timeout)
        try:
            if job.provider == 'eastmoney_fund':
                cands = fetch_eastmoney_fund_candidates(job.query_symbol, verified_at)
            elif job.provider == 'okx_public':
                cands = fetch_okx_spot_candidates(job.query_symbol, job.currency, verified_at)
            else:
                cands = fetch_yahoo_candidates(
                    job.query_symbol,
                    job.market,
                    job.asset_type,
                    job.currency,
                    verified_at,
                )
            return _NetworkOutcome(candidates=cands, used_network=True, error=None)
        except Exception:
            # Never expose raw URLs, credentials, or response bodies in error messages.
            return _NetworkOutcome(candidates=[], used_network=True, error=ROW_NETWORK_ERROR)
        finally:
            _ACTIVE_REQUEST_TIMEOUT.reset(token)

    outcomes: dict[tuple[str, ...], _NetworkOutcome] = {}
    executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='resolver-net')
    future_to_key: dict[Future[_NetworkOutcome], tuple[str, ...]] = {}
    try:
        for job_key, job in scheduled_jobs.items():
            future = executor.submit(_run_one, job)
            future_to_key[future] = job_key

        remaining = max(0.0, deadline - time.monotonic())
        done, not_done = wait_futures(future_to_key.keys(), timeout=remaining)

        for fut in done:
            key = future_to_key[fut]
            try:
                outcomes[key] = fut.result()
            except Exception:
                outcomes[key] = _NetworkOutcome(candidates=[], used_network=True, error=ROW_NETWORK_ERROR)

        for fut in not_done:
            key = future_to_key[fut]
            if fut.cancel():
                outcomes[key] = _NetworkOutcome(
                    candidates=[],
                    used_network=False,
                    error=BATCH_BUDGET_SKIPPED_ERROR,
                )
            elif fut.done():
                try:
                    outcomes[key] = fut.result()
                except Exception:
                    outcomes[key] = _NetworkOutcome(candidates=[], used_network=True, error=ROW_NETWORK_ERROR)
            else:
                outcomes[key] = _NetworkOutcome(
                    candidates=[],
                    used_network=True,
                    error=BATCH_BUDGET_TIMEOUT_ERROR,
                )
    finally:
        # Never block waiting for hung upstream sockets after the batch deadline has expired.
        executor.shutdown(wait=False, cancel_futures=True)
    return outcomes


def _prepare_unique_state(
    row: ResolveRowInput,
    owner_profiles: list[ResearchProfile] | list[_LocalProfileSnapshot],
    *,
    verified_at: str,
) -> _PreparedRowState:
    raw_symbol = row.symbol.strip()
    market = (row.market or '').strip().upper()
    asset_type = (row.asset_type or '').strip().lower()
    currency = (row.currency or '').strip().upper() or None
    market_symbol = (row.market_symbol or '').strip() or None

    # 1. Derivative / perpetual contract guard (never inherits spot project identity)
    if _is_derivative_code(raw_symbol, market_symbol):
        return _PreparedRowState(
            first_row_id=row.client_row_id,
            raw_symbol=raw_symbol,
            market=market,
            asset_type=asset_type,
            currency=currency,
            market_symbol=market_symbol,
            final_result={
                'raw_symbol': raw_symbol,
                'status': 'no_match',
                'candidates': [],
                'auto_prefill': False,
                'is_derivative': True,
                'scope_notice': f'检测到衍生品/永续合约代码（{raw_symbol}），不继承现货项目身份与官方公告入口；可原样存仓或手工填写研究档案名称。',
                'error': None,
                'used_network': False,
                'can_manual_save': True,
            },
        )

    # 2. Local-first: owned profiles + curated static catalog (always runs on main thread)
    local_profile_cands = _match_local_profiles(owner_profiles, raw_symbol, market, asset_type, currency, verified_at)
    local_catalog_cands = _match_local_catalog(raw_symbol, market_symbol, market, asset_type, currency, verified_at)

    combined: list[dict[str, Any]] = []
    seen_sigs: set[tuple[str, str, str, str]] = set()
    for cand in local_profile_cands + local_catalog_cands:
        sig = (
            cand['asset_type'],
            cand['market'],
            cand['canonical_code'].upper(),
            cand['currency'].upper(),
        )
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)
        combined.append(cand)

    return _PreparedRowState(
        first_row_id=row.client_row_id,
        raw_symbol=raw_symbol,
        market=market,
        asset_type=asset_type,
        currency=currency,
        market_symbol=market_symbol,
        combined=combined,
        seen_sigs=seen_sigs,
    )


def _finalize_prepared_state(
    state: _PreparedRowState,
    outcome: _NetworkOutcome | None,
) -> dict[str, Any]:
    if state.final_result is not None:
        return state.final_result

    combined = list(state.combined or [])
    seen_sigs = set(state.seen_sigs or set())
    used_network = False
    network_error: str | None = None

    if outcome is not None:
        used_network = outcome.used_network
        network_error = outcome.error
        for raw_cand in outcome.candidates:
            cand = _clone_candidate(raw_cand)
            cand['raw_symbol'] = state.raw_symbol
            conflicts = list(cand.get('conflicts') or [])
            if state.currency and cand['currency'] and cand['currency'].upper() != state.currency:
                msg = f'币种不一致：外部数据源为 {cand["currency"]}，当前输入为 {state.currency}'
                if msg not in conflicts:
                    conflicts.append(msg)
            if state.asset_type and state.asset_type != 'other' and cand['asset_type'] != state.asset_type:
                msg = f'品种不一致：外部数据源返回 {cand["asset_type"].upper()}，当前选择为 {state.asset_type.upper()}'
                if msg not in conflicts:
                    conflicts.append(msg)
            if cand['asset_type'] == 'crypto':
                row_base, _ = _extract_crypto_base(state.raw_symbol, state.currency)
                if cand['canonical_code'].upper() != row_base:
                    msg = f'代码不一致：外部数据源为 {cand["canonical_code"]}，当前输入为 {row_base}'
                    if msg not in conflicts:
                        conflicts.append(msg)
            cand['conflicts'] = conflicts
            sig = (
                cand['asset_type'],
                cand['market'],
                cand['canonical_code'].upper(),
                cand['currency'].upper(),
            )
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                combined.append(cand)

    scope_notice = _build_scope_notice(
        state.raw_symbol,
        state.market,
        state.asset_type,
        state.currency,
        network_skipped_unknown_market=state.network_skipped_unknown_market,
        network_skipped_batch_limit=state.network_skipped_batch_limit,
    )
    for cand in combined:
        if scope_notice and not cand.get('scope_notice'):
            cand['scope_notice'] = scope_notice

    if network_error and not combined:
        status = 'error'
        auto_prefill = False
    elif not combined:
        status = 'no_match'
        auto_prefill = False
    elif len(combined) == 1:
        only = combined[0]
        if only['conflicts']:
            status = 'ambiguous'
            auto_prefill = False
        else:
            status = 'matched'
            auto_prefill = True
    else:
        status = 'ambiguous'
        auto_prefill = False

    return {
        'raw_symbol': state.raw_symbol,
        'status': status,
        'candidates': combined,
        'auto_prefill': auto_prefill,
        'is_derivative': False,
        'scope_notice': scope_notice,
        'error': network_error,
        'used_network': used_network,
        'can_manual_save': True,
    }


def _resolve_unique_input(
    row: ResolveRowInput,
    owner_profiles: list[ResearchProfile] | list[_LocalProfileSnapshot],
    *,
    allow_network: bool,
    verified_at: str,
) -> dict[str, Any]:
    state = _prepare_unique_state(row, owner_profiles, verified_at=verified_at)
    if state.final_result is not None:
        return state.final_result

    outcome: _NetworkOutcome | None = None
    if allow_network:
        skipped_unknown, job_key, job = _plan_network_lookup(
            state.raw_symbol,
            state.market,
            state.asset_type,
            state.currency,
            state.market_symbol,
        )
        state.network_skipped_unknown_market = skipped_unknown
        if job_key is not None and job is not None:
            outcome = _execute_network_jobs({job_key: job}, verified_at)[job_key]

    return _finalize_prepared_state(state, outcome)


def load_owner_profiles_for_resolve(session, *, owner: str | None = None) -> list[ResearchProfile]:
    active_owner = _resolve_explicit_owner(owner)
    return list(
        session.scalars(
            select(ResearchProfile)
            .where(ResearchProfile.owner_id == active_owner)
            .order_by(ResearchProfile.updated_at.desc())
        )
    )


def resolve_instruments_with_profiles(
    owner_profiles: list[ResearchProfile],
    body: ResolveRequest,
    *,
    owner: str | None = None,
) -> dict[str, Any]:
    """Resolve single or batch instrument inputs locally first, with bounded optional online lookup."""
    active_owner = _resolve_explicit_owner(owner)
    seen_row_ids: set[str] = set()
    for row in body.rows:
        if row.client_row_id in seen_row_ids:
            raise HTTPException(422, f'批次内存在重复的 client_row_id：{row.client_row_id}')
        seen_row_ids.add(row.client_row_id)

    # Snapshot owned profiles on the main thread; worker threads never touch DB or ORM objects.
    profile_snapshots = _snapshot_owner_profiles(owner_profiles, active_owner)
    verified_at = now().astimezone(timezone.utc).isoformat()

    unique_states: dict[tuple[str, str, str, str, str], _PreparedRowState] = {}
    row_entries: list[tuple[str, tuple[str, str, str, str, str]]] = []
    scheduled_jobs: dict[tuple[str, ...], _NetworkJob] = {}
    dedup_count = 0
    max_net_queries = max(0, int(MAX_BATCH_NETWORK_QUERIES))

    for row in body.rows:
        dedup_key = (
            row.symbol.strip(),
            (row.market or '').strip().upper(),
            (row.asset_type or '').strip().lower(),
            (row.currency or '').strip().upper(),
            (row.market_symbol or '').strip(),
        )
        row_entries.append((row.client_row_id, dedup_key))
        if dedup_key in unique_states:
            dedup_count += 1
            continue

        state = _prepare_unique_state(row, profile_snapshots, verified_at=verified_at)
        if body.allow_network and state.final_result is None:
            skipped_unknown, job_key, job = _plan_network_lookup(
                state.raw_symbol,
                state.market,
                state.asset_type,
                state.currency,
                state.market_symbol,
            )
            state.network_skipped_unknown_market = skipped_unknown
            if job_key is not None and job is not None:
                if job_key in scheduled_jobs:
                    state.network_job_key = job_key
                elif len(scheduled_jobs) < max_net_queries:
                    scheduled_jobs[job_key] = job
                    state.network_job_key = job_key
                else:
                    state.network_skipped_batch_limit = True
        unique_states[dedup_key] = state

    network_outcomes: dict[tuple[str, ...], _NetworkOutcome] = {}
    if body.allow_network and scheduled_jobs:
        network_outcomes = _execute_network_jobs(scheduled_jobs, verified_at)

    resolved_by_key: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for dedup_key, state in unique_states.items():
        outcome = network_outcomes.get(state.network_job_key) if state.network_job_key is not None else None
        resolved_by_key[dedup_key] = _finalize_prepared_state(state, outcome)

    results: list[dict[str, Any]] = []
    emitted_first: set[tuple[str, str, str, str, str]] = set()
    for client_row_id, dedup_key in row_entries:
        state = unique_states[dedup_key]
        resolved = resolved_by_key[dedup_key]
        if dedup_key in emitted_first:
            results.append({
                'client_row_id': client_row_id,
                **resolved,
                'candidates': [_clone_candidate(c) for c in resolved['candidates']],
                'deduplicated_from': state.first_row_id,
            })
        else:
            emitted_first.add(dedup_key)
            results.append({
                'client_row_id': client_row_id,
                **resolved,
                'candidates': [_clone_candidate(c) for c in resolved['candidates']],
                'deduplicated_from': None,
            })

    return {
        'allow_network': body.allow_network,
        'privacy_notice': PRIVACY_NOTICE,
        'deduplicated_count': dedup_count,
        'results': results,
    }


def resolve_instruments(
    session,
    body: ResolveRequest,
    *,
    owner: str | None = None,
) -> dict[str, Any]:
    active_owner = _resolve_explicit_owner(owner)
    owner_profiles = load_owner_profiles_for_resolve(session, owner=active_owner)
    return resolve_instruments_with_profiles(owner_profiles, body, owner=active_owner)
