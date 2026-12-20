"""Decoupled 3-stage second-level live portfolio quote & recomputation engine.

Separates:
1. Quote ingestion (public market data only, NEVER private holdings):
   - Crypto (OKX): persistent public WebSocket (443 primary, 8443 fallback) at 1–3s cadence,
     with 3s REST ticker fallback while reconnecting.
   - Stocks / ETFs & CN feeder target ETFs: lightweight 5s open-session poller with bounded
     timeouts and per-symbol backoff (skips closed exchanges).
   - Pure bond funds: daily official NAV only (no second-level polling).
2. In-memory portfolio recomputation (every 1–3s, default 2s):
   - Recomputes per-currency PnL, total assets, CN feeder estimates (following target ETF),
     and appends/updates the live tail point strictly in memory with ZERO DB writes.
   - Triggers SSE subscribers immediately for 1–3s incremental frontend push.
3. History curve persistence (every 30–60s, default 30s):
   - Handled by `portfolio_live.sample_and_persist_live_day` + `calendar_scheduler`,
     preserving strictly monotonic `seq` across in-memory ticks and DB flushes.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
import copy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
import json
import logging
from threading import Event, Lock, Thread
import time
from typing import Any, Callable
from urllib.parse import quote as urlquote
from zoneinfo import ZoneInfo

from . import market_sessions
from . import pnl_calendar as cal
from . import valuation_core as vc

log = logging.getLogger('uvicorn.error')

BJ_TZ = ZoneInfo('Asia/Shanghai')

# Single source of truth for all live-engine cadences (exposed in API `data_quality` & UI)
CRYPTO_WS_INTERVAL_SEC = 2     # Target 1–3s WebSocket quote cadence
STOCK_POLL_INTERVAL_SEC = 5    # Target 3–10s open-session stock/ETF/target-ETF check
RECOMPUTE_INTERVAL_SEC = 2     # Target 1–3s in-memory portfolio recomputation
PUSH_INTERVAL_SEC = 2          # Target 1–3s frontend SSE incremental push
PERSIST_INTERVAL_SEC = 30      # Target 30–60s PostgreSQL history curve persistence

_OKX_WS_ENDPOINTS: tuple[tuple[str, str], ...] = (
    ('wss://ws.okx.com:443/ws/v5/public', '443'),
    ('wss://ws.okx.com:8443/ws/v5/public', '8443'),
)
_YAHOO_CONNECT_TIMEOUT_SEC = 2.0
_YAHOO_FAST_TIMEOUT_SEC = 3.5
_YAHOO_BATCH_TIMEOUT_SEC = 4.5
_YAHOO_ERROR_BACKOFF_SEC = 15.0
_YAHOO_MAX_BACKOFF_SEC = 120.0
_YAHOO_MAX_WORKERS = 4
_TICK_STALE_PRUNE_SEC = 900.0
_MAX_MEMORY_TAIL_POINTS = 60
_ANOMALOUS_ETF_RETURN_THRESHOLD = Decimal('0.12')


@dataclass(frozen=True)
class LiveSpotTick:
    price: Decimal
    quote_dt_bj: datetime
    received_at_utc: datetime
    source: str
    mode: str  # 'websocket' | 'polling'


@dataclass
class OwnerLiveBaseline:
    owner: str
    day_str: str
    stored_doc: dict[str, Any]
    live_assets: list[dict[str, Any]]
    base_latest_quote_dt_bj: datetime | None
    registered_at_utc: datetime
    generation: int = 0
    base_seq: int = 0
    sample_started_at_utc: datetime | None = None
    updated_at_str: str = ''
    # Mutable in-memory live overlay state (protected by _MEM_LOCK)
    mem_doc: dict[str, Any] | None = None
    last_applied_sig: str = ''
    last_mem_seq: int = 0
    mem_tail_count: int = 0
    mem_epoch: int = 0
    # P1: Atomic per-asset baseline & live overlay + cached read metadata (zero-DB hot path)
    stored_assets_doc: dict[str, Any] | None = None
    mem_assets_doc: dict[str, Any] | None = None
    current_holding_assets: list[dict[str, Any]] = field(default_factory=list)
    review_store: dict[str, Any] | None = None
    asset_tail_counts: dict[str, int] = field(default_factory=dict)
    holdings_dirty: bool = False
    docs_dirty: bool = False
    review_dirty: bool = False


class LiveQuoteHub:
    """Thread-safe public quote hub shared across all owners (NEVER stores private holdings)."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._crypto_ticks: dict[str, LiveSpotTick] = {}
        self._yahoo_ticks: dict[str, LiveSpotTick] = {}
        self._watched_by_owner: dict[str, dict[str, Any]] = {}
        self._watch_gen_by_owner: dict[str, int] = {}
        self._watch_epoch_okx: dict[str, int] = {}
        self._watch_epoch_yahoo: dict[str, int] = {}
        self._crypto_ws_connected: bool = False
        self._crypto_mode: str = 'idle'  # 'websocket' | 'polling' | 'idle'
        self._quote_seq: int = 0
        self._last_crypto_emit_mono: dict[str, float] = {}
        self.dirty_event = Event()
        self.watch_changed_event = Event()

    def clear(self) -> None:
        with self._lock:
            self._crypto_ticks.clear()
            self._yahoo_ticks.clear()
            self._watched_by_owner.clear()
            self._watch_gen_by_owner.clear()
            self._watch_epoch_okx.clear()
            self._watch_epoch_yahoo.clear()
            self._crypto_ws_connected = False
            self._crypto_mode = 'idle'
            self._quote_seq = 0
            self._last_crypto_emit_mono.clear()
            self.dirty_event.clear()
            self.watch_changed_event.clear()

    def _prune_unwatched_ticks_locked(self) -> int:
        okx_all: set[str] = set()
        yf_all: set[str] = set()
        for entry in self._watched_by_owner.values():
            okx_all.update(entry.get('okx') or ())
            yf_all.update(entry.get('yahoo') or ())
        removed = 0
        for inst in [k for k in self._crypto_ticks if k not in okx_all]:
            self._crypto_ticks.pop(inst, None)
            self._last_crypto_emit_mono.pop(inst, None)
            removed += 1
        for inst in [k for k in self._last_crypto_emit_mono if k not in okx_all]:
            self._last_crypto_emit_mono.pop(inst, None)
        for sym in [k for k in self._yahoo_ticks if k not in yf_all]:
            self._yahoo_ticks.pop(sym, None)
            removed += 1
        for inst in [k for k in self._watch_epoch_okx if k not in okx_all]:
            self._watch_epoch_okx[inst] += 1
        for sym in [k for k in self._watch_epoch_yahoo if k not in yf_all]:
            self._watch_epoch_yahoo[sym] += 1
        return removed

    def remove_owner(self, owner: str) -> None:
        """Remove all subscriptions for `owner`, advance generation fence against stale resurrection, and prune unshared ticks."""
        with self._lock:
            prev = self._watched_by_owner.pop(owner, None)
            # Advance generation strictly past the removed/previous value so stale workers cannot resurrect subscriptions
            self._watch_gen_by_owner[owner] = self._watch_gen_by_owner.get(owner, 0) + 1
            if prev is not None:
                self._prune_unwatched_ticks_locked()
                self.watch_changed_event.set()

    def prune_stale_ticks(self, *, max_age_sec: float = _TICK_STALE_PRUNE_SEC, now_utc: datetime | None = None) -> int:
        """Evict unwatched symbols and stale ticks older than `max_age_sec`."""
        ref = (now_utc or cal.now()).astimezone(timezone.utc)
        with self._lock:
            removed = self._prune_unwatched_ticks_locked()
            for inst in [k for k, t in self._crypto_ticks.items() if (ref - t.received_at_utc).total_seconds() > max_age_sec]:
                self._crypto_ticks.pop(inst, None)
                self._last_crypto_emit_mono.pop(inst, None)
                removed += 1
            for sym in [k for k, t in self._yahoo_ticks.items() if (ref - t.received_at_utc).total_seconds() > max_age_sec]:
                self._yahoo_ticks.pop(sym, None)
                removed += 1
            return removed

    def get_yahoo_watch_snapshot(self) -> tuple[set[str], dict[str, str], dict[str, int]]:
        yf_all: set[str] = set()
        ymap_all: dict[str, str] = {}
        with self._lock:
            for entry in self._watched_by_owner.values():
                yf_all.update(entry.get('yahoo') or ())
                ymap_all.update(entry.get('yahoo_markets') or {})
            epochs = {s: self._watch_epoch_yahoo.get(s, 0) for s in yf_all}
        return yf_all, ymap_all, epochs

    def set_watched_symbols(
        self,
        owner: str,
        *,
        okx_insts: set[str],
        yahoo_syms: set[str],
        yahoo_markets: dict[str, str],
        generation: int | None = None,
    ) -> None:
        norm_okx = {s.strip().upper() for s in okx_insts if s and s.strip()}
        norm_yf = {s.strip().upper() for s in yahoo_syms if s and s.strip()}
        norm_ymap = {k.strip().upper(): v.strip().upper() for k, v in yahoo_markets.items() if k and v}
        with self._lock:
            if generation is not None and generation < self._watch_gen_by_owner.get(owner, 0):
                return
            if generation is not None:
                self._watch_gen_by_owner[owner] = generation
            prev = self._watched_by_owner.get(owner)
            if not norm_okx and not norm_yf:
                if prev is not None:
                    self._watched_by_owner.pop(owner, None)
                    self._prune_unwatched_ticks_locked()
                    self.watch_changed_event.set()
                return
            prev_okx = prev.get('okx') if prev else set()
            prev_yf = prev.get('yahoo') if prev else set()
            for inst in norm_okx - prev_okx:
                self._watch_epoch_okx.setdefault(inst, 0)
            for sym in norm_yf - prev_yf:
                self._watch_epoch_yahoo.setdefault(sym, 0)
            new_entry = {'okx': norm_okx, 'yahoo': norm_yf, 'yahoo_markets': norm_ymap}
            changed = (
                prev is None
                or prev_okx != norm_okx
                or prev_yf != norm_yf
            )
            self._watched_by_owner[owner] = new_entry
            if changed:
                self._prune_unwatched_ticks_locked()
                self.watch_changed_event.set()

    def get_all_watched(self) -> tuple[set[str], set[str], dict[str, str]]:
        okx_all: set[str] = set()
        yf_all: set[str] = set()
        ymap_all: dict[str, str] = {}
        with self._lock:
            for entry in self._watched_by_owner.values():
                okx_all.update(entry.get('okx') or ())
                yf_all.update(entry.get('yahoo') or ())
                ymap_all.update(entry.get('yahoo_markets') or {})
        return okx_all, yf_all, ymap_all

    def set_crypto_connection_state(self, *, connected: bool, mode: str) -> None:
        with self._lock:
            self._crypto_ws_connected = bool(connected)
            self._crypto_mode = mode

    def set_crypto_tick(
        self,
        inst_id: str,
        price: Decimal,
        quote_dt_bj: datetime,
        *,
        source: str,
        mode: str = 'websocket',
        received_at_utc: datetime | None = None,
        min_emit_interval_sec: float = 0.0,
    ) -> bool:
        if not price.is_finite() or price <= 0:
            return False
        inst = inst_id.strip().upper()
        q_bj = quote_dt_bj.astimezone(BJ_TZ)
        recv_u = (received_at_utc or cal.now()).astimezone(timezone.utc)
        now_m = time.monotonic()
        with self._lock:
            prev = self._crypto_ticks.get(inst)
            if prev is not None and q_bj < prev.quote_dt_bj:
                return False
            price_changed = (prev is None) or (prev.price != price)
            if min_emit_interval_sec > 0 and prev is not None and not price_changed:
                if (now_m - self._last_crypto_emit_mono.get(inst, 0.0)) < min_emit_interval_sec:
                    return False
            self._crypto_ticks[inst] = LiveSpotTick(
                price=price,
                quote_dt_bj=q_bj,
                received_at_utc=recv_u,
                source=source,
                mode=mode,
            )
            self._last_crypto_emit_mono[inst] = now_m
            if price_changed or prev is None or (q_bj > prev.quote_dt_bj):
                self._quote_seq += 1
                self.dirty_event.set()
            return True

    def set_yahoo_tick(
        self,
        sym: str,
        price: Decimal,
        quote_dt_bj: datetime,
        *,
        source: str = 'Yahoo Fast Quote',
        mode: str = 'polling',
        received_at_utc: datetime | None = None,
        only_if_watched: bool = False,
        expected_epoch: int | None = None,
    ) -> bool:
        if not price.is_finite() or price <= 0:
            return False
        s_key = sym.strip().upper()
        q_bj = quote_dt_bj.astimezone(BJ_TZ)
        recv_u = (received_at_utc or cal.now()).astimezone(timezone.utc)
        with self._lock:
            if only_if_watched:
                if not any(s_key in (e.get('yahoo') or ()) for e in self._watched_by_owner.values()):
                    return False
            if expected_epoch is not None and self._watch_epoch_yahoo.get(s_key, 0) != expected_epoch:
                return False
            prev = self._yahoo_ticks.get(s_key)
            if prev is not None and q_bj < prev.quote_dt_bj:
                return False
            price_changed = (prev is None) or (prev.price != price)
            self._yahoo_ticks[s_key] = LiveSpotTick(
                price=price,
                quote_dt_bj=q_bj,
                received_at_utc=recv_u,
                source=source,
                mode=mode,
            )
            if price_changed or prev is None or (q_bj > prev.quote_dt_bj):
                self._quote_seq += 1
                self.dirty_event.set()
            return True

    def get_crypto_tick(self, inst_id: str, *, max_age_sec: float | None = None, now_utc: datetime | None = None) -> LiveSpotTick | None:
        inst = inst_id.strip().upper()
        with self._lock:
            tick = self._crypto_ticks.get(inst)
        if tick is None:
            return None
        if max_age_sec is not None:
            ref = (now_utc or cal.now()).astimezone(timezone.utc)
            if (ref - tick.received_at_utc).total_seconds() > max_age_sec:
                return None
        return tick

    def get_yahoo_tick(self, sym: str, *, max_age_sec: float | None = None, now_utc: datetime | None = None) -> LiveSpotTick | None:
        s_key = sym.strip().upper()
        with self._lock:
            tick = self._yahoo_ticks.get(s_key)
        if tick is None:
            return None
        if max_age_sec is not None:
            ref = (now_utc or cal.now()).astimezone(timezone.utc)
            if (ref - tick.received_at_utc).total_seconds() > max_age_sec:
                return None
        return tick

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            okx_all: set[str] = set()
            yf_all: set[str] = set()
            for entry in self._watched_by_owner.values():
                okx_all.update(entry.get('okx') or ())
                yf_all.update(entry.get('yahoo') or ())
            return {
                'crypto_ws_connected': self._crypto_ws_connected,
                'crypto_mode': self._crypto_mode if okx_all else 'idle',
                'watched_okx_count': len(okx_all),
                'watched_yahoo_count': len(yf_all),
                'quote_seq': self._quote_seq,
            }


