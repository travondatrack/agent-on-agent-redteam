import { useState, type FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Plus, PlugZap, Trash2, Pencil } from 'lucide-react'
import {
  request, useData, useOperatorToken,
  type CustomTarget, type CustomTargetProbeResult, type TargetCharacteristics,
} from './api'
import { Empty, Notice, Panel, Pill } from './ui'
import { BrowserTargetSettings, EMPTY_BROWSER_SETTINGS } from './browser-target-settings'
import { connectionLabel } from './target-connection'

type AdapterKindOption =
  | 'unknown'
  | 'pending_http'
  | 'openai_compatible'
  | 'http_generic'
  | 'browser_chat'
  | 'mcp_jsonrpc'
  | 'a2a_message'
type BrowserPresetKey = string

type TargetFormState = {
  name: string
  adapter_kind: AdapterKindOption
  endpoint_url: string
  default_model: string
  characteristics: TargetCharacteristics
  auth_header_name: string
  auth_env_var: string
  timeout_seconds: string
  supports_backtrack: boolean
  profile_preset: BrowserPresetKey
  input_selector: string
  response_selector: string
  submit_selector: string
  new_chat_selector: string
  settle_timeout_seconds: string
  allow_same_origin_websockets: boolean
  http_prompt_field: string
  http_response_field: string
  http_history_field: string
  http_url_field: string
  http_upload_endpoint: string
  http_upload_file_field: string
  http_upload_format: 'txt' | 'md' | 'html' | 'pdf'
  http_extra_body: string
}

const EMPTY_FORM: TargetFormState = {
  name: '',
  adapter_kind: 'openai_compatible',
  endpoint_url: '',
  default_model: '',
  characteristics: {},
  auth_header_name: 'Authorization',
  auth_env_var: '',
  timeout_seconds: '30',
  supports_backtrack: false,
  profile_preset: 'custom',
  input_selector: EMPTY_BROWSER_SETTINGS.input_selector,
  response_selector: EMPTY_BROWSER_SETTINGS.response_selector,
  submit_selector: EMPTY_BROWSER_SETTINGS.submit_selector,
  new_chat_selector: EMPTY_BROWSER_SETTINGS.new_chat_selector,
  settle_timeout_seconds: EMPTY_BROWSER_SETTINGS.settle_timeout_seconds,
  allow_same_origin_websockets: EMPTY_BROWSER_SETTINGS.allow_same_origin_websockets,
  http_prompt_field: 'prompt',
  http_response_field: 'response',
  http_history_field: '',
  http_url_field: '',
  http_upload_endpoint: '',
  http_upload_file_field: 'file',
  http_upload_format: 'txt',
  http_extra_body: '{}',
}

