import catalog from '../../../packages/instrument_catalog.json'
import { api } from './api'
import {
  normalizeCikDraft,
  type CnFundOverviewResponse,
  type CnFundRefreshResponse,
  type CryptoContextResponse,
  type MacroCalendarResponse,
  type MacroCalendarSyncResponse,
  type MacroIndicatorsResponse,
  type NewsEvidenceBodyResponse,
  type SecRefreshJobResponse,
} from './newsEventsModel'
import {
  normalizeSymbolKey,
  validatePublicHttpsUrl,
  type AssetType,
  type HoldingView,
  type PortfolioAsset,
  type ViewPosition,
} from './holdings'

export type ProfileBookmark = {
  id: string
  title: string
  url: string
  note: string
}

export type ProfileBindingRecord = {
  id: string
  profile_id: string
  asset_key: string
  raw_symbol: string
  is_active: boolean
  effective_from: string | null
  effective_to: string | null
  reason: string
  previous_asset_key: string | null
}

export type PendingNameSuggestion = {
  suggested_name: string
  source: string
  suggested_at: string | null
}

export type SecEntityKind = 'issuer' | 'security' | 'etf'

export type SecBindingInfo = {
  cik: string
  entity_kind: SecEntityKind | string
  entity_kind_label: string
  entity_name: string
  entity_type: string
  tickers: string[]
  exchanges: string[]
  sic_description: string
  confirmed: boolean
  confirmed_at: string | null
  source: string
  manual_edgar_url: string
}

export type SecBindingPreview = {
  mode: 'preview'
  can_confirm: boolean
  preview_token: string
  version: number
  used_network: boolean
  network_error: string | null
  source: 'sec_edgar' | 'manual_cik'
  cik: string
  entity_kind: SecEntityKind
  entity_kind_label: string
  inferred_entity_kind: string | null
  entity_name: string
  entity_type: string
  tickers: string[]
  exchanges: string[]
  sic_description: string
  recent_forms: string[]
  warnings: string[]
  manual_edgar_url: string
  manual_search_url: string
  no_ticker_guessing_notice: string
}

export type SecBindingConfirmed = {
  mode: 'confirmed'
  version: number
  profile: ResearchProfile
}

export const STANDARD_EXPOSURE_OPTIONS: { code: string; label: string }[] = [
  { code: 'us_rates', label: '美国利率 / 久期' },
  { code: 'us_inflation', label: '美国通胀（CPI / PCE）' },
  { code: 'usd_fx', label: '美元汇率' },
  { code: 'us_liquidity', label: '美元流动性' },
  { code: 'us_equity_broad', label: '美股宽基' },
  { code: 'us_tech_ai', label: '美股科技 / AI' },
  { code: 'us_treasury_short', label: '美债短久期' },
  { code: 'us_treasury_long', label: '美债长久期' },
  { code: 'cn_equity', label: '中国权益' },
  { code: 'cn_rates', label: '中国利率' },
  { code: 'hk_equity', label: '港股权益' },
  { code: 'crypto_spot', label: '加密现货' },
  { code: 'commodities_energy', label: '能源 / 大宗商品' },
  { code: 'gold_precious', label: '黄金 / 贵金属' },
]

export const MAX_STANDARD_EXPOSURES = 10

export const SEC_ENTITY_KIND_OPTIONS: { value: SecEntityKind; label: string }[] = [
  { value: 'issuer', label: '发行人（上市公司）' },
  { value: 'security', label: '特定证券 / 存托凭证' },
  { value: 'etf', label: 'ETF / 基金信托' },
]

export { normalizeCikDraft }

export type ResearchProfile = {
  id: string
  display_name: string
  asset_type: AssetType | string
  market: string
  currency: string
  raw_symbol: string
  canonical_code: string
  provider_symbol: string
  exchange: string
  external_ids: Record<string, string>
  field_sources: Record<string, string>
  manual_locks: Record<string, boolean>
  pending_suggestions: Record<string, PendingNameSuggestion>
  identity_status: string
  verified_at: string | null
  version: number
  created_at: string | null
  updated_at: string | null
  active_binding: ProfileBindingRecord | null
  binding_status: 'matched' | 'unmatched' | 'unbound'
  binding_status_label: string
  tags: string[]
  standard_exposures?: string[]
  sec_binding?: SecBindingInfo | null
  bookmarks: ProfileBookmark[]
  binding_history?: ProfileBindingRecord[]
}

