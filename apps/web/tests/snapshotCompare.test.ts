import assert from 'node:assert/strict'
import test from 'node:test'
import { subtractExactDecimalStrings } from '../src/holdings.ts'
import {
  compareSnapshotWithLivePositions,
  hasRealAccountId,
} from '../src/features/ingestion/snapshotCompare.ts'

test('subtractExactDecimalStrings preserves decimal precision and never coerces null/empty to 0', () => {
  assert.equal(subtractExactDecimalStrings('100.3', '100.1'), '0.2')
  assert.equal(subtractExactDecimalStrings('1234567890123456.78', '1234567890123456.77'), '0.01')
  assert.equal(subtractExactDecimalStrings('10', '12.50'), '-2.5')
  assert.equal(subtractExactDecimalStrings('100', null), null)
  assert.equal(subtractExactDecimalStrings(null, '100'), null)
  assert.equal(subtractExactDecimalStrings('100', ''), null)
  assert.equal(subtractExactDecimalStrings('', '100'), null)
})

test('hasRealAccountId rejects empty, all, and unassigned accounts', () => {
  assert.equal(hasRealAccountId(null), false)
  assert.equal(hasRealAccountId(''), false)
  assert.equal(hasRealAccountId('all'), false)
  assert.equal(hasRealAccountId('unassigned:USD'), false)
  assert.equal(hasRealAccountId('acc-real-123'), true)
})

test('compareSnapshotWithLivePositions handles exact diff, null live value, cross-currency, and missing live holding', () => {
  // Exact decimal subtraction (no IEEE-754 drift)
  const exact = compareSnapshotWithLivePositions(
    { symbol: 'DEMO', trade_currency: 'USD', quantity: '10.3', gross_amount: '1000.30' },
    [{ symbol: 'DEMO', currency: 'USD', quantity: '10.1', value: '1000.10' }],
  )
  assert.equal(exact.hasLivePosition, true)
  assert.equal(exact.qtyDiff, '0.2')
  assert.equal(exact.valueDiff, '0.2')
  assert.equal(exact.currencyMismatch, false)

  // Live value === null MUST NOT be treated as 0 -> reports 不可比
  const nullVal = compareSnapshotWithLivePositions(
    { symbol: 'DEMO', trade_currency: 'USD', quantity: '10', gross_amount: '1250' },
    [{ symbol: 'DEMO', currency: 'USD', quantity: '10', value: null, market_value: null }],
  )
  assert.equal(nullVal.valueDiff, null)
  assert.equal(nullVal.liveValueDisplay, '—')
  assert.match(nullVal.diffSummary, /市值不可比/)

  // Cross-currency MUST report 不可比 instead of subtracting USD - HKD
  const crossCur = compareSnapshotWithLivePositions(
    { symbol: 'DEMO', trade_currency: 'USD', quantity: '10', gross_amount: '1000' },
    [{ symbol: 'DEMO', currency: 'HKD', quantity: '10', value: '7800' }],
  )
  assert.equal(crossCur.currencyMismatch, true)
  assert.equal(crossCur.valueDiff, null)
  assert.match(crossCur.diffSummary, /异币种/)

  // Missing currency on either side MUST report 市值不可比（缺少币种）
  const missingCur = compareSnapshotWithLivePositions(
    { symbol: 'DEMO', trade_currency: 'USD', quantity: '10', gross_amount: '1000' },
    [{ symbol: 'DEMO', currency: null, quantity: '10', value: '1000' }],
  )
  assert.equal(missingCur.valueDiff, null)
  assert.match(missingCur.diffSummary, /缺少币种/)

  // Absent live position
  const missing = compareSnapshotWithLivePositions(
    { symbol: 'NEW1', trade_currency: 'USD', quantity: '5', gross_amount: '500' },
    [{ symbol: 'OTHER', currency: 'USD', quantity: '1', value: '100' }],
  )
  assert.equal(missing.hasLivePosition, false)
  assert.match(missing.diffSummary, /仅截图存在/)
})
