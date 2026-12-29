"""8B-Lite read-only monthly highlights service (`GET /api/agent/reviews/monthly-highlights`).

Implements:
- Lightweight internal `ReviewTradeFact` collecting from `Event`, `pos_actions`, and `dca_execs`
  (deduped by `action_id`; excludes unexecuted/skipped, reverted, baseline; in-transit NOT replayed).
- Batch join to `ImportCommitItem -> ImportSourceRow` preserving `fee_missing` (never coercing to 0)
  and `time_precision` / `has_explicit_tz` / `occurred_at_utc`.
- 4-tier degradation selection (max 8 + `total_trades`), independent of `attribution` availability.
- Per-trade +7/+30 trading-day close-to-close replay via `behavior.compute_single_trade_replay`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import and_, exists, or_, select

from .. import db, pnl_calendar
from ..analytics import behavior as behavior_mod
from ..analytics import lookthrough as lt_mod
from ..analytics import performance as perf_mod
from ..analytics import price_evidence as pe
from ..analytics import queries as queries_mod
from ..analytics import snapshot as snap_mod
from ..analytics import symbol_mapping as sm
from ..ingestion.models import ImportCommitGroup, ImportCommitItem, ImportSourceRow
from ..news_desk import require_active_owner
from ..position_events import load_dca_execs, load_position_actions
from ..research_profiles import get_profile_sec_binding, get_profile_standard_exposures

BJ_TZ = ZoneInfo('Asia/Shanghai')
MAX_HIGHLIGHTS = 8
_REPLAY_HORIZONS: tuple[int, int] = (7, 30)
_NON_EXECUTED_STATUSES = frozenset({
    'pending', 'skipped', 'awaiting_nav', 'failed', 'cancelled', 'canceled', 'reverted',
})


def _d(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool) or raw == '':
        return None
    try:
        v = Decimal(str(raw).strip())
    except Exception:
        return None
    return v if v.is_finite() else None


def _fmt_dec(val: Decimal | None) -> str | None:
    if val is None:
        return None
    s = format(val.normalize(), 'f')
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return '0' if s in {'', '-0'} else s


def _parse_iso_dt_with_precision(raw: Any) -> tuple[datetime | None, datetime | None, str]:
    """Return (dt_utc, dt_bj, precision) without fabricating timezone or precision."""
    if raw is None or raw == '':
        return None, None, 'unknown'
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return None, None, 'unknown'
        return raw.astimezone(timezone.utc), raw.astimezone(BJ_TZ), 'datetime'
    if isinstance(raw, date):
        dt_bj = datetime(raw.year, raw.month, raw.day, 0, 0, 0, tzinfo=BJ_TZ)
        return None, dt_bj, 'date'
    text = str(raw).strip()
    if not text:
        return None, None, 'unknown'
    if len(text) == 10 and text[4] == '-' and text[7] == '-':
        try:
            d_only = date.fromisoformat(text)
            dt_bj = datetime(d_only.year, d_only.month, d_only.day, 0, 0, 0, tzinfo=BJ_TZ)
            return None, dt_bj, 'date'
        except ValueError:
            return None, None, 'unknown'
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None, None, 'unknown'
    if parsed.tzinfo is None:
        return None, None, 'unknown'
    return parsed.astimezone(timezone.utc), parsed.astimezone(BJ_TZ), 'datetime'


def _normalize_action(raw: str) -> str:
    k = str(raw or '').strip().lower()
    if k in {'buy', 'buy_external', 'buy_cash'}:
        return 'buy'
    if k in {'sell', 'sell_cash', 'sell_withdraw'}:
        return 'sell'
    if k in {'baseline', 'baseline_correction'}:
        return 'baseline'
    return k


@dataclass
class ReviewTradeFact:
    trade_id: str
    source_kind: str  # ledger | position_action | record_only | dca
    action: str       # buy | sell
    symbol: str
    market: str
    market_symbol: str
    currency: str
    occurred_at_utc: datetime | None
    occurred_at_bj: datetime | None
    occurred_date_bj: date | None
    time_precision: str  # datetime | date | unknown
    quantity: Decimal | None
    price: Decimal | None
    notional: Decimal | None
    fee: Decimal | None
    fee_currency: str | None
    fee_missing: bool
    batch_id: str | None = None
    commit_group_id: str | None = None
    source_id: str | None = None
    from_focus_import: bool = False
    account_id: str | None = None
    legacy_bar_symbols: tuple[str, ...] = ()
    selection_tier: int = 4
    selection_reasons: list[str] = field(default_factory=list)


def _batch_load_lineage(
    session,
    owner: str,
    target_ids: set[str],
) -> dict[str, tuple[ImportCommitItem, ImportSourceRow | None]]:
    """Batch-load `ImportCommitItem -> ImportSourceRow` by owner and target_id."""
    if not target_ids:
        return {}
    commit_items = list(
        session.scalars(
            select(ImportCommitItem).where(
                ImportCommitItem.owner_id == owner,
                ImportCommitItem.target_id.in_(sorted(target_ids)),
                ImportCommitItem.target_kind.in_(['event', 'pos_action', 'record_only']),
            )
        )
    )
    if not commit_items:
        return {}
    sr_ids = {ci.source_row_id for ci in commit_items if ci.source_row_id}
    sr_by_id: dict[str, ImportSourceRow] = {}
    if sr_ids:
        for sr in session.scalars(
            select(ImportSourceRow).where(
                ImportSourceRow.owner_id == owner,
                ImportSourceRow.id.in_(sorted(sr_ids)),
            )
        ):
            sr_by_id[sr.id] = sr
    out: dict[str, tuple[ImportCommitItem, ImportSourceRow | None]] = {}
    for ci in commit_items:
        sr = sr_by_id.get(ci.source_row_id) if ci.source_row_id else None
        out[ci.target_id] = (ci, sr)
    return out


def _apply_source_row_fidelity(
    *,
    sr: ImportSourceRow | None,
    raw_fee: Any,
    explicit_fee_missing: bool = False,
    fallback_dt_utc: datetime | None,
    fallback_dt_bj: datetime | None,
    fallback_precision: str,
) -> tuple[Decimal | None, bool, datetime | None, datetime | None, str]:
    """Preserve exact fee_missing and time_precision from ImportSourceRow without coercing missing to 0."""
    if sr is not None:
        if bool(sr.fee_missing) or explicit_fee_missing:
            fee_val = None
            fee_missing = True
        else:
            fee_val = _d(raw_fee)
            fee_missing = fee_val is None

        sr_prec = str(sr.time_precision or 'unknown').strip().lower()
        if sr_prec not in {'datetime', 'date', 'unknown'}:
            sr_prec = 'unknown'
        # Verify timezone basis & DST cleanliness on ImportSourceRow
        fs = sr.field_sources if isinstance(sr.field_sources, dict) else {}
        has_trusted_tz = bool(
            sr.has_explicit_tz
            or fs.get('occurred_at') in {'explicit_tz', 'manual', 'confirmed_tz', 'raw'}
        )
        if sr.dst_issue:
            sr_prec = 'unknown'
        if sr_prec == 'datetime' and sr.occurred_at_utc is not None and has_trusted_tz:
            dt_u = sr.occurred_at_utc.astimezone(timezone.utc)
            dt_b = dt_u.astimezone(BJ_TZ)
            return fee_val, fee_missing, dt_u, dt_b, 'datetime'
        if sr_prec == 'date':
            if sr.occurred_at_utc is not None:
                dt_b = sr.occurred_at_utc.astimezone(BJ_TZ)
                return fee_val, fee_missing, None, dt_b, 'date'
            return fee_val, fee_missing, None, fallback_dt_bj, 'date'
        return fee_val, fee_missing, None, fallback_dt_bj, 'unknown'

    # No ImportSourceRow: respect explicit fee_missing=True even if raw_fee is 0!
    if explicit_fee_missing or raw_fee is None or raw_fee == '':
        return None, True, fallback_dt_utc, fallback_dt_bj, fallback_precision
    parsed_fee = _d(raw_fee)
    return parsed_fee, parsed_fee is None, fallback_dt_utc, fallback_dt_bj, fallback_precision


def _collect_review_trade_facts(
    session,
    *,
    owner: str,
    date_from: date,
    date_to: date,
    currency: str,
    focus_group_id: str | None,
    focus_batch_id: str | None,
) -> tuple[list[ReviewTradeFact], int]:
    """Collect window `ReviewTradeFact` list from Event, pos_actions, and deduped dca_execs."""
    cur = currency.strip().upper()
    accounts = {
        a.id: a
        for a in session.scalars(select(db.Account).where(db.Account.owner_id == owner)).all()
    }
    mapping_index = sm.load_owner_symbol_mapping_index(session, owner)

    # Resolve focus group's linked batch_id (owner-scoped!)
    focus_group_batch_id: str | None = None
    if focus_group_id:
        grp = session.scalar(
            select(ImportCommitGroup).where(
                ImportCommitGroup.id == focus_group_id,
                ImportCommitGroup.owner_id == owner,
            )
        )
        if grp is not None and grp.batch_id:
            focus_group_batch_id = grp.batch_id

    # Filter Events by window (+/- 1 day buffer for TZ) & valid kinds BEFORE batch-loading lineage!
    win_ev_start = datetime(date_from.year, date_from.month, date_from.day, 0, 0, 0, tzinfo=BJ_TZ).astimezone(timezone.utc) - timedelta(days=1)
    win_ev_end = datetime(date_to.year, date_to.month, date_to.day, 23, 59, 59, tzinfo=BJ_TZ).astimezone(timezone.utc) + timedelta(days=1)
    ev_rows = list(
        session.scalars(
            select(db.Event)
            .where(
                db.Event.owner_id == owner,
                db.Event.currency == cur,
                db.Event.active == 1,
                db.Event.occurred_at >= win_ev_start,
                db.Event.occurred_at <= win_ev_end,
            )
            .order_by(db.Event.occurred_at.asc(), db.Event.id.asc())
        )
    )
    pa_rows = load_position_actions(session, owner)
    dca_execs = load_dca_execs(session, owner)

    # Pre-filter window & valid kinds so lineage IN (...) only queries relevant in-window rows
    valid_ev_rows: list[db.Event] = []
    for ev in ev_rows:
        act = _normalize_action(ev.kind)
        sym = str(ev.symbol or '').strip().upper()
        if act in {'buy', 'sell'} and sym and sym != cur:
            valid_ev_rows.append(ev)

    seen_action_ids: set[str] = set()
    valid_pa_rows: list[tuple[int, dict[str, Any], str, bool]] = []
    for idx, act_row in enumerate(pa_rows):
        aid = str(act_row.get('id') or '').strip()
        if aid:
            seen_action_ids.add(aid)
        if str(act_row.get('currency') or '').strip().upper() != cur:
            continue
        if act_row.get('reverted'):
            continue
        norm_act = _normalize_action(str(act_row.get('action_type') or act_row.get('kind') or ''))
        if norm_act not in {'buy', 'sell'}:
            continue
        raw_st = str(act_row.get('status') or '').strip().lower()
        if raw_st in _NON_EXECUTED_STATUSES:
            continue
        sym = str(act_row.get('symbol') or '').strip().upper()
        if not sym or sym == cur:
            continue
        raw_dt_for_win = act_row.get('occurred_at') or act_row.get('created_at')
        _, pre_dt_b, _ = _parse_iso_dt_with_precision(raw_dt_for_win)
        if pre_dt_b is not None:
            pre_d = pre_dt_b.date()
            if pre_d < date_from - timedelta(days=1) or pre_d > date_to + timedelta(days=1):
                continue
        is_in_transit = str(act_row.get('settlement_status') or '').strip().lower() == 'in_transit'
        valid_pa_rows.append((idx, act_row, norm_act, is_in_transit))

    candidate_ids: set[str] = {ev.id for ev in valid_ev_rows if ev.id}
    for _idx, act_row, _na, _it in valid_pa_rows:
        aid = str(act_row.get('id') or '').strip()
        if aid:
            candidate_ids.add(aid)
    lineage_map = _batch_load_lineage(session, owner, candidate_ids)

    facts: list[ReviewTradeFact] = []
    excluded_in_transit = 0

    # 1. Ledger & record_only Events
    for ev in valid_ev_rows:
        act = _normalize_action(ev.kind)
        sym = str(ev.symbol or '').strip().upper()
        ev_meta = ev.evidence if isinstance(ev.evidence, dict) else {}
        ci_sr = lineage_map.get(ev.id)
        ci = ci_sr[0] if ci_sr else None
        sr = ci_sr[1] if ci_sr else None

        # Legacy Event without ImportSourceRow: NEVER upgrade 'unknown' solely via has_explicit_tz!
        raw_dt_u, raw_dt_b, _ = _parse_iso_dt_with_precision(ev.occurred_at)
        ev_prec = str(ev_meta.get('time_precision') or '').strip().lower()
        if ev_prec not in {'datetime', 'date', 'unknown'}:
            ev_prec = 'unknown'

        fee_val, fee_missing, dt_u, dt_b, prec = _apply_source_row_fidelity(
            sr=sr,
            raw_fee=ev.fee,
            explicit_fee_missing=bool(ev_meta.get('fee_missing') is True),
            fallback_dt_utc=raw_dt_u if ev_prec == 'datetime' else None,
            fallback_dt_bj=raw_dt_b,
            fallback_precision=ev_prec,
        )
        d_bj = dt_b.date() if dt_b is not None else None
        if d_bj is None or not (date_from <= d_bj <= date_to):
            continue

        acct = accounts.get(ev.account_id)
        plat = str(acct.platform or '').upper() if acct else ''
        atype_hint = 'crypto' if (plat in {'OKX', 'BINANCE'} or cur in {'USDT', 'USDC'}) else (
            'fund' if plat in {'ALIPAY', '支付宝', '天天基金'} else 'stock'
        )
        rmap = mapping_index.resolve(
            account_id=ev.account_id,
            raw_symbol=sym,
            currency=cur,
            asset_type_hint=atype_hint,
        )
        mkt = rmap.market
        msym = rmap.provider_symbol or ''

        qty = _d(ev.quantity)
        px = _d(ev.price)
        notional = (qty * px) if (qty is not None and px is not None and qty > 0 and px > 0) else None
        fee_cur = str(ev.fee_currency or cur).strip().upper() if not fee_missing else None
        src_kind = 'record_only' if ev_meta.get('record_only') else 'ledger'

        cg_id = ci.commit_group_id if ci is not None else None
        src_id = sr.source_id if sr is not None else None
        from_focus = False
        if focus_group_id:
            from_focus = bool(
                cg_id == focus_group_id
                or (focus_group_batch_id is not None and ev.batch_id == focus_group_batch_id)
            )
        elif focus_batch_id:
            from_focus = bool(ev.batch_id == focus_batch_id)

        facts.append(
            ReviewTradeFact(
                trade_id=f'ev:{ev.id}',
                source_kind=src_kind,
                action=act,
                symbol=sym,
                market=mkt,
                market_symbol=msym,
                currency=cur,
                occurred_at_utc=dt_u,
                occurred_at_bj=dt_b,
                occurred_date_bj=d_bj,
                time_precision=prec,
                quantity=qty,
                price=px,
                notional=notional,
                fee=fee_val,
                fee_currency=fee_cur,
                fee_missing=fee_missing,
                batch_id=ev.batch_id,
                commit_group_id=cg_id,
                source_id=src_id,
                from_focus_import=from_focus,
                account_id=ev.account_id,
                legacy_bar_symbols=rmap.legacy_bar_symbols,
            )
        )

    # 2. Position actions (`pos_actions:{owner}`), tracking action_id for DCA dedup
    dca_by_action_id = {
        str(de.get('action_id') or '').strip(): de
        for de in dca_execs
        if str(de.get('action_id') or '').strip()
    }
    for idx, act_row, norm_act, is_in_transit in valid_pa_rows:
        aid = str(act_row.get('id') or '').strip()
        sym = str(act_row.get('symbol') or '').strip().upper()
        ci_sr = lineage_map.get(aid) if aid else None
        ci = ci_sr[0] if ci_sr else None
        sr = ci_sr[1] if ci_sr else None

        # Do NOT treat `created_at` as a trusted trade timestamp!
        if act_row.get('occurred_at'):
            raw_dt_u, raw_dt_b, raw_prec = _parse_iso_dt_with_precision(act_row.get('occurred_at'))
        else:
            _, raw_dt_b, _ = _parse_iso_dt_with_precision(act_row.get('created_at'))
            raw_dt_u, raw_prec = None, 'unknown'
        if act_row.get('is_estimated_fill'):
            raw_prec = 'unknown'
            raw_dt_u = None

        fee_val, fee_missing, dt_u, dt_b, prec = _apply_source_row_fidelity(
            sr=sr,
            raw_fee=act_row.get('fee'),
            explicit_fee_missing=bool(act_row.get('fee_missing') is True),
            fallback_dt_utc=raw_dt_u,
            fallback_dt_bj=raw_dt_b,
            fallback_precision=raw_prec,
        )
        d_bj = dt_b.date() if dt_b is not None else None
        if d_bj is None or not (date_from <= d_bj <= date_to):
            continue

        if is_in_transit:
            excluded_in_transit += 1
            continue

        linked_dca = dca_by_action_id.get(aid) if aid else None
        is_dca = bool(linked_dca is not None or act_row.get('dca_plan_id'))
        src_kind = 'record_only' if act_row.get('record_only') else ('dca' if is_dca else 'position_action')

        atype = str(act_row.get('asset_type') or 'stock').lower()
        pa_acct_id = str(act_row.get('account_id') or '').strip() or None
        rmap_pa = mapping_index.resolve(
            account_id=pa_acct_id,
            raw_symbol=sym,
            currency=cur,
            market_hint=act_row.get('market'),
            asset_type_hint=atype,
            explicit_market_symbol=act_row.get('market_symbol'),
        )
        mkt = rmap_pa.market
        msym = rmap_pa.provider_symbol or ''

        qty = _d(act_row.get('quantity'))
        px = _d(act_row.get('price'))
        amt = _d(act_row.get('amount'))
        if (px is None or px <= 0) and qty is not None and qty > 0 and amt is not None and amt > 0:
            px = amt / qty
        notional = amt if (amt is not None and amt > 0) else (
            (qty * px) if (qty is not None and px is not None and qty > 0 and px > 0) else None
        )
        fee_cur = str(act_row.get('fee_currency') or cur).strip().upper() if not fee_missing else None

        cg_id = ci.commit_group_id if ci is not None else None
        src_id = sr.source_id if sr is not None else None
        pa_batch_id = str(act_row.get('source_batch_id') or act_row.get('batch_id') or '').strip() or None
        from_focus = False
        if focus_group_id:
            from_focus = bool(
                cg_id == focus_group_id
                or (focus_group_batch_id is not None and pa_batch_id == focus_group_batch_id)
            )
        elif focus_batch_id:
            from_focus = bool(pa_batch_id == focus_batch_id)

        facts.append(
            ReviewTradeFact(
                trade_id=f'pa:{aid or idx}',
                source_kind=src_kind,
                action=norm_act,
                symbol=sym,
                market=mkt,
                market_symbol=msym,
                currency=cur,
                occurred_at_utc=dt_u,
                occurred_at_bj=dt_b,
                occurred_date_bj=d_bj,
                time_precision=prec,
                quantity=qty,
                price=px,
                notional=notional,
                fee=fee_val,
                fee_currency=fee_cur,
                fee_missing=fee_missing,
                batch_id=pa_batch_id,
                commit_group_id=cg_id,
                source_id=src_id,
                from_focus_import=from_focus,
                account_id=pa_acct_id,
                legacy_bar_symbols=rmap_pa.legacy_bar_symbols,
            )
        )

    # 3. Standalone DCA executions deduped by `action_id`
    for idx, de in enumerate(dca_execs):
        aid = str(de.get('action_id') or '').strip()
        if aid and aid in seen_action_ids:
            continue
        if str(de.get('currency') or '').strip().upper() != cur:
            continue
        raw_st = str(de.get('status') or '').strip().lower()
        if de.get('reverted') or raw_st in _NON_EXECUTED_STATUSES:
            continue
        # Do NOT treat `scheduled_date` as a trusted execution timestamp!
        exec_dt_raw = (
            de.get('confirmed_at')
            or de.get('deducted_at')
            or de.get('occurred_at')
            or de.get('executed_at')
        )
        if exec_dt_raw:
            dt_u, dt_b, prec = _parse_iso_dt_with_precision(exec_dt_raw)
        else:
            fallback_d_raw = de.get('effective_date') or de.get('scheduled_date')
            _, dt_b, _ = _parse_iso_dt_with_precision(fallback_d_raw)
            dt_u = None
            prec = 'date' if de.get('effective_date') else 'unknown'
        d_bj = dt_b.date() if dt_b is not None else None
        if d_bj is None or not (date_from <= d_bj <= date_to):
            continue

        if raw_st == 'in_transit' or str(de.get('settlement_status') or '').strip().lower() == 'in_transit':
            excluded_in_transit += 1
            continue

        sym = str(de.get('symbol') or '').strip().upper()
        if not sym or sym == cur:
            continue
        atype = str(de.get('asset_type') or 'fund').lower()
        de_acct_id = str(de.get('account_id') or '').strip() or None
        rmap_de = mapping_index.resolve(
            account_id=de_acct_id,
            raw_symbol=sym,
            currency=cur,
            market_hint=de.get('market'),
            asset_type_hint=atype,
            explicit_market_symbol=de.get('market_symbol'),
        )
        mkt = rmap_de.market
        msym = rmap_de.provider_symbol or ''

        qty = _d(de.get('confirmed_quantity') if de.get('confirmed_quantity') not in (None, '') else de.get('quantity'))
        px = _d(de.get('confirmed_price') if de.get('confirmed_price') not in (None, '') else de.get('price'))
        amt = _d(de.get('amount'))
        if (px is None or px <= 0) and qty is not None and qty > 0 and amt is not None and amt > 0:
            px = amt / qty
        notional = amt if (amt is not None and amt > 0) else (
            (qty * px) if (qty is not None and px is not None and qty > 0 and px > 0) else None
        )
        raw_fee = de.get('fee')
        fee_val = _d(raw_fee)
        fee_missing = bool(de.get('fee_missing') is True) or (raw_fee is None or raw_fee == '' or fee_val is None)
        if fee_missing:
            fee_val = None
        fee_cur = str(de.get('fee_currency') or cur).strip().upper() if not fee_missing else None
        src_kind = 'record_only' if de.get('record_only') else 'dca'

        de_id = str(de.get('id') or idx)
        facts.append(
            ReviewTradeFact(
                trade_id=f'dca:{de_id}',
                source_kind=src_kind,
                action='buy',
                symbol=sym,
                market=mkt,
                market_symbol=msym,
                currency=cur,
                occurred_at_utc=dt_u,
                occurred_at_bj=dt_b,
                occurred_date_bj=d_bj,
                time_precision=prec,
                quantity=qty,
                price=px,
                notional=notional,
                fee=fee_val,
                fee_currency=fee_cur,
                fee_missing=fee_missing,
                account_id=de_acct_id,
                legacy_bar_symbols=rmap_de.legacy_bar_symbols,
            )
        )

    return facts, excluded_in_transit


def _select_highlights(
    facts: list[ReviewTradeFact],
    *,
    ranking_reliable: bool,
    top_gain_assets: dict[tuple[str, str], Decimal],
    top_loss_assets: dict[tuple[str, str], Decimal],
    max_items: int = MAX_HIGHLIGHTS,
) -> list[ReviewTradeFact]:
    """4-tier deterministic selection (max 8), independent of attribution availability."""
    selected: list[ReviewTradeFact] = []
    picked_ids: set[str] = set()

    def _asset_id(f: ReviewTradeFact) -> tuple[str, str]:
        return (pe.normalize_market_code(f.market, f.currency), f.symbol.upper())

    def _sort_time_key(f: ReviewTradeFact) -> tuple[date, datetime, str]:
        d_k = f.occurred_date_bj or date(1970, 1, 1)
        dt_k = f.occurred_at_bj or datetime(1970, 1, 1, tzinfo=BJ_TZ)
        return (d_k, dt_k, f.trade_id)

    def _notional_val(f: ReviewTradeFact) -> Decimal:
        return f.notional if f.notional is not None else Decimal(-1)

    def _pick(candidates: list[ReviewTradeFact], tier: int, reason_fn) -> None:
        for f in candidates:
            if len(selected) >= max_items:
                break
            if f.trade_id in picked_ids:
                continue
            picked_ids.add(f.trade_id)
            f.selection_tier = tier
            reasons: list[str] = []
            if f.from_focus_import:
                reasons.append('本次导入')
            aid_key = _asset_id(f)
            if ranking_reliable:
                if aid_key in top_gain_assets:
                    reasons.append('主要盈利标的')
                elif aid_key in top_loss_assets:
                    reasons.append('主要亏损标的')
            extra_r = reason_fn(f)
            if extra_r and extra_r not in reasons:
                reasons.append(extra_r)
            if f.fee_missing:
                reasons.append('缺少手续费')
            if f.source_kind == 'record_only':
                reasons.append('仅记录')
            f.selection_reasons = reasons
            selected.append(f)

    # Tier 1: trades from focused import group or legacy batch
    t1 = sorted(
        [f for f in facts if f.from_focus_import],
        key=lambda f: (_notional_val(f), _sort_time_key(f)),
        reverse=True,
    )
    _pick(t1, 1, lambda _f: '本次导入')

    # Tier 2: trades matching top gain/loss `kind == 'asset'` contributors by `(market, symbol)`
    if ranking_reliable and (top_gain_assets or top_loss_assets):
        contrib_rank: dict[tuple[str, str], Decimal] = {}
        for k, v in top_gain_assets.items():
            contrib_rank[k] = abs(v)
        for k, v in top_loss_assets.items():
            contrib_rank[k] = max(contrib_rank.get(k, Decimal(0)), abs(v))
        t2 = sorted(
            [f for f in facts if _asset_id(f) in contrib_rank and f.trade_id not in picked_ids],
            key=lambda f: (contrib_rank.get(_asset_id(f), Decimal(0)), _notional_val(f), _sort_time_key(f)),
            reverse=True,
        )
        _pick(
            t2,
            2,
            lambda f: '主要盈利标的' if _asset_id(f) in top_gain_assets else '主要亏损标的',
        )

    # Tier 3: largest notional among UN-PICKED trades; exclude already picked BEFORE slicing quota,
    # and never unconditionally label a lone trade as '大额成交' or starve Tier 4 recent trades!
    t3_unpicked = sorted(
        [f for f in facts if f.trade_id not in picked_ids and f.notional is not None and f.notional > 0],
        key=lambda f: (_notional_val(f), _sort_time_key(f)),
        reverse=True,
    )
    if len(selected) < max_items and len(t3_unpicked) >= 2:
        rem = max_items - len(selected)
        t3_quota = min(max(1, rem // 2), len(t3_unpicked) - 1)
        _pick(t3_unpicked[:t3_quota], 3, lambda _f: '大额成交')

    # Tier 4: most recent valid trades in window
    t4 = sorted(
        [f for f in facts if f.trade_id not in picked_ids],
        key=_sort_time_key,
        reverse=True,
    )
    _pick(t4, 4, lambda _f: '最近交易')

    return selected


_TRUSTED_EXACT_BASES = frozenset({
    'official_published_at',
    'official_revised_at',
    'sec_acceptance_datetime',
})


def _extract_event_time_meta(
    ev: db.ResearchEvent,
    evidences: list[tuple[db.ResearchEventEvidence, db.NewsItem]],
) -> tuple[datetime | None, str, str | None, bool, str | None]:
    """Return (ts_utc, precision, basis, is_scheduled_future, official_url) from ResearchEvent + NewsItem payload."""
    payload = ev.payload if isinstance(ev.payload, dict) else {}
    primary_ni: db.NewsItem | None = None
    for link, ni in evidences:
        if link.relation_type == 'primary':
            primary_ni = ni
            break
    if primary_ni is None and evidences:
        primary_ni = evidences[0][1]
    ni_payload = primary_ni.payload if (primary_ni and isinstance(primary_ni.payload, dict)) else {}

    official_url = (
        str(primary_ni.canonical_url).strip()
        if (primary_ni and primary_ni.canonical_url)
        else None
    )

    raw_basis = str(payload.get('timestamp_basis') or ni_payload.get('timestamp_basis') or '').strip() or None
    raw_prec = str(payload.get('timestamp_precision') or ni_payload.get('timestamp_precision') or '').strip().lower()
    if raw_prec not in {'datetime', 'date', 'unknown'}:
        raw_prec = ''

    is_sched = (ev.status == 'scheduled') or (raw_basis == 'scheduled_future')
    if is_sched:
        ts_raw = ev.scheduled_at or ev.occurred_at
        ts_u = ts_raw.astimezone(timezone.utc) if (ts_raw and ts_raw.tzinfo) else None
        return ts_u, (raw_prec or ('datetime' if ts_u else 'unknown')), (raw_basis or 'scheduled_future'), True, official_url

    ts_raw = ev.occurred_at or (primary_ni.published_at if primary_ni else None)
    ts_u = ts_raw.astimezone(timezone.utc) if (ts_raw and ts_raw.tzinfo) else None

    # Infer precision for macro official timestamps if payload omitted `timestamp_precision`
    if not raw_prec:
        if raw_basis in {'official_published_at', 'official_revised_at', 'sec_acceptance_datetime'} and ts_u is not None:
            raw_prec = 'datetime'
        elif raw_basis in {'sec_filing_date_only', 'fund_estimated_date'}:
            raw_prec = 'date'
        else:
            raw_prec = 'unknown'

    return ts_u, raw_prec, raw_basis, False, official_url


def _match_trade_event_links(
    session,
    *,
    owner: str,
    trades: list[ReviewTradeFact],
) -> dict[str, list[dict[str, Any]]]:
    """Match public ResearchEvents within ±7 calendar days of each trade via 3 strict paths:
    direct, lookthrough (disclosed holdings only), and macro (confirmed standard exposures only).
    """
    if not trades:
        return {}
    trade_dates = [t.occurred_date_bj for t in trades if t.occurred_date_bj is not None]
    if not trade_dates:
        return {}

    min_d = min(trade_dates) - timedelta(days=8)
    max_d = max(trade_dates) + timedelta(days=8)
    win_start_utc = datetime(min_d.year, min_d.month, min_d.day, 0, 0, 0, tzinfo=timezone.utc)
    win_end_utc = datetime(max_d.year, max_d.month, max_d.day, 23, 59, 59, tzinfo=timezone.utc)

    # Load candidate public ResearchEvents in window (including retracted & revised events whose
    # original occurred_at is outside the window but whose amendment NewsItem.published_at is inside!)
    amend_in_window = exists(
        select(1)
        .select_from(db.ResearchEventEvidence)
        .join(db.NewsItem, db.NewsItem.id == db.ResearchEventEvidence.news_item_id)
        .where(
            db.ResearchEventEvidence.event_id == db.ResearchEvent.id,
            db.NewsItem.correction_status == 'amended',
            db.NewsItem.published_at.is_not(None),
            db.NewsItem.published_at >= win_start_utc,
            db.NewsItem.published_at <= win_end_utc,
        )
    )
    try:
        cand_events = list(
            session.scalars(
                select(db.ResearchEvent).where(
                    db.ResearchEvent.quality_status != 'rejected',
                    or_(
                        and_(db.ResearchEvent.occurred_at.is_not(None), db.ResearchEvent.occurred_at >= win_start_utc, db.ResearchEvent.occurred_at <= win_end_utc),
                        and_(db.ResearchEvent.scheduled_at.is_not(None), db.ResearchEvent.scheduled_at >= win_start_utc, db.ResearchEvent.scheduled_at <= win_end_utc),
                        amend_in_window,
                    ),
                )
            )
        )
    except Exception:
        return {}

    if not cand_events:
        return {}

    ev_ids = [ev.id for ev in cand_events]
    ev_evidences: dict[str, list[tuple[db.ResearchEventEvidence, db.NewsItem]]] = {eid: [] for eid in ev_ids}
    for link, ni in session.execute(
        select(db.ResearchEventEvidence, db.NewsItem)
        .join(db.NewsItem, db.NewsItem.id == db.ResearchEventEvidence.news_item_id)
        .where(db.ResearchEventEvidence.event_id.in_(ev_ids))
    ).all():
        ev_evidences[link.event_id].append((link, ni))

    # Load owner's ResearchProfiles & direct ProfileEventMatches
    profiles = list(
        session.scalars(select(db.ResearchProfile).where(db.ResearchProfile.owner_id == owner))
    )
    profiles_by_sym: dict[str, list[db.ResearchProfile]] = {}
    cik_to_syms: dict[str, set[str]] = {}
    for p in profiles:
        keys = {
            str(p.raw_symbol or '').strip().upper(),
            str(p.canonical_code or '').strip().upper(),
            str(p.provider_symbol or '').strip().upper(),
        }
        keys.discard('')
        for k in keys:
            profiles_by_sym.setdefault(k, []).append(p)
        sec_b = get_profile_sec_binding(p)
        if sec_b and sec_b.get('confirmed') and sec_b.get('cik'):
            cik10 = str(sec_b['cik']).strip()
            for k in keys:
                cik_to_syms.setdefault(cik10, set()).add(k)

    direct_match_ev_ids_by_prof: dict[str, set[str]] = {}
    if profiles:
        prof_ids = [p.id for p in profiles]
        for pm in session.scalars(
            select(db.ProfileEventMatch).where(
                db.ProfileEventMatch.owner_id == owner,
                db.ProfileEventMatch.profile_id.in_(prof_ids),
                db.ProfileEventMatch.event_id.in_(ev_ids),
                db.ProfileEventMatch.match_path.in_(['direct_asset_key', 'external_id', 'canonical_code']),
            )
        ):
            direct_match_ev_ids_by_prof.setdefault(pm.profile_id, set()).add(pm.event_id)

    # Load disclosed fund holdings (DB public + owner private, plus static catalog)
    db_constituents = list(
        session.scalars(
            select(db.InstrumentConstituent).where(
                or_(
                    db.InstrumentConstituent.scope == 'public',
                    and_(
                        db.InstrumentConstituent.scope == 'private',
                        db.InstrumentConstituent.owner_id == owner,
                    ),
                )
            )
        )
    )
    static_catalog = lt_mod.load_static_constituent_catalog()

    def _disclosed_children_for_trade(tr: ReviewTradeFact, matched_profs: list[db.ResearchProfile]) -> set[str]:
        """Use ONLY the latest valid disclosed snapshot (max report_date <= trade_date and disclosed_at <= trade_utc)."""
        if tr.occurred_date_bj is None:
            return set()
        cutoff_d = tr.occurred_date_bj
        cutoff_u = tr.occurred_at_utc or datetime(cutoff_d.year, cutoff_d.month, cutoff_d.day, 23, 59, 59, tzinfo=timezone.utc)
        parent_tokens = {tr.symbol.upper(), tr.market_symbol.upper()}
        for p in matched_profs:
            for k in (p.raw_symbol, p.canonical_code, p.provider_symbol):
                ks = str(k or '').strip().upper()
                if ks:
                    parent_tokens.add(ks)
        norm_parent_tokens = {lt_mod.normalize_instrument_key(tok) for tok in parent_tokens}

        # Collect DB snapshots grouped by (report_date, source, version) and pick ONLY the latest report_date!
        db_by_date: dict[date, set[str]] = {}
        for row in db_constituents:
            if row.report_date > cutoff_d:
                continue
            if row.disclosed_at is None:
                continue
            d_u = row.disclosed_at.astimezone(timezone.utc) if row.disclosed_at.tzinfo else row.disclosed_at.replace(tzinfo=timezone.utc)
            if d_u > cutoff_u:
                continue
            pk_u = str(row.parent_key or '').strip().upper()
            pk_tail = pk_u.split(':')[-1] if ':' in pk_u else pk_u
            if pk_u in parent_tokens or pk_tail in parent_tokens or lt_mod.normalize_instrument_key(pk_u) in norm_parent_tokens:
                bucket = db_by_date.setdefault(row.report_date, set())
                cs = str(row.child_symbol or '').strip().upper()
                if cs:
                    bucket.add(cs)
                ck = str(row.child_key or '').strip().upper()
                if ck:
                    bucket.add(ck.split(':')[-1] if ':' in ck else ck)

        # Static catalog fallback: require explicit disclosed_at <= cutoff_u and report_date <= cutoff_d; keep latest only
        static_by_date: dict[date, set[str]] = {}
        for pk, entries in static_catalog.items():
            pk_u = str(pk or '').strip().upper()
            pk_tail = pk_u.split(':')[-1] if ':' in pk_u else pk_u
            if pk_u in parent_tokens or pk_tail in parent_tokens or lt_mod.normalize_instrument_key(pk_u) in norm_parent_tokens:
                for ent in entries:
                    if ent.report_date > cutoff_d:
                        continue
                    ent_disc = getattr(ent, 'disclosed_at', None)
                    if ent_disc is None:
                        continue
                    ed_u = ent_disc.astimezone(timezone.utc) if ent_disc.tzinfo else ent_disc.replace(tzinfo=timezone.utc)
                    if ed_u > cutoff_u:
                        continue
                    bucket = static_by_date.setdefault(ent.report_date, set())
                    for c_tup in getattr(ent, 'children', ()):
                        if isinstance(c_tup, (tuple, list)) and len(c_tup) >= 2:
                            cs = str(c_tup[1] or '').strip().upper()
                            if cs:
                                bucket.add(cs)
                            ck = str(c_tup[0] or '').strip().upper()
                            if ck:
                                bucket.add(ck.split(':')[-1] if ':' in ck else ck)

        latest_db_d = max(db_by_date.keys()) if db_by_date else None
        latest_st_d = max(static_by_date.keys()) if static_by_date else None
        children: set[str] = set()
        if latest_db_d is not None and (latest_st_d is None or latest_db_d >= latest_st_d):
            children = set(db_by_date[latest_db_d])
        elif latest_st_d is not None:
            children = set(static_by_date[latest_st_d])
        children.discard(tr.symbol.upper())
        return children

    # Pre-extract event metadata & identifiers
    ev_meta_cache: dict[str, dict[str, Any]] = {}
    for ev in cand_events:
        ev_list = ev_evidences.get(ev.id, [])
        ts_u, prec, basis, is_sched, off_url = _extract_event_time_meta(ev, ev_list)
        payload = ev.payload if isinstance(ev.payload, dict) else {}
        ext_ids = payload.get('external_ids') if isinstance(payload.get('external_ids'), dict) else {}
        ev_cik = str(ext_ids.get('cik') or '').strip()
        if not ev_cik and str(ev.subject_key or '').startswith('cik:'):
            ev_cik = str(ev.subject_key).split(':', 1)[1].strip()
        subj_u = str(ev.subject_key or '').strip().upper()
        subj_tail = subj_u.split(':')[-1] if ':' in subj_u else subj_u
        fund_code = str(payload.get('fund_code') or '').strip().upper()
        ev_type_l = str(ev.event_type or '').strip().lower()
        tags_set = {str(t).strip().lower() for t in (ev.tags or []) if str(t or '').strip()}
        for k_exp in ('exposure_tags', 'standard_exposures'):
            raw_ex = payload.get(k_exp)
            if isinstance(raw_ex, list):
                for x in raw_ex:
                    xs = str(x or '').strip().lower()
                    if xs:
                        tags_set.add(xs)
        is_macro = (
            not ev_type_l.startswith('sec_')
            and (
                ev_type_l.startswith('macro_')
                or 'macro' in tags_set
                or subj_u.startswith('MACRO:')
                or str(payload.get('source') or '').lower() in {'fed', 'bls', 'bea', 'ecb', 'pbc', 'macro_calendar'}
            )
        )
        ev_date_bj = ts_u.astimezone(BJ_TZ).date() if ts_u is not None else None
        ev_source = str(payload.get('source') or (ev_list[0][1].source if ev_list else '') or '')
        ev_meta_cache[ev.id] = {
            'ev': ev,
            'evidences': ev_list,
            'ts_u': ts_u,
            'ev_date_bj': ev_date_bj,
            'prec': prec,
            'basis': basis,
            'is_sched': is_sched,
            'official_url': off_url,
            'cik': ev_cik,
            'subj_u': subj_u,
            'subj_tail': subj_tail,
            'fund_code': fund_code,
            'tags_set': tags_set,
            'is_macro': is_macro,
            'source': ev_source,
        }

    out: dict[str, list[dict[str, Any]]] = {}
    path_rank = {'direct': 0, 'lookthrough': 1, 'macro': 2}

    for tr in trades:
        if tr.occurred_date_bj is None:
            out[tr.trade_id] = []
            continue
        sym_u = tr.symbol.upper()
        msym_u = tr.market_symbol.upper()
        tr_mkt = pe.normalize_market_code(tr.market, tr.currency)

        # Restrict profile matching by market so same-symbol holdings in different markets never collide!
        raw_profs = profiles_by_sym.get(sym_u, []) or profiles_by_sym.get(msym_u, [])
        matched_profs = [
            p for p in raw_profs
            if not str(p.market or '').strip()
            or pe.normalize_market_code(p.market, p.currency or tr.currency, p.asset_type) == tr_mkt
        ]

        direct_ciks: set[str] = set()
        confirmed_exposures: set[str] = set()
        direct_pm_ids: set[str] = set()
        for p in matched_profs:
            sb = get_profile_sec_binding(p)
            if sb and sb.get('confirmed') and sb.get('cik'):
                direct_ciks.add(str(sb['cik']).strip())
            for exp_code in get_profile_standard_exposures(p):
                confirmed_exposures.add(str(exp_code).strip().lower())
            direct_pm_ids.update(direct_match_ev_ids_by_prof.get(p.id, set()))

        lt_children = _disclosed_children_for_trade(tr, matched_profs)
        lt_child_ciks: set[str] = set()
        for c_sym in lt_children:
            for cp in profiles_by_sym.get(c_sym, []):
                sb = get_profile_sec_binding(cp)
                if sb and sb.get('confirmed') and sb.get('cik'):
                    lt_child_ciks.add(str(sb['cik']).strip())

        matched_items: list[dict[str, Any]] = []
        for eid, m in ev_meta_cache.items():
            ev: db.ResearchEvent = m['ev']
            is_sched: bool = m['is_sched']
            is_retracted = (ev.status == 'retracted')
            is_revised_ev = (not is_sched) and (ev.status == 'revised' or int(ev.revision_count or 0) > 0)

            # For revised events, resolve verifiable revision timestamp & canonical_url strictly from
            # amendment evidence or `official_revised_at` (NEVER using old ev.occurred_at or original URL!).
            verifiable_rev_ts: datetime | None = None
            rev_basis_used: str | None = None
            rev_url_used: str | None = None
            if is_revised_ev:
                for _lnk, ni in m['evidences']:
                    if ni.correction_status == 'amended' and ni.published_at is not None and ni.published_at.tzinfo:
                        ni_p = ni.payload if isinstance(ni.payload, dict) else {}
                        ni_basis = str(ni_p.get('timestamp_basis') or '').strip()
                        ni_prec = str(ni_p.get('timestamp_precision') or '').lower()
                        if not ni_prec and ni_basis == 'official_revised_at':
                            ni_prec = 'datetime'
                        if ni_prec == 'datetime' and ni_basis in {'official_revised_at', 'sec_acceptance_datetime'}:
                            ni_u = ni.published_at.astimezone(timezone.utc)
                            if verifiable_rev_ts is None or ni_u > verifiable_rev_ts:
                                verifiable_rev_ts = ni_u
                                rev_basis_used = ni_basis
                                rev_url_used = str(ni.canonical_url).strip() if ni.canonical_url else None
                if verifiable_rev_ts is None and m['basis'] == 'official_revised_at' and m['ts_u'] is not None:
                    verifiable_rev_ts = m['ts_u']
                    rev_basis_used = 'official_revised_at'

            # Effective timestamp for ±7-day window, distance, and display:
            # revised events use their amendment's own verifiable timestamp when present!
            eff_ts_u: datetime | None = verifiable_rev_ts if (is_revised_ev and verifiable_rev_ts is not None) else m['ts_u']
            ev_date_bj: date | None = eff_ts_u.astimezone(BJ_TZ).date() if eff_ts_u is not None else m['ev_date_bj']
            if ev_date_bj is None:
                continue
            day_offset = (ev_date_bj - tr.occurred_date_bj).days
            if abs(day_offset) > 7:
                continue

            ev_mkt_norm = pe.normalize_market_code(ev.market, ev.currency) if str(ev.market or '').strip() else ''
            direct_mkt_ok = (not ev_mkt_norm) or (ev_mkt_norm == tr_mkt)

            # Determine match path strictly (direct > lookthrough > macro)
            match_path: str | None = None
            match_label = ''
            if (
                eid in direct_pm_ids
                or (m['cik'] and m['cik'] in direct_ciks)
                or (m['fund_code'] and m['fund_code'] == sym_u and direct_mkt_ok)
                or (not m['is_macro'] and direct_mkt_ok and m['subj_tail'] in {sym_u, msym_u} and not m['subj_u'].startswith('CIK:'))
            ):
                match_path = 'direct'
                match_label = '直接关联'
            elif lt_children and not m['is_macro'] and (
                (m['cik'] and m['cik'] in lt_child_ciks)
                or (m['subj_tail'] in lt_children)
                or (m['cik'] and bool(cik_to_syms.get(m['cik'], set()) & lt_children))
            ):
                match_path = 'lookthrough'
                hit_sym = m['subj_tail'] if m['subj_tail'] in lt_children else next(
                    iter((cik_to_syms.get(m['cik'], set()) & lt_children) or lt_children)
                )
                match_label = f'穿透成分（{hit_sym}）'
            elif m['is_macro'] and confirmed_exposures and (m['tags_set'] & confirmed_exposures):
                match_path = 'macro'
                hit_exp = sorted(m['tags_set'] & confirmed_exposures)[0]
                match_label = f'宏观暴露（{hit_exp}）'

            if match_path is None:
                continue

            # Classify timing honestly using trusted basis WHITELIST (anti-hindsight!)
            ts_u: datetime | None = eff_ts_u
            ev_prec: str = 'datetime' if (is_revised_ev and verifiable_rev_ts is not None) else m['prec']
            ev_basis: str | None = rev_basis_used if (is_revised_ev and verifiable_rev_ts is not None) else m['basis']
            is_revised_post_trade = False

            trade_exact = (tr.time_precision == 'datetime' and tr.occurred_at_utc is not None)
            event_exact = (ev_prec == 'datetime' and ts_u is not None and (ev_basis or '') in _TRUSTED_EXACT_BASES)

            if is_sched:
                timing_rel = 'order_uncertain'
                timing_lbl = '未来预告'
            elif is_revised_ev:
                if trade_exact and verifiable_rev_ts is not None and verifiable_rev_ts > tr.occurred_at_utc:
                    is_revised_post_trade = True
                    timing_rel = 'published_after_trade'
                    timing_lbl = '成交后修订进展（不解释当时决定）'
                else:
                    timing_rel = 'order_uncertain'
                    timing_lbl = '修订时序待核'
            elif not trade_exact or not event_exact:
                timing_rel = 'order_uncertain'
                timing_lbl = '先后待核（时间精度或依据不足）'
            elif ts_u < tr.occurred_at_utc:
                timing_rel = 'published_before_trade'
                timing_lbl = '成交前受理（SEC，未核公开）' if ev_basis == 'sec_acceptance_datetime' else '成交前已公开'
            elif ts_u > tr.occurred_at_utc:
                timing_rel = 'published_after_trade'
                timing_lbl = '成交后发布（不可解释当时决定）'
            else:
                # Exact same timestamp -> cannot prove order -> order_uncertain
                timing_rel = 'order_uncertain'
                timing_lbl = '同刻先后待核'

            # Sort by actual seconds distance to trade when both UTC timestamps exist!
            if trade_exact and ts_u is not None:
                delta_sec = abs((ts_u - tr.occurred_at_utc).total_seconds())
            else:
                delta_sec = abs(day_offset) * 86400.0

            eff_official_url = rev_url_used if (is_revised_ev and verifiable_rev_ts is not None) else m['official_url']

            matched_items.append({
                'event_id': ev.id,
                'title': ev.title,
                'summary': ev.summary or '',
                'event_type': ev.event_type,
                'source': m['source'],
                'match_path': match_path,
                'match_label': match_label,
                'timing_relation': timing_rel,
                'timing_label': timing_lbl,
                'is_scheduled_future': is_sched,
                'is_retracted': is_retracted,
                'is_revised_post_trade': is_revised_post_trade,
                'published_at': ts_u.astimezone(BJ_TZ).isoformat() if ts_u is not None else None,
                'timestamp_precision': ev_prec if ev_prec in {'datetime', 'date', 'unknown'} else 'unknown',
                'timestamp_basis': ev_basis,
                'official_url': eff_official_url,
                'day_offset': day_offset,
                '_sort_key': (
                    1 if is_retracted else 0,
                    delta_sec,
                    path_rank.get(match_path, 9),
                    ev.id,
                ),
            })

        # Select closest 1 pre-trade + 1 post-trade + up to 1 uncertain + up to 1 scheduled + up to 1 retracted
        active_items = [x for x in matched_items if not x['is_retracted']]
        retracted_items = sorted(
            [x for x in matched_items if x['is_retracted']],
            key=lambda x: x['_sort_key'],
        )
        pre_cands = sorted(
            [x for x in active_items if x['timing_relation'] == 'published_before_trade' and not x['is_scheduled_future']],
            key=lambda x: x['_sort_key'],
        )
        post_cands = sorted(
            [x for x in active_items if x['timing_relation'] == 'published_after_trade' and not x['is_scheduled_future']],
            key=lambda x: x['_sort_key'],
        )
        unc_cands = sorted(
            [x for x in active_items if x['timing_relation'] == 'order_uncertain' and not x['is_scheduled_future']],
            key=lambda x: x['_sort_key'],
        )
        sched_cands = sorted(
            [x for x in active_items if x['is_scheduled_future']],
            key=lambda x: x['_sort_key'],
        )

        picked: list[dict[str, Any]] = []
        seen_eids: set[str] = set()
        for bucket in (pre_cands[:1], post_cands[:1], unc_cands[:1], sched_cands[:1], retracted_items[:1]):
            for item in bucket:
                if item['event_id'] not in seen_eids:
                    seen_eids.add(item['event_id'])
                    clean = {k: v for k, v in item.items() if k != '_sort_key'}
                    picked.append(clean)
        out[tr.trade_id] = picked

    return out


def get_monthly_highlights(
    *,
    date_from: date,
    date_to: date,
    currency: str,
    focus_group_id: str | None = None,
    focus_batch_id: str | None = None,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Build 8B-Lite monthly highlights payload (read-only, owner-scoped)."""
    owner = require_active_owner()
    cur = currency.strip().upper()
    if date_from > date_to:
        raise HTTPException(422, '起始日期不能晚于结束日期。')
    if (date_to - date_from).days + 1 > 366:
        raise HTTPException(422, '单次复盘区间不能超过 366 个自然日。')

    # Focus parameters are strictly mutually exclusive: focus_group_id wins
    eff_focus_group = (focus_group_id or '').strip() or None
    eff_focus_batch = None if eff_focus_group else ((focus_batch_id or '').strip() or None)

    # Reuse existing snapshot if provided (strict owner/range/currency validation!),
    # otherwise load read-only snapshot to inspect attribution reliability without blocking trades.
    snap = None
    if snapshot_id:
        snap = snap_mod.get_frozen_snapshot(
            owner,
            snapshot_id.strip(),
            date_from=date_from,
            date_to=date_to,
            currency=cur,
        )
    else:
        try:
            snap = snap_mod.load_or_reuse_snapshot(
                owner,
                date_from=date_from,
                date_to=date_to,
                currency=cur,
            )
        except Exception:
            snap = None

    ranking_reliable = False
    attr_status = 'unavailable'
    top_gain_assets: dict[tuple[str, str], Decimal] = {}
    top_loss_assets: dict[tuple[str, str], Decimal] = {}
    if snap is not None:
        try:
            ev = queries_mod._evaluate_snapshot(snap)
            enriched_attr, _extra = perf_mod.enrich_attribution_data(
                snap,
                ev.attribution_data,
                reconciled=ev.quality.reconciled,
                full_range_computable=ev.full_range_computable,
            )
            attr_status = str(ev.status)
            if enriched_attr.ranking_reliable:
                ranking_reliable = True
                gains = []
                losses = []
                for item in enriched_attr.by_asset:
                    if item.kind != 'asset':
                        continue
                    v = _d(item.pnl)
                    sym_u = str(item.label or '').strip().upper()
                    mkt_u = pe.normalize_market_code(item.market, cur)
                    if v is None or not sym_u:
                        continue
                    if v > 0:
                        gains.append(((mkt_u, sym_u), v))
                    elif v < 0:
                        losses.append(((mkt_u, sym_u), v))
                gains.sort(key=lambda x: x[1], reverse=True)
                losses.sort(key=lambda x: x[1])
                top_gain_assets = {k: v for k, v in gains[:3]}
                top_loss_assets = {k: v for k, v in losses[:3]}
        except Exception:
            ranking_reliable = False
            attr_status = 'unavailable'

    today_bj = pnl_calendar.bj_today()
    with db.Session() as s:
        facts, excluded_in_transit = _collect_review_trade_facts(
            s,
            owner=owner,
            date_from=date_from,
            date_to=date_to,
            currency=cur,
            focus_group_id=eff_focus_group,
            focus_batch_id=eff_focus_batch,
        )
        selected = _select_highlights(
            facts,
            ranking_reliable=ranking_reliable,
            top_gain_assets=top_gain_assets,
            top_loss_assets=top_loss_assets,
            max_items=MAX_HIGHLIGHTS,
        )

        # Load historical price bars ONLY up to `today_bj` (never reading future prices!)
        # strictly via unified ResolvedSymbolMapping (currency-checked, no unmapped legacy fallback).
        bars_cache: dict[tuple[str, str, tuple[str, ...]], dict[date, db.HistoricalPriceBar]] = {}
        for f in selected:
            fk = (f.market, f.market_symbol, f.legacy_bar_symbols)
            if fk not in bars_cache:
                max_target = behavior_mod._nth_valid_trading_day_strict(
                    f.market, date_to, max(_REPLAY_HORIZONS)
                )
                end_bound = min(max_target, today_bj) if max_target is not None else today_bj
                start_bound = min(date_from - timedelta(days=2), end_bound)
                bars_cache[fk] = sm.load_bars_for_mapping(
                    s,
                    market=f.market,
                    provider_symbol=f.market_symbol or None,
                    legacy_bar_symbols=f.legacy_bar_symbols,
                    currency=f.currency,
                    date_from=start_bound,
                    date_to=end_bound,
                )

        # Match cross-currency trade-side news links (±7 calendar days) along direct / lookthrough / macro paths
        event_links_by_trade = _match_trade_event_links(s, owner=owner, trades=selected)

        highlights_out: list[dict[str, Any]] = []
        for f in selected:
            sym_bars = bars_cache.get((f.market, f.market_symbol, f.legacy_bar_symbols), {})
            replays_out: list[dict[str, Any]] = []
            for h in _REPLAY_HORIZONS:
                rep = behavior_mod.compute_single_trade_replay(
                    market=f.market,
                    occurred_at=f.occurred_at_bj,
                    occurred_date=f.occurred_date_bj,
                    horizon_trading_days=h,
                    sym_bars=sym_bars,
                    today_bj=today_bj,
                )
                replays_out.append({
                    'horizon_trading_days': rep.horizon_trading_days,
                    'status': rep.status,
                    'anchor_date': rep.anchor_date.isoformat() if rep.anchor_date else None,
                    'target_date': rep.target_date.isoformat() if rep.target_date else None,
                    'anchor_close': rep.anchor_close,
                    'target_close': rep.target_close,
                    'return_pct': rep.return_pct,
                    'price_basis': rep.price_basis,
                    'anchor_price_basis': rep.anchor_price_basis,
                    'target_price_basis': rep.target_price_basis,
                    'note': rep.note,
                })

            highlights_out.append({
                'trade_id': f.trade_id,
                'source_kind': f.source_kind,
                'action': f.action,
                'symbol': f.symbol,
                'market': f.market,
                'market_symbol': f.market_symbol,
                'currency': f.currency,
                'occurred_at_bj': f.occurred_at_bj.isoformat() if (f.occurred_at_bj and f.time_precision == 'datetime') else None,
                'occurred_date_bj': f.occurred_date_bj.isoformat() if f.occurred_date_bj else None,
                'time_precision': f.time_precision,
                'quantity': _fmt_dec(f.quantity),
                'price': _fmt_dec(f.price),
                'notional': _fmt_dec(f.notional),
                'fee': None if f.fee_missing else _fmt_dec(f.fee),
                'fee_currency': None if f.fee_missing else f.fee_currency,
                'fee_missing': f.fee_missing,
                'from_focus_import': f.from_focus_import,
                'commit_group_id': f.commit_group_id,
                'batch_id': f.batch_id,
                'source_id': f.source_id,
                'selection_tier': f.selection_tier,
                'selection_reasons': f.selection_reasons,
                'replays': replays_out,
                'event_links': event_links_by_trade.get(f.trade_id, []),
            })

    return {
        'date_from': date_from.isoformat(),
        'date_to': date_to.isoformat(),
        'currency': cur,
        'fetched_at': datetime.now(BJ_TZ).isoformat(),
        'snapshot_id': snap.snapshot_id if snap is not None else None,
        'attribution_reliable': ranking_reliable,
        'attribution_status': attr_status,
        'focus_group_id': eff_focus_group,
        'focus_batch_id': eff_focus_batch,
        'total_trades': len(facts),
        'selected_count': len(highlights_out),
        'max_highlights': MAX_HIGHLIGHTS,
        'excluded_in_transit_count': excluded_in_transit,
        'highlights': highlights_out,
    }
