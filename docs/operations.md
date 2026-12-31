# RelayScope Gateway 설정과 운영

[처음으로](../README.md) · [로컬 모델 실행](serving.md) · [실험 기록](evaluation.md)

## 실행 중인 모델 서버 연결

`relayscope-gateway --init my.local.yaml`로 파일을 만들고 이름과 주소를 수정합니다. `--init`은 기존 파일을 덮어쓰지 않습니다. `*.local.yaml`은 이 저장소의 커밋 대상에서 제외됩니다.

```yaml
models:
  - name: local-chat
    url: http://127.0.0.1:8000/v1
  - name: standby-chat
    url: http://127.0.0.1:8001/v1
```

```sh
relayscope-gateway --check my.local.yaml
relayscope-gateway my.local.yaml --port 8787
```

`--check`는 파일과 환경 변수만 검사합니다. 모델이 실제로 로드됐는지는 요청을 보내서 확인합니다. 중복된 YAML 키, 알 수 없는 옵션, 누락된 비밀 값은 시작 전에 거절합니다. 설정은 시작할 때 한 번 읽습니다.

| 입력하는 URL | 실제 POST 경로 |
|---|---|
| `http://127.0.0.1:8000` | `http://127.0.0.1:8000/v1/chat/completions` |
| `http://127.0.0.1:8000/v1/` | `http://127.0.0.1:8000/v1/chat/completions` |
| `https://example.org/tenant/v1` | `https://example.org/tenant/v1/chat/completions` |
| `https://example.org/api/chat/completions` | 입력 경로 그대로 |

대상은 OpenAI 호환 Chat Completions 형식을 제공해야 합니다. 공급자의 고유 프로토콜이나 네이티브 Ollama `/api/chat`은 변환하지 않습니다. URL에 사용자 정보나 쿼리·프래그먼트를 넣을 수 없고 리다이렉트를 따라가지 않습니다. 외부 서버에는 HTTPS를 사용하세요.

## 설정을 늘릴 때

[전체 예시](../examples/advanced.yaml) · [Ollama 예시](../examples/ollama.yaml) · [llama.cpp 예시](../examples/llama-cpp.yaml) · [검증 코드](../src/relayscope/config.py)

```yaml
revision: product-v2
models:
  - name: local-chat
    url: http://127.0.0.1:8000/v1
    timeout_ms: 4000
  - name: standby-chat
    url: https://inference.example.org/v1
    api_key_env: BACKUP_API_KEY
    input_usd_per_million: 0.25
    output_usd_per_million: 1.00
  - name: local-classifier
    url: http://127.0.0.1:8001/v1
    route: intent
labels:
  intent: [BUY, SELL, GIVE, ASK]
policy:
  retries: 0
  timeout_ms: 8000
  deadline_ms: 20000
  circuit_failures: 2
  cooldown_ms: 15000
  cache_ttl_s: 0
  rpm: 120
services:
  - id: catalog
    key_env: CATALOG_RELAY_KEY
    routes: [chat, intent]
    rpm: 30
```

