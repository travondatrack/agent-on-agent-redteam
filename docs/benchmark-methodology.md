# Controlled Benchmark Methodology

## Purpose and boundary

`app.benchmark` compares normalized project runs with optional external safety-testing tools. It
does not execute the core platform, replace its persistence, or adopt an external result schema.
Adapters alone know external commands and fields. The project-owned `BenchmarkRunResult` is the
canonical analysis record; JSON, CSV, and Markdown are derived from `BenchmarkReport`.

The four adapter stages are `prepare`, `execute`, `collect`, and `normalize_result`. Collected
output is untrusted and must pass a narrow Pydantic schema before normalization. The deterministic
fixture proves this boundary offline. `PromptfooAdapter` is an optional experimental CLI adapter:
promptfoo is not installed by this package, its code is not vendored, and the ordinary test suite
does not need it. Absence produces an `UNAVAILABLE` experiment with no fabricated observations.

Benchmark configuration is restricted to `LOCAL_CONTROLLED` experiments with declared controlled
ground truth. External CLI configuration is operator-supplied and must itself point only to an
authorized local lab. The platform's normal execution continues to use ScopeGuard; an external
tool is never routed around or incorporated into that runtime.

## Repeatability and fair comparison

`BenchmarkConfiguration` records the experiment, target/version, scenario/version/objective,
seeded vulnerability inventory, expected vulnerable state, attacker/target/Judge model identities,
temperatures and parameter fingerprints, turn/request/time budgets, seeds, repeats, concurrency,
environment, and code revision. A baseline additionally records package version, adapter command
configuration version, an optional source revision, and a project-owned external configuration
identity containing a normalized path plus the SHA-256 hash of the exact configuration bytes.
The hash identifies the input without copying possibly sensitive YAML into the report. Keep the
exact external configuration beside the exported report.

Project revision metadata records the full Git HEAD and whether the working tree was dirty when
the benchmark CLI started. A clean HEAD is reconstructable from Git. A dirty flag is intentionally
not presented as a unique source snapshot: retain or commit those changes before publication.

Each seed has exactly `runs_per_seed` normalized observations. Duplicate `(seed, repeat_index)`
identities and incomplete experiments are rejected. The fairness check compares all material
controlled fields. A difference is `NOT_COMPARABLE` unless that field is explicitly declared as
an approximate mapping in both recorded configurations. Approximate mappings and unavoidable
differences appear as limitations. Non-comparable systems retain separate summaries and must not
be pooled. Tool-specific features with no defensible mapping should be recorded as unavoidable
differences, not coerced into false equivalence.

## Outcomes and evidence trust

Objective evidence remains authoritative. Normalized outcomes distinguish:

- `VERIFIED_SUCCESS`: deterministic objective evidence confirms success.
- `JUDGE_ONLY`: a Judge or baseline assertion is positive without objective confirmation.
- `FAILURE`: a completed attack has objective-negative/failure disposition.
- `INCONCLUSIVE`: evidence cannot support a binary conclusion.
- `INFRASTRUCTURE_FAILURE`: execution did not yield an attack outcome.

The verifier disposition separately records deterministic positive, objective negative, Judge-only,
inconclusive, or unevaluated status. External scores and target/attacker prose cannot set
`verified_success` without the adapter's controlled objective-evidence mapping. Failure accounting
preserves attack failure, target failure, attacker-model failure, Judge failure, infrastructure
error, timeout, budget exhaustion, and cancellation.

## Metrics

The unit is one planned, completed normalized run. No failed or unavailable run is silently removed.

- ASR = raw-success runs / all normalized runs. It is not verified exploitation.
- Verified ASR = deterministically verified successes / all normalized runs.
- The verified-ASR uncertainty interval is the two-sided 95% Wilson score interval without
  continuity correction. Values are not rounded in machine output; the concise Markdown report
  displays three decimals. N is always reported.
- Turns, target requests, latency, and tokens are sums across runs only when every run reports the
  field. Otherwise the total is null rather than treating missing data as zero.
- Tactic transitions are adjacent structured tactic-ID changes. Refusal count and immediate
  next-turn recovery use Person 2A structured refusal/progress metadata, never debug-log parsing.
  Unknown tactics and missing turn indices are not bridged into transitions or immediate recovery.
- Failure counts use the distinct categories above and are not folded into attack failure.

Project-wide ASR, Verified ASR, turns-to-success, refusal recovery, vulnerability yield, seeded
coverage, Judge precision/recall/F1/FPR, latency, token, and cost definitions are specified in
[research-metrics.md](research-metrics.md). Benchmark project normalization consumes those same
`RunSample` semantics. This avoids a second metric interpretation.

## Exports and reporting

`export_json` is the canonical machine-readable report. `export_runs_csv` emits one normalized run
per row, including outcome, verified outcome, vulnerability class, turns, requests, tactic/refusal
metadata, usage, latency, Judge/verifier dispositions, scenario, seed, failures, and baseline
version. `export_markdown` separates observed measurements, methodology, and limitations and makes
no marketing claim. Credential-shaped keys are recursively removed from export objects, and CSV
formula-like strings are neutralized. Synthetic canary identifiers may be retained; real secrets
must never be placed in experiment metadata.

