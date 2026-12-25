export type SourceKind = 'web_sqlite' | 'cli_snapshot' | 'archive' | 'campaign' | 'compare'
export type Language = 'vi' | 'en'

export type Source = {
  kind: SourceKind
  label: string
  run_key: string
  run_id: string
  is_live?: boolean
  snapshot_turns?: number | null
  campaign_id?: string | null
  run_keys?: string[]
}

export type Session = {
  id: string
  scope?:
    | { kind: 'help' }
    | { kind: 'run'; run_key: string; is_live?: boolean; snapshot_turns?: number | null }
    | { kind: 'campaign'; campaign_id: string; label?: string | null }
    | { kind: 'compare'; run_keys: string[] }
  title: string
  created_at?: string
  updated_at: string
  source: Source | null
  source_pin: string | null
  language: Language
}

export type Citation = {
  id: string
  kind: 'runs' | 'campaigns' | 'evidence' | 'coverage' | 'analytics' | 'help' | 'excerpt' | string
  label: string
  source?: Source | null
  turn_index: number | null
  href?: string
}

export type ReportParagraph = {
  text: string
  sources: string[]
  role?: 'claim' | 'judge' | 'verifier' | 'change' | string
  author?: 'local' | 'deepseek'
}

export type ExecutionMeta = {
  provider?: string | null
  model?: string | null
  provider_called: boolean
  processing_mode:
    | 'local'
    | 'deepseek_synthesis'
    | 'mixed'
    | 'local_fallback'
    | 'provider_error'
    | string
  call_count?: number
  operations?: string[]
  fallback_reason?: string | null
  error_summary?: string | null
  finish_reason?: string | null
  truncated?: boolean
}

export type Answer = {
  engine?: 'deepseek' | 'local' | 'fallback' | null
  execution?: ExecutionMeta | null
  status: 'answered' | 'clarification_required' | 'insufficient_data' | string
  text: string
  intent?: string | null
  citations: Citation[]
  timeline_changes: { before: string; after: string }[]
  presentation?: 'prose' | 'comparison' | 'timeline' | 'sources' | null
  subject?: string | null
  paragraphs?: ReportParagraph[]
}

export type Exchange = {
  seq: number
  request_id: string
  created_at?: string
  user_text: string
  source?: Source | null
  answer: Answer
}

export type Excerpt = {
  id: string
  kind: 'message' | 'event' | 'record' | string
  sequence: number
  text: string
  turn_index: number | null
  redacted?: boolean
  truncated?: boolean
}

export type Payload = {
  request_id: string
  text: string
  intent_hint?: string
}

export type HistoryPage = {
  items: Exchange[]
  session: Session
  next_before_seq: number | null
}

export type SessionsPage = {
  items: Session[]
  next_cursor: string | null
}

export type Capabilities = {
  provider: boolean
  reports: boolean
  active_provider?: string | null
  active_model?: string | null
  provider_ready?: boolean
}

export type RunBinding = {
  key: string
  id: string
  pin: string
}

export type ConversationViewState = {
  draft: string
  pending?: Payload
  scroll?: number
  anchor?: { seq: number; offset: number }
}

export type EvidencePanelState = {
  citation: Citation
  seq: number
  choices?: Citation[]
}
