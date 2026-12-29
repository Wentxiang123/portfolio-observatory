import { test, expect } from '@playwright/test'

const FORBIDDEN_PORTS = new Set(['8000', '5173', '55432', '56329'])

const IBKR_EN_SAMPLE = [
  'Statement,Header,Field Name,Field Value',
  'Statement,Data,BrokerName,Synthetic IBKR',
  'Account Information,Header,Field Name,Field Value',
  'Account Information,Data,Account,U0000009',
  'Account Information,Data,Base Currency,USD',
  'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,TradeID',
  'Trades,Data,Order,Stocks,USD,AAPL,"2026-10-06, 09:35:12",5,200,-1000,-1.25,IB-E2E-1',
  'Trades,Data,SubTotal,,Stocks,USD,AAPL,,5,,,-1.25,',
  'Trades,Data,ClosedLot,Stocks,USD,AAPL,"2026-10-06, 09:35:12",5,190,950,0,',
  'Trades,Data,Order,Equity and Index Options,USD,AAPL C200,"2026-10-07, 10:00:00",1,5,-500,-0.65,IB-E2E-OPT',
  'Trades,Data,Order,Forex,USD,EUR.USD,"2026-10-08, 11:00:00",100,1.1,-110,0,IB-E2E-FX',
  'Cash Report,Header,Currency Summary,Currency,Total',
  'Cash Report,Data,Starting Cash,USD,5000',
  'Cash Report,Data,Ending Cash,USD,3998.75',
  'Cash Report,Data,Starting Cash,Base Currency Summary,5000',
].join('\n')

const MULTI_SECTION_UNKNOWN_CSV = [
  '自定义导出表说明',
  '流水编号,发生时间点,买卖码,证券简码,结算币种,成交股数,成交价格,Amount,Total,佣金金额',
  'MAP-1,2026-10-06T10:00:00+08:00,BUY,AAPL,USD,1,200,200,201,1',
  'MAP-2,2026-10-06T11:00:00+08:00,SELL,MSFT,USD,1,400,400,399,1',
  '',
  '备注段落',
  '说明列1,说明列2',
  'note,ignored',
].join('\n')

