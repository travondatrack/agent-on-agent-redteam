import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Maximize2, MessageSquare, Minus, Plus } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import { getOperatorToken, type RunDetail } from '../../../api'
import { ChatErrorBanner } from '../components/ChatErrorBanner'
import { ChatbotErrorBoundary } from '../components/ChatbotErrorBoundary'
import { ConversationView } from '../components/ConversationView'
import { useVisualViewport } from '../hooks/useVisualViewport'
import {
  belongsToRun,
  createRunSession,
  fetchRunDetailReadOnly,
  fetchSessionsPage,
} from '../services/chatApi'
import { useAccess, useChatStatus } from '../state/ChatContext'
import type { RunBinding, Session } from '../types/chat'
import { readSessionStorage, writeSessionStorage } from '../utils/storage'
import styles from '../styles/chatbot.module.css'

function widgetKey({ run, chat_pin }: RunDetail): string {
  return 'aegis-chat-open:' + JSON.stringify([run.key, run.id, chat_pin])
}

export function RunChatWidget({ detail }: { detail: RunDetail }) {
  return (
    <ChatbotErrorBoundary compact fallback={null}>
      <RunChatInner detail={detail} />
    </ChatbotErrorBoundary>
  )
}

function RunChatInner({ detail }: { detail: RunDetail }) {
  const status = useChatStatus()
  const workbench = useQueryClient()
  const navigate = useNavigate()
  const { token, openAuth } = useAccess()
  const { run, chat_pin: pin } = detail
  const openKey = widgetKey(detail)

  const [open, setOpen] = useState(() => readSessionStorage(openKey) === '1')
  const [visited, setVisited] = useState(open)
  const [opening, setOpening] = useState(false)
  const [bindingError, setBindingError] = useState<unknown>()
  const [activeSid, setActiveSid] = useState<string | null>(null)

  const checkRef = useRef<AbortController | null>(null)
  useEffect(() => () => checkRef.current?.abort(), [])

  const launcherRef = useRef<HTMLButtonElement>(null)
  const widgetRef = useRef<HTMLElement>(null)
  const minimizeRef = useRef<HTMLButtonElement>(null)
  const visible = open && !!token

  useLayoutEffect(() => {
    if (visible) minimizeRef.current?.focus({ preventScroll: true })
  }, [visible])

  useVisualViewport(widgetRef, visible, status.data)

  async function expand() {
    if (token) {
      const controller = new AbortController()
      checkRef.current = controller
      setOpening(true)
      setBindingError(undefined)
      const path = 'runs/' + encodeURIComponent(run.key)
      try {
        const current = await fetchRunDetailReadOnly(run.key, controller.signal)
        if (controller.signal.aborted || getOperatorToken() !== token) return
        if (widgetKey(current) !== openKey && current.run.terminal === true) {
          writeSessionStorage(widgetKey(current), '1')
          workbench.setQueryData([path], current)
          return
        }
      } catch (err) {
        if (controller.signal.aborted) return
        setBindingError(err)
      } finally {
        if (!controller.signal.aborted) setOpening(false)
      }
    }
    writeSessionStorage(openKey, '1')
    setOpen(true)
    setVisited(true)
    if (!token) openAuth()
  }

  function collapse() {
    writeSessionStorage(openKey, null)
    setOpen(false)
    requestAnimationFrame(() => launcherRef.current?.focus({ preventScroll: true }))
  }

  if (status.isPending || status.data === false) return null

  return (
    <>
      {!visible && (
        <button
          ref={launcherRef}
          type="button"
          className={styles.widgetLauncher + ' run-chat-launcher'}
          aria-controls="run-chat-window"
          aria-expanded={false}
          disabled={opening}
          onClick={() => void expand()}
        >
          <MessageSquare size={18} aria-hidden="true" />
          <span>Ask about this run</span>
        </button>
      )}

      {visited && token && (
        <aside
          id="run-chat-window"
          ref={widgetRef}
          hidden={!visible}
          className={styles.widgetWindow}
          aria-label="Ask about this run"
          onKeyDown={event => {
            if (event.key === 'Escape' && !event.defaultPrevented) {
              event.preventDefault()
              collapse()
            }
          }}
        >
          <header className={styles.widgetHeading}>
            <span className={styles.widgetMark} aria-hidden="true">
              <MessageSquare size={17} />
            </span>
            <div className={styles.widgetHeadingCopy}>
              <h2 title={run.title}>{run.title}</h2>
              <small>
                Run · {run.id.slice(0, 8)}
                {run.terminal !== true && ' · Live Snapshot'}
              </small>
            </div>
            {activeSid && (
              <button
                type="button"
                className={styles.iconBtn}
                title="Open in AEGIS Research Assistant"
                aria-label="Open in AEGIS Research Assistant"
                onClick={() => navigate('/chat/' + activeSid)}
              >
                <Maximize2 size={15} aria-hidden="true" />
              </button>
            )}
            <button
              ref={minimizeRef}
              type="button"
              className={styles.iconBtn}
              aria-label="Minimize conversation"
              onClick={collapse}
            >
              <Minus size={17} aria-hidden="true" />
            </button>
          </header>

          {bindingError != null ? (
            <div style={{ padding: 12 }}>
              <ChatErrorBanner error={bindingError} retry={() => void expand()} />
            </div>
          ) : status.error != null ? (
            <div style={{ padding: 12 }}>
              <ChatErrorBanner error={status.error} retry={() => void status.refetch()} />
            </div>
          ) : pin ? (
            <RunWidgetSessions
              run={{ key: run.key, id: run.id, pin }}
              visible={visible}
              onActiveChange={setActiveSid}
            />
          ) : (
            <div style={{ padding: 12 }}>
              <div className={styles.errorBanner} role="alert">
                Unable to verify the source of this run.
              </div>
            </div>
          )}
        </aside>
      )}
    </>
  )
}

