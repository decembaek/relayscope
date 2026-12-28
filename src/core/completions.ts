import { object, readText, RelayError, safeJSON, stop } from './io';
import type { Trace, Usage } from './types';

type Finish = 'stop' | 'length' | 'content_filter';
const MAX_RESPONSE = 2 * 1024 * 1024;
const MAX_FRAME = 128 * 1024;

function usage(value: unknown): Usage | undefined {
  if (!object(value)) return;
  const { prompt_tokens, completion_tokens, total_tokens } = value;
  const count = (x: unknown): x is number =>
    typeof x === 'number' && Number.isSafeInteger(x) && x >= 0 && x < 1_000_000_000;
  if (count(prompt_tokens) && count(completion_tokens) && count(total_tokens))
    return { prompt_tokens, completion_tokens, total_tokens };
}

function finishReason(raw: unknown): Finish | null {
  if (raw == null) return null;
  if (raw === 'content_filter') throw new RelayError('rejected');
  if (raw !== 'stop' && raw !== 'length') throw new RelayError('bad_response');
  return raw;
}
function textOf(message: unknown) {
  if (!object(message)) throw new RelayError('bad_response');
  if (message.refusal) throw new RelayError('rejected');
  if (message.tool_calls || message.function_call) throw new RelayError('bad_response');
  if (message.content == null) return '';
  if (typeof message.content !== 'string') throw new RelayError('bad_response');
  return message.content;
}
function envelope(t: Trace) {
  return { id: 'chatcmpl-' + t.id, created: Math.floor(t.startedAt / 1000), model: 'chat' };
}
export async function jsonReply(response: Response, t: Trace, signal: AbortSignal) {
  const raw = safeJSON(await readText(response.body, MAX_RESPONSE, signal));
  if (!object(raw) || !Array.isArray(raw.choices) || !object(raw.choices[0]))
    throw new RelayError('bad_response');
  const choice = raw.choices[0];
  const finish_reason = finishReason(choice.finish_reason);
  const content = textOf(choice.message);
  if (!content.trim() || !finish_reason) throw new RelayError('bad_response');
  t.usage = usage(raw.usage);
  return {
    ...envelope(t),
    object: 'chat.completion',
    choices: [{ index: 0, message: { role: 'assistant', content }, finish_reason }],
    usage: t.usage,
  };
}

// Accept CRLF and multiline SSE records, including UTF-8 characters split between chunks.
async function* events(response: Response, signal: AbortSignal): AsyncGenerator<string> {
  if (!response.body) throw new RelayError('bad_response');
  const reader = response.body.getReader();
  const cancel = () => {
    void reader.cancel().catch(() => {});
  };
  signal.addEventListener('abort', cancel, { once: true });
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let bytes = 0,
    pending = '';
  try {
    while (true) {
      if (signal.aborted) stop(signal);
      const { done, value } = await reader.read();
      if (signal.aborted) stop(signal);
      if (done) throw new RelayError('stream_interrupted'); // [DONE] is required
      bytes += value.byteLength;
      if (bytes > MAX_RESPONSE) throw new RelayError('bad_response');
      pending += decoder.decode(value, { stream: true });
      let start = 0;
      const boundary = /\r?\n\r?\n/g;
      for (let match = boundary.exec(pending); match; match = boundary.exec(pending)) {
        const frame = pending.slice(start, match.index);
        if (frame.length > MAX_FRAME) throw new RelayError('bad_response');
        start = boundary.lastIndex;
        const data = frame
          .split(/\r?\n/)
          .filter((line) => line.startsWith('data:'))
          .map((line) => line.slice(5).trimStart())
          .join('\n');
        if (data) yield data;
      }
      pending = pending.slice(start);
      if (pending.length > MAX_FRAME) throw new RelayError('bad_response');
    }
  } finally {
    signal.removeEventListener('abort', cancel);
    cancel();
    reader.releaseLock();
  }
}

const encode = (data: unknown) =>
  new TextEncoder().encode('data: ' + JSON.stringify(data) + '\n\n');
const doneEvent = new TextEncoder().encode('data: [DONE]\n\n');
export async function* chunks(
  response: Response,
  t: Trace,
  signal: AbortSignal,
): AsyncGenerator<Uint8Array> {
  let emitted = false;
  let finish: Finish | null = null;
  const chunk = (delta: Record<string, string>, finish_reason: Finish | null) =>
    encode({
      ...envelope(t),
      object: 'chat.completion.chunk',
      choices: [{ index: 0, delta, finish_reason }],
    });
  for await (const data of events(response, signal)) {
    if (data.trim() === '[DONE]') {
      if (!emitted || !finish) throw new RelayError('bad_response');
      yield chunk({}, finish);
      if (t.usage)
        yield encode({
          ...envelope(t),
          object: 'chat.completion.chunk',
          choices: [],
          usage: t.usage,
        });
      return;
    }
    const frame = safeJSON(data);
    if (!object(frame) || frame.error || !Array.isArray(frame.choices))
      throw new RelayError('bad_response');
    const stats = usage(frame.usage);
    if (stats) t.usage = stats;
    if (frame.choices.length === 0 && stats) continue;
    const choice = frame.choices[0];
    if (!object(choice) || finish) throw new RelayError('bad_response');
    finish = finishReason(choice.finish_reason);
    const text = textOf(choice.delta);
    if (!text) continue; // a role-only event has not committed the model
    yield chunk(emitted ? { content: text } : { role: 'assistant', content: text }, null);
    emitted = true;
  }
}

export function streamReply(
  first: Uint8Array,
  rest: AsyncGenerator<Uint8Array>,
  signal: AbortSignal,
  cancel: () => void,
  final: (failure?: 'cancelled' | 'stream_interrupted' | 'deadline') => Promise<void>,
) {
  let ended = false;
  const cleanup = async (failure?: 'cancelled' | 'stream_interrupted' | 'deadline') => {
    if (ended) return;
    ended = true;
    if (failure) cancel();
    await rest.return(undefined).catch(() => {});
    await final(failure);
  };
  return new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(first);
    },
    async pull(controller) {
      try {
        if (signal.aborted) stop(signal);
        const next = await rest.next();
        if (signal.aborted) stop(signal);
        if (ended) return;
        if (!next.done) {
          controller.enqueue(next.value);
          return;
        }
        await cleanup();
        controller.enqueue(doneEvent);
        controller.close();
      } catch {
        if (ended) return;
        const error = signal.aborted
          ? signal.reason?.code === 'deadline'
            ? 'deadline'
            : 'cancelled'
          : 'stream_interrupted';
        await cleanup(error);
        // Never append a different model's output after the first visible delta.
        if (error !== 'cancelled')
          controller.enqueue(
            encode({
              error: {
                type: 'relay_error',
                code: error,
                message: 'Stream ended before completion.',
              },
            }),
          );
        controller.close();
      }
    },
    async cancel() {
      await cleanup('cancelled');
    },
  });
}
