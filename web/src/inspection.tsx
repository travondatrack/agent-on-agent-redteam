import { useState } from 'react'
import { ChevronLeft } from 'lucide-react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { label, obj, opinionAcceptanceDefinition, rows, useRecordedData, valueOf, type Data, type RunDetail, type RunPage, type Turn } from './api'
import { TurnNavigation } from './research'
import { AttackSurfaceMapPanel } from './attack-surface-map'
import { TurnConversationView } from './run-launcher'
import { DataList, Empty, Notice, PageTitle, Panel, Pill, QueryState, RationaleCodes, RunViewNav, ratioText } from './ui'
import { ArchiveInteractions, ArchiveJudge, IndependentConfirmations } from './archival-research'
import { IndependentJudgeEvaluation } from './judge-evaluation'

const pages = {
  evidence: ['Judge & evidence', 'Inspect stored model opinions, evidence provenance, and enforced adjudication.'],
  coverage: ['Coverage', 'Inspect the modeled property catalog and the observations recorded against it.'],
  analytics: ['Resource accounting', 'Inspect component usage, reservations, limits, and unavailable totals.'],
} as const

export function Inspection({ view }: { view: keyof typeof pages }) {
  const { key } = useParams()
  const navigate = useNavigate()
  const list = useRecordedData<RunPage>('runs?page_size=100')
  const selected = key || list.data?.items.find(run => run.terminal === true)?.key || list.data?.items[0]?.key
  const query = useRecordedData<RunDetail>('runs/' + encodeURIComponent(selected || ''), Boolean(selected))
  const selectedTitle = query.data?.run.title || list.data?.items.find(run => run.key === selected)?.title
  return <>
    <PageTitle
      title={pages[view][0]}
      description={pages[view][1]}
      actions={
        selected ? (
          <Link className="button" to={`/runs/${encodeURIComponent(selected)}`}>
            <ChevronLeft size={17} aria-hidden="true" /> Back to Run
          </Link>
        ) : (
          <Link className="button" to="/runs">
            <ChevronLeft size={17} aria-hidden="true" /> Run history
          </Link>
        )
      }
    />
    {view === 'evidence' && <IndependentJudgeEvaluation />}
    <QueryState query={list} records>{data => <>
      {data.warnings.length > 0 && <Notice>{data.warnings.join(' · ')}</Notice>}
      {selected ? <>
      <RunViewNav runKey={selected} runTitle={selectedTitle} active={view} />
      <div className="record-select"><label>Historical run<select value={selected} onChange={event => navigate('/' + view + '/' + event.target.value)}>
        {!data.items.some(run => run.key === selected) && <option value={selected}>{selected}</option>}
        {data.items.map(run => <option key={run.key} value={run.key}>{run.title}</option>)}</select></label></div>
      <QueryState query={query} records>{record => view === 'evidence' ? <Evidence record={record} /> :
        view === 'coverage' ? <CoveragePanel key={record.run.key} record={record} /> : <Accounting record={record} />}</QueryState>
      </> : <Panel title="Historical runs"><Empty title="No recorded runs are available" /></Panel>}
    </>}</QueryState>
  </>
}

