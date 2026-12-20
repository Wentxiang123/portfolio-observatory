import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from './api'
import { apiGet } from './api/typed'
import { invalidatePortfolioQueries, qk } from './queries'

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
}: {
  ownerKey: string
  onNotice?: (msg: string) => void
  onError?: (msg: string) => void
}) {
  const [syncingV3, setSyncingV3] = useState(false)
  const [repairingCurve, setRepairingCurve] = useState(false)
  const [refreshingFx, setRefreshingFx] = useState(false)
  const [backingUp, setBackingUp] = useState(false)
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
    enabled: Boolean(data),
    staleTime: 30_000,
  })

  async function handleSyncV3() {
    setSyncingV3(true)
    try {
      const res = await api<V3SyncResp>('/system/v3-sync', {})
      await Promise.all([parityQuery.refetch(), refetch()])
      onNotice?.(
        res.ok
          ? '已完成 v3.0 关系表镜像同步，新旧数据完全一致。'
          : `已执行同步，仍有 ${res.parity.diffs.length} 项差异待核查。`,
      )
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '同步 v3 关系表失败')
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
      onNotice?.('已触发今日实时曲线断点自愈检查与修补。')
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '修复实时曲线失败')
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
      onNotice?.('已刷新参考汇率缓存。')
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
      onNotice?.(`本地备份已创建：${res.id}（${fmtBytes(res.total_bytes)}，${res.file_count ?? 0} 个凭证文件，不含敏感密钥）。`)
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '创建本地备份失败')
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
      await refetch()
      onNotice?.(`已保存基金 ${code} 的联接代理映射。`)
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '保存联接基金代理失败')
    } finally {
      setSavingProxy(false)
    }
  }

  async function handleDeleteProxy(code: string) {
    try {
      await api(`/fund-proxies/${code}`, undefined, 'DELETE')
      await refetch()
      onNotice?.(`已删除基金 ${code} 的联接代理映射。`)
    } catch (err) {
      onError?.(err instanceof Error ? err.message : '删除联接基金代理失败')
    }
  }

  return (
    <div className="panel-card" style={{ marginBottom: 16 }}>
      <div className="section-heading">
        <div>
          <span className="eyebrow">SYSTEM STATUS &amp; DIAGNOSTICS</span>
          <h2>系统运行状态与数据映射</h2>
        </div>
        <div className="action-group" style={{ flexWrap: 'wrap' }}>
          <button
            type="button"
            className="secondary"
            disabled={backingUp}
            onClick={() => void handleCreateBackup()}
          >
            {backingUp ? '备份中…' : '立即创建备份'}
          </button>
          <button
            type="button"
            className="secondary"
            disabled={refreshingFx}
            onClick={() => void handleRefreshFx()}
          >
            {refreshingFx ? '刷新汇率中…' : '刷新参考汇率'}
          </button>
          <button
            type="button"
            className="secondary"
            disabled={repairingCurve}
            onClick={() => void handleRepairLiveCurve()}
          >
            {repairingCurve ? '检查修复中…' : '修复今日曲线断点'}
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
            {isFetching || parityQuery.isFetching ? '刷新中…' : '刷新状态'}
          </button>
        </div>
      </div>

      {error && <div className="error" role="alert">{error instanceof Error ? error.message : '加载系统状态失败'}</div>}
      {isLoading || !data ? (
        <p className="muted">正在读取运行诊断信息…</p>
      ) : (
        <>
          <div className="scenario-grid" style={{ marginBottom: 14 }}>
            <div>
              <span>应用版本 &amp; 数据库</span>
              <strong>v{data.version} · {fmtBytes(data.database.size_bytes)}</strong>
              <small>迁移版本：{data.database.alembic_revision ?? '—'}</small>
            </div>
            <div>
              <span>后台导入任务队列</span>
              <strong>待处理 {data.jobs.counts.queued ?? 0} / 运行 {data.jobs.counts.running ?? 0} / 失败 {data.jobs.counts.failed ?? 0}</strong>
              <small>超时待恢复租约：{data.jobs.expired_leases}</small>
            </div>
            <div>
              <span>内置实时行情引擎</span>
              <strong>
                {data.engine.live_engine_running
                  ? '运行中（内置引擎）'
                  : data.engine.quote_lease_holder
                    ? `${data.engine.quote_lease_kind}`
                    : '空闲/未占用'}
              </strong>
              <small>心跳：{data.engine.quote_worker_heartbeat ? new Date(data.engine.quote_worker_heartbeat).toLocaleString('zh-CN', { hour12: false }) : '—'}</small>
            </div>
            <div>
              <span>参考汇率 &amp; 备份</span>
              <strong>{data.fx.available ? `${data.fx.currency_count ?? 0} 币种 (${data.fx.as_of_date ?? '—'})` : '未缓存'}</strong>
              <small>本地备份：{data.backup.available && data.backup.latest ? `${data.backup.count} 份（最新 ${fmtBytes(data.backup.latest.total_bytes)}）` : '暂无备份'}</small>
            </div>
          </div>

          {parityQuery.data && (
            <div className="info-note" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
              <div>
                <b>v3.0 关系表实时双写校验</b>：
                {parityQuery.data.ok
                  ? `实时一致（交易 ${parityQuery.data.counts.transactions_ledger ?? 0} · 持仓基线 ${parityQuery.data.counts.position_baselines ?? 0} · FX 快照 ${parityQuery.data.counts.fx_snapshots ?? 0} · 曲线点 ${parityQuery.data.counts.portfolio_curve_points ?? 0} · 日历 ${parityQuery.data.counts.daily_pnl ?? 0}）。`
                  : `检测到 ${parityQuery.data.diffs.length} 项待同步差异（旧表数据完好，可点击右侧按钮补齐校验）。`}
              </div>
              <button
                type="button"
                className="secondary"
                disabled={syncingV3}
                onClick={() => void handleSyncV3()}
              >
                {syncingV3 ? '同步中…' : '立即同步 v3 快照'}
              </button>
            </div>
          )}

          {data.calendar.alerts.length > 0 && (
            <div style={{ marginBottom: 12 }}>
              {data.calendar.alerts.map((a, i) => (
                <p className="info-note" key={`${a.calendar || a.market || 'cal'}-${i}`}>
                  <b>{a.title || `${a.calendar || a.market || ''} 交易日历提示`}</b>：{a.message}
                </p>
              ))}
            </div>
          )}

          <div className="two-columns" style={{ marginBottom: 12 }}>
            <div>
              <h3>交易日历覆盖截止</h3>
              <dl>
                {Object.entries(data.calendar.coverage_end).map(([mkt, end]) => (
                  <div key={mkt}><dt>{mkt}</dt><dd className="mono">{end}</dd></div>
                ))}
              </dl>
            </div>
            <div>
              <h3>基金联接代理映射（{Object.keys(data.mappings.fund_proxies).length}）</h3>
              {Object.keys(data.mappings.fund_proxies).length === 0 ? (
                <p className="muted">暂未配置自定义基金联接代理。</p>
              ) : (
                <ul className="quality-list">
                  {Object.entries(data.mappings.fund_proxies).map(([code, cfg]) => {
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
              <form onSubmit={(e) => void handleSaveProxy(e)} style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 8 }}>
                <input aria-label="基金代码" placeholder="6位基金代码" value={proxyCode} onChange={(e) => setProxyCode(e.target.value)} style={{ width: 112 }} />
                <input aria-label="代理ETF代码" placeholder="代理如 512890.SS" value={proxySymbol} onChange={(e) => setProxySymbol(e.target.value)} style={{ width: 132 }} />
                <input aria-label="估值系数" placeholder="系数如 0.95" value={proxyRatio} onChange={(e) => setProxyRatio(e.target.value)} style={{ width: 88 }} />
                <input aria-label="备注说明" placeholder="备注（可选）" value={proxyLabel} onChange={(e) => setProxyLabel(e.target.value)} style={{ width: 112 }} />
                <button type="submit" className="secondary" disabled={savingProxy}>{savingProxy ? '保存中…' : '保存代理'}</button>
              </form>
            </div>
          </div>

          <h3>全部有效持仓行情映射（{data.mappings.quotes.length}）</h3>
          {data.mappings.quotes.length === 0 ? (
            <p className="muted">暂无行情映射记录。</p>
          ) : (
            <div className="table-scroll" style={{ marginBottom: 12 }}>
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

          <h3>最近审计记录</h3>
          <div className="audit-list">
            {data.audit.map((a, i) => (
              <div key={`${a.created_at}-${i}`}>
                <time>{a.created_at ? new Date(a.created_at).toLocaleString('zh-CN', { hour12: false }) : '—'}</time>
                <b>{a.action_label}</b>
                <code title={a.target}>{a.target_label || a.target}</code>
              </div>
            ))}
          </div>
        </>
      )}
    </div>
  )
}
