import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '../../api'
import type { components } from '../../api/generated/schema'
import { qk } from '../../queries'
import {
  formatHighlightsSelectionSummary,
  formatReplayBadge,
  formatTradeFeeText,
  isSafeOfficialHref,
  SOURCE_KIND_LABELS,
  timingBadgeTone,
} from './monthlyHighlightsModel'

type MonthlyHighlightsResponse = components['schemas']['MonthlyHighlightsResponse']
type MonthlyHighlightTrade = components['schemas']['MonthlyHighlightTrade']

type MonthlyHighlightsCardProps = {
  ownerKey: string
  dateFrom: string
  dateTo: string
  currency: string
  focusGroupId: string | null
  focusBatchId: string | null
  snapshotId: string
  refreshNonce: number
  enabled: boolean
  onOpenDateEvidence: (isoDate: string) => void
  onOpenTradeFilter: (params: { batch_id?: string; source_id?: string }) => void
  onOpenSymbol?: (symbol: string) => void
  onOpenNews?: () => void
}

function formatFetchedAt(raw: string | null | undefined): string {
  if (!raw) return '—'
  return raw.replace('T', ' ').slice(0, 19)
}

export function MonthlyHighlightsCard({
  ownerKey,
  dateFrom,
  dateTo,
  currency,
  focusGroupId,
  focusBatchId,
  snapshotId,
  refreshNonce,
  enabled,
  onOpenDateEvidence,
  onOpenTradeFilter,
  onOpenSymbol,
  onOpenNews,
}: MonthlyHighlightsCardProps) {
  const [expandedReplayKey, setExpandedReplayKey] = useState<string | null>(null)
  const [manualTick, setManualTick] = useState(0)

  const query = useQuery({
    queryKey: qk.monthlyHighlights(
      ownerKey,
      dateFrom,
      dateTo,
      currency,
      focusGroupId,
      focusBatchId,
      snapshotId,
      refreshNonce + manualTick,
    ),
    enabled: enabled && Boolean(dateFrom && dateTo && currency),
    queryFn: () => {
      const qs = new URLSearchParams({
        from: dateFrom,
        to: dateTo,
        currency,
      })
      if (focusGroupId) qs.set('focus_group_id', focusGroupId)
      else if (focusBatchId) qs.set('focus_batch_id', focusBatchId)
      if (snapshotId) qs.set('snapshot_id', snapshotId)
      return api<MonthlyHighlightsResponse>(`/agent/reviews/monthly-highlights?${qs.toString()}`)
    },
  })

  const data = query.data ?? null
  const highlights: MonthlyHighlightTrade[] = data?.highlights ?? []

  return (
    <section className="card" aria-label="本月重点交易与事件复盘">
      <div className="section-heading wrap-heading">
        <div>
          <h3>重点交易与同期事件复盘</h3>
          <p className="muted" style={{ margin: '4px 0 0', fontSize: 13 }}>
            独立展示区间内最值得复查的操作、+7/+30 有效交易日收盘走势与 ±7 天跨币种公告时序（不强依赖当月日结）。
          </p>
        </div>
        <div className="action-group" style={{ flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
          {data && (
            <span className="pill" aria-label="重点交易筛选统计">
              {formatHighlightsSelectionSummary(data.selected_count, data.total_trades)}
            </span>
          )}
          {data?.fetched_at && (
            <small className="muted mono" aria-label="重点交易读取时间">
              读取：{formatFetchedAt(data.fetched_at)}
            </small>
          )}
          <button
            type="button"
            className="secondary"
            aria-label="刷新重点交易"
            disabled={query.isFetching}
            onClick={() => setManualTick((n) => n + 1)}
          >
            {query.isFetching ? '刷新中…' : '刷新重点交易'}
          </button>
        </div>
      </div>

      {data && !data.attribution_reliable && (
        <div className="info-note" role="status" style={{ marginTop: 10 }}>
          当月归因暂不可用或未日结，以下重点交易与回放按成交与聚焦口径独立展示（不展示不可靠的收益排名）。
        </div>
      )}

      {data && data.excluded_in_transit_count > 0 && (
        <div className="info-note" role="status" style={{ marginTop: 8 }}>
          另有 {data.excluded_in_transit_count} 笔在途未确认交易未纳入已成交回放。
        </div>
      )}

      {query.isError && (
        <div className="toast error" role="alert" style={{ marginTop: 10 }}>
          <span>
            加载重点交易失败：{query.error instanceof Error ? query.error.message : '未知错误'}
          </span>
          <button
            type="button"
            className="secondary"
            style={{ marginLeft: 8 }}
            onClick={() => setManualTick((n) => n + 1)}
          >
            重试
          </button>
        </div>
      )}

      {query.isLoading && !data && (
        <p className="muted" style={{ marginTop: 12 }}>
          正在读取区间重点交易与同期事件…
        </p>
      )}

      {data && highlights.length === 0 && (
        <p className="muted" style={{ marginTop: 12 }}>
          本区间（{data.date_from} ~ {data.date_to}，{data.currency}）暂无可复查的有效买入或卖出记录。
        </p>
      )}

      {highlights.length > 0 && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12, marginTop: 12 }}>
          {highlights.map((tr) => {
            const actionLabel = tr.action === 'buy' ? '买入' : '卖出'
            const srcLabel = SOURCE_KIND_LABELS[tr.source_kind] ?? tr.source_kind
            const feeText = formatTradeFeeText(tr.fee, tr.fee_currency, tr.fee_missing)
            return (
              <article
                key={tr.trade_id}
                aria-label={`重点交易 ${tr.symbol} ${actionLabel} ${tr.occurred_date_bj ?? ''}`}
                style={{
                  border: '1px solid var(--border, #d8dee9)',
                  borderRadius: 10,
                  padding: '12px 14px',
                  minWidth: 0,
                  overflowWrap: 'anywhere',
                }}
              >
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'flex-start',
                    flexWrap: 'wrap',
                    gap: 8,
                  }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 6, minWidth: 0 }}>
                    <span className={`pill ${tr.action === 'buy' ? 'green' : 'warn'}`}>
                      {actionLabel}
                    </span>
                    <button
                      type="button"
                      className="text-button"
                      aria-label={`查看标的 ${tr.symbol} 详情`}
                      style={{ fontWeight: 700, padding: '2px 4px' }}
                      onClick={() => onOpenSymbol?.(tr.symbol)}
                    >
                      {tr.symbol}
                    </button>
                    <span className="pill">{srcLabel}</span>
                    {tr.selection_reasons
                      .filter((reason) => reason !== srcLabel)
                      .map((reason) => (
                        <span key={reason} className="pill">
                          {reason}
                        </span>
                      ))}
                  </div>

                  <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
                    {tr.occurred_date_bj && (
                      <button
                        type="button"
                        className="text-button"
                        aria-label={`查看 ${tr.occurred_date_bj} 当日收益证据`}
                        onClick={() => onOpenDateEvidence(tr.occurred_date_bj!)}
                      >
                        {tr.occurred_date_bj}
                      </button>
                    )}
                    <button
                      type="button"
                      className="text-button"
                      aria-label={`查看 ${tr.symbol} 交易记录`}
                      onClick={() =>
                        onOpenTradeFilter({
                          batch_id: tr.batch_id ?? undefined,
                          source_id: tr.source_id ?? undefined,
                        })
                      }
                    >
                      查看交易
                    </button>
                  </div>
                </div>

                <div
                  className="muted"
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    gap: '6px 14px',
                    fontSize: 12,
                    marginTop: 6,
                  }}
                >
                  <span className="mono">
                    数量：{tr.quantity ?? '—'} · 价格：{tr.price ?? '—'} {tr.currency}
                  </span>
                  <span className="mono">
                    成交额：{tr.notional ?? '—'} {tr.currency}
                  </span>
                  <span className="mono">手续费：{feeText}</span>
                  {tr.time_precision !== 'datetime' && (
                    <span>
                      时间精度：{tr.time_precision === 'date' ? '仅日期' : '未知（先后待核）'}
                    </span>
                  )}
                </div>

                {tr.replays.length > 0 && (
                  <div style={{ marginTop: 8 }}>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
                      <small className="muted">成交后收盘走势：</small>
                      {tr.replays.map((rep) => {
                        const rKey = `${tr.trade_id}:${rep.horizon_trading_days}`
                        const isOpen = expandedReplayKey === rKey
                        const badge = formatReplayBadge(
                          rep.horizon_trading_days,
                          rep.status,
                          rep.return_pct,
                        )
                        return (
                          <button
                            key={rKey}
                            type="button"
                            className={`preset-btn ${isOpen ? 'active' : ''}`}
                            aria-expanded={isOpen}
                            aria-label={`展开 ${tr.symbol} +${rep.horizon_trading_days} 交易日回放明细`}
                            onClick={() => setExpandedReplayKey(isOpen ? null : rKey)}
                          >
                            <span className={badge.tone === 'muted' ? 'muted' : badge.tone}>
                              {badge.text}
                            </span>
                          </button>
                        )
                      })}
                    </div>

                    {tr.replays.map((rep) => {
                      const rKey = `${tr.trade_id}:${rep.horizon_trading_days}`
                      if (expandedReplayKey !== rKey) return null
                      return (
                        <div
                          key={`${rKey}:detail`}
                          className="info-note"
                          role="region"
                          aria-label={`${tr.symbol} +${rep.horizon_trading_days} 交易日回放详情`}
                          style={{ marginTop: 6, fontSize: 12 }}
                        >
                          <div className="mono">
                            锚点日：{rep.anchor_date ?? '—'}（收盘 {rep.anchor_close ?? '—'}） →
                            目标日：{rep.target_date ?? '—'}（收盘 {rep.target_close ?? '—'}）
                            {rep.price_basis ? ` · 口径：${rep.price_basis}` : ''}
                          </div>
                          {rep.note && <div className="muted" style={{ marginTop: 4 }}>{rep.note}</div>}
                        </div>
                      )
                    })}
                  </div>
                )}

                {tr.event_links.length > 0 && (
                  <div style={{ marginTop: 8, paddingTop: 8, borderTop: '1px dashed var(--border, #d8dee9)' }}>
                    <small className="muted">±7 天同期事件（共现不代表因果）：</small>
                    <ul style={{ margin: '6px 0 0', paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 6 }}>
                      {tr.event_links.map((lk) => {
                        const tone = timingBadgeTone(
                          lk.timing_relation,
                          lk.is_scheduled_future,
                          lk.is_retracted,
                        )
                        return (
                          <li
                            key={`${tr.trade_id}:${lk.event_id}`}
                            style={{
                              fontSize: 12,
                              opacity: lk.is_retracted ? 0.6 : 1,
                            }}
                          >
                            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6 }}>
                              <span className="pill">{lk.match_label || lk.match_path}</span>
                              <span className={`pill ${tone === 'muted' ? '' : tone}`}>
                                {lk.timing_label || lk.timing_relation}
                              </span>
                              {lk.is_retracted && <span className="pill">已撤回·不作有效依据</span>}
                              <span style={{ textDecoration: lk.is_retracted ? 'line-through' : 'none', fontWeight: 600 }}>
                                {lk.title}
                              </span>
                              {isSafeOfficialHref(lk.official_url) ? (
                                <a
                                  href={lk.official_url!}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  aria-label={`打开公告原文 ${lk.title}`}
                                >
                                  官方原文
                                </a>
                              ) : (
                                onOpenNews && (
                                  <button
                                    type="button"
                                    className="text-button"
                                    aria-label={`前往消息中心查看 ${lk.title}`}
                                    onClick={onOpenNews}
                                  >
                                    查看消息
                                  </button>
                                )
                              )}
                            </div>
                          </li>
                        )
                      })}
                    </ul>
                  </div>
                )}
              </article>
            )
          })}
        </div>
      )}
    </section>
  )
}
