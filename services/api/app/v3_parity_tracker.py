"""Non-blocking, zero-business-write v3 parity monitor (B1).

Tracks three distinct scopes (never conflating partial checks with full-range pass!):
- `incremental`: post-commit throttled check of date-scoped curve/FX/calendar domains.
- `close_day`: post-close complete check for the closed trading date (`day_str`) across
  all fact domains + that day's curves/FX/calendar; updates `last_close_*` ONLY and NEVER
  falsely refreshes `last_full_success_at`!
- `full`: complete check across ALL dates & ALL domains; updates `last_full_*`.

Retry & concurrency guarantees:
- Per-key retry cap (`MAX_RETRIES_PER_KEY = 3`) with exponential backoff (`5s, 10s, 20s`).
- Condition-variable due-time scheduler: a backed-off key for one owner NEVER blocks ready
  checks for other owners.
- Safe thread-start failure handling (`_WORKER_RUNNING` resets cleanly on exception) and
  race-free exit under `_COND`.
- Disabled automatically during pytest unless called synchronously.
"""
from __future__ import annotations

from datetime import datetime
import os
from threading import Condition, Thread
import time
from typing import Any
from zoneinfo import ZoneInfo

from .config import PRIVATE
from .db import engine as default_engine, now
from .v3_parity import run_readonly_v3_parity

BJ_TZ = ZoneInfo('Asia/Shanghai')
INCREMENTAL_COOLDOWN_SEC = 60.0
POST_CLOSE_HOUR_BJ = 16
MAX_PENDING_RETRIES = 32
MAX_RETRIES_PER_KEY = 3
BACKOFF_BASE_SEC = 5.0

_COND = Condition()
_WORKER_RUNNING = False
# key = (owner, day_str, mode) where mode in {'incremental', 'close_day'} -> due monotonic timestamp
_DUE_QUEUE: dict[tuple[str, str, str], float] = {}
_RETRY_COUNTS: dict[tuple[str, str, str], int] = {}
_LAST_ENQUEUE_MONO: dict[tuple[str, str, str], float] = {}
_LAST_CLOSE_CHECK_DATE: dict[str, str] = {}
_STATE_BY_OWNER: dict[str, dict[str, Any]] = {}


def _owner_state(owner: str) -> dict[str, Any]:
    return _STATE_BY_OWNER.setdefault(owner, {
        'last_full_status': 'unverified',
        'last_full_checked_at': None,
        'last_full_success_at': None,
        'last_full_diff_count': 0,
        'last_incremental_status': 'unverified',
        'last_incremental_checked_at': None,
        'last_incremental_success_at': None,
        'last_incremental_diff_count': 0,
        'last_incremental_date': None,
        'last_close_status': 'unverified',
        'last_close_checked_at': None,
        'last_close_success_at': None,
        'last_close_diff_count': 0,
        'last_close_check_date': None,
        'unverified_domains': [],
        'last_error': None,
    })


def record_parity_result(
    owner: str,
    result: dict[str, Any],
    *,
    is_close_check: bool = False,
    close_date: str | None = None,
) -> None:
    """Update read-only in-memory monitor state strictly matching the verified scope."""
    with _COND:
        st = _owner_state(owner)
        checked_at = result.get('checked_at') or now().isoformat()
        status = str(result.get('status') or ('pass' if result.get('ok') else 'unverified'))
        diff_cnt = int(result.get('total_diff_count') or 0)
        unv = list(result.get('unverified_domains') or [])
        scope = str(result.get('scope') or 'full')
        dates = result.get('target_dates') or []
        eff_date = close_date or (dates[0] if dates else None)

        if scope == 'close_day' or is_close_check:
            st['last_close_status'] = status
            st['last_close_checked_at'] = checked_at
            st['last_close_diff_count'] = diff_cnt
            st['last_close_check_date'] = eff_date
            if status == 'pass':
                st['last_close_success_at'] = checked_at
                st['last_error'] = None
                if eff_date:
                    _LAST_CLOSE_CHECK_DATE[owner] = eff_date
            # NOTE: NEVER overwrite `last_full_success_at` on a single-day `close_day` check!
        elif scope == 'incremental':
            st['last_incremental_status'] = status
            st['last_incremental_checked_at'] = checked_at
            st['last_incremental_diff_count'] = diff_cnt
            st['last_incremental_date'] = eff_date
            if status == 'pass':
                st['last_incremental_success_at'] = checked_at
                st['last_error'] = None
        else:
            st['last_full_status'] = status
            st['last_full_checked_at'] = checked_at
            st['last_full_diff_count'] = diff_cnt
            st['unverified_domains'] = unv
            if status == 'pass':
                st['last_full_success_at'] = checked_at
                st['last_error'] = None


