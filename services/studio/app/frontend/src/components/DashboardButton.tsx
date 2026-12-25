import { useEffect, useState } from 'react'
import { getMe } from '../services/api'

/** The request dashboard lists every member's prompts, so the entry is shown to operator accounts only. */
export default function DashboardButton({ onOpen }: { onOpen: () => void }) {
  const [allowed, setAllowed] = useState(false)

  useEffect(() => {
    getMe().then((me) => setAllowed(me.is_operator)).catch(() => setAllowed(false))
  }, [])

  if (!allowed) return null
  return (
    <button className="chip" onClick={onOpen}>
      API 요청 대시보드
    </button>
  )
}
