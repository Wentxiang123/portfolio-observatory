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
  type UTCTimestamp,
} from 'lightweight-charts'
import { ChartAttribution } from './ChartAttribution'
import { api, parseApiError } from './api'
import { formatDateTime, formatFlexibleNumber, formatSigned } from './holdings'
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

export type LivePortfolioPayload = {
  date: string
  is_today: boolean
  display_currency: string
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
    max_push_interval_sec: number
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

  const chartBoxRef = useRef<HTMLDivElement | null>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const mainSeriesListRef = useRef<ISeriesApi<'Area'>[]>([])
  const baseSeriesListRef = useRef<ISeriesApi<'Line'>[]>([])
  const pointByTsRef = useRef<Map<number, LivePoint>>(new Map())
  const lastSeqRef = useRef<number>(0)
  const lastDateRef = useRef<string>('')
  const lastCurveVersionRef = useRef<number>(0)

  const currency = (displayCurrency || 'CNY').toUpperCase()
  const isLiveToday = !dateOverride

  const mergeIncrementalSnapshot = useCallback((incoming: LivePortfolioPayload) => {
    setPayload((prev) => {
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
      if (
        incoming.replace_points ||
        dateChanged ||
        seqReset ||
        versionChanged ||
        coverageChanged ||
        prev.status === 'preparing'
      ) {
        lastSeqRef.current = incoming.seq || 0
        lastDateRef.current = incoming.date || ''
        if (incoming.curve_version != null) lastCurveVersionRef.current = incoming.curve_version
        return incoming
      }
      const bySeq = new Map<number, LivePoint>()
      for (const p of prev.points) bySeq.set(p.seq, p)
      for (const p of incoming.points) bySeq.set(p.seq, p)
      const mergedPoints = Array.from(bySeq.values()).sort((a, b) => a.ts - b.ts || a.seq - b.seq)
      lastSeqRef.current = Math.max(incoming.seq || 0, lastSeqRef.current)
      lastDateRef.current = incoming.date || lastDateRef.current
      if (incoming.curve_version != null) lastCurveVersionRef.current = incoming.curve_version
      return {
        ...incoming,
        points: mergedPoints,
      }
    })
  }, [])

  const fetchOnce = useCallback(
    async (modeArg: 'auto' | 'estimate' | 'settled') => {
      const qs = new URLSearchParams({
        display_currency: currency,
        mode: modeArg,
      })
      if (dateOverride) {
        qs.set('date', dateOverride)
        qs.set('allow_sample', 'false')
      }
      const res = await api<LivePortfolioPayload>(`/portfolio/live-pnl?${qs.toString()}`)
      lastSeqRef.current = res.seq || 0
      lastDateRef.current = res.date || ''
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
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null
    let retryMs = 3000

    lastSeqRef.current = 0
    lastDateRef.current = ''
    lastCurveVersionRef.current = 0
    pointByTsRef.current.clear()

    const stopPolling = () => {
      if (pollTimer) {
        clearInterval(pollTimer)
        pollTimer = null
      }
    }

    const startPolling = () => {
      if (pollTimer || cancelled || !isLiveToday) return
      pollTimer = setInterval(() => {
        if (cancelled) return
        void api<LivePortfolioPayload>(
          `/portfolio/live-pnl?display_currency=${encodeURIComponent(currency)}&mode=${viewMode}`,
        )
          .then((res) => {
            if (!cancelled) mergeIncrementalSnapshot(res)
          })
          .catch(() => {})
      }, 30000)
    }

    const connectSse = () => {
      if (cancelled || !isLiveToday || viewMode !== 'auto') return
      if (es) {
        es.close()
        es = null
      }
      const clientDateParam = lastDateRef.current ? `&client_date=${encodeURIComponent(lastDateRef.current)}` : ''
      const curveVerParam = lastCurveVersionRef.current > 0 ? `&client_curve_version=${lastCurveVersionRef.current}` : ''
      const url = `/api/portfolio/live-pnl/stream?display_currency=${encodeURIComponent(currency)}&after_seq=${lastSeqRef.current}${clientDateParam}${curveVerParam}`
      try {
        es = new EventSource(url)
        es.addEventListener('snapshot', (ev) => {
          if (cancelled) return
          try {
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
        await fetchOnce(viewMode)
      } catch (err) {
        if (!cancelled) setError(parseApiError(err).message)
      } finally {
        if (!cancelled) {
          setLoading(false)
          if (isLiveToday && viewMode === 'auto') {
            connectSse()
          } else {
            setConnState('static')
          }
        }
      }
    })()

    return () => {
      cancelled = true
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
    const pts = payload?.points || []
    const byTs = new Map<number, LivePoint>()
    for (const p of pts) {
      byTs.set(p.ts, p)
    }
    return Array.from(byTs.values()).sort((a, b) => a.ts - b.ts)
  }, [payload?.points])

  const isPartialTotalHidden = chartMetric === 'total_assets' && payload?.is_complete_portfolio === false
  const showChartCanvas =
    !collapsed && !(loading && !payload) && payload?.status !== 'preparing' && chartPoints.length > 0 && !isPartialTotalHidden

  // Initialize and update Lightweight Charts instance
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

    chartRef.current = chart
    mainSeriesListRef.current = []
    baseSeriesListRef.current = []

    const ro = new ResizeObserver(() => {
      if (chartBoxRef.current) {
        chart.applyOptions({ width: chartBoxRef.current.clientWidth })
      }
    })
    ro.observe(container)

    return () => {
      ro.disconnect()
      mainSeriesListRef.current = []
      baseSeriesListRef.current = []
      chart.remove()
      chartRef.current = null
    }
  }, [showChartCanvas, compact])

  // Render independent AreaSeries / LineSeries per contiguous segment across genuine sampling gaps
  // (Lightweight Charts walkLine skips whitespace rows and still connects adjacent valid points,
  // so separate series per segment guarantees true visual breaks for both main area & dashed baseline!)
  useEffect(() => {
    const chart = chartRef.current
    if (!showChartCanvas || !chart) return

    // Remove previous segment series cleanly before rebuilding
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

    const map = new Map<number, LivePoint>()
    const mainSegments: AreaData<UTCTimestamp>[][] = []
    const baseSegments: LineData<UTCTimestamp>[][] = []
    let curMainSeg: AreaData<UTCTimestamp>[] = []
    let curBaseSeg: LineData<UTCTimestamp>[] = []
    let lastNumericVal = 0

    for (const pt of chartPoints) {
      map.set(pt.ts, pt)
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

    const lastVal = lastNumericVal
    const openVal = payload?.opening_total != null ? Number(payload.opening_total) : Number.NaN
    const isNeg = chartMetric === 'net_pnl' ? lastVal < 0 : Number.isFinite(openVal) && lastVal < openVal
    const stroke = isNeg ? '#b83b36' : '#1f6f50'
    const topColor = isNeg ? 'rgba(184, 59, 54, 0.20)' : 'rgba(31, 111, 80, 0.22)'
    const bottomColor = isNeg ? 'rgba(184, 59, 54, 0.01)' : 'rgba(31, 111, 80, 0.01)'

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
      if (isLastSeg) {
        const refVal = chartMetric === 'net_pnl' ? 0 : openVal
        if (Number.isFinite(refVal)) {
          area.createPriceLine({
            price: refVal,
            color: 'rgba(100, 116, 139, 0.55)',
            lineWidth: 1,
            lineStyle: LineStyle.Dashed,
            axisLabelVisible: true,
            title: chartMetric === 'net_pnl' ? '零线' : '零点期初',
          })
        }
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

    chart.timeScale().fitContent()
  }, [chartMetric, chartPoints, payload?.opening_total, showChartCanvas, showNoFundEstLine])

  const activePoint = hoveredPoint ?? (chartPoints.length > 0 ? chartPoints[chartPoints.length - 1] : null)
  const connLabel =
    connState === 'live'
      ? 'SSE 实时同步'
      : connState === 'reconnecting'
        ? '重连中（轮询保底）'
        : connState === 'connecting'
          ? '连接中…'
          : '历史快照'

  const fundSum = payload?.fund_summary
  const cov = payload?.coverage
  const dq = payload?.data_quality

  return (
    <section className="card live-portfolio-card" aria-label="今日组合实时收益图">
      <div className="live-portfolio-head">
        <div>
          <div className="live-portfolio-eyebrow-row">
            <span className="eyebrow">
              {dateOverride ? `组合日内曲线 · ${dateOverride}` : '今日组合 · 北京时间'}
            </span>
            <span className={`live-conn-pill conn-${connState}`}>{connLabel}</span>
            {payload?.status_label && (
              <span className={`live-status-pill status-${payload.status}`}>{payload.status_label}</span>
            )}
          </div>
          <div className="live-portfolio-figures">
            <div className="live-fig-block">
              <small>
                {payload?.is_complete_portfolio === false
                  ? '全组合净收益（含缺失项，暂不可用）'
                  : payload?.is_today
                    ? '预估净收益'
                    : '当日净收益'}
              </small>
              <strong className={pnlToneClass(payload?.net_pnl)}>
                {payload?.net_pnl != null ? formatSigned(payload.net_pnl, 2) : '—'}
                {payload?.net_pnl != null && <span> {currency}</span>}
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
            {payload?.is_complete_portfolio === false && payload.covered_price_pnl != null && (
              <div className="live-fig-block subtle">
                <small>已覆盖资产部分损益（不含缺失项）</small>
                <span className={pnlToneClass(payload.covered_net_pnl ?? payload.covered_price_pnl)}>
                  {formatSigned(payload.covered_net_pnl ?? payload.covered_price_pnl, 2)} {currency}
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
          </div>
        </div>

        <div className="live-portfolio-actions">
          <div className="choice-segmented" role="group" aria-label="收益与总资产切换">
            <button
              type="button"
              className={chartMetric === 'net_pnl' ? 'choice-active' : ''}
              onClick={() => setChartMetric('net_pnl')}
            >
              今日净收益
            </button>
            <button
              type="button"
              className={chartMetric === 'total_assets' ? 'choice-active' : ''}
              onClick={() => setChartMetric('total_assets')}
            >
              总资产
            </button>
          </div>

          {payload && payload.available_modes.includes('estimate') && payload.available_modes.includes('settled') && (
            <div className="choice-segmented" role="group" aria-label="估算与结算口径切换">
              <button
                type="button"
                className={viewMode === 'settled' || (viewMode === 'auto' && payload.mode === 'settled') ? 'choice-active' : ''}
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

      {error && (
        <div className="error" role="alert" style={{ marginTop: 8 }}>
          {error}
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
            <label className="live-baseline-toggle">
              <input
                type="checkbox"
                checked={showNoFundEstLine}
                onChange={(e) => setShowNoFundEstLine(e.target.checked)}
              />
              <span>叠加「基金维持昨值」虚线</span>
            </label>
          </div>

          <div className="live-chart-wrap">
            {loading && !payload ? (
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

          {payload?.markers && payload.markers.length > 0 && (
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

          {cov && (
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
                后台 {dq?.sample_interval_sec ?? 60}s 自动采样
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
          )}

          {unvaluedExpanded && cov && cov.unvalued_items.length > 0 && (
            <div className="live-unvalued-list">
              {cov.unvalued_items.map((u) => (
                <div key={u.asset_key} className="live-unvalued-row">
                  <b>{u.symbol}</b> ({u.currency})
                  {u.known_value ? ` · 已知市值 ${u.known_value}` : ''} — <span className="muted">{u.reason}</span>
                </div>
              ))}
            </div>
          )}

          {fundSum && fundSum.total_count > 0 && (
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
