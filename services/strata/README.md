# Strata · Tesla V100 운영 준비

2026-12-17 기준 기존 llama.cpp와 별도 GPU 사용권으로 운영한다. 포털의 서비스 목록과 상세 화면에 Strata를 표시한다.
[availability.json](availability.json)의 enabled가 false이면 GPU 신청·예약 대상에서 제외하고,
운영자 start / restart, GPU 전환과 컨테이너의 엔진 실행을 차단한다.
메모리 증설로 자동 해제되지 않는다. 준비 도구와 정상 종료는 계속 사용할 수 있다.
기존 포털은 별도 release와 GPU 서비스 디렉터리를 사용하므로 Strata의 Compose는
현재 release에 포함된 파일을 직접 사용한다. DNS와 Authentik 라우팅은 유지한다.

## 빌드와 배치

- [공식 v0.2.32](https://github.com/Niko1221/Strata/releases/tag/v0.2.32),
  [고정 소스](https://github.com/Niko1221/Strata/tree/5b5df5c206da229f3b68069034b8f85d7eff482b),
  Engine 0.1.81, Control 0.1.82. 서버 별도 checkout은 /opt/gnuvil-ai-strata.
- VM에서 Ubuntu 26.04.1 LTS, E5-2680 v2 20 vCPU, NUMA 2개, AVX와 F16C,
  AVX2·FMA 없음, 증설 후 RAM 약 50 GiB, swap 4 GiB, V100 PCIe 16384 MiB,
  드라이버 580.196.07을 확인했다. 호스트 nvcc는 PATH에 없다. Proxmox 물리 메모리와
  ballooning은 게스트에서 확정할 수 없다.
- 이미지 안에서 Ubuntu 24.04, CUDA 12.9.1 devel, 시스템 Python 3.12, uv sync --locked.
  [V100 빌드 지침](https://github.com/Niko1221/Strata/blob/v0.2.32/docs/NVIDIA_V100.md)에 따라
  CMake Release, STRATA_ENABLE_CUDA, STRATA_NATIVE_EXPERTS, STRATA_Q6K_EXPERTS,
  STRATA_EXPERIMENTAL_SM60은 ON, STRATA_BUILD_TESTS와 STRATA_PORTABLE은 OFF,
  CMAKE_CUDA_ARCHITECTURES=70, STRATA_ISA_FLOOR=avx.
  setup.py가 STRATA_NVCC와 STRATA_ISA_FLOOR를 인식하며 Dockerfile은 같은 값을 CMake에 전달한다.
  setup.sh --build --no-start는 카드 탐색과 모델 취득을 함께 수행할 수 있어
  GPU 없는 빌드는 strata 타깃만 컴파일하고 파일 준비에는 같은 릴리스의 setup.py 함수를 직접 호출한다.
  바이너리의 SM70 ELF와 CUDA 12 동적 의존성은 빌드 중 cuobjdump와 readelf로 검사한다.
  런타임 분기용 AVX2·AVX512 오브젝트도 컴파일되므로 SIGILL 여부는 추후 실기 확인이 필요하다.
- STRATA_GEOMETRY=q4_lite로 통합 strata를 빌드한다. Ninja 병렬도 기본값은 18이며 CUDA 컴파일은 최대 6개로 제한한다. 다른 작업과 겹치거나 메모리 압력이 높으면
  STRATA_JOBS를 줄인다. 팬·전력·드라이버 정책은 바꾸지 않는다.

아래는 Ubuntu VM에서 sudo 권한으로 재현할 때의 명령이다. 운영 checkout을 전환하지 않는다.
최초 설치는 빈 경로에서 수행한다. 배포할 GitHub 커밋 전체 SHA를 REV에 지정한다.

```bash
cd /opt/gnuvil-ai
sudo git fetch origin codex/strata-v100
test "$(sudo git rev-parse FETCH_HEAD)" = "${REV:?set reviewed SHA}" || exit 1
sudo git clone --no-hardlinks --no-checkout . /opt/gnuvil-ai-strata
cd /opt/gnuvil-ai-strata
sudo git checkout --detach "$REV"
sudo python3 -I scripts/check-controller-files.py "$PWD"
sudo python3 -B scripts/validate.py
sudo docker compose -f services/strata/prepare.yaml config -q
sudo docker compose --profile strata build strata
sudo python3 -B scripts/strata.py prepare
```

갱신 시 clone 대신 별도 checkout에서 아래 절차를 사용한다. 변경된 빌드와 준비 단계만 다시 수행한다.

```bash
cd /opt/gnuvil-ai-strata
sudo git -C /opt/gnuvil-ai fetch origin codex/strata-v100
sudo git fetch origin refs/remotes/origin/codex/strata-v100
test "$(sudo git rev-parse FETCH_HEAD)" = "${REV:?set reviewed SHA}" || exit 1
sudo git checkout --detach "$REV"
```

## 모델 선택과 원본

호스트 루프백에서 Strata API 키를 사용한다. `GET /v1/models`에서 세 모델을 찾을 수 있고,
추론 요청의 `model` 값으로 선택한다.

| 모델 | API 모델 ID | 컨텍스트 |
|---|---|---:|
| 원본 Standard | `qwen4-35b-a3b-gsq-rco-iq3_xxs` | 393216 |
| SC117 abliterated | `qwen4-35b-a3b-gsq-rco-iq3_xxs-abliterated` | 393216 |
| Cyber | `qwen4-35b-a3b-cyber-gsq-rco-iq3_xxs` | 131072 |

이용권 시작 시 Standard를 로드한다. 다른 모델의 첫 요청은 기존 요청이 없을 때 현재 엔진을
정상 종료한 뒤 선택한 모델을 로드한다. 모델을 교체하는 데 시간이 걸릴 수 있다. 처리 중인 요청이나
전환이 있으면 다른 모델 요청에 HTTP 409를 반환한다. 보호 요청의 텍스트·비전 처리는 동일한 Q4LP 엔진을 사용한다.

[모델 프리셋](preset.json)은 모델별 원본 GGUF와 SHA-256을 고정한다. 세 모델은 각 원본의
출력층과 내장 blk.40 MTP를 사용하고, 기존 IQ4_NL Engram과 Qwen4 BF16 비전 프로젝터를 공유한다.
오프라인 준비는 모델별 팩, 토크나이저, 정책 테이블 및
`/srv/ai-data/state/strata-q4lp/model-configs/<모델>.json`을 생성한다.
이용권이 없는 Ubuntu VM의 현재 릴리스 루트에서 운영자는 `sudo python3 -B scripts/strata.py prepare --model standard`
또는 `--model cyber`, `--model abliterated`로 원본에서 준비한다. 이미 준비된 SC117 팩은 로컬 원본을 다시 받지 않고 재사용했다.
Standard와 abliterated의 준비 팩은 SSD의 `/srv/ai-data/models/strata-q4lp/prepared`에 둔다.
Cyber는 SSD 용량이 확보될 때까지 상태 볼륨의 준비 팩을 사용한다. 모델별 설정과 Q4LP 테이블은
상태 볼륨에 두고, 컨테이너의 팩 경로는 세 모델 모두 `/data/prepared/<SHA-256>`를 사용한다.

## 한국어 정책

`gnuvil-ai/strata:0.2.32-cu129-sm70-q4lp2`는 Strata Engine 0.1.81에
[Q4LP v0.4.1](https://github.com/Burntgogi/qwen4-35B-lang-output/tree/58feebe8108710ec7d0682a352e43dfaf5752b4d)을
적용한다. Q4LP가 요청 또는 대화 이력에서 한국어를 감지하면 클라이언트 설정 없이 `ko` 정책을 적용한다.
추론 결과가 한국어가 아니거나 언어가 모호하면 정책을 적용하지 않는다. 명시적으로 끄려면
`"language_policy": {"mode": "off"}`를 보낸다. `ko`가 적용된 응답은
`X-Strata-Lang-Policy: strict;profile=ko`를 반환한다. 보호 요청은 기존 선형 검증 경로를 쓴다.

새 준비 데이터의 운영자 스위치 `/srv/ai-data/state/strata-q4lp/q4lp-state`는 `on`으로
초기화한다. 다시 준비할 때는 기존 스위치 값을 유지한다. 이전 후보(q4lp1)의 V100 실측에서는
명시적 OFF가 한자 4자, 명시적 ON이 한자 0자였다. q4lp2는 같은 CUDA 바이너리를 사용하고
요청 정책 기본값을 변경한다.

## 실행 조건

최대 384K 프리셋은 availability.json에 설정된 가용 메모리 기준을 만족할 때 시작한다. 컨테이너에 같은 availability.json을 읽기 전용으로 마운트한다. 메모리가 부족해도 신청과 예약은 가능하다. VM 할당량을 늘린 뒤 재부팅하면
tmpfiles가 /run/gnuvil-strata를 만든다. 기존 GPU 사용권과 실행 중인 작업은 유지한다.
시작할 때 cgroup 여유도 확인한다. RAM 여유가 생겨도 자동으로 기동하지 않는다.
포털은 GPU 신청과 종료를 관리한다. 호스트에는 `127.0.0.1:8092`만 게시한다.
`STRATA_RUNTIME_IMAGE`로 검증된 운영 이미지를 지정할 수 있다. 운영 VM은 별도 빌드한
0.2.41 계열 이미지를 사용한다. 이 저장소의 Dockerfile과 준비 이미지는 0.2.32 계열이므로
기본 이미지를 빌드할 때 운영 이미지 태그를 덮어쓰지 않도록 이 변수를 해제한다.
운영자 명령은 다른 GPU 서비스가 중지된 상태에서 사용한다.

```bash
cd /opt/gnuvil-ai-strata
sudo python3 -B scripts/strata.py start
sudo docker compose --profile strata logs --tail 100 strata
curl -fsS http://127.0.0.1:8092/health
# 필요할 때 각각 실행
sudo python3 -B scripts/strata.py restart
sudo python3 -B scripts/strata.py stop
```

컨테이너 진입점은 python -u gateway.py다. 내부 명령은 다음과 같다.

```bash
python -u serve/server.py --engine strata --offline --config /data/model-configs/standard.json --host 127.0.0.1 --port 8080
```

API 키는 VM에서 최초 준비 시 /etc/gnuvil-ai/strata/api-key에 생성한다. 컨테이너는
읽기 전용 파일에서 읽고 자식 프로세스의 STRATA_API_KEY로 넘긴다. 키를 저장소나 로그에 넣지 않는다.
호스트의 127.0.0.1:8092에서 /health는 로드 상태를 확인하고, /v1/models,
/v1/chat/completions, /v1/responses, /v1/messages, /v1/messages/count_tokens는
Bearer 또는 x-api-key를 Strata에 전달한다. SSE는 스트리밍으로 중계한다.
정상 종료는 /run/gnuvil-strata/lifecycle.sock을 통해 신규 요청을 차단한 뒤
진행 중 요청과 /slots를 확인한다. 종료 후 GPU 메모리 반환을 확인한다.
롤백은 위 stop 후 기존 포털에서 llama.cpp를 다시 선택한다.
도메인과 Authentik, 모델 별칭 연결은 독립 검증 후 별도로 전환한다.

## 포털 채팅

포털의 /strata/는 엔진과 같은 커밋의 공식 웹 클라이언트를 빌드 시 가져온다.
서비스 카드 또는 사용권 화면의 ‘Strata 채팅 열기’로 접속한다. 채팅 기록은 브라우저에
저장될 수 있으므로 공용 기기에서는 대화를 삭제한다. 모든 요청은 Controller에서 현재
Strata 사용권 소유자와 실행 중인 컨테이너를 확인한다. 모델 제어, 서버 설정과 전체 요청 기록은
공유하지 않는다. 채팅은 기존 strata:8092 게이트웨이를 거쳐 스트리밍한다.

VM 운영자는 /etc/gnuvil-ai/portal.env에 STRATA_PORTAL_KEY=/etc/gnuvil-ai/strata/api-key를
지정하고 portal을 빌드한 뒤 portal과 portal-proxy만 재생성한다. 키 파일은 root:65534,
0440으로 유지하고 교체하면 바인드 마운트를 다시 생성한다. 미설정 시 /dev/null을 연결해
추론을 차단한다. 외부 프록시도 /strata/v1/chat/completions에서 SSE를 허용해야 한다.
VM에서 sudo 권한으로 docker compose --env-file /etc/gnuvil-ai/portal.env --profile portal-access
config -q를 실행해 설정을 검증하고, 로그인한 사용권 소유자가 /strata/health에서 loaded 값을 확인한다.

## 대화 기록

게이트웨이는 llama.cpp·PolyStrata와 같은 services/llamacpp/chatlog.py로 /v1/chat/completions,
/v1/responses, /v1/messages의 요청과 답을 /srv/ai-data/logs/strata에 날짜별 JSONL로 남기고
LLM_CHAT_LOG_DAYS(기본 30일)가 지나면 지운다. 기록에는 service=strata, via(portal 또는 lan),
실제로 답한 served_model이 붙고, LAN 요청은 클라이언트 IP를 남긴다. 토큰 세기와 인증에 실패한
요청은 남기지 않는다. 요청 헤더(API 키)는 쓰지 않는다. 포털 기록에는 사용자 이름이 없으므로 그 시각의
사용권과 공개 범위로 사용자를 확인한다. 웹 화면에는 안내가 없으니 운영자가 사용자에게 알린다.
기록된 응답에는 X-Gnuvil-Chat-Logging 헤더가 붙는다. 끄려면 운영 환경에서 `GNUVIL_LLM_CHAT_LOG_DIR=`로 빈 값을 지정하며,
다음 Strata 시작부터 적용된다.

게이트웨이와 chatlog.py는 바인드 마운트라 바꿔도 CUDA 이미지를 다시 빌드하지 않는다. 처음 적용하기
전에 VM에서 sudo install -d -o 65534 -g 65534 -m 0700 /srv/ai-data/logs/strata로 기록 폴더를 만든다.
시험은 aiohttp가 있는 환경에서 python -m unittest services/strata/test_gateway.py로 한다.

## 운영 설정과 벤치마크

운영 서버의 전용 환경 파일에 `STRATA_RUNTIME_IMAGE`, `GNUVIL_LLM_CHAT_LOG_DIR`,
`STUDIO_REQUEST_LOG`, `STUDIO_GPU_ADMINS`를 둔다. 컨트롤러는 systemd의 EnvironmentFile로
읽는다. 수동 실행은 같은 값을 적용한 환경에서 수행한다. 세 언어 모델 서비스는
`GNUVIL_LLM_CHAT_LOG_DIR` 미설정 시 기존 기록 경로를 쓰고 빈 값이면 기록을 끈다.
Studio 요청 로그를 끄려면 `STUDIO_REQUEST_LOG=off`를 지정한다. 실제 값은 Git에 올리지 않는다.

개발 환경의 저장소 루트에서 일반 사용자로 `python3 scripts/strata_benchmark.py`를 실행하면
측정 계획만 출력한다. 실제 측정은 운영자가 승인한 GPU 유휴 시간에 VM의 릴리스 루트에서
sudo 권한으로 `--run`을 지정할 때만 수행한다. Standard 준비 팩과 모델 SSD가 필요하다.
결과는 기본적으로 `outputs/` 아래에 저장한다.

## 메모리와 추후 검증

- Standard와 abliterated는 393216 컨텍스트, 슬롯 1개, INT8 KV와 20480개 GPU 상주 셀을 사용한다. Cyber는 기존 131072 컨텍스트를 사용한다.
  기존 384K 운영 설정과 같이 YaRN 스케일 1.5, 대화 캐시 8192 MiB를 사용한다.
  [이전 구성의 V100 384K 동시 요청 실측](../../docs/qwen4-long-context-benchmark.md)은 참고용이다.
- --expert-cache auto는 가용 VRAM에 맞춘다. --resident-experts는 CPU 쪽 복사본과
  페이지 고정을 요청하므로 제외했다. --no-prefill-borrow는 프롬프트 버퍼가 Expert 슬롯을
  빌리지 않도록 하고 --no-kv-grow는 KV 동적 확장을 끈다. 이 조합은 VRAM 여유를 줄일 수 있다.
  40 × 256 = 10,240개 전체 상주 여부는 INFO의 expert_slots와 experts, 적중률,
  CPU 연산 비율로 판단한다. 단일 16 GiB V100에서 MTP를 포함한 전체 상주는 보장되지 않는다.
- --ple-io ram, --prefill 2048(Standard 4096), --vram-reserve-mib 512, --conversation-cache-mib 8192.
  Loop와 DFlash2를 요청하지 않는다. SM70 최적화는 upstream 기본값을 따른다.
  JSON의 기본 --spec 2는 일반 디코드용이다. [Control](https://github.com/Niko1221/Strata/blob/v0.2.32/terminal/serve/qwen4_kind.py)이
  qwen4_mtp_mode=on, qwen4_mtp_spec=3을 적용할 때 --mtp와 --spec 3으로 교체한다.
  실제 적용은 시작 로그에서 확인한다.
- 기존 [q4_lite SM70 오류](https://github.com/Niko1221/Strata/issues/8145)와
  [구형 패키지 이슈](https://github.com/Niko1221/Strata/issues/7932)를 고려해 통합 strata만 빌드한다.
  [다중 V100 동시 prefill 보고](https://github.com/Niko1221/Strata/issues/9751)는 단일 카드와 조건이 다르다.

증설 후 첫 검증은 설정을 백업하고 128K × 1부터 시작한다. 256K × 1, 256K × 2,
512K × 2, 1M × 1, 1M × 2 순으로 진행한다. 엔진은 슬롯별로 컨텍스트를 할당한다.
각 단계에서 /slots의 n_ctx와 로그로 확인한다. 1M × 2는 총 2,097,152 토큰이다.
Proxmox ballooning, MemAvailable, VmRSS, VmLck, memlock 한도, cgroup memory.current,
memory.events, swap, OOM 기록이 악화되면 확장을 중단한다. 먼저 SIGILL과 CUDA 오류,
인증 거부, SSE, reasoning, 도구 호출, 종료 및 재시작을 검증한다.

| 지표 | llama.cpp 사용자 제공 참고치 | Strata 목표 | 이번 측정 |
|---|---:|---:|---|
| 에이전트 실효 출력 | 약 25 tok/s | 80~100 tok/s | 미실시 |
| Prefill | 약 300 tok/s | 2,000 tok/s 이상 | 미실시 |

동일 원본·프롬프트·샘플링·LoRA 조건을 맞추고 cold/warm 로드, TTFT,
4K/16K/32K/64K/128K prefill, decode, MTP 채택률, ZCode 실효 출력, 캐시 적중과
재처리 비용, VRAM/RAM 최대치, PCIe 전송량, 전력·온도·GPU 이용률을 기록한다.
한국어 채팅, 코드 작성·수정, JSON 및 연속 도구 호출, 장문 검색 정확도, 두 세션 교차·동시 처리와
비활성 세션 복원 여부를 포함한다. MTP off/on, spec 2/3/4, prefill 2048/4096/8192,
resident 20480/32768, reserve 256/512/768/1024 MiB, KV 형식, PLE ram/mmap,
NUMA·affinity, 체크포인트와 PCIe 옵션은 한 번에 하나만 바꾼다.

## 이미지 입력

`q4lp4`는 기존 CUDA 12.9 SM70·AVX 비전 인코더와 Qwen4 BF16 프로젝터를 사용한다.
프로젝터는 `/input/qwen-vision.gguf`에 읽기 전용으로 연결한다. 비전 설정의 모델 참조는
요청에서 선택한 모델의 trunk를 가리킨다. API는 base64 data URL로 이미지 입력을 받으며,
비전 인코더의 GPU 메모리 반환 설정은 기존 운영값을 사용한다.
