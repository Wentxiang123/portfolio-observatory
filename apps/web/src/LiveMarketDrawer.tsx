import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AreaSeries,
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  HistogramSeries,
  LineStyle,
  createChart,
  type IChartApi,
  type ISeriesApi,
  type UTCTimestamp,
} from 'lightweight-charts'
import { ChartAttribution } from './ChartAttribution'
import { api } from './api'
import { formatDateTime, formatFlexibleNumber } from './holdings'

type BarPoint = {
  time: number | string
  open: number
  high: number
  low: number
  close: number
  volume: number | null
}

type MarketChartPayload = {
  asset_key: string
  symbol: string
  asset_type: 'stock' | 'etf' | 'crypto'
  market: string
  currency: string
  timezone: string
  provider: string
  provider_symbol: string
  source: string
  range: string
  interval: string
  adjusted: string
  market_state: 'open' | 'closed' | 'lunch'
  market_state_label: string
  session_date: string | null
  delay_label: string
  benchmark_kind: 'prev_close' | 'rolling_24h'
  benchmark_price: string | null
  latest_price: string | null
  official_close?: string | null
  last_minute_price?: string | null
  price_basis?: 'official_close' | 'last_bar'
  change: string | null
  change_pct: string | null
  as_of: string | null
  received_at: string | null
  degraded: boolean
  stale_reason: string | null
  from_cache: boolean
  holding: {
    value: string | null
    quantity: string | null
    avg_cost: string | null
    cost_is_estimated: boolean
    as_of: string | null
  }
  bars: BarPoint[]
}

type MarketSnapshotPayload = {
  asset_key: string
  price: string | null
  benchmark_price: string | null
  change: string | null
  change_pct: string | null
  as_of: string | null
  received_at: string | null
  source: string
  market_state: 'open' | 'closed' | 'lunch'
  market_state_label: string
  delay_label: string
  degraded: boolean
  stale_reason: string | null
}

type RangeKey = '1d' | '5d' | '1mo' | '6mo' | '1y'
const RANGE_OPTIONS: { key: RangeKey; label: string; interval: string }[] = [
  { key: '1d', label: '分时', interval: '1m' },
  { key: '5d', label: '5日', interval: '5m' },
  { key: '1mo', label: '1月', interval: '1d' },
  { key: '6mo', label: '6月', interval: '1d' },
  { key: '1y', label: '1年', interval: '1d' },
]

function formatBarTimeInTz(barTime: number | string, tz: string, includeDate: boolean): string {
  if (typeof barTime === 'string') return barTime
  try {
    const dt = new Date(barTime * 1000)
    return dt.toLocaleString('zh-CN', {
      timeZone: tz,
      hour12: false,
      ...(includeDate ? { year: 'numeric', month: '2-digit', day: '2-digit' } : {}),
      hour: '2-digit',
      minute: '2-digit',
    })
  } catch {
    return new Date(barTime * 1000).toISOString()
  }
}

function signedPrice(val: string | null | undefined, digits = 4): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const f = formatFlexibleNumber(val, digits)
  return n > 0 ? `+${f}` : f
}

function signedPct(val: string | null | undefined): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const pct = (n * 100).toFixed(2)
  return n > 0 ? `+${pct}%` : `${pct}%`
}

function toneClass(val: string | null | undefined): string {
  if (val == null || val === '') return ''
  const n = Number(val)
  if (!Number.isFinite(n) || n === 0) return ''
  return n > 0 ? 'up' : 'down'
}

