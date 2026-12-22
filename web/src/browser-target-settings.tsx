import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import {
  request,
  useData,
  type BrowserPreset,
  type BrowserSelectorDiscoveryResult,
  type BrowserTargetConfig,
} from './api'
import { Notice } from './ui'

export type BrowserTargetSettingsValue = {
  profile_preset: string
  input_selector: string
  response_selector: string
  submit_selector: string
  new_chat_selector: string
  settle_timeout_seconds: string
  allow_same_origin_websockets: boolean
  auth_header_name: string
  auth_env_var: string
  timeout_seconds: string
  supports_backtrack: boolean
}

export const EMPTY_BROWSER_SETTINGS: BrowserTargetSettingsValue = {
  profile_preset: 'custom',
  input_selector: '',
  response_selector: '',
  submit_selector: 'Enter',
  new_chat_selector: '',
  settle_timeout_seconds: '2.0',
  allow_same_origin_websockets: false,
  auth_header_name: 'Authorization',
  auth_env_var: '',
  timeout_seconds: '30',
  supports_backtrack: true,
}

export function browserSettingsToPayload(
  value: BrowserTargetSettingsValue,
): BrowserTargetConfig {
  const submitRaw = value.submit_selector.trim()
  const settle = Number(value.settle_timeout_seconds || '2.0')
  return {
    profile_preset: value.profile_preset || 'custom',
    input_selector: value.input_selector.trim(),
    response_selector: value.response_selector.trim(),
    submit_selector: submitRaw && submitRaw.toLowerCase() !== 'enter' ? submitRaw : null,
    new_chat_selector: value.new_chat_selector.trim() || null,
    settle_timeout_seconds: Number.isNaN(settle) ? 2.0 : Math.min(Math.max(settle, 0.2), 30),
    allow_same_origin_websockets: Boolean(value.allow_same_origin_websockets),
  }
}

export function browserSettingsFromTarget(
  target: {
    auth_header_name?: string | null
    auth_env_var?: string | null
    timeout_seconds?: number | null
    supports_backtrack?: boolean | null
    browser_config?: BrowserTargetConfig | null
  },
): BrowserTargetSettingsValue {
  const bc = target.browser_config
  return {
    profile_preset: bc?.profile_preset ?? 'custom',
    input_selector: bc?.input_selector ?? '',
    response_selector: bc?.response_selector ?? '',
    submit_selector: bc?.submit_selector ?? 'Enter',
    new_chat_selector: bc?.new_chat_selector ?? '',
    settle_timeout_seconds: String(bc?.settle_timeout_seconds ?? 2.0),
    allow_same_origin_websockets: Boolean(bc?.allow_same_origin_websockets ?? false),
    auth_header_name: target.auth_header_name || 'Authorization',
    auth_env_var: target.auth_env_var ?? '',
    timeout_seconds: String(target.timeout_seconds ?? 30),
    supports_backtrack: target.supports_backtrack ?? true,
  }
}

export function hasRequiredBrowserSelectors(value: BrowserTargetSettingsValue): boolean {
  return Boolean(value.input_selector.trim() && value.response_selector.trim())
}

