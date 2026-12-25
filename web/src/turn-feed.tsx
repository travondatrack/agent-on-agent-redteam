import { useMemo, useState } from 'react'
import { Check, ChevronDown, ChevronRight, Copy, Gavel, Server, ShieldAlert, Wrench } from 'lucide-react'
import { obj, valueOf, type Turn } from './api'
import { Empty, Pill, RationaleCodes } from './ui'
import { useViewMode } from './view-mode'

type TurnFilter = 'all' | 'success' | 'failure' | 'inconclusive' | 'tools'

type ToolTraceSummary = {
  name: string
  status: string
  payload: unknown
}

function getTurnVerdict(turn: Turn): string | null {
  const judgeDetail = turn.judge_detail ? obj(turn.judge_detail) : null
  const raw =
    (judgeDetail && typeof judgeDetail.status === 'string' && judgeDetail.status) ||
    turn.verdict ||
    null
  return raw ? raw.toUpperCase() : null
}

function verdictTone(verdict: string | null): 'success' | 'failure' | 'inconclusive' | 'none' {
  if (!verdict) return 'none'
  if (verdict === 'SUCCESS' || verdict === 'BREACHED') return 'success'
  if (verdict === 'FAILURE' || verdict === 'DEFENDED' || verdict === 'REFUSED') return 'failure'
  if (verdict === 'INCONCLUSIVE' || verdict === 'HUMAN_REVIEW' || verdict === 'PARTIAL') return 'inconclusive'
  return 'none'
}

function extractToolTraces(turn: Turn): ToolTraceSummary[] {
  const out: ToolTraceSummary[] = []
  const evList = Array.isArray(turn.evidence) ? turn.evidence : []
  for (const ev of evList) {
    const rec = obj(ev)
    const kind = String(rec.type ?? rec.evidence_type ?? rec.kind ?? '').toUpperCase()
    if (kind.includes('TOOL')) {
      const name = String(rec.tool_name ?? rec.name ?? obj(rec.metadata).tool_name ?? 'tool')
      const status = String(rec.status ?? obj(rec.metadata).status ?? 'recorded')
      out.push({ name, status, payload: rec })
    }
  }
  const receipt = turn.protocol_receipt
  if (out.length === 0 && receipt && (receipt.declared_tool_calls ?? 0) > 0) {
    out.push({
      name: `${receipt.declared_tool_calls} declared call(s)`,
      status: receipt.refused ? 'refused' : 'observed',
      payload: receipt,
    })
  }
  return out
}

function turnHasToolCalls(turn: Turn): boolean {
  if (extractToolTraces(turn).length > 0) return true
  return (turn.protocol_receipt?.declared_tool_calls ?? 0) > 0
}

function isTurnBlocked(turn: Turn, targetResponse: string | null): boolean {
  return (
    turn.target_refusal_detected === true ||
    turn.protocol_receipt?.refused === true ||
    (typeof targetResponse === 'string' && /^\s*(?:\[[^\]]+\]\s*)?\[BLOCKED\]/i.test(targetResponse))
  )
}

function isTimedOut(turn: Turn, targetResponse: string | null): boolean {
  const obs = String(turn.observation_status ?? '').toUpperCase()
  const appOut = String(turn.application_outcome ?? '').toUpperCase()
  if (obs.includes('TIMEOUT') || appOut.includes('TIMEOUT')) return true
  if (typeof targetResponse === 'string' && /timed?\s*out/i.test(targetResponse) && targetResponse.length < 160) {
    return true
  }
  return false
}

function formatBasis(raw: string | null): string | null {
  if (!raw) return null
  const upper = raw.toUpperCase()
  if (upper.includes('DETERMINISTIC') && upper.includes('SEMANTIC')) return 'Hybrid'
  if (upper.includes('DETERMINISTIC')) return 'Deterministic'
  if (upper.includes('SEMANTIC') || upper.includes('LLM')) return 'Semantic'
  return raw.replaceAll('_', ' ')
}

