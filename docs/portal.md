# Gnuvil AI Lab 운영 및 인수인계

동아리원이 브라우저에서 GPU 사용 시간을 예약하고, 자기 차례에 AI 웹 화면에 접속하는 공통 진입점이다. 서비스를 직접 시작·종료·전환하는 버튼은 없으며 GPU 서비스는 사용권 스케줄러만 시작한다. 자체 회원가입, 사용자 DB, 관리자 웹 화면은 없다. 개별 AI 서비스의 인증과 사용자 데이터 격리는 별도다.

포털에서 GPU 진단, ComfyUI, llama.cpp와 [동아리방 난방](../services/gpu-heater/README.md) 등을 예약할 수 있다. ComfyUI와 llama.cpp는 Health Check 또는 `ready_url`로 준비 상태를 확인하고, 전용 Unix 소켓으로 작업 상태와 안전한 종료 가능 여부를 확인한다.

실제 VM의 LAN TLS 배포는 [배포 기록](portal-deployment.md)을 따른다. `portal_lan_enabled=true`, `portal_lan_address`로 선택적으로 활성화한다.

## 구조와 수정 위치

```text
인증된 Reverse Proxy → FastAPI/Jinja2/HTMX 포털 (CPU, UID 10001)
                    → /run/gnuvil-ai/controller.sock
                    → 호스트 Controller → 기존 GPU 제어 함수 → Docker Compose
CLI ────────────────────────────────────┘
```

| 수정할 내용 | 파일 |
| --- | --- |
| 이름, 서비스 설명·주소·아이콘 | `configs/portal.yaml` |
| GPU 독점 정책, 수명 주기, 대기 시간 | `configs/gpu-policy.yaml` |
| CLI와 웹이 공유하는 잠금·실행·종료 | `scripts/gpu-switch.py` |
| Health Check 해석, 안전한 종료 프로토콜 | `scripts/service_runtime.py` |
| YAML 검증·서비스 연결 규칙 | `scripts/service_config.py` |
| 제한된 호스트 API와 자원 수집 | `scripts/service-controller.py` |
| 화면·웹 요청·Controller 연결 | `services/portal/app.py`, `templates/`, `static/` |
| Controller 실행 계정·권한·systemd | `ansible/roles/portal/` |

메시지 브로커는 사용하지 않는다. 화면의 CSS와 아이콘만 개발 PC에서 빌드해 결과물을 커밋하며(`services/portal/ui/README.md`), 서버에는 Node가 필요 없다. 동적 서비스와 GPU 사용권 상태는 별도의 SQLite DB에 보관한다. Controller에는 한 개의 제어 worker와 주기적 상태 수집 thread가 있다. 제어 요청은 접수 후 반환하며 대기열을 쌓지 않는다. 같은 진행 중 요청은 중복 접수하지 않고 다른 요청은 재시도를 안내한다. CLI와 Controller는 `/run/gnuvil-ai-gpu.lock`의 비차단 파일 잠금을 공유한다.

브라우저는 3초마다 HTML 일부를 갱신한다. 웹은 2초 캐시를 공유하고 Controller는 별도 thread에서 약 2초 간격으로 호스트 상태를 수집한다. 느린 Docker·GPU 명령은 상태 API를 막지 않는다. 10초 넘게 갱신되지 않은 호스트 표본은 `unknown`과 빈 수치로 바뀐다. 서버 현황에는 Controller의 실제 수집 시각을 KST로 표시하고, 표본이 오래되면 마지막 수집 시각과 갱신 지연을 함께 표시한다. CPU 사용률은 두 `/proc/stat` 표본의 차이로 계산하므로 첫 조회에는 수치가 없다.

GPU 사용량 기록은 Controller 메모리에 최대 7일 동안 보관하며 재시작 시 초기화된다. 약 2초 간격의 기존 표본을 10초 구간별 최댓값으로 저장하고, 화면에서는 선택한 기간을 최대 360개 구간으로 나누어 각 구간의 최댓값을 표시한다. GPU 조회 실패와 수집 중단으로 기록이 없는 구간은 빈칸이다. 이 그래프는 GPU 사용률의 짧은 표본이므로 그 사이의 작업을 놓칠 수 있으며, 사용률만으로 작업 상태나 안전한 종료 여부를 판단하지 않는다. 화면은 15초마다 갱신하고 시간은 KST로 표시한다.

서비스 목록은 검색과 카테고리 필터를 제공한다. 같은 GPU 그룹을 공유하는 카드의 작업 현황은 GPU 사용량 그래프 위에 한 번 표시한다. 독립된 모델 관리 페이지에서는 공개 Hugging Face 저장소를 조회해 GGUF 파일을 고르고, 다운로드 진행률과 모델 파일 목록, 해당 파일시스템의 사용량·여유 공간을 볼 수 있다. 비공개 및 접근 승인 모델은 지원하지 않는다. 단일 파일 단위로 선택하며, 분할 모델은 필요한 각 파일을 모두 내려받아야 한다. 모델의 라이선스와 메모리 요구량은 사용자가 확인한다.

