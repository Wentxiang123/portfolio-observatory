"""Step 08.4 read-only Holding-Period Estimate engine (`GET /api/analytics/holding-estimate`).

Strict analytical invariants:
- Strictly read-only, owner-isolated, zero DB writes, zero external network requests.
- NEVER writes into daily_close / PortfolioDailyClose, NEVER enters reconciled rankings,
  NEVER generates formal TWR / MWR / account NAV drawdown.
- Statement verification is computed per participating account in `currency` using contiguous
  interval merging and then intersected across ALL participating accounts (NEVER unioning across
  accounts or currencies).
- `reconciled` (已核算) requires BOTH `coverage.status == 'complete' and quality.reconciled`
  (sharing the exact same `snapshot_id` with `attribution`) AND continuous verified statement
  coverage across all participating accounts through `date_to`.
- Anchors strictly from trusted holdings BEFORE `date_from` (never start-day post-open snapshots
  or post-window snapshots!); applies ONLY confirmed changes strictly after the anchor timestamp,
  and excludes trades after `effective_price_end` (never mixing today's trades into yesterday's prices).
- Oversells, conflicts, `record_only` trades, snapshot overlaps, and unattributed holdings degrade
  the affected symbol to `observe_only`.
- Bar lookup requires the EXACT last valid trading day (`<= target_day` / `< date_from`) verified
  by `market_sessions.is_trading_day_detailed` with confirmed non-estimated, non-future bars
  (NEVER silently falling back to an older bar when Friday's close is missing!).
- `FEE` with `evidence.sub_kind == 'withholding_tax'` is classified strictly as tax (not fee)
  without double-counting; unknown cash flows remain `None` (never 0).
- `actual_vs_estimate` is ONLY populated when `reconciled` AND 100% of symbols are covered
  (zero degraded/missing/unattributed symbols), keeping unverified differences honestly in
  `unexplained_diff` and noting same-scope re-computation vs pre-reconciliation estimate.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .. import db, market_sessions, pnl_calendar
from ..ingestion.models import ImportCommitGroup
from ..position_events import load_dca_execs, load_position_actions
from . import backfill as bf
from . import data_health as dh_mod
from . import queries as queries_mod
from . import symbol_mapping as sm
from .schemas import AnalyticsQueryParams, AttributionQueryParams
from .snapshot import run_readonly_analytics_session

BJ_TZ = ZoneInfo('Asia/Shanghai')
_EPS = Decimal('0.00000001')


def _fmt_dec(val: Decimal | None) -> str | None:
    if val is None:
        return None
    if val == 0:
        return '0'
    s = format(val.normalize(), 'f')
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return '0' if s in {'', '-0'} else s


def _check_market_status_for_day(market: str, d: date) -> str:
    """Return 'trading_day' | 'market_closed' | 'calendar_unknown'."""
    if market == 'CRYPTO':
        return 'trading_day'
    try:
        det = market_sessions.is_trading_day_detailed(market, d)
        if det.get('calendar_degraded') or det.get('calendar_out_of_bounds'):
            return 'calendar_unknown'
        return 'trading_day' if det.get('is_trading_day') else 'market_closed'
    except Exception:
        return 'calendar_unknown'


def _last_valid_trading_day_on_or_before(market: str, target_day: date, *, max_lookback: int = 14) -> tuple[date | None, str]:
    """Walk back ONLY over `market_closed` days to find the exact last valid trading day <= `target_day`.

    Returns `(trading_day, status)` where status is `'ok' | 'calendar_unknown' | 'no_trading_day'`.
    """
    for delta in range(max_lookback + 1):
        d = target_day - timedelta(days=delta)
        st = _check_market_status_for_day(market, d)
        if st == 'calendar_unknown':
            return None, 'calendar_unknown'
        if st == 'trading_day':
            return d, 'ok'
    return None, 'no_trading_day'


def _is_confirmed_non_future_bar(
    bar: db.HistoricalPriceBar | None,
    *,
    max_day: date,
    now_utc: datetime,
) -> bool:
    if bar is None or bar.close_price is None:
        return False
    if Decimal(str(bar.close_price)) <= 0:
        return False
    if bool(bar.is_estimated) or not bool(bar.is_official):
        return False
    if bar.business_date_bj > max_day:
        return False
    if bar.available_at is not None:
        av = bar.available_at if bar.available_at.tzinfo else bar.available_at.replace(tzinfo=timezone.utc)
        if av > now_utc:
            return False
    return True


def compute_holding_estimate(
    owner: str,
    *,
    currency: str,
    date_from: date,
    date_to: date,
) -> dict[str, Any]:
    cur = currency.strip().upper()
    today_bj = pnl_calendar.bj_today()
    yesterday_bj = today_bj - timedelta(days=1)
    effective_price_end = min(date_to, yesterday_bj)
    now_utc = datetime.now(timezone.utc)

    # 1. Check authoritative coverage & attribution sharing the EXACT SAME `snapshot_id`!
    cov_reconciled = False
    actual_net_pnl: Decimal | None = None
    actual_price_pnl: Decimal | None = None
    try:
        cov = queries_mod.query_coverage(
            owner,
            AnalyticsQueryParams.model_validate({
                'from': date_from.isoformat(),
                'to': date_to.isoformat(),
                'currency': cur,
            }),
        )
        if cov.status == 'complete' and cov.quality.reconciled:
            attr = queries_mod.query_attribution(
                owner,
                AttributionQueryParams.model_validate({
                    'from': date_from.isoformat(),
                    'to': date_to.isoformat(),
                    'currency': cur,
                    'snapshot_id': cov.snapshot_id,
                }),
            )
            if attr.status == 'complete' and attr.quality.reconciled:
                cov_reconciled = True
                actual_net_pnl = bf._to_dec(attr.data.net_pnl)
                actual_price_pnl = bf._to_dec(attr.data.price_pnl)
    except Exception:
        cov_reconciled = False

    def _run(session) -> dict[str, Any]:
        accounts = {
            a.id: a
            for a in session.scalars(select(db.Account).where(db.Account.owner_id == owner)).all()
        }
        mapping_index = sm.load_owner_symbol_mapping_index(session, owner)

        # Load all owner Events, ManualSnapshots, pos_actions & dca_execs up to date_to
        end_utc = datetime(date_to.year, date_to.month, date_to.day, 23, 59, 59, tzinfo=BJ_TZ)
        ev_rows = list(
            session.scalars(
                select(db.Event)
                .where(
                    db.Event.owner_id == owner,
                    db.Event.currency == cur,
                    db.Event.active == 1,
                    db.Event.occurred_at <= end_utc,
                )
                .order_by(db.Event.occurred_at.asc(), db.Event.id.asc())
            )
        )
        ms_rows = list(
            session.scalars(
                select(db.ManualSnapshot)
                .where(
                    db.ManualSnapshot.owner_id == owner,
                    db.ManualSnapshot.as_of <= end_utc,
                )
                .order_by(db.ManualSnapshot.as_of.asc(), db.ManualSnapshot.id.asc())
            )
        )
        pa_rows = load_position_actions(session, owner)
        dca_rows = load_dca_execs(session, owner)
        seen_pa_ids = {str(r.get('id') or '').strip() for r in pa_rows if str(r.get('id') or '').strip()}

        # Track per-(account_id, raw_symbol) anchor qty & timestamp BEFORE date_from,
        # in-window confirmed trades (strictly <= effective_price_end!), record_only, overlaps, etc.
        anchor_qty: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
        anchor_ts: dict[tuple[str, str], datetime] = {}
        ledger_touched_pre: set[tuple[str, str]] = set()
        anchor_dates: list[date] = []
        in_win_trades: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        record_only_syms: set[tuple[str, str]] = set()
        overlap_snapshot_syms: set[tuple[str, str]] = set()
        post_start_only_syms: set[tuple[str, str]] = set()
        pre_conflict_syms: set[tuple[str, str]] = set()
        unattributed_syms: set[str] = set()
        all_acct_syms: set[tuple[str, str]] = set()
        participating_acct_ids: set[str] = set()

        # Confirmed cash income/expenses inside [date_from, effective_price_end] (unknown stays None, NEVER 0!)
        confirmed_dividends: Decimal | None = None
        confirmed_interest: Decimal | None = None
        confirmed_tax: Decimal | None = None
        confirmed_fees: Decimal | None = None

        def _add_opt(cur_v: Decimal | None, delta: Decimal) -> Decimal:
            return (cur_v or Decimal(0)) + delta

        # Collect pre-window non-archived manual snapshots (strictly d_bj < date_from; NEVER start-day post-open!)
        latest_ms_pre: dict[tuple[str, str], tuple[datetime, date, Decimal | None, str]] = {}
        for ms in ms_rows:
            if int(getattr(ms, 'archived', 0) or 0):
                continue
            acct = accounts.get(ms.account_id)
            if acct is None or str(acct.currency or '').strip().upper() != cur:
                continue
            sym = str(ms.symbol or '').strip().upper()
            if not sym or sym == cur:
                continue
            ts_bj = ms.as_of.astimezone(BJ_TZ)
            d_bj = ts_bj.date()
            if d_bj > date_to:
                continue
            participating_acct_ids.add(ms.account_id)
            key = (ms.account_id, sym)
            q_ms = bf._to_dec(ms.quantity)
            src_ch = str(getattr(ms, 'source_choice', '') or 'manual').strip().lower()
            if d_bj < date_from:
                prev = latest_ms_pre.get(key)
                if prev is None or ts_bj >= prev[0]:
                    latest_ms_pre[key] = (ts_bj, d_bj, q_ms, src_ch)
            else:
                # Snapshot on date_from or inside (date_from, date_to]: NEVER retroactively extrapolate!
                all_acct_syms.add(key)
                post_start_only_syms.add(key)

        # Process Events chronologically
        for ev in ev_rows:
            ts_bj = ev.occurred_at.astimezone(BJ_TZ)
            d_bj = ts_bj.date()
            if d_bj > date_to:
                continue
            ev_meta = ev.evidence if isinstance(ev.evidence, dict) else {}
            sym = str(ev.symbol or '').strip().upper()
            aid = str(ev.account_id or '').strip()
            k = str(ev.kind or '').upper()
            qty = bf._to_dec(ev.quantity)
            px = bf._to_dec(ev.price)
            fee = bf._to_dec(ev.fee)

            if aid and aid in accounts:
                participating_acct_ids.add(aid)

            # Confirmed income/expenses inside [date_from, effective_price_end]
            # Strictly separate FEE with sub_kind=withholding_tax as tax, and avoid double-counting!
            if date_from <= d_bj <= effective_price_end and not ev_meta.get('record_only'):
                sub_k = str(ev_meta.get('sub_kind') or '').strip().lower()
                if k == 'DIVIDEND' and qty is not None:
                    confirmed_dividends = _add_opt(confirmed_dividends, qty)
                elif k == 'INTEREST' and qty is not None:
                    confirmed_interest = _add_opt(confirmed_interest, qty)
                elif k in {'TAX', 'WITHHOLDING_TAX'} and qty is not None:
                    confirmed_tax = _add_opt(confirmed_tax, abs(qty))
                elif k == 'FEE':
                    amt_fee = abs(qty) if qty is not None else (abs(fee) if fee is not None else None)
                    if amt_fee is not None:
                        if sub_k == 'withholding_tax':
                            confirmed_tax = _add_opt(confirmed_tax, amt_fee)
                        else:
                            confirmed_fees = _add_opt(confirmed_fees, amt_fee)
                elif fee is not None and fee != 0 and str(ev.fee_currency or cur).strip().upper() == cur:
                    confirmed_fees = _add_opt(confirmed_fees, abs(fee))

            if not sym or sym == cur:
                continue
            if not aid or aid not in accounts:
                unattributed_syms.add(sym)
                continue

            key = (aid, sym)
            if ev_meta.get('record_only'):
                if date_from <= d_bj <= date_to:
                    record_only_syms.add(key)
                    all_acct_syms.add(key)
                continue

            if d_bj < date_from:
                if k in {'OPENING', 'BUY', 'TRANSFER_IN'} and qty is not None:
                    ledger_touched_pre.add(key)
                    anchor_qty[key] += qty
                    anchor_ts[key] = max(anchor_ts.get(key, ts_bj), ts_bj)
                    anchor_dates.append(d_bj)
                    all_acct_syms.add(key)
                elif k in {'SELL', 'TRANSFER_OUT'} and qty is not None:
                    ledger_touched_pre.add(key)
                    if qty > anchor_qty[key] + _EPS:
                        pre_conflict_syms.add(key)
                    anchor_qty[key] = max(Decimal(0), anchor_qty[key] - qty)
                    anchor_ts[key] = max(anchor_ts.get(key, ts_bj), ts_bj)
                    anchor_dates.append(d_bj)
                    all_acct_syms.add(key)
            elif d_bj <= effective_price_end:
                # Exclude trades after effective_price_end (e.g. today's trades when prices end yesterday!)
                if k == 'OPENING' and qty is not None and d_bj == date_from:
                    anchor_qty[key] += qty
                    anchor_ts[key] = max(anchor_ts.get(key, ts_bj), ts_bj)
                    anchor_dates.append(d_bj)
                    all_acct_syms.add(key)
                elif k in {'BUY', 'SELL', 'TRANSFER_IN', 'TRANSFER_OUT'}:
                    all_acct_syms.add(key)
                    if key in post_start_only_syms:
                        overlap_snapshot_syms.add(key)
                    in_win_trades[key].append({
                        'ts': ts_bj,
                        'date': d_bj,
                        'kind': 'BUY' if k in {'BUY', 'TRANSFER_IN'} else 'SELL',
                        'qty': qty,
                        'price': px,
                        'reliable_price': bool(px is not None and px > 0),
                    })

        # Apply pre-window manual snapshot anchor strictly respecting ledger liquidation & timestamps:
        # - If ledger liquidated the position (in `ledger_touched_pre` with anchor_qty == 0) and manual
        #   snapshot is older or same timestamp -> NEVER resurrect liquidated position!
        # - If manual snapshot is NEWER than ledger and contradicts ledger qty -> degrade as overlap!
        for key, (ms_ts, ms_d, q_ms, _src_ch) in latest_ms_pre.items():
            if key in ledger_touched_pre:
                led_ts = anchor_ts.get(key)
                led_q = anchor_qty.get(key, Decimal(0))
                if led_ts is not None and ms_ts > led_ts and q_ms is not None and abs(q_ms - led_q) > _EPS:
                    overlap_snapshot_syms.add(key)
                    all_acct_syms.add(key)
                # Older or equal snapshot never resurrects a ledger-liquidated position!
                continue
            if q_ms is not None and q_ms > _EPS:
                anchor_qty[key] = q_ms
                anchor_ts[key] = ms_ts
                anchor_dates.append(ms_d)
                all_acct_syms.add(key)
                if key in post_start_only_syms:
                    overlap_snapshot_syms.add(key)

        # Mark post-start snapshots that also have a pre-window anchor as overlap
        for key in list(post_start_only_syms):
            if anchor_qty.get(key, Decimal(0)) > _EPS or key in in_win_trades:
                overlap_snapshot_syms.add(key)
                post_start_only_syms.discard(key)

        # Process confirmed pos_actions & deduped dca_execs (only those strictly after anchor_ts & <= effective_price_end)
        for pa in pa_rows:
            if str(pa.get('currency') or '').strip().upper() != cur:
                continue
            if pa.get('reverted') or str(pa.get('settlement_status') or '').lower() == 'in_transit':
                continue
            sym = str(pa.get('symbol') or '').strip().upper()
            if not sym or sym == cur:
                continue
            dt = bf._parse_iso_bj(pa.get('occurred_at') or pa.get('created_at'))
            if dt is None or dt.date() > date_to:
                continue
            d_bj = dt.date()
            aid = str(pa.get('account_id') or '').strip()
            if not aid or aid not in accounts:
                if date_from <= d_bj <= date_to:
                    unattributed_syms.add(sym)
                continue
            participating_acct_ids.add(aid)
            key = (aid, sym)
            if pa.get('record_only'):
                if date_from <= d_bj <= date_to:
                    record_only_syms.add(key)
                    all_acct_syms.add(key)
                continue
            at = str(pa.get('action_type') or pa.get('kind') or '').strip().lower()
            qty = bf._to_dec(pa.get('quantity'))
            px = bf._to_dec(pa.get('price'))
            amt = bf._to_dec(pa.get('amount'))
            if (px is None or px <= 0) and qty is not None and qty > 0 and amt is not None and amt > 0:
                px = amt / qty
            if d_bj < date_from:
                if key in latest_ms_pre and dt <= latest_ms_pre[key][0]:
                    continue
                if at in {'buy', 'buy_external', 'buy_cash'} and qty is not None:
                    anchor_qty[key] += qty
                    anchor_ts[key] = max(anchor_ts.get(key, dt), dt)
                    anchor_dates.append(d_bj)
                    all_acct_syms.add(key)
                elif at in {'sell', 'sell_cash', 'sell_withdraw'} and qty is not None:
                    if qty > anchor_qty[key] + _EPS:
                        pre_conflict_syms.add(key)
                    anchor_qty[key] = max(Decimal(0), anchor_qty[key] - qty)
                    anchor_ts[key] = max(anchor_ts.get(key, dt), dt)
                    anchor_dates.append(d_bj)
                    all_acct_syms.add(key)
            elif d_bj <= effective_price_end and at in {'buy', 'buy_external', 'buy_cash', 'sell', 'sell_cash', 'sell_withdraw'}:
                if key in anchor_ts and dt < anchor_ts[key]:
                    continue
                all_acct_syms.add(key)
                in_win_trades[key].append({
                    'ts': dt,
                    'date': d_bj,
                    'kind': 'BUY' if at.startswith('buy') else 'SELL',
                    'qty': qty,
                    'price': px,
                    'reliable_price': bool(px is not None and px > 0),
                })

        for de in dca_rows:
            if str(de.get('action_id') or '').strip() in seen_pa_ids:
                continue
            if str(de.get('currency') or '').strip().upper() != cur:
                continue
            st = str(de.get('status') or '').strip().lower()
            if de.get('reverted') or st in {'pending', 'skipped', 'awaiting_nav', 'failed', 'cancelled', 'canceled', 'reverted', 'in_transit'}:
                continue
            sym = str(de.get('symbol') or '').strip().upper()
            if not sym or sym == cur:
                continue
            dt = bf._parse_iso_bj(de.get('confirmed_at') or de.get('occurred_at') or de.get('executed_at') or de.get('effective_date'))
            if dt is None or dt.date() > date_to:
                continue
            d_bj = dt.date()
            aid = str(de.get('account_id') or '').strip()
            if not aid or aid not in accounts:
                if date_from <= d_bj <= date_to:
                    unattributed_syms.add(sym)
                continue
            participating_acct_ids.add(aid)
            key = (aid, sym)
            if de.get('record_only'):
                if date_from <= d_bj <= date_to:
                    record_only_syms.add(key)
                    all_acct_syms.add(key)
                continue
            qty = bf._to_dec(de.get('confirmed_quantity') if de.get('confirmed_quantity') not in (None, '') else de.get('quantity'))
            px = bf._to_dec(de.get('confirmed_price') if de.get('confirmed_price') not in (None, '') else de.get('price'))
            if d_bj < date_from:
                if key in latest_ms_pre and dt <= latest_ms_pre[key][0]:
                    continue
                if qty is not None:
                    anchor_qty[key] += qty
                    anchor_ts[key] = max(anchor_ts.get(key, dt), dt)
                    anchor_dates.append(d_bj)
                    all_acct_syms.add(key)
            elif d_bj <= effective_price_end:
                if key in anchor_ts and dt < anchor_ts[key]:
                    continue
                all_acct_syms.add(key)
                in_win_trades[key].append({
                    'ts': dt,
                    'date': d_bj,
                    'kind': 'BUY',
                    'qty': qty,
                    'price': px,
                    'reliable_price': bool(px is not None and px > 0),
                })

        # Per-account contiguous statement verification (intersected across ALL participating accounts in `cur`!)
        verified_by_acct: dict[str, list[tuple[date, date]]] = defaultdict(list)
        if bf._table_exists_readonly(session, ImportCommitGroup.__tablename__) and participating_acct_ids:
            for g in session.scalars(
                select(ImportCommitGroup).where(
                    ImportCommitGroup.owner_id == owner,
                    ImportCommitGroup.status == 'committed',
                    ImportCommitGroup.write_mode == 'ledger',
                    ImportCommitGroup.account_id.in_(sorted(participating_acct_ids)),
                )
            ).all():
                acct_g = accounts.get(g.account_id or '')
                if acct_g is None or str(acct_g.currency or '').strip().upper() != cur:
                    continue
                summ = g.summary if isinstance(g.summary, dict) else {}
                st_f = dh_mod._parse_iso_opt(summ.get('statement_from'))
                st_t = dh_mod._parse_iso_opt(summ.get('statement_to'))
                if st_f and st_t and st_f <= st_t and st_t >= date_from and st_f <= date_to:
                    if summ.get('cash_reconciled') is True and summ.get('positions_reconciled') is True:
                        verified_by_acct[g.account_id].append((st_f, st_t))

        stmt_verified_until: str | None = None
        if participating_acct_ids:
            per_acct_ends: list[date] = []
            all_accts_have_start = True
            for p_aid in sorted(participating_acct_ids):
                merged_a = dh_mod._merge_date_intervals(verified_by_acct.get(p_aid, []))
                start_seg = next((r for r in merged_a if r[0] <= date_from <= r[1]), None)
                if start_seg is None:
                    all_accts_have_start = False
                    break
                per_acct_ends.append(start_seg[1])
            if all_accts_have_start and per_acct_ends:
                stmt_verified_until = min(per_acct_ends).isoformat()

        # Evaluate each attributable (account_id, raw_symbol)
        items: list[dict[str, Any]] = []
        unconfirmed_items: list[str] = []
        missing_symbols: list[str] = []
        covered_subtotal = Decimal(0)
        covered_count = 0
        degraded_count = 0
        latest_price_date_used: date | None = None
        any_ex_div = False

        if stmt_verified_until is None or stmt_verified_until < date_to.isoformat():
            unconfirmed_items.append('账单尚未对全部参与账户连续核对至本区间末日（未导入交易不代表没有交易）')
        for usym in sorted(unattributed_syms):
            unconfirmed_items.append(f'标的 {usym} 缺少已确认账户归属，已降级为仅观察')

        bar_load_from = date_from - timedelta(days=14)
        bar_load_to = max(date_from, effective_price_end)

        with localcontext() as ctx:
            ctx.prec = 40
            for aid, raw_sym in sorted(all_acct_syms):
                start_q = anchor_qty.get((aid, raw_sym), Decimal(0))
                trades = sorted(in_win_trades.get((aid, raw_sym), []), key=lambda t: (t['ts'], t['date']))
                if (
                    start_q <= _EPS
                    and not trades
                    and (aid, raw_sym) not in post_start_only_syms
                    and (aid, raw_sym) not in record_only_syms
                    and (aid, raw_sym) not in pre_conflict_syms
                    and (aid, raw_sym) not in overlap_snapshot_syms
                ):
                    continue

                acct = accounts[aid]
                plat = str(acct.platform or '').upper()
                atype_hint = 'crypto' if (plat in {'OKX', 'BINANCE'} or cur in {'USDT', 'USDC'}) else (
                    'fund' if plat in {'ALIPAY', '支付宝', '天天基金'} else 'stock'
                )
                rmap = mapping_index.resolve(
                    account_id=aid,
                    raw_symbol=raw_sym,
                    currency=cur,
                    asset_type_hint=atype_hint,
                )

                item_notes: list[str] = []
                degrade_reason: str | None = None

                if (aid, raw_sym) in post_start_only_syms:
                    degrade_reason = 'post_window_snapshot_only'
                    item_notes.append('仅有区间起始日或之后的持仓快照，禁止倒推更早持有期估算')
                elif (aid, raw_sym) in record_only_syms:
                    degrade_reason = 'record_only_holdings_uncertain'
                    item_notes.append('存在仅记录成交（可能发生持仓变化），未擅自计入账本并已降级')
                    unconfirmed_items.append(f'{acct.name} · {raw_sym} 存在仅记录成交，可能发生持仓变化')
                elif (aid, raw_sym) in overlap_snapshot_syms:
                    degrade_reason = 'snapshot_trade_overlap'
                    item_notes.append('区间内手填快照与持仓变动重叠，已降级为仅观察')
                elif (aid, raw_sym) in pre_conflict_syms:
                    degrade_reason = 'oversell_or_holdings_conflict'
                    item_notes.append('期初持仓存在超卖或数量冲突，已降级为仅观察')
                elif rmap.mapping_status in {'ambiguous', 'missing'} or not rmap.provider_symbol:
                    degrade_reason = 'missing_mapping'
                    item_notes.append('缺少唯一确认的行情代码映射（未自动改写空格）')
                    missing_symbols.append(raw_sym)

                bars: dict[date, db.HistoricalPriceBar] = {}
                if rmap.provider_symbol and effective_price_end >= bar_load_from:
                    bars = sm.load_bars_for_mapping(
                        session,
                        market=rmap.market,
                        provider_symbol=rmap.provider_symbol,
                        legacy_bar_symbols=rmap.legacy_bar_symbols,
                        currency=cur,
                        date_from=bar_load_from,
                        date_to=bar_load_to,
                    )

                # Check ex-dividend bars inside [date_from, effective_price_end]
                ex_div_days = [
                    d.isoformat()
                    for d, b in sorted(bars.items())
                    if date_from <= d <= effective_price_end
                    and _is_confirmed_non_future_bar(b, max_day=effective_price_end, now_utc=now_utc)
                    and b.cash_dividend is not None
                    and Decimal(str(b.cash_dividend)) > 0
                ]
                if ex_div_days:
                    any_ex_div = True
                    item_notes.append(f'除息周（{", ".join(ex_div_days)}）：价格变动估算未含派息')

                # STRICT exact last valid trading day lookup (NO falling back to older bars!)
                exp_prev_day, prev_cal_st = _last_valid_trading_day_on_or_before(rmap.market, date_from - timedelta(days=1))
                exp_end_day, end_cal_st = _last_valid_trading_day_on_or_before(rmap.market, effective_price_end)
                end_mkt_state = _check_market_status_for_day(rmap.market, effective_price_end)

                prev_bar = bars.get(exp_prev_day) if exp_prev_day is not None else None
                if not _is_confirmed_non_future_bar(prev_bar, max_day=effective_price_end, now_utc=now_utc):
                    prev_bar = None
                end_bar = bars.get(exp_end_day) if exp_end_day is not None else None
                if not _is_confirmed_non_future_bar(end_bar, max_day=effective_price_end, now_utc=now_utc):
                    end_bar = None

                prev_day = exp_prev_day if prev_bar is not None else None
                end_day = exp_end_day if end_bar is not None else None

                if degrade_reason is None:
                    if end_cal_st != 'ok' or prev_cal_st != 'ok':
                        degrade_reason = 'calendar_unknown'
                        item_notes.append('交易日历降级或超界，无法核实有效收盘日')
                    elif end_bar is None:
                        degrade_reason = 'missing_price'
                        if exp_end_day is not None:
                            item_notes.append(f'缺少最近有效交易日 {exp_end_day.isoformat()} 已确认收盘价（不以更早价格凑数）')
                        else:
                            item_notes.append(f'缺少 {effective_price_end.isoformat()} 历史收盘价')
                        missing_symbols.append(raw_sym)
                    elif start_q > _EPS and prev_bar is None:
                        degrade_reason = 'missing_anchor_price'
                        if exp_prev_day is not None:
                            item_notes.append(f'缺少区间前最近有效交易日 {exp_prev_day.isoformat()} 已确认收盘价（不以更早价格凑数）')
                        else:
                            item_notes.append(f'缺少区间起点 {date_from.isoformat()} 前最近有效收盘价')
                        missing_symbols.append(raw_sym)

                # Check price_basis consistency
                if (
                    degrade_reason is None
                    and prev_bar is not None
                    and end_bar is not None
                    and str(prev_bar.price_basis or '') != str(end_bar.price_basis or '')
                ):
                    degrade_reason = 'price_basis_mismatch'
                    item_notes.append('期初与期末收盘价复权口径不一致，无法统一估算并已降级')

                # Check intermediate trading-day bar continuity, price_basis & split integrity across [date_from, exp_end_day]
                # so an uncached/mismatched intermediate trading day NEVER hides a stock split!
                expected_basis = str(end_bar.price_basis or '') if end_bar is not None else (
                    str(prev_bar.price_basis or '') if prev_bar is not None else ''
                )
                if degrade_reason is None and exp_end_day is not None and date_from <= exp_end_day:
                    missing_mid_days: list[str] = []
                    for mid_d in bf._date_list(date_from, exp_end_day):
                        mid_st = _check_market_status_for_day(rmap.market, mid_d)
                        if mid_st == 'calendar_unknown':
                            degrade_reason = 'calendar_unknown'
                            item_notes.append(f'交易日历降级（{mid_d.isoformat()}），无法核实拆股与连续性')
                            break
                        if mid_st == 'trading_day':
                            mid_b = bars.get(mid_d)
                            if not _is_confirmed_non_future_bar(mid_b, max_day=effective_price_end, now_utc=now_utc):
                                missing_mid_days.append(mid_d.isoformat())
                                continue
                            if expected_basis and str(mid_b.price_basis or '') != expected_basis:
                                degrade_reason = 'price_basis_mismatch'
                                item_notes.append(f'{mid_d.isoformat()} 中间交易日复权口径不一致，已降级')
                                break
                            s_num_raw = mid_b.split_numerator
                            s_den_raw = mid_b.split_denominator
                            if (s_num_raw is None) != (s_den_raw is None):
                                degrade_reason = 'invalid_split_ratio'
                                item_notes.append(f'{mid_d.isoformat()} 拆股分子/分母不完整，已降级')
                                break
                            if s_num_raw is not None and s_den_raw is not None:
                                s_n = bf._to_dec(s_num_raw)
                                s_d = bf._to_dec(s_den_raw)
                                if s_n is None or s_d is None or s_n <= 0 or s_d <= 0:
                                    degrade_reason = 'invalid_split_ratio'
                                    item_notes.append(f'{mid_d.isoformat()} 拆股比例无效，已降级')
                                    break
                    if degrade_reason is None and missing_mid_days:
                        degrade_reason = 'missing_intermediate_trading_day_bar'
                        item_notes.append(
                            f'区间中间交易日缺少已确认收盘价（{", ".join(missing_mid_days[:5])}），无法排除拆股或连续性缺口已降级'
                        )
                        missing_symbols.append(raw_sym)

                # Collect split factors strictly inside (prev_day, end_day]
                split_events: dict[date, Decimal] = {}
                if degrade_reason is None and end_day is not None:
                    s_lo = (prev_day + timedelta(days=1)) if prev_day is not None else date_from
                    for b_d, b_obj in sorted(bars.items()):
                        if not (s_lo <= b_d <= end_day):
                            continue
                        num = bf._to_dec(b_obj.split_numerator)
                        den = bf._to_dec(b_obj.split_denominator)
                        if num is not None and den is not None and num != den:
                            if num <= 0 or den <= 0:
                                degrade_reason = 'invalid_split_ratio'
                                item_notes.append(f'{b_d.isoformat()} 拆股比例异常，无法统一口径已降级')
                                break
                            split_events[b_d] = num / den

                price_change_pct: str | None = None
                if prev_bar is not None and end_bar is not None and str(prev_bar.price_basis or '') == str(end_bar.price_basis or ''):
                    p0 = Decimal(str(prev_bar.close_price))
                    p1 = Decimal(str(end_bar.close_price))
                    cum_split = Decimal(1)
                    for r_val in split_events.values():
                        cum_split *= r_val
                    adj_p0 = p0 / cum_split if cum_split > 0 else p0
                    if adj_p0 > 0:
                        price_change_pct = _fmt_dec(((p1 - adj_p0) / adj_p0).quantize(Decimal('0.0001')))

                est_pnl: Decimal | None = None
                end_q = start_q
                if degrade_reason is None and end_bar is not None and end_day is not None:
                    p_end = Decimal(str(end_bar.close_price))
                    if not trades:
                        if prev_bar is not None:
                            p_start = Decimal(str(prev_bar.close_price))
                            cum_split = Decimal(1)
                            for r_val in split_events.values():
                                cum_split *= r_val
                            adj_qty = start_q * cum_split
                            adj_start_px = p_start / cum_split
                            est_pnl = adj_qty * (p_end - adj_start_px)
                            end_q = adj_qty
                            if cum_split != Decimal(1):
                                item_notes.append(f'已按拆股比例 ×{_fmt_dec(cum_split)} 同步调整数量与基准价')
                    else:
                        bad_trade = next((t for t in trades if not t['reliable_price'] or t['qty'] is None or t['qty'] <= 0), None)
                        if bad_trade is not None:
                            degrade_reason = 'missing_trade_price'
                            item_notes.append(f'{bad_trade["date"].isoformat()} 区间内成交缺少可靠成交价，无法拆分当日变动已降级')
                        else:
                            cur_q = start_q
                            cur_ref_px = Decimal(str(prev_bar.close_price)) if prev_bar is not None else None
                            acc_pnl = Decimal(0)
                            oversold = False
                            checkpoints = sorted(set(split_events.keys()) | {t['date'] for t in trades})
                            for cp_d in checkpoints:
                                if cp_d in split_events:
                                    sp_r = split_events[cp_d]
                                    cur_q = cur_q * sp_r
                                    if cur_ref_px is not None:
                                        cur_ref_px = cur_ref_px / sp_r
                                    item_notes.append(f'{cp_d.isoformat()} 已按拆股比例 ×{_fmt_dec(sp_r)} 同步调整数量与价格')
                                for tr in (t for t in trades if t['date'] == cp_d):
                                    t_px = tr['price']
                                    t_qty = tr['qty']
                                    if tr['kind'] == 'SELL' and t_qty > cur_q + _EPS:
                                        oversold = True
                                        break
                                    if cur_q > _EPS and cur_ref_px is not None:
                                        acc_pnl += cur_q * (t_px - cur_ref_px)
                                    if tr['kind'] == 'BUY':
                                        cur_q += t_qty
                                    else:
                                        cur_q -= t_qty
                                    cur_ref_px = t_px
                                if oversold:
                                    break
                            if oversold:
                                degrade_reason = 'oversell_or_holdings_conflict'
                                item_notes.append('区间内卖出数量超过当前可核实持仓（疑似缺期初或未导入买入），已降级为仅观察')
                            else:
                                if cur_q > _EPS and cur_ref_px is not None:
                                    acc_pnl += cur_q * (p_end - cur_ref_px)
                                est_pnl = acc_pnl
                                end_q = cur_q
                                item_notes.append(f'已按区间内 {len(trades)} 笔已确认成交分段估算')

                if end_day is not None and (latest_price_date_used is None or end_day > latest_price_date_used):
                    latest_price_date_used = end_day

                if est_pnl is not None and degrade_reason is None:
                    covered_subtotal += est_pnl
                    covered_count += 1
                    item_status = 'estimated'
                else:
                    degraded_count += 1
                    item_status = 'observe_only'

                items.append({
                    'account_id': aid,
                    'account_name': acct.name,
                    'platform': acct.platform or '',
                    'symbol': raw_sym,
                    'provider_symbol': rmap.provider_symbol,
                    'market': rmap.market,
                    'currency': cur,
                    'status': item_status,
                    'degrade_reason': degrade_reason,
                    'start_quantity': _fmt_dec(start_q),
                    'end_quantity': _fmt_dec(end_q),
                    'anchor_price_date': prev_day.isoformat() if prev_day else None,
                    'anchor_close': _fmt_dec(Decimal(str(prev_bar.close_price))) if prev_bar else None,
                    'end_price_date': end_day.isoformat() if end_day else None,
                    'end_close': _fmt_dec(Decimal(str(end_bar.close_price))) if end_bar else None,
                    'price_change_pct': price_change_pct,
                    'estimated_price_pnl': _fmt_dec(est_pnl),
                    'has_ex_dividend': bool(ex_div_days),
                    'market_end_status': end_mkt_state,
                    'notes': item_notes,
                })

        if any_ex_div:
            unconfirmed_items.append('区间含除息日：价格变动估算未含派息，请以实际到账分红为准')

        # Strict 3-state classification: `reconciled` requires BOTH coverage/attribution reconciled
        # AND continuous verified statement coverage across all participating accounts through date_to!
        is_fully_reconciled = (
            cov_reconciled
            and stmt_verified_until is not None
            and stmt_verified_until >= date_to.isoformat()
        )
        if is_fully_reconciled:
            report_status = 'reconciled'
            report_status_label = '已核算'
        elif covered_count > 0:
            report_status = 'holding_estimate'
            report_status_label = '持有期估算'
        else:
            report_status = 'observe_only'
            report_status_label = '仅观察'

        # Post-reconciliation comparison ONLY when fully reconciled AND 100% of symbols are covered
        # (zero degraded/missing/unattributed symbols) — never comparing partial subtotal vs whole portfolio!
        actual_vs_estimate: dict[str, Any] | None = None
        full_estimate_coverage = (
            covered_count > 0
            and degraded_count == 0
            and not missing_symbols
            and not unattributed_syms
        )
        if is_fully_reconciled and actual_net_pnl is not None and full_estimate_coverage:
            est_total = covered_subtotal
            net_income_fees = Decimal(0)
            if confirmed_dividends is not None:
                net_income_fees += confirmed_dividends
            if confirmed_interest is not None:
                net_income_fees += confirmed_interest
            if confirmed_tax is not None:
                net_income_fees -= confirmed_tax
            if confirmed_fees is not None:
                net_income_fees -= confirmed_fees
            # Do NOT blindly attribute all (actual_price_pnl - est_total) to holdings_change_impact;
            # leave unverified gap honestly in `unexplained_diff`!
            unexplained_diff = actual_net_pnl - est_total - net_income_fees
            actual_vs_estimate = {
                'estimated_price_pnl': _fmt_dec(est_total),
                'actual_net_pnl': _fmt_dec(actual_net_pnl),
                'actual_price_pnl': _fmt_dec(actual_price_pnl),
                'holdings_change_impact': None,
                'confirmed_dividends_and_fees': _fmt_dec(net_income_fees),
                'unexplained_diff': _fmt_dec(unexplained_diff),
                'comparison_note': '同范围补账后回算对比（区别于补账前原始估算快照）；未能逐项归因的差额如实保留在未解释差额中。',
            }

        holdings_basis_date = max(anchor_dates).isoformat() if anchor_dates else None
        return {
            'currency': cur,
            'from': date_from.isoformat(),
            'to': date_to.isoformat(),
            'report_status': report_status,
            'report_status_label': report_status_label,
            'holdings_basis_date': holdings_basis_date,
            'price_as_of_date': latest_price_date_used.isoformat() if latest_price_date_used else None,
            'statement_verified_until': stmt_verified_until,
            'unconfirmed_items': list(dict.fromkeys(unconfirmed_items)),
            'covered_estimate_subtotal': _fmt_dec(covered_subtotal) if covered_count > 0 else None,
            'covered_symbol_count': covered_count,
            'degraded_symbol_count': degraded_count,
            'missing_symbols': sorted(set(missing_symbols)),
            'confirmed_flows': {
                'dividends': _fmt_dec(confirmed_dividends),
                'interest': _fmt_dec(confirmed_interest),
                'withholding_tax': _fmt_dec(confirmed_tax),
                'fees': _fmt_dec(confirmed_fees),
            },
            'items': items,
            'actual_vs_estimate': actual_vs_estimate,
            'disclaimer': '持有期估算仅基于既有持仓锚点与收盘价计算价格变动金额，不计作实际净损益，不生成正式 TWR/MWR/净值回撤，也不写入历史日结。',
        }

    return run_readonly_analytics_session(owner, _run)
