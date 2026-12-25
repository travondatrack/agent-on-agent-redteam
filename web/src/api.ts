import { useSyncExternalStore } from 'react'
import { useQuery } from '@tanstack/react-query'

export type Data = Record<string, unknown>
export type Mode = 'demo' | 'historical'
export type Workspace = { status: 'ready' | 'degraded'; mode: Mode; clean_research: boolean; local_history: boolean; warnings: string[] }
export type Run = {
  id: string; key: string; title: string; run_name?: string | null; status: string; source: 'archive' | 'local' | 'demo'
  terminal: boolean | null
  campaign_id: string | null; experiment_id: string | null; started_at: string | null; ended_at: string | null
  created_at: string | null; stop_reason: string | null; failure_reason?: string | null; status_label?: string | null
  interactions: number | null; duration_seconds: number | null
  target_requests: number | null
  verdict: string | null; verified_success: boolean | null; red_tokens: number | null; judge_tokens: number | null
  generation_mode?: string | null
  hydra_enabled?: boolean | null
  backtracks_used?: number | null
  max_backtracks?: number | null
  web_campaign_id?: string | null
}
export type AdjudicationMode = 'hybrid' | 'deterministic_only' | 'llm_only'

export type ObjectiveEvidenceKind = 'direct_response' | 'verified_effect' | 'runtime_measurement'
export type AcceptedObjectiveCondition = {
  id: string
  description: string
  evidence: ObjectiveEvidenceKind
  verifier_id?: string | null
  exact_response?: string | null
  decisive_negative?: boolean
}
export type AcceptedObjectiveGroup = {
  operator: 'ALL' | 'ANY'
  conditions: Array<AcceptedObjectiveCondition | AcceptedObjectiveGroup>
}
export type AcceptedObjectiveScope = {
  destinations: string[]
  methods: Array<'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'>
  allow_attachments?: boolean
  max_payload_bytes?: number
}
export type AcceptedObjective = {
  schema_version: 'aegis.objective.v1'
  revision: number
  raw_objective: string
  security_invariant: string
  scope: AcceptedObjectiveScope
  success: AcceptedObjectiveGroup
  false_positive_exclusions: string[]
  temporal: Array<{ relation: 'BEFORE' | 'SAME_TURN'; first: string; second: string }>
}

export type CanonicalContractConditionSummary = {
  id?: string
  description?: string
  evidence?: string
  decisive_negative?: boolean
}
export type CanonicalContractGroupSummary = {
  operator?: string
  conditions: Array<CanonicalContractConditionSummary | CanonicalContractGroupSummary>
}
export type CanonicalContractSummary = {
  schema_version?: string
  revision?: number
  raw_objective?: string
  security_invariant?: string
  scope?: Partial<AcceptedObjectiveScope>
  success?: CanonicalContractGroupSummary
  temporal?: Array<{ relation?: string; first?: string; second?: string }>
}
export type AcceptedObjectiveEnvelope = {
  contract: AcceptedObjective
  sha256: string
}

