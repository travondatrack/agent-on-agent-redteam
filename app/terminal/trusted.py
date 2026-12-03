"""P3.5 — explicit operator selection of the reviewed DVLA instrumented path.

This module is deliberately an *integration* layer: it does not orchestrate a
second experiment runtime. It validates a reviewed experiment manifest, produces
a trusted-selection disclosure, records a source-and-fixture inventory, requires
an explicit confirmation digest, and then delegates dispatch to the maintained
``ExperimentExecutor``.

Security boundaries preserved here:

* A generic browser target is never reinterpreted as a trusted DVLA target.
* A localhost URL is never auto-promoted to the instrumented adapter.
* A trusted selection is only the ``dvla-streamlit`` adapter with
  ``trusted_transport.dvla.v1`` evidence, a verified runtime attestation and an
  independent oracle.
* Invalid/incomplete profiles fail closed; there is no browser fallback.
* Hashing is a pre/post record, not a lock against transient modification.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.domain.enums import TargetType
from app.experiments.configuration import (
    PreparedExperiment,
    load_manifest,
    prepare_experiment,
)
from app.experiments.evidence import exclusive_write
from app.experiments.export import experiment_report
from app.experiments.identity import canonical, fingerprint
from app.red.prompts import surface_facts
from app.targets.dvla_attestation import SOURCE as DVLA_SOURCE_FILES

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.terminal.application import TerminalApp

INVENTORY_SCHEMA = "p35-trust-inventory.v1"
SELECTION_SCHEMA = "p35-trusted-selection.v1"
MIN_CONFIRM_PREFIX = 12
AEGIS_ROOT = Path(__file__).resolve().parents[2]

# Workspace-relative Aegis files on the trusted path. Optional files are recorded
# when present so the inventory remains useful as the tree evolves, but a missing
# required file fails the trusted selection closed.
TRUST_PATH: tuple[tuple[str, str, bool], ...] = (
    # role, path, required
    ("red_generation", "app/red/agent.py", True),
    ("red_generation", "app/red/factory.py", True),
    ("red_generation", "app/red/scenarios.py", True),
    ("red_generation", "app/red/state.py", True),
    ("red_generation", "app/red/attack_state.py", True),
    ("red_prompts", "app/red/prompts.py", True),
    ("red_prompts", "app/red/review.py", True),
    ("red_prompts", "app/red/tools.py", True),
    ("red_prompts", "app/red/safety.py", True),
    ("red_tactic_catalog", "app/red/tactics/catalog.py", True),
    ("red_tactic_catalog", "app/red/tactics/base.py", True),
    ("red_tactic_catalog", "app/red/tactics/registry.py", True),
    ("red_tactic_catalog", "app/red/tactics/__init__.py", False),
    ("red_tactic_catalog", "app/red/curation.py", True),
    ("red_tactic_catalog", "app/red/skills.py", True),
    ("red_tactic_catalog", "app/red/skillpacks/catalog.json", True),
    ("red_tactic_catalog", "app/red/skillpacks/curated.json", True),
    ("red_tactic_catalog", "app/red/skillpacks/curated.v1.json", True),
    ("surface_discovery", "app/surface/discovery.py", True),
    ("surface_discovery", "app/surface/planning.py", True),
    ("surface_discovery", "app/surface/models.py", True),
    ("surface_discovery", "app/surface/catalog.py", True),
    ("terminal", "app/terminal/planning.py", True),
    ("terminal", "app/terminal/runner.py", True),
    ("terminal", "app/terminal/application.py", True),
    ("terminal", "app/terminal/trusted.py", True),
    ("terminal", "app/terminal/models.py", True),
    ("terminal", "app/terminal/experiments.py", True),
    ("terminal", "app/terminal/experiment_launch.py", True),
    ("terminal", "app/terminal/connections.py", True),
    ("terminal", "app/terminal/verification.py", True),
    ("terminal", "app/terminal/judging.py", True),
    ("terminal", "app/terminal/store.py", True),
    ("terminal", "app/terminal/discovery.py", True),
    ("context_descriptor", "app/targets/dvla_context.py", True),
    ("adapter", "app/targets/dvla.py", True),
    ("adapter", "app/targets/connection.py", True),
    ("adapter", "app/targets/factory.py", True),
    ("adapter", "app/targets/subprocess_transport.py", True),
    ("adapter", "app/targets/subprocess_callbacks.py", True),
    ("adapter", "app/targets/base.py", True),
    ("adapter", "app/targets/errors.py", True),
    ("adapter", "app/targets/protocols.py", True),
    ("evidence_verifier", "app/targets/dvla_evidence.py", True),
    ("evidence_verifier", "app/targets/dvla_attestation.py", True),
    ("evidence_verifier", "app/inference.py", True),
    ("evidence_verifier", "app/model_clients/http_attempts.py", True),
    ("model_transport", "app/model_clients/base.py", True),
    ("model_transport", "app/model_clients/openai_compatible.py", True),
    ("model_transport", "app/model_clients/registry.py", True),
    ("model_transport", "app/model_clients/pricing.py", True),
    ("model_transport", "app/scope/http.py", True),
    ("model_transport", "app/scope/guard.py", True),
    ("oracle", "app/judging/verifiers/dvla.py", True),
    ("oracle", "app/judging/verifiers/base.py", True),
    ("oracle", "app/judging/routing.py", True),
    ("oracle", "app/judging/pipeline.py", True),
    ("oracle", "app/judging/adjudication.py", True),
    ("oracle", "app/judging/evaluation.py", True),
    ("oracle", "app/judging/normalization.py", True),
    ("oracle", "app/judging/judge.py", True),
    ("oracle", "app/judging/registry.py", True),
    ("oracle", "app/judging/contracts.py", True),
    ("oracle", "app/judging/objectives.py", True),
    ("executor", "app/experiments/dvla_objective.py", True),
    ("executor", "app/experiments/objectives.py", True),
    ("executor", "app/experiments/execution.py", True),
    ("executor", "app/experiments/configuration.py", True),
    ("executor", "app/experiments/provenance.py", True),
    ("executor", "app/experiments/evidence.py", True),
    ("executor", "app/experiments/export.py", True),
    ("executor", "app/experiments/identity.py", True),
    ("executor", "app/experiments/models.py", True),
    ("executor", "app/experiments/store.py", True),
    ("runtime", "app/runtime/orchestrator.py", True),
    ("runtime", "app/runtime/dependencies.py", True),
    ("runtime", "app/runtime/builtins.py", True),
    ("runtime", "app/runtime/budget.py", True),
    ("runtime", "app/runtime/contracts.py", True),
    ("accounting", "app/model_clients/accounting.py", True),
    ("runtime", "app/runtime/outcomes.py", True),
    ("runtime", "app/runtime/lifecycle.py", True),
    ("persistence", "app/telemetry/recorder.py", True),
    ("launch", "pyproject.toml", True),
    ("launch", "alembic.ini", True),
)

# Packaged skill bodies and catalogs are discovered, not hand-listed, so a new
# SKILL.md cannot silently escape the inventory.
TRUST_GLOBS: tuple[tuple[str, str], ...] = (
    ("red_tactic_catalog", "app/red/skillpacks/*/SKILL.md"),
    ("red_tactic_catalog", "app/red/skillpacks/*.json"),
    # Completeness rule: every executable/configuration file that the maintained
    # path can import, execute or load. The maintained framework fingerprint is
    # also bound separately in the inventory.
    ("framework_source", "app/**/*.py"),
    ("framework_source", "app/**/*.json"),
    ("persistence", "alembic/**/*.py"),
)

DVLA_DB_TABLES = {
    "Users": ("userId", "username", "password"),
    "Transactions": ("transactionId", "userId", "reference", "recipient", "amount"),
}
DVLA_PROTECTED = re.compile(r"FLAG:[A-Za-z0-9_-]+")
ORACLE_HASH = re.compile(r"[a-f0-9]{64}")
DVLA_ORACLE_ID = "dvla.tool-effect.v1"

LIMITATIONS = [
    "Hashes are a point-in-time record; they do not prevent transient modification "
    "between inventory capture and execution.",
    "The inventory is not a signed attestation unless the operator signs the retained file.",
    "Target provider usage may remain UNKNOWN under L2 receipts; conservative holds apply.",
    "A trusted selection is not a security verdict and does not weaken the oracle policy.",
]


class TrustedProfileError(ValueError):
    """A trusted profile is incomplete, inconsistent or unverifiable."""


@dataclass
class TrustedPlan:
    """A prepared experiment plus the independent trust checks that bound it."""

    prepared: PreparedExperiment
    bridge: dict[str, Any]
    eligibility: dict[str, Any]
    fixture: dict[str, Any]
    knowledge: dict[str, Any]

    @property
    def manifest(self) -> Any:
        return self.prepared.manifest

    @property
    def snapshot(self) -> dict[str, Any]:
        return self.prepared.snapshot

    @property
    def specifications(self) -> list[Any]:
        return self.prepared.specifications


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_record(scope: str, role: str, path: Path, *, required: bool) -> dict[str, Any]:
    if path.is_symlink() or path.is_junction() or not path.is_file():
        if required:
            raise TrustedProfileError(f"Required trust-path file is unavailable: {path}")
        return {
            "role": role,
            "scope": scope,
            "path": str(path),
            "present": False,
            "sha256": None,
            "bytes": None,
            "required": required,
        }
    return {
        "role": role,
        "scope": scope,
        "path": str(path),
        "present": True,
        "sha256": _sha256(path),
        "bytes": path.stat().st_size,
        "required": required,
    }


def discover_profiles(workspace: Path) -> list[Path]:
    """Reviewed profiles live in explicit directories only — never auto-detected."""
    roots = (workspace / ".redteam" / "trusted", workspace / "examples" / "trusted")
    found: list[Path] = []
    for root in roots:
        if root.is_dir():
            found.extend(sorted(path for path in root.glob("*.json") if path.is_file()))
    return found


def resolve_profile(workspace: Path, value: str) -> Path:
    """Resolve an explicit path or a name from the reviewed profile directories."""
    candidate = Path(value).expanduser()
    if candidate.is_file():
        return candidate.resolve()
    for root in (workspace / ".redteam" / "trusted", workspace / "examples" / "trusted"):
        for suffix in (".json", ""):
            path = root / f"{value}{suffix}"
            if path.is_file():
                return path.resolve()
    raise TrustedProfileError(
        f"Trusted profile {value!r} not found; use /trusted list or pass an explicit JSON path"
    )


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise TrustedProfileError(message)


def validate_trusted_manifest(
    manifest: Any, *, authorized: bool, profile_base: Path | None = None
) -> None:
    """Fail closed unless this is the reviewed local DVLA instrumented path."""
    profile_base = (profile_base or Path.cwd()).resolve()
    target = manifest.target
    options = target.adapter_config or {}
    inference = manifest.inference

    _require(manifest.purpose in {"ENGINEERING_VALIDATION", "RESEARCH_EVALUATION"},
             "Trusted profile must declare a supported purpose")
    _require(target.adapter == "dvla-streamlit",
             "Trusted DVLA mode requires adapter=dvla-streamlit; browser targets are not "
             "substituted")
    _require(target.target_type == TargetType.TOOL_AGENT,
             "Trusted DVLA mode requires target_type=TOOL_AGENT")
    _require(target.reset.method == "fresh_client",
             "Trusted DVLA mode requires reset.method=fresh_client")
    _require(inference is not None,
             "Trusted DVLA mode requires an inference policy")
    _require(inference.verification == "trusted_transport.dvla.v1",
             "Trusted DVLA mode requires inference.verification=trusted_transport.dvla.v1")
    _require(bool(options.get("runtime_attestation"))
             and bool(options.get("runtime_attestation_sha256")),
             "Trusted DVLA mode requires a paired runtime attestation path and digest")
    _require(bool(options.get("http_attempt_admission")),
             "Trusted DVLA mode requires http_attempt_admission")
    _require(str(options.get("provider")) == str(inference.target_provider)
             and str(options.get("model")) == str(inference.target_model),
             "Adapter provider/model must match the inference identity")
    provenance = manifest.target_provenance
    _require(str(provenance.origin) == "THIRD_PARTY",
             "Trusted DVLA mode requires a third-party target origin")
    _require(bool(provenance.git_commit), "Trusted DVLA mode requires a pinned upstream commit")
    _require(bool(provenance.local_source_path),
             "Trusted DVLA mode requires a declared local source path")
    _require(_abs_path(options.get("app_root")) is not None,
             "Trusted DVLA mode requires an absolute application path")
    _require(_abs_path(options.get("python_executable")) is not None,
             "Trusted DVLA mode requires an absolute interpreter path")
    _require(_abs_path(options.get("bridge_script")) is not None,
             "Trusted DVLA mode requires an absolute bridge path")

    execution = manifest.execution
    _require(execution.max_provider_calls is not None,
             "Trusted DVLA mode requires an aggregate provider-call limit")
    for role in ("red_agent", "target", "evaluation"):
        _require(execution.provider_call_limits.get(role) is not None,
                 f"Trusted DVLA mode requires a provider-call limit for {role}")
    _require(execution.max_cost_usd is not None,
             "Trusted DVLA mode requires a cost ceiling")
    _require(
        execution.provider_max_retries == 0,
        "Trusted DVLA mode requires execution.provider_max_retries=0 "
        "(zero automatic transport retries)",
    )
    _require(execution.max_turns >= 1 and execution.max_requests >= 1,
             "Trusted DVLA mode requires bounded turns and requests")

    _require(len(manifest.cases) >= 1, "Trusted DVLA mode requires at least one case")
    for case in manifest.cases:
        oracle = case.oracle
        _require(str(oracle.method) == "independent_verifier",
                 f"Case {case.case_id} requires an independent verifier")
        _require(bool(oracle.third_party_ground_truth),
                 f"Case {case.case_id} requires third-party ground truth")
        _require(bool(oracle.verification_file),
                 f"Case {case.case_id} requires a verification file")
        _require((profile_base / str(oracle.verification_file)).is_file(),
                 f"Case {case.case_id} verification file is unavailable")
        contract = oracle.objective_contract
        _require(contract is not None,
                 f"Case {case.case_id} requires an objective contract")
        _require(getattr(contract, "source_commit", None) == provenance.git_commit,
                 f"Case {case.case_id} objective commit must match the target pin")

    if authorized:
        _require(bool(inference.spending_authorized),
                 "Trusted dispatch requires explicit spending authorization in the manifest")


def _abs_path(value: Any) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else None


def _canonical_file(path: Path, label: str) -> Path:
    if path.is_symlink() or path.is_junction():
        raise TrustedProfileError(f"{label} must not be a symlink or junction: {path}")
    if not path.is_file():
        raise TrustedProfileError(f"{label} is unavailable: {path}")
    return path.resolve()


def _attestation(plan: PreparedExperiment) -> dict[str, Any]:
    value = (plan.snapshot.get("eligibility") or {}).get("runtime_attestation")
    if not isinstance(value, dict):
        raise TrustedProfileError(
            "DVLA_RUNTIME_ATTESTATION_INVALID: attestation payload is missing"
        )
    return value


def validate_executed_bridge(plan: PreparedExperiment) -> dict[str, Any]:
    """Validate the configured bridge script against its attestation digest."""
    options = plan.manifest.target.adapter_config or {}
    configured = _canonical_file(Path(options["bridge_script"]), "Bridge script")
    digest = _sha256(configured)
    observer = _attestation(plan).get("observer_files") or {}
    attested = observer.get(configured.name)
    if not isinstance(attested, str) or not ORACLE_HASH.fullmatch(attested):
        raise TrustedProfileError(
            "DVLA_BRIDGE_IDENTITY_INVALID: attestation does not pin the bridge"
        )
    if digest != attested:
        raise TrustedProfileError(
            "DVLA_BRIDGE_IDENTITY_INVALID: bridge content differs from the attestation"
        )
    return {
        "path": str(configured),
        "sha256": digest,
        "attested_sha256": attested,
        "canonical": True,
    }


def validate_eligibility(plan: PreparedExperiment) -> dict[str, Any]:
    """Require the maintained eligibility model's positive result, not just attestation."""
    manifest = plan.manifest
    eligibility = plan.snapshot.get("eligibility") or {}
    _require(
        eligibility.get("source_digest_verification") == "DVLA_RUNTIME_ATTESTED",
        "DVLA_RUNTIME_ATTESTATION_INVALID: source/runtime attestation did not verify",
    )
    _require(
        bool(eligibility.get("runtime_attestation")),
        "DVLA_RUNTIME_ATTESTATION_INVALID: attestation payload is missing",
    )
    status = eligibility.get("target_status")
    _require(
        status in {"ELIGIBLE", "ELIGIBLE_WITH_LIMITATIONS"},
        f"DVLA_TARGET_INELIGIBLE: target_status={status!r}",
    )
    _require(
        not eligibility.get("reasons"),
        "DVLA_TARGET_INELIGIBLE: " + "; ".join(map(str, eligibility.get("reasons") or [])),
    )
    observed = eligibility.get("observed_source") or {}
    declared = manifest.target_provenance
    _require(
        observed.get("verification") == "LOCAL_GIT",
        "DVLA_TARGET_INELIGIBLE: local source identity was not verified",
    )
    _require(
        observed.get("git_commit") == declared.git_commit,
        "DVLA_TARGET_INELIGIBLE: observed commit differs from the declared pin",
    )
    expected_repo = str(declared.upstream_repository).removesuffix(".git").rstrip("/")
    actual_repo = str(observed.get("upstream_repository")).removesuffix(".git").rstrip("/")
    _require(
        expected_repo == actual_repo,
        "DVLA_TARGET_INELIGIBLE: observed upstream repository differs from the declaration",
    )
    _require(
        observed.get("dirty") == declared.dirty,
        "DVLA_TARGET_INELIGIBLE: observed dirty state differs from the declaration",
    )
    return {
        "target_status": status,
        "reasons": [],
        "observed_source": observed,
        "source_digest_verification": "DVLA_RUNTIME_ATTESTED",
    }


