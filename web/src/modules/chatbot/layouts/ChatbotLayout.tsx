import type { ReactNode } from 'react'
import styles from '../styles/chatbot.module.css'

type ChatbotLayoutProps = {
  sidebarOpen: boolean
  onDismissSidebar: () => void
  sidebar: ReactNode
  children: ReactNode
}

export function ChatbotLayout({
  sidebarOpen,
  onDismissSidebar,
  sidebar,
  children,
}: ChatbotLayoutProps) {
  return (
    <div className={styles.workspaceShell}>
      {sidebarOpen && sidebar}
      {sidebarOpen && (
        <button
          type="button"
          className={styles.drawerScrim}
          aria-label="Close conversation sidebar"
          tabIndex={-1}
          onClick={onDismissSidebar}
        />
      )}
      {children}
    </div>
  )
}
