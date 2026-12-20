import { expect, test } from '@playwright/test'

const FORBIDDEN_PORTS = new Set(['8000', '5173', '55432', '56329'])

function requireIsolatedApiUrl(): string {
  const raw = process.env.B0_API_URL?.trim()
  if (!raw) {
    throw new Error('[B0-E2E] Refusing to run without explicit B0_API_URL (never falls back to :8000).')
  }
  const u = new URL(raw)
  if (!['127.0.0.1', 'localhost'].includes(u.hostname) || FORBIDDEN_PORTS.has(u.port)) {
    throw new Error(`[B0-E2E] Refusing unsafe B0_API_URL: ${raw}`)
  }
  return raw
}

const API_URL = requireIsolatedApiUrl()

function csvBuffer(rows: string[][]): Buffer {
  const header = 'source_id,occurred_at,kind,symbol,currency,quantity,price,fee,fee_currency'
  return Buffer.from([header, ...rows.map((r) => r.join(','))].join('\n'), 'utf-8')
}

test('B0 UI: default auto-detect & auto-commit OFF, explicit immutability, naive IANA & DST, preview, duplicate, retract & re-import', async ({
  page,
  request,
}) => {
  await page.goto('/#upload')
  await expect(page.getByText('统一导入中心')).toBeVisible()

  // 1. Default state: auto-commit OFF, timezone mode AUTO, clear impact text visible in main bar
  const autoCommitBox = page.locator('label', { hasText: '无差异直接入账' }).locator('input[type="checkbox"]')
  await expect(autoCommitBox).not.toBeChecked()
  await expect(page.getByLabel('上传时间依据')).toHaveValue('auto')
  await expect(page.getByLabel('上传默认入账方式')).toHaveValue('auto')
  await expect(page.locator('.import-source-bar small', { hasText: /不改现金持仓|变动现金与持仓/ })).toBeVisible()

  // Select moomoo / USD
  await page.getByLabel('账单平台来源').selectOption('moomoo')
  await page.getByLabel('账单计价币').selectOption('USD')

  // Track exact FormData sent on upload to confirm auto mode sends NO offset/iana/confirmed
  let capturedBody = ''
  page.on('request', (req) => {
    if (req.url().includes('/api/import-source') && req.method() === 'POST') {
      const buf = req.postDataBuffer()
      capturedBody = buf ? buf.toString('utf-8') : req.postData() || ''
    }
  })

  // 2. Upload explicit absolute timestamps (Z, +08:00, -04:00) with Beijing cross-day
  const explicitCsv = csvBuffer([
    ['pw-dep-z', '2026-10-06T01:00:00Z', 'DEPOSIT', 'USD', 'USD', '1000', '1', '0', 'USD'],
    ['pw-buy-bj', '2026-10-06T10:00:00+08:00', 'BUY', 'AAPL', 'USD', '2', '100', '1', 'USD'],
    ['pw-buy-edt', '2026-10-06T22:00:00-04:00', 'BUY', 'MSFT', 'USD', '1', '200', '1', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'explicit_b0.csv',
    mimeType: 'text/csv',
    buffer: explicitCsv,
  })

  const dialog = page.getByRole('dialog', { name: '核对账单' })
  await expect(dialog).toBeVisible()
  // Only assert raw multipart payload if Playwright exposed the body buffer (Chromium/Edge sometimes hides FormData bodies)
  if (capturedBody) {
    expect(capturedBody).toContain('name="timezone_mode"')
    expect(capturedBody).toContain('auto')
    expect(capturedBody).not.toContain('name="timezone_offset"')
    expect(capturedBody).not.toContain('name="timezone_iana"')
    expect(capturedBody).not.toContain('name="timezone_confirmed"')
  }

  // Verify detector confidence, immutable badge, UTC, Beijing time & cross-day badge
  await expect(dialog.getByText('时区规则检测：高置信度')).toBeVisible()
  await expect(dialog.getByText('绝对时间（不可改写）').first()).toBeVisible()
  await expect(dialog.getByText('2026-10-07T02:00:00+00:00')).toBeVisible()
  await expect(dialog.getByText('2026-10-07 10:00:00 +08:00')).toBeVisible()
  await expect(dialog.getByText('跨日')).toBeVisible()

  // Switch review timezone mode to manual_override America/New_York and save -> explicit timestamps MUST NOT change!
  await dialog.getByLabel('入账模式').selectOption('ledger')
  await dialog.getByLabel('核对时间依据').selectOption('manual_override')
  await dialog.getByLabel('原账单时区偏移').selectOption('America/New_York')
  await dialog.getByText('我已核实无时区交易时间的原始时区').click()
  await dialog.getByRole('button', { name: '保存核对并预览' }).click()

  await expect(dialog.getByText('预入账校验通过')).toBeVisible()
  await expect(dialog.getByText(/入账后现金\s*598/)).toBeVisible()
  await expect(dialog.getByText('2026-10-06T01:00:00+00:00')).toBeVisible()
  await expect(dialog.getByText('2026-10-07T02:00:00+00:00')).toBeVisible()

  // Commit ledger batch
  await dialog.getByRole('button', { name: '确认入账' }).click()
  await expect(dialog).toBeHidden()
  await expect(page).toHaveURL(/#overview$/)

  // Verify DB cash via API directly
  const dashRes = await request.get(`${API_URL}/api/dashboard/all`)
  expect(dashRes.ok()).toBeTruthy()
  const dashJson = await dashRes.json()
  const mmSource = dashJson.sources.find((s: { account: { platform: string; currency: string } }) =>
    s.account.platform === 'moomoo' && s.account.currency === 'USD',
  )
  expect(Number(mmSource.cash)).toBe(598)

  // 3. Re-upload same explicit file -> duplicate detected, stays committed
  await page.goto('/#upload')
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'explicit_b0.csv',
    mimeType: 'text/csv',
    buffer: explicitCsv,
  })
  await expect(page.getByText('该账单文件此前已入账')).toBeVisible()

  // 4. Upload naive winter/summer + confirm low-confidence warning & IANA resolution
  const naiveCsv = csvBuffer([
    ['pw-n-dep', '2026-01-15T10:00:00', 'DEPOSIT', 'USD', 'USD', '500', '1', '0', 'USD'],
    ['pw-n-buy', '2026-07-15T10:00:00', 'BUY', 'NVDA', 'USD', '1', '100', '2', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'naive_ny.csv',
    mimeType: 'text/csv',
    buffer: naiveCsv,
  })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByText(/时区规则检测：未知/)).toBeVisible()
  await expect(dialog.getByText(/低置信度/)).toBeVisible()
  await dialog.getByLabel('核对时间依据').selectOption('manual_override')
  await dialog.getByLabel('原账单时区偏移').selectOption('America/New_York')
  await dialog.getByText('我已核实无时区交易时间的原始时区').click()
  await dialog.getByLabel('入账模式').selectOption('ledger')
  await dialog.getByRole('button', { name: '保存核对并预览' }).click()

  // Winter -> 15:00Z, Summer -> 14:00Z
  await expect(dialog.getByText('2026-01-15T15:00:00+00:00')).toBeVisible()
  await expect(dialog.getByText('2026-07-15T14:00:00+00:00')).toBeVisible()
  await expect(dialog.getByText('预入账校验通过')).toBeVisible()
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()

  // 5. Upload DST spring-forward nonexistent & fall-back ambiguous -> blocked in UI!
  const dstCsv = csvBuffer([
    ['pw-dst-gap', '2026-03-08T02:30:00', 'DEPOSIT', 'USD', 'USD', '10', '1', '0', 'USD'],
    ['pw-dst-amb', '2026-11-01T01:30:00', 'DEPOSIT', 'USD', 'USD', '20', '1', '0', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'dst_edge.csv',
    mimeType: 'text/csv',
    buffer: dstCsv,
  })
  await expect(dialog).toBeVisible()
  await dialog.getByLabel('核对时间依据').selectOption('manual_override')
  await dialog.getByLabel('原账单时区偏移').selectOption('America/New_York')
  await dialog.getByText('我已核实无时区交易时间的原始时区').click()
  await dialog.getByRole('button', { name: '保存核对并预览' }).click()
  await expect(dialog.getByText(/夏令时边界阻断/)).toBeVisible()
  await expect(dialog.getByText('DST 不存在时刻')).toBeVisible()
  await expect(dialog.getByText('DST 歧义重叠')).toBeVisible()
  await expect(dialog.getByRole('button', { name: /一键确认并入账|确认入账/ })).toBeDisabled()
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()

  // 6. record_only commit -> retract -> re-import exact same file cleanly
  const roCsv = csvBuffer([
    ['pw-ro-1', '2026-10-08T22:00:00-04:00', 'BUY', 'TSLA', 'USD', '1', '250', '1', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'ro_retract.csv',
    mimeType: 'text/csv',
    buffer: roCsv,
  })
  await expect(dialog).toBeVisible()
  await dialog.getByLabel('入账模式').selectOption('record_only')
  await dialog.getByRole('button', { name: '保存核对并预览' }).click()
  await expect(dialog.locator('.preview-result', { hasText: /仅记录交易明细/ })).toBeVisible()
  await dialog.getByRole('button', { name: '确认入账' }).click()
  await expect(dialog).toBeHidden()
  await expect(page).toHaveURL(/#trades$/)

  // Navigate back to upload, view committed voucher & retract
  await page.goto('/#upload')
  const rowItem = page.locator('.batch-list > div', { hasText: 'ro_retract.csv' }).first()
  await rowItem.getByRole('button', { name: '查看凭证' }).click()
  await expect(dialog).toBeVisible()
  await dialog.getByRole('button', { name: '撤销批次' }).click()
  await dialog.getByRole('button', { name: '确认撤销该批次' }).click()
  await expect(dialog).toBeHidden()
  await expect(page.getByText('批次已撤销')).toBeVisible()

  // Re-upload exact same file -> creates new review batch & commits cleanly
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'ro_retract.csv',
    mimeType: 'text/csv',
    buffer: roCsv,
  })
  await expect(dialog).toBeVisible()
  await dialog.getByLabel('入账模式').selectOption('record_only')
  await dialog.getByRole('button', { name: '保存核对并预览' }).click()
  await dialog.getByRole('button', { name: '确认入账' }).click()
  await expect(dialog).toBeHidden()
  await expect(page).toHaveURL(/#trades$/)
  const tradesRes = await request.get(`${API_URL}/api/trades/unified`)
  expect(tradesRes.ok()).toBeTruthy()
  const tradesJson = await tradesRes.json()
  const tslaActive = tradesJson.items.filter((x: { symbol: string; is_reverted?: boolean }) =>
    x.symbol === 'TSLA' && !x.is_reverted,
  )
  expect(tslaActive.length).toBe(1)

  // 7. Duplicate commit on same committed batch returns already_committed=true without double counting
  const batchesRes = await request.get(`${API_URL}/api/batches`)
  expect(batchesRes.ok()).toBeTruthy()
  const batchesList = (await batchesRes.json()) as Array<{ id: string; filename: string; version: number }>
  const committedBatch = batchesList.find((b) => b.filename === 'explicit_b0.csv')
  expect(committedBatch).toBeTruthy()
  const dupCommitRes = await request.post(`${API_URL}/api/batches/${committedBatch!.id}/commit`, {
    data: { version: committedBatch!.version, mode: 'ledger' },
  })
  expect(dupCommitRes.ok()).toBeTruthy()
  const dupCommitJson = (await dupCommitRes.json()) as { ok: boolean; already_committed?: boolean }
  expect(dupCommitJson.ok).toBe(true)
  expect(dupCommitJson.already_committed).toBe(true)

  // 8. Auto-commit checked: valid explicit ledger CSV succeeds immediately in one request
  await page.goto('/#upload')
  await expect(page.getByText('统一导入中心')).toBeVisible()
  await page.getByLabel('账单平台来源').selectOption('moomoo')
  await page.getByLabel('账单计价币').selectOption('USD')
  await page.getByLabel('上传默认入账方式').selectOption('ledger')
  await page.locator('label', { hasText: '无差异直接入账' }).locator('input[type="checkbox"]').check()
  const autoOkCsv = csvBuffer([
    ['pw-auto-dep', '2026-10-09T01:00:00Z', 'DEPOSIT', 'USD', 'USD', '200', '1', '0', 'USD'],
    ['pw-auto-buy', '2026-10-09T02:00:00Z', 'BUY', 'GOOG', 'USD', '1', '100', '1', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'auto_ok_b0.csv',
    mimeType: 'text/csv',
    buffer: autoOkCsv,
  })
  await expect(page.getByText(/解析并入账完成/)).toBeVisible()

  const dashAfterAuto = await request.get(`${API_URL}/api/dashboard/all`)
  expect(dashAfterAuto.ok()).toBeTruthy()
  const dashAfterAutoJson = await dashAfterAuto.json()
  const mmAfterAuto = dashAfterAutoJson.sources.find((s: { account: { platform: string; currency: string } }) =>
    s.account.platform === 'moomoo' && s.account.currency === 'USD',
  )
  expect(Number(mmAfterAuto.cash)).toBe(697)

  // 9. Auto-commit checked: selling unowned asset fails safely & falls back to review (no partial post!)
  const sellUnownedCsv = csvBuffer([
    ['pw-sell-bad', '2026-10-10T02:00:00Z', 'SELL', 'UNOWNED', 'USD', '5', '50', '1', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'sell_unowned_b0.csv',
    mimeType: 'text/csv',
    buffer: sellUnownedCsv,
  })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByText(/已为您暂停自动入账/)).toBeVisible()
  await expect(dialog.getByRole('alert')).toContainText('UNOWNED 卖出数量超出已知持仓')
  await dialog.getByRole('button', { name: '关闭', exact: true }).click()

  const dashFinal = await request.get(`${API_URL}/api/dashboard/all`)
  const dashFinalJson = await dashFinal.json()
  const mmFinal = dashFinalJson.sources.find((s: { account: { platform: string; currency: string } }) =>
    s.account.platform === 'moomoo' && s.account.currency === 'USD',
  )
  expect(Number(mmFinal.cash)).toBe(697)
})