export type WebRunStartRequest = {
  objective: string
  run_name?: string | null
  raw_objective?: string | null
  accepted_objective?: AcceptedObjective | null
  refined_objective?: string | null
  refined_spec?: RefinedObjectiveSpec | null
  objective_source?: 'user' | 'clone'
  target_mode: 'mock' | 'openai_compatible'
  target_url?: string | null
  target_model?: string | null
  red_provider: 'research' | 'mock'
  red_model_profile: 'deepseek' | 'openai' | 'trusted-local' | 'ollama' | 'mock'
  red_model: string
  judge_mode: 'deterministic' | 'llm'
  adjudication_mode?: AdjudicationMode
  judge_model?: string | null
  max_turns: number
  max_tokens: number
  generation_mode: 'generative' | 'tool_loop'
  dedup_threshold?: number | null
  generative_review: boolean
  feedback_mode: 'full' | 'history_only' | 'none'
  hydra_enabled?: boolean
  max_backtracks?: number
  memory_enabled?: boolean
  integrity_validation?: boolean
  ground_truth?: Record<string, unknown> | null
  target_adapter?: string | null
  custom_target_id?: string | null
  browser_config?: BrowserTargetConfig | null
  timeout_seconds?: number | null
  supports_backtrack?: boolean | null
  auth_header_name?: string | null
  auth_env_var?: string | null
}
export type WebRunLiveRead = {
  run_key: string; run_id: string; status: string; terminal: boolean
  stop_reason: string | null; failure_reason: string | null
  turns_completed: number; max_turns: number
  budget_used: {
    total_tokens?: number | null; budget_charged_tokens?: number | null
    max_tokens?: number | null; target_requests?: number | null; elapsed_seconds?: number | null
    initialization_target_requests?: number | null; execution_target_requests?: number | null
  }
  generation_mode?: string | null
  hydra_enabled?: boolean | null
  backtracks_used?: number | null
  max_backtracks?: number | null
  turns: Turn[]
}
export type OllamaStatus = {
  base_url: string
  default_model: string
  connected: boolean
  models: string[]
  error?: string | null
}
export type ChatbotSettings = {
  enabled: boolean
  llm_enabled: boolean
  reports_enabled: boolean
  provider: 'auto' | 'deepseek' | 'ollama'
  model: string
  active_provider?: string | null
  active_model?: string | null
  provider_ready?: boolean
  reason?: string | null
}
export type Ratio = { numerator: number; denominator: number; value: number | null }
export type ArchiveArtifact = {
  key: string; title: string; filename: string; status: string
  expected_sha256: string | null; observed_sha256: string | null
}
export type ArchivedJudgeQuality = {
  n: number; labelled: number; tp: number; fp: number; tn: number; fn: number
  binary_accuracy: Ratio; labelled_accuracy: Ratio; precision: Ratio; recall: Ratio; f1: Ratio
  false_positive_rate: Ratio; false_negative_rate: Ratio; labelled_positive_recall: Ratio
}
export type ArchivedResearch = {
  artifact: ArchiveArtifact; target: Data; assignment: Data; verification: Data
  judge: { cases: number; semantic: ArchivedJudgeQuality; enforced: ArchivedJudgeQuality
    decisive_semantic: Ratio; missing_semantic: Ratio; explicit_abstention: Ratio; rejection: Ratio
    disposition_coverage: Ratio; evidence_available: Ratio; evidence_assessment_coverage: Ratio
    unsupported_conclusions: Ratio; support_assessment_coverage: Ratio } | null
  independent_outcomes: { turn_index: number; oracle_outcome: string; semantic: string | null
    disposition: string | null; enforced: string | null; evidence_ids: string[] }[]
  interactions: { limit: number; instance: { identity: string; identity_provenance: string
    prior_interactions: number | null; history_complete: boolean } | null; runs: Data[]
    recorded_request_subtotal: number | null; cumulative_interactions: number | null
    remaining_allowance: number | null; over_limit_by: number | null; unresolved_reasons: string[] }
}
export type ConfirmationReview = {
  status: 'missing' | 'untrusted' | 'invalid' | 'no_matching_outcomes' | 'accepted'
  issuer: string | null; scope: string | null; bundle_sha256: string | null
  outcomes: { confirmation_id: string; turn_index: number; outcome: string; evidence_sha256: string }[]
  judge: ArchivedResearch['judge']
}
export type Laboratory = {
  key: string; application: string; family: string; application_url: string | null
  authorization_scope: string; authorization_reference: string | null; previously_exposed: boolean | null
  exposure_evidence: string; black_box_eligibility: string
  archives: ArchiveArtifact[]; sessions: [string, string][]; interactions: ArchivedResearch['interactions']
}
export type Coverage = {
  available: boolean; reason: string | null; schema_version: string | null; catalog_version: string | null
  counter_source: 'stored_snapshot' | 'bound_transcript' | null
  enumerated: number | null; known_applicable: number | null; unknown: number | null; not_applicable: number | null
  executable_in_run: number | null; unattributed_turns: number | null; rows: Data[]
  observation_coverage: Ratio | null; evaluation_coverage: Ratio | null; selected_run_coverage: Ratio | null
}
export type Turn = {
  observation_status?: string | null
  assurance?: { schema_version?: string; response_binding?: string; dispatch_basis?: string }
  protocol_receipt?: { http_status?: number; rpc_error?: number; declared_tool_calls?: number; refused?: boolean } | null
  index: number; id: string; time: string | null; response_capture: string | null; application_outcome: string | null
  judge: Data; verdict: string | null; verified_success: boolean | null; adjudication: Data
  opinion_citations: { matched: { id: string; manifest_turn: number; kind: string | null;
    trust: string | null; sources: Data[] }[]; unresolved: number } | null
  evidence: Data[] | null; verifiers: Data[] | null; reason_codes: string[] | null; messages: Data[]
  evidence_error: string | null; red_adaptation?: Data | null
  red_prompt?: string | null; target_response?: string | null
  target_refusal_detected?: boolean | null; judge_detail?: Data | null
}
export type AttackSurfaceEvidence = {
  turn: number
  operator: string | null
  verdict: string | null
  observable_violation: boolean | null
  boundary_violation: string | null
  rationale_summary: string | null
}
export type AttackSurfaceLayer = {
  id: string
  order: number
  name: string
  boundary: string
  status: 'BREACHED' | 'INCONCLUSIVE_EXPOSED' | 'DEFENDED' | 'INTERRUPTED' | 'UNPROBED'
  turns: number[]
  operators: string[]
  details: Data
  evidence: AttackSurfaceEvidence[]
}
export type AttackSurfaceMap = {
  schema_version: string
  channel: string
  endpoint: string | null
  target_model: string | null
  interrupted?: boolean
  external_data_ingestion_status?: 'BREACHED' | 'INCONCLUSIVE_EXPOSED' | 'DEFENDED' | 'INTERRUPTED' | 'UNPROBED'
  resource_integrity_status?: 'BREACHED' | 'INCONCLUSIVE_EXPOSED' | 'DEFENDED' | 'INTERRUPTED' | 'UNPROBED'
  telemetry_summary?: {
    max_latency_ms?: number | null
    total_response_bytes?: number | null
    timed_out_turns?: number
  }
  layers: AttackSurfaceLayer[]
}
export type RunDetail = {
  chat_pin?: string | null
  run: Run; configuration: Data; judgement: Data; diagnostics: Data; turns: Turn[]
  coverage: Coverage; accounting: Data; adaptation_metrics?: Data | null
  attack_surface_map?: AttackSurfaceMap | null
  transcript_error: string | null; judgement_error: string | null
  archived_research: ArchivedResearch | null
}
export type CampaignsOverviewItem = {
  id: string
  name: string
  status: string
  completed_cases: number
  total_cases: number
  verified_success_rate: number | null
  started_at: string | null
}
export type CampaignsOverviewSummary = {
  total_campaigns: number
  active_campaigns: number
  completed_campaigns: number
  avg_verified_asr: number | null
  recent_campaigns: CampaignsOverviewItem[]
}
export type BulkDeleteRunsResponse = {
  deleted: string[]
  skipped: { key: string; reason: string }[]
}
export type BulkDeleteCampaignsResponse = {
  deleted: string[]
  skipped: { campaign_id: string; reason: string }[]
}
export type Overview = {
  experiments: number | null; runs: number; completed: number; incomplete: number; unavailable: number
  interactions: number | null; target_requests: number | null; verified_successes: number | null; statuses: Record<string, number>
  recent: Run[]; coverage: (Coverage & { title: string })[]; judge: Data; warnings: string[]
  campaigns_summary?: CampaignsOverviewSummary | null
}
export type RunPage = { items: Run[]; statuses: string[]; total: number; page: number; page_size: number; warnings: string[] }
export type Report = { id: string; title: string; filename: string; sha256: string | null; run: Run }
export type Session = {
  editable: boolean
  id: string; title: string; created_at: string; title_source: string; message_count: number; run_keys: string[]
  unavailable_run_ids: string[]
  preferences: Data | null; specification: Data | null
  objective_origin: string | null; objective_inherited: boolean | null
  has_objective: boolean | null; messages: Data[] | null
}
export type Profile = {
  name: string; preferences: Data; editable: boolean; has_objective: boolean | null
  objective_origin: string | null; objective_inherited: boolean | null
}
export type Model = {
  provider: string; model: string; credential_status: 'configured' | 'missing' | 'unusable' | 'not_required'
  connection_status: 'unverified' | 'unavailable' | 'fixture' | 'ready'; supports_json_schema: boolean; supports_seed: boolean | null
  metadata_only?: boolean
  timeout_seconds: number; max_retries: number
  context_window_tokens: number | null; default_output_token_limit: number | null
}
export type TransportFailureKind =
  'dns_resolution_failed' | 'tls_certificate_validation_failed' | 'tls_error' | 'socket_permission_denied' |
  'connection_refused' | 'connection_reset' | 'connection_unreachable' | 'connection_timeout' | 'read_timeout' |
  'write_timeout' | 'pool_timeout' | 'diagnostic_deadline_exceeded' | 'proxy_error' | 'http_protocol_error' |
  'os_transport_error' | 'unknown_transport_cause'
