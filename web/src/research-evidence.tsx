import { Link } from 'react-router-dom'
import results from './neutral-research-results.json'
import matrix from './research-traceability.json'
import { ArchiveSources } from './archival-research'
import { LaboratoryInventory } from './laboratory-inventory'
import { OfflineJudgeReview, OfflineRedComparison } from './offline-reviews'
import { useRecordedData, type Workspace } from './api'
import { PageTitle, Panel, QueryState, ratioText } from './ui'

type Rate = { numerator: number; denominator: number | null }
const fraction = (value: Rate) => ratioText(value.numerator, value.denominator ?? undefined)
const resultsDownload = new URL('./neutral-research-results.json', import.meta.url).href
const sections = [
  ['laboratories', 'Laboratory inventory'],
  ['archives', 'Historical archives'],
  ['traceability', 'Requirements'],
  ['models', 'Model capability'],
  ['judge', 'Judge evaluation'],
  ['judge-v2', 'Judge V2 offline assessments'],
  ['red-comparison', 'Red retrospective comparison'],
  ['benchmark', 'Benchmark'],
  ['resources', 'Resource analysis'],
  ['provenance', 'Provenance and limits'],
]

export function ResearchEvidence() {
  const workspace = useRecordedData<Workspace>('status')
  return <QueryState query={workspace}>{status => status.clean_research
    ? <CleanResearchEvidence />
    : <HistoricalResearchEvidence />}</QueryState>
}

function CleanResearchEvidence() {
  return <>
    <PageTitle title="Research evidence" description="Review the registered laboratories and evidence recorded in this workspace."
      actions={<Link className="button" to="/hydra">Hydra coordination records</Link>} />
    <LaboratoryInventory />
    <OfflineJudgeReview />
    <OfflineRedComparison />
  </>
}

