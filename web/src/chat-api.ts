import { createContext, createElement, useContext, useEffect, useState, type ReactNode } from 'react'
import { QueryClient, useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { request, WorkbenchError } from './api'

export type Source = { kind: 'web_sqlite' | 'cli_snapshot' | 'archive'; label: string; run_key: string; run_id: string }
export type Session = { id: string; title: string; updated_at: string; source: Source | null; source_pin: string | null; language: 'vi' | 'en' }
export type Citation = { id: string; kind: string; label: string; turn_index: number | null; href?: string }
export type Exchange = {
  seq: number; request_id: string; user_text: string
  answer: { status: string; text: string; citations: Citation[]; timeline_changes: { before: string; after: string }[]
    presentation?: 'prose' | 'comparison' | 'timeline' | 'sources' | null
    paragraphs?: { text: string; sources: string[]; role?: string; author?: 'local' | 'deepseek' }[] }
}
export type Excerpt = { id: string; kind: string; sequence: number; text: string; turn_index: number | null; redacted?: boolean; truncated?: boolean }
export type Payload = { request_id: string; text: string; intent_hint?: string }
export type HistoryPage = { items: Exchange[]; session: Session; next_before_seq: number | null }
export type SessionsPage = { items: Session[]; next_cursor: string | null }

export type RunBinding = { key: string; id: string; pin: string }
export function belongsToRun(session: Session, run: RunBinding) {
  return session.source_pin === run.pin && session.source?.run_key === run.key && session.source.run_id === run.id
}

type Access = { token: string; openAuth: () => void; client: QueryClient }
const Context = createContext<Access | null>(null)
export function ChatScope({ token, openAuth, children }: Omit<Access, 'client'> & { children: ReactNode }) {
  const [client] = useState(() => new QueryClient({ defaultOptions: { queries: { retry: false, networkMode: 'always' } } }))
  useEffect(() => () => client.clear(), [client])
  return createElement(Context.Provider, { value: { token, openAuth, client } }, children)
}
export function useAccess() {
  const access = useContext(Context)
  if (!access) throw new Error('Chat workspace unavailable')
  return access
}
export function chat<T>(token: string, path: string, method = 'GET', body?: unknown, signal?: AbortSignal) {
  return request<T>('chat/' + path, method, body, signal, token)
}
export function useChatStatus() {
  return useQuery({ queryKey: ['chat/status'], networkMode: 'always', retry: false, queryFn: async ({ signal }) => {
    try { return (await chat<{ enabled: boolean }>('', 'status', 'GET', undefined, signal)).enabled }
    catch (err) { if (err instanceof WorkbenchError && err.status === 404) return false; throw err }
  } })
}
export function useSessions() {
  const { token, client } = useAccess()
  return useInfiniteQuery({ queryKey: ['sessions'], enabled: !!token, initialPageParam: '',
    queryFn: ({ pageParam, signal }) => chat<SessionsPage>(token, 'sessions' +
      (pageParam ? '/page/' + encodeURIComponent(pageParam) : ''), 'GET', undefined, signal),
    getNextPageParam: page => page.next_cursor,
  }, client)
}
export function useHistory(sid: string) {
  const { token, client } = useAccess()
  return useInfiniteQuery({ queryKey: ['history', sid], initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => chat<HistoryPage>(token, 'sessions/' + sid + '/messages' +
      (pageParam ? '/before/' + pageParam : ''), 'GET', undefined, signal),
    getNextPageParam: page => page.next_before_seq,
  }, client)
}
export function safePath(path: string | undefined) {
  return path && /^\/(?:help|runs|coverage|evidence|analytics)(?:\/[a-zA-Z0-9_-]+)?$/.test(path) ? path : undefined
}