def get_parity_monitor_status(owner: str) -> dict[str, Any]:
    with _COND:
        st = dict(_owner_state(owner))
        st['pending_retries'] = sum(1 for (ow, _d, _m) in _DUE_QUEUE if ow == owner)
        return st


def run_incremental_check_now(
    owner: str,
    day_str: str,
    *,
    engine=None,
    is_close_check: bool = False,
    backups_dir=None,
) -> dict[str, Any]:
    """Synchronously run a strictly read-only `incremental` or `close_day` check."""
    eff_engine = engine if engine is not None else default_engine
    eff_scope = 'close_day' if is_close_check else 'incremental'
    eff_backups_dir = backups_dir if backups_dir is not None else ((PRIVATE / 'backups') if is_close_check else None)
    try:
        res = run_readonly_v3_parity(
            eff_engine,
            owner_filter=owner,
            target_dates={day_str},
            scope=eff_scope,
            backups_dir=eff_backups_dir,
        )
        record_parity_result(owner, res, is_close_check=is_close_check, close_date=day_str if is_close_check else None)
        return res
    except Exception as exc:
        err_res = {
            'ok': False,
            'status': 'unverified',
            'scope': eff_scope,
            'target_dates': [day_str],
            'checked_at': now().isoformat(),
            'total_diff_count': 0,
            'unverified_domains': ['all'],
            'diffs': [{'check': 'tracker_error', 'domain': 'all', 'kind': 'error', 'key': day_str, 'legacy': None, 'v3': None, 'reason': f'{type(exc).__name__}: {exc}'}],
        }
        with _COND:
            _owner_state(owner)['last_error'] = f'{type(exc).__name__}: {str(exc)[:200]}'
        record_parity_result(owner, err_res, is_close_check=is_close_check, close_date=day_str if is_close_check else None)
        return err_res


def run_full_check_now(owner: str, *, engine=None, backups_dir=None) -> dict[str, Any]:
    """Synchronously run a strictly read-only full parity check across ALL dates & domains."""
    eff_engine = engine if engine is not None else default_engine
    eff_backups_dir = backups_dir if backups_dir is not None else (PRIVATE / 'backups')
    res = run_readonly_v3_parity(eff_engine, owner_filter=owner, scope='full', backups_dir=eff_backups_dir)
    record_parity_result(owner, res)
    return res


def _next_ready_item() -> tuple[tuple[str, str, str] | None, float | None]:
    """Return `(ready_key, None)` if due now, or `(None, wait_sec)` for earliest future retry."""
    now_m = time.monotonic()
    if not _DUE_QUEUE:
        return None, None
    ready_key = None
    earliest_due = None
    for k, due in _DUE_QUEUE.items():
        if due <= now_m:
            if ready_key is None or due < _DUE_QUEUE[ready_key]:
                ready_key = k
        elif earliest_due is None or due < earliest_due:
            earliest_due = due
    if ready_key is not None:
        _DUE_QUEUE.pop(ready_key, None)
        return ready_key, None
    assert earliest_due is not None
    return None, max(0.05, earliest_due - now_m)


