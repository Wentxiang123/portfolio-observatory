import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import ReactEChartsCore from 'echarts-for-react/esm/core'
import * as echarts from 'echarts/core'
import { BarChart, PieChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, GraphicComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import './App.css'
import { CurrencyPanels } from './CurrencyPanels'
import { HoldingLinkControl } from './HoldingLinkControl'
import { TotalAssetsCard } from './TotalAssetsCard'
import { invalidatePortfolioQueries, qk, queryClient } from './queries'
import { api } from './api'
import {
  buildHashUrl,
  NAV_ITEMS,
  parseHashRoute,
  resolveRouteTitle,
  type RouteId,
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
  ASSET_TYPE_LABELS,
  COMMON_CURRENCIES,
  PROFIT_KIND_LABELS,
  convertCurrencyAmount,
  divideExactDecimalStrings,
  formatDateTime,
  formatFlexibleNumber,
  formatPct,
  sourceDisplayLabel,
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

echarts.use([BarChart, PieChart, GridComponent, TooltipComponent, GraphicComponent, CanvasRenderer])
function ReactECharts(props: Omit<React.ComponentProps<typeof ReactEChartsCore>, 'echarts'>) {
  return <ReactEChartsCore {...props} echarts={echarts} />
}

import type { ImportUploadOptions, ImportUploadResult } from './features/imports/ImportCenter'

const ImportCenter = lazy(() =>
  import('./features/imports/ImportCenter').then((m) => ({ default: m.ImportCenter })),
)
const ManualHoldingsManager = lazy(() =>
  import('./ManualHoldingsManager').then((m) => ({ default: m.ManualHoldingsManager })),
)
const NewsDesk = lazy(() => import('./NewsDesk').then((m) => ({ default: m.NewsDesk })))
const PnlCalendar = lazy(() => import('./PnlCalendar').then((m) => ({ default: m.PnlCalendar })))
const PortfolioInsights = lazy(() =>
  import('./PortfolioInsights').then((m) => ({ default: m.PortfolioInsights })),
)
const TradesPage = lazy(() => import('./TradesPage').then((m) => ({ default: m.TradesPage })))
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
  const [page, setPage] = useState<RouteId>(() => parseHashRoute(window.location.hash))
  useEffect(() => {
    const onHash = () => setPage(parseHashRoute(window.location.hash))
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])
  useEffect(() => {
    document.title = resolveRouteTitle(page)
  }, [page])

  const [analyticsTab, setAnalyticsTab] = useState<'insights' | 'ledger'>('insights')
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
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [showTradeImportModal, setShowTradeImportModal] = useState(false)
  const [, setAudit] = useState<{ action: string; target: string; created_at: string }[]>([])
  const [priceSymbol, setPriceSymbol] = useState('')
  const [priceValue, setPriceValue] = useState('')
  const [priceTime, setPriceTime] = useState('')
  const [priceSource, setPriceSource] = useState('')
  const [importPlatform, setImportPlatform] = useState('OKX')
  const [importCurrency, setImportCurrency] = useState('USDT')
  const [priceCurrency, setPriceCurrency] = useState('USD')
  const [priceAccount, setPriceAccount] = useState('')

  const navigate = useCallback((next: RouteId) => {
    setPage(next)
    const targetHash = buildHashUrl(next)
    if (window.location.hash !== targetHash) {
      window.history.replaceState(null, '', targetHash)
    }
    setError('')
  }, [])

  useEffect(() => {
    void api<{ version?: string; owner_fingerprint?: string }>('/health')
      .then((h) => {
        if (h?.version) setAppVersion(h.version)
        if (h?.owner_fingerprint) setOwnerKey(h.owner_fingerprint)
      })
      .catch(() => {
        /* keep compile-time __APP_VERSION__ fallback */
      })
  }, [])

  const needCoreData = page !== 'settings' && page !== 'trades'
  const accountsQuery = useQuery({
    queryKey: qk.accounts(ownerKey),
    queryFn: () => api<Account[]>('/accounts'),
    enabled: page !== 'trades',
  })
  const dashboardQuery = useQuery({
    queryKey: qk.dashboard(ownerKey),
    queryFn: () => api<Dashboard>(`/dashboard/${aid}`),
    enabled: needCoreData,
  })
  const batchesQuery = useQuery({
    queryKey: qk.batches(ownerKey),
    queryFn: () => api<Batch[]>(`/batches?aid=${aid}`),
    enabled: needCoreData,
    refetchInterval: (query) =>
      page === 'upload' && (query.state.data ?? []).some((b) => ['queued', 'parsing'].includes(b.status))
        ? 2000
        : false,
  })
  const profilesQuery = useQuery({
    queryKey: qk.profiles(ownerKey),
    queryFn: () => fetchProfilesSnapshot().catch(() => null),
    enabled: needCoreData,
    staleTime: 60_000,
  })

  const accounts = accountsQuery.data ?? []
  const dashboard = dashboardQuery.data ?? null
  const batches = batchesQuery.data ?? []
  const profilesByKey: Record<string, ResearchProfile> = profilesQuery.data?.profiles_by_key ?? {}
  const activeError =
    error ||
    (needCoreData && dashboardQuery.error instanceof Error ? dashboardQuery.error.message : '')

  const load = useCallback(async () => {
    await Promise.all([
      invalidatePortfolioQueries(ownerKey),
      accountsQuery.refetch(),
      dashboardQuery.refetch(),
      batchesQuery.refetch(),
      profilesQuery.refetch(),
    ])
    setError('')
  }, [ownerKey, accountsQuery, dashboardQuery, batchesQuery, profilesQuery])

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

  const openInsights = useCallback(
    (currency?: string) => {
      setAnalyticsTab('insights')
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
            <span className="eyebrow">PROFIT EXPLAINED</span>
            <h2>这笔收益，从哪里来？</h2>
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

  function holdingOverviewTable(hv: HoldingView) {
    return (
      <div className="table-scroll">
        <table>
          <thead>
            <tr>
              <th>资产 / 来源</th>
              <th>来源</th>
              <th>当前市值 / 估值时间</th>
              <th>收益 / 收益率</th>
              <th>成本 / 数量</th>
              <th>行情链接</th>
            </tr>
          </thead>
          <tbody>
            {hv.positions.map((p) => {
              const disp = resolveAssetDisplay(p.symbol, p.instrument_key, profilesByKey)
              return (
                <tr key={`${p.account_id}:${p.symbol}:${p.source}`} className={p.needs_choice ? 'row-conflict' : ''}>
                  <td>
                    <div className="asset-ident">
                      <span className="asset-symbol">{p.symbol.slice(0, 1)}</span>
                      <div className="asset-ident-body">
                        <div className="asset-title-line">
                          <b>{disp.symbol}</b>
                          {disp.officialName && disp.officialName !== disp.symbol && (
                            <span className="official-name">{disp.officialName}</span>
                          )}
                        </div>
                        <small>{sourceDisplayLabel(p)} · {p.currency}</small>
                        <small>{ASSET_TYPE_LABELS[p.asset_type] ?? p.asset_type}{p.market ? ` · ${p.market}` : ''}</small>
                      </div>
                    </div>
                  </td>
                  <td>
                    <span className={`pill ${p.needs_choice ? 'warn' : p.source === 'manual' ? 'green' : ''}`}>
                      {p.needs_choice ? '待确认' : p.source === 'manual' ? '手填' : '账单'}
                    </span>
                  </td>
                  <td>
                    <b>{p.value != null ? `${formatFlexibleNumber(p.value, 4)} ${p.currency}` : '—'}</b>
                    <small>{formatDateTime(p.as_of)}</small>
                  </td>
                  <td className={pnlClass(p.profit)}>
                    {p.profit != null ? signed(p.profit, 2) : '—'}
                    {p.return != null && <small>{pct(p.return)}</small>}
                    <small>{PROFIT_KIND_LABELS[p.profit_kind] ?? p.profit_kind}</small>
                  </td>
                  <td>
                    <div>
                      总成本：{formatFlexibleNumber(p.cost, 4)}
                      {p.cost != null && p.cost_is_estimated && <span className="est-tag">推算</span>}
                      {p.cost_conflict && <span className="pill warn compact-pill">冲突</span>}
                    </div>
                    {p.avg_cost != null && (
                      <small>均价：{formatFlexibleNumber(p.avg_cost, 4)}{p.avg_cost_is_estimated ? '（估算）' : ''}</small>
                    )}
                    <small>
                      数量：{p.quantity != null ? `${p.quantity_is_estimated ? '约 ' : ''}${formatFlexibleNumber(p.quantity, 8)}` : '—'}
                      {p.quantity != null && p.quantity_is_estimated && <span className="est-tag">行情估算</span>}
                    </small>
                  </td>
                  <td>
                    <HoldingLinkControl
                      accountId={p.account_id}
                      symbol={p.symbol}
                      meta={{
                        symbol: p.symbol,
                        asset_type: p.asset_type,
                        market: p.market,
                        market_symbol: p.market_symbol,
                        market_url: p.market_url,
                        platform: p.platform,
                        currency: p.currency,
                      }}
                      onUpdated={load}
                      compact
                    />
                  </td>
                </tr>
              )
            })}
            {hv.groups
              .filter((g) => Number(g.cash) > 0)
              .map((g) => (
                <tr key={`cash:${g.currency}`} className="row-cash-position">
                  <td>
                    <div className="asset-ident">
                      <span className="asset-symbol cash-symbol">¥</span>
                      <div className="asset-ident-body">
                        <div className="asset-title-line">
                          <b>{g.currency} 现金</b>
                          <span className="pill">现金仓位</span>
                        </div>
                        <small>{g.manual_cash != null ? '手填现金' : '账本现金'} · {g.currency}</small>
                        <small>现金 · 计入总仓位与占比</small>
                      </div>
                    </div>
                  </td>
                  <td>
                    <span className={`pill ${g.manual_cash != null ? 'green' : ''}`}>
                      {g.manual_cash != null ? '手填现金' : '账本现金'}
                    </span>
                  </td>
                  <td>
                    <b>{formatFlexibleNumber(g.cash, 4)} {g.currency}</b>
                    <small>现金余额</small>
                  </td>
                  <td className="muted">—<small>现金无价格波动</small></td>
                  <td>
                    <div>可用余额：{formatFlexibleNumber(g.cash, 4)}</div>
                    <small>账本现金：{formatFlexibleNumber(g.ledger_cash ?? '0', 4)}</small>
                  </td>
                  <td className="muted">—</td>
                </tr>
              ))}
          </tbody>
        </table>
      </div>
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
    const palette = ['#0f4c81', '#0284c7', '#06b6d4', '#0d9488', '#4f46e5', '#6366f1', '#d97706', '#475569']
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
              <div><span className="eyebrow">ALLOCATION</span><h2>资产分布</h2></div>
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
                <ReactECharts style={{ height: 220, width: '54%' }} option={{ animation: false, tooltip: { trigger: 'item', backgroundColor: '#0b1628', borderColor: '#1e3a5f', borderWidth: 1, textStyle: { color: '#f8fafc', fontSize: 12 }, valueFormatter: (v: number) => `${formatFlexibleNumber(v, 2)} ${displayCurrency}` }, series: [{ type: 'pie', radius: ['64%', '84%'], label: { show: false }, itemStyle: { borderColor: '#ffffff', borderWidth: 2.5, borderRadius: 3 }, data: chartData }], graphic: [{ type: 'text', left: 'center', top: '39%', style: { text: `${positionCount}`, font: '700 28px Consolas, "Segoe UI", monospace', fill: '#0f172a' } }, { type: 'text', left: 'center', top: '58%', style: { text: '含现金仓位', fill: '#64748b', font: '600 11px "Segoe UI", sans-serif' } }] }} />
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
            <div><span className="eyebrow">ALLOCATION</span><h2>资产分布</h2></div>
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
              <ReactECharts style={{ height: 220, width: '54%' }} option={{ animation: false, tooltip: { trigger: 'item', backgroundColor: '#0b1628', borderColor: '#1e3a5f', borderWidth: 1, textStyle: { color: '#f8fafc', fontSize: 12 }, valueFormatter: (v: number) => `${formatFlexibleNumber(v, 4)} ${active.currency}` }, series: [{ type: 'pie', radius: ['64%', '84%'], label: { show: false }, itemStyle: { borderColor: '#ffffff', borderWidth: 2.5, borderRadius: 3 }, data: chartData }], graphic: [{ type: 'text', left: 'center', top: '39%', style: { text: `${positionCount}`, font: '700 28px Consolas, "Segoe UI", monospace', fill: '#0f172a' } }, { type: 'text', left: 'center', top: '58%', style: { text: `${active.currency} 仓位`, fill: '#64748b', font: '600 11px "Segoe UI", sans-serif' } }] }} />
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
        <div className="section-heading"><div><span className="eyebrow">ALLOCATION</span><h2>资产分布</h2></div><span className="pill">账本口径 · {unit}</span></div>
        {d.positions.length ? (
          <div className="allocation">
            <ReactECharts style={{ height: 220, width: '56%' }} option={{ animation: false, tooltip: { trigger: 'item', backgroundColor: '#0b1628', borderColor: '#1e3a5f', borderWidth: 1, textStyle: { color: '#f8fafc', fontSize: 12 }, valueFormatter: (v: number) => fmt(v, 4) }, series: [{ type: 'pie', radius: ['64%', '84%'], label: { show: false }, itemStyle: { borderColor: '#ffffff', borderWidth: 2.5, borderRadius: 3 }, data: [...d.positions.filter((p) => p.value).map((p, i) => ({ name: `${p.symbol} · ${platformName(p.platform)}`, value: Number(p.value), itemStyle: { color: palette[i % palette.length] } })), { name: '现金', value: Number(d.cash), itemStyle: { color: '#cbd5e1' } }] }], graphic: [{ type: 'text', left: 'center', top: '40%', style: { text: `${d.positions.length}`, font: '700 28px Consolas, "Segoe UI", monospace', fill: '#0f172a' } }, { type: 'text', left: 'center', top: '59%', style: { text: '账本持仓', fill: '#64748b', font: '600 11px "Segoe UI", sans-serif' } }] }} />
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

  const renderSettingsContent = () => {
    const holdingQuickOptions = (d?.holding_view?.positions ?? []).map((p) => ({
      id: `${p.account_id}:${p.symbol}:${p.currency}`,
      label: `${p.symbol}（${p.currency}${p.market ? ` · ${p.market}` : ''}）`,
      symbol: p.symbol,
      currency: p.currency,
      accountId: p.source === 'ledger' ? p.account_id : '',
    }))
    return (
      <Suspense fallback={<RouteFallback />}>
        <SystemStatusPage ownerKey={ownerKey} onNotice={setNotice} onError={setError} />
        <div className="two-columns">
          <Card>
            <h2>补充手工估值价格</h2>
            <p className="muted">适用于无法自动取价或需手工补录净值/收盘价的资产，带时间保存且可追溯。</p>
            <form
              className="settings-form"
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
                  await invalidatePortfolioQueries(ownerKey)
                  setNotice('估值价格已保存。')
                })
              }}
            >
              {holdingQuickOptions.length > 0 && (
                <label>
                  从当前持仓快速填入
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
                      <option key={opt.id} value={opt.id}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>
              )}
              <label>
                资产代码
                <input
                  value={priceSymbol}
                  onChange={(e) => setPriceSymbol(e.target.value)}
                  placeholder="例如：AAPL、007169 或 SOL"
                  required
                />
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
                价格所属来源
                <select value={priceAccount} onChange={(e) => setPriceAccount(e.target.value)}>
                  <option value="">自动匹配唯一资产</option>
                  {accounts.filter((a) => a.currency === priceCurrency).map((a) => (
                    <option key={a.id} value={a.id}>
                      {platformName(a.platform)} · {a.currency}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                价格 / {priceCurrency}
                <input type="number" min="0.000000000001" step="any" value={priceValue} onChange={(e) => setPriceValue(e.target.value)} required />
              </label>
              <label>
                价格时间（本机时区）
                <input type="datetime-local" value={priceTime} onChange={(e) => setPriceTime(e.target.value)} required />
              </label>
              <label>
                来源说明
                <input value={priceSource} onChange={(e) => setPriceSource(e.target.value)} placeholder="例如：moomoo 收盘价截图" required />
              </label>
              <button className="primary" disabled={busy}>保存价格</button>
            </form>
          </Card>
          <Card>
            <h2>数据导出与快捷入口</h2>
            <p className="muted">本地数据全部保存在当前电脑的 PostgreSQL 与私密目录中，可随时导出核对或备份。</p>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginTop: 12 }}>
              <a className="secondary" href="/api/holdings/export.csv" style={{ textAlign: 'center' }}>
                导出全组合持仓与现金 CSV
              </a>
              <a className="secondary" href="/api/trades/unified/export.csv" style={{ textAlign: 'center' }}>
                导出统一交易流水 CSV
              </a>
              <button type="button" className="secondary" onClick={() => navigate('upload')}>
                前往统一导入中心 <Icon name="arrow" size={16} />
              </button>
              <button type="button" className="secondary" onClick={() => navigate('trades')}>
                查看统一交易记录 <Icon name="arrow" size={16} />
              </button>
            </div>
          </Card>
        </div>
        <details className="card" style={{ marginTop: 16 }}>
          <summary style={{ cursor: 'pointer', fontWeight: 600 }}>
            高级：旧账本自动行情关联配置（仅传统 Instrument 账本标的）
          </summary>
          <div style={{ marginTop: 12 }}>
            <MarketSettings />
          </div>
        </details>
      </Suspense>
    )
  }

  return (
    <div className="shell">
      <aside className="sidebar">
        <div className="brand"><span className="logo-mark">P<span>.</span></span><div>持仓观测站<small>PORTFOLIO OBSERVATORY</small></div></div>
        <div className="workspace-label">个人工作空间 <span>本地版</span></div>
        <nav>
          {NAV_ITEMS.map((n) => (
            <button
              key={n.id}
              aria-label={n.title}
              title={n.title}
              className={page === n.id ? 'nav-active' : ''}
              onClick={() => {
                setFocusAssetKey(null)
                navigate(n.id)
              }}
            >
              <Icon name={n.id} />
              <span>{n.title}</span>
              {n.id === 'upload' && pending > 0 && <em>{pending}</em>}
            </button>
          ))}
        </nav>
        <div className="sidebar-note"><span className="dot" />本地数据空间<p>原始账单、账本与报告<br />都保存在这台电脑上。</p></div>
      </aside>
      <main>
        <header className="topbar"><span>工作空间 <b>/</b> {NAV_ITEMS.find((n) => n.id === page)?.title}</span><div><span className="local-badge"><i />LOCAL MODE</span><span>{today}</span></div></header>
        <div className="content">
          <div className="page-title">
            <div><span className="eyebrow">YOUR MONEY, IN PERSPECTIVE</span><h1>{NAV_ITEMS.find((n) => n.id === page)?.title}<span className="title-dot">.</span></h1><p>从账单到持仓，从收益到原因。</p></div>
            <div className="page-actions"><span className="portfolio-badge">我的投资账户 · 全部平台</span><button className="secondary" title="导出已入账交易账本冻结报告（不含未入账手填快照）" onClick={() => void exportReport()} disabled={busy || !d?.event_count}><Icon name="download" />导出账本报告</button></div>
          </div>
          {activeError && <div className="toast error" role="alert">{activeError}<button aria-label="关闭错误" onClick={() => setError('')}>×</button></div>}
          {notice && <div className="toast success" role="status">{notice}<button aria-label="关闭提示" onClick={() => setNotice('')}>×</button></div>}
          {page === 'trades' ? (
            <Suspense fallback={<RouteFallback />}>
              <TradesPage
                ownerKey={ownerKey}
                onOpenImport={() => navigate('upload')}
                onOpenPositions={(sym) => openPositions(sym)}
                onMutated={() => { void invalidatePortfolioQueries(ownerKey) }}
              />
            </Suspense>
          ) : page === 'settings' ? (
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
              {page !== 'upload' && page !== 'news' && page !== 'calendar' && (
                <div className="data-strip">
                  <span><i className="dot" />{useHoldingStrip ? <>{positionsStatusText}<b> {hvUnit}</b></> : <>{quoteTimes.length ? `价格时间 ${quoteTimes.join(' / ')} · 已存估值` : '尚未形成完整估值'}<b> {unit}</b></>}</span>
                  {page === 'analytics' && analyticsTab === 'insights' && !d.positions.length ? (
                    <button disabled={busy} onClick={() => void act(async () => { await load(); setNotice('已刷新组合透视数据。') })}><Icon name="refresh" size={15} />刷新组合数据</button>
                  ) : (
                    <button disabled={busy || !d.positions.length} onClick={() => void act(async () => { await api('/quotes/refresh', {}); await load(); setNotice('已请求后台行情更新，请留意最新行情时间。') })}><Icon name="refresh" size={15} />更新持仓行情</button>
                  )}
                </div>
              )}

              {page === 'overview' && d.multi_currency && (
                <CurrencyPanels data={d} profilesByKey={profilesByKey} displayCurrency={displayCurrency} onChangeDisplayCurrency={handleChangeDisplayCurrency} onRefreshFx={handleRefreshFx} refreshingFx={refreshingFx} onReload={load} onOpenPositions={() => navigate('positions')} />
              )}

              {page === 'overview' && !d.multi_currency && (
                <>
                  {!d.event_count && !d.holding_view?.groups.some((g) => Number(g.cash) > 0) && !d.holding_view?.positions.length && (
                    <div className="onboarding"><div><span className="eyebrow">START WITH YOUR HOLDINGS</span><h2>{pending ? '你的账单已就绪，核对后即可查看持仓。' : '导入账单或手动录入，建立你的当前持仓视图。'}</h2><p>支持直接录入/粘贴当前市值，也可导入历史账单核对入账。</p></div><div className="action-group"><button className="secondary" onClick={() => navigate('positions')}>手动录入持仓</button><button className="primary" onClick={() => navigate('upload')}>前往导入中心<Icon name="arrow" /></button></div></div>
                  )}
                  {d.holding_view ? (
                    <>
                      {d.holding_view.positions.some((p) => p.needs_choice) && (
                        <div className="conflict-banner" role="alert"><div><strong>有 {d.holding_view.positions.filter((p) => p.needs_choice).length} 项持仓同时存在账单与手填记录，待确认来源</strong><p>请前往「我的组合」显式选择采用手填或账单口径。</p></div><button className="secondary" onClick={() => navigate('positions')}>去确认来源 →</button></div>
                      )}
                      {d.holding_view.groups.length > 0 && <TotalAssetsCard groups={d.holding_view.groups} fxRates={d.fx_rates} displayCurrency={displayCurrency} onChangeCurrency={handleChangeDisplayCurrency} onRefreshFx={handleRefreshFx} refreshingFx={refreshingFx} />}
                      {d.holding_view.groups.length > 1 ? (
                        <>
                          <div className="info-note">上方总资产已按参考汇率折算汇总（含现金）；下方保留各原币种「已选来源持仓市值 + 现金」独立账面总值。以下账本盈亏与图表均按已入账账本口径展示。</div>
                          <div className="currency-grid">{d.holding_view.groups.map((g) => <Card className="currency-card" key={g.currency}><div className="section-heading"><div><span className="eyebrow">MERGED CURRENT TOTAL</span><h2>{g.currency} 合并总值</h2></div><span className="pill green">{g.count} 项持仓</span></div><strong className="currency-value">{formatFlexibleNumber(g.total_value, 4)} <small>{g.currency}</small></strong><p className="muted">{g.complete ? '已选持仓估值完整' : '含缺价或待确认冲突项'}</p><dl><div><dt>已选持仓市值</dt><dd>{formatFlexibleNumber(g.market_value, 4)}</dd></div><div><dt>现金</dt><dd>{formatFlexibleNumber(g.cash, 4)}</dd></div></dl></Card>)}</div>
                          <div className="kpi-grid kpi-grid-3">
                            <Card className="kpi"><span>账本浮动盈亏 · 账本口径</span><strong className={pnlClass(d.unrealized)}>{signed(d.unrealized)}</strong><small>相对账本持仓成本 <b className={pnlClass(d.cost_return)}>{pct(d.cost_return)}</b></small></Card>
                            <Card className="kpi"><span>已实现盈亏 · 账本口径</span><strong className={pnlClass(d.realized)}>{signed(d.realized)}</strong><small>{d.sell_count ? `卖出记录 ${d.sell_count} 笔 · 移动加权成本` : '尚无卖出 · 不计算交易胜率'}</small></Card>
                            <Card className="kpi"><span>账户范围</span><strong>{d.holding_view.groups.length} 种计价币</strong><small>已支持汇率折算汇总 · 账本归因独立展示</small></Card>
                          </div>
                        </>
                      ) : (
                        <div className="kpi-grid kpi-grid-3">
                          <Card className="kpi"><span>账本浮动盈亏 · 账本口径</span><strong className={pnlClass(d.unrealized)}>{signed(d.unrealized)}</strong><small>相对当前账本成本 <b className={pnlClass(d.cost_return)}>{pct(d.cost_return)}</b></small></Card>
                          <Card className="kpi"><span>已实现盈亏 · 账本口径</span><strong className={pnlClass(d.realized)}>{signed(d.realized)}</strong><small>{d.sell_count ? `卖出记录 ${d.sell_count} 笔 · 移动加权成本` : '尚无卖出 · 不计算交易胜率'}</small></Card>
                          <Card className="kpi"><span>账户范围</span><strong>{accounts.length || (d.sources?.filter((s) => s.event_count > 0).length ?? 0)} 个账户 · {d.holding_view.groups[0]?.currency ?? unit}</strong><small>已选来源合并展示 · 旧分析标明账本口径</small></Card>
                        </div>
                      )}
                      <Card><div className="section-heading"><div><span className="eyebrow">SELECTED CURRENT HOLDINGS</span><h2>已选当前持仓</h2></div><button className="text-button" onClick={() => navigate('positions')}>管理 / 手填录入<Icon name="arrow" size={16} /></button></div>{d.holding_view.positions.length ? holdingOverviewTable(d.holding_view) : <Empty title="还没有已选持仓">可在「我的组合」手动新增或粘贴持仓，或在导入中心上传账单。</Empty>}</Card>
                    </>
                  ) : (
                    <div className="kpi-grid"><Card className="hero-kpi"><span>账户资产 {d.complete_valuation ? '' : '· 已定价部分'}</span><strong>{fmt(d.known_value)}<small>{unit}</small></strong><div><span>持仓 {d.positions.length} 项</span><span>现金 {fmt(d.cash, 4)}</span></div><div className="decorative-rings" aria-hidden="true" /></Card><Card className="kpi"><span>持仓浮动盈亏</span><strong className={pnlClass(d.unrealized)}>{signed(d.unrealized)}</strong><small>相对当前持仓成本 <b className={pnlClass(d.cost_return)}>{pct(d.cost_return)}</b></small></Card><Card className="kpi"><span>已实现盈亏</span><strong className={pnlClass(d.realized)}>{signed(d.realized)}</strong><small>{d.sell_count ? `卖出记录 ${d.sell_count} 笔 · 移动加权成本` : '尚无卖出 · 不计算交易胜率'}</small></Card><Card className="kpi"><span>账户范围</span><strong>{d.sources?.filter((s) => s.event_count > 0).length ?? 0} 个平台来源</strong><small>统一管理 · 按原始计价币展示</small></Card></div>
                  )}
                  <div className="dashboard-grid">
                    {renderAllocationCard()}
                    <Card><div className="section-heading"><div><span className="eyebrow">PURCHASE CONTRIBUTION</span><h2>哪一笔买入贡献了收益？</h2></div><div className="action-group"><span className="pill">账本口径</span><button className="text-button" onClick={() => navigate('analytics')}>查看分析<Icon name="arrow" size={16} /></button></div></div>{d.contributions.length ? <ReactECharts style={{ height: 230 }} option={{ animation: false, grid: { left: 74, right: 62, top: 14, bottom: 26 }, tooltip: { trigger: 'axis', backgroundColor: '#0b1628', borderColor: '#1e3a5f', borderWidth: 1, textStyle: { color: '#f8fafc', fontSize: 12 } }, xAxis: { type: 'value', axisLabel: { color: '#64748b', fontFamily: 'Consolas, monospace', fontSize: 11 }, splitLine: { lineStyle: { color: '#e2e8f0', type: 'dashed' } } }, yAxis: { type: 'category', data: d.contributions.map((r) => new Date(r.occurred_at).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })), axisTick: { show: false }, axisLine: { lineStyle: { color: '#cbd5e1' } }, axisLabel: { color: '#475569', fontFamily: 'Consolas, monospace', fontSize: 10.5 } }, series: [{ type: 'bar', data: d.contributions.map((r) => ({ value: Number(r.pnl), itemStyle: { color: Number(r.pnl) >= 0 ? '#059669' : '#e11d48', borderRadius: Number(r.pnl) >= 0 ? [0, 4, 4, 0] : [4, 0, 0, 4] } })), barMaxWidth: 18, label: { show: true, position: 'right', formatter: (p: { value: number }) => signed(p.value, 3), color: '#0f172a', fontFamily: 'Consolas, monospace', fontWeight: 600, fontSize: 11 } }] }} /> : <Empty title="等待可归因的买入记录">卖出发生后，批次归因暂不展示。</Empty>}<div className="card-foot">账本口径：按净取得数量与估值价格逐笔计算，已扣买入费用。</div></Card>
                  </div>
                  {attribution()}
                  {!d.holding_view && <Card><div className="section-heading"><h2>我的持仓</h2><button className="text-button" onClick={() => navigate('positions')}>全部持仓<Icon name="arrow" size={16} /></button></div>{d.positions.length ? positionsTable() : <Empty title="还没有已入账持仓" />}</Card>}
                </>
              )}

              {page === 'upload' && (
                <Suspense fallback={<RouteFallback />}>
                  <ImportCenter
                    batches={batches}
                    busy={busy}
                    error={error}
                    importPlatform={importPlatform}
                    importCurrency={importCurrency}
                    onChangePlatform={setImportPlatform}
                    onChangeCurrency={setImportCurrency}
                    onUpload={upload}
                    onOpenQuickImport={() => setShowTradeImportModal(true)}
                    onReload={load}
                    onNotice={setNotice}
                    onNavigateTrades={() => navigate('trades')}
                    onNavigateOverview={() => navigate('overview')}
                    act={act}
                    onRetractResetAudit={() => setAudit([])}
                  />
                </Suspense>
              )}

              {page === 'positions' && (
                <Suspense fallback={<RouteFallback />}>
                  {d.holding_view ? (
                    <ManualHoldingsManager accounts={accounts} holdingView={d.holding_view} ledgerPositions={d.positions} profilesByKey={profilesByKey} portfolioInsights={d.portfolio_insights} fxRates={d.fx_rates} displayCurrency={displayCurrency} onChangeDisplayCurrency={handleChangeDisplayCurrency} onRefreshFx={handleRefreshFx} refreshingFx={refreshingFx} focusAssetKey={focusAssetKey} onClearFocus={() => setFocusAssetKey(null)} onReload={load} onNotice={setNotice} onError={setError} onOpenInsights={openInsights} />
                  ) : (
                    <Card><div className="section-heading"><div><span className="eyebrow">HOLDINGS</span><h2>持仓与成本</h2></div><span className="pill">移动加权成本</span></div>{d.positions.length ? positionsTable() : <Empty title="等待持仓数据">上传完整历史，或提供已知成本的期初余额。</Empty>}</Card>
                  )}
                  <div className="two-columns">
                    {renderCashAndCostBoundaryCard()}
                    <Card><div className="section-heading"><h2>持仓完整性确认</h2><span className="pill">账本口径</span></div><p className="muted">只有你的交易、转入与转出都已入账，价格变化才能准确解释持仓变化。</p><p>持仓确认将覆盖账户内所有平台来源。</p><button className="secondary" disabled={busy || !d.event_count} onClick={() => void act(async () => { await api(`/accounts/${aid}/confirm`, {}); await load(); setNotice('已记录：你确认当前持仓与账本一致。') })}>我确认当前持仓与账本一致</button></Card>
                  </div>
                </Suspense>
              )}

              {page === 'analytics' && (
                <Suspense fallback={<RouteFallback />}>
                  <div className="analytics-subtabs" role="tablist" aria-label="收益与风险分析模式">
                    <button type="button" role="tab" aria-selected={analyticsTab === 'insights'} className={analyticsTab === 'insights' ? 'active' : ''} onClick={() => setAnalyticsTab('insights')}><b>组合透视</b><small>手填与账本统一 · 持仓结构、集中度、盈亏与情景</small></button>
                    <button type="button" role="tab" aria-selected={analyticsTab === 'ledger'} className={analyticsTab === 'ledger' ? 'active' : ''} onClick={() => setAnalyticsTab('ledger')}><b>账本复盘</b><small>原已入账交易账本口径 · 买入归因与交易复盘</small></button>
                  </div>
                  {analyticsTab === 'insights' && <PortfolioInsights insights={d.portfolio_insights} profilesByKey={profilesByKey} preferredCurrency={insightsCurrency || undefined} onSelectCurrency={setInsightsCurrency} onOpenPositions={() => openPositions()} onOpenUpload={() => navigate('upload')} />}
                  {analyticsTab === 'ledger' && d.multi_currency && <CurrencyPanels data={d} analytics />}
                  {analyticsTab === 'ledger' && !d.multi_currency && <><div className="info-note">以下收益拆解、情景压力测试与交易复盘均按「账本口径」计算，不含仅手动填写的当前市值快照。</div>{attribution()}<div className="two-columns"><Card><div className="section-heading"><div><span className="eyebrow">STRESS TEST</span><h2>如果价格发生变化</h2></div><span className="pill">账本口径 · 情景，不是预测</span></div><p className="muted">所有持仓同步涨跌，现金不变；不包含交易与汇率变化。</p><div className="scenario-grid">{d.scenarios.map((s) => <div key={s.shock}><span>资产价格 {signed(s.shock, 0)}%</span><strong className={pnlClass(s.change)}>{signed(s.change)}</strong><small>账本资产 {fmt(s.nav)} {unit}</small></div>)}</div></Card><Card><div className="section-heading"><div><span className="eyebrow">MEASUREMENT QUALITY</span><h2>指标可用性</h2></div><span className="pill">账本口径</span></div><dl><div><dt>持仓收益率</dt><dd>{pct(d.cost_return)}</dd></div><div><dt>已实现收益</dt><dd>{signed(d.realized, 4)} {unit}</dd></div><div><dt>全账户集中度</dt><dd className="muted">待统一资产标识及汇率后计算</dd></div><div><dt>TWR / 年化收益</dt><dd className="muted">缺少估值与现金流时间序列</dd></div><div><dt>夏普 / 波动率 / 最大回撤</dt><dd className="muted">缺少足够日度净值</dd></div><div><dt>交易胜率</dt><dd className="muted">尚未实现闭合交易配对</dd></div></dl></Card></div><Card><div className="section-heading"><h2>交易复盘</h2><span className="pill">账本口径</span></div><p>已入账买入 <b>{d.buy_count}</b> 笔，卖出 <b>{d.sell_count}</b> 笔。交易与独立费用合计折算为 <b>{fmt(d.fees, 8)} {unit}</b>（交易费用已包含在盈亏中，不重复扣减）。</p><p className="muted">买得更低带来更多浮盈，是事后描述。缺少下单时的目标、策略与基准，不能据此评价择时能力或策略胜率。</p></Card><Card><div className="section-heading"><h2>数据质量与风险提示</h2><span className="pill">账本口径</span></div><ul className="quality-list">{d.warnings.map((n) => <li key={n}>{n}</li>)}</ul></Card></>}
                </Suspense>
              )}

              {page === 'calendar' && (
                <Suspense fallback={<RouteFallback />}>
                  <PnlCalendar profilesByKey={profilesByKey} displayCurrency={displayCurrency} onChangeDisplayCurrency={handleChangeDisplayCurrency} onNotice={setNotice} onError={setError} />
                </Suspense>
              )}

              {page === 'news' && (
                <Suspense fallback={<RouteFallback />}>
                  <NewsDesk holdingView={d.holding_view} insights={d.portfolio_insights} profilesByKey={profilesByKey} ledgerVersion={d.ledger_version} preferredCurrency={insightsCurrency || undefined} onSelectCurrency={setInsightsCurrency} onReloadDashboard={load} onOpenPositions={openPositions} onOpenInsights={openInsights} onOpenUpload={() => navigate('upload')} />
                </Suspense>
              )}
            </>
          )}
          <footer><span>持仓观测站 · 个人本地版 v{appVersion}</span><span>金额使用十进制账本计算 · 账本版本 {d?.ledger_version ?? '—'}</span></footer>
        </div>
      </main>
      {showTradeImportModal && (
        <Suspense fallback={null}>
          <TradeImportModal defaultCurrency={importCurrency} onClose={() => setShowTradeImportModal(false)} onImported={async (msg) => { setShowTradeImportModal(false); await load(); setNotice(msg) }} />
        </Suspense>
      )}
    </div>
  )
}

export default App
