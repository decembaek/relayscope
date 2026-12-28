import { bindings, defineConfig, exports } from 'cf/config';
import * as entrypoint from './src/index.ts' with { type: 'cf-worker' };

export default defineConfig(({ mode }) => ({
  worker: {
    name: mode === 'live' ? 'relayscope' : 'relayscope-lab',
    entrypoint,
    compatibilityDate: '2026-12-28',
    env: {
      RELAY_MODE: bindings.text(mode === 'live' ? 'live' : 'lab'),
      RELAY_CONFIG: mode === 'live' ? bindings.secret() : bindings.text(''),
    },
    exports: { ServiceLedger: exports.durableObject({ storage: 'sqlite' }) },
    observability: {
      enabled: true,
      logs: { enabled: true, invocationLogs: false },
      traces: { enabled: true, headSamplingRate: 0.01 },
    },
  },
}));
