import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from './api'
import { invalidatePortfolioQueries, qk } from './queries'
import { PositionActionModal, type PositionActionTarget } from './PositionActionModal'
import { fetchProfilesSnapshot, resolveAssetDisplay } from './researchProfiles'
import type { HoldingView } from './holdings'

type UnifiedTrade = {
  id: string
  action_id?: string | null
  asset_key?: string | null
  batch_id?: string | null
  source_kind: 'ledger' | 'pos_action' | 'dca' | 'record_only'
  source_label: string
  occurred_at: string
  action: string
  raw_kind: string
  symbol: string
  currency: string
  quantity: string
  price: string
  amount: string
  fee: string
  fee_currency: string
  platform: string
  source_filename: string
  external_ref: string
  note: string
  is_record_only: boolean
  is_reverted: boolean
  is_in_transit: boolean
  is_baseline: boolean
  status: 'active' | 'in_transit' | 'reverted' | 'pending' | 'skipped' | 'awaiting_nav' | 'failed'
}

type CurrencySummary = {
  currency: string
  count: number
  active_count: number
  record_only_count: number
  reverted_count: number
  in_transit_count: number
  buy_amount: string
  sell_amount: string
  fee_sum: string
  dividend_sum?: string
  standalone_fee_sum?: string
  withholding_tax_sum?: string
}

type UnifiedTradesResp = {
  items: UnifiedTrade[]
  total: number
  page: number
  page_size: number
  total_pages: number
  currencies: string[]
  summary_by_currency: Record<string, CurrencySummary>
}

const ACTION_LABEL: Record<string, string> = {
  buy: '买入',
  sell: '卖出',
  deposit: '转入',
  withdrawal: '转出',
  opening: '期初',
  dividend: '分红/收入',
  fee: '费用',
  baseline: '基线纠错',
}

