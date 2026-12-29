"""Step 10.1, 10.2 & 10.5 read-only single-account reconstruction and US-equity USD light-merge.

Invariants:
- 10.1: Market classification NEVER infers US equity solely from USD or fund solely from CNY.
  Mixed-market accounts report whole-account return + per-market contribution without splitting cash.
- 10.2: Single-account read-only reconstruction filters `db.Event` by `(owner_id, account_id, Event.currency)`
  — NEVER mixes in global `portfolio_cash:{owner}` and NEVER hard-locks to `Account.currency`.
  Pure read-only: NEVER writes to `DailyPnlRow` or overwrites whole-portfolio settlements.
- 10.5: US-equity USD light-merge sums daily NAV, external net flow, and net PnL across complete
  USD US-equity accounts (IBKR + moomoo), applies confirmed manual internal transfer in-transit
  adjustments ONLY when both legs are in scope, pauses merged net_flow/TWR/drawdown when suspected
  unconfirmed transfers exist, splits incomplete accounts into `pending_accounts` (never pretending
  a partial subtotal is full US equity), and computes merged TWR & max drawdown from the merged
  daily equity path (never averaging account returns).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .. import db
from ..ingestion.broker_statement import compute_account_statement_coverage
from ..manual_holdings import decimal_text, parse_unassigned_currency
from ..position_events import load_dca_execs, load_position_actions
from . import price_evidence as pe
from . import symbol_mapping as sm
from .internal_transfers import (
    compute_in_transit_adjustments,
    detect_suspected_transfers,
    list_transfer_pairs_with_liveness,
)
from .schemas import CALCULATION_VERSION

BJ_TZ = ZoneInfo('Asia/Shanghai')
DATA_SOURCE_SCOPED_READONLY = 'step10_scoped_readonly'
GRANULARITY_SCOPED_READONLY = 'scoped_readonly'

_US_EQUITY_PLATFORMS = ('ibkr', 'interactive', 'moomoo', 'futu', 'tiger', 'schwab', 'fidelity', 'webull', 'firstrade')
_CRYPTO_PLATFORMS = ('okx', 'binance', 'coinbase', 'kraken', 'bybit', 'bitget')
_FUND_PLATFORMS = ('alipay', 'ant', 'tiantian', '支付宝', '天天基金', '蚂蚁')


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


def _date_list(date_from: date, date_to: date) -> list[date]:
    if date_to < date_from:
        return []
    return [date_from + timedelta(days=i) for i in range((date_to - date_from).days + 1)]


def _parse_iso_bj(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo else raw.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, 0, 0, 0, tzinfo=BJ_TZ)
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
            return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=BJ_TZ)
        except ValueError:
            return None


def classify_account_market(platform: str | None, asset_markets: set[str] | None = None) -> str:
    """Step 10.1 strict market classification (NEVER guesses US equity from USD or fund from CNY!)."""
    p = str(platform or '').strip().lower()
    if any(tok in p for tok in _US_EQUITY_PLATFORMS):
        return 'us_equity'
    if any(tok in p for tok in _CRYPTO_PLATFORMS):
        return 'crypto_spot'
    if any(tok in p for tok in _FUND_PLATFORMS):
        return 'fund_watch'
    mkts = {str(m).strip().upper() for m in (asset_markets or set()) if str(m).strip()}
    if mkts == {'US'}:
        return 'us_equity'
    if mkts == {'CRYPTO'}:
        return 'crypto_spot'
    if mkts and mkts.issubset({'CN_FUND', 'FUND'}):
        return 'fund_watch'
    return 'all'


def _infer_asset_market(symbol: str, currency: str, platform: str | None) -> str:
    s = str(symbol or '').strip().upper()
    cur = str(currency or '').strip().upper()
    p = str(platform or '').strip().lower()
    if any(tok in p for tok in _CRYPTO_PLATFORMS) or cur in {'USDT', 'USDC'}:
        return 'CRYPTO'
    if any(tok in p for tok in _FUND_PLATFORMS):
        return 'CN_FUND'
    if s.endswith('.HK') or cur == 'HKD':
        return 'HK'
    if s.endswith('.SS') or s.endswith('.SZ') or (s.isdigit() and len(s) == 6):
        return 'CN_A'
    if any(tok in p for tok in _US_EQUITY_PLATFORMS) and cur == 'USD':
        return 'US'
    return 'US' if (s.isalpha() and 1 <= len(s) <= 5 and cur == 'USD') else 'OTHER'


def list_available_scopes(session, owner: str) -> dict[str, Any]:
    """Step 10.1 scope discovery: lists market tabs, accounts, currencies, US-equity USD candidates,
    and explicitly separates unassigned holdings / global `portfolio_cash`."""
    accounts = list(
        session.scalars(select(db.Account).where(db.Account.owner_id == owner).order_by(db.Account.name.asc()))
    )
    acct_ids = {a.id for a in accounts}

    # Discover actual currencies & markets per account from Event + ManualSnapshot (NOT hard-locked to Account.currency!)
    curs_by_acct: dict[str, set[str]] = defaultdict(set)
    mkts_by_acct: dict[str, set[str]] = defaultdict(set)
    unassigned_event_count = 0
    for ev in session.scalars(select(db.Event).where(db.Event.owner_id == owner, db.Event.active == 1)):
        cur_u = str(ev.currency or '').strip().upper()
        if ev.account_id and ev.account_id in acct_ids:
            if cur_u:
                curs_by_acct[ev.account_id].add(cur_u)
            if ev.kind in {'BUY', 'SELL', 'OPENING'} and ev.symbol and ev.symbol.strip().upper() != cur_u:
                acct_plat = next((a.platform for a in accounts if a.id == ev.account_id), '')
                mkts_by_acct[ev.account_id].add(_infer_asset_market(ev.symbol, cur_u, acct_plat))
        else:
            unassigned_event_count += 1

    unassigned_snap_count = 0
    for ms in session.scalars(select(db.ManualSnapshot).where(db.ManualSnapshot.owner_id == owner)):
        if getattr(ms, 'archived', False):
            continue
        aid = str(ms.account_id or '').strip()
        if aid and aid in acct_ids:
            m_u = str(ms.market or '').strip().upper()
            if m_u:
                mkts_by_acct[aid].add(m_u)
            ms_cur = str(getattr(ms, 'currency', None) or '').strip().upper()
            if ms_cur:
                curs_by_acct[aid].add(ms_cur)
        elif parse_unassigned_currency(aid) is not None or not aid:
            unassigned_snap_count += 1

    global_cash_row = session.scalar(select(db.Setting).where(db.Setting.key == f'portfolio_cash:{owner}'))
    global_cash_currencies: list[str] = []
    if global_cash_row is not None and isinstance(global_cash_row.value, dict):
        for k, v in global_cash_row.value.items():
            d_v = _to_dec(v)
            if d_v is not None and d_v != 0:
                global_cash_currencies.append(str(k).strip().upper())

    account_items: list[dict[str, Any]] = []
    us_equity_usd_account_ids: list[str] = []
    for a in accounts:
        a_curs = sorted(curs_by_acct.get(a.id, set()) | ({str(a.currency).strip().upper()} if a.currency else set()))
        a_mkts = sorted(mkts_by_acct.get(a.id, set()))
        mkt_group = classify_account_market(a.platform, set(a_mkts))
        us_usd_ok = bool(mkt_group == 'us_equity' and 'USD' in a_curs)
        if us_usd_ok:
            us_equity_usd_account_ids.append(a.id)
        account_items.append({
            'account_id': a.id,
            'name': a.name,
            'platform': a.platform or '',
            'default_currency': str(a.currency or '').strip().upper(),
            'currencies': a_curs,
            'markets': a_mkts,
            'is_mixed_market': len(a_mkts) > 1,
            'market_group': mkt_group,
            'us_equity_usd_eligible': us_usd_ok,
        })

    return {
        'market_views': [
            {'id': 'us_equity', 'label': '美股'},
            {'id': 'crypto_spot', 'label': '加密现货'},
            {'id': 'fund_watch', 'label': '基金观察'},
            {'id': 'all', 'label': '全组合'},
        ],
        'accounts': account_items,
        'us_equity_usd_account_ids': us_equity_usd_account_ids,
        'unassigned_and_global_cash': {
            'unassigned_event_count': unassigned_event_count,
            'unassigned_snapshot_count': unassigned_snap_count,
            'global_portfolio_cash_currencies': sorted(global_cash_currencies),
            'note': '无归属持仓与全局手填现金仅计入「全组合」，绝不混入单账户或美股 USD 轻合并。',
        },
    }


def replay_single_account_daily_range(
    session,
    owner: str,
    account_id: str,
    currency: str,
    date_from: date,
    date_to: date,
    *,
    extra_bars: list[pe.PriceBarRecord] | None = None,
) -> dict[str, Any]:
    """Step 10.2 pure read-only single-account daily reconstruction.

    - Strictly isolated by `owner + account_id + Event.currency` (NEVER reads `portfolio_cash:{owner}`,
      NEVER hard-locks to `Account.currency`).
    - Shares public `HistoricalPriceBar`s via `symbol_mapping` + `price_evidence`.
    - Never writes to DB (`DailyPnlRow` or `Setting`).
    """
    acct = session.scalar(select(db.Account).where(db.Account.owner_id == owner, db.Account.id == account_id))
    if acct is None:
        raise KeyError('未找到该账户或无权访问（跨用户已拒绝）。')

    cur = currency.strip().upper()
    # 1. Load ONLY this account's active Events in `Event.currency == cur`!
    events = list(
        session.scalars(
            select(db.Event)
            .where(
                db.Event.owner_id == owner,
                db.Event.account_id == account_id,
                db.Event.currency == cur,
                db.Event.active == 1,
            )
            .order_by(db.Event.occurred_at.asc(), db.Event.id.asc())
        )
    )
    # Filter to <= date_to (BJ date) and ensure OPENING events always precede same-day trades/cashflows
    events = [e for e in events if e.occurred_at.astimezone(BJ_TZ).date() <= date_to]
    events.sort(key=lambda e: (e.occurred_at.astimezone(BJ_TZ).date(), 0 if e.kind == 'OPENING' else 1, e.occurred_at, e.id))

    # 2. Load ONLY this account's non-archived ManualSnapshots in matching currency (or account default cur)
    all_snaps = list(
        session.scalars(
            select(db.ManualSnapshot)
            .where(db.ManualSnapshot.owner_id == owner, db.ManualSnapshot.account_id == account_id)
            .order_by(db.ManualSnapshot.as_of.asc(), db.ManualSnapshot.id.asc())
        )
    )
    manual_snaps: list[db.ManualSnapshot] = []
    for ms in all_snaps:
        if getattr(ms, 'archived', False):
            continue
        ms_cur = str(getattr(ms, 'currency', None) or acct.currency or '').strip().upper()
        if ms_cur != cur:
            continue
        if ms.as_of.astimezone(BJ_TZ).date() <= date_to:
            manual_snaps.append(ms)

    # 3. Load ONLY this account's active position_actions & dca_execs in `cur`
    actions = [
        a for a in load_position_actions(session, owner)
        if not a.get('reverted')
        and not a.get('record_only')
        and str(a.get('account_id') or '') == account_id
        and str(a.get('currency') or '').strip().upper() == cur
    ]
    dca_execs = [
        x for x in load_dca_execs(session, owner)
        if str(x.get('account_id') or '') == account_id
        and str(x.get('currency') or '').strip().upper() == cur
        and str(x.get('status') or '') == 'settled'
    ]

    # 4. Detect first verifiable date & unrecoverable openings
    #    Strict guards:
    #    - First BUY without prior OPENING/DEPOSIT (negative cash) -> unrecoverable (NEVER assume opening cash=0!)
    #    - Oversell (negative share quantity) -> unrecoverable (NEVER ignore!)
    #    - Unknown fee (`ev.fee is None`) -> NEVER coerce to 0!
    unrecoverable: list[str] = []
    earliest_dates: list[date] = []
    sim_cash = Decimal(0)
    sim_shares: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    for ev in events:
        d_bj = ev.occurred_at.astimezone(BJ_TZ).date()
        earliest_dates.append(d_bj)
        sym = str(ev.symbol or '').strip().upper()
        q = _to_dec(ev.quantity)
        p = _to_dec(ev.price)
        f = _to_dec(ev.fee)
        if ev.kind in {'BUY', 'SELL'} and ev.fee is None:
            unrecoverable.append(f'标的 {sym} 在 {d_bj.isoformat()} 缺少手续费，严禁补零。')
            continue
        f_v = f or Decimal(0)
        q_v = q or Decimal(0)
        p_v = p or Decimal(0)
        if ev.kind == 'OPENING':
            if sym == cur or not sym:
                sim_cash += q_v
            else:
                sim_shares[sym] += q_v
        elif ev.kind == 'DEPOSIT' or ev.kind == 'DIVIDEND':
            sim_cash += q_v
        elif ev.kind == 'WITHDRAWAL' or ev.kind == 'FEE':
            sim_cash -= q_v
            if sim_cash < -Decimal('0.02'):
                unrecoverable.append(f'{d_bj.isoformat()} 现金余额为负（{sim_cash}），缺少期初资金基线（不可假定期初现金为 0）。')
        elif ev.kind == 'BUY':
            sim_cash -= (q_v * p_v + f_v)
            sim_shares[sym] += q_v
            if sim_cash < -Decimal('0.02'):
                unrecoverable.append(f'标的 {sym} 在 {d_bj.isoformat()} 买入后现金为负（{sim_cash}），缺少期初现金基线（不可由首笔 BUY 推定期初现金为 0）。')
        elif ev.kind == 'SELL':
            sim_shares[sym] -= q_v
            sim_cash += (q_v * p_v - f_v)
            if sim_shares[sym] < -Decimal('0.000001'):
                unrecoverable.append(f'标的 {sym} 在 {d_bj.isoformat()} 出现超卖（剩余 {sim_shares[sym]}），缺少期初持仓基线。')
    for ms in manual_snaps:
        earliest_dates.append(ms.as_of.astimezone(BJ_TZ).date())

    try:
        stmt_cov = compute_account_statement_coverage(session, owner, account_id, currency=cur)
    except Exception:
        stmt_cov = None

    if not earliest_dates or unrecoverable:
        return {
            'scope_kind': 'account',
            'account_id': acct.id,
            'account_name': acct.name,
            'platform': acct.platform or '',
            'currency': cur,
            'docs_by_day': {},
            'first_verifiable_date': min(earliest_dates).isoformat() if earliest_dates else None,
            'unrecoverable_openings': unrecoverable or (['该账户在此币种下无任何有效账本流水或持仓快照。'] if not earliest_dates else []),
            'statement_coverage': stmt_cov,
            'is_complete_for_range': False,
            'missing_reasons': unrecoverable or ['缺少有效期初或交易记录'],
            'market_contributions': {},
        }

    first_verifiable = min(earliest_dates)
    if first_verifiable > date_to:
        return {
            'scope_kind': 'account',
            'account_id': acct.id,
            'account_name': acct.name,
            'platform': acct.platform or '',
            'currency': cur,
            'docs_by_day': {},
            'first_verifiable_date': first_verifiable.isoformat(),
            'unrecoverable_openings': [],
            'statement_coverage': stmt_cov,
            'is_complete_for_range': False,
            'missing_reasons': [f'账户最早可核日 {first_verifiable.isoformat()} 晚于查询结束日 {date_to.isoformat()}'],
            'market_contributions': {},
        }

    # 5. Discover traded/held symbols via per-account `symbol_mapping` & load shared public HistoricalPriceBars
    sym_markets: dict[str, str] = {}
    for ev in events:
        sym = str(ev.symbol or '').strip().upper()
        if sym and sym != cur and ev.kind in {'OPENING', 'BUY', 'SELL'}:
            sym_markets.setdefault(sym, _infer_asset_market(sym, cur, acct.platform))
    for ms in manual_snaps:
        sym = str(ms.symbol or '').strip().upper()
        if sym:
            sym_markets[sym] = str(ms.market or '').strip().upper() or _infer_asset_market(sym, cur, acct.platform)

    extra_by_mkt_sym: dict[tuple[str, str], list[pe.PriceBarRecord]] = defaultdict(list)
    for b in extra_bars or ():
        extra_by_mkt_sym[(pe.normalize_market_code(b.market), b.symbol.strip().upper())].append(b)

    sym_idx = sm.load_owner_symbol_mapping_index(session, owner)
    bars_by_sym: dict[str, dict[date, db.HistoricalPriceBar]] = {}
    for sym, mkt in sym_markets.items():
        resolved_m = sym_idx.resolve(
            account_id=account_id,
            raw_symbol=sym,
            currency=cur,
            market_hint=mkt,
        )
        if resolved_m.mapping_status in {'ambiguous', 'missing'} or not resolved_m.provider_symbol:
            bars_by_sym[sym] = {}
        else:
            sym_markets[sym] = resolved_m.market
            bars_by_sym[sym] = sm.load_bars_for_mapping(
                session,
                market=resolved_m.market,
                provider_symbol=resolved_m.provider_symbol,
                legacy_bar_symbols=resolved_m.legacy_bar_symbols,
                currency=cur,
                date_from=first_verifiable - timedelta(days=10),
                date_to=date_to,
                extra_by_mkt_sym=extra_by_mkt_sym,
            )

    events_by_day: dict[date, list[db.Event]] = defaultdict(list)
    for ev in events:
        events_by_day[ev.occurred_at.astimezone(BJ_TZ).date()].append(ev)

    snaps_by_day: dict[date, list[db.ManualSnapshot]] = defaultdict(list)
    for ms in manual_snaps:
        snaps_by_day[ms.as_of.astimezone(BJ_TZ).date()].append(ms)

    # 6. Day-by-day read-only replay from `first_verifiable` through `date_to`
    cash_bal = Decimal(0)
    shares: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
    docs_by_day: dict[str, dict[str, Any]] = {}
    market_pnl_accum: dict[str, Decimal] = defaultdict(Decimal)
    missing_reasons: list[str] = []

    with localcontext() as ctx:
        ctx.prec = 64
        for cur_day in _date_list(first_verifiable, date_to):
            iso = cur_day.isoformat()
            prev_day = cur_day - timedelta(days=1)
            day_events = events_by_day.get(cur_day, [])
            day_snaps = snaps_by_day.get(cur_day, [])

            # Start-of-day OPENING events
            for ev in day_events:
                if ev.kind == 'OPENING':
                    q = _to_dec(ev.quantity) or Decimal(0)
                    sym = str(ev.symbol or '').strip().upper()
                    if sym == cur or not sym:
                        cash_bal += q
                    else:
                        shares[sym] += q

            # Manual snapshots anchored on cur_day (for non-ledger symbols)
            ledger_syms = {
                str(e.symbol or '').strip().upper()
                for e in events
                if e.kind in {'OPENING', 'BUY', 'SELL'} and str(e.symbol or '').strip().upper() != cur
            }
            for ms in day_snaps:
                sym = str(ms.symbol or '').strip().upper()
                if sym and sym not in ledger_syms:
                    q_ms = _to_dec(ms.quantity)
                    if q_ms is not None and q_ms >= 0:
                        shares[sym] = q_ms

            cash_open = cash_bal
            start_shares = {s: q for s, q in shares.items() if q > Decimal('0.00000001')}

            net_flow = Decimal(0)
            trade_fees = Decimal(0)
            dividends = Decimal(0)
            standalone_fees = Decimal(0)
            withholding_tax = Decimal(0)
            external_flows: list[dict[str, Any]] = []
            day_trade_cash_by_sym: dict[str, Decimal] = defaultdict(Decimal)

            for ev in day_events:
                if ev.kind == 'OPENING':
                    continue
                q = _to_dec(ev.quantity) or Decimal(0)
                p = _to_dec(ev.price) or Decimal(0)
                f = _to_dec(ev.fee) or Decimal(0)
                sym = str(ev.symbol or '').strip().upper()
                ev_meta = ev.evidence if isinstance(ev.evidence, dict) else {}
                sub_k = str(ev_meta.get('sub_kind') or '').strip().lower()

                if ev.kind == 'DEPOSIT':
                    cash_bal += q
                    net_flow += q
                    external_flows.append({
                        'event_id': ev.id,
                        'amount': _fmt_dec(q),
                        'currency': cur,
                        'occurred_at': ev.occurred_at.astimezone(timezone.utc).isoformat(),
                        'kind': 'DEPOSIT',
                        'source': 'ledger',
                        'symbol': cur,
                    })
                elif ev.kind == 'WITHDRAWAL':
                    cash_bal -= q
                    net_flow -= q
                    external_flows.append({
                        'event_id': ev.id,
                        'amount': _fmt_dec(-q),
                        'currency': cur,
                        'occurred_at': ev.occurred_at.astimezone(timezone.utc).isoformat(),
                        'kind': 'WITHDRAWAL',
                        'source': 'ledger',
                        'symbol': cur,
                    })
                elif ev.kind == 'DIVIDEND':
                    cash_bal += q
                    dividends += q
                elif ev.kind == 'FEE':
                    cash_bal -= q
                    if sub_k == 'withholding_tax':
                        withholding_tax += q
                    else:
                        standalone_fees += q
                elif ev.kind == 'BUY':
                    cost = q * p + f
                    cash_bal -= cost
                    shares[sym] += q
                    trade_fees += f
                    day_trade_cash_by_sym[sym] -= cost
                elif ev.kind == 'SELL':
                    proceeds = q * p - f
                    cash_bal += proceeds
                    shares[sym] -= q
                    if shares[sym] < Decimal('0.00000001') and shares[sym] > -Decimal('0.00000001'):
                        shares[sym] = Decimal(0)
                    trade_fees += f
                    day_trade_cash_by_sym[sym] += proceeds

            end_shares = {s: q for s, q in shares.items() if q > Decimal('0.00000001')}
            active_syms = sorted(set(start_shares.keys()) | set(end_shares.keys()) | set(day_trade_cash_by_sym.keys()))

            opening_assets_val = Decimal(0)
            closing_assets_val = Decimal(0)
            missing_count = 0
            day_assets: list[dict[str, Any]] = []

            for sym in active_syms:
                mkt = sym_markets.get(sym, 'US')
                q_open = start_shares.get(sym, Decimal(0))
                q_close = end_shares.get(sym, Decimal(0))
                res_close = pe.resolve_price_for_day(bars_by_sym.get(sym, {}), mkt, cur_day)
                res_prev = pe.resolve_price_for_day(bars_by_sym.get(sym, {}), mkt, prev_day) if q_open > 0 else None

                sym_missing = False
                open_v = Decimal(0)
                close_v = Decimal(0)
                if q_open > 0:
                    if res_prev is not None and res_prev.price is not None and res_prev.price > 0:
                        open_v = q_open * res_prev.price
                    elif cur_day == first_verifiable and res_close.price is not None and res_close.price > 0:
                        open_v = q_open * res_close.price
                    else:
                        sym_missing = True
                if q_close > 0:
                    if res_close.price is not None and res_close.price > 0:
                        close_v = q_close * res_close.price
                    else:
                        sym_missing = True

                if sym_missing:
                    missing_count += 1
                    day_assets.append({
                        'symbol': sym,
                        'market': mkt,
                        'status': 'missing',
                        'quantity': _fmt_dec(q_close),
                    })
                else:
                    opening_assets_val += open_v
                    closing_assets_val += close_v
                    sym_pnl = (close_v - open_v) + day_trade_cash_by_sym.get(sym, Decimal(0))
                    if cur_day >= date_from:
                        market_pnl_accum[mkt] += sym_pnl
                    day_assets.append({
                        'symbol': sym,
                        'market': mkt,
                        'status': 'ok',
                        'quantity': _fmt_dec(q_close),
                        'close_price': _fmt_dec(res_close.price),
                        'value': _fmt_dec(close_v),
                        'pnl': _fmt_dec(sym_pnl),
                    })

            if cur_day < date_from:
                continue

            if missing_count > 0:
                docs_by_day[iso] = {
                    'date': iso,
                    'status': 'missing_price',
                    'missing_count': missing_count,
                    'is_estimated': False,
                    'is_provisional': False,
                    'cash_conflict': False,
                    'settlement_allowed': False,
                    'opening_total': None,
                    'closing_total': None,
                    'net_flow': _fmt_dec(net_flow),
                    'net_pnl': None,
                    'pnl': None,
                    'calculation_version': CALCULATION_VERSION,
                    'granularity': GRANULARITY_SCOPED_READONLY,
                    'data_source': DATA_SOURCE_SCOPED_READONLY,
                    'assets': day_assets,
                    'external_flows': external_flows,
                    'ledger_components': {
                        'trade_fees': _fmt_dec(trade_fees),
                        'dividends': _fmt_dec(dividends),
                        'standalone_fees': _fmt_dec(standalone_fees),
                        'withholding_tax': _fmt_dec(withholding_tax),
                    },
                }
            else:
                opening_total = cash_open + opening_assets_val
                closing_total = cash_bal + closing_assets_val
                net_pnl = closing_total - opening_total - net_flow
                docs_by_day[iso] = {
                    'date': iso,
                    'status': 'complete',
                    'missing_count': 0,
                    'is_estimated': False,
                    'is_provisional': False,
                    'cash_conflict': False,
                    'settlement_allowed': True,
                    'opening_total': _fmt_dec(opening_total),
                    'closing_total': _fmt_dec(closing_total),
                    'opening_cash': _fmt_dec(cash_open),
                    'closing_cash': _fmt_dec(cash_bal),
                    'net_flow': _fmt_dec(net_flow),
                    'net_pnl': _fmt_dec(net_pnl),
                    'pnl': _fmt_dec(net_pnl),
                    'calculation_version': CALCULATION_VERSION,
                    'granularity': GRANULARITY_SCOPED_READONLY,
                    'data_source': DATA_SOURCE_SCOPED_READONLY,
                    'assets': day_assets,
                    'external_flows': external_flows,
                    'ledger_components': {
                        'trade_fees': _fmt_dec(trade_fees),
                        'dividends': _fmt_dec(dividends),
                        'standalone_fees': _fmt_dec(standalone_fees),
                        'withholding_tax': _fmt_dec(withholding_tax),
                    },
                }

    expected_days = _date_list(date_from, date_to)
    missing_day_count = sum(1 for d in expected_days if docs_by_day.get(d.isoformat(), {}).get('status') != 'complete')
    if first_verifiable > date_from:
        missing_reasons.append(f'账本最早可核日为 {first_verifiable.isoformat()}，晚于查询起始日 {date_from.isoformat()}')
    if missing_day_count > 0:
        missing_reasons.append(f'区间内有 {missing_day_count} 天缺少有效收盘价或基线')

    # Check statement coverage ONLY for the requested `[date_from, date_to]` window using `verified_ranges`
    # (NEVER reject an independently verified month just because an unrelated gap exists outside the window!)
    if stmt_cov is not None and stmt_cov.get('verified_ranges'):
        range_covered = any(
            str(vr.get('from') or '') <= date_from.isoformat() and str(vr.get('to') or '') >= date_to.isoformat()
            for vr in stmt_cov['verified_ranges']
        )
        if not range_covered and stmt_cov.get('has_gaps'):
            missing_reasons.append('所选区间未被连续已核月结单覆盖')

    is_complete = bool(len(expected_days) > 0 and missing_day_count == 0 and first_verifiable <= date_from and not missing_reasons)
    return {
        'scope_kind': 'account',
        'account_id': acct.id,
        'account_name': acct.name,
        'platform': acct.platform or '',
        'currency': cur,
        'docs_by_day': docs_by_day,
        'first_verifiable_date': first_verifiable.isoformat(),
        'unrecoverable_openings': [],
        'statement_coverage': stmt_cov,
        'is_complete_for_range': is_complete,
        'missing_reasons': missing_reasons,
        'market_contributions': {m: _fmt_dec(v) for m, v in sorted(market_pnl_accum.items())},
        'position_action_count': len(actions),
        'dca_settled_count': len(dca_execs),
    }


def _compute_twr_and_drawdown(docs_ordered: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """Compute exact chain-linked TWR & max drawdown from a merged daily NAV path (NEVER averages returns!)."""
    if not docs_ordered:
        return None, None
    wealth = Decimal(1)
    peak = Decimal(1)
    max_dd = Decimal(0)
    valid_days = 0
    with localcontext() as ctx:
        ctx.prec = 64
        for doc in docs_ordered:
            if doc.get('status') != 'complete':
                return None, None
            op = _to_dec(doc.get('opening_total'))
            nf = _to_dec(doc.get('net_flow')) or Decimal(0)
            pnl = _to_dec(doc.get('net_pnl'))
            if op is None or pnl is None:
                return None, None
            # Start-of-day capital base: opening + positive inflow (or opening when outflow)
            denom = op + max(Decimal(0), nf)
            if denom <= 0:
                if pnl == 0:
                    continue
                return None, None
            r_day = pnl / denom
            wealth *= (Decimal(1) + r_day)
            if wealth > peak:
                peak = wealth
            if peak > 0:
                dd = (wealth - peak) / peak
                if dd < max_dd:
                    max_dd = dd
            valid_days += 1
    if valid_days == 0:
        return None, None
    twr = (wealth - Decimal(1)).quantize(Decimal('0.000001'))
    dd_out = max_dd.quantize(Decimal('0.000001'))
    return _fmt_dec(twr), _fmt_dec(dd_out)


def build_us_equity_usd_light_merge(
    session,
    owner: str,
    date_from: date,
    date_to: date,
    *,
    account_ids: list[str] | None = None,
    require_statement_coverage: bool = False,
    extra_bars: list[pe.PriceBarRecord] | None = None,
) -> dict[str, Any]:
    """Step 10.5 US-equity USD light-merge across owner's USD US-equity accounts (IBKR + moomoo).

    - Replays each account ONCE (read-only).
    - Splits into `verified_accounts` + `pending_accounts` (never pretends partial subtotal is full US equity!).
    - Applies confirmed manual internal transfers with cross-day in-transit accounting ONLY when BOTH
      accounts are in `verified_account_ids`.
    - Detects suspected unconfirmed internal transfers; if any exist in range, sets `merge_metrics_paused=True`
      and withholds merged TWR/drawdown/net_flow while keeping per-account results trustworthy!
    """
    scopes_info = list_available_scopes(session, owner)
    eligible_ids = list(scopes_info['us_equity_usd_account_ids'])
    if account_ids is not None:
        req_set = {str(a).strip() for a in account_ids if str(a).strip()}
        eligible_set = set(eligible_ids)
        invalid = sorted(req_set - eligible_set)
        if invalid:
            raise ValueError(f'以下账户不属于当前用户的美股 USD 轻合并候选：{", ".join(invalid[:3])}')
        target_ids = [a for a in eligible_ids if a in req_set]
    else:
        target_ids = eligible_ids

    per_account: dict[str, dict[str, Any]] = {}
    verified_accounts: list[dict[str, Any]] = []
    pending_accounts: list[dict[str, Any]] = []

    for aid in target_ids:
        res = replay_single_account_daily_range(
            session,
            owner,
            aid,
            'USD',
            date_from,
            date_to,
            extra_bars=extra_bars,
        )
        per_account[aid] = res
        cov = res.get('statement_coverage') or {}
        stmt_gap = False
        stmt_reason = ''
        if require_statement_coverage:
            vranges = cov.get('verified_ranges') or []
            range_covered = any(
                str(vr.get('from') or '') <= date_from.isoformat() and str(vr.get('to') or '') >= date_to.isoformat()
                for vr in vranges
            )
            if not range_covered:
                stmt_gap = True
                stmt_reason = '缺少覆盖查询区间的完整正式月结单'

        if res['is_complete_for_range'] and not stmt_gap:
            verified_accounts.append({
                'account_id': aid,
                'account_name': res['account_name'],
                'platform': res['platform'],
                'statement_verified_until': cov.get('statement_verified_until'),
            })
        else:
            reasons = list(res.get('missing_reasons') or [])
            if stmt_reason:
                reasons.append(stmt_reason)
            pending_accounts.append({
                'account_id': aid,
                'account_name': res['account_name'],
                'platform': res['platform'],
                'reason': '；'.join(reasons) if reasons else '账单或行情未完整覆盖',
            })

    verified_id_set = {a['account_id'] for a in verified_accounts}
    all_pairs = list_transfer_pairs_with_liveness(session, owner, currency='USD')
    in_transit_adj = compute_in_transit_adjustments(
        all_pairs,
        scope_account_ids=verified_id_set,
        currency='USD',
        date_from=date_from,
        date_to=date_to,
    )
    suspected = detect_suspected_transfers(
        session,
        owner,
        verified_id_set,
        'USD',
        date_from,
        date_to,
    )
    merge_metrics_paused = len(suspected) > 0

    merged_docs_by_day: dict[str, dict[str, Any]] = {}
    docs_ordered: list[dict[str, Any]] = []
    total_net_flow = Decimal(0)
    total_net_pnl = Decimal(0)

    if verified_accounts:
        for d in _date_list(date_from, date_to):
            iso = d.isoformat()
            adj = in_transit_adj[d]
            op_sum = adj['opening_in_transit']
            cl_sum = adj['closing_in_transit']
            nf_sum = adj['net_flow_adj']
            tf_sum = Decimal(0)
            div_sum = Decimal(0)
            sf_sum = adj['fee_adj']
            wt_sum = Decimal(0)
            day_ok = True

            for va in verified_accounts:
                doc = per_account[va['account_id']]['docs_by_day'].get(iso)
                if not doc or doc.get('status') != 'complete':
                    day_ok = False
                    break
                op_sum += _to_dec(doc.get('opening_total')) or Decimal(0)
                cl_sum += _to_dec(doc.get('closing_total')) or Decimal(0)
                nf_sum += _to_dec(doc.get('net_flow')) or Decimal(0)
                comps = doc.get('ledger_components') or {}
                tf_sum += _to_dec(comps.get('trade_fees')) or Decimal(0)
                div_sum += _to_dec(comps.get('dividends')) or Decimal(0)
                sf_sum += _to_dec(comps.get('standalone_fees')) or Decimal(0)
                wt_sum += _to_dec(comps.get('withholding_tax')) or Decimal(0)

            if not day_ok:
                merged_doc = {
                    'date': iso,
                    'status': 'missing_price',
                    'opening_total': None,
                    'closing_total': None,
                    'opening_in_transit': _fmt_dec(adj['opening_in_transit']),
                    'closing_in_transit': _fmt_dec(adj['closing_in_transit']),
                    'net_flow': None,
                    'net_pnl': None,
                }
            else:
                pnl_day = cl_sum - op_sum - nf_sum
                total_net_flow += nf_sum
                total_net_pnl += pnl_day
                merged_doc = {
                    'date': iso,
                    'status': 'complete',
                    'opening_total': _fmt_dec(op_sum),
                    'closing_total': _fmt_dec(cl_sum),
                    'opening_in_transit': _fmt_dec(adj['opening_in_transit']),
                    'closing_in_transit': _fmt_dec(adj['closing_in_transit']),
                    'net_flow': None if merge_metrics_paused else _fmt_dec(nf_sum),
                    'net_pnl': None if merge_metrics_paused else _fmt_dec(pnl_day),
                    'pnl': None if merge_metrics_paused else _fmt_dec(pnl_day),
                    'granularity': GRANULARITY_SCOPED_READONLY,
                    'data_source': DATA_SOURCE_SCOPED_READONLY,
                    'ledger_components': {
                        'trade_fees': _fmt_dec(tf_sum),
                        'dividends': _fmt_dec(div_sum),
                        'standalone_fees': _fmt_dec(sf_sum),
                        'withholding_tax': _fmt_dec(wt_sum),
                    },
                }
            merged_docs_by_day[iso] = merged_doc
            docs_ordered.append(merged_doc)

    if merge_metrics_paused or not verified_accounts:
        merged_twr, merged_dd = None, None
    else:
        merged_twr, merged_dd = _compute_twr_and_drawdown(docs_ordered)

    partial_us_coverage = len(pending_accounts) > 0
    return {
        'scope_kind': 'us_equity_usd',
        'currency': 'USD',
        'date_from': date_from.isoformat(),
        'date_to': date_to.isoformat(),
        'full_us_coverage': bool(len(verified_accounts) > 0 and not partial_us_coverage),
        'partial_us_coverage': partial_us_coverage,
        'coverage_scope_label': (
            '美股 USD 完整合并'
            if (verified_accounts and not partial_us_coverage)
            else ('已核账户小计（部分覆盖，不代表美股全貌）' if verified_accounts else '暂无可核美股 USD 账户')
        ),
        'verified_accounts': verified_accounts,
        'pending_accounts': pending_accounts,
        'merge_metrics_paused': merge_metrics_paused,
        'suspected_transfers': suspected,
        'confirmed_transfer_pairs': [
            p for p in all_pairs
            if p.get('is_effective')
            and p.get('from_account_id') in verified_id_set
            and p.get('to_account_id') in verified_id_set
        ],
        'docs_by_day': merged_docs_by_day,
        'summary': {
            'total_net_flow': None if merge_metrics_paused else _fmt_dec(total_net_flow),
            'total_net_pnl': None if merge_metrics_paused else (_fmt_dec(total_net_pnl) if verified_accounts else None),
            'merged_twr': merged_twr,
            'merged_max_drawdown': merged_dd,
            'replay_account_count': len(target_ids),
        },
        'per_account': {
            aid: {
                'account_name': r['account_name'],
                'platform': r['platform'],
                'is_complete_for_range': r['is_complete_for_range'],
                'missing_reasons': r['missing_reasons'],
                'market_contributions': r['market_contributions'],
                'docs_by_day': r['docs_by_day'],
            }
            for aid, r in per_account.items()
        },
    }
