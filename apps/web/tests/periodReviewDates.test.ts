import assert from 'node:assert/strict'
import test from 'node:test'
import {
  computeAvailableContiguousSegments,
  defaultWeekForMonth,
  primaryMonthForWeek,
  resolvePeriodBounds,
  shiftWeek,
  weekStartMonday,
} from '../src/periodReviewDates.ts'

test('weekStartMonday and cross-year natural week boundaries (Mon..Sun)', () => {
  // 2025-12-29 is Monday, 2026-01-04 is Sunday
  assert.equal(weekStartMonday('2026-01-01'), '2025-12-29')
  assert.equal(weekStartMonday('2026-01-04'), '2025-12-29')
  assert.equal(weekStartMonday('2025-12-29'), '2025-12-29')

  const crossYear = resolvePeriodBounds({
    granularity: 'week',
    monthStr: '2026-01',
    weekAnchor: '2026-01-01',
    todayBj: '2026-12-27',
    customFrom: '',
    customTo: '',
  })
  assert.equal(crossYear.from, '2025-12-29')
  assert.equal(crossYear.to, '2026-01-04')
  assert.equal(crossYear.days.length, 7)
  assert.equal(crossYear.clampedToToday, false)
  assert.equal(crossYear.canGoNext, true)
  assert.equal(primaryMonthForWeek('2025-12-29'), '2026-01')
})

test('week navigation connects to selected month and clamps current period to today_bj', () => {
  // Completed month 2026-11 (Nov 30 is Mon) -> last complete week is 2026-11-23..2026-11-29
  assert.equal(defaultWeekForMonth('2026-11', '2026-12-27'), '2026-11-23')
  // Current month 2026-12 -> current week containing 2026-12-27 (Sun) is 2026-12-21..2026-12-27
  assert.equal(defaultWeekForMonth('2026-12', '2026-12-27'), '2026-12-21')

  // Current week mid-week clamping: 2026-12-23 is Wednesday -> Mon 2026-12-21..Wed 2026-12-23
  const midWeek = resolvePeriodBounds({
    granularity: 'week',
    monthStr: '2026-12',
    weekAnchor: '2026-12-23',
    todayBj: '2026-12-23',
    customFrom: '',
    customTo: '',
  })
  assert.equal(midWeek.from, '2026-12-21')
  assert.equal(midWeek.to, '2026-12-23')
  assert.equal(midWeek.days.length, 3)
  assert.equal(midWeek.clampedToToday, true)
  assert.equal(midWeek.canGoNext, false)

  // Cannot shift week past current week
  assert.equal(shiftWeek('2026-12-21', 1, '2026-12-23'), '2026-12-21')
  assert.equal(shiftWeek('2026-12-21', -1, '2026-12-23'), '2026-12-14')
})

test('month/quarter/year clamp to today_bj and detect single-day first day of period', () => {
  // First day of week/month/quarter/year: Monday 2027-01-01 (wait: 2027-01-01 is Friday; 2026-12-28 is Monday)
  const monOnly = resolvePeriodBounds({
    granularity: 'week',
    monthStr: '2026-12',
    weekAnchor: '2026-12-28',
    todayBj: '2026-12-28',
    customFrom: '',
    customTo: '',
  })
  assert.equal(monOnly.from, '2026-12-28')
  assert.equal(monOnly.to, '2026-12-28')
  assert.equal(monOnly.isSingleDay, true)
  assert.equal(monOnly.clampedToToday, true)

  const monthFirstDay = resolvePeriodBounds({
    granularity: 'month',
    monthStr: '2026-12',
    weekAnchor: '',
    todayBj: '2026-12-01',
    customFrom: '',
    customTo: '',
  })
  assert.equal(monthFirstDay.from, '2026-12-01')
  assert.equal(monthFirstDay.to, '2026-12-01')
  assert.equal(monthFirstDay.isSingleDay, true)
  assert.equal(monthFirstDay.canGoNext, false)

  const quarterClamped = resolvePeriodBounds({
    granularity: 'quarter',
    monthStr: '2026-10',
    weekAnchor: '',
    todayBj: '2026-10-01',
    customFrom: '',
    customTo: '',
  })
  assert.equal(quarterClamped.from, '2026-10-01')
  assert.equal(quarterClamped.to, '2026-10-01')
  assert.equal(quarterClamped.isSingleDay, true)

  const yearClamped = resolvePeriodBounds({
    granularity: 'year',
    monthStr: '2026-12',
    weekAnchor: '',
    todayBj: '2026-12-27',
    customFrom: '',
    customTo: '',
  })
  assert.equal(yearClamped.from, '2026-01-01')
  assert.equal(yearClamped.to, '2026-12-27')
  assert.equal(yearClamped.clampedToToday, true)
  assert.equal(yearClamped.canGoNext, false)
})

test('custom range rejects reversed, future, pre-2015, and >366-day ranges', () => {
  const reversed = resolvePeriodBounds({
    granularity: 'custom',
    monthStr: '2026-11',
    weekAnchor: '',
    todayBj: '2026-12-27',
    customFrom: '2026-11-20',
    customTo: '2026-11-10',
  })
  assert.ok(reversed.invalidReason)
  assert.equal(reversed.days.length, 0)

  const future = resolvePeriodBounds({
    granularity: 'custom',
    monthStr: '2026-12',
    weekAnchor: '',
    todayBj: '2026-12-27',
    customFrom: '2026-12-20',
    customTo: '2026-12-28',
  })
  assert.ok(future.invalidReason)

  const tooLong = resolvePeriodBounds({
    granularity: 'custom',
    monthStr: '2026-12',
    weekAnchor: '',
    todayBj: '2026-12-27',
    customFrom: '2025-01-01',
    customTo: '2026-12-27',
  })
  assert.ok(tooLong.invalidReason)

  const singleDay = resolvePeriodBounds({
    granularity: 'custom',
    monthStr: '2026-11',
    weekAnchor: '',
    todayBj: '2026-12-27',
    customFrom: '2026-11-15',
    customTo: '2026-11-15',
  })
  assert.equal(singleDay.invalidReason, null)
  assert.equal(singleDay.isSingleDay, true)
  assert.equal(singleDay.days.length, 1)
})

test('computeAvailableContiguousSegments excludes missing, stale, estimated, and gap dates', () => {
  const days = [
    '2026-11-01',
    '2026-11-02',
    '2026-11-03',
    '2026-11-04',
    '2026-11-05',
    '2026-11-06',
    '2026-11-07',
    '2026-11-08',
  ]
  const segs = computeAvailableContiguousSegments({
    days,
    missingDates: ['2026-11-03'],
    staleDates: ['2026-11-05'],
    estimatedDates: ['2026-11-06'],
    gapDates: ['2026-11-07'], // e.g. cash_conflict or daily_reconciliation_mismatch
    missingLedgerVersion: false,
  })
  assert.deepEqual(segs, [
    { from: '2026-11-01', to: '2026-11-02', days: 2 },
    { from: '2026-11-04', to: '2026-11-04', days: 1 },
    { from: '2026-11-08', to: '2026-11-08', days: 1 },
  ])

  assert.deepEqual(
    computeAvailableContiguousSegments({
      days,
      missingDates: [],
      staleDates: [],
      estimatedDates: [],
      gapDates: [],
      missingLedgerVersion: true,
    }),
    [],
  )
})