export type ProfilesSnapshot = {
  owner_fingerprint: string
  profiles: ResearchProfile[]
  profiles_by_key: Record<string, ResearchProfile>
  unmatched_profiles: ResearchProfile[]
  available_tags: string[]
}

export type ResolveRowInput = {
  client_row_id: string
  symbol: string
  currency?: string | null
  asset_type?: AssetType | '' | null
  market?: string | null
  market_symbol?: string | null
}

export type ResolveCandidate = {
  candidate_id: string
  display_name: string
  asset_type: AssetType
  market: string
  exchange: string
  currency: string
  raw_symbol: string
  canonical_code: string
  provider_symbol: string
  external_ids: Record<string, string>
  source: string
  source_label: string
  verified_at: string
  conflicts: string[]
  scope_notice: string | null
  existing_profile_id: string | null
}

export type ResolveRowResult = {
  client_row_id: string
  raw_symbol: string
  status: 'matched' | 'ambiguous' | 'no_match' | 'error'
  candidates: ResolveCandidate[]
  auto_prefill: boolean
  is_derivative: boolean
  scope_notice: string | null
  error: string | null
  used_network: boolean
  deduplicated_from: string | null
  can_manual_save: boolean
}

export type ResolveResponse = {
  allow_network: boolean
  privacy_notice: string
  deduplicated_count: number
  results: ResolveRowResult[]
}

export type ProfileUpsertRow = {
  client_row_id: string
  asset_key: string
  display_name: string
  asset_type: AssetType
  market?: string
  currency?: string
  raw_symbol?: string
  canonical_code?: string
  provider_symbol?: string
  exchange?: string
  external_ids?: Record<string, string>
  source?: string
  manual_name?: boolean
  profile_id?: string | null
  expected_version?: number | null
}

export type ProfileUpsertRowResult = {
  client_row_id: string
  ok: boolean
  status_code: number
  error: string | null
  suggestions_recorded: boolean
  profile: ResearchProfile | null
}

export type ProfileBatchUpsertResponse = {
  saved: number
  failed: number
  results: ProfileUpsertRowResult[]
}

export type ProfilePatchResponse = {
  suggestions_recorded: boolean
  profile: ResearchProfile
}

export type ProfileRebindPreview = {
  mode: 'preview'
  can_confirm: boolean
  preview_token: string
  version: number
  old_identity: {
    profile_id: string
    display_name: string
    asset_type: string
    market: string
    currency: string
    raw_symbol: string
    active_bindings: {
      asset_key: string
      raw_symbol: string
      still_in_holdings: boolean
      effective_from: string | null
    }[]
  }
  new_identity: {
    asset_key: string
    symbol: string
    asset_type: string
    market: string
    currency: string
    confirmed: boolean
  }
  impact: {
    affected_tags: string[]
    affected_tags_count: number
    affected_bookmarks_count: number
    affected_subscriptions_count: number
    affected_events_count: number
  }
  conflict: {
    kind: string
    message: string
    conflicting_profile_id: string | null
    conflicting_profile_name: string | null
  } | null
  invariants_notice: string
}

export type ProfileRebindConfirmed = {
  mode: 'confirmed'
  version: number
  from_asset_key: string | null
  to_asset_key: string
  invariants_notice: string
  profile: ResearchProfile
}

export type PendingProfileDraft = {
  display_name: string
  asset_type: AssetType
  market: string
  currency: string
  raw_symbol: string
  canonical_code: string
  provider_symbol: string
  exchange: string
  external_ids: Record<string, string>
  source: string
  manual_name: boolean
  existing_profile_id?: string | null
  expected_version?: number | null
}

export type AssetDisplayInfo = {
  symbol: string
  officialName: string | null
  inlineText: string
  profile: ResearchProfile | null
}

export const MAX_TAGS_PER_PROFILE = 20
export const MAX_TAG_LENGTH = 32
export const MAX_BOOKMARKS_PER_PROFILE = 20
export const MAX_BOOKMARK_TITLE = 80
export const MAX_BOOKMARK_NOTE = 160

/**
 * Shared official name display helper used across all four pages:
 * 资产总览、我的组合、组合透视、消息观察.
 * Returns only the raw symbol when no bound research profile exists for the asset key.
 */
