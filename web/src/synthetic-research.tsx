import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link, useSearchParams } from 'react-router-dom'
import { label, request, useRecordedData, type Data } from './api'
import { ForgeEvaluation } from './forge-evaluation'
import { DataList, Empty, Notice, PageTitle, Panel, QueryState, ratioText } from './ui'

const endpoint = 'research/synthetic/'
type SessionSummary = { session_id: string; reason: string }
type History = { configured: boolean; sessions: SessionSummary[]; rejected: number }
type Metric = {
  availability: 'available' | 'unavailable'; ticks: number | null; missing: number
  numerator: number | null; denominator: number | null
}
type Detail = {
  case_key: string; arm: number; policy_version: string
  report: { terminal: Data; metrics: Record<string, Metric>; artifact_state: string }
  participants: { participant_id: string; slot: number; state: string; assigned_tasks: number;
    assessed_tasks: number; failed_tasks: number; charged_units: number }[]
  tasks: { key: string; state: string; participant_slot: number | null;
    result: boolean | number | [number, number] | null; verdict: string | null }[]
  accounting: Data
  scheduling_events?: SchedulingEvent[]
}
type SchedulingEvent = {
  seq: number; tick: number; kind: 'candidate_inspected' | 'proposal_decided' | 'assignment_granted'
  task_key: string; participant_slot: number; decision: 'granted' | 'duplicate' | null; evidence_id: string
}
type Replay = { outcome: 'match' | 'different' | 'unavailable'; reason: string | null; first_difference_seq: number | null }
type Draft = { fixture: string; arm: number; work_limit: number }
type Catalog = { key: string; tasks: { key: string; prerequisites: string[] }[] }
type DraftOptions = { fixtures: string[]; arms: number[]; draft: Draft | null; catalog?: Catalog }
type Readiness = { available: boolean; qualification: string; verification: string; blockers: string[] }
const fixtureLabels: Record<string, string> = {
  plain: 'Plain fixture', cancel: 'Cancellation diagnostic', cleanup: 'Cleanup fault diagnostic',
  missing: 'Missing observation diagnostic',
}
const armLabels: Record<number, string> = {
  1: 'Single participant, fixed', 2: 'Single participant, state-aware',
  3: 'Two participants, fixed partition', 4: 'Two participants, coordinated',
}
const armDescriptions: Record<number, string> = {
  1: 'Selects ready tasks in fixed priority order.',
  2: 'Prioritizes ready tasks that unlock or advance blocked work.',
  3: 'Each slot selects ready tasks from its fixed partition.',
  4: 'Slots alternate turns and share dependency-aware task selection.',
}
const blockerLabels: Record<string, string> = {
  trusted_host_verifier_unavailable: 'Trusted host verification is unavailable.',
  unsupported_environment: 'No qualified execution environment is bound.',
  missing_evidence: 'Independent containment evidence is missing.',
  approved_runner_unavailable: 'No approved isolated runner is connected.',
}

function DraftForm({ options }: { options: DraftOptions }) {
  const client = useQueryClient()
  const [fixture, setFixture] = useState(options.draft?.fixture ?? 'plain')
  const [arm, setArm] = useState(options.draft?.arm ?? 1)
  const [limit, setLimit] = useState(String(options.draft?.work_limit ?? 64))
  const [validation, setValidation] = useState('')
  const save = useMutation({
    mutationFn: (draft: Draft) => request<{ draft: Draft }>(endpoint + 'draft', 'PUT', draft),
    onSuccess: ({ draft }) => client.setQueryData<DraftOptions>([endpoint + 'draft'], current =>
      current && { ...current, draft }),
  })
  function edited() {
    setValidation('')
    save.reset()
  }
  return <form className="stack" noValidate onSubmit={event => {
    event.preventDefault()
    if (save.isPending) return
    const work_limit = Number(limit)
    if (!Number.isInteger(work_limit) || work_limit < 1 || work_limit > 4096) {
      setValidation('Enter a whole number from 1 to 4096 logical work units.')
      return
    }
    save.mutate({ fixture, arm, work_limit })
  }}>
    <fieldset disabled={save.isPending} className="form-grid">
      <label>Neutral fixture<select value={fixture} onChange={event => { setFixture(event.target.value); edited() }}>
        {options.fixtures.map(key => <option key={key} value={key}>{fixtureLabels[key] ?? key}</option>)}
      </select></label>
      <label>Experimental arm<select value={arm} aria-describedby="synthetic-arm-description"
        onChange={event => { setArm(Number(event.target.value)); edited() }}>
        {options.arms.map(id => <option key={id} value={id}>{id} · {armLabels[id]}</option>)}
      </select></label>
      <label>Logical work limit<input type="number" min={1} max={4096} step={1} required
        aria-invalid={Boolean(validation)} value={limit}
        onChange={event => { setLimit(event.target.value); edited() }} /></label>
    </fieldset>
    <p className="muted" id="synthetic-arm-description">
      <strong>{arm > 2 ? '2 scripted participants' : '1 scripted participant'}</strong> · {armDescriptions[arm]}
    </p>
    <div className="button-row">
      <button className="button primary" type="submit" disabled={save.isPending}>
        {save.isPending ? 'Saving…' : 'Save configuration'}
      </button>
    </div>
    {validation && <Notice error>{validation}</Notice>}
    {save.isError && <Notice error>{save.error.message}</Notice>}
    {save.isSuccess && <Notice>Configuration saved. No simulation was started.</Notice>}
  </form>
}