export function LiveMarketDrawer({
  assetKey,
  displayName,
  onClose,
}: {
  assetKey: string
  displayName?: string
  onClose: () => void
}) {
  const [rangeKey, setRangeKey] = useState<RangeKey>('1d')
  const [chartType, setChartType] = useState<'line' | 'candle'>('line')
  const [data, setData] = useState<MarketChartPayload | null>(null)
  const [liveQuote, setLiveQuote] = useState<MarketSnapshotPayload | null>(null)
  const [connState, setConnState] = useState<'waiting' | 'live' | 'reconnecting' | 'polling' | 'closed' | 'degraded'>('waiting')
  const [streamNotice, setStreamNotice] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [hoverBar, setHoverBar] = useState<BarPoint | null>(null)
  const [latestBar, setLatestBar] = useState<(BarPoint & { forming?: boolean }) | null>(null)

  const reqSeqRef = useRef(0)
  const chartContainerRef = useRef<HTMLDivElement | null>(null)
  const chartApiRef = useRef<IChartApi | null>(null)
  const mainSeriesRef = useRef<ISeriesApi<'Area'> | ISeriesApi<'Candlestick'> | null>(null)
  const volSeriesRef = useRef<ISeriesApi<'Histogram'> | null>(null)
  const lastBarRef = useRef<BarPoint | null>(null)
  const barsByTimeRef = useRef<Map<number | string, BarPoint>>(new Map())
  const closeBtnRef = useRef<HTMLButtonElement | null>(null)

  // Close on Esc and restore focus cleanly
  useEffect(() => {
    const prevFocus = document.activeElement as HTMLElement | null
    closeBtnRef.current?.focus()
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      prevFocus?.focus?.()
    }
  }, [onClose])

  const loadChart = useCallback(async (targetKey: string, targetRange: RangeKey, forceRefresh = false, silent = false) => {
    const seq = ++reqSeqRef.current
    if (!silent) {
      setLoading(true)
      setError('')
      setHoverBar(null)
    }
    if (!forceRefresh && !silent) {
      setData(null)
      setLiveQuote(null)
      setLatestBar(null)
    }
    try {
      const opt = RANGE_OPTIONS.find((o) => o.key === targetRange) ?? RANGE_OPTIONS[0]
      const qs = new URLSearchParams({
        asset_key: targetKey,
        range: opt.key,
        interval: opt.interval,
      })
      if (forceRefresh) qs.set('refresh', 'true')
      const res = await api<MarketChartPayload>(`/market/chart?${qs.toString()}`)
      if (seq !== reqSeqRef.current) return
      setData(res)
      const tail = res.bars.length ? res.bars[res.bars.length - 1] : null
      // Preserve newer live tick if silent reconciliation arrived while a newer forming bar exists
      if (silent && lastBarRef.current && tail && typeof lastBarRef.current.time === 'number' && typeof tail.time === 'number' && lastBarRef.current.time > tail.time) {
        setLatestBar({ ...lastBarRef.current, forming: true })
      } else {
        lastBarRef.current = tail
        setLatestBar(tail)
      }
    } catch (e) {
      if (seq !== reqSeqRef.current || silent) return
      setError(e instanceof Error ? e.message : '加载站内行情失败')
    } finally {
      if (seq === reqSeqRef.current && !silent) setLoading(false)
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    const timer = window.setTimeout(() => {
      if (!cancelled) void loadChart(assetKey, rangeKey, false)
    }, 0)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [assetKey, loadChart, rangeKey])

  // Subscribe to SSE /api/market/stream; fallback to snapshot polling on SSE disconnect
  useEffect(() => {
    let closed = false
    let pollTimer: ReturnType<typeof setInterval> | null = null
    queueMicrotask(() => {
      if (closed) return
      setConnState('waiting')
      setStreamNotice(null)
    })

    const activeInterval = (RANGE_OPTIONS.find((o) => o.key === rangeKey) ?? RANGE_OPTIONS[0]).interval

    const applyIncrementalBar = (barEv: { asset_key: string; interval?: string; time: number; price: number }) => {
      if (closed || barEv.asset_key !== assetKey) return
      if (barEv.interval && barEv.interval !== activeInterval) return
      const priceNum = Number(barEv.price)
      if (!Number.isFinite(priceNum) || priceNum <= 0 || !mainSeriesRef.current) return
      const last = lastBarRef.current
      if (last && typeof last.time === 'string') return // Daily bars reconciled via history, not intraday tick
      const lastTimeNum = typeof last?.time === 'number' ? last.time : 0
      const rolledToNewBar = Boolean(last && barEv.time > lastTimeNum)
      let nextBar: BarPoint
      if (!last || barEv.time > lastTimeNum) {
        nextBar = {
          time: barEv.time,
          open: priceNum,
          high: priceNum,
          low: priceNum,
          close: priceNum,
          volume: null,
        }
      } else if (barEv.time === lastTimeNum) {
        nextBar = {
          ...last,
          close: priceNum,
          high: Math.max(last.high, priceNum),
          low: Math.min(last.low, priceNum),
        }
      } else {
        return
      }
      lastBarRef.current = nextBar
      barsByTimeRef.current.set(nextBar.time, nextBar)
      setLatestBar({ ...nextBar, forming: true })
      try {
        if (chartType === 'line') {
          ;(mainSeriesRef.current as ISeriesApi<'Area'>).update({
            time: nextBar.time as UTCTimestamp,
            value: nextBar.close,
          })
        } else {
          ;(mainSeriesRef.current as ISeriesApi<'Candlestick'>).update({
            time: nextBar.time as UTCTimestamp,
            open: nextBar.open,
            high: nextBar.high,
            low: nextBar.low,
            close: nextBar.close,
          })
        }
      } catch {
        // Ignore if series is rebuilding
      }
      // When a new bar forms, silently reconcile previous bar's true OHLCV from historical candles
      if (rolledToNewBar && (rangeKey === '1d' || rangeKey === '5d')) {
        void loadChart(assetKey, rangeKey, true, true)
      }
    }

    let latestQuoteTsMs = 0
    let pollGen = 0
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null
    let sseBackoffMs = 2000
    let sseActive = false
    let wsMode = false
    let es: EventSource | null = null
    const qs = new URLSearchParams({ asset_key: assetKey, interval: activeInterval })

    const parseIsoMs = (iso: string | null | undefined): number => {
      if (!iso) return 0
      const ms = Date.parse(iso)
      return Number.isFinite(ms) ? ms : 0
    }

    const applySnapshot = (snap: MarketSnapshotPayload, fromWsPush: boolean) => {
      if (closed || snap.asset_key !== assetKey) return
      const snapTsMs = parseIsoMs(snap.as_of)
      // Prevent stale/older snapshot responses from overwriting newer real-time quotes
      if (!fromWsPush && snapTsMs > 0 && latestQuoteTsMs > 0 && snapTsMs < latestQuoteTsMs) {
        return
      }
      if (snapTsMs > latestQuoteTsMs) {
        latestQuoteTsMs = snapTsMs
      }
      setLiveQuote(snap)
      if (snap.degraded) {
        setConnState('degraded')
      } else if (snap.market_state !== 'open') {
        setConnState('closed')
      } else if (fromWsPush && snap.price != null) {
        setConnState('live')
        setStreamNotice(null)
      } else {
        setConnState('polling')
      }
    }

    const stopPolling = () => {
      pollGen += 1
      if (pollTimer) {
        clearInterval(pollTimer)
        pollTimer = null
      }
    }

    const startPolling = () => {
      if (closed || pollTimer || sseActive) return
      const myGen = ++pollGen
      setConnState('polling')
      const pollOnce = async () => {
        if (closed || sseActive || myGen !== pollGen) return
        try {
          const snapQs = new URLSearchParams({ asset_key: assetKey })
          const snap = await api<MarketSnapshotPayload>(`/market/snapshot?${snapQs.toString()}`)
          if (closed || sseActive || myGen !== pollGen) return
          applySnapshot(snap, false)
          if (snap.market_state === 'open' && !snap.degraded && snap.price != null) {
            const step = rangeKey === '5d' ? 300 : 60
            const tsSec = snap.as_of ? Math.floor(Date.parse(snap.as_of) / 1000) : Math.floor(Date.now() / 1000)
            if (Number.isFinite(tsSec) && tsSec > 0) {
              applyIncrementalBar({
                asset_key: snap.asset_key,
                interval: activeInterval,
                time: Math.floor(tsSec / step) * step,
                price: Number(snap.price),
              })
            }
          }
        } catch {
          if (!closed && !sseActive && myGen === pollGen) setConnState('degraded')
        }
      }
      void pollOnce()
      pollTimer = setInterval(() => { void pollOnce() }, 20000)
    }

    const scheduleReconnect = () => {
      if (closed || reconnectTimer) return
      const delay = sseBackoffMs + Math.floor(Math.random() * 800)
      sseBackoffMs = Math.min(30000, sseBackoffMs * 2)
      reconnectTimer = setTimeout(() => {
        reconnectTimer = null
        if (!closed) connectSse()
      }, delay)
    }

    const connectSse = () => {
      if (closed) return
      if (es) {
        es.close()
        es = null
      }
      wsMode = false
      try {
        const nextEs = new EventSource(`/api/market/stream?${qs.toString()}`)
        es = nextEs
        nextEs.addEventListener('status', (ev) => {
          if (closed || es !== nextEs) return
          sseActive = true
          sseBackoffMs = 2000
          stopPolling()
          try {
            const st = JSON.parse((ev as MessageEvent).data) as { mode?: string; degraded?: boolean; error?: string }
            wsMode = st.mode === 'websocket' && !st.degraded
            setStreamNotice(st.error || null)
            if (st.mode === 'reconnecting') setConnState('reconnecting')
            else if (st.degraded) setConnState('degraded')
            else if (st.mode === 'closed') setConnState('closed')
            else if (st.mode === 'polling') setConnState('polling')
            else setConnState('waiting')
          } catch {
            setConnState('waiting')
            setStreamNotice(null)
          }
        })
        nextEs.addEventListener('quote', (ev) => {
          if (closed || es !== nextEs) return
          sseActive = true
          sseBackoffMs = 2000
          stopPolling()
          try {
            const snap = JSON.parse((ev as MessageEvent).data) as MarketSnapshotPayload
            applySnapshot(snap, wsMode)
          } catch {
            // Ignore malformed event
          }
        })
        nextEs.addEventListener('bar', (ev) => {
          if (closed || es !== nextEs) return
          try {
            const barEv = JSON.parse((ev as MessageEvent).data) as {
              asset_key: string
              interval?: string
              time: number
              price: number
            }
            applyIncrementalBar(barEv)
          } catch {
            // Ignore malformed bar event
          }
        })
        nextEs.onerror = () => {
          if (closed || es !== nextEs) return
          sseActive = false
          wsMode = false
          nextEs.close()
          es = null
          setStreamNotice('本机实时推送断开，已启用备用轮询保底并自动重连…')
          startPolling()
          scheduleReconnect()
        }
      } catch {
        sseActive = false
        startPolling()
        scheduleReconnect()
      }
    }

    connectSse()

    return () => {
      closed = true
      sseActive = false
      stopPolling()
      if (reconnectTimer) {
        clearTimeout(reconnectTimer)
        reconnectTimer = null
      }
      if (es) {
        es.close()
        es = null
      }
    }
  }, [assetKey, chartType, loadChart, rangeKey])

  // Render & manage Lightweight Charts instance
  useEffect(() => {
    const container = chartContainerRef.current
    if (!container || !data || !data.bars.length) return

    const chart = createChart(container, {
      width: container.clientWidth,
      height: 320,
      layout: {
        attributionLogo: false,
        background: { type: ColorType.Solid, color: '#ffffff' },
        textColor: '#3f3f46',
        fontFamily: '"Segoe UI Variable Text", "Noto Sans SC", "Microsoft YaHei UI", sans-serif',
      },
      grid: {
        vertLines: { color: '#f2efe9' },
        horzLines: { color: '#e9e5dc' },
      },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: '#d5d0c3' },
      localization: {
        timeFormatter: (time: number | string) =>
          typeof time === 'string' ? time : `${formatBarTimeInTz(time, 'Asia/Shanghai', rangeKey !== '1d')} 北京`,
      },
      timeScale: {
        borderColor: '#d5d0c3',
        timeVisible: rangeKey === '1d' || rangeKey === '5d',
        secondsVisible: false,
        tickMarkFormatter: (time: number | string) =>
          typeof time === 'string' ? time : formatBarTimeInTz(time, 'Asia/Shanghai', rangeKey !== '1d'),
      },
    })
    chartApiRef.current = chart

    const barsByTime = new Map<number | string, BarPoint>()
    for (const b of data.bars) barsByTime.set(b.time, b)
    barsByTimeRef.current = barsByTime

    let mainSeries: ISeriesApi<'Area'> | ISeriesApi<'Candlestick'>
    if (chartType === 'line') {
      const isUp = Number(data.change ?? 0) >= 0
      const lineColor = isUp ? '#059669' : '#e11d48'
      mainSeries = chart.addSeries(AreaSeries, {
        lineColor,
        topColor: isUp ? 'rgba(5, 150, 105, 0.22)' : 'rgba(225, 29, 72, 0.20)',
        bottomColor: 'rgba(255, 255, 255, 0.0)',
        lineWidth: 2,
      })
      mainSeries.setData(
        data.bars.map((b) => ({ time: b.time as UTCTimestamp, value: b.close })),
      )
    } else {
      mainSeries = chart.addSeries(CandlestickSeries, {
        upColor: '#059669',
        downColor: '#e11d48',
        borderVisible: false,
        wickUpColor: '#059669',
        wickDownColor: '#e11d48',
      })
      mainSeries.setData(
        data.bars.map((b) => ({
          time: b.time as UTCTimestamp,
          open: b.open,
          high: b.high,
          low: b.low,
          close: b.close,
        })),
      )
    }
    mainSeriesRef.current = mainSeries

    // Optional verified cost price line (same currency, unadjusted)
    const avgCostNum = data.holding?.avg_cost != null ? Number(data.holding.avg_cost) : NaN
    if (Number.isFinite(avgCostNum) && avgCostNum > 0) {
      mainSeries.createPriceLine({
        price: avgCostNum,
        color: '#0f766e',
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: data.holding.cost_is_estimated ? '估算成本' : '持仓成本',
      })
    }

    // Volume histogram when reliable volume exists
    const hasVol = data.bars.some((b) => b.volume != null && b.volume > 0)
    if (hasVol) {
      const volSeries = chart.addSeries(HistogramSeries, {
        priceFormat: { type: 'volume' },
        priceScaleId: '',
      })
      volSeries.priceScale().applyOptions({
        scaleMargins: { top: 0.8, bottom: 0 },
      })
      volSeries.setData(
        data.bars.map((b) => ({
          time: b.time as UTCTimestamp,
          value: b.volume ?? 0,
          color: b.close >= b.open ? 'rgba(5, 150, 105, 0.28)' : 'rgba(225, 29, 72, 0.28)',
        })),
      )
      volSeriesRef.current = volSeries
    } else {
      volSeriesRef.current = null
    }

    chart.timeScale().fitContent()

    chart.subscribeCrosshairMove((param) => {
      if (!param.time) {
        setHoverBar(null)
        return
      }
      const key = typeof param.time === 'number' || typeof param.time === 'string' ? param.time : null
      setHoverBar(key != null ? (barsByTimeRef.current.get(key) ?? null) : null)
    })

    const ro = new ResizeObserver(() => {
      if (chartContainerRef.current) {
        chart.applyOptions({ width: chartContainerRef.current.clientWidth })
      }
    })
    ro.observe(container)

    return () => {
      ro.disconnect()
      chart.remove()
      chartApiRef.current = null
      mainSeriesRef.current = null
      volSeriesRef.current = null
    }
  }, [chartType, data, rangeKey])

  // When market is closed and official daily close is present, do not overwrite it with minute-bar snapshots;
  // once liveQuote reports market_state === 'open', switch immediately to live price.
  const effectiveMarketState = liveQuote?.market_state ?? data?.market_state ?? 'closed'
  const isClosedOfficial = effectiveMarketState !== 'open' && data?.price_basis === 'official_close' && data?.official_close != null
  const effectivePrice = isClosedOfficial ? data.official_close : (liveQuote?.price ?? data?.latest_price ?? null)
  const effectiveChange = isClosedOfficial ? data.change : (liveQuote?.change ?? data?.change ?? null)
  const effectiveChangePct = isClosedOfficial ? data.change_pct : (liveQuote?.change_pct ?? data?.change_pct ?? null)
  const effectiveAsOf = liveQuote?.as_of ?? data?.as_of ?? null
  const effectiveReceivedAt = liveQuote?.received_at ?? data?.received_at ?? null
  const effectiveStateLabel = liveQuote?.market_state_label ?? data?.market_state_label ?? '—'
  const effectiveDegraded = Boolean(liveQuote?.degraded || data?.degraded)
  const effectiveStaleReason = streamNotice || liveQuote?.stale_reason || data?.stale_reason
  const effectiveSource = liveQuote?.source || data?.source || '—'
  const effectiveDelayLabel = liveQuote?.delay_label || data?.delay_label || ''
  const priceDigits = data?.asset_type === 'crypto' ? 6 : 4

  const benchmarkLabel = data?.benchmark_kind === 'rolling_24h' ? '较24h前' : '较昨收'
  const connLabel = useMemo(() => {
    if (connState === 'reconnecting') return '重连中…'
    if (effectiveDegraded || connState === 'degraded') return '已降级/轮询'
    if (connState === 'closed' || (liveQuote?.market_state ?? data?.market_state) === 'closed') return '休市（历史收盘）'
    if (connState === 'live') return '实时推送'
    if (connState === 'polling') return '定时轮询'
    return '等待首笔'
  }, [connState, data?.market_state, effectiveDegraded, liveQuote?.market_state])

  const activeBar = hoverBar ?? latestBar ?? (data?.bars?.length ? data.bars[data.bars.length - 1] : null)
  const isFormingBar = !hoverBar && Boolean(latestBar?.forming)

  return (
    <div className="market-drawer-backdrop" onClick={onClose}>
      <aside
        className="market-drawer"
        role="dialog"
        aria-modal="true"
        aria-label={`${displayName || data?.symbol || assetKey} 站内实时行情`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="market-drawer-header">
          <div>
            <span className="eyebrow">IN-APP LIVE MARKET · READ-ONLY</span>
            <h2>
              {displayName || data?.symbol || assetKey}
              {data && <small> · {data.market} · {data.asset_type.toUpperCase()}</small>}
            </h2>
          </div>
          <button
            ref={closeBtnRef}
            type="button"
            className="close"
            aria-label="关闭站内行情图"
            onClick={onClose}
          >
            ×
          </button>
        </div>

        <div className="market-drawer-quote-bar">
          <div className="market-drawer-price-main">
            <strong className={toneClass(effectiveChange)}>
              {effectivePrice ? formatFlexibleNumber(effectivePrice, priceDigits) : '—'}
              <small> {data?.currency ?? ''}</small>
            </strong>
            <span className={`market-drawer-change ${toneClass(effectiveChange)}`}>
              {benchmarkLabel} {signedPrice(effectiveChange, priceDigits)} ({signedPct(effectiveChangePct)})
            </span>
            {isClosedOfficial && data?.last_minute_price && data.last_minute_price !== data.official_close && (
              <small className="muted">（正式日收盘；末分钟 {formatFlexibleNumber(data.last_minute_price, priceDigits)}）</small>
            )}
          </div>
          <div className="market-drawer-badges">
            <span className="pill">{effectiveStateLabel}</span>
            {data?.session_date && data.market_state !== 'open' && (
              <span className="pill">最近交易日 {data.session_date}</span>
            )}
            <span className={`pill ${connState === 'live' && !effectiveDegraded ? 'green' : ''}`}>
              {connLabel}
            </span>
          </div>
        </div>

        <div className="market-drawer-controls">
          <div className="market-drawer-ranges" role="tablist" aria-label="行情周期">
            {RANGE_OPTIONS.map((opt) => (
              <button
                key={opt.key}
                type="button"
                role="tab"
                aria-selected={rangeKey === opt.key}
                className={rangeKey === opt.key ? 'pill green' : 'pill'}
                onClick={() => setRangeKey(opt.key)}
              >
                {opt.label}
              </button>
            ))}
          </div>
          <div className="market-drawer-modes">
            <button
              type="button"
              className={chartType === 'line' ? 'pill green' : 'pill'}
              onClick={() => setChartType('line')}
            >
              折线
            </button>
            <button
              type="button"
              className={chartType === 'candle' ? 'pill green' : 'pill'}
              onClick={() => setChartType('candle')}
            >
              K线
            </button>
            <button
              type="button"
              className="secondary"
              disabled={loading}
              onClick={() => void loadChart(assetKey, rangeKey, true)}
            >
              重试/刷新
            </button>
          </div>
        </div>

        {effectiveStaleReason && (
          <div className="info-note">{effectiveStaleReason}</div>
        )}
        {error && (
          <div className="error" role="alert">{error}</div>
        )}

        {activeBar && data && (
          <div className="market-drawer-ohlc">
            <span>北京时间 {formatBarTimeInTz(activeBar.time, 'Asia/Shanghai', rangeKey !== '1d')}</span>
            {typeof activeBar.time === 'number' && data.timezone !== 'Asia/Shanghai' && (
              <span>当地 {formatBarTimeInTz(activeBar.time, data.timezone, rangeKey !== '1d')}</span>
            )}
            <span>开 {formatFlexibleNumber(String(activeBar.open), priceDigits)}</span>
            <span>高 {formatFlexibleNumber(String(activeBar.high), priceDigits)}</span>
            <span>低 {formatFlexibleNumber(String(activeBar.low), priceDigits)}</span>
            <span>收 {formatFlexibleNumber(String(activeBar.close), priceDigits)}</span>
            {activeBar.volume != null && <span>量 {formatFlexibleNumber(String(activeBar.volume), 2)}</span>}
            {isFormingBar && <span className="pill">形成中</span>}
          </div>
        )}

        <div className="market-drawer-chart-wrap">
          {loading && !data ? (
            <div className="market-drawer-placeholder">正在加载真实行情数据…</div>
          ) : data && data.bars.length > 0 ? (
            <div ref={chartContainerRef} className="market-drawer-canvas" />
          ) : !error ? (
            <div className="market-drawer-placeholder">暂无可用历史 K 线数据。</div>
          ) : null}
        </div>

        <div className="market-drawer-footer">
          {data && data.bars.length > 0 && <ChartAttribution />}
          <div className="market-drawer-meta">
            <span>来源：{effectiveSource}（{data?.interval ?? '—'} · 未复权）</span>
            <span>行情时间：{effectiveAsOf ? `${formatDateTime(effectiveAsOf)} 北京时间` : '—'}</span>
            <span>收到时间：{effectiveReceivedAt ? formatDateTime(effectiveReceivedAt) : '—'}</span>
            <span>{effectiveDelayLabel}</span>
          </div>

          {data?.holding && (
            <div className="market-drawer-holding-strip">
              <span>持仓快照：{data.holding.value ? `${formatFlexibleNumber(data.holding.value, 4)} ${data.currency}` : '—'}</span>
              <span>数量：{data.holding.quantity ? formatFlexibleNumber(data.holding.quantity, 6) : '—'}</span>
              <span>
                成本单价：{data.holding.avg_cost ? `${formatFlexibleNumber(data.holding.avg_cost, 4)} ${data.currency}` : '—'}
                {data.holding.avg_cost && data.holding.cost_is_estimated ? '（估算）' : ''}
              </span>
              <a
                href="#calendar"
                className="text-button"
                onClick={() => onClose()}
              >
                对应收益日历 →
              </a>
            </div>
          )}

          <div className="market-drawer-attribution">
            仅作只读行情查看，不自动修改持仓或收益日历。
          </div>
        </div>
      </aside>
    </div>
  )
}

export default LiveMarketDrawer
