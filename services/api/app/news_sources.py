"""N4 Cost-ordered source expansion: macro regime indicators (^VIX/^TNX/DX-Y.NYB),
local macro calendar (FOMC/CPI/PCE/NFP), CN domestic fund disclosures (allowlisted fundf10 + A5 look-through),
and crypto spot context (VERIFIED_CRYPTO_DIRECTORY + macro/volatility boundaries).

Strict invariants:
- ALL read endpoints are 100% local read-only with ZERO external network calls.
- Macro indicators reuse `market_data.gateway` & `HistoricalPriceBar` daily cache; explicitly separate
  units (index points vs yield % vs quote), mark stale as-of dates, and NEVER emit sentiment commands.
  ETF flows remain explicitly disabled until a verifiable source is available.
- Macro calendar is maintained independently in `data/macro_calendar.json`: supports rescheduling and
  cancellation, leaves `expected_value` empty unless a traceable HTTPS source is supplied, and NEVER
  overwrites `first_release_value` with `revised_value`.
- CN domestic funds cover ONLY 4 allowlisted disclosure types (dividend / purchase_limit / liquidation /
  periodic_report), NEVER execute returned JS, NEVER scrape intraday A-share topic flashes, always
  preserve official CSRC manual links, and reuse A5 look-through to associate underlying companies.
- Crypto assets retain `VERIFIED_CRYPTO_DIRECTORY` official/governance links + macro calendar & volatility
  percentiles; NEVER scrape crypto gossip flashes and NEVER interpret low historical percentile as risk gone.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import hashlib
from html.parser import HTMLParser
import inspect
import json
from pathlib import Path
import re
from typing import Any, Callable, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import desc, select
from sqlalchemy.exc import ProgrammingError

from . import db, manual_holdings, news_desk, news_events as ne, pnl_calendar, portfolio_insights
from .analytics import lookthrough as lt, price_evidence as pe
from .db import HistoricalPriceBar, ProfileBinding, ResearchEvent, ResearchProfile, Session, now, request_owner
from .local_mode import throttle
from .market_data import gateway as gw
from .outbound_http import OutboundHttpError, OutboundValidationError
from .research_profiles import (
    STANDARD_EXPOSURE_ENUMS,
    normalize_public_https_url,
    owner_fingerprint,
    require_active_owner,
)

router = APIRouter(prefix='/api/news', tags=['news-sources'])

BJ_TZ = ZoneInfo('Asia/Shanghai')
MACRO_CALENDAR_PATH = Path(__file__).resolve().parent / 'data' / 'macro_calendar.json'

MACRO_INDICATOR_STALE_DAYS = 5
MACRO_PERCENTILE_MIN_SAMPLES = 20
MACRO_LOOKBACK_CALENDAR_DAYS = 400
MACRO_WINDOW_TRADING_DAYS = 250

MACRO_NON_DIRECTIVE_DISCLAIMER = (
    '报价、收益率（%）与指数点位已分列单位；过期指标已标明截至日期。'
    '历史分位仅反映过去观察窗口内的客观位置，不作情绪指令，也不构成买卖建议或风险消失信号。'
)
ETF_FLOWS_BOUNDARY_NOTE = 'ETF 资金流尚未接入可独立核验的数据源，当前保持关闭状态，待有可核验来源再开放。'
CN_FUND_BOUNDARY_NOTE = (
    '国内公募基金仅接入分红、限购/暂停申购、清盘/终止合同与定期披露四类白名单字段；'
    '严格禁止执行返回脚本（JS），不抓取 A 股盘中题材快讯，无法覆盖时请以证监会电子披露官网为准。'
)
CRYPTO_BOUNDARY_NOTE = (
    '加密资产仅保留已核验现货项目的官方/治理入口（VERIFIED_CRYPTO_DIRECTORY）、宏观日程与历史波动分位；'
    '合约与股票代币不继承现货入口，不抓取币圈快讯，历史分位较低不代表风险消失。'
)


@dataclass(frozen=True)
class MacroIndicatorSpec:
    symbol: str
    name: str
    market: str
    currency: str
    unit: Literal['index_points', 'yield_pct', 'quote']
    unit_label: str
    unit_note: str
    frequency: Literal['daily']
    frequency_label: str
    standard_exposures: tuple[str, ...]
    min_sane: Decimal
    max_sane: Decimal


MACRO_INDICATOR_SPECS: tuple[MacroIndicatorSpec, ...] = (
    MacroIndicatorSpec(
        symbol='^VIX',
        name='CBOE 波动率指数（VIX）',
        market='US',
        currency='USD',
        unit='index_points',
        unit_label='指数点位（波动率点）',
        unit_note='标普 500 隐含 30 日年化波动率指数点位，非资产价格报价。',
        frequency='daily',
        frequency_label='日频收盘',
        standard_exposures=('us_equity_broad', 'us_liquidity'),
        min_sane=Decimal('5'),
        max_sane=Decimal('150'),
    ),
    MacroIndicatorSpec(
        symbol='^TNX',
        name='美国 10 年期国债收益率（US10Y）',
        market='US',
        currency='USD',
        unit='yield_pct',
        unit_label='收益率（%）',
        unit_note='年化收益率百分点（如 4.25 表示 4.25%），非债券价格报价。',
        frequency='daily',
        frequency_label='日频收盘',
        standard_exposures=('us_rates', 'us_treasury_long', 'us_treasury_short', 'gold_precious'),
        min_sane=Decimal('0.01'),
        max_sane=Decimal('25'),
    ),
    MacroIndicatorSpec(
        symbol='DX-Y.NYB',
        name='美元指数（DXY）',
        market='US',
        currency='USD',
        unit='index_points',
        unit_label='指数点位',
        unit_note='美元对一篮子主要货币加权汇率指数点位，非单一货币报价。',
        frequency='daily',
        frequency_label='日频收盘',
        standard_exposures=('usd_fx', 'gold_precious', 'commodities_energy'),
        min_sane=Decimal('50'),
        max_sane=Decimal('160'),
    ),
)
MACRO_SPEC_BY_SYMBOL: dict[str, MacroIndicatorSpec] = {s.symbol: s for s in MACRO_INDICATOR_SPECS}

VALID_MACRO_SERIES = frozenset({'FOMC', 'CPI', 'PCE', 'NFP'})
VALID_MACRO_STATUSES = frozenset({'scheduled', 'rescheduled', 'published', 'revised', 'cancelled'})
MACRO_STATUS_LABELS: dict[str, str] = {
    'scheduled': '计划中',
    'rescheduled': '已改期',
    'published': '已发布',
    'revised': '已修订',
    'cancelled': '已撤销',
}

CN_FUND_ALLOWLISTED_CATEGORIES: dict[str, str] = {
    'dividend': '分红 / 拆分',
    'purchase_limit': '限购 / 暂停申赎',
    'liquidation': '清盘 / 终止合同预警',
    'periodic_report': '定期披露（季报/中报/年报）',
}

CN_FUND_LOOKBACK_DAYS = 90
CN_FUND_PAGE_SIZE = 20
CN_FUND_MAX_PAGES = 15
CN_FUND_MIN_VALID_DATE = date(1998, 1, 1)

_CN_FUND_CODE_RE = re.compile(r'^\d{6}$')
_CN_FUND_SAFE_ID_RE = re.compile(r'^[A-Za-z0-9._-]{1,80}$')
_ISO_DATE_RE = re.compile(r'\b(\d{4}-\d{2}-\d{2})\b')

_GENERIC_MACRO_INDEX_PATHS: dict[str, tuple[str, ...]] = {
    'www.bls.gov': (
        '/cpi',
        '/cpi/',
        '/news.release/empsit.nr0.htm',
        '/news.release/cpi.nr0.htm',
        '/schedule/',
    ),
    'bls.gov': (
        '/cpi',
        '/cpi/',
        '/news.release/empsit.nr0.htm',
        '/news.release/cpi.nr0.htm',
        '/schedule/',
    ),
    'www.federalreserve.gov': (
        '/monetarypolicy/fomccalendars.htm',
        '/monetarypolicy/fomc.htm',
    ),
    'www.bea.gov': (
        '/data/personal-consumption-expenditures-price-index',
        '/news/schedule',
        '/news/current-releases',
    ),
}


_MACRO_PER_PERIOD_RULES: dict[str, tuple[frozenset[str], tuple[re.Pattern[str], ...]]] = {
    'CPI': (
        frozenset({'www.bls.gov', 'bls.gov'}),
        (
            re.compile(r'^/news\.release/archives/cpi_(?:\d{8}|\d{4}-\d{2}-\d{2})\.(?:htm|html|pdf)$'),
        ),
    ),
    'NFP': (
        frozenset({'www.bls.gov', 'bls.gov'}),
        (
            re.compile(r'^/news\.release/archives/empsit_(?:\d{8}|\d{4}-\d{2}-\d{2})\.(?:htm|html|pdf)$'),
        ),
    ),
    'PCE': (
        frozenset({'www.bea.gov', 'bea.gov'}),
        (
            re.compile(r'^/news/\d{4}/personal-income-and-outlays-[a-z0-9-]+\d{4}(?:\.htm|\.html)?$'),
            re.compile(r'^/news/\d{4}/[a-z0-9-]*(?:pce|personal-consumption-expenditures)[a-z0-9-]*\d{4}[a-z0-9-]*(?:\.htm|\.html)?$'),
            re.compile(r'^/sites/default/files/\d{4}-\d{2}/pi\d{4}\.pdf$'),
        ),
    ),
    'FOMC': (
        frozenset({'www.federalreserve.gov', 'federalreserve.gov'}),
        (
            re.compile(r'^/newsevents/pressreleases/monetary\d{8}[a-z]\d*\.(?:htm|html)$'),
            re.compile(r'^/monetarypolicy/files/monetary\d{8}[a-z]\d*\.pdf$'),
            re.compile(r'^/monetarypolicy/files/fomcprojtabl\d{8}\.pdf$'),
            re.compile(r'^/monetarypolicy/fomcminutes\d{8}\.(?:htm|html|pdf)$'),
        ),
    ),
}


def _is_generic_macro_index_url(url: str) -> bool:
    """Reject generic landing, schedule, or rolling-latest URLs as per-period value proof."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    host = (parts.hostname or '').rstrip('.').lower()
    path = (parts.path or '').rstrip('/').lower()
    if not path or path in {'/', '/index.html', '/index.htm'}:
        return True
    if '/schedule/' in f'{path}/' or path.endswith(('/schedule', '/schedule.htm', '/schedule.html', 'calendars.htm')):
        return True
    for bad_prefix in _GENERIC_MACRO_INDEX_PATHS.get(host, ()):
        bp = bad_prefix.rstrip('/').lower()
        if path == bp or (bad_prefix.endswith('/') and path.startswith(bp + '/')):
            return True
    return False


def _matches_series_per_period_rule(host: str, path: str, series_code: str) -> bool:
    rule = _MACRO_PER_PERIOD_RULES.get(series_code)
    if rule is None:
        return False
    allowed_hosts, patterns = rule
    if host not in allowed_hosts:
        return False
    return any(pat.fullmatch(path) for pat in patterns)


