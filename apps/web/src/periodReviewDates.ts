export type ReviewGranularity = 'week' | 'month' | 'quarter' | 'year' | 'custom'

export const MONTH_RE = /^\d{4}-\d{2}$/
export const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}$/
export const MIN_ANALYTICS_DATE = '2015-01-01'
export const MAX_RANGE_DAYS = 366

export type PeriodBounds = {
  from: string
  to: string
  days: string[]
  rawFrom: string
  rawTo: string
  clampedToToday: boolean
  isSingleDay: boolean
  invalidReason: string | null
  canGoNext: boolean
}

export type AvailableDateSegment = {
  from: string
  to: string
  days: number
}

export function formatUtcDate(d: Date): string {
  return `${String(d.getUTCFullYear()).padStart(4, '0')}-${String(d.getUTCMonth() + 1).padStart(2, '0')}-${String(d.getUTCDate()).padStart(2, '0')}`
}

export function parseIsoDateStrict(iso: string): Date | null {
  if (!ISO_DATE_RE.test(iso)) return null
  const [y, m, d] = iso.split('-').map(Number)
  if (!Number.isFinite(y) || !Number.isFinite(m) || !Number.isFinite(d)) return null
  const dt = new Date(Date.UTC(y, m - 1, d))
  return formatUtcDate(dt) === iso ? dt : null
}

export function addDays(iso: string, delta: number): string {
  const dt = parseIsoDateStrict(iso) ?? new Date(Date.UTC(2026, 0, 1))
  dt.setUTCDate(dt.getUTCDate() + delta)
  return formatUtcDate(dt)
}

export function diffDaysInclusive(fromIso: string, toIso: string): number {
  const start = parseIsoDateStrict(fromIso)
  const end = parseIsoDateStrict(toIso)
  if (!start || !end) return 0
  return Math.floor((end.getTime() - start.getTime()) / 86_400_000) + 1
}

export function buildDayList(fromStr: string, toStr: string): string[] {
  const start = parseIsoDateStrict(fromStr)
  const end = parseIsoDateStrict(toStr)
  if (!start || !end || start > end) return []
  const days: string[] = []
  const cur = new Date(start.getTime())
  let guard = 0
  while (cur <= end && guard < MAX_RANGE_DAYS) {
    days.push(formatUtcDate(cur))
    cur.setUTCDate(cur.getUTCDate() + 1)
    guard += 1
  }
  return days
}

export function monthBounds(monthStr: string): { from: string; to: string; days: string[] } {
  const [yRaw, mRaw] = monthStr.split('-').map(Number)
  const y = Number.isFinite(yRaw) && yRaw >= 2015 ? yRaw : 2026
  const m = Number.isFinite(mRaw) && mRaw >= 1 && mRaw <= 12 ? mRaw : 1
  const lastDay = new Date(Date.UTC(y, m, 0)).getUTCDate()
  const prefix = `${String(y).padStart(4, '0')}-${String(m).padStart(2, '0')}`
  const from = `${prefix}-01`
  const to = `${prefix}-${String(lastDay).padStart(2, '0')}`
  return { from, to, days: buildDayList(from, to) }
}

export function shiftMonth(monthStr: string, delta: number): string {
  const [yRaw, mRaw] = monthStr.split('-').map(Number)
  const base = new Date(Date.UTC(yRaw || 2026, (mRaw || 1) - 1 + delta, 1))
  const y = base.getUTCFullYear()
  const m = base.getUTCMonth() + 1
  if (y < 2015) return '2015-01'
  return `${String(y).padStart(4, '0')}-${String(m).padStart(2, '0')}`
}

/**
 * Returns the Monday (YYYY-MM-DD) of the ISO natural week (Mon..Sun) containing `isoDate`.
 */
export function weekStartMonday(isoDate: string): string {
  const dt = parseIsoDateStrict(isoDate) ?? new Date(Date.UTC(2026, 0, 1))
  const dow = dt.getUTCDay() // 0 = Sun, 1 = Mon, ..., 6 = Sat
  const diffToMonday = dow === 0 ? -6 : 1 - dow
  dt.setUTCDate(dt.getUTCDate() + diffToMonday)
  return formatUtcDate(dt)
}

