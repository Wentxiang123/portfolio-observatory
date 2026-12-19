import {
  formatDateTime,
  formatPct,
  parseExactDecimal,
  validatePublicHttpsUrl,
  type CurrencyInsight,
  type InsightAsset,
  type PortfolioInsights,
} from './holdings'
import {
  resolveAssetDisplay,
  type ProfileBookmark,
  type ResearchProfile,
} from './researchProfiles'

export type NewsRefreshStatus =
  | 'no_subscription'
  | 'never_refreshed'
  | 'ok_no_new'
  | 'partial_failure'
  | 'cache_stale'

export type NewsEntryTier =
  | 'regulatory'
  | 'issuer'
  | 'third_party'
  | 'bookmark'
  | 'market_link'

export type ResearchEntry = {
  institution: string
  url: string
  entry_tier: NewsEntryTier | string
  tier_label: string
  entry_level: string
  entry_level_label: string
  scope: string
  access_mode: string
  access_mode_label: string
  auto_fetched: boolean
  auto_subscribe: boolean
  copy_code: string | null
  search_hint: string | null
  provenance: string[]
}

export type AssetResearchInfo = {
  key: string
  symbol: string
  display_name?: string | null
  currency: string
  confirmed: boolean
  asset_type: string
  display_category: string
  market: string
  market_symbol: string
  canonical_code: string | null
  target_codes: Record<string, string>
  crypto_tag: 'stock_token' | 'derivative' | null
  is_derivative: boolean
  has_research_entry: boolean
  research_entries: ResearchEntry[]
  market_links: ResearchEntry[]
  gap_kind: string | null
  gap_reason: string | null
  refresh_status: NewsRefreshStatus | string
  refresh_status_label: string
  refreshable: boolean
  auto_fetch_boundary: string
  profile?: ResearchProfile | null
  tags?: string[]
  bookmarks?: ProfileBookmark[]
}

export type NewsCurrencyCoverage = {
  effective_asset_count: number
  confirmed_identity_count: number
  with_research_link_count: number
  refreshable_count: number
}

export type NewsCurrencyOverview = {
  currency: string
  asset_keys: string[]
  coverage: NewsCurrencyCoverage
  missing_entry_keys: string[]
}

export type NewsOverview = {
  owner_fingerprint: string
  ledger_version: number | null
  auto_refresh_enabled: boolean
  last_refresh_result: {
    status: NewsRefreshStatus | string
    status_label: string
    message: string
  }
  currencies: NewsCurrencyOverview[]
  assets_by_key: Record<string, AssetResearchInfo>
  profiles_by_key?: Record<string, ResearchProfile>
  unmatched_profiles?: ResearchProfile[]
  available_tags?: string[]
}

export type ResearchReportItem = {
  id: string
  account_id: string
  account_scope: string
  ledger_version: number
  created_at: string
  download_url: string
}

export type LegacyHistoricalExcerpt = {
  id: string
  title: string
  as_of: string
  sha256: string
  excerpt_sha256: string
  excerpt_scope: string
  download_url: string
}

export type ResearchReportsPage = {
  owner_fingerprint: string
  items: ResearchReportItem[]
  total: number
  limit: number
  has_more: boolean
  next_cursor: string | null
  legacy_excerpts: LegacyHistoricalExcerpt[]
}

export const REFRESH_STATUS_META: Record<NewsRefreshStatus, { label: string; tone: '' | 'green' | 'warn' }> = {
  no_subscription: { label: '无订阅', tone: '' },
  never_refreshed: { label: '从未刷新', tone: '' },
  ok_no_new: { label: '成功无新增', tone: 'green' },
  partial_failure: { label: '部分失败', tone: 'warn' },
  cache_stale: { label: '缓存过期', tone: 'warn' },
}

export function refreshStatusMeta(status?: string | null, fallbackLabel?: string): { label: string; tone: '' | 'green' | 'warn' } {
  if (status && status in REFRESH_STATUS_META) {
    return REFRESH_STATUS_META[status as NewsRefreshStatus]
  }
  return { label: fallbackLabel || '无订阅', tone: '' }
}

export const DEFAULT_CONCENTRATION_THRESHOLDS = {
  warnPct: 30,
  highPct: 50,
} as const

export type ConcentrationThresholds = {
  warnPct: number
  highPct: number
}

export type NewsAlertTarget =
  | { kind: 'positions'; assetKey?: string }
  | { kind: 'insights'; currency: string }

