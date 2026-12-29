import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, ApiError } from './api'
import type { components } from './api/generated/schema'
import {
  computeBackfillPostVerifyDiff,
  DAY_PHASE_LABELS,
  defaultBackfillRange,
  describeRiskMetricsDisplay,
  formatEvidenceCode,
  formatPerformanceUnavailableReason,
  SETTLEMENT_STATE_LABELS,
  type BackfillSnapshotBaseline,
} from './analyticsReviewModel'
import { formatFlexibleNumber } from './holdings'
import {
  computeAvailableContiguousSegments,
  defaultWeekForMonth,
  ISO_DATE_RE,
  MONTH_RE,
  primaryMonthForWeek,
  resolvePeriodBounds,
  shiftMonth,
  shiftWeek,
  weekStartMonday,
  type ReviewGranularity,
} from './periodReviewDates'
import { qk } from './queries'
import { DataHealthPanel } from './features/review/DataHealthPanel'
import { HoldingEstimatePanel, type HoldingEstimateResponse } from './features/review/HoldingEstimatePanel'
import {
  clampTrialRangeToReviewPeriod,
  extractJobSymbolReports,
  formatBackfillConflictMessage,
  formatJobSymbolStatusLabel,
  formatMappingStatusLabel,
  type DataHealthResponse,
} from './features/review/dataHealthModel'
import { ImportReceiptCard } from './features/review/ImportReceiptCard'
import { MonthlyHighlightsCard } from './features/review/MonthlyHighlightsCard'

type AnalyticsScopesResponse = components['schemas']['AnalyticsScopesResponse']
type AttributionResponse = components['schemas']['AttributionResponse']
type CoverageResponse = components['schemas']['CoverageResponse']
type ReviewResponse = components['schemas']['ReviewResponse']
type BehaviorResponse = components['schemas']['BehaviorResponse']
type BehaviorGroupMetrics = components['schemas']['BehaviorGroupMetrics']
type EvidenceResponse = components['schemas']['EvidenceResponse']
type BackfillPreviewResponse = components['schemas']['BackfillPreviewResponse']
type ResearchJobResponse = components['schemas']['ResearchJobResponse']
type AnalyticsStatus = ReviewResponse['status']
type BenchmarkOption = '' | 'SP500' | 'QQQ' | 'CSI300'
type EvidenceMetric =
  | 'all'
  | 'net_pnl'
  | 'net_flow'
  | 'dividends'
  | 'trade_fees'
  | 'standalone_fees'
  | 'withholding_tax'

const STATUS_LABELS: Record<AnalyticsStatus, string> = {
  complete: '完整对平',
  partial: '部分可用',
  unavailable: '暂不可用',
  error: '查询异常',
}

const GRANULARITY_LABELS: Record<ReviewGranularity, string> = {
  week: '按周',
  month: '按月',
  quarter: '按季',
  year: '按年',
  custom: '自定义',
}

const GRANULARITY_TITLES: Record<ReviewGranularity, string> = {
  week: '单币种周度区间复盘',
  month: '单币种月度区间复盘',
  quarter: '单币种季度区间复盘',
  year: '单币种年度区间复盘',
  custom: '单币种自定义区间复盘',
}

const JOB_STATUS_LABELS: Record<ResearchJobResponse['status'], string> = {
  queued: '排队中',
  running: '执行中',
  succeeded: '已完成',
  partial: '部分完成',
  failed: '执行失败',
  cancelled: '已取消',
}

const REASON_LABELS: Record<string, string> = {
  missing_day: '缺失日历记录',
  missing_days: '区间存在缺失日期',
  missing_valuation: '缺少标的估值价格',
  missing_opening: '缺少期初总值',
  missing_closing: '缺少期末总值',
  missing_daily_totals: '日结期初/期末或净损益字段缺失',
  missing_ledger_version: '账本版本记录缺失',
  missing_doc_ledger_version: '日记录缺少账本版本标记',
  missing_calculation_version: '日记录缺少计算版本标记',
  missing_ledger_components: '缺少账本分项明细',
  stale_revision: '账本版本已变更（如撤销或新导入），旧摘要已失效',
  stale_calculation_version: '日记录属于旧计算口径，需重算',
  unsupported_calculation_version: '日记录计算版本不受支持',
  estimated_valuation: '含估算或暂估价格',
  cash_conflict: '存在现金反推冲突',
  settlement_not_allowed: '存在未允许结算日期',
  daily_reconciliation_mismatch: '单日对账存在差额',
  opening_closing_mismatch: '跨日期初与前日期末不衔接',
  range_reconciliation_mismatch: '区间汇总对账差额超出容差',
  missing_fx: '区间内存在超窗缺失的历史汇率，已停用显示币种汇总',
  multi_flow_fx_unverifiable: '存在同日多笔外部资金流缺少逐笔汇率，无法核实汇兑拆解，已停用显示币种换算（不影响原币）',
  external_flows_reconcile_mismatch: '外部资金流明细与原币净流无法对平，已停用显示币种换算（不影响原币）',
  base_attribution_incomplete: '原币区间归因不完整，暂不生成显示币种折算',
  xirr_no_sign_change: '现金流无正负方向变化（无法求解 XIRR）',
  xirr_multiple_roots_risk: '多次变号存在多解风险（已停用单一 XIRR）',
  xirr_no_convergence: 'XIRR 未收敛',
  insufficient_sample_size: '有效交易日样本不足 20 天',
  benchmark_data_not_cached: '本地尚未缓存该基准历史收盘价',
  benchmark_no_reliable_common_window: '存在缺口或缺少可靠共同交易窗口，已降级停用基准对比',
  currency_mismatch_no_excess: '基准与组合原币种不同，不直接计算超额收益',
  no_capital_at_risk: '区间内无有效在险本金',
  non_positive_denominator: '存在零或负分母，已停止串联',
  broken_chain: '区间断链，已停止串联',
  unmatched_sell_lots: '存在缺少历史买入批次的未配对卖出',
  missing_trade_cost_or_time: '存在缺成本或时间的交易记录',
  unconverted_cross_currency_fee: '存在无法可靠折算的跨币种手续费，相关费用合计与 FIFO 盈利/胜率/费率已降级',
}

const FLOW_METHOD_LABELS: Record<string, string> = {
  same_currency: '同币种（无汇兑）',
  no_external_flows: '无外部资金流',
  per_flow_evidenced: '逐笔有据汇率',
  mixed_evidenced_and_estimated: '逐笔有据 + 日终估算',
  daily_close_estimated: '日终汇率估算',
  disabled: '已停用换算',
}

const METRIC_LABELS: Record<EvidenceMetric, string> = {
  all: '全部证据',
  net_pnl: '净损益',
  net_flow: '外部净流',
  trade_fees: '交易费用（佣金）',
  dividends: '分红收入',
  standalone_fees: '独立费用',
  withholding_tax: '预扣税',
}

const ACTION_LABELS: Record<string, string> = {
  buy: '买入',
  sell: '卖出',
  dividend: '分红',
  fee: '独立费用',
  deposit: '入金',
  withdrawal: '出金',
  transfer_in: '转入',
  transfer_out: '转出',
  opening: '期初',
  baseline: '基线修正',
}

const STATUS_TRADE_LABELS: Record<string, string> = {
  active: '已入账',
  reverted: '已撤销',
  record_only: '仅记录',
  in_transit: '在途',
  baseline: '基线',
  pending: '待确认',
}

const CURRENCY_RE = /^[A-Z]{2,10}$/

function signedMoney(val: string | null | undefined, digits = 2): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const formatted = formatFlexibleNumber(val, digits)
  return n > 0 ? `+${formatted}` : formatted
}

function plainMoney(val: string | null | undefined, digits = 2): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  return formatFlexibleNumber(val, digits)
}

function formatRatioPct(val: string | null | undefined, signed = true): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const pct = n * 100
  const prefix = signed && pct > 0 ? '+' : ''
  return `${prefix}${pct.toFixed(2)}%`
}

function pnlTone(val: string | null | undefined): string {
  if (val == null || val === '') return ''
  const n = Number(val)
  if (!Number.isFinite(n) || n === 0) return ''
  return n > 0 ? 'up' : 'down'
}

function formatHoldingDays(val: string | null | undefined): string {
  if (val == null || val === '') return '—'
  return `${val} 天`
}

function formatFeesByCurrency(feesByCurrency: Record<string, string> | null | undefined): string {
  if (!feesByCurrency) return ''
  const entries = Object.entries(feesByCurrency).filter(([, v]) => v != null && v !== '')
  if (!entries.length) return ''
  return entries.map(([cur, val]) => `${cur} ${plainMoney(val, 4)}`).join(' · ')
}

