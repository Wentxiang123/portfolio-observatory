import assert from 'node:assert/strict'
import test from 'node:test'

import {
  NAV_ITEMS,
  buildHashUrl,
  isValidRoute,
  parseHashRoute,
  parseHashState,
  resolveAnalyticsTab,
  resolveNavRoute,
  resolveRouteTitle,
  resolveSettingsTab,
  resolveTradesTab,
} from '../src/app/router.ts'

test('parseHashRoute accepts valid hashes with optional slash/query and legacy upload alias', () => {
  assert.equal(parseHashRoute(''), 'overview')
  assert.equal(parseHashRoute(null), 'overview')
  assert.equal(parseHashRoute('#settings'), 'settings')
  assert.equal(parseHashRoute('#/trades?page=2'), 'trades')
  assert.equal(parseHashRoute('#upload'), 'upload')
  assert.equal(parseHashRoute('#POSITIONS'), 'positions')
  assert.equal(parseHashRoute('#unknown-route'), 'overview')
})

test('parseHashState, resolveNavRoute, resolveTradesTab and resolveSettingsTab support deep links', () => {
  assert.equal(resolveNavRoute('upload'), 'trades')
  assert.equal(resolveTradesTab('upload', new URLSearchParams()), 'imports')

  const s1 = parseHashState('#trades?tab=imports&batch_id=b_123')
  assert.equal(s1.route, 'trades')
  assert.equal(resolveTradesTab(s1.route, s1.query), 'imports')
  assert.equal(s1.query.get('batch_id'), 'b_123')

  const s2 = parseHashState('#trades?tab=dca')
  assert.equal(resolveTradesTab(s2.route, s2.query), 'dca')

  const s3 = parseHashState('#trades?status=in_transit')
  assert.equal(resolveTradesTab(s3.route, s3.query), 'records')
  assert.equal(s3.query.get('status'), 'in_transit')

  const s4 = parseHashState('#settings?tab=diagnostics')
  assert.equal(resolveSettingsTab(s4.query), 'diagnostics')
  assert.equal(resolveSettingsTab(new URLSearchParams('tab=audit')), 'audit')
  assert.equal(resolveSettingsTab(new URLSearchParams('tab=bogus')), 'general')

  const s5 = parseHashState('#analytics?tab=review&month=2026-11&currency=USD')
  assert.equal(s5.route, 'analytics')
  assert.equal(resolveAnalyticsTab(s5.query), 'review')
  assert.equal(resolveAnalyticsTab(new URLSearchParams('tab=ledger')), 'ledger')
  assert.equal(resolveAnalyticsTab(new URLSearchParams('tab=unknown')), 'insights')
  assert.match(resolveRouteTitle('analytics', s5.query), /区间复盘/)
  assert.match(resolveRouteTitle('analytics', new URLSearchParams('tab=ledger')), /账本复盘/)

  assert.equal(buildHashUrl('trades', { tab: 'imports', batch_id: 'b1', empty: '' }), '#trades?tab=imports&batch_id=b1')
  assert.equal(buildHashUrl('trades'), '#trades')
  assert.match(resolveRouteTitle('upload'), /导入批次/)
  assert.match(resolveRouteTitle('trades', new URLSearchParams('tab=dca')), /定投/)
})

test('isValidRoute, buildHashUrl and resolveRouteTitle cover every nav item and upload alias', () => {
  for (const item of NAV_ITEMS) {
    assert.equal(isValidRoute(item.id), true)
    assert.equal(buildHashUrl(item.id), `#${item.id}`)
    assert.equal(parseHashRoute(buildHashUrl(item.id)), item.id)
    assert.match(resolveRouteTitle(item.id), new RegExp(item.title))
  }
  assert.equal(isValidRoute('upload'), true)
  assert.equal(isValidRoute('__proto__'), false)
})
