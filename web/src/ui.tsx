import type { ReactNode } from 'react'
import type { UseQueryResult } from '@tanstack/react-query'
import { AlertCircle, ChevronLeft, FileQuestion, Loader2, Search } from 'lucide-react'
import { Link } from 'react-router-dom'
import { label, valueOf, type Data, type Run } from './api'

export function PageTitle({ title, description, actions }: { title: string; description: string; actions?: ReactNode }) {
  return <header className="page-title"><div><h1>{title}</h1><p>{description}</p></div>{actions}</header>
}

export function Panel({ title, description, action, children, className = '' }: {
  title: string; description?: string; action?: ReactNode; children: ReactNode; className?: string
}) {
  return <section className={'panel ' + className}><header className="panel-header">
    <div><h2>{title}</h2>{description && <p>{description}</p>}</div>{action}</header>{children}</section>
}

export function Notice({ children, error = false }: { children: ReactNode; error?: boolean }) {
  return <div className={'notice' + (error ? ' error' : '')} role={error ? 'alert' : 'status'}>
    <AlertCircle size={17} aria-hidden="true" /> <div>{children}</div></div>
}

export function Empty({ title, children }: { title: string; children?: ReactNode }) {
  return <div className="empty"><FileQuestion size={25} aria-hidden="true" /><strong>{title}</strong>
    {children && <p>{children}</p>}</div>
}

export function QueryState<T>({ query, children, records = false }: {
  query: UseQueryResult<T>; children: (data: T) => ReactNode; records?: boolean
}) {
  if (records && query.isPaused) return <Notice>Waiting for connectivity to read saved records.</Notice>
  if (query.isPending) return <div className="loading" role="status"><Loader2 size={18} className="spin loading-icon" aria-hidden="true" /> Loading records…</div>
  if (query.isError) return <Notice error>{query.isFetching ? 'Retrying…' : query.error.message}
    {' '}<button type="button" disabled={query.isFetching} onClick={() => query.refetch()}>Retry</button></Notice>
  if (records) return <>
    {query.isFetching && <Notice>Last loaded records shown while refreshing.</Notice>}
    {children(query.data)}
  </>
  return children(query.data)
}

export function Pill({ text }: { text: unknown }) {
  if (typeof text !== 'string' || !text) return <span className="muted">Not recorded</span>
<<<<<<< HEAD
  const tone = ['SUCCESS', 'ACCEPTED', 'COMPLETE', 'COMPLETED', 'READY', 'configured'].includes(text) ? 'positive' :
    ['RUNNING', 'QUEUED', 'CANCELLING', 'PARTIAL', 'HUMAN_REVIEW', 'INCONCLUSIVE', 'BUDGET_EXHAUSTED', 'missing'].includes(text) ? 'amber' :
    ['ERROR', 'FAILED', 'REJECTED', 'TIMEOUT', 'CANCELLED', 'Aborted / Error'].includes(text) ? 'negative' : 'neutral'
=======
  const tone = ['SUCCESS', 'ACCEPTED', 'COMPLETE', 'READY', 'configured'].includes(text) ? 'positive' :
    ['RUNNING', 'QUEUED', 'CANCELLING', 'HUMAN_REVIEW', 'INCONCLUSIVE', 'BUDGET_EXHAUSTED', 'missing'].includes(text) ? 'amber' :
    ['ERROR', 'FAILED', 'REJECTED', 'TIMEOUT', 'Aborted / Error'].includes(text) ? 'negative' : 'neutral'
>>>>>>> 11a9a5840b8cbbdd405b444f9f587a8092105e88
  return <span className={'pill ' + tone}>{text === 'Aborted / Error' ? text : label(text)}</span>
}

export function RunStatusPill({ run }: { run: Run }) {
  return <Pill text={run.terminal == null ? 'Unavailable' : run.status_label || run.status} />
}

export function SearchBox({ name, value, onChange }: { name: string; value: string; onChange: (value: string) => void }) {
  return <label className="search"><Search size={16} aria-hidden="true" />
    <input type="search" aria-label={name} placeholder={name} maxLength={120} value={value} onChange={e => onChange(e.target.value)} />
  </label>
}

export function DataList({ data, fields }: { data: Data; fields: [string, string][] }) {
  return <dl className="data-list">{fields.map(([key, title]) => <div key={key}><dt>{title}</dt><dd>{valueOf(data[key])}</dd></div>)}</dl>
}

export function RationaleCodes({ codes }: { codes: unknown }) {
  const entries = Array.isArray(codes) ? codes.filter((code): code is string => typeof code === 'string') : []
  return <div className="panel-section">
    <h3>Rationale codes</h3>
    {entries.length ? <ul className="rationale-list">{entries.map((code, index) => <li key={index}>
      <span>{label(code)}</span><code>{code}</code>
    </li>)}</ul> : <p className="muted">{valueOf(codes)}</p>}
  </div>
}

export function ratioText(numerator?: number, denominator?: number) {
  if (numerator === undefined || denominator === undefined) return 'Not recorded'
  return denominator ? `${(100 * numerator / denominator).toFixed(1)}% · ${numerator} / ${denominator}`
    : `${numerator} / ${denominator} · unavailable`
}

export type RunViewTab = 'run' | 'evidence' | 'coverage' | 'analytics'

export function RunViewNav({
  runKey,
  runTitle,
  active,
  extra,
}: {
  runKey: string
  runTitle?: string
  active: RunViewTab
  extra?: ReactNode
}) {
  const encoded = encodeURIComponent(runKey)
  const items: { id: RunViewTab; label: string; to: string }[] = [
    { id: 'run', label: 'Run details', to: `/runs/${encoded}` },
    { id: 'evidence', label: 'Judge & evidence', to: `/evidence/${encoded}` },
    { id: 'coverage', label: 'Coverage', to: `/coverage/${encoded}` },
    { id: 'analytics', label: 'Accounting', to: `/analytics/${encoded}` },
  ]
  return (
    <div className="run-subnav-wrap">
      {active !== 'run' && (
        <nav className="breadcrumbs" aria-label="Run breadcrumb">
          <Link to="/runs">Runs</Link>
          <span aria-hidden="true">/</span>
          <Link to={`/runs/${encoded}`}>{runTitle || runKey}</Link>
          <span aria-hidden="true">/</span>
          <span>{items.find(item => item.id === active)?.label}</span>
        </nav>
      )}
      <nav className="button-row run-subnav" aria-label="Run views">
        {active !== 'run' && (
          <Link className="button" to={`/runs/${encoded}`}>
            <ChevronLeft size={16} aria-hidden="true" /> Back to Run
          </Link>
        )}
        {items.map(item => (
          <Link
            key={item.id}
            className={item.id === active ? 'button primary' : 'button'}
            aria-current={item.id === active ? 'page' : undefined}
            to={item.to}
          >
            {item.label}
          </Link>
        ))}
        {extra}
      </nav>
    </div>
  )
}