export function TradesPage({
  ownerKey,
  initialStatus,
  initialBatchId,
  onClearBatchFilter,
  onSyncStatusFilter,
  onOpenBatch,
  onOpenImport,
  onOpenPositions,
  onMutated,
}: {
  ownerKey: string
  initialStatus?: string
  initialBatchId?: string
  onClearBatchFilter?: () => void
  onSyncStatusFilter?: (nextStatus: string) => void
  onOpenBatch?: (batchId: string) => void
  onOpenImport: () => void
  onOpenPositions: (symbol?: string) => void
  onMutated?: () => void
}) {
  const [q, setQ] = useState('')
  const [sourceKind, setSourceKind] = useState('all')
  const [currency, setCurrency] = useState('all')
  const [action, setAction] = useState('all')
  const [status, setStatus] = useState(initialStatus || 'all')
  const [batchId, setBatchId] = useState(initialBatchId || '')
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [showMoreFilters, setShowMoreFilters] = useState(Boolean(initialStatus && initialStatus !== 'all'))
  const [page, setPage] = useState(1)
  const [confirmRevertId, setConfirmRevertId] = useState<string | null>(null)
  const [confirmSettleId, setConfirmSettleId] = useState<string | null>(null)
  const [settlingId, setSettlingId] = useState<string | null>(null)
  const [showPickerModal, setShowPickerModal] = useState(false)
  const [pickerLoading, setPickerLoading] = useState(false)
  const [pickerAssets, setPickerAssets] = useState<PositionActionTarget[]>([])
  const [actionTarget, setActionTarget] = useState<PositionActionTarget | null>(null)
  const [actionMsg, setActionMsg] = useState('')
  const pageSize = 50

  useEffect(() => {
    if (!showPickerModal) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setShowPickerModal(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [showPickerModal])

  const profilesQuery = useQuery({
    queryKey: qk.profiles(ownerKey),
    queryFn: () => fetchProfilesSnapshot(),
    staleTime: 60_000,
  })
  const profilesByKey = profilesQuery.data?.profiles_by_key ?? {}

  async function openQuickTrade() {
    setPickerLoading(true)
    setShowPickerModal(true)
    try {
      const dash = await api<{ holding_view?: HoldingView }>('/dashboard/all')
      const hvAssets = dash.holding_view?.assets ?? []
      const targets: PositionActionTarget[] = hvAssets.map((a) => {
        const disp = resolveAssetDisplay(a.symbol, a.key, profilesByKey)
        const src = a.sources?.[0]
        return {
          accountId: src?.account_id ?? null,
          assetKey: a.key,
          symbol: a.symbol,
          displayName: disp.officialName || undefined,
          currency: a.currency,
          assetType: a.asset_type,
          market: a.market,
          marketSymbol: a.market_symbol || a.symbol,
          currentQuantity: a.quantity,
          currentCost: a.cost,
        }
      })
      setPickerAssets(targets)
    } catch (err) {
      setShowPickerModal(false)
      setActionMsg(err instanceof Error ? err.message : '加载可选持仓失败')
    } finally {
      setPickerLoading(false)
    }
  }

  const params = useMemo(
    () => ({ q, source_kind: sourceKind, currency, action, status, batch_id: batchId, date_from: dateFrom, date_to: dateTo, page, page_size: pageSize }),
    [q, sourceKind, currency, action, status, batchId, dateFrom, dateTo, page],
  )

  const queryString = useMemo(() => {
    const sp = new URLSearchParams()
    if (q.trim()) sp.set('q', q.trim())
    if (sourceKind !== 'all') sp.set('source_kind', sourceKind)
    if (currency !== 'all') sp.set('currency', currency)
    if (action !== 'all') sp.set('action', action)
    if (status !== 'all') sp.set('status', status)
    if (batchId) sp.set('batch_id', batchId)
    if (dateFrom) sp.set('date_from', dateFrom)
    if (dateTo) sp.set('date_to', dateTo)
    sp.set('page', String(page))
    sp.set('page_size', String(pageSize))
    return sp.toString()
  }, [q, sourceKind, currency, action, status, batchId, dateFrom, dateTo, page])

  const exportQueryString = useMemo(() => {
    const sp = new URLSearchParams()
    if (q.trim()) sp.set('q', q.trim())
    if (sourceKind !== 'all') sp.set('source_kind', sourceKind)
    if (currency !== 'all') sp.set('currency', currency)
    if (action !== 'all') sp.set('action', action)
    if (status !== 'all') sp.set('status', status)
    if (batchId) sp.set('batch_id', batchId)
    if (dateFrom) sp.set('date_from', dateFrom)
    if (dateTo) sp.set('date_to', dateTo)
    return sp.toString()
  }, [q, sourceKind, currency, action, status, batchId, dateFrom, dateTo])

  const { data, isLoading, isFetching, error, refetch } = useQuery({
    queryKey: qk.trades(ownerKey, params),
    queryFn: () => api<UnifiedTradesResp>(`/trades/unified?${queryString}`),
  })

  const curSummaries = Object.values(data?.summary_by_currency ?? {})
  const extraFilterCount = [action !== 'all', status !== 'all', Boolean(dateFrom), Boolean(dateTo)].filter(Boolean).length

  return (
    <div className="panel-card">
      <div className="section-heading">
        <div>
          <h2>交易记录 <span className="count">{data?.total ?? 0}</span></h2>
        </div>
        <div className="action-group" style={{ flexWrap: 'wrap' }}>
          <button type="button" className="primary" onClick={() => void openQuickTrade()}>记一笔交易</button>
          <button type="button" className="secondary" onClick={onOpenImport}>导入账单</button>
          <a className="secondary" href={`/api/trades/unified/export.csv?${exportQueryString}`}>导出 CSV</a>
          <button type="button" className="text-button" onClick={() => void refetch()} disabled={isFetching}>
            {isFetching ? '刷新中…' : '刷新'}
          </button>
        </div>
      </div>

      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 12, alignItems: 'center' }}>
        <input
          type="search"
          aria-label="搜索标的或备注"
          placeholder="搜索代码 / 平台 / 备注"
          value={q}
          onChange={e => { setQ(e.target.value); setPage(1) }}
        />
        <select aria-label="来源口径" value={sourceKind} onChange={e => { setSourceKind(e.target.value); setPage(1) }}>
          <option value="all">全部来源</option>
          <option value="ledger">账本流水</option>
          <option value="pos_action">持仓操作</option>
          <option value="dca">定投执行</option>
          <option value="record_only">仅交易明细</option>
        </select>
        <select aria-label="币种筛选" value={currency} onChange={e => { setCurrency(e.target.value); setPage(1) }}>
          <option value="all">全部币种</option>
          {(data?.currencies ?? []).map(c => <option key={c} value={c}>{c}</option>)}
        </select>
        <button
          type="button"
          className="text-button"
          aria-expanded={showMoreFilters}
          onClick={() => setShowMoreFilters((v) => !v)}
        >
          更多筛选{extraFilterCount > 0 ? `（${extraFilterCount}）` : ''} {showMoreFilters ? '▴' : '▾'}
        </button>
      </div>

      {batchId && (
        <div className="info-note" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginBottom: 12 }}>
          <span>正在按导入批次筛选：<code className="mono">{batchId}</code></span>
          <div style={{ display: 'flex', gap: 8 }}>
            {onOpenBatch && (
              <button type="button" className="text-button" onClick={() => onOpenBatch(batchId)}>
                查看原批次凭证 ↗
              </button>
            )}
            <button
              type="button"
              className="text-button"
              onClick={() => {
                setBatchId('')
                setPage(1)
                onClearBatchFilter?.()
              }}
            >
              清除批次筛选
            </button>
          </div>
        </div>
      )}

      {showMoreFilters && (
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 12 }}>
          <select aria-label="方向筛选" value={action} onChange={e => { setAction(e.target.value); setPage(1) }}>
            <option value="all">全部类型</option>
            {Object.entries(ACTION_LABEL).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
          <select
            aria-label="状态筛选"
            value={status}
            onChange={e => {
              const next = e.target.value
              setStatus(next)
              setPage(1)
              onSyncStatusFilter?.(next)
            }}
          >
            <option value="all">全部状态</option>
            <option value="active">有效</option>
            <option value="in_transit">在途</option>
            <option value="reverted">已撤销</option>
          </select>
          <input type="date" aria-label="开始日期" value={dateFrom} onChange={e => { setDateFrom(e.target.value); setPage(1) }} />
          <input type="date" aria-label="结束日期" value={dateTo} onChange={e => { setDateTo(e.target.value); setPage(1) }} />
        </div>
      )}

      {curSummaries.length > 0 && (
        <div className="scenario-grid" style={{ marginBottom: 14 }}>
          {curSummaries.map(s => (
            <div key={s.currency}>
              <span>{s.currency} · {s.count} 条（有效 {s.active_count}{s.record_only_count ? ` / 仅明细 ${s.record_only_count}` : ''}{s.in_transit_count ? ` / 在途 ${s.in_transit_count}` : ''}{s.reverted_count ? ` / 撤销 ${s.reverted_count}` : ''}）</span>
              <strong>买 {s.buy_amount} / 卖 {s.sell_amount}</strong>
              <small>同币种有效手续费合计 {s.fee_sum} {s.currency}</small>
              {s.dividend_sum != null && <small>股息收入 {s.dividend_sum} {s.currency}</small>}
              {s.standalone_fee_sum != null && <small>独立费用 {s.standalone_fee_sum} {s.currency}
                {s.withholding_tax_sum != null && <>（含预扣税 {s.withholding_tax_sum}）</>}
              </small>}
            </div>
          ))}
        </div>
      )}

      {actionMsg && <p className="info-note" role="status">{actionMsg}</p>}
      {error && <div className="error" role="alert">{error instanceof Error ? error.message : '加载交易记录失败'}</div>}
      {isLoading ? (
        <p className="muted">正在加载统一交易记录…</p>
      ) : (data?.items?.length ?? 0) === 0 ? (
        <div className="empty">
          <h3>没有符合条件的交易记录</h3>
          <p>可调整筛选条件，或前往「导入中心」导入平台账单或交易明细。</p>
        </div>
      ) : (
        <>
          <div className="table-scroll">
            <table>
              <thead>
                <tr>
                  <th>时间</th>
                  <th>来源</th>
                  <th>类型 / 状态</th>
                  <th>标的</th>
                  <th>数量</th>
                  <th>价格</th>
                  <th>金额</th>
                  <th>手续费</th>
                  <th>备注 / 引用</th>
                </tr>
              </thead>
              <tbody>
                {data!.items.map(r => (
                  <tr key={r.id}>
                    <td>{r.occurred_at ? new Date(r.occurred_at).toLocaleString('zh-CN', { hour12: false }) : '—'}</td>
                    <td><span className="pill">{r.source_label}</span></td>
                    <td>
                      <span className="pill">{ACTION_LABEL[r.action] ?? r.raw_kind}</span>{' '}
                      {r.is_record_only && <span className="pill">仅明细</span>}
                      {r.is_in_transit && <span className="pill">在途</span>}
                      {r.status === 'pending' && <span className="pill">待执行</span>}
                      {r.status === 'skipped' && <span className="pill">已跳过</span>}
                      {r.status === 'awaiting_nav' && <span className="pill">待净值</span>}
                      {r.is_reverted && <span className="pill">已撤销</span>}
                      {r.is_baseline && <span className="pill">基线</span>}
                    </td>
                    <td>
                      {(() => {
                        const disp = resolveAssetDisplay(r.symbol, r.asset_key, profilesByKey)
                        return (
                          <>
                            <b>{disp.symbol}</b>
                            {disp.officialName && disp.officialName !== disp.symbol && (
                              <span className="official-name" style={{ marginLeft: 4 }}>{disp.officialName}</span>
                            )}
                            <small>{r.platform ? `${r.platform} · ` : ''}{r.currency}</small>
                          </>
                        )
                      })()}
                    </td>
                    <td className="mono">{r.quantity}</td>
                    <td className="mono">{r.price}</td>
                    <td className="mono">{r.amount}</td>
                    <td className="mono">{r.fee} {r.fee_currency}</td>
                    <td>
                      <small>{r.note || r.source_filename || r.external_ref || '—'}</small>
                      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                        {r.is_in_transit && r.action_id && !r.is_reverted && (
                          confirmSettleId === r.action_id ? (
                            <>
                              <button
                                type="button"
                                className="primary"
                                disabled={settlingId === r.action_id}
                                onClick={() => {
                                  setSettlingId(r.action_id!)
                                  void api(`/position-actions/${r.action_id}/settle`, {})
                                    .then(async () => {
                                      setConfirmSettleId(null)
                                      setActionMsg(`已确认在途记录 ${r.symbol} 到账/交收。`)
                                      onMutated?.()
                                      await invalidatePortfolioQueries(ownerKey)
                                      await refetch()
                                    })
                                    .catch((err) => {
                                      setConfirmSettleId(null)
                                      setActionMsg(err instanceof Error ? err.message : '确认到账失败（可在持仓详情补录成交价/份额）')
                                    })
                                    .finally(() => setSettlingId(null))
                                }}
                              >
                                {settlingId === r.action_id ? '处理中…' : '确认已交收'}
                              </button>
                              <button type="button" className="text-button" onClick={() => setConfirmSettleId(null)}>取消</button>
                            </>
                          ) : (
                            <button type="button" className="text-button" onClick={() => setConfirmSettleId(r.action_id!)}>确认到账</button>
                          )
                        )}
                        {r.batch_id && onOpenBatch && (
                          <button type="button" className="text-button" onClick={() => onOpenBatch(r.batch_id!)}>
                            原批次 ↗
                          </button>
                        )}
                        {!r.is_reverted && !r.is_record_only && (r.asset_key || r.symbol) && (
                          <button type="button" className="text-button" onClick={() => onOpenPositions(r.asset_key || r.symbol)}>
                            {r.is_in_transit ? '处理在途 ↗' : '定位持仓 ↗'}
                          </button>
                        )}
                        {!r.is_reverted && r.action_id && (r.source_kind === 'pos_action' || r.source_kind === 'dca' || r.source_kind === 'record_only') && (
                          confirmRevertId === r.action_id ? (
                            <>
                              <button
                                type="button"
                                className="danger-button"
                                onClick={() => {
                                  void api(`/position-actions/${r.action_id}/revert`, {})
                                    .then(async () => {
                                      setConfirmRevertId(null)
                                      setActionMsg(`已撤销操作 ${r.symbol}。`)
                                      onMutated?.()
                                      await invalidatePortfolioQueries(ownerKey)
                                      await refetch()
                                    })
                                    .catch((err) => {
                                      setConfirmRevertId(null)
                                      setActionMsg(err instanceof Error ? err.message : '撤销失败')
                                    })
                                }}
                              >
                                确认撤销
                              </button>
                              <button type="button" className="text-button" onClick={() => setConfirmRevertId(null)}>取消</button>
                            </>
                          ) : (
                            <button type="button" className="text-button" onClick={() => setConfirmRevertId(r.action_id!)}>撤销</button>
                          )
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: 12 }}>
            <small className="muted">第 {data!.page} / {data!.total_pages} 页（共 {data!.total} 条）</small>
            <div className="action-group">
              <button type="button" className="secondary" disabled={data!.page <= 1} onClick={() => setPage(p => Math.max(1, p - 1))}>上一页</button>
              <button type="button" className="secondary" disabled={data!.page >= data!.total_pages} onClick={() => setPage(p => p + 1)}>下一页</button>
            </div>
          </div>
        </>
      )}

      {showPickerModal && (
        <div className="modal-backdrop">
          <section className="modal" role="dialog" aria-modal="true" aria-label="选择标的记一笔交易">
            <div className="modal-header">
              <div>
                <span className="eyebrow">QUICK TRADE</span>
                <h2>选择持仓标的</h2>
              </div>
              <button type="button" className="close" aria-label="关闭" onClick={() => setShowPickerModal(false)}>×</button>
            </div>
            <div className="modal-body">
              {pickerLoading ? (
                <p className="muted">正在加载当前持仓标的…</p>
              ) : pickerAssets.length === 0 ? (
                <div className="empty">
                  <h3>暂无可选持仓标的</h3>
                  <p>请先前往「我的组合」新增持仓，或通过「导入中心」导入账单。</p>
                </div>
              ) : (
                <div className="batch-list">
                  {pickerAssets.map((t) => (
                    <div key={t.assetKey}>
                      <div className="batch-name">
                        <b>{t.symbol}{t.displayName && t.displayName !== t.symbol ? ` · ${t.displayName}` : ''}</b>
                        <small>{t.market || '—'} · {t.currency} · {t.assetType}</small>
                      </div>
                      <button
                        type="button"
                        className="primary"
                        onClick={() => {
                          setShowPickerModal(false)
                          setActionTarget(t)
                        }}
                      >
                        记一笔
                      </button>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>
        </div>
      )}

      {actionTarget && (
        <PositionActionModal
          target={actionTarget}
          onClose={() => setActionTarget(null)}
          onOpenImport={() => {
            setActionTarget(null)
            onOpenImport()
          }}
          onSaved={async (msg) => {
            setActionTarget(null)
            setActionMsg(msg)
            onMutated?.()
            await invalidatePortfolioQueries(ownerKey)
            await refetch()
          }}
        />
      )}
    </div>
  )
}