test('M1b UI: IBKR experimental review + multi-section manual column mapping recompute & commit', async ({ page }) => {
  const consoleErrors: string[] = []
  const pageErrors: string[] = []
  const forbiddenHits: string[] = []

  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      const txt = msg.text()
      if (!/Failed to load resource.*(409|422)/.test(txt)) {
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
      // ignore
    }
  })

  await page.goto('/#trades?tab=imports')
  await expect(page.getByRole('heading', { name: '导入草稿与核对台' })).toBeVisible()

  const draftInput = page.getByLabel('上传账单为草稿')
  const dialog = page.getByRole('dialog', { name: '导入草稿核对台' })

  // 1. Upload IBKR English Activity CSV -> experimental badge, FX blocked, Options unresolved, SubTotal/Base Summary excluded
  await page.getByLabel('草稿平台提示').fill('IBKR')
  await page.getByLabel('草稿币种提示').fill('USD')
  await draftInput.setInputFiles({
    name: 'ibkr_en_e2e.csv',
    mimeType: 'text/csv',
    buffer: Buffer.from(IBKR_EN_SAMPLE, 'utf-8'),
  })
  await expect(dialog).toBeVisible()
  await expect(dialog).toContainText('ibkr_activity_csv_en')
  await expect(dialog).toContainText('实验性版式（强制人工核对）')
  await expect(dialog).toContainText('换汇配对')
  await expect(dialog.getByRole('button', { name: '确认提交' })).toBeDisabled()

  await dialog.getByRole('button', { name: '未处理' }).click()
  await expect(dialog).toContainText('Equity and Index Options')
  // Verify explicit exclude action button works on unresolved trade row
  await dialog.getByRole('button', { name: /明确排除第 \d+ 行/ }).first().click()
  await expect(dialog).toContainText('已标排除（待保存）')
  await dialog.getByRole('button', { name: '明确排除', exact: true }).click()
  await expect(dialog).toContainText('Base Currency Summary')
  await dialog.getByRole('button', { name: '关闭草稿核对台' }).click()
  await expect(dialog).toBeHidden()

  // 2. Upload multi-section custom CSV with ambiguous columns (Amount / Total) & unknown headers
  await page.getByLabel('草稿平台提示').fill('CustomMultiBroker')
  await draftInput.setInputFiles({
    name: 'custom_multi_e2e.csv',
    mimeType: 'text/csv',
    buffer: Buffer.from(MULTI_SECTION_UNKNOWN_CSV, 'utf-8'),
  })
  await expect(dialog).toBeVisible()
  await expect(dialog).toContainText('版本 v1')
  // Ambiguous columns auto-expanded the manual mapping panel!
  await expect(dialog.getByLabel('手工列映射面板')).toBeVisible()
  await expect(dialog).toContainText('歧义列')

  await dialog.getByLabel('sec_1 映射 external_ref').selectOption('流水编号')
  await dialog.getByLabel('sec_1 映射 occurred_at').selectOption('发生时间点')
  await dialog.getByLabel('sec_1 映射 kind').selectOption('买卖码')
  await dialog.getByLabel('sec_1 映射 symbol').selectOption('证券简码')
  await dialog.getByLabel('sec_1 映射 currency').selectOption('结算币种')
  await dialog.getByLabel('sec_1 映射 quantity').selectOption('成交股数')
  await dialog.getByLabel('sec_1 映射 price').selectOption('成交价格')
  await dialog.getByLabel('sec_1 映射 gross_amount').selectOption('Amount')
  await dialog.getByLabel('sec_1 映射 net_amount').selectOption('Total')
  await dialog.getByLabel('sec_1 映射 fee', { exact: true }).selectOption('佣金金额')
  await dialog.getByLabel('忽略分段 sec_2').check()

  const mapRespPromise = page.waitForResponse(
    (r) => r.url().includes('/api/ingestion/sources/') && r.url().endsWith('/mapping') && r.request().method() === 'PUT',
  )
  await dialog.getByRole('button', { name: '应用映射并从原件重算' }).click()
  const mapResp = await mapRespPromise
  expect(mapResp.status()).toBe(200)
  await expect(dialog).toContainText('版本 v2')
  await expect(dialog).toContainText('manual_mapped_table')

  // Verify 390px horizontal overflow on modal with mapping panel open
  await page.setViewportSize({ width: 390, height: 844 })
  await page.waitForTimeout(150)
  const overflowModal = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflowModal).toBeLessThanOrEqual(2)
  await page.setViewportSize({ width: 1366, height: 900 })

  // Bind explicit account & save review -> commit record_only
  await dialog.getByLabel('选择绑定账户').selectOption('ib_sub')
  await dialog.getByLabel('草稿写入模式').selectOption('record_only')
  await dialog.getByRole('button', { name: '保存并重算' }).click()
  await expect(dialog).not.toContainText('硬阻断错误')
  await expect(dialog.getByRole('button', { name: '确认提交' })).toBeEnabled()

  const commitRespPromise = page.waitForResponse(
    (r) => r.url().includes('/api/ingestion/sources/') && r.url().endsWith('/commit') && r.request().method() === 'POST',
  )
  await dialog.getByRole('button', { name: '确认提交' }).click()
  const commitResp = await commitRespPromise
  expect(commitResp.status()).toBe(200)
  const commitJson = await commitResp.json()
  expect(commitJson.committed_count).toBe(2)
  expect(commitJson.commit_group_id).toBeTruthy()
  await expect(dialog.getByRole('button', { name: '查看本次交易' })).toBeVisible()
  const highlights = page.waitForResponse((response) => {
    const url = new URL(response.url())
    return url.pathname === '/api/agent/reviews/monthly-highlights' &&
      url.searchParams.get('focus_group_id') === commitJson.commit_group_id
  })
  await dialog.getByRole('button', { name: '复盘 2026-10' }).click()
  const response = await highlights
  expect(response.status()).toBe(200)
  const result = await response.json()
  expect(result.highlights).toHaveLength(2)
  for (const trade of result.highlights) {
    expect(trade.from_focus_import).toBe(true)
    expect(trade.source_kind).toBe('record_only')
    expect(trade.selection_reasons).toEqual(expect.arrayContaining(['本次导入', '仅记录']))
    expect(trade.replays).toHaveLength(2)
  }
  const card = page.getByRole('region', { name: /重点交易/ })
  await expect(card).toContainText('AAPL')
  await expect(card).toContainText('MSFT')
  await expect(card).toContainText('本次导入')
  await expect(page).toHaveURL(/#analytics\?/)
  const reviewParams = new URLSearchParams(new URL(page.url()).hash.split('?')[1])
  expect(reviewParams.get('month')).toBe('2026-10')
  expect(reviewParams.get('currency')).toBe('USD')
  expect(reviewParams.get('tab')).toBe('review')
  expect(reviewParams.get('focus_group_id')).toBe(commitJson.commit_group_id)
  await page.goBack()
  await expect(page).toHaveURL(/#trades\?tab=imports/)
  await page.goForward()
  await expect(page).toHaveURL(new RegExp(`focus_group_id=${commitJson.commit_group_id}`))
  const focusedReceipt = page.getByRole('region', { name: '导入提交回执' })
  await expect(focusedReceipt).toBeVisible()
  await expect(page.getByLabel('复盘月份')).toHaveValue('2026-10')
  await page.getByRole('button', { name: '上一周期' }).click()
  await expect(page.getByLabel('复盘月份')).toHaveValue('2026-09')
  await expect(focusedReceipt).toBeHidden()
  await expect(page).not.toHaveURL(/focus_group_id=/)
  await expect(card).toBeVisible()
  await expect(card).not.toContainText(/AAPL|MSFT|本次导入/)

  expect(forbiddenHits).toEqual([])
  expect(pageErrors).toEqual([])
  expect(consoleErrors).toEqual([])
})

