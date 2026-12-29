"""A4 read-only trade behavior checkup engine (FIFO lot pairing, market/intent buckets & +7/+30 replay).

Strict accounting & analytical invariants:
- Pairs lots strictly by `(owner_id, account_key, symbol, currency)` using chronological FIFO
  (explicitly separated from ledger moving-average cost basis).
- Preserves partial sells and unmatched sell quantities (never fabricated as zero-cost gain/loss).
- Excludes reverted, non-executed, and baseline (`OPENING` / `baseline_correction`) rows from
  behavior/financial metrics; deduplicates automated DCA against `pos_actions` by `action_id` and
  separates `manual` vs `dca` buckets.
- Keeps `record_only` rows completely isolated in `record_only` summary (never mixed into financials).
- Hides `fee_to_profit_ratio` whenever realized profit is non-positive (`<= 0` or missing), while
  always showing exact fee amount in `currency`.
- Replays +7 and +30 valid trading days after each BUY/SELL using `market_sessions.is_trading_day`
  and consistent `historical_price_bars.price_basis`, separating unmatured and missing-price samples
  and explicitly disclosing hindsight observation limits.
- Returns strictly aggregated projections (zero raw trade notes or filenames) so `get_behavior` is
  safe as a read-only local analytics tool.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from typing import Any, Literal, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .. import db, fx as fx_mod, market_sessions, pnl_calendar
from ..position_events import load_dca_execs, load_position_actions
from . import price_evidence as pe
from . import symbol_mapping as sm
from .schemas import (
    BehaviorData,
    BehaviorGroupMetrics,
    BehaviorIncompleteSummary,
    BehaviorRecordOnlySummary,
    BehaviorReplayHorizonSummary,
    EvidenceRef,
)
from .snapshot import (
    AnalyticsSnapshot,
    assert_snapshot_live_version_consistent,
    run_readonly_analytics_session,
)

BJ_TZ = ZoneInfo('Asia/Shanghai')
_NON_EXECUTED_DCA = frozenset({'pending', 'skipped', 'awaiting_nav', 'failed', 'cancelled', 'canceled', 'reverted'})
_REPLAY_HORIZONS: tuple[int, int] = (7, 30)
_UNTAGGED_KEY = 'untagged'
_UNTAGGED_LABEL = '未标注动机'


def _d(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool) or raw == '':
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    try:
        v = Decimal(str(raw).replace(',', '').strip())
        return v if v.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _fmt_dec(val: Decimal | None, places: int | None = None) -> str | None:
    if val is None:
        return None
    if places is not None:
        q = Decimal('1').scaleb(-places)
        val = val.quantize(q, rounding=ROUND_HALF_UP)
    if val == 0:
        return '0'
    return format(val.normalize(), 'f')


def _parse_dt_bj(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, tzinfo=BJ_TZ)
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
            return datetime(d.year, d.month, d.day, tzinfo=BJ_TZ)
        except ValueError:
            return None


def _normalize_action(raw: str) -> str:
    k = str(raw or '').strip().lower()
    if k in {'buy', 'buy_external', 'buy_cash'}:
        return 'buy'
    if k in {'sell', 'sell_cash', 'sell_withdraw'}:
        return 'sell'
    if k in {'opening', 'baseline_correction', 'baseline'}:
        return 'baseline'
    return k or 'other'


def _normalize_intent(raw: Any) -> tuple[str, str]:
    text = str(raw or '').strip()
    if not text:
        return _UNTAGGED_KEY, _UNTAGGED_LABEL
    return text[:40], text[:40]


@dataclass
class _TradeEvent:
    row_id: str
    account_key: str
    symbol: str
    market: str
    market_symbol: str | None
    currency: str
    action: str  # 'buy' | 'sell'
    occurred_at: datetime | None
    occurred_date: date | None
    quantity: Decimal | None
    price: Decimal | None
    fee: Decimal
    fee_currency: str
    intent_key: str
    intent_label: str
    bucket: str  # 'manual' | 'dca'
    in_window: bool
    legacy_bar_symbols: tuple[str, ...] = ()
    fee_in_trade_cur: Decimal | None = None
    fee_conversion_ok: bool = True
    fee_conversion_reason: str | None = None


@dataclass
class _FifoLot:
    initial_qty: Decimal
    remaining_qty: Decimal
    unit_cost: Decimal | None
    bought_date: date
    intent_key: str
    intent_label: str
    market: str
    bucket: str
    fee_unconverted: bool = False
    fee_unconverted_reason: str | None = None
    fee_unconverted_currency: str | None = None


@dataclass
class _ClosedLotSlice:
    market: str
    intent_key: str
    intent_label: str
    bucket: str
    holding_days: int
    pnl: Decimal | None
    is_partial: bool
    fee_unconverted: bool = False
    fee_unconverted_reason: str | None = None
    fee_unconverted_currencies: tuple[str, ...] = ()


def _nth_valid_trading_day_strict(market: str, start_day: date, n: int) -> date | None:
    """Return the `n`-th valid trading day strictly AFTER `start_day` for `market`.

    For non-CRYPTO markets, uses `is_trading_day_detailed` and returns `None` immediately on
    `calendar_degraded`, `calendar_out_of_bounds`, or exception (never counting degraded days
    or falling back to natural calendar days).
    """
    mkt = pe.normalize_market_code(market)
    if mkt == 'CRYPTO':
        return start_day + timedelta(days=n)
    count = 0
    cur = start_day
    for _ in range(n * 4 + 30):
        cur += timedelta(days=1)
        try:
            det = market_sessions.is_trading_day_detailed(mkt, cur)
        except Exception:
            return None
        if det.get('calendar_degraded') or det.get('calendar_out_of_bounds'):
            return None
        if det.get('is_trading_day'):
            count += 1
            if count >= n:
                return cur
    return None


def _nth_valid_trading_day(market: str, start_day: date, n: int) -> date:
    """Return the `n`-th valid trading day strictly AFTER `start_day` for `market`."""
    res = _nth_valid_trading_day_strict(market, start_day, n)
    if res is not None:
        return res
    return start_day + timedelta(days=n)


@dataclass(frozen=True)
class SingleTradeReplayResult:
    horizon_trading_days: int
    status: Literal['available', 'not_matured', 'missing_price', 'basis_mismatch', 'unknown_anchor']
    anchor_date: date | None = None
    target_date: date | None = None
    anchor_close: str | None = None
    target_close: str | None = None
    return_pct: str | None = None
    price_basis: str | None = None
    anchor_price_basis: str | None = None
    target_price_basis: str | None = None
    note: str = ''


def compute_single_trade_replay(
    *,
    market: str,
    occurred_at: datetime | None,
    occurred_date: date | None,
    horizon_trading_days: int,
    sym_bars: Mapping[date, db.HistoricalPriceBar],
    today_bj: date,
    is_in_transit: bool = False,
) -> SingleTradeReplayResult:
    """Pure single-trade +N valid trading-day close-to-close replay (never reads future prices).

    Returns one of 5 explicit statuses:
      - `available`: consistent price_basis, both anchor & target close > 0, target_date <= today_bj
      - `not_matured`: target_date > today_bj
      - `missing_price`: anchor or target bar missing or non-positive
      - `basis_mismatch`: anchor and target bars have different `price_basis`
      - `unknown_anchor`: missing trade date, in-transit trade, or trading calendar failure for non-crypto
    """
    if is_in_transit or occurred_date is None:
        return SingleTradeReplayResult(
            horizon_trading_days=horizon_trading_days,
            status='unknown_anchor',
            note='无法确定有效成交交易日或在途未成交，暂不回放。',
        )

    mkt = pe.normalize_market_code(market)
    trade_anchor = occurred_date
    if occurred_at is not None and mkt != 'CRYPTO':
        try:
            # Strictly use exchange-local date when exact timestamp is known; never silently substitute BJ next-day bar!
            trade_anchor = occurred_at.astimezone(pe.market_timezone(mkt)).date()
        except Exception:
            return SingleTradeReplayResult(
                horizon_trading_days=horizon_trading_days,
                status='unknown_anchor',
                note='无法转换交易所时区以确定成交锚点日。',
            )

    if mkt != 'CRYPTO':
        try:
            anchor_det = market_sessions.is_trading_day_detailed(mkt, trade_anchor)
        except Exception:
            return SingleTradeReplayResult(
                horizon_trading_days=horizon_trading_days,
                status='unknown_anchor',
                anchor_date=trade_anchor,
                note='交易日历不可用，无法验证成交锚点日。',
            )
        if (
            anchor_det.get('calendar_degraded')
            or anchor_det.get('calendar_out_of_bounds')
            or not anchor_det.get('is_trading_day')
        ):
            return SingleTradeReplayResult(
                horizon_trading_days=horizon_trading_days,
                status='unknown_anchor',
                anchor_date=trade_anchor,
                note='成交锚点日非有效交易日或日历降级/越界，暂不回放。',
            )

    # For non-crypto markets, verify calendar is accessible and compute target trading day strictly
    target_d = _nth_valid_trading_day_strict(mkt, trade_anchor, horizon_trading_days)
    if target_d is None:
        return SingleTradeReplayResult(
            horizon_trading_days=horizon_trading_days,
            status='unknown_anchor',
            anchor_date=trade_anchor,
            note='交易日历不可用，无法确定目标有效交易日（不按自然日凑数）。',
        )

    if target_d > today_bj:
        return SingleTradeReplayResult(
            horizon_trading_days=horizon_trading_days,
            status='not_matured',
            anchor_date=trade_anchor,
            target_date=target_d,
            note=f'尚未到达 +{horizon_trading_days} 个有效交易日（目标日 {target_d.isoformat()}）。',
        )

    b0 = sym_bars.get(trade_anchor)
    b1 = sym_bars.get(target_d)
    if b0 is None or b1 is None or b0.close_price <= 0 or b1.close_price <= 0:
        return SingleTradeReplayResult(
            horizon_trading_days=horizon_trading_days,
            status='missing_price',
            anchor_date=trade_anchor,
            target_date=target_d,
            note='缺少成交日或目标日历史收盘价缓存。',
        )

    basis0 = str(b0.price_basis or '').strip()
    basis1 = str(b1.price_basis or '').strip()
    if not basis0 or not basis1 or basis0 != basis1:
        return SingleTradeReplayResult(
            horizon_trading_days=horizon_trading_days,
            status='basis_mismatch',
            anchor_date=trade_anchor,
            target_date=target_d,
            anchor_close=_fmt_dec(b0.close_price),
            target_close=_fmt_dec(b1.close_price),
            anchor_price_basis=basis0 or None,
            target_price_basis=basis1 or None,
            note=f'起止日价格复权口径缺失或不一致（{basis0 or "空"} vs {basis1 or "空"}）。',
        )

    ret = (b1.close_price - b0.close_price) / b0.close_price
    return SingleTradeReplayResult(
        horizon_trading_days=horizon_trading_days,
        status='available',
        anchor_date=trade_anchor,
        target_date=target_d,
        anchor_close=_fmt_dec(b0.close_price),
        target_close=_fmt_dec(b1.close_price),
        return_pct=_fmt_dec(ret, 6),
        price_basis=basis0,
        anchor_price_basis=basis0,
        target_price_basis=basis1,
        note='仅反映标的成交后收盘走势，不等同于含手续费的个人成交盈亏。',
    )


def _build_group_metrics(
    group_key: str,
    label: str,
    trades: list[_TradeEvent],
    closed_lots: list[_ClosedLotSlice],
    currency: str,
) -> BehaviorGroupMetrics:
    buy_c = sum(1 for t in trades if t.action == 'buy')
    sell_c = sum(1 for t in trades if t.action == 'sell')

    fees_by_cur_dec: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    for t in trades:
        if t.fee != 0:
            fees_by_cur_dec[t.fee_currency] += t.fee
    fees_by_currency = {
        c: _fmt_dec(v) or '0'
        for c, v in sorted(fees_by_cur_dec.items())
        if v != 0
    }

    unconv_trades = [t for t in trades if not t.fee_conversion_ok]
    unconv_lots = [c for c in closed_lots if c.fee_unconverted or c.pnl is None]
    has_unconv_trade_fee = bool(unconv_trades)
    has_unconv_lot_fee = bool(unconv_lots)
    unconv_currencies = sorted(
        {t.fee_currency for t in unconv_trades if t.fee_currency}
        | {fc for c in unconv_lots for fc in c.fee_unconverted_currencies if fc}
    )

    fees_in_cur: Decimal | None = None
    if not has_unconv_trade_fee:
        fees_in_cur = sum((t.fee_in_trade_cur or Decimal(0) for t in trades), Decimal(0))

    lot_count = len(closed_lots)
    win_lots = [c for c in closed_lots if c.pnl is not None and c.pnl > 0]
    loss_lots = [c for c in closed_lots if c.pnl is not None and c.pnl < 0]

    fee_ratio: str | None = None
    hidden_reason: str | None = None
    realized: Decimal | None = None
    win_rate: str | None = None
    avg_all = _fmt_dec(Decimal(sum(c.holding_days for c in closed_lots)) / Decimal(lot_count), 2) if lot_count > 0 else None
    avg_win: str | None = None
    avg_loss: str | None = None

    if has_unconv_lot_fee:
        realized = None
        win_rate = None
        avg_win = None
        avg_loss = None
        fee_ratio = None
        hidden_reason = 'unconverted_cross_currency_fee'
    else:
        realized = sum((c.pnl for c in closed_lots if c.pnl is not None), Decimal(0)) if lot_count > 0 else None
        win_rate = _fmt_dec(Decimal(len(win_lots)) / Decimal(lot_count), 4) if lot_count > 0 else None
        avg_win = _fmt_dec(Decimal(sum(c.holding_days for c in win_lots)) / Decimal(len(win_lots)), 2) if win_lots else None
        avg_loss = _fmt_dec(Decimal(sum(c.holding_days for c in loss_lots)) / Decimal(len(loss_lots)), 2) if loss_lots else None
        if has_unconv_trade_fee or fees_in_cur is None:
            fee_ratio = None
            hidden_reason = 'unconverted_cross_currency_fee'
        elif realized is not None and realized > 0:
            fee_ratio = _fmt_dec(fees_in_cur / realized, 6)
        elif realized is None:
            hidden_reason = 'no_closed_lots'
        else:
            hidden_reason = 'realized_pnl_non_positive'

    fee_degraded_reason: str | None = None
    if has_unconv_trade_fee or has_unconv_lot_fee:
        cur_list = '、'.join(unconv_currencies) if unconv_currencies else '跨币种'
        if has_unconv_lot_fee and not has_unconv_trade_fee:
            fee_degraded_reason = (
                f'跨期买入批次含无法可靠折算至 {currency} 的跨币种手续费（{cur_list}），'
                '相关 FIFO 已平仓盈亏、胜率与费/盈比已降级。'
            )
        else:
            fee_degraded_reason = (
                f'存在无法可靠折算至 {currency} 的跨币种手续费（{cur_list}），'
                '原费用已按原币种保留，受影响的费用合计与 FIFO 盈利/胜率/费率已降级。'
            )

    return BehaviorGroupMetrics(
        group_key=group_key,
        label=label,
        trade_count=len(trades),
        buy_count=buy_c,
        sell_count=sell_c,
        total_fees=(_fmt_dec(fees_in_cur) or '0') if fees_in_cur is not None else None,
        fees_by_currency=fees_by_currency,
        unconverted_fee_currencies=unconv_currencies,
        fee_degraded_reason=fee_degraded_reason,
        realized_pnl=_fmt_dec(realized),
        fee_to_profit_ratio=fee_ratio,
        fee_ratio_hidden_reason=hidden_reason,
        closed_lot_count=lot_count,
        win_lot_count=len(win_lots),
        loss_lot_count=len(loss_lots),
        win_rate=win_rate,
        avg_holding_days_all=avg_all,
        avg_holding_days_win=avg_win,
        avg_holding_days_loss=avg_loss,
    )


def compute_behavior_checkup(
    snap: AnalyticsSnapshot,
) -> tuple[BehaviorData, list[EvidenceRef]]:
    """Compute A4 behavior checkup strictly inside `REPEATABLE READ READ ONLY` (zero writes/network)."""
    owner = snap.owner_id
    cur = snap.currency.upper()
    date_from = snap.date_from
    date_to = snap.date_to
    today_bj = pnl_calendar.bj_today()

    def _run(session) -> tuple[BehaviorData, list[EvidenceRef]]:
        assert_snapshot_live_version_consistent(session, snap)
        accounts = {
            a.id: a
            for a in session.scalars(select(db.Account).where(db.Account.owner_id == owner)).all()
        }
        mapping_index = sm.load_owner_symbol_mapping_index(session, owner)

        excluded_reverted = 0
        excluded_non_executed = 0
        excluded_baseline = 0
        missing_cost_or_time = 0
        ro_total = 0
        ro_buy = 0
        ro_sell = 0

        all_trades: list[_TradeEvent] = []
        seen_action_ids: set[str] = set()

        # 1. Ledger events (`events` table, owner-scoped, preserving exact account_id!)
        ev_rows = list(
            session.scalars(
                select(db.Event)
                .where(db.Event.owner_id == owner, db.Event.currency == cur)
                .order_by(db.Event.occurred_at.asc(), db.Event.id.asc())
            )
        )
        for ev in ev_rows:
            dt_bj = _parse_dt_bj(ev.occurred_at)
            d_bj = dt_bj.date() if dt_bj is not None else None
            in_win = d_bj is not None and (date_from <= d_bj <= date_to)
            if d_bj is not None and d_bj > date_to:
                continue

            if not bool(ev.active):
                if in_win:
                    excluded_reverted += 1
                continue
            act = _normalize_action(ev.kind)
            if act == 'baseline':
                if in_win:
                    excluded_baseline += 1
                continue
            if act not in {'buy', 'sell'}:
                continue
            sym = str(ev.symbol or '').strip().upper()
            if not sym or sym == cur:
                continue

            acct = accounts.get(ev.account_id)
            plat = str(acct.platform or '').upper() if acct else ''
            atype = 'crypto' if (plat in {'OKX', 'BINANCE'} or cur in {'USDT', 'USDC'}) else (
                'fund' if plat in {'ALIPAY', '支付宝', '天天基金'} else 'stock'
            )
            rmap = mapping_index.resolve(
                account_id=ev.account_id,
                raw_symbol=sym,
                currency=cur,
                asset_type_hint=atype,
            )
            mkt = rmap.market
            msym = rmap.provider_symbol
            ev_meta = ev.evidence if isinstance(ev.evidence, dict) else {}
            if ev_meta.get('record_only'):
                if in_win:
                    ro_total += 1
                    if act == 'buy':
                        ro_buy += 1
                    elif act == 'sell':
                        ro_sell += 1
                continue
            ik, il = _normalize_intent(ev_meta.get('intent_tag'))

            qty = _d(ev.quantity)
            px = _d(ev.price)
            raw_fee = ev.fee
            parsed_fee = _d(raw_fee)
            fee_invalid = (raw_fee not in (None, '')) and (parsed_fee is None)
            fee = parsed_fee if parsed_fee is not None else Decimal(0)
            fee_cur = str(ev.fee_currency or cur).strip().upper()

            if d_bj is None or qty is None or qty <= 0 or px is None or px <= 0:
                if in_win:
                    missing_cost_or_time += 1
                continue

            all_trades.append(
                _TradeEvent(
                    row_id=f'ev:{ev.id}',
                    account_key=f'acct:{ev.account_id}',
                    symbol=sym,
                    market=mkt,
                    market_symbol=msym,
                    currency=cur,
                    action=act,
                    occurred_at=dt_bj,
                    occurred_date=d_bj,
                    quantity=qty,
                    price=px,
                    fee=fee,
                    fee_currency=fee_cur,
                    intent_key=ik,
                    intent_label=il,
                    bucket='manual',
                    in_window=in_win,
                    legacy_bar_symbols=rmap.legacy_bar_symbols,
                    fee_conversion_ok=not fee_invalid,
                    fee_conversion_reason='invalid_fee_value' if fee_invalid else None,
                )
            )

        # 2. Position actions (`pos_actions:{owner}`), deduplicating DCA by action_id
        dca_execs = load_dca_execs(session, owner)
        dca_by_action_id = {
            str(de.get('action_id') or '').strip(): de
            for de in dca_execs
            if str(de.get('action_id') or '').strip()
        }

        for act_row in load_position_actions(session, owner):
            aid = str(act_row.get('id') or '').strip()
            if aid:
                seen_action_ids.add(aid)
            if str(act_row.get('currency') or '').strip().upper() != cur:
                continue
            dt_bj = _parse_dt_bj(act_row.get('occurred_at') or act_row.get('created_at'))
            d_bj = dt_bj.date() if dt_bj is not None else None
            in_win = d_bj is not None and (date_from <= d_bj <= date_to)
            if d_bj is not None and d_bj > date_to:
                continue

            norm_act = _normalize_action(str(act_row.get('action_type') or act_row.get('kind') or ''))
            if act_row.get('reverted'):
                if in_win:
                    excluded_reverted += 1
                continue
            if norm_act == 'baseline':
                if in_win:
                    excluded_baseline += 1
                continue
            if act_row.get('record_only'):
                if in_win:
                    ro_total += 1
                    if norm_act == 'buy':
                        ro_buy += 1
                    elif norm_act == 'sell':
                        ro_sell += 1
                continue
            if (
                str(act_row.get('settlement_status') or '').lower() == 'in_transit'
                or str(act_row.get('status') or '').strip().lower() in _NON_EXECUTED_DCA
            ):
                if in_win:
                    excluded_non_executed += 1
                continue
            if norm_act not in {'buy', 'sell'}:
                continue

            sym = str(act_row.get('symbol') or '').strip().upper()
            if not sym or sym == cur:
                continue

            linked_dca = dca_by_action_id.get(aid) if aid else None
            is_dca = bool(linked_dca is not None or act_row.get('dca_plan_id'))
            bucket = 'dca' if is_dca else 'manual'
            atype = str(act_row.get('asset_type') or 'stock').lower()
            pa_acct_id = str(act_row.get('account_id') or '').strip() or None
            rmap = mapping_index.resolve(
                account_id=pa_acct_id,
                raw_symbol=sym,
                currency=cur,
                market_hint=act_row.get('market'),
                asset_type_hint=atype,
                explicit_market_symbol=act_row.get('market_symbol'),
            )
            mkt = rmap.market
            msym = rmap.provider_symbol
            raw_intent = act_row.get('intent_tag') or ('dca' if is_dca else '')
            ik, il = _normalize_intent(raw_intent)

            qty = _d(act_row.get('quantity'))
            px = _d(act_row.get('price'))
            amt = _d(act_row.get('amount'))
            if (px is None or px <= 0) and qty is not None and qty > 0 and amt is not None and amt > 0:
                px = amt / qty
            raw_fee = act_row.get('fee')
            parsed_fee = _d(raw_fee)
            fee_invalid = (raw_fee not in (None, '')) and (parsed_fee is None)
            fee = parsed_fee if parsed_fee is not None else Decimal(0)
            fee_cur = str(act_row.get('fee_currency') or cur).strip().upper()

            if d_bj is None or qty is None or qty <= 0 or px is None or px <= 0:
                if in_win:
                    missing_cost_or_time += 1
                continue

            acct_key = f'pa:{str(act_row.get("account_id") or act_row.get("platform") or "manual").strip()}'
            all_trades.append(
                _TradeEvent(
                    row_id=f'pa:{aid or len(all_trades)}',
                    account_key=acct_key,
                    symbol=sym,
                    market=mkt,
                    market_symbol=msym,
                    currency=cur,
                    action=norm_act,
                    occurred_at=dt_bj,
                    occurred_date=d_bj,
                    quantity=qty,
                    price=px,
                    fee=fee,
                    fee_currency=fee_cur,
                    intent_key=ik,
                    intent_label=il,
                    bucket=bucket,
                    in_window=in_win,
                    legacy_bar_symbols=rmap.legacy_bar_symbols,
                    fee_conversion_ok=not fee_invalid,
                    fee_conversion_reason='invalid_fee_value' if fee_invalid else None,
                )
            )

        # 3. Standalone DCA executions whose `action_id` is NOT already in `pos_actions`
        for de in dca_execs:
            aid = str(de.get('action_id') or '').strip()
            if aid and aid in seen_action_ids:
                continue
            if str(de.get('currency') or '').strip().upper() != cur:
                continue
            dt_raw = (
                de.get('confirmed_at')
                or de.get('deducted_at')
                or de.get('occurred_at')
                or de.get('executed_at')
                or de.get('effective_date')
                or de.get('scheduled_date')
            )
            dt_bj = _parse_dt_bj(dt_raw)
            d_bj = dt_bj.date() if dt_bj is not None else None
            in_win = d_bj is not None and (date_from <= d_bj <= date_to)
            if d_bj is not None and d_bj > date_to:
                continue

            raw_st = str(de.get('status') or '').strip().lower()
            if de.get('reverted') or raw_st == 'reverted':
                if in_win:
                    excluded_reverted += 1
                continue
            if de.get('record_only'):
                if in_win:
                    ro_total += 1
                    ro_buy += 1
                continue
            if raw_st in _NON_EXECUTED_DCA:
                if in_win:
                    excluded_non_executed += 1
                continue

            sym = str(de.get('symbol') or '').strip().upper()
            if not sym or sym == cur:
                continue
            atype = str(de.get('asset_type') or 'fund').lower()
            de_acct_id = str(de.get('account_id') or '').strip() or None
            rmap = mapping_index.resolve(
                account_id=de_acct_id,
                raw_symbol=sym,
                currency=cur,
                market_hint=de.get('market'),
                asset_type_hint=atype,
                explicit_market_symbol=de.get('market_symbol'),
            )
            mkt = rmap.market
            msym = rmap.provider_symbol
            ik, il = _normalize_intent(de.get('intent_tag') or 'dca')

            qty = _d(de.get('confirmed_quantity') if de.get('confirmed_quantity') not in (None, '') else de.get('quantity'))
            px = _d(de.get('confirmed_price') if de.get('confirmed_price') not in (None, '') else de.get('price'))
            amt = _d(de.get('amount'))
            if (px is None or px <= 0) and qty is not None and qty > 0 and amt is not None and amt > 0:
                px = amt / qty
            raw_fee = de.get('fee')
            parsed_fee = _d(raw_fee)
            fee_invalid = (raw_fee not in (None, '')) and (parsed_fee is None)
            fee = parsed_fee if parsed_fee is not None else Decimal(0)
            fee_cur = str(de.get('fee_currency') or cur).strip().upper()

            if d_bj is None or qty is None or qty <= 0 or px is None or px <= 0:
                if in_win:
                    missing_cost_or_time += 1
                continue

            acct_key = f'dca:{str(de.get("account_id") or de.get("platform") or "dca").strip()}'
            all_trades.append(
                _TradeEvent(
                    row_id=f'dca:{de.get("id") or len(all_trades)}',
                    account_key=acct_key,
                    symbol=sym,
                    market=mkt,
                    market_symbol=msym,
                    currency=cur,
                    action='buy',
                    occurred_at=dt_bj,
                    occurred_date=d_bj,
                    quantity=qty,
                    price=px,
                    fee=fee,
                    fee_currency=fee_cur,
                    intent_key=ik,
                    intent_label=il,
                    bucket='dca',
                    in_window=in_win,
                    legacy_bar_symbols=rmap.legacy_bar_symbols,
                    fee_conversion_ok=not fee_invalid,
                    fee_conversion_reason='invalid_fee_value' if fee_invalid else None,
                )
            )

        # Sort chronologically (stable tie-breaker: buy before sell on identical timestamp, then row_id)
        all_trades.sort(
            key=lambda t: (
                t.occurred_at.timestamp() if t.occurred_at else 0.0,
                0 if t.action == 'buy' else 1,
                t.row_id,
            )
        )

        # 3b. Resolve cross-currency fees strictly via verified historical FX (including pre-window buys!)
        fx_day_cache: dict[date, tuple[dict[str, Any] | None, str | None]] = {}
        with localcontext() as ctx:
            ctx.prec = 64
            for tr in all_trades:
                if not tr.fee_conversion_ok:
                    tr.fee_in_trade_cur = None
                    continue
                if tr.fee == 0 or tr.fee_currency == cur:
                    tr.fee_in_trade_cur = tr.fee
                    tr.fee_conversion_ok = True
                    tr.fee_conversion_reason = None
                    continue
                if tr.occurred_date is None:
                    tr.fee_in_trade_cur = None
                    tr.fee_conversion_ok = False
                    tr.fee_conversion_reason = 'missing_trade_date_for_fx'
                    continue
                if tr.occurred_date not in fx_day_cache:
                    fx_day_cache[tr.occurred_date] = pe.get_verified_historical_fx(
                        session, tr.occurred_date, allow_fetch=False
                    )
                fx_snap, fx_err = fx_day_cache[tr.occurred_date]
                if fx_snap is None or fx_err is not None:
                    tr.fee_in_trade_cur = None
                    tr.fee_conversion_ok = False
                    tr.fee_conversion_reason = fx_err or 'missing_historical_fx'
                    continue
                est_curs = {str(c).strip().upper() for c in (fx_snap.get('estimated_currencies') or [])}
                if tr.fee_currency in est_curs or cur in est_curs:
                    tr.fee_in_trade_cur = None
                    tr.fee_conversion_ok = False
                    tr.fee_conversion_reason = 'estimated_fee_currency_fx_rate'
                    continue
                rate = fx_mod.cross_rate(tr.fee_currency, cur, fx_snap.get('rates') or {})
                if rate is None or rate <= 0:
                    tr.fee_in_trade_cur = None
                    tr.fee_conversion_ok = False
                    tr.fee_conversion_reason = 'missing_fee_currency_fx_rate'
                    continue
                tr.fee_in_trade_cur = tr.fee * rate
                tr.fee_conversion_ok = True
                tr.fee_conversion_reason = None

        # 4. Strict FIFO matching per `(owner, account_key, symbol, currency)`
        lot_queues: dict[tuple[str, str, str], deque[_FifoLot]] = defaultdict(deque)
        window_closed_lots: list[_ClosedLotSlice] = []
        unmatched_sell_count = 0
        unmatched_sell_qty = Decimal(0)
        partial_sell_count = 0

        with localcontext() as ctx:
            ctx.prec = 64
            for tr in all_trades:
                assert tr.quantity is not None and tr.price is not None and tr.occurred_date is not None
                pair_key = (tr.account_key, tr.symbol, tr.currency)

                if tr.action == 'buy':
                    if tr.fee_conversion_ok and tr.fee_in_trade_cur is not None:
                        unit_cost: Decimal | None = (tr.quantity * tr.price + tr.fee_in_trade_cur) / tr.quantity
                        lot_queues[pair_key].append(
                            _FifoLot(
                                initial_qty=tr.quantity,
                                remaining_qty=tr.quantity,
                                unit_cost=unit_cost,
                                bought_date=tr.occurred_date,
                                intent_key=tr.intent_key,
                                intent_label=tr.intent_label,
                                market=tr.market,
                                bucket=tr.bucket,
                                fee_unconverted=False,
                            )
                        )
                    else:
                        lot_queues[pair_key].append(
                            _FifoLot(
                                initial_qty=tr.quantity,
                                remaining_qty=tr.quantity,
                                unit_cost=None,
                                bought_date=tr.occurred_date,
                                intent_key=tr.intent_key,
                                intent_label=tr.intent_label,
                                market=tr.market,
                                bucket=tr.bucket,
                                fee_unconverted=True,
                                fee_unconverted_reason=tr.fee_conversion_reason,
                                fee_unconverted_currency=tr.fee_currency,
                            )
                        )
                else:
                    rem_sell = tr.quantity
                    queue = lot_queues[pair_key]
                    matched_any = False
                    while rem_sell > Decimal('0.00000001') and queue:
                        lot = queue[0]
                        matched_qty = min(rem_sell, lot.remaining_qty)
                        lot.remaining_qty -= matched_qty
                        rem_sell -= matched_qty
                        matched_any = True
                        is_partial = (lot.remaining_qty > Decimal('0.00000001')) or (matched_qty < tr.quantity)
                        if lot.remaining_qty <= Decimal('0.00000001'):
                            queue.popleft()

                        if tr.in_window:
                            if is_partial:
                                partial_sell_count += 1
                            hold_days = max(0, (tr.occurred_date - lot.bought_date).days)
                            # Attribute closed lot to sell's intent if provided, else buy lot's intent
                            eff_ik = tr.intent_key if tr.intent_key != _UNTAGGED_KEY else lot.intent_key
                            eff_il = tr.intent_label if tr.intent_key != _UNTAGGED_KEY else lot.intent_label
                            if (
                                lot.fee_unconverted
                                or lot.unit_cost is None
                                or not tr.fee_conversion_ok
                                or tr.fee_in_trade_cur is None
                            ):
                                unconv_curs = tuple(
                                    sorted(
                                        {
                                            c
                                            for c in (
                                                lot.fee_unconverted_currency,
                                                tr.fee_currency if not tr.fee_conversion_ok else None,
                                            )
                                            if c
                                        }
                                    )
                                )
                                unconv_reason = (
                                    tr.fee_conversion_reason
                                    if not tr.fee_conversion_ok
                                    else lot.fee_unconverted_reason
                                )
                                window_closed_lots.append(
                                    _ClosedLotSlice(
                                        market=tr.market,
                                        intent_key=eff_ik,
                                        intent_label=eff_il,
                                        bucket=tr.bucket,
                                        holding_days=hold_days,
                                        pnl=None,
                                        is_partial=is_partial,
                                        fee_unconverted=True,
                                        fee_unconverted_reason=unconv_reason,
                                        fee_unconverted_currencies=unconv_curs,
                                    )
                                )
                            else:
                                pro_sell_fee = tr.fee_in_trade_cur * (matched_qty / tr.quantity)
                                slice_pnl = (matched_qty * tr.price - pro_sell_fee) - (matched_qty * lot.unit_cost)
                                window_closed_lots.append(
                                    _ClosedLotSlice(
                                        market=tr.market,
                                        intent_key=eff_ik,
                                        intent_label=eff_il,
                                        bucket=tr.bucket,
                                        holding_days=hold_days,
                                        pnl=slice_pnl,
                                        is_partial=is_partial,
                                        fee_unconverted=False,
                                    )
                                )

                    if rem_sell > Decimal('0.00000001') and tr.in_window:
                        unmatched_sell_count += 1
                        unmatched_sell_qty += rem_sell
                        if matched_any:
                            partial_sell_count += 1

        # 5. Aggregate groups inside `[date_from, date_to]`
        window_trades = [t for t in all_trades if t.in_window]
        overall = _build_group_metrics('all', '全部已执行交易', window_trades, window_closed_lots, cur)

        bucket_labels = {'manual': '手动操作', 'dca': '自动定投'}
        by_bucket = [
            _build_group_metrics(
                bk,
                bucket_labels[bk],
                [t for t in window_trades if t.bucket == bk],
                [c for c in window_closed_lots if c.bucket == bk],
                cur,
            )
            for bk in ('manual', 'dca')
            if any(t.bucket == bk for t in window_trades) or any(c.bucket == bk for c in window_closed_lots)
        ]

        markets = sorted({t.market for t in window_trades} | {c.market for c in window_closed_lots})
        by_market = [
            _build_group_metrics(
                mkt,
                mkt,
                [t for t in window_trades if t.market == mkt],
                [c for c in window_closed_lots if c.market == mkt],
                cur,
            )
            for mkt in markets
        ]

        intent_map: dict[str, str] = {}
        for t in window_trades:
            intent_map[t.intent_key] = t.intent_label
        for c in window_closed_lots:
            intent_map[c.intent_key] = c.intent_label
        intent_keys = sorted(intent_map.keys(), key=lambda k: (1 if k == _UNTAGGED_KEY else 0, k))
        by_intent = [
            _build_group_metrics(
                ik,
                intent_map[ik],
                [t for t in window_trades if t.intent_key == ik],
                [c for c in window_closed_lots if c.intent_key == ik],
                cur,
            )
            for ik in intent_keys
        ]

        # 6. Post-trade +7 / +30 valid trading-day consistent-price-basis replay (read-only!)
        bars_cache: dict[tuple[str, str | None, tuple[str, ...]], dict[date, db.HistoricalPriceBar]] = {}
        for tr in window_trades:
            fk = (tr.market, tr.market_symbol, tr.legacy_bar_symbols)
            if fk not in bars_cache:
                max_target = _nth_valid_trading_day(tr.market, date_to, max(_REPLAY_HORIZONS))
                bars_cache[fk] = sm.load_bars_for_mapping(
                    session,
                    market=tr.market,
                    provider_symbol=tr.market_symbol,
                    legacy_bar_symbols=tr.legacy_bar_symbols,
                    currency=tr.currency,
                    date_from=date_from - timedelta(days=2),
                    date_to=min(max_target, today_bj),
                )

        replay_summaries: list[BehaviorReplayHorizonSummary] = []
        for action_kind in ('buy', 'sell'):
            act_trades = [t for t in window_trades if t.action == action_kind]
            for horizon in _REPLAY_HORIZONS:
                evaluated_rets: list[Decimal] = []
                unmatured = 0
                missing_px = 0
                bases_used: set[str] = set()

                for tr in act_trades:
                    assert tr.occurred_date is not None
                    sym_bars = bars_cache.get((tr.market, tr.market_symbol, tr.legacy_bar_symbols), {})
                    rep = compute_single_trade_replay(
                        market=tr.market,
                        occurred_at=tr.occurred_at,
                        occurred_date=tr.occurred_date,
                        horizon_trading_days=horizon,
                        sym_bars=sym_bars,
                        today_bj=today_bj,
                    )
                    if rep.status == 'not_matured':
                        unmatured += 1
                    elif rep.status == 'available' and rep.return_pct is not None:
                        evaluated_rets.append(Decimal(rep.return_pct))
                        if rep.price_basis:
                            bases_used.add(rep.price_basis)
                    else:
                        missing_px += 1

                avg_r: str | None = None
                med_r: str | None = None
                pos_r: str | None = None
                if evaluated_rets:
                    s_rets = sorted(evaluated_rets)
                    n_ev = len(s_rets)
                    avg_r = _fmt_dec(sum(s_rets, Decimal(0)) / Decimal(n_ev), 6)
                    mid_v = (
                        s_rets[n_ev // 2]
                        if n_ev % 2 == 1
                        else (s_rets[n_ev // 2 - 1] + s_rets[n_ev // 2]) / Decimal(2)
                    )
                    med_r = _fmt_dec(mid_v, 6)
                    pos_c = sum(1 for r in s_rets if r > 0)
                    pos_r = _fmt_dec(Decimal(pos_c) / Decimal(n_ev), 4)

                replay_summaries.append(
                    BehaviorReplayHorizonSummary(
                        action=action_kind,
                        horizon_trading_days=horizon,
                        eligible_count=len(act_trades),
                        evaluated_count=len(evaluated_rets),
                        unmatured_count=unmatured,
                        missing_price_count=missing_px,
                        price_basis_used=sorted(bases_used),
                        avg_return=avg_r,
                        median_return=med_r,
                        positive_rate=pos_r,
                    )
                )

        manual_count = sum(1 for t in window_trades if t.bucket == 'manual')
        dca_count = sum(1 for t in window_trades if t.bucket == 'dca')
        unconverted_fee_trade_count = sum(1 for t in window_trades if not t.fee_conversion_ok)
        unconverted_fee_lot_count = sum(1 for c in window_closed_lots if c.fee_unconverted)

        data = BehaviorData(
            total_executed_trades=len(window_trades),
            manual_trade_count=manual_count,
            dca_trade_count=dca_count,
            closed_lot_count=overall.closed_lot_count,
            win_lot_count=overall.win_lot_count,
            loss_lot_count=overall.loss_lot_count,
            total_fees=overall.total_fees,
            fees_by_currency=overall.fees_by_currency,
            unconverted_fee_currencies=overall.unconverted_fee_currencies,
            fee_degraded_reason=overall.fee_degraded_reason,
            total_realized_pnl=overall.realized_pnl,
            fee_to_profit_ratio=overall.fee_to_profit_ratio,
            fee_ratio_hidden_reason=overall.fee_ratio_hidden_reason,
            avg_holding_days_all=overall.avg_holding_days_all,
            avg_holding_days_win=overall.avg_holding_days_win,
            avg_holding_days_loss=overall.avg_holding_days_loss,
            by_bucket=by_bucket,
            by_market=by_market,
            by_intent=by_intent,
            replay_summaries=replay_summaries,
            record_only=BehaviorRecordOnlySummary(
                count=ro_total,
                buy_count=ro_buy,
                sell_count=ro_sell,
            ),
            incomplete=BehaviorIncompleteSummary(
                unmatched_sell_count=unmatched_sell_count,
                unmatched_sell_quantity=_fmt_dec(unmatched_sell_qty) or '0',
                missing_cost_or_time_count=missing_cost_or_time,
                partial_sell_count=partial_sell_count,
                excluded_reverted_count=excluded_reverted,
                excluded_non_executed_count=excluded_non_executed,
                excluded_baseline_count=excluded_baseline,
                unconverted_fee_trade_count=unconverted_fee_trade_count,
                unconverted_fee_lot_count=unconverted_fee_lot_count,
                unconverted_fee_currencies=overall.unconverted_fee_currencies,
            ),
        )
        refs = [
            EvidenceRef(
                id=f'beh:fifo:{date_from.isoformat()}:{date_to.isoformat()}:{cur}',
                metric='behavior_fifo',
                kind='fifo_lot_matching',
                amount=overall.realized_pnl,
                note=f'已执行 {len(window_trades)} 笔（手动 {manual_count} / 定投 {dca_count}），已平仓 FIFO 批次 {overall.closed_lot_count} 组',
            )
        ]
        return data, refs

    return run_readonly_analytics_session(owner, _run)
