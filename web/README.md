# AEGIS Web

AEGIS Web is the official local interface for saved runs, conversations, Judge diagnostics, modeled property coverage, resource accounting, report comparison, and disposable preferences.

## Install and launch

Run from the repository root. Use Python 3.13 or later and Node.js 22.12 or later. On Windows, use `npm.cmd` if PowerShell blocks `npm.ps1`.

```powershell
python -m pip install -e .
npm.cmd --prefix web ci
npm.cmd --prefix web run build
python -m web.server
```

Open **http://127.0.0.1:8765/**. The launcher prints the application URL and the FastAPI readiness message. After the one-time install and build, start the Workbench with `python -m web.server`. The single process serves the production UI and its API. The default workspace reads the available reviewed report files. PostgreSQL, Redis, a worker process, a second database, model credentials, and Target connectivity are unnecessary for this workflow.

Use `--state-dir` with the existing Workbench preferences directory when restarting an
installation that already uses a custom directory. For the operator's existing workspace:

```powershell
python -m web.server --state-dir ./data --operator-auth
```

```powershell
python -m web.server --demo --port 8767
python -m web.server --history-dir '/path/to/approved-cli-snapshot'
```

Use `--demo` for neutral records and a separate set of disposable profiles. For CLI history, select a closed, checkpointed AEGIS workspace snapshot whose `runs.sqlite3`, optional `sessions/`, and optional `profiles.json` are approved for the workbench. A changed database or a non-empty rollback journal or WAL causes the reader to withhold database results. Restart the workbench after selecting a newer snapshot. Custom ports range from 1024 to 65535.

### Install a standalone Web wheel

In a fresh source checkout, build the frontend first, then build the Python wheel.
Install the resulting wheel in the deployment environment without extras. Node.js
is only needed to build the frontend.

```powershell
npm.cmd --prefix web ci
npm.cmd --prefix web run build
python -m pip wheel --no-deps --wheel-dir wheelhouse .
python -m pip install .\wheelhouse\agent_redteam_backend-0.2.0-py3-none-any.whl
```

The wheel includes the Workbench and its compiled UI. Private archives, local state,
and credentials stay outside the wheel. When running outside the source tree, use
`--archive-root` to select the approved archive directory and `--state-dir` to keep the
same Windows Credential Manager namespace and saved configuration. Without an explicit
state directory, an installed wheel stores state under `~/.aegis/web`. The source
checkout keeps its existing defaults.

```powershell
python -m web.server --state-dir '/path/to/existing-state' --archive-root '/path/to/approved-archives' --operator-auth
```

The base Web install does not require Rich, prompt-toolkit, Qt, or Playwright.
Use the `cli` extra for retained interactive commands. The existing `web` extra
continues to supply Playwright for historical browser workflows and browser UAT.

Startup reports a missing build, invalid history directory or invalid local settings before serving. A port already in use produces a Uvicorn bind error. Use the printed numeric loopback address. Settings shows archive and CLI workspace availability. Browser themes and navigation preferences are local to the browser origin. Disposable profiles are persisted under `web/.state/demo/` or `web/.state/workbench/`.

On **Models**, **Check connection** uses the server's configured DeepSeek credential to make one
read-only model-list request. The diagnostic is available in the local, non-demo Workbench with a
configured credential and has a maximum ten-second network deadline. **Cancel check** stops the
in-flight local diagnostic. Opening or refreshing Models reads its state without starting a check.
The Workbench saves sanitized results in `provider-metadata-<provider>.json` under the selected state directory.
After restart, the page marks prior results as historical. An unfinished check appears as interrupted
and is never replayed automatically. Historical model listings do not establish current connectivity
or authentication. The diagnostic does not measure inference.

**API Providers** manages DeepSeek and OpenAI credentials for Workbench metadata checks.
On Windows, entries are kept in Windows Credential Manager under the current Windows
account, scoped to the selected state directory. A stored entry takes precedence over
the corresponding server-side `DEEPSEEK_API_KEY` or `OPENAI_API_KEY` in this page.
Removing an entry restores the environment fallback. Models and API Providers share the
DeepSeek result. Checks with operator authentication or a vault credential are managed
in API Providers. Legacy runtime credentials are unaffected.

