import { useEffect, useState, useCallback, useRef } from 'react'
import type { ReactNode } from 'react'
import ReactEChartsCore from 'echarts-for-react/esm/core'
import * as echarts from 'echarts/core'
import { BarChart, PieChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, GraphicComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import './App.css'
import { CurrencyPanels } from './CurrencyPanels'
import { HoldingLinkControl } from './HoldingLinkControl'
import { ManualHoldingsManager } from './ManualHoldingsManager'
import { NewsDesk } from './NewsDesk'
import { PnlCalendar } from './PnlCalendar'
import { PortfolioInsights } from './PortfolioInsights'
import { TotalAssetsCard } from './TotalAssetsCard'
import { api } from './api'
import { MarketSettings } from './MarketSettings'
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
function ReactECharts(props: Omit<React.ComponentProps<typeof ReactEChartsCore>, 'echarts'>) { return <ReactEChartsCore {...props} echarts={echarts} /> }

type Row = Record<string, string>
type Quote = { price: string; as_of: string; source: string; open24h?: string; nav_date?: string; delay_label?: string; freshness?: string; market_state?: string; stale?: boolean; update_error?: string }
type Position = { platform?: string; currency?: string; source_account_id?: string; symbol: string; quantity: string; cost: string; average_cost: string; value: string | null; pnl: string | null; return: string | null; quote: Quote | null }
type Batch = { account_id: string; platform?: string; currency?: string; id: string; filename: string; status: string; version: number; created_at: string; payload: { rows?: Row[]; notes?: string[]; issues?: { row: number; error: string }[]; raw_text?: string } }
type Preview = { new_count: number; duplicate_count: number; cash: string; positions: Position[] }
export type Dashboard = { groups?: Dashboard[]; sources?: Dashboard[]; multi_currency?: boolean; holding_view?: HoldingView; portfolio_insights?: PortfolioInsightsData; fx_rates?: FxRates; account: Account; currency: string; cash: string; known_value: string; complete_valuation: boolean; cost: string; unrealized: string | null; realized: string; total_pnl: string | null; net_invested: string; cost_return: string | null; fees: string; positions: Position[]; events: Row[]; contributions: Row[]; warnings: string[]; concentration: string | null; buy_count: number; sell_count: number; event_count: number; ledger_version: number; attribution: { market_appreciation: string | null; trade_fee_drag: string | null; change_24h: string | null; opening_pnl: string | null; notes: string[] }; scenarios: { shock: number; change: string; nav: string }[] }
const fields = ['source_id', 'occurred_at', 'kind', 'symbol', 'currency', 'quantity', 'price', 'fee', 'fee_currency']
const labels = ['来源记录ID', '时间（含时区）', '类型', '资产', '计价币', '数量', '成交价', '费用', '费用币种']
const platformName = (s?: string) => s === 'Alipay' ? '支付宝' : s ?? ''
const kindNames: Record<string, string> = { BUY: '买入', SELL: '卖出', DEPOSIT: '转入', WITHDRAWAL: '转出', OPENING: '期初', DIVIDEND: '现金收入', FEE: '独立费用' }
const statusNames: Record<string, string> = { queued: '等待解析', parsing: '正在解析', review: '待核对', committed: '已入账', retracted: '已撤销', failed: '待人工处理' }
const fmt = (n: string | number | null | undefined, digits = 2) => n == null ? '—' : Number(n).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
const signed = (n: string | number | null | undefined, digits = 2) => n == null ? '—' : `${Number(n) > 0 ? '+' : ''}${fmt(n, digits)}`
const pct = (n: string | null) => n == null ? '—' : `${fmt(Number(n) * 100)}%`
const date = (s: string) => new Date(s).toLocaleString('zh-CN', { hour12: false })
function Icon({ name, size = 18 }: { name: string; size?: number }) {
  const paths: Record<string, ReactNode> = {
    overview: (
      <>
        <rect x="3" y="3" width="7.5" height="7.5" rx="2" />
        <rect x="13.5" y="3" width="7.5" height="7.5" rx="2" />
        <rect x="3" y="13.5" width="7.5" height="7.5" rx="2" />
        <rect x="13.5" y="13.5" width="7.5" height="7.5" rx="2" />
      </>
    ),
    upload: <path d="M12 15V4m0 0-4.5 4.5M12 4l4.5 4.5M4 15.5V18a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2.5" />,
    positions: (
      <>
        <rect x="3" y="6" width="18" height="14" rx="2" />
        <path d="M7 6V5a2 2 0 0 1 2-2h6a2 2 0 0 1 2 2v1M3 11.5h18" />
        <path d="M15.5 15.5h2.5" />
      </>
    ),
    analytics: (
      <>
        <path d="M3.5 19.5h17" />
        <path d="M5.5 15.5 10 11l3.5 2.5L19 7" />
        <path d="M15 7h4v4" />
      </>
    ),
    calendar: (
      <>
        <rect x="3.5" y="4.5" width="17" height="16" rx="2" />
        <path d="M8 2.5v4M16 2.5v4M3.5 9.5h17" />
        <path d="M8 14h3m2 0h3M8 17.5h2" />
      </>
    ),
    trades: (
      <>
        <path d="M4 7.5h15m0 0-3.5-3.5M19 7.5 15.5 11" />
        <path d="M20 16.5H5m0 0 3.5-3.5M5 16.5 8.5 20" />
      </>
    ),
    news: (
      <>
        <path d="M4 5.5A1.5 1.5 0 0 1 5.5 4h11A1.5 1.5 0 0 1 18 5.5V19a1 1 0 0 1-1 1H6a2 2 0 0 1-2-2V5.5Z" />
        <path d="M18 8h1.5A1.5 1.5 0 0 1 21 9.5V18a2 2 0 0 1-2 2h-2" />
        <path d="M7.5 8.5h7M7.5 12h7M7.5 15.5h4.5" />
      </>
    ),
    settings: (
      <>
        <circle cx="12" cy="12" r="3.2" />
        <path d="M12 2.75v2.1m0 14.3v2.1M4.75 12H2.75m18.5 0h-2m-1.88-6.48-1.48 1.48m-9.9 9.9-1.48 1.48m0-12.86 1.48 1.48m9.9 9.9 1.48 1.48" />
      </>
    ),
    arrow: <path d="M5 12h14m-5-5 5 5-5 5" />,
    refresh: <path d="M20 8a8 8 0 0 0-14-3L3 8m0-5v5h5M4 16a8 8 0 0 0 14 3l3-3m0 5v-5h-5" />,
    download: <path d="M12 3.5v12m0 0-4.5-4.5m4.5 4.5 4.5-4.5M4 17.5V19a1.5 1.5 0 0 0 1.5 1.5h13A1.5 1.5 0 0 0 20 19v-1.5" />,
  }
  return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">{paths[name] ?? paths.overview}</svg>
}
function Card({ children, className = '' }: { children: ReactNode; className?: string }) { return <section className={`card ${className}`}>{children}</section> }
function Empty({ title, children }: { title: string; children?: ReactNode }) { return <div className="empty"><Icon name="positions" size={36} /><h3>{title}</h3><p>{children}</p></div> }
function App() {
  const [today] = useState(() => new Date().toLocaleDateString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' }))
  const [page, setPage] = useState(() => {
    const h = window.location.hash.replace(/^#\/?/, '')
    if (h === 'positions' || h === 'calendar' || h === 'analytics' || h === 'news' || h === 'upload' || h === 'trades' || h === 'settings') {
      return h
    }
    return 'overview'
  })
  useEffect(() => {
    const onHash = () => {
      const h = window.location.hash.replace(/^#\/?/, '')
      if (h === 'positions' || h === 'calendar' || h === 'analytics' || h === 'news' || h === 'upload' || h === 'trades' || h === 'settings' || h === 'overview') {
        setPage(h)
      }
    }
    window.addEventListener('hashchange', onHash)
    return () => window.removeEventListener('hashchange', onHash)
  }, [])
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
  const [accounts, setAccounts] = useState<Account[]>([]), [dashboard, setDashboard] = useState<Dashboard | null>(null), [batches, setBatches] = useState<Batch[]>([])
  const [profilesByKey, setProfilesByKey] = useState<Record<string, ResearchProfile>>({})
  const [error, setError] = useState(''), [notice, setNotice] = useState(''), [busy, setBusy] = useState(false)
  const [selected, setSelected] = useState<Batch | null>(null), [rows, setRows] = useState<Row[]>([]), [preview, setPreview] = useState<Preview | null>(null)
  const [audit, setAudit] = useState<{ action: string; target: string; created_at: string }[]>([])
  const [confirmRetract, setConfirmRetract] = useState(false), [filter, setFilter] = useState('ALL')
  const [priceSymbol, setPriceSymbol] = useState('SOL'), [priceValue, setPriceValue] = useState(''), [priceTime, setPriceTime] = useState(''), [priceSource, setPriceSource] = useState('')
  const [importPlatform, setImportPlatform] = useState('OKX'), [importCurrency, setImportCurrency] = useState('USDT'), [priceCurrency, setPriceCurrency] = useState('USDT'), [priceAccount, setPriceAccount] = useState('')
  const nav = [{ id: 'overview', title: '资产总览' }, { id: 'upload', title: '导入中心' }, { id: 'positions', title: '我的组合' }, { id: 'analytics', title: '收益与风险' }, { id: 'calendar', title: '收益日历' }, { id: 'trades', title: '交易记录' }, { id: 'news', title: '消息观察' }, { id: 'settings', title: '设置与数据' }]
  const inFlightLoadsRef = useRef(0)
  const loadSeqRef = useRef(0)
  const load = useCallback(async () => {
    const seq = ++loadSeqRef.current
    inFlightLoadsRef.current += 1
    try {
      const [ac, data, bs, profSnap] = await Promise.all([
        api<Account[]>('/accounts'),
        api<Dashboard>(`/dashboard/${aid}`),
        api<Batch[]>(`/batches?aid=${aid}`),
        fetchProfilesSnapshot().catch(() => null),
      ])
      if (seq === loadSeqRef.current) {
        setAccounts(ac); setDashboard(data); setBatches(bs); setError('')
        setProfilesByKey(profSnap?.profiles_by_key ?? {})
      }
    } finally {
      inFlightLoadsRef.current -= 1
    }
  }, [aid])
  useEffect(() => { void Promise.resolve().then(load).catch(e => setError(e.message)) }, [load])
  useEffect(() => {
    if (!batches.some(b => ['queued', 'parsing'].includes(b.status))) return
    const timer = setInterval(() => { if (inFlightLoadsRef.current === 0) void load().catch(e => setError(e.message)) }, 2000)
    return () => clearInterval(timer)
  }, [batches, load])
  useEffect(() => {
    const timer = setInterval(() => { if (!document.hidden && inFlightLoadsRef.current === 0) void load().catch(e => setError(e.message)) }, 15000)
    return () => clearInterval(timer)
  }, [load])
  async function act(fn: () => Promise<void>) { setBusy(true); setError(''); setNotice(''); try { await fn() } catch (e) { setError(e instanceof Error ? e.message : '操作未完成') } finally { setBusy(false) } }
  const handleRefreshFx = useCallback(async () => {
    setRefreshingFx(true)
    setError('')
    try {
      const updated = await api<FxRates>('/fx/refresh', {})
      setDashboard((prev) => (prev ? { ...prev, fx_rates: updated } : prev))
      setNotice(updated.error ? updated.error : `已更新参考汇率（${updated.source ?? '汇率源'}）。`)
    } catch (e) {
      setError(e instanceof Error ? e.message : '汇率刷新失败，请稍后重试。')
    } finally {
      setRefreshingFx(false)
    }
  }, [])
  async function upload(file?: File) { if (!file) return; await act(async () => { const data = new FormData(); data.append('file', file); data.append('platform', importPlatform); data.append('currency', importCurrency); await api('/import-source', data); await load(); setNotice('文件已接收，解析完成后请核对再入账。') }) }
  function openBatch(b: Batch) { setSelected(b); setRows((b.payload.rows ?? []).map(r => ({ ...r }))); setPreview(null); setConfirmRetract(false) }
  async function saveReview() {
    if (!selected) return
    const updated = await api<Batch>(`/batches/${selected.id}`, { version: selected.version, rows }, 'PUT')
    setSelected({ ...selected, ...updated }); setRows(updated.payload.rows ?? []); await load()
    setPreview(await api<Preview>(`/batches/${selected.id}/preview`, {}))
  }
  async function exportReport() { await act(async () => { const r = await api<{ id: string }>(`/reports/${aid}`, {}); const a = document.createElement('a'); a.href = `/api/reports/${r.id}/download`; a.click(); setNotice('已生成冻结报告，包含收益原因、口径限制和完整数据快照。') }) }
  const openInsights = useCallback((currency?: string) => {
    setAnalyticsTab('insights')
    if (currency) setInsightsCurrency(currency)
    setFocusAssetKey(null)
    setPage('analytics')
    setError('')
  }, [])
  const openPositions = useCallback((assetKey?: string) => {
    setFocusAssetKey(assetKey ?? null)
    setPage('positions')
    setError('')
  }, [])
  const d = dashboard, unit = d?.currency ?? 'USDT', reviewUnit = selected?.currency ?? importCurrency, pending = batches.filter(b => ['review', 'failed'].includes(b.status)).length
  const pnlClass = (value: string | null) => value == null ? '' : Number(value) >= 0 ? 'positive' : 'negative'
  const quoteTimes = [...new Set((d?.positions ?? []).filter(p => p.quote).map(p => date(p.quote!.as_of)))]
  const hvGroups = d?.holding_view?.groups ?? []
  const hvPositions = d?.holding_view?.positions ?? []
  const hvStamps = hvPositions.map(p => p.as_of).filter((s): s is string => Boolean(s)).sort((a, b) => new Date(a).getTime() - new Date(b).getTime())
  const hvEarliestAsOf = hvStamps[0] ?? null
  const hvLatestAsOf = hvStamps[hvStamps.length - 1] ?? null
  const hvMixedTime = Boolean(hvEarliestAsOf && hvLatestAsOf && hvEarliestAsOf !== hvLatestAsOf)
  const hvUnit = hvGroups.length === 1 ? hvGroups[0].currency : hvGroups.length > 1 ? '多币种' : unit
  const hvAllComplete = hvGroups.length > 0 && hvGroups.every(g => g.complete)
  const hvTimeSuffix = hvLatestAsOf
    ? hvMixedTime
      ? ` · 估值时间 ${formatDateTime(hvEarliestAsOf)} ~ ${formatDateTime(hvLatestAsOf)}`
      : ` · 最新估值时间 ${formatDateTime(hvLatestAsOf)}`
    : ''
  const positionsStatusText = !hvGroups.length || !hvPositions.length
    ? '尚未形成完整估值'
    : hvAllComplete
      ? `估值完整${hvTimeSuffix}`
      : `部分估值（含缺价持仓）${hvTimeSuffix}`
  const useHoldingStrip = (page === 'positions' || (page === 'analytics' && analyticsTab === 'insights')) && Boolean(d?.holding_view)
  const movements = (d?.events ?? []).filter(e => filter === 'ALL' || e.kind === filter)
  function attribution() {
    if (!d) return null
    const a = d.attribution
    return <Card className="attribution"><div className="section-heading"><div><span className="eyebrow">PROFIT EXPLAINED</span><h2>这笔收益，从哪里来？</h2></div><span className="pill">账本口径 · 金额可勾稽</span></div>
      <div className="equation"><div><small>净持仓价格贡献</small><strong className={pnlClass(a.market_appreciation)}>{signed(a.market_appreciation, 4)}</strong></div><b>−</b><div><small>买入手续费拖累</small><strong>{fmt(a.trade_fee_drag, 4)}</strong></div><b>=</b><div><small>当前持仓浮盈 / 浮亏</small><strong className={pnlClass(d.unrealized)}>{signed(d.unrealized, 4)}</strong></div></div>
      {a.change_24h != null && <div className="explain-strip"><span className="dot" /><p>参考行情的前 24 小时，持仓价值变化 <b>{signed(a.change_24h, 4)} {unit}</b>。窗口起点浮盈为 {signed(a.opening_pnl, 4)} {unit}。</p></div>}
      {a.change_24h != null && d.positions.length === 1 && <p className="attribution-story">在这个参考窗口内，{d.positions[0].symbol} 从 {fmt(d.positions[0].quote?.open24h, 4)} 变为 {fmt(d.positions[0].quote?.price, 4)} {unit}，含买入费用的单位成本为 {fmt(d.positions[0].average_cost, 4)}。{Number(a.opening_pnl) < 0 && Number(d.unrealized) > 0 ? '价格回升越过成本线，使原有持仓由浮亏转为浮盈。' : '窗口内价值变化与累计浮盈分别计算，不能相加。'} </p>}
      {a.market_appreciation == null && <p className="muted">买入批次归因需要完整行情且未发生卖出；当前不满足条件。总损益仍按现金、成本与持仓计算。</p>}
      <details><summary>计算口径与证据边界</summary>{a.notes.map(n => <p key={n}>{n}</p>)}</details></Card>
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
            {hv.positions.map(p => {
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
            {hv.groups.filter(g => Number(g.cash) > 0).map(g => (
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
  function positionsTable() { return <div className="table-scroll"><table><thead><tr><th>资产 / 来源</th><th>净持有数量</th><th>含费单位成本</th><th>估值价格</th><th>持仓市值</th><th>浮动盈亏</th></tr></thead><tbody>{d?.positions.map(p => <tr key={`${p.source_account_id}:${p.symbol}:${p.currency}`}><td><div className="asset-ident"><span className="asset-symbol">{p.symbol.slice(0, 1)}</span><div className="asset-ident-body"><b>{p.symbol}</b><small>{platformName(p.platform)} · {p.currency}</small></div></div></td><td>{fmt(p.quantity, 8)}</td><td>{fmt(p.average_cost, 6)}</td><td>{fmt(p.quote?.price, 4)}<small>{p.quote?.nav_date ? `净值日期 ${p.quote.nav_date}` : p.quote ? date(p.quote.as_of) : '待补价格'}</small>{p.quote && <small title={p.quote.source}>{p.quote.delay_label} · {p.quote.freshness}{p.quote.update_error ? ' · 更新失败，保留旧价' : ''}</small>}</td><td>{fmt(p.value, 4)} {p.currency}</td><td className={pnlClass(p.pnl)}>{signed(p.pnl, 4)}<small>{pct(p.return)}</small></td></tr>)}</tbody></table></div> }
  function renderAllocationCard() {
    if (!d) return null
    const palette = ['#0f4c81', '#0284c7', '#06b6d4', '#0d9488', '#4f46e5', '#6366f1', '#d97706', '#475569']
    const curList = (d.portfolio_insights?.currencies ?? []).filter(
      c => c.total_asset_count > 0 || Number(c.cash) > 0,
    )
    if (curList.length > 0) {
      const fxRatesMap = d.fx_rates?.rates
      const canShowAllFx = curList.length > 1 && Boolean(fxRatesMap && Object.keys(fxRatesMap).length > 0)
      const activeMode = allocCurrency
        ? (allocCurrency === '__ALL__' && canShowAllFx ? '__ALL__' : curList.some(c => c.currency === allocCurrency) ? allocCurrency : (canShowAllFx ? '__ALL__' : curList[0].currency))
        : (canShowAllFx ? '__ALL__' : [...curList].sort((a, b) => b.valued_asset_count - a.valued_asset_count || b.total_asset_count - a.total_asset_count)[0].currency)

      if (activeMode === '__ALL__') {
        const convertedItems: { key: string; name: string; valueStr: string; valueNum: number; isCash?: boolean; origCur: string }[] = []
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
                  origCur: c.currency,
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
          convertedItems.push({
            key: '__CASH_ALL__',
            name: '现金（全部币种）',
            valueStr: totalCashStr,
            valueNum: totalCashNum,
            isCash: true,
            origCur: displayCurrency,
          })
        }
        convertedItems.sort((a, b) => b.valueNum - a.valueNum)
        const grandTotalStr = sumExactDecimalStrings(convertedItems.map(i => i.valueStr))
        let colorIdx = 0
        const chartData = convertedItems.map(item => ({
          name: item.name,
          value: item.valueNum,
          itemStyle: { color: item.isCash ? '#94a3b8' : palette[colorIdx++ % palette.length] },
        }))
        const positionCount = totalAssetCount + (totalCashNum > 0 ? 1 : 0)

        return (
          <Card>
            <div className="section-heading wrap-heading">
              <div>
                <span className="eyebrow">ALLOCATION</span>
                <h2>资产分布</h2>
              </div>
              <div className="action-group">
                <span className="pill green">总仓位（含现金）· {displayCurrency}</span>
                <button type="button" className="text-button" onClick={() => openInsights()}>
                  组合透视<Icon name="arrow" size={16} />
                </button>
              </div>
            </div>
            <div className="alloc-currency-tabs" role="tablist" aria-label="切换资产分布币种">
              <button
                type="button"
                role="tab"
                aria-selected={true}
                className="preset-btn active"
                onClick={() => setAllocCurrency('__ALL__')}
              >
                全部 ({displayCurrency})
              </button>
              {curList.map(c => (
                <button
                  key={c.currency}
                  type="button"
                  role="tab"
                  aria-selected={false}
                  className="preset-btn"
                  onClick={() => setAllocCurrency(c.currency)}
                >
                  {c.currency} ({c.total_asset_count})
                </button>
              ))}
            </div>
            {chartData.length > 0 ? (
              <div className="allocation">
                <ReactECharts
                  style={{ height: 220, width: '54%' }}
                  option={{
                    animation: false,
                    tooltip: {
                      trigger: 'item',
                      backgroundColor: '#0b1628',
                      borderColor: '#1e3a5f',
                      borderWidth: 1,
                      textStyle: { color: '#f8fafc', fontSize: 12 },
                      valueFormatter: (v: number) => `${formatFlexibleNumber(v, 2)} ${displayCurrency}`,
                    },
                    series: [
                      {
                        type: 'pie',
                        radius: ['64%', '84%'],
                        label: { show: false },
                        itemStyle: { borderColor: '#ffffff', borderWidth: 2.5, borderRadius: 3 },
                        data: chartData,
                      },
                    ],
                    graphic: [
                      {
                        type: 'text',
                        left: 'center',
                        top: '39%',
                        style: { text: `${positionCount}`, font: '700 28px Consolas, "Segoe UI", monospace', fill: '#0f172a' },
                      },
                      {
                        type: 'text',
                        left: 'center',
                        top: '58%',
                        style: { text: '含现金仓位', fill: '#64748b', font: '600 11px "Segoe UI", sans-serif' },
                      },
                    ],
                  }}
                />
                <div className="allocation-legend allocation-legend-scroll">
                  {convertedItems.map((item, idx) => {
                    const weightStr = divideExactDecimalStrings(item.valueStr, grandTotalStr)
                    return (
                      <div key={item.key}>
                        <span>
                          <i
                            className={`dot ${item.isCash ? 'pale' : ''}`}
                            style={item.isCash ? undefined : { background: chartData[idx].itemStyle.color }}
                          />
                          <span>
                            {item.name}
                            {weightStr != null && <small className="alloc-pct"> {formatPct(weightStr)}</small>}
                          </span>
                        </span>
                        <b>{formatFlexibleNumber(item.valueStr, 2)}</b>
                      </div>
                    )
                  })}
                </div>
              </div>
            ) : (
              <Empty title="暂无可折算的持仓或现金">可前往「我的组合」补充市值或估值行情。</Empty>
            )}
            <div className="card-foot">
              已按当前参考汇率折算为 {displayCurrency} 统一计算仓位占比（现金计入仓位）。
            </div>
          </Card>
        )
      }

      const active =
        curList.find(c => c.currency === activeMode) ??
        [...curList].sort((a, b) => b.valued_asset_count - a.valued_asset_count || b.total_asset_count - a.total_asset_count)[0]
      const valuedAssets = active.assets.filter(a => a.known_value != null && Number(a.known_value) > 0)
      const cashNum = Number(active.cash)
      const chartData = [
        ...valuedAssets.map((a, i) => ({
          name: resolveAssetDisplay(a.symbol, a.key, profilesByKey).inlineText,
          value: Number(a.known_value),
          itemStyle: { color: palette[i % palette.length] },
        })),
        ...(cashNum > 0 ? [{ name: '现金', value: cashNum, itemStyle: { color: '#94a3b8' } }] : []),
      ]
      const positionCount = active.total_asset_count + (cashNum > 0 ? 1 : 0)
      return (
        <Card>
          <div className="section-heading wrap-heading">
            <div>
              <span className="eyebrow">ALLOCATION</span>
              <h2>资产分布</h2>
            </div>
            <div className="action-group">
              <span className="pill green">组合口径（含现金）· {active.currency}</span>
              <button type="button" className="text-button" onClick={() => openInsights(active.currency)}>
                组合透视<Icon name="arrow" size={16} />
              </button>
            </div>
          </div>
          {curList.length > 1 && (
            <div className="alloc-currency-tabs" role="tablist" aria-label="切换资产分布币种">
              {canShowAllFx && (
                <button
                  type="button"
                  role="tab"
                  aria-selected={false}
                  className="preset-btn"
                  onClick={() => setAllocCurrency('__ALL__')}
                >
                  全部 ({displayCurrency})
                </button>
              )}
              {curList.map(c => (
                <button
                  key={c.currency}
                  type="button"
                  role="tab"
                  aria-selected={c.currency === active.currency}
                  className={`preset-btn ${c.currency === active.currency ? 'active' : ''}`}
                  onClick={() => setAllocCurrency(c.currency)}
                >
                  {c.currency} ({c.total_asset_count})
                </button>
              ))}
            </div>
          )}
          {chartData.length > 0 ? (
            <div className="allocation">
              <ReactECharts
                style={{ height: 220, width: '54%' }}
                option={{
                  animation: false,
                  tooltip: {
                    trigger: 'item',
                    backgroundColor: '#0b1628',
                    borderColor: '#1e3a5f',
                    borderWidth: 1,
                    textStyle: { color: '#f8fafc', fontSize: 12 },
                    valueFormatter: (v: number) => `${formatFlexibleNumber(v, 4)} ${active.currency}`,
                  },
                  series: [
                    {
                      type: 'pie',
                      radius: ['64%', '84%'],
                      label: { show: false },
                      itemStyle: { borderColor: '#ffffff', borderWidth: 2.5, borderRadius: 3 },
                      data: chartData,
                    },
                  ],
                  graphic: [
                    {
                      type: 'text',
                      left: 'center',
                      top: '39%',
                      style: { text: `${positionCount}`, font: '700 28px Consolas, "Segoe UI", monospace', fill: '#0f172a' },
                    },
                    {
                      type: 'text',
                      left: 'center',
                      top: '58%',
                      style: { text: `${active.currency} 仓位`, fill: '#64748b', font: '600 11px "Segoe UI", sans-serif' },
                    },
                  ],
                }}
              />
              <div className="allocation-legend allocation-legend-scroll">
                {active.assets.map(a => {
                  const disp = resolveAssetDisplay(a.symbol, a.key, profilesByKey)
                  return (
                  <div key={a.key}>
                    <span>
                      <i
                        className="dot"
                        style={{
                          background:
                            a.known_value != null && Number(a.known_value) > 0
                              ? palette[valuedAssets.findIndex(v => v.key === a.key) % palette.length]
                              : '#cbd5e1',
                        }}
                      />
                      <span>
                        {disp.inlineText}
                        {a.weight != null && <small className="alloc-pct"> {formatPct(a.weight)}</small>}
                      </span>
                    </span>
                    <b>{a.known_value != null ? formatFlexibleNumber(a.known_value, 4) : '缺价'}</b>
                  </div>
                  )
                })}
                {cashNum > 0 && (
                  <div>
                    <span>
                      <i className="dot pale" />
                      <span>
                        现金
                        {active.cash_weight != null && <small className="alloc-pct"> {formatPct(active.cash_weight)}</small>}
                      </span>
                    </span>
                    <b>{formatFlexibleNumber(active.cash, 4)}</b>
                  </div>
                )}
              </div>
            </div>
          ) : (
            <Empty title={`${active.currency} 暂无已估值持仓`}>可前往「我的组合」补充市值或估值行情。</Empty>
          )}
          <div className="card-foot">
            按「我的组合」生效持仓与现金合并计算仓位占比（现金计入总仓位）。
            {active.unvalued_asset_count > 0 ? ` 当前有 ${active.unvalued_asset_count} 项缺价资产未计入占比。` : ''}
          </div>
        </Card>
      )
    }
    return (
      <Card>
        <div className="section-heading">
          <div><span className="eyebrow">ALLOCATION</span><h2>资产分布</h2></div>
          <span className="pill">账本口径 · {unit}</span>
        </div>
        {d.positions.length ? (
          <div className="allocation">
            <ReactECharts style={{ height: 220, width: '56%' }} option={{ animation: false, tooltip: { trigger: 'item', backgroundColor: '#0b1628', borderColor: '#1e3a5f', borderWidth: 1, textStyle: { color: '#f8fafc', fontSize: 12 }, valueFormatter: (v: number) => fmt(v, 4) }, series: [{ type: 'pie', radius: ['64%', '84%'], label: { show: false }, itemStyle: { borderColor: '#ffffff', borderWidth: 2.5, borderRadius: 3 }, data: [...d.positions.filter(p => p.value).map((p, i) => ({ name: `${p.symbol} · ${platformName(p.platform)}`, value: Number(p.value), itemStyle: { color: palette[i % palette.length] } })), { name: '现金', value: Number(d.cash), itemStyle: { color: '#cbd5e1' } }] }], graphic: [{ type: 'text', left: 'center', top: '40%', style: { text: `${d.positions.length}`, font: '700 28px Consolas, "Segoe UI", monospace', fill: '#0f172a' } }, { type: 'text', left: 'center', top: '59%', style: { text: '账本持仓', fill: '#64748b', font: '600 11px "Segoe UI", sans-serif' } }] }} />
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
            <>{d.groups?.map(g => <p key={g.currency}>{g.currency}：现金 {fmt(g.cash, 8)} · 持仓成本 {fmt(g.cost, 8)}</p>)}</>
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
    for (const lg of d.groups ?? []) {
      ledgerByCur.set(lg.currency, lg)
    }
    if (!d.multi_currency && d.currency && d.currency !== '多币种' && !ledgerByCur.has(d.currency)) {
      ledgerByCur.set(d.currency, d)
    }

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

      return {
        currency: g.currency,
        cash: g.cash,
        manualCash: g.manual_cash,
        ledgerCash: g.ledger_cash ?? '0',
        knownCost,
        costCount: costValues.length,
        assetCount: curAssets.length,
        missingCostCount,
        ledgerNetInvested,
      }
    })

    const totalCashConv = fxComplete ? sumExactDecimalStrings(convertedCashList) : null
    const totalCostConv = fxComplete && convertedCostList.length > 0 ? sumExactDecimalStrings(convertedCostList) : null

    return (
      <Card>
        <div className="section-heading">
          <h2>现金与投入边界</h2>
          <span className="pill green">组合口径 · 含手填与账本</span>
        </div>

        <dl>
          {totalCashConv != null && (
            <div>
              <dt>现金余额合计（折算）</dt>
              <dd>{fmt(totalCashConv, 2)} {displayCurrency}</dd>
            </div>
          )}
          {totalCostConv != null && (
            <div>
              <dt>
                已知持仓成本（折算）
                {totalMissingCostCount > 0 && <small className="boundary-subnote"> · 缺 {totalMissingCostCount} 项成本</small>}
              </dt>
              <dd>{fmt(totalCostConv, 2)} {displayCurrency}</dd>
            </div>
          )}
          {currencyRows.map((row) => (
            <div key={row.currency} className="boundary-currency-row">
              <dt>
                <b>{row.currency}</b> 现金 / 已知成本
                {row.ledgerNetInvested != null && (
                  <small className="boundary-subnote">
                    账本净流入 {formatFlexibleNumber(row.ledgerNetInvested, 4)} {row.currency}
                  </small>
                )}
              </dt>
              <dd className="boundary-currency-values">
                <span>
                  现金 {formatFlexibleNumber(row.cash, 4)} {row.currency}
                  {row.manualCash != null ? '（手填）' : ''}
                </span>
                <small>
                  {row.knownCost != null
                    ? `成本 ${formatFlexibleNumber(row.knownCost, 4)} ${row.currency}（${row.costCount}/${row.assetCount} 项）`
                    : row.assetCount > 0
                      ? `成本未填（${row.assetCount} 项缺成本）`
                      : '暂无持仓成本'}
                </small>
                {row.manualCash != null && Number(row.ledgerCash) > 0 && (
                  <small>账本原现金 {formatFlexibleNumber(row.ledgerCash, 8)} {row.currency}</small>
                )}
              </dd>
            </div>
          ))}
        </dl>

        <p className="muted">
          平台之间的内部转账不能作为新增投入；各币种现金优先采用手填余额并计入仓位，缺失成本的手填持仓不以 0 计入总成本。
        </p>
      </Card>
    )
  }

  return <div className="shell"><aside className="sidebar"><div className="brand"><span className="logo-mark">P<span>.</span></span><div>持仓观测站<small>PORTFOLIO OBSERVATORY</small></div></div><div className="workspace-label">个人工作空间 <span>本地版</span></div><nav>{nav.map(n => <button key={n.id} aria-label={n.title} title={n.title} className={page === n.id ? 'nav-active' : ''} onClick={() => { setPage(n.id); if (window.location.hash !== `#${n.id}`) window.history.replaceState(null, '', `#${n.id}`); setFocusAssetKey(null); setError(''); if (n.id === 'settings') void api<typeof audit>('/audit').then(setAudit).catch(e => setError(e.message)) }}><Icon name={n.id} /><span>{n.title}</span>{n.id === 'upload' && pending > 0 && <em>{pending}</em>}</button>)}</nav><div className="sidebar-note"><span className="dot" />本地数据空间<p>原始账单、账本与报告<br />都保存在这台电脑上。</p></div></aside>
    <main><header className="topbar"><span>工作空间 <b>/</b> {nav.find(n => n.id === page)?.title}</span><div><span className="local-badge"><i />LOCAL MODE</span><span>{today}</span></div></header><div className="content"><div className="page-title"><div><span className="eyebrow">YOUR MONEY, IN PERSPECTIVE</span><h1>{nav.find(n => n.id === page)?.title}<span className="title-dot">.</span></h1><p>从账单到持仓，从收益到原因。</p></div><div className="page-actions"><span className="portfolio-badge">我的投资账户 · 全部平台</span><button className="secondary" title="导出已入账交易账本冻结报告（不含未入账手填快照）" onClick={exportReport} disabled={busy || !d?.event_count}><Icon name="download" />导出账本报告</button></div></div>
      {error && <div className="toast error" role="alert">{error}<button aria-label="关闭错误" onClick={() => setError('')}>×</button></div>}{notice && <div className="toast success" role="status">{notice}<button aria-label="关闭提示" onClick={() => setNotice('')}>×</button></div>}
      {!d ? <div className="loading">{error ? <><div>本地账本暂未加载，请根据上方错误信息检查后刷新。</div><div style={{ marginTop: 14 }}><button className="secondary" disabled={busy} onClick={() => act(load)}>重新加载</button></div></> : '正在读取本地账本…'}</div> : <>
        {page !== 'upload' && page !== 'news' && page !== 'calendar' && <div className="data-strip"><span><i className="dot" />{useHoldingStrip ? <>{positionsStatusText}<b> {hvUnit}</b></> : <>{quoteTimes.length ? `价格时间 ${quoteTimes.join(' / ')} · 已存估值` : '尚未形成完整估值'}<b> {unit}</b></>}</span>{page === 'analytics' && analyticsTab === 'insights' && !d.positions.length ? <button disabled={busy} onClick={() => act(async () => { await load(); setNotice('已刷新组合透视数据。') })}><Icon name="refresh" size={15} />刷新组合数据</button> : <button disabled={busy || !d.positions.length} onClick={() => act(async () => { await api('/quotes/refresh', {}); await load(); setNotice('已请求后台更新，请保持 Worker 运行并留意行情时间。') })}><Icon name="refresh" size={15} />更新持仓行情</button>}</div>}
        {page === 'overview' && d.multi_currency && <CurrencyPanels data={d} profilesByKey={profilesByKey} displayCurrency={displayCurrency} onChangeDisplayCurrency={handleChangeDisplayCurrency} onRefreshFx={handleRefreshFx} refreshingFx={refreshingFx} onReload={load} onOpenPositions={() => setPage('positions')} />}
        {page === 'overview' && !d.multi_currency && <>
          {!d.event_count && !d.holding_view?.groups.some(g => Number(g.cash)>0) && !(d.holding_view?.positions.length) && <div className="onboarding"><div><span className="eyebrow">START WITH YOUR HOLDINGS</span><h2>{pending ? '你的账单已就绪，核对后即可查看持仓。' : '导入账单或手动录入，建立你的当前持仓视图。'}</h2><p>支持直接录入/粘贴当前市值，也可导入历史账单核对入账。</p></div><div className="action-group"><button className="secondary" onClick={() => setPage('positions')}>手动录入持仓</button><button className="primary" onClick={() => setPage('upload')}>前往导入中心<Icon name="arrow" /></button></div></div>}
          {d.holding_view ? <>
            {d.holding_view.positions.some(p => p.needs_choice) && (
              <div className="conflict-banner" role="alert">
                <div>
                  <strong>有 {d.holding_view.positions.filter(p => p.needs_choice).length} 项持仓同时存在账单与手填记录，待确认来源</strong>
                  <p>请前往「我的组合」显式选择采用手填或账单口径。</p>
                </div>
                <button className="secondary" onClick={() => setPage('positions')}>去确认来源 →</button>
              </div>
            )}
            {d.holding_view.groups.length > 0 && (
              <TotalAssetsCard
                groups={d.holding_view.groups}
                fxRates={d.fx_rates}
                displayCurrency={displayCurrency}
                onChangeCurrency={handleChangeDisplayCurrency}
                onRefreshFx={handleRefreshFx}
                refreshingFx={refreshingFx}
              />
            )}
            {d.holding_view.groups.length > 1 ? <>
              <div className="info-note">上方总资产已按参考汇率折算汇总（含现金）；下方保留各原币种「已选来源持仓市值 + 现金」独立账面总值。以下账本盈亏与图表均按已入账账本口径展示。</div>
              <div className="currency-grid">
                {d.holding_view.groups.map(g => (
                  <Card className="currency-card" key={g.currency}>
                    <div className="section-heading"><div><span className="eyebrow">MERGED CURRENT TOTAL</span><h2>{g.currency} 合并总值</h2></div><span className="pill green">{g.count} 项持仓</span></div>
                    <strong className="currency-value">{formatFlexibleNumber(g.total_value, 4)} <small>{g.currency}</small></strong>
                    <p className="muted">{g.complete ? '已选持仓估值完整' : '含缺价或待确认冲突项'}</p>
                    <dl><div><dt>已选持仓市值</dt><dd>{formatFlexibleNumber(g.market_value, 4)}</dd></div><div><dt>现金</dt><dd>{formatFlexibleNumber(g.cash, 4)}</dd></div></dl>
                  </Card>
                ))}
              </div>
              <div className="kpi-grid kpi-grid-3">
                <Card className="kpi"><span>账本浮动盈亏 · 账本口径</span><strong className={pnlClass(d.unrealized)}>{signed(d.unrealized)}</strong><small>相对账本持仓成本 <b className={pnlClass(d.cost_return)}>{pct(d.cost_return)}</b></small></Card>
                <Card className="kpi"><span>已实现盈亏 · 账本口径</span><strong className={pnlClass(d.realized)}>{signed(d.realized)}</strong><small>{d.sell_count ? `卖出记录 ${d.sell_count} 笔 · 移动加权成本` : '尚无卖出 · 不计算交易胜率'}</small></Card>
                <Card className="kpi"><span>账户范围</span><strong>{d.holding_view.groups.length} 种计价币</strong><small>已支持汇率折算汇总 · 账本归因独立展示</small></Card>
              </div>
            </> : (() => {
              const g = d.holding_view.groups[0]
              const cur = g?.currency ?? unit
              return (
                <div className="kpi-grid kpi-grid-3">
                  <Card className="kpi"><span>账本浮动盈亏 · 账本口径</span><strong className={pnlClass(d.unrealized)}>{signed(d.unrealized)}</strong><small>相对当前账本成本 <b className={pnlClass(d.cost_return)}>{pct(d.cost_return)}</b></small></Card>
                  <Card className="kpi"><span>已实现盈亏 · 账本口径</span><strong className={pnlClass(d.realized)}>{signed(d.realized)}</strong><small>{d.sell_count ? `卖出记录 ${d.sell_count} 笔 · 移动加权成本` : '尚无卖出 · 不计算交易胜率'}</small></Card>
                  <Card className="kpi"><span>账户范围</span><strong>{accounts.length || (d.sources?.filter(s => s.event_count > 0).length ?? 0)} 个账户 · {cur}</strong><small>已选来源合并展示 · 旧分析标明账本口径</small></Card>
                </div>
              )
            })()}
            <Card>
              <div className="section-heading">
                <div><span className="eyebrow">SELECTED CURRENT HOLDINGS</span><h2>已选当前持仓</h2></div>
                <button className="text-button" onClick={() => setPage('positions')}>管理 / 手填录入<Icon name="arrow" size={16} /></button>
              </div>
              {d.holding_view.positions.length ? holdingOverviewTable(d.holding_view) : <Empty title="还没有已选持仓">可在「我的组合」手动新增或粘贴持仓，或在导入中心上传账单。</Empty>}
            </Card>
          </> : (
            <div className="kpi-grid"><Card className="hero-kpi"><span>账户资产 {d.complete_valuation ? '' : '· 已定价部分'}</span><strong>{fmt(d.known_value)}<small>{unit}</small></strong><div><span>持仓 {d.positions.length} 项</span><span>现金 {fmt(d.cash, 4)}</span></div><div className="decorative-rings" aria-hidden="true" /></Card><Card className="kpi"><span>持仓浮动盈亏</span><strong className={pnlClass(d.unrealized)}>{signed(d.unrealized)}</strong><small>相对当前持仓成本 <b className={pnlClass(d.cost_return)}>{pct(d.cost_return)}</b></small></Card><Card className="kpi"><span>已实现盈亏</span><strong className={pnlClass(d.realized)}>{signed(d.realized)}</strong><small>{d.sell_count ? `卖出记录 ${d.sell_count} 笔 · 移动加权成本` : '尚无卖出 · 不计算交易胜率'}</small></Card><Card className="kpi"><span>账户范围</span><strong>{d.sources?.filter(s => s.event_count > 0).length ?? 0} 个平台来源</strong><small>统一管理 · 按原始计价币展示</small></Card></div>
          )}
          <div className="dashboard-grid">{renderAllocationCard()}
          <Card><div className="section-heading"><div><span className="eyebrow">PURCHASE CONTRIBUTION</span><h2>哪一笔买入贡献了收益？</h2></div><div className="action-group"><span className="pill">账本口径</span><button className="text-button" onClick={() => setPage('analytics')}>查看分析<Icon name="arrow" size={16} /></button></div></div>{d.contributions.length ? <ReactECharts style={{ height: 230 }} option={{ animation: false, grid: { left: 74, right: 62, top: 14, bottom: 26 }, tooltip: { trigger: 'axis', backgroundColor: '#0b1628', borderColor: '#1e3a5f', borderWidth: 1, textStyle: { color: '#f8fafc', fontSize: 12 } }, xAxis: { type: 'value', axisLabel: { color: '#64748b', fontFamily: 'Consolas, monospace', fontSize: 11 }, splitLine: { lineStyle: { color: '#e2e8f0', type: 'dashed' } } }, yAxis: { type: 'category', data: d.contributions.map(r => new Date(r.occurred_at).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })), axisTick: { show: false }, axisLine: { lineStyle: { color: '#cbd5e1' } }, axisLabel: { color: '#475569', fontFamily: 'Consolas, monospace', fontSize: 10.5 } }, series: [{ type: 'bar', data: d.contributions.map(r => ({ value: Number(r.pnl), itemStyle: { color: Number(r.pnl) >= 0 ? '#059669' : '#e11d48', borderRadius: Number(r.pnl) >= 0 ? [0, 4, 4, 0] : [4, 0, 0, 4] } })), barMaxWidth: 18, label: { show: true, position: 'right', formatter: (p: { value: number }) => signed(p.value, 3), color: '#0f172a', fontFamily: 'Consolas, monospace', fontWeight: 600, fontSize: 11 } }] }} /> : <Empty title="等待可归因的买入记录">卖出发生后，批次归因暂不展示。</Empty>}<div className="card-foot">账本口径：按净取得数量与估值价格逐笔计算，已扣买入费用。</div></Card></div>{attribution()}{!d.holding_view && <Card><div className="section-heading"><h2>我的持仓</h2><button className="text-button" onClick={() => setPage('positions')}>全部持仓<Icon name="arrow" size={16} /></button></div>{d.positions.length ? positionsTable() : <Empty title="还没有已入账持仓" />}</Card>}
        </>}
        {page === 'upload' && <><div className="import-source-bar"><div><b>导入到：我的投资账户</b><small>只需标记账单来自哪里，无需创建子账户。</small></div><label>平台来源<select aria-label="账单平台来源" value={importPlatform} onChange={e => { setImportPlatform(e.target.value); setImportCurrency(({OKX:'USDT',moomoo:'USD',Alipay:'CNY'} as Record<string,string>)[e.target.value] ?? 'USD') }}><option value="OKX">OKX</option><option value="moomoo">moomoo</option><option value="Alipay">支付宝</option><option value="Other">其他</option></select></label><label>账单计价币<select aria-label="账单计价币" value={importCurrency} onChange={e => setImportCurrency(e.target.value)}>{['USDT','USD','CNY','MYR','HKD','EUR','JPY','GBP'].map(c => <option key={c}>{c}</option>)}</select></label></div><div className="upload-layout"><Card className="dropzone"><div onDragOver={e => e.preventDefault()} onDrop={e => { e.preventDefault(); upload(e.dataTransfer.files[0]) }}><div className="upload-icon"><Icon name="upload" size={30} /></div><h2>把账单放在这里</h2><p>拖入文件，或选择本机文件</p><label className={`primary file-button ${busy ? 'disabled' : ''}`}>选择账单<input type="file" aria-label="选择账单文件" disabled={busy} accept=".csv,.xlsx,.pdf,.png,.jpg,.jpeg,.webp" onChange={e => { upload(e.target.files?.[0]); e.target.value = '' }} /></label><small>CSV / XLSX / PDF / PNG / JPG / WebP · 最大 20 MB</small></div></Card><Card className="import-guide"><span className="eyebrow">A REVIEWABLE LEDGER</span><h2>每一步，都可核对</h2>{[['01', '保存原始凭证', '本地保存原文件，文件哈希用于识别重复上传。'], ['02', '校验候选记录', 'OKX 已验证 PDF 自动合并币种腿；表格使用统一模板。'], ['03', '确认后才入账', '检查费用、时区与资金余额，原记录和修改留痕。']].map(([n, title, text]) => <div key={n}><b>{n}</b><p><strong>{title}</strong><span>{text}</span></p></div>)}<a className="text-button" href={`/api/template?currency=${importCurrency}`}><Icon name="download" size={16} />下载 CSV 模板（内含示例，请替换）</a></Card></div><div className="info-note">图片与未匹配版式的 PDF 可保存并对照补录。支付宝、moomoo 目前使用标准模板；尚未自动适配其原生账单，也未启用 OCR 模型。</div><Card><div className="section-heading"><h2>导入批次 <span className="count">{batches.length}</span></h2><button className="text-button" onClick={() => act(load)}><Icon name="refresh" size={16} />刷新</button></div>{batches.length ? <div className="batch-list">{batches.map(b => <div key={b.id}><span className="document-icon">{b.filename.split('.').pop()?.toUpperCase()}</span><div className="batch-name"><b>{b.filename}</b><small>{platformName(b.platform)} · {b.currency} · {date(b.created_at)} · {b.payload.rows?.length ?? 0} 条候选记录 · v{b.version}</small></div><span className={`pill ${b.status === 'committed' ? 'green' : ''}`}>{statusNames[b.status]}</span><button className="secondary" disabled={['queued', 'parsing'].includes(b.status)} onClick={() => openBatch(b)}>{b.status === 'committed' ? '查看凭证' : '核对记录'}<Icon name="arrow" size={16} /></button></div>)}</div> : <Empty title="尚未上传账单" />}</Card></>}
        {page === 'positions' && <>{d.holding_view ? <ManualHoldingsManager accounts={accounts} holdingView={d.holding_view} ledgerPositions={d.positions} profilesByKey={profilesByKey} portfolioInsights={d.portfolio_insights} fxRates={d.fx_rates} displayCurrency={displayCurrency} onChangeDisplayCurrency={handleChangeDisplayCurrency} onRefreshFx={handleRefreshFx} refreshingFx={refreshingFx} focusAssetKey={focusAssetKey} onClearFocus={() => setFocusAssetKey(null)} onReload={load} onNotice={setNotice} onError={setError} onOpenInsights={openInsights} /> : <Card><div className="section-heading"><div><span className="eyebrow">HOLDINGS</span><h2>持仓与成本</h2></div><span className="pill">移动加权成本</span></div>{d.positions.length ? positionsTable() : <Empty title="等待持仓数据">上传完整历史，或提供已知成本的期初余额。</Empty>}</Card>}<div className="two-columns">{renderCashAndCostBoundaryCard()}<Card><div className="section-heading"><h2>持仓完整性确认</h2><span className="pill">账本口径</span></div><p className="muted">只有你的交易、转入与转出都已入账，价格变化才能准确解释持仓变化。</p><p>持仓确认将覆盖账户内所有平台来源。</p><button className="secondary" disabled={busy || !d.event_count} onClick={() => act(async () => { await api(`/accounts/${aid}/confirm`, {}); await load(); setNotice('已记录：你确认当前持仓与账本一致。') })}>我确认当前持仓与账本一致</button></Card></div></>}
        {page === 'analytics' && <>
          <div className="analytics-subtabs" role="tablist" aria-label="收益与风险分析模式">
            <button type="button" role="tab" aria-selected={analyticsTab === 'insights'} className={analyticsTab === 'insights' ? 'active' : ''} onClick={() => setAnalyticsTab('insights')}>
              <b>组合透视</b>
              <small>手填与账本统一 · 持仓结构、集中度、盈亏与情景</small>
            </button>
            <button type="button" role="tab" aria-selected={analyticsTab === 'ledger'} className={analyticsTab === 'ledger' ? 'active' : ''} onClick={() => setAnalyticsTab('ledger')}>
              <b>账本复盘</b>
              <small>原已入账交易账本口径 · 买入归因与交易复盘</small>
            </button>
          </div>
          {analyticsTab === 'insights' && (
            <PortfolioInsights
              insights={d.portfolio_insights}
              profilesByKey={profilesByKey}
              preferredCurrency={insightsCurrency || undefined}
              onSelectCurrency={setInsightsCurrency}
              onOpenPositions={() => openPositions()}
              onOpenUpload={() => setPage('upload')}
            />
          )}
          {analyticsTab === 'ledger' && d.multi_currency && <CurrencyPanels data={d} analytics />}
          {analyticsTab === 'ledger' && !d.multi_currency && <><div className="info-note">以下收益拆解、情景压力测试与交易复盘均按「账本口径」计算，不含仅手动填写的当前市值快照。</div>{attribution()}<div className="two-columns"><Card><div className="section-heading"><div><span className="eyebrow">STRESS TEST</span><h2>如果价格发生变化</h2></div><span className="pill">账本口径 · 情景，不是预测</span></div><p className="muted">所有持仓同步涨跌，现金不变；不包含交易与汇率变化。</p><div className="scenario-grid">{d.scenarios.map(s => <div key={s.shock}><span>资产价格 {signed(s.shock, 0)}%</span><strong className={pnlClass(s.change)}>{signed(s.change)}</strong><small>账本资产 {fmt(s.nav)} {unit}</small></div>)}</div></Card><Card><div className="section-heading"><div><span className="eyebrow">MEASUREMENT QUALITY</span><h2>指标可用性</h2></div><span className="pill">账本口径</span></div><dl><div><dt>持仓收益率</dt><dd>{pct(d.cost_return)}</dd></div><div><dt>已实现收益</dt><dd>{signed(d.realized, 4)} {unit}</dd></div><div><dt>全账户集中度</dt><dd className="muted">待统一资产标识及汇率后计算</dd></div><div><dt>TWR / 年化收益</dt><dd className="muted">缺少估值与现金流时间序列</dd></div><div><dt>夏普 / 波动率 / 最大回撤</dt><dd className="muted">缺少足够日度净值</dd></div><div><dt>交易胜率</dt><dd className="muted">尚未实现闭合交易配对</dd></div></dl></Card></div><Card><div className="section-heading"><h2>交易复盘</h2><span className="pill">账本口径</span></div><p>已入账买入 <b>{d.buy_count}</b> 笔，卖出 <b>{d.sell_count}</b> 笔。交易与独立费用合计折算为 <b>{fmt(d.fees, 8)} {unit}</b>（交易费用已包含在盈亏中，不重复扣减）。</p><p className="muted">买得更低带来更多浮盈，是事后描述。缺少下单时的目标、策略与基准，不能据此评价择时能力或策略胜率。</p></Card><Card><div className="section-heading"><h2>数据质量与风险提示</h2><span className="pill">账本口径</span></div><ul className="quality-list">{d.warnings.map(n => <li key={n}>{n}</li>)}</ul></Card></>}
        </>}
        {page === 'calendar' && (
          <PnlCalendar
            profilesByKey={profilesByKey}
            displayCurrency={displayCurrency}
            onChangeDisplayCurrency={handleChangeDisplayCurrency}
            onNotice={setNotice}
            onError={setError}
          />
        )}
        {page === 'trades' && <Card><div className="section-heading"><h2>统一交易流水 <span className="count">{d.event_count}</span></h2><select aria-label="交易类型筛选" value={filter} onChange={e => setFilter(e.target.value)}><option value="ALL">全部类型</option>{Object.entries(kindNames).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select></div>{movements.length ? <div className="table-scroll"><table><thead><tr><th>时间 / ID</th><th>类型</th><th>资产</th><th>数量</th><th>单价</th><th>手续费</th><th>来源</th></tr></thead><tbody>{movements.map(r => <tr key={`${r.source_account_id}:${r.source_id}`}><td>{date(r.occurred_at)}<small className="mono">{r.source_id}</small></td><td><span className="pill">{kindNames[r.kind]}</span></td><td>{r.symbol}<small>{platformName(r.platform)} · {r.currency}</small></td><td>{fmt(r.quantity, 8)}</td><td>{fmt(r.price, 4)}</td><td>{fmt(r.fee, 8)} {r.fee_currency}</td><td><button className="text-button" onClick={() => { const b = batches.find(b => b.id === r.batch_id); if (b) openBatch(b) }}>凭证 ↗</button></td></tr>)}</tbody></table></div> : <Empty title="没有符合条件的记录" />}</Card>}
        {page === 'news' && (
          <NewsDesk
            holdingView={d.holding_view}
            insights={d.portfolio_insights}
            profilesByKey={profilesByKey}
            ledgerVersion={d.ledger_version}
            preferredCurrency={insightsCurrency || undefined}
            onSelectCurrency={setInsightsCurrency}
            onReloadDashboard={load}
            onOpenPositions={openPositions}
            onOpenInsights={openInsights}
            onOpenUpload={() => setPage('upload')}
          />
        )}
        {page === 'settings' && <><MarketSettings /><div className="two-columns"><Card><h2>补充估值价格</h2><p className="muted">适用于基金净值、美股收盘价或无法获取行情的资产。带时间保存，报告可追溯。</p><form className="settings-form" onSubmit={e => { e.preventDefault(); act(async () => { await api('/quotes', { account_id: priceAccount || null, symbol: priceSymbol.toUpperCase(), currency: priceCurrency, price: priceValue, as_of: new Date(priceTime).toISOString(), source: priceSource }); await load(); setNotice('估值价格已保存。') }) }}><label>资产代码<input value={priceSymbol} onChange={e => setPriceSymbol(e.target.value)} required /></label><label>计价币<select aria-label="估值计价币" value={priceCurrency} onChange={e => { setPriceCurrency(e.target.value); setPriceAccount('') }}>{[...new Set(['USDT','USD','CNY','MYR',...COMMON_CURRENCIES,...accounts.map(a => a.currency)])].map(c => <option key={c}>{c}</option>)}</select></label><label>价格所属来源<select value={priceAccount} onChange={e => setPriceAccount(e.target.value)}><option value="">自动匹配唯一资产</option>{accounts.filter(a => a.currency === priceCurrency).map(a => <option key={a.id} value={a.id}>{platformName(a.platform)} · {a.currency}</option>)}</select></label><label>价格 / {priceCurrency}<input type="number" min="0.000000000001" step="any" value={priceValue} onChange={e => setPriceValue(e.target.value)} required /></label><label>价格时间（本机时区）<input type="datetime-local" value={priceTime} onChange={e => setPriceTime(e.target.value)} required /></label><label>来源说明<input value={priceSource} onChange={e => setPriceSource(e.target.value)} placeholder="例如：moomoo 收盘价截图" required /></label><button className="primary" disabled={busy}>保存价格</button></form></Card><Card><h2>一个账户，管理所有平台</h2><p className="muted">支付宝、moomoo、OKX 的持仓、流水与导入批次都在同一工作空间。上传时选择平台来源即可。</p><div className="source-tags">{['Alipay','moomoo','OKX'].map(p => <span className="pill" key={p}>{platformName(p)}</span>)}</div><p className="muted">现有记录已自动纳入统一视图，无需迁移或重新导入。USD、USDT、CNY 仍按原币种分栏，保留价格时间与凭证。</p><button className="secondary" onClick={() => setPage('upload')}>导入平台账单<Icon name="arrow" size={16}/></button></Card></div><Card><h2>本地操作记录</h2><p className="muted">保留核对、入账、撤销、手工价格和持仓确认的痕迹。</p><div className="audit-list">{audit.map((a, i) => <div key={i}><time>{date(a.created_at)}</time><b>{({ review: '核对修改', commit: '确认入账', retract: '撤销批次', quote: '手工价格', confirm_holdings: '持仓确认' } as Record<string, string>)[a.action] ?? a.action}</b><code>{a.target}</code></div>)}</div></Card></>}
      </>}<footer><span>持仓观测站 · 个人本地版</span><span>金额使用十进制账本计算 · 账本版本 {d?.ledger_version ?? '—'}</span></footer></div></main>
    {selected && <div className="modal-backdrop"><section className="modal" role="dialog" aria-modal="true" aria-label="核对账单"><div className="modal-header"><div><span className="eyebrow">REVIEW BEFORE POSTING</span><h2>{selected.filename}</h2></div><button className="close" onClick={() => setSelected(null)} aria-label="关闭核对">×</button></div><div className="modal-body">{error && <div className="error modal-error" role="alert">{error}</div>}<div className="review-summary"><span className="pill">{statusNames[selected.status]}</span><span>{platformName(selected.platform)} · {reviewUnit} · {rows.length} 条记录 · 版本 {selected.version}</span><a className="text-button" href={`/api/batches/${selected.id}/source`} target="_blank" rel="noreferrer">打开原始凭证 ↗</a></div>{selected.payload.notes?.map(n => <p className="info-note" key={n}>{n}</p>)}{selected.payload.issues?.map(i => <p className="error" key={i.row}>第 {i.row} 行：{i.error}</p>)}{selected.payload.raw_text && <details><summary>查看原文</summary><pre className="raw-text">{selected.payload.raw_text}</pre></details>}
      {['png', 'jpg', 'jpeg', 'webp'].includes(selected.filename.split('.').pop()?.toLowerCase() ?? '') && <img className="source-image" src={`/api/batches/${selected.id}/source`} alt="上传账单原图" />}
      <div className="table-scroll review-table"><table><thead><tr>{labels.map(l => <th key={l}>{l}</th>)}<th /></tr></thead><tbody>{rows.map((row, idx) => <tr key={idx}>{fields.map(key => <td key={key}>{selected.status === 'committed' || selected.status === 'retracted' ? <span>{row[key]}</span> : key === 'kind' ? <select aria-label={`${idx + 1}行类型`} value={row[key]} onChange={e => { setRows(rows.map((r, i) => i === idx ? { ...r, [key]: e.target.value } : r)); setPreview(null) }}>{Object.entries(kindNames).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select> : <input aria-label={`${idx + 1}行${labels[fields.indexOf(key)]}`} value={row[key] ?? ''} onChange={e => { setRows(rows.map((r, i) => i === idx ? { ...r, [key]: e.target.value } : r)); setPreview(null) }} />}</td>)}<td>{['review', 'failed'].includes(selected.status) && <button className="text-button" aria-label={`删除第${idx + 1}行候选`} onClick={() => { setRows(rows.filter((_, i) => i !== idx)); setPreview(null) }}>×</button>}</td></tr>)}</tbody></table></div>
      {['review', 'failed'].includes(selected.status) && <button className="secondary" onClick={() => { setRows([...rows, { source_id: `manual-${crypto.randomUUID()}`, occurred_at: new Date().toISOString(), kind: 'BUY', symbol: '', currency: reviewUnit, quantity: '', price: '', fee: '', fee_currency: reviewUnit }]); setPreview(null) }}>＋ 添加候选记录</button>}
      {preview && <div className="preview-result"><b>预入账校验通过</b><p>新增 {preview.new_count} 条，已存在且内容一致 {preview.duplicate_count} 条。入账后现金 {fmt(preview.cash, 8)} {reviewUnit}。</p>{preview.positions.map(p => <p key={p.symbol}>{p.symbol} 净持仓 {fmt(p.quantity, 8)} · 成本 {fmt(p.cost, 8)} {reviewUnit}</p>)}<small>请确认来源ID、时区、手续费和账户范围。重复记录依赖稳定来源ID；不要给同一笔交易改ID后再次导入。</small></div>}
      {confirmRetract && <div className="info-note error">撤销后，该批次不再参与计算；凭证与操作记录保留。有依赖的后续流水会阻止撤销。</div>}</div><div className="modal-footer">{selected.status === 'committed' ? <button className="danger-button" disabled={busy} onClick={() => confirmRetract ? act(async () => { await api(`/batches/${selected.id}/retract`, { version: selected.version }); setSelected(null); setRows([]); setPreview(null); setAudit([]); setNotice(''); await load(); setNotice('批次已撤销，凭证与审计记录已保留。') }) : setConfirmRetract(true)}>{confirmRetract ? '确认撤销该批次' : '撤销批次'}</button> : <span className="muted">核对 → 预览 → 入账</span>}<div><button className="secondary" onClick={() => setSelected(null)}>关闭</button>{['review', 'failed'].includes(selected.status) && <><button className="secondary" disabled={busy} onClick={() => act(saveReview)}>保存核对并预览</button><button className="primary" disabled={busy || !preview} onClick={() => act(async () => { await api(`/batches/${selected.id}/commit`, { version: selected.version }); setSelected(null); setRows([]); setPreview(null); setAudit([]); setNotice(''); await load(); setPage('overview'); setNotice('已入账。持仓、盈亏和风险分析已重新计算。') })}>确认入账</button></>}</div></div></section></div>}
  </div>
}
export default App
