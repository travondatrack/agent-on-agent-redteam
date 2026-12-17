import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { BookOpen, Check, Copy, Pencil, Plus, Save, ShieldCheck, Trash2 } from 'lucide-react'
import { Link, useBlocker, useLocation, useNavigate, useOutletContext, useSearchParams } from 'react-router-dom'
import {
  displayDate, label, obj, request, useData, useOperatorToken, valueOf,
  type ChatbotSettings, type Data, type Model, type OllamaStatus, type Profile,
  type ProviderDiagnostic, type TransportFailureKind, type Verification, type Workspace,
} from './api'
import { RecordedConfiguration } from './research'
import { DataList, Empty, Notice, PageTitle, Panel, Pill, QueryState, SearchBox } from './ui'

const limits = [
  ['max_turns', 'Maximum turns', 1, 10_000], ['max_requests', 'Maximum Target requests', 1, 10_000],
  ['max_tokens', 'Run token limit', 1], ['max_provider_calls', 'Shared provider-call limit', 1],
  ['red_agent_token_limit', 'Red token limit', 1], ['target_token_limit', 'Target token limit', 1],
  ['evaluation_token_limit', 'Judge token limit', 1], ['timeout_seconds', 'Run timeout (seconds)', 1, 86_400],
  ['request_timeout_seconds', 'Request timeout (seconds)', 0.001, 600],
] as const

function asDraft(defaults: Data, saved?: Profile): Data {
  if (!saved) return defaults
  if (saved.editable) return { ...defaults, ...saved.preferences }
  const preferences = { ...defaults }
  for (const field of Object.keys(defaults)) {
    if (field !== 'judge' && saved.preferences[field] !== null && saved.preferences[field] !== undefined) {
      preferences[field] = saved.preferences[field]
    }
  }
  const savedJudge = obj(saved.preferences.judge)
  preferences.judge = { ...obj(defaults.judge), ...Object.fromEntries(Object.entries(savedJudge).filter(
    ([key, value]) => key in obj(defaults.judge) && value !== null)) }
  return preferences
}

function preferenceSignature(draft: Data) {
  return JSON.stringify(draft, (_key, value: unknown) => {
    if (value === null || typeof value !== 'object' || Array.isArray(value)) return value
    return Object.fromEntries(Object.entries(value).sort(([left], [right]) => left.localeCompare(right)))
  })
}

export function Configuration() {
  const [params] = useSearchParams()
  const name = params.get('profile')
  const edit = params.get('edit') === '1'
  const profiles = useData<Profile[]>('profiles', Boolean(name))
  const defaults = useData<Data>('preferences')
  const models = useData<Model[]>('models')
  return <>
    <PageTitle title="Configurations" description="Prepare preferences and save them as a local workbench profile."
      actions={<Link className="button" to="/profiles"><BookOpen size={17} /> Saved profiles</Link>} />
    <QueryState query={defaults}>{data => <QueryState query={models}>{entries => name ?
      <QueryState query={profiles}>{items => {
        const saved = items.find(item => item.name === name)
        return saved ? <PreferenceForm key={saved.name + edit} defaults={data} models={entries} profile={saved} edit={edit && saved.editable} /> :
          <Notice error>The selected profile could not be found. <Link to="/profiles">Return to profiles</Link></Notice>
      }}</QueryState> : <PreferenceForm key="new" defaults={data} models={entries} edit={false} />}
    </QueryState>}</QueryState>
    <VerificationPanel />
  </>
}

