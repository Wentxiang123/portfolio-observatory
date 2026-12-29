import assert from 'node:assert/strict'
import test from 'node:test'
import {
  clampTrialRangeToReviewPeriod,
  extractJobSymbolReports,
  formatBackfillConflictMessage,
  formatMappingStatusLabel,
  formatPriceCoverageStatus,
  formatStatementPeriodStatus,
} from '../src/features/review/dataHealthModel.ts'

test('clampTrialRangeToReviewPeriod clamps historical month range and never expands to later yesterday_bj', () => {
  const clamped = clampTrialRangeToReviewPeriod(
    '2026-11-02',
    '2026-12-28',
    '2026-11-01',
    '2026-11-30',
    '2026-12-28',
  )
  assert.deepEqual(clamped, { from: '2026-11-02', to: '2026-11-30' })

  const currentMonth = clampTrialRangeToReviewPeriod(
    '2026-12-01',
    '2026-12-29',
    '2026-12-01',
    '2026-12-29',
    '2026-12-28',
  )
  assert.deepEqual(currentMonth, { from: '2026-12-01', to: '2026-12-28' })
})

test('dataHealthModel displays honest statement period status without fabricating dates', () => {
  assert.match(formatStatementPeriodStatus('unknown', null), /未知/)
  assert.equal(formatStatementPeriodStatus('verified', '2026-11-30'), '已核对至 2026-11-30')
  assert.equal(formatStatementPeriodStatus('partial', '2026-11-15'), '部分核对至 2026-11-15')
  assert.match(formatStatementPeriodStatus('manual_only', null), /快照/)
})

test('dataHealthModel distinguishes empty, liquidated, partial, complete, and unknown price coverage', () => {
  assert.match(formatPriceCoverageStatus('empty', 0, 0), /空户/)
  assert.match(formatPriceCoverageStatus('liquidated', 0, 0), /清仓/)
  assert.match(formatPriceCoverageStatus('partial', 1, 2), /1\/2/)
  assert.match(formatPriceCoverageStatus('complete', 5, 5), /5\/5/)
  assert.match(formatPriceCoverageStatus('unknown', 0, 0), /待核/)
})

test('dataHealthModel ensures 409 backfill conflict messages always prompt re-trial', () => {
  assert.match(formatBackfillConflictMessage('目标证据已变更'), /重新试算/)
  assert.equal(formatBackfillConflictMessage('标的映射已变更，请重新试算'), '标的映射已变更，请重新试算')
  assert.match(formatBackfillConflictMessage(''), /重新试算/)
})

test('dataHealthModel extracts per-symbol job reports cleanly', () => {
  const reports = extractJobSymbolReports({
    symbol_reports: [
      { symbol: 'GOODSYM', market: 'US', provider_symbol: 'GOODSYM', mapping_status: 'default', status: 'ok', bars_fetched: 2, error: '' },
      { symbol: 'BADSYM', market: 'US', provider_symbol: 'BADSYM', mapping_status: 'default', status: 'upstream_failed', bars_fetched: 0, error: 'timeout' },
    ],
  })
  assert.equal(reports.length, 2)
  assert.equal(reports[0].symbol, 'GOODSYM')
  assert.equal(reports[1].status, 'upstream_failed')
  assert.equal(formatMappingStatusLabel('confirmed'), '已确认映射')
  assert.equal(formatMappingStatusLabel('missing'), '未映射待核')
})
