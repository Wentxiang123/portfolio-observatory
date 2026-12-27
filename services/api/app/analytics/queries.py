"""Read-only analytics query service shared by FastAPI routes and local tools."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from sqlalchemy import select

from .. import daily_pnl_repo, db, market_sessions, pnl_calendar, trades_unified
from ..v3_models import DailyPnlRow
from . import behavior as behavior_mod, performance as perf_mod, review as review_mod
from .schemas import (
    CALCULATION_VERSION,
    AnalyticsEvidenceParams,
    AnalyticsQueryParams,
    AnalyticsScope,
    AnalyticsScopeCurrency,
    AnalyticsScopesResponse,
    AnalyticsStatus,
    AttributionData,
    AttributionQueryParams,
    AttributionResponse,
    BehaviorResponse,
    CoverageData,
    CoverageGap,
    CoverageResponse,
    CoverageSummary,
    DailyBreakdownItem,
    DayPhase,
    EvidenceData,
    EvidenceRef,
    EvidenceResponse,
    EvidenceTradeItem,
    EvidenceTradeSummary,
    LiveVersionMetadata,
    MetricAvailability,
    PerformanceQueryParams,
    PerformanceResponse,
    QualitySummary,
    ReviewQueryParams,
    ReviewResponse,
    SettlementState,
)
from .snapshot import (
    AnalyticsSnapshot,
    assert_snapshot_live_version_consistent,
    load_or_reuse_snapshot,
    run_readonly_analytics_session,
)

MIN_CALCULATION_VERSION = CALCULATION_VERSION
MAX_SUPPORTED_CALCULATION_VERSION = CALCULATION_VERSION


def _parse_int_version(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text and (text.isdigit() or (text.startswith('-') and text[1:].isdigit())):
            return int(text)
    return None


def _parse_dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = Decimal(text)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


def _fmt_dec(val: Decimal | None) -> str | None:
    if val is None:
        return None
    if val == 0:
        return '0'
    return format(val, 'f')


def _currency_tolerance(currency: str) -> Decimal:
    cur = currency.upper()
    if cur == 'JPY':
        return Decimal('1')
    if cur in {'USD', 'CNY', 'HKD', 'MYR', 'EUR', 'GBP', 'SGD', 'USDT', 'USDC'}:
        return Decimal('0.02')
    return Decimal('0.01')


@dataclass(frozen=True)
class _EvaluatedSnapshot:
    status: AnalyticsStatus
    coverage: CoverageSummary
    quality: QualitySummary
    reason_codes: list[str]
    warnings: list[str]
    coverage_data: CoverageData
    attribution_data: AttributionData
    coverage_evidence: list[EvidenceRef]
    attribution_evidence: list[EvidenceRef]
    full_range_computable: bool = False


def _classify_gap_day(
    snap: AnalyticsSnapshot,
    day_obj: date,
    doc: Mapping[str, Any] | None,
    *,
    doc_status: str,
    day_reasons: list[str],
    missing_count: int,
    fallback_markets: set[str],
    fallback_asset_types: set[str],
) -> tuple[DayPhase, SettlementState | None, list[str], str]:
    """Classify a gap day into (day_phase, settlement_state, evidence_codes, bucket).

    `bucket` is one of: `'historical' | 'today_pending' | 'today_anomaly' | 'future'`.
    Uses ONLY already-loaded snapshot docs, recalc marks, and local `market_sessions` (zero replay).
    """
    if day_obj > snap.today_bj:
        return 'future', None, ['after_today_bj'], 'future'

    evidence_codes: list[str] = []

    def add_ev(code: str) -> None:
        if code not in evidence_codes:
            evidence_codes.append(code)

    if day_obj < snap.today_bj:
        if doc is None:
            add_ev('missing_daily_doc')
            return 'historical', 'unknown', evidence_codes, 'historical'
        if 'missing_valuation' in day_reasons:
            add_ev('missing_asset_price')
        if 'cash_conflict' in day_reasons:
            add_ev('cash_conflict')
        if 'stale_revision' in day_reasons:
            if snap.earliest_invalidation_date is not None and day_obj >= snap.earliest_invalidation_date:
                add_ev('recalc_mark_active')
            else:
                add_ev('ledger_version_mismatch')
        if any(
            r in day_reasons
            for r in ('stale_calculation_version', 'unsupported_calculation_version', 'missing_calculation_version')
        ):
            add_ev('calculation_version_mismatch')
        if 'missing_doc_ledger_version' in day_reasons:
            add_ev('missing_doc_ledger_version')
        if 'daily_reconciliation_mismatch' in day_reasons or 'opening_closing_mismatch' in day_reasons:
            add_ev('reconciliation_mismatch')
        if 'settlement_not_allowed' in day_reasons:
            add_ev('settlement_not_allowed')
        if 'estimated_valuation' in day_reasons:
            add_ev('estimated_valuation')
        if 'missing_day' in day_reasons:
            add_ev('missing_daily_doc')

        has_anomaly = any(
            r in day_reasons
            for r in (
                'missing_valuation',
                'cash_conflict',
                'stale_revision',
                'stale_calculation_version',
                'unsupported_calculation_version',
                'missing_calculation_version',
                'missing_doc_ledger_version',
                'daily_reconciliation_mismatch',
                'opening_closing_mismatch',
                'missing_daily_totals',
                'settlement_not_allowed',
            )
        )
        if has_anomaly:
            return 'historical', 'anomaly', evidence_codes, 'historical'
        if doc_status in {'missing', 'empty', ''}:
            return 'historical', 'unknown', evidence_codes, 'historical'
        return 'historical', 'settled', evidence_codes, 'historical'

    # day_obj == snap.today_bj
    hard_anomaly_reasons = {
        'cash_conflict',
        'stale_revision',
        'stale_calculation_version',
        'unsupported_calculation_version',
        'missing_calculation_version',
        'missing_doc_ledger_version',
        'daily_reconciliation_mismatch',
        'opening_closing_mismatch',
        'missing_daily_totals',
    }
    if any(r in hard_anomaly_reasons for r in day_reasons):
        for r in day_reasons:
            if r in hard_anomaly_reasons:
                add_ev(r)
        return 'today', 'anomaly', evidence_codes, 'today_anomaly'

    doc_markets = set(doc.get('markets') or ()) if doc is not None else set()
    doc_asset_types = set(doc.get('asset_types') or ()) if doc is not None else set()
    eff_markets = doc_markets or fallback_markets
    eff_asset_types = doc_asset_types or fallback_asset_types

    now_bj_dt = datetime.fromisoformat(snap.as_of_bj)
    now_utc = now_bj_dt.astimezone(timezone.utc)

    intraday_markets: list[str] = []
    pending_markets: list[str] = []
    fund_pending = False

    for mkt in sorted(eff_markets):
        if mkt == 'FUND_CN':
            if market_sessions.is_trading_day('CN_SH', day_obj):
                if now_bj_dt.hour < 22:
                    fund_pending = True
                    add_ev('fund_nav_pending_publish')
            else:
                add_ev('market_closed:FUND_CN')
        elif mkt in market_sessions.CONTINUOUS_MARKETS:
            if market_sessions.is_market_open(mkt, now_utc):
                intraday_markets.append(mkt)
                add_ev(f'market_intraday:{mkt}')
            else:
                add_ev(f'market_closed:{mkt}')
        elif mkt in market_sessions.ALL_CALENDAR_MARKETS:
            if market_sessions.is_market_open(mkt, now_utc):
                intraday_markets.append(mkt)
                add_ev(f'market_intraday:{mkt}')
            else:
                sb = market_sessions.get_session_bounds_utc(mkt, day_obj)
                if sb is not None:
                    if now_utc < sb.open_utc:
                        pending_markets.append(mkt)
                        add_ev(f'market_pre_open:{mkt}')
                    elif now_utc < sb.auction_end_utc:
                        intraday_markets.append(mkt)
                        add_ev(f'market_intraday:{mkt}')
                    else:
                        add_ev(f'market_closed_after_session:{mkt}')
                else:
                    add_ev(f'market_closed:{mkt}')

    if 'fund' in eff_asset_types and 'FUND_CN' not in eff_markets and snap.currency == 'CNY':
        if market_sessions.is_trading_day('CN_SH', day_obj) and now_bj_dt.hour < 22:
            fund_pending = True
            add_ev('fund_nav_pending_publish')

    if intraday_markets:
        return 'today', 'intraday', evidence_codes, 'today_pending'
    if fund_pending or pending_markets:
        return 'today', 'pending_publish', evidence_codes, 'today_pending'
    if doc is not None and (doc_status == 'provisional' or bool(doc.get('is_provisional'))):
        add_ev('doc_provisional')
        return 'today', 'pending_publish', evidence_codes, 'today_pending'
    if doc is not None and doc.get('settlement_allowed') is False:
        add_ev('settlement_not_allowed')
        return 'today', 'anomaly', evidence_codes, 'today_anomaly'
    if doc is None:
        if not eff_markets:
            add_ev('no_daily_doc_and_no_market_evidence')
        else:
            add_ev('missing_daily_doc')
        return 'today', 'unknown', evidence_codes, 'today_anomaly'
    if missing_count > 0:
        add_ev('missing_asset_price')
        return 'today', 'anomaly', evidence_codes, 'today_anomaly'
    if 'estimated_valuation' in day_reasons:
        add_ev('estimated_valuation')
        return 'today', 'settled', evidence_codes, 'today_anomaly'
    return 'today', 'unknown', evidence_codes, 'today_anomaly'


def _evaluate_snapshot(snap: AnalyticsSnapshot) -> _EvaluatedSnapshot:
    tol = _currency_tolerance(snap.currency)
    effective_days: list[tuple[str, Mapping[str, Any] | None]] = []
    future_excluded_dates: list[str] = []
    for iso_day, doc in snap.days:
        try:
            d_obj = date.fromisoformat(iso_day)
        except ValueError:
            d_obj = snap.today_bj
        if d_obj > snap.today_bj:
            future_excluded_dates.append(iso_day)
        else:
            effective_days.append((iso_day, doc))

    fallback_markets: set[str] = set()
    fallback_asset_types: set[str] = set()
    for _iso, doc in effective_days:
        if doc is None:
            continue
        for m in (doc.get('markets') or ()):
            if isinstance(m, str) and m:
                fallback_markets.add(m)
        for at in (doc.get('asset_types') or ()):
            if isinstance(at, str) and at:
                fallback_asset_types.add(at)

    expected_days = len(effective_days)
    covered_days = 0
    missing_dates: list[str] = []
    estimated_dates: list[str] = []
    stale_dates: list[str] = []
    historical_gap_dates: list[str] = []
    today_pending_dates: list[str] = []
    today_anomaly_dates: list[str] = []
    missing_symbols_set: set[str] = set()
    gaps: list[CoverageGap] = []
    reason_codes: list[str] = []
    warnings: list[str] = []
    coverage_evidence: list[EvidenceRef] = []
    attribution_evidence: list[EvidenceRef] = []

    def add_reason(code: str) -> None:
        if code not in reason_codes:
            reason_codes.append(code)

    def add_warning(msg: str) -> None:
        if msg not in warnings:
            warnings.append(msg)

    def _record_gap_bucket(iso_day: str, bucket: str) -> None:
        if bucket == 'historical':
            if iso_day not in historical_gap_dates:
                historical_gap_dates.append(iso_day)
        elif bucket == 'today_pending':
            if iso_day not in today_pending_dates:
                today_pending_dates.append(iso_day)
        elif bucket == 'today_anomaly':
            if iso_day not in today_anomaly_dates:
                today_anomaly_dates.append(iso_day)

    missing_ledger_version = snap.ledger_version is None
    if missing_ledger_version:
        add_reason('missing_ledger_version')
        add_warning('账本版本记录缺失，当前结果未与账本版本核验。')

    first_covered_date: str | None = None
    last_covered_date: str | None = None

    any_estimated = False
    any_stale = False
    any_unsupported_calc_version = False
    any_cash_conflict = False
    any_settlement_blocked = False
    any_daily_recon_mismatch = False
    any_continuity_break = False
    all_days_have_totals = expected_days > 0
    all_days_have_components = expected_days > 0

    first_opening: Decimal | None = None
    last_closing: Decimal | None = None
    prev_closing: Decimal | None = None

    with localcontext() as ctx:
        ctx.prec = 192
        sum_net_flow = Decimal(0)
        sum_net_pnl = Decimal(0)
        sum_price_pnl = Decimal(0)
        sum_dividends = Decimal(0)
        sum_trade_fees = Decimal(0)
        sum_standalone_fees = Decimal(0)
        sum_withholding_tax = Decimal(0)
        sum_unattributed = Decimal(0)
        has_price_pnl = True
        has_unattributed = True

        for idx, (iso_day, doc) in enumerate(effective_days):
            day_obj = date.fromisoformat(iso_day)
            if doc is None:
                missing_dates.append(iso_day)
                d_phase, s_state, ev_codes, bucket = _classify_gap_day(
                    snap,
                    day_obj,
                    None,
                    doc_status='missing',
                    day_reasons=['missing_day'],
                    missing_count=0,
                    fallback_markets=fallback_markets,
                    fallback_asset_types=fallback_asset_types,
                )
                _record_gap_bucket(iso_day, bucket)
                gaps.append(
                    CoverageGap(
                        date=iso_day,
                        status='missing',
                        reasons=['missing_day'],
                        day_phase=d_phase,
                        settlement_state=s_state,
                        evidence_codes=ev_codes,
                    )
                )
                all_days_have_totals = False
                all_days_have_components = False
                prev_closing = None
                continue

            day_reasons: list[str] = []
            doc_status = str(doc.get('status') or '').strip().lower()
            raw_missing_count = doc.get('missing_count')
            if raw_missing_count is None:
                missing_count = 0
            else:
                parsed_missing = _parse_int_version(raw_missing_count)
                missing_count = parsed_missing if parsed_missing is not None else 1
            is_estimated = bool(doc.get('is_estimated')) or bool(doc.get('is_provisional')) or doc_status == 'provisional'
            cash_conflict = bool(doc.get('cash_conflict'))
            settlement_allowed = doc.get('settlement_allowed') is not False

            day_open = _parse_dec(doc.get('opening_total'))
            day_close = _parse_dec(doc.get('closing_total'))
            day_flow = _parse_dec(doc.get('net_flow'))
            day_net_pnl = _parse_dec(doc.get('net_pnl'))
            day_missing_symbols = [
                str(sym) for sym in (doc.get('missing_symbols') or ()) if isinstance(sym, str) and sym
            ]
            for sym in day_missing_symbols:
                missing_symbols_set.add(sym)

            if doc_status in {'missing', 'empty', 'future', ''} or missing_count > 0:
                day_reasons.append('missing_valuation' if missing_count > 0 else 'missing_day')
                missing_dates.append(iso_day)
                d_phase, s_state, ev_codes, bucket = _classify_gap_day(
                    snap,
                    day_obj,
                    doc,
                    doc_status=doc_status or 'missing',
                    day_reasons=day_reasons,
                    missing_count=missing_count,
                    fallback_markets=fallback_markets,
                    fallback_asset_types=fallback_asset_types,
                )
                _record_gap_bucket(iso_day, bucket)
                gaps.append(
                    CoverageGap(
                        date=iso_day,
                        status=doc_status or 'missing',
                        reasons=day_reasons,
                        missing_symbols=day_missing_symbols,
                        day_phase=d_phase,
                        settlement_state=s_state,
                        evidence_codes=ev_codes,
                    )
                )
                all_days_have_totals = False
                all_days_have_components = False
                prev_closing = None
                continue

            covered_days += 1
            if first_covered_date is None:
                first_covered_date = iso_day
            last_covered_date = iso_day

            if is_estimated:
                any_estimated = True
                estimated_dates.append(iso_day)
                day_reasons.append('estimated_valuation')
                add_reason('estimated_valuation')

            if cash_conflict:
                any_cash_conflict = True
                day_reasons.append('cash_conflict')
                add_reason('cash_conflict')

            if not settlement_allowed:
                any_settlement_blocked = True
                day_reasons.append('settlement_not_allowed')
                add_reason('settlement_not_allowed')

            calc_ver = doc.get('calculation_version')
            if calc_ver is None:
                any_stale = True
                day_reasons.append('missing_calculation_version')
                add_reason('missing_calculation_version')
            else:
                parsed_calc_ver = _parse_int_version(calc_ver)
                if parsed_calc_ver is None or parsed_calc_ver > MAX_SUPPORTED_CALCULATION_VERSION:
                    any_stale = True
                    any_unsupported_calc_version = True
                    day_reasons.append('unsupported_calculation_version')
                    add_reason('unsupported_calculation_version')
                elif parsed_calc_ver < MIN_CALCULATION_VERSION:
                    any_stale = True
                    day_reasons.append('stale_calculation_version')
                    add_reason('stale_calculation_version')

            doc_lv = doc.get('ledger_version')
            if doc_lv is None:
                any_stale = True
                day_reasons.append('missing_doc_ledger_version')
                add_reason('missing_doc_ledger_version')
            else:
                parsed_doc_lv = _parse_int_version(doc_lv)
                if parsed_doc_lv is None:
                    any_stale = True
                    day_reasons.append('stale_revision')
                    add_reason('stale_revision')
                elif snap.ledger_version is not None and parsed_doc_lv != snap.ledger_version:
                    any_stale = True
                    day_reasons.append('stale_revision')
                    add_reason('stale_revision')

            if snap.earliest_invalidation_date is not None:
                try:
                    day_obj = date.fromisoformat(iso_day)
                except ValueError:
                    day_obj = None
                if day_obj is not None and day_obj >= snap.earliest_invalidation_date:
                    any_stale = True
                    if 'stale_revision' not in day_reasons:
                        day_reasons.append('stale_revision')
                    add_reason('stale_revision')

            if any(
                r in day_reasons
                for r in (
                    'stale_revision',
                    'stale_calculation_version',
                    'unsupported_calculation_version',
                    'missing_calculation_version',
                    'missing_doc_ledger_version',
                )
            ):
                stale_dates.append(iso_day)

            if idx == 0:
                first_opening = day_open
                if first_opening is None:
                    day_reasons.append('missing_opening')
                    add_reason('missing_opening')
            if idx == expected_days - 1:
                last_closing = day_close
                if last_closing is None:
                    day_reasons.append('missing_closing')
                    add_reason('missing_closing')

            if day_open is None or day_close is None or day_flow is None or day_net_pnl is None:
                all_days_have_totals = False
                day_reasons.append('missing_daily_totals')
                add_reason('missing_daily_totals')
                prev_closing = None
            else:
                daily_diff = (day_close - day_open - day_flow) - day_net_pnl
                if abs(daily_diff) > tol:
                    any_daily_recon_mismatch = True
                    day_reasons.append('daily_reconciliation_mismatch')
                    add_reason('daily_reconciliation_mismatch')
                if prev_closing is not None and abs(day_open - prev_closing) > tol:
                    any_continuity_break = True
                    day_reasons.append('opening_closing_mismatch')
                    add_reason('opening_closing_mismatch')
                prev_closing = day_close
                sum_net_flow += day_flow
                sum_net_pnl += day_net_pnl

                if day_net_pnl != 0:
                    attribution_evidence.append(
                        EvidenceRef(
                            id=f'day:{iso_day}:net_pnl',
                            metric='net_pnl',
                            kind='daily_reconciliation',
                            date=iso_day,
                            amount=_fmt_dec(day_net_pnl),
                        )
                    )
                if day_flow != 0:
                    attribution_evidence.append(
                        EvidenceRef(
                            id=f'day:{iso_day}:net_flow',
                            metric='net_flow',
                            kind='daily_reconciliation',
                            date=iso_day,
                            amount=_fmt_dec(day_flow),
                        )
                    )

            day_price_pnl = _parse_dec(doc.get('pnl'))
            if day_price_pnl is None:
                has_price_pnl = False
            else:
                sum_price_pnl += day_price_pnl

            day_unattr = _parse_dec(doc.get('unattributed_pnl'))
            if day_unattr is None:
                has_unattributed = False
            else:
                sum_unattributed += day_unattr

            comps = doc.get('ledger_components')
            if isinstance(comps, Mapping):
                c_trade_fees = _parse_dec(comps.get('trade_fees'))
                c_dividends = _parse_dec(comps.get('dividends'))
                c_standalone = _parse_dec(comps.get('standalone_fees'))
                c_tax = _parse_dec(comps.get('withholding_tax'))
                if None in (c_trade_fees, c_dividends, c_standalone, c_tax):
                    all_days_have_components = False
                else:
                    assert c_trade_fees is not None and c_dividends is not None
                    assert c_standalone is not None and c_tax is not None
                    sum_trade_fees += c_trade_fees
                    sum_dividends += c_dividends
                    sum_standalone_fees += c_standalone
                    sum_withholding_tax += c_tax
                    for metric_name, metric_val in (
                        ('trade_fees', c_trade_fees),
                        ('dividends', c_dividends),
                        ('standalone_fees', c_standalone),
                        ('withholding_tax', c_tax),
                    ):
                        if metric_val != 0:
                            attribution_evidence.append(
                                EvidenceRef(
                                    id=f'day:{iso_day}:{metric_name}',
                                    metric=metric_name,
                                    kind='daily_ledger_component',
                                    date=iso_day,
                                    amount=_fmt_dec(metric_val),
                                )
                            )
            else:
                all_days_have_components = False

            if day_reasons:
                d_phase, s_state, ev_codes, bucket = _classify_gap_day(
                    snap,
                    day_obj,
                    doc,
                    doc_status=doc_status or 'partial',
                    day_reasons=day_reasons,
                    missing_count=missing_count,
                    fallback_markets=fallback_markets,
                    fallback_asset_types=fallback_asset_types,
                )
                _record_gap_bucket(iso_day, bucket)
                gaps.append(
                    CoverageGap(
                        date=iso_day,
                        status=doc_status or 'partial',
                        reasons=day_reasons,
                        missing_symbols=day_missing_symbols,
                        day_phase=d_phase,
                        settlement_state=s_state,
                        evidence_codes=ev_codes,
                    )
                )

        missing_days = expected_days - covered_days
        if missing_days > 0:
            add_reason('missing_days')
            add_warning(f'区间内缺失 {missing_days}/{expected_days} 天完整日历记录，不以部分日期替代整段净损益。')
        if any_estimated:
            add_warning(f'区间内有 {len(estimated_dates)} 天包含估算或暂估数据。')
        if any_stale:
            add_warning(f'区间内有 {len(stale_dates)} 天记录与当前账本或计算版本不一致。')
        if any_unsupported_calc_version:
            add_warning(f'区间内存在未知或未来计算版本记录（当前仅支持 v{CALCULATION_VERSION}），已拒绝按整段汇总。')
        if any_cash_conflict:
            add_warning('区间内存在现金冲突日，无法确认完整对账。')
        if any_settlement_blocked:
            add_warning('区间内存在未允许结算的日期。')
        if any_daily_recon_mismatch or any_continuity_break:
            add_warning('区间内存在单日或跨日期初/期末对账差额。')

        full_range_computable = (
            covered_days == expected_days
            and expected_days > 0
            and all_days_have_totals
            and first_opening is not None
            and last_closing is not None
            and not any_cash_conflict
            and not any_stale
            and not missing_ledger_version
        )

        reconcile_diff: Decimal | None = None
        reconciled = False
        if full_range_computable:
            assert first_opening is not None and last_closing is not None
            reconcile_diff = (last_closing - first_opening - sum_net_flow) - sum_net_pnl
            if abs(reconcile_diff) > tol:
                add_reason('range_reconciliation_mismatch')
                add_warning(f'区间对账差额为 {_fmt_dec(reconcile_diff)} {snap.currency}，超出允许容差。')
            reconciled = (
                abs(reconcile_diff) <= tol
                and not any_daily_recon_mismatch
                and not any_continuity_break
                and not any_cash_conflict
                and not any_settlement_blocked
            )

        if covered_days == 0:
            status: AnalyticsStatus = 'unavailable'
        elif (
            full_range_computable
            and reconciled
            and not any_estimated
            and not any_stale
            and not missing_ledger_version
        ):
            status = 'complete'
        else:
            status = 'partial'

        coverage_summary = CoverageSummary(
            expected_days=expected_days,
            covered_days=covered_days,
            missing_days=missing_days,
            estimated_days=len(estimated_dates),
            stale_days=len(stale_dates),
        )
        quality_summary = QualitySummary(
            estimated=any_estimated,
            stale=any_stale or missing_ledger_version,
            reconciled=reconciled,
            ledger_version=snap.ledger_version,
            missing_ledger_version=missing_ledger_version,
        )

        if full_range_computable:
            attribution_data = AttributionData(
                opening=_fmt_dec(first_opening),
                closing=_fmt_dec(last_closing),
                net_flow=_fmt_dec(sum_net_flow),
                net_pnl=_fmt_dec(sum_net_pnl),
                price_pnl=_fmt_dec(sum_price_pnl) if has_price_pnl else None,
                dividends=_fmt_dec(sum_dividends) if all_days_have_components else None,
                trade_fees=_fmt_dec(sum_trade_fees) if all_days_have_components else None,
                standalone_fees=_fmt_dec(sum_standalone_fees) if all_days_have_components else None,
                withholding_tax=_fmt_dec(sum_withholding_tax) if all_days_have_components else None,
                unattributed_pnl=_fmt_dec(sum_unattributed) if has_unattributed else None,
                reconcile_diff=_fmt_dec(reconcile_diff),
            )
            attribution_evidence.insert(
                0,
                EvidenceRef(
                    id=f'recon:{snap.date_from.isoformat()}:{snap.date_to.isoformat()}:{snap.currency}',
                    metric='net_pnl',
                    kind='daily_reconciliation',
                    amount=_fmt_dec(sum_net_pnl),
                    note=f'{covered_days}/{expected_days} 天逐日对平' if reconciled else '存在对账或质量差异',
                ),
            )
        else:
            attribution_data = AttributionData(
                opening=_fmt_dec(first_opening),
                closing=_fmt_dec(last_closing),
                net_flow=None,
                net_pnl=None,
                price_pnl=None,
                dividends=None,
                trade_fees=None,
                standalone_fees=None,
                withholding_tax=None,
                unattributed_pnl=None,
                reconcile_diff=None,
            )

        coverage_evidence.append(
            EvidenceRef(
                id=f'cov:{snap.date_from.isoformat()}:{snap.date_to.isoformat()}:{snap.currency}',
                metric='coverage',
                kind='daily_snapshot_coverage',
                note=f'已覆盖 {covered_days}/{expected_days} 天',
            )
        )

        metrics = [
            MetricAvailability(
                metric='net_pnl',
                available=full_range_computable,
                status=status,
                reason_codes=list(reason_codes),
            ),
            MetricAvailability(
                metric='attribution',
                available=full_range_computable and all_days_have_components,
                status=status if all_days_have_components else ('unavailable' if covered_days == 0 else 'partial'),
                reason_codes=list(reason_codes) if all_days_have_components else [*reason_codes, 'missing_ledger_components'],
            ),
        ]

        coverage_data = CoverageData(
            as_of_bj=snap.as_of_bj,
            today_bj=snap.today_bj.isoformat(),
            first_covered_date=first_covered_date,
            last_covered_date=last_covered_date,
            missing_dates=missing_dates,
            estimated_dates=estimated_dates,
            stale_dates=stale_dates,
            missing_symbols=sorted(missing_symbols_set),
            historical_gap_dates=historical_gap_dates,
            today_pending_dates=today_pending_dates,
            today_anomaly_dates=today_anomaly_dates,
            future_excluded_dates=future_excluded_dates,
            gaps=gaps,
            metrics=metrics,
        )

    return _EvaluatedSnapshot(
        status=status,
        coverage=coverage_summary,
        quality=quality_summary,
        reason_codes=reason_codes,
        warnings=warnings,
        coverage_data=coverage_data,
        attribution_data=attribution_data,
        coverage_evidence=coverage_evidence,
        attribution_evidence=attribution_evidence,
        full_range_computable=full_range_computable,
    )


def _scope_for(snap: AnalyticsSnapshot) -> AnalyticsScope:
    return AnalyticsScope(
        portfolio='all',
        **{'from': snap.date_from.isoformat(), 'to': snap.date_to.isoformat()},
    )


def _live_version_for(snap: AnalyticsSnapshot) -> LiveVersionMetadata | None:
    if snap.live_version is None:
        return None
    return LiveVersionMetadata(
        day=snap.live_version.day,
        generation=snap.live_version.generation,
        curve_version=snap.live_version.curve_version,
        seq=snap.live_version.seq,
    )


def query_coverage(owner: str, params: AnalyticsQueryParams) -> CoverageResponse:
    """Execute read-only coverage query against a frozen snapshot."""
    snap = load_or_reuse_snapshot(
        owner,
        date_from=params.date_from,
        date_to=params.date_to,
        currency=params.currency,
        snapshot_id=params.snapshot_id,
    )
    ev = _evaluate_snapshot(snap)
    return CoverageResponse(
        calculation_version=snap.calculation_version,
        manual_revision=snap.manual_revision,
        live_version=_live_version_for(snap),
        snapshot_id=snap.snapshot_id,
        scope=_scope_for(snap),
        source=snap.source,
        as_of=snap.as_of,
        as_of_bj=snap.as_of_bj,
        today_bj=snap.today_bj.isoformat(),
        currency=snap.currency,
        valuation_mode='daily_close',
        status=ev.status,
        coverage=ev.coverage,
        quality=ev.quality,
        reason_codes=ev.reason_codes,
        warnings=ev.warnings,
        data=ev.coverage_data,
        evidence_refs=ev.coverage_evidence,
    )


def query_attribution(owner: str, params: AnalyticsQueryParams | AttributionQueryParams) -> AttributionResponse:
    """Execute read-only attribution query (original + optional display currency & contributions)."""
    snap = load_or_reuse_snapshot(
        owner,
        date_from=params.date_from,
        date_to=params.date_to,
        currency=params.currency,
        snapshot_id=params.snapshot_id,
    )
    ev = _evaluate_snapshot(snap)
    disp_cur = getattr(params, 'display_currency', None)
    enriched_attr, extra_refs = perf_mod.enrich_attribution_data(
        snap,
        ev.attribution_data,
        reconciled=ev.quality.reconciled,
        full_range_computable=ev.full_range_computable,
        display_currency=disp_cur,
    )
    return AttributionResponse(
        calculation_version=snap.calculation_version,
        manual_revision=snap.manual_revision,
        live_version=_live_version_for(snap),
        snapshot_id=snap.snapshot_id,
        scope=_scope_for(snap),
        source=snap.source,
        as_of=snap.as_of,
        currency=snap.currency,
        valuation_mode='daily_close',
        status=ev.status,
        coverage=ev.coverage,
        quality=ev.quality,
        reason_codes=ev.reason_codes,
        warnings=ev.warnings,
        data=enriched_attr,
        evidence_refs=[*ev.attribution_evidence, *extra_refs],
    )


def query_performance(owner: str, params: PerformanceQueryParams) -> PerformanceResponse:
    """Execute read-only A3 performance query (TWR, MWR/XIRR, drawdown, benchmark & risk metrics)."""
    snap = load_or_reuse_snapshot(
        owner,
        date_from=params.date_from,
        date_to=params.date_to,
        currency=params.currency,
        snapshot_id=params.snapshot_id,
    )
    ev = _evaluate_snapshot(snap)
    perf_data, perf_refs = perf_mod.compute_performance(
        snap,
        full_range_computable=ev.full_range_computable,
        reconciled=ev.quality.reconciled,
        benchmark=params.benchmark,
    )
    return PerformanceResponse(
        calculation_version=snap.calculation_version,
        manual_revision=snap.manual_revision,
        live_version=_live_version_for(snap),
        snapshot_id=snap.snapshot_id,
        scope=_scope_for(snap),
        source=snap.source,
        as_of=snap.as_of,
        currency=snap.currency,
        valuation_mode='daily_close',
        status=ev.status,
        coverage=ev.coverage,
        quality=ev.quality,
        reason_codes=ev.reason_codes,
        warnings=ev.warnings,
        data=perf_data,
        evidence_refs=[*ev.coverage_evidence, *perf_refs],
    )


def query_review(owner: str, params: ReviewQueryParams) -> ReviewResponse:
    """Execute read-only A3 weekly/monthly/quarterly/yearly review summary (strictly multi-day)."""
    snap = load_or_reuse_snapshot(
        owner,
        date_from=params.date_from,
        date_to=params.date_to,
        currency=params.currency,
        snapshot_id=params.snapshot_id,
    )
    ev = _evaluate_snapshot(snap)
    enriched_attr, attr_extra = perf_mod.enrich_attribution_data(
        snap,
        ev.attribution_data,
        reconciled=ev.quality.reconciled,
        full_range_computable=ev.full_range_computable,
        display_currency=params.display_currency,
    )
    perf_data, perf_refs = perf_mod.compute_performance(
        snap,
        full_range_computable=ev.full_range_computable,
        reconciled=ev.quality.reconciled,
        benchmark=params.benchmark,
    )
    all_refs = [*ev.coverage_evidence, *ev.attribution_evidence, *attr_extra, *perf_refs]
    review_data = review_mod.build_period_review(
        snap,
        granularity=params.granularity,
        attribution=enriched_attr,
        performance=perf_data,
        coverage=ev.coverage,
        quality=ev.quality,
        evidence_refs=all_refs,
        warnings=ev.warnings,
    )
    return ReviewResponse(
        calculation_version=snap.calculation_version,
        manual_revision=snap.manual_revision,
        live_version=_live_version_for(snap),
        snapshot_id=snap.snapshot_id,
        scope=_scope_for(snap),
        source=snap.source,
        as_of=snap.as_of,
        currency=snap.currency,
        valuation_mode='daily_close',
        status=ev.status,
        coverage=ev.coverage,
        quality=ev.quality,
        reason_codes=ev.reason_codes,
        warnings=ev.warnings,
        data=review_data,
        evidence_refs=all_refs,
    )


def query_behavior(owner: str, params: AnalyticsQueryParams) -> BehaviorResponse:
    """Execute read-only A4 trade behavior checkup (FIFO lot matching, market/intent buckets & +7/+30 replay)."""
    snap = load_or_reuse_snapshot(
        owner,
        date_from=params.date_from,
        date_to=params.date_to,
        currency=params.currency,
        snapshot_id=params.snapshot_id,
    )
    ev = _evaluate_snapshot(snap)
    beh_data, beh_refs = behavior_mod.compute_behavior_checkup(snap)

    reason_codes = list(ev.reason_codes)
    warnings = list(ev.warnings)
    if beh_data.incomplete.unmatched_sell_count > 0:
        if 'unmatched_sell_lots' not in reason_codes:
            reason_codes.append('unmatched_sell_lots')
        warnings.append(
            f'区间内有 {beh_data.incomplete.unmatched_sell_count} 笔卖出缺少足额期初/历史买入批次'
            f'（未配对数量 {beh_data.incomplete.unmatched_sell_quantity}），未按零成本估算盈亏。'
        )
    if beh_data.incomplete.missing_cost_or_time_count > 0:
        if 'missing_trade_cost_or_time' not in reason_codes:
            reason_codes.append('missing_trade_cost_or_time')
        warnings.append(
            f'区间内有 {beh_data.incomplete.missing_cost_or_time_count} 笔交易缺成本或发生时间，已单列未计入配对。'
        )
    if (
        beh_data.incomplete.unconverted_fee_trade_count > 0
        or beh_data.incomplete.unconverted_fee_lot_count > 0
        or beh_data.fee_degraded_reason
    ):
        if 'unconverted_cross_currency_fee' not in reason_codes:
            reason_codes.append('unconverted_cross_currency_fee')
        if beh_data.fee_degraded_reason:
            warnings.append(beh_data.fee_degraded_reason)

    beh_status: AnalyticsStatus = ev.status
    if beh_data.total_executed_trades > 0:
        if (
            beh_data.incomplete.unmatched_sell_count > 0
            or beh_data.incomplete.missing_cost_or_time_count > 0
            or beh_data.incomplete.unconverted_fee_trade_count > 0
            or beh_data.incomplete.unconverted_fee_lot_count > 0
            or bool(beh_data.fee_degraded_reason)
            or ev.quality.stale
        ):
            beh_status = 'partial'
        elif beh_status == 'unavailable':
            beh_status = 'complete'
    elif beh_data.record_only.count > 0 and beh_status == 'unavailable':
        beh_status = 'partial'

    return BehaviorResponse(
        calculation_version=snap.calculation_version,
        manual_revision=snap.manual_revision,
        live_version=_live_version_for(snap),
        snapshot_id=snap.snapshot_id,
        scope=_scope_for(snap),
        source=snap.source,
        as_of=snap.as_of,
        currency=snap.currency,
        valuation_mode='daily_close',
        status=beh_status,
        coverage=ev.coverage,
        quality=ev.quality,
        reason_codes=reason_codes,
        warnings=warnings,
        data=beh_data,
        evidence_refs=[*ev.coverage_evidence, *beh_refs],
    )


def query_scopes(owner: str) -> AnalyticsScopesResponse:
    """Discover available single-currency monthly review scopes strictly read-only (works for liquidated & manual-only owners)."""
    today_bj = pnl_calendar.bj_today()
    current_month = today_bj.strftime('%Y-%m')

    def _collect(session) -> AnalyticsScopesResponse:
        read_source = daily_pnl_repo.resolve_daily_pnl_read_source(session, owner)
        months_by_cur: dict[str, set[str]] = defaultdict(set)
        days_count_by_cur: dict[str, int] = defaultdict(int)

        if read_source == 'v3':
            rows = session.execute(
                select(DailyPnlRow.currency, DailyPnlRow.trading_date).where(DailyPnlRow.owner_id == owner)
            ).all()
            for cur_raw, d_obj in rows:
                cur = str(cur_raw or '').strip().upper()
                if not cur or not isinstance(d_obj, date):
                    continue
                months_by_cur[cur].add(d_obj.strftime('%Y-%m'))
                days_count_by_cur[cur] += 1
        else:
            prefix = f'{daily_pnl_repo.CAL_PREFIX}:{owner}:'
            keys = session.scalars(
                select(db.Setting.key).where(db.Setting.key.startswith(prefix, autoescape=True))
            ).all()
            for key in keys:
                parts = str(key).split(':')
                if len(parts) < 4:
                    continue
                parsed_day = parts[-1]
                parsed_cur = parts[-2].upper()
                parsed_owner = ':'.join(parts[1:-2])
                if parsed_owner != owner or not parsed_cur:
                    continue
                try:
                    d_obj = date.fromisoformat(parsed_day)
                except ValueError:
                    continue
                months_by_cur[parsed_cur].add(d_obj.strftime('%Y-%m'))
                days_count_by_cur[parsed_cur] += 1

        acct_rows = session.execute(
            select(db.Account.id, db.Account.currency).where(db.Account.owner_id == owner)
        ).all()
        acct_cur_map = {str(aid): str(cur or '').strip().upper() for aid, cur in acct_rows if cur}

        manual_rows = session.execute(
            select(db.ManualSnapshot.account_id, db.ManualSnapshot.value)
            .where(db.ManualSnapshot.owner_id == owner, db.ManualSnapshot.archived.is_(False))
        ).all()
        manual_curs: set[str] = set()
        has_manual_positive = False
        for aid, val in manual_rows:
            cur = acct_cur_map.get(str(aid), '')
            if cur:
                manual_curs.add(cur)
            if val is not None and val > 0:
                has_manual_positive = True

        event_curs = {
            str(cur or '').strip().upper()
            for (cur,) in session.execute(
                select(db.Event.currency)
                .where(db.Event.owner_id == owner, db.Event.active == 1)
                .distinct()
            ).all()
            if cur
        }
        has_ledger_events = bool(event_curs)
        has_manual_snapshots = bool(manual_rows)

        # Current holdings check (ledger non-zero holdings or active manual snapshots with value > 0)
        current_holding_curs: set[str] = set()
        if has_manual_positive:
            current_holding_curs |= manual_curs
        if has_ledger_events:
            qty_by_cur_sym: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal(0))
            for kind, sym, cur, qty in session.execute(
                select(db.Event.kind, db.Event.symbol, db.Event.currency, db.Event.quantity)
                .where(db.Event.owner_id == owner, db.Event.active == 1)
            ).all():
                c_up = str(cur or '').strip().upper()
                s_up = str(sym or '').strip().upper()
                k_up = str(kind or '').strip().upper()
                if not c_up or not s_up or s_up == c_up:
                    continue
                d_qty = _parse_dec(qty) or Decimal(0)
                if k_up in {'BUY', 'OPENING', 'TRANSFER_IN'}:
                    qty_by_cur_sym[(c_up, s_up)] += d_qty
                elif k_up in {'SELL', 'TRANSFER_OUT'}:
                    qty_by_cur_sym[(c_up, s_up)] -= d_qty
            for (c_up, _s_up), net_q in qty_by_cur_sym.items():
                if net_q > Decimal('0.00000001'):
                    current_holding_curs.add(c_up)

        all_curs = sorted(set(months_by_cur.keys()) | current_holding_curs | event_curs | manual_curs)
        has_historical_calendar = any(days_count_by_cur.values())

        cur_items: list[AnalyticsScopeCurrency] = []
        all_months: set[str] = set()
        for cur in all_curs:
            ms = sorted(months_by_cur.get(cur, set()), reverse=True)
            all_months |= set(ms)
            cur_items.append(
                AnalyticsScopeCurrency(
                    currency=cur,
                    months=ms,
                    covered_days_total=int(days_count_by_cur.get(cur, 0)),
                    has_current_holdings=cur in current_holding_curs,
                    has_ledger_events=cur in event_curs,
                    has_manual_snapshots=cur in manual_curs,
                )
            )

        # Pick default currency: prefer currency with most calendar days (tie-break USD/CNY/alpha)
        def _cur_rank(item: AnalyticsScopeCurrency) -> tuple[int, int, int, str]:
            pref = 0 if item.currency == 'USD' else (1 if item.currency == 'CNY' else 2)
            return (-item.covered_days_total, 0 if item.has_current_holdings else 1, pref, item.currency)

        if cur_items:
            best_cur = sorted(cur_items, key=_cur_rank)[0]
            default_currency = best_cur.currency
            default_month = best_cur.months[0] if best_cur.months else current_month
        else:
            default_currency = 'USD'
            default_month = current_month

        all_months.add(current_month)
        return AnalyticsScopesResponse(
            portfolio='all',
            source=read_source,
            today_bj=today_bj.isoformat(),
            default_month=default_month,
            default_currency=default_currency,
            currencies=cur_items,
            months=sorted(all_months, reverse=True),
            has_current_holdings=bool(current_holding_curs) or has_manual_positive,
            has_historical_calendar=has_historical_calendar,
            has_ledger_events=has_ledger_events,
            has_manual_snapshots=has_manual_snapshots,
        )

    return run_readonly_analytics_session(owner, _collect)


def _trade_matches_metric(row: Mapping[str, Any], metric: str) -> bool:
    if metric in {'all', 'net_pnl'}:
        return True
    action = str(row.get('action') or '').strip().lower()
    sub_kind = str(row.get('sub_kind') or '').strip().lower()
    raw_kind = str(row.get('raw_kind') or '').strip().lower()
    fee_val = _parse_dec(row.get('fee')) or Decimal(0)
    if metric == 'dividends':
        return action == 'dividend'
    if metric == 'withholding_tax':
        return action == 'fee' and sub_kind == 'withholding_tax'
    if metric == 'standalone_fees':
        return action == 'fee'
    if metric == 'trade_fees':
        return fee_val > 0 and action in {'buy', 'sell'}
    if metric == 'net_flow':
        return action in {'deposit', 'withdrawal', 'transfer_in', 'transfer_out'} or raw_kind in {
            'buy_external',
            'sell_withdraw',
        }
    return True


def _build_daily_breakdown(
    snap: AnalyticsSnapshot,
    ev: _EvaluatedSnapshot,
    *,
    target_date_iso: str | None,
) -> list[DailyBreakdownItem]:
    gap_map = {g.date: g for g in ev.coverage_data.gaps}
    stale_set = set(ev.coverage_data.stale_dates)
    est_set = set(ev.coverage_data.estimated_dates)
    out: list[DailyBreakdownItem] = []

    for iso_day, doc in snap.days:
        if target_date_iso is not None and iso_day != target_date_iso:
            continue
        gap = gap_map.get(iso_day)
        if doc is None:
            out.append(
                DailyBreakdownItem(
                    date=iso_day,
                    status='missing',
                    reasons=list(gap.reasons) if gap else ['missing_day'],
                    missing_symbols=list(gap.missing_symbols) if gap else [],
                )
            )
            continue
        comps = doc.get('ledger_components') if isinstance(doc.get('ledger_components'), Mapping) else {}
        out.append(
            DailyBreakdownItem(
                date=iso_day,
                status=str(doc.get('status') or 'missing'),
                opening_total=_fmt_dec(_parse_dec(doc.get('opening_total'))),
                closing_total=_fmt_dec(_parse_dec(doc.get('closing_total'))),
                net_flow=_fmt_dec(_parse_dec(doc.get('net_flow'))),
                net_pnl=_fmt_dec(_parse_dec(doc.get('net_pnl'))),
                price_pnl=_fmt_dec(_parse_dec(doc.get('pnl'))),
                dividends=_fmt_dec(_parse_dec(comps.get('dividends'))),
                trade_fees=_fmt_dec(_parse_dec(comps.get('trade_fees'))),
                standalone_fees=_fmt_dec(_parse_dec(comps.get('standalone_fees'))),
                withholding_tax=_fmt_dec(_parse_dec(comps.get('withholding_tax'))),
                unattributed_pnl=_fmt_dec(_parse_dec(doc.get('unattributed_pnl'))),
                is_estimated=iso_day in est_set,
                is_stale=iso_day in stale_set,
                reasons=list(gap.reasons) if gap else [],
                missing_symbols=list(gap.missing_symbols) if gap else [],
            )
        )
    return out


def query_evidence(owner: str, params: AnalyticsEvidenceParams) -> EvidenceResponse:
    """Read-only drill-down bound to a frozen snapshot: daily breakdown + owner trade evidence (zero writes)."""
    snap = load_or_reuse_snapshot(
        owner,
        date_from=params.date_from,
        date_to=params.date_to,
        currency=params.currency,
        snapshot_id=params.snapshot_id,
    )
    ev = _evaluate_snapshot(snap)
    target_iso = params.target_date.isoformat() if params.target_date is not None else None
    daily_breakdown = _build_daily_breakdown(snap, ev, target_date_iso=target_iso)

    eff_from = target_iso or snap.date_from.isoformat()
    eff_to = target_iso or snap.date_to.isoformat()

    def _load_trades(session):
        assert_snapshot_live_version_consistent(session, snap)
        all_rows = trades_unified.collect_unified_trades(session, owner)
        filtered_all = trades_unified.filter_and_summarize_unified_trades(
            all_rows,
            currency=snap.currency,
            date_from=eff_from,
            date_to=eff_to,
            include_all=True,
        )
        matched_rows = [
            r for r in filtered_all['items']
            if _trade_matches_metric(r, params.metric)
        ]
        total = len(matched_rows)
        offset = (params.page - 1) * params.page_size
        page_rows = matched_rows[offset:offset + params.page_size]
        raw_sum = (filtered_all.get('summary_by_currency') or {}).get(snap.currency)
        return raw_sum, page_rows, total

    raw_sum, page_rows, total_trades = run_readonly_analytics_session(owner, _load_trades)

    trade_summary: EvidenceTradeSummary | None = None
    if isinstance(raw_sum, Mapping):
        trade_summary = EvidenceTradeSummary(
            currency=snap.currency,
            count=int(raw_sum.get('count') or 0),
            active_count=int(raw_sum.get('active_count') or 0),
            record_only_count=int(raw_sum.get('record_only_count') or 0),
            reverted_count=int(raw_sum.get('reverted_count') or 0),
            in_transit_count=int(raw_sum.get('in_transit_count') or 0),
            buy_amount=str(raw_sum.get('buy_amount') or '0'),
            sell_amount=str(raw_sum.get('sell_amount') or '0'),
            fee_sum=str(raw_sum.get('fee_sum') or '0'),
            dividend_sum=str(raw_sum.get('dividend_sum') or '0'),
            standalone_fee_sum=str(raw_sum.get('standalone_fee_sum') or '0'),
            withholding_tax_sum=str(raw_sum.get('withholding_tax_sum') or '0'),
        )

    trade_items = [
        EvidenceTradeItem(
            id=str(r.get('id') or ''),
            occurred_at=str(r.get('occurred_at') or ''),
            occurred_date_bj=str(r.get('occurred_date_bj') or ''),
            action=str(r.get('action') or ''),
            raw_kind=str(r.get('raw_kind') or ''),
            sub_kind=str(r.get('sub_kind') or ''),
            symbol=str(r.get('symbol') or ''),
            related_symbol=str(r.get('related_symbol') or ''),
            currency=str(r.get('currency') or snap.currency),
            quantity=str(r.get('quantity') or '0'),
            price=str(r.get('price') or '0'),
            amount=str(r.get('amount') or '0'),
            fee=str(r.get('fee') or '0'),
            fee_currency=str(r.get('fee_currency') or ''),
            status=str(r.get('status') or ''),
            source_kind=str(r.get('source_kind') or ''),
            source_label=str(r.get('source_label') or ''),
            platform=str(r.get('platform') or ''),
            batch_id=str(r['batch_id']) if r.get('batch_id') else None,
            source_id=str(r.get('external_ref') or ''),
            intent_tag=str(r.get('intent_tag') or ''),
            is_reverted=bool(r.get('is_reverted')),
            is_record_only=bool(r.get('is_record_only')),
            is_baseline=bool(r.get('is_baseline')),
            note=str(r.get('note') or ''),
        )
        for r in page_rows
    ]

    filtered_refs = [
        ref
        for ref in ev.attribution_evidence
        if (target_iso is None or ref.date in {None, target_iso})
        and (params.metric == 'all' or ref.metric == params.metric)
    ]

    return EvidenceResponse(
        calculation_version=snap.calculation_version,
        manual_revision=snap.manual_revision,
        live_version=_live_version_for(snap),
        snapshot_id=snap.snapshot_id,
        scope=_scope_for(snap),
        source=snap.source,
        as_of=snap.as_of,
        currency=snap.currency,
        valuation_mode='daily_close',
        status=ev.status,
        coverage=ev.coverage,
        quality=ev.quality,
        reason_codes=ev.reason_codes,
        warnings=ev.warnings,
        data=EvidenceData(
            metric=params.metric,
            target_date=target_iso,
            daily_breakdown=daily_breakdown,
            trade_summary=trade_summary,
            trades=trade_items,
            total_trades=total_trades,
            page=params.page,
            page_size=params.page_size,
            has_more=(params.page * params.page_size) < total_trades,
        ),
        evidence_refs=filtered_refs,
    )
