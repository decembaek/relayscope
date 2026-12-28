import type { Scenario } from '../src/fixtures';
import type { RoutingMode } from '../src/core/policy';
import type { Step, Trace } from '../src/core/types';

export const cases: Record<Scenario, [string, string]> = {
  outage: ['503 · 주 모델 장애', 'Atlas가 모든 요청에 503을 반환합니다.'],
  transient: ['503 · 일시적 장애', 'Atlas가 한 번 실패한 뒤 재시도에 성공합니다.'],
  'rate-limit': ['429 · 호출 한도 초과', 'Atlas가 8초 이후에 다시 요청하라고 응답합니다.'],
  timeout: ['응답 시간 초과', 'Atlas가 첫 응답 제한인 320ms를 넘깁니다.'],
  invalid: ['잘못된 응답 형식', 'HTTP 200이지만 답변이 비어 있습니다.'],
  denied: ['401 · 인증 오류', '인증에 실패하면 다른 모델로 전송하지 않습니다.'],
  'all-down': ['전체 모델 장애', 'Atlas와 Birch 모두 503을 반환합니다.'],
  'cut-before': ['첫 토큰 전 연결 중단', '역할 정보만 도착하고 스트림이 끊깁니다.'],
  'cut-after': ['첫 토큰 후 연결 중단', '답변 일부를 보낸 뒤 스트림이 끊깁니다.'],
  healthy: ['정상 응답', '두 모델 모두 정상적으로 동작합니다.'],
};
export const policies: Record<RoutingMode, string> = {
  single: '단일 호출',
  retry: '재시도만',
  failover: '즉시 폴백',
  resilient: '재시도 후 폴백',
};
export const outcomes: Record<Trace['outcome'], string> = {
  primary: '주 모델 성공',
  retried: '재시도 성공',
  recovered: '폴백 성공',
  failed: '요청 실패',
  interrupted: '스트림 중단',
  cancelled: '요청 취소',
};
export const reasons: Record<Step['result'], string> = {
  ok: '성공',
  rate_limited: '호출 제한',
  timeout: '시간 초과',
  network: '연결 실패',
  upstream_error: '서버 오류',
  rejected: '요청 거절',
  bad_response: '형식 오류',
  invalid_label: '분류값 오류',
  deadline: '시간 소진',
  cancelled: '취소',
  stream_interrupted: '연결 중단',
  circuit_open: '호출 차단',
  state_unavailable: '상태 오류',
};
export const actions: Record<Step['action'], string> = {
  call: '첫 호출',
  retry: '재시도',
  fallback: '폴백',
  skip: '우회',
  probe: '복구 확인',
};
export const ok = (t: Trace) => ['primary', 'retried', 'recovered'].includes(t.outcome);
export const scenarioOf = (t: Trace) => cases[t.scenario as Scenario]?.[0] ?? '직접 호출';
export const policyOf = (t: Trace) =>
  policies[t.revision.split('-')[1] as RoutingMode] ?? t.revision;
export const ms = (n: number) => Math.round(n).toLocaleString('ko-KR') + ' ms';
export function explain(t: Trace) {
  const first = t.steps[0];
  if (!first) return '모델 호출 전에 처리가 중단됐습니다.';
  if (t.outcome === 'interrupted') return '답변 일부가 전달되어 다른 모델로 전환하지 않았습니다.';
  if (t.outcome === 'retried') return '일시적인 장애로 Atlas를 다시 호출해 답변을 받았습니다.';
  if (t.outcome === 'primary')
    return first.action === 'probe'
      ? '복구 확인에 성공해 Atlas로 다시 요청을 보냅니다.'
      : 'Atlas가 첫 호출에 응답했습니다.';
  if (t.error === 'rejected') return '인증 오류를 확인했습니다. 재시도와 폴백을 중단했습니다.';
  if (t.error === 'circuit_open') return '모든 경로가 잠시 차단됐습니다. 잠시 뒤 다시 실행하세요.';
  if (t.outcome === 'failed')
    return '허용된 경로에서 답변을 받지 못했습니다. 아래 호출 기록을 확인하세요.';
  if (first.action === 'skip')
    return '연속 실패로 Atlas 호출을 생략하고 Birch로 바로 전환했습니다.';
  if (first.result === 'rate_limited') return '8초 대기 대신 Birch로 전환했습니다.';
  if (first.result === 'timeout') return '첫 응답 제한을 넘겨 Birch에서 답변을 받았습니다.';
  if (first.result === 'stream_interrupted')
    return '첫 토큰을 보내기 전에 연결이 끊겨 Birch로 전환했습니다.';
  if (first.result === 'bad_response') return 'Atlas의 응답이 비어 있어 Birch로 전환했습니다.';
  return t.steps.length === 3
    ? 'Atlas 호출이 두 번 실패해 Birch에서 답변을 받았습니다.'
    : 'Atlas 장애를 감지해 즉시 Birch로 전환했습니다.';
}

const icons = {
  lab: '<path d="M9 3h6M10 3v6L4 19q-1 2 2 2h12q3 0 2-2L14 9V3M7 14h10"/>',
  trace:
    '<path d="M4 5h16M4 12h16M4 19h16"/><circle cx="9" cy="5" r="2" fill="white"/><circle cx="16" cy="12" r="2" fill="white"/><circle cx="7" cy="19" r="2" fill="white"/>',
  play: '<path d="M7 4.5v15l12-7.5z" fill="currentColor"/>',
  reset: '<path d="M3 6v5h5M4 11a8 8 0 1 1 2 7"/>',
  arrow: '<path d="M5 18 18 5M6 5h12v12"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  console: '<rect x="3" y="4" width="18" height="16" rx="3"/><path d="m7 9 3 3-3 3m6 0h4"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  pause: '<path d="M8 6v12m8-12v12"/>',
  warning: '<path d="M12 6v7m0 4h.01"/><circle cx="12" cy="12" r="10"/>',
  code: '<path d="m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
  copy: '<rect x="8" y="8" width="12" height="13" rx="2"/><path d="M16 5V4a1 1 0 0 0-1-1H5a2 2 0 0 0-2 2v10a1 1 0 0 0 1 1h1"/>',
  download: '<path d="M12 3v12m-5-5 5 5 5-5M4 16v3q0 2 2 2h12q2 0 2-2v-3"/>',
  bars: '<path d="M3 5h6v3H3zm7 6h5v3h-5zm6 6h5v3h-5z"/>',
  branch: '<path d="M4 12h7q2 0 2-2V7q0-2 2-2h5m-7 6v6q0 2 2 2h5m-2-16 2 2-2 2m0 10 2 2-2 2"/>',
  right: '<path d="m10 6 6 6-6 6"/>',
  chart: '<path d="M4 19V9m6 10V4m6 15V7m5 12H2"/>',
};
export function icon(name: keyof typeof icons, size = 18) {
  return `<svg aria-hidden="true" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round" viewBox="0 0 24 24">${icons[name]}</svg>`;
}
export const mark = `<svg aria-hidden="true" width="35" height="35" viewBox="0 0 36 36" fill="none" stroke-linecap="round" stroke-width="4.5"><rect x="1" y="1" width="34" height="34" rx="10" fill="#006956"/><path d="M8 12h3c7 0 6 12 13 12h4" stroke="#9BE7B4"/><path d="M8 24h3c7 0 6-12 13-12h4" stroke="white"/></svg>`;
