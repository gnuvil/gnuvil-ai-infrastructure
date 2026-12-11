# Studio · bitda 분리 구현 설계

`docs/service-separation.md`(계획)의 실행 버전이다. 두 GPU 서비스의 소스를 별도 레포로 옮기고, 이 레포는 연결부만 남기는 것을 **실제로 어떻게 수행하는지** 파일·라인 단위와 검증 단계까지 구체화한다.

범위: 저장소 변경과 정적 검증. VM 접속·실제 Playbook 적용·이미지 빌드는 운영자 승인 영역이다(AGENTS.md).

## 1. 목표 상태

| 레포 | 보유 | 비고 |
|---|---|---|
| `gnuvil-ai-infra`(이 레포) | Compose include, GPU 정책, portal 등록, Ansible 호스트 구성, 게이트웨이 라우팅, 컨트롤러/업데이트 스크립트, 공유 `identity.py`, 연결부 테스트 | 서비스 **소스**는 포함하지 않음 |
| `gnuvil-studio`(신규) | `app/backend`, `app/frontend`, `app/workflows`, Dockerfile, `pyproject.toml`/`uv.lock`, `setup-data.sh`, 서비스용 compose 조각, 서비스 테스트 | 이미지 빌드·태깅은 이 레포 CI |
| `gnuvil-bitda`(신규) | `app`, `pipeline`, `setup`, `setup-data.sh`, Dockerfile, 서비스용 compose 조각, 서비스 테스트 | 동상 |

연결부의 정의: "서비스가 VM에서 어떻게 떠하고, GPU 사용권·라우팅·정체성 검증·업데이트에 어떻게 엮이는가". 서비스 로직은 연결부에 속하지 않는다.

## 2. 현재 결합 지점 인벤토리

서비스 디렉터리 **바깥**에서 studio/bitda를 참조하는 모든 곳. 분리가 실제로 만져야 할 대상이다.

| 파일:라인 | 결합 내용 | 분리 후 처리 |
|---|---|---|
| `compose.yaml:8-9` | `${GNUVIL_GPU_SERVICE_ROOT:-./services}/studio·bitda/compose.yaml` include | 유지(서브모듈) 또는 경로 재지정(외부 체크아웃) |
| `configs/gpu-policy.yaml:8,10` | studio를 comfyui의 `companions`·`companion_probe_sockets`로 등록 | **유지**(연결부). 이름만 참조, 경로 무관 |
| `configs/gpu-policy.yaml:15-19` | bitda 서비스 등록(ready_url, probe_socket) | **유지** |
| `configs/portal.yaml:20-26,34-40` | portal 서비스 카드, url, `gpu_service` 매핑 | **유지** |
| `ansible/.../tasks/main.yaml:115,117` | studio·bitda 정체성 토큰 초기화 | **유지**(호스트 자격증명은 연결부) |
| `ansible/.../tasks/main.yaml:218,220` | `/run/gnuvil-studio·bitda` 디렉터리 | **유지** |
| `ansible/.../tasks/main.yaml:228,230` | tmpfiles.d 런 디렉터리 | **유지** |
| `ansible/.../member-gateway-builtin.conf.j2:5,7,13,15` | `ai-studio→127.0.0.1:8190`, `bitda→127.0.0.1:8195` 라우팅 | **유지**(포트 불변) |
| `scripts/platform_builtin_gpu.py:16,33,35` | 내장 GPU 이름·`studio→comfyui` 그룹 매핑 | **유지**(이름 참조) |
| `scripts/platform_gpu_queue.py:60,197` | 공유 가능 내장 키 집합에 bitda | **유지** |
| `scripts/validate.py:31,33` | `services/bitda/app·pipeline`, `services/studio/app/backend/app` Python 경로 검증 | **수정**: 서브모듈 경로 또는 제외 |
| `scripts/platform_update.py:190-195,276` | `GNUVIL_GPU_SERVICE_ROOT` 주입·검증(디렉터리 이름 `services` 강제) | 경로 전략에 따라 조정(§4.1) |
| `services/comfyui/compose.yaml:34` | studio `setup-data.sh`가 만드는 폴더를 마운트(주석) | 주석만 갱신 |
| `tests/test_bitda_service.py`, `test_studio_*.py` 외 12개 | 서비스 동작·정체성·라이프사이클 테스트 | 서비스 레포로 **이동**; 연결부 테스트는 유지 |
| `README.md`, `docs/user-activity.md` | 서비스 설명 | 문서 갱신 |

