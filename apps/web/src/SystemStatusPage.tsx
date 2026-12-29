import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from './api'
import { apiGet } from './api/typed'
import { AutoPrepPanel } from './features/system/AutoPrepPanel'
import { invalidatePortfolioQueries, qk } from './queries'

type SettingsTab = 'general' | 'audit' | 'diagnostics'

type V3ParityDomain = {
  status: 'pass' | 'diff' | 'unverified'
  checked: number
  diff_count: number
  unverified_reason?: string | null
  unsupported_fields?: string[]
}

type V3ParityMonitor = {
  last_full_status?: 'pass' | 'diff' | 'unverified'
  last_full_checked_at?: string | null
  last_full_success_at?: string | null
  last_full_diff_count?: number
  last_incremental_status?: 'pass' | 'diff' | 'unverified'
  last_incremental_checked_at?: string | null
  last_incremental_success_at?: string | null
  last_incremental_diff_count?: number
  last_incremental_date?: string | null
  last_close_status?: 'pass' | 'diff' | 'unverified'
  last_close_checked_at?: string | null
  last_close_success_at?: string | null
  last_close_diff_count?: number
  last_close_check_date?: string | null
  unverified_domains?: string[]
  pending_retries?: number
  last_error?: string | null
}

type V3ParityResp = {
  ok: boolean
  status?: 'pass' | 'diff' | 'unverified'
  scope?: string
  checked_at?: string
  read_only_verified?: boolean
  total_diff_count?: number
  truncated_diff_count?: number
  unverified_domains?: string[]
  unsupported_fields?: Record<string, string[]>
  domains?: Record<string, V3ParityDomain>
  monitor?: V3ParityMonitor
  diffs: Array<{
    check: string
    domain?: string
    kind?: string
    key?: unknown
    field?: string
    legacy?: unknown
    v3?: unknown
    delta?: unknown
    reason?: string
  }>
  counts: Record<string, number>
}

function parityStatusLabel(st?: string): string {
  if (st === 'pass') return '通过'
  if (st === 'diff') return '差异'
  if (st === 'unverified') return '未验证'
  return '加载中…'
}

function fmtKeyBrief(k: unknown): string {
  if (k == null) return '—'
  if (typeof k === 'string') return k
  if (typeof k === 'object') {
    return Object.entries(k as Record<string, unknown>)
      .map(([ek, ev]) => `${ek}=${String(ev ?? '')}`)
      .join(', ')
  }
  return String(k)
}

type V3SyncResp = {
  ok: boolean
  synced: Record<string, number>
  parity: V3ParityResp
}

export type SystemStatusResp = {
  version: string
  checked_at: string
  database: { status: string; alembic_revision: string | null; size_bytes: number }
  jobs: { counts: Record<string, number>; expired_leases: number; batches: Record<string, number> }
  engine: {
    quote_lease_holder: string
    quote_lease_kind: string
    quote_lease_until: string | null
    quote_worker_heartbeat: string | null
    live_engine_running: boolean
  }
  calendar: {
    coverage_end: Record<string, string>
    alerts: Array<{
      calendar?: string
      markets?: string[]
      market?: string
      tier: string
      severity: string
      title?: string
      message: string
    }>
    details?: Array<{
      market: string
      calendar: string
      label: string
      coverage_end: string | null
      xcals_coverage_end?: string | null
      days_remaining: number | null
      has_official_supplement: boolean
      supplement_source?: string | null
      official_url?: string | null
    }>
    upstream_conflicts?: Array<{
      calendar: string
      date: string
      xcals_is_session: boolean
      supplement_is_session: boolean
      supplement_source?: string | null
    }>
  }
  fx: { available: boolean; source?: string; as_of_date?: string; updated_at?: string; currency_count?: number }
  mappings: {
    quotes: Array<{ source: string; symbol: string; currency: string; market: string; provider_symbol: string; enabled: boolean; checked_at: string | null; error: string | null }>
    fund_proxies: Record<string, unknown>
  }
  backup: {
    available: boolean
    count: number
    latest: {
      id: string
      app_version?: string
      created_at_bj?: string
      alembic_revision?: string
      total_bytes?: number
      file_count?: number
      has_manifest_sha256?: boolean
    } | null
  }
  audit: Array<{ created_at: string; action: string; action_label: string; target: string; target_label?: string }>
  v3_parity_monitor?: V3ParityMonitor
}

