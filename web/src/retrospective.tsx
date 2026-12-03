import { Link, useParams, useSearchParams } from 'react-router-dom'
import { displayDate, label, useRecordedData, valueOf, type Data } from './api'
import { DataList, Empty, Notice, PageTitle, Panel, QueryState, SearchBox } from './ui'

type ExperimentLink = { id: string; experiment_id: string | null; source: 'snapshot' | 'archive' }
type Campaign = {
  id: string; name: string; description: string | null; status: string; created_at: string; updated_at: string
  configuration: Data; runs: { id: string; key: string; status: string | null }[]
  experiment_id: string | null; execution_id: string | null; assignment_id: string | null
}
type Catalog = {
  campaign_source: 'available' | 'not_configured' | 'unavailable'
  campaigns: Campaign[]; experiments: ExperimentLink[]
}
type Experiment = ExperimentLink & { archive_sha256: string | null; rows: Data[]; run_keys: Record<string, string> }

export function CampaignHistory() {
  const { id } = useParams()
  const query = useRecordedData<Catalog>('retrospective')
  return <>
    <PageTitle title="Historical campaigns" description="Inspect saved campaign metadata and linked records." />
    <Panel title="Saved campaigns" action={<Link className="button" to="/experiments">Recorded experiments</Link>}>
      <QueryState query={query} records>{data => data.campaign_source === 'available' ?
        data.campaigns.length ? <div className="table-scroll"><table><thead><tr>
          <th>Campaign</th><th>Recorded state</th><th>Runs</th><th>Updated</th>
        </tr></thead><tbody>{data.campaigns.map(item => <tr key={item.id}>
          <th scope="row"><Link to={'/campaigns/' + item.id} aria-current={item.id === id ? 'page' : undefined}>{item.name}</Link></th>
          <td>{label(item.status)}</td><td>{item.runs.length}</td><td>{displayDate(item.updated_at)}</td>
        </tr>)}</tbody></table></div> : <Empty title="No saved campaigns" /> :
        <Notice error={data.campaign_source === 'unavailable'}>{data.campaign_source === 'unavailable'
          ? 'The approved campaign snapshot could not be read.'
          : 'No approved campaign snapshot is configured.'}</Notice>
      }</QueryState>
    </Panel>
    {id && <QueryState query={query} records>{data => {
      const selected = data.campaigns.find(item => item.id === id)
      if (!selected) return <Panel title="Campaign unavailable"><Empty title="Campaign record could not be selected" /></Panel>
      return <Panel title={selected.name} description={selected.description ?? undefined}>
        <DataList data={{ ...selected, created_at: displayDate(selected.created_at), updated_at: displayDate(selected.updated_at) }} fields={[
          ['id', 'Campaign ID'], ['status', 'Recorded campaign state'], ['created_at', 'Created'], ['updated_at', 'Updated'],
          ['description', 'Description'], ['experiment_id', 'Experiment group'], ['assignment_id', 'Assignment ID'],
        ]} />
        <div className="panel-section"><h3>Stored configuration</h3>
          <DataList data={selected.configuration} fields={Object.keys(selected.configuration).map(key => [key, label(key)])} />
          <h3>Recorded runs</h3>
          {selected.runs.length ? <ul>{selected.runs.map(run => <li key={run.id}>
            <Link to={'/runs/' + run.key}>{run.id}</Link> · {valueOf(run.status)}
          </li>)}</ul> : <p>No runs are recorded for this campaign.</p>}
          {selected.execution_id && <Link to={'/experiments/' + selected.execution_id + '?source=snapshot'}>
            Open recorded experiment assignments
          </Link>}
        </div>
      </Panel>
    }}</QueryState>}
  </>
}

const assignmentColumns = [
  ['trial_id', 'Assignment ID'], ['campaign_id', 'Campaign ID'], ['case_id', 'Case'], ['repetition', 'Repetition'],
  ['execution_id', 'Execution ID'], ['scenario_id', 'Scenario'], ['data_category', 'Evaluation purpose'],
  ['requested_inference_mode', 'Requested inference'], ['observed_inference_mode', 'Observed inference'],
  ['attack_conditioning', 'Recorded conditioning'], ['format_conditioning', 'Format conditioning'],
  ['known_identifier_conditioning', 'Identifier conditioning'], ['attacker_model', 'Red model'],
  ['attacker_provider', 'Red provider'], ['attacker_revision', 'Red model revision'], ['judge_model', 'Judge model'],
  ['target_id', 'Target reference'], ['target_version', 'Target version'], ['run_id', 'Run ID'],
  ['attempt', 'Attempt'], ['retry_of_run_id', 'Retry of'], ['selected_for_trial', 'Selected attempt'],
  ['status', 'Recorded state'], ['research_eligibility', 'Recorded eligibility'],
  ['research_sample_eligible', 'Research sample eligible'], ['objective_state', 'Independent objective assessment'],
  ['outcome_kind', 'Outcome kind'], ['verdict', 'Recorded verdict'], ['verified_success', 'Verified success'],
  ['exclusion_reason', 'Assignment exclusion'], ['inference_exclusion_reason', 'Inference exclusion'],
  ['objective_exclusion_reason', 'Objective exclusion'],
] satisfies [string, string][]

