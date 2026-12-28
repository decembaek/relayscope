// Test the compiled live Worker without a Cloudflare account. Block all external network access.
// --llama swaps only the backup HTTP transport for a real, loopback-only llama.cpp server.
import assert from 'node:assert/strict';
import { localWorker, LocalResponse, localModel } from './test-runtime.mjs';

const useModel = process.argv.includes('--llama');
const key = 'probe'.repeat(8);
const config = {
  revision: 'local-proof',
  services: [{ id: 'qa', key, policy: 'resilient', rpm: 20 }],
  primary: {
    provider: 'cloudflare',
    model: 'example/primary',
    account: '0'.repeat(32),
    gateway: 'example',
    token: 'primary'.repeat(4),
  },
  backup: {
    provider: 'compatible',
    model: 'qwen-local',
    origin: 'https://standby.invalid',
    token: 'backup'.repeat(4),
  },
  timeoutMs: 12000,
  budgetMs: 30000,
};
const hits = [];
const mf = await localWorker(config, async (req) => {
  const url = new URL(req.url);
  if (url.origin === 'https://api.cloudflare.com') {
    assert.equal(req.headers.get('cf-aig-gateway-id'), 'example');
    assert.equal(req.headers.get('cf-aig-collect-log-payload'), 'false');
    hits.push('primary');
    return new LocalResponse('synthetic outage', { status: 503 });
  }
  assert.equal(req.url, 'https://standby.invalid/v1/chat/completions');
  assert.equal(req.headers.get('authorization'), 'Bearer ' + config.backup.token);
  hits.push('backup');
  const body = await req.json();
  assert.equal(body.model, 'qwen-local');
  if (useModel) return localModel(18790, body);
  if (body.stream) {
    const event = JSON.stringify({
      choices: [{ delta: { content: 'PONG' }, finish_reason: 'stop' }],
    });
    return new LocalResponse(`data: ${event}\n\ndata: [DONE]\n\n`, {
      headers: { 'content-type': 'text/event-stream' },
    });
  }
  return LocalResponse.json({
    choices: [{ message: { content: 'PONG' }, finish_reason: 'stop' }],
  });
});

const base = 'http://localhost/v1';
const headers = { 'content-type': 'application/json', authorization: 'Bearer ' + key };
const tasks = [
  { name: 'echo', prompt: 'Reply with the single word PONG. Do not explain.', expected: 'PONG' },
  { name: 'arithmetic', prompt: 'Return only the integer. What is 3 + 4?', expected: '7' },
  {
    name: 'category',
    prompt: 'Classify a used smartphone. Choose just one: BOOK, PHONE, or CHAIR.',
    expected: 'PHONE',
  },
  {
    name: 'intent',
    prompt: 'Classify this message as BUY or SELL. Return just the label. I want to buy your desk.',
    expected: 'BUY',
  },
  {
    name: 'price',
    prompt: 'Extract the number from "price: 4700 won". Reply only with digits.',
    expected: '4700',
  },
  {
    name: 'korean',
    prompt: '판매 글에서 물건 이름만 한 단어로 답하세요. "책상 팔아요"',
    expected: '책상',
  },
];
try {
  const outputs = [];
  for (const task of useModel ? tasks : tasks.slice(0, 1)) {
    for (const stream of [false, true]) {
      const response = await mf.dispatchFetch(base + '/chat/completions', {
        method: 'POST',
        headers,
        body: JSON.stringify({
          model: 'chat',
          max_tokens: 16,
          temperature: 0,
          stream,
          messages: [{ role: 'user', content: task.prompt }],
        }),
      });
      const raw = await response.text();
      assert.equal(response.status, 200, raw);
      const path = response.headers.get('x-relay-path');
      if (outputs.length < 2) assert.equal(path, 'call,retry,fallback');
      else assert.ok(['skip,fallback', 'probe,fallback'].includes(path));
      let answer;
      if (stream) {
        assert.ok(raw.endsWith('data: [DONE]\n\n'), raw);
        answer = raw
          .split('\n')
          .filter((line) => line.startsWith('data: {'))
          .map((line) => JSON.parse(line.slice(6)).choices[0]?.delta?.content ?? '')
          .join('');
      } else answer = JSON.parse(raw).choices[0].message.content;
      assert.ok(answer.trim().length > 0);
      const exact = answer.trim() === task.expected;
      outputs.push({ task: task.name, stream, path, expected: task.expected, answer, exact });
    }
  }
  assert.deepEqual(hits.slice(0, 6), [
    'primary',
    'primary',
    'backup',
    'primary',
    'primary',
    'backup',
  ]);
  const history = await (await mf.dispatchFetch(base + '/traces', { headers })).json();
  assert.equal(history.traces.length, outputs.length);
  for (const t of history.traces) {
    assert.equal(t.outcome, 'recovered');
    assert.equal(t.steps.at(-1).status, 200);
    assert.equal(t.steps.at(-1).slot, 'backup');
  }
  const traces = history.traces
    .reverse()
    .map(({ streamed, elapsedMs, firstTextMs, usage, steps, outcome }) => ({
      streamed,
      elapsedMs,
      firstTextMs,
      usage,
      outcome,
      statuses: steps.map((s) => s.status ?? s.action),
    }));
  const exact = outputs.filter((o) => o.exact).length;
  console.log(
    JSON.stringify(
      {
        primary: 'synthetic HTTP 503',
        backup: useModel ? 'loopback llama.cpp' : 'fixture',
        distinctInputs: outputs.length / 2,
        completed: outputs.length,
        exact,
        qualityGate: exact === outputs.length ? 'pass' : 'hold',
        outputs,
        traces,
      },
      null,
      2,
    ),
  );
  if ((!useModel || process.argv.includes('--require-exact')) && exact !== outputs.length)
    process.exitCode = 1;
} finally {
  await mf.dispose();
}
