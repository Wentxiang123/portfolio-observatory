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
