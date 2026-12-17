import { useEffect, useRef, useState } from 'react'
import { ExternalLink, Info, MoreVertical, PanelLeft, Pencil, Trash2 } from 'lucide-react'
import type { Capabilities, Session } from '../types/chat'
import styles from '../styles/chatbot.module.css'

type ChatHeaderProps = {
  session?: Session
  runTitle?: string | null
  capabilities?: Capabilities
  canOpenRunPage: boolean
  sidebarOpen: boolean
  onToggleSidebar: () => void
  onOpenRunPage?: () => void
  onRenameSession?: () => void
  onDeleteSession?: () => void
}

export function ChatHeader({
  session,
  runTitle,
  capabilities,
  canOpenRunPage,
  sidebarOpen,
  onToggleSidebar,
  onOpenRunPage,
  onRenameSession,
  onDeleteSession,
}: ChatHeaderProps) {
  const [infoOpen, setInfoOpen] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  const rightRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!infoOpen && !menuOpen) return
    const handleClick = (event: MouseEvent) => {
      if (!rightRef.current?.contains(event.target as Node)) {
        setInfoOpen(false)
        setMenuOpen(false)
      }
    }
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setInfoOpen(false)
        setMenuOpen(false)
      }
    }
    window.addEventListener('mousedown', handleClick)
    window.addEventListener('keydown', handleKey)
    return () => {
      window.removeEventListener('mousedown', handleClick)
      window.removeEventListener('keydown', handleKey)
    }
  }, [infoOpen, menuOpen])

  const modeLabel = session
    ? session.source
      ? session.source.kind === 'campaign'
        ? 'Campaign Mode'
        : session.source.kind === 'compare'
          ? `Compare (${session.source.run_keys?.length ?? 2} Runs)`
          : session.source.is_live
            ? 'Live Run'
            : 'Run Analysis Mode'
      : 'Help Mode'
    : 'AEGIS Research Assistant'

  const activeProvName = capabilities?.active_provider === 'ollama' ? 'Ollama' : 'DeepSeek'
  const activeModelSuffix = capabilities?.active_model ? ` (${capabilities.active_model})` : ''
  const providerLabel = capabilities
    ? capabilities.reports
      ? `${activeProvName}${activeModelSuffix} · Analysis`
      : capabilities.provider
        ? `${activeProvName}${activeModelSuffix} · Routing`
        : 'Local Mode'
    : 'Local Mode'

  const displayTitle = session ? runTitle || session.title : 'AEGIS Research Assistant'

  return (
    <header className={styles.chatHeader}>
      <div className={styles.headerLeft}>
        {!sidebarOpen && (
          <button
            type="button"
            className={styles.iconBtn}
            aria-label="Open conversation list"
            aria-controls="chatbot-sidebar"
            aria-expanded={false}
            onClick={onToggleSidebar}
          >
            <PanelLeft size={18} aria-hidden="true" />
          </button>
        )}

        <div className={styles.headerTitleBlock}>
          <div className={styles.headerTitleRow}>
            <h1 className={styles.headerTitle} title={displayTitle}>
              {displayTitle}
            </h1>
            <span className={styles.badge + ' ' + styles.badgeAccent}>{modeLabel}</span>
            {session?.source?.is_live && (
              <span className={styles.badge} style={{ background: 'rgba(234, 179, 8, 0.18)', color: 'var(--warn, #b45309)' }}>
                Live Snapshot
              </span>
            )}
          </div>

          <div className={styles.headerSubtitle}>
            {session?.source && (
              <span>
                {session.source.kind === 'campaign'
                  ? `Campaign: ${session.source.label}`
                  : session.source.kind === 'compare'
                    ? `Comparing: ${session.source.run_keys?.length ?? 0} runs`
                    : (
                      <>
                        Run: <code>{session.source.run_id.slice(0, 8)}</code> · {session.source.label}
                      </>
                    )}
              </span>
            )}
            <span>{providerLabel}</span>
          </div>
        </div>
      </div>

      <div className={styles.headerRight} ref={rightRef}>
        {canOpenRunPage && onOpenRunPage && (
          <button type="button" className={styles.headerLinkBtn} onClick={onOpenRunPage}>
            <ExternalLink size={13} aria-hidden="true" />
            <span>Run details</span>
          </button>
        )}

        {session && (
          <>
            <button
              type="button"
              className={styles.iconBtn + (infoOpen ? ' ' + styles.iconBtnActive : '')}
              aria-label="Session technical info"
              aria-expanded={infoOpen}
              onClick={() => {
                setMenuOpen(false)
                setInfoOpen(!infoOpen)
              }}
              title="Source & provider details"
            >
              <Info size={16} aria-hidden="true" />
            </button>

            <button
              type="button"
              className={styles.iconBtn}
              aria-label="Session actions"
              aria-haspopup="menu"
              aria-expanded={menuOpen}
              onClick={() => {
                setInfoOpen(false)
                setMenuOpen(!menuOpen)
              }}
            >
              <MoreVertical size={16} aria-hidden="true" />
            </button>
          </>
        )}

        {infoOpen && session && (
          <div className={styles.popoverPanel} role="dialog" aria-label="Session info">
            <h3>Session &amp; Source Info</h3>
            <dl className={styles.popoverDl}>
              <div>
                <dt>Session ID</dt>
                <dd>
                  <code>{session.id}</code>
                </dd>
              </div>
              <div>
                <dt>Language</dt>
                <dd>{session.language === 'vi' ? 'Vietnamese' : 'English'}</dd>
              </div>
              <div>
                <dt>Provider</dt>
                <dd>
                  {providerLabel}
                  {capabilities?.provider &&
                    (capabilities.reports
                      ? ' — Questions, public history, and sanitized excerpts may be sent to the provider.'
                      : ' — Only unclassified questions may be sent to the provider.')}
                </dd>
              </div>
              {session.source && (
                <>
                  <div>
                    <dt>Database source</dt>
                    <dd>
                      {session.source.label} ({session.source.kind})
                    </dd>
                  </div>
                  <div>
                    <dt>Run ID</dt>
                    <dd>
                      <code>{session.source.run_id}</code>
                    </dd>
                  </div>
                  {session.source_pin && (
                    <div>
                      <dt>Source Pin Fingerprint</dt>
                      <dd>
                        <code>{session.source_pin}</code>
                      </dd>
                    </div>
                  )}
                </>
              )}
            </dl>
          </div>
        )}

        {menuOpen && session && (
          <div className={styles.contextMenu} role="menu">
            {onRenameSession && (
              <button
                type="button"
                role="menuitem"
                className={styles.contextMenuItem}
                onClick={() => {
                  setMenuOpen(false)
                  onRenameSession()
                }}
              >
                <Pencil size={13} aria-hidden="true" />
                <span>Rename session</span>
              </button>
            )}
            {onDeleteSession && (
              <button
                type="button"
                role="menuitem"
                className={styles.contextMenuItem + ' ' + styles.contextMenuDanger}
                onClick={() => {
                  setMenuOpen(false)
                  onDeleteSession()
                }}
              >
                <Trash2 size={13} aria-hidden="true" />
                <span>Delete session</span>
              </button>
            )}
          </div>
        )}
      </div>
    </header>
  )
}