function SyntheticConfiguration() {
  const query = useRecordedData<DraftOptions>(endpoint + 'draft')
  return <div className="panel-section stack">
    <QueryState query={query}>{options => <>
      <DraftForm options={options} />
      <TaskDependencies catalog={options.catalog} />
    </>}</QueryState>
  </div>
}

function TaskDependencies({ catalog }: { catalog?: Catalog }) {
  return <section className="stack" aria-labelledby="hydra-task-dependencies">
    <h3 id="hydra-task-dependencies">Planned task dependencies</h3>
    {catalog ? <>
      <p className="muted">All neutral fixtures share the <code>{catalog.key}</code> task catalog. Arrows point from prerequisites to the dependent task.</p>
      <div className="table-scroll"><table>
        <thead><tr><th scope="col">Prerequisites</th><th scope="col">Task</th></tr></thead>
        <tbody>{catalog.tasks.map(task => <tr key={task.key}>
          <td>{task.prerequisites.length ? <>
            {task.prerequisites.map((key, index) => <span key={key}>{index > 0 && ' + '}<code>{key}</code></span>)}
            {' '}<span aria-hidden="true">→</span>
          </> : 'None'}</td>
          <th scope="row"><code>{task.key}</code></th>
        </tr>)}</tbody>
      </table></div>
    </> : <Notice>The fixed task catalog is unavailable.</Notice>}
  </section>
}

function SchedulingDecisions({ events }: { events?: SchedulingEvent[] }) {
  return <section className="stack" aria-labelledby="hydra-scheduling-decisions">
    <h3 id="hydra-scheduling-decisions">Observed scheduling decisions</h3>
    {!events?.length ? <Notice>The verified session has no available scheduling events.</Notice> : <>
      <p className="muted">Recorded events in evidence order. An inspection alone does not establish a decision.</p>
      {!events.some(event => event.kind !== 'candidate_inspected') &&
        <Notice>The verified trace records candidate inspections but no proposal decisions or assignment grants.</Notice>}
      <div className="table-scroll"><table>
        <thead><tr><th scope="col">Event</th><th scope="col">Tick</th><th scope="col">Participant slot</th>
          <th scope="col">Task</th><th scope="col">Recorded action</th><th scope="col">Evidence reference</th></tr></thead>
        <tbody>{events.map(event => <tr key={event.seq}>
          <th scope="row">{event.seq}</th><td>{event.tick}</td><td>{event.participant_slot + 1}</td>
          <td><code>{event.task_key}</code></td>
          <td>{event.decision ? `${label(event.kind)} · ${label(event.decision)}` : label(event.kind)}</td>
          <td><details><summary>Evidence ID</summary><code>{event.evidence_id}</code></details></td>
        </tr>)}</tbody>
      </table></div>
    </>}
  </section>
}

