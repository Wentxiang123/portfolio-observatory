import { expect, test } from '@playwright/test'

const FORBIDDEN_PORTS = new Set(['8000', '5173', '55432', '56329'])

function requireIsolatedApiUrl(): string {
  const raw = process.env.B2_API_URL?.trim()
  if (!raw) {
    throw new Error('[B2-E2E] Refusing to run without explicit B2_API_URL (never falls back to :8000).')
  }
  const u = new URL(raw)
  if (!['127.0.0.1', 'localhost'].includes(u.hostname) || FORBIDDEN_PORTS.has(u.port)) {
    throw new Error(`[B2-E2E] Refusing unsafe B2_API_URL: ${raw}`)
  }
  return raw
}

const API_URL = requireIsolatedApiUrl()

function csvBuffer(rows: string[][]): Buffer {
  const header = 'source_id,occurred_at,kind,symbol,currency,quantity,price,fee,fee_currency'
  return Buffer.from([header, ...rows.map((r) => r.join(','))].join('\n'), 'utf-8')
}

test('B2 UX: overview convergence, unified trades nav/deep-links/back-forward, actions/in-transit/revert, bidirectional batch trace, DCA, on-demand settings, Escape, calendar, slow req & 390px', async ({
  page,
  request,
}) => {
  const forbiddenHits: string[] = []
  const badApiResponses: string[] = []
  const coldOverviewCounts: Record<string, number> = {}
  let trackColdOverview = true
  let parityRequests = 0
  let dashboardRequestsOnCalendar = 0
  let trackCalendarDash = false

  page.on('response', (res) => {
    try {
      const u = new URL(res.url())
      if (u.pathname.startsWith('/api/') && res.status() >= 400) {
        badApiResponses.push(`${res.status()} ${u.pathname}${u.search}`)
      }
    } catch {
      // ignore non-http URLs
    }
  })

  page.on('request', (req) => {
    try {
      const u = new URL(req.url())
      const port = u.port || (u.protocol === 'https:' ? '443' : '80')
      if (['127.0.0.1', 'localhost'].includes(u.hostname) && FORBIDDEN_PORTS.has(port)) {
        forbiddenHits.push(req.url())
      }
      if (u.pathname === '/api/system/v3-parity') parityRequests += 1
      if (trackColdOverview && ['/api/accounts', '/api/dashboard/all', '/api/batches', '/api/instruments/profiles', '/api/trades/unified', '/api/system/status'].includes(u.pathname)) {
        coldOverviewCounts[u.pathname] = (coldOverviewCounts[u.pathname] ?? 0) + 1
      }
      if (trackCalendarDash && u.pathname.startsWith('/api/dashboard/')) dashboardRequestsOnCalendar += 1
    } catch {
      // ignore non-http URLs
    }
  })

  // 1. Fresh empty user: onboarding visible, unified nav, NO full holdings table on Overview, and NO cold-start double requests!
  await page.goto('/#overview')
  await expect(page.getByText('导入账单或手动录入，建立你的资产视图。')).toBeVisible({ timeout: 20_000 })
  await page.waitForTimeout(400)
  trackColdOverview = false
  for (const [ep, cnt] of Object.entries(coldOverviewCounts)) {
    expect(cnt, `Cold-start overview double request on ${ep}: got ${cnt}`).toBe(1)
  }
  await expect(page.locator('aside nav button', { hasText: '交易管理' })).toBeVisible()
  await expect(page.locator('aside nav button', { hasText: '导入中心' })).toHaveCount(0)
  await expect(page.locator('.content table')).toHaveCount(0)

  // 2. Legacy `#upload` deep link + reload + back/forward
  await page.goto('/#upload')
  await expect(page.getByText('统一导入中心')).toBeVisible()
  await page.reload()
  await expect(page.getByText('统一导入中心')).toBeVisible()
  await page.locator('aside nav button', { hasText: '资产总览' }).click()
  await expect(page).toHaveURL(/#overview$/)
  await page.goBack()
  await expect(page).toHaveURL(/#upload$/)
  await expect(page.getByText('统一导入中心')).toBeVisible()
  await page.goForward()
  await expect(page).toHaveURL(/#overview$/)

  // 3. Seed a manual holding (AAPL, USD) via API + pending review bill + verify Overview summary & todos
  const seedHold = await request.post(`${API_URL}/api/manual-holdings/batch`, {
    data: {
      request_id: '11111111-1111-4111-8111-111111111111',
      items: [
        {
          symbol: 'AAPL',
          currency: 'USD',
          value: '2000',
          as_of: '2026-12-20T08:00:00Z',
          cost: '1800',
          quantity: '10',
          profit_kind: 'holding',
          asset_type: 'stock',
          market: 'US',
          market_symbol: 'AAPL',
          note: 'b2 seed',
        },
      ],
    },
  })
  expect(seedHold.ok(), await seedHold.text()).toBeTruthy()

  // Upload a CSV (record_only) -> commit -> test bidirectional batch <-> trade trace & retract
  await page.goto('/#trades?tab=imports')
  await page.getByLabel('账单平台来源').selectOption('moomoo')
  await page.getByLabel('账单计价币').selectOption('USD')
  const roCsv = csvBuffer([
    ['b2-ro-1', '2026-10-08T10:00:00Z', 'BUY', 'TSLA', 'USD', '1', '250', '1', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'b2_trace.csv',
    mimeType: 'text/csv',
    buffer: roCsv,
  })
  const reviewDialog = page.getByRole('dialog', { name: '核对账单' })
  await expect(reviewDialog).toBeVisible()
  await reviewDialog.getByLabel('入账模式').selectOption('record_only')
  await reviewDialog.getByRole('button', { name: '保存核对并预览' }).click()
  await reviewDialog.getByRole('button', { name: '确认入账' }).click()
  await expect(reviewDialog).toBeHidden()
  await expect(page).toHaveURL(/#trades$/)

  // Switch to imports tab, click 查看交易记录 -> filters trades to exact batch_id
  await page.getByRole('tab', { name: /导入批次/ }).click()
  await expect(page).toHaveURL(/#trades\?tab=imports$/)
  const batchRow = page.locator('.batch-list > div', { hasText: 'b2_trace.csv' }).first()
  await batchRow.getByRole('button', { name: '查看交易记录' }).click()
  await expect(page).toHaveURL(/#trades\?batch_id=/)
  await expect(page.getByText('正在按导入批次筛选：')).toBeVisible()
  await expect(page.locator('tbody tr', { hasText: 'TSLA' })).toHaveCount(1)

  // Click 原批次 ↗ -> jumps back to imports & auto-opens voucher modal!
  await page.locator('tbody tr', { hasText: 'TSLA' }).getByRole('button', { name: '原批次 ↗' }).click()
  await expect(page).toHaveURL(/#trades\?tab=imports&batch_id=/)
  await expect(reviewDialog).toBeVisible()

  // Retract batch -> close modal -> confirm retracted trade visible under batch!
  await reviewDialog.getByRole('button', { name: '撤销批次' }).click()
  await reviewDialog.getByRole('button', { name: '确认撤销该批次' }).click()
  await expect(reviewDialog).toBeHidden()
  await expect(page.getByText('批次已撤销')).toBeVisible()
  const retractedRow = page.locator('.batch-list > div', { hasText: 'b2_trace.csv' }).first()
  await retractedRow.getByRole('button', { name: '查看交易记录' }).click()
  await expect(page.locator('tbody tr', { hasText: 'TSLA' })).toContainText('已撤销')

  // Upload a SECOND batch left in review so Overview shows the clickable pending-bill todo!
  await page.getByRole('tab', { name: /导入批次/ }).click()
  const pendingCsv = csvBuffer([
    ['b2-pend-1', '2026-10-12T10:00:00', 'BUY', 'NVDA', 'USD', '1', '120', '1', 'USD'],
  ])
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'b2_pending.csv',
    mimeType: 'text/csv',
    buffer: pendingCsv,
  })
  await expect(reviewDialog).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(reviewDialog).toBeHidden()

  // 4. Trade booking (normal buy + revert) & in-transit action (visible on Overview todo + settle)
  await page.getByRole('tab', { name: /交易记录/ }).click()
  await page.getByRole('button', { name: '记一笔交易' }).click()
  const picker = page.getByRole('dialog', { name: '选择标的记一笔交易' })
  await expect(picker).toBeVisible()
  await picker.getByRole('button', { name: '记一笔' }).first().click()

  const actionModal = page.getByRole('dialog', { name: 'AAPL 加/减仓记录' })
  await expect(actionModal).toBeVisible()
  await actionModal.locator('input[type="number"]').first().fill('1')
  await actionModal.locator('input[type="number"]').nth(1).fill('200')
  await actionModal.locator('button[type="submit"][form="position-action-form"]').click()
  await expect(actionModal).toBeHidden()
  await expect(page.locator('tbody tr', { hasText: 'AAPL' }).first()).toBeVisible()

  // Revert the manual AAPL action
  await page.locator('tbody tr', { hasText: 'AAPL' }).first().getByRole('button', { name: '撤销' }).click()
  await page.locator('tbody tr', { hasText: 'AAPL' }).first().getByRole('button', { name: '确认撤销' }).click()
  await expect(page.getByText(/已撤销操作 AAPL/)).toBeVisible()

  // Create an in-transit buy action via API (deterministic across forms) & confirm Overview todo -> filtered view -> settle!
  const transitRes = await request.post(`${API_URL}/api/position-actions`, {
    data: {
      asset_key: 'stock:US:USD:AAPL',
      symbol: 'AAPL',
      currency: 'USD',
      asset_type: 'stock',
      market: 'US',
      market_symbol: 'AAPL',
      action_type: 'buy_external',
      occurred_at: '2026-12-20T14:00:00+08:00',
      quantity: '1',
      price: '205',
      amount: '205',
      fee: '0',
      settlement_status: 'in_transit',
      note: 'b2_in_transit_test',
    },
  })
  expect(transitRes.ok(), await transitRes.text()).toBeTruthy()

  // Verify Overview shows NO full holdings table, shows currency card, live chart container & clickable todos!
  await page.goto('/#overview')
  await expect(page.getByRole('region', { name: '待办与提醒' })).toBeVisible()
  await expect(page.locator('.overview-todo-chip', { hasText: '1 份账单待核对' })).toBeVisible()
  await expect(page.locator('.overview-todo-chip', { hasText: '1 笔在途交易' })).toBeVisible()
  await expect(page.locator('.content table')).toHaveCount(0)
  await expect(page.getByText('资产分布')).toBeVisible()

  // Click in-transit todo -> jumps to filtered `#trades?status=in_transit` -> settle it!
  await page.locator('.overview-todo-chip', { hasText: '1 笔在途交易' }).click()
  await expect(page).toHaveURL(/#trades\?status=in_transit$/)
  const transitRow = page.locator('tbody tr', { hasText: 'b2_in_transit_test' }).first()
  await expect(transitRow).toBeVisible()
  await transitRow.getByRole('button', { name: '确认到账' }).click()
  await transitRow.getByRole('button', { name: '确认已交收' }).click()
  await expect(page.getByText(/已确认在途记录 AAPL 到账\/交收/)).toBeVisible()

  // 4b. Cold reload on `#trades` with pending bill MUST display `pendingBatches` badge on nav & tab!
  await page.goto('/#trades')
  await page.reload()
  await expect(page.locator('aside nav button', { hasText: '交易管理' }).locator('em')).toHaveText('1')
  await expect(page.getByRole('tab', { name: /导入批次/ }).locator('.tab-badge')).toHaveText('1')

  // 5. DCA tab real usability: open `#trades?tab=dca`, create plan, verify listed, toggle & delete
  await page.goto('/#trades?tab=dca')
  await expect(page.getByText('定投计划与待确认队列')).toBeVisible()
  await page.getByRole('button', { name: /全部计划与新建/ }).click()
  await page.getByRole('button', { name: /创建定投计划|新建定投计划|保存定投计划/ }).click()
  await expect(page.getByText(/已创建.*定投计划/)).toBeVisible()
  // Creating a plan switches back to `pending`; re-open `全部计划与新建` to pause & delete it!
  await page.getByRole('button', { name: /全部计划与新建/ }).click()
  await page.getByRole('button', { name: '暂停' }).first().click()
  await expect(page.getByText('已暂停', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '删除计划' }).first().click()
  await expect(page.getByText(/已删除.*定投计划/)).toBeVisible()

  // 6. Settings 3 tabs, on-demand `/api/system/v3-parity` & Escape modal close
  parityRequests = 0
  await page.goto('/#settings')
  await expect(page.getByRole('tab', { name: '常规与数据' })).toBeVisible()
  expect(parityRequests).toBe(0)

  // Open & close 基金估值代理 modal via Escape
  await page.getByRole('button', { name: /添加代理/ }).click()
  const proxyDialog = page.getByRole('dialog', { name: '添加基金估值代理' })
  await expect(proxyDialog).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(proxyDialog).toBeHidden()

  // Open & close 手工补价 modal via Escape (also verifies direct `#settings` cold reload populates quick holdings!)
  await page.reload()
  await expect(page.getByRole('tab', { name: '常规与数据' })).toBeVisible()
  await page.getByRole('button', { name: /手工补价/ }).click()
  const quoteDialog = page.getByRole('dialog', { name: '手工补价' })
  await expect(quoteDialog).toBeVisible()
  await expect(quoteDialog.getByLabel('从当前持仓快速填入')).toContainText('AAPL')
  await page.keyboard.press('Escape')
  await expect(quoteDialog).toBeHidden()

  // Audit tab still fires 0 v3-parity calls
  await page.getByRole('tab', { name: '操作记录' }).click()
  await expect(page).toHaveURL(/#settings\?tab=audit$/)
  expect(parityRequests).toBe(0)

  // Diagnostics tab fires v3-parity on demand!
  await page.getByRole('tab', { name: '系统诊断' }).click()
  await expect(page).toHaveURL(/#settings\?tab=diagnostics$/)
  await expect.poll(() => parityRequests).toBeGreaterThanOrEqual(1)

  // 7. Calendar loads independently without hitting `/api/dashboard/`
  trackCalendarDash = true
  dashboardRequestsOnCalendar = 0
  await page.goto('/#calendar')
  await expect(page.getByRole('heading', { name: '收益日历' })).toBeVisible()
  trackCalendarDash = false
  expect(dashboardRequestsOnCalendar).toBe(0)

  // 8. Slow request resilience on `/api/trades/unified` (fresh reload bypasses cache)
  await page.route('**/api/trades/unified?**', async (route) => {
    await new Promise((r) => setTimeout(r, 700))
    await route.continue()
  })
  await page.goto('/#trades')
  await page.reload()
  await expect(page.getByText('正在加载统一交易记录…')).toBeVisible()
  await expect(page.locator('tbody tr', { hasText: 'b2_in_transit_test' })).toBeVisible()
  await page.unroute('**/api/trades/unified?**')

  // 9. 390px narrow screen horizontal overflow check across every primary page
  await page.setViewportSize({ width: 390, height: 844 })
  for (const route of ['#overview', '#positions', '#trades', '#trades?tab=imports', '#trades?tab=dca', '#calendar', '#settings']) {
    await page.goto(`/${route}`)
    await page.waitForTimeout(300)
    const overflow = await page.evaluate(() => ({
      sw: document.documentElement.scrollWidth,
      iw: window.innerWidth,
    }))
    expect(overflow.sw, `Horizontal overflow on ${route}: ${overflow.sw} > ${overflow.iw}`).toBeLessThanOrEqual(
      overflow.iw + 1,
    )
  }

  // 10. Confirm zero requests ever touched forbidden daily ports & zero unexpected 4xx/5xx API responses!
  expect(forbiddenHits, `Forbidden daily ports hit: ${forbiddenHits.join(', ')}`).toEqual([])
  expect(badApiResponses, `Unexpected >=400 API responses: ${badApiResponses.join(', ')}`).toEqual([])
})