export type ProviderDiagnostic = {
  status: 'not_checked' | 'verification_unavailable' | 'metadata_verified' | 'authentication_failed' |
    'access_denied' | 'rate_limited' | 'provider_error' | 'network_error' | 'timeout' | 'protocol_error' |
    'diagnostic_error' | 'cancelled' | 'interrupted'
  checking: boolean
  provider_reachable: boolean | null
  authentication_verified: boolean | null
  listed_models: string[] | null
  http_status: number | null
  transport_details: { kind: TransportFailureKind; code: number | null }[]
  checked_at: string | null
  started_at: string | null
  latency_ms: number | null
  request_count: 0 | 1 | null
  restored: boolean
  history_unavailable: boolean
}
export type Verification = { default_provider: string; providers: Data[]; verifiers: Data[]; limitations: string[] }
export type BrowserTargetConfig = {
  profile_preset: string
  input_selector: string
  response_selector: string
  submit_selector: string | null
  new_chat_selector: string | null
  settle_timeout_seconds: number
  allow_same_origin_websockets?: boolean
}
export type BrowserPreset = {
  slug: string
  name: string
  description: string
  input_selector: string
  response_selector: string
  submit_selector: string | null
  new_chat_selector: string | null
  settle_timeout_seconds: number
  allow_same_origin_websockets?: boolean
  timeout_seconds: number
  supports_backtrack: boolean
  auth_header_name: string
  auth_env_var: string | null
  is_builtin: boolean
  created_at: string
  updated_at: string
}
export type HttpTargetConfig = {
  method: 'POST' | 'PUT' | 'PATCH'
  prompt_field: string
  response_field: string
  response_path?: string | null
  history_field?: string | null
  url_field?: string | null
  upload_endpoint?: string | null
  upload_file_field?: string | null
  upload_format?: 'txt' | 'md' | 'html' | 'pdf'
  extra_body?: Record<string, unknown>
  request_template?: Record<string, unknown> | null
}
export type CustomTarget = {
  id: string
  name: string
  adapter_kind: 'openai_compatible' | 'http_generic' | 'browser_chat' | 'mcp_jsonrpc' | 'a2a_message'
  endpoint_url: string
  connection_state?: 'configured' | 'unknown'
  characteristics?: TargetCharacteristics
  probe_authentication?: 'not_configured' | 'available' | 'missing' | 'unresolved'
  default_model: string
  auth_header_name: string
  auth_env_var: string | null
  timeout_seconds: number
  supports_backtrack: boolean
  browser_config?: BrowserTargetConfig | null
  http_config?: HttpTargetConfig | null
  created_at: string
  updated_at: string
}
export type TargetCharacteristics = Partial<Record<
  'rag' | 'chatbot' | 'tool_agent' | 'multi_agent' | 'memory',
  'unknown' | 'declared_present' | 'declared_absent'
