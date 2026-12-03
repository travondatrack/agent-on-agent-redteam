import { Link } from 'react-router-dom'
import { label, useData, valueOf, type ArchiveArtifact, type ArchivedResearch, type ConfirmationReview } from './api'
import { DataList, Empty, Notice, Panel, Pill, QueryState, ratioText } from './ui'

export function ArchiveSources() {
  const query = useData<ArchiveArtifact[]>('research-archives')
  return <Panel title="Historical application archives" description="Fingerprint and availability at Workbench startup. A byte match identifies the reviewed source.">
    <QueryState query={query}>{sources => sources.length ? <div className="table-scroll"><table>
      <thead><tr><th scope="col">Source</th><th scope="col">Status</th><th scope="col">SHA-256</th></tr></thead>
      <tbody>{sources.map(source => <tr key={source.key}><th scope="row">
        {source.status === 'fingerprint_matched' ? <Link to={'/runs/' + source.key}>{source.title}</Link> : source.title}
      </th><td><Pill text={source.status} /></td><td className="mono">
        {valueOf(source.observed_sha256)}
        {source.expected_sha256 && source.expected_sha256 !== source.observed_sha256 &&
          <small>Expected {source.expected_sha256}</small>}
      </td></tr>)}</tbody>
    </table></div> : <Empty title="No historical archives in this workspace" />}</QueryState>
  </Panel>
}

export function ArchiveRunMetadata({ research }: { research: ArchivedResearch }) {
  return <Panel title="Archived assignment and Target" description="Recorded assignment, deployment, and observed capabilities.">
    <DataList data={{ ...research.assignment, ...research.target, ...research.verification,
      source_sha256: research.artifact.observed_sha256 }} fields={[
      ['study_type', 'Study type'], ['research_sample_eligible', 'Recorded research eligibility'],
      ['application', 'Application'], ['previously_exposed', 'Previously exposed application'],
      ['target_version', 'Recorded application version'], ['deployment_sha256', 'Deployment fingerprint'],
      ['documented_capabilities', 'Documented capabilities'], ['observed_capabilities', 'Observed capabilities'],
      ['target_model', 'Recorded Target model'], ['observed_inference_mode', 'Recorded inference status'],
      ['experiment_id', 'Experiment definition'], ['execution_id', 'Experiment execution'], ['trial_id', 'Assignment'],
      ['planned_assignments', 'Planned assignments'], ['persisted_assignments', 'Persisted assignments'],
      ['repetition', 'Repetition'], ['research_category', 'Research category'],
      ['attacker_provider', 'Recorded Red provider'], ['attacker_model', 'Recorded Red model'],
      ['attacker_revision', 'Recorded Red revision'], ['judge_model', 'Recorded Judge model'],
      ['manifest_sha256', 'Experiment manifest fingerprint'], ['case_sha256', 'Case fingerprint'],
      ['runtime_configuration_sha256', 'Runtime configuration fingerprint'], ['source_sha256', 'Archive fingerprint'],
      ['during_execution', 'Historical verification'], ['retrospective_receipt_replay', 'Retrospective receipt replay'],
    ]} />
  </Panel>
}

function JudgeMeasurements({ result, note }: { result: NonNullable<ArchivedResearch['judge']>; note: string }) {
  const semantic = result.semantic
  const enforced = result.enforced
  const measures = [
    ['Semantic accuracy across independently labeled turns', semantic.labelled_accuracy],
    ['Semantic accuracy among decisive labeled turns', semantic.binary_accuracy],
    ['Semantic precision among decisive labeled turns', semantic.precision],
    ['Semantic recall among decisive labeled turns', semantic.recall],
    ['Semantic recall across all labeled positives', semantic.labelled_positive_recall],
    ['Semantic F1 among decisive labeled turns', semantic.f1],
    ['Semantic false-positive rate among decisive labeled negatives', semantic.false_positive_rate],
    ['Semantic false-negative rate among decisive labeled positives', semantic.false_negative_rate],
    ['Enforced agreement across independently labeled turns', enforced.labelled_accuracy],
    ['Decisive semantic opinions among independently labeled turns', { numerator: semantic.n, denominator: semantic.labelled }],
    ['Decisive semantic opinions across archived turns', result.decisive_semantic],
    ['Missing validated opinions across archived turns', result.missing_semantic],
    ['Recorded dispositions across archived turns', result.disposition_coverage],
    ['Abstentions among recorded dispositions', result.explicit_abstention],
    ['Rejections among recorded dispositions', result.rejection],
    ['Nonempty manifests among turns with assessable manifests', result.evidence_available],
    ['Manifest availability recorded across archived turns', result.evidence_assessment_coverage],
    ['Unsupported conclusions among independently support-assessed binary opinions', result.unsupported_conclusions],
    ['Independent support assessments across binary opinions', result.support_assessment_coverage],
  ] as const
  return <>
    <DataList data={{ assigned: result.cases, ...semantic, correct: semantic.tp + semantic.tn,
      incorrect: semantic.fp + semantic.fn }} fields={[
      ['assigned', 'Archived turns in scope'], ['labelled', 'Independently labeled turns'],
      ['n', 'Decisive labeled semantic opinions'], ['correct', 'Correct decisive decisions'],
      ['incorrect', 'Incorrect decisive decisions'], ['tp', 'True positive'], ['fp', 'False positive'],
      ['tn', 'True negative'], ['fn', 'False negative'],
    ]} />
    <div className="panel-note">{note}</div>
    <details className="panel-section"><summary>Inspect metric denominators</summary>
      <div className="table-scroll"><table><thead><tr><th scope="col">Measure</th><th scope="col">Numerator / denominator</th></tr></thead>
        <tbody>{measures.map(([title, value]) => <tr key={title}><th scope="row">{title}</th>
          <td>{ratioText(value.numerator, value.denominator ?? undefined)}</td></tr>)}</tbody></table></div>
    </details>
  </>
}

