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
    return { hasError: true, message: error.message || 'Chatbot display error.' }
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
          <strong>Chatbot encountered a rendering error.</strong> Other AEGIS Workbench features remain unaffected.
          {this.state.message && <div style={{ marginTop: 4 }}>{this.state.message}</div>}
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          <button type="button" className={styles.retryBtn} onClick={this.reset}>
            Retry
          </button>
          {!this.props.compact && (
            <Link to="/runs" className={styles.retryBtn}>
              Back to Runs
            </Link>
          )}
        </div>
      </div>
    )
  }
}