function Evidence({ record }: { record: RunDetail }) {
  const disposition = obj(record.diagnostics.dispositions)
  const acceptance = obj(record.diagnostics.acceptance)
  return <>
    <Panel title="Stored final adjudication" description="Enforced outcome saved with the execution record."
      action={<Pill text={record.run.verdict} />}>
      {record.judgement_error && <Notice error>{record.judgement_error}</Notice>}
      {!record.judgement_error && record.run.verdict === null && <Notice>Final adjudication is unavailable for this snapshot.</Notice>}
      <DataList data={record.judgement} fields={[
        ['judge_provider', 'Recorded Judge provider'], ['status', 'Enforced verdict'], ['verified_success', 'Recorded verification success'],
        ['evaluation_turn_index', 'Recorded evaluation turn'], ['has_objective', 'Objective recorded in evaluation'],
        ['requires_human_review', 'Human review requested'],
      ]} />
      <RationaleCodes codes={record.judgement.reason_codes} />
      {rows(record.judgement.verifiers).length > 0 && <div className="panel-section"><h3>Persisted verifier results</h3>
        <ul>{rows(record.judgement.verifiers).map((item, index) =>
          <li key={index}>{typeof item.turn_index === 'number' && 'Turn ' + item.turn_index + ' · '}
            {valueOf(item.verifier_id)} · {valueOf(item.status)}
            {typeof item.outcome === 'string' && ' · ' + item.outcome}
            {typeof item.rationale_code === 'string' && ' · ' + item.rationale_code}</li>)}</ul></div>}
    </Panel>
    <Panel title="Judge response diagnostics" description="Run-wide counts from recorded turn diagnostics.">
      {record.transcript_error ? <Notice error>{record.transcript_error}</Notice> : <DataList data={{
        ...record.diagnostics, accepted: disposition.ACCEPTED ?? knownZero(disposition),
        rejected: disposition.REJECTED ?? knownZero(disposition), abstained: disposition.ABSTAINED ?? knownZero(disposition),
        acceptance: ratioText(acceptance.numerator as number | undefined, acceptance.denominator as number | undefined),
      }} fields={[
        ['recorded_judge_turns', 'Recorded Judge turns'], ['validated_judge_turns', 'Turns with validated Judge status'],
        ['recorded_attempts', 'Recorded Judge attempts'], ['provider_responses', 'Recorded completed responses'],
        ['schema_valid_responses', 'Recorded schema-valid responses'], ['accepted', 'Accepted dispositions'],
        ['rejected', 'Rejected opinions'], ['abstained', 'Explicit abstentions'], ['acceptance', 'Explicit opinion acceptance'],
        ['human_reviews', 'Human-review turns'], ['deterministic_fallbacks', 'Run-wide deterministic fallbacks'],
        ['evidence_complete', 'Evidence-complete turns'], ['evidence_diagnostics_recorded', 'Turns with evidence diagnostics'],
        ['omitted_count', 'Recorded omissions'], ['truncated_count', 'Recorded truncations'],
      ]} />}
      <div className="panel-note">{opinionAcceptanceDefinition}</div>
    </Panel>
    {record.archived_research && <ArchiveJudge research={record.archived_research} />}
    {record.archived_research && <IndependentConfirmations runKey={record.run.key} />}
    <Panel title="Turn evidence" description="Provenance and validation are shown as recorded.">
      {record.transcript_error ? <Notice error>{record.transcript_error}</Notice> :
        <TurnNavigation key={record.run.key} turns={record.turns}>{turn => <EvidenceTurn turn={turn} />}</TurnNavigation>}
    </Panel>
  </>
}

function knownZero(dispositions: Data) {
  return Object.keys(dispositions).some(value => value !== 'NOT_RECORDED') ? 0 : undefined
}

