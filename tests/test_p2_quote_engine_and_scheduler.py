"""P2 regression tests: bounded reusable Yahoo poller, single inflight, exponential backoff,
stale-unsubscribe write fence, LiveQuoteHub.remove_owner/sharing/pruning/generation fence,
partial engine startup rollback, idempotent start/stop, duplicate lifespan guard, and absolute live_sample_slot.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import time

import httpx
import pytest

from app import calendar_scheduler as sched, live_quote_engine as eng, pnl_calendar as cal


@pytest.fixture
def clean_engine():
    eng.stop_live_engine(timeout=1.5)
    eng.clear_live_engine_state()
    yield eng.LIVE_QUOTE_HUB
    eng.stop_live_engine(timeout=1.5)
    eng.clear_live_engine_state()


@pytest.mark.parametrize('interval', [7, 30, 45, 90, 125])
def test_p2_live_sample_slot_absolute_timestamp_bucketing(interval, monkeypatch):
    monkeypatch.setattr(eng, 'PERSIST_INTERVAL_SEC', interval)
    for t in range(1797472789, 1797473125):
        slot = sched.live_sample_slot(datetime.fromtimestamp(t, timezone.utc))
        assert int(slot.timestamp()) == (t // interval) * interval


def test_p2_hub_remove_owner_symbol_sharing_generation_fence_and_stale_pruning(clean_engine):
    hub = clean_engine
    now_u = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    now_bj = now_u.astimezone(eng.BJ_TZ)

    hub.set_watched_symbols('a', okx_insts={'BTC-USDT'}, yahoo_syms={'AMZN', 'NVDA'}, yahoo_markets={'AMZN': 'US', 'NVDA': 'US'}, generation=1)
    hub.set_watched_symbols('b', okx_insts={'BTC-USDT', 'ETH-USDT'}, yahoo_syms={'AMZN', 'AAPL'}, yahoo_markets={'AMZN': 'US', 'AAPL': 'US'}, generation=1)
    hub.set_crypto_tick('BTC-USDT', Decimal('100'), now_bj, source='WS', received_at_utc=now_u)
    hub.set_yahoo_tick('AMZN', Decimal('200'), now_bj, received_at_utc=now_u)
    hub.set_yahoo_tick('NVDA', Decimal('300'), now_bj, received_at_utc=now_u)

    # Removing owner 'a' keeps shared AMZN/BTC-USDT ticks, prunes unshared NVDA tick
    hub.remove_owner('a')
    okx_w, yf_w, _ = hub.get_all_watched()
    assert okx_w == {'BTC-USDT', 'ETH-USDT'}
    assert yf_w == {'AMZN', 'AAPL'}
    assert hub.get_yahoo_tick('AMZN') is not None
    assert hub.get_yahoo_tick('NVDA') is None

    # Stale generation=1 after remove_owner('a') MUST NOT resurrect 'a'
    hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms={'NVDA'}, yahoo_markets={'NVDA': 'US'}, generation=1)
    assert 'NVDA' not in hub.get_all_watched()[1]

    # Empty watch set unsubscribes 'b' cleanly and frees all remaining ticks
    hub.set_watched_symbols('b', okx_insts=set(), yahoo_syms=set(), yahoo_markets={}, generation=2)
    assert hub.get_all_watched()[0] == set()
    assert hub.get_all_watched()[1] == set()
    assert hub.get_yahoo_tick('AMZN') is None
    assert hub.get_crypto_tick('BTC-USDT') is None

    # Stale tick eviction via prune_stale_ticks
    hub.set_watched_symbols('c', okx_insts={'SOL-USDT'}, yahoo_syms={'MSFT'}, yahoo_markets={'MSFT': 'US'}, generation=1)
    old_u = now_u - timedelta(seconds=eng._TICK_STALE_PRUNE_SEC + 10)
    hub.set_yahoo_tick('MSFT', Decimal('400'), old_u.astimezone(eng.BJ_TZ), received_at_utc=old_u)
    hub.set_crypto_tick('SOL-USDT', Decimal('150'), now_bj, source='WS', received_at_utc=now_u)
    evicted = hub.prune_stale_ticks(now_utc=now_u)
    assert evicted >= 1
    assert hub.get_yahoo_tick('MSFT') is None
    assert hub.get_crypto_tick('SOL-USDT') is not None


def test_p2_yahoo_poller_bounded_pool_single_inflight_no_stale_writeback(clean_engine, monkeypatch):
    """Single bounded pool (<=4), 1 inflight/symbol, slow timeout never re-queues,
    and unsubscribe+resubscribe prevents old inflight request from writing back."""
    hub = clean_engine
    hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms={'IBM', 'S1', 'S2', 'S3', 'S4', 'S5'}, yahoo_markets={s: 'US' for s in ('IBM', 'S1', 'S2', 'S3', 'S4', 'S5')}, generation=1)
    monkeypatch.setattr(eng.market_sessions, 'get_session_info', lambda *a, **kw: {'is_open': True})
    monkeypatch.setattr(eng, 'STOCK_POLL_INTERVAL_SEC', 0.02)
    monkeypatch.setattr(eng, '_YAHOO_BATCH_TIMEOUT_SEC', 0.02)
    monkeypatch.setattr(eng, '_YAHOO_ERROR_BACKOFF_SEC', 0.05)

    active = 0
    max_active = 0
    lock = threading.Lock()
    ibm_started = threading.Event()
    ibm_release = threading.Event()
    ibm_hits = 0

    def fake_fetch(sym, *, now_utc=None, **kw):
        nonlocal active, max_active, ibm_hits
        with lock:
            active += 1
            if active > max_active:
                max_active = active
        try:
            if sym == 'IBM':
                with lock:
                    ibm_hits += 1
                    hit_no = ibm_hits
                if hit_no == 1:
                    ibm_started.set()
                    ibm_release.wait(2.0)
                    return ((now_utc or cal.now()).astimezone(eng.BJ_TZ), Decimal('999'))
                return ((now_utc or cal.now()).astimezone(eng.BJ_TZ), Decimal('456'))
            time.sleep(0.03)
            return ((now_utc or cal.now()).astimezone(eng.BJ_TZ), Decimal('123'))
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(eng, 'fetch_fast_yahoo_spot', fake_fetch)
    stop = threading.Event()
    t = threading.Thread(target=eng._run_yahoo_poller_thread, args=(stop,), daemon=True)
    t.start()
    try:
        assert ibm_started.wait(2.0)
        time.sleep(0.25)
        assert max_active <= eng._YAHOO_MAX_WORKERS
        assert ibm_hits == 1
        # Unsubscribe & resubscribe 'IBM' while original slow request is still running
        hub.remove_owner('a')
        hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms={'IBM'}, yahoo_markets={'IBM': 'US'}, generation=2)
        ibm_release.set()
        time.sleep(0.15)
        # Old epoch tick (999) MUST NOT have been written back!
        cur_tick = hub.get_yahoo_tick('IBM')
        assert cur_tick is None or cur_tick.price != Decimal('999')
    finally:
        stop.set()
        ibm_release.set()
        t.join(3.0)
    assert not t.is_alive()


def test_p2_fetch_fast_yahoo_spot_uses_split_connect_read_timeout(monkeypatch):
    seen_timeouts: list[httpx.Timeout] = []

    class DummyClient:
        def get(self, url, timeout=None):
            seen_timeouts.append(timeout)
            raise RuntimeError('stop after capture')

    monkeypatch.setattr(cal, '_get_http_client', lambda: DummyClient())
    assert eng.fetch_fast_yahoo_spot('AAPL', timeout_sec=3.5) is None
    assert seen_timeouts and isinstance(seen_timeouts[0], httpx.Timeout)
    assert seen_timeouts[0].connect == pytest.approx(2.0)
    assert seen_timeouts[0].read == pytest.approx(3.5)


def test_p2_partial_engine_startup_rollback_and_idempotent_start_stop(clean_engine, monkeypatch):
    """If thread #2 fails to start, thread #1 is signaled to stop and joined cleanly;
    repeated start_live_engine calls are idempotent; stop_live_engine reaps all threads."""
    real_thread = eng.Thread
    started_stops: list[threading.Event] = []
    call_idx = 0

    class FlakyThread(real_thread):
        def start(self):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 2:
                raise RuntimeError('simulated thread #2 start failure')
            if self._args:
                started_stops.append(self._args[0])
            super().start()

    monkeypatch.setattr(eng, 'Thread', FlakyThread)
    stop = threading.Event()
    with pytest.raises(RuntimeError, match='simulated thread #2'):
        eng.start_live_engine(stop, notify_fn=lambda o, e: None)
    assert stop.is_set()
    assert eng._ENGINE_THREADS == []
    assert eng._ENGINE_STOP is None

    # Restore real Thread -> idempotent start & clean stop
    monkeypatch.setattr(eng, 'Thread', real_thread)
    stop2 = threading.Event()
    t1 = eng.start_live_engine(stop2, notify_fn=lambda o, e: None)
    t2 = eng.start_live_engine(stop2, notify_fn=lambda o, e: None)
    assert len(t1) == 3
    assert t1 == t2
    eng.stop_live_engine(timeout=2.0)
    assert all(not th.is_alive() for th in t1)
    assert eng._ENGINE_THREADS == []


def test_p2_lifespan_duplicate_guard_and_failure_rollback(clean_engine, monkeypatch):
    monkeypatch.delenv('PYTEST_CURRENT_TEST', raising=False)
    monkeypatch.setenv('CALENDAR_AUTO_REFRESH', 'true')
    monkeypatch.setattr(sched, 'resolve_local_owner', lambda: 'legacy')
    worker_stops: list[threading.Event] = []
    eng_starts = 0

    def fake_loop(stop, *a, **kw):
        worker_stops.append(stop)
        stop.wait(5.0)

    def fake_start(stop, notify_fn):
        nonlocal eng_starts
        eng_starts += 1
        return []

    monkeypatch.setattr(sched, 'run_loop', fake_loop)
    monkeypatch.setattr(eng, 'start_live_engine', fake_start)
    monkeypatch.setattr('app.portfolio_live.trigger_background_sample', lambda *a, **kw: False)

    async def run_nested():
        async with sched.calendar_lifespan(None):
            # Nested/duplicate start in same process must NOT spawn a second worker or engine
            async with sched.calendar_lifespan(None):
                pass
            assert len(worker_stops) == 1
            assert eng_starts == 1

    asyncio.run(run_nested())
    assert worker_stops[0].is_set()
    assert sched._LIFESPAN_ACTIVE is False


def test_p2_yahoo_poller_exponential_backoff_and_midnight_rollover_unsubscribes(clean_engine, monkeypatch):
    """Consecutive Yahoo failures apply exponential backoff capped at _YAHOO_MAX_BACKOFF_SEC,
    and forward midnight rollover removes owner subscriptions cleanly."""
    hub = clean_engine
    hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms={'FAIL'}, yahoo_markets={'FAIL': 'US'}, generation=1)
    monkeypatch.setattr(eng.market_sessions, 'get_session_info', lambda *a, **kw: {'is_open': True})
    monkeypatch.setattr(eng, 'STOCK_POLL_INTERVAL_SEC', 0.02)
    monkeypatch.setattr(eng, '_YAHOO_BATCH_TIMEOUT_SEC', 0.1)
    monkeypatch.setattr(eng, '_YAHOO_ERROR_BACKOFF_SEC', 0.12)
    monkeypatch.setattr(eng, '_YAHOO_MAX_BACKOFF_SEC', 0.5)

    hit_times: list[float] = []

    def fail_fetch(sym, **kw):
        hit_times.append(time.monotonic())
        return None

    monkeypatch.setattr(eng, 'fetch_fast_yahoo_spot', fail_fetch)
    stop = threading.Event()
    t = threading.Thread(target=eng._run_yahoo_poller_thread, args=(stop,), daemon=True)
    t.start()
    try:
        time.sleep(0.55)
    finally:
        stop.set()
        t.join(2.0)
    # With exponential backoff (0.12s -> 0.24s -> ...), hits within 0.55s must stay <= 3 (not ~25!)
    assert 2 <= len(hit_times) <= 3
    assert (hit_times[2] - hit_times[1]) > (hit_times[1] - hit_times[0]) * 1.4 if len(hit_times) >= 3 else True

    # Forward midnight rollover in recompute_owner_live_doc_in_memory also clears owner hub subscriptions
    t0 = datetime(2026, 12, 17, 10, 0, tzinfo=eng.BJ_TZ)
    eng.register_owner_baseline(
        'u_roll',
        '2026-12-17',
        {'date': '2026-12-17', 'latest_seq': 1, 'curve_version': 1, 'points': [{'ts': int(t0.timestamp()), 'seq': 1, 'by_currency': {}}], 'per_currency': {}},
        live_assets=[{'kind': 'crypto', 'currency': 'USDT', 'okx_inst': 'BTC-USDT', 'base_price': '100', 'end_qty': '1'}],
        okx_insts={'BTC-USDT'},
        yahoo_syms=set(),
        yahoo_markets={},
    )
    assert 'BTC-USDT' in hub.get_all_watched()[0]
    assert eng.recompute_owner_live_doc_in_memory('u_roll', now_utc=(t0 + timedelta(days=1)).astimezone(timezone.utc), force=True) is None
    assert 'BTC-USDT' not in hub.get_all_watched()[0]


def test_p2_yahoo_poller_16_symbol_round_robin_fairness_max_4_workers(clean_engine, monkeypatch):
    from collections import Counter

    hub = clean_engine
    syms = [f'X{k:02d}' for k in range(16)]
    hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms=set(syms), yahoo_markets={s: 'US' for s in syms}, generation=1)
    monkeypatch.setattr(eng.market_sessions, 'get_session_info', lambda *a, **kw: {'is_open': True})
    monkeypatch.setattr(eng, 'STOCK_POLL_INTERVAL_SEC', 0.035)
    monkeypatch.setattr(eng, '_YAHOO_BATCH_TIMEOUT_SEC', 0.02)

    active: set[str] = set()
    seen: Counter[str] = Counter()
    overlap: list[str] = []
    threads: set[threading.Thread] = set()
    lock = threading.Lock()

    def fake(sym, *, now_utc=None, **kw):
        with lock:
            if sym in active or len(active) >= 4:
                overlap.append(sym)
            active.add(sym)
            threads.add(threading.current_thread())
            seen[sym] += 1
        time.sleep(0.045)
        with lock:
            active.discard(sym)
        return ((now_utc or cal.now()).astimezone(eng.BJ_TZ), Decimal('13'))

    monkeypatch.setattr(eng, 'fetch_fast_yahoo_spot', fake)
    stop = threading.Event()
    t = threading.Thread(target=eng._run_yahoo_poller_thread, args=(stop,), daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(seen) < len(syms):
            time.sleep(0.05)
    finally:
        stop.set()
        t.join(3.0)
    assert not t.is_alive()
    assert not overlap
    assert len(threads) <= 4
    assert set(seen.keys()) == set(syms), seen


def test_p2_same_symbol_unsub_resub_churn_keeps_single_inflight(clean_engine, monkeypatch):
    """Repeated unsubscribe/resubscribe while a slow request is still executing MUST keep occupying
    the inflight slot until completion (zero duplicate concurrent requests for the same symbol)."""
    hub = clean_engine
    hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms={'MSFT'}, yahoo_markets={'MSFT': 'US'}, generation=1)
    monkeypatch.setattr(eng.market_sessions, 'get_session_info', lambda *a, **kw: {'is_open': True})
    monkeypatch.setattr(eng, 'STOCK_POLL_INTERVAL_SEC', 0.02)
    monkeypatch.setattr(eng, '_YAHOO_BATCH_TIMEOUT_SEC', 0.01)

    release = threading.Event()
    stop = threading.Event()
    started = threading.Event()
    hits: list[str] = []

    def slow(sym, *a, **kw):
        hits.append(sym)
        if len(hits) == 1:
            started.set()
            release.wait(2.0)
            return ((kw.get('now_utc') or cal.now()).astimezone(eng.BJ_TZ), Decimal('777'))
        return ((kw.get('now_utc') or cal.now()).astimezone(eng.BJ_TZ), Decimal('888'))

    monkeypatch.setattr(eng, 'fetch_fast_yahoo_spot', slow)
    th = threading.Thread(target=eng._run_yahoo_poller_thread, args=(stop,), daemon=True)
    th.start()
    try:
        assert started.wait(1.0)
        for gen in (2, 4, 6):
            hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms=set(), yahoo_markets={}, generation=gen)
            time.sleep(0.05)
            hub.set_watched_symbols('a', okx_insts=set(), yahoo_syms={'MSFT'}, yahoo_markets={'MSFT': 'US'}, generation=gen + 1)
            time.sleep(0.05)
        assert hits == ['MSFT']
        # Release old request -> stale epoch result (777) must be discarded cleanly
        release.set()
        time.sleep(0.05)
        assert hub.get_yahoo_tick('MSFT') is None or hub.get_yahoo_tick('MSFT').price != Decimal('777')
    finally:
        stop.set()
        release.set()
        th.join(2.0)
    assert not th.is_alive()



