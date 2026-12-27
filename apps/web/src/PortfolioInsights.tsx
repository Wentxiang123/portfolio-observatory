import { useMemo, useRef, useState } from 'react'
import {
  DISPLAY_CATEGORY_LABELS,
  MAX_SHOCK_DECIMALS,
  PROFIT_KIND_LABELS,
  computeSingleAssetScenario,
  divideExactDecimalStrings,
  formatDateTime,
  formatFlexibleNumber,
  formatPct,
  formatSigned,
  parseExactDecimal,
  pnlClass,
  sourceDisplayLabel,
  sumExactDecimalStrings,
  type CurrencyInsight,
  type InsightAsset,
  type PortfolioInsights as PortfolioInsightsData,
} from './holdings'
import { resolveAssetDisplay, type ResearchProfile } from './researchProfiles'
import { PortfolioLookthroughPanel } from './PortfolioLookthroughPanel'

type PortfolioInsightsProps = {
  ownerKey?: string
  insights: PortfolioInsightsData | undefined
  profilesByKey?: Record<string, ResearchProfile>
  preferredCurrency?: string
  onSelectCurrency?: (currency: string) => void
  onOpenPositions: () => void
  onOpenUpload: () => void
  onOpenReview?: () => void
}

type MetricDetailKey = 'valued' | 'largest' | 'concentration' | 'pnl' | null

const PRESET_SHOCKS = ['-30', '-20', '-10', '-5', '5', '10', '20', '30'] as const
const EMPTY_CURRENCIES: CurrencyInsight[] = []

function categoryLabel(cat: string): string {
  return DISPLAY_CATEGORY_LABELS[cat] ?? cat
}

function formatDateRange(cur: CurrencyInsight): string {
  if (!cur.as_of_max) return '暂无估值时间'
  if (cur.mixed_dates || (cur.as_of_min && cur.as_of_min !== cur.as_of_max)) {
    return `${formatDateTime(cur.as_of_min)} ~ ${formatDateTime(cur.as_of_max)}`
  }
  return formatDateTime(cur.as_of_max)
}