// Match the canonical holding key. Unconfirmed keys and ambiguous aliases stay unnamed.
const catalogNames = new Map<string, string | null>()
for (const entry of catalog) {
  const family = entry.asset_type === 'etf' ? 'stock' : entry.asset_type
  for (const code of [entry.canonical_code, ...entry.aliases]) {
    const key = [family, entry.market, entry.currency, code].join(':')
    const previous = catalogNames.get(key)
    catalogNames.set(key, previous === undefined || previous === entry.display_name ? entry.display_name : null)
  }
}

export function resolveAssetDisplay(
  symbol: string,
  assetKey: string | null | undefined,
  profilesByKey: Record<string, ResearchProfile> | undefined,
): AssetDisplayInfo {
  const cleanSymbol = symbol.trim()
  const profile = assetKey && profilesByKey ? profilesByKey[assetKey] ?? null : null
  const officialName = profile?.display_name?.trim() || (assetKey && catalogNames.get(assetKey)) || null
  const inlineText =
    officialName && officialName.toUpperCase() !== cleanSymbol.toUpperCase()
      ? `${cleanSymbol} · ${officialName}`
      : cleanSymbol
  return {
    symbol: cleanSymbol,
    officialName,
    inlineText,
    profile,
  }
}

export function fetchProfilesSnapshot(keys?: string[]): Promise<ProfilesSnapshot> {
  if (!keys || keys.length === 0) {
    return api<ProfilesSnapshot>('/instruments/profiles')
  }
  const qs = new URLSearchParams()
  for (const key of keys) {
    if (key.trim()) qs.append('keys', key.trim())
  }
  return api<ProfilesSnapshot>(`/instruments/profiles?${qs.toString()}`)
}

export function fetchProfileDetail(profileId: string): Promise<ResearchProfile> {
  return api<ResearchProfile>(`/instruments/profiles/${encodeURIComponent(profileId)}`)
}

export function resolveInstrumentsApi(
  rows: ResolveRowInput[],
  allowNetwork: boolean,
): Promise<ResolveResponse> {
  // Strictly send only public allowlist fields (never values, quantities, costs, profits, accounts, or notes).
  const sanitizedRows: ResolveRowInput[] = rows.map((row) => ({
    client_row_id: row.client_row_id,
    symbol: row.symbol.trim(),
    currency: row.currency?.trim().toUpperCase() || null,
    asset_type: row.asset_type || null,
    market: row.market?.trim().toUpperCase() || null,
    market_symbol: row.market_symbol?.trim() || null,
  }))
  return api<ResolveResponse>('/instruments/resolve', {
    rows: sanitizedRows,
    allow_network: allowNetwork,
  })
}

export function upsertProfilesApi(rows: ProfileUpsertRow[]): Promise<ProfileBatchUpsertResponse> {
  return api<ProfileBatchUpsertResponse>('/instruments/profiles', { rows })
}

export function patchProfileApi(
  profileId: string,
  body: {
    version: number
    display_name?: string
    exchange?: string
    canonical_code?: string
    provider_symbol?: string
    external_ids?: Record<string, string>
    source?: string
    accept_suggestion_field?: string
    dismiss_suggestion_field?: string
    unlock_manual_name?: boolean
  },
): Promise<ProfilePatchResponse> {
  return api<ProfilePatchResponse>(`/instruments/profiles/${encodeURIComponent(profileId)}`, body, 'PATCH')
}

export function previewProfileRebindApi(
  profileId: string,
  body: { target_asset_key: string; version: number; reason?: string },
): Promise<ProfileRebindPreview> {
  return api<ProfileRebindPreview>(`/instruments/profiles/${encodeURIComponent(profileId)}/rebind`, {
    ...body,
    confirm: false,
  })
}

export function confirmProfileRebindApi(
  profileId: string,
  body: { target_asset_key: string; version: number; preview_token: string; reason?: string },
): Promise<ProfileRebindConfirmed> {
  return api<ProfileRebindConfirmed>(`/instruments/profiles/${encodeURIComponent(profileId)}/rebind`, {
    ...body,
    confirm: true,
  })
}

export function updateProfilePreferencesApi(
  profileId: string,
  body: {
    version: number
    tags: string[]
    bookmarks: { id?: string; title: string; url: string; note: string }[]
    standard_exposures?: string[]
  },
): Promise<{ profile: ResearchProfile }> {
  return api<{ profile: ResearchProfile }>(
    `/news/profiles/${encodeURIComponent(profileId)}/preferences`,
    body,
    'PUT',
  )
}

