export type RouteId =
  | 'overview'
  | 'upload'
  | 'positions'
  | 'analytics'
  | 'calendar'
  | 'trades'
  | 'news'
  | 'settings'

export type NavRouteId = Exclude<RouteId, 'upload'>
export type TradesTab = 'records' | 'imports' | 'dca'
export type SettingsTab = 'general' | 'audit' | 'diagnostics'
export type AnalyticsTab = 'insights' | 'review' | 'ledger'

export type NavItem = {
  id: NavRouteId
  title: string
}

export const NAV_ITEMS: readonly NavItem[] = [
  { id: 'overview', title: '资产总览' },
  { id: 'positions', title: '我的组合' },
  { id: 'trades', title: '交易管理' },
  { id: 'analytics', title: '收益与风险' },
  { id: 'calendar', title: '收益日历' },
  { id: 'news', title: '消息观察' },
  { id: 'settings', title: '设置与数据' },
] as const

const VALID_ROUTES = new Set<RouteId>([
  ...NAV_ITEMS.map((n) => n.id),
  'upload',
])

export function isValidRoute(value: string): value is RouteId {
  return VALID_ROUTES.has(value as RouteId)
}

export function parseHashState(hash: string | null | undefined): {
  route: RouteId
  query: URLSearchParams
} {
  if (!hash) return { route: 'overview', query: new URLSearchParams() }
  const stripped = hash.replace(/^#\/?/, '')
  const qIdx = stripped.indexOf('?')
  const pathPart = (qIdx >= 0 ? stripped.slice(0, qIdx) : stripped).trim().toLowerCase()
  const queryPart = qIdx >= 0 ? stripped.slice(qIdx + 1) : ''
  const route = isValidRoute(pathPart) ? pathPart : 'overview'
  return { route, query: new URLSearchParams(queryPart) }
}

export function parseHashRoute(hash: string | null | undefined): RouteId {
  return parseHashState(hash).route
}

export function resolveNavRoute(route: RouteId): NavRouteId {
  return route === 'upload' ? 'trades' : route
}

export function resolveTradesTab(route: RouteId, query?: URLSearchParams | null): TradesTab {
  if (route === 'upload') return 'imports'
  const raw = (query?.get('tab') || '').trim().toLowerCase()
  if (raw === 'imports' || raw === 'upload' || raw === 'batches') return 'imports'
  if (raw === 'dca') return 'dca'
  return 'records'
}

export function resolveSettingsTab(query?: URLSearchParams | null): SettingsTab {
  const raw = (query?.get('tab') || '').trim().toLowerCase()
  if (raw === 'audit') return 'audit'
  if (raw === 'diagnostics') return 'diagnostics'
  return 'general'
}

export function resolveAnalyticsTab(query?: URLSearchParams | null): AnalyticsTab {
  const raw = (query?.get('tab') || '').trim().toLowerCase()
  if (raw === 'review' || raw === 'period') return 'review'
  if (raw === 'ledger') return 'ledger'
  return 'insights'
}

export function buildHashUrl(
  route: RouteId,
  params?: Record<string, string | null | undefined>,
): string {
  const base = `#${route}`
  if (!params) return base
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v != null && v !== '') sp.set(k, v)
  }
  const qs = sp.toString()
  return qs ? `${base}?${qs}` : base
}

export type ReviewFocusParams = {
  month: string | null
  currency: string | null
  focusGroupId: string | null
  focusBatchId: string | null
}

const MONTH_PARAM_RE = /^\d{4}-\d{2}$/
const CUR_PARAM_RE = /^[A-Z]{2,10}$/

export function resolveReviewFocusParams(query?: URLSearchParams | null): ReviewFocusParams {
  const rawMonth = (query?.get('month') || '').trim()
  const rawCur = (query?.get('currency') || '').trim().toUpperCase()
  const rawGroup = (query?.get('focus_group_id') || '').trim() || null
  const rawBatch = (query?.get('focus_batch_id') || '').trim() || null
  // focus_group_id and focus_batch_id are strictly mutually exclusive!
  return {
    month: MONTH_PARAM_RE.test(rawMonth) ? rawMonth : null,
    currency: CUR_PARAM_RE.test(rawCur) ? rawCur : null,
    focusGroupId: rawGroup,
    focusBatchId: rawGroup ? null : rawBatch,
  }
}

export function buildAnalyticsReviewUrl(params: {
  month?: string | null
  currency?: string | null
  focusGroupId?: string | null
  focusBatchId?: string | null
}): string {
  const fg = (params.focusGroupId || '').trim() || undefined
  const fb = fg ? undefined : ((params.focusBatchId || '').trim() || undefined)
  return buildHashUrl('analytics', {
    tab: 'review',
    month: params.month || undefined,
    currency: params.currency ? params.currency.trim().toUpperCase() : undefined,
    focus_group_id: fg,
    focus_batch_id: fb,
  })
}

