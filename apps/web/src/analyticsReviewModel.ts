import type { components } from './api/generated/schema'
import { addDays } from './periodReviewDates.ts'

type RiskMetricsSummary = components['schemas']['RiskMetricsSummary']
type CoverageResponse = components['schemas']['CoverageResponse']

export const PERFORMANCE_REASON_LABELS: Record<string, string> = {
  incomplete_or_unreconciled_range: '区间不完整或未对平，暂未计算',
  insufficient_sample_size: '有效交易日样本不足',
  broken_chain: '区间断链，已停止串联',
  non_positive_denominator: '存在零或负分母，已停止串联',
  no_capital_at_risk: '区间内无有效在险本金',
  total_capital_wiped_out: '期间净值归零，已停止串联',
  xirr_no_sign_change: '现金流无正负方向变化（无法求解 XIRR）',
  xirr_multiple_roots_risk: '多次变号存在多解风险（已停用单一 XIRR）',
  xirr_no_convergence: 'XIRR 未收敛',
  xirr_insufficient_cashflows: '有效现金流不足（无法求解 XIRR）',
  xirr_zero_duration: '现金流跨度为零（无法求解 XIRR）',
  xirr_residual_too_large: 'XIRR 求解残差超限',
}

export const SETTLEMENT_STATE_LABELS: Record<string, string> = {
  settled: '已结算',
  intraday: '盘中',
  pending_publish: '待发布',
  market_closed: '休市',
  anomaly: '异常',
  unknown: '待核对',
}

export const DAY_PHASE_LABELS: Record<string, string> = {
  historical: '历史',
  today: '今日',
  future: '未来',
}

export const EVIDENCE_CODE_LABELS: Record<string, string> = {
  after_today_bj: '晚于服务端北京日期',
  missing_daily_doc: '无日结记录',
  no_daily_doc_and_no_market_evidence: '无日结且缺少市场归属依据（待核对）',
  missing_asset_price: '日结存在缺价标的',
  recalc_mark_active: '存在未消解重算标记',
  ledger_version_mismatch: '账本版本不一致',
  calculation_version_mismatch: '计算口径版本不一致',
  missing_doc_ledger_version: '日结缺少账本版本标记',
  reconciliation_mismatch: '日内或跨日对账差额',
  cash_conflict: '现金反推冲突',
  settlement_not_allowed: '日结标记禁止结算',
  estimated_valuation: '含估算价格',
  fund_nav_pending_publish: '境内基金净值待发布',
  doc_provisional: '日结为盘中暂估状态',
}

export function formatEvidenceCode(code: string): string {
  if (EVIDENCE_CODE_LABELS[code]) return EVIDENCE_CODE_LABELS[code]
  if (code.startsWith('market_intraday:')) {
    return `${code.slice('market_intraday:'.length)} 盘中交易时段`
  }
  if (code.startsWith('market_pre_open:')) {
    return `${code.slice('market_pre_open:'.length)} 尚未开盘/收盘`
  }
  if (code.startsWith('market_closed_after_session:')) {
    return `${code.slice('market_closed_after_session:'.length)} 已收盘`
  }
  if (code.startsWith('market_closed:')) {
    return `${code.slice('market_closed:'.length)} 今日休市`
  }
  return code
}

export function formatPerformanceUnavailableReason(
  reasonCode: string | null | undefined,
  extraLabels?: Record<string, string>,
): string {
  if (!reasonCode) return '暂不可用'
  if (PERFORMANCE_REASON_LABELS[reasonCode]) return PERFORMANCE_REASON_LABELS[reasonCode]
  if (extraLabels && extraLabels[reasonCode]) return extraLabels[reasonCode]
  return '暂不可用'
}

export type RiskMetricsDisplay = {
  available: boolean
  headline: string
  detail: string
  showBlockingDatesAction: boolean
}

export function describeRiskMetricsDisplay(
  risk: RiskMetricsSummary,
  formatPct: (val: string | null | undefined, signed?: boolean) => string,
): RiskMetricsDisplay {
  if (risk.available) {
    return {
      available: true,
      headline: `年化波动 ${formatPct(risk.annualized_volatility, false)}`,
      detail: `Sharpe ${risk.sharpe_ratio ?? '—'} · Sortino ${risk.sortino_ratio ?? '—'}（样本 ${risk.sample_size} 日，rf=0%, 252日）`,
      showBlockingDatesAction: false,
    }
  }
  if (risk.reason_code === 'incomplete_or_unreconciled_range') {
    return {
      available: false,
      headline: '暂未计算',
      detail: '区间不完整或未对平，风险指标尚未计算',
      showBlockingDatesAction: true,
    }
  }
  if (risk.reason_code === 'insufficient_sample_size') {
    return {
      available: false,
      headline: `有效样本 ${risk.sample_size}/${risk.min_required_samples} 天`,
      detail: `有效样本 ${risk.sample_size}/${risk.min_required_samples} 天，建议扩大区间后查看波动率/Sharpe/Sortino`,
      showBlockingDatesAction: false,
    }
  }
  return {
    available: false,
    headline: '暂不可用',
    detail: formatPerformanceUnavailableReason(risk.reason_code),
    showBlockingDatesAction: false,
  }
}

export function defaultBackfillRange(params: {
  rangeFrom: string
  rangeTo: string
  todayBj: string
  todayPendingDates?: readonly string[]
}): { from: string; to: string; hasValidRange: boolean } {
  const { rangeFrom, rangeTo, todayBj } = params
  const yesterdayBj = addDays(todayBj, -1)
  const capTo = rangeTo >= todayBj ? yesterdayBj : rangeTo
  if (capTo < rangeFrom) {
    return { from: rangeFrom, to: rangeFrom, hasValidRange: false }
  }
  return { from: rangeFrom, to: capTo, hasValidRange: true }
}

export type BackfillSnapshotBaseline = {
  scopeKey: string
  snapshotId: string
  expectedDays: number
  coveredDays: number
  missingDates: string[]
  estimatedDates: string[]
  staleDates: string[]
  reconciled: boolean
}

export type BackfillPostVerifyDiff = {
  beforeSnapshotId: string
  afterSnapshotId: string
  recoveredDates: string[]
  remainingMissingDates: string[]
  estimatedDates: string[]
  staleDates: string[]
  reconciledBefore: boolean
  reconciledAfter: boolean
}

export function computeBackfillPostVerifyDiff(
  before: BackfillSnapshotBaseline,
  afterCoverage: CoverageResponse,
): BackfillPostVerifyDiff {
  const afterMissingSet = new Set(afterCoverage.data.missing_dates ?? [])
  const recoveredDates = before.missingDates.filter((d) => !afterMissingSet.has(d))
  return {
    beforeSnapshotId: before.snapshotId,
    afterSnapshotId: afterCoverage.snapshot_id,
    recoveredDates,
    remainingMissingDates: [...(afterCoverage.data.missing_dates ?? [])],
    estimatedDates: [...(afterCoverage.data.estimated_dates ?? [])],
    staleDates: [...(afterCoverage.data.stale_dates ?? [])],
    reconciledBefore: before.reconciled,
    reconciledAfter: afterCoverage.quality.reconciled,
  }
}
