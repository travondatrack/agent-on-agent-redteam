import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ArrowLeft, Check, Copy, ExternalLink, X } from 'lucide-react'
import { fetchExcerpt } from '../services/chatApi'
import { useAccess } from '../state/ChatContext'
import type { Citation, Excerpt, Source } from '../types/chat'
import { EXCERPT_KIND_LABELS } from '../utils/format'
import { ChatErrorBanner } from './ChatErrorBanner'
import styles from '../styles/chatbot.module.css'

type EvidenceInspectorProps = {
  sid: string
  seq: number
  citation: Citation
  source: Source | null
  choices?: Citation[]
  inline?: boolean
  onChoose: (citation: Citation) => void
  onOpenStop: () => Promise<void>
  onOpenRun?: () => Promise<void>
  onClose: () => void
}

export function EvidenceInspector({
  sid,
  seq,
  citation,
  source,
  choices,
  inline = false,
  onChoose,
  onOpenStop,
  onOpenRun,
  onClose,
}: EvidenceInspectorProps) {
  const { token } = useAccess()
  const titleRef = useRef<HTMLHeadingElement>(null)
  const [result, setResult] = useState<Excerpt>()
  const [error, setError] = useState<unknown>()
  const [attempt, setAttempt] = useState(0)
  const [copiedId, setCopiedId] = useState(false)

  useLayoutEffect(() => {
    titleRef.current?.focus({ preventScroll: true })
  }, [citation.id])

  useEffect(() => {
    const controller = new AbortController()
    setError(undefined)
    setResult(undefined)
    fetchExcerpt(token, sid, seq, citation.id, controller.signal)
      .then(setResult)
      .catch(err => {
        if (!controller.signal.aborted) setError(err)
      })
    return () => controller.abort()
  }, [token, sid, seq, citation.id, attempt])

  const turn = result ? result.turn_index : citation.turn_index
  const activeSource = citation.source || source

  async function copyId() {
    try {
      await navigator.clipboard.writeText(citation.id)
      setCopiedId(true)
      setTimeout(() => setCopiedId(false), 1500)
    } catch {
      /* Clipboard unavailable. */
    }
  }

  return (
    <aside
      className={inline ? styles.widgetEvidenceOverlay : styles.inspectorDrawer}
      aria-labelledby="evidence-inspector-title"
      onKeyDown={event => {
        if (event.key === 'Escape') {
          event.preventDefault()
          onClose()
        }
      }}
    >
      <div className={styles.inspectorHeader}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
          {inline && (
            <button
              type="button"
              className={styles.iconBtn}
              aria-label="Quay lại câu trả lời"
              onClick={onClose}
            >
              <ArrowLeft size={16} aria-hidden="true" />
            </button>
          )}
          <h2 id="evidence-inspector-title" ref={titleRef} tabIndex={-1} className={styles.inspectorTitle}>
            Evidence Inspector
          </h2>
        </div>

        <button
          type="button"
          className={styles.iconBtn}
          aria-label="Đóng Evidence Inspector"
          onClick={onClose}
        >
          <X size={16} aria-hidden="true" />
        </button>
      </div>

      <div className={styles.inspectorBody}>
        {choices && choices.length > 1 && (
          <div className={styles.citationRow}>
            {choices.map(c => (
              <button
                key={c.id}
                type="button"
                className={styles.citationChip}
                aria-pressed={citation.id === c.id}
                style={
                  citation.id === c.id
                    ? { borderColor: 'var(--accent)', background: 'var(--accent-bg)' }
                    : undefined
                }
                onClick={() => onChoose(c)}
              >
                {c.label}
              </button>
            ))}
          </div>
        )}

        <div className={styles.inspectorMetaGrid}>
          <div className={styles.inspectorMetaItem + ' ' + styles.inspectorMetaItemFull}>
            <span className={styles.inspectorMetaLabel}>Evidence ID</span>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <code className={styles.inspectorMetaValue} style={{ fontSize: '0.73rem' }}>
                {citation.id}
              </code>
              <button
                type="button"
                className={styles.iconBtn}
                aria-label="Sao chép Evidence ID"
                onClick={() => void copyId()}
                style={{ width: 24, height: 24 }}
              >
                {copiedId ? <Check size={12} /> : <Copy size={12} />}
              </button>
            </div>
          </div>

          <div className={styles.inspectorMetaItem}>
            <span className={styles.inspectorMetaLabel}>Source</span>
            <span className={styles.inspectorMetaValue}>
              {activeSource ? `${activeSource.label} (${activeSource.kind})` : 'Unavailable'}
            </span>
          </div>

          <div className={styles.inspectorMetaItem}>
            <span className={styles.inspectorMetaLabel}>Run ID</span>
            <code className={styles.inspectorMetaValue}>
              {activeSource?.run_id || 'Unavailable'}
            </code>
          </div>

          <div className={styles.inspectorMetaItem}>
            <span className={styles.inspectorMetaLabel}>Turn index</span>
            <span className={styles.inspectorMetaValue}>
              {turn == null ? 'Cấp run' : `Lượt ${turn}`}
            </span>
          </div>

          <div className={styles.inspectorMetaItem}>
            <span className={styles.inspectorMetaLabel}>Loại record</span>
            <span className={styles.inspectorMetaValue}>
              {result ? EXCERPT_KIND_LABELS[result.kind] || result.kind : 'Đang tra cứu…'}
            </span>
          </div>
        </div>

        {!result && !error && (
          <p style={{ color: 'var(--muted)', fontSize: '0.85rem' }}>Đang tra cứu trích đoạn…</p>
        )}

        {error != null && <ChatErrorBanner error={error} retry={() => setAttempt(a => a + 1)} />}

        {result && (
          <>
            {(result.redacted || result.truncated) && (
              <div className={styles.inspectorBadges}>
                {result.redacted && (
                  <span className={styles.badge + ' ' + styles.badgeAccent}>
                    Redacted · Đã che thông tin riêng tư
                  </span>
                )}
                {result.truncated && (
                  <span className={styles.badge}>
                    Truncated · Tối đa 480 ký tự
                  </span>
                )}
              </div>
            )}

            <blockquote className={styles.inspectorQuote}>{result.text}</blockquote>
          </>
        )}

        {result?.kind === 'record' &&
          result.turn_index == null &&
          citation.label === 'Execution record · Stop reason' && (
            <button
              type="button"
              className={styles.headerLinkBtn}
              onClick={() => void onOpenStop()}
            >
              <ExternalLink size={13} aria-hidden="true" />
              <span>Xem Stop reason trong Execution record</span>
            </button>
          )}

        {onOpenRun && activeSource && (
          <button
            type="button"
            className={styles.headerLinkBtn}
            onClick={() => void onOpenRun()}
          >
            <ExternalLink size={13} aria-hidden="true" />
            <span>Mở record gốc của run</span>
          </button>
        )}
      </div>
    </aside>
  )
}
