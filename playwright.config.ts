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
    // Start the Vite process in Playwright's process group. The cf CLI starts a
    // detached child that outlives test teardown and keeps stdout open on CI.
    command: 'node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 8787 --strictPort',
    url: 'http://127.0.0.1:8787/healthz',
    reuseExistingServer: !process.env.CI,
    timeout: 60000,
  },
});
