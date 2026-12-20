export type RouteId =
  | 'overview'
  | 'upload'
  | 'positions'
  | 'analytics'
  | 'calendar'
  | 'trades'
  | 'news'
  | 'settings'

export type NavItem = {
  id: RouteId
  title: string
}

export const NAV_ITEMS: readonly NavItem[] = [
  { id: 'overview', title: '资产总览' },
  { id: 'upload', title: '导入中心' },
  { id: 'positions', title: '我的组合' },
  { id: 'analytics', title: '收益与风险' },
  { id: 'calendar', title: '收益日历' },
  { id: 'trades', title: '交易记录' },
  { id: 'news', title: '消息观察' },
  { id: 'settings', title: '设置与数据' },
] as const

const VALID_ROUTES = new Set<RouteId>(NAV_ITEMS.map((n) => n.id))

export function isValidRoute(value: string): value is RouteId {
  return VALID_ROUTES.has(value as RouteId)
}

export function parseHashRoute(hash: string | null | undefined): RouteId {
  if (!hash) return 'overview'
  const cleaned = hash.replace(/^#\/?/, '').split('?')[0].trim().toLowerCase()
  return isValidRoute(cleaned) ? cleaned : 'overview'
}

export function buildHashUrl(route: RouteId): string {
  return `#${route}`
}

export function resolveRouteTitle(route: RouteId): string {
  const item = NAV_ITEMS.find((n) => n.id === route)
  return item ? `${item.title} · 持仓观测站` : '持仓观测站'
}
