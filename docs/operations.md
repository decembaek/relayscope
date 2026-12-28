# API와 운영 가이드

[처음으로](../README.md) · [실험 재현](evaluation.md)

## 실행 환경

| 환경 | 모델 호출 | 상태 저장 | 시작 |
|---|---|---|---|
| 브라우저 | 모의 응답 | 현재 탭 메모리 | [index.html](index.html)을 내려받아 열기 |
| 로컬 실험실 | 모의 응답 | 로컬 Durable Object의 SQLite | `npm run dev` |
| 외부 연결 모드 | 운영자가 지정한 모델 | 실행 환경의 Durable Object | `npm run dev:live` |
| CI 검증 | 외부 요청을 가로채 고정 응답 반환 | Miniflare SQLite | `npm run test:bundle` |

`live`는 빌드 설정의 이름입니다. `npm run build -- --mode live`는 로컬 파일만 만듭니다. 외부 모델에 연결하려면 실제 계정과 인증 정보가 필요하고 호출 비용이 발생할 수 있습니다. 웹 실험실에는 실서비스 키 입력란이 없으며 외부 모델을 호출하지 않습니다.

## API

`GET /healthz`는 이름과 실행 모드만 반환합니다. 키 유효성, 모델 상태, 배포 준비 상태를 보장하지 않습니다. 아래 경로에는 모두 `Authorization: Bearer <서비스 키>`가 필요합니다.

| 경로 | 역할 |
|---|---|
| `GET /v1/models` | 서비스가 쓸 수 있는 논리 모델 `chat` |
| `POST /v1/chat/completions` | JSON 요청을 받아 Chat Completions 형식의 JSON 또는 SSE를 반환 |
| `GET /v1/traces` | 이 서비스와 정책 버전의 최근 100개 라우팅 기록과 회로 상태 |

`Content-Type: application/json`을 사용합니다. 요청은 64 KiB까지, 메시지는 1~64개까지 받습니다. 각 메시지의 `role`은 `user`, `assistant`, `system` 중 하나이며 `content`는 길이 1~24,000인 문자열입니다. 응답은 업스트림별 2 MiB로 제한합니다.

```json
{
  "model": "chat",
  "messages": [{"role": "user", "content": "한 문장으로 대답해 주세요."}],
  "temperature": 0,
  "max_tokens": 128,
  "stream": false
}
```

`temperature`는 0~2, `max_tokens`는 1~4096(기본 512), `stream`의 기본값은 `false`입니다. 도구, 이미지, `response_format` 등 알 수 없는 필드는 400으로 거절합니다. 텍스트 일부를 보낸 이후의 SSE 오류는 HTTP 상태가 이미 200일 수 있습니다. `data: [DONE]`과 종료 사유를 확인하고, 오류 이벤트 또는 이른 연결 종료는 미완료로 처리하세요.

**응답 헤더**

- `x-relay-trace`와 `x-relay-version`으로 한 요청과 정책 버전을 식별합니다.
- `x-relay-path`는 `call,retry,fallback`과 같은 단계 순서이고 `x-relay-attempts`는 `skip`을 뺀 호출 수입니다. `x-relay-slot`은 마지막 단계의 대상입니다.
- `x-relay-remaining`은 서비스가 현재 분에 더 보낼 수 있는 요청 수입니다. 내부 재시도는 이 한도를 추가로 사용하지 않습니다. 서비스 한도에 걸리면 모델에 보내기 전에 429와 `Retry-After`를 반환합니다.
- 인증이나 본문 검증에서 거절한 요청은 라우터에 도달하지 않아 추적 ID가 없습니다.

## 로컬 장애 주입

`demo`와 `demo-support`는 각각 `catalog`와 `support`에 연결됩니다. 로컬 루프백에서만 lab 키를 허용합니다. `x-relay-run`(영문 소문자·숫자·밑줄·붙임표 1~48자)으로 실험 상태를 분리합니다. `/v1/traces`를 조회할 때도 같은 키, run, 정책을 사용하세요. UI는 임의의 run을 발급하므로 기본 curl 세션과 분리됩니다.

- `x-relay-policy`는 `single`, `retry`, `failover`, `resilient` 중 하나이며 기본값은 `resilient`입니다.
- `x-relay-scenario`는 `healthy`(기본), `transient`, `outage`, `all-down`, `rate-limit`, `timeout`, `invalid`, `denied`, `cut-before`, `cut-after` 중 하나입니다. 마지막 두 경우에는 `stream: true`가 필요합니다.

