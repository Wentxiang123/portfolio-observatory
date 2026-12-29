import { expect, test } from '@playwright/test'
import { execFileSync } from 'node:child_process'
import path from 'node:path'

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

test('H3 calendar shares the coverage snapshot with attribution', async ({ page }) => {
  await page.goto('/#calendar')
  const coverageResponse = page.waitForResponse('**/api/analytics/coverage?**')
  const attributionResponse = page.waitForResponse('**/api/analytics/attribution?**')
  await page.getByRole('button', { name: '查询原币对账' }).click()
  const coverage = await (await coverageResponse).json()
  const attribution = await attributionResponse
  expect(coverage.snapshot_id).toBeTruthy()
  expect(new URL(attribution.url()).searchParams.get('snapshot_id')).toBe(coverage.snapshot_id)
  expect((await attribution.json()).snapshot_id).toBe(coverage.snapshot_id)
  await expect(page.getByText(`覆盖 ${coverage.coverage.covered_days}/${coverage.coverage.expected_days} 天`)).toBeVisible()
})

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
  await batchRow.getByRole('button', { name: '复盘 2026-10' }).click()
  await expect(page.getByRole('region', { name: '旧批次复盘聚焦' })).toBeVisible()
  const legacyParams = new URLSearchParams(new URL(page.url()).hash.split('?')[1])
  expect(legacyParams.get('month')).toBe('2026-10')
  expect(legacyParams.get('currency')).toBe('USD')
  expect(legacyParams.has('focus_group_id')).toBe(false)
  const legacyBatch = legacyParams.get('focus_batch_id')
  expect(legacyBatch).toBeTruthy()
  const legacyCard = page.getByRole('region', { name: /重点交易/ })
  await expect(legacyCard).toContainText('TSLA')
  await expect(legacyCard).toContainText('本次导入')
  await page.goBack()
  await expect(page).toHaveURL(/#trades\?tab=imports$/)
  await batchRow.getByRole('button', { name: '查看交易记录' }).click()
  await expect(page).toHaveURL(/#trades\?batch_id=/)
  expect(new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('batch_id')).toBe(legacyBatch)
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
  for (const route of ['#overview', '#positions', '#trades', '#trades?tab=imports', '#trades?tab=dca', '#analytics', '#analytics?tab=review', '#news', '#calendar', '#settings']) {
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

  // 9b. A5 Look-through, Multi-Asset Scenario & 250-day Volatility panels visible in `#analytics` (组合透视)
  await page.setViewportSize({ width: 1280, height: 844 })
  await page.goto('/#analytics')
  await expect(page.getByRole('region', { name: '成分穿透与代理关联' })).toBeVisible({ timeout: 20_000 })
  await expect(page.getByRole('region', { name: '多资产情景模拟' })).toBeVisible()
  await expect(page.getByRole('region', { name: '波动背景' })).toBeVisible()
  await page.getByRole('button', { name: '运行多资产情景测算' }).click()
  await expect(page.getByText('组合预计变动金额')).toBeVisible()

  // 10. Confirm zero requests ever touched forbidden daily ports & zero unexpected 4xx/5xx API responses!
  expect(forbiddenHits, `Forbidden daily ports hit: ${forbiddenHits.join(', ')}`).toEqual([])
  expect(badApiResponses, `Unexpected >=400 API responses: ${badApiResponses.join(', ')}`).toEqual([])
})

test('A1 period review: SGOV 2.57 drill-down, missing day price gap, revoked batch invalidation & zero dashboard calls', async ({
  page,
}) => {
  const dbUrl = process.env.B2_DB_URL?.trim()
  const pyBin = process.env.B2_PY?.trim()
  if (!dbUrl || !pyBin) {
    throw new Error('[A1-E2E] Missing isolated B2_DB_URL / B2_PY from run_b2_playwright.py')
  }
  const apiDir = path.resolve(process.cwd(), '../../services/api')

  const runDbHelper = (mode: 'seed' | 'drop_day15' | 'revoke_batch' | 'foreign_fee') => {
    const script = `
import os, sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4
from app import db, pnl_calendar

owner = 'b2_e2e_owner'
mode = sys.argv[1]
if mode == 'seed':
    total = Decimal('1000')
    with db.Session.begin() as s:
        lv = s.get(db.Setting, f'ledger:{owner}')
        cur_v = int((lv.value or {}).get('n', 0)) + 1 if lv and isinstance(lv.value, dict) else 7
        if lv:
            lv.value = {'n': cur_v}
        else:
            s.add(db.Setting(key=f'ledger:{owner}', value={'n': cur_v}))
        acct_id = 'a1_sgov_acct'
        batch_id = 'a1_sgov_batch'
        if not s.get(db.Account, acct_id):
            s.add(db.Account(id=acct_id, owner_id=owner, name='IBKR USD', platform='IBKR', currency='USD'))
        if not s.get(db.Batch, batch_id):
            s.add(db.Batch(id=batch_id, owner_id=owner, account_id=acct_id, filename='sgov_nov_2026.csv',
                           sha256='a1_' + uuid4().hex, storage_key='sgov_nov_2026.csv', status='committed', version=1, payload={}))
        for sid, dt, kind, sym, qty, px, fee, ev in [
            ('a1-sgov-open', datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc), 'OPENING', 'USD', Decimal('1000'), Decimal('1'), Decimal('0'), {}),
            ('a1-sgov-buy', datetime(2026, 11, 3, 2, 0, tzinfo=timezone.utc), 'BUY', 'SGOV', Decimal('5'), Decimal('100'), Decimal('1'), {}),
            ('a1-sgov-div', datetime(2026, 11, 15, 2, 0, tzinfo=timezone.utc), 'DIVIDEND', 'USD', Decimal('4.20'), Decimal('1'), Decimal('0'), {'related_symbol': 'SGOV', 'sub_kind': 'dividend'}),
            ('a1-sgov-tax', datetime(2026, 11, 16, 2, 0, tzinfo=timezone.utc), 'FEE', 'USD', Decimal('0.63'), Decimal('1'), Decimal('0'), {'related_symbol': 'SGOV', 'sub_kind': 'withholding_tax'}),
        ]:
            s.add(db.Event(id=str(uuid4()), owner_id=owner, account_id=acct_id, batch_id=batch_id, source_id=sid,
                           occurred_at=dt, kind=kind, symbol=sym, currency='USD', quantity=qty, price=px,
                           fee=fee, fee_currency='USD', active=1, evidence=ev))
        for idx in range(30):
            d = date(2026, 11, 1) + timedelta(days=idx)
            net = Decimal({3: '-1', 15: '4.20', 16: '-0.63'}.get(d.day, '0'))
            doc = {
                'schema': 3, 'currency': 'USD', 'date': d.isoformat(), 'timezone': 'Asia/Shanghai',
                'status': 'final', 'calculation_version': 2, 'ledger_version': cur_v,
                'is_estimated': False, 'is_provisional': False, 'missing_count': 0,
                'cash_conflict': False, 'settlement_allowed': True,
                'opening_total': str(total), 'closing_total': str(total + net),
                'net_flow': '0', 'net_pnl': str(net), 'pnl': '0', 'unattributed_pnl': '0',
                'ledger_components': {
                    'trade_fees': '1' if d.day == 3 else '0',
                    'dividends': '4.20' if d.day == 15 else '0',
                    'standalone_fees': '0.63' if d.day == 16 else '0',
                    'withholding_tax': '0.63' if d.day == 16 else '0',
                    'opening_cash': '0',
                },
                'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'status': 'ok', 'pnl': '0'}],
            }
            k = pnl_calendar.day_setting_key(owner, 'USD', d.isoformat())
            row = s.get(db.Setting, k)
            if row:
                row.value = doc
            else:
                s.add(db.Setting(key=k, value=doc))
            total += net
elif mode == 'drop_day15':
    k = pnl_calendar.day_setting_key(owner, 'USD', '2026-11-15')
    with db.Session.begin() as s:
        row = s.get(db.Setting, k)
        row.value = {
            **row.value,
            'status': 'missing', 'missing_count': 1, 'net_pnl': None,
            'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'status': 'missing', 'error': '缺价'}],
        }
elif mode == 'revoke_batch':
    k = pnl_calendar.day_setting_key(owner, 'USD', '2026-11-15')
    with db.Session.begin() as s:
        lv = s.get(db.Setting, f'ledger:{owner}')
        cur_v = int((lv.value or {}).get('n', 7))
        # Restore day 15 at old version, then bump ledger_version to simulate batch retraction!
        row = s.get(db.Setting, k)
        row.value = {
            **row.value,
            'status': 'final', 'missing_count': 0, 'net_pnl': '4.20', 'ledger_version': cur_v,
            'assets': [{'asset_key': 'stock:US:USD:SGOV', 'symbol': 'SGOV', 'status': 'ok', 'pnl': '0'}],
        }
        lv.value = {'n': cur_v + 1}
elif mode == 'foreign_fee':
    with db.Session.begin() as s:
        trade = s.query(db.Event).filter_by(owner_id=owner, source_id='a1-sgov-buy').one()
        trade.fee = Decimal('80')
        trade.fee_currency = 'HKD'
        lv = s.get(db.Setting, f'ledger:{owner}')
        lv.value = {'n': lv.value['n'] + 1}
`
    execFileSync(pyBin, ['-c', script, mode], {
      cwd: apiDir,
      env: { ...process.env, DATABASE_URL: dbUrl, PYTHONPATH: apiDir },
      stdio: 'pipe',
    })
  }

  runDbHelper('seed')

  let dashboardRequests = 0
  page.on('request', (req) => {
    try {
      const u = new URL(req.url())
      if (u.pathname.startsWith('/api/dashboard/')) dashboardRequests += 1
    } catch {
      // ignore
    }
  })

  // 1. Open `#analytics?tab=review&month=2026-11&currency=USD` directly (0 dashboard requests!)
  await page.setViewportSize({ width: 1280, height: 844 })
  await page.goto('/#analytics?tab=review&month=2026-11&currency=USD')
  await expect(page.getByRole('heading', { name: '单币种月度区间复盘' })).toBeVisible({ timeout: 20_000 })
  await expect(page.getByText(/统计范围：全组合/)).toBeVisible()
  await expect(page.getByText('覆盖 30/30 天', { exact: true })).toBeVisible()
  await expect(page.getByText('完整对平')).toBeVisible()
  await expect(page.getByRole('region', { name: '区间绩效与回撤' })).toBeVisible()
  await expect(page.getByRole('region', { name: '周期复盘摘要' })).toBeVisible()
  const behaviorSection = page.getByRole('region', { name: '账单行为体检' })
  await expect(behaviorSection).toBeVisible()
  await expect(behaviorSection).toContainText('FIFO')
  await expect(behaviorSection).toContainText('已执行 1 笔')
  await expect(behaviorSection).toContainText('手动 1 / 定投 0')
  expect(dashboardRequests).toBe(0)

  // 2. Click 区间净损益 (+2.57) -> inspect commission, dividend, withholding tax & SGOV trade evidence
  const pnlBtn = page.getByRole('button', { name: /区间净损益 \+2\.57/ })
  await expect(pnlBtn).toBeVisible()
  await pnlBtn.click()
  const drillPanel = page.getByRole('region', { name: '净损益与交易证据下钻' })
  await expect(drillPanel).toBeVisible()
  await expect(drillPanel.getByText('交易费用 1', { exact: true })).toBeVisible()
  await expect(drillPanel.getByText('分红', { exact: true }).first()).toBeVisible()
  await expect(drillPanel.getByText('withholding_tax')).toBeVisible()
  await expect(drillPanel.locator('tbody tr', { hasText: 'SGOV' }).first()).toBeVisible()

  // 2b. Natural week picker: connects to selected month (2026-11 -> 2026-11-23..2026-11-29), prev/next, cross-year & 390px
  await page.getByRole('button', { name: '按周', exact: true }).click()
  await expect(page.getByText(/2026-11-23 至 2026-11-29/)).toBeVisible()
  await expect(page.getByText('覆盖 7/7 天', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '上周' }).click()
  await expect(page.getByText(/2026-11-16 至 2026-11-22/)).toBeVisible()
  await page.getByRole('button', { name: '下周' }).click()
  await expect(page.getByText(/2026-11-23 至 2026-11-29/)).toBeVisible()
  await page.getByLabel('选择周', { exact: true }).fill('2026-01-01')
  await expect(page.getByText(/2025-12-29 至 2026-01-04/)).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  await page.waitForTimeout(150)
  const weekOverflow = await page.evaluate(() => ({
    sw: document.documentElement.scrollWidth,
    iw: window.innerWidth,
  }))
  expect(weekOverflow.sw, `Week view 390px overflow: ${weekOverflow.sw} > ${weekOverflow.iw}`).toBeLessThanOrEqual(
    weekOverflow.iw + 1,
  )
  await page.setViewportSize({ width: 1280, height: 844 })
  await page.getByRole('button', { name: '本周' }).click()
  await expect(page.getByRole('button', { name: '下周' })).toBeDisabled()
  await page.getByRole('button', { name: '按月', exact: true }).click()
  await page.getByLabel('复盘月份', { exact: true }).fill('2026-11')
  await expect(page.getByText('覆盖 30/30 天', { exact: true })).toBeVisible()

  // 3. Delete one day's price -> refresh snapshot -> shows gap (29/30), missing date, missing symbol, contiguous segments & repair links!
  runDbHelper('drop_day15')
  await page.getByRole('button', { name: '刷新快照' }).click()
  await expect(page.getByText('覆盖 29/30 天', { exact: true })).toBeVisible()
  const gapPanel = page.getByRole('region', { name: '数据缺口与补数入口' })
  await expect(gapPanel).toBeVisible()
  await expect(gapPanel).toContainText('2026-11-15')
  await expect(gapPanel).toContainText('SGOV')
  await expect(gapPanel.getByRole('button', { name: '前往收益日历重算' })).toBeVisible()
  await expect(page.getByRole('button', { name: /区间净损益 —/ })).toBeVisible()

  // 3a. Contiguous available date segments exclude day 15 and can be clicked to review cleanly; invalid custom range blocked
  const segBox = page.getByLabel('可用连续日期段')
  await expect(segBox).toBeVisible()
  const segFirstHalf = segBox.getByRole('button', { name: '2026-11-01 ~ 2026-11-14（14 天）' })
  await expect(segFirstHalf).toBeVisible()
  await expect(segBox.getByRole('button', { name: '2026-11-16 ~ 2026-11-30（15 天）' })).toBeVisible()
  await segFirstHalf.click()
  await expect(page.getByText(/2026-11-01 至 2026-11-14/)).toBeVisible()
  await expect(page.getByText('覆盖 14/14 天', { exact: true })).toBeVisible()
  await expect(page.getByText('完整对平')).toBeVisible()
  await page.getByLabel('自定义开始日期', { exact: true }).fill('2026-11-20')
  await page.getByLabel('自定义结束日期', { exact: true }).fill('2026-11-10')
  await expect(page.getByText(/开始日期不能晚于结束日期/)).toBeVisible()
  await page.getByRole('button', { name: '按月', exact: true }).click()
  await page.getByLabel('复盘月份', { exact: true }).fill('2026-11')
  await expect(page.getByText('覆盖 29/30 天', { exact: true })).toBeVisible()

  // 3b. A2 dry-run backfill preview inside gap panel (read-only, zero writes!)
  await expect(page.getByText(/风险指标尚未计算/).first()).toBeVisible()
  await expect(page.getByText(/0\s*\/\s*20 天/)).toHaveCount(0)
  const diagnostic = page.waitForResponse('**/api/analytics/backfills/preview')
  await gapPanel.getByRole('button', { name: '诊断缺口' }).click()
  const inventory = await diagnostic
  expect(inventory.request().postDataJSON().include_trial).toBe(false)
  expect((await inventory.json()).confirmation_token).toBeFalsy()
  await expect(page.getByLabel('本地缺口诊断结果')).toBeVisible()
  await expect(page.getByLabel('日线回填试算预览')).toHaveCount(0)
  await gapPanel.getByRole('button', { name: '试算日线回填' }).click()
  const previewBox = page.getByLabel('日线回填试算预览')
  await expect(previewBox).toBeVisible()
  await expect(previewBox).toContainText(/只读试算（尚?未写入）/)
  await expect(previewBox).toContainText('受影响')

  // 4. Retract batch (bump ledger_version) -> refresh snapshot -> old 2.57 summary invalidated!
  runDbHelper('revoke_batch')
  await page.getByRole('button', { name: '刷新快照' }).click()
  await expect(page.getByText('版本滞后', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: /区间净损益 —/ })).toBeVisible()
  await expect(page.getByRole('button', { name: /区间净损益 \+2\.57/ })).toHaveCount(0)
  // A stale month must never opt in to replacing fine settlements by itself.
  // Capture the payload without starting a real price-fetching job.
  const consents: boolean[] = []
  const receipts: string[] = []
  await page.route('**/api/analytics/backfills', async (route) => {
    const payload = route.request().postDataJSON()
    consents.push(payload.allow_overwrite_invalidated_fine)
    receipts.push(payload.confirmation_token)
    await route.fulfill({ status: 409, json: { detail: '测试拦截，未提交' } })
  })
  const preview = gapPanel.getByRole('button', { name: '试算日线回填' })
  await preview.click()
  const consent = gapPanel.getByRole('checkbox', { name: /允许覆盖/ })
  await expect(consent).toBeVisible()
  await expect(consent).not.toBeChecked()
  const submit = previewBox.getByRole('button', { name: /确认启动日线回填/ })
  await submit.click()
  await expect.poll(() => consents.slice()).toEqual([false])
  await expect(previewBox).toHaveCount(0)
  await preview.click()
  await expect(submit).toBeVisible()
  await consent.check()
  await expect(previewBox).toHaveCount(0)
  const retrial = page.waitForResponse('**/api/analytics/backfills/preview')
  await preview.click()
  const trial = await (await retrial).json()
  expect(trial.allow_overwrite_invalidated_fine).toBe(true)
  expect(trial.confirmation_token).toBeTruthy()
  await expect(consent).toBeChecked()
  await submit.click()
  await expect.poll(() => consents.slice()).toEqual([false, true])
  expect(receipts[1]).toBe(trial.confirmation_token)
  expect(receipts[0]).not.toBe(receipts[1])
  await expect(previewBox).toHaveCount(0)
  await consent.check()
  await page.getByRole('button', { name: '上一周期' }).click()
  await expect(page.getByLabel('复盘月份', { exact: true })).toHaveValue('2026-10')
  await page.getByRole('button', { name: '下一周期' }).click()
  await expect(page.getByText('版本滞后', { exact: true })).toBeVisible()
  if (await previewBox.isVisible()) await expect(consent).not.toBeChecked()
  await preview.click()
  await expect(consent).not.toBeChecked()
  await consent.check()
  await page.getByRole('button', { name: '刷新快照', exact: true }).first().click()
  await expect(page.getByText('版本滞后', { exact: true })).toBeVisible()
  await expect(previewBox).toHaveCount(0)
  runDbHelper('foreign_fee')
  await page.getByRole('button', { name: '刷新快照', exact: true }).first().click()
  await expect(behaviorSection.getByRole('status')).toContainText('HKD 80')
  await expect(behaviorSection.getByRole('status')).toContainText('无法可靠折算')
  await expect(behaviorSection.locator('.period-metric-tile', { hasText: '区间交易费用' }).locator('b')).toHaveText('—')
  // A suspended tab may miss the midnight timer. On resume, fetch the server's Beijing date again.
  await page.clock.setFixedTime(new Date(Date.now() + 86_400_000))
  const refreshedScopes = page.waitForResponse('**/api/analytics/scopes')
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  expect((await refreshedScopes).ok()).toBe(true)
  expect(dashboardRequests).toBe(0)
})

