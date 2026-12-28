import { quality, selectMode, selectFilter } from './quality';
import { scenarios, type Scenario } from '../src/fixtures';
import { policies as labPolicies, type RoutingMode } from '../src/core/policy';
import type { Trace } from '../src/core/types';
import { cases, policies, icon, mark, ms, ok, outcomes, policyOf, scenarioOf } from './labels';
import { Lab, type Service, type Snapshot } from './engine';
import { diagram, timeline } from './diagram';
import { summary } from '../reports/run.json';
import small from '../reports/qwen-0.5b.json';
import large from '../reports/qwen-1.5b.json';

const repo = 'https://github.com/decembaek/relayscope';
const root = document.querySelector<HTMLDivElement>('#app')!;
const lab = new Lab();
let service: Service = 'catalog',
  policy: RoutingMode = 'resilient',
  scenario: Scenario = 'outage';
let snapshot: Snapshot | undefined;
let recent: Trace[] = [];
let selected: Trace | undefined;
let busy = false,
  message = '',
  showJson = false;
const tabs = [
  ['lab', 'lab', '장애 실험실'],
  ['compare', 'chart', '정책 비교'],
  ['quality', 'check', '분류 평가'],
  ['history', 'trace', '요청 기록'],
  ['connect', 'code', 'API 연동'],
] as const;
function page() {
  return tabs.find(([name]) => name === location.hash.slice(1))?.[0] ?? 'lab';
}
function escapeHTML(s: string) {
  return s.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}