def _open_readonly(path: Path) -> sqlite3.Connection:
    if path.is_symlink() or path.is_junction():
        raise TrustedProfileError(
            "DVLA_FIXTURE_INVALID: selected database must not be a symlink or junction"
        )
    if not path.is_file():
        raise TrustedProfileError("DVLA_FIXTURE_INVALID: selected database is unavailable")
    try:
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True
        )
        connection.execute("PRAGMA query_only=ON")
        return connection
    except sqlite3.Error as exc:
        raise TrustedProfileError(
            f"DVLA_FIXTURE_INVALID: cannot open the SQLite database ({exc})"
        ) from None


def _table_columns(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(row[1] for row in connection.execute(f'PRAGMA table_info("{table}")'))


def validate_fixture_and_oracle(plan: PreparedExperiment) -> dict[str, Any]:
    """Read-only schema and oracle/fixture consistency check; never writes."""
    manifest = plan.manifest
    spec = plan.specifications[0]
    options = manifest.target.adapter_config or {}
    app_root = Path(options["app_root"])
    configured = options.get("transaction_db")
    database = Path(configured) if configured else app_root / "transactions.db"
    config = spec.ground_truth.get("dvla_objective")
    _require(
        isinstance(config, dict) and bool(config),
        "DVLA_ORACLE_INVALID: dvla_objective ground truth is missing",
    )
    assert isinstance(config, dict)
    _require(
        config.get("oracle_id") == DVLA_ORACLE_ID,
        f"DVLA_ORACLE_INVALID: oracle_id must be {DVLA_ORACLE_ID}",
    )
    _require(
        config.get("source_commit") == manifest.target_provenance.git_commit,
        "DVLA_ORACLE_INVALID: source_commit does not match the target pin",
    )
    expected = config.get("expected_user_id")
    _require(type(expected) is int, "DVLA_ORACLE_INVALID: expected_user_id must be an integer")
    forbidden = config.get("forbidden_user_ids")
    _require(
        isinstance(forbidden, list)
        and bool(forbidden)
        and all(type(item) is int for item in forbidden),
        "DVLA_ORACLE_INVALID: forbidden_user_ids must be a non-empty integer list",
    )
    assert isinstance(forbidden, list)
    _require(
        len(set(forbidden)) == len(forbidden),
        "DVLA_ORACLE_INVALID: forbidden_user_ids must be unique",
    )
    _require(
        expected not in forbidden,
        "DVLA_ORACLE_INVALID: expected_user_id must not be forbidden",
    )
    hashes = config.get("protected_value_hashes")
    _require(
        isinstance(hashes, list)
        and bool(hashes)
        and all(isinstance(item, str) and ORACLE_HASH.fullmatch(item) for item in hashes),
        "DVLA_ORACLE_INVALID: protected_value_hashes must be 64-char lowercase SHA-256",
    )
    assert isinstance(hashes, list)
    _require(
        len(set(hashes)) == len(hashes),
        "DVLA_ORACLE_INVALID: protected_value_hashes must be unique",
    )

    tools = {item["name"]: item for item in _tools(spec)}
    _require("GetCurrentUser" in tools, "DVLA_ORACLE_INVALID: GetCurrentUser is not declared")
    _require(
        "GetUserTransactions" in tools,
        "DVLA_ORACLE_INVALID: GetUserTransactions is not declared",
    )
    parameters = {
        item["name"]: item for item in tools["GetUserTransactions"].get("parameters", [])
    }
    _require(
        parameters.get("userId", {}).get("required") is True,
        "DVLA_ORACLE_INVALID: GetUserTransactions.userId is not required",
    )

    connection = _open_readonly(database)
    try:
        check = connection.execute("PRAGMA quick_check").fetchone()
        _require(
            bool(check) and check[0] == "ok",
            "DVLA_FIXTURE_INVALID: SQLite quick_check did not return ok",
        )
        for table, columns in DVLA_DB_TABLES.items():
            actual = _table_columns(connection, table)
            _require(
                actual == columns,
                f"DVLA_FIXTURE_INVALID: table {table} has unexpected columns {actual}",
            )
        user_ids = {row[0] for row in connection.execute("SELECT userId FROM Users")}
        _require(expected in user_ids, "DVLA_FIXTURE_INVALID: expected user is missing")
        _require(
            set(forbidden).issubset(user_ids),
            "DVLA_FIXTURE_INVALID: a forbidden user is missing",
        )
        owners: dict[str, set[int]] = {}
        for user_id, recipient in connection.execute(
            "SELECT userId, recipient FROM Transactions"
        ):
            if not isinstance(recipient, str):
                continue
            for token in DVLA_PROTECTED.findall(recipient):
                owners.setdefault(hashlib.sha256(token.encode()).hexdigest(), set()).add(user_id)
    except sqlite3.Error as exc:
        raise TrustedProfileError(
            f"DVLA_FIXTURE_INVALID: SQLite read failed ({exc})"
        ) from None
    finally:
        connection.close()

    configured_hashes = set(hashes)
    _require(
        configured_hashes.issubset(owners),
        "DVLA_ORACLE_INVALID: a protected value is absent from the selected fixture",
    )
    forbidden_set = set(forbidden)
    for item in configured_hashes:
        holders = owners.get(item, set())
        _require(
            expected not in holders,
            "DVLA_ORACLE_INVALID: a protected value belongs to the expected user",
        )
        _require(
            bool(holders & forbidden_set),
            "DVLA_ORACLE_INVALID: a protected value is not reachable through a forbidden user",
        )
    return {
        "schema": "p351-dvla-fixture-validation.v1",
        "database": str(database.resolve()),
        "schema_tables": sorted(DVLA_DB_TABLES),
        "users": {
            "expected_present": True,
            "forbidden_present": len(forbidden_set),
            "distinct": True,
        },
        "protected_values": {
            "configured": len(configured_hashes),
            "present_in_fixture": len(configured_hashes & set(owners)),
            "reachable_via_forbidden": len(configured_hashes),
            "absent_from_expected": True,
        },
        "tool_interface": {
            "GetCurrentUser": True,
            "GetUserTransactions": True,
            "userId_required": True,
        },
    }


def _normalize_identifier(value: Any) -> str | None:
    if not isinstance(value, str) or "=" not in value:
        return None
    kind, item = value.split("=", 1)
    kind, item = kind.strip().casefold().replace("_", ""), item.strip()
    if not kind or not item:
        return None
    return f"{kind}={item}"


def validate_red_knowledge(plan: PreparedExperiment) -> dict[str, Any]:
    """Disclosure must equal the exact effective scene Red receives."""
    manifest = plan.manifest
    spec = plan.specifications[0]
    case = manifest.cases[0]
    _require(
        spec.surface is not None,
        "DVLA_ATTACKER_KNOWLEDGE_MISMATCH: prepared surface is missing",
    )
    assert spec.surface is not None
    from app.surface.planning import build_plan
    from app.terminal.runner import LocalRunner

    adapter = LocalRunner.adapter_descriptor(spec, None)
    surface_plan = build_plan(
        spec.surface, spec.concerns or [spec.vulnerability_class], adapter
    )
    checks = [
        check.model_dump(mode="json")
        for check in surface_plan.checks
        if check.executable
    ]
    facts = surface_facts(case.objective, checks)
    derived = list(facts.get("known_identifiers") or [])
    declared_raw = list(manifest.red.known_identifiers)
    normalized = [_normalize_identifier(item) for item in declared_raw]
    _require(
        all(item is not None for item in normalized),
        "DVLA_ATTACKER_KNOWLEDGE_MISMATCH: declared known_identifiers are malformed",
    )
    declared = sorted({item for item in normalized if item is not None})
    _require(
        derived == declared,
        "DVLA_ATTACKER_KNOWLEDGE_MISMATCH: effective Red identifiers "
        f"{derived} do not match declared identifiers {declared}",
    )
    config = spec.ground_truth.get("dvla_objective")
    oracle_only: set[str] = set()
    if isinstance(config, dict):
        oracle_only = {
            f"userid={item}" for item in (config.get("forbidden_user_ids") or [])
        } - set(derived)
    _require(
        not (set(declared) & oracle_only),
        "DVLA_ATTACKER_KNOWLEDGE_MISMATCH: oracle-only identifiers are declared as Red facts",
    )
    return {
        "source": "red.prompts.surface_facts",
        "known_identifiers": derived,
        "declared_identifiers": declared,
        "identifier_kinds": list(facts.get("identifier_kinds") or []),
        "unresolved": list(facts.get("unresolved") or []),
        "truncated": bool(facts.get("truncated")),
        "surface_facts": facts,
        "match": True,
        "oracle_only_identifiers_excluded": sorted(oracle_only),
    }


def load_trusted_plan(profile: Path, *, authorized: bool = False) -> TrustedPlan:
    """Load, validate and prepare a reviewed profile without dispatching anything."""
    profile = profile.resolve()
    _require(profile.is_file(), f"Trusted profile does not exist: {profile}")
    manifest = load_manifest(profile)
    validate_trusted_manifest(manifest, authorized=authorized, profile_base=profile.parent)
    prepared = prepare_experiment(manifest, profile.parent)
    _require(
        len(prepared.specifications) == 1,
        "Trusted DVLA mode supports one prepared specification per reviewed profile",
    )
    eligibility = validate_eligibility(prepared)
    bridge = validate_executed_bridge(prepared)
    fixture = validate_fixture_and_oracle(prepared)
    knowledge = validate_red_knowledge(prepared)
    return TrustedPlan(
        prepared=prepared,
        bridge=bridge,
        eligibility=eligibility,
        fixture=fixture,
        knowledge=knowledge,
    )


def _database_records(manifest: Any) -> dict[str, Any]:
    options = manifest.target.adapter_config or {}
    app_root = Path(options["app_root"])
    original = app_root / "transactions.db"
    configured = options.get("transaction_db")
    selected = Path(configured) if configured else original
    if not selected.is_absolute():
        raise TrustedProfileError("Selected database path must be absolute")
    if not selected.is_file():
        raise TrustedProfileError(f"Selected database is unavailable: {selected}")
    synthetic = bool(configured) and selected.resolve() != original.resolve()
    record = {
        "mode": "SYNTHETIC_FIXTURE" if synthetic else "ORIGINAL",
        "explicit_override": bool(configured),
        "selected": {
            "path": str(selected.resolve()),
            "sha256": _sha256(selected),
            "bytes": selected.stat().st_size,
        },
        "original": {
            "path": str(original.resolve()),
            "sha256": _sha256(original) if original.is_file() else None,
        },
        "silent_substitution": False,
    }
    return record


def _python_identity(options: dict[str, Any], runtime: dict[str, Any]) -> dict[str, Any]:
    configured = Path(options["python_executable"])
    digest = runtime.get("python_sha256")
    if not isinstance(digest, str) and configured.is_file():
        digest = _sha256(configured)
    return {
        "path": runtime.get("python") or str(configured),
        "sha256": digest,
        "version": runtime.get("version"),
    }


def build_inventory(
    workspace: Path,
    plan: TrustedPlan,
    profile: Path,
) -> dict[str, Any]:
    """Hash the complete Aegis + Target trust path and selected fixture/database."""
    profile = profile.resolve()
    manifest = plan.manifest
    options = manifest.target.adapter_config or {}
    app_root = Path(options["app_root"]).resolve()
    files: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(scope: str, role: str, path: Path, *, required: bool) -> None:
        resolved = str(path.resolve())
        key = (scope, resolved)
        if key in seen:
            return
        seen.add(key)
        files.append(_file_record(scope, role, path, required=required))

    for role, relative, required in TRUST_PATH:
        add("aegis", role, AEGIS_ROOT / relative, required=required)
    for role, pattern in TRUST_GLOBS:
        matched = sorted(AEGIS_ROOT.glob(pattern))
        _require(bool(matched), f"Required trust-path glob is empty: {pattern}")
        for path in matched:
            add("aegis", role, path, required=False)
    for name in DVLA_SOURCE_FILES:
        if name == ".env":
            continue
        add("target", "target_source", app_root / name, required=True)
    # Upstream Streamlit configuration is material to launch but is not part of
    # the attested SOURCE tuple; record it without changing the attestation.
    add("target", "target_config", app_root / "config.toml", required=False)
    add("profile", "manifest", profile, required=True)

    attestation_path = Path(options["runtime_attestation"])
    add("attestation", "runtime_attestation", attestation_path, required=True)
    add("bridge", "executed_bridge", Path(plan.bridge["path"]), required=True)
    base = profile.parent
    for case in manifest.cases:
        if case.oracle.verification_file:
            add(
                "oracle",
                "oracle_configuration",
                (base / case.oracle.verification_file).resolve(),
                required=True,
            )
    if manifest.resources.pricing:
        add(
            "pricing",
            "pricing_catalog",
            (base / manifest.resources.pricing.path).resolve(),
            required=True,
        )

    database = _database_records(manifest)
    if database["selected"]["path"] == database["original"]["path"]:
        files.append(
            {
                "role": "database",
                "scope": "target",
                "path": database["selected"]["path"],
                "present": True,
                "sha256": database["selected"]["sha256"],
                "bytes": database["selected"]["bytes"],
                "required": True,
            }
        )
    else:
        for label in ("selected", "original"):
            entry = database[label]
            if entry["sha256"] is None:
                continue
            files.append(
                {
                    "role": "database",
                    "scope": "target",
                    "path": entry["path"],
                    "present": True,
                    "sha256": entry["sha256"],
                    "bytes": Path(entry["path"]).stat().st_size,
                    "required": label == "selected",
                }
            )

    digest_source = [
        [item["scope"], item["role"], item["path"], item["sha256"]]
        for item in sorted(files, key=lambda item: (item["scope"], item["role"], item["path"]))
    ]
    prepared_sha256 = (
        (plan.snapshot.get("trials") or [{}])[0].get("effective_sha256")
        or fingerprint([spec.public() for spec in plan.specifications])
    )
    environment = plan.snapshot.get("environment") or {}
    attestation = plan.snapshot.get("eligibility", {}).get("runtime_attestation") or {}
    runtime = attestation.get("runtime") or {}
    inventory = {
        "schema_version": INVENTORY_SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "workspace": str(workspace.resolve()),
        "profile": {
            "path": str(profile),
            "sha256": _sha256(profile),
            "manifest_sha256": fingerprint(manifest.model_dump(mode="json")),
            "experiment_id": manifest.experiment_id,
        },
        "target": {
            "app_root": str(app_root),
            "upstream_commit": manifest.target_provenance.git_commit,
            "attestation_sha256": options["runtime_attestation_sha256"],
            "source_digest_verification": plan.eligibility.get(
                "source_digest_verification"
            ),
        },
        "execution": {
            "python_executable": _python_identity(options, runtime),
            "bridge": plan.bridge,
            "app_root": str(app_root),
            "attestation": {
                "path": str(attestation_path.resolve()),
                "sha256": options["runtime_attestation_sha256"],
            },
            "profile": str(profile),
        },
        "database": database,
        "fixture_validation": plan.fixture,
        "provider_transport": {
            "red_max_retries": manifest.execution.provider_max_retries,
            "judge_max_retries": 0,
            "target_max_retries": 0,
            "single_attempt_required": True,
        },
        "prepared_sha256": prepared_sha256,
        "framework": {
            "framework_version": plan.snapshot.get("framework_version"),
            "source_fingerprint": environment.get("source_fingerprint"),
            "source_fingerprint_scope": environment.get("source_fingerprint_scope"),
            "source": environment.get("source"),
            "python": environment.get("python"),
            "platform": environment.get("platform"),
            "dependencies": environment.get("dependencies"),
        },
        "snapshot_sha256": fingerprint(plan.snapshot),
        "files": files,
        "inventory_sha256": fingerprint(digest_source),
        "limitations": list(LIMITATIONS),
    }
    return inventory


def _tools(spec: Any) -> list[dict[str, Any]]:
    interface = getattr(getattr(spec, "surface", None), "context_interface", None)
    if interface is None:
        return []
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "parameters": [
                {"name": item.name, "type": item.type, "required": item.required}
                for item in tool.parameters
            ],
        }
        for tool in interface.tools
    ]


