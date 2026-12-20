import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AreaSeries,
  ColorType,
  CrosshairMode,
  LineSeries,
  LineStyle,
  createChart,
  type AreaData,
  type IChartApi,
  type ISeriesApi,
  type LineData,
  type LogicalRange,
  type UTCTimestamp,
} from 'lightweight-charts'
import { ChartAttribution } from './ChartAttribution'
import { api, parseApiError } from './api'
import { formatDateTime, formatFlexibleNumber, formatSigned } from './holdings'
import {
  PROGRAMMATIC_VIEWPORT_SUPPRESS_MS,
  applyViewportToTimeScale,
  buildChartRenderSignature,
  buildSubScopeKey,
  buildViewportContextKey,
  isGenuineUserViewportChange,
  mergeIncrementalLivePoints,
  normalizeAssetKeyList,
  normalizeSavedTimeRange,
  shouldIgnoreStaleSnapshot,
  type SavedChartViewport,
} from './liveChartViewport'
import { resolveAssetDisplay, type ResearchProfile } from './researchProfiles'

export type LivePoint = {
  seq: number
  ts: number
  t: string
  net_pnl: string
  total_assets: string | null
  covered_total_assets?: string | null
  net_pnl_no_fund_est: string
  total_assets_no_fund_est: string | null
  cn_fund: string
  equity: string
  crypto: string
  fx: string
  net_flow: string
  backfilled: boolean
  gap_before?: boolean
  gap_from_ts?: number | null
  gap_duration_sec?: number | null
  gap_active_sec?: number | null
  is_partial?: boolean
  marker: { kind: string; label: string; detail?: string; t?: string } | null
  fx_as_of_date?: string | null
}

export type LiveGapSegment = {
  from_ts: number
  to_ts: number
  from_t: string
  to_t: string
  duration_sec: number
  active_sec: number
  reason?: string
}

export type FeederErrorReviewItem = {
  asset_key: string
  fund_code: string
  symbol: string
  eligible: boolean
  status: 'ready' | 'insufficient_samples' | 'no_proxy'
  proxy_symbol: string | null
  model_ratio: string | null
  auto_tuned: boolean
  sample_count: number
  live_sample_count: number
  backtest_sample_count: number
  source_mode: 'live_only' | 'backtest_only' | 'mixed' | 'none'
  source_label: string
  mean_abs_error_pp: string | null
  mean_signed_error_pp: string | null
  bias_direction: 'over' | 'under' | 'neutral' | 'none'
  bias_label: string
  max_abs_error_pp: string | null
  max_abs_error_date: string | null
  max_error_signed_pp: string | null
  raw_mean_abs_error_pp: string | null
  raw_mean_signed_error_pp: string | null
  raw_max_abs_error_pp: string | null
  raw_max_abs_error_date: string | null
  ex_div_sample_count: number
  ex_div_mae_delta_pp: string | null
  skipped_conflict_count: number
  reason: string | null
}

export type FeederErrorReview = {
  window_days: number
  as_of_date: string
  unit: string
  unit_label: string
  auto_tuned: boolean
  note: string
  items: FeederErrorReviewItem[]
  updated_at: string | null
}

export type LiveFundDetail = {
  asset_key: string
  fund_code: string
  symbol: string
  currency: string
  display_currency: string
  valuation_tier: 'feeder_estimate' | 'carry_nav' | 'official_nav' | 'unvalued'
  valuation_label: string
  proxy_symbol: string | null
  proxy_label: string | null
  proxy_ratio: string | null
  proxy_source: string | null
  proxy_last_time: string | null
  quote_time?: string | null
  sampled_at?: string | null
  quote_state?: 'live' | 'delayed_frozen' | 'closed' | 'official_nav' | 'carry_nav' | 'unvalued'
  quote_state_label?: string | null
  quote_lag_sec?: number | null
  delay_frozen?: boolean
  proxy_return_pct: string | null
  ex_div_amount: string | null
  ex_div_source: string | null
  ex_div_evidence_url: string | null
  quantity: string | null
  quantity_basis: string
  official_nav_date: string | null
  ref_nav: string | null
  current_nav: string | null
  market_value: string | null
  market_value_display: string | null
  pnl: string | null
  pnl_display: string | null
  settlement_delta: string | null
  est_pnl_before_settle: string | null
  basis_text: string
  warning: string | null
}

export type LiveSelectableAsset = {
  asset_key: string
  symbol: string
  currency: string
  market: string
  asset_type: string
  category: string
  valuation_tier: string
  valuation_label: string
  is_unvalued: boolean
  unvalued_reason: string | null
  sampled: boolean
  market_value: string | null
  market_value_display: string | null
  pnl_display: string | null
  latest_quote_at: string | null
  has_intraday_series: boolean
}

export type LiveSubportfolioAssetRow = {
  asset_key: string
  symbol: string
  currency: string
  display_currency: string
  market: string
  asset_type: string
  category: string
  valuation_tier: string
  valuation_label: string
  is_unvalued: boolean
  unvalued_reason: string | null
  market_value: string | null
  market_value_display: string | null
  opening_value_display: string | null
  pnl: string | null
  pnl_display: string | null
  total_pnl_display: string | null
  fx_pnl_display: string | null
  net_capital_flow_display: string | null
  weight_pct: string | null
  latest_quote_at: string | null
  warning: string | null
}

export type CalendarCoverageAlert = {
  calendar: string
  markets: string[]
  coverage_end: string
  xcals_coverage_end?: string
  has_official_supplement?: boolean
  official_url?: string | null
  days_remaining: number
  tier: 'maintenance' | 'reminder' | 'urgent' | 'expired' | '90d' | '30d' | 'calendar_error'
  severity: 'info' | 'warning' | 'urgent' | 'critical'
  title?: string
  collapsible?: boolean
  degraded: boolean
  settlement_allowed: boolean
  message: string
}