function PreferenceForm({ defaults, models, profile, edit }: {
  defaults: Data; models: Model[]; profile?: Profile; edit: boolean
}) {
  const location = useLocation()
  const navigate = useNavigate()
  const [checkpoint, setCheckpoint] = useState(() => ({ draft: asDraft(defaults, profile), name: edit ? profile!.name : '' }))
  const [draft, setDraft] = useState(checkpoint.draft)
  const [name, setName] = useState(checkpoint.name)
  const [saved, setSaved] = useState(() => location.state?.savedProfile === checkpoint.name ? checkpoint.name : '')
  const [validation, setValidation] = useState<{ field: string; message: string } | null>(null)
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  const savedDestination = useRef<string | null>(null)
  const dirty = name !== checkpoint.name || preferenceSignature(draft) !== preferenceSignature(checkpoint.draft)
  const client = useQueryClient()
  const check = useMutation({
    mutationFn: (preferences: Data) => request<void>('preferences/validate', 'POST', preferences),
  })
  const currentCheck = check.variables === draft
  const mutation = useMutation({
    mutationFn: (submitted: {name: string; draft: Data}) =>
      request<{name: string}>('profiles' + (edit ? '/' + encodeURIComponent(submitted.name) : ''),
        edit ? 'PUT' : 'POST', { name: submitted.name, preferences: submitted.draft }),
    onSuccess: async ({ name }, submitted) => {
      setCheckpoint(submitted)
      setSaved(name)
      await client.invalidateQueries({ queryKey: ['profiles'], refetchType: 'all' })
      if (!edit) {
        const destination = '/configuration?' + new URLSearchParams({ profile: name, edit: '1' })
        savedDestination.current = destination
        void navigate(destination, { replace: true, state: { savedProfile: name } })
      }
    },
  })
  const blocker = useBlocker(({ currentLocation, nextLocation }) => {
    const next = nextLocation.pathname + nextLocation.search
    if (next === savedDestination.current) return false
    return (dirty || mutation.isPending) && next !== currentLocation.pathname + currentLocation.search
  })
  useEffect(() => {
    if (!dirty && !mutation.isPending) return
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault()
      event.returnValue = ''
    }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty, mutation.isPending])
  const judge = obj(draft.judge)
  const set = (key: string, value: unknown) => { setSaved(''); setDraft(current => ({ ...current, [key]: value })) }
  const setJudge = (patch: Data) => set('judge', { ...judge, ...patch })
  const modelKey = (model: Model) => model.provider + '|' + model.model
  const redSelection = draft.model_profile + '|' + draft.model
  const judgeSelection = judge.model_profile ? judge.model_profile + '|' + judge.model : ''
  const activeRed = models.find(item => modelKey(item) === redSelection)
  const activeJudge = models.find(item => modelKey(item) === (judgeSelection || redSelection))
  const knownRedSelection = Boolean(activeRed)
  const onSave = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (mutation.isPending || !dirty) return
    setSaved('')
    const field = event.currentTarget.querySelector<HTMLInputElement>('input:invalid')
    if (field) {
      const details = field.closest('details')
      if (details) details.open = true
      setValidation({ field: field.name, message: field.validationMessage })
      field.closest('label')?.scrollIntoView({ block: 'center' })
      field.focus({ preventScroll: true })
      return
    }
    setValidation(null)
    mutation.mutate({ name, draft })
  }
  const fieldAttrs = (field: string) => ({
    name: field, 'aria-invalid': validation?.field === field || undefined,
    'aria-describedby': validation?.field === field ? 'preference-validation' : undefined,
  })
  const fieldError = (field: string) => validation?.field === field &&
    <small id="preference-validation" className="field-error" role="alert">{validation.message}</small>
  const restore = () => {
    setDraft(checkpoint.draft)
    setName(checkpoint.name)
    setValidation(null)
    setSaved('')
    mutation.reset()
    check.reset()
    setConfirmDiscard(false)
  }
  const blocked = blocker.state === 'blocked' ? blocker : null
  return <>
    <form noValidate onSubmit={onSave} className="stack" onInput={event => {
      const input = event.target
      if (input instanceof HTMLInputElement && input.name === validation?.field && input.validity.valid) setValidation(null)
    }}>
      <div className="draft-state" role="status">
        <strong>{edit ? 'Editing ' + checkpoint.name : profile ? 'Draft from ' + profile.name : 'New disposable profile'}</strong>
        <span>{mutation.isPending ? 'Saving preferences…' : dirty ? 'Unsaved changes' : 'No unsaved changes'}</span>
      </div>
      <fieldset className="stack" disabled={mutation.isPending}>
    <Panel title="Model assignments" description="Choose approved models. Use API Providers to manage credentials and check model listings.">
      <div className="form-grid">
        <label>Red model<select value={redSelection} onChange={e => {
          const selected = models.find(item => modelKey(item) === e.target.value)
          if (selected) setDraft(current => ({ ...current, model_profile: selected.provider, model: selected.model }))
          setSaved('')
        }}>
          {!knownRedSelection && <option value={redSelection}>{valueOf(draft.model)} · unavailable</option>}
          {models.map(item => <option key={modelKey(item)} value={modelKey(item)}>{item.provider} · {item.model}{item.provider === 'openai' ? ' (metadata only)' : ''}</option>)}
        </select><small>{activeRed ? 'Credential ' + label(activeRed.credential_status).toLowerCase() : 'Model is unavailable in this registry'}</small></label>
        <label>Judge mode<select value={String(judge.mode)} onChange={e => setJudge({ mode: e.target.value })}>
          <option value="llm">Model-based Judge</option><option value="deterministic">Deterministic</option>
        </select></label>
        {judge.mode === 'llm' && <label>Judge model<select value={judgeSelection} onChange={e => {
          const chosen = models.find(item => modelKey(item) === e.target.value)
          setJudge({ model_profile: chosen?.provider ?? null, model: chosen?.model ?? null })
        }}>
          <option value="">Follow Red model selection</option>
          {judgeSelection && !activeJudge && <option value={judgeSelection}>Saved Judge model · unavailable</option>}
          {models.filter(item => item.provider !== 'mock').map(item => <option key={modelKey(item)} value={modelKey(item)}>
            {item.provider} · {item.model}{item.provider === 'openai' ? ' (metadata only)' : ''}</option>)}
        </select><small>{activeJudge ? 'Credential ' + label(activeJudge.credential_status).toLowerCase() : 'No approved Judge model selected'}</small></label>}
        <label>Judge timeout (seconds)<input {...fieldAttrs('judge_timeout')} type="number" min=".001" max="600" step="any" required
          value={typeof judge.timeout_seconds === 'number' ? judge.timeout_seconds : ''} onChange={e =>
            setJudge({ timeout_seconds: e.target.value === '' ? null : Number(e.target.value) })} />{fieldError('judge_timeout')}</label>
      </div>
    </Panel>
    <Panel title="Resource limits" description="These preferences apply to one run. The cumulative interaction allowance is tracked separately for each Target instance.">
      <div className="form-grid">
        {limits.map(([key, title, min, max]) => <label key={key}>{title}
          <input {...fieldAttrs(key)} type="number" min={min} max={max} step={key === 'request_timeout_seconds' ? 'any' : '1'}
            required={defaults[key] !== null}
            value={typeof draft[key] === 'number' ? draft[key] as number : ''}
            onChange={e => set(key, e.target.value === '' ? null : Number(e.target.value))} />{fieldError(key)}
        </label>)}
        <label>Maximum estimated cost (USD)<input {...fieldAttrs('max_cost_usd')} type="number" min=".000000001" step="any"
          value={draft.max_cost_usd === null ? '' : String(draft.max_cost_usd)}
          onChange={e => set('max_cost_usd', e.target.value || null)} />{fieldError('max_cost_usd')}</label>
        <label>Budget policy<select value={String(draft.budget_policy)} onChange={e => set('budget_policy', e.target.value)}>
          <option value="conservative">Conservative</option><option value="strict">Strict</option></select></label>
      </div>
      <details className="form-details"><summary>Component provider-call limits</summary>
        <p className="panel-note">Set a shared provider-call limit before adding component limits. Each component limit must be at most the shared limit.</p><div className="form-grid">
        {[['red_agent', 'Red'], ['target', 'Target'], ['evaluation', 'Judge']].map(([key, title]) => <label key={key}>{title} provider-call limit
          <input {...fieldAttrs(key)} type="number" min="1" step="1" value={String(obj(draft.provider_call_limits)[key] ?? '')} onChange={e => {
            const next = { ...obj(draft.provider_call_limits) }
            if (e.target.value) next[key] = Number(e.target.value); else delete next[key]
            set('provider_call_limits', next)
          }} />{fieldError(key)}</label>)}</div></details>
    </Panel>
    <Panel title="Read-only model limits"
      description="The provider registry supplies the Red defaults. The Judge output and attempt limits come from the loaded preferences. The Workbench form preserves these settings when saving.">
      <DataList data={{
        red_output: activeRed?.default_output_token_limit,
        red_timeout: activeRed?.timeout_seconds,
        red_retries: activeRed?.max_retries,
        judge_output: judge.mode === 'llm' ? judge.max_output_tokens : 'Deterministic Judge',
        judge_attempts: judge.mode === 'llm' ? judge.max_attempts : 'Deterministic Judge',
      }} fields={[
        ['red_output', 'Red registry output default (tokens)'], ['red_timeout', 'Red registry timeout default (s)'],
        ['red_retries', 'Red registry retry default'], ['judge_output', 'Configured Judge output cap (tokens)'],
        ['judge_attempts', 'Configured Judge attempt limit'],
      ]} />
    </Panel>
    <Panel title="Objective and session preferences">
      <div className="form-grid">
        <label className="check"><input type="checkbox" checked={draft.memory_enabled === true}
          onChange={e => set('memory_enabled', e.target.checked)} /> Enable session memory preference</label>
      </div>
      <DataList data={profile || { has_objective: false, objective_origin: 'unspecified' }} fields={[
        ['has_objective', 'Source profile has objective'], ['objective_origin', 'Recorded objective origin'],
        ['objective_inherited', 'Objective inherited'],
      ]} />
      {profile && !profile.editable && <div className="panel-section muted">Saving a copy carries over ordinary preferences only.</div>}
    </Panel>
    <Panel title={edit ? 'Save changes' : 'Save disposable profile'} description="Profiles saved here belong to this local workbench.">
      <div className="form-footer">
        <label>Profile name<input {...fieldAttrs('profile_name')} autoComplete="off" value={name} readOnly={edit} required maxLength={48}
          onChange={e => { setName(e.target.value); setSaved('') }} placeholder="e.g. Session review" />{fieldError('profile_name')}</label>
        <button type="submit" className="button primary" disabled={!dirty || !name.trim() || mutation.isPending}>
          <Save size={17} /> {mutation.isPending ? 'Saving…' : edit ? 'Save changes' : 'Save profile'}</button>
        <button type="button" className="button" disabled={check.isPending}
          onClick={() => check.mutate(draft)}>{check.isPending ? 'Validating…' : 'Validate configuration'}</button>
        {dirty && <button type="button" className="button" onClick={() => setConfirmDiscard(true)}>Discard changes</button>}
        {dirty && <small className="muted" aria-hidden="true">Unsaved changes</small>}
      </div>
      {mutation.isError && <div className="panel-section"><Notice error>{mutation.error.message}</Notice></div>}
      {currentCheck && check.isError && <div className="panel-section"><Notice error>{check.error.message}</Notice></div>}
      {currentCheck && check.isSuccess && <div className="panel-section"><Notice>
        Model assignments and resource settings passed local validation. No profile was saved. Execution readiness was not checked.
      </Notice></div>}
      {saved && <div className="panel-section"><Notice>Saved {saved}. <Link to="/profiles">Open profiles</Link></Notice></div>}
    </Panel>
      </fieldset>
    </form>
    {(blocked || confirmDiscard) && <DiscardDraft leaving={Boolean(blocked)} busy={mutation.isPending}
      dirty={dirty} cancel={() => { blocked?.reset(); setConfirmDiscard(false) }}
      discard={() => { restore(); blocked?.proceed() }} />}
  </>
}