test('H1: confirm an IBKR opening balance and review dividend attribution without committing', async ({ page }) => {
  const sample = [
    'Statement,Header,Field Name,Field Value',
    'Statement,Data,BrokerName,Interactive Brokers',
    'Statement,Data,Period,"November 1, 2026 - November 30, 2026 EST"',
    'Account Information,Header,Field Name,Field Value',
    'Account Information,Data,Account,U8888001',
    'Account Information,Data,Base Currency,USD',
    'Cash Report,Header,Currency Summary,Currency,Total',
    'Cash Report,Data,Starting Cash,USD,1000',
    'Cash Report,Data,Ending Cash,USD,502.57',
    'Trades,Header,DataDiscriminator,Asset Category,Currency,Symbol,Date/Time,Quantity,T. Price,Proceeds,Comm/Fee,Code,TradeID',
    'Trades,Data,Order,ETFs,USD,SGOV,"2026-11-03, 09:35:00",5,100,-500,-1.00,O,T-SGOV-1',
    'Dividends,Header,Currency,Date,Description,Amount',
    'Dividends,Data,USD,2026-11-15,SGOV(US46436E7186) Cash Dividend USD 0.84 per Share,4.20',
    'Withholding Tax,Header,Currency,Date,Description,Amount,Code',
    'Withholding Tax,Data,USD,2026-11-16,SGOV(US46436E7186) Cash Dividend - US Tax,-0.63,',
  ].join('\n')
  await page.goto('/#trades?tab=imports')
  await page.getByLabel('草稿平台提示').fill('IBKR')
  await page.getByLabel('草稿币种提示').fill('USD')
  await page.getByLabel('上传账单为草稿').setInputFiles({
    name: 'sgov_opening.csv', mimeType: 'text/csv', buffer: Buffer.from(sample),
  })
  const dialog = page.getByRole('dialog', { name: '导入草稿核对台' })
  await dialog.getByLabel('选择绑定账户').selectOption('ib_main')
  await dialog.getByLabel('草稿写入模式').selectOption('ledger')
  await dialog.getByLabel('草稿时间依据').selectOption('manual_override')
  await dialog.getByLabel('草稿指定时区').selectOption('America/New_York')
  await dialog.getByLabel('已核实无时区记录原时区').check()
  await dialog.getByLabel(/行交易动机/).fill('long_term')
  await expect(dialog.getByLabel(/行关联代码/).first()).toHaveValue('SGOV')
  await dialog.getByRole('button', { name: /纯日期现金流按结算日/ }).click()
  const submit = dialog.getByRole('button', { name: '确认提交' })
  const seed = dialog.getByRole('button', { name: /确认建立期初现金/ })
  await expect(seed).toBeEnabled()
  await expect(submit).toBeDisabled()
  await seed.click()
  await expect(submit).toBeEnabled()
  await expect(seed).toHaveCount(0)
  await expect(dialog).toContainText('预计期末 502.57')
  await expect(dialog.getByLabel(/行交易动机/)).toHaveValue('long_term')
})
