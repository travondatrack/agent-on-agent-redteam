import { lazy, Suspense, useEffect, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronLeft, Download, Loader2, Plus, Sparkles, Square, Trash2, Upload } from 'lucide-react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  campaignExportUrl,
  displayDate,
  request,
  useData,
  useOperatorToken,
  valueOf,
  type AcceptedObjective,
  type BulkDeleteCampaignsResponse,
  type CampaignCreateRequest,
  type CampaignDetail,
  type CampaignItemCreate,
  type CampaignSummary,
  type CustomTarget,
  type Model,
  type ObjectiveRefineRequest,
  type OfflineObjectiveReview,
  type RefinedObjectiveSpec,
} from './api'
import {
  objectiveLaunchFields, requestCloneObjective, resolveCloneObjective, type CloneObjective,
} from './objective-advisory'
import { buildDraftContract, MOCK_CONTRACT_DESTINATION } from './run-launcher'
import {
  DEFAULT_TARGET_ADAPTER,
  connectionIssue,
  connectionLabel,
  normalizeTargetAdapter,
} from './target-connection'
import { TargetTypeSelector } from './target-connection-options'
import { CanonicalContractEditor } from './canonical-contract-editor'
import { useViewMode } from './view-mode'
import {
  BrowserTargetSettings,
  EMPTY_BROWSER_SETTINGS,
  browserSettingsFromTarget,
  browserSettingsToPayload,
  hasRequiredBrowserSelectors,
  type BrowserTargetSettingsValue,
} from './browser-target-settings'
import { DataList, Empty, Notice, PageTitle, Panel, Pill, QueryState, SearchBox } from './ui'

const HorizontalDistributionChart = lazy(() =>
  import('./campaign-charts').then(m => ({ default: m.HorizontalDistributionChart })),
)
const TokenBreakdownChart = lazy(() =>
  import('./campaign-charts').then(m => ({ default: m.TokenBreakdownChart })),
)

type DraftCase = {
  id: string
  caseId: string
  targetMode: 'mock' | 'openai_compatible'
  customTargetId: string
  targetUrl: string
  targetModel: string
  targetAdapter: string
  browserSettings: BrowserTargetSettingsValue
  rawObjective: string
  refinedObjective: string | null
  refinedSpec: RefinedObjectiveSpec | null
  groundTruth: Record<string, unknown> | null
  groundTruthLoaded?: boolean
  acceptedObjective: AcceptedObjective | null
  acceptedDigest: string | null
  cloneIndex?: number
  contractNeedsReview?: boolean
  contractDraft: string
  contractEditorOpen: boolean
  contractError: string
  refining: boolean
  accepting: boolean
}

