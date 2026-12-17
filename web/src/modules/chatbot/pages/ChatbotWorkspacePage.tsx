import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { X } from 'lucide-react'
import { getOperatorToken, type CampaignSummary, type Run } from '../../../api'
import { ChatErrorBanner } from '../components/ChatErrorBanner'
import { ChatbotErrorBoundary } from '../components/ChatbotErrorBoundary'
import { ChatSidebar } from '../components/ChatSidebar'
import { ConversationView } from '../components/ConversationView'
import { EmptyAssistantState } from '../components/EmptyAssistantState'
import { RunPickerModal } from '../components/RunPickerModal'
import { ChatbotLayout } from '../layouts/ChatbotLayout'
import {
  createCampaignSession,
  createCompareSession,
  createHelpSession,
  createRunSession,
  deleteSession,
  fetchRunDetailReadOnly,
  renameSession,
} from '../services/chatApi'
import { useAccess, useChatStatus, useSessions } from '../state/ChatContext'
import type { Language, Session } from '../types/chat'
import {
  clearConversationView,
  readLocalStorage,
  saveConversationView,
  writeLocalStorage,
} from '../utils/storage'
import styles from '../styles/chatbot.module.css'

export function ChatbotWorkspacePage() {
  const { sid } = useParams()
  const status = useChatStatus()
  const { token, openAuth } = useAccess()

  if (!status.data || !token) {
    return (
      <div className="panel" style={{ padding: 20, display: 'grid', gap: 12 }}>
        <h1 style={{ margin: 0, fontSize: '1.2rem' }}>AEGIS Research Assistant</h1>
        {status.error != null && (
          <ChatErrorBanner error={status.error} retry={() => void status.refetch()} />
        )}
        {status.isPending ? (
          <p>Checking Chatbot status…</p>
        ) : status.data === false ? (
          <p>Chatbot is not enabled in this workspace.</p>
        ) : (
          status.data && (
            <div>
              <button type="button" className="button primary" onClick={openAuth}>
                Open Operator Auth
              </button>
            </div>
          )
        )}
        <p>
          <Link to="/runs">Back to runs list</Link>
        </p>
      </div>
    )
  }

  return (
    <ChatbotErrorBoundary>
      <ChatbotWorkspace sid={sid} />
    </ChatbotErrorBoundary>
  )
}

function isNarrowViewport(): boolean {
  return typeof window !== 'undefined' && window.innerWidth <= 960
}

