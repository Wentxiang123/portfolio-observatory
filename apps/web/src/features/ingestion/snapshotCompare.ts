import { isUnassignedAccountId, subtractExactDecimalStrings } from '../../holdings.ts'

export type SnapshotCompareRow = {
  symbol: string
  trade_currency: string
  quantity: string | null
  gross_amount: string | null
}

export type LiveHoldingPosition = {
  symbol: string
  currency?: string | null
  quantity?: string | number | null
  value?: string | number | null
  market_value?: string | number | null
}

export type SnapshotLiveComparison = {
  symbol: string
  snapshotCurrency: string
  liveCurrency: string | null
  hasLivePosition: boolean
  liveQuantityDisplay: string
  liveValueDisplay: string
  qtyDiff: string | null
  valueDiff: string | null
  currencyMismatch: boolean
  diffSummary: string
}

export function hasRealAccountId(accountId?: string | null): accountId is string {
  const clean = (accountId ?? '').trim()
  if (!clean) return false
  if (clean.toLowerCase() === 'all') return false
  return !isUnassignedAccountId(clean)
}

function presentText(v: string | number | null | undefined): string | null {
  if (v == null) return null
  const s = String(v).trim()
  return s === '' ? null : s
}

export function compareSnapshotWithLivePositions(
  snapshot: SnapshotCompareRow,
  livePositions: LiveHoldingPosition[],
): SnapshotLiveComparison {
  const sym = (snapshot.symbol || '').trim().toUpperCase()
  const snapCur = (snapshot.trade_currency || '').trim().toUpperCase()
  const sameSym = livePositions.filter((p) => String(p.symbol || '').trim().toUpperCase() === sym)
  const live =
    (snapCur
      ? sameSym.find((p) => String(p.currency || '').trim().toUpperCase() === snapCur)
      : undefined) ?? sameSym[0]

  if (!live) {
    return {
      symbol: snapshot.symbol,
      snapshotCurrency: snapCur,
      liveCurrency: null,
      hasLivePosition: false,
      liveQuantityDisplay: '—',
      liveValueDisplay: '—',
      qtyDiff: null,
      valueDiff: null,
      currencyMismatch: false,
      diffSummary: '仅截图存在（实时无此持仓）',
    }
  }

  const liveCur = (live.currency ?? '').trim().toUpperCase() || null
  const liveQtyStr = presentText(live.quantity)
  const liveValStr = presentText(live.market_value) ?? presentText(live.value)
  const snapQtyStr = presentText(snapshot.quantity)
  const snapValStr = presentText(snapshot.gross_amount)

  const currencyMissing = !snapCur || !liveCur
  const currencyMismatch = Boolean(!currencyMissing && snapCur !== liveCur)
  const qtyDiff = subtractExactDecimalStrings(snapQtyStr, liveQtyStr)
  const valueDiff = currencyMissing || currencyMismatch ? null : subtractExactDecimalStrings(snapValStr, liveValStr)

  const qtyText = qtyDiff !== null ? `股数差 ${qtyDiff}` : '股数不可比（缺失）'
  const valText = currencyMissing
    ? '市值不可比（缺少币种）'
    : currencyMismatch
      ? `市值不可比（异币种 ${snapCur} vs ${liveCur}）`
      : valueDiff !== null
        ? `市值差 ${valueDiff}`
        : '市值不可比（缺失）'

  return {
    symbol: snapshot.symbol,
    snapshotCurrency: snapCur,
    liveCurrency: liveCur,
    hasLivePosition: true,
    liveQuantityDisplay: liveQtyStr ?? '—',
    liveValueDisplay: liveValStr ?? '—',
    qtyDiff,
    valueDiff,
    currencyMismatch,
    diffSummary: `${qtyText} / ${valText}`,
  }
}
