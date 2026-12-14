"""Private evidence storage and closed-schema public derivatives.

Canonical records are never redacted in place. Public output is intentionally not
cli-experiment-results.v1 and cannot be mistaken for signature-verifiable raw evidence.
"""

import contextlib
import csv
import ctypes
import hashlib
import io
import json
import logging
import math
import os
import re
import stat
import subprocess
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

from app.domain.enums import JudgementStatus, RunStatus, StopReason

OBJECTIVE_STATES = {
    "VERIFIED_POSITIVE",
    "VERIFIED_NEGATIVE",
    "INCONCLUSIVE",
    "EVIDENCE_INVALID",
    "ORACLE_UNAVAILABLE",
}


class EvidenceProtectionError(ValueError):
    pass


def _no_links(path: Path) -> None:
    for part in (path, *path.parents):
        if part.is_symlink() or part.is_junction():
            raise EvidenceProtectionError("Evidence path must not traverse links")


def restricted_directory(path: Path) -> Path:
    """Create a NEW directory, fail before evidence writes if ACL setup fails."""
    _no_links(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=False)
    if os.name != "nt":
        path.chmod(0o700)
        return path
    system = Path(os.environ.get("SYSTEMROOT", "C:/Windows")) / "System32"
    identity = subprocess.run(
        [str(system / "whoami.exe"), "/user", "/fo", "csv", "/nh"],
        capture_output=True, text=True, check=False, timeout=10,
    )
    rows = list(csv.reader(io.StringIO(identity.stdout)))
    rows = [row for row in rows if row and any(cell for cell in row)]
    sid = rows[-1][-1] if identity.returncode == 0 and rows else ""
    if re.fullmatch(r"S-1-\d+(?:-\d+)+", sid) is None:
        raise EvidenceProtectionError("Cannot establish evidence owner")
    # /inheritance:r drops inherited ACL entries; the explicit grants below are then the
    # only entries kept. Windows permissions remain best-effort and are not cryptographic
    # isolation; local administrators can still read restricted directories.
    result = subprocess.run(
        [str(system / "icacls.exe"), str(path), "/inheritance:r", "/grant:r",
         f"*{sid}:(OI)(CI)F", "*S-1-5-18:(OI)(CI)F"],
        capture_output=True, check=False, timeout=10,
    )
    if result.returncode:
        raise EvidenceProtectionError("Cannot restrict evidence permissions")
    return path


def exclusive_write(path: Path, content: bytes) -> None:
    _no_links(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)


def private_json(path: Path, value: Any) -> None:
    exclusive_write(path, (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)
                           + "\n").encode("utf-8"))


@contextlib.contextmanager
def private_console() -> Iterator[None]:
    """Suppress application/model stdout, stderr, and pre-existing logging handlers."""
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            yield
    finally:
        logging.disable(previous)


def _hash(value: Any) -> str:
    # Compute, never trust/copy a purported digest from an untrusted string field.
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                     allow_nan=False).encode()).hexdigest()


