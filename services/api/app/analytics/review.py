"""A3 deterministic local weekly/monthly/quarterly/yearly review summary template engine.

Never generates daily review summaries (enforces multi-day period >= 2 days).
Every conclusion binds strictly to a `metric` name and explicit `evidence_ids`.
Zero LLM calls, 100% offline reproducible.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from .. import news_exposure, trades_unified
from .schemas import (
    AttributionData,
    CoverageSummary,
    EvidenceRef,
    PerformanceData,
    QualitySummary,
    ReviewConclusionItem,
    ReviewContemporaneousEvent,
    ReviewData,
    ReviewGranularity,
    ReviewOperationCounts,
)
from .snapshot import (
    AnalyticsSnapshot,
    assert_snapshot_live_version_consistent,
    run_readonly_analytics_session,
)


def _pct_text(ratio_str: str | None) -> str:
    if ratio_str is None:
        return '—'
    try:
        val = Decimal(ratio_str) * Decimal(100)
    except Exception:
        return '—'
    sign = '+' if val > 0 else ''
    return f'{sign}{val.quantize(Decimal("0.01"))}%'


def _money_text(val_str: str | None, currency: str, *, signed: bool = False) -> str:
    if val_str is None:
        return '—'
    try:
        val = Decimal(val_str).quantize(Decimal('0.01'))
    except Exception:
        return '—'
    prefix = '+' if (signed and val > 0) else ''
    return f'{prefix}{val} {currency}'


def _period_label(granularity: ReviewGranularity, date_from: str, date_to: str) -> str:
    labels = {
        'week': '周度复盘',
        'month': '月度复盘',
        'quarter': '季度复盘',
        'year': '年度复盘',
        'custom': '区间复盘',
    }
    return f'{labels.get(granularity, "区间复盘")}（{date_from} ~ {date_to}）'


def _collect_operation_counts_readonly(
    snap: AnalyticsSnapshot,
    currency: str,
    date_from: str,
    date_to: str,
) -> ReviewOperationCounts:
    owner = snap.owner_id

    def _read(session):
        assert_snapshot_live_version_consistent(session, snap)
        all_rows = trades_unified.collect_unified_trades(session, owner)
        res = trades_unified.filter_and_summarize_unified_trades(
            all_rows,
            currency=currency,
            date_from=date_from,
            date_to=date_to,
            include_all=True,
        )
        buy_c = 0
        sell_c = 0
        div_c = 0
        fee_c = 0
        flow_c = 0
        for r in res['items']:
            if r.get('is_reverted') or r.get('is_record_only') or r.get('is_baseline') or not r.get('is_executed', True):
                continue
            act = str(r.get('action') or '').lower()
            raw_k = str(r.get('raw_kind') or '').lower()
            if act == 'buy':
                buy_c += 1
            elif act == 'sell':
                sell_c += 1
            elif act == 'dividend':
                div_c += 1
            elif act == 'fee':
                fee_c += 1
            if act in {'deposit', 'withdrawal', 'transfer_in', 'transfer_out'} or raw_k in {'buy_external', 'sell_withdraw'}:
                flow_c += 1
        return ReviewOperationCounts(
            buy_count=buy_c,
            sell_count=sell_c,
            dividend_count=div_c,
            fee_count=fee_c,
            external_flow_count=flow_c,
            total_executed=buy_c + sell_c + div_c + fee_c + flow_c,
        )

    return run_readonly_analytics_session(owner, _read)


def build_period_review(
    snap: AnalyticsSnapshot,
    *,
    granularity: ReviewGranularity,
    attribution: AttributionData,
    performance: PerformanceData,
    coverage: CoverageSummary,
    quality: QualitySummary,
    evidence_refs: list[EvidenceRef],
    warnings: list[str],
) -> ReviewData:
    """Assemble deterministic weekly/monthly/quarterly/yearly review summary with evidence bindings."""
    cur = snap.currency
    d_from = snap.date_from.isoformat()
    d_to = snap.date_to.isoformat()
    ops = _collect_operation_counts_readonly(snap, cur, d_from, d_to)

    recon_id = f'recon:{d_from}:{d_to}:{cur}'
    cov_id = f'cov:{d_from}:{d_to}:{cur}'
    twr_id = f'perf:twr:{d_from}:{d_to}:{cur}'
    mwr_id = f'perf:mwr:{d_from}:{d_to}:{cur}'
    existing_ref_ids = {ref.id for ref in evidence_refs}
    default_ev_id = recon_id if recon_id in existing_ref_ids else cov_id

    conclusions: list[ReviewConclusionItem] = []

    # 1. Net investment & Net PnL
    if attribution.net_pnl is not None:
        conclusions.append(
            ReviewConclusionItem(
                id='rev:net_pnl',
                metric='net_pnl',
                title='区间净投入与净损益',
                summary=(
                    f'期初 {_money_text(attribution.opening, cur)}，外部净流 {_money_text(attribution.net_flow, cur, signed=True)}，'
                    f'区间净损益 {_money_text(attribution.net_pnl, cur, signed=True)}，期末 {_money_text(attribution.closing, cur)}。'
                ),
                value=attribution.net_pnl,
                evidence_ids=[recon_id],
            )
        )
    else:
        conclusions.append(
            ReviewConclusionItem(
                id='rev:net_pnl_unavailable',
                metric='net_pnl',
                title='区间净损益暂不可汇总',
                summary=(
                    f'区间已覆盖 {coverage.covered_days}/{coverage.expected_days} 天'
                    + ('，存在版本滞后或数据缺口，不以部分日期替代整段净损益。' if warnings else '。')
                ),
                value=None,
                evidence_ids=[cov_id],
            )
        )

    # 2. TWR & MWR observation
    if performance.twr is not None:
        mwr_part = (
            f'；同区间 MWR（XIRR 折算）{_pct_text(performance.mwr_period_return)}'
            + (f'（差异 {_pct_text(performance.twr_mwr_diff)}，仅作资金时点观察）' if performance.twr_mwr_diff is not None else '')
            if performance.mwr_period_return is not None
            else (f'；MWR/XIRR 暂不可用（原因：{performance.mwr_reason_code}）' if performance.mwr_reason_code else '')
        )
        ev_ids = [twr_id] + ([mwr_id] if performance.mwr_period_return is not None else [])
        conclusions.append(
            ReviewConclusionItem(
                id='rev:returns',
                metric='twr',
                title='区间收益率（TWR / MWR）',
                summary=f'时间加权收益率 TWR {_pct_text(performance.twr)}（{performance.twr_method}）{mwr_part}。',
                value=performance.twr,
                evidence_ids=ev_ids,
            )
        )

    # 3. Top contributors (ONLY when deterministic ranking is reliable!)
    if attribution.ranking_reliable and attribution.by_asset:
        ranked_assets = [it for it in attribution.by_asset if it.kind in {'asset', 'cash'}]
        if ranked_assets:
            top = ranked_assets[0]
            conclusions.append(
                ReviewConclusionItem(
                    id='rev:top_contributor',
                    metric='contribution',
                    title='主要贡献项',
                    summary=f'区间最大变动项为 {top.label}，贡献 {_money_text(top.pnl, cur, signed=True)}。',
                    value=top.pnl,
                    evidence_ids=[top.evidence_id or recon_id],
                )
            )
    elif attribution.ranking_blocked_reason:
        conclusions.append(
            ReviewConclusionItem(
                id='rev:ranking_withheld',
                metric='contribution',
                title='贡献排名说明',
                summary=attribution.ranking_blocked_reason,
                value=None,
                evidence_ids=[cov_id],
            )
        )

    # 4. Drawdown
    if performance.drawdown.available and performance.drawdown.max_drawdown is not None:
        dd = performance.drawdown
        dd_ev = (
            [f'perf:drawdown:{dd.peak_date}:{dd.trough_date}']
            if dd.max_drawdown != '0' and dd.peak_date and dd.trough_date
            else [twr_id]
        )
        conclusions.append(
            ReviewConclusionItem(
                id='rev:drawdown',
                metric='max_drawdown',
                title='最大回撤与恢复状态',
                summary=(
                    f'净值最大回撤 {_pct_text(dd.max_drawdown)}'
                    + (f'（峰 {dd.peak_date} 至谷 {dd.trough_date}，{dd.recovery_label}）' if dd.max_drawdown != '0' else '（区间内无回撤）')
                    + '。'
                ),
                value=dd.max_drawdown,
                evidence_ids=dd_ev,
            )
        )

    # 5. Best & worst valid days
    if performance.best_day and performance.worst_day:
        b = performance.best_day
        w = performance.worst_day
        bw_ev_ids: list[str] = []
        for item in (b, w):
            ev_id = f'day:{item["date"]}:net_pnl'
            if ev_id not in existing_ref_ids:
                evidence_refs.append(
                    EvidenceRef(
                        id=ev_id,
                        metric='net_pnl',
                        kind='daily_reconciliation',
                        date=str(item['date']),
                        amount=str(item['net_pnl']) if item.get('net_pnl') is not None else '0',
                    )
                )
                existing_ref_ids.add(ev_id)
            if ev_id not in bw_ev_ids:
                bw_ev_ids.append(ev_id)
        conclusions.append(
            ReviewConclusionItem(
                id='rev:best_worst_days',
                metric='best_worst_day',
                title='最佳 / 最差有效日',
                summary=(
                    f'最佳有效日 {b["date"]}（{_pct_text(b["return"])}，{_money_text(b["net_pnl"], cur, signed=True)}）；'
                    f'最差有效日 {w["date"]}（{_pct_text(w["return"])}，{_money_text(w["net_pnl"], cur, signed=True)}）。'
                ),
                value=b['net_pnl'],
                evidence_ids=bw_ev_ids,
            )
        )

    # 6. Operations & Fees
    fee_ev_ids = [
        ref.id for ref in evidence_refs if ref.metric in {'trade_fees', 'standalone_fees', 'withholding_tax', 'dividends'}
    ][:6] or [default_ev_id]
    conclusions.append(
        ReviewConclusionItem(
            id='rev:operations_fees',
            metric='fees',
            title='操作频次与费用',
            summary=(
                f'已执行操作 {ops.total_executed} 笔（买入 {ops.buy_count}、卖出 {ops.sell_count}、分红 {ops.dividend_count}、独立费用 {ops.fee_count}）；'
                f'交易费用 {_money_text(attribution.trade_fees, cur)}，独立费用 {_money_text(attribution.standalone_fees, cur)}'
                f'（其中预扣税 {_money_text(attribution.withholding_tax, cur)}）。'
            ),
            value=attribution.trade_fees,
            evidence_ids=fee_ev_ids,
        )
    )

    # 7. Coverage & Quality Gaps
    if coverage.missing_days > 0 or quality.stale or quality.estimated or warnings:
        conclusions.append(
            ReviewConclusionItem(
                id='rev:gaps',
                metric='coverage',
                title='数据缺口与质量提示',
                summary=(
                    f'覆盖 {coverage.covered_days}/{coverage.expected_days} 天（缺失 {coverage.missing_days}、估算 {coverage.estimated_days}、滞后 {coverage.stale_days}）。'
                    + (' ' + ' '.join(warnings[:2]) if warnings else '')
                ),
                value=str(coverage.missing_days),
                evidence_ids=[cov_id],
            )
        )

    def _collect_markers(session):
        assert_snapshot_live_version_consistent(session, snap)
        res = news_exposure.collect_contemporaneous_event_markers_paged(
            session,
            snap.owner_id,
            currency=cur,
            date_from=snap.date_from,
            date_to=snap.date_to,
            max_events=25,
        )
        return (
            [ReviewContemporaneousEvent(**m.model_dump()) for m in res.items],
            res.total_matched,
            res.has_more,
        )

    contemp_events, contemp_total, contemp_has_more = run_readonly_analytics_session(snap.owner_id, _collect_markers)

    return ReviewData(
        granularity=granularity,
        period_label=_period_label(granularity, d_from, d_to),
        attribution=attribution,
        performance=performance,
        operations=ops,
        conclusions=conclusions,
        contemporaneous_events=contemp_events,
        contemporaneous_events_total=contemp_total,
        contemporaneous_events_has_more=contemp_has_more,
        contemporaneous_events_disclaimer=news_exposure.CONTEMPORANEOUS_DISCLAIMER,
    )
