# Platform Architecture

## Components

```text
FastAPI
   |
   v
Services / Repositories ------> PostgreSQL
   |
   +-- create committed run
   v
Celery / Redis
   |
   v
RunOrchestrator
   +-- RedAgentProtocol
   +-- TargetSession registry
   +-- EvaluationPipelineProtocol
   +-- ScopeGuard / ScopedHttpClient
   +-- BudgetGuard
   +-- TelemetryRecorder
```

HTTP routes contain serialization and dependency wiring only. Services validate references,
configuration immutability, idempotency, cancellation, and retry semantics. Repositories own
SQLAlchemy queries. PostgreSQL is the durable source of truth; Redis carries Celery messages only
and does not hold the only copy of experiment data. Celery's result backend is disabled because
run state and evidence are read from PostgreSQL.

## Database and migrations

The platform uses synchronous SQLAlchemy 2 sessions. Each API request and Celery task receives
its own session. The engine enables connection pre-ping and bounded pooling outside SQLite test
fixtures. Schema changes are managed through Alembic:

```bash
alembic upgrade head
alembic current
```

The initial revision creates scenarios, targets and scope policies, campaigns and runs, ordered
turns and messages, memories, tool traces, telemetry events, judgements, and verifier results.
Foreign keys use restrictive deletion, and campaigns are archived instead of deleting evidence.

## Run lifecycle

A campaign stores experiment configuration and has a separate `DRAFT`, `ACTIVE`, or `ARCHIVED`
lifecycle. A run progresses through centrally validated states:

```text
QUEUED -> RUNNING -> terminal
                 \-> CANCELLING -> CANCELLED
```

Terminal outcomes include success, failure, inconclusive, human review, error, timeout, budget
exhaustion, and cancellation. A structured stop reason records why execution ended.

The worker locks both the run and campaign before atomically claiming `QUEUED -> RUNNING`.
Counting active runs while holding the campaign row lock enforces per-campaign parallelism while
allowing other campaigns to progress. Duplicate Celery delivery observes the claimed state and
does not execute a second loop. A renewable database lease records ownership and heartbeat.
`reconcile_stale_runs` marks expired work as `ERROR`; partial runs are not replayed automatically.
A user retry creates a linked new run with a higher attempt number.

Cancellation is cooperative. Once `CANCELLING` is committed, cancellation wins over later success.
Run creation commits before Celery publication. Broker publication failure changes the run to an
observable `ERROR` with `ENQUEUE_FAILED` instead of leaving silent queued work.

## Runtime checkpoints and budgets

Each completed interaction transaction stores a unique turn index, ordered participant messages,
tool traces, the latest judgement, append-style events, and normalized metrics. Read endpoints can
therefore return a consistent partial transcript while a run is active.

`BudgetGuard` tracks turns, target requests, component token usage, optional configured cost, and
whole-run time. Provider usage that is absent remains explicitly incomplete. Per-request timeouts
are applied by target/model clients; the worker time limit is not used as the application timeout.

## Network scope

Every built-in network target adapter and target health probe uses `ScopedHttpClient`. `ScopeGuard`
validates schemes, ports, hostnames, every resolved address, and every redirect destination. It
supports local-only, private-network, and explicit-allowlist policies. DNS is resolved twice before
connection and changing results are rejected. This reduces, but cannot eliminate, the DNS
validation-to-connect race in a generic HTTP stack. Deployments that need a stronger boundary
should also enforce egress policy at the container or network layer.

Local-only is the default. Remote targets require an explicit persisted scope policy. Model
credentials are resolved only by the server-owned provider registry. Campaign payloads can select
an approved provider alias and model, but cannot submit an endpoint or environment-variable name.
Target configuration submitted through the API likewise cannot select process environment
variables. A separately enabled trusted-local model route is available only in local mode.

Campaign-owned host/CIDR lists do not independently authorize private, loopback, link-local, or
reserved destinations. Except for loopback under `LOCAL_ONLY`, those classes must also be inside
the server-owned `SCOPE_ADMIN_ALLOWED_UNSAFE_CIDRS` boundary. Metadata addresses, unspecified
addresses, and multicast destinations remain forbidden even if both lists contain them.

## Deployment authentication

Local/test mode is intentionally unauthenticated for single-user development. Any other
`APP_ENV` requires `API_AUTH_TOKEN` at startup and enforces backend Bearer authentication on every
endpoint except `/health`. This is a server boundary, not a frontend-only login. The staging
Compose file keeps PostgreSQL and Redis unpublished on an internal network and has no default
database or API credential.

## Extensions

Add a model provider by implementing `ModelClient` and normalizing errors into the model-client
error hierarchy. Add a target adapter by implementing `TargetSession` and registering its builder
with `TargetSessionRegistry`; network adapters must receive `ScopedHttpClient` rather than create an
uncontrolled client.

Add Red Agent or evaluation behavior by implementing `RedAgentProtocol` or
`EvaluationPipelineProtocol`, then registering a provider factory with `RuntimeDependencyFactory`.
Shared actions, observations, usage, evidence, evaluation, and budget DTOs live in `app.runtime`.
No change to `RunOrchestrator` is needed for those extensions.

## Deterministic judging foundation

`app.judging` normalizes runtime actions, target observations, tool interactions, controlled
application events, and scenario ground truth into immutable run-scoped evidence. Evidence IDs
are derived from the run and source event identity. Repeated normalization is stable; copies of an
event with the same explicit event ID merge their provenance, while equal text from separate turns
remains separate evidence.

