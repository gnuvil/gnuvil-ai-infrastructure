# Gnuvil AI Lab — AI VM 배포 기록

2026-11-26에 `gnuvil@192.168.50.14`의 기존 `/opt/gnuvil-ai`에 배포했다. 운영체제는 Ubuntu 26.04.1 amd64, Docker Engine 29.10.0, Compose 5.7.2다. 기존 ComfyUI 설정·모델 매니페스트·스크립트의 SIGINT 종료 정책을 로컬 작업본에 병합한 뒤 배포했다. 모델이나 AI 이미지는 새로 받지 않았으며 기존 ComfyUI 컨테이너를 중단·재생성하지 않았다.

## 접속

- 정식 포털 Origin: **https://ai.gnuvil.org** (DNS와 앞단 TLS·인증 프록시 연결 필요)
- VM 프록시: **https://192.168.50.14** (IP 접속에서는 Origin 검사를 요구하는 제어 요청을 사용할 수 없다)
- 인증은 앞단에서 처리한다. 포털 Proxy 자체에는 Basic Auth가 없다.
- 기존 ComfyUI: http://192.168.50.14:8188 — 기존 공개 방식 그대로다.

VM 프록시는 IP용 자체 서명 TLS 인증서를 사용한다. 도메인 접속은 도메인에 유효한 인증서를 제공하는 앞단 프록시를 통해야 한다. IP에 직접 접속하는 기기에서는 인증서를 신뢰하도록 등록해야 브라우저 인증서 오류 없이 접속할 수 있다. 기기의 신뢰 목록은 자동으로 변경하지 않았다. 공개 인증서는 VM의 `/etc/gnuvil-ai/portal.crt`이며 개인 키는 `/etc/gnuvil-ai/portal.key`에만 있다. 인증서 만료는 **2027-11-26 09:23:32 KST**다.

SHA-256 인증서 지문:

```text
D8:E0:FE:EF:B2:E5:CD:49:D2:63:27:BC:7E:43:89:2E:FD:18:6B:91:18:23:80:EF:8E:DC:A9:0A:49:8B:C8:10
```

## 실행 구성

| 구성 | 실행 방식 | 접근 |
| --- | --- | --- |
| `gnuvil-ai-portal-1` | Docker, UID 10001, 읽기 전용 rootfs, RAM 상한 256 MiB | 호스트 `127.0.0.1:8080` |
| `gnuvil-ai-portal-proxy-1` | 고정 다이제스트 nginx Docker, UID 10001, 읽기 전용 rootfs, RAM 상한 64 MiB | `192.168.50.14:443` → 컨테이너 8443 |
| `gnuvil-ai-controller.service` | 호스트 systemd, 제한된 Unix 소켓 API | `/run/gnuvil-ai/controller.sock` |
| 기존 ComfyUI | 기존 Docker 컨테이너 유지 | 기존 8188 포트 유지 |

