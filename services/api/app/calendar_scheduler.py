"""Platform-owned refresh loop. No browser, OS task or external agent is needed."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import logging
import os
from threading import Event, Thread
from zoneinfo import ZoneInfo

from .local_mode import resolve_local_owner

BEIJING = ZoneInfo('Asia/Shanghai')
log = logging.getLogger('uvicorn.error')


def refresh_slot(stamp: datetime) -> datetime:
    """Hourly at :05, including 00:05. Startup also catches missed slots."""
    local = stamp.astimezone(BEIJING)
    slot = local.replace(minute=5, second=0, microsecond=0)
    return slot if local >= slot else slot - timedelta(hours=1)


def evening_nav_slot(stamp: datetime) -> datetime | None:
    """During 19:30-23:00 Beijing Time, check every 15 minutes for newly disclosed CN mutual fund NAVs."""
    local = stamp.astimezone(BEIJING)
    hm = local.hour * 60 + local.minute
    if 19 * 60 + 30 <= hm <= 23 * 60:
        q_min = (local.minute // 15) * 15
        return local.replace(minute=q_min, second=0, microsecond=0)
    return None


def live_sample_slot(stamp: datetime) -> datetime:
    """30-second live portfolio sampling slot (Beijing Time) for continuous spot updates."""
    local = stamp.astimezone(BEIJING)
    sec_bucket = (local.second // 30) * 30
    return local.replace(second=sec_bucket, microsecond=0)


def _has_pending_fund_nav() -> bool:
    try:
        from .db import Session, request_owner
        from .pnl_calendar import bj_today, has_pending_fund_cn_nav
        owner = resolve_local_owner()
        token = request_owner.set(owner)
        try:
            today = bj_today()
            with Session() as s:
                return (
                    has_pending_fund_cn_nav(s, owner, target_day=today)
                    or has_pending_fund_cn_nav(s, owner, target_day=today - timedelta(days=1))
                )
        finally:
            request_owner.reset(token)
    except Exception:
        return False


def refresh_portfolio():
    from .calendar_job import run_calendar_job
    return run_calendar_job(owner=resolve_local_owner())


def sample_live_portfolio():
    from .portfolio_live import run_live_sampler_tick
    return run_live_sampler_tick(owner=resolve_local_owner(), allow_network=True)


def run_loop(stop, refresh=refresh_portfolio, clock=lambda: datetime.now(BEIJING), live_sample=None):
    completed = None
    completed_nav_slot = None
    completed_live_slot = None
    effective_live_sample = sample_live_portfolio if (live_sample is None and refresh is refresh_portfolio) else live_sample
    while not stop.is_set():
        now_bj = clock()
        slot = refresh_slot(now_bj)
        nav_slot = evening_nav_slot(now_bj)
        l_slot = live_sample_slot(now_bj)
        need_hourly = completed != slot
        need_evening_nav = (
            nav_slot is not None
            and completed_nav_slot != nav_slot
            and not need_hourly
            and _has_pending_fund_nav()
        )
        if need_hourly or need_evening_nav:
            try:
                refresh()
            except Exception:
                log.exception('Portfolio calendar refresh failed. Retrying in one minute.')
                stop.wait(60)
                continue
            if need_hourly:
                completed = slot
            if nav_slot is not None:
                completed_nav_slot = nav_slot
            completed_live_slot = l_slot
        elif effective_live_sample is not None and completed_live_slot != l_slot:
            try:
                effective_live_sample()
            except Exception:
                log.exception('Live portfolio sample tick failed; will retry next minute.')
            completed_live_slot = l_slot
        # Recheck wall time after a sleep/resume or a long backfill.
        next_wake = min(slot + timedelta(hours=1), l_slot + timedelta(seconds=30))
        seconds = (next_wake - clock()).total_seconds()
        stop.wait(max(1, min(15, seconds)))


@asynccontextmanager
async def calendar_lifespan(app):
    if 'PYTEST_CURRENT_TEST' in os.environ or os.environ.get('CALENDAR_AUTO_REFRESH', 'true').lower() == 'false':
        yield
        return
    stop = Event()
    worker = Thread(target=run_loop, args=(stop,), daemon=True, name='portfolio-calendar')
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)
