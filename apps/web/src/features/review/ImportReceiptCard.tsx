import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../../api'
import type { components } from '../../api/generated/schema'

export type ImportReceiptData = components['schemas']['ImportReceiptResponse']

const MODE_LABELS: Record<ImportReceiptData['write_mode'], string> = {
  ledger: '严格账本',
  position_action: '持仓操作',
  record_only: '仅记录明细',
  manual_snapshot: '持仓快照',
}

export function ImportReceiptCard({
  groupId,
  alreadyCommitted = false,
  onInspectBatchTrades,
  onOpenPositions,
  onOpenReviewMonth,
}: {
  groupId: string
  alreadyCommitted?: boolean
  onInspectBatchTrades?: (batchId: string) => void
  onOpenPositions?: () => void
  onOpenReviewMonth?: (params: { month?: string; currency?: string; focusGroupId: string }) => void
}) {
  const [state, setState] = useState<{
    groupId: string
    status: 'loading' | 'loaded' | 'error'
    data?: ImportReceiptData
    error?: string
  } | null>(null)
  const [retryNonce, setRetryNonce] = useState(0)
  const [selectedPairKey, setSelectedPairKey] = useState('')
  const reqSeqRef = useRef(0)

  const loadReceipt = useCallback(async (gid: string) => {
    const seq = ++reqSeqRef.current
    setState((prev) => ({
      groupId: gid,
      status: 'loading',
      data: prev?.groupId === gid ? prev.data : undefined,
      error: undefined,
    }))
    try {
      const res = await api<ImportReceiptData>(`/agent/reviews/imports/${encodeURIComponent(gid)}`)
      if (reqSeqRef.current !== seq) return
      setState({ groupId: gid, status: 'loaded', data: res })
      const pairs = res.month_currency_pairs ?? []
      if (pairs.length > 0) {
        const def = pairs[pairs.length - 1]
        setSelectedPairKey(`${def.month}|${def.currency}`)
      } else {
        setSelectedPairKey('')
      }
    } catch (e) {
      if (reqSeqRef.current !== seq) return
      setState({
        groupId: gid,
        status: 'error',
        error: e instanceof Error ? e.message : '加载导入回执失败',
      })
    }
  }, [])

  useEffect(() => {
    let active = true
    const timer = window.setTimeout(() => {
      if (active) void loadReceipt(groupId)
    }, 0)
    return () => {
      active = false
      window.clearTimeout(timer)
    }
  }, [groupId, retryNonce, loadReceipt])

  const scoped = state?.groupId === groupId ? state : null
  const isRetrying = scoped?.status === 'loading'

  if (!scoped || (scoped.status === 'loading' && !scoped.data)) {
    return (
      <div className="info-note" role="status" aria-label="导入提交回执" style={{ marginBottom: 12 }}>
        正在加载提交回执…
      </div>
    )
  }

  if (scoped.status === 'error' || !scoped.data) {
    return (
      <div className="toast error" role="alert" aria-label="导入提交回执加载失败" style={{ marginBottom: 12 }}>
        <div>
          <b>提交已完成，但回执加载失败：</b>
          {scoped.error || '请重试加载回执（仅重新查询回执，不会重复提交账单）'}
        </div>
        <button
          type="button"
          className="secondary"
          disabled={isRetrying}
          onClick={() => setRetryNonce((n) => n + 1)}
        >
          {isRetrying ? '重试中…' : '重试加载回执'}
        </button>
      </div>
    )
  }

  const r = scoped.data
  const pairs = r.month_currency_pairs ?? []
  const activePair =
    pairs.find((p) => `${p.month}|${p.currency}` === selectedPairKey) ??
    (pairs.length > 0 ? pairs[pairs.length - 1] : null)
  const effMonth = activePair?.month ?? r.actions.default_month ?? r.affected_months[0] ?? ''
  const effCurrency = activePair?.currency ?? r.actions.default_currency ?? r.currencies[0] ?? ''
  const isPackageSource = r.source_kind === 'package' || r.source_kind === 'derived_snapshot'

  return (
    <div
      className="info-note"
      role="region"
      aria-label="导入提交回执"
      style={{
        marginBottom: 12,
        border: r.is_retracted ? '1px solid #d97706' : '1px solid #16a34a',
        padding: 12,
        borderRadius: 8,
      }}
    >
      <div className="action-group" style={{ justifyContent: 'space-between', flexWrap: 'wrap', alignItems: 'center', marginBottom: 6 }}>
        <div>
          <b>{r.is_retracted ? '历史提交回执（已撤回）' : '导入提交回执'}</b>
          {' · '}
          <span>{r.filename}</span>
          {' '}
          <span className="pill">{MODE_LABELS[r.write_mode] ?? r.write_mode}</span>
          {' '}
          <span className={`pill ${r.is_retracted ? 'warn' : 'green'}`}>
            {r.is_retracted ? '已撤回' : '已提交'}
          </span>
          {alreadyCommitted && (
            <span className="pill" style={{ marginLeft: 4 }}>幂等重放 · 未重复写入</span>
          )}
        </div>
        {r.account_name && (
          <small className="muted">
            账户：{r.account_name}{r.account_currency ? ` (${r.account_currency})` : ''}
          </small>
        )}
      </div>

      <p style={{ margin: '4px 0 8px', fontSize: 13 }}>{r.impact_explanation}</p>

      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, fontSize: 12, marginBottom: 10 }}>
        <span>实际写入：<b>{r.counts.written}</b></span>
        <span>仅留档：<b>{r.counts.record_only}</b></span>
        <span>重复跳过：<b>{r.counts.skipped_exact}</b></span>
        <span>明确排除：<b>{r.counts.excluded}</b></span>
        <span>未处理：<b>{r.counts.unresolved}</b></span>
        {r.currencies.length > 0 && <span>币种：<b>{r.currencies.join(' / ')}</b></span>}
        {r.affected_months.length > 0 && <span>涉及月份：<b>{r.affected_months.join('、')}</b></span>}
      </div>

      {r.statement_period && (r.statement_period.statement_from || r.statement_period.statement_to) && (
        <div
          aria-label="回执账期核验摘要"
          style={{ display: 'flex', flexWrap: 'wrap', gap: 8, fontSize: 12, marginBottom: 10 }}
        >
          <span className="pill">
            账期：{r.statement_period.statement_from ?? '—'} ~ {r.statement_period.statement_to ?? '—'}
          </span>
          {r.statement_period.cash_reconciled !== null && r.statement_period.cash_reconciled !== undefined && (
            <span className={`pill ${r.statement_period.cash_reconciled ? 'green' : 'warn'}`}>
              现金{r.statement_period.cash_reconciled ? '已核平' : '未核平'}
            </span>
          )}
          {r.statement_period.positions_reconciled !== null && r.statement_period.positions_reconciled !== undefined && (
            <span className={`pill ${r.statement_period.positions_reconciled ? 'green' : 'warn'}`}>
              证券持仓{r.statement_period.positions_reconciled ? '已核平' : '待核/不平'}
            </span>
          )}
          {r.statement_period.zero_trade_verified && (
            <span className="pill green">无交易已核对月</span>
          )}
          {(r.statement_period.promoted_record_only_count ?? 0) > 0 && (
            <span className="pill">
              已自动替代原仅记录 {r.statement_period.promoted_record_only_count} 笔（不双计）
            </span>
          )}
        </div>
      )}

      <div className="action-group" style={{ flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
        {!r.is_retracted && r.actions.can_view_trades && r.batch_id && onInspectBatchTrades && (
          <button
            type="button"
            className="secondary"
            onClick={() => onInspectBatchTrades(r.batch_id!)}
          >
            查看本次交易
          </button>
        )}
        {!r.is_retracted && r.actions.can_view_portfolio && onOpenPositions && (
          <button
            type="button"
            className="secondary"
            onClick={() => onOpenPositions()}
          >
            我的组合（持仓快照核对）
          </button>
        )}
        {r.actions.can_review_months && onOpenReviewMonth && (
          <>
            {pairs.length > 1 && (
              <select
                aria-label="选择复盘月份与币种"
                value={activePair ? `${activePair.month}|${activePair.currency}` : ''}
                onChange={(e) => setSelectedPairKey(e.target.value)}
                style={{ width: 156 }}
              >
                {pairs.map((p) => (
                  <option key={`${p.month}|${p.currency}`} value={`${p.month}|${p.currency}`}>
                    {p.month} · {p.currency}
                  </option>
                ))}
              </select>
            )}
            <button
              type="button"
              className="primary"
              onClick={() =>
                onOpenReviewMonth({
                  month: effMonth || undefined,
                  currency: effCurrency || undefined,
                  focusGroupId: r.commit_group_id,
                })
              }
            >
              {effMonth && effCurrency ? `复盘 ${effMonth} (${effCurrency})` : '复盘所在月份'}
            </button>
          </>
        )}
        {!isPackageSource && r.actions.can_open_original && (
          <a
            className="text-button"
            href={`/api/ingestion/sources/${encodeURIComponent(r.source_id)}/original`}
            target="_blank"
            rel="noreferrer"
          >
            查看原件 ↗
          </a>
        )}
        {isPackageSource && (
          <small className="muted">原件请通过导入包「原件回看」逐页查看</small>
        )}
      </div>
    </div>
  )
}
