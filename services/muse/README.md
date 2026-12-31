# Muse Glimmer 1.5 30B

GNUVIL AI Lab의 단독 GPU 서비스다. V100 PCIe 16 GiB 한 장에서 Qwen4와 번갈아 사용한다.
기존 Strata 제공자는 그대로 둔다. 포털에서 Muse 사용권이 준비되면 개인 키로
`https://ai.gnuvil.org/api/muse/v1`의 `GET /models`, `POST /chat/completions`를 호출한다.
ZCode에서는 OpenAI Chat Completions, 모델 ID `muse-glimmer`, 입력 형식 텍스트를 선택한다.
262,144토큰에는 시스템 지시, 도구 정의와 결과, 추론 및 출력이 모두 포함된다.

## 빌드 및 배포

- AI VM의 Docker 권한이 있는 운영자가 이 저장소 루트에서
  `bash services/muse/build.sh /absolute/path/to/lapilli-v100`을 실행한다.
  [포팅 소스](https://github.com/darkirt/lapilli-v100/tree/5f754e37a12122bdf0db37418db910295886147b)의 깨끗한 체크아웃이 필요하다.
  CUDA 12.9.1, SM70, 최대 16개 빌드 작업으로 제한한다. 호스트 CUDA를 변경하지 않는다.
  Ivy Bridge에서 AVX2, FMA를 요구하는 컴파일 옵션을 추가하지 않는다.
- [모델](https://huggingface.co/florian862-art/Muse-Glimmer-1.5-30B-STQ-Basalt/tree/096ff30a3aaa20442b585d613026d3c4b778af8f)의
  `Muse-Glimmer-1.5-30B-STQ-3.00bpw-Attn3.50.basalt`를 사용한다.
  VM에서 root로 마운트와 공간을 확인하고 `/srv/ai-data/muse/model.basalt`에 배치한다.
  소유자는 root, 그룹은 65534, 모드는 0440이다. SHA-256은
  `5331df43e820378e271b54d5f964c0a4f6859ce45cc21c9a21c9a3fdf40182ed`다.
- VM root가 `/etc/gnuvil-ai/muse/api-key`에 독립 난수 키를 준비한다(32바이트 이상을 hex로 저장, root:65534, 0440).
  포털의 `/etc/gnuvil-ai/portal.env`에는 경로만 `MUSE_PORTAL_KEY=/etc/gnuvil-ai/muse/api-key`로 지정한다.
  `/run/gnuvil-muse`는 65534:65534, 0700이며 tmpfiles로 유지한다.
  포털, 프록시와 컨트롤러를 동일한 버전으로 배포한다. 서비스 시작은 사용권 스케줄러가 담당한다.

## 캐시와 검증

NVFP4 KV, DFlash2 spec 16, MUSE_AFFINE=0을 사용한다. Dockerfile에서 Muse가 엔진에
4,096토큰 간격의 중간 체크포인트를 요청하도록 한다. 공통 시스템 지시문 뒤에 작업별 정보가
달라져도 엔진이 일치하는 토큰 접두부를 재사용할 수 있다. 체크포인트 수와 메모리는 제한된다.
캐시는 프로세스 메모리에만 존재한다. 모델 전환이나 컨테이너 종료 뒤에는 다시 채워야 한다.

개발 환경의 저장소 루트에서 일반 사용자로 `uv run --project tests python scripts/validate.py`와
`uv run --project tests python -m unittest discover -s tests`를 실행한다.
VM의 Muse 사용권이 준비된 동안 운영자는 `curl -fsS http://127.0.0.1:8094/health`로
로드 상태를 확인하고 root로 `curl --unix-socket /run/gnuvil-muse/lifecycle.sock http://localhost/state`를 조회한다.
동일한 시스템 지시문과 다른 작업을 두 세션에 보내고 두 번째 usage의 cached_tokens,
첫 토큰 지연, 답변 내용을 대조한다. 사용권이 없는 회원의 모델 조회는 403이어야 한다.

ZCode가 도구와 프로젝트 메모리 경로를 함께 보낼 때 첫 시스템 메시지의
`# Session-specific guidance`부터를 두 번째 시스템 메시지로 분리한다.
도구 정의가 공통 접두부에 들어가며 프로젝트별 지시문과 메모리 경로는 해당 요청에 그대로 남는다.
다른 도구 구성, 지시문, 날짜 또는 클라이언트 포맷에서는 캐시 적중량이 달라질 수 있다.
