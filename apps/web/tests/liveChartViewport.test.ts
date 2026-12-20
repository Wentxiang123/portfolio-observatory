import assert from 'node:assert/strict'
import test from 'node:test'

import {
  PROGRAMMATIC_VIEWPORT_SUPPRESS_MS,
  USER_INTERACTION_WINDOW_MS,
  applyViewportToTimeScale,
  buildSubScopeKey,
  buildViewportContextKey,
  isGenuineUserViewportChange,
  mergeIncrementalLivePoints,
  normalizeAssetKeyList,
  shouldIgnoreStaleSnapshot,
} from '../src/liveChartViewport.ts'

test('viewport context key is strictly independent of async payload dates', () => {
  const fullA = buildViewportContextKey(false, null, [])
  const fullB = buildViewportContextKey(false, '', [])
  assert.equal(fullA, 'full:live')
  assert.equal(fullB, 'full:live')

  const subA = buildViewportContextKey(true, null, ['b', 'a', 'a'])
  const subB = buildViewportContextKey(true, null, ['a', 'b'])
  assert.equal(subA, 'sub:live:a|b')
  assert.equal(subB, subA)

  const hist = buildViewportContextKey(false, '2026-12-16', [])
  assert.equal(hist, 'full:2026-12-16')
})

test('delayed programmatic setData/resize callbacks are suppressed while genuine user interactions win', () => {
  const tStart = 1000
  const suppressUntil = tStart + PROGRAMMATIC_VIEWPORT_SUPPRESS_MS

  // Inside synchronous programmatic flag
  assert.equal(isGenuineUserViewportChange(false, 0, tStart + 10, true, suppressUntil), false)
  assert.equal(isGenuineUserViewportChange(true, tStart + 10, tStart + 15, true, suppressUntil), false)

  // Delayed async callback 80ms after setData/resize finished (no user interaction since window started)
  assert.equal(isGenuineUserViewportChange(false, tStart - 50, tStart + 80, false, suppressUntil), false)
  assert.equal(isGenuineUserViewportChange(false, 0, tStart + PROGRAMMATIC_VIEWPORT_SUPPRESS_MS, false, suppressUntil), false)

  // User interacts during suppression window (wheel/pointerdown) -> immediately accepted
  assert.equal(isGenuineUserViewportChange(false, tStart + 20, tStart + 60, false, suppressUntil), true)
  assert.equal(isGenuineUserViewportChange(true, tStart + 20, tStart + 60, false, suppressUntil), true)

  // After suppression window expires, normal interaction window applies
  const after = suppressUntil + 100
  assert.equal(isGenuineUserViewportChange(false, after - USER_INTERACTION_WINDOW_MS + 10, after, false, suppressUntil), true)
  assert.equal(isGenuineUserViewportChange(false, after - USER_INTERACTION_WINDOW_MS - 10, after, false, suppressUntil), false)
})

test('applyViewportToTimeScale preserves user zoomed time window across updates', () => {
  const calls: string[] = []
  const ts = {
    fitContent: () => calls.push('fit'),
    setVisibleRange: () => calls.push('time'),
    setVisibleLogicalRange: () => calls.push('logical'),
    getVisibleRange: () => null,
    getVisibleLogicalRange: () => null,
  }
  assert.equal(applyViewportToTimeScale(ts, null, 100, 500), 'fitted')
  assert.equal(
    applyViewportToTimeScale(
      ts,
      { time: { from: 200 as never, to: 350 as never }, logical: { from: 1, to: 4 } },
      100,
      600,
    ),
    'restored_time',
  )
  assert.deepEqual(calls, ['fit', 'time'])
})

test('sub scope key isolates owner, currency, mode, and asset selection', () => {
  assert.notEqual(
    buildSubScopeKey('o1', 'CNY', 'auto', ['BTC', 'AAPL']),
    buildSubScopeKey('o1', 'USD', 'auto', ['BTC', 'AAPL']),
  )
  assert.notEqual(
    buildSubScopeKey('o1', 'CNY', 'auto', ['BTC']),
    buildSubScopeKey('o1', 'CNY', 'settled', ['BTC']),
  )
  assert.equal(
    buildSubScopeKey('o1', 'cny', 'auto', ['AAPL', 'BTC', 'BTC']),
    buildSubScopeKey('o1', 'CNY', 'auto', ['BTC', 'AAPL']),
  )
  assert.deepEqual(normalizeAssetKeyList([' a ', 'b', 'a', '']), ['a', 'b'])
})

test('mergeIncrementalLivePoints merges delta updates by ts and replaces cleanly on replace=true', () => {
  const prev = [
    { ts: 100, seq: 1, v: '1' },
    { ts: 110, seq: 2, v: '2' },
  ]
  const delta = [
    { ts: 110, seq: 3, v: '2b' },
    { ts: 120, seq: 4, v: '3' },
  ]
  const merged = mergeIncrementalLivePoints(prev, delta, false, 'ts')
  assert.deepEqual(merged, [
    { ts: 100, seq: 1, v: '1' },
    { ts: 110, seq: 3, v: '2b' },
    { ts: 120, seq: 4, v: '3' },
  ])

  const replaced = mergeIncrementalLivePoints(prev, [{ ts: 200, seq: 1, v: 'fresh' }], true, 'ts')
  assert.deepEqual(replaced, [{ ts: 200, seq: 1, v: 'fresh' }])
})

test('shouldIgnoreStaleSnapshot blocks slow poll responses from overwriting newer SSE in same scope', () => {
  const prev = { date: '2026-12-20', display_currency: 'CNY', mode: 'live', seq: 12, curve_version: 1 }
  // Stale poll response in same scope -> ignored
  assert.equal(
    shouldIgnoreStaleSnapshot(prev, { ...prev, seq: 9 }, { sameScope: true, fromPoll: true }),
    true,
  )
  // Newer SSE/poll response -> accepted
  assert.equal(
    shouldIgnoreStaleSnapshot(prev, { ...prev, seq: 13 }, { sameScope: true, fromPoll: true }),
    false,
  )
  // Server-authoritative SSE seq reset (not poll) -> accepted
  assert.equal(
    shouldIgnoreStaleSnapshot(prev, { ...prev, seq: 2 }, { sameScope: true, fromPoll: false }),
    false,
  )
  // Different curve_version / date / currency / mode -> accepted
  assert.equal(
    shouldIgnoreStaleSnapshot(prev, { ...prev, seq: 2, curve_version: 2 }, { sameScope: true, fromPoll: true }),
    false,
  )
  assert.equal(
    shouldIgnoreStaleSnapshot(prev, { ...prev, seq: 2, date: '2026-12-21' }, { sameScope: true, fromPoll: true }),
    false,
  )
  assert.equal(
    shouldIgnoreStaleSnapshot(prev, { ...prev, seq: 2, display_currency: 'USD' }, { sameScope: true, fromPoll: true }),
    false,
  )
  assert.equal(
    shouldIgnoreStaleSnapshot(prev, { ...prev, seq: 2 }, { sameScope: false, fromPoll: true }),
    false,
  )
})
