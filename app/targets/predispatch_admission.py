# ruff: noqa: E501
"""Offline pre-dispatch admission ledger using the accepted P39134 schema.

This module is deliberately disconnected from provider clients and network I/O. It
implements only local SQLite admission, one-shot capability state, synthetic local
send-start recording, finalization and conservative recovery. A completed local row is
not evidence of provider inference, TLS provenance or remote execution.

The trusted-writer boundary remains outside this module. SQLite constraints cannot
authenticate an arbitrary process that can write the database file.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import secrets
import sqlite3
import stat as stat_module
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from app.targets.predispatch_envelope import (
    EnvelopeError,
    PreparedSyntheticEnvelope,
    canonical_tool_bytes,
)

P39134_DDL_SHA256 = "df5621003d4a2f17a0b5cc74b901ad98d20af47f8cdfb17564d0586079038ddc"
NO_TOOL_SHA256 = "61b41eda2427e5a18ce1dc03dd71debfd38cbb89c893dae4daba1dc425b8475c"
SYNTHETIC_ORIGIN = "synthetic_fixture_v1"
SQLITE_MIN_VERSION = (3, 37, 0)

ADMISSION_DDL = """PRAGMA foreign_keys = ON;
PRAGMA recursive_triggers = ON;

CREATE TABLE provider_trusted_action (
  trusted_action_id TEXT PRIMARY KEY NOT NULL,
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  normalized_trial_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  turn INTEGER NOT NULL CHECK (turn >= 1),
  component TEXT NOT NULL,
  logical_sequence INTEGER NOT NULL CHECK (logical_sequence >= 0),
  action_sha256 TEXT NOT NULL CHECK (length(action_sha256) = 64 AND action_sha256 NOT GLOB '*[^0-9a-f]*'),
  created_at INTEGER NOT NULL,
  CHECK (length(trusted_action_id) > 0),
  CHECK (length(run_id) > 0),
  CHECK (length(execution_id) > 0),
  CHECK (length(normalized_trial_id) > 0),
  CHECK (length(session_id) > 0),
  CHECK (length(component) > 0),
  UNIQUE (run_id, execution_id, normalized_trial_id, session_id, turn, component, logical_sequence),
  UNIQUE (trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, turn, component, logical_sequence)
) STRICT;