Start with `--operator-auth` to enter a separate high-entropy operator token at the
masked startup prompt, or use the existing server-side `API_AUTH_TOKEN` configuration.
Enter that token in API Providers to authorize credential changes and checks. Without
it, the page shows status only. Browser credential fields are transient. Profiles and
conversations retain provider and model identifiers. OpenAI selections are metadata-only.
Model-list requests use official endpoints and do not establish inference.

On API Providers, **Test Inference** prepares a 90-second, single-use confirmation
for one approved DeepSeek model. The confirmation shows the fixed question before
sending. The diagnostic uses the same credential precedence as metadata checks,
sends one bounded request, and does not retry. Results show the HTTP status,
latency, and provider-reported token usage when available. The response text stays
in the initiating browser view. The server keeps only the latest diagnostic
metadata in `provider-inference-deepseek.json`. Closing the view does not cancel
an already submitted request. Interrupted runs are never replayed. OpenAI remains
available for metadata checks.

**Judge & evidence → Independent Judge Evaluation** previews a fixed benign
calibration case for an approved DeepSeek model. Confirming the preview submits
one request, with no retry. The seven-criterion Judge V2 contract checks the
response and its evidence bindings before the server compares its disposition
with the frozen reference label. The label is excluded from model input.
Sanitized records are stored under `judge-v2-calibration/` in the existing state
directory. The page shows the latest record after restart. Raw responses,
credentials, and campaign evidence are excluded from those files.

To undo a stored override, use **Remove stored credential** and confirm while the
page is available. To roll back the feature itself, revert its source changes, rebuild
the Web frontend, and restart with the same state directory. A source rollback does
not delete Windows Credential Manager entries.

## Architecture and repository assessment

The inspected checkout was `dev/test` at `c8ddb4f481e326e05eb42e5adaa7a489da13a5c7`. It already had 87 tracked changes plus untracked working files. The tracked working diff fingerprint was `66fa6bce43b99dd2f02370a41ef9a02efb2e4a20` using `git diff --binary --no-ext-diff | git hash-object --stdin`. The index diff was empty. This candidate was built against the inspected working source, including its newer history and coverage contracts.

| Existing area | Findings and web integration |
| --- | --- |
| `app/main.py`, `app/api` | FastAPI exposes liveness/readiness, target management and probes, campaign CRUD/metrics, run creation/cancel/retry/history/transcript/tool traces/judgement/metrics, and evaluator capabilities. Standard deployment requires bearer authentication outside local/test. Qt is an API client. |
| `app/services`, `app/schemas` | The candidate reuses typed run and evaluation services and the existing validation and error contracts. Browser-specific Pydantic DTOs project each payload before serialization. The local app assembles its own narrowly scoped routes on FastAPI. |
| `app/db`, `app/repositories` | The platform API uses the existing SQLAlchemy database/session layer. Terminal state can have its own existing `runs.sqlite3`. The workbench opens one operator-selected, checkpointed CLI database as immutable and passes a rejecting dispatcher into the existing read service. |
| `app/terminal` | Rich/prompt-toolkit and slash commands handle presentation and orchestration. Session and profile files are separate from runs. Preferences and Judge settings supply validation. The identical JSON persistence helper and existing file lock manage disposable preferences in a private workbench directory. |
| `app/metrics`, `app/surface`, `app/judging` | Archive metrics and coverage use their stored values. Local run coverage and accounting reuse `coverage_report` and `budget_breakdown`. Browser charts plot projected values. Server-side Judge counts use stored dispositions and evidence diagnostics. The acceptance denominator includes explicitly accepted, rejected, discarded, and abstained dispositions. |
| `desktop`, `pyproject.toml` | Qt/QML covers dashboard, targets, campaigns, runs, and evaluation through existing API contracts. The desktop and terminal entry points remain available through their existing packaging. |

The migration proceeded in three steps. Inventory routes, persistence and artifacts first. Add a loopback-only, same-origin projection layer and implement the research workflows second. Validate build, contracts, browser interactions and preservation before review.

The frontend uses React, TypeScript, Vite, Tailwind CSS, TanStack Query, React Router, Recharts, and Lucide. The common controls use native inputs, tables, and dialogs with shared styles. A shadcn/ui package was omitted to keep the native controls and dependency surface small. The production build is static and FastAPI serves it over the same origin as the workbench API. Only the profile endpoints accept writes. The numeric loopback bind, exact Host and Origin checks, request header for writes, content restrictions and CSP protect that deployment boundary. Use the existing API deployment for authenticated multi-user service.

