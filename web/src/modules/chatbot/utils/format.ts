import { WorkbenchError } from '../../../api'
import type { Session } from '../types/chat'

export const PAGE_LINK_LABELS: Record<string, string> = {
  runs: 'Mở trang Execution record',
  evidence: 'Mở trang Judge & evidence',
  coverage: 'Mở trang Coverage',
  analytics: 'Mở trang Accounting',
  help: 'Trợ giúp',
}

export const EXCERPT_KIND_LABELS: Record<string, string> = {
  message: 'Phản hồi Target',
  event: 'Sự kiện',
  record: 'Trường bản ghi',
}

export type TimeGroupKey = 'today' | 'yesterday' | 'week' | 'older'

export const TIME_GROUP_LABELS: Record<TimeGroupKey, string> = {
  today: 'Hôm nay',
  yesterday: 'Hôm qua',
  week: '7 ngày qua',
  older: 'Cũ hơn',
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
  let message = error instanceof Error ? error.message : 'Không kết nối được tới Workbench.'
  if (error instanceof WorkbenchError) {
    const labels: Record<string, string> = {
      invalid_token: 'Token không hợp lệ. Hãy nhập lại Operator Auth.',
      operator_required: 'Workbench cần được cấu hình token phía server.',
      session_changed: 'Phiên vừa được cập nhật. Kiểm tra lịch sử rồi gửi lại.',
      session_full: 'Phiên đã đủ 100 lượt. Hãy tạo phiên mới.',
      workspace_full: 'Workspace đã đủ 100 phiên. Hãy xóa bớt phiên cũ để tạo mới.',
      excerpt_unavailable: 'Trích đoạn này hiện không mở được.',
      source_changed: 'Nguồn run đã thay đổi. Hãy mở lại chi tiết run.',
      run_not_terminal: 'Chỉ hỗ trợ phân tích run đã xác nhận kết thúc.',
    }
    message = labels[error.code || ''] || message
  }
  return { message, unauthorized }
}