Controller는 모델 데이터 경로의 별도 마운트를 확인하고 Hugging Face의 고정 커밋과 LFS SHA-256, 파일 크기를 검증한다. 다운로드 중인 파일은 숨겨진 임시 파일이며 검증 후에만 정식 모델 이름으로 등록한다. 기존 파일은 덮어쓰지 않으며 1 GiB 이상의 여유 공간을 남긴다. 다운로드 완료 후 llama.cpp를 다시 시작해야 새 모델을 검색한다. 삭제는 화면의 확인 후 수행하며, 공유 GPU 잠금을 획득하고 llama.cpp 컨테이너가 실행 중이지 않은 경우에만 허용한다. 다른 모델 다운로드 중에도 이미 등록된 파일을 삭제할 수 있다. 중단된 다운로드의 임시 파일은 운영자가 확인해 정리한다. 포털 사용자는 모델 삭제 및 저장 공간을 소비하는 다운로드를 요청할 수 있으므로 포털 접근 권한을 신뢰해야 한다.

모델 관리에는 Controller systemd unit의 `ReadWritePaths`에 모델 디렉터리를 추가하는 구성이 필요하다. **실제 AI VM에서 운영자 권한**으로 데이터 마운트와 디렉터리 소유권을 확인한 뒤 포털 Role의 변경을 적용해야 한다. Unit을 재시작하면 GPU 사용량 기록은 초기화된다. 저장소 테스트의 모의 다운로드 결과는 실제 네트워크·파일시스템 검증을 대신하지 않는다.

## 개발 머신에서 정적 검증

실행 위치는 저장소 루트, 일반 사용자 권한이다. 소규모 Python 패키지 외에 모델·컨테이너 이미지는 받지 않는다.

```bash
uv sync --project services/portal --locked
make validate test PYTHON=services/portal/.venv/bin/python
```

`make validate`는 YAML 중복 키, Python·Shell 문법, 서비스 연결, Compose 모델·기본 Profile·포털 권한을 검사한다. Docker CLI의 Compose 플러그인은 필요하지만 데몬·GPU는 필요 없다. 도구가 없으면 해당 검사는 `SKIP`으로 표시된다. Ansible이 있으면 기존 syntax check와 선택적 lint도 실행한다. 단위 테스트는 호스트 명령과 Controller를 대체하여 실행하므로 실제 VM 동작 검증을 대신하지 않는다.

## 배포 전 준비

아래 명령은 **AI VM의 운영자가 검토 후 실행할 절차**다. 이번 개발 작업에서는 수행하지 않는다.

1. `/opt/gnuvil-ai`에 검토한 저장소 revision을 배치한다. 프로젝트와 상위 경로, `scripts/`, `configs/`, `services/`, Compose·환경 파일은 root 소유이고 group/world 쓰기 권한이 없어야 한다. 링크로 다른 사용자 소유 파일을 가리키지 않는다. `/srv/ai-data`의 서비스 데이터 권한은 기존 정책으로 별도 관리한다.
2. 기존 인증·Reverse Proxy의 위치와 접근 범위를 결정한다. 초기 구성은 **호스트의 인증된 Reverse Proxy**를 전제로 한다. 포털 포트는 `127.0.0.1:8080`에만 연결된다. Proxy를 컨테이너나 다른 서버에 둘 경우 네트워크·방화벽을 별도로 검토해야 한다.
3. `configs/portal.yaml`의 `public_origin`을 실제 HTTPS origin으로, `allowed_hosts`를 실제 호스트명으로 설정한다. origin에는 경로나 마지막 `/`를 넣지 않는다. 포털은 도메인 루트(`/`) 배포를 기준으로 한다.
4. 기존 부트스트랩·OS·스토리지 준비를 마친 뒤 다음 명령을 실행한다.

```bash
cd /opt/gnuvil-ai
make validate
sudo make plan
sudo make configure
```

`portal` Role은 전용 UID/GID 10001, root 실행 Controller, 소켓 디렉터리, GPU 잠금 파일, systemd unit을 관리한다. 전용 계정은 Docker 그룹에 들어가지 않는다. 소켓 디렉터리는 tmpfiles로 부팅 시 준비하며 systemd 종료·재시작 때도 보존하여 포털의 디렉터리 bind mount가 새 소켓을 계속 볼 수 있게 한다. 기존 UID/GID와 충돌하면 먼저 환경에 맞는 배포 계획을 세운다. GID 변경 시 Ansible의 `portal_socket_gid`와 `/etc/gnuvil-ai/portal.env`의 `PORTAL_SOCKET_GID`를 함께 맞춘다. 기존 환경 파일은 비밀을 보존하기 위해 덮어쓰지 않는다.

Controller를 시작하기 전 root 소유권 검사에 실패하면 자동으로 `chown`하지 않고 중단한다. 예를 들어 운영자가 배포할 checkout을 확인한 뒤 `sudo chown -R root:root /opt/gnuvil-ai` 및 쓰기 권한 정리를 수행한다. 개발자 작업 폴더에 이 명령을 적용하지 않는다. 이후 코드·정책·Compose 변경 시 검증 후 `sudo systemctl restart gnuvil-ai-controller`로 새 설정을 읽는다. 웹 설정·애플리케이션 변경 시 포털도 재시작하거나 이미지를 다시 빌드한다.

## 계정 없이 인증된 Proxy 연결

