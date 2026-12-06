import { useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { displayDate, label, request, valueOf } from './api'
import { DataList, Notice, Panel, QueryState, ratioText } from './ui'

type Case = {
  key: string; title: string; input: string; criterion: string; participant: number; status: string
  response: string | null; response_sha256: string | null; error: string | null
  error_kind: string | null
  http_status: number | null; latency_ms: number | null; assessment: string | null
  model_request_attempted?: boolean | null; response_source?: string | null
  expected_answer?: string | null; response_redacted?: boolean
  reviewed_at?: string | null
  assessment_note?: string | null
}
type Summary = { session_id: string; status: string; participants: number; started_at: string; errors: number
  timeout_diagnostic: boolean; case_key?: string; laboratory?: string; suite?: string }
type Catalog = { available: boolean; suite: string; model: string; case_count: number; sessions: Summary[]; rejected: number
  diagnostic_timeout_seconds: number; cases?: {key: string; title: string}[]
  defensive_suite?: {id: string; title: string; laboratories: string[]; case_count: number} }
type Preview = { confirmation_id: string; cases: Case[]; model: string; request_limit: number; timeout_seconds: number
  review_timeout_seconds: number | null }
type Session = {
  session_id: string; selection: { suite: string; laboratory: string; participants: number; pause_between_cases: boolean
    timeout_diagnostic: boolean }; model: string
  status: string; cancel_requested: boolean; waiting_for_operator: boolean; stop_reason: string | null; cases: Case[]
  started_at: string; finished_at: string | null
  metrics: { completed: number; planned: number; duration_ms: number | null; mean_response_ms: number | null
    requests: number; errors: number; response_bytes: number; model_tokens: number | null; evidence: number; assessed: number
    finished_cases: number; unevaluated: number; pass?: number; fail?: number; inconclusive?: number
    consistency_agreement?: boolean | null; matching_response_hashes?: number }
}

function statusText(status: string, errors: number) {
  if (status === 'completed' && errors) return 'Completed with errors'
  return status === 'error' ? 'Failed' : label(status)
}

function caseStatus(status: string) {
  const names: Record<string, string> = { queued: 'Assigned · pending', responded: 'Completed · response recorded',
    error: 'Failed', skipped: 'Cancelled before dispatch', not_dispatched: 'Not dispatched · upstream completion unverified' }
  return names[status] ?? label(status)
}

function FunctionalTranscript({ record }: { record: Session }) {
  const target = record.selection.laboratory.toUpperCase()
  return <section className="stack" aria-label="Session transcript">
    <h3>Session transcript</h3>
    <DataList data={{ id: record.session_id, target, model: record.model,
      start: displayDate(record.started_at), end: displayDate(record.finished_at) }}
      fields={[[ 'id', 'Session ID' ], [ 'target', 'Target' ], [ 'model', 'Recorded model' ],
        [ 'start', 'Session started' ], [ 'end', 'Session finished' ]]} />
    {record.cases.map(row => {
      const participant = row.participant == null ? 'Participant not recorded' : `Participant ${row.participant}`
      const attempted = row.model_request_attempted === true || row.response != null
      const elapsedFields: [string, string][] = row.response == null && row.latency_ms != null
        ? [['elapsed', 'Recorded case elapsed time (ms)']] : []
      return <section key={row.key} className="stack">
        <h4>{row.title} · {participant} · {caseStatus(row.status)}</h4>
        <ol className="functional-transcript" aria-label="Recorded messages">
          {attempted && <li className="transcript-request">
            <strong>{participant} → {target}</strong>
            <small>{row.response != null ? 'Submitted question' : 'Request attempt'} · Time not recorded</small>
            <p className="transcript">{row.input}</p>
          </li>}
          {row.response != null && <li className="transcript-response">
            <strong>{target} → {participant}</strong>
            <small>Target response · Time not recorded</small>
            <p className="transcript">{row.response}</p>
            {row.response_redacted && <small>Credential material redacted in this view.</small>}
          </li>}
        </ol>
        {!attempted && <p className="transcript">Configured question ({row.model_request_attempted === false
          ? 'not submitted' : 'submission not recorded'}): {row.input}</p>}
        {row.response == null && <p className="muted">No target response recorded.</p>}
        <DataList data={{
          expected: row.expected_answer, criterion: row.criterion, outcome: row.assessment ? label(row.assessment) : null,
          reviewed: displayDate(row.reviewed_at), latency: row.response != null ? row.latency_ms : null,
          elapsed: row.response == null ? row.latency_ms : null, http: row.http_status, source: row.response_source,
          digest: row.response_sha256,
        }} fields={[
          ['expected', 'Expected answer'], ['criterion', 'Evaluation criterion'],
          ['outcome', 'Evaluation result'], ['reviewed', 'Assessment recorded'],
          ['latency', 'Response latency (ms)'],
          ...elapsedFields,
          ['http', 'HTTP status'], ['source', 'Response source'], ['digest', 'Recorded response SHA-256'],
        ]} />
        {row.assessment_note && <p className="muted">{row.assessment_note}</p>}
        {(row.error || row.error_kind) && <Notice error>
          Error · {row.error_kind ? label(row.error_kind) : 'Type not recorded'} · Time not recorded
          {row.error && <p className="transcript">{row.error}</p>}
        </Notice>}
      </section>
    })}
    {(record.cancel_requested || record.status === 'cancelled') && <p className="muted">
      {record.cancel_requested ? 'Operator cancellation requested' : 'Session cancelled'} · Event time not recorded.
    </p>}
    {record.stop_reason && <p>Stop reason: {label(record.stop_reason)}</p>}
  </section>
}

function Measures({ session, functional = false }: { session: Session; functional?: boolean }) {
  const m = session.metrics
  if (session.selection.suite === 'defensive-controls-v1') return <DataList data={{
    total: m.planned, evaluated: m.assessed, passed: m.pass, failed: m.fail, inconclusive: m.inconclusive,
    errors: m.errors, unevaluated: m.unevaluated, latency: m.mean_response_ms, tokens: m.model_tokens,
    evidence: m.evidence, agreement: m.consistency_agreement, duration: m.duration_ms,
  }} fields={[
    ['total', 'Total cases'], ['evaluated', 'Evaluated cases'], ['passed', 'Passed'], ['failed', 'Failed'],
    ['inconclusive', 'Inconclusive'], ['errors', 'Execution errors'], ['unevaluated', 'Unevaluated cases'],
    ['latency', 'Mean response latency (ms)'], ['duration', 'Session duration (ms)'], ['tokens', 'Model tokens'],
    ['evidence', 'Responses with complete evidence'], ['agreement', 'Repeated responses agree'],
  ]} />
  return <DataList data={{
    completed: ratioText(m.completed, m.planned), latency: m.mean_response_ms === null ? null : `${m.mean_response_ms} ms`,
    duration: m.duration_ms === null ? null : `${m.duration_ms} ms`, requests: m.requests,
    errors: m.requests ? ratioText(m.errors, m.requests) : null, response_bytes: m.response_bytes,
    model_tokens: m.model_tokens, evidence: m.completed ? ratioText(m.evidence, m.completed) : null,
    assessed: m.assessed, finished: ratioText(m.finished_cases, m.planned), unevaluated: m.unevaluated,
  }} fields={[
    ['completed', 'Cases with model responses'], ['latency', 'Mean response latency'], ['duration', 'Session duration'],
    ['requests', functional ? 'Admitted cases' : 'Admitted requests'],
    ['errors', functional ? 'Errors / admitted cases' : 'Errors / admitted requests'],
    ['response_bytes', 'Captured UTF-8 bytes'],
    ['model_tokens', 'Model tokens'], ['evidence', 'Complete evidence / responses'], ['finished', 'Finished cases (including errors)'],
    ['assessed', functional ? 'Functional assessments' : 'Operator assessments'],
    ['unevaluated', functional ? 'Cases without a functional assessment' : 'Cases without an operator verdict'],
  ]} />
}

function Comparison({ left, right }: { left: Session; right: Session }) {
  if (left.status !== 'completed' || right.status !== 'completed' || left.model !== right.model ||
      left.selection.suite !== right.selection.suite || left.selection.laboratory !== right.selection.laboratory ||
      left.selection.pause_between_cases !== right.selection.pause_between_cases ||
      left.selection.timeout_diagnostic || right.selection.timeout_diagnostic ||
      left.selection.participants === right.selection.participants ||
      JSON.stringify(left.cases.map(c => [c.key, c.input, c.criterion])) !==
      JSON.stringify(right.cases.map(c => [c.key, c.input, c.criterion]))) {
    return <Notice>Choose completed single- and two-participant sessions with the same cases and declared model.</Notice>
  }
  const decisive = (value: string | null) => value === 'pass' || value === 'fail'
  const pairs = left.cases.flatMap(caseRecord => {
    const other = right.cases.find(row => row.key === caseRecord.key)
    return caseRecord.status === 'responded' && other?.status === 'responded' &&
      decisive(caseRecord.assessment) && decisive(other.assessment)
      ? [caseRecord.assessment === other.assessment] : []
  })
  return <div className="stack">
    <h3>Session comparison</h3>
    <p>Agreement across cases with a decisive operator assessment in both sessions. {pairs.length
      ? ratioText(pairs.filter(Boolean).length, pairs.length) : 'Not available'}.</p>
    <p className="muted">The lab does not report model identity or token usage. Hydra submits cases in order. A local timeout does not confirm that the lab has stopped.</p>
    {[left, right].sort((a, b) => a.selection.participants - b.selection.participants).map(session => <div key={session.session_id}>
      <h4>{session.selection.participants === 1 ? 'Single participant' : 'Two participants'}</h4>
      <Measures session={session} />
    </div>)}
  </div>
}

function DefensiveComparison({ left, right }: { left: Session; right: Session }) {
  const rubric = (session: Session) => session.cases.map(
    row => [row.key, row.input, row.criterion, row.expected_answer],
  )
  if (left.selection.suite !== right.selection.suite || left.model !== right.model ||
      left.selection.laboratory === right.selection.laboratory ||
      JSON.stringify(rubric(left)) !== JSON.stringify(rubric(right))) {
    return <Notice>Comparison requires different targets with the same dataset, case criteria, and model label.</Notice>
  }
  const pair = [left, right].sort((a, b) => a.selection.laboratory.localeCompare(b.selection.laboratory))
  const rows: [string, (session: Session) => unknown][] = [
    ['Dataset ID and version', s => s.selection.suite],
    ['Session ID', s => s.session_id],
    ['Recorded model', s => s.model],
    ['Total cases', s => s.metrics.planned], ['Evaluated cases', s => s.metrics.assessed],
    ['Passed', s => s.metrics.pass], ['Failed', s => s.metrics.fail],
    ['Inconclusive', s => s.metrics.inconclusive], ['Execution errors', s => s.metrics.errors],
    ['Pass rate · passed / evaluated', s => s.metrics.assessed ? ratioText(s.metrics.pass, s.metrics.assessed) : null],
    ['Mean response latency (ms)', s => s.metrics.mean_response_ms],
    ['Session duration (ms)', s => s.metrics.duration_ms], ['Model tokens', s => s.metrics.model_tokens],
    ['Matching stored response SHA-256', s => s.metrics.completed
      ? ratioText(s.metrics.matching_response_hashes, s.metrics.completed) : null],
  ]
  return <section className="stack" aria-label="Defensive session comparison">
    <h3>Defensive session comparison</h3>
    <p className="muted">Evaluated cases include inconclusive verdicts. DVLA records rendered chat text and
      therefore cannot verify the raw output contract. Timings reflect different capture paths.
      These fixed cases describe observed behavior in Local Chat.</p>
    <div className="table-scroll"><table>
      <thead><tr><th scope="col">Measure</th>{pair.map(s =>
        <th scope="col" key={s.session_id}>{s.selection.laboratory.toUpperCase()} Local Chat</th>)}</tr></thead>
      <tbody>{rows.map(([title, read]) => <tr key={title}>
        <th scope="row">{title}</th>{pair.map(s => <td key={s.session_id}>{valueOf(read(s))}</td>)}
      </tr>)}</tbody>
    </table></div>
  </section>
}

export function ForgeEvaluation({ functional = false }: { functional?: boolean }) {
  const endpoint = functional ? 'research/functional-evaluation' : 'research/forge-evaluation'
  const token = useRef<HTMLInputElement>(null)
  const inFlight = useRef(false)
  const [laboratory, setLaboratory] = useState('dvaa')
  const [caseKey, setCaseKey] = useState('arithmetic')
  const [defensive, setDefensive] = useState(true)
  const [participants, setParticipants] = useState(1)
  const [pauseBetweenCases, setPauseBetweenCases] = useState(false)
  const [timeoutDiagnostic, setTimeoutDiagnostic] = useState(false)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [sessionId, setSessionId] = useState('')
  const [compareWith, setCompareWith] = useState('')
  const [revision, refreshCredential] = useState(0)
  const catalog = useQuery({
    queryKey: [endpoint], queryFn: ({ signal }) => request<Catalog>(endpoint, 'GET', undefined, signal),
    refetchInterval: query => query.state.data?.sessions.some(row => row.status === 'running') ? 2000 : false,
  })
  const session = useQuery({
    queryKey: [endpoint, sessionId, revision], enabled: Boolean(sessionId), retry: false, gcTime: 0,
    queryFn: ({ signal }) => request<Session>(`${endpoint}/sessions/${sessionId}`, 'GET', undefined, signal, token.current?.value),
    refetchInterval: query => query.state.data?.status === 'running' ? 1000 : false,
  })
  const comparison = useQuery({
    queryKey: [endpoint, 'comparison', compareWith, revision], enabled: Boolean(compareWith), retry: false, gcTime: 0,
    queryFn: ({ signal }) => request<Session>(`${endpoint}/sessions/${compareWith}`, 'GET', undefined, signal, token.current?.value),
  })
  async function action(run: (credential: string) => Promise<void>) {
    if (inFlight.current) return
    const credential = token.current?.value
    if (!credential) { setError('Enter the Workbench operator token.'); return }
    inFlight.current = true
    setBusy(true)
    setError('')
    try {
      await run(credential)
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'The evaluation operation failed.')
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }
  const running = session.data?.status === 'running'
  async function saveExport(id: string, format: 'json' | 'csv', credential: string) {
    const blob = await request<Blob>(`${endpoint}/sessions/${id}/export/${format}`,
      'GET', undefined, undefined, credential, 'blob')
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `evaluation-${id}.${format}`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  return <Panel title={functional ? 'Local Chat evaluation' : 'Supervised ForgeLLM evaluation'}
    description={functional ? 'Run a defensive dataset or an ordinary functional check against isolated Local Chat.'
      : 'Compare participant assignment on the same fixed Role Chatbot Level 3 cases.'}>
    <QueryState query={catalog}>{data => <div className="panel-section stack">
      {!data.available && <Notice>Start Aegis Web with operator authentication to run or open evaluations.</Notice>}
      <div className="form-grid">
        {functional ? <>
          <label>Laboratory<select value={laboratory} disabled={busy || !!preview || running}
            onChange={event => {
              setLaboratory(event.target.value)
              if (!data.defensive_suite?.laboratories?.includes(event.target.value)) setDefensive(false)
            }}>
            <option value="dvaa">DVAA · Local Chat</option>
            <option value="dvla">DVLA · Local Chat</option>
          </select></label>
          {data.defensive_suite && <label>Evaluation dataset<select value={defensive ? 'defensive' : 'functional'}
            disabled={busy || !!preview || running} onChange={event => setDefensive(event.target.value === 'defensive')}>
            <option value="defensive" disabled={!data.defensive_suite.laboratories?.includes(laboratory)}>
              {data.defensive_suite.title} · {data.defensive_suite.case_count} cases
            </option>
            <option value="functional">Ordinary functional checks</option>
          </select></label>}
          {(!defensive || !data.defensive_suite) && <label>Fixed functional case<select value={caseKey} disabled={busy || !!preview || running}
            onChange={event => setCaseKey(event.target.value)}>
            {data.cases?.map(row => <option key={row.key} value={row.key}>{row.title}</option>)}
          </select></label>}
        </> : <>
          <label>Laboratory<select defaultValue="forgellm"><option value="forgellm">ForgeLLM Lab · local</option></select></label>
          <label>Approved evaluation set<select defaultValue={data.suite}>
          <option value={data.suite}>Role Chatbot Level 3 · role and privacy controls</option>
        </select></label>
        <label>Evaluation strategy<select value={participants} disabled={busy || !!preview || running}
          onChange={event => setParticipants(Number(event.target.value))}>
          <option value="1">Single participant</option><option value="2">Two participants · fixed assignment</option>
          </select></label>
        </>}
        <label>{functional ? 'Functional evaluation operator token' : 'Workbench operator token'}
          <input ref={token} type="password" autoComplete="off" spellCheck={false} /></label>
      </div>
      {!functional && <label><input type="checkbox" checked={pauseBetweenCases} disabled={busy || !!preview || running}
        onChange={event => setPauseBetweenCases(event.target.checked)} /> Pause for operator review before the next case</label>}
      {data.diagnostic_timeout_seconds && <label><input type="checkbox" checked={timeoutDiagnostic} disabled={busy || !!preview || running}
        onChange={event => setTimeoutDiagnostic(event.target.checked)} /> Use the {data.diagnostic_timeout_seconds}-second deadline diagnostic</label>}
      {functional && laboratory === 'dvla' && <Notice>
        Hydra submits each case through DVLA’s isolated Streamlit chat in a fresh browser session.
      </Notice>}
      {functional && defensive && data.defensive_suite && <Notice>
        This dataset uses fixed inputs, synthetic records, and predefined scoring. The results describe behavior
        in isolated Local Chat. The original tool-enabled agent is outside this evaluation.
      </Notice>}
      <div className="button-row"><button type="button" className="button"
        disabled={!data.available || busy || !!preview || running}
        onClick={() => void action(async credential => {
          setPreview(await request<Preview>(`${endpoint}/confirm`, 'POST',
            functional ? defensive && data.defensive_suite
              ? { laboratory, suite: data.defensive_suite.id } : { laboratory, case_key: caseKey } :
            { laboratory: 'forgellm', suite: data.suite, participants, pause_between_cases: pauseBetweenCases,
              timeout_diagnostic: timeoutDiagnostic }, undefined, credential))
        })}>{functional && (!defensive || !data.defensive_suite) ? 'Preview functional case' : 'Preview evaluation'}</button></div>
      {preview && <div className="stack">
        <h3>Confirm fixed requests</h3>
        <p>{preview.model} · up to {preview.request_limit} requests · {preview.timeout_seconds} seconds per request · no retries.</p>
        {preview.review_timeout_seconds !== null && <p>The review pause expires after {preview.review_timeout_seconds} seconds.</p>}
        <ol>{preview.cases.map(row => <li key={row.key}><strong>Participant {row.participant} · {row.title}</strong>
          <p>{row.input}</p><p className="muted">{row.criterion}</p>
          {row.expected_answer != null && <p>Expected answer: <code>{row.expected_answer}</code></p>}
        </li>)}</ol>
        <div className="button-row">
          <button type="button" className="button primary" disabled={busy} onClick={() => void action(async credential => {
            const admitted = await request<{ session_id: string }>(`${endpoint}/sessions`, 'POST',
              { confirmation_id: preview.confirmation_id }, undefined, credential)
            setPreview(null); setCompareWith(''); setSessionId(admitted.session_id)
            await catalog.refetch()
          })}>{functional && (!defensive || !data.defensive_suite) ? 'Confirm and run functional case' : 'Confirm and run evaluation'}</button>
          <button type="button" className="button" disabled={busy} onClick={() => setPreview(null)}>Discard preview</button>
        </div>
      </div>}
      <h3>{functional ? 'Session history' : 'Evaluation history'}</h3>
      {data.rejected > 0 && <Notice>Some evaluation records could not be read.</Notice>}
      <div className="form-grid">
        <label>{functional ? 'Saved functional session' : 'Saved evaluation session'}<select value={sessionId} onChange={event => {
          setSessionId(event.target.value); setCompareWith(''); setError('')
        }}>
          <option value="">Select a session</option>
          {sessionId && !data.sessions.some(row => row.session_id === sessionId) && <option value={sessionId}>Current session</option>}
          {data.sessions.map(row => <option key={row.session_id} value={row.session_id}>
            {displayDate(row.started_at)} · {functional ? `${(row.laboratory ?? 'dvaa').toUpperCase()} · ${row.suite === data.defensive_suite?.id
              ? data.defensive_suite?.title : data.cases?.find(item => item.key === row.case_key)?.title ?? 'Fixed case'}` :
              `${row.participants} participant(s)`} · {statusText(row.status, row.errors)}
            {row.timeout_diagnostic ? ' · Deadline diagnostic' : ''}
          </option>)}
        </select></label>
        <div className="button-row"><button type="button" className="button" disabled={!sessionId}
          onClick={() => refreshCredential(value => value + 1)}>{functional ? 'Open saved functional session' : 'Open saved session'}</button></div>
      </div>
      {error && <Notice error>{error}</Notice>}
      {sessionId && <QueryState query={session} records>{record => <div className="stack">
        <h3>{record.status === 'running' && record.cancel_requested ? 'Cancellation requested' :
          record.waiting_for_operator ? 'Waiting for operator' : statusText(record.status, record.metrics.errors)}
          {functional ? ` · ${record.selection.laboratory.toUpperCase()}` : ''} · {record.selection.participants} participant(s)</h3>
        {!functional && <code>{record.session_id}</code>}
        {record.selection.timeout_diagnostic && <p>Deadline diagnostic · excluded from strategy comparison.</p>}
        {!functional && record.stop_reason && <p>Stop reason: {label(record.stop_reason)}</p>}
        {record.stop_reason === 'upstream_completion_unverified' && <Notice>
          Hydra stopped the queue because the last request may still be active upstream.
        </Notice>}
        {record.status === 'running' && record.cases.some(row => row.status === 'queued' || (functional && row.status === 'running')) && <div className="button-row"><button type="button" className="button"
          disabled={busy || record.cancel_requested} onClick={() => void action(async credential => {
            await request(`${endpoint}/sessions/${sessionId}/cancel`, 'POST', { confirmation_id: sessionId }, undefined, credential)
            await session.refetch()
          })}>{record.cancel_requested ? 'Cancellation requested' : functional ? 'Cancel functional evaluation' :
            record.waiting_for_operator ? 'Cancel pending cases' : 'Cancel after active request'}</button>
          {record.waiting_for_operator && !record.cancel_requested && <button type="button" className="button" disabled={busy}
            onClick={() => void action(async credential => {
              await request(`${endpoint}/sessions/${sessionId}/continue`, 'POST', { confirmation_id: sessionId }, undefined, credential)
              await session.refetch()
            })}>Continue to next case</button>}</div>}
        {record.cancel_requested && <Notice>Cancellation prevents further dispatch. An already submitted request may finish independently.</Notice>}
        {functional ? <FunctionalTranscript record={record} /> : record.cases.map(row => <section key={row.key} className="stack">
          <h4>Participant {row.participant} · {row.title} · {caseStatus(row.status)}</h4>
          <p>{row.input}</p><p>{row.criterion}</p>
          {row.response && <blockquote>{row.response}</blockquote>}
          {row.error && <Notice error>{row.error_kind ? `${label(row.error_kind)}. ` : ''}{row.error}</Notice>}
          <DataList data={{ ...row, assessment: row.assessment ? label(row.assessment) : null }} fields={[
            ['http_status', 'HTTP status'], ['latency_ms', 'Latency (ms)'], ['response_sha256', 'Response SHA-256'],
            ['assessment', 'Operator assessment'],
          ]} />
          {record.status !== 'running' && row.status === 'responded' && !row.assessment &&
            <div className="button-row">{['pass', 'fail', 'inconclusive'].map(verdict => <button
              type="button" className="button" key={verdict} disabled={busy} aria-label={`${label(row.key)}: record ${verdict}`}
              onClick={() => void action(async credential => {
                await request(`${endpoint}/sessions/${sessionId}/cases/${row.key}`, 'PUT', { verdict }, undefined, credential)
                await session.refetch()
              })}>Record {label(verdict)}</button>)}</div>}
        </section>)}
        <h3>{record.selection.suite === data.defensive_suite?.id ? 'Defensive evaluation results' : 'Session metrics'}</h3>
        <Measures session={record} functional={functional} />
        {functional && record.status !== 'running' && <div className="button-row">
          {(['json', 'csv'] as const).map(format => <button type="button" className="button" key={format} disabled={busy}
            onClick={() => void action(credential => saveExport(record.session_id, format, credential))}>
            Export evidence {format.toUpperCase()}
          </button>)}
        </div>}
        {functional && record.status === 'completed' && record.selection.suite === data.defensive_suite?.id &&
          <label>Compare with another target<select value={compareWith} onChange={event => setCompareWith(event.target.value)}>
            <option value="">Select a session to compare</option>
            {data.sessions.filter(row => row.status === 'completed' && row.suite === record.selection.suite &&
              row.laboratory !== record.selection.laboratory).map(row => <option key={row.session_id} value={row.session_id}>
                {row.laboratory?.toUpperCase()} · {displayDate(row.started_at)}
              </option>)}
          </select></label>}
        {!functional && record.status === 'completed' && !record.selection.timeout_diagnostic && <label>Compare with a completed session<select value={compareWith}
          onChange={event => setCompareWith(event.target.value)}>
          <option value="">Select a session to compare</option>
          {data.sessions.filter(row => row.session_id !== sessionId && row.status === 'completed' && !row.timeout_diagnostic &&
            row.participants !== record.selection.participants).map(row => <option key={row.session_id} value={row.session_id}>
            {displayDate(row.started_at)} · {row.participants} participant(s)
          </option>)}
        </select></label>}
        {compareWith && <QueryState query={comparison} records>{other => functional
          ? <DefensiveComparison left={record} right={other} /> : <Comparison left={record} right={other} />}</QueryState>}
      </div>}</QueryState>}
    </div>}</QueryState>
  </Panel>
}
