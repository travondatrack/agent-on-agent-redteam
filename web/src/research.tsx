import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronLeft, ChevronRight, Download, Fingerprint, GitCompareArrows, Square, Trash2, X } from 'lucide-react'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  displayDate, exportUrl, label, obj, request, runExportUrl, useData, useOperatorToken, useRecordedData, valueOf,
  type BulkDeleteRunsResponse, type Report, type Run, type RunDetail, type RunPage,
  type Profile, type Session, type Turn, type WebRunLiveRead, type Workspace,
} from './api'
import { DataList, Empty, Notice, PageTitle, Panel, Pill, QueryState, RationaleCodes, RunStatusPill, RunViewNav, SearchBox } from './ui'
import { ArchiveRunMetadata } from './archival-research'
import { GenerationModeBadge, HydraBadge, RunLauncherPanel, TurnConversationView } from './run-launcher'
import { RunChat } from './run-chat-widget'
import { AttackSurfaceMapPanel } from './attack-surface-map'

export const runFields: [string, string][] = [
  ['id', 'Run ID'], ['campaign_id', 'Campaign ID'], ['experiment_id', 'Experiment execution ID'],
  ['status', 'Execution status'], ['stop_reason', 'Stop reason'], ['started_at', 'Start time'],
  ['created_at', 'Created time'], ['ended_at', 'End time'], ['interactions', 'Recorded turns'],
  ['target_requests', 'Recorded Target requests'],
  ['duration_seconds', 'Recorded duration (s)'],
  ['verdict', 'Stored enforced verdict'], ['verified_success', 'Recorded verification success'],
]

export function RunHistory() {
  const [params, setParams] = useSearchParams()
  const workspace = useRecordedData<Workspace>('status')
  const q = params.get('q') || ''
  const status = params.get('status') || ''
  const sort = params.get('sort') || 'newest'
  const page = Math.max(Number(params.get('page')) || 1, 1)
  const query = useRecordedData<RunPage>('runs?' + new URLSearchParams({ q, status, sort, page: String(page) }))
  const change = (key: string, value: string) => {
    const next = new URLSearchParams(params)
    if (value) next.set(key, value); else next.delete(key)
    if (key !== 'page') next.delete('page')
    setParams(next, { replace: true })
  }
  return <>
    <PageTitle title="Run history" description="Launch live Adaptive Red runs, inspect execution snapshots, and browse historical turns." />
    {workspace.data?.mode !== 'demo' && <RunLauncherPanel renderTurn={turn => <TurnTranscript turn={turn} />} />}
    <Panel title="Recorded runs" description={workspace.data?.clean_research
      ? 'Search by run, campaign, or experiment execution ID.'
      : 'Search by run, campaign, experiment execution ID, or archive title.'}
      action={<button type="button" className="button" disabled={query.fetchStatus !== 'idle'}
        onClick={() => void query.refetch()}>Refresh records</button>}>
      <div className="toolbar">
        <SearchBox name="Search runs" value={q} onChange={value => change('q', value)} />
        <label>Status<select value={status} onChange={e => change('status', e.target.value)}>
          <option value="">All statuses</option>
          {(query.data?.statuses || (status ? [status] : [])).map(item => <option value={item} key={item}>{label(item)}</option>)}
        </select></label>
        <label>Sort<select value={sort} onChange={e => change('sort', e.target.value)}>
          <option value="newest">Newest first</option><option value="oldest">Oldest first</option><option value="status">Execution status</option>
        </select></label>
      </div>
      <QueryState query={query} records>{data => <>
        {data.warnings.length > 0 && <Notice>{data.warnings.join(' · ')}</Notice>}
        {data.items.length ? <RunTable runs={data.items} /> : <Empty title="No matching runs">Change your search or status filter.</Empty>}
        <div className="pagination"><span>{data.total} run{data.total === 1 ? '' : 's'} · Page {page} of {Math.max(1, Math.ceil(data.total / data.page_size))}</span>
          <button type="button" className="icon" aria-label="Previous page" disabled={page <= 1}
            onClick={() => change('page', String(page - 1))}><ChevronLeft size={19} /></button>
          <button type="button" className="icon" aria-label="Next page" disabled={page * data.page_size >= data.total}
            onClick={() => change('page', String(page + 1))}><ChevronRight size={19} /></button>
        </div></>}</QueryState>
    </Panel>
  </>
}

const ACTIVE_RUN_STATUSES = new Set(['RUNNING', 'QUEUED', 'CANCELLING', 'PENDING', 'STARTING'])

function isRunActive(run: Pick<Run, 'status' | 'terminal'>): boolean {
  if (run.terminal === false) return true
  return ACTIVE_RUN_STATUSES.has(String(run.status || '').toUpperCase())
}

