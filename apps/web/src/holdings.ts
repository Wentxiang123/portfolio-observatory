export type Account = {
  id: string
  name: string
  platform: string
  currency: string
  confirmed_at: string | null
}

export type ProfitKind = 'holding' | 'cumulative' | 'unspecified'
export type AggregatedProfitKind = ProfitKind | 'mixed'
export type AssetType = 'stock' | 'etf' | 'fund' | 'crypto' | 'other'
export type DisplayCategory = 'stock' | 'etf' | 'fund' | 'crypto' | 'cash' | 'unclassified'
export type HoldingSource = 'manual' | 'ledger'

export const UNASSIGNED_ACCOUNT_PREFIX = 'unassigned:'
export const COMMON_CURRENCIES = ['CNY', 'USD', 'MYR', 'USDT', 'HKD', 'EUR', 'JPY', 'GBP', 'USDC'] as const

export type ReferenceQuote = {
  price: string | null
  currency: string
  as_of: string | null
  source: string | null
  delay_label: string | null
  market_state: string | null
  freshness: string | null
  stale: boolean
  manual_entry: boolean
  error: string | null
  checked_at: string | null
}

export type QuoteReconciliation = {
  status: 'aligned' | 'minor_diff' | 'mismatch' | 'stale_quote'
  reference_price: string
  reference_as_of: string | null
  reference_source: string | null
  quote_value: string | null
  value_diff: string | null
  value_diff_pct: string | null
  implied_price: string | null
  message: string
}

export type ViewPosition = {
  account_id: string
  account_name: string | null
  platform: string | null
  has_source?: boolean
  currency: string
  symbol: string
  asset_type: AssetType | string
  display_category?: DisplayCategory | string
  market: string | null
  market_symbol: string | null
  market_url: string | null
  source: HoldingSource
  value: string | null
  quantity: string | null
  entered_quantity?: string | null
  quantity_source?: 'entered' | 'estimated_from_quote' | 'ledger' | 'none'
  quantity_is_estimated?: boolean
  cost: string | null
  entered_cost?: string | null
  cost_source?: 'entered' | 'derived_from_holding_profit' | 'ledger' | 'none'
  cost_is_estimated?: boolean
  avg_cost?: string | null
  avg_cost_is_estimated?: boolean
  profit: string | null
  return: string | null
  as_of: string | null
  profit_kind: ProfitKind
  reported_profit?: string | null
  reported_profit_kind?: ProfitKind
  cost_conflict?: boolean
  cost_conflict_kind?: 'unit_cost_suspected' | 'cost_profit_mismatch' | 'negative_implied_cost' | null
  cost_conflict_message?: string | null
  reference_quote?: ReferenceQuote | null
  quote_reconciliation?: QuoteReconciliation | null
  quote_verifiable?: boolean
  note?: string | null
  quote_source?: string | null
  quote_price?: string | null
  quote_delay_label?: string | null
  quote_freshness?: string | null
  quote_nav_date?: string | null
  source_choice?: HoldingSource | null
  manual_id: string | null
  conflict: boolean
  needs_choice: boolean
  instrument_key?: string
  instrument_confirmed?: boolean
  canonical_code?: string | null
}

export type PortfolioAssetSource = {
  account_id: string
  account_name: string | null
  platform: string | null
  has_source: boolean
  source: HoldingSource
}

export type PortfolioAsset = {
  key: string
  confirmed: boolean
  symbol: string
  currency: string
  asset_type: AssetType | string
  display_category?: DisplayCategory | string
  market: string | null
  market_symbol: string | null
  market_url: string | null
  value: string | null
  known_value: string | null
  value_complete: boolean
  cost: string | null
  cost_is_estimated?: boolean
  quantity: string | null
  quantity_is_estimated?: boolean
  avg_cost?: string | null
  avg_cost_is_estimated?: boolean
  profit: string | null
  return: string | null
  profit_kind: AggregatedProfitKind
  as_of: string | null
  mixed_as_of: boolean
  row_count: number
  has_manual: boolean
  has_ledger: boolean
  conflict_count: number
  needs_choice_count: number
  conflict: boolean
  needs_choice: boolean
  has_cost_conflict?: boolean
  has_quote_reconciliation_issue?: boolean
  reference_quote?: ReferenceQuote | null
  sources: PortfolioAssetSource[]
  rows: ViewPosition[]
}

export type HoldingGroup = {
  manual_cash?: string | null
  ledger_cash?: string
  currency: string
  cash: string
  market_value: string
  total_value: string
  complete: boolean
  count: number
  asset_count?: number
}

export type ManualItem = {
  id: string
  account_id: string
  account_name: string | null
  platform: string | null
  has_source?: boolean
  currency: string
  symbol: string
  value: string
  profit: string | null
  cost: string | null
  quantity: string | null
  profit_kind: ProfitKind
  asset_type: AssetType | string
  market: string | null
  market_symbol: string | null
  note: string | null
  source_choice: HoldingSource | null
  archived: boolean
  as_of: string
  created_at: string
}

export type ExcludedLedgerItem = {
  account_id: string
  account_name: string | null
  platform: string | null
  has_source?: boolean
  currency: string
  symbol: string
  value: string | null
  cost: string | null
  quantity: string | null
  profit: string | null
  return: string | null
  as_of: string | null
  quote_source?: string | null
  quote_price?: string | null
  quote_delay_label?: string | null
  quote_freshness?: string | null
  quote_nav_date?: string | null
  asset_type: AssetType | string
  display_category?: DisplayCategory | string
  market: string | null
  market_symbol: string | null
  market_url: string | null
  excluded_at: string | null
  has_manual_override: boolean
}

export type HoldingView = {
  assets?: PortfolioAsset[]
  positions: ViewPosition[]
  groups: HoldingGroup[]
  manual_items: ManualItem[]
  excluded_ledger_items?: ExcludedLedgerItem[]
}

export type ManualDeleteResult = { deleted: number; replayed: boolean }
export type LedgerExclusionResult = { excluded: boolean; already: boolean }
export type ManualQuoteVerifyItem = {
  canonical_key: string
  symbol: string
  currency: string
  ok: boolean
  price?: string
  as_of?: string
  source?: string
  stale?: boolean
  freshness?: string
  error?: string
}
export type ManualQuoteVerifyResult = {
  checked: number
  updated: number
  failed: number
  results: ManualQuoteVerifyItem[]
  message?: string
}
export type ManualReferenceQuoteResult = {
  canonical_key: string
  reference_quote: ReferenceQuote | null
}

export type InsightRow = ViewPosition & {
  display_category: DisplayCategory | string
  crypto_tag: 'stock_token' | 'derivative' | null
  holding_pnl_included: boolean
  holding_pnl_reason: string
}

export type InsightAsset = {
  key: string
  confirmed: boolean
  symbol: string
  currency: string
  asset_type: AssetType | string
  display_category: DisplayCategory | string
  crypto_tag: 'stock_token' | 'derivative' | null
  market: string
  market_symbol: string
  market_url: string | null
  value: string | null
  known_value: string | null
  value_complete: boolean
  partial_valuation: boolean
  missing_value_rows: number
  weight: string | null
  cost: string | null
  cost_is_estimated?: boolean
  quantity: string | null
  quantity_is_estimated?: boolean
  avg_cost?: string | null
  avg_cost_is_estimated?: boolean
  has_cost_conflict?: boolean
  return: string | null
  holding_pnl: string | null
  holding_pnl_covered_value: string
  holding_pnl_coverage: string | null
  holding_pnl_status: 'full' | 'partial' | 'none'
  holding_pnl_included_rows: number
  holding_pnl_excluded_rows: number
  holding_pnl_excluded_reasons: string[]
  as_of_min: string | null
  as_of_max: string | null
  mixed_as_of: boolean
  row_count: number
  has_manual: boolean
  has_ledger: boolean
  conflict_count: number
  needs_choice_count: number
  conflict: boolean
  needs_choice: boolean
  is_derivative: boolean
  scenario_eligible: boolean
  scenario_ineligible_reason: string | null
  rows: InsightRow[]
}

export type ConcentrationEntry = {
  key: string
  symbol: string
  value: string
  weight: string | null
  partial_valuation: boolean
}

export type ConcentrationInsight = {
  use_top3: boolean
  largest: ConcentrationEntry | null
  second_largest: ConcentrationEntry | null
  top3_value: string | null
  top3_weight: string | null
  top3_assets: ConcentrationEntry[]
}

