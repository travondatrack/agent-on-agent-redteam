import type { ConversationViewState } from '../types/chat'

export function readSessionStorage(key: string): string | null {
  try {
    return sessionStorage.getItem(key)
  } catch {
    return null
  }
}

export function writeSessionStorage(key: string, value: string | null): void {
  try {
    if (value === null) sessionStorage.removeItem(key)
    else sessionStorage.setItem(key, value)
  } catch {
    /* Session storage may be unavailable. */
  }
}

export function readLocalStorage(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

export function writeLocalStorage(key: string, value: string): void {
  try {
    localStorage.setItem(key, value)
  } catch {
    /* Local storage may be unavailable. */
  }
}

export function loadConversationView(sid: string): ConversationViewState {
  const raw = readSessionStorage('aegis-chat-view:' + sid)
  if (!raw) return { draft: '' }
  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object') {
      return {
        draft: typeof parsed.draft === 'string' ? parsed.draft : '',
        pending: parsed.pending,
        scroll: typeof parsed.scroll === 'number' ? parsed.scroll : undefined,
        anchor: parsed.anchor,
      }
    }
  } catch {
    /* Ignore malformed view state. */
  }
  return { draft: '' }
}

export function saveConversationView(sid: string, view: ConversationViewState): void {
  writeSessionStorage('aegis-chat-view:' + sid, JSON.stringify(view))
}

export function clearConversationView(sid: string): void {
  writeSessionStorage('aegis-chat-view:' + sid, null)
}