- `url`을 쓰는 경우 `name`은 업스트림 모델명입니다. `model`로 적을 수도 있습니다. `route`의 기본값은 `chat`입니다. 같은 라우트에 속한 모델을 파일에 등장하는 순서로 시도합니다. 라우트당 최대 8개입니다.
- 클라이언트는 `model`에 `chat` 또는 `intent`처럼 라우트 이름을 보냅니다. 생략하면 `chat`입니다. 클라이언트가 공급자 주소와 정책을 선택할 수 없습니다.
- 모델의 `api_key_env`는 공급자에게 보낼 Bearer 토큰의 **환경 변수 이름**입니다. 해당 필드를 생략하면 인증 헤더도 보내지 않습니다. 클라이언트가 제공한 인증 정보와 쿠키는 전달하지 않습니다.
- 로컬 모델은 `name`으로도 직접 호출할 수 있습니다. 서비스의 `routes`에 `chat`만 허용하면 직접 선택은 차단됩니다. 라벨 검증도 라우트별이므로 검증이 필요한 서비스에는 해당 라우트만 허용하세요.
- `services`가 있으면 `/v1/*`와 `/metrics`에 `Authorization: Bearer <서비스 키>`가 필요합니다. `/healthz`와 `/readyz`는 공개되며 `/admin/*`는 [별도 관리자 키](serving.md)가 필요합니다. 키는 서비스별로 다른 충분히 긴 임의 문자열을 사용합니다. 최소 16자이며 `key_env`가 가리키는 환경 변수에서 읽습니다. `routes`를 생략하면 모든 라우트를 허용합니다.
- `labels`가 있는 라우트에서는 일반 텍스트 JSON만 허용합니다. 공백을 제거한 응답이 허용한 값과 같고 `finish_reason`이 `stop`일 때만 통과합니다. 실패하면 다음 모델로 전환하며 같은 모델에 재시도하거나 장애로 세지 않습니다. 모든 후보가 형식 검사에서 탈락하면 502가 반환됩니다.
- `log_requests: true`를 최상위에 추가하면 요청 종료 시 메타데이터 JSON을 표준 오류로 출력합니다. `revision`은 변경을 추적하기 위한 운영자 지정 문자열입니다.

## 호출 정책

| `policy` 필드 | 기본값 | 의미 |
|---|---:|---|
| `retries` | 1 | 주 모델이 최초 호출 후 재시도할 횟수. 0이면 즉시 폴백. 예비 모델의 기본값은 0이며 각 모델의 `retries`로 재정의 가능 |
| `timeout_ms` | 8000 | 한 번의 요청에서 전체 JSON 또는 첫 유효 SSE 출력을 받을 때까지의 제한. 각 모델에서도 설정 가능 |
| `deadline_ms` | 30000 | 재시도·대기·폴백·스트리밍을 합한 전체 라우팅 예산 |
| `backoff_ms` | 75 | 재시도 전 기본 대기 시간. 시도마다 두 배로 늘리고 65~100% 사이의 지터 적용 |
| `max_backoff_ms` | 500 | 재시도 대기 상한. 초과하면 대기 없이 다음 후보로 전환 |
| `circuit_failures` | 2 | 연속 실패한 논리 요청 수. 0이면 차단 기능 해제 |
| `cooldown_ms` | 15000 | 차단 후 복구 확인까지의 시간 |
| `rpm` | 0 | 서비스별 분당 요청 수. 0이면 무제한. 동일 요청의 내부 시도는 추가 차감하지 않음 |
| `max_in_flight` | 64 | 프로세스 전체의 동시 요청 한도. 초과 시 503 |
| `cache_ttl_s` | 0 | 응답 캐시 유효 시간. 0이면 캐시 해제 |

다음 후보가 있으면 남은 예산의 1/3과 기본 시도 제한 중 작은 값을 다음 후보를 위해 남깁니다. 오류의 `Retry-After`가 초 또는 HTTP 날짜로 제공되면 최대 하루까지 인정합니다. 지터보다 긴 대기 시간을 요구하면 공급자 값을 우선하며, 허용한 대기 상한을 넘기는 경우 현재 모델의 재시도를 건너뜁니다. 차단 기능이 켜져 있으면 최종 실패에서 받은 대기 힌트만큼 해당 경로를 차단합니다.

재시도를 두 번 했더라도 한 요청의 최종 실패 한 건으로 판단합니다. 차단이 끝날 때 단 하나의 요청만 해당 모델을 시험합니다. 나머지는 다음 모델로 넘어갑니다. 늦게 도착한 이전 요청의 결과는 새 회로 상태를 덮어쓸 수 없습니다. 전체 시간 초과와 호출자 취소는 이후 전송을 중단합니다. 이미 공급자에 전달한 입력의 처리나 과금 취소는 보장할 수 없습니다.

## API와 진단

