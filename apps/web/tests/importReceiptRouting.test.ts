import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildAnalyticsReviewUrl,
  parseHashState,
  resolveAnalyticsTab,
  resolveLegacyBatchBjMonths,
  resolveReviewFocusParams,
} from '../src/app/router.ts'

test('resolveReviewFocusParams parses month, currency, and mutually exclusive focus_group_id / focus_batch_id', () => {
  const s1 = parseHashState('#analytics?tab=review&month=2026-11&currency=usd&focus_group_id=grp-123')
  assert.equal(resolveAnalyticsTab(s1.query), 'review')
  assert.deepEqual(resolveReviewFocusParams(s1.query), {
    month: '2026-11',
    currency: 'USD',
    focusGroupId: 'grp-123',
    focusBatchId: null,
  })

  // Legacy batch focus
  const s2 = parseHashState('#analytics?tab=review&month=2026-11&currency=USD&focus_batch_id=bat-456')
  assert.deepEqual(resolveReviewFocusParams(s2.query), {
    month: '2026-11',
    currency: 'USD',
    focusGroupId: null,
    focusBatchId: 'bat-456',
  })

  // Mutual exclusivity: when both appear, focus_group_id wins and focus_batch_id is cleared
  const s3 = parseHashState('#analytics?tab=review&focus_group_id=grp-1&focus_batch_id=bat-2')
  assert.deepEqual(resolveReviewFocusParams(s3.query), {
    month: null,
    currency: null,
    focusGroupId: 'grp-1',
    focusBatchId: null,
  })
})

test('buildAnalyticsReviewUrl builds canonical review hash URLs with mutually exclusive focus keys', () => {
  assert.equal(
    buildAnalyticsReviewUrl({ month: '2026-11', currency: 'usd', focusGroupId: 'g1', focusBatchId: 'b1' }),
    '#analytics?tab=review&month=2026-11&currency=USD&focus_group_id=g1',
  )
  assert.equal(
    buildAnalyticsReviewUrl({ month: '2026-11', currency: 'USD', focusBatchId: 'b1' }),
    '#analytics?tab=review&month=2026-11&currency=USD&focus_batch_id=b1',
  )
  assert.equal(
    buildAnalyticsReviewUrl({ month: '2026-11', currency: 'USD' }),
    '#analytics?tab=review&month=2026-11&currency=USD',
  )
})

test('resolveLegacyBatchBjMonths converts explicit/trusted timezones to Beijing months and rejects naive guesses', () => {
  // UTC month-end 2026-10-31T20:00:00Z is 2026-11-01 04:00+08:00 (Beijing month 2026-11, NOT 2026-10!)
  assert.deepEqual(
    resolveLegacyBatchBjMonths({
      payload: { rows: [{ occurred_at: '2026-10-31T20:00:00Z' }] },
    }),
    { months: ['2026-11'], reliable: true },
  )

  // Naive timestamp without trusted offset MUST be marked unreliable (never slice(0,7)!)
  assert.deepEqual(
    resolveLegacyBatchBjMonths({
      payload: { rows: [{ occurred_at: '2026-11-15 10:00:00' }] },
    }),
    { months: [], reliable: false },
  )

  // Naive timestamp WITH trusted fixed timezone_offset converts cleanly to Beijing month
  assert.deepEqual(
    resolveLegacyBatchBjMonths({
      payload: {
        timezone_offset: '-05:00',
        rows: [{ occurred_at: '2026-11-30 20:00:00' }],
      },
    }),
    { months: ['2026-12'], reliable: true },
  )

  // Cross-month batch returns sorted Beijing months so UI forces explicit month selection
  assert.deepEqual(
    resolveLegacyBatchBjMonths({
      timestamp_rows: [
        { attribution_date: '2026-10-31' },
        { attribution_date: '2026-11-02' },
      ],
    }),
    { months: ['2026-10', '2026-11'], reliable: true },
  )
})
