# PolyStrata · Gemma 4 시험 운영

기존 Strata(Qwen4) 및 llama.cpp와 독립적인 GPU 서비스. 포털에 표시되며 기존 사용권·인증을 적용한다.
CUDA 12.9.1, SM70, AVX floor, PolyStrata [013e729](https://github.com/simplexai-labs/PolyStrata/commit/013e7298ae9de41b4fa4c7204567c0bd74a28b42).
이 버전은 Gemma SWA 복원 수정 포함. 실제 V100 및 Ivy Bridge 실행은 미검증. MMQ 외부 의존성 없이 upstream 기본 prompt 경로로 먼저 검증한다.
초기 32K, 1 slot, 700 MiB reserve, 2 GiB conversation cache, 8 CPU threads, MTP off.
가용 RAM 32 GiB 미만에서는 신청/시작을 거부한다. 모델과 MTP 파일은 모두 검증하고 MTP는 opt-in.
Vision 미지원. 다른 GPU 서비스와 동시 실행 금지.

## AI VM에서 운영자 실행

배포할 checkout/release를 확인한다. 모델 라이선스 및 디스크 공간을 확인하고 다음 파일을 기존 모델 디렉터리에 다운로드한다.
준비 전 GPU 사용권을 반납한다. 모델 파일은 UID 65534가 읽을 수 있도록 유지한다.

```bash
DIR=/srv/ai-data/models/llamacpp/private/gemma4-uncensored
BASE=https://huggingface.co/HauhauCS/Gemma4-26B-A4B-QAT-Uncensored-HauhauCS-Balanced-MTP/resolve/f9093662a2e7ae0503f637088bc96f77a1a70c83
sudo install -d -m 0755 "$DIR"
while read -r hash file; do
  sudo curl -fL --retry 3 -C - "$BASE/$file" -o "$DIR/$file" || exit 1
  sudo chmod 0644 "$DIR/$file"
done < services/polystrata/model.sha256
(cd "$DIR" && sha256sum -c /absolute/path/to/release/services/polystrata/model.sha256)
sudo POLYSTRATA_JOBS=12 make build SERVICE=polystrata
sudo python3 -B scripts/polystrata.py
```

포털 배포 전 /etc/gnuvil-ai/portal.env에 `POLYSTRATA_PORTAL_KEY=/etc/gnuvil-ai/polystrata/api-key`를 추가한다.
기존 키 설정은 유지한다. 승인된 배포 방식으로 Controller와 portal 이미지를 갱신하고 portal/portal-proxy를 재생성한다.
외부 인증 프록시가 /polystrata/v1/chat/completions의 4 MiB 요청 및 SSE를 허용하도록 설정한다.
포털에서 PolyStrata 사용권을 신청하고 /polystrata/ 링크를 연다. 기존 Strata UI를 재사용하며 모델 제어 API는 공개하지 않는다.
호스트 API는 127.0.0.1:8093에만 바인딩하며 별도 API key를 사용한다.

```bash
curl -fsS http://127.0.0.1:8093/health
sudo docker compose --profile polystrata logs --tail 100 polystrata
nvidia-smi
```

GPU 반환, 인증 및 사용권 거부, 스트리밍, 한국어, tool calling, 반복 출력, SIGILL/OOM을 검사한다.
MTP는 사용권을 반납한 후 preset.json의 mtp를 true로 변경하고 prepare를 다시 실행한다.
Draft 호환성은 실제 추론으로 확인하며 실패하면 mtp=false로 복구한다.
컨텍스트 확장 시 portal health의 max_context도 동일하게 변경해야 한다. 128K/256K와 KV streaming은 아직 검증하지 않았다.
엔진 dependency의 upstream requirements는 고정되어 있으나 aiohttp 전이 의존성 lock 및 실기 빌드 검증은 남아 있다.
`make validate test` 및 Docker Compose config를 배포 전 수행한다. 모델·이미지·비밀·실제 VM 변경은 이 PR에 포함하지 않는다.