서비스 **안**에서 바깥을 참조하는 곳(이동이 깨뜨리는 부분):

| 파일 | 결합 | 처리 |
|---|---|---|
| `services/studio/compose.yaml:44`, `services/bitda/compose.yaml:27` | `../../scripts/identity.py` → `/opt/gnuvil-shared/identity.py` 바인드 | 공유 모듈 해석 방식 결정(§4.2) |
| `services/studio/compose.yaml:13-14` | `COMFYUI_HOST: comfyui` — 같은 Compose 프로젝트의 서비스 이름 reachable | **같은 프로젝트로 include 유지**하면 그대로 동작(§4.3) |
| `services/studio/compose.yaml:37-38` | comfyui outputs·loras 호스트 경로 마운트 | 호스트 경로라 무관 |
| `services/studio/compose.yaml:40-43` | 자기 레포 파일 라이브 바인드(main.py 등) | 이동 후 자기 레포 기준 경로로 유지 |
| `services/bitda/compose.yaml:40-51` | `/srv/ai-data/bitda` 데이터 볼륨 | 호스트 경로라 무관 |

## 3. 전환 전략: 서브모듈 vs 외부 체크아웃

두 가지 실행 방식이 있다. **권장은 (A) 서브모듈**이다.

### (A) 서브모듈 — 권장

`services/studio`, `services/bitda`를 각 서비스 레포의 **SHA 고정 서브모듈**로 둔다.

- `GNUVIL_GPU_SERVICE_ROOT` 기본값 `./services`가 그대로 유지되고, `platform_update.py:193`의 "디렉터리 이름이 `services`" 검사를 **건드릴 필요가 없다**.
- 루트 `compose.yaml:8-9`의 include가 **한 글자도 바뀌지 않는다**.
- AGENTS.md의 "애플리케이션 소스는 검증한 커밋 SHA로 고정"에 정확히 부합.
- 인프라 레포는 포인터(서브모듈 SHA)만 트래킹 → "연결부만 남긴다"와 일치. `git clone` 시 `--recurse-submodules`로만 소스가 채워진다.
- 비용: 서브모듈 운영 마찰(`git submodule update --init --remote`, CI에서 `--recurse-submodules`). `platform_update.py:236`이 `--no-recurse-submodules`로 fetch하므로 **업데이트는 서브모듈을 자동 갱신하지 않는다** → 운영자가 명시적으로 bump.

### (B) 완전 외부 체크아웃

두 레포를 이 레포 checkout **바깥**에 별도 경로로 클론.

- `GNUVIL_GPU_SERVICE_ROOT`를 외부 루트로 재지정해야 하나, `platform_update.py:193`이 이름 `services`를 강제하므로 **경로를 `/…/services`로 짓거나 검사 완화**가 필요하다. 루트 compose include도 `GNUVIL_STUDIO_ROOT`/`GNUVIL_BITDA_ROOT` 같은 새 변수로 갈라야 한다.
- 인프라 레포에서 서비스 흔적 완전 제거. 단, 업데이트·검증 로직 수정 범위가 크다.
- "소스가 이 레포에 전혀 없음"을 가장 강하게 만족.

**판단**: 운영 마찰과 업데이트 경로 안정성에서 (A)가 우세. (B)는 서비스 레포를 철저히 분리하고 싶고 `platform_update` 검증을 조정할 의향이 있을 때 선택. 아래 §5·§6은 (A) 기준이고, (B) 차이만 §4.1·§8에 표기한다.

## 4. 핵심 설계 결정

### 4.1 `GNUVIL_GPU_SERVICE_ROOT`와 경로

`platform_update.py:190-195`는 `GNUVIL_GPU_SERVICE_ROOT`를 **절대 경로 + 이름 `services` + 심링크 없음**으로 강제한다.

