"""A2 historical daily-close backfill engine: inventory, invalidation, timeline replay,
read-only dry-run/overlap audit, and advisory-locked H4 dual-write shard commit.

Key guarantees:
- Strict Decimal math throughout; missing prices NEVER default to zero.
- Preserves recent intraday/fine refresh (`MAX_BACKFILL_DAYS=14`); adds on-demand daily-close
  backfill up to 366 days without fabricating intraday points (`points: []`, `granularity='daily_close'`).
- Reuses `holding_timeline`, `pnl_calendar` cash/component rules, `market_sessions`, and `fx`.
- Shares `pg_try_advisory_xact_lock(hashtextextended(meta_setting_key(owner), 0))` with
  `refresh_calendar_range`, re-reads existing records inside the lock, skips identical inputs,
  NEVER overwrites valid fine settlements with daily_close, preserves superseded fine evidence
  on explicit recalculation, and dual-writes via `pnl_calendar.write_daily_pnl_backfill_shard`.
"""
from __future__ import annotations

from collections import defaultdict
import copy
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import hmac
import json
import secrets
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text

from .. import daily_pnl_repo, db, pnl_calendar
from ..manual_holdings import decimal_text, parse_unassigned_currency
from ..position_events import load_dca_execs, load_position_actions
from ..v3_models import DailyPnlRow
from . import price_evidence as pe
from .schemas import CALCULATION_VERSION
from .snapshot import _compute_manual_revision_readonly, run_readonly_analytics_session

BJ_TZ = ZoneInfo('Asia/Shanghai')
DATA_SOURCE_DAILY_BACKFILL = 'a2_daily_backfill'
GRANULARITY_DAILY_CLOSE = 'daily_close'
GRANULARITY_INTRADAY_FINE = 'intraday_fine'
MAX_BACKFILL_RANGE_DAYS = 366
TRIAL_PROBLEM_DAYS_LIMIT = 60
_CONFIRMATION_HMAC_KEY = secrets.token_bytes(32)


def _canonical_json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return format(obj, 'f') if obj.is_finite() else str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    return str(obj)


def _to_dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    s = str(raw).strip()
    if not s:
        return None
    try:
        v = Decimal(s)
    except InvalidOperation:
        return None
    return v if v.is_finite() else None


def _fmt_dec(val: Decimal | None) -> str | None:
    if val is None:
        return None
    if val == 0:
        return '0'
    return decimal_text(val.normalize())


def _currency_tol(currency: str) -> Decimal:
    cur = currency.strip().upper()
    if cur == 'JPY':
        return Decimal('1')
    if cur in {'USD', 'CNY', 'HKD', 'MYR', 'EUR', 'GBP', 'SGD', 'USDT', 'USDC'}:
        return Decimal('0.02')
    return Decimal('0.01')


