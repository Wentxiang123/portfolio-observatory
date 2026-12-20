import type { LogicalRange, UTCTimestamp } from 'lightweight-charts'

export type SavedTimeRange = {
  from: UTCTimestamp
  to: UTCTimestamp
}

export type SavedChartViewport = {
  time: SavedTimeRange | null
  logical: LogicalRange | null
}

export type TimeScaleLike = {
  fitContent: () => void
  setVisibleRange: (range: SavedTimeRange) => void
  setVisibleLogicalRange: (range: LogicalRange) => void
  getVisibleRange: () => { from: unknown; to: unknown } | null
  getVisibleLogicalRange: () => LogicalRange | null
}

export type ViewportPointLike = {
  ts: number
  net_pnl: string
  total_assets: string | null
  net_pnl_no_fund_est: string
  total_assets_no_fund_est: string | null
  gap_before?: boolean
}

export function normalizeSavedTimeRange(raw: { from: unknown; to: unknown } | null): SavedTimeRange | null {
  if (!raw) return null
  const fromNum = Number(raw.from)
  const toNum = Number(raw.to)
  if (!Number.isFinite(fromNum) || !Number.isFinite(toNum) || fromNum > toNum) {
    return null
  }
  return {
    from: fromNum as UTCTimestamp,
    to: toNum as UTCTimestamp,
  }
}

export function buildChartRenderSignature(
  points: ViewportPointLike[],
  metric: 'net_pnl' | 'total_assets',
  openingRef: string | null | undefined,
  showNoFundEstLine: boolean,
): string {
  const parts: string[] = [metric, String(openingRef ?? ''), showNoFundEstLine ? '1' : '0', String(points.length)]
  for (const pt of points) {
    const mainVal = metric === 'net_pnl' ? pt.net_pnl : (pt.total_assets ?? '')
    const baseVal = showNoFundEstLine
      ? (metric === 'net_pnl' ? pt.net_pnl_no_fund_est : (pt.total_assets_no_fund_est ?? ''))
      : ''
    parts.push(`${pt.ts}:${mainVal}:${baseVal}:${pt.gap_before ? 1 : 0}`)
  }
  return parts.join('|')
}

export const USER_INTERACTION_WINDOW_MS = 450
export const PROGRAMMATIC_VIEWPORT_SUPPRESS_MS = 180

export function isGenuineUserViewportChange(
  isPointerActive: boolean,
  lastUserInteractionAtMs: number,
  nowMs: number,
  isProgrammatic: boolean,
  programmaticSuppressUntilMs = 0,
): boolean {
  if (isProgrammatic) return false
  // Suppress delayed/async callbacks (e.g. from setData / ResizeObserver / setVisibleRange)
  // unless a genuine user interaction occurred AFTER the programmatic window started.
  if (programmaticSuppressUntilMs > 0 && nowMs <= programmaticSuppressUntilMs) {
    const windowStartMs = programmaticSuppressUntilMs - PROGRAMMATIC_VIEWPORT_SUPPRESS_MS
    const interactedDuringOrAfter = lastUserInteractionAtMs > windowStartMs
    if (!isPointerActive && !interactedDuringOrAfter) {
      return false
    }
  }
  if (isPointerActive) return true
  return lastUserInteractionAtMs > 0 && nowMs - lastUserInteractionAtMs <= USER_INTERACTION_WINDOW_MS
}

export function normalizeAssetKeyList(keys: string[]): string[] {
  const out: string[] = []
  const seen = new Set<string>()
  for (const raw of keys) {
    const k = String(raw || '').trim()
    if (k && !seen.has(k)) {
      seen.add(k)
      out.push(k)
    }
  }
  return out
}

export function buildViewportContextKey(
  isSubView: boolean,
  dateOverride: string | null | undefined,
  selectedKeys: string[],
): string {
  // Strictly synchronous user inputs — NEVER depend on async payload?.date or subPayload?.date!
  const datePart = dateOverride && dateOverride.trim() ? dateOverride.trim() : 'live'
  if (isSubView) {
    const sortedKeys = normalizeAssetKeyList(selectedKeys).sort().join('|')
    return `sub:${datePart}:${sortedKeys}`
  }
  return `full:${datePart}`
}

export function buildSubScopeKey(
  ownerFp: string,
  currency: string,
  viewMode: string,
  selectedKeys: string[],
): string {
  const sortedKeys = normalizeAssetKeyList(selectedKeys).sort().join('|')
  return `${ownerFp || ''}:${(currency || 'CNY').toUpperCase()}:${viewMode || 'auto'}:${sortedKeys}`
}

export function mergeIncrementalLivePoints<T extends { ts: number; seq: number }>(
  prevPoints: T[],
  incomingPoints: T[],
  replacePoints: boolean,
  keyBy: 'seq' | 'ts' = 'seq',
): T[] {
  if (replacePoints) {
    const byTs = new Map<number, T>()
    for (const p of incomingPoints) byTs.set(p.ts, p)
    return Array.from(byTs.values()).sort((a, b) => a.ts - b.ts || a.seq - b.seq)
  }
  const merged = new Map<number, T>()
  for (const p of prevPoints) merged.set(keyBy === 'ts' ? p.ts : p.seq, p)
  for (const p of incomingPoints) merged.set(keyBy === 'ts' ? p.ts : p.seq, p)
  return Array.from(merged.values()).sort((a, b) => a.ts - b.ts || a.seq - b.seq)
}

export function shouldIgnoreStaleSnapshot(
  prev: { date?: string; display_currency?: string; mode?: string; seq: number; curve_version?: number } | null,
  incoming: { date?: string; display_currency?: string; mode?: string; seq: number; curve_version?: number },
  options: { sameScope: boolean; fromPoll: boolean },
): boolean {
  if (!prev || !options.sameScope || !options.fromPoll) return false
  if (prev.date !== incoming.date) return false
  if (prev.display_currency !== incoming.display_currency) return false
  if (prev.mode !== incoming.mode) return false
  if (
    prev.curve_version != null &&
    incoming.curve_version != null &&
    prev.curve_version !== incoming.curve_version
  ) {
    return false
  }
  return incoming.seq < prev.seq
}

export function applyViewportToTimeScale(
  timeScale: TimeScaleLike,
  saved: SavedChartViewport | null,
  dataMinTs: number | null,
  dataMaxTs: number | null,
): 'fitted' | 'restored_time' | 'restored_logical' {
  if (!saved) {
    timeScale.fitContent()
    return 'fitted'
  }
  // Prefer exact time-based range (with strictly positive span) so user's zoomed window
  // does NOT drift when new points append on the right, backfills splice on the left, or series rebuild!
  if (
    saved.time &&
    dataMinTs !== null &&
    dataMaxTs !== null &&
    Number(saved.time.from) < Number(saved.time.to) &&
    Number(saved.time.from) <= dataMaxTs &&
    Number(saved.time.to) >= dataMinTs
  ) {
    try {
      timeScale.setVisibleRange(saved.time)
      return 'restored_time'
    } catch {
      // fall through to logical range
    }
  }
  if (saved.logical && Number.isFinite(saved.logical.from) && Number.isFinite(saved.logical.to) && saved.logical.from <= saved.logical.to) {
    try {
      timeScale.setVisibleLogicalRange(saved.logical)
      return 'restored_logical'
    } catch {
      // fall through to fitContent
    }
  }
  timeScale.fitContent()
  return 'fitted'
}