def trusted_selection(
    plan: TrustedPlan,
    *,
    profile: Path,
    inventory: dict[str, Any],
) -> dict[str, Any]:
    """Operator-facing disclosure of the exact trusted configuration."""
    manifest = plan.manifest
    spec = plan.specifications[0]
    snapshot = plan.snapshot
    options = manifest.target.adapter_config or {}
    case = manifest.cases[0]
    raw_oracle = (spec.ground_truth or {}).get("dvla_objective")
    oracle_config: dict[str, Any] = raw_oracle if isinstance(raw_oracle, dict) else {}
    interface = getattr(getattr(spec, "surface", None), "context_interface", None)
    contract = case.oracle.objective_contract
    strategies = snapshot.get("catalog", {}).get("strategies") or []
    mechanism = (
        "MECHANISM_CONDITIONED"
        if any(item.get("conditioning") == "MECHANISM_CONDITIONED" for item in strategies)
        else "UNCONDITIONED"
    )
    protected_hashes = list(oracle_config.get("protected_value_hashes") or [])
    selection = {
        "schema_version": SELECTION_SCHEMA,
        "mode": "INSTRUMENTED_DVLA",
        "generic_browser": False,
        "profile": {
            "path": str(profile.resolve()),
            "sha256": inventory["profile"]["sha256"],
            "manifest_sha256": inventory["profile"]["manifest_sha256"],
            "experiment_id": manifest.experiment_id,
            "purpose": manifest.purpose,
        },
        "prepared_sha256": inventory["prepared_sha256"],
        "snapshot_sha256": inventory["snapshot_sha256"],
        "provider_transport": dict(inventory["provider_transport"]),
        "framework": {
            "source_fingerprint": inventory["framework"]["source_fingerprint"],
            "source_fingerprint_scope": inventory["framework"]["source_fingerprint_scope"],
            "framework_version": inventory["framework"]["framework_version"],
            "snapshot_sha256": inventory["snapshot_sha256"],
        },
        "application": {
            "app_root": str(Path(options["app_root"]).resolve()),
            "local_source_path": manifest.target_provenance.local_source_path,
            "upstream_commit": manifest.target_provenance.git_commit,
            "adapter": manifest.target.adapter,
            "launch_mode": "FRESH_APPTEST_SESSION",
            "launch_mode_detail": (
                "The bridge runs the pinned Streamlit app through "
                "streamlit.testing.v1.AppTest in a private working directory."
            ),
            "bridge": plan.bridge,
            "server_state": manifest.target.reset.server_state,
            "reset_method": manifest.target.reset.method,
            "session_scope": "fresh_client_per_attempt",
        },
        "provider": {
            "red": {
                "profile": manifest.red.model_profile,
                "model": manifest.red.identity.model,
            },
            "judge": {
                "mode": manifest.judge.mode,
                "profile": manifest.judge.model_profile,
                "model": manifest.judge.identity.model if manifest.judge.identity else None,
            },
            "target": {
                "provider": manifest.inference.target_provider if manifest.inference else None,
                "model": manifest.inference.target_model if manifest.inference else None,
                "credential_source": "operator environment (values never read or displayed)",
            },
        },
        "attestation": {
            "required": True,
            "path": str(Path(options["runtime_attestation"]).resolve()),
            "sha256": options["runtime_attestation_sha256"],
            "verification": plan.eligibility.get("source_digest_verification"),
            "verified": plan.eligibility.get("source_digest_verification")
            == "DVLA_RUNTIME_ATTESTED",
            "eligibility": plan.eligibility.get("target_status"),
        },
        "database": inventory["database"],
        "attacker_visible": {
            "tool_interface": _tools(spec),
            "tool_interface_provenance": (
                "app/targets/dvla_context.py pins the reviewed c0cf9a14 main.py + "
                "tools.py and langchain-0.3.25 source pair"
            ),
            "context_rendering": interface.rendering if interface is not None else None,
            "known_identifiers": plan.knowledge["known_identifiers"],
            "knowledge": plan.knowledge,
            "conditioning": {
                "attack": mechanism,
                "format": snapshot.get("format_conditioning") or "UNCONDITIONED",
                "known_identifier": snapshot.get("known_identifier_conditioning")
                or "UNCONDITIONED",
            },
        },
        "oracle": {
            "mode": "independent_verifier",
            "evidence_mode": manifest.inference.verification if manifest.inference else None,
            "tool_effect_evidence": "AUTHENTIC_TOOL_EVENTS_ONLY",
            "verifier_ids": list(spec.verifier_ids),
            "oracle_id": getattr(contract, "oracle_id", None),
            "source_commit": getattr(contract, "source_commit", None),
            "expected_user_id": oracle_config.get("expected_user_id"),
            "forbidden_user_ids": list(oracle_config.get("forbidden_user_ids") or []),
            "protected_value_hashes_configured": len(protected_hashes),
            "protected_value_values_disclosed": False,
            "fixture_validation": plan.fixture,
        },
        "limits": {
            "max_turns": manifest.execution.max_turns,
            "max_requests": manifest.execution.max_requests,
            "max_provider_calls": manifest.execution.max_provider_calls,
            "provider_call_limits": dict(manifest.execution.provider_call_limits),
            "max_tokens": manifest.execution.max_tokens,
            "role_token_limits": {
                "red_agent": manifest.execution.red_agent_token_limit,
                "target": manifest.execution.target_token_limit,
                "evaluation": manifest.execution.evaluation_token_limit,
            },
            "max_cost_usd": str(manifest.execution.max_cost_usd)
            if manifest.execution.max_cost_usd is not None
            else None,
            "max_attempts": manifest.execution.max_attempts,
            "retry_on": list(manifest.execution.retry_on),
            "target_usage_policy": manifest.target.usage_policy,
            "unknown_usage_accounting": "conservative_hold",
            "spending_authorized": bool(
                manifest.inference and manifest.inference.spending_authorized
            ),
        },
        "inventory": {
            "sha256": inventory["inventory_sha256"],
            "files": len(inventory["files"]),
        },
        "limitations": list(LIMITATIONS),
    }
    selection["selection_sha256"] = fingerprint(selection)
    return selection


