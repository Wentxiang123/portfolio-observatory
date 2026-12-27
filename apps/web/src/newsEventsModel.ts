export type NewsEventView = 'mainstream' | 'scheduled' | 'all'
export type NewsEventStatus = 'scheduled' | 'published' | 'revised' | 'retracted'
export type EvidenceBodyStatus = 'not_fetched' | 'parsed' | 'incomplete' | 'malformed'
export type NewsCoverageStatus =
  | 'covered'
  | 'no_announcements_in_window'
  | 'unbound'
  | 'never_refreshed'
  | 'refresh_failed'
  | 'evidence_stale'

export type EventMatchSummary = {
  profile_id: string
  profile_name: string
  match_path: string
  match_path_label: string
  match_reason: string
  relevance_score: number
  binding_version: number
  matched_asset_key: string | null
  in_current_holdings: boolean
}

export type ProfileCoverageSummary = {
  profile_id: string
  profile_name: string
  asset_key: string | null
  source: string
  coverage_status: NewsCoverageStatus | string
  coverage_status_label: string
  last_success_at: string | null
  coverage_from: string | null
  coverage_to: string | null
  failure_reason: string | null
}

export type NewsEvidenceDetail = {
  id: string
  source: string
  external_id: string
  content_version: number
  canonical_url: string | null
  url_safe: boolean
  title: string
  summary: string
  published_at: string
  fetched_at: string
  evidence_locator: Record<string, unknown>
  parser_version: string
  entity_key: string
  entity_name: string
  correction_status: string
  correction_status_label: string
  supersedes_item_id: string | null
  relation_type: string
  relation_type_label: string
  is_primary: boolean
  quality_status: string
  quality_status_label: string
  quality_issues: string[]
  is_official: boolean
  body_status?: EvidenceBodyStatus
  body_excerpt?: string
  body_fetched_at?: string | null
  body_truncated?: boolean
  body_issues?: string[]
  can_fetch_body?: boolean
}

export type NewsEvidenceBodyResponse = {
  owner_fingerprint: string
  item_id: string
  source: string
  external_id: string
  body_status: EvidenceBodyStatus
  body_excerpt: string
  body_fetched_at: string | null
  body_truncated: boolean
  body_issues: string[]
  already_cached: boolean
}

export type SecRefreshJobResponse = {
  id: string
  kind: string
  status: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed' | 'cancelled'
  deduplicated: boolean
  scope_key: string
  scope: Record<string, unknown>
  input_version: string
  cursor: Record<string, unknown>
  result_summary: Record<string, unknown>
  attempts: number
  max_attempts: number
  cancel_requested: boolean
  next_run_at: string | null
  error_code: string | null
  error_message: string | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  updated_at: string | null
}

export type ResearchEventSummary = {
  id: string
  event_key: string
  subject_key: string
  subject_name: string
  market: string
  currency: string
  event_type: string
  title: string
  summary: string
  scheduled_at: string | null
  occurred_at: string | null
  published_at?: string | null
  status: NewsEventStatus | string
  status_label: string
  quality_status: string
  quality_status_label: string
  quality_issues: string[]
  revision_count: number
  evidence_count: number
  latest_evidence_id: string | null
  latest_evidence_url: string | null
  latest_evidence_source: string | null
  tags: string[]
  matches: EventMatchSummary[]
}

export type NewsEventsPageResponse = {
  owner_fingerprint: string
  view: NewsEventView
  coverage_status: NewsCoverageStatus | string
  coverage_status_label: string
  coverage_detail: string
  profile_coverage: ProfileCoverageSummary[]
  items: ResearchEventSummary[]
  limit: number
  has_more: boolean
  next_cursor: string | null
  auto_fetch_enabled: boolean
}

export type EventExposurePathItem = {
  holding_key: string
  holding_symbol: string
  holding_name: string
  path_type: 'direct' | 'lookthrough' | 'macro_channel'
  path_type_label: string
  raw_holding_value: string
  effective_weight: string
  effective_value: string
  effective_ratio: string | null
  deduplicated: boolean
  deduplication_note: string | null
  chain: string[]
  disclosure_source: string | null
  disclosed_at: string | null
  standard_exposure_codes: string[]
  channel_explanation: string | null
}

export type EventUndisclosedExposureItem = {
  holding_key: string
  holding_symbol: string
  undisclosed_weight: string
  undisclosed_value: string
  undisclosed_ratio: string | null
  reason: string
}

