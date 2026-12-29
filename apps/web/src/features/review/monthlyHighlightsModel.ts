export type ReplayStatus =
  | 'available'
  | 'not_matured'
  | 'missing_price'
  | 'basis_mismatch'
  | 'unknown_anchor'

export type TimingRelation =
  | 'published_before_trade'
  | 'published_after_trade'
  | 'order_uncertain'

export type TradeSourceKind = 'ledger' | 'position_action' | 'record_only' | 'dca'

export const SOURCE_KIND_LABELS: Record<TradeSourceKind, string> = {
  ledger: '账本',
  position_action: '手填',
  record_only: '仅记录',
  dca: '定投',
}

export function formatReplayBadge(
  horizonDays: number,
  status: ReplayStatus,
  returnPct: string | null | undefined,
): { text: string; tone: 'up' | 'down' | 'muted' } {
  if (status === 'available' && returnPct != null && returnPct !== '') {
    const n = Number(returnPct)
    if (Number.isFinite(n)) {
      const pct = n * 100
      const sign = pct > 0 ? '+' : ''
      return {
        text: `+${horizonDays}日 ${sign}${pct.toFixed(2)}%`,
        tone: pct > 0 ? 'up' : pct < 0 ? 'down' : 'muted',
      }
    }
  }
  if (status === 'not_matured') {
    return { text: `+${horizonDays}日 未到期`, tone: 'muted' }
  }
  if (status === 'missing_price') {
    return { text: `+${horizonDays}日 缺行情`, tone: 'muted' }
  }
  if (status === 'basis_mismatch') {
    return { text: `+${horizonDays}日 口径不一致`, tone: 'muted' }
  }
  return { text: `+${horizonDays}日 锚点未知`, tone: 'muted' }
}

export function formatHighlightsSelectionSummary(selectedCount: number, totalTrades: number): string {
  if (totalTrades <= 0) return '本区间暂无可复查的有效交易'
  if (totalTrades > selectedCount) {
    return `已选 ${selectedCount} / 共 ${totalTrades} 笔`
  }
  return `共 ${totalTrades} 笔`
}

export function formatTradeFeeText(
  fee: string | null | undefined,
  feeCurrency: string | null | undefined,
  feeMissing: boolean,
): string {
  if (feeMissing || fee == null || fee === '') {
    return '缺失（不补零）'
  }
  return feeCurrency ? `${fee} ${feeCurrency}` : fee
}

export function isSafeOfficialHref(rawUrl: string | null | undefined): boolean {
  if (!rawUrl) return false
  try {
    const u = new URL(rawUrl.trim())
    return u.protocol === 'https:' && Boolean(u.hostname)
  } catch {
    return false
  }
}

export function timingBadgeTone(
  relation: TimingRelation,
  isScheduledFuture: boolean,
  isRetracted: boolean,
): string {
  if (isRetracted) return 'muted'
  if (isScheduledFuture) return 'blue'
  if (relation === 'published_before_trade') return 'green'
  if (relation === 'published_after_trade') return 'warn'
  return 'muted'
}