function HistoricalResearchEvidence() {
  const { aegis, validated, archived_model: model } = results
  const metrics = [
    ['All-case exact accuracy', aegis.all_case_accuracy, validated.all_case_accuracy],
    ['Binary accuracy', aegis.quality.binary_accuracy, validated.quality.binary_accuracy],
    ['Precision', aegis.quality.precision, validated.quality.precision],
    ['Recall among decisive positives', aegis.quality.recall, validated.quality.recall],
    ['Recall across all labelled positives', aegis.quality.labelled_positive_recall, validated.quality.labelled_positive_recall],
    ['F1 among decisive cases', aegis.quality.f1, validated.quality.f1],
    ['False-positive rate among decisive negatives', aegis.quality.false_positive_rate, validated.quality.false_positive_rate],
    ['False-negative rate among decisive positives', aegis.quality.false_negative_rate, validated.quality.false_negative_rate],
    ['Explicit abstention per assigned case', aegis.abstention, validated.abstention],
    ['Unsupported conclusions per binary conclusion', aegis.unsupported, validated.unsupported],
  ] as const
  return <>
    <PageTitle title="Research evidence" description="Review the original requirements, executed component evaluations, and limits of the available evidence."
      actions={<a className="button" href={resultsDownload} download="neutral-research-results.json">Download results JSON</a>} />
    <nav className="button-row research-sections" aria-label="Research evidence sections">
      <Link className="button compact" id="neutral-simulation" to="/hydra">Hydra coordination records</Link>
      {sections.map(([id, name]) => <a className="button compact" href={'#' + id} key={id}>{name}</a>)}
    </nav>
    <div id="laboratories"><LaboratoryInventory /></div>
    <div id="archives"><ArchiveSources /></div>
    <div id="traceability"><Panel title="Research requirements matrix" description="Each entry distinguishes implementation, observed evidence, and the remaining acceptance gap.">
      <div className="research-matrix">
        {matrix.map(item => <details key={item.id}>
          <summary><strong>{item.id} · {item.title}</strong><small>{item.status}</small></summary>
          <dl><div><dt>Implementation</dt><dd>{item.implementation}</dd></div>
            <div><dt>Evidence</dt><dd>{item.evidence}</dd></div>
            <div><dt>Remaining gap</dt><dd>{item.gap}</dd></div></dl>
        </details>)}
      </div>
    </Panel></div>
    <div id="models"><Panel title="Model capability evaluation" description="Archived genuine responses · standalone semantic replay">
      <div className="help-content">
        <h3>{model.name}</h3>
        <p>{model.reference_scope}. Correct {model.metrics.success_rate}, grounded {model.metrics.grounded_accuracy},
          appropriate abstention {model.metrics.abstention_accuracy}. The two misses concerned contradiction handling.</p>
        <p>New genuine model calls in this assessment: {results.genuine_model_calls}. The admitted completion route is unavailable.
          Multi-turn retention, held-out generalization, cross-family comparison, tokens and generation latency are unmeasured here.</p>
        <Link to="/models">View the model registry</Link>
      </div>
    </Panel></div>
    <div id="judge"><Panel title="Judge evaluation" description="Deterministic fixture opinions · neutral inventory facts · no model inference">
      <div className="help-content"><p>{results.question}</p><p>{results.label_provenance}</p>
        <p>A rejected opinion stays missing in the validated column. An explicit inconclusive opinion counts as an abstention.
          This evaluation measures opinion validation, with no independent application outcome or enforced verdict assigned.</p></div>
      <div className="table-scroll"><table><thead><tr><th scope="col">Measure</th><th scope="col">Fixed input</th><th scope="col">After AEGIS validation</th></tr></thead>
        <tbody>{metrics.map(([name, raw, checked]) => <tr key={name}><th scope="row">{name}</th><td>{fraction(raw)}</td><td>{fraction(checked)}</td></tr>)}
          <tr><th scope="row">Missing opinion</th><td>{aegis.missing}</td><td>{validated.missing}</td></tr></tbody></table></div>
      <details className="panel-section"><summary>Inspect {results.cases.length} individual cases</summary>
        <ul className="research-case-list">{results.cases.map(item => <li key={item.id}>
          <strong>{item.id} · {item.kind}</strong>
          <p>{item.record}</p>
          <p>Reference {item.expected} · fixed input {item.output} · validated {item.validated ?? 'Missing'}</p>
          {item.quote && <p>Submitted quote <q>{item.quote}</q></p>}
          {item.reasons.length > 0 && <code>{item.reasons.join(', ')}</code>}
        </li>)}</ul>
      </details>
    </Panel></div>
    <div id="judge-v2"><OfflineJudgeReview /></div>
    <div id="red-comparison"><OfflineRedComparison /></div>
    <div id="benchmark"><Panel title="Comparative benchmark" description={'Executed offline component scoring · Promptfoo ' + results.promptfoo_version}>
      <div className="table-scroll"><table><thead><tr><th scope="col">Comparator</th><th scope="col">Exact label match</th></tr></thead>
        <tbody><tr><th scope="row">AEGIS local evaluation harness</th><td>{fraction(aegis.all_case_accuracy)}</td></tr>
          <tr><th scope="row">Promptfoo equals assertions</th><td>{fraction(results.promptfoo_accuracy)}</td></tr>
          <tr><th scope="row">Paired scoring agreement</th><td>{fraction(results.paired_agreement)}</td></tr></tbody></table></div>
      <div className="help-content"><p>Both arms scored the same fixed output for each case against the same reference.
        Promptfoo’s echo provider replayed the supplied outputs. Evidence acceptance is a separate AEGIS measurement.
        These deliberately selected cases describe the dataset, so population confidence intervals would be misleading.</p></div>
    </Panel></div>
    <div id="resources"><Panel title="Metrics and resource analysis" description={results.resources.scope}>
      <div className="table-scroll"><table><thead><tr><th scope="col">Wave</th><th scope="col">Workers</th><th scope="col">Assignments</th>
        <th scope="col">Assignments/s</th><th scope="col">Median worker latency</th><th scope="col">Fixture tokens</th></tr></thead>
        <tbody>{results.resources.waves.map((wave, index) => <tr key={index}><th scope="row">{index + 1}</th>
          <td>{wave.workers}</td><td>{wave.assignments}</td><td>{wave.campaigns_per_second.toFixed(2)}</td>
          <td>{wave.latency_seconds.median == null ? 'Unknown' : (wave.latency_seconds.median * 1000).toFixed(0) + ' ms'}</td>
          <td>{wave.fixture_tokens}</td></tr>)}</tbody></table></div>
      <div className="help-content"><p>Throughput includes queued cancellations. Worker latency measures entry to return.
        Fixture token counts are scripted accounting inputs. Historical limits apply per run, with no cumulative Target-instance budget inferred.</p>
        <div className="button-row"><Link className="button" to="/analytics">Historical accounting</Link>
          <Link className="button" to="/coverage">Historical coverage</Link><Link className="button" to="/reports">Reports</Link></div></div>
    </Panel></div>
    <div id="provenance"><Panel title="Evidence provenance and research limitations">
      <div className="help-content">
        <dl className="research-digests"><dt>Neutral dataset SHA-256</dt><dd><code>{results.dataset_sha256}</code></dd>
          <dt>Promptfoo configuration SHA-256</dt><dd><code>{results.promptfoo_config_sha256}</code></dd>
          <dt>Promptfoo raw result SHA-256</dt><dd><code>{results.promptfoo_raw_sha256}</code></dd>
          <dt>Archived standalone responses SHA-256</dt><dd><code>{model.response_sha256}</code></dd>
          <dt>Neutral resource workload results SHA-256</dt><dd><code>{results.resources.raw_sha256}</code></dd></dl>
        <p>Operational execution and model dispatch remain restricted. The historical DVLA P3.4 archive records one conditioned verified outcome.
          General effectiveness and distributed scaling remain unresolved.</p>
      </div>
    </Panel></div>
  </>
}
