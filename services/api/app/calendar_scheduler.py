"""Platform-owned single-process local refresh loop (no browser, OS task, or external middleware)."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import logging
import os
import sys
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

from .local_mode import resolve_local_owner
from . import live_quote_engine as live_eng
from . import market_sessions

BEIJING = ZoneInfo('Asia/Shanghai')
log = logging.getLogger('uvicorn.error')
_LIFESPAN_LOCK = Lock()
_LIFESPAN_ACTIVE = False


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
    """Absolute-timestamp persisted history curve sampling slot (Beijing Time)."""
    interval = max(1, int(live_eng.PERSIST_INTERVAL_SEC))
    epoch_sec = int(stamp.timestamp())
    bucket_epoch = (epoch_sec // interval) * interval
    return datetime.fromtimestamp(bucket_epoch, timezone.utc).astimezone(BEIJING)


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


def run_loop(
    stop,
    refresh=refresh_portfolio,
    clock=lambda: datetime.now(BEIJING),
    live_sample=None,
    *,
    initial_delay_sec: float = 0.0,
):
    if initial_delay_sec > 0 and (stop.wait(initial_delay_sec) or stop.is_set()):
        return
    completed = None
    completed_nav_slot = None
    completed_live_slot = None
    effective_live_sample = sample_live_portfolio if (live_sample is None and refresh is refresh_portfolio) else live_sample
    while not stop.is_set():
        now_bj = clock()
        if stop.is_set():
            break
        try:
            cal_chk = market_sessions.run_daily_calendar_check_if_needed(now_bj.date())
            if stop.is_set():
                break
            if cal_chk and cal_chk.get('extended_calendars'):
                from .portfolio_live import HISTORY_INTEGRITY_DAYS, trigger_background_integrity_check
                if stop.is_set():
                    break
                trigger_background_integrity_check(resolve_local_owner(), days=HISTORY_INTEGRITY_DAYS, force=True)
            if stop.is_set():
                break
            market_sessions.emit_daily_calendar_alerts_if_needed(now_bj.date())
            if stop.is_set():
                break
            from . import auto_prep
            auto_prep.trigger_background_auto_prep(resolve_local_owner(), stop=stop)
        except Exception:
            pass
        if stop.is_set():
            break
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
        if stop.is_set():
            break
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
            if stop.is_set():
                break
            try:
                effective_live_sample()
            except Exception:
                log.exception('Live portfolio sample tick failed; will retry next minute.')
            completed_live_slot = l_slot
        if stop.is_set():
            break
        # Recheck wall time after a sleep/resume or a long backfill.
        next_wake = min(slot + timedelta(hours=1), l_slot + timedelta(seconds=live_eng.PERSIST_INTERVAL_SEC))
        seconds = (next_wake - clock()).total_seconds()
        stop.wait(max(1, min(15, seconds)))


@asynccontextmanager
async def calendar_lifespan(app):
    """Single-process local background scheduler, legacy quote takeover, bounded import consumer & live-engine lifespan."""
    global _LIFESPAN_ACTIVE
    if 'PYTEST_CURRENT_TEST' in os.environ:
        yield
        return
    auto_calendar = os.environ.get('CALENDAR_AUTO_REFRESH', 'true').lower() != 'false'
    auto_import = os.environ.get('IMPORT_AUTO_WORKER', 'true').lower() != 'false'
    auto_quotes = os.environ.get('AUTO_QUOTES', 'true').lower() != 'false'
    auto_research = os.environ.get('RESEARCH_JOBS_AUTO_WORKER', 'true').lower() != 'false'
    ocr_env = os.environ.get('M2_OCR_AUTO_WORKER')
    if ocr_env is not None:
        auto_ocr = ocr_env.strip().lower() in {'1', 'true', 'yes', 'on'}
    else:
        in_test_env = bool(os.environ.get('TEST_DATABASE_URL') or os.environ.get('PYTEST_CURRENT_TEST') or 'pytest' in sys.modules)
        auto_ocr = not in_test_env
    if not auto_calendar and not auto_import and not auto_quotes and not auto_research and not auto_ocr:
        yield
        return
    with _LIFESPAN_LOCK:
        if _LIFESPAN_ACTIVE:
            log.warning('Calendar/live scheduler already active in this process; skipping duplicate start.')
            already_running = True
        else:
            _LIFESPAN_ACTIVE = True
            already_running = False
    if already_running:
        yield
        return

    from .import_jobs import (
        run_import_loop,
        run_legacy_quote_takeover_loop,
    )
    from .ingestion.ocr_slot import run_ocr_slot_loop, signal_ocr_slot_ready
    from .research_jobs import run_research_job_loop, signal_research_job_ready
    from .portfolio_live import (
        HISTORY_INTEGRITY_DAYS,
        _notify_subscribers,
        trigger_background_integrity_check,
        trigger_background_sample,
    )
    stop = Event()
    worker = (
        Thread(
            target=run_loop,
            args=(stop,),
            kwargs={'initial_delay_sec': 2.0},
            daemon=True,
            name='portfolio-calendar',
        )
        if auto_calendar
        else None
    )
    import_worker = Thread(target=run_import_loop, args=(stop,), daemon=True, name='import-jobs') if auto_import else None
    research_worker = Thread(target=run_research_job_loop, args=(stop,), daemon=True, name='research-jobs') if auto_research else None
    ocr_worker = Thread(target=run_ocr_slot_loop, args=(stop,), daemon=True, name='m2-ocr-slot') if auto_ocr else None
    quote_worker = (
        Thread(target=run_legacy_quote_takeover_loop, args=(stop,), daemon=True, name='quote-legacy-takeover')
        if (auto_calendar or auto_quotes)
        else None
    )
    live_threads: list[Thread] = []
    boot_kickoff_thread: Thread | None = None

    def _deferred_boot_live_kickoff() -> None:
        # Stagger initial heavy DB/network scans slightly so /api/health and first browser paint respond immediately.
        if stop.wait(1.5) or stop.is_set():
            return
        try:
            boot_owner = resolve_local_owner()
            if stop.is_set():
                return
            trigger_background_sample(boot_owner, force_live=False)
            if stop.is_set():
                return
            trigger_background_integrity_check(boot_owner, days=HISTORY_INTEGRITY_DAYS, force=False)
        except Exception:
            log.warning('Deferred boot live kickoff failed.', exc_info=True)

    try:
        if worker is not None:
            worker.start()
        if import_worker is not None:
            import_worker.start()
        if research_worker is not None:
            research_worker.start()
        if ocr_worker is not None:
            ocr_worker.start()
        if quote_worker is not None:
            quote_worker.start()
        if auto_calendar:
            live_threads = live_eng.start_live_engine(stop, notify_fn=_notify_subscribers)
            boot_kickoff_thread = Thread(
                target=_deferred_boot_live_kickoff,
                daemon=True,
                name='portfolio-boot-kickoff',
            )
            boot_kickoff_thread.start()
    except Exception:
        stop.set()
        for fn in (signal_research_job_ready, signal_ocr_slot_ready):
            try:
                fn()
            except Exception:
                pass
        try:
            live_eng.stop_live_engine(timeout=1.0)
        except Exception:
            pass
        for t in (boot_kickoff_thread, quote_worker, ocr_worker, research_worker, import_worker, worker):
            if t is not None and t.is_alive():
                t.join(timeout=1.0)
        with _LIFESPAN_LOCK:
            _LIFESPAN_ACTIVE = False
        raise
    try:
        yield
    finally:
        stop.set()
        for fn in (signal_research_job_ready, signal_ocr_slot_ready):
            try:
                fn()
            except Exception:
                pass
        try:
            live_eng.stop_live_engine(timeout=1.5)
        except Exception:
            pass
        for t in (boot_kickoff_thread, quote_worker, ocr_worker, research_worker, import_worker, worker):
            if t is not None and t.is_alive():
                t.join(timeout=1.5)
        for t in live_threads:
            if t.is_alive():
                t.join(timeout=0.5)
        try:
            from .outbound_http import close_domain_clients
            close_domain_clients()
        except Exception:
            pass
        with _LIFESPAN_LOCK:
            _LIFESPAN_ACTIVE = False
