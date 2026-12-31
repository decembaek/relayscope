# 장애 복구와 품질 평가

[설정 가이드](operations.md) · [라우터](../src/relayscope/router.py) · [검증 코드](../tools/verify_reports.py)

실험은 모두 로컬에서 실행했습니다. 게이트웨이와 모델 서버 사이에는 실제 HTTP 연결을 사용했습니다. 장애 정책 비교에서는 모의 제공자를 사용했고, 프로세스 복구와 분류 평가에는 로컬 언어 모델을 사용했습니다. 평가 문장은 직접 작성했습니다.

## 게이트웨이가 시작한 모델을 강제 종료하면

[실험 코드](../tools/verify_serving.py) · [서빙 설정](../local.yaml) · [원본 검증](../tools/verify_reports.py)

Mac의 Apple M4 Pro에서 llama.cpp b13368로 Qwen2.5 Instruct 0.5B와 1.5B를 실행했습니다. 두 모델을 이름으로 한 번씩 호출하고 `chat`이 0.5B를 선택하는지 확인했습니다. 그 뒤 실험용 0.5B 프로세스를 강제로 종료하고 재시작 대기 중에 `chat`으로 **새 스트리밍 요청**을 보냈습니다. 1.5B가 끝까지 응답했고 주 모델이 준비된 뒤 다음 요청은 다시 0.5B가 받았습니다.

| 실행 설정 | 완료한 요청 | 주 모델 강제 종료부터 다시 준비될 때까지 |
|---|---:|---:|
| [자동](../reports/managed-auto.json) | 5/5 | 1,379.65 ms |
| [CPU 전용](../reports/managed-cpu.json) | 5/5 | 1,466.96 ms |
| [Metal MTL0 지정](../reports/managed-device.json) | 5/5 | 1,377.47 ms |

각 설정에서 한 번씩 관측한 값입니다. 종료를 감지하고 1초 대기한 뒤 새 프로세스에서 모델을 로드하고 상태와 이름을 확인하는 시간까지 포함합니다. 응답 지연이나 운영 환경의 복구 보장 시간으로 해석할 수 없습니다. 이미 출력이 시작된 스트림은 다른 모델로 교체하지 않습니다.

[복제본 실험](../reports/managed-replicas.json)에서는 0.5B CPU 복제본 두 개에 동시 요청 두 건을 보냈습니다. 각각 한 건을 처리했고, 0번 복제본을 종료하자 1번이 새 스트리밍 요청을 처리했습니다. 복구 후 0번이 다시 응답했습니다. 1번의 프로세스는 실험 중 유지됐습니다.

```sh
uv run relayscope-gateway --setup local.yaml
uv run python -m tools.verify_serving
uv run python -m tools.verify_serving --cpu
uv run python -m tools.verify_serving --two-replicas
# --devices 출력에 MTL0가 있는 환경에서만 실행
uv run python -m tools.verify_serving --device MTL0
```

실험마다 임시 루프백 포트를 사용하고 직접 시작한 모델 서버만 종료합니다. 결과는 `local-reports/`에 저장됩니다. `uv run python -m tools.verify_reports`는 모델을 실행하지 않고 저장소의 관측 기록과 설정이 맞는지 검사합니다.

### 응답이 정상 도착해도 내용이 틀릴 때

`local.yaml`로 게이트웨이를 띄운 상태에서 다음 [SDK 예제](../tools/sdk_example.py)를 실행했습니다. 각 명령은 같은 질문을 일반 응답과 스트리밍으로 한 번씩 보냅니다.

```sh
uv run python -m tools.sdk_example --model qwen-small --expect 4
uv run python -m tools.sdk_example --model qwen-large --expect 4
uv run python -m tools.sdk_example --model qwen-small --prompt 'Reply with just PONG.' --expect PONG
```

기본 산술 질문에서는 두 모델이 모두 두 번씩 `4`를 답했습니다. 마지막 명령에서 0.5B는 두 번 모두 `POGGUN`을 반환했습니다. 요청 자체는 성공했지만 기대한 문자열과 일치한 횟수는 0/2였고 예제는 종료 코드 1을 반환했습니다. 이 비교는 클라이언트에서 수행하며 추가 모델 호출을 유발하지 않습니다. 특정 라벨만 허용하고 실패할 때 다른 모델을 시도하려면 [라우트의 labels 설정](operations.md)을 사용하세요.

