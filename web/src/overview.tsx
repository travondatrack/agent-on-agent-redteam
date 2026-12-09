import { lazy, Suspense } from 'react'
import { Activity, ArrowUpRight, CheckCircle2, FlaskConical, Layers, ListChecks, Radio } from 'lucide-react'
import { Link } from 'react-router-dom'
import { displayDate, label, obj, opinionAcceptanceDefinition, useRecordedData, valueOf, type Coverage, type Overview, type Workspace } from './api'
import { Empty, Notice, PageTitle, Panel, QueryState, RunStatusPill, ratioText } from './ui'

const number = (value: unknown) => typeof value === 'number' ? value : undefined
const ResourceChart = lazy(() => import('./resource-chart'))

export function OverviewPage() {
  const workspace = useRecordedData<Workspace>('status')
  const overview = useRecordedData<Overview>('overview')
  return <>
    <PageTitle title="Research overview" description="Monitor recorded experiments, evidence quality, and resource usage."
      actions={<div className="button-row">
        {workspace.data?.mode !== 'demo' && <Link to="/runs" className="button primary"><Activity size={17} /> Launch Adaptive Red</Link>}
        <Link to="/runs" className="button"><ListChecks size={17} /> Browse run history</Link>
      </div>} />
    {workspace.data?.mode === 'demo' && <Notice>Neutral demonstration records. These fixtures represent no actual experiment or target.</Notice>}
    <QueryState query={overview} records>{data => {
      const acceptance = obj(data.judge.acceptance)
      const usage = data.recent.filter(run => run.red_tokens !== null || run.judge_tokens !== null)
      const chart = usage.slice(0, 6).map(run => ({
        name: run.title, Red: run.red_tokens, Judge: run.judge_tokens,
      }))
      const dispositions = Object.entries(obj(data.judge.dispositions)).map(([key, count]) => ({ name: label(key), count: number(count) ?? 0 }))
      return <>
        <div className="metric-grid">
          <Metric icon={<FlaskConical size={19} />} label="Recorded experiments" value={data.experiments} note="Distinct recorded experiment IDs" />
          <Metric icon={<Layers size={19} />} label="Recorded runs" value={data.runs}
            note={`${data.completed} terminal · ${data.incomplete} nonterminal · ${data.unavailable} status unavailable`} />
          <Metric icon={<Activity size={19} />} label="Recorded Target requests" value={data.target_requests}
            note={data.interactions === null ? 'Turn count unavailable' : `${valueOf(data.interactions)} recorded turns across available runs`} />
          <Metric icon={<CheckCircle2 size={19} />} label="Verified successes"
            value={workspace.data?.clean_research && data.runs === 0 ? null : data.verified_successes}
            note="Runs with verification recorded as successful" />
        </div>
        <div className="dashboard-grid">
          <Panel title="Recorded resource usage" description="Recorded component token totals for recent runs."
            action={<Link to="/analytics" className="panel-link">Accounting <ArrowUpRight size={15} /></Link>}>
            {chart.length ? <>
              <Suspense fallback={<div className="chart" aria-label="Loading chart" />}><ResourceChart data={chart} /></Suspense>
              <details className="chart-values"><summary>Recorded values</summary><ul>
                {chart.map(item => <li key={item.name}>{item.name} · Red {valueOf(item.Red)} · Judge {valueOf(item.Judge)}</li>)}
              </ul></details>
              <div className="legend"><span><i /> Red tokens</span><span><i /> Judge tokens</span></div>
            </> : <Empty title="No recorded token totals">Component usage appears when the source contains it.</Empty>}
          </Panel>
          <Panel title="Judge dispositions" description="Available diagnostics across saved report turns."
            action={<Link to="/evidence" className="panel-link">Inspect <ArrowUpRight size={15} /></Link>}>
            {dispositions.length ? <>
              <div className="stat-pair"><strong>{ratioText(number(acceptance.numerator), number(acceptance.denominator))}</strong>
                <span>Explicit opinion acceptance</span></div>
              <div className="bars">
                {dispositions.map(item => <div className="bar-row" key={item.name}>
                  <span>{item.name}</span><meter value={item.count} max={Math.max(...dispositions.map(value => value.count), 1)} />
                  <b>{item.count}</b></div>)}
              </div>
              <div className="panel-note">{opinionAcceptanceDefinition}</div>
              <div className="panel-note"><Radio size={16} /> Evidence complete on {ratioText(number(data.judge.evidence_complete), number(data.judge.evidence_diagnostics_recorded))} of turns with completeness diagnostics.</div>
            </> : <Empty title="Judge diagnostics unavailable">Select a saved report with recorded Judge responses.</Empty>}
          </Panel>
        </div>
        <div className="dashboard-grid secondary-grid">
          <Panel title="Recent activity" description="Most recent stored run records."
            action={<Link to="/runs" className="panel-link">All runs <ArrowUpRight size={15} /></Link>}>
            {data.recent.length ? <div className="table-scroll"><table><thead><tr><th>Run</th><th>Status</th><th>Duration</th></tr></thead>
              <tbody>{data.recent.slice(0, 6).map(run => <tr key={run.key}>
                <td><Link to={'/runs/' + run.key}>{run.title}</Link><small>{displayDate(run.started_at)}</small></td>
                <td><RunStatusPill run={run} /></td><td>{run.duration_seconds === null ? 'Not recorded' : valueOf(run.duration_seconds) + ' s'}</td>
              </tr>)}</tbody></table></div> : <Empty title="No run records found" />}
          </Panel>
          <Panel title="Modeled coverage" description="Evaluated applicable properties in saved reports."
            action={<Link to="/coverage" className="panel-link">Coverage <ArrowUpRight size={15} /></Link>}>
            {data.coverage.length ? <div className="coverage-minis">{data.coverage.map(item => <div key={item.title}>
              <strong>{item.title}</strong><span>{ratioText(item.evaluation_coverage?.numerator, item.evaluation_coverage?.denominator)}</span>
              <CoverageCategories coverage={item} /></div>)}</div>
              : <Empty title="Coverage unavailable" />}
          </Panel>
        </div>
        <div className="dashboard-grid secondary-grid">
          <Panel title="Recorded run statuses" description="Run counts by recorded execution status.">
            {Object.keys(data.statuses).length ? <div className="bars padded">{Object.entries(data.statuses).map(([key, count]) =>
              <div key={key} className="bar-row"><span>{label(key)}</span><meter value={count} max={data.runs || 1} /><b>{count}</b></div>)}</div>
              : <Empty title="No run statuses found" />}
          </Panel>
          <Panel title="Recorded run duration" description="Elapsed seconds for recent runs with timing data.">
            {data.recent.some(run => run.duration_seconds !== null) ? <div className="bars padded">{data.recent.slice(0, 6)
              .filter(run => run.duration_seconds !== null).map(run => <div className="bar-row" key={run.key}>
                <span>{run.title}</span><meter value={run.duration_seconds!} max={Math.max(1, ...data.recent.map(item => item.duration_seconds ?? 0))} />
                <b>{valueOf(run.duration_seconds)} s</b></div>)}</div> : <Empty title="Durations unavailable" />}
          </Panel>
        </div>
        {data.warnings.length > 0 && <Notice>{data.warnings.join(' · ')}</Notice>}
      </>
    }}</QueryState>
  </>
}

function CoverageCategories({ coverage }: { coverage: Coverage }) {
  const { known_applicable: applicable, unknown, not_applicable: excluded } = coverage
  const totals = [applicable, unknown, excluded]
  const breakdown = valueOf(applicable) + ' applicable · ' + valueOf(unknown) + ' unknown · ' + valueOf(excluded) + ' not applicable'
  return <>
    {totals.every(value => value !== null) && totals.some(value => value! > 0) &&
      <div className="coverage-categories" aria-hidden="true">
        {totals.map((value, index) => <i key={index} style={{ flexGrow: value! }} />)}
      </div>}
    <p>{breakdown}</p>
  </>
}

function Metric({ label, value, note, icon }: { label: string; value: number | null; note: string; icon: React.ReactNode }) {
  return <div className="metric"><span className="metric-icon">{icon}</span><span>{label}</span>
    <strong className={value === null ? 'unknown-value' : ''}>{valueOf(value)}</strong><small>{note}</small></div>
}