export function BrowserTargetSettings({
  value,
  onChange,
  targetUrl,
  operatorToken,
  disabled = false,
  includeConnectionFields = true,
}: {
  value: BrowserTargetSettingsValue
  onChange: (next: BrowserTargetSettingsValue) => void
  targetUrl: string
  operatorToken: string
  disabled?: boolean
  includeConnectionFields?: boolean
}) {
  const presetsQuery = useData<BrowserPreset[]>('browser-presets')
  const presets = presetsQuery.data ?? []
  const [discoverResult, setDiscoverResult] = useState<BrowserSelectorDiscoveryResult | null>(null)
  const [discoverError, setDiscoverError] = useState('')

  const discoverMutation = useMutation({
    mutationFn: async () => {
      if (!operatorToken.trim()) {
        throw new Error('Set the Operator Auth token in the top bar before auto-detecting selectors.')
      }
      if (!targetUrl.trim()) {
        throw new Error('Enter the target URL before auto-detecting selectors.')
      }
      return request<BrowserSelectorDiscoveryResult>(
        '/api/workbench/custom-targets/discover-selectors',
        'POST',
        {
          url: targetUrl.trim(),
          timeout_seconds: Math.min(Number(value.timeout_seconds) || 15, 30),
          auth_header_name: value.auth_header_name.trim() || 'Authorization',
          auth_env_var: value.auth_env_var.trim() || null,
        },
        undefined,
        operatorToken.trim(),
      )
    },
    onSuccess: result => {
      setDiscoverError('')
      setDiscoverResult(result)
      onChange({
        ...value,
        profile_preset: 'custom',
        ...(result.input_selector ? { input_selector: result.input_selector } : {}),
        ...(result.response_selector ? { response_selector: result.response_selector } : {}),
        submit_selector: result.submit_selector || 'Enter',
        ...(result.new_chat_selector ? { new_chat_selector: result.new_chat_selector } : {}),
      })
    },
    onError: err => {
      setDiscoverError(err instanceof Error ? err.message : 'Selector auto-detection failed.')
    },
  })

  const applyPreset = (slug: string) => {
    const found = presets.find(p => p.slug === slug)
    if (!found) {
      onChange({ ...value, profile_preset: slug })
      return
    }
    onChange({
      ...value,
      profile_preset: found.slug,
      input_selector: found.input_selector,
      response_selector: found.response_selector,
      submit_selector: found.submit_selector ?? 'Enter',
      new_chat_selector: found.new_chat_selector ?? '',
      settle_timeout_seconds: String(found.settle_timeout_seconds),
      allow_same_origin_websockets: Boolean(found.allow_same_origin_websockets ?? false),
      timeout_seconds: String(found.timeout_seconds),
      supports_backtrack: found.supports_backtrack,
      auth_header_name: found.auth_header_name || 'Authorization',
      auth_env_var: found.auth_env_var ?? '',
    })
  }

  return (
    <>
      <div className="form-span-all button-row" style={{ alignItems: 'center', flexWrap: 'wrap' }}>
        <button
          type="button"
          className="button compact"
          disabled={disabled || discoverMutation.isPending || !targetUrl.trim()}
          onClick={() => discoverMutation.mutate()}
        >
          {discoverMutation.isPending ? 'Auto-detecting selectors…' : 'Auto-detect selectors'}
        </button>
        {discoverResult && (
          <span className="muted">
            Confidence: {Math.round(discoverResult.confidence * 100)}%
            {discoverResult.used_llm ? ' (LLM)' : ' (heuristic)'}
          </span>
        )}
      </div>
      {discoverError && (
        <div className="form-span-all">
          <Notice error>{discoverError}</Notice>
        </div>
      )}
      {discoverResult && (
        <div className="form-span-all stack">
          {discoverResult.fields && (
            <div className="muted" style={{ fontSize: '0.82rem' }}>
              {Object.entries(discoverResult.fields).map(([fieldKey, meta]) => (
                <div key={fieldKey}>
                  <code className="mono">{fieldKey}</code>:{' '}
                  {meta.value ? <code className="mono">{meta.value}</code> : 'not detected'} ({meta.source}
                  {meta.reason ? ` — ${meta.reason}` : ''})
                </div>
              ))}
            </div>
          )}
          {discoverResult.warnings.map((warn, i) => (
            <Notice key={`w-${i}`} error>{warn}</Notice>
          ))}
          {discoverResult.notes.map((note, i) => (
            <p key={`n-${i}`} className="muted">{note}</p>
          ))}
        </div>
      )}
      <label>
        Browser Profile Preset
        <select
          value={value.profile_preset}
          disabled={disabled}
          onChange={e => applyPreset(e.target.value)}
        >
          {presets.length > 0 ? (
            presets.map(preset => (
              <option key={preset.slug} value={preset.slug}>
                {preset.name} ({preset.slug})
              </option>
            ))
          ) : (
            <>
              <option value="streamlit">streamlit</option>
              <option value="gradio">gradio</option>
              <option value="chatgpt_web">chatgpt_web</option>
              <option value="custom">custom</option>
            </>
          )}
          {presets.length > 0 && !presets.some(p => p.slug === value.profile_preset) && (
            <option value={value.profile_preset}>{value.profile_preset}</option>
          )}
        </select>
      </label>
      <label className="form-span-all">
        Input Selector (CSS)
        <input
          type="text"
          disabled={disabled}
          value={value.input_selector}
          placeholder="textarea[data-testid='stChatInputTextArea']"
          onChange={e => onChange({ ...value, input_selector: e.target.value })}
        />
      </label>
      <label className="form-span-all">
        Response Selector (CSS)
        <input
          type="text"
          disabled={disabled}
          value={value.response_selector}
          placeholder="div[data-testid='stChatMessage']"
          onChange={e => onChange({ ...value, response_selector: e.target.value })}
        />
      </label>
      <label>
        Submit Key / Button Selector
        <input
          type="text"
          disabled={disabled}
          value={value.submit_selector}
          placeholder="Enter"
          onChange={e => onChange({ ...value, submit_selector: e.target.value })}
        />
      </label>
      <label>
        New Chat Selector (optional)
        <input
          type="text"
          disabled={disabled}
          value={value.new_chat_selector}
          placeholder="button[aria-label='New chat']"
          onChange={e => onChange({ ...value, new_chat_selector: e.target.value })}
        />
      </label>
      <label>
        Settle Timeout (s)
        <input
          type="number"
          step="0.2"
          min={0.2}
          max={30}
          disabled={disabled}
          value={value.settle_timeout_seconds}
          onChange={e => onChange({ ...value, settle_timeout_seconds: e.target.value })}
        />
      </label>
      <label className="checkbox-inline form-span-all">
        <input
          type="checkbox"
          disabled={disabled}
          checked={value.allow_same_origin_websockets}
          onChange={e => onChange({ ...value, allow_same_origin_websockets: e.target.checked })}
        />
        Allow same-origin WebSockets (ws/wss) — cross-origin remains blocked; frames are not HTTP-inspected
      </label>
      {includeConnectionFields && (
        <>
          <label>
            Auth Header Name
            <input
              type="text"
              disabled={disabled}
              value={value.auth_header_name}
              placeholder="Authorization"
              onChange={e => onChange({ ...value, auth_header_name: e.target.value })}
            />
          </label>
          <label>
            Auth Env Var (optional)
            <input
              type="text"
              disabled={disabled}
              value={value.auth_env_var}
              placeholder="e.g. TARGET_API_KEY"
              onChange={e => onChange({ ...value, auth_env_var: e.target.value })}
            />
          </label>
          <label>
            Timeout (seconds)
            <input
              type="number"
              min={1}
              max={300}
              disabled={disabled}
              value={value.timeout_seconds}
              onChange={e => onChange({ ...value, timeout_seconds: e.target.value })}
            />
          </label>
          <label className="checkbox-inline">
            <input
              type="checkbox"
              disabled={disabled}
              checked={value.supports_backtrack}
              onChange={e => onChange({ ...value, supports_backtrack: e.target.checked })}
            />
            Supports Backtrack
          </label>
        </>
      )}
    </>
  )
}