# Global singleton hub and in-memory owner recompute baselines
LIVE_QUOTE_HUB = LiveQuoteHub()

_MEM_LOCK = Lock()
_OWNER_BASELINES: dict[str, OwnerLiveBaseline] = {}
_OWNER_HOLDING_VER: dict[str, int] = {}
_OWNER_DOCS_VER: dict[str, int] = {}
_BASELINE_GEN = 0
_ENGINE_LOCK = Lock()
_ENGINE_THREADS: list[Thread] = []
_ENGINE_STOP: Event | None = None


def get_owner_invalidation_versions(owner: str) -> tuple[int, int]:
    """Return monotonic (holding_ver, docs_ver) for `owner`, independent of whether a baseline currently exists."""
    with _MEM_LOCK:
        return (_OWNER_HOLDING_VER.get(owner, 0), _OWNER_DOCS_VER.get(owner, 0))


def remove_owner_live_state(owner: str) -> None:
    """Release an owner's in-memory baseline and quote subscriptions (e.g. logout / empty portfolio)."""
    with _MEM_LOCK:
        _OWNER_BASELINES.pop(owner, None)
    LIVE_QUOTE_HUB.remove_owner(owner)


def clear_live_engine_state() -> None:
    """Reset in-memory quote hub and recompute baselines (for isolated tests)."""
    LIVE_QUOTE_HUB.clear()
    with _MEM_LOCK:
        _OWNER_BASELINES.clear()
        _OWNER_HOLDING_VER.clear()
        _OWNER_DOCS_VER.clear()


def get_cadence_metadata() -> dict[str, Any]:
    """Return real, dynamic runtime cadence metadata (single source of truth for API & UI)."""
    hub_st = LIVE_QUOTE_HUB.get_status()
    return {
        'sample_interval_sec': PERSIST_INTERVAL_SEC,
        'persist_interval_sec': PERSIST_INTERVAL_SEC,
        'recompute_interval_sec': RECOMPUTE_INTERVAL_SEC,
        'max_push_interval_sec': PUSH_INTERVAL_SEC,
        'stock_poll_interval_sec': STOCK_POLL_INTERVAL_SEC,
        'crypto_quote_mode': hub_st['crypto_mode'],
        'crypto_ws_connected': hub_st['crypto_ws_connected'],
    }


def _dec(val: Any) -> Decimal:
    d = vc.to_decimal(val)
    return d if d is not None else Decimal(0)


def _fmt(val: Decimal, places: int = 6) -> str:
    return vc.fmt_money(val, places) or '0'


def _deserialize_fund_adj(raw_adj: Any) -> dict[str, Any]:
    """Rehydrate serialized FUND_CN day adjustments back into Decimal fields."""
    if not isinstance(raw_adj, dict):
        return {
            'start_qty_undo': Decimal(0),
            'day_buy_qty': Decimal(0),
            'day_buy_amount': Decimal(0),
            'day_buy_fee': Decimal(0),
            'day_buys': [],
            'day_sells': [],
            'has_day_activity': False,
        }
    buys_out: list[dict[str, Any]] | None = None
    if 'day_buys' in raw_adj and isinstance(raw_adj.get('day_buys'), list):
        buys_out = []
        for b in raw_adj.get('day_buys') or []:
            if not isinstance(b, dict):
                continue
            buys_out.append({
                'id': b.get('id'),
                'action_type': b.get('action_type'),
                'qty': _dec(b.get('qty')),
                'price': _dec(b['price']) if b.get('price') is not None else None,
                'amount': _dec(b['amount']) if b.get('amount') is not None else None,
                'fee': _dec(b.get('fee')),
                'occurred_at': b.get('occurred_at'),
                'has_intraday_time': bool(b.get('has_intraday_time')),
            })
    sells_out: list[dict[str, Any]] = []
    for s in raw_adj.get('day_sells') or []:
        if not isinstance(s, dict):
            continue
        sells_out.append({
            'id': s.get('id'),
            'action_type': s.get('action_type'),
            'qty': _dec(s.get('qty')),
            'price': _dec(s['price']) if s.get('price') is not None else None,
            'amount': _dec(s['amount']) if s.get('amount') is not None else None,
            'fee': _dec(s.get('fee')),
            'settled_today': bool(s.get('settled_today')),
            'occurred_at': s.get('occurred_at'),
            'has_intraday_time': bool(s.get('has_intraday_time')),
        })
    res: dict[str, Any] = {
        'start_qty_undo': _dec(raw_adj.get('start_qty_undo')),
        'day_buy_qty': _dec(raw_adj.get('day_buy_qty')),
        'day_buy_amount': _dec(raw_adj.get('day_buy_amount')),
        'day_buy_fee': _dec(raw_adj.get('day_buy_fee')),
        'day_sells': sells_out,
        'has_day_activity': bool(raw_adj.get('has_day_activity')),
    }
    if buys_out is not None:
        res['day_buys'] = buys_out
    return res


