import { exports } from 'cloudflare:workers';
import { describe, expect, test } from 'vitest';
import { route } from '../src/core/router';
import { labPolicy } from '../src/core/policy';
import { wait, retryAfter } from '../src/core/io';
import type { Chat, Policy, Transport, TransportInput } from '../src/core/types';
import { fixture } from '../src/fixtures';

const chat: Chat = {
  model: 'chat',
  messages: [{ role: 'user', content: 'my test prompt' }],
  max_tokens: 32,
  stream: false,
};
const good = () =>
  Response.json({ choices: [{ message: { content: 'ok' }, finish_reason: 'stop' }] });
const failure = (status: number, delay?: string) =>
  new Response('private provider diagnostic', {
    status,
    headers: delay ? { 'retry-after': delay } : {},
  });
function setup(
  send: Transport,
  policy: Partial<Policy> = {},
  signal = new AbortController().signal,
) {
  const ledger = exports.ServiceLedger.getByName(crypto.randomUUID());
  const run = (stream = false) =>
    route(
      { ...chat, stream },
      {
        service: 'catalog',
        policy: { ...labPolicy('resilient'), ...policy },
        ledger,
        send,
        signal,
        jitter: () => 0,
      },
    );
  const latest = async () => (await ledger.inspect()).traces[0]!;
  return { run, latest, ledger };
}
describe('routing contract', () => {
  test.each([400, 401, 403, 404, 413, 422, 302])(
    'terminal %i never replays input or provider diagnostics',
    async (status) => {
      const { run, latest } = setup(async () => failure(status));
      const r = await run();
      expect(r.status).toBe([400, 413, 422].includes(status) ? 400 : 502);
      expect(await r.text()).not.toContain('private');
      expect((await latest()).steps).toHaveLength(1);
    },
  );
  test('a transient failure retries primary once', async () => {
    const { run, latest } = setup(async (x) => (x.tryNo === 1 ? failure(502) : good()));
    expect((await run()).headers.get('x-relay-path')).toBe('call,retry');
    expect(await latest()).toMatchObject({ outcome: 'retried' });
  });
  test('honors a long Retry-After with immediate fallback and a cooldown', async () => {
    const { run, latest } = setup(async (x) => (x.slot === 'primary' ? failure(429, '8') : good()));
    expect((await run()).headers.get('x-relay-path')).toBe('call,fallback');
    expect((await latest()).steps[0]?.retryAfterMs).toBe(8000);
    expect((await run()).headers.get('x-relay-path')).toBe('skip,fallback');
    expect(retryAfter('Wed, 21 Oct 2015 07:28:00 GMT', Date.parse('2015-10-21T07:27:57Z'))).toBe(
      3000,
    );
    expect(retryAfter('n/a', 1)).toBe(0);
  });
  test('opens only after two failed logical calls, not two attempts', async () => {
    const { run } = setup(async (x) => (x.slot === 'primary' ? failure(500) : good()));
    expect((await run()).headers.get('x-relay-attempts')).toBe('3');
    expect((await run()).headers.get('x-relay-attempts')).toBe('3');
    expect((await run()).headers.get('x-relay-attempts')).toBe('1');
  });
  test('two unavailable models stop after exactly three sends, then short circuit', async () => {
    const { run } = setup(async () => failure(503));
    expect((await run()).status).toBe(503);
    expect((await run()).headers.get('x-relay-attempts')).toBe('3');
    const result = await run();
    expect(result.headers.get('x-relay-attempts')).toBe('0');
    expect(result.headers.get('retry-after')).toBeTruthy();
    expect(await result.text()).toContain('circuit_open');
  });
  test.each([new Uint8Array([123]), new TextEncoder().encode('{"choices":[]}')])(
    'malformed success activates fallback',
    async (bytes) => {
      const { run } = setup(async (x) => (x.slot === 'primary' ? new Response(bytes) : good()));
      expect((await run()).headers.get('x-relay-path')).toBe('call,fallback');
    },
  );
  test('content filter stops routing', async () => {
    const { run } = setup(async () =>
      Response.json({ choices: [{ finish_reason: 'content_filter' }] }),
    );
    expect((await run()).headers.get('x-relay-attempts')).toBe('1');
  });
  test('a hung JSON body times out and releases the upstream reader', async () => {
    let cancelled = false;
    const { run, latest } = setup(
      async (x) =>
        x.slot === 'backup'
          ? good()
          : new Response(
              new ReadableStream({
                cancel() {
                  cancelled = true;
                },
              }),
            ),
      { timeoutMs: 25 },
    );
    expect((await run()).status).toBe(200);
    expect(cancelled).toBe(true);
    expect((await latest()).steps[0]?.result).toBe('timeout');
  });
  test('reserves time for the backup and enforces one global deadline', async () => {
    const { run, latest } = setup(
      async (x) => {
        await wait(400, x.signal);
        return good();
      },
      { timeoutMs: 200, budgetMs: 75 },
    );
    expect((await run()).status).toBe(504);
    const t = await latest();
    expect(t.steps.map((x) => x.slot)).toEqual(['primary', 'backup']);
    expect(t.error).toBe('deadline');
    expect(t.elapsedMs).toBeLessThan(300);
  });
  test('pre-aborted callers spend no upstream requests', async () => {
    const controller = new AbortController();
    controller.abort();
    const { run, latest } = setup(async () => good(), {}, controller.signal);
    expect((await run()).status).toBe(499);
    expect((await latest()).steps).toHaveLength(0);
  });
  test('network faults obey the same cap as HTTP errors', async () => {
    const { run } = setup(async (x) => {
      if (x.slot === 'backup') return good();
      throw Error('never expose me');
    });
    expect((await run()).headers.get('x-relay-attempts')).toBe('3');
  });
});