export type EventExposureProjection = {
  event_id: string
  currency: string
  as_of: string
  holdings_as_of: string
  holdings_basis: 'historical_as_of' | 'current_portfolio' | 'current_holdings_fallback' | 'no_holdings'
  holdings_basis_label: string
  denominator_value: string
  denominator_basis: string
  denominator_label: string
  known_exposure_value: string
  known_exposure_ratio: string | null
  direct_exposure_value: string
  lookthrough_exposure_value: string
  macro_channel_value: string
  macro_channel_ratio: string | null
  undisclosed_value: string
  undisclosed_ratio: string | null
  unvalued_holding_count: number
  is_pre_event_scope: boolean
  paths: EventExposurePathItem[]
  undisclosed_items: EventUndisclosedExposureItem[]
  warnings: string[]
  correlation_disclaimer: string
}

export type EventObservationWindow = {
  market: string
  rule: string
  observation_date_bj: string
  label: string
  detail: string
  window_start_utc: string | null
  window_end_utc: string | null
}

export type EventValueRecord = {
  label: string
  original_value: string | null
  revised_value: string | null
  expected_value: string | null
  previous_value: string | null
  unit: string
  source: string
  revised_at: string | null
}

export type EventVerificationSummary = {
  status: 'verified' | 'unverified_rumor' | 'unverified_in_window' | 'unable_to_verify_refresh_failed' | 'never_checked'
  status_label: string
  detail: string
  historical_verified?: boolean
  latest_refresh_failed?: boolean
  latest_failure_at?: string | null
  latest_failure_detail?: string | null
  scoped_profile_ids?: string[]
  checked_sources: string[]
  coverage_from: string | null
  coverage_to: string | null
  last_success_at: string | null
  failure_reasons: string[]
}

export type ContemporaneousEventMarker = {
  event_id: string
  date_bj: string
  published_at: string | null
  scheduled_at: string | null
  title: string
  event_type: string
  status: string
  status_label: string
  subject_name: string
  observation_window_label: string
  matched_paths: string[]
  known_exposure_ratio: string | null
  holdings_basis_label: string
  note: string
}

export type MacroIndicatorItem = {
  symbol: string
  name: string
  unit: 'index_points' | 'yield_pct' | 'quote'
  unit_label: string
  unit_note: string
  frequency: 'daily'
  frequency_label: string
  available: boolean
  latest_value: string | null
  as_of_date: string | null
  is_stale: boolean
  stale_note: string | null
  sample_count: number
  window_trading_days: number
  window_from: string | null
  window_to: string | null
  min_value: string | null
  max_value: string | null
  percentile: string | null
  percentile_note: string
  source: string | null
  standard_exposures: string[]
}

export type MacroIndicatorsResponse = {
  owner_fingerprint: string
  as_of_bj: string
  items: MacroIndicatorItem[]
  etf_flows_status: 'not_enabled'
  etf_flows_note: string
  disclaimer: string
  auto_fetch_enabled: boolean
}

export type MacroCalendarItem = {
  event_key: string
  series: 'FOMC' | 'CPI' | 'PCE' | 'NFP'
  title: string
  source: string
  source_url: string | null
  timezone: string
  scheduled_at: string
  original_scheduled_at: string | null
  reschedule_reason: string | null
  cancel_reason: string | null
  published_at: string | null
  status: 'scheduled' | 'rescheduled' | 'published' | 'revised' | 'cancelled'
  status_label: string
  first_release_value: string | null
  first_release_source_url?: string | null
  revised_value: string | null
  revised_at: string | null
  revised_source_url?: string | null
  previous_value: string | null
  previous_source_url?: string | null
  expected_value: string | null
  expected_source: string | null
  expected_source_url: string | null
  unit: string
  standard_exposures: string[]
  notes: string
  values_quarantined?: boolean
  warnings: string[]
}

export type MacroCalendarResponse = {
  owner_fingerprint: string
  schema_version: number
  updated_at: string | null
  maintenance_note: string
  items: MacroCalendarItem[]
  auto_fetch_enabled: boolean
}

export type MacroCalendarSyncResponse = {
  owner_fingerprint: string
  synced_events: number
  created_events: number
  updated_events: number
  skipped_items: number
}

export type CnFundUnderlyingLink = {
  child_key: string
  child_symbol: string
  child_name: string
  effective_weight: string
  value: string
  chain: string[]
  source: string | null
  disclosed_at: string | null
}

export type CnFundDisclosureEventSummary = {
  event_id: string
  category: string
  category_label: string
  title: string
  published_at: string | null
  status: string
  canonical_url: string | null
}