| 경로 | 반환값 |
|---|---|
| `GET /healthz` | 게이트웨이 프로세스 상태 |
| `GET /readyz` | 준비된 복제본, 필요 시 기동할 수 있는 모델 또는 URL 대상이 있으면 200 |
| `GET /v1/models` | 현재 서비스에 허용한 라우트와 로컬 모델 이름 |
| `GET /v1/serving` | 허용된 로컬 모델의 복제본·기동 상태와 호출 수 |
| `GET /admin/models` | 관리자 전용 프로세스 정보와 예약 메모리 |
| `POST /admin/models/{name}/{start,stop,restart}` | 관리자 전용 모델 실행·중지·재시작 |
| `POST /v1/chat/completions` | 표준 JSON 또는 `stream: true`인 SSE 응답 |
| `GET /v1/traces` | 현재 서비스의 최근 100개 요청과 회로·누적 지표 |
| `GET /metrics` | 현재 서비스의 Prometheus 카운터 |

```sh
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"chat","messages":[{"role":"user","content":"안녕하세요"}],"stream":true}'
curl -s http://127.0.0.1:8787/v1/traces
curl -s http://127.0.0.1:8787/metrics
```

응답의 `X-Relay-Trace`를 추적 기록의 `id`와 연결하세요. `X-Relay-Path`에는 `call`, `retry`, `fallback`, `skip`, `probe` 등의 순서가 들어갑니다. `X-Relay-Attempts`는 차단으로 생략한 시도를 빼고 셉니다. `X-Relay-Model`은 마지막 대상 모델이며 `X-Relay-Cache`는 `hit`, `miss` 또는 `bypass`입니다. `X-Relay-Revision`은 서버가 읽은 설정 버전입니다.

입력 본문은 1 MiB 미만, 업스트림 응답은 8 MiB 이하, SSE 이벤트는 512 KiB 이하로 제한합니다. 한 개의 선택지와 일반 텍스트 또는 함수 도구 요청을 지원합니다. 게이트웨이는 도구를 실행하지 않습니다. 첫 텍스트나 도구 호출 조각을 보낸 이후 실패하면 오류 이벤트로 끝내고 다른 모델의 답을 덧붙이지 않습니다. HTTP 200이라도 종료 사유와 `data: [DONE]`을 함께 확인하세요. 지원하는 필드는 [프로토콜 코드](../src/relayscope/protocol.py)에 있습니다.

### 운영 한계

- 서비스별 상태, 회로, 캐시와 카운터는 **게이트웨이 프로세스의 메모리**에 있습니다. 관리하는 모델 서버는 복제본마다 따로 실행합니다. 프로세스 재시작 시 초기화됩니다. 여러 인스턴스에서 전역 한도나 회로를 보장하지 않습니다.
- 캐시는 기본적으로 꺼져 있습니다. 켠 경우 `temperature: 0`을 명시한 비스트리밍·도구 없는 요청 중 주 모델이 성공한 응답만 메모리에 보관합니다. 전체 128건 또는 8 MiB까지 보관합니다. 캐시를 사용하면 응답 텍스트가 메모리에 남습니다. 공유 데이터의 접근 경계를 서비스 키로 구분하고 민감한 요청에는 `Cache-Control: no-store`를 사용하세요.
- 공급자가 보고한 토큰 수만 집계합니다. 입력·출력 가격을 모두 지정하고 사용량이 있는 경우에만 비용을 추정합니다. `unpriced_calls`가 있으면 총비용이 과소 집계될 수 있습니다.
- 공개 인터넷용 인증·TLS 종단·다중 인스턴스 운영은 별도 설계가 필요합니다. 인증 없이 기본 루프백 외부로 바인딩하려면 명시적인 `--allow-unauthenticated`가 필요합니다. 기본 Compose 파일은 호스트의 127.0.0.1에만 포트를 매핑합니다. 다른 컨테이너가 같은 네트워크에 연결될 수 있는 환경에서는 서비스 키를 설정하세요.
- 기본 Compose 예시는 키가 없는 로컬 모델용입니다. 키가 필요하면 Compose override의 `environment` 또는 `env_file`로 필요한 환경 변수만 전달하세요. 파일 이름만 넘기는 `RELAY_CONFIG`는 Compose가 읽는 YAML 마운트 경로입니다.