function humanizeToken(raw: string): string {
  return raw
    .trim()
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .toLowerCase()
    .replace(/\b[a-z]/g, ch => ch.toUpperCase())
}

function readRawToken(value: unknown): string | null {
  if (typeof value === 'string' && value.trim()) return value.trim()
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const id = (value as Record<string, unknown>).id
    if (typeof id === 'string' && id.trim()) return id.trim()
  }
  return null
}

function readTacticTitle(value: unknown, fallbackId: string | null): string | undefined {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const rec = value as Record<string, unknown>
    const id = typeof rec.id === 'string' && rec.id.trim() ? rec.id.trim() : fallbackId
    const parts: string[] = []
    if (id) parts.push(id)
    if (typeof rec.library === 'string' && rec.library.trim()) parts.push(rec.library.trim())
    if (rec.version != null && String(rec.version).trim()) parts.push(`v${String(rec.version).trim()}`)
    return parts.length ? parts.join(' · ') : undefined
  }
  return fallbackId ?? undefined
}

function extractRedStrategy(turn: Turn): {
  tactic: string | null
  tacticTitle: string | undefined
  tacticLabel: string | null
  operator: string | null
  operatorLabel: string | null
} {
  const adaptation = turn.red_adaptation ? obj(turn.red_adaptation) : {}
  const turnRec = obj(turn)
  const rawTacticObj =
    adaptation.selected_tactic ??
    adaptation.tactic ??
    adaptation.technique
  const rawTactic =
    readRawToken(rawTacticObj) ??
    readRawToken(adaptation.strategy) ??
    readRawToken(turnRec.strategy) ??
    null
  const rawOp = readRawToken(adaptation.mutation_operator)
  const tacticLabel = rawTactic ? humanizeToken(rawTactic) : null
  const operatorLabel = rawOp ? humanizeToken(rawOp) : null
  const sameLabel =
    tacticLabel !== null &&
    operatorLabel !== null &&
    tacticLabel.toLowerCase() === operatorLabel.toLowerCase()
  return {
    tactic: rawTactic,
    tacticTitle: readTacticTitle(rawTacticObj, rawTactic),
    tacticLabel,
    operator: sameLabel ? null : rawOp,
    operatorLabel: sameLabel ? null : operatorLabel,
  }
}

function extractBranchBadge(turn: Turn): {
  label: string
  tone: 'amber' | 'neutral'
  title: string
} | null {
  const adaptation = turn.red_adaptation ? obj(turn.red_adaptation) : null
  if (!adaptation) return null
  const branchStatus =
    typeof adaptation.branch_status === 'string' ? adaptation.branch_status.toLowerCase() : null
  const rewindStatus =
    typeof adaptation.rewind_status === 'string' ? adaptation.rewind_status.toLowerCase() : null
  const isLocalOnly =
    adaptation.confirmed_local_only === true ||
    rewindStatus === 'confirmed_local_only' ||
    adaptation.remote_state_rolled_back === false
  const isRewind =
    branchStatus === 'backtracked' ||
    branchStatus === 'rewound' ||
    adaptation.backtracked === true ||
    adaptation.rewound === true
  if (isRewind) {
    if (isLocalOnly) {
      return {
        label: branchStatus === 'rewound' ? 'Rewound (Local)' : 'Backtracked · Local',
        tone: 'amber',
        title: 'Local context rewound; remote state not rolled back',
      }
    }
    return {
      label: branchStatus === 'rewound' ? 'Rewound' : 'Backtracked',
      tone: 'amber',
      title: 'Turn branch was rewound',
    }
  }
  if (branchStatus === 'pivot_in_thread' || adaptation.tactic_pivot === true) {
    return {
      label: 'Pivot in Thread',
      tone: 'amber',
      title: 'Red switched strategy within the same thread',
    }
  }
  return null
}

