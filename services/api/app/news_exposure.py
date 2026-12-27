"""N3 Portfolio-event association, 3-path deduplicated exposure, observation windows, verification & review markers.

Strict invariants:
- Strictly read-only, zero external network requests, Decimal-exact math throughout.
- Three association paths:
  1. Direct (`direct`): active `ProfileBinding` and canonical `asset_key` / confirmed CIK.
  2. Look-through (`lookthrough`): reuses A5 `analytics.lookthrough` multi-layer disclosed weights
     multiplied across layers with explicit undisclosed-share tracking.
  3. Macro channel (`macro_channel`): uses ONLY confirmed `standard_exposures` enums (NEVER free
     research `tags`, which remain strictly for local search/filtering).
- Deduplication per original holding:
  - Example: portfolio same-currency denominator = 10,000; direct holding X = 500; ETF = 2,000
    with X weight 5% (= 100) -> known exposure = (500 + 100) / 10,000 = 6%.
  - If the same ETF ALSO hits a macro/theme standard exposure enum, it adds ZERO extra exposure
    amount (`deduplicated=True`).
- Historical vs current holdings alignment:
  - Historical events attempt point-in-time historical holdings (`resolve_holdings_for_as_of`);
    when historical holdings are missing, explicitly labels "按当前持仓关联（历史持仓缺失）".
- Market-specific observation windows:
  - US after-hours / holiday -> next full US trading session via `market_sessions`.
  - CN off-exchange funds -> next available official NAV date (15:00 BJ cutoff).
  - Crypto -> explicit 24h UTC/BJ observation window.
- Non-causation:
  - Exposure correlation is NEVER interpreted as expected loss.
  - PnL calendar and weekly/monthly review markers ONLY record contemporaneous co-occurrence.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select, text
from sqlalchemy.exc import ProgrammingError

from . import db, market_sessions, pnl_calendar
from .analytics import lookthrough as lt
from .db import (
    NewsItem,
    ProfileBinding,
    ProfileRefreshState,
    ResearchEvent,
    ResearchEventEvidence,
    ResearchProfile,
    request_owner,
)
from .research_profiles import (
    STANDARD_EXPOSURE_ENUMS,
    get_profile_sec_binding,
    get_profile_standard_exposures,
)

BJ_TZ = ZoneInfo('Asia/Shanghai')
NY_TZ = ZoneInfo('America/New_York')

CORRELATION_DISCLAIMER = (
    '关联暴露按原始持仓去重统计已知与未披露敞口分布，仅用于风险与信息覆盖观察，'
    '相关性不能解释为预期损失或未来涨跌。'
)
CONTEMPORANEOUS_DISCLAIMER = (
    '以下事件仅按市场观察窗口与持仓敞口做同期共现标记，共现不代表因果，'
    '不构成收益涨跌的归因解释。'
)

MACRO_CHANNEL_TEMPLATES: dict[str, dict[str, str]] = {
    'us_rates': {
        'channel': 'rates',
        'channel_label': '利率 / 久期渠道',
        'explanation': '通过无风险利率曲线与久期折现率传导，影响美债、现金类及长久期资产估值敏感度。',
    },
    'us_inflation': {
        'channel': 'inflation',
        'channel_label': '通胀预期渠道',
        'explanation': '通过通胀读数与美联储利率路径预期传导，影响名义利率与实际收益率。',
    },
    'usd_fx': {
        'channel': 'fx',
        'channel_label': '汇率折算渠道',
        'explanation': '通过美元强弱与跨境汇率折算传导，影响非美元资产与跨币种收入折算。',
    },
    'us_liquidity': {
        'channel': 'liquidity',
        'channel_label': '美元流动性渠道',
        'explanation': '通过融资成本、信用利差与流动性松紧传导，影响风险资产估值波动背景。',
    },
    'us_equity_broad': {
        'channel': 'equity_beta',
        'channel_label': '美股宽基贝塔渠道',
        'explanation': '通过美股整体风险偏好与指数权重结构传导。',
    },
    'us_tech_ai': {
        'channel': 'equity_theme',
        'channel_label': '美股科技 / AI 主题渠道',
        'explanation': '通过科技产业链资本开支、盈利预期与高久期成长估值渠道传导。',
    },
    'us_treasury_short': {
        'channel': 'rates',
        'channel_label': '美债短久期渠道',
        'explanation': '通过政策利率与短期国债收益率直接影响票息与再投资收益。',
    },
    'us_treasury_long': {
        'channel': 'rates',
        'channel_label': '美债长久期渠道',
        'explanation': '通过长期利率变动与较高久期敏感度传导。',
    },
    'cn_equity': {
        'channel': 'equity_beta',
        'channel_label': '中国权益渠道',
        'explanation': '通过中国宏观政策、国内流动性与 A 股风险偏好传导。',
    },
    'cn_rates': {
        'channel': 'rates',
        'channel_label': '中国利率渠道',
        'explanation': '通过国内货币政策与债券收益率曲线传导。',
    },
    'hk_equity': {
        'channel': 'equity_beta',
        'channel_label': '港股离岸权益渠道',
        'explanation': '同时受中国基本面与美元离岸流动性渠道影响。',
    },
    'crypto_spot': {
        'channel': 'liquidity',
        'channel_label': '加密现货与流动性渠道',
        'explanation': '受全球美元流动性、监管进展与 24 小时市场波动背景影响。',
    },
    'commodities_energy': {
        'channel': 'commodities',
        'channel_label': '能源 / 大宗商品渠道',
        'explanation': '通过供需变化与通胀预期传导。',
    },
    'gold_precious': {
        'channel': 'rates_fx',
        'channel_label': '黄金 / 实际利率渠道',
        'explanation': '通过实际利率、美元指数与避险需求渠道传导。',
    },
}


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_dec(val: Decimal | None, places: int = 6) -> str | None:
    if val is None or not val.is_finite():
        return None
    q = Decimal('1').scaleb(-places)
    v = val.quantize(q, rounding=ROUND_HALF_UP)
    if v == 0:
        return '0'
    return format(v.normalize(), 'f')


def _parse_dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _is_missing_n1_table_error(exc: BaseException) -> bool:
    orig = getattr(exc, 'orig', None)
    if orig is not None and type(orig).__name__ == 'UndefinedTable':
        return True
    msg = str(exc).lower()
    return ('undefinedtable' in msg or 'does not exist' in msg) and any(
        t in msg
        for t in (
            'news_items',
            'research_events',
            'research_event_evidences',
            'profile_event_matches',
            'profile_refresh_states',
        )
    )


# ---------------------------------------------------------------------------
# Response Schemas
# ---------------------------------------------------------------------------

class EventExposurePathItem(BaseModel):
    model_config = ConfigDict(extra='forbid')

    holding_key: str
    holding_symbol: str
    holding_name: str = ''
    path_type: Literal['direct', 'lookthrough', 'macro_channel']
    path_type_label: str
    raw_holding_value: str
    effective_weight: str
    effective_value: str
    effective_ratio: str | None = None
    deduplicated: bool = False
    deduplication_note: str | None = None
    chain: list[str] = Field(default_factory=list)
    disclosure_source: str | None = None
    disclosed_at: str | None = None
    standard_exposure_codes: list[str] = Field(default_factory=list)
    channel_explanation: str | None = None


class EventUndisclosedExposureItem(BaseModel):
    model_config = ConfigDict(extra='forbid')

    holding_key: str
    holding_symbol: str
    undisclosed_weight: str
    undisclosed_value: str
    undisclosed_ratio: str | None = None
    reason: str


class EventExposureProjection(BaseModel):
    model_config = ConfigDict(extra='forbid')

    event_id: str
    currency: str
    as_of: str
    holdings_as_of: str
    holdings_basis: Literal['historical_as_of', 'current_portfolio', 'current_holdings_fallback', 'no_holdings']
    holdings_basis_label: str
    denominator_value: str
    denominator_basis: str = 'portfolio_same_currency_total'
    denominator_label: str = '全组合同币种总市值（含已估值持仓与现金）'
    known_exposure_value: str
    known_exposure_ratio: str | None = None
    direct_exposure_value: str = '0'
    lookthrough_exposure_value: str = '0'
    macro_channel_value: str = '0'
    macro_channel_ratio: str | None = None
    undisclosed_value: str = '0'
    undisclosed_ratio: str | None = None
    unvalued_holding_count: int = 0
    is_pre_event_scope: bool = False
    paths: list[EventExposurePathItem] = Field(default_factory=list)
    undisclosed_items: list[EventUndisclosedExposureItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    correlation_disclaimer: str = CORRELATION_DISCLAIMER


class EventObservationWindow(BaseModel):
    model_config = ConfigDict(extra='forbid')

    market: str
    rule: Literal[
        'us_regular_session',
        'us_after_hours_next_session',
        'cn_fund_official_nav',
        'crypto_24h_window',
        'equity_regular_session',
        'equity_after_hours_next_session',
        'scheduled_pre_event',
    ]
    observation_date_bj: str
    label: str
    detail: str
    window_start_utc: str | None = None
    window_end_utc: str | None = None


class EventValueRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')

    label: str
    original_value: str | None = None
    revised_value: str | None = None
    expected_value: str | None = None
    previous_value: str | None = None
    unit: str = ''
    source: str = ''
    revised_at: str | None = None


class EventVerificationSummary(BaseModel):
    model_config = ConfigDict(extra='forbid')

    status: Literal[
        'verified',
        'unverified_rumor',
        'unverified_in_window',
        'unable_to_verify_refresh_failed',
        'never_checked',
    ]
    status_label: str
    detail: str
    historical_verified: bool = False
    latest_refresh_failed: bool = False
    latest_failure_at: str | None = None
    latest_failure_detail: str | None = None
    scoped_profile_ids: list[str] = Field(default_factory=list)
    checked_sources: list[str] = Field(default_factory=list)
    coverage_from: str | None = None
    coverage_to: str | None = None
    last_success_at: str | None = None
    failure_reasons: list[str] = Field(default_factory=list)


class ContemporaneousEventMarker(BaseModel):
    model_config = ConfigDict(extra='forbid')

    event_id: str
    date_bj: str
    published_at: str | None = None
    scheduled_at: str | None = None
    title: str
    event_type: str
    status: str
    status_label: str
    subject_name: str
    observation_window_label: str
    matched_paths: list[str] = Field(default_factory=list)
    known_exposure_ratio: str | None = None
    holdings_basis_label: str = ''
    note: str = '同期事件标记（共现不代表因果）'


class ContemporaneousEventMarkersResult(BaseModel):
    model_config = ConfigDict(extra='forbid')

    items: list[ContemporaneousEventMarker] = Field(default_factory=list)
    total_matched: int = 0
    has_more: bool = False
    display_limit: int = 30
    disclaimer: str = CONTEMPORANEOUS_DISCLAIMER


# ---------------------------------------------------------------------------
# Observation Window Alignment (US After-Hours / CN Official NAV / Crypto 24h)
# ---------------------------------------------------------------------------

def _next_cn_trading_day(start_day: date, *, inclusive: bool = False) -> date:
    d = start_day if inclusive else (start_day + timedelta(days=1))
    for _ in range(30):
        if market_sessions.is_trading_day('CN_SH', d):
            return d
        d += timedelta(days=1)
    return d


def compute_observation_window(
    ev: ResearchEvent,
    *,
    effective_published_at: datetime | None = None,
) -> EventObservationWindow:
    """Compute market-specific observation window using `market_sessions` single source of truth."""
    mkt = str(ev.market or '').strip().upper()
    if not mkt:
        subj = str(ev.subject_key or '').upper()
        if subj.startswith('FUND:FUND_CN:'):
            mkt = 'FUND_CN'
        elif subj.startswith('CRYPTO:'):
            mkt = 'CRYPTO'
        elif subj.startswith('CIK:') or ':US:' in subj:
            mkt = 'US'

    if ev.status == 'scheduled' and ev.scheduled_at is not None:
        sched_u = _utc(ev.scheduled_at)
        assert sched_u is not None
        sched_bj = sched_u.astimezone(BJ_TZ)
        return EventObservationWindow(
            market=mkt or 'GLOBAL',
            rule='scheduled_pre_event',
            observation_date_bj=sched_bj.date().isoformat(),
            label=f'事前计划窗口（{sched_bj.strftime("%Y-%m-%d %H:%M")} BJ）',
            detail='事件尚未发布；当前仅展示计划时间与关联持仓范围，发布后将记录原值、修订值与核验来源。',
            window_start_utc=sched_u.isoformat(),
            window_end_utc=None,
        )

    pub_u = _utc(effective_published_at or ev.occurred_at or ev.created_at) or db.now()
    pub_bj = pub_u.astimezone(BJ_TZ)

    # 1. Crypto: 24/7 continuous market with explicit UTC/BJ observation window
    if mkt == 'CRYPTO':
        end_u = pub_u + timedelta(hours=24)
        end_bj = end_u.astimezone(BJ_TZ)
        return EventObservationWindow(
            market='CRYPTO',
            rule='crypto_24h_window',
            observation_date_bj=pub_bj.date().isoformat(),
            label=f'加密 24h 观察窗口（{pub_bj.strftime("%m-%d %H:%M")} ~ {end_bj.strftime("%m-%d %H:%M")} BJ）',
            detail=f'加密资产 7×24 连续交易；观察窗口为 {pub_u.strftime("%Y-%m-%d %H:%M")} UTC 至 {end_u.strftime("%Y-%m-%d %H:%M")} UTC。',
            window_start_utc=pub_u.isoformat(),
            window_end_utc=end_u.isoformat(),
        )

    # 2. CN off-exchange mutual fund: official NAV cut-off at 15:00 BJ
    if mkt == 'FUND_CN':
        is_td = market_sessions.is_trading_day('CN_SH', pub_bj.date())
        if is_td and (pub_bj.hour < 15 or (pub_bj.hour == 15 and pub_bj.minute == 0)):
            nav_day = pub_bj.date()
        else:
            nav_day = _next_cn_trading_day(pub_bj.date(), inclusive=False)
        return EventObservationWindow(
            market='FUND_CN',
            rule='cn_fund_official_nav',
            observation_date_bj=nav_day.isoformat(),
            label=f'场外基金官方净值日（{nav_day.isoformat()}）',
            detail=f'场外基金按可用官方净值观察（北京时间 15:00 为交易日截点），对应净值归属日 {nav_day.isoformat()}。',
            window_start_utc=pub_u.isoformat(),
            window_end_utc=datetime.combine(nav_day, time(23, 59, 59), tzinfo=BJ_TZ).astimezone(timezone.utc).isoformat(),
        )

    # 3. US & other exchange-traded equity markets via market_sessions
    cal_mkt = mkt if mkt in market_sessions.ALL_CALENDAR_MARKETS else 'US'
    tz_name = market_sessions.ALL_CALENDAR_MARKETS[cal_mkt][1]
    local_tz = ZoneInfo(tz_name)
    pub_local = pub_u.astimezone(local_tz)
    local_day = pub_local.date()

    bounds = market_sessions.get_session_bounds_utc(cal_mkt, local_day)
    if bounds is not None and pub_u <= bounds.close_utc:
        obs_day = bounds.local_day
        is_us = cal_mkt == 'US'
        return EventObservationWindow(
            market=cal_mkt,
            rule='us_regular_session' if is_us else 'equity_regular_session',
            observation_date_bj=obs_day.isoformat(),
            label=(f'美股常规交易时段（{obs_day.isoformat()}）' if is_us else f'{cal_mkt} 常规交易时段（{obs_day.isoformat()}）'),
            detail=(
                f'发布于美东常规收盘前（{pub_local.strftime("%Y-%m-%d %H:%M %Z")}），'
                f'按当日完整常规交易时段（{obs_day.isoformat()}）观察。'
                if is_us
                else f'发布于常规收盘前，按 {obs_day.isoformat()} 常规交易时段观察。'
            ),
            window_start_utc=bounds.open_utc.isoformat(),
            window_end_utc=bounds.close_utc.isoformat(),
        )

    # After-hours / weekend / market holiday -> next full regular trading session
    next_bounds = market_sessions._find_next_session_bounds(cal_mkt, local_day)
    if next_bounds is not None:
        obs_day = next_bounds.local_day
        win_start = next_bounds.open_utc.isoformat()
        win_end = next_bounds.close_utc.isoformat()
    else:
        obs_day = local_day + timedelta(days=1)
        win_start = None
        win_end = None

    is_us = cal_mkt == 'US'
    return EventObservationWindow(
        market=cal_mkt,
        rule='us_after_hours_next_session' if is_us else 'equity_after_hours_next_session',
        observation_date_bj=obs_day.isoformat(),
        label=(
            f'美股盘后/休市 → 下个完整交易时段（{obs_day.isoformat()}）'
            if is_us
            else f'{cal_mkt} 盘后/休市 → 下个完整交易时段（{obs_day.isoformat()}）'
        ),
        detail=(
            f'发布于美股盘后或休市时段（{pub_local.strftime("%Y-%m-%d %H:%M %Z")}），'
            f'按美股下个完整交易时段（{obs_day.isoformat()}）观察。'
            if is_us
            else f'发布于常规收盘后或休市日，按下个完整交易时段（{obs_day.isoformat()}）观察。'
        ),
        window_start_utc=win_start,
        window_end_utc=win_end,
    )


# ---------------------------------------------------------------------------
# Original vs Revised Value Records & Active Verification Summary
# ---------------------------------------------------------------------------

def extract_event_value_records(
    ev: ResearchEvent,
    linked_items: list[tuple[ResearchEventEvidence, NewsItem]],
) -> list[EventValueRecord]:
    """Extract structured original vs revised values (preserving original alongside revised)."""
    records: list[EventValueRecord] = []
    ev_p = ev.payload if isinstance(ev.payload, dict) else {}
    raw_vals = ev_p.get('value_records')
    if isinstance(raw_vals, list):
        for r in raw_vals[:20]:
            if not isinstance(r, dict) or not r.get('label'):
                continue
            records.append(
                EventValueRecord(
                    label=str(r['label'])[:80],
                    original_value=str(r['original_value']) if r.get('original_value') is not None else None,
                    revised_value=str(r['revised_value']) if r.get('revised_value') is not None else None,
                    expected_value=str(r['expected_value']) if r.get('expected_value') is not None else None,
                    previous_value=str(r['previous_value']) if r.get('previous_value') is not None else None,
                    unit=str(r.get('unit') or '')[:24],
                    source=str(r.get('source') or '')[:64],
                    revised_at=str(r.get('revised_at')) if r.get('revised_at') else None,
                )
            )

    # Also build from original vs amended NewsItem payloads if structured `reported_metrics` exist
    if not records and linked_items:
        by_label: dict[str, dict[str, Any]] = {}
        # Process chronologically ASC so original comes before amendment
        ordered = sorted(linked_items, key=lambda pair: (_utc(pair[1].published_at) or db.now(), pair[1].content_version))
        for _lk, ni in ordered:
            np = ni.payload if isinstance(ni.payload, dict) else {}
            rm = np.get('reported_metrics')
            if not isinstance(rm, list):
                continue
            for m in rm[:20]:
                if not isinstance(m, dict) or not m.get('label'):
                    continue
                lbl = str(m['label']).strip()[:80]
                if not lbl:
                    continue
                entry = by_label.setdefault(
                    lbl,
                    {
                        'label': lbl,
                        'original_value': None,
                        'revised_value': None,
                        'expected_value': None,
                        'previous_value': None,
                        'unit': str(m.get('unit') or '')[:24],
                        'source': ni.source,
                        'revised_at': None,
                    },
                )
                val_s = str(m['value']) if m.get('value') is not None else None
                if m.get('expected_value') is not None:
                    entry['expected_value'] = str(m['expected_value'])
                if m.get('previous_value') is not None:
                    entry['previous_value'] = str(m['previous_value'])
                if ni.correction_status == 'original' and entry['original_value'] is None:
                    entry['original_value'] = val_s
                elif ni.correction_status == 'amended':
                    if entry['original_value'] is None:
                        entry['original_value'] = str(m['original_value']) if m.get('original_value') is not None else None
                    entry['revised_value'] = val_s
                    entry['revised_at'] = (_utc(ni.published_at) or db.now()).isoformat()
                    entry['source'] = ni.source
        for entry in by_label.values():
            records.append(EventValueRecord(**entry))
    return records


def _relevant_sources_for_event(
    ev: ResearchEvent,
    linked_items: list[tuple[ResearchEventEvidence, NewsItem]],
) -> set[str]:
    """Determine the strictly scoped refresh sources relevant to `ev` (never mix unrelated sources)."""
    sources: set[str] = set()
    has_specific_official = False
    for _lk, ni in linked_items:
        src = str(ni.source or '').strip()
        if src:
            sources.add(src)
            if ni.is_official or src in {'sec_edgar', 'fundf10_cn'} or src.startswith('macro_cal_'):
                has_specific_official = True

    ev_p = ev.payload if isinstance(ev.payload, dict) else {}
    p_src = str(ev_p.get('source') or '').strip()
    if p_src:
        sources.add(p_src)
        if p_src in {'sec_edgar', 'fundf10_cn'} or p_src.startswith('macro_cal_'):
            has_specific_official = True

    subj_l = str(ev.subject_key or '').strip().lower()
    ev_type_l = str(ev.event_type or '').strip().lower()
    mkt_u = str(ev.market or '').strip().upper()

    if subj_l.startswith('cik:') or ev_type_l.startswith('sec_'):
        sources.add('sec_edgar')
    elif mkt_u == 'FUND_CN' or ev_type_l.startswith('cn_fund_') or subj_l.startswith('fund:fund_cn:'):
        sources.add('fundf10_cn')
    elif subj_l.startswith('macro:') or ev_type_l.startswith('macro_'):
        ser = subj_l.split(':', 1)[1].strip() if subj_l.startswith('macro:') else ev_type_l.replace('macro_', '', 1)
        if ser:
            sources.add(f'macro_cal_{ser}')
    elif mkt_u == 'US' or ':us:' in subj_l:
        sources.add('sec_edgar')
        if not has_specific_official:
            sources.add('default')
    elif not has_specific_official:
        sources.add('default')

    return sources


def compute_event_verification_summary(
    session,
    owner: str,
    ev: ResearchEvent,
    linked_items: list[tuple[ResearchEventEvidence, NewsItem]],
    matched_profile_ids: list[str],
) -> EventVerificationSummary:
    """Summarize checked sources, coverage window, historical verified state vs latest refresh failure.

    Strict scoping rules:
    - Queries `ProfileRefreshState` ONLY for `matched_profile_ids` AND sources relevant to `ev`.
    - When `matched_profile_ids` is empty, NEVER falls back to querying all owner refresh states.
    - Separates historical verified evidence (`historical_verified=True`) from latest refresh failure
      (`latest_refresh_failed=True`, `latest_failure_detail`, `failure_reasons`).
    """
    scoped_pids = list(dict.fromkeys(str(pid) for pid in matched_profile_ids if pid))
    relevant_sources = _relevant_sources_for_event(ev, linked_items)

    refresh_rows: list[ProfileRefreshState] = []
    if scoped_pids:
        stmt = select(ProfileRefreshState).where(
            ProfileRefreshState.owner_id == owner,
            ProfileRefreshState.profile_id.in_(scoped_pids),
        )
        if relevant_sources:
            stmt = stmt.where(ProfileRefreshState.source.in_(tuple(sorted(relevant_sources))))
        refresh_rows = list(session.scalars(stmt))

    checked_sources: list[str] = []
    for _lk, ni in linked_items:
        if ni.source and ni.source not in checked_sources:
            checked_sources.append(ni.source)
    for r in refresh_rows:
        if r.source and r.source not in checked_sources:
            checked_sources.append(r.source)

    cov_froms = [_utc(r.coverage_from) for r in refresh_rows if r.coverage_from is not None]
    cov_tos = [_utc(r.coverage_to) for r in refresh_rows if r.coverage_to is not None]
    last_oks = [_utc(r.last_success_at) for r in refresh_rows if r.last_success_at is not None]
    failed_rows = [r for r in refresh_rows if r.status == 'failed']
    failure_reasons = [
        str(r.failure_reason or '抓取失败')
        for r in failed_rows
        if r.failure_reason or r.status == 'failed'
    ]
    fail_times = [_utc(r.last_attempt_at) for r in failed_rows if r.last_attempt_at is not None]
    latest_fail_iso = max(fail_times).isoformat() if fail_times else None

    cov_from_iso = min(cov_froms).isoformat() if cov_froms else None
    cov_to_iso = max(cov_tos).isoformat() if cov_tos else None
    last_ok_iso = max(last_oks).isoformat() if last_oks else None

    all_issues = set(str(x) for x in (ev.quality_issues or []))
    for _lk, ni in linked_items:
        all_issues.update(str(x) for x in (ni.quality_issues or []))

    is_rumor_or_unverified_secondary = bool(
        all_issues & {
            'unverified_rumor_excluded_from_mainstream',
            'secondary_missing_original_evidence',
            'unverified_secondary_without_locator',
        }
    )

    if ev.quality_status == 'passed' and linked_items and not is_rumor_or_unverified_secondary:
        src_desc = '、'.join(checked_sources) if checked_sources else '官方/可核验来源'
        if failed_rows:
            fail_detail = (
                f'相关信源最近一次刷新失败（{"；".join(failure_reasons[:3])}），最新动态暂未能核验；'
                f'已保留上次成功水位（{last_ok_iso or "尚无成功记录"}）。'
            )
            return EventVerificationSummary(
                status='verified',
                status_label='历史证据已核验 · 最新刷新失败',
                detail=f'当前展示的历史证据已通过主体、时间、链接与完整性核验（来源：{src_desc}）；注意最近一次信源刷新失败，后续新变动暂无法核验。',
                historical_verified=True,
                latest_refresh_failed=True,
                latest_failure_at=latest_fail_iso,
                latest_failure_detail=fail_detail,
                scoped_profile_ids=scoped_pids,
                checked_sources=checked_sources,
                coverage_from=cov_from_iso,
                coverage_to=cov_to_iso,
                last_success_at=last_ok_iso,
                failure_reasons=failure_reasons[:5],
            )
        return EventVerificationSummary(
            status='verified',
            status_label='已核验（可追溯证据）',
            detail=f'已通过主体、时间、链接与完整性核验（来源：{src_desc}）。',
            historical_verified=True,
            latest_refresh_failed=False,
            scoped_profile_ids=scoped_pids,
            checked_sources=checked_sources,
            coverage_from=cov_from_iso,
            coverage_to=cov_to_iso,
            last_success_at=last_ok_iso,
            failure_reasons=[],
        )

    if failed_rows:
        fail_detail = (
            '最近一次相关信源抓取失败，当前无法核验该事件或传闻真伪（不得将其视作“无公告”或“已证伪”）；'
            f'已保留上次成功水位（{last_ok_iso or "尚无成功记录"}）。'
        )
        return EventVerificationSummary(
            status='unable_to_verify_refresh_failed',
            status_label='抓取失败 · 无法核验',
            detail=fail_detail,
            historical_verified=False,
            latest_refresh_failed=True,
            latest_failure_at=latest_fail_iso,
            latest_failure_detail=fail_detail,
            scoped_profile_ids=scoped_pids,
            checked_sources=checked_sources,
            coverage_from=cov_from_iso,
            coverage_to=cov_to_iso,
            last_success_at=last_ok_iso,
            failure_reasons=failure_reasons[:5],
        )

    if is_rumor_or_unverified_secondary:
        return EventVerificationSummary(
            status='unverified_rumor',
            status_label='未核实传闻 / 缺原始证据（已拦截不入主流）',
            detail=(
                '该条属于未核实传闻或缺少原始证据链接的二手报道，即使相关性较高也已拦截不进入主流事件流；'
                + (
                    f'已检查来源：{"、".join(checked_sources)}，覆盖窗口 {cov_from_iso or "—"} ~ {cov_to_iso or "—"}，'
                    f'最后成功时间 {last_ok_iso or "—"}。'
                    if checked_sources and scoped_pids
                    else '尚未在当前相关主体的官方信源中检索到对应佐证。'
                )
            ),
            historical_verified=False,
            latest_refresh_failed=False,
            scoped_profile_ids=scoped_pids,
            checked_sources=checked_sources,
            coverage_from=cov_from_iso,
            coverage_to=cov_to_iso,
            last_success_at=last_ok_iso,
            failure_reasons=[],
        )

    if last_ok_iso is not None:
        return EventVerificationSummary(
            status='unverified_in_window',
            status_label='覆盖窗口内未获官方佐证',
            detail=f'已检查来源 {"、".join(checked_sources)}（窗口 {cov_from_iso or "—"} ~ {cov_to_iso or "—"}，最后成功 {last_ok_iso}），暂未获得通过质量校验的官方佐证。',
            historical_verified=False,
            latest_refresh_failed=False,
            scoped_profile_ids=scoped_pids,
            checked_sources=checked_sources,
            coverage_from=cov_from_iso,
            coverage_to=cov_to_iso,
            last_success_at=last_ok_iso,
            failure_reasons=[],
        )

    return EventVerificationSummary(
        status='never_checked',
        status_label='尚未执行信源核验',
        detail=(
            '该事件未匹配到您当前名下的研究档案，不混用其他主体刷新记录。'
            if not scoped_pids
            else '尚未对当前相关研究档案执行对应信源刷新，当前无核验记录。'
        ),
        historical_verified=False,
        latest_refresh_failed=False,
        scoped_profile_ids=scoped_pids,
        checked_sources=checked_sources,
        coverage_from=cov_from_iso,
        coverage_to=cov_to_iso,
        last_success_at=last_ok_iso,
        failure_reasons=[],
    )


# ---------------------------------------------------------------------------
# 3-Path Deduplicated Holding Exposure Engine
# ---------------------------------------------------------------------------

def _event_standard_exposure_codes(ev: ResearchEvent) -> list[str]:
    """Extract only confirmed standard exposure enum codes declared on `ev` (never free text)."""
    ev_p = ev.payload if isinstance(ev.payload, dict) else {}
    raw_list: list[str] = []
    if isinstance(ev_p.get('standard_exposures'), list):
        raw_list.extend(str(x).strip().lower() for x in ev_p['standard_exposures'])
    if isinstance(ev.tags, list):
        raw_list.extend(str(x).strip().lower() for x in ev.tags)
    out: list[str] = []
    for code in raw_list:
        if code in STANDARD_EXPOSURE_ENUMS and code not in out:
            out.append(code)
    return out


def _resolve_target_company_keys_and_symbols(
    ev: ResearchEvent,
    profiles: list[ResearchProfile],
    active_bindings: dict[str, ProfileBinding],
) -> tuple[set[str], set[str]]:
    """Resolve canonical target asset keys & symbols for direct and look-through matching."""
    target_keys: set[str] = set()
    target_syms: set[str] = set()

    ev_subj = str(ev.subject_key or '').strip()
    ev_subj_up = ev_subj.upper()
    ev_p = ev.payload if isinstance(ev.payload, dict) else {}
    ev_ext = ev_p.get('external_ids') if isinstance(ev_p.get('external_ids'), dict) else {}

    if ev_subj and not ev_subj_up.startswith(('CIK:', 'MACRO:')):
        norm_k = lt.normalize_instrument_key(ev_subj)
        target_keys.add(norm_k)
        target_syms.add(lt.extract_symbol_from_key(norm_k))

    # Resolve target company key via owned profiles that match by confirmed CIK or direct key
    ev_cik = str(ev_ext.get('cik') or '').strip()
    if not ev_cik and ev_subj_up.startswith('CIK:'):
        ev_cik = ev_subj.split(':', 1)[1].strip()

    for prof in profiles:
        ab = active_bindings.get(prof.id)
        if ab is None or not ab.asset_key:
            continue
        bound_norm = lt.normalize_instrument_key(ab.asset_key)
        if ev_cik:
            sb = get_profile_sec_binding(prof)
            if sb and sb.get('confirmed') and str(sb.get('cik')) == ev_cik:
                target_keys.add(bound_norm)
                target_syms.add(lt.extract_symbol_from_key(bound_norm))
        elif bound_norm.upper() == ev_subj_up:
            target_keys.add(bound_norm)
            target_syms.add(lt.extract_symbol_from_key(bound_norm))

    # Also allow explicit `target_asset_key` / `target_symbol` / official SEC `tickers` on public event payload
    if ev_p.get('target_asset_key'):
        tk = lt.normalize_instrument_key(str(ev_p['target_asset_key']))
        if tk:
            target_keys.add(tk)
            target_syms.add(lt.extract_symbol_from_key(tk))
    if ev_p.get('target_symbol'):
        ts = str(ev_p['target_symbol']).strip().upper()
        if ts:
            target_syms.add(ts)
    if ev_p.get('source') == 'sec_edgar' and isinstance(ev_p.get('tickers'), list):
        for t in ev_p['tickers'][:8]:
            ts = str(t or '').strip().upper()
            if ts:
                target_syms.add(ts)

    return target_keys, {s for s in target_syms if s}


def _pick_event_currency(
    session,
    owner: str,
    ev: ResearchEvent,
    requested_currency: str | None,
    profiles: list[ResearchProfile],
) -> str:
    if requested_currency and requested_currency.strip():
        return requested_currency.strip().upper()
    if ev.currency and ev.currency.strip():
        return ev.currency.strip().upper()
    for p in profiles:
        if p.currency and p.currency.strip():
            return p.currency.strip().upper()
    return 'USD'


def compute_event_exposure_for_owner(
    session,
    owner: str,
    ev: ResearchEvent,
    *,
    currency: str | None = None,
    effective_published_at: datetime | None = None,
    profiles: list[ResearchProfile] | None = None,
    active_bindings: dict[str, ProfileBinding] | None = None,
) -> EventExposureProjection:
    """Compute strictly read-only, 3-path per-original-holding deduplicated exposure for one event."""
    tok = request_owner.set(owner)
    try:
        if profiles is None:
            profiles = list(
                session.scalars(select(ResearchProfile).where(ResearchProfile.owner_id == owner))
            )
        if active_bindings is None:
            active_bindings = {
                b.profile_id: b
                for b in session.scalars(
                    select(ProfileBinding).where(
                        ProfileBinding.owner_id == owner,
                        ProfileBinding.is_active.is_(True),
                    )
                )
            }

        eff_cur = _pick_event_currency(session, owner, ev, currency, profiles)
        today_bj = pnl_calendar.bj_today()
        is_pre_event = ev.status == 'scheduled'

        if is_pre_event:
            event_dt = _utc(ev.scheduled_at) or db.now()
            event_date_bj = event_dt.astimezone(BJ_TZ).date()
        else:
            event_dt = _utc(effective_published_at or ev.occurred_at or ev.created_at) or db.now()
            event_date_bj = event_dt.astimezone(BJ_TZ).date()

        warnings: list[str] = []
        # 1. Resolve holdings aligned with event point-in-time; if historical missing -> explicitly label current fallback!
        if is_pre_event or event_date_bj >= today_bj:
            h_res = lt.resolve_holdings_for_as_of(session, owner, currency=eff_cur, as_of=None)
            holdings_basis: Literal['historical_as_of', 'current_portfolio', 'current_holdings_fallback', 'no_holdings'] = (
                'current_portfolio' if (h_res.holdings or h_res.cash > 0) else 'no_holdings'
            )
            holdings_basis_label = (
                '按当前持仓关联（事前计划范围）' if is_pre_event else '按当前持仓关联'
            )
            lookthrough_as_of: date | None = None
        else:
            hist_res = lt.resolve_holdings_for_as_of(session, owner, currency=eff_cur, as_of=event_date_bj)
            if hist_res.available:
                h_res = hist_res
                holdings_basis = 'historical_as_of'
                holdings_basis_label = f'按事件日（{event_date_bj.isoformat()}）历史持仓关联'
                lookthrough_as_of = event_date_bj
            else:
                h_res = lt.resolve_holdings_for_as_of(session, owner, currency=eff_cur, as_of=None)
                holdings_basis = 'current_holdings_fallback' if (h_res.holdings or h_res.cash > 0) else 'no_holdings'
                holdings_basis_label = '按当前持仓关联（历史持仓缺失）'
                lookthrough_as_of = None
                warnings.append(
                    f'事件发生日（{event_date_bj.isoformat()}）的历史持仓不可恢复，当前结果按当前持仓关联，不代表事件当日实际持仓。'
                )

        # Build holding lookup & exact Decimal denominator
        holdings_by_key: dict[str, dict[str, Any]] = {}
        valued_holdings_total = Decimal(0)
        unvalued_holding_count = 0
        for h in h_res.holdings:
            hk = lt.normalize_instrument_key(str(h.get('key') or ''))
            if not hk:
                continue
            mv = _parse_dec(h.get('known_value'))
            if mv is None or mv <= 0:
                unvalued_holding_count += 1
                continue
            holdings_by_key[hk] = {
                'key': hk,
                'symbol': str(h.get('symbol') or lt.extract_symbol_from_key(hk)).strip().upper(),
                'name': str(h.get('name') or '').strip(),
                'value': mv,
            }
            valued_holdings_total += mv

        cash_val = h_res.cash if h_res.cash > 0 else Decimal(0)
        denominator = valued_holdings_total + cash_val
        if denominator <= 0:
            return EventExposureProjection(
                event_id=ev.id,
                currency=eff_cur,
                as_of=event_dt.isoformat(),
                holdings_as_of=h_res.holdings_as_of,
                holdings_basis='no_holdings',
                holdings_basis_label='当前币种无已估值持仓',
                denominator_value='0',
                known_exposure_value='0',
                known_exposure_ratio=None,
                unvalued_holding_count=unvalued_holding_count,
                is_pre_event_scope=is_pre_event,
                warnings=warnings + (['当前币种无可用持仓市值，无法计算关联暴露占比。'] if not warnings else []),
            )

        # Map bound asset_key -> ResearchProfile (for display names & confirmed standard_exposures)
        profile_by_asset_key: dict[str, ResearchProfile] = {}
        for prof in profiles:
            ab = active_bindings.get(prof.id)
            if ab is not None and ab.asset_key:
                profile_by_asset_key[lt.normalize_instrument_key(ab.asset_key)] = prof

        target_keys, target_syms = _resolve_target_company_keys_and_symbols(ev, profiles, active_bindings)
        ev_macro_codes = _event_standard_exposure_codes(ev)

        # Reuse A5 look-through engine on the exact same resolved holdings & as_of!
        lt_resp = lt.resolve_lookthrough_for_holdings(
            session,
            owner,
            currency=eff_cur,
            holdings=h_res.holdings,
            cash=cash_val,
            as_of=lookthrough_as_of,
            holdings_as_of=h_res.holdings_as_of,
            holdings_source=h_res.holdings_source,
            historical_holdings_available=True,
        )

        # Per-original-holding deduplicated accounting
        with localcontext() as ctx:
            ctx.prec = 38

            paths_out: list[EventExposurePathItem] = []
            holding_counted_value: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
            direct_total = Decimal(0)
            lookthrough_total = Decimal(0)
            macro_only_total = Decimal(0)

            # Path 1: Direct holdings (active ProfileBinding / canonical asset_key)
            for hk, hinfo in sorted(holdings_by_key.items()):
                if hk in target_keys:
                    hv = hinfo['value']
                    prof = profile_by_asset_key.get(hk)
                    hname = prof.display_name if prof is not None else hinfo['name']
                    holding_counted_value[hk] = hv
                    direct_total += hv
                    paths_out.append(
                        EventExposurePathItem(
                            holding_key=hk,
                            holding_symbol=hinfo['symbol'],
                            holding_name=hname,
                            path_type='direct',
                            path_type_label='直接持仓',
                            raw_holding_value=_fmt_dec(hv, 2) or '0',
                            effective_weight='1',
                            effective_value=_fmt_dec(hv, 2) or '0',
                            effective_ratio=_fmt_dec(hv / denominator, 6),
                            deduplicated=False,
                            chain=[hinfo['symbol']],
                        )
                    )

            # Path 2: Look-through holdings (A5 disclosed constituent weights multiplied across layers)
            if target_keys or target_syms:
                for exp_item in lt_resp.exposures:
                    ck_norm = lt.normalize_instrument_key(exp_item.key)
                    csym = str(exp_item.symbol or '').strip().upper()
                    matches_target = (ck_norm in target_keys) or (
                        bool(target_syms)
                        and csym in target_syms
                        and (not ev.market or f':{ev.market.upper()}:' in ck_norm)
                    )
                    if not matches_target:
                        continue
                    for p in exp_item.paths:
                        if p.is_direct:
                            continue
                        src_hk = lt.normalize_instrument_key(p.holding_key)
                        hinfo = holdings_by_key.get(src_hk)
                        if hinfo is None:
                            continue
                        raw_hv = hinfo['value']
                        eff_w = _parse_dec(p.effective_weight) or Decimal(0)
                        eff_v = _parse_dec(p.value)
                        if eff_v is None:
                            eff_v = raw_hv * eff_w
                        if eff_v <= 0:
                            continue

                        # Cap cumulative contribution of one original holding at raw_hv
                        already = holding_counted_value[src_hk]
                        remaining = max(Decimal(0), raw_hv - already)
                        added_v = min(eff_v, remaining)
                        prof = profile_by_asset_key.get(src_hk)
                        hname = prof.display_name if prof is not None else hinfo['name']

                        if added_v <= 0:
                            paths_out.append(
                                EventExposurePathItem(
                                    holding_key=src_hk,
                                    holding_symbol=hinfo['symbol'],
                                    holding_name=hname,
                                    path_type='lookthrough',
                                    path_type_label='穿透持仓（已去重）',
                                    raw_holding_value=_fmt_dec(raw_hv, 2) or '0',
                                    effective_weight=_fmt_dec(eff_w, 6) or '0',
                                    effective_value='0',
                                    effective_ratio='0',
                                    deduplicated=True,
                                    deduplication_note='该原始持仓已计入直接暴露，不再重复累加。',
                                    chain=list(p.chain),
                                    disclosure_source=p.source,
                                    disclosed_at=p.disclosed_at,
                                )
                            )
                            continue

                        holding_counted_value[src_hk] = already + added_v
                        lookthrough_total += added_v
                        paths_out.append(
                            EventExposurePathItem(
                                holding_key=src_hk,
                                holding_symbol=hinfo['symbol'],
                                holding_name=hname,
                                path_type='lookthrough',
                                path_type_label='穿透持仓',
                                raw_holding_value=_fmt_dec(raw_hv, 2) or '0',
                                effective_weight=_fmt_dec(eff_w, 6) or '0',
                                effective_value=_fmt_dec(added_v, 2) or '0',
                                effective_ratio=_fmt_dec(added_v / denominator, 6),
                                deduplicated=False,
                                chain=list(p.chain),
                                disclosure_source=p.source,
                                disclosed_at=p.disclosed_at,
                            )
                        )

            # Path 3: Macro channel path (ONLY confirmed `standard_exposures`, NEVER free research `tags`!)
            # Critical deduplication rule:
            # - If an original holding ALREADY matched via direct or look-through, hitting macro/theme
            #   standard exposure enums adds ZERO money (`effective_value='0', deduplicated=True`)!
            # - Even for macro-only holdings, each original holding is counted at most ONCE across all
            #   matched macro enums!
            if ev_macro_codes:
                ev_macro_set = set(ev_macro_codes)
                for hk, hinfo in sorted(holdings_by_key.items()):
                    prof = profile_by_asset_key.get(hk)
                    if prof is None:
                        continue
                    prof_exposures = get_profile_standard_exposures(prof)
                    hit_codes = [c for c in prof_exposures if c in ev_macro_set]
                    if not hit_codes:
                        continue
                    raw_hv = hinfo['value']
                    explanations = [
                        f'{MACRO_CHANNEL_TEMPLATES[c]["channel_label"]}：{MACRO_CHANNEL_TEMPLATES[c]["explanation"]}'
                        for c in hit_codes
                        if c in MACRO_CHANNEL_TEMPLATES
                    ]
                    chan_text = '；'.join(explanations)

                    already_known = holding_counted_value.get(hk, Decimal(0))
                    if already_known > 0:
                        paths_out.append(
                            EventExposurePathItem(
                                holding_key=hk,
                                holding_symbol=hinfo['symbol'],
                                holding_name=prof.display_name,
                                path_type='macro_channel',
                                path_type_label='宏观 / 主题渠道（已去重）',
                                raw_holding_value=_fmt_dec(raw_hv, 2) or '0',
                                effective_weight='0',
                                effective_value='0',
                                effective_ratio='0',
                                deduplicated=True,
                                deduplication_note='该原始持仓已计入直接/穿透暴露，命中标准暴露标签不增加金额。',
                                chain=[hinfo['symbol'], *[STANDARD_EXPOSURE_ENUMS[c] for c in hit_codes]],
                                standard_exposure_codes=hit_codes,
                                channel_explanation=chan_text,
                            )
                        )
                    else:
                        macro_only_total += raw_hv
                        paths_out.append(
                            EventExposurePathItem(
                                holding_key=hk,
                                holding_symbol=hinfo['symbol'],
                                holding_name=prof.display_name,
                                path_type='macro_channel',
                                path_type_label='宏观 / 标准暴露渠道',
                                raw_holding_value=_fmt_dec(raw_hv, 2) or '0',
                                effective_weight='1',
                                effective_value=_fmt_dec(raw_hv, 2) or '0',
                                effective_ratio=_fmt_dec(raw_hv / denominator, 6),
                                deduplicated=False,
                                deduplication_note=(
                                    '该持仓同时命中多个标准暴露枚举，已按原始持仓去重仅计一次。'
                                    if len(hit_codes) > 1
                                    else None
                                ),
                                chain=[hinfo['symbol'], *[STANDARD_EXPOSURE_ENUMS[c] for c in hit_codes]],
                                standard_exposure_codes=hit_codes,
                                channel_explanation=chan_text,
                            )
                        )

            known_total = direct_total + lookthrough_total
            # Pure macro event (no direct/look-through company hits): known exposure is the deduplicated macro exposure
            if known_total == 0 and macro_only_total > 0 and not (target_keys or target_syms):
                effective_known = macro_only_total
            else:
                effective_known = known_total

            undisclosed_total = Decimal(0)
            undisclosed_out: list[EventUndisclosedExposureItem] = []
            for u in lt_resp.undisclosed_items:
                uv = _parse_dec(u.undisclosed_value) or Decimal(0)
                if uv <= 0:
                    continue
                undisclosed_total += uv
                undisclosed_out.append(
                    EventUndisclosedExposureItem(
                        holding_key=u.parent_key,
                        holding_symbol=u.parent_symbol,
                        undisclosed_weight=u.undisclosed_weight,
                        undisclosed_value=_fmt_dec(uv, 2) or '0',
                        undisclosed_ratio=_fmt_dec(uv / denominator, 6),
                        reason=u.reason,
                    )
                )

            if undisclosed_total > 0:
                warnings.append(
                    f'组合内仍有 {_fmt_dec(undisclosed_total, 2)} {eff_cur}（{_fmt_dec((undisclosed_total / denominator) * 100, 2)}%）属于未披露 ETF/基金成分份额，未知部分可能含额外关联暴露。'
                )
            if unvalued_holding_count > 0:
                warnings.append(f'另有 {unvalued_holding_count} 项缺价持仓未计入分母，已知暴露占比仅基于已估值部分。')

            return EventExposureProjection(
                event_id=ev.id,
                currency=eff_cur,
                as_of=event_dt.isoformat(),
                holdings_as_of=h_res.holdings_as_of,
                holdings_basis=holdings_basis,
                holdings_basis_label=holdings_basis_label,
                denominator_value=_fmt_dec(denominator, 2) or '0',
                known_exposure_value=_fmt_dec(effective_known, 2) or '0',
                known_exposure_ratio=_fmt_dec(effective_known / denominator, 6),
                direct_exposure_value=_fmt_dec(direct_total, 2) or '0',
                lookthrough_exposure_value=_fmt_dec(lookthrough_total, 2) or '0',
                macro_channel_value=_fmt_dec(macro_only_total, 2) or '0',
                macro_channel_ratio=_fmt_dec(macro_only_total / denominator, 6) if macro_only_total > 0 else '0',
                undisclosed_value=_fmt_dec(undisclosed_total, 2) or '0',
                undisclosed_ratio=_fmt_dec(undisclosed_total / denominator, 6) if undisclosed_total > 0 else '0',
                unvalued_holding_count=unvalued_holding_count,
                is_pre_event_scope=is_pre_event,
                paths=paths_out,
                undisclosed_items=undisclosed_out,
                warnings=warnings,
            )
    finally:
        request_owner.reset(tok)


# ---------------------------------------------------------------------------
# Contemporaneous Event Markers for Weekly/Monthly Review & PnL Calendar
# ---------------------------------------------------------------------------

CONTEMP_SCAN_BATCH_SIZE = 200
CONTEMP_SCAN_MAX_BATCHES = 100


def _build_day_exposure_index(
    session,
    owner: str,
    *,
    currency: str,
    as_of_date: date | None,
    today_bj: date,
    is_pre_event: bool,
    profiles: list[ResearchProfile],
    active_bindings: dict[str, ProfileBinding],
) -> tuple[set[str], set[str], set[str]]:
    """Resolve and cache `(direct_keys, lookthrough_keys_and_syms, macro_codes)` for one `(currency, as_of)`."""
    if is_pre_event or as_of_date is None or as_of_date >= today_bj:
        h_res = lt.resolve_holdings_for_as_of(session, owner, currency=currency, as_of=None)
        lt_as_of: date | None = None
    else:
        hist_res = lt.resolve_holdings_for_as_of(session, owner, currency=currency, as_of=as_of_date)
        if hist_res.available:
            h_res = hist_res
            lt_as_of = as_of_date
        else:
            h_res = lt.resolve_holdings_for_as_of(session, owner, currency=currency, as_of=None)
            lt_as_of = None

    direct_keys: set[str] = set()
    for h in h_res.holdings:
        mv = _parse_dec(h.get('known_value'))
        if mv is None or mv <= 0:
            continue
        hk = lt.normalize_instrument_key(str(h.get('key') or ''))
        if hk:
            direct_keys.add(hk)

    cash_val = h_res.cash if h_res.cash > 0 else Decimal(0)
    if not direct_keys and cash_val <= 0:
        return set(), set(), set()

    lt_keys: set[str] = set()
    lt_syms: set[str] = set()
    if direct_keys:
        lt_resp = lt.resolve_lookthrough_for_holdings(
            session,
            owner,
            currency=currency,
            holdings=h_res.holdings,
            cash=cash_val,
            as_of=lt_as_of,
            holdings_as_of=h_res.holdings_as_of,
            holdings_source=h_res.holdings_source,
            historical_holdings_available=True,
        )
        for exp_item in lt_resp.exposures:
            has_indirect = any(not p.is_direct for p in exp_item.paths)
            if not has_indirect:
                continue
            ck = lt.normalize_instrument_key(exp_item.key)
            if ck:
                lt_keys.add(ck)
            cs = str(exp_item.symbol or '').strip().upper()
            if cs:
                lt_syms.add(cs)

    macro_codes: set[str] = set()
    for prof in profiles:
        ab = active_bindings.get(prof.id)
        if ab is None or not ab.asset_key:
            continue
        if lt.normalize_instrument_key(ab.asset_key) in direct_keys:
            macro_codes.update(get_profile_standard_exposures(prof))

    return direct_keys | lt_keys, lt_syms, macro_codes


def collect_contemporaneous_event_markers_paged(
    session,
    owner: str,
    *,
    currency: str | None,
    date_from: date,
    date_to: date,
    max_events: int = 30,
    batch_size: int = CONTEMP_SCAN_BATCH_SIZE,
) -> ContemporaneousEventMarkersResult:
    """Unified read-only collector for weekly/monthly review & PnL calendar contemporaneous markers.

    Scans candidate events in bounded keyset DB batches (never pre-truncating to 120 rows before
    matching!), matches against owner holdings/look-through/standard exposures first, counts all
    matched events, and returns the sorted display slice with explicit `total_matched` and `has_more`.
    """
    from .news_events import EVENT_STATUS_LABELS

    eff_limit = max(1, int(max_events))
    eff_batch = max(20, min(500, int(batch_size)))
    tok = request_owner.set(owner)
    try:
        # Pure SELECT existence check (zero SAVEPOINT emitted inside strict read-only analytics sessions!)
        if session.execute(text("SELECT to_regclass('public.research_events')")).scalar() is None:
            return ContemporaneousEventMarkersResult(
                items=[],
                total_matched=0,
                has_more=False,
                display_limit=eff_limit,
                disclaimer=CONTEMPORANEOUS_DISCLAIMER,
            )

        profiles = list(
            session.scalars(select(ResearchProfile).where(ResearchProfile.owner_id == owner))
        )
        active_bindings = {
            b.profile_id: b
            for b in session.scalars(
                select(ProfileBinding).where(
                    ProfileBinding.owner_id == owner,
                    ProfileBinding.is_active.is_(True),
                )
            )
        }

        win_start_utc = datetime.combine(date_from - timedelta(days=5), time(0, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)
        win_end_utc = datetime.combine(date_to + timedelta(days=2), time(23, 59, 59), tzinfo=BJ_TZ).astimezone(timezone.utc)
        eff_cur = currency.strip().upper() if currency and currency.strip() else None
        today_bj = pnl_calendar.bj_today()

        day_index_cache: dict[tuple[str, bool, date], tuple[set[str], set[str], set[str]]] = {}
        matched_all: list[ContemporaneousEventMarker] = []
        last_id: str | None = None

        for _batch_no in range(CONTEMP_SCAN_MAX_BATCHES):
            stmt = select(ResearchEvent).where(
                ResearchEvent.quality_status == 'passed',
                ResearchEvent.status != 'retracted',
                or_(
                    and_(
                        ResearchEvent.occurred_at.is_not(None),
                        ResearchEvent.occurred_at >= win_start_utc,
                        ResearchEvent.occurred_at <= win_end_utc,
                    ),
                    and_(
                        ResearchEvent.scheduled_at.is_not(None),
                        ResearchEvent.scheduled_at >= win_start_utc,
                        ResearchEvent.scheduled_at <= win_end_utc,
                    ),
                ),
            )
            if eff_cur:
                stmt = stmt.where(or_(ResearchEvent.currency == eff_cur, ResearchEvent.currency == ''))
            if last_id is not None:
                stmt = stmt.where(ResearchEvent.id > last_id)

            batch = list(
                session.scalars(
                    stmt.order_by(ResearchEvent.id.asc()).limit(eff_batch)
                )
            )
            if not batch:
                break
            last_id = batch[-1].id

            for ev in batch:
                obs = compute_observation_window(ev)
                try:
                    obs_d = date.fromisoformat(obs.observation_date_bj)
                except ValueError:
                    continue
                if obs_d < date_from or obs_d > date_to:
                    continue

                ev_cur = _pick_event_currency(session, owner, ev, eff_cur or ev.currency or None, profiles)
                is_pre = ev.status == 'scheduled'
                ev_dt = (
                    (_utc(ev.scheduled_at) or db.now())
                    if is_pre
                    else (_utc(ev.occurred_at or ev.created_at) or db.now())
                )
                ev_date_bj = ev_dt.astimezone(BJ_TZ).date()

                cache_key = (ev_cur, is_pre, ev_date_bj)
                if cache_key not in day_index_cache:
                    day_index_cache[cache_key] = _build_day_exposure_index(
                        session,
                        owner,
                        currency=ev_cur,
                        as_of_date=ev_date_bj,
                        today_bj=today_bj,
                        is_pre_event=is_pre,
                        profiles=profiles,
                        active_bindings=active_bindings,
                    )
                cand_keys, cand_lt_syms, cand_macros = day_index_cache[cache_key]
                if not cand_keys and not cand_lt_syms and not cand_macros:
                    continue

                # Zero-false-negative O(1) prefilter before full exposure projection
                target_keys, target_syms = _resolve_target_company_keys_and_symbols(ev, profiles, active_bindings)
                ev_macro_codes = _event_standard_exposure_codes(ev)
                maybe_hits = bool(
                    (target_keys & cand_keys)
                    or (target_syms & cand_lt_syms)
                    or (set(ev_macro_codes) & cand_macros)
                )
                if not maybe_hits:
                    continue

                exp = compute_event_exposure_for_owner(
                    session,
                    owner,
                    ev,
                    currency=ev_cur,
                    profiles=profiles,
                    active_bindings=active_bindings,
                )
                if not exp.paths:
                    continue
                path_labels = list(dict.fromkeys(p.path_type_label for p in exp.paths))
                matched_all.append(
                    ContemporaneousEventMarker(
                        event_id=ev.id,
                        date_bj=obs.observation_date_bj,
                        published_at=_utc(ev.occurred_at).isoformat() if ev.occurred_at else None,
                        scheduled_at=_utc(ev.scheduled_at).isoformat() if ev.scheduled_at else None,
                        title=ev.title,
                        event_type=ev.event_type,
                        status=ev.status,
                        status_label=EVENT_STATUS_LABELS.get(ev.status, ev.status),
                        subject_name=ev.subject_name or ev.subject_key,
                        observation_window_label=obs.label,
                        matched_paths=path_labels,
                        known_exposure_ratio=exp.known_exposure_ratio,
                        holdings_basis_label=exp.holdings_basis_label,
                    )
                )

            if len(batch) < eff_batch:
                break

        matched_all.sort(key=lambda m: (m.date_bj, m.event_id))
        total_matched = len(matched_all)
        return ContemporaneousEventMarkersResult(
            items=matched_all[:eff_limit],
            total_matched=total_matched,
            has_more=total_matched > eff_limit,
            display_limit=eff_limit,
            disclaimer=CONTEMPORANEOUS_DISCLAIMER,
        )
    finally:
        request_owner.reset(tok)


def collect_contemporaneous_event_markers(
    session,
    owner: str,
    *,
    currency: str | None,
    date_from: date,
    date_to: date,
    max_events: int = 30,
) -> list[ContemporaneousEventMarker]:
    """Read-only collector of contemporaneous event markers in `[date_from, date_to]` (BJ dates).

    Delegates to the unified bounded-batch collector `collect_contemporaneous_event_markers_paged`.
    """
    return collect_contemporaneous_event_markers_paged(
        session,
        owner,
        currency=currency,
        date_from=date_from,
        date_to=date_to,
        max_events=max_events,
    ).items