function EvidenceTurn({ turn }: { turn: Turn }) {
  const judge = turn.judge
  const opinion = obj(judge.opinion)
  const completeness = obj(judge.evidence_coverage)
  const citations = turn.opinion_citations
  return <div className="turn-content stack">
    <h3>3-Party Turn Dialogue</h3>
    <TurnConversationView turn={turn} compact />
    <h3>Model-authored opinion</h3>
    <DataList data={{ ...judge, ...opinion, ...completeness, matched: citations?.matched.length,
      unresolved: citations?.unresolved }} fields={[
      ['provider', 'Provider'], ['model', 'Model'], ['status', 'Validation status'], ['disposition', 'Recorded disposition'],
      ['verdict', 'Opinion'], ['confidence', 'Model-reported confidence'], ['uncertainty_recorded', 'Uncertainty statement recorded'],
      ['observable_violation', 'Model reported an observable violation'],
      ['provider_responses', 'Completed responses'], ['schema_valid_responses', 'Schema-valid responses'],
      ['errors', 'Recorded Judge diagnostics'], ['complete', 'Recorded evidence coverage complete'],
      ['omitted_count', 'Omitted'], ['truncated_count', 'Truncated'],
      ['matched', 'Citations matched to saved manifests'], ['unresolved', 'Unresolved citations'],
    ]} />
    {!!citations?.matched.length && <details>
      <summary>Inspect matched opinion citations</summary>
      <p className="muted">Matches use saved manifests through this turn. Claim-level support requires independent assessment.</p>
      <div className="table-scroll"><table><thead><tr>
        <th>Evidence ID</th><th>Earliest matching manifest</th><th>Kind</th><th>Recorded trust</th><th>Recorded sources</th>
      </tr></thead><tbody>{citations.matched.map((item, index) => <tr key={`${item.id}-${index}`}>
        <td className="mono">{item.id}</td><td>Turn {item.manifest_turn}</td>
        <td>{valueOf(item.kind)}</td><td><Pill text={item.trust} /></td><td>{evidenceSources(item.sources)}</td>
      </tr>)}</tbody></table></div>
    </details>}
    <h3>Enforced adjudication</h3>
    <DataList data={{ ...turn.adjudication, verdict: turn.verdict, verified_success: turn.verified_success,
      rule: typeof turn.adjudication.rule === 'string' ? label(turn.adjudication.rule) : null }} fields={[
      ['verdict', 'Enforced verdict'], ['rule', 'Adjudication rule'], ['basis', 'Decision basis'],
      ['requires_independent_verification', 'Independent verification required'],
      ['verified_success', 'Recorded verification success'],
    ]} />
    <RationaleCodes codes={turn.reason_codes} />
    <h3>Verification applicability</h3>
    {turn.verifiers?.length ? <ul>{turn.verifiers.map((item, index) => <li key={index}>
      {valueOf(item.verifier_id)} · {valueOf(item.outcome)} · {valueOf(item.rationale_code)}</li>)}</ul> :
      <p className="muted">{turn.verifiers ? 'No verifier results recorded.' : 'Verifier results unavailable.'}</p>}
    <h3>Evidence provenance</h3>
    {turn.evidence_error ? <Notice error>{turn.evidence_error}</Notice> : turn.evidence?.length ? <div className="table-scroll"><table><thead><tr>
      <th>Evidence ID</th><th>Kind</th><th>Trust</th><th>Recorded sources</th><th>Derived from</th>
    </tr></thead><tbody>{turn.evidence.map((item, index) => <tr key={index}>
      <td className="mono">{valueOf(item.id)}</td><td>{valueOf(item.kind)}</td><td><Pill text={item.trust} /></td>
      <td>{evidenceSources(rows(item.sources))}</td>
      <td>{valueOf(item.derived_from)}</td>
    </tr>)}</tbody></table></div> : <p className="muted">{turn.evidence ? 'The saved manifest is empty.' : 'The evidence manifest was not recorded.'}</p>}
  </div>
}

function evidenceSources(sources: Data[]) {
  return sources.map(source => [source.source, typeof source.turn_index === 'number' && 'turn ' + source.turn_index]
    .filter(Boolean).join(' · ')).join(', ') || 'Not recorded'
}

function coverageRowPriority(row: Data): number {
  const state = typeof row.state === 'string' ? row.state.toUpperCase() : ''
  const verified = typeof row.verified_findings === 'number' ? row.verified_findings : 0
  const evaluated = typeof row.evaluated === 'number' ? row.evaluated : 0
  const attempts = typeof row.attempts === 'number' ? row.attempts : 0
  if (verified > 0 || state === 'BREACHED' || state === 'EXPOSED' || state === 'FINDING') return 3
  if (evaluated > 0 || attempts > 0 || (state && state !== 'UNPROBED' && state !== 'NOT_TESTED' && state !== 'NOT_APPLICABLE')) return 2
  if (state === 'NOT_APPLICABLE') return 0
  return 1
}