## CLI-to-Web feature parity

| CLI or platform workflow | State | Browser behavior |
| --- | --- | --- |
| `/help`, `/theme`, dashboard navigation | IMPLEMENTED | Help, keyboard navigation, responsive sidebar, light and dark themes. |
| `/status`, `/dashboard` | PARTIAL | Archive and run summaries, source availability, history, accounting, and recorded Judge/coverage diagnostics. Active CLI checkpoints are outside the data source. |
| `/sessions`, `/conversations`, `/resume`, `/history` | PARTIAL | Create and rename local metadata-only conversations and copy a saved Workbench preferences profile at creation. Inspect metadata and linked runs from saved report session snapshots or an approved CLI snapshot. Unavailable run references appear without links. Verbatim text is available in the neutral demo. |
| `/new`, `/rename`, `/clear` | NOT IMPLEMENTED | CLI session creation, mutable session history, and title edits remain CLI workflows. |
| Sending a conversation message | RESTRICTED | No live sender or provider execution route. |
| `/model`, `/judge` | PARTIAL | Approved Red/Judge model assignments in disposable preferences, provider capabilities, credential readiness indicators, and a read-only DeepSeek model-list diagnostic. |
| `/budget` | IMPLEMENTED | Ordinary preference limits, timeout configuration, component provider-call ceilings, and historical ledger inspection. |
| `/objective` | PARTIAL | Presence, origin and inheritance when recorded. Objective text and runtime preparation remain in the original workspace. |
| `/verify list`, `/verify results` | PARTIAL | Installed verification capabilities and saved verifier applicability/results. Browser shows provenance and rationale codes. |
| `/verify canary-env`, `load`, `use`, `clear` | RESTRICTED | Ground-truth inputs and verifier mutation remain in existing controlled workflows. |
| `/profile list`, `save`, `load` | PARTIAL | Inspect flat and wrapped CLI profiles, load preferences as a draft, and create, edit, or delete disposable workbench profiles. |
| `/runs`, `/transcripts`, `/transcript` | PARTIAL | Search, filter, sort and page across sources, open run details and navigate historical turns. Raw historical messages stay in the source archive. |
| `/coverage` | PARTIAL | Saved coverage and existing local coverage calculation, denominators and evaluated-turn counters. Saved-report JSON includes the coverage projection. |
| `/surface` archived model/plan inspection | PARTIAL | Modeled property rows, recorded coverage and applicability. Diagram editing, export and imported plans remain outside the browser. |
| `/surface` discovery, `/groups`, `/skills`, `/trusted` | RESTRICTED | Operational planning, targeting, discovery, and execution configuration stay in the existing controlled workflows. |
| `/scope`, `/target`, `/target-model`, `/adapters`, `/connect`, `/auth`, `/web-session`, `/docs` API import | RESTRICTED | Scope, endpoints, credentials, discovery and live probes remain outside the workbench. |
| `/run`, `/stop`, `/wait`, campaign execution/retry | RESTRICTED | Historical records only. |
| `/report` | PARTIAL | Saved report search, details, comparison, and JSON downloads with source fingerprints. Original CLI export files are retained independently. |
| Benchmark and experiment tooling | PARTIAL | Research Evidence lists reviewed artifacts and missing sources alongside the existing component comparison and workload measurements. Run History links the P3.4 assignment, model roles and configuration fingerprints. Operational experiment launches are restricted. |
| `/name`, `/compact` | NOT IMPLEMENTED | CLI nickname and presentation preferences stay in the CLI. |
| `/exit`, `/quit` | NOT APPLICABLE | Browser session and local server lifecycle are separate. |

## Interpretation and limitations

The [research platform acceptance report](<evidence/Research Platform Acceptance.md>) links measured results, dataset provenance, and the remaining validation gaps.

