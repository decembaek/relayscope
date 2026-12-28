import type {
  Chat,
  Context,
  Coordinator,
  Failure,
  Health,
  Step,
  Trace,
  Transport,
  Slot,
} from './types';
import { classify, RelayError, retryAfter, stop, wait } from './io';
import { jsonReply, chunks, streamReply } from './completions';

export function problem(status: number, code: string, headers?: HeadersInit): Response {
  return Response.json(
    { error: { code, type: 'relay_error', message: code.replaceAll('_', ' ') } },
    {
      status,
      headers: { 'cache-control': 'no-store', ...Object.fromEntries(new Headers(headers)) },
    },
  );
}

function responseHeaders(trace: Trace) {
  const last = trace.steps.at(-1);
  return new Headers({
    'cache-control': 'no-store',
    'x-relay-trace': trace.id,
    'x-relay-version': trace.revision,
    'x-relay-attempts': String(trace.steps.filter((s) => s.action !== 'skip').length),
    'x-relay-slot': last?.slot ?? 'none',
    'x-relay-path': trace.steps.map((step) => step.action).join(',') || 'none',
  });
}

type Options = Context & {
  ledger: Coordinator;
  send: Transport;
  signal: AbortSignal;
  // Injectable only at the call site, never from an untrusted HTTP request.
  jitter?: () => number;
};

