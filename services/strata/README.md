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
- STRATA_GEOMETRY=q4_lite로 통합 strata를 빌드한다. Ninja 병렬도 기본값은 18이며 CUDA 작업도 같은 한도를 사용한다. 다른 작업과 겹치거나 메모리 압력이 높으면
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

## 원본과 생성 파일

오프라인 준비 컨테이너가 /srv/ai-data/models/llamacpp 아래 다음 원본을 읽기 전용으로 연결한다.

| 파일 | SHA-256 |
|---|---|
| private/qwen4-abliterated/Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-abliterated-00001-of-00002.gguf | 8c10000e08a4c97def0fdddf0aeda3bb9c801c832eb256d56aee03c0b5e4b4f3 |
| loras/qwen4-35b-a3b-multilingual-fix.gguf | b126f7b39ce909caab34ba9ab9eb5eb5d69d360bbd56f5367326f49e48979554 |
| engram/Qwen4-35B-A3B-engram-IQ4_NL.gguf_file | da740466adc6ca45106b7bb1612a6f47be3c0079364be382c299aa001287ba2b |

PolyStrata 병합 후 SC117 첫 샤드를 삭제한 경우, 독립 Strata의 기존 준비 데이터로 계속 실행할 수 있다.
이 절차로 다시 준비하려면 [SC117 원본](https://huggingface.co/SC117/Qwen4-35B-A3B-abliterated-GSQ-RCO-GGUF/tree/a2172b7ef252d1e0a0b533fe8dfb5d57c03cbc6f)을 위 경로와 해시로 복원한다. 병합본을 원본으로 사용하면 안 된다.

[공식 카탈로그](https://github.com/Niko1221/Strata/blob/v0.2.32/terminal/strata_control/qwen4_family.py)의
SC117 본체와 내장 blk.40 MTP를 사용한다. llama.cpp의 Multilingual Fix v3.1은 output.weight만
수정한다. --lora 기본 강도 1.0과 alpha/rank = 37/37을 적용한다. Q6_K를 FP32로 풀어
B @ A를 더한 뒤 Q8_0으로 저장하고 --native-head-gguf로 전달한다. 런타임 LoRA와 반올림
차이가 생기고 출력층에 약 116 MiB가 추가된다. 웹 UI는 /v1/models에서 모델명을 가져온다.

활성 사용권이 있을 때는 VM의 현재 release 루트에서 운영자가 다음 순서로 교체한다.
준비가 끝나기 전에는 활성 설정을 바꾸지 않는다. 같은 SC117 모델을 이미 사용 중이면
해당 준비 디렉터리를 다시 쓰지 말고 서비스를 중지한 뒤 일반 prepare 절차를 따른다.

```bash
sudo flock -n /run/gnuvil-strata-prepare.lock docker compose -f services/strata/prepare.yaml run --rm --no-deps -T prepare --stage
sudo python3 -B scripts/strata.py activate --lease "${LEASE_ID:?current Strata lease}"
curl -fsS http://127.0.0.1:8092/health
```

activate는 GPU 잠금 안에서 준비 상태, 사용권, 종료까지 600초 초과, 요청 없음, 동일 컨테이너와
이미지를 확인한다. 기존 설정은 /srv/ai-data/state/strata/strata-qwen4.previous.json에 보존한다.
롤백할 때는 사용권 반환과 서비스 중지를 확인하고 이 파일을 strata-qwen4.json으로 복원한 뒤 다시 신청한다.
기존 ISTA 본체와 준비 데이터는 그대로 유지한다.

Engram은 제작자를 확인할 수 없는 독립 파일이다. 카탈로그의 GSQ 기본 Q8_0 및
Unsloth IQ4_NL 샤드 해시와 다르다. 단순 파일명 검색에 의존하지 않고 setup의
--gguf-file 처리 함수 own_file_map으로 shard1과 shard2 역할을 지정한다.
세 해시가 모두 맞아야 준비한다. 한자 혼입 감소 정도는 별도 출력 평가가 필요하다.

prepare는 네트워크와 GPU 없이 /srv/ai-data/state/strata를 /data로 연결한다.
prepared/<본체 SHA>/에 trunk, pack/native_experts.txt, pack/tokenizer,
expert-profile-40x256.bin, mtp-rt-blk40을 둔다. 설정은 setup.write_setup_config가
/data/strata-qwen4.json에 생성한다. [preset.json](preset.json)은 생성 입력이다.
[prepare.py](prepare.py)는 고정 릴리스의 내부 Python 인터페이스를 사용하므로 업그레이드할 때 함께 검토한다.

## 실행 조건

384K 프리셋은 VM의 MemAvailable이 42 GiB 이상일 때 시작한다. 컨테이너에 같은 availability.json을 읽기 전용으로 마운트한다. 메모리가 부족해도 신청과 예약은 가능하다. VM 할당량을 늘린 뒤 재부팅하면
tmpfiles가 /run/gnuvil-strata를 만든다. 기존 GPU 사용권과 실행 중인 작업은 유지한다.
시작할 때 cgroup 여유도 확인한다. RAM 여유가 생겨도 자동으로 기동하지 않는다.
포털은 GPU 신청과 종료를 관리하며 컨테이너 게이트웨이는 호스트 루프백(`127.0.0.1:8092`)에만 바인딩한다.
외부 및 동아리 내부망 API 클라이언트는 모두 포털의 개인 API 키 인증 경로(`https://ai.gnuvil.org/api/strata/v1`,
Anthropic 호환은 `https://ai.gnuvil.org/api/strata`)를 통해 접속하며, 포털과 컨트롤러가 발급된 개인 API 키(`gnv_…`),
실시간 동아리 회원 자격, 현재 Strata 사용권의 공개 범위(비공개·동아리원 공개·특정 계정 공개)를 검증한 뒤 내부 게이트웨이로 중계한다.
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
python -u serve/server.py --engine strata --config /data/strata-qwen4.json --host 127.0.0.1 --port 8080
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
Strata 사용권의 공개 범위와 실행 중인 컨테이너를 확인한다. 모델 제어, 서버 설정과 전체 요청 기록은
공유하지 않는다. 채팅은 기존 strata:8092 게이트웨이를 거쳐 스트리밍한다.

VM 운영자는 /etc/gnuvil-ai/portal.env에 STRATA_PORTAL_KEY=/etc/gnuvil-ai/strata/api-key를
지정하고 portal을 빌드한 뒤 portal과 portal-proxy만 재생성한다. 키 파일은 root:65534,
0440으로 유지하고 교체하면 바인드 마운트를 다시 생성한다. 미설정 시 /dev/null을 연결해
추론을 차단한다. 외부 프록시도 /strata/v1/chat/completions에서 SSE를 허용해야 한다.
VM에서 sudo 권한으로 docker compose --env-file /etc/gnuvil-ai/portal.env --profile portal-access
config -q를 실행해 설정을 검증하고, 로그인한 사용권 소유자가 /strata/health에서 loaded 값을 확인한다.

## 메모리와 추후 검증

- [엔진 옵션](https://github.com/Niko1221/Strata/blob/v0.2.32/engine/src/program/generate.cpp)은
  --max-context 393216, parallel 1, --kv int8, --kv-resident 20480으로 설정한다.
  학습 문맥 262144를 넘겨 사용하므로 --rope-scaling yarn --rope-scale 1.5를 추가한다.
  [V100의 384K 동시 요청 실측](../../docs/qwen4-long-context-benchmark.md)을 참고한다.
  각 QSA 레이어에서 최소 20480개 셀을 VRAM에 유지하고 전체 KV를 pinned RAM에 둔다.
  [layer.cpp](https://github.com/Niko1221/Strata/blob/v0.2.32/engine/src/core/layer.cpp)의
  K8V4와 Q4_0 경로도 호스트 풀에 기록한다. K8V4의 스트리밍 속도 저하 사례가 있어 INT8부터 확인한다.
- --expert-cache auto는 가용 VRAM에 맞춘다. --resident-experts는 CPU 쪽 복사본과
  페이지 고정을 요청하므로 제외했다. --no-prefill-borrow는 프롬프트 버퍼가 Expert 슬롯을
  빌리지 않도록 하고 --no-kv-grow는 KV 동적 확장을 끈다. 이 조합은 VRAM 여유를 줄일 수 있다.
  40 × 256 = 10,240개 전체 상주 여부는 INFO의 expert_slots와 experts, 적중률,
  CPU 연산 비율로 판단한다. 단일 16 GiB V100에서 MTP를 포함한 전체 상주는 보장되지 않는다.
- --ple-io ram, --prefill 2048, --vram-reserve-mib 512, --conversation-cache-mib 2048.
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

## GPU 이미지 입력

공식 Strata 소스의 비전 인코더를 AVX 및 CUDA 12.9 SM70으로 빌드한다. 기존 Qwen4 BF16 프로젝터를 `/input/qwen-vision.gguf`에 읽기 전용으로 연결한다. 인코더는 첫 요청 시 GPU에 로드되고 유휴 시 전문가 캐시에 VRAM을 돌려준다. 384K·1슬롯과 INT8 KV 스트리밍은 유지한다. API 이미지는 base64 data URL로 보내며 로컬 경로와 외부 URL은 허용하지 않는다.
