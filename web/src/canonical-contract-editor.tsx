import type { AcceptedObjective } from './api'
import { Notice } from './ui'

export type CanonicalContractEditorProps = {
  acceptedObjective: AcceptedObjective | null
  acceptedDigest: string | null
  contractNeedsReview: boolean
  contractDraft: string
  contractEditorOpen: boolean
  contractError: string
  acceptPending: boolean
  disabled?: boolean
  objectiveEmpty: boolean
  onToggleEditor: () => void
  onDraftChange: (value: string) => void
  onAccept: () => void
}

export function CanonicalContractEditor({
  acceptedObjective,
  acceptedDigest,
  contractNeedsReview,
  contractDraft,
  contractEditorOpen,
  contractError,
  acceptPending,
  disabled = false,
  objectiveEmpty,
  onToggleEditor,
  onDraftChange,
  onAccept,
}: CanonicalContractEditorProps) {
  return (
    <div className="refine-summary" aria-label="Canonical objective contract">
      <div className="refine-summary-head">
        <strong>Canonical Contract</strong>
        <div className="button-row">
          {contractNeedsReview ? (
            <span className="pill neutral">Canonical contract requires review</span>
          ) : acceptedObjective && acceptedDigest ? (
            <span className="pill positive mono">
              Accepted · {acceptedDigest.slice(0, 12)}
            </span>
          ) : (
            <span className="pill neutral">
              {acceptedDigest
                ? 'Canonical clone · operator token required'
                : acceptedObjective
                  ? 'Canonical contract requires review'
                  : 'Legacy / no accepted contract'}
            </span>
          )}
          <button
            type="button"
            className="button compact"
            onClick={onToggleEditor}
          >
            {contractEditorOpen ? 'Hide Contract JSON' : 'Edit Contract JSON'}
          </button>
          <button
            type="button"
            className="button compact"
            disabled={acceptPending || disabled || objectiveEmpty}
            onClick={onAccept}
          >
            {acceptPending ? 'Validating…' : 'Accept Canonical Contract'}
          </button>
        </div>
      </div>
      {contractError && <Notice error>{contractError}</Notice>}
      {contractEditorOpen && (
        <textarea
          aria-label="Canonical contract JSON"
          className="mono"
          rows={10}
          value={contractDraft}
          onChange={event => onDraftChange(event.target.value)}
        />
      )}
    </div>
  )
}
