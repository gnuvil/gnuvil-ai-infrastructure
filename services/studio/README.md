# Image AI Studio (Local Image AI Studio 서버판)

채팅형 이미지·영상 생성 UI(React)와 FastAPI 백엔드를 한 컨테이너로 묶은 CPU 전용 서비스다. 생성은 같은 Compose 프로젝트의 `comfyui` 서비스(GPU)에 HTTP/WebSocket으로 맡긴다. GPU·Docker 소켓은 연결하지 않는다.

- 소스: `app/`은 Local Image AI Studio 커밋 `96301e2`의 스냅숏이다(LLM 에이전트·스토리보드·자동 마스크 제외). 이미지 태그도 이 커밋으로 고정한다.
- Studio의 호스트 포트는 `192.168.50.14:8190`에 바인딩되며 Portal 링크는 `https://ai-studio.gnuvil.org`를 가리킨다. Studio 자체는 인증을 제공하지 않는다. **배포 전에** PVE 방화벽에서 AI VM TCP 8190에 대한 NPM(`192.168.50.8`)의 접근만 허용하고 다른 출발지는 차단한다. NPM에서 해당 도메인을 `192.168.50.14:8190`으로 연결하고 Authentik Forward Auth, 회원 그룹 접근 제어와 WebSocket을 구성한다. NPM 경유 접근 및 비신뢰 호스트의 직접 접근 차단을 모두 확인한다. 이 저장소 변경만으로 방화벽이나 Authentik 연동이 완료되는 것은 아니다.
- GPU 정책에서 `comfyui` 그룹의 동반 서비스(`companions: [studio]`)라 ComfyUI와 함께 켜지고 꺼진다. 포털의 두 카드가 같은 그룹을 제어한다. Controller는 호스트 전용 Unix Socket으로 Studio의 대기·실행·후처리 및 변경 요청을 먼저 확인하고 신규 변경 요청을 차단한 다음 ComfyUI를 drain한다. 어느 쪽이 바쁘거나 확인되지 않으면 종료하지 않고 이미 drain한 서비스를 resume한다.

## 갤러리

헤더의 **갤러리**에서 Studio로 만든 결과를 이미지/영상별로 보고 지울 수 있다. 삭제하면 생성 기록(DB), Studio 결과 폴더의 파일, ComfyUI 출력 폴더의 원본(영상 구간·인페인트 중간 파일 포함)이 함께 지워지며 되돌릴 수 없다. 생성 중인 작업은 지울 수 없다. ComfyUI 화면에서 직접 만든 파일은 대상이 아니다.

## 프롬프트 기록과 배치 생성

- 입력창 왼쪽 **🕘**를 누르면 이전에 만든 프롬프트가 최신순으로 나온다(같은 프롬프트는 한 번만, 영상 제외). 검색할 수 있고, Studio가 앞에 붙인 품질 접두어는 잘라서 보여 준다. **프롬프트 쓰기**는 입력창에 프롬프트만 채우고, **설정까지 쓰기**는 네거티브 프롬프트·체크포인트·시드·스텝·CFG·샘플러·크기·LoRA까지 불러온다(지금 선택할 수 없는 모델이면 비활성). 기록은 Studio 서버의 생성 기록(DB)이라 갤러리와 같이 모든 사용자의 것이 보인다.
- 생성 버튼 옆 **− N장 +**로 한 번에 최대 8장을 요청한다. 한 장마다 별도 작업으로 대기열에 들어가 한 장씩 차례로 만들어지고(대기열은 모두가 같이 쓴다), 프롬프트 말풍선은 하나만 남는다. 시드를 비워 두면 장마다 무작위, 고정하면 시드·시드+1·시드+2…로 서로 다른 그림이 나온다. 영상과 Qwen에서는 숨겨진다.
## Qwen-Image 편집