export type CategoryInsight = {
  category: DisplayCategory | string
  valued_market_value: string
  weight: string | null
  asset_count: number
  valued_asset_count: number
  holding_pnl: string | null
  holding_pnl_covered_value: string
  holding_pnl_coverage: string | null
  has_stock_token: boolean
}

export type DataGap = {
  kind: 'missing_value' | 'needs_choice' | 'unclassified' | 'pnl_excluded' | 'derivative' | string
  count: number
  message: string
}

export type CurrencyInsight = {
  currency: string
  cash: string
  cash_weight?: string | null
  valued_market_value: string
  total_with_cash: string
  complete_valuation: boolean
  total_asset_count: number
  valued_asset_count: number
  unvalued_asset_count: number
  total_row_count: number
  missing_value_rows: number
  conflict_rows: number
  needs_choice_rows: number
  derivative_asset_count: number
  unclassified_asset_count: number
  as_of_min: string | null
  as_of_max: string | null
  mixed_as_of: boolean
  mixed_dates: boolean
  known_holding_pnl: string | null
  pnl_covered_value: string
  pnl_coverage: string | null
  pnl_included_rows: number
  pnl_excluded_rows: number
  pnl_excluded_value: string
  concentration: ConcentrationInsight
  categories: CategoryInsight[]
  pnl_ranking_keys: string[]
  assets: InsightAsset[]
  data_gaps: DataGap[]
}

export type PortfolioInsights = {
  currencies: CurrencyInsight[]
}

export type FxRates = {
  base: string
  rates: Record<string, string>
  source: string | null
  as_of: string | null
  fetched_at: string | null
  stale: boolean
  error: string | null
  ttl_minutes?: number
  supported_currencies?: string[]
}

export type ManualHoldingInput = {
  account_id?: string | null
  currency?: string | null
  symbol: string
  value: string
  as_of: string
  profit?: string | null
  profit_kind?: ProfitKind
  cost?: string | null
  unit_cost?: string | null
  quantity?: string | null
  asset_type?: AssetType
  market?: string
  market_symbol?: string
  note?: string
  expected_id?: string | null
  source_choice?: HoldingSource | null
  archived?: boolean
}

export type ManualPreviewResult = { saved: number }
export type ManualBatchResult = { saved: number; replayed: boolean }

export const ASSET_TYPE_LABELS: Record<string, string> = {
  stock: '股票',
  etf: 'ETF',
  fund: '场外基金',
  crypto: '加密货币',
  other: '待分类',
}

export const DISPLAY_CATEGORY_LABELS: Record<string, string> = {
  stock: '股票',
  etf: 'ETF',
  fund: '场外基金',
  crypto: '加密货币',
  cash: '现金',
  unclassified: '待分类',
  other: '待分类',
}

export const PROFIT_KIND_LABELS: Record<ProfitKind, string> = {
  unspecified: '未指定口径',
  holding: '持仓盈亏',
  cumulative: '累计盈亏',
}

export const AGGREGATED_PROFIT_KIND_LABELS: Record<AggregatedProfitKind, string> = {
  ...PROFIT_KIND_LABELS,
  mixed: '含不同收益口径',
}

export const MARKET_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: '未指定' },
  { value: 'FUND_CN', label: '国内基金 (FUND_CN)' },
  { value: 'US', label: '美股 (US)' },
  { value: 'HK', label: '港股 (HK)' },
  { value: 'CN_SH', label: '沪市 A 股 (CN_SH)' },
  { value: 'CN_SZ', label: '深市 A 股 (CN_SZ)' },
  { value: 'MY', label: '马股 Bursa (MY)' },
  { value: 'JP', label: '日股 (JP)' },
  { value: 'GB', label: '英股 (GB)' },
  { value: 'CRYPTO', label: '加密货币 (CRYPTO)' },
]

export const FIELD_LABELS: Record<string, string> = {
  account_id: '来源账户',
  currency: '计价币种',
  symbol: '标的代码',
  value: '当前市值',
  as_of: '估值时间',
  profit: '收益',
  profit_kind: '收益口径',
  cost: '成本',
  quantity: '数量/份额',
  asset_type: '资产类型',
  market: '交易市场',
  market_symbol: '行情代码',
  note: '备注',
  expected_id: '记录版本',
  source_choice: '来源选择',
  archived: '清仓状态',
  url: '行情网址',
  items: '提交列表',
  request_id: '请求 ID',
}

export function fieldLabel(field: string): string {
  return FIELD_LABELS[field] ?? field
}

export function platformLabel(platform?: string | null): string {
  if (!platform) return ''
  return platform === 'Alipay' ? '支付宝' : platform
}

export function isUnassignedAccountId(accountId?: string | null): boolean {
  return Boolean(accountId && accountId.startsWith(UNASSIGNED_ACCOUNT_PREFIX))
}

export function unassignedAccountId(currency: string): string {
  return `${UNASSIGNED_ACCOUNT_PREFIX}${currency.trim().toUpperCase()}`
}

export function storageAccountId(accountId: string, currency: string): string {
  const trimmed = accountId.trim()
  if (trimmed) return trimmed
  const cur = currency.trim().toUpperCase()
  return cur ? unassignedAccountId(cur) : ''
}

export function sourceDisplayLabel(item: {
  has_source?: boolean
  account_id?: string | null
  platform?: string | null
  account_name?: string | null
}): string {
  if (item.has_source === false || isUnassignedAccountId(item.account_id)) {
    return '未指定来源'
  }
  const plat = platformLabel(item.platform)
  const name = (item.account_name ?? '').trim()
  if (plat && name) {
    return name.toLowerCase().startsWith(plat.toLowerCase()) ? name : `${plat} · ${name}`
  }
  return plat || name || '未指定来源'
}

export function sourceShortLabel(item: {
  has_source?: boolean
  account_id?: string | null
  platform?: string | null
  account_name?: string | null
}): string {
  if (item.has_source === false || isUnassignedAccountId(item.account_id)) {
    return '未指定来源'
  }
  return platformLabel(item.platform) || (item.account_name ?? '').trim() || '未指定来源'
}

export function trimDecimalForInput(value: string | null | undefined): string {
  if (value == null) return ''
  const trimmed = value.trim()
  if (!trimmed) return ''
  if (!/^[+-]?\d+\.\d+$/.test(trimmed)) return trimmed
  const stripped = trimmed.replace(/0+$/, '').replace(/\.$/, '')
  return stripped === '-0' ? '0' : stripped
}

export function normalizeSymbolKey(symbol: string): string {
  return symbol.trim().toUpperCase()
}

export type ExactDecimal = { unscaled: bigint; scale: number }