포털과 Proxy에는 GPU·Docker 소켓·privileged 권한이 없다. Proxy는 포털용 비밀 헤더를 덮어쓴다. 인증은 앞단에서 처리하므로 인증되지 않은 클라이언트가 Proxy에 직접 접근하지 않도록 네트워크를 제한해야 한다. 포털은 비밀 헤더 없는 직접 접근을 거부한다. nginx의 임시 경로는 모두 `/tmp` tmpfs로 지정한다. [nginx HTTPS 공식 문서](https://nginx.org/en/docs/http/configuring_https_servers.html)

Proxy는 `portal-access` Profile에만 포함되며 기본 Profile에는 포털만 있다. LAN 주소·토큰·소켓 GID는 root 전용 `/etc/gnuvil-ai/portal.env`에 있다. 토큰 snippet과 개인 키는 저장소 밖에서 생성한다.

ComfyUI 준비 상태는 Compose Health Check와 `ready_url: http://127.0.0.1:8188/system_stats`로 확인한다. 현재 Compose 구성은 저장소의 종료 제어 확장을 읽기 전용으로 연결한다. 확장이 등록된 컨테이너에서는 포털이 전용 Unix 소켓을 통해 작업 상태를 확인하고, 실행·대기 작업이 모두 없을 때 종료 버튼을 활성화한다. 기존 이미지로 실행하며, 확장이 연결된 새 컨테이너가 필요하다.

## 재현 및 변경

기존 소스 백업은 `/root/gnuvil-ai-backups/portal-source-20261126T002102Z/source.tar.gz`에 있다. 모델 임시 폴더를 제외한 코드·설정 백업이다. 런타임 입력은 root 소유, group/world 쓰기 금지로 보호했다. 모델 staging 디렉터리 `.model-download`는 기존 사용자 소유로 보존했다. `/srv/ai-data`의 데이터와 권한은 변경하지 않았다.

포털 역할만 적용하여 드라이버·Docker 데몬·기존 AI 서비스를 건드리지 않는다. AI VM에서 root 권한으로 실행한다.

```bash
cd /opt/gnuvil-ai/ansible
sudo /opt/gnuvil-ansible/bin/ansible-playbook playbook.yaml --tags portal --check --diff \
  -e portal_lan_enabled=true -e portal_lan_address=192.168.50.14
sudo /opt/gnuvil-ansible/bin/ansible-playbook playbook.yaml --tags portal \
  -e portal_lan_enabled=true -e portal_lan_address=192.168.50.14
cd /opt/gnuvil-ai
sudo make portal-build
sudo make portal-access-pull
sudo make portal-up
sudo make portal-access-up
```

LAN 설정은 opt-in이다. `portal_lan_address`는 내부 바인딩 주소이며, 공개 주소는 `portal_public_origin` (기본값 `https://ai.gnuvil.org`)과 `portal_allowed_hosts`로 독립적으로 지정한다. 허용 호스트에 공개 origin의 호스트명이 포함되어야 한다. Ansible은 서비스 카드를 보존한다. `portal-access.py`는 기존 토큰 snippet 또는 인증서가 있으면 덮어쓰지 않는다. 기존 키와 토큰을 보존하므로 원래 파일을 지우고 다시 초기화하는 방식으로 일상 업데이트하지 않는다.

Origin 또는 허용 호스트가 변경되면 Portal 프로세스가 설정을 다시 읽도록 운영자가 Portal 컨테이너를 재생성해야 한다. 파일 bind mount는 원자적 파일 교체 후 이전 파일을 계속 가리킬 수 있으므로 단순 프로세스 재시작만으로 갱신된다고 가정하지 않는다. 적용 전에 인증 프록시 설정과 기존 컨테이너 상태를 확인한다.

인증서 교체 시 동일 IP SAN과 새 키·인증서 일치를 확인하고, 컨테이너 UID/GID가 파일을 읽을 수 있게 root:10001/0440을 유지한다. 비밀 파일이나 nginx 설정을 원자적으로 교체한 후에는 파일 bind mount를 새로 연결하기 위해 Proxy만 재생성한다.

```bash
cd /opt/gnuvil-ai
sudo docker compose --env-file /etc/gnuvil-ai/portal.env --profile portal-access \
  up --detach --no-deps --no-build --pull never --force-recreate portal-proxy
```

## 실제 확인 결과

2026-11-29에는 Proxy의 Basic Auth를 제거하고 Proxy만 재생성했다. VM에서 암호 없이 `https://192.168.50.14/`에 요청해 HTTP 200을 확인했다. LAN 443에 직접 접근할 수 있으므로 앞단 인증을 우회하지 못하도록 네트워크에서 접근을 제한해야 한다.

다음은 2026-11-26 최초 배포 당시의 확인 결과다.

- 기존 ComfyUI 컨테이너 ID `4336ea9c7942`와 시작 시각이 유지되었다. 재시작·추론·모델 로딩/언로딩은 수행하지 않았다.
- 대상 Ivy Bridge VM에서 포털 이미지를 빌드하고 CPython 3.12.16·잠금 Python 의존성으로 컨테이너를 실행했다.
- 포털·Proxy Health Check 정상, Controller active 상태를 확인했다.
- 실제 V100 모델·GPU 사용량·온도·소비 전력, CPU·RAM, ComfyUI ready 상태를 Unix 소켓과 HTTPS 화면에서 확인했다.
- 당시 배포에서는 LAN 개발 머신에서 Basic Auth의 401 거부와 올바른 암호의 HTTP 200 응답을 확인했다. 이후 Basic Auth는 제거되었다.
- 포털 직접 접근은 403, CSRF 없는 변경 요청은 403이었다. 실제 인증·CSRF를 통과한 ComfyUI 중복 시작은 접수되었고 기존 컨테이너를 재생성하지 않았다.
- 적용 후 같은 Ansible Role의 `--check --diff` 결과는 `changed=0`, 실패 0이었다.
- 로컬 단위·Unix 소켓 테스트 **50개 성공**, 최종 실행에서 skip 없음. VM에서 YAML 21개·Compose·Ansible syntax check가 성공했다. `ansible-lint`는 설치되지 않아 생략했다.
- 측정 시점 포털 메모리는 약 42 MiB, nginx Proxy는 약 3 MiB였다. 접속자·작업량에 따라 달라진다.

실제 CUDA 진단 job 실행, ComfyUI 종료·GPU 전환, 추론 결과, VM 재부팅 후 복구는 이번 배포에서 시험하지 않았다. 기존 작업을 유지하기 위해 GPU 수명 주기를 변경하는 검증은 생략했다. 브라우저의 인증서 신뢰 설정은 사용자 기기에서 마무리한다.

## 조회 및 포털만 내리기

```bash
ssh gnuvil@192.168.50.14
cd /opt/gnuvil-ai
sudo make portal-logs
sudo docker compose --env-file /etc/gnuvil-ai/portal.env --profile portal-access logs --tail 50 portal-proxy
sudo systemctl status gnuvil-ai-controller
sudo journalctl -u gnuvil-ai-controller --since '-15 min'
# 제어 작업이 없는지 확인한 뒤 포털 구성만 중지한다. ComfyUI에는 영향이 없다.
sudo make portal-access-down portal-down
sudo systemctl disable --now gnuvil-ai-controller
```

`docker compose down`으로 프로젝트 전체를 내리지 않는다. 기존 AI 서비스를 유지하려면 서비스명을 지정한 명령만 사용한다. 운영 코드는 GitHub main에서 관리하며 Proxy 토큰·개인 키·실제 사용자 데이터는 포함하지 않는다.

## 포털 수정 기록

- 화면의 홍보 문구를 제거하고 `대시보드`, `서버 현황`, `서비스`처럼 기능 중심의 표현으로 정리했다.
- 첨부 로고의 원본 파일 모드 0600 때문에 비특권 컨테이너 프로세스가 파일을 읽지 못해 HTTP 헤더 이후 전송이 끊겼다. 빌드 시 정적 자산의 읽기 권한을 보장하고 인증 middleware도 스트림을 감싸지 않는 순수 ASGI 방식으로 정리했다. 로고는 상태 코드뿐 아니라 전체 바이트와 해시가 원본과 같은지 검증한다.
- 서버 현황에 Controller의 실제 정보 수집 시각을 KST로 표시한다. 2초 캐시를 다시 읽거나 페이지를 갱신해도 새 수집 전에는 시각이 바뀌지 않는다. 오래된 표본은 마지막 수집 시각과 `갱신 지연`을 표시하고 수치를 비운다.
- ComfyUI 등 실행 중인 GPU 서비스의 안전한 종료를 확인할 수 없으면 `전환 불가`와 구체적인 사유를 표시하고 시작 버튼을 비활성화한다. 직접 요청이나 상태 변화가 있어도 기존 호스트 잠금·drain 검증은 유지한다.
- 안전 정책에 따른 요청 거부는 컨테이너 실행 오류와 구분한다. 거부된 GPU 동작 확인 요청 때문에 정상 중지된 진단 서비스가 `error`로 남지 않는다.
- 로컬 회귀 검사: **57개 테스트 성공**, 실제 HTTP 로고 전송과 Unix 소켓 왕복 포함, skip 없음.

## 2026-12-06 GPU 사용권 배포 기록

AI VM에서 main `81a0aa4`를 별도 root 보호 릴리스에 배포하고 운영 중인 미커밋 변경과 `services/llamacpp/models.ini`를 보존했다. NPM `192.168.50.8`의 세 GPU 호스트는 `192.168.50.14:8092` 게이트웨이로 전환했으며, 기존 Authentik 인증과 플랫폼 신뢰 토큰 덮어쓰기를 유지한다. VM의 전용 nftables 규칙은 8092를 NPM 주소에서만 허용한다. Authentik API는 동일 호스트 이름의 TLS 인증서 검증을 유지하면서 내부 NPM 경로를 사용한다.

포털·컨트롤러·게이트웨이 정상 상태, NPM 설정 검사, 세 서비스의 사용권 없는 접근 거부, GPU 진단 사용권의 V100 CUDA 성공과 GPU 반환을 실제 VM에서 확인했다. Discord 전송, 회원 앱 도메인의 와일드카드 DNS·TLS, 실제 LLM 추론 및 이미지 생성은 아직 검증하지 않았다. 모델 디스크는 PVE 설정상 VM 백업에서 제외(`backup=0`)되어 있으므로 별도의 백업 정책이 필요하다.

배포 시 확인한 Docker 29는 `name=seccomp,profile=builtin` 및 `CpuCfsQuota`를 보고한다. `.dockerignore` 빌드 입력과 이 표기를 검사하는 코드를 보완했다. 운영 루트 디스크와 모델 디스크는 서로 다른 ext4 파일시스템이며 `--root-data-uuid`와 `--models-uuid`를 지정한 사전검사로 명시적으로 검증해야 한다. 운영 서버 설정·토큰·모델 매니페스트는 저장소에 포함하지 않는다.