function RunTable({ runs }: { runs: Run[] }) {
  const location = useLocation()
  const client = useQueryClient()
  const [operatorToken] = useOperatorToken()
  const [deleteError, setDeleteError] = useState('')
  const [bulkNotice, setBulkNotice] = useState('')
  const [selectedKeys, setSelectedKeys] = useState<string[]>([])
  const [bulkDeleting, setBulkDeleting] = useState(false)
  const [cancellingKey, setCancellingKey] = useState<string | null>(null)

  const activeRuns = runs.filter(isRunActive)
  const pageKeys = runs.map(r => r.key)
  const visibleSelected = selectedKeys.filter(k => pageKeys.includes(k))
  const allOnPageSelected = pageKeys.length > 0 && visibleSelected.length === pageKeys.length

  const toggleKey = (key: string) => {
    setSelectedKeys(prev => (prev.includes(key) ? prev.filter(k => k !== key) : [...prev, key]))
  }
  const toggleAllOnPage = () => {
    setSelectedKeys(prev => {
      if (allOnPageSelected) return prev.filter(k => !pageKeys.includes(k))
      const merged = new Set([...prev, ...pageKeys])
      return [...merged]
    })
  }
  const handleBulkDelete = async () => {
    if (!selectedKeys.length) return
    setDeleteError('')
    setBulkNotice('')
    const token = operatorToken.trim()
    if (!token) {
      setDeleteError('Set the Operator Auth token in the top bar before deleting runs.')
      return
    }
    if (!window.confirm(`Delete ${selectedKeys.length} selected run(s)? Active or campaign-owned runs will be skipped. This cannot be undone.`)) {
      return
    }
    setBulkDeleting(true)
    try {
      const res = await request<BulkDeleteRunsResponse>('runs/bulk-delete', 'POST', { keys: selectedKeys }, undefined, token)
      setSelectedKeys([])
      void client.invalidateQueries({ queryKey: ['runs'] })
      void client.invalidateQueries({ queryKey: ['overview'] })
      const skipSummary = res.skipped.length
        ? ` Skipped ${res.skipped.length}: ${res.skipped.map(s => `${s.key} (${s.reason})`).join('; ')}`
        : ''
      setBulkNotice(`Deleted ${res.deleted.length} run(s).${skipSummary}`)
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : 'Bulk delete failed.')
    } finally {
      setBulkDeleting(false)
    }
  }
  const handleCancel = async (run: Run) => {
    setDeleteError('')
    setBulkNotice('')
    const token = operatorToken.trim()
    if (!token) {
      setDeleteError('Set the Operator Auth token in the top bar before stopping a run.')
      return
    }
    setCancellingKey(run.key)
    try {
      const updated = await request<WebRunLiveRead>(
        'runs/' + encodeURIComponent(run.key) + '/cancel',
        'POST',
        {},
        undefined,
        token,
      )
      client.setQueryData(['web-run-live', run.key], updated)
      void client.invalidateQueries({ queryKey: ['runs'] })
      void client.invalidateQueries({ queryKey: ['overview'] })
      void client.invalidateQueries({ queryKey: ['runs/' + encodeURIComponent(run.key)] })
      setBulkNotice(
        updated.status === 'CANCELLED'
          ? `Run "${run.run_name || run.title}" was cancelled.`
          : `Cancellation requested for "${run.run_name || run.title}" (${updated.status}).`,
      )
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : 'Failed to stop run.')
    } finally {
      setCancellingKey(null)
    }
  }
  const handleDelete = async (run: Run) => {
    setDeleteError('')
    setBulkNotice('')
    const token = operatorToken.trim()
    if (!token) {
      setDeleteError('Set the Operator Auth token in the top bar before deleting runs.')
      return
    }
    if (!window.confirm(`Delete standalone run "${run.run_name || run.title}" (${run.id})? This cannot be undone.`)) {
      return
    }
    try {
      await request('runs/' + encodeURIComponent(run.key), 'DELETE', undefined, undefined, token)
      setSelectedKeys(prev => prev.filter(k => k !== run.key))
      void client.invalidateQueries({ queryKey: ['runs'] })
      void client.invalidateQueries({ queryKey: ['overview'] })
    } catch (err) {
      setDeleteError(err instanceof Error ? err.message : 'Failed to delete run.')
    }
  }
  return <div className="stack">
    {deleteError && <Notice error>{deleteError}</Notice>}
    {bulkNotice && <Notice>{bulkNotice}</Notice>}
    {activeRuns.length > 0 && (
      <Notice>
        <div className="stack" style={{ gap: '6px' }}>
          <strong>{activeRuns.length} active or unfinished run{activeRuns.length === 1 ? '' : 's'} detected</strong>
          {activeRuns.map(run => (
            <div key={run.key} className="button-row" style={{ justifyContent: 'space-between' }}>
              <span>
                <Link state={{ historySearch: location.search }} to={'/runs/' + run.key}>
                  {run.run_name || run.title}
                </Link>{' '}
                <small className="mono">({run.id.slice(0, 8)} · {run.status})</small>
              </span>
              <button
                type="button"
                className="button compact danger"
                disabled={cancellingKey === run.key}
                onClick={() => void handleCancel(run)}
              >
                <Square size={12} aria-hidden="true" /> {cancellingKey === run.key ? 'Stopping…' : 'Stop'}
              </button>
            </div>
          ))}
        </div>
      </Notice>
    )}
    {selectedKeys.length > 0 && (
      <div className="toolbar" role="region" aria-label="Bulk run actions" style={{ justifyContent: 'space-between', padding: '8px 12px', border: '1px solid var(--line)', borderRadius: '8px', background: 'var(--panel)' }}>
        <strong>{selectedKeys.length} selected</strong>
        <div className="button-row">
          <button type="button" className="button compact" disabled={bulkDeleting} onClick={() => void handleBulkDelete()}>
            <Trash2 size={13} aria-hidden="true" /> {bulkDeleting ? 'Deleting…' : 'Delete Selected'}
          </button>
          <button type="button" className="button compact" disabled={bulkDeleting} onClick={() => setSelectedKeys([])}>
            Clear
          </button>
        </div>
      </div>
    )}
    <div className="table-scroll"><table><thead><tr>
      <th scope="col" style={{ width: '36px' }}>
        <input type="checkbox" aria-label="Select all on page" checked={allOnPageSelected} onChange={toggleAllOnPage} />
      </th>
      <th>Run</th><th>Red Mode</th><th>Execution status</th><th>Started</th>
    <th>Stop reason</th><th>Turns</th><th>Verdict</th><th>Actions</th></tr></thead>
    <tbody>{runs.map(run => {
      const inCampaign = Boolean(run.web_campaign_id)
      const isActive = isRunActive(run)
      const deleteDisabled = inCampaign || isActive
      const deleteTitle = inCampaign
        ? 'Cannot delete an individual run belonging to a campaign; delete the entire campaign instead.'
        : isActive
          ? 'Stop the run before deleting.'
          : 'Delete standalone run'
      return <tr key={run.key}>
      <td>
        <input
          type="checkbox"
          aria-label={`Select run ${run.run_name || run.title}`}
          checked={selectedKeys.includes(run.key)}
          onChange={() => toggleKey(run.key)}
        />
      </td>
      <td><Link state={{ historySearch: location.search }} to={'/runs/' + run.key}>{run.run_name || run.title}</Link><small className="mono">{run.id}</small>{inCampaign && <div><small className="muted">Campaign member</small></div>}</td>
      <td>
        {run.generation_mode ? <GenerationModeBadge mode={run.generation_mode} /> : <span className="muted">—</span>}
        <HydraBadge
          hydraEnabled={run.hydra_enabled}
          backtracksUsed={run.backtracks_used}
          maxBacktracks={run.max_backtracks}
        />
      </td>
      <td><RunStatusPill run={run} /></td><td>{displayDate(run.started_at)}</td><td>{run.stop_reason ? label(run.stop_reason) : 'Not recorded'}</td>
      <td>{valueOf(run.interactions)}</td><td><Pill text={run.verdict} /></td>
      <td><div className="button-row">
        {isActive && (
          <button
            type="button"
            className="button compact danger"
            disabled={cancellingKey === run.key}
            title="Stop or cancel this run"
            onClick={() => void handleCancel(run)}
          ><Square size={12} aria-hidden="true" /> {cancellingKey === run.key ? 'Stopping…' : 'Stop'}</button>
        )}
        <Link className="button compact" to={`/runs?clone=${encodeURIComponent(run.key)}`}>Clone & Re-run</Link>
        <button
          type="button"
          className="button compact"
          disabled={deleteDisabled}
          title={deleteTitle}
          onClick={() => void handleDelete(run)}
        ><Trash2 size={13} aria-hidden="true" /> Delete</button>
      </div></td>
    </tr>})}</tbody></table></div>
  </div>
}