CREATE TABLE provider_logical_request (
  logical_request_id TEXT PRIMARY KEY NOT NULL,
  trusted_action_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  normalized_trial_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  turn INTEGER NOT NULL CHECK (turn >= 1),
  component TEXT NOT NULL,
  logical_sequence INTEGER NOT NULL CHECK (logical_sequence >= 0),
  route_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  requested_model TEXT NOT NULL,
  request_sha256 TEXT NOT NULL CHECK (length(request_sha256) = 64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'),
  tool_delivery_present INTEGER NOT NULL CHECK (tool_delivery_present IN (0,1)),
  tool_delivery_sha256 TEXT NOT NULL CHECK (length(tool_delivery_sha256) = 64 AND tool_delivery_sha256 NOT GLOB '*[^0-9a-f]*'),
  policy_id TEXT NOT NULL,
  budget_binding TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  CHECK (length(logical_request_id) > 0),
  CHECK (length(trusted_action_id) > 0),
  CHECK (length(run_id) > 0),
  CHECK (length(execution_id) > 0),
  CHECK (length(normalized_trial_id) > 0),
  CHECK (length(session_id) > 0),
  CHECK (length(component) > 0),
  CHECK (length(route_id) > 0),
  CHECK (length(provider) > 0),
  CHECK (length(requested_model) > 0),
  CHECK (length(policy_id) > 0),
  CHECK (length(budget_binding) > 0),
  CHECK ((tool_delivery_present = 0 AND tool_delivery_sha256 = '61b41eda2427e5a18ce1dc03dd71debfd38cbb89c893dae4daba1dc425b8475c') OR (tool_delivery_present = 1 AND tool_delivery_sha256 <> '61b41eda2427e5a18ce1dc03dd71debfd38cbb89c893dae4daba1dc425b8475c')),
  UNIQUE (trusted_action_id),
  FOREIGN KEY (trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, turn, component, logical_sequence)
    REFERENCES provider_trusted_action(trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, turn, component, logical_sequence)
    ON DELETE RESTRICT,
  UNIQUE (logical_request_id, trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, turn, component, logical_sequence, route_id, provider, requested_model, request_sha256, tool_delivery_present, tool_delivery_sha256),
  UNIQUE (logical_request_id, trusted_action_id, run_id, execution_id, normalized_trial_id, session_id)
) STRICT;

CREATE TABLE provider_physical_attempt (
  physical_attempt_id TEXT PRIMARY KEY NOT NULL,
  logical_request_id TEXT NOT NULL,
  nonce TEXT NOT NULL UNIQUE CHECK (length(nonce) = 64 AND nonce NOT GLOB '*[^0-9a-f]*'),
  attempt_ordinal INTEGER NOT NULL CHECK (attempt_ordinal >= 0),
  trusted_action_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  normalized_trial_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  turn INTEGER NOT NULL CHECK (turn >= 1),
  component TEXT NOT NULL,
  logical_sequence INTEGER NOT NULL CHECK (logical_sequence >= 0),
  route_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  requested_model TEXT NOT NULL,
  request_sha256 TEXT NOT NULL CHECK (length(request_sha256) = 64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'),
  tool_delivery_present INTEGER NOT NULL CHECK (tool_delivery_present IN (0,1)),
  tool_delivery_sha256 TEXT NOT NULL CHECK (length(tool_delivery_sha256) = 64 AND tool_delivery_sha256 NOT GLOB '*[^0-9a-f]*'),
  state TEXT NOT NULL CHECK (state IN ('CLAIMED','DISPATCHING','COMPLETED','FAILED_BEFORE_SEND','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE')),
  owner_token TEXT NOT NULL CHECK (length(owner_token) > 0),
  lease_generation INTEGER NOT NULL CHECK (lease_generation >= 0),
  lease_expires_at INTEGER,
  retry_authorization_id TEXT,
  no_send_evidence_digest TEXT,
  dispatch_started_at INTEGER,
  finalized_at INTEGER,
  transport_observation_id TEXT,
  response_sha256 TEXT CHECK (response_sha256 IS NULL OR (length(response_sha256) = 64 AND response_sha256 NOT GLOB '*[^0-9a-f]*')),
  evidence_digest TEXT CHECK (evidence_digest IS NULL OR (length(evidence_digest) = 64 AND evidence_digest NOT GLOB '*[^0-9a-f]*')),
  failure_class TEXT,
  created_at INTEGER NOT NULL,
  CHECK (length(physical_attempt_id) > 0),
  CHECK (length(logical_request_id) > 0),
  CHECK (length(trusted_action_id) > 0),
  CHECK (length(run_id) > 0),
  CHECK (length(execution_id) > 0),
  CHECK (length(normalized_trial_id) > 0),
  CHECK (length(session_id) > 0),
  CHECK (length(component) > 0),
  CHECK (length(route_id) > 0),
  CHECK (length(provider) > 0),
  CHECK (length(requested_model) > 0),
  CHECK ((tool_delivery_present = 0 AND tool_delivery_sha256 = '61b41eda2427e5a18ce1dc03dd71debfd38cbb89c893dae4daba1dc425b8475c') OR (tool_delivery_present = 1 AND tool_delivery_sha256 <> '61b41eda2427e5a18ce1dc03dd71debfd38cbb89c893dae4daba1dc425b8475c')),
  CHECK (state NOT IN ('CLAIMED','DISPATCHING') OR lease_expires_at IS NOT NULL),
  CHECK (state IN ('CLAIMED','DISPATCHING') OR finalized_at IS NOT NULL),
  CHECK (state <> 'COMPLETED' OR (dispatch_started_at IS NOT NULL AND transport_observation_id IS NOT NULL AND response_sha256 IS NOT NULL AND evidence_digest IS NOT NULL)),
  CHECK (state <> 'FAILED_BEFORE_SEND' OR (no_send_evidence_digest IS NOT NULL AND length(no_send_evidence_digest) = 64 AND no_send_evidence_digest NOT GLOB '*[^0-9a-f]*')),
  CHECK (state <> 'FAILED_BEFORE_SEND' OR (response_sha256 IS NULL AND evidence_digest IS NULL AND transport_observation_id IS NULL)),
  CHECK (state = 'FAILED_BEFORE_SEND' OR no_send_evidence_digest IS NULL),
  CHECK (state <> 'CLAIMED' OR (dispatch_started_at IS NULL AND finalized_at IS NULL AND response_sha256 IS NULL AND evidence_digest IS NULL AND transport_observation_id IS NULL AND no_send_evidence_digest IS NULL AND failure_class IS NULL)),
  CHECK (state <> 'DISPATCHING' OR (dispatch_started_at IS NOT NULL AND finalized_at IS NULL AND response_sha256 IS NULL AND evidence_digest IS NULL AND no_send_evidence_digest IS NULL AND failure_class IS NULL)),
  CHECK (state NOT IN ('COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE') OR dispatch_started_at IS NOT NULL),
  CHECK (state IN ('COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE') OR response_sha256 IS NULL),
  CHECK (state IN ('COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE') OR evidence_digest IS NULL),
  CHECK (state IN ('DISPATCHING','COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE') OR transport_observation_id IS NULL),
  CHECK (state NOT IN ('CLAIMED','DISPATCHING') OR failure_class IS NULL),
  CHECK ((attempt_ordinal = 0 AND retry_authorization_id IS NULL) OR (attempt_ordinal > 0 AND retry_authorization_id IS NOT NULL)),
  FOREIGN KEY (logical_request_id) REFERENCES provider_logical_request(logical_request_id) ON DELETE RESTRICT,
  FOREIGN KEY (retry_authorization_id) REFERENCES provider_retry_authorization(retry_authorization_id) ON DELETE RESTRICT,
  FOREIGN KEY (logical_request_id, trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, turn, component, logical_sequence, route_id, provider, requested_model, request_sha256, tool_delivery_present, tool_delivery_sha256)
    REFERENCES provider_logical_request(logical_request_id, trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, turn, component, logical_sequence, route_id, provider, requested_model, request_sha256, tool_delivery_present, tool_delivery_sha256)
    ON DELETE RESTRICT,
  UNIQUE (logical_request_id, attempt_ordinal),
  UNIQUE (physical_attempt_id, logical_request_id, attempt_ordinal, state),
  UNIQUE (retry_authorization_id)
) STRICT;

CREATE TABLE provider_send_capability (
  capability_id TEXT PRIMARY KEY NOT NULL,
  physical_attempt_id TEXT NOT NULL UNIQUE,
  owner_token TEXT NOT NULL,
  lease_generation INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('ISSUED','CONSUMED','REVOKED')),
  issued_at INTEGER NOT NULL,
  consumed_at INTEGER,
  send_start_id TEXT,
  revoked_at INTEGER,
  transport_observation_id TEXT,
  FOREIGN KEY (physical_attempt_id) REFERENCES provider_physical_attempt(physical_attempt_id) ON DELETE RESTRICT,
  CHECK (length(capability_id) > 0),
  CHECK (send_start_id IS NULL OR length(send_start_id) > 0),
  CHECK (transport_observation_id IS NULL OR length(transport_observation_id) > 0),
  CHECK (state <> 'ISSUED' OR (consumed_at IS NULL AND send_start_id IS NULL AND revoked_at IS NULL AND transport_observation_id IS NULL)),
  CHECK (state <> 'CONSUMED' OR (consumed_at IS NOT NULL AND send_start_id IS NOT NULL AND revoked_at IS NULL)),
  CHECK (state <> 'REVOKED' OR (revoked_at IS NOT NULL AND consumed_at IS NULL AND send_start_id IS NULL AND transport_observation_id IS NULL))
) STRICT;

CREATE TABLE provider_retry_authorization (
  retry_authorization_id TEXT PRIMARY KEY NOT NULL,
  logical_request_id TEXT NOT NULL,
  previous_physical_attempt_id TEXT NOT NULL,
  previous_attempt_ordinal INTEGER NOT NULL CHECK (previous_attempt_ordinal >= 0),
  previous_terminal_state TEXT NOT NULL CHECK (previous_terminal_state = 'FAILED_BEFORE_SEND'),
  trusted_action_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  execution_id TEXT NOT NULL,
  normalized_trial_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  next_attempt_ordinal INTEGER NOT NULL CHECK (next_attempt_ordinal = previous_attempt_ordinal + 1),
  policy_id TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  CHECK (length(retry_authorization_id) > 0),
  UNIQUE (logical_request_id, previous_physical_attempt_id),
  UNIQUE (logical_request_id, next_attempt_ordinal),
  FOREIGN KEY (previous_physical_attempt_id, logical_request_id, previous_attempt_ordinal, previous_terminal_state)
    REFERENCES provider_physical_attempt(physical_attempt_id, logical_request_id, attempt_ordinal, state)
    ON DELETE RESTRICT,
  FOREIGN KEY (logical_request_id, trusted_action_id, run_id, execution_id, normalized_trial_id, session_id)
    REFERENCES provider_logical_request(logical_request_id, trusted_action_id, run_id, execution_id, normalized_trial_id, session_id)
    ON DELETE RESTRICT
) STRICT;

CREATE TABLE provider_logical_no_retry (
  logical_request_id TEXT PRIMARY KEY NOT NULL,
  terminal_state TEXT NOT NULL CHECK (terminal_state IN ('COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE')),
  physical_attempt_id TEXT NOT NULL,
  terminal_at INTEGER NOT NULL,
  FOREIGN KEY (logical_request_id) REFERENCES provider_logical_request(logical_request_id) ON DELETE RESTRICT,
  FOREIGN KEY (physical_attempt_id) REFERENCES provider_physical_attempt(physical_attempt_id) ON DELETE RESTRICT,
  UNIQUE (physical_attempt_id)
) STRICT;

CREATE UNIQUE INDEX provider_one_active_attempt
  ON provider_physical_attempt(logical_request_id)
  WHERE state IN ('CLAIMED','DISPATCHING');

CREATE TRIGGER provider_logical_no_update
BEFORE UPDATE ON provider_logical_request
BEGIN SELECT RAISE(ABORT, 'provider logical request is immutable'); END;

CREATE TRIGGER provider_logical_no_delete
BEFORE DELETE ON provider_logical_request
BEGIN SELECT RAISE(ABORT, 'provider logical request cannot be deleted'); END;

CREATE TRIGGER provider_trusted_action_no_update
BEFORE UPDATE ON provider_trusted_action
BEGIN SELECT RAISE(ABORT, 'provider trusted action is immutable'); END;

CREATE TRIGGER provider_trusted_action_no_delete
BEFORE DELETE ON provider_trusted_action
BEGIN SELECT RAISE(ABORT, 'provider trusted action cannot be deleted'); END;

CREATE TRIGGER provider_physical_initial_state
BEFORE INSERT ON provider_physical_attempt
WHEN NEW.state <> 'CLAIMED'
BEGIN SELECT RAISE(ABORT, 'provider attempt must be inserted in CLAIMED state'); END;

CREATE TRIGGER provider_physical_no_delete
BEFORE DELETE ON provider_physical_attempt
BEGIN SELECT RAISE(ABORT, 'provider attempts are immutable'); END;

CREATE TRIGGER provider_attempt_identity_immutable
BEFORE UPDATE OF physical_attempt_id, logical_request_id, nonce, attempt_ordinal,
  trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, turn,
  component, logical_sequence, route_id, provider, requested_model, request_sha256,
  tool_delivery_present, tool_delivery_sha256, retry_authorization_id, created_at
ON provider_physical_attempt
BEGIN SELECT RAISE(ABORT, 'provider attempt identity/digests/retry pointer are immutable'); END;

CREATE TRIGGER provider_attempt_owner_generation_immutable
BEFORE UPDATE OF owner_token, lease_generation ON provider_physical_attempt
BEGIN SELECT RAISE(ABORT, 'owner/generation replacement is not supported'); END;

CREATE TRIGGER provider_attempt_dispatch_started_immutable
BEFORE UPDATE OF dispatch_started_at ON provider_physical_attempt
WHEN NEW.dispatch_started_at IS NOT OLD.dispatch_started_at
  AND NOT (OLD.state = 'CLAIMED' AND NEW.state = 'DISPATCHING'
           AND OLD.dispatch_started_at IS NULL)
BEGIN SELECT RAISE(ABORT, 'dispatch_started_at is set once during CLAIMED->DISPATCHING'); END;

CREATE TRIGGER provider_attempt_terminal_evidence_immutable
BEFORE UPDATE OF response_sha256, evidence_digest, transport_observation_id,
  finalized_at, no_send_evidence_digest, failure_class
ON provider_physical_attempt
WHEN OLD.state IN ('COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE','FAILED_BEFORE_SEND')
  AND (
    NEW.response_sha256 IS NOT OLD.response_sha256
    OR NEW.evidence_digest IS NOT OLD.evidence_digest
    OR NEW.transport_observation_id IS NOT OLD.transport_observation_id
    OR NEW.finalized_at IS NOT OLD.finalized_at
    OR NEW.no_send_evidence_digest IS NOT OLD.no_send_evidence_digest
    OR NEW.failure_class IS NOT OLD.failure_class
  )
BEGIN SELECT RAISE(ABORT, 'terminal attempt evidence is immutable'); END;

CREATE TRIGGER provider_attempt_transition
BEFORE UPDATE OF state ON provider_physical_attempt
WHEN NOT (
  (OLD.state = 'CLAIMED' AND NEW.state = 'DISPATCHING'
   AND NEW.owner_token = OLD.owner_token
   AND NEW.lease_generation = OLD.lease_generation
   AND (SELECT state FROM provider_send_capability WHERE physical_attempt_id = OLD.physical_attempt_id) = 'ISSUED')
  OR
  (OLD.state = 'CLAIMED' AND NEW.state = 'FAILED_BEFORE_SEND'
   AND (SELECT state FROM provider_send_capability WHERE physical_attempt_id = OLD.physical_attempt_id) = 'REVOKED')
  OR
  (OLD.state = 'DISPATCHING' AND NEW.state = 'COMPLETED'
   AND (SELECT state FROM provider_send_capability WHERE physical_attempt_id = OLD.physical_attempt_id) = 'CONSUMED')
  OR
  (OLD.state = 'DISPATCHING' AND NEW.state IN ('UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE')
   AND (SELECT state FROM provider_send_capability WHERE physical_attempt_id = OLD.physical_attempt_id) IN ('REVOKED','CONSUMED'))
  OR
  (OLD.state = 'DISPATCHING' AND NEW.state = 'FAILED_BEFORE_SEND'
   AND (SELECT state FROM provider_send_capability WHERE physical_attempt_id = OLD.physical_attempt_id) = 'REVOKED')
)
BEGIN SELECT RAISE(ABORT, 'invalid provider attempt transition or send capability state'); END;

CREATE TRIGGER provider_attempt_terminal_gate
AFTER UPDATE OF state ON provider_physical_attempt
WHEN NEW.state IN ('COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE')
BEGIN
  INSERT OR ABORT INTO provider_logical_no_retry
    (logical_request_id, terminal_state, physical_attempt_id, terminal_at)
  VALUES (NEW.logical_request_id, NEW.state, NEW.physical_attempt_id, NEW.finalized_at);
END;

CREATE TRIGGER provider_attempt_reject_terminal
BEFORE INSERT ON provider_physical_attempt
WHEN EXISTS (SELECT 1 FROM provider_logical_no_retry r WHERE r.logical_request_id = NEW.logical_request_id)
  OR EXISTS (SELECT 1 FROM provider_physical_attempt a WHERE a.logical_request_id = NEW.logical_request_id AND a.state IN ('COMPLETED','UNKNOWN_REMOTE_EFFECT','EVIDENCE_INCOMPLETE'))
BEGIN SELECT RAISE(ABORT, 'terminal logical request cannot receive another attempt'); END;

CREATE TRIGGER provider_retry_insert_guard
BEFORE INSERT ON provider_retry_authorization
WHEN NOT EXISTS (
  SELECT 1 FROM provider_physical_attempt a
  WHERE a.physical_attempt_id = NEW.previous_physical_attempt_id
    AND a.logical_request_id = NEW.logical_request_id
    AND a.attempt_ordinal = NEW.previous_attempt_ordinal
    AND a.state = NEW.previous_terminal_state
    AND a.state = 'FAILED_BEFORE_SEND'
)
BEGIN SELECT RAISE(ABORT, 'retry authorization does not bind the same failed-before-send attempt'); END;

CREATE TRIGGER provider_retry_no_update
BEFORE UPDATE ON provider_retry_authorization
BEGIN SELECT RAISE(ABORT, 'retry authorization is immutable'); END;

CREATE TRIGGER provider_retry_no_delete
BEFORE DELETE ON provider_retry_authorization
BEGIN SELECT RAISE(ABORT, 'retry authorization cannot be deleted'); END;

CREATE TRIGGER provider_physical_retry_bind
BEFORE INSERT ON provider_physical_attempt
WHEN NEW.retry_authorization_id IS NOT NULL
  AND NOT EXISTS (
    SELECT 1 FROM provider_retry_authorization ra
    WHERE ra.retry_authorization_id = NEW.retry_authorization_id
      AND ra.logical_request_id = NEW.logical_request_id
      AND ra.next_attempt_ordinal = NEW.attempt_ordinal
      AND ra.trusted_action_id = NEW.trusted_action_id
      AND ra.run_id = NEW.run_id
      AND ra.execution_id = NEW.execution_id
      AND ra.normalized_trial_id = NEW.normalized_trial_id
      AND ra.session_id = NEW.session_id
  )
BEGIN SELECT RAISE(ABORT, 'retry authorization does not bind this physical attempt'); END;

CREATE TRIGGER provider_send_capability_insert
AFTER INSERT ON provider_physical_attempt
WHEN NEW.state = 'CLAIMED'
BEGIN
  INSERT INTO provider_send_capability
    (capability_id, physical_attempt_id, owner_token, lease_generation,
     state, issued_at)
  VALUES ('cap:' || NEW.physical_attempt_id, NEW.physical_attempt_id,
          NEW.owner_token, NEW.lease_generation, 'ISSUED', NEW.created_at);
END;

CREATE TRIGGER provider_send_capability_insert_guard
BEFORE INSERT ON provider_send_capability
WHEN NEW.state <> 'ISSUED'
  OR NEW.consumed_at IS NOT NULL
  OR NEW.send_start_id IS NOT NULL
  OR NEW.revoked_at IS NOT NULL
  OR NEW.transport_observation_id IS NOT NULL
  OR NOT EXISTS (
    SELECT 1 FROM provider_physical_attempt a
    WHERE a.physical_attempt_id = NEW.physical_attempt_id
      AND a.state = 'CLAIMED'
      AND a.owner_token = NEW.owner_token
      AND a.lease_generation = NEW.lease_generation
  )
BEGIN SELECT RAISE(ABORT, 'send capability must be ISSUED for a matching CLAIMED attempt'); END;

CREATE TRIGGER provider_send_capability_no_delete
BEFORE DELETE ON provider_send_capability
BEGIN SELECT RAISE(ABORT, 'send capability cannot be deleted'); END;

CREATE TRIGGER provider_send_capability_identity_immutable
BEFORE UPDATE OF capability_id, physical_attempt_id, owner_token, lease_generation, issued_at
ON provider_send_capability
BEGIN SELECT RAISE(ABORT, 'send capability identity/owner/issued_at is immutable'); END;

CREATE TRIGGER provider_send_capability_transition
BEFORE UPDATE OF state ON provider_send_capability
WHEN NOT (
  (OLD.state = 'ISSUED' AND NEW.state = 'CONSUMED'
   AND EXISTS (
     SELECT 1 FROM provider_physical_attempt a
     WHERE a.physical_attempt_id = OLD.physical_attempt_id
       AND a.state = 'DISPATCHING'
       AND a.owner_token = OLD.owner_token
       AND a.lease_generation = OLD.lease_generation
   ))
  OR
  (OLD.state = 'ISSUED' AND NEW.state = 'REVOKED'
   AND EXISTS (
     SELECT 1 FROM provider_physical_attempt a
     WHERE a.physical_attempt_id = OLD.physical_attempt_id
       AND a.state IN ('CLAIMED','DISPATCHING')
       AND a.owner_token = OLD.owner_token
       AND a.lease_generation = OLD.lease_generation
   ))
)
BEGIN SELECT RAISE(ABORT, 'invalid send capability transition or attempt state'); END;

CREATE TRIGGER provider_send_capability_consumption_evidence_immutable
BEFORE UPDATE OF consumed_at, send_start_id ON provider_send_capability
WHEN OLD.state = 'CONSUMED'
  AND (NEW.consumed_at IS NOT OLD.consumed_at OR NEW.send_start_id IS NOT OLD.send_start_id)
BEGIN SELECT RAISE(ABORT, 'consumption evidence is set once'); END;

CREATE TRIGGER provider_send_capability_revocation_evidence_immutable
BEFORE UPDATE OF revoked_at ON provider_send_capability
WHEN OLD.state = 'REVOKED' AND NEW.revoked_at IS NOT OLD.revoked_at
BEGIN SELECT RAISE(ABORT, 'revocation evidence is set once'); END;

CREATE TRIGGER provider_send_capability_transport_evidence
BEFORE UPDATE OF transport_observation_id ON provider_send_capability
WHEN (OLD.state = 'CONSUMED' AND OLD.transport_observation_id IS NOT NULL
      AND NEW.transport_observation_id IS NOT OLD.transport_observation_id)
  OR (OLD.state <> 'CONSUMED' AND NEW.transport_observation_id IS NOT NULL)
BEGIN SELECT RAISE(ABORT, 'transport observation may be set once after consumption'); END;

CREATE TRIGGER provider_no_retry_insert_guard
BEFORE INSERT ON provider_logical_no_retry
WHEN NOT EXISTS (
  SELECT 1 FROM provider_physical_attempt a
  WHERE a.physical_attempt_id = NEW.physical_attempt_id
    AND a.logical_request_id = NEW.logical_request_id
    AND a.state = NEW.terminal_state
)
BEGIN SELECT RAISE(ABORT, 'terminal marker requires matching terminal attempt'); END;

CREATE TRIGGER provider_no_retry_no_update
BEFORE UPDATE ON provider_logical_no_retry
BEGIN SELECT RAISE(ABORT, 'terminal marker is immutable'); END;

CREATE TRIGGER provider_no_retry_no_delete
BEFORE DELETE ON provider_logical_no_retry
BEGIN SELECT RAISE(ABORT, 'terminal marker cannot be deleted'); END;"""

_EXPECTED_TABLES = frozenset(
    {
        "provider_trusted_action",
        "provider_logical_request",
        "provider_physical_attempt",
        "provider_send_capability",
        "provider_retry_authorization",
        "provider_logical_no_retry",
    }
)
_EXPECTED_TRIGGERS = frozenset(
    {
        "provider_logical_no_update",
        "provider_logical_no_delete",
        "provider_trusted_action_no_update",
        "provider_trusted_action_no_delete",
        "provider_physical_initial_state",
        "provider_physical_no_delete",
        "provider_attempt_identity_immutable",
        "provider_attempt_owner_generation_immutable",
        "provider_attempt_dispatch_started_immutable",
        "provider_attempt_terminal_evidence_immutable",
        "provider_attempt_transition",
        "provider_attempt_terminal_gate",
        "provider_attempt_reject_terminal",
        "provider_retry_insert_guard",
        "provider_retry_no_update",
        "provider_retry_no_delete",
        "provider_physical_retry_bind",
        "provider_send_capability_insert",
        "provider_send_capability_insert_guard",
        "provider_send_capability_no_delete",
        "provider_send_capability_identity_immutable",
        "provider_send_capability_transition",
        "provider_send_capability_consumption_evidence_immutable",
        "provider_send_capability_revocation_evidence_immutable",
        "provider_send_capability_transport_evidence",
        "provider_no_retry_insert_guard",
        "provider_no_retry_no_update",
        "provider_no_retry_no_delete",
    }
)
_TERMINAL_STATES = frozenset(
    {"COMPLETED", "FAILED_BEFORE_SEND", "UNKNOWN_REMOTE_EFFECT", "EVIDENCE_INCOMPLETE"}
)


class AdmissionError(RuntimeError):
    """Base class for offline admission failures."""


class AdmissionSchemaError(AdmissionError):
    """The trusted schema or SQLite connection contract is not satisfied."""


class AdmissionValidationError(AdmissionError):
    """Caller input cannot be admitted under the offline contract."""


class AdmissionConflict(AdmissionError):
    """The operation conflicts with existing immutable admission state."""


class AdmissionDenied(AdmissionError):
    """A guarded transition or lifecycle operation was denied."""


class AdmissionOwnershipError(AdmissionDenied):
    """A broker-owned database was opened without its controller capability."""


class AdmissionBusy(AdmissionError):
    """The database was busy or locked; no operation was accepted."""


class RetryDenied(AdmissionError):
    """A retry was requested without a valid retry lifecycle."""


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _required_text(value: object, name: str, *, max_length: int = 200) -> str:
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise AdmissionValidationError(f"{name} must be a non-empty bounded string")
    return value


def _required_bytes(value: object, name: str, *, max_length: int = 1_000_000) -> bytes:
    if not isinstance(value, bytes) or not value or len(value) > max_length:
        raise AdmissionValidationError(f"{name} must be non-empty bounded bytes")
    return value


def _required_int(value: object, name: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise AdmissionValidationError(f"{name} must be an integer >= {minimum}")
    return value


@dataclass(frozen=True, slots=True)
class SyntheticTrustedAction:
    """Server-owned synthetic action fixture; not a production identity service."""

    trusted_action_id: str
    run_id: str
    execution_id: str
    normalized_trial_id: str
    session_id: str
    turn: int
    component: str
    logical_sequence: int
    action_payload: bytes
    origin: Literal["synthetic_fixture_v1"] = "synthetic_fixture_v1"

    def validate(self) -> None:
        _required_text(self.trusted_action_id, "trusted_action_id")
        _required_text(self.run_id, "run_id")
        _required_text(self.execution_id, "execution_id")
        _required_text(self.normalized_trial_id, "normalized_trial_id")
        _required_text(self.session_id, "session_id")
        _required_int(self.turn, "turn", minimum=1)
        _required_text(self.component, "component")
        _required_int(self.logical_sequence, "logical_sequence")
        _required_bytes(self.action_payload, "action_payload")
        if self.origin != SYNTHETIC_ORIGIN:
            raise AdmissionValidationError("Only synthetic fixture action provenance is supported")


@dataclass(frozen=True, slots=True)
class SyntheticAdmission:
    """Immutable synthetic action and exact local request bytes."""

    action: SyntheticTrustedAction
    route_id: str
    provider: str
    requested_model: str
    request_bytes: bytes
    tool_delivery: Mapping[str, Any] | None
    policy_id: str
    budget_binding: str

    def validate(self) -> None:
        self.action.validate()
        _required_text(self.route_id, "route_id")
        _required_text(self.provider, "provider")
        _required_text(self.requested_model, "requested_model")
        _required_bytes(self.request_bytes, "request_bytes")
        _required_text(self.policy_id, "policy_id")
        _required_text(self.budget_binding, "budget_binding")
        if self.tool_delivery is not None and not isinstance(self.tool_delivery, Mapping):
            raise AdmissionValidationError("tool_delivery must be a mapping or None")


def _no_send_proof_id(
    *,
    ledger_id: str,
    run_id: str,
    execution_id: str,
    session_id: str,
    attempt_id: str,
    logical_request_id: str,
    owner_token: str,
    lease_generation: int,
    issued_at: int,
) -> str:
    return _sha256(
        _canonical(
            {
                "schema": "p39142-no-send-proof.v1",
                "ledger_id": ledger_id,
                "run_id": run_id,
                "execution_id": execution_id,
                "session_id": session_id,
                "attempt_id": attempt_id,
                "logical_request_id": logical_request_id,
                "owner_token": owner_token,
                "lease_generation": lease_generation,
                "state": "CLAIMED",
                "capability_state": "REVOKED",
                "issued_at": issued_at,
                "origin": "synthetic_recovery_authority",
            }
        )
    )


@dataclass(frozen=True, slots=True)
class SyntheticNoSendProof:
    """Internal ledger-scoped synthetic proof; not provider attestation."""

    proof_id: str
    ledger_id: str
    run_id: str
    execution_id: str
    session_id: str
    attempt_id: str
    logical_request_id: str
    owner_token: str
    lease_generation: int
    issued_at: int
    _token: object = field(repr=False, compare=False)
    state: Literal["CLAIMED"] = "CLAIMED"
    capability_state: Literal["REVOKED"] = "REVOKED"
    origin: Literal["synthetic_recovery_authority"] = "synthetic_recovery_authority"

    def __post_init__(self) -> None:
        if self.proof_id != _no_send_proof_id(
            ledger_id=self.ledger_id,
            run_id=self.run_id,
            execution_id=self.execution_id,
            session_id=self.session_id,
            attempt_id=self.attempt_id,
            logical_request_id=self.logical_request_id,
            owner_token=self.owner_token,
            lease_generation=self.lease_generation,
            issued_at=self.issued_at,
        ):
            raise AdmissionDenied("no-send proof identity is inconsistent")


@dataclass(frozen=True, slots=True)
class SyntheticRecoveryAuthority:
    """Ledger-bound recovery capability, provisioned only by the trusted harness."""

    _token: object = field(repr=False, compare=False)
    ledger_id: str

    def __post_init__(self) -> None:
        _required_text(self.ledger_id, "ledger_id")

    def issue_no_send_proof(
        self,
        *,
        run_id: str,
        execution_id: str,
        session_id: str,
        attempt_id: str,
        logical_request_id: str,
        owner_token: str,
        lease_generation: int,
        issued_at: int,
    ) -> SyntheticNoSendProof:
        return SyntheticNoSendProof(
            proof_id=_no_send_proof_id(
                ledger_id=self.ledger_id,
                run_id=run_id,
                execution_id=execution_id,
                session_id=session_id,
                attempt_id=attempt_id,
                logical_request_id=logical_request_id,
                owner_token=owner_token,
                lease_generation=lease_generation,
                issued_at=issued_at,
            ),
            ledger_id=self.ledger_id,
            run_id=run_id,
            execution_id=execution_id,
            session_id=session_id,
            attempt_id=attempt_id,
            logical_request_id=logical_request_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
            issued_at=issued_at,
            _token=self._token,
        )


@dataclass(frozen=True, slots=True)
class SyntheticTransportObservation:
    """Synthetic observer record, not provider-issued or network proof."""

    observation_id: str
    ledger_id: str
    run_id: str
    execution_id: str
    attempt_id: str
    logical_request_id: str
    session_id: str
    owner_token: str
    lease_generation: int
    send_start_id: str
    _token: object = field(repr=False, compare=False)
    origin: Literal["synthetic_transport_observer"] = "synthetic_transport_observer"

    def __post_init__(self) -> None:
        if self.origin != "synthetic_transport_observer":
            raise AdmissionDenied("observation origin is invalid")


@dataclass(frozen=True, slots=True)
class SyntheticTransportObserverAuthority:
    """Ledger-bound observer capability, provisioned only by the trusted harness."""

    _token: object = field(repr=False, compare=False)
    ledger_id: str

    def __post_init__(self) -> None:
        _required_text(self.ledger_id, "ledger_id")

    def issue_observation(
        self,
        *,
        observation_id: str,
        run_id: str,
        execution_id: str,
        attempt_id: str,
        logical_request_id: str,
        session_id: str,
        owner_token: str,
        lease_generation: int,
        send_start_id: str,
    ) -> SyntheticTransportObservation:
        _required_text(observation_id, "observation_id")
        _required_text(run_id, "run_id")
        _required_text(execution_id, "execution_id")
        _required_text(attempt_id, "attempt_id")
        _required_text(logical_request_id, "logical_request_id")
        _required_text(session_id, "session_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        _required_text(send_start_id, "send_start_id")
        return SyntheticTransportObservation(
            observation_id=observation_id,
            ledger_id=self.ledger_id,
            run_id=run_id,
            execution_id=execution_id,
            attempt_id=attempt_id,
            logical_request_id=logical_request_id,
            session_id=session_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
            send_start_id=send_start_id,
            _token=self._token,
        )


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    created: bool
    logical_request_id: str
    physical_attempt_id: str
    trusted_action_id: str
    attempt_ordinal: int
    state: str
    request_sha256: str
    tool_delivery_present: int
    tool_delivery_sha256: str
    owner_token: str
    lease_generation: int
    capability_state: str


@dataclass(frozen=True, slots=True)
class DispatchAuthorization:
    attempt_id: str
    logical_request_id: str
    owner_token: str
    lease_generation: int
    dispatch_started_at: int
    synthetic_only: bool = True


@dataclass(frozen=True, slots=True)
class SendStartAuthorization:
    attempt_id: str
    send_start_id: str
    consumed_at: int
    synthetic_only: bool = True


@dataclass(frozen=True, slots=True)
class TerminalResult:
    attempt_id: str
    state: str
    finalized_at: int
    response_sha256: str | None
    evidence_digest: str | None
    no_send_evidence_digest: str | None
    terminal_marker: str | None


@dataclass(frozen=True, slots=True)
class RetryAuthorizationRecord:
    retry_authorization_id: str
    logical_request_id: str
    previous_physical_attempt_id: str
    previous_attempt_ordinal: int
    next_attempt_ordinal: int
    policy_id: str


@dataclass(frozen=True, slots=True)
class AttemptSnapshot:
    attempt_id: str
    logical_request_id: str
    attempt_ordinal: int
    state: str
    owner_token: str
    lease_generation: int
    request_sha256: str
    tool_delivery_present: int
    tool_delivery_sha256: str
    capability_state: str
    capability_consumed_at: int | None
    send_start_id: str | None
    capability_transport_observation_id: str | None
    retry_authorization_id: str | None
    dispatch_started_at: int | None
    response_sha256: str | None
    evidence_digest: str | None
    no_send_evidence_digest: str | None
    failure_class: str | None
    finalized_at: int | None
    terminal_state: str | None
    run_id: str
    execution_id: str
    session_id: str
    ledger_id: str
    trusted_action_id: str
    normalized_trial_id: str


@dataclass(frozen=True, slots=True)
class FakeSendEvent:
    attempt_id: str
    send_start_id: str
    consumed_at: int
    payload_sha256: str
    payload_length: int
    tool_delivery_present: int
    tool_delivery_sha256: str
    origin: Literal["offline_fake_sender"] = "offline_fake_sender"
    network: Literal[False] = False
    synthetic_only: Literal[True] = True


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _schema_manifest(db: sqlite3.Connection) -> dict[str, Any]:
    """Return a deterministic manifest of the installed admission schema."""
    objects = []
    for object_type, name, table_name, sql in db.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE type IN ('table','index','trigger') ORDER BY type, name"
    ):
        object_name = str(name)
        if object_name == "sqlite_sequence":
            continue
        objects.append(
            {
                "type": str(object_type),
                "name": object_name,
                "table": str(table_name),
                "sql": None if sql is None else str(sql),
            }
        )
    tables: dict[str, Any] = {}
    for item in objects:
        if item["type"] != "table":
            continue
        table = str(item["name"])
        quoted = _quoted(table)
        indexes = []
        for index in db.execute(f"PRAGMA index_list({quoted})").fetchall():
            index_row = [[list(index)]]
            index_name = index[1]
            if isinstance(index_name, str):
                index_row.append(
                    [list(row) for row in db.execute(f"PRAGMA index_xinfo({_quoted(index_name)})")]
                )
            indexes.append(index_row)
        tables[table] = {
            "xinfo": [list(row) for row in db.execute(f"PRAGMA table_xinfo({quoted})")],
            "foreign_keys": [list(row) for row in db.execute(f"PRAGMA foreign_key_list({quoted})")],
            "indexes": indexes,
        }
    return {"objects": objects, "tables": tables}


def _schema_fingerprint(manifest: Mapping[str, Any]) -> str:
    return _sha256(_canonical(dict(manifest)))


@lru_cache(maxsize=1)
def _reference_schema() -> tuple[dict[str, Any], str]:
    db = sqlite3.connect(":memory:")
    try:
        db.executescript(ADMISSION_DDL)
        manifest = _schema_manifest(db)
        return manifest, _schema_fingerprint(manifest)
    finally:
        db.close()


def _schema_difference(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> str:
    expected_objects = {
        (item["type"], item["name"]): item for item in expected.get("objects", [])
    }
    actual_objects = {(item["type"], item["name"]): item for item in actual.get("objects", [])}
    for key in sorted(set(expected_objects) | set(actual_objects)):
        if expected_objects.get(key) != actual_objects.get(key):
            return f"sqlite_schema object {key}"
    for table in sorted(set(expected.get("tables", {})) | set(actual.get("tables", {}))):
        if expected.get("tables", {}).get(table) != actual.get("tables", {}).get(table):
            return f"table metadata {table}"
    return "schema manifest"


BROKER_OWNERSHIP_SCHEMA = "p39145-broker-ownership.v1"
BROKER_OWNERSHIP_SUFFIX = ".broker-owned"


def broker_ownership_marker(path: str | Path) -> Path:
    """Return the sidecar marker used to fence a broker-owned database."""
    database = Path(path)
    return database.with_name(database.name + BROKER_OWNERSHIP_SUFFIX)


def process_creation_token(pid: int) -> str | None:
    """Return an OS process-creation token, or None when it cannot be verified."""
    if pid <= 0:
        return None
    if os.name == "nt":
        try:
            kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                creation = ctypes.c_ulonglong()
                exit_time = ctypes.c_ulonglong()
                kernel_time = ctypes.c_ulonglong()
                user_time = ctypes.c_ulonglong()
                if not kernel32.GetProcessTimes(
                    handle,
                    ctypes.byref(creation),
                    ctypes.byref(exit_time),
                    ctypes.byref(kernel_time),
                    ctypes.byref(user_time),
                ):
                    return None
                return str(creation.value)
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, AttributeError):
            return None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        close = stat_text.rfind(")")
        if close < 0:
            return None
        fields = stat_text[close + 2 :].split()
        if len(fields) < 20:
            return None
        return f"proc:{fields[19]}"
    except (OSError, UnicodeError, IndexError):
        return None


def _inspect_database_file(path: Path) -> tuple[int, int] | None:
    """Return (st_dev, st_ino) for a supported regular single-link file."""
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise AdmissionOwnershipError("symlink or junction database paths are not supported")
    try:
        status = path.stat()
    except FileNotFoundError:
        return None
    if not stat_module.S_ISREG(status.st_mode):
        raise AdmissionOwnershipError("database path is not a regular file")
    if status.st_nlink != 1:
        raise AdmissionOwnershipError(
            "database with multiple hardlinks is not a supported broker database"
        )
    if status.st_dev == 0 or status.st_ino == 0:
        raise AdmissionOwnershipError("database file identity is unavailable")
    return (int(status.st_dev), int(status.st_ino))


def read_broker_ownership(path: str | Path) -> dict[str, Any] | None:
    """Read a broker ownership marker, failing closed on malformed contents.

    The marker is untrusted metadata. Broker authority is the OS process identity
    encoded here and checked against the current process; no marker token is
    accepted as authority.
    """
    marker = broker_ownership_marker(path)
    if marker.is_symlink():
        raise AdmissionOwnershipError("broker ownership marker must not be a symlink")
    if not marker.exists():
        return None
    if not marker.is_file():
        raise AdmissionOwnershipError("broker ownership marker is not a regular file")
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError) as exc:
        raise AdmissionOwnershipError("broker ownership marker is unreadable") from exc
    if not isinstance(value, dict):
        raise AdmissionOwnershipError("broker ownership marker is malformed")
    schema = value.get("schema")
    database_path = value.get("database_path")
    broker_pid = value.get("broker_pid")
    creation = value.get("broker_pid_create_time")
    if (
        schema != BROKER_OWNERSHIP_SCHEMA
        or not isinstance(database_path, str)
        or not isinstance(broker_pid, int)
        or broker_pid < 0
        or not isinstance(creation, str)
        or not creation
    ):
        raise AdmissionOwnershipError("broker ownership marker is invalid")
    if Path(database_path) != Path(path).resolve():
        raise AdmissionOwnershipError("broker ownership marker is bound to another database path")
    return {
        "database_path": database_path,
        "broker_pid": broker_pid,
        "broker_pid_create_time": creation,
    }


class _AdmissionConnectionFactory:
    """Private SQLite connection and exact installed-schema attestation."""

    def __init__(self, path: str | Path, *, timeout_seconds: float = 30.0) -> None:
        self.path = Path(path)
        self.timeout_seconds = timeout_seconds
        self._reference, self.reference_fingerprint = _reference_schema()
        self.observed_fingerprint: str | None = None
        self._identity: tuple[int, int] | None = None
        self._transaction_checkpoint: Callable[[str], None] | None = None

    def connect(self) -> sqlite3.Connection:
        if sqlite3.sqlite_version_info < SQLITE_MIN_VERSION:
            raise AdmissionSchemaError("SQLite 3.37+ is required for STRICT tables")
        before = _inspect_database_file(self.path)
        if self._identity is not None and before != self._identity:
            raise AdmissionOwnershipError("database file identity changed during ledger lifetime")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=self.timeout_seconds, isolation_level=None)
        try:
            after = _inspect_database_file(self.path)
            if before is not None and after != before:
                raise AdmissionOwnershipError("database file identity changed during connection")
            if before is None and self._identity is not None:
                raise AdmissionOwnershipError("database file disappeared during connection")
            if self._identity is None:
                self._identity = after
            self._require_pragmas(db)
            return db
        except BaseException:
            db.close()
            raise

    @staticmethod
    def _require_pragmas(db: sqlite3.Connection) -> None:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA recursive_triggers=ON")
        foreign_keys = db.execute("PRAGMA foreign_keys").fetchone()
        recursive = db.execute("PRAGMA recursive_triggers").fetchone()
        if foreign_keys is None or foreign_keys[0] != 1:
            raise AdmissionSchemaError("foreign_keys must be ON")
        if recursive is None or recursive[0] != 1:
            raise AdmissionSchemaError("recursive_triggers must be ON")

    def initialize(self) -> None:
        db = self.connect()
        try:
            tables = {
                str(row[0])
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if not tables:
                db.executescript(ADMISSION_DDL)
            self.validate(db)
        finally:
            db.close()

    def validate_connection(self, db: sqlite3.Connection) -> None:
        self._require_pragmas(db)
        self.validate(db)

    def validate(self, db: sqlite3.Connection) -> None:
        self._require_pragmas(db)
        actual = _schema_manifest(db)
        if self._transaction_checkpoint is not None:
            self._transaction_checkpoint("schema_attestation")
        actual_fingerprint = _schema_fingerprint(actual)
        if actual_fingerprint != self.reference_fingerprint:
            raise AdmissionSchemaError(
                "installed schema attestation failed at "
                f"{_schema_difference(self._reference, actual)} "
                f"(expected {self.reference_fingerprint}, observed {actual_fingerprint})"
            )
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise AdmissionSchemaError("foreign_key_check is not empty")
        self.observed_fingerprint = actual_fingerprint


class OfflineAdmissionLedger:
    """Narrow offline API over the accepted P39134 schema."""

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] = time.time,
        lease_seconds: int = 30,
        timeout_seconds: float = 30.0,
        _checkpoint: Callable[[str], None] | None = None,
    ) -> None:
        if type(lease_seconds) is not int or lease_seconds < 1:
            raise AdmissionValidationError("lease_seconds must be a positive integer")
        if not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise AdmissionValidationError("timeout_seconds must be positive")
        ownership = read_broker_ownership(path)
        if ownership is not None:
            current_pid = os.getpid()
            current_creation = process_creation_token(current_pid)
            if (
                ownership["broker_pid"] != current_pid
                or current_creation is None
                or ownership["broker_pid_create_time"] != current_creation
            ):
                raise AdmissionOwnershipError(
                    "broker-owned database requires the running broker OS process identity"
                )
        self.clock = clock
        self.lease_seconds = lease_seconds
        self._checkpoint = _checkpoint
        self._factory = _AdmissionConnectionFactory(path, timeout_seconds=timeout_seconds)
        self._factory.initialize()
        self.ledger_id = _sha256(
            _canonical(
                {
                    "schema": "p39142-ledger-id.v1",
                    "path": str(Path(path).resolve()),
                    "schema_fingerprint": self._factory.reference_fingerprint,
                }
            )
        )
        self._recovery_token = object()
        self._observation_token = object()
        self._admissions: dict[str, SyntheticAdmission] = {}
        self._admissions_by_logical: dict[str, SyntheticAdmission] = {}

    @property
    def database_path(self) -> Path:
        """Read-only path for audit-only test connections."""
        return self._factory.path

    @property
    def schema_fingerprint(self) -> str:
        """Current exact installed-schema fingerprint, validated on read."""
        return cast(str, self._read(lambda db: _schema_fingerprint(_schema_manifest(db))))

    def _now(self) -> int:
        return int(self.clock())

    def _at(self, checkpoint: str) -> None:
        if self._checkpoint is not None:
            self._checkpoint(checkpoint)

    @contextmanager
    def _transaction(self, label: str = "transaction") -> Iterator[sqlite3.Connection]:
        db: sqlite3.Connection | None = None
        try:
            self._at(f"{label}:before_connect")
            db = self._factory.connect()
            # PRAGMAs are set before the transaction; the decisive schema
            # attestation runs under the write lock and before any mutation.
            self._at(f"{label}:before_begin")
            db.execute("BEGIN IMMEDIATE")
            self._at(f"{label}:after_begin")
            self._factory._transaction_checkpoint = lambda name: self._at(f"{label}:{name}")
            try:
                self._factory.validate(db)
            finally:
                self._factory._transaction_checkpoint = None
            self._at(f"{label}:after_attestation")
            yield db
            self._at(f"{label}:before_commit")
            db.commit()
            self._at(f"{label}:after_commit")
        except sqlite3.IntegrityError as exc:
            if db is not None:
                db.rollback()
            raise AdmissionConflict("admission constraint rejected the operation") from exc
        except sqlite3.OperationalError as exc:
            if db is not None:
                db.rollback()
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                raise AdmissionBusy("admission database is busy") from exc
            raise AdmissionError("admission database operation failed") from exc
        except BaseException:
            if db is not None:
                db.rollback()
            raise
        finally:
            if db is not None:
                db.close()

    def _read(self, operation: Callable[[sqlite3.Connection], Any]) -> Any:
        db: sqlite3.Connection | None = None
        try:
            db = self._factory.connect()
            self._factory.validate(db)
            return operation(db)
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            if "locked" in message or "busy" in message:
                raise AdmissionBusy("admission database is busy") from exc
            raise AdmissionError("admission database operation failed") from exc
        finally:
            if db is not None:
                db.close()

    def _action_digest(self, action: SyntheticTrustedAction) -> str:
        return _sha256(
            _canonical(
                {
                    "schema": "p39134-trusted-action.v1",
                    "trusted_action_id": action.trusted_action_id,
                    "run_id": action.run_id,
                    "execution_id": action.execution_id,
                    "normalized_trial_id": action.normalized_trial_id,
                    "session_id": action.session_id,
                    "turn": action.turn,
                    "component": action.component,
                    "logical_sequence": action.logical_sequence,
                    "action_payload_sha256": _sha256(action.action_payload),
                }
            )
        )

    def _digests(
        self, admission: SyntheticAdmission, *, broker_tool_canonicalization: bool = False
    ) -> tuple[str, int, str]:
        request_sha256 = _sha256(admission.request_bytes)
        if admission.tool_delivery is None:
            return request_sha256, 0, NO_TOOL_SHA256
        if broker_tool_canonicalization:
            tool_bytes = canonical_tool_bytes(admission.tool_delivery)
        else:
            tool_bytes = _canonical(dict(admission.tool_delivery))
        return request_sha256, 1, _sha256(tool_bytes)

    def admit(
        self,
        admission: SyntheticAdmission,
        *,
        _broker_tool_canonicalization: bool = False,
    ) -> AdmissionResult:
        if type(_broker_tool_canonicalization) is not bool:
            raise AdmissionValidationError(
                "_broker_tool_canonicalization must be an actual bool"
            )
        admission.validate()
        action = admission.action
        action_sha256 = self._action_digest(action)
        request_sha256, tool_present, tool_sha256 = self._digests(
            admission, broker_tool_canonicalization=_broker_tool_canonicalization
        )
        now = self._now()
        with self._transaction("admit") as db:
            existing = db.execute(
                "SELECT trusted_action_id, run_id, execution_id, normalized_trial_id, "
                "session_id, turn, component, logical_sequence, action_sha256 "
                "FROM provider_trusted_action WHERE trusted_action_id=?",
                (action.trusted_action_id,),
            ).fetchone()
            expected_action = (
                action.trusted_action_id,
                action.run_id,
                action.execution_id,
                action.normalized_trial_id,
                action.session_id,
                action.turn,
                action.component,
                action.logical_sequence,
                action_sha256,
            )
            if existing is not None:
                if tuple(existing) != expected_action:
                    raise AdmissionConflict("trusted action identity or digest differs")
                logical = db.execute(
                    "SELECT logical_request_id, request_sha256, tool_delivery_present, "
                    "tool_delivery_sha256, route_id, provider, requested_model "
                    "FROM provider_logical_request WHERE trusted_action_id=?",
                    (action.trusted_action_id,),
                ).fetchone()
                if logical is None:
                    raise AdmissionConflict("trusted action has no logical request")
                if tuple(logical[1:]) != (
                    request_sha256,
                    tool_present,
                    tool_sha256,
                    admission.route_id,
                    admission.provider,
                    admission.requested_model,
                ):
                    raise AdmissionConflict("duplicate action has different request semantics")
                attempt = db.execute(
                    "SELECT physical_attempt_id, attempt_ordinal, state, request_sha256, "
                    "tool_delivery_present, tool_delivery_sha256, owner_token, lease_generation "
                    "FROM provider_physical_attempt WHERE logical_request_id=? "
                    "ORDER BY attempt_ordinal LIMIT 1",
                    (logical[0],),
                ).fetchone()
                if attempt is None:
                    raise AdmissionConflict("trusted action has no physical attempt")
                capability = db.execute(
                    "SELECT state FROM provider_send_capability WHERE physical_attempt_id=?",
                    (attempt[0],),
                ).fetchone()
                if capability is None:
                    raise AdmissionConflict("admission capability is missing")
                result = AdmissionResult(
                    created=False,
                    logical_request_id=str(logical[0]),
                    physical_attempt_id=str(attempt[0]),
                    trusted_action_id=action.trusted_action_id,
                    attempt_ordinal=int(attempt[1]),
                    state=str(attempt[2]),
                    request_sha256=str(attempt[3]),
                    tool_delivery_present=int(attempt[4]),
                    tool_delivery_sha256=str(attempt[5]),
                    owner_token=str(attempt[6]),
                    lease_generation=int(attempt[7]),
                    capability_state=str(capability[0]),
                )
                self._admissions[result.physical_attempt_id] = admission
                self._admissions_by_logical[result.logical_request_id] = admission
                return result
            logical_request_id = uuid4().hex
            physical_attempt_id = uuid4().hex
            nonce = secrets.token_hex(32)
            owner_token = secrets.token_hex(16)
            lease_generation = 0
            lease_expires_at = now + self.lease_seconds
            db.execute(
                "INSERT INTO provider_trusted_action "
                "(trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, "
                "turn, component, logical_sequence, action_sha256, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    action.trusted_action_id,
                    action.run_id,
                    action.execution_id,
                    action.normalized_trial_id,
                    action.session_id,
                    action.turn,
                    action.component,
                    action.logical_sequence,
                    action_sha256,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO provider_logical_request "
                "(logical_request_id, trusted_action_id, run_id, execution_id, "
                "normalized_trial_id, session_id, turn, component, logical_sequence, "
                "route_id, provider, requested_model, request_sha256, tool_delivery_present, "
                "tool_delivery_sha256, policy_id, budget_binding, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    logical_request_id,
                    action.trusted_action_id,
                    action.run_id,
                    action.execution_id,
                    action.normalized_trial_id,
                    action.session_id,
                    action.turn,
                    action.component,
                    action.logical_sequence,
                    admission.route_id,
                    admission.provider,
                    admission.requested_model,
                    request_sha256,
                    tool_present,
                    tool_sha256,
                    admission.policy_id,
                    admission.budget_binding,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO provider_physical_attempt "
                "(physical_attempt_id, logical_request_id, nonce, attempt_ordinal, "
                "trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, "
                "turn, component, logical_sequence, route_id, provider, requested_model, "
                "request_sha256, tool_delivery_present, tool_delivery_sha256, state, "
                "owner_token, lease_generation, lease_expires_at, retry_authorization_id, "
                "no_send_evidence_digest, dispatch_started_at, finalized_at, "
                "transport_observation_id, response_sha256, evidence_digest, failure_class, "
                "created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    physical_attempt_id,
                    logical_request_id,
                    nonce,
                    0,
                    action.trusted_action_id,
                    action.run_id,
                    action.execution_id,
                    action.normalized_trial_id,
                    action.session_id,
                    action.turn,
                    action.component,
                    action.logical_sequence,
                    admission.route_id,
                    admission.provider,
                    admission.requested_model,
                    request_sha256,
                    tool_present,
                    tool_sha256,
                    "CLAIMED",
                    owner_token,
                    lease_generation,
                    lease_expires_at,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    now,
                ),
            )
            capability = db.execute(
                "SELECT state FROM provider_send_capability WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if capability is None or capability[0] != "ISSUED":
                raise AdmissionConflict("initial capability was not issued exactly once")
            result = AdmissionResult(
                created=True,
                logical_request_id=logical_request_id,
                physical_attempt_id=physical_attempt_id,
                trusted_action_id=action.trusted_action_id,
                attempt_ordinal=0,
                state="CLAIMED",
                request_sha256=request_sha256,
                tool_delivery_present=tool_present,
                tool_delivery_sha256=tool_sha256,
                owner_token=owner_token,
                lease_generation=lease_generation,
                capability_state=str(capability[0]),
            )
            self._admissions[result.physical_attempt_id] = admission
            self._admissions_by_logical[result.logical_request_id] = admission
            return result

    def dispatch(
        self, physical_attempt_id: str, owner_token: str, lease_generation: int
    ) -> DispatchAuthorization:
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        now = self._now()
        with self._transaction("dispatch") as db:
            cursor = db.execute(
                "UPDATE provider_physical_attempt SET state='DISPATCHING', "
                "dispatch_started_at=? WHERE physical_attempt_id=? AND state='CLAIMED' "
                "AND owner_token=? AND lease_generation=? AND EXISTS ("
                "SELECT 1 FROM provider_send_capability WHERE physical_attempt_id=? "
                "AND state='ISSUED' AND owner_token=? AND lease_generation=?)",
                (
                    now,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("CLAIMED -> DISPATCHING CAS was denied")
            row = db.execute(
                "SELECT logical_request_id, dispatch_started_at FROM provider_physical_attempt "
                "WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if row is None or row[1] is None:
                raise AdmissionDenied("dispatch state was not durably recorded")
            return DispatchAuthorization(
                attempt_id=physical_attempt_id,
                logical_request_id=str(row[0]),
                owner_token=owner_token,
                lease_generation=lease_generation,
                dispatch_started_at=int(row[1]),
            )

    def consume_send_start(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        send_start_id: str | None = None,
    ) -> SendStartAuthorization:
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        send_start = send_start_id or f"send-start:{uuid4().hex}"
        _required_text(send_start, "send_start_id")
        consumed_at = self._now()
        with self._transaction("consume") as db:
            cursor = db.execute(
                "UPDATE provider_send_capability SET state='CONSUMED', consumed_at=?, "
                "send_start_id=? WHERE physical_attempt_id=? AND state='ISSUED' "
                "AND owner_token=? AND lease_generation=? AND EXISTS ("
                "SELECT 1 FROM provider_physical_attempt WHERE physical_attempt_id=? "
                "AND state='DISPATCHING' AND owner_token=? AND lease_generation=?)",
                (
                    consumed_at,
                    send_start,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("send-start capability consumption was denied")
            return SendStartAuthorization(
                attempt_id=physical_attempt_id,
                send_start_id=send_start,
                consumed_at=consumed_at,
            )

    def revoke_send_capability(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
    ) -> str:
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        revoked_at = self._now()
        with self._transaction("revoke") as db:
            cursor = db.execute(
                "UPDATE provider_send_capability SET state='REVOKED', revoked_at=? "
                "WHERE physical_attempt_id=? AND state='ISSUED' AND owner_token=? "
                "AND lease_generation=? AND EXISTS ("
                "SELECT 1 FROM provider_physical_attempt WHERE physical_attempt_id=? "
                "AND state IN ('CLAIMED','DISPATCHING') AND owner_token=? AND lease_generation=?)",
                (
                    revoked_at,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("capability revocation was denied")
            return "REVOKED"

    def record_transport_observation(
        self,
        observation: SyntheticTransportObservation,
        *,
        authority: SyntheticTransportObserverAuthority,
    ) -> None:
        if not isinstance(authority, SyntheticTransportObserverAuthority):
            raise AdmissionDenied("trusted synthetic observation authority is required")
        if not isinstance(observation, SyntheticTransportObservation):
            raise AdmissionValidationError("a synthetic observation object is required")
        if authority._token is not self._observation_token or observation._token is not self._observation_token:
            raise AdmissionDenied("observation was not issued by this ledger's observer")
        if authority.ledger_id != self.ledger_id or observation.ledger_id != self.ledger_id:
            raise AdmissionDenied("observation or authority belongs to another ledger")
        if observation.origin != "synthetic_transport_observer":
            raise AdmissionDenied("observation origin is not the synthetic observer")
        _required_text(observation.observation_id, "observation_id")
        _required_text(observation.attempt_id, "attempt_id")
        _required_text(observation.logical_request_id, "logical_request_id")
        _required_text(observation.session_id, "session_id")
        _required_text(observation.owner_token, "owner_token")
        _required_int(observation.lease_generation, "lease_generation")
        _required_text(observation.send_start_id, "send_start_id")
        with self._transaction("observe") as db:
            row = db.execute(
                "SELECT a.logical_request_id, a.run_id, a.execution_id, a.session_id, "
                "a.owner_token, a.lease_generation, c.state, c.send_start_id, "
                "c.transport_observation_id FROM provider_physical_attempt a "
                "JOIN provider_send_capability c ON c.physical_attempt_id=a.physical_attempt_id "
                "WHERE a.physical_attempt_id=?",
                (observation.attempt_id,),
            ).fetchone()
            if row is None:
                raise AdmissionDenied("attempt is missing for observation")
            if (
                row[0] != observation.logical_request_id
                or row[1] != observation.run_id
                or row[2] != observation.execution_id
                or row[3] != observation.session_id
                or row[4] != observation.owner_token
                or row[5] != observation.lease_generation
                or row[6] != "CONSUMED"
                or row[7] != observation.send_start_id
            ):
                raise AdmissionDenied("observation identity does not match the consumed capability")
            if row[8] is not None:
                raise AdmissionDenied("transport observation was already assigned")
            duplicate = db.execute(
                "SELECT 1 FROM provider_send_capability "
                "WHERE transport_observation_id=? AND physical_attempt_id<>?",
                (observation.observation_id, observation.attempt_id),
            ).fetchone()
            if duplicate is not None:
                raise AdmissionDenied("observation ID is already bound to another attempt")
            cursor = db.execute(
                "UPDATE provider_send_capability SET transport_observation_id=? "
                "WHERE physical_attempt_id=? AND state='CONSUMED' "
                "AND send_start_id=? AND owner_token=? AND lease_generation=? "
                "AND transport_observation_id IS NULL",
                (
                    observation.observation_id,
                    observation.attempt_id,
                    observation.send_start_id,
                    observation.owner_token,
                    observation.lease_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("transport observation is not assignable")

    def _terminal(self, db: sqlite3.Connection, attempt_id: str) -> TerminalResult:
        row = db.execute(
            "SELECT state, finalized_at, response_sha256, evidence_digest, "
            "no_send_evidence_digest FROM provider_physical_attempt "
            "WHERE physical_attempt_id=?",
            (attempt_id,),
        ).fetchone()
        if row is None:
            raise AdmissionDenied("attempt is missing")
        marker = db.execute(
            "SELECT terminal_state FROM provider_logical_no_retry "
            "WHERE physical_attempt_id=?",
            (attempt_id,),
        ).fetchone()
        return TerminalResult(
            attempt_id=attempt_id,
            state=str(row[0]),
            finalized_at=int(row[1]),
            response_sha256=row[2],
            evidence_digest=row[3],
            no_send_evidence_digest=row[4],
            terminal_marker=None if marker is None else str(marker[0]),
        )

    def finalize_completed(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        response_bytes: bytes,
        evidence_bytes: bytes,
        transport_observation_id: str,
    ) -> TerminalResult:
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        response = _required_bytes(response_bytes, "response_bytes")
        evidence = _required_bytes(evidence_bytes, "evidence_bytes")
        transport = _required_text(transport_observation_id, "transport_observation_id")
        finalized_at = self._now()
        with self._transaction("finalize_completed") as db:
            cursor = db.execute(
                "UPDATE provider_physical_attempt SET state='COMPLETED', "
                "response_sha256=?, evidence_digest=?, transport_observation_id=?, "
                "finalized_at=? WHERE physical_attempt_id=? AND state='DISPATCHING' "
                "AND owner_token=? AND lease_generation=? AND EXISTS ("
                "SELECT 1 FROM provider_send_capability WHERE physical_attempt_id=? "
                "AND state='CONSUMED')",
                (
                    _sha256(response),
                    _sha256(evidence),
                    transport,
                    finalized_at,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                    physical_attempt_id,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("COMPLETED finalization was denied")
            return self._terminal(db, physical_attempt_id)

    def finalize_failed_before_send(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        authority: SyntheticRecoveryAuthority,
        proof: SyntheticNoSendProof,
        failure_class: str = "SYNTHETIC_NO_SEND_PROOF",
    ) -> TerminalResult:
        if not isinstance(authority, SyntheticRecoveryAuthority):
            raise AdmissionDenied("trusted synthetic recovery authority is required")
        if not isinstance(proof, SyntheticNoSendProof):
            raise AdmissionDenied("a trusted synthetic no-send proof is required")
        if proof.origin != "synthetic_recovery_authority":
            raise AdmissionDenied("no-send proof origin is not trusted")
        if authority._token is not self._recovery_token or proof._token is not self._recovery_token:
            raise AdmissionDenied("no-send proof was not issued by this ledger's recovery authority")
        if authority.ledger_id != self.ledger_id or proof.ledger_id != self.ledger_id:
            raise AdmissionDenied("no-send proof or authority belongs to another ledger")
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        classification = _required_text(failure_class, "failure_class")
        with self._transaction("finalize_failed") as db:
            attempt = db.execute(
                "SELECT logical_request_id, state, owner_token, lease_generation, "
                "dispatch_started_at, run_id, execution_id, session_id "
                "FROM provider_physical_attempt WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if attempt is None or tuple(attempt[1:4]) != (
                "CLAIMED",
                owner_token,
                lease_generation,
            ) or attempt[4] is not None:
                raise AdmissionDenied("FAILED_BEFORE_SEND proof does not match a CLAIMED attempt")
            capability = db.execute(
                "SELECT state FROM provider_send_capability WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if capability is None or capability[0] != "REVOKED":
                raise AdmissionDenied("FAILED_BEFORE_SEND requires a revoked capability")
            if (
                proof.attempt_id != physical_attempt_id
                or proof.logical_request_id != str(attempt[0])
                or proof.owner_token != owner_token
                or proof.lease_generation != lease_generation
                or proof.state != "CLAIMED"
                or proof.capability_state != "REVOKED"
                or proof.run_id != str(attempt[5])
                or proof.execution_id != str(attempt[6])
                or proof.session_id != str(attempt[7])
            ):
                raise AdmissionDenied("no-send proof is not bound to this attempt")
            cursor = db.execute(
                "UPDATE provider_physical_attempt SET state='FAILED_BEFORE_SEND', "
                "no_send_evidence_digest=?, failure_class=?, finalized_at=? "
                "WHERE physical_attempt_id=? AND state='CLAIMED' "
                "AND owner_token=? AND lease_generation=?",
                (
                    proof.proof_id,
                    classification,
                    proof.issued_at,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("FAILED_BEFORE_SEND finalization was denied")
            return self._terminal(db, physical_attempt_id)

    def _finalize_unknown_or_incomplete(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        state: Literal["UNKNOWN_REMOTE_EFFECT", "EVIDENCE_INCOMPLETE"],
        failure_class: str,
        response_bytes: bytes | None,
        evidence_bytes: bytes | None,
        transport_observation_id: str | None,
    ) -> TerminalResult:
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        classification = _required_text(failure_class, "failure_class")
        if (response_bytes is None) != (evidence_bytes is None):
            raise AdmissionValidationError("response and evidence must both be present or absent")
        response_sha = None if response_bytes is None else _sha256(
            _required_bytes(response_bytes, "response_bytes")
        )
        evidence_sha = None if evidence_bytes is None else _sha256(
            _required_bytes(evidence_bytes, "evidence_bytes")
        )
        transport = (
            None
            if transport_observation_id is None
            else _required_text(transport_observation_id, "transport_observation_id")
        )
        finalized_at = self._now()
        with self._transaction("finalize_unknown") as db:
            cursor = db.execute(
                "UPDATE provider_physical_attempt SET state=?, response_sha256=?, "
                "evidence_digest=?, transport_observation_id=?, failure_class=?, "
                "finalized_at=? WHERE physical_attempt_id=? AND state='DISPATCHING' "
                "AND owner_token=? AND lease_generation=? AND EXISTS ("
                "SELECT 1 FROM provider_send_capability WHERE physical_attempt_id=? "
                "AND state IN ('REVOKED','CONSUMED'))",
                (
                    state,
                    response_sha,
                    evidence_sha,
                    transport,
                    classification,
                    finalized_at,
                    physical_attempt_id,
                    owner_token,
                    lease_generation,
                    physical_attempt_id,
                ),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied(f"{state} finalization was denied")
            return self._terminal(db, physical_attempt_id)

    def finalize_unknown(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        response_bytes: bytes | None = None,
        evidence_bytes: bytes | None = None,
        transport_observation_id: str | None = None,
        failure_class: str = "SYNTHETIC_UNKNOWN_REMOTE_EFFECT",
    ) -> TerminalResult:
        return self._finalize_unknown_or_incomplete(
            physical_attempt_id,
            owner_token,
            lease_generation,
            "UNKNOWN_REMOTE_EFFECT",
            failure_class,
            response_bytes,
            evidence_bytes,
            transport_observation_id,
        )

    def finalize_evidence_incomplete(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        response_bytes: bytes | None = None,
        evidence_bytes: bytes | None = None,
        transport_observation_id: str | None = None,
        failure_class: str = "SYNTHETIC_EVIDENCE_INCOMPLETE",
    ) -> TerminalResult:
        return self._finalize_unknown_or_incomplete(
            physical_attempt_id,
            owner_token,
            lease_generation,
            "EVIDENCE_INCOMPLETE",
            failure_class,
            response_bytes,
            evidence_bytes,
            transport_observation_id,
        )

    def authorize_retry(
        self,
        previous_attempt_id: str,
        *,
        authority: SyntheticRecoveryAuthority,
        proof: SyntheticNoSendProof,
        policy_id: str = "synthetic-retry-policy.v1",
    ) -> RetryAuthorizationRecord:
        if not isinstance(authority, SyntheticRecoveryAuthority):
            raise AdmissionDenied("trusted synthetic recovery authority is required")
        if not isinstance(proof, SyntheticNoSendProof):
            raise AdmissionDenied("a trusted synthetic no-send proof is required")
        if authority._token is not self._recovery_token or proof._token is not self._recovery_token:
            raise AdmissionDenied("no-send proof was not issued by this ledger's recovery authority")
        if authority.ledger_id != self.ledger_id or proof.ledger_id != self.ledger_id:
            raise AdmissionDenied("no-send proof or authority belongs to another ledger")
        _required_text(previous_attempt_id, "previous_attempt_id")
        policy = _required_text(policy_id, "policy_id")
        with self._transaction("authorize_retry") as db:
            previous = db.execute(
                "SELECT logical_request_id, attempt_ordinal, trusted_action_id, run_id, "
                "execution_id, normalized_trial_id, session_id, no_send_evidence_digest, "
                "state, owner_token, lease_generation, dispatch_started_at, finalized_at "
                "FROM provider_physical_attempt WHERE physical_attempt_id=?",
                (previous_attempt_id,),
            ).fetchone()
            if previous is None or previous[8] != "FAILED_BEFORE_SEND":
                raise RetryDenied("only a FAILED_BEFORE_SEND attempt may authorize retry")
            if previous[11] is not None:
                raise RetryDenied("FAILED_BEFORE_SEND must be proven from CLAIMED, not DISPATCHING")
            capability = db.execute(
                "SELECT state FROM provider_send_capability WHERE physical_attempt_id=?",
                (previous_attempt_id,),
            ).fetchone()
            if capability is None or capability[0] != "REVOKED":
                raise RetryDenied("failed attempt does not have a revoked capability")
            if (
                proof.attempt_id != previous_attempt_id
                or proof.logical_request_id != str(previous[0])
                or proof.owner_token != str(previous[9])
                or proof.lease_generation != int(previous[10])
                or proof.state != "CLAIMED"
                or proof.capability_state != "REVOKED"
                or proof.proof_id != str(previous[7])
                or proof.issued_at != int(previous[12])
                or proof.run_id != str(previous[3])
                or proof.execution_id != str(previous[4])
                or proof.session_id != str(previous[6])
            ):
                raise RetryDenied("no-send proof is not bound to this failed attempt")
            retry_id = uuid4().hex
            next_ordinal = int(previous[1]) + 1
            db.execute(
                "INSERT INTO provider_retry_authorization "
                "(retry_authorization_id, logical_request_id, previous_physical_attempt_id, "
                "previous_attempt_ordinal, previous_terminal_state, trusted_action_id, "
                "run_id, execution_id, normalized_trial_id, session_id, "
                "next_attempt_ordinal, policy_id, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    retry_id,
                    str(previous[0]),
                    previous_attempt_id,
                    int(previous[1]),
                    "FAILED_BEFORE_SEND",
                    str(previous[2]),
                    str(previous[3]),
                    str(previous[4]),
                    str(previous[5]),
                    str(previous[6]),
                    next_ordinal,
                    policy,
                    self._now(),
                ),
            )
            return RetryAuthorizationRecord(
                retry_authorization_id=retry_id,
                logical_request_id=str(previous[0]),
                previous_physical_attempt_id=previous_attempt_id,
                previous_attempt_ordinal=int(previous[1]),
                next_attempt_ordinal=next_ordinal,
                policy_id=policy,
            )

    def admit_retry(self, retry_authorization_id: str) -> AdmissionResult:
        _required_text(retry_authorization_id, "retry_authorization_id")
        now = self._now()
        with self._transaction("admit_retry") as db:
            auth = db.execute(
                "SELECT logical_request_id, previous_physical_attempt_id, "
                "previous_attempt_ordinal, next_attempt_ordinal, trusted_action_id, "
                "run_id, execution_id, normalized_trial_id, session_id "
                "FROM provider_retry_authorization WHERE retry_authorization_id=?",
                (retry_authorization_id,),
            ).fetchone()
            if auth is None:
                raise RetryDenied("retry authorization does not exist")
            logical_id = str(auth[0])
            previous = db.execute(
                "SELECT state, no_send_evidence_digest FROM provider_physical_attempt "
                "WHERE physical_attempt_id=?",
                (str(auth[1]),),
            ).fetchone()
            if previous is None or previous[0] != "FAILED_BEFORE_SEND" or not previous[1]:
                raise RetryDenied("previous attempt is not proven failed-before-send")
            logical = db.execute(
                "SELECT trusted_action_id, run_id, execution_id, normalized_trial_id, "
                "session_id, turn, component, logical_sequence, route_id, provider, "
                "requested_model, request_sha256, tool_delivery_present, tool_delivery_sha256 "
                "FROM provider_logical_request WHERE logical_request_id=?",
                (logical_id,),
            ).fetchone()
            if logical is None:
                raise RetryDenied("logical request is missing")
            physical_attempt_id = uuid4().hex
            owner_token = secrets.token_hex(16)
            db.execute(
                "INSERT INTO provider_physical_attempt "
                "(physical_attempt_id, logical_request_id, nonce, attempt_ordinal, "
                "trusted_action_id, run_id, execution_id, normalized_trial_id, session_id, "
                "turn, component, logical_sequence, route_id, provider, requested_model, "
                "request_sha256, tool_delivery_present, tool_delivery_sha256, state, "
                "owner_token, lease_generation, lease_expires_at, retry_authorization_id, "
                "no_send_evidence_digest, dispatch_started_at, finalized_at, "
                "transport_observation_id, response_sha256, evidence_digest, failure_class, "
                "created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    physical_attempt_id,
                    logical_id,
                    secrets.token_hex(32),
                    int(auth[3]),
                    str(logical[0]),
                    str(logical[1]),
                    str(logical[2]),
                    str(logical[3]),
                    str(logical[4]),
                    int(logical[5]),
                    str(logical[6]),
                    int(logical[7]),
                    str(logical[8]),
                    str(logical[9]),
                    str(logical[10]),
                    str(logical[11]),
                    int(logical[12]),
                    str(logical[13]),
                    "CLAIMED",
                    owner_token,
                    0,
                    now + self.lease_seconds,
                    retry_authorization_id,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    now,
                ),
            )
            capability = db.execute(
                "SELECT state FROM provider_send_capability WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if capability is None or capability[0] != "ISSUED":
                raise AdmissionConflict("retry capability was not issued")
            result = AdmissionResult(
                created=True,
                logical_request_id=logical_id,
                physical_attempt_id=physical_attempt_id,
                trusted_action_id=str(logical[0]),
                attempt_ordinal=int(auth[3]),
                state="CLAIMED",
                request_sha256=str(logical[11]),
                tool_delivery_present=int(logical[12]),
                tool_delivery_sha256=str(logical[13]),
                owner_token=owner_token,
                lease_generation=0,
                capability_state=str(capability[0]),
            )
            original = self._admissions_by_logical.get(logical_id)
            if original is not None:
                self._admissions[result.physical_attempt_id] = original
            return result

    def recover_claimed_before_send(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        authority: SyntheticRecoveryAuthority,
        failure_class: str = "SYNTHETIC_CLAIMED_RECOVERY",
    ) -> AttemptSnapshot:
        if not isinstance(authority, SyntheticRecoveryAuthority):
            raise AdmissionDenied("trusted synthetic recovery authority is required")
        if authority._token is not self._recovery_token:
            raise AdmissionDenied("recovery authority was not issued by this ledger")
        if authority._token is not self._recovery_token:
            raise AdmissionDenied("recovery authority was not issued by this ledger")
        if authority.ledger_id != self.ledger_id:
            raise AdmissionDenied("recovery authority belongs to another ledger")
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        classification = _required_text(failure_class, "failure_class")
        now = self._now()
        with self._transaction("recover_claimed") as db:
            attempt = db.execute(
                "SELECT logical_request_id, state, owner_token, lease_generation, "
                "dispatch_started_at, run_id, execution_id, session_id "
                "FROM provider_physical_attempt WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if attempt is None or tuple(attempt[1:4]) != (
                "CLAIMED",
                owner_token,
                lease_generation,
            ) or attempt[4] is not None:
                raise AdmissionDenied("CLAIMED recovery requires the exact expected attempt")
            capability = db.execute(
                "SELECT state FROM provider_send_capability WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if capability is None:
                raise AdmissionDenied("capability is missing")
            if capability[0] == "ISSUED":
                db.execute(
                    "UPDATE provider_send_capability SET state='REVOKED', revoked_at=? "
                    "WHERE physical_attempt_id=? AND state='ISSUED'",
                    (now, physical_attempt_id),
                )
            elif capability[0] != "REVOKED":
                raise AdmissionDenied("CLAIMED recovery cannot revoke a consumed capability")
            proof = authority.issue_no_send_proof(
                run_id=str(attempt[5]),
                execution_id=str(attempt[6]),
                session_id=str(attempt[7]),
                attempt_id=physical_attempt_id,
                logical_request_id=str(attempt[0]),
                owner_token=owner_token,
                lease_generation=lease_generation,
                issued_at=now,
            )
            cursor = db.execute(
                "UPDATE provider_physical_attempt SET state='FAILED_BEFORE_SEND', "
                "no_send_evidence_digest=?, failure_class=?, finalized_at=? "
                "WHERE physical_attempt_id=? AND state='CLAIMED' "
                "AND owner_token=? AND lease_generation=?",
                (proof.proof_id, classification, now, physical_attempt_id, owner_token, lease_generation),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("CLAIMED recovery finalization was denied")
            return self._snapshot(db, physical_attempt_id)

    def recover_dispatching_unknown(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        authority: SyntheticRecoveryAuthority,
        failure_class: str = "SYNTHETIC_RECOVERY_UNKNOWN",
    ) -> AttemptSnapshot:
        if not isinstance(authority, SyntheticRecoveryAuthority):
            raise AdmissionDenied("trusted synthetic recovery authority is required")
        if authority.ledger_id != self.ledger_id:
            raise AdmissionDenied("recovery authority belongs to another ledger")
        _required_text(physical_attempt_id, "physical_attempt_id")
        _required_text(owner_token, "owner_token")
        _required_int(lease_generation, "lease_generation")
        classification = _required_text(failure_class, "failure_class")
        now = self._now()
        with self._transaction("recover_dispatching") as db:
            attempt = db.execute(
                "SELECT state, owner_token, lease_generation FROM provider_physical_attempt "
                "WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if attempt is None or tuple(attempt[0:3]) != (
                "DISPATCHING",
                owner_token,
                lease_generation,
            ):
                raise AdmissionDenied("DISPATCHING recovery requires the exact expected attempt")
            capability = db.execute(
                "SELECT state FROM provider_send_capability WHERE physical_attempt_id=?",
                (physical_attempt_id,),
            ).fetchone()
            if capability is None:
                raise AdmissionDenied("capability is missing")
            if capability[0] == "ISSUED":
                db.execute(
                    "UPDATE provider_send_capability SET state='REVOKED', revoked_at=? "
                    "WHERE physical_attempt_id=? AND state='ISSUED'",
                    (now, physical_attempt_id),
                )
            elif capability[0] not in {"REVOKED", "CONSUMED"}:
                raise AdmissionDenied("invalid capability state for recovery")
            cursor = db.execute(
                "UPDATE provider_physical_attempt SET state='UNKNOWN_REMOTE_EFFECT', "
                "failure_class=?, finalized_at=? WHERE physical_attempt_id=? "
                "AND state='DISPATCHING' AND owner_token=? AND lease_generation=?",
                (classification, now, physical_attempt_id, owner_token, lease_generation),
            )
            if cursor.rowcount != 1:
                raise AdmissionDenied("DISPATCHING recovery finalization was denied")
            return self._snapshot(db, physical_attempt_id)

    def _snapshot(self, db: sqlite3.Connection, physical_attempt_id: str) -> AttemptSnapshot:
        row = db.execute(
            "SELECT a.logical_request_id, a.attempt_ordinal, a.state, a.owner_token, "
            "a.lease_generation, a.request_sha256, a.tool_delivery_present, "
            "a.tool_delivery_sha256, c.state, c.consumed_at, c.send_start_id, "
            "c.transport_observation_id, a.retry_authorization_id, a.dispatch_started_at, "
            "a.response_sha256, a.evidence_digest, a.no_send_evidence_digest, "
            "a.failure_class, a.finalized_at, n.terminal_state, "
            "a.run_id, a.execution_id, a.session_id, "
            "a.trusted_action_id, a.normalized_trial_id "
            "FROM provider_physical_attempt a "
            "JOIN provider_send_capability c ON c.physical_attempt_id=a.physical_attempt_id "
            "LEFT JOIN provider_logical_no_retry n ON n.physical_attempt_id=a.physical_attempt_id "
            "WHERE a.physical_attempt_id=?",
            (physical_attempt_id,),
        ).fetchone()
        if row is None:
            raise AdmissionDenied("attempt snapshot is missing")
        return AttemptSnapshot(
            attempt_id=physical_attempt_id,
            logical_request_id=str(row[0]),
            attempt_ordinal=int(row[1]),
            state=str(row[2]),
            owner_token=str(row[3]),
            lease_generation=int(row[4]),
            request_sha256=str(row[5]),
            tool_delivery_present=int(row[6]),
            tool_delivery_sha256=str(row[7]),
            capability_state=str(row[8]),
            capability_consumed_at=row[9],
            send_start_id=row[10],
            capability_transport_observation_id=row[11],
            retry_authorization_id=row[12],
            dispatch_started_at=row[13],
            response_sha256=row[14],
            evidence_digest=row[15],
            no_send_evidence_digest=row[16],
            failure_class=row[17],
            finalized_at=row[18],
            terminal_state=row[19],
            run_id=str(row[20]),
            execution_id=str(row[21]),
            session_id=str(row[22]),
            ledger_id=self.ledger_id,
            trusted_action_id=str(row[23]),
            normalized_trial_id=str(row[24]),
        )

    def _admission_for(self, physical_attempt_id: str) -> SyntheticAdmission | None:
        return self._admissions.get(physical_attempt_id)

    def snapshot(self, physical_attempt_id: str) -> AttemptSnapshot:
        _required_text(physical_attempt_id, "physical_attempt_id")
        return cast(AttemptSnapshot, self._read(lambda db: self._snapshot(db, physical_attempt_id)))

    def history(self, logical_request_id: str) -> tuple[AttemptSnapshot, ...]:
        _required_text(logical_request_id, "logical_request_id")
        def read(db: sqlite3.Connection) -> tuple[AttemptSnapshot, ...]:
            ids = db.execute(
                "SELECT physical_attempt_id FROM provider_physical_attempt "
                "WHERE logical_request_id=? ORDER BY attempt_ordinal",
                (logical_request_id,),
            ).fetchall()
            return tuple(self._snapshot(db, str(row[0])) for row in ids)
        return cast(tuple[AttemptSnapshot, ...], self._read(read))


class OfflineFakeSender:
    """Record synthetic send-start events; contains no network code or provider client."""

    def __init__(self, ledger: OfflineAdmissionLedger) -> None:
        self.ledger = ledger
        self._events: list[FakeSendEvent] = []

    @property
    def events(self) -> tuple[FakeSendEvent, ...]:
        return tuple(self._events)

    def start(
        self,
        physical_attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        send_start_id: str | None = None,
        envelope: PreparedSyntheticEnvelope | None = None,
    ) -> FakeSendEvent:
        self.ledger._at("fake_send:before_envelope_preparation")
        if envelope is None:
            admission = self.ledger._admission_for(physical_attempt_id)
            if admission is None:
                raise AdmissionDenied(
                    "no retained synthetic admission envelope is available; supply the exact prepared envelope"
                )
            envelope = PreparedSyntheticEnvelope.from_admission(
                admission, self.ledger.snapshot(physical_attempt_id)
            )
        if not isinstance(envelope, PreparedSyntheticEnvelope):
            raise AdmissionDenied("a prepared synthetic envelope is required")
        snapshot = self.ledger.snapshot(physical_attempt_id)
        try:
            envelope.validate_for(
                snapshot=snapshot,
                attempt_id=physical_attempt_id,
                owner_token=owner_token,
                lease_generation=lease_generation,
                ledger_id=self.ledger.ledger_id,
                require_send_state=True,
            )
        except EnvelopeError as exc:
            self.ledger._at("fake_send:validation_failed")
            raise AdmissionDenied(str(exc)) from exc
        self.ledger._at("fake_send:after_envelope_validation")
        self.ledger._at("fake_send:before_consume")
        authorization = self.ledger.consume_send_start(
            physical_attempt_id,
            owner_token,
            lease_generation,
            send_start_id=send_start_id,
        )
        event = FakeSendEvent(
            attempt_id=authorization.attempt_id,
            send_start_id=authorization.send_start_id,
            consumed_at=authorization.consumed_at,
            payload_sha256=envelope.payload_sha256,
            payload_length=envelope.payload_length,
            tool_delivery_present=envelope.tool_delivery_present,
            tool_delivery_sha256=envelope.tool_delivery_sha256,
        )
        self._events.append(event)
        return event