def _drain_pending_worker() -> None:
    global _WORKER_RUNNING
    try:
        while True:
            with _COND:
                item, wait_sec = _next_ready_item()
                if item is None:
                    if wait_sec is None:
                        # Single handoff point in `finally` avoids double-spawn race at exit boundary!
                        return
                    _COND.wait(timeout=min(wait_sec, 30.0))
                    continue
            owner, day_str, mode = item
            res = run_incremental_check_now(
                owner,
                day_str,
                is_close_check=(mode == 'close_day'),
                backups_dir=(PRIVATE / 'backups') if mode == 'close_day' else None,
            )
            status = res.get('status')
            with _COND:
                if status == 'unverified':
                    tries = _RETRY_COUNTS.get(item, 0) + 1
                    if tries <= MAX_RETRIES_PER_KEY and len(_DUE_QUEUE) < MAX_PENDING_RETRIES:
                        _RETRY_COUNTS[item] = tries
                        delay = BACKOFF_BASE_SEC * (2 ** (tries - 1))
                        _DUE_QUEUE[item] = time.monotonic() + delay
                    else:
                        _RETRY_COUNTS.pop(item, None)
                        _owner_state(owner)['last_error'] = f'max_retries_exceeded:{mode}:{day_str}'
                else:
                    # Both `'pass'` and deterministic `'diff'` stop retry loop until next commit
                    _RETRY_COUNTS.pop(item, None)
    finally:
        with _COND:
            if _DUE_QUEUE:
                # Re-spawn safely only if new work arrived right during exit race
                try:
                    t = Thread(target=_drain_pending_worker, name='v3-parity-incremental', daemon=True)
                    t.start()
                    _WORKER_RUNNING = True
                except Exception as exc:
                    _WORKER_RUNNING = False
                    for ow, _d, _m in _DUE_QUEUE:
                        _owner_state(ow)['last_error'] = f'thread_restart_failed:{type(exc).__name__}'
            else:
                _WORKER_RUNNING = False


def schedule_incremental_parity_check(
    owner: str,
    day_str: str,
    *,
    force: bool = False,
    now_bj_override: datetime | None = None,
) -> bool:
    """Enqueue a non-blocking read-only post-commit check (throttled per owner/day/mode).

    Never blocks callers and is automatically disabled during pytest unless `force=True`.
    """
    if not force and os.environ.get('PYTEST_CURRENT_TEST'):
        return False
    global _WORKER_RUNNING
    now_m = time.monotonic()
    now_bj = now_bj_override or datetime.now(BJ_TZ)
    mode = (
        'close_day'
        if (day_str == now_bj.date().isoformat() and now_bj.hour >= POST_CLOSE_HOUR_BJ and _LAST_CLOSE_CHECK_DATE.get(owner) != day_str)
        else 'incremental'
    )
    key = (owner, day_str, mode)
    with _COND:
        last_m = _LAST_ENQUEUE_MONO.get(key, 0.0)
        if not force and (now_m - last_m) < INCREMENTAL_COOLDOWN_SEC:
            return False
        if len(_DUE_QUEUE) >= MAX_PENDING_RETRIES and key not in _DUE_QUEUE:
            return False
        _LAST_ENQUEUE_MONO[key] = now_m
        _DUE_QUEUE[key] = now_m
        _RETRY_COUNTS.pop(key, None)
        if _WORKER_RUNNING:
            _COND.notify_all()
            return True
        _WORKER_RUNNING = True
        try:
            t = Thread(target=_drain_pending_worker, name='v3-parity-incremental', daemon=True)
            t.start()
        except Exception as exc:
            _WORKER_RUNNING = False
            _DUE_QUEUE.pop(key, None)
            _owner_state(owner)['last_error'] = f'thread_start_failed:{type(exc).__name__}'
            return False
    return True


def reset_tracker_state_for_tests() -> None:
    """Helper for isolated unit tests to reset in-memory tracker maps cleanly."""
    global _WORKER_RUNNING
    with _COND:
        _DUE_QUEUE.clear()
        _RETRY_COUNTS.clear()
        _LAST_ENQUEUE_MONO.clear()
        _LAST_CLOSE_CHECK_DATE.clear()
        _STATE_BY_OWNER.clear()
        _WORKER_RUNNING = False
        _COND.notify_all()