def _parse_iso_bj(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    if isinstance(raw, date):
        return datetime.combine(raw, time(0, 0), tzinfo=BJ_TZ)
    s = str(raw or '').strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    except ValueError:
        try:
            d = date.fromisoformat(s[:10])
            return datetime.combine(d, time(0, 0), tzinfo=BJ_TZ)
        except ValueError:
            return None


def _date_list(date_from: date, date_to: date) -> list[date]:
    if date_to < date_from:
        return []
    return [date_from + timedelta(days=i) for i in range((date_to - date_from).days + 1)]


def _affected_months_and_weeks(earliest: date, latest: date) -> dict[str, list[str]]:
    months: set[str] = set()
    weeks: set[str] = set()
    for d in _date_list(earliest, latest):
        months.add(d.strftime('%Y-%m'))
        iso_y, iso_w, _ = d.isocalendar()
        weeks.add(f'{iso_y}-W{iso_w:02d}')
    return {'months': sorted(months), 'weeks': sorted(weeks)}


def _read_owner_ledger_version_exact(session, owner: str) -> int | None:
    key = 'ledger_version' if owner in {None, '', 'legacy'} else f'ledger:{owner}'
    row = session.scalar(select(db.Setting).where(db.Setting.key == key))
    if row is None or not isinstance(row.value, dict) or 'n' not in row.value:
        return None
    try:
        return int(row.value['n'])
    except (TypeError, ValueError):
        return None


def compute_owner_input_version(session, owner: str) -> tuple[str, int | None, str]:
    """Return `(input_version, ledger_version, manual_revision)` strictly for `owner` without writing anything."""
    lv = _read_owner_ledger_version_exact(session, owner)
    manual_rev = _compute_manual_revision_readonly(session, owner)
    lv_part = str(lv) if lv is not None else 'none'
    input_version = f'lv:{lv_part}|mr:{manual_rev[:12]}|cv:{CALCULATION_VERSION}'
    return input_version, lv, manual_rev


def compute_target_evidence_version(
    session,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
    *,
    existing_by_day: dict[str, dict[str, Any] | None] | None = None,
    marks: list[db.AnalyticsRecalcMark] | None = None,
) -> str:
    """Compute a deterministic read-only digest over target daily docs, active recalc marks, and price bars."""
    cur = currency.strip().upper()
    if existing_by_day is None:
        _src, existing_by_day = daily_pnl_repo.load_daily_pnl_range(session, owner, cur, date_from, date_to)
    if marks is None:
        marks = _active_recalc_marks(session, owner, cur)

    hasher = hashlib.sha256(f'target_evidence:v1|{owner}|{cur}|{date_from.isoformat()}..{date_to.isoformat()}\n'.encode('utf-8'))

    for d in _date_list(date_from, date_to):
        iso = d.isoformat()
        doc = existing_by_day.get(iso)
        if not isinstance(doc, dict):
            row_payload: Any = [iso, None]
        else:
            row_payload = [iso, doc]
        hasher.update(
            json.dumps(
                row_payload,
                sort_keys=True,
                separators=(',', ':'),
                ensure_ascii=False,
                default=_canonical_json_default,
            ).encode('utf-8')
        )
        hasher.update(b'\n')

    hasher.update(b'marks\n')
    for m in marks:
        mrow = [
            m.id,
            m.currency,
            m.earliest_affected_date.isoformat() if m.earliest_affected_date else None,
            m.reason,
            m.input_version,
        ]
        hasher.update(json.dumps(mrow, separators=(',', ':'), ensure_ascii=False, default=str).encode('utf-8'))
        hasher.update(b'\n')

    hasher.update(b'bars\n')
    if _table_exists_readonly(session, db.HistoricalPriceBar.__tablename__):
        bar_from = date_from - timedelta(days=7)
        bar_rows = session.execute(
            select(
                db.HistoricalPriceBar.market,
                db.HistoricalPriceBar.symbol,
                db.HistoricalPriceBar.business_date_bj,
                db.HistoricalPriceBar.price_basis,
                db.HistoricalPriceBar.version,
                db.HistoricalPriceBar.close_price,
            )
            .where(
                db.HistoricalPriceBar.currency == cur,
                db.HistoricalPriceBar.business_date_bj >= bar_from,
                db.HistoricalPriceBar.business_date_bj <= date_to,
            )
            .order_by(
                db.HistoricalPriceBar.market.asc(),
                db.HistoricalPriceBar.symbol.asc(),
                db.HistoricalPriceBar.business_date_bj.asc(),
                db.HistoricalPriceBar.price_basis.asc(),
                db.HistoricalPriceBar.version.asc(),
            )
        ).all()
        for brow in bar_rows:
            norm = [
                brow[0],
                brow[1],
                brow[2].isoformat() if isinstance(brow[2], date) else str(brow[2]),
                brow[3],
                int(brow[4] or 0),
                format(brow[5], 'f') if isinstance(brow[5], Decimal) else str(brow[5]),
            ]
            hasher.update(json.dumps(norm, separators=(',', ':'), ensure_ascii=False).encode('utf-8'))
            hasher.update(b'\n')

    return f'ev:{hasher.hexdigest()[:32]}'


def compute_backfill_confirmation_token(
    *,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
    input_version: str,
    target_evidence_version: str,
    force: bool = False,
    allow_overwrite_invalidated_fine: bool,
    fetch_prices: bool,
) -> str:
    """Issue a server-signed process-scoped HMAC token binding preview scope, versions, and policies."""
    payload = '|'.join([
        'bfh1',
        str(owner),
        str(currency).strip().upper(),
        date_from.isoformat(),
        date_to.isoformat(),
        str(input_version).strip(),
        str(target_evidence_version).strip(),
        '1' if force else '0',
        '1' if allow_overwrite_invalidated_fine else '0',
        '1' if fetch_prices else '0',
    ])
    digest = hmac.new(_CONFIRMATION_HMAC_KEY, payload.encode('utf-8'), hashlib.sha256).hexdigest()[:32]
    return f'bfh1:{digest}'


def verify_backfill_confirmation_token(
    token: str,
    *,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
    input_version: str,
    target_evidence_version: str,
    force: bool = False,
    allow_overwrite_invalidated_fine: bool,
    fetch_prices: bool,
) -> bool:
    """Constant-time verification of a server-issued backfill trial confirmation token."""
    expected = compute_backfill_confirmation_token(
        owner=owner,
        currency=currency,
        date_from=date_from,
        date_to=date_to,
        input_version=input_version,
        target_evidence_version=target_evidence_version,
        force=force,
        allow_overwrite_invalidated_fine=allow_overwrite_invalidated_fine,
        fetch_prices=fetch_prices,
    )
    return hmac.compare_digest(
        str(token or '').strip().encode('utf-8'),
        expected.encode('utf-8'),
    )


def _load_matching_draft_clues_readonly(session, owner: str, currency: str) -> list[dict[str, Any]]:
    """Read-only metadata clues for pending import drafts (NEVER reads original files or blames them)."""
    if not _table_exists_readonly(session, 'import_sources'):
        return []
    from ..ingestion.models import ImportSource

    cur = currency.strip().upper()
    rows = session.scalars(
        select(ImportSource)
        .where(
            ImportSource.owner_id == owner,
            ImportSource.status.in_(('draft', 'review', 'blocked')),
        )
        .order_by(ImportSource.updated_at.desc())
        .limit(20)
    ).all()
    clues: list[dict[str, Any]] = []
    for row in rows:
        hint = str(row.currency_hint or '').strip().upper()
        if hint and hint != cur:
            continue
        clues.append({
            'source_id': row.id,
            'filename': str(row.filename or '')[:120],
            'status': str(row.status or ''),
            'platform_display': str(row.platform_display or row.platform_hint_display or '')[:120],
            'currency_hint': hint or None,
            'updated_at': row.updated_at.isoformat() if row.updated_at else None,
            'note': '存在待核对导入草稿（仅供参考，不代表其直接导致当前缺口）',
        })
        if len(clues) >= 10:
            break
    return clues


def record_recalc_invalidation(
    session,
    owner: str,
    currency: str,
    earliest_affected_date: date,
    reason: str,
    *,
    latest_date: date | None = None,
) -> db.AnalyticsRecalcMark:
    """Persist an owner-scoped invalidation mark from `earliest_affected_date` onward."""
    cur = currency.strip().upper() or '*'
    end_d = max(earliest_affected_date, latest_date or pnl_calendar.bj_today())
    input_version, _lv, _mr = compute_owner_input_version(session, owner)
    mark = db.AnalyticsRecalcMark(
        owner_id=owner,
        currency=cur,
        earliest_affected_date=earliest_affected_date,
        reason=str(reason or 'explicit_recalc')[:48],
        input_version=input_version,
        calculation_version=CALCULATION_VERSION,
        invalidated_summaries=_affected_months_and_weeks(earliest_affected_date, end_d),
        resolved_at=None,
        created_at=db.now(),
    )
    session.add(mark)
    return mark


def owner_input_lock_key(owner: str | None) -> str:
    eff = str(owner or '').strip() or 'legacy'
    return f'owner_input_lock:{eff}'


def acquire_owner_input_lock(session, owner: str | None) -> None:
    """Acquire per-owner transaction advisory lock serializing manual/ledger input checks & commits."""
    session.execute(
        text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
        {'key': owner_input_lock_key(owner)},
    )


def _table_exists_readonly(session, table_name: str) -> bool:
    """Pure read-only existence check via PostgreSQL `to_regclass` (no SAVEPOINT / no swallowed errors)."""
    return session.scalar(
        text('SELECT to_regclass(:tname) IS NOT NULL'),
        {'tname': table_name},
    ) is True


def _has_existing_calendar_days_on_or_after(
    session,
    owner: str,
    currency: str,
    earliest_date: date,
) -> bool:
    """Return True iff `(owner, currency)` already has at least one calendar record on/after `earliest_date`."""
    cur = currency.strip().upper()
    earliest_iso = earliest_date.isoformat()
    prefix = f'{pnl_calendar.CAL_PREFIX}:{owner}:{cur}:'
    for key in session.scalars(
        select(db.Setting.key).where(db.Setting.key.startswith(prefix, autoescape=True))
    ).all():
        day_str = str(key)[len(prefix):]
        if len(day_str) == 10 and day_str >= earliest_iso:
            return True
    if _table_exists_readonly(session, DailyPnlRow.__tablename__):
        hit = session.scalar(
            select(DailyPnlRow.trading_date)
            .where(
                DailyPnlRow.owner_id == owner,
                DailyPnlRow.currency == cur,
                DailyPnlRow.trading_date >= earliest_date,
            )
            .limit(1)
        )
        if hit is not None:
            return True
    return False


def try_record_recalc_invalidation(
    session,
    owner: str | None,
    currency: str,
    earliest_affected_date: date | datetime | None,
    reason: str,
    *,
    latest_date: date | None = None,
) -> db.AnalyticsRecalcMark | None:
    """Record an owner-scoped invalidation mark when existing calendar records are affected.

    Uses read-only `to_regclass` pre-check for pre-0008 schemas and skips creating marks when
    no calendar records exist yet on/after `earliest_affected_date`. Real DB errors propagate.
    """
    if earliest_affected_date is None:
        return None
    eff_owner = str(owner or '').strip() or 'legacy'
    eff_cur = str(currency or '').strip().upper()
    if not eff_cur:
        return None
    if isinstance(earliest_affected_date, datetime):
        dt = earliest_affected_date if earliest_affected_date.tzinfo else earliest_affected_date.replace(tzinfo=BJ_TZ)
        eff_date = dt.astimezone(BJ_TZ).date()
    else:
        eff_date = earliest_affected_date

    if not _table_exists_readonly(session, db.AnalyticsRecalcMark.__tablename__):
        return None
    if eff_cur != '*' and not _has_existing_calendar_days_on_or_after(session, eff_owner, eff_cur, eff_date):
        return None

    token = db.request_owner.set(eff_owner)
    try:
        mark = record_recalc_invalidation(
            session,
            eff_owner,
            eff_cur,
            eff_date,
            reason,
            latest_date=latest_date,
        )
        session.flush()
        return mark
    finally:
        db.request_owner.reset(token)


def _symbol_match_candidates(symbol: str) -> set[str]:
    sym = str(symbol or '').strip().upper()
    if not sym:
        return set()
    cands = {sym}
    if '-' in sym:
        base = sym.split('-', 1)[0].strip()
        if base:
            cands.add(base)
    if '.' in sym:
        base = sym.split('.', 1)[0].strip()
        if base:
            cands.add(base)
    return cands


def invalidate_owners_for_price_revision(
    session,
    *,
    market: str,
    symbol: str,
    currency: str,
    earliest_date: date,
    reason: str = 'price_bar_revision',
) -> int:
    """Record owner-scoped invalidation marks ONLY for owners holding/trading `(symbol, currency)`."""
    sym_cands = _symbol_match_candidates(symbol)
    if not sym_cands:
        return 0
    cur_filter = str(currency or '').strip().upper()
    affected: set[tuple[str, str]] = set()

    token = db.request_owner.set(None)
    try:
        ev_stmt = select(db.Event.owner_id, db.Event.currency).where(
            db.Event.active == 1,
            func.upper(db.Event.symbol).in_(sym_cands),
        )
        if cur_filter:
            ev_stmt = ev_stmt.where(func.upper(db.Event.currency) == cur_filter)
        for oid, ev_cur in session.execute(ev_stmt.distinct()).all():
            c_up = str(ev_cur or '').strip().upper()
            if oid and c_up:
                affected.add((str(oid), c_up))

        acct_cur_by_id = {
            str(aid): str(acur or '').strip().upper()
            for aid, acur in session.execute(select(db.Account.id, db.Account.currency)).all()
            if acur
        }
        ms_rows = session.execute(
            select(db.ManualSnapshot.owner_id, db.ManualSnapshot.account_id)
            .where(
                (func.upper(db.ManualSnapshot.symbol).in_(sym_cands))
                | (func.upper(db.ManualSnapshot.market_symbol).in_(sym_cands))
            )
            .distinct()
        ).all()
        for oid, aid in ms_rows:
            c_up = acct_cur_by_id.get(str(aid), '') or (parse_unassigned_currency(str(aid)) or '')
            if oid and c_up and (not cur_filter or c_up == cur_filter):
                affected.add((str(oid), c_up))

        for prefix in ('pos_actions:', 'dca_execs:'):
            setting_rows = session.scalars(
                select(db.Setting).where(db.Setting.key.startswith(prefix, autoescape=True))
            ).all()
            for srow in setting_rows:
                oid = str(srow.key)[len(prefix):]
                items = (srow.value or {}).get('items') if isinstance(srow.value, dict) else None
                if not oid or not isinstance(items, list):
                    continue
                for it in items:
                    if not isinstance(it, dict) or it.get('reverted') or it.get('record_only'):
                        continue
                    it_sym = str(it.get('symbol') or '').strip().upper()
                    it_msym = str(it.get('market_symbol') or '').strip().upper()
                    it_cur = str(it.get('currency') or '').strip().upper()
                    if not it_cur or (cur_filter and it_cur != cur_filter):
                        continue
                    if it_sym in sym_cands or it_msym in sym_cands:
                        affected.add((oid, it_cur))
                        break

        # Also check existing calendar docs on/after earliest_date referencing the revised symbol
        cal_prefix = f'{pnl_calendar.CAL_PREFIX}:'
        cal_rows = session.scalars(
            select(db.Setting).where(db.Setting.key.startswith(cal_prefix, autoescape=True))
        ).all()
        earliest_iso = earliest_date.isoformat()
        for crow in cal_rows:
            parts = str(crow.key).split(':')
            if len(parts) < 4:
                continue
            day_str = parts[-1]
            c_up = parts[-2].upper()
            oid = ':'.join(parts[1:-2])
            if not oid or day_str < earliest_iso or (cur_filter and c_up != cur_filter):
                continue
            if (oid, c_up) in affected:
                continue
            doc = crow.value if isinstance(crow.value, dict) else None
            assets = doc.get('assets') if isinstance(doc, dict) else None
            if not isinstance(assets, list):
                continue
            for a in assets:
                if not isinstance(a, dict):
                    continue
                a_sym = str(a.get('symbol') or '').strip().upper()
                a_msym = str(a.get('market_symbol') or '').strip().upper()
                if a_sym in sym_cands or a_msym in sym_cands:
                    affected.add((oid, c_up))
                    break
    finally:
        db.request_owner.reset(token)

    count = 0
    for oid, eff_cur in sorted(affected):
        if try_record_recalc_invalidation(session, oid, eff_cur, earliest_date, reason) is not None:
            count += 1
    return count


def invalidate_owners_for_fx_revision(
    session,
    *,
    target_day: date,
    changed_currencies: set[str] | list[str],
    reason: str = 'historical_fx_revision',
) -> int:
    """Record owner-scoped invalidation marks ONLY for owners with calendar records in changed currencies on/after `target_day`."""
    changed_set = {
        str(c).strip().upper()
        for c in changed_currencies
        if str(c).strip() and str(c).strip().upper() != 'USD'
    }
    if not changed_set:
        return 0

    affected: set[tuple[str, str]] = set()
    target_iso = target_day.isoformat()
    token = db.request_owner.set(None)
    try:
        cal_prefix = f'{pnl_calendar.CAL_PREFIX}:'
        for key in session.scalars(
            select(db.Setting.key).where(db.Setting.key.startswith(cal_prefix, autoescape=True))
        ).all():
            parts = str(key).split(':')
            if len(parts) < 4:
                continue
            day_str = parts[-1]
            c_up = parts[-2].upper()
            oid = ':'.join(parts[1:-2])
            if oid and c_up in changed_set and day_str >= target_iso:
                affected.add((oid, c_up))

        if _table_exists_readonly(session, DailyPnlRow.__tablename__):
            v3_rows = session.execute(
                select(DailyPnlRow.owner_id, DailyPnlRow.currency)
                .where(
                    DailyPnlRow.currency.in_(changed_set),
                    DailyPnlRow.trading_date >= target_day,
                )
                .distinct()
            ).all()
            for oid, c_raw in v3_rows:
                c_up = str(c_raw or '').strip().upper()
                if oid and c_up in changed_set:
                    affected.add((str(oid), c_up))
    finally:
        db.request_owner.reset(token)

    count = 0
    for oid, eff_cur in sorted(affected):
        if try_record_recalc_invalidation(session, oid, eff_cur, target_day, reason) is not None:
            count += 1
    return count


def _active_recalc_marks(session, owner: str, currency: str) -> list[db.AnalyticsRecalcMark]:
    cur = currency.strip().upper()
    if not _table_exists_readonly(session, db.AnalyticsRecalcMark.__tablename__):
        return []
    return list(
        session.scalars(
            select(db.AnalyticsRecalcMark)
            .where(
                db.AnalyticsRecalcMark.owner_id == owner,
                db.AnalyticsRecalcMark.resolved_at.is_(None),
                db.AnalyticsRecalcMark.currency.in_([cur, '*']),
            )
            .order_by(db.AnalyticsRecalcMark.earliest_affected_date.asc(), db.AnalyticsRecalcMark.created_at.asc())
        )
    )


def _is_fine_settlement_doc(doc: dict[str, Any] | None) -> bool:
    if not isinstance(doc, dict):
        return False
    gran = str(doc.get('granularity') or '').strip().lower()
    if gran == GRANULARITY_DAILY_CLOSE:
        return False
    if str(doc.get('data_source') or '') == DATA_SOURCE_DAILY_BACKFILL:
        return False
    return str(doc.get('status') or '').strip().lower() == 'final' and int(doc.get('missing_count') or 0) == 0


def _is_valid_versioned_doc(
    doc: dict[str, Any],
    *,
    day_obj: date,
    cur_lv: int | None,
    earliest_mark_date: date | None,
) -> bool:
    if doc.get('schema') != pnl_calendar.CALENDAR_SCHEMA_VERSION:
        return False
    if doc.get('calculation_version') != CALCULATION_VERSION:
        return False
    if cur_lv is not None and doc.get('ledger_version') != cur_lv:
        return False
    if doc.get('cash_conflict'):
        return False
    if earliest_mark_date is not None and day_obj >= earliest_mark_date:
        return False
    return True


def _detect_opening_anchor(
    session,
    owner: str,
    currency: str,
    date_from: date,
) -> tuple[date | None, list[dict[str, str]]]:
    """Determine earliest verifiable anchor date for `(owner, currency)` and list unrecoverable openings."""
    cur = currency.strip().upper()
    unrecoverable: list[dict[str, str]] = []

    earliest_ev_dt = session.scalar(
        select(db.Event.occurred_at)
        .where(db.Event.owner_id == owner, db.Event.active == 1, db.Event.currency == cur)
        .order_by(db.Event.occurred_at.asc())
        .limit(1)
    )
    earliest_ev_day = earliest_ev_dt.astimezone(BJ_TZ).date() if earliest_ev_dt is not None else None

    earliest_act_day: date | None = None
    for act in load_position_actions(session, owner):
        if act.get('reverted') or act.get('record_only'):
            continue
        if str(act.get('currency') or '').upper() != cur:
            continue
        dt = _parse_iso_bj(act.get('occurred_at') or act.get('created_at'))
        if dt is not None:
            d = dt.date()
            if earliest_act_day is None or d < earliest_act_day:
                earliest_act_day = d

    acct_ids = [
        aid
        for (aid,) in session.execute(
            select(db.Account.id).where(db.Account.owner_id == owner, db.Account.currency == cur)
        ).all()
    ]
    earliest_manual_day: date | None = None
    if acct_ids:
        ms_dt = session.scalar(
            select(db.ManualSnapshot.as_of)
            .where(
                db.ManualSnapshot.owner_id == owner,
                db.ManualSnapshot.account_id.in_(acct_ids),
                db.ManualSnapshot.archived.is_(False),
            )
            .order_by(db.ManualSnapshot.as_of.asc())
            .limit(1)
        )
        if ms_dt is not None:
            earliest_manual_day = ms_dt.astimezone(BJ_TZ).date()

    candidates = [d for d in (earliest_ev_day, earliest_act_day, earliest_manual_day) if d is not None]
    if not candidates:
        unrecoverable.append({
            'currency': cur,
            'code': 'no_verifiable_opening_anchor',
            'message': f'{cur} 缺少可验证的期初账本、持仓操作或手填快照，无法回填历史收益。',
        })
        return None, unrecoverable

    first_verifiable = min(candidates)
    if date_from < first_verifiable:
        if earliest_ev_day is None and earliest_act_day is None and earliest_manual_day is not None:
            unrecoverable.append({
                'currency': cur,
                'code': 'manual_current_only_no_history',
                'first_verifiable_date': first_verifiable.isoformat(),
                'message': f'{cur} 仅有自 {first_verifiable.isoformat()} 起的手填持仓，不能倒推更早日期的历史收益。',
            })
        else:
            unrecoverable.append({
                'currency': cur,
                'code': 'missing_opening_before_first_anchor',
                'first_verifiable_date': first_verifiable.isoformat(),
                'message': f'{cur} 首个可验证基线日期为 {first_verifiable.isoformat()}，此前日期缺少期初证据将跳过。',
            })
    return first_verifiable, unrecoverable


def inspect_backfill_inventory(
    session,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
) -> dict[str, Any]:
    """Read-only inventory of existing, missing, estimated, stale & conflict days for `(owner, currency)`."""
    cur = currency.strip().upper()
    input_version, cur_lv, manual_rev = compute_owner_input_version(session, owner)
    marks = _active_recalc_marks(session, owner, cur)
    earliest_mark_date = min((m.earliest_affected_date for m in marks), default=None)

    _src, existing_by_day = daily_pnl_repo.load_daily_pnl_range(session, owner, cur, date_from, date_to)
    first_verifiable, unrecoverable = _detect_opening_anchor(session, owner, cur, date_from)

    counts = {
        'expected_days': 0,
        'existing_fine': 0,
        'existing_daily': 0,
        'missing': 0,
        'estimated': 0,
        'stale': 0,
        'conflict': 0,
        'unrecoverable_days': 0,
    }
    day_states: dict[str, str] = {}
    affected_dates: list[str] = []

    for d in _date_list(date_from, date_to):
        iso = d.isoformat()
        counts['expected_days'] += 1
        if first_verifiable is None or d < first_verifiable:
            counts['unrecoverable_days'] += 1
            day_states[iso] = 'unrecoverable'
            continue

        doc = existing_by_day.get(iso)
        if doc is None or str(doc.get('status') or '').lower() in {'missing', 'empty', 'future', ''} or int(doc.get('missing_count') or 0) > 0:
            counts['missing'] += 1
            day_states[iso] = 'missing'
            affected_dates.append(iso)
            continue

        if doc.get('cash_conflict'):
            counts['conflict'] += 1
            day_states[iso] = 'conflict'
            affected_dates.append(iso)
            continue

        valid_ver = _is_valid_versioned_doc(doc, day_obj=d, cur_lv=cur_lv, earliest_mark_date=earliest_mark_date)
        if not valid_ver:
            counts['stale'] += 1
            day_states[iso] = 'stale'
            affected_dates.append(iso)
            continue

        if doc.get('is_estimated') or doc.get('is_provisional'):
            counts['estimated'] += 1
            day_states[iso] = 'estimated'
            affected_dates.append(iso)
            continue

        if _is_fine_settlement_doc(doc):
            counts['existing_fine'] += 1
            day_states[iso] = 'existing_fine'
        else:
            counts['existing_daily'] += 1
            day_states[iso] = 'existing_daily'

    inv_months = sorted({d[:7] for d in affected_dates})
    return {
        'currency': cur,
        'from': date_from.isoformat(),
        'to': date_to.isoformat(),
        'input_version': input_version,
        'ledger_version': cur_lv,
        'manual_revision': manual_rev,
        'calculation_version': CALCULATION_VERSION,
        'first_verifiable_date': first_verifiable.isoformat() if first_verifiable else None,
        'unrecoverable_openings': unrecoverable,
        'counts': counts,
        'affected_days': len(affected_dates),
        'affected_dates': affected_dates,
        'invalidated_months': inv_months,
        'recalc_marks': [
            {
                'id': m.id,
                'currency': m.currency,
                'earliest_affected_date': m.earliest_affected_date.isoformat(),
                'reason': m.reason,
                'input_version': m.input_version,
                'created_at': m.created_at.isoformat() if m.created_at else None,
            }
            for m in marks
        ],
        'day_states': day_states,
        '_existing_by_day': existing_by_day,
    }


@dataclass
class _AssetSpec:
    asset_key: str
    symbol: str
    market: str
    market_symbol: str
    asset_type: str
    currency: str
    source: str  # 'ledger' | 'manual'


def _build_asset_key(asset_type: str, market: str, currency: str, symbol: str) -> str:
    at = 'stock' if asset_type.lower() in {'stock', 'etf'} else asset_type.lower()
    return f'{at}:{market}:{currency}:{symbol}'


def _discover_owner_currency_assets(
    session,
    owner: str,
    currency: str,
    date_to: date,
) -> tuple[dict[str, _AssetSpec], list[db.Event], list[dict[str, Any]], list[db.ManualSnapshot]]:
    """Discover ALL assets (including liquidated symbols & mid-period accounts) for `(owner, currency)`."""
    cur = currency.strip().upper()
    day_end_utc = datetime.combine(date_to + timedelta(days=1), time(0, 0), tzinfo=BJ_TZ).astimezone(timezone.utc)

    accts = {
        a.id: a
        for a in session.scalars(select(db.Account).where(db.Account.owner_id == owner)).all()
    }
    events = list(
        session.scalars(
            select(db.Event)
            .where(
                db.Event.owner_id == owner,
                db.Event.active == 1,
                db.Event.currency == cur,
                db.Event.occurred_at < day_end_utc,
            )
            .order_by(db.Event.occurred_at.asc(), db.Event.id.asc())
        )
    )
    actions = [
        act
        for act in load_position_actions(session, owner)
        if not act.get('reverted')
        and not act.get('record_only')
        and str(act.get('currency') or '').upper() == cur
    ]
    # Deduplicate executed DCA against pos_actions by action_id
    seen_action_ids = {str(a.get('id') or '') for a in actions if a.get('id')}
    for de in load_dca_execs(session, owner):
        if str(de.get('currency') or '').upper() != cur:
            continue
        if str(de.get('status') or '').lower() not in {'executed', 'confirmed', 'done', 'active'}:
            continue
        aid = str(de.get('action_id') or '')
        if aid and aid in seen_action_ids:
            continue
        if de.get('record_only') or de.get('reverted'):
            continue
        actions.append({
            'id': f'dca:{de.get("id") or ""}',
            'action_type': 'buy_external',
            'symbol': de.get('symbol'),
            'currency': cur,
            'asset_type': de.get('asset_type') or 'fund',
            'market': de.get('market') or 'FUND_CN',
            'market_symbol': de.get('market_symbol') or de.get('symbol'),
            'quantity': de.get('quantity'),
            'price': de.get('price'),
            'amount': de.get('amount'),
            'fee': de.get('fee') or '0',
            'occurred_at': de.get('effective_date') or de.get('scheduled_date'),
            'settlement_status': 'settled',
        })

    cur_acct_ids = [aid for aid, a in accts.items() if str(a.currency or '').upper() == cur]
    manual_snaps: list[db.ManualSnapshot] = []
    if cur_acct_ids:
        manual_snaps = list(
            session.scalars(
                select(db.ManualSnapshot)
                .where(
                    db.ManualSnapshot.owner_id == owner,
                    db.ManualSnapshot.account_id.in_(cur_acct_ids),
                    db.ManualSnapshot.archived.is_(False),
                    db.ManualSnapshot.as_of < day_end_utc,
                )
                .order_by(db.ManualSnapshot.as_of.asc(), db.ManualSnapshot.id.asc())
            )
        )

    specs: dict[str, _AssetSpec] = {}
    for ev in events:
        sym = str(ev.symbol or '').strip().upper()
        if not sym or sym == cur or ev.kind not in {'OPENING', 'BUY', 'SELL', 'TRANSFER_IN', 'TRANSFER_OUT'}:
            continue
        acct = accts.get(ev.account_id)
        plat = str(acct.platform or '').upper() if acct else ''
        atype = 'crypto' if (plat in {'OKX', 'BINANCE'} or cur in {'USDT', 'USDC'}) else (
            'fund' if plat in {'ALIPAY', '支付宝', '天天基金'} else 'stock'
        )
        mkt = pe.normalize_market_code(None, cur, atype)
        msym = f'{sym}-{cur}' if (mkt == 'CRYPTO' and '-' not in sym) else sym
        akey = _build_asset_key(atype, mkt, cur, sym)
        specs.setdefault(
            akey,
            _AssetSpec(
                asset_key=akey,
                symbol=sym,
                market=mkt,
                market_symbol=msym,
                asset_type=atype,
                currency=cur,
                source='ledger',
            ),
        )

    for act in actions:
        sym = str(act.get('symbol') or '').strip().upper()
        if not sym or sym == cur:
            continue
        atype = str(act.get('asset_type') or 'stock').lower()
        mkt = pe.normalize_market_code(act.get('market'), cur, atype)
        msym = str(act.get('market_symbol') or sym).strip().upper()
        if mkt == 'CRYPTO' and '-' not in msym:
            msym = f'{msym}-{cur}'
        akey = _build_asset_key(atype, mkt, cur, sym)
        specs.setdefault(
            akey,
            _AssetSpec(
                asset_key=akey,
                symbol=sym,
                market=mkt,
                market_symbol=msym,
                asset_type=atype,
                currency=cur,
                source='ledger',
            ),
        )

    for ms in manual_snaps:
        sym = str(ms.symbol or '').strip().upper()
        if not sym or sym == cur:
            continue
        atype = str(ms.asset_type or 'stock').lower()
        mkt = pe.normalize_market_code(ms.market, cur, atype)
        msym = str(ms.market_symbol or sym).strip().upper()
        if mkt == 'CRYPTO' and '-' not in msym:
            msym = f'{msym}-{cur}'
        akey = _build_asset_key(atype, mkt, cur, sym)
        specs.setdefault(
            akey,
            _AssetSpec(
                asset_key=akey,
                symbol=sym,
                market=mkt,
                market_symbol=msym,
                asset_type=atype,
                currency=cur,
                source='manual',
            ),
        )

    return specs, events, actions, manual_snaps


def ensure_price_evidence_for_assets(
    specs: dict[str, _AssetSpec],
    date_from: date,
    date_to: date,
    *,
    fetch_bars_fn: Callable[[_AssetSpec, date, date], list[pe.PriceBarRecord]] | None = None,
) -> tuple[list[pe.PriceBarRecord], list[str]]:
    """Fetch missing daily price evidence strictly outside DB transactions."""
    fetched: list[pe.PriceBarRecord] = []
    warnings: list[str] = []
    seen_fetch_keys: set[tuple[str, str]] = set()

    for spec in specs.values():
        fk = (spec.market, spec.market_symbol)
        if fk in seen_fetch_keys:
            continue
        seen_fetch_keys.add(fk)

        if fetch_bars_fn is not None:
            fetched.extend(fetch_bars_fn(spec, date_from, date_to))
            continue

        if spec.market == 'FUND_CN':
            bars, w = pe.fetch_eastmoney_fund_nav_bars(spec.market_symbol, date_from=date_from, date_to=date_to)
            fetched.extend(bars)
            warnings.extend(w)
        elif spec.market == 'CRYPTO':
            bars, w = pe.fetch_okx_daily_bars(
                spec.market_symbol,
                date_from=date_from,
                date_to=date_to,
                currency=spec.currency,
            )
            fetched.extend(bars)
            warnings.extend(w)
        else:
            bars = pe.fetch_yahoo_daily_bars(
                spec.market_symbol,
                market=spec.market,
                date_from=date_from,
                date_to=date_to,
                currency=spec.currency,
            )
            fetched.extend(bars)

    return fetched, warnings


def replay_daily_close_range(
    session,
    owner: str,
    currency: str,
    date_from: date,
    date_to: date,
    *,
    input_version: str | None = None,
    ledger_version: int | None = None,
    include_fx_check: bool = True,
    extra_bars: list[pe.PriceBarRecord] | None = None,
) -> dict[str, Any]:
    """Pure read-only timeline replay producing schema-3 `daily_close` docs for `[date_from, date_to]`.

    Never writes to DB. Returns `{docs_by_day, first_verifiable_date, unrecoverable_openings, fx_warnings}`.
    """
    cur = currency.strip().upper()
    tol = _currency_tol(cur)
    if input_version is None or ledger_version is None:
        eff_iv, eff_lv, _mr = compute_owner_input_version(session, owner)
        input_version = input_version or eff_iv
        ledger_version = ledger_version if ledger_version is not None else eff_lv

    first_verifiable, unrecoverable = _detect_opening_anchor(session, owner, cur, date_from)
    if first_verifiable is None:
        return {
            'docs_by_day': {},
            'first_verifiable_date': None,
            'unrecoverable_openings': unrecoverable,
            'fx_warnings': [],
        }

    specs, events, actions, manual_snaps = _discover_owner_currency_assets(session, owner, cur, date_to)

    # Load persisted price bars per asset from `historical_price_bars`, overlaid with any in-memory fetched bars
    extra_by_mkt_sym: dict[tuple[str, str], list[pe.PriceBarRecord]] = defaultdict(list)
    for b in extra_bars or ():
        extra_by_mkt_sym[(pe.normalize_market_code(b.market), b.symbol.strip().upper())].append(b)

    bars_by_akey: dict[str, dict[date, db.HistoricalPriceBar]] = {}
    for akey, spec in specs.items():
        loaded = pe.load_best_price_bars_by_bj_day(
            session, spec.market, spec.market_symbol, first_verifiable, date_to
        )
        for eb in extra_by_mkt_sym.get((spec.market, spec.market_symbol), ()):
            synth = db.HistoricalPriceBar(
                market=eb.market,
                symbol=eb.symbol,
                trading_date=eb.trading_date,
                business_date_bj=eb.business_date_bj,
                price_basis=eb.price_basis,
                source=eb.source,
                version=eb.version,
                close_price=eb.close_price,
                currency=eb.currency,
                split_numerator=eb.split_numerator,
                split_denominator=eb.split_denominator,
                cash_dividend=eb.cash_dividend,
                is_official=eb.is_official,
                is_estimated=eb.is_estimated,
                available_at=eb.available_at,
                fetched_at=db.now(),
                payload=dict(eb.payload or {}),
            )
            prev = loaded.get(eb.business_date_bj)
            if prev is None or pe._bar_priority(synth) >= pe._bar_priority(prev):
                loaded[eb.business_date_bj] = synth
        bars_by_akey[akey] = loaded

    # Index events & actions by Beijing date
    events_by_day: dict[date, list[db.Event]] = defaultdict(list)
    for ev in events:
        d_bj = ev.occurred_at.astimezone(BJ_TZ).date()
        events_by_day[d_bj].append(ev)

    actions_by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for act in actions:
        dt = _parse_iso_bj(act.get('occurred_at') or act.get('created_at'))
        if dt is not None:
            actions_by_day[dt.date()].append(act)

    # Index manual snapshots per asset_key sorted by as_of BJ date
    manual_by_akey: dict[str, list[tuple[date, db.ManualSnapshot]]] = defaultdict(list)
    for ms in manual_snaps:
        sym = str(ms.symbol or '').strip().upper()
        atype = str(ms.asset_type or 'stock').lower()
        mkt = pe.normalize_market_code(ms.market, cur, atype)
        akey = _build_asset_key(atype, mkt, cur, sym)
        manual_by_akey[akey].append((ms.as_of.astimezone(BJ_TZ).date(), ms))

    # Map symbol -> canonical asset_key for quick lookup
    akey_by_sym: dict[str, str] = {spec.symbol: akey for akey, spec in specs.items()}

    # Running timeline state starting at `first_verifiable`
    cash_bal = Decimal(0)
    in_transit_bal = Decimal(0)
    shares: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    manual_shares_anchored: dict[str, bool] = {}
    unanchored_manual_akeys: set[str] = set()

    docs_by_day: dict[str, dict[str, Any]] = {}
    fx_warnings: list[str] = []

    with localcontext() as ctx:
        ctx.prec = 64
        for cur_day in _date_list(first_verifiable, date_to):
            iso = cur_day.isoformat()
            prev_day = cur_day - timedelta(days=1)

            # Apply OPENING cash/shares occurring on cur_day at START of day (before day PnL!)
            day_events = events_by_day.get(cur_day, [])
            day_actions = actions_by_day.get(cur_day, [])

            opening_cash_today = Decimal(0)
            for ev in day_events:
                if ev.kind == 'OPENING':
                    qty = _to_dec(ev.quantity) or Decimal(0)
                    sym = str(ev.symbol or '').strip().upper()
                    if sym == cur:
                        cash_bal += qty
                        opening_cash_today += qty
                    elif sym in akey_by_sym:
                        shares[akey_by_sym[sym]] += qty

            # Anchor manual-only snapshots on their exact as_of day (NEVER retroactively!)
            for akey, ms_list in manual_by_akey.items():
                spec = specs[akey]
                if spec.source != 'manual':
                    continue
                for ms_day, ms in ms_list:
                    if ms_day != cur_day:
                        continue
                    q_ms = _to_dec(ms.quantity)
                    val_ms = _to_dec(ms.value)
                    if q_ms is not None and q_ms >= 0:
                        shares[akey] = q_ms
                        manual_shares_anchored[akey] = True
                        unanchored_manual_akeys.discard(akey)
                    elif val_ms is not None and val_ms > 0:
                        res_p = pe.resolve_price_for_day(bars_by_akey[akey], spec.market, cur_day)
                        if res_p.price is not None and res_p.price > 0:
                            shares[akey] = (val_ms / res_p.price).quantize(Decimal('0.00000001'))
                            manual_shares_anchored[akey] = True
                            unanchored_manual_akeys.discard(akey)
                        else:
                            # Missing price/NAV on manual snapshot day -> preserve missing asset, NEVER fake zero!
                            unanchored_manual_akeys.add(akey)
                    elif val_ms is not None and val_ms == 0:
                        shares[akey] = Decimal(0)
                        unanchored_manual_akeys.discard(akey)

            # Capture start-of-day state
            cash_open = cash_bal
            in_transit_open = in_transit_bal
            start_shares = {k: v for k, v in shares.items() if v > Decimal('0.00000001')}

            # Apply split adjustments at open of ex-date synchronously to start_shares & shares
            split_factors: dict[str, Decimal] = {}
            day_resolutions: dict[str, pe.DayPriceResolution] = {}
            prev_resolutions: dict[str, pe.DayPriceResolution] = {}

            # Determine active assets on cur_day (held at start OR traded today)
            traded_akeys: set[str] = set()
            for ev in day_events:
                sym = str(ev.symbol or '').strip().upper()
                if sym in akey_by_sym and ev.kind in {'BUY', 'SELL', 'TRANSFER_IN', 'TRANSFER_OUT'}:
                    traded_akeys.add(akey_by_sym[sym])
            for act in day_actions:
                sym = str(act.get('symbol') or '').strip().upper()
                if sym in akey_by_sym:
                    traded_akeys.add(akey_by_sym[sym])
            active_akeys = sorted(set(start_shares.keys()) | traded_akeys | unanchored_manual_akeys)

            for akey in active_akeys:
                spec = specs[akey]
                res_today = pe.resolve_price_for_day(bars_by_akey[akey], spec.market, cur_day)
                res_prev = pe.resolve_price_for_day(bars_by_akey[akey], spec.market, prev_day)
                day_resolutions[akey] = res_today
                prev_resolutions[akey] = res_prev
                if (
                    res_today.split_numerator is not None
                    and res_today.split_denominator is not None
                    and res_today.split_denominator > 0
                    and res_today.split_numerator > 0
                ):
                    ratio = res_today.split_numerator / res_today.split_denominator
                    if ratio != Decimal(1):
                        split_factors[akey] = ratio
                        if akey in start_shares:
                            start_shares[akey] = start_shares[akey] * ratio
                            shares[akey] = shares[akey] * ratio

            # Replay intraday events & actions on cur_day
            net_flow = Decimal(0)
            day_external_flows: list[dict[str, Any]] = []
            dividends = Decimal(0)
            trade_fees = Decimal(0)
            standalone_fees = Decimal(0)
            withholding_tax = Decimal(0)
            day_trades_by_akey: dict[str, list[tuple[str, Decimal, Decimal, Decimal]]] = defaultdict(list)
            day_trade_ev_keys_by_akey: dict[str, list[str]] = defaultdict(list)

            # Check paired internal transfers by transfer_group_id so portfolio net_flow cancels out
            transfer_groups: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
            transfer_group_meta: dict[str, tuple[datetime | None, str, dict[str, str]]] = {}
            for ev in day_events:
                if ev.kind == 'OPENING':
                    continue
                qty = _to_dec(ev.quantity) or Decimal(0)
                px = _to_dec(ev.price) or Decimal(0)
                fee = (_to_dec(ev.fee) or Decimal(0)) if str(ev.fee_currency or '').upper() == cur else Decimal(0)
                sym = str(ev.symbol or '').strip().upper()
                ev_meta = ev.evidence if isinstance(ev.evidence, dict) else {}
                ev_dt_bj = ev.occurred_at.astimezone(BJ_TZ) if ev.occurred_at is not None else None
                ev_fx = pnl_calendar._extract_flow_fx_evidence(ev_meta, 'ledger_evidence')

                if ev.kind == 'DEPOSIT':
                    cash_bal += qty
                    net_flow += qty
                    if qty != 0:
                        day_external_flows.append({
                            'occurred_at': ev_dt_bj.isoformat() if ev_dt_bj is not None else None,
                            't': ev_dt_bj.strftime('%H:%M') if ev_dt_bj is not None else None,
                            'currency': cur,
                            'amount': _fmt_dec(qty) or '0',
                            'kind': 'deposit',
                            'symbol': sym,
                            'source': 'ledger',
                            **ev_fx,
                        })
                elif ev.kind == 'WITHDRAWAL':
                    cash_bal -= qty
                    net_flow -= qty
                    if qty != 0:
                        day_external_flows.append({
                            'occurred_at': ev_dt_bj.isoformat() if ev_dt_bj is not None else None,
                            't': ev_dt_bj.strftime('%H:%M') if ev_dt_bj is not None else None,
                            'currency': cur,
                            'amount': _fmt_dec(-qty) or '0',
                            'kind': 'withdrawal',
                            'symbol': sym,
                            'source': 'ledger',
                            **ev_fx,
                        })
                elif ev.kind == 'DIVIDEND':
                    cash_bal += qty
                    dividends += qty
                elif ev.kind == 'FEE':
                    cash_bal -= qty
                    standalone_fees += qty
                    if str(ev_meta.get('sub_kind') or '') == 'withholding_tax':
                        withholding_tax += qty
                elif ev.kind == 'BUY':
                    gross = qty * px
                    cash_bal -= gross + fee
                    trade_fees += fee
                    if sym in akey_by_sym:
                        ak = akey_by_sym[sym]
                        share_delta = qty - ((_to_dec(ev.fee) or Decimal(0)) if str(ev.fee_currency or '').upper() == sym else Decimal(0))
                        shares[ak] = max(Decimal(0), shares[ak] + share_delta)
                        day_trades_by_akey[ak].append(('BUY', share_delta, px, fee))
                        if fee > 0:
                            day_trade_ev_keys_by_akey[ak].append(f'ev:{ev.id}')
                elif ev.kind == 'SELL':
                    gross = qty * px
                    cash_bal += gross - fee
                    trade_fees += fee
                    if sym in akey_by_sym:
                        ak = akey_by_sym[sym]
                        shares[ak] = max(Decimal(0), shares[ak] - qty)
                        day_trades_by_akey[ak].append(('SELL', qty, px, fee))
                        if fee > 0:
                            day_trade_ev_keys_by_akey[ak].append(f'ev:{ev.id}')
                elif ev.kind in {'TRANSFER_IN', 'TRANSFER_OUT'}:
                    sign = Decimal(1) if ev.kind == 'TRANSFER_IN' else Decimal(-1)
                    if sym == cur:
                        cash_bal += sign * qty
                        tg = str(ev_meta.get('transfer_group_id') or '').strip()
                        if tg:
                            transfer_groups[tg] += sign * qty
                            transfer_group_meta.setdefault(tg, (ev_dt_bj, sym, ev_fx))
                        else:
                            net_flow += sign * qty
                            if qty != 0:
                                day_external_flows.append({
                                    'occurred_at': ev_dt_bj.isoformat() if ev_dt_bj is not None else None,
                                    't': ev_dt_bj.strftime('%H:%M') if ev_dt_bj is not None else None,
                                    'currency': cur,
                                    'amount': _fmt_dec(sign * qty) or '0',
                                    'kind': ev.kind.lower(),
                                    'symbol': sym,
                                    'source': 'ledger',
                                    **ev_fx,
                                })
                    elif sym in akey_by_sym:
                        ak = akey_by_sym[sym]
                        shares[ak] = max(Decimal(0), shares[ak] + sign * qty)
                        ref_p = day_resolutions[ak].price or prev_resolutions[ak].price or px
                        flow_val = sign * qty * ref_p
                        net_flow += flow_val
                        if flow_val != 0:
                            day_external_flows.append({
                                'occurred_at': ev_dt_bj.isoformat() if ev_dt_bj is not None else None,
                                't': ev_dt_bj.strftime('%H:%M') if ev_dt_bj is not None else None,
                                'currency': cur,
                                'amount': _fmt_dec(flow_val) or '0',
                                'kind': ev.kind.lower(),
                                'symbol': sym,
                                'source': 'ledger',
                                **ev_fx,
                            })

            for tg, rem_amt in transfer_groups.items():
                if abs(rem_amt) > tol:
                    net_flow += rem_amt
                    tg_dt, tg_sym, tg_fx = transfer_group_meta.get(tg, (None, cur, {}))
                    day_external_flows.append({
                        'occurred_at': tg_dt.isoformat() if tg_dt is not None else None,
                        't': tg_dt.strftime('%H:%M') if tg_dt is not None else None,
                        'currency': cur,
                        'amount': _fmt_dec(rem_amt) or '0',
                        'kind': 'transfer_in' if rem_amt > 0 else 'transfer_out',
                        'symbol': tg_sym,
                        'source': 'ledger',
                        **tg_fx,
                    })

            for act in day_actions:
                at = str(act.get('action_type') or '')
                sym = str(act.get('symbol') or '').strip().upper()
                qty = _to_dec(act.get('quantity')) or Decimal(0)
                px = _to_dec(act.get('price')) or Decimal(0)
                amt = _to_dec(act.get('amount'))
                if amt is None:
                    amt = qty * px
                fee = _to_dec(act.get('fee')) or Decimal(0)
                is_transit = str(act.get('settlement_status') or '').lower() == 'in_transit'
                act_src = 'dca' if (act.get('dca_plan_id') or str(act.get('id') or '').startswith('dca:')) else 'position_action'
                act_fx = pnl_calendar._extract_flow_fx_evidence(act, act_src)

                if at == 'buy_external':
                    flow_amt = amt + fee
                    net_flow += flow_amt
                    trade_fees += fee
                    if flow_amt != 0:
                        raw_ts = act.get('deducted_at') or act.get('occurred_at')
                        act_dt = _parse_iso_bj(raw_ts) if isinstance(raw_ts, str) and ('T' in raw_ts or ' ' in raw_ts) else None
                        day_external_flows.append({
                            'occurred_at': act_dt.isoformat() if act_dt is not None else (str(raw_ts) if raw_ts else None),
                            't': act_dt.strftime('%H:%M') if act_dt is not None else None,
                            'currency': cur,
                            'amount': _fmt_dec(flow_amt) or '0',
                            'kind': 'dca_buy' if act_src == 'dca' else 'buy_external',
                            'symbol': sym,
                            'source': act_src,
                            **act_fx,
                        })
                    if is_transit:
                        in_transit_bal += amt
                    elif sym in akey_by_sym:
                        ak = akey_by_sym[sym]
                        shares[ak] = max(Decimal(0), shares[ak] + qty)
                        day_trades_by_akey[ak].append(('BUY', qty, px if px > 0 else (amt / qty if qty > 0 else Decimal(0)), fee))
                        if fee > 0 and act.get('id'):
                            day_trade_ev_keys_by_akey[ak].append(f"pa:{act['id']}")
                elif at == 'buy_cash':
                    cash_bal -= amt + fee
                    trade_fees += fee
                    if is_transit:
                        in_transit_bal += amt
                    elif sym in akey_by_sym:
                        ak = akey_by_sym[sym]
                        shares[ak] = max(Decimal(0), shares[ak] + qty)
                        day_trades_by_akey[ak].append(('BUY', qty, px if px > 0 else (amt / qty if qty > 0 else Decimal(0)), fee))
                        if fee > 0 and act.get('id'):
                            day_trade_ev_keys_by_akey[ak].append(f"pa:{act['id']}")
                elif at == 'sell_withdraw':
                    flow_amt = -max(Decimal(0), amt - fee)
                    net_flow += flow_amt
                    trade_fees += fee
                    if flow_amt != 0:
                        raw_ts = act.get('settled_at') or act.get('occurred_at')
                        act_dt = _parse_iso_bj(raw_ts) if isinstance(raw_ts, str) and ('T' in raw_ts or ' ' in raw_ts) else None
                        day_external_flows.append({
                            'occurred_at': act_dt.isoformat() if act_dt is not None else (str(raw_ts) if raw_ts else None),
                            't': act_dt.strftime('%H:%M') if act_dt is not None else None,
                            'currency': cur,
                            'amount': _fmt_dec(flow_amt) or '0',
                            'kind': 'sell_withdraw',
                            'symbol': sym,
                            'source': act_src,
                            **act_fx,
                        })
                    if sym in akey_by_sym:
                        ak = akey_by_sym[sym]
                        shares[ak] = max(Decimal(0), shares[ak] - qty)
                        day_trades_by_akey[ak].append(('SELL', qty, px if px > 0 else (amt / qty if qty > 0 else Decimal(0)), fee))
                        if fee > 0 and act.get('id'):
                            day_trade_ev_keys_by_akey[ak].append(f"pa:{act['id']}")
                elif at == 'sell_cash':
                    if is_transit:
                        in_transit_bal += max(Decimal(0), amt - fee)
                    else:
                        cash_bal += max(Decimal(0), amt - fee)
                    trade_fees += fee
                    if sym in akey_by_sym:
                        ak = akey_by_sym[sym]
                        shares[ak] = max(Decimal(0), shares[ak] - qty)
                        day_trades_by_akey[ak].append(('SELL', qty, px if px > 0 else (amt / qty if qty > 0 else Decimal(0)), fee))
                        if fee > 0 and act.get('id'):
                            day_trade_ev_keys_by_akey[ak].append(f"pa:{act['id']}")

            day_external_flows.sort(key=lambda f: str(f.get('occurred_at') or ''))

            cash_close = cash_bal
            in_transit_close = in_transit_bal

            # Skip building output docs for pre-window warm-up days (before date_from)
            if cur_day < date_from:
                continue

            # Value every active asset on cur_day
            opening_mkt = Decimal(0)
            closing_mkt = Decimal(0)
            total_price_pnl = Decimal(0)
            asset_docs: list[dict[str, Any]] = []
            covered_count = 0
            closed_count = 0
            missing_count = 0
            any_estimated = False
            any_calendar_degraded = False

            for akey in active_akeys:
                spec = specs[akey]
                res_today = day_resolutions[akey]
                res_prev = prev_resolutions[akey]
                if res_today.calendar_degraded:
                    any_calendar_degraded = True

                if akey in unanchored_manual_akeys:
                    missing_count += 1
                    asset_docs.append({
                        'asset_key': akey,
                        'symbol': spec.symbol,
                        'orig_currency': cur,
                        'asset_type': spec.asset_type,
                        'market': spec.market,
                        'market_symbol': spec.market_symbol,
                        'quantity': None,
                        'quantity_basis': 'manual_snapshot_unanchored',
                        'is_estimated': False,
                        'ref_price': _fmt_dec(res_prev.price),
                        'end_price': _fmt_dec(res_today.price),
                        'pnl': None,
                        'market_value': None,
                        'status': 'missing',
                        'source': res_today.source,
                        'price_basis': res_today.price_basis,
                        'trading_date': res_today.trading_date.isoformat() if res_today.trading_date else None,
                        'available_at': res_today.available_at.isoformat() if res_today.available_at else None,
                        'error': '缺少手填快照日价格/净值证据，无法反推固定份额（禁止按零替代）',
                        'points': [],
                    })
                    continue

                q_open = start_shares.get(akey, Decimal(0))
                q_close = shares.get(akey, Decimal(0))

                # Reference price at start of day (split-adjusted if ex-date)
                ref_px = res_prev.price
                if ref_px is not None and akey in split_factors:
                    ref_px = ref_px / split_factors[akey]
                # If position was opened today (q_open == 0) and no prior close needed, use first trade price as ref
                trades_today = day_trades_by_akey.get(akey, [])
                if q_open <= Decimal('0.00000001') and ref_px is None and trades_today:
                    ref_px = trades_today[0][2]

                end_px = res_today.price

                # Check missing valuation on trading day (NEVER fabricate zero!)
                need_open_px = q_open > Decimal('0.00000001')
                need_close_px = q_close > Decimal('0.00000001')
                if (need_open_px and ref_px is None) or (need_close_px and end_px is None):
                    missing_count += 1
                    asset_docs.append({
                        'asset_key': akey,
                        'symbol': spec.symbol,
                        'orig_currency': cur,
                        'asset_type': spec.asset_type,
                        'market': spec.market,
                        'market_symbol': spec.market_symbol,
                        'quantity': _fmt_dec(q_close),
                        'quantity_basis': 'daily_replay',
                        'is_estimated': False,
                        'ref_price': _fmt_dec(ref_px),
                        'end_price': _fmt_dec(end_px),
                        'pnl': None,
                        'market_value': None,
                        'status': 'missing',
                        'source': res_today.source,
                        'price_basis': res_today.price_basis,
                        'trading_date': res_today.trading_date.isoformat() if res_today.trading_date else None,
                        'available_at': res_today.available_at.isoformat() if res_today.available_at else None,
                        'error': '交易日缺少历史收盘价/净值证据',
                        'points': [],
                    })
                    continue

                if res_today.is_estimated:
                    any_estimated = True

                open_v = (q_open * ref_px) if (need_open_px and ref_px is not None) else Decimal(0)
                close_v = (q_close * end_px) if (need_close_px and end_px is not None) else Decimal(0)
                # Compute asset mark-to-market price PnL excluding principal inflows/outflows (including trade fees!)
                net_trade_cash_for_asset = Decimal(0)
                embedded_fee_for_asset = Decimal(0)
                for t_kind, t_qty, t_px, t_fee in trades_today:
                    if t_fee > 0:
                        embedded_fee_for_asset += t_fee
                    if t_kind == 'BUY':
                        net_trade_cash_for_asset += t_qty * t_px + t_fee
                    else:
                        net_trade_cash_for_asset -= t_qty * t_px - t_fee
                asset_pnl = (close_v - open_v) - net_trade_cash_for_asset

                opening_mkt += open_v
                closing_mkt += close_v
                total_price_pnl += asset_pnl

                if res_today.status == 'closed':
                    closed_count += 1
                    a_status = 'closed'
                else:
                    covered_count += 1
                    a_status = 'ok'

                asset_docs.append({
                    'asset_key': akey,
                    'symbol': spec.symbol,
                    'orig_currency': cur,
                    'asset_type': spec.asset_type,
                    'market': spec.market,
                    'market_symbol': spec.market_symbol,
                    'quantity': _fmt_dec(q_close),
                    'quantity_basis': 'daily_replay',
                    'is_estimated': bool(res_today.is_estimated),
                    'ref_price': _fmt_dec(ref_px),
                    'end_price': _fmt_dec(end_px),
                    'pnl': _fmt_dec(asset_pnl),
                    'market_value': _fmt_dec(close_v),
                    'fee_attribution_version': 1,
                    'fee_basis': 'embedded_trade_fee' if embedded_fee_for_asset > 0 else 'zero_fee',
                    'embedded_cash_fee': _fmt_dec(embedded_fee_for_asset) or '0',
                    'separate_ledger_cash_fee': '0',
                    'fee_evidence_keys': sorted(set(day_trade_ev_keys_by_akey.get(akey, []))),
                    'status': a_status,
                    'source': res_today.source,
                    'price_basis': res_today.price_basis,
                    'price_version': res_today.version,
                    'trading_date': res_today.trading_date.isoformat() if res_today.trading_date else None,
                    'carried_from_date': res_today.carried_from_date.isoformat() if res_today.carried_from_date else None,
                    'available_at': res_today.available_at.isoformat() if res_today.available_at else None,
                    'is_half_day': bool(res_today.is_half_day),
                    'error': None,
                    'points': [],
                })

            cash_conflict = (cash_open < -tol) or (cash_close < -tol)
            fx_meta: dict[str, Any] | None = None
            fx_unavailable = False
            if include_fx_check and cur != 'USD':
                fx_snap, fx_err = pe.get_verified_historical_fx(session, cur_day, allow_fetch=False)
                if fx_snap is not None:
                    fx_meta = {
                        'fx_as_of_date': fx_snap['fx_as_of_date'],
                        'is_estimated': fx_snap['is_estimated'],
                        'estimated_currencies': fx_snap['estimated_currencies'],
                    }
                else:
                    fx_unavailable = True
                    if fx_err and f'{iso}:{fx_err}' not in fx_warnings:
                        fx_warnings.append(f'{iso}:{fx_err}')

            if missing_count > 0:
                doc_status = 'missing'
                opening_total_str = None
                closing_total_str = None
                net_pnl_str = None
                price_pnl_str = None
                unattributed_str = None
            elif cash_conflict:
                doc_status = 'partial'
                opening_total = opening_mkt + cash_open + in_transit_open
                closing_total = closing_mkt + cash_close + in_transit_close
                opening_total_str = _fmt_dec(opening_total)
                closing_total_str = _fmt_dec(closing_total)
                net_pnl_str = None
                price_pnl_str = _fmt_dec(total_price_pnl)
                unattributed_str = None
            else:
                doc_status = 'final'
                opening_total = opening_mkt + cash_open + in_transit_open
                closing_total = closing_mkt + cash_close + in_transit_close
                day_net_pnl = closing_total - opening_total - net_flow
                unattributed = day_net_pnl - (total_price_pnl + dividends - standalone_fees)
                if abs(unattributed) <= Decimal('0.000001'):
                    unattributed = Decimal(0)
                opening_total_str = _fmt_dec(opening_total)
                closing_total_str = _fmt_dec(closing_total)
                net_pnl_str = _fmt_dec(day_net_pnl)
                price_pnl_str = _fmt_dec(total_price_pnl)
                unattributed_str = _fmt_dec(unattributed)

            docs_by_day[iso] = {
                'schema': pnl_calendar.CALENDAR_SCHEMA_VERSION,
                'granularity': GRANULARITY_DAILY_CLOSE,
                'data_source': DATA_SOURCE_DAILY_BACKFILL,
                'fee_attribution_version': 1,
                'calculation_version': CALCULATION_VERSION,
                'ledger_version': ledger_version,
                'input_version': input_version,
                'currency': cur,
                'date': iso,
                'timezone': 'Asia/Shanghai',
                'status': doc_status,
                'is_provisional': False,
                'is_estimated': any_estimated,
                'has_proxy_estimate': False,
                'calendar_degraded': any_calendar_degraded,
                'settlement_allowed': True,
                'cash_conflict': cash_conflict,
                'fx_unavailable': fx_unavailable,
                'fx_meta': fx_meta,
                'opening_total': opening_total_str,
                'closing_total': closing_total_str,
                'opening_market_value': _fmt_dec(opening_mkt) if missing_count == 0 else None,
                'closing_market_value': _fmt_dec(closing_mkt) if missing_count == 0 else None,
                'cash_open': _fmt_dec(cash_open),
                'cash_close': _fmt_dec(cash_close),
                'in_transit_open': _fmt_dec(in_transit_open),
                'in_transit_close': _fmt_dec(in_transit_close),
                'net_flow': _fmt_dec(net_flow),
                'external_flows': day_external_flows,
                'net_pnl': net_pnl_str,
                'pnl': price_pnl_str,
                'unattributed_pnl': unattributed_str,
                'ledger_components': {
                    'trade_fees': _fmt_dec(trade_fees) or '0',
                    'dividends': _fmt_dec(dividends) or '0',
                    'standalone_fees': _fmt_dec(standalone_fees) or '0',
                    'withholding_tax': _fmt_dec(withholding_tax) or '0',
                    'opening_cash': _fmt_dec(opening_cash_today) or '0',
                },
                'total_count': len(asset_docs),
                'covered_count': covered_count,
                'closed_count': closed_count,
                'missing_count': missing_count,
                'assets': asset_docs,
                'points': [],
                'updated_at': db.now().isoformat(),
            }

    return {
        'docs_by_day': docs_by_day,
        'first_verifiable_date': first_verifiable.isoformat(),
        'unrecoverable_openings': unrecoverable,
        'fx_warnings': fx_warnings,
    }


def _explain_overlap_diff(
    iso_day: str,
    old_doc: dict[str, Any],
    trial_doc: dict[str, Any],
    currency: str,
) -> dict[str, Any] | None:
    tol = _currency_tol(currency)
    old_net = _to_dec(old_doc.get('net_pnl'))
    new_net = _to_dec(trial_doc.get('net_pnl'))
    old_gran = str(old_doc.get('granularity') or GRANULARITY_INTRADAY_FINE)
    reasons: list[str] = []

    if old_doc.get('ledger_version') != trial_doc.get('ledger_version'):
        reasons.append('ledger_version_changed')
    if old_doc.get('calculation_version') != trial_doc.get('calculation_version'):
        reasons.append('calculation_version_changed')
    if old_gran != GRANULARITY_DAILY_CLOSE:
        reasons.append('granularity_fine_vs_daily_close')
    if str(old_doc.get('status') or '') != str(trial_doc.get('status') or ''):
        reasons.append('status_changed')

    net_diff: Decimal | None = None
    if old_net is not None and new_net is not None:
        net_diff = new_net - old_net
        if abs(net_diff) > tol:
            reasons.append('close_time_or_valuation_diff')
    elif (old_net is None) != (new_net is None):
        reasons.append('null_vs_value_diff')

    if not reasons:
        return None
    return {
        'date': iso_day,
        'old_granularity': old_gran,
        'old_status': str(old_doc.get('status') or ''),
        'trial_status': str(trial_doc.get('status') or ''),
        'old_net_pnl': _fmt_dec(old_net),
        'trial_net_pnl': _fmt_dec(new_net),
        'net_pnl_diff': _fmt_dec(net_diff),
        'reasons': reasons,
    }


def preview_backfill(
    owner: str,
    *,
    currency: str,
    date_from: date,
    date_to: date,
    include_trial: bool = True,
    force: bool = False,
    allow_overwrite_invalidated_fine: bool = False,
    fetch_prices: bool = True,
) -> dict[str, Any]:
    """Strictly read-only A2 backfill preview: inventory + optional dry-run trial & overlap diff."""
    cur = currency.strip().upper()

    def _run(session) -> dict[str, Any]:
        now_bj_dt = pnl_calendar.bj_now()
        today_bj = pnl_calendar.bj_today()
        if now_bj_dt.date() != today_bj:
            now_bj_dt = datetime.combine(today_bj, now_bj_dt.timetz(), tzinfo=BJ_TZ)
        yesterday_bj = today_bj - timedelta(days=1)

        inv = inspect_backfill_inventory(session, owner, cur, date_from, date_to)
        existing_by_day: dict[str, dict[str, Any] | None] = inv.pop('_existing_by_day', {})
        marks = _active_recalc_marks(session, owner, cur)
        target_evidence_version = compute_target_evidence_version(
            session,
            owner,
            cur,
            date_from,
            date_to,
            existing_by_day=existing_by_day,
            marks=marks,
        )
        draft_clues = _load_matching_draft_clues_readonly(session, owner, cur)

        day_states: dict[str, str] = {}
        for iso_d, state in inv.get('day_states', {}).items():
            try:
                d_obj = date.fromisoformat(iso_d)
            except ValueError:
                d_obj = today_bj
            if d_obj > today_bj:
                day_states[iso_d] = 'future'
            else:
                day_states[iso_d] = state

        # Default selectable backfillable range: affected dates <= yesterday_bj (excludes future & today)
        backfillable_dates = [
            iso_d
            for iso_d in inv.get('affected_dates', [])
            if date.fromisoformat(iso_d) <= yesterday_bj
        ]
        backfillable_from = backfillable_dates[0] if backfillable_dates else None
        backfillable_to = backfillable_dates[-1] if backfillable_dates else None

        checklist_items: list[str] = []
        if inv['unrecoverable_openings']:
            checklist_items.append('存在早于首个可核验基线的日期，请核对更早期的期初账单或持仓凭证。')
        if inv['counts'].get('conflict', 0) > 0:
            checklist_items.append('存在现金或结算冲突日，请先核对对应日期的入金/出金及成交流水。')
        if inv['counts'].get('stale', 0) > 0 or inv['recalc_marks']:
            checklist_items.append('存在账本、手填或价格版本滞后标记，需通过试算确认后重算或回填。')
        if inv['counts'].get('missing', 0) > 0 and not inv['recalc_marks']:
            checklist_items.append('存在缺失日结记录，可先执行本地试算确认是否缺历史行情或需核对持仓凭证。')
        if draft_clues:
            checklist_items.append(f'检测到 {len(draft_clues)} 份待核对导入草稿，可前往导入核对台确认是否需要入账（仅供参考）。')

        trial_summary: dict[str, Any] | None = None
        overlap_diffs: list[dict[str, Any]] = []
        fx_warnings: list[str] = []
        all_problem_days: list[dict[str, Any]] = []

        if include_trial:
            replay = replay_daily_close_range(
                session,
                owner,
                cur,
                date_from,
                date_to,
                input_version=inv['input_version'],
                ledger_version=inv['ledger_version'],
            )
            docs_by_day = replay['docs_by_day']
            fx_warnings = replay['fx_warnings']
            trial_final = sum(1 for d in docs_by_day.values() if d.get('status') == 'final')
            trial_missing = sum(1 for d in docs_by_day.values() if d.get('status') == 'missing')
            trial_partial = sum(1 for d in docs_by_day.values() if d.get('status') == 'partial')

            for d_obj in _date_list(date_from, date_to):
                iso_day = d_obj.isoformat()
                if d_obj > today_bj:
                    continue
                d_phase = 'today' if d_obj == today_bj else 'historical'
                t_doc = docs_by_day.get(iso_day)
                if t_doc is None:
                    if day_states.get(iso_day) == 'unrecoverable':
                        all_problem_days.append({
                            'date': iso_day,
                            'day_phase': d_phase,
                            'status': 'unrecoverable',
                            'issue_type': 'unrecoverable_opening',
                            'missing_symbols': [],
                            'can_backfill': False,
                            'reasons': ['missing_opening_before_first_anchor'],
                        })
                    continue

                t_status = str(t_doc.get('status') or '')
                t_missing_syms = sorted({
                    str(a.get('symbol') or a.get('asset_key') or '')
                    for a in (t_doc.get('assets') or [])
                    if isinstance(a, dict) and str(a.get('status') or '').lower() == 'missing'
                    and str(a.get('symbol') or a.get('asset_key') or '')
                })
                if t_status == 'missing' or int(t_doc.get('missing_count') or 0) > 0:
                    all_problem_days.append({
                        'date': iso_day,
                        'day_phase': d_phase,
                        'status': t_status or 'missing',
                        'issue_type': 'missing_price',
                        'missing_symbols': t_missing_syms,
                        'can_backfill': bool(fetch_prices and d_obj <= yesterday_bj),
                        'reasons': ['missing_valuation'],
                    })
                elif t_doc.get('cash_conflict') or t_status == 'partial':
                    all_problem_days.append({
                        'date': iso_day,
                        'day_phase': d_phase,
                        'status': t_status or 'partial',
                        'issue_type': 'cash_conflict' if t_doc.get('cash_conflict') else 'partial_valuation',
                        'missing_symbols': t_missing_syms,
                        'can_backfill': False,
                        'reasons': ['cash_conflict'] if t_doc.get('cash_conflict') else ['partial_valuation'],
                    })

            for iso_day, t_doc in sorted(docs_by_day.items()):
                old_doc = existing_by_day.get(iso_day)
                if isinstance(old_doc, dict):
                    diff = _explain_overlap_diff(iso_day, old_doc, t_doc, cur)
                    if diff is not None:
                        overlap_diffs.append(diff)

            trial_summary = {
                'computed_days': len(docs_by_day),
                'final_days': trial_final,
                'partial_days': trial_partial,
                'missing_price_days': trial_missing,
                'overlap_diff_count': len(overlap_diffs),
            }

        confirmation_token = (
            compute_backfill_confirmation_token(
                owner=owner,
                currency=cur,
                date_from=date_from,
                date_to=date_to,
                input_version=inv['input_version'],
                target_evidence_version=target_evidence_version,
                force=bool(force),
                allow_overwrite_invalidated_fine=bool(allow_overwrite_invalidated_fine),
                fetch_prices=bool(fetch_prices),
            )
            if include_trial
            else None
        )

        total_problems = len(all_problem_days)
        return {
            'dry_run': True,
            'portfolio': 'all',
            'currency': cur,
            'from': date_from.isoformat(),
            'to': date_to.isoformat(),
            'as_of_bj': now_bj_dt.isoformat(),
            'today_bj': today_bj.isoformat(),
            'force': bool(force),
            'allow_overwrite_invalidated_fine': bool(allow_overwrite_invalidated_fine),
            'fetch_prices': bool(fetch_prices),
            'input_version': inv['input_version'],
            'target_evidence_version': target_evidence_version,
            'confirmation_token': confirmation_token,
            'ledger_version': inv['ledger_version'],
            'calculation_version': inv['calculation_version'],
            'first_verifiable_date': inv['first_verifiable_date'],
            'unrecoverable_openings': inv['unrecoverable_openings'],
            'counts': inv['counts'],
            'affected_days': inv['affected_days'],
            'invalidated_months': inv['invalidated_months'],
            'recalc_marks': inv['recalc_marks'],
            'day_states': day_states,
            'draft_clues': draft_clues,
            'checklist_items': checklist_items,
            'trial_summary': trial_summary,
            'trial_problem_days': all_problem_days[:TRIAL_PROBLEM_DAYS_LIMIT],
            'trial_problem_days_total': total_problems,
            'trial_problem_days_truncated': total_problems > TRIAL_PROBLEM_DAYS_LIMIT,
            'backfillable_from': backfillable_from,
            'backfillable_to': backfillable_to,
            'backfillable_days': len(backfillable_dates),
            'overlap_diffs': overlap_diffs[:60],
            'fx_warnings': fx_warnings[:30],
        }

    return run_readonly_analytics_session(owner, _run)


def _list_existing_calendar_days(session, owner: str, currency: str) -> set[date]:
    """Return all existing calendar dates for `(owner, currency)` across legacy `settings` and v3 `daily_pnl`."""
    cur = currency.strip().upper()
    days: set[date] = set()
    prefix = f'{pnl_calendar.CAL_PREFIX}:{owner}:{cur}:'
    for key in session.scalars(
        select(db.Setting.key).where(db.Setting.key.startswith(prefix, autoescape=True))
    ).all():
        day_str = str(key)[len(prefix):]
        try:
            days.add(date.fromisoformat(day_str))
        except ValueError:
            continue
    if _table_exists_readonly(session, DailyPnlRow.__tablename__):
        for (d_obj,) in session.execute(
            select(DailyPnlRow.trading_date).where(
                DailyPnlRow.owner_id == owner,
                DailyPnlRow.currency == cur,
            )
        ).all():
            if isinstance(d_obj, date):
                days.add(d_obj)
    return days


def advance_recalc_marks_after_write(
    session,
    owner: str,
    currency: str,
    clean_written_days: set[date],
    *,
    skipped_needs_explicit_recalc: bool = False,
) -> None:
    """Advance or resolve active recalc marks without clearing un-recalculated trailing calendar days."""
    if not clean_written_days:
        return
    cur = currency.strip().upper()
    marks = _active_recalc_marks(session, owner, cur)
    if not marks:
        return
    existing_cal_days = _list_existing_calendar_days(session, owner, cur)
    max_clean_written = max(clean_written_days)
    for m in marks:
        if m.currency != cur:
            # Single-currency backfill/refresh must never clear a wildcard '*' mark
            continue
        remaining_stale = sorted(
            d
            for d in existing_cal_days
            if d >= m.earliest_affected_date and d not in clean_written_days
        )
        if remaining_stale:
            next_earliest = remaining_stale[0]
            if next_earliest > m.earliest_affected_date:
                m.earliest_affected_date = next_earliest
                m.invalidated_summaries = _affected_months_and_weeks(
                    next_earliest, max(next_earliest, remaining_stale[-1])
                )
        elif not skipped_needs_explicit_recalc and max_clean_written >= m.earliest_affected_date:
            m.resolved_at = db.now()


def commit_backfill_shard(
    session,
    owner: str,
    currency: str,
    docs_by_day: dict[str, dict[str, Any]],
    *,
    force: bool = False,
    allow_overwrite_invalidated_fine: bool = False,
    expected_input_version: str | None = None,
    expected_target_evidence_version: str | None = None,
    evidence_date_from: date | None = None,
    evidence_date_to: date | None = None,
    price_bar_writes: list[Any] | None = None,
) -> dict[str, Any]:
    """Commit a daily-close shard inside the shared `meta_setting_key(owner)` transaction advisory lock.

    Re-checks full `input_version` (ledger + manual digest + calculation_version) inside the lock
    against both `expected_input_version` and every doc in `docs_by_day` (even when `force=True`)
    and verifies target evidence versions when provided before persisting any price bars or calendar docs,
    protects valid fine settlements, skips identical inputs, preserves full superseded fine evidence
    across subsequent force backfills, and advances/resolves recalc marks only as trailing stale days
    are actually recalculated.
    """
    cur = currency.strip().upper()
    lock_key = pnl_calendar.meta_setting_key(owner)
    acquired = session.scalar(
        text('SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))'),
        {'key': lock_key},
    )
    if not acquired:
        return {
            'ok': False,
            'lock_conflict': True,
            'input_version_changed': False,
            'target_evidence_changed': False,
            'written': 0,
            'written_clean': 0,
            'written_conflict': 0,
            'written_incomplete': 0,
            'skipped_same_input': 0,
            'skipped_fine_protected': 0,
            'skipped_needs_explicit_recalc': 0,
        }

    acquire_owner_input_lock(session, owner)
    cur_iv, cur_lv, _mr = compute_owner_input_version(session, owner)
    if expected_input_version is not None and cur_iv != expected_input_version:
        return {
            'ok': False,
            'lock_conflict': False,
            'input_version_changed': True,
            'target_evidence_changed': False,
            'current_input_version': cur_iv,
            'written': 0,
            'written_clean': 0,
            'written_conflict': 0,
            'written_incomplete': 0,
            'skipped_same_input': 0,
            'skipped_fine_protected': 0,
            'skipped_needs_explicit_recalc': 0,
        }

    # Verify every doc's `input_version` inside the lock (cannot be bypassed by `force=True`)!
    for _iso_day, doc in docs_by_day.items():
        doc_iv = doc.get('input_version') if isinstance(doc, dict) else None
        if doc_iv is None or str(doc_iv).strip() != cur_iv:
            return {
                'ok': False,
                'lock_conflict': False,
                'input_version_changed': True,
                'target_evidence_changed': False,
                'current_input_version': cur_iv,
                'written': 0,
                'written_clean': 0,
                'written_conflict': 0,
                'written_incomplete': 0,
                'skipped_same_input': 0,
                'skipped_fine_protected': 0,
                'skipped_needs_explicit_recalc': 0,
            }

    if expected_target_evidence_version is not None and evidence_date_from is not None and evidence_date_to is not None:
        cur_tev = compute_target_evidence_version(session, owner, cur, evidence_date_from, evidence_date_to)
        if cur_tev != expected_target_evidence_version:
            return {
                'ok': False,
                'lock_conflict': False,
                'input_version_changed': False,
                'target_evidence_changed': True,
                'current_target_evidence_version': cur_tev,
                'written': 0,
                'written_clean': 0,
                'written_conflict': 0,
                'written_incomplete': 0,
                'skipped_same_input': 0,
                'skipped_fine_protected': 0,
                'skipped_needs_explicit_recalc': 0,
            }

    if price_bar_writes:
        pe.persist_price_bars(session, price_bar_writes)

    marks = _active_recalc_marks(session, owner, cur)
    earliest_mark_date = min((m.earliest_affected_date for m in marks), default=None)

    to_write: list[tuple[str, str, dict[str, Any]]] = []
    skipped_same_input = 0
    skipped_fine_protected = 0
    skipped_needs_explicit_recalc = 0

    for iso_day in sorted(docs_by_day.keys()):
        new_doc = dict(docs_by_day[iso_day])
        day_obj = date.fromisoformat(iso_day)
        skey = pnl_calendar.day_setting_key(owner, cur, iso_day)
        existing_row = session.get(db.Setting, skey)
        old_doc = dict(existing_row.value) if (existing_row and isinstance(existing_row.value, dict)) else None

        if old_doc is not None:
            old_valid = _is_valid_versioned_doc(
                old_doc, day_obj=day_obj, cur_lv=cur_lv, earliest_mark_date=earliest_mark_date
            )
            old_is_fine = _is_fine_settlement_doc(old_doc)

            # 1. Daily close NEVER overwrites a valid fine/intraday settlement!
            if old_is_fine and old_valid:
                skipped_fine_protected += 1
                continue

            # 2. Invalidated old fine settlement requires explicit consent and retains COMPLETE prior evidence
            if old_is_fine and not old_valid:
                if not allow_overwrite_invalidated_fine:
                    skipped_needs_explicit_recalc += 1
                    continue
                prior_fine_doc = {
                    k: copy.deepcopy(v) for k, v in old_doc.items() if k != 'superseded_fine_evidence'
                }
                new_doc['superseded_fine_evidence'] = {
                    **prior_fine_doc,
                    'superseded_at': db.now().isoformat(),
                    'status': old_doc.get('status'),
                    'ledger_version': old_doc.get('ledger_version'),
                    'calculation_version': old_doc.get('calculation_version'),
                    'opening_total': old_doc.get('opening_total'),
                    'closing_total': old_doc.get('closing_total'),
                    'net_pnl': old_doc.get('net_pnl'),
                    'updated_at': old_doc.get('updated_at'),
                }
            elif (
                not old_is_fine
                and isinstance(old_doc.get('superseded_fine_evidence'), dict)
                and 'superseded_fine_evidence' not in new_doc
            ):
                # Preserve previously archived fine evidence across subsequent normal/force daily backfills
                new_doc['superseded_fine_evidence'] = copy.deepcopy(old_doc['superseded_fine_evidence'])

            # 3. Same input & valid daily record -> idempotent skip unless force=True
            if (
                not force
                and old_valid
                and old_doc.get('input_version') == new_doc.get('input_version')
                and int(old_doc.get('missing_count') or 0) == 0
                and int(new_doc.get('missing_count') or 0) == 0
                and str(old_doc.get('status') or '') == str(new_doc.get('status') or '')
            ):
                skipped_same_input += 1
                continue

            # 4. Never downgrade a complete record with a worse missing record unless forced or old was invalid
            if old_valid and int(old_doc.get('missing_count') or 0) == 0 and int(new_doc.get('missing_count') or 0) > 0 and not force:
                skipped_same_input += 1
                continue

        to_write.append((cur, iso_day, new_doc))

    written_count = 0
    if to_write:
        res = pnl_calendar.write_daily_pnl_backfill_shard(session, owner, to_write)
        written_count = int(res.get('written') or 0)

    # Advance or resolve recalc marks strictly without clearing un-recalculated trailing days
    clean_written_days: set[date] = set()
    written_conflict = 0
    written_incomplete = 0
    if written_count > 0:
        for _c, iso_day, ndoc in to_write:
            st = str(ndoc.get('status') or '').strip().lower()
            is_conflict = bool(ndoc.get('cash_conflict')) or (ndoc.get('settlement_allowed') is False)
            is_clean = st in {'final', 'closed'} and int(ndoc.get('missing_count') or 0) == 0 and not is_conflict
            if is_clean:
                clean_written_days.add(date.fromisoformat(iso_day))
            elif is_conflict:
                written_conflict += 1
            else:
                written_incomplete += 1
        advance_recalc_marks_after_write(
            session,
            owner,
            cur,
            clean_written_days,
            skipped_needs_explicit_recalc=bool(skipped_needs_explicit_recalc),
        )

    next_target_evidence_version: str | None = None
    if expected_target_evidence_version is not None and evidence_date_from is not None and evidence_date_to is not None:
        session.flush()
        next_target_evidence_version = compute_target_evidence_version(
            session, owner, cur, evidence_date_from, evidence_date_to
        )

    return {
        'ok': True,
        'lock_conflict': False,
        'input_version_changed': False,
        'target_evidence_changed': False,
        'next_target_evidence_version': next_target_evidence_version,
        'written': written_count,
        'written_clean': len(clean_written_days),
        'written_conflict': written_conflict,
        'written_incomplete': written_incomplete,
        'skipped_same_input': skipped_same_input,
        'skipped_fine_protected': skipped_fine_protected,
        'skipped_needs_explicit_recalc': skipped_needs_explicit_recalc,
    }