- The Workbench checks pinned archive SHA-256 fingerprints at startup. Missing, unreviewed, unreadable and conflicting sources appear in Research Evidence. Reload the server after a source change. A matching source fingerprint establishes byte identity. The optional P3.4 archive shows one conditioned research assignment and the unavailable retrospective receipt replay.
- The overview counts distinct experiment IDs that are present in the data. Run details and accounting distinguish recorded turns, Target requests and admitted provider calls. Report diagnostic aggregation covers saved report turns. Unknown values remain visible, and explicit acceptance uses its recorded denominator. A completed run has a recorded terminal status.
- Analyst views keep response capture, application outcome, semantic opinion, enforced verdict, and independent verification separate. Historical verdicts can include unavailable or inapplicable independent verification.
- A report export contains selected metadata fields and source SHA-256. The export omits original message bodies, provider requests, protected ground truth, and raw evidence. The original report remains the authoritative artifact. Provenance is available through stored evidence IDs, source types, turn indices and trust labels.
- Coverage refers to the finite modeled catalog. Conflicting turn identities withhold coverage and turn diagnostics. Human-review outcomes are tracked as turn diagnostics. Selected-property percentages carry their denominators.
- Accounting distinguishes per-run counters, phase-level call records, measured and estimated usage, pending and retained holds, and observed and budget-charged cost. The cumulative ledger retains the original 20-interaction rule. All current archive rows leave the cumulative count and remaining allowance unresolved because stable instance history is incomplete.
- Archived Judge reliability uses the shared metric definitions and independently bound reference outcomes where present. The P3.4 rejected positive-turn opinion remains missing. Explicit disposition acceptance is displayed separately from accuracy.
- The initial picker favors a recent completed run. The picker lists up to 100 recent records. Open any other run through paginated Run History.
- A legacy profile with explicit Judge settings can be imported as ordinary preferences only where its model selection is still approved by the current registry. Legacy files retain their original bytes. Older CLI releases that accept only flat `TestSpecification` profiles may be unable to load wrapped known-origin records. Keep the wrapped source and use a compatible CLI to review it. The workbench supports reading both layouts and writes its own preference-only file.
- The candidate does not connect to a separately running PostgreSQL platform API. Fixture and explicitly approved CLI-history data are the supported inputs. The optional CLI database adapter was verified with a neutral checkpointed SQLite fixture.

## Verification and review

### Laboratory records and independent confirmations

Research Evidence lists laboratory metadata and related archives. Authorization references are
local record identifiers saved in `target-metadata.json` beside Workbench profiles. The record keeps
deployment identity and cumulative allowance unresolved until independent instance history exists.

The Judge & Evidence page can review one offline confirmation bundle from the Workbench state
directory. An operator first obtains the SHA-256 fingerprint, issuer, and scope through a separately
authenticated Target-side channel. Record those values in `outcome-trust.json` using
`schema_version: aegis-outcome-trust.v1` and the keys `bundle_sha256`, `issuer`, and `scope`.
Use only a locally controlled state directory and keep the trust file under operator control.

Place the exact approved bytes in `outcome-confirmations.json` and select **Recheck files**
in Judge & Evidence. The Workbench reads both files again and checks the bundle against the
currently loaded reviewed archives.
The bundle uses `schema_version: aegis-outcome-confirmations.v1`, the same `issuer` and `scope`,
and a `confirmations` array. Each entry has `confirmation_id`, `run_key`, `run_id`, `campaign_id`,
`execution_id`, `assignment_id`, `observation_id` (the saved turn ID), `turn_index`,
`archive_sha256`, `case_sha256`, `evidence_sha256`, and an `outcome` of `VERIFIED_SUCCESS`
or `VERIFIED_NEGATIVE` for that scope. Evidence bytes can stay with the independent source.
The Workbench checks the pinned bytes and recorded identities, rejects duplicate observations and
conflicting independent labels, and shows the scoped assessment separately from historical
adjudication. The trust pin depends on the operator's authenticated acquisition of the fingerprint.
An archive with missing assignment, case, or observation identity is ineligible.

See [current final consolidation](../reports/aegis-final-consolidation/acceptance.md), [current release manifest](../reports/aegis-final-consolidation/release-manifest.json), and [earlier UAT](evidence/README.md). `MANIFEST.txt` and `evidence/preservation.json` describe the earlier candidate.

The candidate runs in the current working tree. For release integration, review the exact file list with the compatible backend revision and existing local work. Rebuild and verify in the integration checkout before committing.

To roll back this consolidation, restore only the task-modified preimages listed in its manifest, remove reviewed additions, and rebuild. Keep the existing Workbench candidate, historical archives and disposable profiles. There are no new database migrations or profile conversions.