- **(A) 서브모듈**: 기본값 `./services` 그대로. VM의 배포 체크아웃이 `/opt/gnuvil-ai`(또는 `/srv` 아래)이고 그 안 `services/`가 루트. 이름 검사 통과, 수정 불필요.
- **(B) 외부 체크아웃**: 루트를 `/opt/gnuvil-services/services`로 짓거나, `platform_update.py:193`의 이름 검사를 환경별로 조정. 루트 include를 `GNUVIL_STUDIO_ROOT`/`GNUVIL_BITDA_ROOT`로 분리. **이 경우는 업데이트 로직 회귀 위험이 있어 (A)를 권장하는 이유 중 하나.**

### 4.2 공유 `identity.py`

세 GPU 서비스(comfyui·studio·bitda)가 `../../scripts/identity.py`를 `/opt/gnuvil-shared/identity.py`로 마운트한다. 이 모듈은 **인프라 레포 소유**다. studio/bitda가 떠나도 정체성 검증 로직은 단일 소스로 유지해야 한다(중복·드리프트 방지).

선택지:

1. **환경 변수 바인드(권장)**: 서비스 compose의 바인드를 `${GNUVIL_SHARED_PY:-...}/identity.py` 형태로 바꾸고, Ansible/컨트롤러가 절대 경로를 주입. 호스트의 인프라 checkout `scripts/identity.py`를 가리킨다. 서비스 레포는 경로를 모르고 변수만 받는다.
   - studio/bitda compose에서 `../../scripts/identity.py` → `${GNUVIL_SHARED_PY}/identity.py:ro`.
   - comfyui는 레포 안에 그대로 있으므로 `../../scripts/identity.py` 유지 가능(또는 통일).
2. **공유 패키지화**: `identity.py`를 작은 Python 패키지(예: `gnuvil-shared`)로 만들어 각 레포가 `uv` 의존성으로 pin. 드리프트는 없으나 버전 관리 비용 추가.
3. **벤더 카피**: 각 레포에 복사. 가장 단순하나 **비권장** — AGENTS.md 재현성 원칙과 어긋나고 검증 로직이 조용히 갈라진다.

권장: (1). VAR는 `gnuvil-ai-controller.service.j2`·`gnuvil-ai-update.service.j2`에 `GNUVIL_GPU_SERVICE_ROOT`와 나란히 추가한다.

### 4.3 Studio ↔ ComfyUI 동일 프로젝트 의존

studio는 `COMFYUI_HOST: comfyui`로 **같은 Compose 프로젝트의 서비스 이름**에 의존하고, gpu-policy에서 comfyui의 `companion`으로 함께 떠한다.

- **(A) 서브모듈**에서는 studio가 여전히 같은 루트 `compose.yaml`에 `include`되므로 **같은 프로젝트**다. `comfyui` 이름 해석, companion 시작/종료, 레이스 모두 그대로 동작. **추가 작업 없음.**
- **(B) 외부 체크아웃**에서도 루트 `compose.yaml`에 include만 유지하면 같은 프로젝트다. 단, 서비스 레포가 독립 `docker compose` 프로젝트를 만들면 이름 해석이 깨지므로 **반드시 인프라 프로젝트에 include**해야 한다.
- 결론: 어느 쪽이든 studio는 **독립 프로젝트로 분리하지 않고**, 인프라 Compose 프로젝트의 구성원으로 남긴다. "분리"는 소스 레포 분리이지 런타임 프로젝트 분리가 아니다.

### 4.4 이미지 빌드·고정

현재 `pull_policy: never` + `build: context: .`로 VM에서 로컬 빌드한다(`gpu-switch.py build`, Makefile `build`). 태그는 `gnuvil-ai/studio:96301e2`, `gnuvil-ai/bitda:0.1.2`.

- **과도기**: 서비스 레포(서브모듈/클론) checkout에서 `make build SERVICE=studio`로 로컬 빌드. 기존 경로와 동일.
- **목표**: 서비스 레포 CI가 이미지를 빌드·태그·푸시하고, 인프라 레포는 **다이제스트 pin**. AGENTS.md "이미지는 버전 태그와 다이제스트로 고정"에 부합. `platform_update.py`가 `GNUVIL_GPU_SERVICE_ROOT`를 업데이트에 쓰므로 이미지 pin 경로와 잘 맞는다.
- 서비스 레포 CI는 `sm_70`(V100)·표준 amd64(AVX, x86-64-v2)를 확인해야 한다(AGENTS.md). `TORCH_CUDA_ARCH_LIST=7.0`은 `bitda/app/worker.py:138`에 이미 있다.

