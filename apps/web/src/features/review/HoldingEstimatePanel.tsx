import type { components } from '../../api/generated/schema'

export type HoldingEstimateResponse = components['schemas']['HoldingEstimateResponse']

export interface HoldingEstimatePanelProps {
  data: HoldingEstimateResponse | null
  loading: boolean
  error: string
}

function fmtSigned(raw: string | null | undefined): string {
  if (raw == null || raw === '') return '—'
  const n = Number(raw)
  if (!Number.isFinite(n)) return raw
  if (n > 0) return `+${raw}`
  return raw
}

function fmtPct(raw: string | null | undefined): string {
  if (raw == null || raw === '') return '—'
  const n = Number(raw)
  if (!Number.isFinite(n)) return raw
  const pct = (n * 100).toFixed(2)
  return n > 0 ? `+${pct}%` : `${pct}%`
}

export function HoldingEstimatePanel({ data, loading, error }: HoldingEstimatePanelProps) {
  return (
    <section
      className="period-gap-panel"
      aria-label="持有期估算"
      style={{ marginTop: 14, maxWidth: '100%', boxSizing: 'border-box', overflowWrap: 'anywhere' }}
    >
      <div className="section-heading wrap-heading">
        <div>
          <h3>持有期估算与口径边界</h3>
          <p className="muted" style={{ fontSize: 12, marginTop: 2 }}>
            {data?.disclaimer ||
              '仅基于区间前可信持仓锚点与已确认收盘价计算价格变动金额，不计作实际净损益，不生成正式 TWR/MWR/净值回撤。'}
          </p>
        </div>
        {data && (
          <div className="action-group" style={{ flexWrap: 'wrap', gap: 6 }}>
            <span
              className={`pill ${
                data.report_status === 'reconciled'
                  ? 'green'
                  : data.report_status === 'holding_estimate'
                    ? 'warn'
                    : ''
              }`}
            >
              状态：{data.report_status_label}
            </span>
            <span className="pill">
              持仓依据：{data.holdings_basis_date || '无期初锚点'}
            </span>
            <span className="pill">
              价格截止：{data.price_as_of_date || '缺失'}
            </span>
            <span className="pill">
              账单核对至：{data.statement_verified_until || '未知'}
            </span>
          </div>
        )}
      </div>

      {loading && !data && (
        <p className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>
          正在计算只读持有期估算…
        </p>
      )}

      {error && (
        <p className="muted" role="alert" style={{ fontSize: 12, marginTop: 8, color: '#b91c1c' }}>
          {error}
        </p>
      )}

      {data && (
        <>
          <div className="period-breakdown-grid" style={{ marginTop: 10 }}>
            <div className="period-metric-tile">
              <span>已覆盖标的估算小计 ({data.currency})</span>
              <b>{fmtSigned(data.covered_estimate_subtotal)}</b>
              <small>
                已覆盖 {data.covered_symbol_count} 个 · 降级仅观察 {data.degraded_symbol_count} 个
              </small>
            </div>
            <div className="period-metric-tile">
              <span>已确认分红 / 利息</span>
              <b>
                {data.confirmed_flows.dividends ?? '未知'} / {data.confirmed_flows.interest ?? '未知'}
              </b>
              <small>仅列已确认流水，未知项不补零</small>
            </div>
            <div className="period-metric-tile">
              <span>已确认预扣税 / 手续费</span>
              <b>
                {data.confirmed_flows.withholding_tax ?? '未知'} / {data.confirmed_flows.fees ?? '未知'}
              </b>
              <small>未补账期间费用未知时保持留空</small>
            </div>
          </div>

          {data.actual_vs_estimate && (
            <div
              className="info-note"
              role="status"
              aria-label="补账后估算与实绩对比"
              style={{ marginTop: 10, fontSize: 12.5 }}
            >
              <b>补账后同范围对比</b>：持有期估算 {fmtSigned(data.actual_vs_estimate.estimated_price_pnl)}{' '}
              {data.currency} · 实绩净损益 {fmtSigned(data.actual_vs_estimate.actual_net_pnl)}{' '}
              {data.currency} · 持仓变化影响 {fmtSigned(data.actual_vs_estimate.holdings_change_impact)} ·
              已确认分红/费用 {fmtSigned(data.actual_vs_estimate.confirmed_dividends_and_fees)} · 未解释差额{' '}
              {fmtSigned(data.actual_vs_estimate.unexplained_diff)}
            </div>
          )}

          {(data.unconfirmed_items ?? []).length > 0 && (
            <ul className="muted" style={{ fontSize: 12, margin: '8px 0 0', paddingLeft: 18 }}>
              {(data.unconfirmed_items ?? []).map((u, i) => (
                <li key={`${u}-${i}`}>{u}</li>
              ))}
            </ul>
          )}

          {(data.missing_symbols ?? []).length > 0 && (
            <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
              缺价或待核映射标的：{(data.missing_symbols ?? []).join('、')}（未计入已覆盖小计）
            </p>
          )}

          {(data.items ?? []).length > 0 && (
            <div className="table-scroll" style={{ marginTop: 10 }}>
              <table>
                <thead>
                  <tr>
                    <th>账户 / 标的</th>
                    <th>状态</th>
                    <th>数量（起→止）</th>
                    <th>收盘价（锚点→末日）</th>
                    <th>涨跌幅</th>
                    <th>价格贡献估算</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  {(data.items ?? []).map((it, idx) => (
                    <tr key={`${it.account_id}-${it.symbol}-${idx}`}>
                      <td>
                        <b>{it.symbol}</b>
                        {it.provider_symbol && it.provider_symbol !== it.symbol && (
                          <span className="muted"> → {it.provider_symbol}</span>
                        )}
                        <div className="muted" style={{ fontSize: 11.5 }}>
                          {it.account_name}
                        </div>
                      </td>
                      <td>
                        <span className={`pill ${it.status === 'estimated' ? 'green' : 'warn'}`}>
                          {it.status === 'estimated' ? '估算可用' : '仅观察'}
                        </span>
                      </td>
                      <td className="mono">
                        {it.start_quantity ?? '—'} → {it.end_quantity ?? '—'}
                      </td>
                      <td className="mono">
                        {it.anchor_close ?? '—'} → {it.end_close ?? '—'}
                      </td>
                      <td className="mono">{fmtPct(it.price_change_pct)}</td>
                      <td className="mono">
                        <b>{fmtSigned(it.estimated_price_pnl)}</b>
                      </td>
                      <td style={{ fontSize: 12 }}>
                        {(it.notes ?? []).length > 0 ? (it.notes ?? []).join('；') : '—'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  )
}
