# llama.cpp 모델 라우터

`llama-server`를 라우터 모드로 실행한다. `/srv/ai-data/models/llamacpp`의 GGUF 모델을 검색하고 요청의 `model` 이름으로 모델을 선택한다. 첫 요청에 모델을 로드하며, 기본 동시 로드 한도는 V100의 16GB VRAM을 고려해 1개다. 모델과 이미지는 포함하지 않는다. 라우터 자체는 실험적 기능이다.

llama.cpp 사전 릴리스 `b13098`의 커밋 `7b9a6d7ec0d29416186e768d3e8c3800f7f06821`을 빌드한다. 모델 요청의 대기, 자동 축출, 언로드 및 모델 프로세스 종료는 upstream 라우터 동작을 따른다. Compose는 `--models-max 1`을 적용한다. 서비스 프록시는 모델 다운로드·삭제를 차단하며, 해당 작업은 Gnuvil 포털 모델 관리자에서 처리한다.

이미지는 CUDA 12.9.1 다이제스트를 사용하고 CPU 빌드에서 AVX2·AVX-512·FMA·BMI2를 끄며 CUDA `sm_70`을 대상으로 한다. 실제 VM 빌드와 라우터, 추론 및 CPU/GPU 호환성은 아직 검증하지 않았다. APT 패키지는 빌드 시점의 저장소를 사용한다.

## 모델과 프리셋

영구 데이터 마운트를 확인하고, 라이선스와 제공자의 체크섬을 검증한 GGUF 파일을 `/srv/ai-data/models/llamacpp`에 둔다. 각 상위 디렉터리는 컨테이너 UID 65534가 탐색할 수 있고 모델은 읽을 수 있어야 한다. 모델 디렉터리는 읽기 전용이다. 모델 추가 후 라우터를 재시작한다.

[models.ini](models.ini)의 `[*]`는 기본 GPU 계층 99개, 컨텍스트 4096, 동시 요청 1개다. 모델별 설정은 예시 주석을 참고해 섹션을 추가한다. 예를 들어 `[example]`에 `model = /models/example.gguf`, `n-gpu-layers = 20`, `threads = 8`을 지정하면 API의 모델 이름 `example`로 선택할 수 있다. 해당 모델의 나머지 계층은 CPU에서 처리한다. GPU 계층 수가 작아질수록 시스템 RAM 사용량과 CPU 작업이 늘 수 있다. 모델 파일 크기에 KV 캐시와 CUDA 작업 공간을 더해 VRAM 및 RAM 예산을 확인한다. BF16·FP8 네이티브 연산은 전제하지 않는다.

운영 프리셋은 VM의 `/etc/gnuvil-ai/llamacpp/models.ini`에 둔다. Compose는 전용 디렉터리를 `/etc/llamacpp`에 읽기 전용으로 마운트한다. 최초 배포 시 AI VM의 저장소 루트에서 운영자 권한으로 아래 명령을 실행한다. 이미 운영 중인 프리셋이 있다면 이 경로에 그 파일을 보존한다.

```sh
sudo install -d -o root -g root -m 0755 /etc/gnuvil-ai/llamacpp
if ! sudo test -e /etc/gnuvil-ai/llamacpp/models.ini; then
    sudo install -o root -g root -m 0644 services/llamacpp/models.ini /etc/gnuvil-ai/llamacpp/models.ini
fi
```

운영 프리셋 변경 후에는 진행 중인 작업을 마치고 라우터를 정상 종료한 뒤 다시 시작한다. 모델별 값이 적용되도록 `n-gpu-layers`, `ctx-size`, `parallel`을 라우터 명령줄에 중복 지정하지 않는다. llama.cpp에서는 명령줄 인자가 프리셋보다 우선한다.

빌드 병렬도는 VM RAM 16GiB를 고려하여 기본 4개로 낮췄다. 필요하면 `sudo LLAMACPP_BUILD_JOBS=2 make build SERVICE=llamacpp`처럼 조정한다. Qwen4 모델 파일이 있을 때 models.ini의 주석 예제를 활성화한다. 동적 Expert Cache는 별도 실험 옵션이며 MTP·Vision은 기본 활성화하지 않는다.

## 내장 웹 UI

