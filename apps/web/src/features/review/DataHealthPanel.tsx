import {
  formatPriceCoverageStatus,
  formatStatementPeriodStatus,
  type BackfillActionItem,
  type DataHealthAction,
  type DataHealthResponse,
} from './dataHealthModel'

export interface DataHealthPanelProps {
  data: DataHealthResponse | null
  loading: boolean
  previewLoading?: boolean
  error: string
  onViewEvidence: (targetDate: string | null) => void
  onSwitchToYesterday: (yesterdayBj: string) => void
  onObserveMonth: (targetMonth: string) => void
  onOpenMarketSettings: (symbol?: string | null) => void
  onRunTrialBackfill: (dateFrom?: string | null, dateTo?: string | null) => void
  onOpenImports: () => void
}

export function DataHealthPanel({
  data,
  loading,
  previewLoading = false,
  error,
  onViewEvidence,
  onSwitchToYesterday,
  onObserveMonth,
  onOpenMarketSettings,
  onRunTrialBackfill,
  onOpenImports,
}: DataHealthPanelProps) {
  const executeAction = (
    kind: string,
    opts?: {
      targetDate?: string | null
      targetMonth?: string | null
      symbol?: string | null
      dateFrom?: string | null
      dateTo?: string | null
    },
  ) => {
    switch (kind) {
      case 'view_evidence':
        onViewEvidence(opts?.targetDate ?? null)
        return
      case 'switch_to_yesterday':
        if (data?.yesterday_bj) {
          onSwitchToYesterday(opts?.targetDate || data.yesterday_bj)
        }
        return
      case 'observe_current_month':
        if (opts?.targetMonth || data?.to) {
          onObserveMonth((opts?.targetMonth || data?.to || '').slice(0, 7))
        }
        return
      case 'open_market_settings':
        onOpenMarketSettings(opts?.symbol ?? null)
        return
      case 'run_trial_backfill':
        onRunTrialBackfill(opts?.dateFrom ?? null, opts?.dateTo ?? null)
        return
      case 'open_imports':
        onOpenImports()
        return
      default:
        onOpenImports()
    }
  }

  const handleRowAction = (act: DataHealthAction) => {
    executeAction(act.action_kind, {
      targetDate: act.target_date,
      targetMonth: act.target_month,
      symbol: act.symbol,
      dateFrom: act.date_from ?? act.target_date ?? data?.from ?? null,
      dateTo: act.date_to ?? data?.to ?? null,
    })
  }

  const handleScopeAction = (item: BackfillActionItem) => {
    executeAction(item.action_kind, {
      targetDate: item.date_from,
      symbol: item.symbols?.[0] ?? null,
      dateFrom: item.date_from,
      dateTo: item.date_to,
    })
  }

  return (
    <section
      className="period-gap-panel"
      aria-label="数据健康与待办中心"
      style={{ marginTop: 14 }}
    >
      <div className="section-heading wrap-heading">
        <div>
          <h3>数据健康与待办中心</h3>
          <p className="muted" style={{ fontSize: 12, marginTop: 2 }}>
            逐账户展示账单核对边界、持仓期行情覆盖与并发待办（不以单一百分比掩盖不同原因，也不以最后成交日冒充已核对账期）。
          </p>
        </div>
        {data && (
          <span
            className="muted mono"
            style={{ fontSize: 11.5, overflowWrap: 'anywhere', wordBreak: 'break-word', maxWidth: '100%' }}
          >
            区间 {data.from} ~ {data.to} · {data.currency} · 映射摘要 {data.mapping_digest}
          </span>
        )}
      </div>

      {loading && !data && (
        <p className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>
          正在读取只读数据健康诊断…
        </p>
      )}

      {error && (
        <p className="muted" role="alert" style={{ fontSize: 12, marginTop: 8, color: '#b91c1c' }}>
          {error}
        </p>
      )}

      {data && (
        <>
          {/* Portfolio-level issues (kept strictly separate from per-account rows) */}
          {(data.portfolio_issues ?? []).length > 0 && (
            <div style={{ marginTop: 10 }} aria-label="全组合级待办提示">
              <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
                {(data.portfolio_issues ?? []).map((iss, idx) => (
                  <span
                    key={`${iss.code}-${idx}`}
                    className={`pill ${iss.severity === 'error' ? 'warn' : iss.severity === 'warn' ? 'warn' : ''}`}
                    title={iss.detail}
                  >
                    {iss.title}
                    {iss.date_from && iss.date_to
                      ? `（${iss.date_from === iss.date_to ? iss.date_from : `${iss.date_from} ~ ${iss.date_to}`}）`
                      : ''}
                  </span>
                ))}
              </div>
            </div>
          )}

          {/* Merged contiguous problem ranges with executable actions */}
          {(data.action_items ?? []).length > 0 && (
            <div style={{ marginTop: 10 }} aria-label="可执行待办清单">
              <ul style={{ margin: 0, paddingLeft: 18, fontSize: 12.5 }}>
                {(data.action_items ?? []).map((item, idx) => (
                  <li
                    key={`${item.issue_type}-${item.date_from || idx}-${idx}`}
                    style={{ marginBottom: 6, display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}
                  >
                    <span>
                      <b>{item.title}</b>
                      {item.date_from && item.date_to
                        ? `：${item.date_from === item.date_to ? item.date_from : `${item.date_from} ~ ${item.date_to}`}（${item.day_count} 天）`
                        : ''}
                      {(item.symbols ?? []).length > 0 ? ` · 标的：${(item.symbols ?? []).join('、')}` : ''}
                    </span>
                    <button
                      type="button"
                      className="secondary"
                      style={{ padding: '2px 8px', fontSize: 12 }}
                      disabled={item.action_kind === 'run_trial_backfill' && previewLoading}
                      onClick={() => handleScopeAction(item)}
                    >
                      {item.action_kind === 'run_trial_backfill' && previewLoading ? '试算中…' : item.action_label}
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {/* Per-account health rows */}
          {(data.rows ?? []).length === 0 ? (
            <p className="muted" style={{ fontSize: 12.5, marginTop: 10 }}>
              当前币种（{data.currency}）暂无可诊断账户记录。
            </p>
          ) : (
            <div style={{ marginTop: 10, display: 'grid', gap: 8 }} aria-label="逐账户健康状态">
              {(data.rows ?? []).map((row) => (
                <div
                  key={row.account_id}
                  className="period-backfill-preview"
                  style={{ marginTop: 0, padding: '10px 12px' }}
                >
                  <div className="action-group" style={{ flexWrap: 'wrap', justifyContent: 'space-between', gap: 8 }}>
                    <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
                      <b>{row.account_name}</b>
                      {row.platform && <span className="pill">{row.platform}</span>}
                      <span
                        className={`pill ${
                          row.statement_period_status === 'verified' ? 'green' : 'warn'
                        }`}
                      >
                        {formatStatementPeriodStatus(
                          row.statement_period_status,
                          row.statement_verified_until,
                        )}
                      </span>
                      <span
                        className={`pill ${
                          row.price_coverage_status === 'complete'
                            ? 'green'
                            : row.price_coverage_status === 'missing' || row.price_coverage_status === 'partial'
                              ? 'warn'
                              : ''
                        }`}
                      >
                        行情：{formatPriceCoverageStatus(
                          row.price_coverage_status,
                          row.price_covered_days ?? 0,
                          row.price_expected_days ?? 0,
                        )}
                      </span>
                    </div>
                    <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
                      {(row.actions ?? []).map((act, idx) => (
                        <button
                          key={`${row.account_id}-${act.action_kind}-${idx}`}
                          type="button"
                          className="secondary"
                          style={{ padding: '3px 9px', fontSize: 12 }}
                          disabled={act.action_kind === 'run_trial_backfill' && previewLoading}
                          onClick={() => handleRowAction(act)}
                        >
                          {act.action_kind === 'run_trial_backfill' && previewLoading ? '试算中…' : act.label}
                        </button>
                      ))}
                    </div>
                  </div>

                  {(row.issues ?? []).length > 0 && (
                    <ul className="muted" style={{ fontSize: 12, margin: '6px 0 0', paddingLeft: 18 }}>
                      {(row.issues ?? []).map((iss, idx) => (
                        <li key={`${row.account_id}-${iss.code}-${idx}`}>
                          <b>{iss.title}</b>：{iss.detail}
                        </li>
                      ))}
                    </ul>
                  )}

                  {(row.affected_metrics ?? []).length > 0 && (
                    <p className="muted" style={{ fontSize: 11.5, margin: '4px 0 0' }}>
                      受影响指标：{(row.affected_metrics ?? []).join('、')}
                    </p>
                  )}
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </section>
  )
}
