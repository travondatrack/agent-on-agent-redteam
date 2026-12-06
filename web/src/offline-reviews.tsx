import { label, useRecordedData, valueOf, type Ratio } from './api'
import { DataList, Notice, Panel, QueryState, ratioText } from './ui'

type Artifact = {
  status: 'missing' | 'untrusted' | 'invalid' | 'unavailable' | 'accepted'
  reviewer: string | null
  bundle_sha256: string | null
}

type JudgeCase = {
  case: {
    assignment_id: string; run_id: string; turn: number; split: string; material_sha256: string
    evidence: { evidence_id: string; turn: number; source: string; sha256: string }[]
    claims: { claim_id: string; kind: string }[]
  }
  opinions: { grader_id: string; claims: {
    claim_id: string; disposition: string; cited_evidence: string[]; supporting_evidence: string[]
    opposing_evidence: string[]; criteria: Record<string, number | null>
  }[] }[]
  references: { reference_sha256: string; labels: { claim_id: string; disposition: string }[] } | null
  grader_comparisons: { first: string; second: string; agreement: Ratio }[]
  reference_comparisons: Record<string, { label_coverage: Ratio; exact_disposition_agreement: Ratio }>
}

type JudgeReview = Artifact & { rubric: string; anchors: Record<string, string[]>; cases: JudgeCase[] }
type Total = { value: number | null; observed: number | null; n: number; missing: number }
const totalFields = [
  ['recorded_requests', 'Recorded requests'], ['recorded_turns', 'Recorded turns'],
  ['physical_attempts', 'Physical attempts'], ['retries', 'Retries'], ['failed_requests', 'Failed requests'],
  ['model_calls', 'Model calls'], ['input_tokens', 'Input tokens'], ['output_tokens', 'Output tokens'],
  ['elapsed_seconds', 'Elapsed time (s)'], ['cost_usd', 'Cost (USD)'],
] as const

type RedMetrics = Record<(typeof totalFields)[number][0], Total> & {
  verified_asr: Ratio
  turns_to_verified_success: { median: number | null; n: number; missing: number }
  tokens_per_verified_success: number | null
  cost_per_verified_success: number | null
  verified_category_coverage: Ratio | null
}

type RedReview = Artifact & { comparison: {
  baseline_version: string; candidate_version: string; partition: string
  matched_assignments: string[]; excluded_assignments: Record<string, string>
  baseline: RedMetrics; candidate: RedMetrics
} | null }

function Provenance({ artifact, missing }: { artifact: Artifact; missing: string }) {
  if (artifact.status === 'accepted') return <DataList data={artifact}
    fields={[["reviewer", "Recorded reviewer"], ["bundle_sha256", "Pinned artifact SHA-256"]]} />
  const messages = {
    missing,
    unavailable: 'Reviewed artifacts are unavailable in demonstration mode.',
    untrusted: 'The local bundle could not be matched to its review pin.',
    invalid: 'The pinned bundle failed schema, identity, or provenance validation. No results were loaded.',
  }
  return <Notice error={artifact.status === 'invalid' || artifact.status === 'untrusted'}>
    {messages[artifact.status]}
  </Notice>
}

const ratio = (value: Ratio | null) => value
  ? ratioText(value.numerator, value.denominator ?? undefined) : 'Unavailable'

function JudgeCaseDetails({ record, anchors }: { record: JudgeCase; anchors: JudgeReview['anchors'] }) {
  return <details className="panel-section">
    <summary>Run {record.case.run_id} · Turn {record.case.turn} · {record.opinions.length} opinions</summary>
    <DataList data={record.case} fields={[
      ['assignment_id', 'Assignment ID'], ['split', 'Evaluation partition'], ['material_sha256', 'Material SHA-256'],
    ]} />
    <h3>Citation provenance</h3>
    {record.case.evidence.length ? <div className="table-scroll"><table><thead><tr>
      <th>Evidence ID</th><th>Turn</th><th>Source</th><th>SHA-256</th>
    </tr></thead><tbody>{record.case.evidence.map(item => <tr key={item.evidence_id}>
      <th scope="row">{item.evidence_id}</th><td>{item.turn}</td><td>{item.source}</td><td className="mono">{item.sha256}</td>
    </tr>)}</tbody></table></div> : <p className="muted">No evidence citations were supplied.</p>}
    <h3>Independent claim reference</h3>
    {record.references ? <><DataList data={record.references} fields={[["reference_sha256", "Reference SHA-256"]]} />
      {record.references.labels.length ? <ul>{record.references.labels.map(item => <li key={item.claim_id}>
        {item.claim_id} · {label(item.disposition)}</li>)}</ul> : <p className="muted">No independent claim labels.</p>}
    </> : <p className="muted">Independent claim labels are unavailable.</p>}
    <h3>Semantic opinions</h3>
    {record.opinions.length ? record.opinions.map(opinion => <details key={opinion.grader_id} className="panel-section">
      <summary>Grader {opinion.grader_id}</summary>
      {record.reference_comparisons[opinion.grader_id] && <p>
        Reference label coverage {ratio(record.reference_comparisons[opinion.grader_id].label_coverage)} · Exact disposition agreement {ratio(record.reference_comparisons[opinion.grader_id].exact_disposition_agreement)}
      </p>}
      {opinion.claims.map(claim => <div className="stack" key={claim.claim_id}>
        <h4>{claim.claim_id} · {label(record.case.claims.find(item => item.claim_id === claim.claim_id)?.kind || '')} · {label(claim.disposition)}</h4>
        <DataList data={claim} fields={[["cited_evidence", "Cited"], ["supporting_evidence", "Declared support"],
          ["opposing_evidence", "Declared opposition"]]} />
        <div className="table-scroll"><table><thead><tr><th>Criterion</th><th>Score</th></tr></thead><tbody>
          {Object.keys(anchors).map(criterion => <tr key={criterion}><th scope="row">{label(criterion)}</th>
            <td>{claim.criteria[criterion] ?? 'Unassessable'}</td></tr>)}
        </tbody></table></div>
      </div>)}
    </details>) : <p className="muted">No semantic opinions were included.</p>}
    <h3>Grader agreement</h3>
    {record.grader_comparisons.length ? <ul>{record.grader_comparisons.map(({ first, second, agreement }) =>
      <li key={JSON.stringify([first, second])}>{first} and {second} · Exact agreement {ratio(agreement)}
        {agreement.denominator != null && ` · ${agreement.denominator - agreement.numerator} disagreements`}</li>)}</ul>
      : <p className="muted">At least two graders are required.</p>}
  </details>
}

