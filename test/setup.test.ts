import { exports } from 'cloudflare:workers';
import { test, expect } from 'vitest';
test('routes through the worker and persists only call metadata in the service DO', async () => {
  const headers = {
    'content-type': 'application/json',
    authorization: 'Bearer demo',
    'x-relay-run': 'smoke',
    'x-relay-scenario': 'outage',
  };
  const r = await exports.default.fetch('http://localhost/v1/chat/completions', {
    method: 'POST',
    headers,
    body: JSON.stringify({ model: 'chat', messages: [{ role: 'user', content: 'sensitive-123' }] }),
  });
  expect(r.status).toBe(200);
  expect(r.headers.get('x-relay-path')).toBe('call,retry,fallback');
  expect(await r.text()).toContain('Birch');
  const traces = await (
    await exports.default.fetch('http://localhost/v1/traces', { headers })
  ).text();
  expect(traces).not.toContain('sensitive-123');
  expect(traces).not.toContain('응답입니다.');
  expect(JSON.parse(traces).traces[0].outcome).toBe('recovered');
});
