# 빚다 (bitda) — 그림 한 장을 3D 캐릭터로

캐릭터 일러스트 한 장을 올리면 배경 분리 → 3D 형태 → 텍스처 → 자동 리깅 → 미리보기 렌더까지 한 번에 만든다.
GPU 사용권(lease)으로 켜지는 웹 서비스이며 `https://bitda.gnuvil.org`에서 사용권을 가진 회원만 접속한다.
한 번에 한 작업만 V100에서 실행하고, 회원당 진행 중 작업은 3개까지 대기열에 올릴 수 있다.

| 단계 | 모델 / 도구 | env | V100 실측 (고품질) |
|---|---|---|---|
| 배경 분리 | BiRefNet (MIT), 투명 PNG는 그대로 사용 | `mva` | 수 초 |
| 형태 빚기 | Hunyuan3D 2.1 shape, 저RAM 로더(mmap + GPU fp16 직접 구성) | `hy21` | 약 5.3분, VRAM 8.7 GB |
| 형태 빚기 (다각도) | 옆·뒤 그림이 있으면 Hunyuan3D-2mv(1.1B), 가중치를 GPU로 바로 읽는 저RAM 로더 | `hy20` | 약 2.5분, VRAM 7 GB |
| 색 입히기 | Hunyuan3D-Paint 2.0 + 애니 ESRGAN 업스케일 + 옆·뒤 색 보정 + 원화 정면 투영 + 팔레트 가드 + GPU 버텍스 인페인트 | `hy20` | 약 3.5–4분, VRAM 7.3 GB |
| 뼈대 심기 | SkinTokens/TokenRig (MIT), 실패 시 토큰 4096·빔 4로 재시도 | `skt` | 약 2.5–3분, VRAM 5.5 GB |
| 치마 보정 (선택) | Blender 가중치 확산 | `hy21` | 1분 이내 |
| 미리보기 | Blender Cycles CPU, 4방향 + 고품질은 확대 컷 | `hy21` | 25초–1분 |

품질 프리셋: 표준(steps 30, octree 384, 면 4만, 약 10분), 고품질(steps 50, octree 512, 면 10만, 약 13분).
GPU 단계마다 모델을 새로 읽으므로(단계당 약 70초) 시간의 3분의 1가량은 로딩이다.
팔레트 가드: 다시점 모델이 원화에 없는 색(예: 검은 머리 끝의 주황색)을 지어내면 그 텍셀을 지우고 메시 이웃 색으로 다시 채운다.
색 보정: 다시점 모델은 원화에 없는 옆·뒤를 원화보다 따뜻하고 진하게 칠하는 경향이 있다(회색 고양이가 갈회색으로). 옆·뒤 시점을 원화의 주요 색과 맞춰 밝기대별 색 틀어짐과 무채색 계열의 과한 채도를 한 번에 되돌린다. 밝기(음영·무늬)는 그대로 둔다.
결과: `model.glb`(리깅됨), `textured.glb`, `shape.glb`(텍스처 없음), 미리보기, 다시점 텍스처, 배경 지운 원본.

## 다각도 입력

정면 그림은 필수, 같은 캐릭터의 왼쪽 옆모습(얼굴이 그림 왼쪽을 향함)·뒷모습·오른쪽 옆모습(얼굴이 오른쪽을 향함)은 선택이다.
하나라도 있으면 형태는 Hunyuan3D-2mv가 여러 시점을 함께 보고 만들고, 텍스처는 정면처럼 각 그림을 같은 방향에서 본
메시 윤곽에 맞춰(겹침 0.75 이상일 때) 그대로 입힌다. 3면도 한 장에서 잘라 올려도 되며, 그림 옆의 떨어진 조각은
배경 분리 때 지운다. 그림끼리 옷·머리가 다르면 그 차이가 그대로 남는다.

## 라이선스