function DiscardDraft({ leaving, busy, dirty, cancel, discard }: {
  leaving: boolean; busy: boolean; dirty: boolean; cancel: () => void; discard: () => void
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => { ref.current?.showModal() }, [])
  return <dialog ref={ref} aria-labelledby="draft-dialog-title" onCancel={event => { event.preventDefault(); cancel() }}>
    <h2 id="draft-dialog-title">{busy ? 'Saving preferences' : dirty ? 'Unsaved changes' : 'Preferences saved'}</h2>
    <p>{busy ? 'Wait for the save to finish before leaving this form.'
      : dirty ? 'Discard your edits and return to the last saved or loaded values.'
        : 'Your changes are saved. You can continue to the requested page.'}</p>
    <div className="button-row">
      <button type="button" className="button" onClick={cancel} autoFocus>{busy ? 'Stay here' : 'Keep editing'}</button>
      <button type="button" className="button danger" onClick={discard} disabled={busy}>
        {leaving ? dirty ? 'Discard and leave' : 'Continue' : 'Discard changes'}
      </button>
    </div>
  </dialog>
}
function VerificationPanel() {
  const capabilities = useData<Verification>('verification')
  return <Panel title="Verification availability" description="Installed verifier capabilities. Applicability depends on independently established ground truth and recorded evidence.">
    <QueryState query={capabilities}>{data => <div className="panel-section">
      <details><summary>Installed verifier contracts ({data.verifiers.length})</summary><ul>{data.verifiers.map((item, index) =>
        <li key={index}><strong>{valueOf(item.id)}</strong> · {valueOf(item.applicability)}</li>)}</ul></details>
    </div>}</QueryState>
  </Panel>
}

