import { useState, type MouseEvent } from 'react'
import { Link } from 'react-router-dom'
import { Check, ChevronDown, ChevronUp, Copy, FileText, Shield } from 'lucide-react'
import { safePath } from '../services/chatApi'
import type { Answer, Citation, Exchange } from '../types/chat'
import { PAGE_LINK_LABELS } from '../utils/format'
import { SafeMarkdown } from './SafeMarkdown'
import styles from '../styles/chatbot.module.css'

type MessageBubbleProps = {
  exchange: Exchange
  onOpenExcerpt: (citation: Citation, seq: number, trigger: HTMLButtonElement, choices?: Citation[]) => void
  onOpenPage: (kind: string) => void
}

function formatProviderLabel(answer: Answer): string | null {
  const exec = answer.execution
  if (exec) {
    const model = exec.model ? ` (${exec.model})` : ''
    switch (exec.processing_mode) {
      case 'deepseek_synthesis':
        return exec.provider_called
          ? `DeepSeek${model}${answer.citations.length ? ' · Dữ liệu run' : ''}`
          : 'Cục bộ'
      case 'mixed':
        return exec.provider_called ? `Kết hợp · DeepSeek${model} + Cục bộ` : 'Cục bộ'
      case 'provider_error':
        return 'Lỗi DeepSeek · Dự phòng cục bộ'
      case 'local_fallback':
        return 'Cục bộ · Dự phòng'
      default:
        return 'Cục bộ'
    }
  }
  if (!answer.engine) return null
  if (answer.engine === 'deepseek') {
    return answer.citations.length ? 'DeepSeek · Dữ liệu run' : 'DeepSeek'
  }
  return answer.engine === 'fallback' ? 'Cục bộ · Dự phòng' : 'Cục bộ'
}