export type CnFundOverviewItem = {
  fund_code: string
  asset_key: string
  display_name: string
  profile_id: string | null
  known_value: string | null
  manual_csrc_url: string
  manual_aux_url: string
  refresh_status: string
  last_success_at: string | null
  coverage_from?: string | null
  coverage_to?: string | null
  coverage_complete?: boolean | null
  partial_coverage?: boolean
  pages_fetched?: number | null
  coverage_note?: string | null
  failure_reason: string | null
  disclosures: CnFundDisclosureEventSummary[]
  underlying_companies: CnFundUnderlyingLink[]
  undisclosed_weight: string | null
  undisclosed_value: string | null
  proxy_cue: string | null
}

export type CnFundOverviewResponse = {
  owner_fingerprint: string
  allowlisted_categories: { code: string; label: string }[]
  funds: CnFundOverviewItem[]
  boundary_note: string
  auto_fetch_enabled: boolean
}

export type CnFundRefreshResponse = {
  owner_fingerprint: string
  fund_code: string
  ok: boolean
  ingested_items: number
  deduplicated_items: number
  categories_seen: string[]
  pages_fetched?: number
  reached_boundary?: boolean
  coverage_complete?: boolean
  partial_coverage?: boolean
  watermark_advanced?: boolean
  anomalous_date_count?: number
  coverage_from?: string | null
  coverage_to?: string | null
  fallback_manual_url: string
  warnings: string[]
  error_message: string | null
}

export type CryptoDirectoryEntry = {
  institution: string
  url: string
  scope: string
}

export type CryptoHoldingContextItem = {
  symbol: string
  asset_key: string
  display_name: string
  currency: string
  verified_in_directory: boolean
  official_entries: CryptoDirectoryEntry[]
  realized_vol_250d: string | null
  vol_percentile_250d: string | null
  vol_sample_days: number
  vol_as_of_date: string | null
  gap_note: string | null
}

export type CryptoContextResponse = {
  owner_fingerprint: string
  holdings: CryptoHoldingContextItem[]
  macro_indicators: MacroIndicatorItem[]
  upcoming_macro_events: MacroCalendarItem[]
  boundary_note: string
  auto_fetch_enabled: boolean
}

export type ResearchEventDetailResponse = {
  owner_fingerprint: string
  event: ResearchEventSummary
  evidences: NewsEvidenceDetail[]
  exposure?: EventExposureProjection | null
  observation_window?: EventObservationWindow | null
  verification_summary?: EventVerificationSummary | null
  value_records?: EventValueRecord[]
  auto_fetch_enabled: boolean
}

const PUBLIC_HOST_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$/
const IPV4_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/

function hasControlOrWhitespace(text: string): boolean {
  for (let i = 0; i < text.length; i += 1) {
    const code = text.charCodeAt(i)
    if (code <= 32 || code === 127) return true
  }
  return false
}

/**
 * Validates that an evidence link is a clean public HTTPS URL safe for user-initiated opening.
 * Allows query strings used by official filing URLs, while rejecting non-HTTPS, credentials,
 * fragments (#), non-443 ports, localhost/internal domains, IP literals, and control chars.
 */
export function isSafeEvidenceHttpsUrl(raw: string | null | undefined): boolean {
  if (!raw || typeof raw !== 'string') return false
  const url = raw.trim()
  if (!url || url.length > 450) return false
  if (url.includes('#') || url.includes('\\') || hasControlOrWhitespace(url)) return false
  try {
    const parsed = new URL(url)
    if (parsed.protocol !== 'https:') return false
    if (parsed.username || parsed.password) return false
    if (parsed.port && parsed.port !== '443') return false
    const host = parsed.hostname.replace(/\.$/, '').toLowerCase()
    if (!host || host.includes(':') || IPV4_RE.test(host)) return false
    if (
      host === 'localhost' ||
      host.endsWith('.localhost') ||
      host.endsWith('.local') ||
      host.endsWith('.internal') ||
      host.endsWith('.lan') ||
      host.endsWith('.home.arpa')
    ) {
      return false
    }
    return PUBLIC_HOST_RE.test(host)
  } catch {
    return false
  }
}

const EVENT_STATUS_META: Record<NewsEventStatus, { label: string; tone: '' | 'green' | 'warn' }> = {
  scheduled: { label: '计划中', tone: '' },
  published: { label: '已发布', tone: 'green' },
  revised: { label: '已修订', tone: 'warn' },
  retracted: { label: '已撤回', tone: 'warn' },
}

export function eventStatusMeta(
  status?: string | null,
  fallbackLabel?: string,
): { label: string; tone: '' | 'green' | 'warn' } {
  if (status && status in EVENT_STATUS_META) {
    return EVENT_STATUS_META[status as NewsEventStatus]
  }
  return { label: fallbackLabel || status || '未知状态', tone: '' }
}