export function shiftWeek(weekAnchorIso: string, deltaWeeks: number, todayBj: string): string {
  const monday = weekStartMonday(weekAnchorIso)
  const shifted = addDays(monday, deltaWeeks * 7)
  if (shifted < MIN_ANALYTICS_DATE) return MIN_ANALYTICS_DATE
  const currentWeekMonday = weekStartMonday(todayBj)
  if (shifted > currentWeekMonday) return currentWeekMonday
  return shifted
}

/**
 * Chooses a natural week (Monday) that connects reasonably with `monthStr`:
 * - If `monthStr` is the current (or future) month, returns the current week's Monday.
 * - For a completed past month, returns the Monday of the last full Mon..Sun week inside `monthStr`
 *   so switching from a complete month to week stays within that month.
 */
export function defaultWeekForMonth(monthStr: string, todayBj: string): string {
  const safeToday = parseIsoDateStrict(todayBj) ? todayBj : '2026-01-01'
  const todayMonth = safeToday.slice(0, 7)
  if (!MONTH_RE.test(monthStr) || monthStr >= todayMonth) {
    return weekStartMonday(safeToday)
  }
  const mb = monthBounds(monthStr)
  const endDt = parseIsoDateStrict(mb.to)
  if (!endDt) return weekStartMonday(safeToday)
  const endDow = endDt.getUTCDay() // 0 = Sun -> 0 days back; 1 = Mon -> 1 day back to Sun
  const lastSunday = addDays(mb.to, -endDow)
  const monday = addDays(lastSunday, -6)
  return monday < MIN_ANALYTICS_DATE ? MIN_ANALYTICS_DATE : monday
}

/**
 * Maps a natural week (Monday) back to its primary YYYY-MM (Thursday's month, i.e. >=4 days).
 */
export function primaryMonthForWeek(weekAnchorIso: string): string {
  const monday = weekStartMonday(weekAnchorIso)
  const thursday = addDays(monday, 3)
  return thursday < MIN_ANALYTICS_DATE ? '2015-01' : thursday.slice(0, 7)
}

