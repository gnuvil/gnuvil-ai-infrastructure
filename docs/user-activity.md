# 사용자 식별과 실시간 작업 상태

Portal과 Studio는 기존 NPM Forward Auth가 전달한 `X-Authentik-Uid`, `X-Authentik-Name`, `X-Authentik-Username`을 사용한다. UID가 식별 기준이며 이름이 없을 때만 username을 표시한다. 기본 설정은 기존 프록시 헤더를 신뢰하므로, Studio처럼 백엔드가 직접 노출된 경로에서는 클라이언트가 헤더를 위조할 수 있다. 직접 접근을 허용하는 동안 표시되는 이름은 참고용이다.

신뢰된 프록시 전용 토큰을 나중에 사용할 수 있다. `/etc/gnuvil-ai/{portal,studio,llamacpp}-identity-token`에 각각 별도의 32자 이상 ASCII 임의 토큰을 root가 설정하고, 해당 NPM 인증 location에서 `X-Identity-Token`을 일치하는 값으로 덮어쓴다. 토큰을 설정하면 전달 헤더 신뢰 설정이 켜져 있어도 토큰 검증이 우선한다. 토큰은 저장소와 로그에 넣지 않는다. Ansible은 파일을 비어 있는 상태로 만들고 기존 파일은 덮어쓰지 않는다. ComfyUI와 Studio 사이의 내부 토큰은 Ansible이 최초 한 번 생성한다. 토큰을 교체하면 해당 파일 bind mount를 사용하는 서비스만 재생성해야 한다.

기본 이름 인코딩은 Authentik이 제공하는 raw UTF-8이다. 제공자가 명시적으로 percent 인코딩한다면 각 서비스의 `*_IDENTITY_ENCODING=percent`를 설정한다. 퍼센트 인코딩을 적용하지 않은 원본에 percent 디코딩을 적용하지 않는다. 필요할 때만 [Authentik 공식 커스텀 헤더 문서](https://docs.goauthentik.io/add-secure-apps/providers/proxy/custom_headers)의 Property Mapping을 적용한다.

Portal Controller는 실제 시작된 컨테이너 ID와 시작 시각을 확인한 후 시작 요청자를 메모리에 기록한다. Controller 재시작이나 외부 재시작 이후 사용자를 복원하지 못하면 미확인으로 둔다. 중복 시작은 기록을 바꾸지 않는다. ComfyUI 확장은 고정 버전 PromptQueue의 큐와 실행 집합을 추적하며 중복 prompt ID는 미확인으로 센다. Studio의 대기·후처리 작업은 Studio Lifecycle에서 별도로 추적하며 사용자 정보는 메모리에서 ComfyUI로만 전달한다. llama.cpp의 지정된 추론 엔드포인트만 활성 요청으로 센다. 연결이 끊겨도 Relay가 백엔드 응답을 계속 소비하는 동안 요청을 유지하며, 백엔드가 여전히 바쁘지만 요청을 특정할 수 없으면 미확인 상태로 표시한다.

사용자별 GPU 사용률, 사용량 통계 및 결과물 격리는 제공하지 않는다. 추적 정보가 없거나 유효하지 않아도 기존 busy/drain 판정이 느슨해지지 않는다. 이 변경은 NPM 도메인, Authentik 정책, PVE 방화벽 또는 비브라우저 API 인증을 자동 구성하지 않는다. 원격 접근을 켜기 전에 해당 서비스의 실제 프록시 경로와 접근 범위를 확인한다.

등록되지 않은 GPU 컨테이너는 `nvidia-smi`의 실행 중인 GPU PID를 호스트 `/proc`의 Docker cgroup 및 실행 중인 컨테이너 목록과 대조해 서비스 목록에 이름과 프로세스 수만 표시한다. Docker에 연결되지 않거나 확인 중 사라진 프로세스는 출처 미확인으로 표시한다. 조사에 실패하면 유휴라고 추정하지 않는다. 이 표시는 읽기 전용이며 컨테이너의 사용자·작업 내용이나 실제 추론 진행 여부를 확인하지 않고, 시작·종료 제어도 추가하지 않는다.

## ComfyUI 직접 작업 차단

ComfyUI는 Studio가 보낸 작업(`POST /prompt`, `/api/prompt`)만 받는다. Studio는 ComfyUI와 공유하는 내부 토큰(`comfy-identity-token`)을 로그인한 사용자가 없어도 모든 작업에 `X-Identity-Token`으로 붙이고, ComfyUI는 이 토큰이 없거나 틀리거나 중복되면 `403 studio_only`("ComfyUI에는 직접 작업을 보낼 수 없습니다. Image AI Studio에서 생성해 주세요.")로 거절한다. 이 토큰은 NPM에 주지 않으므로 ComfyUI 도메인으로 접속한 사용자는 화면을 보고 결과를 내려받을 수는 있지만 작업을 넣을 수는 없다. 다른 요청(`/view`, `/history`, `/ws` 등)은 영향이 없다.

- 켜짐이 기본이다. 직접 작업을 다시 허용하려면 `COMFY_STUDIO_ONLY=false`로 ComfyUI 컨테이너를 재생성한다.
- 켜져 있는데 서버의 토큰이 없거나 32자 미만이면 모든 작업을 거절한다(Studio 포함).
- 적용 순서: Studio와 ComfyUI를 함께 재생성한다. 옛 Studio는 로그인한 사용자가 없는 작업에 토큰을 붙이지 않아 거절당할 수 있다.
