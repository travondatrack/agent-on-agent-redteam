import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import {
  Activity,
  MessageSquarePlus,
  MoreHorizontal,
  PanelLeftClose,
  Pencil,
  Search,
  Sparkles,
  Trash2,
} from 'lucide-react'
import type { Session } from '../types/chat'
import { formatSessionTimestamp, groupSessionsByTime } from '../utils/format'
import { ChatErrorBanner } from './ChatErrorBanner'
import styles from '../styles/chatbot.module.css'

type ChatSidebarProps = {
  sessions: Session[]
  activeSid?: string
  busy: boolean
  isFetching: boolean
  listError: unknown
  actionError: unknown
  hasNextPage: boolean
  onRetryList: () => void
  onFetchNextPage: () => void
  onNewHelp: () => void
  onOpenRunPicker: () => void
  onRename: (session: Session) => void
  onDelete: (session: Session) => void
  onSelectSession?: () => void
  onCollapse: () => void
}

export function ChatSidebar({
  sessions,
  activeSid,
  busy,
  isFetching,
  listError,
  actionError,
  hasNextPage,
  onRetryList,
  onFetchNextPage,
  onNewHelp,
  onOpenRunPicker,
  onRename,
  onDelete,
  onSelectSession,
  onCollapse,
}: ChatSidebarProps) {
  const [query, setQuery] = useState('')
  const [openMenuId, setOpenMenuId] = useState<string | null>(null)
  const sidebarRef = useRef<HTMLElement>(null)

  useEffect(() => {
    if (!openMenuId) return
    const handlePointerDown = (event: MouseEvent) => {
      if (!sidebarRef.current?.contains(event.target as Node)) {
        setOpenMenuId(null)
      }
    }
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpenMenuId(null)
    }
    window.addEventListener('mousedown', handlePointerDown)
    window.addEventListener('keydown', handleKey)
    return () => {
      window.removeEventListener('mousedown', handlePointerDown)
      window.removeEventListener('keydown', handleKey)
    }
  }, [openMenuId])

  const normalizedQuery = query.trim().toLowerCase()
  const filtered = normalizedQuery
    ? sessions.filter(
        s =>
          s.title.toLowerCase().includes(normalizedQuery) ||
          (s.source?.label.toLowerCase().includes(normalizedQuery) ?? false) ||
          (s.source?.run_id.toLowerCase().includes(normalizedQuery) ?? false),
      )
    : sessions

  const groups = groupSessionsByTime(filtered)

  return (
    <aside
      id="chatbot-sidebar"
      ref={sidebarRef}
      className={styles.historySidebar}
      aria-label="Conversation history"
    >
      <div className={styles.sidebarTop}>
        <div className={styles.sidebarActions}>
          <button
            type="button"
            className={styles.newChatBtn}
            disabled={busy || isFetching}
            onClick={onNewHelp}
          >
            <MessageSquarePlus size={16} aria-hidden="true" />
            <span>New Help Chat</span>
          </button>
          <button
            type="button"
            className={styles.newRunBtn}
            disabled={busy}
            onClick={onOpenRunPicker}
            title="Select Run, Campaign, or Compare"
            aria-label="Select Run, Campaign, or Compare"
          >
            <Activity size={16} aria-hidden="true" />
          </button>
          <button
            type="button"
            className={styles.iconBtn}
            onClick={onCollapse}
            title="Collapse sidebar"
            aria-label="Collapse sidebar"
          >
            <PanelLeftClose size={17} aria-hidden="true" />
          </button>
        </div>

        <div className={styles.searchWrap}>
          <Search size={14} className={styles.searchIcon} aria-hidden="true" />
          <input
            type="search"
            className={styles.searchInput}
            placeholder="Search conversations…"
            aria-label="Search conversations"
            value={query}
            onChange={e => setQuery(e.target.value)}
          />
        </div>

        {(listError != null || actionError != null) && (
          <ChatErrorBanner error={actionError || listError} retry={onRetryList} />
        )}
      </div>

      <div className={styles.sessionList}>
        {groups.length === 0 && !isFetching && (
          <p className={styles.sessionSub} style={{ padding: '12px 8px', textAlign: 'center' }}>
            {normalizedQuery ? 'No matching conversations found.' : 'No conversations yet.'}
          </p>
        )}

        {groups.map(group => (
          <div key={group.key}>
            <div className={styles.groupLabel}>{group.label}</div>
            <div className={styles.groupList}>
              {group.items.map(session => {
                const isActive = session.id === activeSid
                const menuOpen = openMenuId === session.id
                return (
                  <div
                    key={session.id}
                    className={
                      styles.sessionRow + (isActive ? ' ' + styles.sessionRowActive : '')
                    }
                  >
                    <Link
                      to={'/chat/' + session.id}
                      className={styles.sessionLink}
                      aria-current={isActive ? 'page' : undefined}
                      onClick={() => {
                        setOpenMenuId(null)
                        onSelectSession?.()
                      }}
                      title={session.title}
                    >
                      {session.source ? (
                        <Activity size={15} className={styles.sessionIcon} aria-hidden="true" />
                      ) : (
                        <Sparkles size={15} className={styles.sessionIcon} aria-hidden="true" />
                      )}
                      <span className={styles.sessionMeta}>
                        <span className={styles.sessionTitle}>{session.title}</span>
                        <span className={styles.sessionSub}>
                          {session.source
                            ? `Run ${session.source.run_id.slice(0, 8)}`
                            : 'Help'}{' '}
                          · {formatSessionTimestamp(session.updated_at)}
                        </span>
                      </span>
                    </Link>

                    <button
                      type="button"
                      className={styles.menuTrigger}
                      aria-label={`Options for ${session.title}`}
                      aria-haspopup="menu"
                      aria-expanded={menuOpen}
                      disabled={busy}
                      onClick={e => {
                        e.preventDefault()
                        e.stopPropagation()
                        setOpenMenuId(menuOpen ? null : session.id)
                      }}
                    >
                      <MoreHorizontal size={15} aria-hidden="true" />
                    </button>

                    {menuOpen && (
                      <div className={styles.contextMenu} role="menu">
                        <button
                          type="button"
                          role="menuitem"
                          className={styles.contextMenuItem}
                          onClick={() => {
                            setOpenMenuId(null)
                            onRename(session)
                          }}
                        >
                          <Pencil size={13} aria-hidden="true" />
                          <span>Rename</span>
                        </button>
                        <button
                          type="button"
                          role="menuitem"
                          className={styles.contextMenuItem + ' ' + styles.contextMenuDanger}
                          onClick={() => {
                            setOpenMenuId(null)
                            onDelete(session)
                          }}
                        >
                          <Trash2 size={13} aria-hidden="true" />
                          <span>Delete</span>
                        </button>
                      </div>
                    )}
                  </div>
                )
              })}
            </div>
          </div>
        ))}

        {hasNextPage && (
          <button
            type="button"
            className={styles.loadMoreSessionsBtn}
            disabled={isFetching}
            onClick={onFetchNextPage}
          >
            {isFetching ? 'Loading…' : 'Load more sessions'}
          </button>
        )}
      </div>
    </aside>
  )
}
