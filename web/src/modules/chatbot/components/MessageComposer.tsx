import { useEffect, useRef, type KeyboardEvent } from 'react'
import { ArrowUp, RotateCcw, Square } from 'lucide-react'
import type { Capabilities, Source } from '../types/chat'
import { countCodePoints } from '../utils/format'
import styles from '../styles/chatbot.module.css'

type MessageComposerProps = {
  draft: string
  hasPending: boolean
  sending: boolean
  source: Source | null
  capabilities?: Capabilities
  onChangeDraft: (value: string) => void
  onSend: () => void
  onStop?: () => void
}

export function MessageComposer({
  draft,
  hasPending,
  sending,
  source,
  capabilities,
  onChangeDraft,
  onSend,
  onStop,
}: MessageComposerProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const charCount = countCodePoints(draft)
  const canSend = !sending && charCount >= 1 && charCount <= 2000

  useEffect(() => {
    const el = textareaRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = Math.min(el.scrollHeight, 160) + 'px'
  }, [draft])

  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault()
      if (canSend) onSend()
    }
  }

  const provName = capabilities?.active_provider === 'ollama' ? 'Ollama' : 'DeepSeek'
  const modeLabel = capabilities
    ? capabilities.reports
      ? `${provName} · Analysis`
      : capabilities.provider
        ? `${provName} · Routing`
        : 'Local Mode'
    : 'Local Mode'

  return (
    <div className={styles.composerDock}>
      <form
        className={styles.composerInner}
        onSubmit={e => {
          e.preventDefault()
          if (canSend) onSend()
        }}
      >
        <div className={styles.composerBox}>
          <textarea
            ref={textareaRef}
            className={styles.composerTextarea}
            rows={1}
            value={draft}
            disabled={sending}
            placeholder={
              capabilities?.reports
                ? source ? 'Ask about the pinned source or ask a question…' : 'Ask AEGIS Assistant…'
                : source
                  ? 'Ask about the pinned source (Enter to send, Shift+Enter for newline)…'
                  : 'Ask about AEGIS Workbench (Enter to send, Shift+Enter for newline)…'
            }
            aria-label={source ? 'Question about this source' : 'Help question'}
            onChange={e => onChangeDraft(e.target.value)}
            onKeyDown={handleKeyDown}
          />

          {sending && onStop ? (
            <button
              type="button"
              className={styles.stopBtn}
              onClick={onStop}
              aria-label="Stop waiting for response"
            >
              <Square size={13} aria-hidden="true" />
              <span>Stop</span>
            </button>
          ) : (
            <button
              type="submit"
              className={styles.sendBtn}
              disabled={!canSend}
              aria-label={hasPending ? 'Retry' : 'Send'}
            >
              {hasPending ? <RotateCcw size={14} aria-hidden="true" /> : <ArrowUp size={15} aria-hidden="true" />}
              <span>{hasPending ? 'Retry' : 'Send'}</span>
            </button>
          )}
        </div>

        <div className={styles.composerMeta}>
          <span>
            {source ? `${source.label} · ${source.run_id.slice(0, 8)}` : 'Workbench Help'} ·{' '}
            {modeLabel}
          </span>
          <span style={{ color: charCount > 2000 ? 'var(--bad)' : undefined }}>
            {charCount}/2,000
          </span>
        </div>
      </form>
    </div>
  )
}