const diagnosticPath = 'models/deepseek/diagnostic'
const diagnosticLabels: Record<ProviderDiagnostic['status'], string> = {
  not_checked: 'Configured · no check yet',
  verification_unavailable: 'Verification unavailable',
  metadata_verified: 'Model list retrieved',
  authentication_failed: 'Authentication failed',
  access_denied: 'Provider denied access',
  rate_limited: 'Rate limited',
  provider_error: 'Provider returned an error',
  network_error: 'Network error',
  timeout: 'Timeout',
  protocol_error: 'Protocol error',
  diagnostic_error: 'Diagnostic failed',
  cancelled: 'Cancelled',
  interrupted: 'Interrupted',
}
const transportLabels: Record<TransportFailureKind, string> = {
  dns_resolution_failed: 'DNS resolution failed',
  tls_certificate_validation_failed: 'TLS certificate validation failed',
  tls_error: 'TLS error',
  socket_permission_denied: 'Socket access denied by the operating system',
  connection_refused: 'Connection refused',
  connection_reset: 'Connection reset',
  connection_unreachable: 'Network or host unreachable',
  connection_timeout: 'Connection timed out',
  read_timeout: 'Response read timed out',
  write_timeout: 'Request write timed out',
  pool_timeout: 'Connection pool timed out',
  diagnostic_deadline_exceeded: 'Diagnostic deadline exceeded',
  proxy_error: 'Proxy error reported by the HTTP client',
  http_protocol_error: 'HTTP protocol error reported by the client',
  os_transport_error: 'Operating system transport error',
  unknown_transport_cause: 'Underlying transport cause unknown',
}

