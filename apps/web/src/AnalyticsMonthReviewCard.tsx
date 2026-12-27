import { useCallback, useMemo, useRef, useState } from 'react'
import { api } from './api'
import type { components } from './api/generated/schema'
import { formatFlexibleNumber } from './holdings'

type CoverageResponse = components['schemas']['CoverageResponse']
type AttributionResponse = components['schemas']['AttributionResponse']
type AnalyticsStatus = AttributionResponse['status']

const STATUS_LABELS: Record<AnalyticsStatus, string> = {
  complete: '完整对平',
  partial: '部分可用',
  unavailable: '暂不可用',
  error: '查询异常',
}

const METRIC_LABELS: Record<string, string> = {
  net_pnl: '净损益',
  net_flow: '外部净流',
  dividends: '分红',
  trade_fees: '交易费用',
  standalone_fees: '独立费用',
  withholding_tax: '预扣税',
}

function monthBounds(monthStr: string): { from: string; to: string } {
  const [y, m] = monthStr.split('-').map(Number)
  const lastDay = new Date(Date.UTC(y || 2026, m || 1, 0)).getUTCDate()
  return {
    from: `${monthStr}-01`,
    to: `${monthStr}-${String(lastDay).padStart(2, '0')}`,
  }
}

function signedMoney(val: string | null | undefined, digits = 2): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const formatted = formatFlexibleNumber(val, digits)
  return n > 0 ? `+${formatted}` : formatted
}

function pnlTone(val: string | null | undefined): string {
  if (val == null || val === '') return ''
  const n = Number(val)
  if (!Number.isFinite(n) || n === 0) return ''
  return n > 0 ? 'up' : 'down'
}

