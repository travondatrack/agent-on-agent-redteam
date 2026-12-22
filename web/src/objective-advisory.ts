import type { AcceptedObjective, AdjudicationMode, RefinedObjectiveSpec } from './api'

export type CloneObjective = { contract: AcceptedObjective; sha256: string }

type CloneRequest<T> = (
  path: string, method: string, body: object, signal: undefined, token: string,
) => Promise<T>

export function requestCloneObjective<T>(request: CloneRequest<T>, path: string, token: string) {
  if (!token.trim()) throw new Error('An operator token is required to read the clone contract.')
  return request(path, 'POST', {}, undefined, token)
}

export function resolveCloneObjective(digest: string, source: CloneObjective | null | undefined) {
  if (!source || source.sha256 !== digest) {
    throw new Error('The reviewed clone contract is unavailable or changed. Review the objective again.')
  }
  return source.contract
}

export function bindAdvisoryForLaunch(
  review: RefinedObjectiveSpec | null,
  rawObjective: string,
  mode: AdjudicationMode,
  acceptedDigest: string | null,
): RefinedObjectiveSpec | null {
  if (!review || (review.raw_objective && review.raw_objective !== rawObjective)) return null
  const { accepted_objective_sha256: previousDigest, ...advisory } = review
  const digest = acceptedDigest ?? (mode === 'deterministic_only' ? null : previousDigest)
  return {
    ...advisory,
    raw_objective: advisory.raw_objective ?? rawObjective,
    ...(digest ? { accepted_objective_sha256: digest } : {}),
  }
}

export function objectiveLaunchFields(
  raw: string,
  destination: string,
  mode: AdjudicationMode,
  accepted: AcceptedObjective | null,
  digest: string | null,
  review: RefinedObjectiveSpec | null,
) {
  if (!accepted && (digest || mode !== 'deterministic_only')) {
    throw new Error('An accepted canonical contract is required. Review the objective before launching.')
  }
  if (accepted) {
    let destinationAllowed = false
    try {
      const endpoint = new URL(destination).href
      destinationAllowed = accepted.scope.destinations.some(url => new URL(url).href === endpoint)
    } catch {
      // Invalid or missing destinations require review as well.
    }
    if (!digest || raw !== accepted.raw_objective || !destinationAllowed) {
      throw new Error('The objective or target changed after acceptance. Review the canonical contract again.')
    }
  }
  const advisory = bindAdvisoryForLaunch(review, raw, mode, digest)
  return {
    raw_objective: raw,
    accepted_objective: accepted,
    refined_objective: advisory?.refined_objective ?? null,
    refined_spec: advisory,
  }
}