## 1. 별도로 운영하는 두 서버에 URL로 연결한 실험

[설정](../examples/llama-cpp.yaml) · [일곱 요청의 원본](../reports/process-recovery.json) · [Python SDK 클라이언트](../tools/sdk_example.py)

두 개의 llama.cpp 서버를 각각 18789, 18790번 포트에서 실행하고, 설정 파일에 모델명과 주소만 적었습니다. 클라이언트는 계속 `127.0.0.1:8787/v1`을 사용했습니다.

| 요청 | 상태 | 관찰한 경로 | 최종 대상 |
|---|---|---|---|
| 1~2 | 정상, JSON과 SSE | `call` | qwen-small |
| 3~4 | 주 서버 프로세스 종료, JSON과 SSE | `call,retry,fallback` | qwen-large |
| 5 | 연속 실패로 차단 | `skip,fallback` | qwen-large |
| 6 | 주 서버 재시작과 차단 시간 만료 | `probe` | qwen-small |
| 7 | 정상 복귀 | `call` | qwen-small |

재현하려면 아래의 두 모델 서버를 시작한 후 `uv run relayscope-gateway examples/llama-cpp.yaml`을 실행합니다. 별도의 터미널에서 `uv run python -m tools.sdk_example --prompt 'Reply with just PONG.'`을 실행하면 일반 응답과 스트리밍이 한 건씩 발생합니다. 주 서버만 중지하고 같은 명령을 반복한 뒤 [README의 curl 예시](../README.md)를 한 번 실행합니다. 주 서버를 재시작하고 차단 시간 15초가 지나면 같은 SDK 명령으로 복귀를 확인할 수 있습니다.

## 2. 재시도 정책 비교

[400개 표본과 연속 장애 원본](../reports/run.json) · [실행 코드](../tools/evaluate.py)

```sh
uv sync --locked
uv run python -m tools.evaluate --rounds 5 --seed 42 --concurrency 4
```

실행 시 임시 포트에 로컬 제공자와 게이트웨이를 띄운 후 모두 종료합니다. 결과는 `local-reports/run.json`에 저장합니다. 시드 42로 실행 순서를 섞고 동시 요청을 네 개로 제한합니다. 정책별로 아래 100건을 사용했습니다.

| 조건 | 정책별 요청 |
|---|---:|
| 정상 | 50 |
| 일시적인 503 | 10 |
| 지속 503, 429, 제한 시간 초과, 빈 응답, 첫 내용 전 중단 | 각 5 |
| 양쪽 장애, 인증 거절, 첫 내용 후 중단 | 각 5 |

주 모델은 50ms, 예비 모델은 80ms 대기 후 응답하게 했습니다. 시도당 250ms, 전체 1.5초로 제한하고, 정책 자체의 영향을 비교하기 위해 표본 간 회로 차단은 껐습니다. p50과 p95는 요청 전송부터 본문을 다 읽을 때까지 실패를 포함한 최근접 순위 백분위수입니다. HTTP 200이어도 스트림 종료가 누락된 5건을 각 정책의 실패에 포함했습니다.

| 정책 | 완료 / 100 | 전체 호출 | 주 / 예비 호출 | p50 (ms) | p95 (ms) |
|---|---:|---:|---:|---:|---:|
| 단일 호출 | 50 | 100 | 100 / 0 | 52.03 | 58.45 |
| 재시도만 | 60 | 120 | 120 / 0 | 52.01 | 176.26 |
| 즉시 폴백 | 85 | 140 | 100 / 40 | 52.33 | 136.81 |
| 재시도 후 폴백 | 85 | 150 | 120 / 30 | 52.53 | 255.84 |

두 폴백 정책의 완료 건수는 같습니다. 여기서는 즉시 폴백이 빨랐습니다. 재시도 후 폴백은 예비 호출 10회를 줄이는 대신 주 모델 호출을 20회 늘렸습니다. 한 번의 호출 가격을 일정하게 가정하면 예비 모델이 주 모델의 두 배보다 비쌀 때 재시도 쪽이 저렴해집니다. 해당 분포와 모델 대기 시간은 실험용입니다. 실제 서비스의 가용성이나 요금을 측정한 수치로 사용할 수 없습니다.