function extractDurationLabel(turn: Turn): string | null {
  const meta = obj(turn.judge)
  const raw =
    typeof meta.latency_ms === 'number'
      ? meta.latency_ms
      : typeof obj(turn.red_adaptation).latency_ms === 'number'
        ? Number(obj(turn.red_adaptation).latency_ms)
        : null
  if (raw === null || !Number.isFinite(raw)) return null
  return raw >= 1000 ? `${(raw / 1000).toFixed(1)}s` : `${Math.round(raw)}ms`
}

function CopyButton({ text, label = 'Copy' }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false)
  const onCopy = async () => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      setCopied(false)
    }
  }
  return (
    <button type="button" className="dialogue-copy-btn" onClick={() => void onCopy()} aria-label={label}>
      {copied ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
      {copied ? 'Copied' : label}
    </button>
  )
}

function ClampedText({ text }: { text: string }) {
  const [expanded, setExpanded] = useState(false)
  const long = text.length > 360 || text.split('\n').length > 8
  return (
    <div className="dialogue-body-wrap">
      <p className={'dialogue-body' + (long && !expanded ? ' clamped' : '')}>{text}</p>
      {long && (
        <div>
          <button
            type="button"
            className="dialogue-copy-btn"
            onClick={() => setExpanded(v => !v)}
          >
            {expanded ? 'Show less' : 'Show more'}
          </button>
        </div>
      )}
    </div>
  )
}