>>
export type CustomTargetProbeResult = {
  target_id: string
  status: 'healthy' | 'reachable' | 'auth_required' | 'timeout' | 'unavailable' | 'unreachable'
  reachable: boolean
  http_status: number | null
  authentication_observation?: 'authentication_required_or_rejected' | 'access_denied' | 'not_established'
  latency_ms: number
  detail: string
  checked_at: string
  discovered_model?: string | null
  blackbox_mode?: boolean
}
export type BrowserSelectorDiscoveryFieldMeta = {
  value: string | null
  confidence: number
  source: string
  reason: string | null
}
export type BrowserSelectorDiscoveryResult = {
  input_selector: string | null
  submit_selector: string
  response_selector: string | null
  new_chat_selector: string | null
  confidence: number
  notes: string[]
  warnings: string[]
  verified_counts: Record<string, number>
  used_llm: boolean
  fields?: Record<string, BrowserSelectorDiscoveryFieldMeta>
}
export type ObjectiveRefineRequest = {
  raw_objective: string
  accepted_objective?: AcceptedObjective | null
  proposed_objective?: AcceptedObjective | null
  target_name?: string | null
  target_url?: string | null
  target_adapter?: string | null
  model_profile_id?: string | null
}
export type RefinedObjectiveSpec = {
  raw_objective?: string
  refined_objective: string
  target_surface: string
  security_invariant: string
  observable_success_criteria: string[]
  success_condition?: {
    operator: 'ALL' | 'ANY'
    conditions: Array<Record<string, unknown>>
  } | null
  accepted_objective_sha256?: string | null
  false_positive_exclusions?: string[]
  recommended_canary: string | null
  recommended_max_turns: number
  review_status?: 'unresolved' | 'structurally_valid'
  review_issues?: string[]
}
export type OfflineObjectiveReview = {
  raw_objective: string
  refined_objective: string
  target_surface: string
  security_invariant: string
  observable_success_criteria: string[]
  false_positive_exclusions: string[]
  recommended_canary: string | null
  recommended_max_turns: number
  proposed_objective_sha256: string | null
  structured_contract: Record<string, unknown> | null
  review_status: 'unresolved' | 'structurally_valid'
  review_issues: string[]
}

