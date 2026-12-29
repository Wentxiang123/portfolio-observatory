export type MarketViewId = 'us_equity' | 'crypto_spot' | 'fund_watch' | 'all'
export type AnalyticsScopeKind = 'portfolio' | 'account' | 'us_equity_usd'

export type SelectedAnalyticsScope = {
  marketView: MarketViewId
  scopeKind: AnalyticsScopeKind
  accountId: string | null
  label: string
}

export type ScopedAccountOption = {
  id: string
  name: string
  platform: string
  currency: string
  marketGroup: MarketViewId
  usEquityUsdEligible: boolean
}

export const MARKET_VIEW_TABS: Array<{ id: MarketViewId; label: string; desc: string }> = [
  { id: 'us_equity', label: '美股', desc: 'IBKR / moomoo 单账户只读核算与美股 USD 轻合并' },
  { id: 'crypto_spot', label: '加密现货', desc: '按账户独立查看加密现货（USDT 等原币计价）' },
  { id: 'fund_watch', label: '基金观察', desc: '手填快照、官方净值与定投观察' },
  { id: 'all', label: '全组合', desc: '历史全组合口径（含全局手填与无归属项）' },
]

export const DEFAULT_SCOPE: SelectedAnalyticsScope = {
  marketView: 'all',
  scopeKind: 'portfolio',
  accountId: null,
  label: '全组合',
}

export function scopeStorageKey(ownerKey: string): string {
  return `portfolio:analytics_scope:v1:${ownerKey || 'local'}`
}

export function serializeScopeKey(scope: SelectedAnalyticsScope): string {
  if (scope.scopeKind === 'account' && scope.accountId) {
    return `${scope.marketView}:account:${scope.accountId}`
  }
  return `${scope.marketView}:${scope.scopeKind}`
}

export function buildScopeQueryParams(scope: SelectedAnalyticsScope): Record<string, string> {
  if (scope.scopeKind === 'account' && scope.accountId) {
    return { scope_kind: 'account', account_id: scope.accountId }
  }
  if (scope.scopeKind === 'us_equity_usd') {
    return { scope_kind: 'us_equity_usd' }
  }
  return {}
}

export function canWriteWholePortfolioBackfill(scope: SelectedAnalyticsScope): boolean {
  return scope.scopeKind === 'portfolio'
}

export function describeWriteBackGuard(scope: SelectedAnalyticsScope): string | null {
  if (scope.scopeKind === 'portfolio') return null
  if (scope.scopeKind === 'account') {
    return '当前为单账户只读视图，禁止触发全组合日结写回；如需补齐全组合历史日结，请先切换至「全组合」范围。'
  }
  return '当前为美股 USD 轻合并只读视图，禁止触发全组合日结写回；请先切换至「全组合」范围或逐户补齐月结单。'
}

export function classifyAccountMarket(platform: string, markets: string[] = []): MarketViewId {
  const p = String(platform || '').trim().toLowerCase()
  const mkts = new Set(markets.map((m) => String(m || '').trim().toUpperCase()))
  // Strict Step 10.1 rule: NEVER infer US equity solely from USD, NEVER infer fund solely from CNY!
  if (p.includes('ibkr') || p.includes('moomoo') || p.includes('futu') || p.includes('tiger') || p.includes('schwab') || p.includes('fidelity')) {
    return 'us_equity'
  }
  if (p.includes('okx') || p.includes('binance') || p.includes('coinbase') || p.includes('kraken')) {
    return 'crypto_spot'
  }
  if (p.includes('alipay') || p.includes('ant') || p.includes('tiantian') || p.includes('支付宝') || p.includes('天天基金')) {
    return 'fund_watch'
  }
  if (mkts.has('US') && !mkts.has('CRYPTO') && !mkts.has('CN_FUND')) return 'us_equity'
  if (mkts.has('CRYPTO') && !mkts.has('US')) return 'crypto_spot'
  if (mkts.has('CN_FUND') || mkts.has('FUND')) return 'fund_watch'
  return 'all'
}

export function isUsEquityUsdEligible(account: { platform: string; currency: string; markets?: string[] }): boolean {
  const cur = String(account.currency || '').trim().toUpperCase()
  if (cur !== 'USD') return false
  return classifyAccountMarket(account.platform, account.markets) === 'us_equity'
}

export function formatLightMergeBanner(params: {
  verifiedCount: number
  pendingAccounts: Array<{ account_name: string; reason: string }>
  suspectedTransfersCount: number
  mergeMetricsPaused: boolean
}): { tone: 'green' | 'warn'; title: string; detail: string } {
  if (params.mergeMetricsPaused && params.suspectedTransfersCount > 0) {
    return {
      tone: 'warn',
      title: '检测到疑似未确认内部划转，已暂缓合并收益率与回撤',
      detail: `共有 ${params.suspectedTransfersCount} 笔跨户同币种流水待核；请手动配对确认或忽略后再查看合并指标，单账户结果仍可独立信任。`,
    }
  }
  if (params.pendingAccounts.length > 0) {
    const names = params.pendingAccounts.map((a) => `${a.account_name}（${a.reason}）`).join('、')
    return {
      tone: 'warn',
      title: `美股 USD 仅部分账户可核（已核 ${params.verifiedCount} 户 · 待补 ${params.pendingAccounts.length} 户）`,
      detail: `当前仅为已核账户小计，绝不冒充美股全貌；待补账户：${names}。`,
    }
  }
  return {
    tone: 'green',
    title: `美股 USD 轻合并已完整核对（共 ${params.verifiedCount} 户）`,
    detail: '已按日汇总各户净值、外部净流入与在途划转，并按合并净值路径重算 TWR 与回撤。',
  }
}
