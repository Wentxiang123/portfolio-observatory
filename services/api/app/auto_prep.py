"""Step 08.5 Automatic Market & Public Info Preparation (`GET/PUT/POST /api/system/auto-prep`).

Strict invariants:
- ALL sources default to `enabled=False` (strict opt-in per source).
- Local macro calendar sync (`macro_calendar_local`) and networked macro indicators
  (`macro_indicators_network`) have SEPARATE opt-in switches and SEPARATE status/success tracking
  (NEVER upgrading a local calendar opt-in to network requests!).
- When disabled, ZERO external network requests occur; local cache remains readable.
- When enabled, ONLY necessary public `(market, provider_symbol)` codes and dates are requested via
  real underlying fetchers (`pe.fetch_yahoo_daily_bars`, `research_jobs.enqueue_sec_filings_refresh_job`,
  `news_sources.sync_macro_calendar_to_events`, `news_sources.refresh_macro_indicators`) —
  NEVER sends account IDs, holding quantities, trades, or statements!
- Fetching public market data is strictly separated from historical daily settlement writes:
  auto-prep NEVER writes `PortfolioDailyClose` / `daily_pnl` or confirms overwrites on behalf of the user.
- Per-symbol real trading-day cache gap check inside bounded window (excluding estimated/unconfirmed
  bars): having only first & last day with an interior missing trading day NEVER advances
  `coverage_until` to `target_end`!
- SEC enqueue != success: SEC `last_success_at` and `coverage_until` are derived strictly from real
  `ProfileRefreshState` completion records, and >10 profiles rotate via persisted round-robin cursor.
- Per-source post-success cooldown prevents repeated scheduler ticks from spamming sources.
- Parallel per-source execution (bounded ThreadPoolExecutor) ensures a slow source NEVER stalls
  other sources or `calendar_scheduler.run_loop`.
- Atomic row-locked `Setting` updates prevent owner read-write races; `stop` event & re-checked
  `enabled` flags abort cleanly on disable or shutdown.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from threading import Event as ThreadEvent, Lock, Thread
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from . import db, market_sessions, news_sources, research_jobs
from .analytics import backfill as bf, price_evidence as pe, symbol_mapping as sm
from .local_mode import throttle
from .research_profiles import get_profile_sec_binding, require_active_owner

router = APIRouter(prefix='/api/system/auto-prep', tags=['auto-prep'])

BJ_TZ = ZoneInfo('Asia/Shanghai')
US_ET_TZ = ZoneInfo('America/New_York')

CONFIG_PREFIX = 'auto_prep_config:'
STATE_PREFIX = 'auto_prep_state:'
DEFAULT_US_BENCHMARKS: tuple[tuple[str, str, str], ...] = (
    ('US', '^GSPC', 'USD'),
    ('US', 'QQQ', 'USD'),
)
US_CHECK_WINDOW_DAYS = 14
MAX_CATCHUP_DAYS = 90
BASE_BACKOFF_SEC = 300
MAX_BACKOFF_SEC = 3600 * 6
SEC_BATCH_LIMIT = 10

SOURCE_COOLDOWN_SEC: dict[str, int] = {
    'us_prices_benchmarks': 3600,
    'sec_company_filings': 3600 * 6,
    'macro_calendar_local': 3600 * 6,
    'macro_indicators_network': 3600 * 6,
}

SOURCE_CATALOG: tuple[dict[str, Any], ...] = (
    {
        'source_key': 'us_prices_benchmarks',
        'label': '美股收盘价与基准',
        'availability_status': 'available',
        'note': '按美股实际收盘时间与有效交易日逐日查缺补齐公开收盘价与基准（SP500/QQQ），处理夏令时、提前收盘与休市；仅写价格缓存，绝不自动覆盖历史日结。',
    },
    {
        'source_key': 'sec_company_filings',
        'label': '持仓公司公开公告（SEC）',
        'availability_status': 'available',
        'note': '仅对已人工确认 CIK 的研究档案按限频增量排队检查公开申报，按公开标识去重并保留修订与撤回；完成状态以真实任务落库结果为准。',
    },
    {
        'source_key': 'macro_calendar_local',
        'label': '本地宏观日程同步（零联网）',
        'availability_status': 'available',
        'note': '仅同步本地维护的宏观日程文件（支持改期与取消并展示维护时间），不发起任何外网请求。',
    },
    {
        'source_key': 'macro_indicators_network',
        'label': '公开宏观指标联网刷新（^VIX/^TNX/DXY）',
        'availability_status': 'available',
        'note': '独立授权联网刷新公开宏观指标缓存；未启用时不联网，且与本地宏观日程开关完全独立。',
    },
    {
        'source_key': 'earnings_dividend_schedule',
        'label': '财报、除息与派息日程',
        'availability_status': 'source_not_connected',
        'note': '来源未接入：当前不从历史公告推算确定日期，待接入可独立核验来源后开放。',
    },
    {
        'source_key': 'okx_daily_prices',
        'label': 'OKX 已确认北京日线',
        'availability_status': 'deferred_step_13',
        'note': '将在 Step 13 独立接入，当前不阻塞其他来源。',
    },
    {
        'source_key': 'cn_fund_nav',
        'label': '国内公募基金官方净值',
        'availability_status': 'deferred_step_14',
        'note': '将在 Step 14 独立接入，当前不阻塞其他来源。',
    },
)
SOURCE_CATALOG_BY_KEY = {item['source_key']: item for item in SOURCE_CATALOG}

_OWNER_LOCKS_GUARD = Lock()
_OWNER_LOCKS: dict[str, Lock] = {}


def _owner_lock(owner: str) -> Lock:
    with _OWNER_LOCKS_GUARD:
        lk = _OWNER_LOCKS.get(owner)
        if lk is None:
            lk = Lock()
            _OWNER_LOCKS[owner] = lk
        return lk


class AutoPrepSourceToggleRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: bool


class AutoPrepSourceStatus(BaseModel):
    source_key: str
    label: str
    enabled: bool = False
    availability_status: Literal['available', 'source_not_connected', 'deferred_step_13', 'deferred_step_14']
    freshness_status: Literal[
        'not_enabled',
        'never_updated',
        'queued',
        'up_to_date',
        'no_events',
        'stale',
        'failed',
        'rate_limited',
        'source_not_connected',
    ]
    freshness_label: str
    last_success_at: str | None = None
    last_attempt_at: str | None = None
    coverage_until: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    backoff_until: str | None = None
    next_allowed_at: str | None = None
    consecutive_failures: int = 0
    maintained_at: str | None = None
    items_count: int | None = None
    note: str = ''


class AutoPrepStatusResponse(BaseModel):
    sources: list[AutoPrepSourceStatus] = Field(default_factory=list)
    macro_calendar_maintained_at: str | None = None
    privacy_notice: str = (
        '各来源默认关闭；仅在显式启用后请求必要的公开代码与日期，不外发账户、持仓数量、交易或账单。'
        '自动准备仅更新公开价格/消息缓存，绝不替用户覆盖或写入历史日结。'
    )


class AutoPrepRunResponse(BaseModel):
    ran: bool
    deduplicated: bool = False
    executed_sources: list[str] = Field(default_factory=list)
    skipped_sources: list[str] = Field(default_factory=list)
    status: AutoPrepStatusResponse


def _load_json_setting(session, key: str) -> dict[str, Any]:
    row = session.get(db.Setting, key)
    if row is not None and isinstance(row.value, dict):
        return dict(row.value)
    return {}


def _atomic_patch_source_state(owner: str, source_key: str, patch: dict[str, Any]) -> None:
    """Row-locked atomic read-modify-write for `auto_prep_state:{owner}` to prevent owner races."""
    key = f'{STATE_PREFIX}{owner}'
    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            row = s.scalar(select(db.Setting).where(db.Setting.key == key).with_for_update())
            cur_val = dict(row.value) if (row is not None and isinstance(row.value, dict)) else {}
            cur_st = dict(cur_val.get(source_key) or {})
            cur_st.update(patch)
            cur_val[source_key] = cur_st
            if row is None:
                s.add(db.Setting(key=key, value=cur_val))
            else:
                row.value = cur_val
    finally:
        db.request_owner.reset(tok)


def _is_source_enabled_live(owner: str, source_key: str) -> bool:
    tok = db.request_owner.set(owner)
    try:
        with db.Session() as s:
            cfg = _load_json_setting(s, f'{CONFIG_PREFIX}{owner}')
            return bool(cfg.get(source_key, False))
    finally:
        db.request_owner.reset(tok)


def latest_closed_us_trading_day(now_utc: datetime | None = None) -> date | None:
    """Return the latest US trading day whose official regular/early close (+15m buffer) has passed.

    Strictly uses `market_sessions.get_session_bounds_utc('US', d).close_utc` (handles DST, early
    closes like post-Thanksgiving Friday, and holidays). Never guesses 16:15 on calendar degradation!
    """
    cur_utc = now_utc or datetime.now(timezone.utc)
    if cur_utc.tzinfo is None:
        cur_utc = cur_utc.replace(tzinfo=timezone.utc)
    now_et = cur_utc.astimezone(US_ET_TZ)
    d = now_et.date()

    for _ in range(14):
        try:
            det = market_sessions.is_trading_day_detailed('US', d)
            if det.get('calendar_degraded') or det.get('calendar_out_of_bounds'):
                return None
            is_td = bool(det.get('is_trading_day'))
        except Exception:
            return None
        if is_td:
            if d < now_et.date():
                return d
            try:
                bounds = market_sessions.get_session_bounds_utc('US', d)
            except Exception:
                return None
            if bounds is None or bounds.close_utc is None:
                return None
            if cur_utc >= bounds.close_utc + timedelta(minutes=15):
                return d
        d -= timedelta(days=1)
    return None


def _expected_us_trading_days(date_from: date, date_to: date) -> list[date] | None:
    """Return sorted US valid trading days in `[date_from, date_to]`, or None if calendar degraded."""
    out: list[date] = []
    for d in bf._date_list(date_from, date_to):
        try:
            det = market_sessions.is_trading_day_detailed('US', d)
            if det.get('calendar_degraded') or det.get('calendar_out_of_bounds'):
                return None
            if det.get('is_trading_day'):
                out.append(d)
        except Exception:
            return None
    return out


def _read_macro_maintained_at(calendar_path: Path | None = None) -> str | None:
    """Read real `updated_at` strictly from `load_macro_calendar` (never fabricating dates)."""
    try:
        _sv, upd, _note, _items = news_sources.load_macro_calendar(calendar_path=calendar_path)
        return upd or None
    except Exception:
        return None


def _freshness_label(code: str) -> str:
    return {
        'not_enabled': '默认关闭（未启用）',
        'never_updated': '尚未更新',
        'queued': '已排队等待后台执行',
        'up_to_date': '已更新至最新',
        'no_events': '已更新（暂无事件）',
        'stale': '待补齐缺口',
        'failed': '最近更新失败',
        'rate_limited': '触发限流退避中',
        'source_not_connected': '来源未接入',
    }.get(code, code)


def _parse_iso_dt_opt(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_before_iso_time(raw: Any, cur_utc: datetime) -> bool:
    dt = _parse_iso_dt_opt(raw)
    return dt is not None and cur_utc < dt


def _inspect_real_sec_completion(session, owner: str) -> dict[str, Any]:
    """Read real SEC refresh completion from `ProfileRefreshState` and active `ResearchJob`s."""
    confirmed_pids: list[str] = []
    for prof in session.scalars(
        select(db.ResearchProfile).where(db.ResearchProfile.owner_id == owner)
    ).all():
        sec_b = get_profile_sec_binding(prof)
        if sec_b and sec_b.get('confirmed') and sec_b.get('cik'):
            confirmed_pids.append(prof.id)

    active_jobs = 0
    if confirmed_pids:
        active_jobs = len(
            session.scalars(
                select(db.ResearchJob.id).where(
                    db.ResearchJob.owner_id == owner,
                    db.ResearchJob.kind == research_jobs.KIND_SEC_FILINGS_REFRESH,
                    db.ResearchJob.status.in_(('queued', 'running')),
                )
            ).all()
        )

    last_succ_dt: datetime | None = None
    min_cov_date: date | None = None
    all_have_success = bool(confirmed_pids)
    any_failed_reason: str | None = None

    if confirmed_pids:
        states = {
            st.profile_id: st
            for st in session.scalars(
                select(db.ProfileRefreshState).where(
                    db.ProfileRefreshState.owner_id == owner,
                    db.ProfileRefreshState.profile_id.in_(confirmed_pids),
                    db.ProfileRefreshState.source == 'sec_edgar',
                )
            ).all()
        }
        for pid in confirmed_pids:
            st = states.get(pid)
            if st is None or st.last_success_at is None:
                all_have_success = False
            else:
                if last_succ_dt is None or st.last_success_at > last_succ_dt:
                    last_succ_dt = st.last_success_at
                if st.coverage_to is not None:
                    cd = st.coverage_to.astimezone(BJ_TZ).date() if st.coverage_to.tzinfo else st.coverage_to.date()
                    if min_cov_date is None or cd < min_cov_date:
                        min_cov_date = cd
            if st is not None and st.status == 'failed' and st.failure_reason:
                any_failed_reason = st.failure_reason

    return {
        'confirmed_count': len(confirmed_pids),
        'active_jobs': active_jobs,
        'all_have_success': all_have_success,
        'last_success_at': last_succ_dt.isoformat() if last_succ_dt else None,
        'coverage_until': min_cov_date.isoformat() if (all_have_success and min_cov_date) else None,
        'any_failed_reason': any_failed_reason,
    }


def get_auto_prep_status(
    owner: str,
    *,
    now_utc: datetime | None = None,
    calendar_path: Path | None = None,
) -> AutoPrepStatusResponse:
    """100% read-only status snapshot of all auto-prep sources (ZERO external network)."""
    cur_utc = now_utc or datetime.now(timezone.utc)
    macro_maint = _read_macro_maintained_at(calendar_path=calendar_path)
    last_us_closed = latest_closed_us_trading_day(cur_utc)

    tok = db.request_owner.set(owner)
    try:
        with db.Session() as s:
            cfg = _load_json_setting(s, f'{CONFIG_PREFIX}{owner}')
            state = _load_json_setting(s, f'{STATE_PREFIX}{owner}')
            sec_real = _inspect_real_sec_completion(s, owner)
    finally:
        db.request_owner.reset(tok)

    out_sources: list[AutoPrepSourceStatus] = []
    for meta in SOURCE_CATALOG:
        sk = meta['source_key']
        avail = meta['availability_status']
        enabled = bool(cfg.get(sk, False)) and avail == 'available'
        st = state.get(sk) if isinstance(state.get(sk), dict) else {}

        last_succ = st.get('last_success_at')
        last_att = st.get('last_attempt_at')
        cov_until = st.get('coverage_until')
        err_code = st.get('last_error_code')
        err_msg = st.get('last_error_message')
        backoff_until = st.get('backoff_until')
        next_allowed = st.get('next_allowed_at')
        consec_fail = int(st.get('consecutive_failures') or 0)
        items_cnt = st.get('items_count') if isinstance(st.get('items_count'), int) else None

        if sk == 'sec_company_filings':
            last_succ = sec_real['last_success_at']
            cov_until = sec_real['coverage_until']
            if sec_real['any_failed_reason'] and not err_msg:
                err_msg = sec_real['any_failed_reason']

        if avail != 'available':
            fresh = 'source_not_connected'
        elif not enabled:
            fresh = 'not_enabled'
        elif err_code == 'rate_limited' and _is_before_iso_time(backoff_until, cur_utc):
            fresh = 'rate_limited'
        elif consec_fail > 0 and err_code:
            fresh = 'failed'
        elif sk == 'sec_company_filings':
            if sec_real['confirmed_count'] == 0 and last_att:
                fresh = 'no_events'
            elif sec_real['active_jobs'] > 0 and not sec_real['all_have_success']:
                fresh = 'queued'
            elif not last_succ:
                fresh = 'never_updated'
            elif not sec_real['all_have_success']:
                fresh = 'stale'
            else:
                fresh = 'up_to_date'
        elif not last_succ:
            fresh = 'never_updated'
        elif sk == 'macro_calendar_local' and items_cnt == 0:
            fresh = 'no_events'
        elif sk == 'us_prices_benchmarks' and (
            last_us_closed is not None and (not cov_until or cov_until < last_us_closed.isoformat())
        ):
            fresh = 'stale'
        else:
            fresh = 'up_to_date'

        out_sources.append(
            AutoPrepSourceStatus(
                source_key=sk,
                label=meta['label'],
                enabled=enabled,
                availability_status=avail,
                freshness_status=fresh,
                freshness_label=_freshness_label(fresh),
                last_success_at=last_succ,
                last_attempt_at=last_att,
                coverage_until=cov_until,
                last_error_code=err_code,
                last_error_message=err_msg,
                backoff_until=backoff_until,
                next_allowed_at=next_allowed,
                consecutive_failures=consec_fail,
                maintained_at=macro_maint if sk == 'macro_calendar_local' else None,
                items_count=items_cnt,
                note=meta['note'],
            )
        )

    return AutoPrepStatusResponse(
        sources=out_sources,
        macro_calendar_maintained_at=macro_maint,
    )


def set_auto_prep_source_enabled(
    owner: str,
    source_key: str,
    enabled: bool,
    *,
    calendar_path: Path | None = None,
) -> AutoPrepStatusResponse:
    meta = SOURCE_CATALOG_BY_KEY.get(source_key)
    if meta is None:
        raise HTTPException(status_code=404, detail=f'未知的自动准备来源：{source_key}')
    if enabled and meta['availability_status'] != 'available':
        raise HTTPException(
            status_code=422,
            detail=f'来源「{meta["label"]}」当前不可启用（{meta["note"]}）。',
        )
    key = f'{CONFIG_PREFIX}{owner}'
    tok = db.request_owner.set(owner)
    try:
        with db.Session.begin() as s:
            row = s.scalar(select(db.Setting).where(db.Setting.key == key).with_for_update())
            cfg = dict(row.value) if (row is not None and isinstance(row.value, dict)) else {}
            cfg[source_key] = bool(enabled)
            if row is None:
                s.add(db.Setting(key=key, value=cfg))
            else:
                row.value = cfg
    finally:
        db.request_owner.reset(tok)
    return get_auto_prep_status(owner, calendar_path=calendar_path)


def _compute_backoff_until(cur_utc: datetime, consec_failures: int, *, rate_limited: bool = False) -> str:
    mult = 2 ** max(0, min(6, consec_failures - 1))
    sec = min(MAX_BACKOFF_SEC, BASE_BACKOFF_SEC * mult * (2 if rate_limited else 1))
    return (cur_utc + timedelta(seconds=sec)).isoformat()


def _collect_us_public_targets(owner: str) -> list[tuple[str, str, str]]:
    """Collect ONLY unique public `(market, provider_symbol, currency)` — ZERO private data!"""
    targets: set[tuple[str, str, str]] = set(DEFAULT_US_BENCHMARKS)
    tok = db.request_owner.set(owner)
    try:
        with db.Session() as s:
            idx = sm.load_owner_symbol_mapping_index(s, owner)
            for inst in s.scalars(
                select(db.Instrument).where(
                    db.Instrument.owner_id == owner,
                    db.Instrument.enabled == 1,
                    db.Instrument.currency == 'USD',
                )
            ).all():
                rmap = idx.resolve(
                    account_id=inst.account_id,
                    raw_symbol=inst.symbol,
                    currency='USD',
                    market_hint=inst.market,
                    asset_type_hint=inst.asset_type,
                )
                if rmap.market == 'US' and rmap.provider_symbol and rmap.mapping_status in {'confirmed', 'default'}:
                    targets.add(('US', rmap.provider_symbol, 'USD'))
    finally:
        db.request_owner.reset(tok)
    return sorted(targets)


def _continuous_covered_until(expected_days: list[date], covered_days: set[date]) -> date | None:
    """Return the latest date in `expected_days` covered continuously from the start (stops at first interior gap!)."""
    last_ok: date | None = None
    for d in expected_days:
        if d in covered_days:
            last_ok = d
        else:
            break
    return last_ok


def run_auto_prep_tick(
    owner: str,
    *,
    now_utc: datetime | None = None,
    allow_network: bool = True,
    force: bool = False,
    stop: ThreadEvent | None = None,
    calendar_path: Path | None = None,
) -> AutoPrepRunResponse:
    """Execute one bounded, deduplicated auto-prep catch-up tick ONLY for enabled sources.

    - Runs enabled sources concurrently in a bounded ThreadPoolExecutor so a slow source NEVER
      blocks or delays other enabled sources.
    - Checks real trading-day sets in bounded window (excluding unconfirmed/estimated bars) so
      interior missing trading days NEVER falsely advance `coverage_until`.
    - Keeps local macro calendar sync (`macro_calendar_local`) and networked macro indicators
      (`macro_indicators_network`) strictly separate.
    - NEVER writes `daily_close` / `PortfolioDailyClose`.
    """
    lk = _owner_lock(owner)
    if not lk.acquire(blocking=False):
        return AutoPrepRunResponse(
            ran=False,
            deduplicated=True,
            executed_sources=[],
            skipped_sources=[],
            status=get_auto_prep_status(owner, now_utc=now_utc, calendar_path=calendar_path),
        )

    cur_utc = now_utc or datetime.now(timezone.utc)
    if cur_utc.tzinfo is None:
        cur_utc = cur_utc.replace(tzinfo=timezone.utc)
    now_iso = cur_utc.isoformat()
    executed: list[str] = []
    skipped: list[str] = []
    rec_lock = Lock()

    try:
        tok = db.request_owner.set(owner)
        try:
            with db.Session() as s:
                cfg = _load_json_setting(s, f'{CONFIG_PREFIX}{owner}')
                state = _load_json_setting(s, f'{STATE_PREFIX}{owner}')
        finally:
            db.request_owner.reset(tok)

        def _should_skip_cooldown(sk: str, st_d: dict[str, Any]) -> bool:
            if force:
                return False
            return _is_before_iso_time(st_d.get('next_allowed_at'), cur_utc)

        def _mark_exec(sk: str) -> None:
            with rec_lock:
                executed.append(sk)

        def _mark_skip(sk: str) -> None:
            with rec_lock:
                skipped.append(sk)

        # -------------------------------------------------------------------
        # Source 1: US Prices & Benchmarks (exact trading-day set gap check!)
        # -------------------------------------------------------------------
        def _run_us() -> None:
            sk_us = 'us_prices_benchmarks'
            st_us = dict(state.get(sk_us) or {})
            if (
                (stop is not None and stop.is_set())
                or not bool(cfg.get(sk_us, False))
                or not allow_network
                or _is_before_iso_time(st_us.get('backoff_until'), cur_utc)
                or _should_skip_cooldown(sk_us, st_us)
            ):
                _mark_skip(sk_us)
                return
            _mark_exec(sk_us)
            try:
                target_end = latest_closed_us_trading_day(cur_utc)
                if target_end is None:
                    raise RuntimeError('us_calendar_unavailable')
                win_from = target_end - timedelta(days=US_CHECK_WINDOW_DAYS)
                expected_days = _expected_us_trading_days(win_from, target_end)
                if not expected_days:
                    raise RuntimeError('us_calendar_unavailable')

                public_targets = _collect_us_public_targets(owner)

                # Load REAL confirmed non-estimated bars per target across [win_from, target_end]
                covered_by_target: dict[tuple[str, str, str], set[date]] = {}
                t_r = db.request_owner.set(owner)
                try:
                    with db.Session() as s_r:
                        for mkt, psym, cur_c in public_targets:
                            existing = pe.load_best_price_bars_by_bj_day(s_r, mkt, psym, win_from, target_end)
                            covered_by_target[(mkt, psym, cur_c)] = {
                                d for d, b in existing.items()
                                if str(b.currency or '').upper() == cur_c
                                and not bool(b.is_estimated)
                                and bool(b.is_official)
                            }
                finally:
                    db.request_owner.reset(t_r)

                persisted_count = 0
                failed_syms: list[str] = []
                incomplete_syms: list[str] = []
                rate_limited_hit = False

                for mkt, psym, cur_c in public_targets:
                    if (stop is not None and stop.is_set()) or not _is_source_enabled_live(owner, sk_us):
                        break
                    cov_set = covered_by_target[(mkt, psym, cur_c)]
                    missing_days = [d for d in expected_days if d not in cov_set]
                    if not missing_days:
                        continue
                    try:
                        bars = pe.fetch_yahoo_daily_bars(
                            psym,
                            market=mkt,
                            date_from=min(missing_days),
                            date_to=max(missing_days),
                            currency=cur_c,
                        )
                        valid_bars = [
                            b for b in (bars or [])
                            if b.business_date_bj <= target_end
                            and str(b.currency or '').upper() == cur_c
                            and not bool(b.is_estimated)
                            and bool(b.is_official)
                        ]
                        if valid_bars:
                            if (stop is not None and stop.is_set()) or not _is_source_enabled_live(owner, sk_us):
                                break
                            t_p = db.request_owner.set(owner)
                            try:
                                with db.Session.begin() as s_p:
                                    pe.persist_price_bars(s_p, valid_bars)
                                    persisted_count += len(valid_bars)
                            finally:
                                db.request_owner.reset(t_p)
                            cov_set.update(b.business_date_bj for b in valid_bars)
                        still_missing = [d for d in expected_days if d not in cov_set]
                        if still_missing:
                            incomplete_syms.append(psym)
                    except Exception as sym_exc:
                        msg_l = str(sym_exc).lower()
                        if '429' in msg_l or 'rate' in msg_l or 'limit' in msg_l:
                            rate_limited_hit = True
                        failed_syms.append(f'{psym}({type(sym_exc).__name__})')

                # Compute HONEST continuous coverage_until across ALL targets (stops at ANY interior gap!)
                per_target_cont = [
                    _continuous_covered_until(expected_days, covered_by_target[t])
                    for t in public_targets
                ]
                honest_cov: str | None = (
                    min(d for d in per_target_cont if d is not None).isoformat()
                    if (per_target_cont and all(d is not None for d in per_target_cont))
                    else None
                )
                fully_covered = bool(honest_cov and honest_cov >= target_end.isoformat())

                if failed_syms and persisted_count == 0 and not fully_covered:
                    cf = int(st_us.get('consecutive_failures') or 0) + 1
                    ec = 'rate_limited' if rate_limited_hit else 'fetch_failed'
                    _atomic_patch_source_state(owner, sk_us, {
                        'last_attempt_at': now_iso,
                        'coverage_until': honest_cov,
                        'last_error_code': ec,
                        'last_error_message': f'美股收盘价拉取失败：{", ".join(failed_syms[:5])}',
                        'consecutive_failures': cf,
                        'backoff_until': _compute_backoff_until(cur_utc, cf, rate_limited=rate_limited_hit),
                    })
                else:
                    issues_msg: list[str] = []
                    if failed_syms:
                        issues_msg.append(f'失败：{", ".join(failed_syms[:5])}')
                    if incomplete_syms:
                        issues_msg.append(f'仍存在交易日缺口：{", ".join(incomplete_syms[:5])}')
                    next_ok = (cur_utc + timedelta(seconds=SOURCE_COOLDOWN_SEC[sk_us])).isoformat() if fully_covered else None
                    _atomic_patch_source_state(owner, sk_us, {
                        'last_attempt_at': now_iso,
                        'last_success_at': now_iso if (persisted_count > 0 or fully_covered) else st_us.get('last_success_at'),
                        'coverage_until': honest_cov,
                        'last_error_code': 'partial_symbol_failure' if issues_msg else None,
                        'last_error_message': ('；'.join(issues_msg) if issues_msg else None),
                        'backoff_until': None,
                        'next_allowed_at': next_ok,
                        'consecutive_failures': 0,
                        'items_count': persisted_count,
                    })
            except Exception as exc:
                cf = int(st_us.get('consecutive_failures') or 0) + 1
                msg_l = str(exc).lower()
                is_rl = '429' in msg_l or 'rate' in msg_l or 'limit' in msg_l
                _atomic_patch_source_state(owner, sk_us, {
                    'last_attempt_at': now_iso,
                    'last_error_code': 'rate_limited' if is_rl else 'unexpected_error',
                    'last_error_message': f'美股收盘价准备失败（{type(exc).__name__}）',
                    'consecutive_failures': cf,
                    'backoff_until': _compute_backoff_until(cur_utc, cf, rate_limited=is_rl),
                })

        # -------------------------------------------------------------------
        # Source 2: SEC Company Filings (round-robin >10; enqueue != success!)
        # -------------------------------------------------------------------
        def _run_sec() -> None:
            sk_sec = 'sec_company_filings'
            st_sec = dict(state.get(sk_sec) or {})
            if (
                (stop is not None and stop.is_set())
                or not bool(cfg.get(sk_sec, False))
                or not allow_network
                or _is_before_iso_time(st_sec.get('backoff_until'), cur_utc)
                or _should_skip_cooldown(sk_sec, st_sec)
            ):
                _mark_skip(sk_sec)
                return
            _mark_exec(sk_sec)
            try:
                confirmed_pids: list[str] = []
                t_r = db.request_owner.set(owner)
                try:
                    with db.Session() as s_r:
                        for prof in s_r.scalars(
                            select(db.ResearchProfile)
                            .where(db.ResearchProfile.owner_id == owner)
                            .order_by(db.ResearchProfile.id.asc())
                        ).all():
                            sec_b = get_profile_sec_binding(prof)
                            if sec_b and sec_b.get('confirmed') is True and sec_b.get('cik'):
                                confirmed_pids.append(prof.id)
                finally:
                    db.request_owner.reset(t_r)

                enqueued_cnt = 0
                next_offset = 0
                has_more_batches = False
                if confirmed_pids:
                    offset = int(st_sec.get('sec_cursor_offset') or 0) % len(confirmed_pids)
                    batch = confirmed_pids[offset:offset + SEC_BATCH_LIMIT]
                    if len(batch) < SEC_BATCH_LIMIT and len(confirmed_pids) > SEC_BATCH_LIMIT:
                        batch = batch + confirmed_pids[:SEC_BATCH_LIMIT - len(batch)]
                    next_offset = (offset + len(batch)) % len(confirmed_pids)
                    has_more_batches = len(confirmed_pids) > SEC_BATCH_LIMIT

                    for pid in batch:
                        if (stop is not None and stop.is_set()) or not _is_source_enabled_live(owner, sk_sec):
                            break
                        research_jobs.enqueue_sec_filings_refresh_job(owner, profile_id=pid, force=False)
                        enqueued_cnt += 1

                cooldown_s = 900 if has_more_batches else SOURCE_COOLDOWN_SEC[sk_sec]
                _atomic_patch_source_state(owner, sk_sec, {
                    'last_attempt_at': now_iso,
                    'last_error_code': None,
                    'last_error_message': None,
                    'backoff_until': None,
                    'next_allowed_at': (cur_utc + timedelta(seconds=cooldown_s)).isoformat(),
                    'consecutive_failures': 0,
                    'sec_cursor_offset': next_offset,
                    'items_count': enqueued_cnt,
                })
            except Exception as exc:
                cf = int(st_sec.get('consecutive_failures') or 0) + 1
                msg_l = str(exc).lower()
                is_rl = '429' in msg_l or 'rate' in msg_l or 'limit' in msg_l
                _atomic_patch_source_state(owner, sk_sec, {
                    'last_attempt_at': now_iso,
                    'last_error_code': 'rate_limited' if is_rl else 'sec_enqueue_failed',
                    'last_error_message': f'SEC 公告排队失败（{type(exc).__name__}）',
                    'consecutive_failures': cf,
                    'backoff_until': _compute_backoff_until(cur_utc, cf, rate_limited=is_rl),
                })

        # -------------------------------------------------------------------
        # Source 3: Local Macro Calendar Sync (ZERO network, independent switch!)
        # -------------------------------------------------------------------
        def _run_macro_local() -> None:
            sk_ml = 'macro_calendar_local'
            st_ml = dict(state.get(sk_ml) or {})
            cur_maint = _read_macro_maintained_at(calendar_path=calendar_path)
            cal_file_changed = bool(cur_maint and cur_maint != st_ml.get('last_synced_maintained_at'))
            if (
                (stop is not None and stop.is_set())
                or not bool(cfg.get(sk_ml, False))
                or _is_before_iso_time(st_ml.get('backoff_until'), cur_utc)
                or (not cal_file_changed and _should_skip_cooldown(sk_ml, st_ml))
            ):
                _mark_skip(sk_ml)
                return
            _mark_exec(sk_ml)
            try:
                t_m = db.request_owner.set(owner)
                try:
                    with db.Session.begin() as s_m:
                        cal_stats = news_sources.sync_macro_calendar_to_events(s_m, calendar_path=calendar_path)
                finally:
                    db.request_owner.reset(t_m)
                synced_cnt = int((cal_stats or {}).get('synced_events') or 0)
                _atomic_patch_source_state(owner, sk_ml, {
                    'last_attempt_at': now_iso,
                    'last_success_at': now_iso,
                    'coverage_until': cur_utc.astimezone(BJ_TZ).date().isoformat(),
                    'last_synced_maintained_at': cur_maint,
                    'last_error_code': None,
                    'last_error_message': None,
                    'backoff_until': None,
                    'next_allowed_at': (cur_utc + timedelta(seconds=SOURCE_COOLDOWN_SEC[sk_ml])).isoformat(),
                    'consecutive_failures': 0,
                    'items_count': synced_cnt,
                })
            except Exception as exc:
                cf = int(st_ml.get('consecutive_failures') or 0) + 1
                _atomic_patch_source_state(owner, sk_ml, {
                    'last_attempt_at': now_iso,
                    'last_error_code': 'macro_calendar_sync_failed',
                    'last_error_message': f'本地宏观日程同步失败（{type(exc).__name__}）',
                    'consecutive_failures': cf,
                    'backoff_until': _compute_backoff_until(cur_utc, cf, rate_limited=False),
                })

        # -------------------------------------------------------------------
        # Source 4: Networked Macro Indicators (separate opt-in switch; NEVER fakes success on warnings/offline!)
        # -------------------------------------------------------------------
        def _run_macro_net() -> None:
            sk_mn = 'macro_indicators_network'
            st_mn = dict(state.get(sk_mn) or {})
            if (
                (stop is not None and stop.is_set())
                or not bool(cfg.get(sk_mn, False))
                or not allow_network
                or _is_before_iso_time(st_mn.get('backoff_until'), cur_utc)
                or _should_skip_cooldown(sk_mn, st_mn)
            ):
                _mark_skip(sk_mn)
                return
            _mark_exec(sk_mn)
            try:
                snap, ind_warnings = news_sources.refresh_macro_indicators(owner)
                avail_dates = [
                    it.as_of_date for it in (snap.indicators or [])
                    if getattr(it, 'status', '') == 'available' and getattr(it, 'as_of_date', None)
                ]
                if ind_warnings or not avail_dates:
                    # Offline / partial / failed indicators MUST NOT record today as success/coverage!
                    cf = int(st_mn.get('consecutive_failures') or 0) + 1
                    warn_text = '；'.join(ind_warnings[:3]) if ind_warnings else '未获取到有效宏观指标收盘数据'
                    is_rl = '429' in warn_text.lower() or 'rate' in warn_text.lower()
                    _atomic_patch_source_state(owner, sk_mn, {
                        'last_attempt_at': now_iso,
                        'last_error_code': 'rate_limited' if is_rl else 'macro_indicators_failed',
                        'last_error_message': warn_text,
                        'consecutive_failures': cf,
                        'backoff_until': _compute_backoff_until(cur_utc, cf, rate_limited=is_rl),
                    })
                else:
                    _atomic_patch_source_state(owner, sk_mn, {
                        'last_attempt_at': now_iso,
                        'last_success_at': now_iso,
                        'coverage_until': min(avail_dates),
                        'last_error_code': None,
                        'last_error_message': None,
                        'backoff_until': None,
                        'next_allowed_at': (cur_utc + timedelta(seconds=SOURCE_COOLDOWN_SEC[sk_mn])).isoformat(),
                        'consecutive_failures': 0,
                        'items_count': len(avail_dates),
                    })
            except Exception as exc:
                cf = int(st_mn.get('consecutive_failures') or 0) + 1
                msg_l = str(exc).lower()
                is_rl = '429' in msg_l or 'rate' in msg_l or 'limit' in msg_l
                _atomic_patch_source_state(owner, sk_mn, {
                    'last_attempt_at': now_iso,
                    'last_error_code': 'rate_limited' if is_rl else 'macro_indicators_failed',
                    'last_error_message': f'宏观指标联网刷新失败（{type(exc).__name__}）',
                    'consecutive_failures': cf,
                    'backoff_until': _compute_backoff_until(cur_utc, cf, rate_limited=is_rl),
                })

        # Run all 4 independent sources in parallel so a slow source NEVER stalls other sources!
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix='auto-prep-src') as pool:
            futs = [
                pool.submit(_run_us),
                pool.submit(_run_sec),
                pool.submit(_run_macro_local),
                pool.submit(_run_macro_net),
            ]
            for f in futs:
                f.result()

        return AutoPrepRunResponse(
            ran=True,
            deduplicated=False,
            executed_sources=sorted(executed),
            skipped_sources=sorted(skipped),
            status=get_auto_prep_status(owner, now_utc=cur_utc, calendar_path=calendar_path),
        )
    finally:
        lk.release()


def trigger_background_auto_prep(owner: str, *, stop: ThreadEvent | None = None) -> bool:
    """Non-blocking background trigger so slow network NEVER stalls `calendar_scheduler.run_loop`."""
    lk = _owner_lock(owner)
    if lk.locked():
        return False

    def _bg() -> None:
        try:
            run_auto_prep_tick(owner, allow_network=True, stop=stop)
        except Exception:
            pass

    Thread(target=_bg, daemon=True, name='auto-prep-tick').start()
    return True


@router.get('', response_model=AutoPrepStatusResponse)
def api_get_auto_prep_status() -> AutoPrepStatusResponse:
    owner = require_active_owner()
    return get_auto_prep_status(owner)


@router.put('/sources/{source_key}', response_model=AutoPrepStatusResponse)
def api_toggle_auto_prep_source(source_key: str, body: AutoPrepSourceToggleRequest) -> AutoPrepStatusResponse:
    owner = require_active_owner()
    throttle('auto-prep-toggle:' + owner, 30, 60)
    return set_auto_prep_source_enabled(owner, source_key, body.enabled)


@router.post('/run', response_model=AutoPrepRunResponse)
def api_run_auto_prep_now() -> AutoPrepRunResponse:
    owner = require_active_owner()
    throttle('auto-prep-run:' + owner, 10, 60)
    return run_auto_prep_tick(owner, allow_network=True, force=True)