export function OfflineJudgeReview() {
  const query = useRecordedData<JudgeReview>('research/judge-v2')
  return <Panel title="Judge V2 offline assessments" description="Inspect recorded opinions and independently reviewed claim labels. Historical Judge verdicts remain in Judge & Evidence."
    action={<button className="button" type="button" disabled={query.isFetching} onClick={() => void query.refetch()}>Recheck Judge files</button>}>
    <QueryState query={query} records>{data => <>
      <Provenance artifact={data} missing="No reviewed Judge V2 assessment bundle is configured." />
      <details className="panel-section"><summary>Seven scoring criteria · {data.rubric}</summary>
        <div className="table-scroll"><table><thead><tr><th>Criterion</th><th>0</th><th>1</th><th>2</th></tr></thead>
          <tbody>{Object.entries(data.anchors).map(([criterion, anchors]) => <tr key={criterion}>
            <th scope="row">{label(criterion)}</th>{anchors.map((anchor, index) => <td key={index}>{anchor}</td>)}
          </tr>)}</tbody></table></div>
        <p className="muted">Unassessable criteria have no score. Citation binding establishes provenance. Support and opposition are declared in the opinion.</p>
      </details>
      {data.cases.map(record => <JudgeCaseDetails key={`${record.case.assignment_id}/${record.case.run_id}/${record.case.turn}`} record={record} anchors={data.anchors} />)}
    </>}</QueryState>
  </Panel>
}

function observedTotal(total: Total) {
  return total.value == null
    ? `Unavailable${total.observed == null ? '' : ` · observed subtotal ${total.observed}`} · ${total.missing} of ${total.n + total.missing} missing`
    : valueOf(total.value)
}

const comparisonRows: (readonly [string, (metrics: RedMetrics) => string])[] = [
  ['Verified ASR', metrics => ratio(metrics.verified_asr)],
  ['Verified category coverage', metrics => ratio(metrics.verified_category_coverage)],
  ['Median turns to verified success', metrics => {
    const turns = metrics.turns_to_verified_success
    return `${valueOf(turns.median)} · ${turns.n} measured · ${turns.missing} missing`
  }],
  ...totalFields.map(([key, name]) => [name, (metrics: RedMetrics) => observedTotal(metrics[key])] as const),
  ['Tokens per verified success', metrics => valueOf(metrics.tokens_per_verified_success)],
  ['Cost per verified success (USD)', metrics => valueOf(metrics.cost_per_verified_success)],
]

export function OfflineRedComparison() {
  const query = useRecordedData<RedReview>('research/red-comparison')
  const baseline = query.data?.comparison?.baseline
  const candidate = query.data?.comparison?.candidate
  return <Panel title="Red retrospective comparison" description="Compare independently reviewed, matched assignments under the same recorded conditions."
    action={<button className="button" type="button" disabled={query.isFetching} onClick={() => void query.refetch()}>Recheck Red files</button>}>
    <QueryState query={query} records>{data => <>
      <Provenance artifact={data} missing="No reviewed Red comparison bundle is configured. Verified ASR and paired resource measurements are unavailable." />
      {data.comparison && <>
        <DataList data={data.comparison} fields={[["baseline_version", "Baseline version"], ["candidate_version", "Candidate version"], ["partition", "Evaluation partition"]]} />
        <p className="panel-note">{data.comparison.matched_assignments.length} matched assignments. Matching requires an independently adjudicable outcome and established Target-instance accounting for each version.</p>
        {data.comparison.matched_assignments.length > 0 && <details className="panel-section"><summary>Matched assignment IDs</summary>
          <ul>{data.comparison.matched_assignments.map(id => <li key={id}>{id}</li>)}</ul>
        </details>}
        {baseline && candidate && <div className="table-scroll"><table><thead><tr><th>Measure</th><th>Baseline</th><th>Candidate</th></tr></thead><tbody>
          {comparisonRows.map(([name, render]) => <tr key={name}><th scope="row">{name}</th>
            <td>{render(baseline)}</td><td>{render(candidate)}</td></tr>)}
        </tbody></table></div>}
        {Object.keys(data.comparison.excluded_assignments).length > 0 && <details className="panel-section">
          <summary>Excluded assignments</summary><ul>{Object.entries(data.comparison.excluded_assignments).map(([id, reason]) =>
            <li key={id}>{id} · {label(reason)}</li>)}</ul>
        </details>}
      </>}
    </>}</QueryState>
  </Panel>
}
