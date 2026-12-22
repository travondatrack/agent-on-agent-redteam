import assert from 'node:assert/strict'
import test from 'node:test'
import {
  DEFAULT_TARGET_ADAPTER,
  HTTP_DIALECTS,
  TARGET_TYPES,
  adapterForTargetType,
  connectionIssue,
  connectionLabel,
  normalizeTargetAdapter,
  targetTypeFromAdapter,
} from '../src/target-connection.ts'

const endpoint = 'http://127.0.0.1:8765/fixture'

test('exposes four simplified target types with HTTP / LLM API and OpenAI Chat defaults', () => {
  assert.deepEqual(TARGET_TYPES.map(([, label]) => label), [
    'HTTP / LLM API',
    'Web / Browser',
    'MCP',
    'A2A',
  ])
  assert.deepEqual(HTTP_DIALECTS.map(([, label]) => label), [
    'OpenAI Chat',
    'Generic HTTP JSON',
    'Anthropic Messages',
    'Ollama Chat',
    'Ollama Generate',
  ])
  assert.equal(DEFAULT_TARGET_ADAPTER, 'openai-chat')
  assert.equal(adapterForTargetType('http'), 'openai-chat')
  assert.equal(adapterForTargetType('http', 'ollama-generate'), 'ollama-generate')
  assert.equal(adapterForTargetType('browser', 'ollama-chat'), 'browser')
  assert.equal(adapterForTargetType('mcp_jsonrpc', 'http-json'), 'mcp_jsonrpc')
  assert.equal(adapterForTargetType('a2a_message', 'http-json'), 'a2a_message')
})

test('normalizes legacy aliases and falls back safely from mock values', () => {
  assert.equal(normalizeTargetAdapter('', 'mock'), 'openai-chat')
  assert.equal(normalizeTargetAdapter('mock', 'openai_compatible'), 'openai-chat')
  assert.equal(normalizeTargetAdapter('auto'), 'openai-chat')
  assert.equal(normalizeTargetAdapter('unknown-adapter'), 'openai-chat')
  assert.equal(normalizeTargetAdapter('browser_chat'), 'browser')
  assert.equal(normalizeTargetAdapter('mcp-jsonrpc'), 'mcp_jsonrpc')
  assert.equal(normalizeTargetAdapter('a2a-message'), 'a2a_message')
  assert.equal(normalizeTargetAdapter('http_generic'), 'http-json')
  assert.equal(normalizeTargetAdapter('openai_compatible'), 'openai-chat')
  assert.equal(targetTypeFromAdapter('mock'), 'http')
  assert.equal(targetTypeFromAdapter('ollama-chat'), 'http')
  assert.equal(targetTypeFromAdapter('browser_chat'), 'browser')
  assert.equal(targetTypeFromAdapter('mcp'), 'mcp_jsonrpc')
  assert.equal(targetTypeFromAdapter('a2a'), 'a2a_message')
})

test('keeps connection families separate from dialect names and aliases', () => {
  assert.equal(connectionLabel('openai-chat'), 'HTTP API · OpenAI Chat')
  assert.equal(connectionLabel('mcp-jsonrpc'), 'MCP')
  assert.equal(connectionLabel('a2a-message'), 'A2A')
  assert.equal(connectionLabel('browser_chat'), 'Web application / Browser')
  assert.equal(connectionLabel('http_generic', true), 'Unknown / Not specified')
  assert.ok(HTTP_DIALECTS.some(([key]) => key === 'ollama-generate'))
})

test('unknown drafts and missing clone connections cannot become implicit defaults', () => {
  const readiness = (adapter, id, saved) =>
    connectionIssue('openai_compatible', adapter, endpoint, id, saved, 'deterministic_only', false)
  assert.match(readiness('', '', undefined), /choose a connection/i)
  assert.match(readiness('http-json', 'fixture', undefined), /saved connection is unavailable/i)
  assert.match(readiness('http-json', 'fixture', { connection_state: 'unknown' }), /unresolved/)
  assert.equal(readiness('', 'fixture', { adapter_kind: 'http_generic' }), null)
})

test('browser supports canonical dispatch with selectors while mcp and a2a stay legacy-only', () => {
  for (const adapter of ['mcp_jsonrpc', 'a2a_message']) {
    assert.match(connectionIssue(
      'openai_compatible', adapter, endpoint, '', undefined, 'deterministic_only', true,
    ), /canonical dispatch is unavailable/i)
    assert.equal(connectionIssue(
      'openai_compatible', adapter, endpoint, '', undefined, 'deterministic_only', false,
    ), null)
  }

  for (const canonical of [true, false]) {
    assert.match(connectionIssue(
      'openai_compatible', 'browser', endpoint, '', undefined, 'deterministic_only', canonical, false,
    ), /Provide reviewed Input Selector and Response Selector, or select a saved browser target/i)
    assert.equal(connectionIssue(
      'openai_compatible', 'browser', endpoint, '', undefined, 'deterministic_only', canonical, true,
    ), null)
  }
})