Qwen-Image 카드에서 **Qwen-Image 사용**을 켜고 이미지를 첨부하면 Qwen-Image-Edit 2511로 말로 고친다(`sudo sh services/studio/fetch-qwen-image.sh`). Lightning LoRA가 있으면 **빠른 편집**이 기본으로 켜져 왼쪽 스텝·CFG 대신 4스텝·CFG 1로 돌고(V100 실측 약 2분, 처음 불러올 때 약 4분), 끄면 설정한 값으로 돈다(20스텝·CFG 4면 10분 넘게 걸림). API `POST /api/qwen_edit`도 `fast`(기본 true)로 같은 규칙을 따른다. Edit는 unet과 인코더만 약 22GB라 RAM이 넉넉한 VM에서만 쓴다. 편집할 그림을 첨부하면 입력창 위에 **Qwen 참고 그림** 칸이 생겨 그림을 2장 더 넣을 수 있다(첨부한 그림이 Picture 1, 추가한 순서대로 Picture 2·3). 프롬프트에서는 번호로 부르고, 2번 그림에 사람이 있으면 그 사람까지 그려 넣는 경우가 있으니 사람은 한 명뿐이라고 적는다. 2026-12-17 V100에서 `Put the red knit sweater from Picture 2 on the girl in Picture 1`은 소녀를 한 명 더 그렸고, `Replace the black shirt of the girl in Picture 1 with the red cable-knit sweater from Picture 2. There is only one person: the girl from Picture 1. Do not add the person from Picture 2.`는 옷만 바꿨다(그림 2장, 4스텝에 약 4분 30초~5분). API는 `refs`(파일, 여러 개) 또는 `ref_generation_ids`(쉼표 구분 생성 번호)를 받는다. 무검열(abliterated) 인코더가 있으면 `STUDIO_GPU_ADMINS` 계정만 그것을 쓴다.

운영자(`STUDIO_GPU_ADMINS`)에게는 **NSFW 병합 모델로 편집** 체크박스가 더 보인다(`sudo sh services/studio/fetch-qwen-image.sh --operator-merge`, 12.2GB). Phr00t의 Qwen-Rapid-AIO NSFW v19를 Novice25가 GGUF로 바꾼 파일로, Lightning과 NSFW LoRA가 이미 섞여 있어 4스텝·CFG 1·euler_ancestral/beta·모델 기본 shift(1.15)로 돌고 빠른 편집 LoRA는 붙이지 않는다. 제작자는 편집 일관성은 v19, 프롬프트 준수는 v23을 권하고, v21부터는 실사 쪽으로 기운다고 적었다. 파일 이름에 `rapid-aio`나 `nsfw`가 들어간 모델은 일반 텍스트→이미지·편집 모델로 고르지 않으며, 회원이 API로 `merge=true`를 보내면 403이다. 실존 인물 사진을 성적으로 바꾸는 것은 범죄(성폭력처벌법 14조의2)이므로 회원에게 열지 않는다.

## VRAM 비우기 (운영자 전용)

헤더의 **VRAM 비우기**는 ComfyUI에 올라간 모델을 모두 내려 VRAM과 서버 메모리를 비운다(`POST /api/gpu/unload`, ComfyUI `/free`). Studio는 `LOCAL_AI_IDLE_FREE_SECONDS=0`으로 모델을 계속 올려 두므로, 큰 작업 전이나 VM 메모리 보호가 걱정될 때 쓴다.

- `STUDIO_GPU_ADMINS`(쉼표 구분, 기본 `121214`)에 있는 Authentik 사용자 이름만 버튼이 보이고 API도 허용된다. 사용자는 신뢰된 Proxy가 넘긴 `X-authentik-*` 헤더로만 판단하며(`scripts/identity.py`), 확인되지 않거나 목록이 비면 모두 403이다.
- 작업이 없으면 바로 비운다. 생성 중이거나 대기 중인 작업이 있으면 "끝나면 비우기"(지금 작업이 끝난 뒤 ComfyUI가 내림) 또는 "작업 중단하고 지금 비우기"(Studio의 모든 작업을 취소하고 ComfyUI 대기열을 비우고 중단)를 고른다. 누가 언제 실행했는지는 Studio 로그에 `GPU unload by ...`로 남는다.

## 대기열 보기와 요청 취소

헤더의 **대기열 N**을 누르면 Studio가 만들고 있거나 기다리는 요청이 순서대로 나온다(생성 중 / n번째, 프롬프트, 모델, 보낸 사람, 얼마 전에 보냈는지). 3초마다 갱신되고, 포인터를 목록 위에 두면 클릭이 엉뚱한 행에 가지 않도록 멈춘다. ComfyUI에 Studio 밖에서 들어온 작업이 더 있으면 아래에 알려 준다(`GET /api/queue/detail`).

- **취소 권한:** 내가 보낸 요청은 한 번 눌러 취소하고, 운영자 계정(`STUDIO_GPU_ADMINS`)은 모든 요청을 취소할 수 있다(남의 요청은 두 번 눌러 확정하며 로그에 `cancel of #N ... by operator`가 남는다). 보낸 사람이 있는 요청을 다른 사람이 취소하려 하면 `POST /api/cancel/{id}`가 403을 돌려준다. 보낸 사람을 알 수 없는 요청(예: VM 안에서 보낸 것)은 전과 같이 누구나 취소할 수 있다.
- 보낸 사람은 이름으로만 보여 주고 UID와 사용자 이름은 브라우저로 내보내지 않는다.