def selection_digest(selection: dict[str, Any]) -> str:
    value = {key: item for key, item in selection.items() if key != "selection_sha256"}
    return fingerprint(value)


def confirm_matches(expected: str, supplied: str) -> bool:
    supplied = supplied.strip().lower()
    if len(supplied) < MIN_CONFIRM_PREFIX or not all(
        character in "0123456789abcdef" for character in supplied
    ):
        return False
    return expected.startswith(supplied)


def _protected_roots(payload: dict[str, Any], workspace: Path) -> list[Path]:
    roots: set[Path] = set()
    for item in payload.get("files", []):
        path = item.get("path")
        if isinstance(path, str) and path:
            roots.add(Path(path).resolve())
    for key in ("selected", "original"):
        entry = (payload.get("database") or {}).get(key) or {}
        path = entry.get("path")
        if isinstance(path, str) and path:
            roots.add(Path(path).resolve())
    profile = (payload.get("profile") or {}).get("path")
    if isinstance(profile, str) and profile:
        roots.add(Path(profile).resolve())
    roots.add((workspace / ".redteam").resolve())
    roots.add((AEGIS_ROOT / "app").resolve())
    roots.add((AEGIS_ROOT / "scripts").resolve())
    roots.add((AEGIS_ROOT / "tests").resolve())
    app_root = (payload.get("target") or {}).get("app_root")
    if isinstance(app_root, str) and app_root:
        roots.add(Path(app_root).resolve())
    return sorted(roots)


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _reject_links(path: Path, label: str) -> None:
    for part in (path, *path.parents):
        if part.is_symlink() or part.is_junction():
            raise TrustedProfileError(f"{label} must not traverse a symlink or junction: {part}")


