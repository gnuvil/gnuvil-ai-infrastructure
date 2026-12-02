# Image AI Studio (Local Image AI Studio 서버판)

채팅형 이미지·영상 생성 UI(React)와 FastAPI 백엔드를 한 컨테이너로 묶은 CPU 전용 서비스다. 생성은 같은 Compose 프로젝트의 `comfyui` 서비스(GPU)에 HTTP/WebSocket으로 맡긴다. GPU·Docker 소켓은 연결하지 않는다.

- 소스: `app/`은 Local Image AI Studio 커밋 `96301e2`의 스냅숏이다(LLM 에이전트·스토리보드·자동 마스크 제외). 이미지 태그도 이 커밋으로 고정한다.
- Studio의 호스트 포트는 `192.168.50.14:8190`에 바인딩되며 Portal 링크는 `https://ai-studio.gnuvil.org`를 가리킨다. Studio 자체는 인증을 제공하지 않는다. **배포 전에** PVE 방화벽에서 AI VM TCP 8190에 대한 NPM(`192.168.50.8`)의 접근만 허용하고 다른 출발지는 차단한다. NPM에서 해당 도메인을 `192.168.50.14:8190`으로 연결하고 Authentik Forward Auth, 회원 그룹 접근 제어와 WebSocket을 구성한다. NPM 경유 접근 및 비신뢰 호스트의 직접 접근 차단을 모두 확인한다. 이 저장소 변경만으로 방화벽이나 Authentik 연동이 완료되는 것은 아니다.
- GPU 정책에서 `comfyui` 그룹의 동반 서비스(`companions: [studio]`)라 ComfyUI와 함께 켜지고 꺼진다. 포털의 두 카드가 같은 그룹을 제어한다. Controller는 호스트 전용 Unix Socket으로 Studio의 대기·실행·후처리 및 변경 요청을 먼저 확인하고 신규 변경 요청을 차단한 다음 ComfyUI를 drain한다. 어느 쪽이 바쁘거나 확인되지 않으면 종료하지 않고 이미 drain한 서비스를 resume한다.

## 갤러리

헤더의 **갤러리**에서 Studio로 만든 결과를 이미지/영상별로 보고 지울 수 있다. 삭제하면 생성 기록(DB), Studio 결과 폴더의 파일, ComfyUI 출력 폴더의 원본(영상 구간·인페인트 중간 파일 포함)이 함께 지워지며 되돌릴 수 없다. 생성 중인 작업은 지울 수 없다. ComfyUI 화면에서 직접 만든 파일은 대상이 아니다.

## 업스케일

결과 카드의 **🔍 2배 업스케일 / 4배**, 또는 첨부한 이미지 옆의 같은 버튼으로 이미지를 키운다(`POST /api/upscale`, `GET /api/upscale_models`). 원본은 그대로 두고 새 결과를 만들며, 일반 작업처럼 대기열에 들어간다. ESRGAN 계열 모델(ComfyUI `models/upscale_models`)로 키운 뒤 요청 배율에 맞게 Lanczos로 줄인다. 애니메이션 모델이 있으면 기본으로 쓴다. 결과가 4096px를 넘으면 거절한다(832×1216의 4배는 안 되고 2배는 된다). 모델이 없으면 버튼이 보이지 않는다.

- 모델 받기: `sudo sh services/studio/fetch-upscale-models.sh` (Real-ESRGAN 애니메이션 x4, 약 18MB, BSD-3) 또는 `--general`(일반 사진용 x4, 약 67MB 추가). GitHub 공식 릴리스에서 받고 바이트 크기를 확인한다. 이후 ComfyUI를 재시작한다.

## 태그 자동완성

프롬프트 입력창에서 영어 태그를 치면 Danbooru 태그 후보가 뜬다(Tab/클릭 선택, ↑↓ 이동, Esc). 목록 파일이 없으면 기능만 꺼진다.

- 목록 받기: `sudo sh services/studio/fetch-danbooru-tags.sh` (a1111-sd-webui-tagcomplete의 `danbooru.csv`, MIT, 커밋 고정, 약 3.5MB, Git blob 해시 확인). Studio가 목록을 메모리에 캐시하므로 받은 뒤 Studio를 재시작한다.

