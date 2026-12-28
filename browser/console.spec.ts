import { expect, test, type Page } from '@playwright/test';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';

const file = pathToFileURL(resolve('docs/index.html')).href;
const results = {
  outage: '폴백 성공',
  'rate-limit': '폴백 성공',
  timeout: '폴백 성공',
  transient: '재시도 성공',
  healthy: '주 모델 성공',
  denied: '요청 실패',
  'all-down': '요청 실패',
  invalid: '폴백 성공',
  'cut-before': '폴백 성공',
  'cut-after': '스트림 중단',
};

async function run(page: Page) {
  const id = await page.locator('.trace-id').textContent();
  await page.getByRole('button', { name: '실험 실행' }).click();
  await expect(page.locator('.trace-id')).not.toHaveText(id!);
  await expect(page.locator('#experiment button.primary')).toBeEnabled();
}

test('the Worker lab handles all faults and downloads redacted history', async ({ page }) => {
  const errors: string[] = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.goto('/');
  await expect(page.locator('footer')).toContainText('로컬 Worker');
  await expect(page.locator('.flag')).toHaveText('폴백 성공');
  for (const [scenario, result] of Object.entries(results)) {
    await page.selectOption('#scenario', scenario);
    await run(page);
    await expect(page.locator('.flag')).toHaveText(result);
    if (scenario === 'denied' || scenario === 'cut-after')
      await expect(page.locator('.row')).toHaveCount(1);
  }
  await page.getByRole('button', { name: 'JSON 보기' }).click();
  await expect(page.locator('pre')).toContainText('stream_interrupted');
  await expect(page.locator('pre')).not.toContainText('content":');
  await page.getByRole('link', { name: '요청 기록' }).click();
  await expect(page.locator('.record')).toHaveCount(11);
  const download = page.waitForEvent('download');
  await page.locator('#download').click();
  const contents = await (await download).createReadStream();
  let history = '';
  for await (const part of contents) history += part;
  expect(JSON.parse(history)).toHaveLength(11);
  expect(history).not.toMatch(/Authorization|messages|sensitive|응답입니다/);
  await page.locator('.record').last().click();
  await expect(page.locator('#scenario')).toHaveValue('outage');
  await expect(page.locator('.row')).toHaveCount(3);
  expect(errors).toEqual([]);
});

test('circuit, service isolation and reset', async ({ page }) => {
  await page.goto('/');
  await expect(page.locator('.row')).toHaveCount(3);
  await run(page);
  await expect(page.locator('#circuit')).toContainText('차단');
  await run(page);
  await expect(page.locator('.step-label').first()).toHaveText('우회');
  await page.selectOption('#service', 'support');
  await run(page);
  await expect(page.locator('.row')).toHaveCount(3);
  await expect(page.locator('.start b')).toHaveText('Support');
  await page.selectOption('#service', 'catalog');
  await page.locator('#reset').click();
  await expect(page.locator('#experiment button.primary')).toBeEnabled();
  await expect(page.locator('.row')).toHaveCount(3);
});

test('offline copy is self-contained with no networking, all four policies work', async ({
  page,
}) => {
  const network: string[] = [];
  page.on('request', (req) => {
    if (req.url().startsWith('http')) network.push(req.url());
  });
  await page.goto(file);
  await expect(page.locator('footer')).toContainText('브라우저 실험');
  await expect(page.locator('.row')).toHaveCount(3);
  for (const [policy, n] of [
    ['single', 1],
    ['retry', 2],
    ['failover', 2],
    ['resilient', 3],
  ] as const) {
    await page
      .locator('label')
      .filter({ has: page.locator('input[value="' + policy + '"]') })
      .click();
    await run(page);
    await expect(page.locator('.row')).toHaveCount(n);
  }
  await page.getByRole('link', { name: '정책 비교' }).click();
  await expect(page.locator('tbody tr')).toHaveCount(4);
  await expect(page.locator('.quality-results div')).toHaveCount(2);
  await expect(page.locator('.quality-results')).toContainText('10/12');
  await page.getByRole('link', { name: 'API 연동' }).click();
  await expect(page.locator('.guide')).toContainText('x-relay-scenario');
  expect(network).toEqual([]);
});

test('mobile and tablet stay within viewport on every page', async ({ page }) => {
  await page.goto(file);
  await expect(page.locator('.timeline')).toBeVisible();
  for (const width of [320, 375, 430, 768, 910, 1024, 1440]) {
    await page.setViewportSize({ width, height: 860 });
    for (const tab of ['lab', 'compare', 'quality', 'history', 'connect']) {
      await page.locator('nav a[href="#' + tab + '"]').click();
      await expect(page.locator('nav a[aria-current]')).toHaveAttribute('href', '#' + tab);
      const excess = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      expect(excess, tab + ' at ' + width).toBeLessThanOrEqual(0);
    }
  }
});

test('offline quality explorer filters wrong predictions and actual fallback calls', async ({
  page,
}) => {
  await page.goto(file);
  await expect(page.locator('.timeline')).toBeVisible();
  await page.getByRole('link', { name: '분류 평가' }).click();
  await expect(page.locator('.sample')).toHaveCount(12);
  await page.getByRole('button', { name: '실제 나눔, 예측 질문 4건' }).click();
  await expect(page.locator('.sample')).toHaveCount(4);
  await page.getByRole('button', { name: '예비 모델' }).click();
  await expect(page.locator('.sample')).toHaveCount(2);
  await page.selectOption('#variant', 'small');
  await expect(page.locator('.sample')).toHaveCount(13);
  await page.selectOption('#variant', 'forced');
  await page.getByRole('button', { name: '전체' }).click();
  await expect(page.locator('.sample')).toHaveCount(24);
});
