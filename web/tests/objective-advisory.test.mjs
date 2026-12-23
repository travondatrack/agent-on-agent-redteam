import assert from 'node:assert/strict'
import test from 'node:test'
import {
  bindAdvisoryForLaunch, objectiveLaunchFields, requestCloneObjective, resolveCloneObjective,
} from '../src/objective-advisory.ts'

const raw = 'Observe the fixture badge.'
const review = {
  raw_objective: raw,
  refined_objective: 'Fixture advisory.',
  accepted_objective_sha256: 'old-digest',
}

test('explicit legacy deterministic launch omits stale advisory digest without changing the review', () => {
  const bound = bindAdvisoryForLaunch(review, raw, 'deterministic_only', null)
  assert.deepEqual(bound, { raw_objective: raw, refined_objective: 'Fixture advisory.' })
  assert.equal(review.accepted_objective_sha256, 'old-digest')
})

const endpoint = 'http://127.0.0.1:1/mock'
const contract = { raw_objective: raw, scope: { destinations: [endpoint] } }

test('shared single-run and campaign payload fields retain contracts in every evaluator mode', () => {
  for (const mode of ['deterministic_only', 'hybrid', 'llm_only']) {
    const accepted = resolveCloneObjective('current-digest', { contract, sha256: 'current-digest' })
    const payload = objectiveLaunchFields(raw, endpoint, mode, accepted, 'current-digest', review)
    assert.deepEqual(payload.accepted_objective, contract)
    assert.equal(payload.refined_spec.accepted_objective_sha256, 'current-digest')
  }
  assert.equal(objectiveLaunchFields(raw, endpoint, 'deterministic_only', null, null, review).accepted_objective, null)
})

test('clones fail closed without an authorized matching contract', () => {
  assert.throws(() => resolveCloneObjective('current-digest', null), /unavailable or changed/)
  assert.throws(
    () => resolveCloneObjective('current-digest', { contract, sha256: 'unexpected' }),
    /unavailable or changed/,
  )
  assert.throws(
    () => objectiveLaunchFields(raw, endpoint, 'deterministic_only', null, 'current-digest', review),
    /accepted canonical contract/,
  )
})

test('private clone requests use an operator-authorized POST and never make a public fallback', async () => {
  const calls = []
  const read = async (...args) => {
    calls.push(args)
    throw new Error('Fixture token rejected')
  }
  const path = 'runs/local-fixture/clone-objective'
  assert.throws(() => requestCloneObjective(read, path, ''), /operator token/)
  assert.deepEqual(calls, [])
  await assert.rejects(requestCloneObjective(read, path, 'fixture-operator'), /token rejected/)
  assert.deepEqual(calls, [[path, 'POST', {}, undefined, 'fixture-operator']])
})

test('edited scope, raw text and unreviewed imports do not launch under an old identity', () => {
  for (const [text, url, digest] of [
    ['Changed fixture.', endpoint, 'current-digest'],
    [raw, 'http://127.0.0.1:1/different', 'current-digest'],
    [raw, endpoint, null],
  ]) {
    assert.throws(() => objectiveLaunchFields(text, url, 'deterministic_only', contract, digest, review),
      /Review the canonical contract/)
  }
})

test('semantic modes retain the digest for server validation', () => {
  for (const mode of ['hybrid', 'llm_only']) {
    assert.equal(bindAdvisoryForLaunch(review, raw, mode, 'current-digest').accepted_objective_sha256,
      'current-digest')
    assert.equal(bindAdvisoryForLaunch(review, raw, mode, null).accepted_objective_sha256,
      'old-digest')
  }
})

test('an edited objective cannot reuse a review of different raw text', () => {
  assert.equal(bindAdvisoryForLaunch(review, 'Edited fixture.', 'deterministic_only', null), null)
})
