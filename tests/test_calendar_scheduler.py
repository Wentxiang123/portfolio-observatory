from datetime import datetime, timezone
from app.calendar_scheduler import BEIJING, refresh_slot, run_loop


def test_midnight_slot_and_utc():
    for minute, expected in [(4, '2026-12-16 23:05'), (5, '2026-12-17 00:05')]:
        instant = datetime(2026, 12, 16, 16, minute, tzinfo=timezone.utc)
        assert refresh_slot(instant).strftime('%Y-%m-%d %H:%M') == expected


def test_start_midnight_retry_and_resume():
    times = ['23:59', '00:04', '00:05', '00:06', '00:07', '09:38']
    runs = []
    class FakeStop:
        index = 0
        def is_set(self):
            return self.index >= len(times)
        def wait(self, delay):
            self.index += 1
    stop = FakeStop()
    def clock():
        h, m = map(int, times[stop.index].split(':'))
        return datetime(2026, 12, 16 if h == 23 else 17, h, m, tzinfo=BEIJING)
    def refresh():
        runs.append(times[stop.index])
        if len(runs) == 2:
            raise OSError('temporary outage')
    run_loop(stop, refresh, clock)
    assert runs == ['23:59', '00:05', '00:06', '09:38']


def test_run_loop_initial_delay_and_early_stop():
    waits = []
    runs = []

    class _EarlyStop:
        def is_set(self):
            return False

        def wait(self, delay):
            waits.append(delay)
            return True

    run_loop(
        _EarlyStop(),
        refresh=lambda: runs.append('ran'),
        clock=lambda: datetime(2026, 12, 16, 10, 0, tzinfo=BEIJING),
        initial_delay_sec=2.0,
    )
    assert waits == [2.0]
    assert runs == []


def test_fill_prices_split_intraday_returns():
    from decimal import Decimal as D
    from app.pnl_calendar import _compute_asset_intraday_pnl
    def at(hour):
        return datetime(2026, 12, 16, hour, tzinfo=BEIJING)
    bars = [(at(12), D(115)), (at(15), D(125))]
    changes = [(at(13), D(-3), D(120)), (at(10), D(2), D(110))]
    result, _, points = _compute_asset_intraday_pnl(D(100), bars, D(1), changes)
    assert D(points[0]['pnl']) == 25
    assert result == 40


def test_no_future_snapshot_or_archived_quantity():
    from types import SimpleNamespace
    from app.pnl_calendar import _snapshot_for_day
    def instant(day):
        return datetime(2026, 12, day, tzinfo=BEIJING)
    row = dict(account_id='abc', symbol='ETF')
    old = SimpleNamespace(as_of=instant(11), archived=False)
    closed = SimpleNamespace(as_of=instant(13), archived=True)
    history = {('abc', 'ETF'): [closed, old]}
    assert _snapshot_for_day(history, row, instant(11)) is None
    assert _snapshot_for_day(history, row, instant(13)) is old
    assert _snapshot_for_day(history, row, instant(14)) is None


def test_calendar_lifespan_shutdown_joins_ocr_and_boot_kickoff_and_guards_duplicate(monkeypatch):
    import asyncio
    from app import calendar_scheduler as cs, import_jobs, portfolio_live, research_jobs
    from app.ingestion import ocr_slot

    monkeypatch.delenv('PYTEST_CURRENT_TEST', raising=False)
    monkeypatch.setenv('CALENDAR_AUTO_REFRESH', 'true')
    monkeypatch.setenv('IMPORT_AUTO_WORKER', 'true')
    monkeypatch.setenv('AUTO_QUOTES', 'true')
    monkeypatch.setenv('RESEARCH_JOBS_AUTO_WORKER', 'true')
    monkeypatch.setenv('M2_OCR_AUTO_WORKER', 'true')

    started: list[str] = []
    stopped: list[str] = []
    kickoff_calls: list[str] = []

    def _stub_loop(name):
        def _run(stop, *args, **kwargs):
            started.append(name)
            stop.wait(10.0)
            stopped.append(name)
        return _run

    monkeypatch.setattr(cs, 'run_loop', _stub_loop('calendar'))
    monkeypatch.setattr(import_jobs, 'run_import_loop', _stub_loop('import'))
    monkeypatch.setattr(import_jobs, 'run_legacy_quote_takeover_loop', _stub_loop('quote'))
    monkeypatch.setattr(research_jobs, 'run_research_job_loop', _stub_loop('research'))
    monkeypatch.setattr(ocr_slot, 'run_ocr_slot_loop', _stub_loop('ocr'))
    monkeypatch.setattr(cs.live_eng, 'start_live_engine', lambda stop, notify_fn=None: [])
    monkeypatch.setattr(cs.live_eng, 'stop_live_engine', lambda timeout=1.5: stopped.append('live'))
    monkeypatch.setattr(portfolio_live, 'trigger_background_sample', lambda owner, force_live=False: kickoff_calls.append('sample'))
    monkeypatch.setattr(portfolio_live, 'trigger_background_integrity_check', lambda owner, days=14, force=False: kickoff_calls.append('integrity'))

    async def _exercise():
        async with cs.calendar_lifespan(None):
            assert cs._LIFESPAN_ACTIVE is True
            # Duplicate nested entry must NOT double-start workers!
            before_count = len(started)
            async with cs.calendar_lifespan(None):
                assert len(started) == before_count
        # After clean exit, OCR worker & all other workers must have stopped and _LIFESPAN_ACTIVE reset!
        assert cs._LIFESPAN_ACTIVE is False
        assert 'ocr' in started and 'ocr' in stopped
        assert 'calendar' in stopped
        # Early shutdown (<1.5s) cancels deferred boot kickoff cleanly!
        assert kickoff_calls == []

    asyncio.run(_exercise())