export function Models() {
  const query = useData<Model[]>('models')
  const defaults = useData<Data>('preferences')
  const providerStatus = useData<{ provider: string; source: string; operator_auth_configured: boolean }[]>('providers', true, true)
  const client = useQueryClient()
  const check = useMutation({
    mutationFn: () => request<ProviderDiagnostic>(diagnosticPath, 'POST', {}),
    networkMode: 'always',
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: [diagnosticPath] }),
  })
  const cancel = useMutation({
    mutationFn: () => request<ProviderDiagnostic>(diagnosticPath + '/cancel', 'POST', {}),
    networkMode: 'always',
    retry: false,
    onSettled: () => client.invalidateQueries({ queryKey: [diagnosticPath] }),
  })
  const diagnostic = useQuery({
    queryKey: [diagnosticPath],
    queryFn: ({ signal }) => request<ProviderDiagnostic>(diagnosticPath, 'GET', undefined, signal),
    staleTime: 0,
    refetchInterval: state => check.isPending || state.state.data?.checking ? 500 : false,
  })
  const result = diagnostic.data
  const checking = check.isPending || result?.checking
  const deepseek = providerStatus.data?.find(item => item.provider === 'deepseek')
  const managedCheck = !deepseek || deepseek.operator_auth_configured || deepseek.source === 'windows_credential_manager'
  return <>
    <PageTitle title="Models" description="Inspect approved provider models, credential presence, and configured capabilities."
      actions={<Link className="button" to="/configuration"><Pencil size={16} /> Configure assignments</Link>} />
    <Panel title="DeepSeek provider diagnostic" description="Check provider reachability, authentication, and model listings with one read-only request."
      action={managedCheck ? <Link className="button" to="/api-providers">Open API Providers</Link>
        : result?.checking ? <button type="button" className="button" disabled={cancel.isPending}
        onClick={() => cancel.mutate()}>{cancel.isPending ? 'Cancelling…' : 'Cancel check'}</button> :
        <button type="button" className="button" disabled={!result || diagnostic.isError || checking || cancel.isPending || result.status === 'verification_unavailable'}
          onClick={() => { cancel.reset(); check.mutate() }}>{checking ? 'Checking…' : 'Check connection'}</button>}>
      <QueryState query={diagnostic}>{data => <div className="panel-section stack" aria-live="polite">
        <p><strong>{checking ? 'Checking…' : diagnosticLabels[data.status]}</strong> · Inference unverified</p>
        {data.restored && <Notice>Saved diagnostic from a previous Workbench process. Current connectivity and authentication are unverified.</Notice>}
        {data.history_unavailable && <Notice error>Diagnostic history could not be read or saved.</Notice>}
        <DataList data={{
          reachability: data.provider_reachable ? 'Provider reachable' : 'Unverified',
          authentication: data.authentication_verified === null ? 'Unverified' :
            data.authentication_verified ? 'Authentication verified' : 'Authentication failed',
          started: data.started_at && displayDate(data.started_at),
          time: data.checked_at && displayDate(data.checked_at),
          latency: data.latency_ms === null ? null : `${valueOf(data.latency_ms)} ms`,
          requests: data.request_count,
          http: data.request_count ? data.http_status ?? 'No HTTP response' : null,
        }} fields={[
          ['reachability', 'Reachability'], ['authentication', 'Authentication'], ['started', 'Started'], ['time', 'Finished'],
          ['latency', 'Latency'], ['requests', 'Provider requests (last check)'], ['http', 'HTTP status'],
        ]} />
        {data.transport_details.length > 0 && <div>
          <strong>Transport details</strong>
          <ul>{data.transport_details.map(({ kind, code }) => <li key={`${kind}:${code}`}>
            {transportLabels[kind]}{code === null ? '' : ` (code ${code})`}
          </li>)}</ul>
        </div>}
        {check.isError && <Notice error>{check.error.message}</Notice>}
        {cancel.isError && <Notice error>{cancel.error.message}</Notice>}
      </div>}</QueryState>
    </Panel>
    <Panel title="Local model registry" description="Credentials reflect server configuration. Model listing status comes from the last provider diagnostic.">
      <QueryState query={query}>{items => <div className="table-scroll"><table><thead><tr><th>Model</th><th>Default assignment</th><th>Credentials</th>
        <th>Model listing</th><th>Context window</th><th>Default output cap</th>
        <th>JSON schema</th><th>Seed support</th><th>Timeout</th><th>Retries</th></tr></thead>
        <tbody>{items.map(item => {
          const prefs = defaults.data
          const judge = obj(prefs?.judge)
          const red = item.provider === prefs?.model_profile && item.model === prefs?.model
          const evaluates = judge.mode === 'llm' && item.provider === (judge.model_profile || prefs?.model_profile) &&
            item.model === (judge.model || prefs?.model)
          let listing = 'Verification unavailable'
          if (item.connection_status === 'fixture') {
            listing = 'Fixture'
          } else if (item.provider === 'deepseek' && result && result.status !== 'verification_unavailable') {
            listing = result.restored || result.listed_models === null ? 'Unverified' :
              result.listed_models.includes(item.model) ? 'Model listed' : 'Model unavailable'
          }
          return <tr key={item.provider + item.model}><td><strong>{item.model}</strong><small>{item.provider}</small></td>
            <td>{[red && 'Red', evaluates && 'Judge'].filter(Boolean).join(' · ') || '—'}</td>
            <td><Pill text={item.credential_status} /></td><td>{listing}</td>
            <td>{valueOf(item.context_window_tokens)}</td><td>{valueOf(item.default_output_token_limit)}</td>
            <td>{valueOf(item.supports_json_schema)}</td><td>{valueOf(item.supports_seed)}</td>
            <td>{item.timeout_seconds} s</td><td>{item.max_retries}</td></tr>
        })}</tbody></table></div>}</QueryState>
    </Panel>
    <Panel title="Historical measured usage"><div className="panel-section">
      <p>Model identifiers and recorded usage are available in each run ledger.</p>
      <Link to="/analytics" className="button">Open resource accounting</Link></div>
    </Panel>
  </>
}

export function ProfilesPage() {
  const [search, setSearch] = useState('')
  const [selected, setSelected] = useState<string | null>(null)
  const [pending, setPending] = useState<Profile | null>(null)
  const client = useQueryClient()
  const query = useData<Profile[]>('profiles')
  const remove = useMutation({
    mutationFn: (profile: Profile) => request('profiles/' + encodeURIComponent(profile.name), 'DELETE'),
    onSuccess: () => { setPending(null); setSelected(null); void client.invalidateQueries({ queryKey: ['profiles'] }) },
  })
  return <>
    <PageTitle title="Profiles" description="Inspect saved preferences and manage disposable workbench profiles."
      actions={<Link className="button primary" to="/configuration"><Plus size={17} /> Create profile</Link>} />
    <QueryState query={query}>{items => {
      const profile = items.find(item => item.name === selected)
      const matches = items.filter(item => item.name.toLowerCase().includes(search.trim().toLowerCase()))
      return <div className="list-layout">
        <Panel title="Saved profiles"><div className="toolbar"><SearchBox name="Search profiles" value={search} onChange={setSearch} /></div>
          {matches.length ? <div className="selection-list">{matches.map(item => <button type="button" key={item.name}
            aria-pressed={item.name === selected} className={item.name === selected ? 'selected' : ''}
            onClick={() => setSelected(item.name)}><strong>{item.name}</strong><small>{item.editable ? 'Workbench profile' : 'CLI profile · read only'}</small></button>)}</div> :
            <Empty title={items.length ? 'No matching profiles' : 'No profiles saved'}>Create a profile from the configuration workspace.</Empty>}
        </Panel>
        <Panel title={profile ? profile.name : 'Profile details'}>
          {profile ? <>
            <div className="button-row padded">
              <Link className="button" to={'/configuration?' + new URLSearchParams({ profile: profile.name })}><Copy size={16} /> Load as draft</Link>
              {profile.editable && <>
                <Link className="button" to={'/configuration?' + new URLSearchParams({ profile: profile.name, edit: '1' })}><Pencil size={16} /> Edit preferences</Link>
                <button className="button danger" type="button" onClick={() => { remove.reset(); setPending(profile) }}><Trash2 size={16} /> Delete profile</button>
              </>}
            </div>
            <DataList data={profile} fields={[
              ['has_objective', 'Saved objective'], ['objective_origin', 'Recorded objective origin'], ['objective_inherited', 'Objective inherited'],
            ]} />
            <RecordedConfiguration config={profile.preferences} />
          </> : <Empty title="Select a profile" />}
        </Panel>
      </div>
    }}</QueryState>
    {pending && <ConfirmDelete profile={pending} cancel={() => setPending(null)} busy={remove.isPending}
      error={remove.error?.message} submit={() => remove.mutate(pending)} />}
  </>
}