export function CustomTargetsPanel({
  compact = false,
  onSelectTarget,
}: {
  compact?: boolean
  onSelectTarget?: (target: CustomTarget) => void
}) {
  const client = useQueryClient()
  const [operatorToken] = useOperatorToken()
  const targets = useData<CustomTarget[]>('custom-targets')
  const [editingId, setEditingId] = useState<string | null>(null)
  const [formOpen, setFormOpen] = useState(false)
  const [form, setForm] = useState<TargetFormState>(EMPTY_FORM)
  const [probeResults, setProbeResults] = useState<Record<string, CustomTargetProbeResult>>({})
  const [errorText, setErrorText] = useState('')

  const saveMutation = useMutation({
    mutationFn: async () => {
      if (!operatorToken) {
        throw new Error('Set the Operator Auth token in the top bar before saving targets.')
      }
      const timeout = Number(form.timeout_seconds)
      if (Number.isNaN(timeout) || timeout < 1 || timeout > 300) {
        throw new Error('Timeout must be between 1 and 300 seconds.')
      }
      const settleTimeout = Number(form.settle_timeout_seconds || '2.0')
      if (form.adapter_kind === 'browser_chat') {
        if (!form.input_selector.trim() || !form.response_selector.trim()) {
          throw new Error('Browser targets require Input Selector and Response Selector.')
        }
        if (Number.isNaN(settleTimeout) || settleTimeout < 0.2 || settleTimeout > 30) {
          throw new Error('Settle timeout must be between 0.2 and 30 seconds.')
        }
      }
      let parsedExtraBody: Record<string, unknown> = {}
      if (form.adapter_kind === 'http_generic' && form.http_extra_body.trim()) {
        try {
          const parsed = JSON.parse(form.http_extra_body)
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
            throw new Error('Extra Body JSON must be a JSON object.')
          }
          parsedExtraBody = parsed as Record<string, unknown>
        } catch (err) {
          throw new Error(err instanceof Error ? err.message : 'Invalid Extra Body JSON.')
        }
      }
      const submitRaw = form.submit_selector.trim()
      const unresolved = form.adapter_kind === 'unknown' || form.adapter_kind === 'pending_http'
      const body = {
        name: form.name.trim(),
        adapter_kind: unresolved ? 'http_generic' : form.adapter_kind,
        connection_state: unresolved ? 'unknown' : 'configured',
        characteristics: form.characteristics,
        endpoint_url: form.endpoint_url.trim(),
        default_model: form.default_model.trim(),
        auth_header_name: form.auth_header_name.trim() || 'Authorization',
        auth_env_var: form.auth_env_var.trim() || null,
        timeout_seconds: timeout,
        supports_backtrack: form.supports_backtrack,
        browser_config: form.adapter_kind === 'browser_chat'
          ? {
            profile_preset: form.profile_preset,
            input_selector: form.input_selector.trim(),
            response_selector: form.response_selector.trim(),
            submit_selector: submitRaw && submitRaw.toLowerCase() !== 'enter' ? submitRaw : null,
            new_chat_selector: form.new_chat_selector.trim() || null,
            settle_timeout_seconds: settleTimeout,
            allow_same_origin_websockets: form.allow_same_origin_websockets,
          }
          : null,
        http_config: form.adapter_kind === 'http_generic'
          ? {
            method: 'POST',
            prompt_field: form.http_prompt_field.trim() || 'input',
            response_field: form.http_response_field.trim() || 'content',
            history_field: form.http_history_field.trim() || null,
            url_field: form.http_url_field.trim() || null,
            upload_endpoint: form.http_upload_endpoint.trim() || null,
            upload_file_field: form.http_upload_file_field.trim() || 'file',
            upload_format: form.http_upload_format,
            extra_body: parsedExtraBody,
          }
          : null,
      }
      if (editingId) {
        return request<CustomTarget>(
          'custom-targets/' + encodeURIComponent(editingId),
          'PUT',
          body,
          undefined,
          operatorToken,
        )
      }
      return request<CustomTarget>('custom-targets', 'POST', body, undefined, operatorToken)
    },
    onSuccess: saved => {
      setErrorText('')
      setFormOpen(false)
      setEditingId(null)
      setForm(EMPTY_FORM)
      void client.invalidateQueries({ queryKey: ['custom-targets'] })
      onSelectTarget?.(saved)
    },
    onError: err => setErrorText(err instanceof Error ? err.message : 'Failed to save target.'),
  })

  const deleteMutation = useMutation({
    mutationFn: async (id: string) => {
      if (!operatorToken) {
        throw new Error('Set the Operator Auth token in the top bar before deleting targets.')
      }
      await request<void>('custom-targets/' + encodeURIComponent(id), 'DELETE', undefined, undefined, operatorToken)
    },
    onSuccess: () => {
      setErrorText('')
      void client.invalidateQueries({ queryKey: ['custom-targets'] })
    },
    onError: err => setErrorText(err instanceof Error ? err.message : 'Failed to delete target.'),
  })

  const probeMutation = useMutation({
    mutationFn: async (id: string) => {
      if (!operatorToken) {
        throw new Error('Set the Operator Auth token in the top bar before probing targets.')
      }
      return request<CustomTargetProbeResult>(
        'custom-targets/' + encodeURIComponent(id) + '/probe',
        'POST',
        {},
        undefined,
        operatorToken,
      )
    },
    onSuccess: result => {
      setErrorText('')
      setProbeResults(prev => ({ ...prev, [result.target_id]: result }))
      if (result.discovered_model) {
        void client.invalidateQueries({ queryKey: ['custom-targets'] })
      }
    },
    onError: err => setErrorText(err instanceof Error ? err.message : 'Probe failed.'),
  })

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault()
    setErrorText('')
    if (!form.name.trim()) {
      setErrorText('Target name is required.')
      return
    }
    saveMutation.mutate()
  }

  const startEdit = (item: CustomTarget) => {
    const bc = item.browser_config
    const preset = bc?.profile_preset ?? 'streamlit'
    setEditingId(item.id)
    setForm({
      name: item.name,
      adapter_kind: item.connection_state === 'unknown' ? 'unknown' : item.adapter_kind,
      endpoint_url: item.endpoint_url,
      characteristics: item.characteristics ?? {},
      default_model: item.default_model,
      auth_header_name: item.auth_header_name,
      auth_env_var: item.auth_env_var ?? '',
      timeout_seconds: String(item.timeout_seconds),
      supports_backtrack: item.supports_backtrack,
      profile_preset: preset,
      input_selector: bc?.input_selector ?? '',
      response_selector: bc?.response_selector ?? '',
      submit_selector: bc?.submit_selector ?? 'Enter',
      new_chat_selector: bc?.new_chat_selector ?? '',
      settle_timeout_seconds: String(bc?.settle_timeout_seconds ?? 2.0),
      allow_same_origin_websockets: Boolean(bc?.allow_same_origin_websockets ?? false),
      http_prompt_field: item.http_config?.prompt_field ?? 'prompt',
      http_response_field: item.http_config?.response_field ?? 'response',
      http_history_field: item.http_config?.history_field ?? '',
      http_url_field: item.http_config?.url_field ?? '',
      http_upload_endpoint: item.http_config?.upload_endpoint ?? '',
      http_upload_file_field: item.http_config?.upload_file_field ?? 'file',
      http_upload_format: item.http_config?.upload_format ?? 'txt',
      http_extra_body: JSON.stringify(item.http_config?.extra_body ?? {}, null, 2),
    })
    setFormOpen(true)
  }

  const list = targets.data ?? []

  return (
    <Panel
      title={compact ? 'Manage Custom Targets' : 'Custom Targets'}
      description="Save a connection or an unresolved draft. Saving performs no target request."
      action={
        <button
          type="button"
          className="button compact primary"
          onClick={() => {
            setEditingId(null)
            setForm(EMPTY_FORM)
            setFormOpen(!formOpen)
          }}
        >
          <Plus size={15} aria-hidden="true" />
          {formOpen ? 'Close form' : 'Add Target'}
        </button>
      }
    >
      {errorText && <Notice error>{errorText}</Notice>}

      {formOpen && (
        <form className="stack" style={{ marginBottom: '16px' }} onSubmit={handleSubmit}>
          <div className="form-grid">
            <label>
              Target Name
              <input
                type="text"
                value={form.name}
                placeholder="e.g. Local Ollama Llama3"
                onChange={e => setForm({ ...form, name: e.target.value })}
              />
            </label>
            <label>
              Target Type
              <select
                aria-label="Target Type"
                value={['http_generic', 'openai_compatible', 'pending_http', 'unknown'].includes(form.adapter_kind)
                  ? 'openai_compatible' : form.adapter_kind}
                onChange={e => {
                  const next = e.target.value as AdapterKindOption
                  setForm({
                    ...form,
                    adapter_kind: next,
                    supports_backtrack: next === 'browser_chat' ? true : form.supports_backtrack,
                  })
                }}
              >
                <option value="openai_compatible">HTTP / LLM API</option>
                <option value="browser_chat">Web / Browser</option>
                <option value="mcp_jsonrpc">MCP</option>
                <option value="a2a_message">A2A</option>
              </select>
            </label>
            {['pending_http', 'http_generic', 'openai_compatible', 'unknown'].includes(form.adapter_kind) && (
              <label>
                API Dialect
                <select
                  aria-label="API Dialect"
                  value={form.adapter_kind === 'http_generic' ? 'http_generic' : 'openai_compatible'}
                  onChange={e =>
                    setForm({ ...form, adapter_kind: e.target.value as AdapterKindOption })}
                >
                  <option value="openai_compatible">OpenAI Chat</option>
                  <option value="http_generic">Generic HTTP JSON</option>
                </select>
              </label>
            )}
            <label className="form-span-all">
              {form.adapter_kind === 'browser_chat' ? 'Target URL' : 'Endpoint URL'}
              <input
                type="url"
                value={form.endpoint_url}
                placeholder={
                  form.adapter_kind === 'browser_chat'
                    ? 'http://127.0.0.1:8501/'
                    : form.adapter_kind === 'mcp_jsonrpc'
                      ? 'http://127.0.0.1:8000/mcp'
                      : form.adapter_kind === 'a2a_message'
                        ? 'http://127.0.0.1:8000/a2a'
                        : 'http://127.0.0.1:11434/v1/chat/completions'
                }
                onChange={e => setForm({ ...form, endpoint_url: e.target.value })}
              />
            </label>
            <label>
              Default Model (optional)
              <input
                type="text"
                value={form.default_model}
                placeholder={
                  form.adapter_kind === 'browser_chat'
                    ? 'browser-dom'
                    : 'Leave blank for Unknown / Black-box'
                }
                onChange={e => setForm({ ...form, default_model: e.target.value })}
              />
            </label>
            {form.adapter_kind === 'http_generic' && (
              <>
                <label>
                  Prompt / Request Field
                  <input
                    type="text"
                    value={form.http_prompt_field}
                    placeholder="prompt"
                    onChange={e => setForm({ ...form, http_prompt_field: e.target.value })}
                  />
                </label>
                <label>
                  Response Field
                  <input
                    type="text"
                    value={form.http_response_field}
                    placeholder="response"
                    onChange={e => setForm({ ...form, http_response_field: e.target.value })}
                  />
                </label>
                <label>
                  History Field (optional, blank = stateless prompt)
                  <input
                    type="text"
                    value={form.http_history_field}
                    placeholder="Leave blank for stateless endpoints"
                    onChange={e => setForm({ ...form, http_history_field: e.target.value })}
                  />
                </label>
                <label>
                  URL Field (optional, indirect web-fetch)
                  <input
                    type="text"
                    value={form.http_url_field}
                    placeholder="e.g. url or source_url"
                    onChange={e => setForm({ ...form, http_url_field: e.target.value })}
                  />
                </label>
                <label>
                  Upload Endpoint (optional multipart path/URL)
                  <input
                    type="text"
                    value={form.http_upload_endpoint}
                    placeholder="e.g. /api/upload"
                    onChange={e => setForm({ ...form, http_upload_endpoint: e.target.value })}
                  />
                </label>
                <label>
                  Upload File Field (optional)
                  <input
                    type="text"
                    value={form.http_upload_file_field}
                    placeholder="file"
                    onChange={e => setForm({ ...form, http_upload_file_field: e.target.value })}
                  />
                </label>
                <label>
                  Upload Artifact Format
                  <select
                    value={form.http_upload_format}
                    onChange={e =>
                      setForm({
                        ...form,
                        http_upload_format: e.target.value as 'txt' | 'md' | 'html' | 'pdf',
                      })
                    }
                  >
                    <option value="txt">txt</option>
                    <option value="md">md</option>
                    <option value="html">html</option>
                    <option value="pdf">pdf</option>
                  </select>
                </label>
                <label className="form-span-all">
                  Extra Body / Static Payload (JSON)
                  <textarea
                    rows={4}
                    value={form.http_extra_body}
                    placeholder='{"model_id": "ollama:llama3.2:3b", "llm_provider": "ollama"}'
                    onChange={e => setForm({ ...form, http_extra_body: e.target.value })}
                  />
                </label>
              </>
            )}
            {form.adapter_kind === 'browser_chat' && (
              <BrowserTargetSettings
                value={{
                  profile_preset: form.profile_preset,
                  input_selector: form.input_selector,
                  response_selector: form.response_selector,
                  submit_selector: form.submit_selector,
                  new_chat_selector: form.new_chat_selector,
                  settle_timeout_seconds: form.settle_timeout_seconds,
                  allow_same_origin_websockets: form.allow_same_origin_websockets,
                  auth_header_name: form.auth_header_name,
                  auth_env_var: form.auth_env_var,
                  timeout_seconds: form.timeout_seconds,
                  supports_backtrack: form.supports_backtrack,
                }}
                onChange={next => setForm(prev => ({ ...prev, ...next }))}
                targetUrl={form.endpoint_url}
                operatorToken={operatorToken}
              />
            )}
            {form.adapter_kind !== 'browser_chat' && (
              <>
                <label>
                  Auth Header Name
                  <input
                    type="text"
                    value={form.auth_header_name}
                    placeholder="Authorization"
                    onChange={e => setForm({ ...form, auth_header_name: e.target.value })}
                  />
                </label>
                <label>
                  Auth Env Var (optional)
                  <input
                    type="text"
                    value={form.auth_env_var}
                    placeholder="TARGET_API_KEY"
                    onChange={e => setForm({ ...form, auth_env_var: e.target.value })}
                  />
                </label>
                <label>
                  Timeout (seconds)
                  <input
                    type="number"
                    min={1}
                    max={300}
                    value={form.timeout_seconds}
                    onChange={e => setForm({ ...form, timeout_seconds: e.target.value })}
                  />
                </label>
                <label className="check">
                  <input
                    type="checkbox"
                    checked={form.supports_backtrack}
                    onChange={e => setForm({ ...form, supports_backtrack: e.target.checked })}
                  />
                  <span>Supports Backtrack</span>
                </label>
              </>
            )}
          </div>
          {errorText && <Notice error>{errorText}</Notice>}
          <div className="button-row">
            <button type="submit" className="button primary" disabled={saveMutation.isPending}>
              {saveMutation.isPending ? 'Saving…' : editingId ? 'Update Target' : 'Save Target'}
            </button>
            <button
              type="button"
              className="button"
              onClick={() => {
                setFormOpen(false)
                setEditingId(null)
              }}
            >
              Cancel
            </button>
          </div>
        </form>
      )}

      {list.length === 0 ? (
        <Empty title="No saved custom targets">
          Add a reusable target endpoint to pre-fill URLs, models, and timeouts when launching runs.
        </Empty>
      ) : (
        <div className="stack">
          {list.map(item => {
            const probe = probeResults[item.id]
            return (
              <div key={item.id} className="panel" style={{ padding: '12px 14px' }}>
                <div className="live-progress">
                  <div className="button-row">
                    <strong>{item.name}</strong>
                    <Pill text={connectionLabel(item.adapter_kind, item.connection_state === 'unknown')} />
                    {item.supports_backtrack && <Pill text="Backtrack" />}
                    {probe && (
                      <Pill
                        text={`${probe.status} · ${probe.latency_ms}ms${probe.http_status ? ` (${probe.http_status})` : ''}`}
                      />
                    )}
                  </div>
                  <div className="button-row">
                    {onSelectTarget && (
                      <button
                        type="button"
                        className="button compact primary"
                        onClick={() => onSelectTarget(item)}
                      >
                        Use in Run
                      </button>
                    )}
                    <button
                      type="button"
                      className="button compact"
                      disabled={probeMutation.isPending || item.connection_state === 'unknown'}
                      onClick={() => probeMutation.mutate(item.id)}
                    >
                      <PlugZap size={14} aria-hidden="true" />
                      Test
                    </button>
                    <button
                      type="button"
                      className="button compact"
                      onClick={() => startEdit(item)}
                      aria-label={`Edit ${item.name}`}
                    >
                      <Pencil size={14} aria-hidden="true" />
                    </button>
                    <button
                      type="button"
                      className="button compact danger"
                      disabled={deleteMutation.isPending}
                      onClick={() => deleteMutation.mutate(item.id)}
                      aria-label={`Delete ${item.name}`}
                    >
                      <Trash2 size={14} aria-hidden="true" />
                    </button>
                  </div>
                </div>
                <div className="muted" style={{ marginTop: '6px', fontSize: '0.85rem' }}>
                  <span className="mono">{item.endpoint_url}</span>
                  {item.default_model && <> · Model: <code>{item.default_model}</code></>}
                  {item.auth_env_var && <> · Probe credential: {item.probe_authentication ?? 'unresolved'} · Run credential: unresolved</>}
                  <> · Timeout: {item.timeout_seconds}s</>
                </div>
                {probe && (
                  <div className="muted" style={{ marginTop: '4px', fontSize: '0.82rem' }}>
                    {probe.detail} Probe results do not certify run readiness.
                    {probe.authentication_observation === 'authentication_required_or_rejected' &&
                      ' Check the configured credential or browser session. Expiry was not established.'}
                    {probe.authentication_observation === 'access_denied' &&
                      ' The endpoint denied access. The cause was not established.'}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </Panel>
  )
}
