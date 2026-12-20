import { useState } from 'react'
import type { ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from './api'
import { apiGet } from './api/typed'
import { invalidatePortfolioQueries, qk } from './queries'

type SettingsTab = 'general' | 'audit' | 'diagnostics'

type V3ParityResp = {
  ok: boolean
  diffs: Array<{ check: string; legacy?: unknown; v3?: unknown }>
  counts: Record<string, number>
}

type V3SyncResp = {
  ok: boolean
  synced: Record<string, number>
  parity: V3ParityResp
}

type SystemStatusResp = {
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
  onNotice?: (msg: string) => void
  onError?: (msg: string) => void
  onOpenManualQuote?: () => void
  onExportReport?: () => void
  canExportReport?: boolean
  onOpenImport?: () => void
  onOpenTrades?: () => void
  diagnosticsSlot?: ReactNode
}) {
  const [tab, setTab] = useState<SettingsTab>('general')
  const [syncingV3, setSyncingV3] = useState(false)
  const [repairingCurve, setRepairingCurve] = useState(false)
  const [refreshingFx, setRefreshingFx] = useState(false)
  const [backingUp, setBackingUp] = useState(false)
  const [showProxyModal, setShowProxyModal] = useState(false)
  const [proxyCode, setProxyCode] = useState('')
  const [proxySymbol, setProxySymbol] = useState('')
  const [proxyRatio, setProxyRatio] = useState('0.95')
  const [proxyLabel, setProxyLabel] = useState('')
  const [savingProxy, setSavingProxy] = useState(false)

  const { data, isLoading, isFetching, error, refetch } = useQuery({
    queryKey: qk.systemStatus(ownerKey),
    queryFn: () => apiGet<'/api/system/status', SystemStatusResp>('/api/system/status'),
  })
  const parityQuery = useQuery({
    queryKey: ['v3Parity', ownerKey] as const,
    queryFn: () => apiGet<'/api/system/v3-parity', V3ParityResp>('/api/system/v3-parity'),
    enabled: tab === 'diagnostics' && Boolean(data),
    staleTime: 30_000,
  })

  async function handleSyncV3() {
    setSyncingV3(true)
    try {
      const res = await api<V3SyncResp>('/system/v3-sync', {})
      await Promise.all([parityQuery.refetch(), refetch()])
      onNotice?.(
        res.ok
          ? '关系表同步完成，新旧数据一致。'
          : `同步完成，仍有 ${res.parity.diffs.length} 项差异待核查。`,
      )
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
          onClick={() => setTab('general')}
        >
          <b>常规与数据</b>
          <small>备份、导出与常用配置</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'audit'}
          className={tab === 'audit' ? 'active' : ''}
          onClick={() => setTab('audit')}
        >
          <b>操作记录</b>
          <small>近期改动追踪</small>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={tab === 'diagnostics'}
          className={tab === 'diagnostics' ? 'active' : ''}
          onClick={() => setTab('diagnostics')}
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
                <span>v3 双写核验</span>
                <strong>{parityQuery.data ? (parityQuery.data.ok ? '一致' : `${parityQuery.data.diffs.length} 项差异`) : '加载中…'}</strong>
                <small>{parityQuery.data ? `曲线 ${parityQuery.data.counts.portfolio_curve_points ?? 0} · 基线 ${parityQuery.data.counts.position_baselines ?? 0}` : '—'}</small>
              </div>
            </div>

            {data.calendar.alerts.length > 0 && (
              <div style={{ marginBottom: 12 }}>
                {data.calendar.alerts.map((a, i) => (
                  <p className="info-note" key={`${a.calendar || a.market || 'cal'}-${i}`}>
                    <b>{a.title || `${a.calendar || a.market || ''} 交易日历提示`}</b>：{a.message}
                  </p>
                ))}
              </div>
            )}

            <h3>交易日历覆盖截止</h3>
            <dl style={{ marginBottom: 14 }}>
              {Object.entries(data.calendar.coverage_end).map(([mkt, end]) => (
                <div key={mkt}><dt>{mkt}</dt><dd className="mono">{end}</dd></div>
              ))}
            </dl>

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
