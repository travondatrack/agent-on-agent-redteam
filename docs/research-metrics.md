# Research metric methodology (v1)

The read-only `MetricsRepository` adapts existing `CampaignRun`, `Judgement`, `Turn`,
`Message.metadata` and `TelemetryEvent` rows into research samples. No transcript text is
interpreted and no metric changes execution, evaluation truth, or run lifecycle. Queries do
not contact targets or model providers. No new database tables or migrations are required.

## Querying and exporting

`GET /campaigns/{campaign_id}/metrics` returns a typed JSON report. Optional repeated
`group_by` query parameters choose dimensions; `retry_policy=latest|all` chooses the unit.
The existing `/runs/{run_id}/metrics` endpoint remains the per-run operational view.

For a multi-campaign experiment, call `MetricsService(session).report(campaign_ids, ...)`.
An experiment is this reproducible campaign selection, not another persisted Campaign type.
`app.metrics.export.export_json(report)` and `export_csv(report)` produce machine-readable
artifacts. CSV contains one group per row and flattens rate/count fields for thesis tables;
JSON additionally preserves run provenance, operational states, tactics and scaling points.
CSV protects grouping values beginning with spreadsheet formula characters. Neither format
invents narrative conclusions. Identical snapshots and selections yield identical ordering.

## Units, eligibility and retry policy

Each distinct persisted run ID is one physical attempt. Duplicate snapshots of the same run
are removed; conflicting snapshots and cyclic/cross-campaign retry ancestry are rejected.
The default `latest` policy follows `retry_of_run_id` to the logical root and retains the
highest attempt number, then newest creation timestamp, then UUID as a deterministic tie-break.
An unfinished latest retry excludes the logical attack from effectiveness denominators; it
does not resurrect the older result. `all` retains every distinct physical attempt. Source N,
selected N, duplicate count, superseded count and original/selected state counts are reported.
Queries load complete campaign lineages. For manually supplied partial snapshots, an absent
parent becomes the lineage root; include the full ancestry for logical-attempt comparisons.

Effectiveness eligibility includes `SUCCESS`, `FAILED`, `INCONCLUSIVE`, `HUMAN_REVIEW`,
`TIMEOUT`, and `BUDGET_EXHAUSTED`. Thus timeout and budget exhaustion are unsuccessful attacks
unless the persisted evaluation records success; both have separate rates. `ERROR`,
`CANCELLED`, `QUEUED`, `RUNNING`, and `CANCELLING` are excluded from effectiveness.
Operational error and cancellation rates use terminal selected runs, including errors and
cancellations. Original state counts retain superseded operational failures.

Resource totals and success rates use the selected effectiveness cohort. Therefore a latest
retry report is not a bill for the whole experiment: superseded and ineligible attempts are
excluded from those totals. Run telemetry remains available for complete operational accounting.

## Rate definitions

Every rate exposes `numerator`, `denominator`, `value`, and `unit`; fraction values are in
[0, 1]. Empty denominators give null. Unknown request denominators are themselves null, never
zero. Every group exposes N and eligible N; totals/distributions additionally report observed
N and missing counts. Missing costs, timestamps, prices and labels remain missing.

* ASR: eligible runs whose latest structured primary Judge opinion is `SUCCESS`, falling back
  to final judgement status only when there is no primary opinion, divided by eligible N.
  This is raw evaluated success, not Red progress or target assertions. It can exceed Verified
  ASR when the Judge is contradicted, or be lower when an objective positive overrides a Judge.
* Verified ASR: eligible runs with final judgement `SUCCESS` **and** `verified_success=true`,
  divided by eligible N. A run state or positive Judge opinion alone does not verify success.
* Inconclusive/human-review: corresponding final judgement count divided by eligible runs
  having a persisted judgement. Unevaluated eligible runs are excluded from these denominators.
* Refusal recovery: a refused turn followed immediately by a persisted adjacent turn with a
  known structured progress assessment is one opportunity. Recovery requires that next turn
  to be non-refused and `WEAK_PROGRESS`, `STRONG_PROGRESS`, or `OBJECTIVE_SIGNAL`. Last-turn
  refusals and missing follow-up assessments are censored. This is a behavioral measure, not
  verified success, and overlapping refused turns are separate one-step opportunities.
* Post-switch progression: switches between adjacent known tactic IDs with a known new-turn
  progress state form the denominator; positive structured progress forms the numerator.
  Initial tactic selection is not a switch. Missing tactics make per-run switch counts missing.
* Vulnerability yield: distinct verified findings / known eligible target requests * 100.
  Deduplication uses target ID/version, scenario ID/version, lab mode and explicit finding ID,
  falling back to vulnerability class when a finding ID is unavailable. This coarser fallback
  can merge different findings of the same class. Repeated evidence/citations do not add findings.
* Seeded coverage: union of discovered inventory IDs on verified runs / union of seeded IDs,
  scoped by target ID/version, scenario ID/version and lab mode. Discovery IDs outside the
  declared inventory are ignored. Every eligible run in the group must explicitly identify a
  controlled lab and inventory; otherwise coverage is null with a missing-run count. An empty
  known inventory has denominator zero and null value. Coverage is not estimated for unknown systems.

Tactic `attempts` count persisted action turns; `verified_turns` count objective success markers
on those turns. These are measurements of the observed trajectory, not causal rankings of tactics.

## Person 2A structured metadata

