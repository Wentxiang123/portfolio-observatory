import type { components } from '../../api/generated/schema'

export type DataHealthResponse = components['schemas']['DataHealthResponse']
export type DataHealthAccountRow = components['schemas']['DataHealthAccountRow']
export type DataHealthAction = components['schemas']['DataHealthAction']
export type BackfillSymbolDiagnostic = components['schemas']['BackfillSymbolDiagnostic']
export type BackfillActionItem = components['schemas']['BackfillActionItem']

export interface JobSymbolReport {
  symbol: string
  market: string
  provider_symbol: string | null
  mapping_status: string
  status: string
  bars_fetched: number
  error: string
}

export function formatStatementPeriodStatus(
  status: DataHealthAccountRow['statement_period_status'],
  verifiedUntil: string | null | undefined,
): string {
  if (status === 'verified' && verifiedUntil) {
    return `已核对至 ${verifiedUntil}`
  }
  if (status === 'partial' && verifiedUntil) {
    return `部分核对至 ${verifiedUntil}`
  }
  if (status === 'manual_only') {
    return '仅持仓快照观察'
  }
  return '账单截止日未知（未以最后成交日冒充）'
}

export function formatPriceCoverageStatus(
  status: DataHealthAccountRow['price_coverage_status'],
  coveredDays: number,
  expectedDays: number,
): string {
  switch (status) {
    case 'complete':
      return `完整（${coveredDays}/${expectedDays} 交易日）`
    case 'partial':
      return `部分缺价（${coveredDays}/${expectedDays} 交易日）`
    case 'missing':
      return `缺价（${coveredDays}/${expectedDays} 交易日）`
    case 'pending_today':
      return expectedDays > 0
        ? `历史已覆盖（${coveredDays}/${expectedDays}），今日待结算`
        : '今日待结算'
    case 'empty':
      return '空户（无持仓）'
    case 'liquidated':
      return '区间前已清仓'
    case 'unknown':
    default:
      return '行情覆盖待核'
  }
}

export function formatMappingStatusLabel(status: string): string {
  switch (status) {
    case 'confirmed':
      return '已确认映射'
    case 'default':
      return '默认代码'
    case 'ambiguous':
      return '多映射冲突待核'
    case 'missing':
      return '未映射待核'
    default:
      return status || '未知'
  }
}

export function formatJobSymbolStatusLabel(status: string): string {
  switch (status) {
    case 'ok':
      return '已拉取/就绪'
    case 'missing_price':
      return '缺少收盘价'
    case 'missing_mapping':
      return '映射待核'
    case 'upstream_failed':
      return '上游拉取失败'
    default:
      return status || '未知'
  }
}

export function formatBackfillConflictMessage(rawMessage: string | null | undefined): string {
  const base = (rawMessage || '').trim()
  if (!base) {
    return '试算确认凭据已失效（账本、标的映射或历史证据已变更），请先重新试算后再确认启动。'
  }
  if (base.includes('重新试算')) {
    return base
  }
  return `${base} 请先重新试算后再确认启动。`
}

export function clampTrialRangeToReviewPeriod(
  reqFrom: string | null | undefined,
  reqTo: string | null | undefined,
  periodFrom: string,
  periodTo: string,
  maxEndDate: string,
): { from: string; to: string } {
  const effectiveUpper = periodTo <= maxEndDate ? periodTo : maxEndDate
  const effectiveLower = periodFrom <= effectiveUpper ? periodFrom : effectiveUpper
  let from = reqFrom && /^\d{4}-\d{2}-\d{2}$/.test(reqFrom) ? reqFrom : effectiveLower
  let to = reqTo && /^\d{4}-\d{2}-\d{2}$/.test(reqTo) ? reqTo : effectiveUpper
  if (from < effectiveLower) from = effectiveLower
  if (from > effectiveUpper) from = effectiveUpper
  if (to > effectiveUpper) to = effectiveUpper
  if (to < from) to = from
  return { from, to }
}

export function extractJobSymbolReports(
  resultSummary: Record<string, unknown> | null | undefined,
): JobSymbolReport[] {
  if (!resultSummary || !Array.isArray(resultSummary.symbol_reports)) {
    return []
  }
  const out: JobSymbolReport[] = []
  for (const raw of resultSummary.symbol_reports) {
    if (!raw || typeof raw !== 'object') continue
    const r = raw as Record<string, unknown>
    const symbol = typeof r.symbol === 'string' ? r.symbol : ''
    if (!symbol) continue
    out.push({
      symbol,
      market: typeof r.market === 'string' ? r.market : '',
      provider_symbol: typeof r.provider_symbol === 'string' ? r.provider_symbol : null,
      mapping_status: typeof r.mapping_status === 'string' ? r.mapping_status : '',
      status: typeof r.status === 'string' ? r.status : '',
      bars_fetched: Number(r.bars_fetched || 0),
      error: typeof r.error === 'string' ? r.error : '',
    })
  }
  return out
}
