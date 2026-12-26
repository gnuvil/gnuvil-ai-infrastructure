import { useEffect, useRef, useState, type CSSProperties } from 'react'
import {
  videoGenerate,
  getVideoModels,
  videoInterpolate,
  videoUpscale,
  videoGifUrl,
  videoCompareUrl,
  getUpscaleModels,
  upscaleImage,
  getLoraInfo,
  listCharacters,
  characterFromGeneration,
  cancelGeneration,
  controlnetGenerate,
  generateImage,
  getCheckpoints,
  getBboxDetectors,
  getClipVisions,
  getControlnets,
  getIpadapters,
  ipadapterGenerate,
  getGpuStatus,
  getHistory,
  getLoras,
  getQwenModels,
  getVaes,
  img2img,
  inpaint,
  preprocessCanny,
  preprocessOpenpose,
  preprocessDepth,
  qwenEdit,
  qwenGenerate,
  watchProgress,
} from './services/api'
import type { AppliedCharacter, Character, GenerationRecord, GpuStatus, LoRAConfig } from './types'
import type { LoraInfo, VideoControlType } from './services/api'
import MaskEditor from './components/MaskEditor'
import { randomCharacterPrompt, todaysCharacterPrompt } from './lib/randomCharacter'
import TagSuggestField from './components/TagSuggestField'
import CharacterPanel from './components/CharacterPanel'
import ApiDashboard from './components/ApiDashboard'
import DashboardButton from './components/DashboardButton'
import Gallery from './components/Gallery'
import PromptHistory, { type ReusedPrompt } from './components/PromptHistory'
import GpuUnloadButton from './components/GpuUnloadButton'
import QueueButton from './components/QueueButton'
import CivitaiPanel from './components/CivitaiPanel'

const SAMPLERS = ['euler', 'euler_ancestral', 'dpmpp_2m', 'dpmpp_sde', 'ddim', 'lcm']

const DEFAULT_PROMPT_PREFIX = 'masterpiece, best quality, newest, absurdres, highres,'
const DEFAULT_NEGATIVE_PROMPT =
  'worst quality, old, early, low quality, lowres, signature, username, logo, bad hands, mutated hands, mammal, anthro, furry, ambiguous form, feral, semi-anthro'

interface ChatMessage {
  id: string
  role: 'user' | 'ai'
  text?: string
  imageUrl?: string
  sourceImageUrl?: string
  generationId?: number
  aspect?: number
  status?: 'queued' | 'running' | 'done' | 'error' | 'cancelled' | 'note'
  note?: string
  progress?: {
    value: number
    max: number
    done?: number
    total?: number
    sampler?: [number, number] | null
    eta?: number | null
  }
  stage?: string
  elapsed?: number
  startedAt?: number
  segment?: [number, number] | null
  /** made from a motion-reference clip: the side-by-side download exists */
  motionRef?: boolean
  ahead?: number
  /** Batch id: AI cards that share it are drawn together in one bubble. */
  group?: string
}

type SourceImage =
  | { kind: 'upload'; file: File; previewUrl: string }
  | { kind: 'generation'; generationId: number; imageUrl: string }

function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.round(seconds))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

function isVideoUrl(url?: string | null): boolean {
  return !!url && /\.(mp4|webm|mkv)$/i.test(url)
}

/** Message id. crypto.randomUUID only exists on HTTPS/localhost, and the club server serves plain HTTP on the LAN. */
let idCounter = 0
function newId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  idCounter += 1
  return `m${Date.now().toString(36)}${idCounter}${Math.random().toString(36).slice(2, 8)}`
}

/** Overall sampling progress of a running message, 0-100. */
function genPercent(m: { progress?: { value: number; max: number; done?: number; total?: number } }): number {
  const p = m.progress
  if (!p) return 0
  if (p.total) return Math.min(100, Math.round(((p.done ?? 0) / p.total) * 100))
  return Math.min(100, Math.round((p.value / Math.max(1, p.max)) * 100))
}

function Chevron({ open }: { open: boolean }) {
  return (
    <svg viewBox="0 0 20 20" className={`w-4 h-4 transition-transform ${open ? 'rotate-180' : ''}`} fill="none" stroke="currentColor" strokeWidth={2}>
      <path d="M5 8l5 5 5-5" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  )
}

const EXAMPLE_PROMPTS = [
  '1girl, silver hair, school uniform, cherry blossoms, wind, smile',
  'scenery, night city, neon lights, rain, reflections, cinematic',
  '1boy, knight, armor, cape, castle, sunset, dramatic lighting',
  'chibi, cat ears, hoodie, cozy room, warm light',
]

/** Same rule as the old server-side merge: character tags first, then the request's tags without duplicates. */
function mergeCharacterTags(chars: Character[], prompt: string): string {
  const split = (t: string) => t.split(',').map((x) => x.trim()).filter(Boolean)
  const out: string[] = []
  const seen = new Set<string>()
  for (const c of chars)
    for (const t of split(c.tags))
      if (!seen.has(t.toLowerCase())) {
        out.push(t)
        seen.add(t.toLowerCase())
      }
  for (const t of split(prompt))
    if (!seen.has(t.toLowerCase())) {
      out.push(t)
      seen.add(t.toLowerCase())
    }
  return out.join(', ')
}

/** Recommended settings per checkpoint family (NoobAI-XL is v-prediction, Illustrious-XL is eps). */
function modelPreset(name: string) {
  const n = name.toLowerCase().replace(/[-_ .]/g, '')
  if (n.includes('noobai') && n.includes('vpred'))
    return { sampling: 'v_prediction', steps: 28, cfg: 5.0, sampler: 'euler', width: 832, height: 1216 }
  if (n.includes('illustrious'))
    return { sampling: 'eps', steps: 28, cfg: 6.0, sampler: 'euler_ancestral', width: 832, height: 1216 }
  return null
}

