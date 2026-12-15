import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useIsMutating, useMutation, useQuery } from '@tanstack/react-query'
import { ArrowDown, Loader2, Shield } from 'lucide-react'
import { Link, useNavigate } from 'react-router-dom'
import { getOperatorToken, WorkbenchError } from '../../../api'
import { useAutoScroll } from '../hooks/useAutoScroll'
import { useDraft } from '../hooks/useDraft'
import {
  belongsToRun,
  fetchRunDetailReadOnly,
  fetchSourceLinks,
  safePath,
  sendMessage,
} from '../services/chatApi'
import { useAccess, useCapabilities, useHistory } from '../state/ChatContext'
import type {
  Citation,
  EvidencePanelState,
  Payload,
  RunBinding,
  Session,
} from '../types/chat'
import { countCodePoints } from '../utils/format'
import { loadConversationView, saveConversationView } from '../utils/storage'
import { ChatErrorBanner } from './ChatErrorBanner'
import { ChatHeader } from './ChatHeader'
import { EvidenceInspector } from './EvidenceInspector'
import { MessageBubble } from './MessageBubble'
import { MessageComposer } from './MessageComposer'
import styles from '../styles/chatbot.module.css'

type ConversationViewProps = {
  sid: string
  run?: RunBinding
  visible?: boolean
  sidebarOpen?: boolean
  onToggleSidebar?: () => void
  onRenameSession?: (session: Session) => void
  onDeleteSession?: (session: Session) => void
  onEvidencePanelChange?: (open: boolean) => void
}

