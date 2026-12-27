import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import ReactEChartsCore from 'echarts-for-react/esm/core'
import * as echarts from 'echarts/core'
import { LineChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { api } from './api'
import { ASSET_TYPE_LABELS, formatDateTime, formatFlexibleNumber } from './holdings'
import { CalendarAlertBanner, PortfolioLiveChartCard } from './PortfolioLiveChartCard'
import { AnalyticsMonthReviewCard } from './AnalyticsMonthReviewCard'
import { resolveAssetDisplay, type ResearchProfile } from './researchProfiles'
import type { CalendarCoverageAlert } from './PortfolioLiveChartCard'

echarts.use([LineChart, GridComponent, TooltipComponent, MarkLineComponent, CanvasRenderer])

type CalendarDaySummary = {
  date: string
  currency: string
  status: 'final' | 'provisional' | 'partial' | 'missing' | 'closed' | 'empty' | 'future' | 'degraded'
  is_provisional: boolean
  is_estimated: boolean
  pnl: string | null
  net_pnl?: string | null
  asset_change?: string | null
  net_flow?: string | null
  fx_pnl?: string | null
  opening_total?: string | null
  closing_total?: string | null
  is_complete_portfolio?: boolean
  summary_source?: 'live' | 'calendar'
  live_updated_at?: string | null
  assets_updated_at?: string | null
  assets_stale?: boolean
  assets_time_diff_sec?: number | null
  assets_stale_notice?: string | null
  covered_price_pnl?: string | null
  covered_net_pnl?: string | null
  unvalued_count?: number
  unvalued_items?: { asset_key: string; symbol: string; currency: string; reason: string }[]
  covered_count: number
  closed_count: number
  missing_count: number
  total_count: number
  missing_fx_currencies?: string[]
  updated_at: string | null
}

type CalendarContemporaneousEvent = {
  event_id: string
  date_bj: string
  title: string
  status: string
  status_label: string
  subject_name: string
  observation_window_label: string
  matched_paths: string[]
  known_exposure_ratio: string | null
  holdings_basis_label: string
  note: string
}

type CalendarMonthResponse = {
  scope?: 'portfolio' | 'currency'
  month: string
  display_currency?: string
  currency: string
  available_currencies: string[]
  display_currencies?: string[]
  today_bj: string
  timezone: string
  month_total_pnl: string | null
  month_net_pnl?: string | null
  month_asset_change?: string | null
  month_net_flow?: string | null
  month_fx_pnl?: string | null
  closing_total_assets?: string | null
  covered_days: number
  complete_days?: number
  provisional_days?: number
  positive_days: number
  negative_days: number
  flat_days?: number
  days: CalendarDaySummary[]
  contemporaneous_events_by_date?: Record<string, CalendarContemporaneousEvent[]>
  contemporaneous_events_total?: number
  contemporaneous_events_has_more?: boolean
  contemporaneous_events_disclaimer?: string
  last_job_run: { last_run_at?: string; dates?: string[]; updated_records?: number } | null
  calendar_alerts?: CalendarCoverageAlert[]
  calendar_degraded?: boolean
}

type CalendarCurrencyRow = {
  currency: string
  status: string
  missing_fx: boolean
  fx_rate_open: string | null
  fx_rate_close: string | null
  opening_orig: string | null
  closing_orig: string | null
  opening_converted?: string | null
  closing_converted?: string | null
  cash_close_orig: string | null
  orig_pnl: string | null
  price_pnl: string | null
  fx_pnl: string | null
  total_contrib: string | null
}

type CalendarFlowItem = {
  occurred_at: string
  t?: string
  currency: string
  amount: string
  converted_amount?: string
  fx_rate?: string
  display_currency?: string
  kind: string
  symbol?: string
  source?: string
  note?: string
  dca_plan_id?: string | null
}

type CalendarAssetPoint = {
  t: string
  price: string
  pnl: string
}

type CalendarAssetEntry = {
  asset_key: string
  symbol: string
  orig_currency?: string
  asset_type: string
  market: string
  market_symbol: string
  quantity: string | null
  quantity_basis: string
  is_estimated: boolean
  is_proxy_estimate?: boolean
  proxy_symbol?: string | null
  proxy_ratio?: string | null
  proxy_return_pct?: string | null
  ref_price: string | null
  end_price: string | null
  pnl: string | null
  converted_price_pnl?: string | null
  fx_pnl?: string | null
  total_contrib?: string | null
  display_currency?: string
  status: 'ok' | 'provisional' | 'closed' | 'missing'
  source: string | null
  error: string | null
  points: CalendarAssetPoint[]
}

type CalendarDayDetail = {
  scope?: 'portfolio' | 'currency'
  date: string
  display_currency?: string
  currency: string
  timezone: string
  status: 'final' | 'provisional' | 'partial' | 'missing' | 'closed' | 'empty' | 'future' | 'degraded'
  is_provisional: boolean
  is_estimated: boolean
  calendar_degraded?: boolean
  settlement_allowed?: boolean
  calendar_alerts?: CalendarCoverageAlert[]
  opening_total?: string | null
  closing_total?: string | null
  is_complete_portfolio?: boolean
  summary_source?: 'live' | 'calendar'
  live_updated_at?: string | null
  assets_updated_at?: string | null
  assets_stale?: boolean
  assets_time_diff_sec?: number | null
  assets_stale_notice?: string | null
  covered_price_pnl?: string | null
  covered_net_pnl?: string | null
  unvalued_count?: number
  unvalued_items?: { asset_key: string; symbol: string; currency: string; reason: string }[]
  asset_change?: string | null
  net_flow?: string | null
  net_pnl?: string | null
  pnl: string | null
  price_pnl?: string | null
  fx_pnl?: string | null
  reconcile_diff?: string | null
  missing_fx_currencies?: string[]
  covered_count: number
  closed_count: number
  missing_count: number
  total_count: number
  currencies?: CalendarCurrencyRow[]
  flows?: CalendarFlowItem[]
  timeline: { t: string; pnl: string; asset_change?: string }[]
  assets: CalendarAssetEntry[]
  notes: string[]
  contemporaneous_events?: CalendarContemporaneousEvent[]
  contemporaneous_events_total?: number
  contemporaneous_events_has_more?: boolean
  contemporaneous_events_disclaimer?: string
  updated_at: string | null
}

const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
const DEFAULT_DISPLAY_CURRENCIES = ['CNY', 'USD', 'USDT', 'MYR', 'HKD', 'EUR', 'JPY', 'GBP']
const MARKET_LABELS: Record<string, string> = {
  US: '美股',
  HK: '港股',
  CN_SH: '沪市 A 股',
  CN_SZ: '深市 A 股',
  MY: '马股',
  JP: '日股',
  GB: '英股',
  FUND_CN: '国内场外基金',
  CRYPTO: '加密货币',
}

function formatAssetSubtitle(origCur: string, market: string, assetType: string): string {
  if (assetType === 'cash') return `${origCur} · 现金余额`
  const mLabel = MARKET_LABELS[market] || market
  const tLabel = (ASSET_TYPE_LABELS as Record<string, string>)[assetType] || assetType
  const parts = [origCur]
  if (mLabel) parts.push(mLabel)
  if (tLabel && tLabel !== '其他' && !mLabel.includes(tLabel)) parts.push(tLabel)
  return parts.join(' · ')
}
const GAP_BREAK_MS = 35 * 60 * 1000
const SYNC_POLL_MS = 60 * 1000

function parseClockMs(dateStr: string, hhmm: string): number {
  const [y, m, d] = dateStr.split('-').map(Number)
  const [hh, mm] = hhmm.split(':').map(Number)
  return Date.UTC(y || 2026, (m || 1) - 1, d || 1, hh || 0, mm || 0, 0)
}

function formatUtcClock(ms: number): string {
  const d = new Date(ms)
  return `${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`
}

function bjMonthNow(): string {
  const bj = new Date(Date.now() + 8 * 3600 * 1000)
  return `${bj.getUTCFullYear()}-${String(bj.getUTCMonth() + 1).padStart(2, '0')}`
}

function shiftMonth(monthStr: string, delta: number): string {
  const [y, m] = monthStr.split('-').map(Number)
  const d = new Date(Date.UTC(y, m - 1 + delta, 1))
  return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}`
}

function buildMonthGrid(monthStr: string): (string | null)[] {
  const [y, m] = monthStr.split('-').map(Number)
  const firstDay = new Date(Date.UTC(y, m - 1, 1))
  const daysInMonth = new Date(Date.UTC(y, m, 0)).getUTCDate()
  const startOffset = (firstDay.getUTCDay() + 6) % 7
  const cells: (string | null)[] = []
  for (let i = 0; i < startOffset; i += 1) cells.push(null)
  for (let day = 1; day <= daysInMonth; day += 1) {
    cells.push(`${monthStr}-${String(day).padStart(2, '0')}`)
  }
  while (cells.length % 7 !== 0) cells.push(null)
  return cells
}

function msUntilNextBjMidnight(): number {
  const nowMs = Date.now()
  const bjOffsetMs = 8 * 3600 * 1000
  const bjNowMs = nowMs + bjOffsetMs
  const dayMs = 24 * 3600 * 1000
  const nextBjMidnightMs = (Math.floor(bjNowMs / dayMs) + 1) * dayMs
  return Math.max(5000, nextBjMidnightMs - bjNowMs + 5000)
}

function signedMoney(val: string | null | undefined, digits = 2): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const formatted = formatFlexibleNumber(val, digits)
  return n > 0 ? `+${formatted}` : formatted
}

function pnlTone(val: string | null | undefined): string {
  if (val == null || val === '') return ''
  const n = Number(val)
  if (!Number.isFinite(n) || n === 0) return ''
  return n > 0 ? 'up' : 'down'
}

function statusBadgeLabel(status: string, isProvisional: boolean, isEstimated: boolean): string | null {
  if (status === 'future') return null
  if (status === 'degraded') return '降级'
  if (status === 'closed') return '休市'
  if (status === 'missing') return '缺失'
  if (status === 'partial') return '部分'
  if (isProvisional || status === 'provisional') return '暂估'
  if (isEstimated) return '估算'
  return null
}

function basisLabel(basis: string): string {
  if (!basis) return '—'
  return basis.split(',').map((b) => {
    if (b === 'ledger_historical') return '账本历史数量'
    if (b === 'snapshot_implied_shares') return '快照时点反推固定份额'
    if (b === 'position_action_split') return '按加/减仓时刻分段'
    if (b === 'same_day_snapshot') return '当日快照'
    if (b === 'cash_balance') return '现金余额'
    if (b === 'manual_snapshot') return '手填数量'
    if (b === 'missing_quantity') return '缺数量'
    return b
  }).join(' · ')
}

export function PnlCalendar({
  profilesByKey,
  displayCurrency,
  onChangeDisplayCurrency,
  onNotice,
  onError,
}: {
  profilesByKey: Record<string, ResearchProfile>
  displayCurrency: string
  onChangeDisplayCurrency: (cur: string) => void
  onNotice: (msg: string) => void
  onError: (msg: string) => void
}) {
  const [month, setMonth] = useState<string>(() => bjMonthNow())
  const [metricMode, setMetricMode] = useState<'net_pnl' | 'asset_change'>('net_pnl')
  const [detailTab, setDetailTab] = useState<'assets' | 'currencies'>('assets')
  const [monthData, setMonthData] = useState<CalendarMonthResponse | null>(null)
  const [selectedDate, setSelectedDate] = useState<string>('')
  const [dayDetail, setDayDetail] = useState<CalendarDayDetail | null>(null)
  const [chartTarget, setChartTarget] = useState<string>('__portfolio__')
  const [loadingMonth, setLoadingMonth] = useState(false)
  const [loadingDay, setLoadingDay] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [proxyTarget, setProxyTarget] = useState<{ code: string; name: string; symbol: string; ratio: string; enabled: boolean } | null>(null)
  const [proxyBusy, setProxyBusy] = useState(false)
  const monthReqSeqRef = useRef(0)
  const dayReqSeqRef = useRef(0)
  const lastSyncSigRef = useRef<string>('')
  const prevDateRef = useRef<string>('')

  const activeCurrency = (displayCurrency || 'CNY').toUpperCase()

  const loadMonth = useCallback(async (targetMonth: string, targetDisplayCur: string, silent = false) => {
    const seq = ++monthReqSeqRef.current
    if (!silent) setLoadingMonth(true)
    try {
      const qs = new URLSearchParams({
        scope: 'portfolio',
        month: targetMonth,
        display_currency: targetDisplayCur,
      })
      const data = await api<CalendarMonthResponse>(`/calendar/month?${qs.toString()}`)
      if (seq !== monthReqSeqRef.current) return null
      setMonthData(data)
      lastSyncSigRef.current = `${data.today_bj}|${data.last_job_run?.last_run_at ?? ''}`
      return data
    } catch (e) {
      if (seq === monthReqSeqRef.current && !silent) {
        onError(e instanceof Error ? e.message : '读取收益日历失败')
      }
      return null
    } finally {
      if (seq === monthReqSeqRef.current && !silent) setLoadingMonth(false)
    }
  }, [onError])

  const loadDay = useCallback(async (targetDate: string, targetDisplayCur: string, opts?: { preserveTarget?: boolean; silent?: boolean }) => {
    if (!targetDate) return
    const seq = ++dayReqSeqRef.current
    const switchedDate = prevDateRef.current !== targetDate
    if (!opts?.silent) setLoadingDay(true)
    try {
      const qs = new URLSearchParams({
        scope: 'portfolio',
        date: targetDate,
        display_currency: targetDisplayCur,
      })
      const data = await api<CalendarDayDetail>(`/calendar/day?${qs.toString()}`)
      if (seq !== dayReqSeqRef.current) return
      prevDateRef.current = targetDate
      setDayDetail(data)
      if (!opts?.preserveTarget && switchedDate) {
        setChartTarget('__portfolio__')
      } else {
        setChartTarget((prev) => {
          if (prev === '__portfolio__') return prev
          const stillHas = (data.assets ?? []).some((a) => a.asset_key === prev && a.points && a.points.length > 0)
          return stillHas ? prev : '__portfolio__'
        })
      }
    } catch (e) {
      if (seq === dayReqSeqRef.current && !opts?.silent) {
        onError(e instanceof Error ? e.message : '读取当日全组合明细失败')
      }
    } finally {
      if (seq === dayReqSeqRef.current && !opts?.silent) setLoadingDay(false)
    }
  }, [onError])

  const triggerRefresh = useCallback(async (opts?: { date?: string; days?: number; force?: boolean }) => {
    setRefreshing(true)
    try {
      await api('/calendar/refresh', {
        date: opts?.date ?? null,
        currency: null,
        days: opts?.days ?? 7,
        force: opts?.force ?? false,
      })
      const updatedMonth = await loadMonth(month, activeCurrency)
      const activeDate = opts?.date || selectedDate || updatedMonth?.today_bj || ''
      if (activeDate) {
        await loadDay(activeDate, activeCurrency, { preserveTarget: true })
      }
      onNotice(opts?.date ? `已补算 ${opts.date} 全组合收益与汇率。` : '已完成全部资产近 7 日收益日历与历史汇率补算。')
    } catch (e) {
      onError(e instanceof Error ? e.message : '补算收益日历失败')
    } finally {
      setRefreshing(false)
    }
  }, [activeCurrency, loadDay, loadMonth, month, onError, onNotice, selectedDate])

  // Pure GET on mount and when month / displayCurrency changes (keeps selectedDate intact when switching currency!)
  useEffect(() => {
    let cancelled = false
    void (async () => {
      const data = await loadMonth(month, activeCurrency)
      if (cancelled || !data) return
      const nextDate = selectedDate && selectedDate.startsWith(month)
        ? selectedDate
        : (data.today_bj.startsWith(month) ? data.today_bj : (data.days[data.days.length - 1]?.date || `${month}-01`))
      setSelectedDate(nextDate)
      if (nextDate) {
        await loadDay(nextDate, activeCurrency, { preserveTarget: true })
      }
    })()
    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [month, activeCurrency])

  // Periodic GET sync checking platform background updates
  useEffect(() => {
    const syncIfChanged = async () => {
      const qs = new URLSearchParams({
        scope: 'portfolio',
        month,
        display_currency: activeCurrency,
      })
      try {
        const probe = await api<CalendarMonthResponse>(`/calendar/month?${qs.toString()}`)
        const sig = `${probe.today_bj}|${probe.last_job_run?.last_run_at ?? ''}`
        if (sig !== lastSyncSigRef.current) {
          lastSyncSigRef.current = sig
          setMonthData(probe)
          if (selectedDate) {
            await loadDay(selectedDate, activeCurrency, { preserveTarget: true, silent: true })
          }
        }
      } catch {
        // Silent background poll
      }
    }
    const interval = setInterval(() => { void syncIfChanged() }, SYNC_POLL_MS)
    const midnightTimer = setTimeout(() => { void syncIfChanged() }, msUntilNextBjMidnight())
    return () => {
      clearInterval(interval)
      clearTimeout(midnightTimer)
    }
  }, [activeCurrency, loadDay, month, selectedDate])

  const daysByDate = useMemo(() => {
    const map: Record<string, CalendarDaySummary> = {}
    for (const d of monthData?.days ?? []) map[d.date] = d
    return map
  }, [monthData])

  const gridCells = useMemo(() => buildMonthGrid(month), [month])
  const todayBj = monthData?.today_bj || ''
  const displayOptions = monthData?.display_currencies?.length ? monthData.display_currencies : DEFAULT_DISPLAY_CURRENCIES

  const chartableAssets = useMemo(
    () => (dayDetail?.assets ?? []).filter((a) => a.points && a.points.length > 0),
    [dayDetail],
  )

  const selectedAsset = useMemo(
    () => chartableAssets.find((a) => a.asset_key === chartTarget) ?? null,
    [chartTarget, chartableAssets],
  )

  const chartOption = useMemo(() => {
    if (!dayDetail) return null
    const isSingle = selectedAsset != null
    const rawPts = isSingle
      ? selectedAsset.points.map((p) => ({
          ts: parseClockMs(dayDetail.date, p.t),
          t: p.t,
          val: Number(p.pnl),
          price: p.price,
          unit: selectedAsset.orig_currency || activeCurrency,
        }))
      : (dayDetail.timeline ?? []).map((p) => ({
          ts: parseClockMs(dayDetail.date, p.t),
          t: p.t,
          val: Number(metricMode === 'asset_change' ? (p.asset_change ?? p.pnl) : p.pnl),
          price: null as string | null,
          unit: activeCurrency,
        }))
    if (!rawPts.length) return null

    type ChartPoint = { value: [number, number | null]; t?: string; price?: string | null; unit?: string }
    const seriesData: ChartPoint[] = []
    for (let i = 0; i < rawPts.length; i += 1) {
      const cur = rawPts[i]
      if (i > 0 && cur.ts - rawPts[i - 1].ts > GAP_BREAK_MS) {
        seriesData.push({ value: [rawPts[i - 1].ts + 60_000, null] })
      }
      seriesData.push({ value: [cur.ts, cur.val], t: cur.t, price: cur.price, unit: cur.unit })
    }

    const lastVal = rawPts[rawPts.length - 1]?.val ?? 0
    const lineColor = lastVal >= 0 ? '#059669' : '#e11d48'
    const metricTitle = isSingle
      ? `${selectedAsset.symbol} 当日原币盈亏`
      : (metricMode === 'asset_change' ? '全组合总资产变动' : '全组合当日净收益')

    return {
      animation: false,
      grid: { left: 64, right: 24, top: 20, bottom: 32 },
      tooltip: {
        trigger: 'axis',
        backgroundColor: '#18181b',
        borderColor: '#27272a',
        borderWidth: 1,
        textStyle: { color: '#fafaf9', fontSize: 12, fontFamily: '"Segoe UI Variable Text", "Noto Sans SC", "Microsoft YaHei UI", sans-serif' },
        formatter: (params: Array<{ data?: ChartPoint }>) => {
          const datum = params?.[0]?.data
          if (!datum || datum.value[1] == null) return ''
          const clock = datum.t || formatUtcClock(datum.value[0])
          const u = datum.unit || activeCurrency
          const lines = [`<b>北京时间 ${clock}</b>`]
          lines.push(`${metricTitle}：<b>${signedMoney(String(datum.value[1]), 4)} ${u}</b>`)
          if (isSingle && datum.price != null) {
            lines.push(`行情价格：${formatFlexibleNumber(datum.price, 6)} ${u}`)
          }
          return lines.join('<br/>')
        },
      },
      xAxis: {
        type: 'time',
        axisLine: { lineStyle: { color: '#d5d0c3' } },
        axisLabel: {
          color: '#6c695f',
          fontFamily: '"Segoe UI Variable Text", "Noto Sans SC", sans-serif',
          fontSize: 11,
          formatter: (val: number) => formatUtcClock(val),
        },
      },
      yAxis: {
        type: 'value',
        scale: true,
        axisLabel: {
          color: '#6c695f',
          fontFamily: '"Segoe UI Variable Text", "Noto Sans SC", sans-serif',
          fontSize: 11,
          formatter: (v: number) => signedMoney(String(v), 2),
        },
        splitLine: { lineStyle: { color: '#e6e3da', type: 'dashed' } },
      },
      series: [
        {
          name: metricTitle,
          type: 'line',
          data: seriesData,
          connectNulls: false,
          showSymbol: rawPts.length <= 24,
          symbolSize: 5,
          smooth: false,
          lineStyle: { color: lineColor, width: 2 },
          itemStyle: { color: lineColor },
          areaStyle: {
            color: lastVal >= 0 ? 'rgba(5, 150, 105, 0.08)' : 'rgba(225, 29, 72, 0.08)',
          },
          markLine: {
            silent: true,
            symbol: 'none',
            lineStyle: { color: '#94a3b8', type: 'dashed', width: 1 },
            label: { show: false },
            data: [{ yAxis: 0 }],
          },
        },
      ],
    }
  }, [activeCurrency, dayDetail, metricMode, selectedAsset])

  const handleSelectDay = (dateStr: string) => {
    if (todayBj && dateStr > todayBj) return
    setSelectedDate(dateStr)
    void loadDay(dateStr, activeCurrency)
  }

  const monthHeadlineVal = metricMode === 'asset_change'
    ? (monthData?.month_asset_change ?? monthData?.month_total_pnl)
    : (monthData?.month_net_pnl ?? monthData?.month_total_pnl)

  return (
    <div className="pnl-calendar-page">
      <section className="card pnl-cal-toolbar">
        <div className="pnl-cal-controls">
          <div className="pnl-cal-month-nav" style={{ flexWrap: 'wrap', maxWidth: '100%' }}>
            <button
              type="button"
              className="secondary"
              onClick={() => setMonth((m) => shiftMonth(m, -1))}
              disabled={loadingMonth}
            >
              ‹ 上月
            </button>
            <strong className="pnl-cal-month-label">{month.replace('-', ' 年 ')} 月</strong>
            <button
              type="button"
              className="secondary"
              onClick={() => setMonth((m) => shiftMonth(m, 1))}
              disabled={loadingMonth || (todayBj !== '' && month >= todayBj.slice(0, 7))}
            >
              下月 ›
            </button>
            <button
              type="button"
              className="secondary"
              onClick={() => {
                const curM = bjMonthNow()
                setMonth(curM)
                if (todayBj) handleSelectDay(todayBj)
              }}
              disabled={loadingMonth}
            >
              今天
            </button>
          </div>

          <div className="pnl-cal-currency-tabs">
            <span className="pill green">全部资产 · 含现金</span>
            <label className="pnl-cal-select-label">
              计价币种
              <select
                aria-label="收益日历计价币种"
                value={activeCurrency}
                onChange={(e) => onChangeDisplayCurrency(e.target.value)}
              >
                {displayOptions.map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
            </label>
            <div className="choice-segmented" role="group" aria-label="收益口径切换">
              <button
                type="button"
                className={metricMode === 'net_pnl' ? 'choice-active' : ''}
                onClick={() => setMetricMode('net_pnl')}
              >
                净收益
              </button>
              <button
                type="button"
                className={metricMode === 'asset_change' ? 'choice-active' : ''}
                onClick={() => setMetricMode('asset_change')}
              >
                总资产变动
              </button>
            </div>
          </div>

          <div className="pnl-cal-actions">
            <button
              type="button"
              className="secondary"
              disabled={refreshing}
              onClick={() => void triggerRefresh({ days: 7 })}
            >
              {refreshing ? '补算中…' : '补算全部资产近 7 日'}
            </button>
          </div>
        </div>

        <div className="pnl-cal-summary-bar">
          <div>
            <span className="muted">
              {metricMode === 'asset_change' ? '本月总资产变动' : '本月全组合净收益'}（{activeCurrency}）
            </span>
            <strong className={`pnl-cal-month-total ${pnlTone(monthHeadlineVal)}`}>
              {signedMoney(monthHeadlineVal, 2)} <small>{activeCurrency}</small>
            </strong>
          </div>
          <div className="pnl-cal-stats">
            {monthData?.closing_total_assets != null && (
              <span>期末总资产 <b>{formatFlexibleNumber(monthData.closing_total_assets, 2)}</b> {activeCurrency}</span>
            )}
            <span>净转入 <b>{signedMoney(monthData?.month_net_flow, 2)}</b></span>
            <span>汇率影响 <b className={pnlTone(monthData?.month_fx_pnl)}>{signedMoney(monthData?.month_fx_pnl, 2)}</b></span>
            <span>完整 <b>{monthData?.complete_days ?? monthData?.covered_days ?? 0}</b> 天</span>
            <span className="up">盈利 <b>{monthData?.positive_days ?? 0}</b> 天</span>
            <span className="down">亏损 <b>{monthData?.negative_days ?? 0}</b> 天</span>
          </div>
        </div>

        <p
          className="muted"
          style={{ marginTop: 8, fontSize: 12 }}
          title={`按各时点汇率折算为 ${activeCurrency}（含汇率波动影响）；默认展示剔除外部转入/定投本金后的净收益。北京时间每小时 05 分自动计算，晚间 19:30–23:00 每 15 分钟复查场外基金官方净值；ETF 联接基金在 15:00 收盘后优先展示收盘估值，官方净值公布后自动转正。`}
        >
          口径：{activeCurrency} 净收益（剔除外部转入/定投）
          {monthData?.last_job_run?.last_run_at ? ` · 更新于 ${formatDateTime(monthData.last_job_run.last_run_at)}` : ''}
          {' '}· <span style={{ cursor: 'help', textDecoration: 'underline dotted' }}>说明 ?</span>
        </p>
        {monthData?.contemporaneous_events_has_more && (
          <p className="muted" style={{ marginTop: 6, fontSize: 12 }}>
            本月共匹配 {monthData.contemporaneous_events_total ?? 0} 条持仓相关同期事件，月历标记已按上限展示前{' '}
            {Object.values(monthData.contemporaneous_events_by_date ?? {}).reduce((sum, arr) => sum + arr.length, 0)} 条（尚有更多，可点击具体日期查看）。
          </p>
        )}
        {monthData?.calendar_alerts && monthData.calendar_alerts.length > 0 && (
          <CalendarAlertBanner
            alerts={monthData.calendar_alerts}
            degraded={monthData.calendar_degraded}
            onChecked={() => { void loadMonth(month, activeCurrency, true) }}
            marginTop={8}
          />
        )}
      </section>

      <section className="card pnl-cal-grid-card">
        <div className="pnl-cal-weekdays">
          {WEEKDAYS.map((w) => (
            <div key={w} className="pnl-cal-weekday">{w}</div>
          ))}
        </div>
        <div className="pnl-cal-grid">
          {gridCells.map((dateStr, idx) => {
            if (!dateStr) {
              return <div key={`pad-${idx}`} className="pnl-cal-cell pad" aria-hidden="true" />
            }
            const isFuture = todayBj !== '' && dateStr > todayBj
            const isToday = dateStr === todayBj
            const isSelected = dateStr === selectedDate
            const summary = daysByDate[dateStr]
            const dayNum = Number(dateStr.slice(8, 10))
            const badge = summary ? statusBadgeLabel(summary.status, summary.is_provisional, summary.is_estimated) : null
            const cellVal = metricMode === 'asset_change'
              ? (summary?.asset_change ?? summary?.pnl)
              : (summary?.net_pnl ?? summary?.pnl)

            const dayEvents = monthData?.contemporaneous_events_by_date?.[dateStr] ?? []

            return (
              <button
                key={dateStr}
                type="button"
                disabled={isFuture}
                onClick={() => handleSelectDay(dateStr)}
                className={[
                  'pnl-cal-cell',
                  isFuture ? 'future' : '',
                  isToday ? 'today' : '',
                  isSelected ? 'selected' : '',
                  cellVal != null ? pnlTone(cellVal) : '',
                ].filter(Boolean).join(' ')}
              >
                <div className="pnl-cal-cell-head">
                  <span className="pnl-cal-day-num">{dayNum}</span>
                  {isToday && <span className="pnl-cal-today-tag">今</span>}
                  {!isFuture && badge && <span className={`pnl-cal-badge ${summary?.status || ''}`}>{badge}</span>}
                  {dayEvents.length > 0 && (
                    <span className="pnl-cal-event-dot" title="同期事件标记（共现不代表因果）">
                      事 {dayEvents.length}
                    </span>
                  )}
                </div>
                <div className="pnl-cal-cell-body">
                  {isFuture ? null : summary?.status === 'closed' && cellVal === '0' ? (
                    <span className="muted">休市</span>
                  ) : cellVal != null ? (
                    <strong className={pnlTone(cellVal)}>{signedMoney(cellVal, 2)}</strong>
                  ) : summary?.status === 'missing' ? (
                    <span className="muted">数据缺失</span>
                  ) : (
                    <span className="muted">—</span>
                  )}
                </div>
              </button>
            )
          })}
        </div>
      </section>

      <AnalyticsMonthReviewCard
        month={month}
        availableCurrencies={monthData?.available_currencies ?? []}
        fallbackCurrency={activeCurrency}
        onError={onError}
      />

      {selectedDate && (
        <section className="card pnl-cal-detail-card">
          <div className="section-heading">
            <div>
              <h2>
                {selectedDate} 全组合对账与明细（{activeCurrency}）
                {dayDetail?.net_pnl != null && (
                  <span className={`pnl-cal-detail-total ${pnlTone(dayDetail.net_pnl)}`}>
                    {' '}净收益 {signedMoney(dayDetail.net_pnl, 2)} {activeCurrency}
                  </span>
                )}
              </h2>
            </div>
            <div className="action-group">
              {dayDetail && statusBadgeLabel(dayDetail.status, dayDetail.is_provisional, dayDetail.is_estimated) && (
                <span className="pill">
                  {statusBadgeLabel(dayDetail.status, dayDetail.is_provisional, dayDetail.is_estimated)}
                </span>
              )}
              {dayDetail && dayDetail.total_count > 0 && (
                <span className="pill">
                  覆盖 {dayDetail.covered_count + dayDetail.closed_count}/{dayDetail.total_count} 项
                </span>
              )}
              <button
                type="button"
                className="secondary"
                disabled={refreshing || loadingDay || (todayBj !== '' && selectedDate > todayBj)}
                onClick={() => void triggerRefresh({ date: selectedDate, force: true })}
              >
                补算当日
              </button>
            </div>
          </div>

          {dayDetail?.opening_total != null ? (
            <div className="pnl-cal-reconcile-strip">
              <div><small className="muted">期初总资产</small><b>{formatFlexibleNumber(dayDetail.opening_total, 2)}</b></div>
              <span className="muted">+</span>
              <div><small className="muted">净转入</small><b>{signedMoney(dayDetail.net_flow, 2)}</b></div>
              <span className="muted">+</span>
              <div><small className="muted">当日净收益</small><b className={pnlTone(dayDetail.net_pnl)}>{signedMoney(dayDetail.net_pnl, 2)}</b></div>
              <span className="muted">=</span>
              <div><small className="muted">期末总资产</small><b>{formatFlexibleNumber(dayDetail.closing_total, 2)} {activeCurrency}</b></div>
              <div className="pnl-cal-reconcile-split">
                <span>资产价格贡献 <b className={pnlTone(dayDetail.price_pnl)}>{signedMoney(dayDetail.price_pnl, 2)}</b></span>
                <span>汇率影响 <b className={pnlTone(dayDetail.fx_pnl)}>{signedMoney(dayDetail.fx_pnl, 2)}</b></span>
                <span>总资产变动 <b className={pnlTone(dayDetail.asset_change)}>{signedMoney(dayDetail.asset_change, 2)}</b></span>
              </div>
            </div>
          ) : dayDetail?.unvalued_count ? (
            <div className="live-stale-warn" role="status" style={{ marginBottom: 10 }}>
              存在 {dayDetail.unvalued_count} 项行情超时或未计价标的（
              {(dayDetail.unvalued_items || []).map((u) => u.symbol).join('、')}
              ），已隐藏不完整的全组合总额与净收益；已覆盖资产部分损益：
              <b>{signedMoney(dayDetail.covered_net_pnl ?? dayDetail.covered_price_pnl, 2)} {activeCurrency}</b>
            </div>
          ) : null}

          {dayDetail?.flows && dayDetail.flows.length > 0 && (
            <div className="info-note">
              <b>当日外部资金流（不计入净收益）：</b>
              {dayDetail.flows.map((f, i) => (
                <span key={`${f.occurred_at}-${i}`} style={{ marginLeft: 8 }}>
                  {f.t || ''} {f.note || f.kind} {signedMoney(f.amount, 2)} {f.currency}
                  {f.converted_amount ? `（折算 ${signedMoney(f.converted_amount, 2)} ${activeCurrency}）` : ''}
                </span>
              ))}
            </div>
          )}

          {dayDetail?.notes?.length ? (
            <p className="muted pnl-cal-meta-line">{dayDetail.notes.join(' ')}</p>
          ) : null}

          {dayDetail?.contemporaneous_events && dayDetail.contemporaneous_events.length > 0 && (
            <div className="contemp-events-box" role="region" aria-label="当日同期事件标记">
              <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between' }}>
                <strong>当日同期事件标记（共现不代表因果）</strong>
                <span className={`pill ${dayDetail.contemporaneous_events_has_more ? 'warn' : ''}`}>
                  {dayDetail.contemporaneous_events_has_more
                    ? `共 ${dayDetail.contemporaneous_events_total ?? dayDetail.contemporaneous_events.length} 条（当前展示前 ${dayDetail.contemporaneous_events.length} 条，尚有更多）`
                    : `共 ${dayDetail.contemporaneous_events_total ?? dayDetail.contemporaneous_events.length} 条`}
                </span>
              </div>
              <small className="muted" style={{ display: 'block', marginTop: 4 }}>
                {dayDetail.contemporaneous_events_disclaimer ||
                  '仅做同期事件共现标记，不构成当日涨跌因果解释。'}
              </small>
              <ul className="contemp-events-list">
                {dayDetail.contemporaneous_events.map((ce) => (
                  <li key={`${ce.event_id}:${ce.date_bj}`}>
                    <div className="action-group" style={{ flexWrap: 'wrap' }}>
                      <b>{ce.title}</b>
                      <span className="pill">{ce.status_label}</span>
                      {ce.matched_paths.map((pl) => (
                        <span key={pl} className="pill green">{pl}</span>
                      ))}
                    </div>
                    <small className="muted">
                      {ce.observation_window_label} · {ce.holdings_basis_label} · {ce.note}
                    </small>
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="pnl-cal-chart-box">
            <div className="pnl-cal-chart-header">
              <strong>
                {selectedAsset
                  ? `${selectedAsset.symbol} 当日原币盈亏曲线`
                  : `全组合收益曲线 (${activeCurrency})`}
              </strong>
              <div className="pnl-cal-chart-tabs">
                <button
                  type="button"
                  className={chartTarget === '__portfolio__' ? 'pill green' : 'pill'}
                  onClick={() => setChartTarget('__portfolio__')}
                >
                  全组合
                </button>
                {chartableAssets.map((a) => (
                  <button
                    key={a.asset_key}
                    type="button"
                    className={chartTarget === a.asset_key ? 'pill green' : 'pill'}
                    onClick={() => setChartTarget(a.asset_key)}
                  >
                    {a.symbol}
                  </button>
                ))}
              </div>
            </div>

            {chartTarget === '__portfolio__' && selectedDate && (!todayBj || selectedDate <= todayBj) ? (
              <PortfolioLiveChartCard
                key={`${selectedDate}-${activeCurrency}`}
                displayCurrency={activeCurrency}
                profilesByKey={profilesByKey}
                dateOverride={todayBj && selectedDate === todayBj ? null : selectedDate}
                compact
              />
            ) : loadingDay ? (
              <p className="muted">正在读取当日曲线…</p>
            ) : chartOption ? (
              <ReactEChartsCore echarts={echarts} style={{ height: 260 }} option={chartOption} />
            ) : (
              <p className="muted pnl-cal-no-chart">
                {dayDetail?.status === 'closed'
                  ? '该日期市场休市，无盘中曲线。'
                  : '该日期暂无含分时行情标的的盘中时间轴数据（场外净值基金仅展示每日明细）。'}
              </p>
            )}
          </div>

          <div className="pnl-cal-chart-tabs" style={{ marginBottom: 10 }}>
            <button
              type="button"
              className={detailTab === 'assets' ? 'pill green' : 'pill'}
              onClick={() => setDetailTab('assets')}
            >
              逐资产明细 ({dayDetail?.assets?.length ?? 0})
            </button>
            <button
              type="button"
              className={detailTab === 'currencies' ? 'pill green' : 'pill'}
              onClick={() => setDetailTab('currencies')}
            >
              按原币展开 ({dayDetail?.currencies?.length ?? 0})
            </button>
          </div>

          {dayDetail?.assets_stale && dayDetail?.assets_stale_notice && (
            <div className="info-note" role="status" style={{ marginBottom: 10 }}>
              {dayDetail.assets_stale_notice}
            </div>
          )}

          {detailTab === 'currencies' ? (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>原币种</th>
                    <th>期初 → 期末（原币）</th>
                    <th>原币价格损益</th>
                    <th>折算价格损益 ({activeCurrency})</th>
                    <th>汇率影响 ({activeCurrency})</th>
                    <th>总贡献 ({activeCurrency})</th>
                    <th>汇率（期初 → 期末）</th>
                  </tr>
                </thead>
                <tbody>
                  {dayDetail?.currencies?.length ? dayDetail.currencies.map((c) => (
                    <tr key={c.currency}>
                      <td>
                        <b>{c.currency}</b>
                        <small>{c.missing_fx ? '缺汇率' : c.status}</small>
                      </td>
                      <td className="mono">
                        {c.opening_orig ? formatFlexibleNumber(c.opening_orig, 2) : '—'} → {c.closing_orig ? formatFlexibleNumber(c.closing_orig, 2) : '—'}
                      </td>
                      <td className={pnlTone(c.orig_pnl)}>{signedMoney(c.orig_pnl, 4)} {c.currency}</td>
                      <td className={pnlTone(c.price_pnl)}>{signedMoney(c.price_pnl, 2)}</td>
                      <td className={pnlTone(c.fx_pnl)}>{signedMoney(c.fx_pnl, 2)}</td>
                      <td className={pnlTone(c.total_contrib)}><b>{signedMoney(c.total_contrib, 2)}</b></td>
                      <td className="mono">{c.fx_rate_open || '—'} → {c.fx_rate_close || '—'}</td>
                    </tr>
                  )) : (
                    <tr><td colSpan={7} className="muted">暂无分币种明细。</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="table-scroll">
              <table>
                <thead>
                  <tr>
                    <th>资产</th>
                    <th>数量 / 口径</th>
                    <th>原币价格损益</th>
                    <th>折算价格 / 汇率影响 ({activeCurrency})</th>
                    <th>总贡献 ({activeCurrency})</th>
                    <th>状态与来源</th>
                  </tr>
                </thead>
                <tbody>
                  {dayDetail?.assets?.length ? dayDetail.assets.map((a) => {
                    const oCur = a.orig_currency || activeCurrency
                    const isCash = a.asset_type === 'cash'
                    const disp = isCash ? null : resolveAssetDisplay(a.symbol, a.asset_key, profilesByKey)
                    return (
                      <tr key={a.asset_key}>
                        <td>
                          {isCash ? (
                            <b>{oCur} 现金</b>
                          ) : (
                            <div className="asset-title-line">
                              <b>{disp?.symbol || a.symbol}</b>
                              {disp?.officialName && disp.officialName !== disp.symbol && (
                                <span className="official-name">{disp.officialName}</span>
                              )}
                            </div>
                          )}
                          <small>{formatAssetSubtitle(oCur, a.market, a.asset_type)}</small>
                        </td>
                        <td>
                          {a.quantity ? formatFlexibleNumber(a.quantity, 6) : '—'}
                          <small>{basisLabel(a.quantity_basis)}{a.is_estimated ? '（估算）' : ''}</small>
                        </td>
                        <td className={pnlTone(a.pnl)}>
                          {signedMoney(a.pnl, 4)} {oCur}
                        </td>
                        <td className="mono">
                          <span className={pnlTone(a.converted_price_pnl)}>{signedMoney(a.converted_price_pnl, 2)}</span>
                          {' / '}
                          <span className={pnlTone(a.fx_pnl)}>{signedMoney(a.fx_pnl, 2)}</span>
                        </td>
                        <td className={pnlTone(a.total_contrib)}>
                          <b>{signedMoney(a.total_contrib, 2)}</b>
                        </td>
                        <td>
                          <span className={`pill ${a.status === 'ok' ? 'green' : ''}`}>
                            {a.is_proxy_estimate
                              ? '收盘估值'
                              : a.status === 'ok'
                                ? '已覆盖'
                                : a.status === 'provisional'
                                  ? '暂估'
                                  : a.status === 'closed'
                                    ? '休市'
                                    : '缺失'}
                          </span>
                          {a.market === 'FUND_CN' && (
                            <button
                              type="button"
                              className="text-button"
                              style={{ marginLeft: 6, fontSize: '0.78rem' }}
                              onClick={() =>
                                setProxyTarget({
                                  code: a.market_symbol || a.symbol,
                                  name: disp?.inlineText || a.symbol,
                                  symbol: a.proxy_symbol || '',
                                  ratio: a.proxy_ratio || '0.95',
                                  enabled: Boolean(a.proxy_symbol),
                                })
                              }
                            >
                              {a.proxy_symbol ? '调估值代理' : '配估值代理'}
                            </button>
                          )}
                          <small>{a.error || a.source || '—'}</small>
                        </td>
                      </tr>
                    )
                  }) : (
                    <tr>
                      <td colSpan={6} className="muted">该日期暂无逐资产明细。</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          )}
        </section>
      )}

      {proxyTarget && (
        <div className="modal-backdrop" onClick={() => !proxyBusy && setProxyTarget(null)}>
          <section
            className="modal modal-sm"
            role="dialog"
            aria-modal="true"
            aria-label="配置场外基金收盘估值代理"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <h2>{proxyTarget.name} 收盘估值代理</h2>
              </div>
              <button type="button" className="close" disabled={proxyBusy} onClick={() => setProxyTarget(null)}>
                ×
              </button>
            </div>
            <form
              id="fund-proxy-form"
              className="modal-body"
              onSubmit={async (e) => {
                e.preventDefault()
                setProxyBusy(true)
                try {
                  await api(
                    `/fund-proxies/${proxyTarget.code}`,
                    {
                      proxy_symbol: proxyTarget.symbol.trim().toUpperCase(),
                      ratio: proxyTarget.ratio || '0.95',
                      enabled: proxyTarget.enabled,
                    },
                    'PUT',
                  )
                  const savedCode = proxyTarget.code
                  setProxyTarget(null)
                  onNotice(`已保存 ${savedCode} 收盘估值代理配置，正在重新计算当日估值…`)
                  await triggerRefresh({ date: selectedDate || undefined, force: true })
                } catch (err) {
                  onError(err instanceof Error ? err.message : '保存估值代理失败')
                } finally {
                  setProxyBusy(false)
                }
              }}
            >
              <p className="muted">
                场外 ETF 联接基金在 15:00 收盘后按目标场内 ETF 涨跌幅 × 仓位系数生成「收盘估值（暂估）」，晚间官方净值公布后自动转正。
              </p>
              <label>
                目标场内 ETF 行情代码（如 510580.SS、512890.SS、515100.SS）
                <input
                  type="text"
                  value={proxyTarget.symbol}
                  placeholder="例如 512890.SS"
                  onChange={(e) => setProxyTarget({ ...proxyTarget, symbol: e.target.value, enabled: Boolean(e.target.value.trim()) })}
                />
              </label>
              <label>
                联接仓位系数（默认 0.95，范围 0.01–1.00）
                <input
                  type="number"
                  step="0.01"
                  min="0.01"
                  max="1"
                  value={proxyTarget.ratio}
                  onChange={(e) => setProxyTarget({ ...proxyTarget, ratio: e.target.value })}
                />
              </label>
              <label style={{ display: 'flex', alignItems: 'center', gap: 8, flexDirection: 'row' }}>
                <input
                  type="checkbox"
                  checked={proxyTarget.enabled}
                  onChange={(e) => setProxyTarget({ ...proxyTarget, enabled: e.target.checked })}
                />
                <span>启用收盘估值代理（关闭则仅等晚间官方净值）</span>
              </label>
            </form>
            <div className="modal-footer">
              <span className="muted">不影响官方净值最终结算</span>
              <div>
                <button type="button" className="secondary" disabled={proxyBusy} onClick={() => setProxyTarget(null)}>
                  取消
                </button>
                <button type="submit" form="fund-proxy-form" className="primary" disabled={proxyBusy}>
                  {proxyBusy ? '保存中…' : '保存并刷新当日'}
                </button>
              </div>
            </div>
          </section>
        </div>
      )}
    </div>
  )
}