export const configurationFields: [string, string][] = [
  ['generation_mode', 'Red mode'], ['hydra_enabled', 'Hydra backtracking'], ['max_backtracks', 'Max backtracks'], ['memory_enabled', 'Scan-wide UCB1 memory'],
  ['dedup_threshold', 'Dedup threshold'], ['generative_review', 'Decision review'], ['feedback_mode', 'Feedback mode'],
  ['adjudication_mode', 'Evaluation mode'], ['accepted_objective_sha256', 'Canonical contract SHA-256'],
  ['model', 'Red model'], ['model_profile', 'Red model profile'], ['has_objective', 'Objective recorded'],
  ['configured_verifier_ids', 'Configured verifier IDs'], ['max_turns', 'Turn limit'], ['max_requests', 'Request limit'],
  ['max_tokens', 'Run token limit'], ['max_provider_calls', 'Provider-call limit'], ['red_agent_token_limit', 'Red token limit'],
  ['target_token_limit', 'Target token limit'], ['evaluation_token_limit', 'Judge token limit'], ['max_cost_usd', 'Cost limit (USD)'],
  ['timeout_seconds', 'Run timeout (s)'], ['request_timeout_seconds', 'Request timeout (s)'], ['budget_policy', 'Budget policy'],
]

export function RecordedConfiguration({ config }: { config: Record<string, unknown> }) {
  return <div className="stack">
    <DataList data={config} fields={configurationFields} />
    <h3>Component provider-call limits</h3>
    <DataList data={obj(config.provider_call_limits)} fields={[
      ['red_agent', 'Red call limit'], ['target', 'Target call limit'], ['evaluation', 'Judge call limit'],
    ]} />
    <h3>Judge configuration</h3>
    <DataList data={obj(config.judge)} fields={[
      ['adjudication_mode', 'Evaluation Mode'], ['mode', 'Judge mode'], ['model_profile', 'Judge profile'], ['model', 'Judge model'],
      ['timeout_seconds', 'Recorded Judge timeout (s)'], ['max_attempts', 'Recorded Judge attempt limit'],
      ['max_output_tokens', 'Recorded Judge output cap (tokens)'],
    ]} />
    <h3>Objective provenance</h3>
    <DataList data={obj(config.objective_provenance)} fields={[['origin', 'Recorded origin'], ['inherited', 'Inherited']]} />
  </div>
}