## 업스케일

결과 카드의 **🔍 2배 업스케일 / 4배**, 또는 첨부한 이미지 옆의 같은 버튼으로 이미지를 키운다(`POST /api/upscale`, `GET /api/upscale_models`). 원본은 그대로 두고 새 결과를 만들며, 일반 작업처럼 대기열에 들어간다. ESRGAN 계열 모델(ComfyUI `models/upscale_models`)로 키운 뒤 요청 배율에 맞게 Lanczos로 줄인다. 애니메이션 모델이 있으면 기본으로 쓴다. 결과가 4096px를 넘으면 거절한다(832×1216의 4배는 안 되고 2배는 된다). 모델이 없으면 버튼이 보이지 않는다.

- 모델 받기: `sudo sh services/studio/fetch-upscale-models.sh` (Real-ESRGAN 애니메이션 x4, 약 18MB, BSD-3) 또는 `--general`(일반 사진용 x4, 약 67MB 추가). GitHub 공식 릴리스에서 받고 바이트 크기를 확인한다. 이후 ComfyUI를 재시작한다.

## 투명 배경

생성 옵션의 **투명 배경**을 켜면(`POST /api/generate`의 `"transparent_background": true`) 생성 워크플로 마지막(Hires Fix·디테일러 다음, 저장 직전)에 ComfyUI의 `GnuvilToonOutCutout` 노드가 붙어 캐릭터만 남긴 투명 PNG를 저장한다. 모델은 **ToonOut**(MIT): 애니메이션 캐릭터로 미세조정한 BiRefNet이라 머리카락 사이 틈과 테두리 번짐을 잘 처리한다. 노드는 `services/comfyui/gnuvil_toonout`에 있고 BiRefNet 코드(MIT)를 그대로 넣어 추가 패키지 없이 동작한다(ComfyUI 이미지 재빌드 불필요, 바인드 마운트 + 허용 목록). 평소엔 fp16으로 RAM에 있다가 자를 때만 ComfyUI에 VRAM을 비워 달라고 한 뒤 GPU에 올린다: V100에서 한 장 약 0.2초, VRAM 최대 약 1.6GB, ComfyUI 시작 후 첫 사용 때 디스크에서 읽는 데 약 20초. 일반 생성(txt2img)에만 적용되며, 잘라내는 방식이라 유리·연기 같은 반투명은 비치지 않는다. 모델은 `sudo sh services/studio/fetch-toonout.sh`로 `/srv/ai-data/models/comfyui/background_removal/`에 받는다(커밋 고정 + SHA-256 확인, 약 885MB). 노드나 모델이 없으면 이 옵션 요청은 503으로 거절한다.

## 태그 자동완성

프롬프트 입력창에서 영어 태그를 치면 Danbooru 태그 후보가 뜬다(Tab/클릭 선택, ↑↓ 이동, Esc). 목록 파일이 없으면 기능만 꺼진다.

- 목록 받기: `sudo sh services/studio/fetch-danbooru-tags.sh` (a1111-sd-webui-tagcomplete의 `danbooru.csv`, MIT, 커밋 고정, 약 3.5MB, Git blob 해시 확인). Studio가 목록을 메모리에 캐시하므로 받은 뒤 Studio를 재시작한다.

## Civitai LoRA 찾기

사이드바 LoRA 아래 **🔎 Civitai에서 LoRA 검색**에서 Civitai의 LoRA를 검색하고(NoobAI 호환 Illustrious·NoobAI / SDXL / 전체, 다운로드·평점·최신순), 서버에 있는 것은 **적용**(LoRA 선택 + 첫 트리거 단어를 프롬프트에 추가), 없는 것은 **설치**한다(`GET /api/civitai/search`, `POST /api/civitai/install`, `GET /api/civitai/installs/{id}`).

