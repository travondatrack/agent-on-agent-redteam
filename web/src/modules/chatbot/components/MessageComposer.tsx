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

  const modeLabel = capabilities
    ? capabilities.reports
      ? 'DeepSeek · Hội thoại & phân tích'
      : capabilities.provider
        ? 'DeepSeek · Phân loại'
        : 'Chế độ cục bộ'
    : 'Chế độ cục bộ'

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
                ? source ? 'Hỏi DeepSeek về run đã ghim hoặc đặt câu hỏi khác…' : 'Hỏi DeepSeek…'
                : source
                  ? 'Hỏi về run đã ghim (Enter để gửi, Shift+Enter xuống dòng)…'
                  : 'Nhập câu hỏi trợ giúp AEGIS (Enter để gửi, Shift+Enter xuống dòng)…'
            }
            aria-label={source ? 'Câu hỏi về run này' : 'Câu hỏi trợ giúp'}
            onChange={e => onChangeDraft(e.target.value)}
            onKeyDown={handleKeyDown}
          />

          {sending && onStop ? (
            <button
              type="button"
              className={styles.stopBtn}
              onClick={onStop}
              aria-label="Dừng chờ phản hồi"
            >
              <Square size={13} aria-hidden="true" />
              <span>Dừng</span>
            </button>
          ) : (
            <button
              type="submit"
              className={styles.sendBtn}
              disabled={!canSend}
              aria-label={hasPending ? 'Gửi lại' : 'Gửi'}
            >
              {hasPending ? <RotateCcw size={14} aria-hidden="true" /> : <ArrowUp size={15} aria-hidden="true" />}
              <span>{hasPending ? 'Gửi lại' : 'Gửi'}</span>
            </button>
          )}
        </div>

        <div className={styles.composerMeta}>
          <span>
            {source ? `${source.label} · ${source.run_id.slice(0, 8)}` : 'Trợ giúp Workbench'} ·{' '}
            {modeLabel}
          </span>
          <span style={{ color: charCount > 2000 ? 'var(--bad)' : undefined }}>
            {charCount}/2.000
          </span>
        </div>
      </form>
    </div>
  )
}
