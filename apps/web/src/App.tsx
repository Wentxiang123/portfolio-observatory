import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import ReactEChartsCore from 'echarts-for-react/esm/core'
import * as echarts from 'echarts/core'
import { BarChart, PieChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, GraphicComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import './App.css'
import { CurrencyPanels } from './CurrencyPanels'
import { invalidatePortfolioQueries, qk, queryClient } from './queries'
import { api } from './api'
import { apiGet } from './api/typed'
import type { SystemStatusResp } from './SystemStatusPage'
import {
  buildHashUrl,
  NAV_ITEMS,
  parseHashState,
  resolveAnalyticsTab,
  resolveNavRoute,
  resolveReviewFocusParams,
  resolveRouteTitle,
  resolveSettingsTab,
  resolveTradesTab,
  type AnalyticsTab,
  type RouteId,
  type SettingsTab,
  type TradesTab,
} from './app/router'
import { Card, Empty, Icon } from './features/app/shared'
import {
  fmt,
  formatLocalDate,
  pct,
  platformName,
  signed,
  type Batch,
  type Position,
  type Row,
} from './features/app/constants'
import {
  COMMON_CURRENCIES,
  convertCurrencyAmount,
  divideExactDecimalStrings,
  formatDateTime,
  formatFlexibleNumber,
  formatPct,
  sumExactDecimalStrings,
  type Account,
  type FxRates,
  type HoldingView,
  type PortfolioInsights as PortfolioInsightsData,
} from './holdings'
import {
  fetchProfilesSnapshot,
  resolveAssetDisplay,
  type ResearchProfile,
} from './researchProfiles'
import { OverviewPage } from './features/overview/OverviewPage'
import { TradesCenter } from './features/trades/TradesCenter'

echarts.use([BarChart, PieChart, GridComponent, TooltipComponent, GraphicComponent, CanvasRenderer])
function ReactECharts(props: Omit<React.ComponentProps<typeof ReactEChartsCore>, 'echarts'>) {
  return <ReactEChartsCore {...props} echarts={echarts} />
}

import type { ImportUploadOptions, ImportUploadResult } from './features/imports/ImportCenter'

const ManualHoldingsManager = lazy(() =>
  import('./ManualHoldingsManager').then((m) => ({ default: m.ManualHoldingsManager })),
)
const NewsDesk = lazy(() => import('./NewsDesk').then((m) => ({ default: m.NewsDesk })))
const PnlCalendar = lazy(() => import('./PnlCalendar').then((m) => ({ default: m.PnlCalendar })))
const PortfolioInsights = lazy(() =>
  import('./PortfolioInsights').then((m) => ({ default: m.PortfolioInsights })),
)
const AnalyticsPeriodReview = lazy(() =>
  import('./AnalyticsPeriodReview').then((m) => ({ default: m.AnalyticsPeriodReview })),
)
const SystemStatusPage = lazy(() =>
  import('./SystemStatusPage').then((m) => ({ default: m.SystemStatusPage })),
)
const MarketSettings = lazy(() =>
  import('./MarketSettings').then((m) => ({ default: m.MarketSettings })),
)
const TradeImportModal = lazy(() =>
  import('./TradeImportModal').then((m) => ({ default: m.TradeImportModal })),
)

function RouteFallback() {
  return <div className="loading">正在加载页面模块…</div>
}

export type Dashboard = {
  groups?: Dashboard[]
  sources?: Dashboard[]
  multi_currency?: boolean
  holding_view?: HoldingView
  portfolio_insights?: PortfolioInsightsData
  fx_rates?: FxRates
  account: Account
  currency: string
  cash: string
  known_value: string
  complete_valuation: boolean
  cost: string
  unrealized: string | null
  realized: string
  total_pnl: string | null
  net_invested: string
  cost_return: string | null
  fees: string
  positions: Position[]
  events: Row[]
  contributions: Row[]
  warnings: string[]
  concentration: string | null
  buy_count: number
  sell_count: number
  event_count: number
  ledger_version: number
  attribution: {
    market_appreciation: string | null
    trade_fee_drag: string | null
    change_24h: string | null
    opening_pnl: string | null
    notes: string[]
  }
  scenarios: { shock: number; change: string; nav: string }[]
}

function App() {
  const [today] = useState(() =>
    new Date().toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' }),
  )
  const [greeting] = useState(() => {
    const h = new Date().getHours()
    if (h < 6) return '夜深了，早点休息'
    if (h < 12) return '早上好'
    if (h < 18) return '下午好'
    return '晚上好'
  })
  const [hashState, setHashState] = useState(() => parseHashState(window.location.hash))
  const page = hashState.route
  const navRoute = resolveNavRoute(page)
  const tradesTab = resolveTradesTab(page, hashState.query)
  const settingsTab = resolveSettingsTab(hashState.query)
  const analyticsTab = resolveAnalyticsTab(hashState.query)
  const reviewFocus = resolveReviewFocusParams(hashState.query)
  const reviewInitMonth = reviewFocus.month
  const reviewInitCurrency = reviewFocus.currency
  const reviewFocusGroupId = reviewFocus.focusGroupId
  const reviewFocusBatchId = reviewFocus.focusBatchId
  const tradeFilterStatus = hashState.query.get('status') || undefined
  const focusBatchId = hashState.query.get('batch_id') || null
  const focusSourceId = hashState.query.get('source_id') || null
  useEffect(() => {
    const sync = () => setHashState(parseHashState(window.location.hash))
    window.addEventListener('hashchange', sync)
    window.addEventListener('popstate', sync)
    return () => {
      window.removeEventListener('hashchange', sync)
      window.removeEventListener('popstate', sync)
    }
  }, [])
  useEffect(() => {
    document.title = resolveRouteTitle(page, hashState.query)
  }, [page, hashState.query])

  const [insightsCurrency, setInsightsCurrency] = useState('')
  const [focusAssetKey, setFocusAssetKey] = useState<string | null>(null)
  const [allocCurrency, setAllocCurrency] = useState('')
  const [displayCurrency, setDisplayCurrency] = useState(() => {
    try {
      return window.localStorage.getItem('portfolio_display_currency') || 'CNY'
    } catch {
      return 'CNY'
    }
  })
  const [refreshingFx, setRefreshingFx] = useState(false)
  const handleChangeDisplayCurrency = useCallback((cur: string) => {
    setDisplayCurrency(cur)
    try {
      window.localStorage.setItem('portfolio_display_currency', cur)
    } catch {
      // Ignore storage quota / privacy mode errors
    }
  }, [])

  const aid = 'all'
  const [appVersion, setAppVersion] = useState<string>(
    typeof __APP_VERSION__ === 'string' ? __APP_VERSION__ : '2.0.0',
  )
  const [ownerKey, setOwnerKey] = useState<string>('local')
  const [ownerReady, setOwnerReady] = useState<boolean>(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [showTradeImportModal, setShowTradeImportModal] = useState(false)
  const [showManualQuoteModal, setShowManualQuoteModal] = useState(false)
  const [, setAudit] = useState<{ action: string; target: string; created_at: string }[]>([])
  const [priceSymbol, setPriceSymbol] = useState('')
  const [priceValue, setPriceValue] = useState('')
  const [priceTime, setPriceTime] = useState('')
  const [priceSource, setPriceSource] = useState('')
  const [importPlatform, setImportPlatform] = useState('OKX')
  const [importCurrency, setImportCurrency] = useState('USDT')
  const [priceCurrency, setPriceCurrency] = useState('USD')
  const [priceAccount, setPriceAccount] = useState('')

  const navigate = useCallback((next: RouteId, params?: Record<string, string | null | undefined>) => {
    const targetHash = buildHashUrl(next, params)
    if (window.location.hash !== targetHash) {
      window.history.pushState(null, '', targetHash)
    }
    setHashState(parseHashState(targetHash))
    setError('')
  }, [])

  useEffect(() => {
    if (!showManualQuoteModal) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) setShowManualQuoteModal(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [showManualQuoteModal, busy])

  useEffect(() => {
    let active = true
    void api<{ version?: string; owner_fingerprint?: string }>('/health')
      .then((h) => {
        if (!active) return
        if (h?.version) setAppVersion(h.version)
        if (h?.owner_fingerprint) setOwnerKey(h.owner_fingerprint)
      })
      .catch(() => {
        /* keep compile-time __APP_VERSION__ & 'local' fallback so UI never white-screens */
      })
      .finally(() => {
        if (active) setOwnerReady(true)
      })
    return () => {
      active = false
    }
  }, [])

  const isTradesView = navRoute === 'trades'
  const isImportsView = isTradesView && tradesTab === 'imports'
  const isAnalyticsReviewView = navRoute === 'analytics' && analyticsTab === 'review'
  const needDashboard =
    ownerReady &&
    (navRoute === 'overview' ||
      navRoute === 'positions' ||
      (navRoute === 'analytics' && analyticsTab !== 'review') ||
      navRoute === 'news' ||
      (navRoute === 'settings' && (settingsTab === 'general' || showManualQuoteModal)))
  const needAccounts =
    ownerReady && (navRoute === 'overview' || navRoute === 'positions' || navRoute === 'settings')
  const needBatches = ownerReady && (navRoute === 'overview' || isTradesView)
  const needProfiles =
    ownerReady &&
    (navRoute === 'overview' ||
      navRoute === 'positions' ||
      (navRoute === 'analytics' && analyticsTab !== 'review') ||
      navRoute === 'calendar' ||
      navRoute === 'news')

  const accountsQuery = useQuery({
    queryKey: qk.accounts(ownerKey),
    queryFn: () => api<Account[]>('/accounts'),
    enabled: needAccounts,
  })
  const dashboardQuery = useQuery({
    queryKey: qk.dashboard(ownerKey),
    queryFn: () => api<Dashboard>(`/dashboard/${aid}`),
    enabled: needDashboard,
  })
  const batchesQuery = useQuery({
    queryKey: qk.batches(ownerKey),
    queryFn: () => api<Batch[]>(`/batches?aid=${aid}`),
    enabled: needBatches,
    refetchInterval: (query) =>
      isImportsView && (query.state.data ?? []).some((b) => ['queued', 'parsing'].includes(b.status))
        ? 2000
        : false,
  })
  const profilesQuery = useQuery({
    queryKey: qk.profiles(ownerKey),
    queryFn: () => fetchProfilesSnapshot().catch(() => null),
    enabled: needProfiles,
    staleTime: 60_000,
  })
  const overviewInTransitQuery = useQuery({
    queryKey: qk.trades(ownerKey, { status: 'in_transit', page_size: 1 }),
    queryFn: () => api<{ total?: number }>('/trades/unified?status=in_transit&page_size=1'),
    enabled: ownerReady && navRoute === 'overview',
    staleTime: 30_000,
  })
  // Share FULL `/system/status` payload under `qk.systemStatus(ownerKey)` so Overview -> Settings reuses cache with ZERO extra request!
  const overviewStatusHintQuery = useQuery({
    queryKey: qk.systemStatus(ownerKey),
    queryFn: () => apiGet<'/api/system/status', SystemStatusResp>('/api/system/status'),
    enabled: ownerReady && navRoute === 'overview',
    staleTime: 60_000,
  })

  const accounts = accountsQuery.data ?? []
  const dashboard = dashboardQuery.data ?? null
  const batches = batchesQuery.data ?? []
  const profilesByKey: Record<string, ResearchProfile> = profilesQuery.data?.profiles_by_key ?? {}
  const activeError =
    error ||
    (needDashboard && dashboardQuery.error instanceof Error ? dashboardQuery.error.message : '')

  const load = useCallback(async () => {
    await invalidatePortfolioQueries(ownerKey)
    setError('')
  }, [ownerKey])

  const act = useCallback(async (fn: () => Promise<void>) => {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      await fn()
    } catch (e) {
      setError(e instanceof Error ? e.message : '操作未完成')
    } finally {
      setBusy(false)
    }
  }, [])

  const handleRefreshFx = useCallback(async () => {
    setRefreshingFx(true)
    setError('')
    try {
      const updated = await api<FxRates>('/fx/refresh', {})
      queryClient.setQueryData<Dashboard | undefined>(qk.dashboard(ownerKey), (prev) =>
        prev ? { ...prev, fx_rates: updated } : prev,
      )
      setNotice(updated.error ? updated.error : `已更新参考汇率（${updated.source ?? '汇率源'}）。`)
    } catch (e) {
      setError(e instanceof Error ? e.message : '汇率刷新失败，请稍后重试。')
    } finally {
      setRefreshingFx(false)
    }
  }, [ownerKey])

  async function upload(
    file?: File,
    opts?: ImportUploadOptions,
  ): Promise<ImportUploadResult | null> {
    if (!file) return null
    let result: ImportUploadResult | null = null
    await act(async () => {
      const data = new FormData()
      data.append('file', file)
      data.append('platform', importPlatform)
      data.append('currency', importCurrency)
      data.append('sync_parse', String(opts?.syncParse ?? true))
      data.append('auto_commit', String(opts?.autoCommit ?? false))
      data.append('commit_mode', opts?.commitMode ?? 'auto')
      const tzMode = opts?.timezoneMode ?? 'auto'
      data.append('timezone_mode', tzMode)
      // Strictly avoid sending default offset/iana/confirmed unless user actively opted into manual_override!
      if (tzMode === 'manual_override') {
        if (opts?.timezoneIana) {
          data.append('timezone_iana', opts.timezoneIana)
        } else if (opts?.timezoneOffset) {
          data.append('timezone_offset', opts.timezoneOffset)
        }
        if (opts?.timezoneConfirmed) {
          data.append('timezone_confirmed', 'true')
        }
      }
      result = await api<ImportUploadResult>('/import-source', data)
      await load()
      if (result.auto_committed) {
        const cnt = result.commit_result?.new_count ?? result.payload?.rows?.length ?? 0
        const modeLabel = result.commit_mode === 'record_only' ? '仅记录交易明细' : '已入账'
        setNotice(`解析并入账完成（${modeLabel} · 新增 ${cnt} 条记录）。`)
      } else if (result.status === 'committed') {
        setNotice('该账单文件此前已入账，无需重复导入。')
      } else if (result.auto_commit_skipped_reason) {
        setNotice(`已完成解析，但未自动入账：${result.auto_commit_skipped_reason}`)
      } else if (result.status === 'review') {
        setNotice(`已完成解析（${result.payload?.rows?.length ?? 0} 条候选记录），请核对后确认入账。`)
      } else if (result.status === 'failed') {
        setNotice('文件解析未完成，请查看下方详情或重试。')
      } else {
        setNotice('文件已接收，解析完成后请核对再入账。')
      }
    })
    return result
  }

  async function exportReport() {
    await act(async () => {
      const r = await api<{ id: string }>(`/reports/${aid}`, {})
      const a = document.createElement('a')
      a.href = `/api/reports/${r.id}/download`
      a.click()
      setNotice('已生成冻结报告，包含收益原因、口径限制和完整数据快照。')
    })
  }

  const selectAnalyticsTab = useCallback(
    (next: AnalyticsTab) => {
      navigate('analytics', next === 'insights' ? undefined : { tab: next })
    },
    [navigate],
  )
  const openInsights = useCallback(
    (currency?: string) => {
      if (currency) setInsightsCurrency(currency)
      setFocusAssetKey(null)
      navigate('analytics')
    },
    [navigate],
  )
  const openPositions = useCallback(
    (assetKey?: string) => {
      setFocusAssetKey(assetKey ?? null)
      navigate('positions')
    },
    [navigate],
  )

  const d = dashboard
  const unit = d?.currency ?? 'USDT'
  const pending = batches.filter((b) => ['review', 'failed'].includes(b.status)).length
  const inTransitCount = overviewInTransitQuery.data?.total ?? 0
  const statusHint = overviewStatusHintQuery.data
  const overviewDiagnosticAlert: { title: string; detail: string } | null = (() => {
    if (!statusHint) return null
    if (statusHint.engine?.live_engine_running === false) {
      return { title: '行情引擎未运行', detail: '实时行情更新已暂停，可在系统诊断中查看详情' }
    }
    const mon = statusHint.v3_parity_monitor
    if (mon?.last_full_status === 'diff') {
      return {
        title: `全量核验发现 ${mon.last_full_diff_count ?? 0} 项差异`,
        detail: '建议前往系统诊断查看定位详情',
      }
    }
    if (mon?.last_close_status === 'diff') {
      return {
        title: `收盘核对发现 ${mon.last_close_diff_count ?? 0} 项差异`,
        detail: '建议前往系统诊断查看定位详情',
      }
    }
    if (mon?.last_incremental_status === 'diff') {
      return {
        title: `增量核验发现 ${mon.last_incremental_diff_count ?? 0} 项差异`,
        detail: '建议前往系统诊断查看定位详情',
      }
    }
    const calAlerts = statusHint.calendar?.alerts ?? []
    if (calAlerts.length > 0) {
      const first = calAlerts[0]
      return {
        title: first.title || `${first.calendar || first.market || ''} 交易日历提示`,
        detail: first.message || '请留意官方休市日历覆盖范围',
      }
    }
    return null
  })()
  const pnlClass = (value: string | null) =>
    value == null ? '' : Number(value) >= 0 ? 'positive' : 'negative'
  const quoteTimes = [
    ...new Set((d?.positions ?? []).filter((p) => p.quote).map((p) => formatLocalDate(p.quote!.as_of))),
  ]
  const hvGroups = d?.holding_view?.groups ?? []
  const hvPositions = d?.holding_view?.positions ?? []
  const hvStamps = hvPositions
    .map((p) => p.as_of)
    .filter((s): s is string => Boolean(s))
    .sort((a, b) => new Date(a).getTime() - new Date(b).getTime())
  const hvEarliestAsOf = hvStamps[0] ?? null
  const hvLatestAsOf = hvStamps[hvStamps.length - 1] ?? null
  const hvMixedTime = Boolean(hvEarliestAsOf && hvLatestAsOf && hvEarliestAsOf !== hvLatestAsOf)
  const hvUnit = hvGroups.length === 1 ? hvGroups[0].currency : hvGroups.length > 1 ? '多币种' : unit
  const hvAllComplete = hvGroups.length > 0 && hvGroups.every((g) => g.complete)
  const hvTimeSuffix = hvLatestAsOf
    ? hvMixedTime
      ? ` · 估值时间 ${formatDateTime(hvEarliestAsOf)} ~ ${formatDateTime(hvLatestAsOf)}`
      : ` · 最新估值时间 ${formatDateTime(hvLatestAsOf)}`
    : ''
  const positionsStatusText =
    !hvGroups.length || !hvPositions.length
      ? '尚未形成完整估值'
      : hvAllComplete
        ? `估值完整${hvTimeSuffix}`
        : `部分估值（含缺价持仓）${hvTimeSuffix}`
  const useHoldingStrip =
    (page === 'positions' || (page === 'analytics' && analyticsTab === 'insights')) &&
    Boolean(d?.holding_view)

  function attribution() {
    if (!d) return null
    const a = d.attribution
    return (
      <Card className="attribution">
        <div className="section-heading">
          <div>
            <h2>收益来源</h2>
          </div>
          <span className="pill">账本口径 · 金额可勾稽</span>
        </div>
        <div className="equation">
          <div>
            <small>净持仓价格贡献</small>
            <strong className={pnlClass(a.market_appreciation)}>{signed(a.market_appreciation, 4)}</strong>
          </div>
          <b>−</b>
          <div>
            <small>买入手续费拖累</small>
            <strong>{fmt(a.trade_fee_drag, 4)}</strong>
          </div>
          <b>=</b>
          <div>
            <small>当前持仓浮盈 / 浮亏</small>
            <strong className={pnlClass(d.unrealized)}>{signed(d.unrealized, 4)}</strong>
          </div>
        </div>
        {a.change_24h != null && (
          <div className="explain-strip">
            <span className="dot" />
            <p>
              参考行情的前 24 小时，持仓价值变化 <b>{signed(a.change_24h, 4)} {unit}</b>
              。窗口起点浮盈为 {signed(a.opening_pnl, 4)} {unit}。
            </p>
          </div>
        )}
        {a.change_24h != null && d.positions.length === 1 && (
          <p className="attribution-story">
            在这个参考窗口内，{d.positions[0].symbol} 从 {fmt(d.positions[0].quote?.open24h, 4)}{' '}
            变为 {fmt(d.positions[0].quote?.price, 4)} {unit}，含买入费用的单位成本为{' '}
            {fmt(d.positions[0].average_cost, 4)}。
            {Number(a.opening_pnl) < 0 && Number(d.unrealized) > 0
              ? '价格回升越过成本线，使原有持仓由浮亏转为浮盈。'
              : '窗口内价值变化与累计浮盈分别计算，不能相加。'}
          </p>
        )}
        {a.market_appreciation == null && (
          <p className="muted">
            买入批次归因需要完整行情且未发生卖出；当前不满足条件。总损益仍按现金、成本与持仓计算。
          </p>
        )}
        <details>
          <summary>计算口径与证据边界</summary>
          {a.notes.map((n) => (
            <p key={n}>{n}</p>
          ))}
        </details>
      </Card>
    )
  }

  function positionsTable() {
    return (
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>资产 / 来源</th>
              <th>净持有数量</th>
              <th>含费单位成本</th>
              <th>估值价格</th>
              <th>持仓市值</th>
              <th>浮动盈亏</th>
            </tr>
          </thead>
          <tbody>
            {d?.positions.map((p) => (
              <tr key={`${p.source_account_id}:${p.symbol}:${p.currency}`}>
                <td>
                  <div className="asset-ident">
                    <span className="asset-symbol">{p.symbol.slice(0, 1)}</span>
                    <div className="asset-ident-body">
                      <b>{p.symbol}</b>
                      <small>{platformName(p.platform)} · {p.currency}</small>
                    </div>
                  </div>
                </td>
                <td>{fmt(p.quantity, 8)}</td>
                <td>{fmt(p.average_cost, 6)}</td>
                <td>
                  {fmt(p.quote?.price, 4)}
                  <small>{p.quote?.nav_date ? `净值日期 ${p.quote.nav_date}` : p.quote ? formatLocalDate(p.quote.as_of) : '待补价格'}</small>
                  {p.quote && <small title={p.quote.source}>{p.quote.delay_label} · {p.quote.freshness}{p.quote.update_error ? ' · 更新失败，保留旧价' : ''}</small>}
                </td>
                <td>{fmt(p.value, 4)} {p.currency}</td>
                <td className={pnlClass(p.pnl)}>
                  {signed(p.pnl, 4)}
                  <small>{pct(p.return)}</small>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    )
  }

  function renderAllocationCard() {
    if (!d) return null
    const palette = ['#0d9488', '#f97316', '#eab308', '#0ea5e9', '#f43f5e', '#22c55e', '#8b5cf6', '#64748b']
    const curList = (d.portfolio_insights?.currencies ?? []).filter(
      (c) => c.total_asset_count > 0 || Number(c.cash) > 0,
    )
    if (curList.length > 0) {
      const fxRatesMap = d.fx_rates?.rates
      const canShowAllFx = curList.length > 1 && Boolean(fxRatesMap && Object.keys(fxRatesMap).length > 0)
      const activeMode = allocCurrency
        ? allocCurrency === '__ALL__' && canShowAllFx
          ? '__ALL__'
          : curList.some((c) => c.currency === allocCurrency)
            ? allocCurrency
            : canShowAllFx
              ? '__ALL__'
              : curList[0].currency
        : canShowAllFx
          ? '__ALL__'
          : [...curList].sort((a, b) => b.valued_asset_count - a.valued_asset_count || b.total_asset_count - a.total_asset_count)[0].currency

      if (activeMode === '__ALL__') {
        const convertedItems: { key: string; name: string; valueStr: string; valueNum: number; isCash?: boolean }[] = []
        const cashConvertedStrs: string[] = []
        let totalAssetCount = 0
        for (const c of curList) {
          totalAssetCount += c.total_asset_count
          for (const a of c.assets) {
            if (a.known_value != null && Number(a.known_value) > 0) {
              const conv = convertCurrencyAmount(a.known_value, c.currency, displayCurrency, fxRatesMap)
              if (conv != null) {
                const disp = resolveAssetDisplay(a.symbol, a.key, profilesByKey)
                convertedItems.push({
                  key: a.key,
                  name: `${disp.inlineText} (${c.currency})`,
                  valueStr: conv,
                  valueNum: Number(conv),
                })
              }
            }
          }
          if (Number(c.cash) > 0) {
            const convCash = convertCurrencyAmount(c.cash, c.currency, displayCurrency, fxRatesMap)
            if (convCash != null) cashConvertedStrs.push(convCash)
          }
        }
        const totalCashStr = cashConvertedStrs.length > 0 ? sumExactDecimalStrings(cashConvertedStrs) : '0'
        const totalCashNum = Number(totalCashStr)
        if (totalCashNum > 0) {
          convertedItems.push({ key: '__CASH_ALL__', name: '现金（全部币种）', valueStr: totalCashStr, valueNum: totalCashNum, isCash: true })
        }
        convertedItems.sort((a, b) => b.valueNum - a.valueNum)
        const grandTotalStr = sumExactDecimalStrings(convertedItems.map((i) => i.valueStr))
        let colorIdx = 0
        const chartData = convertedItems.map((item) => ({
          name: item.name,
          value: item.valueNum,
          itemStyle: { color: item.isCash ? '#94a3b8' : palette[colorIdx++ % palette.length] },
        }))
        const positionCount = totalAssetCount + (totalCashNum > 0 ? 1 : 0)

        return (
          <Card>
            <div className="section-heading wrap-heading">
              <div><h2>资产分布</h2></div>
              <div className="action-group">
                <span className="pill green">总仓位（含现金）· {displayCurrency}</span>
                <button type="button" className="text-button" onClick={() => openInsights()}>
                  组合透视<Icon name="arrow" size={16} />
                </button>
              </div>
            </div>
            <div className="alloc-currency-tabs" role="tablist" aria-label="切换资产分布币种">
              <button type="button" role="tab" aria-selected={true} className="preset-btn active" onClick={() => setAllocCurrency('__ALL__')}>全部 ({displayCurrency})</button>
              {curList.map((c) => (
                <button key={c.currency} type="button" role="tab" aria-selected={false} className="preset-btn" onClick={() => setAllocCurrency(c.currency)}>{c.currency} ({c.total_asset_count})</button>
              ))}
            </div>
            {chartData.length > 0 ? (
              <div className="allocation">
                <ReactECharts style={{ height: 224, width: '54%' }} option={{ animation: true, animationDuration: 420, animationEasing: 'cubicOut', tooltip: { trigger: 'item', backgroundColor: '#18181b', borderColor: '#27272a', borderWidth: 1, padding: [8, 12], textStyle: { color: '#fafaf9', fontSize: 12, fontFamily: '"Segoe UI Variable Text", "Noto Sans SC", "Microsoft YaHei UI", sans-serif' }, valueFormatter: (v: number) => `${formatFlexibleNumber(v, 2)} ${displayCurrency}` }, series: [{ type: 'pie', radius: ['65%', '86%'], label: { show: false }, emphasis: { scale: true, scaleSize: 6 }, itemStyle: { borderColor: '#ffffff', borderWidth: 3, borderRadius: 5 }, data: chartData }], graphic: [{ type: 'text', left: 'center', top: '38%', style: { text: `${positionCount}`, font: '700 30px "Segoe UI Variable Display", "Noto Sans SC", sans-serif', fill: '#18181b' } }, { type: 'text', left: 'center', top: '59%', style: { text: '含现金仓位', fill: '#6c695f', font: '500 11.5px "Segoe UI Variable Text", "Noto Sans SC", sans-serif' } }] }} />
                <div className="allocation-legend allocation-legend-scroll">
                  {convertedItems.map((item, idx) => {
                    const weightStr = divideExactDecimalStrings(item.valueStr, grandTotalStr)
                    return (
                      <div key={item.key}>
                        <span><i className={`dot ${item.isCash ? 'pale' : ''}`} style={item.isCash ? undefined : { background: chartData[idx].itemStyle.color }} /><span>{item.name}{weightStr != null && <small className="alloc-pct"> {formatPct(weightStr)}</small>}</span></span>
                        <b>{formatFlexibleNumber(item.valueStr, 2)}</b>
                      </div>
                    )
                  })}
                </div>
              </div>
            ) : (
              <Empty title="暂无可折算的持仓或现金">可前往「我的组合」补充市值或估值行情。</Empty>
            )}
            <div className="card-foot">已按当前参考汇率折算为 {displayCurrency} 统一计算仓位占比（现金计入仓位）。</div>
          </Card>
        )
      }

      const active =
        curList.find((c) => c.currency === activeMode) ??
        [...curList].sort((a, b) => b.valued_asset_count - a.valued_asset_count || b.total_asset_count - a.total_asset_count)[0]
      const valuedAssets = active.assets.filter((a) => a.known_value != null && Number(a.known_value) > 0)
      const cashNum = Number(active.cash)
      const chartData = [
        ...valuedAssets.map((a, i) => ({ name: resolveAssetDisplay(a.symbol, a.key, profilesByKey).inlineText, value: Number(a.known_value), itemStyle: { color: palette[i % palette.length] } })),
        ...(cashNum > 0 ? [{ name: '现金', value: cashNum, itemStyle: { color: '#94a3b8' } }] : []),
      ]
      const positionCount = active.total_asset_count + (cashNum > 0 ? 1 : 0)
      return (
        <Card>
          <div className="section-heading wrap-heading">
            <div><h2>资产分布</h2></div>
            <div className="action-group">
              <span className="pill green">组合口径（含现金）· {active.currency}</span>
              <button type="button" className="text-button" onClick={() => openInsights(active.currency)}>组合透视<Icon name="arrow" size={16} /></button>
            </div>
          </div>
          {curList.length > 1 && (
            <div className="alloc-currency-tabs" role="tablist" aria-label="切换资产分布币种">
              {canShowAllFx && <button type="button" role="tab" aria-selected={false} className="preset-btn" onClick={() => setAllocCurrency('__ALL__')}>全部 ({displayCurrency})</button>}
              {curList.map((c) => (
                <button key={c.currency} type="button" role="tab" aria-selected={c.currency === active.currency} className={`preset-btn ${c.currency === active.currency ? 'active' : ''}`} onClick={() => setAllocCurrency(c.currency)}>{c.currency} ({c.total_asset_count})</button>
              ))}
            </div>
          )}
          {chartData.length > 0 ? (
            <div className="allocation">
              <ReactECharts style={{ height: 224, width: '54%' }} option={{ animation: true, animationDuration: 420, animationEasing: 'cubicOut', tooltip: { trigger: 'item', backgroundColor: '#18181b', borderColor: '#27272a', borderWidth: 1, padding: [8, 12], textStyle: { color: '#fafaf9', fontSize: 12, fontFamily: '"Segoe UI Variable Text", "Noto Sans SC", "Microsoft YaHei UI", sans-serif' }, valueFormatter: (v: number) => `${formatFlexibleNumber(v, 4)} ${active.currency}` }, series: [{ type: 'pie', radius: ['65%', '86%'], label: { show: false }, emphasis: { scale: true, scaleSize: 6 }, itemStyle: { borderColor: '#ffffff', borderWidth: 3, borderRadius: 5 }, data: chartData }], graphic: [{ type: 'text', left: 'center', top: '38%', style: { text: `${positionCount}`, font: '700 30px "Segoe UI Variable Display", "Noto Sans SC", sans-serif', fill: '#18181b' } }, { type: 'text', left: 'center', top: '59%', style: { text: `${active.currency} 仓位`, fill: '#6c695f', font: '500 11.5px "Segoe UI Variable Text", "Noto Sans SC", sans-serif' } }] }} />
              <div className="allocation-legend allocation-legend-scroll">
                {active.assets.map((a) => {
                  const disp = resolveAssetDisplay(a.symbol, a.key, profilesByKey)
                  return (
                    <div key={a.key}>
                      <span><i className="dot" style={{ background: a.known_value != null && Number(a.known_value) > 0 ? palette[valuedAssets.findIndex((v) => v.key === a.key) % palette.length] : '#cbd5e1' }} /><span>{disp.inlineText}{a.weight != null && <small className="alloc-pct"> {formatPct(a.weight)}</small>}</span></span>
                      <b>{a.known_value != null ? formatFlexibleNumber(a.known_value, 4) : '缺价'}</b>
                    </div>
                  )
                })}
                {cashNum > 0 && <div><span><i className="dot pale" /><span>现金{active.cash_weight != null && <small className="alloc-pct"> {formatPct(active.cash_weight)}</small>}</span></span><b>{formatFlexibleNumber(active.cash, 4)}</b></div>}
              </div>
            </div>
          ) : (
            <Empty title={`${active.currency} 暂无已估值持仓`}>可前往「我的组合」补充市值或估值行情。</Empty>
          )}
          <div className="card-foot">按「我的组合」生效持仓与现金合并计算仓位占比（现金计入总仓位）。{active.unvalued_asset_count > 0 ? ` 当前有 ${active.unvalued_asset_count} 项缺价资产未计入占比。` : ''}</div>
        </Card>
      )
    }
    return (
      <Card>
        <div className="section-heading"><div><h2>资产分布</h2></div><span className="pill">账本口径 · {unit}</span></div>
        {d.positions.length ? (
          <div className="allocation">
            <ReactECharts style={{ height: 224, width: '56%' }} option={{ animation: true, animationDuration: 420, animationEasing: 'cubicOut', tooltip: { trigger: 'item', backgroundColor: '#18181b', borderColor: '#27272a', borderWidth: 1, padding: [8, 12], textStyle: { color: '#fafaf9', fontSize: 12, fontFamily: '"Segoe UI Variable Text", "Noto Sans SC", "Microsoft YaHei UI", sans-serif' }, valueFormatter: (v: number) => fmt(v, 4) }, series: [{ type: 'pie', radius: ['65%', '86%'], label: { show: false }, emphasis: { scale: true, scaleSize: 6 }, itemStyle: { borderColor: '#ffffff', borderWidth: 3, borderRadius: 5 }, data: [...d.positions.filter((p) => p.value).map((p, i) => ({ name: `${p.symbol} · ${platformName(p.platform)}`, value: Number(p.value), itemStyle: { color: palette[i % palette.length] } })), { name: '现金', value: Number(d.cash), itemStyle: { color: '#cbd5e1' } }] }], graphic: [{ type: 'text', left: 'center', top: '39%', style: { text: `${d.positions.length}`, font: '700 30px "Segoe UI Variable Display", "Noto Sans SC", sans-serif', fill: '#18181b' } }, { type: 'text', left: 'center', top: '59%', style: { text: '账本持仓', fill: '#6c695f', font: '500 11.5px "Segoe UI Variable Text", "Noto Sans SC", sans-serif' } }] }} />
            <div className="allocation-legend">{d.positions.map((p, i) => <div key={`${p.source_account_id}:${p.symbol}`}><span><i className="dot" style={{ background: palette[i % palette.length] }} /><span>{p.symbol} · {platformName(p.platform)}</span></span><b>{fmt(p.value)}</b></div>)}<div><span><i className="dot pale" /><span>现金</span></span><b>{fmt(d.cash, 4)}</b></div></div>
          </div>
        ) : (
          <Empty title="还没有生效持仓">可在「我的组合」手动录入持仓，或在导入中心上传账单。</Empty>
        )}
        <div className="card-foot">按已入账账本统计；当前总市值请以上方合并视图为准。</div>
      </Card>
    )
  }

  function renderCashAndCostBoundaryCard() {
    if (!d) return null
    const hv = d.holding_view
    if (!hv || hv.groups.length === 0) {
      return (
        <Card>
          <div className="section-heading"><h2>现金与投入边界</h2><span className="pill">账本口径</span></div>
          {d.multi_currency ? (
            <>{d.groups?.map((g) => <p key={g.currency}>{g.currency}：现金 {fmt(g.cash, 8)} · 持仓成本 {fmt(g.cost, 8)}</p>)}</>
          ) : (
            <>
              <dl>
                <div><dt>现金余额</dt><dd>{fmt(d.cash, 8)} {unit}</dd></div>
                <div><dt>同币种净流入与期初基准</dt><dd>{fmt(d.net_invested, 8)} {unit}</dd></div>
                <div><dt>当前持仓成本</dt><dd>{fmt(d.cost, 8)} {unit}</dd></div>
              </dl>
              <p className="muted">平台之间的内部转账不能作为新增投入；各来源保留原始余额核对。</p>
            </>
          )}
        </Card>
      )
    }

    const rates = d.fx_rates?.rates
    const ledgerByCur = new Map<string, Dashboard>()
    for (const lg of d.groups ?? []) ledgerByCur.set(lg.currency, lg)
    if (!d.multi_currency && d.currency && d.currency !== '多币种' && !ledgerByCur.has(d.currency)) ledgerByCur.set(d.currency, d)

    const allAssets = hv.assets ?? []
    let totalMissingCostCount = 0
    const convertedCashList: string[] = []
    const convertedCostList: string[] = []
    let fxComplete = Boolean(rates && Object.keys(rates).length > 0)

    const currencyRows = hv.groups.map((g) => {
      const curAssets = allAssets.filter((a) => a.currency === g.currency)
      const costValues = curAssets.map((a) => a.cost).filter((c): c is string => c != null && c !== '')
      const knownCost = costValues.length > 0 ? sumExactDecimalStrings(costValues) : null
      const missingCostCount = curAssets.length - costValues.length
      totalMissingCostCount += missingCostCount
      const lg = ledgerByCur.get(g.currency)
      const ledgerNetInvested = lg && lg.event_count > 0 && lg.net_invested != null ? lg.net_invested : null
      if (fxComplete) {
        const convCash = convertCurrencyAmount(g.cash, g.currency, displayCurrency, rates)
        if (convCash != null) convertedCashList.push(convCash)
        else fxComplete = false
        if (knownCost != null) {
          const convCost = convertCurrencyAmount(knownCost, g.currency, displayCurrency, rates)
          if (convCost != null) convertedCostList.push(convCost)
          else fxComplete = false
        }
      }
      return { currency: g.currency, cash: g.cash, manualCash: g.manual_cash, ledgerCash: g.ledger_cash ?? '0', knownCost, costCount: costValues.length, assetCount: curAssets.length, missingCostCount, ledgerNetInvested }
    })

    const totalCashConv = fxComplete ? sumExactDecimalStrings(convertedCashList) : null
    const totalCostConv = fxComplete && convertedCostList.length > 0 ? sumExactDecimalStrings(convertedCostList) : null

    return (
      <Card>
        <div className="section-heading"><h2>现金与投入边界</h2><span className="pill green">组合口径 · 含手填与账本</span></div>
        <dl>
          {totalCashConv != null && <div><dt>现金余额合计（折算）</dt><dd>{fmt(totalCashConv, 2)} {displayCurrency}</dd></div>}
          {totalCostConv != null && <div><dt>已知持仓成本（折算）{totalMissingCostCount > 0 && <small className="boundary-subnote"> · 缺 {totalMissingCostCount} 项成本</small>}</dt><dd>{fmt(totalCostConv, 2)} {displayCurrency}</dd></div>}
          {currencyRows.map((row) => (
            <div key={row.currency} className="boundary-currency-row">
              <dt><b>{row.currency}</b> 现金 / 已知成本{row.ledgerNetInvested != null && <small className="boundary-subnote">账本净流入 {formatFlexibleNumber(row.ledgerNetInvested, 4)} {row.currency}</small>}</dt>
              <dd className="boundary-currency-values">
                <span>现金 {formatFlexibleNumber(row.cash, 4)} {row.currency}{row.manualCash != null ? '（手填）' : ''}</span>
                <small>{row.knownCost != null ? `成本 ${formatFlexibleNumber(row.knownCost, 4)} ${row.currency}（${row.costCount}/${row.assetCount} 项）` : row.assetCount > 0 ? `成本未填（${row.assetCount} 项缺成本）` : '暂无持仓成本'}</small>
                {row.manualCash != null && Number(row.ledgerCash) > 0 && <small>账本原现金 {formatFlexibleNumber(row.ledgerCash, 8)} {row.currency}</small>}
              </dd>
            </div>
          ))}
        </dl>
        <p className="muted">平台之间的内部转账不能作为新增投入；各币种现金优先采用手填余额并计入仓位，缺失成本的手填持仓不以 0 计入总成本。</p>
      </Card>
    )
  }

  const renderSettingsContent = () => (
    <Suspense fallback={<RouteFallback />}>
      <SystemStatusPage
        ownerKey={ownerKey}
        initialTab={settingsTab}
        onChangeTab={(next: SettingsTab) =>
          navigate('settings', next === 'general' ? undefined : { tab: next })
        }
        onNotice={setNotice}
        onError={setError}
        onOpenManualQuote={() => setShowManualQuoteModal(true)}
        onExportReport={() => void exportReport()}
        canExportReport={Boolean(d?.event_count) && !busy}
        onOpenImport={() => navigate('trades', { tab: 'imports' })}
        onOpenTrades={() => navigate('trades')}
        diagnosticsSlot={
          <div className="panel-card">
            <h3 style={{ marginBottom: 8 }}>旧账本行情关联配置</h3>
            <MarketSettings />
          </div>
        }
      />
    </Suspense>
  )

  const renderManualQuoteModal = () => {
    if (!showManualQuoteModal) return null
    const holdingQuickOptions = (d?.holding_view?.positions ?? []).map((p) => ({
      id: `${p.account_id}:${p.symbol}:${p.currency}`,
      label: `${p.symbol}（${p.currency}${p.market ? ` · ${p.market}` : ''}）`,
      symbol: p.symbol,
      currency: p.currency,
      accountId: p.source === 'ledger' ? p.account_id : '',
    }))
    return (
      <div className="modal-backdrop">
        <section className="modal" role="dialog" aria-modal="true" aria-label="手工补价">
          <div className="modal-header">
            <h2>手工补价</h2>
            <button type="button" className="close" aria-label="关闭" onClick={() => setShowManualQuoteModal(false)}>×</button>
          </div>
          <form
            onSubmit={(e) => {
              e.preventDefault()
              void act(async () => {
                await api('/quotes', {
                  account_id: priceAccount || null,
                  symbol: priceSymbol.trim().toUpperCase(),
                  currency: priceCurrency,
                  price: priceValue,
                  as_of: new Date(priceTime).toISOString(),
                  source: priceSource,
                })
                setShowManualQuoteModal(false)
                await invalidatePortfolioQueries(ownerKey)
                setNotice('估值价格已保存。')
              })
            }}
          >
            <div className="modal-body settings-form">
              {holdingQuickOptions.length > 0 && (
                <label>
                  从持仓填入
                  <select
                    aria-label="从当前持仓快速填入"
                    value=""
                    onChange={(e) => {
                      const hit = holdingQuickOptions.find((x) => x.id === e.target.value)
                      if (!hit) return
                      setPriceSymbol(hit.symbol)
                      setPriceCurrency(hit.currency)
                      setPriceAccount(hit.accountId)
                    }}
                  >
                    <option value="">选择已有持仓（可选）…</option>
                    {holdingQuickOptions.map((opt) => (
                      <option key={opt.id} value={opt.id}>{opt.label}</option>
                    ))}
                  </select>
                </label>
              )}
              <label>
                资产代码
                <input value={priceSymbol} onChange={(e) => setPriceSymbol(e.target.value)} placeholder="如 AAPL、007169" required />
              </label>
              <label>
                计价币
                <select
                  aria-label="估值计价币"
                  value={priceCurrency}
                  onChange={(e) => {
                    setPriceCurrency(e.target.value)
                    setPriceAccount('')
                  }}
                >
                  {[...new Set(['USD', 'CNY', 'USDT', 'HKD', 'MYR', ...COMMON_CURRENCIES, ...accounts.map((a) => a.currency)])].map((c) => (
                    <option key={c}>{c}</option>
                  ))}
                </select>
              </label>
              <label>
                所属来源
                <select value={priceAccount} onChange={(e) => setPriceAccount(e.target.value)}>
                  <option value="">自动匹配唯一资产</option>
                  {accounts.filter((a) => a.currency === priceCurrency).map((a) => (
                    <option key={a.id} value={a.id}>{platformName(a.platform)} · {a.currency}</option>
                  ))}
                </select>
              </label>
              <label>
                价格 / {priceCurrency}
                <input type="number" min="0.000000000001" step="any" value={priceValue} onChange={(e) => setPriceValue(e.target.value)} required />
              </label>
              <label>
                价格时间
                <input type="datetime-local" value={priceTime} onChange={(e) => setPriceTime(e.target.value)} required />
              </label>
              <label>
                来源说明
                <input value={priceSource} onChange={(e) => setPriceSource(e.target.value)} placeholder="例如：收盘截图" required />
              </label>
            </div>
            <div className="modal-footer">
              <span />
              <div>
                <button type="button" className="secondary" onClick={() => setShowManualQuoteModal(false)}>取消</button>
                <button type="submit" className="primary" disabled={busy}>保存价格</button>
              </div>
            </div>
          </form>
        </section>
      </div>
    )
  }

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand">
          <span className="logo-mark" aria-hidden="true">
            <svg width="34" height="34" viewBox="0 0 64 64" fill="none">
              <defs>
                <linearGradient id="brand-logo-bg" x1="0" y1="0" x2="0" y2="64" gradientUnits="userSpaceOnUse">
                  <stop offset="0%" stopColor="#0b2530" />
                  <stop offset="100%" stopColor="#115e59" />
                </linearGradient>
              </defs>
              <rect width="64" height="64" rx="16" fill="url(#brand-logo-bg)" />
              <rect x="1.5" y="1.5" width="61" height="61" rx="14.5" stroke="#ffffff" strokeOpacity="0.14" strokeWidth="1.2" />
              <rect x="13" y="38" width="8" height="13" rx="3" fill="#ffffff" fillOpacity="0.69" />
              <rect x="28" y="31" width="8" height="20" rx="3" fill="#ffffff" fillOpacity="0.85" />
              <rect x="43" y="24" width="8" height="27" rx="3" fill="#ffffff" fillOpacity="0.98" />
              <path d="M17 29L32 22L47 14" stroke="#fbbf24" strokeWidth="4" strokeLinecap="round" strokeLinejoin="round" />
              <circle cx="47" cy="14" r="7.5" fill="#fbbf24" fillOpacity="0.28" />
              <circle cx="47" cy="14" r="4.5" fill="#fbbf24" />
            </svg>
          </span>
          <div>持仓观测站<small>个人投资笔记</small></div>
        </div>
        <nav aria-label="主导航">
          {NAV_ITEMS.map((n) => (
            <button
              key={n.id}
              aria-label={n.title}
              aria-current={navRoute === n.id ? 'page' : undefined}
              title={n.title}
              className={navRoute === n.id ? 'nav-active' : ''}
              onClick={() => {
                setFocusAssetKey(null)
                navigate(n.id)
              }}
            >
              <Icon name={n.id} />
              <span>{n.title}</span>
              {n.id === 'trades' && pending > 0 && <em>{pending}</em>}
            </button>
          ))}
        </nav>
        <div className="sidebar-note">
          <span><i className="dot" />本地私密运行</span>
          <p>数据留在你的电脑里，安心慢慢看。</p>
        </div>
      </aside>
      <main>
        <header className="topbar">
          <span>{NAV_ITEMS.find((n) => n.id === navRoute)?.title}</span>
          <div>
            <span className="greeting-pill">{greeting}</span>
            <span>{today}</span>
          </div>
        </header>
        <div className="content" key={`${navRoute}:${tradesTab}:${settingsTab}`}>
          <div className="page-title">
            <div><h1>{NAV_ITEMS.find((n) => n.id === navRoute)?.title}</h1></div>
          </div>
          {activeError && <div className="toast error" role="alert">{activeError}<button aria-label="关闭错误" onClick={() => setError('')}>×</button></div>}
          {notice && <div className="toast success" role="status">{notice}<button aria-label="关闭提示" onClick={() => setNotice('')}>×</button></div>}
          {!ownerReady ? (
            <RouteFallback />
          ) : isTradesView ? (
            <TradesCenter
              ownerKey={ownerKey}
              activeTab={tradesTab}
              initialStatus={tradeFilterStatus}
              focusBatchId={focusBatchId}
              focusSourceId={focusSourceId}
              pendingBatches={pending}
              batches={batches}
              busy={busy}
              error={error}
              importPlatform={importPlatform}
              importCurrency={importCurrency}
              onSelectTab={(tab: TradesTab, params?: { status?: string; batch_id?: string; source_id?: string }) => {
                navigate('trades', {
                  tab: tab === 'records' ? undefined : tab,
                  status: params?.status,
                  batch_id: params?.batch_id,
                  source_id: params?.source_id,
                })
              }}
              onChangePlatform={setImportPlatform}
              onChangeCurrency={setImportCurrency}
              onUpload={upload}
              onOpenQuickImport={() => setShowTradeImportModal(true)}
              onReload={load}
              onNotice={setNotice}
              onError={setError}
              onOpenPositions={(sym) => openPositions(sym)}
              onOpenReviewMonth={(params) => {
                const fg = params.focusGroupId || undefined
                const fb = fg ? undefined : (params.focusBatchId || undefined)
                navigate('analytics', {
                  tab: 'review',
                  month: params.month || undefined,
                  currency: params.currency || undefined,
                  focus_group_id: fg,
                  focus_batch_id: fb,
                })
              }}
              onNavigateOverview={() => navigate('overview')}
              act={act}
              onRetractResetAudit={() => setAudit([])}
            />
          ) : navRoute === 'calendar' ? (
            <Suspense fallback={<RouteFallback />}>
              <PnlCalendar profilesByKey={profilesByKey} displayCurrency={displayCurrency} onChangeDisplayCurrency={handleChangeDisplayCurrency} onNotice={setNotice} onError={setError} />
            </Suspense>
          ) : navRoute === 'analytics' ? (
            <Suspense fallback={<RouteFallback />}>
              <div className="analytics-subtabs" role="tablist" aria-label="收益与风险分析模式">
                <button
                  type="button"
                  role="tab"
                  aria-selected={analyticsTab === 'insights'}
                  className={analyticsTab === 'insights' ? 'active' : ''}
                  onClick={() => selectAnalyticsTab('insights')}
                >
                  <b>组合透视</b>
                  <small>手填与账本统一 · 当前持仓结构、集中度与情景</small>
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={analyticsTab === 'review'}
                  className={analyticsTab === 'review' ? 'active' : ''}
                  onClick={() => selectAnalyticsTab('review')}
                >
                  <b>区间复盘</b>
                  <small>全组合单币种月度 · 覆盖度、净流对账与证据下钻</small>
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={analyticsTab === 'ledger'}
                  className={analyticsTab === 'ledger' ? 'active' : ''}
                  onClick={() => selectAnalyticsTab('ledger')}
                >
                  <b>账本复盘</b>
                  <small>仅已入账交易账本口径 · 买入归因与交易复盘</small>
                </button>
              </div>
              {isAnalyticsReviewView ? (
                <AnalyticsPeriodReview
                  key={ownerKey}
                  ownerKey={ownerKey}
                  initialMonth={reviewInitMonth}
                  initialCurrency={reviewInitCurrency}
                  focusGroupId={reviewFocusGroupId}
                  focusBatchId={reviewFocusBatchId}
                  onSyncReviewRoute={(params) => {
                    const fg = params.focusGroupId || undefined
                    const fb = fg ? undefined : (params.focusBatchId || undefined)
                    navigate('analytics', {
                      tab: 'review',
                      month: params.month || undefined,
                      currency: params.currency || undefined,
                      focus_group_id: fg,
                      focus_batch_id: fb,
                    })
                  }}
                  onOpenCalendar={() => navigate('calendar')}
                  onOpenPositions={(sym) => openPositions(sym)}
                  onOpenNews={() => navigate('news')}
                  onOpenImports={() => navigate('trades', { tab: 'imports' })}
                  onOpenManualQuote={() => setShowManualQuoteModal(true)}
                  onOpenMarketSettings={() => navigate('settings', { tab: 'diagnostics' })}
                  onOpenInsights={(cur) => openInsights(cur)}
                  onOpenTradeFilter={(params) => navigate('trades', params)}
                />
              ) : !d ? (
                <div className="loading">
                  {error ? (
                    <>
                      <div>本地账本暂未加载，请根据上方错误信息检查后刷新。</div>
                      <div style={{ marginTop: 14 }}>
                        <button className="secondary" disabled={busy} onClick={() => void act(load)}>
                          重新加载
                        </button>
                      </div>
                    </>
                  ) : (
                    '正在读取本地账本…'
                  )}
                </div>
              ) : (
                <>
                  <div className="data-strip">
                    <span>
                      <i className="dot" />
                      {useHoldingStrip ? (
                        <>
                          {positionsStatusText}
                          <b> {hvUnit}</b>
                        </>
                      ) : (
                        <>
                          {quoteTimes.length ? `价格时间 ${quoteTimes.join(' / ')} · 已存估值` : '尚未形成完整估值'}
                          <b> {unit}</b>
                        </>
                      )}
                    </span>
                    {analyticsTab === 'insights' && !d.positions.length ? (
                      <button
                        disabled={busy}
                        onClick={() =>
                          void act(async () => {
                            await load()
                            setNotice('已刷新组合透视数据。')
                          })
                        }
                      >
                        <Icon name="refresh" size={15} />
                        刷新组合数据
                      </button>
                    ) : (
                      <button
                        disabled={busy || !d.positions.length}
                        onClick={() =>
                          void act(async () => {
                            await api('/quotes/refresh', {})
                            await load()
                            setNotice('已请求后台行情更新，请留意最新行情时间。')
                          })
                        }
                      >
                        <Icon name="refresh" size={15} />
                        更新持仓行情
                      </button>
                    )}
                  </div>
                  {analyticsTab === 'insights' && (
                    <PortfolioInsights
                      ownerKey={ownerKey}
                      insights={d.portfolio_insights}
                      profilesByKey={profilesByKey}
                      preferredCurrency={insightsCurrency || undefined}
                      onSelectCurrency={setInsightsCurrency}
                      onOpenPositions={() => openPositions()}
                      onOpenUpload={() => navigate('trades', { tab: 'imports' })}
                      onOpenReview={() => selectAnalyticsTab('review')}
                    />
                  )}
                  {analyticsTab === 'ledger' && d.event_count === 0 && (
                    <Card>
                      <Empty title="尚无已入账交易记录">
                        账本复盘仅统计已入账交易账本；若你当前仅有手填持仓或历史日历，请切换到「组合透视」或「区间复盘」。
                        <div className="action-group empty-actions" style={{ marginTop: 12 }}>
                          <button type="button" className="secondary" onClick={() => selectAnalyticsTab('review')}>
                            查看区间复盘
                          </button>
                          <button type="button" className="secondary" onClick={() => selectAnalyticsTab('insights')}>
                            查看组合透视
                          </button>
                          <button type="button" className="secondary" onClick={() => navigate('trades', { tab: 'imports' })}>
                            导入账单
                          </button>
                        </div>
                      </Empty>
                    </Card>
                  )}
                  {analyticsTab === 'ledger' && d.event_count > 0 && d.multi_currency && <CurrencyPanels data={d} analytics />}
                  {analyticsTab === 'ledger' && d.event_count > 0 && !d.multi_currency && (
                    <>
                      {attribution()}
                      <div className="two-columns">
                        <Card>
                          <div className="section-heading">
                            <div>
                              <h2>情景模拟</h2>
                            </div>
                            <span className="pill">假设，非预测</span>
                          </div>
                          <p className="muted">持仓同步涨跌，现金不变。</p>
                          <div className="scenario-grid">
                            {d.scenarios.map((s) => (
                              <div key={s.shock}>
                                <span>价格 {signed(s.shock, 0)}%</span>
                                <strong className={pnlClass(s.change)}>{signed(s.change)}</strong>
                                <small>
                                  资产 {fmt(s.nav)} {unit}
                                </small>
                              </div>
                            ))}
                          </div>
                        </Card>
                        <Card>
                          <div className="section-heading">
                            <div>
                              <h2>指标概览</h2>
                            </div>
                          </div>
                          <dl>
                            <div>
                              <dt>持仓收益率</dt>
                              <dd>{pct(d.cost_return)}</dd>
                            </div>
                            <div>
                              <dt>已实现收益</dt>
                              <dd>
                                {signed(d.realized, 4)} {unit}
                              </dd>
                            </div>
                            <div>
                              <dt>TWR / 年化收益</dt>
                              <dd className="muted">待积累时间序列</dd>
                            </div>
                            <div>
                              <dt>夏普 / 最大回撤</dt>
                              <dd className="muted">待积累日度净值</dd>
                            </div>
                          </dl>
                        </Card>
                      </div>
                      <Card>
                        <div className="section-heading">
                          <h2>交易复盘</h2>
                        </div>
                        <p>
                          买入 <b>{d.buy_count}</b> 笔，卖出 <b>{d.sell_count}</b> 笔，费用合计{' '}
                          <b>
                            {fmt(d.fees, 8)} {unit}
                          </b>
                          （已计入盈亏）。
                        </p>
                      </Card>
                      {d.warnings.length > 0 && (
                        <Card>
                          <div className="section-heading">
                            <h2>数据提示</h2>
                          </div>
                          <ul className="quality-list">
                            {d.warnings.map((n) => (
                              <li key={n}>{n}</li>
                            ))}
                          </ul>
                        </Card>
                      )}
                    </>
                  )}
                </>
              )}
            </Suspense>
          ) : navRoute === 'settings' ? (
            renderSettingsContent()
          ) : !d ? (
            <div className="loading">
              {error ? (
                <>
                  <div>本地账本暂未加载，请根据上方错误信息检查后刷新。</div>
                  <div style={{ marginTop: 14 }}><button className="secondary" disabled={busy} onClick={() => void act(load)}>重新加载</button></div>
                </>
              ) : (
                '正在读取本地账本…'
              )}
            </div>
          ) : (
            <>
              {navRoute !== 'news' && (
                <div className="data-strip">
                  <span><i className="dot" />{useHoldingStrip ? <>{positionsStatusText}<b> {hvUnit}</b></> : <>{quoteTimes.length ? `价格时间 ${quoteTimes.join(' / ')} · 已存估值` : '尚未形成完整估值'}<b> {unit}</b></>}</span>
                  <button disabled={busy || !d.positions.length} onClick={() => void act(async () => { await api('/quotes/refresh', {}); await load(); setNotice('已请求后台行情更新，请留意最新行情时间。') })}><Icon name="refresh" size={15} />更新持仓行情</button>
                </div>
              )}

              {navRoute === 'overview' && (
                <OverviewPage
                  data={d}
                  accountCount={accounts.length}
                  pendingBatches={pending}
                  inTransitCount={inTransitCount}
                  diagnosticAlert={overviewDiagnosticAlert}
                  profilesByKey={profilesByKey}
                  displayCurrency={displayCurrency}
                  fxRates={d.fx_rates}
                  refreshingFx={refreshingFx}
                  allocationCard={renderAllocationCard()}
                  onChangeDisplayCurrency={handleChangeDisplayCurrency}
                  onRefreshFx={handleRefreshFx}
                  onOpenPositions={() => navigate('positions')}
                  onOpenImports={() => navigate('trades', { tab: 'imports' })}
                  onOpenInTransit={() => navigate('trades', { status: 'in_transit' })}
                  onOpenCalendar={() => navigate('calendar')}
                  onOpenDiagnostics={() => navigate('settings', { tab: 'diagnostics' })}
                />
              )}

              {navRoute === 'positions' && (
                <Suspense fallback={<RouteFallback />}>
                  {d.holding_view ? (
                    <ManualHoldingsManager accounts={accounts} holdingView={d.holding_view} ledgerPositions={d.positions} profilesByKey={profilesByKey} portfolioInsights={d.portfolio_insights} fxRates={d.fx_rates} displayCurrency={displayCurrency} onChangeDisplayCurrency={handleChangeDisplayCurrency} onRefreshFx={handleRefreshFx} refreshingFx={refreshingFx} focusAssetKey={focusAssetKey} onClearFocus={() => setFocusAssetKey(null)} onReload={load} onNotice={setNotice} onError={setError} onOpenInsights={openInsights} />
                  ) : (
                    <Card><div className="section-heading"><div><span className="eyebrow">HOLDINGS</span><h2>持仓与成本</h2></div><span className="pill">移动加权成本</span></div>{d.positions.length ? positionsTable() : <Empty title="等待持仓数据">上传完整历史，或提供已知成本的期初余额。</Empty>}</Card>
                  )}
                  <details className="card" style={{ marginTop: 16 }}>
                    <summary style={{ cursor: 'pointer', fontWeight: 600 }}>更多：现金成本边界与持仓一致性确认</summary>
                    <div className="two-columns" style={{ marginTop: 12 }}>
                      {renderCashAndCostBoundaryCard()}
                      <Card><div className="section-heading"><h2>持仓完整性确认</h2></div><p className="muted">确认当前交易、转入与转出均已入账，覆盖全部平台来源。</p><button className="secondary" disabled={busy || !d.event_count} onClick={() => void act(async () => { await api(`/accounts/${aid}/confirm`, {}); await load(); setNotice('已确认当前持仓与账本一致。') })}>确认持仓一致</button></Card>
                    </div>
                  </details>
                </Suspense>
              )}

              {navRoute === 'news' && (
                <Suspense fallback={<RouteFallback />}>
                  <NewsDesk holdingView={d.holding_view} insights={d.portfolio_insights} profilesByKey={profilesByKey} ledgerVersion={d.ledger_version} preferredCurrency={insightsCurrency || undefined} onSelectCurrency={setInsightsCurrency} onReloadDashboard={load} onOpenPositions={openPositions} onOpenInsights={openInsights} onOpenUpload={() => navigate('trades', { tab: 'imports' })} />
                </Suspense>
              )}
            </>
          )}
          <footer><span>持仓观测站 v{appVersion}</span></footer>
        </div>
      </main>
      {renderManualQuoteModal()}
      {showTradeImportModal && (
        <Suspense fallback={null}>
          <TradeImportModal defaultCurrency={importCurrency} onClose={() => setShowTradeImportModal(false)} onImported={async (msg) => { setShowTradeImportModal(false); await load(); setNotice(msg) }} />
        </Suspense>
      )}
    </div>
  )
}

export default App
