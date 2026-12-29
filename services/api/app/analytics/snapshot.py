"""Frozen read-only analytics snapshot loader and owner-isolated snapshot store."""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
import threading
from time import monotonic
from types import MappingProxyType
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session as OrmSession

from .. import daily_pnl_repo, db, live_quote_engine, pnl_calendar
from .schemas import CALCULATION_VERSION

BJ_TZ = ZoneInfo('Asia/Shanghai')
SNAPSHOT_TTL_SECONDS = 1800.0
MAX_SNAPSHOTS = 256
STATEMENT_TIMEOUT_MS = 5000
LOCK_TIMEOUT_MS = 1000
_MANUAL_DIGEST_YIELD_PER = 500
_SCALAR_TYPES = (str, int, float, bool, type(None))

_DAY_PROJECTION_FIELDS: tuple[str, ...] = (
    'status',
    'missing_count',
    'is_estimated',
    'is_provisional',
    'cash_conflict',
    'settlement_allowed',
    'opening_total',
    'closing_total',
    'net_flow',
    'net_pnl',
    'pnl',
    'unattributed_pnl',
    'calculation_version',
    'ledger_version',
    'granularity',
    'data_source',
    'fee_attribution_version',
)
_COMPONENT_PROJECTION_FIELDS: tuple[str, ...] = (
    'trade_fees',
    'dividends',
    'standalone_fees',
    'withholding_tax',
)
_EXTERNAL_FLOW_PROJECTION_FIELDS: tuple[str, ...] = (
    'amount',
    'currency',
    'occurred_at',
    't',
    'kind',
    'source',
    'symbol',
    'fx_rate',
    'fx_currency',
    'fx_source',
)


def _project_scalar(raw: Any) -> Any:
    if isinstance(raw, Decimal):
        return format(raw, 'f') if raw.is_finite() else None
    if isinstance(raw, float):
        return raw if math.isfinite(raw) else None
    if isinstance(raw, _SCALAR_TYPES):
        return raw
    return None


def _project_day_doc(raw: dict[str, Any]) -> Mapping[str, Any]:
    """Keep only minimal immutable scalar/component fields needed for analytics (no timelines/assets)."""
    projected: dict[str, Any] = {
        field: _project_scalar(raw[field])
        for field in _DAY_PROJECTION_FIELDS
        if field in raw
    }
    comps = raw.get('ledger_components')
    if isinstance(comps, Mapping):
        projected['ledger_components'] = MappingProxyType(
            {
                field: _project_scalar(comps[field])
                for field in _COMPONENT_PROJECTION_FIELDS
                if field in comps
            }
        )
    if 'external_flows' in raw and raw.get('external_flows') is not None:
        raw_flows = raw.get('external_flows')
        if isinstance(raw_flows, (list, tuple)):
            projected_flows: list[Mapping[str, Any]] = []
            for f_item in raw_flows:
                if not isinstance(f_item, Mapping):
                    projected_flows.append(MappingProxyType({'_invalid_flow_entry': True}))
                    continue
                projected_flows.append(
                    MappingProxyType(
                        {
                            field: _project_scalar(f_item[field])
                            for field in _EXTERNAL_FLOW_PROJECTION_FIELDS
                            if field in f_item
                        }
                    )
                )
            projected['external_flows'] = tuple(projected_flows)
        else:
            projected['external_flows'] = (MappingProxyType({'_invalid_flow_entry': True}),)
    raw_assets = raw.get('assets')
    if isinstance(raw_assets, list):
        missing_syms: set[str] = set()
        markets: set[str] = set()
        asset_types: set[str] = set()
        for item in raw_assets:
            if not isinstance(item, Mapping):
                continue
            mkt = str(item.get('market') or '').strip().upper()
            if mkt:
                markets.add(mkt[:24])
            atype = str(item.get('asset_type') or '').strip().lower()
            if atype:
                asset_types.add(atype[:24])
            if str(item.get('status') or '').strip().lower() != 'missing':
                continue
            sym = str(item.get('symbol') or item.get('asset_key') or '').strip()
            if sym and len(missing_syms) < 30:
                missing_syms.add(sym[:40])
        if missing_syms:
            projected['missing_symbols'] = tuple(sorted(missing_syms))
        if markets:
            projected['markets'] = tuple(sorted(markets))
        if asset_types:
            projected['asset_types'] = tuple(sorted(asset_types))
    return MappingProxyType(projected)


