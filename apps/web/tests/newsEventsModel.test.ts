import assert from 'node:assert/strict'
import test from 'node:test'
import {
  bodyStatusMeta,
  buildNewsEventsQueryString,
  coverageStatusMeta,
  eventStatusMeta,
  formatEvidenceLocator,
  formatExposureRatioPct,
  formatMacroIndicatorValue,
  isSafeEvidenceHttpsUrl,
  macroStatusMeta,
  normalizeCikDraft,
  verificationStatusMeta,
} from '../src/newsEventsModel.ts'

test('isSafeEvidenceHttpsUrl allows official HTTPS with query and rejects unsafe schemes/hosts', () => {
  assert.equal(
    isSafeEvidenceHttpsUrl('https://www.sec.gov/Archives/edgar/data/320193/000032019326000105/aapl.htm'),
    true,
  )
  assert.equal(
    isSafeEvidenceHttpsUrl('https://www.invesco.com/us-rest/contentdetail?contentId=abc&dnsName=us'),
    true,
  )
  assert.equal(isSafeEvidenceHttpsUrl('http://www.sec.gov/filing.htm'), false)
  assert.equal(isSafeEvidenceHttpsUrl('javascript:alert(1)'), false)
  assert.equal(isSafeEvidenceHttpsUrl('https://localhost/secret'), false)
  assert.equal(isSafeEvidenceHttpsUrl('https://127.0.0.1/secret'), false)
  assert.equal(isSafeEvidenceHttpsUrl('https://user:pass@www.sec.gov/filing.htm'), false)
  assert.equal(isSafeEvidenceHttpsUrl('https://www.sec.gov:8443/filing.htm'), false)
  assert.equal(isSafeEvidenceHttpsUrl('https://www.sec.gov/filing.htm#frag'), false)
  assert.equal(isSafeEvidenceHttpsUrl(''), false)
})

test('eventStatusMeta and coverageStatusMeta map all N1 statuses cleanly', () => {
  assert.deepEqual(eventStatusMeta('scheduled'), { label: '计划中', tone: '' })
  assert.deepEqual(eventStatusMeta('published'), { label: '已发布', tone: 'green' })
  assert.deepEqual(eventStatusMeta('revised'), { label: '已修订', tone: 'warn' })
  assert.deepEqual(eventStatusMeta('retracted'), { label: '已撤回', tone: 'warn' })

  assert.equal(coverageStatusMeta('no_announcements_in_window').label, '覆盖期内无公告')
  assert.equal(coverageStatusMeta('unbound').label, '未绑定')
  assert.equal(coverageStatusMeta('never_refreshed').label, '未刷新')
  assert.equal(coverageStatusMeta('refresh_failed').label, '刷新失败')
  assert.equal(coverageStatusMeta('evidence_stale').label, '证据过期')
  assert.equal(coverageStatusMeta('covered').label, '已覆盖')
})

test('formatEvidenceLocator and buildNewsEventsQueryString format cleanly', () => {
  assert.equal(
    formatEvidenceLocator({ form: '10-Q', section: 'Item 2', empty: '' }),
    'form: 10-Q · section: Item 2',
  )
  assert.equal(formatEvidenceLocator(null), '')
  assert.equal(
    buildNewsEventsQueryString({ view: 'scheduled', currency: 'USD', matchedOnly: true, limit: 15, cursor: 'abc' }),
    'view=scheduled&limit=15&currency=USD&matched_only=true&cursor=abc',
  )
})

test('normalizeCikDraft and bodyStatusMeta handle N2 SEC binding and body states', () => {
  assert.equal(normalizeCikDraft('320193'), '0000320193')
  assert.equal(normalizeCikDraft('CIK0000320193'), '0000320193')
  assert.equal(normalizeCikDraft('cik 789019'), '0000789019')
  assert.equal(normalizeCikDraft('0000000000'), null)
  assert.equal(normalizeCikDraft('AAPL'), null)
  assert.equal(normalizeCikDraft('12345678901'), null)

  assert.equal(bodyStatusMeta('not_fetched').label, '未解析正文（仅索引）')
  assert.deepEqual(bodyStatusMeta('parsed'), { label: '已解析纯文本安全摘要', tone: 'green' })
  assert.equal(bodyStatusMeta('incomplete').tone, 'warn')
  assert.equal(bodyStatusMeta('malformed').tone, 'warn')
})

test('formatExposureRatioPct and verificationStatusMeta handle N3 exposure and verification states', () => {
  assert.equal(formatExposureRatioPct('0.06'), '6.00%')
  assert.equal(formatExposureRatioPct('0.176'), '17.60%')
  assert.equal(formatExposureRatioPct(null), '—')

  assert.equal(verificationStatusMeta('verified').tone, 'green')
  assert.equal(verificationStatusMeta('unable_to_verify_refresh_failed').tone, 'warn')
  assert.equal(verificationStatusMeta('unverified_rumor').tone, 'warn')
  assert.equal(verificationStatusMeta('unverified_in_window').label, '覆盖窗口内未获佐证')
})

test('formatMacroIndicatorValue and macroStatusMeta handle N4 macro units and statuses', () => {
  assert.equal(formatMacroIndicatorValue('4.25', 'yield_pct'), '4.25%')
  assert.equal(formatMacroIndicatorValue('18.5', 'index_points'), '18.50 点')
  assert.equal(formatMacroIndicatorValue(null, 'index_points'), '—')

  assert.deepEqual(macroStatusMeta('published'), { label: '已发布', tone: 'green' })
  assert.equal(macroStatusMeta('revised').tone, 'warn')
  assert.equal(macroStatusMeta('rescheduled').tone, 'warn')
  assert.equal(macroStatusMeta('cancelled').tone, 'warn')
  assert.equal(macroStatusMeta('scheduled').label, '计划中')
})
