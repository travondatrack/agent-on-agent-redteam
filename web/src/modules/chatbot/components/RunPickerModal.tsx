import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Activity, Loader2, Search, X } from 'lucide-react'
import type { Run } from '../../../api'
import { fetchCompletedRuns } from '../services/chatApi'
import { useAccess } from '../state/ChatContext'
import { ChatErrorBanner } from './ChatErrorBanner'
import styles from '../styles/chatbot.module.css'

type RunPickerModalProps = {
  open: boolean
  busy: boolean
  error: unknown
  onClose: () => void
  onSelectRun: (run: Run) => void
}

export function RunPickerModal({
  open,
  busy,
  error,
  onClose,
  onSelectRun,
}: RunPickerModalProps) {
  const { client } = useAccess()
  const [query, setQuery] = useState('')
  const [debounced, setDebounced] = useState('')

  useEffect(() => {
    const id = setTimeout(() => setDebounced(query), 200)
    return () => clearTimeout(id)
  }, [query])

  useEffect(() => {
    if (!open) return
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', handleKey)
    return () => window.removeEventListener('keydown', handleKey)
  }, [open, onClose])

  const runsQuery = useQuery(
    {
      queryKey: ['chatbot-run-picker', debounced],
      enabled: open,
      queryFn: ({ signal }) => fetchCompletedRuns(debounced, signal),
    },
    client,
  )

  if (!open) return null

  const terminalRuns = (runsQuery.data?.items ?? []).filter(r => r.terminal === true)

  return (
    <div
      className={styles.modalOverlay}
      role="dialog"
      aria-modal="true"
      aria-labelledby="run-picker-title"
      onMouseDown={e => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className={styles.modalCard}>
        <div className={styles.modalHeader}>
          <h2 id="run-picker-title">Chọn run đã hoàn thành để phân tích</h2>
          <button type="button" className={styles.iconBtn} aria-label="Đóng" onClick={onClose}>
            <X size={17} aria-hidden="true" />
          </button>
        </div>

        <div className={styles.modalBody}>
          <div className={styles.searchWrap}>
            <Search size={14} className={styles.searchIcon} aria-hidden="true" />
            <input
              autoFocus
              type="search"
              className={styles.searchInput}
              placeholder="Tìm theo tên run, ID hoặc trạng thái…"
              value={query}
              onChange={e => setQuery(e.target.value)}
            />
          </div>

          {(error != null || runsQuery.error != null) && (
            <ChatErrorBanner
              error={error || runsQuery.error}
              retry={() => void runsQuery.refetch()}
            />
          )}

          {runsQuery.isPending && (
            <div className={styles.thinkingRow}>
              <Loader2 size={15} className="spin" aria-hidden="true" />
              <span>Đang tải danh sách run…</span>
            </div>
          )}

          {!runsQuery.isPending && terminalRuns.length === 0 && (
            <p style={{ color: 'var(--muted)', fontSize: '0.86rem', margin: '8px 0' }}>
              Không tìm thấy run đã kết thúc phù hợp.
            </p>
          )}

          {terminalRuns.map(run => (
            <button
              key={run.key}
              type="button"
              className={styles.runPickerItem}
              disabled={busy}
              onClick={() => onSelectRun(run)}
            >
              <div className={styles.runPickerMain}>
                <span className={styles.runPickerTitle}>{run.run_name || run.title}</span>
                <span className={styles.runPickerSub}>
                  {run.id.slice(0, 8)} · {run.status} · {run.interactions ?? 0} lượt ·{' '}
                  {run.stop_reason || 'No stop code'}
                </span>
              </div>
              <Activity size={16} style={{ color: 'var(--accent-text)', flexShrink: 0 }} aria-hidden="true" />
            </button>
          ))}
        </div>
      </div>
    </div>
  )
}