export type NewsCurrencyAlert = {
  id: string
  level: 'info' | 'warn' | 'high'
  category: string
  message: string
  target: NewsAlertTarget
  actionLabel: string
}

export type ReferenceQuoteIssueSummary = {
  failedCount: number
  staleCount: number
  firstFailedAssetKey?: string
  firstStaleAssetKey?: string
}

export function pickDefaultNewsCurrency(
  currencies: CurrencyInsight[],
  preferredCurrency?: string,
): string {
  if (preferredCurrency && currencies.some((c) => c.currency === preferredCurrency)) {
    return preferredCurrency
  }
  const withAssets = currencies.find((c) => c.total_asset_count > 0)
  return withAssets?.currency ?? currencies[0]?.currency ?? ''
}

export function buildInsightsKeySignature(insights: PortfolioInsights | undefined): string {
  if (!insights) return ''
  return insights.currencies
    .map((c) => `${c.currency}:${c.assets.map((a) => a.key).sort().join(',')}`)
    .sort()
    .join('|')
}

export function hasOverviewKeyMismatch(
  insights: PortfolioInsights | undefined,
  overview: NewsOverview | null,
): boolean {
  if (!insights || !overview) return false
  const insCurrencies = insights.currencies.map((c) => c.currency).sort()
  const ovCurrencies = overview.currencies.map((c) => c.currency).sort()
  if (insCurrencies.length !== ovCurrencies.length) return true
  for (let i = 0; i < insCurrencies.length; i += 1) {
    if (insCurrencies[i] !== ovCurrencies[i]) return true
  }
  const ovByCur = new Map(overview.currencies.map((c) => [c.currency, c]))
  for (const cur of insights.currencies) {
    const ovCur = ovByCur.get(cur.currency)
    if (!ovCur) return true
    const insKeys = new Set(cur.assets.map((a) => a.key))
    const ovKeys = new Set(ovCur.asset_keys)
    if (insKeys.size !== ovKeys.size) return true
    for (const key of insKeys) {
      if (!ovKeys.has(key) || !(key in overview.assets_by_key)) {
        return true
      }
    }
  }
  return false
}

/**
 * Exact decimal comparison between a fractional weight string (e.g. "0.30", "0.5001")
 * and a percentage threshold (e.g. 30, 50). Returns -1 (<), 0 (==), 1 (>), or null.
 */
export function compareWeightToPctThreshold(
  weightStr: string | null | undefined,
  thresholdPct: number,
): -1 | 0 | 1 | null {
  if (weightStr == null || weightStr === '' || !Number.isFinite(thresholdPct)) return null
  const weight = parseExactDecimal(weightStr)
  const pct = parseExactDecimal(String(thresholdPct))
  if (!weight || !pct) return null
  // Compare weight against pct / 100 -> weight * 100 vs pct
  const wScale = weight.scale
  const pScale = pct.scale + 2
  const maxScale = Math.max(wScale, pScale)
  const lhs = weight.unscaled * 10n ** BigInt(maxScale - wScale)
  const rhs = pct.unscaled * 10n ** BigInt(maxScale - pScale)
  if (lhs < rhs) return -1
  if (lhs > rhs) return 1
  return 0
}

export function summarizeReferenceQuoteIssues(assets: InsightAsset[]): ReferenceQuoteIssueSummary {
  let failedCount = 0
  let staleCount = 0
  let firstFailedAssetKey: string | undefined
  let firstStaleAssetKey: string | undefined

  for (const asset of assets) {
    for (const row of asset.rows) {
      const rq = row.reference_quote
      // Unverified holdings (no reference_quote record) are NEVER treated as failed or stale.
      if (!rq) continue
      if (rq.error) {
        failedCount += 1
        if (!firstFailedAssetKey) firstFailedAssetKey = asset.key
      } else if (rq.stale) {
        staleCount += 1
        if (!firstStaleAssetKey) firstStaleAssetKey = asset.key
      }
    }
  }

  return {
    failedCount,
    staleCount,
    firstFailedAssetKey,
    firstStaleAssetKey,
  }
}

export function formatNewsDateRange(cur: CurrencyInsight): string {
  if (!cur.as_of_max) return '暂无估值时间'
  if (cur.mixed_dates || cur.mixed_as_of) {
    if (cur.as_of_min && cur.as_of_min !== cur.as_of_max) {
      return `${formatDateTime(cur.as_of_min)} ~ ${formatDateTime(cur.as_of_max)}`
    }
    return `${formatDateTime(cur.as_of_max)}（含未标注时点明细）`
  }
  return formatDateTime(cur.as_of_max)
}