- 설치는 운영자 계정(`STUDIO_GPU_ADMINS`)만 한다. 받은 LoRA는 모든 사용자가 같이 쓰고 백업에도 들어간다.
- `.safetensors`만 받고, Civitai가 공개한 SHA-256과 다르면 버린다. 파일 하나 최대 1GB, 설치 후 여유 공간 5GB 이상일 때만 받는다. 한 번에 하나씩 받는다.
- NSFW와, Civitai가 미성년 묘사·실존 인물로 표시한 모델은 검색에서 빼고 설치도 거절한다(설치 때 모델 정보를 다시 읽어 확인). 썸네일은 안전 등급 이미지만 쓴다.
- 파일은 `/srv/ai-data/models/comfyui/loras/civitai/<이름>-<버전 id>.safetensors`(Studio의 유일한 쓰기 가능 모델 폴더)에 저장되고, ComfyUI에는 `civitai/<파일>`로 보인다. 옆에 출처·트리거 단어·해시·설치자를 적은 `.civitai.json`이 남는다.
- 많은 제작자가 로그인한 사용자에게만 다운로드를 허용한다. 그런 LoRA까지 받으려면 Civitai 계정 설정에서 API 키를 만들어 root가 `/etc/gnuvil-ai/civitai/token`(root:1000, 0640)에 넣는다. 매 요청마다 읽으므로 재시작은 필요 없다. 키는 Git에 넣지 않는다.

## 영상 모델 (빠른 모드)

텍스트→영상과 빠른 이미지→영상은 Wan 2.2 TI2V 5B를 쓴다. `sudo sh services/studio/fetch-wan-video.sh`가 GGUF 5B(Q8_0, 5.4GB)·umt5 인코더(Q5_K_M, 4.1GB)·Wan 2.2 VAE·RIFE 4.26을 리비전과 SHA-256을 고정해 받는다. `diffusion_models`에 `wan`과 `5b`가 들어간 `.gguf`가, `text_encoders`에 `umt5`가 들어간 `.gguf`가 있으면 Studio는 ComfyUI-GGUF 로더(`UnetLoaderGGUF`, `CLIPLoaderGGUF`)로 이것을 먼저 쓰고, 없으면 safetensors(`UNETLoader`, `CLIPLoader`)를 쓴다. 고화질 14B 경로(`fetch-wan-video-hq.sh`)도 umt5 GGUF 인코더를 먼저 쓴다. 고화질은 화면에서 직접 골랐을 때(`quality=high`)만 쓰며, `auto`는 빠른 모드다. 이어 붙이기(구간)는 빠른 모드도 지원한다: 앞 구간의 마지막 프레임을 다음 구간의 시작 이미지로 써서 5B는 최대 5구간(2초씩, 약 10초), 14B는 최대 3구간까지 잇는다. 2026-12-08 AI VM에서 480×704 81프레임 1건이 약 14분 걸렸고 스왑 4GB가 가득 찼기 때문이다. VM 메모리가 50GB가 된 뒤(2026-12-17)에는 같은 길이가 처음 5분 30초, 모델이 메모리에 남아 있으면 4분 32초였다.

2026-12-08 AI VM(V100 16GB, RAM 15GB)에서 fp16 5B(10GB)와 fp8 인코더(6.7GB)로 704×480 49프레임을 만들었을 때 샘플링은 2분이었지만 가중치를 올리는 동안 RAM이 스왑까지 차서 전체 24분이 걸렸고, 그동안 ComfyUI가 응답하지 않아 사용권 점검이 몇 분간 실패했다. GGUF 두 파일은 합쳐 9.5GB라 GPU에 함께 올라간다. `video.py`와 `workflow_service.py`는 이미지를 다시 빌드하지 않고 바꾸도록 `compose.yaml`에서 읽기 전용으로 덮어쓴다.

**동작 참고 영상(Wan 2.2 Fun 5B Control)**: `fetch-wan-video.sh --control`이 `Wan2.2-Fun-5B-Control-Q8_0.gguf`(5.4GB, 같은 umt5 인코더·Wan 2.2 VAE 사용)를 받는다. 영상 바의 **🕺 동작 참고 영상**에 영상을 올리면(200MB까지) Studio가 ffmpeg로 시작 시각부터 영상 길이만큼(최대 49프레임)만 잘라 같은 fps·크기로 맞춘 뒤 ComfyUI에 넘기고, 프레임마다 포즈(DWPose)·깊이(Depth Anything V2)·윤곽선(Canny)을 뽑아 `Wan22FunControlToVideo`에 넣는다. 선택한 이미지는 캐릭터 참고(`ref_image`)로 쓴다. 빠른 모드 1구간만 되고 끝 이미지와 같이 쓸 수 없다. ComfyUI는 영상 전체를 프레임으로 RAM에 올리므로 원본을 그대로 넘기지 않는다. 이 모델 이름에도 `wan`과 `5b`가 있어, Studio는 이름에 fun·vace·control·camera·animate가 든 Wan 변형을 빠른/14B 모델 후보에서 뺀다. 이 코드보다 먼저 설치하면 빠른 모드가 이 모델을 고르니 순서를 지킨다.