function ChatbotWorkspace({ sid }: { sid?: string }) {
  const { token, client } = useAccess()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const list = useSessions()
  const handledCampaignParamRef = useRef<string | null>(null)

  const [sidebarOpen, setSidebarOpen] = useState(() => {
    if (isNarrowViewport()) return !sid
    return readLocalStorage('aegis-chatbot-sidebar') !== 'collapsed'
  })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>()
  const [language, setLanguage] = useState<Language>('en')
  const [runPickerOpen, setRunPickerOpen] = useState(false)
  const [queuedPrompt, setQueuedPrompt] = useState<string | undefined>()
  const [renameTarget, setRenameTarget] = useState<Session | null>(null)
  const [renameInput, setRenameInput] = useState('')
  const [deleteTarget, setDeleteTarget] = useState<Session | null>(null)

  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  function setSidebar(open: boolean) {
    setSidebarOpen(open)
    if (!isNarrowViewport()) {
      writeLocalStorage('aegis-chatbot-sidebar', open ? 'expanded' : 'collapsed')
    }
  }

  async function handleCreateHelp() {
    setBusy(true)
    setError(undefined)
    const location = window.location.pathname
    const stillHere = () =>
      mountedRef.current && getOperatorToken() === token && window.location.pathname === location
    try {
      const session = await createHelpSession(token, language)
      if (stillHere()) {
        if (isNarrowViewport()) setSidebarOpen(false)
        navigate('/chat/' + session.id)
      }
    } catch (err) {
      setError(err)
    } finally {
      await list.refetch()
      setBusy(false)
    }
  }

  async function handleSelectRun(run: Run) {
    setBusy(true)
    setError(undefined)
    try {
      const detail = await fetchRunDetailReadOnly(run.key)
      const session = await createRunSession(
        token,
        run.key,
        detail.chat_pin ?? undefined,
        language,
      )
      if (queuedPrompt) {
        saveConversationView(session.id, { draft: queuedPrompt })
        setQueuedPrompt(undefined)
      }
      setRunPickerOpen(false)
      if (isNarrowViewport()) setSidebarOpen(false)
      await list.refetch()
      navigate('/chat/' + session.id)
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  async function handleSelectCampaign(campaign: CampaignSummary | { id: string }) {
    setBusy(true)
    setError(undefined)
    try {
      const session = await createCampaignSession(token, campaign.id, language)
      setRunPickerOpen(false)
      if (isNarrowViewport()) setSidebarOpen(false)
      await list.refetch()
      navigate('/chat/' + session.id)
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  async function handleSelectCompare(runKeys: string[]) {
    setBusy(true)
    setError(undefined)
    try {
      const session = await createCompareSession(token, runKeys, language)
      setRunPickerOpen(false)
      if (isNarrowViewport()) setSidebarOpen(false)
      await list.refetch()
      navigate('/chat/' + session.id)
    } catch (err) {
      setError(err)
    } finally {
      setBusy(false)
    }
  }

  const campaignParam = searchParams.get('campaign')
  useEffect(() => {
    if (!campaignParam || !token || handledCampaignParamRef.current === campaignParam) return
    handledCampaignParamRef.current = campaignParam
    setSearchParams({}, { replace: true })
    void handleSelectCampaign({ id: campaignParam })
  }, [campaignParam, token])

  async function submitRename() {
    if (!renameTarget) return
    const nextTitle = renameInput.trim()
    if (!nextTitle || nextTitle.length > 100) {
      setError(new Error('Conversation title must be between 1 and 100 characters.'))
      return
    }
    setBusy(true)
    setError(undefined)
    try {
      await renameSession(token, renameTarget.id, nextTitle)
      await client.invalidateQueries({ queryKey: ['history', renameTarget.id] })
      setRenameTarget(null)
    } catch (err) {
      setError(err)
    } finally {
      await list.refetch()
      setBusy(false)
    }
  }

  async function confirmDelete() {
    if (!deleteTarget) return
    const target = deleteTarget
    setBusy(true)
    setError(undefined)
    const location = window.location.pathname
    const stillHere = () =>
      mountedRef.current && getOperatorToken() === token && window.location.pathname === location
    try {
      await deleteSession(token, target.id)
      clearConversationView(target.id)
      setDeleteTarget(null)
      if (target.id === sid && stillHere()) {
        navigate('/chat', { replace: true })
      }
    } catch (err) {
      setError(err)
    } finally {
      await list.refetch()
      setBusy(false)
    }
  }

  const sessions = [
    ...new Map(
      (list.data?.pages.flatMap(p => p.items) ?? []).map(s => [s.id, s]),
    ).values(),
  ]

  return (
    <>
      <ChatbotLayout
        sidebarOpen={sidebarOpen}
        onDismissSidebar={() => setSidebarOpen(false)}
        sidebar={
          <ChatSidebar
            sessions={sessions}
            activeSid={sid}
            busy={busy}
            isFetching={list.isFetching}
            listError={list.error}
            actionError={error}
            hasNextPage={!!list.hasNextPage}
            onRetryList={() => void list.refetch()}
            onFetchNextPage={() => void list.fetchNextPage()}
            onNewHelp={() => void handleCreateHelp()}
            onOpenRunPicker={() => {
              setQueuedPrompt(undefined)
              setError(undefined)
              setRunPickerOpen(true)
            }}
            onRename={s => {
              setError(undefined)
              setRenameTarget(s)
              setRenameInput(s.title)
            }}
            onDelete={s => {
              setError(undefined)
              setDeleteTarget(s)
            }}
            onSelectSession={() => {
              if (isNarrowViewport()) setSidebarOpen(false)
            }}
            onCollapse={() => setSidebar(false)}
          />
        }
      >
        {sid ? (
          <ConversationView
            key={sid}
            sid={sid}
            sidebarOpen={sidebarOpen}
            onToggleSidebar={() => setSidebar(!sidebarOpen)}
            onRenameSession={s => {
              setError(undefined)
              setRenameTarget(s)
              setRenameInput(s.title)
            }}
            onDeleteSession={s => {
              setError(undefined)
              setDeleteTarget(s)
            }}
          />
        ) : (
          <EmptyAssistantState
            language={language}
            busy={busy}
            error={error}
            sidebarOpen={sidebarOpen}
            onToggleSidebar={() => setSidebar(!sidebarOpen)}
            onChangeLanguage={setLanguage}
            onCreateHelp={() => void handleCreateHelp()}
            onOpenRunPicker={prompt => {
              setQueuedPrompt(prompt)
              setError(undefined)
              setRunPickerOpen(true)
            }}
          />
        )}
      </ChatbotLayout>

      <RunPickerModal
        open={runPickerOpen}
        busy={busy}
        error={error}
        onClose={() => {
          setRunPickerOpen(false)
          setQueuedPrompt(undefined)
        }}
        onSelectRun={run => void handleSelectRun(run)}
        onSelectCampaign={camp => void handleSelectCampaign(camp)}
        onSelectCompare={keys => void handleSelectCompare(keys)}
      />

      {renameTarget && (
        <div
          className={styles.modalOverlay}
          role="dialog"
          aria-modal="true"
          aria-labelledby="rename-session-title"
          onMouseDown={e => {
            if (e.target === e.currentTarget) setRenameTarget(null)
          }}
        >
          <div className={styles.modalCard} style={{ maxWidth: 420 }}>
            <div className={styles.modalHeader}>
              <h2 id="rename-session-title">Rename conversation</h2>
              <button
                type="button"
                className={styles.iconBtn}
                aria-label="Close"
                onClick={() => setRenameTarget(null)}
              >
                <X size={16} aria-hidden="true" />
              </button>
            </div>
            <form
              className={styles.modalBody}
              onSubmit={e => {
                e.preventDefault()
                void submitRename()
              }}
            >
              <label style={{ fontSize: '0.84rem', color: 'var(--subtle)' }}>
                New title (1–100 characters)
                <input
                  autoFocus
                  type="text"
                  maxLength={100}
                  value={renameInput}
                  onChange={e => setRenameInput(e.target.value)}
                  style={{ marginTop: 6 }}
                />
              </label>
              {error != null && <ChatErrorBanner error={error} />}
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 4 }}>
                <button
                  type="button"
                  className={styles.headerLinkBtn}
                  onClick={() => setRenameTarget(null)}
                >
                  Cancel
                </button>
                <button type="submit" className={styles.sendBtn} disabled={busy}>
                  Save title
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {deleteTarget && (
        <div
          className={styles.modalOverlay}
          role="dialog"
          aria-modal="true"
          aria-labelledby="delete-session-title"
          onMouseDown={e => {
            if (e.target === e.currentTarget) setDeleteTarget(null)
          }}
        >
          <div className={styles.modalCard} style={{ maxWidth: 420 }}>
            <div className={styles.modalHeader}>
              <h2 id="delete-session-title">Delete conversation</h2>
              <button
                type="button"
                className={styles.iconBtn}
                aria-label="Close"
                onClick={() => setDeleteTarget(null)}
              >
                <X size={16} aria-hidden="true" />
              </button>
            </div>
            <div className={styles.modalBody}>
              <p style={{ margin: 0, fontSize: '0.88rem', lineHeight: 1.5 }}>
                Delete conversation <strong>{deleteTarget.title}</strong> and its entire message
                history? This action does not affect research run data.
              </p>
              {error != null && <ChatErrorBanner error={error} />}
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 6 }}>
                <button
                  type="button"
                  className={styles.headerLinkBtn}
                  onClick={() => setDeleteTarget(null)}
                >
                  Cancel
                </button>
                <button
                  type="button"
                  className={styles.stopBtn}
                  disabled={busy}
                  onClick={() => void confirmDelete()}
                >
                  Delete conversation
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  )
}

export default ChatbotWorkspacePage
