import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { MessageSquare, Minus, Plus } from 'lucide-react'
import { getOperatorToken, request, type RunDetail } from './api'
import { belongsToRun, chat, useAccess, useChatStatus, type RunBinding, type Session, type SessionsPage } from './chat-api'
import { ChatErrorNotice } from './chat'
import { Conversation } from './chat-conversation'

function stored(key: string) {
  try { return sessionStorage.getItem(key) } catch { return null }
}
function remember(key: string, value: string | null) {
  try {
    if (value === null) sessionStorage.removeItem(key)
    else sessionStorage.setItem(key, value)
  } catch { /* React state still works for this visit. */ }
}

function widgetKey({ run, chat_pin }: RunDetail) {
  return 'aegis-chat-open:' + JSON.stringify([run.key, run.id, chat_pin])
}

export function RunChat({ detail }: { detail: RunDetail }) {
  const status = useChatStatus()
  const workbench = useQueryClient()
  const { token, openAuth } = useAccess()
  const { run, chat_pin: pin } = detail
  const openKey = widgetKey(detail)
  const [open, setOpen] = useState(() => stored(openKey) === '1')
  const [visited, setVisited] = useState(open)
  const [opening, setOpening] = useState(false)
  const [bindingError, setBindingError] = useState<unknown>()
  const check = useRef<AbortController | null>(null)
  useEffect(() => () => check.current?.abort(), [])
  const launcher = useRef<HTMLButtonElement>(null)
  const widget = useRef<HTMLElement>(null)
  const minimize = useRef<HTMLButtonElement>(null)
  const visible = open && !!token
  useLayoutEffect(() => {
    if (!visible) return
    minimize.current?.focus({ preventScroll: true })
    const viewport = window.visualViewport
    if (!viewport) return
    // Mobile browsers may shrink only the visual viewport while the keyboard is open.
    const syncViewport = () => {
      widget.current?.style.setProperty('--chat-height', viewport.height + 'px')
      widget.current?.style.setProperty('--chat-inset', Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop) + 'px')
    }
    syncViewport()
    viewport.addEventListener('resize', syncViewport)
    viewport.addEventListener('scroll', syncViewport)
    return () => {
      viewport.removeEventListener('resize', syncViewport)
      viewport.removeEventListener('scroll', syncViewport)
    }
  }, [visible, status.data])
  async function expand() {
    if (token) {
      const controller = new AbortController()
      check.current = controller
      setOpening(true)
      setBindingError(null)
      const path = 'runs/' + encodeURIComponent(run.key)
      try {
        const current = await request<RunDetail>(path, 'GET', undefined, controller.signal)
        if (controller.signal.aborted || getOperatorToken() !== token) return
        if (widgetKey(current) !== openKey || current.run.terminal !== true) {
          if (current.run.terminal === true) remember(widgetKey(current), '1')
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
    remember(openKey, '1')
    setOpen(true)
    setVisited(true)
    if (!token) openAuth()
  }
  function collapse() {
    remember(openKey, null)
    setOpen(false)
    requestAnimationFrame(() => launcher.current?.focus({ preventScroll: true }))
  }
  if (status.isPending || status.data === false) return null
  return <>
    {!visible && <button ref={launcher} className="button primary run-chat-launcher"
      aria-controls="run-chat-window" aria-expanded={false} disabled={opening} onClick={() => void expand()}>
      <MessageSquare size={18} aria-hidden="true" />Hỏi về run này</button>}
    {visited && token && <aside id="run-chat-window" ref={widget} hidden={!visible}
      className="run-chat-window" aria-label="Hỏi về run này" onKeyDown={event => {
        if (event.key === 'Escape' && !event.defaultPrevented) { event.preventDefault(); collapse() }
      }}>
      <header className="run-chat-heading">
        <span className="run-chat-mark"><MessageSquare size={19} aria-hidden="true" /></span>
        <div><h2 title={run.title}>{run.title}</h2><small>Run · {run.id.slice(0, 8)}</small></div>
        <button ref={minimize} className="icon" aria-label="Thu nhỏ hội thoại" onClick={collapse}><Minus size={18} /></button>
      </header>
      {bindingError ? <ChatErrorNotice error={bindingError} retry={() => void expand()} />
        : status.error ? <ChatErrorNotice error={status.error} retry={() => void status.refetch()} />
        : pin ? <RunSessions run={{ key: run.key, id: run.id, pin }} visible={visible} />
        : <p className="chat-notice">Chưa xác minh được nguồn của run này.</p>}
    </aside>}
  </>
}

function RunSessions({ run, visible }: { run: RunBinding; visible: boolean }) {
  const { token, client } = useAccess()
  const listKey = ['run-chat-sessions', run.key, run.id, run.pin]
  const selectionKey = 'aegis-chat-selection:' + run.pin
  const [chosen, setChosen] = useState(() => stored(selectionKey))
  const [creating, setCreating] = useState(false)
  const [error, setError] = useState<unknown>()
  async function createSession() {
    if (getOperatorToken() !== token) throw new Error('Operator Auth đã thay đổi.')
    const session = await chat<Session>(token, 'sessions', 'POST', {
      scope: { kind: 'run', run_key: run.key }, expected_pin: run.pin, language: 'vi',
    })
    if (!belongsToRun(session, run)) throw new Error('Phiên trả về không khớp với nguồn của run.')
    void client.invalidateQueries({ queryKey: ['sessions'] })
    return session
  }
  // Opening the widget starts its first session. Concurrent opens share this lookup/creation.
  const list = useQuery({ queryKey: listKey, refetchOnWindowFocus: false, refetchOnReconnect: false,
    queryFn: async () => {
      const matches: Session[] = []
      let path = 'sessions'
      while (path) {
        const page = await chat<SessionsPage>(token, path)
        matches.push(...page.items.filter(session => belongsToRun(session, run)))
        path = page.next_cursor ? 'sessions/page/' + encodeURIComponent(page.next_cursor) : ''
      }
      return matches.length ? matches : [await createSession()]
    },
  }, client)
  const options = list.data ?? []
  const selected = options.find(session => session.id === chosen) ?? options[0]
  function choose(id: string) {
    remember(selectionKey, id)
    setChosen(id)
  }
  // Keep the automatic first choice stable if another session becomes more recent.
  useEffect(() => {
    if (selected && chosen !== selected.id) choose(selected.id)
  }, [chosen, selected?.id])
  async function add() {
    setCreating(true)
    setError(null)
    try {
      const session = await createSession()
      client.setQueryData<Session[]>(listKey, current => [session, ...(current ?? [])])
      choose(session.id)
    } catch (e) { setError(e) }
    finally { setCreating(false) }
  }
  return <>
    <ChatErrorNotice error={list.error || error} retry={() => { setError(null); void list.refetch() }} />
    {list.isPending && <p className="widget-status" role="status">Đang mở hội thoại…</p>}
    {selected && <>
      <div className="run-chat-sessions">
        {options.length > 1 ? <select aria-label="Chọn phiên hội thoại" value={selected.id} onChange={e => choose(e.target.value)}>
          {options.map(s => <option key={s.id} value={s.id}>{s.title} · {new Date(s.updated_at).toLocaleString()} · {s.id.slice(0, 8)}</option>)}
        </select> : <span>Hội thoại</span>}
        <button className="icon" disabled={creating || list.isFetching} onClick={() => void add()}
          title="Tạo phiên mới" aria-label="Tạo phiên mới"><Plus size={16} /></button>
      </div>
      <Conversation key={selected.id} sid={selected.id} run={run} visible={visible} />
    </>}
  </>
}
