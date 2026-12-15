import { Activity, MessageSquarePlus, PanelLeft, Shield } from 'lucide-react'
import type { Language } from '../types/chat'
import { ChatErrorBanner } from './ChatErrorBanner'
import styles from '../styles/chatbot.module.css'

const SUGGESTED_PROMPTS = [
  'Tóm tắt lịch sử run',
  'Giải thích kết quả Judge và verifier',
  'So sánh các lượt tương tác',
  'Giải thích lý do run kết thúc',
]

type EmptyAssistantStateProps = {
  language: Language
  busy: boolean
  error: unknown
  sidebarOpen: boolean
  onToggleSidebar: () => void
  onChangeLanguage: (lang: Language) => void
  onCreateHelp: () => void
  onOpenRunPicker: (initialPrompt?: string) => void
}

export function EmptyAssistantState({
  language,
  busy,
  error,
  sidebarOpen,
  onToggleSidebar,
  onChangeLanguage,
  onCreateHelp,
  onOpenRunPicker,
}: EmptyAssistantStateProps) {
  return (
    <div className={styles.mainColumn}>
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
              <h1 className={styles.headerTitle}>AEGIS Research Assistant</h1>
              <span className={styles.badge + ' ' + styles.badgeAccent}>Research Workspace</span>
            </div>
          </div>
        </div>

        <div className={styles.headerRight}>
          <label className={styles.langRow}>
            <span>Ngôn ngữ</span>
            <select
              className={styles.langSelect}
              aria-label="Ngôn ngữ phiên mới"
              value={language}
              onChange={e => onChangeLanguage(e.target.value as Language)}
            >
              <option value="vi">Tiếng Việt</option>
              <option value="en">English</option>
            </select>
          </label>
        </div>
      </header>

      <div className={styles.emptyWrap}>
        <div className={styles.emptyCard}>
          <div className={styles.emptyBrand} aria-hidden="true">
            <Shield size={24} />
          </div>

          <h2 className={styles.emptyTitle}>AEGIS Research Assistant</h2>
          <p className={styles.emptyDesc}>
            Trợ lý nghiên cứu đọc dữ liệu run đã kết thúc theo quyền chỉ đọc, đối chiếu Judge,
            verifier, adjudication, timeline và mở trích đoạn bằng chứng được kiểm chứng nguồn.
          </p>

          {error != null && (
            <div style={{ width: '100%' }}>
              <ChatErrorBanner error={error} />
            </div>
          )}

          <div className={styles.emptyActionsGrid}>
            <button
              type="button"
              className={styles.actionCard}
              disabled={busy}
              onClick={onCreateHelp}
            >
              <span className={styles.actionCardTitle}>
                <MessageSquarePlus size={18} aria-hidden="true" />
                <span>Tạo hội thoại trợ giúp</span>
              </span>
              <span className={styles.actionCardDesc}>
                Hỏi về cách vận hành AEGIS Workbench, chỉ số coverage, accounting hoặc trao đổi tự do theo cấu hình.
              </span>
            </button>

            <button
              type="button"
              className={styles.actionCard}
              disabled={busy}
              onClick={() => onOpenRunPicker()}
            >
              <span className={styles.actionCardTitle}>
                <Activity size={18} aria-hidden="true" />
                <span>Phân tích một run đã hoàn thành</span>
              </span>
              <span className={styles.actionCardDesc}>
                Ghim một run đã kết thúc để tra cứu transcript, lý do dừng, Judge/verifier và trích đoạn có citation.
              </span>
            </button>
          </div>

          <div className={styles.promptChips} aria-label="Câu hỏi gợi ý">
            {SUGGESTED_PROMPTS.map(prompt => (
              <button
                key={prompt}
                type="button"
                className={styles.promptChip}
                disabled={busy}
                onClick={() => onOpenRunPicker(prompt)}
              >
                {prompt}
              </button>
            ))}
          </div>
        </div>
      </div>
    </div>
  )
}
