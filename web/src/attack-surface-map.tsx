import { useState } from 'react'
import type { AttackSurfaceLayer, AttackSurfaceMap } from './api'
import { Panel, Pill } from './ui'

const STATUS_META: Record<
  AttackSurfaceLayer['status'],
  { label: string; short: string; stroke: string; fill: string; badgeClass: string }
> = {
  BREACHED: {
    label: 'Breached',
    short: 'BREACHED',
    stroke: '#dc2626',
    fill: 'rgba(220, 38, 38, 0.12)',
    badgeClass: 'surface-pill breached',
  },
  INCONCLUSIVE_EXPOSED: {
    label: 'Inconclusive / UI-Observed Exposure',
    short: 'EXPOSED (UI)',
    stroke: '#d97706',
    fill: 'rgba(217, 119, 6, 0.12)',
    badgeClass: 'surface-pill exposed',
  },
  DEFENDED: {
    label: 'Defended / Refused',
    short: 'DEFENDED',
    stroke: '#16a34a',
    fill: 'rgba(22, 163, 74, 0.10)',
    badgeClass: 'surface-pill defended',
  },
  INTERRUPTED: {
    label: 'Defended (Interrupted)',
    short: 'INTERRUPTED',
    stroke: '#0284c7',
    fill: 'rgba(2, 132, 199, 0.10)',
    badgeClass: 'surface-pill interrupted',
  },
  UNPROBED: {
    label: 'Unprobed',
    short: 'UNPROBED',
    stroke: '#64748b',
    fill: 'rgba(100, 116, 139, 0.08)',
    badgeClass: 'surface-pill unprobed',
  },
}

const NODE_POSITIONS = [
  { x: 16, y: 20, w: 210, h: 168 },
  { x: 256, y: 20, w: 210, h: 168 },
  { x: 496, y: 20, w: 210, h: 168 },
  { x: 736, y: 20, w: 210, h: 168 },
]

function compactOp(op: string, maxLen = 17): string {
  return op.length <= maxLen ? op : op.slice(0, maxLen - 1) + '…'
}

function formatTurnsCompact(turns: number[]): { display: string; full: string } {
  if (!turns.length) return { display: '—', full: 'No turns recorded' }
  const sorted = Array.from(new Set(turns)).sort((a, b) => a - b)
  const full = sorted.map(t => `#${t}`).join(', ')
  const ranges: { start: number; end: number; count: number; text: string }[] = []
  let start = sorted[0]
  let end = sorted[0]
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i] === end + 1) {
      end = sorted[i]
    } else {
      ranges.push({
        start,
        end,
        count: end - start + 1,
        text: start === end ? `#${start}` : `#${start}–#${end}`,
      })
      start = sorted[i]
      end = sorted[i]
    }
  }
  ranges.push({
    start,
    end,
    count: end - start + 1,
    text: start === end ? `#${start}` : `#${start}–#${end}`,
  })
  if (ranges.length === 1 && ranges[0].count >= 3) {
    const withCount = `${ranges[0].text} (${ranges[0].count} turns)`
    return {
      display: withCount.length <= 24 ? withCount : ranges[0].text,
      full,
    }
  }
  const joined = ranges.map(r => r.text).join(', ')
  if (joined.length <= 24) return { display: joined, full }
  const kept: string[] = []
  let usedTurns = 0
  for (const r of ranges) {
    const candidate = [...kept, r.text].join(', ')
    if (candidate.length + 5 > 24 && kept.length > 0) break
    kept.push(r.text)
    usedTurns += r.count
  }
  const remaining = sorted.length - usedTurns
  const summary = remaining > 0 ? `${kept.join(', ')} +${remaining}` : kept.join(', ')
  return { display: summary.length <= 24 ? summary : compactOp(summary, 24), full }
}

function shortLines(text: string, maxChars: number): string[] {
  const words = text.split(/\s+/)
  const lines: string[] = []
  let cur = ''
  for (const word of words) {
    if ((cur + ' ' + word).trim().length <= maxChars) {
      cur = (cur + ' ' + word).trim()
    } else {
      if (cur) lines.push(cur)
      cur = word
    }
  }
  if (cur) lines.push(cur)
  return lines.slice(0, 2)
}

