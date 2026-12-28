import { wait } from './core/io';
import type { Transport } from './core/types';

export const scenarios = [
  'outage',
  'rate-limit',
  'timeout',
  'transient',
  'healthy',
  'denied',
  'all-down',
  'invalid',
  'cut-before',
  'cut-after',
] as const;
export type Scenario = (typeof scenarios)[number];

// Only the transport is simulated. It returns real HTTP response bodies to the same parser.
export function fixture(name: Scenario): Transport {
  return async ({ slot, tryNo, request, signal }) => {
    const primary = slot === 'primary';
    const error = (status: number, headers?: HeadersInit) =>
      Response.json({ error: { message: 'fixture detail' } }, { status, headers });
    await wait(primary ? 65 : 110, signal);
    if (name === 'all-down') return error(503);
    if (primary) {
      if (name === 'outage' || (name === 'transient' && tryNo === 1)) return error(503);
      if (name === 'rate-limit') return error(429, { 'retry-after': '8' });
      if (name === 'timeout') await wait(1800, signal);
      if (name === 'denied') return error(401);
      if (name === 'invalid') return Response.json({ choices: [] });
    }
    const answer = primary ? 'Atlas 응답입니다.' : 'Birch 응답입니다.';
    // Token counts in this transport are deliberately synthetic.
    const usage = { prompt_tokens: 18, completion_tokens: 7, total_tokens: 25 };
    if (!request.stream)
      return Response.json({
        choices: [
          { index: 0, message: { role: 'assistant', content: answer }, finish_reason: 'stop' },
        ],
        usage,
      });
    const frame = (delta: Record<string, string>, finish_reason: string | null = null) =>
      'data: ' + JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] }) + '\n\n';
    let body = frame({ role: 'assistant' });
    if (!primary || name !== 'cut-before') {
      body += frame({ content: answer.slice(0, 5) });
      if (!primary || name !== 'cut-after') {
        body +=
          frame({ content: answer.slice(5) }) +
          frame({}, 'stop') +
          'data: ' +
          JSON.stringify({ choices: [], usage }) +
          '\n\ndata: [DONE]\n\n';
      }
    }
    return new Response(body, { headers: { 'content-type': 'text/event-stream' } });
  };
}