회로 차단기를 켜고 같은 장애를 여덟 번 연속 발생시켰을 때 모델 호출 횟수는 `3, 3, 1, 1, 1, 1, 1, 1`이었습니다. [동시성 테스트](../tests/test_state.py)는 차단 시간 만료 후 32개 요청이 겹쳐도 복구를 확인하는 요청이 하나인지 검사합니다.

## 3. 실제 모델의 한국어 분류 품질

[평가셋](../evaluation/market-v1.json) · [혼동 행렬과 예측 72건](../reports/market.json) · [평가 코드](../tools/market.py)

구매·판매·나눔·질문 각 6건을 직접 작성하고, 동일한 24개 글을 세 조건으로 분류했습니다. 정답은 채점할 때만 사용했습니다. 모든 추론에서 온도를 0, 출력 한도를 16토큰으로 설정했습니다.

| 조건 | 유효한 형식 | 정답 | 유효하지만 오답 | 예비 호출 |
|---|---:|---:|---:|---:|
| 0.5B 단독 | 22 | 11 | 11 | 0 |
| 주 모델의 503을 주입하고 1.5B로 전환 | 24 | 13 | 11 | 24 |
| 0.5B가 라벨 형식을 어기면 1.5B로 전환 | 24 | 12 | 12 | 2 |

라벨 검사로 `a2`와 `a3` 두 건을 바로잡았습니다. 그런데 첫 구매 글인 `b1`의 0.5B 예측도 재실행 때 BUY에서 SELL로 바뀌었습니다. 이미 얻은 답을 고정하고 형식 오류만 교체하면 13건이 맞으며, 실제 재호출에서는 12건이 맞았습니다. 두 수치를 따로 보고했습니다.

형식 검사 후 폴백한 조건에서 나눔 6건을 모두 틀렸습니다. 형식 준수율 100%, 전체 정확도 90% 이상, 각 분류의 재현율 80% 이상을 요구한 이 실험의 배포 기준에서는 세 조건 모두 보류입니다. 자동 검사 성공은 보고서와 실행 동작을 검증했다는 의미입니다.

```sh
uv run python -m tools.verify_reports
# 아래 명령은 공개한 결과가 기준을 충족하지 않아 종료 코드 1을 반환합니다.
uv run python -m tools.market --input reports/market.json --require-pass guarded
```

별도 [0.5B 출력 검사](../reports/probe-small.json)와 [1.5B 출력 검사](../reports/probe-large.json)는 6개 고정 질문을 JSON과 SSE로 각 1회 실행했습니다. 주 모델의 503은 모의 응답이고 예비 모델만 실제 추론했습니다. 각 모델 모두 12건이 완료됐고, 문자열이 정확히 일치한 횟수는 0.5B 4건, 1.5B 8건이었습니다. 작은 표본으로 일반 성능의 우열을 판단하지 않습니다.

## 실제 모델 실험 실행

[llama.cpp b13368](https://github.com/ggml-org/llama.cpp/releases/tag/b13368)과 다음 모델을 사용했습니다. 공식 배포처의 이용 조건에 따라 GGUF 파일을 준비합니다. 가중치는 저장소에 포함하지 않습니다.

- [Qwen2.5 0.5B Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/tree/9217f5db79a29953eb74d5343926648285ec7e67)　SHA-256 `74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db`
- [Qwen2.5 1.5B Instruct](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/tree/91cad51170dc346986eccefdc2dd33a9da36ead9)　SHA-256 `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e`

각 명령은 별도 터미널에서 실행합니다. 측정한 환경은 Apple arm64 CPU, 스레드 4개, 슬롯 1개입니다.

```sh
llama-server -m qwen2.5-0.5b-instruct-q4_k_m.gguf --alias qwen-small \
  --host 127.0.0.1 --port 18789 --ctx-size 2048 --parallel 1 --threads 4 --device none --no-ui

llama-server -m qwen2.5-1.5b-instruct-q4_k_m.gguf --alias qwen-large \
  --host 127.0.0.1 --port 18790 --ctx-size 2048 --parallel 1 --threads 4 --device none --no-ui
```

`uv run python -m tools.evaluate_models`를 실행하면 [로컬 YAML](../examples/llama-cpp.yaml)에 지정된 두 서버를 사용해 분류와 출력 검사를 하고 `local-reports/` 아래에 작성합니다. 평가 도구는 키 없는 루프백 서버만 허용합니다. 모델 출력은 같은 설정에서도 달라질 수 있습니다. 실험이 끝나면 두 모델 서버를 종료하세요.