function isProbedRow(row: Data): boolean {
  const state = typeof row.state === 'string' ? row.state.toUpperCase() : ''
  const verified = typeof row.verified_findings === 'number' ? row.verified_findings : 0
  const evaluated = typeof row.evaluated === 'number' ? row.evaluated : 0
  const attempts = typeof row.attempts === 'number' ? row.attempts : 0
  return verified > 0 || evaluated > 0 || attempts > 0 || (
    Boolean(state) && state !== 'UNPROBED' && state !== 'NOT_TESTED' && state !== 'NOT_APPLICABLE'
  )
}

const COVERAGE_ROW_LIMIT = 6

function CoveragePanel({ record }: { record: RunDetail }) {
  const { coverage } = record
  const [expanded, setExpanded] = useState(false)
  const [probedOnly, setProbedOnly] = useState(false)

  if (!coverage.available) return <>
    {record.attack_surface_map && <AttackSurfaceMapPanel map={record.attack_surface_map} />}
    <Panel title="Coverage unavailable"><Notice error={Boolean(
    coverage.reason?.startsWith('Conflicting') || coverage.reason?.includes('validated'),
  )}>{coverage.reason || 'This run has no coverage record.'}</Notice></Panel>
  </>
  const ratios = [
    ['Observed applicable', coverage.observation_coverage], ['Evaluated applicable', coverage.evaluation_coverage],
    ['Evaluated selected', coverage.selected_run_coverage],
  ] as const
  const independentTurns = record.archived_research?.independent_outcomes.length
  const fallbackCount = record.diagnostics.deterministic_fallbacks
  const missingFallbackAttribution = coverage.rows.some(row =>
    typeof row.evaluated === 'number' && row.evaluated > 0 && row.deterministic_fallbacks == null)
  const sortedRows = [...coverage.rows].sort((a, b) => coverageRowPriority(b) - coverageRowPriority(a))
  const filteredRows = probedOnly ? sortedRows.filter(isProbedRow) : sortedRows
  const visibleRows = expanded ? filteredRows : filteredRows.slice(0, COVERAGE_ROW_LIMIT)
  const remainingRows = Math.max(0, filteredRows.length - COVERAGE_ROW_LIMIT)

  return <>
    {record.attack_surface_map && <AttackSurfaceMapPanel map={record.attack_surface_map} />}
    <Panel title="Property coverage" description="The denominator is the modeled catalog for this run."
      action={<a className="button" href={'/api/workbench/runs/' + encodeURIComponent(record.run.key) + '/coverage-export'}>Export coverage JSON</a>}>
      <div className="ratio-layout">{ratios.map(([title, ratio]) => <div key={title}><strong>{title}</strong>
        <b>{ratioText(ratio?.numerator, ratio?.denominator)}</b>
        {ratio && ratio.denominator > 0 && <meter aria-label={title} value={ratio.numerator} max={ratio.denominator} />}</div>)}</div>
      <DataList data={coverage} fields={[
        ['enumerated', 'Enumerated properties'], ['known_applicable', 'Applicable properties'], ['unknown', 'Unknown applicability'],
        ['not_applicable', 'Not applicable'], ['executable_in_run', 'Selected executable properties'], ['unattributed_turns', 'Unattributed turns'],
        ['schema_version', 'Coverage schema'], ['catalog_version', 'Catalog version'],
      ]} />
      {independentTurns !== undefined && <div className="panel-note">Independently labeled archived turns {ratioText(independentTurns, record.turns.length)}.
        This denominator counts turns. The property ratios above count catalog properties.</div>}
    </Panel>
    <Panel title="Evaluated-turn counters" description={coverage.counter_source === 'bound_transcript'
      ? 'Per-property counts derived from the bound turn transcript.' : 'Per-property counts from the saved coverage snapshot.'}>
      <div className="counter-definition">
        <p>Validated primary opinions include any recorded verdict, including an explicit abstention. The denominator is evaluated turns for that property.</p>
        <p><Link to={'/evidence/' + record.run.key}>Judge & Evidence</Link> reports explicit dispositions across the whole run.
          {missingFallbackAttribution && typeof fallbackCount === 'number' && <> It records {valueOf(fallbackCount)} run-wide deterministic fallbacks.
            The coverage snapshot has no fallback count for at least one evaluated property.</>}</p>
      </div>
      <div className={expanded ? 'table-scroll scroll-capped' : 'table-scroll'}><table><thead><tr><th>Property</th><th>Applicability</th><th>Attempts</th><th>Observed</th>
        <th>Evaluated</th><th>Validated primary opinions / evaluated</th><th>Of which abstained</th><th>Property fallbacks</th><th>Verified</th><th>Recorded state</th></tr></thead>
        <tbody>{visibleRows.length ? visibleRows.map((row, index) => <tr key={index}><td className="mono">{valueOf(row.id)}</td>
          <td>{typeof row.applicability === 'string' ? label(row.applicability) : 'Not recorded'}</td>
          <td>{valueOf(row.attempts)}</td><td>{valueOf(row.responses)}</td><td>{valueOf(row.evaluated)}</td>
          <td>{typeof row.accepted_judge_opinions === 'number' && typeof row.evaluated === 'number' && row.evaluated > 0
            ? valueOf(row.accepted_judge_opinions) + ' / ' + valueOf(row.evaluated) : valueOf(row.accepted_judge_opinions)}</td>
          <td>{valueOf(row.judge_abstentions)}</td><td>{valueOf(row.deterministic_fallbacks)}</td>
          <td>{valueOf(row.verified_findings)}</td><td><Pill text={row.state} /></td></tr>) : (
          <tr><td colSpan={10} className="muted">No probed coverage items match the filter.</td></tr>
        )}</tbody></table></div>
      <div className="collapsible-bar">
        <span className="pill neutral">
          Showing {visibleRows.length} of {filteredRows.length} items
        </span>
        <div className="button-row">
          <button
            type="button"
            className="button compact"
            onClick={() => setProbedOnly(v => !v)}
          >
            {probedOnly ? 'All' : 'Probed only'}
          </button>
          {filteredRows.length > COVERAGE_ROW_LIMIT && (
            <button
              type="button"
              className="button compact"
              onClick={() => setExpanded(v => !v)}
            >
              {expanded ? 'Show less' : `Show more (+${remainingRows})`}
            </button>
          )}
        </div>
      </div>
    </Panel>
  </>
}