function fmtBytes(n: number | undefined): string {
  if (!n || n <= 0) return '0 B'
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / (1024 * 1024)).toFixed(2)} MB`
}

function quoteSourceLabel(src: string): string {
  if (src === 'ledger' || src === 'instrument') return '账本标的'
  if (src === 'manual') return '手填持仓'
  return src || '持仓'
}

export function SystemStatusPage({
  ownerKey,
  initialTab,
  onChangeTab,
  onNotice,
  onError,
  onOpenManualQuote,
  onExportReport,
  canExportReport,
  onOpenImport,
  onOpenTrades,
  diagnosticsSlot,
}: {
  ownerKey: string
  initialTab?: SettingsTab
  onChangeTab?: (tab: SettingsTab) => void
  onNotice?: (msg: string) => void
  onError?: (msg: string) => void
  onOpenManualQuote?: () => void
  onExportReport?: () => void
  canExportReport?: boolean
  onOpenImport?: () => void
  onOpenTrades?: () => void
  diagnosticsSlot?: ReactNode
}) {
  const [localTab, setLocalTab] = useState<SettingsTab>(initialTab ?? 'general')
  const tab = initialTab ?? localTab
  const selectTab = (next: SettingsTab) => {
    setLocalTab(next)
    onChangeTab?.(next)
  }
  const [syncingV3, setSyncingV3] = useState(false)
  const [repairingCurve, setRepairingCurve] = useState(false)
  const [refreshingFx, setRefreshingFx] = useState(false)
  const [backingUp, setBackingUp] = useState(false)
  const [showProxyModal, setShowProxyModal] = useState(false)

  useEffect(() => {
    if (!showProxyModal) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setShowProxyModal(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [showProxyModal])
  const [proxyCode, setProxyCode] = useState('')
  const [proxySymbol, setProxySymbol] = useState('')
  const [proxyRatio, setProxyRatio] = useState('0.95')
  const [proxyLabel, setProxyLabel] = useState('')
  const [savingProxy, setSavingProxy] = useState(false)
  const [checkingCalendar, setCheckingCalendar] = useState(false)
  const [calendarEditorOpen, setCalendarEditorOpen] = useState(false)
  const [calendarDraft, setCalendarDraft] = useState<string | null>(null)
  const [savingCalendar, setSavingCalendar] = useState(false)

  const { data, isLoading, isFetching, error, refetch } = useQuery({
    queryKey: qk.systemStatus(ownerKey),
    queryFn: () => apiGet<'/api/system/status', SystemStatusResp>('/api/system/status'),
    staleTime: 60_000,
  })
  const parityQuery = useQuery({
    queryKey: ['v3Parity', ownerKey] as const,
    queryFn: () => apiGet<'/api/system/v3-parity', V3ParityResp>('/api/system/v3-parity'),
    enabled: tab === 'diagnostics' && Boolean(data),
    staleTime: 30_000,
  })
  const calendarStatusQuery = useQuery({
    queryKey: ['calendarStatus', ownerKey] as const,
    queryFn: () =>
      apiGet<
        '/api/portfolio/calendar-status',
        { supplements?: Record<string, unknown>; supplement_path?: string }
      >('/api/portfolio/calendar-status'),
    enabled: tab === 'diagnostics' && calendarEditorOpen,
    staleTime: 30_000,
  })

  async function handleCheckCalendar() {
    setCheckingCalendar(true)
    try {
      const res = await api<{ status: string; message: string }>('/portfolio/calendar-status/check', {})
      await Promise.all([refetch(), invalidatePortfolioQueries(ownerKey)])
      if (calendarEditorOpen) {
        await calendarStatusQuery.refetch()
      }
      onNotice?.(res.message || '已完成交易日历检查。')
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '检查交易日历失败')
    } finally {
      setCheckingCalendar(false)
    }
  }

  async function handleSaveCalendarSupplements() {
    const rawText = (calendarDraft ?? JSON.stringify(calendarStatusQuery.data?.supplements ?? {}, null, 2)).trim()
    let parsed: Record<string, unknown>
    try {
      const obj = JSON.parse(rawText)
      if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
        onError?.('补充日历 JSON 根节点必须是对象（如 {"XSHG": {...}}）。')
        return
      }
      parsed = obj as Record<string, unknown>
    } catch (err) {
      onError?.(`JSON 语法错误：${err instanceof Error ? err.message : '请检查括号与引号'}`)
      return
    }
    setSavingCalendar(true)
    try {
      await api('/portfolio/calendar-supplements', { supplements: parsed }, 'PUT')
      setCalendarDraft(null)
      await Promise.all([calendarStatusQuery.refetch(), refetch(), invalidatePortfolioQueries(ownerKey)])
      onNotice?.('官方补充日历已通过校验并热更新生效。')
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '保存补充日历失败')
    } finally {
      setSavingCalendar(false)
    }
  }

  async function handleSyncV3() {
    setSyncingV3(true)
    try {
      const res = await api<V3SyncResp>('/system/v3-sync', {})
      await Promise.all([parityQuery.refetch(), refetch()])
      const pStatus = res.parity.status ?? (res.ok ? 'pass' : 'diff')
      const totalDiff = res.parity.total_diff_count ?? res.parity.diffs.length
      const unvDomains = res.parity.unverified_domains ?? []
      if (res.ok && pStatus === 'pass') {
        onNotice?.('关系表同步完成，新旧数据一致。')
      } else if (pStatus === 'unverified') {
        onNotice?.(
          unvDomains.length > 0
            ? `同步完成，但有 ${unvDomains.length} 个域未验证（${unvDomains.join('、')}）${totalDiff > 0 ? `，另有 ${totalDiff} 项差异` : ''}。`
            : `同步完成，但校验结果为未验证${totalDiff > 0 ? `（${totalDiff} 项差异）` : ''}。`,
        )
      } else {
        onNotice?.(
          `同步完成，仍有 ${totalDiff} 项差异待核查${unvDomains.length > 0 ? `（未验证域：${unvDomains.join('、')}）` : ''}。`,
        )
      }
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '同步失败')
    } finally {
      setSyncingV3(false)
    }
  }

  async function handleRepairLiveCurve() {
    setRepairingCurve(true)
    try {
      await api('/portfolio/live-pnl/repair', {})
      await invalidatePortfolioQueries(ownerKey)
      await refetch()
      onNotice?.('已完成今日曲线断点检查与修补。')
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '修复失败')
    } finally {
      setRepairingCurve(false)
    }
  }

  async function handleRefreshFx() {
    setRefreshingFx(true)
    try {
      await api('/fx/refresh', {})
      await invalidatePortfolioQueries(ownerKey)
      await refetch()
      onNotice?.('参考汇率已更新。')
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '刷新汇率失败')
    } finally {
      setRefreshingFx(false)
    }
  }

  async function handleCreateBackup() {
    setBackingUp(true)
    try {
      const res = await api<{ ok: boolean; id: string; total_bytes?: number; file_count?: number }>('/system/backup', {})
      await refetch()
      onNotice?.(`备份已创建：${fmtBytes(res.total_bytes)}（${res.file_count ?? 0} 个文件）。`)
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '创建备份失败')
    } finally {
      setBackingUp(false)
    }
  }

  async function handleSaveProxy(e: React.FormEvent) {
    e.preventDefault()
    const code = proxyCode.trim()
    if (!/^\d{6}$/.test(code)) {
      onError?.('基金代码必须为 6 位数字。')
      return
    }
    setSavingProxy(true)
    try {
      await api(`/fund-proxies/${code}`, {
        proxy_symbol: proxySymbol.trim().toUpperCase(),
        ratio: Number(proxyRatio) || 0.95,
        label: proxyLabel.trim(),
        enabled: true,
      }, 'PUT')
      setProxyCode('')
      setProxySymbol('')
      setProxyLabel('')
      setShowProxyModal(false)
      await refetch()
      onNotice?.(`已保存基金 ${code} 估值代理。`)
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '保存代理失败')
    } finally {
      setSavingProxy(false)
    }
  }

  async function handleDeleteProxy(code: string) {
    try {
      await api(`/fund-proxies/${code}`, undefined, 'DELETE')
      await refetch()
      onNotice?.(`已移除基金 ${code} 估值代理。`)
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '移除代理失败')
    }
  }

  const proxyEntries = Object.entries(data?.mappings.fund_proxies ?? {})

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div className="analytics-subtabs" role="tablist" aria-label="设置与数据分页">
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'general'}
          className={tab === 'general' ? 'active' : ''}
          onClick={() => selectTab('general')}
        >
          <b>常规与数据</b>
          <small>备份、导出与常用配置</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'audit'}
          className={tab === 'audit' ? 'active' : ''}
          onClick={() => selectTab('audit')}
        >
          <b>操作记录</b>
          <small>近期改动追踪</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'diagnostics'}
          className={tab === 'diagnostics' ? 'active' : ''}
          onClick={() => selectTab('diagnostics')}
        >
          <b>系统诊断</b>
          <small>高级运维与核验</small>
        </button>
      </div>

      {error && <div className="error" role="alert">{error instanceof Error ? error.message : '加载设置失败'}</div>}

      {isLoading || !data ? (
        <div className="panel-card"><p className="muted">正在加载…</p></div>
      ) : tab === 'general' ? (
        <>
          <div className="panel-card">
            <div className="scenario-grid" style={{ marginBottom: 16 }}>
              <div>
                <span>行情更新</span>
                <strong>{data.engine.live_engine_running ? '运行中' : '空闲'}</strong>
                <small>{data.engine.quote_worker_heartbeat ? `更新于 ${new Date(data.engine.quote_worker_heartbeat).toLocaleTimeString('zh-CN', { hour12: false })}` : '等待首次更新'}</small>
              </div>
              <div>
                <span>参考汇率</span>
                <strong>{data.fx.available ? `${data.fx.currency_count ?? 0} 币种` : '未缓存'}</strong>
                <small>{data.fx.as_of_date ?? '—'}</small>
              </div>
              <div>
                <span>本地备份</span>
                <strong>{data.backup.available && data.backup.latest ? `${data.backup.count} 份` : '暂无备份'}</strong>
                <small>{data.backup.latest ? `最新 ${fmtBytes(data.backup.latest.total_bytes)}` : '建议定期备份'}</small>
              </div>
            </div>

            <div className="action-group" style={{ flexWrap: 'wrap' }}>
              <button type="button" className="primary" disabled={backingUp} onClick={() => void handleCreateBackup()}>
                {backingUp ? '备份中…' : '立即备份'}
              </button>
              <button type="button" className="secondary" disabled={refreshingFx} onClick={() => void handleRefreshFx()}>
                {refreshingFx ? '刷新中…' : '刷新汇率'}
              </button>
              {onOpenManualQuote && (
                <button type="button" className="secondary" onClick={onOpenManualQuote}>
                  手工补价
                </button>
              )}
              <a className="secondary" href="/api/holdings/export.csv">导出持仓 CSV</a>
              <a className="secondary" href="/api/trades/unified/export.csv">导出交易 CSV</a>
              {onExportReport && (
                <button type="button" className="secondary" disabled={!canExportReport} onClick={onExportReport}>
                  导出账本报告
                </button>
              )}
              {onOpenImport && (
                <button type="button" className="text-button" onClick={onOpenImport}>导入中心 →</button>
              )}
              {onOpenTrades && (
                <button type="button" className="text-button" onClick={onOpenTrades}>交易记录 →</button>
              )}
            </div>
          </div>

          <AutoPrepPanel ownerKey={ownerKey} onNotice={onNotice} onError={onError} />

          <div className="panel-card">
            <div className="section-heading">
              <h2>基金估值代理（{proxyEntries.length}）</h2>
              <button type="button" className="secondary" onClick={() => setShowProxyModal(true)}>
                ＋ 添加代理
              </button>
            </div>
            {proxyEntries.length === 0 ? (
              <p className="muted">暂未配置自定义联接基金估值代理。</p>
            ) : (
              <ul className="quality-list">
                {proxyEntries.map(([code, cfg]) => {
                  const obj = cfg && typeof cfg === 'object' ? (cfg as { proxy_symbol?: string; ratio?: string | number; label?: string }) : null
                  return (
                    <li key={code} style={{ display: 'flex', justifyContent: 'space-between', gap: 8, alignItems: 'center' }}>
                      <span>
                        <span className="mono">{code}</span> → {obj ? `${obj.proxy_symbol ?? ''}（系数 ${obj.ratio ?? '—'}${obj.label ? ` · ${obj.label}` : ''}）` : String(cfg)}
                      </span>
                      <button type="button" className="text-button" onClick={() => void handleDeleteProxy(code)}>移除</button>
                    </li>
                  )
                })}
              </ul>
            )}
          </div>
        </>
      ) : tab === 'audit' ? (
        <div className="panel-card">
          <div className="section-heading">
            <h2>操作记录</h2>
            <button type="button" className="text-button" disabled={isFetching} onClick={() => void refetch()}>
              {isFetching ? '刷新中…' : '刷新'}
            </button>
          </div>
          {data.audit.length === 0 ? (
            <p className="muted">暂无操作记录。</p>
          ) : (
            <div className="audit-list">
              {data.audit.map((a, i) => (
                <div key={`${a.created_at}-${i}`}>
                  <time>{a.created_at ? new Date(a.created_at).toLocaleString('zh-CN', { hour12: false }) : '—'}</time>
                  <b>{a.action_label}</b>
                  <code title={a.target}>{a.target_label || a.target}</code>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          <div className="panel-card">
            <div className="section-heading">
              <h2>系统诊断</h2>
              <div className="action-group" style={{ flexWrap: 'wrap' }}>
                <button type="button" className="secondary" disabled={repairingCurve} onClick={() => void handleRepairLiveCurve()}>
                  {repairingCurve ? '检查中…' : '修复今日曲线断点'}
                </button>
                <button type="button" className="secondary" disabled={syncingV3} onClick={() => void handleSyncV3()}>
                  {syncingV3 ? '同步中…' : '立即同步 v3 快照'}
                </button>
                <button
                  type="button"
                  className="secondary"
                  disabled={isFetching || parityQuery.isFetching}
                  onClick={() => {
                    void refetch()
                    void parityQuery.refetch()
                  }}
                >
                  {isFetching || parityQuery.isFetching ? '刷新中…' : '刷新诊断'}
                </button>
              </div>
            </div>

            <div className="scenario-grid" style={{ marginBottom: 14 }}>
              <div>
                <span>数据库 &amp; 迁移</span>
                <strong>v{data.version} · {fmtBytes(data.database.size_bytes)}</strong>
                <small>alembic：{data.database.alembic_revision ?? '—'}</small>
              </div>
              <div>
                <span>导入任务队列</span>
                <strong>待 {data.jobs.counts.queued ?? 0} / 跑 {data.jobs.counts.running ?? 0} / 败 {data.jobs.counts.failed ?? 0}</strong>
                <small>超时待恢复租约：{data.jobs.expired_leases}</small>
              </div>
              <div>
                <span>引擎租约</span>
                <strong>{data.engine.quote_lease_holder ? data.engine.quote_lease_kind : '空闲'}</strong>
                <small>{data.engine.quote_worker_heartbeat ? new Date(data.engine.quote_worker_heartbeat).toLocaleString('zh-CN', { hour12: false }) : '—'}</small>
              </div>
              <div>
                <span>v3 内容级对账</span>
                <strong>
                  {parityQuery.data
                    ? (
                      parityQuery.data.status === 'diff'
                        ? `差异（${parityQuery.data.total_diff_count ?? parityQuery.data.diffs.length} 项）`
                        : parityQuery.data.status === 'unverified'
                          ? `未验证（${parityQuery.data.unverified_domains?.length ?? 0} 域）`
                          : parityStatusLabel(parityQuery.data.status ?? (parityQuery.data.ok ? 'pass' : 'diff'))
                    )
                    : parityStatusLabel(data.v3_parity_monitor?.last_full_status)}
                </strong>
                <small>
                  {parityQuery.data
                    ? `${parityQuery.data.read_only_verified ? '只读一致快照' : '事务快照'} · 曲线 ${parityQuery.data.counts.portfolio_curve_points ?? 0} · 基线 ${parityQuery.data.counts.position_baselines ?? 0}`
                    : '点击刷新核验'}
                </small>
              </div>
            </div>

            {(() => {
              const mon = parityQuery.data?.monitor ?? data.v3_parity_monitor
              const pData = parityQuery.data
              const domains = Object.entries(pData?.domains ?? {})
              return (
                <div className="info-note" style={{ marginBottom: 14 }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                    <b>
                      v3.0 内容级只读对账状态：{pData ? parityStatusLabel(pData.status ?? (pData.ok ? 'pass' : 'diff')) : parityStatusLabel(mon?.last_full_status)}
                    </b>
                    <button
                      type="button"
                      className="secondary"
                      disabled={parityQuery.isFetching}
                      onClick={() => void parityQuery.refetch()}
                    >
                      {parityQuery.isFetching ? '核验中…' : '重新核验（只读）'}
                    </button>
                  </div>
                  <small style={{ display: 'block', marginTop: 4 }}>
                    最近全量通过：{mon?.last_full_success_at ? new Date(mon.last_full_success_at).toLocaleString('zh-CN', { hour12: false }) : '尚未记录'}
                    {' · '}最近增量通过：{mon?.last_incremental_success_at ? new Date(mon.last_incremental_success_at).toLocaleString('zh-CN', { hour12: false }) : '尚未记录'}
                    {' · '}最近收盘核对：{mon?.last_close_check_date ? `${mon.last_close_check_date}（${parityStatusLabel(mon.last_close_status)}）` : '尚未记录'}
                    {mon?.pending_retries ? ` · 待重试 ${mon.pending_retries}` : ''}
                  </small>
                  {(pData?.unverified_domains?.length ?? 0) > 0 && (
                    <small style={{ display: 'block', marginTop: 4 }}>
                      未验证范围：{pData?.unverified_domains?.join('、')}
                    </small>
                  )}
                  {pData && pData.diffs.length > 0 && (
                    <div className="table-scroll" style={{ marginTop: 8 }}>
                      <table>
                        <thead>
                          <tr><th>域</th><th>类型</th><th>业务键</th><th>字段</th><th>旧源</th><th>v3</th><th>差额</th></tr>
                        </thead>
                        <tbody>
                          {pData.diffs.slice(0, 15).map((d, i) => (
                            <tr key={`${d.check}-${i}`}>
                              <td>{d.domain || d.check}</td>
                              <td>{d.kind || 'diff'}</td>
                              <td className="mono">{fmtKeyBrief(d.key)}</td>
                              <td className="mono">{d.field || '—'}</td>
                              <td className="mono">{d.legacy == null ? '—' : JSON.stringify(d.legacy)}</td>
                              <td className="mono">{d.v3 == null ? '—' : JSON.stringify(d.v3)}</td>
                              <td className="mono">{d.delta == null ? (d.reason || '—') : String(d.delta)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                      {(() => {
                        const total = pData.total_diff_count ?? (pData.diffs.length + (pData.truncated_diff_count ?? 0))
                        const omitted = Math.max(0, total - Math.min(15, pData.diffs.length))
                        return omitted > 0 ? (
                          <small>另有 {omitted} 条差异已省略（仅展示前 15 条定位样例，总计 {total} 项）。</small>
                        ) : null
                      })()}
                    </div>
                  )}
                  {domains.length > 0 && (
                    <details style={{ marginTop: 8 }}>
                      <summary>查看 {domains.length} 个核验域范围与未支持独立列说明</summary>
                      <ul className="quality-list" style={{ marginTop: 6 }}>
                        {domains.map(([domName, dom]) => (
                          <li key={domName}>
                            <b>{domName}</b>：{parityStatusLabel(dom.status)}（核对 {dom.checked}，差异 {dom.diff_count}）
                            {dom.unverified_reason ? ` · 原因：${dom.unverified_reason}` : ''}
                            {(dom.unsupported_fields?.length ?? 0) > 0
                              ? ` · 未独立建列：${dom.unsupported_fields?.join('；')}`
                              : ''}
                          </li>
                        ))}
                      </ul>
                    </details>
                  )}
                </div>
              )
            })()}

            {data.calendar.alerts.length > 0 && (
              <div style={{ marginBottom: 12 }}>
                {data.calendar.alerts.map((a, i) => (
                  <p className="info-note" key={`${a.calendar || a.market || 'cal'}-${i}`}>
                    <b>{a.title || `${a.calendar || a.market || ''} 交易日历提示`}</b>：{a.message}
                  </p>
                ))}
              </div>
            )}

            {(data.calendar.upstream_conflicts?.length ?? 0) > 0 && (
              <p className="info-note" style={{ marginBottom: 12 }}>
                <b>内置日历与官方补丁差异提示</b>：检测到 {data.calendar.upstream_conflicts?.length} 个日期与第三方库不一致（如 {data.calendar.upstream_conflicts?.[0]?.calendar} {data.calendar.upstream_conflicts?.[0]?.date}），系统已优先采用经核验的官方补充日历。
              </p>
            )}

            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap', marginBottom: 8 }}>
              <h3 style={{ margin: 0 }}>交易日历覆盖截止</h3>
              <button type="button" className="secondary" disabled={checkingCalendar} onClick={() => void handleCheckCalendar()}>
                {checkingCalendar ? '检查中…' : '检查日历更新'}
              </button>
            </div>
            {data.calendar.details && data.calendar.details.length > 0 ? (
              <div className="table-scroll" style={{ marginBottom: 10 }}>
                <table>
                  <thead>
                    <tr><th>市场</th><th>交易所</th><th>覆盖截止</th><th>剩余天数</th><th>数据来源</th></tr>
                  </thead>
                  <tbody>
                    {data.calendar.details.map((item) => (
                      <tr key={item.market}>
                        <td><b>{item.label}</b>（{item.market}）</td>
                        <td className="mono">{item.calendar}</td>
                        <td className="mono">{item.coverage_end ?? '—'}</td>
                        <td className="mono">{item.days_remaining != null ? `${item.days_remaining} 天` : '—'}</td>
                        <td>
                          {item.has_official_supplement ? (
                            item.official_url ? (
                              <a href={item.official_url} target="_blank" rel="noreferrer">
                                官方补丁
                              </a>
                            ) : (
                              '官方补丁'
                            )
                          ) : (
                            '内置日历'
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <dl style={{ marginBottom: 10 }}>
                {Object.entries(data.calendar.coverage_end).map(([mkt, end]) => (
                  <div key={mkt}><dt>{mkt}</dt><dd className="mono">{end}</dd></div>
                ))}
              </dl>
            )}

            <details
              style={{ marginBottom: 16 }}
              onToggle={(e) => setCalendarEditorOpen((e.currentTarget as HTMLDetailsElement).open)}
            >
              <summary style={{ cursor: 'pointer', fontSize: 13 }}>维护官方补充日历（JSON 校验与热更新）</summary>
              <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 8 }}>
                <small className="muted">
                  仅录入交易所官网正式发布的休市公告（必须包含 source、official_url、coverage_end 与 holidays；A 股周末调休上班日严禁填入 extra_sessions）。保存时自动执行防捏造校验并热加载生效。
                </small>
                <textarea
                  aria-label="官方补充日历JSON"
                  className="mono"
                  rows={12}
                  style={{ width: '100%', fontSize: 12, padding: 8, borderRadius: 8, border: '1px solid var(--line, #dce3ec)' }}
                  value={
                    calendarDraft ??
                    (calendarStatusQuery.data?.supplements
                      ? JSON.stringify(calendarStatusQuery.data.supplements, null, 2)
                      : '{\n}')
                  }
                  onChange={(e) => setCalendarDraft(e.target.value)}
                />
                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                  <button
                    type="button"
                    className="secondary"
                    disabled={savingCalendar || calendarDraft === null}
                    onClick={() => setCalendarDraft(null)}
                  >
                    恢复当前配置
                  </button>
                  <button
                    type="button"
                    disabled={savingCalendar || calendarStatusQuery.isLoading}
                    onClick={() => void handleSaveCalendarSupplements()}
                  >
                    {savingCalendar ? '校验保存中…' : '校验并保存'}
                  </button>
                </div>
              </div>
            </details>

            <h3>持仓行情映射（{data.mappings.quotes.length}）</h3>
            {data.mappings.quotes.length === 0 ? (
              <p className="muted">暂无行情映射记录。</p>
            ) : (
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr><th>来源</th><th>标的</th><th>市场</th><th>上游代码</th><th>状态</th><th>最近检查</th></tr>
                  </thead>
                  <tbody>
                    {data.mappings.quotes.map((m, i) => (
                      <tr key={`${m.source}-${m.symbol}-${m.market}-${i}`}>
                        <td>{quoteSourceLabel(m.source)}</td>
                        <td><b>{m.symbol}</b></td>
                        <td>{m.market || '—'}</td>
                        <td className="mono">{m.provider_symbol || '—'}</td>
                        <td>{m.error ? `异常: ${m.error}` : (m.enabled ? '启用' : '停用')}</td>
                        <td>{m.checked_at ? new Date(m.checked_at).toLocaleString('zh-CN', { hour12: false }) : '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          {diagnosticsSlot}
        </div>
      )}

      {showProxyModal && (
        <div className="modal-backdrop">
          <section className="modal" role="dialog" aria-modal="true" aria-label="添加基金估值代理">
            <div className="modal-header">
              <h2>添加基金估值代理</h2>
              <button type="button" className="close" aria-label="关闭" onClick={() => setShowProxyModal(false)}>×</button>
            </div>
            <form onSubmit={(e) => void handleSaveProxy(e)}>
              <div className="modal-body settings-form">
                <label>基金代码<input aria-label="基金代码" placeholder="6 位基金代码" value={proxyCode} onChange={(e) => setProxyCode(e.target.value)} required /></label>
                <label>代理 ETF 代码<input aria-label="代理ETF代码" placeholder="例如 512890.SS" value={proxySymbol} onChange={(e) => setProxySymbol(e.target.value)} required /></label>
                <label>估值系数<input aria-label="估值系数" placeholder="例如 0.95" value={proxyRatio} onChange={(e) => setProxyRatio(e.target.value)} required /></label>
                <label>备注（可选）<input aria-label="备注说明" placeholder="简短说明" value={proxyLabel} onChange={(e) => setProxyLabel(e.target.value)} /></label>
              </div>
              <div className="modal-footer">
                <span />
                <div>
                  <button type="button" className="secondary" onClick={() => setShowProxyModal(false)}>取消</button>
                  <button type="submit" className="primary" disabled={savingProxy}>{savingProxy ? '保存中…' : '保存'}</button>
                </div>
              </div>
            </form>
          </section>
        </div>
      )}
    </div>
  )
}