function renderBehaviorGroupTable(
  groups: BehaviorGroupMetrics[],
  currency: string,
  title: string,
) {
  if (!groups.length) return null
  return (
    <div style={{ marginTop: 10 }}>
      <h4 className="period-subhead">{title}</h4>
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>分组</th>
              <th>买 / 卖次数</th>
              <th>费用 ({currency} / 原币)</th>
              <th>FIFO 已平仓盈亏</th>
              <th>费 / 盈比</th>
              <th>盈利 / 亏损持有天数</th>
            </tr>
          </thead>
          <tbody>
            {groups.map((g) => {
              const rawFeesText = formatFeesByCurrency(g.fees_by_currency)
              const hasForeignFee = Object.keys(g.fees_by_currency ?? {}).some((c) => c !== currency)
              const feeDegraded = Boolean(g.fee_degraded_reason)
              return (
                <tr key={g.group_key}>
                  <td><b>{g.label}</b></td>
                  <td className="mono">{g.buy_count} / {g.sell_count}（共 {g.trade_count}）</td>
                  <td className="mono">
                    {plainMoney(g.total_fees, 2)}
                    {(hasForeignFee || g.total_fees == null) && rawFeesText && (
                      <div>
                        <small className="muted">原币：{rawFeesText}</small>
                      </div>
                    )}
                  </td>
                  <td className={`mono ${pnlTone(g.realized_pnl)}`}>{signedMoney(g.realized_pnl, 2)}</td>
                  <td className="mono">
                    {g.fee_to_profit_ratio != null
                      ? formatRatioPct(g.fee_to_profit_ratio, false)
                      : (
                        <span className="muted">
                          {g.fee_ratio_hidden_reason === 'unconverted_cross_currency_fee' ? '已降级' : '已隐藏'}
                        </span>
                      )}
                  </td>
                  <td className="mono">
                    {formatHoldingDays(g.avg_holding_days_win)} / {formatHoldingDays(g.avg_holding_days_loss)}
                    {g.closed_lot_count > 0 && (
                      feeDegraded && g.realized_pnl == null
                        ? <small className="muted">（受跨币种费用影响已降级）</small>
                        : <small className="muted">（{g.win_lot_count}盈/{g.loss_lot_count}亏）</small>
                    )}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

export type AnalyticsPeriodReviewProps = {
  ownerKey: string
  initialMonth?: string | null
  initialCurrency?: string | null
  focusGroupId?: string | null
  focusBatchId?: string | null
  onSyncReviewRoute?: (params: {
    month?: string | null
    currency?: string | null
    focusGroupId?: string | null
    focusBatchId?: string | null
  }) => void
  onOpenCalendar: () => void
  onOpenPositions?: (symbol?: string) => void
  onOpenNews?: () => void
  onOpenImports: () => void
  onOpenManualQuote: () => void
  onOpenMarketSettings?: () => void
  onOpenInsights: (currency?: string) => void
  onOpenTradeFilter: (params: { batch_id?: string; source_id?: string }) => void
}

export function AnalyticsPeriodReview({
  ownerKey,
  initialMonth,
  initialCurrency,
  focusGroupId = null,
  focusBatchId = null,
  onSyncReviewRoute,
  onOpenCalendar,
  onOpenPositions,
  onOpenNews,
  onOpenImports,
  onOpenManualQuote,
  onOpenMarketSettings,
  onOpenInsights,
  onOpenTradeFilter,
}: AnalyticsPeriodReviewProps) {
  const [fallbackDate] = useState(() => {
    const now = new Date()
    const y = now.getFullYear()
    const m = String(now.getMonth() + 1).padStart(2, '0')
    const d = String(now.getDate()).padStart(2, '0')
    return { month: `${y}-${m}`, iso: `${y}-${m}-${d}` }
  })
  const [granularity, setGranularity] = useState<ReviewGranularity>('month')
  const [manualMonth, setManualMonth] = useState<string>(() =>
    initialMonth && MONTH_RE.test(initialMonth) ? initialMonth : '',
  )
  const [manualWeekAnchor, setManualWeekAnchor] = useState<string>('')
  const [customFrom, setCustomFrom] = useState('')
  const [customTo, setCustomTo] = useState('')
  const [manualCurrency, setManualCurrency] = useState<string>(() =>
    initialCurrency && CURRENCY_RE.test(initialCurrency.toUpperCase())
      ? initialCurrency.toUpperCase()
      : '',
  )
  const [displayCurrencyOpt, setDisplayCurrencyOpt] = useState<string>('')
  const [benchmarkOpt, setBenchmarkOpt] = useState<BenchmarkOption>('')
  const [scopeEpoch, setScopeEpoch] = useState(0)
  const [refreshNonce, setRefreshNonce] = useState(0)
  const prevRouteSyncRef = useRef({
    initialMonth: initialMonth ?? null,
    initialCurrency: initialCurrency ?? null,
    focusGroupId: focusGroupId ?? null,
    focusBatchId: focusBatchId ?? null,
  })
  useEffect(() => {
    const prev = prevRouteSyncRef.current
    const nextMonth = initialMonth ?? null
    const nextCurrency = initialCurrency ?? null
    const nextFg = focusGroupId ?? null
    const nextFb = focusBatchId ?? null
    const focusEntered = Boolean(
      (nextFg && nextFg !== prev.focusGroupId) || (nextFb && nextFb !== prev.focusBatchId),
    )
    const monthChanged = nextMonth !== prev.initialMonth && Boolean(nextMonth && MONTH_RE.test(nextMonth))
    const currencyChanged =
      nextCurrency !== prev.initialCurrency &&
      Boolean(nextCurrency && CURRENCY_RE.test(nextCurrency.toUpperCase()))

    prevRouteSyncRef.current = {
      initialMonth: nextMonth,
      initialCurrency: nextCurrency,
      focusGroupId: nextFg,
      focusBatchId: nextFb,
    }

    if (focusEntered || monthChanged || currencyChanged) {
      if (monthChanged && nextMonth) {
        setManualMonth(nextMonth)
        setManualWeekAnchor('')
      }
      if (currencyChanged && nextCurrency) {
        setManualCurrency(nextCurrency.toUpperCase())
      }
      if (focusEntered) {
        setGranularity('month')
      }
      setScopeEpoch((n) => n + 1)
    }
  }, [initialMonth, initialCurrency, focusGroupId, focusBatchId])
  const trialSeqRef = useRef(0)
  const gapPanelRef = useRef<HTMLElement | null>(null)
  const [backfillState, setBackfillState] = useState<{
    contextKey: string
    trialId: number
    diagnosis: BackfillPreviewResponse | null
    diagnosisLoading: boolean
    preview: BackfillPreviewResponse | null
    previewLoading: boolean
    enqueueLoading: boolean
    backfillFrom: string
    backfillTo: string
    fetchPrices: boolean
    allowOverwriteInvalidatedFine: boolean
    error: string
    jobScopeKey: string
    jobId: string | null
    postVerifyBaseline: BackfillSnapshotBaseline | null
  }>({
    contextKey: '',
    trialId: 0,
    diagnosis: null,
    diagnosisLoading: false,
    preview: null,
    previewLoading: false,
    enqueueLoading: false,
    backfillFrom: '',
    backfillTo: '',
    fetchPrices: true,
    allowOverwriteInvalidatedFine: false,
    error: '',
    jobScopeKey: '',
    jobId: null,
    postVerifyBaseline: null,
  })
  const bumpScopeEpoch = () => setScopeEpoch((n) => n + 1)
  const [drilldownState, setDrilldownState] = useState<{
    scopeKey: string
    open: boolean
    metric: EvidenceMetric
    targetDate: string | null
    page: number
  }>({
    scopeKey: '',
    open: false,
    metric: 'net_pnl',
    targetDate: null,
    page: 1,
  })

  const scopesQuery = useQuery({
    queryKey: qk.analyticsScopes(ownerKey),
    queryFn: () => api<AnalyticsScopesResponse>('/analytics/scopes'),
    staleTime: 15_000,
  })

  const scopes = scopesQuery.data ?? null

  const currencyOptions = useMemo(() => {
    const list = (scopes?.currencies ?? []).map((c) => c.currency)
    const fallback = scopes?.default_currency || 'USD'
    const unique = Array.from(
      new Set([manualCurrency, ...list, fallback].filter((c) => CURRENCY_RE.test(c))),
    )
    return unique.length ? unique : ['USD']
  }, [manualCurrency, scopes])

  const activeCurrency = useMemo(() => {
    if (manualCurrency && currencyOptions.includes(manualCurrency)) return manualCurrency
    return scopes?.default_currency || currencyOptions[0] || 'USD'
  }, [currencyOptions, manualCurrency, scopes])

  const activeCurrencyMeta = useMemo(
    () => (scopes?.currencies ?? []).find((c) => c.currency === activeCurrency) ?? null,
    [activeCurrency, scopes],
  )

  const todayBj = useMemo(() => {
    const raw = scopes?.today_bj
    return raw && ISO_DATE_RE.test(raw) ? raw : fallbackDate.iso
  }, [fallbackDate.iso, scopes?.today_bj])

  // Refresh server Beijing date boundary automatically if browser crosses Beijing midnight
  const refetchScopes = scopesQuery.refetch
  const lastBjDateRef = useRef<string>('')
  useEffect(() => {
    const getClientBjDate = () => {
      try {
        return new Intl.DateTimeFormat('en-CA', {
          timeZone: 'Asia/Shanghai',
          year: 'numeric',
          month: '2-digit',
          day: '2-digit',
        }).format(new Date())
      } catch {
        return ''
      }
    }
    if (!lastBjDateRef.current) {
      lastBjDateRef.current = getClientBjDate()
    }
    const checkRollover = () => {
      const curBj = getClientBjDate()
      if (curBj && lastBjDateRef.current && curBj !== lastBjDateRef.current) {
        lastBjDateRef.current = curBj
        void refetchScopes()
        setRefreshNonce((n) => n + 1)
      }
    }
    const onVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        checkRollover()
      }
    }
    const timer = window.setInterval(checkRollover, 30_000)
    document.addEventListener('visibilitychange', onVisibilityChange)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }, [refetchScopes])

  const activeMonth = useMemo(() => {
    const raw =
      manualMonth && MONTH_RE.test(manualMonth)
        ? manualMonth
        : activeCurrencyMeta?.months?.length
          ? activeCurrencyMeta.months[0]
          : scopes?.default_month && MONTH_RE.test(scopes.default_month)
            ? scopes.default_month
            : fallbackDate.month
    const maxMonth = todayBj.slice(0, 7)
    return raw > maxMonth ? maxMonth : raw
  }, [activeCurrencyMeta, fallbackDate.month, manualMonth, scopes, todayBj])

  const activeWeekAnchor = useMemo(() => {
    if (manualWeekAnchor && ISO_DATE_RE.test(manualWeekAnchor)) {
      return weekStartMonday(manualWeekAnchor)
    }
    return defaultWeekForMonth(activeMonth, todayBj)
  }, [activeMonth, manualWeekAnchor, todayBj])

  const bounds = useMemo(
    () =>
      resolvePeriodBounds({
        granularity,
        monthStr: activeMonth,
        weekAnchor: activeWeekAnchor,
        todayBj,
        customFrom,
        customTo,
      }),
    [activeMonth, activeWeekAnchor, customFrom, customTo, granularity, todayBj],
  )
  const isRangeValid = !bounds.invalidReason && bounds.days.length > 0
  const baseScopeId = `${bounds.from}..${bounds.to}|${activeCurrency}`
  const scopeKey = `${granularity}|${baseScopeId}|${displayCurrencyOpt}|${benchmarkOpt}|${refreshNonce}`

  const monthQuery = useQuery({
    queryKey: qk.analyticsMonth(
      ownerKey,
      granularity,
      bounds.from,
      bounds.to,
      activeCurrency,
      displayCurrencyOpt,
      benchmarkOpt,
      refreshNonce,
    ),
    enabled: scopesQuery.isFetched && isRangeValid,
    queryFn: async (): Promise<{
      coverage: CoverageResponse
      review: ReviewResponse | null
      attributionOnly: AttributionResponse | null
    }> => {
      const baseQs = new URLSearchParams({
        from: bounds.from,
        to: bounds.to,
        currency: activeCurrency,
      })
      const coverage = await api<CoverageResponse>(`/analytics/coverage?${baseQs.toString()}`)
      if (bounds.isSingleDay) {
        const attrQs = new URLSearchParams({
          from: bounds.from,
          to: bounds.to,
          currency: activeCurrency,
          snapshot_id: coverage.snapshot_id,
        })
        if (displayCurrencyOpt) attrQs.set('display_currency', displayCurrencyOpt)
        const attributionOnly = await api<AttributionResponse>(
          `/analytics/attribution?${attrQs.toString()}`,
        )
        return { coverage, review: null, attributionOnly }
      }
      const revQs = new URLSearchParams({
        from: bounds.from,
        to: bounds.to,
        currency: activeCurrency,
        snapshot_id: coverage.snapshot_id,
        granularity,
      })
      if (displayCurrencyOpt) revQs.set('display_currency', displayCurrencyOpt)
      if (benchmarkOpt) revQs.set('benchmark', benchmarkOpt)
      const review = await api<ReviewResponse>(`/analytics/review?${revQs.toString()}`)
      return { coverage, review, attributionOnly: null }
    },
  })

  const coverage = monthQuery.data?.coverage ?? null
  const reviewResp = monthQuery.data?.review ?? null
  const attributionOnlyResp = monthQuery.data?.attributionOnly ?? null
  const attribution = reviewResp?.data.attribution ?? attributionOnlyResp?.data ?? null
  const performance = reviewResp?.data.performance ?? null
  const reviewData = reviewResp?.data ?? null
  const activeEnvelope = reviewResp ?? attributionOnlyResp ?? coverage
  const snapshotId = coverage?.snapshot_id ?? ''

  const drilldownOpen = drilldownState.scopeKey === scopeKey && drilldownState.open
  const selectedMetric: EvidenceMetric =
    drilldownState.scopeKey === scopeKey ? drilldownState.metric : 'net_pnl'
  const selectedDate: string | null =
    drilldownState.scopeKey === scopeKey ? drilldownState.targetDate : null
  const evidencePage = drilldownState.scopeKey === scopeKey ? drilldownState.page : 1

  const openDrilldown = (metric: EvidenceMetric, targetDate: string | null = null) => {
    setDrilldownState((prev) => {
      const sameScope = prev.scopeKey === scopeKey
      const togglingSame =
        sameScope && prev.open && prev.metric === metric && prev.targetDate === targetDate
      return {
        scopeKey,
        open: !togglingSame,
        metric,
        targetDate,
        page: 1,
      }
    })
  }

  const updateDrilldown = (patch: Partial<{ metric: EvidenceMetric; targetDate: string | null; page: number }>) => {
    setDrilldownState((prev) => ({
      scopeKey,
      open: true,
      metric: patch.metric ?? (prev.scopeKey === scopeKey ? prev.metric : 'net_pnl'),
      targetDate:
        patch.targetDate !== undefined
          ? patch.targetDate
          : prev.scopeKey === scopeKey
            ? prev.targetDate
            : null,
      page: patch.page ?? 1,
    }))
  }

  const evidenceQuery = useQuery({
    queryKey: qk.analyticsEvidence(ownerKey, snapshotId, selectedMetric, selectedDate, evidencePage),
    enabled: drilldownOpen && Boolean(snapshotId),
    queryFn: () => {
      const qs = new URLSearchParams({
        from: bounds.from,
        to: bounds.to,
        currency: activeCurrency,
        snapshot_id: snapshotId,
        metric: selectedMetric,
        page: String(evidencePage),
        page_size: '50',
      })
      if (selectedDate) qs.set('date', selectedDate)
      return api<EvidenceResponse>(`/analytics/evidence?${qs.toString()}`)
    },
  })

  const behaviorQuery = useQuery({
    queryKey: qk.analyticsBehavior(ownerKey, snapshotId),
    enabled: Boolean(snapshotId),
    queryFn: () => {
      const qs = new URLSearchParams({
        from: bounds.from,
        to: bounds.to,
        currency: activeCurrency,
        snapshot_id: snapshotId,
      })
      return api<BehaviorResponse>(`/analytics/behavior?${qs.toString()}`)
    },
  })
  const behaviorData = behaviorQuery.data?.data ?? null

  const handleRefreshSnapshot = () => {
    setRefreshNonce((n) => n + 1)
    setBackfillState((prev) => ({
      ...prev,
      diagnosis: null,
      diagnosisLoading: false,
      preview: null,
      previewLoading: false,
      error: '',
    }))
    void scopesQuery.refetch()
  }

  const backfillContextKey = `${ownerKey}|${scopeEpoch}|${baseScopeId}|${refreshNonce}|${snapshotId}`
  const isCurrentBackfillContext = backfillState.contextKey === backfillContextKey
  const activeJobId = backfillState.jobScopeKey === baseScopeId ? backfillState.jobId : null

  const backfillJobQuery = useQuery({
    queryKey: qk.researchJob(ownerKey, activeJobId ?? ''),
    enabled: Boolean(activeJobId),
    queryFn: () => api<ResearchJobResponse>(`/research/jobs/${activeJobId}`),
    refetchInterval: (q) => {
      const st = q.state.data?.status
      return st === 'queued' || st === 'running' ? 1500 : false
    },
  })

  const effectiveTodayBj = coverage?.today_bj ?? coverage?.data.today_bj ?? todayBj
  const defaultBfBounds = useMemo(
    () =>
      defaultBackfillRange({
        rangeFrom: bounds.from,
        rangeTo: bounds.to,
        todayBj: effectiveTodayBj,
        todayPendingDates: coverage?.data.today_pending_dates ?? [],
      }),
    [bounds.from, bounds.to, coverage?.data.today_pending_dates, effectiveTodayBj],
  )
  const backfillDiagnosis = isCurrentBackfillContext ? backfillState.diagnosis : null
  const diagnosisLoading = isCurrentBackfillContext && backfillState.diagnosisLoading
  const backfillPreview = isCurrentBackfillContext ? backfillState.preview : null
  const previewLoading = isCurrentBackfillContext && backfillState.previewLoading
  const enqueueLoading = isCurrentBackfillContext && backfillState.enqueueLoading
  const backfillError = isCurrentBackfillContext ? backfillState.error : ''
  const backfillJob = backfillJobQuery.data ?? null
  const backfillFrom =
    isCurrentBackfillContext && backfillState.backfillFrom
      ? backfillState.backfillFrom
      : backfillDiagnosis?.backfillable_from || defaultBfBounds.from
  const backfillTo =
    isCurrentBackfillContext && backfillState.backfillTo
      ? backfillState.backfillTo
      : backfillDiagnosis?.backfillable_to || defaultBfBounds.to
  const fetchPricesOpt = isCurrentBackfillContext ? backfillState.fetchPrices : true
  const allowOverwriteInvalidatedFine = isCurrentBackfillContext
    ? backfillState.allowOverwriteInvalidatedFine
    : false
  const hasInvalidatedFineCandidates = Boolean(
    (backfillPreview &&
      (backfillPreview.counts.stale > 0 ||
        backfillPreview.overlap_diffs.some((d) => d.old_granularity !== 'daily_close'))) ||
      (backfillDiagnosis && backfillDiagnosis.counts.stale > 0),
  )
  const isTrialConfirmedForCurrentOptions = Boolean(
    backfillPreview &&
      backfillPreview.confirmation_token &&
      backfillPreview.from === backfillFrom &&
      backfillPreview.to === backfillTo &&
      Boolean(backfillPreview.fetch_prices) === fetchPricesOpt &&
      Boolean(backfillPreview.allow_overwrite_invalidated_fine) === allowOverwriteInvalidatedFine,
  )

  const updateBackfillOption = (patch: {
    backfillFrom?: string
    backfillTo?: string
    fetchPrices?: boolean
    allowOverwriteInvalidatedFine?: boolean
  }) => {
    const ctxKey = backfillContextKey
    setBackfillState((prev) => {
      const same = prev.contextKey === ctxKey
      return {
        ...prev,
        contextKey: ctxKey,
        diagnosis: same ? prev.diagnosis : null,
        diagnosisLoading: false,
        // Changing any option invalidates previous trial confirmation immediately
        preview: null,
        previewLoading: false,
        enqueueLoading: false,
        backfillFrom: patch.backfillFrom ?? (same && prev.backfillFrom ? prev.backfillFrom : backfillFrom),
        backfillTo: patch.backfillTo ?? (same && prev.backfillTo ? prev.backfillTo : backfillTo),
        fetchPrices: patch.fetchPrices ?? (same ? prev.fetchPrices : true),
        allowOverwriteInvalidatedFine:
          patch.allowOverwriteInvalidatedFine ?? (same ? prev.allowOverwriteInvalidatedFine : false),
        error: '',
      }
    })
  }

  const handleDiagnoseGaps = async () => {
    if (!isRangeValid || bounds.to > effectiveTodayBj) return
    const ctxKey = backfillContextKey
    trialSeqRef.current += 1
    const nextTrialId = trialSeqRef.current
    setBackfillState((prev) => ({
      ...prev,
      contextKey: ctxKey,
      trialId: nextTrialId,
      diagnosis: null,
      diagnosisLoading: true,
      preview: null,
      previewLoading: false,
      enqueueLoading: false,
      backfillFrom: defaultBfBounds.from,
      backfillTo: defaultBfBounds.to,
      fetchPrices: prev.contextKey === ctxKey ? prev.fetchPrices : true,
      allowOverwriteInvalidatedFine:
        prev.contextKey === ctxKey ? prev.allowOverwriteInvalidatedFine : false,
      error: '',
    }))
    try {
      const res = await api<BackfillPreviewResponse>('/analytics/backfills/preview', {
        from: bounds.from,
        to: bounds.to,
        currency: activeCurrency,
        include_trial: false,
        allow_overwrite_invalidated_fine: allowOverwriteInvalidatedFine,
        fetch_prices: fetchPricesOpt,
      })
      setBackfillState((prev) =>
        prev.contextKey === ctxKey && prev.trialId === nextTrialId
          ? {
              ...prev,
              diagnosis: res,
              diagnosisLoading: false,
              backfillFrom: res.backfillable_from || defaultBfBounds.from,
              backfillTo: res.backfillable_to || defaultBfBounds.to,
            }
          : prev,
      )
    } catch (e) {
      setBackfillState((prev) =>
        prev.contextKey === ctxKey && prev.trialId === nextTrialId
          ? {
              ...prev,
              diagnosisLoading: false,
              error: e instanceof Error ? e.message : '缺口盘点失败',
            }
          : prev,
      )
    }
  }

  const handlePreviewBackfill = async (overrideRange?: { from?: string; to?: string }) => {
    if (previewLoading) return
    const reqFrom = overrideRange?.from || backfillFrom
    const reqTo = overrideRange?.to || backfillTo
    if (!isRangeValid || !reqFrom || !reqTo || reqFrom > reqTo || reqTo > effectiveTodayBj) {
      setBackfillState((prev) => ({
        ...prev,
        contextKey: backfillContextKey,
        error: '请选择有效的回填起止日期（不晚于服务端北京日期，默认截至昨日）。',
      }))
      return
    }
    const ctxKey = backfillContextKey
    trialSeqRef.current += 1
    const nextTrialId = trialSeqRef.current
    const reqFetch = fetchPricesOpt
    const reqOverwrite = allowOverwriteInvalidatedFine
    setBackfillState((prev) => ({
      ...prev,
      contextKey: ctxKey,
      trialId: nextTrialId,
      diagnosis: prev.contextKey === ctxKey ? prev.diagnosis : null,
      preview: null,
      previewLoading: true,
      enqueueLoading: false,
      backfillFrom: reqFrom,
      backfillTo: reqTo,
      fetchPrices: reqFetch,
      allowOverwriteInvalidatedFine: reqOverwrite,
      error: '',
    }))
    try {
      const res = await api<BackfillPreviewResponse>('/analytics/backfills/preview', {
        from: reqFrom,
        to: reqTo,
        currency: activeCurrency,
        include_trial: true,
        allow_overwrite_invalidated_fine: reqOverwrite,
        fetch_prices: reqFetch,
      })
      setBackfillState((prev) =>
        prev.contextKey === ctxKey && prev.trialId === nextTrialId
          ? { ...prev, preview: res, previewLoading: false }
          : prev,
      )
    } catch (e) {
      setBackfillState((prev) =>
        prev.contextKey === ctxKey && prev.trialId === nextTrialId
          ? {
              ...prev,
              previewLoading: false,
              error: e instanceof Error ? e.message : '回填试算失败',
            }
          : prev,
      )
    }
  }

  const handleStartBackfill = async () => {
    if (
      !isRangeValid ||
      !isCurrentBackfillContext ||
      !backfillPreview ||
      !isTrialConfirmedForCurrentOptions ||
      enqueueLoading
    ) {
      return
    }
    const ctxKey = backfillContextKey
    const submitTrialId = backfillState.trialId
    const submitScopeKey = baseScopeId
    const baseline: BackfillSnapshotBaseline | null = coverage
      ? {
          scopeKey: baseScopeId,
          snapshotId: coverage.snapshot_id,
          expectedDays: coverage.coverage.expected_days,
          coveredDays: coverage.coverage.covered_days,
          missingDates: [...(coverage.data.missing_dates ?? [])],
          estimatedDates: [...(coverage.data.estimated_dates ?? [])],
          staleDates: [...(coverage.data.stale_dates ?? [])],
          reconciled: coverage.quality.reconciled,
        }
      : null
    setBackfillState((prev) => ({
      ...prev,
      contextKey: ctxKey,
      previewLoading: false,
      enqueueLoading: true,
      error: '',
    }))
    try {
      const job = await api<ResearchJobResponse>('/analytics/backfills', {
        from: backfillPreview.from,
        to: backfillPreview.to,
        currency: activeCurrency,
        chunk_days: 31,
        force: false,
        allow_overwrite_invalidated_fine: Boolean(backfillPreview.allow_overwrite_invalidated_fine),
        fetch_prices: Boolean(backfillPreview.fetch_prices),
        confirmed_input_version: backfillPreview.input_version,
        confirmed_target_evidence_version: backfillPreview.target_evidence_version,
        confirmation_token: backfillPreview.confirmation_token,
      })
      setBackfillState((prev) => ({
        ...prev,
        enqueueLoading: prev.contextKey === ctxKey && prev.trialId === submitTrialId ? false : prev.enqueueLoading,
        jobScopeKey: submitScopeKey,
        jobId: job.id,
        postVerifyBaseline: baseline,
      }))
    } catch (e) {
      const isConflict = e instanceof ApiError && e.status === 409
      setBackfillState((prev) =>
        prev.contextKey === ctxKey && prev.trialId === submitTrialId
          ? {
              ...prev,
              enqueueLoading: false,
              preview: isConflict ? null : prev.preview,
              error: isConflict
                ? formatBackfillConflictMessage(e instanceof Error ? e.message : '')
                : e instanceof Error
                  ? e.message
                  : '提交日线回填任务失败',
            }
          : prev,
      )
    }
  }

  const dataHealthQuery = useQuery({
    queryKey: qk.analyticsDataHealth(ownerKey, activeCurrency, bounds.from, bounds.to, refreshNonce),
    enabled: isRangeValid && Boolean(activeCurrency),
    queryFn: () =>
      api<DataHealthResponse>(
        `/analytics/data-health?from=${encodeURIComponent(bounds.from)}&to=${encodeURIComponent(bounds.to)}&currency=${encodeURIComponent(activeCurrency)}`,
      ),
    staleTime: 15_000,
  })

  const holdingEstimateQuery = useQuery({
    queryKey: qk.analyticsHoldingEstimate(ownerKey, activeCurrency, bounds.from, bounds.to, refreshNonce),
    enabled: isRangeValid && Boolean(activeCurrency),
    queryFn: () =>
      api<HoldingEstimateResponse>(
        `/analytics/holding-estimate?from=${encodeURIComponent(bounds.from)}&to=${encodeURIComponent(bounds.to)}&currency=${encodeURIComponent(activeCurrency)}`,
      ),
    staleTime: 15_000,
  })

  const handleRunHealthTrialBackfill = (dFrom?: string | null, dTo?: string | null) => {
    if (previewLoading) return
    const clamped = clampTrialRangeToReviewPeriod(
      dFrom,
      dTo,
      bounds.from,
      bounds.to,
      defaultBfBounds.to || effectiveTodayBj,
    )
    updateBackfillOption({ backfillFrom: clamped.from, backfillTo: clamped.to })
    gapPanelRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    void handlePreviewBackfill({ from: clamped.from, to: clamped.to })
  }

  const expectedDays = activeEnvelope?.coverage.expected_days ?? bounds.days.length
  const coveredDays = activeEnvelope?.coverage.covered_days ?? 0
  const missingDays = activeEnvelope?.coverage.missing_days ?? Math.max(0, expectedDays - coveredDays)
  const estimatedDays = activeEnvelope?.coverage.estimated_days ?? 0
  const staleDays = activeEnvelope?.coverage.stale_days ?? 0
  const missingDates = useMemo(() => coverage?.data.missing_dates ?? [], [coverage])
  const missingDateSet = useMemo(() => new Set(missingDates), [missingDates])
  const staleDates = useMemo(() => coverage?.data.stale_dates ?? [], [coverage])
  const staleDateSet = useMemo(() => new Set(staleDates), [staleDates])
  const estimatedDates = useMemo(() => coverage?.data.estimated_dates ?? [], [coverage])
  const estimatedDateSet = useMemo(() => new Set(estimatedDates), [estimatedDates])
  const historicalGapDates = useMemo(() => coverage?.data.historical_gap_dates ?? [], [coverage])
  const todayPendingDates = useMemo(() => coverage?.data.today_pending_dates ?? [], [coverage])
  const todayAnomalyDates = useMemo(() => coverage?.data.today_anomaly_dates ?? [], [coverage])
  const futureExcludedDates = useMemo(() => coverage?.data.future_excluded_dates ?? [], [coverage])
  const postVerifyDiff = useMemo(() => {
    const base = backfillState.postVerifyBaseline
    if (!base || !coverage || base.scopeKey !== baseScopeId || base.snapshotId === coverage.snapshot_id) {
      return null
    }
    return computeBackfillPostVerifyDiff(base, coverage)
  }, [backfillState.postVerifyBaseline, baseScopeId, coverage])
  const missingSymbols = coverage?.data.missing_symbols ?? []
  const gaps = useMemo(() => coverage?.data.gaps ?? [], [coverage])
  const gapByDate = useMemo(() => new Map(gaps.map((g) => [g.date, g])), [gaps])
  const availableSegments = useMemo(
    () =>
      computeAvailableContiguousSegments({
        days: bounds.days,
        missingDates,
        staleDates,
        estimatedDates,
        gapDates: gaps.map((g) => g.date),
        missingLedgerVersion: activeEnvelope?.quality.missing_ledger_version,
      }),
    [
      activeEnvelope?.quality.missing_ledger_version,
      bounds.days,
      estimatedDates,
      gaps,
      missingDates,
      staleDates,
    ],
  )
  const hasPeriodIssues = Boolean(
    activeEnvelope &&
      (missingDates.length > 0 ||
        gaps.length > 0 ||
        activeEnvelope.quality.stale ||
        activeEnvelope.quality.estimated ||
        !activeEnvelope.quality.reconciled),
  )
  const warnings = activeEnvelope?.warnings ?? []

  const clearFocusIfNeeded = (nextMonth?: string, nextCurrency?: string) => {
    if (!focusGroupId && !focusBatchId) return
    onSyncReviewRoute?.({
      month: nextMonth ?? activeMonth,
      currency: nextCurrency ?? activeCurrency,
      focusGroupId: null,
      focusBatchId: null,
    })
  }

  const handleSelectAvailableSegment = (segFrom: string, segTo: string) => {
    setGranularity('custom')
    setCustomFrom(segFrom)
    setCustomTo(segTo)
    bumpScopeEpoch()
    clearFocusIfNeeded()
  }

  const warnCoveredDays = useMemo(() => {
    const warnSet = new Set<string>()
    for (const d of staleDates) {
      if (!missingDateSet.has(d)) warnSet.add(d)
    }
    for (const d of estimatedDates) {
      if (!missingDateSet.has(d)) warnSet.add(d)
    }
    for (const g of gaps) {
      if (!missingDateSet.has(g.date)) warnSet.add(g.date)
    }
    const fallbackWarn = Math.max(staleDays, estimatedDays)
    const rawWarn = warnSet.size > 0 ? warnSet.size : fallbackWarn
    return Math.min(coveredDays, rawWarn)
  }, [coveredDays, estimatedDates, estimatedDays, gaps, missingDateSet, staleDates, staleDays])

  const cleanCoveredDays = Math.max(0, coveredDays - warnCoveredDays)
  const pctClean = expectedDays > 0 ? (cleanCoveredDays / expectedDays) * 100 : 0
  const pctWarn = expectedDays > 0 ? (warnCoveredDays / expectedDays) * 100 : 0
  const pctMissing = expectedDays > 0 ? (missingDays / expectedDays) * 100 : 0

  const isCurrentValueOnly =
    Boolean(scopes?.has_current_holdings) &&
    !scopes?.has_historical_calendar &&
    activeEnvelope?.status === 'unavailable'

  const isLiquidatedWithHistory =
    Boolean(scopes && !scopes.has_current_holdings && scopes.has_historical_calendar)

  const isManualOnlyWithHistory =
    Boolean(scopes && !scopes.has_ledger_events && scopes.has_manual_snapshots)

  const recordedMonths = activeCurrencyMeta?.months ?? scopes?.months ?? []
  const isSnapshotStaleConflict = [monthQuery.error, evidenceQuery.error, behaviorQuery.error].some(
    (err) => err instanceof ApiError && err.status === 409,
  )
  const queryError =
    (scopesQuery.error instanceof Error ? scopesQuery.error.message : '') ||
    (monthQuery.error instanceof Error ? monthQuery.error.message : '') ||
    (evidenceQuery.error instanceof Error ? evidenceQuery.error.message : '') ||
    (behaviorQuery.error instanceof Error ? behaviorQuery.error.message : '')

  const evData = evidenceQuery.data?.data ?? null
  const interestingDays = useMemo(() => {
    if (!evData) return []
    const rows = evData.daily_breakdown
    if (selectedDate) return rows
    const nonTrivial = rows.filter(
      (d) =>
        d.status !== 'final' ||
        d.is_stale ||
        d.is_estimated ||
        d.reasons.length > 0 ||
        (d.net_pnl != null && Number(d.net_pnl) !== 0) ||
        (d.net_flow != null && Number(d.net_flow) !== 0) ||
        (d.dividends != null && Number(d.dividends) !== 0) ||
        (d.trade_fees != null && Number(d.trade_fees) !== 0) ||
        (d.standalone_fees != null && Number(d.standalone_fees) !== 0),
    )
    return nonTrivial.length > 0 ? nonTrivial : rows.slice(0, 10)
  }, [evData, selectedDate])

  const displayConv = attribution?.display_conversion ?? null

  return (
    <div className="period-review-stack" aria-label="区间复盘">
      <section className="card">
        <div className="section-heading wrap-heading">
          <div>
            <h2>{GRANULARITY_TITLES[granularity]}</h2>
            <p className="muted period-scope-subtitle">
              统计范围：全组合（含账本与手填历史，不按单账户拆分）· 单币种原币 <b>{activeCurrency}</b> · 日结口径（{bounds.from} 至 {bounds.to}）
            </p>
          </div>
          <div className="action-group" style={{ flexWrap: 'wrap' }}>
            <span className="pill green">全组合 · 周/月/季/年复盘</span>
            {activeEnvelope && <span className="pill">读源 {activeEnvelope.source}</span>}
            <button
              type="button"
              className="secondary"
              disabled={monthQuery.isFetching}
              onClick={handleRefreshSnapshot}
            >
              {monthQuery.isFetching ? '刷新快照中…' : '刷新快照'}
            </button>
          </div>
        </div>

        <div className="period-controls-bar">
          {(focusGroupId || focusBatchId) && (
            <div style={{ width: '100%', marginBottom: 8 }}>
              {focusGroupId ? (
                <div>
                  <ImportReceiptCard
                    groupId={focusGroupId}
                    onInspectBatchTrades={(bid) => onOpenTradeFilter({ batch_id: bid })}
                    onOpenPositions={onOpenPositions}
                    onOpenReviewMonth={(params) => onSyncReviewRoute?.(params)}
                  />
                  <div style={{ marginTop: -4, marginBottom: 8 }}>
                    <button
                      type="button"
                      className="text-button"
                      onClick={() =>
                        onSyncReviewRoute?.({
                          month: activeMonth,
                          currency: activeCurrency,
                          focusGroupId: null,
                          focusBatchId: null,
                        })
                      }
                    >
                      清除导入聚焦
                    </button>
                  </div>
                </div>
              ) : (
                <div className="info-note" role="region" aria-label="旧批次复盘聚焦" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
                  <span>
                    <b>当前聚焦旧导入批次</b>（<code>{focusBatchId!.slice(0, 12)}</code>）· 组合收益仍按同币种全组合日结核算。
                  </span>
                  <div className="action-group">
                    <button type="button" className="secondary" onClick={() => onOpenTradeFilter({ batch_id: focusBatchId! })}>
                      查看该批次交易
                    </button>
                    <button
                      type="button"
                      className="text-button"
                      onClick={() =>
                        onSyncReviewRoute?.({
                          month: activeMonth,
                          currency: activeCurrency,
                          focusGroupId: null,
                          focusBatchId: null,
                        })
                      }
                    >
                      清除聚焦
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
          <div className="action-group" role="group" aria-label="复盘周期粒度" style={{ flexWrap: 'wrap' }}>
            {(['week', 'month', 'quarter', 'year', 'custom'] as ReviewGranularity[]).map((g) => (
              <button
                key={g}
                type="button"
                className={`preset-btn ${granularity === g ? 'active' : ''}`}
                onClick={() => {
                  if (g === 'week' && granularity !== 'week') {
                    setManualWeekAnchor(defaultWeekForMonth(activeMonth, todayBj))
                  } else if (g === 'custom' && granularity !== 'custom') {
                    if (isRangeValid) {
                      setCustomFrom(bounds.from)
                      setCustomTo(bounds.to)
                    } else if (!customFrom || !customTo) {
                      setCustomFrom(weekStartMonday(todayBj))
                      setCustomTo(todayBj)
                    }
                  }
                  setGranularity(g)
                  bumpScopeEpoch()
                  clearFocusIfNeeded()
                }}
              >
                {GRANULARITY_LABELS[g]}
              </button>
            ))}
          </div>

          {granularity === 'week' && (
            <div className="period-month-picker period-week-picker" aria-label="自然周选择">
              <button
                type="button"
                className="secondary"
                aria-label="上周"
                onClick={() => {
                  const prev = shiftWeek(activeWeekAnchor, -1, todayBj)
                  const nextM = primaryMonthForWeek(prev)
                  setManualWeekAnchor(prev)
                  setManualMonth(nextM)
                  bumpScopeEpoch()
                  clearFocusIfNeeded(nextM)
                }}
              >
                ← 上周
              </button>
              <label className="pnl-cal-select-label">
                选择周
                <input
                  type="date"
                  aria-label="选择周"
                  value={bounds.rawFrom}
                  min="2015-01-01"
                  max={todayBj}
                  onChange={(e) => {
                    if (ISO_DATE_RE.test(e.target.value)) {
                      const mon = weekStartMonday(e.target.value)
                      const nextM = primaryMonthForWeek(mon)
                      setManualWeekAnchor(mon)
                      setManualMonth(nextM)
                      bumpScopeEpoch()
                      clearFocusIfNeeded(nextM)
                    }
                  }}
                />
              </label>
              <button
                type="button"
                className="secondary"
                aria-label="下周"
                disabled={!bounds.canGoNext}
                onClick={() => {
                  const next = shiftWeek(activeWeekAnchor, 1, todayBj)
                  const nextM = primaryMonthForWeek(next)
                  setManualWeekAnchor(next)
                  setManualMonth(nextM)
                  bumpScopeEpoch()
                  clearFocusIfNeeded(nextM)
                }}
              >
                下周 →
              </button>
              <button
                type="button"
                className="secondary"
                aria-label="本周"
                onClick={() => {
                  const cur = weekStartMonday(todayBj)
                  const nextM = primaryMonthForWeek(cur)
                  setManualWeekAnchor(cur)
                  setManualMonth(nextM)
                  bumpScopeEpoch()
                  clearFocusIfNeeded(nextM)
                }}
              >
                本周
              </button>
            </div>
          )}

          {granularity !== 'custom' && granularity !== 'week' && (
            <div className="period-month-picker">
              <button
                type="button"
                className="secondary"
                aria-label="上一周期"
                onClick={() => {
                  const nextM = shiftMonth(
                    activeMonth,
                    granularity === 'year' ? -12 : granularity === 'quarter' ? -3 : -1,
                  )
                  setManualMonth(nextM)
                  setManualWeekAnchor('')
                  bumpScopeEpoch()
                  clearFocusIfNeeded(nextM)
                }}
              >
                ←
              </button>
              <label className="pnl-cal-select-label">
                复盘月份
                <input
                  type="month"
                  aria-label="复盘月份"
                  value={activeMonth}
                  max={todayBj.slice(0, 7)}
                  onChange={(e) => {
                    if (MONTH_RE.test(e.target.value)) {
                      const nextM = e.target.value
                      setManualMonth(nextM)
                      setManualWeekAnchor('')
                      bumpScopeEpoch()
                      clearFocusIfNeeded(nextM)
                    }
                  }}
                />
              </label>
              <button
                type="button"
                className="secondary"
                aria-label="下一周期"
                disabled={!bounds.canGoNext}
                onClick={() => {
                  const nextM = shiftMonth(
                    activeMonth,
                    granularity === 'year' ? 12 : granularity === 'quarter' ? 3 : 1,
                  )
                  setManualMonth(nextM)
                  setManualWeekAnchor('')
                  bumpScopeEpoch()
                  clearFocusIfNeeded(nextM)
                }}
              >
                →
              </button>
            </div>
          )}

          {granularity === 'custom' && (
            <div className="period-month-picker period-custom-picker">
              <label className="pnl-cal-select-label">
                起
                <input
                  type="date"
                  aria-label="自定义开始日期"
                  value={customFrom}
                  min="2015-01-01"
                  max={todayBj}
                  onChange={(e) => {
                    setCustomFrom(e.target.value)
                    bumpScopeEpoch()
                    clearFocusIfNeeded()
                  }}
                />
              </label>
              <label className="pnl-cal-select-label">
                止
                <input
                  type="date"
                  aria-label="自定义结束日期"
                  value={customTo}
                  min="2015-01-01"
                  max={todayBj}
                  onChange={(e) => {
                    setCustomTo(e.target.value)
                    bumpScopeEpoch()
                    clearFocusIfNeeded()
                  }}
                />
              </label>
            </div>
          )}

          <label className="pnl-cal-select-label">
            原币种
            <select
              aria-label="区间复盘币种"
              value={activeCurrency}
              onChange={(e) => {
                const nextCur = e.target.value
                setManualCurrency(nextCur)
                bumpScopeEpoch()
                clearFocusIfNeeded(activeMonth, nextCur)
              }}
            >
              {currencyOptions.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </label>

          <label className="pnl-cal-select-label">
            显示币种
            <select
              aria-label="显示币种折算"
              value={displayCurrencyOpt}
              onChange={(e) => setDisplayCurrencyOpt(e.target.value)}
            >
              <option value="">仅原币 ({activeCurrency})</option>
              {['CNY', 'USD', 'HKD', 'MYR', 'EUR']
                .filter((c) => c !== activeCurrency)
                .map((c) => (
                  <option key={c} value={c}>
                    折算 {c}
                  </option>
                ))}
            </select>
          </label>

          <label className="pnl-cal-select-label">
            对比基准
            <select
              aria-label="绩效对比基准"
              value={benchmarkOpt}
              onChange={(e) => setBenchmarkOpt(e.target.value as BenchmarkOption)}
            >
              <option value="">不对比基准</option>
              <option value="SP500">标普 500 (USD)</option>
              <option value="QQQ">QQQ (USD)</option>
              <option value="CSI300">沪深 300 (CNY)</option>
            </select>
          </label>

          {recordedMonths.length > 0 && granularity === 'month' && (
            <div className="period-recorded-months" aria-label="已有日历记录月份">
              <small className="muted">已有记录：</small>
              {recordedMonths.slice(0, 6).map((m) => (
                <button
                  key={m}
                  type="button"
                  className={`preset-btn ${m === activeMonth ? 'active' : ''}`}
                  onClick={() => {
                    setManualMonth(m)
                    setManualWeekAnchor('')
                    bumpScopeEpoch()
                    clearFocusIfNeeded(m)
                  }}
                >
                  {m}
                </button>
              ))}
            </div>
          )}
        </div>

        {bounds.invalidReason && (
          <div className="toast error" role="alert" style={{ marginTop: 12 }}>
            <span>自定义区间无效：{bounds.invalidReason}</span>
          </div>
        )}

        {!bounds.invalidReason && bounds.clampedToToday && (
          <div className="info-note" role="status" style={{ marginTop: 10 }}>
            当前周期上限已按今日（{todayBj}）截断（自然范围 {bounds.rawFrom} ~ {bounds.rawTo}），未来日期不计入缺口或提交回填。
          </div>
        )}

        {!bounds.invalidReason && bounds.isSingleDay && (
          <div className="info-note" role="status" style={{ marginTop: 10 }}>
            当前周期仅含 1 天（{bounds.from}），已按单日覆盖与归因口径展示；多日绩效、回撤与周期复盘摘要需至少 2 天。
          </div>
        )}

        {(isLiquidatedWithHistory || isManualOnlyWithHistory) && (
          <div className="info-note" style={{ marginTop: 10 }}>
            {isLiquidatedWithHistory
              ? '当前无生效持仓（已清仓或空仓），仍可按全组合历史日历独立复核已留存周期。'
              : '当前为仅手填历史口径（无已入账账单事件），区间复盘直接基于全组合日历快照展示。'}
          </div>
        )}

        {queryError && (
          <div className="toast error" role="alert" style={{ marginTop: 12 }}>
            <span>
              {isSnapshotStaleConflict
                ? `${queryError} 请点击「刷新快照」重新获取最新分析视图。`
                : queryError}
            </span>
            {isSnapshotStaleConflict && (
              <button
                type="button"
                className="secondary"
                style={{ marginLeft: 10 }}
                onClick={handleRefreshSnapshot}
              >
                刷新快照
              </button>
            )}
          </div>
        )}

        {monthQuery.isPending && !activeEnvelope && (
          <div className="loading" style={{ marginTop: 12 }}>
            正在按只读快照加载 {bounds.from} ~ {bounds.to}（{activeCurrency}）覆盖、绩效与复盘摘要…
          </div>
        )}

        {activeEnvelope && (
          <div className="period-body">
            {/* Coverage Bar */}
            <div className="period-coverage-box" aria-label="数据覆盖条">
              <div className="period-coverage-head">
                <div className="action-group" style={{ flexWrap: 'wrap' }}>
                  <span
                    className={`pill ${
                      activeEnvelope.status === 'complete'
                        ? 'green'
                        : activeEnvelope.status === 'partial'
                          ? 'warn'
                          : ''
                    }`}
                  >
                    {STATUS_LABELS[activeEnvelope.status]}
                  </span>
                  <span className="pill">
                    覆盖 {coveredDays}/{expectedDays} 天
                  </span>
                  <span className="pill">
                    {activeEnvelope.quality.reconciled ? '逐日已对平' : '未完整对平'}
                  </span>
                  {activeEnvelope.quality.estimated && <span className="pill warn">含估算 {estimatedDays} 天</span>}
                  {activeEnvelope.quality.stale && <span className="pill warn">版本滞后</span>}
                  {historicalGapDates.length > 0 && (
                    <span className="pill warn">历史缺口 {historicalGapDates.length} 天</span>
                  )}
                  {todayPendingDates.length > 0 && (
                    <>
                      <span className="pill">今日待结算 {todayPendingDates.length} 天</span>
                      {defaultBfBounds.to && defaultBfBounds.to < effectiveTodayBj && (
                        <button
                          type="button"
                          className="secondary"
                          style={{ padding: '2px 8px', fontSize: 12 }}
                          onClick={() => {
                            const yDay = defaultBfBounds.to
                            setGranularity('custom')
                            setCustomFrom(bounds.from <= yDay ? bounds.from : yDay)
                            setCustomTo(yDay)
                            bumpScopeEpoch()
                          }}
                        >
                          查看截至昨日
                        </button>
                      )}
                    </>
                  )}
                  {todayAnomalyDates.length > 0 && (
                    <span className="pill warn">今日异常/待核对 {todayAnomalyDates.length} 天</span>
                  )}
                  {futureExcludedDates.length > 0 && (
                    <span className="pill">已排除未来 {futureExcludedDates.length} 天</span>
                  )}
                </div>
                <span className="muted mono" style={{ fontSize: 12 }}>
                  快照 {activeEnvelope.snapshot_id} · 北京时间{' '}
                  {coverage?.as_of_bj ? coverage.as_of_bj.slice(0, 16).replace('T', ' ') : effectiveTodayBj}
                  {' · '}账本{' '}
                  {activeEnvelope.quality.ledger_version != null
                    ? `v${activeEnvelope.quality.ledger_version}`
                    : '缺失'}
                  {' · '}口径 v{activeEnvelope.calculation_version}
                </span>
              </div>

              <div
                className="period-coverage-bar"
                role="progressbar"
                aria-label="区间数据覆盖进度"
                aria-valuenow={coveredDays}
                aria-valuemin={0}
                aria-valuemax={expectedDays}
              >
                {pctClean > 0 && <span className="seg-clean" style={{ width: `${pctClean}%` }} />}
                {pctWarn > 0 && <span className="seg-warn" style={{ width: `${pctWarn}%` }} />}
                {pctMissing > 0 && <span className="seg-missing" style={{ width: `${pctMissing}%` }} />}
              </div>

              {bounds.days.length <= 45 && (
                <div className="period-day-strip" aria-label="逐日覆盖明细">
                  {bounds.days.map((iso) => {
                    const isMissing = missingDateSet.has(iso)
                    const isStale = staleDateSet.has(iso)
                    const isEst = estimatedDateSet.has(iso)
                    const gapItem = gapByDate.get(iso)
                    const hasOtherIssue = !isMissing && !isStale && !isEst && Boolean(gapItem)
                    const dayNum = iso.slice(8, 10)
                    const cls = isMissing
                      ? 'day-missing'
                      : isStale
                        ? 'day-stale'
                        : isEst
                          ? 'day-estimated'
                          : hasOtherIssue
                            ? 'day-problem'
                            : 'day-ok'
                    const isSelected = drilldownOpen && selectedDate === iso
                    const statusText = isMissing
                      ? '缺失'
                      : isStale
                        ? '版本滞后'
                        : isEst
                          ? '含估算'
                          : hasOtherIssue && gapItem
                            ? gapItem.reasons.map((r) => REASON_LABELS[r] || r).join('；')
                            : '完整覆盖'
                    return (
                      <button
                        key={iso}
                        type="button"
                        className={`period-day-cell ${cls} ${isSelected ? 'selected' : ''}`}
                        title={`${iso} · ${statusText}（点击下钻）`}
                        onClick={() => openDrilldown('all', iso)}
                      >
                        {dayNum}
                      </button>
                    )
                  })}
                </div>
              )}

              {hasPeriodIssues && (
                <div className="period-available-segments" aria-label="可用连续日期段">
                  <div className="period-available-segments-head">
                    <b>可用连续日期段</b>
                    <small className="muted">
                      {attribution?.net_pnl == null
                        ? '当前区间存在缺失或版本滞后，整段净损益保持为空（不混入部分和）；下方可用段仅含有效已对平日（已排除缺失、过期、估算、冲突及未对平日期）。'
                        : !activeEnvelope.quality.reconciled
                          ? '当前区间存在未完全对平日期，整段数值仅供核对；下方可用段仅含有效已对平日（已排除缺失、过期、估算、冲突及未对平日期）。'
                          : activeEnvelope.quality.estimated
                            ? '当前区间含估算日期，整段净损益为含估算暂列值；下方可用段仅含非估算的有效已对平日（点击可切换查看，无需为此回填或覆盖精细日结）。'
                            : '下方可用段仅含有效已对平日（已排除缺失、过期、估算、冲突及未对平日期），点击可切换复盘。'}
                    </small>
                  </div>
                  {availableSegments.length > 0 ? (
                    <div className="period-segment-list">
                      {availableSegments.map((seg) => (
                        <button
                          key={`${seg.from}..${seg.to}`}
                          type="button"
                          className="preset-btn period-segment-btn"
                          onClick={() => handleSelectAvailableSegment(seg.from, seg.to)}
                        >
                          {seg.from === seg.to
                            ? `${seg.from}（单日）`
                            : `${seg.from} ~ ${seg.to}（${seg.days} 天）`}
                        </button>
                      ))}
                    </div>
                  ) : (
                    <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
                      {attribution?.net_pnl == null || !activeEnvelope.quality.reconciled
                        ? '当前区间内暂无可单独切分的完整对平连续日期段，可结合下方数据缺口与限制说明按需补齐或核对。'
                        : '当前区间内暂无不含估算的连续已对平日，可直接参考上方暂列口径，无需为此回填或覆盖精细日结。'}
                    </p>
                  )}
                </div>
              )}
            </div>

            {isCurrentValueOnly && (
              <div className="info-note" role="status">
                <b>当前仅有当期市值/持仓，尚无历史日历估值，因此不生成历史收益。</b>
                {' '}可先在「组合透视」查看当前集中度与情景模拟，或在「收益日历」触发历史日历刷新后再来复盘。
                <div className="action-group" style={{ marginTop: 10, flexWrap: 'wrap' }}>
                  <button type="button" className="secondary" onClick={() => onOpenInsights(activeCurrency)}>
                    查看组合透视
                  </button>
                  <button type="button" className="secondary" onClick={onOpenCalendar}>
                    前往收益日历刷新
                  </button>
                  <button type="button" className="secondary" onClick={onOpenImports}>
                    导入历史账单
                  </button>
                </div>
              </div>
            )}

            {/* Net Flow & Net PnL Reconciliation Strip */}
            {attribution && (
              <div className="period-reconcile-section">
                <div className="pnl-cal-reconcile-strip period-reconcile-strip">
                  <div>
                    <small className="muted">期初总值</small>
                    <b>
                      {attribution.opening != null
                        ? `${plainMoney(attribution.opening, 2)} ${activeCurrency}`
                        : '—'}
                    </b>
                  </div>
                  <span className="muted">+</span>
                  <div>
                    <small className="muted">外部净流</small>
                    <b>{signedMoney(attribution.net_flow, 2)}</b>
                  </div>
                  <span className="muted">+</span>
                  <button
                    type="button"
                    className={`period-pnl-trigger ${drilldownOpen && selectedMetric === 'net_pnl' && !selectedDate ? 'active' : ''}`}
                    aria-expanded={drilldownOpen}
                    aria-label={`区间净损益 ${signedMoney(attribution.net_pnl, 2)}`}
                    onClick={() => openDrilldown('net_pnl', null)}
                  >
                    <small className="muted">区间净损益（点击下钻）</small>
                    <b className={pnlTone(attribution.net_pnl)}>
                      {signedMoney(attribution.net_pnl, 2)}
                    </b>
                  </button>
                  <span className="muted">=</span>
                  <div>
                    <small className="muted">期末总值</small>
                    <b>
                      {attribution.closing != null
                        ? `${plainMoney(attribution.closing, 2)} ${activeCurrency}`
                        : '—'}
                    </b>
                  </div>
                </div>

                <div className="period-breakdown-grid" aria-label="净损益分项拆解">
                  <div className="period-metric-tile">
                    <span>标的净贡献（扣成交费）</span>
                    <b className={pnlTone(attribution.asset_net_contribution ?? null)}>
                      {attribution.asset_net_contribution != null
                        ? signedMoney(attribution.asset_net_contribution, 2)
                        : '—'}
                    </b>
                    <small>
                      {attribution.fee_attribution_status === 'verified'
                        ? '统一扣除同币种成交佣金口径'
                        : `费用归属待核（${attribution.fee_attribution_status || 'unknown'}）`}
                    </small>
                  </div>
                  <div className="period-metric-tile">
                    <span>原日结标的损益</span>
                    <b className={pnlTone(attribution.price_pnl)}>
                      {signedMoney(attribution.price_pnl, 2)}
                    </b>
                    <small>原始日结字段（精细日结未扣外扣成交费）</small>
                  </div>
                  <button
                    type="button"
                    className={`period-metric-tile clickable ${drilldownOpen && selectedMetric === 'trade_fees' ? 'active' : ''}`}
                    onClick={() => openDrilldown('trade_fees', null)}
                  >
                    <span>交易费用（佣金）</span>
                    <b>{plainMoney(attribution.trade_fees, 2)}</b>
                    <small>已计入成交成本，点击看流水</small>
                  </button>
                  <button
                    type="button"
                    className={`period-metric-tile clickable ${drilldownOpen && selectedMetric === 'dividends' ? 'active' : ''}`}
                    onClick={() => openDrilldown('dividends', null)}
                  >
                    <span>分红收入</span>
                    <b className={pnlTone(attribution.dividends)}>
                      {plainMoney(attribution.dividends, 2)}
                    </b>
                    <small>原币现金分红，点击看流水</small>
                  </button>
                  <button
                    type="button"
                    className={`period-metric-tile clickable ${drilldownOpen && selectedMetric === 'withholding_tax' ? 'active' : ''}`}
                    onClick={() => openDrilldown('withholding_tax', null)}
                  >
                    <span>预扣税 / 独立费用</span>
                    <b>
                      {plainMoney(attribution.withholding_tax, 2)}
                      <small className="muted"> / {plainMoney(attribution.standalone_fees, 2)}</small>
                    </b>
                    <small>税为独立费用子集，点击看流水</small>
                  </button>
                  <div className="period-metric-tile">
                    <span>未归属 / 对账差额</span>
                    <b>
                      {signedMoney(attribution.unattributed_pnl, 2)}
                      {attribution.reconcile_diff != null
                        ? ` · 差额 ${signedMoney(attribution.reconcile_diff, 4)}`
                        : ''}
                    </b>
                    <small>
                      {attribution.rounding_diff && attribution.rounding_diff !== '0'
                        ? `舍入差额 ${signedMoney(attribution.rounding_diff, 4)}`
                        : activeEnvelope.quality.reconciled
                          ? '容差内对平'
                          : '缺口或版本滞后时留空'}
                    </small>
                  </div>
                </div>

                {/* Display Currency Cross-Currency Breakdown */}
                {displayConv && (
                  <div className="period-fx-box" aria-label="显示币种汇兑拆分">
                    <div className="section-heading wrap-heading">
                      <div className="action-group" style={{ flexWrap: 'wrap' }}>
                        <b>显示币种折算（{displayConv.display_currency}）</b>
                        {displayConv.flow_conversion_method && (
                          <span className={`pill ${displayConv.flow_conversion_estimated || !displayConv.available ? 'warn' : 'green'}`}>
                            方法：{FLOW_METHOD_LABELS[displayConv.flow_conversion_method] || displayConv.flow_conversion_method}
                          </span>
                        )}
                        {displayConv.flow_conversion_estimated && (
                          <span className="pill warn">含估算折算</span>
                        )}
                      </div>
                      <small className="muted">{displayConv.flow_conversion_note}</small>
                    </div>
                    {displayConv.available ? (
                      <>
                        <div className="period-trade-summary-strip" style={{ marginTop: 8 }}>
                          <span>净损益 <b className={pnlTone(displayConv.net_pnl)}>{signedMoney(displayConv.net_pnl, 2)} {displayConv.display_currency}</b></span>
                          <span>本币净变动折算 <b>{signedMoney(displayConv.local_net_in_display, 2)}</b></span>
                          <span>汇兑损益 <b className={pnlTone(displayConv.fx_pnl)}>{signedMoney(displayConv.fx_pnl, 2)}</b></span>
                          <span>外部净流 <b>{signedMoney(displayConv.net_flow, 2)}</b></span>
                          {displayConv.fx_estimated_days > 0 && (
                            <span className="pill warn">含前推汇率 {displayConv.fx_estimated_days} 天</span>
                          )}
                        </div>
                        {(displayConv.flow_conversion_warnings ?? []).length > 0 && (
                          <p className="muted" role="status" style={{ fontSize: 12, margin: '6px 0 0' }}>
                            降级/估算提示：{(displayConv.flow_conversion_warnings ?? []).join(' ')}
                          </p>
                        )}
                      </>
                    ) : (
                      <p className="muted" role="status" style={{ fontSize: 12, margin: '6px 0 0' }}>
                        显示币种汇总已停用（原币口径不受影响）：{REASON_LABELS[displayConv.reason_code || ''] || displayConv.reason_code}
                        {displayConv.fx_missing_dates.length > 0
                          ? `（缺汇率日：${displayConv.fx_missing_dates.slice(0, 6).join('、')}）`
                          : ''}
                        {(displayConv.unverifiable_flow_dates ?? []).length > 0
                          ? `（无法核实日：${(displayConv.unverifiable_flow_dates ?? []).slice(0, 6).join('、')}）`
                          : ''}
                      </p>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* A3 Performance, Drawdown & Benchmark Section */}
            {performance && (() => {
              const riskDisplay = describeRiskMetricsDisplay(performance.risk_metrics, formatRatioPct)
              return (
                <section className="period-perf-section" aria-label="区间绩效与回撤">
                  <div className="period-breakdown-grid">
                    <div className="period-metric-tile">
                      <span>时间加权收益率 (TWR)</span>
                      <b className={pnlTone(performance.twr)}>{formatRatioPct(performance.twr)}</b>
                      <small>
                        {performance.twr_method
                          ? `${performance.twr_method} · ${performance.twr_sample_days} 天`
                          : formatPerformanceUnavailableReason(performance.twr_reason_code, REASON_LABELS)}
                      </small>
                    </div>
                    <div className="period-metric-tile">
                      <span>资金加权同区间收益 (MWR)</span>
                      <b className={pnlTone(performance.mwr_period_return)}>
                        {formatRatioPct(performance.mwr_period_return)}
                      </b>
                      <small>
                        {performance.xirr_annualized != null
                          ? `年化 XIRR ${formatRatioPct(performance.xirr_annualized)}${
                              performance.twr_mwr_diff != null
                                ? ` · 较 TWR ${formatRatioPct(performance.twr_mwr_diff)}`
                                : ''
                            }`
                          : formatPerformanceUnavailableReason(performance.mwr_reason_code, REASON_LABELS)}
                      </small>
                    </div>
                    <div className="period-metric-tile">
                      <span>最大回撤（净值口径）</span>
                      <b className={pnlTone(performance.drawdown.max_drawdown)}>
                        {performance.drawdown.available
                          ? formatRatioPct(performance.drawdown.max_drawdown, false)
                          : '—'}
                      </b>
                      <small>
                        {performance.drawdown.available
                          ? `${performance.drawdown.recovery_label || ''}${
                              performance.drawdown.dollar_impact != null && performance.drawdown.max_drawdown !== '0'
                                ? ` · 金额影响 ${signedMoney(performance.drawdown.dollar_impact, 2)}`
                                : ''
                            }`
                          : formatPerformanceUnavailableReason(performance.drawdown.reason_code, REASON_LABELS)}
                      </small>
                    </div>
                    <div className="period-metric-tile">
                      <span>波动与风险指标</span>
                      <b>{riskDisplay.headline}</b>
                      <small>
                        {riskDisplay.detail}
                        {riskDisplay.showBlockingDatesAction && (
                          <>
                            {' '}
                            <button
                              type="button"
                              className="text-button"
                              onClick={() => {
                                gapPanelRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' })
                                if (!drilldownOpen) openDrilldown('all', null)
                              }}
                            >
                              查看阻断日期
                            </button>
                          </>
                        )}
                      </small>
                    </div>
                  </div>

                {performance.twr_timing_assumption && (
                  <p className="muted" style={{ fontSize: 11.5, margin: '6px 0 0' }}>
                    {performance.twr_timing_assumption}
                    {performance.twr_mwr_note ? ` ${performance.twr_mwr_note}` : ''}
                  </p>
                )}

                {performance.benchmark && (
                  <div className="info-note" style={{ marginTop: 8 }}>
                    <b>{performance.benchmark.name}</b>（{performance.benchmark.currency} · {performance.benchmark.return_basis}）：
                    {performance.benchmark.available
                      ? `共同区间（${performance.benchmark.common_from} ~ ${performance.benchmark.common_to}）基准收益 ${formatRatioPct(performance.benchmark.benchmark_return)}${
                          performance.benchmark.portfolio_common_return != null
                            ? `，共同区间组合链乘 ${formatRatioPct(performance.benchmark.portfolio_common_return)}`
                            : ''
                        }${
                          performance.benchmark.excess_return != null
                            ? `，相对差额 ${formatRatioPct(performance.benchmark.excess_return)}`
                            : '（币种不同不直接相减）'
                        }。`
                      : `暂不可用（${formatPerformanceUnavailableReason(performance.benchmark.reason_code, REASON_LABELS)}）。`}
                    {' '}{performance.benchmark.disclosure}
                  </div>
                )}
              </section>
              )
            })()}

            {/* A3 Contribution Ranking (Asset & Market) */}
            {attribution && (attribution.by_asset.length > 0 || attribution.ranking_blocked_reason) && (
              <section className="period-contrib-section" aria-label="标的与市场贡献">
                <div className="section-heading wrap-heading">
                  <h3>标的与市场贡献（{activeCurrency}）</h3>
                  <span className={`pill ${attribution.ranking_reliable ? 'green' : 'warn'}`}>
                    {attribution.ranking_reliable ? '加总对平 · 排名可用' : '排名受限'}
                  </span>
                </div>
                {attribution.ranking_blocked_reason && (
                  <p className="muted" style={{ fontSize: 12, margin: '4px 0 8px' }}>
                    {attribution.ranking_blocked_reason}
                  </p>
                )}
                {attribution.by_asset.length > 0 && (
                  <div className="table-scroll" style={{ marginTop: 6 }}>
                    <table>
                      <thead>
                        <tr>
                          <th>标的 / 分项</th>
                          <th>市场 / 分类</th>
                          <th>区间贡献 ({activeCurrency})</th>
                          <th>证据编号</th>
                        </tr>
                      </thead>
                      <tbody>
                        {attribution.by_asset.map((it) => (
                          <tr key={it.key}>
                            <td><b>{it.label}</b></td>
                            <td className="muted">{it.market || it.kind}</td>
                            <td className={`mono ${pnlTone(it.pnl)}`}>{signedMoney(it.pnl, 2)}</td>
                            <td className="mono muted" style={{ fontSize: 11 }}>{it.evidence_id || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>
            )}

            {/* A3 Weekly/Monthly Templated Review Summary */}
            {reviewData && reviewData.conclusions.length > 0 && (
              <section className="period-summary-section" aria-label="周期复盘摘要">
                <div className="section-heading wrap-heading">
                  <h3>{reviewData.period_label}摘要</h3>
                  <small className="muted">本地模板生成 · 每条结论均绑定指标与证据编号</small>
                </div>
                <ul className="period-conclusion-list">
                  {reviewData.conclusions.map((item) => (
                    <li key={item.id}>
                      <div>
                        <b>{item.title}</b>
                        <span className="pill" style={{ marginLeft: 8 }}>{item.metric}</span>
                        <p>{item.summary}</p>
                      </div>
                      <small className="mono muted">{item.evidence_ids.slice(0, 3).join(', ')}</small>
                    </li>
                  ))}
                </ul>
                {reviewData.contemporaneous_events && reviewData.contemporaneous_events.length > 0 && (() => {
                  const contempList = reviewData.contemporaneous_events ?? []
                  const evMeta = reviewData as typeof reviewData & {
                    contemporaneous_events_total?: number
                    contemporaneous_events_has_more?: boolean
                  }
                  const totalMatched =
                    typeof evMeta.contemporaneous_events_total === 'number' &&
                    evMeta.contemporaneous_events_total > 0
                      ? evMeta.contemporaneous_events_total
                      : contempList.length
                  const hasMoreEvents = Boolean(evMeta.contemporaneous_events_has_more)
                  return (
                    <div className="contemp-events-box" role="region" aria-label="同期事件标记">
                      <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                        <strong>同期事件标记（共现不代表因果）</strong>
                        <span className={`pill ${hasMoreEvents ? 'warn' : ''}`}>
                          {hasMoreEvents
                            ? `共 ${totalMatched} 条同期事件（当前展示前 ${contempList.length} 条，尚有更多）`
                            : `共 ${totalMatched} 条同期事件`}
                        </span>
                      </div>
                      <small className="muted" style={{ display: 'block', marginTop: 4 }}>
                        {reviewData.contemporaneous_events_disclaimer ||
                          '以下事件仅按市场观察窗口与持仓敞口做同期共现标记，共现不代表因果。'}
                      </small>
                      <ul className="contemp-events-list">
                        {contempList.map((ce) => (
                          <li key={`${ce.event_id}:${ce.date_bj}`}>
                            <div className="action-group" style={{ flexWrap: 'wrap' }}>
                              <span className="mono">{ce.date_bj}</span>
                              <b>{ce.title}</b>
                              <span className="pill">{ce.status_label}</span>
                              {(ce.matched_paths ?? []).map((pl) => (
                                <span key={pl} className="pill green">{pl}</span>
                              ))}
                              {ce.known_exposure_ratio != null && (
                                <span className="pill mono">
                                  已知暴露 {(Number(ce.known_exposure_ratio) * 100).toFixed(2)}%
                                </span>
                              )}
                            </div>
                            <small className="muted">
                              {ce.observation_window_label} · {ce.holdings_basis_label} · {ce.note}
                            </small>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )
                })()}
              </section>
            )}

            {/* A4 Trade Behavior Checkup (FIFO Lot Matching & +7/+30 Replay) */}
            {behaviorQuery.error && (
              <div className="toast error" role="alert" style={{ marginTop: 10 }}>
                <span>
                  {behaviorQuery.error instanceof ApiError && behaviorQuery.error.status === 409
                    ? `${behaviorQuery.error.message} 行为体检需与最新快照一致，请刷新快照。`
                    : behaviorQuery.error instanceof Error
                      ? behaviorQuery.error.message
                      : '账单行为体检加载失败。'}
                </span>
                {behaviorQuery.error instanceof ApiError && behaviorQuery.error.status === 409 && (
                  <button
                    type="button"
                    className="secondary"
                    style={{ marginLeft: 10 }}
                    onClick={handleRefreshSnapshot}
                  >
                    刷新快照
                  </button>
                )}
              </div>
            )}

            {behaviorData && (
              <section className="period-behavior-section" aria-label="账单行为体检">
                <div className="section-heading wrap-heading">
                  <div>
                    <h3>账单行为体检（FIFO 口径）</h3>
                    <p className="muted" style={{ fontSize: 12, marginTop: 2 }}>
                      {behaviorData.cost_basis_note}
                    </p>
                  </div>
                  <div className="action-group" style={{ flexWrap: 'wrap' }}>
                    <span className="pill">已执行 {behaviorData.total_executed_trades} 笔</span>
                    <span className="pill">
                      手动 {behaviorData.manual_trade_count} / 定投 {behaviorData.dca_trade_count}
                    </span>
                    <span className="pill">FIFO 平仓 {behaviorData.closed_lot_count} 组</span>
                    {behaviorData.record_only.count > 0 && (
                      <span className="pill warn">仅记录 {behaviorData.record_only.count} 条（独立）</span>
                    )}
                  </div>
                </div>

                {behaviorData.total_executed_trades === 0 && behaviorData.record_only.count === 0 ? (
                  <p className="muted" style={{ fontSize: 12.5, margin: '8px 0 0' }}>
                    当前区间内暂无已执行的买卖成交记录。
                  </p>
                ) : (
                  <>
                    {behaviorData.fee_degraded_reason && (
                      <div className="info-note period-warning-note" role="status" style={{ marginTop: 8 }}>
                        {behaviorData.fee_degraded_reason}
                        {formatFeesByCurrency(behaviorData.fees_by_currency)
                          ? `（原费用明细：${formatFeesByCurrency(behaviorData.fees_by_currency)}）`
                          : ''}
                      </div>
                    )}

                    <div className="period-breakdown-grid" style={{ marginTop: 10 }}>
                      <div className="period-metric-tile">
                        <span>区间交易费用 ({activeCurrency})</span>
                        <b>{plainMoney(behaviorData.total_fees, 2)}</b>
                        <small>
                          {behaviorData.fee_to_profit_ratio != null
                            ? `占 FIFO 已平仓收益 ${formatRatioPct(behaviorData.fee_to_profit_ratio, false)}`
                            : behaviorData.fee_ratio_hidden_reason === 'unconverted_cross_currency_fee'
                              ? '跨币种手续费无法可靠折算，费用合计与费/盈比已降级'
                              : '已平仓收益非正或暂无平仓，隐藏占比'}
                          {formatFeesByCurrency(behaviorData.fees_by_currency) &&
                          (behaviorData.total_fees == null ||
                            Object.keys(behaviorData.fees_by_currency ?? {}).some((c) => c !== activeCurrency))
                            ? ` · 原币：${formatFeesByCurrency(behaviorData.fees_by_currency)}`
                            : ''}
                        </small>
                      </div>
                      <div className="period-metric-tile">
                        <span>FIFO 已平仓盈亏 ({activeCurrency})</span>
                        <b className={pnlTone(behaviorData.total_realized_pnl)}>
                          {signedMoney(behaviorData.total_realized_pnl, 2)}
                        </b>
                        <small>
                          {behaviorData.closed_lot_count > 0
                            ? behaviorData.fee_degraded_reason && behaviorData.total_realized_pnl == null
                              ? '受跨币种手续费影响，盈亏与胜率已降级'
                              : `盈利 ${behaviorData.win_lot_count} 组 · 亏损 ${behaviorData.loss_lot_count} 组`
                            : '暂无已平仓配对批次'}
                        </small>
                      </div>
                      <div className="period-metric-tile">
                        <span>盈利批次平均持有</span>
                        <b>{formatHoldingDays(behaviorData.avg_holding_days_win)}</b>
                        <small>全部已平仓均值 {formatHoldingDays(behaviorData.avg_holding_days_all)}</small>
                      </div>
                      <div className="period-metric-tile">
                        <span>亏损批次平均持有</span>
                        <b>{formatHoldingDays(behaviorData.avg_holding_days_loss)}</b>
                        <small>按用户+账户+标的+币种 FIFO 配对</small>
                      </div>
                    </div>

                    {renderBehaviorGroupTable(behaviorData.by_bucket, activeCurrency, '手动操作 vs 自动定投分桶')}
                    {renderBehaviorGroupTable(behaviorData.by_market, activeCurrency, '按市场分组')}
                    {renderBehaviorGroupTable(behaviorData.by_intent, activeCurrency, '按动机标签 (intent_tag) 分组')}

                    {behaviorData.replay_summaries.some((r) => r.eligible_count > 0) && (
                      <div style={{ marginTop: 12 }}>
                        <h4 className="period-subhead">买卖后 +7 / +30 有效交易日事后走势回放</h4>
                        <div className="period-replay-grid">
                          {behaviorData.replay_summaries
                            .filter((r) => r.eligible_count > 0)
                            .map((r) => (
                              <div
                                key={`${r.action}-${r.horizon_trading_days}`}
                                className="period-metric-tile"
                              >
                                <span>
                                  {r.action === 'buy' ? '买入后' : '卖出后'} +{r.horizon_trading_days} 交易日
                                </span>
                                <b className={pnlTone(r.avg_return)}>
                                  {r.evaluated_count > 0 ? formatRatioPct(r.avg_return) : '—'}
                                </b>
                                <small>
                                  已评估 {r.evaluated_count}/{r.eligible_count}
                                  {r.median_return != null ? ` · 中位 ${formatRatioPct(r.median_return)}` : ''}
                                  {r.positive_rate != null ? ` · 上涨占比 ${formatRatioPct(r.positive_rate, false)}` : ''}
                                </small>
                                <small>
                                  未到期 {r.unmatured_count} · 缺价/口径不一致 {r.missing_price_count}
                                  {r.price_basis_used.length > 0 ? ` · 口径 ${r.price_basis_used.join('/')}` : ''}
                                </small>
                              </div>
                            ))}
                        </div>
                        <p className="muted" style={{ fontSize: 11.5, margin: '6px 0 0' }}>
                          {behaviorData.hindsight_disclosure}
                        </p>
                      </div>
                    )}

                    {(behaviorData.record_only.count > 0 ||
                      behaviorData.incomplete.unmatched_sell_count > 0 ||
                      behaviorData.incomplete.partial_sell_count > 0 ||
                      behaviorData.incomplete.missing_cost_or_time_count > 0 ||
                      behaviorData.incomplete.excluded_reverted_count > 0 ||
                      behaviorData.incomplete.excluded_non_executed_count > 0 ||
                      behaviorData.incomplete.excluded_baseline_count > 0 ||
                      (behaviorData.incomplete.unconverted_fee_trade_count ?? 0) > 0 ||
                      (behaviorData.incomplete.unconverted_fee_lot_count ?? 0) > 0) && (
                      <div className="period-trade-summary-strip" style={{ marginTop: 10 }}>
                        {(behaviorData.incomplete.unconverted_fee_trade_count ?? 0) > 0 && (
                          <span>
                            未可靠折算跨币种费用成交 <b>{behaviorData.incomplete.unconverted_fee_trade_count}</b> 笔
                          </span>
                        )}
                        {(behaviorData.incomplete.unconverted_fee_lot_count ?? 0) > 0 && (
                          <span>
                            受跨币种费用影响平仓批次 <b>{behaviorData.incomplete.unconverted_fee_lot_count}</b> 组
                          </span>
                        )}
                        {behaviorData.record_only.count > 0 && (
                          <span>
                            仅记录行 <b>{behaviorData.record_only.count}</b> 条（买 {behaviorData.record_only.buy_count} / 卖 {behaviorData.record_only.sell_count}，未混入财务绩效）
                          </span>
                        )}
                        {behaviorData.incomplete.partial_sell_count > 0 && (
                          <span>部分卖出配对 <b>{behaviorData.incomplete.partial_sell_count}</b> 组</span>
                        )}
                        {behaviorData.incomplete.unmatched_sell_count > 0 && (
                          <span>
                            未配对卖出 <b>{behaviorData.incomplete.unmatched_sell_count}</b> 笔（数量 {behaviorData.incomplete.unmatched_sell_quantity}）
                          </span>
                        )}
                        {behaviorData.incomplete.missing_cost_or_time_count > 0 && (
                          <span>缺成本/时间单列 <b>{behaviorData.incomplete.missing_cost_or_time_count}</b> 笔</span>
                        )}
                        {behaviorData.incomplete.excluded_reverted_count > 0 && (
                          <span>已排除撤销 <b>{behaviorData.incomplete.excluded_reverted_count}</b> 笔</span>
                        )}
                        {behaviorData.incomplete.excluded_non_executed_count > 0 && (
                          <span>已排除未执行/在途 <b>{behaviorData.incomplete.excluded_non_executed_count}</b> 笔</span>
                        )}
                        {behaviorData.incomplete.excluded_baseline_count > 0 && (
                          <span>已排除期初/基线 <b>{behaviorData.incomplete.excluded_baseline_count}</b> 笔</span>
                        )}
                      </div>
                    )}
                  </>
                )}
              </section>
            )}

            {/* Warnings */}
            {warnings.length > 0 && (
              <div className="info-note period-warning-note" role="status">
                {warnings.join(' ')}
              </div>
            )}

            {/* Post-backfill fresh snapshot verification diff */}
            {postVerifyDiff && (
              <div className="info-note" role="status" aria-label="回填后新快照复验对比" style={{ marginTop: 10 }}>
                <b>新快照复验对比</b>（旧快照 <span className="mono">{postVerifyDiff.beforeSnapshotId}</span> → 新快照{' '}
                <span className="mono">{postVerifyDiff.afterSnapshotId}</span>）：
                已恢复 {postVerifyDiff.recoveredDates.length} 天 · 含估算 {postVerifyDiff.estimatedDates.length} 天 ·
                版本滞后 {postVerifyDiff.staleDates.length} 天 · 仍缺失 {postVerifyDiff.remainingMissingDates.length} 天 ·
                整段对平状态：{postVerifyDiff.reconciledAfter ? '已对平' : '仍未对平（不以部分合计代替整段收益）'}。
              </div>
            )}

            {/* Data Health & Todo Center (always independent of attribution availability) */}
            <DataHealthPanel
              data={dataHealthQuery.data ?? null}
              loading={dataHealthQuery.isPending}
              previewLoading={previewLoading}
              error={dataHealthQuery.error instanceof Error ? dataHealthQuery.error.message : ''}
              onViewEvidence={(targetDate) => openDrilldown('all', targetDate)}
              onSwitchToYesterday={(yesterdayBj) => {
                setGranularity('custom')
                setCustomFrom(bounds.from <= yesterdayBj ? bounds.from : yesterdayBj)
                setCustomTo(yesterdayBj)
                bumpScopeEpoch()
              }}
              onObserveMonth={(targetMonth) => {
                if (MONTH_RE.test(targetMonth)) {
                  setGranularity('month')
                  setManualMonth(targetMonth)
                  setManualWeekAnchor('')
                  bumpScopeEpoch()
                }
              }}
              onOpenMarketSettings={() => {
                if (onOpenMarketSettings) {
                  onOpenMarketSettings()
                } else {
                  onOpenManualQuote()
                }
              }}
              onRunTrialBackfill={handleRunHealthTrialBackfill}
              onOpenImports={onOpenImports}
            />

            {/* Step 08.4 Holding-Period Estimate Panel (read-only, never writes daily closes) */}
            <HoldingEstimatePanel
              data={holdingEstimateQuery.data ?? null}
              loading={holdingEstimateQuery.isPending}
              error={holdingEstimateQuery.error instanceof Error ? holdingEstimateQuery.error.message : ''}
            />

            {/* Gaps & Repair Entry Panel */}
            {hasPeriodIssues && (
              <section
                ref={gapPanelRef}
                id="period-gap-panel"
                className="period-gap-panel"
                aria-label="数据缺口与补数入口"
              >
                <div className="section-heading wrap-heading">
                  <div>
                    <h3>数据缺口与限制说明</h3>
                    <p className="muted" style={{ fontSize: 12, marginTop: 2 }}>
                      涉及币种 <b>{activeCurrency}</b>
                      {historicalGapDates.length > 0 ? ` · 历史缺口 ${historicalGapDates.length} 天` : ''}
                      {todayPendingDates.length > 0 ? ` · 今日待结算 ${todayPendingDates.length} 天` : ''}
                      {todayAnomalyDates.length > 0 ? ` · 今日异常/待核对 ${todayAnomalyDates.length} 天` : ''}
                      {missingSymbols.length > 0 ? ` · 缺价标的：${missingSymbols.join('、')}` : ''}
                      {activeEnvelope.quality.stale ? ' · 账本或计算版本滞后，旧摘要已作废' : ''}
                    </p>
                  </div>
                  <div className="action-group" style={{ flexWrap: 'wrap' }}>
                    <button
                      type="button"
                      className="secondary"
                      disabled={diagnosisLoading}
                      onClick={() => void handleDiagnoseGaps()}
                    >
                      {diagnosisLoading ? '本地盘点中…' : '诊断缺口'}
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      disabled={previewLoading}
                      onClick={() => void handlePreviewBackfill()}
                    >
                      {previewLoading ? '本地试算中…' : '试算日线回填'}
                    </button>
                    <button type="button" className="secondary" onClick={onOpenCalendar}>
                      前往收益日历重算
                    </button>
                    <button type="button" className="secondary" onClick={onOpenImports}>
                      导入/核对账单
                    </button>
                    <button type="button" className="secondary" onClick={onOpenManualQuote}>
                      手工补价
                    </button>
                  </div>
                </div>

                {/* Backfill Scope & Policy Controls (modifying any option clears prior trial confirmation) */}
                <div
                  className="period-backfill-controls"
                  aria-label="日线回填参数配置"
                  style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center', marginTop: 10, fontSize: 12.5 }}
                >
                  <label className="pnl-cal-select-label">
                    回填起
                    <input
                      type="date"
                      aria-label="回填开始日期"
                      value={backfillFrom}
                      min={bounds.from}
                      max={effectiveTodayBj}
                      onChange={(e) => updateBackfillOption({ backfillFrom: e.target.value })}
                    />
                  </label>
                  <label className="pnl-cal-select-label">
                    回填止（默认截至昨日）
                    <input
                      type="date"
                      aria-label="回填结束日期"
                      value={backfillTo}
                      min={bounds.from}
                      max={effectiveTodayBj}
                      onChange={(e) => updateBackfillOption({ backfillTo: e.target.value })}
                    />
                  </label>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <input
                      type="checkbox"
                      checked={fetchPricesOpt}
                      onChange={(e) => updateBackfillOption({ fetchPrices: e.target.checked })}
                    />
                    <span>允许联网补拉缺失日线（fetch_prices）</span>
                  </label>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <input
                      type="checkbox"
                      checked={allowOverwriteInvalidatedFine}
                      onChange={(e) =>
                        updateBackfillOption({ allowOverwriteInvalidatedFine: e.target.checked })
                      }
                    />
                    <span>允许覆盖已失效精细日结（默认关闭）</span>
                  </label>
                </div>

                {backfillError && (
                  <p className="muted" role="alert" style={{ fontSize: 12, margin: '8px 0 0', color: '#b91c1c' }}>
                    {backfillError}
                  </p>
                )}

                {backfillDiagnosis && (
                  <div className="period-backfill-preview" aria-label="本地缺口诊断结果" style={{ marginTop: 10 }}>
                    <div className="action-group" style={{ flexWrap: 'wrap' }}>
                      <span className="pill">本地只读盘点（未重放/未联网）</span>
                      {backfillDiagnosis.first_verifiable_date && (
                        <span className="pill">首个可核验日 {backfillDiagnosis.first_verifiable_date}</span>
                      )}
                      <span className="pill">缺失 {backfillDiagnosis.counts.missing} 天</span>
                      <span className="pill">滞后 {backfillDiagnosis.counts.stale} 天</span>
                      <span className="pill">冲突 {backfillDiagnosis.counts.conflict} 天</span>
                      <span className="pill">无期初依据 {backfillDiagnosis.counts.unrecoverable_days} 天</span>
                      {backfillDiagnosis.backfillable_from && backfillDiagnosis.backfillable_to && (
                        <span className="pill green">
                          建议可补范围 {backfillDiagnosis.backfillable_from} ~ {backfillDiagnosis.backfillable_to}（
                          {backfillDiagnosis.backfillable_days} 天）
                        </span>
                      )}
                    </div>
                    {(backfillDiagnosis.checklist_items ?? []).length > 0 && (
                      <ul className="muted" style={{ fontSize: 12, margin: '6px 0 0', paddingLeft: 18 }}>
                        {(backfillDiagnosis.checklist_items ?? []).map((item) => (
                          <li key={item}>{item}</li>
                        ))}
                      </ul>
                    )}
                    {(backfillDiagnosis.draft_clues ?? []).length > 0 && (
                      <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
                        待核对导入草稿线索（仅供参考，不代表其直接导致当前缺口）：
                        {(backfillDiagnosis.draft_clues ?? [])
                          .slice(0, 5)
                          .map((c) => `${c.filename || c.source_id}（${c.status}）`)
                          .join('、')}
                      </p>
                    )}
                  </div>
                )}

                {backfillPreview && (
                  <div
                    className="period-backfill-preview"
                    aria-label="日线回填试算预览"
                    style={{ maxWidth: '100%', boxSizing: 'border-box', overflowWrap: 'anywhere', wordBreak: 'break-word' }}
                  >
                    <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                      <div className="action-group" style={{ flexWrap: 'wrap' }}>
                        <span className="pill">只读试算（尚未写入）</span>
                        <span className="pill">范围 {backfillPreview.from} ~ {backfillPreview.to}</span>
                        <span className="pill">受影响 {backfillPreview.affected_days} 天</span>
                        <span className="pill">缺失 {backfillPreview.counts.missing} 天</span>
                        <span className="pill">滞后 {backfillPreview.counts.stale} 天</span>
                        <span className="pill green">受保护精细日结 {backfillPreview.counts.existing_fine} 天</span>
                        <span className="pill">
                          {backfillPreview.fetch_prices ? '执行时允许联网补价' : '仅用本地缓存价格'}
                        </span>
                        {backfillPreview.allow_overwrite_invalidated_fine && (
                          <span className="pill warn">已勾选覆盖失效精细日结</span>
                        )}
                        {backfillPreview.trial_summary && (
                          <span className="pill">
                            试算可成单 {backfillPreview.trial_summary.final_days}/{backfillPreview.trial_summary.computed_days} 天
                          </span>
                        )}
                      </div>
                      <button
                        type="button"
                        className="primary"
                        disabled={
                          enqueueLoading ||
                          backfillPreview.affected_days === 0 ||
                          !isTrialConfirmedForCurrentOptions
                        }
                        onClick={() => void handleStartBackfill()}
                      >
                        {enqueueLoading ? '提交任务中…' : '确认启动日线回填'}
                      </button>
                    </div>
                    <p
                      className="muted mono"
                      style={{ fontSize: 11.5, margin: '6px 0 0', overflowWrap: 'anywhere', wordBreak: 'break-word' }}
                    >
                      试算绑定版本：{backfillPreview.input_version} · 证据 {backfillPreview.target_evidence_version}
                      {backfillPreview.mapping_digest ? ` · 映射 ${backfillPreview.mapping_digest}` : ''}
                      {hasInvalidatedFineCandidates && !backfillPreview.allow_overwrite_invalidated_fine
                        ? '（未勾选覆盖失效精细日结，将保留原精细日结）'
                        : ''}
                    </p>
                    {(backfillPreview.symbol_diagnostics ?? []).length > 0 && (
                      <div style={{ marginTop: 8, maxWidth: '100%' }} aria-label="试算逐标的行情映射诊断">
                        <small className="muted">逐标的行情代码映射：</small>
                        <div className="action-group" style={{ flexWrap: 'wrap', gap: 6, marginTop: 4, maxWidth: '100%' }}>
                          {(backfillPreview.symbol_diagnostics ?? []).map((sd, idx) => (
                            <span
                              key={`${sd.market}-${sd.symbol}-${sd.provider_symbol || idx}`}
                              className={`pill ${sd.status === 'missing_mapping' ? 'warn' : 'green'}`}
                              style={{ whiteSpace: 'normal', overflowWrap: 'anywhere', wordBreak: 'break-word', maxWidth: '100%' }}
                              title={
                                (sd.account_names ?? []).length > 0
                                  ? `涉及账户：${(sd.account_names ?? []).join('、')}`
                                  : undefined
                              }
                            >
                              {sd.symbol}
                              {sd.provider_symbol && sd.provider_symbol !== sd.symbol ? ` → ${sd.provider_symbol}` : ''}
                              {`（${formatMappingStatusLabel(sd.mapping_status)}）`}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}
                    {(backfillPreview.action_items ?? []).length > 0 && (
                      <ul className="muted" style={{ fontSize: 12, margin: '6px 0 0', paddingLeft: 18 }}>
                        {(backfillPreview.action_items ?? []).map((ai, idx) => (
                          <li key={`${ai.issue_type}-${ai.date_from || idx}-${idx}`}>
                            <b>{ai.title}</b>
                            {ai.date_from && ai.date_to
                              ? `（${ai.date_from === ai.date_to ? ai.date_from : `${ai.date_from} ~ ${ai.date_to}`}，${ai.day_count} 天）`
                              : ''}
                            {(ai.symbols ?? []).length > 0 ? `：${(ai.symbols ?? []).join('、')}` : ''}
                            {ai.action_kind === 'open_market_settings' && (
                              <button
                                type="button"
                                className="text-button"
                                style={{ marginLeft: 8, fontSize: 12 }}
                                onClick={() => (onOpenMarketSettings ? onOpenMarketSettings() : onOpenManualQuote())}
                              >
                                {ai.action_label} →
                              </button>
                            )}
                          </li>
                        ))}
                      </ul>
                    )}
                    {backfillPreview.unrecoverable_openings.length > 0 && (
                      <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
                        不可恢复期初：{backfillPreview.unrecoverable_openings.map((u) => u.message || u.code).join('；')}
                      </p>
                    )}
                    {(backfillPreview.trial_problem_days ?? []).length > 0 && (
                      <div style={{ marginTop: 6, fontSize: 12 }} className="muted">
                        试算问题日（共 {backfillPreview.trial_problem_days_total ?? 0} 天
                        {backfillPreview.trial_problem_days_truncated
                          ? `，仅展示前 ${(backfillPreview.trial_problem_days ?? []).length} 天，其余已截断`
                          : ''}
                        ）：
                        {(backfillPreview.trial_problem_days ?? [])
                          .slice(0, 8)
                          .map(
                            (p) =>
                              `${p.date}（${p.issue_type}${
                                p.missing_symbols && p.missing_symbols.length > 0
                                  ? `：${p.missing_symbols.join('/')}`
                                  : ''
                              }）`,
                          )
                          .join('、')}
                      </div>
                    )}
                    {backfillPreview.overlap_diffs.length > 0 && (
                      <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
                        重叠区差异（{backfillPreview.overlap_diffs.length} 天）：
                        {backfillPreview.overlap_diffs
                          .slice(0, 5)
                          .map((d) => `${d.date}（${d.reasons.join('/')}）`)
                          .join('、')}
                      </p>
                    )}
                  </div>
                )}

                {backfillJob && (
                  <div className="period-backfill-job" role="status">
                    <div>
                      <span>
                        日线回填任务 <code className="mono">{backfillJob.id.slice(0, 8)}</code> · 状态{' '}
                        <b>{JOB_STATUS_LABELS[backfillJob.status] || backfillJob.status}</b>
                        {backfillJob.cursor?.chunks_done != null &&
                          ` · 分片 ${String(backfillJob.cursor.chunks_done)}/${String(backfillJob.cursor.total_chunks ?? 1)}`}
                        {Number(backfillJob.result_summary?.needs_explicit_recalc || 0) > 0 &&
                          ` · 保留未授权覆盖的失效精细日结 ${String(backfillJob.result_summary.needs_explicit_recalc)} 天`}
                      </span>
                      {['failed', 'partial'].includes(backfillJob.status) && backfillJob.error_message && (
                        <p className="muted" style={{ fontSize: 12, margin: '4px 0 0', color: '#b91c1c' }}>
                          {backfillJob.error_message}
                        </p>
                      )}
                      {(() => {
                        const jobSymReports = extractJobSymbolReports(
                          backfillJob.result_summary as Record<string, unknown> | undefined,
                        )
                        if (jobSymReports.length === 0) return null
                        return (
                          <div style={{ marginTop: 6 }} aria-label="回填逐标的结果">
                            <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
                              {jobSymReports.map((sr, idx) => (
                                <span
                                  key={`${sr.market}-${sr.symbol}-${idx}`}
                                  className={`pill ${sr.status === 'ok' ? 'green' : 'warn'}`}
                                  title={sr.error || undefined}
                                >
                                  {sr.symbol}
                                  {sr.provider_symbol && sr.provider_symbol !== sr.symbol ? ` → ${sr.provider_symbol}` : ''}
                                  ：{formatJobSymbolStatusLabel(sr.status)}
                                  {sr.bars_fetched > 0 ? `（+${sr.bars_fetched} 条）` : ''}
                                </span>
                              ))}
                            </div>
                          </div>
                        )
                      })()}
                    </div>
                    {['succeeded', 'partial'].includes(backfillJob.status) && (
                      <button type="button" className="text-button" onClick={handleRefreshSnapshot}>
                        刷新快照查看复验对比 →
                      </button>
                    )}
                  </div>
                )}

                {missingDates.length > 0 && (
                  <p className="muted" style={{ fontSize: 12, margin: '8px 0 0' }}>
                    缺失日期：{missingDates.slice(0, 15).join('、')}
                    {missingDates.length > 15 ? ` 等共 ${missingDates.length} 天` : ''}
                  </p>
                )}

                {gaps.length > 0 && (
                  <div className="table-scroll" style={{ marginTop: 10 }}>
                    <table>
                      <thead>
                        <tr>
                          <th>日期</th>
                          <th>阶段 / 结算状态</th>
                          <th>状态</th>
                          <th>缺价标的</th>
                          <th>原因与依据</th>
                        </tr>
                      </thead>
                      <tbody>
                        {gaps.slice(0, 12).map((g) => (
                          <tr key={g.date}>
                            <td className="mono">{g.date}</td>
                            <td>
                              <span>{DAY_PHASE_LABELS[g.day_phase || 'historical'] || g.day_phase}</span>
                              {g.settlement_state && (
                                <small className="muted">
                                  {' · '}
                                  {SETTLEMENT_STATE_LABELS[g.settlement_state] || g.settlement_state}
                                </small>
                              )}
                            </td>
                            <td>{g.status}</td>
                            <td className="mono">
                              {g.missing_symbols && g.missing_symbols.length > 0
                                ? g.missing_symbols.join('、')
                                : '—'}
                            </td>
                            <td className="muted">
                              {g.reasons.map((r) => REASON_LABELS[r] || r).join('；')}
                              {(g.evidence_codes ?? []).length > 0 && (
                                <div>
                                  <small className="muted">
                                    依据：{(g.evidence_codes ?? []).map(formatEvidenceCode).join('；')}
                                  </small>
                                </div>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>
            )}

            {/* Drill-down Toggle & Panel */}
            <div className="period-drilldown-bar">
              <button
                type="button"
                className="text-button"
                onClick={() => openDrilldown('net_pnl', null)}
              >
                {drilldownOpen ? '收起证据下钻' : '展开净损益与交易证据下钻'}
              </button>
              {drilldownOpen && selectedDate && (
                <button
                  type="button"
                  className="text-button"
                  onClick={() => updateDrilldown({ targetDate: null })}
                >
                  清除单日筛选（{selectedDate}）
                </button>
              )}
            </div>

            {drilldownOpen && (
              <section className="period-drilldown-panel" aria-label="净损益与交易证据下钻">
                <div className="section-heading wrap-heading">
                  <div>
                    <h3>
                      证据下钻 · {METRIC_LABELS[selectedMetric]}
                      {selectedDate ? `（${selectedDate}）` : `（${bounds.from} ~ ${bounds.to}）`}
                    </h3>
                    <p className="muted" style={{ fontSize: 12, marginTop: 2 }}>
                      与上方对账绑定同一只读快照 <span className="mono">{snapshotId}</span>，不触发写入或外网请求。
                    </p>
                  </div>
                  <div className="action-group" style={{ flexWrap: 'wrap' }}>
                    {(
                      ['net_pnl', 'trade_fees', 'dividends', 'withholding_tax', 'net_flow', 'all'] as EvidenceMetric[]
                    ).map((m) => (
                      <button
                        key={m}
                        type="button"
                        className={`preset-btn ${selectedMetric === m ? 'active' : ''}`}
                        onClick={() => updateDrilldown({ metric: m, page: 1 })}
                      >
                        {METRIC_LABELS[m]}
                      </button>
                    ))}
                  </div>
                </div>

                {evidenceQuery.isPending && (
                  <div className="loading" style={{ marginTop: 10 }}>
                    正在加载只读对账明细与交易流水证据…
                  </div>
                )}

                {evidenceQuery.error && (
                  <div className="toast error" role="alert" style={{ marginTop: 10 }}>
                    <span>
                      {evidenceQuery.error instanceof ApiError && evidenceQuery.error.status === 409
                        ? `${evidenceQuery.error.message} 证据下钻需与最新快照一致，请刷新快照。`
                        : evidenceQuery.error instanceof Error
                          ? evidenceQuery.error.message
                          : '证据下钻加载失败。'}
                    </span>
                    {evidenceQuery.error instanceof ApiError && evidenceQuery.error.status === 409 && (
                      <button
                        type="button"
                        className="secondary"
                        style={{ marginLeft: 10 }}
                        onClick={handleRefreshSnapshot}
                      >
                        刷新快照
                      </button>
                    )}
                  </div>
                )}

                {evData && (
                  <div className="period-evidence-blocks">
                    {evData.trade_summary && (
                      <div className="period-trade-summary-strip">
                        <span>区间匹配流水 <b>{evData.trade_summary.count}</b> 条</span>
                        <span>买入 <b>{plainMoney(evData.trade_summary.buy_amount, 2)}</b></span>
                        <span>卖出 <b>{plainMoney(evData.trade_summary.sell_amount, 2)}</b></span>
                        <span>交易费用 <b>{plainMoney(evData.trade_summary.fee_sum, 2)}</b></span>
                        <span>分红 <b>{plainMoney(evData.trade_summary.dividend_sum, 2)}</b></span>
                        <span>独立费用 <b>{plainMoney(evData.trade_summary.standalone_fee_sum, 2)}</b></span>
                        <span>其中预扣税 <b>{plainMoney(evData.trade_summary.withholding_tax_sum, 2)}</b></span>
                        {evData.trade_summary.reverted_count > 0 && (
                          <span className="pill warn">含已撤销 {evData.trade_summary.reverted_count} 条</span>
                        )}
                      </div>
                    )}

                    <div>
                      <h4 className="period-subhead">交易流水证据（{evData.total_trades} 条）</h4>
                      {evData.trades.length > 0 ? (
                        <div className="table-scroll">
                          <table>
                            <thead>
                              <tr>
                                <th>北京日期</th>
                                <th>类型</th>
                                <th>标的 / 关联标的</th>
                                <th>数量 / 金额 ({activeCurrency})</th>
                                <th>费用</th>
                                <th>状态与来源</th>
                                <th>定位</th>
                              </tr>
                            </thead>
                            <tbody>
                              {evData.trades.map((t) => (
                                <tr key={t.id}>
                                  <td className="mono">{t.occurred_date_bj || t.occurred_at.slice(0, 10)}</td>
                                  <td>
                                    <b>{ACTION_LABELS[t.action] || t.action}</b>
                                    {t.sub_kind && <small className="muted"> · {t.sub_kind}</small>}
                                  </td>
                                  <td>
                                    <span className="mono">{t.symbol}</span>
                                    {t.related_symbol && t.related_symbol !== t.symbol && (
                                      <small className="muted">（关联 {t.related_symbol}）</small>
                                    )}
                                  </td>
                                  <td className="mono">
                                    {t.action === 'dividend' || t.action === 'fee'
                                      ? plainMoney(t.quantity, 4)
                                      : `${plainMoney(t.quantity, 4)} @ ${plainMoney(t.price, 4)} = ${plainMoney(t.amount, 2)}`}
                                  </td>
                                  <td className="mono">
                                    {Number(t.fee) > 0 ? `${plainMoney(t.fee, 4)} ${t.fee_currency || t.currency}` : '—'}
                                  </td>
                                  <td>
                                    <span className={`pill ${t.is_reverted ? 'warn' : ''}`}>
                                      {STATUS_TRADE_LABELS[t.status] || t.status}
                                    </span>{' '}
                                    <small className="muted">{t.source_label}</small>
                                  </td>
                                  <td>
                                    {(t.batch_id || t.source_id) ? (
                                      <button
                                        type="button"
                                        className="text-button"
                                        onClick={() =>
                                          onOpenTradeFilter({
                                            batch_id: t.batch_id || undefined,
                                            source_id: t.source_id || undefined,
                                          })
                                        }
                                      >
                                        查原流水 ↗
                                      </button>
                                    ) : (
                                      <span className="muted">—</span>
                                    )}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      ) : (
                        <p className="muted" style={{ fontSize: 13 }}>
                          当前筛选条件下暂无已入账交易流水（纯手填历史或无变动日无流水记录）。
                        </p>
                      )}
                      {(evidencePage > 1 || evData.has_more) && (
                        <div className="action-group" style={{ marginTop: 8 }}>
                          <button
                            type="button"
                            className="secondary"
                            disabled={evidencePage <= 1}
                            onClick={() => updateDrilldown({ page: Math.max(1, evidencePage - 1) })}
                          >
                            上一页
                          </button>
                          <span className="muted" style={{ fontSize: 12 }}>
                            第 {evidencePage} 页
                          </span>
                          <button
                            type="button"
                            className="secondary"
                            disabled={!evData.has_more}
                            onClick={() => updateDrilldown({ page: evidencePage + 1 })}
                          >
                            下一页
                          </button>
                        </div>
                      )}
                    </div>

                    <div>
                      <h4 className="period-subhead">
                        逐日对账明细（展示变动/异常日，共 {interestingDays.length} 条）
                      </h4>
                      <div className="table-scroll">
                        <table>
                          <thead>
                            <tr>
                              <th>日期</th>
                              <th>期初</th>
                              <th>外部净流</th>
                              <th>净损益</th>
                              <th>期末</th>
                              <th>分红 / 佣金 / 预扣税</th>
                              <th>状态</th>
                            </tr>
                          </thead>
                          <tbody>
                            {interestingDays.map((day) => (
                              <tr key={day.date}>
                                <td className="mono">
                                  <button
                                    type="button"
                                    className="text-button mono"
                                    onClick={() => updateDrilldown({ targetDate: day.date, page: 1 })}
                                  >
                                    {day.date}
                                  </button>
                                </td>
                                <td className="mono">{plainMoney(day.opening_total, 2)}</td>
                                <td className="mono">{signedMoney(day.net_flow, 2)}</td>
                                <td className={`mono ${pnlTone(day.net_pnl)}`}>{signedMoney(day.net_pnl, 2)}</td>
                                <td className="mono">{plainMoney(day.closing_total, 2)}</td>
                                <td className="mono">
                                  {plainMoney(day.dividends, 2)} / {plainMoney(day.trade_fees, 2)} /{' '}
                                  {plainMoney(day.withholding_tax, 2)}
                                </td>
                                <td>
                                  {day.reasons.length > 0
                                    ? day.reasons.map((r) => REASON_LABELS[r] || r).join('；')
                                    : day.status}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  </div>
                )}
              </section>
            )}
          </div>
        )}
      </section>

      <MonthlyHighlightsCard
        ownerKey={ownerKey}
        dateFrom={bounds.from}
        dateTo={bounds.to}
        currency={activeCurrency}
        focusGroupId={focusGroupId}
        focusBatchId={focusBatchId}
        snapshotId={snapshotId}
        refreshNonce={refreshNonce}
        enabled={scopesQuery.isFetched && isRangeValid}
        onOpenDateEvidence={(isoDate) => openDrilldown('all', isoDate)}
        onOpenTradeFilter={onOpenTradeFilter}
        onOpenSymbol={(sym) => onOpenPositions?.(sym)}
        onOpenNews={onOpenNews}
      />
    </div>
  )
}