function parseDecimalCore(raw: string, allowExponent: boolean): ExactDecimal | null {
  const trimmed = raw.trim()
  if (!trimmed) return null
  if (!allowExponent) {
    if (!/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(trimmed)) return null
    const neg = trimmed.startsWith('-')
    const unsigned = trimmed.replace(/^[+-]/, '')
    const [intPart = '0', fracPart = ''] = unsigned.split('.')
    const digits = `${intPart || '0'}${fracPart}`
    const unscaled = BigInt(digits)
    return { unscaled: neg ? -unscaled : unscaled, scale: fracPart.length }
  }
  const match = /^([+-]?)(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/.exec(trimmed)
  if (!match) return null
  const neg = match[1] === '-'
  const intPart = match[2] ?? '0'
  const fracPart = match[3] ?? match[4] ?? ''
  const exp = match[5] ? Number.parseInt(match[5], 10) : 0
  if (!Number.isSafeInteger(exp) || Math.abs(exp) > 1000) return null
  const rawDigits = `${intPart}${fracPart}`
  let unscaled = BigInt(rawDigits)
  let scale = fracPart.length - exp
  if (scale < 0) {
    unscaled *= 10n ** BigInt(-scale)
    scale = 0
  }
  return { unscaled: neg ? -unscaled : unscaled, scale }
}

export function parseExactDecimal(raw: string | number): ExactDecimal | null {
  if (typeof raw === 'number') {
    if (!Number.isFinite(raw)) return null
    return parseDecimalCore(String(raw), true)
  }
  return parseDecimalCore(raw, true)
}

function addExact(a: ExactDecimal, b: ExactDecimal): ExactDecimal {
  const scale = Math.max(a.scale, b.scale)
  const au = a.unscaled * 10n ** BigInt(scale - a.scale)
  const bu = b.unscaled * 10n ** BigInt(scale - b.scale)
  return { unscaled: au + bu, scale }
}

function roundHalfUpAbs(abs: bigint, fromScale: number, toScale: number): bigint {
  if (toScale >= fromScale) {
    return abs * 10n ** BigInt(toScale - fromScale)
  }
  const factor = 10n ** BigInt(fromScale - toScale)
  const q = abs / factor
  const r = abs % factor
  return r * 2n >= factor ? q + 1n : q
}

function divExact(num: ExactDecimal, den: ExactDecimal, minOutScale = 24, minSigDigits = 4): ExactDecimal | null {
  if (den.unscaled === 0n) return null
  if (num.unscaled === 0n) return { unscaled: 0n, scale: 0 }
  const neg = (num.unscaled < 0n) !== (den.unscaled < 0n)
  const absNum = num.unscaled < 0n ? -num.unscaled : num.unscaled
  const absDen = den.unscaled < 0n ? -den.unscaled : den.unscaled

  // Estimate magnitude of |num / den| to ensure non-zero results never underflow to 0.
  const numDigits = absNum.toString().length - num.scale
  const denDigits = absDen.toString().length - den.scale
  const approxOrder = numDigits - denDigits
  const neededScale = approxOrder < 0 ? -approxOrder + minSigDigits + 2 : 0
  const outScale = Math.max(minOutScale, neededScale)

  const powerShift = den.scale + outScale - num.scale
  let scaledNum: bigint
  let scaledDen: bigint
  if (powerShift >= 0) {
    scaledNum = absNum * 10n ** BigInt(powerShift)
    scaledDen = absDen
  } else {
    scaledNum = absNum
    scaledDen = absDen * 10n ** BigInt(-powerShift)
  }
  const q = scaledNum / scaledDen
  const r = scaledNum % scaledDen
  const rounded = r * 2n >= scaledDen ? q + 1n : q
  return { unscaled: neg ? -rounded : rounded, scale: outScale }
}

export function formatExactDecimal(d: ExactDecimal): string {
  const neg = d.unscaled < 0n
  const abs = neg ? -d.unscaled : d.unscaled
  if (abs === 0n) return '0'
  if (d.scale === 0) return `${neg ? '-' : ''}${abs.toString()}`
  const str = abs.toString().padStart(d.scale + 1, '0')
  const intPart = str.slice(0, str.length - d.scale)
  const fracPart = str.slice(str.length - d.scale).replace(/0+$/, '')
  const sign = neg ? '-' : ''
  return fracPart ? `${sign}${intPart}.${fracPart}` : `${sign}${intPart}`
}

export function sumExactDecimalStrings(values: (string | null | undefined)[]): string {
  let acc: ExactDecimal = { unscaled: 0n, scale: 0 }
  for (const v of values) {
    if (v == null || v === '') continue
    const parsed = parseExactDecimal(v)
    if (parsed) acc = addExact(acc, parsed)
  }
  return formatExactDecimal(acc)
}

export function subtractExactDecimalStrings(
  left: string | number | null | undefined,
  right: string | number | null | undefined,
): string | null {
  if (left == null || right == null) return null
  if (typeof left === 'string' && left.trim() === '') return null
  if (typeof right === 'string' && right.trim() === '') return null
  const a = parseExactDecimal(left)
  const b = parseExactDecimal(right)
  if (!a || !b) return null
  return formatExactDecimal(addExact(a, { unscaled: -b.unscaled, scale: b.scale }))
}

export function divideExactDecimalStrings(numStr: string, denStr: string): string | null {
  const num = parseExactDecimal(numStr)
  const den = parseExactDecimal(denStr)
  if (!num || !den) return null
  const q = divExact(num, den, 12, 4)
  return q ? formatExactDecimal(q) : null
}

export function getFxCrossRate(
  fromCur: string,
  toCur: string,
  rates: Record<string, string> | undefined,
): string | null {
  const src = fromCur.trim().toUpperCase()
  const dst = toCur.trim().toUpperCase()
  if (!src || !dst) return null
  if (src === dst) return '1'
  if (!rates) return null
  const rSrc = rates[src]
  const rDst = rates[dst]
  if (!rSrc || !rDst) return null
  const dSrc = parseExactDecimal(rSrc)
  const dDst = parseExactDecimal(rDst)
  if (!dSrc || !dDst || dSrc.unscaled <= 0n || dDst.unscaled <= 0n) return null
  const q = divExact(dDst, dSrc, 12, 6)
  return q ? formatExactDecimal(q) : null
}

export function convertCurrencyAmount(
  amount: string | number | null | undefined,
  fromCur: string,
  toCur: string,
  rates: Record<string, string> | undefined,
): string | null {
  if (amount == null || amount === '') return null
  const dAmt = parseExactDecimal(amount)
  if (!dAmt) return null
  const src = fromCur.trim().toUpperCase()
  const dst = toCur.trim().toUpperCase()
  if (src === dst) return formatExactDecimal(dAmt)
  if (!rates) return null
  const rSrc = rates[src]
  const rDst = rates[dst]
  if (!rSrc || !rDst) return null
  const dSrc = parseExactDecimal(rSrc)
  const dDst = parseExactDecimal(rDst)
  if (!dSrc || !dDst || dSrc.unscaled <= 0n || dDst.unscaled <= 0n) return null
  const prod = mulExact(dAmt, dDst)
  const q = divExact(prod, dSrc, 12, 6)
  return q ? formatExactDecimal(q) : null
}

function formatGroupedInt(intDigits: string): string {
  return intDigits.replace(/\B(?=(\d{3})+(?!\d))/g, ',')
}

function formatExactDisplay(
  d: ExactDecimal,
  opts: { minDigits: number; maxDigits: number; signed?: boolean; sigDigits?: number },
): string {
  const { minDigits, maxDigits, signed = false, sigDigits = 4 } = opts
  if (d.unscaled === 0n) {
    return minDigits > 0 ? `0.${'0'.repeat(minDigits)}` : '0'
  }
  const neg = d.unscaled < 0n
  const abs = neg ? -d.unscaled : d.unscaled
  const sign = neg ? '-' : signed ? '+' : ''

  const roundedDefault = roundHalfUpAbs(abs, d.scale, maxDigits)
  const isSubUnit = abs < 10n ** BigInt(d.scale)
  const losesSmallSignificance = isSubUnit && d.scale > maxDigits && roundedDefault < 10n
  if (roundedDefault > 0n && !losesSmallSignificance) {
    if (maxDigits === 0) {
      return `${sign}${formatGroupedInt(roundedDefault.toString())}`
    }
    const str = roundedDefault.toString().padStart(maxDigits + 1, '0')
    const intPart = formatGroupedInt(str.slice(0, str.length - maxDigits))
    let fracPart = str.slice(str.length - maxDigits)
    while (fracPart.length > minDigits && fracPart.endsWith('0')) {
      fracPart = fracPart.slice(0, -1)
    }
    return fracPart ? `${sign}${intPart}.${fracPart}` : `${sign}${intPart}`
  }

  // Small non-zero value would round to 0 at maxDigits: preserve significant digits so it never renders as 0 / -0.00.
  const absStr = abs.toString()
  const leadZeros = Math.max(0, d.scale - absStr.length)
  const targetScale = leadZeros + sigDigits
  const roundedSmall = roundHalfUpAbs(abs, d.scale, targetScale)
  const str = roundedSmall.toString().padStart(targetScale + 1, '0')
  const intPart = formatGroupedInt(str.slice(0, str.length - targetScale))
  const fracPart = str.slice(str.length - targetScale).replace(/0+$/, '')
  return fracPart ? `${sign}${intPart}.${fracPart}` : `${sign}${intPart}`
}

export function formatNumber(n: string | number | null | undefined, digits = 2): string {
  if (n == null || n === '') return '—'
  const parsed = parseExactDecimal(n)
  if (!parsed) return String(n)
  return formatExactDisplay(parsed, { minDigits: digits, maxDigits: digits, sigDigits: 4 })
}

export function formatFlexibleNumber(n: string | number | null | undefined, maxDigits = 4): string {
  if (n == null || n === '') return '—'
  const parsed = parseExactDecimal(n)
  if (!parsed) return String(n)
  return formatExactDisplay(parsed, { minDigits: 0, maxDigits, sigDigits: 4 })
}

export function formatSigned(n: string | number | null | undefined, digits = 2): string {
  if (n == null || n === '') return '—'
  const parsed = parseExactDecimal(n)
  if (!parsed) return String(n)
  return formatExactDisplay(parsed, { minDigits: digits, maxDigits: digits, signed: true, sigDigits: 4 })
}

export function formatPct(n: string | null | undefined, signed = false): string {
  if (n == null || n === '') return '—'
  const parsed = parseExactDecimal(n)
  if (!parsed) return String(n)
  const pctDec: ExactDecimal =
    parsed.scale >= 2
      ? { unscaled: parsed.unscaled, scale: parsed.scale - 2 }
      : { unscaled: parsed.unscaled * 10n ** BigInt(2 - parsed.scale), scale: 0 }
  return `${formatExactDisplay(pctDec, { minDigits: 2, maxDigits: 2, signed, sigDigits: 4 })}%`
}

export function formatDateTime(s: string | null | undefined): string {
  if (!s) return '—'
  const d = new Date(s)
  if (Number.isNaN(d.getTime())) return s
  return d.toLocaleString('zh-CN', { hour12: false })
}

export function pnlClass(value: string | null | undefined): string {
  if (value == null || value === '') return ''
  const parsed = parseExactDecimal(value)
  if (!parsed) return ''
  return parsed.unscaled >= 0n ? 'positive' : 'negative'
}

export function toDatetimeLocalValue(iso?: string | null): string {
  const d = iso ? new Date(iso) : new Date()
  const target = Number.isNaN(d.getTime()) ? new Date() : d
  const pad = (v: number) => String(v).padStart(2, '0')
  return `${target.getFullYear()}-${pad(target.getMonth() + 1)}-${pad(target.getDate())}T${pad(target.getHours())}:${pad(target.getMinutes())}`
}

export function localDatetimeToIsoWithOffset(localStr: string): string {
  const trimmed = localStr.trim()
  if (!trimmed) {
    return dateToIsoWithOffset(new Date())
  }
  // If user already supplied an ISO string with timezone (Z or +/-HH:MM), preserve it when valid.
  if (/(Z|[+-]\d{2}:\d{2})$/i.test(trimmed)) {
    const parsed = new Date(trimmed)
    if (!Number.isNaN(parsed.getTime())) return trimmed
  }
  const parsed = new Date(trimmed)
  if (Number.isNaN(parsed.getTime())) return trimmed
  return dateToIsoWithOffset(parsed)
}

export function dateToIsoWithOffset(d: Date): string {
  const pad = (v: number) => String(v).padStart(2, '0')
  const offsetMin = -d.getTimezoneOffset()
  const sign = offsetMin >= 0 ? '+' : '-'
  const absOffset = Math.abs(offsetMin)
  const oh = pad(Math.floor(absOffset / 60))
  const om = pad(absOffset % 60)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}${sign}${oh}:${om}`
}

const MARKET_HOST_RE = /^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*$/

function isPrivateOrBlockedHost(hostname: string): boolean {
  const host = hostname.replace(/\.$/, '').toLowerCase()
  if (!host || !MARKET_HOST_RE.test(host)) return true
  if (
    host === 'localhost' ||
    host.endsWith('.localhost') ||
    host.endsWith('.local') ||
    host.endsWith('.internal') ||
    host.endsWith('.lan') ||
    host.endsWith('.home.arpa')
  ) {
    return true
  }
  return false
}

export function validatePublicHttpsUrl(raw: string): { valid: boolean; normalized: string | null; error?: string } {
  const trimmed = raw.trim()
  if (!trimmed) return { valid: true, normalized: null }
  if (trimmed.length > 450) {
    return { valid: false, normalized: null, error: '网址长度不能超过 450 个字符。' }
  }
  if (/[\s\\]/.test(trimmed) || [...trimmed].some((ch) => ch.charCodeAt(0) < 32)) {
    return { valid: false, normalized: null, error: '网址不能包含空白、反斜杠或控制字符。' }
  }
  if (trimmed.includes('?')) {
    return { valid: false, normalized: null, error: '不允许包含查询参数（?），请填写干净的公开行情页地址。' }
  }
  if (trimmed.includes('#')) {
    return { valid: false, normalized: null, error: '不允许包含片段锚点（#）。' }
  }
  let parsed: URL
  try {
    parsed = new URL(trimmed)
  } catch {
    return { valid: false, normalized: null, error: '网址格式不正确，请输入完整的 https:// 公开网址。' }
  }
  if (parsed.protocol !== 'https:') {
    return { valid: false, normalized: null, error: '仅支持 HTTPS 公开网址。' }
  }
  if (parsed.port && parsed.port !== '443') {
    return { valid: false, normalized: null, error: '仅支持默认 HTTPS 端口（443）。' }
  }
  if (parsed.username || parsed.password || trimmed.slice(8).split('/')[0].includes('@')) {
    return { valid: false, normalized: null, error: '网址不能包含用户信息（@）。' }
  }
  if (isPrivateOrBlockedHost(parsed.hostname)) {
    return { valid: false, normalized: null, error: '仅支持公开域名，不允许本地、IP 或内网地址。' }
  }
  return { valid: true, normalized: trimmed }
}

export type MarketLinkMeta = {
  symbol: string
  asset_type?: string | null
  market?: string | null
  market_symbol?: string | null
  market_url?: string | null
  platform?: string | null
  currency?: string | null
}

export type ResolvedMarketLink = {
  url: string | null
  isCustom: boolean
  label: string | null
  defaultUrl: string | null
}

const KNOWN_CRYPTO_QUOTES = new Set(['USDT', 'USDC', 'USD', 'FDUSD', 'BTC', 'ETH'])

export function deriveDefaultMarketUrl(meta: MarketLinkMeta): { url: string | null; label: string | null } {
  const assetType = (meta.asset_type ?? '').trim().toLowerCase()
  const market = (meta.market ?? '').trim().toUpperCase()
  const platform = (meta.platform ?? '').trim().toLowerCase()
  const currency = (meta.currency ?? '').trim().toUpperCase()
  const rawCode = (meta.market_symbol || meta.symbol || '').trim()
  if (!rawCode) return { url: null, label: null }

  // 1. 6-digit Chinese mutual fund code (preserve leading zeros!)
  if (assetType === 'fund' || market === 'FUND_CN') {
    if (/^\d{6}$/.test(rawCode)) {
      return { url: `https://fund.eastmoney.com/${rawCode}.html`, label: '天天基金' }
    }
    return { url: null, label: null }
  }

  const upper = rawCode.toUpperCase()

  // 2. Supported stock markets (explicit market or unambiguous suffix)
  const stockAllowed =
    assetType === 'stock' ||
    assetType === 'etf' ||
    ['US', 'HK', 'CN_SH', 'CN_SZ', 'JP', 'GB', 'MY'].includes(market)

  if (stockAllowed) {
    if (market === 'US' && /^[A-Z][A-Z0-9.-]{0,9}$/.test(upper)) {
      return { url: `https://finance.yahoo.com/quote/${encodeURIComponent(upper)}`, label: 'Yahoo Finance' }
    }
    if ((market === 'HK' && /^\d{1,5}(\.HK)?$/.test(upper)) || /^\d{4,5}\.HK$/.test(upper)) {
      const digits = upper.replace(/\.HK$/, '')
      const padded = digits.length < 4 ? digits.padStart(4, '0') : digits
      return { url: `https://finance.yahoo.com/quote/${padded}.HK`, label: 'Yahoo Finance' }
    }
    if ((market === 'CN_SH' && /^\d{6}(\.(SS|SH))?$/.test(upper)) || /^\d{6}\.(SS|SH)$/.test(upper)) {
      const digits = upper.slice(0, 6)
      return { url: `https://finance.yahoo.com/quote/${digits}.SS`, label: 'Yahoo Finance' }
    }
    if ((market === 'CN_SZ' && /^\d{6}(\.SZ)?$/.test(upper)) || /^\d{6}\.SZ$/.test(upper)) {
      const digits = upper.slice(0, 6)
      return { url: `https://finance.yahoo.com/quote/${digits}.SZ`, label: 'Yahoo Finance' }
    }
    if ((market === 'JP' && /^\d{4}(\.T)?$/.test(upper)) || /^\d{4}\.T$/.test(upper)) {
      const digits = upper.slice(0, 4)
      return { url: `https://finance.yahoo.com/quote/${digits}.T`, label: 'Yahoo Finance' }
    }
    if ((market === 'GB' && /^[A-Z0-9]{1,6}(\.L)?$/.test(upper)) || /^[A-Z0-9]{2,6}\.L$/.test(upper)) {
      const sym = upper.replace(/\.L$/, '')
      return { url: `https://finance.yahoo.com/quote/${sym}.L`, label: 'Yahoo Finance' }
    }
    if ((market === 'MY' && /^[A-Z0-9]{4,8}(\.KL)?$/.test(upper)) || /^[A-Z0-9]{4,8}\.KL$/.test(upper)) {
      const sym = upper.replace(/\.KL$/, '')
      return { url: `https://finance.yahoo.com/quote/${sym}.KL`, label: 'Yahoo Finance' }
    }
  }

  // 3. Exchange crypto spot / swap / futures (only known exchanges)
  const cryptoAllowed = assetType === 'crypto' || market === 'CRYPTO' || ['okx', 'binance', 'bybit'].includes(platform)
  if (cryptoAllowed) {
    if (platform === 'okx') {
      if (/^[A-Z0-9]{2,12}-[A-Z0-9]{2,10}-SWAP$/.test(upper)) {
        return { url: `https://www.okx.com/trade-swap/${upper.toLowerCase()}`, label: 'OKX 永续合约' }
      }
      if (/^[A-Z0-9]{2,12}-[A-Z0-9]{2,10}-\d{6}$/.test(upper)) {
        return { url: `https://www.okx.com/trade-futures/${upper.toLowerCase()}`, label: 'OKX 交割合约' }
      }
      const okxPair = /^([A-Z0-9]{2,12})[-/]([A-Z0-9]{2,10})$/.exec(upper)
      if (okxPair) {
        return { url: `https://www.okx.com/trade-spot/${okxPair[1].toLowerCase()}-${okxPair[2].toLowerCase()}`, label: 'OKX 现货' }
      }
      if (/^[A-Z0-9]{2,12}$/.test(upper) && KNOWN_CRYPTO_QUOTES.has(currency) && upper !== currency) {
        return { url: `https://www.okx.com/trade-spot/${upper.toLowerCase()}-${currency.toLowerCase()}`, label: 'OKX 现货' }
      }
    }
    if (platform === 'binance') {
      const perp = /^([A-Z0-9]{2,12})[-_]?(USDT|USDC)[-_](PERP|SWAP)$/.exec(upper)
      if (perp) {
        return { url: `https://www.binance.com/en/futures/${perp[1]}${perp[2]}`, label: 'Binance 合约' }
      }
      const pair = /^([A-Z0-9]{2,12})[-_/]([A-Z0-9]{2,10})$/.exec(upper)
      if (pair) {
        return { url: `https://www.binance.com/en/trade/${pair[1]}_${pair[2]}`, label: 'Binance 现货' }
      }
      if (/^[A-Z0-9]{2,12}$/.test(upper) && KNOWN_CRYPTO_QUOTES.has(currency) && upper !== currency) {
        return { url: `https://www.binance.com/en/trade/${upper}_${currency}`, label: 'Binance 现货' }
      }
    }
    if (platform === 'bybit') {
      const perp = /^([A-Z0-9]{2,12})[-_]?(USDT|USDC)[-_](PERP|SWAP)$/.exec(upper)
      if (perp) {
        return { url: `https://www.bybit.com/trade/usdt/${perp[1]}${perp[2]}`, label: 'Bybit 合约' }
      }
      const pair = /^([A-Z0-9]{2,12})[-_/]([A-Z0-9]{2,10})$/.exec(upper)
      if (pair) {
        return { url: `https://www.bybit.com/trade/spot/${pair[1]}/${pair[2]}`, label: 'Bybit 现货' }
      }
      if (/^[A-Z0-9]{2,12}$/.test(upper) && (currency === 'USDT' || currency === 'USDC') && upper !== currency) {
        return { url: `https://www.bybit.com/trade/spot/${upper}/${currency}`, label: 'Bybit 现货' }
      }
    }
  }

  return { url: null, label: null }
}

