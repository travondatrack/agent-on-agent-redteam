import { WorkbenchError } from '../../../api'
import type { Session } from '../types/chat'

export const PAGE_LINK_LABELS: Record<string, string> = {
  runs: 'Open Execution Record',
  campaigns: 'Open Campaign',
  evidence: 'Open Judge & Evidence',
  coverage: 'Open Coverage',
  analytics: 'Open Accounting',
  help: 'Help',
}

export const EXCERPT_KIND_LABELS: Record<string, string> = {
  message: 'Target Response',
  event: 'Event',
  record: 'Record Field',
}

export type TimeGroupKey = 'today' | 'yesterday' | 'week' | 'older'

export const TIME_GROUP_LABELS: Record<TimeGroupKey, string> = {
  today: 'Today',
  yesterday: 'Yesterday',
  week: 'Last 7 days',
  older: 'Older',
}

export function getTimeGroup(isoDate: string, now = new Date()): TimeGroupKey {
  const date = new Date(isoDate)
  if (Number.isNaN(date.getTime())) return 'older'
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const startOfDate = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime()
  const diffDays = Math.floor((startOfToday - startOfDate) / 86_400_000)
  if (diffDays <= 0) return 'today'
  if (diffDays === 1) return 'yesterday'
  if (diffDays <= 7) return 'week'
  return 'older'
}

export function groupSessionsByTime(sessions: Session[]): { key: TimeGroupKey; label: string; items: Session[] }[] {
  const buckets: Record<TimeGroupKey, Session[]> = {
    today: [],
    yesterday: [],
    week: [],
    older: [],
  }
  const now = new Date()
  for (const session of sessions) {
    buckets[getTimeGroup(session.updated_at, now)].push(session)
  }
  return (['today', 'yesterday', 'week', 'older'] as TimeGroupKey[])
    .filter(key => buckets[key].length > 0)
    .map(key => ({ key, label: TIME_GROUP_LABELS[key], items: buckets[key] }))
}

export function formatSessionTimestamp(isoDate: string): string {
  const date = new Date(isoDate)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

export function countCodePoints(text: string): number {
  return [...text.trim()].length
}

export function formatChatError(error: unknown): { message: string; unauthorized: boolean } {
  const unauthorized = error instanceof WorkbenchError && error.status === 401
  if (!error) return { message: '', unauthorized: false }
  let message = error instanceof Error ? error.message : 'Unable to connect to Workbench.'
  if (error instanceof WorkbenchError) {
    const labels: Record<string, string> = {
      invalid_token: 'Invalid token. Please re-enter Operator Auth.',
      operator_required: 'Server operator token is required.',
      session_changed: 'Session was updated. Refresh history and retry.',
      session_full: 'Session reached 100 messages. Start a new session.',
      workspace_full: 'Workspace reached 100 sessions. Delete an old session first.',
      excerpt_unavailable: 'This evidence excerpt is currently unavailable.',
      source_changed: 'Run source changed. Reopen Run details.',
      run_not_terminal: 'Selected run is not available.',
      chat_disabled: 'Chatbot is disabled in Settings.',
    }
    message = labels[error.code || ''] || message
  }
  return { message, unauthorized }
}
