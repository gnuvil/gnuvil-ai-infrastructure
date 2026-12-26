# Lifecycle 종료 준비 계약

이 계약은 기존 서비스의 수동 전환과 장래의 GPU 사용권 만료 처리를 구분한다. 소켓은 호스트 컨트롤러만 접근할 수 있어야 한다. 상태 응답은 `ready`, `busy`, `drained`를 불리언으로 제공한다. `drained`는 신규 작업 접수가 실제로 차단되었음을 뜻하며 GPU 메모리 반환이나 컨테이너 종료를 뜻하지 않는다.

- `GET /state`: 현재 상태를 조회한다.
- `POST /drain`, 본문 `{}`: 기존 수동 전환 방식이다. 기존 작업이 없을 때만 접수를 차단하고, 작업 중이면 차단하지 않는다. 기존 다중 서비스 전환에서 실패하면 이미 요청한 서비스에 `resume`을 시도한다.
- `POST /drain`, 본문 `{"hold": true}`: 사용권 만료를 위한 방식이다. 작업이 실행·대기 중이어도 신규 접수를 먼저 차단하고, 기존 작업은 정상 완료하도록 둔다. 바쁜 동안 `busy: true, drained: true`를 반환할 수 있다. 완료 후에도 명시적인 `resume` 또는 서비스 종료까지 접수 차단을 유지한다. 상태 확인이 실패해도 접수를 임의로 다시 열지 않는다.
- `POST /resume`: 접수를 다시 허용한다. 운영 정책과 실제 작업 상태를 확인한 제어 경로에서만 호출해야 한다.

내장 GPU 서비스(`comfyui` 및 동반 `studio`, `llamacpp`, `strata`, `polystrata`, `bitda`)와 회원 GPU 웹 워크로드 어댑터가 위 lifecycle 소켓 계약을 구현한다(`configs/gpu-policy.yaml` 참조). 각 어댑터의 `activity` 응답은 선택적으로 실제 GPU 작업 접수 건수(`work_count`)와 마지막 실제 작업 종료 후 경과 초(`work_idle_seconds`)를 함께 제공해, 단순 페이지 접속·상태 조회·자동 새로고침을 제외하고 컨트롤러 폴링 사이에 끝난 짧은 추론·생성·모델 전환도 실제 사용으로 기록한다. 미사용·유휴 자동 반환이 활성화된 경우에는 비보유 `POST /drain`(`{}`)으로 작업이 없을 때만 원자적으로 접수를 닫은 뒤 기존 graceful 종료와 `gpu_idle` 검증으로 이어진다. ComfyUI의 `min_idle_seconds`와 `hold`는 함께 사용할 수 없다. llama.cpp는 연속 유휴 시간 검증을 지원하지 않는다. `scripts/service_runtime.py`의 `hold_drain_services`는 모든 대상 어댑터가 차단을 확인할 때까지 상태를 검사하고, 처리 중이거나 어댑터가 차단을 확인하지 못하면 종료를 승인하지 않는다. 일부 서비스에서 확인에 실패해도 앞서 차단한 서비스를 자동 재개하지 않는다.

이 계약은 사용권 스케줄러와 호스트 제어 CLI에 이미 연결되어 있다.

- `scripts/platform_scheduler.py`의 `tick`은 `runtime.exclusive()`로 `scripts/gpu-switch.py`와 같은 호스트 GPU 잠금(`/run/gnuvil-ai-gpu.lock`)을 잡아 한 번에 하나의 전이만 처리한다.
- 사용권이 만료되거나 조기 반환되면 `scripts/platform_builtin_gpu.py`(동반 컨테이너 프로브 우선)와 `scripts/platform_gpu_runtime.py`가 `hold_drain_services`로 신규 접수를 차단한 채 기존 작업 종료를 기다리며, 상태를 확인할 수 없으면 `recovery_required`로 전환한다. 종료 후에는 `gpu_idle`로 GPU 프로세스와 VRAM 회수를 확인한 뒤에만 사용권을 끝낸다.
- `scripts/gpu-switch.py`의 수동 전환·자동 종료(`drain_services`)와 비강제 관리자 내리기(`takedown_workload`의 `hold_drain_services`)도 같은 잠금 아래에서 동작한다. 전환 CLI는 비차단 잠금(`LOCK_NB`)과 `refuse_lease_conflict`로 진행 중인 사용권과의 충돌을 거부하며(복구 대기 사용권 정리용 `off` 제외), 관리자 내리기는 잠금을 최대 60초 대기한다.

남은 경계와 주의사항은 다음과 같다.

- 잠금은 전환·종료 시점의 상호 배제일 뿐 상시 감시가 아니며, GPU 독점은 실행 중 컨테이너와 `gpu_idle` 확인에 의존한다. 상태 DB 파일이 없는 호스트에서는 `refuse_lease_conflict`가 충돌 검사를 건너뛴다.
- 서비스 컨테이너를 재시작하면 어댑터의 차단 상태는 복구되지 않으며, 재시작·재바인딩 경로는 차단이 풀린 상태(`drained: false`)를 전제로 한다.
- 사용자별 직접 접속·WebSocket 접근 권한은 이 계약과 별도로 강제해야 한다.

## 검증 범위

개발 머신에서 일반 사용자 권한으로 `make test-env`를 실행해 `tests/pyproject.toml`과 `tests/uv.lock`의 테스트 의존성을 `tests/.venv`에 설치한 뒤 `make validate`와 `make test`를 실행한다(로컬 루프백·Unix 소켓 바인딩 권한 필요). 테스트는 대역 서버와 주입 가능한 런타임 명령을 사용하며 GPU, Docker 및 운영 VM에 접근하지 않는다. 실제 서비스와 이미지에서 계약을 시험하고 GPU 프로세스와 VRAM 회수를 확인하는 일은 운영자가 배포를 명시적으로 요청한 후 수행한다.