`/etc/gnuvil-ai/portal.env`는 root 전용 `0600` 파일로 생성되고, 초기 토큰은 비어 있다. 이 상태에서는 포털 화면과 제어 API가 모두 403으로 닫힌다. `/healthz`만 최소 생존 상태를 반환한다. GPU·Controller가 고장 나도 포털 자체 생존 검사와 오류 안내는 유지된다.

운영자는 충분한 무작위 토큰을 생성해 `PORTAL_PROXY_TOKEN`에 넣고, **인증을 통과한 요청에만** Proxy가 `X-Portal-Token` 헤더를 덮어써 전달하도록 한다. 32자 미만 토큰은 거부한다. 이 토큰은 사용자의 비밀번호나 API 키가 아닌 Proxy→포털 경로 확인용 비밀이다. 브라우저에 전달하거나 저장소에 기록하지 않는다. 명령줄 인자로 토큰을 넘기지 않는다.

앞단 인증을 사용하고 인증되지 않은 요청이 이 프록시에 직접 도달하지 않도록 네트워크 접근을 제한한다. 아래는 nginx의 **이미 TLS가 설정된 서버 블록 내부**에 넣는 참고 구성이다.

```nginx
location / {
    # Root-only snippet containing: proxy_set_header X-Portal-Token "<same token>";
    include /etc/nginx/snippets/gnuvil-ai-proxy-token.conf;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_pass http://127.0.0.1:8080;
    client_max_body_size 1k;
}
```

앞단 인증에 실패한 요청이 이 Proxy에 도달하지 않아야 한다. 클라이언트가 보낸 `X-Portal-Token`을 그대로 전달하지 않는다. 인증되지 않은 별도 location이 같은 upstream으로 우회하지 않게 한다. 포털은 전달된 사용자 이름을 권한 근거로 사용하지 않고 사용자별 정보를 저장하지 않는다.

변경 요청은 POST이며 정확한 Origin, SameSite 쿠키와 CSRF 토큰을 검증한다. Host 허용 목록(컨테이너 생존 검사에 필요한 `127.0.0.1`은 항상 허용), CSP, 템플릿 escaping을 적용하고 외부 서비스 링크는 HTTP(S)만 허용한다. 기본 localhost origin은 개발용이며 외부 공개 전에 HTTPS로 바꾼다.

```bash
# AI VM, root 권한. 인증·토큰·도메인 설정 이후 실행한다.
cd /opt/gnuvil-ai
sudo make portal-build
sudo make portal-up
sudo make portal-logs
```

기본 Profile에는 CPU 포털만 포함된다. GPU 서비스는 여전히 각자의 명시적 Profile로만 실행되며 자동 재시작하지 않는다. `portal-up`은 `--no-deps --no-build --pull never`로 포털만 시작한다. `portal-down`도 포털만 정지한다. Controller는 제한된 GGUF 모델 검색·다운로드·삭제 기능을 제공하며, GPU 사용권 실행기는 기본 비활성화 상태다.

## 새 GPU 서비스 등록

다음은 미래 서비스용 예시이며 현재 배포된 서비스가 아니다.

1. 기존 방식으로 `services/<name>/compose.yaml`과 고정된 이미지·빌드·의존성을 추가하고 루트 `include`에 연결한다.
2. GPU 컨테이너는 자기 이름의 Profile, `restart: "no"`, `pull_policy: never`를 사용한다. 장기 실행 서비스에는 Health Check를 반드시 정의한다.
3. `configs/gpu-policy.yaml`에 수명 주기와 필요한 동반 CPU 컨테이너를 등록한다.

```yaml
services:
  gpu-smoke: job
  llama-cpp:
    mode: service
    companions: [chat-ui]
    # Only if an adapter implementing the contract below actually exists.
    probe_url: http://127.0.0.1:9101
```

동반 컨테이너도 같은 GPU 그룹의 Profile, `restart: "no"`, 로컬 이미지, Health Check를 사용한다. GPU 장치를 가진 컨테이너는 정책의 GPU 서비스 키와 정확히 일치해야 한다. 그룹끼리 컨테이너를 공유하지 않는다. 한 사용자용 서비스가 이 그룹 전체를 제어한다. CLI는 GPU 그룹의 모든 이미지가 미리 준비되었는지 확인한다. 동반 이미지 빌드도 운영자가 등록 전에 준비해야 한다.

```yaml
# configs/portal.yaml → services 아래
chat:
  name: AI 채팅
  description: 채팅과 코딩을 위한 AI 서비스
  category: 채팅
  icon: message-square
  url: https://chat.example.org
  gpu_service: llama-cpp
```

화면 코드 수정 없이 카드가 생성된다. `icon`은 현재 `chip`, `image`, `message-square`, `audio`를 제공하고 다른 값은 기본 심벌로 표시한다. 접속 UI가 없는 작업은 `url: null`로 둔다. 일회성 작업은 완료까지 잠금을 유지하며 정상 종료와 VRAM 회수를 확인한다. 실행 중에는 웹으로 중단할 수 없다.

## 작업 상태와 안전한 종료 계약

