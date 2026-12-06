# llama.cpp 모델 라우터

`llama-server`를 라우터 모드로 실행한다. `/srv/ai-data/models/llamacpp`의 GGUF 모델을 검색하고 요청의 `model` 이름으로 모델을 선택한다. 첫 요청에 모델을 로드하며, 기본 동시 로드 한도는 V100의 16GB VRAM을 고려해 1개다. 모델과 이미지는 포함하지 않는다. 라우터 자체는 실험적 기능이다.

고정된 llama.cpp 커밋 `0a069810e605f3d5486bfea489164dba46647614`에 [안전 패치](router-safety.py)를 적용한다. 새 스케줄러의 자동 축출과 모델 간 대기열을 비활성화하고, 로딩 중 또는 활성 프록시 요청이 있는 모델의 언로드를 거부하며 추론 자식 프로세스 종료가 지연되어도 강제 종료하지 않는다. 새 라우터 다운로드·삭제 API는 포털 모델 관리자와 충돌하지 않도록 차단한다. 이미 모델이 로드되어 있으면 두 번째 모델 로드는 거부된다. 전환 전 모든 요청이 끝났는지 운영자가 확인하고 기존 모델을 명시적으로 언로드한다. 이 패치는 고정 소스와 정확히 일치하지 않으면 빌드를 중단한다.

이미지는 CUDA 12.9.1 다이제스트를 사용하고 CPU 빌드에서 AVX2·AVX-512·FMA·BMI2를 끄며 CUDA `sm_70`을 대상으로 한다. 실제 VM 빌드와 라우터, 추론 및 CPU/GPU 호환성은 아직 검증하지 않았다. APT 패키지는 빌드 시점의 저장소를 사용한다.

## 모델과 프리셋

영구 데이터 마운트를 확인하고, 라이선스와 제공자의 체크섬을 검증한 GGUF 파일을 `/srv/ai-data/models/llamacpp`에 둔다. 각 상위 디렉터리는 컨테이너 UID 65534가 탐색할 수 있고 모델은 읽을 수 있어야 한다. 모델 디렉터리는 읽기 전용이다. 모델 추가 후 라우터를 재시작한다.

[models.ini](models.ini)의 `[*]`는 기본 GPU 계층 99개, 컨텍스트 4096, 동시 요청 1개다. 모델별 설정은 예시 주석을 참고해 섹션을 추가한다. 예를 들어 `[example]`에 `model = /models/example.gguf`, `n-gpu-layers = 20`, `threads = 8`을 지정하면 API의 모델 이름 `example`로 선택할 수 있다. 해당 모델의 나머지 계층은 CPU에서 처리한다. GPU 계층 수가 작아질수록 시스템 RAM 사용량과 CPU 작업이 늘 수 있다. 모델 파일 크기에 KV 캐시와 CUDA 작업 공간을 더해 VRAM 및 RAM 예산을 확인한다. BF16·FP8 네이티브 연산은 전제하지 않는다.

프리셋은 root가 소유하고 다른 사용자가 쓰지 못하도록 유지한다. 변경 전 작업을 끝내고 저장소에서 수정한 뒤 라우터 컨테이너를 재생성한다. 모델별 값이 적용되도록 `n-gpu-layers`, `ctx-size`, `parallel`을 라우터 명령줄에 중복 지정하지 않는다. llama.cpp에서는 명령줄 인자가 프리셋보다 우선한다.

빌드 병렬도는 VM RAM 16GiB를 고려하여 기본 4개로 낮췄다. 필요하면 `sudo LLAMACPP_BUILD_JOBS=2 make build SERVICE=llamacpp`처럼 조정한다. Qwen4 모델 파일이 있을 때 models.ini의 주석 예제를 활성화한다. 동적 Expert Cache는 별도 실험 옵션이며 MTP·Vision은 기본 활성화하지 않는다.

## 내장 웹 UI

