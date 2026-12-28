import { createExecutionContext } from 'cloudflare:test';
import { exports } from 'cloudflare:workers';
import { afterEach, expect, test, vi } from 'vitest';
import { handle } from '../src';
import { configSchema, policyFor } from '../src/config';
import { providerTransport } from '../src/transport';

const origin = 'http://localhost';
const body = { model: 'chat', messages: [{ role: 'user', content: 'do not persist these words' }] };
const api = '/v1/chat/completions';
function invoke(payload: unknown, extra: Record<string, string> = {}) {
  return exports.default.fetch(origin + api, {
    method: 'POST',
    body: JSON.stringify(payload),
    headers: { authorization: 'Bearer demo', 'content-type': 'application/json', ...extra },
  });
}
test('auth is mandatory, even for service traces', async () => {
  expect((await exports.default.fetch(origin + '/v1/traces')).status).toBe(401);
  expect((await invoke(body, { authorization: 'Bearer nope' })).status).toBe(401);
  expect(
    (
      await exports.default.fetch('https://deployed.example/v1/models', {
        headers: { authorization: 'Bearer demo' },
      })
    ).status,
  ).toBe(403);
});
test('rejects unsupported fields, excess input and invalid scenario requests', async () => {
  expect((await invoke({ ...body, tools: [] })).status).toBe(400);
  expect((await invoke({ ...body, model: 'private-model' })).status).toBe(400);
  expect((await invoke({ ...body, max_tokens: 5000 })).status).toBe(400);
  expect(
    (await invoke({ ...body, messages: [{ role: 'user', content: 'a'.repeat(70000) }] })).status,
  ).toBe(413);
  expect((await invoke(body, { 'x-relay-scenario': 'cut-after' })).status).toBe(400);
  expect((await invoke(body, { 'content-type': 'text/plain' })).status).toBe(415);
});
test('isolates the bearer-selected service even if a caller supplies a service header', async () => {
  const h = { 'x-relay-run': 'two-users' };
  const first = await invoke(body, { ...h, 'x-service-id': 'support' });
  expect(first.status).toBe(200);
  await first.text();
  const read = async (key: string) =>
    (
      await exports.default.fetch(origin + '/v1/traces', {
        headers: { ...h, authorization: 'Bearer ' + key },
      })
    ).json();
  expect(await read('demo')).toMatchObject({
    service: 'catalog',
    traces: [{ outcome: 'primary' }],
  });
  expect(await read('demo-support')).toMatchObject({ service: 'support', traces: [] });
});

const key = 'k'.repeat(40);
const config = configSchema.parse({
  revision: 'stable-1',
  services: [{ id: 'test-app', policy: 'resilient', key, rpm: 1 }],
  primary: {
    provider: 'cloudflare',
    gateway: 'test-gw',
    account: '0'.repeat(32),
    model: 'vendor/first',
    token: 'p'.repeat(32),
  },
  backup: {
    provider: 'compatible',
    model: 'second',
    origin: 'https://standby.example',
    token: 'b'.repeat(32),
  },
});
const runtime = { RELAY_MODE: 'live', RELAY_CONFIG: JSON.stringify(config) };
const req = (token: string, more: Record<string, string> = {}) =>
  new Request(origin + api, {
    method: 'POST',
    body: JSON.stringify(body),
    headers: { authorization: 'Bearer ' + token, 'content-type': 'application/json', ...more },
  });