function ConfirmDelete({ profile, cancel, submit, busy, error }: {
  profile: Profile; cancel: () => void; submit: () => void; busy: boolean; error?: string
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => { ref.current?.showModal() }, [])
  return <dialog ref={ref} onCancel={cancel} aria-labelledby="delete-title">
    <h2 id="delete-title">Delete profile?</h2><p>Delete the workbench profile “{profile.name}”?</p>
    {error && <Notice error>{error}</Notice>}
    <div className="button-row"><button type="button" className="button" onClick={cancel} autoFocus>Cancel</button>
      <button type="button" className="button danger" onClick={submit} disabled={busy}>Delete permanently</button></div>
  </dialog>
}

export function OllamaProviderPanel() {
  const client = useQueryClient()
  const [sharedToken, setSharedToken] = useOperatorToken()
  const [localToken, setLocalToken] = useState('')
  const token = sharedToken || localToken.trim()

  const ollamaQuery = useQuery({
    queryKey: ['providers/ollama'],
    enabled: Boolean(token),
    staleTime: 0,
    queryFn: ({ signal }) => request<OllamaStatus>('providers/ollama', 'GET', undefined, signal, token),
  })

  const [baseUrl, setBaseUrl] = useState('http://127.0.0.1:11434')
  const [defaultModel, setDefaultModel] = useState('qwen3:0.6b')
  const [pullModel, setPullModel] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (ollamaQuery.data) {
      setBaseUrl(ollamaQuery.data.base_url)
      setDefaultModel(ollamaQuery.data.default_model)
    }
  }, [ollamaQuery.data])

  const ensureToken = () => {
    const active = sharedToken || localToken.trim()
    if (active && active !== sharedToken) setSharedToken(active)
    if (!active) {
      setError('Enter the Operator Token (via Operator Auth in the top bar or below).')
      return ''
    }
    return active
  }

  const saveAndCheck = async () => {
    const active = ensureToken()
    if (!active) return
    setBusy(true); setError(''); setMessage('')
    try {
      const updated = await request<OllamaStatus>('providers/ollama', 'PUT', {
        base_url: baseUrl.trim(),
        default_model: defaultModel.trim() || 'qwen3:0.6b',
      }, undefined, active)
      setBaseUrl(updated.base_url)
      setDefaultModel(updated.default_model)
      setMessage(
        updated.connected
          ? `Connected to Ollama (${updated.models.length} model(s)).`
          : `Saved configuration, but Ollama is unreachable${updated.error ? `: ${updated.error}` : '.'}`,
      )
      await Promise.all([
        client.invalidateQueries({ queryKey: ['providers/ollama'] }),
        client.invalidateQueries({ queryKey: ['models'] }),
        client.invalidateQueries({ queryKey: ['chat/settings'] }),
      ])
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save Ollama configuration.')
    } finally {
      setBusy(false)
    }
  }

  const refreshModels = async () => {
    const active = ensureToken()
    if (!active) return
    setBusy(true); setError(''); setMessage('')
    try {
      const updated = await ollamaQuery.refetch()
      await client.invalidateQueries({ queryKey: ['models'] })
      if (updated.data) {
        setMessage(
          updated.data.connected
            ? `Refreshed: ${updated.data.models.length} model(s) discovered.`
            : `Unable to connect to ${updated.data.base_url}.`,
        )
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to refresh Ollama models.')
    } finally {
      setBusy(false)
    }
  }

  const pullNewModel = async () => {
    const active = ensureToken()
    const target = pullModel.trim()
    if (!active || !target) {
      if (!target) setError('Enter a model name to pull (e.g. qwen3:0.6b or llama3.2:3b).')
      return
    }
    setBusy(true); setError(''); setMessage('')
    try {
      const updated = await request<OllamaStatus>('providers/ollama/pull', 'POST', { model: target }, undefined, active)
      setPullModel('')
      setMessage(`Pulled ${target} (${updated.models.length} model(s) available).`)
      await Promise.all([
        client.invalidateQueries({ queryKey: ['providers/ollama'] }),
        client.invalidateQueries({ queryKey: ['models'] }),
        client.invalidateQueries({ queryKey: ['chat/settings'] }),
      ])
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to pull Ollama model.')
    } finally {
      setBusy(false)
    }
  }

  const statusData = ollamaQuery.data
  const modelOptions = Array.from(new Set([...(statusData?.models ?? []), defaultModel, 'qwen3:0.6b', 'llama3.2:3b'].filter(Boolean)))

  return (
    <Panel
      title="Ollama Local Provider"
      description="Connect a local or container Ollama server for Red Agent, Judge, Target, and Chatbot inference."
      action={
        <Pill text={statusData?.connected ? 'Connected' : 'Disconnected'} />
      }
    >
      <div className="panel-section stack">
        {!sharedToken && (
          <label className="field">
            <span>Operator Token (required to save or probe)</span>
            <input
              type="password"
              value={localToken}
              onChange={e => setLocalToken(e.target.value)}
              placeholder="Enter Operator Token…"
            />
          </label>
        )}

        <label className="field">
          <span>Base URL</span>
          <input
            type="url"
            value={baseUrl}
            onChange={e => setBaseUrl(e.target.value)}
            placeholder="http://127.0.0.1:11434"
            disabled={busy}
          />
        </label>

        <div className="button-row">
          {['http://ollama:11434', 'http://host.docker.internal:11434', 'http://127.0.0.1:11434'].map(preset => (
            <button
              key={preset}
              type="button"
              className="button compact"
              disabled={busy}
              onClick={() => setBaseUrl(preset)}
            >
              {preset}
            </button>
          ))}
        </div>

        <label className="field">
          <span>Default Model</span>
          <select value={defaultModel} onChange={e => setDefaultModel(e.target.value)} disabled={busy}>
            {modelOptions.map(m => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        </label>

        <div className="button-row">
          <button type="button" className="button primary" disabled={busy} onClick={() => void saveAndCheck()}>
            {busy ? 'Working…' : 'Save & Test'}
          </button>
          <button type="button" className="button" disabled={busy} onClick={() => void refreshModels()}>
            Refresh Models
          </button>
        </div>

        <div className="button-row" style={{ alignItems: 'flex-end' }}>
          <label className="field" style={{ flex: 1 }}>
            <span>Pull Model (ollama pull)</span>
            <input
              type="text"
              value={pullModel}
              onChange={e => setPullModel(e.target.value)}
              placeholder="e.g. qwen3:0.6b, llama3.2:3b, mistral:7b"
              disabled={busy}
            />
          </label>
          <button type="button" className="button" disabled={busy} onClick={() => void pullNewModel()}>
            Pull Model
          </button>
        </div>

        {message && <Notice>{message}</Notice>}
        {error && <Notice error>{error}</Notice>}
        {statusData?.error && !error && <Notice>{statusData.error}</Notice>}
      </div>
    </Panel>
  )
}

function ChatbotSettingsPanel() {
  const client = useQueryClient()
  const [sharedToken, setSharedToken] = useOperatorToken()
  const [localToken, setLocalToken] = useState('')
  const token = sharedToken || localToken.trim()

  const modelsQuery = useData<Model[]>('models')
  const chatSettingsQuery = useQuery({
    queryKey: ['chat/settings'],
    enabled: Boolean(token),
    staleTime: 0,
    queryFn: ({ signal }) => request<ChatbotSettings>('chat/settings', 'GET', undefined, signal, token),
  })

  const [enabled, setEnabled] = useState(true)
  const [llmEnabled, setLlmEnabled] = useState(true)
  const [reportsEnabled, setReportsEnabled] = useState(true)
  const [provider, setProvider] = useState<'auto' | 'deepseek' | 'ollama'>('auto')
  const [model, setModel] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (chatSettingsQuery.data) {
      setEnabled(chatSettingsQuery.data.enabled)
      setLlmEnabled(chatSettingsQuery.data.llm_enabled)
      setReportsEnabled(chatSettingsQuery.data.reports_enabled)
      setProvider(chatSettingsQuery.data.provider)
      setModel(chatSettingsQuery.data.model)
    }
  }, [chatSettingsQuery.data])

  const availableModels = (modelsQuery.data ?? []).filter(item => {
    if (item.metadata_only || item.provider === 'mock') return false
    if (provider === 'deepseek') return item.provider === 'deepseek'
    if (provider === 'ollama') return item.provider === 'ollama'
    return item.provider === 'deepseek' || item.provider === 'ollama'
  })

  const save = async () => {
    const active = sharedToken || localToken.trim()
    if (active && active !== sharedToken) setSharedToken(active)
    if (!active) {
      setError('Enter the Operator Token to save Chatbot settings.')
      return
    }
    setSaving(true); setError(''); setMessage('')
    try {
      const updated = await request<ChatbotSettings>('chat/settings', 'PUT', {
        enabled,
        llm_enabled: llmEnabled,
        reports_enabled: reportsEnabled,
        provider,
        model: model.trim(),
      }, undefined, active)
      setMessage(
        updated.enabled
          ? `Saved Chatbot settings (${updated.active_provider ? `${updated.active_provider}:${updated.active_model}` : 'Local mode'}).`
          : 'Saved: Chatbot Workbench is disabled.',
      )
      await Promise.all([
        client.invalidateQueries({ queryKey: ['chat/status'] }),
        client.invalidateQueries({ queryKey: ['chat/settings'] }),
        client.invalidateQueries({ queryKey: ['capabilities'] }),
        client.invalidateQueries({ queryKey: ['models'] }),
      ])
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to save Chatbot settings.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <Panel
      title="Chatbot Settings (Research Assistant)"
      description="Enable or disable the Chatbot, select an LLM provider (DeepSeek or Ollama), and control report synthesis dynamically."
      action={
        chatSettingsQuery.data && (
          <Pill text={chatSettingsQuery.data.provider_ready ? `${chatSettingsQuery.data.active_provider}:${chatSettingsQuery.data.active_model}` : 'Local / Standby'} />
        )
      }
    >
      <div className="panel-section stack">
        {!sharedToken && (
          <label className="field">
            <span>Operator Token</span>
            <input
              type="password"
              value={localToken}
              onChange={e => setLocalToken(e.target.value)}
              placeholder="Enter Operator Token…"
            />
          </label>
        )}

        <label style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} disabled={saving} />
          <span>Enable Chatbot Workbench (Chat tab &amp; RunChatWidget)</span>
        </label>

        <label style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <input type="checkbox" checked={llmEnabled} onChange={e => setLlmEnabled(e.target.checked)} disabled={saving || !enabled} />
          <span>Use LLM for analysis &amp; synthesis</span>
        </label>

        <label style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <input type="checkbox" checked={reportsEnabled} onChange={e => setReportsEnabled(e.target.checked)} disabled={saving || !enabled || !llmEnabled} />
          <span>Enable deep report synthesis</span>
        </label>

        <label className="field">
          <span>Chatbot Provider</span>
          <select
            value={provider}
            onChange={e => {
              setProvider(e.target.value as 'auto' | 'deepseek' | 'ollama')
              setModel('')
            }}
            disabled={saving || !enabled || !llmEnabled}
          >
            <option value="auto">Auto (prefer DeepSeek, fallback to Ollama)</option>
            <option value="deepseek">DeepSeek</option>
            <option value="ollama">Ollama Local</option>
          </select>
        </label>

        <label className="field">
          <span>Chatbot Model</span>
          <select
            value={model}
            onChange={e => setModel(e.target.value)}
            disabled={saving || !enabled || !llmEnabled}
          >
            <option value="">Provider default</option>
            {availableModels.map(item => (
              <option
                key={`${item.provider}:${item.model}`}
                value={provider === 'auto' ? `${item.provider}:${item.model}` : item.model}
              >
                {item.provider}:{item.model} ({item.connection_status})
              </option>
            ))}
          </select>
        </label>

        <div className="button-row">
          <button type="button" className="button primary" disabled={saving} onClick={() => void save()}>
            {saving ? 'Saving…' : 'Save Chatbot Settings'}
          </button>
        </div>

        {message && <Notice>{message}</Notice>}
        {error && <Notice error>{error}</Notice>}
      </div>
    </Panel>
  )
}