const COVERAGE_STATUS_META: Record<NewsCoverageStatus, { label: string; tone: '' | 'green' | 'warn' }> = {
  covered: { label: '已覆盖', tone: 'green' },
  no_announcements_in_window: { label: '覆盖期内无公告', tone: 'green' },
  unbound: { label: '未绑定', tone: '' },
  never_refreshed: { label: '未刷新', tone: '' },
  refresh_failed: { label: '刷新失败', tone: 'warn' },
  evidence_stale: { label: '证据过期', tone: 'warn' },
}

export function coverageStatusMeta(
  status?: string | null,
  fallbackLabel?: string,
): { label: string; tone: '' | 'green' | 'warn' } {
  if (status && status in COVERAGE_STATUS_META) {
    return COVERAGE_STATUS_META[status as NewsCoverageStatus]
  }
  return { label: fallbackLabel || status || '未刷新', tone: '' }
}

export function formatEvidenceLocator(locator: Record<string, unknown> | null | undefined): string {
  if (!locator || typeof locator !== 'object') return ''
  const parts: string[] = []
  for (const [k, v] of Object.entries(locator)) {
    if (v == null || v === '') continue
    parts.push(`${k}: ${String(v)}`)
  }
  return parts.join(' · ')
}

export function normalizeCikDraft(raw: string): string | null {
  const m = /^(?:CIK[\s:-]*)?0*(\d{1,10})$/i.exec(raw.trim())
  if (!m) return null
  const digits = m[1]
  if (!digits || Number(digits) <= 0) return null
  return digits.padStart(10, '0')
}

export function formatExposureRatioPct(ratio: string | null | undefined): string {
  if (ratio == null || ratio === '') return '—'
  const n = Number(ratio)
  if (!Number.isFinite(n)) return '—'
  return `${(n * 100).toFixed(2)}%`
}

export function verificationStatusMeta(
  status?: EventVerificationSummary['status'] | string | null,
  fallbackLabel?: string,
): { label: string; tone: '' | 'green' | 'warn' } {
  if (status === 'verified') return { label: fallbackLabel || '已核验', tone: 'green' }
  if (status === 'unable_to_verify_refresh_failed') {
    return { label: fallbackLabel || '抓取失败 · 无法核验', tone: 'warn' }
  }
  if (status === 'unverified_rumor') {
    return { label: fallbackLabel || '未核实传闻（已拦截）', tone: 'warn' }
  }
  if (status === 'unverified_in_window') {
    return { label: fallbackLabel || '覆盖窗口内未获佐证', tone: '' }
  }
  return { label: fallbackLabel || '尚未核验', tone: '' }
}

export function formatMacroIndicatorValue(
  value: string | null | undefined,
  unit: MacroIndicatorItem['unit'] | string,
): string {
  if (value == null || value === '') return '—'
  const n = Number(value)
  if (!Number.isFinite(n)) return value
  if (unit === 'yield_pct') return `${n.toFixed(2)}%`
  return `${n.toFixed(2)} 点`
}

export function macroStatusMeta(
  status?: MacroCalendarItem['status'] | string | null,
  fallbackLabel?: string,
): { label: string; tone: '' | 'green' | 'warn' } {
  if (status === 'published') return { label: fallbackLabel || '已发布', tone: 'green' }
  if (status === 'revised') return { label: fallbackLabel || '已修订', tone: 'warn' }
  if (status === 'rescheduled') return { label: fallbackLabel || '已改期', tone: 'warn' }
  if (status === 'cancelled') return { label: fallbackLabel || '已撤销', tone: 'warn' }
  return { label: fallbackLabel || '计划中', tone: '' }
}

export function bodyStatusMeta(
  status?: EvidenceBodyStatus | string | null,
): { label: string; tone: '' | 'green' | 'warn' } {
  if (status === 'parsed') return { label: '已解析纯文本安全摘要', tone: 'green' }
  if (status === 'incomplete') return { label: '正文残缺（仅作参考）', tone: 'warn' }
  if (status === 'malformed') return { label: '正文格式异常（未推断业绩）', tone: 'warn' }
  return { label: '未解析正文（仅索引）', tone: '' }
}

export function buildNewsEventsQueryString(params: {
  view: NewsEventView
  currency?: string
  matchedOnly?: boolean
  limit?: number
  cursor?: string | null
}): string {
  const qs = new URLSearchParams({
    view: params.view,
    limit: String(params.limit ?? 20),
  })
  if (params.currency) qs.set('currency', params.currency)
  if (params.matchedOnly) qs.set('matched_only', 'true')
  if (params.cursor) qs.set('cursor', params.cursor)
  return qs.toString()
}