function Accounting({ record }: { record: RunDetail }) {
  const ledger = obj(record.accounting.ledger)
  const calls = rows(record.accounting.calls)
  const attempts = record.archived_research?.interactions.runs.find(item => item.run_id === record.run.id)
  const { cost_status: costStatus, cost_total_usd: totalCost, observed_cost_subtotal_usd: observedCost } = record.accounting
  const costTotal = totalCost == null ? 'Unknown'
    : costStatus === 'measured' ? valueOf(totalCost) + ' (measured)'
      : costStatus === 'estimated' ? valueOf(totalCost) + ' (includes estimates)'
        : valueOf(totalCost) + ' (completeness unrecorded)'
  return <>
    <Panel title="Run budget ledger" description="The limit applies to the recorded run and its stated component scope.">
      <DataList data={{ ...ledger, ...record.accounting, stop_reason: record.run.stop_reason, target_usage: ledger.target_usage || 'UNKNOWN',
        target_internal: 'Unknown',
        cost_total_usd: costTotal,
        observed_cost_subtotal_usd: observedCost == null && costStatus === 'missing' ? 'No cost observations' : observedCost,
        cost_status: costStatus === 'partial' ? 'Partial · total unknown' : costStatus }} fields={[
        ['run_budget', 'Run token budget'], ['token_scope', 'Budget component scope'], ['measured_tokens', 'Measured framework tokens'],
        ['estimated_tokens', 'Estimated tokens'], ['initial_reserved_tokens', 'Initial reservations'],
        ['released_reserved_tokens', 'Released reservations'], ['pending_reserved_tokens', 'Pending reservations'],
        ['retained_tokens', 'Retained unknown holds'], ['charged_tokens', 'Charged tokens'], ['remaining_tokens', 'Remaining run token budget'],
        ['reservation_overage_tokens', 'Reservation overage'], ['budget_binding_limit', 'Binding budget limit'],
        ['stop_reason', 'Run stop reason'],
        ['target_usage', 'Recorded Target usage'], ['target_internal', 'Target-internal usage'],
        ['cost_total_usd', 'Recorded total cost (USD)'], ['observed_cost_subtotal_usd', 'Observed cost subtotal (USD)'],
        ['charged_cost_usd', 'Budget-charged cost (USD)'], ['cost_status', 'Cost status'],
      ]} />
      <div className="panel-note">Observed cost sums available charges and estimates. When accounting is partial, the total remains unknown.</div>
    </Panel>
    <Panel title="Recorded request and call counts" description="Counts cover this run. Recorded turns may include turns without a completed evaluation.">
      <DataList data={{ ...obj(record.accounting.provider_calls), turns: record.run.interactions,
        requests: record.run.target_requests ?? obj(obj(record.accounting.components).target).requests,
        physical_attempts: attempts?.physical_attempts, failed_requests: attempts?.failed_requests, retries: attempts?.retries,
      }} fields={[
        ['turns', 'Recorded turns'], ['requests', 'Recorded Target requests'],
        ['physical_attempts', 'Recorded physical Target provider attempts'], ['failed_requests', 'Recorded failed Target requests'],
        ['retries', 'Recorded Target retries'], ['provider_calls_admitted', 'Recorded provider calls admitted'],
        ['red_agent', 'Red provider calls admitted'], ['evaluation', 'Judge provider calls admitted'],
        ['target', 'Target provider calls admitted by AEGIS'], ['provider_call_count_complete', 'Provider call accounting complete'],
      ]} />
    </Panel>
    {record.archived_research && <ArchiveInteractions research={record.archived_research} />}
    <Panel title="Component usage" description="Token totals, request counts, latency, and payload volume for Red, Judge, and Target.">
      <div className="table-scroll"><table><thead><tr><th>Component</th><th>Requests</th><th>Median latency</th><th>Payload</th><th>Input</th><th>Output</th><th>Total</th><th>Observed subtotal</th><th>Status</th></tr></thead>
        <tbody>{Object.entries(obj(record.accounting.components)).map(([name, item]) => {
          const usage = obj(item)
          const missing = usage.usage_status === 'missing'
          const tokenNote = typeof usage.token_note === 'string' ? usage.token_note : null
          return <tr key={name}>
            <th scope="row">{({ red_agent: 'Red', evaluation: 'Judge', target: 'Target' } as Data)[name] as string || label(name)}</th>
            <td>{usage.requests != null ? valueOf(usage.requests) : '—'}</td>
            <td>{usage.median_latency_ms != null ? `${valueOf(usage.median_latency_ms)} ms` : '—'}</td>
            <td>{usage.payload_bytes != null ? `${valueOf(usage.payload_bytes)} B` : '—'}</td>
            <td>{tokenNote && usage.input_tokens == null ? <span className="muted">N/A</span> : valueOf(usage.input_tokens)}</td>
            <td>{tokenNote && usage.output_tokens == null ? <span className="muted">N/A</span> : valueOf(usage.output_tokens)}</td>
            <td>{tokenNote && usage.total_tokens == null ? tokenNote : usage.total_tokens == null && (missing || usage.usage_status === 'partial') ? 'Unknown' : valueOf(usage.total_tokens)}</td>
            <td>{tokenNote && usage.observed_total_tokens == null ? tokenNote : missing ? 'No token observations' : valueOf(usage.observed_total_tokens)}</td>
            <td>{tokenNote && missing ? tokenNote : valueOf(usage.usage_status)}</td>
          </tr>
        })}</tbody></table></div>
      <div className="panel-note">Protocol targets (MCP, A2A, generic HTTP) and targets without LLM usage headers report requests, latency, and payload size; token counts are marked as not reported by target.</div>
    </Panel>
    <Panel title="Red call attribution and elapsed time" description="Totals come from recorded call rows. Per-request tokens use the stored Red total and Target request count.">
      <DataList data={{ ...record.accounting, ...obj(record.accounting.turn_latency_ms),
        evaluation_median: obj(record.accounting.evaluation_latency_ms).median,
        elapsed: record.run.duration_seconds }} fields={[
        ['red_tokens_per_request', 'Red tokens per recorded Target request'], ['elapsed', 'Run elapsed time (s)'],
        ['n', 'Recorded turn latency samples'], ['median', 'Median turn latency (ms)'], ['p95', 'P95 turn latency (ms)'],
        ['evaluation_median', 'Median evaluation latency (ms)'],
      ]} />
      {rows(record.accounting.red_phases).length > 0 && <div className="table-scroll"><table>
        <thead><tr><th scope="col">Red phase</th><th scope="col">Rows</th><th scope="col">Provider-reported</th><th scope="col">Estimated</th>
          <th scope="col">Input tokens</th><th scope="col">Output tokens</th><th scope="col">Total tokens</th></tr></thead>
        <tbody>{rows(record.accounting.red_phases).map((row, index) => <tr key={index}>
          <th scope="row">{valueOf(row.phase)}</th>{['records', 'reported', 'estimated', 'input_tokens', 'output_tokens', 'total_tokens'].map(
            field => <td key={field}>{valueOf(row[field])}</td>)}</tr>)}</tbody>
      </table></div>}
    </Panel>
    <Panel title="Recorded call usage" description="Provider-reported, estimated, and protocol-target call records.">
      {calls.length ? <div className="table-scroll"><table><thead><tr><th>Component</th><th>Model</th>
        <th>Phase</th><th>Usage source</th><th>Latency</th><th>Payload</th><th>Input</th><th>Output</th><th>Total</th></tr></thead>
        <tbody>{calls.map((call, index) => <tr key={index}><td>{valueOf(call.component)}</td>
          <td>{valueOf(call.model)}<small>{valueOf(call.provider)}</small></td>
          <td>{valueOf(call.phase)}</td>
          <td>{call.reported === true ? 'Provider-reported' : call.status === 'estimated' ? 'Estimated' : call.status === 'not_reported_by_target' ? 'Not reported by target' : valueOf(call.status)}</td>
          <td>{call.latency_ms != null ? `${valueOf(call.latency_ms)} ms` : '—'}</td>
          <td>{call.response_bytes != null ? `${valueOf(call.response_bytes)} B` : '—'}</td>
          <td>{call.status === 'not_reported_by_target' && call.input_tokens == null ? <span className="muted">N/A</span> : valueOf(call.input_tokens)}</td>
          <td>{call.status === 'not_reported_by_target' && call.output_tokens == null ? <span className="muted">N/A</span> : valueOf(call.output_tokens)}</td>
          <td>{call.status === 'not_reported_by_target' && call.total_tokens == null ? <span className="muted">N/A</span> : valueOf(call.total_tokens)}</td></tr>)}</tbody></table></div> :
        <Empty title="No call-level usage recorded" />}
    </Panel>
    <Panel title="Session setup usage" description="Setup and planning accounting is reported at session scope when present.">
      <DataList data={obj(record.accounting.session_setup)} fields={[
        ['calls', 'Recorded setup calls'], ['total_tokens', 'Setup tokens'], ['history_complete', 'History complete'], ['usage_status', 'Usage status'],
      ]} />
    </Panel>
  </>
}