export function resolveMarketLink(meta: MarketLinkMeta): ResolvedMarketLink {
  const fallback = deriveDefaultMarketUrl(meta)
  if (meta.market_url) {
    const check = validatePublicHttpsUrl(meta.market_url)
    if (check.valid && check.normalized) {
      return {
        url: check.normalized,
        isCustom: true,
        label: '自定义绑定',
        defaultUrl: fallback.url,
      }
    }
  }
  return {
    url: fallback.url,
    isCustom: false,
    label: fallback.label,
    defaultUrl: fallback.url,
  }
}

const EQUITY_MARKET_CURRENCIES: Record<string, string> = {
  US: 'USD',
  HK: 'HKD',
  CN_SH: 'CNY',
  CN_SZ: 'CNY',
  JP: 'JPY',
  GB: 'GBP',
  MY: 'MYR',
}

const FUND_MARKET_CURRENCIES: Record<string, string> = {
  FUND_CN: 'CNY',
  US: 'USD',
  HK: 'HKD',
  JP: 'JPY',
  GB: 'GBP',
  MY: 'MYR',
}

const STOCK_TOKEN_SUFFIXES = ['-USD', '-USDT', '-USDC', '-SWAP', '-PERP']
const RECOGNIZED_CRYPTO_ASSETS = new Set([
  'BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'ADA', 'DOGE', 'TRX',
  'TON', 'AVAX', 'DOT', 'LINK', 'LTC', 'BCH', 'ATOM', 'NEAR',
  'SUI', 'APT', 'UNI', 'AAVE', 'XLM', 'ETC', 'FIL', 'HBAR',
  'ICP', 'ARB', 'OP', 'USDT', 'USDC',
])

