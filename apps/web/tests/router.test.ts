import assert from 'node:assert/strict'
import test from 'node:test'

import {
  NAV_ITEMS,
  buildHashUrl,
  isValidRoute,
  parseHashRoute,
  resolveRouteTitle,
} from '../src/app/router.ts'

test('parseHashRoute accepts valid hashes with optional slash/query and falls back to overview', () => {
  assert.equal(parseHashRoute(''), 'overview')
  assert.equal(parseHashRoute(null), 'overview')
  assert.equal(parseHashRoute('#settings'), 'settings')
  assert.equal(parseHashRoute('#/trades?page=2'), 'trades')
  assert.equal(parseHashRoute('#POSITIONS'), 'positions')
  assert.equal(parseHashRoute('#unknown-route'), 'overview')
})

test('isValidRoute, buildHashUrl and resolveRouteTitle cover every nav item', () => {
  for (const item of NAV_ITEMS) {
    assert.equal(isValidRoute(item.id), true)
    assert.equal(buildHashUrl(item.id), `#${item.id}`)
    assert.equal(parseHashRoute(buildHashUrl(item.id)), item.id)
    assert.match(resolveRouteTitle(item.id), new RegExp(item.title))
  }
  assert.equal(isValidRoute('__proto__'), false)
})
