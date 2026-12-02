import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { getHistory } from '../services/api'
import type { GenerationRecord } from '../types'

export interface ReusedPrompt {
  record: GenerationRecord
  /** The prompt without the quality prefix the Studio adds in front of it. */
  prompt: string
}

interface Props {
  /** Quality prefixes to cut off the saved prompts, e.g. the current "masterpiece, best quality, ..." */
  prefixes: string[]
  /** Checkpoints that can be selected right now, to tell whether "with settings" can be applied. */
  checkpoints: string[]
  onClose: () => void
  /** Prompt text only; the current negative prompt and settings stay. */
  onUsePrompt: (item: ReusedPrompt) => void
  /** Prompt plus negative prompt, checkpoint, seed, steps, cfg, sampler, size and LoRAs. */
  onUseSettings: (item: ReusedPrompt) => void
}

export function stripPrefix(text: string, prefixes: string[]): string {
  const trimmed = text.trim()
  for (const prefix of [...prefixes].sort((a, b) => b.length - a.length)) {
    const p = prefix.trim()
    if (p && trimmed.toLowerCase().startsWith(p.toLowerCase())) return trimmed.slice(p.length).replace(/^[\s,]+/, '')
  }
  return trimmed
}

function ago(iso: string): string {
  const t = new Date(iso.endsWith('Z') || /[+-]\d\d:\d\d$/.test(iso) ? iso : `${iso}Z`).getTime()
  if (Number.isNaN(t)) return ''
  const sec = Math.max(0, (Date.now() - t) / 1000)
  if (sec < 60) return '방금'
  if (sec < 3600) return `${Math.floor(sec / 60)}분 전`
  if (sec < 86400) return `${Math.floor(sec / 3600)}시간 전`
  return `${Math.floor(sec / 86400)}일 전`
}

function isVideo(url?: string | null) {
  return !!url && /\.(mp4|webm|mkv)$/i.test(url)
}

const shortModel = (m: string) => m.replace(/\.(safetensors|gguf|ckpt)$/i, '')

/** Searchable list of earlier prompts. Newest first, each prompt once. */
export default function PromptHistory({ prefixes, checkpoints, onClose, onUsePrompt, onUseSettings }: Props) {
  const [records, setRecords] = useState<GenerationRecord[] | null>(null)
  const [error, setError] = useState('')
  const [query, setQuery] = useState('')
  const searchRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    getHistory(300)
      .then(setRecords)
      .catch((e) => setError(e instanceof Error ? e.message : '기록을 불러오지 못했습니다.'))
    searchRef.current?.focus()
  }, [])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  // One entry per distinct prompt (the newest run of it); videos and empty prompts are left out.
  const items = useMemo<ReusedPrompt[]>(() => {
    const seen = new Set<string>()
    const out: ReusedPrompt[] = []
    for (const record of records ?? []) {
      if (record.media_type === 'video' || isVideo(record.image_path)) continue
      const prompt = stripPrefix(record.prompt ?? '', prefixes)
      const key = prompt.toLowerCase().replace(/\s+/g, ' ')
      if (!key || seen.has(key)) continue
      seen.add(key)
      out.push({ record, prompt })
    }
    return out
  }, [records, prefixes])

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase()
    return q ? items.filter((i) => i.prompt.toLowerCase().includes(q)) : items
  }, [items, query])

  return createPortal(
    <div className="fixed inset-0 z-50 bg-black/70 grid place-items-center p-4" onClick={onClose}>
      <div className="card w-full max-w-xl flex flex-col gap-3 !p-4 max-h-[80vh]" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-2">
          <p className="text-sm font-semibold">프롬프트 기록</p>
          <span className="text-xs text-neutral-500">{items.length}개</span>
          <button className="ml-auto chip" onClick={onClose}>닫기</button>
        </div>
        <input
          ref={searchRef}
          id="prompt-history-search"
          className="field"
          placeholder="기록에서 검색 (예: school uniform)"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
        />
        <div className="overflow-y-auto min-h-0 space-y-1.5 pr-1">
          {error && <p className="text-xs text-red-300">{error}</p>}
          {!error && records === null && <p className="text-xs text-neutral-500">불러오는 중...</p>}
          {records !== null && shown.length === 0 && (
            <p className="text-xs text-neutral-500">{query ? '검색 결과가 없습니다.' : '아직 기록이 없습니다.'}</p>
          )}
          {shown.map((item) => {
            const r = item.record
            const canSettings = checkpoints.includes(r.model)
            return (
              <div key={r.id} className="flex gap-3 p-2 rounded-xl border border-neutral-800 hover:border-neutral-600 bg-neutral-900/50">
                {r.image_path && !isVideo(r.image_path) ? (
                  <img src={r.image_path} alt="" className="w-14 h-14 rounded-lg object-cover shrink-0" loading="lazy" />
                ) : (
                  <div className="w-14 h-14 rounded-lg bg-neutral-800 shrink-0 grid place-items-center text-neutral-600 text-xs">
                    {r.status === 'failed' ? '실패' : r.status === 'cancelled' ? '취소' : '—'}
                  </div>
                )}
                <div className="min-w-0 flex-1">
                  <p className="text-sm line-clamp-2 break-words">{item.prompt}</p>
                  <p className="mt-1 text-[11px] text-neutral-500 truncate tabular-nums">
                    #{r.id} · {shortModel(r.model)} · {r.width}×{r.height} · {ago(r.created_at)}
                  </p>
                  <div className="mt-1.5 flex gap-2">
                    <button className="chip" onClick={() => onUsePrompt(item)}>프롬프트 쓰기</button>
                    <button
                      className="chip disabled:opacity-40"
                      disabled={!canSettings}
                      title={canSettings ? '체크포인트, 시드, 스텝, CFG, 크기, LoRA까지 같이 불러옵니다' : '지금 선택할 수 없는 모델이라 설정은 불러올 수 없습니다'}
                      onClick={() => onUseSettings(item)}
                    >
                      설정까지 쓰기
                    </button>
                  </div>
                </div>
              </div>
            )
          })}
        </div>
      </div>
    </div>,
    document.body,
  )
}
