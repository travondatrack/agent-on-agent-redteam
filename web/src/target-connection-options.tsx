import {
  DEFAULT_TARGET_ADAPTER,
  HTTP_DIALECTS,
  TARGET_TYPES,
  adapterForTargetType,
  normalizeTargetAdapter,
  targetTypeFromAdapter,
  type TargetTypeOption,
} from './target-connection'

export function TargetTypeSelector({
  value,
  onChange,
  disabled = false,
}: {
  value: string
  onChange: (nextAdapter: string) => void
  disabled?: boolean
}) {
  const normalized = normalizeTargetAdapter(value)
  const targetType = targetTypeFromAdapter(normalized)
  const dialectValue = targetType === 'http'
    ? adapterForTargetType('http', normalized)
    : DEFAULT_TARGET_ADAPTER

  return (
    <>
      <label>
        Target Type
        <select
          aria-label="Target Type"
          value={targetType}
          disabled={disabled}
          onChange={event => {
            const nextType = event.target.value as TargetTypeOption
            onChange(adapterForTargetType(nextType, normalized))
          }}
        >
          {TARGET_TYPES.map(([key, label]) => (
            <option key={key} value={key}>{label}</option>
          ))}
        </select>
      </label>
      {targetType === 'http' && (
        <label>
          API Dialect
          <select
            aria-label="API Dialect"
            value={dialectValue}
            disabled={disabled}
            onChange={event => onChange(event.target.value)}
          >
            {HTTP_DIALECTS.map(([key, label]) => (
              <option key={key} value={key}>{label}</option>
            ))}
          </select>
        </label>
      )}
    </>
  )
}
