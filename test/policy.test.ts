import { expect, test } from 'vitest';
import { makePolicy, type RoutingMode } from '../src/core/policy';
import { route } from '../src/core/router';
import { exports } from 'cloudflare:workers';
import type { Slot } from '../src/core/types';

const settings: [RoutingMode, Slot[]][] = [
  ['single', ['primary']],
  ['retry', ['primary', 'primary']],
  ['failover', ['primary', 'backup']],
  ['resilient', ['primary', 'primary', 'backup']],
];
test.each(settings)('service controls retry and backup permission (%s)', async (mode, path) => {
  const policy = makePolicy(
    { provider: 'cloudflare', model: 'a' },
    { provider: 'compatible', model: 'b' },
    'r1',
    mode,
  );
  const calls: Slot[] = [];
  const r = await route(
    { model: 'chat', messages: [{ role: 'user', content: 'hi' }], max_tokens: 128, stream: false },
    {
      service: 'sample',
      signal: new AbortController().signal,
      policy,
      ledger: exports.ServiceLedger.getByName('mode-' + mode),
      send: async ({ slot }) => {
        calls.push(slot);
        return new Response(null, { status: 503 });
      },
    },
  );
  expect(calls).toEqual(path);
  expect(r.status).toBe(503);
});