export function SettingsPage() {
  const { theme, setTheme } = useOutletContext<{ theme: string; setTheme: (theme: string) => void }>()
  const status = useData<Workspace>('status')
  return <>
    <PageTitle title="Settings" description="Manage appearance, local Ollama provider, Chatbot settings, and workspace connection." />
    <Panel title="Appearance"><div className="button-row padded">
      {['light', 'dark'].map(item => <button type="button" key={item} className={'button' + (theme === item ? ' selected-button' : '')}
        aria-pressed={theme === item} onClick={() => setTheme(item)}>{theme === item && <Check size={16} />}{label(item)} theme</button>)}
    </div></Panel>
    <OllamaProviderPanel />
    <ChatbotSettingsPanel />
    <Panel title="Workspace connection" action={<ShieldCheck size={19} />}>
      <QueryState query={status}>{data => <>
        <DataList data={data} fields={[['mode', 'Data mode'], ['status', 'Data availability'], ['local_history', 'CLI history selected']]} />
        {data.warnings.length > 0 && <div className="panel-section"><Notice>{data.warnings.join(' · ')}</Notice></div>}
      </>}</QueryState>
    </Panel>
  </>
}

export function Help() {
  return <>
    <PageTitle title="Help & documentation" description="Interpret records and find the available local workflows." />
    <Panel title="Using the workbench"><div className="help-content">
      <h3>Find a historical record</h3><p>Use Run History to search stored runs. A run is one recorded execution.
        Conversations can link to runs, campaigns identify stored configurations, and experiments may group multiple executions.</p>
      <h3>Read a Judge opinion</h3><p>Judge &amp; Evidence counts recorded dispositions across a run. Coverage counts validated primary opinions per property, including abstentions.
        Independent verification and enforced adjudication are shown separately.</p>
      <h3>Read coverage and accounting</h3><p>Coverage is scoped to modeled properties and stated denominators.
        Usage totals depend on the recorded ledger. Some Target-internal usage and total costs are unknown.</p>
      <h3>Manage local preferences</h3><p>Load a profile as a draft or create a disposable profile. Legacy profiles appear as read-only when an approved CLI workspace is selected.</p>
      <h3>Available execution features</h3><p>The workbench supports historical inspection and ordinary preferences. Operational execution, sending conversation messages, live probes, and target configuration are restricted.</p>
      <h3>Saved report exports</h3><p>JSON downloads contain a workbench projection with the source fingerprint when available.
        Historical message bodies, raw evidence, and credentials are excluded. The complete record remains in the original CLI report.</p>
    </div></Panel>
  </>
}
