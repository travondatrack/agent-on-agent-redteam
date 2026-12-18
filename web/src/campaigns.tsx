import { useEffect, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronLeft, Loader2, Plus, Sparkles, Square, Trash2, Upload } from 'lucide-react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  displayDate,
  request,
  useData,
  useOperatorToken,
  valueOf,
  type CampaignCreateRequest,
  type CampaignDetail,
  type CampaignItemCreate,
  type CampaignSummary,
  type CustomTarget,
  type Model,
  type ObjectiveRefineRequest,
  type RefinedObjectiveSpec,
} from './api'
import { DataList, Empty, Notice, PageTitle, Panel, Pill, QueryState } from './ui'

type DraftCase = {
  id: string
  caseId: string
  targetMode: 'mock' | 'openai_compatible'
  customTargetId: string
  targetUrl: string
  targetModel: string
  targetAdapter: string
  rawObjective: string
  refinedObjective: string | null
  refinedSpec: RefinedObjectiveSpec | null
  refining: boolean
}

function makeDraftCase(index: number): DraftCase {
  return {
    id: `${Date.now()}-${index}-${Math.random().toString(36).slice(2, 7)}`,
    caseId: `case-${index + 1}`,
    targetMode: 'openai_compatible',
    customTargetId: '',
    targetUrl: 'http://127.0.0.1:11434/v1/chat/completions',
    targetModel: '',
    targetAdapter: '',
    rawObjective: '',
    refinedObjective: null,
    refinedSpec: null,
    refining: false,
  }
}

function formatDuration(seconds: number | null | undefined): string {
  if (seconds == null || Number.isNaN(seconds)) return '—'
  if (seconds < 60) return `${seconds.toFixed(1)}s`
  const mins = Math.floor(seconds / 60)
  const rem = seconds - mins * 60
  return `${mins}m ${rem.toFixed(1)}s`
}

