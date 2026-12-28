# RelayScope

**모델이 실패했을 때 언제 다시 호출하고, 언제 다른 모델로 바꿔야 할까?**

RelayScope는 서비스마다 호출 정책을 설정하고, 같은 장애를 재현해 완료율·지연 시간·답변 품질을 비교하는 AI 게이트웨이입니다. Cloudflare Workers에서 실행합니다. 클라이언트는 하나의 모델 이름 `chat`을 사용합니다.

[**장애 실험실 열기**](https://decembaek.github.io/relayscope/) · [**중고거래 분류 평가 보기**](https://decembaek.github.io/relayscope/#quality) · [정책 비교](https://decembaek.github.io/relayscope/#compare)

[오프라인 데모 내려받기](https://github.com/decembaek/relayscope/raw/refs/heads/main/docs/index.html) · [실험 결과와 재현 절차](docs/evaluation.md) · [API와 Cloudflare 연결](docs/operations.md) · [CI](https://github.com/decembaek/relayscope/actions/workflows/ci.yml)

[![503을 반환한 주 모델에 한 번 더 요청한 뒤 예비 모델로 전환한 과정과 타임라인](docs/lab.png)](https://decembaek.github.io/relayscope/)

## 먼저 해 볼 실험

- **주 모델 장애**에서 연달아 세 번 실행하세요. 앞선 두 요청에서 주 모델이 모두 실패하면 세 번째 요청은 곧바로 예비 모델로 갑니다. 다른 서비스의 차단 상태는 독립적입니다.
- **첫 토큰 전 연결 중단**과 **첫 토큰 후 연결 중단**을 비교하세요. 첫 내용이 전달된 뒤에는 두 모델의 답이 한 문장에 섞이지 않도록 전환을 멈춥니다.
- **분류 평가**에서 나눔 행의 질문 열을 선택하세요. 정해진 형식을 지켜도 의도를 틀린 실제 로컬 추론 사례를 볼 수 있습니다.

브라우저 데모는 같은 [라우터](src/core/router.ts)와 [회로 차단기](src/core/circuit.ts)를 메모리에서 실행합니다. 키나 외부 모델이 필요 없습니다. 정책 비교와 분류 평가는 저장된 실험 결과입니다. 이 저장소에는 유료 API나 공개 추론 서버가 연결돼 있지 않습니다.

## 로컬 API 실행

Node.js 24 이상과 Python 3.12를 권장합니다. Python은 평가 도구에 사용합니다.

```sh
git clone https://github.com/decembaek/relayscope.git
cd relayscope
npm ci
npm run dev
```

[로컬 실험실](http://127.0.0.1:8787/)을 열거나 다른 터미널에서 요청합니다. 기본값은 실제 Worker 런타임과 SQLite를 쓰고 모델 응답만 모의 처리하는 `lab` 모드입니다.

```sh
curl -i http://127.0.0.1:8787/v1/chat/completions \
  -H 'Authorization: Bearer demo' \
  -H 'Content-Type: application/json' \
  -H 'x-relay-scenario: outage' \
  -d '{"model":"chat","messages":[{"role":"user","content":"hello"}]}'

curl -s http://127.0.0.1:8787/v1/traces -H 'Authorization: Bearer demo'
```

새 회로라면 `x-relay-path: call,retry,fallback`과 `x-relay-attempts: 3`이 반환됩니다. `x-relay-trace` 값으로 같은 요청의 단계를 찾을 수 있습니다. [Python OpenAI SDK 예제](tools/sdk_example.py)도 제공합니다.

## 설계

```mermaid
flowchart LR
  A["서비스별 키 · chat"] --> B["Worker · 인증 및 요청 검증"]
  B --> C["라우터 · 시간 예산과 재시도"]
  C <--> D[("서비스·버전별 Durable Object<br/>SQLite · 한도, 회로, 추적")]
  C --> E["Cloudflare AI Gateway<br/>주 모델"]
  C --> F["예비 모델<br/>AI Gateway 또는 호환 HTTPS"]
  C --> G["JSON / SSE 응답 검증"]
```

- [서비스 경계](src/index.ts)에서 전용 키로 정책과 분당 한도를 선택합니다. 업스트림 키와 모델 주소는 서버가 관리합니다.
- [Cloudflare 어댑터](src/transport.ts)는 게이트웨이 ID, 요청 제한 시간, 로그 본문 수집 제외, 추적 메타데이터를 보냅니다. RelayScope가 재시도를 제어하므로 게이트웨이에는 한 번의 시도만 요청합니다.
- [Durable Object](src/ledger.ts)는 모델 응답을 기다리는 동안 트랜잭션을 잡지 않습니다. 차단 시간이 지난 뒤에는 한 요청만 복구 확인을 할 수 있습니다.
- [출력 검증](src/core/completions.ts)에서 응답 본문과 SSE 종료 신호를 확인합니다. 분류 서비스는 `allowedLabels`를 설정해 허용되지 않은 답을 사용자에게 보내기 전에 폴백할 수 있습니다. 의미가 맞는지는 [Python 평가기](tools/market.py)가 별도로 검사합니다.

## 측정으로 선택한 정책

동일한 모의 장애 분포를 네 정책에 100건씩 적용했습니다. 아래 p95에는 실패 응답도 포함합니다.

| 정책 | 응답 완료 | 전체 모델 호출 | 예비 모델 호출 | p95 |
|---|---:|---:|---:|---:|
| 단일 호출 | 50/100 | 100 | 0 | 122.56 ms |
| 재시도만 | 60/100 | 120 | 0 | 253.11 ms |
| 즉시 폴백 | **85/100** | **140** | 40 | **215.12 ms** |
| 재시도 후 폴백 | **85/100** | 150 | 30 | 367.17 ms |

이 분포에서 응답 지연이 중요한 서비스에는 **즉시 폴백**을 선택하겠습니다. 재시도를 넣으면 예비 호출 10회를 줄이지만 주 모델을 20회 더 호출합니다. 실제 선택에는 모델별 토큰 단가와 품질 측정이 추가로 필요합니다.

**한국어 분류 실험**에서는 Qwen2.5 0.5B의 형식 오류 두 건을 1.5B가 복구했습니다. 최종 24건 모두 유효한 라벨을 받았지만 12건만 정답이었습니다. 배포 기준을 충족한 조합은 없었습니다. [직접 작성한 평가셋](evaluation/market-v1.json) · [예측 원본과 혼동 행렬](reports/market.json)

## 검증

```sh
npm run check                         # 타입, Worker, Python, 빌드, 보고서 재계산
npx playwright install chromium --only-shell
npm run test:browser                  # 로컬·오프라인·모바일 사용자 흐름
npm run evaluate -- --rounds 5        # 별도 터미널에 npm run dev 필요
```

이 프로젝트의 범위는 텍스트 Chat Completions 일부와 소규모 서비스 운영 실험입니다. 도구 실행, 멀티모달, 과금 정산은 지원하지 않습니다. 실제 추론은 로컬 CPU에서 진행했고, Cloudflare 외부 연결은 테스트 대역으로 검증했습니다. 공개 수치로 운영 가용성이나 모델 일반 성능을 추정할 수 없습니다.