def test_calendar_lifespan_startup_exception_resets_active_flag_and_cleans_up(monkeypatch):
    import asyncio
    from app import calendar_scheduler as cs, import_jobs, research_jobs
    from app.ingestion import ocr_slot

    monkeypatch.delenv('PYTEST_CURRENT_TEST', raising=False)
    monkeypatch.setenv('CALENDAR_AUTO_REFRESH', 'true')
    monkeypatch.setenv('IMPORT_AUTO_WORKER', 'false')
    monkeypatch.setenv('AUTO_QUOTES', 'false')
    monkeypatch.setenv('RESEARCH_JOBS_AUTO_WORKER', 'false')
    monkeypatch.setenv('M2_OCR_AUTO_WORKER', 'false')

    stopped: list[str] = []

    def _cal_loop(stop, *args, **kwargs):
        stop.wait(10.0)
        stopped.append('calendar')

    monkeypatch.setattr(cs, 'run_loop', _cal_loop)
    monkeypatch.setattr(import_jobs, 'run_legacy_quote_takeover_loop', lambda stop: stop.wait(10.0))
    monkeypatch.setattr(cs.live_eng, 'start_live_engine', lambda stop, notify_fn=None: (_ for _ in ()).throw(RuntimeError('live boom')))
    monkeypatch.setattr(cs.live_eng, 'stop_live_engine', lambda timeout=1.0: (_ for _ in ()).throw(RuntimeError('secondary stop err')))
    monkeypatch.setattr(research_jobs, 'signal_research_job_ready', lambda: None)
    monkeypatch.setattr(ocr_slot, 'signal_ocr_slot_ready', lambda: None)

    async def _exercise():
        try:
            async with cs.calendar_lifespan(None):
                pass
            raise AssertionError('expected RuntimeError')
        except RuntimeError as exc:
            assert 'live boom' in str(exc)
        # Even though stop_live_engine raised secondary error, _LIFESPAN_ACTIVE MUST be reset and worker joined!
        assert cs._LIFESPAN_ACTIVE is False
        assert 'calendar' in stopped

    asyncio.run(_exercise())


def test_run_loop_stop_during_slow_calendar_check_skips_all_followups(monkeypatch):
    """If stop is signaled while `run_daily_calendar_check_if_needed` is blocking/slow,
    run_loop must exit immediately on return without firing integrity check, alerts, refresh, or live_sample."""
    from threading import Event
    from app import calendar_scheduler as cs, portfolio_live

    stop = Event()
    called: list[str] = []

    def _slow_cal_check(_d):
        called.append('cal_check')
        # Simulate shutdown signaling stop while the slow check is in flight
        stop.set()
        return {'extended_calendars': ['US']}

    monkeypatch.setattr(cs.market_sessions, 'run_daily_calendar_check_if_needed', _slow_cal_check)
    monkeypatch.setattr(
        cs.market_sessions,
        'emit_daily_calendar_alerts_if_needed',
        lambda _d: called.append('alerts'),
    )
    monkeypatch.setattr(
        portfolio_live,
        'trigger_background_integrity_check',
        lambda *a, **kw: called.append('integrity'),
    )

    run_loop(
        stop,
        refresh=lambda: called.append('refresh'),
        clock=lambda: datetime(2026, 12, 16, 10, 10, tzinfo=BEIJING),
        live_sample=lambda: called.append('live_sample'),
    )
    assert called == ['cal_check']