export function MessageBubble({ exchange, onOpenExcerpt, onOpenPage }: MessageBubbleProps) {
  const { seq, user_text, answer } = exchange
  const [copied, setCopied] = useState(false)
  const [showAllSources, setShowAllSources] = useState(false)

  const refs = new Map(answer.citations.map(c => [c.id, c]))
  const numbered = new Map(
    answer.citations
      .filter(c => c.kind === 'excerpt' && /^\[\d+\]/.test(c.label))
      .map(c => [c.label.split(' ')[0], c]),
  )
  const knownRefs = new Set(numbered.keys())
  const uniqueCitations = [...refs.values()]
  const visibleCitations = showAllSources ? uniqueCitations : uniqueCitations.slice(0, 6)
  const hiddenCount = uniqueCitations.length - visibleCitations.length
  const providerLabel = formatProviderLabel(answer)

  function renderChip(c: Citation, customLabel?: string, keyOverride?: string) {
    const label = customLabel || (c.kind === 'excerpt' ? c.label : PAGE_LINK_LABELS[c.kind] || c.label)
    if (c.kind === 'help') {
      const path = safePath(c.href)
      return path ? (
        <Link key={keyOverride || c.id} className={styles.citationChip} to={path}>
          <FileText size={12} aria-hidden="true" />
          <span>{label || PAGE_LINK_LABELS.help}</span>
        </Link>
      ) : null
    }
    return (
      <button
        key={keyOverride || c.id}
        type="button"
        className={styles.citationChip}
        aria-label={customLabel ? `${customLabel} · ${c.label}` : undefined}
        onClick={(event: MouseEvent<HTMLButtonElement>) => {
          if (c.kind === 'excerpt') {
            onOpenExcerpt(c, seq, event.currentTarget)
          } else {
            onOpenPage(c.kind)
          }
        }}
      >
        <FileText size={12} aria-hidden="true" />
        <span>{label}</span>
      </button>
    )
  }

  async function copyAnswer() {
    try {
      await navigator.clipboard.writeText(answer.text)
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    } catch {
      /* Clipboard may be unavailable. */
    }
  }

  return (
    <article className={styles.exchangeGroup} data-seq={seq}>
      <div className={styles.userRow}>
        <div className={styles.userBubble}>{user_text}</div>
      </div>

      <div className={styles.assistantRow}>
        <div className={styles.assistantAvatar} aria-hidden="true">
          <Shield size={15} />
        </div>

        <div className={styles.assistantBody}>
          {answer.status !== 'answered' && (
            <span className={styles.answerStatusTag}>
              {answer.status === 'clarification_required' ? 'Cần làm rõ' : 'Chưa đủ dữ liệu'}
            </span>
          )}

          {answer.presentation === 'sources' ? (
            <ul className={styles.sourceList}>
              {answer.citations.map(c => (
                <li key={c.id}>{renderChip(c, c.label)}</li>
              ))}
            </ul>
          ) : answer.presentation && answer.paragraphs?.length ? (
            <div
              className={
                styles.claimsGrid +
                (answer.presentation === 'comparison' ? ' ' + styles.claimsComparison : '')
              }
            >
              {answer.paragraphs.map((p, idx) => {
                const sources = p.sources.flatMap(id => (refs.has(id) ? [refs.get(id)!] : []))
                const excerptChoices = sources.filter(c => c.kind === 'excerpt')
                const isClaimFull = answer.presentation === 'comparison' && p.role === 'claim'
                const isCard = p.role === 'judge' || p.role === 'verifier'
                return (
                  <div
                    key={idx}
                    className={
                      (isCard ? styles.claimCard : styles.claimCardPlain) +
                      (isClaimFull ? ' ' + styles.claimFull : '')
                    }
                  >
                    {(p.role === 'judge' || p.role === 'verifier') && (
                      <strong className={styles.claimRole}>
                        {p.role === 'judge' ? 'Judge' : 'Verifier'}
                      </strong>
                    )}
                    {excerptChoices.length > 0 ? (
                      <button
                        type="button"
                        className={styles.claimBtn}
                        onClick={e => onOpenExcerpt(excerptChoices[0], seq, e.currentTarget, excerptChoices)}
                      >
                        {p.text}
                      </button>
                    ) : (
                      <SafeMarkdown
                        text={p.text}
                        knownRefs={knownRefs}
                        renderCitation={(ref, k) =>
                          numbered.has(ref) ? renderChip(numbered.get(ref)!, ref, k) : ref
                        }
                      />
                    )}
                    {sources.length > 0 && (
                      <div className={styles.citationRow}>
                        {sources.map((c, n) =>
                          renderChip(
                            c,
                            p.role === 'change'
                              ? (n === 0 ? 'Trước' : 'Sau') + ' · lượt ' + c.turn_index
                              : undefined,
                            `${idx}-${c.id}-${n}`,
                          ),
                        )}
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          ) : answer.paragraphs?.length ? (
            <div className={styles.paragraphsStack}>
              {answer.paragraphs.map((p, idx) => (
                <div key={idx} className={styles.claimCardPlain}>
                  <SafeMarkdown
                    text={p.text}
                    knownRefs={knownRefs}
                    renderCitation={(ref, k) =>
                      numbered.has(ref) ? renderChip(numbered.get(ref)!, ref, k) : ref
                    }
                  />
                </div>
              ))}
            </div>
          ) : (
            <SafeMarkdown
              text={answer.text}
              knownRefs={knownRefs}
              renderCitation={(ref, k) =>
                numbered.has(ref) ? renderChip(numbered.get(ref)!, ref, k) : ref
              }
            />
          )}

          {answer.presentation !== 'sources' &&
            !answer.presentation &&
            uniqueCitations.length > 0 &&
            numbered.size === 0 && (
              <div className={styles.citationSection}>
                <div className={styles.citationHeader}>
                  <span>Nguồn đối chiếu ({uniqueCitations.length})</span>
                  {uniqueCitations.length > 6 && (
                    <button
                      type="button"
                      className={styles.actionPill}
                      onClick={() => setShowAllSources(v => !v)}
                    >
                      {showAllSources ? (
                        <>
                          <ChevronUp size={13} aria-hidden="true" />
                          <span>Thu gọn</span>
                        </>
                      ) : (
                        <>
                          <ChevronDown size={13} aria-hidden="true" />
                          <span>+{hiddenCount} nguồn khác</span>
                        </>
                      )}
                    </button>
                  )}
                </div>
                <div className={styles.citationRow}>
                  {visibleCitations.map(c => renderChip(c))}
                </div>
              </div>
            )}

          {!answer.presentation &&
            answer.timeline_changes.map((change, idx) => (
              <div className={styles.timelineChangeRow} key={idx}>
                <span>Thay đổi {idx + 1}:</span>
                {refs.has(change.before) && renderChip(refs.get(change.before)!, 'Trước', `chg-b-${idx}`)}
                {refs.has(change.after) && renderChip(refs.get(change.after)!, 'Sau', `chg-a-${idx}`)}
              </div>
            ))}

          <div className={styles.assistantActions}>
            {providerLabel && <span className={styles.engineBadge}>{providerLabel}</span>}
            <button
              type="button"
              className={styles.actionPill}
              onClick={() => void copyAnswer()}
              aria-label="Sao chép câu trả lời"
            >
              {copied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
              <span>{copied ? 'Đã sao chép' : 'Sao chép'}</span>
            </button>
          </div>
        </div>
      </div>
    </article>
  )
}
