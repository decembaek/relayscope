# RelayScope Gateway로 GGUF 모델 실행하기

[빠른 시작](../README.md) · [동작하는 두 모델 예시](../local.yaml) · [라우팅과 인증](operations.md) · [장애 복구 기록](evaluation.md)

## 1. 실행 파일과 모델 준비

```sh
relayscope-gateway --check local.yaml
relayscope-gateway --setup local.yaml
relayscope-gateway --devices
relayscope-gateway local.yaml
```

- `--check`는 YAML과 참조한 환경 변수를 검사합니다. 파일을 다운로드하거나 모델을 띄우지 않습니다.
- `--setup`은 macOS arm64와 Linux x86-64·arm64에서 [llama.cpp b13368](https://github.com/ggml-org/llama.cpp/releases/tag/b13368)의 지정된 배포 파일을 내려받아 SHA-256을 확인하고 사용자 캐시에 설치합니다. Linux는 Ubuntu용 빌드와 호환되는 환경이 필요합니다. Linux에서 `libgomp.so.1`가 없으면 배포판의 OpenMP 런타임을 설치하세요. [Docker 구성](../compose.local.yaml)에 필요한 라이브러리가 포함돼 있습니다.
- [local.yaml](../local.yaml)은 [Qwen2.5 0.5B](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF)와 [1.5B](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF)의 특정 버전을 사용합니다. 두 파일은 총 약 1.5 GiB입니다. 각 모델의 사용 조건은 배포처에서 확인할 수 있습니다.
- 직접 받은 GGUF는 `model_path`만 적으면 됩니다. 처음 한 번 게이트웨이가 받게 하려면 `download_url`과 `sha256`을 함께 적습니다. 비밀번호, 쿼리, 프래그먼트가 없는 HTTPS 주소를 사용하세요. 검증이 끝난 임시 파일만 저장하고 기존 파일은 그대로 둡니다.
- 평소 시작할 때는 실행 파일과 모든 모델을 확인합니다. 다운로드는 `--setup`에서만 진행합니다. 시작 후 파일을 바꾸면 다음 로드에서 `model_changed`로 거부할 수 있습니다. 파일을 교체할 때는 게이트웨이도 다시 시작하세요.
- 캐시는 `$XDG_CACHE_HOME/relayscope-gateway` 또는 `~/.cache/relayscope-gateway`입니다. 실행 시 `RELAY_LLAMA_SERVER`에 지정한 파일, 전용 캐시, PATH 순으로 찾습니다. CUDA 등 별도 빌드는 준비와 실행 모두 같은 환경에서 `export RELAY_LLAMA_SERVER=/absolute/path/to/llama-server`로 지정하세요. Unix 소켓과 [사용하는 플래그](../src/relayscope/runtime.py)를 지원해야 합니다.

## 2. 모델 고르기

```yaml
models:
  - name: fast
    runtime: llama-cpp
    model_path: ./models/fast.gguf
    auto_start: true
    gpu_layers: 0
    threads: 4
    replicas: 2
    memory_mib: 1536
  - name: precise
    runtime: llama-cpp
    model_path: ./models/precise.gguf
    auto_start: false
    idle_timeout_s: 300
    memory_mib: 2560
  - name: other-model
    url: http://127.0.0.1:11434/v1
serving:
  memory_budget_mib: 6144
policy:
  timeout_ms: 30000
  deadline_ms: 65000
```

예시 경로와 URL은 사용 환경에 맞게 수정합니다. `model: chat`은 `fast → precise → other-model` 순서로 시도합니다. `model: fast`와 `model: precise`는 각 모델의 복제본만 대상으로 합니다. 직접 지정한 모델이 중지됐거나 슬롯이 모두 사용 중이면 503을 반환합니다. `url`로 연결한 서버의 시작과 종료는 해당 서버의 운영자가 담당합니다. 로컬에서만 처리해야 하는 요청에는 외부 URL을 섞지 마세요.

- `GET /v1/models`로 호출할 수 있는 이름을 확인합니다. `route`를 따로 지정하지 않으면 기본값은 `chat`입니다. 로컬 이름은 다른 라우트와 겹치지 않게 정합니다. 서비스 키에 `routes: [chat]`만 부여하면 모델을 직접 선택할 수 없습니다.
- `GET /v1/serving`은 허용된 로컬 모델별 `ready`, `desired`, 복제본 상태와 호출 수를 보여 줍니다. `GET /metrics`에서 `relayscope_replica_ready`, `_active`, `_calls_total`, `_restarts_total`을 확인할 수 있습니다. 사용 중인 슬롯과 호출 수는 서비스별로 집계합니다.
- `GET /healthz`는 게이트웨이 생존 여부를 알려 줍니다. `GET /readyz`는 준비된 복제본, 요청 시 기동할 모델, URL 대상 중 하나라도 있으면 200입니다. URL 서버를 별도로 탐색하거나 전체 모델 로드를 보증하지 않습니다. 특정 모델은 `/v1/serving`에서 확인합니다.
- 로컬 모델이 포함된 라우트는 텍스트 메시지를 받습니다. 이미지·오디오 URL은 허용하지 않습니다. 도구 호출은 모델의 채팅 템플릿이 지원해야 합니다.

## 3. 복제본과 메모리

| 모델 필드 | 기본값 | 동작 |
|---|---|---|
| `auto_start` | `true` | 시작할 때 로드. `false`면 첫 호출 또는 관리자 시작 명령까지 대기 |
| `idle_timeout_s` | `0` | 0이면 자동 해제하지 않음. 양수면 사용하지 않는 모델을 내리고 다음 요청에 다시 로드 |
| `replicas` | `1` | 모델당 1~8개, 전체 32개까지 별도 프로세스로 실행 |
| `parallel` | `1` | 복제본마다 동시에 처리할 요청 수 |
| `ctx_size` | `4096` | 복제본의 전체 컨텍스트 크기. 슬롯당 최소 256토큰을 확보하도록 설정 |
| `threads` | 엔진 설정 | CPU 연산 스레드 수 |
| `gpu_layers` | `auto` | `0`은 CPU 전용. 정수는 GPU에 올릴 레이어 수, `all`은 전체 오프로딩 요청 |
| `devices` | 엔진 선택 | `--devices`에서 본 이름을 복제본당 하나씩 지정. 예를 들어 `[MTL0]` 또는 `[CUDA0, CUDA1]` |
| `gpu_reserve_mib` | `1024` | llama.cpp의 자동 맞춤에서 남길 GPU 메모리 목표 |
| `cache_ram_mib` | `0` | 복제본별 llama.cpp 프롬프트 캐시. 게이트웨이 응답 캐시와 별도 |
| `memory_mib` | 생략 가능 | 복제본 한 개의 예약량. 전체 예산을 지정한 경우 필수 |

준비된 복제본 중 처리 중인 요청이 가장 적은 곳에 보내고, 같으면 순서를 돌아가며 배정합니다. 스트리밍은 출력이 끝나거나 연결이 해제될 때까지 슬롯을 사용합니다. 슬롯이 모두 차면 다음 후보를 시도합니다.

`serving.memory_budget_mib`는 **선언한 예약량으로 실행 여부를 판단**합니다. 예시의 `fast`는 1,536 MiB씩 두 개를 예약하고 `precise`까지 실행하면 총 5,632 MiB입니다. 모델 크기, 프롬프트 캐시, KV 캐시, 연산용 여유 공간을 고려해 값을 정하세요. 실제 RAM·VRAM 소비량은 달라질 수 있으며 OS 수준의 상한을 적용하지 않습니다.

예산이 부족하면 `auto_start: false`인 모델 중 사용 중인 요청과 대기 요청이 없는 모델을 마지막 사용 시각이 오래된 순으로 내립니다. 그래도 부족하면 `memory_budget`으로 다음 후보를 시도합니다. 관리자가 중지한 모델은 다시 시작 명령을 내리기 전까지 요청을 받아도 자동으로 올라오지 않습니다.

## 4. 모델 중지와 재시작

관리자 기능은 기본적으로 꺼져 있습니다. `local.yaml`을 `my.local.yaml`로 복사하고 기존 `serving` 아래에 `admin_key_env` 한 줄을 추가합니다. 같은 YAML 키를 중복 선언하지 마세요.

```yaml
serving:
  memory_budget_mib: 4096
  admin_key_env: RELAY_ADMIN_KEY
```

```sh
export RELAY_ADMIN_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
relayscope-gateway my.local.yaml &
gateway_pid=$!
# 게이트웨이가 수신을 시작한 뒤 같은 셸에서 실행
relayscope-gateway --status
relayscope-gateway --stop qwen-small
relayscope-gateway --start qwen-small
relayscope-gateway --restart qwen-large
relayscope-gateway --status
kill -TERM "$gateway_pid"
wait "$gateway_pid"
unset RELAY_ADMIN_KEY
```

관리 명령은 루프백 주소에서만 보냅니다. 포트를 변경했다면 명령마다 `--port`를 지정합니다. 서버의 관리자 키는 서비스 키와 다른 16자 이상의 값이어야 합니다. CLI는 `RELAY_ADMIN_KEY`를 읽습니다. 키가 없으면 `--status`는 일반 상태 API를 조회하며 서비스 인증에는 `RELAY_SERVICE_KEY`를 사용합니다.

`GET /admin/models`는 모델별 PID, 장치 설정과 게이트웨이 전체 예약량을 보여 줍니다. `POST /admin/models/{name}/stop`은 새 요청 배정을 막고 진행 중인 요청을 기다린 뒤 200을 반환합니다. `start`와 `restart`의 202는 시작 요청이 접수됐다는 뜻입니다. `--status`에서 `ready`가 `desired`와 같은 양수인지 확인하세요.

## 5. 장애와 복구

모델 서버마다 임시 디렉터리 안에 Unix 소켓을 만들고 기동할 때마다 다른 내부 키를 사용합니다. 게이트웨이는 `/health`와 `/v1/models`의 이름을 확인한 뒤 요청을 보냅니다. 자식 프로세스는 등록한 실행 파일과 모델 경로만 사용합니다. 별도의 모델용 TCP 포트를 열지 않습니다.

| `serving` 필드 | 기본값 | 설명 |
|---|---:|---|
| `startup_timeout_s` | 120 | 한 번 시작할 때 준비를 기다리는 최장 시간 |
| `health_interval_ms` | 2000 | 준비된 복제본의 상태 확인 간격 |
| `health_timeout_ms` | 1500 | 한 번의 상태 확인 제한 시간 |
| `failure_threshold` | 3 | 첫 실패부터 배정에서 제외하고, 연속 실패가 기준에 도달하면 재시작 |
| `restart_backoff_ms` | 1000 | 종료 또는 로드 실패 후 첫 대기 시간 |
| `max_backoff_ms` | 30000 | 반복 실패 시 두 배씩 늘리는 대기 시간의 상한 |
| `shutdown_timeout_s` | 5 | 요청이 끝나기를 기다리는 시간과 자식 종료 대기에 각각 적용 |

첫 로드도 요청의 `timeout_ms`와 `deadline_ms` 안에서 기다립니다. 모델 로드가 오래 걸리면 요청이 먼저 시간 초과될 수 있습니다. `startup_timeout`이면 파일과 장치, 시작 제한을 확인하세요. `load_failed`가 반복되면 `--devices`로 런타임을 확인하고 CPU 전용 설정에서 같은 파일을 점검하세요. `model_busy`이면 슬롯이 모두 찬 상태입니다.

`Ctrl+C`로 종료하면 직접 시작한 모델 프로세스를 함께 정리합니다. 게이트웨이가 강제로 종료되면 각 감시 프로세스가 전용 파이프가 닫힌 것을 감지해 담당 자식을 정리합니다. [실험 절차](evaluation.md)에서 강제 종료, 폴백, 재시작을 재현할 수 있습니다.
