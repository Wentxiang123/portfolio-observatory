#!/usr/bin/env python3
"""Lightweight strictly read-only shadow verification tool for Portfolio Live PnL & PnL Calendar.

Implements P0 Section 7 item 4 verification checklist:
1. Quote timestamps & lag during CN trading hours (09:30-11:30, 13:00-15:00 BJ).
2. Evening official NAV settlement switch (feeder_estimate/carry_nav -> official_nav,
   `净值校正` marker idempotency, `estimate` vs `settled` mode preservation).
3. Unrounded Decimal parity between live chart end-point (`points[-1]`), live headline,
   breakdown sum, and portfolio PnL calendar (`net_pnl`, `closing_total`, `timeline[-1]`).
4. In-transit / pending-verification hygiene check.
5. Strict non-trading-day guard: on weekends or CN market holidays, NEVER claims a live
   trading-day pass (`verdict = NON_TRADING_DAY_SKIPPED`).

Strictly read-only: NEVER modifies DB rows, NEVER calls POST /refresh, NEVER starts services
or opens a browser.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys
from typing import Any
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parents[1]
API_DIR = ROOT_DIR / 'services' / 'api'
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

BJ_TZ = ZoneInfo('Asia/Shanghai')
STALE_THRESHOLD_SEC = 300
PARITY_TOLERANCE = Decimal('0.001')


def _d(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool) or val == '':
        return None
    try:
        out = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


def _parse_iso_bj(val: Any) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(str(val).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ_TZ)
        return dt.astimezone(BJ_TZ)
    except ValueError:
        return None


def _cn_session_phase(dt_bj: datetime, *, is_trading_day: bool) -> str:
    if not is_trading_day:
        return 'non_trading_day'
    hm = dt_bj.hour * 60 + dt_bj.minute
    if hm < 9 * 60 + 30:
        return 'pre_open'
    if hm <= 11 * 60 + 30:
        return 'morning_session'
    if hm < 13 * 60:
        return 'lunch_break'
    if hm <= 15 * 60:
        return 'afternoon_session'
    if hm < 19 * 60 + 30:
        return 'post_close_pre_nav'
    if hm <= 23 * 60:
        return 'evening_nav_window'
    return 'late_evening'


def build_shadow_report(
    live_views: dict[str, dict[str, Any]],
    cal_views: dict[str, dict[str, Any]],
    *,
    target_day: date,
    checked_at_bj: datetime,
    is_cn_trading_day: bool,
) -> dict[str, Any]:
    """Pure, deterministic, read-only evaluator producing structured shadow verification results."""
    checked_bj = checked_at_bj.astimezone(BJ_TZ)
    is_today = target_day == checked_bj.date()
    session_phase = (
        _cn_session_phase(checked_bj, is_trading_day=is_cn_trading_day)
        if is_today
        else ('historical_trading_day' if is_cn_trading_day else 'non_trading_day')
    )
    in_active_cn_session = session_phase in {'morning_session', 'afternoon_session'}

    currencies = sorted(set(live_views.keys()) | set(cal_views.keys()))
    primary_cur = 'CNY' if 'CNY' in live_views else (currencies[0] if currencies else 'CNY')
    primary_live = live_views.get(primary_cur) or {}

    issues: list[str] = []
    warnings: list[str] = []

    if not is_cn_trading_day:
        warnings.append(
            f'{target_day.isoformat()} 为非境内交易日（周末/节假日休市），仅执行只读结构与缓存体检，不作为实盘交易日影子验收结论。'
        )

    # 1. Quote freshness & per-fund timing check
    dq = primary_live.get('data_quality') or {}
    latest_quote_str = dq.get('latest_quote_at')
    updated_at_str = primary_live.get('updated_at')
    latest_quote_dt = _parse_iso_bj(latest_quote_str)
    updated_dt = _parse_iso_bj(updated_at_str)
    ref_clock = checked_bj if is_today else (updated_dt or checked_bj)

    quote_lag_sec = (
        max(0, int((ref_clock - latest_quote_dt).total_seconds()))
        if latest_quote_dt is not None
        else None
    )

    fund_checks: list[dict[str, Any]] = []
    for fd in primary_live.get('fund_details') or []:
        tier = fd.get('valuation_tier')
        p_time_str = fd.get('proxy_last_time')
        p_dt = _parse_iso_bj(p_time_str)
        p_lag = max(0, int((ref_clock - p_dt).total_seconds())) if p_dt is not None else None
        f_item = {
            'fund_code': fd.get('fund_code'),
            'symbol': fd.get('symbol'),
            'valuation_tier': tier,
            'valuation_label': fd.get('valuation_label'),
            'proxy_symbol': fd.get('proxy_symbol'),
            'proxy_last_time': p_time_str,
            'proxy_lag_sec': p_lag,
            'official_nav_date': fd.get('official_nav_date'),
            'ex_div_amount': fd.get('ex_div_amount'),
            'settlement_delta': fd.get('settlement_delta'),
            'warning': fd.get('warning'),
        }
        fund_checks.append(f_item)
        if in_active_cn_session and tier == 'feeder_estimate':
            if p_dt is None:
                issues.append(f'交易时段联接基金 {fd.get("symbol")} 缺少目标 ETF 报价时间戳')
            elif p_lag is not None and p_lag > STALE_THRESHOLD_SEC:
                issues.append(
                    f'交易时段联接基金 {fd.get("symbol")} ({fd.get("proxy_symbol")}) 报价延迟 {p_lag}s (> {STALE_THRESHOLD_SEC}s)'
                )

    # Weekend / non-trading-day status label honesty check
    status_label = str(primary_live.get('status_label') or '')
    fsum = primary_live.get('fund_summary') or {}
    if int(fsum.get('feeder_estimate_count') or 0) == 0 and '联接估算中' in status_label:
        issues.append(f'状态文案失真：feeder_estimate_count=0 但 status_label="{status_label}"')

    # 2. Evening NAV settlement transition & idempotency check
    markers = primary_live.get('markers') or []
    nav_markers = [m for m in markers if isinstance(m, dict) and m.get('kind') == 'nav_settlement']
    seen_fund_markers: dict[str, int] = {}
    for m in nav_markers:
        for fc in m.get('funds') or []:
            seen_fund_markers[str(fc)] = seen_fund_markers.get(str(fc), 0) + 1
    dup_nav_funds = sorted(fc for fc, cnt in seen_fund_markers.items() if cnt > 1)
    if dup_nav_funds:
        issues.append(f'净值校正标记重复触发：{", ".join(dup_nav_funds)}')

    total_funds = int(fsum.get('total_count') or 0)
    official_funds = int(fsum.get('official_nav_count') or 0)
    feeder_funds = int(fsum.get('feeder_estimate_count') or 0)
    carry_waiting = int(fsum.get('carry_waiting_count') or 0)
    if total_funds == 0:
        nav_phase = 'no_cn_funds'
    elif official_funds == total_funds:
        nav_phase = 'fully_settled'
    elif official_funds > 0:
        nav_phase = 'partially_settled'
    elif not is_cn_trading_day:
        nav_phase = 'closed_carry_nav'
    else:
        nav_phase = 'awaiting_official_nav'

    # 3. Currency parity checks (live points[-1] vs live headline vs breakdown vs PnL calendar)
    parity_by_currency: dict[str, dict[str, Any]] = {}
    for cur in currencies:
        lv = live_views.get(cur) or {}
        cv = cal_views.get(cur) or {}
        cur_issues: list[str] = []

        lv_status = lv.get('status')
        if lv_status in {'empty', 'preparing', None}:
            cur_issues.append(f'{cur} 缺少已保存的 live 采样快照 (status={lv_status})')

        lv_complete = bool(lv.get('is_complete_portfolio'))
        lv_unvalued = int((lv.get('coverage') or {}).get('unvalued_count') or 0)
        lv_pending_ver = int(lv.get('pending_verification_count') or 0)
        if lv_unvalued > 0:
            cur_issues.append(f'{cur} 存在 {lv_unvalued} 项未计价标的')
        if lv_pending_ver > 0:
            cur_issues.append(f'{cur} 存在 {lv_pending_ver} 项在途/资金记录待核对')

        lv_net = _d(lv.get('net_pnl'))
        lv_tot = _d(lv.get('total_assets'))
        pts = lv.get('points') or []
        open_pt_pnl = _d(pts[0].get('net_pnl')) if pts else None
        last_pt_pnl = _d(pts[-1].get('net_pnl')) if pts else None

        if pts and open_pt_pnl is not None and abs(open_pt_pnl) > PARITY_TOLERANCE:
            cur_issues.append(f'{cur} 00:00 起点净收益不为 0 ({open_pt_pnl})')

        live_end_diff = (last_pt_pnl - lv_net) if (last_pt_pnl is not None and lv_net is not None) else None
        if live_end_diff is not None and abs(live_end_diff) > PARITY_TOLERANCE:
            cur_issues.append(f'{cur} 分时末点 ({last_pt_pnl}) 与实时净收益 ({lv_net}) 偏差 {live_end_diff}')

        bd = lv.get('breakdown') or {}
        if lv_net is not None and bd:
            bd_sum = sum((_d(bd.get(k)) or Decimal(0) for k in ('cn_fund', 'equity', 'crypto', 'fx')), Decimal(0))
            bd_diff = bd_sum - lv_net
            if abs(bd_diff) > PARITY_TOLERANCE:
                cur_issues.append(f'{cur} 分项收益之和 ({bd_sum}) 与净收益 ({lv_net}) 偏差 {bd_diff}')
        else:
            bd_diff = None

        cal_net = _d(cv.get('net_pnl'))
        cal_tot = _d(cv.get('closing_total'))
        cal_tl = cv.get('timeline') or []
        cal_last_pnl = _d(cal_tl[-1].get('pnl')) if cal_tl else None

        live_cal_pnl_diff = (lv_net - cal_net) if (lv_net is not None and cal_net is not None) else None
        live_cal_tot_diff = (lv_tot - cal_tot) if (lv_tot is not None and cal_tot is not None) else None
        cal_tl_diff = (cal_last_pnl - cal_net) if (cal_last_pnl is not None and cal_net is not None) else None

        if lv_complete and cal_net is not None and live_cal_pnl_diff is not None and abs(live_cal_pnl_diff) > Decimal('0.01'):
            cur_issues.append(f'{cur} 实时净收益 ({lv_net}) 与日历净收益 ({cal_net}) 偏差 {live_cal_pnl_diff}')
        if lv_complete and cal_tot is not None and live_cal_tot_diff is not None and abs(live_cal_tot_diff) > Decimal('0.01'):
            cur_issues.append(f'{cur} 实时总资产 ({lv_tot}) 与日历期末总额 ({cal_tot}) 偏差 {live_cal_tot_diff}')
        if cal_tl_diff is not None and abs(cal_tl_diff) > Decimal('0.01'):
            cur_issues.append(f'{cur} 日历分时末点 ({cal_last_pnl}) 与日历净收益 ({cal_net}) 偏差 {cal_tl_diff}')

        issues.extend(cur_issues)
        parity_by_currency[cur] = {
            'live_status': lv_status,
            'live_complete': lv_complete,
            'live_net_pnl': lv.get('net_pnl'),
            'live_total_assets': lv.get('total_assets'),
            'live_points_count': len(pts),
            'live_open_point_pnl': str(open_pt_pnl) if open_pt_pnl is not None else None,
            'live_last_point_pnl': str(last_pt_pnl) if last_pt_pnl is not None else None,
            'live_end_diff': str(live_end_diff) if live_end_diff is not None else None,
            'breakdown_diff': str(bd_diff) if bd_diff is not None else None,
            'calendar_summary_source': cv.get('summary_source'),
            'calendar_complete': bool(cv.get('is_complete_portfolio')),
            'calendar_net_pnl': cv.get('net_pnl'),
            'calendar_closing_total': cv.get('closing_total'),
            'calendar_last_point_pnl': str(cal_last_pnl) if cal_last_pnl is not None else None,
            'live_vs_calendar_pnl_diff': str(live_cal_pnl_diff) if live_cal_pnl_diff is not None else None,
            'live_vs_calendar_total_diff': str(live_cal_tot_diff) if live_cal_tot_diff is not None else None,
            'calendar_assets_stale': bool(cv.get('assets_stale')),
            'calendar_assets_stale_notice': cv.get('assets_stale_notice'),
            'in_transit': lv.get('in_transit'),
            'pending_verification_count': lv_pending_ver,
            'issues': cur_issues,
        }

    # Final honest verdict
    if issues:
        verdict = 'FAIL'
        live_trading_verified = False
    elif not is_cn_trading_day:
        verdict = 'NON_TRADING_DAY_SKIPPED'
        live_trading_verified = False
    elif nav_phase in {'fully_settled', 'no_cn_funds'}:
        verdict = 'TRADING_DAY_SETTLED_PASS'
        live_trading_verified = True
    else:
        verdict = 'TRADING_DAY_INTRADAY_OK'
        live_trading_verified = False
        warnings.append(
            f'当前处于 {session_phase}（{feeder_funds} 只联接估算 / {carry_waiting} 只待净值 / {official_funds} 只已转正），需在晚间净值公布后再次运行完成全流程实盘核验。'
        )

    return {
        'date': target_day.isoformat(),
        'checked_at_bj': checked_bj.isoformat(),
        'is_cn_trading_day': is_cn_trading_day,
        'session_phase': session_phase,
        'verdict': verdict,
        'live_trading_verified': live_trading_verified,
        'read_only': True,
        'quote_freshness': {
            'latest_quote_at': latest_quote_str,
            'updated_at': updated_at_str,
            'quote_lag_sec': quote_lag_sec,
            'stale_threshold_sec': STALE_THRESHOLD_SEC,
            'stale_warnings': dq.get('stale_warnings') or [],
            'funds': fund_checks,
        },
        'nav_settlement': {
            'phase': nav_phase,
            'available_modes': primary_live.get('available_modes') or [],
            'fund_summary': fsum,
            'nav_marker_count': len(nav_markers),
            'duplicate_nav_marker_funds': dup_nav_funds,
        },
        'parity': parity_by_currency,
        'issues': issues,
        'warnings': warnings,
    }


def _load_views_from_db(owner: str, target_day: date, currencies: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    from app.db import Session, request_owner
    from app import pnl_calendar, portfolio_live

    live_views: dict[str, Any] = {}
    cal_views: dict[str, Any] = {}
    token = request_owner.set(owner)
    try:
        with Session() as s:
            for cur in currencies:
                live_views[cur] = portfolio_live.get_or_sample_live_payload(
                    s, owner, target_day, cur, mode='auto', allow_initial_sample=False
                )
                cal_views[cur] = pnl_calendar.build_portfolio_day_detail(s, owner, target_day, cur)
    finally:
        request_owner.reset(token)
    return live_views, cal_views


def _load_views_from_api(api_base: str, target_day: date, currencies: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    import httpx

    base = api_base.rstrip('/')
    day_str = target_day.isoformat()
    live_views: dict[str, Any] = {}
    cal_views: dict[str, Any] = {}
    with httpx.Client(timeout=8.0) as client:
        for cur in currencies:
            rl = client.get(f'{base}/api/portfolio/live-pnl', params={'date': day_str, 'display_currency': cur, 'allow_sample': 'false'})
            rl.raise_for_status()
            live_views[cur] = rl.json()

            rc = client.get(f'{base}/api/calendar/day', params={'scope': 'portfolio', 'date': day_str, 'display_currency': cur})
            rc.raise_for_status()
            cal_views[cur] = rc.json()
    return live_views, cal_views


def _print_human_summary(report: dict[str, Any]) -> None:
    print(f"=== 组合实时收益图只读影子核验 ({report['date']}) ===")
    print(
        f"核验时间(BJ): {report['checked_at_bj']} | 境内交易日: {'是' if report['is_cn_trading_day'] else '否（休市）'} "
        f"| 时段: {report['session_phase']}"
    )
    print(f"结论: {report['verdict']} (live_trading_verified={report['live_trading_verified']})")
    qf = report['quote_freshness']
    print(f"\n[1. 报价时间与延迟] latest_quote_at={qf['latest_quote_at']} | updated_at={qf['updated_at']} | lag={qf['quote_lag_sec']}s")
    for fd in qf['funds']:
        print(
            f"  - {fd['symbol']} ({fd['valuation_tier']}): {fd['valuation_label']} | "
            f"proxy={fd['proxy_symbol']} last={fd['proxy_last_time']} lag={fd['proxy_lag_sec']}s | "
            f"nav_date={fd['official_nav_date']} ex_div={fd['ex_div_amount']}"
        )
    ns = report['nav_settlement']
    print(
        f"\n[2. 净值切换] phase={ns['phase']} | modes={ns['available_modes']} | "
        f"markers={ns['nav_marker_count']} | summary={ns['fund_summary']}"
    )
    print("\n[3. 日历末点与分时对齐]")
    for cur, p in report['parity'].items():
        print(
            f"  - {cur}: live_net={p['live_net_pnl']} (last_pt={p['live_last_point_pnl']}, diff={p['live_end_diff']}) | "
            f"cal_net={p['calendar_net_pnl']} (src={p['calendar_summary_source']}, live_vs_cal={p['live_vs_calendar_pnl_diff']}) | "
            f"in_transit={p['in_transit']} | pending_ver={p['pending_verification_count']}"
        )
    if report['warnings']:
        print("\n[提示]")
        for w in report['warnings']:
            print(f"  * {w}")
    if report['issues']:
        print("\n[异常项]")
        for i in report['issues']:
            print(f"  ! {i}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Read-only shadow verification for Portfolio Live PnL & PnL Calendar.')
    parser.add_argument('--date', dest='day_str', default=None, help='Beijing date YYYY-MM-DD (default: today)')
    parser.add_argument('--owner', default=None, help='Owner id (default: local owner)')
    parser.add_argument('--currencies', default='CNY,USD', help='Comma-separated display currencies (default: CNY,USD)')
    parser.add_argument('--api-base', default=None, help='Optional read-only HTTP GET base URL, e.g. http://127.0.0.1:8000')
    parser.add_argument('--json', dest='as_json', action='store_true', help='Output JSON report')
    args = parser.parse_args(argv)

    from app.local_mode import resolve_local_owner
    from app.position_events import is_market_trading_day

    checked_bj = datetime.now(timezone.utc).astimezone(BJ_TZ)
    target_day = date.fromisoformat(args.day_str) if args.day_str else checked_bj.date()
    owner = args.owner or resolve_local_owner()
    currencies = [c.strip().upper() for c in args.currencies.split(',') if c.strip()]
    if not currencies:
        currencies = ['CNY']

    is_cn_td = is_market_trading_day('CN_SH', target_day)
    if args.api_base:
        live_views, cal_views = _load_views_from_api(args.api_base, target_day, currencies)
    else:
        live_views, cal_views = _load_views_from_db(owner, target_day, currencies)

    report = build_shadow_report(
        live_views,
        cal_views,
        target_day=target_day,
        checked_at_bj=checked_bj,
        is_cn_trading_day=is_cn_td,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human_summary(report)
    return 2 if report['verdict'] == 'FAIL' else 0


if __name__ == '__main__':
    raise SystemExit(main())