### 4.5 데이터 볼륨

`/srv/ai-data/{studio,bitda,...}`는 호스트 경로다. 레포 분리에도 **불변**. 다만 누가 만드는지가 달라진다:

- `bitda/setup-data.sh`(현재 레포 내)가 `/srv/ai-data/bitda`의 env·모델·가중치를 구축한다. 이동 후 **bitda 레포의 스크립트**가 같은 호스트 경로를 채운다. 인프라 Ansible은 런 디렉터리·정체성 토큰·`/srv/ai-data` 스켈레톤/소유권만 담당.
- `studio/setup-data.sh`도 studio 레포로 이동. comfyui가 마운트하는 loras 폴더 등 호스트 경로의 생성 주체가 된다.
- **원칙**: 영구 데이터는 계속 `/srv/ai-data`, 컨테이너는 필요한 디렉터리만 마운트(AGENTS.md).

## 5. 파일 이동 매핑 (예시: (A) 서브모듈)

이동 = `git mv`가 아니라 **새 레포에 커밋 + 인프라에서는 서브모듈 포인터**. 히스토리 보존이 필요하면 `git filter-repo`로 하위 디렉터리를 분리.

| 인프라 현재 경로 | 이동 대상(새 레포) |
|---|---|
| `services/studio/app/backend/` | `gnuvil-studio/backend/` |
| `services/studio/app/frontend/` | `gnuvil-studio/frontend/` |
| `services/studio/app/workflows/` | `gnuvil-studio/workflows/` |
| `services/studio/Dockerfile`, `.dockerignore` | `gnuvil-studio/Dockerfile` 등 |
| `services/studio/pyproject.toml`, `uv.lock` | `gnuvil-studio/` |
| `services/studio/setup-data.sh`, `fetch-qwen-image.sh` | `gnuvil-studio/` |
| `services/studio/compose.yaml` | ** 쪼갬**: 서비스 정의는 studio 레포, 호스트 바인드는 인프라 include가 제공(§4.2) |
| `services/studio/README.md` | `gnuvil-studio/README.md` |
| `services/bitda/app/`, `pipeline/`, `setup/` | `gnuvil-bitda/` |
| `services/bitda/Dockerfile`, `setup-data.sh`, `README.md` | `gnuvil-bitda/` |
| `services/bitda/compose.yaml` | ** 쪼갬**(동상) |
| `tests/test_bitda_service.py`, `test_studio_*.py` 외 서비스 테스트 | 각 서비스 레포 `tests/` |
| `services/studio`, `services/bitda` 디렉터리 | 인프라에서는 **서브모듈 포인터**로 대체 |

compose 분할 예시(studio):
- **studio 레포** `compose.yaml`: `image`, `build`, `profiles`, `user`, `environment`(앱 변수), `ports`, `healthcheck`, 보안 옵션.
- **인프라**가 호스트 바인드(정체성 토큰, `/run/gnuvil-studio`, `/srv/ai-data/*`, 공유 `identity.py`)를 제공. Compose `include`는 서비스 정의를 그대로 합치므로, 호스트 바인드는 **서비스 레포 compose에 남기고 경로를 환경 변수로** 두는 것이 가장 단순(§4.2 (1)).

## 6. 인프라 레포 수정 목록

(아래는 (A) 서브모듈 기준. (B)는 §4.1의 경로 조정 추가.)

