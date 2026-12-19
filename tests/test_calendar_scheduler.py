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
