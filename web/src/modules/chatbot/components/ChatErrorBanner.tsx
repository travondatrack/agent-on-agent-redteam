import { useEffect, useRef } from 'react'
import { useAccess } from '../state/ChatContext'
import { formatChatError } from '../utils/format'
import styles from '../styles/chatbot.module.css'

export function ChatErrorBanner({
  error,
  retry,
}: {
  error: unknown
  retry?: () => void
}) {
  const { openAuth } = useAccess()
  const { message, unauthorized } = formatChatError(error)
  const openRef = useRef(openAuth)
  openRef.current = openAuth

  useEffect(() => {
    if (unauthorized) openRef.current()
  }, [unauthorized])

  if (!error) return null

  return (
    <div role="alert" className={styles.errorBanner}>
      <span>{message}</span>
      {unauthorized ? (
        <button type="button" className={styles.retryBtn} onClick={openAuth}>
          Open Operator Auth
        </button>
      ) : (
        retry && (
          <button type="button" className={styles.retryBtn} onClick={retry}>
            Retry
          </button>
        )
      )}
    </div>
  )
}
