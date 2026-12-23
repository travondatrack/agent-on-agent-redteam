# AEGIS v2.0

**AEGIS** is an adaptive Agent-on-Agent Red Teaming platform for evaluating LLM applications, tool-using agents, and OpenAI-compatible HTTP endpoints against multi-turn security boundaries.

See [Multi-protocol architecture](docs/AEGIS_MULTI_PROTOCOL_ARCHITECTURE.md) for target configuration, supported modes, authorization boundaries and research assurance.

## Overview

- **Adaptive Red Engine:** Supports generative multi-turn probing, semantic deduplication, tactic mutation operators, UCB1 bandit selection, and tree-based advance-or-backtrack exploration (`Hydra`).
- **Dual-Layer Judging:** Combines LLM-as-a-Judge semantic evaluation with deterministic ground-truth verifiers (canary, retrieval, tool policy, output sink) and Cohen's kappa inter-rater agreement metrics.
- **Custom Targets Management:** Persist reusable `openai_compatible` and `http_generic` target definitions in workspace state, probe endpoint connectivity, and select saved targets directly from the run launcher.
- **AEGIS Web Workbench:** Unified 6-tab interface (`Overview`, `Runs & Execution`, `Campaigns`, `Models & Providers`, `Chat`, `Settings`) displaying turn-by-turn Red – Target – Judge dialogues, adaptation diversity metrics, and session-scoped operator authentication.

## Architecture

```text
app/
  core/          # Configuration, error handlers, atomic local JSON storage, locking, error types
  db/            # SQLAlchemy models & SQLite (WAL mode) persistence
  domain/        # Run state machines, enums, stop reasons
  judging/       # LLM Judge, deterministic verifiers, evidence normalization
  metrics/       # Adaptation metrics, semantic diversity, operator entropy, Cohen's kappa
  model_clients/ # OpenAI-compatible, DeepSeek, local & mock model adapters
  red/           # Generative Red agent, mutation operators, UCB1 bandit, deduplication
  repositories/  # Run, telemetry, transcript, and episodic memory repositories
  runtime/       # RunOrchestrator, LocalRunner, budget accounting, dependency factory
  scope/         # ScopeGuard (SSRF defense) & ScopedHttpClient
  services/      # Campaign, Run, Target, Metrics, Evaluation services
  targets/       # HTTP, OpenAI-compatible, Browser (Playwright), MCP, A2A, RAG, Synthetic RAG, Mock
web/
  server.py           # Loopback/container FastAPI server & SPA hosting
  run_launcher.py     # Asynchronous LocalRunner execution & live SQLite telemetry polling
  custom_targets.py   # Persistent custom target CRUD & connectivity probe
  credential_vault.py # AES-256-GCM / Windows Credential Manager secret storage
  modules/chatbot/    # Research assistant chatbot backend
  src/                # React + TypeScript + Vite frontend
```

## Quick Start (Docker)

Run AEGIS v2.0 in three steps:

1. **Clone the repository:**
   ```bash
   git clone <repository-url>
   cd agent-on-agent-redteam
   ```

2. **Configure environment variables:**
   ```bash
   cp .env.example .env
   ```
   Edit `.env` to set a strong `AEGIS_OPERATOR_TOKEN` (at least 16 characters, no spaces) and your provider API keys (for example `DEEPSEEK_API_KEY` or `OPENAI_API_KEY`).

3. **Build and launch:**
   ```bash
   docker compose up --build -d
   ```
   Open `http://localhost:8765` in your browser, click **Operator Auth** in the top bar, and enter the `AEGIS_OPERATOR_TOKEN` from `.env`. Persistent state and SQLite runs are stored in `./data` (mounted to `/data`).

> **Targeting host services from Docker:** Use `http://host.docker.internal:<port>/...` (for example `http://host.docker.internal:11434/v1/chat/completions` for Ollama).

> **Security notes:** Set `AEGIS_CREDENTIAL_KEY` in container/non-local environments for AES-256-GCM encrypted provider credential storage. Non-interactive `--operator-auth` requires `AEGIS_OPERATOR_TOKEN`.

## Local Development

```bash
# Python backend & dev dependencies
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

# Build frontend
npm --prefix web ci
npm --prefix web run build

# Start AEGIS Web locally
AEGIS_OPERATOR_TOKEN="replace-with-16-char-token" python -m web.server \
  --state-dir ./data \
  --clean-research \
  --operator-auth
```

## Verification

```bash
# Lint Python code
python -m ruff check app web

# Typecheck and build frontend
npm --prefix web run build
```