def register_owner_baseline(
    owner: str,
    day_str: str,
    stored_doc: dict[str, Any],
    *,
    live_assets: list[dict[str, Any]],
    okx_insts: set[str],
    yahoo_syms: set[str],
    yahoo_markets: dict[str, str],
    assets_doc: dict[str, Any] | None = None,
    current_holding_assets: list[dict[str, Any]] | None = None,
    review_store: dict[str, Any] | None = None,
    sample_started_at_utc: datetime | None = None,
    reset_opening_baseline: bool = False,
    expected_holding_ver: int | None = None,
    expected_docs_ver: int | None = None,
    published_seq_out: dict[str, int] | None = None,
) -> bool:
    """Register/refresh the canonical DB baseline (main + per-asset) strictly after commit, rejecting stale commits.

    Returns True when installed & subscriptions updated; False when superseded by a newer baseline.
    """
    global _BASELINE_GEN
    base_q_iso = stored_doc.get('latest_quote_at')
    base_q_dt = vc.parse_iso_bj(base_q_iso) if base_q_iso else None
    doc_copy = copy.deepcopy(stored_doc)
    assets_copy = copy.deepcopy(live_assets)
    assets_doc_copy = copy.deepcopy(assets_doc) if assets_doc is not None else None
    holdings_copy = copy.deepcopy(current_holding_assets) if current_holding_assets is not None else []
    review_copy = copy.deepcopy(review_store) if review_store is not None else None
    new_cver = int(doc_copy.get('curve_version') or 1)
    new_seq = int(doc_copy.get('latest_seq') or 0)
    new_upd = str(doc_copy.get('updated_at') or '')
    now_u = cal.now().astimezone(timezone.utc)
    started_u = sample_started_at_utc.astimezone(timezone.utc) if sample_started_at_utc is not None else None

    if assets_doc_copy is not None:
        assets_doc_copy['date'] = day_str
        assets_doc_copy['latest_seq'] = new_seq
        assets_doc_copy['curve_version'] = new_cver
        assets_doc_copy['fx_open'] = copy.deepcopy(doc_copy.get('fx_open'))
        assets_doc_copy['fx_close'] = copy.deepcopy(doc_copy.get('fx_close'))

    accepted_gen: int | None = None
    with _MEM_LOCK:
        cur_bl = _OWNER_BASELINES.get(owner)
        # Atomic invalidation fence (works even on cold start when cur_bl is None!):
        # Never allow a slow sample that read pre-mutation holdings/docs to overwrite a newer committed mutation.
        if expected_holding_ver is not None and _OWNER_HOLDING_VER.get(owner, 0) != expected_holding_ver:
            if cur_bl is not None and day_str == cur_bl.day_str:
                cur_bl.holdings_dirty = True
            return False
        if expected_docs_ver is not None and _OWNER_DOCS_VER.get(owner, 0) != expected_docs_ver:
            if cur_bl is not None and day_str == cur_bl.day_str:
                cur_bl.docs_dirty = True
            return False
        effective_mem_seq = new_seq
        preserved_mem_doc: dict[str, Any] | None = None
        preserved_mem_assets_doc: dict[str, Any] | None = None
        preserved_sig = ''
        preserved_tail_cnt = 0
        preserved_epoch = 0
        if cur_bl is not None:
            if day_str < cur_bl.day_str:
                return False
            if day_str == cur_bl.day_str:
                cur_cver = int(cur_bl.stored_doc.get('curve_version') or 1)
                if new_cver < cur_cver:
                    return False
                if new_cver == cur_cver:
                    if new_seq < cur_bl.base_seq:
                        return False
                    if not reset_opening_baseline:
                        if (
                            started_u is not None
                            and cur_bl.sample_started_at_utc is not None
                            and started_u < cur_bl.sample_started_at_utc
                        ):
                            return False
                        if new_seq == cur_bl.base_seq and new_upd <= cur_bl.updated_at_str and cur_bl.last_mem_seq <= new_seq:
                            return False
                    if cur_bl.last_mem_seq > new_seq and not reset_opening_baseline:
                        # Memory advanced during DB sample -> commit window!
                        # Always prioritize newly committed DB metadata (fx_close, markers, holdings, etc.)
                        # while bumping seq monotonically above cur_bl.last_mem_seq so SSE/read APIs advance cleanly.
                        bumped_seq = max(new_seq, int(cur_bl.last_mem_seq) + 1)
                        doc_copy['latest_seq'] = bumped_seq
                        pts_c = doc_copy.get('points') or []
                        if pts_c:
                            pts_c[-1] = {**pts_c[-1], 'seq': bumped_seq}
                        if assets_doc_copy is not None:
                            assets_doc_copy['latest_seq'] = bumped_seq
                            preserved_mem_assets_doc = copy.deepcopy(assets_doc_copy)
                        preserved_mem_doc = copy.deepcopy(doc_copy)
                        effective_mem_seq = bumped_seq
                    else:
                        effective_mem_seq = max(new_seq, int(cur_bl.last_mem_seq or 0))
            if (
                current_holding_assets is None
                and day_str == cur_bl.day_str
                and not cur_bl.holdings_dirty
            ):
                holdings_copy = copy.deepcopy(cur_bl.current_holding_assets)
            if (
                review_store is None
                and day_str == cur_bl.day_str
                and not cur_bl.review_dirty
            ):
                review_copy = copy.deepcopy(cur_bl.review_store)
        _BASELINE_GEN += 1
        accepted_gen = _BASELINE_GEN
        _OWNER_BASELINES[owner] = OwnerLiveBaseline(
            owner=owner,
            day_str=day_str,
            stored_doc=doc_copy,
            live_assets=assets_copy,
            base_latest_quote_dt_bj=base_q_dt,
            registered_at_utc=now_u,
            generation=accepted_gen,
            base_seq=new_seq,
            sample_started_at_utc=started_u,
            updated_at_str=new_upd,
            mem_doc=preserved_mem_doc,
            last_applied_sig=preserved_sig,
            last_mem_seq=effective_mem_seq,
            mem_tail_count=preserved_tail_cnt,
            mem_epoch=preserved_epoch,
            stored_assets_doc=assets_doc_copy,
            mem_assets_doc=preserved_mem_assets_doc,
            current_holding_assets=holdings_copy,
            review_store=review_copy,
            asset_tail_counts={},
            holdings_dirty=False,
            docs_dirty=False,
            review_dirty=(review_copy is None),
        )
        if published_seq_out is not None:
            published_seq_out['seq'] = effective_mem_seq

    LIVE_QUOTE_HUB.set_watched_symbols(
        owner,
        okx_insts=okx_insts,
        yahoo_syms=yahoo_syms,
        yahoo_markets=yahoo_markets,
        generation=accepted_gen,
    )
    return True


def get_memory_live_bundle(owner: str, day_str: str) -> dict[str, Any] | None:
    """Atomically read matched main doc, per-asset doc, holdings, and review store from memory (ZERO DB reads)."""
    with _MEM_LOCK:
        bl = _OWNER_BASELINES.get(owner)
        if bl is None or bl.day_str != day_str or bl.docs_dirty or bl.holdings_dirty:
            return None
        doc = bl.mem_doc if bl.mem_doc is not None else bl.stored_doc
        assets_doc = bl.mem_assets_doc if bl.mem_doc is not None else bl.stored_assets_doc
        if assets_doc is None:
            return None
        return {
            'doc': copy.deepcopy(doc),
            'assets_doc': copy.deepcopy(assets_doc),
            'current_holding_assets': copy.deepcopy(bl.current_holding_assets),
            'review_store': copy.deepcopy(bl.review_store) if (bl.review_store is not None and not bl.review_dirty) else None,
            'review_dirty': bool(bl.review_dirty or bl.review_store is None),
            'generation': int(bl.generation),
            'seq': int(doc.get('latest_seq') or 0),
            'curve_version': int(doc.get('curve_version') or 1),
        }


def update_cached_owner_metadata(
    owner: str,
    day_str: str,
    *,
    review_store: dict[str, Any] | None = None,
    generation: int | None = None,
) -> None:
    """Backfill optional read metadata (e.g. feeder review store) without overwriting live docs."""
    rv_copy = copy.deepcopy(review_store) if review_store is not None else None
    with _MEM_LOCK:
        bl = _OWNER_BASELINES.get(owner)
        if bl is None or bl.day_str != day_str:
            return
        if generation is not None and int(bl.generation) != int(generation):
            return
        if rv_copy is not None:
            bl.review_store = rv_copy
            bl.review_dirty = False


def invalidate_owner_cache(
    owner: str | None = None,
    *,
    holdings: bool = False,
    docs: bool = False,
    review: bool = False,
) -> None:
    """Advance monotonic invalidation versions & mark cached baseline dirty so stale samples cannot publish
    and the next read safely falls back to DB (even if no baseline existed when the mutation committed)."""
    if not (holdings or docs or review):
        return
    with _MEM_LOCK:
        if owner is not None:
            if holdings:
                _OWNER_HOLDING_VER[owner] = _OWNER_HOLDING_VER.get(owner, 0) + 1
            if docs:
                _OWNER_DOCS_VER[owner] = _OWNER_DOCS_VER.get(owner, 0) + 1
            targets = [_OWNER_BASELINES[owner]] if owner in _OWNER_BASELINES else []
        else:
            known_owners = set(_OWNER_BASELINES.keys()) | set(_OWNER_HOLDING_VER.keys()) | set(_OWNER_DOCS_VER.keys())
            for o in known_owners:
                if holdings:
                    _OWNER_HOLDING_VER[o] = _OWNER_HOLDING_VER.get(o, 0) + 1
                if docs:
                    _OWNER_DOCS_VER[o] = _OWNER_DOCS_VER.get(o, 0) + 1
            targets = list(_OWNER_BASELINES.values())
        for bl in targets:
            if holdings:
                bl.holdings_dirty = True
            if docs:
                bl.docs_dirty = True
            if review:
                bl.review_dirty = True


def get_memory_live_doc(owner: str, day_str: str) -> dict[str, Any] | None:
    """Return latest in-memory recomputed doc for `(owner, day_str)` if available."""
    with _MEM_LOCK:
        bl = _OWNER_BASELINES.get(owner)
        if bl is None or bl.day_str != day_str or bl.mem_doc is None:
            return None
        return copy.deepcopy(bl.mem_doc)


def get_memory_seq(owner: str, day_str: str, curve_version: int) -> int:
    """Return highest `seq` emitted in memory for `(owner, day_str, curve_version)` so DB persistence stays monotonic."""
    with _MEM_LOCK:
        bl = _OWNER_BASELINES.get(owner)
        if bl is None or bl.day_str != day_str:
            return 0
        if int(bl.stored_doc.get('curve_version') or 1) != int(curve_version):
            return 0
        return int(bl.last_mem_seq or 0)


