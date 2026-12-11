# 서비스 분리 계획: Image AI Studio · 빚다(bitda)

이 문서는 `services/studio`와 `services/bitda`를 **아예 별도 레포로 분리**하고, 인프라 레포에는 **연결부만 남기는** 경우의 이동 경로를 정리한다. 현재 저장소 구조(`b6111b7`) 기준의 조사 결과이며, 실제 실행 전 운영자 승인이 필요하다.

## 0. 목표

- 앱 소스는 각 서비스 전용 레포로 이동하고, 인프라 레포는 플랫폼 연결(정책·게이트웨이·신원·드레인·포털)만 유지한다.
- 배포는 여전히 단일 Compose 프로젝트 `gnuvil-ai`로 유지한다(서비스 이름 DNS 보존). 소스 관리만 분리한다.
- 이미지/소스는 버전 태그·다이제스트·커밋 SHA로 고정한다(`latest` 금지, AGENTS.md 원칙).

## 1. 목표 레이아웃

### 인프라 레포에 남는 연결부

| 영역 | 경로 | 역할 |
| --- | --- | --- |
| 정책 | `configs/gpu-policy.yaml`, `configs/portal.yaml`, `configs/platform-policy.yaml` | 서비스 등록·포털 카드·builtin 등록 |
| Compose | 루트 `compose.yaml` | `GNUVIL_GPU_SERVICE_ROOT`로 외부 서비스 루트를 include |
| 플랫폼 런타임 | `scripts/` | `identity.py`, `service_runtime.py`(드레인 컨트롤러), `gpu-switch.py`, `platform_builtin_gpu.py`, `platform_gpu_queue.py`, `member_gpu_lifecycle.py`, `service_config.py`, `platform_update.py`, `portal-access.py` |
| Ansible | `ansible/` | VM 프로비저닝, portal role, 게이트웨이 템플릿, identity 토큰 provision, 컨트롤러/업데이트 서비스 템플릿 |
| 계약 테스트 | `tests/` | 플랫폼 계약(아래 §4) |
| 문서 | `docs/` | lifecycle-contract, architecture, portal, platform, 호환성 |
| 잔여 서비스 | `services/comfyui`, `llamacpp`, `portal`, `gpu-smoke`, `member-gateway` | 분리 대상 아님 |

### `gnuvil-studio` 레포로 이동

- `services/studio/app/` 전체(백엔드 FastAPI + React 프론트엔드)
- `services/studio/app/workflows/` (ComfyUI 워크플로우 JSON 9개)
- `services/studio/Dockerfile`, `.dockerignore`
- `services/studio/pyproject.toml`, `uv.lock`
- `services/studio/compose.yaml`
- `services/studio/setup-data.sh`, `fetch-qwen-image.sh`
- `services/studio/README.md`
- `tests/test_studio_identity.py`, `tests/test_studio_lifecycle.py`, `tests/test_studio_cfg_rescale.py`

### `gnuvil-bitda` 레포로 이동

- `services/bitda/app/` (server.py, worker.py, store.py, static/)
- `services/bitda/pipeline/` (단계 스크립트)
- `services/bitda/setup/` (env 빌드·가중치 다운로드·패치)
- `services/bitda/setup-data.sh`
- `services/bitda/Dockerfile`
- `services/bitda/compose.yaml`
- `services/bitda/README.md`
- `tests/test_bitda_service.py`

## 2. 재연결 메커니즘 (결정 항목)

### 2.1 서비스 루트 배치

루트 `compose.yaml:6-9`의 네 GPU 서비스 include가 이미 `${GNUVIL_GPU_SERVICE_ROOT:-./services}`에 의존하고, Ansible 컨트롤러·업데이트 템플릿(`gnuvil-ai-controller.service.j2:16`, `gnuvil-ai-update.service.j2:11`)과 `scripts/platform_update.py:190-195,276`가 이 변수를 주입한다. 즉 **서비스 소스가 레포 밖에 있는 배치 이미 지원된다.**

권장: VM에서 두 레포를 `GNUVIL_GPU_SERVICE_ROOT` 아래 `studio/`, `bitda/`로 체크아웃(예: `/opt/gnuvil-services/studio`). Git 서브모듈(SHA 고정) 또는 운영 클론 스크립트. `docs/architecture.md`가 "서비스를 별도 디렉터리에 두고"라고 명시한 방식과 일치.

### 2.2 Compose 프로젝트 유지 원칙 (네트워킹)

`COMFYUI_HOST: comfyui`(`services/studio/compose.yaml:13`)는 같은 Compose 프로젝트의 서비스 이름에 의존한다. **소스 분리는 프로젝트 분리가 아니다.** 두 서비스 Compose가 같은 루트 프로젝트에 include되면 서비스 이름 DNS가 그대로 유지되므로 네트워킹 변경이 없다.