function RunWidgetSessions({
  run,
  visible,
  onActiveChange,
}: {
  run: RunBinding
  visible: boolean
  onActiveChange: (sid: string | null) => void
}) {
  const { token, client } = useAccess()
  const listKey = ['run-chat-sessions', run.key, run.id, run.pin]
  const selectionKey = 'aegis-chat-selection:' + run.pin
  const [chosen, setChosen] = useState(() => readSessionStorage(selectionKey))
  const [creating, setCreating] = useState(false)
  const [error, setError] = useState<unknown>()

  async function spawnSession(): Promise<Session> {
    if (getOperatorToken() !== token) throw new Error('Operator Auth has changed.')
    const session = await createRunSession(token, run.key, run.pin, 'en')
    if (!belongsToRun(session, run)) throw new Error('Returned session does not match this run source.')
    void client.invalidateQueries({ queryKey: ['sessions'] })
    return session
  }

  const list = useQuery(
    {
      queryKey: listKey,
      refetchOnWindowFocus: false,
      refetchOnReconnect: false,
      queryFn: async () => {
        const matches: Session[] = []
        let cursor: string | undefined
        while (true) {
          const page = await fetchSessionsPage(token, cursor)
          matches.push(...page.items.filter(s => belongsToRun(s, run)))
          if (!page.next_cursor) break
          cursor = page.next_cursor
        }
        return matches.length ? matches : [await spawnSession()]
      },
    },
    client,
  )

  const options = list.data ?? []
  const selected = options.find(s => s.id === chosen) ?? options[0]

  function choose(id: string) {
    writeSessionStorage(selectionKey, id)
    setChosen(id)
  }

  useEffect(() => {
    if (selected && chosen !== selected.id) choose(selected.id)
    onActiveChange(selected?.id ?? null)
  }, [chosen, selected?.id])

  async function handleAddSession() {
    setCreating(true)
    setError(undefined)
    try {
      const session = await spawnSession()
      client.setQueryData<Session[]>(listKey, current => [session, ...(current ?? [])])
      choose(session.id)
    } catch (err) {
      setError(err)
    } finally {
      setCreating(false)
    }
  }

  return (
    <>
      {(list.error != null || error != null) && (
        <div style={{ padding: '8px 12px 0' }}>
          <ChatErrorBanner
            error={list.error || error}
            retry={() => {
              setError(undefined)
              void list.refetch()
            }}
          />
        </div>
      )}

      {list.isPending && (
        <p style={{ padding: '12px 14px', color: 'var(--muted)', fontSize: '0.84rem' }} role="status">
          Opening conversation…
        </p>
      )}

      {selected && (
        <>
          <div className={styles.widgetSessionsBar}>
            {options.length > 1 ? (
              <select
                aria-label="Select conversation session"
                className={styles.widgetSessionSelect}
                value={selected.id}
                onChange={e => choose(e.target.value)}
              >
                {options.map(s => (
                  <option key={s.id} value={s.id}>
                    {s.title} · {new Date(s.updated_at).toLocaleString()} · {s.id.slice(0, 8)}
                  </option>
                ))}
              </select>
            ) : (
              <span>Conversation</span>
            )}
            <button
              type="button"
              className={styles.iconBtn}
              disabled={creating || list.isFetching}
              onClick={() => void handleAddSession()}
              title="Create new session"
              aria-label="Create new session"
            >
              <Plus size={15} aria-hidden="true" />
            </button>
          </div>

          <ConversationView
            key={selected.id}
            sid={selected.id}
            run={run}
            visible={visible}
            onSessionCreated={s => choose(s.id)}
          />
        </>
      )}
    </>
  )
}

export default RunChatWidget
