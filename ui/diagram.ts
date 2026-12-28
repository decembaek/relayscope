import type { Trace, Step } from '../src/core/types';
import { actions, explain, icon, ms, ok, outcomes, reasons } from './labels';
const ink = { ok: '#058664', bad: '#d7583d', idle: '#a9b9c0', in: '#496275' };

function glyph(symbol: 'atlas' | 'birch') {
  return symbol === 'atlas'
    ? '<svg viewBox="0 0 32 32" width="30" height="30" aria-hidden="true"><path d="M16 3 30 28H2Z" fill="none" stroke="currentColor" stroke-width="3" stroke-linejoin="round"/><path d="M10 28 21 12M6 21H25" stroke="currentColor" stroke-width="2.5"/></svg>'
    : '<svg viewBox="0 0 32 32" width="30" height="30" fill="none" stroke="currentColor" stroke-width="3" aria-hidden="true"><rect x="4" y="5" width="16" height="22" rx="8"/><rect x="12" y="5" width="16" height="22" rx="8"/></svg>';
}
function node(primary: boolean, steps: Step[]) {
  const state = steps.at(-1);
  const off = !state || state.action === 'skip';
  const status = off ? 'idle' : state.result === 'ok' ? 'ok' : 'bad';
  const line = state
    ? state.action === 'skip'
      ? '차단 중'
      : state.result === 'ok'
        ? '200 · ' + ms(state.latencyMs)
        : (state.status || '') + ' ' + reasons[state.result]
    : '대기 중';
  return `<div class="model ${primary ? 'atlas' : 'birch'} ${status}">
      <span class="model-icon">${glyph(primary ? 'atlas' : 'birch')}</span>
      <div><div class="model-name">${primary ? 'Atlas' : 'Birch'}<small>${primary ? '주 모델' : '예비'}</small></div>
      <div class="model-status">${line}</div></div>
      <span class="signal">${off ? '' : icon(status === 'ok' ? 'check' : 'close', 12)}</span>
    </div>`;
}

function path(d: string, c: keyof typeof ink, animated = false) {
  return `<path d="${d}" stroke="${ink[c]}" stroke-width="${c === 'idle' ? 1.6 : 2.5}" stroke-linecap="round" ${c === 'idle' ? 'stroke-dasharray="4 6"' : ''} vector-effect="non-scaling-stroke"/>
  ${animated && c !== 'idle' ? `<circle class="packet" r="4" fill="${ink[c]}"><animateMotion path="${d}" dur="0.68s" repeatCount="1" fill="freeze"/></circle>` : ''}`;
}

export function diagram(t: Trace) {
  const main = t.steps.filter((s) => s.slot === 'primary');
  const second = t.steps.filter((s) => s.slot === 'backup');
  const active = main.at(-1),
    backup = second.at(-1);
  const color = (s?: Step) =>
    !s || s.action === 'skip' ? 'idle' : s.result === 'ok' ? 'ok' : 'bad';
  const left = color(active),
    right = color(backup);
  const success = ok(t);
  const via = main.find((s) => s.action === 'retry');
  return `<div class="panel route-panel">
    <div class="pane-head"><h2>요청 경로</h2><span class="flag ${success ? 'ok' : 'bad'}">${icon(success ? 'check' : 'warning', 15)}${outcomes[t.outcome]}</span></div>
    <div class="wiring" aria-label="${explain(t)}">
      <svg viewBox="0 0 760 250" preserveAspectRatio="none" class="rails" aria-hidden="true" fill="none">
        ${path('M74 125H215', 'in', true)}
        ${path('M215 125H282C329 125 285 59 347 59H445', left, true)}
        ${path('M215 125H282C329 125 285 191 347 191H445', right, true)}
        ${path('M486 59H580C640 59 592 125 649 125H700', left === 'ok' ? 'ok' : 'idle', left === 'ok')}
        ${path('M486 191H580C640 191 592 125 649 125H700', right === 'ok' ? 'ok' : 'idle', right === 'ok')}
        <circle cx="282" cy="125" r="4" fill="#496275"/>
      </svg>
      <div class="station start"><span>${icon('console', 24)}</span><b>${t.service === 'catalog' ? 'Catalog' : 'Support'}</b></div>
      <div class="station switch"><span>${icon('branch', 27)}</span><b>게이트웨이</b></div>
      ${node(true, main)}${node(false, second)}
      <div class="station end ${success ? 'ok' : 'bad'}"><span>${icon(success ? 'check' : 'close', 26)}</span><b>${success ? '응답 완료' : '응답 실패'}</b></div>
      ${via ? `<span class="retry-note">${icon('reset', 13)} 재시도 1회</span>` : ''}
      ${backup?.action === 'fallback' ? `<span class="backup-note">폴백</span>` : ''}
    </div>
    <div class="summary"><span>${explain(t)}</span><strong>${icon('clock', 16)} ${ms(t.elapsedMs)}</strong></div>
  </div>`;
}

export function timeline(t: Trace) {
  const span = Math.max(t.elapsedMs, ...t.steps.map((s) => s.offsetMs + s.latencyMs), 1);
  return `<div class="timeline">
   ${t.steps
     .map((s) => {
       const skip = s.action === 'skip';
       const state = skip ? 'idle' : s.result === 'ok' ? 'ok' : 'bad';
       const label = skip ? '회로 열림' : (s.status ? s.status + ' ' : '') + reasons[s.result];
       return `<div class="row">
       <span class="step-label">${actions[s.action]}</span><strong>${s.model}</strong>
       <span class="step-result ${state}">${label}</span>
       <div class="rail">
          <div class="bar ${state}" style="left:${(s.offsetMs / span) * 100}%;width:${(s.latencyMs / span) * 100}%"></div>
          ${s.backoffMs ? `<div class="backoff" title="재시도 대기 ${ms(s.backoffMs)}" style="left:${((s.offsetMs + s.latencyMs) / span) * 100}%;width:${(s.backoffMs / span) * 100}%"></div>` : ''}
       </div><span class="step-time">${skip ? '—' : ms(s.latencyMs)}</span></div>`;
     })
     .join('')}
   <div class="scale"><div class="ticks">${[0, 1, 2, 3, 4].map((n) => '<span>' + ms((n * span) / 4) + '</span>').join('')}</div></div>
   </div>`;
}