컨테이너 `running`은 준비 완료가 아니다. 그룹 전체 Docker Health Check가 `healthy`이거나, 모두 실행 중이고 등록된 호스트 loopback `ready_url`이 HTTP 200을 반환해야 접속할 수 있다. 명시적으로 unhealthy인 컨테이너는 ready_url로 우회하지 않는다. ready_url은 작업 상태나 종료 안전성을 보장하지 않는다. 등록된 작업 상태 API가 있으면 그 API의 `ready`도 확인한다. GPU 사용률로 작업 유무를 추측하지 않는다.

`probe_socket`은 `/run/gnuvil-<service>/lifecycle.sock`의 전용 Unix 소켓을 사용한다. 기존 `probe_url`은 호스트 loopback HTTP만 허용하며 redirect·외부 Proxy는 사용하지 않는다. 두 설정은 동시에 사용할 수 없다. 각 서비스는 아래 상태·종료 계약을 구현해야 한다.

| API | 필수 동작 |
| --- | --- |
| `GET /state` | 실제 작업 상태를 반환한다. |
| `POST /drain` | 신규 작업을 원자적으로 차단하고 실제 작업 상태를 반환한다. 작업 중이면 종료를 허가하지 않는다. |
| `POST /resume` | 종료 준비가 취소된 경우 신규 작업을 다시 허용한다. |

응답은 `{"ready": true, "busy": false, "drained": true}`처럼 세 필드 모두 실제 boolean이어야 한다. 응답은 최대 4 KiB, 요청 제한 시간은 3초다. `drained: true`를 반환한 뒤 `/resume` 또는 서비스 재시작 전까지 **모든 경로의 새 작업 유입을 계속 차단**해야 한다. 직접 AI UI 접속·대기 중 작업·내부 재시도·백그라운드 실행도 포함된다. 단순한 queue 길이 0 조회로 이 계약을 대신할 수 없다.

작업 상태 조회 실패, busy, drain 불확실, 실행 중 job에서는 종료하지 않는다. 여러 그룹을 종료 준비하다 실패하면 시도한 adapter에 resume을 요청한다. resume까지 실패하면 자동으로 강제 복구하지 않고 운영자가 확인한다. 종료 신호는 검증된 Compose `stop_signal`(SIGTERM 또는 SIGINT)만 보내고, 시간 내 종료하지 않으면 SIGKILL 없이 중단한다. SIGTERM 실패나 종료 제한 시간 초과 후에도 서비스가 drained로 남을 수 있으므로 운영자가 작업·컨테이너 상태를 확인하고 adapter resume 여부를 결정한다.

현재 종료 adapter가 없는 장기 서비스는 Health Check를 통과하면 접속할 수 있지만 웹 종료·전환은 제한된다. 이 제한은 등록만으로 사라지지 않는다. CLI의 `CONFIRM=1`은 운영자가 직접 작업을 비웠다고 확인하는 기존 수동 경로이며 웹에는 노출하지 않는다.

## GPU 작업 로그 실시간 보기

GPU 작업 큐와 작업 이력의 "로그 보기"는 전용 로그 페이지(`/platform/gpu-logs/<사용권 번호>`)로 이동한다. 페이지는 컨테이너의 최근 200줄을 먼저 그리고 `/platform/gpu-logs/<번호>/stream`의 SSE(Server-Sent Events) 스트림으로 새 출력을 약 1.5초 간격으로 이어 받는다. 가장 최근 줄로 자동 스크롤된 채 시작하며, 따라가기가 켜져 있으면 새 줄에 계속 따라간다. 위로 스크롤하면 따라가기가 꺼지고 "최신으로" 버튼이 나타난다. 컨테이너 종료는 서버가 확인하면 스트림이 끝나고 화면에 종료 상태가 표시된다.

- 로그 소스는 컨테이너 로그뿐이라 정리된 컨테이너의 로그는 없다. 작업 이력의 "컨테이너 로그는 삭제됩니다" 안내가 그대로이다.
- 포털이 Controller의 제한된 1요청-1응답 액션(`platform-gpu-log-tail`)을 폴링하며 스트림을 유지한다. Controller 프로토콜을 바꾸거나 root Controller에 장기 서브프로세스(`docker logs -f`)를 두지 않는다.
- 재개 지점은 µs 타임스탬프 커서로 전달하고 Docker `--since`가 경계 줄을 다시 포함하는 값을 걸러내므로 중복·누락 없이 이어진다. 네트워크 끊김은 클라이언트가 현재 커서로 제어 재연결한다.
- nginx는 스트림 경로에 버퍼 없음·긴 read timeout location을 둔다(`services/portal/nginx.conf`). 같은 출처 EventSource라 CSP는 그대로이다(`connect-src 'self'`).
- 뷰어마다 독립 폴링이며 uvicorn `--limit-concurrency`(64)가 총 동시 연결을 제한한다. 소유자 또는 운영진만 볼 수 있는 기존 권한 규칙은 스트림에도 같다.

## 장애 대응과 실제 VM 검증

실행 위치는 AI VM, 조회/제어는 root 권한이다.

```bash
sudo make status
sudo journalctl -u gnuvil-ai-controller --since '-15 min'
sudo systemctl status gnuvil-ai-controller
sudo make portal-logs
# 작업을 확인하고 비워도 되는 경우에만 운영자가 직접 수행:
sudo make gpu-off CONFIRM=1
```

