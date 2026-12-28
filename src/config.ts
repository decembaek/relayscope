import { z } from 'zod';
import { makePolicy, policies, type RoutingMode } from './core/policy';
import type { Model } from './core/types';

const asciiKey = z.string().regex(/^[\x21-\x7E]{16,512}$/);
const slug = z.string().regex(/^[a-z0-9][a-z0-9_-]{0,47}$/);
const model = z.string().regex(/^[@a-zA-Z0-9][@a-zA-Z0-9._:/-]{0,140}$/);
const cloudflare = z.strictObject({
  provider: z.literal('cloudflare'),
  model,
  account: z.string().regex(/^[a-fA-F0-9]{32}$/),
  gateway: slug,
  token: asciiKey,
});
const compatible = z.strictObject({
  provider: z.literal('compatible'),
  model,
  token: asciiKey,
  // The only server chosen by this adapter is the operator's configured endpoint.
  origin: z.url({ protocol: /^https$/ }).refine((value) => {
    const url = new URL(value);
    return !url.username && !url.password && url.origin === value;
  }),
});
const upstream = z.discriminatedUnion('provider', [cloudflare, compatible]);
export type Upstream = z.infer<typeof upstream>;
export const configSchema = z
  .strictObject({
    revision: slug,
    services: z
      .array(
        z.strictObject({
          id: slug,
          policy: z.enum(policies),
          allowedLabels: z
            .array(z.string().regex(/^[A-Z][A-Z0-9_]{0,31}$/))
            .min(2)
            .max(32)
            .refine((values) => new Set(values).size === values.length)
            .optional(),
          key: z.string().regex(/^[A-Za-z0-9_-]{32,160}$/),
          rpm: z.number().int().min(1).max(6000),
        }),
      )
      .min(1)
      .max(32)
      .refine(
        (s) =>
          new Set(s.map((v) => v.id)).size === s.length &&
          new Set(s.map((v) => v.key)).size === s.length,
      ),
    primary: cloudflare,
    backup: upstream,

    timeoutMs: z.number().int().min(250).max(30000).default(8000),
    budgetMs: z.number().int().min(1000).max(90000).default(30000),
  })
  .refine(
    (s) =>
      s.timeoutMs < s.budgetMs &&
      (s.backup.provider !== 'cloudflare' ||
        s.primary.model !== s.backup.model ||
        s.primary.gateway !== s.backup.gateway ||
        s.primary.account !== s.backup.account),
  );
export type Config = z.infer<typeof configSchema>;
export function policyFor(config: Config, mode: RoutingMode) {
  const describe = ({ model, provider }: Upstream): Model => ({ model, provider });
  const { primary, backup, revision, timeoutMs, budgetMs } = config;
  return {
    ...makePolicy(describe(primary), describe(backup), revision + '-' + mode, mode),
    timeoutMs,
    budgetMs,
  };
}

// Text-only subset. Reject unsupported fields instead of silently dropping tools or constraints.
export const chatSchema = z.strictObject({
  model: z.literal('chat'),
  messages: z
    .array(
      z.strictObject({
        role: z.enum(['system', 'assistant', 'user']),
        content: z.string().min(1).max(24000),
      }),
    )
    .min(1)
    .max(64),
  max_tokens: z.number().int().min(1).max(4096).default(512),
  temperature: z.number().min(0).max(2).optional(),
  stream: z.boolean().default(false),
});