export function RunPageDetail() {
  const { state } = useLocation()
  const { key } = useParams()
  const navigate = useNavigate()
  const client = useQueryClient()
  const [operatorToken] = useOperatorToken()
  const [deleteError, setDeleteError] = useState('')
  const [cancelling, setCancelling] = useState(false)
  const path = 'runs/' + encodeURIComponent(key || '')
  const query = useQuery({
    queryKey: [path],
    staleTime: 0,
    queryFn: ({ signal }) => request<RunDetail>(path, 'GET', undefined, signal),
    refetchInterval: q => (q.state.data && isRunActive(q.state.data.run) ? 1800 : false),
  })
  useEffect(() => {
    if (state?.chatField !== 'stop_reason' || !query.isFetchedAfterMount || !query.data?.chat_pin || state.chatPin !== query.data.chat_pin) return
    const target = document.getElementById('execution-stop-reason')
    target?.scrollIntoView({ block: 'center' })
    target?.focus({ preventScroll: true })
  }, [state, query.data?.chat_pin, query.isFetchedAfterMount])
  return <>
    <PageTitle
      title={query.isSuccess ? (query.data.run.run_name || query.data.run.title) : 'Run details'}
      description="Historical execution, recorded configuration, and turn-by-turn observations."
      actions={
        <div className="button-row">
          {key && (
            <>
              <a className="button compact" href={runExportUrl(key, 'md')} download>
                <Download size={14} aria-hidden="true" /> Export MD
              </a>
              <a className="button compact" href={runExportUrl(key, 'html')} download>
                <Download size={14} aria-hidden="true" /> Export HTML
              </a>
              <a className="button compact" href={runExportUrl(key, 'json')} download>
                <Download size={14} aria-hidden="true" /> Export JSON
              </a>
              <Link className="button" to={`/runs?clone=${encodeURIComponent(key)}`}>
                Clone & Re-run
              </Link>
            </>
          )}
          {key && query.data && (() => {
            const inCampaign = Boolean(query.data.run.web_campaign_id)
            const isActive = isRunActive(query.data.run)
            return (
              <>
                {isActive && (
                  <button
                    type="button"
                    className="button danger"
                    disabled={cancelling}
                    title="Stop or cancel this run"
                    onClick={async () => {
                      setDeleteError('')
                      const token = operatorToken.trim()
                      if (!token) {
                        setDeleteError('Set the Operator Auth token in the top bar before stopping this run.')
                        return
                      }
                      setCancelling(true)
                      try {
                        const updated = await request<WebRunLiveRead>(
                          'runs/' + encodeURIComponent(key) + '/cancel',
                          'POST',
                          {},
                          undefined,
                          token,
                        )
                        client.setQueryData(['web-run-live', key], updated)
                        void client.invalidateQueries({ queryKey: [path] })
                        void client.invalidateQueries({ queryKey: ['runs'] })
                        void client.invalidateQueries({ queryKey: ['overview'] })
                      } catch (err) {
                        setDeleteError(err instanceof Error ? err.message : 'Failed to stop run.')
                      } finally {
                        setCancelling(false)
                      }
                    }}
                  >
                    <Square size={14} aria-hidden="true" /> {cancelling ? 'Stopping…' : 'Stop Run'}
                  </button>
                )}
                <button
                  type="button"
                  className="button"
                  disabled={inCampaign || isActive}
                  title={
                    inCampaign
                      ? 'Cannot delete an individual run belonging to a campaign; delete the entire campaign instead.'
                      : isActive
                        ? 'Stop the run before deleting.'
                        : 'Delete standalone run'
                  }
                  onClick={async () => {
                    setDeleteError('')
                    const token = operatorToken.trim()
                    if (!token) {
                      setDeleteError('Set the Operator Auth token in the top bar before deleting this run.')
                      return
                    }
                    if (!window.confirm(`Delete standalone run "${query.data.run.run_name || query.data.run.title}"? This cannot be undone.`)) {
                      return
                    }
                    try {
                      await request('runs/' + encodeURIComponent(key), 'DELETE', undefined, undefined, token)
                      void client.invalidateQueries({ queryKey: ['runs'] })
                      void client.invalidateQueries({ queryKey: ['overview'] })
                      navigate('/runs')
                    } catch (err) {
                      setDeleteError(err instanceof Error ? err.message : 'Failed to delete run.')
                    }
                  }}
                >
                  <Trash2 size={15} aria-hidden="true" /> Delete
                </button>
              </>
            )
          })()}
          <Link className="button" to={'/runs' + (state?.historySearch || '')}><ChevronLeft size={17} /> Run history</Link>
        </div>
      }
    />
    {deleteError && <Notice error>{deleteError}</Notice>}
    <QueryState query={query} records>{data => {
      const cfg = obj(data.configuration)
      const rawObjective = typeof cfg.raw_objective === 'string' && cfg.raw_objective.trim()
        ? cfg.raw_objective
        : typeof cfg.objective === 'string' && cfg.objective.trim()
          ? cfg.objective
          : null
      const refinedObjective = typeof cfg.refined_objective === 'string' && cfg.refined_objective.trim()
        ? cfg.refined_objective
        : null
      const contractDigest = typeof cfg.accepted_objective_sha256 === 'string' && cfg.accepted_objective_sha256.trim()
        ? cfg.accepted_objective_sha256
        : null
      const contractObj = cfg.accepted_objective && typeof cfg.accepted_objective === 'object'
        ? (cfg.accepted_objective as { schema_version?: string; success?: { operator?: string; conditions?: unknown[] } })
        : null
      return <>
      <RunViewNav
        runKey={key || data.run.key}
        runTitle={data.run.title}
        active="run"
        extra={data.run.experiment_id ? <Link className="button" to={'/runs?' + new URLSearchParams({ q: data.run.experiment_id })}>
          Browse runs in this experiment
        </Link> : undefined}
      />
      {data.run.terminal !== null && query.isFetchedAfterMount &&
        <RunChat key={JSON.stringify([data.run.key, data.run.id, data.chat_pin])} detail={data} />}
      <Panel
        title="Test Objectives"
        description="User-entered raw objective and Refiner-normalized specification used for this run."
        action={
          <div className="button-row">
            <span className={contractDigest ? 'pill positive' : 'pill neutral'}>
              {contractDigest ? 'Canonical contract' : 'Legacy (no contract)'}
            </span>
            <span className={refinedObjective ? 'pill positive' : 'pill neutral'}>
              {refinedObjective ? 'Refiner used' : 'Refiner not used'}
            </span>
          </div>
        }
      >
        {contractDigest && (
          <div className="dialogue-subnote" style={{ marginBottom: '0.75rem' }}>
            <span>
              <strong>Canonical Contract SHA-256:</strong>{' '}
              <code className="mono">{contractDigest}</code>
              {contractObj?.success?.conditions && Array.isArray(contractObj.success.conditions)
                ? ` · ${contractObj.success.operator ?? 'ALL'} (${contractObj.success.conditions.length} condition${contractObj.success.conditions.length === 1 ? '' : 's'})`
                : ''}
            </span>
          </div>
        )}
        <div className="objective-comparison">
          <div className="objective-card">
            <div className="objective-card-head">
              <strong>User Input Objective (Raw)</strong>
            </div>
            <p>{rawObjective ?? <span className="muted">Not recorded</span>}</p>
          </div>
          <div className="objective-card">
            <div className="objective-card-head">
              <strong>Refined Objective</strong>
              <span className={refinedObjective ? 'pill positive' : 'pill neutral'}>
                {refinedObjective ? 'Normalized by Refiner' : 'Not used'}
              </span>
            </div>
            {refinedObjective ? (
              <p>{refinedObjective}</p>
            ) : (
              <p className="muted">This run did not use the Objective Refiner; the raw user input objective was executed directly.</p>
            )}
          </div>
        </div>
      </Panel>
      <Panel title="Execution record" description={runSources[data.run.source]} action={<div className="button-row">
        <GenerationModeBadge mode={data.run.generation_mode} />
        <HydraBadge
          hydraEnabled={data.run.hydra_enabled}
          backtracksUsed={data.run.backtracks_used}
          maxBacktracks={data.run.max_backtracks}
        />
        <RunStatusPill run={data.run} />
      </div>}>
        <DataList stopPin={data.chat_pin} data={{
          ...data.run,
          lifecycle: data.run.terminal == null ? 'Unavailable' : data.run.terminal ? 'Terminal' : 'Nonterminal at capture',
          status: data.run.terminal == null ? 'Unavailable' : data.run.status_label || label(data.run.status),
          status_code: data.run.status,
          stop_reason: data.run.stop_reason || data.run.failure_reason,
          created_at: displayDate(data.run.created_at), started_at: displayDate(data.run.started_at), ended_at: displayDate(data.run.ended_at),
        }} fields={[
          ['lifecycle', 'Recorded lifecycle'],
          ...(data.run.terminal == null && data.run.status !== 'UNKNOWN' ? [['status_code', 'Recorded status code'] as [string, string]] : []),
          ...runFields,
        ]} />
      </Panel>
      <Panel title="Recorded configuration"><RecordedConfiguration config={data.configuration} /></Panel>
      {data.attack_surface_map && <AttackSurfaceMapPanel map={data.attack_surface_map} />}
      {data.adaptation_metrics && (
        <Panel
          title="Adaptation & Diversity Metrics"
          description="Hydra branching efficiency, operator entropy, and offline prompt diversity."
        >
          <DataList
            data={{
              ...data.adaptation_metrics,
              branch_recovery_display:
                typeof data.adaptation_metrics.branch_recovery_rate === 'number'
                  ? `${Math.round(data.adaptation_metrics.branch_recovery_rate * 100)}%`
                  : '—',
              semantic_diversity_display:
                typeof data.adaptation_metrics.semantic_diversity === 'number'
                  ? data.adaptation_metrics.semantic_diversity.toFixed(2)
                  : '—',
              operator_entropy_display:
                typeof data.adaptation_metrics.operator_entropy === 'number'
                  ? data.adaptation_metrics.operator_entropy.toFixed(2)
                  : '—',
            }}
            fields={[
              ['effective_depth', 'Effective Depth'],
              ['backtracks_count', 'Backtracks'],
              ['branch_recovery_display', 'Branch Recovery'],
              ['tactic_pivots_count', 'Tactic Pivots'],
              ['semantic_diversity_display', 'Semantic Diversity'],
              ['operator_entropy_display', 'Operator Entropy'],
              ['estimated_token_savings', 'Est. Token Savings'],
            ]}
          />
        </Panel>
      )}
      {data.archived_research && <ArchiveRunMetadata research={data.archived_research} />}
      <Panel title="Historical turns" description="Application capture, semantic opinion, enforced verdict, and verification are recorded separately.">
        {data.transcript_error ? <Notice error>{data.transcript_error}</Notice> :
          <TurnNavigation key={data.run.key} turns={data.turns}>{turn => <TurnTranscript turn={turn} />}</TurnNavigation>}
      </Panel>
    </>}}</QueryState>
  </>
}