def _validate_per_period_macro_url(raw_url: Any, series: str | None = None) -> str | None:
    """Strictly validate a per-period macro release URL against official institution domains & release paths.

    - Rejects arbitrary non-official domains (e.g. `example.org`), wrong institutions, cross-series links,
      query-bearing URLs, and generic landing/schedule/rolling-latest pages.
    - When `series` is provided (`CPI`/`NFP`/`PCE`/`FOMC`), requires exact host + path match for that series.
    - When `series` is omitted, requires matching at least one official per-period release rule.
    """
    safe = normalize_public_https_url(raw_url, allow_query=False)
    if not safe:
        return None
    if _is_generic_macro_index_url(safe):
        return None
    try:
        parts = urlsplit(safe)
    except ValueError:
        return None
    host = (parts.hostname or '').rstrip('.').lower()
    path = (parts.path or '').rstrip('/').lower()
    if series is not None and str(series).strip():
        ser_up = str(series).strip().upper()
        return safe if _matches_series_per_period_rule(host, path, ser_up) else None
    for ser_code in _MACRO_PER_PERIOD_RULES:
        if _matches_series_per_period_rule(host, path, ser_code):
            return safe
    return None


def _normalize_cn_fund_url(raw_url: str | None) -> str | None:
    safe = normalize_public_https_url(raw_url, allow_query=True)
    if not safe:
        return None
    try:
        parts = urlsplit(safe)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or '').rstrip('.').lower()
    path = parts.path or '/'
    q_pairs = sorted(parse_qsl(parts.query, keep_blank_values=False))
    query = urlencode(q_pairs)
    return urlunsplit((scheme, host, path, query, ''))


def _is_generic_fund_index_url(code: str, url: str) -> bool:
    norm = _normalize_cn_fund_url(url)
    if not norm:
        return True
    parts = urlsplit(norm)
    host = (parts.hostname or '').lower()
    path = (parts.path or '').rstrip('/').lower()
    if not path or path == '/':
        return True
    if host == 'fundf10.eastmoney.com' and path == f'/jjgg_{code}.html' and not parts.query:
        return True
    if host == 'eid.csrc.gov.cn' and path in {'/fund/disclose/index.html', '/fund/disclose'}:
        return True
    return False


def _build_cn_fund_external_id(
    code: str,
    *,
    raw_id: Any = None,
    canonical_url: str | None = None,
    date_str: str,
    category: str,
    title: str,
) -> str:
    """Build a row-index-free stable external_id: prefer upstream ID -> canonical URL hash -> content hash."""
    clean_id = str(raw_id or '').strip()
    if clean_id and clean_id not in {'0', 'null', 'None'} and _CN_FUND_SAFE_ID_RE.fullmatch(clean_id):
        return f'fundf10:{code}:id:{clean_id}'[:150]
    norm_url = _normalize_cn_fund_url(canonical_url) if canonical_url else None
    if norm_url and not _is_generic_fund_index_url(code, norm_url):
        digest = hashlib.sha256(norm_url.encode('utf-8')).hexdigest()[:20]
        return f'fundf10:{code}:url:{digest}'
    norm_title = ' '.join(str(title or '').split())
    content_sig = f'{code}|{date_str}|{category}|{norm_title}'
    digest = hashlib.sha256(content_sig.encode('utf-8')).hexdigest()[:20]
    return f'fundf10:{code}:h:{digest}'


def _fmt_dec(val: Decimal | None, places: int = 4) -> str | None:
    if val is None or not val.is_finite():
        return None
    q = Decimal('1').scaleb(-places)
    v = val.quantize(q, rounding=ROUND_HALF_UP)
    if v == 0:
        return '0'
    return format(v.normalize(), 'f')


