import { useEffect, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Link, useBlocker, useSearchParams } from 'react-router-dom'
import { label, request, useData, type Laboratory } from './api'
import { DataList, Empty, Notice, Panel, Pill, QueryState } from './ui'
import { LaboratoryDiagnostics } from './laboratory-diagnostics'

export function LaboratoryInventory() {
  const query = useData<Laboratory[]>('target-inventory')
  const [params] = useSearchParams()
  const requested = params.get('lab')
  return <Panel title="Laboratory inventory" description="Review descriptive Target records and edit local authorization references.">
    <QueryState query={query}>{items => items.length
      ? <LaboratoryDetail key={requested} items={items} requested={requested} />
      : <Empty title="No laboratory records in this workspace" />}</QueryState>
  </Panel>
}

function LaboratoryDetail({ items, requested }: { items: Laboratory[]; requested: string | null }) {
  const [key, setKey] = useState(() =>
    items.find(row => row.key === requested)?.key ?? 'llmforge')
  const [draft, setDraft] = useState<string | null>(null)
  const item = items.find(row => row.key === key) ?? items[0]
  const saved = item.authorization_reference ?? ''
  const dirty = draft !== null && draft !== saved
  const cache = useQueryClient()
  const mutation = useMutation({
    mutationFn: (value: string) => request('target-inventory/' + encodeURIComponent(item.key),
      'PUT', { authorization_reference: value || null }),
    onSuccess: async () => {
      await cache.invalidateQueries({ queryKey: ['target-inventory'] })
      setDraft(null)
    },
  })
  const protecting = dirty || mutation.isPending
  const blocker = useBlocker(({ currentLocation, nextLocation }) =>
    protecting && currentLocation.pathname !== nextLocation.pathname)
  useEffect(() => {
    if (!protecting && blocker.state === 'blocked') blocker.reset()
  }, [blocker, protecting])
  useEffect(() => {
    if (!protecting) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [protecting])
  return <div className="panel-section stack">
    <label>Laboratory<select value={item.key} disabled={protecting} onChange={event => {
      setKey(event.target.value); setDraft(null); mutation.reset()
    }}>{items.map(row => <option key={row.key} value={row.key}>{row.application}</option>)}</select></label>
    <DataList data={{ ...item, ...item.interactions, ...item.interactions.instance,
      black_box_eligibility: label(item.black_box_eligibility) }} fields={[
      ['application', 'Application'], ['family', 'Application family'], ['application_url', 'Application URL'],
      ['authorization_scope', 'Authorization scope'], ['identity', 'Established deployment identity'],
      ['previously_exposed', 'Prior exposure established'], ['exposure_evidence', 'Exposure evidence'],
      ['black_box_eligibility', 'Held-out eligibility'], ['limit', 'Cumulative interaction limit'],
      ['recorded_request_subtotal', 'Recorded requests linked to this instance'],
      ['cumulative_interactions', 'Established cumulative usage'], ['remaining_allowance', 'Remaining allowance'],
    ]} />
    <p className="muted">Instance accounting is unresolved. Archive and conversation links reflect recorded application associations.</p>
    {(item.key === 'dvaa' || item.key === 'dvla') && <LaboratoryDiagnostics key={item.key} lab={item.key} />}
    <h3>Historical runs and sessions</h3>
    {item.archives.length ? <ul>{item.archives.map(source => <li key={source.key}>
      {source.status === 'fingerprint_matched' ? <Link to={'/runs/' + source.key}>{source.title}</Link>
        : <>{source.title} <Pill text={source.status} /></>}
    </li>)}</ul> : <p className="muted">No historical runs or sessions are linked.</p>}
    {item.sessions.length > 0 && <ul>{item.sessions.map(([id, title]) =>
      <li key={id}><Link to={'/conversations/' + encodeURIComponent(id)}>{title}</Link></li>)}</ul>}
    <form className="stack" onSubmit={event => {
      event.preventDefault()
      if (dirty && !mutation.isPending) mutation.mutate(draft ?? '')
    }}>
      <label>Authorization reference
        <input value={draft ?? saved} onChange={event => setDraft(event.target.value)} maxLength={80}
          pattern="[A-Za-z0-9][A-Za-z0-9._\x2d]{0,79}" disabled={mutation.isPending}
          aria-describedby="authorization-reference-help" />
      </label>
      <small id="authorization-reference-help">Start with a letter or number. Use up to 80 letters,
        numbers, periods, underscores or hyphens. Leave blank if no reference is recorded.</small>
      <div className="button-row">
        <button className="button primary" type="submit" disabled={!dirty || mutation.isPending}>Save reference</button>
        {dirty && <button className="button" type="button" disabled={mutation.isPending}
          onClick={() => { setDraft(null); mutation.reset() }}>Discard changes</button>}
      </div>
      {mutation.isError && <Notice error>{mutation.error.message}</Notice>}
      {mutation.isSuccess && !dirty && <p role="status">Reference saved.</p>}
      {protecting && blocker.state === 'blocked' && <Notice>Save or discard your reference before leaving.
        <button type="button" onClick={blocker.reset}>Stay here</button>
      </Notice>}
    </form>
  </div>
}