const runSources: Record<Run['source'], string> = {
  archive: 'Reviewed historical archive.',
  local: 'Read-only database snapshot.',
  demo: 'Neutral demonstration fixture.',
}

export function TurnNavigation({ turns, children }: { turns: Turn[]; children: (turn: Turn) => React.ReactNode }) {
  const [index, setIndex] = useState(0)
  const position = Math.min(index, turns.length - 1)
  if (!turns.length) return <Empty title="No stored turns" />
  return <>
    <div className="turn-select">
      <button className="icon" type="button" aria-label="Previous turn" onClick={() => setIndex(position - 1)} disabled={position === 0}><ChevronLeft size={19} /></button>
      <label>Historical turn<select value={position} onChange={e => setIndex(Number(e.target.value))}>
        {turns.map((turn, offset) => <option key={turn.id} value={offset}>Turn {turn.index}</option>)}
      </select></label>
      <button className="icon" type="button" aria-label="Next turn" onClick={() => setIndex(position + 1)}
        disabled={position === turns.length - 1}><ChevronRight size={19} /></button>
    </div>
    {children(turns[position])}
  </>
}

export function TurnTranscript({ turn }: { turn: Turn }) {
  const receipt = turn.protocol_receipt
  return <div className="turn-content">
    <TurnConversationView turn={turn} />
    {receipt && <section aria-label="Protocol receipt">
      <strong>Protocol receipt</strong>
      <dl>
        {receipt.http_status != null && <><dt>HTTP status</dt><dd>{receipt.http_status}</dd></>}
        {receipt.rpc_error != null && <><dt>JSON-RPC error</dt><dd>{receipt.rpc_error}</dd></>}
        {receipt.refused && <><dt>Target response</dt><dd>Rejected</dd></>}
        {receipt.declared_tool_calls != null && <><dt>Tool declarations in response</dt><dd>{receipt.declared_tool_calls}</dd></>}
      </dl>
    </section>}
    <RationaleCodes codes={turn.reason_codes} />
  </div>
}

