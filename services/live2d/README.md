# Live2D Studio

브라우저에서 도는 정적 WebGL2 Live2D 뷰어입니다. GPU와 서버 측 코드가 없으므로 GPU 정책에 넣지 않고,
포털에는 `cpu_service` 카드로만 표시합니다.

- 소스: [l2l2l4/langcore-live2d-studio](https://github.com/l2l2l4/langcore-live2d-studio) `haneul` 브랜치,
  커밋 `0e39ff8dfb6cbd2b573742d3edd8df8ecb5da83f`. 원본 [Misakago/langcore-live2d-studio](https://github.com/Misakago/langcore-live2d-studio)
  (코드 AGPL-3.0)에 동아리 캐릭터 「하늘」 팩을 더한 포크입니다. 수정한 소스는 포크에 공개되어 있습니다.
- 그림 라이선스: 원본 캐릭터(LangCore 등)는 CC BY-NC-ND 4.0이며 수정하지 않았습니다. 「하늘」 그림은 제작자 소유입니다.
- 빌드: `node:24-bookworm-slim`(Node 24.24.0)에서 `npm ci --ignore-scripts`와 `npm run build`(tsc + Vite) 후,
  portal-proxy와 같은 `nginx:stable-alpine` 이미지에서 `dist/`(약 44MB, MediaPipe 모델 36MB 포함)를 서비스합니다.
  런타임에는 외부 CDN 호출이 없습니다.
- 실행: uid 101, 읽기 전용 루트, `/tmp` tmpfs만 쓰기, `cap_drop: ALL`, 128MiB · 0.5 CPU, `127.0.0.1:8196`에서만 대기합니다.

## 접속 경로

```
브라우저 → Cloudflare → NPM(192.168.50.8, Authentik forward auth) → 게이트웨이 192.168.50.14:8092
  (server_name live2d.gnuvil.org, GPU 사용권 검사 없음) → 127.0.0.1:8196
```

게이트웨이는 `X-Authentik-Uid` 헤더가 없는 요청과 GET·HEAD 이외의 요청을 거절합니다.
웹캠 얼굴 추적과 마이크 립싱크는 HTTPS 출처에서만 동작합니다.

## 배포 (운영자)

VM에서 저장소 루트를 기준으로 실행합니다. 빌드 단계는 GitHub와 npm 레지스트리에 접속하고
`node` 이미지(약 80MB)를 내려받습니다.

```sh
sudo docker compose --profile live2d build live2d
sudo docker compose --profile live2d up -d live2d
curl -fsS http://127.0.0.1:8196/healthz
```

`restart: "no"`이므로 VM을 재부팅한 뒤에는 `up -d`를 다시 실행합니다. 게이트웨이 설정은 portal role의
`member-gateway-builtin.conf.j2`에 들어 있으므로 Playbook 적용(또는 같은 내용 반영 후 `nginx -t`와 reload)이 필요합니다.

NPM과 DNS:

- 프록시 호스트 `live2d.gnuvil.org` → `http://192.168.50.14:8092`, SSL, ai-studio와 같은 Authentik forward auth
- DNS `live2d.gnuvil.org` 레코드

## 업데이트

포크에 새 커밋을 올린 뒤 `compose.yaml`의 `LIVE2D_COMMIT`와 이미지 태그, `Dockerfile`의 기본값을
같은 커밋으로 바꾸고 다시 빌드합니다. 변경 가능한 브랜치 이름으로 빌드하지 않습니다.
