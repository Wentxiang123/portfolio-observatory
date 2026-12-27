import assert from 'node:assert/strict'
import test from 'node:test'
import {
  computeBackfillPostVerifyDiff,
  defaultBackfillRange,
  describeRiskMetricsDisplay,
  formatEvidenceCode,
  formatPerformanceUnavailableReason,
} from '../src/analyticsReviewModel.ts'
import type { components } from '../src/api/generated/schema.d.ts'

type RiskMetricsSummary = components['schemas']['RiskMetricsSummary']
type CoverageResponse = components['schemas']['CoverageResponse']

const fmtPct = (val: string | null | undefined, signed = true) => {
  if (val == null || val === '') return '—'
  const n = Number(val) * 100
  return `${signed && n > 0 ? '+' : ''}${n.toFixed(2)}%`
}

test('B2.1 never displays 0/20 for incomplete_or_unreconciled_range and offers blocking dates action', () => {
  const risk: RiskMetricsSummary = {
    available: false,
    reason_code: 'incomplete_or_unreconciled_range',
    sample_size: 0,
    min_required_samples: 20,
    frequency: 'daily',
    annualization_factor: 252,
    risk_free_rate: '0',
  }
  const res = describeRiskMetricsDisplay(risk, fmtPct)
  assert.equal(res.available, false)
  assert.ok(!res.headline.includes('0/20'))
  assert.ok(!res.detail.includes('0/20'))
  assert.ok(res.detail.includes('区间不完整或未对平'))
  assert.equal(res.showBlockingDatesAction, true)
})

test('B2.1 displays API sample X/Y and suggests expanding range only for insufficient_sample_size', () => {
  const risk: RiskMetricsSummary = {
    available: false,
    reason_code: 'insufficient_sample_size',
    sample_size: 9,
    min_required_samples: 20,
    frequency: 'daily',
    annualization_factor: 252,
    risk_free_rate: '0',
  }
  const res = describeRiskMetricsDisplay(risk, fmtPct)
  assert.equal(res.headline, '有效样本 9/20 天')
  assert.ok(res.detail.includes('9/20'))
  assert.ok(res.detail.includes('扩大区间'))
  assert.equal(res.showBlockingDatesAction, false)
})

test('B2.1 displays actual reason for broken_chain or unknown without default 0/20', () => {
  const broken: RiskMetricsSummary = {
    available: false,
    reason_code: 'broken_chain',
    sample_size: 0,
    min_required_samples: 20,
    frequency: 'daily',
    annualization_factor: 252,
    risk_free_rate: '0',
  }
  const res = describeRiskMetricsDisplay(broken, fmtPct)
  assert.equal(res.headline, '暂不可用')
  assert.ok(res.detail.includes('断链'))
  assert.ok(!res.detail.includes('0/20'))

  const unknown: RiskMetricsSummary = {
    ...broken,
    reason_code: 'some_unmapped_reason',
  }
  const resUnknown = describeRiskMetricsDisplay(unknown, fmtPct)
  assert.equal(resUnknown.headline, '暂不可用')
  assert.equal(resUnknown.detail, '暂不可用')
  assert.ok(!resUnknown.detail.includes('0/20'))
})

test('B2.1 reuses consistent performance unavailable copy for TWR/MWR/Drawdown', () => {
  assert.ok(formatPerformanceUnavailableReason('incomplete_or_unreconciled_range').includes('区间不完整或未对平'))
  assert.ok(formatPerformanceUnavailableReason('non_positive_denominator').includes('零或负分母'))
  assert.equal(formatPerformanceUnavailableReason(null), '暂不可用')
})

test('B2.2 & B2.3 defaults backfill end date to yesterday_bj when range includes today', () => {
  const res = defaultBackfillRange({
    rangeFrom: '2026-12-01',
    rangeTo: '2026-12-27',
    todayBj: '2026-12-27',
  })
  assert.deepEqual(res, { from: '2026-12-01', to: '2026-12-26', hasValidRange: true })

  const singleToday = defaultBackfillRange({
    rangeFrom: '2026-12-27',
    rangeTo: '2026-12-27',
    todayBj: '2026-12-27',
  })
  assert.equal(singleToday.hasValidRange, false)
})

test('B2.2 formats dynamic market evidence codes cleanly', () => {
  assert.equal(formatEvidenceCode('market_intraday:US'), 'US 盘中交易时段')
  assert.ok(formatEvidenceCode('fund_nav_pending_publish').includes('基金净值待发布'))
  assert.equal(formatEvidenceCode('market_closed:HK'), 'HK 今日休市')
})

test('B2.3 computes post-backfill snapshot verification diff cleanly', () => {
  const before = {
    scopeKey: '2026-12-01..2026-12-27|USD',
    snapshotId: 'snap_old',
    expectedDays: 27,
    coveredDays: 9,
    missingDates: ['2026-12-01', '2026-12-02', '2026-12-27'],
    estimatedDates: ['2026-12-10'],
    staleDates: ['2026-12-10'],
    reconciled: false,
  }
  const afterCoverage = {
    snapshot_id: 'snap_new',
    quality: { estimated: true, stale: false, reconciled: false },
    data: {
      missing_dates: ['2026-12-27'],
      estimated_dates: ['2026-12-10'],
      stale_dates: [],
    },
  } as unknown as CoverageResponse

  const diff = computeBackfillPostVerifyDiff(before, afterCoverage)
  assert.deepEqual(diff.recoveredDates, ['2026-12-01', '2026-12-02'])
  assert.deepEqual(diff.remainingMissingDates, ['2026-12-27'])
  assert.deepEqual(diff.staleDates, [])
  assert.equal(diff.reconciledAfter, false)
})
