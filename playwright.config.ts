import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: 'browser',
  retries: 0,
  timeout: 30000,
  workers: 1,
  use: {
    baseURL: 'http://127.0.0.1:8787',
    locale: 'ko-KR',
    reducedMotion: 'reduce',
    trace: 'retain-on-failure',
  },
  webServer: {
    command: 'npm run dev',
    url: 'http://127.0.0.1:8787/healthz',
    reuseExistingServer: !process.env.CI,
    timeout: 60000,
  },
});