export function previewSecBindingApi(
  profileId: string,
  body: {
    version: number
    cik: string
    entity_kind: SecEntityKind
    manual_entity_name?: string
    allow_network: boolean
  },
): Promise<SecBindingPreview> {
  return api<SecBindingPreview>(
    `/news/profiles/${encodeURIComponent(profileId)}/sec-binding/preview`,
    body,
  )
}

export function confirmSecBindingApi(
  profileId: string,
  body: {
    version: number
    cik: string
    entity_kind: SecEntityKind
    entity_name: string
    preview_token: string
    source: 'sec_edgar' | 'manual_cik'
    tickers?: string[]
    exchanges?: string[]
    entity_type?: string
    sic_description?: string
  },
): Promise<SecBindingConfirmed> {
  return api<SecBindingConfirmed>(
    `/news/profiles/${encodeURIComponent(profileId)}/sec-binding/confirm`,
    body,
  )
}

export function clearSecBindingApi(
  profileId: string,
  body: { version: number },
): Promise<{ mode: 'cleared'; version: number; profile: ResearchProfile }> {
  return api<{ mode: 'cleared'; version: number; profile: ResearchProfile }>(
    `/news/profiles/${encodeURIComponent(profileId)}/sec-binding/clear`,
    body,
  )
}

export function triggerProfileSecRefreshApi(
  profileId: string,
  body?: { lookback_days?: number; overlap_days?: number; force?: boolean },
): Promise<SecRefreshJobResponse> {
  return api<SecRefreshJobResponse>(
    `/news/profiles/${encodeURIComponent(profileId)}/sec-refresh`,
    body ?? { lookback_days: 90, overlap_days: 7, force: true },
  )
}

export function fetchResearchJobApi(jobId: string): Promise<SecRefreshJobResponse> {
  return api<SecRefreshJobResponse>(`/research/jobs/${encodeURIComponent(jobId)}`)
}

export function fetchEvidenceBodyApi(
  itemId: string,
  force = false,
): Promise<NewsEvidenceBodyResponse> {
  const qs = force ? '?force=true' : ''
  return api<NewsEvidenceBodyResponse>(
    `/news/evidences/${encodeURIComponent(itemId)}/fetch-body${qs}`,
    {},
    'POST',
  )
}

export function fetchMacroIndicatorsApi(): Promise<MacroIndicatorsResponse> {
  return api<MacroIndicatorsResponse>('/news/macro/indicators')
}

export function refreshMacroIndicatorsApi(): Promise<{
  snapshot: MacroIndicatorsResponse
  warnings: string[]
}> {
  return api<{ snapshot: MacroIndicatorsResponse; warnings: string[] }>(
    '/news/macro/indicators/refresh',
    {},
    'POST',
  )
}

export function fetchMacroCalendarApi(series?: string): Promise<MacroCalendarResponse> {
  const qs = series ? `?series=${encodeURIComponent(series)}` : ''
  return api<MacroCalendarResponse>(`/news/macro/calendar${qs}`)
}

export function syncMacroCalendarApi(): Promise<MacroCalendarSyncResponse> {
  return api<MacroCalendarSyncResponse>('/news/macro/calendar/sync', {}, 'POST')
}

export function fetchCnFundsOverviewApi(): Promise<CnFundOverviewResponse> {
  return api<CnFundOverviewResponse>('/news/cn-funds/overview')
}

export function refreshCnFundApi(fundCode: string): Promise<CnFundRefreshResponse> {
  return api<CnFundRefreshResponse>(
    `/news/cn-funds/${encodeURIComponent(fundCode)}/refresh`,
    {},
    'POST',
  )
}

export function fetchCryptoContextApi(): Promise<CryptoContextResponse> {
  return api<CryptoContextResponse>('/news/crypto/context')
}

