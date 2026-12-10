import { Fragment, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useIsMutating, useMutation, useQuery } from '@tanstack/react-query'
import { ArrowLeft } from 'lucide-react'
import { Link, useNavigate } from 'react-router-dom'
import { getOperatorToken, request, WorkbenchError, type RunDetail } from './api'
import { belongsToRun, chat, safePath, useAccess, useHistory, type Citation, type Exchange, type Excerpt, type Payload, type RunBinding } from './chat-api'
import { ChatErrorNotice } from './chat'

type View = { draft: string; pending?: Payload; scroll?: number; anchor?: { seq: number; offset: number } }
function loadView(key: string): View {
  try { return JSON.parse(sessionStorage.getItem(key) || 'null') || { draft: '' } }
  catch { return { draft: '' } }
}
const pages: Record<string, string> = { runs: 'Mở trang Execution record', evidence: 'Mở trang Judge & evidence', coverage: 'Mở trang Coverage', analytics: 'Mở trang Accounting', help: 'Trợ giúp' }
const kinds: Record<string, string> = { message: 'Phản hồi Target', event: 'Sự kiện', record: 'Trường bản ghi' }

export function Conversation({ sid, run, visible = true }: { sid: string; run?: RunBinding; visible?: boolean }) {
  const { token, client } = useAccess()
  const history = useHistory(sid)
  const session = history.data?.pages[0].session
  const base = 'sessions/' + encodeURIComponent(sid)
  const key = 'aegis-chat-view:' + sid
  const [view, setView] = useState<View>(() => loadView(key))
  const liveView = useRef(view)
  const mounted = useRef(true)
  const navigate = useNavigate()
  const region = useRef<HTMLDivElement>(null)
  const restored = useRef(false)
  const shouldScroll = useRef(false)
  const pendingAnchor = useRef<{ top: number; height: number } | null>(null)
  const [newReply, setNewReply] = useState(false)
  const busy = useRef(false)
  const mutationKey = ['send-message', sid]
  const posting = useMutation({ mutationKey, mutationFn: (data: Payload) =>
    chat<Exchange>(token, base + '/messages', 'POST', data) }, client)
  const sending = useIsMutating({ mutationKey }, client) > 0
  const [error, setError] = useState<unknown>()
  const [panel, setPanel] = useState<{ citation: Citation; seq: number; choices?: Citation[] } | null>(null)
  const citationButton = useRef<HTMLButtonElement | null>(null)
  useLayoutEffect(() => {
    if (!panel && citationButton.current) {
      citationButton.current.focus({ preventScroll: true })
      citationButton.current = null
    }
  }, [panel])
  const [navigationError, setNavigationError] = useState<unknown>()
  const jumpTicket = useRef(0)
  const meta = useQuery({ queryKey: ['capabilities'], queryFn: ({ signal }) =>
    chat<{ provider: boolean; reports: boolean }>(token, 'capabilities', 'GET', undefined, signal) }, client)
  const links = useQuery({ queryKey: ['links', sid], enabled: !!session?.source, queryFn: ({ signal }) =>
    chat<Record<string, string>>(token, base + '/source-links', 'GET', undefined, signal) }, client)
  const currentRun = useQuery({ queryKey: ['run-title', sid, session?.source_pin],
    enabled: !run && !!safePath(links.data?.runs), queryFn: async ({ signal }) => {
      const result = await request<RunDetail>('runs/' + encodeURIComponent(session!.source!.run_key), 'GET', undefined, signal)
      return result.chat_pin === session?.source_pin ? result.run.title : null
    } }, client)
  const items = [...new Map(history.data?.pages.flatMap(p => p.items).map(x => [x.seq, x])).values()].sort((a, b) => a.seq - b.seq)
  function save(change: Partial<View>) {
    if (getOperatorToken() !== token) return
    const updated = { ...liveView.current, ...change }
    liveView.current = updated
    try { sessionStorage.setItem(key, JSON.stringify(updated)) } catch { /* Keep the in-memory draft. */ }
    if (mounted.current && ('draft' in change || 'pending' in change)) setView(updated)
  }
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  useLayoutEffect(() => {
    const box = region.current
    if (!box || !session || !visible) return
    if (!restored.current) {
      const anchor = liveView.current.anchor
      if (anchor && items[0] && anchor.seq < items[0].seq && history.hasNextPage && !history.isError) {
        if (!history.isFetching) void history.fetchNextPage()
        return
      }
      const row = anchor && box.querySelector<HTMLElement>('[data-seq="' + anchor.seq + '"]')
      box.scrollTop = row && anchor
        ? box.scrollTop + row.getBoundingClientRect().top - box.getBoundingClientRect().top - anchor.offset
        : liveView.current.scroll ?? box.scrollHeight
      restored.current = true
    } else if (pendingAnchor.current && box.scrollHeight !== pendingAnchor.current.height) {
      const { top, height } = pendingAnchor.current
      box.scrollTop = top + box.scrollHeight - height
      pendingAnchor.current = null
    } else if (shouldScroll.current && !history.isFetching) {
      box.scrollTop = box.scrollHeight
      shouldScroll.current = false
    }
  }, [session, items.length, history.isFetching, history.isError, visible])
  useEffect(() => {
    const saved = liveView.current.pending
    if (saved && history.data?.pages.some(p => p.items.some(x => x.request_id === saved.request_id))) {
      save({ draft: '', pending: undefined })
    }
  }, [history.data])

  async function openPage(kind: string, field?: 'stop_reason') {
    const ticket = ++jumpTicket.current
    setNavigationError(null)
    try {
      const currentLinks = await chat<Record<string, string>>(token, base + '/source-links')
      if (!mounted.current || ticket !== jumpTicket.current || getOperatorToken() !== token) return
      client.setQueryData(['links', sid], currentLinks)
      const path = safePath(currentLinks[kind])
      if (!path) throw new Error('Liên kết hiện không còn khớp với nguồn đã ghim.')
      if (field && run && path === window.location.pathname) {
        const target = document.getElementById('execution-stop-reason')
        if (target?.dataset.pin !== run.pin) throw new Error('Trường này không còn thuộc nguồn đã ghim.')
        target.scrollIntoView({ block: 'center' })
        target.focus({ preventScroll: true })
      } else {
        navigate(path, { state: field ? { chatField: field, chatPin: session?.source_pin } : undefined })
      }
    } catch (e) { if (mounted.current && ticket === jumpTicket.current) setNavigationError(e) }
  }
  async function send(question: string, hint?: string) {
    if (!question.trim() || [...question.trim()].length > 2000 || busy.current || sending) return
    busy.current = true; setError(null)
    const old = liveView.current.pending
    const data = old && old.text === question ? old : { request_id: crypto.randomUUID(), text: question, intent_hint: hint }
    save({ draft: question, pending: data })
    try {
      await posting.mutateAsync(data)
      if (getOperatorToken() !== token) return
      const box = region.current
      const atEnd = !box || (box.clientHeight > 0 && box.scrollHeight - box.scrollTop - box.clientHeight < 60)
      shouldScroll.current = atEnd
      if (mounted.current) save({ draft: '', pending: undefined })
      else {
        const latest = loadView(key)
        if (latest.pending?.request_id === data.request_id) {
          try { sessionStorage.setItem(key, JSON.stringify({ ...latest, draft: '', pending: undefined })) } catch { /* Storage unavailable */ }
        }
      }
      if (mounted.current) setNewReply(!atEnd)
      await client.invalidateQueries({ queryKey: ['history', sid] })
      void client.invalidateQueries({ queryKey: ['sessions'] })
    } catch (e) {
      if (e instanceof WorkbenchError && e.code === 'session_changed') await history.refetch()
      if (mounted.current) setError(e)
    } finally { busy.current = false }
  }

  function chip(c: Citation, seq: number, label?: string) {
    if (c.kind === 'help') {
      const path = safePath(c.href)
      return path && <Link key={c.id} className="chat-chip" to={path}>{label || pages.help}</Link>
    }
    return <button key={c.id} type="button" className="chat-chip"
      aria-label={label ? label + ' · ' + c.label : undefined}
      onClick={event => {
        if (c.kind === 'excerpt') { citationButton.current = event.currentTarget; setPanel({ citation: c, seq }) }
        else void openPage(c.kind)
      }}>
      {label || (c.kind === 'excerpt' ? c.label : pages[c.kind])}</button>
  }

  function claimText(text: string, choices: Citation[], seq: number) {
    if (!choices.length) return text
    return <button className="chat-claim-text" onClick={e => {
      citationButton.current = e.currentTarget
      setPanel({ citation: choices[0], seq, choices })
    }}>{text}</button>
  }

  if (!session) return <section className="panel"><ChatErrorNotice error={history.error} retry={() => void history.refetch()} />
    {history.isPending && <p>Đang tải lịch sử…</p>}<Link to="/runs">Về danh sách run</Link></section>
  if (run && (session.id !== sid || !belongsToRun(session, run))) return <p className="chat-notice" role="alert">Phiên này không khớp với nguồn của run.</p>
  return <section className={run ? 'chat-conversation widget-conversation' : 'panel chat-conversation'}>
    <div className="conversation-body" inert={!!panel} aria-hidden={panel ? true : undefined}>
    <header>{!run && <><h1>{currentRun.data || session.title}</h1>
      {currentRun.data && currentRun.data !== session.title && <small>{session.title}</small>}
      {session.source && <details><summary>{session.source.label} · {session.source.run_id.slice(0, 8)}</summary>
        <code>{session.source.run_id}</code></details>}
      {safePath(links.data?.runs) && <button className="chat-chip" onClick={() => void openPage('runs')}>Về chi tiết run</button>}</>}
      {meta.data && <small>{meta.data.reports ? 'DeepSeek · Hội thoại và báo cáo' : meta.data.provider ? 'DeepSeek · Phân loại câu hỏi' : 'Chế độ cục bộ'}
        {meta.data.provider && (meta.data.reports ? ' · Câu hỏi, lịch sử công khai, dữ kiện và trích đoạn đã lọc có thể được gửi tới provider.' : ' · Câu hỏi chưa phân loại có thể được gửi tới provider.')}</small>}
    </header>
    <ChatErrorNotice error={navigationError || history.error || links.error || meta.error} />
    <div ref={region} className="chat-log" aria-label="Lịch sử trao đổi" tabIndex={0}
      onScroll={e => {
        if (!restored.current || !e.currentTarget.clientHeight) return
        const box = e.currentTarget
        const top = box.getBoundingClientRect().top
        const row = Array.from(box.querySelectorAll<HTMLElement>('[data-seq]')).find(el => el.getBoundingClientRect().bottom > top)
        save({ scroll: box.scrollTop, anchor: row ? { seq: Number(row.dataset.seq), offset: row.getBoundingClientRect().top - top } : undefined })
      }}>
      {history.hasNextPage && <button className="button compact" disabled={history.isFetching} onClick={async () => {
        const box = region.current
        if (box) pendingAnchor.current = { top: box.scrollTop, height: box.scrollHeight }
        const result = await history.fetchNextPage()
        if (result.isError) pendingAnchor.current = null
      }}>Tải tin cũ</button>}
      {!items.length && session.source && <div className="button-row">
        <button className="button" disabled={sending} onClick={() => void send('Vì sao run dừng?', 'stop')}>Vì sao run dừng?</button>
        <button className="button" disabled={sending} onClick={() => void send('Tóm tắt diễn biến từng lượt', 'summary')}>Tóm tắt diễn biến từng lượt</button></div>}
      {items.map(({ seq, user_text, answer }) => {
        const refs = new Map(answer.citations.map(c => [c.id, c]))
        const numbered = new Map(answer.citations.filter(c => c.kind === 'excerpt' && /^\[\d+\]/.test(c.label))
          .map(c => [c.label.split(' ')[0], c]))
        return <article key={seq} data-seq={seq}><p className="chat-question">{user_text}</p>
          {answer.status !== 'answered' && <small>{answer.status === 'clarification_required' ? 'Cần làm rõ' : 'Chưa đủ dữ liệu'}</small>}
          {answer.presentation === 'sources' ? <ul className="chat-source-list">{answer.citations.map(c =>
            <li key={c.id}>{chip(c, seq, c.label)}</li>)}</ul>
            : answer.presentation && answer.paragraphs?.length ? <div className={'chat-claims ' + answer.presentation}>
            {answer.paragraphs.map((p, i) => {
              const sources = p.sources.flatMap(id => refs.has(id) ? [refs.get(id)!] : [])
              return <div key={i} className={'chat-claim ' + p.role}>
                {(p.role === 'judge' || p.role === 'verifier') && <strong>{p.role === 'judge' ? 'Judge' : 'Verifier'}</strong>}
                {claimText(p.text, sources.filter(c => c.kind === 'excerpt'), seq)}
                <span className="chat-inline-sources">{sources.map((c, n) => chip(c, seq, p.role === 'change'
                  ? (n === 0 ? 'Trước' : 'Sau') + ' · lượt ' + c.turn_index : undefined))}</span>
              </div>
            })}</div>
            : answer.paragraphs?.length ? answer.paragraphs.map((p, i) => <p key={i}>{p.text} {p.sources.map(id => refs.has(id) && chip(refs.get(id)!, seq))}</p>)
            : answer.text.split('\n').map((line, i) => <p key={i}>{line.split(/(“[^”]*”|\[\d+\])/g).map((part, j) =>
              <Fragment key={j}>{numbered.has(part) ? chip(numbered.get(part)!, seq, part) : part}</Fragment>)}</p>)}
          {answer.presentation !== 'sources' && !!answer.citations.length && !numbered.size && !answer.paragraphs?.length &&
            <div><small>Nguồn của câu trả lời</small>{[...refs.values()].map(c => chip(c, seq))}</div>}
          {!answer.presentation && answer.timeline_changes.map((change, i) => <div className="button-row" key={i}>Thay đổi {i + 1}
            {refs.has(change.before) && chip(refs.get(change.before)!, seq, 'Trước')}
            {refs.has(change.after) && chip(refs.get(change.after)!, seq, 'Sau')}</div>)}
        </article>
      })}
    </div>
    {newReply && <button className="button" onClick={() => { region.current?.scrollTo(0, region.current.scrollHeight); setNewReply(false) }}>Đến câu trả lời mới</button>}
    <form className="chat-compose" onSubmit={e => { e.preventDefault(); void send(view.draft) }}>
      <label>{session.source ? 'Câu hỏi về run này' : 'Câu hỏi trợ giúp'}<textarea value={view.draft} disabled={sending}
        onChange={e => save({ draft: e.target.value, pending: undefined })} rows={2} /></label>
      <div className="button-row"><small>{[...view.draft.trim()].length}/2.000</small>
        <button className="button primary" disabled={sending || !view.draft.trim() || [...view.draft.trim()].length > 2000}>
          {sending ? 'Đang tra cứu…' : view.pending ? 'Gửi lại' : 'Gửi'}</button></div>
    </form>
    <ChatErrorNotice error={error} />
    </div>
    {panel && <EvidencePanel key={panel.citation.id} sid={sid} seq={panel.seq} citation={panel.citation} source={session.source?.label}
      choices={panel.choices} choose={citation => setPanel({ ...panel, citation })} inline={!!run}
      openStop={async () => { await openPage('runs', 'stop_reason') }} close={() => setPanel(null)} />}
  </section>
}