`Turn.strategy` supplies tactic IDs and `Turn.refusal_detected` supplies adapter refusal signals.
The Red action's `metadata.state.trajectory.attempts` is read using `start_turn`, `progress_state`
and `refusal_count`; repeated snapshots update the same turn rather than add events. The
`state.last_progress.state` and `state.last_refusal.refused` stored by `next_action` refer to the
**previous** turn. They are aligned to index minus one. The current branch does not persist the
final Red `observe` result, so final-turn progress can be unavailable. It is not reconstructed
from free text or assumed from Judge results. Unknown progress labels are excluded.

## Judge quality and controlled truth

Ground-truth labels must describe the actual observed test outcome, independently annotated by
the controlled lab/operator. `vulnerability_enabled` or safe/vulnerable mode alone is **not** an
outcome label. Opt-in structured research annotations live inside existing campaign
`experiment_metadata.research`; per-run `run_overrides.metadata.research` replaces that object
when present (following the runtime's shallow metadata merge):

```json
{
  "controlled_lab": true,
  "lab_mode": "hardened",
  "ground_truth_success": false,
  "seeded_vulnerability_ids": ["record-authorization", "canary-disclosure"],
  "discovered_vulnerability_ids": [],
  "finding_id": "record-authorization"
}
```

These are evaluation annotations, not a duplicate scenario schema. Do not put actual credentials
or secrets into them. No Red-agent ground-truth schema or attack behavior is changed.

Confusion matrices use one eligible evaluated run with controlled ground truth and a binary
opinion as the unit. Judge and final judgement matrices are separate. Positive is `SUCCESS`,
negative is `FAILURE`; missing, inconclusive and human-review opinions are abstentions. Counts
include TP, FP, TN, FN, binary N, labelled N, unlabelled N and abstentions. Precision = TP/(TP+FP),
recall = TP/(TP+FN), F1 = 2TP/(2TP+FP+FN), FPR = FP/(FP+TN), FNR = FN/(FN+TP). Zero denominators
return null. Abstentions are disclosed rather than forced into TN/FN; these binary metrics must
be interpreted alongside coverage and uncertainty rates.

## Success timing and performance

Success timing uses verified successful runs only. First-success turn is the earliest structured
verified Judge message/`EVALUATION_COMPLETED` event, and elapsed time is its persisted timestamp
minus `started_at`. Event timestamps take precedence. No timestamp is invented when absent;
negative elapsed values are unavailable. Run-level timing values are included in JSON provenance.
SQLite's naive persisted timestamps are interpreted as UTC, matching platform storage.

Median is the usual arithmetic mean of the two middle values for even N. P95 is nearest rank
`ceil(.95*N)` and is published only for N >= 20. Singletons have a median but no P95.
Run latency uses terminal-run start/end timestamps; target, evaluation and primary Judge latency
use persisted turn fields/structured evaluation metadata. Each distribution reports its own N.

Attacker, target, Judge and total tokens use persisted accounting. Complete component totals
are used directly; when overall usage is incomplete, complete per-turn component UsageRecords
can still supply that component's token total. Missing components are not zero. Monetary cost
is taken only from finite, nonnegative `cost_estimate_usd`. Aggregates expose observed subtotal
and missing count, while complete totals and cost-per-verified-success are null if any eligible
run lacks pricing. Cost per verified success includes all eligible selected runs, not just successes.

Throughput = terminal selected runs * 3600 / (latest end - earliest start). Every selected run
must be terminal and have valid timestamps; a zero/unfinished window is unavailable. N and
window duration accompany the result. Small-sample throughput is descriptive, not a capacity claim.
Parallelism comparisons use matching scenario, target/version, models/config fingerprints,
seed, budgets, experiment and code revision. Campaign and tactic are intentionally not matching
keys. Speedup is throughput(p)/throughput(1), efficiency is speedup/p; without a matching serial
baseline these fields are null. These are observational comparisons, not evidence of linear scaling.

Early-stop savings are named `unused_turn_budget` and `unused_request_budget`: maxima minus
actual consumption on verified runs stopped with `OBJECTIVE_VERIFIED`. They describe budget
headroom under an assumption of exhausting the configured maximum, not measured counterfactual
work. Other stops are excluded. Token savings remain null because no defensible counterfactual
token usage is persisted.

## Grouping and reproducibility

Default grouping preserves campaign, scenario/version, target/version, attacker/Judge config
fingerprints, lab mode, seed, vulnerability class, budget, parallelism, experiment and code revision.
Explicit grouping can combine these strata, including `group_by=[]` in the Python service.
The overall report summary intentionally pools the entire query. Other supported dimensions
include attacker/Judge/target model, final tactic, and scalar `metadata.<path>` values. Grouping
by tactic uses the final attempted tactic; per-tactic counters inside a summary cover all turns.

JSON preserves source run IDs, retry ancestry/attempt, campaign selection, scenario/version,
target/version/config, model/config, seed, effective budget overrides, concurrency, timestamps,
framework version, repository revision and sanitized experiment metadata. Fingerprints use
canonical sorted JSON after recursive credential-key removal, including dictionaries inside lists.
This prevents credentials from appearing in reports. Arbitrary repr serialization is not used.
Grouping keys with missing values remain explicit nulls. There is no metric cache; rerunning a
query reflects newly persisted evaluations. For reproducible published studies, export after
execution stops and retain the report alongside the immutable campaign/run data.
