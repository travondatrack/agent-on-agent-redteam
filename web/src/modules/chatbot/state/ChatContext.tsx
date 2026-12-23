import { createContext, createElement, useContext, useEffect, useState, type ReactNode } from 'react'
import { QueryClient, useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { WorkbenchError } from '../../../api'
import {
  fetchCapabilities,
  fetchChatStatus,
  fetchMessagesPage,
  fetchSessionsPage,
} from '../services/chatApi'

type Access = {
  token: string
  openAuth: () => void
  client: QueryClient
}

const Context = createContext<Access | null>(null)

export function ChatScope({
  token,
  openAuth,
  children,
}: Omit<Access, 'client'> & { children: ReactNode }) {
  const [client] = useState(
    () =>
      new QueryClient({
        defaultOptions: { queries: { retry: false, networkMode: 'always' } },
      }),
  )
  useEffect(() => () => client.clear(), [client])
  return createElement(Context.Provider, { value: { token, openAuth, client } }, children)
}

export function useAccess(): Access {
  const access = useContext(Context)
  if (!access) throw new Error('Chat workspace unavailable')
  return access
}

export function useChatStatus() {
  return useQuery({
    queryKey: ['chat/status'],
    networkMode: 'always',
    retry: false,
    queryFn: async ({ signal }) => {
      try {
        return (await fetchChatStatus(signal)).enabled
      } catch (err) {
        if (err instanceof WorkbenchError && err.status === 404) return false
        throw err
      }
    },
  })
}

export function useCapabilities() {
  const { token, client } = useAccess()
  return useQuery(
    {
      queryKey: ['capabilities'],
      enabled: !!token,
      queryFn: ({ signal }) => fetchCapabilities(token, signal),
    },
    client,
  )
}

export function useSessions() {
  const { token, client } = useAccess()
  return useInfiniteQuery(
    {
      queryKey: ['sessions'],
      enabled: !!token,
      initialPageParam: '',
      queryFn: ({ pageParam, signal }) =>
        fetchSessionsPage(token, pageParam || undefined, signal),
      getNextPageParam: page => page.next_cursor,
    },
    client,
  )
}

export function useHistory(sid: string) {
  const { token, client } = useAccess()
  return useInfiniteQuery(
    {
      queryKey: ['history', sid],
      enabled: !!token && !!sid,
      initialPageParam: 0,
      queryFn: ({ pageParam, signal }) =>
        fetchMessagesPage(token, sid, pageParam || undefined, signal),
      getNextPageParam: page => page.next_before_seq,
    },
    client,
  )
}
