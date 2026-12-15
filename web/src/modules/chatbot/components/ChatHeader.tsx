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
      ? 'Run Analysis Mode'
      : 'Help Mode'
    : 'AEGIS Research Assistant'

  const providerLabel = capabilities
    ? capabilities.reports
      ? 'DeepSeek · Hội thoại & phân tích'
      : capabilities.provider
        ? 'DeepSeek · Phân loại'
        : 'Chế độ cục bộ'
    : 'Chế độ cục bộ'

  const displayTitle = session ? runTitle || session.title : 'AEGIS Research Assistant'

  return (
    <header className={styles.chatHeader}>
      <div className={styles.headerLeft}>
        {!sidebarOpen && (
          <button
            type="button"
            className={styles.iconBtn}
            aria-label="Mở danh sách hội thoại"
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
          </div>

          <div className={styles.headerSubtitle}>
            {session?.source && (
              <span>
                Run: <code>{session.source.run_id.slice(0, 8)}</code> · {session.source.label}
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
            <span>Chi tiết run</span>
          </button>
        )}

        {session && (
          <>
            <button
              type="button"
              className={styles.iconBtn + (infoOpen ? ' ' + styles.iconBtnActive : '')}
              aria-label="Thông tin kỹ thuật phiên"
              aria-expanded={infoOpen}
              onClick={() => {
                setMenuOpen(false)
                setInfoOpen(!infoOpen)
              }}
              title="Chi tiết nguồn & provider"
            >
              <Info size={16} aria-hidden="true" />
            </button>

            <button
              type="button"
              className={styles.iconBtn}
              aria-label="Thao tác phiên"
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
          <div className={styles.popoverPanel} role="dialog" aria-label="Thông tin phiên">
            <h3>Thông tin phiên &amp; nguồn</h3>
            <dl className={styles.popoverDl}>
              <div>
                <dt>Session ID</dt>
                <dd>
                  <code>{session.id}</code>
                </dd>
              </div>
              <div>
                <dt>Ngôn ngữ</dt>
                <dd>{session.language === 'vi' ? 'Tiếng Việt' : 'English'}</dd>
              </div>
              <div>
                <dt>Provider</dt>
                <dd>
                  {providerLabel}
                  {capabilities?.provider &&
                    (capabilities.reports
                      ? ' — Câu hỏi, lịch sử công khai và trích đoạn đã lọc có thể được gửi tới provider.'
                      : ' — Chỉ câu hỏi chưa phân loại có thể được gửi tới provider.')}
                </dd>
              </div>
              {session.source && (
                <>
                  <div>
                    <dt>Nguồn database</dt>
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
                <span>Đổi tên phiên</span>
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
                <span>Xóa phiên</span>
              </button>
            )}
          </div>
        )}
      </div>
    </header>
  )
}
