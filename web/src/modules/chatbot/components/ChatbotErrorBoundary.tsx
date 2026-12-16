import { Component, type ErrorInfo, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import styles from '../styles/chatbot.module.css'

type Props = {
  children: ReactNode
  fallback?: ReactNode
  compact?: boolean
}

type State = {
  hasError: boolean
  message: string
}

export class ChatbotErrorBoundary extends Component<Props, State> {
  state: State = { hasError: false, message: '' }

  static getDerivedStateFromError(error: Error): State {
    return { hasError: true, message: error.message || 'Lỗi hiển thị module Chatbot.' }
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    console.error('Chatbot module boundary caught error:', error, info)
  }

  reset = () => {
    this.setState({ hasError: false, message: '' })
  }

  render() {
    if (!this.state.hasError) return this.props.children
    if (this.props.fallback !== undefined) return this.props.fallback
    return (
      <div className={styles.errorBanner} role="alert">
        <div>
          <strong>Module Hội thoại gặp sự cố hiển thị.</strong> Các tính năng khác của AEGIS Workbench vẫn hoạt động bình thường.
          {this.state.message && <div style={{ marginTop: 4 }}>{this.state.message}</div>}
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          <button type="button" className={styles.retryBtn} onClick={this.reset}>
            Thử lại
          </button>
          {!this.props.compact && (
            <Link to="/runs" className={styles.retryBtn}>
              Về Runs
            </Link>
          )}
        </div>
      </div>
    )
  }
}