1. **서브모듈 등록**: `git submodule add <studio-repo-url> services/studio`, `<bitda-repo-url> services/bitda`. `.gitmodules` 생성, 각 SHA pin. `services/studio`·`services/bitda`의 기존 트래킹 파일을 제거하고 포인터로 대체.
2. **`compose.yaml`**: 변경 불필요(include 유지). 단, 서브모듈 미초기화 시 include가 실패하므로 `make bootstrap`에 `git submodule update --init` 추가.
3. **`scripts/validate.py:31,33`**: `services/bitda/app·pipeline`, `services/studio/app/backend/app` 경로를 **서브모듈 존재 조건부**로 바꾸거나, 서비스 레포 자체 검증에 맡기고 제외. `yaml_paths`의 `services` rglob은 서브모듈 내 YAML도 집어넣으므로 의도 확인 필요.
4. **`scripts/platform_update.py`**: (A)면 그대로. `--no-recurse-submodules` fetch(:236)는 의도대로 — 서브모듈은 운영자 명시 bump.
5. **Ansible**(`roles/portal`):
   - 정체성 토큰·런 디렉터리·tmpfiles는 **이름 참조라 그대로 유지**.
   - 신규: 배포 체크아웃에 서브모듈 초기화(부트스트랩/업데이트 스크립트에서 `git submodule update --init --recursive`).
   - `GNUVIL_SHARED_PY` 환경 변수를 `gnuvil-ai-controller.service.j2`·`gnuvil-ai-update.service.j2`에 `GNUVIL_GPU_SERVICE_ROOT`와 나란히 추가(§4.2).
6. **게이트웨이·portal·gpu-policy·내장 GPU 스크립트**: **변경 불필요**(이름·포트 참조).
7. **테스트**: 서비스 테스트 이동 후, 잔여 연결부 테스트가 통과하는지 확인. `test_platform_update.py`·`test_gpu_reservations.py` 등은 서브모듈 경로를 참조할 수 있으므로 점검.
8. **문서**: `README.md`, `docs/architecture.md`, `docs/user-activity.md`, `docs/service-separation.md`를 분리 상태에 맞게 갱신.

## 7. 서비스 레포 수정 목록

각 서비스 레포에서:

1. ** 디렉터리 재배치**: `app/`(또는 `backend`/`frontend`)·`pipeline`·`setup`·`workflows`·Dockerfile·의존성 파일을 레포 루트 구조로 정리.
2. **compose.yaml 분할**: 서비스 정의만 남기고, 호스트 바인드 경로를 환경 변수로 외부화:
   - `../../scripts/identity.py` → `${GNUVIL_SHARED_PY}/identity.py:ro`.
   - `/etc/gnuvil-ai/*-identity-token`, `/run/gnuvil-*`, `/srv/ai-data/*`는 호스트 절대 경로라 그대로 유지(호스트가 소유).
   - studio의 `../../scripts/identity.py` 외 라이브 바인드(`./app/backend/app/main.py` 등)는 자기 레포 기준 경로로 갱신.
3. **의존성 고정**: `uv.lock` 유지, `uv sync --locked`. 이미지 태그/다이제스트를 레포 CI가 생성.
4. **서비스 테스트 이동**: `tests/test_bitda_service.py`, `test_studio_*.py` 등을 레포의 `tests/`로. 레포 자체 `make test`/검증 추가.
5. **README· 호스트 전제 문서화**: 필요한 볼륨·토큰·런 디렉터리·`GNUVIL_SHARED_PY`·GPU 프로파일을 명시.
6. **CI**: amd64(AVX)·`sm_70` 빌드 확인, 이미지 태그·푸시, (목표) 다이제스트 출력.

## 8. 실행 순서(단계별)·검증

각 단계는 **저장소 변경 + 정적 검증**까지가 기본 범위. VM 적용은 운영자 승인 후.

**S0. 새 레포 준비**
- `gnuvil-studio`, `gnuvil-bitda` 생성. 히스토리 보존 시 `git filter-repo --subdirectory-filter services/studio` 등으로 분리, 아니면 신규 커밋.
- 검증: 레포 클론, 파일 무결성, 라이선스·시크릿 없음(자격 증명·`.env` 금지).

**S1. 서비스 레포에 코드 이식**
- §7의 재배치·compose 분할·테스트 이동.
- 검증: 레포에서 `python -m compileall`/자체 테스트, compose 문법. `sm_70`·amd64 빌드 가능성.

**S2. 인프라에서 서브모듈화 ((A))**
- 기존 `services/studio·bitda` 제거 후 `git submodule add`로 SHA pin.
- 검증: `git submodule status`, `make validate`(YAML·Python 구문), 서브모듈 내 compose가 루트 include로 읽히는지 `docker compose --profile '*' config`.

