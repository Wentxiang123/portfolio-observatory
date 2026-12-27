import { expect, test } from '@playwright/test'

test('M2: upload a synthetic fill, inspect its original and follow extraction', async ({ page }) => {
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  const readiness = page.waitForResponse('**/api/ingestion/ocr/status')
  await page.goto('/#trades?tab=imports')
  const panel = page.getByRole('region', { name: '图片与扫描PDF导入包' })
  await expect(panel).toBeVisible()
  await page.getByLabel('新建图片包名称').fill('M2合成测试包')
  const created = page.waitForResponse('**/api/ingestion/packages')
  await page.getByRole('button', { name: '新建图片/扫描包' }).click()
  const { id } = await (await created).json()
  const source = '**/api/ingestion/sources/' + id
  const start = page.getByRole('button', { name: /封包识别|开始识别/ })
  await expect(start).toBeDisabled()

  const [encoded, continuation] = await page.evaluate(() => {
    const canvas = document.createElement('canvas')
    canvas.width = 1540
    canvas.height = 240
    const ctx = canvas.getContext('2d')!
    ctx.fillStyle = 'white'
    ctx.fillRect(0, 0, canvas.width, canvas.height)
    ctx.fillStyle = 'black'
    ctx.font = '34px Arial'
    ctx.fillText('Trade confirmation', 30, 60)
    ctx.fillText('2026-11-20 10:00:00-05:00 BUY DEMO 100 @ 12.34 fee 1.25 USD', 30, 150)
    const first = canvas.toDataURL().split(',')[1]
    ctx.fillText('Page 2', 1100, 60)
    return [first, canvas.toDataURL().split(',')[1]]
  })
  const original = page.waitForResponse(source + '/attachments/*/original')
  await page.locator('input[type=file][multiple][accept*=".png"]').setInputFiles({
    name: 'demo-fill.png', mimeType: 'image/png', buffer: Buffer.from(encoded, 'base64'),
  })
  const response = await original
  expect(response.headers()['content-type']).toContain('image/png')
  expect(response.headers()['x-content-type-options']).toBe('nosniff')
  await expect(page.getByRole('img', { name: 'demo-fill.png' })).toBeVisible()
  const submitted = page.waitForResponse(source + '/extract')
  await start.click()
  expect((await submitted).status()).toBe(202)
  await expect(page.getByLabel('OCR 识别进度')).toContainText(/1\s*\/\s*1|人工核对/, { timeout: 80000 })
  const ready = (await (await readiness).json()).weights_available
  if (ready) {
    const row = page.getByRole('row').filter({ hasText: 'DEMO' }).first()
    await expect(row).toContainText('BUY', { timeout: 10000 })
    await row.getByRole('button', { name: '原图定位' }).click()
    await expect(page.getByLabel('原图回看与框选高亮').locator('svg rect')).toBeVisible()
  }
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(page.getByRole('img', { name: 'demo-fill.png' })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391)
  if (ready) {
    await page.setViewportSize({ width: 1366, height: 900 })
    const uploaded = page.waitForResponse(source + '/attachments')
    await page.locator('input[type=file][multiple][accept*=".png"]').setInputFiles({
      name: 'continuation.png', mimeType: 'image/png', buffer: Buffer.from(continuation, 'base64'),
    })
    expect((await uploaded).ok()).toBeTruthy()
    await expect(page.getByText('continuation.png', { exact: false }).first()).toBeVisible()
    await start.click()
    const overlap = page.getByLabel('多图重叠并排裁决')
    await expect(overlap.locator('svg rect')).toHaveCount(2, { timeout: 60000 })
    const resolved = page.waitForResponse(source + '/overlaps/resolve')
    await overlap.getByRole('button', { name: '同一行' }).click()
    expect((await resolved).ok()).toBeTruthy()
  }
  expect(errors).toEqual([])
})