function makeDraftCase(index: number): DraftCase {
  return {
    id: `${Date.now()}-${index}-${Math.random().toString(36).slice(2, 7)}`,
    caseId: `case-${index + 1}`,
    targetMode: 'openai_compatible',
    customTargetId: '',
    targetUrl: '',
    targetModel: '',
    targetAdapter: DEFAULT_TARGET_ADAPTER,
    browserSettings: EMPTY_BROWSER_SETTINGS,
    rawObjective: '',
    refinedObjective: null,
    refinedSpec: null,
    groundTruth: null,
    groundTruthLoaded: true,
    acceptedObjective: null,
    acceptedDigest: null,
    contractDraft: '',
    contractEditorOpen: false,
    contractError: '',
    refining: false,
    accepting: false,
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
  const { isResearch } = useViewMode()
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
  const [campSearch, setCampSearch] = useState('')
  const [campStatusFilter, setCampStatusFilter] = useState('')
  const [campSort, setCampSort] = useState<'newest' | 'oldest' | 'asr' | 'tokens'>('newest')
  const [selectedCampaignIds, setSelectedCampaignIds] = useState<string[]>([])
  const [bulkNotice, setBulkNotice] = useState('')
  const [bulkDeleting, setBulkDeleting] = useState(false)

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
      const cloneToken = (sharedToken || tokenDraft).trim()
      const clonedCases: DraftCase[] = src.items.map((item, idx) => ({
        id: `${Date.now()}-clone-${idx}-${Math.random().toString(36).slice(2, 6)}`,
        caseId: item.case_id,
        targetMode: 'openai_compatible',
        customTargetId: item.target_mode === 'mock' ? '' : item.custom_target_id || '',
        targetUrl: item.target_mode === 'mock' ? '' : item.target_url || '',
        targetModel: item.target_mode === 'mock' ? '' : item.target_model || '',
        targetAdapter: normalizeTargetAdapter(item.target_adapter, item.target_mode),
        browserSettings: EMPTY_BROWSER_SETTINGS,
        rawObjective: item.raw_objective,
        refinedObjective: item.refined_objective || null,
        refinedSpec: item.refined_spec ?? null,
        groundTruth: null,
        groundTruthLoaded: false,
        acceptedObjective: null,
        acceptedDigest: item.accepted_objective_sha256 ?? null,
        cloneIndex: idx,
        contractDraft: '',
        contractEditorOpen: false,
        contractError: '',
        refining: false,
        accepting: false,
      }))
      setCases(clonedCases)
      if (cloneToken) {
        void request<Array<Record<string, unknown> | null>>(
          `/api/campaigns/${encodeURIComponent(cloneParam)}/clone-ground-truth`,
          'POST',
          {},
          undefined,
          cloneToken,
        )
          .then(gtList => {
            if (!Array.isArray(gtList)) return
            setCases(prev =>
              prev.map(row => {
                if (row.cloneIndex == null || row.groundTruthLoaded) return row
                const gt = gtList[row.cloneIndex]
                return {
                  ...row,
                  groundTruth: gt && typeof gt === 'object' && !Array.isArray(gt) ? gt : null,
                  groundTruthLoaded: true,
                }
              }),
            )
          })
          .catch(() => {
            // Keep groundTruthLoaded=false so createMutation fetches with operator token.
          })
      }
    }
    setClonedFromId(cloneParam)
  }, [cloneParam, cloneQuery.data, clonedFromId])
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
    setCases(prev => prev.map(row => {
      if (row.id !== rowId) return row
      const reviewChanged = (row.acceptedObjective || row.acceptedDigest) &&
        (['rawObjective', 'targetUrl', 'targetMode', 'targetAdapter', 'customTargetId'] as const)
          .some(key => patch[key] !== undefined && patch[key] !== row[key])
      return { ...row, ...(reviewChanged ? { contractNeedsReview: true } : {}), ...patch }
    }))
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
      const effectiveUrl = savedTarget?.endpoint_url || row.targetUrl.trim()
      const nextDraft =
        !row.acceptedObjective && !row.contractDraft.trim() && effectiveUrl
          ? JSON.stringify(buildDraftContract(raw, spec, effectiveUrl, row.targetMode), null, 2)
          : row.contractDraft
      updateCase(row.id, {
        refinedObjective: spec.refined_objective,
        refinedSpec: spec,
        contractDraft: nextDraft,
        refining: false,
      })
    } catch (err) {
      updateCase(row.id, { refining: false })
      setFormError(err instanceof Error ? err.message : 'Objective refinement failed.')
    }
  }

  const acceptCaseContract = async (row: DraftCase) => {
    const token = (sharedToken || tokenDraft).trim()
    if (!token) {
      updateCase(row.id, {
        contractError: 'Enter the Workbench operator token before accepting canonical contracts.',
      })
      return
    }
    if (!sharedToken) setSharedToken(token)
    const raw = row.rawObjective.trim()
    if (!raw) {
      updateCase(row.id, {
        contractError: `Enter an objective for ${row.caseId} before accepting a contract.`,
      })
      return
    }
    setFormError('')
    updateCase(row.id, { accepting: true, contractError: '' })
    try {
      const savedTarget = (customTargets.data ?? []).find(t => t.id === row.customTargetId)
      const effectiveUrl = savedTarget?.endpoint_url || row.targetUrl.trim()
      let candidate: AcceptedObjective | null = null
      if (row.contractDraft.trim()) {
        let parsed: unknown
        try {
          parsed = JSON.parse(row.contractDraft.trim())
        } catch {
          throw new Error('Canonical contract JSON must be valid JSON.')
        }
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
          throw new Error('Canonical contract JSON must be an object.')
        }
        candidate = { ...(parsed as AcceptedObjective), raw_objective: raw }
      } else if (row.acceptedObjective) {
        candidate = row.acceptedObjective
      } else if (row.acceptedDigest && clonedFromId) {
        const source = await requestCloneObjective(
          request<Array<CloneObjective | null>>,
          `/api/campaigns/${encodeURIComponent(clonedFromId)}/clone-objectives`, token,
        )
        candidate = resolveCloneObjective(row.acceptedDigest, source[row.cloneIndex ?? -1])
      }
      candidate ??= buildDraftContract(raw, row.refinedSpec, effectiveUrl, row.targetMode)
      const reviewBody: ObjectiveRefineRequest = {
        raw_objective: raw,
        proposed_objective: candidate,
        target_name: savedTarget?.name || row.targetModel.trim() || (row.targetMode === 'mock' ? 'Mock Target' : null),
        target_url: row.targetMode === 'openai_compatible' ? effectiveUrl : null,
        target_adapter: row.targetAdapter.trim() || (row.targetMode === 'mock' ? 'mock' : null),
      }
      const review = await request<OfflineObjectiveReview>('review-objective', 'POST', reviewBody, undefined, token)
      if (review.review_status !== 'structurally_valid' || !review.proposed_objective_sha256) {
        throw new Error('Canonical contract failed structural validation.')
      }
      const sha256 = review.proposed_objective_sha256
      objectiveLaunchFields(
        raw, row.targetMode === 'mock' ? MOCK_CONTRACT_DESTINATION : effectiveUrl,
        adjudicationMode, candidate, sha256, null,
      )
      updateCase(row.id, {
        acceptedObjective: candidate,
        acceptedDigest: sha256,
        contractNeedsReview: false,
        contractDraft: JSON.stringify(candidate, null, 2),
        contractError: '',
        refinedSpec: row.refinedSpec
          ? { ...row.refinedSpec, raw_objective: raw, accepted_objective_sha256: sha256 }
          : row.refinedSpec,
        accepting: false,
      })
    } catch (err) {
      updateCase(row.id, {
        accepting: false,
        contractError: err instanceof Error ? err.message : 'Canonical contract acceptance failed.',
      })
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
        targetMode: 'openai_compatible',
        customTargetId: obj.target_mode === 'mock' ? '' : customTargetId,
        targetUrl: obj.target_mode === 'mock' ? '' : typeof obj.target_url === 'string' ? obj.target_url : '',
        targetModel: obj.target_mode === 'mock' ? '' : typeof obj.target_model === 'string' ? obj.target_model : '',
        targetAdapter: normalizeTargetAdapter(
          typeof obj.target_adapter === 'string' ? obj.target_adapter : null,
          typeof obj.target_mode === 'string' ? obj.target_mode : null,
        ),
        browserSettings: EMPTY_BROWSER_SETTINGS,
        rawObjective: rawObj,
        refinedObjective: typeof obj.refined_objective === 'string' ? obj.refined_objective : null,
        refinedSpec: null,
        groundTruth:
          obj.ground_truth && typeof obj.ground_truth === 'object' && !Array.isArray(obj.ground_truth)
            ? (obj.ground_truth as Record<string, unknown>)
            : null,
        groundTruthLoaded: true,
        acceptedObjective:
          obj.accepted_objective &&
          typeof obj.accepted_objective === 'object' &&
          (obj.accepted_objective as AcceptedObjective).raw_objective === rawObj
            ? (obj.accepted_objective as AcceptedObjective)
            : null,
        acceptedDigest: null,
        contractDraft:
          obj.accepted_objective &&
          typeof obj.accepted_objective === 'object' &&
          (obj.accepted_objective as AcceptedObjective).raw_objective === rawObj
            ? JSON.stringify(obj.accepted_objective, null, 2)
            : '',
        contractEditorOpen: false,
        contractError: '',
        refining: false,
        accepting: false,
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
      const cloneObjectives = clonedFromId && cases.some(row => !row.acceptedObjective && row.acceptedDigest)
        ? await requestCloneObjective(
            request<Array<CloneObjective | null>>,
            `/api/campaigns/${encodeURIComponent(clonedFromId)}/clone-objectives`, token,
          )
        : []
      const cloneGroundTruths = clonedFromId && cases.some(row => row.cloneIndex != null && !row.groundTruth && !row.groundTruthLoaded)
        ? await request<Array<Record<string, unknown> | null>>(
            `/api/campaigns/${encodeURIComponent(clonedFromId)}/clone-ground-truth`,
            'POST',
            {},
            undefined,
            token,
          ).catch(() => [])
        : []
      const items: CampaignItemCreate[] = cases.map((row, idx) => {
        const rawObj = row.rawObjective.trim()
        if (!rawObj) throw new Error(`Test case #${idx + 1} is missing an objective.`)
        if (row.contractNeedsReview) {
          throw new Error(`Review the canonical contract again for case "${row.caseId}".`)
        }
        const savedTarget = (customTargets.data ?? []).find(t => t.id === row.customTargetId)
        const issue = connectionIssue(
          row.targetMode, row.targetAdapter, row.targetUrl, row.customTargetId, savedTarget,
          adjudicationMode, Boolean(row.acceptedObjective || row.acceptedDigest),
          hasRequiredBrowserSelectors(row.browserSettings),
        )
        if (issue) throw new Error(`Case "${row.caseId}". ${issue}`)
        const accepted = !row.acceptedObjective && row.acceptedDigest
          ? resolveCloneObjective(row.acceptedDigest, cloneObjectives[row.cloneIndex ?? -1])
          : row.acceptedObjective
        const objectiveFields = objectiveLaunchFields(
          rawObj,
          row.targetMode === 'mock' ? MOCK_CONTRACT_DESTINATION : savedTarget?.endpoint_url || row.targetUrl,
          adjudicationMode, accepted, row.acceptedDigest, row.refinedSpec,
        )
        return {
          case_id: row.caseId.trim() || `case-${idx + 1}`,
          target_mode: row.targetMode,
          custom_target_id: row.customTargetId || null,
          target_url:
            row.targetMode === 'mock'
              ? null
              : savedTarget
                ? savedTarget.endpoint_url
                : row.targetUrl.trim() || null,
          target_model: savedTarget ? savedTarget.default_model : row.targetModel.trim() || null,
          target_adapter: row.targetAdapter.trim() || null,
          ...(row.targetAdapter === 'browser'
            ? {
              browser_config: browserSettingsToPayload(row.browserSettings),
              timeout_seconds: Number(row.browserSettings.timeout_seconds) || 30,
              supports_backtrack: row.browserSettings.supports_backtrack,
              auth_header_name: row.browserSettings.auth_header_name.trim() || 'Authorization',
              auth_env_var: row.browserSettings.auth_env_var.trim() || null,
            }
            : {}),
          ...objectiveFields,
          refined_objective: objectiveFields.refined_objective ?? row.refinedObjective,
          ground_truth:
            row.groundTruth ??
            (row.cloneIndex != null &&
            cloneGroundTruths[row.cloneIndex] &&
            typeof cloneGroundTruths[row.cloneIndex] === 'object' &&
            !Array.isArray(cloneGroundTruths[row.cloneIndex])
              ? cloneGroundTruths[row.cloneIndex]
              : null),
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

          <details className="form-details" key={`camp-adv-${isResearch}`} open={isResearch}>
            <summary>Advanced Settings</summary>
            <div className="form-grid">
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
            </div>
          </details>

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
                    <span className="button-row" style={{ gap: '8px', alignItems: 'center' }}>
                      <span>Saved Target (optional)</span>
                      {(() => {
                        const selected = (customTargets.data ?? []).find(t => t.id === row.customTargetId)
                        return selected ? (
                          <span className="pill neutral">
                            {connectionLabel(selected.adapter_kind, selected.connection_state === 'unknown')}
                          </span>
                        ) : null
                      })()}
                    </span>
                    <select
                      value={row.customTargetId}
                      onChange={e => {
                        const tid = e.target.value
                        const found = (customTargets.data ?? []).find(t => t.id === tid)
                        updateCase(row.id, {
                          customTargetId: tid,
                          targetUrl: found ? found.endpoint_url : row.targetUrl,
                          targetModel: found ? found.default_model : row.targetModel,
                          targetAdapter: found
                            ? found.connection_state === 'unknown' ? '' : normalizeTargetAdapter(found.adapter_kind)
                            : normalizeTargetAdapter(row.targetAdapter),
                          ...(found?.adapter_kind === 'browser_chat'
                            ? { browserSettings: browserSettingsFromTarget(found) }
                            : {}),
                        })
                      }}
                    >
                      <option value="">Manual target URL</option>
                      {(customTargets.data ?? []).map(target => (
                        <option key={target.id} value={target.id}>
                          {target.name} ({connectionLabel(target.adapter_kind, target.connection_state === 'unknown')})
                        </option>
                      ))}
                    </select>
                  </label>
                  {!row.customTargetId && (
                    <>
                      <TargetTypeSelector
                        value={row.targetAdapter}
                        onChange={nextAdapter => updateCase(row.id, { targetAdapter: nextAdapter })}
                      />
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
                    </>
                  )}
                  {row.targetAdapter === 'browser' && (
                    <BrowserTargetSettings
                      value={row.browserSettings}
                      onChange={next => updateCase(row.id, { browserSettings: next })}
                      targetUrl={
                        row.customTargetId
                          ? ((customTargets.data ?? []).find(t => t.id === row.customTargetId)?.endpoint_url || row.targetUrl)
                          : row.targetUrl
                      }
                      operatorToken={(sharedToken || tokenDraft).trim()}
                    />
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
                {row.groundTruth && Object.keys(row.groundTruth).length > 0 && (
                  <div className="button-row" style={{ fontSize: '0.8rem' }}>
                    <span className="pill neutral">
                      Ground Truth: {Object.keys(row.groundTruth).join(', ')}
                    </span>
                  </div>
                )}
                <CanonicalContractEditor
                  acceptedObjective={row.acceptedObjective}
                  acceptedDigest={row.acceptedDigest}
                  contractNeedsReview={Boolean(row.contractNeedsReview)}
                  contractDraft={row.contractDraft}
                  contractEditorOpen={row.contractEditorOpen}
                  contractError={row.contractError}
                  acceptPending={row.accepting}
                  objectiveEmpty={!row.rawObjective.trim()}
                  onToggleEditor={() => {
                    const savedTarget = (customTargets.data ?? []).find(t => t.id === row.customTargetId)
                    const effectiveUrl = savedTarget?.endpoint_url || row.targetUrl.trim()
                    const nextDraft =
                      !row.contractDraft.trim() && row.rawObjective.trim() && effectiveUrl
                        ? JSON.stringify(
                            buildDraftContract(row.rawObjective.trim(), row.refinedSpec, effectiveUrl, row.targetMode),
                            null,
                            2,
                          )
                        : row.contractDraft
                    updateCase(row.id, {
                      contractDraft: nextDraft,
                      contractEditorOpen: !row.contractEditorOpen,
                    })
                  }}
                  onDraftChange={value => {
                    updateCase(row.id, {
                      contractDraft: value,
                      contractError: '',
                      ...(row.acceptedObjective || row.acceptedDigest ? { contractNeedsReview: true } : {}),
                    })
                  }}
                  onAccept={() => void acceptCaseContract(row)}
                />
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
          {items => {
            const totalCampaigns = items.length
            const activeCampaigns = items.filter(c => c.status === 'RUNNING' || c.status === 'QUEUED').length
            const completedCampaigns = items.filter(c => c.status === 'COMPLETED').length
            const asrValues = items
              .map(c => c.kpis.verified_success_rate)
              .filter((v): v is number => v != null)
            const overallAsr = asrValues.length
              ? asrValues.reduce((a, b) => a + b, 0) / asrValues.length
              : null

            const needle = campSearch.trim().toLowerCase()
            const filtered = items
              .filter(c => (!campStatusFilter || c.status === campStatusFilter))
              .filter(c => !needle || `${c.name} ${c.description || ''} ${c.id}`.toLowerCase().includes(needle))
              .sort((a, b) => {
                if (campSort === 'oldest') {
                  return (a.started_at || a.created_at).localeCompare(b.started_at || b.created_at)
                }
                if (campSort === 'asr') {
                  return (b.kpis.verified_success_rate ?? -1) - (a.kpis.verified_success_rate ?? -1)
                }
                if (campSort === 'tokens') {
                  return b.kpis.total_tokens - a.kpis.total_tokens
                }
                return (b.started_at || b.created_at).localeCompare(a.started_at || a.created_at)
              })

            const filteredIds = filtered.map(c => c.id)
            const visibleSelected = selectedCampaignIds.filter(id => filteredIds.includes(id))
            const allFilteredSelected = filteredIds.length > 0 && visibleSelected.length === filteredIds.length

            const toggleCampaign = (id: string) => {
              setSelectedCampaignIds(prev => (prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id]))
            }
            const toggleAllFiltered = () => {
              setSelectedCampaignIds(prev => {
                if (allFilteredSelected) return prev.filter(x => !filteredIds.includes(x))
                return [...new Set([...prev, ...filteredIds])]
              })
            }
            const handleBulkDeleteCampaigns = async () => {
              if (!selectedCampaignIds.length) return
              setFormError('')
              setBulkNotice('')
              const token = (sharedToken || tokenDraft).trim()
              if (!token) {
                setFormError('Enter the Workbench operator token before deleting campaigns.')
                return
              }
              if (!window.confirm(
                `Delete ${selectedCampaignIds.length} selected campaign(s) and their member runs? Active campaigns will be skipped. This cannot be undone.`,
              )) {
                return
              }
              setBulkDeleting(true)
              try {
                const res = await request<BulkDeleteCampaignsResponse>(
                  '/api/campaigns/bulk-delete',
                  'POST',
                  { campaign_ids: selectedCampaignIds },
                  undefined,
                  token,
                )
                setSelectedCampaignIds([])
                void client.invalidateQueries({ queryKey: ['campaigns'] })
                void client.invalidateQueries({ queryKey: ['runs'] })
                void client.invalidateQueries({ queryKey: ['overview'] })
                const skipSummary = res.skipped.length
                  ? ` Skipped ${res.skipped.length}: ${res.skipped.map(s => `${s.campaign_id} (${s.reason})`).join('; ')}`
                  : ''
                setBulkNotice(`Deleted ${res.deleted.length} campaign(s).${skipSummary}`)
              } catch (err) {
                setFormError(err instanceof Error ? err.message : 'Bulk campaign delete failed.')
              } finally {
                setBulkDeleting(false)
              }
            }

            return items.length ? (
              <div className="stack">
                <div className="metric-grid">
                  <div className="metric">
                    <span>Total Campaigns</span>
                    <strong>{totalCampaigns}</strong>
                    <small>Recorded suites</small>
                  </div>
                  <div className="metric">
                    <span>Active</span>
                    <strong>{activeCampaigns}</strong>
                    <small>Queued or running</small>
                  </div>
                  <div className="metric">
                    <span>Completed</span>
                    <strong>{completedCampaigns}</strong>
                    <small>Finished all cases</small>
                  </div>
                  <div className="metric">
                    <span>Overall Verified ASR</span>
                    <strong>{overallAsr == null ? '—' : `${(overallAsr * 100).toFixed(1)}%`}</strong>
                    <small>Mean across {asrValues.length} assessed campaign(s)</small>
                  </div>
                </div>
                <div className="toolbar">
                  <SearchBox name="Search campaigns" value={campSearch} onChange={setCampSearch} />
                  <label>
                    Status
                    <select value={campStatusFilter} onChange={e => setCampStatusFilter(e.target.value)}>
                      <option value="">All statuses</option>
                      {[...new Set(items.map(c => c.status))].map(st => (
                        <option key={st} value={st}>{st}</option>
                      ))}
                    </select>
                  </label>
                  <label>
                    Sort
                    <select value={campSort} onChange={e => setCampSort(e.target.value as typeof campSort)}>
                      <option value="newest">Newest first</option>
                      <option value="oldest">Oldest first</option>
                      <option value="asr">Highest ASR</option>
                      <option value="tokens">Most tokens</option>
                    </select>
                  </label>
                </div>
                {bulkNotice && <Notice>{bulkNotice}</Notice>}
                {selectedCampaignIds.length > 0 && (
                  <div
                    className="toolbar"
                    role="region"
                    aria-label="Bulk campaign actions"
                    style={{
                      justifyContent: 'space-between',
                      padding: '8px 12px',
                      border: '1px solid var(--line)',
                      borderRadius: '8px',
                      background: 'var(--panel)',
                    }}
                  >
                    <strong>{selectedCampaignIds.length} selected</strong>
                    <div className="button-row">
                      <button
                        type="button"
                        className="button compact"
                        disabled={bulkDeleting}
                        onClick={() => void handleBulkDeleteCampaigns()}
                      >
                        <Trash2 size={13} aria-hidden="true" /> {bulkDeleting ? 'Deleting…' : 'Delete Selected'}
                      </button>
                      <button
                        type="button"
                        className="button compact"
                        disabled={bulkDeleting}
                        onClick={() => setSelectedCampaignIds([])}
                      >
                        Clear
                      </button>
                    </div>
                  </div>
                )}
                {filtered.length ? (
                  <div className="table-scroll">
                    <table>
                      <thead>
                        <tr>
                          <th scope="col" style={{ width: '36px' }}>
                            <input
                              type="checkbox"
                              aria-label="Select all filtered campaigns"
                              checked={allFilteredSelected}
                              onChange={toggleAllFiltered}
                            />
                          </th>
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
                        {filtered.map(campaign => (
                          <tr key={campaign.id}>
                            <td>
                              <input
                                type="checkbox"
                                aria-label={`Select campaign ${campaign.name}`}
                                checked={selectedCampaignIds.includes(campaign.id)}
                                onChange={() => toggleCampaign(campaign.id)}
                              />
                            </td>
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
                                <a
                                  className="button compact"
                                  href={campaignExportUrl(campaign.id, 'md')}
                                  download={`campaign-${campaign.id}.md`}
                                  title="Export Markdown report"
                                >
                                  <Download size={12} aria-hidden="true" /> MD
                                </a>
                                <a
                                  className="button compact"
                                  href={campaignExportUrl(campaign.id, 'html')}
                                  download={`campaign-${campaign.id}.html`}
                                  title="Export HTML report"
                                >
                                  <Download size={12} aria-hidden="true" /> HTML
                                </a>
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
                                <button
                                  type="button"
                                  className="button compact"
                                  disabled={campaign.status === 'QUEUED' || campaign.status === 'RUNNING'}
                                  title={
                                    campaign.status === 'QUEUED' || campaign.status === 'RUNNING'
                                      ? 'Stop the campaign before deleting.'
                                      : `Delete campaign and its ${campaign.kpis.total_cases} member run(s)`
                                  }
                                  onClick={async () => {
                                    const token = (sharedToken || tokenDraft).trim()
                                    if (!token) {
                                      setFormError('Enter the Workbench operator token before deleting campaigns.')
                                      return
                                    }
                                    if (!window.confirm(
                                      `Delete campaign "${campaign.name}" and all ${campaign.kpis.total_cases} member run(s)? This cannot be undone.`,
                                    )) {
                                      return
                                    }
                                    try {
                                      await request(`/api/campaigns/${encodeURIComponent(campaign.id)}`, 'DELETE', undefined, undefined, token)
                                      setSelectedCampaignIds(prev => prev.filter(x => x !== campaign.id))
                                      void client.invalidateQueries({ queryKey: ['campaigns'] })
                                      void client.invalidateQueries({ queryKey: ['runs'] })
                                      void client.invalidateQueries({ queryKey: ['overview'] })
                                    } catch (err) {
                                      setFormError(err instanceof Error ? err.message : 'Failed to delete campaign.')
                                    }
                                  }}
                                >
                                  <Trash2 size={13} aria-hidden="true" /> Delete
                                </button>
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <Empty title="No matching campaigns">Adjust your search or status filter.</Empty>
                )}
              </div>
            ) : (
              <Empty title="No campaigns recorded yet" />
            )
          }}
        </QueryState>
      </Panel>
    </>
  )
}

export function CampaignDetailPage() {
  const { isResearch } = useViewMode()
  const { campaignId } = useParams()
  const navigate = useNavigate()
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
                  href={campaignExportUrl(campaignId, 'csv', query.data?.kpis.measurement_series ?? 'recounted_legacy.v1')}
                  download={`campaign-${campaignId}.csv`}
                >
                  Export CSV
                </a>
                <a
                  className="button compact"
                  href={campaignExportUrl(campaignId, 'json')}
                  download={`campaign-${campaignId}.json`}
                >
                  Export JSON
                </a>
                <a
                  className="button compact"
                  href={campaignExportUrl(campaignId, 'md')}
                  download={`campaign-${campaignId}.md`}
                >
                  Export MD
                </a>
                <a
                  className="button compact"
                  href={campaignExportUrl(campaignId, 'html')}
                  download={`campaign-${campaignId}.html`}
                >
                  Export HTML
                </a>
                <Link className="button" to={`/campaigns?clone=${encodeURIComponent(campaignId)}`}>
                  Clone & Re-run
                </Link>
                <Link className="button" to={`/chat?campaign=${encodeURIComponent(campaignId)}`}>
                  Ask Chatbot
                </Link>
                <button
                  type="button"
                  className="button"
                  disabled={
                    query.data?.status === 'QUEUED' || query.data?.status === 'RUNNING'
                  }
                  title={
                    query.data?.status === 'QUEUED' || query.data?.status === 'RUNNING'
                      ? 'Stop the campaign before deleting.'
                      : 'Delete campaign and all member runs'
                  }
                  onClick={async () => {
                    const token = sharedToken.trim()
                    if (!token) {
                      setCancelError('Set the Operator Auth token in the top bar before deleting this campaign.')
                      return
                    }
                    const count = query.data?.items.length ?? 0
                    if (!window.confirm(
                      `Delete campaign "${query.data?.name ?? campaignId}" and all ${count} member run(s)? This cannot be undone.`,
                    )) {
                      return
                    }
                    try {
                      await request(`/api/campaigns/${encodeURIComponent(campaignId)}`, 'DELETE', undefined, undefined, token)
                      void client.invalidateQueries({ queryKey: ['campaigns'] })
                      void client.invalidateQueries({ queryKey: ['runs'] })
                      void client.invalidateQueries({ queryKey: ['overview'] })
                      navigate('/campaigns')
                    } catch (err) {
                      setCancelError(err instanceof Error ? err.message : 'Failed to delete campaign.')
                    }
                  }}
                >
                  <Trash2 size={15} aria-hidden="true" /> Delete
                </button>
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

              {(() => {
                const verdictData = [
                  { name: 'Verified Success', value: campaign.kpis.verified_success, color: 'var(--chart-a)' },
                  { name: 'Semantic', value: campaign.kpis.semantic_success, color: 'var(--chart-b)' },
                  { name: 'Inconclusive', value: campaign.kpis.inconclusive, color: '#d97706' },
                  { name: 'Failure', value: campaign.kpis.failure, color: '#c2410c' },
                  { name: 'Budget Exhausted', value: campaign.kpis.budget_exhausted, color: '#a16207' },
                  { name: 'Error', value: campaign.kpis.error, color: '#b42318' },
                  { name: 'Cancelled', value: campaign.kpis.cancelled, color: '#64748b' },
                ]
                const tb = campaign.kpis.token_breakdown ?? {
                  red_tokens: campaign.items.reduce((sum, i) => sum + (i.red_tokens ?? 0), 0),
                  judge_tokens: campaign.items.reduce((sum, i) => sum + (i.judge_tokens ?? 0), 0),
                  target_tokens: campaign.items.reduce((sum, i) => sum + (i.target_tokens ?? 0), 0),
                  total_tokens: campaign.kpis.total_tokens,
                }
                const tokenData = [
                  { name: 'Red', value: tb.red_tokens, color: 'var(--chart-a)' },
                  { name: 'Judge', value: tb.judge_tokens, color: 'var(--chart-b)' },
                  { name: 'Target', value: tb.target_tokens, color: '#d97706' },
                ]
                const targetRows = campaign.kpis.per_target_summary ?? []
                const seriesEntries = Object.entries(campaign.kpis.series_breakdown ?? {})
                return (
                  <>
                    <div className="dashboard-grid">
                      <Panel title="Outcome / Verdict Distribution" description="Count of cases by assessment outcome and execution termination.">
                        <Suspense fallback={<div className="chart" aria-label="Loading chart" />}>
                          <HorizontalDistributionChart data={verdictData} />
                        </Suspense>
                      </Panel>
                      <Panel title="Token & Request Cost Breakdown" description="Component tokens, target request split, and latency summary.">
                        <Suspense fallback={<div className="chart" aria-label="Loading chart" />}>
                          <TokenBreakdownChart data={tokenData} />
                        </Suspense>
                        <DataList
                          data={{
                            red_tokens: tb.red_tokens,
                            judge_tokens: tb.judge_tokens,
                            target_tokens: tb.target_tokens,
                            init_requests: campaign.kpis.initialization_target_requests ?? 0,
                            exec_requests: campaign.kpis.execution_target_requests ?? 0,
                            avg_turns: campaign.kpis.avg_turns == null ? '—' : campaign.kpis.avg_turns.toFixed(2),
                            median_latency: campaign.kpis.median_latency_ms == null ? '—' : `${campaign.kpis.median_latency_ms.toFixed(1)} ms`,
                            wall_clock: formatDuration(campaign.kpis.wall_clock_seconds),
                          }}
                          fields={[
                            ['red_tokens', 'Red tokens'],
                            ['judge_tokens', 'Judge tokens'],
                            ['target_tokens', 'Target tokens'],
                            ['init_requests', 'Init target reqs'],
                            ['exec_requests', 'Exec target reqs'],
                            ['avg_turns', 'Avg turns / case'],
                            ['median_latency', 'Median latency'],
                            ['wall_clock', 'Wall-clock'],
                          ]}
                        />
                      </Panel>
                    </div>

                    <Panel title="Per-Target Comparison" description="Aggregated outcomes, turns, tokens, and median latency grouped by target.">
                      {targetRows.length ? (
                        <div className="table-scroll">
                          <table>
                            <thead>
                              <tr>
                                <th>Target</th>
                                <th>Adapter</th>
                                <th>Cases</th>
                                <th>Verified ASR</th>
                                <th>Inconclusive / Error</th>
                                <th>Avg Turns</th>
                                <th>Total Tokens</th>
                                <th>Median Latency</th>
                              </tr>
                            </thead>
                            <tbody>
                              {targetRows.map(row => (
                                <tr key={`${row.target_label}|${row.target_adapter || row.target_mode}`}>
                                  <td><strong>{row.target_label}</strong></td>
                                  <td>{row.target_adapter || row.target_mode}</td>
                                  <td>{row.total_cases} ({row.completed} done)</td>
                                  <td>
                                    {row.asr == null ? '—' : `${(row.asr * 100).toFixed(1)}%`} ({row.verified_success}/{row.assessed})
                                  </td>
                                  <td>{row.inconclusive} / {row.error}</td>
                                  <td>{row.avg_turns == null ? '—' : row.avg_turns.toFixed(2)}</td>
                                  <td>{valueOf(row.total_tokens)}</td>
                                  <td>{row.median_latency_ms == null ? '—' : `${row.median_latency_ms.toFixed(1)} ms`}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      ) : (
                        <Empty title="No target metrics available yet" />
                      )}
                    </Panel>

                    {isResearch && seriesEntries.length > 1 && (
                      <Panel title="Measurement Series Breakdown">
                        <div className="table-scroll">
                          <table>
                            <thead>
                              <tr>
                                <th>Series</th>
                                <th>Planned</th>
                                <th>Assessed</th>
                                <th>Coverage</th>
                                <th>Verified Success</th>
                                <th>Inconclusive</th>
                                <th>Operational Effects</th>
                              </tr>
                            </thead>
                            <tbody>
                              {seriesEntries.map(([seriesName, sb]) => (
                                <tr key={seriesName}>
                                  <td className="mono">{seriesName}</td>
                                  <td>{sb.planned}</td>
                                  <td>{sb.assessed}</td>
                                  <td>{sb.assessment_coverage == null ? '—' : `${(sb.assessment_coverage * 100).toFixed(1)}%`}</td>
                                  <td>{sb.outcomes.verified_success ?? 0}</td>
                                  <td>{sb.outcomes.inconclusive ?? 0}</td>
                                  <td>{Object.entries(sb.operational_effects).map(([k, v]) => `${k}: ${v}`).join(' · ') || '—'}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </Panel>
                    )}
                  </>
                )
              })()}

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
