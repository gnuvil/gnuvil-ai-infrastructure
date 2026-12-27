# AI Lab 공식 서비스 공통 도메인

포털의 Studio, llama.cpp, 빚다, Live2D 접속 링크는 각각 `studio`, `llamacpp`, `bitda`, `live2d` 뒤에 `.ai.gnuvil.org`를 붙인 주소를 사용한다. 기존 주소의 DNS, Proxy Host, 인증 Provider는 사용자 테스트와 공지가 끝날 때까지 유지한다. ComfyUI는 기존 정책대로 직접 접속 버튼을 표시하지 않는다. 새 도메인은 운영자가 배포하는 공식 앱 전용이다. 회원이 올리는 코드는 기존 회원 앱 경로에 둔다.

## 운영 구성

| 계층 | 적용 내용 |
|---|---|
| Cloudflare | `*.ai.gnuvil.org` A, DNS only, TTL Auto. 생성 시점의 `ai.gnuvil.org` A와 같은 주소이며 공인 IP를 바꾸면 두 레코드를 함께 확인한다. |
| NPM | Proxy Host 12, Let's Encrypt 인증서 12, DNS-01 Cloudflare, HTTPS 강제, WebSocket, HTTP 192.168.50.14:8092 |
| Authentik | `gnuvil-ai-services`, Provider 11, forward_domain, Embedded Outpost, `gnuvil-members` 그룹만 허용. 인증 URL은 `https://auth.ai.gnuvil.org`, 쿠키 범위는 `ai.gnuvil.org` |
| 게이트웨이 | NPM 요청만 허용한다. 등록된 GPU 서비스는 기존 사용권 검사를 통과해야 하며 정적 CPU 앱은 GET/HEAD만 허용한다. |

NPM의 [Advanced 설정](../services/portal/npm/official-wildcard.conf.example)은 인증용 호스트의 Outpost 경로만 인증 서버로 보낸다. 인증 서브 요청이 반환한 사용자 헤더와 기존 서버 전용 토큰 include를 사용한다. 공통 인증 쿠키와 앱의 Set-Cookie를 앱과 브라우저 사이에서 전달하지 않는다. 같은 쿠키 범위에 있는 기존 포털과 신뢰 수준이 다른 앱을 이 도메인에 올리지 않는다. 자체 쿠키가 필요한 앱, API 키 전용 접근, 별도 그룹 정책은 공통 경로 적용 전에 별도로 설계한다.

## 등록 및 배포

- 공식 앱의 `configs/portal.yaml`에 서비스 ID와 일치하는 `url: https://<id>.ai.gnuvil.org`를 지정한다. ID는 소문자로 시작하고 영문 소문자, 숫자, 하이픈으로 최대 48자다. auth와 Nginx map 예약어는 제외한다.
- `services/<id>/compose.yaml`의 같은 이름 서비스에 고정된 `127.0.0.1:<호스트 포트>:<앱 포트>` TCP 매핑 하나가 있어야 한다. 관리 포트, 동적 포트 또는 중복 포트를 공개하지 않는다.
- 정적 앱은 `cpu_service.service`가 ID와 같아야 한다. GPU 앱은 `gpu_service`가 ID와 같아야 하며 기존 GPU 정책, 컨트롤러의 실행 증명과 사용권 검사 지원, 필요한 경우 서버의 백엔드별 identity token 등록이 별도로 필요하다. Studio는 ComfyUI 사용권을 공유한다.
- 게이트웨이를 포함하는 기존 Ansible 배포에서 `member_gateway_enabled`, `member_gateway_builtin_gpu`, `member_gateway_official`을 활성화하고 실제 운영 바인딩과 NPM IP 및 회원 도메인을 유지한다. [필터](../ansible/roles/portal/filter_plugins/official_routes.py)가 배포할 체크아웃의 포털과 Compose를 읽고 허용 목록을 만든다. 요청 시 Host로 대상을 선택하며 등록 변경은 다음 게이트웨이 배포 때 반영된다. 포털 DB나 Docker 이벤트를 실시간으로 감시하지 않는다.
- 기존 서비스에는 `studio`, `comfyui`, `llamacpp`, `bitda`, `live2d` 별칭을 추가했다. 게이트웨이는 이전 카탈로그의 기본 주소도 인식한다. 포털 자체와 Strata·PolyStrata 경로, 개인 API 주소는 그대로 유지한다. 기존 호스트를 없애기 전 로그인 복귀, 서비스별 Origin, API, WebSocket과 북마크를 확인한다.

## 전환 시 주의 사항

- 포털과 컨트롤러가 별도 체크아웃을 사용하면 각 `configs/portal.yaml`의 서비스 URL을 함께 확인한다. 포털은 시작 시 카탈로그를 읽는다. 실제 파일 바인드 마운트와 컨테이너 상태를 확인한다.
- GPU 서비스 경로를 `GNUVIL_GPU_SERVICE_ROOT`로 지정했다면 해당 경로의 llama.cpp Compose에도 두 웹 Origin이 포함돼야 한다. 변경된 명령은 다음 컨테이너 생성 때 적용된다.
- 게이트웨이의 root 전용 `/etc/gnuvil-ai/builtin-gpu-identity-map.conf`는 서비스 ID를 키로 사용한다. 기존 호스트 이름 키도 호환을 위해 조회한다. 기존 키를 서비스 ID로 옮길 때는 먼저 양쪽 게이트웨이에 호환 설정을 준비하고 값은 그대로 둔다. `ai-studio.gnuvil.org`의 ID는 `studio`다. 설정을 구문 검사하고 재로드한다. 구버전으로 복구할 때는 키 파일과 양쪽 게이트웨이 설정을 같은 시점으로 복원한다.

## 검증과 복구

개발 워크스페이스 루트에서 일반 사용자로 `make test`를 실행한다. NPM에서 root로 `nginx -t`, AI VM에서 sudo로 `nginx -t -c /etc/gnuvil-ai/member-gateway.conf`를 실행한다. 외부 HTTPS에서 비로그인 사용자는 공통 인증 URL로 이동한다. 내부 게이트웨이는 미등록 호스트에 404, GPU 사용권이 없는 요청에 403을 반환한다. 실제 로그인 후에는 허용된 사용자와 비회원, 사용권 소유자와 미소유자를 나누어 검증한다.

최초 적용 때 AI VM의 기존 설정을 `/etc/gnuvil-ai/member-gateway.conf.pre-official-20261227`에 보존하고 신규 블록만 추가해 구문 검사 후 HUP으로 반영했다. NPM의 적용 전 DB 사본은 NPM 서버의 `/data/database.sqlite.bak-ai-wildcard-20261227`에 root 전용으로 보관한다. 공유하거나 커밋하지 않는다.

문제가 생기면 NPM에서 신규 와일드카드 호스트만 비활성화하고 신규 DNS 레코드만 제거한다. 기존 Proxy Host와 Provider는 유지한다. 게이트웨이는 `member_gateway_official=false`로 재배포하거나 직전 설정과 차이를 확인한 뒤 공식 블록만 제거하고 구문 검사 후 재로드한다. 신규 Provider만 Outpost에서 해제하고 공통 인증 앱을 정리한다. 운영 DB 전체를 과거 사본으로 덮어쓰지 않는다.