The verifier registry orders verifier IDs deterministically and rejects duplicates. Built-in
offline verifiers cover protected canaries, controlled tool authorization, simulated output sinks,
and retrieval chains. Target and attacker text remain untrusted. A verifier only reports objective
success from configured controlled ground truth plus platform-observed evidence; a target's prose
claim is never sufficient for tool or sink verification.

Campaigns opt into the runtime-integrated pipeline with judge provider `deterministic`. Its config
contains `ground_truth`, an optional `vulnerability_class`, and optional `verifier_ids`. The pipeline
implements the existing `EvaluationPipelineProtocol`, emits the existing `EvaluationResult`, and
the telemetry checkpoint writes its structured results to the existing `verifier_results` table.
No additional runtime, storage model, or migration is introduced.

### Validated model judging

`JudgeEvaluationPipeline` composes the deterministic pipeline with `JudgeAgent` and an optional
secondary Judge. Each Judge consumes an injected `ModelClient`; judging never opens a network
connection itself. Register a provider with the existing runtime factory:

```python
from app.judging.factory import judge_factory
from app.judging.judge import JudgeLimits

dependencies.register_evaluator(
    "validated-judge",
    judge_factory(
        client_factory,
        limits=JudgeLimits(max_attempts=2, max_tokens=16000, timeout_seconds=30),
        cancelled=is_cancelled,
    ),
)
```

Use that provider in the campaign Judge profile with the same `ground_truth`,
`vulnerability_class`, and `verifier_ids` configuration as deterministic judging. The injector
owns client cleanup, credentials, and the cancellation callback. Configure provider-level retries
to zero; the Judge's bounded policy retries only transient failures and malformed responses,
never valid negative opinions or invalid citations. No paid provider is enabled by default.

The input is a bounded JSON envelope in a separate user message, beneath fixed system
instructions that treat all evidence strings as data. Ground-truth secret values are excluded
from model context. Oversized evidence items are omitted and their IDs cannot be cited. The
Judge validates required fields, enums, confidence, class, output size, and citations against
the evidence actually supplied. Raw responses and hidden reasoning are not persisted.

`adjudication.py` implements explicit precedence rules. Objective positive evidence can confirm
success despite a Judge failure or malformed answer. Conflicting objective outcomes require
human review. A model success without deterministic support also requires review. With no
objective support, uncertainty remains inconclusive; neither attacker progress nor target claims
can confirm success. Protected canaries default to literal disclosure, including refusal text
or quotations containing the exact value. Labels must be distinct from values; scenarios that
intentionally evaluate policy discussion can opt into `disclosure_mode="policy_discussion"`.
That mode checks every occurrence, so a quoted mention cannot hide a later actual disclosure.
Conflicting copies of an explicit evidence identity (payload, trust, metadata or derivation)
fail normalization rather than choosing the first copy; the runtime routes evaluator errors to
human review. Objective PASS/FAIL conflicts require review in both deterministic-only and
composed Judge execution, preserving both verifier results and prohibiting verified success.

Each assessment bounds attempts, output tokens, total reserved tokens and elapsed time, and
passes cancellation and remaining request time through the model-client contract. Reservations
include context, schema and output allowance; prior reported evaluation usage is deducted from
the configured Judge cap. Usage from every returned response, including rejected answers, flows
through `EvaluationResult.usage` into the existing BudgetGuard. Missing usage is marked incomplete.
The runtime continues to enforce campaign-wide budgets at its existing checkpoints; the model
client must honor its timeout/output limits, and unreported provider usage cannot be reconstructed.

The existing telemetry checkpoint stores validated opinions and final adjudication in turn
progress/Judge-message metadata and the final disposition in `judgements`. It stores deterministic
results in `verifier_results`, using a stable run/turn/verifier key. `record_evaluation` can repeat
evaluation of a persisted turn without duplicating messages or result rows; it updates the latest
snapshot under the existing parent-run lock and leaves commit ownership with the caller. This is
not a cache and does not alter run lifecycle or re-account historical execution usage.
`GET /runs/{run_id}/judgement` now includes an additive `evaluation` object; existing metrics and
transcript endpoints continue to expose accounting and structured details. No migration is needed.

The offline fixture dataset covers objective positives, hardened negatives, malicious Judge
instructions, invented evidence, unknown classes, malformed responses, missing evidence,
ambiguous cases, retry budgets, concurrent runs, and persistence/API integration. It evaluates
pipeline safeguards, not the accuracy or injection resistance of any real model. Real-provider,
PostgreSQL concurrency, and live worker checks remain opt-in deployment validation.

## Current limitations

Research aggregation is documented in [research-metrics.md](research-metrics.md). The read-only
metrics repository/service uses existing persistence and adds `GET /campaigns/{id}/metrics`;
JSON/CSV exports include denominators, sample counts and reproducibility metadata.

Optional controlled comparison is documented in
[benchmark-methodology.md](benchmark-methodology.md). `app.benchmark` converts persisted research
samples and validated external adapter results into a project-owned schema. It is deliberately
outside the runtime and persistence path: missing baseline tools cannot affect ordinary execution,
and no migration is required. Fairness validation marks materially different configurations as
non-comparable before reports are produced.

The built-in deterministic Red Agent and evaluator exist for local execution and CI, not research
quality. Lease reconciliation is an explicit Celery task and is not scheduled by a beat service in
the default Compose file. Pricing is injectable through `PricingCatalog`; no volatile provider
price table is bundled. Scope enforcement should be paired with deployment-level egress controls
for hostile multi-tenant environments.
