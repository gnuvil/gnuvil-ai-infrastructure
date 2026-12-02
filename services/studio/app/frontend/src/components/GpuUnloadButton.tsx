import { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { getMe, getQueueSnapshot, unloadGpu, type GpuUnloadResult } from '../services/api'

const gb = (mb: number | null) => (mb == null ? '-' : `${(mb / 1024).toFixed(1)}GB`)

function describe(r: GpuUnloadResult): string {
  if (r.status === 'scheduled') return `작업 ${r.waiting_jobs}개가 끝나면 VRAM을 비웁니다.`
  const stopped = r.cancelled.length ? ` (작업 ${r.cancelled.length}개 중단)` : ''
  return `VRAM ${gb(r.vram_before_mb)} → ${gb(r.vram_after_mb)}로 비웠습니다${stopped}.`
}

/** Header button that unloads ComfyUI's models from the GPU. Shown only to accounts the server allows. */
export default function GpuUnloadButton({ online, onDone }: { online: boolean; onDone: () => void }) {
  const [allowed, setAllowed] = useState(false)
  const [open, setOpen] = useState(false)
  const [busyJobs, setBusyJobs] = useState(0)
  const [running, setRunning] = useState(false)
  const [toast, setToast] = useState('')

  useEffect(() => {
    getMe().then((me) => setAllowed(me.can_unload_gpu)).catch(() => setAllowed(false))
  }, [])

  useEffect(() => {
    if (!toast) return
    const t = setTimeout(() => setToast(''), 5000)
    return () => clearTimeout(t)
  }, [toast])

  if (!allowed || !online) return toast ? <Toast text={toast} /> : null

  const openDialog = async () => {
    const q = await getQueueSnapshot().catch(() => ({ current: null, queued: [] as number[] }))
    // The running job also stays in `queued` until it finishes.
    setBusyJobs(new Set([...(q.current != null ? [q.current] : []), ...q.queued]).size)
    setOpen(true)
  }

  const run = async (stopJobs: boolean) => {
    setRunning(true)
    try {
      setToast(describe(await unloadGpu(stopJobs)))
      setOpen(false)
      onDone()
    } catch (e) {
      setToast(e instanceof Error ? e.message : 'VRAM을 비우지 못했습니다.')
    } finally {
      setRunning(false)
    }
  }

  return (
    <>
      <button className="chip" onClick={() => void openDialog()} title="ComfyUI 모델을 GPU에서 내립니다">
        VRAM 비우기
      </button>

      {open && createPortal(
        <div className="fixed inset-0 z-50 bg-black/70 grid place-items-center p-4" onClick={() => !running && setOpen(false)}>
          <div className="card w-full max-w-sm space-y-3" onClick={(e) => e.stopPropagation()}>
            <p className="text-sm font-semibold">GPU에서 모델을 내릴까요?</p>
            <p className="text-xs text-neutral-400">
              ComfyUI에 올라간 모델을 모두 내려 VRAM과 서버 메모리를 비웁니다. 다음 생성은 모델을 다시 불러오느라 몇 분 걸립니다.
            </p>
            {busyJobs > 0 && (
              <p className="text-xs text-amber-300">
                지금 생성 중이거나 기다리는 작업이 {busyJobs}개 있습니다. 끝난 뒤 비우거나, 모든 사람의 작업을 중단하고 바로 비울 수 있습니다.
              </p>
            )}
            <div className="flex flex-wrap justify-end gap-2 pt-1">
              <button className="chip" disabled={running} onClick={() => setOpen(false)}>취소</button>
              {busyJobs > 0 && (
                <button
                  className="text-xs px-3 py-1.5 rounded-full bg-red-600 text-white hover:bg-red-500 disabled:opacity-50"
                  disabled={running}
                  onClick={() => void run(true)}
                >
                  작업 중단하고 지금 비우기
                </button>
              )}
              <button className="btn-primary text-xs px-3 py-1.5 rounded-full disabled:opacity-50" disabled={running} onClick={() => void run(false)}>
                {running ? '비우는 중...' : busyJobs > 0 ? '작업 끝나면 비우기' : '비우기'}
              </button>
            </div>
          </div>
        </div>,
        // The header uses backdrop-filter, which would trap `fixed` children inside it.
        document.body,
      )}
      {toast && <Toast text={toast} />}
    </>
  )
}

function Toast({ text }: { text: string }) {
  return createPortal(
    <div className="fixed bottom-6 left-1/2 -translate-x-1/2 z-50 card !py-2 !px-4 text-sm shadow-2xl">{text}</div>,
    document.body,
  )
}