export function resolvePeriodBounds(params: {
  granularity: ReviewGranularity
  monthStr: string
  weekAnchor: string
  todayBj: string
  customFrom: string
  customTo: string
}): PeriodBounds {
  const safeToday = parseIsoDateStrict(params.todayBj) ? params.todayBj : '2026-01-01'
  const { granularity, monthStr, weekAnchor, customFrom, customTo } = params

  if (granularity === 'custom') {
    const startDt = parseIsoDateStrict(customFrom)
    const endDt = parseIsoDateStrict(customTo)
    if (!startDt || !endDt) {
      return {
        from: customFrom,
        to: customTo,
        days: [],
        rawFrom: customFrom,
        rawTo: customTo,
        clampedToToday: false,
        isSingleDay: false,
        invalidReason: '请选择有效的起止日期（YYYY-MM-DD）。',
        canGoNext: false,
      }
    }
    if (customFrom > customTo) {
      return {
        from: customFrom,
        to: customTo,
        days: [],
        rawFrom: customFrom,
        rawTo: customTo,
        clampedToToday: false,
        isSingleDay: false,
        invalidReason: '开始日期不能晚于结束日期。',
        canGoNext: false,
      }
    }
    if (customFrom < MIN_ANALYTICS_DATE) {
      return {
        from: customFrom,
        to: customTo,
        days: [],
        rawFrom: customFrom,
        rawTo: customTo,
        clampedToToday: false,
        isSingleDay: false,
        invalidReason: `开始日期早于支持范围（${MIN_ANALYTICS_DATE}）。`,
        canGoNext: false,
      }
    }
    if (customTo > safeToday) {
      return {
        from: customFrom,
        to: customTo,
        days: [],
        rawFrom: customFrom,
        rawTo: customTo,
        clampedToToday: false,
        isSingleDay: false,
        invalidReason: `结束日期不能晚于当前北京日期（${safeToday}），不可将未来日期计入缺口或回填。`,
        canGoNext: false,
      }
    }
    const span = diffDaysInclusive(customFrom, customTo)
    if (span > MAX_RANGE_DAYS) {
      return {
        from: customFrom,
        to: customTo,
        days: [],
        rawFrom: customFrom,
        rawTo: customTo,
        clampedToToday: false,
        isSingleDay: false,
        invalidReason: `自定义区间跨度不能超过 ${MAX_RANGE_DAYS} 天。`,
        canGoNext: false,
      }
    }
    const days = buildDayList(customFrom, customTo)
    return {
      from: customFrom,
      to: customTo,
      days,
      rawFrom: customFrom,
      rawTo: customTo,
      clampedToToday: false,
      isSingleDay: days.length === 1,
      invalidReason: null,
      canGoNext: false,
    }
  }

  let rawFrom: string
  let rawTo: string
  let nextPeriodStart: string

  if (granularity === 'week') {
    const baseAnchor = parseIsoDateStrict(weekAnchor)
      ? weekAnchor
      : defaultWeekForMonth(monthStr, safeToday)
    let monday = weekStartMonday(baseAnchor)
    if (monday > safeToday) {
      monday = weekStartMonday(safeToday)
    }
    rawFrom = monday < MIN_ANALYTICS_DATE ? MIN_ANALYTICS_DATE : monday
    rawTo = addDays(monday, 6)
    nextPeriodStart = addDays(monday, 7)
  } else {
    const clampedMonth =
      MONTH_RE.test(monthStr) && `${monthStr}-01` <= safeToday
        ? monthStr
        : safeToday.slice(0, 7)
    const [yRaw, mRaw] = clampedMonth.split('-').map(Number)
    const y = Number.isFinite(yRaw) && yRaw >= 2015 ? yRaw : Number(safeToday.slice(0, 4))
    const m = Number.isFinite(mRaw) && mRaw >= 1 && mRaw <= 12 ? mRaw : Number(safeToday.slice(5, 7))

    if (granularity === 'month') {
      const mb = monthBounds(clampedMonth)
      rawFrom = mb.from
      rawTo = mb.to
      nextPeriodStart = `${shiftMonth(clampedMonth, 1)}-01`
    } else if (granularity === 'quarter') {
      const qStartM = Math.floor((m - 1) / 3) * 3 + 1
      const qEndM = qStartM + 2
      const lastDay = new Date(Date.UTC(y, qEndM, 0)).getUTCDate()
      rawFrom = `${String(y).padStart(4, '0')}-${String(qStartM).padStart(2, '0')}-01`
      rawTo = `${String(y).padStart(4, '0')}-${String(qEndM).padStart(2, '0')}-${String(lastDay).padStart(2, '0')}`
      nextPeriodStart = `${shiftMonth(`${String(y).padStart(4, '0')}-${String(qStartM).padStart(2, '0')}`, 3)}-01`
    } else {
      rawFrom = `${String(y).padStart(4, '0')}-01-01`
      rawTo = `${String(y).padStart(4, '0')}-12-31`
      nextPeriodStart = `${String(y + 1).padStart(4, '0')}-01-01`
    }
  }

  const clampedToToday = rawTo > safeToday
  const to = clampedToToday ? safeToday : rawTo
  const from = rawFrom > to ? to : rawFrom
  const days = buildDayList(from, to)

  return {
    from,
    to,
    days,
    rawFrom,
    rawTo,
    clampedToToday,
    isSingleDay: days.length === 1,
    invalidReason: null,
    canGoNext: nextPeriodStart <= safeToday,
  }
}

/**
 * Computes maximal contiguous runs of clean, reconciled, non-stale, non-estimated dates.
 * Excludes any date present in missingDates, staleDates, estimatedDates, or gapDates
 * (which also covers cash_conflict, settlement_not_allowed, daily_reconciliation_mismatch,
 * opening_closing_mismatch, missing_daily_totals, etc.).
 */
export function computeAvailableContiguousSegments(params: {
  days: string[]
  missingDates: readonly string[]
  staleDates: readonly string[]
  estimatedDates: readonly string[]
  gapDates: readonly string[]
  missingLedgerVersion?: boolean
}): AvailableDateSegment[] {
  if (params.missingLedgerVersion || params.days.length === 0) return []
  const excluded = new Set<string>([
    ...params.missingDates,
    ...params.staleDates,
    ...params.estimatedDates,
    ...params.gapDates,
  ])
  const segments: AvailableDateSegment[] = []
  let runStart: string | null = null
  let runEnd: string | null = null
  let runLen = 0

  for (const iso of params.days) {
    if (excluded.has(iso)) {
      if (runStart && runEnd && runLen > 0) {
        segments.push({ from: runStart, to: runEnd, days: runLen })
      }
      runStart = null
      runEnd = null
      runLen = 0
    } else {
      if (!runStart) runStart = iso
      runEnd = iso
      runLen += 1
    }
  }
  if (runStart && runEnd && runLen > 0) {
    segments.push({ from: runStart, to: runEnd, days: runLen })
  }
  return segments
}