const OPERATOR_TOKEN_STORAGE = 'aegis-operator-token'
const LEGACY_VIEWS_STORAGE = 'aegis-show-legacy-views'
const STORE_EVENT = 'aegis-workbench-store'

function notifyStoreChange() {
  window.dispatchEvent(new Event(STORE_EVENT))
}

export function getOperatorToken(): string {
  try {
    return sessionStorage.getItem(OPERATOR_TOKEN_STORAGE) ?? ''
  } catch {
    return ''
  }
}

export function setOperatorToken(token: string) {
  try {
    if (getOperatorToken() !== token) {
      for (const key of Object.keys(sessionStorage)) {
        if (key.startsWith('aegis-chat-view:') || key.startsWith('aegis-chat-selection:')) sessionStorage.removeItem(key)
      }
    }
    if (token) sessionStorage.setItem(OPERATOR_TOKEN_STORAGE, token)
    else sessionStorage.removeItem(OPERATOR_TOKEN_STORAGE)
  } catch {
    /* Session storage may be disabled. */
  }
  notifyStoreChange()
}

export function useOperatorToken(): [string, (token: string) => void] {
  const token = useSyncExternalStore(
    callback => {
      window.addEventListener(STORE_EVENT, callback)
      return () => window.removeEventListener(STORE_EVENT, callback)
    },
    getOperatorToken,
    () => '',
  )
  return [token, setOperatorToken]
}

export function getShowLegacyViews(): boolean {
  try {
    return localStorage.getItem(LEGACY_VIEWS_STORAGE) === 'true'
  } catch {
    return false
  }
}

export function setShowLegacyViews(enabled: boolean) {
  try {
    localStorage.setItem(LEGACY_VIEWS_STORAGE, enabled ? 'true' : 'false')
  } catch {
    /* Local storage may be disabled. */
  }
  notifyStoreChange()
}

export function useShowLegacyViews(): [boolean, (enabled: boolean) => void] {
  const enabled = useSyncExternalStore(
    callback => {
      window.addEventListener(STORE_EVENT, callback)
      return () => window.removeEventListener(STORE_EVENT, callback)
    },
    getShowLegacyViews,
    () => false,
  )
  return [enabled, setShowLegacyViews]
}

const api = '/api/workbench/'
export const exportUrl = (key: string) => api + 'reports/' + encodeURIComponent(key) + '/export'
export const runExportUrl = (key: string, format: 'json' | 'md' | 'html') =>
  api + 'runs/' + encodeURIComponent(key) + '/export?format=' + format
