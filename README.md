# RelayScope

YAML에 **모델명과 URL**을 적으면, 목록 위에서부터 요청을 보내는 독립 실행형 AI 게이트웨이입니다. Python 프로세스 하나로 동작하며 관리 서버, 별도 DB, 웹 UI가 필요 없습니다. OpenAI 호환 Chat Completions API를 제공하는 모델 서버를 사용합니다.

[기본 YAML](gateway.yaml) · [고급 설정](examples/advanced.yaml) · [운영 가이드](docs/operations.md) · [장애 실험 결과](docs/evaluation.md) · [자동 검사](https://github.com/decembaek/relayscope/actions/workflows/ci.yml)

## 1. 모델을 연결합니다

[gateway.yaml](gateway.yaml)에서 실제로 사용하는 서버의 모델명과 주소만 바꿉니다. 첫 번째 모델이 실패하면 두 번째로 넘어갑니다. 한 모델만 적어도 되고, 같은 서버에서 제공하는 서로 다른 모델도 쓸 수 있습니다.

```yaml
models:
  - name: qwen2.5:3b
    url: http://127.0.0.1:11434/v1
  - name: llama-3.2-3b-instruct
    url: http://127.0.0.1:1234/v1
```

예시의 포트와 모델명은 설치 환경에 맞게 바꾸세요. 모델 서버는 별도로 실행합니다. `url`에는 서버 주소, `/v1`까지의 주소, 전체 `/v1/chat/completions` 주소를 모두 사용할 수 있습니다.

인증이 필요한 서버에는 `api_key_env: MY_MODEL_KEY` 한 줄을 추가합니다. 실제 키는 해당 이름의 환경 변수로 전달합니다.

## 2. 실행합니다

### Python 3.11 이상

```sh
git clone https://github.com/decembaek/relayscope.git
cd relayscope
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
relayscope --check gateway.yaml
relayscope gateway.yaml
```

이미 uv가 있다면 프로젝트 폴더에서 `uv run relayscope gateway.yaml` 한 줄로 실행할 수 있습니다. 기본 수신 주소는 `127.0.0.1:8787`입니다. 경로를 생략하면 현재 폴더의 `gateway.yaml`을 읽습니다. 설정을 변경한 후 서버를 다시 시작합니다.

### Docker Compose

호스트의 모델 서버를 쓰는 경우 [examples/docker.yaml](examples/docker.yaml)을 수정하고 아래 명령을 실행합니다. 예시는 컨테이너에서 호스트로 접근하기 위해 `host.docker.internal`을 사용합니다.

```sh
docker compose up --build
```

다른 파일을 쓰려면 `RELAY_CONFIG=./my.local.yaml docker compose up --build`로 실행합니다. 호스트의 루프백에만 포트를 공개합니다. 컨테이너에서 모델 서버에 접근할 수 있어야 합니다.

## 3. 한 주소로 호출합니다

```sh
curl -i http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"chat","messages":[{"role":"user","content":"안녕하세요"}]}'
```

클라이언트는 공통 이름 `chat`을 사용합니다. 실제 모델명은 게이트웨이가 요청마다 바꿔 넣습니다. 응답 헤더에서 호출 경로를 확인할 수 있습니다.

```text
X-Relay-Model: qwen-large
X-Relay-Path: call,retry,fallback
X-Relay-Attempts: 3
```

[OpenAI Python SDK 예제](tools/sdk_example.py)에서는 `base_url="http://127.0.0.1:8787/v1"`과 `max_retries=0`을 설정합니다. SDK 자체의 재시도를 끄면 요청이 중첩되지 않습니다.

## 모델이 없어도 동작 확인하기

```sh
relayscope --demo
# Docker를 쓰는 경우
docker compose run --rm --no-deps gateway --demo
```

외부 API 키 없이 로컬 임시 HTTP 서버에서 503 장애를 발생시키고, 아래 세 경로를 확인한 뒤 종료합니다.

```text
1  call,retry,fallback  → backup
2  call,retry,fallback  → backup
3  skip,fallback        → backup
```

실제 Qwen 모델 서버 두 대를 연결한 실험에서도 주 서버를 종료하자 예비 서버가 응답했습니다. 주 서버가 다시 준비되자 복구 확인 한 건을 거쳐 정상 요청으로 돌아왔습니다. [프로세스 종료·복구 기록](reports/process-recovery.json)

## 어떤 실패를 어떻게 처리하나요?

| 상황 | 기본 동작 |
|---|---|
| 연결 오류, 일시적인 5xx | 주 모델에 한 번 재시도 후 다음 모델로 전환 |
| 429 | `Retry-After`와 남은 시간을 확인하고 긴 대기는 건너뜀 |
| 시간 초과, 잘못된 응답 | 즉시 다음 모델로 전환 |
| 인증 오류, 명시적 거절, 콘텐츠 필터 | 다른 모델에 다시 보내지 않고 종료 |
| SSE 연결 중단 | 첫 텍스트·도구 호출 이전만 전환 가능. 이후에는 오류 이벤트로 종료 |
| 연속된 두 요청 실패 | 해당 경로를 15초 차단하고 한 요청만 복구 확인 |
| 모든 후보가 실패 | 제한 시간 또는 실패 원인에 해당하는 오류 응답 |

## 운영과 평가

- `GET /healthz`로 프로세스 상태를, `GET /v1/models`로 사용 가능한 라우트 이름을 확인합니다.
- `GET /v1/traces`에서 최근 100건의 시도별 상태와 지연 시간, 토큰 사용량을 확인합니다. 요청 기록에는 프롬프트, 답변, API 키를 넣지 않습니다.
- `GET /metrics`는 Prometheus 형식의 누적 지표를 반환합니다.
- [고급 설정](examples/advanced.yaml)에서 서비스별 인증과 호출 한도, 여러 라우트, 응답 캐시, 라벨 검증을 선택할 수 있습니다. 캐시는 기본적으로 꺼져 있습니다.
- [평가 도구](docs/evaluation.md)로 모의 장애 400건과 로컬 모델의 한국어 분류 결과를 따로 비교했습니다. 전체 응답이 끝나도 의미가 틀릴 수 있어 배포 전 품질 검사 명령을 분리했습니다.

단일 프로세스 버전입니다. 회로·한도·캐시·최근 기록은 메모리에 있으며 재시작하면 초기화됩니다. 외부 모델로 폴백하면 같은 입력을 해당 서버에도 보내므로 데이터 전송이 허용된 대상만 등록하세요.

## 개발 환경

```sh
uv sync --locked
uv run pytest -q
uv run python -m tools.evaluate
uv run python -m tools.verify_reports
```

설정과 인증은 [config.py](src/relayscope/config.py), 라우팅과 시간 예산은 [router.py](src/relayscope/router.py), JSON·SSE 처리는 [protocol.py](src/relayscope/protocol.py), 회로와 사용량은 [state.py](src/relayscope/state.py)에서 확인할 수 있습니다.