export function sourceFreeDiscriminator(meta: {
  asset_type?: string | null
  market?: string | null
  market_symbol?: string | null
  symbol: string
  currency: string
}): string | null {
  const rawType = (meta.asset_type ?? 'other').trim().toLowerCase()
  const kind = rawType === 'etf' ? 'stock' : rawType || 'other'
  const mkt = (meta.market ?? '').trim().toUpperCase()
  const cur = (meta.currency ?? '').trim().toUpperCase()
  const sym = (meta.symbol ?? '').trim().toUpperCase()
  const msym = (meta.market_symbol ?? '').trim().toUpperCase()
  if (kind === 'other' && !mkt && !msym) return null
  const raw = msym || sym
  if (raw && mkt && cur) {
    if (kind === 'stock' && EQUITY_MARKET_CURRENCIES[mkt] === cur && !raw.includes('/') && !STOCK_TOKEN_SUFFIXES.some((s) => raw.endsWith(s))) {
      if (mkt === 'US') {
        const code = raw.replace(/\./g, '-')
        if (/^[A-Z][A-Z0-9-]{0,19}$/.test(code) && !STOCK_TOKEN_SUFFIXES.some((s) => code.endsWith(s))) {
          return `stock:US:${cur}:${code}`
        }
      } else if (mkt === 'HK') {
        const base = raw.endsWith('.HK') ? raw.slice(0, -3) : raw
        if (/^\d{1,5}$/.test(base) && Number(base) > 0) {
          return `stock:HK:${cur}:${String(Number(base)).padStart(4, '0')}.HK`
        }
      } else if (mkt === 'CN_SH') {
        const base = raw.endsWith('.SS') || raw.endsWith('.SH') ? raw.slice(0, -3) : raw
        if (/^\d{6}$/.test(base)) return `stock:CN_SH:${cur}:${base}.SS`
      } else if (mkt === 'CN_SZ') {
        const base = raw.endsWith('.SZ') ? raw.slice(0, -3) : raw
        if (/^\d{6}$/.test(base)) return `stock:CN_SZ:${cur}:${base}.SZ`
      } else if (mkt === 'JP') {
        const base = raw.endsWith('.T') ? raw.slice(0, -2) : raw
        if (/^\d{4}$/.test(base)) return `stock:JP:${cur}:${base}.T`
      } else if (mkt === 'GB') {
        const base = raw.endsWith('.L') ? raw.slice(0, -2) : raw
        if (/^[A-Z0-9]{1,6}$/.test(base)) return `stock:GB:${cur}:${base}.L`
      } else if (mkt === 'MY') {
        const base = raw.endsWith('.KL') ? raw.slice(0, -3) : raw
        if (/^[A-Z0-9]{4,8}$/.test(base)) return `stock:MY:${cur}:${base}.KL`
      }
    } else if (kind === 'fund' && FUND_MARKET_CURRENCIES[mkt] === cur) {
      if (mkt === 'FUND_CN') {
        if (/^\d{6}$/.test(raw)) return `fund:FUND_CN:${cur}:${raw}`
      } else if (/^[A-Z0-9.-]{1,20}$/.test(raw) && !STOCK_TOKEN_SUFFIXES.some((s) => raw.endsWith(s))) {
        return `fund:${mkt}:${cur}:${raw}`
      }
    } else if (kind === 'crypto' && mkt === 'CRYPTO') {
      if (!/(-SWAP|-PERP|_SWAP|_PERP|-\d{6})$/.test(raw)) {
        const pair = /^([A-Z0-9]{1,20})[-/]([A-Z0-9]{2,10})$/.exec(raw)
        if (pair) {
          const [, base, quote] = pair
          if (quote === cur && base !== cur && RECOGNIZED_CRYPTO_ASSETS.has(base)) {
            return `crypto:CRYPTO:${cur}:${base}`
          }
        } else if (/^[A-Z0-9]{1,20}$/.test(raw) && raw !== cur && RECOGNIZED_CRYPTO_ASSETS.has(raw)) {
          return `crypto:CRYPTO:${cur}:${raw}`
        }
      }
    }
  }
  return `${kind}:${mkt}:${cur}:${raw}`
}

