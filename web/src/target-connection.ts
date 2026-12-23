import type { AdjudicationMode, CustomTarget } from './api'

export const TARGET_TYPES = [
  ['http', 'HTTP / LLM API'],
  ['browser', 'Web / Browser'],
  ['mcp_jsonrpc', 'MCP'],
  ['a2a_message', 'A2A'],
] as const

export type TargetTypeOption = (typeof TARGET_TYPES)[number][0]

export const HTTP_DIALECTS = [
  ['openai-chat', 'OpenAI Chat'],
  ['http-json', 'Generic HTTP JSON'],
  ['anthropic-messages', 'Anthropic Messages'],
  ['ollama-chat', 'Ollama Chat'],
  ['ollama-generate', 'Ollama Generate'],
] as const

export const DEFAULT_TARGET_ADAPTER = 'openai-chat'

const HTTP_DIALECT_KEYS = new Set<string>(HTTP_DIALECTS.map(([key]) => key))

export function targetTypeFromAdapter(adapter: string | null | undefined): TargetTypeOption {
  const value = (adapter ?? '').trim()
  if (value === 'browser' || value === 'browser_chat') return 'browser'
  if (['mcp_jsonrpc', 'mcp-jsonrpc', 'mcp'].includes(value)) return 'mcp_jsonrpc'
  if (['a2a_message', 'a2a-message', 'a2a'].includes(value)) return 'a2a_message'
  return 'http'
}

export function normalizeTargetAdapter(
  adapter: string | null | undefined,
  targetMode?: string | null,
): string {
  if (targetMode === 'mock') return DEFAULT_TARGET_ADAPTER
  const value = (adapter ?? '').trim()
  if (!value || value === 'auto' || value === 'mock') return DEFAULT_TARGET_ADAPTER
  if (value === 'browser' || value === 'browser_chat') return 'browser'
  if (['mcp_jsonrpc', 'mcp-jsonrpc', 'mcp'].includes(value)) return 'mcp_jsonrpc'
  if (['a2a_message', 'a2a-message', 'a2a'].includes(value)) return 'a2a_message'
  if (value === 'openai_compatible') return 'openai-chat'
  if (value === 'http_generic') return 'http-json'
  if (HTTP_DIALECT_KEYS.has(value)) return value
  return DEFAULT_TARGET_ADAPTER
}

export function adapterForTargetType(targetType: TargetTypeOption, currentAdapter?: string): string {
  if (targetType === 'browser') return 'browser'
  if (targetType === 'mcp_jsonrpc') return 'mcp_jsonrpc'
  if (targetType === 'a2a_message') return 'a2a_message'
  const normalized = normalizeTargetAdapter(currentAdapter)
  return HTTP_DIALECT_KEYS.has(normalized) ? normalized : DEFAULT_TARGET_ADAPTER
}

export function connectionLabel(adapter: string, unresolved = false): string {
  if (unresolved) return 'Unknown / Not specified'
  if (adapter === 'browser' || adapter === 'browser_chat') return 'Web application / Browser'
  if (['mcp_jsonrpc', 'mcp-jsonrpc', 'mcp'].includes(adapter)) return 'MCP'
  if (['a2a_message', 'a2a-message', 'a2a'].includes(adapter)) return 'A2A'
  if (adapter === 'mock') return 'Mock / Local research fixture'
  if (adapter === 'http_generic') return 'HTTP API · Generic HTTP JSON'
  if (adapter === 'openai_compatible') return 'HTTP API · OpenAI Chat'
  const dialect = HTTP_DIALECTS.find(([value]) => value === adapter)
  return dialect ? `HTTP API · ${dialect[1]}` : 'Unknown / Not specified'
}
export function connectionIssue(
  mode: 'mock' | 'openai_compatible', adapter: string, endpoint: string,
  savedId: string, saved: CustomTarget | undefined, evaluation: AdjudicationMode,
  canonical: boolean,
  hasBrowserSelectors = false,
): string | null {
  if (mode === 'mock') return null
  if (savedId && !saved) return 'The saved connection is unavailable. Select an existing connection.'
  if (saved?.connection_state === 'unknown') return 'Review the unresolved saved connection before launching.'
  if (saved?.auth_env_var) return 'This saved credential reference is unresolved for Workbench execution.'
  if (!(endpoint.trim() || saved?.endpoint_url)) return 'Enter the authorized target endpoint.'
  const selected = adapter.trim() || saved?.adapter_kind || ''
  if (!selected || selected === 'auto') return 'Choose a connection and dialect before launching.'
  if (['mcp_jsonrpc', 'mcp-jsonrpc', 'mcp', 'a2a_message', 'a2a-message', 'a2a'].includes(selected)) {
    if (canonical || evaluation !== 'deterministic_only') {
      return 'This connection currently supports legacy deterministic-only runs. Canonical dispatch is unavailable.'
    }
  }
  if (selected === 'browser' || selected === 'browser_chat') {
    const savedHasSelectors = saved?.adapter_kind === 'browser_chat' && Boolean(saved.browser_config)
    if (!savedHasSelectors && !hasBrowserSelectors) {
      return 'Provide reviewed Input Selector and Response Selector, or select a saved browser target.'
    }
  }
  return null
}