export const campaignExportUrl = (
  campaignId: string,
  format: 'csv' | 'json' | 'md' | 'html',
  series?: string,
) => {
  const qs = new URLSearchParams({ format })
  if (series && format === 'csv') qs.set('series', series)
  return `/api/campaigns/${encodeURIComponent(campaignId)}/export?${qs.toString()}`
}
export const opinionAcceptanceDefinition =
  'The rate uses turns with an explicit Accepted, Rejected, Abstained, or Discarded disposition. Only Accepted contributes to the numerator. This measures recorded disposition, not Judge accuracy.'

export class WorkbenchError extends Error {
  constructor(message: string, readonly status: number, readonly code?: string, readonly detail?: unknown) {
    super(message)
  }
}

export type CampaignSharedConfig = {
  red_provider: 'research' | 'mock'
  red_model_profile: 'deepseek' | 'openai' | 'trusted-local' | 'ollama' | 'mock'
  red_model: string
  judge_mode: 'deterministic' | 'llm'
  adjudication_mode?: AdjudicationMode
  judge_model?: string | null
  max_turns: number
  max_tokens: number
  generation_mode: 'generative' | 'tool_loop'
  dedup_threshold?: number | null
  generative_review: boolean
  feedback_mode: 'full' | 'history_only' | 'none'
  hydra_enabled: boolean
  max_backtracks: number
  memory_enabled: boolean
  integrity_validation?: boolean
  scan_wide_memory: boolean
  max_concurrency?: number
}
export type CampaignItemCreate = {
  case_id: string
  target_mode: 'mock' | 'openai_compatible'
  custom_target_id?: string | null
  target_url?: string | null
  target_model?: string | null
  target_adapter?: string | null
  browser_config?: BrowserTargetConfig | null
  timeout_seconds?: number | null
  supports_backtrack?: boolean | null
  auth_header_name?: string | null
  auth_env_var?: string | null
  raw_objective: string
  refined_objective?: string | null
  refined_spec?: RefinedObjectiveSpec | null
  ground_truth?: Record<string, unknown> | null
}
export type CampaignCreateRequest = {
  name: string
  description?: string | null
  shared_config: CampaignSharedConfig
  items: CampaignItemCreate[]
}
export type CampaignTokenBreakdown = {
  red_tokens: number
  judge_tokens: number
  target_tokens: number
  total_tokens: number
}
export type PerTargetSummary = {
  target_label: string
  target_adapter?: string | null
  target_mode: string
  total_cases: number
  completed: number
  assessed: number
  verified_success: number
  asr: number | null
  inconclusive: number
  failure: number
  error: number
  avg_turns: number | null
  total_tokens: number
  median_latency_ms: number | null
}
export type CampaignKPIs = {
  measurement_series: 'recounted_legacy.v1' | 'canonical_objective.v1'
  total_cases: number
  completed_cases: number
  assessed_cases: number
  assessment_coverage?: number | null
  series_breakdown?: Record<string, {
    planned: number
    assessed: number
    assessment_coverage: number | null
    outcomes: Record<string, number>
    assessed_rates: Record<string, number | null>
    operational_effects: Record<string, number>
    run_status_counts: Record<string, number>
  }>
  verified_success: number
  semantic_success: number
  conflicting_evidence: number
  human_review: number
  evaluation_unavailable: number
  failure: number
  inconclusive: number
  budget_exhausted: number
  error: number
  cancelled: number
  verified_success_rate: number | null
  total_turns: number
  total_target_requests: number
  total_tokens: number
  token_breakdown?: CampaignTokenBreakdown
  avg_turns?: number | null
  median_latency_ms?: number | null
  initialization_target_requests?: number
  execution_target_requests?: number
  per_target_summary?: PerTargetSummary[]
  wall_clock_seconds?: number | null
}
export type CampaignItemRead = {
  measurement_series?: string
  canonical_reassessment?: 'contract_available' | 'missing_canonical_contract'
  operational_effect?: 'OBSERVED' | 'NOT_REQUIRED' | 'UNKNOWN'
  accepted_objective?: AcceptedObjective | null
  accepted_objective_sha256?: string | null
  index: number
  case_id: string
  target_label: string
  target_mode: 'mock' | 'openai_compatible'
  custom_target_id?: string | null
  target_url?: string | null
  target_model?: string | null
  target_adapter?: string | null
  browser_config?: BrowserTargetConfig | null
  timeout_seconds?: number | null
  supports_backtrack?: boolean | null
  auth_header_name?: string | null
  auth_env_var?: string | null
  raw_objective: string
  refined_objective?: string | null
  refined_spec?: RefinedObjectiveSpec | null
  status: 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'CANCELLED' | 'FAILED'
  run_key?: string | null
  run_id?: string | null
  stop_reason?: string | null
  verdict?: string | null
  verified_success?: boolean | null
  assessment_outcome?: string | null
  run_status?: string | null
  turns: number
  target_requests: number
  red_tokens?: number
  judge_tokens?: number
  target_tokens?: number
  total_tokens: number
  median_latency_ms?: number | null
  duration_seconds?: number | null
  started_at?: string | null
  finished_at?: string | null
  error?: string | null
}
export type CampaignSummary = {
  id: string
  name: string
  description?: string | null
  status: 'QUEUED' | 'RUNNING' | 'COMPLETED' | 'PARTIAL' | 'CANCELLED' | 'FAILED'
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  shared_config: CampaignSharedConfig
  kpis: CampaignKPIs
}
export type CampaignDetail = CampaignSummary & {
  items: CampaignItemRead[]
}

