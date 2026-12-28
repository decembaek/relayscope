import type { Admission, Circuit, Health, Ticket } from './types';

export function initial(): Circuit {
  return { epoch: 0, failures: 0, until: 0, lease: 0 };
}

// A lease makes the half-open probe exclusive, even when the original isolate died.
// All transitions run synchronously in one Durable Object turn.
export function admit(state: Circuit, now: number, leaseMs: number): Admission {
  const readyAt = Math.max(state.until, state.lease);
  if (readyAt > now) return { retryAfterMs: readyAt - now };
  const probe = state.until !== 0;
  if (probe) {
    state.epoch++;
    state.lease = now + leaseMs;
  }
  return { ticket: { epoch: state.epoch, probe } };
}

export function settle(
  state: Circuit,
  ticket: Ticket,
  health: Health,
  now: number,
  threshold: number,
  cooldown: number,
) {
  // Results admitted before the last trip must not close a newer open circuit.
  if (ticket.epoch !== state.epoch) return;
  if (health === 'success') {
    state.failures = 0;
    state.until = 0;
    state.lease = 0;
    if (ticket.probe) state.epoch++;
  } else if (health === 'neutral') {
    if (ticket.probe) {
      state.lease = 0;
      state.epoch++;
    }
  } else if (++state.failures >= threshold || ticket.probe) {
    state.epoch++;
    state.until = now + cooldown;
    state.lease = 0;
  }
}
