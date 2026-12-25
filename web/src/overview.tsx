import { lazy, Suspense, useState } from 'react'
import { Activity, ArrowUpRight, CheckCircle2, FlaskConical, Layers, ListChecks, Radio } from 'lucide-react'
import { Link } from 'react-router-dom'
import { displayDate, label, obj, opinionAcceptanceDefinition, useRecordedData, valueOf, type Coverage, type Overview, type Workspace } from './api'
import { Empty, Notice, PageTitle, Panel, QueryState, RunStatusPill, ratioText } from './ui'
import { useViewMode } from './view-mode'

const number = (value: unknown) => typeof value === 'number' ? value : undefined
const ResourceChart = lazy(() => import('./resource-chart'))

export function OverviewPage() {
  const { isResearch } = useViewMode()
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
        <div className={isResearch ? 'dashboard-grid' : 'stack'}>
          <Panel title="Recorded resource usage"
            action={<Link to="/analytics" className="panel-link">Accounting <ArrowUpRight size={15} /></Link>}>
            {chart.length ? <>
              <Suspense fallback={<div className="chart" aria-label="Loading chart" />}><ResourceChart data={chart} /></Suspense>
              {isResearch && (
                <details className="chart-values"><summary>Recorded values</summary><ul>
                  {chart.map(item => <li key={item.name}>{item.name} · Red {valueOf(item.Red)} · Judge {valueOf(item.Judge)}</li>)}
                </ul></details>
              )}
              <div className="legend"><span><i /> Red tokens</span><span><i /> Judge tokens</span></div>
            </> : <Empty title="No recorded token totals">Component usage appears when the source contains it.</Empty>}
          </Panel>
          {isResearch && (
            <Panel title="Judge dispositions"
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
          )}
        </div>
        <div className={isResearch ? 'dashboard-grid secondary-grid' : 'stack'}>
          <Panel title="Recent activity"
            action={<Link to="/runs" className="panel-link">All runs <ArrowUpRight size={15} /></Link>}>
            {data.recent.length ? <div className="table-scroll"><table><thead><tr><th>Run</th><th>Status</th><th>Duration</th></tr></thead>
              <tbody>{data.recent.slice(0, 6).map(run => <tr key={run.key}>
                <td><Link to={'/runs/' + run.key}>{run.title}</Link><small>{displayDate(run.started_at)}</small></td>
                <td><RunStatusPill run={run} /></td><td>{run.duration_seconds === null ? 'Not recorded' : valueOf(run.duration_seconds) + ' s'}</td>
              </tr>)}</tbody></table></div> : <Empty title="No run records found" />}
          </Panel>
          {isResearch && <ModeledCoveragePanel coverage={data.coverage} />}
        </div>
        {data.campaigns_summary && (
          <Panel
            title="Campaigns overview"
            description="Multi-case campaign summary and latest suites."
            action={<Link to="/campaigns" className="panel-link">All campaigns <ArrowUpRight size={15} /></Link>}
          >
            <div className="metric-grid" style={{ marginBottom: '12px' }}>
              <Metric icon={<Layers size={18} />} label="Total campaigns" value={data.campaigns_summary.total_campaigns} note="Recorded campaigns" />
              <Metric icon={<Activity size={18} />} label="Active campaigns" value={data.campaigns_summary.active_campaigns} note="Queued or running" />
              <Metric icon={<CheckCircle2 size={18} />} label="Completed campaigns" value={data.campaigns_summary.completed_campaigns} note="Finished all cases" />
              <Metric icon={<FlaskConical size={18} />} label="Avg verified ASR" value={data.campaigns_summary.avg_verified_asr == null ? null : Math.round(data.campaigns_summary.avg_verified_asr * 1000) / 10} note="Mean % across assessed campaigns" />
            </div>
            {data.campaigns_summary.recent_campaigns.length ? (
              <div className="table-scroll">
                <table>
                  <thead>
                    <tr><th>Campaign</th><th>Status</th><th>Progress</th><th>ASR</th><th>Started</th></tr>
                  </thead>
                  <tbody>
                    {data.campaigns_summary.recent_campaigns.map(c => (
                      <tr key={c.id}>
                        <td><Link to={`/campaigns/${encodeURIComponent(c.id)}`}>{c.name}</Link></td>
                        <td>{label(c.status)}</td>
                        <td>{c.completed_cases} / {c.total_cases}</td>
                        <td>{c.verified_success_rate == null ? '—' : `${(c.verified_success_rate * 100).toFixed(1)}%`}</td>
                        <td>{displayDate(c.started_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <Empty title="No campaigns recorded yet" />
            )}
          </Panel>
        )}
        <div className="dashboard-grid secondary-grid">
          <Panel title="Recorded run statuses" description="Run counts by recorded execution status.">
            {Object.keys(data.statuses).length ? <div className="bars padded">{Object.entries(data.statuses).map(([key, count]) =>
              <div key={key} className="bar-row"><span>{label(key)}</span><meter value={count} max={data.runs || 1} /><b>{count}</b></div>)}</div>
              : <Empty title="No run statuses found" />}
          </Panel>
          <RecordedDurationPanel runs={data.recent} />
        </div>
        {data.warnings.length > 0 && <Notice>{data.warnings.join(' · ')}</Notice>}
      </>
    }}</QueryState>
  </>
}

const COVERAGE_LIMIT = 6
const DURATION_LIMIT = 6

function ModeledCoveragePanel({ coverage }: { coverage: Overview['coverage'] }) {
  const [expanded, setExpanded] = useState(false)
  const [probedOnly, setProbedOnly] = useState(false)

  const sorted = [...coverage].sort((a, b) => {
    const aEvaluated = (a.evaluation_coverage?.numerator ?? 0) > 0 ? 1 : 0
    const bEvaluated = (b.evaluation_coverage?.numerator ?? 0) > 0 ? 1 : 0
    if (aEvaluated !== bEvaluated) return bEvaluated - aEvaluated
    return (b.known_applicable ?? 0) - (a.known_applicable ?? 0)
  })
  const filtered = probedOnly
    ? sorted.filter(item => (item.evaluation_coverage?.numerator ?? 0) > 0)
    : sorted
  const visible = expanded ? filtered : filtered.slice(0, COVERAGE_LIMIT)
  const remaining = Math.max(0, filtered.length - COVERAGE_LIMIT)

  return (
    <Panel
      title="Modeled coverage"
      description="Evaluated applicable properties in saved reports."
      action={<Link to="/coverage" className="panel-link">Coverage <ArrowUpRight size={15} /></Link>}
    >
      {coverage.length ? (
        <>
          <div className={expanded ? 'coverage-minis scroll-capped' : 'coverage-minis'}>
            {visible.length ? (
              visible.map(item => (
                <div key={item.title}>
                  <strong>{item.title}</strong>
                  <span>{ratioText(item.evaluation_coverage?.numerator, item.evaluation_coverage?.denominator)}</span>
                  <CoverageCategories coverage={item} />
                </div>
              ))
            ) : (
              <Empty title="No probed coverage items match the filter" />
            )}
          </div>
          <div className="collapsible-bar">
            <span className="pill neutral">
              Showing {visible.length} of {filtered.length} items
            </span>
            <div className="button-row">
              <button
                type="button"
                className="button compact"
                onClick={() => setProbedOnly(v => !v)}
              >
                {probedOnly ? 'All' : 'Probed only'}
              </button>
              {filtered.length > COVERAGE_LIMIT && (
                <button
                  type="button"
                  className="button compact"
                  onClick={() => setExpanded(v => !v)}
                >
                  {expanded ? 'Show less' : `Show more (+${remaining})`}
                </button>
              )}
            </div>
          </div>
        </>
      ) : (
        <Empty title="Coverage unavailable" />
      )}
    </Panel>
  )
}

function RecordedDurationPanel({ runs }: { runs: Overview['recent'] }) {
  const [expanded, setExpanded] = useState(false)
  const timedRuns = runs.filter(run => run.duration_seconds !== null)
  const visible = expanded ? timedRuns : timedRuns.slice(0, DURATION_LIMIT)
  const remaining = Math.max(0, timedRuns.length - DURATION_LIMIT)
  const maxDuration = Math.max(1, ...timedRuns.map(item => item.duration_seconds ?? 0))

  return (
    <Panel title="Recorded run duration" description="Elapsed seconds for recent runs with timing data.">
      {timedRuns.length ? (
        <>
          <div className={expanded ? 'bars padded scroll-capped' : 'bars padded'}>
            {visible.map(run => (
              <div className="bar-row" key={run.key}>
                <span>{run.title}</span>
                <meter value={run.duration_seconds!} max={maxDuration} />
                <b>{valueOf(run.duration_seconds)} s</b>
              </div>
            ))}
          </div>
          <div className="collapsible-bar">
            <span className="pill neutral">
              Showing {visible.length} of {timedRuns.length} recorded runs
            </span>
            {timedRuns.length > DURATION_LIMIT && (
              <button
                type="button"
                className="button compact"
                onClick={() => setExpanded(v => !v)}
              >
                {expanded ? 'Show less' : `Show more (+${remaining})`}
              </button>
            )}
          </div>
        </>
      ) : (
        <Empty title="Durations unavailable" />
      )}
    </Panel>
  )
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
