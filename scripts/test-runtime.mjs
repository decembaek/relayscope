// Only used in the local evaluation harness. Never bundled into the deployed Worker.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { convertV4MiniflareOptions, Miniflare, Response as LocalResponse } from 'miniflare';
export { LocalResponse };

export async function localWorker(config, outboundService) {
  const root = '.cloudflare/output/v1/workers/default/';
  const manifest = JSON.parse(await readFile(root + 'worker.config.json', 'utf8'));
  assert.equal(manifest.env.RELAY_MODE.value, 'live', 'Build with --mode live first');
  assert.equal(typeof outboundService, 'function');
  return new Miniflare(
    convertV4MiniflareOptions({
      host: '127.0.0.1',
      compatibilityDate: manifest.compatibilityDate,
      modules: true,
      scriptPath: root + 'bundle/index.js',
      durableObjects: { LEDGER: { className: 'ServiceLedger', useSQLite: true } },
      bindings: { RELAY_MODE: 'live', RELAY_CONFIG: JSON.stringify(config) },
      outboundService,
    }),
  );
}

export async function localModel(port, body) {
  assert.ok([18789, 18790].includes(port));
  const result = await fetch(`http://127.0.0.1:${port}/v1/chat/completions`, {
    method: 'POST',
    body: JSON.stringify({ ...body, model: 'qwen-local' }),
    redirect: 'error',
    headers: { 'content-type': 'application/json' },
    signal: AbortSignal.timeout(18000),
  });
  return new LocalResponse(result.body, {
    status: result.status,
    headers: { 'content-type': result.headers.get('content-type') },
  });
}