def _unfreeze_day_doc(doc: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if doc is None:
        return None
    out: dict[str, Any] = {}
    for key, val in doc.items():
        if isinstance(val, Mapping):
            out[key] = dict(val)
        elif isinstance(val, tuple) and key == 'external_flows':
            out[key] = [dict(item) for item in val if isinstance(item, Mapping)]
        else:
            out[key] = val
    return out


def _normalize_digest_value(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, Decimal):
        return format(val, 'f') if val.is_finite() else str(val)
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc).isoformat() if val.tzinfo is not None else val.isoformat()
    return str(val)


def _compute_manual_revision_readonly(session: OrmSession, owner: str) -> str:
    """Stream owner-filtered ManualSnapshot rows in stable id order into a SHA-256 digest."""
    stmt = (
        select(
            db.ManualSnapshot.id,
            db.ManualSnapshot.account_id,
            db.ManualSnapshot.symbol,
            db.ManualSnapshot.value,
            db.ManualSnapshot.profit,
            db.ManualSnapshot.cost,
            db.ManualSnapshot.quantity,
            db.ManualSnapshot.profit_kind,
            db.ManualSnapshot.asset_type,
            db.ManualSnapshot.market,
            db.ManualSnapshot.market_symbol,
            db.ManualSnapshot.note,
            db.ManualSnapshot.source_choice,
            db.ManualSnapshot.archived,
            db.ManualSnapshot.as_of,
            db.ManualSnapshot.created_at,
        )
        .where(db.ManualSnapshot.owner_id == owner)
        .order_by(db.ManualSnapshot.id.asc())
        .execution_options(yield_per=_MANUAL_DIGEST_YIELD_PER)
    )
    hasher = hashlib.sha256(b'manual_snapshots:v1\n')
    row_count = 0
    result = session.execute(stmt)
    for row in result:
        normalized = [_normalize_digest_value(col) for col in row]
        encoded = json.dumps(normalized, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
        hasher.update(encoded)
        hasher.update(b'\n')
        row_count += 1
    hasher.update(f'count:{row_count}'.encode('utf-8'))
    return hasher.hexdigest()


def _parse_int_field(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    return None


def _freeze_live_version(owner: str, day_str: str) -> 'FrozenLiveVersion | None':
    """Read independent in-memory live metadata once (never triggers refresh or DB access)."""
    bundle = live_quote_engine.get_memory_live_bundle(owner, day_str)
    if not isinstance(bundle, Mapping):
        return None
    generation = _parse_int_field(bundle.get('generation'))
    curve_version = _parse_int_field(bundle.get('curve_version'))
    seq = _parse_int_field(bundle.get('seq'))
    if generation is None or curve_version is None or seq is None:
        return None
    return FrozenLiveVersion(
        day=day_str,
        generation=generation,
        curve_version=curve_version,
        seq=seq,
    )


def _is_db_timeout_error(exc: BaseException) -> bool:
    orig = getattr(exc, 'orig', exc)
    code = getattr(orig, 'sqlstate', None) or getattr(orig, 'pgcode', None)
    if code in {'57014', '55P03'}:
        return True
    if type(orig).__name__ in {'QueryCanceled', 'LockNotAvailable'}:
        return True
    msg = str(orig).lower()
    return (
        'statement timeout' in msg
        or 'lock timeout' in msg
        or 'canceling statement due to' in msg
    )


@dataclass(frozen=True)
class FrozenLiveVersion:
    """Immutable in-memory live quote metadata frozen at snapshot creation."""

    day: str
    generation: int
    curve_version: int
    seq: int


@dataclass(frozen=True)
class FrozenAssetDayContrib:
    """Minimal immutable per-asset scalar contribution (never stored inside `snap.days[i][1]`)."""

    asset_key: str
    symbol: str
    market: str
    pnl: str | None
    market_value: str | None
    fee_basis: str | None = None
    embedded_cash_fee: str | None = None
    separate_ledger_cash_fee: str | None = None
    fee_attribution_version: int | None = None
    fee_evidence_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnalyticsSnapshot:
    """Immutable snapshot of single-currency daily-close records for one owner."""

    snapshot_id: str
    owner_id: str
    currency: str
    date_from: date
    date_to: date
    source: str
    valuation_mode: str
    ledger_version: int | None
    manual_revision: str
    calculation_version: int
    live_version: FrozenLiveVersion | None
    as_of: str
    as_of_bj: str
    today_bj: date
    created_at_mono: float
    expires_at_mono: float
    days: tuple[tuple[str, Mapping[str, Any] | None], ...]
    asset_contribs: tuple[tuple[str, tuple[FrozenAssetDayContrib, ...]], ...] = ()
    earliest_invalidation_date: date | None = None

    def day_map(self) -> dict[str, dict[str, Any] | None]:
        return {iso_day: _unfreeze_day_doc(doc) for iso_day, doc in self.days}


def _read_owner_ledger_version_readonly(session: OrmSession, owner: str) -> int | None:
    key = 'ledger_version' if owner in {None, '', 'legacy'} else f'ledger:{owner}'
    row = session.scalar(select(db.Setting).where(db.Setting.key == key))
    if row is None or not isinstance(row.value, dict) or 'n' not in row.value:
        return None
    try:
        return int(row.value['n'])
    except (TypeError, ValueError):
        return None


def assert_snapshot_live_version_consistent(session: OrmSession, snap: AnalyticsSnapshot) -> None:
    """Verify inside an active READ ONLY transaction that owner ledger & manual revisions still match `snap`."""
    cur_lv = _read_owner_ledger_version_readonly(session, snap.owner_id)
    cur_mr = _compute_manual_revision_readonly(session, snap.owner_id)
    if cur_lv != snap.ledger_version or cur_mr != snap.manual_revision:
        raise HTTPException(
            status_code=409,
            detail='账本或手填持仓已更新，当前分析快照已过期，请刷新快照后重试。',
        )


_STORE_LOCK = threading.Lock()
_SNAPSHOT_STORE: OrderedDict[str, AnalyticsSnapshot] = OrderedDict()


def _prune_expired_locked(now_mono: float) -> None:
    expired = [sid for sid, snap in _SNAPSHOT_STORE.items() if snap.expires_at_mono <= now_mono]
    for sid in expired:
        _SNAPSHOT_STORE.pop(sid, None)
    while len(_SNAPSHOT_STORE) > MAX_SNAPSHOTS:
        _SNAPSHOT_STORE.popitem(last=False)


def _store_snapshot(snap: AnalyticsSnapshot) -> None:
    with _STORE_LOCK:
        _prune_expired_locked(snap.created_at_mono)
        _SNAPSHOT_STORE[snap.snapshot_id] = snap
        _SNAPSHOT_STORE.move_to_end(snap.snapshot_id)
        if len(_SNAPSHOT_STORE) > MAX_SNAPSHOTS:
            _SNAPSHOT_STORE.popitem(last=False)


def get_frozen_snapshot(
    owner: str,
    snapshot_id: str,
    *,
    date_from: date,
    date_to: date,
    currency: str,
) -> AnalyticsSnapshot:
    """Retrieve an existing frozen snapshot strictly isolated by owner and scope."""
    now_mono = monotonic()
    with _STORE_LOCK:
        snap = _SNAPSHOT_STORE.get(snapshot_id)
        if snap is None or snap.owner_id != owner:
            raise HTTPException(404, '分析快照不存在。')
        if snap.expires_at_mono <= now_mono:
            _SNAPSHOT_STORE.pop(snapshot_id, None)
            raise HTTPException(409, '分析快照已过期，请重新查询。')
        _SNAPSHOT_STORE.move_to_end(snapshot_id)

    if snap.date_from != date_from or snap.date_to != date_to or snap.currency != currency:
        raise HTTPException(409, '分析快照范围或币种与请求不一致，请重新查询。')
    return snap


def _build_as_of(date_to: date) -> str:
    return datetime.combine(date_to, time(23, 59, 59), tzinfo=BJ_TZ).isoformat()


def load_or_reuse_snapshot(
    owner: str,
    *,
    date_from: date,
    date_to: date,
    currency: str,
    snapshot_id: str | None = None,
) -> AnalyticsSnapshot:
    """Return a frozen snapshot either by reusing `snapshot_id` or reading DB in REPEATABLE READ READ ONLY."""
    if snapshot_id:
        return get_frozen_snapshot(
            owner,
            snapshot_id,
            date_from=date_from,
            date_to=date_to,
            currency=currency,
        )

    from ..main import get_ledger_version_readonly

    iso_days = [
        (date_from + timedelta(days=offset)).isoformat()
        for offset in range((date_to - date_from).days + 1)
    ]

    stmt_ms = max(1, int(STATEMENT_TIMEOUT_MS))
    lock_ms = max(1, int(LOCK_TIMEOUT_MS))
    ledger_version: int | None = None
    manual_revision = ''
    earliest_invalidation_date: date | None = None
    read_source: str = 'legacy'
    by_day: dict[str, Mapping[str, Any]] = {}
    asset_contribs_by_day: dict[str, tuple[FrozenAssetDayContrib, ...]] = {}

    token = db.request_owner.set(owner)
    try:
        with db.engine.connect() as conn:
            conn = conn.execution_options(
                isolation_level='REPEATABLE READ',
                postgresql_readonly=True,
            )
            tx = conn.begin()
            try:
                conn.execute(text(f"SET LOCAL statement_timeout = '{stmt_ms}ms'"))
                conn.execute(text(f"SET LOCAL lock_timeout = '{lock_ms}ms'"))
                ro_flag = conn.execute(text('SHOW transaction_read_only')).scalar()
                if str(ro_flag or '').lower() != 'on':
                    raise RuntimeError('readonly_transaction_not_active')
                iso_flag = conn.execute(text('SHOW transaction_isolation')).scalar()
                if str(iso_flag or '').lower() != 'repeatable read':
                    raise RuntimeError('repeatable_read_not_active')

                with OrmSession(bind=conn, autoflush=False, expire_on_commit=False) as session:
                    ledger_version = get_ledger_version_readonly(session)
                    manual_revision = _compute_manual_revision_readonly(session, owner)
                    earliest_invalidation_date = session.scalar(
                        select(func.min(db.AnalyticsRecalcMark.earliest_affected_date)).where(
                            db.AnalyticsRecalcMark.owner_id == owner,
                            db.AnalyticsRecalcMark.resolved_at.is_(None),
                            db.AnalyticsRecalcMark.currency.in_([currency, '*']),
                        )
                    )
                    read_source, raw_by_day = daily_pnl_repo.load_daily_pnl_range(
                        session,
                        owner,
                        currency,
                        date_from,
                        date_to,
                    )
                    by_day = {
                        iso_day: _project_day_doc(val)
                        for iso_day, val in raw_by_day.items()
                        if isinstance(val, dict)
                    }
                    for iso_day, val in raw_by_day.items():
                        if not isinstance(val, dict):
                            continue
                        raw_assets = val.get('assets')
                        if not isinstance(raw_assets, list):
                            continue
                        items: list[FrozenAssetDayContrib] = []
                        for a in raw_assets:
                            if not isinstance(a, Mapping):
                                continue
                            akey = str(a.get('asset_key') or a.get('key') or a.get('symbol') or '').strip()
                            sym = str(a.get('symbol') or akey).strip()
                            if not akey and not sym:
                                continue
                            mkt = str(a.get('market') or 'UNKNOWN').strip().upper() or 'UNKNOWN'
                            pnl_s = _project_scalar(a.get('pnl'))
                            mv_s = _project_scalar(a.get('market_value') if 'market_value' in a else a.get('close_val'))
                            fb_s = _project_scalar(a.get('fee_basis'))
                            emb_s = _project_scalar(a.get('embedded_cash_fee'))
                            sep_s = _project_scalar(a.get('separate_ledger_cash_fee'))
                            fav_s = _parse_int_field(a.get('fee_attribution_version'))
                            raw_ev_keys = a.get('fee_evidence_keys')
                            ev_keys_t = (
                                tuple(sorted({str(k).strip() for k in raw_ev_keys if str(k).strip()}))
                                if isinstance(raw_ev_keys, (list, tuple))
                                else ()
                            )
                            items.append(
                                FrozenAssetDayContrib(
                                    asset_key=akey or sym,
                                    symbol=sym or akey,
                                    market=mkt,
                                    pnl=str(pnl_s) if pnl_s is not None else None,
                                    market_value=str(mv_s) if mv_s is not None else None,
                                    fee_basis=str(fb_s).strip() if isinstance(fb_s, str) and fb_s.strip() else None,
                                    embedded_cash_fee=str(emb_s) if emb_s is not None else None,
                                    separate_ledger_cash_fee=str(sep_s) if sep_s is not None else None,
                                    fee_attribution_version=fav_s,
                                    fee_evidence_keys=ev_keys_t,
                                )
                            )
                        if items:
                            asset_contribs_by_day[iso_day] = tuple(items)
                tx.commit()
            except DBAPIError as exc:
                if tx.is_active:
                    tx.rollback()
                if _is_db_timeout_error(exc):
                    raise HTTPException(
                        status_code=504,
                        detail='分析查询超时，请缩小时间范围或稍后重试。',
                    ) from None
                if isinstance(exc, OperationalError):
                    raise
                raise HTTPException(
                    status_code=500,
                    detail='分析查询暂时不可用，请稍后重试。',
                ) from None
            except BaseException:
                if tx.is_active:
                    tx.rollback()
                raise
    finally:
        db.request_owner.reset(token)

    now_bj_dt = pnl_calendar.bj_now()
    today_bj = pnl_calendar.bj_today()
    if now_bj_dt.date() != today_bj:
        now_bj_dt = datetime.combine(today_bj, now_bj_dt.timetz(), tzinfo=BJ_TZ)
    live_version: FrozenLiveVersion | None = None
    if date_from <= today_bj <= date_to:
        live_version = _freeze_live_version(owner, today_bj.isoformat())

    frozen_days = tuple(
        (iso_day, by_day.get(iso_day))
        for iso_day in iso_days
    )
    frozen_asset_contribs = tuple(
        (iso_day, asset_contribs_by_day.get(iso_day, ()))
        for iso_day in iso_days
    )
    now_mono = monotonic()
    snap = AnalyticsSnapshot(
        snapshot_id=f'snap_{uuid4().hex[:16]}',
        owner_id=owner,
        currency=currency,
        date_from=date_from,
        date_to=date_to,
        source=read_source,
        valuation_mode='daily_close',
        ledger_version=ledger_version,
        manual_revision=manual_revision,
        calculation_version=CALCULATION_VERSION,
        live_version=live_version,
        as_of=_build_as_of(date_to),
        as_of_bj=now_bj_dt.isoformat(),
        today_bj=today_bj,
        created_at_mono=now_mono,
        expires_at_mono=now_mono + SNAPSHOT_TTL_SECONDS,
        days=frozen_days,
        asset_contribs=frozen_asset_contribs,
        earliest_invalidation_date=earliest_invalidation_date,
    )
    _store_snapshot(snap)
    return snap


def run_readonly_analytics_session(owner: str, fn):
    """Execute `fn(session)` strictly inside PostgreSQL `REPEATABLE READ READ ONLY` with timeouts."""
    stmt_ms = max(1, int(STATEMENT_TIMEOUT_MS))
    lock_ms = max(1, int(LOCK_TIMEOUT_MS))
    token = db.request_owner.set(owner)
    try:
        with db.engine.connect() as conn:
            conn = conn.execution_options(
                isolation_level='REPEATABLE READ',
                postgresql_readonly=True,
            )
            tx = conn.begin()
            try:
                conn.execute(text(f"SET LOCAL statement_timeout = '{stmt_ms}ms'"))
                conn.execute(text(f"SET LOCAL lock_timeout = '{lock_ms}ms'"))
                ro_flag = conn.execute(text('SHOW transaction_read_only')).scalar()
                if str(ro_flag or '').lower() != 'on':
                    raise RuntimeError('readonly_transaction_not_active')
                iso_flag = conn.execute(text('SHOW transaction_isolation')).scalar()
                if str(iso_flag or '').lower() != 'repeatable read':
                    raise RuntimeError('repeatable_read_not_active')
                with OrmSession(bind=conn, autoflush=False, expire_on_commit=False) as session:
                    res = fn(session)
                tx.commit()
                return res
            except DBAPIError as exc:
                if tx.is_active:
                    tx.rollback()
                if _is_db_timeout_error(exc):
                    raise HTTPException(
                        status_code=504,
                        detail='分析查询超时，请缩小时间范围或稍后重试。',
                    ) from None
                if isinstance(exc, OperationalError):
                    raise
                raise HTTPException(
                    status_code=500,
                    detail='分析查询暂时不可用，请稍后重试。',
                ) from None
            except BaseException:
                if tx.is_active:
                    tx.rollback()
                raise
    finally:
        db.request_owner.reset(token)
