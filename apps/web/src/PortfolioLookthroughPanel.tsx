import { useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from './api'
import type { components } from './api/generated/schema'
import { formatFlexibleNumber, formatPct, formatSigned, pnlClass, type InsightAsset } from './holdings'
import { qk } from './queries'

type LookthroughResponse = components['schemas']['LookthroughResponse']
type MultiAssetScenarioResponse = components['schemas']['MultiAssetScenarioResponse']
type VolatilityResponse = components['schemas']['VolatilityResponse']
type ConstituentImportResponse = components['schemas']['ConstituentImportResponse']
type ScenarioMode = 'actual' | 'lookthrough'

type Props = {
  ownerKey: string
  currency: string
  actualAssets: InsightAsset[]
}

const SAMPLE_CSV = `parent_key,child_key,child_symbol,child_name,weight,report_date,disclosed_at
etf:US:USD:SPY,stock:US:USD:AAPL,AAPL,Apple Inc.,7.1%,2026-09-30,2026-10-15T00:00:00Z
etf:US:USD:SPY,stock:US:USD:MSFT,MSFT,Microsoft Corp.,6.5%,2026-09-30,2026-10-15T00:00:00Z`

function fmtPctRatio(val: string | null | undefined, signed = false): string {
  if (val == null || val === '') return '—'
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const p = n * 100
  return `${signed && p > 0 ? '+' : ''}${p.toFixed(2)}%`
}

export function PortfolioLookthroughPanel({ ownerKey, currency, actualAssets }: Props) {
  const queryClient = useQueryClient()
  const [asOfDate, setAsOfDate] = useState('')
  const [importOpen, setImportOpen] = useState(false)
  const [csvText, setCsvText] = useState('')
  const [importSource, setImportSource] = useState('user_csv')
  const [importBusy, setImportBusy] = useState(false)
  const [importError, setImportError] = useState('')
  const [importResult, setImportResult] = useState<ConstituentImportResponse | null>(null)

  const [scenarioMode, setScenarioMode] = useState<ScenarioMode>('actual')
  const [selectedTarget, setSelectedTarget] = useState('')
  const [shockPctInput, setShockPctInput] = useState('-10')
  const [shocksByScope, setShocksByScope] = useState<{
    scope: string
    items: Array<{ target_key: string; label: string; shock_pct: string }>
  }>({ scope: '', items: [] })
  const [scenarioState, setScenarioState] = useState<{
    scope: string
    busy: boolean
    error: string
    result: MultiAssetScenarioResponse | null
  }>({ scope: '', busy: false, error: '', result: null })

  const scenarioScope = `${currency}|${scenarioMode}|${asOfDate}`
  const activeShocks = useMemo(
    () => (shocksByScope.scope === scenarioScope ? shocksByScope.items : []),
    [scenarioScope, shocksByScope],
  )
  const activeScenario = scenarioState.scope === scenarioScope ? scenarioState : null

  const lookthroughQuery = useQuery({
    queryKey: qk.analyticsLookthrough(ownerKey, currency, asOfDate),
    enabled: Boolean(currency),
    queryFn: () => {
      const qs = new URLSearchParams({ currency })
      if (asOfDate) qs.set('as_of', asOfDate)
      return api<LookthroughResponse>(`/analytics/lookthrough?${qs.toString()}`)
    },
  })

  const volatilityQuery = useQuery({
    queryKey: qk.analyticsVolatility(ownerKey, currency),
    enabled: Boolean(currency),
    queryFn: () => {
      const qs = new URLSearchParams({ currency })
      return api<VolatilityResponse>(`/analytics/volatility?${qs.toString()}`)
    },
  })

  const lt = lookthroughQuery.data ?? null
  const vol = volatilityQuery.data ?? null

  const targetOptions = useMemo(() => {
    if (scenarioMode === 'actual') {
      return actualAssets
        .filter((a) => a.known_value != null && Number(a.known_value) > 0)
        .map((a) => ({
          key: a.key,
          label: `${a.symbol}（${formatFlexibleNumber(a.known_value, 2)} ${currency}）`,
        }))
    }
    const expOpts = (lt?.exposures ?? []).map((e) => ({
      key: e.key,
      label: `${e.symbol}${e.name && e.name !== e.symbol ? ` · ${e.name}` : ''}（${formatFlexibleNumber(e.total_value, 2)} ${currency}）`,
    }))
    const undisMap = new Map<string, { sym: string; val: number }>()
    for (const u of lt?.undisclosed_items ?? []) {
      const v = Number(u.undisclosed_value)
      if (!Number.isFinite(v) || v <= 0) continue
      const prev = undisMap.get(u.parent_key)
      undisMap.set(u.parent_key, { sym: u.parent_symbol, val: (prev?.val ?? 0) + v })
    }
    const undisOpts = Array.from(undisMap.entries()).map(([pk, info]) => ({
      key: `undisclosed:${pk}`,
      label: `${info.sym} 未披露份额（${formatFlexibleNumber(String(info.val), 2)} ${currency}）`,
    }))
    return [...expOpts, ...undisOpts]
  }, [actualAssets, currency, lt?.exposures, lt?.undisclosed_items, scenarioMode])

  const effectiveTargetKey = useMemo(() => {
    if (selectedTarget && targetOptions.some((t) => t.key === selectedTarget)) return selectedTarget
    return targetOptions[0]?.key ?? ''
  }, [selectedTarget, targetOptions])

  const handleAddShock = () => {
    if (!effectiveTargetKey) return
    const opt = targetOptions.find((t) => t.key === effectiveTargetKey)
    const trimmed = shockPctInput.trim()
    if (!trimmed) return
    setShocksByScope((prev) => {
      const base = prev.scope === scenarioScope ? prev.items : []
      const filtered = base.filter((it) => it.target_key !== effectiveTargetKey)
      return {
        scope: scenarioScope,
        items: [
          ...filtered,
          { target_key: effectiveTargetKey, label: opt?.label ?? effectiveTargetKey, shock_pct: trimmed },
        ],
      }
    })
  }

  const handleRemoveShock = (targetKey: string) => {
    setShocksByScope((prev) => ({
      scope: scenarioScope,
      items: (prev.scope === scenarioScope ? prev.items : []).filter((it) => it.target_key !== targetKey),
    }))
  }

  const handleRunMultiScenario = async () => {
    const scope = scenarioScope
    const shocksToRun = activeShocks.length
      ? activeShocks.map((s) => ({ target_key: s.target_key, shock_pct: s.shock_pct }))
      : effectiveTargetKey
        ? [{ target_key: effectiveTargetKey, shock_pct: shockPctInput.trim() || '-10' }]
        : []
    if (!shocksToRun.length) return
    setScenarioState({ scope, busy: true, error: '', result: null })
    try {
      const res = await api<MultiAssetScenarioResponse>('/analytics/scenario', {
        currency,
        mode: scenarioMode,
        as_of: asOfDate || undefined,
        shocks: shocksToRun,
        include_cash_shock: false,
      })
      setScenarioState({ scope, busy: false, error: '', result: res })
    } catch (e) {
      setScenarioState({
        scope,
        busy: false,
        error: e instanceof Error ? e.message : '多资产情景测算失败',
        result: null,
      })
    }
  }

  const handleImportCsv = async () => {
    if (!csvText.trim()) {
      setImportError('请先粘贴成分披露 CSV 内容。')
      return
    }
    setImportBusy(true)
    setImportError('')
    setImportResult(null)
    try {
      const res = await api<ConstituentImportResponse>('/analytics/constituents/import', {
        csv_text: csvText,
        source: importSource.trim() || 'user_csv',
        version: 1,
        replace_existing: true,
      })
      setImportResult(res)
      await queryClient.invalidateQueries({ queryKey: ['owner', ownerKey, 'analytics-lookthrough'] })
    } catch (e) {
      setImportError(e instanceof Error ? e.message : '私有成分导入失败')
    } finally {
      setImportBusy(false)
    }
  }

  const volSeriesList = useMemo(() => {
    const list = []
    if (vol?.portfolio_series) list.push(vol.portfolio_series)
    if (vol?.asset_series?.length) list.push(...vol.asset_series)
    return list
  }, [vol])

  return (
    <div className="a5-panels-stack">
      {/* 1. Look-Through Exposure & Proxy Associations */}
      <section className="card" aria-label="成分穿透与代理关联">
        <div className="section-heading wrap-heading">
          <div>
            <span className="eyebrow">LOOK-THROUGH EXPOSURE</span>
            <h2>底层成分穿透（{currency}）</h2>
          </div>
          <div className="action-group" style={{ flexWrap: 'wrap' }}>
            <label className="pnl-cal-select-label">
              截至披露日
              <input
                type="date"
                aria-label="穿透披露截至日期"
                value={asOfDate}
                onChange={(e) => setAsOfDate(e.target.value)}
              />
            </label>
            <button
              type="button"
              className="secondary"
              onClick={() => setImportOpen((v) => !v)}
            >
              {importOpen ? '收起私有 CSV 导入' : '导入私有成分 CSV'}
            </button>
          </div>
        </div>

        {importOpen && (
          <div className="period-gap-panel" style={{ marginBottom: 12, background: '#f8fafc', borderColor: '#cbd5e1' }}>
            <div className="section-heading wrap-heading">
              <b>导入私有成分 CSV（仅当前用户可见）</b>
              <button
                type="button"
                className="text-button"
                onClick={() => setCsvText(SAMPLE_CSV)}
              >
                填入示例模板
              </button>
            </div>
            <p className="muted" style={{ fontSize: 12, margin: '4px 0 8px' }}>
              支持列：<code>parent_key,child_key,child_symbol,child_name,weight,report_date,disclosed_at</code>。
              自动校验权重范围、重复行、自循环与总权重 ≤ 100%；不足 100% 部分显式单列为未披露份额。
            </p>
            <textarea
              aria-label="私有成分 CSV 内容"
              rows={4}
              style={{ width: '100%', fontFamily: 'var(--font-num)', fontSize: 12, padding: 8, borderRadius: 8, border: '1px solid var(--border-strong)' }}
              placeholder={SAMPLE_CSV}
              value={csvText}
              onChange={(e) => setCsvText(e.target.value)}
            />
            <div className="action-group" style={{ marginTop: 8, flexWrap: 'wrap', justifyContent: 'space-between' }}>
              <label className="pnl-cal-select-label">
                来源标识
                <input
                  type="text"
                  value={importSource}
                  onChange={(e) => setImportSource(e.target.value)}
                  style={{ height: 32, padding: '0 8px', borderRadius: 6, border: '1px solid var(--border-strong)' }}
                />
              </label>
              <button
                type="button"
                className="primary"
                disabled={importBusy}
                onClick={() => void handleImportCsv()}
              >
                {importBusy ? '校验并导入中…' : '校验并导入私有成分'}
              </button>
            </div>
            {importError && (
              <p className="muted" role="alert" style={{ color: '#b91c1c', fontSize: 12, margin: '6px 0 0' }}>
                {importError}
              </p>
            )}
            {importResult && (
              <p className="muted" role="status" style={{ color: '#065f46', fontSize: 12, margin: '6px 0 0' }}>
                已导入 {importResult.imported_rows} 条私有成分记录（{importResult.batches.length} 个披露批次）。
                {importResult.warnings.join(' ')}
              </p>
            )}
          </div>
        )}

        {lookthroughQuery.isPending && !lt && (
          <div className="loading">正在按只读快照解析 {currency} 持仓底层成分…</div>
        )}

        {lt && (
          <>
            <div className="period-trade-summary-strip">
              <span>
                持仓时点 <b>{lt.holdings_as_of || lt.as_of.slice(0, 10)}</b>（
                {lt.holdings_source === 'current_portfolio'
                  ? '当前持仓'
                  : lt.holdings_source === 'daily_calendar'
                    ? '历史日历快照'
                    : lt.holdings_source === 'historical_replay'
                      ? '历史账本重放'
                      : '历史持仓不可恢复'}
                ）
              </span>
              <span>已披露穿透 <b>{formatFlexibleNumber(lt.known_exposure_value, 2)} {currency}</b>（{fmtPctRatio(lt.known_exposure_ratio)}）</span>
              <span>未披露/未知份额 <b>{formatFlexibleNumber(lt.undisclosed_value, 2)} {currency}</b>（{fmtPctRatio(lt.undisclosed_ratio)}）</span>
              <span className={`pill ${lt.weight_conserved ? 'green' : 'warn'}`}>
                {lt.weight_conserved ? '权重守恒 · 去重核平' : '权重存在偏差'}
              </span>
              {lt.disclosures_used.length > 0 && (
                <span className="pill">命中披露 {lt.disclosures_used.length} 份</span>
              )}
              {lt.cycles_detected.length > 0 && (
                <span className="pill warn">阻断循环 {lt.cycles_detected.length} 处</span>
              )}
              {lt.depth_limited_keys.length > 0 && (
                <span className="pill warn">深度截断 {lt.depth_limited_keys.length} 项</span>
              )}
            </div>

            {!lt.historical_holdings_available ? (
              <div className="info-note period-warning-note" role="status" style={{ marginTop: 10 }}>
                <b>历史持仓不可恢复：</b>
                {lt.warnings.join(' ') || `无法恢复 ${lt.holdings_as_of} 的历史持仓，已停止展示，未用当前持仓替代历史结果。`}
              </div>
            ) : lt.exposures.length > 0 ? (
              <div className="table-scroll" style={{ marginTop: 10 }}>
                <table>
                  <thead>
                    <tr>
                      <th>底层标的</th>
                      <th>直接持仓</th>
                      <th>穿透持仓</th>
                      <th>合计暴露 ({currency})</th>
                      <th>占全组合</th>
                      <th>来源路径</th>
                    </tr>
                  </thead>
                  <tbody>
                    {lt.exposures.slice(0, 15).map((exp) => (
                      <tr key={exp.key}>
                        <td>
                          <b>{exp.symbol}</b>
                          {exp.name && exp.name !== exp.symbol && (
                            <small className="muted" style={{ display: 'block' }}>{exp.name}</small>
                          )}
                        </td>
                        <td className="mono">{formatFlexibleNumber(exp.direct_value, 2)}</td>
                        <td className="mono">{formatFlexibleNumber(exp.lookthrough_value, 2)}</td>
                        <td className="mono"><b>{formatFlexibleNumber(exp.total_value, 2)}</b></td>
                        <td className="mono">{fmtPctRatio(exp.weight_of_portfolio)}</td>
                        <td className="muted" style={{ fontSize: 11.5 }}>
                          {exp.paths
                            .slice(0, 3)
                            .map((p) =>
                              p.is_direct
                                ? '直持'
                                : `经 ${p.holding_symbol} (${fmtPctRatio(p.effective_weight)})`,
                            )
                            .join(' + ')}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>
                当前币种暂无已估值持仓可供穿透。
              </p>
            )}

            {lt.undisclosed_items.length > 0 && (
              <div className="info-note" style={{ marginTop: 10 }}>
                <b>未披露份额明细：</b>
                {lt.undisclosed_items
                  .map(
                    (u) =>
                      `${u.parent_symbol} 剩余 ${fmtPctRatio(u.undisclosed_weight)}（${formatFlexibleNumber(u.undisclosed_value, 2)} ${currency}${u.report_date ? `，报告期 ${u.report_date}` : ''}）`,
                  )
                  .join('；')}
              </div>
            )}

            {lt.proxy_associations.length > 0 && (
              <div className="info-note" style={{ marginTop: 10 }}>
                <b>估值代理关联（非实际持有权重）：</b>
                {lt.proxy_associations
                  .map(
                    (p) =>
                      `${p.holding_symbol} → 代理 ${p.proxy_symbol}${p.proxy_ratio ? `（系数 ${p.proxy_ratio}）` : ''} [${p.has_actual_disclosure ? '已有独立成分披露' : '仅作关联展示，未折算权重'}]`,
                  )
                  .join('；')}
              </div>
            )}

            {lt.historical_holdings_available && lt.warnings.length > 0 && (
              <div className="info-note period-warning-note" style={{ marginTop: 10 }}>
                {lt.warnings.join(' ')}
              </div>
            )}

            <div className="card-foot">
              每只 ETF 仅使用各自独立可核验的成分披露（不跨基金共用权重），缺少披露的基金明确单列为未知份额；历史穿透严格对齐同一时点的历史持仓与披露时间（disclosed_at），不可恢复时不以当前持仓替代。
            </div>
          </>
        )}
      </section>

      {/* 2. Multi-Asset Scenario Simulation (Actual vs Look-Through, Single Shock per Principal) */}
      <section className="card" aria-label="多资产情景模拟">
        <div className="section-heading wrap-heading">
          <div>
            <span className="eyebrow">MULTI-ASSET SCENARIO SIMULATION</span>
            <h2>多资产情景模拟（{currency}）</h2>
          </div>
          <div className="action-group" role="group" aria-label="情景模拟口径" style={{ flexWrap: 'wrap' }}>
            <button
              type="button"
              className={`preset-btn ${scenarioMode === 'actual' ? 'active' : ''}`}
              onClick={() => setScenarioMode('actual')}
            >
              实际持仓口径
            </button>
            <button
              type="button"
              className={`preset-btn ${scenarioMode === 'lookthrough' ? 'active' : ''}`}
              onClick={() => setScenarioMode('lookthrough')}
            >
              穿透口径
            </button>
            <span className="pill green">同一本金仅冲击一次 · 现金默认不动</span>
          </div>
        </div>

        <div className="scenario-controls" style={{ marginTop: 10 }}>
          <label>
            选择冲击目标（{scenarioMode === 'actual' ? '实际持仓' : '穿透后底层/叶节点'}）
            <select
              aria-label="多资产冲击目标"
              value={effectiveTargetKey}
              onChange={(e) => setSelectedTarget(e.target.value)}
            >
              {targetOptions.map((o) => (
                <option key={o.key} value={o.key}>
                  {o.label}
                </option>
              ))}
            </select>
          </label>
          <label>
            假设涨跌幅（%，−100 至 +500）
            <div className="shock-input-row">
              <input
                type="text"
                inputMode="decimal"
                aria-label="多资产涨跌幅百分比"
                value={shockPctInput}
                onChange={(e) => setShockPctInput(e.target.value)}
              />
              <span>%</span>
            </div>
          </label>
          <div className="action-group" style={{ flexWrap: 'wrap' }}>
            <button
              type="button"
              className="secondary"
              disabled={!effectiveTargetKey}
              onClick={handleAddShock}
            >
              加入情景清单
            </button>
            <button
              type="button"
              className="primary"
              disabled={Boolean(activeScenario?.busy) || (!activeShocks.length && !effectiveTargetKey)}
              onClick={() => void handleRunMultiScenario()}
            >
              {activeScenario?.busy ? '测算中…' : '运行多资产情景测算'}
            </button>
          </div>
        </div>

        {activeShocks.length > 0 && (
          <div className="action-group" style={{ flexWrap: 'wrap', marginBottom: 10 }}>
            {activeShocks.map((s) => (
              <span key={s.target_key} className="pill">
                {s.label}：{Number(s.shock_pct) > 0 ? `+${s.shock_pct}%` : `${s.shock_pct}%`}
                <button
                  type="button"
                  aria-label={`移除 ${s.target_key}`}
                  style={{ marginLeft: 6, border: 'none', background: 'transparent', cursor: 'pointer' }}
                  onClick={() => handleRemoveShock(s.target_key)}
                >
                  ×
                </button>
              </span>
            ))}
          </div>
        )}

        {activeScenario?.error && (
          <div className="toast error" role="alert" style={{ marginTop: 8 }}>
            {activeScenario.error}
          </div>
        )}

        {activeScenario?.result && (
          <div style={{ marginTop: 10 }}>
            <div className="scenario-result-grid">
              <div className="scenario-metric">
                <span>组合预计变动金额</span>
                <strong className={pnlClass(activeScenario.result.total_delta)}>
                  {formatSigned(activeScenario.result.total_delta, 2)} <small>{currency}</small>
                </strong>
                <small>口径：{activeScenario.result.mode === 'actual' ? '实际持仓' : '底层穿透'}</small>
              </div>
              <div className="scenario-metric">
                <span>对已估值持仓影响</span>
                <strong className={pnlClass(activeScenario.result.portfolio_impact_pct)}>
                  {activeScenario.result.portfolio_impact_pct != null
                    ? formatPct(activeScenario.result.portfolio_impact_pct, true)
                    : '—'}
                </strong>
                <small>
                  含现金影响：
                  {activeScenario.result.total_with_cash_impact_pct != null
                    ? formatPct(activeScenario.result.total_with_cash_impact_pct, true)
                    : '—'}
                </small>
              </div>
              <div className="scenario-metric">
                <span>测算后持仓总值（含现金）</span>
                <strong>
                  {formatFlexibleNumber(activeScenario.result.post_total_with_cash, 2)} <small>{currency}</small>
                </strong>
                <small>
                  现金 {formatFlexibleNumber(activeScenario.result.base_cash, 2)} {currency}（默认不动）
                </small>
              </div>
            </div>
            <div className="table-scroll" style={{ marginTop: 10 }}>
              <table>
                <thead>
                  <tr>
                    <th>本金分桶</th>
                    <th>基准市值</th>
                    <th>假设冲击</th>
                    <th>预计变动</th>
                    <th>测算后市值</th>
                  </tr>
                </thead>
                <tbody>
                  {activeScenario.result.buckets.map((b) => (
                    <tr key={b.target_key}>
                      <td><b>{b.label}</b></td>
                      <td className="mono">{formatFlexibleNumber(b.base_value, 2)}</td>
                      <td className="mono">{b.shocked ? `${Number(b.shock_pct) > 0 ? '+' : ''}${b.shock_pct}%` : '0%'}</td>
                      <td className={`mono ${pnlClass(b.delta)}`}>{formatSigned(b.delta, 2)}</td>
                      <td className="mono">{formatFlexibleNumber(b.post_value, 2)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="muted" style={{ fontSize: 11.5, margin: '6px 0 0' }}>
              {activeScenario.result.disclosure}
            </p>
          </div>
        )}
      </section>

      {/* 3. Past 250-Valid-Trading-Day Volatility Background (Facts Only) */}
      <section className="card" aria-label="波动背景">
        <div className="section-heading wrap-heading">
          <div>
            <span className="eyebrow">250-TRADING-DAY VOLATILITY CONTEXT</span>
            <h2>历史波动背景（{currency}）</h2>
          </div>
          <span className="pill">
            窗口 {vol?.window_trading_days ?? 250} 个有效交易日 · 仅展示统计事实
          </span>
        </div>

        {volatilityQuery.isPending && !vol && (
          <div className="loading">正在读取本地缓存的历史波动率样本…</div>
        )}

        {vol && (
          <>
            {volSeriesList.length > 0 ? (
              <div className="table-scroll" style={{ marginTop: 10 }}>
                <table>
                  <thead>
                    <tr>
                      <th>序列</th>
                      <th>窗口 / 有效样本</th>
                      <th>近 20 日年化波动</th>
                      <th>250 日波动分位</th>
                      <th>20 日波动区间（低/中/高）</th>
                      <th>统计说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    {volSeriesList.map((s) => (
                      <tr key={s.key}>
                        <td>
                          <b>{s.label}</b>
                          {s.price_basis && (
                            <small className="muted" style={{ display: 'block' }}>{s.price_basis}</small>
                          )}
                        </td>
                        <td className="mono">
                          {s.sample_size} / {s.window_trading_days} 天
                          {s.window_start_date && s.as_of_date && (
                            <small className="muted" style={{ display: 'block' }}>
                              {s.window_start_date} ~ {s.as_of_date}
                            </small>
                          )}
                        </td>
                        <td className="mono">{fmtPctRatio(s.current_vol_20d)}</td>
                        <td className="mono">
                          {s.percentile_250d != null ? `${s.percentile_250d}%` : <span className="muted">样本不足</span>}
                        </td>
                        <td className="mono">
                          {s.min_vol_20d && s.median_vol_20d && s.max_vol_20d
                            ? `${fmtPctRatio(s.min_vol_20d)} / ${fmtPctRatio(s.median_vol_20d)} / ${fmtPctRatio(s.max_vol_20d)}`
                            : '—'}
                        </td>
                        <td className="muted" style={{ fontSize: 12 }}>{s.status_note}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="muted" style={{ fontSize: 12.5, marginTop: 8 }}>
                暂无可用的历史日结或行情缓存序列。
              </p>
            )}
            <div className="card-foot">{vol.facts_only_disclosure}</div>
          </>
        )}
      </section>
    </div>
  )
}