**동작 애니메이트(Wan 2.2 Animate 14B)**: `fetch-wan-video.sh --animate`가 `Wan2.2-Animate-14B-Q4_K_S.gguf`(10.6GB)·lightx2v I2V distill LoRA(0.74GB)·`clip_vision_h`(1.26GB)를 받는다(Wan 2.1 VAE는 고화질 모드 것을 쓴다). 참고 영상 종류에서 **애니메이트**를 고르면 선택한 이미지의 캐릭터가 참고 영상의 몸동작과 표정을 따라 한다. 프레임마다 DWPose 뼈대(몸·손)를 `pose_video`로, DWPose 얼굴 랜드마크로 잡은 정사각형 얼굴 영역(`SDPoseFaceBBoxes`→`CropByBBoxes`, 512px)을 `face_video`로 `WanAnimateToVideo`에 넣는다. 16fps, 최대 81프레임, 6스텝·CFG 1 고정이고 시작 이미지가 꼭 필요하다. Wan Animate 2(`animate-2` 이름)는 노드가 달라 고르지 않는다.

**동작 SCAIL-2**: `fetch-wan-video.sh --scail`이 `SCAIL-2-Q4_K_M.gguf`(10.9GB)·DPO LoRA(1.23GB)·`sam3.1_multiplex_fp16`(1.75GB, `checkpoints`)을 받는다. 참고 영상 종류에서 **SCAIL-2**를 고르면 뼈대 추출 없이 참고 영상 프레임을 그대로 `WanSCAILToVideo`의 `pose_video`로 넣는다. 대신 누가 움직이는 대상인지 알려 주려고 SAM 3이 참고 영상과 캐릭터 이미지에서 `human`을 찾아 `SCAIL2ColoredMask`로 색 마스크를 만든다(애니메이션 모드: 영상 마스크는 검은 배경, 이미지 마스크는 흰 배경). lightx2v LoRA 0.8, 6스텝·CFG 1·shift 5, 16fps, 최대 81프레임. SAM 3 체크포인트는 이미지 모델 목록(`/api/models`)에서 뺀다.

**동작 참고 영상 품질 메모 (2026-12-18 밤 테스트, V100)**: 애니 GIF 5종(손으로 볼 감싸며 웃기, 머리에 손 얹고 흔들기, 치비 통통 튀기, 허리 위 리듬 춤, 치비 3D 전신 춤)에서 SCAIL-2가 모두 동작을 따라 하고 캐릭터를 지켰다. Wan Animate는 얼굴 가까이 든 손을 뼈대로 잘못 읽었고, Fun 5B 포즈는 치비 그림체에서 뼈대를 못 찾았으며, 깊이는 참고 캐릭터의 실루엣(뿔 등)까지 베꼈다. 그래서 화면은 SCAIL-2를 먼저 고른다. 품질에 가장 큰 차이는 해상도였다: 704²(**고해상도**, `hd=true`)는 576²보다 선이 가늘고 손이 깔끔했으며 작은 얼룩이 사라졌다(3초 영상 약 300초 → 450~510초). 스텝 6→8, SCAIL-2 공식 설정(shift 1, LoRA 1.0)은 템플릿 설정(shift 5, LoRA 0.8)과 거의 같았다. SeedVR2 2배 업스케일은 선명해지지만 생성 때 생긴 흠은 그대로 남는다. 캐릭터 이미지의 구도(상반신/전신)를 참고 영상과 맞추면 얼굴이 훨씬 낫다. 참고 영상은 컷·휙 넘기는 전환·줌이 없는 한 장면이어야 한다(그런 GIF는 결과에도 번진 프레임과 뒷모습 전환이 그대로 나온다; ffmpeg `blurdetect` 값이 평소의 2배 가까이 튀는 프레임이 그런 전환이다).

**결과 나누기**: 영상 결과의 **🎞 GIF로 받기**/**🔁 왕복 GIF**(`/api/video_gif`, 기본 400px·12fps)와, 동작 참고 영상으로 만든 결과의 **🆚 원본과 나란히**(`/api/video_compare`, 참고 영상은 `outputs/motionref_<id>.mp4`로 남고 갤러리에서 지우면 같이 지워진다). 운영자는 `tuning` JSON으로 스텝·shift·LoRA 강도·해상도 등을 바꿔 시험할 수 있다(일반 회원은 403).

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
