// No Worker bindings or credentials enter the routing engine.
export type Slot = 'primary' | 'backup';
export type Model = { provider: 'cloudflare' | 'compatible' | 'fixture'; model: string };
export type Policy = {
  revision: string;
  targets: readonly [Model, Model?];
  retry: boolean;
  timeoutMs: number; // through first usable output, or the full JSON response
  budgetMs: number; // across retries, backoff, fallback and streaming
  cooldownMs: number;
  threshold: number;
  allowedLabels?: readonly string[];
};
export type Chat = {
  model: 'chat';
  messages: { role: 'system' | 'user' | 'assistant'; content: string }[];
  max_tokens: number;
  temperature?: number;
  stream: boolean;
};
export type TransportInput = {
  request: Chat;
  model: Model;
  slot: Slot;
  tryNo: number;
  service: string;
  traceId: string;
  revision: string;
  timeoutMs: number;
  signal: AbortSignal;
};
export type Transport = (options: TransportInput) => Promise<Response>;

export type Failure =
  | 'rate_limited'
  | 'upstream_error'
  | 'rejected'
  | 'timeout'
  | 'network'
  | 'bad_response'
  | 'invalid_label'
  | 'deadline'
  | 'cancelled'
  | 'stream_interrupted'
  | 'circuit_open'
  | 'state_unavailable';
export type Step = {
  slot: Slot;
  model: string;
  provider: Model['provider'];
  action: 'call' | 'retry' | 'fallback' | 'skip' | 'probe';
  offsetMs: number;
  latencyMs: number;
  status?: number;
  retryAfterMs?: number;
  backoffMs?: number;
  result: Failure | 'ok';
  usage?: Usage;
};
export type Usage = { prompt_tokens: number; completion_tokens: number; total_tokens: number };
export type Trace = {
  id: string;
  service: string;
  revision: string;
  startedAt: number;
  elapsedMs: number;
  streamed: boolean;
  firstTextMs?: number;
  steps: Step[];
  outcome: 'primary' | 'retried' | 'recovered' | 'failed' | 'interrupted' | 'cancelled';
  error?: Failure;
  usage?: Usage;
  scenario?: string;
};
export type Context = {
  service: string;
  policy: Policy;
  scenario?: string;
};
export type Circuit = { epoch: number; failures: number; until: number; lease: number };
export type Ticket = { epoch: number; probe: boolean };
export type Admission = { ticket: Ticket } | { retryAfterMs: number };
export type Health = 'success' | 'failure' | 'neutral';
export interface Coordinator {
  admit(slot: Slot, now: number, leaseMs: number): Promise<Admission>;
  settle(
    slot: Slot,
    ticket: Ticket,
    health: Health,
    now: number,
    threshold: number,
    cooldown: number,
  ): Promise<void>;
  record(trace: Trace): Promise<void>;
}
export type Meta = {
  service: string;
  revision: string;
  traces: Trace[];
  breakers: Partial<Record<Slot, Circuit>>;
};