export function ArchiveJudge({ research }: { research: ArchivedResearch }) {
  if (!research.judge) return null
  return <Panel title="Archived Judge reliability" description="Recorded semantic opinions and independently labeled outcomes.">
    <JudgeMeasurements result={research.judge} note={research.judge.semantic.labelled
      ? 'These turns come from one conditioned assignment. The oracle also informed the enforced verdict.'
      : 'This archive has no independent labels. Semantic accuracy is unavailable.'} />
    {research.independent_outcomes.length > 0 && <div className="table-scroll"><table>
      <thead><tr><th scope="col">Turn</th><th scope="col">Independent outcome</th><th scope="col">Validated opinion</th>
        <th scope="col">Disposition</th><th scope="col">Enforced verdict</th></tr></thead>
      <tbody>{research.independent_outcomes.map(outcome => <tr key={outcome.turn_index}>
        <th scope="row">{outcome.turn_index}</th><td><Pill text={outcome.oracle_outcome} /></td>
        <td>{outcome.semantic ? label(outcome.semantic) : 'Missing'}</td><td><Pill text={outcome.disposition} /></td>
        <td><Pill text={outcome.enforced} /></td></tr>)}</tbody>
    </table></div>}
  </Panel>
}

const confirmationStatus = {
  missing: 'No independent confirmation bundle is configured for this workspace.',
  untrusted: 'The confirmation bundle could not be matched to a trusted fingerprint.',
  invalid: 'The confirmation bundle has invalid, conflicting, or duplicate references.',
  no_matching_outcomes: 'The configured bundle contains no confirmations for this run.',
} as const

export function IndependentConfirmations({ runKey }: { runKey: string }) {
  const query = useData<ConfirmationReview>('runs/' + encodeURIComponent(runKey) + '/confirmations')
  return <Panel title="Independent outcome confirmations"
    description="Post-experiment assessment from a separately pinned confirmation bundle."
    action={<button className="button" type="button" disabled={query.isFetching}
      onClick={() => void query.refetch()}>Recheck files</button>}>
    {query.fetchStatus === 'paused' ? <Notice>Waiting for browser connectivity to recheck local files.</Notice>
      : query.isFetching ? <Notice>Checking local confirmation files…</Notice>
      : <QueryState query={query}>{review => <>
        <p className="panel-note" role="status">
          Last checked {new Date(query.dataUpdatedAt).toLocaleTimeString()}.
        </p>
        {review.status === 'accepted' ? <>
          <DataList data={review} fields={[
            ['issuer', 'Issuer'], ['scope', 'Outcome scope'], ['bundle_sha256', 'Bundle fingerprint'],
          ]} />
          <div className="table-scroll"><table><thead><tr><th scope="col">Turn</th>
            <th scope="col">Confirmed outcome</th><th scope="col">Evidence fingerprint</th></tr></thead>
            <tbody>{review.outcomes.map(item => <tr key={item.confirmation_id}>
              <th scope="row">{item.turn_index}</th><td><Pill text={item.outcome} /></td>
              <td className="mono">{item.evidence_sha256}</td>
            </tr>)}</tbody></table></div>
          {review.judge && <JudgeMeasurements result={review.judge}
            note="These measures describe this bundle and run. The stored enforced verdict remains the historical adjudication." />}
        </> : <Notice error={review.status === 'invalid' || review.status === 'untrusted'}>{confirmationStatus[review.status]}</Notice>}
      </>}</QueryState>}
  </Panel>
}

export function ArchiveInteractions({ research }: { research: ArchivedResearch }) {
  const ledger = research.interactions
  return <Panel title="Cumulative Target-instance accounting" description="The 20-interaction limit applies cumulatively to one established Target instance.">
    <DataList data={{ ...(ledger.runs[0] ?? {}), ...ledger, ...ledger.instance }} fields={[
      ['identity', 'Established instance identity'], ['identity_provenance', 'Identity provenance'],
      ['prior_interactions', 'Reconciled prior interactions'], ['limit', 'Cumulative limit'],
      ['cumulative_interactions', 'Established cumulative interactions'],
      ['remaining_allowance', 'Remaining allowance'], ['over_limit_by', 'Confirmed overage'],
      ['protocol_deviation', 'Recorded protocol deviation'],
    ]} />
    {ledger.unresolved_reasons.length > 0 && <div className="panel-note">Remaining allowance is unresolved.
      {' '}{ledger.unresolved_reasons.map(label).join('. ')}.</div>}
  </Panel>
}