Controller는 root로 Docker를 제어하므로 실질적으로 높은 권한을 가진 신뢰 경계다. 고정 명령 인자·서비스 허용 목록·root 소유 입력·소켓 0660/디렉터리 0750으로 기능을 제한한다. 포털에는 소켓 디렉터리와 표시 설정만 읽기 전용으로 연결하며 Docker 소켓·GPU·호스트 root 권한을 주지 않는다. Unix 소켓의 read-only bind는 요청 송신 자체를 차단하지 않으므로 Controller 검증을 생략할 수 없다. root 권한이나 소켓 그룹 권한을 가진 로컬 사용자는 별도로 신뢰해야 한다.

확인 순서:

1. 비인증·직접 포트 요청이 거부되고 인증된 Proxy 요청만 성공하는지 확인한다. 잘못된 Origin·CSRF 토큰으로 POST가 거부되어야 한다.
2. Controller를 중지해도 포털이 살아 있고 `확인 불가`를 표시하는지 확인한다. GPU 정보 실패 시에도 포털에 접근할 수 있어야 한다.
3. 승인된 시간에 GPU 검증 이미지를 준비하고 웹 대기열에서 `gpu-smoke` 사용권을 신청한다. 실제 연산 성공, 상태 변화, VRAM 회수와 CLI 결과를 비교한다.
4. CLI와 웹 동시 요청·중복 요청·Controller 재시작 중 실제 컨테이너 상태 복구를 확인한다. 재시작 시 중단된 제어 작업을 자동 재실행하지 않는다. 기존 job이 실행 중이면 busy로 재구성하고 웹 종료를 막는다.
5. 장기 서비스 추가 시 실제 작업 중 전환 거부, 신규 작업 유입 차단, 종료 제한 시간, 외부 GPU 점유, VRAM 미회수, Health Check 실패를 검증한다.
6. 대상 Ivy Bridge CPU에서 포털 이미지 빌드·시작과 Python 전이 Wheel의 CPU 호환성을 확인한다. 다이제스트/의존성 고정은 실제 CPU 실행 검증을 대신하지 않는다.
7. `sudo make plan` 재실행으로 Ansible 멱등성과 기존 서비스에 불필요한 변경이 없는지 확인한다.

작업·오류는 메모리에만 보관한다. Controller 재시작 시 과거 오류·접수 기록은 사라지며 Docker 상태·Health Check·작업 상태를 다시 수집한다. 실패한 작업은 journald의 서비스 ID·action·오류 종류를 확인하고 필요하면 `docker compose ... ps` 등 기존 CLI로 조사한다. 웹에는 subprocess stderr, 경로, 자격 증명을 반환하지 않는다.

## 유휴 서비스 자동 종료

자동 종료는 서비스별 선택 설정이다. 4시간을 적용하려면 이미 `probe_socket` 또는 `probe_url`을 제공하는 장기 실행 GPU 서비스의 `configs/gpu-policy.yaml` 항목에 `idle_shutdown_seconds: 14400`을 추가한다. Controller가 읽는 설정이며, 항목을 생략하면 자동 종료하지 않는다. `idle_timeout_seconds`는 기존 전환 시 GPU 반환 대기 시간이다.

- `GET /state`는 `idle_seconds`를 추가로 제공해야 한다. 서비스가 준비된 이후 실행 중인 작업과 대기 작업이 연속으로 없었던 시간을 초 단위의 0 이상 정수로 반환한다. 작업이 들어오면 카운터를 초기화하고, 마지막 작업이 완료되거나 취소되어 큐가 비었을 때부터 다시 센다. 서비스에서 직접 추적하므로 폴링 사이에 끝난 작업도 반영해야 한다.
- `POST /drain`에 `{"min_idle_seconds": 14400}`이 들어오면 새 요청을 받는 코드와 동기화하여 같은 조건을 확인한다. 충족한 경우에만 신규 작업을 차단하고 `drained: true`와 당시의 `idle_seconds`를 반환한다. 수동 종료의 빈 요청 `{}`도 계속 지원한다. 조건이 바뀌거나 확인에 실패하면 Controller는 기존 `/resume` 절차를 사용해 차단을 풀고 종료 신호는 보내지 않는다.
- Controller는 기존 상태 수집에서 준비 완료·작업 없음·유휴 기준 충족을 확인한 뒤 기존 GPU 파일 잠금을 사용하는 종료 작업을 요청한다. 실제 종료 직전에는 `/drain`의 응답을 다시 검증한다. 다른 제어가 진행 중이면 다음 상태 수집에서 다시 판단한다. 일회성 작업에는 설정할 수 없다.

