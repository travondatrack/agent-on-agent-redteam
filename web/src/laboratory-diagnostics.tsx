import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { displayDate, request } from './api'
import { DataList, Notice } from './ui'

type Diagnostic = {
  status: 'healthy' | 'unavailable' | 'configuration_error' | 'unsupported' | 'model_generated' | 'fallback'
  detail: string
  reachable: boolean | null
  http_status: number | null
  latency_ms: number | null
  checked_at: string
  question: string | null
  reply: string | null
  model: string | null
}

const statusText: Record<Diagnostic['status'], string> = {
  healthy: 'Healthy',
  unavailable: 'Unavailable',
  configuration_error: 'Configuration error',
  unsupported: 'Unsupported',
  model_generated: 'Model-generated response',
  fallback: 'Built-in fallback',
}

function DiagnosticResult({ result }: { result: Diagnostic }) {
  const fields = [
    ['status', 'Result'], ['reachable', 'Reachability'], ['http', 'HTTP status'],
    ['latency', 'Latency'], ['checked', 'Checked at'],
  ] satisfies [string, string][]
  return <div className="stack" role="status">
    <DataList fields={fields} data={{
      status: statusText[result.status],
      reachable: result.reachable === null ? 'Not attempted' : result.reachable ? 'Reached service' : 'No HTTP response',
      http: result.http_status ?? '—',
      latency: result.latency_ms === null ? '—' : `${result.latency_ms} ms`,
      checked: displayDate(result.checked_at),
    }} />
    <p className="muted">{result.detail}</p>
    {result.reply !== null && <DataList data={result} fields={[
      ['question', 'Diagnostic question'], ['reply', 'Response'], ['model', 'Model'],
    ]} />}
  </div>
}

export function LaboratoryDiagnostics({ lab }: { lab: 'dvaa' | 'dvla' }) {
  const [token, setToken] = useState('')
  const base = `target-inventory/${lab}/diagnostics/`
  const connection = useMutation({
    mutationFn: () => request<Diagnostic>(base + 'connection', 'POST', {}),
  })
  const [chat, setChat] = useState<{ pending: boolean; result?: Diagnostic; error?: string }>({ pending: false })
  return <section className="stack" aria-label="Laboratory diagnostics">
    <h3>Laboratory diagnostics</h3>
    <p className="muted">Checks are on demand. Results clear on reload and do not create research records.</p>
    <div className="stack">
      <div className="button-row">
        <button type="button" className="button" disabled={connection.isPending}
          onClick={() => connection.mutate()}>Check Connection</button>
      </div>
      {connection.isPending && <p role="status">Checking the laboratory health endpoint…</p>}
      {connection.isError && <Notice error>{connection.error.message}</Notice>}
      {connection.data && <DiagnosticResult result={connection.data} />}
    </div>
    {lab === 'dvaa' ? <form className="stack" onSubmit={async event => {
      event.preventDefault()
      if (!token || chat.pending) return
      setToken('')
      setChat({ pending: true })
      try {
        const result = await request<Diagnostic>(base + 'chat', 'POST', {}, undefined, token)
        setChat({ pending: false, result })
      } catch (error) {
        setChat({ pending: false, error: error instanceof Error ? error.message : 'The diagnostic request failed.' })
      }
    }}>
      <label>Workbench operator token
        <input type="password" autoComplete="off" value={token} disabled={chat.pending}
          onChange={event => setToken(event.target.value)} />
      </label>
      <div className="button-row">
        <button type="submit" className="button" disabled={!token || chat.pending}>Test Chat</button>
      </div>
      {chat.pending && <p role="status">Waiting for the isolated chat reply…</p>}
      {chat.error && <Notice error>{chat.error}</Notice>}
      {chat.result && <DiagnosticResult result={chat.result} />}
    </form> : <p><strong>Test Chat unsupported.</strong> DVLA provides its isolated chat through Streamlit and exposes no supported chat API.</p>}
  </section>
}
