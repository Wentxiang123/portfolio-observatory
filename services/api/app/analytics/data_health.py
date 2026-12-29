"""Step 08.2 read-only Data Health & Todo Center service (`GET /api/analytics/data-health`).

Invariants:
- Owner-isolated, strictly read-only, zero external network requests.
- Multiple issues can coexist on the same row — NEVER collapsed into a single health percentage.
- Per-account price coverage is evaluated strictly by THAT account's actual holding period and
  valid trading days (NEVER using portfolio-wide `missing_dates_hist` / `existing_fine` counts,
  and NEVER treating a single cached bar as full-period coverage).
- Empty accounts (`empty`), already-liquidated accounts (`liquidated`), and insufficient calendar
  evidence (`unknown`) are explicitly distinguished.
- Portfolio-wide issues (`cash_conflict`, `stale_settlement`, `today_pending`, `today_anomaly`)
  are reported separately in `portfolio_issues` rather than wrongly blamed on individual accounts;
  today's status reuses `queries.query_coverage` classification instead of guessing.
- Honest statement period: `statement_verified_until` is ONLY populated from committed
  `ImportCommitGroup.summary` with valid `statement_from <= statement_to` overlapping the period
  AND explicit `cash_reconciled is True` AND `positions_reconciled is True` (missing
  `positions_reconciled` NEVER counts as verified, and last trade date is NEVER fabricated as verified).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .. import daily_pnl_repo, db, market_sessions, pnl_calendar
from ..ingestion.models import ImportCommitGroup
from . import backfill as bf
from . import queries as queries_mod
from . import symbol_mapping as sm
from .schemas import AnalyticsQueryParams
from .snapshot import run_readonly_analytics_session

BJ_TZ = ZoneInfo('Asia/Shanghai')
_EPS = Decimal('0.00000001')


def _merge_contiguous_dates(iso_dates: list[str]) -> list[tuple[str, str, int]]:
    valid = sorted({d for d in iso_dates if len(d) == 10})
    if not valid:
        return []
    out: list[tuple[str, str, int]] = []
    start = valid[0]
    prev = date.fromisoformat(start)
    cnt = 1
    for d_str in valid[1:]:
        cur = date.fromisoformat(d_str)
        if (cur - prev).days == 1:
            prev = cur
            cnt += 1
        else:
            out.append((start, prev.isoformat(), cnt))
            start = d_str
            prev = cur
            cnt = 1
    out.append((start, prev.isoformat(), cnt))
    return out


def _merge_date_intervals(ranges: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """Merge overlapping or adjacent (gap <= 1 day) date intervals into sorted disjoint ranges."""
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda r: (r[0], r[1]))
    merged: list[tuple[date, date]] = [ordered[0]]
    for st, en in ordered[1:]:
        prev_st, prev_en = merged[-1]
        if st <= prev_en + timedelta(days=1):
            merged[-1] = (prev_st, max(prev_en, en))
        else:
            merged.append((st, en))
    return merged


def _parse_iso_opt(raw: Any) -> date | None:
    s = str(raw or '').strip()
    if len(s) != 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _is_trading_day_checked(market: str, d: date) -> tuple[bool, bool]:
    """Return `(is_trading_day, calendar_unknown)`."""
    if market == 'CRYPTO':
        return True, False
    try:
        det = market_sessions.is_trading_day_detailed(market, d)
        if det.get('calendar_degraded') or det.get('calendar_out_of_bounds'):
            return False, True
        return bool(det.get('is_trading_day')), False
    except Exception:
        return False, True


def build_data_health(
    owner: str,
    *,
    currency: str,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    cur = currency.strip().upper()
    today_bj = pnl_calendar.bj_today()
    yesterday_bj = today_bj - timedelta(days=1)
    eff_to = date_to or today_bj
    eff_from = date_from or date(eff_to.year, eff_to.month, 1)

    # Reuse authoritative coverage classification for today's pending / anomaly status (never guess!)
    today_pending_dates: list[str] = []
    today_anomaly_dates: list[str] = []
    try:
        cov_resp = queries_mod.query_coverage(
            owner,
            AnalyticsQueryParams.model_validate({
                'from': eff_from.isoformat(),
                'to': eff_to.isoformat(),
                'currency': cur,
            }),
        )
        today_pending_dates = list(cov_resp.data.today_pending_dates or [])
        today_anomaly_dates = list(cov_resp.data.today_anomaly_dates or [])
    except Exception:
        today_pending_dates = []
        today_anomaly_dates = []

    def _run(session) -> dict[str, Any]:
        inv = bf.inspect_backfill_inventory(session, owner, cur, eff_from, eff_to)
        day_states: dict[str, str] = inv.get('day_states', {})
        specs, events, _actions, manual_snaps, _rmaps, akey_by_acct_sym = bf._discover_owner_currency_assets_detailed(
            session, owner, cur, eff_to
        )

        accounts = {
            a.id: a
            for a in session.scalars(select(db.Account).where(db.Account.owner_id == owner)).all()
        }

        ev_acct_ids = {ev.account_id for ev in events if ev.account_id}
        ms_acct_ids = {ms.account_id for ms in manual_snaps if ms.account_id}
        cur_acct_ids = {aid for aid, a in accounts.items() if str(a.currency or '').upper() == cur}
        relevant_acct_ids = sorted(ev_acct_ids | ms_acct_ids | cur_acct_ids)

        # Strict statement verification: requires valid statement_from <= statement_to overlapping
        # [eff_from, eff_to] AND explicit cash_reconciled is True AND positions_reconciled is True!
        verified_ranges_by_acct: dict[str, list[tuple[date, date]]] = defaultdict(list)
        if bf._table_exists_readonly(session, ImportCommitGroup.__tablename__):
            groups = session.scalars(
                select(ImportCommitGroup).where(
                    ImportCommitGroup.owner_id == owner,
                    ImportCommitGroup.status == 'committed',
                    ImportCommitGroup.write_mode == 'ledger',
                )
            ).all()
            for g in groups:
                if not g.account_id:
                    continue
                summ = g.summary if isinstance(g.summary, dict) else {}
                st_from = _parse_iso_opt(summ.get('statement_from'))
                st_to = _parse_iso_opt(summ.get('statement_to'))
                if st_from is None or st_to is None or st_from > st_to:
                    continue
                # Must overlap requested period [eff_from, eff_to]
                if st_to < eff_from or st_from > eff_to:
                    continue
                cash_ok = summ.get('cash_reconciled') is True
                pos_ok = summ.get('positions_reconciled') is True
                if cash_ok and pos_ok:
                    verified_ranges_by_acct[g.account_id].append((st_from, st_to))

        hist_end = min(eff_to, yesterday_bj)
        hist_days = bf._date_list(eff_from, hist_end) if eff_from <= hist_end else []
        today_pending = bool(today_pending_dates)
        today_anomaly = bool(today_anomaly_dates)

        # Load existing daily docs over [eff_from, hist_end] to detect mapping_review_needed
        # (existing daily doc used an older market_symbol != current resolved provider_symbol)
        existing_docs_by_day: dict[str, dict[str, Any] | None] = {}
        if hist_days:
            _src_dh, existing_docs_by_day = daily_pnl_repo.load_daily_pnl_range(
                session, owner, cur, eff_from, hist_end
            )

        # Pre-load currency-checked price bars per spec over [eff_from, hist_end]
        bars_by_akey: dict[str, set[date]] = {}
        if hist_days:
            for akey, sp in specs.items():
                if sp.mapping_status in {'ambiguous', 'missing'} or not sp.market_symbol:
                    bars_by_akey[akey] = set()
                else:
                    loaded = sm.load_bars_for_mapping(
                        session,
                        market=sp.market,
                        provider_symbol=sp.market_symbol,
                        legacy_bar_symbols=sp.legacy_bar_symbols,
                        currency=cur,
                        date_from=eff_from,
                        date_to=hist_end,
                    )
                    bars_by_akey[akey] = set(loaded.keys())

        # Index events & manual snapshots by account_id for per-account holding-period evaluation
        events_by_acct: dict[str, list[db.Event]] = defaultdict(list)
        accts_by_equiv_sym: dict[str, set[str]] = defaultdict(set)
        for ev in events:
            if ev.account_id:
                events_by_acct[ev.account_id].append(ev)
                s_u = str(ev.symbol or '').strip().upper()
                if s_u and s_u != cur:
                    accts_by_equiv_sym[sm._canonical_equiv_key(s_u)].add(ev.account_id)
        ms_by_acct: dict[str, list[db.ManualSnapshot]] = defaultdict(list)
        for ms in manual_snaps:
            if ms.account_id:
                ms_by_acct[ms.account_id].append(ms)
                s_u = str(ms.symbol or '').strip().upper()
                if s_u and s_u != cur:
                    accts_by_equiv_sym[sm._canonical_equiv_key(s_u)].add(ms.account_id)

        rows: list[dict[str, Any]] = []
        for aid in relevant_acct_ids:
            acct = accounts.get(aid)
            if acct is None:
                continue
            acct_evs = events_by_acct.get(aid, [])
            acct_ms = ms_by_acct.get(aid, [])
            has_ledger = bool(acct_evs)
            has_manual = bool(acct_ms)

            # Reconstruct per-account holding balance over [eff_from, hist_end]
            bal: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
            had_any_history = False
            ev_by_day: dict[date, list[db.Event]] = defaultdict(list)
            for ev in acct_evs:
                sym = str(ev.symbol or '').strip().upper()
                if not sym or sym == cur:
                    continue
                d_bj = ev.occurred_at.astimezone(BJ_TZ).date()
                if d_bj > eff_to:
                    continue
                had_any_history = True
                if d_bj < eff_from:
                    qty = bf._to_dec(ev.quantity) or Decimal(0)
                    k = str(ev.kind or '').upper()
                    if k in {'OPENING', 'BUY', 'TRANSFER_IN'}:
                        bal[sym] += qty
                    elif k in {'SELL', 'TRANSFER_OUT'}:
                        bal[sym] = max(Decimal(0), bal[sym] - qty)
                else:
                    ev_by_day[d_bj].append(ev)

            ms_by_day: dict[date, list[db.ManualSnapshot]] = defaultdict(list)
            latest_ms_pre: dict[str, tuple[date, Decimal]] = {}
            for ms in acct_ms:
                sym = str(ms.symbol or '').strip().upper()
                if not sym or sym == cur:
                    continue
                d_bj = ms.as_of.astimezone(BJ_TZ).date()
                if d_bj > eff_to:
                    continue
                had_any_history = True
                q_ms = bf._to_dec(ms.quantity)
                v_ms = bf._to_dec(ms.value)
                eff_q = q_ms if q_ms is not None else (Decimal(1) if (v_ms is not None and v_ms > 0) else Decimal(0))
                if d_bj < eff_from:
                    prev = latest_ms_pre.get(sym)
                    if prev is None or d_bj >= prev[0]:
                        latest_ms_pre[sym] = (d_bj, eff_q)
                else:
                    ms_by_day[d_bj].append(ms)
            for sym, (_d, qv) in latest_ms_pre.items():
                if qv > _EPS:
                    bal[sym] = max(bal[sym], qv)

            acct_expected_days = 0
            acct_covered_days = 0
            acct_missing_dates: list[str] = []
            acct_unmapped_syms: set[str] = set()
            acct_missing_px_syms: set[str] = set()
            acct_mapping_review_dates: list[str] = []
            acct_mapping_review_syms: set[str] = set()
            acct_held_any_day = False
            cal_unknown = False

            for d in hist_days:
                for ev in ev_by_day.get(d, []):
                    sym = str(ev.symbol or '').strip().upper()
                    qty = bf._to_dec(ev.quantity) or Decimal(0)
                    k = str(ev.kind or '').upper()
                    if k in {'OPENING', 'BUY', 'TRANSFER_IN'}:
                        bal[sym] += qty
                    elif k in {'SELL', 'TRANSFER_OUT'}:
                        bal[sym] = max(Decimal(0), bal[sym] - qty)
                for ms in ms_by_day.get(d, []):
                    sym = str(ms.symbol or '').strip().upper()
                    q_ms = bf._to_dec(ms.quantity)
                    v_ms = bf._to_dec(ms.value)
                    bal[sym] = q_ms if q_ms is not None else (Decimal(1) if (v_ms is not None and v_ms > 0) else Decimal(0))

                held_syms = [s for s, q in bal.items() if q > _EPS]
                if not held_syms:
                    continue
                acct_held_any_day = True

                day_needs_price = False
                day_all_ok = True
                for sym in held_syms:
                    akey = akey_by_acct_sym.get((aid, sym)) or akey_by_acct_sym.get((None, sym))
                    sp = specs.get(akey) if akey else None
                    if sp is None or sp.mapping_status in {'ambiguous', 'missing'} or not sp.market_symbol:
                        acct_unmapped_syms.add(sym)
                        day_needs_price = True
                        day_all_ok = False
                        continue
                    is_td, is_unk = _is_trading_day_checked(sp.market, d)
                    if is_unk:
                        cal_unknown = True
                        continue
                    if not is_td:
                        continue
                    day_needs_price = True
                    if d not in bars_by_akey.get(akey, set()):
                        acct_missing_px_syms.add(sym)
                        day_all_ok = False
                    # Check if existing daily doc on day `d` recorded a different market_symbol -> mapping_review_needed!
                    # Priority 1: traceable `account_raw_symbols` pairs; Priority 2: legacy daily_close ONLY when
                    # uniquely attributable to this account via exact or provably-equivalent symbol!
                    ex_doc = existing_docs_by_day.get(d.isoformat())
                    if isinstance(ex_doc, dict):
                        sym_eq = sm._canonical_equiv_key(sym)
                        for ex_a in (ex_doc.get('assets') or []):
                            if not isinstance(ex_a, dict):
                                continue
                            ex_msym = str(ex_a.get('market_symbol') or '').strip().upper()
                            if not ex_msym or ex_msym == sp.market_symbol:
                                continue
                            raw_pairs = ex_a.get('account_raw_symbols')
                            if isinstance(raw_pairs, list) and raw_pairs:
                                matched_acct = any(
                                    isinstance(rp, dict)
                                    and str(rp.get('account_id') or '') == aid
                                    and str(rp.get('raw_symbol') or '').strip().upper() == sym
                                    for rp in raw_pairs
                                )
                            else:
                                ex_sym = str(ex_a.get('symbol') or '').strip().upper()
                                unique_owner_accts = accts_by_equiv_sym.get(sym_eq, set())
                                matched_acct = (
                                    len(unique_owner_accts) == 1
                                    and aid in unique_owner_accts
                                    and (ex_sym == sym or sm._canonical_equiv_key(ex_sym) == sym_eq)
                                )
                            if matched_acct:
                                acct_mapping_review_syms.add(sym)
                                acct_mapping_review_dates.append(d.isoformat())

                if day_needs_price:
                    acct_expected_days += 1
                    if day_all_ok:
                        acct_covered_days += 1
                    else:
                        acct_missing_dates.append(d.isoformat())

            # Check if any activity happens strictly on today_bj (if eff_to == today_bj)
            if not acct_held_any_day and eff_to >= today_bj and (ev_by_day.get(today_bj) or ms_by_day.get(today_bj)):
                acct_held_any_day = True

            # Statement verification status: merge ONLY contiguous/overlapping intervals (gap in middle CANNOT be verified!)
            v_ranges = _merge_date_intervals(verified_ranges_by_acct.get(aid, []))
            verified_until: str | None = None
            has_stmt_gap = False
            if not has_ledger and has_manual:
                stmt_status = 'manual_only'
            elif v_ranges:
                full_cover = any(r[0] <= eff_from and r[1] >= eff_to for r in v_ranges)
                if full_cover:
                    stmt_status = 'verified'
                    cov_seg = next(r for r in v_ranges if r[0] <= eff_from and r[1] >= eff_to)
                    verified_until = cov_seg[1].isoformat()
                else:
                    stmt_status = 'partial'
                    has_stmt_gap = len(v_ranges) > 1
                    # Only report continuous verified_until from eff_from; never claim later post-gap segment as continuous!
                    start_seg = next((r for r in v_ranges if r[0] <= eff_from <= r[1]), None)
                    verified_until = start_seg[1].isoformat() if start_seg is not None else None
            else:
                stmt_status = 'unknown'

            # Per-account price coverage status (strictly from THAT account's holding period!)
            if not acct_held_any_day:
                px_status = 'liquidated' if had_any_history else 'empty'
            elif acct_unmapped_syms or acct_missing_dates:
                px_status = 'missing' if acct_covered_days == 0 else 'partial'
            elif cal_unknown:
                px_status = 'unknown'
            elif acct_expected_days == 0 and today_pending:
                px_status = 'pending_today'
            elif acct_expected_days == 0:
                px_status = 'unknown'
            elif today_pending:
                px_status = 'pending_today'
            else:
                px_status = 'complete'

            issues: list[dict[str, Any]] = []
            affected_metrics: list[str] = []
            actions: list[dict[str, Any]] = []

            if stmt_status == 'manual_only':
                issues.append({
                    'code': 'manual_only_observation',
                    'severity': 'info',
                    'title': '仅持仓快照观察（无账单流水）',
                    'detail': '当前账户仅有手填/快照持仓，未导入完整成交与资金流水。',
                    'date_from': eff_from.isoformat(),
                    'date_to': eff_to.isoformat(),
                    'day_count': acct_expected_days,
                    'symbols': [],
                })
                affected_metrics.append('区间净损益（仅快照）')
                actions.append({
                    'action_kind': 'open_imports',
                    'label': '补导账单流水',
                    'currency': cur,
                })
            elif stmt_status in {'unknown', 'partial'}:
                if stmt_status == 'unknown':
                    st_title = '账单核对截止日未知或待补齐'
                elif has_stmt_gap:
                    st_title = (
                        f'账单存在中间断档（仅连续核对至 {verified_until}）'
                        if verified_until
                        else '账单存在中间断档（未连续覆盖区间起止）'
                    )
                elif verified_until:
                    st_title = f'账单仅连续核对至 {verified_until}'
                else:
                    st_title = '账单未从区间起点连续核对'
                issues.append({
                    'code': 'statement_period_unverified',
                    'severity': 'warn',
                    'title': st_title,
                    'detail': '尚无连续覆盖本区间的完整已核验月结单（须同时具备起止日及现金/持仓对平依据，中间断档不视为已核，也不以最后成交日冒充）。',
                    'date_from': eff_from.isoformat(),
                    'date_to': eff_to.isoformat(),
                    'day_count': acct_expected_days,
                    'symbols': [],
                })
                actions.append({
                    'action_kind': 'observe_current_month',
                    'label': '进入当月观察',
                    'target_month': eff_to.isoformat()[:7],
                    'currency': cur,
                })
                actions.append({
                    'action_kind': 'open_imports',
                    'label': '导入或核对账单',
                    'currency': cur,
                })
            else:
                actions.append({
                    'action_kind': 'view_evidence',
                    'label': '查看已对账证据',
                    'target_date': eff_to.isoformat(),
                    'currency': cur,
                })

            unmapped_list = sorted(acct_unmapped_syms)
            missing_px_list = sorted(acct_missing_px_syms)

            if unmapped_list:
                issues.append({
                    'code': 'missing_mapping',
                    'severity': 'error',
                    'title': f'存在 {len(unmapped_list)} 个待核行情代码映射',
                    'detail': f'标的 {", ".join(unmapped_list)} 缺少唯一确认的行情代码映射（未自动改写空格或覆盖）。',
                    'date_from': eff_from.isoformat(),
                    'date_to': hist_end.isoformat() if eff_from <= hist_end else eff_to.isoformat(),
                    'day_count': len(acct_missing_dates),
                    'symbols': unmapped_list,
                })
                affected_metrics.extend(['区间净损益', '标的贡献排名'])
                actions.append({
                    'action_kind': 'open_market_settings',
                    'label': '定位标的映射',
                    'symbol': unmapped_list[0],
                    'currency': cur,
                })

            if missing_px_list:
                merged_m = _merge_contiguous_dates(acct_missing_dates)
                m_from = merged_m[0][0] if merged_m else eff_from.isoformat()
                m_to = merged_m[-1][1] if merged_m else hist_end.isoformat()
                issues.append({
                    'code': 'missing_price',
                    'severity': 'warn',
                    'title': '缺少持仓期历史收盘价缓存',
                    'detail': f'持仓交易日存在缺失历史估值（涉及标的：{", ".join(missing_px_list)}）。',
                    'date_from': m_from,
                    'date_to': m_to,
                    'day_count': len(acct_missing_dates),
                    'symbols': missing_px_list,
                })
                affected_metrics.extend(['区间净损益', '收益率与回撤'])
                actions.append({
                    'action_kind': 'run_trial_backfill',
                    'label': '定位并试算补价',
                    'target_date': m_from,
                    'date_from': m_from,
                    'date_to': m_to,
                    'currency': cur,
                    'symbol': missing_px_list[0],
                })

            if acct_mapping_review_syms and acct_mapping_review_dates:
                merged_mr = _merge_contiguous_dates(acct_mapping_review_dates)
                mr_from = merged_mr[0][0]
                mr_to = merged_mr[-1][1]
                mr_syms = sorted(acct_mapping_review_syms)
                issues.append({
                    'code': 'mapping_review_needed',
                    'severity': 'warn',
                    'title': f'标的映射已变更，受影响日期待复核（{", ".join(mr_syms)}）',
                    'detail': f'{mr_from} ~ {mr_to} 既有日结使用的行情代码与当前映射不一致，建议试算复核（默认不覆盖已生成精细日结）。',
                    'date_from': mr_from,
                    'date_to': mr_to,
                    'day_count': len(set(acct_mapping_review_dates)),
                    'symbols': mr_syms,
                })
                affected_metrics.extend(['区间净损益', '标的贡献排名'])
                actions.append({
                    'action_kind': 'run_trial_backfill',
                    'label': '试算复核受影响日期',
                    'target_date': mr_from,
                    'date_from': mr_from,
                    'date_to': mr_to,
                    'currency': cur,
                    'symbol': mr_syms[0],
                })

            if px_status == 'unknown' and acct_held_any_day:
                issues.append({
                    'code': 'price_coverage_unknown',
                    'severity': 'info',
                    'title': '行情覆盖待核（交易日历或区间证据不足）',
                    'detail': '当前区间缺少可核验的历史交易日或日历降级，暂不判定为完整覆盖。',
                    'date_from': eff_from.isoformat(),
                    'date_to': eff_to.isoformat(),
                    'day_count': 0,
                    'symbols': [],
                })

            dedup_metrics = list(dict.fromkeys(affected_metrics))
            seen_act_keys: set[tuple[str, str]] = set()
            dedup_actions: list[dict[str, Any]] = []
            for act in actions:
                ak_t = (act['action_kind'], act['label'])
                if ak_t not in seen_act_keys:
                    seen_act_keys.add(ak_t)
                    dedup_actions.append(act)

            rows.append({
                'account_id': acct.id,
                'account_name': acct.name,
                'platform': acct.platform or '',
                'currency': cur,
                'statement_verified_until': verified_until,
                'statement_period_status': stmt_status,
                'price_coverage_status': px_status,
                'price_covered_days': acct_covered_days,
                'price_expected_days': acct_expected_days,
                'missing_price_symbols': missing_px_list,
                'unmapped_symbols': unmapped_list,
                'affected_metrics': dedup_metrics,
                'issues': issues,
                'actions': dedup_actions,
            })

        # Portfolio-level issues (NEVER wrongly attributed to an individual account!)
        portfolio_issues: list[dict[str, Any]] = []
        scope_actions: list[dict[str, Any]] = []

        if today_pending:
            portfolio_issues.append({
                'code': 'today_pending',
                'severity': 'info',
                'title': '今日待结算',
                'detail': f'{today_pending_dates[0]} 尚未完成收盘结算，可切至截至昨日查看已结束交易日。',
                'date_from': today_pending_dates[0],
                'date_to': today_pending_dates[-1],
                'day_count': len(today_pending_dates),
                'symbols': [],
            })
            scope_actions.append({
                'issue_type': 'today_pending',
                'title': '今日待结算',
                'date_from': today_pending_dates[0],
                'date_to': today_pending_dates[-1],
                'day_count': len(today_pending_dates),
                'symbols': [],
                'action_kind': 'switch_to_yesterday',
                'action_label': '切至截至昨日',
            })

        if today_anomaly:
            portfolio_issues.append({
                'code': 'today_anomaly',
                'severity': 'warn',
                'title': '今日异常/待核对',
                'detail': f'{today_anomaly_dates[0]} 存在盘后异常或估值缺口，建议查看当日证据或切至昨日。',
                'date_from': today_anomaly_dates[0],
                'date_to': today_anomaly_dates[-1],
                'day_count': len(today_anomaly_dates),
                'symbols': [],
            })
            scope_actions.append({
                'issue_type': 'today_anomaly',
                'title': '今日异常/待核对',
                'date_from': today_anomaly_dates[0],
                'date_to': today_anomaly_dates[-1],
                'day_count': len(today_anomaly_dates),
                'symbols': [],
                'action_kind': 'view_evidence',
                'action_label': '查看当日证据',
            })

        conflict_dates = [d for d, st in day_states.items() if st == 'conflict']
        stale_dates = [d for d, st in day_states.items() if st == 'stale']

        if conflict_dates:
            for s_from, s_to, cnt in _merge_contiguous_dates(conflict_dates):
                portfolio_issues.append({
                    'code': 'cash_conflict',
                    'severity': 'error',
                    'title': f'组合存在 {cnt} 个现金/账本冲突日',
                    'detail': f'{s_from} ~ {s_to} 存在现金反推或结算冲突，请在导入与交易页核对来源。',
                    'date_from': s_from,
                    'date_to': s_to,
                    'day_count': cnt,
                    'symbols': [],
                })
                scope_actions.append({
                    'issue_type': 'cash_conflict',
                    'title': '现金或账本冲突',
                    'date_from': s_from,
                    'date_to': s_to,
                    'day_count': cnt,
                    'symbols': [],
                    'action_kind': 'open_imports',
                    'action_label': '打开导入核对来源',
                })

        if stale_dates:
            for s_from, s_to, cnt in _merge_contiguous_dates(stale_dates):
                portfolio_issues.append({
                    'code': 'stale_settlement',
                    'severity': 'warn',
                    'title': f'组合存在 {cnt} 个版本滞后日结',
                    'detail': f'{s_from} ~ {s_to} 账本或映射已变更，旧日结待试算确认后重算（默认不覆盖精细日结）。',
                    'date_from': s_from,
                    'date_to': s_to,
                    'day_count': cnt,
                    'symbols': [],
                })
                scope_actions.append({
                    'issue_type': 'stale_settlement',
                    'title': '版本滞后日结待复核',
                    'date_from': s_from,
                    'date_to': s_to,
                    'day_count': cnt,
                    'symbols': [],
                    'action_kind': 'run_trial_backfill',
                    'action_label': '试算重算滞后日',
                })

        # Add per-cause scope_actions from account rows (separating missing_mapping vs missing_price)
        all_unmapped = sorted({s for r in rows for s in r['unmapped_symbols']})
        if all_unmapped:
            scope_actions.append({
                'issue_type': 'missing_mapping',
                'title': '存在未确认行情映射的标的',
                'date_from': eff_from.isoformat(),
                'date_to': hist_end.isoformat() if eff_from <= hist_end else eff_to.isoformat(),
                'day_count': len(hist_days),
                'symbols': all_unmapped,
                'action_kind': 'open_market_settings',
                'action_label': '定位标的映射',
            })
        all_missing_px = sorted({s for r in rows for s in r['missing_price_symbols']})
        if all_missing_px:
            scope_actions.append({
                'issue_type': 'missing_price',
                'title': '缺失持仓期历史收盘价',
                'date_from': eff_from.isoformat(),
                'date_to': hist_end.isoformat() if eff_from <= hist_end else eff_to.isoformat(),
                'day_count': len(hist_days),
                'symbols': all_missing_px,
                'action_kind': 'run_trial_backfill',
                'action_label': '试算并补齐行情',
            })

        return {
            'currency': cur,
            'from': eff_from.isoformat(),
            'to': eff_to.isoformat(),
            'today_bj': today_bj.isoformat(),
            'yesterday_bj': yesterday_bj.isoformat(),
            'fetched_at': datetime.now(BJ_TZ).isoformat(),
            'mapping_digest': bf.compute_scope_mapping_digest_for_range(session, owner, cur, eff_to, date_from=eff_from),
            'rows': rows,
            'portfolio_issues': portfolio_issues,
            'action_items': scope_actions,
        }

    return run_readonly_analytics_session(owner, _run)
