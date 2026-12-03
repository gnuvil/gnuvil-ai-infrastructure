import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { getCivitaiInstall, installCivitai, searchCivitai, type CivitaiInstall, type CivitaiItem } from '../services/api'

interface Props {
  onClose: () => void
  /** A LoRA file appeared on the server: reload the LoRA list. */
  onInstalled: () => Promise<void> | void
  /** Add the LoRA to the selection (and its trigger words to the prompt). */
  onApply: (loraName: string, triggerWords: string[]) => void
}

const BASES = [
  { value: 'noobai', label: 'NoobAI 호환 (Illustrious·NoobAI)' },
  { value: 'sdxl', label: 'SDXL 1.0' },
  { value: 'all', label: '전체' },
]
const SORTS = [
  { value: 'downloads', label: '다운로드순' },
  { value: 'rating', label: '평점순' },
  { value: 'newest', label: '최신순' },
]

const compact = (n: number) => (n >= 10000 ? `${Math.round(n / 1000)}k` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n))

/** Search Civitai LoRAs, install one (operator accounts) and apply it. */
export default function CivitaiPanel({ onClose, onInstalled, onApply }: Props) {
  const [query, setQuery] = useState('')
  const [base, setBase] = useState('noobai')
  const [sort, setSort] = useState('downloads')
  const [items, setItems] = useState<CivitaiItem[]>([])
  const [cursor, setCursor] = useState<string | null>(null)
  const [canInstall, setCanInstall] = useState(false)
  const [hasToken, setHasToken] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [installs, setInstalls] = useState<Record<number, CivitaiInstall>>({})
  const searchRef = useRef<HTMLInputElement>(null)

  const run = useCallback(
    async (more = false) => {
      setLoading(true)
      setError('')
      try {
        const res = await searchCivitai(query, base, sort, more ? cursor : null)
        setItems((prev) => (more ? [...prev, ...res.items] : res.items))
        setCursor(res.next_cursor)
        setCanInstall(res.can_install)
        setHasToken(res.has_token)
      } catch (e) {
        setError(e instanceof Error ? e.message : 'Civitai 검색에 실패했습니다.')
      } finally {
        setLoading(false)
      }
    },
    [query, base, sort, cursor],
  )

  // first page on open and whenever the filters change
  useEffect(() => {
    void run(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [base, sort])

  useEffect(() => {
    searchRef.current?.focus()
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const install = async (item: CivitaiItem) => {
    setInstalls((s) => ({ ...s, [item.version_id]: { install_id: null, state: 'queued', installed_as: '' } }))
    try {
      let status = await installCivitai(item.version_id)
      setInstalls((s) => ({ ...s, [item.version_id]: status }))
      while (status.install_id && (status.state === 'queued' || status.state === 'downloading' || status.state === 'verifying')) {
        await new Promise((r) => setTimeout(r, 1000))
        status = await getCivitaiInstall(status.install_id)
        setInstalls((s) => ({ ...s, [item.version_id]: status }))
      }
      if (status.state === 'done') {
        await onInstalled()
        setItems((prev) => prev.map((it) => (it.version_id === item.version_id ? { ...it, installed_as: status.installed_as } : it)))
      }
    } catch (e) {
      setInstalls((s) => ({
        ...s,
        [item.version_id]: { install_id: null, state: 'error', installed_as: '', error: e instanceof Error ? e.message : '설치하지 못했습니다.' },
      }))
    }
  }

  return createPortal(
    <div className="fixed inset-0 z-50 bg-black/70 grid place-items-center p-4" onClick={onClose}>
      <div className="card w-full max-w-4xl flex flex-col gap-3 !p-4 max-h-[88vh]" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center gap-2">
          <p className="text-sm font-semibold">Civitai에서 LoRA 검색</p>
          <button className="ml-auto chip" onClick={onClose}>닫기</button>
        </div>

        <form
          className="flex flex-wrap gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            void run(false)
          }}
        >
          <input
            ref={searchRef}
            id="civitai-search"
            className="field flex-1 min-w-48"
            placeholder="캐릭터, 화풍, 의상… (영어)"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
          <select id="civitai-base" className="field !w-auto" value={base} onChange={(e) => setBase(e.target.value)}>
            {BASES.map((b) => (
              <option key={b.value} value={b.value}>{b.label}</option>
            ))}
          </select>
          <select id="civitai-sort" className="field !w-auto" value={sort} onChange={(e) => setSort(e.target.value)}>
            {SORTS.map((s) => (
              <option key={s.value} value={s.value}>{s.label}</option>
            ))}
          </select>
          <button className="btn-primary rounded-xl px-4 text-sm" disabled={loading}>검색</button>
        </form>

        <p className="text-[11px] text-neutral-500">
          NSFW, 미성년 묘사, 실존 인물로 표시된 LoRA는 보이지 않습니다.{' '}
          {canInstall ? '설치한 LoRA는 서버의 모든 사용자가 함께 씁니다.' : '설치는 운영자 계정만 할 수 있고, 설치된 LoRA는 누구나 적용할 수 있습니다.'}
          {canInstall && !hasToken && ' 서버에 Civitai API 키가 없어서, 로그인이 필요한 LoRA는 받을 수 없습니다.'}
        </p>
        {error && <p className="text-xs text-red-300">{error}</p>}

        <div className="overflow-y-auto min-h-0 pr-1">
          {!loading && items.length === 0 && !error && <p className="text-xs text-neutral-500">결과가 없습니다.</p>}
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-3">
            {items.map((item) => {
              const st = installs[item.version_id]
              const busy = st && (st.state === 'queued' || st.state === 'downloading' || st.state === 'verifying')
              const pct = st?.total ? Math.min(100, Math.round(((st.bytes ?? 0) / st.total) * 100)) : 0
              return (
                <div key={item.version_id} className="min-w-0 flex flex-col rounded-xl border border-neutral-800 bg-neutral-900/50 overflow-hidden">
                  <a href={item.url} target="_blank" rel="noreferrer" className="block aspect-[3/4] bg-neutral-800" title="Civitai에서 보기">
                    {item.thumbnail ? (
                      <img src={item.thumbnail} alt="" loading="lazy" className="w-full h-full object-cover" />
                    ) : (
                      <div className="w-full h-full grid place-items-center text-xs text-neutral-600">미리보기 없음</div>
                    )}
                  </a>
                  <div className="p-2 flex flex-col gap-1.5 flex-1">
                    <p className="text-xs font-medium line-clamp-2 break-words" title={item.name}>{item.name}</p>
                    <p className="text-[11px] text-neutral-500 truncate">
                      {item.base_model} · ⬇ {compact(item.downloads)} · {item.size_mb}MB
                    </p>
                    {item.trained_words.length > 0 && (
                      <p className="text-[11px] text-violet-300/90 line-clamp-2 break-words" title={item.trained_words.join(', ')}>
                        {item.trained_words.slice(0, 3).join(', ')}
                      </p>
                    )}
                    <div className="mt-auto pt-1">
                      {item.installed_as ? (
                        <button className="btn-primary w-full rounded-lg py-1 text-xs" onClick={() => onApply(item.installed_as!, item.trained_words)}>
                          적용
                        </button>
                      ) : busy ? (
                        <div className="space-y-1">
                          <div className="progress-track">
                            <div className="progress-fill" style={{ width: `${Math.max(4, pct)}%` }} />
                          </div>
                          <p className="text-[11px] text-neutral-400 tabular-nums">
                            {st.state === 'verifying' ? '확인 중…' : st.state === 'queued' ? '대기 중…' : `받는 중 ${pct}%`}
                          </p>
                        </div>
                      ) : canInstall ? (
                        <button className="chip w-full justify-center" onClick={() => void install(item)}>
                          설치 ({item.size_mb}MB)
                        </button>
                      ) : (
                        <button className="chip w-full justify-center opacity-50" disabled title="운영자 계정만 설치할 수 있습니다">
                          설치는 운영자만
                        </button>
                      )}
                      {st?.state === 'error' && <p className="mt-1 text-[11px] text-red-300 break-words">{st.error}</p>}
                    </div>
                  </div>
                </div>
              )
            })}
          </div>
          {loading && <p className="mt-3 text-xs text-neutral-500">불러오는 중…</p>}
          {!loading && cursor && items.length > 0 && (
            <div className="mt-3 flex justify-center">
              <button className="chip" onClick={() => void run(true)}>더 보기</button>
            </div>
          )}
        </div>
      </div>
    </div>,
    document.body,
  )
}
