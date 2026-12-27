import { defineConfig } from '@playwright/test'

const FORBIDDEN_PORTS = new Set(['8000', '5173', '55432', '56329'])

function requireIsolatedUrl(envName: string): string {
  const raw = process.env[envName]?.trim()
  if (!raw) {
    throw new Error(
      `[M1b-E2E] Refusing to run without explicit ${envName}. Use scripts/run_m1b_playwright.py to launch an isolated stack.`,
    )
  }
  const u = new URL(raw)
  if (!['127.0.0.1', 'localhost'].includes(u.hostname)) {
    throw new Error(`[M1b-E2E] ${envName} must point to loopback only, got: ${raw}`)
  }
  const port = u.port || (u.protocol === 'https:' ? '443' : '80')
  if (FORBIDDEN_PORTS.has(port)) {
    throw new Error(`[M1b-E2E] Refusing forbidden daily/reserved port ${port} in ${envName}: ${raw}`)
  }
  return raw
}

const webUrl = requireIsolatedUrl('M1B_WEB_URL')
requireIsolatedUrl('M1B_API_URL')

export default defineConfig({
  testDir: '.',
  testMatch: /(?:m1b_ingestion|m2_packages)\.spec\.ts/,
  timeout: 120_000,
  retries: 0,
  workers: 1,
  use: {
    baseURL: webUrl,
    channel: (process.env.PLAYWRIGHT_CHANNEL as 'msedge' | 'chrome' | undefined) || 'msedge',
    headless: true,
    viewport: { width: 1366, height: 900 },
  },
})