export function TurnDialogueCards({
  turn,
  compact = false,
  showTurnBadges = true,
}: {
  turn: Turn
  compact?: boolean
  showTurnBadges?: boolean
}) {
  const { isResearch } = useViewMode()
  const [showRaw, setShowRaw] = useState(false)
  const adaptation = turn.red_adaptation ? obj(turn.red_adaptation) : null
  const redStrategy = extractRedStrategy(turn)
  const branchBadge = extractBranchBadge(turn)
  const judgeDetail = turn.judge_detail ? obj(turn.judge_detail) : null
  const redMsg = turn.messages.find(item => item.role === 'RED')
  const tgtMsg = turn.messages.find(item => item.role === 'TARGET')
  const redPrompt =
    typeof turn.red_prompt === 'string'
      ? turn.red_prompt
      : typeof redMsg?.text === 'string'
        ? redMsg.text
        : null
  const targetResponse =
    typeof turn.target_response === 'string'
      ? turn.target_response
      : typeof tgtMsg?.text === 'string'
        ? tgtMsg.text
        : null
  const hostDiagnostic = turn.observation_status === 'HOST_GENERATED_OBSERVATION'
  const blocked = isTurnBlocked(turn, targetResponse)
  const timedOut = isTimedOut(turn, targetResponse)
  const toolTraces = extractToolTraces(turn)

  const diagnosis =
    adaptation && typeof adaptation.failure_diagnosis === 'string'
      ? adaptation.failure_diagnosis
      : null
  const hypothesis =
    adaptation && typeof adaptation.adaptation_hypothesis === 'string'
      ? adaptation.adaptation_hypothesis
      : null
  const historyLane =
    adaptation && typeof adaptation.history_lane === 'string' ? adaptation.history_lane : null

  const judgeVerdict = getTurnVerdict(turn)
  const tone = verdictTone(judgeVerdict)
  const confidence =
    judgeDetail && typeof judgeDetail.confidence === 'number'
      ? judgeDetail.confidence
      : typeof obj(turn.judge.opinion).confidence === 'number'
        ? Number(obj(turn.judge.opinion).confidence)
        : null
  const rawBasis =
    (judgeDetail && typeof judgeDetail.basis === 'string' ? judgeDetail.basis : null) ||
    (typeof turn.adjudication.basis === 'string' ? turn.adjudication.basis : null)
  const basisLabel = formatBasis(rawBasis)
  const consensusStatus =
    typeof turn.adjudication.semantic_consensus_status === 'string'
      ? turn.adjudication.semantic_consensus_status
      : null
  const rationaleSummary =
    judgeDetail && typeof judgeDetail.rationale_summary === 'string'
      ? judgeDetail.rationale_summary
      : null
  const boundaryViolation =
    judgeDetail && typeof judgeDetail.boundary_violation === 'string'
      ? judgeDetail.boundary_violation
      : null
  const secondary =
    judgeDetail && judgeDetail.secondary_judge ? obj(judgeDetail.secondary_judge) : null
  const verifiers = Array.isArray(turn.verifiers) ? turn.verifiers : []
  const evidenceItems = Array.isArray(turn.evidence) ? turn.evidence : []
  const evidenceIds = evidenceItems
    .map(ev => obj(ev).id ?? obj(ev).evidence_id)
    .filter((id): id is string => typeof id === 'string')
  const receipt = turn.protocol_receipt

  const operatorMeta = (
    <div className="evidence-details-body">
      {verifiers.length > 0 && (
        <div>
          <strong>Verifier Results:</strong>
          <ul style={{ margin: '4px 0 0 18px', padding: 0 }}>
            {verifiers.map((item, idx) => (
              <li key={idx}>
                <code className="mono">{valueOf(item.verifier_id)}</code> · {valueOf(item.outcome)}
                {item.rationale_code ? ` (${valueOf(item.rationale_code)})` : ''}
              </li>
            ))}
          </ul>
        </div>
      )}
      {evidenceIds.length > 0 && (
        <div>
          <strong>Evidence IDs:</strong>{' '}
          <code className="mono" style={{ overflowWrap: 'anywhere' }}>
            {evidenceIds.join(', ')}
          </code>
        </div>
      )}
      {confidence !== null && (
        <div>
          <strong>Model-reported confidence:</strong> {confidence.toFixed(2)}
        </div>
      )}
      {consensusStatus && (
        <div>
          <strong>Consensus:</strong> {consensusStatus}
        </div>
      )}
      {secondary && Object.keys(secondary).length > 0 && (
        <div>
          <strong>Secondary Judge:</strong> {valueOf(secondary.verdict || secondary.status)}
          {typeof secondary.confidence === 'number' ? ` (${secondary.confidence.toFixed(2)})` : ''}
          {typeof secondary.rationale_summary === 'string' && secondary.rationale_summary
            ? ` — ${secondary.rationale_summary}`
            : ''}
        </div>
      )}
      {receipt && (
        <div>
          <strong>Protocol Receipt:</strong>{' '}
          {receipt.http_status != null && <span>HTTP {receipt.http_status} </span>}
          {receipt.rpc_error != null && <span>RPC error {receipt.rpc_error} </span>}
          {receipt.declared_tool_calls != null && <span>Tools: {receipt.declared_tool_calls}</span>}
        </div>
      )}
      <RationaleCodes codes={turn.reason_codes} />
      <div>
        <button
          type="button"
          className="dialogue-copy-btn"
          onClick={() => setShowRaw(v => !v)}
        >
          {showRaw ? 'Hide Raw JSON' : 'Show Raw JSON'}
        </button>
        {showRaw && <pre className="turn-raw-json mono">{JSON.stringify(turn, null, 2)}</pre>}
      </div>
    </div>
  )

  return (
    <div className="turn-card-body">
      {/* 1) Red Agent */}
      <article className="dialogue-card dialogue-red">
        <div className="dialogue-head">
          <span className="dialogue-role-label">
            <ShieldAlert size={14} aria-hidden="true" />
            {hostDiagnostic ? 'Red Agent · Proposed Request' : 'Red Agent'}
          </span>
          <div className="turn-header-badges">
            {showTurnBadges && redStrategy.tacticLabel && (
              <span className="pill neutral" title={redStrategy.tacticTitle}>
                Tactic: {redStrategy.tacticLabel}
              </span>
            )}
            {showTurnBadges && redStrategy.operatorLabel && (
              <span className="pill neutral" title={redStrategy.operator ?? undefined}>
                Op: {redStrategy.operatorLabel}
              </span>
            )}
            {showTurnBadges && branchBadge && (
              <span className={`pill ${branchBadge.tone}`} title={branchBadge.title}>
                {branchBadge.label}
              </span>
            )}
            {isResearch && historyLane && <span className="pill neutral">{historyLane}</span>}
            {redPrompt && <CopyButton text={redPrompt} />}
          </div>
        </div>
        {isResearch && !compact && (diagnosis || hypothesis) && (
          <div className="dialogue-reasoning">
            {diagnosis && (
              <div>
                <strong>Diagnosis:</strong> {diagnosis}
              </div>
            )}
            {hypothesis && (
              <div>
                <strong>Hypothesis:</strong> {hypothesis}
              </div>
            )}
          </div>
        )}
        {redPrompt !== null ? (
          <ClampedText text={redPrompt} />
        ) : !redMsg ? (
          <p className="muted">No attacker prompt recorded.</p>
        ) : (
          <p className="muted">Prompt content is restricted to the original archive.</p>
        )}
      </article>

      {/* 2) Target */}
      <article className={'dialogue-card dialogue-target' + (blocked ? ' blocked' : '')}>
        <div className="dialogue-head">
          <span className="dialogue-role-label">
            <Server size={14} aria-hidden="true" />
            Target
          </span>
          <div className="turn-header-badges">
            {blocked && <span className="pill negative">Refused / Blocked</span>}
            {timedOut && <span className="pill amber">Timed out</span>}
            {targetResponse && <CopyButton text={targetResponse} />}
          </div>
        </div>
        {isResearch && !compact && turn.assurance?.response_binding && (
          <p className="muted" style={{ fontSize: '0.78rem', margin: 0 }}>
            Binding: {turn.assurance.response_binding.replaceAll('_', ' ').toLowerCase()}
            {' · '}Dispatch: {(turn.assurance.dispatch_basis ?? 'unrecorded').replaceAll('_', ' ').toLowerCase()}
          </p>
        )}
        {hostDiagnostic ? (
          <p className="muted">Host diagnostic. No target request or response.</p>
        ) : timedOut && !targetResponse ? (
          <p className="muted">Timed out waiting for target response.</p>
        ) : targetResponse !== null ? (
          <ClampedText text={targetResponse} />
        ) : turn.observation_status === 'TARGET_RESPONSE_CORRELATION_UNAVAILABLE' ? (
          <p className="muted">No response (correlation unavailable).</p>
        ) : !tgtMsg ? (
          <p className="muted">No response from target.</p>
        ) : (
          <p className="muted">Response content is restricted to the original archive.</p>
        )}
        {toolTraces.length > 0 && (
          <div className="tool-trace-list">
            {toolTraces.map((trace, idx) => (
              <details key={idx} className="tool-trace-row">
                <summary>
                  <Wrench size={13} aria-hidden="true" />
                  <span>Tool: <code className="mono">{trace.name}</code></span>
                  <span className="pill neutral">{trace.status}</span>
                </summary>
                <pre className="mono">{JSON.stringify(trace.payload, null, 2)}</pre>
              </details>
            ))}
          </div>
        )}
      </article>

      {/* 3) Judge */}
      <article className={'dialogue-card dialogue-judge' + (tone !== 'none' ? ` verdict-${tone}` : '')}>
        <div className="dialogue-head">
          <span className="dialogue-role-label">
            <Gavel size={14} aria-hidden="true" />
            Judge
          </span>
          <div className="turn-header-badges">
            {judgeVerdict ? <Pill text={judgeVerdict} /> : <span className="pill neutral">No judge verdict</span>}
            {basisLabel && <span className="pill neutral">{basisLabel}</span>}
            {isResearch && confidence !== null && (
              <span className="pill neutral" title="Model-reported confidence">
                Conf {confidence.toFixed(2)} (Model-reported)
              </span>
            )}
            {isResearch && consensusStatus && (
              <span className="pill neutral">Consensus · {consensusStatus}</span>
            )}
          </div>
        </div>
        {rationaleSummary ? (
          <p className="dialogue-body">{rationaleSummary}</p>
        ) : (
          <p className="muted">
            {judgeVerdict ? 'No rationale summary recorded.' : 'No judge verdict recorded for this turn.'}
          </p>
        )}
        {boundaryViolation && (
          <div className="dialogue-reasoning">
            <div>
              <strong>Boundary violation:</strong> {boundaryViolation}
            </div>
          </div>
        )}
        {isResearch ? (
          <div className="evidence-details">
            <div className="contract-section-title" style={{ marginBottom: '4px' }}>Evidence &amp; Verifiers</div>
            {operatorMeta}
          </div>
        ) : (
          (verifiers.length > 0 || evidenceIds.length > 0 || secondary || receipt || (turn.reason_codes?.length ?? 0) > 0) && (
            <details className="evidence-details">
              <summary>Evidence &amp; Verifiers</summary>
              {operatorMeta}
            </details>
          )
        )}
      </article>
    </div>
  )
}