function App() {
  const [dashboardMode, setDashboardMode] = useState(false)
  const [galleryMode, setGalleryMode] = useState(false)
  const [checkpoints, setCheckpoints] = useState<string[]>([])
  const [checkpoint, setCheckpoint] = useState('')
  const [checkpointError, setCheckpointError] = useState<string | null>(null)

  const [prompt, setPrompt] = useState('')
  const [promptPrefix, setPromptPrefix] = useState(DEFAULT_PROMPT_PREFIX)
  const [negativePrompt, setNegativePrompt] = useState(DEFAULT_NEGATIVE_PROMPT)
  const [seed, setSeed] = useState('')
  const [steps, setSteps] = useState(28)
  const [cfg, setCfg] = useState(5.0)
  const [sampler, setSampler] = useState('euler')
  const [width, setWidth] = useState(1024)
  const [height, setHeight] = useState(1024)
  const [sampling, setSampling] = useState('v_prediction')
  const [denoise, setDenoise] = useState(0.6)
  const [maskBlur, setMaskBlur] = useState(16)
  const [inpaintMode, setInpaintMode] = useState<'auto' | 'keep' | 'fill'>('auto')

  const [availableLoras, setAvailableLoras] = useState<string[]>([])
  const [availableVaes, setAvailableVaes] = useState<string[]>([])
  const [selectedLoras, setSelectedLoras] = useState<LoRAConfig[]>([])
  const [vae, setVae] = useState('')

  const [hiresFix, setHiresFix] = useState(false)
  const [hiresScale, setHiresScale] = useState(1.5)
  const [hiresDenoise, setHiresDenoise] = useState(0.5)
  const [transparentBg, setTransparentBg] = useState(false)

  const [faceDetailer, setFaceDetailer] = useState(false)
  const [availableBbox, setAvailableBbox] = useState<string[]>([])
  const [faceModels, setFaceModels] = useState<string[]>([])
  const [faceDenoise, setFaceDenoise] = useState(0.4)

  const [ipOpen, setIpOpen] = useState(false)
  const [ipEnabled, setIpEnabled] = useState(false)
  const [availableIpadapters, setAvailableIpadapters] = useState<string[]>([])
  const [availableClipVisions, setAvailableClipVisions] = useState<string[]>([])
  const [ipModel, setIpModel] = useState('')
  const [clipVisionModel, setClipVisionModel] = useState('')
  const [ipWeight, setIpWeight] = useState(0.2)
  const [ipStart, setIpStart] = useState(0.0)
  const [ipEnd, setIpEnd] = useState(1.0)
  const [ipImage, setIpImage] = useState<{ file: File; previewUrl: string } | null>(null)
  const ipFileInputRef = useRef<HTMLInputElement>(null)

  const [sourceImage, setSourceImage] = useState<SourceImage | null>(null)
  const [maskBlob, setMaskBlob] = useState<Blob | null>(null)
  const [maskEditorOpen, setMaskEditorOpen] = useState(false)

  const [qwenOpen, setQwenOpen] = useState(false)
  const [qwenEnabled, setQwenEnabled] = useState(false)
  const [qwenAvailable, setQwenAvailable] = useState({ t2i: false, edit: false })
  const [availableQwenLoras, setAvailableQwenLoras] = useState<string[]>([])
  const [qwenSelectedLoras, setQwenSelectedLoras] = useState<LoRAConfig[]>([])
  // Lightning LoRA the server applies to edits when "빠른 편집" is on (null: not installed)
  const [qwenFast, setQwenFast] = useState<{ lora: string; steps: number } | null>(null)
  const [qwenFastEdit, setQwenFastEdit] = useState(true)
  // operator-only NSFW merge of the Edit model (null for members), and whether the next edit uses it
  const [qwenMerge, setQwenMerge] = useState<string | null>(null)
  const [qwenUseMerge, setQwenUseMerge] = useState(false)
  // Picture 2 and 3 of a Qwen edit (Picture 1 is the attached image being edited)
  const [qwenRefs, setQwenRefs] = useState<{ file: File; previewUrl: string }[]>([])

  const [controlnetOpen, setControlnetOpen] = useState(false)
  const [controlnetEnabled, setControlnetEnabled] = useState(false)
  const [availableControlnets, setAvailableControlnets] = useState<string[]>([])
  const [controlnetModel, setControlnetModel] = useState('')
  const [controlnetPreprocessor, setControlnetPreprocessor] = useState<'none' | 'canny' | 'openpose' | 'depth'>('canny')
  const [controlnetImage, setControlnetImage] = useState<{ file: File; previewUrl: string } | null>(null)
  const [cannyLow, setCannyLow] = useState(0.4)
  const [cannyHigh, setCannyHigh] = useState(0.8)
  const [cnStrength, setCnStrength] = useState(0.85)
  const [cnStart, setCnStart] = useState(0.0)
  const [cnEnd, setCnEnd] = useState(0.7)
  const [cannyPreviewUrl, setCannyPreviewUrl] = useState<string | null>(null)
  const [cannyPreviewLoading, setCannyPreviewLoading] = useState(false)
  const controlnetFileInputRef = useRef<HTMLInputElement>(null)

  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [characters, setCharacters] = useState<Character[]>([])
  const [activeCharacterIds, setActiveCharacterIds] = useState<number[]>([])
  const [characterOpen, setCharacterOpen] = useState(false)
  const [loraInfoOpen, setLoraInfoOpen] = useState<string | null>(null)
  const [loraInfos, setLoraInfos] = useState<Record<string, LoraInfo | 'loading' | 'error'>>({})
  const [clock, setClock] = useState(() => Date.now())
  const [videoSource, setVideoSource] = useState<{ generationId: number; imageUrl: string } | null>(null)
  // optional last frame: the clip ends on this image (first-last-frame, 14B only)
  const [videoEnd, setVideoEnd] = useState<{ generationId?: number; file?: File; imageUrl: string } | null>(null)
  // optional reference video: the clip follows its motion (Wan 2.2 Fun 5B Control)
  const [videoControl, setVideoControl] = useState<File | null>(null)
  const [videoControlType, setVideoControlType] = useState<VideoControlType>('pose')
  const [videoControlStart, setVideoControlStart] = useState(0)
  const [videoControlHd, setVideoControlHd] = useState(false)
  const [controlAvailable, setControlAvailable] = useState(false)
  const [animateAvailable, setAnimateAvailable] = useState(false)
  const [scailAvailable, setScailAvailable] = useState(false)
  const [videoLength, setVideoLength] = useState(49)
  const [videoQuality, setVideoQuality] = useState<'fast' | 'high'>('fast')
  const [hqAvailable, setHqAvailable] = useState(false)
  const [videoSegments, setVideoSegments] = useState(1)
  const [videoInterp, setVideoInterp] = useState(1)
  const [interpAvailable, setInterpAvailable] = useState(false)
  const [videoUpscaleAvailable, setVideoUpscaleAvailable] = useState(false)
  const [upscaleAvailable, setUpscaleAvailable] = useState(false)
  const [videoSteps, setVideoSteps] = useState(20)
  const [contextCrop, setContextCrop] = useState<'auto' | 'always' | 'off'>('auto')
  const [harmonize, setHarmonize] = useState(false)
  const [gpu, setGpu] = useState<GpuStatus | null>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)
  // "🕺 춤추게 하기" on an image result: pick a reference clip, then the image becomes the video source
  const danceInputRef = useRef<HTMLInputElement>(null)
  const dancePendingRef = useRef<{ generationId: number; imageUrl: string } | null>(null)

  const [historyOpen, setHistoryOpen] = useState(false)
  const [promptHistoryOpen, setPromptHistoryOpen] = useState(false)
  const [civitaiOpen, setCivitaiOpen] = useState(false)
  const [batchCount, setBatchCount] = useState(1)
  const [history, setHistory] = useState<GenerationRecord[]>([])
  const [historyLoading, setHistoryLoading] = useState(false)

  // ComfyUI is a switchable service on the server: load the model lists once on open and again each
  // time the GPU poll below sees ComfyUI come up. (No blind retry loop: it flooded the backend while off.)
  const comfyOnline = gpu !== null

  /** Switching models loads that model family's recommended settings (prediction type, size, sampler…). */
  function applyModelPreset(name: string) {
    const preset = modelPreset(name)
    if (!preset) return
    setSampling(preset.sampling)
    setSteps(preset.steps)
    setCfg(preset.cfg)
    setSampler(preset.sampler)
    setWidth(preset.width)
    setHeight(preset.height)
  }
  useEffect(() => {
    if (!comfyOnline && checkpoints.length > 0) return

    function loadAll() {
      getCheckpoints()
        .then((list) => {
          setCheckpoints(list)
          setCheckpointError(null)
          if (list.length > 0)
            setCheckpoint((prev) => {
              if (prev) return prev
              // NoobAI stays the default even though "Illustrious…" sorts first
              const pick = list.find((n) => /noobai.*vpred/i.test(n)) ?? list[0]
              applyModelPreset(pick)
              return pick
            })
        })
        .catch((e) => setCheckpointError(e.message))
      getLoras().then(setAvailableLoras).catch(() => setAvailableLoras([]))
      getVaes().then(setAvailableVaes).catch(() => setAvailableVaes([]))
      getControlnets()
        .then((list) => {
          setAvailableControlnets(list)
          if (list.length > 0) setControlnetModel((prev) => prev || list[0])
        })
        .catch(() => setAvailableControlnets([]))
      getBboxDetectors()
        .then((list) => {
          setAvailableBbox(list)
          const face = list.find((n) => n.toLowerCase().includes('face'))
          const first = face ?? list[0]
          setFaceModels((prev) => (prev.length > 0 ? prev : first ? [first] : []))
        })
        .catch(() => setAvailableBbox([]))
      getIpadapters()
        .then((list) => {
          setAvailableIpadapters(list)
          if (list.length > 0) setIpModel((prev) => prev || list[0])
        })
        .catch(() => setAvailableIpadapters([]))
      getClipVisions()
        .then((list) => {
          setAvailableClipVisions(list)
          if (list.length > 0) setClipVisionModel((prev) => prev || list[0])
        })
        .catch(() => setAvailableClipVisions([]))
      getQwenModels()
        .then((m) => {
          setQwenAvailable({ t2i: m.t2i_available, edit: m.edit_available })
          setAvailableQwenLoras(m.loras)
          setQwenFast(m.edit_fast_lora ? { lora: m.edit_fast_lora, steps: m.edit_fast_steps ?? 4 } : null)
          setQwenMerge(m.edit_merge ?? null)
        })
        .catch(() => {
          setQwenAvailable({ t2i: false, edit: false })
          setAvailableQwenLoras([])
          setQwenFast(null)
          setQwenMerge(null)
        })
    }

    loadAll()
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reload only when ComfyUI goes on/off
  }, [comfyOnline])

  useEffect(() => {
    const poll = () => getGpuStatus().then(setGpu).catch(() => setGpu(null))
    poll()
    const interval = setInterval(poll, 5000)
    return () => clearInterval(interval)
  }, [])

  useEffect(() => {
    scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight, behavior: 'smooth' })
  }, [messages])

  function pickFile() {
    fileInputRef.current?.click()
  }

  function onFileSelected(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0]
    if (!file) return
    setSourceImage({ kind: 'upload', file, previewUrl: URL.createObjectURL(file) })
    setMaskBlob(null)
    e.target.value = ''
  }

  const anyRunning = messages.some((m) => m.status === 'running')

  useEffect(() => {
    if (!anyRunning) return
    const t = setInterval(() => setClock(Date.now()), 1000)
    return () => clearInterval(t)
  }, [anyRunning])

  // High quality (14B) is opt-in: on the AI VM it takes ~15 min and fills RAM and swap.
  const videoHq = (videoQuality === 'high' || videoEnd !== null) && hqAvailable && !videoControl
  // Wan 2.2 Animate 14B runs at 16 fps like the 14B path, so it shares that path's clip lengths
  const videoAnimate =
    videoControl !== null && (videoControlType === 'animate' || videoControlType === 'scail' || videoControlType === 'scail_replace')
  const videoLong = videoHq || videoAnimate

  useEffect(() => {
    if (!videoSource) {
      setVideoEnd(null)
      setVideoControl(null)
    }
  }, [videoSource])

  useEffect(() => {
    // an end image (14B) and a reference video (5B control) are different models
    if (videoEnd) setVideoControl(null)
  }, [videoEnd])

  useEffect(() => {
    // 16 fps paths offer 2/3/5 s, the 24 fps 5B paths 1/2 s; 49 frames exists in both
    const allowed = videoLong ? [33, 49, 81] : [25, 49]
    if (!allowed.includes(videoLength)) setVideoLength(49)
  }, [videoLong, videoLength])

  useEffect(() => {
    if (!videoSource) return
    getVideoModels()
      .then((m) => {
        setHqAvailable(m.hq_available)
        setControlAvailable(!!m.control_available)
        setAnimateAvailable(!!m.animate_available)
        setScailAvailable(!!m.scail_available)
        // never leave a model selected that is not installed (SCAIL-2 first: it followed anime GIFs best)
        setVideoControlType((t) =>
          (t === 'animate' && !m.animate_available) || ((t === 'scail' || t === 'scail_replace') && !m.scail_available)
            ? m.scail_available ? 'scail' : m.animate_available ? 'animate' : 'pose'
            : t,
        )
        setInterpAvailable(!!m.interpolation_available)
        setVideoUpscaleAvailable(!!m.upscale_available)
      })
      .catch(() => setHqAvailable(false))
  }, [videoSource])

  useEffect(() => {
    setVideoLength(videoHq ? 81 : 49)
    setVideoSegments(1) // fast allows up to 5 segments, high quality up to 3
  }, [videoHq])

  async function smoothVideo(generationId: number) {
    const aiMsgId = newId()
    setMessages((prev) => [
      ...prev,
      { id: newId(), role: 'user', text: '🎞 이 영상을 부드럽게 (프레임 2배)' },
      { id: aiMsgId, role: 'ai', status: 'queued', note: '🎞 프레임 보간(RIFE) 2배: 원본 영상은 그대로 두고 새 영상을 만듭니다.' },
    ])
    try {
      const res = await videoInterpolate(generationId, 2)
      followJob(aiMsgId, res.generation_id)
    } catch (e) {
      setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, status: 'error', text: (e as Error).message } : m)))
    }
  }

  async function upscaleVideo(generationId: number) {
    const aiMsgId = newId()
    setMessages((prev) => [
      ...prev,
      { id: newId(), role: 'user', text: '🔍 이 영상을 2배로 업스케일' },
      { id: aiMsgId, role: 'ai', status: 'queued', note: '🔍 SeedVR2 2배 업스케일: 디테일을 살려 크게 만듭니다. 원본 영상은 그대로 둡니다 (몇 분 걸림).' },
    ])
    try {
      const res = await videoUpscale(generationId, 2)
      followJob(aiMsgId, res.generation_id)
    } catch (e) {
      setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, status: 'error', text: (e as Error).message } : m)))
    }
  }

  /** Follows a queued job on an existing AI card until it finishes (follow-up jobs: smoothing, upscaling). */
  function followJob(aiMsgId: string, generationId: number) {
    setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, generationId } : m)))
    const stop = watchProgress(generationId, (msg) => {
      const patch = (fn: (m: ChatMessage) => ChatMessage) => setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? fn(m) : m)))
      if (msg.type === 'status') patch((m) => ({ ...m, status: 'running' }))
      else if (msg.type === 'queue') patch((m) => ({ ...m, ahead: msg.ahead }))
      else if (msg.type === 'stage') patch((m) => ({ ...m, status: 'running', stage: msg.stage, startedAt: msg.elapsed !== undefined ? Date.now() - msg.elapsed * 1000 : m.startedAt }))
      else if (msg.type === 'progress')
        patch((m) => ({
          ...m,
          status: 'running',
          progress: { value: msg.value, max: msg.max },
          stage: msg.stage ?? m.stage,
          startedAt: msg.elapsed !== undefined ? Date.now() - msg.elapsed * 1000 : m.startedAt,
        }))
      else if (msg.type === 'completed') {
        patch((m) => ({ ...m, status: 'done', imageUrl: msg.image_path }))
        stop()
      } else if (msg.type === 'failed' || msg.type === 'error') {
        patch((m) => ({ ...m, status: 'error', text: msg.type === 'failed' ? msg.error : msg.message }))
        stop()
      } else if (msg.type === 'cancelled') {
        patch((m) => ({ ...m, status: 'cancelled' }))
        stop()
      }
    })
  }

  /** Enlarges an image (a result or an attached picture) as a new job; the original stays as it is. */
  async function runUpscale(scale: number, source: { file: File } | { sourceGenerationId: number }, previewUrl?: string) {
    const aiMsgId = newId()
    setMessages((prev) => [
      ...prev,
      { id: newId(), role: 'user', text: `🔍 이 이미지를 ${scale}배로 업스케일`, sourceImageUrl: previewUrl },
      { id: aiMsgId, role: 'ai', status: 'queued', note: `🔍 ${scale}배 업스케일: 원본은 그대로 두고 큰 이미지를 새로 만듭니다.` },
    ])
    try {
      const res = await upscaleImage(scale, source)
      followJob(aiMsgId, res.generation_id)
    } catch (e) {
      setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, status: 'error', text: (e as Error).message } : m)))
    }
  }

  function upscaleSource(scale: number) {
    if (!sourceImage) return
    const source = sourceImage.kind === 'upload' ? { file: sourceImage.file } : { sourceGenerationId: sourceImage.generationId }
    void runUpscale(scale, source, sourceImageUrl() ?? undefined)
    clearSource()
  }

  function startVideo(generationId: number, imageUrl: string) {
    clearSource()
    setVideoEnd(null)
    setVideoSource({ generationId, imageUrl })
  }

  function continueEditing(generationId: number, imageUrl: string) {
    setSourceImage({ kind: 'generation', generationId, imageUrl })
    setMaskBlob(null)
  }

  function clearSource() {
    setSourceImage(null)
    setMaskBlob(null)
  }

  function sourceImageUrl(): string | null {
    if (!sourceImage) return null
    return sourceImage.kind === 'upload' ? sourceImage.previewUrl : sourceImage.imageUrl
  }

  async function loadHistory() {
    setHistoryLoading(true)
    try {
      setHistory(await getHistory())
    } catch {
      setHistory([])
    } finally {
      setHistoryLoading(false)
    }
  }

  function toggleHistory() {
    const next = !historyOpen
    setHistoryOpen(next)
    if (next) loadHistory()
  }

  function addLora(name: string) {
    if (!name || selectedLoras.some((l) => l.name === name)) return
    setSelectedLoras((prev) => [...prev, { name, weight: 0.8 }])
  }

  /** A LoRA picked in the Civitai panel: select it and put its first trigger word into the prompt. */
  function applyCivitaiLora(name: string, triggerWords: string[]) {
    void getLoras().then(setAvailableLoras).catch(() => {})
    addLora(name)
    const trigger = triggerWords[0]?.trim()
    if (trigger) setPrompt((p) => (p.toLowerCase().includes(trigger.toLowerCase()) ? p : p.trim() ? `${p.trim().replace(/,$/, '')}, ${trigger}` : trigger))
    setCivitaiOpen(false)
  }

  function refreshCharacters() {
    listCharacters()
      .then((list) => {
        setCharacters(list)
        setActiveCharacterIds((prev) => prev.filter((id) => list.some((c) => c.id === id)))
      })
      .catch(() => setCharacters([]))
  }

  useEffect(() => {
    refreshCharacters()
  }, [])

  useEffect(() => {
    // the smooth button on existing videos needs to know about the model before a video source is chosen
    getVideoModels()
      .then((m) => {
        setInterpAvailable(!!m.interpolation_available)
        setVideoUpscaleAvailable(!!m.upscale_available)
        setControlAvailable(!!m.control_available)
        setAnimateAvailable(!!m.animate_available)
        setScailAvailable(!!m.scail_available)
      })
      .catch(() => {
        setInterpAvailable(false)
        setVideoUpscaleAvailable(false)
      })
  }, [])

  function pickDanceClip(generationId: number, imageUrl: string) {
    dancePendingRef.current = { generationId, imageUrl }
    danceInputRef.current?.click()
  }

  function onDanceClip(file: File | undefined) {
    const target = dancePendingRef.current
    dancePendingRef.current = null
    if (!file || !target) return
    if (file.size > 200 * 1024 * 1024) {
      alert('참고 영상은 200 MB까지 올릴 수 있어요.')
      return
    }
    startVideo(target.generationId, target.imageUrl)
    setVideoControl(file)
    setVideoControlStart(0)
    setVideoControlType(scailAvailable ? 'scail' : animateAvailable ? 'animate' : 'pose')
    setPrompt((p) => (p.trim() ? p : 'she dances happily, following the reference motion, plain background'))
  }

  useEffect(() => {
    if (!comfyOnline) {
      setUpscaleAvailable(false)
      return
    }
    getUpscaleModels()
      .then((m) => setUpscaleAvailable(m.models.length > 0))
      .catch(() => setUpscaleAvailable(false))
  }, [comfyOnline])

  async function saveAsCharacter(generationId: number) {
    const name = window.prompt('이 이미지의 캐릭터 이름을 입력하세요 (이름을 쓰면 이후 요청에 태그와 LoRA가 자동 적용됩니다)')
    if (!name || !name.trim()) return
    try {
      await characterFromGeneration(generationId, name.trim(), promptPrefix.trim())
      refreshCharacters()
      setCharacterOpen(true)
    } catch (e) {
      window.alert((e as Error).message)
    }
  }

  function toggleLoraInfo(name: string) {
    if (loraInfoOpen === name) {
      setLoraInfoOpen(null)
      return
    }
    setLoraInfoOpen(name)
    if (!loraInfos[name]) {
      setLoraInfos((prev) => ({ ...prev, [name]: 'loading' }))
      getLoraInfo(name)
        .then((info) => setLoraInfos((prev) => ({ ...prev, [name]: info })))
        .catch(() => setLoraInfos((prev) => ({ ...prev, [name]: 'error' })))
    }
  }

  function addToPrompt(tag: string) {
    setPrompt((p) => (p.trim() ? `${p.trim().replace(/,$/, '')}, ${tag}` : tag))
  }

  function updateLoraWeight(name: string, weight: number) {
    setSelectedLoras((prev) => prev.map((l) => (l.name === name ? { ...l, weight } : l)))
  }

  function removeLora(name: string) {
    setSelectedLoras((prev) => prev.filter((l) => l.name !== name))
  }

  function addQwenLora(name: string) {
    if (!name || qwenSelectedLoras.some((l) => l.name === name)) return
    setQwenSelectedLoras((prev) => [...prev, { name, weight: 1.0 }])
  }

  function updateQwenLoraWeight(name: string, weight: number) {
    setQwenSelectedLoras((prev) => prev.map((l) => (l.name === name ? { ...l, weight } : l)))
  }

  function removeQwenLora(name: string) {
    setQwenSelectedLoras((prev) => prev.filter((l) => l.name !== name))
  }

  function onIpFileSelected(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0]
    if (!file) return
    setIpImage({ file, previewUrl: URL.createObjectURL(file) })
    e.target.value = ''
  }

  function pickControlnetFile() {
    controlnetFileInputRef.current?.click()
  }

  function onControlnetFileSelected(e: React.ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0]
    if (!file) return
    setControlnetImage({ file, previewUrl: URL.createObjectURL(file) })
    setCannyPreviewUrl(null)
    e.target.value = ''
  }

  async function handleCannyPreview() {
    if (!controlnetImage) return
    setCannyPreviewLoading(true)
    try {
      setCannyPreviewUrl(
        controlnetPreprocessor === 'openpose'
          ? await preprocessOpenpose(controlnetImage.file)
          : controlnetPreprocessor === 'depth'
            ? await preprocessDepth(controlnetImage.file)
            : await preprocessCanny(controlnetImage.file, cannyLow, cannyHigh),
      )
    } catch {
      setCannyPreviewUrl(null)
    } finally {
      setCannyPreviewLoading(false)
    }
  }

  // Batch: every image is its own queued job, so they run one after another like any other request.
  const batchAllowed = !videoSource && !qwenEnabled
  const MAX_BATCH = 8

  function handleGenerate() {
    if (!prompt.trim() || (!checkpoint && !qwenEnabled)) return
    const count = batchAllowed ? Math.max(1, Math.min(MAX_BATCH, batchCount)) : 1
    const baseSeed = seed ? Number(seed) : undefined
    const group = count > 1 ? newId() : undefined
    for (let i = 0; i < count; i++) {
      // A fixed seed would repeat the same picture, so each image takes the next seed.
      void generateOne(baseSeed === undefined ? undefined : baseSeed + i, i === 0, group)
    }
  }

  async function generateOne(seedValue: number | undefined, first: boolean, group?: string) {

    let activeSource: SourceImage | null = sourceImage
    let promptText = prompt
    let effDenoise = denoise
    let effNegative = negativePrompt
    let agentNote = ''
    const attachment = sourceImage?.kind === 'upload' ? sourceImage : null
    const manualMode =
      qwenEnabled || sourceImage?.kind === 'generation' || !!maskBlob || (controlnetEnabled && !!controlnetImage) || (ipEnabled && !!ipImage)
    let autoCnFile: File | null = null
    let autoCnModel: string | null = null
    let appliedChars: AppliedCharacter[] = []
    let charLoraList: LoRAConfig[] = []
    let autoCnPre: 'canny' | 'openpose' | null = null
    let autoCnStrength: number | null = null
    let autoIpWeight: number | null = null
    let autoIpFile: File | null = null
    const autoFaceModels: string[] = []
    let autoHires = false
    const rawPrompt = prompt
    let videoPlan: { prompt: string; file?: File; sourceGenId?: number } | null = null

    // Character profiles (formerly applied by the LLM agent): tags first, then LoRAs, and the
    // reference image as IP-Adapter for plain text-to-image requests.
    const chars = characters.filter((c) => activeCharacterIds.includes(c.id))
    if (chars.length > 0 && !qwenEnabled && !videoSource) {
      appliedChars = chars.map((c) => ({
        id: c.id,
        name: c.name,
        loras: c.loras,
        use_reference: c.use_reference,
        reference_image: c.reference_image,
        ip_weight: c.ip_weight,
      }))
      promptText = mergeCharacterTags(chars, promptText)
      charLoraList = appliedChars.flatMap((c) => c.loras)
      agentNote = `👤 캐릭터 적용: ${appliedChars.map((c) => c.name).join(', ')}`
      const refChar = appliedChars.find((c) => c.use_reference && c.reference_image)
      if (refChar && !manualMode && !activeSource && availableIpadapters.length > 0 && ipModel && clipVisionModel) {
        try {
          const refRes = await fetch(refChar.reference_image!)
          const blob = await refRes.blob()
          if (!refRes.ok || !blob.type.startsWith('image/')) throw new Error('reference is not an image')
          autoIpFile = new File([blob], 'character_ref.png', { type: blob.type || 'image/png' })
          autoIpWeight = refChar.ip_weight
          agentNote += `\n✨ 캐릭터 참조 이미지(IP-Adapter, ${refChar.name})`
        } catch {
          agentNote += '\n⚠ 캐릭터 참조 이미지를 불러오지 못해 태그와 LoRA만 적용합니다.'
        }
      }
    }

    const userMsg: ChatMessage = {
      id: newId(),
      role: 'user',
      text: rawPrompt,
      sourceImageUrl: activeSource
        ? activeSource.kind === 'upload'
          ? activeSource.previewUrl
          : activeSource.imageUrl
        : attachment
          ? attachment.previewUrl
          : videoSource
            ? videoSource.imageUrl
            : undefined,
    }
    if (!videoPlan && videoSource) videoPlan = { prompt: rawPrompt, sourceGenId: videoSource.generationId }
    const effLoras = [...selectedLoras, ...charLoraList.filter((l) => !selectedLoras.some((s) => s.name === l.name))]
    const activeMask = maskBlob
    const aiMsgId = newId()
    const aiMsg: ChatMessage = {
      id: aiMsgId,
      role: 'ai',
      status: 'queued',
      note: agentNote || undefined,
      aspect: width / Math.max(1, height),
      group,
      motionRef: videoPlan !== null && videoControl !== null ? true : undefined,
    }
    setMessages((prev) => [...prev, ...(first ? [userMsg] : []), aiMsg])
    if (first) {
      setPrompt('')
      clearSource()
      setVideoSource(null)
    }

    const fullPrompt = promptPrefix.trim() ? `${promptPrefix.trim()} ${promptText}` : promptText

    const cnFile = autoCnFile ?? (controlnetEnabled && controlnetImage ? controlnetImage.file : null)
    const activeControlnetImage = cnFile ? { file: cnFile } : null
    const ipFile = autoIpFile ?? (ipEnabled && ipImage ? ipImage.file : null)
    const activeIpImage = ipFile && !activeControlnetImage ? { file: ipFile } : null
    const hiresOn = hiresFix || autoHires
    const faceModelList = Array.from(new Set([...(faceDetailer ? faceModels : []), ...autoFaceModels]))
    const face = {
      face_detailer: faceModelList.length > 0,
      face_detailer_model: faceModelList.length > 0 ? faceModelList.join(',') : undefined,
      face_detailer_denoise: faceDenoise,
    }

    try {
      let generationId: number

      if (videoPlan) {
        const res = await videoGenerate({
          prompt: videoPlan.prompt,
          file: videoPlan.file,
          sourceGenerationId: videoPlan.sourceGenId,
          length: videoLength,
          steps: videoSteps,
          quality: videoHq ? 'high' : 'fast',
          segments: videoEnd || videoControl ? 1 : videoSegments,
          interpolate: videoInterp,
          seed: seedValue,
          endGenerationId: videoEnd?.generationId,
          endFile: videoEnd?.file,
          controlFile: videoControl ?? undefined,
          controlType: videoControlType,
          controlStart: videoControlStart,
          hd: videoAnimate && videoControlHd && videoLength <= 49,
        })
        generationId = res.generation_id
      } else if (qwenEnabled && (attachment || activeSource?.kind === 'generation')) {
        const genSource = activeSource?.kind === 'generation' ? activeSource : null
        const res = await qwenEdit(
          {
            prompt: fullPrompt,
            seed: seedValue,
            steps,
            cfg,
            loras: qwenSelectedLoras,
            fast: qwenFastEdit,
            merge: qwenUseMerge && !!qwenMerge,
          },
          attachment ? { file: attachment.file } : { sourceGenerationId: genSource!.generationId },
          qwenRefs.map((r) => r.file),
        )
        generationId = res.generation_id
      } else if (qwenEnabled) {
        const res = await qwenGenerate({
          prompt: fullPrompt,
          negative_prompt: effNegative,
          seed: seedValue,
          steps,
          cfg,
          width,
          height,
          loras: qwenSelectedLoras,
        })
        generationId = res.generation_id
      } else if (activeIpImage) {
        const res = await ipadapterGenerate(
          {
            prompt: fullPrompt,
            negative_prompt: effNegative,
            checkpoint,
            seed: seedValue,
            steps,
            cfg,
            sampler,
            width,
            height,
            sampling,
            loras: effLoras,
            vae: vae || undefined,
            hires_fix: hiresOn,
            hires_scale: hiresScale,
            hires_denoise: hiresDenoise,
            ...face,
            ipadapter_model: ipModel,
            clip_vision_model: clipVisionModel,
            weight: autoIpWeight ?? ipWeight,
            weight_type: 'linear',
            start_at: ipStart,
            end_at: ipEnd,
          },
          activeIpImage.file,
        )
        generationId = res.generation_id
      } else if (activeControlnetImage) {
        const res = await controlnetGenerate(
          {
            prompt: fullPrompt,
            negative_prompt: effNegative,
            checkpoint,
            seed: seedValue,
            steps,
            cfg,
            sampler,
            width,
            height,
            sampling,
            loras: effLoras,
            vae: vae || undefined,
            hires_fix: hiresOn,
            hires_scale: hiresScale,
            hires_denoise: hiresDenoise,
            ...face,
            controlnet_model: autoCnModel ?? controlnetModel,
            preprocessor: autoCnPre ?? controlnetPreprocessor,
            canny_low_threshold: cannyLow,
            canny_high_threshold: cannyHigh,
            strength: autoCnStrength ?? cnStrength,
            start_percent: cnStart,
            end_percent: cnEnd,
          },
          activeControlnetImage.file,
        )
        generationId = res.generation_id
      } else if (activeSource && activeMask) {
        const res = await inpaint(
          {
            prompt: fullPrompt,
            negative_prompt: effNegative,
            checkpoint,
            seed: seedValue,
            steps,
            cfg,
            sampler,
            denoise: effDenoise,
            sampling,
            grow_mask_by: 6,
            mask_blur: maskBlur,
            inpaint_mode: inpaintMode,
            context_crop: contextCrop,
            harmonize,
            loras: effLoras,
            vae: vae || undefined,
            hires_fix: hiresOn,
            hires_scale: hiresScale,
            hires_denoise: hiresDenoise,
            ...face,
            parent_image_id: activeSource.kind === 'generation' ? activeSource.generationId : undefined,
          },
          activeMask,
          activeSource.kind === 'upload'
            ? { file: activeSource.file }
            : { sourceGenerationId: activeSource.generationId },
        )
        generationId = res.generation_id
      } else if (activeSource) {
        const res = await img2img(
          {
            prompt: fullPrompt,
            negative_prompt: effNegative,
            checkpoint,
            seed: seedValue,
            steps,
            cfg,
            sampler,
            denoise: effDenoise,
            sampling,
            loras: effLoras,
            vae: vae || undefined,
            hires_fix: hiresOn,
            hires_scale: hiresScale,
            hires_denoise: hiresDenoise,
            ...face,
            parent_image_id: activeSource.kind === 'generation' ? activeSource.generationId : undefined,
          },
          activeSource.kind === 'upload'
            ? { file: activeSource.file }
            : { sourceGenerationId: activeSource.generationId },
        )
        generationId = res.generation_id
      } else {
        const res = await generateImage({
          prompt: fullPrompt,
          prompt_prefix: promptPrefix.trim(),
          negative_prompt: effNegative,
          checkpoint,
          seed: seedValue,
          steps,
          cfg,
          sampler,
          width,
          height,
          sampling,
          loras: effLoras,
          vae: vae || undefined,
          hires_fix: hiresOn,
          hires_scale: hiresScale,
          hires_denoise: hiresDenoise,
          transparent_background: transparentBg,
            ...face,
        })
        generationId = res.generation_id
      }

      setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, generationId } : m)))

      await new Promise<void>((resolve) => {
        const stop = watchProgress(generationId, (msg) => {
          if (msg.type === 'status') {
            setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, status: 'running' } : m)))
          } else if (msg.type === 'stage') {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === aiMsgId
                  ? { ...m, status: 'running', stage: msg.stage, elapsed: msg.elapsed ?? m.elapsed, startedAt: msg.elapsed !== undefined ? Date.now() - msg.elapsed * 1000 : m.startedAt, segment: msg.segment ?? m.segment }
                  : m,
              ),
            )
          } else if (msg.type === 'queue') {
            setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, ahead: msg.ahead } : m)))
          } else if (msg.type === 'progress') {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === aiMsgId
                  ? {
                      ...m,
                      status: 'running',
                      progress: { value: msg.value, max: msg.max, done: msg.done, total: msg.total, sampler: msg.sampler, eta: msg.eta },
                      stage: msg.stage ?? m.stage,
                      elapsed: msg.elapsed ?? m.elapsed,
                      startedAt: msg.elapsed !== undefined ? Date.now() - msg.elapsed * 1000 : m.startedAt,
                      segment: msg.segment ?? m.segment,
                    }
                  : m,
              ),
            )
          } else if (msg.type === 'completed') {
            setMessages((prev) =>
              prev.map((m) => (m.id === aiMsgId ? { ...m, status: 'done', imageUrl: msg.image_path } : m)),
            )
            stop()
            resolve()
          } else if (msg.type === 'failed' || msg.type === 'error') {
            const errText = msg.type === 'failed' ? msg.error : msg.message
            setMessages((prev) =>
              prev.map((m) => (m.id === aiMsgId ? { ...m, status: 'error', text: errText } : m)),
            )
            stop()
            resolve()
          } else if (msg.type === 'cancelled') {
            setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, status: 'cancelled' } : m)))
            stop()
            resolve()
          }
        })
      })
    } catch (e) {
      setMessages((prev) =>
        prev.map((m) =>
          m.id === aiMsgId ? { ...m, status: 'error', text: (e as Error).message } : m,
        ),
      )
    }
  }

  function usePastPrompt({ prompt: text }: ReusedPrompt) {
    setPrompt(text)
    setPromptHistoryOpen(false)
  }

  function usePastSettings({ record, prompt: text }: ReusedPrompt) {
    setPrompt(text)
    setNegativePrompt(record.negative_prompt ?? '')
    if (checkpoints.includes(record.model)) setCheckpoint(record.model)
    setSeed(String(record.seed))
    setSteps(record.steps)
    setCfg(record.cfg)
    setSampler(record.sampler)
    setWidth(record.width)
    setHeight(record.height)
    try {
      const saved = JSON.parse(record.loras ?? '[]') as LoRAConfig[]
      setSelectedLoras(saved.filter((l) => availableLoras.includes(l.name)))
    } catch {
      setSelectedLoras([])
    }
    setPromptHistoryOpen(false)
  }

  /** One tile of a batch bubble: progress while it is made, then the image with small actions. */
  function renderBatchTile(x: ChatMessage) {
    if (x.status === 'done' && x.imageUrl) {
      const id = x.generationId
      return (
        <div className="space-y-1.5">
          <a href={x.imageUrl} target="_blank" rel="noreferrer">
            <img src={x.imageUrl} alt="generated" className="reveal bg-checker rounded-xl w-full shadow-lg shadow-black/40 ring-1 ring-white/5" />
          </a>
          {id && (
            <div className="flex flex-wrap gap-1">
              <button className="chip !text-[11px] !px-2 !py-0.5" title="이 이미지로 계속 편집" onClick={() => continueEditing(id, x.imageUrl!)}>
                🔁 편집
              </button>
              {upscaleAvailable && (
                <button className="chip !text-[11px] !px-2 !py-0.5" title="2배 업스케일" onClick={() => void runUpscale(2, { sourceGenerationId: id }, x.imageUrl)}>
                  🔍 2배
                </button>
              )}
              <button className="chip !text-[11px] !px-2 !py-0.5" title="영상으로 만들기" onClick={() => startVideo(id, x.imageUrl!)}>
                🎬
              </button>
              {videoSource && hqAvailable && videoSource.generationId !== id && (
                <button className="chip !text-[11px] !px-2 !py-0.5" title="영상의 끝 이미지로" onClick={() => setVideoEnd({ generationId: id, imageUrl: x.imageUrl! })}>
                  🏁
                </button>
              )}
              <button className="chip !text-[11px] !px-2 !py-0.5" title="캐릭터로 저장" onClick={() => saveAsCharacter(id)}>
                👤
              </button>
            </div>
          )}
        </div>
      )
    }
    if (x.status === 'queued' || x.status === 'running') {
      const pct = genPercent(x)
      const label =
        x.stage === '취소하는 중...'
          ? x.stage
          : x.status === 'queued'
          ? x.ahead && x.ahead > 0
            ? `대기 ${x.ahead + 1}번째`
            : '대기 중'
          : x.stage ?? '준비 중'
      return (
        <div className="space-y-1.5">
          <div
            className="gen-canvas"
            style={{ aspectRatio: String(x.aspect ?? 1), ['--noise' as string]: String(Math.max(0.15, 0.8 - pct / 140)) } as CSSProperties}
          >
            <span className="shine" />
            <div className="absolute inset-0 grid place-items-center text-center px-2">
              <div>
                <p className="text-2xl font-semibold tabular-nums text-white/90 drop-shadow">{x.status === 'running' && pct > 0 ? `${pct}%` : '✦'}</p>
                <p className="mt-1 text-[11px] text-white/75 breathe">{label}</p>
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <div className="progress-track flex-1">
              <div className="progress-fill" style={{ width: `${x.status === 'running' ? Math.max(4, pct) : 2}%` }} />
            </div>
            <button className="text-[11px] text-red-400 hover:text-red-300 shrink-0" title="이 장만 취소" onClick={() => handleCancel(x.generationId)}>
              ✕
            </button>
          </div>
        </div>
      )
    }
    return (
      <div className="rounded-xl border border-neutral-800 bg-neutral-900/50 grid place-items-center text-center p-3 text-xs" style={{ aspectRatio: String(x.aspect ?? 1) }}>
        {x.status === 'cancelled' ? <span className="text-neutral-500">취소됨</span> : <span className="text-red-400 break-words">오류{x.text ? `: ${x.text}` : ''}</span>}
      </div>
    )
  }

  /** A batch: one bubble with a summary line and the images in a grid. */
  function renderBatch(group: string, items: ChatMessage[]) {
    const done = items.filter((x) => x.status === 'done').length
    const active = items.filter((x) => x.status === 'queued' || x.status === 'running')
    return (
      <div key={group} className="flex justify-start anim-in">
        <div className="max-w-xl w-full card rounded-2xl rounded-bl-md px-4 py-3 text-sm space-y-3">
          {items[0].note && <p className="text-xs text-neutral-400 whitespace-pre-line">{items[0].note}</p>}
          <div className="flex items-center justify-between gap-2">
            <p className="text-xs text-neutral-400 tabular-nums">
              배치 {items.length}장 · 완료 {done}/{items.length}
            </p>
            {active.length > 0 && (
              <button className="text-xs text-red-400 hover:text-red-300" onClick={() => active.forEach((x) => void handleCancel(x.generationId))}>
                ✕ 남은 {active.length}장 취소
              </button>
            )}
          </div>
          <div className="grid grid-cols-2 gap-2">
            {items.map((x) => (
              <div key={x.id} className="min-w-0">
                {renderBatchTile(x)}
              </div>
            ))}
          </div>
        </div>
      </div>
    )
  }

  async function handleCancel(generationId?: number) {
    if (!generationId) return
    setMessages((prev) => prev.map((m) => (m.generationId === generationId ? { ...m, stage: '취소하는 중...' } : m)))
    try {
      await cancelGeneration(generationId)
    } catch {
      // best-effort; the ws stream will still reflect the final state
    }
  }

  return (
    dashboardMode ? <ApiDashboard onBack={() => setDashboardMode(false)} /> :
    galleryMode ? (
      <Gallery
        onBack={() => setGalleryMode(false)}
        onDeleted={(ids) =>
          setMessages((prev) =>
            prev.map((m) =>
              m.role === 'ai' && m.generationId && ids.includes(m.generationId)
                ? { ...m, status: 'note', imageUrl: undefined, text: `#${m.generationId} 결과는 갤러리에서 삭제했습니다.` }
                : m,
            ),
          )
        }
      />
    ) :
    <div className="flex h-screen w-screen bg-[#0b0d14] text-neutral-100">
      <aside className="w-80 shrink-0 border-r border-neutral-800/80 bg-neutral-950/60 overflow-y-auto p-4 space-y-3">
        <div className="flex items-center gap-3 px-1 pb-2">
          <div className="w-9 h-9 rounded-xl grid place-items-center text-lg shadow-lg shadow-fuchsia-500/20" style={{ backgroundImage: 'linear-gradient(135deg, var(--accent-from), var(--accent-to))' }}>✦</div>
          <div>
            <p className="text-sm font-semibold leading-tight">Image AI Studio</p>
            <p className="text-[11px] text-neutral-500 leading-tight">그누빌 AI Lab · V100</p>
          </div>
        </div>

        <section className="card space-y-3">
          <h3 className="section-title">모델</h3>
        <div className="space-y-1">
          <label className="text-xs text-neutral-400">Checkpoint</label>
          <select
            className="field"
            value={checkpoint}
            onChange={(e) => {
              setCheckpoint(e.target.value)
              applyModelPreset(e.target.value)
            }}
          >
            {checkpoints.length === 0 && <option value="">모델 없음</option>}
            {checkpoints.map((c) => (
              <option key={c} value={c}>
                {c}
              </option>
            ))}
          </select>
          {checkpointError && <p className="text-xs text-red-400">{checkpointError}</p>}
        </div>

        <div className="space-y-1">
          <label className="text-xs text-neutral-400">VAE (비워두면 체크포인트 기본값)</label>
          <select
            className="field"
            value={vae}
            onChange={(e) => setVae(e.target.value)}
          >
            <option value="">체크포인트 기본값</option>
            {availableVaes.map((v) => (
              <option key={v} value={v}>
                {v}
              </option>
            ))}
          </select>
        </div>

        <div className="space-y-1">
          <label className="text-xs text-neutral-400">LoRA</label>
          <select
            className="field"
            value=""
            onChange={(e) => addLora(e.target.value)}
          >
            <option value="">
              {availableLoras.length === 0 ? 'LoRA 없음 (models/loras에 파일 추가)' : '+ LoRA 추가'}
            </option>
            {availableLoras
              .filter((l) => !selectedLoras.some((s) => s.name === l))
              .map((l) => (
                <option key={l} value={l}>
                  {l}
                </option>
              ))}
          </select>
          <button className="chip w-full justify-center" onClick={() => setCivitaiOpen(true)} disabled={!comfyOnline}>
            🔎 Civitai에서 LoRA 검색
          </button>
          {selectedLoras.length > 0 && (
            <div className="space-y-1.5 pt-1">
              {selectedLoras.map((l) => (
                <div key={l.name} className="space-y-1">
                <div className="flex items-center gap-2 bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1.5">
                  <span className="text-xs text-neutral-300 truncate flex-1" title={l.name}>
                    {l.name}
                  </span>
                  <input
                    type="range"
                    min={-2}
                    max={2}
                    step={0.05}
                    className="w-20"
                    value={l.weight}
                    onChange={(e) => updateLoraWeight(l.name, Number(e.target.value))}
                  />
                  <span className="text-xs text-neutral-400 w-9 text-right">{l.weight.toFixed(2)}</span>
                  <button
                    className="text-xs text-neutral-500 hover:text-neutral-300"
                    title="LoRA 정보 (학습 태그, 트리거 후보)"
                    onClick={() => toggleLoraInfo(l.name)}
                  >
                    ⓘ
                  </button>
                  <button
                    className="text-xs text-neutral-500 hover:text-neutral-300"
                    onClick={() => removeLora(l.name)}
                  >
                    ✕
                  </button>
                </div>
                {loraInfoOpen === l.name && (
                  <div className="bg-neutral-950 border border-neutral-800 rounded-md px-2 py-2 text-xs space-y-1.5">
                    {(() => {
                      const info = loraInfos[l.name]
                      if (!info || info === 'loading') return <p className="text-neutral-500">불러오는 중...</p>
                      if (info === 'error' || !info.found || info.readable === false)
                        return <p className="text-neutral-500">정보를 읽을 수 없습니다.</p>
                      return (
                        <>
                          <p className="text-neutral-400">
                            {[info.title, info.base_model, info.network_dim ? `dim ${info.network_dim}` : ''].filter(Boolean).join(' · ') || '메타데이터 없음'}
                          </p>
                          {!info.has_tag_info ? (
                            <p className="text-neutral-500">이 LoRA 파일에는 학습 태그 정보가 없습니다.</p>
                          ) : (
                            <>
                              {info.trigger_candidates && info.trigger_candidates.length > 0 && (
                                <div className="flex flex-wrap gap-1 items-center">
                                  <span className="text-neutral-500">트리거 후보(클릭하면 프롬프트에 추가):</span>
                                  {info.trigger_candidates.map((t) => (
                                    <button
                                      key={t}
                                      className="px-1.5 py-0.5 rounded bg-violet-600/30 text-violet-200 hover:bg-violet-600/50"
                                      onClick={() => addToPrompt(t)}
                                    >
                                      {t}
                                    </button>
                                  ))}
                                </div>
                              )}
                              <div className="flex flex-wrap gap-1 items-center">
                                <span className="text-neutral-500">자주 쓰인 학습 태그:</span>
                                {info.top_tags?.slice(0, 12).map((t) => (
                                  <button
                                    key={t.tag}
                                    className="px-1.5 py-0.5 rounded bg-neutral-800 text-neutral-300 hover:bg-neutral-700"
                                    title={`${t.count}회`}
                                    onClick={() => addToPrompt(t.tag)}
                                  >
                                    {t.tag}
                                  </button>
                                ))}
                              </div>
                              <p className="text-neutral-600">실제 트리거 단어는 파일에 저장돼 있지 않아 후보일 뿐입니다.</p>
                            </>
                          )}
                        </>
                      )
                    })()}
                  </div>
                )}
                </div>
              ))}
            </div>
          )}
        </div>
        </section>

        <section className="card space-y-3">
          <h3 className="section-title">프롬프트</h3>
        <div className="space-y-1">
          <label className="text-xs text-neutral-400">Prompt Prefix (자동으로 앞에 붙음)</label>
          <TagSuggestField
            multiline
            className="w-full bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1.5 text-sm h-14 resize-none"
            value={promptPrefix}
            onChange={setPromptPrefix}
            placeholder="masterpiece, best quality..."
          />
        </div>

        <div className="space-y-1">
          <label className="text-xs text-neutral-400">Negative Prompt</label>
          <TagSuggestField
            multiline
            className="w-full bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1.5 text-sm h-20 resize-none"
            value={negativePrompt}
            onChange={setNegativePrompt}
            placeholder="low quality, blurry..."
          />
        </div>
        </section>

        <section className="card">
          <h3 className="section-title">생성 옵션</h3>
        <div className="grid grid-cols-2 gap-2">
          <div className="space-y-1">
            <label className="text-xs text-neutral-400">Seed (빈칸=랜덤)</label>
            <input
              className="field"
              value={seed}
              onChange={(e) => setSeed(e.target.value)}
              placeholder="random"
            />
          </div>
          <div className="space-y-1">
            <label className="text-xs text-neutral-400">Sampler</label>
            <select
              className="field"
              value={sampler}
              onChange={(e) => setSampler(e.target.value)}
            >
              {SAMPLERS.map((s) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          </div>
          <div className="space-y-1 col-span-2">
            <label className="text-xs text-neutral-400">Prediction Type</label>
            <select
              className="field"
              value={sampling}
              onChange={(e) => setSampling(e.target.value)}
            >
              <option value="eps">eps (일반 모델)</option>
              <option value="v_prediction">v_prediction (V-Pred 모델)</option>
            </select>
          </div>
          <div className="space-y-1">
            <label className="text-xs text-neutral-400">Steps</label>
            <input
              type="number"
              className="field"
              value={steps}
              onChange={(e) => setSteps(Number(e.target.value))}
            />
          </div>
          <div className="space-y-1">
            <label className="text-xs text-neutral-400">CFG</label>
            <input
              type="number"
              step="0.5"
              className="field"
              value={cfg}
              onChange={(e) => setCfg(Number(e.target.value))}
            />
          </div>
          <div className="space-y-1">
            <label className="text-xs text-neutral-400">Width</label>
            {sourceImage ? (
              <div className="field text-neutral-500">
                원본 크기 사용
              </div>
            ) : (
              <input
                type="number"
                className="field"
                value={width}
                onChange={(e) => setWidth(Number(e.target.value))}
              />
            )}
          </div>
          <div className="space-y-1">
            <label className="text-xs text-neutral-400">Height</label>
            {sourceImage ? (
              <div className="field text-neutral-500">
                원본 크기 사용
              </div>
            ) : (
              <input
                type="number"
                className="field"
                value={height}
                onChange={(e) => setHeight(Number(e.target.value))}
              />
            )}
          </div>
          <div className="space-y-1 col-span-2">
            <label className="text-xs text-neutral-400">
              Denoising Strength — {denoise.toFixed(2)}
              {maskBlob ? ' (인페인팅은 0.8~0.9 권장)' : sourceImage ? ' (부분 변형이면 낮게)' : ' (이미지 편집 시 적용)'}
            </label>
            <input
              type="range"
              min={0}
              max={1}
              step={0.05}
              className="w-full"
              value={denoise}
              onChange={(e) => setDenoise(Number(e.target.value))}
            />
          </div>
          {maskBlob && (
            <div className="space-y-1 col-span-2">
              <label className="text-xs text-neutral-400">영역 처리 방식</label>
              <select
                className="field field-sm"
                value={inpaintMode}
                onChange={(e) => setInpaintMode(e.target.value as 'auto' | 'keep' | 'fill')}
              >
                <option value="auto">자동 (빈 영역·넓은 영역은 교체, 작은 세부는 유지)</option>
                <option value="keep">유지 (손·표정 등 세부 보정)</option>
                <option value="fill">완전 교체 (하늘·배경 등 통째로 바꾸기)</option>
              </select>
              <label className="text-xs text-neutral-400">주변 문맥 사용 (마스크 주변을 확대해서 다시 그림)</label>
              <select
                className="field field-sm"
                value={contextCrop}
                onChange={(e) => setContextCrop(e.target.value as 'auto' | 'always' | 'off')}
              >
                <option value="auto">자동 (작은 영역일 때만)</option>
                <option value="always">항상</option>
                <option value="off">끄기 (이미지 전체로 처리)</option>
              </select>
              <label className="flex items-center gap-2 text-xs text-neutral-400">
                <input type="checkbox" checked={harmonize} onChange={(e) => setHarmonize(e.target.checked)} />
                하모나이즈 (합성 후 경계 색감·조명 맞추기, 주변 문맥 사용 시)
              </label>
              <label className="text-xs text-neutral-400">마스크 경계 부드럽게 — {maskBlur}</label>
              <input type="range" min={0} max={31} step={1} className="w-full" value={maskBlur}
                onChange={(e) => setMaskBlur(Number(e.target.value))} />
            </div>
          )}
          <div className="space-y-1 col-span-2">
            <label className="flex items-center gap-2 text-xs text-neutral-400">
              <input type="checkbox" checked={hiresFix} onChange={(e) => setHiresFix(e.target.checked)} />
              Hires Fix (고해상도 2단계 생성)
            </label>
            {hiresFix && (
              <div className="grid grid-cols-2 gap-2 pt-1">
                <label className="text-xs text-neutral-400 col-span-2">
                  배율 {hiresScale.toFixed(2)}x
                  <input
                    type="range"
                    min={1.0}
                    max={2.0}
                    step={0.1}
                    className="w-full"
                    value={hiresScale}
                    onChange={(e) => setHiresScale(Number(e.target.value))}
                  />
                </label>
                <label className="text-xs text-neutral-400 col-span-2">
                  2차 Denoise {hiresDenoise.toFixed(2)}
                  <input
                    type="range"
                    min={0}
                    max={1}
                    step={0.05}
                    className="w-full"
                    value={hiresDenoise}
                    onChange={(e) => setHiresDenoise(Number(e.target.value))}
                  />
                </label>
              </div>
            )}
          </div>
          <div className="space-y-1 col-span-2">
            <label className="flex items-center gap-2 text-xs text-neutral-400">
              <input type="checkbox" checked={transparentBg} onChange={(e) => setTransparentBg(e.target.checked)} />
              투명 배경 (캐릭터만 남기기 · 일반 생성에만)
            </label>
            {transparentBg && (
              <p className="text-[11px] text-neutral-500 pl-6">
                프롬프트에 simple background를 넣으면 더 깔끔하게 잘립니다. 유리·연기 같은 반투명은 비치지 않습니다.
              </p>
            )}
          </div>
        </div>
        </section>

        <div className="card">
          <button
            className="section-toggle"
            onClick={() => setCharacterOpen((v) => !v)}
          >
            <span>캐릭터{characters.length > 0 ? ` (${characters.length})` : ''}</span>
            <Chevron open={characterOpen} />
          </button>
          {characterOpen && (
            <CharacterPanel
              characters={characters}
              activeIds={activeCharacterIds}
              onToggle={(id) => setActiveCharacterIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]))}
              onChanged={refreshCharacters}
              availableLoras={availableLoras}
            />
          )}
        </div>

        <div className="card">
          <button
            className="section-toggle"
            onClick={() => setQwenOpen((v) => !v)}
          >
            <span>Qwen-Image</span>
            <Chevron open={qwenOpen} />
          </button>
          {qwenOpen && (
            <div className="mt-2 space-y-2">
              <label className="flex items-center gap-2 text-xs text-neutral-400">
                <input
                  type="checkbox"
                  checked={qwenEnabled}
                  disabled={!qwenAvailable.t2i && !qwenAvailable.edit}
                  onChange={(e) => {
                    setQwenEnabled(e.target.checked)
                    if (e.target.checked) {
                      setControlnetEnabled(false)
                      setIpEnabled(false)
                    }
                  }}
                />
                Qwen-Image 사용 (체크포인트 대신 Qwen-Image GGUF로 생성; 이미지 첨부 시 Qwen-Image-Edit로 수정)
              </label>
              {!qwenAvailable.t2i && !qwenAvailable.edit && (
                <p className="text-xs text-neutral-500">
                  모델이 없습니다. models/diffusion_models에 qwen-image*.gguf, models/text_encoders에 qwen_2.5_vl_7b*.safetensors,
                  models/vae에 qwen_image_vae.safetensors를 넣고 ComfyUI를 재시작하세요.
                </p>
              )}
              {qwenEnabled && qwenAvailable.t2i && !qwenAvailable.edit && (
                <p className="text-xs text-neutral-500">편집 모델(Qwen-Image-Edit)이 없어 이미지 첨부 생성은 지원되지 않습니다.</p>
              )}
              {qwenEnabled && !qwenAvailable.t2i && qwenAvailable.edit && (
                <p className="text-xs text-neutral-500">텍스트→이미지 모델이 없어 이미지를 첨부해야 생성할 수 있습니다.</p>
              )}
              {qwenEnabled && qwenMerge && (
                <>
                  <label className="flex items-center gap-2 text-xs text-amber-300" title={qwenMerge}>
                    <input type="checkbox" checked={qwenUseMerge} onChange={(e) => setQwenUseMerge(e.target.checked)} />
                    NSFW 병합 모델로 편집 (운영자 전용, 4스텝)
                  </label>
                  {qwenUseMerge && (
                    <p className="text-xs text-neutral-500">
                      이미지를 첨부한 편집만 {qwenMerge}로 돌아갑니다 (Lightning 내장, CFG 1). 실존 인물 사진에는 쓰지 마세요.
                    </p>
                  )}
                </>
              )}
              {qwenEnabled && qwenAvailable.edit && qwenFast && !(qwenUseMerge && qwenMerge) && (
                <>
                  <label className="flex items-center gap-2 text-xs text-neutral-400">
                    <input type="checkbox" checked={qwenFastEdit} onChange={(e) => setQwenFastEdit(e.target.checked)} />
                    빠른 편집 (Lightning {qwenFast.steps}스텝, 약 2분)
                  </label>
                  <p className="text-xs text-neutral-500">
                    {qwenFastEdit
                      ? `이미지를 첨부한 편집은 위의 스텝·CFG 대신 ${qwenFast.steps}스텝, CFG 1로 돌아갑니다. 끄면 설정한 값을 쓰지만 10분 넘게 걸릴 수 있습니다.`
                      : '설정한 스텝·CFG로 편집합니다. 20스텝이면 10분 넘게 걸릴 수 있습니다.'}
                  </p>
                </>
              )}
              {qwenEnabled && (
                <>
                  <select
                    className="field field-sm"
                    value=""
                    onChange={(e) => addQwenLora(e.target.value)}
                  >
                    <option value="">
                      {availableQwenLoras.every((l) => l === qwenFast?.lora)
                        ? 'Qwen LoRA 없음 (models/loras에 파일 추가)'
                        : '+ Qwen LoRA 추가'}
                    </option>
                    {availableQwenLoras
                      // the Lightning LoRA is applied by "빠른 편집", and is made for the Edit model only
                      .filter((l) => l !== qwenFast?.lora && !qwenSelectedLoras.some((s) => s.name === l))
                      .map((l) => (
                        <option key={l} value={l}>
                          {l}
                        </option>
                      ))}
                  </select>
                  {qwenSelectedLoras.length > 0 && (
                    <div className="space-y-1.5">
                      {qwenSelectedLoras.map((l) => (
                        <div key={l.name} className="flex items-center gap-2 bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1.5">
                          <span className="text-xs text-neutral-300 truncate flex-1" title={l.name}>
                            {l.name}
                          </span>
                          <input
                            type="range"
                            min={-2}
                            max={2}
                            step={0.05}
                            className="w-20"
                            value={l.weight}
                            onChange={(e) => updateQwenLoraWeight(l.name, Number(e.target.value))}
                          />
                          <span className="text-xs text-neutral-400 w-9 text-right">{l.weight.toFixed(2)}</span>
                          <button className="text-xs text-neutral-500 hover:text-neutral-300" onClick={() => removeQwenLora(l.name)}>
                            ✕
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </>
              )}
            </div>
          )}
        </div>

        <div className="card">
          <button
            className="section-toggle"
            onClick={() => setControlnetOpen((v) => !v)}
          >
            <span>ControlNet</span>
            <Chevron open={controlnetOpen} />
          </button>
          {controlnetOpen && (
            <div className="mt-2 space-y-2">
              <label className="flex items-center gap-2 text-xs text-neutral-400">
                <input
                  type="checkbox"
                  checked={controlnetEnabled}
                  onChange={(e) => {
                    setControlnetEnabled(e.target.checked)
                    if (e.target.checked) {
                      setIpEnabled(false)
                      setQwenEnabled(false)
                    }
                  }}
                />
                ControlNet 사용 (활성화 시 다른 이미지 편집 모드 대신 이걸로 생성)
              </label>

              {controlnetEnabled && (
                <>
                  <input
                    ref={controlnetFileInputRef}
                    type="file"
                    accept="image/*"
                    className="hidden"
                    onChange={onControlnetFileSelected}
                  />
                  <button
                    className="w-full text-left text-xs bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1.5 text-neutral-300"
                    onClick={pickControlnetFile}
                  >
                    {controlnetImage ? '📎 컨트롤 이미지 변경' : '📎 컨트롤 이미지 선택'}
                  </button>

                  {controlnetImage && (
                    <div className="flex gap-2">
                      <img
                        src={controlnetImage.previewUrl}
                        alt="control"
                        className="w-16 h-16 object-cover rounded border border-neutral-700"
                      />
                      {cannyPreviewUrl && (
                        <img
                          src={cannyPreviewUrl}
                          alt="canny preview"
                          className="w-16 h-16 object-cover rounded border border-neutral-700"
                        />
                      )}
                    </div>
                  )}

                  <select
                    className="field field-sm"
                    value={controlnetModel}
                    onChange={(e) => {
                      setControlnetModel(e.target.value)
                      setControlnetPreprocessor(/pose/i.test(e.target.value) ? 'openpose' : /depth/i.test(e.target.value) ? 'depth' : 'canny')
                      setCannyPreviewUrl(null)
                    }}
                  >
                    {availableControlnets.length === 0 && (
                      <option value="">ControlNet 모델 없음 (models/controlnet에 추가)</option>
                    )}
                    {availableControlnets.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>

                  <select
                    className="field field-sm"
                    value={controlnetPreprocessor}
                    onChange={(e) => {
                      setControlnetPreprocessor(e.target.value as 'none' | 'canny' | 'openpose' | 'depth')
                      setCannyPreviewUrl(null)
                    }}
                  >
                    <option value="canny">canny (엣지 추출)</option>
                    <option value="openpose">openpose (포즈만 추출, 전신 이미지 권장)</option>
                    <option value="depth">depth (깊이맵: 몸의 부피·앞뒤 거리까지 따라감)</option>
                    <option value="none">none (업로드 이미지 그대로)</option>
                  </select>

                  {controlnetPreprocessor === 'depth' && (
                    <button
                      className="w-full text-xs bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1 text-neutral-300 disabled:opacity-40"
                      onClick={handleCannyPreview}
                      disabled={!controlnetImage || cannyPreviewLoading}
                      title="첫 사용 때 깊이 추정 모델(약 1.3GB)을 받느라 조금 오래 걸립니다"
                    >
                      {cannyPreviewLoading ? '깊이맵 만드는 중...' : '깊이맵 미리보기'}
                    </button>
                  )}

                  {controlnetPreprocessor === 'openpose' && (
                    <button
                      className="w-full text-xs bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1 text-neutral-300 disabled:opacity-40"
                      onClick={handleCannyPreview}
                      disabled={!controlnetImage || cannyPreviewLoading}
                    >
                      {cannyPreviewLoading ? '포즈 추출 중...' : '포즈 뼈대 미리보기'}
                    </button>
                  )}

                  {controlnetPreprocessor === 'canny' && (
                    <div className="grid grid-cols-2 gap-2">
                      <label className="text-xs text-neutral-400">
                        Low {cannyLow.toFixed(2)}
                        <input
                          type="range"
                          min={0.01}
                          max={0.99}
                          step={0.01}
                          className="w-full"
                          value={cannyLow}
                          onChange={(e) => setCannyLow(Number(e.target.value))}
                        />
                      </label>
                      <label className="text-xs text-neutral-400">
                        High {cannyHigh.toFixed(2)}
                        <input
                          type="range"
                          min={0.01}
                          max={0.99}
                          step={0.01}
                          className="w-full"
                          value={cannyHigh}
                          onChange={(e) => setCannyHigh(Number(e.target.value))}
                        />
                      </label>
                      <button
                        className="col-span-2 text-xs bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1 text-neutral-300 disabled:opacity-40"
                        onClick={handleCannyPreview}
                        disabled={!controlnetImage || cannyPreviewLoading}
                      >
                        {cannyPreviewLoading ? '전처리 중...' : '엣지 미리보기'}
                      </button>
                    </div>
                  )}

                  <label className="text-xs text-neutral-400 block">
                    Strength {cnStrength.toFixed(2)}
                    <input
                      type="range"
                      min={0}
                      max={2}
                      step={0.05}
                      className="w-full"
                      value={cnStrength}
                      onChange={(e) => setCnStrength(Number(e.target.value))}
                    />
                  </label>
                  <div className="grid grid-cols-2 gap-2">
                    <label className="text-xs text-neutral-400">
                      Start {cnStart.toFixed(2)}
                      <input
                        type="range"
                        min={0}
                        max={1}
                        step={0.05}
                        className="w-full"
                        value={cnStart}
                        onChange={(e) => setCnStart(Number(e.target.value))}
                      />
                    </label>
                    <label className="text-xs text-neutral-400">
                      End {cnEnd.toFixed(2)}
                      <input
                        type="range"
                        min={0}
                        max={1}
                        step={0.05}
                        className="w-full"
                        value={cnEnd}
                        onChange={(e) => setCnEnd(Number(e.target.value))}
                      />
                    </label>
                  </div>
                </>
              )}
            </div>
          )}
        </div>

        <div className="card">
          <button
            className="section-toggle"
            onClick={() => setIpOpen((v) => !v)}
          >
            <span>IP-Adapter</span>
            <Chevron open={ipOpen} />
          </button>
          {ipOpen && (
            <div className="mt-2 space-y-2">
              <label className="flex items-center gap-2 text-xs text-neutral-400">
                <input
                  type="checkbox"
                  checked={ipEnabled}
                  onChange={(e) => {
                    setIpEnabled(e.target.checked)
                    if (e.target.checked) {
                      setControlnetEnabled(false)
                      setQwenEnabled(false)
                    }
                  }}
                />
                IP-Adapter 사용 (레퍼런스 이미지의 캐릭터/스타일 참고)
              </label>
              {ipEnabled && (
                <>
                  <input ref={ipFileInputRef} type="file" accept="image/*" className="hidden" onChange={onIpFileSelected} />
                  <button
                    className="w-full text-left text-xs bg-neutral-900 border border-neutral-700 rounded-md px-2 py-1.5 text-neutral-300"
                    onClick={() => ipFileInputRef.current?.click()}
                  >
                    {ipImage ? '📎 레퍼런스 이미지 변경' : '📎 레퍼런스 이미지 선택'}
                  </button>
                  {ipImage && (
                    <img src={ipImage.previewUrl} alt="reference" className="w-16 h-16 object-cover rounded border border-neutral-700" />
                  )}
                  <select
                    className="field field-sm"
                    value={ipModel}
                    onChange={(e) => setIpModel(e.target.value)}
                  >
                    {availableIpadapters.length === 0 && <option value="">IP-Adapter 모델 없음 (models/ipadapter)</option>}
                    {availableIpadapters.map((m) => (
                      <option key={m} value={m}>{m}</option>
                    ))}
                  </select>
                  <select
                    className="field field-sm"
                    value={clipVisionModel}
                    onChange={(e) => setClipVisionModel(e.target.value)}
                  >
                    {availableClipVisions.length === 0 && <option value="">CLIP Vision 모델 없음 (models/clip_vision)</option>}
                    {availableClipVisions.map((m) => (
                      <option key={m} value={m}>{m}</option>
                    ))}
                  </select>
                  <label className="text-xs text-neutral-400 block">
                    Weight {ipWeight.toFixed(2)} (V-Pred 모델은 0.15~0.25 권장, 높이면 화풍 깨짐)
                    <input type="range" min={0} max={1.5} step={0.05} className="w-full" value={ipWeight}
                      onChange={(e) => setIpWeight(Number(e.target.value))} />
                  </label>
                  <div className="grid grid-cols-2 gap-2">
                    <label className="text-xs text-neutral-400">
                      Start {ipStart.toFixed(2)}
                      <input type="range" min={0} max={1} step={0.05} className="w-full" value={ipStart}
                        onChange={(e) => setIpStart(Number(e.target.value))} />
                    </label>
                    <label className="text-xs text-neutral-400">
                      End {ipEnd.toFixed(2)}
                      <input type="range" min={0} max={1} step={0.05} className="w-full" value={ipEnd}
                        onChange={(e) => setIpEnd(Number(e.target.value))} />
                    </label>
                  </div>
                </>
              )}
            </div>
          )}
        </div>

        <div className="card space-y-2">
          <label className="flex items-center gap-2 text-xs text-neutral-400">
            <input type="checkbox" checked={faceDetailer} onChange={(e) => setFaceDetailer(e.target.checked)} />
            Face/Hand Detailer (감지된 영역 자동 재보정)
          </label>
          {faceDetailer && (
            <>
              {availableBbox.length === 0 && (
                <p className="text-xs text-neutral-500">감지 모델 없음 (models/ultralytics/bbox)</p>
              )}
              {availableBbox.map((m) => (
                <label key={m} className="flex items-center gap-2 text-xs text-neutral-300">
                  <input
                    type="checkbox"
                    checked={faceModels.includes(m)}
                    onChange={(e) =>
                      setFaceModels((prev) => (e.target.checked ? [...prev, m] : prev.filter((x) => x !== m)))
                    }
                  />
                  {m.replace('bbox/', '')}
                </label>
              ))}
              <p className="text-xs text-neutral-500">여러 개를 체크하면 순서대로 이어서 보정합니다 (예: 얼굴 → 손)</p>
              <label className="text-xs text-neutral-400 block">
                보정 강도(denoise) {faceDenoise.toFixed(2)}
                <input type="range" min={0.1} max={0.8} step={0.05} className="w-full" value={faceDenoise}
                  onChange={(e) => setFaceDenoise(Number(e.target.value))} />
              </label>
            </>
          )}
        </div>

        <div className="card">
          <button
            className="section-toggle"
            onClick={toggleHistory}
          >
            <span>히스토리</span>
            <Chevron open={historyOpen} />
          </button>
          {historyOpen && (
            <div className="mt-2 space-y-1 max-h-64 overflow-y-auto">
              {historyLoading && <p className="text-xs text-neutral-500">불러오는 중...</p>}
              {!historyLoading && history.length === 0 && (
                <p className="text-xs text-neutral-500">기록이 없습니다.</p>
              )}
              {history.map((h) => (
                <button
                  key={h.id}
                  className="w-full flex items-center gap-2 p-1 rounded hover:bg-neutral-900 text-left"
                  onClick={() => h.image_path && !isVideoUrl(h.image_path) && continueEditing(h.id, h.image_path)}
                >
                  {h.image_path && isVideoUrl(h.image_path) && (
                    <video src={h.image_path} muted className="w-10 h-10 object-cover rounded" />
                  )}
                  {h.image_path && !isVideoUrl(h.image_path) && (
                    <img src={h.image_path} alt="" className="w-10 h-10 object-cover rounded" />
                  )}
                  <span className="text-xs text-neutral-400 truncate">
                    #{h.id} {h.prompt.slice(0, 30)}
                  </span>
                </button>
              ))}
            </div>
          )}
        </div>
      </aside>

      <main className="flex-1 flex flex-col min-w-0 relative">
        <div
          className="pointer-events-none absolute inset-x-0 top-0 h-72 opacity-60"
          style={{ background: 'radial-gradient(60% 100% at 50% 0%, rgba(139,92,246,0.18), transparent 70%)' }}
        />
        <header className="relative px-6 py-3 border-b border-neutral-800/80 bg-neutral-950/40 backdrop-blur">
          <div className="flex items-center gap-3 flex-wrap">
            <h1 className="text-base font-semibold tracking-tight">
              <span className="accent-text">Studio</span>
            </h1>
            <span
              className={`inline-flex items-center gap-1.5 text-xs px-2.5 py-1 rounded-full border ${
                gpu ? 'border-emerald-500/30 bg-emerald-500/10 text-emerald-300' : 'border-amber-500/30 bg-amber-500/10 text-amber-300'
              }`}
              title={gpu ? 'ComfyUI가 실행 중입니다' : '포털에서 ComfyUI를 켜야 생성할 수 있습니다'}
            >
              <span className="relative flex w-1.5 h-1.5">{gpu && <span className="absolute inset-0 rounded-full bg-emerald-400 animate-ping" />}<span className={`relative w-1.5 h-1.5 rounded-full ${gpu ? 'bg-emerald-400' : 'bg-amber-400'}`} /></span>
              {gpu ? 'ComfyUI 연결됨' : 'ComfyUI 꺼짐'}
            </span>
            {gpu && (
              <div className="flex items-center gap-2 text-xs text-neutral-400" title={gpu.name}>
                <span>VRAM</span>
                <div className="w-28 h-1.5 rounded-full bg-neutral-800 overflow-hidden">
                  <div
                    className="h-full rounded-full"
                    style={{
                      width: `${Math.min(100, (gpu.vram_used_mb / Math.max(1, gpu.vram_total_mb)) * 100)}%`,
                      backgroundImage: 'linear-gradient(90deg, var(--accent-from), var(--accent-to))',
                    }}
                  />
                </div>
                <span className="tabular-nums">
                  {(gpu.vram_used_mb / 1024).toFixed(1)} / {(gpu.vram_total_mb / 1024).toFixed(0)} GB
                </span>
              </div>
            )}
            <div className="ml-auto flex items-center gap-2 flex-wrap">
            <GpuUnloadButton online={comfyOnline} onDone={() => void getGpuStatus().then(setGpu).catch(() => setGpu(null))} />
            <QueueButton online={comfyOnline} />
            <button className="chip" onClick={() => setGalleryMode(true)}>
              🖼 갤러리
            </button>
            <DashboardButton onOpen={() => setDashboardMode(true)} />
            </div>
          </div>
        </header>

        <div ref={scrollRef} className="relative flex-1 overflow-y-auto px-6 py-6">
          <div className="max-w-3xl mx-auto space-y-5">
          {/* Hero stays on top; generated cards stack below it. It gets more compact once the chat starts. */}
          {(() => {
            const compact = messages.length > 0
            return (
            <div className={`relative flex flex-col items-center text-center anim-in transition-all duration-500 ${compact ? 'pt-4 pb-2' : 'pt-16 pb-6'}`}>
              <span className="orb w-72 h-72 -top-10 left-[10%]" style={{ background: '#8b5cf6' }} />
              <span className="orb w-64 h-64 top-24 right-[8%]" style={{ background: '#d946ef', animationDelay: '-5s', ['--fx' as string]: '-40px', ['--fy' as string]: '25px' } as CSSProperties} />
              <span className="orb w-56 h-56 top-56 left-[35%]" style={{ background: '#38bdf8', opacity: 0.2, animationDelay: '-9s' }} />
              <div
                className={`relative rounded-2xl grid place-items-center logo-glow transition-all duration-500 ${compact ? 'w-10 h-10 text-lg mb-3' : 'w-14 h-14 text-2xl mb-5'}`}
                style={{ backgroundImage: 'linear-gradient(135deg, var(--accent-from), var(--accent-to))' }}
              >
                ✦
              </div>
              <h2 className={`relative font-semibold tracking-tight transition-all duration-500 ${compact ? 'text-xl' : 'text-3xl'}`}>무엇을 <span className="accent-text">그려 볼까요?</span></h2>
              <p className="relative mt-2 text-sm text-neutral-400 max-w-md">
                태그를 쉼표로 이어 적으면 됩니다. 이미지를 첨부하면 편집하고, 결과에서 바로 영상으로 이어 만들 수 있어요.
              </p>
              {!gpu && (
                <div className="mt-6 w-full max-w-md text-left rounded-xl border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-sm text-amber-200">
                  ComfyUI가 꺼져 있어요. <a className="underline underline-offset-2 hover:text-amber-100" href="https://192.168.50.14" target="_blank" rel="noreferrer">포털</a>에서 ComfyUI를 켠 뒤 생성하세요.
                </div>
              )}
              <div className={`flex flex-wrap justify-center gap-2 max-w-2xl ${compact ? 'mt-4' : 'mt-8'}`}>
                {EXAMPLE_PROMPTS.map((p, i) => (
                  <button key={p} className="chip anim-in" style={{ animationDelay: `${200 + i * 80}ms` }} onClick={() => setPrompt(p)}>
                    {p}
                  </button>
                ))}
                <button
                  className="chip anim-in border-violet-500/40 text-violet-200"
                  style={{ animationDelay: `${200 + EXAMPLE_PROMPTS.length * 80}ms` }}
                  onClick={() => setPrompt(todaysCharacterPrompt())}
                  title="날짜마다 바뀌는 오늘의 캐릭터: 오늘은 모두에게 같은 캐릭터가 나와요"
                >
                  📅 오늘의 캐릭터
                </button>
              </div>
            </div>
            )
          })()}
          {messages.map((m, idx) =>
            m.role === 'ai' && m.group ? (
              // the whole batch is drawn at its first card; the other cards of the batch draw nothing
              messages.findIndex((x) => x.group === m.group) === idx ? renderBatch(m.group, messages.filter((x) => x.group === m.group)) : null
            ) : m.role === 'user' ? (
              <div key={m.id} className="flex justify-end anim-in">
                <div className="max-w-xl rounded-2xl rounded-br-md px-4 py-2.5 text-sm space-y-2 text-white shadow-lg shadow-violet-900/30" style={{ backgroundImage: 'linear-gradient(135deg, #6d28d9, #a21caf)' }}>
                  {m.sourceImageUrl && (
                    <img src={m.sourceImageUrl} alt="원본" className="rounded-lg max-h-40 ring-1 ring-white/20" />
                  )}
                  {m.text}
                </div>
              </div>
            ) : (
              <div key={m.id} className="flex justify-start anim-in">
                <div className="max-w-xl w-fit card rounded-2xl rounded-bl-md px-4 py-3 text-sm space-y-3">
                  {m.note && <p className="text-xs text-neutral-400 whitespace-pre-line">{m.note}</p>}
                  {m.status === 'note' && <p className="text-neutral-300 whitespace-pre-line">{m.text}</p>}
                  {(m.status === 'queued' || m.status === 'running') && (() => {
                    const pct = genPercent(m)
                    const label =
                      m.status === 'queued' && m.stage === '취소하는 중...'
                        ? m.stage
                        : m.status === 'queued'
                        ? m.ahead && m.ahead > 0
                          ? `대기열 ${m.ahead + 1}번째 (앞에 ${m.ahead}개 작업)`
                          : '대기 중...'
                        : `${m.segment ? `[구간 ${m.segment[0]}/${m.segment[1]}] ` : ''}${m.stage ?? '준비 중'}`
                    return (
                      <div className="space-y-2.5 w-80 max-w-full">
                        <div
                          className="gen-canvas"
                          style={{ aspectRatio: String(m.aspect ?? 1), ['--noise' as string]: String(Math.max(0.15, 0.8 - pct / 140)) } as CSSProperties}
                        >
                          <span className="shine" />
                          <div className="absolute inset-0 grid place-items-center text-center px-4">
                            <div>
                              <p className="text-4xl font-semibold tabular-nums text-white/90 drop-shadow">
                                {m.status === 'running' && pct > 0 ? `${pct}%` : '✦'}
                              </p>
                              <p className="mt-1.5 text-xs text-white/75 breathe">{label}</p>
                            </div>
                          </div>
                        </div>
                        <div className="progress-track">
                          <div className="progress-fill" style={{ width: `${m.status === 'running' ? Math.max(4, pct) : 2}%` }} />
                        </div>
                        {(m.status === 'running' || m.status === 'queued') && (
                          <div className="flex items-center justify-between gap-2">
                            <p className="text-xs text-neutral-500">
                              {m.status === 'queued' ? '순서를 기다리는 중' : m.progress && m.progress.max > 0 ? `${m.progress.value}/${m.progress.max} 스텝` : m.stage ?? '준비 중'}
                              {m.startedAt !== undefined && ` · 경과 ${formatDuration((clock - m.startedAt) / 1000)}`}
                              {m.progress?.eta != null && ` · 남은 약 ${formatDuration(m.progress.eta)}`}
                            </p>
                            <button className="text-xs text-red-400 hover:text-red-300 shrink-0" onClick={() => handleCancel(m.generationId)}>
                              ✕ 취소
                            </button>
                          </div>
                        )}
                      </div>
                    )
                  })()}
                  {m.status === 'cancelled' && <p className="text-neutral-500">취소됨</p>}
                  {m.status === 'error' && <p className="text-red-400">오류: {m.text}</p>}
                  {m.status === 'done' && m.imageUrl && isVideoUrl(m.imageUrl) && (
                    <>
                      <video src={m.imageUrl} controls loop muted autoPlay playsInline className="reveal rounded-xl max-w-full max-h-[70vh] shadow-2xl shadow-black/40 ring-1 ring-white/5" />
                      <div className="flex flex-wrap gap-2">
                        {m.generationId && interpAvailable && (
                          <button className="chip" onClick={() => smoothVideo(m.generationId!)}>
                            🎞 부드럽게 (프레임 2배, 약 10초)
                          </button>
                        )}
                        {m.generationId && videoUpscaleAvailable && (
                          <button className="chip" onClick={() => upscaleVideo(m.generationId!)}>
                            🔍 2배 업스케일 (SeedVR2, 몇 분)
                          </button>
                        )}
                        {m.generationId && (
                          <>
                            <a className="chip" href={videoGifUrl(m.generationId)} download title="반복 재생되는 GIF로 받기 (400px, 12fps, 디스코드에 올리기 좋은 크기)">
                              🎞 GIF로 받기
                            </a>
                            <a
                              className="chip"
                              href={videoGifUrl(m.generationId, 'pingpong')}
                              download
                              title="앞으로 재생한 뒤 거꾸로 돌아오는 GIF: 처음과 끝이 달라도 끊김 없이 반복돼요"
                            >
                              🔁 왕복 GIF
                            </a>
                            {m.motionRef && (
                              <a className="chip" href={videoCompareUrl(m.generationId)} download title="참고 영상과 결과를 나란히 놓은 GIF (자랑하기 좋아요)">
                                🆚 원본과 나란히
                              </a>
                            )}
                          </>
                        )}
                      </div>
                    </>
                  )}
                  {m.status === 'done' && m.imageUrl && !isVideoUrl(m.imageUrl) && (
                    <>
                      <a href={m.imageUrl} target="_blank" rel="noreferrer"><img src={m.imageUrl} alt="generated" className="reveal bg-checker rounded-xl max-w-full shadow-2xl shadow-black/40 ring-1 ring-white/5" /></a>
                      <div className="flex flex-wrap gap-2">
                        <button
                          className="chip"
                          onClick={() => m.generationId && continueEditing(m.generationId, m.imageUrl!)}
                        >
                          🔁 이 이미지로 계속 편집
                        </button>
                        <button
                          className="chip"
                          onClick={() => m.generationId && startVideo(m.generationId, m.imageUrl!)}
                        >
                          🎬 영상으로 만들기
                        </button>
                        {m.generationId && (scailAvailable || animateAvailable || controlAvailable) && (
                          <button
                            className="chip"
                            title="참고 영상이나 움직이는 GIF를 골라 이 캐릭터가 그 동작을 따라 하게 해요"
                            onClick={() => pickDanceClip(m.generationId!, m.imageUrl!)}
                          >
                            🕺 춤추게 하기
                          </button>
                        )}
                        {videoSource && hqAvailable && m.generationId && videoSource.generationId !== m.generationId && (
                          <button className="chip" onClick={() => setVideoEnd({ generationId: m.generationId!, imageUrl: m.imageUrl! })}>
                            🏁 영상의 끝 이미지로
                          </button>
                        )}
                        <button
                          className="chip"
                          onClick={() => m.generationId && saveAsCharacter(m.generationId)}
                        >
                          👤 캐릭터로 저장
                        </button>
                        {upscaleAvailable && m.generationId && (
                          <>
                            <button className="chip" onClick={() => void runUpscale(2, { sourceGenerationId: m.generationId! }, m.imageUrl)}>
                              🔍 2배 업스케일
                            </button>
                            <button className="chip" onClick={() => void runUpscale(4, { sourceGenerationId: m.generationId! }, m.imageUrl)}>
                              4배
                            </button>
                          </>
                        )}
                      </div>
                    </>
                  )}
                </div>
              </div>
            ),
          )}
          </div>
        </div>

        <div className="relative px-6 pb-5 pt-2">
          <div className="max-w-3xl mx-auto space-y-2">
          {videoSource && (
            <div className="flex flex-wrap items-center gap-2 bg-neutral-900 border border-neutral-700 rounded-lg px-2 py-1.5 w-fit">
              <img src={videoSource.imageUrl} alt="video source" className="w-10 h-10 object-cover rounded" />
              <span className="text-xs text-neutral-400">
                {videoControl
                  ? videoControlType === 'scail_replace'
                    ? '🎬 참고 영상 속 사람을 이 캐릭터로 바꿔 넣습니다'
                    : '🎬 이 캐릭터가 참고 영상의 동작을 따라 합니다'
                  : '🎬 이 이미지를 영상으로 (원하는 움직임을 입력)'}
              </span>
              {videoControl ? (
                <span className="flex items-center gap-1 text-xs text-sky-300" title={videoControl.name}>
                  🕺 {videoControl.name.length > 18 ? `${videoControl.name.slice(0, 15)}…` : videoControl.name}
                  <select
                    className="bg-neutral-950 border border-neutral-700 rounded px-1 py-0.5 text-xs text-neutral-200"
                    value={videoControlType}
                    onChange={(e) => setVideoControlType(e.target.value as VideoControlType)}
                    title="참고 영상에서 무엇을 따라 할지: SCAIL-2(14B, 약 5분, 뼈대 없이 영상을 그대로 따라 해서 애니·치비 GIF에 가장 잘 맞음), 애니메이트(14B, 몸동작과 표정까지, 사람 비율 영상에 적합), 포즈(5B, 뼈대만, 체형·옷은 이미지대로), 깊이(몸의 입체 윤곽까지), 윤곽선(선 모양까지 가장 비슷하게), 그대로(이미 포즈·깊이 영상일 때)"
                  >
                    {scailAvailable && <option value="scail">SCAIL-2 (14B, 추천)</option>}
                    {scailAvailable && <option value="scail_replace">SCAIL-2 장면에 넣기 (참고 영상 배경 그대로)</option>}
                    {animateAvailable && <option value="animate">애니메이트 (14B, 표정까지)</option>}
                    {controlAvailable && (
                      <>
                    <option value="pose">포즈</option>
                    <option value="depth">깊이</option>
                    <option value="canny">윤곽선</option>
                    <option value="none">그대로</option>
                      </>
                    )}
                  </select>
                  <label className="text-neutral-500" title="참고 영상의 몇 초부터 쓸지 (그 뒤로 영상 길이만큼만 씁니다)">
                    시작{' '}
                    <input
                      type="number"
                      min={0}
                      max={3600}
                      step={0.5}
                      className="w-12 bg-neutral-950 border border-neutral-700 rounded px-1 py-0.5 text-xs text-neutral-200"
                      value={videoControlStart}
                      onChange={(e) => setVideoControlStart(Math.max(0, Math.min(3600, Number(e.target.value) || 0)))}
                    />
                    초
                  </label>
                  {videoAnimate && (
                    <label
                      className={`flex items-center gap-1 ${videoLength > 49 ? 'text-neutral-600' : 'text-neutral-400'}`}
                      title={videoLength > 49 ? '고해상도는 3초까지만 돼요 (5초는 GPU 메모리가 모자라요)' : '704px로 만들어 선과 손이 더 또렷해요. 대신 1.7배쯤 오래 걸려요 (3초 영상 약 8분)'}
                    >
                      <input type="checkbox" checked={videoControlHd && videoLength <= 49} disabled={videoLength > 49} onChange={(e) => setVideoControlHd(e.target.checked)} />
                      고해상도
                    </label>
                  )}
                  <button className="text-neutral-500 hover:text-neutral-300" onClick={() => setVideoControl(null)}>✕</button>
                </span>
              ) : (
                (controlAvailable || animateAvailable || scailAvailable) &&
                !videoEnd && (
                  <label
                    className="chip !text-[11px] !px-2 !py-0.5 cursor-pointer"
                    title="참고 영상이나 움직이는 GIF(춤, 동작 등)를 올리면 이 이미지의 캐릭터가 그 움직임을 따라 합니다. 앞부분 몇 초만 쓰고, 짧은 GIF는 반복해서 채웁니다. 이미지와 참고 영상의 구도(전신/상반신)를 맞추고, 컷 전환이나 카메라 휙 돌리기가 없는 한 장면짜리 영상을 쓰면 결과가 좋아요"
                  >
                    🕺 동작 참고 영상
                    <input
                      type="file"
                      accept="video/*,image/gif"
                      className="hidden"
                      onChange={(e) => {
                        const f = e.target.files?.[0]
                        if (f && f.size > 200 * 1024 * 1024) {
                          alert('참고 영상은 200 MB까지 올릴 수 있어요.')
                        } else if (f) {
                          setVideoControl(f)
                          setVideoControlStart(0)
                          if (scailAvailable) setVideoControlType('scail')
                          else if (animateAvailable) setVideoControlType('animate')
                          else if (videoControlType === 'animate' || videoControlType === 'scail' || videoControlType === 'scail_replace') setVideoControlType('pose')
                        }
                        e.target.value = ''
                      }}
                    />
                  </label>
                )
              )}
              {videoControl ? null : videoEnd ? (
                <span className="flex items-center gap-1 text-xs text-neutral-400" title="이 장면에서 끝나도록 만듭니다 (고화질 14B)">
                  🏁 <img src={videoEnd.imageUrl} alt="video end" className="w-10 h-10 object-cover rounded" />
                  <button className="text-neutral-500 hover:text-neutral-300" onClick={() => setVideoEnd(null)}>✕</button>
                </span>
              ) : (
                hqAvailable && (
                  <label
                    className="chip !text-[11px] !px-2 !py-0.5 cursor-pointer"
                    title="끝 이미지를 정하면 그 장면에서 끝나도록 이어 만듭니다 (고화질 14B, 약 5분). 기록의 🏁 버튼으로도 고를 수 있어요"
                  >
                    🏁 끝 이미지
                    <input
                      type="file"
                      accept="image/*"
                      className="hidden"
                      onChange={(e) => {
                        const f = e.target.files?.[0]
                        if (f) setVideoEnd({ file: f, imageUrl: URL.createObjectURL(f) })
                        e.target.value = ''
                      }}
                    />
                  </label>
                )
              )}
              {!videoControl && (
              <select
                className="bg-neutral-950 border border-neutral-700 rounded px-1 py-0.5 text-xs"
                value={videoEnd ? 'high' : videoQuality}
                disabled={videoEnd !== null}
                onChange={(e) => setVideoQuality(e.target.value as 'fast' | 'high')}
                title="빠름: Wan 2.2 5B, 약 2~3분. 고화질: Wan 2.2 14B(GGUF) + 4스텝 가속, 약 5분이 걸리고 서버 메모리를 많이 씁니다"
              >
                <option value="fast">빠름 (5B, 약 2~3분)</option>
                <option value="high" disabled={!hqAvailable}>고화질 (14B, 약 5분)</option>
              </select>
              )}
              <select
                className="bg-neutral-950 border border-neutral-700 rounded px-1 py-0.5 text-xs"
                value={videoLength}
                onChange={(e) => setVideoLength(Number(e.target.value))}
              >
                {videoLong ? (
                  <>
                    <option value={33}>2초</option>
                    <option value={49}>3초</option>
                    <option value={81}>5초</option>
                  </>
                ) : (
                  <>
                    <option value={25}>1초</option>
                    <option value={49}>2초</option>
                  </>
                )}
              </select>
              {interpAvailable && (
                <select
                  className="bg-neutral-950 border border-neutral-700 rounded px-1 py-0.5 text-xs"
                  value={videoInterp}
                  onChange={(e) => setVideoInterp(Number(e.target.value))}
                  title="프레임 보간(RIFE): 프레임을 늘려 움직임을 부드럽게 합니다 (수 초 추가)"
                >
                  <option value={1}>보간 끄기</option>
                  <option value={2}>부드럽게 2배</option>
                </select>
              )}
              {!videoEnd && !videoControl && (
              <select
                className="bg-neutral-950 border border-neutral-700 rounded px-1 py-0.5 text-xs"
                value={videoSegments}
                onChange={(e) => setVideoSegments(Number(e.target.value))}
                title={`이어 붙이기: 앞 구간의 마지막 프레임에서 다음 구간을 이어 만듭니다. 구간마다 ${videoHq ? '약 5분' : '약 2~3분'}, 인물이 조금씩 변할 수 있습니다`}
              >
                {Array.from({ length: videoHq ? 3 : 5 }, (_, i) => i + 1).map((n) => {
                  const seconds = Math.round(((videoLength - 1) / (videoHq ? 16 : 24)) * n)
                  return (
                    <option key={n} value={n}>
                      {n === 1 ? '1구간' : `${n}구간 (약 ${seconds}초)`}
                    </option>
                  )
                })}
              </select>
              )}
              {!videoLong && (
                <label className="text-xs text-neutral-500">
                  스텝{' '}
                  <input
                    type="number"
                    min={10}
                    max={30}
                    className="w-12 bg-neutral-950 border border-neutral-700 rounded px-1 py-0.5 text-xs"
                    value={videoSteps}
                    onChange={(e) => setVideoSteps(Math.max(10, Math.min(30, Number(e.target.value) || 20)))}
                  />
                </label>
              )}
              <button className="text-xs text-neutral-500 hover:text-neutral-300" onClick={() => setVideoSource(null)}>
                ✕
              </button>
            </div>
          )}
          {sourceImage && (
            <div className="flex items-center gap-2 bg-neutral-900 border border-neutral-700 rounded-lg px-2 py-1.5 w-fit">
              <img src={sourceImageUrl()!} alt="source" className="w-10 h-10 object-cover rounded" />
              <span className="text-xs text-neutral-400">
                {maskBlob ? '마스크 적용됨 (인페인팅)' : '이 이미지 편집 중'}
              </span>
              <button
                className="text-xs text-violet-400 hover:text-violet-300"
                onClick={() => setMaskEditorOpen(true)}
              >
                🖌 마스크로 편집
              </button>
              {upscaleAvailable && !maskBlob && (
                <>
                  <button className="text-xs text-violet-400 hover:text-violet-300" onClick={() => upscaleSource(2)} title="프롬프트 없이 이 이미지만 키웁니다">
                    🔍 2배 업스케일
                  </button>
                  <button className="text-xs text-violet-400 hover:text-violet-300" onClick={() => upscaleSource(4)}>
                    4배
                  </button>
                </>
              )}
              {maskBlob && (
                <button className="text-xs text-neutral-500 hover:text-neutral-300" onClick={() => setMaskBlob(null)}>
                  마스크 해제
                </button>
              )}
              <button className="text-xs text-neutral-500 hover:text-neutral-300" onClick={clearSource}>
                ✕
              </button>
            </div>
          )}
          {sourceImage && qwenEnabled && qwenAvailable.edit && !maskBlob && (
            <div className="flex flex-wrap items-center gap-2 bg-neutral-900 border border-neutral-700 rounded-lg px-2 py-1.5 w-fit">
              <span className="text-xs text-neutral-400" title="Qwen 편집에 그림을 2장 더 줄 수 있습니다. 위 그림이 Picture 1이고, 추가한 순서대로 Picture 2, 3이 됩니다.">
                Qwen 참고 그림
              </span>
              {qwenRefs.map((r, i) => (
                <span key={r.previewUrl} className="flex items-center gap-1 text-xs text-neutral-400">
                  {i + 2}번 <img src={r.previewUrl} alt={`Picture ${i + 2}`} className="w-10 h-10 object-cover rounded" />
                  <button
                    className="text-neutral-500 hover:text-neutral-300"
                    onClick={() => setQwenRefs((prev) => prev.filter((p) => p !== r))}
                  >
                    ✕
                  </button>
                </span>
              ))}
              {qwenRefs.length < 2 && (
                <label className="chip !text-[11px] !px-2 !py-0.5 cursor-pointer">
                  + {qwenRefs.length + 2}번 그림
                  <input
                    type="file"
                    accept="image/*"
                    className="hidden"
                    onChange={(e) => {
                      const f = e.target.files?.[0]
                      if (f) setQwenRefs((prev) => [...prev, { file: f, previewUrl: URL.createObjectURL(f) }].slice(0, 2))
                      e.target.value = ''
                    }}
                  />
                </label>
              )}
              <span
                className="text-[11px] text-neutral-500"
                title="2번 그림에 사람이 있으면 그 사람까지 그려 넣는 경우가 있어서, 사람은 1번 그림의 한 명뿐이라고 적어 주면 잘 됩니다. 사람 없이 옷만 있는 그림이면 더 좋습니다."
              >
                예: Replace the outfit of the girl in Picture 1 with the outfit from Picture 2. Only one person: do not add the person from Picture 2.
              </span>
            </div>
          )}
      {maskEditorOpen && sourceImage && (
            <MaskEditor
              imageUrl={sourceImageUrl()!}
              onCancel={() => setMaskEditorOpen(false)}
              onConfirm={(blob) => {
                setMaskBlob(blob)
                setMaskEditorOpen(false)
                setDenoise(0.85)
              }}
            />
          )}
          <div className="composer shadow-2xl shadow-black/40"><div className="composer-inner flex items-center gap-2 p-1.5">
            <input ref={danceInputRef} type="file" accept="video/*,image/gif" className="hidden" onChange={(e) => { onDanceClip(e.target.files?.[0]); e.target.value = '' }} />
      <input ref={fileInputRef} type="file" accept="image/*" className="hidden" onChange={onFileSelected} />
            <button
              className="shrink-0 w-10 h-10 flex items-center justify-center rounded-xl text-neutral-400 hover:text-neutral-100 hover:bg-neutral-800"
              onClick={pickFile}
              title="이미지 업로드"
            >
              📎
            </button>
            <button
              className="shrink-0 w-10 h-10 flex items-center justify-center rounded-xl text-neutral-400 hover:text-neutral-100 hover:bg-neutral-800"
              onClick={() => setPromptHistoryOpen(true)}
              title="이전 프롬프트 불러오기"
              aria-label="프롬프트 기록"
            >
              🕘
            </button>
            {!videoSource && !sourceImage && !qwenEnabled && (
              <button
                className="shrink-0 w-10 h-10 flex items-center justify-center rounded-xl text-neutral-400 hover:text-neutral-100 hover:bg-neutral-800"
                onClick={() => setPrompt(randomCharacterPrompt())}
                title="랜덤 캐릭터: 머리색·눈·옷·표정·포즈·배경을 무작위로 골라 프롬프트를 채워요 (누를 때마다 바뀜)"
                aria-label="랜덤 캐릭터"
              >
                🎲
              </button>
            )}
            <TagSuggestField
              dropUp
              className="w-full bg-transparent border-0 px-2 py-2 text-sm focus:!shadow-none placeholder:text-neutral-500"
              placeholder={videoSource ? '영어로 움직임을 적어주세요. 예: The girl walks toward the camera, hair flowing' : sourceImage ? '이미지를 어떻게 바꿀까요?' : '이미지를 어떻게 만들까요?'}
              value={prompt}
              onChange={setPrompt}
              onEnter={handleGenerate}
            />
            {batchAllowed && (
              <div className="shrink-0 flex items-center rounded-xl border border-neutral-700 text-xs" title="한 번에 만들 장수 (한 장씩 차례로 만들어집니다)">
                <button
                  className="w-7 h-9 text-neutral-400 hover:text-neutral-100 disabled:opacity-30"
                  onClick={() => setBatchCount((n) => Math.max(1, n - 1))}
                  disabled={batchCount <= 1}
                  aria-label="장수 줄이기"
                >
                  −
                </button>
                <span className="w-9 text-center tabular-nums" aria-live="polite">{batchCount}장</span>
                <button
                  className="w-7 h-9 text-neutral-400 hover:text-neutral-100 disabled:opacity-30"
                  onClick={() => setBatchCount((n) => Math.min(MAX_BATCH, n + 1))}
                  disabled={batchCount >= MAX_BATCH}
                  aria-label="장수 늘리기"
                >
                  +
                </button>
              </div>
            )}
            <button
              className="btn-primary shrink-0 rounded-xl px-5 py-2.5 text-sm"
              onClick={handleGenerate}
              disabled={!prompt.trim() || !checkpoint}
            >
              {batchAllowed && batchCount > 1 ? `생성 ×${batchCount}` : '생성'}
            </button>
          </div></div>
          </div>
        </div>
      </main>
      {civitaiOpen && (
        <CivitaiPanel
          onClose={() => setCivitaiOpen(false)}
          onInstalled={() => getLoras().then(setAvailableLoras).catch(() => {})}
          onApply={applyCivitaiLora}
        />
      )}
      {promptHistoryOpen && (
        <PromptHistory
          prefixes={[promptPrefix, DEFAULT_PROMPT_PREFIX, `${DEFAULT_PROMPT_PREFIX} safe,`]}
          checkpoints={checkpoints}
          onClose={() => setPromptHistoryOpen(false)}
          onUsePrompt={usePastPrompt}
          onUseSettings={usePastSettings}
        />
      )}
    </div>
  )
}

export default App