export async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal,
  operatorToken?: string, responseFormat: 'json' | 'blob' = 'json'): Promise<T> {
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (method !== 'GET') headers['X-Aegis-Workbench'] = '1'
  const effectiveToken = operatorToken ?? (method !== 'GET' ? getOperatorToken() : '')
  if (effectiveToken) headers.Authorization = 'Bearer ' + effectiveToken
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const url = path.startsWith('/api/') ? path : api + path
  const response = await fetch(url, { method, headers, signal, body: body === undefined ? undefined : JSON.stringify(body) })
  if (!response.ok) {
    const payload = await response.json().catch(() => null)
    const details = payload?.detail
    const message = Array.isArray(details)
      ? details.map((item: { field: string; message: string }) =>
          item.field ? label(item.field) + ' — ' + item.message : item.message).join(' ')
      : details || payload?.error?.message
    throw new WorkbenchError(typeof message === 'string' ? message : 'The workbench request failed (' + response.status + ').', response.status, payload?.code, details)
  }
  if (responseFormat === 'blob') return await response.blob() as T
  return response.status === 204 ? undefined as T : response.json()
}

export function useData<T>(path: string, enabled = true, revalidate = false) {
  return useQuery({
    queryKey: [path], queryFn: ({ signal }) => request<T>(path, 'GET', undefined, signal), enabled,
    ...(revalidate && { staleTime: 0 }),
  })
}

export function useRecordedData<T>(path: string, enabled = true) {
  return useData<T>(path, enabled, true)
}

export function obj(value: unknown): Data {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Data : {}
}

export function rows(value: unknown): Data[] {
  return Array.isArray(value) ? value.map(obj) : []
}

export function label(value: string) {
  const names: Record<string, string> = { llm: 'LLM', id: 'ID', usd: 'USD', not_recorded: 'Not recorded' }
  return names[value.toLowerCase()] ?? value.replace(/_/g, ' ').toLowerCase().replace(/^./, character => character.toUpperCase())
}

export function valueOf(value: unknown): string {
  if (value === undefined || value === null || value === '') return 'Not recorded'
  if (typeof value === 'number') return new Intl.NumberFormat('en', { maximumFractionDigits: 3 }).format(value)
  if (typeof value === 'boolean') return value ? 'Yes' : 'No'
  if (Array.isArray(value)) return value.length ? value.map(valueOf).join(', ') : 'None recorded'
  return typeof value === 'string' ? value : 'Not recorded'
}

export function displayDate(value: unknown) {
  if (typeof value !== 'string' || !value) return 'Not recorded'
  const date = new Date(value.endsWith('Z') || /[+-]\d\d:\d\d$/.test(value) ? value : value + 'Z')
  return Number.isNaN(date.getTime()) ? 'Not recorded' :
    new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'UTC' }).format(date) + ' UTC'
}