원칙: **배포는 단일 프로젝트 `gnuvil-ai`, 소스만 분리.** 향후 별도 프로젝트로 분리 배포하게 되면 이 전제가 깨지므로 그땐 외부 네트워크 추가 또는 `GNUVIL_GPU_PROXY_BIND` 경유로 재설계해야 한다.

### 2.3 `identity.py` 공유

두 서비스는 인프라 레포의 `scripts/identity.py`를 `/opt/gnuvil-shared/identity.py`로 readOnly 마운트해 쓴다(`studio/compose.yaml:44`, `bitda/compose.yaml:27`). **인프라 레포가 계속 이 파일을 제공하고 마운트**하는 현행 방식이 단일 진실 공급원을 유지하므로 마찰이 가장 낮다.

대안: 신원 모듈을 공개 모듈/서브모듈로 추출해 양쪽이 버전 고정. 신원 검증 로직이라 한쪽만 갱신되면 양쪽 동작이 갈라질 수 있으므로, 어느 쪽을 빼든 이 결정이 먼저다.

### 2.4 빌드/버전 고정

두 모델 중 선택:

- **(a) checkout 빌드**: 서비스 레포를 루트 아래 체크아웃한 뒤 `make build SERVICE=studio`로 빌드. 변경 최소.
- **(b) 이미지 pin**: 서비스 레포 CI에서 이미지를 빌드·태그·푸시하고, 인프라 레포는 digest를 pin. AGENTS.md의 "이미지는 버전 태그와 다이제스트로 고정"에 부합. `platform_update.py`가 이미 `GNUVIL_GPU_SERVICE_ROOT`를 업데이트에 쓰므로 (b)가 업데이트 경로와 잘 맞다.

호환성 행렬(어떤 이미지/SHA가 어떤 게이트웨이·플랫폼 버전과 짝인지)을 `docs/compatibility.md`에 기록 — AGENTS.md가 이미 요구.

## 3. 이동 체크리스트 (파일별)

### `gnuvil-studio`
- [ ] `services/studio/app/` (백엔드 + 프론트엔드 전체)
- [ ] `services/studio/app/workflows/*.json` (9개)
- [ ] `services/studio/Dockerfile`, `.dockerignore`
- [ ] `services/studio/pyproject.toml`, `uv.lock`
- [ ] `services/studio/compose.yaml`
- [ ] `services/studio/setup-data.sh`, `fetch-qwen-image.sh`
- [ ] `services/studio/README.md`
- [ ] `tests/test_studio_identity.py`, `test_studio_lifecycle.py`, `test_studio_cfg_rescale.py`
- [ ] 업스트림(Local Image AI Studio `96301e2` 스냅숏) 관계를 README/커밋 메시지에 보존. 커밋 해시 표기(`b4af1f2 (96301e2)` 등) 이력 유지 여부 결정.

### `gnuvil-bitda`
- [ ] `services/bitda/app/` (server.py, worker.py, store.py, static/)
- [ ] `services/bitda/pipeline/*.py`
- [ ] `services/bitda/setup/` (env 빌드 스크립트, download_models.py, 패치)
- [ ] `services/bitda/setup-data.sh`
- [ ] `services/bitda/Dockerfile`
- [ ] `services/bitda/compose.yaml`
- [ ] `services/bitda/README.md`
- [ ] `tests/test_bitda_service.py`

### 이력 보존 (선택)
- [ ] 두 서비스의 커밋 이력을 살리려면 `git filter-repo` 또는 `git subtree split`으로 `services/studio`, `services/bitda` 하위 이력을 추출. 생략하면 새 레포는 스냅숏 커밋 하나로 시작.

## 4. 인프라 레포에서 건드릴 지점

