import { defineConfig } from '@playwright/test'

const FORBIDDEN_PORTS = new Set(['8000', '5173', '55432', '56329'])

function requireIsolatedUrl(envName: string): string {
  const raw = process.env[envName]?.trim()
  if (!raw) {
    throw new Error(
      `[B0-E2E] Refusing to run without explicit ${envName}. Use scripts/run_b0_playwright.py to launch an isolated stack.`,
    )
  }
  const u = new URL(raw)
  if (!['127.0.0.1', 'localhost'].includes(u.hostname)) {
    throw new Error(`[B0-E2E] ${envName} must point to loopback only, got: ${raw}`)
  }
  const port = u.port || (u.protocol === 'https:' ? '443' : '80')
  if (FORBIDDEN_PORTS.has(port)) {
    throw new Error(`[B0-E2E] Refusing forbidden daily/reserved port ${port} in ${envName}: ${raw}`)
  }
  return raw
}

const webUrl = requireIsolatedUrl('B0_WEB_URL')
requireIsolatedUrl('B0_API_URL')

export default defineConfig({
  testDir: '.',
  testMatch: /b0_bill_protection\.spec\.ts/,
  timeout: 60_000,
  retries: 0,
  workers: 1,
  use: {
    baseURL: webUrl,
    channel: (process.env.PLAYWRIGHT_CHANNEL as 'msedge' | 'chrome' | undefined) || 'msedge',
    headless: true,
    viewport: { width: 1440, height: 900 },
  },
})