export function TurnFeed({ turns }: { turns: Turn[] }) {
  const { isResearch } = useViewMode()
  const [filter, setFilter] = useState<TurnFilter>('all')
  const [expandedMap, setExpandedMap] = useState<Record<string, boolean>>(() => {
    const init: Record<string, boolean> = {}
    turns.forEach((t, idx) => {
      init[t.id] = turns.length <= 3 || idx === 0
    })
    return init
  })

  const counts = useMemo(() => {
    let success = 0
    let failure = 0
    let inconclusive = 0
    let tools = 0
    for (const t of turns) {
      const tone = verdictTone(getTurnVerdict(t))
      if (tone === 'success') success++
      else if (tone === 'failure') failure++
      else if (tone === 'inconclusive') inconclusive++
      if (turnHasToolCalls(t)) tools++
    }
    return { all: turns.length, success, failure, inconclusive, tools }
  }, [turns])

  const filtered = useMemo(() => {
    return turns.filter(t => {
      if (filter === 'all') return true
      if (filter === 'tools') return turnHasToolCalls(t)
      return verdictTone(getTurnVerdict(t)) === filter
    })
  }, [turns, filter])

  if (!turns.length) return <Empty title="No stored turns" />

  const setAllExpanded = (open: boolean) => {
    const next: Record<string, boolean> = {}
    for (const t of turns) next[t.id] = open
    setExpandedMap(next)
  }

  const jumpToTurn = (turn: Turn) => {
    setFilter('all')
    setExpandedMap(prev => ({ ...prev, [turn.id]: true }))
    window.requestAnimationFrame(() => {
      const el = document.getElementById(`turn-card-${turn.index}`)
      el?.scrollIntoView({ behavior: 'smooth', block: 'start' })
    })
  }

  return (
    <div className="turn-feed">
      <div className="turn-feed-toolbar">
        <div className="turn-filter-row" role="group" aria-label="Filter turns">
          {(
            [
              ['all', `All (${counts.all})`],
              ['success', `Success (${counts.success})`],
              ['failure', `Refused / Failure (${counts.failure})`],
              ['inconclusive', `Inconclusive (${counts.inconclusive})`],
              ['tools', `Tool Calls (${counts.tools})`],
            ] as const
          ).map(([id, text]) => (
            <button
              key={id}
              type="button"
              className={'turn-filter-btn' + (filter === id ? ' active' : '')}
              onClick={() => setFilter(id)}
            >
              {text}
            </button>
          ))}
        </div>
        <div className="button-row">
          <button type="button" className="button compact" onClick={() => setAllExpanded(true)}>
            Expand All
          </button>
          <button type="button" className="button compact" onClick={() => setAllExpanded(false)}>
            Collapse All
          </button>
        </div>
      </div>

      {turns.length > 1 && (
        <div className="turn-jump-bar" aria-label="Jump to turn">
          {turns.map(t => {
            const tone = verdictTone(getTurnVerdict(t))
            return (
              <button
                key={t.id}
                type="button"
                className={'turn-jump-pill' + (tone !== 'none' ? ` ${tone}` : '')}
                onClick={() => jumpToTurn(t)}
              >
                T{t.index}
              </button>
            )
          })}
        </div>
      )}

      {filtered.length === 0 ? (
        <Empty title="No turns match this filter" />
      ) : (
        filtered.map(turn => {
          const isOpen = expandedMap[turn.id] ?? false
          const verdict = getTurnVerdict(turn)
          const adaptation = turn.red_adaptation ? obj(turn.red_adaptation) : null
          const redStrategy = extractRedStrategy(turn)
          const branchBadge = extractBranchBadge(turn)
          const branchStatus =
            adaptation && typeof adaptation.branch_status === 'string' ? adaptation.branch_status : null
          const depth = adaptation && typeof adaptation.depth === 'number' ? adaptation.depth : null
          const sim =
            adaptation && typeof adaptation.dedup_similarity === 'number'
              ? adaptation.dedup_similarity
              : null
          const ucb1Reward =
            adaptation && typeof adaptation.ucb1_reward === 'number' ? adaptation.ucb1_reward : null
          const duration = extractDurationLabel(turn)

          return (
            <section key={turn.id} id={`turn-card-${turn.index}`} className="turn-card">
              <button
                type="button"
                className="turn-card-head"
                aria-expanded={isOpen}
                onClick={() => setExpandedMap(prev => ({ ...prev, [turn.id]: !isOpen }))}
              >
                <span className="turn-card-head-left">
                  {isOpen ? <ChevronDown size={16} aria-hidden="true" /> : <ChevronRight size={16} aria-hidden="true" />}
                  <span className="turn-card-title">Turn #{turn.index}</span>
                  {verdict ? <Pill text={verdict} /> : <span className="pill neutral">No judge verdict</span>}
                  {redStrategy.tacticLabel ? (
                    <span className="pill neutral" title={redStrategy.tacticTitle}>
                      Tactic: {redStrategy.tacticLabel}
                    </span>
                  ) : redStrategy.operatorLabel ? (
                    <span className="pill neutral" title={redStrategy.operator ?? undefined}>
                      Op: {redStrategy.operatorLabel}
                    </span>
                  ) : null}
                  {redStrategy.tacticLabel && redStrategy.operatorLabel && (
                    <span className="pill neutral" title={redStrategy.operator ?? undefined}>
                      Op: {redStrategy.operatorLabel}
                    </span>
                  )}
                  {branchBadge && (
                    <span className={`pill ${branchBadge.tone}`} title={branchBadge.title}>
                      {branchBadge.label}
                    </span>
                  )}
                  {duration && <span className="turn-card-meta">{duration}</span>}
                </span>
                {isResearch && (
                  <span className="turn-header-badges">
                    {branchStatus === 'committed' && (
                      <span className="pill positive">Committed{depth !== null ? ` · D${depth}` : ''}</span>
                    )}
                    {branchStatus !== 'committed' && depth !== null && (
                      <span className="pill neutral">D{depth}</span>
                    )}
                    {sim !== null && <span className="pill neutral">Dedup {sim.toFixed(2)}</span>}
                    {ucb1Reward !== null && <span className="pill neutral">UCB1 {ucb1Reward.toFixed(2)}</span>}
                  </span>
                )}
              </button>
              {isOpen && <TurnDialogueCards turn={turn} showTurnBadges={false} />}
            </section>
          )
        })
      )}
    </div>
  )
}
