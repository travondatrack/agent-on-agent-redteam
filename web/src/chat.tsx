import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { Panel } from './ui'
import { getOperatorToken, WorkbenchError } from './api'
import { chat, useAccess, useChatStatus, useSessions, type Session } from './chat-api'
import { Conversation } from './chat-conversation'
import './chat.css'

export function ChatErrorNotice({ error, retry }: { error: unknown; retry?: () => void }) {
  const { openAuth } = useAccess()
  const unauthorized = error instanceof WorkbenchError && error.status === 401
  const open = useRef(openAuth)
  open.current = openAuth
  useEffect(() => { if (unauthorized) open.current() }, [unauthorized])
  if (!error) return null
  let message = error instanceof Error ? error.message : 'Không kết nối được tới Workbench.'
  if (error instanceof WorkbenchError) {
    const labels: Record<string, string> = {
      invalid_token: 'Token không hợp lệ. Hãy nhập lại Operator Auth.',
      operator_required: 'Workbench cần được cấu hình token phía server.',
      session_changed: 'Phiên vừa được cập nhật. Kiểm tra lịch sử rồi gửi lại.',
      session_full: 'Phiên đã đủ 100 lượt. Hãy tạo phiên mới.',
      workspace_full: 'Workspace đã đủ 100 phiên. Hãy mở Hội thoại để quản lý các phiên cũ.',
      excerpt_unavailable: 'Trích đoạn này hiện không mở được.',
    }
    message = labels[error.code || ''] || message
  }
  return <div role="alert" className="chat-notice">{message} {unauthorized
    ? <button className="button compact" onClick={openAuth}>Mở Operator Auth</button>
    : retry && <button className="button compact" onClick={retry}>Thử lại</button>}</div>
}

export function ChatPage() {
  const { sid } = useParams()
  const status = useChatStatus()
  const { token, openAuth } = useAccess()
  if (!status.data || !token) return <Panel title="Hội thoại">
    <ChatErrorNotice error={status.error} retry={() => void status.refetch()} />
    {status.isPending ? 'Đang kiểm tra…' : status.data === false ? 'Chat chưa bật trong workspace này.'
      : status.data && <button className="button primary" onClick={openAuth}>Mở Operator Auth</button>}
    <p><Link to="/runs">Về danh sách run</Link></p>
  </Panel>
  return <ChatWorkspace sid={sid} />
}

function ChatWorkspace({ sid }: { sid?: string }) {
  const { token, client } = useAccess()
  const navigate = useNavigate()
  const list = useSessions()
  const [expanded, setExpanded] = useState(!sid)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<unknown>()
  const [language, setLanguage] = useState('vi')
  const mounted = useRef(true)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])
  async function manage(action: 'new' | 'rename' | 'delete', s?: Session) {
    let title: string | null = null
    if (action === 'rename') {
      title = window.prompt('Tên hội thoại (1–100 ký tự)', s?.title)?.trim() || null
      if (!title) return
      if (title.length > 100) { setError(new Error('Tên dài tối đa 100 ký tự.')); return }
    }
    if (action === 'delete' && !window.confirm('Xóa hội thoại này cùng toàn bộ lịch sử?')) return
    setBusy(true); setError(null)
    const location = window.location.pathname
    const current = () => mounted.current && getOperatorToken() === token && window.location.pathname === location
    try {
      if (action === 'new') {
        const session = await chat<Session>(token, 'sessions', 'POST', { scope: { kind: 'help' }, language })
        if (current()) { setExpanded(false); navigate('/chat/' + session.id) }
      } else if (s) {
        await chat(token, 'sessions/' + s.id, action === 'delete' ? 'DELETE' : 'PUT', title ? { title } : undefined)
        if (action === 'delete') {
          sessionStorage.removeItem('aegis-chat-view:' + s.id)
          if (s.id === sid && current()) navigate('/chat', { replace: true })
        } else await client.invalidateQueries({ queryKey: ['history', s.id] })
      }
    } catch (e) { setError(e) }
    finally { await list.refetch(); setBusy(false) }
  }
  const sessions = [...new Map(list.data?.pages.flatMap(p => p.items).map(s => [s.id, s])).values()]
  return <div className="stack">
    <div className="button-row"><button className="button compact" aria-expanded={expanded} aria-controls="chat-list"
      onClick={() => setExpanded(!expanded)}>{expanded ? 'Thu gọn danh sách phiên' : 'Danh sách phiên'}</button></div>
    <div className={'chat-layout' + (expanded ? ' expanded' : '')}>
      {expanded && <aside id="chat-list" className="panel chat-list" aria-label="Danh sách phiên">
        <h2>Hội thoại</h2>
        <label>Ngôn ngữ phiên trợ giúp<select value={language} onChange={e => setLanguage(e.target.value)}>
          <option value="vi">Tiếng Việt</option><option value="en">English</option></select></label>
        <button className="button primary" disabled={busy || list.isFetching || !!list.error} onClick={() => void manage('new')}>Tạo phiên trợ giúp</button>
        <ChatErrorNotice error={error || list.error} retry={() => void list.refetch()} />
        {sessions.map(s => <article key={s.id}><Link to={'/chat/' + s.id} aria-current={s.id === sid ? 'page' : undefined}
          onClick={() => setExpanded(false)}>{s.title}</Link>
          <small>{s.source?.label || 'Trợ giúp'} · {new Date(s.updated_at).toLocaleString()}</small>
          <div className="button-row"><button className="button compact" disabled={busy} onClick={() => void manage('rename', s)}>Đổi tên</button>
            <button className="button compact" disabled={busy} onClick={() => void manage('delete', s)}>Xóa</button></div></article>)}
        {list.hasNextPage && <button className="button" onClick={() => void list.fetchNextPage()}>Thêm phiên</button>}
      </aside>}
      {sid ? <Conversation key={sid} sid={sid} /> : <Panel title="Chọn hội thoại"><Link to="/runs">Chọn một run đã kết thúc</Link></Panel>}
    </div>
  </div>
}
