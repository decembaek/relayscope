// Closed-set marketplace intent experiment. No real Cloudflare or other external requests.
import { readFile, mkdir, writeFile } from 'node:fs/promises';
import assert from 'node:assert/strict';
import { localWorker, localModel, LocalResponse } from './test-runtime.mjs';

const dataset = JSON.parse(await readFile('evaluation/market-v1.json', 'utf8'));
const services = ['small', 'forced', 'guarded'].map((id, i) => ({
  id,
  key: 'local-evaluation-'.repeat(2) + i,
  rpm: 100,
  policy: i === 0 ? 'single' : 'failover',
  allowedLabels: i === 2 ? dataset.labels : undefined,
}));
const config = {
  revision: dataset.id,
  services,
  primary: {
    provider: 'cloudflare',
    model: 'qwen-small',
    account: '0'.repeat(32),
    gateway: 'local',
    token: 'primary'.repeat(4),
  },
  backup: {
    provider: 'compatible',
    origin: 'https://standby.invalid',
    model: 'qwen-large',
    token: 'backup'.repeat(4),
  },
  timeoutMs: 12000,
  budgetMs: 30000,
};
const mf = await localWorker(config, async (req) => {
  const body = await req.json();
  if (new URL(req.url).origin === 'https://api.cloudflare.com') {
    const { service } = JSON.parse(req.headers.get('cf-aig-metadata'));
    if (service === 'forced') return new LocalResponse('injected failure', { status: 503 });
    assert.equal(body.model, 'qwen-small');
    return localModel(18789, body);
  }
  assert.equal(req.url, 'https://standby.invalid/v1/chat/completions');
  assert.equal(body.model, 'qwen-large');
  return localModel(18790, body);
});
const observations = [];
try {
  for (const { id, text } of dataset.cases) {
    for (const service of services) {
      const headers = {
        authorization: 'Bearer ' + service.key,
        'content-type': 'application/json',
      };
      const response = await mf.dispatchFetch('http://localhost/v1/chat/completions', {
        headers,
        method: 'POST',
        body: JSON.stringify({
          model: 'chat',
          temperature: 0,
          max_tokens: 16,
          messages: [
            { role: 'system', content: dataset.instruction },
            { role: 'user', content: text },
          ],
        }),
      });
      const json = await response.json();
      assert.ok(
        response.ok || (service.id === 'guarded' && json.error?.code === 'invalid_label'),
        'Check both loopback models and Worker build',
      );
      const history = await (
        await mf.dispatchFetch('http://localhost/v1/traces', { headers })
      ).json();
      const trace = history.traces.find((t) => t.id === response.headers.get('x-relay-trace'));
      assert.ok(trace);
      observations.push({
        id,
        variant: service.id,
        http: response.status,
        answer: json.choices?.[0]?.message.content ?? null,
        steps: trace.steps.map((s) => ({
          slot: s.slot,
          result: s.result,
          status: s.status,
          action: s.action,
        })),
        elapsedMs: trace.elapsedMs,
      });
    }
  }
  await mkdir('local-reports', { recursive: true });
  await writeFile('local-reports/market-raw.json', JSON.stringify(observations, null, 2) + '\n');
  console.log('Wrote', observations.length, 'observations to local-reports/market-raw.json');
} finally {
  await mf.dispose();
}
