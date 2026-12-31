# RelayScope Gateway

YAML 한 파일로 로컬 모델을 실행하고, 요청을 보낼 모델과 실패 시 전환 순서를 정합니다. GGUF 파일은 게이트웨이가 llama.cpp로 직접 서빙합니다. 이미 운영 중인 모델 서버는 이름과 URL로 연결합니다. 두 방식을 한 파일에 섞어도 됩니다.

[로컬 모델 설정](local.yaml) · [URL 설정](gateway.yaml) · [서빙 가이드](docs/serving.md) · [운영 가이드](docs/operations.md) · [장애 실험](docs/evaluation.md) · [CI](https://github.com/decembaek/relayscope-gateway/actions/workflows/ci.yml)

## 로컬에서 바로 실행하기

Python 3.11 이상과 macOS Apple Silicon 또는 Linux x86-64·ARM64 환경에서 다음 명령을 실행합니다.

```sh
git clone https://github.com/decembaek/relayscope-gateway.git
cd relayscope-gateway
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt .
relayscope-gateway --setup local.yaml
relayscope-gateway local.yaml
```

uv를 쓰면 저장소 안에서 `uv run relayscope-gateway --setup local.yaml`과 `uv run relayscope-gateway local.yaml`을 차례로 실행해도 됩니다.

`--setup`은 처음 한 번 [llama.cpp](https://github.com/ggml-org/llama.cpp/releases/tag/b13368)와 Qwen2.5 Instruct 0.5B·1.5B 양자화 모델 두 개를 받습니다. 가중치는 합계 약 1.5 GiB입니다. 파일의 SHA-256을 검증하고 기존 파일은 덮어쓰지 않습니다. 이후 `local.yaml`만으로 오프라인에서 실행할 수 있습니다. API 키나 별도 관리 화면은 필요 없습니다.

### 요청마다 모델 고르기

다른 터미널에서 요청을 보냅니다. 기본 주소는 `127.0.0.1:8787`입니다.

```sh
curl -s http://127.0.0.1:8787/v1/models
curl -i http://127.0.0.1:8787/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"chat","messages":[{"role":"user","content":"2+2는 얼마야?"}],"max_tokens":32}'
```

| 요청의 `model` 값 | [local.yaml](local.yaml)에서의 동작 |
|---|---|
| `chat` 또는 생략 | `qwen-small`부터 시도하고, 전환 가능한 실패가 발생하면 `qwen-large` 호출 |
| `qwen-small` | 0.5B 모델만 사용 |
| `qwen-large` | 1.5B 모델만 사용 |

응답의 `model`에는 요청한 이름이 들어갑니다. 실제 응답한 모델과 복제본은 `X-Relay-Model`, `X-Relay-Replica` 헤더로 확인합니다. `"stream": true`로 SSE 스트리밍을 켤 수 있습니다. [Python SDK 예제](tools/sdk_example.py)도 같은 주소를 사용합니다.

uv 환경에서 다음 예제를 실행하면 모델 목록을 보거나 특정 모델의 일반 응답과 스트리밍 응답을 비교할 수 있습니다.

```sh
uv run python -m tools.sdk_example --list
uv run python -m tools.sdk_example --model qwen-large --expect 4
uv run python -m tools.sdk_example --model qwen-small --prompt '오늘 할 일을 한 줄로 추천해 줘.'
```

기본 질문은 2+2입니다. `--expect`를 주면 양쪽 답을 공백 제거 후 비교합니다. 한쪽이라도 다르면 종료 코드 1을 반환합니다. [HTTP 요청이 성공해도 기대한 답이 나오지 않은 사례](docs/evaluation.md)도 기록했습니다.

### 이미 받은 GGUF가 있다면

`my.local.yaml`에 아래처럼 적습니다. 상대 경로는 YAML 파일 위치를 기준으로 해석합니다. `--setup my.local.yaml`로 실행 파일을 준비한 뒤 `relayscope-gateway my.local.yaml`로 시작합니다.

```yaml
models:
  - name: qwen
    runtime: llama-cpp
    model_path: ./models/qwen.gguf
```

기본값은 시작 시 자동 실행, 복제본 1개, GPU 설정 자동입니다. `gpu_layers: 0`은 CPU 전용, `auto_start: false`는 첫 요청에 로드합니다. [복제본과 메모리, 중지·재시작 설정](docs/serving.md)을 참고하세요.

## 모델 서버가 이미 실행 중이라면

[gateway.yaml](gateway.yaml)의 모델명과 주소를 수정하고 `relayscope-gateway gateway.yaml`로 실행합니다. 파일 경로를 생략해도 `gateway.yaml`을 읽습니다. URL 방식은 실행 파일이나 모델을 다운로드하지 않습니다.

```yaml
models:
  - name: qwen2.5:3b
    url: http://127.0.0.1:11434/v1
  - name: llama-3.2-3b-instruct
    url: http://127.0.0.1:1234/v1
```

OpenAI 호환 Chat Completions 서버의 루트, `/v1` 또는 전체 `/v1/chat/completions` 주소를 쓸 수 있습니다. 인증이 필요하면 `api_key_env: MY_MODEL_KEY`를 추가하고 키는 환경 변수로 전달합니다. URL 모델을 따로 선택하려면 [고유한 라우트 이름](docs/operations.md)을 지정합니다. 외부 서버로 전환하면 같은 입력이 그 서버에도 전달됩니다.

## 상태 확인과 장애 대응

```sh
relayscope-gateway --status
curl -s http://127.0.0.1:8787/readyz
curl -s http://127.0.0.1:8787/v1/traces
curl -s http://127.0.0.1:8787/metrics
```

| 상황 | 기본 동작 |
|---|---|
| 로컬 복제본 종료 또는 헬스 체크 연속 실패 | 해당 복제본을 제외하고 재시작. 준비된 복제본부터 사용 |
| 로컬 처리 슬롯이 모두 사용 중 | 다음 모델로 전환. 다른 후보가 없으면 503 |
| 연결 오류, 일시적인 5xx | 한 번 재시도 후 다음 모델로 전환 |
| 429 | `Retry-After`와 남은 시간을 비교해 대기 여부 결정 |
| 시간 초과, 잘못된 응답 | 다음 모델로 전환 |
| 인증 오류, 명시적 거절, 콘텐츠 필터 | 요청 종료 |
| SSE 연결 중단 | 첫 텍스트나 도구 호출 조각을 보내기 전까지 전환. 이후에는 오류 이벤트로 종료 |
| 연속된 두 요청 실패 | 해당 경로를 15초 차단하고 한 요청으로 복구 확인 |

[실험 기록](docs/evaluation.md)에는 실제 Qwen 프로세스를 강제 종료한 뒤 예비 모델로 전환하고 주 모델로 복귀하는 과정, 복제본 2개 중 1개만 재시작하는 과정이 있습니다. `relayscope-gateway --demo`는 다운로드 없이 임시 HTTP 서버로 재시도와 폴백을 보여 줍니다.

## Docker

로컬에서 CPU로 서빙하려면 아래 두 명령을 실행합니다. 실행 파일과 가중치는 Docker 볼륨에 저장합니다.

```sh
docker compose -f compose.local.yaml run --build --rm gateway --setup local.yaml
docker compose -f compose.local.yaml up
```

이미 실행 중인 서버에 연결할 때는 [Docker용 예시](examples/docker.yaml)를 수정한 뒤 `docker compose up --build`를 사용합니다. 두 구성 모두 호스트의 루프백에만 포트를 매핑합니다.

## 운영과 개발

- [고급 YAML](examples/advanced.yaml)과 [설정 가이드](docs/operations.md)에 서비스별 키·호출 한도, 라우트, 캐시와 라벨 검증 설정이 있습니다. 관리자 API는 기본적으로 꺼져 있습니다.
- 게이트웨이의 회로·한도·캐시·추적 기록은 메모리에 보관하며 재시작하면 초기화됩니다. 추적 기록에는 프롬프트, 응답 본문, 키를 적지 않습니다.
- `relayscope-gateway`가 기본 명령입니다. 기존 `relayscope` 명령과 Python 모듈, `relayscope_*` 지표 이름도 유지합니다.

```sh
uv sync --locked
uv run pytest -q
uv run python -m tools.verify_reports
```

[설정](src/relayscope/config.py) · [모델 프로세스](src/relayscope/runtime.py) · [복제본 선택과 메모리](src/relayscope/serving.py) · [라우팅과 시간 예산](src/relayscope/router.py) · [응답과 스트리밍](src/relayscope/protocol.py)
