import assert from 'node:assert/strict'
import test from 'node:test'
import {
  formatHighlightsSelectionSummary,
  formatReplayBadge,
  formatTradeFeeText,
  isSafeOfficialHref,
  timingBadgeTone,
} from '../src/features/review/monthlyHighlightsModel.ts'

test('formatReplayBadge covers all 5 replay statuses cleanly', () => {
  assert.deepEqual(formatReplayBadge(7, 'available', '0.105'), {
    text: '+7日 +10.50%',
    tone: 'up',
  })
  assert.deepEqual(formatReplayBadge(30, 'available', '-0.0425'), {
    text: '+30日 -4.25%',
    tone: 'down',
  })
  assert.deepEqual(formatReplayBadge(30, 'not_matured', null), {
    text: '+30日 未到期',
    tone: 'muted',
  })
  assert.deepEqual(formatReplayBadge(7, 'missing_price', null), {
    text: '+7日 缺行情',
    tone: 'muted',
  })
  assert.deepEqual(formatReplayBadge(7, 'basis_mismatch', null), {
    text: '+7日 口径不一致',
    tone: 'muted',
  })
  assert.deepEqual(formatReplayBadge(7, 'unknown_anchor', null), {
    text: '+7日 锚点未知',
    tone: 'muted',
  })
})

test('formatHighlightsSelectionSummary and formatTradeFeeText preserve missing-fee fidelity', () => {
  assert.equal(formatHighlightsSelectionSummary(8, 15), '已选 8 / 共 15 笔')
  assert.equal(formatHighlightsSelectionSummary(3, 3), '共 3 笔')
  assert.equal(formatHighlightsSelectionSummary(0, 0), '本区间暂无可复查的有效交易')
  assert.equal(formatTradeFeeText(null, null, true), '缺失（不补零）')
  assert.equal(formatTradeFeeText('0', 'USD', true), '缺失（不补零）')
  assert.equal(formatTradeFeeText('2.5', 'USD', false), '2.5 USD')
})

test('isSafeOfficialHref allows https only and timingBadgeTone maps statuses', () => {
  assert.equal(isSafeOfficialHref('https://www.sec.gov/Archives/edgar/data/1/x.htm'), true)
  assert.equal(isSafeOfficialHref('javascript:alert(1)'), false)
  assert.equal(isSafeOfficialHref('http://insecure.example/x'), false)
  assert.equal(isSafeOfficialHref(null), false)
  assert.equal(timingBadgeTone('published_before_trade', false, false), 'green')
  assert.equal(timingBadgeTone('published_after_trade', false, false), 'warn')
  assert.equal(timingBadgeTone('order_uncertain', true, false), 'blue')
  assert.equal(timingBadgeTone('published_before_trade', false, true), 'muted')
})