ComfyUI의 `GET /queue`는 실행·대기 목록을, `GET /prompt`의 `exec_info.queue_remaining`은 두 작업 수의 합계를 반환한다. 이 응답으로 현재 작업 유무를 표시할 수 있다. ComfyUI의 전용 확장은 큐 변경을 기록하고 종료 직전 작업 접수를 차단한다. 자동 종료 기준은 운영 정책에서 별도로 선택한다. [ComfyUI 서버 API](https://docs.comfy.org/development/comfyui-server/comms_routes)

GPU 예약과 사용권 기반 접근은 [동적 플랫폼 확장](platform-expansion.md)을 따른다. 영구 장기 통계는 없다.

## 이번 변경의 로컬 검증 기록 — 2026-11-26

- 기준 checkout: `61c82d9`에서 작업했으며 Git 커밋·푸시는 하지 않았다.
- `make test PYTHON=services/portal/.venv/bin/python`: **48개 성공**, 최종 실행에서는 skip 없음. 로컬 Unix 소켓 서버와 웹 클라이언트 왕복 통신을 포함한다. Docker·GPU 호출은 테스트 대역으로 대체했다.
- `make validate`: YAML 18개, Python·Shell 문법, 실제 Compose include 해석·기본 Profile·GPU 정책·포털 권한 검사 성공. 임시 환경의 기존 고정 버전 Ansible과 `ansible.posix`로 Playbook syntax check도 성공했다.
- `ansible-lint`: 도구가 없어 실행하지 않았다.
- `uv lock --check --offline`, 자체 JavaScript와 HTMX의 `node --check`, `git diff --check`: 성공.
- 로컬 브라우저: Controller 미연결 오류 화면, 로고, 라이트·다크 테마 전환, 좁은 화면 줄바꿈·가로 넘침 없음, HTMX 상태 영역 교체 확인. 확인한 브라우저 console에는 error/warn이 없었다. 넓은 viewport의 스크린샷 캡처는 브라우저 도구에서 실패해 해당 크기의 시각 검증은 완료하지 않았다.
- Python 테스트 실행 시 Starlette가 테스트용 `httpx`에 대한 향후 교체 권고 경고를 출력한다. 현재 잠금 버전의 테스트는 성공했다. 이는 제품 화면의 브라우저 오류와는 별개다.
- 임시 화면 확인 서버는 검증 후 종료했다. 화면 확인용 인증 주입 코드는 `/private/tmp`의 임시 파일에서만 사용했으며 저장소 애플리케이션에는 개발용 인증 우회 기능을 넣지 않았다.
- 실제 VM 접속·Ansible 적용·컨테이너 이미지 빌드/실행·GPU 연산·Linux systemd/소켓 권한·대상 CPU 호환성 검증은 **미수행**이다.

## 동아리 공용 작업

운영진은 **관리자 → 공용 작업**에서 내장 서비스와 승인된 GPU 작업·웹 서비스에 정시, 유동 또는 마감 우선 일정을 등록할 수 있다. 공용 사용량은 개인 할당과 분리된다. [공용 일정 등록과 운영](shared-schedules.md)에서 반복 규칙, 예산과 실행 조건을 확인한다.

## GPU 시간 지정 예약

**GPU 작업 큐 → GPU 사용권 요청**에서 일반 대기열 또는 시간 지정 예약을 선택한다. 시간 지정 예약은 서비스, 사용 시간, 날짜를 선택한 후 한국 표준시(KST)의 가능한 시작 시각과 종료 예정 시각을 확인해 등록한다. 대시보드와 GPU 작업 큐의 초록색 구간은 확정 예약이며, 일반 요청의 예상 시각은 GPU가 반환되는 실제 시각에 따라 변경된다. 대기 중인 예약은 같은 화면에서 취소할 수 있다. 사용할 때는 기존 사용권 카드의 연장·반환 기능을 사용한다.

**GPU 작업 큐 → 현재 사용권**에서 Strata 사용권 소유자와 관리자는 한국어 출력 보호(Q4LP)를 켜거나 끌 수 있다. 공유받은 사용자는 변경할 수 없다. 설정은 같은 사용권을 쓰는 모든 사람의 다음 요청부터 적용된다. 연장 시에는 선택한 값을 유지하고 새 사용권 시작 직전에 켜짐으로 초기화한다.

Q4LP 지원 이미지가 `/srv/ai-data/state/strata-q4lp`를 `/data`에 연결할 때만 스위치가 표시된다. 운영자는 포털과 함께 Ansible의 컨트롤러 systemd 유닛을 반영해야 한다. 컨트롤러가 해당 경로의 `q4lp-state`를 교체하며 포털 컨테이너에는 이 경로를 마운트하지 않는다.

예약한 시각에 서비스 준비를 시작한다. 준비나 GPU 반환이 지연되어도 예정 종료 시각은 유지된다. 이후 예약과 반환 여유 시간을 모두 확보할 수 있을 때만 연장할 수 있다. 작업이 아직 진행 중이면 안전한 종료까지 기다리며, GPU 상태가 불확실하면 새 서비스를 시작하지 않는다. 할당하지 못한 채 종료 예정 시각을 지나면 작업 이력에 실패 사유를 남긴다.

시간 지정 예약은 15분부터 4시간까지 15분 단위로 선택할 수 있다. 더보기에서 8시간도 선택할 수 있다. 8시간 예약은 한국 표준시 00:00 이상 05:00 미만의 시각에 시작할 수 있다.

예약 기본값은 14일 이내, 회원당 대기 중인 예약 3건, 시작 간격 15분, 서비스 준비 여유 5분, 반환 여유 10분이다. 기존 Discord 사용권 알림을 켜 두면 등록, 15분 전 시작 안내, 준비 완료, 지연·실패 및 취소를 받는다. 운영자는 `configs/platform-policy.yaml`의 `leases.reservations`에서 조정할 수 있다. 일반 대기열은 예약 사이에 들어갈 수 있는 요청 중 가장 오래된 요청부터 진행한다. 빈 구간이 짧으면 뒤의 짧은 요청이 먼저 시작할 수 있다.

Discord 사용권 알림을 켠 다음 확정 예약자는 앞 사용자가 만료 전에 GPU를 반환하면 빈 구간 안내를 받을 수 있다. GPU 반환이 확인되고 대기 중인 작업을 고려해 준비·반환 여유를 제외한 최소 사용 시간이 남을 때만 안내한다. 전송 직전에 다시 확인하며, 본인이 반환한 경우에는 안내하지 않는다. 알림만으로 예약이 바뀌지는 않는다.

- **앞당겨 사용하기**를 누르면 포털의 확정 예약으로 이동한다. **지금부터 이어서 사용**을 확인하면 같은 예약의 시작을 다음 분 경계로 당기며 원래 종료 시각까지 한 번만 서비스를 시작한다. 조기에 반환하면 해당 예약도 끝난다. 다시 누르거나 다른 회원이 대기열에 들어오면 앞당길 수 없다. 8시간 예약은 변경 후에도 야간 시작 조건을 만족해야 한다.
- 남은 추가 사용 한도가 부족한 경우 등에는 **빈 구간 확인하기**로 포털에서 사용 시간을 선택한 뒤 **선택한 빈 구간에서만 사용**으로 별도 신청할 수 있다. 이 경우 원래 예약은 유지된다.

**가능한 빨리 시작**은 현재부터 희망 시간을 연속으로 확보할 수 있는 첫 구간을 찾는다. 더 짧은 사용을 허용하면 최소 시간 이상인 앞 구간도 후보가 된다. **시간 지정 예약**은 선택한 날짜의 정책상 가능한 시작 시각을 모두 보여준다. 이때 서비스 준비 시간은 예약에 포함된다.

시간표에서 시작점을 누르면 선택한 길이(선택 전에는 15분)로, 좌우로 드래그하면 그 구간의 길이로 예약을 미리 본다. 시작 시각은 기본 15분 단위로 맞춘다. 신청 버튼을 눌러야 예약이 등록된다. 추천 시각은 다음 예약에 쓰기 어려운 짧은 빈 구간이 적게 남고 빈 시간의 양 끝에 가까운 후보를 우선한다. 조건이 같으면 이른 시각을 추천하며 다른 가능한 시각도 모두 표시한다.

**선택한 빈 구간에서만 사용**은 일반 대기열에서 확정 예약 전의 특정 구간에만 참여한다. 신청한 시간과 남은 시간 중 짧은 만큼 배정하며 확정 예약과 달리 자리를 보장하지 않는다. 대기 중 최소 시간과 준비 여유를 확보할 수 없게 되면 자동 취소한다. 준비가 늦어져 최소 시간이 부족해지면 활성화하지 않고 안전하게 반환한다. 앞뒤 예약이 취소되어도 지정한 범위 밖으로 이동하거나 연장할 수 없다. 마지막 예약 뒤처럼 종료 경계가 없는 구간은 일반 대기 또는 시간 지정 예약을 사용한다.

지정한 날짜에 필요한 시간을 연속으로 예약할 수 없으면 예약 가능 기간 안에서 다음으로 가능한 시작 시각을 표시한다. 누르면 해당 날짜의 예약을 미리 본다. 자정을 넘기는 예약은 막대가 날짜 경계에서 잘려도 전체 예약 시간을 기준으로 길이를 표시한다.

신청 화면의 하루 일정은 한국 시각 기준이며 빗금은 준비·반환 여유, 파란 블록은 신청 미리보기다. 예상 일정은 대기열, 서비스 준비, GPU 반환 상태에 따라 바뀔 수 있다. 예를 들어 16시에 GPU가 비어 있고 17~18시, 19~20시, 22~23시 예약이 있다면 기본 정책에서 첫 세 구간은 각각 45분, 35분, 95분이다. 1시간 일반 대기는 20시 15분부터 예상되며 첫 1시간 지정 예약도 20시 15분이다.

### 사용권 연장 정책

사용 중인 일반 사용권과 시간 지정 예약은 **현재 사용권**에서 30분, 1시간, 2시간 중 가능한 만큼 선택해 연장한다. 같은 사용권의 종료 시각만 변경하므로 서비스를 재시작하지 않는다. Discord에서도 사용 준비 완료, 만료 30분·10분·1분 전, 연장 완료 알림에서 가능한 연장 시간을 선택할 수 있다. 한 번 연장하면 같은 알림의 다른 연장 버튼은 무효가 된다. 빈 구간 전용 사용권과 공용 작업은 연장할 수 없다.

기본 정책에서 사용권 하나의 추가 사용 한도는 30분 단위 4개로 총 2시간이다(`extension_minutes` × `max_extensions`). 앞당긴 시간은 30분 단위로 올림해 같은 한도에서 차감한다. 예를 들어 2시간 예약을 50분 앞당기면 1시간을 더 연장할 수 있다. 별도 예약 두 건을 자동으로 합치지는 않는다.

`leases.extend_while_others_wait: true`를 설정하면 연장 전후의 예상 일정을 비교한다. 기존 대기 요청의 시작이 늦어지거나 배정 시간이 줄어들면 연장을 거부한다. `false`는 다른 회원이 일반 대기열에 있을 때 일괄 거부하는 기존 기본 정책이다. 두 설정 모두 확정 예약과 GPU 반환 여유 시간을 보호한다. 웹과 Discord는 연장 처리 트랜잭션 안에서 최신 대기열을 기준으로 같은 정책을 적용한다.

### 미사용 및 장시간 유휴 감지·자동 반환 정책

대화형 GPU 서비스(`mode: service`) 사용권은 서비스 준비 완료(`ready`) 시점부터 실제 작업 발생 여부(최초 사용 시각, 마지막 사용 시각, 현재 작업 진행 여부)를 기록한다. GPU 사용률만으로 판정하지 않으며, 각 서비스의 lifecycle 프로브가 보고하는 실제 추론·이미지/영상 생성·전처리·모델 전환 건수(`activity.work_count`)와 작업 종료 후 경과 시간(`activity.work_idle_seconds`)을 기준으로 판단한다. 단순 웹 페이지 접속, 상태·모델 목록·갤러리 조회, 자동 새로고침은 사용으로 인정하지 않는다. 일회성 GPU 작업(`mode: job`)과 공용 작업(`shared_schedules`)은 미사용 경고 및 자동 반환 대상에서 제외된다.

기본 기준은 `configs/platform-policy.yaml`의 `leases.idle`에서 조정할 수 있으며, 실제 자동 반환(`auto_return_enabled`)의 기본값은 **`false`(비활성화)**다. 비활성화 상태에서는 미사용·유휴 상태 표시와 확인 알림·유예 응답만 동작하며 운영 검증 후 `auto_return_enabled: true`로 전환해 활성화한다.

| 조건 | 확인 알림 | 자동 반환 (`auto_return_enabled: true` 시) |
| --- | --- | --- |
| 최초 미사용, 대기자 없음 | 준비 완료 후 10분 | 30분 |
| 최초 미사용, 대기자 있음 | 준비 완료 후 10분 | 20분 |
| 사용 후 유휴, 대기자 없음 | 마지막 사용 후 60분 반환 권유 | 자동 반환하지 않음 |
| 사용 후 유휴, 대기자 있음 | 마지막 사용 후 20분 | 40분 |

- **포털 및 Discord 응답:** 현재 사용권 카드와 Discord DM에 마지막 사용 시각·유휴 상태·자동 반환 예정 시각(활성화 시)과 함께 **계속 사용할게요**, **지금 반환하기** 버튼을 표시한다. Discord를 연결하지 않은 회원도 포털의 **GPU 작업 큐 → 현재 사용권**과 대시보드 요약 카드에서 확인하고 응답할 수 있다.
- **유예 및 자동 해제:** **계속 사용할게요**를 누르면 원래 예약 종료 시각과 추가 연장 한도는 바꾸지 않고 미사용 경고를 15분(`grace_minutes`) 동안 유예한다. 실제 GPU 작업 없이 유예 버튼만 반복하는 것을 막기 위해 실제 작업이 시작되기 전까지 최대 1회(`max_grace_extensions`)만 허용한다. 실제 GPU 작업이 시작되면 경고와 유예 사용 횟수가 자동으로 초기화된다.
- **5분 전 추가 경고 및 안전 반환:** 자동 반환이 예정된 경우 반환 5분 전(`final_warning_minutes`) 추가 경고를 보낸다. 자동 반환 시각이 되면 비점유 `POST /drain {}`로 진행 중인 작업이 없음을 원자적으로 다시 확인한 뒤 기존 graceful drain과 `gpu_idle` 반환 확인 절차를 수행하며 강제 종료(`SIGKILL`)는 사용하지 않는다. 상태 확인에 실패하거나 작업이 시작된 경우에는 자동 반환하지 않는다. 자동 반환이 완료되면 소유자에게 Discord 완료 알림을 보내고, 다음 확정 예약자에게는 기존 조기 반환 빈 구간 안내(`reservation_early`)를 연동한다.

## LLM API 테스트

서비스 상세 페이지의 API 테스트 또는 사용권 화면에서 llama.cpp, Strata, PolyStrata를 테스트한다.
모델 조회와 요청마다 로그인 및 현재 사용권의 공개 범위와 준비 상태를 확인한다.
브라우저에 개인 API 키를 저장하지 않는다. 외부 프로그램은 기존 `/api/{service}/v1`과 개인 키를 사용한다.
테스트는 선택한 모델에 최대 4,000자의 텍스트를 보내며 출력 제한은 512 토큰이다.
PolyStrata는 모델 전환이 끝난 뒤 테스트한다. 나머지는 요청에 지정한 모델을 로드한다.
첫 응답과 전체 시간은 브라우저에서 측정하며 출력 속도는 첫 응답 이후의 근삿값이다.
토큰 수는 엔진이 반환한 usage를 표시한다. 중지 시 브라우저 연결을 닫으며 엔진의 즉시 중단을 보장하지 않는다.
테스트에도 배포 환경의 대화 기록 정책이 적용된다.

운영 전환 시 포털과 portal-proxy의 nginx 설정을 함께 갱신한다. 사용자가 기존 직접 접속 주소에서
이전한 뒤 전용 호스트를 해제한다. [공식 게이트웨이](official-gateway.md)와 각 서비스의 빌드 절차를 따른다.