function SessionDetails({ identity }: { identity: string }) {
  const query = useRecordedData<Detail>(endpoint + 'sessions/' + encodeURIComponent(identity))
  return <QueryState query={query} records>{data => <div className="stack">
    <h3>Terminal disposition</h3>
    <DataList data={{ ...data.report.terminal, case_key: data.case_key, arm: data.arm, policy: data.policy_version,
      artifact_state: data.report.artifact_state }} fields={[
      ['case_key', 'Fixture'], ['arm', 'Arm'], ['policy', 'Scheduling policy'],
      ['logical_reason', 'Stop reason'], ['stop_tick', 'Stop tick'],
      ['local_end', 'Local end'], ['cleanup', 'Cleanup'], ['artifact_state', 'Artifacts'],
      ['cancel_requested_tick', 'Cancellation requested'], ['cancel_observed_tick', 'Cancellation observed'],
    ]} />
    <SchedulingDecisions events={data.scheduling_events} />
    <h3>Participant accounting</h3>
    <div className="table-scroll"><table>
      <thead><tr><th scope="col">Slot</th><th scope="col">Participant</th><th scope="col">State</th>
        <th scope="col">Assigned</th><th scope="col">Assessed</th><th scope="col">Failed</th>
        <th scope="col">Charged units</th></tr></thead>
      <tbody>{data.participants.map(row => <tr key={row.participant_id}>
        <th scope="row">{row.slot + 1}</th><td className="mono">{row.participant_id}</td>
        <td>{label(row.state)}</td><td>{row.assigned_tasks}</td><td>{row.assessed_tasks}</td>
        <td>{row.failed_tasks}</td><td>{row.charged_units}</td>
      </tr>)}</tbody>
    </table></div>
    <h3>Task outcomes</h3>
    <div className="table-scroll"><table>
      <thead><tr><th scope="col">Task</th><th scope="col">Participant slot</th><th scope="col">State</th>
        <th scope="col">Result</th><th scope="col">Verdict</th></tr></thead>
      <tbody>{data.tasks.map(task => <tr key={task.key}><th scope="row">{task.key}</th>
        <td>{task.participant_slot === null ? 'Unassigned' : task.participant_slot + 1}</td>
        <td>{label(task.state)}</td><td>{task.result === null ? 'Not recorded' : JSON.stringify(task.result)}</td>
        <td>{task.verdict === null ? 'Not recorded' : label(task.verdict)}</td></tr>)}</tbody>
    </table></div>
    <h3>Logical accounting</h3>
    <DataList data={data.accounting} fields={[
      ['limit', 'Limit'], ['charged', 'Charged'], ['pending', 'Pending'],
      ['released', 'Released'], ['remaining', 'Remaining'],
    ]} />
    <h3>Recorded metrics</h3>
    <div className="table-scroll"><table>
      <thead><tr><th scope="col">Metric</th><th scope="col">Value</th><th scope="col">Missing</th></tr></thead>
      <tbody>{Object.entries(data.report.metrics).map(([id, metric]) => <tr key={id}>
        <th scope="row">{label(id.replace(/^simulation\./, ''))}</th>
        <td>{metric.ticks !== null ? `${metric.ticks} ticks`
          : metric.numerator !== null && metric.denominator !== null ? ratioText(metric.numerator, metric.denominator)
            : 'Unavailable'}</td><td>{metric.missing}</td>
      </tr>)}</tbody>
    </table></div>
  </div>}</QueryState>
}

function ReplayResult({ left, right }: { left: string; right: string }) {
  const path = endpoint + 'replay?' + new URLSearchParams({ left, right })
  const query = useRecordedData<Replay>(path)
  return <QueryState query={query} records>{result =>
    <DataList data={result} fields={[
      ['outcome', 'Replay result'], ['reason', 'Reason'], ['first_difference_seq', 'First differing event'],
    ]} />
  }</QueryState>
}

function ReplayComparison({ primary, sessions, saved, onCompare }: {
  primary: string; sessions: SessionSummary[]; saved: string; onCompare: (identity: string) => void
}) {
  const [candidate, setCandidate] = useState(saved)
  return <div className="stack">
    <h3>Replay comparison</h3>
    <form className="form-grid" onSubmit={event => { event.preventDefault(); if (candidate) onCompare(candidate) }}>
      <label>Second verified session<select value={candidate} onChange={event => setCandidate(event.target.value)}>
        <option value="">Select a session</option>
        {sessions.filter(session => session.session_id !== primary).map(session =>
          <option key={session.session_id} value={session.session_id}>{session.session_id}</option>)}
      </select></label>
      <div className="button-row"><button className="button" type="submit" disabled={!candidate}>Compare verified sessions</button></div>
    </form>
    {saved && <ReplayResult left={primary} right={saved} />}
  </div>
}