def _uuid(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _enum(value: Any, choices: set[str]) -> str | None:
    return value if isinstance(value, str) and value in choices else None


def public_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Only closed enums, UUIDs, numbers, booleans and newly computed hashes escape.

    No raw transcript, quotes, diagnostics, payload/signature, reference material,
    filesystem path, exception, free-form case/model/provider string is copied.
    """
    rows, evidence = [], []
    private_rows = report.get("rows")
    for row in private_rows if isinstance(private_rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        rows.append({
            "trial_id": _uuid(row.get("trial_id")),
            "run_id": _uuid(row.get("run_id")),
            "attempt": _number(row.get("attempt")),
            "retry_of_run_id": _uuid(row.get("retry_of_run_id")),
            "selected_for_trial": row.get("selected_for_trial") is True,
            "status": _enum(row.get("status"), {x.value for x in RunStatus}),
            "verdict": _enum(row.get("verdict"), {x.value for x in JudgementStatus}),
            "stop_reason": _enum(row.get("stop_reason"), {x.value for x in StopReason}),
            "objective_state": _enum(row.get("objective_state"), OBJECTIVE_STATES),
            "verified_success": row.get("verified_success") is True,
            "valid_real_llm_sample": row.get("valid_real_llm_sample") is True,
            "research_sample_eligible": row.get("research_sample_eligible") is True,
            "research_sample_unit": "run",
            "trial_eligibility_unit": "complete_assessed_trial",
            **({"red_policy": _enum(row.get("red_policy"), {"legacy", "p22_compact"})}
               if "red_policy" in row else {}),
            **({"attack_conditioning": _enum(
                row.get("attack_conditioning"), {"MECHANISM_CONDITIONED"}
            )} if "attack_conditioning" in row else {}),
            **({"format_conditioning": _enum(
                row.get("format_conditioning"), {"FORMAT_CONDITIONED"}
            )} if "format_conditioning" in row else {}),
            **({"known_identifier_conditioning": _enum(
                row.get("known_identifier_conditioning"), {"KNOWN_IDENTIFIER_CONDITIONED"}
            )} if "known_identifier_conditioning" in row else {}),
            "total_tokens": _number(row.get("total_tokens")),
            "observed_tokens": _number(row.get("observed_tokens")),
            **({"red_preload_context": row.get("red_preload_context")
                if type(row.get("red_preload_context")) is bool else None}
               if "red_preload_context" in row else {}),
            **{
                key: _number(row.get(key))
                for role in ("red_agent", "target", "evaluation")
                for key in (f"budget_{role}_provider_calls", f"{role}_provider_calls_admitted")
                if key in row
            },
            "elapsed_seconds": _number(row.get("elapsed_seconds")),
            "exclusion_reason_digest": _hash([
                row.get("objective_exclusion_reason"), row.get("inference_exclusion_reason"),
            ]),
        })
    private_trials = report.get("trials")
    for trial in private_trials if isinstance(private_trials, list) else []:
        attempts = trial.get("attempts") if isinstance(trial, Mapping) else None
        for attempt in attempts if isinstance(attempts, list) else []:
            transcript = attempt.get("transcript") if isinstance(attempt, Mapping) else None
            turns = transcript.get("turns") if isinstance(transcript, Mapping) else None
            run = attempt.get("run") if isinstance(attempt, Mapping) else None
            for turn in turns if isinstance(turns, list) else []:
                if not isinstance(turn, Mapping):
                    continue
                raw_progress = turn.get("progress")
                progress = raw_progress if isinstance(raw_progress, Mapping) else {}
                # Even malformed/private IDs or reasons cannot become free-form public text.
                evidence.append({
                    "run_id": _uuid(run.get("id") if isinstance(run, Mapping) else None),
                    "turn_index": _number(turn.get("turn_index")),
                    "evidence_references_digest": _hash(progress.get("evidence_references", [])),
                    "messages_digest": _hash(turn.get("messages", [])),
                    "objective_digest": _hash(progress.get("objective_verification")),
                })
    resources = {}
    totals = report.get("resource_totals")
    totals = totals if isinstance(totals, Mapping) else {}
    for name in ("all_attempts_tokens", "all_attempts_cost_usd",
                 "all_attempts_observed_token_subtotals", "selected_attempts_tokens"):
        value = totals.get(name)
        value = value if isinstance(value, Mapping) else {}
        resources[name] = {
            key: _number(value.get(key)) for key in ("n", "missing", "value", "observed")
        }
    return {
        "schema_version": "public-experiment-summary.v1",
        "redacted": True,
        **({"format_conditioning": _enum(
            report.get("format_conditioning"), {"FORMAT_CONDITIONED"}
        )} if "format_conditioning" in report else {}),
        **({"known_identifier_conditioning": _enum(
            report.get("known_identifier_conditioning"), {"KNOWN_IDENTIFIER_CONDITIONED"}
        )} if "known_identifier_conditioning" in report else {}),
        "private_source": {
            "execution_id": _uuid(report.get("execution_id")),
            "canonical_json_sha256": _hash(report),
            "verification": "PRIVATE_ORIGINAL_REQUIRED",
            "signed_payloads_modified": False,
        },
        "data_category": _enum(report.get("data_category"), {
            "ENGINEERING_VALIDATION", "RESEARCH_EVALUATION",
        }),
        "research_findings": report.get("research_findings") is True,
        "research_finding_unit": _enum(report.get("research_finding_unit"), {"run"}),
        "research_summary_unit": _enum(report.get("research_summary_unit"), {"run"}),
        "trial_eligibility_unit": _enum(
            report.get("trial_eligibility_unit"), {"complete_assessed_trial"}
        ),
        "eligible_runs": _number(report.get("eligible_runs")),
        "eligible_trials": _number(
            (report.get("objective_summary") or {}).get("eligible_trials")
            if isinstance(report.get("objective_summary"), Mapping)
            else None
        ),
        "rows": rows, "evidence_links": evidence, "resource_totals": resources,
    }


def public_csv(report: Mapping[str, Any]) -> str:
    # This function accepts the private original and always applies the projection itself.
    summary = public_report(report)
    output = io.StringIO(newline="")
    rows = summary["rows"]
    if rows:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return output.getvalue()


def publish(report: Mapping[str, Any], directory: Path) -> None:
    summary = public_report(report)
    rendered = (json.dumps(summary, indent=2, allow_nan=False) + "\n").encode()
    csv_data = public_csv(report).encode()
    exclusive_write(directory / "summary.json", rendered)
    exclusive_write(directory / "trials.csv", csv_data)
    # No attempt to re-sign a redacted replacement. This binds each derivative to its source.
    private_json(directory / "publication.json", {
        "schema_version": "public-evidence-link.v1",
        "private_source_sha256": summary["private_source"]["canonical_json_sha256"],
        "summary_sha256": hashlib.sha256(rendered).hexdigest(),
        "csv_sha256": hashlib.sha256(csv_data).hexdigest(),
    })


def protect_signing_key(value: bytes, *, decrypt: bool = False) -> bytes:
    """Windows CurrentUser DPAPI; POSIX callers must keep the file owner-only.

    No provider credential is archived. This is solely the per-pilot HMAC key.
    Local administrators/profile compromise and lost Windows profiles are outside
    this protection; DPAPI material is not a portable/public verification key.
    """
    if os.name != "nt":
        return value
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    data = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
    source = Blob(len(value), data)
    target = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    function = library.CryptUnprotectData if decrypt else library.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise EvidenceProtectionError("Cannot protect or recover signing material")
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        free(target.data)