test('8B-Lite: current month without reconciled attribution, batch focus, replay and 390px', async ({ page }) => {
  const today = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(new Date())
  const month = today.slice(0, 7)
  await page.goto('/#trades?tab=imports')
  await page.getByLabel('账单平台来源').selectOption('moomoo')
  await page.getByLabel('账单计价币').selectOption('USD')
  await page.getByLabel('选择账单文件').setInputFiles({
    name: 'current_review.csv',
    mimeType: 'text/csv',
    buffer: csvBuffer([['current-ro', today + 'T00:00:00+08:00', 'BUY', 'NVDA', 'USD', '2', '30', '0', 'USD']]),
  })
  const dialog = page.getByRole('dialog', { name: '核对账单' })
  await dialog.getByLabel('入账模式').selectOption('record_only')
  await dialog.getByRole('button', { name: '保存核对并预览' }).click()
  await dialog.getByRole('button', { name: '确认入账' }).click()
  await expect(page).toHaveURL(/#trades$/)
  await page.getByRole('tab', { name: /导入批次/ }).click()
  const row = page.locator('.batch-list > div', { hasText: 'current_review.csv' }).first()
  // Pin only the clock-dependent coverage classification. Trades, snapshot and highlights use the isolated API.
  await page.route('**/api/analytics/coverage?**', async (route) => {
    const response = await route.fetch()
    const coverage = await response.json()
    expect(coverage.data.today_bj).toBe(today)
    coverage.data.today_pending_dates = [today]
    coverage.data.today_anomaly_dates = []
    await route.fulfill({ response, json: coverage })
  })
  const loaded = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname === '/api/agent/reviews/monthly-highlights' && url.searchParams.has('snapshot_id')
  })
  await row.getByRole('button', { name: '复盘 ' + month }).click()
  const highlightsResponse = await loaded
  expect(highlightsResponse.status()).toBe(200)
  const result = await highlightsResponse.json()
  expect(result.snapshot_id).toBe(new URL(highlightsResponse.url()).searchParams.get('snapshot_id'))
  await expect(page.getByText('今日待结算 1 天', { exact: true })).toBeVisible()
  expect(result.date_to).toBe(today)
  expect(result.attribution_reliable).toBe(false)
  expect(result.highlights[0]).toMatchObject({ symbol: 'NVDA', from_focus_import: true, source_kind: 'record_only' })
  await page.setViewportSize({ width: 390, height: 844 })
  const card = page.getByRole('region', { name: /重点交易/ })
  await expect(card).toContainText('NVDA')
  await expect(card).toContainText('仅记录')
  await expect(card).toContainText('当月归因暂不可用')
  const refresh = page.waitForResponse('**/api/agent/reviews/monthly-highlights?**')
  await card.getByRole('button', { name: '刷新重点交易' }).click()
  expect((await refresh).ok()).toBe(true)
  await card.getByRole('button', { name: /NVDA \+7 交易日回放/ }).click()
  await expect(card.getByRole('region', { name: /NVDA \+7 交易日回放详情/ })).toContainText('收盘')
  const overflow = await card.evaluate((el) =>
    Math.max(el.scrollWidth - el.clientWidth, el.getBoundingClientRect().right - innerWidth),
  )
  expect(overflow).toBeLessThanOrEqual(1)
  await card.getByRole('button', { name: '查看 NVDA 交易记录' }).click()
  await expect(page).toHaveURL(/#trades\?batch_id=/)
  expect(new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('batch_id')).toBe(result.focus_batch_id)
  await expect(page.locator('tbody tr', { hasText: 'NVDA' })).toHaveCount(1)
})