공식 릴리스 `b13004`의 UI 아카이브를 [고정 SHA-256](ui-b13004.sha256)으로 검증한 후 `ui/apps/chat/dist`에 추출한다. 이 릴리스의 소스 `a105b19`와 고정 서버 커밋 `0a06981` 사이에는 `src/models/qwen4exp.cpp`만 변경되었으므로 UI 소스는 동일하다. Ivy Bridge에서 Rolldown 1.2.18의 네이티브 바인딩 실행 중 SIGILL(132)이 발생해 서버에서 Node/npm 빌드를 하지 않는다. CMake는 제공된 정적 에셋을 임베드하며 다른 버전이나 latest로 대체하지 않는다. 공식 UI의 선택적 Hugging Face 연동 기능은 자체 빌드와 다를 수 있다. UI는 `/`에서 제공된다. 새 upstream CORS 정책에 맞춰 LAN, SSH 터널 및 정식 서비스 origin을 명시한다. 추가 origin이 필요하면 `LLAMACPP_CORS_ORIGINS`에 정확한 목록을 지정한다. 모델 상태 SSE는 추론 작업으로 계산하지 않으며, 클라이언트 연결이 끊기면 조용한 구독도 정리한다. 모델 언로드와 요청 접수는 라우터의 같은 mutex에서 상태를 재확인하며, 이전 프로세스의 요청 정리로 새 프로세스의 요청 수를 감소시키지 않는다. 대화 목록은 브라우저에 남고, 서버에도 저장된다(아래 "대화 기록").

라우터는 기존 안전 정책에 따라 한 번에 하나의 모델만 로드한다. 다른 모델을 선택하기 전에 기존 요청을 마치고 모델을 언로드한다. UI와 API는 동일한 접근 권한을 사용한다.

## 대화 기록

중계 프로세스(`lifecycle.py`)를 지나는 생성 요청(채팅, completion, infill, responses, messages)의 질문과 답변을 `/srv/ai-data/logs/llm/YYYY-MM-DD.jsonl`(KST 날짜)에 한 줄씩 저장한다. 시각, Authentik 사용자(신뢰된 프록시를 거친 경우), 접속 IP, 모델, 요청 본문, 답변, 토큰 사용량을 남기며 요청 헤더(API 키, identity 토큰)와 첨부 파일의 바이트는 저장하지 않는다. 임베딩과 reranking은 저장하지 않는다.

- **사용자에게 알린다.** 웹 UI에는 안내를 띄우지 않으므로 운영자가 저장 사실을 멤버와 새 사용자에게 공지한다. 저장한 API 응답에는 `X-Gnuvil-Chat-Logging: on` 헤더가 붙는다.
- **보관:** `LLM_CHAT_LOG_DAYS`(기본 30일)가 지난 파일은 서비스가 켜져 있는 동안 6시간마다 삭제한다.
- **열람 권한:** 디렉터리는 `65534:65534 0700`이다. 다만 sudo 권한이 있는 계정은 모두 읽을 수 있으므로, 공용 계정을 쓰면 그 계정 사용자 전부가 볼 수 있다.
- **범위 밖:** `docker run`으로 직접 띄운 컨테이너처럼 이 중계를 거치지 않는 요청은 저장되지 않는다.
- **끄기:** `compose.yaml`의 `LLM_CHAT_LOG_DIR`을 제거하고 컨테이너를 다시 만든다.

적용 전에 AI VM에서 디렉터리를 만든다(`portal` Ansible 역할에도 포함된다). 없으면 컨테이너가 시작되지 않는다.

```sh
sudo install -d -m 0700 -o 65534 -g 65534 /srv/ai-data/logs/llm
```

## 운영자 검증 절차

아래는 **AI VM에서 운영자 권한**으로 실행하는 절차다. GPU 전환 전 다른 작업을 확인한다.

```sh
cd /opt/gnuvil-ai
sudo make build SERVICE=llamacpp
sudo make switch SERVICE=llamacpp
sudo make status
curl --fail http://127.0.0.1:8081/health
curl --fail http://127.0.0.1:8081/v1/models
```

모델 목록의 `data[].id`를 확인하고 아래 `MODEL_ID`를 실제 ID로 바꿔 요청한다.