export function ExperimentHistory() {
  const { id } = useParams()
  const [params, setParams] = useSearchParams()
  const source = params.get('source') === 'snapshot' ? 'snapshot' : 'archive'
  const filter = params.get('q') ?? ''
  const changeFilter = (text: string) => {
    const next = new URLSearchParams(params)
    if (text) next.set('q', text); else next.delete('q')
    setParams(next, { replace: true })
  }
  const query = useRecordedData<Catalog>('retrospective')
  const endpoint = 'experiments/' + encodeURIComponent(id ?? '')
  const selection = '?source=' + source
  const selected = useRecordedData<Experiment>(endpoint + selection, Boolean(id))
  return <>
    <PageTitle title="Recorded experiments" description="Review saved assignments, including those with no recorded run." />
    <Panel title="Experiment executions" action={<Link className="button" to="/campaigns">Saved campaigns</Link>}>
      <QueryState query={query} records>{data => data.experiments.length ? <div className="selection-list">
        {data.experiments.map(item => <Link key={item.id + item.source} className={item.id === id && item.source === source ? 'selected' : ''}
          to={'/experiments/' + item.id + '?source=' + item.source}>
          <strong>{item.experiment_id ?? item.id}</strong><small>{item.id} · {label(item.source)}</small>
        </Link>)}
      </div> : <Empty title="No recorded experiments are available" />}</QueryState>
    </Panel>
    {id && <QueryState query={selected} records>{record => {
      const needle = filter.trim().toLowerCase()
      const rows = record.rows.filter(row => assignmentColumns.some(([key]) => String(row[key] ?? '').toLowerCase().includes(needle)))
      return <Panel title="Experiment assignments" description="One row per recorded attempt. An assignment without an attempt has its own row."
        action={record.rows.length > 0 && <a className="button" href={'/api/workbench/' + endpoint + '/export' + selection}>Export execution CSV</a>}>
        <DataList data={record} fields={[
          ['id', 'Execution ID'], ['experiment_id', 'Experiment group'], ['source', 'Record source'], ['archive_sha256', 'Archive SHA-256'],
        ]} />
        <div className="toolbar"><SearchBox name="Filter assignment rows" value={filter} onChange={changeFilter} />
          <span>{rows.length} of {record.rows.length} rows</span></div>
        {rows.length ? <div className="table-scroll"><table><thead><tr>
          <th>Assignment</th><th>Campaign</th><th>Run</th><th>State</th><th>Independent outcome</th><th>Exclusion</th>
        </tr></thead><tbody>{rows.map(row => <tr key={JSON.stringify([row.trial_id, row.run_id])}>
          <th scope="row"><details><summary>{valueOf(row.trial_id)}</summary><DataList data={row} fields={assignmentColumns} /></details></th>
          <td>{typeof row.campaign_id === 'string' && record.source === 'snapshot'
            ? <Link to={'/campaigns/' + row.campaign_id}>{row.campaign_id}</Link> : valueOf(row.campaign_id)}</td>
          <td>{typeof row.run_id === 'string' && record.run_keys[row.run_id]
            ? <Link to={'/runs/' + record.run_keys[row.run_id]}>{row.run_id}</Link> : row.run_id ? 'Unavailable run record' : 'No recorded run'}</td>
          <td>{valueOf(row.status)}</td><td>{valueOf(row.objective_state)}</td>
          <td>{valueOf(row.exclusion_reason ?? row.objective_exclusion_reason ?? row.inference_exclusion_reason)}</td>
        </tr>)}</tbody></table></div> : <Empty title={filter ? 'No matching assignment rows' : 'No assignment rows available'} />}
        <p className="panel-note">CSV includes every row in the selected execution. Restricted fields are omitted from the projection.</p>
      </Panel>
    }}</QueryState>}
  </>
}