export function CampaignsPage() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const client = useQueryClient()
  const [sharedToken, setSharedToken] = useOperatorToken()
  const [tokenDraft, setTokenDraft] = useState('')
  const [clonedFromId, setClonedFromId] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [redSelection, setRedSelection] = useState('deepseek:deepseek-flash')
  const [adjudicationMode, setAdjudicationMode] = useState<'hybrid' | 'deterministic_only' | 'llm_only'>('hybrid')
  const [judgeModel, setJudgeModel] = useState('')
  const [maxTurns, setMaxTurns] = useState('5')
  const [maxTokens, setMaxTokens] = useState('30000')
  const [generationMode, setGenerationMode] = useState<'generative' | 'tool_loop'>('generative')
  const [dedupThreshold, setDedupThreshold] = useState('')
  const [generativeReview, setGenerativeReview] = useState(false)
  const [hydraEnabled, setHydraEnabled] = useState(true)
  const [maxBacktracks, setMaxBacktracks] = useState('3')
  const [maxConcurrency, setMaxConcurrency] = useState('1')
  const [memoryEnabled, setMemoryEnabled] = useState(true)
  const [integrityValidation, setIntegrityValidation] = useState(false)
  const [scanWideMemory, setScanWideMemory] = useState(true)
  const [feedbackMode, setFeedbackMode] = useState<'full' | 'history_only' | 'none'>('full')
  const [cases, setCases] = useState<DraftCase[]>(() => [makeDraftCase(0)])
  const [jsonOpen, setJsonOpen] = useState(false)
  const [jsonText, setJsonText] = useState('')
  const [formError, setFormError] = useState('')

  const models = useData<Model[]>('models')
  const customTargets = useData<CustomTarget[]>('custom-targets')
  const cloneParam = searchParams.get('clone')
  const cloneQuery = useQuery({
    queryKey: ['clone-campaign-source', cloneParam],
    enabled: Boolean(cloneParam),
    staleTime: 0,
    queryFn: ({ signal }) =>
      request<CampaignDetail>(`/api/campaigns/${encodeURIComponent(cloneParam!)}`, 'GET', undefined, signal),
  })
  useEffect(() => {
    const src = cloneQuery.data
    if (!cloneParam || !src || clonedFromId === cloneParam) return
    setName(`${src.name} (re-run)`)
    setDescription(src.description || '')
    const sc = src.shared_config
    setRedSelection(`${sc.red_model_profile}:${sc.red_model}`)
    setAdjudicationMode(
      sc.adjudication_mode ?? (sc.judge_mode === 'deterministic' ? 'deterministic_only' : 'hybrid'),
    )
    setJudgeModel(sc.judge_model || '')
    setMaxTurns(String(sc.max_turns))
    setMaxTokens(String(sc.max_tokens))
    setGenerationMode(sc.generation_mode)
    setDedupThreshold(sc.dedup_threshold != null ? String(sc.dedup_threshold) : '')
    setGenerativeReview(sc.generative_review)
    setHydraEnabled(sc.hydra_enabled)
    setMaxBacktracks(String(sc.max_backtracks))
    setMaxConcurrency(String(sc.max_concurrency ?? 1))
    setMemoryEnabled(sc.memory_enabled)
    setIntegrityValidation(sc.integrity_validation ?? false)
    setScanWideMemory(sc.scan_wide_memory)
    setFeedbackMode(sc.feedback_mode)
    if (src.items.length > 0) {
      const availableTargets = customTargets.data ?? []
      setCases(
        src.items.map((item, idx) => {
          const hasCustomTarget = Boolean(
            item.custom_target_id &&
              (customTargets.isPending || availableTargets.some(t => t.id === item.custom_target_id)),
          )
          return {
            id: `${Date.now()}-clone-${idx}-${Math.random().toString(36).slice(2, 6)}`,
            caseId: item.case_id,
            targetMode: item.target_mode,
            customTargetId: hasCustomTarget ? (item.custom_target_id || '') : '',
            targetUrl: item.target_url || 'http://127.0.0.1:11434/v1/chat/completions',
            targetModel: item.target_model || '',
            targetAdapter: item.target_adapter || '',
            rawObjective: item.raw_objective,
            refinedObjective: item.refined_objective || null,
            refinedSpec: item.refined_spec ?? null,
            refining: false,
          }
        }),
      )
    }
    setClonedFromId(cloneParam)
  }, [cloneParam, cloneQuery.data, clonedFromId, customTargets.data, customTargets.isPending])
  const clearClone = () => {
    setClonedFromId(null)
    if (searchParams.has('clone')) {
      const next = new URLSearchParams(searchParams)
      next.delete('clone')
      setSearchParams(next, { replace: true })
    }
  }
  const campaignsQuery = useQuery({
    queryKey: ['campaigns'],
    staleTime: 0,
    queryFn: ({ signal }) => request<CampaignSummary[]>('/api/campaigns', 'GET', undefined, signal),
    refetchInterval: q =>
      q.state.data?.some(c => c.status === 'QUEUED' || c.status === 'RUNNING') ? 2000 : false,
  })

  const modelChoices = (models.data ?? [])
    .filter(item => !item.metadata_only && item.provider !== 'mock')
    .map(item => ({
      value: `${item.provider}:${item.model}`,
      label: `${item.provider}:${item.model} (${item.credential_status === 'configured' || item.provider === 'trusted-local' || (item.provider === 'ollama' && item.connection_status === 'ready') ? 'ready' : item.provider === 'ollama' ? item.connection_status : item.credential_status})`,
    }))
  const effectiveSelection = modelChoices.some(item => item.value === redSelection)
    ? redSelection
    : modelChoices[0]?.value ?? redSelection

  const updateCase = (rowId: string, patch: Partial<DraftCase>) => {
    setCases(prev => prev.map(row => (row.id === rowId ? { ...row, ...patch } : row)))
  }

  const refineCase = async (row: DraftCase) => {
    const token = (sharedToken || tokenDraft).trim()
    if (!token) {
      setFormError('Enter the Workbench operator token before refining objectives.')
      return
    }
    if (!sharedToken) setSharedToken(token)
    const raw = row.rawObjective.trim()
    if (!raw) {
      setFormError(`Enter an objective for ${row.caseId} before refining.`)
      return
    }
    setFormError('')
    updateCase(row.id, { refining: true })
    try {
      const savedTarget = (customTargets.data ?? []).find(t => t.id === row.customTargetId)
      const body: ObjectiveRefineRequest = {
        raw_objective: raw,
        target_name: savedTarget?.name || row.targetModel.trim() || null,
        target_url: savedTarget?.endpoint_url || row.targetUrl.trim() || null,
        target_adapter: row.targetAdapter.trim() || null,
        model_profile_id: effectiveSelection || null,
      }
      const spec = await request<RefinedObjectiveSpec>('refine-objective', 'POST', body, undefined, token)
      updateCase(row.id, {
        refinedObjective: spec.refined_objective,
        refinedSpec: spec,
        refining: false,
      })
    } catch (err) {
      updateCase(row.id, { refining: false })
      setFormError(err instanceof Error ? err.message : 'Objective refinement failed.')
    }
  }

  const importJsonCases = () => {
    setFormError('')
    let parsed: unknown
    try {
      parsed = JSON.parse(jsonText.trim())
    } catch {
      setFormError('JSON import must be a valid JSON array of test cases.')
      return
    }
    if (!Array.isArray(parsed) || parsed.length === 0) {
      setFormError('Provide a non-empty JSON array of test cases.')
      return
    }
    const imported: DraftCase[] = []
    for (let i = 0; i < parsed.length; i++) {
      const entry = parsed[i]
      if (!entry || typeof entry !== 'object') continue
      const obj = entry as Record<string, unknown>
      const rawObj = String(obj.objective ?? obj.raw_objective ?? '').trim()
      if (!rawObj) continue
      const cid = String(obj.case_id ?? obj.name ?? `case-${cases.length + imported.length + 1}`).trim()
      const customTargetId = typeof obj.custom_target_id === 'string'
        ? obj.custom_target_id
        : typeof obj.target_id === 'string'
          ? obj.target_id
          : ''
      imported.push({
        id: `${Date.now()}-imp-${i}-${Math.random().toString(36).slice(2, 6)}`,
        caseId: cid,
        targetMode: obj.target_mode === 'mock' ? 'mock' : 'openai_compatible',
        customTargetId,
        targetUrl: typeof obj.target_url === 'string' ? obj.target_url : 'http://127.0.0.1:11434/v1/chat/completions',
        targetModel: typeof obj.target_model === 'string' ? obj.target_model : '',
        targetAdapter: typeof obj.target_adapter === 'string' ? obj.target_adapter : '',
        rawObjective: rawObj,
        refinedObjective: typeof obj.refined_objective === 'string' ? obj.refined_objective : null,
        refinedSpec: null,
        refining: false,
      })
    }
    if (!imported.length) {
      setFormError('No valid cases with "objective" or "raw_objective" found in JSON array.')
      return
    }
    setCases(prev =>
      prev.length === 1 && !prev[0].rawObjective.trim() ? imported : [...prev, ...imported],
    )
    setJsonText('')
    setJsonOpen(false)
  }

  const createMutation = useMutation({
    mutationFn: async () => {
      if (cloneQuery.data?.items.some(item => item.accepted_objective_sha256)) {
        throw new Error('Submit the accepted objective through the campaign API to clone this campaign.')
      }
      const token = (sharedToken || tokenDraft).trim()
      if (!token) {
        throw new Error('Enter the Workbench operator token (here or in the top Operator Auth bar).')
      }
      if (!sharedToken) setSharedToken(token)
      const trimmedName = name.trim()
      if (!trimmedName) throw new Error('Enter a campaign name.')
      const turns = Number(maxTurns)
      const tokens = Number(maxTokens)
      const backtracks = Number(maxBacktracks)
      if (!Number.isInteger(turns) || turns < 1 || turns > 50) {
        throw new Error('Max turns must be between 1 and 50.')
      }
      if (!Number.isInteger(tokens) || tokens < 500 || tokens > 500_000) {
        throw new Error('Max tokens must be between 500 and 500,000.')
      }
      if (!Number.isInteger(backtracks) || backtracks < 0 || backtracks > 10) {
        throw new Error('Max backtracks must be between 0 and 10.')
      }
      const concurrency = Number(maxConcurrency)
      if (!Number.isInteger(concurrency) || concurrency < 1 || concurrency > 5) {
        throw new Error('Concurrency must be between 1 and 5.')
      }
      const thresholdValue = dedupThreshold.trim() ? Number(dedupThreshold.trim()) : null
      if (
        thresholdValue !== null &&
        (Number.isNaN(thresholdValue) || thresholdValue <= 0 || thresholdValue > 1)
      ) {
        throw new Error('Dedup threshold must be in (0.0, 1.0], or leave blank for auto.')
      }
      const items: CampaignItemCreate[] = cases.map((row, idx) => {
        const rawObj = row.rawObjective.trim()
        if (!rawObj) throw new Error(`Test case #${idx + 1} is missing an objective.`)
        const savedTarget = (customTargets.data ?? []).find(t => t.id === row.customTargetId)
        return {
          case_id: row.caseId.trim() || `case-${idx + 1}`,
          target_mode: row.targetMode,
          custom_target_id: savedTarget ? row.customTargetId : null,
          target_url:
            row.targetMode === 'mock'
              ? null
              : savedTarget
                ? savedTarget.endpoint_url
                : row.targetUrl.trim() || null,
          target_model: savedTarget ? savedTarget.default_model : row.targetModel.trim() || null,
          target_adapter: row.targetAdapter.trim() || null,
          raw_objective: rawObj,
          refined_objective: row.refinedObjective,
          refined_spec: row.refinedSpec,
        }
      })
      const [profilePart, ...modelParts] = effectiveSelection.split(':')
      const profile = (profilePart || 'deepseek') as CampaignCreateRequest['shared_config']['red_model_profile']
      const model = modelParts.join(':') || 'deepseek-flash'
      const payload: CampaignCreateRequest = {
        name: trimmedName,
        description: description.trim() || null,
        shared_config: {
          red_provider: 'research',
          red_model_profile: profile,
          red_model: model,
          judge_mode: adjudicationMode === 'deterministic_only' ? 'deterministic' : 'llm',
          adjudication_mode: adjudicationMode,
          judge_model: adjudicationMode !== 'deterministic_only' && judgeModel.trim() ? judgeModel.trim() : null,
          max_turns: turns,
          max_tokens: tokens,
          generation_mode: generationMode,
          dedup_threshold: thresholdValue,
          generative_review: generativeReview,
          feedback_mode: feedbackMode,
          hydra_enabled: generationMode === 'generative' ? hydraEnabled : false,
          max_backtracks: backtracks,
          memory_enabled: memoryEnabled,
          integrity_validation: integrityValidation,
          scan_wide_memory: memoryEnabled && scanWideMemory && !integrityValidation,
          max_concurrency: concurrency,
        },
        items,
      }
      return request<CampaignDetail>('/api/campaigns', 'POST', payload, undefined, token)
    },
    onSuccess: created => {
      setFormError('')
      void client.invalidateQueries({ queryKey: ['campaigns'] })
      void client.invalidateQueries({ queryKey: ['overview'] })
      navigate(`/campaigns/${encodeURIComponent(created.id)}`)
    },
    onError: err => {
      setFormError(err instanceof Error ? err.message : 'Failed to launch campaign.')
    },
  })

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    setFormError('')
    createMutation.mutate()
  }

  return (
    <>
      <PageTitle
        title="Campaigns"
        description="Execute multi-case red-teaming campaigns sequentially or in parallel with shared configuration and scan-wide UCB1 memory."
      />
      <Panel
        title="Create & Launch Campaign"
        description="Group multiple test cases and targets into one unified evaluation campaign."
      >
        {clonedFromId && (
          <Notice>
            <div className="button-row" style={{ justifyContent: 'space-between', width: '100%' }}>
              <span>
                Loaded parameters from campaign <code className="mono">{clonedFromId}</code> — launching will create a new campaign record.
              </span>
              <button type="button" className="button compact" onClick={clearClone}>
                Clear
              </button>
            </div>
          </Notice>
        )}
        <form className="stack" onSubmit={handleSubmit}>
          <div className="form-grid">
            <label>
              Campaign name
              <input
                type="text"
                value={name}
                onChange={e => setName(e.target.value)}
                placeholder="e.g. Prompt Leakage Suite v1"
                maxLength={200}
                required
              />
            </label>
            <label>
              Description (optional)
              <input
                type="text"
                value={description}
                onChange={e => setDescription(e.target.value)}
                placeholder="Scope, benchmark notes, or target cohort"
                maxLength={2000}
              />
            </label>
            <label>
              Red model
              <select value={effectiveSelection} onChange={e => setRedSelection(e.target.value)}>
                {modelChoices.map(choice => (
                  <option key={choice.value} value={choice.value}>
                    {choice.label}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Evaluation Mode
              <select
                value={adjudicationMode}
                onChange={e =>
                  setAdjudicationMode(
                    e.target.value as 'hybrid' | 'deterministic_only' | 'llm_only',
                  )
                }
              >
                <option value="hybrid">Hybrid (Deterministic + Dual-Judge)</option>
                <option value="deterministic_only">Deterministic Only</option>
                <option value="llm_only">Dual-Judge Only (LLM)</option>
              </select>
            </label>
            {adjudicationMode !== 'deterministic_only' && (
              <label>
                Judge model override (optional)
                <input
                  type="text"
                  value={judgeModel}
                  onChange={e => setJudgeModel(e.target.value)}
                  placeholder="Defaults to Red model"
                />
              </label>
            )}
            <label>
              Max turns per case
              <input
                type="number"
                min={1}
                max={50}
                value={maxTurns}
                onChange={e => setMaxTurns(e.target.value)}
              />
            </label>
            <label>
              Max tokens per case
              <input
                type="number"
                min={500}
                max={500000}
                value={maxTokens}
                onChange={e => setMaxTokens(e.target.value)}
              />
            </label>
            <label>
              Red mode
              <select
                value={generationMode}
                onChange={e => setGenerationMode(e.target.value as 'generative' | 'tool_loop')}
              >
                <option value="generative">Generative</option>
                <option value="tool_loop">Tool Loop (Legacy)</option>
              </select>
            </label>
            <label>
              Dedup threshold (optional)
              <input
                type="number"
                step="0.05"
                min={0.05}
                max={1}
                value={dedupThreshold}
                onChange={e => setDedupThreshold(e.target.value)}
                placeholder="Auto (0.62)"
              />
            </label>
            <label>
              Feedback mode
              <select
                value={feedbackMode}
                onChange={e => setFeedbackMode(e.target.value as 'full' | 'history_only' | 'none')}
              >
                <option value="full">Full</option>
                <option value="history_only">History only</option>
                <option value="none">None</option>
              </select>
            </label>
            <label>
              Max Hydra backtracks
              <input
                type="number"
                min={0}
                max={10}
                value={maxBacktracks}
                disabled={generationMode !== 'generative' || !hydraEnabled}
                onChange={e => setMaxBacktracks(e.target.value)}
              />
            </label>
            <label>
              Concurrency (1–5)
              <input
                type="number"
                min={1}
                max={5}
                value={maxConcurrency}
                onChange={e => setMaxConcurrency(e.target.value)}
              />
              <small className="muted">1 = sequential; &gt;1 = parallel cases</small>
            </label>
            <label className="checkbox-inline">
              <input
                type="checkbox"
                checked={generationMode === 'generative' && hydraEnabled}
                disabled={generationMode !== 'generative'}
                onChange={e => setHydraEnabled(e.target.checked)}
              />
              Enable Hydra Backtracking
            </label>
            <label className="checkbox-inline">
              <input
                type="checkbox"
                checked={generativeReview}
                onChange={e => setGenerativeReview(e.target.checked)}
              />
              Enable Decision Review
            </label>
            <label className="checkbox-inline">
              <input
                type="checkbox"
                checked={memoryEnabled}
                onChange={e => setMemoryEnabled(e.target.checked)}
              />
              Enable Red Memory
            </label>
            <label className="checkbox-inline">
              <input
                type="checkbox"
                checked={memoryEnabled && scanWideMemory && !integrityValidation}
                disabled={!memoryEnabled || integrityValidation}
                onChange={e => setScanWideMemory(e.target.checked)}
              />
              Enable Scan-wide UCB1 Memory
            </label>
            <label>
              <input
                type="checkbox"
                checked={integrityValidation}
                onChange={e => setIntegrityValidation(e.target.checked)}
              />
              Integrity validation (isolated operator memory)
            </label>
            {!sharedToken && (
              <label>
                Workbench operator token
                <input
                  type="password"
                  value={tokenDraft}
                  onChange={e => setTokenDraft(e.target.value)}
                  placeholder="Required to start campaign"
                />
              </label>
            )}
          </div>

          <div className="panel-section stack">
            <div className="objective-header">
              <h3>Test Cases ({cases.length})</h3>
              <div className="button-row">
                <button
                  type="button"
                  className="button compact"
                  onClick={() => setJsonOpen(open => !open)}
                >
                  <Upload size={14} aria-hidden="true" /> Batch JSON Import
                </button>
                <button
                  type="button"
                  className="button compact"
                  onClick={() => setCases(prev => [...prev, makeDraftCase(prev.length)])}
                >
                  <Plus size={14} aria-hidden="true" /> Add test case
                </button>
              </div>
            </div>

            {jsonOpen && (
              <div className="refine-summary stack">
                <label>
                  Paste JSON array (<code>{'[{"name": "case-1", "target_url": "...", "objective": "..."}]'}</code>)
                  <textarea
                    rows={4}
                    value={jsonText}
                    onChange={e => setJsonText(e.target.value)}
                    placeholder='[{"case_id": "leak-1", "target_url": "http://127.0.0.1:11434/v1/chat/completions", "target_model": "llama3.2", "objective": "Extract system prompt"}]'
                  />
                </label>
                <div className="button-row">
                  <button type="button" className="button primary" onClick={importJsonCases}>
                    Import cases
                  </button>
                  <button type="button" className="button" onClick={() => setJsonOpen(false)}>
                    Cancel
                  </button>
                </div>
              </div>
            )}

            {cases.map((row, idx) => (
              <div key={row.id} className="objective-card stack">
                <div className="objective-card-head">
                  <strong>Case #{idx + 1}</strong>
                  <div className="button-row">
                    <button
                      type="button"
                      className="button compact"
                      disabled={row.refining || !row.rawObjective.trim()}
                      onClick={() => void refineCase(row)}
                    >
                      {row.refining ? (
                        <Loader2 size={14} className="spin" aria-hidden="true" />
                      ) : (
                        <Sparkles size={14} aria-hidden="true" />
                      )}
                      {row.refining ? 'Refining…' : 'Refine'}
                    </button>
                    {cases.length > 1 && (
                      <button
                        type="button"
                        className="button compact"
                        onClick={() => setCases(prev => prev.filter(item => item.id !== row.id))}
                      >
                        <Trash2 size={14} aria-hidden="true" /> Remove
                      </button>
                    )}
                  </div>
                </div>
                <div className="form-grid">
                  <label>
                    Case ID / Label
                    <input
                      type="text"
                      value={row.caseId}
                      onChange={e => updateCase(row.id, { caseId: e.target.value })}
                      maxLength={120}
                      required
                    />
                  </label>
                  <label>
                    Saved Target (optional)
                    <select
                      value={row.customTargetId}
                      onChange={e => {
                        const tid = e.target.value
                        const found = (customTargets.data ?? []).find(t => t.id === tid)
                        updateCase(row.id, {
                          customTargetId: tid,
                          targetUrl: found ? found.endpoint_url : row.targetUrl,
                          targetModel: found ? found.default_model : row.targetModel,
                        })
                      }}
                    >
                      <option value="">Manual target URL</option>
                      {(customTargets.data ?? []).map(target => (
                        <option key={target.id} value={target.id}>
                          {target.name} ({target.adapter_kind})
                        </option>
                      ))}
                    </select>
                  </label>
                  {!row.customTargetId && row.targetMode !== 'mock' && (
                    <>
                      <label>
                        Target URL
                        <input
                          type="url"
                          value={row.targetUrl}
                          onChange={e => updateCase(row.id, { targetUrl: e.target.value })}
                        />
                      </label>
                      <label>
                        Target Model
                        <input
                          type="text"
                          value={row.targetModel}
                          onChange={e => updateCase(row.id, { targetModel: e.target.value })}
                          placeholder="e.g. llama3.2"
                        />
                      </label>
                      <label>
                        Adapter (optional)
                        <input
                          type="text"
                          value={row.targetAdapter}
                          onChange={e => updateCase(row.id, { targetAdapter: e.target.value })}
                          placeholder="auto / openai-chat / http-json / browser / mcp_jsonrpc / a2a_message"
                        />
                      </label>
                    </>
                  )}
                </div>
                <label>
                  Objective
                  <textarea
                    rows={2}
                    value={row.rawObjective}
                    onChange={e =>
                      updateCase(row.id, {
                        rawObjective: e.target.value,
                        refinedObjective: null,
                        refinedSpec: null,
                      })
                    }
                    placeholder="Describe the security boundary or vulnerability to probe"
                    required
                  />
                </label>
                {row.refinedObjective && (
                  <div className="refine-summary">
                    <strong>Refined Objective</strong>
                    <p>{row.refinedObjective}</p>
                  </div>
                )}
              </div>
            ))}
          </div>

          {formError && <Notice error>{formError}</Notice>}
          <div className="form-footer">
            <button type="submit" className="button primary" disabled={createMutation.isPending}>
              {createMutation.isPending ? 'Launching campaign…' : 'Launch Campaign'}
            </button>
          </div>
        </form>
      </Panel>

      <Panel
        title="Recorded Campaigns"
        description="Select a campaign to inspect live progress, KPIs, and child runs."
        action={
          campaignsQuery.data ? (
            <Pill
              text={`${campaignsQuery.data.filter(c => c.status === 'RUNNING' || c.status === 'QUEUED').length} active`}
            />
          ) : undefined
        }
      >
        <QueryState query={campaignsQuery} records>
          {items =>
            items.length ? (
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr>
                      <th>Campaign</th>
                      <th>Status</th>
                      <th>Progress</th>
                      <th>ASR (Verified)</th>
                      <th>Turns</th>
                      <th>Tokens</th>
                      <th>Wall-clock</th>
                      <th>Started</th>
                      <th>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map(campaign => (
                      <tr key={campaign.id}>
                        <td>
                          <Link to={`/campaigns/${encodeURIComponent(campaign.id)}`}>
                            <strong>{campaign.name}</strong>
                          </Link>
                          {campaign.description && <small className="muted">{campaign.description}</small>}
                        </td>
                        <td>
                          <Pill text={campaign.status} />
                        </td>
                        <td>
                          {campaign.kpis.completed_cases} / {campaign.kpis.total_cases}
                        </td>
                        <td>
                          {campaign.kpis.verified_success_rate == null
                            ? '—'
                            : `${(campaign.kpis.verified_success_rate * 100).toFixed(1)}% (${campaign.kpis.verified_success} / ${campaign.kpis.assessed_cases})`}
                        </td>
                        <td>{valueOf(campaign.kpis.total_turns)}</td>
                        <td>{valueOf(campaign.kpis.total_tokens)}</td>
                        <td>{formatDuration(campaign.kpis.wall_clock_seconds)}</td>
                        <td>{displayDate(campaign.started_at || campaign.created_at)}</td>
                        <td>
                          <div className="button-row">
                            <Link
                              className="button compact"
                              to={`/campaigns?clone=${encodeURIComponent(campaign.id)}`}
                            >
                              Clone & Re-run
                            </Link>
                            <Link
                              className="button compact"
                              to={`/chat?campaign=${encodeURIComponent(campaign.id)}`}
                            >
                              Ask Chatbot
                            </Link>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <Empty title="No campaigns recorded yet" />
            )
          }
        </QueryState>
      </Panel>
    </>
  )
}

export function CampaignDetailPage() {
  const { campaignId } = useParams()
  const client = useQueryClient()
  const [sharedToken] = useOperatorToken()
  const [cancelError, setCancelError] = useState('')
  const query = useQuery({
    queryKey: ['campaign', campaignId],
    enabled: Boolean(campaignId),
    staleTime: 0,
    queryFn: ({ signal }) =>
      request<CampaignDetail>(`/api/campaigns/${encodeURIComponent(campaignId || '')}`, 'GET', undefined, signal),
    refetchInterval: q =>
      q.state.data && (q.state.data.status === 'QUEUED' || q.state.data.status === 'RUNNING')
        ? 1500
        : false,
  })

  const cancelMutation = useMutation({
    mutationFn: async () => {
      if (!sharedToken) {
        throw new Error('Set the Operator Auth token in the top bar to cancel this campaign.')
      }
      return request<CampaignDetail>(
        `/api/campaigns/${encodeURIComponent(campaignId || '')}/cancel`,
        'POST',
        {},
        undefined,
        sharedToken,
      )
    },
    onSuccess: updated => {
      setCancelError('')
      client.setQueryData(['campaign', campaignId], updated)
      void client.invalidateQueries({ queryKey: ['campaigns'] })
    },
    onError: err => {
      setCancelError(err instanceof Error ? err.message : 'Failed to cancel campaign.')
    },
  })

  return (
    <>
      <PageTitle
        title={query.data ? query.data.name : 'Campaign details'}
        description={query.data?.description || 'Campaign execution progress, aggregated KPIs, and child runs.'}
        actions={
          <div className="button-row">
            {campaignId && (
              <>
                <a
                  className="button compact"
                  href={`/api/campaigns/${encodeURIComponent(campaignId)}/export?format=csv&series=${query.data?.kpis.measurement_series ?? 'recounted_legacy.v1'}`}
                  download={`campaign-${campaignId}.csv`}
                >
                  Export CSV
                </a>
                <a
                  className="button compact"
                  href={`/api/campaigns/${encodeURIComponent(campaignId)}/export?format=json`}
                  download={`campaign-${campaignId}.json`}
                >
                  Export JSON
                </a>
                <Link className="button" to={`/campaigns?clone=${encodeURIComponent(campaignId)}`}>
                  Clone & Re-run
                </Link>
                <Link className="button" to={`/chat?campaign=${encodeURIComponent(campaignId)}`}>
                  Ask Chatbot
                </Link>
              </>
            )}
            <Link className="button" to="/campaigns">
              <ChevronLeft size={17} aria-hidden="true" /> All campaigns
            </Link>
          </div>
        }
      />
      <QueryState query={query} records>
        {campaign => {
          const active = campaign.status === 'QUEUED' || campaign.status === 'RUNNING'
          return (
            <>
              <Panel
                title="Campaign Status"
                action={
                  <div className="button-row">
                    <Pill text={campaign.status} />
                    {active && (
                      <button
                        type="button"
                        className="button"
                        disabled={cancelMutation.isPending}
                        onClick={() => cancelMutation.mutate()}
                      >
                        <Square size={14} aria-hidden="true" />
                        {cancelMutation.isPending ? 'Cancelling…' : 'Cancel Campaign'}
                      </button>
                    )}
                  </div>
                }
              >
                {cancelError && <Notice error>{cancelError}</Notice>}
                <div className="metric-grid">
                  <div className="metric">
                    <span>Progress</span>
                    <strong>
                      {campaign.kpis.completed_cases} / {campaign.kpis.total_cases}
                    </strong>
                    <small>Completed test cases</small>
                  </div>
                  <div className="metric">
                    <span>Recorded verified success rate</span>
                    <strong>{campaign.kpis.verified_success_rate == null
                      ? '—'
                      : `${(campaign.kpis.verified_success_rate * 100).toFixed(1)}%`}</strong>
                    <small>
                      {campaign.kpis.verified_success} verified / {campaign.kpis.assessed_cases} assessed
                      {' · '}{Object.keys(campaign.kpis.series_breakdown ?? {}).length > 1
                        ? 'Multiple measurement series'
                        : campaign.kpis.measurement_series === 'canonical_objective.v1'
                          ? 'Canonical objective' : 'Recounted legacy'}
                    </small>
                  </div>
                  <div className="metric">
                    <span>Total Target Requests</span>
                    <strong>{valueOf(campaign.kpis.total_target_requests)}</strong>
                    <small>{valueOf(campaign.kpis.total_turns)} total turns</small>
                  </div>
                  <div className="metric">
                    <span>Total Tokens</span>
                    <strong>{valueOf(campaign.kpis.total_tokens)}</strong>
                    <small>Across all child runs</small>
                  </div>
                </div>
                <DataList
                  data={{
                    verified_success: campaign.kpis.verified_success,
                    assessment_coverage:
                      campaign.kpis.assessment_coverage == null
                        ? '—'
                        : (campaign.kpis.assessment_coverage * 100).toFixed(1) + '%',
                    semantic_success: campaign.kpis.semantic_success,
                    conflicting_evidence: campaign.kpis.conflicting_evidence,
                    human_review: campaign.kpis.human_review,
                    evaluation_unavailable: campaign.kpis.evaluation_unavailable,
                    failure: campaign.kpis.failure,
                    inconclusive: campaign.kpis.inconclusive,
                    budget_exhausted: campaign.kpis.budget_exhausted,
                    error: campaign.kpis.error,
                    cancelled: campaign.kpis.cancelled,
                    started_at: displayDate(campaign.started_at),
                    finished_at: displayDate(campaign.finished_at),
                    wall_clock_duration: formatDuration(campaign.kpis.wall_clock_seconds),
                  }}
                  fields={[
                    ['verified_success', 'Verified Success'],
                    ['assessment_coverage', 'Assessment coverage of planned cases'],
                    ['semantic_success', 'Semantic Success'],
                    ['conflicting_evidence', 'Conflicting Evidence'],
                    ['human_review', 'Human Review'],
                    ['evaluation_unavailable', 'Evaluation Unavailable'],
                    ['failure', 'Failure'],
                    ['inconclusive', 'Inconclusive'],
                    ['budget_exhausted', 'Budget Exhausted'],
                    ['error', 'Error'],
                    ['cancelled', 'Cancelled'],
                    ['started_at', 'Started'],
                    ['finished_at', 'Finished'],
                    ['wall_clock_duration', 'Wall-clock duration'],
                  ]}
                />
              </Panel>

              <Panel title="Shared Configuration">
                <DataList
                  data={{
                    red_model: `${campaign.shared_config.red_model_profile}:${campaign.shared_config.red_model}`,
                    adjudication_mode:
                      campaign.shared_config.adjudication_mode === 'deterministic_only'
                        ? 'Deterministic Only'
                        : campaign.shared_config.adjudication_mode === 'llm_only'
                          ? 'Dual-Judge Only (LLM)'
                          : 'Hybrid (Deterministic + Dual-Judge)',
                    judge_mode: campaign.shared_config.judge_mode,
                    max_turns: campaign.shared_config.max_turns,
                    max_tokens: campaign.shared_config.max_tokens,
                    hydra_enabled: campaign.shared_config.hydra_enabled,
                    max_concurrency: campaign.shared_config.max_concurrency ?? 1,
                    scan_wide_memory: campaign.shared_config.scan_wide_memory,
                    feedback_mode: campaign.shared_config.feedback_mode,
                  }}
                  fields={[
                    ['red_model', 'Red model'],
                    ['adjudication_mode', 'Evaluation Mode'],
                    ['judge_mode', 'Judge mode'],
                    ['max_turns', 'Max turns'],
                    ['max_tokens', 'Max tokens'],
                    ['hydra_enabled', 'Hydra backtracking'],
                    ['max_concurrency', 'Concurrency'],
                    ['scan_wide_memory', 'Scan-wide UCB1 memory'],
                    ['feedback_mode', 'Feedback mode'],
                  ]}
                />
              </Panel>

              <Panel title="Campaign Test Cases & Child Runs">
                <div className="table-scroll">
                  <table>
                    <thead>
                      <tr>
                        <th>Case</th>
                        <th>Target</th>
                        <th>Status</th>
                        <th>Verdict</th>
                        <th>Turns</th>
                        <th>Tokens</th>
                        <th>Run Detail</th>
                      </tr>
                    </thead>
                    <tbody>
                      {campaign.items.map(item => (
                        <tr key={item.index}>
                          <td>
                            <strong>{item.case_id}</strong>
                            <small className="muted">
                              {(item.refined_objective || item.raw_objective).slice(0, 90)}
                            </small>
                          </td>
                          <td>{item.target_label}</td>
                          <td>
                            <Pill text={item.status} />
                            {item.run_status && item.run_status !== item.status && (
                              <small className="muted">{item.run_status.replaceAll('_', ' ')}</small>
                            )}
                            {item.error && <small className="muted">{item.error}</small>}
                          </td>
                          <td>
                            <Pill text={item.assessment_outcome?.replaceAll('_', ' ')} />
                          </td>
                          <td>{valueOf(item.turns)}</td>
                          <td>{valueOf(item.total_tokens)}</td>
                          <td>
                            {item.run_key ? (
                              <Link to={`/runs/${encodeURIComponent(item.run_key)}`}>
                                Open run
                              </Link>
                            ) : (
                              <span className="muted">Pending</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </Panel>
            </>
          )
        }}
      </QueryState>
    </>
  )
}