Hunyuan3D 2.1 / Paint 2.0은 Tencent Hunyuan 3D Community License다. 이 라이선스의 적용 지역에서 대한민국이 제외되어
있음을 알고, 동아리 운영진 결정(2026-12-07)에 따라 **비상업·동아리 내부 전용**으로 쓴다. 외부 공개나 상업 이용으로
바꿀 때는 형태 단계를 TripoSG(MIT)로, 텍스처를 MV-Adapter(Apache-2.0)로 바꾸는 것을 먼저 검토한다.
3D 뷰어는 `@google/model-viewer` 4.4.0(Apache-2.0, 이미지 빌드 때 해시로 고정)이다.

## 구성

- `app/` — aiohttp 웹 앱(업로드·대기열·다운로드)과 워커. 단계마다 별도 프로세스로 실행하므로 단계가 끝나면 VRAM과 RAM이 모두 반환된다.
- `pipeline/` — Phase 0에서 검증한 단계 스크립트. 데이터 볼륨의 env로 실행한다.
- `setup/`, `setup-data.sh` — env 빌드와 가중치 내려받기. env·저장소·가중치는 `/srv/ai-data/bitda`에 두고 서비스는 읽기 전용으로 마운트한다.
- 작업 결과: `/srv/ai-data/outputs/bitda/<작업 ID>/` (job.json, 업로드, 단계별 결과, 로그). 회원은 자기 작업만 본다.

수명주기 계약(`/run/gnuvil-bitda/lifecycle.sock`)은 다른 GPU 서비스와 같다. 진행 중이거나 대기 중인 작업이 있으면
`busy`이고, `drain {"hold": true}` 뒤에는 새 작업과 이어하기를 받지 않으며 대기 작업은 시작하지 않는다(실행 중 작업만 마저 진행).
컨테이너가 멈추면 실행 중 단계를 끝내고 작업을 `일시정지`로 표시한다. 다음 사용권에서 주인이 `이어하기`를 누르면
끝난 단계는 건너뛰고 남은 단계부터 계속한다.

## 설치 (AI VM, 운영자)

Phase 0에서 이미 env와 가중치가 준비된 서버는 폴더만 확인하면 된다. 새 서버는 `--build`로 env(약 1–2시간,
빌드 스레드 16, RAM 11 GB)를 만들고 가중치(약 30 GB)를 받는다. GPU 사용권이 없는 시간에 실행한다.

```sh
cd /opt/gnuvil-ai
sudo services/bitda/setup-data.sh            # 폴더만 (이미 준비된 서버)
sudo services/bitda/setup-data.sh --build    # 새 서버: env 빌드 + 가중치
sudo make build SERVICE=bitda
```

신원 토큰과 게이트웨이:

1. `/etc/gnuvil-ai/bitda-identity-token`에 무작위 토큰(32자 이상)을 넣는다. 소유 root, 그룹 1000, 0440 (Ansible은 빈 파일만 만든다).
2. `/etc/gnuvil-ai/builtin-gpu-identity-map.conf`에 `bitda.gnuvil.org "<같은 토큰>";` 줄을 추가하고 게이트웨이를 다시 읽힌다.
3. DNS `bitda.gnuvil.org`와 NPM 프록시 호스트(→ `192.168.50.14:8092`, Authentik forward auth)를 다른 GPU 호스트와 같게 만든다.
4. 사용권이 없는 시간에 controller와 portal을 재시작해 새 GPU 정책과 포털 카드를 읽힌다.

## 확인

```sh
curl --fail http://127.0.0.1:8195/api/health
sudo curl --silent --unix-socket /run/gnuvil-bitda/lifecycle.sock http://bitda/state
```

잘 나오는 입력: 전신 정면, 팔을 몸에서 띄운 A포즈, 몸에 붙는 옷. 팔이 몸통에 붙은 그림은 3D에서도 팔이 붙어 나오고,
넓은 소매·긴 치마는 뭉치거나 걸을 때 늘어난다. 등 뒤 텍스처는 모델이 추정한다.