## 데이터 경로

| 호스트 | 컨테이너 | 용도 |
| --- | --- | --- |
| `/srv/ai-data/state/studio` | `/data/state` | `app.db`(생성 기록·캐릭터), `uploads/`, `danbooru_tags.csv`(태그 자동완성, 없으면 기능만 꺼짐) |
| `/srv/ai-data/outputs/studio` | `/data/outputs` | 결과 이미지·영상 (ComfyUI `/view`로 받아 저장) |
| `/srv/ai-data/models/comfyui/loras` | `/models/loras` (ro) | LoRA 정보(트리거 후보) |
| `/srv/ai-data/outputs/comfyui` | `/comfyui-output` | 누락 결과 복구, 갤러리 삭제 시 ComfyUI 원본까지 삭제 |

## ComfyUI 쪽 변경 (같은 브랜치)

- 커스텀 노드 5개를 커밋 고정으로 이미지에 포함하고 허용 목록에 추가: ComfyUI-GGUF(Qwen 20B·Wan 14B GGUF), ComfyUI_IPAdapter_plus, ComfyUI-Impact-Pack/Subpack(얼굴·손 디테일러), comfyui_controlnet_aux(DWPose, TorchScript 모델 사용 → onnxruntime 불필요). 이미지 태그 `0d0e105-cu126-studio1`.
- Python 의존성은 `services/comfyui/uv.lock`에 추가. ultralytics가 끌어오는 polars는 AVX2 런타임 대신 `polars-runtime-compat`로 교체(Ivy Bridge 대응).
- 모델 폴더 9개를 읽기 전용으로 마운트: loras, vae, controlnet, ipadapter, clip_vision, ultralytics, diffusion_models, text_encoders, frame_interpolation.
- `gnuvil_lifecycle`, GPU 정책, 포트, 프로필은 그대로다.

## 배포 (AI VM, root)

```
cd /opt/gnuvil-ai && git pull
sudo sh services/studio/setup-data.sh
# Ansible portal role로 /run/gnuvil-studio를 준비하고 Controller 설정을 갱신한다.
# 모델 복사 (root 소유, 0644): /srv/ai-data/models/comfyui/<폴더>/
#   얼굴·손 YOLO(.pt)는 ultralytics/bbox/ 에 넣고, 파일 이름을
#   /srv/ai-data/state/comfyui/user/default/ComfyUI-Impact-Subpack/model-whitelist.txt 에 한 줄씩 추가
# (선택) 태그 CSV: /srv/ai-data/state/studio/danbooru_tags.csv (소유자 1000)
sudo make build SERVICE=comfyui
sudo docker compose --profile comfyui build studio
# 작업이 없고 안전한 종료가 확인된 경우에만 관련 서비스를 갱신한다.
sudo make switch SERVICE=comfyui
# ComfyUI를 켜면 studio도 같이 켜진다 (포털 카드 둘 중 아무거나)
sudo make status
```

## 검증 순서 (아직 실제 VM에서 실행하지 않음)

1. ComfyUI 로그에서 커스텀 노드 5개가 `Import failed` 없이 로드되는지 확인한다. 특히 ultralytics/polars/opencv가 Ivy Bridge에서 `Illegal instruction` 없이 import되는지 본다.
2. 인증된 접근 경로를 구성한 후 왼쪽 GPU 칸에 Tesla V100이 표시되는지(ComfyUI `/system_stats` 경유) 확인한다.
3. txt2img 1장 → 얼굴·손 디테일러 1건 → Qwen Image 1장(20B GGUF, V100에서 FP16 경로 확인) → Wan2.2 5B 영상 1건 → 프레임 보간 1건.
4. ControlNet openpose 미리보기 1회(첫 실행 시 DWPose 가중치가 `state/comfyui/controlnet_aux`로 내려받아짐 — 컨테이너 외부 접속 필요).
5. 생성 중 포털의 ComfyUI 종료가 거부되고, 유휴 상태에서 종료한 뒤 Studio에서 생성하면 안내 오류가 나오는지 확인한다.
