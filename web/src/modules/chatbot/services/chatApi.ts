import { request, type CampaignSummary, type Run, type RunDetail } from '../../../api'
import type {
  Capabilities,
  Excerpt,
  Exchange,
  HistoryPage,
  Language,
  Payload,
  RunBinding,
  Session,
  SessionsPage,
} from '../types/chat'

export type RunPage = {
  items: Run[]
  total: number
  page: number
  pages: number
}

export function chatRequest<T>(
  token: string,
  path: string,
  method = 'GET',
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  return request<T>('chat/' + path, method, body, signal, token)
}

export function fetchChatStatus(signal?: AbortSignal): Promise<{ enabled: boolean }> {
  return chatRequest<{ enabled: boolean }>('', 'status', 'GET', undefined, signal)
}

export function fetchCapabilities(token: string, signal?: AbortSignal): Promise<Capabilities> {
  return chatRequest<Capabilities>(token, 'capabilities', 'GET', undefined, signal)
}

export function fetchSessionsPage(
  token: string,
  cursor?: string,
  signal?: AbortSignal,
): Promise<SessionsPage> {
  const path = cursor ? 'sessions/page/' + encodeURIComponent(cursor) : 'sessions'
  return chatRequest<SessionsPage>(token, path, 'GET', undefined, signal)
}

export function createHelpSession(token: string, language: Language = 'en'): Promise<Session> {
  return chatRequest<Session>(token, 'sessions', 'POST', { scope: { kind: 'help' }, language })
}

export function createRunSession(
  token: string,
  runKey: string,
  expectedPin?: string,
  language: Language = 'en',
): Promise<Session> {
  return chatRequest<Session>(token, 'sessions', 'POST', {
    scope: { kind: 'run', run_key: runKey },
    expected_pin: expectedPin,
    language,
  })
}

export function createCampaignSession(
  token: string,
  campaignId: string,
  language: Language = 'en',
): Promise<Session> {
  return chatRequest<Session>(token, 'sessions/campaign', 'POST', {
    campaign_id: campaignId,
    language,
  })
}

export function createCompareSession(
  token: string,
  runKeys: string[],
  language: Language = 'en',
): Promise<Session> {
  return chatRequest<Session>(token, 'sessions/compare', 'POST', {
    run_keys: runKeys,
    language,
  })
}

export function fetchCampaignsReadOnly(signal?: AbortSignal): Promise<CampaignSummary[]> {
  return request<CampaignSummary[]>('/api/campaigns', 'GET', undefined, signal)
}

export function renameSession(token: string, sid: string, title: string): Promise<Session> {
  return chatRequest<Session>(token, 'sessions/' + encodeURIComponent(sid), 'PUT', { title })
}

export function deleteSession(token: string, sid: string): Promise<void> {
  return chatRequest<void>(token, 'sessions/' + encodeURIComponent(sid), 'DELETE')
}

export function fetchMessagesPage(
  token: string,
  sid: string,
  beforeSeq?: number,
  signal?: AbortSignal,
): Promise<HistoryPage> {
  const path =
    'sessions/' +
    encodeURIComponent(sid) +
    '/messages' +
    (beforeSeq ? '/before/' + beforeSeq : '')
  return chatRequest<HistoryPage>(token, path, 'GET', undefined, signal)
}

export function sendMessage(
  token: string,
  sid: string,
  payload: Payload,
  signal?: AbortSignal,
): Promise<Exchange> {
  return chatRequest<Exchange>(
    token,
    'sessions/' + encodeURIComponent(sid) + '/messages',
    'POST',
    payload,
    signal,
  )
}

export function fetchExcerpt(
  token: string,
  sid: string,
  seq: number,
  eid: string,
  signal?: AbortSignal,
): Promise<Excerpt> {
  return chatRequest<Excerpt>(
    token,
    `sessions/${encodeURIComponent(sid)}/messages/${seq}/excerpts/${encodeURIComponent(eid)}`,
    'GET',
    undefined,
    signal,
  )
}

export function fetchSourceLinks(
  token: string,
  sid: string,
  signal?: AbortSignal,
): Promise<Record<string, string>> {
  return chatRequest<Record<string, string>>(
    token,
    `sessions/${encodeURIComponent(sid)}/source-links`,
    'GET',
    undefined,
    signal,
  )
}

export function fetchCompletedRuns(query: string, signal?: AbortSignal): Promise<RunPage> {
  const params = new URLSearchParams({
    q: query.trim(),
    sort: 'newest',
    page_size: '30',
    page: '1',
  })
  return request<RunPage>('runs?' + params.toString(), 'GET', undefined, signal)
}

export function fetchRunDetailReadOnly(runKey: string, signal?: AbortSignal): Promise<RunDetail> {
  return request<RunDetail>('runs/' + encodeURIComponent(runKey), 'GET', undefined, signal)
}

export function belongsToRun(session: Session, run: RunBinding): boolean {
  if (session.source?.is_live) {
    return session.source.run_key === run.key && session.source.run_id === run.id
  }
  return (
    session.source_pin === run.pin &&
    session.source?.run_key === run.key &&
    session.source.run_id === run.id
  )
}

export function safePath(path: string | undefined): string | undefined {
  return path && /^\/(?:help|runs|campaigns|coverage|evidence|analytics)(?:\/[a-zA-Z0-9_-]+)?$/.test(path)
    ? path
    : undefined
}