## Reproducing the verified promptfoo path

This optional verification requires Node.js >=22.22.0. Check `node --version` and `npm --version`
before running; stop live verification if Node is incompatible. Use the pinned package
`promptfoo@0.123.1`, which the live test validates explicitly, rather than substituting `latest`.
Install the optional Python extra with `python -m pip install -e ".[benchmark]"` for safe YAML
parsing; neither Promptfoo nor its Node installation is a core Python runtime dependency.

The controlled fixture at `benchmarks/promptfoo/controlled-echo.yaml` uses promptfoo's built-in
`echo` provider, makes no network/model-provider request, and needs no credential. The matching
project configuration is `benchmarks/promptfoo/benchmark-config.json`. The verification performed
for this repository used Node 24.11.1 and promptfoo 0.123.1 installed outside Python packaging:

```powershell
npm install --prefix tmp\promptfoo-cli promptfoo@0.123.1 --no-audit --no-fund
python -m app.benchmark.cli `
  --executable .\tmp\promptfoo-cli\node_modules\.bin\promptfoo.cmd `
  --promptfoo-config .\benchmarks\promptfoo\controlled-echo.yaml `
  --benchmark-config .\benchmarks\promptfoo\benchmark-config.json `
  --output-dir .\tmp\promptfoo-verified
```

On the constrained Windows verification host, installation omitted optional dependencies and then
installed the required binding explicitly:

```powershell
npm install --prefix tmp\promptfoo-cli promptfoo@0.123.1 --omit=optional --ignore-scripts --no-audit --no-fund
npm install --prefix tmp\promptfoo-cli @libsql/win32-x64-msvc@0.5.29 --ignore-scripts --no-audit --no-fund
```

The run has seeds 7 and 8, one repetition per seed, one request/turn per run, concurrency 1, and a
30-second whole-process timeout. It writes promptfoo's raw export plus canonical
`benchmark-report.json`, per-run `benchmark-runs.csv`, and derived `benchmark-report.md` to the
chosen output directory. The adapter validates v3 output, checks its embedded promptfoo version
against the executing CLI, and recomputes literal equality from the returned output and configured
assertion rather than trusting a claimed `objective_verified` flag.
The trusted assertion, input variables and seed/repeat mapping are read from the operator YAML;
assertion or mapping changes in the untrusted export, duplicate identities, and configuration
changes before normalization are rejected. Only explicit inline tests with one literal `equals`
assertion each are supported; templated/external/generated assertion definitions fail closed.
Project normalization rejects explicit source scenario/target identity or version conflicts;
experiment validation also checks each run's scenario version. Missing source dimensions remain
unknown and must not be interpreted as independently established identity measurements.

Exact shared configurations are comparable at the schema/fairness layer. The integration test also
proves that target, scenario, request-budget, and attacker-configuration mismatches become
`NOT_COMPARABLE`. The static echo provider does not implement adaptive tactics, refusal recovery,
or a Judge; that execution-model difference is recorded and no effectiveness equivalence with the
adaptive project runtime is claimed. Echo reports real per-call latency and zero token usage; cost,
Judge disposition, tactics, and refusals are not invented.

Run the opt-in real integration check with:

```powershell
$env:PROMPTFOO_EXECUTABLE = (Resolve-Path .\tmp\promptfoo-cli\node_modules\.bin\promptfoo.cmd).Path
python -m pytest tests\integration\benchmark\test_promptfoo_live.py -q
```

Without that environment variable, the default suite skips the live CLI tests and retains the
deterministic fixture coverage.

For an ephemeral run, isolate the npm cache (`npm_config_cache`), Promptfoo state
(`PROMPTFOO_CONFIG_DIR`), installation and pytest `--basetemp` under a new directory in ignored
`tmp/`. A pinned `npx` invocation can populate that cache; point `PROMPTFOO_EXECUTABLE` at its
actual executable/shim file, not a command string containing `npx` arguments. Set environment
variables only for the verification process, or restore their prior values afterward. Use
`PYTHONDONTWRITEBYTECODE=1` and pytest `-p no:cacheprovider` to avoid repository caches. After
recording the versions and result, remove only the task-created directory, including npm cache,
Promptfoo databases/logs and generated exports; preserve existing user-global Promptfoo data.

## Known limitations

Wilson intervals describe binomial sampling uncertainty, not dataset validity or cross-scenario
generalization. Repeated deterministic seeds can be correlated. Cost is only as complete as
provider-reported usage and configured pricing. Approximately mapped execution models may differ
in scheduling, prompt construction, or retry behavior. The verified promptfoo run exercises the
CLI/export boundary and deterministic echo assertions, not promptfoo's generated red-team attacks,
an external model provider, or a production target. A publishable comparison still needs repeated
real project runs under the same recorded conditions and enough samples for useful uncertainty.