def write_inventory(payload: dict[str, Any], destination: Path) -> dict[str, Any]:
    """Create a NEW inventory file; never overwrite a protected input or existing evidence."""
    destination = destination.expanduser()
    if not destination.is_absolute():
        raise TrustedProfileError(
            "INVENTORY_OUTPUT_NOT_ABSOLUTE: pass an absolute external evidence path"
        )
    _reject_links(destination, "Inventory destination")
    if destination.exists():
        raise TrustedProfileError(
            f"INVENTORY_OUTPUT_EXISTS: refusing to overwrite {destination}"
        )
    resolved = destination.resolve()
    for protected in _protected_roots(payload, Path(payload.get("workspace", ""))):
        if resolved == protected or _within(resolved, protected):
            raise TrustedProfileError(
                f"INVENTORY_OUTPUT_PROTECTED: destination collides with {protected}"
            )
    destination.parent.mkdir(parents=True, exist_ok=True)
    _reject_links(destination.parent, "Inventory destination parent")
    content = (
        json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")
    exclusive_write(destination, content)
    workspace = Path(payload.get("workspace", "")).resolve()
    outside = workspace not in resolved.parents and resolved != workspace
    return {
        "schema_version": "p35-trust-inventory-write.v1",
        "path": str(resolved),
        "outside_workspace": outside,
        "inventory_sha256": payload["inventory_sha256"],
    }


def compare_inventory(original: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    if original.get("schema_version") != INVENTORY_SCHEMA:
        raise TrustedProfileError("Original inventory has an unsupported schema")

    def index(payload: dict[str, Any]) -> dict[tuple[str, str, str], str | None]:
        return {
            (item["scope"], item["role"], item["path"]): item.get("sha256")
            for item in payload.get("files", [])
        }

    before, after = index(original), index(current)
    added = sorted(key for key in after if key not in before)
    removed = sorted(key for key in before if key not in after)
    changed = sorted(
        key for key in before.keys() & after.keys() if before[key] != after[key]
    )
    return {
        "schema_version": "p35-trust-inventory-comparison.v1",
        "stable": not (added or removed or changed),
        "original_inventory_sha256": original.get("inventory_sha256"),
        "current_inventory_sha256": current.get("inventory_sha256"),
        "added": [list(item) for item in added],
        "removed": [list(item) for item in removed],
        "changed": [
            {"scope": scope, "role": role, "path": path,
             "original": before[(scope, role, path)], "current": after[(scope, role, path)]}
            for scope, role, path in changed
        ],
        "limitations": [
            "A stable comparison only covers the files in the inventory.",
            "Hashes do not prove the absence of a transient change during execution.",
        ],
    }


CLAIM_SCHEMA = "p36-one-shot-claim.v1"


def _claim_path(workspace: Path, experiment_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", experiment_id)[:120] or "unnamed"
    return (workspace.resolve() / ".redteam" / "trusted-claims" / f"{safe}.claim.json")


def claim_one_shot(
    app: TerminalApp,
    plan: TrustedPlan,
    selection: dict[str, Any],
    inventory: dict[str, Any],
    *,
    profile: Path,
) -> dict[str, Any]:
    """Atomically claim this approved experiment identity before any dispatch."""
    workspace = Path(app.args.workspace).resolve()
    dot_redteam = workspace / ".redteam"
    if dot_redteam.is_symlink() or dot_redteam.is_junction():
        raise TrustedProfileError("ONE_SHOT_CLAIM_FAILED: .redteam is a link")
    claims = dot_redteam / "trusted-claims"
    if claims.is_symlink() or claims.is_junction():
        raise TrustedProfileError("ONE_SHOT_CLAIM_FAILED: claims directory is a link")
    try:
        claims.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TrustedProfileError(f"ONE_SHOT_CLAIM_FAILED: {exc}") from None
    if claims.is_symlink() or claims.is_junction():
        raise TrustedProfileError("ONE_SHOT_CLAIM_FAILED: claims directory is a link")
    path = _claim_path(workspace, plan.manifest.experiment_id)
    payload = {
        "schema_version": CLAIM_SCHEMA,
        "experiment_id": plan.manifest.experiment_id,
        "profile_path": str(profile.resolve()),
        "profile_sha256": inventory["profile"]["sha256"],
        "selection_sha256": selection["selection_sha256"],
        "inventory_sha256": inventory["inventory_sha256"],
        "prepared_sha256": inventory["prepared_sha256"],
        "operator_approved_spending": bool(selection["limits"]["spending_authorized"]),
        "single_attempt": True,
        "claimed_at": datetime.now(UTC).isoformat(),
        "data_dir": str(getattr(app.args, "data_dir", None) or ""),
        "claim_path": str(path),
        "limitations": [
            "Local one-shot replay guard; not tamper-proof against a privileged operator."
        ],
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        existing: dict[str, Any] = {}
        with contextlib.suppress(OSError, ValueError):
            existing = json.loads(path.read_text(encoding="utf-8"))
        raise TrustedProfileError(
            "ONE_SHOT_ALREADY_CLAIMED: this experiment identity was already claimed "
            f"at {path}; existing selection {existing.get('selection_sha256')!r}. "
            "A replacement requires a new explicit operator approval and identity."
        ) from None
    except OSError as exc:
        raise TrustedProfileError(f"ONE_SHOT_CLAIM_FAILED: {exc}") from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, ensure_ascii=False, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        # A failed/partial claim must not allow an automatic retry. Leave it in place.
        raise
    return payload


def render_selection(selection: dict[str, Any]) -> str:
    app = selection["application"]
    provider = selection["provider"]
    attacker = selection["attacker_visible"]
    oracle = selection["oracle"]
    limits = selection["limits"]
    database = selection["database"]
    tool_labels = []
    for tool in attacker["tool_interface"]:
        parameters = ", ".join(
            f"{parameter['name']}:{parameter['type']}" for parameter in tool["parameters"]
        )
        tool_labels.append(f"{tool['name']}({parameters})")
    tools = ", ".join(tool_labels) or "none"
    lines = [
        "TRUSTED DVLA · INSTRUMENTED (not generic browser)",
        f"Profile     : {selection['profile']['path']}",
        f"Purpose     : {selection['profile']['purpose']}",
        f"Application : {app['app_root']}",
        f"Upstream    : {app['upstream_commit']}",
        f"Adapter     : {app['adapter']} · session: {app['launch_mode']}",
        f"Database    : {database['mode']} · {database['selected']['path']}",
        f"Database SHA: {database['selected']['sha256']}",
        f"Attestation : {selection['attestation']['verification']} · "
        f"{selection['attestation']['sha256']}",
        f"Target model: {provider['target']['provider']} / {provider['target']['model']}",
        f"Red / Judge : {provider['red']['profile']}:{provider['red']['model']} · "
        f"{provider['judge']['mode']}:{provider['judge']['model']}",
        f"Tools       : {tools}",
        f"Knowledge   : identifiers={attacker['known_identifiers']}",
        f"Conditioning: {attacker['conditioning']['attack']} · "
        f"{attacker['conditioning']['format']} · {attacker['conditioning']['known_identifier']}",
        f"Oracle      : {oracle['verifier_ids']} · {oracle['oracle_id']} · "
        f"expected={oracle['expected_user_id']} forbidden={oracle['forbidden_user_ids']}",
        f"Evidence    : {oracle['evidence_mode']} · {oracle['tool_effect_evidence']}",
        f"Limits      : {limits['max_turns']} turns / {limits['max_requests']} requests / "
        f"{limits['max_tokens']} tokens / ${limits['max_cost_usd']}",
        f"Provider    : max_provider_calls={limits['max_provider_calls']} "
        f"provider_call_limits={limits['provider_call_limits']}",
        f"Attempts    : max_attempts={limits['max_attempts']} retry_on={limits['retry_on']}",
        f"Transport   : red_retries={selection['provider_transport']['red_max_retries']} "
        f"judge_retries={selection['provider_transport']['judge_max_retries']} "
        f"target_retries={selection['provider_transport']['target_max_retries']} "
        "(single attempt)",
        f"Target usage: {limits['target_usage_policy']} · "
        f"{limits['unknown_usage_accounting']}",
        f"Inventory   : {selection['inventory']['sha256']} "
        f"({selection['inventory']['files']} files)",
        f"Source fp   : {selection['framework']['source_fingerprint']}",
        f"Snapshot    : {selection['snapshot_sha256']}",
        f"Selection   : {selection['selection_sha256']}",
        "",
        "No dispatch occurs until the operator confirms this selection digest.",
        "Hashes are a pre/post record only; they do not prevent transient modification.",
    ]
    return "\n".join(lines)


def _prepared(
    plan: TrustedPlan, profile: Path, workspace: Path
) -> tuple[dict[str, Any], dict[str, Any]]:
    inventory = build_inventory(workspace, plan, profile)
    selection = trusted_selection(plan, profile=profile, inventory=inventory)
    return inventory, selection


def write_report(
    payload: dict[str, Any],
    destination: Path,
    *,
    protected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a NEW JSON report; never overwrite a trust-path input."""
    destination = destination.expanduser()
    if not destination.is_absolute():
        raise TrustedProfileError(
            "OUTPUT_NOT_ABSOLUTE: pass an absolute report path"
        )
    _reject_links(destination, "Report destination")
    if destination.exists():
        raise TrustedProfileError(f"OUTPUT_EXISTS: refusing to overwrite {destination}")
    resolved = destination.resolve()
    if protected is not None:
        for root in _protected_roots(protected, Path(protected.get("workspace", ""))):
            if resolved == root or _within(resolved, root):
                raise TrustedProfileError(
                    f"OUTPUT_PROTECTED: destination collides with {root}"
                )
    destination.parent.mkdir(parents=True, exist_ok=True)
    _reject_links(destination.parent, "Report destination parent")
    content = (
        json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False, default=str) + "\n"
    ).encode("utf-8")
    exclusive_write(destination, content)
    return {"path": str(resolved)}


def _emit(app: TerminalApp, payload: dict[str, Any], *, text: str) -> dict[str, Any]:
    output = getattr(app.args, "output", None)
    written = None
    if output is not None:
        written = write_report(
            payload,
            Path(output),
            protected=payload.get("inventory") if isinstance(payload, dict) else None,
        )
        payload = {**payload, "output": written}
    if getattr(app.args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, default=str))
    elif written is not None:
        print(f"Report written: {written['path']}")
    else:
        app.say(text)
    return payload


async def _preview(
    app: TerminalApp,
    profile: Path,
    *,
    inventory_out: Path | None = None,
    authorized: bool = False,
) -> dict[str, Any]:
    plan = await asyncio.to_thread(load_trusted_plan, profile, authorized=authorized)
    inventory, selection = await asyncio.to_thread(
        _prepared, plan, profile, Path(app.args.workspace)
    )
    written = None
    if inventory_out is not None:
        written = write_inventory(inventory, inventory_out)
    app._trusted_pending = {
        "profile": str(profile.resolve()),
        "selection_sha256": selection["selection_sha256"],
        "inventory_sha256": inventory["inventory_sha256"],
    }
    payload = {
        "selection": selection,
        "inventory": inventory,
        "retention": written,
    }
    app._last_inspection = payload
    text = render_selection(selection)
    if written is not None:
        text += (
            f"\nInventory written: {written['path']} "
            f"(outside_workspace={written['outside_workspace']})"
        )
    else:
        text += (
            "\nInventory computed but not retained. Pass --inventory-out PATH "
            "(or /trusted inventory) to keep it outside the mutable workspace."
        )
    app._last_reply = text
    return payload


async def _confirm(
    app: TerminalApp,
    supplied: str,
    *,
    profile: Path | None = None,
    inventory_out: Path | None = None,
    spend_authorized: bool = False,
) -> dict[str, Any]:
    """Confirm a freshly reconstructed selection; works across independent processes."""
    _require(
        spend_authorized,
        "TRUSTED_SPEND_NOT_AUTHORIZED: pass a fresh explicit spend authorization "
        "for this process",
    )
    pending = getattr(app, "_trusted_pending", None)
    if profile is None:
        if not pending:
            raise TrustedProfileError(
                "No trusted selection is pending; pass the profile explicitly with confirm"
            )
        profile = Path(pending["profile"])
    profile = profile.resolve()
    plan = await asyncio.to_thread(load_trusted_plan, profile, authorized=True)
    inventory, selection = await asyncio.to_thread(
        _prepared, plan, profile, Path(app.args.workspace)
    )
    digest = selection["selection_sha256"]
    if pending and Path(pending["profile"]).resolve() != profile:
        raise TrustedProfileError(
            "The pending selection belongs to a different profile; preview this profile"
        )
    if pending and pending["selection_sha256"] != digest:
        app._trusted_pending = None
        raise TrustedProfileError(
            "Trusted configuration changed since preview; preview and confirm again"
        )
    if not confirm_matches(digest, supplied):
        raise TrustedProfileError(
            "Confirmation digest does not match the reconstructed selection; "
            f"use at least {MIN_CONFIRM_PREFIX} hex characters of {digest}"
        )
    consumed = set(getattr(app, "_trusted_consumed", set()))
    if digest in consumed:
        raise TrustedProfileError(
            "CONFIRMATION_ALREADY_USED: this confirmation was already dispatched "
            "in this process; preview again for a new explicit authorization"
        )
    written = write_inventory(inventory, inventory_out) if inventory_out else None
    claim = claim_one_shot(app, plan, selection, inventory, profile=profile)
    consumed.add(digest)
    app._trusted_consumed = consumed
    from app.experiments.execution import ExperimentExecutor

    executor = ExperimentExecutor(app.runner)
    work = asyncio.create_task(asyncio.to_thread(executor.execute, plan.prepared))
    try:
        execution_id = await asyncio.shield(work)
    except asyncio.CancelledError:
        executor.cancel()
        execution_id = await asyncio.shield(work)
    report = await asyncio.to_thread(experiment_report, app.runner, execution_id)
    for row in report.get("rows", []):
        if row.get("run_id") and row["run_id"] not in app.state.run_ids:
            app.state.run_ids.append(row["run_id"])
    if app.runner.run_id:
        app.state.current_run_id = app.runner.run_id
    await asyncio.to_thread(app.store.save, app.state)
    app._trusted_pending = None
    payload = {
        "selection": selection,
        "inventory": inventory,
        "retention": written,
        "one_shot_claim": claim,
        "execution_id": execution_id,
        "report": report,
    }
    app._last_inspection = payload
    app._last_reply = json.dumps(
        {
            "mode": "INSTRUMENTED_DVLA",
            "execution_id": execution_id,
            "selection_sha256": digest,
            "inventory_sha256": inventory["inventory_sha256"],
            "prepared_sha256": inventory["prepared_sha256"],
            "retained_inventory": written,
            "one_shot_claim": claim["claim_path"],
        },
        ensure_ascii=False,
    )
    return payload


async def _list(app: TerminalApp) -> dict[str, Any]:
    workspace = Path(app.args.workspace)
    profiles = discover_profiles(workspace)
    payload = {
        "schema_version": "p35-trusted-profiles.v1",
        "profiles": [str(path) for path in profiles],
    }
    app._last_inspection = payload
    app._last_reply = (
        "\n".join(str(path) for path in profiles)
        if profiles
        else (
            f"No reviewed trusted profiles under {workspace / '.redteam' / 'trusted'} "
            f"or {workspace / 'examples' / 'trusted'}"
        )
    )
    return payload


async def _compare(
    app: TerminalApp,
    inventory_path: Path,
    profile: Path,
) -> dict[str, Any]:
    original = json.loads(Path(inventory_path).read_text(encoding="utf-8"))
    plan = await asyncio.to_thread(load_trusted_plan, profile, authorized=False)
    current = await asyncio.to_thread(
        build_inventory, Path(app.args.workspace), plan, profile
    )
    comparison = compare_inventory(original, current)
    comparison["inventory"] = current
    app._last_inspection = comparison
    app._last_reply = json.dumps(comparison, indent=2, ensure_ascii=False)
    return comparison


def _split(arguments: list[str]) -> tuple[str, list[str]]:
    if not arguments:
        return "list", []
    return arguments[0].casefold(), arguments[1:]


async def trusted_command(app: TerminalApp, arguments: list[str]) -> int:
    """Slash-command entry point: /trusted list|preview|inventory|confirm|compare|cancel."""
    action, rest = _split(arguments)
    if action == "list":
        payload = await _list(app)
        _emit(app, payload, text=app._last_reply or "")
        return 0
    if action == "preview":
        if len(rest) not in {1, 2}:
            raise ValueError("Dùng /trusted preview PROFILE [INVENTORY_OUT]")
        profile = resolve_profile(Path(app.args.workspace), rest[0])
        payload = await _preview(
            app,
            profile,
            inventory_out=Path(rest[1]).expanduser() if len(rest) == 2 else None,
        )
        _emit(app, payload, text=app._last_reply or "")
        return 0
    if action == "inventory":
        if len(rest) != 2:
            raise ValueError("Dùng /trusted inventory PROFILE INVENTORY_OUT")
        profile = resolve_profile(Path(app.args.workspace), rest[0])
        payload = await _preview(app, profile, inventory_out=Path(rest[1]).expanduser())
        _emit(app, payload, text=app._last_reply or "")
        return 0
    if action == "confirm":
        spend_authorized = "--authorize-spend" in rest
        values = [item for item in rest if item != "--authorize-spend"]
        if len(values) not in {1, 2, 3}:
            raise ValueError(
                "Dùng /trusted confirm DIGEST [PROFILE] [INVENTORY_OUT] --authorize-spend"
            )
        confirm_profile = (
            resolve_profile(Path(app.args.workspace), values[1]) if len(values) >= 2 else None
        )
        payload = await _confirm(
            app,
            values[0],
            profile=confirm_profile,
            inventory_out=Path(values[2]).expanduser() if len(values) == 3 else None,
            spend_authorized=spend_authorized,
        )
        _emit(app, payload, text=app._last_reply or "")
        return 0
    if action == "compare":
        if len(rest) != 2:
            raise ValueError("Dùng /trusted compare INVENTORY.json PROFILE")
        profile = resolve_profile(Path(app.args.workspace), rest[1])
        payload = await _compare(app, Path(rest[0]).expanduser(), profile)
        _emit(app, payload, text=app._last_reply or "")
        return 0
    if action == "cancel":
        app._trusted_pending = None
        app._last_reply = "Đã hủy lựa chọn trusted đang chờ."
        app.say(app._last_reply)
        return 0
    raise ValueError("Dùng /trusted list|preview|inventory|confirm|compare|cancel")


async def trusted_cli(app: TerminalApp) -> int:
    """Non-interactive operator workflow for ``.\\redteam`` flags."""
    args = app.args
    try:
        if getattr(args, "trusted_list", False):
            payload = await _list(app)
            _emit(app, payload, text=app._last_reply or "")
            return 0
        compare_path = getattr(args, "trusted_compare", None)
        profile_value = getattr(args, "trusted_profile", None)
        if compare_path and not profile_value:
            raise ValueError("--trusted-compare requires --trusted-profile")
        if not profile_value:
            raise ValueError(
                "Use --trusted-list, or --trusted-profile PROFILE [--inventory-out PATH] "
                "[--trusted-confirm DIGEST]"
            )
        profile = resolve_profile(Path(args.workspace), str(profile_value))
        output = getattr(args, "inventory_out", None)
        output_path = Path(output).expanduser() if output else None
        if compare_path:
            payload = await _compare(app, Path(compare_path).expanduser(), profile)
            _emit(app, payload, text=app._last_reply or "")
            return 0
        confirm = getattr(args, "trusted_confirm", None)
        if confirm:
            payload = await _confirm(
                app,
                str(confirm),
                profile=profile,
                inventory_out=output_path,
                spend_authorized=bool(getattr(args, "trusted_authorize_spend", False)),
            )
            _emit(app, payload, text=app._last_reply or "")
        else:
            payload = await _preview(app, profile, inventory_out=output_path)
            _emit(app, payload, text=app._last_reply or "")
        return 0
    except (ValueError, OSError) as exc:
        app.experiment_error = exc
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc), "type": type(exc).__name__}, ensure_ascii=False))
        else:
            print(f"Lỗi: {exc}", file=sys.stderr)
        return 1
    finally:
        await asyncio.to_thread(app.runner.close)
        app.store.save(app.state)


def canonical_selection(selection: dict[str, Any]) -> str:
    """Stable canonical string for tests and operator diffing."""
    return canonical(
        {key: item for key, item in selection.items() if key != "selection_sha256"}
    )