function top() {
  return `<header><div class="nav-shell"><a class="brand" href="#lab">${mark}RelayScope</a>
 <nav aria-label="페이지">${tabs.map(([id, symbol, title]) => `<a href="#${id}" ${page() === id ? 'aria-current="page"' : ''}>${icon(symbol, 17)}${title}</a>`).join('')}</nav>
 <a class="github" href="${repo}" target="_blank" rel="noreferrer">GitHub ${icon('arrow', 15)}</a>
 </div></header>`;
}
function intro(title: string, hint: string, extra = '') {
  return `<div class="intro"><div><h1>${title}</h1><p>${hint}</p></div>${extra}</div>`;
}
function settings() {
  return `<form class="panel settings" id="experiment">
   <div class="pane-head"><h2>실험 설정</h2><button class="plain" type="button" id="reset" ${busy ? 'disabled' : ''}>${icon('reset', 15)} 초기화 후 실행</button></div>
   <fieldset ${busy ? 'disabled' : ''}>
     <label for="scenario">장애 시나리오</label>
     <select id="scenario">${scenarios.map((key) => `<option value="${key}" ${key === scenario ? 'selected' : ''}>${cases[key][0]}</option>`).join('')}</select>
     <p id="hint">${cases[scenario][1]}</p>
     <span id="policy-title" class="label">라우팅 정책</span>
     <div role="radiogroup" aria-labelledby="policy-title" class="policy">
     ${labPolicies.map((key) => `<label><input type="radio" name="policy" value="${key}" ${key === policy ? 'checked' : ''}><span>${policies[key]}</span></label>`).join('')}
     </div>
     <button class="primary" type="submit">${busy ? '<i class="spinner"></i>실행 중' : icon('play', 17) + '실험 실행'}</button>
   </fieldset>
 </form>`;
}
function details(t: Trace) {
  const calls = t.steps.filter((s) => s.action !== 'skip').length;
  const backoff = t.steps.reduce((a, s) => a + (s.backoffMs ?? 0), 0);
  return `<section class="panel detail"><div class="pane-head"><h2>호출 타임라인</h2>
   <button class="plain" id="json">${icon(showJson ? 'bars' : 'code', 17)}${showJson ? '타임라인 보기' : 'JSON 보기'}</button></div>
   <div class="facts"><strong>${scenarioOf(t)}</strong><span>${policyOf(t)}</span><span>모델 호출 ${calls}회</span>
   ${backoff ? '<span class="key-wait">대기 ' + ms(backoff) + '</span>' : ''}
   ${t.streamed && t.firstTextMs !== undefined ? '<span>첫 내용 ' + ms(t.firstTextMs) + '</span>' : ''}
   <span class="trace-id">#${t.id.slice(0, 8)}</span></div>
   ${showJson ? `<pre>${escapeHTML(JSON.stringify(t, null, 2))}</pre>` : timeline(t)}
 </section>`;
}
function laboratory() {
  const last = selected ?? recent[0];
  return (
    intro(
      '모델 장애 실험실',
      '모의 요청으로 재시도와 예비 모델 전환 과정을 확인하세요.',
      `<div class="toolbox"><label for="service">서비스</label><select id="service" ${busy ? 'disabled' : ''}><option value="catalog" ${service === 'catalog' ? 'selected' : ''}>Catalog</option><option value="support" ${service === 'support' ? 'selected' : ''}>Support</option></select></div>`,
    ) +
    `<div class="layout">${settings()}<div class="result" aria-live="polite" aria-busy="${busy}">${
      last
        ? diagram(last)
        : `<div class="panel empty">${busy ? '실험 요청을 보내고 있습니다.' : '실험을 실행하면 요청 경로가 표시됩니다.'}</div>`
    }</div></div>
   <div id="circuit" role="status"></div>${last ? details(last) : ''}`
  );
}
function history() {
  const success = recent.filter(ok).length;
  return (
    intro(
      '요청 기록',
      '현재 탭에서 실행한 최근 100건입니다. 행을 선택해 상세 경로를 확인하세요.',
      `<button id="download" class="secondary" ${recent.length ? '' : 'disabled'}>${icon('download')}JSON 내려받기</button>`,
    ) +
    `<section class="panel history">
     <div class="pane-head"><h2>요청 ${recent.length}건</h2><span>완료 ${success}건　실패 ${recent.length - success}건</span></div>
     ${
       recent.length === 0
         ? '<div class="empty">기록이 없습니다. 장애 실험실에서 요청을 보내세요.</div>'
         : recent
             .map(
               (t, n) => `<button class="record" data-index="${n}">
         <span>${new Date(t.startedAt).toLocaleTimeString('ko-KR', { hour12: false })}</span><strong>${t.service}</strong>
         <span>${scenarioOf(t)}</span><span>${policyOf(t)}</span>
         <b class="${ok(t) ? 'ok' : 'bad'}">${outcomes[t.outcome]}</b><span>${ms(t.elapsedMs)}</span>${icon('right')}
       </button>`,
             )
             .join('')
     }
   </section>`
  );
}
function comparison() {
  return (
    intro(
      '정책 비교',
      '로컬 Worker에서 같은 모의 장애 분포로 측정한 결과입니다. 각 정책에 요청 100건을 보냈습니다.',
      `<a class="secondary" target="_blank" rel="noreferrer" href="${repo}/blob/main/reports/run.json">측정 원본 ${icon('arrow', 16)}</a>`,
    ) +
    `<section class="panel comparison">
      <div class="pane-head"><h2>응답 완료율과 모델 호출량</h2><span>Python 평가 · 동시 요청 4개</span></div>
      <div class="scroll-table"><table><thead><tr><th>정책</th><th>응답 완료율</th><th>전체 호출</th><th>예비 호출</th><th>p50</th><th>p95</th></tr></thead>
      <tbody>${labPolicies
        .map((p) => {
          const x = summary[p];
          return `<tr><th>${policies[p]}</th><td><div class="compare-bar"><i style="width:${x.completion_pct}%"></i></div><strong>${x.completion_pct}%</strong></td>
         <td>${x.upstream_calls}회</td><td>${x.backup_calls}회</td><td>${ms(x.p50_ms)}</td><td>${ms(x.p95_ms)}</td></tr>`;
        })
        .join('')}</tbody></table></div>
     <div class="interpret">
      <h3>언제 재시도가 이득일까요?</h3>
      <p>두 폴백 정책의 완료율은 같습니다. 재시도를 허용하면 예비 모델을 10회 덜 호출하고, 주 모델은 20회 더 호출합니다. 예비 모델이 비싸거나 전환을 줄여야 한다면 이 차이가 중요합니다.</p>
      <p>이 실험에서는 즉시 폴백의 p95가 더 짧았습니다. 단, 실패한 응답도 시간 통계에 포함되므로 완료율과 함께 읽어야 합니다.</p>
      <p>각 정책에 정상 50건과 장애 50건을 섞었고, 도중에 끊긴 스트림은 실패로 집계했습니다. 토큰당 비용이나 모델 품질, 실제 서비스의 가용성을 측정한 결과는 아닙니다.</p>
     </div>
   </section>
   <section class="panel quality">
     <div class="pane-head"><h2>실제 예비 모델 검증</h2><span>Qwen2.5 Instruct · 로컬 CPU 추론</span></div>
     <p>주 모델의 장애는 모의 처리하고, 예비 모델만 llama.cpp에서 실행했습니다. 서로 다른 입력 6개를 일반 응답과 스트리밍으로 한 번씩 보냈습니다.</p>
     <div class="quality-results">${[
       [small, '0.5B'],
       [large, '1.5B'],
     ]
       .map(([data, label]) => {
         if (typeof data === 'string' || !data) return '';
         return `<div><strong>${label}</strong><span>응답 완료 ${data.completed}/12</span><span>정확히 일치 ${data.exact}/12</span><b>${data.qualityGate === 'hold' ? '도입 보류' : '기준 통과'}</b></div>`;
       })
       .join('')}</div>
     <p>단어 하나만 요구해도 문장을 덧붙이면 불일치로 셉니다. 0.5B는 PONG 대신 PING을, 1.5B는 3 + 4에 5를 반환했습니다. 이 표본은 출력 계약을 확인하기 위한 소규모 점검용입니다.</p>
     <a target="_blank" rel="noreferrer" href="${repo}/blob/main/docs/evaluation.md">모델별 출력과 재현 방법 ${icon('arrow', 14)}</a>
   </section>`
  );
}
const curl = `curl http://127.0.0.1:8787/v1/chat/completions \\
  -H 'Authorization: Bearer demo' \\
  -H 'Content-Type: application/json' \\
  -H 'x-relay-scenario: outage' \\
  -d '{"model":"chat","messages":[{"role":"user","content":"테스트"}]}'`;