export function findActiveSourceFreeMatches(
  manualItems: ManualItem[],
  currency: string,
  symbol: string,
): ManualItem[] {
  const key = normalizeSymbolKey(symbol)
  const cur = currency.trim().toUpperCase()
  if (!key || !cur) return []
  return manualItems.filter(
    (item) =>
      !item.archived &&
      (item.has_source === false || isUnassignedAccountId(item.account_id)) &&
      item.currency.toUpperCase() === cur &&
      normalizeSymbolKey(item.symbol) === key,
  )
}

export function isShortUnclassifiedDraft(
  row: Pick<BatchDraftRow, 'account_id' | 'source_free_account_id' | 'asset_type' | 'market' | 'market_symbol'>,
): boolean {
  return (
    !row.account_id.trim() &&
    !row.source_free_account_id &&
    row.asset_type === 'other' &&
    !row.market.trim() &&
    !row.market_symbol.trim()
  )
}

export function findMatchingManualItem(
  manualItems: ManualItem[],
  accountId: string,
  symbol: string,
  currency?: string,
  meta?: {
    source_free_account_id?: string
    asset_type?: string | null
    market?: string | null
    market_symbol?: string | null
  },
): ManualItem | undefined {
  const key = normalizeSymbolKey(symbol)
  if (!key) return undefined
  const trimmedAccountId = accountId.trim()
  if (trimmedAccountId) {
    return manualItems.find(
      (item) => item.account_id === trimmedAccountId && normalizeSymbolKey(item.symbol) === key,
    )
  }
  if (meta?.source_free_account_id) {
    return manualItems.find(
      (item) => item.account_id === meta.source_free_account_id && normalizeSymbolKey(item.symbol) === key,
    )
  }
  const cur = (currency ?? '').trim().toUpperCase()
  if (!cur) return undefined
  const candidates = manualItems.filter(
    (item) =>
      (item.has_source === false || isUnassignedAccountId(item.account_id)) &&
      item.currency.toUpperCase() === cur &&
      normalizeSymbolKey(item.symbol) === key,
  )
  if (!candidates.length) return undefined
  const targetDisc = sourceFreeDiscriminator({
    asset_type: meta?.asset_type,
    market: meta?.market,
    market_symbol: meta?.market_symbol,
    symbol: key,
    currency: cur,
  })
  const discMatches = candidates.filter(
    (item) =>
      sourceFreeDiscriminator({
        asset_type: item.asset_type,
        market: item.market,
        market_symbol: item.market_symbol,
        symbol: item.symbol,
        currency: item.currency,
      }) === targetDisc,
  )
  if (!discMatches.length) return undefined
  return discMatches.find((item) => !item.archived) ?? discMatches[0]
}

export type BatchDraftRow = {
  uid: string
  account_id: string
  source_free_account_id?: string
  currency: string
  symbol: string
  value: string
  profit: string
  profit_kind: ProfitKind
  cost: string
  cost_mode?: 'total' | 'unit'
  quantity: string
  asset_type: AssetType
  market: string
  market_symbol: string
  note: string
  as_of_local: string
  source_choice: HoldingSource | null
  unmatched_account?: string
}

const HEADER_ALIASES: Record<string, keyof BatchDraftRow | 'account' | 'unit_cost'> = {
  symbol: 'symbol',
  code: 'symbol',
  标的: 'symbol',
  代码: 'symbol',
  标的代码: 'symbol',
  资产: 'symbol',
  资产代码: 'symbol',
  基金代码: 'symbol',
  股票代码: 'symbol',
  currency: 'currency',
  ccy: 'currency',
  币种: 'currency',
  计价币: 'currency',
  计价币种: 'currency',
  货币: 'currency',
  value: 'value',
  market_value: 'value',
  市值: 'value',
  当前市值: 'value',
  持仓市值: 'value',
  金额: 'value',
  profit: 'profit',
  pnl: 'profit',
  收益: 'profit',
  盈亏: 'profit',
  浮动盈亏: 'profit',
  持仓收益: 'profit',
  profit_kind: 'profit_kind',
  收益口径: 'profit_kind',
  盈亏口径: 'profit_kind',
  cost: 'cost',
  total_cost: 'cost',
  成本: 'cost',
  总成本: 'cost',
  持仓成本: 'cost',
  unit_cost: 'unit_cost',
  avg_cost: 'unit_cost',
  average_cost: 'unit_cost',
  单位成本: 'unit_cost',
  成本单价: 'unit_cost',
  持仓均价: 'unit_cost',
  成本均价: 'unit_cost',
  均价: 'unit_cost',
  quantity: 'quantity',
  qty: 'quantity',
  shares: 'quantity',
  数量: 'quantity',
  份额: 'quantity',
  持仓数量: 'quantity',
  asset_type: 'asset_type',
  类型: 'asset_type',
  资产类型: 'asset_type',
  market: 'market',
  市场: 'market',
  交易市场: 'market',
  market_symbol: 'market_symbol',
  行情代码: 'market_symbol',
  as_of: 'as_of_local',
  估值时间: 'as_of_local',
  时间: 'as_of_local',
  note: 'note',
  备注: 'note',
  source_choice: 'source_choice',
  来源选择: 'source_choice',
  account: 'account',
  account_id: 'account',
  source: 'account',
  broker: 'account',
  platform: 'account',
  账户: 'account',
  平台账户: 'account',
  来源: 'account',
  来源账户: 'account',
  平台: 'account',
  券商: 'account',
  交易所: 'account',
}

const SOURCE_FREE_CELL_VALUES = new Set(['未指定', '未指定来源', '无', 'none', 'null', '-', '—', 'n/a'])

function parseAssetType(raw: string): AssetType {
  const s = raw.trim().toLowerCase()
  if (s === 'etf') return 'etf'
  if (s === 'stock' || s === '股票') return 'stock'
  if (s === 'fund' || s === '基金' || s === '场外基金') return 'fund'
  if (s === 'crypto' || s === '加密' || s === '加密货币' || s === '币') return 'crypto'
  return 'other'
}

function parseProfitKind(raw: string): ProfitKind {
  const s = raw.trim().toLowerCase()
  if (s === 'holding' || s === '持仓' || s === '持仓收益' || s === '持仓盈亏') return 'holding'
  if (s === 'cumulative' || s === '累计' || s === '累计收益' || s === '累计盈亏') return 'cumulative'
  return 'unspecified'
}

function parseSourceChoice(raw: string): HoldingSource | null {
  const s = raw.trim().toLowerCase()
  if (s === 'manual' || s === '手填' || s === '手动') return 'manual'
  if (s === 'ledger' || s === '账单' || s === '账本') return 'ledger'
  return null
}

function normalizeCurrencyCell(raw: string): string {
  const trimmed = raw.trim()
  const upper = trimmed.toUpperCase()
  if (upper === 'RM' || trimmed === '马币' || trimmed === '令吉' || trimmed === '林吉特' || trimmed === '马来西亚林吉特') {
    return 'MYR'
  }
  return upper
}

function cleanDecimalCell(raw: string): string {
  // Strip currency symbols / thousands commas commonly copied from Excel, while keeping sign and decimal digits.
  return raw
    .trim()
    .replace(/,/g, '')
    .replace(/^([+-]?)\s*(?:RM|MYR|[¥$￥€£])\s*/i, '$1')
    .replace(/^([+-]?)\s+/, '$1')
    .trim()
}