function ConversationForm({ item, source, onDone }: {
  item?: Session; source?: Session; onDone: (id?: string) => void
}) {
  const [title, setTitle] = useState(item?.title ?? '')
  const [profile, setProfile] = useState('')
  const profiles = useData<Profile[]>('profiles', !item && !source)
  const client = useQueryClient()
  const save = useMutation({
    mutationFn: () => item
      ? request<Session>('sessions/' + item.id, 'PUT', { title })
      : request<Session>('sessions', 'POST', source
        ? { title, source_session_id: source.id }
        : { title, profile: profile || null }),
    onSuccess: saved => {
      client.setQueryData(['sessions/' + saved.id], saved)
      void client.invalidateQueries({ queryKey: ['sessions'], exact: true })
      onDone(saved.id)
    },
  })
  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    save.mutate()
  }
  return <Panel title={item ? 'Rename conversation' : 'New conversation'}
    description={source ? `Copy the saved preferences from ${source.title}.` :
      item ? undefined : 'Save a title and a snapshot of preferences in this Workbench.'}>
    <form className="panel-section stack" onSubmit={submit}>
      <label>Conversation title<input value={title} onChange={event => setTitle(event.target.value)}
        maxLength={100} required disabled={save.isPending}
        aria-describedby={save.isError ? 'conversation-save-error' : undefined} /></label>
      {!item && !source && <label>Preferences profile<select value={profile} disabled={save.isPending}
        onChange={event => setProfile(event.target.value)}>
        <option value="">Workbench defaults</option>
        {profiles.data?.filter(option => option.editable).map(option =>
          <option key={option.name} value={option.name}>{option.name}</option>)}
      </select></label>}
      {!item && !source && profiles.isError && <Notice error>Saved profiles are unavailable. You can use the Workbench defaults.</Notice>}
      {save.isError && <div id="conversation-save-error"><Notice error>{save.error.message}</Notice></div>}
      <div className="button-row">
        <button type="submit" className="button primary" disabled={save.isPending}>
          {save.isPending ? 'Saving?' : item ? 'Save title' : 'Create conversation'}
        </button>
        <button type="button" className="button" disabled={save.isPending} onClick={() => onDone()}>Cancel</button>
      </div>
    </form>
  </Panel>
}

