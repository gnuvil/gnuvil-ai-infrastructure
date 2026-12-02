import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { cancelGeneration, getQueueDetail, type QueueDetail, type QueueJob } from '../services/api'

const shortModel = (m: string) => m.replace(/\.(safetensors|gguf|ckpt)$/i, '')

function waited(sec: number | null, now: number): string {
  if (!sec) return ''
  const s = Math.max(0, Math.round(now / 1000 - sec))
  if (s < 60) return `${s}초 전`
  if (s < 3600) return `${Math.floor(s / 60)}분 전`
  return `${Math.floor(s / 3600)}시간 전`
}

/** Header button with the number of jobs in the queue; opens the full queue with cancel buttons. */
export default function QueueButton({ online }: { online: boolean }) {
  const [open, setOpen] = useState(false)
  const [detail, setDetail] = useState<QueueDetail | null>(null)
  const [error, setError] = useState('')
  const [now, setNow] = useState(() => Date.now())
  const [armed, setArmed] = useState<number | null>(null) // someone else's job waiting for a second click
  const [busyId, setBusyId] = useState<number | null>(null)
  // Rows move up when a job above them finishes. While the pointer is over the list it stays as it is,
  // so a click always lands on the row you were aiming at.
  const frozen = useRef(false)

  const refresh = useCallback(() => {
    getQueueDetail()
      .then((d) => {
        if (frozen.current) return
        setDetail(d)
        setError('')
      })
      .catch((e) => setError(e instanceof Error ? e.message : '대기열을 불러오지 못했습니다.'))
  }, [])

  // Slow poll for the number on the button, fast while the list is open.
  useEffect(() => {
    if (!online) {
      setDetail(null)
      return
    }
    refresh()
    const t = setInterval(refresh, open ? 3000 : 6000)
    return () => clearInterval(t)
  }, [online, open, refresh])

  useEffect(() => {
    if (!open) return
    const tick = setInterval(() => setNow(Date.now()), 1000)
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    window.addEventListener('keydown', onKey)
    return () => {
      clearInterval(tick)
      window.removeEventListener('keydown', onKey)
    }
  }, [open])

  useEffect(() => {
    if (armed === null) return
    const t = setTimeout(() => setArmed(null), 6000)
    return () => clearTimeout(t)
  }, [armed])

  if (!online) return null
  const jobs = detail?.jobs ?? []
  const mine = jobs.filter((j) => j.mine).length

  const cancel = async (job: QueueJob) => {
    // Cancelling your own job is one click; someone else's (operator accounts only) needs a second.
    if (!job.mine && armed !== job.id) {
      setArmed(job.id)
      return
    }
    setArmed(null)
    setBusyId(job.id)
    try {
      await cancelGeneration(job.id)
    } catch (e) {
      setError(e instanceof Error ? e.message : '취소하지 못했습니다.')
    } finally {
      setBusyId(null)
      frozen.current = false
      refresh()
    }
  }

  return (
    <>
      <button className="chip" onClick={() => setOpen(true)} title="Studio 대기열 보기">
        대기열{jobs.length > 0 ? ` ${jobs.length}` : ''}
        {mine > 0 && <span className="ml-1 text-violet-300">· 내 {mine}</span>}
      </button>

      {open &&
        createPortal(
          <div className="fixed inset-0 z-50 bg-black/70 grid place-items-center p-4" onClick={() => setOpen(false)}>
            <div className="card w-full max-w-lg flex flex-col gap-3 !p-4 max-h-[80vh]" onClick={(e) => e.stopPropagation()}>
              <div className="flex items-center gap-2">
                <p className="text-sm font-semibold">대기열</p>
                <span className="text-xs text-neutral-500">
                  {jobs.length === 0 ? '비어 있음' : `${jobs.length}개`}
                </span>
                <button className="ml-auto chip" onClick={() => setOpen(false)}>닫기</button>
              </div>

              {error && <p className="text-xs text-red-300">{error}</p>}
              {detail === null && !error && <p className="text-xs text-neutral-500">불러오는 중...</p>}
              {detail !== null && jobs.length === 0 && (
                <p className="text-xs text-neutral-500">지금 만들고 있거나 기다리는 요청이 없습니다.</p>
              )}

              <div
                className="overflow-y-auto min-h-0 space-y-1.5 pr-1"
                onMouseEnter={() => (frozen.current = true)}
                onMouseLeave={() => {
                  frozen.current = false
                  refresh()
                }}
              >
                {jobs.map((job) => (
                  <div
                    key={job.id}
                    className={`flex gap-3 p-2.5 rounded-xl border bg-neutral-900/50 ${job.mine ? 'border-violet-500/40' : 'border-neutral-800'}`}
                  >
                    <div className="shrink-0 w-16 text-center">
                      <span
                        className={`inline-block text-[11px] px-2 py-0.5 rounded-full border ${
                          job.state === 'running'
                            ? 'border-violet-500/40 bg-violet-500/10 text-violet-200'
                            : 'border-neutral-700 bg-neutral-900 text-neutral-400'
                        }`}
                      >
                        {job.state === 'running' ? '생성 중' : `${job.position}번째`}
                      </span>
                      <p className="mt-1 text-[11px] text-neutral-500 tabular-nums">#{job.id}</p>
                    </div>
                    <div className="min-w-0 flex-1">
                      <p className="text-sm line-clamp-2 break-words">{job.prompt || '(프롬프트 없음)'}</p>
                      <p className="mt-1 text-[11px] text-neutral-500 truncate">
                        {job.mine ? '내 요청' : job.owner_name ?? '보낸 사람 알 수 없음'}
                        {job.model ? ` · ${shortModel(job.model)}` : ''}
                        {job.submitted_at ? ` · ${waited(job.submitted_at, now)}` : ''}
                      </p>
                    </div>
                    {job.can_cancel && (
                      <button
                        className={`shrink-0 self-center text-xs px-3 py-1.5 rounded-full disabled:opacity-50 ${
                          armed === job.id ? 'bg-red-600 text-white hover:bg-red-500' : 'chip'
                        }`}
                        disabled={busyId === job.id}
                        onClick={() => void cancel(job)}
                        title={job.mine ? '이 요청을 취소합니다' : '다른 사람의 요청입니다. 운영자 계정이라 취소할 수 있습니다'}
                      >
                        {busyId === job.id ? '취소 중...' : armed === job.id ? '정말 취소' : '취소'}
                      </button>
                    )}
                  </div>
                ))}
              </div>

              {detail?.comfy && detail.comfy.running + detail.comfy.pending > jobs.length && (
                <p className="text-[11px] text-neutral-500">
                  ComfyUI에는 Studio 밖에서 들어온 작업도 있습니다 (실행 {detail.comfy.running} · 대기 {detail.comfy.pending}).
                </p>
              )}
              {detail && !detail.viewer.name && (
                <p className="text-[11px] text-neutral-500">로그인 정보가 확인되지 않아 보낸 사람이 있는 요청은 취소할 수 없습니다.</p>
              )}
            </div>
          </div>,
          document.body,
        )}
    </>
  )
}