describe('stream commitment', () => {
  test('may fall back after an empty first event', async () => {
    const { run, latest } = setup(fixture('cut-before'));
    const r = await run(true);
    const output = await r.text();
    expect(output).toContain('Birch');
    expect(output).toContain('[DONE]');
    expect((await latest()).outcome).toBe('recovered');
  });
  test('after a partial output no second model may answer', async () => {
    const { run, latest } = setup(fixture('cut-after'));
    const output = await (await run(true)).text();
    expect(output).toContain('Atlas');
    expect(output).not.toContain('Birch');
    expect(output).not.toContain('[DONE]');
    expect(output).toContain('stream_interrupted');
    const t = await latest();
    expect(t.outcome).toBe('interrupted');
    expect(t.steps).toHaveLength(1);
  });
  test('handles CRLF and split multibyte characters', async () => {
    const bytes = new TextEncoder().encode(
      ': heartbeat\r\n\r\ndata: {"choices":[{"delta":{"content":"안녕"},"finish_reason":"stop"}]}\r\n\r\ndata: [DONE]\r\n\r\n',
    );
    const { run } = setup(
      async () =>
        new Response(
          new ReadableStream({
            start(c) {
              for (const b of bytes) c.enqueue(Uint8Array.of(b));
              c.close();
            },
          }),
        ),
    );
    const text = await (await run(true)).text();
    expect(text).toContain('안녕');
    expect(text).toContain('[DONE]');
  });
  const stuck = async (_: TransportInput) =>
    new Response(
      new ReadableStream({
        start(c) {
          c.enqueue(
            new TextEncoder().encode('data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'),
          );
        },
      }),
    );
  test('a stream is still subject to the overall deadline after commitment', async () => {
    const { run, latest } = setup(stuck, { budgetMs: 65, timeoutMs: 40 });
    const text = await (await run(true)).text();
    expect(text).toContain('deadline');
    expect(text).not.toContain('[DONE]');
    expect((await latest()).outcome).toBe('interrupted');
  });
  test('consumer cancellation never starts a fallback', async () => {
    const { run, latest } = setup(stuck);
    const reader = (await run(true)).body!.getReader();
    await reader.read();
    await reader.cancel();
    expect((await latest()).outcome).toBe('cancelled');
    expect((await latest()).steps).toHaveLength(1);
  });
});

describe('service label contract', () => {
  const reply = (content: string, reason = 'stop') =>
    Response.json({
      choices: [{ message: { content }, finish_reason: reason }],
      usage: { prompt_tokens: 7, completion_tokens: 2, total_tokens: 9 },
    });
  const policy = { allowedLabels: ['BUY', 'SELL'] };
  test('bad label goes directly to backup, preserves usage and does not count as an outage', async () => {
    const { run, latest, ledger } = setup(
      async (x) => reply(x.slot === 'primary' ? 'BUY or SELL' : ' SELL\n'),
      policy,
    );
    for (let i = 0; i < 3; i++) {
      const response = await run();
      expect(response.headers.get('x-relay-path')).toBe('call,fallback');
      expect(await response.json()).toMatchObject({ choices: [{ message: { content: 'SELL' } }] });
    }
    const t = await latest();
    expect(t.steps).toMatchObject([
      { result: 'invalid_label', usage: { total_tokens: 9 } },
      { result: 'ok', usage: { total_tokens: 9 } },
    ]);
    expect(JSON.stringify(t)).not.toContain('SELL');
    expect((await ledger.inspect()).breakers.primary.failures).toBe(0);
  });
  test('truncation cannot masquerade as a valid label', async () => {
    const { run, latest } = setup(async () => reply('BUY', 'length'), policy);
    const r = await run();
    expect(r.status).toBe(502);
    expect(await r.json()).toMatchObject({ error: { code: 'invalid_label' } });
    expect((await latest()).steps).toHaveLength(2);
  });
  test('a legal but incorrect label cannot be identified by syntax alone', async () => {
    const { run } = setup(async () => reply('BUY'), policy);
    expect((await run()).headers.get('x-relay-path')).toBe('call');
  });
});
