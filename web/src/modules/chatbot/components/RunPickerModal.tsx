import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Activity, GitCompare, Layers, Loader2, Search, X } from 'lucide-react'
import type { CampaignSummary, Run } from '../../../api'
import { fetchCampaignsReadOnly, fetchCompletedRuns } from '../services/chatApi'
import { useAccess } from '../state/ChatContext'
import { ChatErrorBanner } from './ChatErrorBanner'
import styles from '../styles/chatbot.module.css'

type PickerTab = 'run' | 'campaign' | 'compare'

type RunPickerModalProps = {
  open: boolean
  busy: boolean
  error: unknown
  initialTab?: PickerTab
  onClose: () => void
  onSelectRun: (run: Run) => void
  onSelectCampaign: (campaign: CampaignSummary) => void
  onSelectCompare: (runKeys: string[]) => void
}

export function RunPickerModal({
  open,
  busy,
  error,
  initialTab = 'run',
  onClose,
  onSelectRun,
  onSelectCampaign,
  onSelectCompare,
}: RunPickerModalProps) {
  const { client } = useAccess()
  const [tab, setTab] = useState<PickerTab>(initialTab)
  const [query, setQuery] = useState('')
  const [debounced, setDebounced] = useState('')
  const [selectedCompare, setSelectedCompare] = useState<string[]>([])

  useEffect(() => {
    if (open) setTab(initialTab)
  }, [open, initialTab])

  useEffect(() => {
    const id = setTimeout(() => setDebounced(query), 200)
    return () => clearTimeout(id)
  }, [query])

  useEffect(() => {
    if (!open) return
    const handleKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', handleKey)
    return () => window.removeEventListener('keydown', handleKey)
  }, [open, onClose])

  const runsQuery = useQuery(
    {
      queryKey: ['chatbot-run-picker', debounced],
      enabled: open && (tab === 'run' || tab === 'compare'),
      queryFn: ({ signal }) => fetchCompletedRuns(debounced, signal),
    },
    client,
  )

  const campaignsQuery = useQuery(
    {
      queryKey: ['chatbot-campaign-picker'],
      enabled: open && tab === 'campaign',
      queryFn: ({ signal }) => fetchCampaignsReadOnly(signal),
    },
    client,
  )

  if (!open) return null

  const allRuns = runsQuery.data?.items ?? []
  const filteredCampaigns = (campaignsQuery.data ?? []).filter(c => {
    const q = debounced.trim().toLowerCase()
    return !q || c.name.toLowerCase().includes(q) || c.id.toLowerCase().includes(q)
  })

  function toggleCompare(runKey: string) {
    setSelectedCompare(prev => {
      if (prev.includes(runKey)) return prev.filter(k => k !== runKey)
      if (prev.length >= 5) return prev
      return [...prev, runKey]
    })
  }

  return (
    <div
      className={styles.modalOverlay}
      role="dialog"
      aria-modal="true"
      aria-labelledby="run-picker-title"
      onMouseDown={e => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <div className={styles.modalCard}>
        <div className={styles.modalHeader}>
          <h2 id="run-picker-title">Select Analysis Source</h2>
          <button type="button" className={styles.iconBtn} aria-label="Close" onClick={onClose}>
            <X size={17} aria-hidden="true" />
          </button>
        </div>

        <div className={styles.modalBody}>
          <div className={styles.promptChips} style={{ marginBottom: 10 }}>
            <button
              type="button"
              className={styles.promptChip}
              style={tab === 'run' ? { borderColor: 'var(--accent)', fontWeight: 600 } : undefined}
              onClick={() => setTab('run')}
            >
              <Activity size={13} aria-hidden="true" /> Analyze Run
            </button>
            <button
              type="button"
              className={styles.promptChip}
              style={tab === 'campaign' ? { borderColor: 'var(--accent)', fontWeight: 600 } : undefined}
              onClick={() => setTab('campaign')}
            >
              <Layers size={13} aria-hidden="true" /> Analyze Campaign
            </button>
            <button
              type="button"
              className={styles.promptChip}
              style={tab === 'compare' ? { borderColor: 'var(--accent)', fontWeight: 600 } : undefined}
              onClick={() => setTab('compare')}
            >
              <GitCompare size={13} aria-hidden="true" /> Compare Runs (2–5)
            </button>
          </div>

          <div className={styles.searchWrap}>
            <Search size={14} className={styles.searchIcon} aria-hidden="true" />
            <input
              autoFocus
              type="search"
              className={styles.searchInput}
              placeholder={
                tab === 'campaign'
                  ? 'Search by campaign name or ID…'
                  : 'Search by run name, ID, or status…'
              }
              value={query}
              onChange={e => setQuery(e.target.value)}
            />
          </div>

          {(error != null || runsQuery.error != null || campaignsQuery.error != null) && (
            <ChatErrorBanner
              error={error || runsQuery.error || campaignsQuery.error}
              retry={() => void (tab === 'campaign' ? campaignsQuery.refetch() : runsQuery.refetch())}
            />
          )}

          {tab === 'run' && (
            <>
              {runsQuery.isPending && (
                <div className={styles.thinkingRow}>
                  <Loader2 size={15} className="spin" aria-hidden="true" />
                  <span>Loading runs…</span>
                </div>
              )}
              {!runsQuery.isPending && allRuns.length === 0 && (
                <p style={{ color: 'var(--muted)', fontSize: '0.86rem', margin: '8px 0' }}>
                  No matching runs found.
                </p>
              )}
              {allRuns.map(run => (
                <button
                  key={run.key}
                  type="button"
                  className={styles.runPickerItem}
                  disabled={busy}
                  onClick={() => onSelectRun(run)}
                >
                  <div className={styles.runPickerMain}>
                    <span className={styles.runPickerTitle}>
                      {run.run_name || run.title}{' '}
                      {run.terminal !== true && (
                        <span className={styles.badge} style={{ marginLeft: 6 }}>
                          Running
                        </span>
                      )}
                    </span>
                    <span className={styles.runPickerSub}>
                      {run.id.slice(0, 8)} · {run.status} · {run.interactions ?? 0} turns ·{' '}
                      {run.stop_reason || 'Live / In progress'}
                    </span>
                  </div>
                  <Activity size={16} style={{ color: 'var(--accent-text)', flexShrink: 0 }} aria-hidden="true" />
                </button>
              ))}
            </>
          )}

          {tab === 'campaign' && (
            <>
              {campaignsQuery.isPending && (
                <div className={styles.thinkingRow}>
                  <Loader2 size={15} className="spin" aria-hidden="true" />
                  <span>Loading campaigns…</span>
                </div>
              )}
              {!campaignsQuery.isPending && filteredCampaigns.length === 0 && (
                <p style={{ color: 'var(--muted)', fontSize: '0.86rem', margin: '8px 0' }}>
                  No matching campaigns found.
                </p>
              )}
              {filteredCampaigns.map(camp => (
                <button
                  key={camp.id}
                  type="button"
                  className={styles.runPickerItem}
                  disabled={busy}
                  onClick={() => onSelectCampaign(camp)}
                >
                  <div className={styles.runPickerMain}>
                    <span className={styles.runPickerTitle}>{camp.name}</span>
                    <span className={styles.runPickerSub}>
                      {camp.id.slice(0, 8)} · {camp.status} · {camp.kpis.completed_cases}/
                      {camp.kpis.total_cases} cases · Verified{' '}
                      {camp.kpis.verified_success_rate == null
                        ? '—'
                        : `${(camp.kpis.verified_success_rate * 100).toFixed(1)}%`}
                    </span>
                  </div>
                  <Layers size={16} style={{ color: 'var(--accent-text)', flexShrink: 0 }} aria-hidden="true" />
                </button>
              ))}
            </>
          )}

          {tab === 'compare' && (
            <>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', margin: '6px 0' }}>
                <span style={{ fontSize: '0.82rem', color: 'var(--muted)' }}>
                  Selected {selectedCompare.length}/5 runs (minimum 2)
                </span>
                <button
                  type="button"
                  className={styles.promptChip}
                  disabled={busy || selectedCompare.length < 2}
                  onClick={() => onSelectCompare(selectedCompare)}
                >
                  Compare {selectedCompare.length} runs
                </button>
              </div>
              {allRuns.map(run => {
                const checked = selectedCompare.includes(run.key)
                return (
                  <button
                    key={run.key}
                    type="button"
                    className={styles.runPickerItem}
                    style={checked ? { borderColor: 'var(--accent)' } : undefined}
                    disabled={busy}
                    onClick={() => toggleCompare(run.key)}
                  >
                    <div className={styles.runPickerMain}>
                      <span className={styles.runPickerTitle}>
                        <input
                          type="checkbox"
                          checked={checked}
                          readOnly
                          style={{ marginRight: 8 }}
                        />
                        {run.run_name || run.title}
                      </span>
                      <span className={styles.runPickerSub}>
                        {run.id.slice(0, 8)} · {run.status} · {run.interactions ?? 0} turns
                      </span>
                    </div>
                    <GitCompare size={16} style={{ color: 'var(--accent-text)', flexShrink: 0 }} aria-hidden="true" />
                  </button>
                )
              })}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
