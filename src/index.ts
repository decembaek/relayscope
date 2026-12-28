import { chatSchema, configSchema, policyFor } from './config';
import { policies, labPolicy } from './core/policy';
import { readText, safeJSON } from './core/io';
import { problem, route } from './core/router';
import type { Context, Transport } from './core/types';
import { fixture, scenarios } from './fixtures';
import { providerTransport } from './transport';

export { ServiceLedger } from './ledger';

type Account = Context & { rpm: number; send: Transport; namespace: string };
type Runtime = { RELAY_MODE: string; RELAY_CONFIG: string };

function labAccount(request: Request, token: string): Account | Response {
  // No test transport, fault injection, or public key is reachable in live mode.
  if (!['127.0.0.1', 'localhost', '[::1]'].includes(new URL(request.url).hostname))
    return problem(403, 'local_only');
  if (token !== 'demo' && token !== 'demo-support') return problem(401, 'unauthorized');
  const h = request.headers;
  const experiment = h.get('x-relay-run') ?? 'local';
  const scenario = scenarios.find((x) => x === (h.get('x-relay-scenario') ?? 'healthy'));
  const selected = policies.find((x) => x === (h.get('x-relay-policy') ?? 'resilient'));
  if (!scenario || !selected || !/^[a-z0-9_-]{1,48}$/.test(experiment))
    return problem(400, 'invalid_experiment');
  return {
    service: token === 'demo' ? 'catalog' : 'support',
    rpm: 1000,
    policy: labPolicy(selected),
    send: fixture(scenario),
    scenario,
    namespace: 'lab:' + experiment,
  };
}

async function accountFor(request: Request, env: Runtime): Promise<Account | Response> {
  const token = request.headers.get('authorization')?.match(/^Bearer ([^\s]{1,256})$/i)?.[1];
  if (!token) return problem(401, 'unauthorized');
  if (env.RELAY_MODE === 'lab') return labAccount(request, token);
  if (env.RELAY_MODE !== 'live') return problem(503, 'configuration_error');
  if (
    [...request.headers.keys()].some((h) => h.startsWith('x-relay-') || h.startsWith('cf-aig-'))
  ) {
    return problem(400, 'override_disabled');
  }
  let config;
  try {
    config = configSchema.parse(safeJSON(env.RELAY_CONFIG));
  } catch {
    return problem(503, 'configuration_error');
  }
  const digest = (key: string) => crypto.subtle.digest('SHA-256', new TextEncoder().encode(key));
  const actual = await digest(token);
  const expected = await Promise.all(config.services.map((s) => digest(s.key)));
  let index = -1;
  for (const [i, hash] of expected.entries())
    if (crypto.subtle.timingSafeEqual(hash, actual)) index = i;
  const service = config.services[index];
  if (!service) return problem(401, 'unauthorized');
  return {
    service: service.id,
    rpm: service.rpm,
    policy: { ...policyFor(config, service.policy), allowedLabels: service.allowedLabels },
    send: providerTransport(config),
    namespace: 'live',
  };
}

export async function handle(
  request: Request,
  env: Runtime,
  ctx: ExecutionContext,
): Promise<Response> {
  const { pathname } = new URL(request.url);
  if (pathname === '/healthz' && request.method === 'GET') {
    return Response.json(
      { name: 'relayscope', mode: env.RELAY_MODE },
      { headers: { 'cache-control': 'no-store' } },
    );
  }
  const post = pathname === '/v1/chat/completions';
  if (!post && pathname !== '/v1/traces' && pathname !== '/v1/models')
    return problem(404, 'not_found');
  if (request.method !== (post ? 'POST' : 'GET')) return problem(405, 'method_not_allowed');
  const scope = await accountFor(request, env);
  if (scope instanceof Response) return scope;
  const { service, namespace, policy } = scope;
  if (pathname === '/v1/models')
    return Response.json(
      {
        object: 'list',
        data: [{ id: 'chat', object: 'model', owned_by: 'relayscope', created: 0 }],
      },
      { headers: { 'cache-control': 'no-store' } },
    );
  const ledger = ctx.exports.ServiceLedger.getByName(
    [namespace, service, policy.revision].join(':'),
  );
  if (pathname === '/v1/traces') {
    return Response.json(
      { service, revision: policy.revision, ...(await ledger.inspect()) },
      { headers: { 'cache-control': 'no-store' } },
    );
  }
  if (!/^application\/json(?:\s*;|$)/i.test(request.headers.get('content-type') ?? ''))
    return problem(415, 'expected_json');
  const limit = 65536;
  if (Number(request.headers.get('content-length')) > limit) return problem(413, 'body_too_large');
  let input;
  try {
    input = chatSchema.safeParse(safeJSON(await readText(request.body, limit, request.signal)));
  } catch {
    return problem(400, 'invalid_or_oversize_body');
  }
  if (!input.success) return problem(400, 'unsupported_chat_request');
  if (input.data.stream && policy.allowedLabels)
    return problem(400, 'labels_require_non_streaming');
  if (!input.data.stream && scope.scenario?.startsWith('cut-'))
    return problem(400, 'stream_required');
  const quota = await ledger.consume(Date.now(), scope.rpm);
  if (!quota.allowed)
    return problem(429, 'service_rate_limit', {
      'retry-after': String(Math.ceil(quota.resetMs / 1000)),
    });
  const response = await route(input.data, { ...scope, ledger, signal: request.signal });
  response.headers.set('x-relay-remaining', String(quota.remaining));
  return response;
}

export default {
  async fetch(request, env, ctx): Promise<Response> {
    try {
      return await handle(request, env, ctx);
    } catch {
      // Exceptions can contain URLs, API tokens or echoed prompts. Never reflect them.
      console.error(JSON.stringify({ event: 'gateway_unavailable' }));
      return problem(503, 'gateway_unavailable');
    }
  },
} satisfies ExportedHandler<Env>;
