import { test, expect } from '@playwright/test'

const FORBIDDEN_PORTS = new Set(['8000', '5173', '55432', '56329'])

test('M1a IngestionWorkbench: bad file, draft cancel, dual-account bind, fee/time guards, commit, trace, retract & 390px', async ({ page }) => {
  const consoleErrors: string[] = []
  const pageErrors: string[] = []
  const forbiddenHits: string[] = []

  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      const txt = msg.text()
      if (!/Failed to load resource.*422/.test(txt)) {
        consoleErrors.push(txt)
      }
    }
  })
  page.on('pageerror', (err) => pageErrors.push(err.message))
  page.on('request', (req) => {
    try {
      const u = new URL(req.url())
      const p = u.port || (u.protocol === 'https:' ? '443' : '80')
      if (FORBIDDEN_PORTS.has(p)) forbiddenHits.push(req.url())
    } catch {
      // ignore non-http
    }
  })

  await page.goto('/#trades?tab=imports')
  await expect(page.getByRole('heading', { name: '导入草稿与核对台' })).toBeVisible()

  // 1. Bad file (corrupt fake PDF) rejected by L0 with zero drafts created
  const draftInput = page.getByLabel('上传账单为草稿')
  await draftInput.setInputFiles({
    name: 'corrupt_l0.pdf',
    mimeType: 'application/pdf',
    buffer: Buffer.from('not-a-valid-pdf-container'),
  })
  await expect(page.getByRole('alert')).toContainText(/PDF|格式不符/)
  const afterBad = await page.request.get('/api/ingestion/sources')
  expect(afterBad.ok()).toBeTruthy()
  expect((await afterBad.json()).items.length).toBe(0)

  // 2. Upload valid draft with open custom platform (>30 chars) -> cancel -> zero financial writes
  await page.getByLabel('草稿平台提示').fill('Synthetic Custom Broker Platform Over Thirty Chars')
  await page.getByLabel('草稿币种提示').fill('USD')
  await draftInput.setInputFiles({
    name: 'cancel_me.csv',
    mimeType: 'text/csv',
    buffer: Buffer.from(
      'external_ref,occurred_at,kind,symbol,currency,quantity,price,gross_amount,fee,fee_currency\n'
      + 'CXL-1,2026-10-05T10:00:00Z,BUY,MSFT,USD,1,400,400,1,USD\n',
      'utf-8',
    ),
  })
  const dialog = page.getByRole('dialog', { name: '导入草稿核对台' })
  await expect(dialog).toBeVisible()
  await expect(dialog).toContainText('Synthetic Custom Broker Platform Over Thirty Chars')
  await expect(dialog.getByRole('button', { name: '确认提交' })).toBeDisabled()
  await dialog.getByRole('button', { name: '取消草稿' }).click()
  await expect(dialog).toBeHidden()
  await expect(page.locator('.ingestion-workbench')).toContainText('已取消')

  // 3. Upload combined synthetic CSV targeting dual-account IBKR USD
  await page.getByLabel('草稿平台提示').fill('IBKR')
  await page.getByLabel('草稿币种提示').fill('USD')
  await draftInput.setInputFiles({
    name: 'm1a_combined_e2e.csv',
    mimeType: 'text/csv',
    buffer: Buffer.from(
      'external_ref,occurred_at,kind,symbol,currency,quantity,price,gross_amount,fee,fee_currency,row_type\n'
      + 'REF-1,2026-10-06T10:00:00+08:00,BUY,AAPL,USD,1,200,200,1,USD,\n'
      + 'REF-2,2026-10-06T10:00:00+08:00,BUY,AAPL,USD,1,200,200,,USD,\n'
      + ',,TOTAL,TOTAL,USD,2,,400,1,USD,subtotal\n'
      + ',,BUY,AAPL,MYR,,,1780,,,equivalent\n'
      + 'REF-DATE,2026-10-07,BUY,NVDA,USD,1,120,120,0,USD,\n',
      'utf-8',
    ),
  })
  await expect(dialog).toBeVisible()

  // Hard blocks: dual-account ambiguity + date-only (never fabricates 15:00!)
  await expect(dialog).toContainText('匹配到 2 个同平台/同币种账户')
  await expect(dialog).toContainText('不编造 15:00')
  await expect(dialog).toContainText('纯日期（未编 15:00）')
  await expect(dialog.getByRole('button', { name: '确认提交' })).toBeDisabled()

  // Filter evidence pane to check excluded & verification buckets explicitly visible
  await dialog.getByRole('button', { name: '辅助核验' }).click()
  await expect(dialog).toContainText('小计/汇总行')
  await dialog.getByRole('button', { name: '明确排除' }).click()
  await expect(dialog).toContainText('折算/等值参考行')
  await dialog.getByRole('button', { name: '全部' }).click()

  // Mobile 390px horizontal overflow check on the review modal
  await page.setViewportSize({ width: 390, height: 844 })
  await page.waitForTimeout(150)
  const overflowModal = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflowModal).toBeLessThanOrEqual(2)
  await page.setViewportSize({ width: 1366, height: 900 })

  // Explicitly bind account #2 (IBKR 子账户), exclude date-only row (row_index=5), keep REF-2 fee empty!
  await dialog.getByLabel('选择绑定账户').selectOption('ibkr_sub')
  await dialog.getByLabel('草稿写入模式').selectOption('record_only')
  await dialog.getByLabel('纳入第 5 行').uncheck()
  await dialog.getByRole('button', { name: '保存并重算' }).click()

  // Wait for hard blocks to clear & commit button enabled
  await expect(dialog).not.toContainText('硬阻断错误')
  await expect(dialog).toContainText('无法核验（缺少期初或期末余额')
  await expect(dialog.getByRole('button', { name: '确认提交' })).toBeEnabled()

  // Fail only the receipt request. Retry must never issue a second commit.
  let commits = 0
  page.on('request', (req) => {
    if (req.method() === 'POST' && req.url().endsWith('/commit')) commits++
  })
  await page.route('**/api/agent/reviews/imports/*', (route) =>
    route.fulfill({ status: 422, json: { detail: '回执读取失败' } }), { times: 1 })
  const commitRespPromise = page.waitForResponse(
    (r) => r.url().includes('/api/ingestion/sources/') && r.url().endsWith('/commit') && r.request().method() === 'POST',
  )
  await dialog.getByRole('button', { name: '确认提交' }).click()
  const commitResp = await commitRespPromise
  expect(commitResp.status()).toBe(200)
  const commitJson = await commitResp.json()
  expect(commitJson.committed_count).toBe(2)
  expect(commitJson.batch_id).toBeTruthy()

  // The receipt must stay open until the user explicitly chooses a destination.
  expect(commitJson.commit_group_id).toBeTruthy()
  const receiptPath = `/api/agent/reviews/imports/${encodeURIComponent(commitJson.commit_group_id)}`
  const retry = dialog.getByRole('button', { name: '重试加载回执' })
  await expect(retry).toBeVisible()
  await retry.click()
  const viewTrades = dialog.getByRole('button', { name: '查看本次交易' })
  await expect(viewTrades).toBeVisible()
  expect(commits).toBe(1)
  await expect(page).toHaveURL(/#trades\?tab=imports/)
  await expect(dialog).toContainText('仅记录')
  const receipt = await page.request.get(receiptPath)
  expect(receipt.status()).toBe(200)
  expect(await receipt.json()).toMatchObject({
    commit_group_id: commitJson.commit_group_id,
    batch_id: commitJson.batch_id,
    write_mode: 'record_only',
    counts: { written: 0, record_only: 2 },
    affected_months: ['2026-10'],
  })
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(viewTrades).toBeVisible()
  expect(await dialog.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(2)
  await viewTrades.click()
  await expect(page).toHaveURL(new RegExp(`#trades\\?batch_id=${commitJson.batch_id}`))
  await page.setViewportSize({ width: 1366, height: 900 })
  await expect(page.getByText('正在按导入批次筛选：')).toBeVisible()
  const traceRes = await page.request.get(`/api/ingestion/trace/batch/${encodeURIComponent(commitJson.batch_id)}`)
  expect(traceRes.ok()).toBeTruthy()
  const traceJson = await traceRes.json()
  expect(traceJson.linked).toBe(true)
  expect(traceJson.write_mode).toBe('record_only')

  // Return to imports tab -> open trace -> retract commit group!
  await page.goto('/#trades?tab=imports')
  const committedRow = page.locator('.ingestion-workbench .batch-list > div', { hasText: 'm1a_combined_e2e.csv' }).first()
  await expect(committedRow).toContainText('已提交')
  await committedRow.getByRole('button', { name: '查看追溯' }).click()
  await expect(dialog).toBeVisible()
  await dialog.getByRole('button', { name: '撤销提交组' }).click()
  await expect(dialog).toBeHidden()
  await expect(committedRow).toContainText('已撤销')
  const withdrawn = await page.request.get(receiptPath)
  expect(withdrawn.status()).toBe(200)
  expect(await withdrawn.json()).toMatchObject({ status: 'retracted', actions: { can_view_trades: false } })

  // Mobile 390px horizontal overflow check on workbench page
  await page.setViewportSize({ width: 390, height: 844 })
  await page.waitForTimeout(150)
  const overflowPage = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflowPage).toBeLessThanOrEqual(2)

  expect(forbiddenHits).toEqual([])
  expect(pageErrors).toEqual([])
  expect(consoleErrors).toEqual([])
})