def _to_dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _parse_iso_dt_utc(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Response Schemas
# ---------------------------------------------------------------------------

class MacroIndicatorItem(BaseModel):
    model_config = ConfigDict(extra='forbid')

    symbol: str
    name: str
    unit: Literal['index_points', 'yield_pct', 'quote']
    unit_label: str
    unit_note: str
    frequency: Literal['daily']
    frequency_label: str
    available: bool
    latest_value: str | None = None
    as_of_date: str | None = None
    is_stale: bool = False
    stale_note: str | None = None
    sample_count: int = 0
    window_trading_days: int = MACRO_WINDOW_TRADING_DAYS
    window_from: str | None = None
    window_to: str | None = None
    min_value: str | None = None
    max_value: str | None = None
    percentile: str | None = None
    percentile_note: str = ''
    source: str | None = None
    standard_exposures: list[str] = Field(default_factory=list)


class MacroIndicatorsResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    as_of_bj: str
    items: list[MacroIndicatorItem] = Field(default_factory=list)
    etf_flows_status: Literal['not_enabled'] = 'not_enabled'
    etf_flows_note: str = ETF_FLOWS_BOUNDARY_NOTE
    disclaimer: str = MACRO_NON_DIRECTIVE_DISCLAIMER
    auto_fetch_enabled: bool = False


class MacroCalendarItem(BaseModel):
    model_config = ConfigDict(extra='forbid')

    event_key: str
    series: Literal['FOMC', 'CPI', 'PCE', 'NFP']
    title: str
    source: str
    source_url: str | None = None
    timezone: str
    scheduled_at: str
    original_scheduled_at: str | None = None
    reschedule_reason: str | None = None
    cancel_reason: str | None = None
    published_at: str | None = None
    status: Literal['scheduled', 'rescheduled', 'published', 'revised', 'cancelled']
    status_label: str
    first_release_value: str | None = None
    first_release_source_url: str | None = None
    revised_value: str | None = None
    revised_at: str | None = None
    revised_source_url: str | None = None
    previous_value: str | None = None
    previous_source_url: str | None = None
    expected_value: str | None = None
    expected_source: str | None = None
    expected_source_url: str | None = None
    unit: str = ''
    standard_exposures: list[str] = Field(default_factory=list)
    notes: str = ''
    values_quarantined: bool = False
    warnings: list[str] = Field(default_factory=list)


class MacroCalendarResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    schema_version: int = 1
    updated_at: str | None = None
    maintenance_note: str = ''
    items: list[MacroCalendarItem] = Field(default_factory=list)
    auto_fetch_enabled: bool = False


class MacroCalendarSyncResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    synced_events: int
    created_events: int
    updated_events: int
    skipped_items: int


class CnFundUnderlyingLink(BaseModel):
    model_config = ConfigDict(extra='forbid')

    child_key: str
    child_symbol: str
    child_name: str = ''
    effective_weight: str
    value: str
    chain: list[str] = Field(default_factory=list)
    source: str | None = None
    disclosed_at: str | None = None


class CnFundDisclosureEventSummary(BaseModel):
    model_config = ConfigDict(extra='forbid')

    event_id: str
    category: str
    category_label: str
    title: str
    published_at: str | None = None
    status: str
    canonical_url: str | None = None


class CnFundOverviewItem(BaseModel):
    model_config = ConfigDict(extra='forbid')

    fund_code: str
    asset_key: str
    display_name: str
    profile_id: str | None = None
    known_value: str | None = None
    manual_csrc_url: str = 'https://eid.csrc.gov.cn/fund/disclose/index.html'
    manual_aux_url: str
    refresh_status: str = 'never_refreshed'
    last_success_at: str | None = None
    coverage_from: str | None = None
    coverage_to: str | None = None
    coverage_complete: bool | None = None
    partial_coverage: bool = False
    pages_fetched: int | None = None
    coverage_note: str | None = None
    failure_reason: str | None = None
    disclosures: list[CnFundDisclosureEventSummary] = Field(default_factory=list)
    underlying_companies: list[CnFundUnderlyingLink] = Field(default_factory=list)
    undisclosed_weight: str | None = None
    undisclosed_value: str | None = None
    proxy_cue: str | None = None


class CnFundOverviewResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    allowlisted_categories: list[dict[str, str]] = Field(default_factory=list)
    funds: list[CnFundOverviewItem] = Field(default_factory=list)
    boundary_note: str = CN_FUND_BOUNDARY_NOTE
    auto_fetch_enabled: bool = False


class CnFundRefreshResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    fund_code: str
    ok: bool
    ingested_items: int = 0
    deduplicated_items: int = 0
    categories_seen: list[str] = Field(default_factory=list)
    pages_fetched: int = 0
    reached_boundary: bool = False
    coverage_complete: bool = False
    partial_coverage: bool = False
    watermark_advanced: bool = False
    anomalous_date_count: int = 0
    coverage_from: str | None = None
    coverage_to: str | None = None
    fallback_manual_url: str = 'https://eid.csrc.gov.cn/fund/disclose/index.html'
    warnings: list[str] = Field(default_factory=list)
    error_message: str | None = None


class CryptoDirectoryEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')

    institution: str
    url: str
    scope: str


class CryptoHoldingContextItem(BaseModel):
    model_config = ConfigDict(extra='forbid')

    symbol: str
    asset_key: str
    display_name: str
    currency: str
    verified_in_directory: bool
    official_entries: list[CryptoDirectoryEntry] = Field(default_factory=list)
    realized_vol_250d: str | None = None
    vol_percentile_250d: str | None = None
    vol_sample_days: int = 0
    vol_as_of_date: str | None = None
    gap_note: str | None = None


class CryptoContextResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    owner_fingerprint: str
    holdings: list[CryptoHoldingContextItem] = Field(default_factory=list)
    macro_indicators: list[MacroIndicatorItem] = Field(default_factory=list)
    upcoming_macro_events: list[MacroCalendarItem] = Field(default_factory=list)
    boundary_note: str = CRYPTO_BOUNDARY_NOTE
    auto_fetch_enabled: bool = False


# ---------------------------------------------------------------------------
# 1. Macro Regime Indicators (^VIX, ^TNX, DX-Y.NYB) via Daily Bar Cache
# ---------------------------------------------------------------------------

def _query_indicator_from_cache(session, spec: MacroIndicatorSpec, today_bj: date) -> MacroIndicatorItem:
    rows = list(
        session.scalars(
            select(HistoricalPriceBar)
            .where(
                HistoricalPriceBar.symbol == spec.symbol,
                HistoricalPriceBar.trading_date <= today_bj,
            )
            .order_by(
                HistoricalPriceBar.trading_date.desc(),
                HistoricalPriceBar.is_official.desc(),
                HistoricalPriceBar.version.desc(),
            )
            .limit(MACRO_WINDOW_TRADING_DAYS * 3)
        )
    )
    # Deduplicate by trading_date keeping highest-priority bar, and validate sane unit range
    by_day: dict[date, HistoricalPriceBar] = {}
    for r in rows:
        if r.trading_date in by_day:
            continue
        val = _to_dec(r.close_price)
        if val is None or val < spec.min_sane or val > spec.max_sane:
            continue
        by_day[r.trading_date] = r
        if len(by_day) >= MACRO_WINDOW_TRADING_DAYS:
            break

    if not by_day:
        return MacroIndicatorItem(
            symbol=spec.symbol,
            name=spec.name,
            unit=spec.unit,
            unit_label=spec.unit_label,
            unit_note=spec.unit_note,
            frequency=spec.frequency,
            frequency_label=spec.frequency_label,
            available=False,
            stale_note='本地日线缓存暂无该指标数据，请点击「手动刷新宏观指标」拉取并验证。',
            percentile_note='暂无样本，无法计算历史分位。',
            standard_exposures=list(spec.standard_exposures),
        )

    ordered_days = sorted(by_day.keys())
    latest_d = ordered_days[-1]
    latest_bar = by_day[latest_d]
    latest_val = Decimal(latest_bar.close_price)
    values = [Decimal(by_day[d].close_price) for d in ordered_days]
    sample_count = len(values)
    age_days = (today_bj - latest_d).days
    is_stale = age_days > MACRO_INDICATOR_STALE_DAYS
    stale_note = (
        f'数据截至 {latest_d.isoformat()}（距今 {age_days} 天，已超过 {MACRO_INDICATOR_STALE_DAYS} 天时效阈值）'
        if is_stale
        else f'数据截至 {latest_d.isoformat()}（日频有效）'
    )

    with localcontext() as ctx:
        ctx.prec = 28
        if sample_count >= MACRO_PERCENTILE_MIN_SAMPLES:
            le_cnt = sum(1 for v in values if v <= latest_val)
            pct = Decimal(le_cnt) / Decimal(sample_count)
            pct_str = _fmt_dec(pct, 4)
            pct_note = (
                f'基于 {ordered_days[0].isoformat()} ~ {latest_d.isoformat()} 共 {sample_count} 个有效交易日计算；'
                '仅反映历史相对位置，不作情绪或买卖指令。'
            )
        else:
            pct_str = None
            pct_note = f'当前仅有 {sample_count} 个有效日样本（不足 {MACRO_PERCENTILE_MIN_SAMPLES} 日），暂不计算历史分位。'

    return MacroIndicatorItem(
        symbol=spec.symbol,
        name=spec.name,
        unit=spec.unit,
        unit_label=spec.unit_label,
        unit_note=spec.unit_note,
        frequency=spec.frequency,
        frequency_label=spec.frequency_label,
        available=True,
        latest_value=_fmt_dec(latest_val, 4),
        as_of_date=latest_d.isoformat(),
        is_stale=is_stale,
        stale_note=stale_note,
        sample_count=sample_count,
        window_from=ordered_days[0].isoformat(),
        window_to=latest_d.isoformat(),
        min_value=_fmt_dec(min(values), 4),
        max_value=_fmt_dec(max(values), 4),
        percentile=pct_str,
        percentile_note=pct_note,
        source=latest_bar.source,
        standard_exposures=list(spec.standard_exposures),
    )


def query_macro_indicators_readonly(session, owner: str) -> MacroIndicatorsResponse:
    """Strictly read-only query of cached ^VIX / ^TNX / DX-Y.NYB daily bars & historical percentiles."""
    today_bj = pnl_calendar.bj_today()
    items = [_query_indicator_from_cache(session, spec, today_bj) for spec in MACRO_INDICATOR_SPECS]
    return MacroIndicatorsResponse(
        owner_fingerprint=owner_fingerprint(owner),
        as_of_bj=today_bj.isoformat(),
        items=items,
    )


def refresh_macro_indicators(
    owner: str,
    *,
    fetch_bars_fn: Callable[..., list[pe.PriceBarRecord]] | None = None,
) -> tuple[MacroIndicatorsResponse, list[str]]:
    """Explicit user-triggered refresh of ^VIX, ^TNX, DX-Y.NYB via gateway & HistoricalPriceBar cache."""
    today_bj = pnl_calendar.bj_today()
    date_from = today_bj - timedelta(days=MACRO_LOOKBACK_CALENDAR_DAYS)
    eff_fetch = fetch_bars_fn or pe.fetch_yahoo_daily_bars

    fetched_all: list[pe.PriceBarRecord] = []
    warnings: list[str] = []

    # 1. Fetch strictly outside DB transactions
    for spec in MACRO_INDICATOR_SPECS:
        try:
            bars = eff_fetch(
                spec.symbol,
                market=spec.market,
                date_from=date_from,
                date_to=today_bj,
                currency=spec.currency,
            )
            valid_bars = [
                b
                for b in bars
                if b.close_price is not None and spec.min_sane <= b.close_price <= spec.max_sane
            ]
            if not valid_bars:
                warnings.append(f'{spec.symbol} 未获取到符合单位校验区间（{spec.min_sane}~{spec.max_sane}）的有效日线。')
            else:
                fetched_all.extend(valid_bars)
        except OutboundHttpError as exc:
            warnings.append(f'{spec.symbol} 刷新失败：{exc.safe_message}')
        except Exception:
            warnings.append(f'{spec.symbol} 刷新异常，已保留本地既有缓存。')

    # 2. Short write transaction to persist daily evidence bars
    if fetched_all:
        with Session.begin() as s:
            pe.persist_price_bars(s, fetched_all)

    # 3. Return read-only refreshed snapshot
    with Session() as s:
        resp = query_macro_indicators_readonly(s, owner)
    return resp, warnings


# ---------------------------------------------------------------------------
# 2. Local Macro Calendar (data/macro_calendar.json: FOMC / CPI / PCE / NFP)
# ---------------------------------------------------------------------------

def load_macro_calendar(
    *,
    calendar_path: Path | None = None,
    series: str | None = None,
    status: str | None = None,
) -> tuple[int, str | None, str, list[MacroCalendarItem]]:
    """Load and strictly validate independently maintained local macro calendar JSON (zero network)."""
    path = calendar_path or MACRO_CALENDAR_PATH
    if not path.exists():
        return 1, None, '尚未维护本地宏观日程文件。', []
    raw = json.loads(path.read_text(encoding='utf-8'))
    schema_v = int(raw.get('schema_version') or 1)
    updated_at = str(raw.get('updated_at')) if raw.get('updated_at') else None
    note = str(raw.get('maintenance_note') or '')

    series_filter = series.strip().upper() if series and series.strip() else None
    status_filter = status.strip().lower() if status and status.strip() else None
    cur_now = now()

    items: list[MacroCalendarItem] = []
    for row in raw.get('events') or []:
        if not isinstance(row, dict):
            continue
        ser = str(row.get('series') or '').strip().upper()
        st = str(row.get('status') or 'scheduled').strip().lower()
        if ser not in VALID_MACRO_SERIES or st not in VALID_MACRO_STATUSES:
            continue
        if series_filter and ser != series_filter:
            continue

        ek = str(row.get('event_key') or '').strip()
        title = str(row.get('title') or '').strip()
        sched_raw = str(row.get('scheduled_at') or '').strip()
        if not ek or not title or not sched_raw:
            continue

        warnings: list[str] = []
        safe_src_url = normalize_public_https_url(row.get('source_url'), allow_query=True)

        # Enforce strict expected_value provenance: leave empty unless traceable HTTPS source exists!
        exp_val = str(row['expected_value']).strip() if row.get('expected_value') is not None else None
        exp_src = str(row.get('expected_source') or '').strip() or None
        exp_url = normalize_public_https_url(row.get('expected_source_url'), allow_query=True)
        if exp_val and (not exp_src or not exp_url):
            exp_val = None
            exp_src = None
            exp_url = None
            warnings.append('预期值缺少可追溯公开 HTTPS 来源，已按规则清空展示。')

        # Enforce strict per-series, per-period official release provenance (rejects generic/other-org/arbitrary URLs!)
        values_quarantined = False
        first_src_url = _validate_per_period_macro_url(row.get('first_release_source_url'), series=ser)
        rev_src_url = _validate_per_period_macro_url(row.get('revised_source_url'), series=ser)
        prev_src_url = _validate_per_period_macro_url(row.get('previous_source_url'), series=ser)

        sched_dt = _parse_iso_dt_utc(sched_raw)
        pub_at_val = str(row['published_at']).strip() if row.get('published_at') else None
        pub_dt = _parse_iso_dt_utc(pub_at_val)
        rev_at_val = str(row['revised_at']).strip() if row.get('revised_at') else None
        rev_dt = _parse_iso_dt_utc(rev_at_val)

        first_val = str(row['first_release_value']).strip() if row.get('first_release_value') is not None else None
        if first_val == '':
            first_val = None
        if first_val is not None and not first_src_url:
            first_val = None
            values_quarantined = True
            warnings.append('首次发布值缺少匹配本指标官方机构与逐期发布路径的原文链接（first_release_source_url），已清空隔离。')

        rev_val = str(row['revised_value']).strip() if row.get('revised_value') is not None else None
        if rev_val == '':
            rev_val = None
        if rev_val is not None and not rev_src_url:
            rev_val = None
            rev_at_val = None
            rev_dt = None
            values_quarantined = True
            warnings.append('修订值缺少匹配本指标官方机构与逐期发布路径的原文链接（revised_source_url），已清空隔离。')

        prev_val = str(row['previous_value']).strip() if row.get('previous_value') is not None else None
        if prev_val == '':
            prev_val = None
        effective_prev_url = prev_src_url or first_src_url
        if prev_val is not None and not effective_prev_url:
            prev_val = None
            values_quarantined = True
            warnings.append('前值缺少匹配本指标官方机构与逐期发布路径的原文链接（previous_source_url / first_release_source_url），已清空隔离。')

        # Never treat future/unreleased events or values as actually published!
        is_future_release = (
            (sched_dt is not None and sched_dt > cur_now)
            or (pub_dt is not None and pub_dt > cur_now)
        )
        if st in {'scheduled', 'rescheduled'} or is_future_release:
            had_unreleased_claim = (
                st in {'published', 'revised'}
                or first_val is not None
                or rev_val is not None
                or pub_at_val is not None
            )
            if st in {'published', 'revised'}:
                st = 'scheduled'
            if had_unreleased_claim:
                pub_at_val = None
                first_val = None
                first_src_url = None
                rev_val = None
                rev_at_val = None
                rev_src_url = None
                values_quarantined = True
                warnings.append('事件尚未到达实际发布时间，已拦截未来数值且不得写作已发布。')
        elif rev_dt is not None and rev_dt > cur_now:
            rev_val = None
            rev_at_val = None
            rev_src_url = None
            if st == 'revised':
                st = 'published' if (pub_dt is not None and pub_dt <= cur_now) else 'scheduled'
            values_quarantined = True
            warnings.append('修订时间晚于当前时间，已清空隔离未来修订值。')

        if status_filter and st != status_filter:
            continue

        if st == 'revised' and rev_val and not first_val:
            warnings.append('缺少首次发布原值记录，已标注禁止以修订值冒充首次发布。')

        std_exps = [
            str(x).strip().lower()
            for x in (row.get('standard_exposures') or [])
            if str(x).strip().lower() in STANDARD_EXPOSURE_ENUMS
        ]
        items.append(
            MacroCalendarItem(
                event_key=ek,
                series=ser,  # type: ignore[arg-type]
                title=title,
                source=str(row.get('source') or '').strip(),
                source_url=safe_src_url,
                timezone=str(row.get('timezone') or 'America/New_York').strip(),
                scheduled_at=sched_raw,
                original_scheduled_at=str(row['original_scheduled_at']) if row.get('original_scheduled_at') else None,
                reschedule_reason=str(row['reschedule_reason']) if row.get('reschedule_reason') else None,
                cancel_reason=str(row['cancel_reason']) if row.get('cancel_reason') else None,
                published_at=pub_at_val,
                status=st,  # type: ignore[arg-type]
                status_label=MACRO_STATUS_LABELS.get(st, st),
                first_release_value=first_val,
                first_release_source_url=first_src_url,
                revised_value=rev_val,
                revised_at=rev_at_val,
                revised_source_url=rev_src_url,
                previous_value=prev_val,
                previous_source_url=effective_prev_url if prev_val is not None else prev_src_url,
                expected_value=exp_val,
                expected_source=exp_src,
                expected_source_url=exp_url,
                unit=str(row.get('unit') or '').strip(),
                standard_exposures=std_exps,
                notes=str(row.get('notes') or '').strip(),
                values_quarantined=values_quarantined,
                warnings=warnings,
            )
        )

    items.sort(key=lambda x: x.scheduled_at, reverse=True)
    return schema_v, updated_at, note, items


def sync_macro_calendar_to_events(
    session,
    *,
    calendar_path: Path | None = None,
) -> dict[str, int]:
    """Local-only idempotent sync of `data/macro_calendar.json` into public N1 `news_items` & `research_events`.

    Timestamp & idempotency invariants:
    - Does NOT depend on global calendar metadata `updated_at` and NEVER uses fabricated dates (e.g. 2025-01-01).
    - Published/revised items use their real official `published_at` / `revised_at` (strictly `<= now()`).
    - Scheduled/rescheduled/cancelled items without an official publish timestamp reuse that item's own
      persisted local first-observed timestamp (explicitly labeled `local_schedule_first_observed`,
      `is_official_publish_time=False`), so changing calendar metadata `updated_at` or editing one item
      NEVER duplicates unchanged items, while changing an item's schedule/status/reading appends a new version.
    """
    _sv, _upd, _note, items = load_macro_calendar(calendar_path=calendar_path)
    stamp = now()

    synced = 0
    created_ev = 0
    updated_ev = 0
    skipped = 0

    for item in items:
        sched_dt = _parse_iso_dt_utc(item.scheduled_at)
        pub_dt = _parse_iso_dt_utc(item.published_at)
        rev_dt = _parse_iso_dt_utc(item.revised_at)
        if sched_dt is None:
            skipped += 1
            continue

        # Defense in depth: never mark a future/unreleased event as actually published or emit future values
        eff_item_status = item.status
        eff_first_val = item.first_release_value
        eff_rev_val = item.revised_value
        if eff_item_status in {'published', 'revised'} and (
            sched_dt > stamp or (pub_dt is not None and pub_dt > stamp)
        ):
            eff_item_status = 'scheduled'
            pub_dt = None
            rev_dt = None
            eff_first_val = None
            eff_rev_val = None
        elif eff_item_status in {'scheduled', 'rescheduled'}:
            eff_first_val = None
            eff_rev_val = None
            pub_dt = None
            rev_dt = None

        evidence_url = (
            item.revised_source_url
            if (eff_item_status == 'revised' and item.revised_source_url)
            else (
                item.first_release_source_url
                if (eff_item_status in {'published', 'revised'} and item.first_release_source_url)
                else item.source_url
            )
        )
        if not evidence_url:
            skipped += 1
            continue

        src_name = f'macro_cal_{item.series.lower()}'
        subj_key = f'macro:{item.series.lower()}'
        ev_status_map = {
            'scheduled': 'scheduled',
            'rescheduled': 'scheduled',
            'published': 'published',
            'revised': 'revised',
            'cancelled': 'retracted',
        }
        ev_status = ev_status_map[eff_item_status]
        corr_status = 'retracted' if eff_item_status == 'cancelled' else ('amended' if eff_item_status == 'revised' else 'original')
        rel_type = (
            'retraction'
            if eff_item_status == 'cancelled'
            else ('amendment' if eff_item_status == 'revised' else ('schedule_source' if ev_status == 'scheduled' else 'primary'))
        )

        # Look up this item's own latest persisted evidence (never depends on global calendar `updated_at`!)
        latest_existing = session.scalar(
            select(db.NewsItem)
            .where(db.NewsItem.source == src_name, db.NewsItem.external_id == item.event_key)
            .order_by(db.NewsItem.content_version.desc())
            .limit(1)
        )

        if eff_item_status == 'revised' and rev_dt is not None and rev_dt <= stamp:
            evidence_pub = rev_dt
            timestamp_basis = 'official_revised_at'
            is_official_publish_time = True
            local_first_obs_iso: str | None = None
        elif eff_item_status in {'published', 'revised'} and pub_dt is not None and pub_dt <= stamp:
            evidence_pub = pub_dt
            timestamp_basis = 'official_published_at'
            is_official_publish_time = True
            local_first_obs_iso = None
        else:
            # Schedule/local observation only: reuse this item's own recorded first-observed timestamp!
            prev_loc = (
                latest_existing.evidence_locator
                if (latest_existing is not None and isinstance(latest_existing.evidence_locator, dict))
                else {}
            )
            recorded_obs = _parse_iso_dt_utc(prev_loc.get('first_observed_at')) or (
                _parse_iso_dt_utc(latest_existing.published_at) if latest_existing is not None else None
            )
            if recorded_obs is not None and recorded_obs <= stamp:
                evidence_pub = recorded_obs
            else:
                evidence_pub = stamp
            timestamp_basis = 'local_schedule_first_observed'
            is_official_publish_time = False
            local_first_obs_iso = evidence_pub.isoformat()

        summary_parts = [f'来源：{item.source}', f'时区：{item.timezone}', f'计划时间：{item.scheduled_at}']
        if item.original_scheduled_at:
            summary_parts.append(f'原计划时间：{item.original_scheduled_at}')
        if item.reschedule_reason:
            summary_parts.append(f'改期说明：{item.reschedule_reason}')
        if eff_first_val is not None:
            summary_parts.append(f'首次发布值：{eff_first_val}{item.unit}')
        if eff_rev_val is not None:
            summary_parts.append(f'修订值：{eff_rev_val}{item.unit}')
        if item.previous_value is not None:
            summary_parts.append(f'前值：{item.previous_value}{item.unit}')
        if item.expected_value is not None and item.expected_source:
            summary_parts.append(f'预期值：{item.expected_value}{item.unit}（{item.expected_source}）')
        if item.cancel_reason:
            summary_parts.append(f'撤销说明：{item.cancel_reason}')
        summary = '；'.join(summary_parts) + '。'

        ev_locator: dict[str, Any] = {
            'series': item.series,
            'timezone': item.timezone,
            'scheduled_at': item.scheduled_at,
            'status': eff_item_status,
            'timestamp_basis': timestamp_basis,
            'is_official_publish_time': is_official_publish_time,
        }
        if local_first_obs_iso:
            ev_locator['first_observed_at'] = local_first_obs_iso
        if item.first_release_source_url and eff_first_val is not None:
            ev_locator['first_release_source_url'] = item.first_release_source_url
        if item.revised_source_url and eff_rev_val is not None:
            ev_locator['revised_source_url'] = item.revised_source_url
        if item.previous_source_url and item.previous_value is not None:
            ev_locator['previous_source_url'] = item.previous_source_url

        ni, _ni_created = ne.ingest_public_news_evidence(
            session,
            source=src_name,
            external_id=item.event_key,
            canonical_url=evidence_url,
            title=item.title,
            summary=summary,
            published_at=evidence_pub,
            evidence_locator=ev_locator,
            parser_version='macro-cal-v1',
            entity_key=subj_key,
            entity_name=f'{item.series} 宏观指标',
            correction_status=corr_status,
            is_official=True,
        )

        val_records = []
        if any(v is not None for v in (eff_first_val, eff_rev_val, item.previous_value, item.expected_value)):
            val_records.append(
                {
                    'label': f'{item.series} 读数',
                    'original_value': eff_first_val,
                    'revised_value': eff_rev_val,
                    'expected_value': item.expected_value,
                    'previous_value': item.previous_value,
                    'unit': item.unit,
                    'source': item.source,
                    'revised_at': rev_dt.isoformat() if (rev_dt and eff_rev_val is not None) else None,
                }
            )

        _ev, is_new = ne.upsert_research_event(
            session,
            event_key=item.event_key,
            subject_key=subj_key,
            subject_name=f'{item.series} 宏观发布',
            market='US',
            currency='USD',
            event_type=f'macro_{item.series.lower()}',
            title=item.title,
            summary=summary,
            scheduled_at=sched_dt,
            occurred_at=pub_dt if ev_status != 'scheduled' else None,
            status=ev_status,
            tags=list(dict.fromkeys([item.series.lower(), *item.standard_exposures])),
            payload={
                'standard_exposures': list(item.standard_exposures),
                'value_records': val_records,
                'original_scheduled_at': item.original_scheduled_at,
                'reschedule_reason': item.reschedule_reason,
                'cancel_reason': item.cancel_reason,
            },
            evidence_links=[(ni.id, rel_type, rel_type in {'primary', 'schedule_source'})],
        )
        synced += 1
        if is_new:
            created_ev += 1
        else:
            updated_ev += 1

    return {
        'synced_events': synced,
        'created_events': created_ev,
        'updated_events': updated_ev,
        'skipped_items': skipped,
    }


# ---------------------------------------------------------------------------
# 3. CN Domestic Funds (Allowlisted fundf10 HTML/JSON parser + A5 Look-Through)
#    STRICTLY ZERO JS EXECUTION, ZERO A-SHARE INTRADAY TOPIC SCRAPING!
# ---------------------------------------------------------------------------

class _PlainTableRowParser(HTMLParser):
    """Pure HTML table row/cell extractor — NEVER executes JS or outputs markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = False
        self._in_tr = False
        self._in_cell = False
        self._cur_cell: list[str] = []
        self._cur_row: list[str] = []
        self._cur_hrefs: list[str] = []
        self.rows: list[tuple[list[str], list[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {'script', 'style', 'iframe', 'object', 'embed'}:
            self._skip = True
            return
        if self._skip:
            return
        if t == 'tr':
            self._in_tr = True
            self._cur_row = []
            self._cur_hrefs = []
        elif self._in_tr and t in {'td', 'th'}:
            self._in_cell = True
            self._cur_cell = []
        elif self._in_cell and t == 'a':
            for k, v in attrs:
                if k.lower() == 'href' and v:
                    self._cur_hrefs.append(v.strip())

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {'script', 'style', 'iframe', 'object', 'embed'}:
            self._skip = False
            return
        if self._skip:
            return
        if t in {'td', 'th'} and self._in_cell:
            self._in_cell = False
            text = ' '.join(''.join(self._cur_cell).split())
            self._cur_row.append(text)
        elif t == 'tr' and self._in_tr:
            self._in_tr = False
            if any(self._cur_row):
                self.rows.append((self._cur_row, self._cur_hrefs))

    def handle_data(self, data: str) -> None:
        if self._skip or not self._in_cell:
            return
        self._cur_cell.append(data)


def classify_cn_fund_disclosure_category(title: str) -> str | None:
    """Strictly allowlist ONLY 4 CN fund disclosure categories (rejects intraday gossip/marketing)."""
    t = str(title or '').strip()
    if not t:
        return None
    if any(k in t for k in ('清盘', '终止基金合同', '基金合同终止', '持续低于', '资产净值低于', '持有人大会')):
        return 'liquidation'
    if any(k in t for k in ('分红', '收益分配', '拆分', '折算')):
        return 'dividend'
    if any(k in t for k in ('限购', '限制申购', '限制大额', '暂停申购', '暂停大额', '恢复申购', '恢复大额', '暂停赎回')):
        return 'purchase_limit'
    if any(k in t for k in ('季度报告', '季报', '中期报告', '半年报', '年度报告', '年报', '更新招募说明书', '产品资料概要')):
        return 'periodic_report'
    return None


def _parse_sane_cn_fund_date(raw_date_str: str, *, today_bj: date) -> tuple[date | None, bool]:
    """Validate announcement date string against calendar validity & sane range `[1998-01-01, today_bj]`.

    Returns `(parsed_date, is_anomalous)`.
    """
    m_d = _ISO_DATE_RE.search(str(raw_date_str or ''))
    if not m_d:
        return None, True
    try:
        parsed = date.fromisoformat(m_d.group(1))
    except ValueError:
        return None, True
    if parsed < CN_FUND_MIN_VALID_DATE or parsed > today_bj:
        return None, True
    return parsed, False


def parse_fundf10_disclosures_page(
    fund_code: str,
    raw_payload: str,
    *,
    today_bj: date | None = None,
) -> dict[str, Any]:
    """Parse one page of allowlisted CN fund disclosures WITHOUT executing any JS.

    Returns structured page metadata (`records`, `raw_row_count`, `valid_dates`, `anomalous_dates`,
    `total_count`, `page_signature`, `public_fund_name`) so callers can accurately paginate to the
    90-day boundary, reject anomalous dates, and deduplicate with row-index-free stable IDs.
    """
    code = str(fund_code or '').strip()
    if not _CN_FUND_CODE_RE.fullmatch(code):
        raise ValueError('国内基金代码必须为 6 位数字（保留前导零）。')
    text = str(raw_payload or '').strip()
    if not text:
        raise OutboundValidationError(
            domain='market',
            kind='format_changed',
            safe_message='fundf10 基金披露响应为空，已保留官方人工入口。',
            retryable=False,
        )

    eff_today = today_bj or pnl_calendar.bj_today()
    parsed_records: list[dict[str, Any]] = []
    valid_dates: list[date] = []
    anomalous_dates: list[str] = []
    row_keys: list[str] = []
    page_sig_items: list[tuple[str, str]] = []
    raw_row_count = 0
    total_count: int | None = None
    public_fund_name: str | None = None

    # Path A: Structured JSON (e.g., api.fund.eastmoney.com/f10/jjgg or offline test fixture)
    if text.startswith('{'):
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            raw_tc = obj.get('TotalCount')
            if raw_tc is None and isinstance(obj.get('Data'), dict):
                raw_tc = obj['Data'].get('TotalCount') or obj['Data'].get('total')
            if raw_tc is None:
                raw_tc = obj.get('total') or obj.get('records')
            if raw_tc is not None and not isinstance(raw_tc, bool):
                try:
                    tc_int = int(str(raw_tc).strip())
                    if tc_int >= 0:
                        total_count = tc_int
                except ValueError:
                    pass

            cand_fname = str(obj.get('FundName') or obj.get('fund_name') or '').strip()
            if cand_fname:
                public_fund_name = cand_fname[:120]

            raw_list = (
                obj.get('Data')
                if isinstance(obj.get('Data'), list)
                else (
                    (obj.get('Data') or {}).get('List')
                    if isinstance(obj.get('Data'), dict)
                    else obj.get('items')
                )
            )
            if isinstance(raw_list, list):
                for entry in raw_list[:80]:
                    if not isinstance(entry, dict):
                        continue
                    raw_row_count += 1
                    title = str(entry.get('TITLE') or entry.get('title') or '').strip()
                    if not public_fund_name:
                        efn = str(
                            entry.get('ShortTitle')
                            or entry.get('SHORTNAME')
                            or entry.get('FUNDNAME')
                            or entry.get('fund_name')
                            or ''
                        ).strip()
                        if efn:
                            public_fund_name = efn[:120]
                    raw_d = str(entry.get('PUBLISHDATEDesc') or entry.get('PUBLISHDATE') or entry.get('date') or '').strip()[:20]
                    parsed_d, is_anom = _parse_sane_cn_fund_date(raw_d, today_bj=eff_today)
                    page_sig_items.append((raw_d[:10], title[:120]))
                    if is_anom or parsed_d is None:
                        anomalous_dates.append(raw_d or 'missing')
                        continue
                    valid_dates.append(parsed_d)
                    raw_url = str(entry.get('URL') or entry.get('url') or '').strip()
                    safe_url = normalize_public_https_url(raw_url, allow_query=True) or f'https://fundf10.eastmoney.com/jjgg_{code}.html'
                    raw_upstream_id = (
                        entry.get('ID')
                        or entry.get('id')
                        or entry.get('ANNID')
                        or entry.get('INFOCODE')
                    )
                    cat = classify_cn_fund_disclosure_category(title)
                    row_keys.append(
                        _build_cn_fund_external_id(
                            code,
                            raw_id=raw_upstream_id,
                            canonical_url=safe_url,
                            date_str=parsed_d.isoformat(),
                            category=cat or 'other',
                            title=title,
                        )
                    )
                    if cat is None:
                        continue
                    ext_id = _build_cn_fund_external_id(
                        code,
                        raw_id=raw_upstream_id,
                        canonical_url=safe_url,
                        date_str=parsed_d.isoformat(),
                        category=cat,
                        title=title,
                    )
                    parsed_records.append(
                        {
                            'external_id': ext_id,
                            'category': cat,
                            'title': title[:280],
                            'date_str': parsed_d.isoformat(),
                            'canonical_url': safe_url,
                            'summary': str(entry.get('SUMMARY') or entry.get('summary') or '').strip()[:400],
                        }
                    )
                return {
                    'records': parsed_records,
                    'raw_row_count': raw_row_count,
                    'row_keys': row_keys,
                    'valid_dates': valid_dates,
                    'anomalous_dates': anomalous_dates,
                    'total_count': total_count,
                    'page_signature': tuple(page_sig_items),
                    'public_fund_name': public_fund_name,
                }

    # Path B: Plain HTML table extraction (strips scripts/JS completely, never evals!)
    html_snippet = text
    m_content = re.search(r'content\s*:\s*"((?:\\.|[^"\\])*)"', text, flags=re.DOTALL)
    if m_content:
        # Unescape simple JSON string escapes without executing anything
        html_snippet = (
            m_content.group(1)
            .replace('\\"', '"')
            .replace('\\/', '/')
            .replace('\\n', '\n')
            .replace('\\t', ' ')
        )
    m_records = re.search(r'records\s*:\s*(\d+)', text)
    if m_records:
        try:
            total_count = int(m_records.group(1))
        except ValueError:
            pass

    parser = _PlainTableRowParser()
    parser.feed(html_snippet)
    parser.close()

    if not parser.rows and '<table' not in html_snippet.lower():
        raise OutboundValidationError(
            domain='market',
            kind='format_changed',
            safe_message='fundf10 响应结构已变化（未检测到有效披露表格），已暂停自动解析并保留官方人工入口。',
            retryable=False,
        )

    for cells, hrefs in parser.rows[:80]:
        joined = ' '.join(cells)
        m_d = _ISO_DATE_RE.search(joined)
        # Skip pure header rows (no date-like token at all)
        if not m_d:
            continue
        raw_row_count += 1
        title_cand = next((c for c in cells if c and not _ISO_DATE_RE.fullmatch(c) and len(c) >= 4), '')
        page_sig_items.append((m_d.group(1), title_cand[:120]))
        parsed_d, is_anom = _parse_sane_cn_fund_date(m_d.group(1), today_bj=eff_today)
        if is_anom or parsed_d is None:
            anomalous_dates.append(m_d.group(1))
            continue
        valid_dates.append(parsed_d)
        chosen_url = f'https://fundf10.eastmoney.com/jjgg_{code}.html'
        for h in hrefs:
            full_h = f'https:{h}' if h.startswith('//') else h
            safe_h = normalize_public_https_url(full_h, allow_query=True)
            if safe_h:
                chosen_url = safe_h
                break
        cat = classify_cn_fund_disclosure_category(title_cand)
        row_keys.append(
            _build_cn_fund_external_id(
                code,
                raw_id=None,
                canonical_url=chosen_url,
                date_str=parsed_d.isoformat(),
                category=cat or 'other',
                title=title_cand,
            )
        )
        if cat is None:
            continue
        ext_id = _build_cn_fund_external_id(
            code,
            raw_id=None,
            canonical_url=chosen_url,
            date_str=parsed_d.isoformat(),
            category=cat,
            title=title_cand,
        )
        parsed_records.append(
            {
                'external_id': ext_id,
                'category': cat,
                'title': title_cand[:280],
                'date_str': parsed_d.isoformat(),
                'canonical_url': chosen_url,
                'summary': f'公募基金 {code} {CN_FUND_ALLOWLISTED_CATEGORIES[cat]}披露（发布日期 {parsed_d.isoformat()}），以管理人与证监会电子披露原文为准。',
            }
        )
    return {
        'records': parsed_records,
        'raw_row_count': raw_row_count,
        'row_keys': row_keys,
        'valid_dates': valid_dates,
        'anomalous_dates': anomalous_dates,
        'total_count': total_count,
        'page_signature': tuple(page_sig_items),
        'public_fund_name': public_fund_name,
    }


def parse_fundf10_disclosures_safely(fund_code: str, raw_payload: str) -> list[dict[str, Any]]:
    """Parse allowlisted CN fund disclosures from fundf10 response WITHOUT executing any JS."""
    return parse_fundf10_disclosures_page(fund_code, raw_payload)['records']


def fetch_fundf10_disclosures_raw(
    fund_code: str,
    page_index: int = 1,
    page_size: int = CN_FUND_PAGE_SIZE,
) -> str:
    """Fetch one page of allowlisted Eastmoney fundf10 announcements via isolated `market` gateway (zero JS execution)."""
    code = str(fund_code or '').strip()
    if not _CN_FUND_CODE_RE.fullmatch(code):
        raise ValueError('国内基金代码必须为 6 位数字。')
    eff_page = max(1, int(page_index))
    eff_size = max(1, min(50, int(page_size)))
    url = f'https://api.fund.eastmoney.com/f10/JJGG?fundcode={code}&pageIndex={eff_page}&pageSize={eff_size}&type=0'
    return gw.fetch_text(
        url,
        referer=f'https://fundf10.eastmoney.com/jjgg_{code}.html',
        timeout=8.0,
        cache_ttl=0.0,
        max_retries=1,
    )


def query_cn_funds_overview_readonly(session, owner: str) -> CnFundOverviewResponse:
    """Strictly read-only CN domestic fund overview combining cached allowlisted disclosures + A5 look-through."""
    from . import main as app_main

    tok = request_owner.set(owner)
    try:
        snap = app_main.portfolio_snapshot(session)
        hv = manual_holdings.build_holding_view(session, snap)
        ins = portfolio_insights.build_portfolio_insights(hv)

        profiles = list(
            session.scalars(select(ResearchProfile).where(ResearchProfile.owner_id == owner))
        )
        active_bindings = {
            b.asset_key: b.profile_id
            for b in session.scalars(
                select(ProfileBinding).where(
                    ProfileBinding.owner_id == owner,
                    ProfileBinding.is_active.is_(True),
                )
            )
        }
        prof_by_id = {p.id: p for p in profiles}
        refresh_by_prof = {
            r.profile_id: r
            for r in session.scalars(
                select(db.ProfileRefreshState).where(
                    db.ProfileRefreshState.owner_id == owner,
                    db.ProfileRefreshState.source == 'fundf10_cn',
                )
            )
        }

        cny_obj = next((c for c in (ins.get('currencies') or []) if c.get('currency') == 'CNY'), None)
        cny_holdings = list(cny_obj.get('assets') or []) if cny_obj else []
        cny_cash = Decimal(str(cny_obj.get('cash') or '0')) if cny_obj else Decimal(0)

        # Reuse A5 look-through on CNY holdings to associate underlying companies!
        lt_cny = lt.resolve_lookthrough_for_holdings(
            session,
            owner,
            currency='CNY',
            holdings=cny_holdings,
            cash=cny_cash,
            as_of=None,
        )
        underlying_by_parent: dict[str, list[CnFundUnderlyingLink]] = {}
        for exp in lt_cny.exposures:
            for p in exp.paths:
                if p.is_direct:
                    continue
                pk = lt.normalize_instrument_key(p.holding_key)
                underlying_by_parent.setdefault(pk, []).append(
                    CnFundUnderlyingLink(
                        child_key=exp.key,
                        child_symbol=exp.symbol,
                        child_name=exp.name,
                        effective_weight=p.effective_weight,
                        value=p.value,
                        chain=list(p.chain),
                        source=p.source,
                        disclosed_at=p.disclosed_at,
                    )
                )
        undisclosed_by_parent = {
            lt.normalize_instrument_key(u.parent_key): u for u in lt_cny.undisclosed_items
        }
        proxy_by_parent = {
            lt.normalize_instrument_key(pa.holding_key): pa for pa in lt_cny.proxy_associations
        }

        funds_out: list[CnFundOverviewItem] = []
        for asset in hv.get('assets') or []:
            if str(asset.get('market') or '').upper() != 'FUND_CN':
                continue
            code = str(asset.get('symbol') or '').strip()
            if not _CN_FUND_CODE_RE.fullmatch(code):
                continue
            akey = lt.normalize_instrument_key(str(asset['key']))
            pid = active_bindings.get(str(asset['key'])) or active_bindings.get(akey)
            prof = prof_by_id.get(pid) if pid else None
            rstate = refresh_by_prof.get(pid) if pid else None

            # Load cached allowlisted events for this fund
            ev_rows = list(
                session.scalars(
                    select(ResearchEvent)
                    .where(
                        ResearchEvent.subject_key.in_([akey, f'fund:FUND_CN:CNY:{code}']),
                        ResearchEvent.quality_status == 'passed',
                    )
                    .order_by(desc(ResearchEvent.occurred_at), desc(ResearchEvent.created_at))
                    .limit(20)
                )
            )
            disclosures: list[CnFundDisclosureEventSummary] = []
            for ev in ev_rows:
                ev_p = ev.payload if isinstance(ev.payload, dict) else {}
                cat = str(ev_p.get('cn_fund_category') or '')
                if cat not in CN_FUND_ALLOWLISTED_CATEGORIES:
                    continue
                latest_ni = session.get(db.NewsItem, ev.latest_evidence_id) if ev.latest_evidence_id else None
                safe_u = (
                    normalize_public_https_url(latest_ni.canonical_url, allow_query=True)
                    if latest_ni is not None
                    else None
                )
                disclosures.append(
                    CnFundDisclosureEventSummary(
                        event_id=ev.id,
                        category=cat,
                        category_label=CN_FUND_ALLOWLISTED_CATEGORIES[cat],
                        title=ev.title,
                        published_at=ev.occurred_at.isoformat() if ev.occurred_at else None,
                        status=ev.status,
                        canonical_url=safe_u,
                    )
                )

            u_item = undisclosed_by_parent.get(akey)
            p_item = proxy_by_parent.get(akey)
            proxy_cue = (
                f'估值代理线索：{p_item.proxy_symbol}（仅作估值参考，不代表实际成分权重）'
                if p_item is not None
                else None
            )
            wm = dict(rstate.watermark_payload or {}) if rstate else {}
            cov_complete_val = wm.get('coverage_complete') if 'coverage_complete' in wm else None
            partial_cov_val = bool(wm.get('partial_coverage', False))
            pages_fetched_val = int(wm['pages_fetched']) if wm.get('pages_fetched') is not None else None
            cov_note_val = str(wm.get('coverage_note') or '') or None
            funds_out.append(
                CnFundOverviewItem(
                    fund_code=code,
                    asset_key=akey,
                    display_name=prof.display_name if prof else (str(asset.get('name') or '') or code),
                    profile_id=pid,
                    known_value=str(asset['known_value']) if asset.get('known_value') is not None else None,
                    manual_aux_url=f'https://fund.eastmoney.com/{code}.html',
                    refresh_status=rstate.status if rstate else 'never_refreshed',
                    last_success_at=rstate.last_success_at.isoformat() if (rstate and rstate.last_success_at) else None,
                    coverage_from=rstate.coverage_from.isoformat() if (rstate and rstate.coverage_from) else None,
                    coverage_to=rstate.coverage_to.isoformat() if (rstate and rstate.coverage_to) else None,
                    coverage_complete=bool(cov_complete_val) if cov_complete_val is not None else None,
                    partial_coverage=partial_cov_val,
                    pages_fetched=pages_fetched_val,
                    coverage_note=cov_note_val,
                    failure_reason=rstate.failure_reason if rstate else None,
                    disclosures=disclosures,
                    underlying_companies=underlying_by_parent.get(akey, []),
                    undisclosed_weight=u_item.undisclosed_weight if u_item else None,
                    undisclosed_value=u_item.undisclosed_value if u_item else None,
                    proxy_cue=proxy_cue,
                )
            )

        return CnFundOverviewResponse(
            owner_fingerprint=owner_fingerprint(owner),
            allowlisted_categories=[
                {'code': k, 'label': v} for k, v in CN_FUND_ALLOWLISTED_CATEGORIES.items()
            ],
            funds=funds_out,
        )
    finally:
        request_owner.reset(tok)


def _supports_page_arg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    pos_params = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    return has_varargs or len(pos_params) >= 2


def refresh_cn_fund_disclosures(
    owner: str,
    fund_code: str,
    *,
    fetch_raw_fn: Callable[..., str] | None = None,
    max_pages: int = CN_FUND_MAX_PAGES,
    lookback_days: int = CN_FUND_LOOKBACK_DAYS,
) -> CnFundRefreshResponse:
    """Explicit user-triggered paginated refresh of allowlisted CN fund disclosures (zero JS execution).

    Strict invariants:
    - NEVER writes owner-private `ResearchProfile.display_name` into public `news_items` / `research_events`.
    - Paginates until the lookback boundary or natural last page; partial coverage or mid-pagination
      failure NEVER advances `last_success_at` / `coverage_from` / `coverage_to`.
    - Rejects anomalous/future dates and deduplicates across pages via row-index-free stable IDs.
    """
    code = str(fund_code or '').strip()
    if not _CN_FUND_CODE_RE.fullmatch(code):
        raise HTTPException(422, '国内基金代码必须为 6 位数字（保留前导零）。')

    akey = f'fund:FUND_CN:CNY:{code}'
    # Public name ONLY (strictly isolated from owner-private ResearchProfile.display_name!)
    public_fund_name = f'公募基金 {code}'

    # 1. Short read-only lookup of owner's bound profile_id (release DB before network!)
    profile_id: str | None = None
    tok = request_owner.set(owner)
    try:
        with Session() as s:
            ab = s.scalar(
                select(ProfileBinding).where(
                    ProfileBinding.owner_id == owner,
                    ProfileBinding.asset_key == akey,
                    ProfileBinding.is_active.is_(True),
                )
            )
            if ab is not None:
                profile_id = ab.profile_id
    finally:
        request_owner.reset(tok)

    # 2. Paginated fetch & safe parse outside DB transactions
    eff_fetch = fetch_raw_fn or fetch_fundf10_disclosures_raw
    supports_pages = _supports_page_arg(eff_fetch)
    eff_max_pages = max(1, min(CN_FUND_MAX_PAGES, int(max_pages)))
    eff_lookback = max(1, min(365, int(lookback_days)))

    stamp = now()
    today_bj = stamp.astimezone(BJ_TZ).date()
    cutoff_date = today_bj - timedelta(days=eff_lookback)
    cutoff_utc = datetime.combine(cutoff_date, time(0, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)

    dedup_records: list[dict[str, Any]] = []
    seen_ext_ids: set[str] = set()
    seen_raw_row_keys: set[str] = set()
    pages_fetched = 0
    total_raw_seen = 0
    cross_page_duplicate_count = 0
    expected_total_count: int | None = None
    anomalous_date_count = 0
    crossed_lookback_boundary = False
    reached_boundary = False
    partial_coverage = False
    mid_page_error: str | None = None
    warnings: list[str] = []
    prev_page_sig: tuple[tuple[str, str], ...] | None = None
    oldest_valid_date: date | None = None

    for page_idx in range(1, eff_max_pages + 1):
        try:
            raw_text = eff_fetch(code, page_idx) if supports_pages else eff_fetch(code)
            page_res = parse_fundf10_disclosures_page(code, raw_text, today_bj=today_bj)
        except OutboundHttpError as exc:
            if page_idx == 1:
                if profile_id:
                    with Session.begin() as s:
                        ne.record_profile_refresh_state(
                            s,
                            owner,
                            profile_id,
                            source='fundf10_cn',
                            status='failed',
                            failure_reason=exc.safe_message,
                            watermark_payload={
                                'fund_code': code,
                                'pages_fetched': 0,
                                'coverage_complete': False,
                                'partial_coverage': False,
                                'coverage_note': '第 1 页抓取失败，未推进成功水位。',
                            },
                        )
                return CnFundRefreshResponse(
                    owner_fingerprint=owner_fingerprint(owner),
                    fund_code=code,
                    ok=False,
                    pages_fetched=0,
                    reached_boundary=False,
                    coverage_complete=False,
                    partial_coverage=False,
                    watermark_advanced=False,
                    error_message=f'{exc.safe_message}；请直接通过证监会基金电子披露官网人工核验。',
                    warnings=['刷新失败，已保留旧成功水位，不覆盖既有证据。'],
                )
            mid_page_error = f'第 {page_idx} 页抓取失败：{exc.safe_message}'
            partial_coverage = True
            warnings.append(f'{mid_page_error}；已保留前 {pages_fetched} 页有效公告，未推进 90 天成功水位。')
            break
        except Exception:
            if page_idx == 1:
                if profile_id:
                    with Session.begin() as s:
                        ne.record_profile_refresh_state(
                            s,
                            owner,
                            profile_id,
                            source='fundf10_cn',
                            status='failed',
                            failure_reason='基金披露抓取异常',
                            watermark_payload={
                                'fund_code': code,
                                'pages_fetched': 0,
                                'coverage_complete': False,
                                'partial_coverage': False,
                                'coverage_note': '第 1 页解析异常，未推进成功水位。',
                            },
                        )
                return CnFundRefreshResponse(
                    owner_fingerprint=owner_fingerprint(owner),
                    fund_code=code,
                    ok=False,
                    pages_fetched=0,
                    reached_boundary=False,
                    coverage_complete=False,
                    partial_coverage=False,
                    watermark_advanced=False,
                    error_message='基金披露抓取或解析异常；请直接通过证监会基金电子披露官网人工核验。',
                    warnings=['刷新失败，已保留旧成功水位。'],
                )
            mid_page_error = f'第 {page_idx} 页解析异常'
            partial_coverage = True
            warnings.append(f'{mid_page_error}；已保留前 {pages_fetched} 页有效公告，未推进 90 天成功水位。')
            break

        pages_fetched += 1
        if page_res.get('public_fund_name') and public_fund_name == f'公募基金 {code}':
            public_fund_name = str(page_res['public_fund_name'])[:120]

        raw_cnt = int(page_res['raw_row_count'])
        total_raw_seen += raw_cnt
        page_anoms = list(page_res['anomalous_dates'])
        anomalous_date_count += len(page_anoms)

        page_tc = page_res.get('total_count')
        if page_tc is not None:
            tc_int = int(page_tc)
            expected_total_count = max(expected_total_count, tc_int) if expected_total_count is not None else tc_int

        cur_sig = page_res['page_signature']
        if page_idx > 1 and cur_sig and prev_page_sig == cur_sig:
            partial_coverage = True
            warnings.append(f'第 {page_idx} 页返回重复公告页，未能到达 {eff_lookback} 天覆盖边界，未推进成功水位。')
            break
        prev_page_sig = cur_sig

        for rk in page_res.get('row_keys') or []:
            if rk in seen_raw_row_keys:
                cross_page_duplicate_count += 1
            else:
                seen_raw_row_keys.add(rk)

        for rec in page_res['records']:
            eid = rec['external_id']
            if eid in seen_ext_ids:
                continue
            seen_ext_ids.add(eid)
            dedup_records.append(rec)

        p_dates: list[date] = list(page_res['valid_dates'])
        if p_dates:
            page_min_d = min(p_dates)
            if oldest_valid_date is None or page_min_d < oldest_valid_date:
                oldest_valid_date = page_min_d

        # Determine if we have genuinely reached the lookback boundary or natural end of list
        if p_dates and min(p_dates) <= cutoff_date:
            crossed_lookback_boundary = True
            reached_boundary = True
            break
        if raw_cnt == 0:
            if page_idx == 1 and (expected_total_count is None or expected_total_count == 0):
                reached_boundary = True
            elif expected_total_count is not None and len(seen_raw_row_keys) < expected_total_count:
                reached_boundary = False
                partial_coverage = True
                if cross_page_duplicate_count > 0:
                    warnings.append(
                        f'翻页存在 {cross_page_duplicate_count} 条跨页重复记录，仅取得 {len(seen_raw_row_keys)}/{expected_total_count} 条独立记录且未到达 {eff_lookback} 天边界，存在缺口风险，已保留有效公告但未推进成功水位。'
                    )
                else:
                    warnings.append(
                        f'上游声明总计 {expected_total_count} 条，但第 {page_idx} 页提前返回空页（仅取得 {len(seen_raw_row_keys)} 条独立记录且未到达 {eff_lookback} 天边界），无法确认完整覆盖，未推进成功水位。'
                    )
            else:
                reached_boundary = True
            break
        if expected_total_count is not None and len(seen_raw_row_keys) >= expected_total_count:
            reached_boundary = True
            break
        if raw_cnt < CN_FUND_PAGE_SIZE and expected_total_count is None:
            reached_boundary = True
            break
        if not supports_pages:
            # Single-page stub returned without reaching the lookback boundary or declared total_count
            partial_coverage = True
            warnings.append(
                f'当前仅抓取 1 页（{len(seen_raw_row_keys)} 条独立记录），最早公告日期为 {oldest_valid_date.isoformat() if oldest_valid_date else "未知"}，未到达 {eff_lookback} 天边界，未推进成功水位。'
            )
            break

    # Strict post-loop completeness guards:
    # 1. Total shortfall before 90-day boundary (e.g. premature empty/short page or cross-page duplicate gap)
    if (
        expected_total_count is not None
        and not crossed_lookback_boundary
        and len(seen_raw_row_keys) < expected_total_count
    ):
        reached_boundary = False
        partial_coverage = True
        if not any('独立记录' in w or '缺口' in w or '提前返回空页' in w for w in warnings):
            if cross_page_duplicate_count > 0:
                warnings.append(
                    f'翻页存在 {cross_page_duplicate_count} 条跨页重复记录，仅取得 {len(seen_raw_row_keys)}/{expected_total_count} 条独立记录且未到达 {eff_lookback} 天边界，存在缺口风险，已保留有效公告但未推进成功水位。'
                )
            else:
                warnings.append(
                    f'上游声明总计 {expected_total_count} 条，但仅取得 {len(seen_raw_row_keys)} 条独立记录且未到达 {eff_lookback} 天边界，无法确认完整覆盖，未推进成功水位。'
                )

    if not reached_boundary and not mid_page_error:
        partial_coverage = True
        if not any('未到达' in w or '未能到达' in w for w in warnings):
            warnings.append(
                f'已达单次分页上限（{pages_fetched} 页），最早仅覆盖至 {oldest_valid_date.isoformat() if oldest_valid_date else "未知"}，未到达 {eff_lookback} 天边界，未推进成功水位。'
            )

    # 2. Any anomalous/future/unparseable date invalidates provable complete coverage (preserve valid items!)
    if anomalous_date_count > 0:
        reached_boundary = False
        partial_coverage = True
        warnings.append(
            f'检测到 {anomalous_date_count} 条日期格式异常或未来日期记录，已跳过且无法证明完整覆盖，未推进成功水位。'
        )

    coverage_complete = bool(
        reached_boundary
        and not partial_coverage
        and mid_page_error is None
        and anomalous_date_count == 0
    )
    watermark_advanced = False

    # 3. Short transactional persistence into public N1 evidence & events
    ingested = 0
    dedup = 0
    cats_seen: list[str] = []
    final_cov_from_iso: str | None = None
    final_cov_to_iso: str | None = None

    with Session.begin() as s:
        # Batch-load existing earliest published_at per (external_id, announcement_date_bj)
        # so replays before/across 16:00 BJ reuse the original first-seen timestamp without N+1 queries,
        # while remaining compatible with legacy rows and preserving genuine revisions (title/summary/date change).
        ext_ids = sorted({str(rec['external_id']) for rec in dedup_records if rec.get('external_id')})
        existing_pub_by_ext_date: dict[tuple[str, str], datetime] = {}
        if ext_ids:
            existing_rows = s.execute(
                select(
                    db.NewsItem.external_id,
                    db.NewsItem.published_at,
                    db.NewsItem.evidence_locator,
                    db.NewsItem.content_version,
                )
                .where(
                    db.NewsItem.source == 'fundf10_cn',
                    db.NewsItem.external_id.in_(ext_ids),
                )
                .order_by(db.NewsItem.external_id.asc(), db.NewsItem.content_version.asc())
            ).all()
            for ex_ext_id, ex_pub_at, ex_loc, _ex_cv in existing_rows:
                if ex_pub_at is None:
                    continue
                pub_utc = (
                    ex_pub_at.astimezone(timezone.utc)
                    if ex_pub_at.tzinfo is not None
                    else ex_pub_at.replace(tzinfo=timezone.utc)
                )
                loc_date = str(ex_loc.get('date') or '').strip() if isinstance(ex_loc, dict) else ''
                if not loc_date:
                    loc_date = pub_utc.astimezone(BJ_TZ).date().isoformat()
                key = (str(ex_ext_id), loc_date)
                if key not in existing_pub_by_ext_date:
                    existing_pub_by_ext_date[key] = pub_utc

        for rec in dedup_records:
            pub_d, is_anom = _parse_sane_cn_fund_date(rec['date_str'], today_bj=today_bj)
            if is_anom or pub_d is None:
                continue
            existing_pub = existing_pub_by_ext_date.get((str(rec['external_id']), pub_d.isoformat()))
            if existing_pub is not None:
                pub_dt = existing_pub
            else:
                pub_dt = datetime.combine(pub_d, time(16, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)
                if pub_dt > stamp:
                    pub_dt = stamp
            cat = rec['category']
            if cat not in cats_seen:
                cats_seen.append(cat)

            ni, created = ne.ingest_public_news_evidence(
                s,
                source='fundf10_cn',
                external_id=rec['external_id'],
                canonical_url=rec['canonical_url'],
                title=rec['title'],
                summary=rec['summary'] or f'公募基金 {code} {CN_FUND_ALLOWLISTED_CATEGORIES[cat]}公告。',
                published_at=pub_dt,
                fetched_at=stamp,
                evidence_locator={'fund_code': code, 'category': cat, 'date': rec['date_str']},
                parser_version='fundf10-cn-v2',
                entity_key=akey,
                entity_name=public_fund_name,
                is_official=False,
                payload={
                    'fund_code': code,
                    'cn_fund_category': cat,
                    'original_evidence_url': 'https://eid.csrc.gov.cn/fund/disclose/index.html',
                    'timestamp_precision': 'date',
                    'timestamp_basis': 'fund_estimated_date',
                },
            )
            if created:
                ingested += 1
            else:
                dedup += 1
            ne.upsert_research_event(
                s,
                event_key=f'cnfund:{code}:{rec["external_id"]}'[:190],
                subject_key=akey,
                subject_name=public_fund_name,
                market='FUND_CN',
                currency='CNY',
                event_type=f'cn_fund_{cat}',
                title=rec['title'],
                summary=rec['summary'] or f'公募基金 {code} {CN_FUND_ALLOWLISTED_CATEGORIES[cat]}公告。',
                occurred_at=pub_dt,
                tags=['cn_fund', cat],
                payload={
                    'cn_fund_category': cat,
                    'fund_code': code,
                    'timestamp_precision': 'date',
                    'timestamp_basis': 'fund_estimated_date',
                },
                evidence_links=[(ni.id, 'primary', True)],
            )

        if profile_id:
            if coverage_complete:
                cov_note = f'已完成 {pages_fetched} 页翻页并到达 {eff_lookback} 天覆盖边界。'
                r_row = ne.record_profile_refresh_state(
                    s,
                    owner,
                    profile_id,
                    source='fundf10_cn',
                    status='ok_with_events' if dedup_records else 'ok_no_new',
                    last_success_at=stamp,
                    last_attempt_at=stamp,
                    coverage_from=cutoff_utc,
                    coverage_to=stamp,
                    watermark_payload={
                        'fund_code': code,
                        'ingested': ingested,
                        'dedup': dedup,
                        'pages_fetched': pages_fetched,
                        'reached_boundary': True,
                        'coverage_complete': True,
                        'partial_coverage': False,
                        'anomalous_date_count': anomalous_date_count,
                        'oldest_date_seen': oldest_valid_date.isoformat() if oldest_valid_date else None,
                        'coverage_note': cov_note,
                    },
                )
                watermark_advanced = True
                final_cov_from_iso = r_row.coverage_from.isoformat() if r_row.coverage_from else None
                final_cov_to_iso = r_row.coverage_to.isoformat() if r_row.coverage_to else None
            else:
                # Partial coverage or mid-pagination failure: NEVER advance last_success_at / coverage_from / coverage_to!
                reason_text = mid_page_error or (
                    f'仅完成 {pages_fetched} 页部分抓取（未到达 {eff_lookback} 天边界），已保留旧成功水位。'
                )
                r_row = ne.record_profile_refresh_state(
                    s,
                    owner,
                    profile_id,
                    source='fundf10_cn',
                    status='failed',
                    last_attempt_at=stamp,
                    failure_reason=reason_text,
                    watermark_payload={
                        'fund_code': code,
                        'ingested': ingested,
                        'dedup': dedup,
                        'pages_fetched': pages_fetched,
                        'reached_boundary': False,
                        'coverage_complete': False,
                        'partial_coverage': True,
                        'anomalous_date_count': anomalous_date_count,
                        'oldest_date_seen': oldest_valid_date.isoformat() if oldest_valid_date else None,
                        'coverage_note': reason_text,
                    },
                )
                watermark_advanced = False
                final_cov_from_iso = r_row.coverage_from.isoformat() if r_row.coverage_from else None
                final_cov_to_iso = r_row.coverage_to.isoformat() if r_row.coverage_to else None
            ne.recompute_owner_event_matches(s, owner)

    return CnFundRefreshResponse(
        owner_fingerprint=owner_fingerprint(owner),
        fund_code=code,
        ok=coverage_complete,
        ingested_items=ingested,
        deduplicated_items=dedup,
        categories_seen=cats_seen,
        pages_fetched=pages_fetched,
        reached_boundary=reached_boundary,
        coverage_complete=coverage_complete,
        partial_coverage=partial_coverage,
        watermark_advanced=watermark_advanced,
        anomalous_date_count=anomalous_date_count,
        coverage_from=final_cov_from_iso,
        coverage_to=final_cov_to_iso,
        warnings=warnings,
        error_message=mid_page_error if mid_page_error else (
            f'基金 {code} 仅部分覆盖（抓取 {pages_fetched} 页，未到达 {eff_lookback} 天边界），未推进成功水位。'
            if partial_coverage
            else None
        ),
    )


# ---------------------------------------------------------------------------
# 4. Crypto Spot Context (VERIFIED_CRYPTO_DIRECTORY + Macro Calendar + Volatility)
# ---------------------------------------------------------------------------

def _compute_crypto_realized_vol_readonly(session, symbol: str, today_bj: date) -> tuple[str | None, str | None, int, str | None]:
    """Compute 250-day annualized realized volatility & percentile strictly from cached `HistoricalPriceBar`."""
    import math

    rows = list(
        session.scalars(
            select(HistoricalPriceBar)
            .where(
                HistoricalPriceBar.market == 'CRYPTO',
                HistoricalPriceBar.symbol.in_([symbol, f'{symbol}-USDT', f'{symbol}-USD']),
                HistoricalPriceBar.trading_date <= today_bj,
            )
            .order_by(HistoricalPriceBar.trading_date.desc(), HistoricalPriceBar.version.desc())
            .limit(400)
        )
    )
    by_day: dict[date, Decimal] = {}
    for r in rows:
        if r.trading_date not in by_day and r.close_price is not None and r.close_price > 0:
            by_day[r.trading_date] = Decimal(r.close_price)
        if len(by_day) >= 260:
            break
    ordered = sorted(by_day.keys())
    if len(ordered) < 25:
        return None, None, len(ordered), (ordered[-1].isoformat() if ordered else None)

    log_rets: list[float] = []
    for i in range(1, len(ordered)):
        p0 = float(by_day[ordered[i - 1]])
        p1 = float(by_day[ordered[i]])
        if p0 > 0 and p1 > 0:
            log_rets.append(math.log(p1 / p0))

    if len(log_rets) < 20:
        return None, None, len(ordered), ordered[-1].isoformat()

    win = 20
    rolling_vols: list[float] = []
    for i in range(win, len(log_rets) + 1):
        seg = log_rets[i - win : i]
        mean = sum(seg) / len(seg)
        var = sum((x - mean) ** 2 for x in seg) / max(1, len(seg) - 1)
        rolling_vols.append(math.sqrt(var) * math.sqrt(365.0))

    if not rolling_vols:
        return None, None, len(ordered), ordered[-1].isoformat()

    latest_v = rolling_vols[-1]
    pct = sum(1 for v in rolling_vols if v <= latest_v) / len(rolling_vols)
    return (
        _fmt_dec(Decimal(str(latest_v)), 4),
        _fmt_dec(Decimal(str(pct)), 4),
        len(ordered),
        ordered[-1].isoformat(),
    )


def query_crypto_context_readonly(session, owner: str) -> CryptoContextResponse:
    """Strictly read-only crypto spot context: verified directory, macro calendar & volatility percentiles."""
    from . import main as app_main

    tok = request_owner.set(owner)
    try:
        today_bj = pnl_calendar.bj_today()
        snap = app_main.portfolio_snapshot(session)
        hv = manual_holdings.build_holding_view(session, snap)

        holdings_out: list[CryptoHoldingContextItem] = []
        seen_keys: set[str] = set()
        for asset in hv.get('assets') or []:
            if str(asset.get('asset_type') or '').lower() != 'crypto' or str(asset.get('market') or '').upper() != 'CRYPTO':
                continue
            akey = str(asset.get('key') or '')
            if akey in seen_keys:
                continue
            seen_keys.add(akey)

            # Enforce P0a boundary: derivatives and stock tokens NEVER inherit spot project directory!
            is_deriv, c_tag = news_desk._extract_asset_flags(asset)
            if is_deriv or c_tag == 'stock_token':
                holdings_out.append(
                    CryptoHoldingContextItem(
                        symbol=str(asset.get('symbol') or ''),
                        asset_key=akey,
                        display_name=str(asset.get('symbol') or ''),
                        currency=str(asset.get('currency') or 'USD'),
                        verified_in_directory=False,
                        gap_note='合约/衍生品或股票代币不继承现货项目官方入口。',
                    )
                )
                continue

            sym = news_desk._extract_canonical_code(asset)
            dir_specs = news_desk.VERIFIED_CRYPTO_DIRECTORY.get(sym) if asset.get('confirmed') else None
            entries = [
                CryptoDirectoryEntry(
                    institution=sp['institution'],
                    url=sp['url'],
                    scope=sp['scope'],
                )
                for sp in (dir_specs or [])
                if normalize_public_https_url(sp['url'])
            ]
            vol_val, vol_pct, vol_n, vol_asof = _compute_crypto_realized_vol_readonly(session, sym, today_bj)
            holdings_out.append(
                CryptoHoldingContextItem(
                    symbol=sym,
                    asset_key=akey,
                    display_name=str(asset.get('name') or sym),
                    currency=str(asset.get('currency') or 'USD'),
                    verified_in_directory=bool(entries),
                    official_entries=entries,
                    realized_vol_250d=vol_val,
                    vol_percentile_250d=vol_pct,
                    vol_sample_days=vol_n,
                    vol_as_of_date=vol_asof,
                    gap_note=(
                        None
                        if entries
                        else f'现货代码 {sym} 暂未收录于 VERIFIED_CRYPTO_DIRECTORY，禁止猜测构造官网链接。'
                    ),
                )
            )

        macro_ind = query_macro_indicators_readonly(session, owner)
        _sv, _upd, _note, cal_items = load_macro_calendar()
        relevant_cal = [
            it
            for it in cal_items
            if it.status != 'cancelled'
            and (
                'crypto_spot' in it.standard_exposures
                or 'us_liquidity' in it.standard_exposures
                or 'us_rates' in it.standard_exposures
            )
        ][:8]

        return CryptoContextResponse(
            owner_fingerprint=owner_fingerprint(owner),
            holdings=holdings_out,
            macro_indicators=macro_ind.items,
            upcoming_macro_events=relevant_cal,
        )
    finally:
        request_owner.reset(tok)


# ---------------------------------------------------------------------------
# FastAPI Routes (Mounted under `local_access` in main.py)
# ---------------------------------------------------------------------------

class MacroIndicatorsRefreshResponse(BaseModel):
    model_config = ConfigDict(extra='forbid')

    snapshot: MacroIndicatorsResponse
    warnings: list[str] = Field(default_factory=list)


@router.get('/macro/indicators', response_model=MacroIndicatorsResponse)
def get_macro_indicators_endpoint():
    owner = require_active_owner()
    with Session() as s:
        return query_macro_indicators_readonly(s, owner)


@router.post('/macro/indicators/refresh', response_model=MacroIndicatorsRefreshResponse)
def refresh_macro_indicators_endpoint():
    owner = require_active_owner()
    throttle('macro-indicators-refresh:' + owner, 6, 60)
    snap, warnings = refresh_macro_indicators(owner)
    return MacroIndicatorsRefreshResponse(snapshot=snap, warnings=warnings)


@router.get('/macro/calendar', response_model=MacroCalendarResponse)
def get_macro_calendar_endpoint(
    series: str | None = Query(default=None, max_length=16),
    status: str | None = Query(default=None, max_length=24),
):
    owner = require_active_owner()
    sv, upd, note, items = load_macro_calendar(series=series, status=status)
    return MacroCalendarResponse(
        owner_fingerprint=owner_fingerprint(owner),
        schema_version=sv,
        updated_at=upd,
        maintenance_note=note,
        items=items,
    )


@router.post('/macro/calendar/sync', response_model=MacroCalendarSyncResponse)
def sync_macro_calendar_endpoint():
    owner = require_active_owner()
    throttle('macro-calendar-sync:' + owner, 10, 60)
    try:
        with Session.begin() as s:
            stats = sync_macro_calendar_to_events(s)
    except ProgrammingError as exc:
        if ne._is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        raise
    return MacroCalendarSyncResponse(owner_fingerprint=owner_fingerprint(owner), **stats)


@router.get('/cn-funds/overview', response_model=CnFundOverviewResponse)
def get_cn_funds_overview_endpoint():
    owner = require_active_owner()
    try:
        with Session() as s:
            return query_cn_funds_overview_readonly(s, owner)
    except ProgrammingError as exc:
        if ne._is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        raise


@router.post('/cn-funds/{fund_code}/refresh', response_model=CnFundRefreshResponse)
def refresh_cn_fund_disclosures_endpoint(fund_code: str):
    owner = require_active_owner()
    throttle('cn-fund-refresh:' + owner, 10, 60)
    try:
        return refresh_cn_fund_disclosures(owner, fund_code)
    except ProgrammingError as exc:
        if ne._is_missing_n1_table_error(exc):
            raise HTTPException(503, '消息证据与事件表尚未初始化，请先运行数据库升级（迁移 0010）后重试。') from None
        raise


@router.get('/crypto/context', response_model=CryptoContextResponse)
def get_crypto_context_endpoint():
    owner = require_active_owner()
    with Session() as s:
        return query_crypto_context_readonly(s, owner)
