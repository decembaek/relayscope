import type { Circuit, Coordinator, Health, Slot, Ticket, Trace, Chat } from '../src/core/types';
import { initial, admit, settle } from '../src/core/circuit';
import { labPolicy, type RoutingMode } from '../src/core/policy';
import { route } from '../src/core/router';
import { fixture, type Scenario } from '../src/fixtures';

export type Service = 'catalog' | 'support';
export type Snapshot = { traces: Trace[]; breakers: Record<Slot, Circuit> };
declare const __STATIC_LAB__: boolean;

// The downloadable lab has the same router and state machine without any network transport.
class MemoryLedger implements Coordinator {
  traces: Trace[] = [];
  breakers = { primary: initial(), backup: initial() };
  async admit(slot: Slot, now: number, leaseMs: number) {
    return admit(this.breakers[slot], now, leaseMs);
  }
  async settle(
    slot: Slot,
    ticket: Ticket,
    health: Health,
    now: number,
    threshold: number,
    cooldown: number,
  ) {
    settle(this.breakers[slot], ticket, health, now, threshold, cooldown);
  }
  async record(trace: Trace) {
    this.traces = [trace, ...this.traces].slice(0, 100);
  }
}

export class Lab {
  private runs = new Map<string, string>();
  private sessions = new Map<string, MemoryLedger>();
  private remote = false;
  mode = '브라우저 실험';
  async connect() {
    if (__STATIC_LAB__ || !['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname)) return;
    try {
      const response = await fetch('/healthz', {
        cache: 'no-store',
        signal: AbortSignal.timeout(2500),
      });
      const data = await response.json();
      if (data.name === 'relayscope' && data.mode === 'lab') {
        this.remote = true;
        this.mode = '로컬 Worker';
      }
    } catch {
      /* the isolated lab remains available offline */
    }
  }
  reset(service: Service, policy: RoutingMode) {
    const id = service + ':' + policy;
    this.runs.delete(id);
    this.sessions.delete(id);
  }
  async run(service: Service, policy: RoutingMode, scenario: Scenario): Promise<Snapshot> {
    const body: Chat = {
      messages: [{ role: 'user', content: 'sample' }],
      model: 'chat',
      stream: scenario.startsWith('cut-'),
      max_tokens: 30,
    };
    const id = service + ':' + policy;
    if (this.remote) {
      const run = this.runs.get(id) ?? crypto.randomUUID();
      this.runs.set(id, run);
      const headers = {
        authorization: service === 'catalog' ? 'Bearer demo' : 'Bearer demo-support',
        'x-relay-scenario': scenario,
        'x-relay-policy': policy,
        'x-relay-run': run,
        'content-type': 'application/json',
      };
      const r = await fetch('/v1/chat/completions', {
        method: 'POST',
        body: JSON.stringify(body),
        headers,
        signal: AbortSignal.timeout(6000),
      });
      await r.text();
      const traceId = r.headers.get('x-relay-trace');
      if (!traceId) throw Error('trace missing');
      const data = await fetch('/v1/traces', { headers, signal: AbortSignal.timeout(4000) });
      const history: Snapshot = await data.json();
      if (!history.traces.some((t) => t.id === traceId)) throw Error('history missing');
      return history;
    }
    const ledger = this.sessions.get(id) ?? new MemoryLedger();
    this.sessions.set(id, ledger);
    const response = await route(body, {
      ledger,
      send: fixture(scenario),
      service,
      scenario,
      policy: labPolicy(policy),
      signal: new AbortController().signal,
    });
    await response.text();
    return structuredClone({ traces: ledger.traces, breakers: ledger.breakers });
  }
}
