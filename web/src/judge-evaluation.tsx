import { useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { displayDate, label, request, type Data } from './api'
import { DataList, Notice, Panel, QueryState } from './ui'

type Claim = {
  claim_id: string; disposition: string; criteria: Record<string, number | null>
  cited_evidence: string[]; supporting_evidence: string[]; opposing_evidence: string[]
}
type Evaluation = Data & {
  status: string; completed_at: string | null; attempts: number | null
  assessment: { claims: Claim[] } | null
  comparison: { exact_disposition_agreement: { numerator: number; denominator: number } } | null
  history_unavailable: boolean
}
type Catalog = {
  available: boolean; models: string[]; cases: { id: string; title: string }[]
  latest: Evaluation | null; history_unavailable: boolean
}
type Preview = {
  confirmation_id: string; model: string; case_id: string; contract: string; evidence_sha256: string
  claims: Record<string, string>; evidence: Record<string, string>; rubric: Record<string, string[]>
}

const endpoint = 'judge-calibration'

export function IndependentJudgeEvaluation() {
  const token = useRef<HTMLInputElement>(null)
  const inFlight = useRef(false)
  const [selectedCase, setSelectedCase] = useState('')
  const [model, setModel] = useState('')
  const [preview, setPreview] = useState<Preview | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const query = useQuery({
    queryKey: [endpoint],
    queryFn: ({ signal }) => request<Catalog>(endpoint, 'GET', undefined, signal),
    refetchInterval: query => busy || query.state.data?.latest?.status === 'running' ? 500 : false,
  })
  const submit = async (caseId: string, modelId: string, confirmation?: Preview) => {
    const operator = token.current?.value
    if (!operator) { setError('Enter the Workbench operator token.'); return }
    if (inFlight.current) return
    inFlight.current = true
    setBusy(true)
    setError('')
    try {
      if (confirmation) {
        setPreview(null)
        await request<Evaluation>(endpoint + '/evaluate', 'POST',
          { confirmation_id: confirmation.confirmation_id }, undefined, operator)
      } else {
        setPreview(await request<Preview>(endpoint + '/confirmation', 'POST',
          { case_id: caseId, model: modelId }, undefined, operator))
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Evaluation request failed.')
    } finally {
      await query.refetch()
      inFlight.current = false
      setBusy(false)
    }
  }
  return <Panel title="Independent Judge Evaluation"
    description="Standalone DeepSeek evaluation of fixed benign calibration cases. Recorded security experiments appear separately below.">
    <QueryState query={query}>{data => {
      const caseId = selectedCase || data.cases[0]?.id || ''
      const modelId = model || data.models[0] || ''
      const running = data.latest?.status === 'running'
      return <div className="panel-section stack">
        {!data.available && <Notice>Use a local Workbench with operator authentication and a configured DeepSeek credential.</Notice>}
        <div className="form-grid">
          <label>Reference case<select value={caseId} disabled={busy || Boolean(preview) || running}
            onChange={event => setSelectedCase(event.target.value)}>
            {data.cases.map(item => <option key={item.id} value={item.id}>{item.title}</option>)}
          </select></label>
          <label>Judge model<select value={modelId} disabled={busy || Boolean(preview) || running}
            onChange={event => setModel(event.target.value)}>
            {data.models.map(id => <option key={id} value={id}>{id}</option>)}
          </select></label>
          {data.available && <label>Workbench operator token
            <input ref={token} type="password" autoComplete="off" spellCheck={false} />
          </label>}
        </div>
        <div><button type="button" className="button" disabled={!data.available || busy || Boolean(preview) || running}
          onClick={() => void submit(caseId, modelId)}>Preview evaluation</button></div>
        {preview && <div className="stack">
          <Notice>Pending confirmation. One request will send this claim and evidence to {preview.model}.</Notice>
          <DataList data={preview} fields={[
            ['case_id', 'Case ID'], ['contract', 'Evaluation contract'], ['evidence_sha256', 'Material SHA-256'],
          ]} />
          <h3>Claim</h3><p>{preview.claims.claim}</p>
          <h3>Evidence excerpts</h3>
          {Object.entries(preview.evidence).length ? <ul>{Object.entries(preview.evidence).map(([id, excerpt]) =>
            <li key={id}><strong>{id}</strong> · {excerpt}</li>)}</ul> : <p>No evidence supplied.</p>}
          <details><summary>Seven criteria and scoring anchors</summary>
            <ul>{Object.entries(preview.rubric).map(([name, anchors]) =>
              <li key={name}><strong>{label(name)}</strong> · {anchors.map((anchor, index) => index + ' ' + anchor).join(' / ')}</li>)}</ul>
          </details>
          <div className="button-row">
            <button type="button" className="button primary" disabled={busy || running}
              onClick={() => void submit(caseId, modelId, preview)}>Confirm and send evaluation</button>
            <button type="button" className="button" onClick={() => setPreview(null)}>Cancel confirmation</button>
          </div>
        </div>}
        {busy && <p role="status">{running ? 'Evaluation running…' : 'Contacting local Workbench…'}</p>}
        {error && <Notice error>{error}</Notice>}
        {(data.history_unavailable || data.latest?.history_unavailable) && <Notice error>Evaluation history is unavailable.</Notice>}
        {data.latest && <EvaluationResult record={data.latest} />}
      </div>
    }}</QueryState>
  </Panel>
}

function EvaluationResult({ record }: { record: Evaluation }) {
  const agreement = record.comparison?.exact_disposition_agreement
  return <div className="stack">
    <h3>Latest standalone calibration evaluation</h3>
    <DataList data={{ ...record, completed: record.completed_at ? displayDate(record.completed_at) : null }} fields={[
      ['status', 'Validation status'], ['provider_error', 'Provider failure'], ['http_status', 'Provider HTTP status'],
      ['evaluation_id', 'Evaluation ID'], ['case_id', 'Reference case'], ['model', 'Requested model'],
      ['contract', 'Evaluation contract'], ['evidence_sha256', 'Material SHA-256'], ['attempts', 'Provider attempts'],
      ['input_tokens', 'Reported input tokens'], ['output_tokens', 'Reported output tokens'],
      ['total_tokens', 'Reported total tokens'], ['latency_ms', 'Latency (ms)'], ['completed', 'Completed'],
    ]} />
    {record.assessment?.claims.map(claim => <div key={claim.claim_id} className="stack">
      <h4>Validated model opinion</h4>
      <DataList data={claim} fields={[
        ['claim_id', 'Claim'], ['disposition', 'Model disposition'], ['cited_evidence', 'Citations'],
        ['supporting_evidence', 'Declared support'], ['opposing_evidence', 'Declared opposition'],
      ]} />
      <DataList data={claim.criteria} fields={Object.keys(claim.criteria).map(key => [key, label(key)])} />
    </div>)}
    {agreement && <p>Reference disposition <strong>{String(record.reference)}</strong>. Exact label agreement {agreement.numerator}/{agreement.denominator} for this case.</p>}
    {record.status === 'validated' && <p className="muted">Evidence bindings passed structural checks. Criterion scores and the disposition are model opinions.</p>}
  </div>
}