const EXPLICIT_TZ_SUFFIX_RE = /(Z|[+-]\d{2}:?\d{2})$/i
const FIXED_OFFSET_RE = /^(Z|[+-]\d{2}:\d{2})$/i
const NAIVE_DATETIME_RE = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/
const ISO_DATE_ONLY_RE = /^\d{4}-\d{2}-\d{2}$/
const FIXED_IANA_OFFSETS: Record<string, string> = {
  'Asia/Shanghai': '+08:00',
  'Asia/Hong_Kong': '+08:00',
  'Asia/Singapore': '+08:00',
  'Asia/Kuala_Lumpur': '+08:00',
  UTC: 'Z',
  'Etc/UTC': 'Z',
}

function formatDateToBjMonth(dt: Date): string | null {
  if (Number.isNaN(dt.getTime())) return null
  try {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
    }).formatToParts(dt)
    const y = parts.find((p) => p.type === 'year')?.value
    const m = parts.find((p) => p.type === 'month')?.value
    if (y && m && MONTH_PARAM_RE.test(`${y}-${m}`)) return `${y}-${m}`
  } catch {
    return null
  }
  return null
}

export function resolveLegacyBatchBjMonths(batch: {
  timestamp_rows?: Array<{
    attribution_date?: string | null
    utc_iso?: string | null
    dst_issue?: string | null
  }>
  payload?: {
    rows?: Array<Record<string, string>>
    timezone_offset?: string
    timezone_iana?: string
    statement_summary?: {
      timezone_detection?: {
        offset?: string | null
        iana?: string | null
        confidence?: string | null
      }
    }
  }
}): { months: string[]; reliable: boolean } {
  const monthsSet = new Set<string>()
  let reliable = true

  if (batch.timestamp_rows && batch.timestamp_rows.length > 0) {
    for (const tr of batch.timestamp_rows) {
      if (tr.dst_issue) {
        reliable = false
        continue
      }
      if (tr.attribution_date && ISO_DATE_ONLY_RE.test(tr.attribution_date)) {
        monthsSet.add(tr.attribution_date.slice(0, 7))
      } else if (tr.utc_iso && EXPLICIT_TZ_SUFFIX_RE.test(tr.utc_iso.trim())) {
        const m = formatDateToBjMonth(new Date(tr.utc_iso.trim()))
        if (m) monthsSet.add(m)
        else reliable = false
      } else {
        reliable = false
      }
    }
    const months = Array.from(monthsSet).sort()
    return { months, reliable: reliable && months.length > 0 }
  }

  const rows = batch.payload?.rows ?? []
  if (!rows.length) return { months: [], reliable: false }

  const p = batch.payload ?? {}
  let trustedOffset: string | null = null
  if (p.timezone_offset && FIXED_OFFSET_RE.test(p.timezone_offset.trim())) {
    trustedOffset = p.timezone_offset.trim().toUpperCase()
  } else if (p.timezone_iana && FIXED_IANA_OFFSETS[p.timezone_iana]) {
    trustedOffset = FIXED_IANA_OFFSETS[p.timezone_iana]
  } else if (p.statement_summary?.timezone_detection?.confidence === 'high') {
    const det = p.statement_summary.timezone_detection
    if (det.offset && FIXED_OFFSET_RE.test(det.offset.trim())) {
      trustedOffset = det.offset.trim().toUpperCase()
    } else if (det.iana && FIXED_IANA_OFFSETS[det.iana]) {
      trustedOffset = FIXED_IANA_OFFSETS[det.iana]
    }
  }

  for (const r of rows) {
    const raw = String(r.occurred_at || '').trim()
    if (!raw) {
      reliable = false
      continue
    }
    if (EXPLICIT_TZ_SUFFIX_RE.test(raw)) {
      const m = formatDateToBjMonth(new Date(raw.replace(' ', 'T')))
      if (m) monthsSet.add(m)
      else reliable = false
    } else if (trustedOffset && NAIVE_DATETIME_RE.test(raw)) {
      const m = formatDateToBjMonth(new Date(`${raw.replace(' ', 'T')}${trustedOffset}`))
      if (m) monthsSet.add(m)
      else reliable = false
    } else {
      reliable = false
    }
  }
  const months = Array.from(monthsSet).sort()
  return { months, reliable: reliable && months.length > 0 }
}

export function resolveRouteTitle(route: RouteId, query?: URLSearchParams | null): string {
  if (route === 'upload') return '导入批次 · 交易管理 · 持仓观测站'
  if (route === 'trades') {
    const t = resolveTradesTab(route, query)
    const sub = t === 'imports' ? '导入批次' : t === 'dca' ? '定投' : '交易记录'
    return `${sub} · 交易管理 · 持仓观测站`
  }
  if (route === 'analytics') {
    const t = resolveAnalyticsTab(query)
    const sub = t === 'review' ? '区间复盘' : t === 'ledger' ? '账本复盘' : '组合透视'
    return `${sub} · 收益与风险 · 持仓观测站`
  }
  const item = NAV_ITEMS.find((n) => n.id === route)
  return item ? `${item.title} · 持仓观测站` : '持仓观测站'
}