export function CalendarAlertBanner({
  alerts,
  degraded,
  onChecked,
  marginTop = 6,
}: {
  alerts: CalendarCoverageAlert[]
  degraded?: boolean
  onChecked?: () => void
  marginTop?: number
}) {
  const [detailsOpen, setDetailsOpen] = useState(false)
  const [collapsedReminder, setCollapsedReminder] = useState(false)
  const [checking, setChecking] = useState(false)
  const [checkMsg, setCheckMsg] = useState('')

  if (!alerts.length) return null
  const isCritical = Boolean(degraded || alerts.some((a) => a.severity === 'critical'))
  const isUrgent = alerts.some((a) => a.severity === 'urgent')
  const isInfoOnly = alerts.every((a) => a.severity === 'info')
  const allCollapsible = alerts.every((a) => a.collapsible || a.tier === 'reminder' || a.tier === 'maintenance' || a.tier === '90d')
  const primary = alerts[0]

  const handleCheck = async () => {
    setChecking(true)
    setCheckMsg('')
    try {
      const res = await api<{ status: string; message: string; extended_calendars?: string[] }>(
        '/api/portfolio/calendar-status/check',
        { method: 'POST' },
      )
      setCheckMsg(res.message || '已完成日历检查。')
      if (res.extended_calendars && res.extended_calendars.length > 0 && onChecked) {
        onChecked()
      }
    } catch (err) {
      setCheckMsg(parseApiError(err).message)
    } finally {
      setChecking(false)
    }
  }

  const clsName = isCritical || isUrgent ? 'live-stale-warn' : isInfoOnly ? 'info-note' : 'live-cal-reminder'
  const icon = isCritical ? '🚨 ' : isUrgent ? '⚠ ' : isInfoOnly ? 'ℹ ' : '📅 '
  const heading = primary.title || (isCritical ? '沪深交易日历暂未确认' : '沪深交易日历即将到期')

  return (
    <div className={clsName} role="status" style={{ marginTop }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
        <div style={{ fontWeight: 600 }}>
          {icon}
          {heading}
          {collapsedReminder && allCollapsible ? (
            <span className="muted" style={{ fontWeight: 400, marginLeft: 8, fontSize: 12 }}>
              覆盖至 {primary.coverage_end}
            </span>
          ) : null}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
          <button
            type="button"
            className="btn ghost xs"
            disabled={checking}
            onClick={() => { void handleCheck() }}
          >
            {checking ? '检查中…' : '检查更新'}
          </button>
          <button
            type="button"
            className="btn ghost xs"
            onClick={() => setDetailsOpen((v) => !v)}
          >
            {detailsOpen ? '收起详情' : '查看详情'}
          </button>
          {allCollapsible && !isCritical && !isUrgent && (
            <button
              type="button"
              className="btn ghost xs"
              onClick={() => setCollapsedReminder((v) => !v)}
            >
              {collapsedReminder ? '展开' : '折叠'}
            </button>
          )}
        </div>
      </div>
      {!(collapsedReminder && allCollapsible) && (
        <div style={{ marginTop: 4 }}>
          {alerts.map((a, i) => (
            <div key={`${a.calendar}-${a.tier}-${i}`} style={{ fontSize: 12.5, lineHeight: 1.5 }}>
              {a.message}
            </div>
          ))}
        </div>
      )}
      {checkMsg && (
        <div className="muted" style={{ marginTop: 4, fontSize: 12 }}>
          检查结果：{checkMsg}
        </div>
      )}
      {detailsOpen && (
        <div className="muted" style={{ marginTop: 6, fontSize: 12, lineHeight: 1.55 }}>
          {alerts.map((a, i) => (
            <div key={`detail-${a.calendar}-${i}`}>
              日历 {a.calendar} · 当前覆盖至 {a.coverage_end || '未知'}
              {a.xcals_coverage_end ? `（exchange_calendars: ${a.xcals_coverage_end}）` : ''}
              {` · 剩余 ${a.days_remaining} 天 · ${a.settlement_allowed ? '当前可正常正式结算' : '正式结算暂缓（降级估值）'}`}
              {a.has_official_supplement ? ' · 已加载官方本地补充' : ' · 未加载官方补充'}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

export type LiveSubportfolioPayload = {
  date: string
  is_today: boolean
  display_currency: string
  owner_fingerprint?: string
  mode: string
  available_modes: string[]
  seq: number
  curve_version?: number
  status: string
  status_label: string
  is_complete_selection: boolean
  selected_keys: string[]
  selected_count: number
  available_count: number
  available_assets: LiveSelectableAsset[]
  invalid_selections: { asset_key: string; symbol: string; reason: string }[]
  has_invalid_selection: boolean
  scope: {
    kind: string
    includes_cash: boolean
    includes_in_transit: boolean
    weight_split: boolean
    label: string
  }
  total_market_value: string | null
  total_market_value_no_fund_est: string | null
  opening_market_value: string | null
  net_pnl: string | null
  net_pnl_no_fund_est: string | null
  price_pnl: string | null
  fx_pnl: string | null
  net_capital_flow: string | null
  covered_market_value: string | null
  covered_net_pnl: string | null
  covered_price_pnl: string | null
  breakdown: {
    cn_fund: string
    equity: string
    crypto: string
    fx: string
  }
  selected_assets: LiveSubportfolioAssetRow[]
  fund_details: LiveFundDetail[]
  unvalued_items: { asset_key: string; symbol: string; currency: string; known_value: string | null; reason: string }[]
  missing_fx_currencies: string[]
  points: LivePoint[]
  data_quality: {
    latest_quote_at: string | null
    sampled_at?: string | null
    fx_open_date: string | null
    fx_close_date: string | null
    fx_is_estimated: boolean
    flow_fx_estimated?: boolean
    stale_warnings: string[]
    backfilled_count?: number
    gap_segments?: LiveGapSegment[]
    has_feeder_funds?: boolean
    has_intraday_series?: boolean
    calendar_degraded?: boolean
    settlement_allowed?: boolean
    calendar_alerts?: CalendarCoverageAlert[]
  }
  updated_at: string | null
}

export type LivePortfolioPayload = {
  date: string
  is_today: boolean
  display_currency: string
  owner_fingerprint?: string
  mode: string
  available_modes: string[]
  seq: number
  curve_version?: number
  coverage_sig?: string | null
  replace_points?: boolean
  status: string
  status_label: string
  is_complete_portfolio?: boolean
  net_pnl: string | null
  net_pnl_no_fund_est: string | null
  total_assets: string | null
  total_assets_no_fund_est: string | null
  opening_total: string | null
  net_flow: string | null
  covered_net_pnl?: string | null
  covered_total_assets?: string | null
  covered_price_pnl?: string | null
  breakdown: {
    cn_fund: string
    equity: string
    crypto: string
    fx: string
  }
  fund_summary: {
    total_count: number
    feeder_estimate_count: number
    awaiting_nav_count: number
    carry_closed_count?: number
    carry_waiting_count?: number
    official_nav_count: number
    cn_fund_pnl: string
  }
  fund_details: LiveFundDetail[]
  available_assets?: LiveSelectableAsset[]
  feeder_error_review?: FeederErrorReview | null
  coverage: {
    market_quote_pct: string
    feeder_estimate_pct: string
    carry_nav_pct: string
    cash_pct: string
    in_transit_pct?: string
    unvalued_count: number
    unvalued_items: { asset_key: string; symbol: string; currency: string; known_value: string | null; reason: string }[]
  }
  pending_verification_count?: number
  pending_verification?: { id?: string; kind?: string; symbol?: string; currency?: string; reason: string }[]
  missing_fx_currencies: string[]
  markers: { kind: string; label: string; detail?: string; t?: string; ts?: number }[]
  points: LivePoint[]
  data_quality: {
    latest_quote_at: string | null
    sampled_at?: string | null
    fx_open_date: string | null
    fx_close_date: string | null
    fx_is_estimated: boolean
    stale_warnings: string[]
    backfilled_count?: number
    gap_segments?: LiveGapSegment[]
    sample_interval_sec: number
    persist_interval_sec?: number
    recompute_interval_sec?: number
    max_push_interval_sec: number
    stock_poll_interval_sec?: number
    crypto_quote_mode?: 'websocket' | 'polling' | 'idle'
    crypto_ws_connected?: boolean
    calendar_degraded?: boolean
    settlement_allowed?: boolean
    calendar_alerts?: CalendarCoverageAlert[]
  }
  updated_at: string | null
}

function formatBjTimeTick(tsSec: number): string {
  try {
    return new Date(tsSec * 1000).toLocaleTimeString('zh-CN', {
      timeZone: 'Asia/Shanghai',
      hour12: false,
      hour: '2-digit',
      minute: '2-digit',
    })
  } catch {
    return ''
  }
}

function shareBasisLabel(basis: string): string {
  if (basis.includes('snapshot_implied_shares')) return '快照反推固定份额（估算）'
  if (basis.includes('ledger_historical')) return '账本历史份额'
  if (basis.includes('manual_snapshot')) return '已确认份额'
  return basis || '—'
}

const SUBPORTFOLIO_STORAGE_PREFIX = 'portfolio_live_subselection_v1:'

function readStoredSubSelection(ownerFp: string): { active: boolean; keys: string[] } | null {
  if (!ownerFp || typeof window === 'undefined') return null
  try {
    const raw = window.localStorage.getItem(`${SUBPORTFOLIO_STORAGE_PREFIX}${ownerFp}`)
    if (!raw) return null
    const parsed = JSON.parse(raw) as { active?: unknown; keys?: unknown }
    if (parsed && parsed.active === true && Array.isArray(parsed.keys)) {
      return {
        active: true,
        keys: normalizeAssetKeyList(parsed.keys.filter((x): x is string => typeof x === 'string')),
      }
    }
    return { active: false, keys: [] }
  } catch {
    return null
  }
}

function writeStoredSubSelection(ownerFp: string, active: boolean, keys: string[]): void {
  if (!ownerFp || typeof window === 'undefined') return
  const skey = `${SUBPORTFOLIO_STORAGE_PREFIX}${ownerFp}`
  try {
    if (!active) {
      window.localStorage.removeItem(skey)
    } else {
      window.localStorage.setItem(skey, JSON.stringify({ active: true, keys: normalizeAssetKeyList(keys) }))
    }
  } catch {
    // ignore storage quota / privacy mode errors
  }
}

function assetTypeBadgeLabel(assetType: string, market: string): string {
  const t = (assetType || '').toLowerCase()
  if (t === 'fund' || market.toUpperCase() === 'FUND_CN') return '场外基金'
  if (t === 'etf') return 'ETF'
  if (t === 'crypto') return '加密'
  if (t === 'stock') return '股票'
  return market || '资产'
}

function pnlToneClass(val: string | null | undefined): string {
  const n = Number(val)
  if (!Number.isFinite(n) || n === 0) return ''
  return n > 0 ? 'pos' : 'neg'
}

export function PortfolioLiveChartCard({
  displayCurrency,
  profilesByKey = {},
  dateOverride = null,
  compact = false,
  onOpenCalendar,
}: {
  displayCurrency: string
  profilesByKey?: Record<string, ResearchProfile>
  dateOverride?: string | null
  compact?: boolean
  onOpenCalendar?: () => void
}) {
  const [payload, setPayload] = useState<LivePortfolioPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState('')
  const [chartMetric, setChartMetric] = useState<'net_pnl' | 'total_assets'>('net_pnl')
  const [showNoFundEstLine, setShowNoFundEstLine] = useState(false)
  const [viewMode, setViewMode] = useState<'auto' | 'estimate' | 'settled'>('auto')
  const [fundsExpanded, setFundsExpanded] = useState(false)
  const [unvaluedExpanded, setUnvaluedExpanded] = useState(false)
  const [collapsed, setCollapsed] = useState(false)
  const [connState, setConnState] = useState<'connecting' | 'live' | 'reconnecting' | 'static'>(
    dateOverride ? 'static' : 'connecting',
  )
  const [hoveredPoint, setHoveredPoint] = useState<LivePoint | null>(null)
  // P2/P1: Multi-select mixed-holding sub-portfolio state (owner/scope-isolated; derived loading/error/conn state)
  const [subSelectionByOwner, setSubSelectionByOwner] = useState<Record<string, { active: boolean; keys: string[] }>>({})
  const [subPickerState, setSubPickerState] = useState<{ ownerFp: string; open: boolean }>({ ownerFp: '', open: false })
  const [subPayload, setSubPayload] = useState<LiveSubportfolioPayload | null>(null)
  const [subPayloadScope, setSubPayloadScope] = useState<string>('')
  const [subLoadedScope, setSubLoadedScope] = useState<string>('')
  const [subErrorState, setSubErrorState] = useState<{ scope: string; message: string }>({ scope: '', message: '' })
  const [subConnByScope, setSubConnByScope] = useState<{
    scope: string
    state: 'connecting' | 'live' | 'reconnecting' | 'static'
  }>({ scope: '', state: 'static' })
  const [subDetailsExpanded, setSubDetailsExpanded] = useState(false)
  const [isViewportCustom, setIsViewportCustom] = useState(false)

  const chartBoxRef = useRef<HTMLDivElement | null>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const mainSeriesListRef = useRef<ISeriesApi<'Area'>[]>([])
  const baseSeriesListRef = useRef<ISeriesApi<'Line'>[]>([])
  const pointByTsRef = useRef<Map<number, LivePoint>>(new Map())
  const lastSeqRef = useRef<number>(0)
  const lastDateRef = useRef<string>('')
  const lastCurveVersionRef = useRef<number>(0)
  const lastLiveDataDateRef = useRef<string>('')
  // Subportfolio SSE & request-cancellation refs (declared before callbacks referencing them)
  const subLastSeqRef = useRef<number>(0)
  const subLastTsRef = useRef<number>(0)
  const subLastFirstTsRef = useRef<number>(0)
  const subLastPointCountRef = useRef<number>(0)
  const subLastDateRef = useRef<string>('')
  const subLastCurveVersionRef = useRef<number>(0)
  const subReqGenRef = useRef<number>(0)
  const subPayloadScopeRef = useRef<string>('')
  // Viewport preservation refs (persist user manual zoom/pan across SSE, polling, reconnect, series rebuild & resize)
  const userViewportRef = useRef<SavedChartViewport | null>(null)
  const hasInitialFitRef = useRef<boolean>(false)
  const isProgrammaticViewportRef = useRef<boolean>(false)
  const programmaticSuppressUntilMsRef = useRef<number>(0)
  const isPointerInteractingRef = useRef<boolean>(false)
  const lastUserInteractionAtRef = useRef<number>(0)
  const lastViewportContextRef = useRef<string>('')
  const lastRenderSigRef = useRef<string>('')
  const lastSeriesLayoutRef = useRef<{ mainCount: number; baseCount: number; showBase: boolean }>({
    mainCount: 0,
    baseCount: 0,
    showBase: false,
  })
  const dataBoundsRef = useRef<{ minTs: number | null; maxTs: number | null }>({ minTs: null, maxTs: null })

  const currency = (displayCurrency || 'CNY').toUpperCase()
  const isLiveToday = !dateOverride
  const ownerFp = payload?.owner_fingerprint || subPayload?.owner_fingerprint || ''
  // Owner-isolated hydration derived cleanly from in-memory override or localStorage (no synchronous effect setState)
  const ownerSelection = useMemo<{ active: boolean; keys: string[] }>(() => {
    if (!isLiveToday || !ownerFp) return { active: false, keys: [] }
    if (Object.prototype.hasOwnProperty.call(subSelectionByOwner, ownerFp)) {
      return subSelectionByOwner[ownerFp]
    }
    return readStoredSubSelection(ownerFp) ?? { active: false, keys: [] }
  }, [isLiveToday, ownerFp, subSelectionByOwner])
  const subActive = ownerSelection.active
  const selectedKeys = ownerSelection.keys
  const subPickerOpen = isLiveToday && Boolean(ownerFp) && subPickerState.ownerFp === ownerFp && subPickerState.open
  const setSubPickerOpen = useCallback(
    (updater: boolean | ((prev: boolean) => boolean)) => {
      if (!ownerFp) return
      setSubPickerState((prev) => {
        const curOpen = prev.ownerFp === ownerFp && prev.open
        const nextOpen = typeof updater === 'function' ? updater(curOpen) : updater
        return { ownerFp, open: nextOpen }
      })
    },
    [ownerFp],
  )
  const isSubView = isLiveToday && subActive
  const subScopeKey = useMemo(
    () => buildSubScopeKey(ownerFp, currency, viewMode, selectedKeys),
    [ownerFp, currency, viewMode, selectedKeys],
  )
  // Scope-derived UI state: instant clear on asset/currency/mode/exit switch, zero flicker on same-scope background updates
  const visibleSubPayload = isSubView && subPayloadScope === subScopeKey ? subPayload : null
  const subError = isSubView && subErrorState.scope === subScopeKey ? subErrorState.message : ''
  const subLoading = isSubView && subLoadedScope !== subScopeKey && !visibleSubPayload && !subError
  const subConnState: 'connecting' | 'live' | 'reconnecting' | 'static' = !isSubView
    ? 'static'
    : subConnByScope.scope === subScopeKey
      ? subConnByScope.state
      : 'connecting'

  const resetViewportState = useCallback(() => {
    userViewportRef.current = null
    hasInitialFitRef.current = false
    isPointerInteractingRef.current = false
    lastUserInteractionAtRef.current = 0
    lastRenderSigRef.current = ''
    setIsViewportCustom(false)
  }, [])

  const mergeSubIncrementalSnapshot = useCallback(
    (incoming: LiveSubportfolioPayload, scopeKey: string, opts?: { fromPoll?: boolean }) => {
      if (lastLiveDataDateRef.current && incoming.date && lastLiveDataDateRef.current !== incoming.date) {
        resetViewportState()
      }
      if (incoming.date) {
        lastLiveDataDateRef.current = incoming.date
      }
      setSubPayload((prev) => {
        const sameScope = prev !== null && subPayloadScopeRef.current === scopeKey
        if (shouldIgnoreStaleSnapshot(prev, incoming, { sameScope, fromPoll: Boolean(opts?.fromPoll) })) {
          return prev
        }
        const dateChanged = !sameScope || prev.date !== incoming.date || prev.display_currency !== incoming.display_currency
        const modeChanged = !sameScope || prev.mode !== incoming.mode
        const seqReset = Boolean(sameScope && incoming.seq < prev.seq)
        const versionChanged = Boolean(
          sameScope &&
            incoming.curve_version != null &&
            prev.curve_version != null &&
            incoming.curve_version !== prev.curve_version,
        )
        const replace = Boolean(
          (incoming as LiveSubportfolioPayload & { replace_points?: boolean }).replace_points ||
            dateChanged ||
            modeChanged ||
            seqReset ||
            versionChanged ||
            incoming.status === 'unavailable' ||
            incoming.status === 'empty_selection',
        )
        const mergedPoints = mergeIncrementalLivePoints(
          sameScope ? prev.points : [],
          incoming.points || [],
          replace,
          'ts',
        )
        subLastSeqRef.current = Math.max(replace ? 0 : subLastSeqRef.current, incoming.seq || 0)
        subLastFirstTsRef.current = mergedPoints.length > 0 ? mergedPoints[0].ts : 0
        subLastTsRef.current = mergedPoints.length > 0 ? mergedPoints[mergedPoints.length - 1].ts : 0
        subLastPointCountRef.current = mergedPoints.length
        subLastDateRef.current = incoming.date || ''
        if (incoming.curve_version != null) subLastCurveVersionRef.current = incoming.curve_version
        subPayloadScopeRef.current = scopeKey
        return {
          ...incoming,
          points: mergedPoints,
        }
      })
      setSubPayloadScope(scopeKey)
    },
    [resetViewportState],
  )

  // P1: Dedicated incremental SSE stream for sub-portfolio (decoupled from main chart seq/updated_at!)
  // - Cancels in-flight requests and closes old SSE immediately on asset/currency/mode/exit switch.
  // - Isolates old scope data via derived scope keys so stale curves/KPIs/errors never leak across switches.
  // - Background updates in the same scope merge incrementally with ZERO loading flicker.
  // - On disconnect: falls back to 30s polling + exponential-backoff reconnect.
  useEffect(() => {
    subReqGenRef.current += 1
    const myGen = subReqGenRef.current
    if (!isSubView) {
      subLastSeqRef.current = 0
      subLastTsRef.current = 0
      subLastFirstTsRef.current = 0
      subLastPointCountRef.current = 0
      subLastDateRef.current = ''
      subLastCurveVersionRef.current = 0
      subPayloadScopeRef.current = ''
      return
    }

    let cancelled = false
    let es: EventSource | null = null
    let pollTimer: ReturnType<typeof setInterval> | null = null
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null
    let activeAbort: AbortController | null = null
    let retryMs = 3000

    const isStale = () => cancelled || subReqGenRef.current !== myGen
    const scopeKey = subScopeKey
    const cleanKeys = normalizeAssetKeyList(selectedKeys)

    // Reset scope cursor refs on context switch (UI loading/error/data derive synchronously from scopeKey)
    subLastSeqRef.current = 0
    subLastTsRef.current = 0
    subLastFirstTsRef.current = 0
    subLastPointCountRef.current = 0
    subLastDateRef.current = ''
    subLastCurveVersionRef.current = 0
    subPayloadScopeRef.current = ''

    const buildSubQuery = () => {
      const qs = new URLSearchParams({
        display_currency: currency,
        mode: viewMode,
      })
      for (const k of cleanKeys) qs.append('asset_keys', k)
      return qs
    }

    const abortInFlight = () => {
      if (activeAbort) {
        activeAbort.abort()
        activeAbort = null
      }
    }

    const stopPolling = () => {
      if (pollTimer) {
        clearInterval(pollTimer)
        pollTimer = null
      }
    }

    const fetchSubOnce = async (isInitial: boolean) => {
      abortInFlight()
      const ctrl = new AbortController()
      activeAbort = ctrl
      try {
        const res = await api<LiveSubportfolioPayload>(
          `/portfolio/live-pnl/subportfolio?${buildSubQuery().toString()}`,
          undefined,
          'GET',
          { signal: ctrl.signal },
        )
        if (isStale()) return
        mergeSubIncrementalSnapshot(res, scopeKey, { fromPoll: !isInitial })
        setSubErrorState({ scope: scopeKey, message: '' })
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') return
        if (!isStale() && isInitial) setSubErrorState({ scope: scopeKey, message: parseApiError(err).message })
      } finally {
        if (activeAbort === ctrl) activeAbort = null
        if (!isStale() && isInitial) setSubLoadedScope(scopeKey)
      }
    }

    const startPolling = () => {
      if (pollTimer || isStale()) return
      pollTimer = setInterval(() => {
        if (isStale()) return
        void fetchSubOnce(false)
      }, 30000)
    }

    const connectSubSse = () => {
      if (isStale()) return
      if (es) {
        es.close()
        es = null
      }
      const qs = buildSubQuery()
      qs.set('after_seq', String(subLastSeqRef.current))
      qs.set('after_ts', String(subLastTsRef.current))
      if (subLastFirstTsRef.current > 0) qs.set('client_first_ts', String(subLastFirstTsRef.current))
      if (subLastPointCountRef.current > 0) qs.set('client_point_count', String(subLastPointCountRef.current))
      if (subLastDateRef.current) qs.set('client_date', subLastDateRef.current)
      if (subLastCurveVersionRef.current > 0) qs.set('client_curve_version', String(subLastCurveVersionRef.current))
      const url = `/api/portfolio/live-pnl/subportfolio/stream?${qs.toString()}`
      try {
        es = new EventSource(url)
        es.addEventListener('snapshot', (ev) => {
          if (isStale()) return
          try {
            // Cancel any slower in-flight poll GET so it can never overwrite newer SSE data
            abortInFlight()
            const data = JSON.parse((ev as MessageEvent).data) as LiveSubportfolioPayload & { replace_points?: boolean }
            mergeSubIncrementalSnapshot(data, scopeKey)
            setSubLoadedScope(scopeKey)
            setSubErrorState({ scope: scopeKey, message: '' })
            setSubConnByScope({ scope: scopeKey, state: 'live' })
            retryMs = 3000
            stopPolling()
          } catch {
            // ignore malformed frame
          }
        })
        es.addEventListener('point', (ev) => {
          if (isStale()) return
          try {
            const pt = JSON.parse((ev as MessageEvent).data) as LivePoint
            setSubPayload((prev) => {
              if (!prev || subPayloadScopeRef.current !== scopeKey) return prev
              const merged = mergeIncrementalLivePoints(prev.points, [pt], false, 'ts')
              subLastFirstTsRef.current = merged.length > 0 ? merged[0].ts : subLastFirstTsRef.current
              subLastTsRef.current = merged.length > 0 ? merged[merged.length - 1].ts : subLastTsRef.current
              subLastPointCountRef.current = merged.length
              return { ...prev, points: merged }
            })
          } catch {
            // ignore
          }
        })
        es.onerror = () => {
          if (isStale()) return
          if (es) {
            es.close()
            es = null
          }
          setSubConnByScope({ scope: scopeKey, state: 'reconnecting' })
          startPolling()
          if (reconnectTimer) clearTimeout(reconnectTimer)
          const wait = retryMs
          retryMs = Math.min(20000, retryMs * 2)
          reconnectTimer = setTimeout(() => {
            if (!isStale()) connectSubSse()
          }, wait)
        }
      } catch {
        setSubConnByScope({ scope: scopeKey, state: 'reconnecting' })
        startPolling()
      }
    }

    void (async () => {
      await fetchSubOnce(true)
      if (!isStale()) {
        connectSubSse()
      }
    })()

    return () => {
      cancelled = true
      abortInFlight()
      stopPolling()
      if (reconnectTimer) clearTimeout(reconnectTimer)
      if (es) {
        es.close()
        es = null
      }
    }
  }, [isSubView, subScopeKey, selectedKeys, currency, viewMode, mergeSubIncrementalSnapshot])

  const availableAssets = useMemo<LiveSelectableAsset[]>(() => {
    const raw = (isSubView ? visibleSubPayload?.available_assets : payload?.available_assets) || payload?.available_assets || []
    const byKey = new Map<string, LiveSelectableAsset>()
    for (const item of raw) {
      if (item.asset_key && !byKey.has(item.asset_key)) {
        byKey.set(item.asset_key, item)
      }
    }
    return Array.from(byKey.values())
  }, [isSubView, payload?.available_assets, visibleSubPayload?.available_assets])

  const selectedKeySet = useMemo(() => new Set(selectedKeys), [selectedKeys])

  const updateSubSelection = useCallback(
    (nextActive: boolean, nextKeys: string[]) => {
      const clean = normalizeAssetKeyList(nextKeys)
      if (ownerFp) {
        setSubSelectionByOwner((prev) => ({
          ...prev,
          [ownerFp]: { active: nextActive, keys: clean },
        }))
        writeStoredSubSelection(ownerFp, nextActive, clean)
      }
      setHoveredPoint(null)
      if (!nextActive) {
        subReqGenRef.current += 1
        subPayloadScopeRef.current = ''
        setSubPayload(null)
        setSubPayloadScope('')
        setSubLoadedScope('')
        setSubErrorState({ scope: '', message: '' })
        setSubConnByScope({ scope: '', state: 'static' })
        setSubPickerOpen(false)
      }
    },
    [ownerFp, setSubPickerOpen],
  )

  const handleToggleAssetKey = useCallback(
    (akey: string) => {
      const cur = new Set(selectedKeys)
      if (cur.has(akey)) {
        cur.delete(akey)
      } else {
        cur.add(akey)
      }
      updateSubSelection(true, Array.from(cur))
    },
    [selectedKeys, updateSubSelection],
  )

  const handleSelectAllAssets = useCallback(() => {
    updateSubSelection(
      true,
      availableAssets.map((a) => a.asset_key),
    )
  }, [availableAssets, updateSubSelection])

  const handleClearAssets = useCallback(() => {
    updateSubSelection(true, [])
  }, [updateSubSelection])

  const handleResetFullPortfolio = useCallback(() => {
    updateSubSelection(false, [])
  }, [updateSubSelection])

  const handleCleanInvalidSelections = useCallback(() => {
    if (!visibleSubPayload) return
    updateSubSelection(true, visibleSubPayload.selected_keys)
  }, [visibleSubPayload, updateSubSelection])

  const mergeIncrementalSnapshot = useCallback((incoming: LivePortfolioPayload, opts?: { fromPoll?: boolean }) => {
    if (lastLiveDataDateRef.current && incoming.date && lastLiveDataDateRef.current !== incoming.date) {
      // True Beijing midnight rollover: reset viewport cleanly
      resetViewportState()
    }
    if (incoming.date) {
      lastLiveDataDateRef.current = incoming.date
    }
    setPayload((prev) => {
      if (shouldIgnoreStaleSnapshot(prev, incoming, { sameScope: true, fromPoll: Boolean(opts?.fromPoll) })) {
        return prev
      }
      const dateChanged = !prev || prev.date !== incoming.date || prev.display_currency !== incoming.display_currency
      const seqReset = Boolean(prev && incoming.seq < prev.seq)
      const versionChanged = Boolean(
        prev &&
          incoming.curve_version != null &&
          prev.curve_version != null &&
          incoming.curve_version !== prev.curve_version,
      )
      const coverageChanged = Boolean(
        prev && incoming.coverage_sig && prev.coverage_sig && incoming.coverage_sig !== prev.coverage_sig,
      )
      const replace = Boolean(
        incoming.replace_points ||
          dateChanged ||
          seqReset ||
          versionChanged ||
          coverageChanged ||
          prev.status === 'preparing',
      )
      const mergedPoints = mergeIncrementalLivePoints(prev ? prev.points : [], incoming.points, replace, 'seq')
      lastSeqRef.current = replace ? incoming.seq || 0 : Math.max(incoming.seq || 0, lastSeqRef.current)
      lastDateRef.current = incoming.date || lastDateRef.current
      if (incoming.curve_version != null) lastCurveVersionRef.current = incoming.curve_version
      return replace ? incoming : { ...incoming, points: mergedPoints }
    })
  }, [resetViewportState])

  const fetchOnce = useCallback(
    async (modeArg: 'auto' | 'estimate' | 'settled', signal?: AbortSignal) => {
      const qs = new URLSearchParams({
        display_currency: currency,
        mode: modeArg,
      })
      if (dateOverride) {
        qs.set('date', dateOverride)
        qs.set('allow_sample', 'false')
      }
      const res = await api<LivePortfolioPayload>(`/portfolio/live-pnl?${qs.toString()}`, undefined, 'GET', { signal })
      if (signal?.aborted) return
      lastSeqRef.current = res.seq || 0
      lastDateRef.current = res.date || ''
      if (res.date) lastLiveDataDateRef.current = res.date
      lastCurveVersionRef.current = res.curve_version ?? 0
      setPayload(res)
      setError('')
    },
    [currency, dateOverride],
  )

  // Initial load + SSE live stream with seq-based reconnect & polling fallback
  useEffect(() => {
    let cancelled = false
    let es: EventSource | null = null
    let pollTimer: ReturnType<typeof setInterval> | null = null
    let pollAbort: AbortController | null = null
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null
    const initAbort = new AbortController()
    let retryMs = 3000

    lastSeqRef.current = 0
    lastDateRef.current = ''
    lastCurveVersionRef.current = 0
    pointByTsRef.current.clear()

    const abortPoll = () => {
      if (pollAbort) {
        pollAbort.abort()
        pollAbort = null
      }
    }

    const stopPolling = () => {
      if (pollTimer) {
        clearInterval(pollTimer)
        pollTimer = null
      }
      abortPoll()
    }

    const startPolling = () => {
      if (pollTimer || cancelled || !isLiveToday) return
      pollTimer = setInterval(() => {
        if (cancelled) return
        abortPoll()
        const ctrl = new AbortController()
        pollAbort = ctrl
        void api<LivePortfolioPayload>(
          `/portfolio/live-pnl?display_currency=${encodeURIComponent(currency)}&mode=${viewMode}`,
          undefined,
          'GET',
          { signal: ctrl.signal },
        )
          .then((res) => {
            if (!cancelled) mergeIncrementalSnapshot(res, { fromPoll: true })
          })
          .catch(() => {})
          .finally(() => {
            if (pollAbort === ctrl) pollAbort = null
          })
      }, 30000)
    }

    const connectSse = () => {
      if (cancelled || !isLiveToday) return
      if (es) {
        es.close()
        es = null
      }
      const clientDateParam = lastDateRef.current ? `&client_date=${encodeURIComponent(lastDateRef.current)}` : ''
      const curveVerParam = lastCurveVersionRef.current > 0 ? `&client_curve_version=${lastCurveVersionRef.current}` : ''
      const url = `/api/portfolio/live-pnl/stream?display_currency=${encodeURIComponent(currency)}&mode=${encodeURIComponent(viewMode)}&after_seq=${lastSeqRef.current}${clientDateParam}${curveVerParam}`
      try {
        es = new EventSource(url)
        es.addEventListener('snapshot', (ev) => {
          if (cancelled) return
          try {
            abortPoll()
            const data = JSON.parse((ev as MessageEvent).data) as LivePortfolioPayload
            mergeIncrementalSnapshot(data)
            setLoading(false)
            setError('')
            setConnState('live')
            retryMs = 3000
            stopPolling()
          } catch {
            // ignore malformed frame
          }
        })
        es.addEventListener('point', (ev) => {
          if (cancelled) return
          try {
            const pt = JSON.parse((ev as MessageEvent).data) as LivePoint
            lastSeqRef.current = Math.max(lastSeqRef.current, pt.seq)
            setPayload((prev) => {
              if (!prev) return prev
              const exists = prev.points.some((p) => p.seq === pt.seq)
              if (exists) return prev
              return {
                ...prev,
                seq: Math.max(prev.seq, pt.seq),
                points: [...prev.points, pt].sort((a, b) => a.ts - b.ts || a.seq - b.seq),
              }
            })
          } catch {
            // ignore
          }
        })
        es.onerror = () => {
          if (cancelled) return
          if (es) {
            es.close()
            es = null
          }
          setConnState('reconnecting')
          startPolling()
          if (reconnectTimer) clearTimeout(reconnectTimer)
          const wait = retryMs
          retryMs = Math.min(20000, retryMs * 2)
          reconnectTimer = setTimeout(() => {
            if (!cancelled) connectSse()
          }, wait)
        }
      } catch {
        setConnState('reconnecting')
        startPolling()
      }
    }

    void (async () => {
      try {
        await fetchOnce(viewMode, initAbort.signal)
      } catch (err) {
        if (err instanceof DOMException && err.name === 'AbortError') return
        if (!cancelled) setError(parseApiError(err).message)
      } finally {
        if (!cancelled) {
          setLoading(false)
          if (isLiveToday) {
            connectSse()
          } else {
            setConnState('static')
          }
        }
      }
    })()

    return () => {
      cancelled = true
      initAbort.abort()
      stopPolling()
      if (reconnectTimer) clearTimeout(reconnectTimer)
      if (es) {
        es.close()
        es = null
      }
    }
  }, [currency, dateOverride, fetchOnce, isLiveToday, mergeIncrementalSnapshot, viewMode])

  const handleManualRefresh = async () => {
    setRefreshing(true)
    setError('')
    try {
      const qs = new URLSearchParams({ display_currency: currency })
      if (dateOverride) qs.set('date', dateOverride)
      const res = await api<LivePortfolioPayload>(`/portfolio/live-pnl/refresh?${qs.toString()}`, {}, 'POST')
      lastSeqRef.current = res.seq || 0
      lastDateRef.current = res.date || ''
      lastCurveVersionRef.current = res.curve_version ?? 0
      setPayload(res)
    } catch (err) {
      setError(parseApiError(err).message)
    } finally {
      setRefreshing(false)
    }
  }

  // Deduplicate points by timestamp for Lightweight Charts (strictly ascending unique timestamps)
  const chartPoints = useMemo(() => {
    const pts = isSubView ? (visibleSubPayload?.points || []) : (payload?.points || [])
    const byTs = new Map<number, LivePoint>()
    for (const p of pts) {
      byTs.set(p.ts, p)
    }
    return Array.from(byTs.values()).sort((a, b) => a.ts - b.ts)
  }, [isSubView, payload?.points, visibleSubPayload?.points])

  const activeOpeningRef = isSubView ? visibleSubPayload?.opening_market_value : payload?.opening_total
  // Viewport key strictly derives from synchronous user inputs — NEVER from async payload?.date or subPayload?.date!
  const viewportContextKey = useMemo(
    () => buildViewportContextKey(isSubView, dateOverride, selectedKeys),
    [dateOverride, isSubView, selectedKeys],
  )

  const handleResetViewport = useCallback(() => {
    userViewportRef.current = null
    isPointerInteractingRef.current = false
    lastUserInteractionAtRef.current = 0
    setIsViewportCustom(false)
    const chart = chartRef.current
    if (!chart) return
    isProgrammaticViewportRef.current = true
    programmaticSuppressUntilMsRef.current = performance.now() + PROGRAMMATIC_VIEWPORT_SUPPRESS_MS
    try {
      chart.timeScale().fitContent()
      hasInitialFitRef.current = true
    } finally {
      isProgrammaticViewportRef.current = false
    }
  }, [])

  const isPartialTotalHidden =
    chartMetric === 'total_assets' &&
    (isSubView ? visibleSubPayload?.is_complete_selection === false : payload?.is_complete_portfolio === false)
  const showChartCanvas =
    !collapsed &&
    (isSubView
      ? Boolean(visibleSubPayload) && chartPoints.length > 0 && !isPartialTotalHidden
      : !(loading && !payload) && payload?.status !== 'preparing' && chartPoints.length > 0 && !isPartialTotalHidden)

  // Initialize Lightweight Charts instance and subscribe to genuine user zoom/pan events
  useEffect(() => {
    if (!showChartCanvas) return
    const container = chartBoxRef.current
    if (!container) return

    const chart = createChart(container, {
      height: compact ? 200 : 230,
      layout: {
        attributionLogo: false,
        background: { type: ColorType.Solid, color: 'transparent' },
        textColor: '#5c6670',
        fontFamily: 'system-ui, -apple-system, "Segoe UI", sans-serif',
        fontSize: 11,
      },
      grid: {
        vertLines: { color: 'rgba(15, 35, 55, 0.05)' },
        horzLines: { color: 'rgba(15, 35, 55, 0.07)' },
      },
      crosshair: {
        mode: CrosshairMode.Magnet,
      },
      rightPriceScale: {
        borderColor: 'rgba(15, 35, 55, 0.1)',
      },
      timeScale: {
        borderColor: 'rgba(15, 35, 55, 0.1)',
        timeVisible: true,
        secondsVisible: false,
        tickMarkFormatter: (time: UTCTimestamp) => formatBjTimeTick(Number(time)),
      },
      localization: {
        timeFormatter: (time: UTCTimestamp) => formatBjTimeTick(Number(time)),
      },
    })

    chart.subscribeCrosshairMove((param) => {
      if (!param.time || typeof param.time !== 'number') {
        setHoveredPoint(null)
        return
      }
      const hit = pointByTsRef.current.get(param.time) ?? null
      setHoveredPoint(hit)
    })

    const markUserInteraction = () => {
      programmaticSuppressUntilMsRef.current = 0
      lastUserInteractionAtRef.current = performance.now()
    }
    const onPointerDown = () => {
      isPointerInteractingRef.current = true
      markUserInteraction()
    }
    const onPointerMove = () => {
      if (isPointerInteractingRef.current) {
        markUserInteraction()
      }
    }
    const onPointerEnd = () => {
      if (isPointerInteractingRef.current) {
        isPointerInteractingRef.current = false
        markUserInteraction()
      }
    }
    const onWheel = () => {
      markUserInteraction()
    }
    const onTouchStart = () => {
      isPointerInteractingRef.current = true
      markUserInteraction()
    }
    const onTouchMove = () => {
      if (isPointerInteractingRef.current) {
        markUserInteraction()
      }
    }
    const onTouchEnd = () => {
      isPointerInteractingRef.current = false
      markUserInteraction()
    }

    container.addEventListener('wheel', onWheel, { passive: true })
    container.addEventListener('pointerdown', onPointerDown, { passive: true })
    container.addEventListener('touchstart', onTouchStart, { passive: true })
    container.addEventListener('touchmove', onTouchMove, { passive: true })
    container.addEventListener('touchend', onTouchEnd, { passive: true })
    container.addEventListener('touchcancel', onTouchEnd, { passive: true })
    window.addEventListener('pointermove', onPointerMove, { passive: true })
    window.addEventListener('pointerup', onPointerEnd, { passive: true })
    window.addEventListener('pointercancel', onPointerEnd, { passive: true })

    const onLogicalRangeChange = (logicalRange: LogicalRange | null) => {
      if (!hasInitialFitRef.current || !logicalRange) {
        return
      }
      if (
        !isGenuineUserViewportChange(
          isPointerInteractingRef.current,
          lastUserInteractionAtRef.current,
          performance.now(),
          isProgrammaticViewportRef.current,
          programmaticSuppressUntilMsRef.current,
        )
      ) {
        return
      }
      const timeRange = normalizeSavedTimeRange(chart.timeScale().getVisibleRange())
      userViewportRef.current = {
        time: timeRange,
        logical: { from: logicalRange.from, to: logicalRange.to },
      }
      setIsViewportCustom(true)
    }
    chart.timeScale().subscribeVisibleLogicalRangeChange(onLogicalRangeChange)

    chartRef.current = chart
    mainSeriesListRef.current = []
    baseSeriesListRef.current = []
    lastRenderSigRef.current = ''
    lastSeriesLayoutRef.current = { mainCount: 0, baseCount: 0, showBase: false }

    const ro = new ResizeObserver(() => {
      if (!chartBoxRef.current) return
      isProgrammaticViewportRef.current = true
      programmaticSuppressUntilMsRef.current = performance.now() + PROGRAMMATIC_VIEWPORT_SUPPRESS_MS
      if (!isPointerInteractingRef.current) {
        lastUserInteractionAtRef.current = 0
      }
      try {
        chart.applyOptions({ width: chartBoxRef.current.clientWidth })
        if (hasInitialFitRef.current) {
          applyViewportToTimeScale(
            chart.timeScale(),
            userViewportRef.current,
            dataBoundsRef.current.minTs,
            dataBoundsRef.current.maxTs,
          )
        }
      } finally {
        isProgrammaticViewportRef.current = false
      }
    })
    ro.observe(container)

    return () => {
      ro.disconnect()
      container.removeEventListener('wheel', onWheel)
      container.removeEventListener('pointerdown', onPointerDown)
      container.removeEventListener('touchstart', onTouchStart)
      container.removeEventListener('touchmove', onTouchMove)
      container.removeEventListener('touchend', onTouchEnd)
      container.removeEventListener('touchcancel', onTouchEnd)
      window.removeEventListener('pointermove', onPointerMove)
      window.removeEventListener('pointerup', onPointerEnd)
      window.removeEventListener('pointercancel', onPointerEnd)
      isPointerInteractingRef.current = false
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(onLogicalRangeChange)
      mainSeriesListRef.current = []
      baseSeriesListRef.current = []
      lastRenderSigRef.current = ''
      lastSeriesLayoutRef.current = { mainCount: 0, baseCount: 0, showBase: false }
      chart.remove()
      chartRef.current = null
    }
  }, [showChartCanvas, compact])

  // Render independent AreaSeries / LineSeries per contiguous segment across genuine sampling gaps,
  // preserving user zoom/pan viewport across SSE, polling, duplicate snapshots, new points, reconnects & rebuilds!
  useEffect(() => {
    const chart = chartRef.current
    if (!showChartCanvas || !chart) return

    // Reset viewport ONLY on explicit view-context switch (date change, full<->sub switch, or selected asset keys change)
    if (lastViewportContextRef.current !== viewportContextKey) {
      lastViewportContextRef.current = viewportContextKey
      userViewportRef.current = null
      hasInitialFitRef.current = false
      isPointerInteractingRef.current = false
      lastUserInteractionAtRef.current = 0
      lastRenderSigRef.current = ''
      setIsViewportCustom(false)
    }

    const renderSig = buildChartRenderSignature(chartPoints, chartMetric, activeOpeningRef, showNoFundEstLine)
    if (renderSig === lastRenderSigRef.current && mainSeriesListRef.current.length > 0) {
      return
    }
    lastRenderSigRef.current = renderSig

    const map = new Map<number, LivePoint>()
    const mainSegments: AreaData<UTCTimestamp>[][] = []
    const baseSegments: LineData<UTCTimestamp>[][] = []
    let curMainSeg: AreaData<UTCTimestamp>[] = []
    let curBaseSeg: LineData<UTCTimestamp>[] = []
    let lastNumericVal = 0
    let minTs: number | null = null
    let maxTs: number | null = null

    for (const pt of chartPoints) {
      map.set(pt.ts, pt)
      if (minTs === null || pt.ts < minTs) minTs = pt.ts
      if (maxTs === null || pt.ts > maxTs) maxTs = pt.ts
      if (pt.gap_before && (curMainSeg.length > 0 || curBaseSeg.length > 0)) {
        if (curMainSeg.length > 0) {
          mainSegments.push(curMainSeg)
          curMainSeg = []
        }
        if (curBaseSeg.length > 0) {
          baseSegments.push(curBaseSeg)
          curBaseSeg = []
        }
      }
      const rawMainStr = chartMetric === 'net_pnl' ? pt.net_pnl : pt.total_assets
      const rawBaseStr = chartMetric === 'net_pnl' ? pt.net_pnl_no_fund_est : pt.total_assets_no_fund_est
      const rawMain = rawMainStr != null && rawMainStr !== '' ? Number(rawMainStr) : Number.NaN
      const rawBase = rawBaseStr != null && rawBaseStr !== '' ? Number(rawBaseStr) : Number.NaN
      if (Number.isFinite(rawMain)) {
        curMainSeg.push({ time: pt.ts as UTCTimestamp, value: rawMain })
        lastNumericVal = rawMain
      }
      if (Number.isFinite(rawBase)) {
        curBaseSeg.push({ time: pt.ts as UTCTimestamp, value: rawBase })
      }
    }
    if (curMainSeg.length > 0) mainSegments.push(curMainSeg)
    if (curBaseSeg.length > 0) baseSegments.push(curBaseSeg)
    pointByTsRef.current = map
    dataBoundsRef.current = { minTs, maxTs }

    const lastVal = lastNumericVal
    const openVal = activeOpeningRef != null ? Number(activeOpeningRef) : Number.NaN
    const isNeg = chartMetric === 'net_pnl' ? lastVal < 0 : Number.isFinite(openVal) && lastVal < openVal
    const stroke = isNeg ? '#b83b36' : '#1f6f50'
    const topColor = isNeg ? 'rgba(184, 59, 54, 0.20)' : 'rgba(31, 111, 80, 0.22)'
    const bottomColor = isNeg ? 'rgba(184, 59, 54, 0.01)' : 'rgba(31, 111, 80, 0.01)'
    const refVal = chartMetric === 'net_pnl' ? 0 : openVal

    const canUpdateInPlace =
      mainSegments.length > 0 &&
      mainSegments.length === mainSeriesListRef.current.length &&
      showNoFundEstLine === lastSeriesLayoutRef.current.showBase &&
      (showNoFundEstLine ? baseSegments.length === baseSeriesListRef.current.length : baseSeriesListRef.current.length === 0)

    isProgrammaticViewportRef.current = true
    programmaticSuppressUntilMsRef.current = performance.now() + PROGRAMMATIC_VIEWPORT_SUPPRESS_MS
    if (!isPointerInteractingRef.current) {
      lastUserInteractionAtRef.current = 0
    }
    try {
      if (canUpdateInPlace) {
        // Fast in-place update: avoids tearing down series when segment layout is unchanged
        mainSegments.forEach((segData, idx) => {
          const area = mainSeriesListRef.current[idx]
          const isLastSeg = idx === mainSegments.length - 1
          const isSinglePt = segData.length === 1
          area.applyOptions({
            lineColor: stroke,
            topColor,
            bottomColor,
            lastValueVisible: isLastSeg,
            pointMarkersVisible: isSinglePt,
            pointMarkersRadius: isSinglePt ? 3 : 0,
          })
          area.setData(segData)
          for (const pl of area.priceLines()) {
            area.removePriceLine(pl)
          }
          if (isLastSeg && Number.isFinite(refVal)) {
            area.createPriceLine({
              price: refVal,
              color: 'rgba(100, 116, 139, 0.55)',
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              axisLabelVisible: true,
              title: chartMetric === 'net_pnl' ? '零线' : '零点期初',
            })
          }
        })
        if (showNoFundEstLine) {
          baseSegments.forEach((segData, idx) => {
            const line = baseSeriesListRef.current[idx]
            const isSinglePt = segData.length === 1
            line.applyOptions({
              pointMarkersVisible: isSinglePt,
              pointMarkersRadius: isSinglePt ? 2 : 0,
            })
            line.setData(segData)
          })
        }
      } else {
        // Segment count or baseline visibility changed: rebuild series cleanly while restoring user viewport!
        for (const s of mainSeriesListRef.current) {
          try {
            chart.removeSeries(s)
          } catch {
            // ignore if already removed
          }
        }
        for (const s of baseSeriesListRef.current) {
          try {
            chart.removeSeries(s)
          } catch {
            // ignore if already removed
          }
        }
        mainSeriesListRef.current = []
        baseSeriesListRef.current = []

        const createdMain: ISeriesApi<'Area'>[] = []
        mainSegments.forEach((segData, idx) => {
          const isLastSeg = idx === mainSegments.length - 1
          const isSinglePt = segData.length === 1
          const area = chart.addSeries(AreaSeries, {
            lineColor: stroke,
            topColor,
            bottomColor,
            lineWidth: 2,
            priceLineVisible: false,
            lastValueVisible: isLastSeg,
            pointMarkersVisible: isSinglePt,
            pointMarkersRadius: isSinglePt ? 3 : 0,
          })
          area.setData(segData)
          if (isLastSeg && Number.isFinite(refVal)) {
            area.createPriceLine({
              price: refVal,
              color: 'rgba(100, 116, 139, 0.55)',
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              axisLabelVisible: true,
              title: chartMetric === 'net_pnl' ? '零线' : '零点期初',
            })
          }
          createdMain.push(area)
        })
        mainSeriesListRef.current = createdMain

        const createdBase: ISeriesApi<'Line'>[] = []
        if (showNoFundEstLine) {
          baseSegments.forEach((segData) => {
            const isSinglePt = segData.length === 1
            const line = chart.addSeries(LineSeries, {
              color: '#6b7b8c',
              lineWidth: 1,
              lineStyle: LineStyle.Dashed,
              priceLineVisible: false,
              lastValueVisible: false,
              pointMarkersVisible: isSinglePt,
              pointMarkersRadius: isSinglePt ? 2 : 0,
            })
            line.setData(segData)
            createdBase.push(line)
          })
        }
        baseSeriesListRef.current = createdBase
        lastSeriesLayoutRef.current = {
          mainCount: createdMain.length,
          baseCount: createdBase.length,
          showBase: showNoFundEstLine,
        }
      }

      // Restore user manual viewport if zoomed/panned; otherwise auto-fit full day
      applyViewportToTimeScale(chart.timeScale(), userViewportRef.current, minTs, maxTs)
      hasInitialFitRef.current = true
    } finally {
      isProgrammaticViewportRef.current = false
    }
  }, [activeOpeningRef, chartMetric, chartPoints, showChartCanvas, showNoFundEstLine, viewportContextKey])

  const activePoint = hoveredPoint ?? (chartPoints.length > 0 ? chartPoints[chartPoints.length - 1] : null)
  const displayConnState = isSubView ? subConnState : connState
  const connLabel = !isLiveToday
    ? '历史快照'
    : viewMode !== 'auto'
      ? displayConnState === 'live'
        ? '快照同步'
        : displayConnState === 'reconnecting'
          ? '快照重连中'
          : '快照连接中…'
      : displayConnState === 'live'
        ? 'SSE 实时同步'
        : displayConnState === 'reconnecting'
          ? '重连中（轮询保底）'
          : displayConnState === 'connecting'
            ? '连接中…'
            : '历史快照'

  const fundSum = payload?.fund_summary
  const cov = payload?.coverage
  const dq = isSubView ? visibleSubPayload?.data_quality : payload?.data_quality
  const activeStatus = isSubView ? visibleSubPayload?.status : payload?.status
  const activeStatusLabel = isSubView ? visibleSubPayload?.status_label : payload?.status_label
  const activeModes = (isSubView ? visibleSubPayload?.available_modes : payload?.available_modes) || []
  const activeModeVal = isSubView ? visibleSubPayload?.mode : payload?.mode

  return (
    <section className="card live-portfolio-card" aria-label="今日组合实时收益图">
      <div className="live-portfolio-head">
        <div>
          <div className="live-portfolio-eyebrow-row">
            <span className="eyebrow">
              {dateOverride
                ? `组合日内曲线 · ${dateOverride}`
                : isSubView
                  ? `自选子组合 · 北京时间`
                  : '今日组合 · 北京时间'}
            </span>
            <span className={`live-conn-pill conn-${displayConnState}`}>{connLabel}</span>
            {isSubView && (
              <span className="live-scope-pill">
                所选 {visibleSubPayload?.selected_count ?? selectedKeys.length} 项持仓 · 不含未选现金
              </span>
            )}
            {activeStatusLabel && (
              <span className={`live-status-pill status-${activeStatus || 'provisional'}`}>{activeStatusLabel}</span>
            )}
          </div>
          <div className="live-portfolio-figures">
            {isSubView ? (
              <>
                <div className="live-fig-block">
                  <small>
                    {visibleSubPayload?.is_complete_selection === false
                      ? '已覆盖所选盈亏贡献（部分覆盖，不含缺失项）'
                      : '所选今日盈亏贡献'}
                  </small>
                  <strong
                    className={pnlToneClass(
                      visibleSubPayload?.is_complete_selection === false
                        ? visibleSubPayload.covered_net_pnl
                        : visibleSubPayload?.net_pnl,
                    )}
                  >
                    {(() => {
                      const val =
                        visibleSubPayload?.is_complete_selection === false
                          ? visibleSubPayload.covered_net_pnl
                          : visibleSubPayload?.net_pnl
                      return val != null ? (
                        <>
                          {formatSigned(val, 2)}
                          <span> {currency}</span>
                        </>
                      ) : (
                        '—'
                      )
                    })()}
                  </strong>
                </div>
                <div className="live-fig-block">
                  <small>
                    {visibleSubPayload?.is_complete_selection === false
                      ? '所选完整市值（含缺失项，暂不可用）'
                      : '所选合计市值'}
                  </small>
                  <strong>
                    {visibleSubPayload?.total_market_value != null
                      ? formatFlexibleNumber(visibleSubPayload.total_market_value, 2)
                      : '—'}
                    {visibleSubPayload?.total_market_value != null && <span> {currency}</span>}
                  </strong>
                </div>
                {visibleSubPayload?.is_complete_selection === false && (
                  <div className="live-fig-block subtle">
                    <small>
                      部分覆盖范围提示（不含未计价/缺汇率项）
                    </small>
                    <span>
                      {visibleSubPayload.covered_market_value != null
                        ? `已覆盖市值 ${formatFlexibleNumber(visibleSubPayload.covered_market_value, 2)} ${currency} · `
                        : ''}
                      完整市值暂不可用
                    </span>
                  </div>
                )}
                {visibleSubPayload?.net_capital_flow != null && Number(visibleSubPayload.net_capital_flow) !== 0 && (
                  <div className="live-fig-block subtle">
                    <small>日内买卖净本金（已剔除，不计为收益）</small>
                    <span>
                      {formatSigned(visibleSubPayload.net_capital_flow, 2)} {currency}
                    </span>
                  </div>
                )}
              </>
            ) : (
              <>
                <div className="live-fig-block">
                  <small>
                    {payload?.is_complete_portfolio === false
                      ? '已覆盖资产盈亏（部分覆盖，不含缺失项）'
                      : payload?.is_today
                        ? '预估净收益'
                        : '当日净收益'}
                  </small>
                  <strong
                    className={pnlToneClass(
                      payload?.is_complete_portfolio === false
                        ? (payload.covered_net_pnl ?? payload.covered_price_pnl)
                        : payload?.net_pnl,
                    )}
                  >
                    {(() => {
                      const val =
                        payload?.is_complete_portfolio === false
                          ? (payload.covered_net_pnl ?? payload.covered_price_pnl)
                          : payload?.net_pnl
                      return val != null ? (
                        <>
                          {formatSigned(val, 2)}
                          <span> {currency}</span>
                        </>
                      ) : (
                        '—'
                      )
                    })()}
                  </strong>
                </div>
                <div className="live-fig-block">
                  <small>
                    {payload?.is_complete_portfolio === false
                      ? '全组合总资产（含缺失项，暂不可用）'
                      : payload?.is_today
                        ? '估算总资产'
                        : '期末总资产'}
                  </small>
                  <strong>
                    {payload?.total_assets != null ? formatFlexibleNumber(payload.total_assets, 2) : '—'}
                    {payload?.total_assets != null && <span> {currency}</span>}
                  </strong>
                </div>
                {payload?.is_complete_portfolio === false && (
                  <div className="live-fig-block subtle">
                    <small>部分覆盖范围提示（含缺失项）</small>
                    <span>
                      {payload.covered_total_assets != null
                        ? `已覆盖资产 ${formatFlexibleNumber(payload.covered_total_assets, 2)} ${currency} · `
                        : ''}
                      完整总资产暂不可用
                    </span>
                  </div>
                )}
                {payload?.net_flow != null && Number(payload.net_flow) !== 0 && (
                  <div className="live-fig-block subtle">
                    <small>外部净转入（已剔除）</small>
                    <span>
                      {formatSigned(payload.net_flow, 2)} {currency}
                    </span>
                  </div>
                )}
              </>
            )}
          </div>
        </div>

        <div className="live-portfolio-actions">
          {isLiveToday && availableAssets.length > 0 && (
            <button
              type="button"
              className={`secondary small ${isSubView ? 'live-sub-active-btn' : ''}`}
              onClick={() => setSubPickerOpen((v) => !v)}
            >
              {isSubView
                ? `子组合 (${visibleSubPayload?.selected_count ?? selectedKeys.length}/${availableAssets.length}) ${subPickerOpen ? '▴' : '▾'}`
                : `自选子组合 ${subPickerOpen ? '▴' : '▾'}`}
            </button>
          )}
          <div className="choice-segmented" role="group" aria-label="收益与总资产切换">
            <button
              type="button"
              className={chartMetric === 'net_pnl' ? 'choice-active' : ''}
              onClick={() => setChartMetric('net_pnl')}
            >
              {isSubView ? '所选盈亏贡献' : '今日净收益'}
            </button>
            <button
              type="button"
              className={chartMetric === 'total_assets' ? 'choice-active' : ''}
              onClick={() => setChartMetric('total_assets')}
            >
              {isSubView ? '所选合计市值' : '总资产'}
            </button>
          </div>

          {activeModes.includes('estimate') && activeModes.includes('settled') && (
            <div className="choice-segmented" role="group" aria-label="估算与结算口径切换">
              <button
                type="button"
                className={viewMode === 'settled' || (viewMode === 'auto' && activeModeVal === 'settled') ? 'choice-active' : ''}
                onClick={() => setViewMode('settled')}
              >
                最终结算
              </button>
              <button
                type="button"
                className={viewMode === 'estimate' ? 'choice-active' : ''}
                onClick={() => setViewMode('estimate')}
              >
                当时估算
              </button>
            </div>
          )}

          <button
            type="button"
            className="secondary small"
            disabled={refreshing}
            onClick={() => void handleManualRefresh()}
          >
            {refreshing ? '采样中…' : '刷新'}
          </button>
          {onOpenCalendar && (
            <button type="button" className="secondary small" onClick={onOpenCalendar}>
              收益日历 →
            </button>
          )}
          <button
            type="button"
            className="secondary small"
            onClick={() => setCollapsed((v) => !v)}
          >
            {collapsed ? '展开图 ▾' : '收起 ▴'}
          </button>
        </div>
      </div>

      {isLiveToday && subPickerOpen && (
        <div className="live-sub-picker" role="region" aria-label="多选持仓子组合筛选">
          <div className="live-sub-picker-head">
            <div>
              <strong>多选持仓子组合</strong>
              <span className="muted" style={{ fontSize: 11, marginLeft: 8 }}>
                按稳定资产 key 去重 · 逐资产真实采样与历史时点汇率聚合 · 不自动混入未选现金与在途资金
              </span>
            </div>
            <div className="live-sub-picker-btns">
              <button type="button" className="secondary small" onClick={handleSelectAllAssets}>
                全选持仓 ({availableAssets.length})
              </button>
              <button type="button" className="secondary small" onClick={handleClearAssets}>
                清空
              </button>
              <button
                type="button"
                className={isSubView ? 'primary small' : 'secondary small'}
                onClick={handleResetFullPortfolio}
              >
                恢复全组合
              </button>
            </div>
          </div>
          <div className="live-sub-chip-grid">
            {availableAssets.map((a) => {
              const checked = selectedKeySet.has(a.asset_key)
              const disp = resolveAssetDisplay(a.symbol, a.asset_key, profilesByKey)
              return (
                <label
                  key={a.asset_key}
                  className={`live-sub-chip ${checked ? 'checked' : ''} ${a.is_unvalued ? 'unvalued' : ''}`}
                  title={a.is_unvalued && a.unvalued_reason ? a.unvalued_reason : a.asset_key}
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => handleToggleAssetKey(a.asset_key)}
                  />
                  <span className="live-sub-chip-main">
                    <b>{disp.inlineText}</b>
                    <span className="live-sub-chip-meta">
                      {assetTypeBadgeLabel(a.asset_type, a.market)} · {a.currency}
                      {a.is_unvalued
                        ? ' · 待核对/未计价'
                        : a.market_value_display != null
                          ? ` · ${formatFlexibleNumber(a.market_value_display, 2)} ${currency}`
                          : ''}
                    </span>
                  </span>
                </label>
              )
            })}
          </div>
        </div>
      )}

      {isSubView && visibleSubPayload?.has_invalid_selection && (
        <div className="live-stale-warn live-sub-invalid-banner" role="alert">
          <div>
            ⚠ 已选持仓中有 {visibleSubPayload.invalid_selections.length} 项已清仓或不在当前持仓中（
            {visibleSubPayload.invalid_selections.map((x) => x.symbol).join('、')}），已自动排除；建议确认选择。
          </div>
          <div className="live-sub-invalid-actions">
            <button type="button" className="secondary small" onClick={handleCleanInvalidSelections}>
              移除失效项
            </button>
            <button type="button" className="secondary small" onClick={handleResetFullPortfolio}>
              恢复全组合
            </button>
          </div>
        </div>
      )}

      {(error || (isSubView && subError)) && (
        <div className="error" role="alert" style={{ marginTop: 8 }}>
          {isSubView && subError ? subError : error}
        </div>
      )}

      {!collapsed && (
        <>
          <div className="live-hover-strip">
            <div className="live-hover-metrics">
              <span className="live-hover-time">
                {hoveredPoint ? `悬停 ${hoveredPoint.t}` : activePoint ? `最新 ${activePoint.t}` : '00:00'}
                {activePoint?.backfilled ? ' · 可信回补' : ''}
                {activePoint?.gap_before ? ' · 前段缺口已留断点' : ''}
                {activePoint?.is_partial ? ' · 仅已覆盖资产' : ''}
              </span>
              {activePoint && (
                <>
                  <span>
                    国内基金 <b className={pnlToneClass(activePoint.cn_fund)}>{formatSigned(activePoint.cn_fund, 2)}</b>
                  </span>
                  <span>
                    股票/ETF <b className={pnlToneClass(activePoint.equity)}>{formatSigned(activePoint.equity, 2)}</b>
                  </span>
                  <span>
                    加密 <b className={pnlToneClass(activePoint.crypto)}>{formatSigned(activePoint.crypto, 2)}</b>
                  </span>
                  <span>
                    汇率影响 <b className={pnlToneClass(activePoint.fx)}>{formatSigned(activePoint.fx, 2)}</b>
                  </span>
                </>
              )}
              {activePoint?.marker && (
                <span className="live-marker-badge" title={activePoint.marker.detail || ''}>
                  {activePoint.marker.label}：{activePoint.marker.detail}
                </span>
              )}
            </div>
            <div className="live-hover-controls">
              {showChartCanvas && isViewportCustom && (
                <button
                  type="button"
                  className="secondary small live-reset-view-btn"
                  onClick={handleResetViewport}
                  title="恢复完整时间轴视野"
                >
                  恢复全图
                </button>
              )}
              <label className="live-baseline-toggle">
                <input
                  type="checkbox"
                  checked={showNoFundEstLine}
                  onChange={(e) => setShowNoFundEstLine(e.target.checked)}
                />
                <span>叠加「基金维持昨值」虚线</span>
              </label>
            </div>
          </div>

          <div className="live-chart-wrap">
            {isSubView ? (
              (subLoading || !visibleSubPayload) && !subError ? (
                <div className="live-chart-empty muted">正在汇总所选持仓的真实分时数据…</div>
              ) : visibleSubPayload?.status === 'empty_selection' ? (
                <div className="live-chart-empty muted">
                  当前未勾选任何有效持仓，请上方勾选资产，或点击「恢复全组合」。
                </div>
              ) : visibleSubPayload?.status === 'unavailable' ? (
                <div className="live-chart-empty muted">{visibleSubPayload.status_label}</div>
              ) : chartPoints.length === 0 ? (
                <div className="live-chart-empty muted">所选持仓当日暂无可绘制的采样点，请稍候或点击刷新。</div>
              ) : isPartialTotalHidden ? (
                <div className="live-chart-empty muted">
                  所选持仓存在 {visibleSubPayload?.unvalued_items.length ?? 0} 项未计价标的或缺失汇率，合计市值曲线暂不展示；可切换「所选盈亏贡献」查看已覆盖资产的部分贡献。
                </div>
              ) : (
                <div ref={chartBoxRef} className="live-chart-canvas" />
              )
            ) : loading && !payload ? (
              <div className="live-chart-empty muted">正在读取组合实时收益曲线…</div>
            ) : payload?.status === 'preparing' ? (
              <div className="live-chart-empty muted">
                后台正在并行采样组合行情（有界超时保护），完成后将通过实时通道自动呈现…
              </div>
            ) : chartPoints.length === 0 ? (
              <div className="live-chart-empty muted">当日暂无可绘制的采样点，后台自动采样或点击上方刷新。</div>
            ) : isPartialTotalHidden ? (
              <div className="live-chart-empty muted">
                存在 {cov?.unvalued_count ?? 0} 项未计价标的，总资产曲线暂不展示（避免覆盖不全或补齐时出现伪跳变）；可切换「今日净收益」查看当前一致覆盖资产的部分曲线，行情补齐后将自动重建完整曲线。
              </div>
            ) : (
              <div ref={chartBoxRef} className="live-chart-canvas" />
            )}
          </div>
          {chartPoints.length > 0 && !isPartialTotalHidden && <ChartAttribution />}

          {!isSubView && payload?.markers && payload.markers.length > 0 && (
            <div className="live-markers-bar">
              {payload.markers.map((m, i) => (
                <span key={i} className="live-marker-badge">
                  {m.t || ''} {m.label}：{m.detail}
                </span>
              ))}
            </div>
          )}

          {dq && dq.stale_warnings.length > 0 && (
            <div className="live-stale-warn" role="status">
              {dq.stale_warnings.map((w, i) => (
                <div key={i}>⚠ {w}</div>
              ))}
            </div>
          )}

          {dq && dq.calendar_alerts && dq.calendar_alerts.length > 0 && (
            <CalendarAlertBanner
              alerts={dq.calendar_alerts}
              degraded={dq.calendar_degraded}
              onChecked={() => { void fetchOnce(viewMode) }}
              marginTop={6}
            />
          )}

          {isSubView && visibleSubPayload ? (
            <div className="live-coverage-bar">
              <div className="live-coverage-items">
                <span>{visibleSubPayload.scope.label}</span>
                {visibleSubPayload.unvalued_items.length > 0 && (
                  <span className="warn">未计价 <b>{visibleSubPayload.unvalued_items.length}</b> 项</span>
                )}
                {visibleSubPayload.missing_fx_currencies.length > 0 && (
                  <span className="warn">缺少汇率 <b>{visibleSubPayload.missing_fx_currencies.join(' / ')}</b></span>
                )}
                {visibleSubPayload.data_quality.flow_fx_estimated && (
                  <span className="muted">含日内成交汇率估算</span>
                )}
              </div>
              <div className="live-quality-meta muted">
                {viewMode === 'auto' ? '子组合 SSE 增量同步' : '快照模式（不被实时行情污染）'}
                {dq?.latest_quote_at ? ` · 行情时间 ${formatDateTime(dq.latest_quote_at)}` : ''}
                {(dq?.sampled_at || visibleSubPayload.updated_at)
                  ? ` · 采样时间 ${formatDateTime(dq?.sampled_at || visibleSubPayload.updated_at || '')}`
                  : ''}
                {dq?.fx_close_date ? ` · 汇率基准 ${dq.fx_close_date}` : ''}
                {(dq?.backfilled_count ?? 0) > 0 ? ` · 含 ${dq?.backfilled_count} 个可信回补点` : ''}
                {(dq?.gap_segments?.length ?? 0) > 0 && (
                  <span
                    className="live-gap-note"
                    title={dq!.gap_segments!
                      .map((g) => `${g.from_t}–${g.to_t}（缺口 ${Math.round(g.active_sec / 60)} 分钟）`)
                      .join('；')}
                  >
                    {' · '}含 {dq!.gap_segments!.length} 段采样缺口（已留断点）
                  </span>
                )}
              </div>
            </div>
          ) : cov ? (
            <div className="live-coverage-bar">
              <div className="live-coverage-items">
                <span>市场报价 <b>{cov.market_quote_pct}%</b></span>
                <span>联接估算 <b>{cov.feeder_estimate_pct}%</b></span>
                <span>沿用净值 <b>{cov.carry_nav_pct}%</b></span>
                <span>现金 <b>{cov.cash_pct}%</b></span>
                {cov.in_transit_pct && Number(cov.in_transit_pct) > 0 && (
                  <span>在途/应收 <b>{cov.in_transit_pct}%</b></span>
                )}
                {(payload?.pending_verification_count ?? 0) > 0 && (
                  <span className="warn">待核对 <b>{payload?.pending_verification_count}</b> 项</span>
                )}
                {cov.unvalued_count > 0 && (
                  <button
                    type="button"
                    className="link-inline warn"
                    onClick={() => setUnvaluedExpanded((v) => !v)}
                  >
                    未计价 {cov.unvalued_count} 项 {unvaluedExpanded ? '▴' : '▾'}
                  </button>
                )}
              </div>
              <div className="live-quality-meta muted">
                {payload?.data_quality?.recompute_interval_sec != null &&
                payload?.data_quality?.persist_interval_sec != null
                  ? `实时重算/推送 ${payload.data_quality.recompute_interval_sec}s · 历史落盘 ${payload.data_quality.persist_interval_sec}s（${
                      payload.data_quality.crypto_ws_connected
                        ? '加密 WS 实时'
                        : payload.data_quality.crypto_quote_mode === 'polling'
                          ? '加密轮询保底'
                          : '加密待连接'
                    } / 股基 ${payload.data_quality.stock_poll_interval_sec ?? 5}s 查新，免费源仍有上游延迟）`
                  : `后台 ${payload?.data_quality?.sample_interval_sec ?? 30}s 持久化采样`}
                {dq?.latest_quote_at ? ` · 行情时间 ${formatDateTime(dq.latest_quote_at)}` : ''}
                {(dq?.sampled_at || payload?.updated_at)
                  ? ` · 采样时间 ${formatDateTime(dq?.sampled_at || payload?.updated_at || '')}`
                  : ''}
                {dq?.fx_close_date ? ` · 汇率基准 ${dq.fx_close_date}` : ''}
                {(dq?.backfilled_count ?? 0) > 0 ? ` · 含 ${dq?.backfilled_count} 个可信回补点` : ''}
                {(dq?.gap_segments?.length ?? 0) > 0 && (
                  <span
                    className="live-gap-note"
                    title={dq!.gap_segments!
                      .map((g) => `${g.from_t}–${g.to_t}（缺口 ${Math.round(g.active_sec / 60)} 分钟）`)
                      .join('；')}
                  >
                    {' · '}含 {dq!.gap_segments!.length} 段采样缺口（已留断点）
                  </span>
                )}
              </div>
            </div>
          ) : null}

          {isSubView && visibleSubPayload && visibleSubPayload.selected_assets.length > 0 && (
            <div className="live-fund-panel">
              <button
                type="button"
                className="live-fund-summary-btn"
                onClick={() => setSubDetailsExpanded((v) => !v)}
              >
                <span>
                  所选持仓明细（{visibleSubPayload.selected_assets.length} 项，不含未选现金）
                  {visibleSubPayload.total_market_value != null && (
                    <>
                      {' · '}合计市值 <b>{formatFlexibleNumber(visibleSubPayload.total_market_value, 2)} {currency}</b>
                    </>
                  )}
                </span>
                <span className="muted">{subDetailsExpanded ? '收起明细 ▴' : '展开明细 ▾'}</span>
              </button>
              {subDetailsExpanded && (
                <div className="live-fund-table-wrap">
                  <table className="live-fund-table">
                    <thead>
                      <tr>
                        <th>资产</th>
                        <th>口径 / 行情时间</th>
                        <th className="num">当前市值 ({currency})</th>
                        <th className="num">价格盈亏</th>
                        <th className="num">汇率影响</th>
                        <th className="num">今日贡献 ({currency})</th>
                      </tr>
                    </thead>
                    <tbody>
                      {visibleSubPayload.selected_assets.map((row) => {
                        const disp = resolveAssetDisplay(row.symbol, row.asset_key, profilesByKey)
                        return (
                          <tr key={row.asset_key}>
                            <td>
                              <strong>{disp.inlineText}</strong>
                              <div className="muted" style={{ fontSize: 11 }}>
                                {assetTypeBadgeLabel(row.asset_type, row.market)} · {row.currency}
                                {row.weight_pct ? ` · 占所选 ${row.weight_pct}%` : ''}
                              </div>
                            </td>
                            <td>
                              <span className={`live-tier-pill tier-${row.valuation_tier}`}>
                                {row.valuation_label || (row.is_unvalued ? '未计价' : '实时报价')}
                              </span>
                              {row.latest_quote_at && (
                                <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>
                                  行情 {formatDateTime(row.latest_quote_at)}
                                </div>
                              )}
                              {row.warning && (
                                <div className="live-delay-freeze-note">⚠ {row.warning}</div>
                              )}
                            </td>
                            <td className="num">
                              {row.market_value_display != null
                                ? formatFlexibleNumber(row.market_value_display, 2)
                                : '—'}
                            </td>
                            <td className={`num ${pnlToneClass(row.pnl_display)}`}>
                              {row.pnl_display != null ? formatSigned(row.pnl_display, 2) : '—'}
                            </td>
                            <td className={`num ${pnlToneClass(row.fx_pnl_display)}`}>
                              {row.fx_pnl_display != null ? formatSigned(row.fx_pnl_display, 2) : '—'}
                            </td>
                            <td className={`num ${pnlToneClass(row.total_pnl_display)}`}>
                              <strong>
                                {row.total_pnl_display != null ? formatSigned(row.total_pnl_display, 2) : '—'}
                              </strong>
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}

          {!isSubView && unvaluedExpanded && cov && cov.unvalued_items.length > 0 && (
            <div className="live-unvalued-list">
              {cov.unvalued_items.map((u) => (
                <div key={u.asset_key} className="live-unvalued-row">
                  <b>{u.symbol}</b> ({u.currency})
                  {u.known_value ? ` · 已知市值 ${u.known_value}` : ''} — <span className="muted">{u.reason}</span>
                </div>
              ))}
            </div>
          )}

          {!isSubView && fundSum && fundSum.total_count > 0 && (
            <div className="live-fund-panel">
              <button
                type="button"
                className="live-fund-summary-btn"
                onClick={() => setFundsExpanded((v) => !v)}
              >
                <span>
                  国内基金贡献{' '}
                  <b className={pnlToneClass(fundSum.cn_fund_pnl)}>
                    {formatSigned(fundSum.cn_fund_pnl, 2)} {currency}
                  </b>
                  {' · '}
                  {(() => {
                    const parts: string[] = []
                    if (fundSum.feeder_estimate_count > 0) parts.push(`${fundSum.feeder_estimate_count} 只估算`)
                    const closedCnt = fundSum.carry_closed_count ?? 0
                    const waitCnt =
                      fundSum.carry_waiting_count ?? Math.max(0, fundSum.awaiting_nav_count - closedCnt)
                    if (closedCnt > 0) parts.push(`${closedCnt} 只休市沿用净值`)
                    if (waitCnt > 0) parts.push(`${waitCnt} 只待净值`)
                    if (fundSum.official_nav_count > 0) parts.push(`${fundSum.official_nav_count} 只官方净值已确认`)
                    return parts.join('，')
                  })()}
                </span>
                <span className="muted">{fundsExpanded ? '收起明细 ▴' : '展开明细 ▾'}</span>
              </button>

              {fundsExpanded && payload && (
                <div className="live-fund-table-wrap">
                  <table className="live-fund-table">
                    <thead>
                      <tr>
                        <th>基金</th>
                        <th>估值口径 / 目标 ETF</th>
                        <th>估算依据与除息</th>
                        <th>份额来源 / 正式净值日</th>
                        <th className="num">贡献 ({currency})</th>
                      </tr>
                    </thead>
                    <tbody>
                      {payload.fund_details.map((fd) => {
                        const disp = resolveAssetDisplay(fd.symbol, fd.asset_key, profilesByKey)
                        return (
                          <tr key={fd.asset_key}>
                            <td>
                              <strong>{disp.inlineText}</strong>
                              <div className="muted" style={{ fontSize: 11 }}>{fd.fund_code} · 市值 {fd.market_value ?? '—'} {fd.currency}</div>
                            </td>
                            <td>
                              <div className="live-tier-row">
                                <span className={`live-tier-pill tier-${fd.valuation_tier}`}>{fd.valuation_label}</span>
                                {fd.quote_state_label && (
                                  <span
                                    className={`live-quote-state state-${fd.quote_state || 'live'}`}
                                    title={
                                      fd.delay_frozen && fd.quote_lag_sec != null
                                        ? `交易时段行情滞后约 ${Math.round(fd.quote_lag_sec / 60)} 分钟，已冻结估算`
                                        : fd.quote_state_label
                                    }
                                  >
                                    {fd.quote_state_label}
                                  </span>
                                )}
                              </div>
                              {fd.proxy_symbol && (
                                <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>
                                  目标 {fd.proxy_symbol}
                                  {fd.proxy_ratio ? ` × ${fd.proxy_ratio}` : ''}
                                </div>
                              )}
                              <div className="live-time-split muted">
                                <span>
                                  行情时间：
                                  {fd.quote_time || fd.proxy_last_time
                                    ? formatDateTime(fd.quote_time || fd.proxy_last_time || '')
                                    : fd.official_nav_date
                                      ? `${fd.official_nav_date} 官方净值`
                                      : '—'}
                                </span>
                                {(fd.sampled_at || dq?.sampled_at || payload.updated_at) && (
                                  <span>
                                    采样时间：{formatDateTime(fd.sampled_at || dq?.sampled_at || payload.updated_at || '')}
                                  </span>
                                )}
                              </div>
                              {fd.delay_frozen && fd.warning && (
                                <div className="live-delay-freeze-note">⚠ {fd.warning}</div>
                              )}
                            </td>
                            <td>
                              <div style={{ fontSize: 12 }}>{fd.basis_text}</div>
                              {fd.ex_div_amount && (
                                <div className="live-exdiv-note">
                                  已做除息校正 +{fd.ex_div_amount}（{fd.ex_div_source || '核验'}，不计入个人现金）
                                  {fd.ex_div_evidence_url && (
                                    <>
                                      {' · '}
                                      <a href={fd.ex_div_evidence_url} target="_blank" rel="noreferrer">
                                        公告依据
                                      </a>
                                    </>
                                  )}
                                </div>
                              )}
                              {fd.settlement_delta && Number(fd.settlement_delta) !== 0 && (
                                <div className="muted" style={{ fontSize: 11 }}>
                                  晚间净值校正差额：{formatSigned(fd.settlement_delta, 4)} {fd.currency}
                                </div>
                              )}
                            </td>
                            <td>
                              <div style={{ fontSize: 12 }}>{shareBasisLabel(fd.quantity_basis)}</div>
                              <div className="muted" style={{ fontSize: 11 }}>
                                份额 {fd.quantity ? formatFlexibleNumber(fd.quantity, 4) : '—'} · 净值日 {fd.official_nav_date || '—'}
                              </div>
                            </td>
                            <td className={`num ${pnlToneClass(fd.pnl_display ?? fd.pnl)}`}>
                              <strong>
                                {fd.pnl_display != null ? formatSigned(fd.pnl_display, 2) : fd.pnl != null ? formatSigned(fd.pnl, 2) : '—'}
                              </strong>
                              {fd.currency !== currency && fd.pnl != null && (
                                <div className="muted" style={{ fontSize: 11 }}>
                                  原币 {formatSigned(fd.pnl, 2)} {fd.currency}
                                </div>
                              )}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>

                  {payload.feeder_error_review && payload.feeder_error_review.items.length > 0 && (
                    <div className="live-feeder-review-section">
                      <div className="live-feeder-review-head">
                        <div>
                          <strong>近 {payload.feeder_error_review.window_days} 日联接基金估算偏差复盘</strong>
                          <span className="live-review-tag">单位：{payload.feeder_error_review.unit_label}（pp）</span>
                          <span className="live-review-tag">保留模型系数 · 不自动调参</span>
                        </div>
                        <span className="muted" style={{ fontSize: 11 }}>
                          {payload.feeder_error_review.note}
                        </span>
                      </div>
                      <table className="live-fund-table live-feeder-review-table">
                        <thead>
                          <tr>
                            <th>基金 / 目标 ETF</th>
                            <th>样本与来源</th>
                            <th>除息修正偏差（百分点）</th>
                            <th>最大绝对误差 / 日期</th>
                            <th>原始价 vs 除息修正对比</th>
                          </tr>
                        </thead>
                        <tbody>
                          {payload.feeder_error_review.items.map((item) => {
                            const disp = resolveAssetDisplay(item.symbol, item.asset_key, profilesByKey)
                            return (
                              <tr key={item.asset_key}>
                                <td>
                                  <strong>{disp.inlineText}</strong>
                                  <div className="muted" style={{ fontSize: 11 }}>
                                    {item.fund_code}
                                    {item.proxy_symbol ? ` · ${item.proxy_symbol}` : ''}
                                    {item.model_ratio ? ` · 系数 ${item.model_ratio}` : ''}
                                  </div>
                                </td>
                                {item.status !== 'ready' ? (
                                  <td colSpan={4} className="muted" style={{ fontSize: 12 }}>
                                    <span className="live-review-source-pill source-none">{item.source_label}</span>{' '}
                                    {item.reason || '暂无有效样本'}
                                    {item.skipped_conflict_count > 0 && (
                                      <span style={{ marginLeft: 6 }}>
                                        （已跳过 {item.skipped_conflict_count} 日日线/盘中冲突）
                                      </span>
                                    )}
                                  </td>
                                ) : (
                                  <>
                                    <td>
                                      <div>
                                        <b>{item.sample_count}</b> 日
                                      </div>
                                      <div style={{ marginTop: 2 }}>
                                        <span className={`live-review-source-pill source-${item.source_mode}`}>
                                          {item.source_label}
                                        </span>
                                      </div>
                                      {item.skipped_conflict_count > 0 && (
                                        <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>
                                          跳过 {item.skipped_conflict_count} 日冲突
                                        </div>
                                      )}
                                    </td>
                                    <td>
                                      <div>
                                        平均绝对误差 <b>{item.mean_abs_error_pp}</b> 百分点
                                      </div>
                                      <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>
                                        方向：{item.bias_label}
                                      </div>
                                    </td>
                                    <td>
                                      <div>
                                        <b>{item.max_abs_error_pp}</b> 百分点
                                        {item.max_error_signed_pp && (
                                          <span className="muted" style={{ fontSize: 11 }}>
                                            {' '}({Number(item.max_error_signed_pp) > 0 ? `+${item.max_error_signed_pp}` : item.max_error_signed_pp})
                                          </span>
                                        )}
                                      </div>
                                      <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>
                                        日期：{item.max_abs_error_date || '—'}
                                      </div>
                                    </td>
                                    <td>
                                      <div style={{ fontSize: 12 }}>
                                        原始 MAE <b>{item.raw_mean_abs_error_pp}</b> vs 修正 <b>{item.mean_abs_error_pp}</b> pp
                                      </div>
                                      <div className="muted" style={{ fontSize: 11, marginTop: 2 }}>
                                        原始最大 {item.raw_max_abs_error_pp} pp（{item.raw_max_abs_error_date || '—'}）
                                      </div>
                                      {item.ex_div_sample_count > 0 && (
                                        <div className="live-exdiv-note">
                                          含 {item.ex_div_sample_count} 个除息样本日
                                          {item.ex_div_mae_delta_pp && Number(item.ex_div_mae_delta_pp) > 0
                                            ? ` · 除息修正降低 MAE ${item.ex_div_mae_delta_pp} 百分点`
                                            : ''}
                                        </div>
                                      )}
                                    </td>
                                  </>
                                )}
                              </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </>
      )}
    </section>
  )
}