```sh
curl -iN http://127.0.0.1:8787/v1/chat/completions \
  -H 'Authorization: Bearer demo' -H 'Content-Type: application/json' \
  -H 'x-relay-run: stream-demo' -H 'x-relay-scenario: cut-after' \
  -d '{"model":"chat","stream":true,"messages":[{"role":"user","content":"hello"}]}'
curl -s http://127.0.0.1:8787/v1/traces \
  -H 'Authorization: Bearer demo' -H 'x-relay-run: stream-demo'
```

선택적으로 별도 Python 가상환경에 `openai==2.48.0`을 설치하고 `python3 tools/sdk_example.py`로 JSON·SSE를 검사할 수 있습니다. 클라이언트 재시도는 `max_retries=0`으로 끕니다. SDK와 라우터가 모두 재시도하면 호출 수가 곱해집니다.

## Cloudflare AI Gateway 연결

1. [Cloudflare REST API](https://developers.cloudflare.com/ai-gateway/usage/rest-api/)에서 지원하는 모델과 게이트웨이를 선택합니다. 해당 게이트웨이에 한정한 Individual AI Gateway Run 권한 등 필요한 범위의 토큰을 준비합니다. 제공자 연결과 결제 설정은 계정에서 확인합니다.
2. 별도 예비 모델을 지정합니다. `backup`은 `primary`와 같은 Cloudflare 형식 또는 `compatible` 형식을 지원합니다. 같은 계정과 게이트웨이를 공유하면 그 경로 자체의 장애가 양쪽에 영향을 줄 수 있습니다. 다른 제공자에 데이터를 보내도 되는 서비스에서만 폴백을 허용하세요.
3. 아래 예시를 **로컬** `.dev.vars.live`에 한 줄로 저장하고 값을 교체합니다. 예시의 계정, 호출 키, 모델, 주소는 모두 무효화된 예시입니다. 운영 키는 서비스마다 독립적으로 발급합니다. 저장소와 로그에 실제 키를 남기지 마세요.

```dotenv
RELAY_CONFIG='{"revision":"r1","services":[{"id":"catalog","policy":"failover","key":"<service-key>","rpm":60,"allowedLabels":["BUY","SELL","GIVE","ASK"]},{"id":"support","policy":"resilient","key":"<another-service-key>","rpm":30}],"primary":{"provider":"cloudflare","account":"<32-hex-account-id>","gateway":"my-gateway","model":"vendor/primary","token":"<gateway-token>"},"backup":{"provider":"compatible","origin":"https://standby.invalid","model":"vendor/backup","token":"<backup-token>"},"timeoutMs":8000,"budgetMs":30000}'
```

4. `npm run dev:live` 후 `GET /healthz`의 `mode`가 `live`인지 확인합니다. `GET /v1/models`에 서비스 키를 보내면 과금되는 추론 없이 설정과 인증을 검사할 수 있습니다. 설정 실패는 503, 인증 실패는 401입니다. `x-relay-*`와 `cf-aig-*`를 클라이언트가 보내면 400입니다.
5. 외부 호출을 시작하기 전에는 예산, 로깅, 데이터 이전 범위와 모델별 출력 검사를 검토하세요. 배포하는 경우 `RELAY_CONFIG`는 서버의 비밀 바인딩으로만 제공합니다. 이 저장소는 자동 배포를 수행하지 않습니다.

[스키마](../src/config.ts)는 서비스 1~32개, 중복 없는 서비스 ID와 32~160자 서비스 키(영문·숫자·밑줄·붙임표), 분당 한도 1~6000을 허용합니다. 실제 설정 크기는 비밀 바인딩 한도 안에 두세요. `compatible.origin`은 경로·쿼리·인증 정보·마지막 슬래시가 없는 HTTPS origin입니다. 서버가 `/v1/chat/completions`를 붙이고 리다이렉트를 따라가지 않습니다. 호출자가 입력한 주소나 헤더를 업스트림에 전달하지 않습니다.

Cloudflare 어댑터는 `https://api.cloudflare.com/client/v4/accounts/{account}/ai/v1/chat/completions`에 게이트웨이 ID와 별도 Bearer 토큰을 보냅니다. [시간 제한과 재시도](https://developers.cloudflare.com/ai-gateway/configuration/request-handling/)는 `cf-aig-request-timeout`과 `cf-aig-max-attempts: 1`로 요청합니다. `cf-aig-skip-cache: true`를 설정하고 `cf-aig-metadata`에 서비스, 버전, 추적 ID, 대상, 시도 번호를 넣습니다. [Cloudflare 내장 폴백](https://developers.cloudflare.com/ai-gateway/configuration/fallbacks/)과 별도로, 이 프로젝트는 **Worker에서** 요청별 전환 여부와 회로 상태를 결정합니다.

## 호출 결정을 내리는 기준

| 조건 | 처리 |
|---|---|
| 네트워크 오류, 일반적인 5xx, 429 | 정책이 허용하면 주 모델만 최대 한 번 재시도합니다. 예비 모델과 복구 확인은 한 번만 호출합니다. |
| `Retry-After` | 초 또는 HTTP 날짜를 읽습니다. 최소 50~99 ms 지터와 비교해 큰 값을 선택합니다. 250 ms를 넘기면 대기 재시도를 생략합니다. 회로를 쓰는 정책에서는 양의 힌트를 차단 시간으로 적용합니다(최대 하루). |
| 408, 504, 시간 초과, 잘못된 JSON, 첫 텍스트 전 스트림 중단 | 같은 모델을 다시 호출하지 않고 남은 예산과 정책에 따라 다음 모델로 넘어갑니다. |
| 일반 4xx, 인증 실패, 콘텐츠 필터, 명시적 거부 | 다른 모델에 원문을 다시 보내지 않습니다. 업스트림 인증 오류는 502로 변환하고 상세 내용은 숨깁니다. |
| 첫 텍스트 전송 이후 연결 중단 | 다른 모델의 출력을 섞지 않습니다. `interrupted`를 기록하고 SSE 오류로 종료합니다. |
| 호출자 취소 | 이후 전송을 중지하고 회로 실패로 세지 않습니다. 이미 보낸 요청에 대한 공급자 과금 취소는 보장되지 않습니다. |
| `allowedLabels` 위반 | `stop`으로 끝나고 공백을 제외한 출력이 허용값 하나와 같은지 검사합니다. 위반 시 재시도 없이 폴백하며, 회로 실패로 세지 않습니다. 모두 위반하면 502입니다. |

분류용 `allowedLabels`에는 서로 다른 대문자 식별자 2~32개를 지정합니다. 전체 라벨을 확인해야 하므로 이 서비스의 스트리밍 요청은 400으로 거절합니다. 형식이 맞는 오답은 실시간에 판별할 수 없습니다. 별도 [배포 전 평가](evaluation.md)를 사용하세요.

## 상태와 운영 한계

- 실험실의 단일 시도 제한은 320 ms, 전체 라우팅 예산은 1.5초입니다. 외부 연결 기본값은 8초와 30초입니다. 대기, 재시도, 스트리밍이 하나의 예산을 공유합니다. 주 모델에 배정할 때 예비 경로에 `min(시도 제한, 전체 예산 / 3)`을 남깁니다. 첫 텍스트 전송 후 스트리밍에는 전체 기한만 적용합니다. 인증·저장·네트워크 비용까지 포함한 사용자의 응답 시간 상한은 아닙니다.
- `failover`와 `resilient`는 각 대상의 연속 실패 요청 두 건에 회로를 엽니다. 한 요청 안의 재시도를 두 번의 실패로 세지 않습니다. 기본 차단 시간은 실험실 6.5초, 외부 연결 15초입니다. 이후 복구 확인 한 건에만 만료 가능한 권한을 줍니다. 이전 세대의 늦은 응답은 현재 회로를 닫을 수 없습니다.
- SQLite에는 모델·상태·시간·사용량 등 메타데이터만 기록합니다. `cf-aig-collect-log-payload: false`로 [Gateway 본문 저장 제외](https://developers.cloudflare.com/ai-gateway/observability/logging/)를 요청합니다. 공급자 자체의 기록, 청구 메타데이터, 플랫폼의 관측 설정은 별도로 검토해야 합니다.
- 할당량·회로·기록을 하나의 서비스/정책 버전별 Durable Object가 관리합니다. 상태 조회에 실패하면 모델 호출을 막습니다. 호출 후 기록 저장은 최선형이므로 청구 원장에 사용할 수 없습니다. 키를 가진 서비스는 자기 기록을 볼 수 있습니다. 운영 전에는 조회 권한과 데이터 보존 주기를 따로 설계하는 편이 좋습니다.
- `revision`을 바꾸면 새 한도 창과 회로로 시작합니다. 이전 버전으로 되돌리면 해당 버전의 기존 상태가 남아 있을 수 있습니다. 오래된 버전과 lab run의 자동 삭제, 고처리량 부하 검증, 지역별 비용 측정은 구현 범위에 포함되지 않았습니다.
