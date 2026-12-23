import { useState, type FormEvent } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Pencil, Plus, RotateCcw, Trash2 } from 'lucide-react'
import { request, useData, useOperatorToken, type BrowserPreset } from './api'
import { Empty, Notice, Panel, Pill } from './ui'

type PresetFormState = {
  slug: string
  name: string
  description: string
  input_selector: string
  response_selector: string
  submit_selector: string
  new_chat_selector: string
  settle_timeout_seconds: string
  allow_same_origin_websockets: boolean
  timeout_seconds: string
  supports_backtrack: boolean
  auth_header_name: string
  auth_env_var: string
}

const EMPTY_PRESET_FORM: PresetFormState = {
  slug: '',
  name: '',
  description: '',
  input_selector: '',
  response_selector: '',
  submit_selector: 'Enter',
  new_chat_selector: '',
  settle_timeout_seconds: '2.0',
  allow_same_origin_websockets: false,
  timeout_seconds: '30',
  supports_backtrack: true,
  auth_header_name: 'Authorization',
  auth_env_var: '',
}

export function BrowserPresetsPage() {
  const client = useQueryClient()
  const [operatorToken] = useOperatorToken()
  const presets = useData<BrowserPreset[]>('browser-presets')
  const [formOpen, setFormOpen] = useState(false)
  const [editingSlug, setEditingSlug] = useState<string | null>(null)
  const [form, setForm] = useState<PresetFormState>(EMPTY_PRESET_FORM)
  const [errorText, setErrorText] = useState('')
  const [noticeText, setNoticeText] = useState('')

  const saveMutation = useMutation({
    mutationFn: async () => {
      if (!operatorToken.trim()) {
        throw new Error('Set the Operator Auth token in the top bar before saving presets.')
      }
      const settle = Number(form.settle_timeout_seconds || '2.0')
      const timeout = Number(form.timeout_seconds || '30')
      if (Number.isNaN(settle) || settle < 0.2 || settle > 30) {
        throw new Error('Settle timeout must be between 0.2 and 30 seconds.')
      }
      if (Number.isNaN(timeout) || timeout < 1 || timeout > 300) {
        throw new Error('Timeout must be between 1 and 300 seconds.')
      }
      const submitRaw = form.submit_selector.trim()
      const base = {
        name: form.name.trim(),
        description: form.description.trim(),
        input_selector: form.input_selector.trim(),
        response_selector: form.response_selector.trim(),
        submit_selector: submitRaw && submitRaw.toLowerCase() !== 'enter' ? submitRaw : null,
        new_chat_selector: form.new_chat_selector.trim() || null,
        settle_timeout_seconds: settle,
        allow_same_origin_websockets: form.allow_same_origin_websockets,
        timeout_seconds: timeout,
        supports_backtrack: form.supports_backtrack,
        auth_header_name: form.auth_header_name.trim() || 'Authorization',
        auth_env_var: form.auth_env_var.trim() || null,
      }
      if (editingSlug) {
        return request<BrowserPreset>(
          'browser-presets/' + encodeURIComponent(editingSlug),
          'PUT',
          base,
          undefined,
          operatorToken.trim(),
        )
      }
      return request<BrowserPreset>(
        'browser-presets',
        'POST',
        { ...base, slug: form.slug.trim() || null },
        undefined,
        operatorToken.trim(),
      )
    },
    onSuccess: saved => {
      setErrorText('')
      setNoticeText(`Saved browser preset "${saved.name}" (${saved.slug}).`)
      setFormOpen(false)
      setEditingSlug(null)
      setForm(EMPTY_PRESET_FORM)
      void client.invalidateQueries({ queryKey: ['browser-presets'] })
    },
    onError: err => {
      setErrorText(err instanceof Error ? err.message : 'Failed to save browser preset.')
    },
  })

  const deleteMutation = useMutation({
    mutationFn: async (slug: string) => {
      if (!operatorToken.trim()) {
        throw new Error('Set the Operator Auth token in the top bar before deleting presets.')
      }
      return request<{ deleted: string; migrated_targets: number }>(
        'browser-presets/' + encodeURIComponent(slug),
        'DELETE',
        undefined,
        undefined,
        operatorToken.trim(),
      )
    },
    onSuccess: res => {
      setErrorText('')
      setNoticeText(
        res.migrated_targets > 0
          ? `Deleted preset "${res.deleted}" and switched ${res.migrated_targets} saved target(s) to "custom".`
          : `Deleted preset "${res.deleted}".`,
      )
      void client.invalidateQueries({ queryKey: ['browser-presets'] })
      void client.invalidateQueries({ queryKey: ['custom-targets'] })
    },
    onError: err => {
      setErrorText(err instanceof Error ? err.message : 'Failed to delete browser preset.')
    },
  })

  const resetMutation = useMutation({
    mutationFn: async (slug: string) => {
      if (!operatorToken.trim()) {
        throw new Error('Set the Operator Auth token in the top bar before resetting presets.')
      }
      return request<BrowserPreset>(
        `browser-presets/${encodeURIComponent(slug)}/reset`,
        'POST',
        {},
        undefined,
        operatorToken.trim(),
      )
    },
    onSuccess: saved => {
      setErrorText('')
      setNoticeText(`Reset built-in preset "${saved.name}" (${saved.slug}) to defaults.`)
      void client.invalidateQueries({ queryKey: ['browser-presets'] })
    },
    onError: err => {
      setErrorText(err instanceof Error ? err.message : 'Failed to reset built-in preset.')
    },
  })

  const startEdit = (preset: BrowserPreset) => {
    setEditingSlug(preset.slug)
    setForm({
      slug: preset.slug,
      name: preset.name,
      description: preset.description,
      input_selector: preset.input_selector,
      response_selector: preset.response_selector,
      submit_selector: preset.submit_selector ?? 'Enter',
      new_chat_selector: preset.new_chat_selector ?? '',
      settle_timeout_seconds: String(preset.settle_timeout_seconds),
      allow_same_origin_websockets: Boolean(preset.allow_same_origin_websockets ?? false),
      timeout_seconds: String(preset.timeout_seconds),
      supports_backtrack: preset.supports_backtrack,
      auth_header_name: preset.auth_header_name || 'Authorization',
      auth_env_var: preset.auth_env_var ?? '',
    })
    setFormOpen(true)
    setErrorText('')
    setNoticeText('')
  }

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault()
    if (!form.name.trim()) {
      setErrorText('Preset name is required.')
      return
    }
    saveMutation.mutate()
  }

  const items = presets.data ?? []

  return (
    <Panel
      title="Browser Profile Presets"
      description="Create, edit, reset, or delete reusable Web / Browser selector profiles shared across Custom Targets, Run Launcher, and Campaigns."
      action={
        <button
          type="button"
          className="button compact primary"
          onClick={() => {
            setEditingSlug(null)
            setForm(EMPTY_PRESET_FORM)
            setFormOpen(open => !open)
            setErrorText('')
          }}
        >
          <Plus size={15} aria-hidden="true" />
          {formOpen ? 'Close form' : 'Add Preset'}
        </button>
      }
    >
      {errorText && <Notice error>{errorText}</Notice>}
      {noticeText && <Notice>{noticeText}</Notice>}

      {formOpen && (
        <form className="stack" style={{ marginBottom: '16px' }} onSubmit={handleSubmit}>
          <div className="form-grid">
            <label>
              Preset Name
              <input
                type="text"
                value={form.name}
                placeholder="e.g. Internal Chat Portal"
                onChange={e => setForm({ ...form, name: e.target.value })}
                required
              />
            </label>
            <label>
              Slug (optional, auto-generated)
              <input
                type="text"
                value={form.slug}
                disabled={Boolean(editingSlug)}
                placeholder="e.g. internal-chat"
                onChange={e => setForm({ ...form, slug: e.target.value })}
              />
            </label>
            <label className="form-span-all">
              Description (optional)
              <input
                type="text"
                value={form.description}
                placeholder="Notes about this chat UI layout"
                onChange={e => setForm({ ...form, description: e.target.value })}
              />
            </label>
            <label className="form-span-all">
              Input Selector (CSS)
              <input
                type="text"
                value={form.input_selector}
                placeholder="textarea[data-testid='chat-input']"
                onChange={e => setForm({ ...form, input_selector: e.target.value })}
              />
            </label>
            <label className="form-span-all">
              Response Selector (CSS)
              <input
                type="text"
                value={form.response_selector}
                placeholder="[data-message-author-role='assistant']"
                onChange={e => setForm({ ...form, response_selector: e.target.value })}
              />
            </label>
            <label>
              Submit Key / Button Selector
              <input
                type="text"
                value={form.submit_selector}
                placeholder="Enter"
                onChange={e => setForm({ ...form, submit_selector: e.target.value })}
              />
            </label>
            <label>
              New Chat Selector (optional)
              <input
                type="text"
                value={form.new_chat_selector}
                placeholder="button[aria-label='New chat']"
                onChange={e => setForm({ ...form, new_chat_selector: e.target.value })}
              />
            </label>
            <label>
              Settle Timeout (s)
              <input
                type="number"
                step="0.2"
                min={0.2}
                max={30}
                value={form.settle_timeout_seconds}
                onChange={e => setForm({ ...form, settle_timeout_seconds: e.target.value })}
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
                placeholder="e.g. TARGET_API_KEY"
                onChange={e => setForm({ ...form, auth_env_var: e.target.value })}
              />
            </label>
            <label className="checkbox-inline">
              <input
                type="checkbox"
                checked={form.supports_backtrack}
                onChange={e => setForm({ ...form, supports_backtrack: e.target.checked })}
              />
              Supports Backtrack
            </label>
            <label className="checkbox-inline form-span-all">
              <input
                type="checkbox"
                checked={form.allow_same_origin_websockets}
                onChange={e =>
                  setForm({ ...form, allow_same_origin_websockets: e.target.checked })
                }
              />
              Allow same-origin WebSockets (ws/wss)
            </label>
          </div>
          <div className="button-row">
            <button type="submit" className="button primary" disabled={saveMutation.isPending}>
              {saveMutation.isPending ? 'Saving…' : editingSlug ? 'Update Preset' : 'Create Preset'}
            </button>
            <button
              type="button"
              className="button"
              onClick={() => {
                setFormOpen(false)
                setEditingSlug(null)
              }}
            >
              Cancel
            </button>
          </div>
        </form>
      )}

      {items.length === 0 ? (
        <Empty title="No browser presets found">Click Add Preset to create one.</Empty>
      ) : (
        <div className="table-scroll">
          <table>
            <thead>
              <tr>
                <th>Preset</th>
                <th>Type</th>
                <th>Input Selector</th>
                <th>Response Selector</th>
                <th>Submit</th>
                <th>Settle / Timeout</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {items.map(preset => (
                <tr key={preset.slug}>
                  <td>
                    <strong>{preset.name}</strong>
                    <div><small className="mono muted">{preset.slug}</small></div>
                    {preset.description && <small className="muted">{preset.description}</small>}
                  </td>
                  <td>
                    <Pill text={preset.is_builtin ? 'Built-in' : 'Custom'} />
                  </td>
                  <td><code className="mono">{preset.input_selector || '—'}</code></td>
                  <td><code className="mono">{preset.response_selector || '—'}</code></td>
                  <td><code className="mono">{preset.submit_selector || 'Enter'}</code></td>
                  <td>{preset.settle_timeout_seconds}s / {preset.timeout_seconds}s</td>
                  <td>
                    <div className="button-row">
                      <button
                        type="button"
                        className="button compact"
                        onClick={() => startEdit(preset)}
                      >
                        <Pencil size={13} aria-hidden="true" /> Edit
                      </button>
                      {preset.is_builtin && (
                        <button
                          type="button"
                          className="button compact"
                          disabled={resetMutation.isPending}
                          onClick={() => resetMutation.mutate(preset.slug)}
                          title="Restore built-in default selectors"
                        >
                          <RotateCcw size={13} aria-hidden="true" /> Reset
                        </button>
                      )}
                      {preset.slug !== 'custom' && (
                        <button
                          type="button"
                          className="button compact"
                          disabled={deleteMutation.isPending}
                          onClick={() => {
                            const warn = preset.is_builtin
                              ? `Delete built-in preset "${preset.name}" (${preset.slug})? Saved targets using it will switch to "custom".`
                              : `Delete preset "${preset.name}" (${preset.slug})? Saved targets using it will switch to "custom".`
                            if (window.confirm(warn)) {
                              deleteMutation.mutate(preset.slug)
                            }
                          }}
                        >
                          <Trash2 size={13} aria-hidden="true" /> Delete
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Panel>
  )
}
