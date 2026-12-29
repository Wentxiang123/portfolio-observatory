import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '../../api'
import type { components } from '../../api/generated/schema'
import { qk } from '../../queries'

type AutoPrepStatusResponse = components['schemas']['AutoPrepStatusResponse']
type AutoPrepRunResponse = components['schemas']['AutoPrepRunResponse']

export interface AutoPrepPanelProps {
  ownerKey: string
  onNotice?: (msg: string) => void
  onError?: (msg: string) => void
}

export function AutoPrepPanel({ ownerKey, onNotice, onError }: AutoPrepPanelProps) {
  const qc = useQueryClient()
  const mutationSeqRef = useRef(0)
  const [togglingKey, setTogglingKey] = useState<string | null>(null)
  const [running, setRunning] = useState(false)

  const query = useQuery({
    queryKey: qk.autoPrep(ownerKey),
    queryFn: () => api<AutoPrepStatusResponse>('/system/auto-prep'),
    staleTime: 15_000,
  })

  const data = query.data ?? null

  const handleToggle = async (sourceKey: string, nextEnabled: boolean) => {
    if (togglingKey !== null || running) return
    mutationSeqRef.current += 1
    const seq = mutationSeqRef.current
    setTogglingKey(sourceKey)
    try {
      const updated = await api<AutoPrepStatusResponse>(
        `/system/auto-prep/sources/${encodeURIComponent(sourceKey)}`,
        { enabled: nextEnabled },
        'PUT',
      )
      if (seq === mutationSeqRef.current) {
        qc.setQueryData(qk.autoPrep(ownerKey), updated)
      }
      onNotice?.(nextEnabled ? '已启用该公开数据自动准备来源。' : '已关闭该来源自动准备。')
    } catch (e) {
      onError?.(e instanceof Error ? e.message : '更新自动准备开关失败')
    } finally {
      if (seq === mutationSeqRef.current) {
        setTogglingKey(null)
      }
    }
  }

  const handleRunNow = async () => {
    if (running || togglingKey !== null) return
    mutationSeqRef.current += 1
    const seq = mutationSeqRef.current
    setRunning(true)
    try {
      const res = await api<AutoPrepRunResponse>('/system/auto-prep/run', {}, 'POST')
      if (seq === mutationSeqRef.current) {
        qc.setQueryData(qk.autoPrep(ownerKey), res.status)
      }
      if (res.deduplicated) {
        onNotice?.('已有自动准备任务正在运行，已自动去重跳过。')
      } else if (res.executed_sources.length === 0) {
        onNotice?.('当前无已启用或待执行来源（默认关闭，仅更新公开缓存、绝不覆盖历史日结）。')
      } else {
        onNotice?.(`已完成公开数据准备检查（执行来源：${res.executed_sources.join('、')}）。`)
      }
    } catch (e) {
      onError?.(e instanceof Error ? e.message : '触发自动准备失败')
    } finally {
      if (seq === mutationSeqRef.current) {
        setRunning(false)
      }
    }
  }

  return (
    <section
      className="panel-card"
      aria-label="行情与公开消息自动准备"
      style={{ marginTop: 14, maxWidth: '100%', boxSizing: 'border-box', overflowWrap: 'anywhere' }}
    >
      <div className="section-heading wrap-heading">
        <div>
          <h3>行情与公开消息自动准备</h3>
          <p className="muted" style={{ fontSize: 12, marginTop: 2 }}>
            {data?.privacy_notice ||
              '各来源默认关闭；仅在显式启用后请求必要的公开代码与日期，不外发账户/持仓/账单，绝不自动覆盖历史日结。'}
          </p>
        </div>
        <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
          {data?.macro_calendar_maintained_at && (
            <span className="pill">宏观日程维护：{data.macro_calendar_maintained_at.slice(0, 16).replace('T', ' ')}</span>
          )}
          <button
            type="button"
            className="secondary"
            disabled={running}
            onClick={() => void handleRunNow()}
          >
            {running ? '准备检查中…' : '立即检查已启用来源'}
          </button>
        </div>
      </div>

      {query.isPending && !data && (
        <p className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>正在加载自动准备来源状态…</p>
      )}

      {data && (
        <div style={{ marginTop: 10, display: 'grid', gap: 8 }}>
          {data.sources.map((src) => {
            const canToggle = src.availability_status === 'available'
            return (
              <div
                key={src.source_key}
                className="period-backfill-preview"
                style={{ marginTop: 0, padding: '10px 12px' }}
              >
                <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between', gap: 8 }}>
                  <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
                    <b>{src.label}</b>
                    <span
                      className={`pill ${
                        src.freshness_status === 'up_to_date' || src.freshness_status === 'no_events'
                          ? 'green'
                          : src.freshness_status === 'failed' || src.freshness_status === 'rate_limited'
                            ? 'warn'
                            : ''
                      }`}
                    >
                      {src.freshness_label}
                    </span>
                    {src.coverage_until && <span className="pill">覆盖至 {src.coverage_until}</span>}
                    {src.last_success_at && (
                      <span className="muted" style={{ fontSize: 11.5 }}>
                        最近成功：{src.last_success_at.slice(0, 16).replace('T', ' ')}
                      </span>
                    )}
                  </div>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12.5 }}>
                    <input
                      type="checkbox"
                      aria-label={`启用${src.label}`}
                      checked={src.enabled}
                      disabled={!canToggle || togglingKey !== null || running}
                      onChange={(e) => void handleToggle(src.source_key, e.target.checked)}
                    />
                    <span>{canToggle ? (src.enabled ? '已启用' : '已关闭') : '暂不可启用'}</span>
                  </label>
                </div>
                <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>{src.note}</p>
                {src.last_error_message && (
                  <p className="muted" style={{ fontSize: 12, margin: '4px 0 0', color: '#b91c1c' }}>
                    最近异常：{src.last_error_message}
                    {src.backoff_until ? `（退避至 ${src.backoff_until.slice(0, 16).replace('T', ' ')}）` : ''}
                  </p>
                )}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}