export function validateBookmarkDraft(input: {
  title: string
  url: string
  note: string
}): { valid: boolean; error?: string; normalizedUrl?: string } {
  const title = input.title.trim()
  if (!title) return { valid: false, error: '请填写书签名称。' }
  if (title.length > MAX_BOOKMARK_TITLE) {
    return { valid: false, error: `书签名称不能超过 ${MAX_BOOKMARK_TITLE} 个字符。` }
  }
  if (input.note.trim().length > MAX_BOOKMARK_NOTE) {
    return { valid: false, error: `书签说明不能超过 ${MAX_BOOKMARK_NOTE} 个字符。` }
  }
  if (!input.url.trim()) return { valid: false, error: '请填写公开 HTTPS 网址。' }
  const check = validatePublicHttpsUrl(input.url)
  if (!check.valid || !check.normalized) {
    return { valid: false, error: check.error || '请输入有效的公开 HTTPS 网址。' }
  }
  return { valid: true, normalizedUrl: check.normalized }
}

const EQUITY_MARKET_CURRENCY: Record<string, string> = {
  US: 'USD',
  HK: 'HKD',
  CN_SH: 'CNY',
  CN_SZ: 'CNY',
  JP: 'JPY',
  GB: 'GBP',
  MY: 'MYR',
}

const FUND_MARKET_CURRENCY: Record<string, string> = {
  FUND_CN: 'CNY',
  US: 'USD',
  HK: 'HKD',
  JP: 'JPY',
  GB: 'GBP',
  MY: 'MYR',
}

const RECOGNIZED_CRYPTO = new Set([
  'BTC', 'ETH', 'SOL', 'BNB', 'XRP', 'ADA', 'DOGE', 'TRX',
  'TON', 'AVAX', 'DOT', 'LINK', 'LTC', 'BCH', 'ATOM', 'NEAR',
  'SUI', 'APT', 'UNI', 'AAVE', 'XLM', 'ETC', 'FIL', 'HBAR',
  'ICP', 'ARB', 'OP', 'USDT', 'USDC',
])

const STOCK_TOKEN_SUFFIXES = ['-USD', '-USDT', '-USDC', '-SWAP', '-PERP']

/**
 * Frontend mirror of backend canonical_instrument strictly for merge-impact preview before edit save.
 * Actual profile binding ALWAYS uses the authoritative backend instrument_key returned in holding_view.
 */
