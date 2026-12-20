import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

function readAppVersion(): string {
  try {
    const raw = readFileSync(resolve(import.meta.dirname, '../../VERSION'), 'utf-8').trim()
    if (raw) return raw
  } catch {
    // fallback below
  }
  return '2.0.0'
}

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  define: {
    __APP_VERSION__: JSON.stringify(readAppVersion()),
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    cors: false,
    proxy: { '/api': 'http://127.0.0.1:8000' },
  },
  preview: {
    host: '127.0.0.1',
    port: 4173,
    strictPort: true,
  },
  build: {
    rolldownOptions: {
      output: {
        manualChunks(id: string) {
          if (id.includes('node_modules/echarts') || id.includes('node_modules/zrender')) {
            return 'vendor-echarts'
          }
          if (id.includes('node_modules/lightweight-charts')) {
            return 'vendor-lightweight-charts'
          }
          if (id.includes('node_modules/react') || id.includes('node_modules/@tanstack')) {
            return 'vendor-react'
          }
        },
      },
    },
  },
})
