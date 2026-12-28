import type { Failure } from './types';

export class RelayError extends Error {
  constructor(public readonly code: Failure) {
    super(code);
  }
}

export function stop(signal: AbortSignal): never {
  throw signal.reason instanceof RelayError ? signal.reason : new RelayError('cancelled');
}

export function wait(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) return reject(signal.reason);
    function cancel() {
      clearTimeout(timer);
      reject(signal.reason);
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', cancel);
      resolve();
    }, ms);
    signal.addEventListener('abort', cancel, { once: true });
  });
}

// A hard bound also covers a connected upstream which never finishes its body.
export async function readText(
  body: ReadableStream<Uint8Array> | null,
  limit: number,
  signal: AbortSignal,
) {
  if (!body) throw new RelayError('bad_response');
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8', { fatal: true });
  let bytes = 0,
    out = '';
  const cancel = () => {
    void reader.cancel().catch(() => {});
  };
  if (signal.aborted) {
    cancel();
    stop(signal);
  }
  signal.addEventListener('abort', cancel, { once: true });
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (signal.aborted) stop(signal);
      if (done) return out + decoder.decode();
      bytes += value.byteLength;
      if (bytes > limit) throw new RelayError('bad_response');
      out += decoder.decode(value, { stream: true });
    }
  } finally {
    signal.removeEventListener('abort', cancel);
    cancel();
    reader.releaseLock();
  }
}

export function retryAfter(raw: string | null, now: number) {
  if (!raw) return 0;
  const ms = /^\d+$/.test(raw) ? Number(raw) * 1000 : Date.parse(raw) - now;
  return Number.isNaN(ms) ? 0 : Math.max(0, Math.min(ms, 86_400_000));
}

export function classify(status: number): Failure {
  if (status === 429) return 'rate_limited';
  if (status === 408 || status === 504) return 'timeout';
  if (status >= 500) return 'upstream_error';
  return 'rejected';
}

export function safeJSON(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    throw new RelayError('bad_response');
  }
}
export function object(x: unknown): x is Record<string, unknown> {
  return x !== null && typeof x === 'object' && !Array.isArray(x);
}
