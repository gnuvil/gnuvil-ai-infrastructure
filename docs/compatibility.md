# 하드웨어 및 버전 호환성

대상은 Ivy Bridge Xeon E5-2680 v2 두 개와 Tesla V100 PCIe 16GB 한 개를 탑재한 Lenovo System x3500 M4다. VM에는 표준 amd64 Server ISO를 사용하고 AVX가 노출되는지 확인한다. Ubuntu의 `amd64v3` 변형에는 AVX2가 필요하다. 자체 빌드는 AVX2·AVX-512 없이 실행되는 CPU 코드를 생성해야 한다. 컨테이너에서도 미리 빌드한 Python Wheel과 시스템 라이브러리가 x86-64-v3를 요구할 수 있다. [Ubuntu CPU 아키텍처](https://ubuntu.com/architecture)

V100은 Compute Capability 7.0의 Volta GPU다. NVIDIA의 지원 표에 따르면 Volta를 지원하는 마지막 컴파일 도구 계열은 CUDA 12.x이고, 마지막 드라이버 계열은 R580이다. CUDA 12.9 Update 1의 Linux 동반 드라이버 버전은 575.57.08이다. R580 독점 모듈과 CUDA 12.9.1을 이 근거로 선정했다. V100은 네이티브 BF16·FP8 경로를 지원하지 않으므로 서비스 추가 시 FP16·FP32 및 메모리 요구량을 검토한다. [NVIDIA 아키텍처 매트릭스](https://docs.nvidia.com/datacenter/tesla/drivers/latest/cuda-toolkit-driver-and-architecture-matrix.html) · [CUDA 12.9.1 릴리스 노트](https://docs.nvidia.com/cuda/archive/12.9.1/cuda-toolkit-release-notes/index.html)

| 구성 요소 | 선택한 버전 | 근거 |
| --- | --- | --- |
| 게스트 OS | Ubuntu Server 26.04 LTS 표준 amd64 | Ubuntu Resolute 커널과 패키지 사용 |
| Ansible | `ansible-core 2.20.11`, `ansible.posix 2.2.2` | Ubuntu의 기본 Python 3.14 지원, 컬렉션은 `ansible-core >= 2.16` 지원 |
| NVIDIA 드라이버 | `nvidia-driver-580-server`, `nvidia-dkms-580-server` | Resolute `restricted`의 R580 독점 패키지. `580.178.04-0ubuntu0.26.04.1` 가용성 확인, 기본은 보안 패치가 제공되는 R580 브랜치 |
| Docker Engine 및 CLI | `29.10.0` | Docker 공식 Resolute amd64 APT 인덱스 |
| containerd · Buildx · Compose | `2.4.2-4` · `0.39.0` · `5.7.2` | 동일 APT 인덱스. Compose의 `include`와 `gpus` 사용 |
| NVIDIA Container Toolkit | `1.20.2-1` | NVIDIA의 Ubuntu 26.04 amd64 지원 표와 stable 목록에서 확인 |
| CUDA 이미지 | `12.9.1-devel-ubuntu24.04`, `12.9.1-base-ubuntu24.04` | NVIDIA Docker Hub의 linux/amd64 manifest digest 고정 |

[Ansible 지원 표](https://docs.ansible.com/projects/ansible/latest/reference_appendices/release_and_maintenance.html) · [ansible.posix 컬렉션](https://docs.ansible.com/projects/ansible/14/collections/ansible/posix/index.html) · [Ubuntu NVIDIA 서버 드라이버](https://packages.ubuntu.com/resolute-updates/all/libs/) · [Docker APT 인덱스](https://download.docker.com/linux/ubuntu/dists/resolute/pool/stable/amd64/) · [Compose GPU 설정](https://docs.docker.com/reference/compose-file/services/#gpus) · [Toolkit 지원 플랫폼](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/1.20.2/supported-platforms.html) · [NVIDIA CUDA 이미지](https://hub.docker.com/r/nvidia/cuda/tags)

검증 컨테이너는 Ubuntu 24.04 기반 CUDA 12.9.1 이미지를 사용하며, GPU 드라이버는 Ubuntu 26.04 게스트에서 로드한다. 컨테이너 빌드는 `nvcc`로 `sm_70` 기계어를 생성하고 호스트 코드는 `-march=ivybridge -mno-avx2 -mno-avx512f`로 빌드한다. 컨테이너에서 GPU 장치 1개와 Compute Capability를 확인한 뒤 정수 덧셈 커널을 실행한다. GPU 결과를 호스트로 복사하고 42가 아니면 실패한다. [NVIDIA CUDA 12.9.1 컴파일러 문서](https://docs.nvidia.com/cuda/archive/12.9.1/cuda-compiler-driver-nvcc/index.html)

패키지 가용성과 이미지 다이제스트는 공급자 메타데이터에서 확인했다. Compose 모델은 개발 머신에 있던 Compose v2.38.1-desktop.1에서 해석했다. Ubuntu 26.04의 실제 게스트 커널에서 R580 독점 DKMS 모듈 로딩, Compose 5.7.2 동작, 이미지 빌드 및 GPU 커널 실행을 확인해야 한다.

Ubuntu 커널·일반 패키지·R580 보안 패치와 bootstrap의 Python 전이 의존성은 현재 저장소의 가용 버전을 사용한다. 패키지 저장소는 변경될 수 있다. 정확한 Ubuntu 드라이버 패치 버전이 필요한 배포에서는 `nvidia_driver_apt_version`을 지정하고 커널과 패키지 가용성도 함께 기록한다. 오래된 패키지를 계속 재현해야 하면 내부 APT 스냅샷 또는 검증된 패키지 묶음을 보관한다. 서명키가 바뀌었을 때는 원본 키와 새 SHA-256을 확인하여 저장소와 함께 갱신한다.

PyTorch, ComfyUI, Whisper와 기타 AI 앱은 추가 시 해당 Wheel과 CUDA 확장의 `sm_70` 포함 여부, CPU ISA 및 실 GPU에서의 메모리 요구량을 각각 검증한다. 현재 앱 버전 기준선은 없다.

## Gnuvil AI Lab 포털 기준선 (2026-11-26)

Python `3.12-slim-bookworm`과 uv `0.10.9`의 공개 manifest 다이제스트를 Dockerfile에 고정했다. Python manifest는 Docker Hub 태그 API, uv manifest는 GHCR에서 확인했다. 이미지 레이어를 다운로드하거나 대상 VM에서 실행하지 않았다. FastAPI `0.165.0`, Uvicorn `0.54.0`, Jinja2 `3.1.6`, PyYAML `6.0.4` 및 전이 의존성은 PyPI 메타데이터로 확인하고 `uv.lock`에 버전·배포물 해시를 고정했다. 로컬 테스트는 CPython 3.12.12에서 실행했다. HTMX `2.0.8`은 공식 GitHub 릴리스 파일을 자체 호스팅하며 SHA-256은 `22283ef68cb7545914f0a88a1bdedc7256a703d1d580c1d255217d0a50d31313`이다.

포털에는 GPU 및 CUDA 의존성이 없다. Ivy Bridge에서 Python 이미지와 Pydantic 등의 전이 Wheel이 실제로 실행되는지, Ubuntu 26.04에서 systemd 소켓 권한과 Compose bind mount가 동작하는지는 운영자 검증이 필요하다. 실제 VM·GPU 검증 완료로 간주하지 않는다. [uv Docker 가이드](https://docs.astral.sh/uv/guides/integration/docker/) · [FastAPI 템플릿](https://fastapi.tiangolo.com/advanced/templates/) · [HTMX 문서](https://htmx.org/docs/)

2026-11-26 실제 VM 배포에서는 동일 다이제스트의 Python 3.12.16 이미지와 잠금 의존성을 Ivy Bridge 게스트에서 빌드·실행했고 포털·인증 Proxy 상태 확인을 통과했다. nginx stable-alpine 다이제스트는 `8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3`로 고정했다. GPU 전환·추론·VM 재부팅은 이번 포털 배포 검증에서 실행하지 않았다. [배포 기록](portal-deployment.md)

## llama.cpp 기준선 (2026-11-26)

llama.cpp 소스 `255582687b8dd211fdbc582e43ab842491554e94`과 CUDA 12.9.1 devel 이미지 다이제스트를 빌드 입력으로 고정했다. 빌드 설정은 AVX2·AVX-512·FMA·BMI2를 끄고 AVX와 F16C, CUDA `sm_70`을 선택한다. 이미지 내 APT 패키지와 CUDA 라이브러리의 실제 CPU 요구사항, 생성된 바이너리의 ISA, CUDA 코드와 모델의 GPU 오프로딩은 대상 VM에서 별도 검증해야 한다. 이미지 빌드, 모델 로딩, 추론 및 메모리 사용량은 아직 검증하지 않았다. [llama.cpp 빌드 설정](https://github.com/ggml-org/llama.cpp/blob/master/docs/build.md) · [ggml CPU 옵션](https://github.com/ggml-org/llama.cpp/blob/master/ggml/CMakeLists.txt)

llama.cpp 라우터는 같은 고정 커밋에 저장소의 `router-safety.py`를 적용해 모델 자동 축출과 강제 종료를 제거하고 로딩 중 언로드를 거부한다. 패치 대상 문자열은 해당 커밋의 소스와 일치함을 확인했다. 모델 수는 1개로 제한하며 새 모델 로드 전 운영자가 기존 작업과 언로드를 확인한다. 이 패치 및 라우터 동작은 실제 VM에서 아직 검증하지 않았다.

내장 웹 UI는 해당 커밋을 가리키는 상위 태그 `b9180`의 배포 파일과 저장소에 고정한 SHA-256을 사용한다. UI 파일 수급과 체크섬은 빌드 시 검증하며 실제 이미지 빌드와 웹 UI 동작은 VM에서 별도 검증해야 한다.

## llama.cpp 업데이트 후보 (2026-12-05)

작업 시점 upstream master `0a069810e605f3d5486bfea489164dba46647614`를 새 이미지 `gnuvil-ai/llamacpp:0a06981-cu129-ui3`에 고정한다. CUDA 12.9.1 다이제스트, SM70, AVX/F16C 활성화, AVX2·AVX-512·FMA·BMI2 비활성화를 유지한다. 라우터 안전 패치를 스케줄러·모니터로 분리된 새 구조에 맞춰 재작성했다. 패치 대상 문자열은 해당 upstream 소스와 대조했으나 실제 프로세스·동시성 검증은 필요하다.

Web UI 직접 빌드(`ui2`)는 대상 VM에서 SIGILL(132)로 실패했다. 고정 소스의 Vite 8.3.6은 Rolldown 1.2.18을 사용하며, BMI2/AVX2 미지원 CPU에서 알려진 SIGILL과 일치한다(정확한 실패 명령어는 디스어셈블리로 확인하지 않았다). `ui3`는 공식 `b13004` 릴리스의 정적 UI 아카이브를 SHA-256 `9220957100e08cf232b522584c19c02dd552574ed1cad8c6cff1b0526cb4822b`로 검증하여 임베드한다. 릴리스 커밋 `a105b19`와 `0a06981` 사이에는 `src/models/qwen4exp.cpp`만 변경되었다. Node/npm을 VM에서 실행하지 않으며 새 이미지의 실제 빌드 및 UI 동작은 아직 확인하지 않았다.

Qwen4 Lazy Loading, 동적 Expert Cache 및 128K 프리셋은 후보 설정이다. 최신 이미지 CUDA 빌드, 실제 VRAM/RAM 사용량, 기존 모델과 Qwen4 추론, 인증 브라우저 UI, MTP·Vision, GPU 서비스 전환은 미검증이다. 이전 이미지와 설정을 보존한다.

## llama.cpp upstream 라우터 (2026-12-09)

`gnuvil-ai/llamacpp:b13098-cu129-upstream1`은 사전 릴리스 `b13098`의 전체 커밋 `7b9a6d7ec0d29416186e768d3e8c3800f7f06821`을 사용한다. 같은 릴리스의 UI 아카이브를 GitHub 자산 메타데이터의 SHA-256으로 검증했다. CUDA 12.9.1 이미지 다이제스트, `sm_70`, AVX/F16C 활성화와 AVX2·AVX-512·FMA·BMI2 비활성화를 유지한다. 라우터 C++ 패치를 제거해 모델 대기·축출·언로드·종료는 upstream 동작을 따른다. Compose의 `--models-max 1`, 읽기 전용 모델 마운트, 서비스 프록시의 모델 다운로드·삭제 차단, 포털의 drain 절차를 유지한다. 새 이미지의 VM 빌드, 모델 전환과 추론 시 VRAM 사용량은 운영 검증이 필요하다. [upstream 릴리스](https://github.com/ggml-org/llama.cpp/releases/tag/b13098)

## Live2D Studio 기준선 (2026-12-11)

빌드 단계 이미지 `node:24-bookworm-slim`의 manifest 다이제스트 `115c0283a4266dd3efe6c0cd3841738842d8fd66fb8b4fd2eebbaee2ff7d27b8`(linux/amd64 설정의 `NODE_VERSION=24.24.0`)를 Docker Hub 레지스트리 API로 확인해 고정했다. 실행 이미지는 portal-proxy와 같은 nginx stable-alpine `8eb04fe3…`이다. 앱 소스는 포크 커밋 `0e39ff8dfb6cbd2b573742d3edd8df8ecb5da83f`이고 npm 의존성은 그 커밋의 `package-lock.json`으로 고정된다. 같은 커밋을 Windows의 Node 24.22.3에서 `npm run build`로 빌드하고 결과물을 정적 서버로 띄워 동작을 확인했다. 대상 VM에서의 이미지 빌드·실행과 Ivy Bridge에서 빌드 도구(esbuild, Rollup, Lightning CSS 네이티브 바이너리)가 도는지는 운영자 검증이 필요하다. 런타임은 정적 파일만 제공하므로 CPU 확장 의존성이 없다.

## Strata v0.2.32 · 2026-12-16 VM 빌드 기록

[배포 절차 및 보류한 검증](../services/strata/README.md). 공식 5b5df5c206da229f3b68069034b8f85d7eff482b,
Engine 0.1.81, Control 0.1.82. Ubuntu 26.04.1 게스트에서 CUDA 12.9.1 컨테이너 이미지
gnuvil-ai/strata:0.2.32-cu129-sm70 빌드를 완료했다.
당시 로컬 이미지 ID는 sha256:c0e973553a88e286a08d69d326d2e446926672129971705813a1a2c19b042e13이다.
처음 -j3으로 만든 49개를 재사용해 -j18로 완료했다. 동시 nvcc는 6개로 제한했다.
cuobjdump의 sm_70 ELF 검사와 readelf의 libcudart.so.12, libcublas.so.12,
libcublasLt.so.12 의존성을 확인했다. 최종 빌드 로그는 /var/log/gnuvil-strata-build-18.log에 있다.

GPU 장치 요청 없이 network_mode none, 두 GGUF 읽기 전용으로 준비를 마쳤다.
생성물은 약 17 GiB다. trunk 15,051,128,128 B, profile 81,944 B, tokenizer 어휘 248,320개,
MTP experts.bin 452,984,832 B 및 dense.bin 67,713,024 B를 확인했다.
준비 도구는 호환 변환 321개 중 241개에 반올림을 보고했다. Expert와 PLE 바이트는 유지했다.
로그는 /var/log/gnuvil-strata-prepare.log에 있다. 생성 JSON의 arch 필드 qwen4exp_q4_lite는
Control의 family 식별값이다. exe는 통합 /opt/Strata/terminal/engine-cuda12/strata다.
준비 중 VM 전체 swap 사용량 2.3 GiB가 관측됐다. 추론 시 필요한 RAM은 아직 측정하지 않았다.
메모리 증설 전이므로 Strata 실행, SIGILL, GPU 적재, API, 종료, 성능, 품질은 검증하지 않았다.

## 로컬 테스트 환경 기준선 (2026-12-26)

단위 테스트 의존성은 `tests/pyproject.toml`과 `tests/uv.lock`으로 잠금 관리한다(`make test-env`).
포털 런타임 5개(`fastapi==0.165.0`, `uvicorn==0.54.0`, `jinja2==3.1.6`, `pyyaml==6.0.4`, `httpx==0.28.1`)는 `services/portal/pyproject.toml`과 일치시키고,
스튜디오 런타임 3개(`aiohttp==3.14.5`, `pillow==13.0.0`, `python-multipart==0.0.34`)는 `services/studio/uv.lock` 버전과 일치시켰다.
`cryptography==51.0.1`은 호스트 스크립트(`scripts/discord_interactions.py`) 검증용이며, AI VM에서는 Ansible `base` Role이 Ubuntu 패키지 `python3-cryptography`로 설치한다.
로컬 기본 실행 인터프리터는 포털 컨테이너(`python:3.12-slim-bookworm`)와 같은 CPython 3.12 계열(`make test-env` 기본 `TEST_PYTHON_VERSION=3.12`, `requires-python = ">=3.12,<3.15"`)이다.
테스트는 대역 서버만 사용하며 GPU·Docker·운영 VM에 접근하지 않는다.

### llama.cpp API 전용 이미지

`gnuvil-ai/llamacpp:b13098-cu129-api1`은 위 b13098과 같은 소스와 CPU·CUDA 설정을 사용한다.
공식 UI 아카이브 다운로드와 임베딩을 제거하고 `--no-ui`로 실행한다. 배포 전 VM에서 이미지를
빌드하고 기존 프리셋의 목록 조회, 모델 전환, SSE, 유휴 상태와 정상 반환을 검증한다.