서버와 같은 `b13098` 릴리스에서 제공하는 UI 아카이브를 [고정 SHA-256](ui-b13098.sha256)으로 검증한 후 `ui/apps/chat/dist`에 추출한다. Ivy Bridge의 Rolldown 네이티브 바인딩에서 보고된 SIGILL을 피하기 위해 CMake로 정적 에셋을 임베드한다. 공식 UI의 선택적 Hugging Face 연동 기능은 자체 빌드와 다를 수 있다. UI는 `/`에서 제공된다. 새 upstream CORS 정책에 맞춰 LAN, SSH 터널 및 정식 서비스 origin을 명시한다. 추가 origin이 필요하면 `LLAMACPP_CORS_ORIGINS`에 정확한 목록을 지정한다. 모델 상태 SSE는 추론 작업으로 계산하지 않으며, 클라이언트 연결이 끊기면 조용한 구독도 정리한다. 대화 목록은 브라우저에 남는다. 기본 Compose 설정에서는 서버에도 생성 요청과 응답을 저장한다([대화 기록](#대화-기록) 참조).

UI와 API는 동일한 접근 권한을 사용한다.

## 대화 기록

중계 프로세스(`lifecycle.py`)를 지나는 생성 요청(채팅, completion, infill, responses, messages)의 질문과 답변을 `/srv/ai-data/logs/llm/YYYY-MM-DD.jsonl`(KST 날짜)에 한 줄씩 저장한다. 시각, Authentik 사용자(신뢰된 프록시를 거친 경우), 접속 IP, 모델, 요청 본문, 답변, 토큰 사용량을 남기며 요청 헤더(API 키, identity 토큰)와 첨부 파일의 바이트는 저장하지 않는다. 임베딩과 reranking은 저장하지 않는다.

- **사용자에게 알린다.** 웹 UI에는 안내를 띄우지 않으므로 운영자가 저장 사실을 멤버와 새 사용자에게 공지한다. 저장한 API 응답에는 `X-Gnuvil-Chat-Logging: on` 헤더가 붙는다.
- **보관:** `LLM_CHAT_LOG_DAYS`(기본 30일)가 지난 파일은 서비스가 켜져 있는 동안 6시간마다 삭제한다.
- **열람 권한:** 디렉터리는 `65534:65534 0700`이다. 다만 sudo 권한이 있는 계정은 모두 읽을 수 있으므로, 공용 계정을 쓰면 그 계정 사용자 전부가 볼 수 있다.
- **범위 밖:** `docker run`으로 직접 띄운 컨테이너처럼 이 중계를 거치지 않는 요청은 저장되지 않는다.
- **끄기:** 운영 환경에 `GNUVIL_LLM_CHAT_LOG_DIR=`로 빈 값을 설정하고 컨테이너를 다시 만든다.

적용 전에 AI VM에서 운영자 권한으로 로그 디렉터리를 만든다. 없으면 컨테이너가 시작되지 않는다.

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

기존 모델을 수동으로 언로드하려면 모든 클라이언트의 요청이 끝났는지 확인한 뒤 해당 모델 ID를 넣어 요청하고, 목록에서 `unloaded`를 확인한다.

```sh
curl --fail http://127.0.0.1:8081/models/unload \
  -H 'Content-Type: application/json' -d '{"model":"MODEL_ID"}'
curl --fail http://127.0.0.1:8081/v1/models
```

로그에서 CUDA 장치, GPU 오프로딩 계층, 응답과 VRAM 사용량을 확인한다. 라우터의 `/health`는 라우터 준비 상태이며 개별 모델의 로딩이나 추론 성공을 보장하지 않는다. 모델 로딩 실패 또는 언로드 지연 시 로그와 `nvidia-smi`를 확인한다.

API의 호스트 바인딩은 루프백(`127.0.0.1:8081`)을 기본으로 유지하며, 외부·내부망 개발 도구에서는 포털의 **사용자 설정 → 언어 모델 개인 API 키**에서 발급받은 개인 API 키(`gnv_…`)로 `https://ai.gnuvil.org/api/llamacpp/v1`(`/v1/models`, `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, `/v1/messages`, `/v1/embeddings`)을 호출한다. 웹 UI는 `https://llamacpp.ai.gnuvil.org`를 사용한다. 전환 기간에는 기존 주소도 허용한다. `LLAMACPP_CORS_ORIGINS`를 덮어쓸 경우 신규 주소와 `https://llamacpp.gnuvil.org`를 모두 포함한다. 원격 운영자는 필요한 경우 `ssh -L 8081:127.0.0.1:8081 <vm-계정>@<vm-주소>`를 사용한다.

Gnuvil AI Lab 포털에서 llama.cpp를 시작·종료하고 다른 GPU 서비스로 전환할 수 있다. 종료 요청 시 서비스가 새 작업을 잠시 차단하고 전달 중인 API 요청, 모델 로딩, 각 모델의 실행·대기 작업을 확인한다. 작업이 있거나 상태를 확인할 수 없으면 요청 접수를 재개하고 전환을 취소한다. 호스트 Controller는 `/run/gnuvil-llamacpp/lifecycle.sock`을 사용한다. 이 디렉터리는 `portal` Ansible 역할에서 준비한다.

[고정 소스의 라우터와 API 문서](https://github.com/ggml-org/llama.cpp/blob/7b9a6d7ec0d29416186e768d3e8c3800f7f06821/tools/server/README.md)

## 업데이트 및 롤백

- upstream 사전 릴리스 `b13098` (`7b9a6d7ec0d29416186e768d3e8c3800f7f06821`)
- 새 이미지 `gnuvil-ai/llamacpp:b13098-cu129-upstream1`
- 이전 이미지 `gnuvil-ai/llamacpp:0a06981-cu129-ui3`

배포 전 실제 실행 중인 이미지와 로컬 프리셋을 기록하고 롤백용 이미지와 설정을 보존한다. AI VM의 배포 디렉터리에서 일반 사용자로 정적 검사와 테스트를 실행하고 운영자 권한으로 빌드한다.

```sh
cd /opt/gnuvil-ai
make validate test
sudo LLAMACPP_BUILD_JOBS=4 make build SERVICE=llamacpp
sudo make status
```

빌드가 끝나면 GPU 작업을 마치고 포털에서 실행 중인 GPU 서비스를 정상 종료한다. 같은 디렉터리에서 운영자 권한으로 새 이미지를 시작한다.

```sh
sudo make switch SERVICE=llamacpp
```

기존 모델의 로딩·추론, 다음 모델 요청 시 모델 전환과 VRAM 사용량, UI·SSE·인증 프록시를 확인한다. 포털 종료 요청은 추론 중에 보류되고 작업이 끝나면 정상 종료되는지 확인한다.

롤백 시 GPU 서비스를 정상 종료하고 이전 배포의 **llamacpp Compose, lifecycle.py 및 호환되는 models.ini**를 복구한 후 보존한 이전 이미지로 실행한다. 새 이미지의 실제 빌드와 VM/GPU 회귀 검증은 운영자가 수행한다.
