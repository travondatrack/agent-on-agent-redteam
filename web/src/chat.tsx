import { lazy, Suspense } from 'react'
import { ChatErrorBanner, ChatbotErrorBoundary } from './modules/chatbot'
import './chat.css'

const LazyChatbotWorkspacePage = lazy(() => import('./modules/chatbot/pages/ChatbotWorkspacePage'))

export function ChatErrorNotice({ error, retry }: { error: unknown; retry?: () => void }) {
  return <ChatErrorBanner error={error} retry={retry} />
}

export function ChatPage() {
  return (
    <ChatbotErrorBoundary>
      <Suspense fallback={<div className="panel padded">Đang tải AEGIS Research Assistant…</div>}>
        <LazyChatbotWorkspacePage />
      </Suspense>
    </ChatbotErrorBoundary>
  )
}