afterEach(() => vi.restoreAllMocks());
test('no demo credentials, policy override or unsafe misconfiguration in live mode', async () => {
  const ctx = createExecutionContext();
  expect((await handle(req('demo'), runtime, ctx)).status).toBe(401);
  expect((await handle(req(key, { 'x-relay-scenario': 'healthy' }), runtime, ctx)).status).toBe(
    400,
  );
  expect((await handle(req(key, { 'cf-aig-cache-key': 'any' }), runtime, ctx)).status).toBe(400);
  expect((await handle(req(key), { RELAY_MODE: 'live', RELAY_CONFIG: '' }, ctx)).status).toBe(503);
  expect(
    configSchema.safeParse({
      ...config,
      backup: { ...config.backup, origin: 'http://standby.example' },
    }).success,
  ).toBe(false);
  expect(
    configSchema.safeParse({ ...config, services: [config.services[0], config.services[0]] })
      .success,
  ).toBe(false);
  expect(JSON.stringify(policyFor(config, 'resilient'))).not.toContain(config.primary.token);
});
test('live HTTP contract delegates to Cloudflare, switches credentials on fallback and limits service RPM', async () => {
  const ctx = createExecutionContext();
  const calls: Request[] = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    const r = new Request(url, init);
    calls.push(r);
    return calls.length === 1
      ? new Response('private detail', { status: 429, headers: { 'retry-after': '60' } })
      : Response.json({
          choices: [{ message: { content: 'ok' }, finish_reason: 'stop' }],
          extra: 'sensitive',
        });
  });
  const r = await handle(
    req(key, { cookie: 'never-forward', 'x-service-id': 'other' }),
    runtime,
    ctx,
  );
  expect(r.status).toBe(200);
  expect(await r.text()).not.toContain('sensitive');
  expect(calls).toHaveLength(2);
  const a = calls[0]!,
    b = calls[1]!;
  expect(a.url).toBe(
    'https://api.cloudflare.com/client/v4/accounts/' +
      config.primary.account +
      '/ai/v1/chat/completions',
  );
  expect(a.headers.get('cf-aig-gateway-id')).toBe('test-gw');
  expect(a.headers.get('cf-aig-collect-log-payload')).toBe('false');
  expect(a.headers.get('cf-aig-max-attempts')).toBe('1');
  expect(a.headers.get('cf-aig-skip-cache')).toBe('true');
  expect(JSON.parse(a.headers.get('cf-aig-metadata')!)).toMatchObject({
    traceId: r.headers.get('x-relay-trace'),
    service: 'test-app',
    revision: 'stable-1-resilient',
    slot: 'primary',
  });
  expect(a.headers.get('authorization')).toBe('Bearer ' + config.primary.token);
  expect(a.headers.has('cookie')).toBe(false);
  expect(a.headers.has('x-service-id')).toBe(false);
  expect(a.redirect).toBe('manual');
  expect(b.url).toBe('https://standby.example/v1/chat/completions');
  expect(b.headers.get('authorization')).toBe('Bearer ' + config.backup.token);
  expect(b.headers.has('cf-aig-metadata')).toBe(false);
  expect(await a.json()).toMatchObject({ model: 'vendor/first' });
  expect(await b.json()).toMatchObject({ model: 'second' });
  expect((await handle(req(key), runtime, ctx)).status).toBe(429);
  expect(calls).toHaveLength(2);
  const history = await handle(
    new Request(origin + '/v1/traces', { headers: { authorization: 'Bearer ' + key } }),
    runtime,
    ctx,
  );
  const data = await history.text();
  expect(data).not.toContain('do not persist');
  expect(data).not.toContain('private detail');
  expect(data).not.toContain(key);
  expect(JSON.parse(data)).toMatchObject({ traces: [{ outcome: 'recovered' }] });
});
test('Cloudflare can also serve the second target with a separate gateway', async () => {
  const backup = { ...config.primary, gateway: 'other-gateway', model: 'vendor/second' };
  const send = providerTransport({ ...config, backup }, async (url, init) => {
    const req = new Request(url, init);
    expect(req.headers.get('cf-aig-gateway-id')).toBe('other-gateway');
    expect(await req.json()).toMatchObject({ model: 'vendor/second', stream: true });
    return new Response('fixture');
  });
  await send({
    request: { model: 'chat', messages: [], stream: true, max_tokens: 90 },
    model: backup,
    slot: 'backup',
    service: 'a',
    tryNo: 1,
    traceId: 'id',
    revision: 'v1',
    timeoutMs: 4500,
    signal: new AbortController().signal,
  });
});

test('service label contracts come from the operator, disable streaming and reject duplicates', async () => {
  const service = { ...config.services[0], allowedLabels: ['BUY', 'SELL'] };
  const env = { ...runtime, RELAY_CONFIG: JSON.stringify({ ...config, services: [service] }) };
  const request = new Request(origin + api, {
    method: 'POST',
    body: JSON.stringify({ ...body, stream: true }),
    headers: req(key).headers,
  });
  const response = await handle(request, env, createExecutionContext());
  expect(response.status).toBe(400);
  expect(await response.json()).toMatchObject({ error: { code: 'labels_require_non_streaming' } });
  expect(
    configSchema.safeParse({ ...config, services: [{ ...service, allowedLabels: ['BUY', 'BUY'] }] })
      .success,
  ).toBe(false);
});
