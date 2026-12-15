import { lazy, Suspense } from 'react'
import type { RunDetail } from './api'
import { ChatbotErrorBoundary } from './modules/chatbot'

const LazyRunChatWidget = lazy(() => import('./modules/chatbot/pages/RunChatWidget'))

export function RunChat({ detail }: { detail: RunDetail }) {
  return (
    <ChatbotErrorBoundary compact fallback={null}>
      <Suspense fallback={null}>
        <LazyRunChatWidget detail={detail} />
      </Suspense>
    </ChatbotErrorBoundary>
  )
}
