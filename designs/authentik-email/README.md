# authentik 이메일 템플릿

`custom-templates/`에는 비밀번호 재설정과 이메일 인증용 HTML 및 같은 이름의 텍스트 템플릿이 있다. `user.name`이 있으면 표시 이름을 사용하고 없으면 이름 없이 인사한다. 표시 이름이 실명이라는 보장은 없다. 버튼과 텍스트 링크에는 이메일 단계에서 제공하는 `url`을 사용한다. 링크 유효 시간은 `expires|timeuntil`로 표시하며, 표시는 한국어로 고정하며 값은 렌더링 시점과 토큰 만료 설정에 따른다. 시안의 30분은 예시다. 로고는 `https://gnuvil.org/assets/logo.png`를 사용한다.

## 적용 전 확인과 절차

아래는 운영자가 authentik 호스트에서 수행할 절차이며, 이 저장소에서 실행하거나 원격 authentik에 적용한 결과가 아니다. 호스트의 관리자 권한 및 authentik 관리자 권한이 필요하다.

1. 설치된 authentik 버전, Compose 파일 위치, `custom-templates` 바인드 마운트와 worker의 파일 읽기 권한을 확인한다. 공식 문서는 Compose 파일 옆의 `custom-templates`를 사용한다. 실제 배포가 다르면 현재 구성을 먼저 확인한다.
2. 이 디렉터리의 HTML과 TXT 네 파일을 기존 파일을 덮어쓰지 않도록 확인한 후 해당 `custom-templates`에 복사한다. 같은 이름의 TXT 파일을 이용한 멀티파트 메일은 authentik 2024.2 이상에서 지원된다.
3. authentik 관리자 화면에서 해당 Email stage의 Template을 비밀번호 재설정은 `gnuvil-password-reset.html`, 이메일 인증은 `gnuvil-email-verification.html`로 설정한다. 각 stage의 제목도 용도에 맞게 설정한다. 템플릿이 보이지 않으면 마운트, 파일 권한 및 worker 로그를 확인한다.
4. 테스트 계정으로 각 흐름을 실제 진행해 표시 이름이 있는 경우와 없는 경우, HTML과 텍스트 본문, 이미지, 링크와 토큰 만료를 확인한다. 이메일 인증이 사용자 생성 전이라면 flow에 제공되는 값도 확인한다. 메일 프로그램에서 외부 이미지가 차단될 수 있으므로 로고 없이도 메시지가 이해되는지 확인한다.

참고: [authentik Email stage](https://docs.goauthentik.io/add-secure-apps/flows-stages/stages/email/), [2025.6 버전 문서](https://version-2025-6.goauthentik.io/docs/add-secure-apps/flows-stages/stages/email/).
