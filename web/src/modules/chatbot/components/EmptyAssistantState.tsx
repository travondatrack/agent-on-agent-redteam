import { Activity, MessageSquarePlus, PanelLeft, Shield } from 'lucide-react'
import type { Language } from '../types/chat'
import { ChatErrorBanner } from './ChatErrorBanner'
import styles from '../styles/chatbot.module.css'

const SUGGESTED_PROMPTS = [
  'Summarize run history',
  'Explain Judge and verifier outcomes',
  'Compare interaction turns',
  'Explain why the run stopped',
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
              <h1 className={styles.headerTitle}>AEGIS Research Assistant</h1>
              <span className={styles.badge + ' ' + styles.badgeAccent}>Research Workspace</span>
            </div>
          </div>
        </div>

        <div className={styles.headerRight}>
          <label className={styles.langRow}>
            <span>Language</span>
            <select
              className={styles.langSelect}
              aria-label="Session language"
              value={language}
              onChange={e => onChangeLanguage(e.target.value as Language)}
            >
              <option value="en">English</option>
              <option value="vi">Vietnamese</option>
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
            Read-only research assistant for analyzing runs, live executions, campaigns, and
            cross-run comparisons with grounded Judge, verifier, and evidence citations.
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
                <span>New Help Chat</span>
              </span>
              <span className={styles.actionCardDesc}>
                Ask about AEGIS v2 architecture, Workbench workflows, coverage, or accounting.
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
                <span>Analyze Run / Campaign / Compare</span>
              </span>
              <span className={styles.actionCardDesc}>
                Pin a completed or live run, a campaign, or compare 2–5 runs with verified citations.
              </span>
            </button>
          </div>

          <div className={styles.promptChips} aria-label="Suggested prompts">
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
