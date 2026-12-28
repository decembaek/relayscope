import market from '../reports/market.json';
import data from '../evaluation/market-v1.json';
import { icon } from './labels';

const labels = ['BUY', 'SELL', 'GIVE', 'ASK'] as const;
const categories = { BUY: '구매', SELL: '판매', GIVE: '나눔', ASK: '질문', invalid: '형식 오류' };
const modes = {
  guarded: '0.5B + 형식 오류 시 1.5B 폴백',
  small: '0.5B 단독',
  forced: '주 모델 장애 시 1.5B로 전환',
};
type Mode = keyof typeof modes;
let mode: Mode = 'guarded';
let filter = 'errors';
const safe = (text: string) =>
  text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
function cases() {
  return data.cases.map((task) => {
    const row = market.observations.find((r) => r.id === task.id && r.variant === mode)!;
    const label = row.answer.trim();
    const prediction = data.labels.includes(label) ? label : 'invalid';
    return {
      ...task,
      ...row,
      prediction,
      hit: prediction === task.expected,
      backup: row.steps.at(-1)?.slot === 'backup',
    };
  });
}
export function selectMode(value: string) {
  if (Object.hasOwn(modes, value)) mode = value as Mode;
  filter = 'errors';
}
export function selectFilter(value: string) {
  filter = value;
}
export function quality(repo: string) {
  const rows = cases();
  const summary = market.summary[mode];
  const groups = { all: '전체', errors: '오분류', backup: '예비 모델' };
  const visible = rows.filter(
    (row) =>
      filter === 'all' ||
      (filter === 'errors' && !row.hit) ||
      (filter === 'backup' && row.backup) ||
      filter === row.expected + '-' + row.prediction,
  );
  const matrix = labels
    .map(
      (actual) => `<div class="matrix-row">
    <b>${categories[actual]}</b>
    ${[...labels, 'invalid' as const]
      .map((pred) => {
        const count = summary.matrix[actual][pred];
        const id = actual + '-' + pred;
        return `<button data-group="${id}" aria-pressed="${filter === id}" aria-label="실제 ${categories[actual]}, 예측 ${categories[pred]} ${count}건" ${count === 0 ? 'disabled' : ''} class="${actual === pred ? 'hit' : 'miss'}" style="--weight:${8 + count * 8}%">${count}</button>`;
      })
      .join('')}
  </div>`,
    )
    .join('');
  return `<div class="intro"><div><h1>분류 품질 검증</h1><p>직접 만든 중고거래 글 24건에 대한 Qwen2.5 로컬 추론 결과입니다.</p></div>
    <div class="toolbox"><label for="variant">실험 조건</label><select id="variant">${Object.entries(
      modes,
    )
      .map(
        ([id, title]) => `<option value="${id}" ${id === mode ? 'selected' : ''}>${title}</option>`,
      )
      .join('')}</select></div></div>
    <div class="quality-grid">
     <section class="panel matrix">
       <div class="pane-head"><h2>실제 의도와 모델 예측</h2><span>단위 · 건</span></div>
       <div class="matrix-row"><span>실제 ＼ 예측</span><span>구매</span><span>판매</span><span>나눔</span><span>질문</span><span>형식 오류</span></div>
       ${matrix}
       <p>숫자를 선택하면 해당 글만 아래에 표시됩니다.</p>
     </section>
     <section class="panel gate">
       <div class="pane-head"><h2>배포 전 평가</h2><b>${summary.gate === 'hold' ? '도입 보류' : '통과'}</b></div>
       <dl>
       ${[
         ['형식 준수', summary.valid],
         ['분류 정답', summary.correct],
         ['형식이 맞는 오답', summary.wrong_valid],
         ['예비 모델 호출', summary.backup_calls],
       ]
         .map(
           ([label, value]) =>
             `<div><dt>${label}</dt><dd>${value}<small> / ${summary.n}</small></dd></div>`,
         )
         .join('')}
       </dl>
       <p>형식 준수 100%, 전체 정답률 90% 이상, 의도별 재현율 80% 이상을 모두 요구했습니다.</p>
       <a target="_blank" rel="noreferrer" href="${repo}/blob/main/reports/market.json">평가 원본 ${icon('arrow', 14)}</a>
     </section>
    </div>
    <section class="panel samples"><div class="pane-head"><h2 aria-live="polite">분류 사례 ${visible.length}건</h2><div class="slice">${Object.entries(
      groups,
    )
      .map(
        ([id, label]) =>
          `<button data-group="${id}" aria-pressed="${filter === id}">${label}</button>`,
      )
      .join('')}</div></div>
    ${
      visible
        .map(
          (row) => `<div class="sample">
      <span>${safe(row.text)}</span><span>정답 <b>${safe(row.expected)}</b></span><span>예측 <strong class="${row.hit ? 'ok' : 'bad'}">${safe(row.answer)}</strong></span>
      <span>${row.backup ? '예비 모델' : '주 모델'}</span>
    </div>`,
        )
        .join('') || '<p class="empty">해당하는 글이 없습니다.</p>'
    }
    </section>
    <section class="panel quality"><h2>같은 글에도 답이 달라질 수 있습니다</h2>
     <p>0.5B가 형식을 어긴 두 글은 예비 모델이 모두 맞혔습니다. 하지만 첫 번째 구매 글의 예측도 재실행 때 구매에서 판매로 바뀌었습니다. 두 모델의 기존 답을 고정하고 형식 오류만 교체하면 13건이 맞고, 실제로 다시 호출하면 12건이 맞습니다.</p>
     <a target="_blank" rel="noreferrer" href="${repo}/blob/main/docs/evaluation.md">평가 방법과 한계 ${icon('arrow', 14)}</a>
    </section>`;
}