**S3. 연결부 스크립트·Ansible 조정**
- §6의 3·5번(`validate.py` 경로, `GNUVIL_SHARED_PY` 주입, 서브모듈 초기화).
- 검증: `make validate`, `ansible-playbook --syntax-check`, `--check --diff`(VM 미접근 상태에서도 lint/구문).

**S4. (게이트웨이) 경로·환경 정리**
- `GNUVIL_SHARED_PY`를 컨트롤러·업데이트 유닛에 추가, 서비스 compose의 바인드를 VAR 기반자로.
- 검증: `grep`으로 남아있는 `../../scripts/identity.py` 참조 0건(서비스 레포 기준), VAR 기본값 처리.

**S5. VM 배치·실행(운영자 승인)**
- 배포 체크아웃에서 `git submodule update --init --recursive`, `make build SERVICE=studio`·`bitda`(과도기 로컬 빌드).
- `make switch`/게이트웨이로 GPU 사용권 확인, healthcheck, 큐·lease·라우팅 동작.
- 검증: `/api/health`, 게이트웨이 라우팅(`ai-studio.gnuvil.org`, `bitda.gnuvil.org`), studio가 comfyui와 함께 시작/종료, bitda 단일 작업 직렬화.

**S6. 이미지 pin 전환(목표)**
- 서비스 레포 CI가 이미지를 빌드·푸시, 인프라가 다이제스트 pin. 로컬 빌드 deprecated.
- 검증: `pull_policy`·다이제스트 확인, V100 `sm_70` 런타임 동작.

**(B) 외부 체크아웃 시 추가**: S2에서 서브모듈 대신 외부 클론, `GNUVIL_GPU_SERVICE_ROOT`/include 재지정, `platform_update.py:193` 이름 검사 조정. S5의 배치 경로가 달라짐.

## 9. 롤백

- **(A) 서브모듈**: 인프라 레포를 이전 SHA로 되돌리면 `services/studio·bitda`가 다시 트래킹 파일로 복귀. 서브모듈 포인터만 제거하면 된다. 데이터 볼륨·호스트 경로는 불변이라 VM 상태 영향 없음.
- **compose·스크립트**: 각 수정은 단일 커밋/PR로 분리해 `git revert` 가능.
- **이미지**: 과도기 로컬 빌드는 이전과 동일; 다이제스트 pin 전환만 롤백하면 로컬 빌드로 복귀.
- **원칙**: 서비스 소스 제거(S2)는 **마지막**에 수행하고, 그 전까지 구 경로·이미지로 동작 가능하게 둔다.

## 10. 검증 체크리스트

- [ ] 새 레포에 시크릿·`.env`·모델·출력물 없음.
- [ ] 서비스 레포 자체 테스트 PASS, compose 문법 OK.
- [ ] `make validate` PASS(YAML·Python 구문, portal/lease 정책).
- [ ] `ansible-playbook --syntax-check`·`--check --diff` 통과(VM 미적용 상태).
- [ ] 남아있는 `../../scripts/identity.py` 상대 바인드 0건, `GNUVIL_SHARED_PY`로 대체.
- [ ] 루트 `compose.yaml` include가 서브모듈/외부 경로에서 정상 해석(`docker compose config`).
- [ ] studio가 comfyui와 같은 프로젝트·동시 시작/종료(gpu-policy companion).
- [ ] 게이트웨이 라우팅·포트(8190/8195) 불변, healthcheck OK.
- [ ] `sm_70`·표준 amd64(AVX) 이미지 확인, `TORCH_CUDA_ARCH_LIST=7.0`.
- [ ] 롤백 경로(이전 SHA revert) 문서화.

## 미결정(운영자 판단)

1. **(A) 서브모듈 vs (B) 완전 외부 체크아웃** — 권장 (A).
2. **공유 `identity.py`**: 환경 변수 바인드(권장) vs 패키지화 vs 벤더 카피.
3. **히스토리 보존**: `git filter-repo` 분리 vs 신규 이식.
4. **이미지 pin 시점**: 과도기 로컬 빌드 유지 기간 vs 즉시 CI 다이제스트.