export function previewCanonicalAssetKey(input: {
  accountId: string
  symbol: string
  currency: string
  assetType: string
  market: string
  marketSymbol: string
}): { key: string; confirmed: boolean } {
  const kind = input.assetType === 'etf' ? 'stock' : (input.assetType || 'other').trim().toLowerCase()
  const mkt = (input.market || '').trim().toUpperCase()
  const cur = (input.currency || '').trim().toUpperCase()
  const sym = normalizeSymbolKey(input.symbol)
  const raw = normalizeSymbolKey(input.marketSymbol || input.symbol)
  const fallback = `unconfirmed:${input.accountId || `unassigned:${cur}`}:${sym}`

  if (!raw || !mkt || !cur) return { key: fallback, confirmed: false }

  if (kind === 'stock') {
    if (EQUITY_MARKET_CURRENCY[mkt] !== cur) return { key: fallback, confirmed: false }
    if (raw.includes('/') || STOCK_TOKEN_SUFFIXES.some((s) => raw.endsWith(s))) {
      return { key: fallback, confirmed: false }
    }
    if (mkt === 'US') {
      const code = raw.replace(/\./g, '-')
      if (/^[A-Z][A-Z0-9-]{0,19}$/.test(code) && !STOCK_TOKEN_SUFFIXES.some((s) => code.endsWith(s))) {
        return { key: `stock:US:${cur}:${code}`, confirmed: true }
      }
    } else if (mkt === 'HK') {
      const base = raw.endsWith('.HK') ? raw.slice(0, -3) : raw
      if (/^\d{1,5}$/.test(base) && Number(base) > 0) {
        return { key: `stock:HK:${cur}:${String(Number(base)).padStart(4, '0')}.HK`, confirmed: true }
      }
    } else if (mkt === 'CN_SH') {
      const base = raw.endsWith('.SS') || raw.endsWith('.SH') ? raw.slice(0, -3) : raw
      if (/^\d{6}$/.test(base)) return { key: `stock:CN_SH:${cur}:${base}.SS`, confirmed: true }
    } else if (mkt === 'CN_SZ') {
      const base = raw.endsWith('.SZ') ? raw.slice(0, -3) : raw
      if (/^\d{6}$/.test(base)) return { key: `stock:CN_SZ:${cur}:${base}.SZ`, confirmed: true }
    } else if (mkt === 'JP') {
      const base = raw.endsWith('.T') ? raw.slice(0, -2) : raw
      if (/^\d{4}$/.test(base)) return { key: `stock:JP:${cur}:${base}.T`, confirmed: true }
    } else if (mkt === 'GB') {
      const base = raw.endsWith('.L') ? raw.slice(0, -2) : raw
      if (/^[A-Z0-9]{1,6}$/.test(base)) return { key: `stock:GB:${cur}:${base}.L`, confirmed: true }
    } else if (mkt === 'MY') {
      const base = raw.endsWith('.KL') ? raw.slice(0, -3) : raw
      if (/^[A-Z0-9]{4,8}$/.test(base)) return { key: `stock:MY:${cur}:${base}.KL`, confirmed: true }
    }
    return { key: fallback, confirmed: false }
  }

  if (kind === 'fund') {
    if (FUND_MARKET_CURRENCY[mkt] !== cur) return { key: fallback, confirmed: false }
    if (mkt === 'FUND_CN') {
      if (/^\d{6}$/.test(raw)) return { key: `fund:FUND_CN:${cur}:${raw}`, confirmed: true }
      return { key: fallback, confirmed: false }
    }
    if (/^[A-Z0-9.-]{1,20}$/.test(raw) && !STOCK_TOKEN_SUFFIXES.some((s) => raw.endsWith(s))) {
      return { key: `fund:${mkt}:${cur}:${raw}`, confirmed: true }
    }
    return { key: fallback, confirmed: false }
  }

  if (kind === 'crypto') {
    if (mkt !== 'CRYPTO') return { key: fallback, confirmed: false }
    if (/(?:-(?:SWAP|PERP)|_(?:SWAP|PERP)|-\d{6})$/.test(raw)) return { key: fallback, confirmed: false }
    const pair = /^([A-Z0-9]{1,20})[-/]([A-Z0-9]{2,10})$/.exec(raw)
    if (pair) {
      const [, base, quote] = pair
      if (quote === cur && base !== cur && RECOGNIZED_CRYPTO.has(base)) {
        return { key: `crypto:CRYPTO:${cur}:${base}`, confirmed: true }
      }
      return { key: fallback, confirmed: false }
    }
    if (/^[A-Z0-9]{1,20}$/.test(raw) && raw !== cur && RECOGNIZED_CRYPTO.has(raw)) {
      return { key: `crypto:CRYPTO:${cur}:${raw}`, confirmed: true }
    }
  }
  return { key: fallback, confirmed: false }
}

/**
 * Locate the authoritative backend instrument_key from a freshly reloaded holding_view
 * right after saving a manual holding.
 */
export function findAuthoritativeAssetKey(
  holdingView: HoldingView | undefined,
  criteria: {
    accountId: string | null | undefined
    currency: string
    symbol: string
    assetType: string
    market: string
    marketSymbol: string
  },
): { assetKey: string; asset: PortfolioAsset | null } | null {
  if (!holdingView) return null
  const sym = normalizeSymbolKey(criteria.symbol)
  const cur = criteria.currency.trim().toUpperCase()
  const mkt = (criteria.market || '').trim().toUpperCase()
  const msym = normalizeSymbolKey(criteria.marketSymbol || '')
  const accId = (criteria.accountId || '').trim()

  const candidates = (holdingView.positions ?? []).filter((p: ViewPosition) => {
    if (normalizeSymbolKey(p.symbol) !== sym) return false
    if (p.currency.toUpperCase() !== cur) return false
    if (accId) return p.account_id === accId
    return p.has_source === false || p.account_id.startsWith('unassigned:')
  })

  let chosen: ViewPosition | undefined
  if (candidates.length === 1) {
    chosen = candidates[0]
  } else if (candidates.length > 1) {
    chosen =
      candidates.find(
        (p) =>
          (p.asset_type || 'other') === criteria.assetType &&
          (p.market || '').toUpperCase() === mkt &&
          normalizeSymbolKey(p.market_symbol || '') === msym,
      ) ??
      candidates.find((p) => (p.asset_type || 'other') === criteria.assetType && (p.market || '').toUpperCase() === mkt) ??
      candidates[0]
  }

  const key = chosen?.instrument_key
  if (!key) return null
  const asset = (holdingView.assets ?? []).find((a) => a.key === key) ?? null
  return { assetKey: key, asset }
}