```sh
curl --fail http://127.0.0.1:8081/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"MODEL_ID","messages":[{"role":"user","content":"안녕하세요"}],"max_tokens":64}'
sudo docker compose logs --tail 100 llamacpp
nvidia-smi
```

다른 모델로 전환할 때는 모든 클라이언트의 요청이 끝났는지 확인한 뒤 기존 모델 ID를 넣어 언로드하고, 목록에서 `unloaded`를 확인한다. 그 다음 새 모델로 요청한다.

```sh
curl --fail http://127.0.0.1:8081/models/unload \
  -H 'Content-Type: application/json' -d '{"model":"MODEL_ID"}'
curl --fail http://127.0.0.1:8081/v1/models
```

로그에서 CUDA 장치, GPU 오프로딩 계층, 응답과 VRAM 사용량을 확인한다. 라우터의 `/health`는 라우터 준비 상태이며 개별 모델의 로딩이나 추론 성공을 보장하지 않는다. 모델 로딩 실패 또는 언로드 지연 시 로그와 `nvidia-smi`를 확인한다.

API의 기존 바인딩은 `127.0.0.1:8081` 및 `192.168.50.14:8081`이다. 직접 LAN 접근은 인증 프록시를 우회할 수 있으므로 신뢰된 클라이언트로 제한한다. 정식 서비스는 기존 인증 프록시를 유지한다. 원격 운영자는 필요한 경우 `ssh -L 8081:127.0.0.1:8081 <vm-계정>@<vm-주소>`를 사용한다.

Gnuvil AI Lab 포털에서 llama.cpp를 시작·종료하고 다른 GPU 서비스로 전환할 수 있다. 종료 요청 시 서비스가 새 작업을 잠시 차단하고 전달 중인 API 요청, 모델 로딩, 각 모델의 실행·대기 작업을 확인한다. 작업이 있거나 상태를 확인할 수 없으면 요청 접수를 재개하고 전환을 취소한다. 호스트 Controller는 `/run/gnuvil-llamacpp/lifecycle.sock`을 사용한다. 이 디렉터리는 `portal` Ansible 역할에서 준비한다.

[고정 소스의 라우터와 API 문서](https://github.com/ggml-org/llama.cpp/blob/0a069810e605f3d5486bfea489164dba46647614/tools/server/README.md)

## 업데이트 후보 및 롤백 (2026-12-05)

- upstream: `0a069810e605f3d5486bfea489164dba46647614` (작업 시점 master 스냅샷)
- 새 이미지: `gnuvil-ai/llamacpp:0a06981-cu129-ui3`
- 이전 이미지: `gnuvil-ai/llamacpp:2555826-cu129-ui1` (삭제하지 않는다)

배포 전 로컬 프리셋과 수정 사항을 백업하고 브랜치 변경을 검토한다. AI VM에서 GPU 작업을 마친 후:

```sh
cd /opt/gnuvil-ai
make validate test
sudo LLAMACPP_BUILD_JOBS=4 make build SERVICE=llamacpp
sudo make status
sudo make switch SERVICE=llamacpp
```

전체 Ansible 재실행은 이미지 갱신에 필수적이지 않다. 기존 모델 및 Qwen4의 로딩·추론, 실제 128K, UI·SSE·인증 프록시와 포털 전환을 확인한다. 모델 A 로딩 중/완료 후 B 요청이 거부되고, A의 명시적 언로드가 끝나면 B가 로드되는지 검증한다. 동적 Expert Cache, MTP, Vision은 독립적으로 실측한다.

롤백 시 GPU 서비스를 안전하게 종료하고 이전 커밋의 **llamacpp Compose, lifecycle.py 및 호환되는 models.ini**를 복구한 후 이전 이미지 태그로 실행한다. 새 CLI 옵션과 bind-mounted lifecycle.py 때문에 이미지 태그만 되돌리면 충분하지 않을 수 있다. 최신 이미지의 실제 빌드와 VM/GPU 회귀 검증은 아직 하지 않았다.
