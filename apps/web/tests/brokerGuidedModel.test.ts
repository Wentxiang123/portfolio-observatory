import assert from 'node:assert/strict'
import test from 'node:test'
import {
  formatCoverageSummary,
  getBrokerTaskGuide,
  summarizeMultiMonthPreview,
  type AccountCoverageData,
  type MultiMonthPreviewData,
} from '../src/features/ingestion/brokerGuidedModel.ts'

test('getBrokerTaskGuide returns first-class side-by-side guidance for IBKR and moomoo', () => {
  const ibkr = getBrokerTaskGuide('ibkr', 'monthly_ledger')
  assert.equal(ibkr.platformHint, 'IBKR')
  assert.equal(ibkr.recommendedMode, 'ledger')
  assert.match(ibkr.recommendedFile, /Activity Statement CSV/)

  const moomoo = getBrokerTaskGuide('moomoo', 'monthly_ledger')
  assert.equal(moomoo.platformHint, 'moomoo')
  assert.equal(moomoo.recommendedMode, 'ledger')
  assert.match(moomoo.recommendedFile, /英文月结单 PDF/)
  assert.match(moomoo.caution, /Currency Exchange/)
})

test('formatCoverageSummary reports continuous range and exposes intermediate gaps honestly', () => {
  const covWithGap: AccountCoverageData = {
    account_id: 'a1',
    account_name: 'IBKR USD',
    platform: 'ibkr',
    currency: 'USD',
    latest_verifiable_opening: '2026-10-01',
    statement_verified_until: '2026-10-31',
    has_gaps: true,
    verified_ranges: [
      { from: '2026-10-01', to: '2026-10-31' },
      { from: '2026-12-01', to: '2026-12-31' },
    ],
    gaps: [{ from: '2026-11-01', to: '2026-11-30', days: 30 }],
    record_only_ranges: [],
    unverified_ledger_groups: 0,
    current_month_status: 'pending_month_end',
    current_month_note: '当月正式月结单未出，待次月初补齐。',
  }
  const msg = formatCoverageSummary(covWithGap)
  assert.match(msg, /2026-10-01 至 2026-10-31/)
  assert.match(msg, /2026-11-01 ~ 2026-11-30/)
  assert.match(msg, /不可按最晚月份冒充连续完整/)
})

test('summarizeMultiMonthPreview distinguishes verified chain, draft chain, and broken/gapped chain', () => {
  const base: MultiMonthPreviewData = {
    account_id: 'a1',
    account_name: 'IBKR USD',
    currency: 'USD',
    chain_continuous: true,
    all_months_verified: true,
    continuous_verified: true,
    range_from: '2026-10-01',
    range_to: '2026-12-31',
    ordered_items: [
      {
        order_index: 1,
        source_id: 's1',
        filename: 'oct.csv',
        status: 'committed',
        latest_version_no: 1,
        active_commit_group_id: 'g1',
        verdict: 'pass',
        statement_from: '2026-10-01',
        statement_to: '2026-10-31',
        statement_type: 'monthly_statement',
        cash_reconciled: true,
        positions_reconciled: true,
        month_verified: true,
        opening_cash: '4000',
        closing_cash: '5000',
        has_explicit_opening_positions: true,
        has_closing_positions: true,
        can_verify_independently: true,
        issues: [],
      },
    ],
    transitions: [],
    duplicate_periods: [],
    missing_gaps: [],
    issues: [],
  }
  const ok = summarizeMultiMonthPreview(base)
  assert.equal(ok.tone, 'green')
  assert.match(ok.badge, /已核对入账/)

  const draftChain = summarizeMultiMonthPreview({
    ...base,
    chain_continuous: true,
    all_months_verified: false,
    continuous_verified: false,
  })
  assert.equal(draftChain.tone, 'neutral')
  assert.match(draftChain.badge, /草稿跨月衔接正常/)

  const broken = summarizeMultiMonthPreview({
    ...base,
    chain_continuous: false,
    all_months_verified: false,
    continuous_verified: false,
    missing_gaps: [{ from: '2026-11-01', to: '2026-11-30', days: 30, between_sources: ['s1', 's3'] }],
    issues: [{ code: 'missing_month_gap', message: '缺 11 月' }],
  })
  assert.equal(broken.tone, 'warn')
  assert.match(broken.headline, /1 处中间缺月/)
})
