import { DurableObject } from 'cloudflare:workers';
import { initial, admit, settle } from './core/circuit';
import type { Ticket, Health, Trace, Slot, Circuit } from './core/types';

// One namespace per service and routing revision. Never hold a transaction over a model call.
export class ServiceLedger extends DurableObject<Env> {
  private readonly sql = this.ctx.storage.sql;
  constructor(ctx: DurableObjectState, env: Env) {
    super(ctx, env);
    ctx.blockConcurrencyWhile(async () => {
      this.sql.exec(
        'CREATE TABLE IF NOT EXISTS breaker (slot TEXT PRIMARY KEY, snapshot TEXT NOT NULL)',
      );
      this.sql.exec(
        'CREATE TABLE IF NOT EXISTS traces (n INTEGER PRIMARY KEY AUTOINCREMENT, metadata TEXT NOT NULL)',
      );
      this.sql.exec(
        'CREATE TABLE IF NOT EXISTS quota (id INTEGER PRIMARY KEY, minute INTEGER, requests INTEGER)',
      );
    });
  }

  // The service cap counts user requests, not internal retries. A model can be hit at most twice.
  async consume(now: number, limit: number) {
    const minute = Math.floor(now / 60000);
    const row = this.sql
      .exec<{ minute: number; requests: number }>('SELECT minute, requests FROM quota WHERE id=1')
      .toArray()[0];
    // A delayed request from the previous window must not reopen exhausted capacity.
    const window = Math.max(minute, row?.minute ?? minute);
    const used = row?.minute === window ? row.requests : 0;
    if (used >= limit) return { allowed: false, remaining: 0, resetMs: 60000 - (now % 60000) };
    this.sql.exec('INSERT OR REPLACE INTO quota VALUES (1,?,?)', window, used + 1);
    return { allowed: true, remaining: limit - used - 1, resetMs: 60000 - (now % 60000) };
  }

  private read(slot: Slot): Circuit {
    const row = this.sql
      .exec<{ snapshot: string }>('SELECT snapshot FROM breaker WHERE slot=?', slot)
      .toArray()[0];
    return row ? JSON.parse(row.snapshot) : initial();
  }
  private save(slot: Slot, value: Circuit) {
    this.sql.exec('INSERT OR REPLACE INTO breaker VALUES (?,?)', slot, JSON.stringify(value));
  }
  async admit(slot: Slot, now: number, leaseMs: number) {
    const state = this.read(slot);
    const result = admit(state, now, leaseMs);
    if ('ticket' in result && result.ticket.probe) this.save(slot, state);
    return result;
  }
  async settle(
    slot: Slot,
    ticket: Ticket,
    health: Health,
    now: number,
    threshold: number,
    cooldown: number,
  ) {
    const state = this.read(slot);
    settle(state, ticket, health, now, threshold, cooldown);
    this.save(slot, state);
  }
  async record(trace: Trace) {
    this.ctx.storage.transactionSync(() => {
      this.sql.exec('INSERT INTO traces (metadata) VALUES (?)', JSON.stringify(trace));
      this.sql.exec('DELETE FROM traces WHERE n <= (SELECT MAX(n) - 100 FROM traces)');
    });
  }
  async inspect() {
    const traces = this.sql
      .exec<{ metadata: string }>('SELECT metadata FROM traces ORDER BY n DESC LIMIT 100')
      .toArray()
      .map((row) => JSON.parse(row.metadata) as Trace);
    return { traces, breakers: { primary: this.read('primary'), backup: this.read('backup') } };
  }
}
