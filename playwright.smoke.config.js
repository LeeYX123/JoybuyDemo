// Deployment smoke gate config.
//
// This config runs against an already-deployed environment: there is NO
// webServer block, retries are 0 and workers are 1 so a red run is
// reproducible and maps 1:1 to a deployment decision.
//
// Targets (override from the shell, never edit a host into a spec):
//   SMOKE_WWW_URL      default https://www.joyfumi.com
//   SMOKE_MERCHANT_URL default https://merchant.joyfumi.com
//   SMOKE_ADMIN_URL    default https://www.joyfumi.com/admin18vm6u4b83sf/
import { defineConfig, devices } from '@playwright/test'

import { SMOKE_URLS } from './tests/smoke/helpers.js'

export default defineConfig({
  testDir: './tests/smoke',
  outputDir: './var/smoke-results',
  fullyParallel: false,
  forbidOnly: true,
  retries: 0,
  workers: 1,
  timeout: 45_000,
  expect: { timeout: 10_000 },
  reporter: [['list'], ['html', { outputFolder: './var/smoke-report', open: 'never' }]],
  use: {
    baseURL: SMOKE_URLS.www,
    screenshot: 'only-on-failure',
    trace: 'off',
    video: 'off',
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
})
