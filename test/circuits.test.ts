import { exports } from 'cloudflare:workers';
import { evictDurableObject, runInDurableObject } from 'cloudflare:test';
import { expect, test } from 'vitest';
import { admit, initial, settle } from '../src/core/circuit';
import type { Trace } from '../src/core/types';

test('late success cannot close a freshly tripped circuit', () => {
  const state = initial();
  const slow = admit(state, 1, 30);
  const bad = admit(state, 2, 30);
  if (!('ticket' in slow && 'ticket' in bad)) throw Error('expected two admits');
  settle(state, bad.ticket, 'failure', 3, 1, 100);
  settle(state, slow.ticket, 'success', 4, 1, 100);
  expect(admit(state, 100, 30)).toEqual({ retryAfterMs: 3 });
});

test('a lost half-open probe can be replaced, its late result is ignored', () => {
  const state = { epoch: 1, until: 100, lease: 0, failures: 2 };
  const first = admit(state, 100, 10);
  expect(admit(state, 101, 10)).toEqual({ retryAfterMs: 9 });
  const next = admit(state, 110, 10);
  if (!('ticket' in first && 'ticket' in next)) throw Error('probe missing');
  settle(state, first.ticket, 'success', 111, 2, 100);
  expect(state.lease).toBe(120);
  settle(state, next.ticket, 'failure', 113, 2, 100);
  expect(state.until).toBe(213);
  expect(admit(state, 213, 10)).toMatchObject({ ticket: { probe: true } });
});

test('only one probe across 32 concurrent clients, including after SQLite reload', async () => {
  const stub = exports.ServiceLedger.getByName('reload');
  const receipt = await stub.admit('primary', 1200, 300);
  if (!('ticket' in receipt)) throw Error('missing ticket');
  await stub.settle('primary', receipt.ticket, 'failure', 1201, 1, 100);
  await evictDurableObject(stub);
  expect(await stub.admit('primary', 1250, 300)).toEqual({ retryAfterMs: 51 });
  const batch = await Promise.all(
    Array.from({ length: 32 }, () => stub.admit('primary', 1301, 300)),
  );
  const probes = batch.filter((r) => 'ticket' in r);
  expect(probes).toHaveLength(1);
  expect(probes[0]?.ticket.probe).toBe(true);
  await stub.settle('primary', probes[0]!.ticket, 'success', 1350, 1, 100);
  expect(await stub.admit('primary', 1351, 300)).toMatchObject({ ticket: { probe: false } });
});

test('service quotas are atomic and independent and reopen at the minute boundary', async () => {
  const a = exports.ServiceLedger.getByName('quota:a');
  const b = exports.ServiceLedger.getByName('quota:b');
  const responses = await Promise.all(Array.from({ length: 16 }, () => a.consume(59000, 5)));
  expect(responses.filter((r) => r.allowed)).toHaveLength(5);
  expect(await b.consume(59000, 5)).toMatchObject({ allowed: true, remaining: 4 });
  expect(await a.consume(59001, 5)).toMatchObject({ allowed: false, resetMs: 999 });
  expect(await a.consume(60000, 5)).toMatchObject({ allowed: true, remaining: 4 });
  expect(await a.consume(59998, 5)).toMatchObject({ allowed: true, remaining: 3 });
});

test('retention keeps only the most recent 100 traces in SQLite', async () => {
  const stub = exports.ServiceLedger.getByName('retention');
  const trace: Trace = {
    id: '',
    steps: [],
    service: 's',
    revision: 'v',
    startedAt: 0,
    streamed: false,
    elapsedMs: 6,
    outcome: 'primary',
  };
  await runInDurableObject(stub, async (instance) => {
    for (let i = 1; i <= 107; i++) await instance.record({ ...trace, id: String(i) });
  });
  const entries = (await stub.inspect()).traces;
  expect(entries).toHaveLength(100);
  expect(entries[0]?.id).toBe('107');
  expect(entries.at(-1)?.id).toBe('8');
});