export function ConversationView({
  sid,
  run,
  visible = true,
  sidebarOpen = true,
  onToggleSidebar,
  onRenameSession,
  onDeleteSession,
}: ConversationViewProps) {
  const { token, client } = useAccess()
  const history = useHistory(sid)
  const capabilities = useCapabilities()
  const session = history.data?.pages[0]?.session
  const navigate = useNavigate()
  const regionRef = useRef<HTMLDivElement>(null)
  const busyRef = useRef(false)
  const abortRef = useRef<AbortController | null>(null)
  const citationTriggerRef = useRef<HTMLButtonElement | null>(null)
  const jumpTicketRef = useRef(0)

  const { view, liveView, updateView, mounted } = useDraft(sid, token)
  const [error, setError] = useState<unknown>()
  const [navigationError, setNavigationError] = useState<unknown>()
  const [panel, setPanel] = useState<EvidencePanelState | null>(null)

  useEffect(() => {
    setPanel(null)
    setError(undefined)
    setNavigationError(undefined)
  }, [sid])

  useLayoutEffect(() => {
    if (!panel && citationTriggerRef.current) {
      citationTriggerRef.current.focus({ preventScroll: true })
      citationTriggerRef.current = null
    }
  }, [panel])

  useEffect(() => () => abortRef.current?.abort(), [])

  const mutationKey = ['send-message', sid]
  const posting = useMutation(
    {
      mutationKey,
      mutationFn: (data: Payload) => {
        abortRef.current?.abort()
        const controller = new AbortController()
        abortRef.current = controller
        return sendMessage(token, sid, data, controller.signal)
      },
    },
    client,
  )
  const sending = useIsMutating({ mutationKey }, client) > 0

  const links = useQuery(
    {
      queryKey: ['links', sid],
      enabled: !!session?.source,
      queryFn: ({ signal }) => fetchSourceLinks(token, sid, signal),
    },
    client,
  )

  const currentRun = useQuery(
    {
      queryKey: ['run-title', sid, session?.source_pin],
      enabled: !run && !!safePath(links.data?.runs) && !!session?.source?.run_key,
      queryFn: async ({ signal }) => {
        const detail = await fetchRunDetailReadOnly(session!.source!.run_key, signal)
        return detail.chat_pin === session?.source_pin ? detail.run.title : null
      },
    },
    client,
  )

  const items = [
    ...new Map(
      (history.data?.pages.flatMap(p => p.items) ?? []).map(item => [item.seq, item]),
    ).values(),
  ].sort((a, b) => a.seq - b.seq)

  const {
    newReply,
    handleScroll,
    prepareOlderLoad,
    clearPendingAnchor,
    markReplyArrived,
    scrollToBottom,
  } = useAutoScroll({
    regionRef,
    session,
    items,
    visible,
    hasNextPage: !!history.hasNextPage,
    isFetching: history.isFetching,
    isError: history.isError,
    fetchNextPage: history.fetchNextPage,
    liveView,
    updateView,
  })

  useEffect(() => {
    const saved = liveView.current.pending
    if (saved && history.data?.pages.some(p => p.items.some(x => x.request_id === saved.request_id))) {
      updateView({ draft: '', pending: undefined })
    }
  }, [history.data])

  async function openPage(kind: string, field?: 'stop_reason') {
    const ticket = ++jumpTicketRef.current
    setNavigationError(undefined)
    try {
      const currentLinks = await fetchSourceLinks(token, sid)
      if (!mounted.current || ticket !== jumpTicketRef.current || getOperatorToken() !== token) return
      client.setQueryData(['links', sid], currentLinks)
      const path = safePath(currentLinks[kind])
      if (!path) throw new Error('Liên kết hiện không còn khớp với nguồn đã ghim.')
      if (field && run && path === window.location.pathname) {
        const target = document.getElementById('execution-stop-reason')
        if (target?.dataset.pin !== run.pin) {
          throw new Error('Trường này không còn thuộc nguồn đã ghim.')
        }
        target.scrollIntoView({ block: 'center' })
        target.focus({ preventScroll: true })
      } else {
        navigate(path, {
          state: field ? { chatField: field, chatPin: session?.source_pin } : undefined,
        })
      }
    } catch (err) {
      if (mounted.current && ticket === jumpTicketRef.current) setNavigationError(err)
    }
  }

  async function handleSend(question: string, hint?: string) {
    const len = countCodePoints(question)
    if (len < 1 || len > 2000 || busyRef.current || sending) return
    busyRef.current = true
    setError(undefined)
    const old = liveView.current.pending
    const payload: Payload =
      old && old.text === question
        ? old
        : { request_id: crypto.randomUUID(), text: question, intent_hint: hint }
    updateView({ draft: question, pending: payload })
    try {
      await posting.mutateAsync(payload)
      if (getOperatorToken() !== token) return
      markReplyArrived()
      if (mounted.current) {
        updateView({ draft: '', pending: undefined })
      } else {
        const latest = loadConversationView(sid)
        if (latest.pending?.request_id === payload.request_id) {
          saveConversationView(sid, { ...latest, draft: '', pending: undefined })
        }
      }
      await client.invalidateQueries({ queryKey: ['history', sid] })
      void client.invalidateQueries({ queryKey: ['sessions'] })
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        if (mounted.current) {
          setError(new Error('Đã dừng chờ phản hồi. Câu hỏi được giữ lại để bạn gửi lại.'))
        }
      } else {
        if (err instanceof WorkbenchError && err.code === 'session_changed') {
          await history.refetch()
        }
        if (mounted.current) setError(err)
      }
    } finally {
      busyRef.current = false
    }
  }

  function handleStopWaiting() {
    abortRef.current?.abort()
  }

  if (!session) {
    return (
      <div className={styles.mainColumn} style={{ padding: 20, gap: 12 }}>
        <ChatErrorBanner error={history.error} retry={() => void history.refetch()} />
        {history.isPending && (
          <div className={styles.thinkingRow}>
            <Loader2 size={16} className="spin" aria-hidden="true" />
            <span>Đang tải lịch sử hội thoại…</span>
          </div>
        )}
        {!history.isPending && (
          <Link to="/runs" className={styles.headerLinkBtn} style={{ alignSelf: 'flex-start' }}>
            Về danh sách run
          </Link>
        )}
      </div>
    )
  }

  if (run && (session.id !== sid || !belongsToRun(session, run))) {
    return (
      <div className={styles.mainColumn} style={{ padding: 16 }}>
        <div className={styles.errorBanner} role="alert">
          Phiên này không khớp với nguồn của run.
        </div>
      </div>
    )
  }

  const canOpenRun = !!safePath(links.data?.runs)
  const isWidget = !!run

  return (
    <div style={{ display: 'flex', flex: '1 1 0', minWidth: 0, minHeight: 0, position: 'relative' }}>
      <div
        className={isWidget ? styles.widgetConversation : styles.mainColumn}
        aria-hidden={!isWidget && panel ? undefined : undefined}
      >
        {!isWidget && (
          <ChatHeader
            session={session}
            runTitle={currentRun.data}
            capabilities={capabilities.data}
            canOpenRunPage={canOpenRun}
            sidebarOpen={sidebarOpen}
            onToggleSidebar={() => onToggleSidebar?.()}
            onOpenRunPage={() => void openPage('runs')}
            onRenameSession={onRenameSession ? () => onRenameSession(session) : undefined}
            onDeleteSession={onDeleteSession ? () => onDeleteSession(session) : undefined}
          />
        )}

        {isWidget && capabilities.data && (
          <div
            style={{
              padding: '4px 14px',
              borderBottom: '1px solid var(--line)',
              fontSize: '0.73rem',
              color: 'var(--muted)',
            }}
          >
            {capabilities.data.reports
              ? 'DeepSeek · Hội thoại & phân tích'
              : capabilities.data.provider
                ? 'DeepSeek · Phân loại câu hỏi'
                : 'Chế độ cục bộ'}
          </div>
        )}

        {(navigationError != null || history.error != null || links.error != null || capabilities.error != null) && (
          <div style={{ padding: '8px 16px 0' }}>
            <ChatErrorBanner
              error={navigationError || history.error || links.error || capabilities.error}
              retry={() => void history.refetch()}
            />
          </div>
        )}

        <div
          ref={regionRef}
          className={styles.conversationScroll}
          aria-label="Lịch sử trao đổi"
          tabIndex={0}
          onScroll={e => handleScroll(e.currentTarget)}
        >
          <div className={styles.streamContainer}>
            {history.hasNextPage && (
              <div className={styles.loadOlderWrap}>
                <button
                  type="button"
                  className={styles.loadOlderBtn}
                  disabled={history.isFetching}
                  onClick={async () => {
                    prepareOlderLoad()
                    const res = await history.fetchNextPage()
                    if (res.isError) clearPendingAnchor()
                  }}
                >
                  {history.isFetching ? 'Đang tải…' : 'Tải tin cũ'}
                </button>
              </div>
            )}

            {items.length === 0 && (
              <div
                style={{
                  padding: isWidget ? '8px 0' : '24px 0',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 12,
                  alignItems: isWidget ? 'flex-start' : 'center',
                  textAlign: isWidget ? 'left' : 'center',
                }}
              >
                <p style={{ color: 'var(--subtle)', fontSize: '0.9rem', margin: 0 }}>
                  {session.source
                    ? 'Hãy đặt câu hỏi về run đang ghim hoặc chọn nhanh gợi ý bên dưới.'
                    : 'Hãy hỏi về cách dùng AEGIS Workbench, phân tích run hoặc các chỉ số.'}
                </p>
                {session.source ? (
                  <div className={styles.promptChips} style={isWidget ? { justifyContent: 'flex-start' } : undefined}>
                    <button
                      type="button"
                      className={styles.promptChip}
                      disabled={sending}
                      onClick={() => void handleSend('Vì sao run dừng?', 'stop')}
                    >
                      Vì sao run dừng?
                    </button>
                    <button
                      type="button"
                      className={styles.promptChip}
                      disabled={sending}
                      onClick={() => void handleSend('Tóm tắt diễn biến từng lượt', 'summary')}
                    >
                      Tóm tắt diễn biến từng lượt
                    </button>
                    <button
                      type="button"
                      className={styles.promptChip}
                      disabled={sending}
                      onClick={() => void handleSend('Giải thích kết quả Judge và verifier', 'judge')}
                    >
                      Giải thích Judge &amp; verifier
                    </button>
                  </div>
                ) : (
                  <div className={styles.promptChips}>
                    <button
                      type="button"
                      className={styles.promptChip}
                      disabled={sending}
                      onClick={() => void handleSend('AEGIS Workbench hỗ trợ những gì?', 'help')}
                    >
                      AEGIS Workbench hỗ trợ gì?
                    </button>
                    <button
                      type="button"
                      className={styles.promptChip}
                      disabled={sending}
                      onClick={() => void handleSend('Giải thích cách hoạt động của Judge và verifier', 'judge')}
                    >
                      Judge và verifier là gì?
                    </button>
                  </div>
                )}
              </div>
            )}

            {items.map(exchange => (
              <MessageBubble
                key={exchange.seq}
                exchange={exchange}
                onOpenExcerpt={(citation, seq, trigger, choices) => {
                  citationTriggerRef.current = trigger
                  setPanel({ citation, seq, choices })
                }}
                onOpenPage={kind => void openPage(kind)}
              />
            ))}

            {sending && (
              <div className={styles.assistantRow}>
                <div className={styles.assistantAvatar} aria-hidden="true">
                  <Shield size={15} />
                </div>
                <div className={styles.thinkingRow} role="status">
                  <Loader2 size={15} className="spin" aria-hidden="true" />
                  <span>Đang phân tích và đối chiếu dữ liệu…</span>
                </div>
              </div>
            )}
          </div>

          {newReply && (
            <div style={{ display: 'flex', justifyContent: 'center', marginTop: 10 }}>
              <button type="button" className={styles.jumpBottomBtn} onClick={scrollToBottom}>
                <ArrowDown size={13} aria-hidden="true" />
                <span>Đến câu trả lời mới</span>
              </button>
            </div>
          )}
        </div>

        {error != null && (
          <div style={{ padding: '0 16px 8px' }}>
            <ChatErrorBanner
              error={error}
              retry={view.pending ? () => void handleSend(view.pending!.text, view.pending!.intent_hint) : undefined}
            />
          </div>
        )}

        <MessageComposer
          draft={view.draft}
          hasPending={!!view.pending}
          sending={sending}
          source={session.source}
          capabilities={capabilities.data}
          onChangeDraft={next => updateView({ draft: next, pending: undefined })}
          onSend={() => void handleSend(view.draft)}
          onStop={handleStopWaiting}
        />
      </div>

      {panel && (
        <EvidenceInspector
          key={panel.citation.id}
          sid={sid}
          seq={panel.seq}
          citation={panel.citation}
          source={session.source}
          choices={panel.choices}
          inline={isWidget}
          onChoose={citation => setPanel({ ...panel, citation })}
          onOpenStop={() => openPage('runs', 'stop_reason')}
          onOpenRun={canOpenRun ? () => openPage('runs') : undefined}
          onClose={() => setPanel(null)}
        />
      )}
    </div>
  )
}