- [ ] **루트 `compose.yaml:8-9`** — include를 외부 서비스 루트로 재지정(`GNUVIL_GPU_SERVICE_ROOT` 활용). `services/studio`, `services/bitda` 디렉터리 삭제.
- [ ] **`scripts/validate.py:31,33`** — `services/bitda/app`, `services/bitda/pipeline`, `services/studio/app/backend/app` 경로 검사를 외부 루트 기준으로 조정하거나 제거.
- [ ] **`scripts/gpu-switch.py:25`** — 빌드/switch가 단일 프로젝트 전제. 모델 (a)면 build 컨텍스트 경로만, 모델 (b)면 이미지 pull/pin 방식으로 변경. `validate_compose`의 profile/restart 검사(`gpu-switch.py:87-95`)는 서비스 정의가 루트에 남아 있는 한 유지.
- [ ] **`scripts/platform_builtin_gpu.py:16,33,35`**, **`scripts/platform_gpu_queue.py:60,197`** — builtin 이름·그룹 매핑(`studio`→`comfyui` 그룹)은 그대로 유지. 이미지 출처만 변경.
- [ ] **`configs/gpu-policy.yaml:8-19`**, **`configs/portal.yaml:20-40`** — 등록·카드는 그대로(플랫폼 측).
- [ ] **`ansible/roles/portal/`** — 토큰·사용자·run 디렉터리·게이트웨이 vhost provision은 그대로.
- [ ] **테스트 분리** — 앱 import 테스트 4개는 서비스 레포로 이동. 아래 계약 테스트는 인프라 레포에 유지:
  - `test_portal.py`, `test_builtin_gpu_access.py`, `test_lease_check_hardening.py`, `test_admin_takedown.py`, `test_gpu_reservations.py`, `test_member_gpu_lifecycle.py`, `test_lifecycle_hold.py`, `test_platform_*.py`, `test_platform_state.py`, `test_platform_update.py`, `test_discord_messages.py`
  - 이들은 "studio"/"bitda"를 builtin id로 참조하므로 서비스 등록 스텁이 필요.
- [ ] **`README.md:64`**, **`docs/platform-expansion.md:147,177`**, **`docs/user-activity.md:3-9`** — 링크·언급 경로를 새 레포/새 루트로 갱신.
- [ ] **`docs/compatibility.md`** — 이미지/SHA ↔ 게이트웨이·플랫폼 버전 호환성 행렬 추가.

## 5. 단계별 실행 순서

1. **새 레포 생성** — `gnuvil-studio`, `gnuvil-bitda`. 각 서비스 디렉터리를 초기 커밋으로 push(이력 보존 시 `git filter-repo`/`subtree split`).
2. **서비스 레포 자체 검증** — 각 레포에서 앱 테스트(이동된 4개)와 빌드 Dockerfile 검증.
3. **인프라 레포에서 삭제·조정** — `services/studio`, `services/bitda` 제거, `compose.yaml`·`validate.py`·문서 링크 조정, 계약 테스트 스텁 유지.
4. **VM 배치** — 두 레포를 `GNUVIL_GPU_SERVICE_ROOT` 아래 체크아웃(서브모듈 또는 클론). `make validate`·`make test`로 연결부 검증.
5. **빌드 모델 적용** — (a) checkout 빌드 또는 (b) 이미지 pin. `make build SERVICE=...` 경로 확인.
6. **운영 배포** — GPU 사용권 하에 `make switch`/컨테이너 기동. 실제 VM 검증은 운영자 요청 후(AGENTS.md).

## 6. 검증

- `make validate` — YAML·스크립트·Compose 문법, 정책·포털 등록 검사(`scripts/validate.py`).
- `make test` — 플랫폼 계약 테스트(서비스 앱 테스트 제외).
- 서비스 레포별 앱 테스트 4개 실행.
- VM에서: ComfyUI·Studio 동반 기동, `COMFYUI_HOST: comfyui` DNS 유지, bitda 드레인 계약, 신원 토큰 전달 확인. **실제 VM 검증은 운영자 승인 후.**

## 7. 리스크와 주의

- **네트워킹 전제**: 소스 분리가 프로젝트 분이가 아님을 명시. 별도 프로젝트 배포 시 `COMFYUI_HOST: comfyui`가 깨진다.
- **identity.py 단일 공급원**: 어느 쪽을 빼든 신원 모듈의 단일 진실 공급원을 먼저 확정.
- **테스트 이원화**: `make test`가 앱 테스트 없이 돌아간다. 서비스 레포 CI에 앱 테스트 실행을 별도 추가해야 커버리지 공백이 없다.
- **버전 고착**: 두 레포 간 release cadence와 호환성 행렬 추적 부담. `compatibility.md`로 상시 기록.
- **스냅숏 lineage**: Studio는 업스트림 스냅숏이라 갱신 cadence가 따로 논다. 새 레포에서 업스트림 추적 방식을 정해야 한다.

## 8. 미결정 (운영자 결정 필요)

- 빌드 모델: (a) checkout 빌드 vs (b) 이미지 digest pin.
- `identity.py`: 현행 마운트 유지 vs 공개 모듈 추출.
- 서비스 레포 배치: 서브모듈(SHA 고정) vs 운영 클론 스크립트.
- 커밋 이력 보존: `filter-repo`/`subtree split` vs 스냅숏 단일 커밋.
- Studio 업스트림 추적: 포크 유지 vs 스냅숏 고정.