# 포털 UI 빌드

`static/app.css`와 `templates/ui/icons.html`은 여기서 생성해 **결과물을 커밋**합니다.
AI 서버와 포털 이미지에는 Node, npm, CDN이 필요하지 않습니다.

## 다시 빌드 (개발 PC)

```bash
cd services/portal/ui
npm ci --ignore-scripts
npm run build
```

- 색·간격·컴포넌트: `app.css`
- 아이콘 추가: `build.mjs`의 `ICONS`에 한 줄 추가 후 템플릿에서 `{{ icon('이름') }}`
- 템플릿이나 `static/*.js`에 새 클래스를 쓰면 다시 빌드해야 CSS에 포함됩니다.

## 선택 이유

기획서 5장의 A안(Jinja2 + HTMX 유지, Tailwind + 컴포넌트 계층 + Lucide)을 택했습니다.

- 백엔드·Controller·권한 경계를 그대로 두고 화면만 바꿉니다. SPA(B안)는 새 API와 인증 처리,
  두 번째 렌더링 계층이 필요해 사용권 정책을 우회할 면이 늘어납니다.
- 서버 CPU(Ivy Bridge)에서 아무것도 빌드하지 않습니다.
- CSP(`script-src 'self'; style-src 'self'`)를 완화하지 않습니다. 인라인 스타일·스크립트와
  외부 CDN이 없습니다.
- 화면 전환은 `static/shell.js`가 본문만 교체합니다. 포털 페이지가 아닌 응답(인증 만료 등)은
  일반 이동으로 되돌립니다. 실시간 갱신은 기존 HTMX 폴링을 사용합니다. 예외는 GPU 작업 로그
  스트림입니다: 단방향·지속 출력이라 `static/gpu-log.js`가 EventSource(SSE)를 쓰고, nginx에
  버퍼 없는 스트림 location이 있습니다.

지원 브라우저는 Tailwind 4 기준(Chrome/Edge 111+, Safari 16.4+, Firefox 128+)입니다.