export async function route(request: Chat, options: Options): Promise<Response> {
  const { service, policy, ledger, send, signal, scenario } = options;
  const start = Date.now();
  const deadline = start + policy.budgetMs;
  const elapsed = () => Math.max(0, Date.now() - start);
  const trace: Trace = {
    id: crypto.randomUUID(),
    service,
    revision: policy.revision,
    startedAt: start,
    streamed: request.stream,
    elapsedMs: 0,
    steps: [],
    outcome: 'failed',
    scenario,
  };
  const save = async () => {
    trace.elapsedMs = elapsed();
    try {
      await ledger.record(trace);
    } catch {
      console.error(JSON.stringify({ event: 'trace_write_failed', id: trace.id }));
    }
  };
  const fail = async (code: Failure, status: number, holdMs = 0) => {
    trace.error = code;
    trace.outcome = code === 'cancelled' ? 'cancelled' : 'failed';
    await save();
    const headers = responseHeaders(trace);
    if (holdMs > 0) headers.set('retry-after', String(Math.ceil(holdMs / 1000)));
    return problem(status, code, headers);
  };

  let lastError: Failure = 'circuit_open';
  let nextReady = Infinity;
  for (const [i, target] of policy.targets.entries()) {
    if (!target) continue;
    if (signal.aborted) return fail('cancelled', 499);
    if (Date.now() >= deadline) return fail('deadline', 504);
    const slot: Slot = i === 0 ? 'primary' : 'backup';
    const ref = { slot, model: target.model, provider: target.provider };
    let admission;
    try {
      admission = await ledger.admit(slot, Date.now(), policy.budgetMs + 1000);
    } catch {
      return fail('state_unavailable', 503);
    }
    if ('retryAfterMs' in admission) {
      trace.steps.push({
        ...ref,
        action: 'skip',
        offsetMs: elapsed(),
        latencyMs: 0,
        result: 'circuit_open',
        retryAfterMs: admission.retryAfterMs,
      });
      nextReady = Math.min(nextReady, admission.retryAfterMs);
      continue;
    }
    const { ticket } = admission;
    const settle = async (health: Health, retryAfterMs = 0) => {
      try {
        const throttle = retryAfterMs > 0 && policy.threshold > 0;
        await ledger.settle(
          slot,
          ticket,
          health,
          Date.now(),
          throttle ? 1 : policy.threshold || Number.MAX_SAFE_INTEGER,
          throttle ? retryAfterMs : policy.cooldownMs,
        );
      } catch {
        console.error(JSON.stringify({ event: 'circuit_write_failed', id: trace.id, slot }));
      }
    };

    // Reserve part of the end-to-end budget for the backup. Never retry a half-open probe.
    const hasBackup = i === 0 && !!policy.targets[1];
    const reserve = hasBackup ? Math.min(policy.timeoutMs, Math.floor(policy.budgetMs / 3)) : 0;
    const cutoff = deadline - reserve;
    for (let tryNo = 1; tryNo <= 2; tryNo++) {
      if (signal.aborted) {
        await settle('neutral');
        return fail('cancelled', 499);
      }
      const before = Date.now();
      const timeoutMs = Math.min(policy.timeoutMs, cutoff - before);
      if (timeoutMs <= 0) {
        await settle(tryNo === 1 ? 'neutral' : 'failure');
        if (hasBackup) break;
        return fail('deadline', 504);
      }
      trace.usage = undefined;
      const step: Step = {
        ...ref,
        action: ticket.probe ? 'probe' : i === 1 ? 'fallback' : tryNo > 1 ? 'retry' : 'call',
        offsetMs: elapsed(),
        latencyMs: 0,
        result: 'ok',
      };
      trace.steps.push(step);
      const controller = new AbortController();
      const cancel = () => controller.abort(new RelayError('cancelled'));
      signal.addEventListener('abort', cancel, { once: true });
      const atDeadline = before + timeoutMs >= deadline;
      let timer = setTimeout(
        () => controller.abort(new RelayError(atDeadline ? 'deadline' : 'timeout')),
        timeoutMs,
      );
      const clear = () => {
        clearTimeout(timer);
        signal.removeEventListener('abort', cancel);
      };
      const local = controller.signal;
      const success = i === 1 ? 'recovered' : tryNo === 1 ? 'primary' : 'retried';
      let upstream: Response | undefined;
      try {
        upstream = await send({
          request,
          model: target,
          slot,
          tryNo,
          service,
          traceId: trace.id,
          revision: policy.revision,
          timeoutMs,
          signal: local,
        });
        if (local.aborted) stop(local);
        step.status = upstream.status;
        if (!upstream.ok) {
          const hint = retryAfter(upstream.headers.get('retry-after'), Date.now());
          if (hint) step.retryAfterMs = hint;
          throw new RelayError(classify(upstream.status));
        }
        if (request.stream) {
          const iterator = chunks(upstream, trace, local);
          const first = await iterator.next();
          if (first.done) throw new RelayError('bad_response');
          if (local.aborted) {
            await iterator.return(undefined);
            stop(local);
          }
          trace.firstTextMs = elapsed();
          clearTimeout(timer);
          // After commitment only the global deadline can end the stream.
          timer = setTimeout(
            () => controller.abort(new RelayError('deadline')),
            Math.max(0, deadline - Date.now()),
          );
          const body = streamReply(first.value, iterator, local, cancel, async (error) => {
            clear();
            step.latencyMs = Date.now() - before;
            step.result = error ?? 'ok';
            trace.outcome = error ? (error === 'cancelled' ? 'cancelled' : 'interrupted') : success;
            trace.error = error;
            step.usage = trace.usage;
            await settle(error ? (error === 'cancelled' ? 'neutral' : 'failure') : 'success');
            await save();
          });
          const headers = responseHeaders(trace);
          headers.set('content-type', 'text/event-stream; charset=utf-8');
          return new Response(body, { headers });
        }
        const content = await jsonReply(upstream, trace, local);
        step.usage = trace.usage;
        if (policy.allowedLabels) {
          const answer = content.choices[0]!;
          const label = answer.message.content.trim();
          if (answer.finish_reason !== 'stop' || !policy.allowedLabels.includes(label)) {
            trace.usage = undefined;
            throw new RelayError('invalid_label');
          }
          answer.message.content = label;
        }
        if (local.aborted) stop(local);
        clear();
        step.latencyMs = Date.now() - before;
        trace.outcome = success;
        await settle('success');
        await save();
        return Response.json(content, { headers: responseHeaders(trace) });
      } catch (err) {
        clear();
        if (upstream?.body && !upstream.body.locked) await upstream.body.cancel().catch(() => {});
        const cause = local.aborted ? local.reason : err;
        const code: Failure = cause instanceof RelayError ? cause.code : 'network';
        step.result = lastError = code;
        step.latencyMs = Date.now() - before;
        if (signal.aborted || code === 'cancelled' || code === 'rejected') {
          await settle('neutral');
          if (signal.aborted || code === 'cancelled') return fail('cancelled', 499);
          // A provider's 401 belongs to the operator, not the API client.
          return fail('rejected', [400, 413, 422].includes(step.status ?? 0) ? 400 : 502);
        }
        if (code === 'deadline' || Date.now() >= deadline) {
          await settle('failure');
          return fail('deadline', 504);
        }
        // An invalid label is input-specific. Never trip an availability circuit over it.
        if (code === 'invalid_label') {
          await settle('neutral');
          break;
        }
        const canRetry = code === 'upstream_error' || code === 'network' || code === 'rate_limited';
        const jitter = options.jitter?.() ?? crypto.getRandomValues(new Uint8Array(1))[0]! / 256;
        const backoff = Math.max(step.retryAfterMs ?? 0, 50 + Math.floor(50 * jitter));
        if (
          i === 0 &&
          tryNo === 1 &&
          policy.retry &&
          !ticket.probe &&
          canRetry &&
          backoff <= 250 &&
          Date.now() + backoff + Math.min(100, policy.timeoutMs) < cutoff
        ) {
          step.backoffMs = backoff;
          try {
            await wait(backoff, signal);
          } catch {
            await settle('neutral');
            return fail('cancelled', 499);
          }
          continue;
        }
        if (step.retryAfterMs) nextReady = Math.min(nextReady, step.retryAfterMs);
        await settle('failure', step.retryAfterMs);
        break;
      }
    }
  }
  return fail(
    lastError,
    lastError === 'timeout' ? 504 : lastError === 'invalid_label' ? 502 : 503,
    Number.isFinite(nextReady) ? nextReady : 0,
  );
}