def recompute_owner_live_doc_in_memory(
    owner: str,
    *,
    now_utc: datetime | None = None,
    force: bool = False,
) -> dict[str, Any] | None:
    """Stage 2: Fast in-memory portfolio PnL & total-assets recomputation (ZERO DB writes, ZERO network).

    Applies fresh ticks from `LIVE_QUOTE_HUB` onto the owner's latest canonical DB baseline:
    - Crypto ticks update `crypto_pnl`, `closing_total`, `closing_total_no_fund_est`, `tier_values['market_quote']`.
    - Stock/ETF ticks update `equity_pnl`, `closing_total`, `closing_total_no_fund_est`, `tier_values['market_quote']`.
    - Target ETF ticks automatically update CN feeder fund `cn_fund_pnl`, `closing_total` (NOT `no_fund_est`),
      `tier_values['feeder_estimate']`, and the corresponding `fund_details` entry.
    - Pure bond funds (`carry_nav`), settled `official_nav` funds, cash, and in-transit remain untouched.
    """
    cur_utc = (now_utc or cal.now()).astimezone(timezone.utc)
    now_bj = cur_utc.astimezone(BJ_TZ)
    today_str = now_bj.date().isoformat()

    rollover_evicted = False
    with _MEM_LOCK:
        bl = _OWNER_BASELINES.get(owner)
        if bl is None:
            return None
        if bl.day_str != today_str:
            # Only discard old-day overlay on forward midnight rollover; stale old-clock callers NEVER evict newer day!
            if today_str > bl.day_str:
                _OWNER_BASELINES.pop(owner, None)
                rollover_evicted = True
            else:
                return None
    if rollover_evicted:
        LIVE_QUOTE_HUB.remove_owner(owner)
        return None
    with _MEM_LOCK:
        bl = _OWNER_BASELINES.get(owner)
        if bl is None or bl.day_str != today_str:
            return None
        if bl.docs_dirty or bl.holdings_dirty:
            return None
        if not bl.live_assets:
            return None
        snap_bl = bl
        snap_gen = int(bl.generation)
        snap_epoch = int(bl.mem_epoch)
        snap_base_seq = int(bl.base_seq)
        base_doc = bl.stored_doc
        snap_base_len = len(base_doc.get('points') or [])
        live_assets = bl.live_assets
        prev_sig = bl.last_applied_sig
        has_prev_mem = bl.mem_doc is not None
        prev_pts_snapshot = list((bl.mem_doc or base_doc).get('points') or [])
        prev_mem_seq = int(bl.last_mem_seq)
        prev_tail_cnt = int(bl.mem_tail_count)
        base_latest_q = bl.base_latest_quote_dt_bj
        snap_assets_doc = bl.stored_assets_doc
        prev_assets_doc_snap = bl.mem_assets_doc or bl.stored_assets_doc
        prev_asset_tails = dict(bl.asset_tail_counts)
        snap_asset_base_lens: dict[str, int] = (
            {k: len((v.get('points') or [])) for k, v in (snap_assets_doc.get('assets') or {}).items()}
            if isinstance(snap_assets_doc, dict)
            else {}
        )
        prev_asset_pts_map: dict[str, list[dict[str, Any]]] = (
            {k: list(v.get('points') or []) for k, v in (prev_assets_doc_snap.get('assets') or {}).items()}
            if isinstance(prev_assets_doc_snap, dict)
            else {}
        )
        prev_asset_mem_flows_map: dict[str, list[dict[str, Any]]] = (
            {
                k: [dict(fl) for fl in (v.get('capital_flows') or []) if isinstance(fl, dict) and fl.get('is_mem_flow')]
                for k, v in (prev_assets_doc_snap.get('assets') or {}).items()
            }
            if isinstance(prev_assets_doc_snap, dict)
            else {}
        )

    # Compute exact Decimal deltas per currency from fresh LiveQuoteHub ticks
    target_day = now_bj.date()
    base_per_cur = base_doc.get('per_currency') or {}
    cur_deltas: dict[str, dict[str, Decimal]] = {}
    fund_updates_by_key: dict[str, dict[str, Any]] = {}
    fund_updates_by_code: dict[str, dict[str, Any]] = {}
    asset_tick_updates: dict[str, dict[str, Any]] = {}
    rec_updates_by_cur: dict[str, dict[str, Decimal]] = {}
    cleared_proxy_warnings: set[str] = set()
    added_proxy_warnings: list[str] = []
    any_feeder_applied = False
    sig_parts: list[str] = []
    any_applied = False
    newest_quote_dt = base_latest_q

    def _cur_bucket(cur: str) -> dict[str, Decimal]:
        if cur not in cur_deltas:
            cur_deltas[cur] = {
                'crypto_pnl': Decimal(0),
                'equity_pnl': Decimal(0),
                'cn_fund_pnl': Decimal(0),
                'closing_total': Decimal(0),
                'closing_total_no_fund_est': Decimal(0),
                'market_quote': Decimal(0),
                'carry_nav': Decimal(0),
                'feeder_estimate': Decimal(0),
                'in_transit': Decimal(0),
            }
        return cur_deltas[cur]

    for item in live_assets:
        kind = item.get('kind')
        cur = str(item.get('currency') or '').upper()
        if not cur:
            continue
        base_q_iso = item.get('base_quote_at')
        base_q_dt = vc.parse_iso_bj(base_q_iso) if base_q_iso else None

        if kind == 'crypto':
            inst = str(item.get('okx_inst') or '').upper()
            tick = LIVE_QUOTE_HUB.get_crypto_tick(inst)
            if tick is None:
                continue
            if tick.quote_dt_bj.date().isoformat() != today_str:
                continue
            if base_q_dt is not None and tick.quote_dt_bj < base_q_dt:
                continue
            base_px = _dec(item.get('base_price'))
            end_qty = _dec(item.get('end_qty'))
            if base_px <= 0 or end_qty <= 0:
                continue
            delta_val = (tick.price - base_px) * end_qty
            if delta_val != 0 or (base_q_dt is None or tick.quote_dt_bj > base_q_dt):
                b = _cur_bucket(cur)
                b['crypto_pnl'] += delta_val
                b['closing_total'] += delta_val
                b['closing_total_no_fund_est'] += delta_val
                b['market_quote'] += delta_val
                sig_parts.append(f'c:{inst}:{tick.price}:{int(tick.quote_dt_bj.timestamp())}')
                any_applied = True
                akey = str(item.get('asset_key') or '')
                if akey:
                    asset_tick_updates[akey] = {
                        'kind': 'crypto',
                        'delta_val': delta_val,
                        'end_price': cal.decimal_text(tick.price),
                        'latest_quote_at': tick.quote_dt_bj.isoformat(),
                        'valuation_label': '市场实时报价',
                        'has_intraday_series': True,
                    }
                if newest_quote_dt is None or tick.quote_dt_bj > newest_quote_dt:
                    newest_quote_dt = tick.quote_dt_bj

        elif kind == 'equity':
            ysym = str(item.get('yahoo_sym') or '').upper()
            tick = LIVE_QUOTE_HUB.get_yahoo_tick(ysym)
            if tick is None:
                continue
            if tick.quote_dt_bj.date().isoformat() != today_str:
                continue
            if base_q_dt is not None and tick.quote_dt_bj < base_q_dt:
                continue
            base_px = _dec(item.get('base_price'))
            end_qty = _dec(item.get('end_qty'))
            if base_px <= 0 or end_qty <= 0:
                continue
            delta_val = (tick.price - base_px) * end_qty
            if delta_val != 0 or (base_q_dt is None or tick.quote_dt_bj > base_q_dt):
                b = _cur_bucket(cur)
                b['equity_pnl'] += delta_val
                b['closing_total'] += delta_val
                b['closing_total_no_fund_est'] += delta_val
                b['market_quote'] += delta_val
                sig_parts.append(f'e:{ysym}:{tick.price}:{int(tick.quote_dt_bj.timestamp())}')
                any_applied = True
                akey = str(item.get('asset_key') or '')
                if akey:
                    asset_tick_updates[akey] = {
                        'kind': 'equity',
                        'delta_val': delta_val,
                        'end_price': cal.decimal_text(tick.price),
                        'latest_quote_at': tick.quote_dt_bj.isoformat(),
                        'valuation_label': '市场实时报价',
                        'has_intraday_series': True,
                    }
                if newest_quote_dt is None or tick.quote_dt_bj > newest_quote_dt:
                    newest_quote_dt = tick.quote_dt_bj

        elif kind == 'feeder_fund':
            psym = str(item.get('proxy_sym') or '').upper()
            tick = LIVE_QUOTE_HUB.get_yahoo_tick(psym)
            if tick is None:
                continue
            if tick.quote_dt_bj.date().isoformat() != today_str:
                continue
            if base_q_dt is not None and tick.quote_dt_bj < base_q_dt:
                continue
            p_ref = _dec(item.get('p_ref'))
            base_nav = _dec(item.get('base_nav'))
            ratio = _dec(item.get('ratio'))
            ex_div = _dec(item.get('ex_div'))
            start_qty = _dec(item.get('start_qty'))
            base_pnl = _dec(item.get('base_pnl'))
            base_close_v = _dec(item.get('base_close_val'))
            adj = _deserialize_fund_adj(item.get('fund_adj'))
            if p_ref <= 0 or base_nav <= 0 or ratio <= 0 or (start_qty <= 0 and not adj['has_day_activity']):
                continue
            with localcontext() as ctx:
                ctx.prec = 36
                proxy_ret = (tick.price + ex_div) / p_ref - Decimal('1')
                if ex_div == 0 and abs(proxy_ret) > _ANOMALOUS_ETF_RETURN_THRESHOLD:
                    # Preserve anomalous jump safety guard!
                    continue
                est_nav_exact = base_nav * (Decimal('1') + proxy_ret * ratio)
                est_nav = est_nav_exact.quantize(Decimal('0.0001'))
                ret_pct = (proxy_ret * Decimal('100')).quantize(Decimal('0.01'))

            from .holding_timeline import evaluate_fund_cn_day_position as _eval_fund_pos
            _, new_close_v, new_pnl, _, new_sell_proc_map = _eval_fund_pos(
                start_qty=start_qty, ref_nav=base_nav, cur_nav=est_nav_exact, adj=adj
            )
            delta_pnl = new_pnl - base_pnl
            delta_mv = new_close_v - base_close_v

            base_sell_proceeds = item.get('base_sell_proceeds') or {}
            base_it_items = (base_per_cur.get(cur) or {}).get('in_transit_items') or []
            base_rec_amounts: dict[str, Decimal] = {}
            for it_obj in base_it_items:
                if isinstance(it_obj, dict) and it_obj.get('kind') == 'receivable' and it_obj.get('id'):
                    base_rec_amounts[str(it_obj['id'])] = _dec(it_obj.get('amount'))
            delta_rec = Decimal(0)
            for sid, new_net in new_sell_proc_map.items():
                if sid in base_rec_amounts:
                    base_net = _dec(base_sell_proceeds[sid]) if sid in base_sell_proceeds else base_rec_amounts[sid]
                    delta_rec += new_net - base_net
                    rec_updates_by_cur.setdefault(cur, {})[sid] = new_net

            base_tier = str(item.get('base_tier') or 'feeder_estimate')
            should_apply = (
                (base_tier == 'carry_nav')
                or (delta_mv != 0)
                or (delta_pnl != 0)
                or (delta_rec != 0)
                or (base_q_dt is None or tick.quote_dt_bj > base_q_dt)
            )
            if should_apply:
                b = _cur_bucket(cur)
                b['cn_fund_pnl'] += delta_pnl
                b['closing_total'] += delta_mv + delta_rec
                b['in_transit'] += delta_rec
                # Baseline "基金维持昨值" holds cur_nav == base_nav (keeps buy fee & fixed sell PnL in base_doc)
                if base_tier == 'carry_nav':
                    b['carry_nav'] -= base_close_v
                    b['feeder_estimate'] += new_close_v
                else:
                    b['feeder_estimate'] += delta_mv

                qstate_fd = market_sessions.classify_cn_fund_quote_state(
                    target_day=target_day,
                    is_today=True,
                    now_bj=now_bj,
                    valuation_tier='feeder_estimate',
                    proxy_symbol=psym,
                    quote_dt_bj=tick.quote_dt_bj,
                )
                ratio_pct = int((ratio * Decimal('100')).quantize(Decimal('1')))
                sign_str = '+' if ret_pct > 0 else ''
                ex_div_str = f'（含除息 +{cal.decimal_text(ex_div)}）' if ex_div and ex_div > 0 else ''
                if qstate_fd['delay_frozen']:
                    lag_min = max(1, int((qstate_fd.get('quote_lag_sec') or market_sessions.STALE_QUOTE_THRESHOLD_SEC) // 60))
                    val_label = '延迟冻结 · 沿用估算'
                    basis_text = f'参考 {psym} {sign_str}{ret_pct}%{ex_div_str} × 模型假设{ratio_pct}%（交易中报价延迟，已冻结最近可信值）'
                    fd_warning: str | None = f'交易中 {psym} 报价延迟约 {lag_min} 分钟，已冻结沿用最近可信值'
                    if fd_warning not in added_proxy_warnings:
                        added_proxy_warnings.append(fd_warning)
                else:
                    is_closed_now = now_bj.hour >= 15
                    is_lunch_now = market_sessions.is_cn_lunch_break(now_bj)
                    val_label = '收盘估算' if is_closed_now else ('午休沿用估算' if is_lunch_now else '联接盘中估算')
                    basis_text = f'参考 {psym} {sign_str}{ret_pct}%{ex_div_str} × 模型假设{ratio_pct}%（目标 ETF 仅作报价来源）'
                    fd_warning = None
                    cleared_proxy_warnings.add(psym)

                upd = {
                    'valuation_tier': 'feeder_estimate',
                    'valuation_label': val_label,
                    'current_nav': cal.decimal_text(est_nav),
                    'market_value': vc.fmt_money(new_close_v, 4),
                    'pnl': _fmt(new_pnl, 6),
                    'proxy_return_pct': cal.decimal_text(ret_pct),
                    'proxy_last_time': tick.quote_dt_bj.isoformat(),
                    'basis_text': basis_text,
                    'warning': fd_warning,
                    **qstate_fd,
                }
                akey = str(item.get('asset_key') or '')
                fcode = str(item.get('fund_code') or '')
                if akey:
                    fund_updates_by_key[akey] = upd
                    asset_tick_updates[akey] = {
                        'kind': 'feeder_fund',
                        'close_val': new_close_v,
                        'pnl': new_pnl,
                        'delta_rec': delta_rec,
                        'end_price': cal.decimal_text(est_nav),
                        'latest_quote_at': tick.quote_dt_bj.isoformat(),
                        'valuation_tier': 'feeder_estimate',
                        'valuation_label': val_label,
                        'is_feeder_est': True,
                        'warning': fd_warning,
                        'has_intraday_series': True,
                    }
                if fcode:
                    fund_updates_by_code[fcode] = upd
                any_feeder_applied = True
                sig_parts.append(f'f:{akey or fcode}:{tick.price}:{int(tick.quote_dt_bj.timestamp())}')
                any_applied = True
                if newest_quote_dt is None or tick.quote_dt_bj > newest_quote_dt:
                    newest_quote_dt = tick.quote_dt_bj

    if not any_applied and not force:
        return None

    new_sig = '|'.join(sorted(sig_parts))
    if not force and new_sig == prev_sig and has_prev_mem:
        return None

    # Build clean updated in-memory doc from canonical baseline
    out_doc = copy.deepcopy(base_doc)
    out_per_cur = out_doc.get('per_currency') or {}
    for cur, delta in cur_deltas.items():
        cdata = out_per_cur.get(cur)
        if not isinstance(cdata, dict):
            continue
        cdata['closing_total'] = _fmt(_dec(cdata.get('closing_total')) + delta['closing_total'], 6)
        cdata['closing_total_no_fund_est'] = _fmt(
            _dec(cdata.get('closing_total_no_fund_est')) + delta['closing_total_no_fund_est'], 6
        )
        cdata['cn_fund_pnl'] = _fmt(_dec(cdata.get('cn_fund_pnl')) + delta['cn_fund_pnl'], 6)
        cdata['equity_pnl'] = _fmt(_dec(cdata.get('equity_pnl')) + delta['equity_pnl'], 6)
        cdata['crypto_pnl'] = _fmt(_dec(cdata.get('crypto_pnl')) + delta['crypto_pnl'], 6)
        if delta['in_transit'] != 0:
            cdata['in_transit_receivable'] = _fmt(
                max(Decimal(0), _dec(cdata.get('in_transit_receivable')) + delta['in_transit']), 6
            )
            cdata['in_transit_close'] = _fmt(
                max(Decimal(0), _dec(cdata.get('in_transit_close')) + delta['in_transit']), 6
            )
        rec_upd_map = rec_updates_by_cur.get(cur)
        if rec_upd_map:
            for it_item in cdata.get('in_transit_items') or []:
                if isinstance(it_item, dict) and it_item.get('kind') == 'receivable':
                    sid = str(it_item.get('id') or '')
                    if sid in rec_upd_map:
                        it_item['amount'] = _fmt(rec_upd_map[sid], 6)
        tvs = cdata.get('tier_values')
        if isinstance(tvs, dict):
            if delta['market_quote'] != 0:
                tvs['market_quote'] = _fmt(max(Decimal(0), _dec(tvs.get('market_quote')) + delta['market_quote']), 6)
            if delta['carry_nav'] != 0:
                tvs['carry_nav'] = _fmt(max(Decimal(0), _dec(tvs.get('carry_nav')) + delta['carry_nav']), 6)
            if delta['feeder_estimate'] != 0:
                tvs['feeder_estimate'] = _fmt(max(Decimal(0), _dec(tvs.get('feeder_estimate')) + delta['feeder_estimate']), 6)
            if delta['in_transit'] != 0:
                tvs['in_transit'] = _fmt(max(Decimal(0), _dec(tvs.get('in_transit')) + delta['in_transit']), 6)

    if fund_updates_by_key or fund_updates_by_code:
        for fd in out_doc.get('fund_details') or []:
            upd = (
                fund_updates_by_key.get(str(fd.get('asset_key') or ''))
                or fund_updates_by_code.get(str(fd.get('fund_code') or ''))
            )
            if upd:
                fd.update(upd)

    if any_feeder_applied:
        mkts = set(out_doc.get('active_markets') or [])
        mkts.add('CN')
        out_doc['active_markets'] = sorted(mkts)
        if cleared_proxy_warnings or added_proxy_warnings:
            warns = [
                w for w in (out_doc.get('stale_warnings') or [])
                if not any(psym in w for psym in cleared_proxy_warnings)
            ]
            for aw in added_proxy_warnings:
                if aw not in warns:
                    warns.append(aw)
            out_doc['stale_warnings'] = warns

    # Carry forward accumulated in-memory tail points since last 30s DB persistence
    pts = [dict(p) for p in prev_pts_snapshot]
    cur_ts = int(now_bj.timestamp())
    last_ts = int(pts[-1]['ts']) if pts else cur_ts
    next_seq = max(int(prev_mem_seq), int(pts[-1]['seq']) if pts else 0) + 1

    # Construct the new live point snapshot in the exact canonical format
    fx_close_doc = out_doc.get('fx_close') or out_doc.get('fx_open') or {}
    fx_rates = fx_close_doc.get('rates') or {}
    fx_date = fx_close_doc.get('fx_as_of_date') or today_str
    by_cur_pt: dict[str, dict[str, str]] = {}
    for c, cdata in out_per_cur.items():
        by_cur_pt[c] = {
            'opening_total': str(cdata.get('opening_total') or '0'),
            'total_assets': str(cdata.get('closing_total') or '0'),
            'total_assets_no_fund_est': str(cdata.get('closing_total_no_fund_est') or '0'),
            'net_flow': str(cdata.get('net_flow') or '0'),
            'cn_fund_pnl': str(cdata.get('cn_fund_pnl') or '0'),
            'equity_pnl': str(cdata.get('equity_pnl') or '0'),
            'crypto_pnl': str(cdata.get('crypto_pnl') or '0'),
        }

    # Same-second refresh merges at original timestamp preserving marker/gap metadata;
    # Cross-second refresh advances to cur_ts and protects persisted prefix/markers/gaps from overwrite.
    last_pt = pts[-1] if pts else None
    same_second = bool(pts and cur_ts <= last_ts)
    last_is_protected = bool(
        last_pt is not None and (
            len(pts) <= snap_base_len
            or int(last_pt.get('seq') or 0) <= snap_base_seq
            or last_pt.get('marker') is not None
            or last_pt.get('gap_before')
        )
    )
    can_coalesce_cross = bool(
        pts
        and not same_second
        and not last_is_protected
        and (cur_ts - last_ts < RECOMPUTE_INTERVAL_SEC)
    )
    pt_ts = last_ts if same_second else cur_ts

    new_pt = {
        'seq': next_seq,
        'ts': pt_ts,
        't': datetime.fromtimestamp(pt_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M:%S'),
        'backfilled': False,
        'gap_before': False,
        'marker': None,
        'by_currency': by_cur_pt,
        'fx': {'rates': fx_rates, 'as_of_date': fx_date},
    }

    tail_cnt = prev_tail_cnt
    if same_second:
        assert last_pt is not None
        new_pt['backfilled'] = bool(last_pt.get('backfilled'))
        new_pt['gap_before'] = bool(last_pt.get('gap_before'))
        for gk in ('gap_from_ts', 'gap_duration_sec', 'gap_active_sec', 'marker'):
            if last_pt.get(gk) is not None:
                new_pt[gk] = last_pt[gk]
        pts[-1] = new_pt
    elif can_coalesce_cross:
        pts[-1] = new_pt
    else:
        pts.append(new_pt)
        tail_cnt += 1
        # Keep in-memory tail bounded between 30s DB flushes:
        # strictly evict the OLDEST ordinary in-memory point while NEVER touching persisted baseline, markers, or gap boundaries!
        while tail_cnt > _MAX_MEMORY_TAIL_POINTS:
            drop_idx = None
            for idx_p in range(snap_base_len, len(pts) - 1):
                p_item = pts[idx_p]
                if (
                    int(p_item.get('seq') or 0) > snap_base_seq
                    and p_item.get('marker') is None
                    and not p_item.get('gap_before')
                ):
                    drop_idx = idx_p
                    break
            if drop_idx is None:
                break
            pts.pop(drop_idx)
            tail_cnt -= 1

    out_doc['points'] = pts
    out_doc['latest_seq'] = next_seq
    if newest_quote_dt is not None:
        out_doc['latest_quote_at'] = newest_quote_dt.isoformat()
    out_doc['updated_at'] = cur_utc.isoformat()

    # Build matching atomic per-asset snapshot doc at the exact same seq, ts, and FX!
    out_assets_doc: dict[str, Any] | None = None
    new_asset_tails: dict[str, int] = dict(prev_asset_tails)
    if isinstance(snap_assets_doc, dict):
        out_assets_doc = copy.deepcopy(snap_assets_doc)
        out_assets_doc['date'] = out_doc['date']
        out_assets_doc['latest_seq'] = next_seq
        out_assets_doc['curve_version'] = int(out_doc.get('curve_version') or 1)
        out_assets_doc['fx_open'] = copy.deepcopy(out_doc.get('fx_open'))
        out_assets_doc['fx_close'] = copy.deepcopy(out_doc.get('fx_close'))
        out_assets_doc['updated_at'] = out_doc['updated_at']
        out_assets_map = out_assets_doc.get('assets') or {}
        pt_t_hhmm = datetime.fromtimestamp(pt_ts, timezone.utc).astimezone(BJ_TZ).strftime('%H:%M')
        for akey, rec in out_assets_map.items():
            # Preserve previously accumulated in-memory tail points & base capital flows for every asset
            a_pts = [dict(p) for p in prev_asset_pts_map.get(akey, rec.get('points') or [])]
            base_flows = [dict(fl) for fl in (rec.get('capital_flows') or []) if isinstance(fl, dict) and not fl.get('is_mem_flow')]
            prev_mem_flows = prev_asset_mem_flows_map.get(akey) or []
            a_upd = asset_tick_updates.get(akey)
            need_rollback = (a_upd is None and not rec.get('is_unvalued') and bool(prev_mem_flows))
            if (a_upd is not None and not rec.get('is_unvalued')) or need_rollback:
                target_flow_adj = Decimal(0)
                if need_rollback:
                    # Anomalous quote rollback: revert asset point & cumulative flow diff back to canonical baseline
                    a_pt_obj: dict[str, Any] = {
                        'ts': pt_ts,
                        't': pt_t_hhmm,
                        'val': rec['close_val'],
                        'pnl': rec['pnl'],
                        'pnl_no_est': rec.get('pnl_no_fund_est') or rec['pnl'],
                        'backfilled': False,
                        'is_trade': False,
                        'settled': False,
                        'intraday_quote': bool(rec.get('has_intraday_series')),
                    }
                elif a_upd['kind'] in {'crypto', 'equity'}:
                    base_close_v = _dec(rec.get('close_val'))
                    base_pnl_v = _dec(rec.get('pnl'))
                    new_close_v = base_close_v + a_upd['delta_val']
                    new_pnl_v = base_pnl_v + a_upd['delta_val']
                    new_close_no_est = new_close_v
                    new_pnl_no_est = new_pnl_v
                    rec['close_val'] = _fmt(new_close_v, 6)
                    rec['close_val_no_fund_est'] = _fmt(new_close_no_est, 6)
                    rec['pnl'] = _fmt(new_pnl_v, 6)
                    rec['pnl_no_fund_est'] = _fmt(new_pnl_no_est, 6)
                    rec['end_price'] = a_upd['end_price']
                    rec['latest_quote_at'] = a_upd['latest_quote_at']
                    rec['has_intraday_series'] = True
                    if '休市' in str(rec.get('valuation_label') or '') or '盘前' in str(rec.get('valuation_label') or ''):
                        rec['valuation_label'] = a_upd['valuation_label']
                    a_pt_obj = {
                        'ts': pt_ts,
                        't': pt_t_hhmm,
                        'val': rec['close_val'],
                        'pnl': rec['pnl'],
                        'backfilled': False,
                        'is_trade': False,
                        'settled': False,
                        'intraday_quote': True,
                    }
                else:
                    new_close_v = a_upd['close_val']
                    new_pnl_v = a_upd['pnl']
                    # Unpriced redemption proceeds delta shifts cumulative capital outflow by -delta_rec
                    target_flow_adj = -_dec(a_upd.get('delta_rec'))
                    # Baseline "基金维持昨值" stays untouched by proxy ETF tick (preserves fees & confirmed sell PnL)
                    new_pnl_no_est = _dec(rec.get('pnl_no_fund_est'))
                    rec['close_val'] = _fmt(new_close_v, 6)
                    rec['pnl'] = _fmt(new_pnl_v, 6)
                    rec['end_price'] = a_upd['end_price']
                    rec['latest_quote_at'] = a_upd['latest_quote_at']
                    rec['valuation_tier'] = a_upd['valuation_tier']
                    rec['valuation_label'] = a_upd['valuation_label']
                    rec['is_feeder_est'] = True
                    rec['warning'] = a_upd['warning']
                    rec['has_intraday_series'] = True
                    a_pt_obj = {
                        'ts': pt_ts,
                        't': pt_t_hhmm,
                        'val': rec['close_val'],
                        'pnl': rec['pnl'],
                        'pnl_no_est': _fmt(new_pnl_no_est, 6),
                        'backfilled': False,
                        'is_trade': False,
                        'settled': False,
                        'intraday_quote': True,
                    }

                base_a_len = snap_asset_base_lens.get(akey, 0)
                a_last_pt = a_pts[-1] if a_pts else None
                a_last_ts = int(a_last_pt['ts']) if a_last_pt is not None else pt_ts
                a_same_sec = bool(a_pts and pt_ts <= a_last_ts)
                a_last_prot = bool(
                    a_last_pt is not None and (
                        len(a_pts) <= base_a_len
                        or bool(a_last_pt.get('is_trade'))
                        or bool(a_last_pt.get('settled'))
                    )
                )
                a_can_coalesce = bool(
                    a_pts
                    and not a_same_sec
                    and not a_last_prot
                    and (pt_ts - a_last_ts < RECOMPUTE_INTERVAL_SEC)
                )
                a_tail_cnt = int(new_asset_tails.get(akey, 0))
                if a_same_sec and a_last_pt is not None:
                    flow_ts = a_last_ts
                    flow_t = str(a_last_pt.get('t') or pt_t_hhmm)
                    a_pt_obj['ts'] = a_last_ts
                    a_pt_obj['t'] = flow_t
                    a_pt_obj['backfilled'] = bool(a_last_pt.get('backfilled'))
                    a_pt_obj['is_trade'] = bool(a_last_pt.get('is_trade'))
                    a_pt_obj['settled'] = bool(a_last_pt.get('settled'))
                    kept_mem_flows = [fl for fl in prev_mem_flows if int(fl['ts']) < a_last_ts]
                    a_pts[-1] = a_pt_obj
                elif a_can_coalesce:
                    flow_ts = pt_ts
                    flow_t = pt_t_hhmm
                    kept_mem_flows = [fl for fl in prev_mem_flows if int(fl['ts']) < a_last_ts]
                    a_pts[-1] = a_pt_obj
                else:
                    flow_ts = pt_ts
                    flow_t = pt_t_hhmm
                    kept_mem_flows = [fl for fl in prev_mem_flows if int(fl['ts']) < pt_ts]
                    a_pts.append(a_pt_obj)
                    a_tail_cnt += 1
                    while a_tail_cnt > _MAX_MEMORY_TAIL_POINTS:
                        drop_a_idx = None
                        for idx_a in range(base_a_len, len(a_pts) - 1):
                            pa = a_pts[idx_a]
                            if not pa.get('is_trade') and not pa.get('settled'):
                                drop_a_idx = idx_a
                                break
                        if drop_a_idx is None:
                            break
                        dropped_ts = int(a_pts[drop_a_idx]['ts'])
                        a_pts.pop(drop_a_idx)
                        a_tail_cnt -= 1
                        # Fold any evicted memory flow into the next surviving point so cumulative flow stays exact!
                        if drop_a_idx < len(a_pts):
                            nxt_ts = int(a_pts[drop_a_idx]['ts'])
                            nxt_t = str(a_pts[drop_a_idx].get('t') or flow_t)
                            carry_amt = Decimal(0)
                            rem_flows: list[dict[str, Any]] = []
                            for fl in kept_mem_flows:
                                if int(fl['ts']) == dropped_ts:
                                    carry_amt += _dec(fl.get('amount'))
                                else:
                                    rem_flows.append(fl)
                            if carry_amt != 0:
                                hit_nxt = next((f for f in rem_flows if int(f['ts']) == nxt_ts), None)
                                if hit_nxt is not None:
                                    hit_nxt['amount'] = _fmt(_dec(hit_nxt.get('amount')) + carry_amt, 6)
                                else:
                                    rem_flows.append({'ts': nxt_ts, 't': nxt_t, 'amount': _fmt(carry_amt, 6), 'is_mem_flow': True})
                                rem_flows.sort(key=lambda f: int(f['ts']))
                            kept_mem_flows = rem_flows

                # Keep cumulative memory flow strictly equal to target_flow_adj (0 fake FX in CNY!)
                prior_mem_sum = sum((_dec(fl.get('amount')) for fl in kept_mem_flows), Decimal(0))
                diff_flow_amt = target_flow_adj - prior_mem_sum
                if diff_flow_amt != 0:
                    kept_mem_flows.append({
                        'ts': flow_ts,
                        't': flow_t,
                        'amount': _fmt(diff_flow_amt, 6),
                        'is_mem_flow': True,
                    })
                rec['capital_flows'] = base_flows + kept_mem_flows
                new_asset_tails[akey] = a_tail_cnt
            else:
                rec['capital_flows'] = base_flows + prev_mem_flows
            rec['points'] = a_pts

    with _MEM_LOCK:
        cur_bl = _OWNER_BASELINES.get(owner)
        if (
            cur_bl is None
            or cur_bl is not snap_bl
            or cur_bl.day_str != today_str
            or int(cur_bl.generation) != snap_gen
            or int(cur_bl.mem_epoch) != snap_epoch
            or cur_bl.docs_dirty
            or cur_bl.holdings_dirty
            or next_seq <= int(cur_bl.last_mem_seq or 0)
        ):
            return None
        cur_bl.mem_doc = out_doc
        if out_assets_doc is not None:
            cur_bl.mem_assets_doc = out_assets_doc
            cur_bl.asset_tail_counts = new_asset_tails
        cur_bl.last_applied_sig = new_sig
        cur_bl.last_mem_seq = next_seq
        cur_bl.mem_tail_count = tail_cnt
        cur_bl.mem_epoch = snap_epoch + 1

    return copy.deepcopy(out_doc)


def fetch_fast_yahoo_spot(
    sym: str,
    *,
    interval: str = '1m',
    market_hint: str | None = None,
    timeout_sec: float = _YAHOO_FAST_TIMEOUT_SEC,
    now_utc: datetime | None = None,
) -> tuple[datetime, Decimal] | None:
    """Lightweight Yahoo 1d spot check (1m or 5m) with split connect/read timeouts & unified session tick filtering."""
    from .market_data import gateway as _gw
    eff_interval = interval if interval in {'1m', '5m'} else '1m'
    iv_sec = 60 if eff_interval == '1m' else 300
    encoded_sym = urlquote(sym.strip(), safe='')
    cur_utc = (now_utc or cal.now()).astimezone(timezone.utc)
    for host in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
        url = f'https://{host}/v8/finance/chart/{encoded_sym}?range=1d&interval={eff_interval}&includePrePost=false'
        try:
            payload = _gw.fetch_json(
                url,
                timeout=float(timeout_sec),
                connect_timeout=min(float(_YAHOO_CONNECT_TIMEOUT_SEC), float(timeout_sec)),
                cache_ttl=0.0,
                max_retries=0,
                client=cal.get_http_client(),
            )
            result = ((payload.get('chart') or {}).get('result') or [None])[0]
            if not isinstance(result, dict):
                continue
            meta = result.get('meta') or {}
            meta_sym = str(meta.get('symbol') or '').strip().upper()
            if meta_sym and meta_sym != sym.strip().upper():
                continue
            eff_mkt = market_sessions.infer_market(
                sym,
                hint_market=market_hint,
                exchange_timezone=meta.get('exchangeTimezoneName'),
                instrument_type=meta.get('instrumentType'),
            )
            ex_tz = (
                ZoneInfo(market_sessions.ALL_CALENDAR_MARKETS[eff_mkt][1])
                if eff_mkt in market_sessions.ALL_CALENDAR_MARKETS
                else None
            )
            ext_until = market_sessions.extract_auction_extension_evidence(meta, eff_mkt, cur_utc)
            ext_local_day: date | None = None
            if ext_until is not None and ex_tz is not None:
                ext_local_day = ext_until.astimezone(ex_tz).date()
                market_sessions.record_auction_extension_evidence(sym, ext_local_day, ext_until)

            px = vc.to_decimal(meta.get('regularMarketPrice'))
            rmt = meta.get('regularMarketTime')
            if px is not None and px > 0 and isinstance(rmt, (int, float)) and rmt > 0:
                rmt_utc = datetime.fromtimestamp(float(rmt), timezone.utc)
                rmt_ext = (
                    ext_until
                    if (ext_until is not None and ex_tz is not None and rmt_utc.astimezone(ex_tz).date() == ext_local_day)
                    else market_sessions.extract_auction_extension_evidence(meta, eff_mkt, rmt_utc)
                )
                filtered_u = market_sessions.filter_fast_tick(
                    sym,
                    rmt_utc,
                    px,
                    mkt=eff_mkt,
                    interval_sec=0,
                    is_tick=True,
                    auction_extension_until_utc=rmt_ext,
                    now_utc=cur_utc,
                )
                if filtered_u is not None:
                    return filtered_u.astimezone(BJ_TZ), px

            # Fallback to last non-null filtered bar (distinguishing 1m vs 5m bar bounds!)
            timestamps = result.get('timestamp') or []
            closes = (((result.get('indicators') or {}).get('quote') or [{}])[0]).get('close') or []
            for ts_v, c_v in zip(reversed(timestamps), reversed(closes)):
                c_dec = vc.to_decimal(c_v)
                if c_dec is not None and c_dec > 0 and isinstance(ts_v, (int, float)):
                    bar_utc = datetime.fromtimestamp(float(ts_v), timezone.utc)
                    bar_ext = (
                        ext_until
                        if (ext_until is not None and ex_tz is not None and bar_utc.astimezone(ex_tz).date() == ext_local_day)
                        else market_sessions.extract_auction_extension_evidence(meta, eff_mkt, bar_utc)
                    )
                    filtered_bar_u = market_sessions.filter_fast_tick(
                        sym,
                        bar_utc,
                        c_dec,
                        mkt=eff_mkt,
                        interval_sec=iv_sec,
                        is_tick=False,
                        auction_extension_until_utc=bar_ext,
                        now_utc=cur_utc,
                    )
                    if filtered_bar_u is not None:
                        return filtered_bar_u.astimezone(BJ_TZ), c_dec
        except Exception:
            continue
    return None


async def _okx_ws_session(
    stop: Event,
    insts: list[str],
    ws_url: str,
    port_label: str,
    *,
    silence_ping_sec: float = 12.0,
    no_data_timeout_sec: float = 25.0,
) -> None:
    import websockets
    from .market_data.router import parse_okx_ticker_message

    sub_msg = json.dumps({
        'op': 'subscribe',
        'args': [{'channel': 'tickers', 'instId': inst} for inst in insts],
    })
    last_ts_by_inst: dict[str, int] = {inst: 0 for inst in insts}
    async with websockets.connect(
        ws_url,
        open_timeout=6,
        close_timeout=2,
        ping_interval=20,
        ping_timeout=10,
    ) as ws:
        await ws.send(sub_msg)
        LIVE_QUOTE_HUB.set_crypto_connection_state(connected=True, mode='websocket')
        loop = asyncio.get_running_loop()
        last_data_mono = loop.time()

        while not stop.is_set():
            # Resubscribe cleanly if watched OKX instruments changed
            if LIVE_QUOTE_HUB.watch_changed_event.is_set():
                LIVE_QUOTE_HUB.watch_changed_event.clear()
                cur_okx, _, _ = LIVE_QUOTE_HUB.get_all_watched()
                if sorted(cur_okx) != insts:
                    return

            remaining = no_data_timeout_sec - (loop.time() - last_data_mono)
            if remaining <= 0:
                raise TimeoutError(f'OKX WS ({port_label}) no valid quote for {int(no_data_timeout_sec)}s')
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=min(silence_ping_sec, remaining, 2.0))
            except asyncio.TimeoutError:
                if stop.is_set():
                    return
                if loop.time() - last_data_mono >= no_data_timeout_sec:
                    raise TimeoutError(f'OKX WS ({port_label}) no valid quote for {int(no_data_timeout_sec)}s')
                if loop.time() - last_data_mono >= silence_ping_sec:
                    await ws.send('ping')
                continue

            if isinstance(raw, bytes):
                raw = raw.decode('utf-8', errors='ignore')
            # Identify instId quickly and reuse proven strict ticker parser
            try:
                envelope = json.loads(raw) if raw and raw != 'pong' else None
            except Exception:
                envelope = None
            if not isinstance(envelope, dict):
                continue
            rows = envelope.get('data')
            if not isinstance(rows, list) or not rows:
                continue
            inst_id = str((rows[0] or {}).get('instId') or '').upper()
            if inst_id not in last_ts_by_inst:
                continue
            parsed = parse_okx_ticker_message(raw, inst_id, last_ts_by_inst[inst_id])
            if parsed is None:
                continue
            last_ts_by_inst[inst_id] = parsed['ts_ms']
            last_data_mono = loop.time()
            q_dt_bj = datetime.fromtimestamp(parsed['ts_sec'], timezone.utc).astimezone(BJ_TZ)
            LIVE_QUOTE_HUB.set_crypto_tick(
                inst_id,
                parsed['price'],
                q_dt_bj,
                source=f'OKX 公共 WebSocket ({port_label} · {inst_id})',
                mode='websocket',
                min_emit_interval_sec=1.0,
            )


def _run_okx_ws_thread(stop: Event) -> None:
    """Stage 1A daemon thread: persistent OKX 443/8443 WebSocket + 3s REST polling fallback."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        while not stop.is_set():
            okx_all, _, _ = LIVE_QUOTE_HUB.get_all_watched()
            if not okx_all:
                LIVE_QUOTE_HUB.set_crypto_connection_state(connected=False, mode='idle')
                LIVE_QUOTE_HUB.watch_changed_event.wait(timeout=2.0)
                LIVE_QUOTE_HUB.watch_changed_event.clear()
                continue

            insts = sorted(okx_all)
            ws_ok = False
            for ws_url, port_label in _OKX_WS_ENDPOINTS:
                if stop.is_set():
                    break
                try:
                    loop.run_until_complete(_okx_ws_session(stop, insts, ws_url, port_label))
                    ws_ok = True
                    break
                except Exception:
                    LIVE_QUOTE_HUB.set_crypto_connection_state(connected=False, mode='polling')
                    continue

            if stop.is_set():
                break
            if not ws_ok:
                # 3s REST ticker fallback for ~15s before retrying WebSocket
                LIVE_QUOTE_HUB.set_crypto_connection_state(connected=False, mode='polling')
                fallback_deadline = time.monotonic() + 15.0
                while not stop.is_set() and time.monotonic() < fallback_deadline:
                    cur_okx, _, _ = LIVE_QUOTE_HUB.get_all_watched()
                    for inst in sorted(cur_okx):
                        if stop.is_set():
                            break
                        try:
                            hit = cal.fetch_okx_spot_ticker(inst)
                            if hit is not None:
                                spot_dt, spot_px = hit
                                LIVE_QUOTE_HUB.set_crypto_tick(
                                    inst,
                                    spot_px,
                                    spot_dt,
                                    source=f'OKX REST 轮询保底 ({inst})',
                                    mode='polling',
                                )
                        except Exception:
                            pass
                    stop.wait(3.0)
    finally:
        LIVE_QUOTE_HUB.set_crypto_connection_state(connected=False, mode='idle')
        try:
            loop.close()
        except Exception:
            pass


def _run_yahoo_poller_thread(stop: Event) -> None:
    """Stage 1B daemon thread: single reusable bounded pool (<=4 workers), 1 inflight/symbol,
    exponential backoff, no timeout re-queueing, stale-unsubscribe write protection, clean shutdown."""
    backoff_until: dict[str, float] = {}
    error_counts: dict[str, int] = {}
    next_poll_mono: dict[str, float] = {}
    last_dispatched_seq: dict[str, int] = {}
    dispatch_seq = 0
    inflight: dict[str, tuple[Any, int, datetime]] = {}
    last_prune_mono = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=_YAHOO_MAX_WORKERS, thread_name_prefix='fast-yf')

    def _record_failure(sym_key: str, now_mono: float) -> None:
        cnt = error_counts.get(sym_key, 0) + 1
        error_counts[sym_key] = cnt
        delay = min(_YAHOO_MAX_BACKOFF_SEC, float(_YAHOO_ERROR_BACKOFF_SEC) * (2 ** min(cnt - 1, 5)))
        backoff_until[sym_key] = now_mono + delay
        next_poll_mono[sym_key] = now_mono + delay

    def _finalize_future(sym_k: str, fut: Any, sub_epoch: int, req_now_u: datetime, cur_yf: set[str], cur_epochs: dict[str, int], reap_m: float) -> None:
        if stop.is_set() or sym_k not in cur_yf or cur_epochs.get(sym_k, -1) != sub_epoch:
            return
        try:
            hit = fut.result()
            if hit is not None:
                dt_bj, px = hit
                if dt_bj.astimezone(timezone.utc) <= req_now_u + timedelta(seconds=60):
                    LIVE_QUOTE_HUB.set_yahoo_tick(
                        sym_k,
                        px,
                        dt_bj,
                        source=f'Yahoo Fast Quote ({sym_k})',
                        received_at_utc=req_now_u,
                        only_if_watched=True,
                        expected_epoch=sub_epoch,
                    )
                    backoff_until.pop(sym_k, None)
                    error_counts.pop(sym_k, None)
                    next_poll_mono[sym_k] = reap_m + float(STOCK_POLL_INTERVAL_SEC)
                else:
                    _record_failure(sym_k, reap_m)
            else:
                _record_failure(sym_k, reap_m)
        except Exception:
            _record_failure(sym_k, reap_m)

    try:
        while not stop.is_set():
            now_u = cal.now().astimezone(timezone.utc)
            now_m = time.monotonic()
            yf_all, ymap, epochs = LIVE_QUOTE_HUB.get_yahoo_watch_snapshot()

            # Drop state for symbols no longer watched & periodically evict stale ticks
            for sym_k in [k for k in backoff_until if k not in yf_all]:
                backoff_until.pop(sym_k, None)
                error_counts.pop(sym_k, None)
            for sym_k in [k for k in next_poll_mono if k not in yf_all]:
                next_poll_mono.pop(sym_k, None)
            for sym_k in [k for k in last_dispatched_seq if k not in yf_all]:
                last_dispatched_seq.pop(sym_k, None)
            if now_m - last_prune_mono >= 60.0:
                LIVE_QUOTE_HUB.prune_stale_ticks(now_utc=now_u)
                last_prune_mono = now_m

            # Cancel & discard inflight/queued futures for unsubscribed or re-subscribed (stale epoch) symbols;
            # keep already-running futures occupying the slot until done so churn cannot bypass single-inflight protection!
            for sym_k in list(inflight.keys()):
                fut, sub_epoch, req_now_u = inflight[sym_k]
                if sym_k not in yf_all or epochs.get(sym_k, -1) != sub_epoch:
                    if fut.done() or fut.cancel():
                        inflight.pop(sym_k, None)
                elif fut.done():
                    inflight.pop(sym_k, None)
                    _finalize_future(sym_k, fut, sub_epoch, req_now_u, yf_all, epochs, now_m)

            free_slots = max(0, _YAHOO_MAX_WORKERS - len(inflight))
            has_more_due = False
            if yf_all and free_slots > 0 and not stop.is_set():
                submitted_futs = []
                # Fair round-robin ordering (oldest-dispatched first), strictly respecting per-symbol interval & backoff
                eligible = [
                    sym for sym in sorted(yf_all)
                    if sym not in inflight
                    and backoff_until.get(sym, 0.0) <= now_m
                    and next_poll_mono.get(sym, 0.0) <= now_m
                ]
                eligible.sort(key=lambda s: (last_dispatched_seq.get(s, 0), s))
                for sym in eligible:
                    if stop.is_set() or free_slots <= 0:
                        has_more_due = True
                        break
                    mkt = market_sessions.infer_market(sym, ymap.get(sym))
                    sess = market_sessions.get_session_info(mkt, now_u, symbol=sym)
                    if not sess.get('is_open'):
                        continue
                    sub_epoch = epochs.get(sym, 0)
                    dispatch_seq += 1
                    last_dispatched_seq[sym] = dispatch_seq
                    fut = pool.submit(fetch_fast_yahoo_spot, sym, market_hint=ymap.get(sym), now_utc=now_u)
                    inflight[sym] = (fut, sub_epoch, now_u)
                    submitted_futs.append((sym, fut))
                    free_slots -= 1

                if submitted_futs:
                    done, _ = cf_wait([f for _, f in submitted_futs], timeout=_YAHOO_BATCH_TIMEOUT_SEC)
                    reap_now_m = time.monotonic()
                    cur_yf, _, cur_epochs = LIVE_QUOTE_HUB.get_yahoo_watch_snapshot()
                    for sym_k, fut in submitted_futs:
                        if fut not in done:
                            # Keep slow future tracked in `inflight` so it is NEVER duplicated/re-queued on next tick!
                            continue
                        entry = inflight.pop(sym_k, None)
                        if entry is None:
                            continue
                        _, sub_epoch, req_now_u = entry
                        _finalize_future(sym_k, fut, sub_epoch, req_now_u, cur_yf, cur_epochs, reap_now_m)

            # Refill immediately when more unpolled symbols are due and free slots opened; otherwise sleep cleanly
            if has_more_due and len(inflight) < _YAHOO_MAX_WORKERS:
                stop.wait(0.01)
            else:
                stop.wait(float(STOCK_POLL_INTERVAL_SEC))
    finally:
        for fut, _, _ in inflight.values():
            fut.cancel()
        inflight.clear()
        pool.shutdown(wait=False, cancel_futures=True)


def _run_recompute_thread(stop: Event, notify_fn: Callable[[str, dict[str, Any]], None]) -> None:
    """Stage 2 daemon thread: 1–3s in-memory portfolio recompute + SSE subscriber notification."""
    while not stop.is_set():
        LIVE_QUOTE_HUB.dirty_event.wait(timeout=float(RECOMPUTE_INTERVAL_SEC))
        LIVE_QUOTE_HUB.dirty_event.clear()
        if stop.is_set():
            break
        with _MEM_LOCK:
            owners = list(_OWNER_BASELINES.keys())
        for owner in owners:
            if stop.is_set():
                break
            try:
                mem_doc = recompute_owner_live_doc_in_memory(owner)
                if mem_doc is not None:
                    notify_fn(owner, {
                        'type': 'update',
                        'date': mem_doc['date'],
                        'seq': int(mem_doc.get('latest_seq') or 0),
                        'curve_version': int(mem_doc.get('curve_version') or 1),
                        'source': 'memory',
                    })
            except Exception:
                log.exception('In-memory live recompute tick failed for owner=%s', owner[:8])
        # Coalesce rapid WS bursts to RECOMPUTE_INTERVAL_SEC (2s)
        stop.wait(float(RECOMPUTE_INTERVAL_SEC))


def get_engine_status() -> dict[str, Any]:
    """Public thread-safe snapshot of live quote engine thread status."""
    with _ENGINE_LOCK:
        alive = [t.name for t in _ENGINE_THREADS if t.is_alive()]
        return {
            'running': bool(alive),
            'active_threads': alive,
            'thread_count': len(alive),
        }


def stop_live_engine(*, timeout: float = 1.5) -> None:
    """Idempotently stop and reap all live-engine worker threads."""
    global _ENGINE_STOP
    with _ENGINE_LOCK:
        stop_ev = _ENGINE_STOP
        threads = list(_ENGINE_THREADS)
    if stop_ev is not None:
        stop_ev.set()
    LIVE_QUOTE_HUB.dirty_event.set()
    LIVE_QUOTE_HUB.watch_changed_event.set()
    for t in threads:
        if t.is_alive():
            t.join(timeout=timeout)
    with _ENGINE_LOCK:
        _ENGINE_THREADS[:] = [t for t in _ENGINE_THREADS if t.is_alive()]
        if not _ENGINE_THREADS:
            _ENGINE_STOP = None


def start_live_engine(stop: Event, notify_fn: Callable[[str, dict[str, Any]], None]) -> list[Thread]:
    """Idempotently start Stage 1 (OKX WS + single bounded Yahoo poller) & Stage 2 (recompute).

    If any thread fails during partial startup, signals stop and reaps already-started threads cleanly before re-raising.
    """
    global _ENGINE_STOP
    with _ENGINE_LOCK:
        alive = [t for t in _ENGINE_THREADS if t.is_alive()]
        if alive:
            return alive
        candidates = [
            Thread(target=_run_okx_ws_thread, args=(stop,), daemon=True, name='live-okx-ws'),
            Thread(target=_run_yahoo_poller_thread, args=(stop,), daemon=True, name='live-yf-poll'),
            Thread(target=_run_recompute_thread, args=(stop, notify_fn), daemon=True, name='live-recompute'),
        ]
        started: list[Thread] = []
        try:
            for t in candidates:
                t.start()
                started.append(t)
        except Exception:
            stop.set()
            LIVE_QUOTE_HUB.dirty_event.set()
            LIVE_QUOTE_HUB.watch_changed_event.set()
            for t in started:
                if t.is_alive():
                    t.join(timeout=1.5)
            _ENGINE_THREADS[:] = [t for t in started if t.is_alive()]
            _ENGINE_STOP = None
            raise
        _ENGINE_STOP = stop
        _ENGINE_THREADS[:] = started
        return list(_ENGINE_THREADS)
