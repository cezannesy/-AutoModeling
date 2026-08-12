import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './tests/e2e',
  timeout: 45_000,
  outputDir: 'build-cache/playwright-results',
  snapshotPathTemplate: 'tests/e2e/__screenshots__/{projectName}/{arg}{ext}',
  reporter: [['list'], ['html', { outputFolder: 'build-cache/playwright-report', open: 'never' }]],
  expect: {
    timeout: 8_000,
    toHaveScreenshot: { maxDiffPixelRatio: 0.01 },
  },
  use: {
    baseURL: 'http://127.0.0.1:5173',
    channel: 'msedge',
    locale: 'zh-CN',
    timezoneId: 'Asia/Shanghai',
    colorScheme: 'light',
    reducedMotion: 'reduce',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  webServer: {
    command: 'pnpm --dir apps/web dev',
    port: 5173,
    reuseExistingServer: true,
  },
  projects: [
    { name: 'windows-100', use: { viewport: { width: 1536, height: 960 }, deviceScaleFactor: 1 } },
    { name: 'windows-125', use: { viewport: { width: 1229, height: 768 }, deviceScaleFactor: 1.25 } },
    { name: 'windows-150', use: { viewport: { width: 1024, height: 640 }, deviceScaleFactor: 1.5 } },
  ],
})
