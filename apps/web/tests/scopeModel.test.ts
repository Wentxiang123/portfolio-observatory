import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildScopeQueryParams,
  canWriteWholePortfolioBackfill,
  classifyAccountMarket,
  describeWriteBackGuard,
  formatLightMergeBanner,
  isUsEquityUsdEligible,
  serializeScopeKey,
  type SelectedAnalyticsScope,
} from '../src/features/analytics/scopeModel.ts'

test('classifyAccountMarket never infers US equity from USD or fund from CNY', () => {
  assert.equal(classifyAccountMarket('ibkr'), 'us_equity')
  assert.equal(classifyAccountMarket('moomoo'), 'us_equity')
  assert.equal(classifyAccountMarket('okx'), 'crypto_spot')
  assert.equal(classifyAccountMarket('支付宝'), 'fund_watch')
  // Generic custom platform with no market evidence stays 'all' (NEVER guessed from currency!)
  assert.equal(classifyAccountMarket('custom_bank'), 'all')
  assert.equal(isUsEquityUsdEligible({ platform: 'custom_bank', currency: 'USD' }), false)
  assert.equal(isUsEquityUsdEligible({ platform: 'ibkr', currency: 'USD' }), true)
  assert.equal(isUsEquityUsdEligible({ platform: 'ibkr', currency: 'HKD' }), false)
})

test('write-back guard blocks whole-portfolio backfill in single-account and US light-merge scopes', () => {
  const single: SelectedAnalyticsScope = {
    marketView: 'us_equity',
    scopeKind: 'account',
    accountId: 'acct-1',
    label: 'IBKR USD',
  }
  assert.equal(canWriteWholePortfolioBackfill(single), false)
  assert.match(describeWriteBackGuard(single) ?? '', /单账户只读视图/)
  assert.deepEqual(buildScopeQueryParams(single), { scope_kind: 'account', account_id: 'acct-1' })
  assert.equal(serializeScopeKey(single), 'us_equity:account:acct-1')

  const merge: SelectedAnalyticsScope = {
    marketView: 'us_equity',
    scopeKind: 'us_equity_usd',
    accountId: null,
    label: '美股（全部 · USD）',
  }
  assert.equal(canWriteWholePortfolioBackfill(merge), false)
  assert.deepEqual(buildScopeQueryParams(merge), { scope_kind: 'us_equity_usd' })

  const whole: SelectedAnalyticsScope = {
    marketView: 'all',
    scopeKind: 'portfolio',
    accountId: null,
    label: '全组合',
  }
  assert.equal(canWriteWholePortfolioBackfill(whole), true)
  assert.equal(describeWriteBackGuard(whole), null)
  assert.deepEqual(buildScopeQueryParams(whole), {})
})

test('formatLightMergeBanner distinguishes suspected transfers, partial coverage, and full verified merge', () => {
  const paused = formatLightMergeBanner({
    verifiedCount: 2,
    pendingAccounts: [],
    suspectedTransfersCount: 1,
    mergeMetricsPaused: true,
  })
  assert.equal(paused.tone, 'warn')
  assert.match(paused.title, /疑似未确认内部划转/)

  const partial = formatLightMergeBanner({
    verifiedCount: 1,
    pendingAccounts: [{ account_name: 'moomoo USD', reason: '缺当月月结单' }],
    suspectedTransfersCount: 0,
    mergeMetricsPaused: false,
  })
  assert.equal(partial.tone, 'warn')
  assert.match(partial.detail, /绝不冒充美股全貌/)

  const full = formatLightMergeBanner({
    verifiedCount: 2,
    pendingAccounts: [],
    suspectedTransfersCount: 0,
    mergeMetricsPaused: false,
  })
  assert.equal(full.tone, 'green')
  assert.match(full.title, /共 2 户/)
})