function connect() {
  return (
    intro(
      'API 연동',
      '로컬 실험 모드에서 아래 요청을 실행하세요. 외부 모델 키는 필요하지 않습니다.',
    ) +
    `<section class="panel guide"><h2>로컬 Worker 시작</h2>
 <pre>git clone ${repo}.git
cd relayscope
npm ci
npm run dev</pre>
 <div class="pane-head"><h2>주 모델 장애 재현</h2><button id="copy" class="plain">${icon('copy', 16)}명령 복사</button></div>
 <pre>${escapeHTML(curl)}</pre><p>다른 터미널에서 <code>curl -i</code>로 응답 헤더의 <code>x-relay-path</code>를 확인하세요. 첫 요청은 <code>call,retry,fallback</code>을 거쳐 Birch로 전환됩니다.</p>
 <h2>호출 기록 조회</h2><pre>curl http://127.0.0.1:8787/v1/traces -H 'Authorization: Bearer demo'</pre>
 <p>공개 실험실은 이 브라우저에서만 실행됩니다. 로컬 API와는 기록이 분리됩니다. 실제 Cloudflare 연동에는 별도 서버 설정이 필요합니다.</p>
 <a href="${repo}/blob/main/docs/operations.md" target="_blank" rel="noreferrer">Cloudflare 연동 안내 ${icon('arrow', 14)}</a></section>`
  );
}
function tick() {
  const el = document.getElementById('circuit');
  if (!el) return;
  const parts: string[] = [];
  if (snapshot)
    for (const key of ['primary', 'backup'] as const) {
      const state = snapshot.breakers[key];
      if (state.until) {
        const remaining = Math.max(0, Math.ceil((state.until - Date.now()) / 1000));
        parts.push(
          (key === 'primary' ? 'Atlas' : 'Birch') +
            (remaining
              ? ' 호출 차단 중 · ' + remaining + '초 뒤 복구 확인 가능'
              : ' 복구 확인 대기 중'),
        );
      }
    }
  el.textContent = parts.length
    ? parts.join(' / ') + '　초기화하면 차단을 해제할 수 있습니다.'
    : '';
}
function render() {
  const current = page();
  root.innerHTML =
    top() +
    `<main>${message ? '<p class="alert" role="alert">' + message + '</p>' : ''}
   ${current === 'lab' ? laboratory() : current === 'quality' ? quality(repo) : current === 'history' ? history() : current === 'compare' ? comparison() : connect()}
   <footer><span class="live-dot"></span>${lab.mode} <span>${current === 'quality' || current === 'compare' ? '저장된 평가 결과' : '모의 모델 사용'} · 외부 모델 호출 없음</span></footer></main>`;
  tick();
}
async function experiment() {
  const keyboard = Boolean(document.activeElement?.matches('button:focus-visible'));
  if (busy) return;
  busy = true;
  message = '';
  showJson = false;
  render();
  try {
    snapshot = await lab.run(service, policy, scenario);
    selected = snapshot.traces[0];
    if (selected) recent = [selected, ...recent].slice(0, 100);
  } catch {
    message = '로컬 Worker가 응답하지 않았습니다. 서버를 확인하고 다시 시도하세요.';
  } finally {
    busy = false;
    render();
    if (keyboard && page() === 'lab')
      root.querySelector<HTMLButtonElement>('button.primary')?.focus({ preventScroll: true });
  }
}
root.addEventListener('submit', (e) => {
  e.preventDefault();
  void experiment();
});
root.addEventListener('change', (e) => {
  const input = e.target;
  if (!(input instanceof HTMLInputElement || input instanceof HTMLSelectElement)) return;
  if (input.id === 'variant') {
    selectMode(input.value);
    render();
    document.getElementById('variant')?.focus({ preventScroll: true });
  }
  if (input.id === 'scenario') {
    scenario = input.value as Scenario;
    // A scenario change starts a fresh circuit, so a previous outage can't mask the new fault.
    lab.reset(service, policy);
    snapshot = undefined;
    tick();
    document.getElementById('hint')!.textContent = cases[scenario][1];
  }
  if (input.name === 'policy') {
    policy = input.value as RoutingMode;
    snapshot = undefined;
    tick();
  }
  if (input.id === 'service') {
    service = input.value as Service;
    snapshot = undefined;
    tick();
  }
});
root.addEventListener('click', async (e) => {
  const target = (e.target as Element).closest('button');
  if (!target || target.disabled) return;
  if (target.dataset.group) {
    selectFilter(target.dataset.group);
    render();
    root
      .querySelector<HTMLButtonElement>('[data-group="' + CSS.escape(target.dataset.group) + '"]')
      ?.focus({ preventScroll: true });
    document.querySelector('.samples')?.scrollIntoView({ block: 'nearest' });
  }
  if (target.id === 'json') {
    showJson = !showJson;
    render();
    document.getElementById('json')?.focus({ preventScroll: true });
  }
  if (target.id === 'reset') {
    lab.reset(service, policy);
    selected = undefined;
    snapshot = undefined;
    message = '';
    showJson = false;
    await experiment();
  }
  if (target.dataset.index) {
    selected = recent[Number(target.dataset.index)];
    if (selected) {
      service = selected.service as Service;
      scenario = selected.scenario as Scenario;
      policy = selected.revision.split('-')[1] as RoutingMode;
    }
    snapshot = undefined;
    showJson = false;
    location.hash = 'lab';
  }
  if (target.id === 'download') {
    const a = document.createElement('a');
    a.href = URL.createObjectURL(
      new Blob([JSON.stringify(recent, null, 2)], { type: 'application/json' }),
    );
    a.download = 'relayscope-traces.json';
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  if (target.id === 'copy') {
    try {
      await navigator.clipboard.writeText(curl);
      target.textContent = '복사 완료';
    } catch {
      target.textContent = '아래 명령을 선택해 복사하세요';
    }
  }
});
window.addEventListener('hashchange', () => {
  render();
  window.scrollTo(0, 0);
});
window.setInterval(tick, 1000);
void lab.connect().then(experiment);