export function buildCurrencyAlerts(
  cur: CurrencyInsight,
  thresholds: ConcentrationThresholds = DEFAULT_CONCENTRATION_THRESHOLDS,
  profilesByKey?: Record<string, ResearchProfile>,
): NewsCurrencyAlert[] {
  const alerts: NewsCurrencyAlert[] = []
  const unit = cur.currency
  const denom = parseExactDecimal(cur.total_with_cash)
  const denomPositive = Boolean(denom && denom.unscaled > 0n)
  const valuedScopeLabel = cur.complete_valuation
    ? `${unit} 总仓位（含现金）`
    : `${unit} 已估值部分（含现金）`

  // 1. Concentration alerts (strictly > warnPct / > highPct; > highPct displays ONLY the higher tier)
  const conc = cur.concentration
  if (denomPositive && conc.largest && conc.largest.weight != null) {
    const largestLabel = resolveAssetDisplay(conc.largest.symbol, conc.largest.key, profilesByKey).inlineText
    const cmpHigh = compareWeightToPctThreshold(conc.largest.weight, thresholds.highPct)
    const cmpWarn = compareWeightToPctThreshold(conc.largest.weight, thresholds.warnPct)
    const partialSuffix = conc.largest.partial_valuation ? '（该资产仅已知部分估值）' : ''
    if (cmpHigh === 1) {
      alerts.push({
        id: 'concentration-high',
        level: 'high',
        category: '集中度提示',
        message: `第一大仓位 ${largestLabel} 占${valuedScopeLabel} ${formatPct(conc.largest.weight)}（超过 ${thresholds.highPct}% 高警示阈值）${partialSuffix}，资产特有事件可能显著影响同币种持仓。`,
        target: { kind: 'insights', currency: unit },
        actionLabel: '前往组合透视',
      })
    } else if (cmpWarn === 1) {
      alerts.push({
        id: 'concentration-warn',
        level: 'warn',
        category: '集中度提示',
        message: `第一大仓位 ${largestLabel} 占${valuedScopeLabel} ${formatPct(conc.largest.weight)}（超过 ${thresholds.warnPct}% 阈值）${partialSuffix}，建议重点核查该标的公告与风险。`,
        target: { kind: 'insights', currency: unit },
        actionLabel: '前往组合透视',
      })
    }
  }

  if (denomPositive && conc.use_top3 && conc.top3_weight != null && conc.top3_assets.length > 0) {
    const names = conc.top3_assets
      .map((a) => resolveAssetDisplay(a.symbol, a.key, profilesByKey).inlineText)
      .join(' / ')
    alerts.push({
      id: 'concentration-top3',
      level: 'info',
      category: '前三大集中度',
      message: `前三大持仓（${names}）合计占${valuedScopeLabel} ${formatPct(conc.top3_weight)}（不含现金，仅统计 ${unit} 同币种）。`,
      target: { kind: 'insights', currency: unit },
      actionLabel: '查看组合结构',
    })
  }

  // 2. Source conflicts: display needs_choice_rows and conflict_rows SEPARATELY (never sum them)
  if (cur.needs_choice_rows > 0) {
    const targetAsset = cur.assets.find((a) => a.needs_choice)
    alerts.push({
      id: 'needs-choice-rows',
      level: 'warn',
      category: '待确认来源',
      message: `有 ${cur.needs_choice_rows} 笔持仓同时存在账单与手填记录且尚未选择口径，请前往「我的组合」确认。`,
      target: { kind: 'positions', assetKey: targetAsset?.key },
      actionLabel: '定位冲突行',
    })
  }
  if (cur.conflict_rows > 0) {
    const targetAsset = cur.assets.find((a) => a.conflict)
    const resolvedCount = Math.max(0, cur.conflict_rows - cur.needs_choice_rows)
    const detailText =
      cur.needs_choice_rows > 0
        ? `（其中 ${cur.needs_choice_rows} 笔待确认、${resolvedCount} 笔已选生效口径，两类行数不重复相加）`
        : '（均已选定生效口径，账单原记录仍保留可核对）'
    alerts.push({
      id: 'conflict-rows',
      level: 'info',
      category: '账单与手填并存',
      message: `当前币种共有 ${cur.conflict_rows} 笔账单与手填并存记录${detailText}。`,
      target: { kind: 'positions', assetKey: targetAsset?.key },
      actionLabel: '核对来源行',
    })
  }

  // 3. Missing valuation rows
  if (cur.missing_value_rows > 0) {
    const targetAsset = cur.assets.find((a) => a.missing_value_rows > 0 || a.known_value == null)
    alerts.push({
      id: 'missing-value-rows',
      level: 'warn',
      category: '缺价持仓',
      message: `有 ${cur.missing_value_rows} 笔持仓缺少估值价格，相关权重仅按已估值部分计算，缺价资产仍保留在观察清单中。`,
      target: { kind: 'positions', assetKey: targetAsset?.key },
      actionLabel: '前往补充估值',
    })
  }

  // 4. Derivative assets
  if (cur.derivative_asset_count > 0) {
    alerts.push({
      id: 'derivative-assets',
      level: 'info',
      category: '衍生品/合约',
      message: `有 ${cur.derivative_asset_count} 项衍生品或合约持仓，不继承现货研究入口，也不纳入首版普通多头情景测算。`,
      target: { kind: 'insights', currency: unit },
      actionLabel: '查看组合透视',
    })
  }

  // 5. Mixed valuation timestamps
  if (cur.mixed_as_of) {
    alerts.push({
      id: 'mixed-as-of',
      level: 'info',
      category: '估值时点差异',
      message: `当前 ${unit} 持仓包含不同估值时点（${formatNewsDateRange(cur)}），跨时点对比权重与盈亏时请注意时间边界。`,
      target: { kind: 'insights', currency: unit },
      actionLabel: '查看时点口径',
    })
  }

  // 6. Reference quote verification issues (listed separately; unverified rows NEVER counted as failed)
  const refIssues = summarizeReferenceQuoteIssues(cur.assets)
  if (refIssues.failedCount > 0) {
    alerts.push({
      id: 'ref-quote-failed',
      level: 'warn',
      category: '参考价核验失败',
      message: `有 ${refIssues.failedCount} 笔手填持仓的最近一次参考价核验失败（仅统计已尝试核验项，未核验不计为失败）。`,
      target: { kind: 'positions', assetKey: refIssues.firstFailedAssetKey },
      actionLabel: '定位核验行',
    })
  }
  if (refIssues.staleCount > 0) {
    alerts.push({
      id: 'ref-quote-stale',
      level: 'warn',
      category: '参考价已过期',
      message: `有 ${refIssues.staleCount} 笔手填持仓的已存参考价早于最近交易日收盘或已过期，未用于估算与对账。`,
      target: { kind: 'positions', assetKey: refIssues.firstStaleAssetKey },
      actionLabel: '定位参考价行',
    })
  }

  // 7. Remaining data_gaps (excluding kinds already presented above to avoid any duplicate alerts)
  const coveredGapKinds = new Set(['missing_value', 'needs_choice', 'derivative'])
  for (const gap of cur.data_gaps) {
    if (coveredGapKinds.has(gap.kind)) continue
    if (gap.kind === 'unclassified') {
      const targetAsset = cur.assets.find((a) => a.display_category === 'unclassified')
      alerts.push({
        id: `gap-${gap.kind}`,
        level: 'info',
        category: '待分类持仓',
        message: gap.message,
        target: { kind: 'positions', assetKey: targetAsset?.key },
        actionLabel: '补充分类',
      })
    } else if (gap.kind === 'cost_conflict') {
      const targetAsset = cur.assets.find((a) => a.has_cost_conflict)
      alerts.push({
        id: `gap-${gap.kind}`,
        level: 'warn',
        category: '成本口径冲突',
        message: gap.message,
        target: { kind: 'positions', assetKey: targetAsset?.key },
        actionLabel: '核对成本行',
      })
    } else {
      alerts.push({
        id: `gap-${gap.kind}`,
        level: 'info',
        category: gap.kind === 'pnl_excluded' ? '浮盈亏口径说明' : '数据缺口',
        message: gap.message,
        target: { kind: 'insights', currency: unit },
        actionLabel: '查看组合透视',
      })
    }
  }

  return alerts
}

export function isRenderableExternalHttpsUrl(url: string | null | undefined): boolean {
  if (!url) return false
  const check = validatePublicHttpsUrl(url)
  return check.valid && Boolean(check.normalized)
}