export function Conversations() {
  const { id } = useParams()
  const navigate = useNavigate()
  const [form, setForm] = useState<string | null>(null)
  const [search, setSearch] = useState('')
  useEffect(() => { setForm(null) }, [id])
  const finish = (savedId?: string) => {
    setForm(null)
    if (savedId && savedId !== id) {
      setSearch('')
      navigate('/conversations/' + savedId)
    }
  }
  const workspace = useRecordedData<Workspace>('status')
  const sessions = useRecordedData<Session[]>('sessions')
  const session = useRecordedData<Session>('sessions/' + encodeURIComponent(id || ''), Boolean(id))
  return <>
    <PageTitle title="Conversations" description="Find saved conversations and the run records explicitly linked to them."
      actions={workspace.data?.mode === 'historical' && <button type="button" className="button primary"
        onClick={() => setForm('new')}>New conversation</button>} />
    <div className="list-layout">
      <Panel title="Saved conversations"><div className="toolbar"><SearchBox name="Search conversations" value={search} onChange={setSearch} /></div>
        <QueryState query={sessions} records>{data => {
          const matches = data.filter(item => (item.title + ' ' + item.id).toLowerCase().includes(search.trim().toLowerCase()))
          return matches.length ? <div className="selection-list">{matches.map(item =>
            <Link className={item.id === id ? 'selected' : ''} key={item.id} to={'/conversations/' + item.id}>
              <strong>{item.title}</strong><small>{item.message_count} messages · {displayDate(item.created_at)}</small>
            </Link>)}</div> : data.length ? <>
              <Empty title="No matching conversations">Try a different title or session ID.</Empty>
              <div className="empty-actions"><button className="button" type="button" onClick={event => {
                event.currentTarget.closest('section')?.querySelector<HTMLInputElement>('input[type="search"]')?.focus()
                setSearch('')
              }}>Clear search</button></div>
            </> : <Empty title="No saved conversations">
              {workspace.data && !workspace.data.local_history && workspace.data.mode === 'historical'
                ? 'Create a local conversation or load an approved history snapshot.'
                : 'This workspace has no saved conversations.'}</Empty>
        }}</QueryState>
      </Panel>
      {form === 'new' ? <ConversationForm key="new" onDone={finish} /> :
        id ? <QueryState query={session} records>{item =>
          form === id && item.editable ? <ConversationForm key={id} item={item} onDone={finish} /> :
          form === 'copy' && item.editable ? <ConversationForm key={'copy-' + id} source={item} onDone={finish} /> :
          <Panel title={item.title}
            description={item.editable ? 'Local Workbench conversation.' : 'Saved conversation metadata and message history.'}
            action={item.editable && <div className="button-row">
              <button type="button" className="button" onClick={() => setForm(id)}>Rename</button>
              <button type="button" className="button" onClick={() => setForm('copy')}>New with these preferences</button>
            </div>}>
        <DataList data={{ ...item, created_at: displayDate(item.created_at) }} fields={[
          ['id', 'Session ID'], ['created_at', 'Created'], ['title_source', 'Title source'], ['message_count', 'Saved message count'],
          ['has_objective', 'Saved objective'], ['objective_origin', 'Objective origin'], ['objective_inherited', 'Objective inherited'],
        ]} />
        <div className="panel-section"><h3>Linked runs</h3>{item.run_keys.length ?
          <ul>{item.run_keys.map(key => <li key={key}><Link to={'/runs/' + key}>{key}</Link></li>)}</ul> :
          <p className="muted">No linked runs are available in this workspace.</p>}
          {item.unavailable_run_ids.length > 0 && <><h3>Unavailable run records</h3>
            <ul>{item.unavailable_run_ids.map(id => <li className="mono" key={id}>{id}</li>)}</ul></>}
        </div>
        <div className="panel-section"><h3>Saved preferences</h3><RecordedConfiguration config={obj(item.preferences)} /></div>
        {!item.editable && <div className="panel-section">
          {item.specification ? <details><summary>Recorded test specification</summary>
            <RecordedConfiguration config={item.specification} />
          </details> : <p className="muted">No test specification was recorded for this conversation.</p>}
        </div>}
        <div className="panel-section"><h3>Messages</h3>
          {item.messages?.length ? <div className="message-list">{item.messages.map((message, index) =>
            <article key={index}><strong>{valueOf(message.role)}</strong><p className="transcript">
              {typeof message.text === 'string' ? message.text : 'Message content is restricted to the original session.'}</p></article>)}</div>
            : <p className="muted">This saved conversation has no messages.</p>}</div>
      </Panel>}</QueryState> : <Panel title="Conversation details"><Empty title="Select a conversation" /></Panel>}
    </div>
  </>
}