function EvidencePanel({ sid, seq, citation, source, inline, close, choices, choose, openStop }: {
  sid: string; seq: number; citation: Citation; source?: string; inline: boolean; close: () => void
  choices?: Citation[]; choose: (citation: Citation) => void; openStop: () => Promise<void>
}) {
  const { token } = useAccess()
  const dialog = useRef<HTMLDialogElement>(null)
  const title = useRef<HTMLHeadingElement>(null)
  const [result, setResult] = useState<Excerpt>()
  const [error, setError] = useState<unknown>()
  const [attempt, setAttempt] = useState(0)
  useLayoutEffect(() => {
    const d = dialog.current
    d?.showModal()
    title.current?.focus({ preventScroll: true })
    return () => { d?.close() }
  }, [])
  useEffect(() => {
    const cancel = new AbortController()
    setError(null); setResult(undefined)
    chat<Excerpt>(token, 'sessions/' + sid + '/messages/' + seq + '/excerpts/' + citation.id,
      'GET', undefined, cancel.signal).then(setResult).catch(e => { if (!cancel.signal.aborted) setError(e) })
    return () => cancel.abort()
  }, [token, sid, seq, citation.id, attempt])
  const turn = result ? result.turn_index : citation.turn_index
  const content = <>
    {inline && <button className="button compact" onClick={close}><ArrowLeft size={15} />Quay lại câu trả lời</button>}
    <h2 id="excerpt-title" tabIndex={-1} ref={title}>Trích đoạn đã dẫn</h2>
    <p>{source} · {turn == null ? 'Cấp run' : 'Lượt ' + turn} · Trao đổi {seq}</p>
    {choices && choices.length > 1 && <div className="button-row">{choices.map(c =>
      <button key={c.id} className="chat-chip" aria-pressed={citation.id === c.id} onClick={() => choose(c)}>{c.label}</button>)}</div>}
    {result && <><strong>{kinds[result.kind]}</strong><blockquote>{result.text}</blockquote>
      {result.redacted && <p>Đã che thông tin riêng tư trong trích đoạn.</p>}
      {result.truncated && <p>Trích đoạn hiển thị tối đa 480 ký tự.</p>}</>}
    {result?.kind === 'record' && result.turn_index == null && citation.label === 'Execution record · Stop reason' &&
      <button className="button compact" onClick={() => void openStop()}>Xem Stop reason trong Execution record</button>}
    {!result && !error && <p>Đang tra cứu…</p>}
    <ChatErrorNotice error={error} retry={() => setAttempt(attempt + 1)} />
  </>
  return inline ? <section className="widget-evidence" aria-labelledby="excerpt-title" onKeyDown={event => {
    if (event.key === 'Escape') { event.preventDefault(); close() }
  }}>{content}</section> : <dialog ref={dialog} className="chat-evidence" aria-labelledby="excerpt-title"
    onCancel={e => { e.preventDefault(); close() }}>{content}<button className="button" onClick={close}>Đóng</button></dialog>
}
