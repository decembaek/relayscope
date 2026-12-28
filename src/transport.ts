import type { Transport } from './core/types';
import type { Config } from './config';

export function providerTransport(config: Config, send: typeof fetch = fetch): Transport {
  return async ({ service, revision, request, traceId, slot, tryNo, timeoutMs, signal }) => {
    const target = config[slot];
    const headers = new Headers({
      'content-type': 'application/json',
      authorization: 'Bearer ' + target.token,
    });
    let url: string;
    if (target.provider === 'cloudflare') {
      url =
        'https://api.cloudflare.com/client/v4/accounts/' +
        target.account +
        '/ai/v1/chat/completions';
      headers.set('cf-aig-gateway-id', target.gateway);
      headers.set('cf-aig-collect-log-payload', 'false');
      headers.set('cf-aig-skip-cache', 'true');
      headers.set('cf-aig-max-attempts', '1');
      headers.set('cf-aig-request-timeout', String(timeoutMs));
      headers.set(
        'cf-aig-metadata',
        JSON.stringify({ service, revision, traceId, slot, attempt: tryNo }),
      );
    } else {
      url = target.origin + '/v1/chat/completions';
    }
    // Build headers from scratch. Never send the caller's bearer, cookies, or arbitrary overrides.
    return send(url, {
      method: 'POST',
      headers,
      body: JSON.stringify({ ...request, model: target.model }),
      redirect: 'manual',
      signal,
    });
  };
}
