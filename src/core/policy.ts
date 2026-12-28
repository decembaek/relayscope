import type { Model, Policy } from './types';

export const policies = ['single', 'retry', 'failover', 'resilient'] as const;
export type RoutingMode = (typeof policies)[number];

export function makePolicy(
  primary: Model,
  backup: Model,
  revision: string,
  mode: RoutingMode,
): Policy {
  const failover = mode === 'resilient' || mode === 'failover';
  return {
    revision,
    targets: failover ? [primary, backup] : [primary],
    retry: mode === 'retry' || mode === 'resilient',
    threshold: failover ? 2 : 0,
    timeoutMs: 8000,
    budgetMs: 30000,
    cooldownMs: 15000,
  };
}

export function labPolicy(name: RoutingMode): Policy {
  const primary: Model = { provider: 'fixture', model: 'Atlas' };
  const backup: Model = { provider: 'fixture', model: 'Birch' };
  return {
    ...makePolicy(primary, backup, 'lab-' + name + '-v1', name),
    timeoutMs: 320,
    budgetMs: 1500,
    cooldownMs: 6500,
  };
}