export function AnalyticsMonthReviewCard({
  month,
  availableCurrencies,
  fallbackCurrency,
  onError,
}: {
  month: string
  availableCurrencies: string[]
  fallbackCurrency: string
  onError: (msg: string) => void
}) {
  const currencyOptions = useMemo(() => {
    const unique = Array.from(
      new Set(
        [...availableCurrencies, fallbackCurrency]
          .map((c) => String(c || '').trim().toUpperCase())
          .filter((c) => /^[A-Z]{2,10}$/.test(c)),
      ),
    )
    return unique.length ? unique : ['USD']
  }, [availableCurrencies, fallbackCurrency])

  const [selectedCurrency, setSelectedCurrency] = useState<string>(() => currencyOptions[0])
  const currency = currencyOptions.includes(selectedCurrency) ? selectedCurrency : currencyOptions[0]
  const scopeKey = `${month}|${currency}`

  const [loadingScopeKey, setLoadingScopeKey] = useState<string | null>(null)
  const [result, setResult] = useState<{
    scopeKey: string
    coverage: CoverageResponse
    attribution: AttributionResponse
  } | null>(null)
  const [showEvidenceKey, setShowEvidenceKey] = useState<string | null>(null)
  const reqSeqRef = useRef(0)

  const bounds = useMemo(() => monthBounds(month), [month])

  const runQuery = useCallback(async () => {
    const seq = ++reqSeqRef.current
    const targetScopeKey = scopeKey
    setLoadingScopeKey(targetScopeKey)
    try {
      const baseQs = new URLSearchParams({
        from: bounds.from,
        to: bounds.to,
        currency,
      })
      const cov = await api<CoverageResponse>(`/analytics/coverage?${baseQs.toString()}`)
      if (seq !== reqSeqRef.current) return
      const attrQs = new URLSearchParams({
        from: bounds.from,
        to: bounds.to,
        currency,
        snapshot_id: cov.snapshot_id,
      })
      const attr = await api<AttributionResponse>(`/analytics/attribution?${attrQs.toString()}`)
      if (seq !== reqSeqRef.current) return
      setResult({ scopeKey: targetScopeKey, coverage: cov, attribution: attr })
    } catch (e) {
      if (seq === reqSeqRef.current) {
        onError(e instanceof Error ? e.message : '读取原币月度对账失败')
      }
    } finally {
      if (seq === reqSeqRef.current) {
        setLoadingScopeKey((prev) => (prev === targetScopeKey ? null : prev))
      }
    }
  }, [bounds.from, bounds.to, currency, onError, scopeKey])

  const loading = loadingScopeKey === scopeKey
  const scopedResult = result && result.scopeKey === scopeKey ? result : null
  const coverageResp = scopedResult?.coverage ?? null
  const attrResp = scopedResult?.attribution ?? null
  const activeResp = attrResp ?? coverageResp
  const showEvidence = showEvidenceKey === scopeKey
  const warnings = activeResp?.warnings ?? []
  const missingDates = coverageResp?.data.missing_dates ?? []
  const evidenceRefs = attrResp?.evidence_refs ?? []

  return (
    <section className="card" aria-label="原币月度覆盖与对账">
      <div className="section-heading">
        <div>
          <h2>原币月度覆盖与对账（只读快照）</h2>
          <p className="muted" style={{ marginTop: 4, fontSize: 12 }}>
            按需查询全组合单币种在 {bounds.from} 至 {bounds.to} 的日历覆盖度、期初/期末对账与账本分项证据，不触发写入或外部抓取。
          </p>
        </div>
        <div className="action-group">
          <label className="pnl-cal-select-label">
            原币种
            <select
              aria-label="原币月度对账币种"
              value={currency}
              onChange={(e) => setSelectedCurrency(e.target.value)}
              disabled={loading}
            >
              {currencyOptions.map((c) => (
                <option key={c} value={c}>{c}</option>
              ))}
            </select>
          </label>
          <button
            type="button"
            className="secondary"
            disabled={loading}
            onClick={() => void runQuery()}
          >
            {loading ? '查询中…' : activeResp ? '重新快照查询' : '查询原币对账'}
          </button>
        </div>
      </div>

      {activeResp && (
        <div style={{ marginTop: 12 }}>
          <div className="action-group" style={{ flexWrap: 'wrap', marginBottom: 10 }}>
            <span className={`pill ${activeResp.status === 'complete' ? 'green' : ''}`}>
              {STATUS_LABELS[activeResp.status]}
            </span>
            <span className="pill">
              覆盖 {activeResp.coverage.covered_days}/{activeResp.coverage.expected_days} 天
            </span>
            <span className="pill">
              {activeResp.quality.reconciled ? '已对平' : '未对平'}
            </span>
            {activeResp.quality.estimated && <span className="pill">含估算</span>}
            {activeResp.quality.stale && <span className="pill">版本滞后</span>}
            <span className="muted" style={{ fontSize: 12 }}>
              快照 {activeResp.snapshot_id} · 账本版本{' '}
              {activeResp.quality.ledger_version != null
                ? `v${activeResp.quality.ledger_version}`
                : '缺失'}
            </span>
          </div>

          {attrResp && (
            <div className="pnl-cal-reconcile-strip">
              <div>
                <small className="muted">期初总值</small>
                <b>{attrResp.data.opening != null ? formatFlexibleNumber(attrResp.data.opening, 2) : '—'}</b>
              </div>
              <span className="muted">+</span>
              <div>
                <small className="muted">外部净流</small>
                <b>{signedMoney(attrResp.data.net_flow, 2)}</b>
              </div>
              <span className="muted">+</span>
              <div>
                <small className="muted">区间净损益</small>
                <b className={pnlTone(attrResp.data.net_pnl)}>{signedMoney(attrResp.data.net_pnl, 2)}</b>
              </div>
              <span className="muted">=</span>
              <div>
                <small className="muted">期末总值</small>
                <b>
                  {attrResp.data.closing != null ? `${formatFlexibleNumber(attrResp.data.closing, 2)} ${attrResp.currency}` : '—'}
                </b>
              </div>
              <div className="pnl-cal-reconcile-split">
                <span>价格损益 <b className={pnlTone(attrResp.data.price_pnl)}>{signedMoney(attrResp.data.price_pnl, 2)}</b></span>
                <span>分红 <b>{attrResp.data.dividends != null ? formatFlexibleNumber(attrResp.data.dividends, 2) : '—'}</b></span>
                <span>交易费用 <b>{attrResp.data.trade_fees != null ? formatFlexibleNumber(attrResp.data.trade_fees, 2) : '—'}</b></span>
                <span>独立费用 <b>{attrResp.data.standalone_fees != null ? formatFlexibleNumber(attrResp.data.standalone_fees, 2) : '—'}</b></span>
                <span>预扣税 <b>{attrResp.data.withholding_tax != null ? formatFlexibleNumber(attrResp.data.withholding_tax, 2) : '—'}</b></span>
                {attrResp.data.reconcile_diff != null && (
                  <span>对账差额 <b>{signedMoney(attrResp.data.reconcile_diff, 4)}</b></span>
                )}
              </div>
            </div>
          )}

          {warnings.length > 0 && (
            <div className="info-note" role="status" style={{ marginTop: 10 }}>
              {warnings.join(' ')}
            </div>
          )}

          {missingDates.length > 0 && (
            <p className="muted" style={{ marginTop: 8, fontSize: 12 }}>
              缺失日期（{missingDates.length} 天）：
              {missingDates.slice(0, 10).join('、')}
              {missingDates.length > 10 ? ' 等' : ''}
            </p>
          )}

          {attrResp && evidenceRefs.length > 0 && (
            <div style={{ marginTop: 10 }}>
              <button
                type="button"
                className="text-button"
                onClick={() => setShowEvidenceKey((prev) => (prev === scopeKey ? null : scopeKey))}
              >
                {showEvidence ? '收起对账证据' : `查看对账证据 (${evidenceRefs.length})`}
              </button>
              {showEvidence && (
                <div className="table-scroll" style={{ marginTop: 8 }}>
                  <table>
                    <thead>
                      <tr>
                        <th>证据编号</th>
                        <th>日期</th>
                        <th>指标</th>
                        <th>金额 ({attrResp.currency})</th>
                        <th>说明</th>
                      </tr>
                    </thead>
                    <tbody>
                      {evidenceRefs.map((ref) => (
                        <tr key={ref.id}>
                          <td className="mono">{ref.id}</td>
                          <td className="mono">{ref.date || `${bounds.from} ~ ${bounds.to}`}</td>
                          <td>{METRIC_LABELS[ref.metric] || ref.metric}</td>
                          <td className={pnlTone(ref.amount)}>{signedMoney(ref.amount, 2)}</td>
                          <td className="muted">{ref.note || ref.kind}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </section>
  )
}
