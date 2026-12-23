import { useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { displayDate, label, request, useOperatorToken, type ProviderDiagnostic } from './api'
import { OllamaProviderPanel } from './preferences'
import { DataList, Notice, PageTitle, Panel, QueryState } from './ui'

type Provider = 'deepseek' | 'openai'
type InferenceStatus = {
  state: 'idle' | 'running' | 'completed' | 'failed' | 'interrupted'
  requested_model: string | null; returned_model: string | null; started_at: string | null
  finished_at: string | null; latency_ms: number | null; http_status: number | null
  request_count: 0 | 1 | null; input_tokens: number | null; output_tokens: number | null
  total_tokens: number | null; finish_reason: 'stop' | 'length' | null
  failure: ProviderDiagnostic['status'] | null; history_unavailable: boolean
}
type InferenceConfirmation = { confirmation_id: string; model: string; prompt: string }
type ProviderStatus = {
  provider: Provider
  source: 'windows_credential_manager' | 'encrypted_local_file' | 'environment' | 'none'
  credential_status: 'configured' | 'missing' | 'unusable'
  masked_suffix?: string | null
  storage_available: boolean
  operator_auth_configured: boolean
  diagnostic: ProviderDiagnostic
  inference?: InferenceStatus | null
  inference_models?: string[]
}
const statusText: Record<ProviderDiagnostic['status'], string> = {
  not_checked: 'Unverified', verification_unavailable: 'Verification unavailable',
  metadata_verified: 'Connected · model list verified', authentication_failed: 'Authentication rejected',
  access_denied: 'Provider denied access', rate_limited: 'Rate limited', provider_error: 'Provider error',
  network_error: 'Network error', timeout: 'Timeout', protocol_error: 'Invalid provider response',
  diagnostic_error: 'Diagnostic failed', cancelled: 'Cancelled', interrupted: 'Interrupted',
}
const sources = {
  windows_credential_manager: 'Windows Credential Manager',
  encrypted_local_file: 'Encrypted local vault',
  environment: 'Server environment',
  none: 'None',
}

export function ApiProviders() {
  const [provider, setProvider] = useState<Provider>('deepseek')
  const [visible, setVisible] = useState(false)
  const [busy, setBusy] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [confirmRemove, setConfirmRemove] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [selectedModel, setSelectedModel] = useState('')
  const [confirmation, setConfirmation] = useState<InferenceConfirmation | null>(null)
  const [response, setResponse] = useState<{ finishedAt: string | null; text: string } | null>(null)
  const apiKey = useRef<HTMLInputElement>(null)
  const [sharedToken, setSharedToken] = useOperatorToken()
  const [localTokenDraft, setLocalTokenDraft] = useState('')
  const client = useQueryClient()
  const query = useQuery({
    queryKey: ['providers'], staleTime: 0,
    queryFn: ({ signal }) => request<ProviderStatus[]>('providers', 'GET', undefined, signal),
    refetchInterval: query => busy || query.state.data?.some(
      item => item.diagnostic.checking || item.inference?.state === 'running',
    ) ? 500 : false,
  })
  const clear = () => {
    if (apiKey.current) apiKey.current.value = ''
    setVisible(false)
  }
  const resolveToken = () => {
    const val = sharedToken || localTokenDraft.trim()
    if (val && val !== sharedToken) setSharedToken(val)
    return val
  }
  const send = async (suffix: string, method: string, body?: unknown, cancel = false) => {
    const operator = resolveToken()
    if (!operator) { setError('Enter the Workbench operator token (via header Operator Auth or below).'); return }
    setError('')
    setMessage('')
    if (cancel) setStopping(true)
    else setBusy(true)
    try {
      const updated = await request<ProviderStatus>(`providers/${provider}/${suffix}`, method, body, undefined, operator)
      if (suffix === 'credential') {
        if (method === 'DELETE') {
          setMessage('Stored credential removed.')
        } else {
          const storeLabel = sources[updated.source] || updated.source
          const suffixNote = updated.masked_suffix ? ` (${updated.masked_suffix})` : ''
          setMessage(`API key saved successfully to ${storeLabel}${suffixNote}.`)
        }
        void client.invalidateQueries({ queryKey: ['models'] })
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Provider operation failed.')
    } finally {
      await query.refetch()
      if (cancel) setStopping(false)
      else setBusy(false)
    }
  }
  const save = () => {
    const key = apiKey.current?.value ?? ''
    clear()
    if (!key) { setError('Enter an API key.'); return }
    void send('credential', 'PUT', { key })
  }
  const inferenceAction = async (model: string, confirmed?: InferenceConfirmation) => {
    const operator = resolveToken()
    if (!operator) { setError('Enter the Workbench operator token (via header Operator Auth or below).'); return }
    setBusy(true)
    setError('')
    setMessage('')
    try {
      if (confirmed) {
        setConfirmation(null)
        setResponse(null)
        const result = await request<{ diagnostic: InferenceStatus; response_text: string | null }>(
          'providers/deepseek/inference', 'POST', { confirmation_id: confirmed.confirmation_id },
          undefined, operator,
        )
        if (result.response_text) setResponse({ finishedAt: result.diagnostic.finished_at, text: result.response_text })
      } else {
        const pending = await request<InferenceConfirmation>(
          'providers/deepseek/inference/confirmation', 'POST', { model }, undefined, operator,
        )
        setConfirmation(pending)
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Inference diagnostic failed.')
    } finally {
      await query.refetch()
      setBusy(false)
    }
  }
  return <>
    <PageTitle title="API Providers" description="Manage local provider credentials and verify model listings."
      actions={<Link className="button" to="/configuration">Configure Red and Judge</Link>} />
    <Panel title="Provider credentials">
      <QueryState query={query}>{data => {
        const current = data.find(item => item.provider === provider)
        if (!current) return <Notice error>Provider status is unavailable.</Notice>
        const { diagnostic, inference } = current
        const isStoredLocally = current.source === 'windows_credential_manager' || current.source === 'encrypted_local_file'
        const locked = !current.operator_auth_configured || busy || diagnostic.checking || inference?.state === 'running'
        const inferenceModels = current.inference_models ?? []
        const model = inferenceModels.includes(selectedModel) ? selectedModel : inferenceModels[0] ?? ''
        return <div className="panel-section stack">
          <label>API provider<select value={provider} disabled={busy || stopping} onChange={event => {
            clear(); setError(''); setMessage(''); setConfirmRemove(false); setConfirmation(null)
            setProvider(event.target.value as Provider)
          }}><option value="deepseek">DeepSeek</option><option value="openai">OpenAI</option></select></label>
          {!current.operator_auth_configured && <Notice>Start Workbench with <code>--operator-auth</code> or a server-side <code>API_AUTH_TOKEN</code> to manage credentials and run checks.</Notice>}
          <DataList data={{
            credential: label(current.credential_status),
            source: sources[current.source],
            masked_suffix: current.masked_suffix,
          }}
            fields={[
              ["credential", "Credential status"],
              ["source", "Effective credential source"],
              ["masked_suffix", "Configured key"],
            ]} />
          {current.operator_auth_configured && (
            sharedToken ? (
              <Notice>
                Operator Auth active (shared session token). Use the topbar <strong>Operator Auth</strong> control to change or clear it.
              </Notice>
            ) : (
              <label>Workbench operator token
                <input
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  value={localTokenDraft}
                  onChange={event => setLocalTokenDraft(event.target.value)}
                  placeholder="Saved to sessionStorage across the Workbench"
                />
              </label>
            )
          )}
          <p className="muted">If your browser offers to save either value, decline. Credentials are stored in OS Credential Manager or an encrypted local vault.</p>
          {!current.storage_available && <Notice>Credential storage is unavailable for writes.</Notice>}
          <div className="stack">
            <label>API key<input ref={apiKey} type={visible ? 'text' : 'password'} autoComplete="off"
              spellCheck={false} maxLength={512} disabled={locked || !current.storage_available}
              onKeyDown={event => { if (event.key === 'Enter') { event.preventDefault(); save() } }} /></label>
            <div className="button-row">
              <button className="button" type="button" aria-pressed={visible}
                disabled={locked || !current.storage_available} onClick={() => setVisible(!visible)}>
                {visible ? 'Hide key' : 'Show key'}</button>
              <button className="button primary" type="button" onClick={save} disabled={locked || !current.storage_available}>
                {isStoredLocally ? 'Replace credential' : 'Save credential'}</button>
              {isStoredLocally && <button className="button" type="button"
                disabled={locked} onClick={() => setConfirmRemove(true)}>Remove stored credential</button>}
            </div>
          </div>
          {confirmRemove && <div className="stack">
            <Notice>Remove this provider’s saved credential? An existing environment credential will become effective again.</Notice>
            <div className="button-row">
              <button type="button" className="button" onClick={() => setConfirmRemove(false)}>Keep credential</button>
              <button type="button" className="button" disabled={locked} onClick={() => {
                setConfirmRemove(false); clear(); void send('credential', 'DELETE')
              }}>Confirm removal</button>
            </div>
          </div>}
          {message && <Notice>{message}</Notice>}{error && <Notice error>{error}</Notice>}
          <h3>Metadata connection</h3>
          {diagnostic.restored && <Notice>Previous Workbench result. Current connectivity and model availability are unverified.</Notice>}
          <DataList data={{
            status: diagnostic.checking ? 'Checking…' : statusText[diagnostic.status],
            models: diagnostic.restored || diagnostic.listed_models === null ? 'Unverified' : diagnostic.listed_models.join(', ') || 'No approved models listed',
            checked: diagnostic.checked_at ? displayDate(diagnostic.checked_at) : null,
            http: diagnostic.http_status, latency: diagnostic.latency_ms == null ? null : `${diagnostic.latency_ms} ms`,
          }} fields={[["status", "Check status"], ["models", "Verified available models"],
            ["checked", "Last check"], ["http", "HTTP status"], ["latency", "Latency"]]} />
          <p className="muted">This check only retrieves model listings. Saved model assignments are managed in Configuration.</p>
          <div className="button-row">
            <button type="button" className="button" disabled={locked || current.credential_status !== 'configured'}
              onClick={() => void send('diagnostic', 'POST', {})}>Check connection</button>
            {diagnostic.checking && <button type="button" className="button" disabled={stopping}
              onClick={() => void send('diagnostic/cancel', 'POST', {}, true)}>Cancel check</button>}
          </div>
          <h3>Inference diagnostic</h3>
          {inference ? <>
            <label>Diagnostic model<select value={model} disabled={locked || Boolean(confirmation)}
              onChange={event => setSelectedModel(event.target.value)}>
              {inferenceModels.map(id => <option key={id} value={id}>{id}</option>)}
            </select></label>
            <div className="button-row"><button type="button" className="button"
              disabled={locked || Boolean(confirmation) || !model || current.credential_status !== 'configured'}
              onClick={() => void inferenceAction(model)}>Test Inference</button></div>
            {confirmation && <div className="stack">
              <Notice>Pending confirmation. DeepSeek will receive one request for {confirmation.model}: “{confirmation.prompt}”</Notice>
              <div className="button-row">
                <button type="button" className="button primary" disabled={busy}
                  onClick={() => void inferenceAction(model, confirmation)}>Confirm and send one request</button>
                <button type="button" className="button" onClick={() => setConfirmation(null)}>Cancel confirmation</button>
              </div>
            </div>}
            <DataList data={{
              ...inference,
              status: inference.failure ? statusText[inference.failure] :
                inference.state === 'idle' ? 'Idle · inference unverified' : label(inference.state),
              finished: inference.finished_at ? displayDate(inference.finished_at) : null,
              latency: inference.latency_ms == null ? null : `${inference.latency_ms} ms`,
            }} fields={[
              ['status', 'Last inference status'], ['requested_model', 'Requested model'],
              ['returned_model', 'Returned model'], ['http_status', 'HTTP status'], ['latency', 'Latency'],
              ['input_tokens', 'Reported input tokens'], ['output_tokens', 'Reported output tokens'],
              ['total_tokens', 'Reported total tokens'], ['finish_reason', 'Finish reason'],
              ['request_count', 'Provider attempts'], ['finished', 'Finished'],
            ]} />
            {inference.history_unavailable && <Notice error>Inference diagnostic history could not be read or saved.</Notice>}
            {response && response.finishedAt === inference.finished_at && <div>
              <h4>Model response</h4><p className="transcript">{response.text}</p>
            </div>}
          </> : <Notice>Standalone inference is unavailable for this provider or workspace.</Notice>}
        </div>
      }}</QueryState>
    </Panel>
    <OllamaProviderPanel />
  </>
}