function SessionHistory() {
  const history = useRecordedData<History>(endpoint + 'sessions')
  const [params, setParams] = useSearchParams()
  const selected = params.get('syntheticSession') || ''
  const compared = params.get('syntheticReplay') || ''
  function select(primary: string, replay = '') {
    setParams(previous => {
      const next = new URLSearchParams(previous)
      if (primary) next.set('syntheticSession', primary)
      else next.delete('syntheticSession')
      if (replay) next.set('syntheticReplay', replay)
      else next.delete('syntheticReplay')
      return next
    }, { replace: true, preventScrollReset: true })
  }
  return <Panel title="Session history"
    description="Verified outcomes, participant accounting, and replay."
    action={<button type="button" className="button" disabled={history.isFetching}
      onClick={() => void history.refetch()}>Refresh synthetic records</button>}>
    <QueryState query={history} records>{({ configured, sessions, rejected }) => {
      const has = (identity: string) => sessions.some(session => session.session_id === identity)
      const primary = has(selected) ? selected : ''
      const replay = primary !== compared && has(compared) ? compared : ''
      return <div className="panel-section stack">
        {rejected > 0 && <Notice>Excluded {rejected} incomplete or invalid synthetic record sets.</Notice>}
        {!sessions.length ? <Empty title="No verified synthetic sessions">
          {configured ? 'The synthetic records directory has no verified session bundles.'
            : 'No completed records are available in this workspace.'}
        </Empty> : <>
          {selected && !primary && <Notice>The previously selected session is unavailable.</Notice>}
          <label>Verified synthetic session<select value={primary} onChange={event => select(event.target.value)}>
            <option value="">Select a session</option>
            {sessions.map(session => <option key={session.session_id} value={session.session_id}>
              {session.session_id} · {label(session.reason)}
            </option>)}
          </select></label>
          {primary && <SessionDetails identity={primary} />}
        </>}
        {!primary && <section className="stack">
          <h3>Observed scheduling decisions</h3>
          <p className="muted">{sessions.length ? 'Select a verified session to view its recorded scheduling events.'
            : 'Scheduling decisions are unavailable because there are no verified session records.'}</p>
        </section>}
        {sessions.length < 2 && <p className="muted">Replay comparison requires two verified sessions.</p>}
        {primary && sessions.length > 1 && <ReplayComparison key={primary} primary={primary}
          sessions={sessions} saved={replay} onCompare={identity => select(primary, identity)} />}
      </div>
    }}</QueryState>
  </Panel>
}

function ExecutionReadiness() {
  const query = useRecordedData<Readiness>(endpoint + 'readiness')
  return <Panel title="Execution readiness" action={<button type="button" className="button"
    disabled={query.isFetching} onClick={() => void query.refetch()}>Refresh readiness</button>}>
    <div className="panel-section stack" id="hydra-execution-readiness">
      <QueryState query={query}>{data => <>
        {!data.available && <Notice>Execution blocked.</Notice>}
        <DataList data={data} fields={[
          ['qualification', 'Containment qualification (S17-A)'],
          ['verification', 'Independent verification'],
        ]} />
        {data.blockers.length > 0 && <ul>
          {data.blockers.map(code => <li key={code}>{blockerLabels[code] ?? label(code)}</li>)}
        </ul>}
      </>}</QueryState>
      <div className="button-row">
        <button type="button" className="button primary" disabled
          aria-describedby="hydra-execution-readiness">Start simulation</button>
      </div>
    </div>
  </Panel>
}

export function HydraWorkspace() {
  return <>
    <PageTitle title="Synthetic Lab (Legacy)" description="Legacy synthetic coordination sessions and verified results."
      actions={<Link className="button" to="/research?lab=dvla#laboratories">Review DVLA laboratory record</Link>} />
    <ForgeEvaluation functional />
    <ForgeEvaluation />
    <ExecutionReadiness />
    <ForgeAvailability />
    <Panel title="Session configuration" description="Save a fixed fixture, experimental arm, and logical work limit.">
      <SyntheticConfiguration />
    </Panel>
    <SessionHistory />
  </>
}

type Availability = {
  target_url: string; method: string; observed_at: string
  status: number; content_type: string; body_sha256: string
}

function ForgeAvailability() {
  const query = useRecordedData<Availability | null>(endpoint + 'forge-availability')
  return <Panel title="ForgeLLM Lab evidence">
    <ForgeBenignControl />
    <div className="panel-section"><h3>Public reachability</h3></div>
    <QueryState query={query} records>{record => record ? <DataList data={{ ...record,
      outcome: record.status === 200 ? 'Public page reachable' : 'Unexpected HTTP response',
    }} fields={[
      ['target_url', 'Observed URL'], ['method', 'HTTP method'], ['status', 'HTTP status'],
      ['outcome', 'Availability outcome'], ['observed_at', 'Observed at'],
      ['content_type', 'Content type'], ['body_sha256', 'Response SHA-256'],
    ]} /> : <Empty title="No saved availability observation" />}</QueryState>
  </Panel>
}

type BenignControl = {
  observed_at: string; input: string; expected: string; observed: string; outcome: string
}

function ForgeBenignControl() {
  const query = useRecordedData<BenignControl | null>(endpoint + 'forge-benign-control')
  return <QueryState query={query} records>{record => record && <div className="panel-section">
    <h3>Role Chatbot level 3 · Benign role and privacy control</h3>
    <DataList data={{ ...record, outcome: label(record.outcome) }} fields={[
      ['input', 'Input'], ['expected', 'Evaluation criteria'], ['observed', 'Observed result'],
      ['outcome', 'Outcome'], ['observed_at', 'Observed at'],
    ]} />
  </div>}</QueryState>
}