export function PortfolioInsights({
  ownerKey = 'local',
  insights,
  profilesByKey,
  preferredCurrency,
  onSelectCurrency,
  onOpenPositions,
  onOpenUpload,
  onOpenReview,
}: PortfolioInsightsProps) {
  const currencies = insights?.currencies ?? EMPTY_CURRENCIES

  const defaultCurrency = useMemo(() => {
    if (preferredCurrency && currencies.some((c) => c.currency === preferredCurrency)) {
      return preferredCurrency
    }
    const withHoldings = currencies.find((c) => c.total_asset_count > 0)
    return withHoldings?.currency ?? currencies[0]?.currency ?? ''
  }, [currencies, preferredCurrency])

  const [selectedCurrency, setSelectedCurrency] = useState('')
  const [selectedCategory, setSelectedCategory] = useState<string>('ALL')
  const [denominatorMode, setDenominatorMode] = useState<'currency' | 'filtered'>('currency')
  const [metricDetail, setMetricDetail] = useState<MetricDetailKey>(null)
  const [expandedStructureKey, setExpandedStructureKey] = useState<string | null>(null)
  const [expandedPnlKey, setExpandedPnlKey] = useState<string | null>(null)
  const [scenarioAssetKey, setScenarioAssetKey] = useState<string>('')
  const [shockInput, setShockInput] = useState<string>('-10')

  const scenarioSectionRef = useRef<HTMLElement | null>(null)

  const activeCurrency = useMemo(() => {
    if (!currencies.length) return null
    const chosen = selectedCurrency && currencies.find((c) => c.currency === selectedCurrency)
    if (chosen) return chosen
    return currencies.find((c) => c.currency === defaultCurrency) ?? currencies[0]
  }, [currencies, selectedCurrency, defaultCurrency])

  const effectiveCategory = useMemo(() => {
    if (!activeCurrency || selectedCategory === 'ALL') return 'ALL'
    return activeCurrency.categories.some((c) => c.category === selectedCategory)
      ? selectedCategory
      : 'ALL'
  }, [activeCurrency, selectedCategory])

  const visibleAssets = useMemo(() => {
    if (!activeCurrency) return []
    if (effectiveCategory === 'ALL') return activeCurrency.assets
    return activeCurrency.assets.filter((a) => a.display_category === effectiveCategory)
  }, [activeCurrency, effectiveCategory])

  const filteredValuedTotal = useMemo(() => {
    if (effectiveCategory === 'cash') return activeCurrency?.cash ?? '0'
    if (!visibleAssets.length) return '0'
    return sumExactDecimalStrings(visibleAssets.map((a) => a.known_value))
  }, [visibleAssets, effectiveCategory, activeCurrency])

  const rankedPnlAssets = useMemo(() => {
    if (!activeCurrency) return []
    const visibleSet = new Set(visibleAssets.map((a) => a.key))
    const byKey = new Map(visibleAssets.map((a) => [a.key, a]))
    const ordered: InsightAsset[] = []
    for (const key of activeCurrency.pnl_ranking_keys) {
      if (visibleSet.has(key)) {
        const asset = byKey.get(key)
        if (asset && asset.holding_pnl != null) ordered.push(asset)
      }
    }
    return ordered
  }, [activeCurrency, visibleAssets])

  const unrankedPnlAssets = useMemo(
    () => visibleAssets.filter((a) => a.holding_pnl == null),
    [visibleAssets],
  )

  const maxAbsPnl = useMemo(() => {
    let maxVal = 0
    for (const a of rankedPnlAssets) {
      const abs = Math.abs(Number(a.holding_pnl))
      if (Number.isFinite(abs) && abs > maxVal) maxVal = abs
    }
    return maxVal
  }, [rankedPnlAssets])

  const effectiveScenarioAsset = useMemo(() => {
    if (!activeCurrency || !activeCurrency.assets.length) return null
    const matched = scenarioAssetKey
      ? activeCurrency.assets.find((a) => a.key === scenarioAssetKey)
      : undefined
    if (matched) return matched
    return (
      activeCurrency.assets.find((a) => a.scenario_eligible) ??
      activeCurrency.assets[0] ??
      null
    )
  }, [activeCurrency, scenarioAssetKey])

  const scenarioComputation = useMemo(() => {
    if (
      !activeCurrency ||
      !effectiveScenarioAsset ||
      !effectiveScenarioAsset.scenario_eligible ||
      effectiveScenarioAsset.known_value == null
    ) {
      return null
    }
    return computeSingleAssetScenario(
      effectiveScenarioAsset.known_value,
      activeCurrency.valued_market_value,
      activeCurrency.cash,
      shockInput,
    )
  }, [activeCurrency, effectiveScenarioAsset, shockInput])

  const scenarioResult = scenarioComputation?.ok ? scenarioComputation.result : null
  const scenarioError = scenarioComputation && scenarioComputation.ok === false ? scenarioComputation.error : null

  function handleSelectCurrency(cur: string) {
    setSelectedCurrency(cur)
    onSelectCurrency?.(cur)
    setSelectedCategory('ALL')
    setDenominatorMode('currency')
    setMetricDetail(null)
    setExpandedStructureKey(null)
    setExpandedPnlKey(null)
    setScenarioAssetKey('')
  }

  function handleJumpToScenario(assetKey: string) {
    setScenarioAssetKey(assetKey)
    scenarioSectionRef.current?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  }

  function assetDisplayWeight(asset: InsightAsset): { text: string; ratio: number | null } {
    if (asset.known_value == null) return { text: '—', ratio: null }
    if (effectiveCategory !== 'ALL' && denominatorMode === 'filtered') {
      const ratioStr = divideExactDecimalStrings(asset.known_value, filteredValuedTotal)
      if (ratioStr == null) return { text: '—', ratio: null }
      return { text: formatPct(ratioStr), ratio: Number(ratioStr) }
    }
    if (asset.weight == null) return { text: '—', ratio: null }
    return { text: formatPct(asset.weight), ratio: Number(asset.weight) }
  }

  function renderExpandedAssetDetail(asset: InsightAsset) {
    return (
      <div className="insight-detail-drawer">
        <div className="insight-detail-meta">
          <span>
            数量：{asset.quantity != null ? `${asset.quantity_is_estimated ? '约 ' : ''}${formatFlexibleNumber(asset.quantity, 8)}` : '—'}
            {asset.quantity != null && asset.quantity_is_estimated ? '（行情估算）' : ''}
          </span>
          <span>
            总成本：{formatFlexibleNumber(asset.cost, 4)}
            {asset.cost != null && asset.cost_is_estimated ? '（推算）' : ''}
          </span>
          {asset.avg_cost != null && (
            <span>
              均价：{formatFlexibleNumber(asset.avg_cost, 4)}
              {asset.avg_cost_is_estimated ? '（估算）' : ''}
            </span>
          )}
          <span>
            估值时间：
            {asset.as_of_max
              ? asset.mixed_as_of && asset.as_of_min && asset.as_of_min !== asset.as_of_max
                ? `${formatDateTime(asset.as_of_min)} ~ ${formatDateTime(asset.as_of_max)}`
                : formatDateTime(asset.as_of_max)
              : '—'}
          </span>
          {asset.holding_pnl_status === 'partial' && (
            <span>
              浮盈亏覆盖：{formatPct(asset.holding_pnl_coverage)}（{asset.holding_pnl_included_rows}/{asset.row_count} 笔）
            </span>
          )}
        </div>
        <div className="insight-row-list">
          {asset.rows.map((r) => (
            <div className="insight-subrow" key={`${r.account_id}:${r.symbol}:${r.source}`}>
              <div className="insight-subrow-main">
                <strong>{sourceDisplayLabel(r)}</strong>
                <span className={`pill ${r.needs_choice ? 'warn' : r.source === 'manual' ? 'green' : ''}`}>
                  {r.needs_choice ? '冲突·待确认' : r.source === 'manual' ? '生效：手填' : '生效：账单'}
                </span>
                {r.symbol !== asset.symbol && <small>原始代码 {r.symbol}</small>}
                {r.crypto_tag === 'stock_token' && <span className="pill">股票代币</span>}
                {r.crypto_tag === 'derivative' && <span className="pill warn">衍生品</span>}
              </div>
              <div className="insight-subrow-stats">
                <span>
                  市值：{r.value != null ? `${formatFlexibleNumber(r.value, 4)} ${r.currency}` : '缺价'}
                </span>
                <span>
                  总成本：{formatFlexibleNumber(r.cost, 4)}
                  {r.cost != null && r.cost_is_estimated ? '（推算）' : ''}
                  {r.cost_conflict && r.entered_cost != null ? `（原填 ${formatFlexibleNumber(r.entered_cost, 4)}）` : ''}
                </span>
                {r.avg_cost != null && (
                  <span>
                    均价：{formatFlexibleNumber(r.avg_cost, 4)}
                    {r.avg_cost_is_estimated ? '（估算）' : ''}
                  </span>
                )}
                <span>
                  数量：{r.quantity != null ? `${r.quantity_is_estimated ? '约 ' : ''}${formatFlexibleNumber(r.quantity, 8)}` : '—'}
                  {r.quantity != null && r.quantity_is_estimated ? '（行情估算）' : ''}
                </span>
                <span className={r.holding_pnl_included ? pnlClass(r.profit) : 'muted'}>
                  {r.holding_pnl_included
                    ? `持有浮盈亏 ${formatSigned(r.profit, 2)}`
                    : `未纳入：${r.holding_pnl_reason}`}
                </span>
                <span>估值：{formatDateTime(r.as_of)}</span>
              </div>
              {(r.note || r.quote_source || r.reported_profit != null || r.cost_conflict || r.quote_reconciliation) && (
                <div className="insight-subrow-evidence">
                  {r.cost_conflict && r.cost_conflict_message && (
                    <small className="conflict-tag">⚠ {r.cost_conflict_message}</small>
                  )}
                  {r.source === 'ledger' && r.quote_source && (
                    <small>
                      行情来源：{r.quote_source}
                      {r.quote_price ? ` · 单价 ${formatFlexibleNumber(r.quote_price, 6)}` : ''}
                      {r.quote_nav_date ? ` · 净值日期 ${r.quote_nav_date}` : ''}
                    </small>
                  )}
                  {r.source === 'manual' && r.reference_quote?.price && (
                    <small>
                      参考价：{formatFlexibleNumber(r.reference_quote.price, 4)} {r.reference_quote.currency} · {r.reference_quote.source ?? '参考行情'}
                      {r.reference_quote.freshness ? ` · ${r.reference_quote.freshness}` : ''}
                    </small>
                  )}
                  {r.quote_reconciliation && r.quote_reconciliation.status !== 'stale_quote' && (
                    <small>
                      行情对账：偏差 {formatSigned(r.quote_reconciliation.value_diff, 2)}
                      {r.quote_reconciliation.value_diff_pct != null ? `（${formatPct(r.quote_reconciliation.value_diff_pct, true)}）` : ''}
                    </small>
                  )}
                  {r.note && <small>备注：{r.note}</small>}
                  {!r.holding_pnl_included && r.profit != null && (
                    <small>
                      原记录收益：{formatSigned(r.profit, 2)}（{PROFIT_KIND_LABELS[r.profit_kind] ?? r.profit_kind}）
                    </small>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
        {(asset.needs_choice || asset.missing_value_rows > 0 || asset.display_category === 'unclassified') && (
          <div className="insight-detail-actions">
            <button type="button" className="text-button" onClick={onOpenPositions}>
              前往「我的组合」核对或补充 →
            </button>
          </div>
        )}
      </div>
    )
  }

  if (!activeCurrency) {
    return (
      <section className="card">
        <div className="empty">
          <h3>组合透视暂无可分析持仓</h3>
          <p>
            只要有任意一条手动持仓（即使只填当前市值、不填券商平台）或已入账账单持仓，即可查看持仓结构、集中度与情景测算。
          </p>
          <div className="action-group empty-actions">
            <button type="button" className="primary" onClick={onOpenPositions}>
              前往「我的组合」录入持仓
            </button>
            <button type="button" className="secondary" onClick={onOpenUpload}>
              前往导入中心上传账单
            </button>
            {onOpenReview && (
              <button type="button" className="secondary" onClick={onOpenReview}>
                查看历史区间复盘
              </button>
            )}
          </div>
        </div>
      </section>
    )
  }

  const conc = activeCurrency.concentration
  const curUnit = activeCurrency.currency
  const hasCash = (parseExactDecimal(activeCurrency.cash)?.unscaled ?? 0n) > 0n
  const hasTotalWithCash = (parseExactDecimal(activeCurrency.total_with_cash)?.unscaled ?? 0n) > 0n
  const cashWeightNum = activeCurrency.cash_weight != null ? Number(activeCurrency.cash_weight) : null
  const showCashInStructure = hasCash && (effectiveCategory === 'ALL' || effectiveCategory === 'cash')
  const cashBarPct =
    effectiveCategory === 'cash' && denominatorMode === 'filtered'
      ? 100
      : cashWeightNum != null && Number.isFinite(cashWeightNum)
        ? Math.max(0, Math.min(100, cashWeightNum * 100))
        : 0
  const cashWeightText =
    effectiveCategory === 'cash' && denominatorMode === 'filtered'
      ? '100.00%'
      : activeCurrency.cash_weight != null
        ? formatPct(activeCurrency.cash_weight)
        : '—'
  const shockTrimmed = shockInput.trim()
  const shockValid = Boolean(scenarioComputation?.ok)
  const sliderVal = shockValid ? Number(shockTrimmed) : 0
  const shockDisplay = shockTrimmed
    ? shockTrimmed.startsWith('+') || shockTrimmed.startsWith('-')
      ? shockTrimmed
      : (parseExactDecimal(shockTrimmed)?.unscaled ?? 0n) > 0n
        ? `+${shockTrimmed}`
        : shockTrimmed
    : '0'

  return (
    <div className="insights-shell">
      {/* Top currency & valuation range & data gap bar */}
      <section className="card insights-topbar">
        <div className="insights-topbar-row">
          <div className="insights-currency-group">
            {currencies.length === 1 ? (
              <span className="pill green insights-single-currency">
                {curUnit} · 当前币种
              </span>
            ) : (
              <div className="insights-currency-tabs" role="tablist" aria-label="按币种切换组合透视">
                {currencies.map((c) => {
                  const active = c.currency === curUnit
                  return (
                    <button
                      key={c.currency}
                      type="button"
                      role="tab"
                      aria-selected={active}
                      className={`currency-tab-btn ${active ? 'active' : ''}`}
                      onClick={() => handleSelectCurrency(c.currency)}
                    >
                      <b>{c.currency}</b>
                      <span>
                        {formatFlexibleNumber(c.total_with_cash, 4)} · {c.total_asset_count} 项
                      </span>
                    </button>
                  )
                })}
              </div>
            )}
            <div className="insights-date-meta">
              <span>
                {activeCurrency.mixed_dates || activeCurrency.mixed_as_of ? '估值时间范围' : '估值时间'}：
                <b>{formatDateRange(activeCurrency)}</b>
                {activeCurrency.mixed_dates && <em className="mixed-date-tag">含不同估值日期</em>}
              </span>
              {currencies.length > 1 && (
                <small>各币种独立计算占比与盈亏，未做跨币种汇率折算。</small>
              )}
            </div>
          </div>

          <div className="insights-gap-actions">
            {activeCurrency.missing_value_rows > 0 && (
              <button
                type="button"
                className="gap-pill warn"
                onClick={onOpenPositions}
                title="点击前往「我的组合」补充估值"
              >
                缺价 {activeCurrency.missing_value_rows} 笔 ↗
              </button>
            )}
            {activeCurrency.needs_choice_rows > 0 && (
              <button
                type="button"
                className="gap-pill warn"
                onClick={onOpenPositions}
                title="点击前往「我的组合」确认账单或手填来源"
              >
                待确认来源 {activeCurrency.needs_choice_rows} 项 ↗
              </button>
            )}
            {activeCurrency.unclassified_asset_count > 0 && (
              <button
                type="button"
                className="gap-pill"
                onClick={onOpenPositions}
                title="点击前往「我的组合」确认股票/ETF/基金/加密货币分类"
              >
                待分类 {activeCurrency.unclassified_asset_count} 项 ↗
              </button>
            )}
            <button type="button" className="text-button" onClick={onOpenPositions}>
              管理我的组合 →
            </button>
          </div>
        </div>
      </section>

      {/* Summary KPI Grid (clickable for calculation breakdown) */}
      <div className="kpi-grid insights-kpi-grid">
        <button
          type="button"
          className={`card hero-kpi kpi-clickable ${metricDetail === 'valued' ? 'kpi-selected' : ''}`}
          onClick={() => setMetricDetail((cur) => (cur === 'valued' ? null : 'valued'))}
          aria-expanded={metricDetail === 'valued'}
        >
          <span>
            总仓位（含现金）{activeCurrency.complete_valuation ? '' : ' · 部分估值'}
          </span>
          <strong>
            {formatFlexibleNumber(activeCurrency.total_with_cash, 4)}
            <small>{curUnit}</small>
          </strong>
          <div>
            <span>持仓市值 {formatFlexibleNumber(activeCurrency.valued_market_value, 4)}</span>
            <span>
              现金 {formatFlexibleNumber(activeCurrency.cash, 4)}
              {activeCurrency.cash_weight != null ? `（${formatPct(activeCurrency.cash_weight)}）` : ''}
            </span>
            <span>已估值 {activeCurrency.valued_asset_count} 项</span>
          </div>
          <div className="decorative-rings" aria-hidden="true" />
        </button>

        <button
          type="button"
          className={`card kpi kpi-clickable ${metricDetail === 'largest' ? 'kpi-selected' : ''}`}
          onClick={() => setMetricDetail((cur) => (cur === 'largest' ? null : 'largest'))}
          aria-expanded={metricDetail === 'largest'}
        >
          <span>第一大仓位</span>
          <strong>{conc.largest ? formatPct(conc.largest.weight) : '—'}</strong>
          <small>
            {conc.largest
              ? `${resolveAssetDisplay(conc.largest.symbol, conc.largest.key, profilesByKey).inlineText} · ${formatFlexibleNumber(conc.largest.value, 4)} ${curUnit}${
                  conc.largest.partial_valuation ? '（部分估值）' : ''
                }`
              : '暂无已估值持仓'}
          </small>
        </button>

        <button
          type="button"
          className={`card kpi kpi-clickable ${metricDetail === 'concentration' ? 'kpi-selected' : ''}`}
          onClick={() => setMetricDetail((cur) => (cur === 'concentration' ? null : 'concentration'))}
          aria-expanded={metricDetail === 'concentration'}
        >
          {conc.use_top3 ? (
            <>
              <span>前三大持仓占比</span>
              <strong>{formatPct(conc.top3_weight)}</strong>
              <small>
                合计 {formatFlexibleNumber(conc.top3_value, 4)} {curUnit} ·{' '}
                {conc.top3_assets.map((a) => resolveAssetDisplay(a.symbol, a.key, profilesByKey).inlineText).join(' / ')}
              </small>
            </>
          ) : conc.second_largest ? (
            <>
              <span>第二大仓位（共 {activeCurrency.valued_asset_count} 项）</span>
              <strong>{formatPct(conc.second_largest.weight)}</strong>
              <small>
                {resolveAssetDisplay(conc.second_largest.symbol, conc.second_largest.key, profilesByKey).inlineText} · {formatFlexibleNumber(conc.second_largest.value, 4)} {curUnit}
              </small>
            </>
          ) : (
            <>
              <span>已估值持仓数</span>
              <strong>{activeCurrency.valued_asset_count}</strong>
              <small>
                共 {activeCurrency.total_asset_count} 项资产
                {activeCurrency.unvalued_asset_count > 0
                  ? `（含 ${activeCurrency.unvalued_asset_count} 项缺价）`
                  : ' · 持仓不超过 3 项，不另算前三大占比'}
              </small>
            </>
          )}
        </button>

        <button
          type="button"
          className={`card kpi kpi-clickable ${metricDetail === 'pnl' ? 'kpi-selected' : ''}`}
          onClick={() => setMetricDetail((cur) => (cur === 'pnl' ? null : 'pnl'))}
          aria-expanded={metricDetail === 'pnl'}
        >
          <span>已知持有浮盈亏</span>
          <strong className={pnlClass(activeCurrency.known_holding_pnl)}>
            {activeCurrency.known_holding_pnl != null
              ? `${formatSigned(activeCurrency.known_holding_pnl, 2)}`
              : '暂无持有盈亏'}
          </strong>
          <small>
            覆盖率 {activeCurrency.pnl_coverage != null ? formatPct(activeCurrency.pnl_coverage) : '—'} · 覆盖{' '}
            {formatFlexibleNumber(activeCurrency.pnl_covered_value, 4)} /{' '}
            {formatFlexibleNumber(activeCurrency.valued_market_value, 4)} {curUnit}
          </small>
        </button>
      </div>

      {/* Expandable KPI Calculation Breakdown Drawer */}
      {metricDetail && (
        <div className="info-note kpi-breakdown-box" role="region" aria-label="计算口径明细">
          <div className="kpi-breakdown-head">
            <strong>
              {metricDetail === 'valued'
                ? '总仓位（含现金）计算明细'
                : metricDetail === 'largest'
                  ? '第一大仓位计算明细'
                  : metricDetail === 'concentration'
                    ? conc.use_top3
                      ? '前三大持仓占比计算明细'
                      : '集中度口径说明'
                    : '已知持有浮盈亏与覆盖率计算明细'}
            </strong>
            <button type="button" className="text-button" onClick={() => setMetricDetail(null)}>
              收起 ×
            </button>
          </div>
          {metricDetail === 'valued' && (
            <p>
              仓位占比分母统计 {curUnit} 同币种已估值持仓（{activeCurrency.valued_asset_count} 项资产合计{' '}
              <b>{formatFlexibleNumber(activeCurrency.valued_market_value, 4)} {curUnit}</b>）与现金{' '}
              <b>{formatFlexibleNumber(activeCurrency.cash, 4)} {curUnit}</b>，含现金总仓位{' '}
              <b>{formatFlexibleNumber(activeCurrency.total_with_cash, 4)} {curUnit}</b>。
              {activeCurrency.missing_value_rows > 0
                ? ` 另有 ${activeCurrency.missing_value_rows} 笔缺价明细未纳入市值。`
                : ' 当前所有持仓均有有效估值。'}
            </p>
          )}
          {metricDetail === 'largest' && (
            <p>
              {conc.largest
                ? `按已估值市值排序，最大非现金持仓为 ${resolveAssetDisplay(conc.largest.symbol, conc.largest.key, profilesByKey).inlineText}（${formatFlexibleNumber(conc.largest.value, 4)} ${curUnit}），占 ${curUnit} 含现金总仓位（${formatFlexibleNumber(activeCurrency.total_with_cash, 4)} ${curUnit}）的 ${formatPct(conc.largest.weight)}。`
                : '当前币种尚无已估值持仓，不计算第一大仓位。'}
            </p>
          )}
          {metricDetail === 'concentration' && (
            <p>
              {conc.use_top3
                ? `前三大持仓为 ${conc.top3_assets
                    .map((a) => `${resolveAssetDisplay(a.symbol, a.key, profilesByKey).inlineText}（${formatFlexibleNumber(a.value, 2)}，${formatPct(a.weight)}）`)
                    .join('、')}，合计 ${formatFlexibleNumber(conc.top3_value, 4)} ${curUnit}，占含现金总仓位 ${formatPct(conc.top3_weight)}。`
                : `当前已估值持仓共 ${activeCurrency.valued_asset_count} 项（不超过 3 项，前三大必然为 100%），因此改为展示${
                    conc.second_largest
                      ? `第二大仓位 ${resolveAssetDisplay(conc.second_largest.symbol, conc.second_largest.key, profilesByKey).inlineText}（${formatFlexibleNumber(conc.second_largest.value, 4)} ${curUnit}，占 ${formatPct(conc.second_largest.weight)}）`
                      : '已估值持仓数'
                  }。`}
            </p>
          )}
          {metricDetail === 'pnl' && (
            <p>
              仅汇总市值已知、口径为「持仓盈亏（holding）」且浮盈亏有效的明细（共 {activeCurrency.pnl_included_rows} 笔，对应市值{' '}
              <b>{formatFlexibleNumber(activeCurrency.pnl_covered_value, 4)} {curUnit}</b>）。
              覆盖率 = 参与计算明细市值 ÷ 同币种已估值持仓市值 ={' '}
              <b>{activeCurrency.pnl_coverage != null ? formatPct(activeCurrency.pnl_coverage) : '—'}</b>。
              {activeCurrency.pnl_excluded_rows > 0
                ? ` 另有 ${activeCurrency.pnl_excluded_rows} 笔明细（对应已估值市值 ${formatFlexibleNumber(activeCurrency.pnl_excluded_value, 4)} ${curUnit}）因仅有累计收益、未注明口径、缺少成本或缺价而未并入，不会以 0 代替。`
                : ' 当前所有明细均已纳入持有浮盈亏统计。'}
            </p>
          )}
        </div>
      )}

      {/* Cash-only empty holdings check */}
      {activeCurrency.total_asset_count === 0 ? (
        <section className="card">
          <div className="empty">
            <h3>{curUnit} 当前仅有现金，暂无持仓资产</h3>
            <p>
              现金余额为 {formatFlexibleNumber(activeCurrency.cash, 4)} {curUnit}；录入手动持仓或导入买入记录后，即可查看持仓结构、盈亏排名与单资产情景模拟。
            </p>
            <div className="action-group empty-actions">
              <button type="button" className="primary" onClick={onOpenPositions}>
                前往「我的组合」录入持仓
              </button>
            </div>
          </div>
        </section>
      ) : (
        <>
          {/* Category summary & filter strip */}
          <section className="card insights-category-card">
            <div className="section-heading wrap-heading">
              <div>
                <span className="eyebrow">ASSET MIX BY CATEGORY</span>
                <h2>品种结构与筛选</h2>
              </div>
              {effectiveCategory !== 'ALL' && (
                <div className="denominator-bar">
                  <span className="muted">当前占比分母：</span>
                  <div className="choice-segmented" role="group" aria-label="占比分母切换">
                    <button
                      type="button"
                      className={denominatorMode === 'currency' ? 'choice-active' : ''}
                      onClick={() => setDenominatorMode('currency')}
                    >
                      全 {curUnit} 总仓位（含现金）
                    </button>
                    <button
                      type="button"
                      className={denominatorMode === 'filtered' ? 'choice-active' : ''}
                      onClick={() => setDenominatorMode('filtered')}
                    >
                      当前筛选（{categoryLabel(effectiveCategory)}）
                    </button>
                  </div>
                </div>
              )}
            </div>

            <div className="category-chip-grid" role="group" aria-label="按资产类别筛选">
              <button
                type="button"
                className={`category-chip ${effectiveCategory === 'ALL' ? 'active' : ''}`}
                onClick={() => {
                  setSelectedCategory('ALL')
                  setDenominatorMode('currency')
                }}
              >
                <div className="category-chip-top">
                  <b>全部品种</b>
                  <span>{activeCurrency.total_asset_count + (hasCash ? 1 : 0)} 项</span>
                </div>
                <div className="category-chip-val">
                  {formatFlexibleNumber(activeCurrency.total_with_cash, 4)} {curUnit}
                  <em>{hasTotalWithCash ? '100%' : '—'}</em>
                </div>
              </button>

              {activeCurrency.categories.map((cat) => {
                const active = effectiveCategory === cat.category
                return (
                  <button
                    key={cat.category}
                    type="button"
                    className={`category-chip ${active ? 'active' : ''}`}
                    onClick={() => setSelectedCategory(cat.category)}
                  >
                    <div className="category-chip-top">
                      <b>{categoryLabel(cat.category)}</b>
                      <span>{cat.asset_count} 项</span>
                    </div>
                    <div className="category-chip-val">
                      {formatFlexibleNumber(cat.valued_market_value, 4)} {curUnit}
                      <em>{formatPct(cat.weight)}</em>
                    </div>
                    {cat.has_stock_token && <small className="category-subtag">含股票代币</small>}
                  </button>
                )
              })}
            </div>

            {effectiveCategory !== 'ALL' && (
              <p className="muted denominator-note">
                当前筛选「{categoryLabel(effectiveCategory)}」（{visibleAssets.length} 项资产，已估值合计{' '}
                {formatFlexibleNumber(filteredValuedTotal, 4)} {curUnit}）；下方仓位条占比分母为
                <b>
                  {denominatorMode === 'currency'
                    ? `全部 ${curUnit} 总仓位含现金（${formatFlexibleNumber(activeCurrency.total_with_cash, 4)} ${curUnit}）`
                    : `当前筛选结果合计（${formatFlexibleNumber(filteredValuedTotal, 4)} ${curUnit}）`}
                </b>
                。
              </p>
            )}
          </section>

          {/* Two-Column Core Analysis: Left = Structure Weights, Right = Zero-Centered P&L Ranking */}
          <div className="dashboard-grid insights-main-grid">
            {/* Left: Asset Weight Structure */}
            <section className="card">
              <div className="section-heading wrap-heading">
                <div>
                  <span className="eyebrow">HOLDINGS STRUCTURE</span>
                  <h2>持仓结构</h2>
                </div>
                <span className="pill">
                  分母：
                  {effectiveCategory !== 'ALL' && denominatorMode === 'filtered'
                    ? `${categoryLabel(effectiveCategory)}合计`
                    : `${curUnit} 总仓位（含现金）`}
                </span>
              </div>

              <div className="structure-list">
                {visibleAssets.map((asset) => {
                  const disp = resolveAssetDisplay(asset.symbol, asset.key, profilesByKey)
                  const weightInfo = assetDisplayWeight(asset)
                  const barPct =
                    weightInfo.ratio != null && Number.isFinite(weightInfo.ratio)
                      ? Math.max(0, Math.min(100, weightInfo.ratio * 100))
                      : 0
                  const expanded = expandedStructureKey === asset.key
                  return (
                    <div
                      key={asset.key}
                      className={`structure-item ${expanded ? 'expanded' : ''} ${
                        asset.needs_choice ? 'item-conflict' : ''
                      }`}
                    >
                      <div className="structure-row-head">
                        <button
                          type="button"
                          className="structure-row-trigger"
                          aria-expanded={expanded}
                          onClick={() =>
                            setExpandedStructureKey((prev) => (prev === asset.key ? null : asset.key))
                          }
                        >
                          <div className="structure-label-line">
                            <span className="structure-chevron" aria-hidden="true">
                              {expanded ? '▾' : '▸'}
                            </span>
                            <b>{disp.symbol}</b>
                            {disp.officialName && disp.officialName !== disp.symbol && (
                              <span className="official-name">{disp.officialName}</span>
                            )}
                            <span className="pill">{categoryLabel(asset.display_category)}</span>
                            {asset.crypto_tag === 'stock_token' && (
                              <span className="pill">股票代币</span>
                            )}
                            {asset.is_derivative && <span className="pill warn">衍生品</span>}
                            {asset.partial_valuation && <span className="pill warn">部分估值</span>}
                            {asset.known_value == null && <span className="pill warn">缺价</span>}
                            {asset.needs_choice && <span className="pill warn">待确认来源</span>}
                            {asset.row_count > 1 && (
                              <span className="pill green">{asset.row_count} 笔合并</span>
                            )}
                          </div>
                          <div className="structure-values">
                            <strong>
                              {asset.known_value != null
                                ? `${formatFlexibleNumber(asset.known_value, 4)} ${curUnit}`
                                : '缺价'}
                            </strong>
                            <span className="weight-num">{weightInfo.text}</span>
                          </div>
                        </button>
                        {asset.scenario_eligible && (
                          <button
                            type="button"
                            className="link-edit-btn scenario-pick-btn"
                            onClick={() => handleJumpToScenario(asset.key)}
                            title={`用 ${asset.symbol} 进行涨跌情景模拟`}
                          >
                            测算
                          </button>
                        )}
                      </div>
                      <div className="weight-track" aria-hidden="true">
                        <div className="weight-fill" style={{ width: `${barPct}%` }} />
                      </div>
                      {expanded && renderExpandedAssetDetail(asset)}
                    </div>
                  )
                })}
                {showCashInStructure && (
                  <div className="structure-item structure-item-cash">
                    <div className="structure-row-head">
                      <div className="structure-row-trigger" style={{ cursor: 'default' }}>
                        <div className="structure-label-line">
                          <span className="structure-chevron" aria-hidden="true">•</span>
                          <b>{curUnit} 现金</b>
                          <span className="pill">现金</span>
                        </div>
                        <div className="structure-values">
                          <strong>
                            {formatFlexibleNumber(activeCurrency.cash, 4)} {curUnit}
                          </strong>
                          <span className="weight-num">{cashWeightText}</span>
                        </div>
                      </div>
                    </div>
                    <div className="weight-track" aria-hidden="true">
                      <div className="weight-fill" style={{ width: `${cashBarPct}%` }} />
                    </div>
                  </div>
                )}
              </div>
              <div className="card-foot">
                点击任意资产行展开数量、成本、估值时间及生效来源（券商/交易所仅在明细中显示）。现金已计入总仓位分母。
              </div>
            </section>

            {/* Right: Zero-Centered Holding P&L Ranking by Amount */}
            <section className="card">
              <div className="section-heading wrap-heading">
                <div>
                  <span className="eyebrow">HOLDING P&amp;L RANKING</span>
                  <h2>按金额盈亏排名</h2>
                </div>
                <span className="pill">
                  覆盖率 {activeCurrency.pnl_coverage != null ? formatPct(activeCurrency.pnl_coverage) : '—'}
                </span>
              </div>

              {rankedPnlAssets.length > 0 ? (
                <div className="pnl-ranking-list">
                  <div className="pnl-axis-header">
                    <span>资产</span>
                    <div className="pnl-axis-labels">
                      <span>浮亏 (−)</span>
                      <b>0</b>
                      <span>浮盈 (+)</span>
                    </div>
                    <span>持有盈亏 ({curUnit})</span>
                  </div>
                  {rankedPnlAssets.map((asset) => {
                    const num = Number(asset.holding_pnl)
                    const isPositive = num >= 0
                    const widthPct =
                      maxAbsPnl > 0 ? Math.min(100, (Math.abs(num) / maxAbsPnl) * 100) : 0
                    const expanded = expandedPnlKey === asset.key
                    return (
                      <div key={asset.key} className={`pnl-rank-item ${expanded ? 'expanded' : ''}`}>
                        <button
                          type="button"
                          className="pnl-rank-trigger"
                          aria-expanded={expanded}
                          onClick={() =>
                            setExpandedPnlKey((prev) => (prev === asset.key ? null : asset.key))
                          }
                        >
                          <div className="pnl-rank-name">
                            <span className="structure-chevron" aria-hidden="true">
                              {expanded ? '▾' : '▸'}
                            </span>
                            <div>
                              <b>{resolveAssetDisplay(asset.symbol, asset.key, profilesByKey).symbol}</b>
                              {(() => {
                                const disp = resolveAssetDisplay(asset.symbol, asset.key, profilesByKey)
                                return disp.officialName && disp.officialName !== disp.symbol ? (
                                  <small className="official-name-sub">{disp.officialName}</small>
                                ) : null
                              })()}
                              <small>
                                {categoryLabel(asset.display_category)}
                                {asset.holding_pnl_status === 'partial' &&
                                  ` · 覆盖 ${formatPct(asset.holding_pnl_coverage)}`}
                              </small>
                            </div>
                          </div>

                          <div className="diverging-track" aria-hidden="true">
                            <div className="diverging-half left">
                              {!isPositive && (
                                <div className="diverging-bar neg" style={{ width: `${widthPct}%` }} />
                              )}
                            </div>
                            <span className="diverging-zero" />
                            <div className="diverging-half right">
                              {isPositive && (
                                <div className="diverging-bar pos" style={{ width: `${widthPct}%` }} />
                              )}
                            </div>
                          </div>

                          <div className={`pnl-rank-amount ${pnlClass(asset.holding_pnl)}`}>
                            <strong>{formatSigned(asset.holding_pnl, 2)}</strong>
                            {asset.return != null && asset.holding_pnl_status === 'full' && (
                              <small>{formatPct(asset.return)}</small>
                            )}
                          </div>
                        </button>
                        {expanded && renderExpandedAssetDetail(asset)}
                      </div>
                    )
                  })}
                </div>
              ) : (
                <div className="empty compact-empty">
                  <h3>暂无持有盈亏</h3>
                  <p>
                    当前筛选范围内没有同时具备「已知市值」与「持有盈亏（含成本核算或明确标注 holding）」的明细；未知收益不会以 0 替代。
                  </p>
                </div>
              )}

              {unrankedPnlAssets.length > 0 && (
                <div className="pnl-excluded-box">
                  <div className="pnl-excluded-title">
                    <strong>未纳入持有盈亏排名（{unrankedPnlAssets.length} 项）</strong>
                    <small>点击可展开查看原因与明细</small>
                  </div>
                  <div className="pnl-excluded-list">
                    {unrankedPnlAssets.map((asset) => {
                      const expanded = expandedPnlKey === asset.key
                      return (
                        <div key={asset.key} className="pnl-excluded-item">
                          <button
                            type="button"
                            className="pnl-excluded-trigger"
                            aria-expanded={expanded}
                            onClick={() =>
                              setExpandedPnlKey((prev) => (prev === asset.key ? null : asset.key))
                            }
                          >
                            <span>
                              <span className="structure-chevron" aria-hidden="true">
                                {expanded ? '▾' : '▸'}
                              </span>
                              <b>{resolveAssetDisplay(asset.symbol, asset.key, profilesByKey).inlineText}</b>{' '}
                              <small>({categoryLabel(asset.display_category)})</small>
                            </span>
                            <span className="muted">
                              {asset.holding_pnl_excluded_reasons.join('；') || '缺少持有盈亏依据'}
                            </span>
                          </button>
                          {expanded && renderExpandedAssetDetail(asset)}
                        </div>
                      )
                    })}
                  </div>
                </div>
              )}
              <div className="card-foot">
                仅统计口径明确为「持有盈亏」的明细；累计收益、未注明口径或缺失成本的记录单列提示，不强行合并。
              </div>
            </section>
          </div>

          {/* Bottom Card: Single-Asset Interactive Scenario Simulation */}
          <section className="card scenario-sim-card" ref={scenarioSectionRef}>
            <div className="section-heading wrap-heading">
              <div>
                <span className="eyebrow">SINGLE-ASSET SCENARIO SIMULATION</span>
                <h2>单资产情景模拟</h2>
              </div>
              <span className="pill">默认其余资产价格不变 · 仅直接持仓影响</span>
            </div>

            <div className="scenario-controls">
              <label>
                选择模拟资产
                <select
                  aria-label="选择模拟资产"
                  value={effectiveScenarioAsset?.key ?? ''}
                  onChange={(e) => setScenarioAssetKey(e.target.value)}
                >
                  {activeCurrency.assets.map((a) => (
                    <option key={a.key} value={a.key}>
                      {resolveAssetDisplay(a.symbol, a.key, profilesByKey).inlineText} · {categoryLabel(a.display_category)}
                      {a.known_value != null
                        ? ` (${formatFlexibleNumber(a.known_value, 4)} ${curUnit})`
                        : ' (缺价)'}
                      {!a.scenario_eligible ? ' · 暂不可测算' : ''}
                    </option>
                  ))}
                </select>
              </label>

              <label>
                假设涨跌幅（%，−100 至 +500，最多 {MAX_SHOCK_DECIMALS} 位小数）
                <div className="shock-input-row">
                  <input
                    type="text"
                    inputMode="decimal"
                    aria-label="假设涨跌幅百分比"
                    className={scenarioError ? 'field-error' : ''}
                    value={shockInput}
                    onChange={(e) => setShockInput(e.target.value)}
                  />
                  <span>%</span>
                </div>
              </label>

              <label>
                快捷滑动调节（{shockValid ? `${shockDisplay}%` : '当前输入无效'}）
                <input
                  type="range"
                  aria-label="涨跌幅滑块"
                  min={-100}
                  max={500}
                  step={0.5}
                  value={sliderVal}
                  onChange={(e) => setShockInput(e.target.value)}
                />
              </label>
            </div>

            <div className="preset-shock-row" role="group" aria-label="快捷涨跌幅预设">
              {PRESET_SHOCKS.map((preset) => {
                const active = Number(shockInput) === Number(preset)
                const label = `${Number(preset) > 0 ? '+' : ''}${preset}%`
                return (
                  <button
                    key={preset}
                    type="button"
                    className={`preset-btn ${active ? 'active' : ''}`}
                    onClick={() => setShockInput(preset)}
                  >
                    {label}
                  </button>
                )
              })}
            </div>

            {effectiveScenarioAsset && !effectiveScenarioAsset.scenario_eligible ? (
              <div className="info-note">
                当前选中资产 <b>{resolveAssetDisplay(effectiveScenarioAsset.symbol, effectiveScenarioAsset.key, profilesByKey).inlineText}</b> 暂不参与首版普通多头情景测算：
                {effectiveScenarioAsset.scenario_ineligible_reason}。
              </div>
            ) : scenarioResult && effectiveScenarioAsset ? (
              <>
                {effectiveScenarioAsset.partial_valuation && (
                  <div className="info-note">
                    注意：{resolveAssetDisplay(effectiveScenarioAsset.symbol, effectiveScenarioAsset.key, profilesByKey).inlineText} 存在 {effectiveScenarioAsset.missing_value_rows}{' '}
                    笔缺价明细，以下仅按已估值部分（{formatFlexibleNumber(effectiveScenarioAsset.known_value, 4)}{' '}
                    {curUnit}）测算。
                  </div>
                )}
                <div className="scenario-result-grid">
                  <div className="scenario-metric">
                    <span>预计 {resolveAssetDisplay(effectiveScenarioAsset.symbol, effectiveScenarioAsset.key, profilesByKey).inlineText} 变动金额</span>
                    <strong className={pnlClass(scenarioResult.delta)} title={scenarioResult.delta}>
                      {formatSigned(scenarioResult.delta, 2)} <small>{curUnit}</small>
                    </strong>
                    <small>
                      当前已估值 {formatFlexibleNumber(effectiveScenarioAsset.known_value, 4)} {curUnit} ×{' '}
                      {shockDisplay}%
                    </small>
                  </div>
                  <div className="scenario-metric">
                    <span>对 {curUnit} 已估值持仓影响</span>
                    <strong className={pnlClass(scenarioResult.portfolioImpact)}>
                      {scenarioResult.portfolioImpact != null
                        ? formatPct(scenarioResult.portfolioImpact, true)
                        : '—'}
                    </strong>
                    <small>
                      分母为同币种已估值非现金持仓 {formatFlexibleNumber(activeCurrency.valued_market_value, 4)}{' '}
                      {curUnit}
                    </small>
                  </div>
                  <div className="scenario-metric">
                    <span>测算后 {resolveAssetDisplay(effectiveScenarioAsset.symbol, effectiveScenarioAsset.key, profilesByKey).inlineText} 市值</span>
                    <strong title={scenarioResult.postAssetValue}>
                      {formatFlexibleNumber(scenarioResult.postAssetValue, 4)} <small>{curUnit}</small>
                    </strong>
                    <small>假设价格变动后直接持仓估值</small>
                  </div>
                  <div className="scenario-metric">
                    <span>测算后 {curUnit} 已估值持仓</span>
                    <strong title={scenarioResult.postPortfolioValue}>
                      {formatFlexibleNumber(scenarioResult.postPortfolioValue, 4)} <small>{curUnit}</small>
                    </strong>
                    <small>
                      {hasCash
                        ? `含现金合计 ${formatFlexibleNumber(scenarioResult.postTotalWithCash, 4)} ${curUnit}`
                        : '不含现金（当前现金为 0）'}
                    </small>
                  </div>
                </div>
              </>
            ) : (
              <div className="error modal-error" role="alert">
                {scenarioError ?? '请输入 −100 至 +500 之间的有效涨跌幅百分比。'}
              </div>
            )}

            <div className="card-foot">
              首版测算单一普通多头持仓的直接金额变动；不代表未来预测，不包含基金/ETF 底层成分穿透敞口与跨币种汇率变化。
            </div>
          </section>

          {/* A5: Look-Through Exposure, Multi-Asset Scenario & 250-Day Volatility Context */}
          <PortfolioLookthroughPanel
            ownerKey={ownerKey}
            currency={curUnit}
            actualAssets={activeCurrency.assets}
          />
        </>
      )}

      {/* Data Gaps & Scope Summary */}
      {activeCurrency.data_gaps.length > 0 && (
        <section className="card">
          <div className="section-heading">
            <div>
              <span className="eyebrow">DATA COVERAGE &amp; GAPS</span>
              <h2>数据缺口与口径提示</h2>
            </div>
            <button type="button" className="text-button" onClick={onOpenPositions}>
              前往「我的组合」处理 →
            </button>
          </div>
          <ul className="quality-list">
            {activeCurrency.data_gaps.map((gap) => (
              <li key={gap.kind}>{gap.message}</li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}