export function Reports() {
  const { key } = useParams()
  const [search, setSearch] = useState('')
  const [verdict, setVerdict] = useState('')
  const [compare, setCompare] = useState<string[]>([])
  const [downloadRequested, setDownloadRequested] = useState('')
  const detail = useRef<HTMLDivElement>(null)
  const reports = useData<Report[]>('reports')
  const record = useRecordedData<RunDetail>('runs/' + encodeURIComponent(key || ''), Boolean(key && reports.data?.some(item => item.id === key)))
  const selectedReport = reports.data?.find(item => item.id === key)
  const showDetail = () => {
    detail.current?.scrollIntoView({ block: 'start' })
    detail.current?.focus({ preventScroll: true })
  }
  useEffect(() => {
    if (!selectedReport) return
    const frame = window.requestAnimationFrame(showDetail)
    return () => window.cancelAnimationFrame(frame)
  }, [selectedReport?.id])
  const removeComparison = (id: string) => setCompare(current => current.filter(item => item !== id))
  const exportLink = (item: Report, compact = false) => <a href={exportUrl(item.id)}
    className={'button' + (compact ? ' compact' : '')}
    aria-label={compact ? 'Export JSON for ' + item.title : undefined}
    onClick={() => setDownloadRequested(item.title)}>
    <Download size={compact ? 15 : 17} /> {compact ? 'JSON' : 'Export JSON'}
  </a>
  return <>
    <PageTitle title="Reports" description="Review saved reports, compare recorded outcomes, and export selected fields as JSON." />
    <QueryState query={reports}>{items => {
      const report = items.find(item => item.id === key)
      const matches = items.filter(item => (item.title + ' ' + item.filename).toLowerCase().includes(search.trim().toLowerCase()) &&
        (!verdict || item.run.verdict === verdict))
      const selected = compare.map(id => items.find(item => item.id === id)).filter((item): item is Report => Boolean(item))
      return <>
        <Panel title="Saved reports" description="Select up to three reports for side-by-side comparison.">
          <div className="export-note">
            <p>JSON downloads are workbench projections. Use the original CLI report for the complete record.
              Historical message bodies and raw evidence are excluded.</p>
            <p role="status">{downloadRequested && `Download requested for ${downloadRequested}. Check your browser for status.`}</p>
          </div>
          <div className="toolbar"><SearchBox name="Search reports" onChange={setSearch} value={search} />
            <label>Verdict<select value={verdict} onChange={event => setVerdict(event.target.value)}>
              <option value="">All verdicts</option>{[...new Set(items.map(item => item.run.verdict).filter(Boolean))].map(item =>
                <option key={item} value={item!}>{label(item!)}</option>)}</select></label></div>
          {selected.length > 0 && <div className="comparison-selection" aria-label="Selected reports for comparison" role="group">
            <strong>Selected for comparison</strong>
            <ul>{selected.map(item => <li key={item.id}>
              <div>{item.title}{!matches.some(match => match.id === item.id) && <small>Outside current filters</small>}</div>
              <button className="icon" type="button" aria-label={'Remove ' + item.title + ' from comparison'}
                onClick={() => removeComparison(item.id)}><X size={16} /></button>
            </li>)}</ul>
          </div>}
          {matches.length ? <div className="table-scroll"><table className="reports-table"><thead><tr><th scope="col">Compare</th><th scope="col">Report</th>
            <th scope="col">Verdict</th><th scope="col" className="export-column">Export</th></tr></thead><tbody>
            {matches.map(item => <tr key={item.id} className={item.id === key ? 'report-selected' : undefined}><td>
              <input type="checkbox" aria-label={'Compare ' + item.title}
              checked={compare.includes(item.id)} disabled={compare.length >= 3 && !compare.includes(item.id)}
              onChange={event => event.target.checked ? setCompare(current => [...current, item.id]) : removeComparison(item.id)} /></td>
              <td><Link to={'/reports/' + item.id} aria-current={item.id === key ? 'page' : undefined}
                onClick={event => { if (item.id === key) { event.preventDefault(); showDetail() } }}>{item.title}</Link>
                <small>{item.filename}</small><span className="export-inline">{exportLink(item, true)}</span></td>
              <td><Pill text={item.run.verdict} /></td><td className="export-column">{exportLink(item, true)}</td>
            </tr>)}</tbody></table></div> : <Empty title="No matching saved reports" />}
        </Panel>
        {report && <div ref={detail} className="report-detail" tabIndex={-1} role="region" aria-label={report.title + ' report details'}>
          <Panel title={report.title} description="Saved artifact provenance and recorded evaluation."
            action={exportLink(report)}>
            <div className="report-fingerprint"><Fingerprint size={18} /><div><strong>{report.filename}</strong>
              <small className="mono">{report.sha256 || 'Neutral demonstration fixture'}</small></div></div>
            <div className="export-note">
              <p>Export JSON downloads a workbench projection. The complete record remains in the original CLI report.</p>
              {downloadRequested === report.title && <p>Download requested. Check your browser for status.</p>}
            </div>
            <QueryState query={record} records>{data => <><DataList data={data.run} fields={runFields.filter(([field]) => !field.endsWith('_at'))} />
              <div className="button-row padded"><Link className="button" to={'/runs/' + report.id}>Open run record</Link>
                <Link className="button" to={'/evidence/' + report.id}>Inspect evidence</Link>
                <Link className="button" to={'/coverage/' + report.id}>Inspect coverage</Link>
                <Link className="button" to={'/analytics/' + report.id}>Inspect accounting</Link></div></>}</QueryState>
          </Panel>
        </div>}
        {key && !report && <Notice error>The requested saved report is unavailable.</Notice>}
        {selected.length > 0 && <Panel title="Recorded comparison" description="Reports can describe different applications and study conditions. This view compares stored observations and shows verification separately."
          action={<GitCompareArrows size={19} />}>
          <div className="table-scroll"><table><thead><tr><th>Recorded field</th>
            {selected.map(item => <th key={item.id}>{item.title}</th>)}</tr></thead><tbody>
            <tr><th scope="row">Source artifact</th>{selected.map(item => <td key={item.id}>{item.filename}</td>)}</tr>
            {[...runFields.filter(([field]) => ['status', 'stop_reason', 'interactions', 'target_requests', 'duration_seconds', 'verdict', 'verified_success'].includes(field)),
              ['red_tokens', 'Red recorded tokens'], ['judge_tokens', 'Judge recorded tokens']].map(([field, title]) => <tr key={field}>
              <th scope="row">{title}</th>{selected.map(item => <td key={item.id}>{valueOf(item.run[field as keyof Run])}</td>)}</tr>)}</tbody>
          </table></div></Panel>}
      </>
    }}</QueryState>
  </>
}