function matchAccountCell(
  raw: string,
  accounts: Account[],
  fallbackAccountId: string,
): { accountId: string; matchedAccount?: Account; unmatched?: string } {
  const trimmed = raw.trim()
  if (!trimmed) {
    const fallback = accounts.find((a) => a.id === fallbackAccountId)
    return { accountId: fallbackAccountId, matchedAccount: fallback }
  }
  const lower = trimmed.toLowerCase()
  if (SOURCE_FREE_CELL_VALUES.has(lower)) {
    return { accountId: '' }
  }
  const exactId = accounts.find((a) => a.id === trimmed)
  if (exactId) return { accountId: exactId.id, matchedAccount: exactId }
  const matches = accounts.filter(
    (a) =>
      a.name.toLowerCase() === lower ||
      a.platform.toLowerCase() === lower ||
      platformLabel(a.platform).toLowerCase() === lower ||
      `${platformLabel(a.platform)} ${a.currency}`.toLowerCase() === lower ||
      `${a.platform} ${a.currency}`.toLowerCase() === lower ||
      `${platformLabel(a.platform)}·${a.currency}`.toLowerCase() === lower ||
      `${a.platform}·${a.currency}`.toLowerCase() === lower ||
      `${a.platform}:${a.currency}`.toLowerCase() === lower,
  )
  if (matches.length === 1) {
    return { accountId: matches[0].id, matchedAccount: matches[0] }
  }
  return { accountId: '', unmatched: trimmed }
}

export function parseExcelPaste(
  rawText: string,
  defaults: { accountId: string; currency: string; asOfLocal: string; accounts: Account[] },
): BatchDraftRow[] {
  const lines = rawText
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n')
    .split('\n')
    .map((line) => line.trimEnd())
    .filter((line) => line.trim().length > 0)

  if (!lines.length) return []

  const splitLine = (line: string): string[] => {
    if (line.includes('\t')) return line.split('\t').map((c) => c.trim())
    return line.split(',').map((c) => c.trim())
  }

  const firstCells = splitLine(lines[0])
  const headerKeys = firstCells.map((c) => HEADER_ALIASES[c.trim().toLowerCase()] ?? null)
  const hasHeader = headerKeys.filter(Boolean).length >= 2 && headerKeys.includes('symbol')

  const dataLines = hasHeader ? lines.slice(1) : lines
  const positional: (keyof BatchDraftRow)[] = [
    'symbol',
    'value',
    'profit',
    'cost',
    'quantity',
    'profit_kind',
    'asset_type',
    'market',
    'market_symbol',
    'note',
  ]

  const defaultAccount = defaults.accounts.find((a) => a.id === defaults.accountId)
  const fallbackCurrency = (defaultAccount?.currency || defaults.currency || 'CNY').trim().toUpperCase()

  return dataLines.map((line) => {
    const cells = splitLine(line)
    const row: BatchDraftRow = {
      uid: crypto.randomUUID(),
      account_id: defaults.accountId,
      currency: fallbackCurrency,
      symbol: '',
      value: '',
      profit: '',
      profit_kind: 'unspecified',
      cost: '',
      cost_mode: 'total',
      quantity: '',
      asset_type: 'other',
      market: '',
      market_symbol: '',
      note: '',
      as_of_local: defaults.asOfLocal,
      source_choice: null,
    }

    const columns = hasHeader ? headerKeys : positional
    let explicitCurrency = false
    let explicitAccount = false
    cells.forEach((cell, idx) => {
      const col = columns[idx]
      if (!col || !cell) return
      if (col === 'account') {
        explicitAccount = true
        const res = matchAccountCell(cell, defaults.accounts, defaults.accountId)
        row.account_id = res.accountId
        row.unmatched_account = res.unmatched
        if (res.matchedAccount && !explicitCurrency) {
          row.currency = res.matchedAccount.currency
        }
      } else if (col === 'currency') {
        row.currency = normalizeCurrencyCell(cell)
        explicitCurrency = true
      } else if (col === 'symbol') {
        // Preserve leading zeros verbatim (e.g., 000001)
        row.symbol = cell.trim()
      } else if (col === 'unit_cost') {
        if (!row.cost) {
          row.cost = cleanDecimalCell(cell)
          row.cost_mode = 'unit'
        }
      } else if (col === 'value' || col === 'profit' || col === 'cost' || col === 'quantity') {
        row[col] = cleanDecimalCell(cell)
        if (col === 'cost') row.cost_mode = 'total'
      } else if (col === 'asset_type') {
        row.asset_type = parseAssetType(cell)
      } else if (col === 'profit_kind') {
        row.profit_kind = parseProfitKind(cell)
      } else if (col === 'source_choice') {
        row.source_choice = parseSourceChoice(cell)
      } else if (col === 'as_of_local') {
        row.as_of_local = toDatetimeLocalValue(cell)
      } else if (col === 'market') {
        row.market = cell.trim().toUpperCase()
      } else if (col === 'market_symbol' || col === 'note') {
        row[col] = cell.trim()
      }
    })

    if (row.account_id) {
      const matched = defaults.accounts.find((a) => a.id === row.account_id)
      if (matched) {
        if (explicitCurrency && !explicitAccount && matched.currency !== row.currency) {
          row.account_id = ''
        } else if (!explicitCurrency) {
          row.currency = matched.currency
        }
      }
    }

    return row
  })
}

export function buildManualInputFromDraft(
  draft: BatchDraftRow,
  manualItems: ManualItem[],
  options?: { archived?: boolean; explicitExpectedId?: string | null },
): ManualHoldingInput {
  const existing = findMatchingManualItem(manualItems, draft.account_id, draft.symbol, draft.currency, {
    source_free_account_id: draft.source_free_account_id,
    asset_type: draft.asset_type,
    market: draft.market,
    market_symbol: draft.market_symbol,
  })
  const expectedId = options?.explicitExpectedId !== undefined ? options.explicitExpectedId : existing?.id ?? null
  const normalizedAccountId = draft.account_id.trim()
  const normalizedCurrency = draft.currency.trim().toUpperCase()
  const reusedSourceFreeId =
    !normalizedAccountId &&
    draft.source_free_account_id &&
    isUnassignedAccountId(draft.source_free_account_id)
      ? draft.source_free_account_id
      : !normalizedAccountId && existing && (existing.has_source === false || isUnassignedAccountId(existing.account_id))
        ? existing.account_id
        : null
  const isUnitMode = draft.cost_mode === 'unit'
  const rawCost = draft.cost.trim()
  const input: ManualHoldingInput = {
    account_id: normalizedAccountId || reusedSourceFreeId || null,
    currency: normalizedCurrency || null,
    symbol: draft.symbol.trim(),
    value: draft.value.trim(),
    as_of: localDatetimeToIsoWithOffset(draft.as_of_local),
    profit: draft.profit.trim() ? draft.profit.trim() : null,
    profit_kind: draft.profit_kind || 'unspecified',
    cost: !isUnitMode && rawCost ? rawCost : null,
    unit_cost: isUnitMode && rawCost ? rawCost : null,
    quantity: draft.quantity.trim() ? draft.quantity.trim() : null,
    asset_type: draft.asset_type || 'other',
    expected_id: expectedId,
    source_choice: draft.source_choice,
    archived: options?.archived ?? false,
  }
  if (draft.market.trim()) input.market = draft.market.trim()
  if (draft.market_symbol.trim()) input.market_symbol = draft.market_symbol.trim()
  if (draft.note.trim()) input.note = draft.note.trim()
  return input
}

export function buildManualInputFromItem(
  item: ManualItem,
  overrides: Partial<ManualHoldingInput>,
): ManualHoldingInput {
  const assetType: AssetType =
    item.asset_type === 'stock' ||
    item.asset_type === 'etf' ||
    item.asset_type === 'fund' ||
    item.asset_type === 'crypto' ||
    item.asset_type === 'other'
      ? item.asset_type
      : 'other'
  const input: ManualHoldingInput = {
    account_id: item.account_id,
    currency: item.currency,
    symbol: item.symbol,
    value: item.value,
    as_of: item.as_of,
    profit: item.profit,
    profit_kind: item.profit_kind ?? 'unspecified',
    cost: item.cost,
    quantity: item.quantity,
    asset_type: assetType,
    expected_id: item.id,
    source_choice: item.source_choice,
    archived: item.archived,
    ...overrides,
  }
  if (item.market && overrides.market === undefined) input.market = item.market
  if (item.market_symbol && overrides.market_symbol === undefined) input.market_symbol = item.market_symbol
  if (item.note && overrides.note === undefined) input.note = item.note
  return input
}

export class IdempotentRequestState {
  private lastSignature = ''
  private currentRequestId = ''