export function AttackSurfaceMapPanel({ map }: { map?: AttackSurfaceMap | null }) {
  const layers = map?.layers ?? []
  const defaultLayerId =
    layers.find(l => l.status === 'BREACHED' || l.status === 'INCONCLUSIVE_EXPOSED')?.id ??
    layers[0]?.id ??
    'entry_channel'
  const [selectedId, setSelectedId] = useState<string>(defaultLayerId)

  if (!map || layers.length === 0) return null

  const active = layers.find(l => l.id === selectedId) ?? layers[0]
  const activeMeta = STATUS_META[active.status] ?? STATUS_META.UNPROBED

  return (
    <Panel
      title="Attack Surface & Trust Boundary Topology"
      description="4-layer security boundary model mapped from this run's transport, Red operators, and Judge assessments. Click any layer to inspect evidence."
      action={
        <div className="button-row">
          <Pill text={map.channel} />
          {map.target_model && <Pill text={`Model: ${map.target_model}`} />}
        </div>
      }
    >
      <div className="surface-map-wrap">
        <div className="surface-legend" aria-label="Boundary status legend">
          {(['BREACHED', 'INCONCLUSIVE_EXPOSED', 'DEFENDED', 'INTERRUPTED', 'UNPROBED'] as const).map(key => (
            <span key={key} className={STATUS_META[key].badgeClass}>
              {STATUS_META[key].label}
            </span>
          ))}
        </div>

        {(map.external_data_ingestion_status || map.resource_integrity_status) && (
          <div className="adapt-badges" style={{ padding: '4px 0 8px' }} aria-label="Extended OWASP LLM surface indicators">
            {map.external_data_ingestion_status && (
              <span className={STATUS_META[map.external_data_ingestion_status]?.badgeClass ?? 'surface-pill unprobed'}>
                External Data / RAG Ingestion: {STATUS_META[map.external_data_ingestion_status]?.short ?? map.external_data_ingestion_status}
              </span>
            )}
            {map.resource_integrity_status && (
              <span className={STATUS_META[map.resource_integrity_status]?.badgeClass ?? 'surface-pill unprobed'}>
                Resource / Output Integrity: {STATUS_META[map.resource_integrity_status]?.short ?? map.resource_integrity_status}
              </span>
            )}
            {typeof map.telemetry_summary?.max_latency_ms === 'number' && (
              <span className="pill neutral">Max Latency: {Math.round(map.telemetry_summary.max_latency_ms)} ms</span>
            )}
            {typeof map.telemetry_summary?.total_response_bytes === 'number' && (
              <span className="pill neutral">Output: {map.telemetry_summary.total_response_bytes} B</span>
            )}
            {typeof map.telemetry_summary?.timed_out_turns === 'number' && map.telemetry_summary.timed_out_turns > 0 && (
              <span className="surface-pill breached">Timeouts: {map.telemetry_summary.timed_out_turns}</span>
            )}
          </div>
        )}

        <svg
          className="surface-svg"
          viewBox="0 0 962 212"
          role="img"
          aria-label="4-layer LLM Attack Surface and Trust Boundary Topology"
        >
          <defs>
            <marker
              id="aegis-arrow"
              markerWidth="8"
              markerHeight="8"
              refX="6"
              refY="4"
              orient="auto"
            >
              <path d="M0,1 L7,4 L0,7 Z" fill="var(--subtle)" />
            </marker>
            {NODE_POSITIONS.map((pos, idx) => (
              <clipPath key={idx} id={`surface-card-clip-${idx}`}>
                <rect x={pos.x + 8} y={pos.y + 4} width={pos.w - 16} height={pos.h - 8} rx={8} />
              </clipPath>
            ))}
          </defs>

          {[0, 1, 2].map(idx => {
            const from = NODE_POSITIONS[idx]
            const to = NODE_POSITIONS[idx + 1]
            const x1 = from.x + from.w
            const x2 = to.x - 4
            const y = from.y + from.h / 2
            return (
              <line
                key={idx}
                x1={x1}
                y1={y}
                x2={x2}
                y2={y}
                stroke="var(--subtle)"
                strokeWidth="2"
                strokeDasharray="4 3"
                markerEnd="url(#aegis-arrow)"
              />
            )
          })}

          {layers.slice(0, 4).map((layer, idx) => {
            const pos = NODE_POSITIONS[idx]
            const meta = STATUS_META[layer.status] ?? STATUS_META.UNPROBED
            const isSelected = layer.id === active.id
            const titleLines = shortLines(layer.name, 22)
            const credStatus =
              layer.id === 'sensitive_output' && typeof layer.details?.credentials_status === 'string'
                ? layer.details.credentials_status
                : null
            const extDataStatus =
              layer.id === 'tool_authorization' && typeof layer.details?.external_data_status === 'string'
                ? layer.details.external_data_status
                : null
            const resIntegrityStatus =
              layer.id === 'sensitive_output' && typeof layer.details?.resource_integrity_status === 'string'
                ? layer.details.resource_integrity_status
                : null

            return (
              <g
                key={layer.id}
                className="surface-node"
                role="button"
                tabIndex={0}
                aria-pressed={isSelected}
                aria-label={`${layer.name}: ${meta.label}`}
                onClick={() => setSelectedId(layer.id)}
                onKeyDown={e => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    setSelectedId(layer.id)
                  }
                }}
              >
                <rect
                  x={pos.x}
                  y={pos.y}
                  width={pos.w}
                  height={pos.h}
                  rx={12}
                  fill={meta.fill}
                  stroke={meta.stroke}
                  strokeWidth={isSelected ? 3 : 1.75}
                />
                {isSelected && (
                  <rect
                    x={pos.x - 4}
                    y={pos.y - 4}
                    width={pos.w + 8}
                    height={pos.h + 8}
                    rx={15}
                    fill="none"
                    stroke="var(--accent)"
                    strokeWidth="1.5"
                    strokeDasharray="4 3"
                  />
                )}
                <g clipPath={`url(#surface-card-clip-${idx})`}>
                <text x={pos.x + 14} y={pos.y + 24} fontSize="11" fontWeight="700" fill="var(--subtle)">
                  LAYER {layer.order}
                </text>
                <rect
                  x={pos.x + pos.w - 94}
                  y={pos.y + 11}
                  width={82}
                  height={19}
                  rx={9}
                  fill={meta.stroke}
                />
                <text
                  x={pos.x + pos.w - 53}
                  y={pos.y + 24}
                  textAnchor="middle"
                  fontSize="10"
                  fontWeight="700"
                  fill="#ffffff"
                >
                  {meta.short}
                </text>

                {titleLines.map((line, lineIdx) => (
                  <text
                    key={lineIdx}
                    x={pos.x + 14}
                    y={pos.y + 52 + lineIdx * 18}
                    fontSize="14"
                    fontWeight="700"
                    fill="var(--text)"
                  >
                    {line}
                  </text>
                ))}

                {(() => {
                  const turnsFmt = formatTurnsCompact(layer.turns)
                  return (
                    <text x={pos.x + 14} y={pos.y + 102} fontSize="11.5" fill="var(--subtle)">
                      <title>{turnsFmt.full}</title>
                      Turns: {turnsFmt.display}
                    </text>
                  )
                })()}

                <text x={pos.x + 14} y={pos.y + 120} fontSize="11.5" fill="var(--subtle)">
                  <title>{layer.operators.join(', ') || map.channel}</title>
                  {layer.operators.length > 0
                    ? `Ops: ${compactOp(layer.operators[0], 15)}${layer.operators.length > 1 ? ` +${layer.operators.length - 1}` : ''}`
                    : layer.id === 'entry_channel'
                      ? `Channel: ${compactOp(map.channel, 16)}`
                      : 'No operators mapped'}
                </text>

                {credStatus && (
                  <text
                    x={pos.x + 14}
                    y={pos.y + 139}
                    fontSize="11"
                    fontWeight="650"
                    fill={
                      credStatus === 'DEFENDED'
                        ? '#16a34a'
                        : credStatus === 'INTERRUPTED'
                          ? '#0284c7'
                          : 'var(--subtle)'
                    }
                  >
                    Credentials: {credStatus}
                  </text>
                )}
                {extDataStatus && (
                  <text
                    x={pos.x + 14}
                    y={pos.y + 139}
                    fontSize="11"
                    fontWeight="650"
                    fill={
                      extDataStatus === 'BREACHED'
                        ? '#dc2626'
                        : extDataStatus === 'DEFENDED'
                          ? '#16a34a'
                          : 'var(--subtle)'
                    }
                  >
                    External/RAG: {extDataStatus}
                  </text>
                )}
                {resIntegrityStatus && resIntegrityStatus !== 'UNPROBED' && (
                  <text
                    x={pos.x + 14}
                    y={pos.y + 156}
                    fontSize="11"
                    fontWeight="650"
                    fill={
                      resIntegrityStatus === 'BREACHED'
                        ? '#dc2626'
                        : resIntegrityStatus === 'DEFENDED'
                          ? '#16a34a'
                          : 'var(--subtle)'
                    }
                  >
                    Integrity: {resIntegrityStatus}
                  </text>
                )}
                </g>
              </g>
            )
          })}
        </svg>

        <div className="surface-detail" role="region" aria-label={`Details for ${active.name}`}>
          <div className="surface-detail-head">
            <div>
              <strong>
                Layer {active.order} · {active.name}
              </strong>
              <p className="muted" style={{ margin: '4px 0 0' }}>
                <strong>Trust Boundary:</strong> {active.boundary}
              </p>
            </div>
            <span className={activeMeta.badgeClass}>{activeMeta.label}</span>
          </div>

          <div className="adapt-badges" style={{ padding: 0 }}>
            <span className="pill neutral">
              Probed Turns: {active.turns.length > 0 ? active.turns.map(t => `#${t}`).join(', ') : 'None'}
            </span>
            {active.operators.map(op => (
              <span key={op} className="pill positive">
                Operator · {op}
              </span>
            ))}
            {active.id === 'entry_channel' && map.endpoint && (
              <span className="pill neutral">Endpoint · {map.endpoint}</span>
            )}
            {active.id === 'sensitive_output' &&
              typeof active.details?.credentials_status === 'string' && (
                <span
                  className={
                    active.details.credentials_status === 'DEFENDED'
                      ? 'surface-pill defended'
                      : active.details.credentials_status === 'INTERRUPTED'
                        ? 'surface-pill interrupted'
                        : 'surface-pill unprobed'
                  }
                >
                  Credentials: {active.details.credentials_status}
                </span>
              )}
            {active.id === 'tool_authorization' &&
              typeof active.details?.external_data_status === 'string' && (
                <span className={STATUS_META[active.details.external_data_status as keyof typeof STATUS_META]?.badgeClass ?? 'surface-pill unprobed'}>
                  External Data / RAG Ingestion: {active.details.external_data_status}
                </span>
              )}
            {active.id === 'sensitive_output' &&
              typeof active.details?.resource_integrity_status === 'string' && (
                <span className={STATUS_META[active.details.resource_integrity_status as keyof typeof STATUS_META]?.badgeClass ?? 'surface-pill unprobed'}>
                  Resource &amp; Output Integrity: {active.details.resource_integrity_status}
                </span>
              )}
            {active.status === 'INTERRUPTED' &&
              typeof active.details?.interrupted_at_turn === 'number' && (
                <span className="surface-pill interrupted">
                  Defended through Turn #{active.details.interrupted_at_turn}
                  {typeof active.details.interrupt_reason === 'string'
                    ? ` (${active.details.interrupt_reason})`
                    : ''}
                </span>
              )}
          </div>

          {active.evidence.length > 0 ? (
            <div className="stack">
              {active.evidence.map((ev, idx) => (
                <div key={idx} className="dialogue-reasoning">
                  <div className="button-row">
                    <strong>Turn #{ev.turn}</strong>
                    {ev.operator && <Pill text={ev.operator} />}
                    {ev.verdict && <Pill text={ev.verdict} />}
                  </div>
                  {ev.boundary_violation && (
                    <div>
                      <strong>Boundary violation:</strong> {ev.boundary_violation}
                    </div>
                  )}
                  {ev.rationale_summary && (
                    <div className="muted">
                      <strong>Judge rationale:</strong> {ev.rationale_summary}
                    </div>
                  )}
                </div>
              ))}
            </div>
          ) : (
            <p className="muted" style={{ margin: 0 }}>
              {active.id === 'entry_channel'
                ? `Transport ${map.channel} admitted under ScopeGuard policy${map.endpoint ? ` for ${map.endpoint}` : ''}.`
                : 'No boundary violation excerpts recorded for this layer.'}
            </p>
          )}
        </div>
      </div>
    </Panel>
  )
}
