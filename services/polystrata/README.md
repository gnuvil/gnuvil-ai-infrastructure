# PolyStrata 통합 LLM 서비스

PR #39의 단일 Gemma 서비스를 확장한다. 포털에서 PolyStrata 사용권 하나로 모델을 선택한다.
GPU에는 한 번에 하나만 올린다. 서비스 시작 시 기본값은 sc117이고 전환은 현재 사용권에서만 유지한다.
**포털 통합과 모델 시작을 분리한다.** VM에서 세 모델의 오프라인 레지스트리 생성을 확인했다. 각 Qwen의 출력층 223,789행이 변경됐고 다른 910개 텐서는 원본과 일치했다. V100 속도와 장문 안정성은 미측정이다.

- [고정 소스 610521a](https://github.com/simplexai-labs/PolyStrata/commit/610521a6d9208dcfdd57af7b0d42a04bffcd22b1)에는 poly.16 RC3 이후 draft 비활성화 수정이 포함된다. CUDA 12.9.1, SM70, AVX, MMQ off, 빌드 18스레드. 빌드 시 cuobjdump와 readelf로 확인한다.
- [공식 모델 전환](https://github.com/simplexai-labs/PolyStrata/blob/610521a6d9208dcfdd57af7b0d42a04bffcd22b1/docs/BACKENDS.md#changing-the-model)과 [Qwen4](https://github.com/simplexai-labs/PolyStrata/blob/610521a6d9208dcfdd57af7b0d42a04bffcd22b1/docs/models/qwen4.md)의 GGUF 경로를 사용한다.
- 2026-12-17 읽기 전용 관측에서 VM은 20 vCPU, RAM 50 GiB, R580.196.07, V100 16 GB였다. ComfyUI와 Studio 동작 중 가용 37 GiB, 디스크 여유 약 95 GiB였다. 신청과 예약에는 현재 가용 메모리를 사용하지 않는다. 시작 시 MemAvailable이 42 GiB 미만이면 대기하고 예약은 종료 시각까지 재시도한다. 이 값은 초기 보호 기준이며 실제 최대 사용량은 별도 측정한다.
- 기존 포털 릴리스 2d62ac6과 별도 시험 checkout a80cefc의 차이를 고려한다. 기존 Gemma의 013e729 이미지와 polystrata-gemma4.json, standalone Strata 준비 데이터, 기존 키와 llama.cpp 기본 모델은 보존한다.

## 모델과 메모리

| preset.json 키 | API ID | 기본 프리셋 |
| --- | --- | --- |
| sc117 | qwen4-35b-a3b-gsq-rco-iq3_xxs-abliterated | 384K, 10 threads, Q8_0 KV, 내장 MTP |
| stock | qwen4-35b-a3b-gsq-rco-iq3_xxs | 384K, 10 threads, Q8_0 KV, 내장 MTP. 원래(검열판) Qwen4 |
| cyber | qwen4-35b-a3b-cyber-gsq-rco-iq3_xxs | 10 threads, Q8_0 KV, 내장 MTP |
| gemma | gemma4-26b-a4b-qat-uncensored-q4_k_m | 8 threads, int8 KV, Gemma assistant |

SC117의 기본 컨텍스트는 393216토큰이다. Cyber와 Gemma는 131072토큰을 유지한다. V100에서 SC117의 384K 실측은 별도 검증이 필요하다. 각 프리셋은 독립적으로 조정한다. 한 슬롯, VRAM 여유 512 MiB, 자동 전문가 배치와 모델별 사용 빈도 파일, RAM 대화 캐시 2048 MiB를 사용한다. 캐시 디스크 저장은 설정하지 않는다. Qwen은 최근 20480개 KV를 GPU에 두고 과거 구간은 RAM에서 스트리밍한다. 긴 문맥에서 PCIe 전송량과 RAM 사용량을 관찰한다. Gemma의 SWA와 전역 캐시에는 이 옵션을 강제하지 않는다. Gemma 보조 모델의 한계가 131072라 262144에서는 자동으로 draft를 끈다. Gemma 장문에서 VRAM이 모자라면 먼저 MTP를 끄고 캐시와 전문가 배치를 재측정한다.

입력은 prepare.yaml의 읽기 전용 마운트와 model.sha256으로 고정한다. 세 Qwen(sc117, stock, cyber)의 첫 shard는 헤더상 어휘 순서, PLE 설정과 911개 텐서 구조가 일치한다. 기존 IQ4_NL PLE를 공유하고 blk.40을 보존한다. 기존 Strata의 분리된 trunk 대신 원래 본체 각각에 Multilingual Fix v3.1을 적용한다. FP32로 output.weight에 B@A × alpha/rank (37/37)를 더하고 Q8_0으로 저장한다. 유효 변화, 유한값과 재독출 시 다른 텐서의 바이트 일치를 검사한다. 구조 일치만으로 Cyber의 언어 품질을 보장할 수 없다. Gemma와 MTP는 기존 [HauhauCS 파일](https://huggingface.co/HauhauCS/Gemma4-26B-A4B-QAT-Uncensored-HauhauCS-Balanced-MTP/tree/f9093662a2e7ae0503f637088bc96f77a1a70c83)을 그대로 읽는다.

### 병합본 보관과 복구

세 Qwen은 각각 `/srv/ai-data/state/polystrata/packs/<원본 SHA-256>-<LoRA SHA-256>/multilingual-v3.1-IQ3_XXS.gguf`를 사용한다. 이 파일은 원본 삭제 후 유일한 본체이므로 캐시 정리 대상에서 제외하고 백업에 포함한다. 출력층이 이미 병합되어 있어 같은 LoRA를 다시 적용하지 않는다. 공유 PLE와 llama.cpp용 LoRA는 유지한다.

- 일반 준비에서는 model.sha256의 `sc117.merged.gguf`, `stock.merged.gguf`, `cyber.merged.gguf` 값으로 병합본 전체를 검사한다. 원본이 없어도 프리셋과 토크나이저를 다시 만들 수 있다. prepare.yaml이 마운트하는 원본 디렉터리 세 곳은 비어 있어도 유지한다.
- 병합본이 없을 때만 해당 원본 첫 샤드를 검사하고 병합한다. 해시가 다른 병합본이 있으면 중단한다. 파일을 보존한 채 원인을 확인한다. CPU나 수치 라이브러리가 바뀌면 양자화 결과를 다시 검증한다. 스크립트는 원본을 자동 삭제하지 않는다.
- 복구 시 [SC117의 고정 리비전](https://huggingface.co/SC117/Qwen4-35B-A3B-abliterated-GSQ-RCO-GGUF/tree/a2172b7ef252d1e0a0b533fe8dfb5d57c03cbc6f)에서 [기존 Strata 준비 경로](../strata/README.md)의 첫 샤드를 복원한다. Cyber는 아래 fetch-cyber.sh로 준비한다. stock 원본은 [ISTA-DASLab의 고정 리비전](https://huggingface.co/ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF/tree/38e9fe264223145a2c0b52e77d569da0a1161e9f)에서 `private/qwen4-standard/`로 복원한다. llama.cpp가 쓰는 같은 이름의 파일은 alesha-pro의 Uncensored 판(SHA-256 187f5736…)이므로 쓰지 않는다. 기존 독립 Strata의 준비 데이터를 새로 만들 때도 SC117 원본이 필요하다. 이미 생성된 독립 Strata 실행 데이터에는 영향이 없다.

## 전문가 전송과 이미지 입력

[공식 strata-poly 옵션](https://github.com/simplexai-labs/PolyStrata/blob/610521a6d9208dcfdd57af7b0d42a04bffcd22b1/engine/src/poly/main.cpp#L5877-L5924)을 사용한다. 긴 프리필은 `--cpu-share 0 --stage-ahead 1024 --stage-ring 1 --stage-next 1`로 캐시 밖 전문가를 GPU로 전송하고 연산과 겹친다. 디코드는 `--expert-swaps 128`로 자주 쓰는 전문가를 교체한다. 캐시 미스에 CPU가 여전히 쓰일 수 있다. 전문가 가지치기는 하지 않는다. 512 MiB 여유와 128 교체 한도는 측정 전 후보이며 OOM이나 PCIe 부담이 있으면 700 MiB와 64를 비교한다.

공식 [strata-vision](https://github.com/simplexai-labs/PolyStrata/tree/610521a6d9208dcfdd57af7b0d42a04bffcd22b1/terminal/tools/vision)을 CUDA SM70 및 AVX로 빌드한다. 두 Qwen은 기존 llama.cpp BF16 프로젝터를 공유한다. 공식 Qwen 파일과 334개 텐서의 구조가 일치한다. Gemma에는 본체와 같은 HauhauCS Balanced QAT 게시본의 BF16 프로젝터를 쓴다. V100은 upstream의 FP16 변환 경로를 사용한다. 비전 파일은 이미지 특징을 전달한다. 모델의 응답 거부 여부는 별도 검증한다.

첫 이미지에서 GPU 인코더를 시작하고 Qwen은 2048 MiB, Gemma는 2560 MiB를 요청한다. 이미지당 최대 1024 토큰, 유휴 시간 60초 후 VRAM 반환을 설정했다. GPU 부족 시 공식 인코더가 CPU로 전환할 수 있으므로 실제 이미지 검증에서 로그로 CUDA 실행을 확인한다. 포털은 첨부 및 붙여넣기, API는 OpenAI image_url의 base64 data URL 또는 Anthropic base64 블록을 쓴다. 서버 파일 경로와 웹 URL은 upstream 외부 출처 검사와 offline 모드로 제한한다. 포털 요청 전체는 4 MiB, API는 32 MiB까지다.

## 격리 검증을 위한 준비

아래는 향후 승인된 유지보수 시간에 AI VM의 **별도 검증 checkout 루트**에서 운영자가 실행할 절차다. 기존 작업과 사용권, 예약을 먼저 확인한다. 처음부터 준비할 때는 Docker 빌드 캐시 외에 두 원본 약 31 GB와 병합본 약 31.3 GB, 임시 공간이 필요하다. 다른 경로에 이미 같은 파일이 있다면 SHA-256 확인 후 같은 파일시스템에서 하드링크로 연결한다. 다운로드 스크립트는 Cyber 병합본 또는 원본이 있으면 검사만 하고, 둘 다 없을 때만 [고정한 Cyber 첫 shard](https://huggingface.co/sergiogmn/Qwen4-35B-A3B-Cyber-GGUF/tree/eeb1d06e86b4bbbbd9bef6eae76f38b1829cadd2)를 이어받는다. 손상된 입력은 운영자가 확인한다.

```sh
df -h /srv/ai-data
free -h
nvidia-smi
sudo docker compose -f services/polystrata/prepare.yaml config -q
sudo bash services/polystrata/fetch-vision.sh
sudo bash services/polystrata/fetch-cyber.sh
sudo POLYSTRATA_JOBS=18 make build SERVICE=polystrata
sudo python3 -B scripts/polystrata.py
```

준비 컨테이너에는 네트워크와 GPU가 없다. /srv/ai-data/state/polystrata 아래 packs를 재사용하고 새 registry-*에 토크나이저와 strata-*.json을 만든다. 공식 discover에서 preset.json의 모델이 모두 available일 때만 current 링크를 원자적으로 교체한다. 256K는 사용권 반납 후 마지막 명령에 --context 262144를 추가한다. 기본 설정 복원은 옵션 없이 다시 준비한다. 이전 레지스트리로 복귀하려면 서비스 정지와 사용권 반납을 확인하고 이전 registry-*로 current 링크를 원자적으로 되돌린다.

## 접근 제어와 전환

검증용 포털에서 기존 portal.env 값을 유지하고 POLYSTRATA_PORTAL_KEY=/etc/gnuvil-ai/polystrata/api-key를 설정한다. 키 본문은 전달하지 않는다. portal, portal-proxy 및 controller는 같은 리비전으로 맞춘다. 외부 HTTPS 프록시에서는 /polystrata/v1/chat/completions의 4 MiB 본문과 SSE를 허용한다. 포털 /polystrata/는 ready 상태 사용권의 공개 범위에 따라 접근한다. api/models 조회와 api/models/load 전환만 추가하며 변경 요청에는 CSRF와 동일 출처가 필요하다. 제어 소켓, 파일 경로, 설정 수정 API는 공개하지 않는다.

호스트 127.0.0.1:8093의 별도 키로 /v1/models, /v1/chat/completions, /v1/responses, /v1/messages, /v1/messages/count_tokens를 사용한다. 기존 8092 클라이언트는 주소와 키를 변경해야 한다. qwen4-35b-a3b(무검열판), qwen4-standard, qwen4-cyber, gemma4-26b-a4b 별칭을 지원한다. API는 switch_on_request로 지정한 모델을 선택한다. 공식 gate가 작업 종료를 기다린다. 웹에서 명시적 전환은 스트림이나 대기 요청, 다른 전환이 있으면 409, drain 중에는 503이다. 202 뒤에는 상태를 폴링한다. 브라우저가 끊겨도 로드를 계속하고 실패 시 upstream이 이전 엔진을 다시 시작한다. 이전 ID와 loaded가 확인되어야 restored로 표시한다. unverified인 경우 운영 전환을 중단하고 로그와 사용권을 확인한다.

## 사용권에 연동된 내부망 API

내부망 클라이언트에서 `http://192.168.50.14:8093/v1`을 사용한다. 키는 필요 없고 SDK가 필수로 요구하면 임의 값을 쓴다. 허용 대역의 다른 사용자도 활성 사용권으로 추론하고 모델을 바꿀 수 있다. 사용자별 소유권을 확인하지 않는 평문 HTTP이므로 신뢰된 LAN에서만 사용한다.

systemd 서비스는 부팅 후 대기한다. 0.5초마다 로컬 제어 소켓과 플랫폼 SQLite의 사용권을 읽기 전용으로 확인한다. 컨테이너 정보가 기록된 유효한 PolyStrata 사용권이 ready인 동안에만 Nginx를 실행한다. 예약 대기나 모델 최초 로딩 중에는 열지 않는다. 반납·만료·복구 대기 또는 상태 조회 실패 시 다음 검사에서 SIGQUIT으로 신규 연결을 닫고 기존 응답은 마치도록 한다. 컨트롤러가 재검증을 마치면 다시 열린다. 모델 자체의 종료와 GPU 반환은 기존 스케줄러가 담당한다.

AI VM 배포 디렉터리에서 운영자가 다음 명령으로 설치한다. 수동 실행용 기존 유닛은 원본 해시가 일치할 때만 교체한다. 다른 변경이 있거나 이미 실행 중이면 설치를 중단한다.

```sh
sudo bash services/polystrata/lan/install.sh
sudo systemctl enable --now gnuvil-polystrata-lan-proxy
```

프록시를 끄려면 `sudo systemctl disable --now gnuvil-polystrata-lan-proxy`를 실행한다. 키 교체 후에는 해당 유닛을 재시작한다. 유닛이 active여도 사용권이 없으면 8093의 LAN 리스너는 닫혀 있다. VM 일반 사용자로 `cd services/polystrata/lan && PATH=/usr/sbin:$PATH python3 -m unittest test_lease_proxy`를 실행하면 임시 DB와 루프백의 모의 API를 이용해 검사한다.

- 192.168.50.0/24에서 VM IP로 접속하는 비브라우저 클라이언트만 허용한다. 외부 NPM(.8), 다른 네트워크, 브라우저 Origin, 임의 Host를 거절한다. 도메인이나 인터넷 포트 포워딩을 추가하지 않는다.
- 위 다섯 /v1 경로만 중계한다. /api/models, /api/models/load, /health와 관리 소켓은 공개하지 않는다. 기존 인증과 drain은 로컬 게이트웨이에서 계속 적용한다. 프록시가 서버 키를 시작 시 root 전용 /run 파일로 읽어 주입한다. 실제 키를 저장소나 클라이언트로 보내지 않는다.
- 검증 시 LAN 클라이언트에서 `curl -fsS http://192.168.50.14:8093/v1/models`로 조회하고, 비허용 출처와 관리 경로 거절, 스트리밍, 이미지 입력, 키 비노출과 사용권 반납 후 차단을 확인한다.

## 대화 기록

게이트웨이는 llama.cpp와 같은 `services/llamacpp/chatlog.py`로 `/v1/chat/completions`, `/v1/responses`, `/v1/messages` 요청과 답변을 `/srv/ai-data/logs/polystrata/날짜.jsonl`에 저장한다. 포털 채팅과 LAN API를 모두 기록한다. `/v1/models`와 `count_tokens`는 기록하지 않는다. 웹 화면에는 안내가 없으므로 운영자가 사용자에게 알린다. 기록된 응답에는 `X-Gnuvil-Chat-Logging: on` 헤더가 붙는다.

- 각 기록의 `via`는 `portal` 또는 `lan`이다. 포털 채팅은 본인 사용권이 있어야 열리므로 그 시각의 사용권 보유자가 사용자다. LAN 기록의 `ip`는 LAN 프록시가 넘긴 실제 클라이언트 주소다.
- 첨부 이미지의 base64는 저장하지 않는다. API 키와 요청 헤더도 저장하지 않는다. 30일이 지난 파일은 게이트웨이가 지운다(`LLM_CHAT_LOG_DAYS`).
- 게이트웨이와 기록 모듈은 Compose로 마운트하므로 바꿔도 CUDA 이미지를 다시 빌드하지 않는다. 기록 디렉터리는 `sudo install -d -o 65534 -g 65534 -m 0700 /srv/ai-data/logs/polystrata`로 만든다. 기록을 끄려면 compose.yaml의 `LLM_CHAT_LOG_DIR`를 지운다.

## 운영 전 통과 조건

검증용 포털에서 독점 사용권을 얻고 모델을 선택한 뒤 VM 루트 권한으로 각 키에 대해 실행한다. 전환이 끝날 때까지 기다린다. 장문 검사는 긴 시간과 높은 RAM을 사용할 수 있다.

```sh
sudo python3 services/polystrata/benchmark.py sc117
sudo python3 services/polystrata/benchmark.py sc117 --context 131072
# 256K 레지스트리를 준비하고 별도 사용권으로 재시작한 뒤
sudo python3 services/polystrata/benchmark.py sc117 --context 262144
```

- cyber, gemma도 반복한다. 예열 1회 후 3회 엔진 predicted_per_second 중앙값, prefill, 캐시 재사용, draft 채택률과 VRAM 및 RAM 최고치를 기록한다. Qwen 기준 약 110 t/s(약 19K 입력), Gemma 약 102 t/s(기존 32K 설정, MTP off, 35 입력과 2048 생성 시 102.3)를 참고한다. Cyber는 자체 과거 기준이 없다. 합성 입력은 선별용이다. 회귀 판정 전 이전 이미지와 새 이미지에 동일 입력, 길이, 샘플링, 캐시 조건을 적용한다. 장문은 실제 usage가 한계에서 2048 토큰 이내에 도달해야 하고 별도로 초반 정보 회수와 답변 품질을 확인한다.
- SIGILL, CUDA 오류, OOM, swap, 모델 전환 후 잔류 메모리, 한국어 한자 혼입과 반복, 각 API의 스트리밍과 도구 호출을 확인한다. 별도 복제 레지스트리로 실패와 복구를 유도하고 전환 중 사용권 반환, 대기열 및 타인 접근 거부를 확인한다.
- 위 조건을 통과한 뒤 기존 서비스 비활성화를 검토한다. availability.json의 disabled_legacy는 기본 빈 배열이다. 기존 사용권과 대기열이 비었을 때만 ["strata", "llamacpp"]로 바꿔 일관된 릴리스로 배포한다. 복구 시 빈 배열과 이전 서비스 이미지를 사용한다. 기존 Compose 서비스와 실행에 필요한 모델은 유지한다.