  getRequestId(payload: unknown): string {
    const signature = JSON.stringify(payload)
    if (signature !== this.lastSignature || !this.currentRequestId) {
      this.lastSignature = signature
      this.currentRequestId = crypto.randomUUID()
    }
    return this.currentRequestId
  }

  reset(): void {
    this.lastSignature = ''
    this.currentRequestId = ''
  }
}

export type ScenarioResult = {
  delta: string
  portfolioImpact: string | null
  postAssetValue: string
  postPortfolioValue: string
  postTotalWithCash: string
}

export type ScenarioComputation =
  | { ok: true; result: ScenarioResult }
  | { ok: false; error: string }

export const MAX_SHOCK_DECIMALS = 6

export function computeSingleAssetScenario(
  assetKnownValue: string,
  portfolioValuedMarketValue: string,
  cashValue: string,
  shockPercent: string,
): ScenarioComputation {
  const asset = parseDecimalCore(assetKnownValue, false)
  const portfolio = parseDecimalCore(portfolioValuedMarketValue, false)
  const cash = parseDecimalCore(cashValue || '0', false)
  if (!asset || !portfolio || !cash) {
    return { ok: false, error: '当前持仓估值格式无效，暂不可测算。' }
  }
  const shock = parseDecimalCore(shockPercent, false)
  if (!shock) {
    return { ok: false, error: '请输入有效的十进制涨跌幅百分比（例如 -10 或 +12.5）。' }
  }
  if (shock.scale > MAX_SHOCK_DECIMALS) {
    return { ok: false, error: `涨跌幅最多支持 ${MAX_SHOCK_DECIMALS} 位小数，请调整输入。` }
  }
  const scaleFactor = 10n ** BigInt(shock.scale)
  if (shock.unscaled < -100n * scaleFactor || shock.unscaled > 500n * scaleFactor) {
    return { ok: false, error: '涨跌幅需在 −100% 至 +500% 之间。' }
  }
  // Exact product precision: delta = asset * shock / 100
  const delta: ExactDecimal = {
    unscaled: asset.unscaled * shock.unscaled,
    scale: asset.scale + shock.scale + 2,
  }
  const postAsset = addExact(asset, delta)
  const postPortfolio = addExact(portfolio, delta)
  const postTotalWithCash = addExact(postPortfolio, cash)
  const impact = portfolio.unscaled > 0n ? divExact(delta, portfolio, 24, 4) : null
  return {
    ok: true,
    result: {
      delta: formatExactDecimal(delta),
      portfolioImpact: impact ? formatExactDecimal(impact) : null,
      postAssetValue: formatExactDecimal(postAsset),
      postPortfolioValue: formatExactDecimal(postPortfolio),
      postTotalWithCash: formatExactDecimal(postTotalWithCash),
    },
  }
}

export type ManualCostAnalysis = {
  effectiveTotalCost: string | null
  derivedCostFromHoldingProfit: string | null
  impliedAvgCost: string | null
  impliedMarketPrice: string | null
  unitCostNeedsQuantity: boolean
  conflict: {
    kind: 'unit_cost_suspected' | 'cost_profit_mismatch' | 'negative_implied_cost'
    impliedCost: string | null
    convertedTotalFromUnit: string | null
    message: string
  } | null
}

function mulExact(a: ExactDecimal, b: ExactDecimal): ExactDecimal {
  return { unscaled: a.unscaled * b.unscaled, scale: a.scale + b.scale }
}

function subExact(a: ExactDecimal, b: ExactDecimal): ExactDecimal {
  return addExact(a, { unscaled: -b.unscaled, scale: b.scale })
}

function absExact(a: ExactDecimal): ExactDecimal {
  return { unscaled: a.unscaled < 0n ? -a.unscaled : a.unscaled, scale: a.scale }
}

function cmpExact(a: ExactDecimal, b: ExactDecimal): number {
  const diff = subExact(a, b)
  if (diff.unscaled < 0n) return -1
  if (diff.unscaled > 0n) return 1
  return 0
}

function maxExact(a: ExactDecimal, b: ExactDecimal): ExactDecimal {
  return cmpExact(a, b) >= 0 ? a : b
}

export function analyzeManualCostDraft(draft: {
  value: string
  cost: string
  cost_mode?: 'total' | 'unit'
  quantity: string
  profit: string
  profit_kind: ProfitKind
}): ManualCostAnalysis {
  const val = draft.value.trim() ? parseDecimalCore(draft.value.trim(), false) : null
  const qty = draft.quantity.trim() ? parseDecimalCore(draft.quantity.trim(), false) : null
  const rawCost = draft.cost.trim() ? parseDecimalCore(draft.cost.trim(), false) : null
  const prof = draft.profit.trim() ? parseDecimalCore(draft.profit.trim(), false) : null
  const isUnit = draft.cost_mode === 'unit'
  const positiveQty = qty && qty.unscaled > 0n ? qty : null

  const unitCostNeedsQuantity = Boolean(isUnit && rawCost && !positiveQty)
  let effectiveTotal: ExactDecimal | null = null
  if (rawCost) {
    if (isUnit) {
      effectiveTotal = positiveQty ? mulExact(rawCost, positiveQty) : null
    } else {
      effectiveTotal = rawCost
    }
  }

  let derivedFromProfit: ExactDecimal | null = null
  let conflict: ManualCostAnalysis['conflict'] = null

  if (val && draft.profit_kind === 'holding' && prof) {
    const implied = subExact(val, prof)
    if (implied.unscaled < 0n) {
      conflict = {
        kind: 'negative_implied_cost',
        impliedCost: null,
        convertedTotalFromUnit: null,
        message: '持仓盈亏大于当前市值（会推算出负的总成本），请核对市值与盈亏口径。',
      }
    } else {
      derivedFromProfit = implied
      if (effectiveTotal) {
        const mag = absExact(implied)
        const one: ExactDecimal = { unscaled: 1n, scale: 0 }
        const tol =
          cmpExact(mag, one) < 0
            ? maxExact({ unscaled: 1n, scale: 4 }, mulExact(mag, { unscaled: 5n, scale: 3 }))
            : maxExact({ unscaled: 2n, scale: 2 }, mulExact(mag, { unscaled: 2n, scale: 3 }))
        const diff = absExact(subExact(effectiveTotal, implied))
        if (cmpExact(diff, tol) > 0) {
          let suspectedUnit = false
          let convertedStr: string | null = null
          if (!isUnit && rawCost && positiveQty) {
            const prod = mulExact(rawCost, positiveQty)
            const unitTol =
              cmpExact(mag, one) >= 0
                ? maxExact({ unscaled: 5n, scale: 2 }, mulExact(mag, { unscaled: 1n, scale: 2 }))
                : maxExact({ unscaled: 1n, scale: 3 }, mulExact(mag, { unscaled: 1n, scale: 2 }))
            if (cmpExact(absExact(subExact(prod, implied)), unitTol) <= 0) {
              suspectedUnit = true
              convertedStr = formatExactDecimal(prod)
            }
          }
          const impliedStr = formatExactDecimal(implied)
          conflict = {
            kind: suspectedUnit ? 'unit_cost_suspected' : 'cost_profit_mismatch',
            impliedCost: impliedStr,
            convertedTotalFromUnit: convertedStr,
            message: suspectedUnit
              ? `填写的总成本 ${formatExactDecimal(effectiveTotal)} 疑似单位成本（乘以数量 ≈ ${formatFlexibleNumber(convertedStr, 4)}），与「市值 − 持仓盈亏」推算总成本 ${formatFlexibleNumber(impliedStr, 4)} 冲突。`
              : `填写的总成本 ${formatExactDecimal(effectiveTotal)} 与「市值 − 持仓盈亏」推算总成本 ${formatFlexibleNumber(impliedStr, 4)} 明显矛盾。`,
          }
        }
      }
    }
  }

  const baseCostForAvg = effectiveTotal ?? derivedFromProfit
  const impliedAvg = baseCostForAvg && positiveQty ? divExact(baseCostForAvg, positiveQty, 8, 4) : null
  const impliedMkt = val && positiveQty ? divExact(val, positiveQty, 8, 4) : null

  return {
    effectiveTotalCost: effectiveTotal ? formatExactDecimal(effectiveTotal) : null,
    derivedCostFromHoldingProfit: derivedFromProfit ? formatExactDecimal(derivedFromProfit) : null,
    impliedAvgCost: impliedAvg ? formatExactDecimal(impliedAvg) : null,
    impliedMarketPrice: impliedMkt ? formatExactDecimal(impliedMkt) : null,
    unitCostNeedsQuantity,
    conflict,
  }
}