test('N1 news events: read-only event list, traceable evidence detail, safe link & 390px', async ({ page }) => {
  const dbUrl = process.env.B2_DB_URL?.trim()
  const pyBin = process.env.B2_PY?.trim()
  if (!dbUrl || !pyBin) {
    throw new Error('[N1-E2E] Missing isolated B2_DB_URL / B2_PY from run_b2_playwright.py')
  }
  const apiDir = path.resolve(process.cwd(), '../../services/api')

  const seedScript = `
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4
from app import db, news_events as ne

owner = 'b2_e2e_owner'
t1 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
t2 = datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc)
with db.Session.begin() as s:
    ni1, _ = ne.ingest_public_news_evidence(
        s,
        source='sec_edgar',
        external_id='0000320193-26-n1e2e',
        canonical_url='https://www.sec.gov/Archives/edgar/data/320193/aapl-10q-v1.htm',
        title='Apple Inc. Form 10-Q (Original)',
        summary='Original quarterly report summary.',
        published_at=t1,
        evidence_locator={'form': '10-Q', 'section': 'Item 2'},
        entity_key='stock:US:USD:AAPL',
        entity_name='Apple Inc.',
    )
    ni2, _ = ne.ingest_public_news_evidence(
        s,
        source='sec_edgar',
        external_id='0000320193-26-n1e2e',
        canonical_url='https://www.sec.gov/Archives/edgar/data/320193/aapl-10qa-v2.htm',
        title='Apple Inc. Form 10-Q/A (Amended)',
        summary='Amended footnote disclosure.',
        published_at=t2,
        evidence_locator={'form': '10-Q/A', 'section': 'Note 4'},
        entity_key='stock:US:USD:AAPL',
        entity_name='Apple Inc.',
        correction_status='amended',
    )
    ne.upsert_research_event(
        s,
        event_key='sec:aapl:10q:n1e2e',
        subject_key='stock:US:USD:AAPL',
        subject_name='Apple Inc.',
        market='US',
        currency='USD',
        event_type='filing',
        title='Apple Inc. Q3 10-Q 季报公告',
        summary='Original quarterly report summary.',
        occurred_at=t1,
        evidence_links=[(ni1.id, 'primary', True)],
    )
    ne.upsert_research_event(
        s,
        event_key='sec:aapl:10q:n1e2e',
        subject_key='stock:US:USD:AAPL',
        subject_name='Apple Inc.',
        market='US',
        currency='USD',
        event_type='filing',
        title='Apple Inc. Q3 10-Q/A 季报修订公告',
        summary='Amended footnote disclosure.',
        occurred_at=t2,
        evidence_links=[(ni2.id, 'amendment', False)],
    )
`
  execFileSync(pyBin, ['-c', seedScript], {
    cwd: apiDir,
    env: { ...process.env, DATABASE_URL: dbUrl, PYTHONPATH: apiDir },
    stdio: 'pipe',
  })

  // Track all requests to prove opening `#news`, switching tabs & viewing cached evidence make 0 external requests!
  const externalHosts: string[] = []
  page.on('request', (req) => {
    try {
      const u = new URL(req.url())
      if (u.hostname !== '127.0.0.1' && u.hostname !== 'localhost') {
        externalHosts.push(u.href)
      }
    } catch {
      // ignore non-http schemes
    }
  })

  await page.setViewportSize({ width: 1280, height: 844 })
  await page.goto('/#news')
  await expect(page.getByRole('tab', { name: /事件观察/ })).toBeVisible({ timeout: 20_000 })
  await page.getByRole('tab', { name: /事件观察/ }).click()
  await expect(page.getByRole('heading', { name: '事件列表与可追溯证据' })).toBeVisible()
  await expect(page.getByLabel('事件覆盖状态')).toContainText('自动联网抓取：已关闭')
  await expect(page.getByLabel('SEC 公告手动刷新')).toBeVisible()
  const evCard = page.locator('.news-event-card', { hasText: 'Apple Inc. Q3 10-Q/A 季报修订公告' }).first()
  await expect(evCard).toBeVisible()
  await expect(evCard).toContainText('已修订 1 次')
  await expect(evCard).toContainText('2 条证据')

  // Open event detail -> verify traceable v2 & v1 evidence + N3 exposure & observation window + safe external HTTPS link + zero unsafe script/img!
  await evCard.getByRole('button', { name: '查看事件详情与证据' }).click()
  const detailRegion = evCard.getByRole('region', { name: '研究事件详情' })
  await expect(detailRegion).toBeVisible()
  await expect(detailRegion.getByLabel('观察窗口与核验状态')).toBeVisible()
  await expect(detailRegion.getByLabel('持仓关联与去重暴露')).toBeVisible()
  await expect(detailRegion.getByLabel('持仓关联与去重暴露')).toContainText('不能解释为预期损失')
  await expect(detailRegion).toContainText('Apple Inc. Form 10-Q/A (Amended)')
  await expect(detailRegion).toContainText('Apple Inc. Form 10-Q (Original)')
  await expect(detailRegion).toContainText('替代前序证据')
  const safeLink = detailRegion.getByRole('link', { name: /核验原始公开链接/ }).first()
  await expect(safeLink).toHaveAttribute('href', /^https:\/\/www\.sec\.gov\//)
  await expect(safeLink).toHaveAttribute('rel', /noopener/)
  expect(await detailRegion.locator('script, img, iframe').count()).toBe(0)

  // Switch to N4「信源与宏观」tab -> verify macro indicators, local macro calendar, CN funds & crypto boundaries (0 external requests!)
  await page.getByRole('tab', { name: /信源与宏观/ }).click()
  await expect(page.getByRole('heading', { name: /宏观波动与利率分位/ })).toBeVisible()
  await expect(page.getByRole('heading', { name: /宏观日程/ })).toBeVisible()
  await expect(page.getByRole('heading', { name: /国内公募基金披露与底层穿透关联/ })).toBeVisible()
  await expect(page.getByRole('heading', { name: /加密资产官方入口与波动背景/ })).toBeVisible()

  // Confirm ZERO external requests were made while browsing `#news`, viewing cached evidence & N4 sources
  expect(externalHosts, `Unexpected external requests: ${externalHosts.join(', ')}`).toEqual([])

  // 390px narrow screen check on N4 sources tab & N1/N2/N3 events tab
  await page.setViewportSize({ width: 390, height: 844 })
  await page.waitForTimeout(200)
  const overflowSources = await page.evaluate(() => ({
    sw: document.documentElement.scrollWidth,
    iw: window.innerWidth,
  }))
  expect(overflowSources.sw, `N4 sources 390px overflow: ${overflowSources.sw} > ${overflowSources.iw}`).toBeLessThanOrEqual(
    overflowSources.iw + 1,
  )
  await page.getByRole('tab', { name: /事件观察/ }).click()
  await page.waitForTimeout(200)
  const overflow = await page.evaluate(() => ({
    sw: document.documentElement.scrollWidth,
    iw: window.innerWidth,
  }))
  expect(overflow.sw, `N1/N2/N3 events 390px overflow: ${overflow.sw} > ${overflow.iw}`).toBeLessThanOrEqual(
    overflow.iw + 1,
  )
})

test('08.1–08.2: IBKR mapping-only change invalidates an offline trial at 390px', async ({ page }) => {
  const dbUrl = process.env.B2_DB_URL?.trim()
  const py = process.env.B2_PY?.trim()
  if (!dbUrl || !py) throw new Error('Run with scripts/run_b2_playwright.py')
  const cwd = path.resolve(process.cwd(), '../../services/api')
  const fixture = (mode: 'seed' | 'remap') => execFileSync(py, ['-c', `
import sys
from datetime import datetime, timezone
from uuid import uuid4
from app import db
owner, acct = 'b2_e2e_owner', 'step08_ibkr'
with db.Session.begin() as s:
    if sys.argv[1] == 'remap':
        inst = s.query(db.Instrument).filter_by(owner_id=owner, account_id=acct, symbol='BRK B').one()
        inst.provider_symbol = 'BRK-X'
        inst.mapping_revision += 1
    else:
        s.add(db.Account(id=acct, owner_id=owner, name='IBKR 08', platform='IBKR', currency='USD'))
        s.add(db.Instrument(owner_id=owner, account_id=acct, symbol='BRK B', currency='USD',
                            asset_type='stock', market='US', provider_symbol='BRK-B', enabled=1))
        bid = str(uuid4())
        s.add(db.Batch(id=bid, owner_id=owner, account_id=acct, filename='step08.csv',
                       sha256=uuid4().hex, storage_key='step08.csv', status='committed', version=1, payload={}))
        for day, kind, sym, qty, px in [(1,'OPENING','USD',1000,1), (6,'BUY','BRK B',1,400)]:
            s.add(db.Event(id=str(uuid4()), owner_id=owner, account_id=acct, batch_id=bid,
                           source_id='step08_'+kind, occurred_at=datetime(2026,4,day,14,tzinfo=timezone.utc),
                           kind=kind, symbol=sym, currency='USD', quantity=qty, price=px,
                           fee=0, fee_currency='USD', active=1, evidence={}))
        key = 'ledger:'+owner
        row = s.get(db.Setting, key)
        s.merge(db.Setting(key=key, value={'n': (row.value.get('n',0) if row else 0)+1}))
`, mode], { cwd, env: { ...process.env, DATABASE_URL: dbUrl, PYTHONPATH: cwd } })
  fixture('seed')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.route('**/api/analytics/backfills', async route => {
    const body = route.request().postDataJSON()
    if (body.fetch_prices !== false || body.allow_overwrite_invalidated_fine) return route.abort()
    await route.continue()
  })
  await page.goto('/#analytics?tab=review&month=2026-04&currency=USD')
  const gap = page.getByRole('region', { name: '数据缺口与补数入口' })
  await gap.getByLabel(/允许联网补拉/).uncheck()
  const trial = gap.getByRole('button', { name: '试算日线回填', exact: true })
  const health = page.getByLabel('数据健康与待办中心')
  const account = health.getByLabel('逐账户健康状态').locator(':scope > div').filter({ hasText: 'IBKR 08' })
  await expect(account).toContainText('账单截止日未知')
  await expect(account).toContainText('BRK B')
  await expect(account).toContainText('缺价')
  const issued = page.waitForResponse('**/api/analytics/backfills/preview')
  await account.getByRole('button', { name: /试算/ }).click()
  const req = (await issued).request().postDataJSON()
  expect(req).toMatchObject({ from: '2026-04-06', to: '2026-04-30', currency: 'USD', fetch_prices: false })
  const box = page.getByLabel('日线回填试算预览')
  await expect(box).toContainText('BRK-B')
  for (const panel of [health, box]) {
    const overflow = await panel.evaluate(el => {
      const right = el.getBoundingClientRect().right
      const outside = Array.from(el.querySelectorAll('*')).filter(n => n.getBoundingClientRect().right > right)
      return { px: el.scrollWidth - el.clientWidth, name: el.getAttribute('aria-label'),
        nodes: outside.slice(0, 3).map(n => [n.tagName, n.className, n.textContent?.slice(0, 50)]) }
    })
    expect.soft(overflow.px, JSON.stringify(overflow)).toBeLessThanOrEqual(1)
  }
  fixture('remap')
  const refused = page.waitForResponse('**/api/analytics/backfills')
  await box.getByRole('button', { name: /确认启动日线回填/ }).click()
  expect((await refused).status()).toBe(409)
  await expect(gap).toContainText(/重新试算/)
  await trial.click()
  await expect(box).toContainText('BRK-X')
  await expect(box).not.toContainText('BRK-B')
})

test('08.4–08.5: cached holding estimate stays separate from actual P&L at 390px', async ({ page }) => {
  const dbUrl = process.env.B2_DB_URL?.trim()
  const py = process.env.B2_PY?.trim()
  if (!dbUrl || !py) throw new Error('Run with scripts/run_b2_playwright.py')
  const cwd = path.resolve(process.cwd(), '../../services/api')
  execFileSync(py, ['-c', `
from app import db, market_sessions
from app.analytics import price_evidence as pe
from datetime import datetime, date, timezone, timedelta
from decimal import Decimal
from uuid import uuid4
owner, acct, bid = 'b2_e2e_owner', 'step084', str(uuid4())
with db.Session.begin() as s:
    s.add(db.Account(id=acct, owner_id=owner, name='IBKR 084', platform='IBKR', currency='USD'))
    s.add(db.Instrument(owner_id=owner, account_id=acct, symbol='HOLD B', currency='USD',
                        asset_type='stock', market='US', provider_symbol='HOLD-B', enabled=1))
    s.add(db.Batch(id=bid, owner_id=owner, account_id=acct, filename='084.csv',
                   sha256=uuid4().hex, storage_key='084.csv', status='committed', version=1, payload={}))
    for day, kind, sym, qty, px in [(24,'OPENING','USD',1000,1), (25,'BUY','HOLD B',2,100)]:
        s.add(db.Event(id=str(uuid4()), owner_id=owner, account_id=acct, batch_id=bid,
                       source_id='step084_'+kind, occurred_at=datetime(2026,2,day,16,tzinfo=timezone.utc),
                       kind=kind, symbol=sym, currency='USD', quantity=qty, price=px,
                       fee=0, fee_currency='USD', active=1, evidence={}))
    bars = []
    d = date(2026,2,25)
    while d <= date(2026,3,31):
        session = market_sessions.get_session_bounds_utc('US', d)
        if session:
            bars.append(pe.PriceBarRecord(market='US', symbol='HOLD-B', currency='USD',
                trading_date=d, business_date_bj=d, close_price=Decimal('105' if d.month == 3 else '100'),
                price_basis='unadjusted_close', source='synthetic', is_official=True, is_estimated=False,
                available_at=session.close_utc))
        d += timedelta(days=1)
    pe.persist_price_bars(s, bars)
    key = 'ledger:'+owner
    row = s.get(db.Setting, key)
    s.merge(db.Setting(key=key, value={'n': (row.value.get('n',0) if row else 0)+1}))
`], { cwd, env: { ...process.env, DATABASE_URL: dbUrl, PYTHONPATH: cwd } })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/#analytics?tab=review&month=2026-03&currency=USD')
  await expect(page.getByRole('button', { name: /区间净损益 —/ })).toBeVisible()
  const panel = page.getByLabel('持有期估算', { exact: true })
  await expect(panel).toContainText('HOLD B')
  await expect(panel).toContainText(/\+10(?:\.0+)?\b/)
  await expect(panel).toContainText('2026-03-31')
  await expect(panel).toContainText('未知')
  await expect(page.getByRole('button', { name: /区间净损益 —/ })).toBeVisible()
  await page.goto('/#settings')
  const prep = page.getByLabel('行情与公开消息自动准备', { exact: true })
  await expect(prep).toContainText('来源未接入')
  const toggles = prep.getByRole('checkbox')
  expect(await toggles.count()).toBeGreaterThanOrEqual(6)
  await expect(prep.locator('input:checked')).toHaveCount(0)
  await expect(prep.locator('input:disabled').first()).toBeVisible()
  expect(await prep.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
  const checked = page.waitForResponse('**/api/system/auto-prep/run')
  await prep.getByRole('button', { name: '立即检查已启用来源' }).click()
  const skipped = await checked
  expect(skipped.status()).toBe(200)
  expect((await skipped.json()).executed_sources).toEqual([])
  // Only enable the local calendar. Network-backed sources must stay off.
  const calendar = prep.getByRole('checkbox', { name: /宏观日程/ })
  for (const enabled of [true, false]) {
    const saved = page.waitForResponse('**/api/system/auto-prep/sources/*')
    await calendar.click()
    const response = await saved
    expect(response.request().method()).toBe('PUT')
    expect(response.request().postDataJSON()).toEqual({ enabled })
    expect(response.status()).toBe(200)
    await expect(calendar).toBeChecked({ checked: enabled })
    await expect(prep.locator('input:checked')).toHaveCount(enabled ? 1 : 0)
  }
})

test('09: three independent IBKR reports in reverse order, account binding and cash baseline', async ({ page }) => {
  const dbUrl = process.env.B2_DB_URL?.trim()
  const py = process.env.B2_PY?.trim()
  if (!dbUrl || !py) throw new Error('Run with scripts/run_b2_playwright.py')
  const cwd = path.resolve(process.cwd(), '../../services/api')
  execFileSync(py, ['-c', `
from app import db
with db.Session.begin() as s:
    for platform in ('IBKR', 'moomoo'):
        s.add(db.Account(id='step09_'+platform, owner_id='b2_e2e_owner',
                         name=platform+' E2E 09', platform=platform, currency='USD'))
`], { cwd, env: { ...process.env, DATABASE_URL: dbUrl, PYTHONPATH: cwd } })
  const csv = (month: number, name: string) => {
    const mm = String(month).padStart(2, '0')
    const label = ['September', 'October', 'November'][month - 9]
    const start = 1000 - (month - 9) * 101
    const body = [
      'Statement,Header,Field Name,Field Value',
      'Statement,Data,BrokerName,Synthetic Interactive Brokers',
      'Statement,Data,Title,Activity Statement',
      `Statement,Data,Period,"${label} 1, 2026 - ${label} ${month === 10 ? 31 : 30}, 2026"`,
      'Account Information,Header,Field Name,Field Value',
      'Account Information,Data,Account,U0000009',
      'Account Information,Data,Base Currency,USD',
      'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code,TradeID',
      `Trades,Data,Order,Stocks,USD,TEST09,"2026-${mm}-09, 10:15:00",1,100,-100,-1,O,TEST09-${mm}`,
      'Cash Report,Header,Currency Summary,Currency,Total',
      `Cash Report,Data,Starting Cash,USD,${start}`,
      `Cash Report,Data,Ending Cash,USD,${start - 101}`,
      'Mark-to-Market Performance Summary,Header,Asset Category,Symbol,Prior Quantity,Current Quantity,Prior Price,Current Price',
      `Mark-to-Market Performance Summary,Data,Stocks,TEST09,${month - 9},${month - 8},100,100`,
      'Open Positions,Header,DataDiscriminator,Asset Category,Currency,Symbol,Quantity,Cost Price,Close Price',
      `Open Positions,Data,Summary,Stocks,USD,TEST09,${month - 8},100,100`,
    ].join('\n')
    return { name, mimeType: 'text/csv', buffer: Buffer.from(body, 'utf8') }
  }
  await page.goto('/#trades?tab=imports')
  const guide = page.getByLabel('按账户补齐导入向导')
  await guide.getByRole('button', { name: /moomoo 富途/ }).click()
  await guide.getByLabel('向导选择目标账户').selectOption('step09_moomoo')
  await expect(guide).toContainText('英文月结单')
  await guide.getByRole('button', { name: /IBKR 盈透证券/ }).click()
  await guide.getByLabel('向导选择目标账户').selectOption('step09_IBKR')
  await guide.getByRole('button', { name: /补齐正式月结单/ }).click()
  const preview = page.waitForResponse('**/api/ingestion/multi-month/preview')
  await guide.locator('input[type=file][multiple]').setInputFiles([
    csv(11, 'a.csv'), csv(10, 'b.csv'), csv(9, 'c.csv'),
  ])
  const response = await preview
  expect(response.status()).toBe(200)
  const data = await response.json()
  expect(data.ordered_items.map((v: { filename: string }) => v.filename)).toEqual(['c.csv', 'b.csv', 'a.csv'])
  expect(data.account_id).toBe('step09_IBKR')
  expect(new Set(data.ordered_items.map((v: { source_id: string }) => v.source_id)).size).toBe(3)
  expect(data.continuous_verified).toBe(false)
  const multi = guide.getByLabel('多月账单集中核对')
  await multi.getByRole('button', { name: '打开核对台' }).first().click()
  const dialog = page.getByRole('dialog', { name: '导入草稿核对台' })
  await expect(dialog).toContainText('c.csv')
  await expect(dialog.getByLabel('选择绑定账户')).toHaveValue('step09_IBKR')
  await expect(dialog.getByLabel('草稿写入模式')).toHaveValue('ledger')
  await dialog.getByLabel('草稿时间依据').selectOption('manual_override')
  await dialog.getByLabel('草稿指定时区').selectOption('America/New_York')
  await dialog.getByLabel('已核实无时区记录原时区').check()
  await dialog.getByRole('button', { name: '保存并重算' }).click()
  await dialog.getByRole('button', { name: /确认建立期初现金/ }).click()
  await dialog.getByRole('button', { name: '确认提交', exact: true }).click()
  await expect(page.getByLabel('回执账期核验摘要')).toContainText('2026-09-01 ~ 2026-09-30')
})
