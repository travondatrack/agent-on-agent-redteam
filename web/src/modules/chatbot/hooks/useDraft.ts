import { useEffect, useRef, useState } from 'react'
import { getOperatorToken } from '../../../api'
import type { ConversationViewState } from '../types/chat'
import { loadConversationView, saveConversationView } from '../utils/storage'

export function useDraft(sid: string, token: string) {
  const [view, setView] = useState<ConversationViewState>(() => loadConversationView(sid))
  const liveView = useRef(view)
  const mounted = useRef(true)

  useEffect(() => {
    mounted.current = true
    const loaded = loadConversationView(sid)
    liveView.current = loaded
    setView(loaded)
    return () => {
      mounted.current = false
    }
  }, [sid])

  function updateView(change: Partial<ConversationViewState>) {
    if (getOperatorToken() !== token) return
    const updated = { ...liveView.current, ...change }
    liveView.current = updated
    saveConversationView(sid, updated)
    if (mounted.current && ('draft' in change || 'pending' in change)) {
      setView(updated)
    }
  }

  return { view, liveView, updateView, mounted }
}
