import { useState, type FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Plus, PlugZap, Trash2, Pencil } from 'lucide-react'
import {
  request, useData, useOperatorToken,
  type CustomTarget, type CustomTargetProbeResult,
} from './api'
import { Empty, Notice, Panel, Pill } from './ui'

type TargetFormState = {
  name: string
  adapter_kind: 'openai_compatible' | 'http_generic'
  endpoint_url: string
  default_model: string
  auth_header_name: string
  auth_env_var: string
  timeout_seconds: string
  supports_backtrack: boolean
}

const EMPTY_FORM: TargetFormState = {
  name: '',
  adapter_kind: 'openai_compatible',
  endpoint_url: '',
  default_model: '',
  auth_header_name: 'Authorization',
  auth_env_var: '',
  timeout_seconds: '30',
  supports_backtrack: false,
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
      const body = {
        name: form.name.trim(),
        adapter_kind: form.adapter_kind,
        endpoint_url: form.endpoint_url.trim(),
        default_model: form.default_model.trim(),
        auth_header_name: form.auth_header_name.trim() || 'Authorization',
        auth_env_var: form.auth_env_var.trim() || null,
        timeout_seconds: timeout,
        supports_backtrack: form.supports_backtrack,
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
    },
    onError: err => setErrorText(err instanceof Error ? err.message : 'Probe failed.'),
  })

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault()
    setErrorText('')
    if (!form.name.trim() || !form.endpoint_url.trim()) {
      setErrorText('Target name and Endpoint URL are required.')
      return
    }
    saveMutation.mutate()
  }

  const startEdit = (item: CustomTarget) => {
    setEditingId(item.id)
    setForm({
      name: item.name,
      adapter_kind: item.adapter_kind,
      endpoint_url: item.endpoint_url,
      default_model: item.default_model,
      auth_header_name: item.auth_header_name,
      auth_env_var: item.auth_env_var ?? '',
      timeout_seconds: String(item.timeout_seconds),
      supports_backtrack: item.supports_backtrack,
    })
    setFormOpen(true)
  }

  const list = targets.data ?? []

  return (
    <Panel
      title={compact ? 'Manage Custom Targets' : 'Custom Targets'}
      description="Save reusable HTTP and OpenAI-compatible target endpoints in workspace state without storing secrets."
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
              Adapter Kind
              <select
                value={form.adapter_kind}
                onChange={e =>
                  setForm({ ...form, adapter_kind: e.target.value as 'openai_compatible' | 'http_generic' })
                }
              >
                <option value="openai_compatible">openai_compatible</option>
                <option value="http_generic">http_generic</option>
              </select>
            </label>
            <label className="form-span-all">
              Endpoint URL
              <input
                type="url"
                value={form.endpoint_url}
                placeholder="http://host.docker.internal:11434/v1/chat/completions"
                onChange={e => setForm({ ...form, endpoint_url: e.target.value })}
              />
            </label>
            <label>
              Default Model
              <input
                type="text"
                value={form.default_model}
                placeholder="llama3.2"
                onChange={e => setForm({ ...form, default_model: e.target.value })}
              />
            </label>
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
          </div>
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
                    <Pill text={item.adapter_kind} />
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
                      disabled={probeMutation.isPending}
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
                  {item.auth_env_var && <> · Env: <code>{item.auth_env_var}</code></>}
                  <> · Timeout: {item.timeout_seconds}s</>
                </div>
                {probe && (
                  <div className="muted" style={{ marginTop: '4px', fontSize: '0.82rem' }}>
                    {probe.detail}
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
