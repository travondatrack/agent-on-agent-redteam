"""Process-isolated offline broker for the synthetic pre-dispatch admission ledger.

The broker owns the only OfflineAdmissionLedger and every privileged authority. A
separate client endpoint exposes only nonprivileged admission/CAS/capability/read
operations. Privileged recovery, no-send proof, retry authorization and observation
commands are available only on the separately held controller endpoint.

IPC is local multiprocessing pipes carrying bounded JSON primitives. No network,
provider SDK, credential, authority activation or real inference is present.
"""

from __future__ import annotations

import importlib
import json
import os
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, replace
from multiprocessing import get_context
from multiprocessing.connection import Connection, wait
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any

from app.targets.predispatch_admission import (
    BROKER_OWNERSHIP_SCHEMA,
    AdmissionOwnershipError,
    AttemptSnapshot,
    OfflineAdmissionLedger,
    OfflineFakeSender,
    SyntheticAdmission,
    SyntheticRecoveryAuthority,
    SyntheticTransportObserverAuthority,
    SyntheticTrustedAction,
    _inspect_database_file,
    broker_ownership_marker,
    process_creation_token,
    read_broker_ownership,
)
from app.targets.predispatch_envelope import (
    EnvelopeError,
    PreparedSyntheticEnvelope,
    preflight_synthetic_candidate,
)

MAX_IPC_BYTES = 1_000_000
CLIENT_COMMANDS = frozenset(
    {
        "admit",
        "dispatch",
        "consume",
        "fake_send",
        "snapshot",
        "history",
        "ping",
    }
)
CONTROLLER_COMMANDS = frozenset(
    {
        "recover_claimed",
        "recover_dispatching",
        "finalize_failed",
        "finalize_unknown",
        "finalize_completed",
        "finalize_evidence_incomplete",
        "authorize_retry",
        "admit_retry",
        "observe",
        "snapshot",
        "history",
        "shutdown",
        "ping",
    }
)


class BrokerError(RuntimeError):
    """Broker rejected or could not complete a request."""


class BrokerProtocolError(BrokerError):
    """The client sent a malformed or unsupported request."""


def _send(connection: Any, value: dict[str, Any]) -> None:
    payload = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(payload) > MAX_IPC_BYTES:
        raise BrokerProtocolError("IPC response exceeds the bounded message size")
    connection.send_bytes(payload)


def _receive(connection: Any, timeout: float | None = None) -> dict[str, Any]:
    if timeout is not None and not connection.poll(timeout):
        raise BrokerError("broker response timed out")
    try:
        payload = connection.recv_bytes(MAX_IPC_BYTES)
    except (EOFError, OSError) as exc:
        raise BrokerError("broker channel is closed") from exc
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeError) as exc:
        raise BrokerProtocolError("IPC message is not valid JSON") from exc
    if not isinstance(value, dict):
        raise BrokerProtocolError("IPC message must be a JSON object")
    return value


def _error(exc: BaseException) -> dict[str, Any]:
    return {"ok": False, "error": type(exc).__name__, "message": str(exc)[:200]}


def _action_from_payload(value: Any) -> SyntheticTrustedAction:
    if not isinstance(value, dict):
        raise BrokerProtocolError("action payload must be an object")
    return SyntheticTrustedAction(
        trusted_action_id=str(value.get("trusted_action_id", "")),
        run_id=str(value.get("run_id", "")),
        execution_id=str(value.get("execution_id", "")),
        normalized_trial_id=str(value.get("normalized_trial_id", "")),
        session_id=str(value.get("session_id", "")),
        turn=int(value.get("turn", 0)),
        component=str(value.get("component", "")),
        logical_sequence=int(value.get("logical_sequence", 0)),
        action_payload=bytes.fromhex(str(value.get("action_payload_hex", ""))),
    )


def _admission_from_payload(value: Any) -> SyntheticAdmission:
    if not isinstance(value, dict):
        raise BrokerProtocolError("admission payload must be an object")
    tool = value.get("tool_delivery")
    if tool is not None and not isinstance(tool, dict):
        raise BrokerProtocolError("tool_delivery must be an object or null")
    return SyntheticAdmission(
        action=_action_from_payload(value.get("action")),
        route_id=str(value.get("route_id", "")),
        provider=str(value.get("provider", "")),
        requested_model=str(value.get("requested_model", "")),
        request_bytes=bytes.fromhex(str(value.get("request_bytes_hex", ""))),
        tool_delivery=tool,
        policy_id=str(value.get("policy_id", "")),
        budget_binding=str(value.get("budget_binding", "")),
    )


def _snapshot(value: AttemptSnapshot) -> dict[str, Any]:
    return asdict(value)


def _handle_client(
    ledger: OfflineAdmissionLedger,
    fake: OfflineFakeSender,
    message: dict[str, Any],
    checkpoint: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    result: Any
    command = message.get("cmd")
    if command not in CLIENT_COMMANDS:
        raise BrokerProtocolError("command is not available on the nonprivileged client channel")
    if checkpoint is not None:
        checkpoint(f"client:{command}:received")
    if command == "ping":
        return {"ok": True, "value": "pong"}
    if command == "admit":
        admission = _admission_from_payload(message.get("admission"))
        try:
            payload = preflight_synthetic_candidate(
                admission.request_bytes, admission.tool_delivery
            )
        except EnvelopeError as exc:
            raise BrokerProtocolError(str(exc)) from exc
        if payload is not admission.request_bytes:
            admission = replace(admission, request_bytes=payload)
        if checkpoint is not None:
            checkpoint("admit:after_preflight")
        result = ledger.admit(admission, _broker_tool_canonicalization=True)
        return {"ok": True, "value": asdict(result)}
    if command == "dispatch":
        result = ledger.dispatch(
            str(message.get("attempt_id", "")),
            str(message.get("owner_token", "")),
            int(message.get("lease_generation", -1)),
        )
        return {"ok": True, "value": asdict(result)}
    if command == "consume":
        result = ledger.consume_send_start(
            str(message.get("attempt_id", "")),
            str(message.get("owner_token", "")),
            int(message.get("lease_generation", -1)),
            send_start_id=message.get("send_start_id"),
        )
        return {"ok": True, "value": asdict(result)}
    if command == "fake_send":
        envelope_value = message.get("envelope")
        try:
            envelope = (
                None
                if envelope_value is None
                else PreparedSyntheticEnvelope.from_payload(envelope_value)
            )
        except EnvelopeError as exc:
            raise BrokerProtocolError(str(exc)) from exc
        result = fake.start(
            str(message.get("attempt_id", "")),
            str(message.get("owner_token", "")),
            int(message.get("lease_generation", -1)),
            send_start_id=message.get("send_start_id"),
            envelope=envelope,
        )
        if checkpoint is not None:
            checkpoint("fake_send:after_event")
        return {"ok": True, "value": asdict(result)}
    if command == "snapshot":
        return {"ok": True, "value": _snapshot(ledger.snapshot(str(message.get("attempt_id", ""))))}
    if command == "history":
        return {
            "ok": True,
            "value": [
                _snapshot(item)
                for item in ledger.history(str(message.get("logical_request_id", "")))
            ],
        }
    raise BrokerProtocolError("unreachable client command")


def _handle_controller(
    ledger: OfflineAdmissionLedger,
    recovery: SyntheticRecoveryAuthority,
    observer: SyntheticTransportObserverAuthority,
    message: dict[str, Any],
    checkpoint: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    result: Any
    command = message.get("cmd")
    if command not in CONTROLLER_COMMANDS:
        raise BrokerProtocolError("command is not available on the controller channel")
    if checkpoint is not None:
        checkpoint(f"controller:{command}:received")
    if command == "ping":
        return {"ok": True, "value": "pong"}
    if command == "shutdown":
        return {"ok": True, "value": "shutdown"}
    if command == "recover_claimed":
        return {
            "ok": True,
            "value": _snapshot(
                ledger.recover_claimed_before_send(
                    str(message.get("attempt_id", "")),
                    str(message.get("owner_token", "")),
                    int(message.get("lease_generation", -1)),
                    authority=recovery,
                )
            ),
        }
    if command == "recover_dispatching":
        return {
            "ok": True,
            "value": _snapshot(
                ledger.recover_dispatching_unknown(
                    str(message.get("attempt_id", "")),
                    str(message.get("owner_token", "")),
                    int(message.get("lease_generation", -1)),
                    authority=recovery,
                )
            ),
        }
    if command == "finalize_completed":
        result = ledger.finalize_completed(
            str(message.get("attempt_id", "")),
            str(message.get("owner_token", "")),
            int(message.get("lease_generation", -1)),
            response_bytes=bytes.fromhex(str(message.get("response_bytes_hex", ""))),
            evidence_bytes=bytes.fromhex(str(message.get("evidence_bytes_hex", ""))),
            transport_observation_id=str(message.get("transport_observation_id", "")),
        )
        return {"ok": True, "value": asdict(result)}
    if command == "finalize_evidence_incomplete":
        result = ledger.finalize_evidence_incomplete(
            str(message.get("attempt_id", "")),
            str(message.get("owner_token", "")),
            int(message.get("lease_generation", -1)),
            response_bytes=(
                bytes.fromhex(str(message["response_bytes_hex"]))
                if message.get("response_bytes_hex") is not None
                else None
            ),
            evidence_bytes=(
                bytes.fromhex(str(message["evidence_bytes_hex"]))
                if message.get("evidence_bytes_hex") is not None
                else None
            ),
            transport_observation_id=message.get("transport_observation_id"),
        )
        return {"ok": True, "value": asdict(result)}
    if command == "finalize_failed":
        snapshot = ledger.snapshot(str(message.get("attempt_id", "")))
        proof = recovery.issue_no_send_proof(
            run_id=snapshot.run_id,
            execution_id=snapshot.execution_id,
            session_id=snapshot.session_id,
            attempt_id=snapshot.attempt_id,
            logical_request_id=snapshot.logical_request_id,
            owner_token=str(message.get("owner_token", "")),
            lease_generation=int(message.get("lease_generation", -1)),
            issued_at=ledger._now(),
        )
        result = ledger.finalize_failed_before_send(
            str(message.get("attempt_id", "")),
            str(message.get("owner_token", "")),
            int(message.get("lease_generation", -1)),
            authority=recovery,
            proof=proof,
        )
        return {"ok": True, "value": asdict(result)}
    if command == "finalize_unknown":
        result = ledger.finalize_unknown(
            str(message.get("attempt_id", "")),
            str(message.get("owner_token", "")),
            int(message.get("lease_generation", -1)),
            response_bytes=(
                bytes.fromhex(str(message["response_bytes_hex"]))
                if message.get("response_bytes_hex") is not None
                else None
            ),
            evidence_bytes=(
                bytes.fromhex(str(message["evidence_bytes_hex"]))
                if message.get("evidence_bytes_hex") is not None
                else None
            ),
            transport_observation_id=message.get("transport_observation_id"),
        )
        return {"ok": True, "value": asdict(result)}
    if command == "authorize_retry":
        snapshot = ledger.snapshot(str(message.get("attempt_id", "")))
        if snapshot.finalized_at is None:
            raise BrokerError("failed attempt has no finalization")
        proof = recovery.issue_no_send_proof(
            run_id=snapshot.run_id,
            execution_id=snapshot.execution_id,
            session_id=snapshot.session_id,
            attempt_id=snapshot.attempt_id,
            logical_request_id=snapshot.logical_request_id,
            owner_token=snapshot.owner_token,
            lease_generation=snapshot.lease_generation,
            issued_at=snapshot.finalized_at,
        )
        result = ledger.authorize_retry(
            str(message.get("attempt_id", "")), authority=recovery, proof=proof
        )
        return {"ok": True, "value": asdict(result)}
    if command == "admit_retry":
        result = ledger.admit_retry(str(message.get("retry_authorization_id", "")))
        return {"ok": True, "value": asdict(result)}
    if command == "observe":
        snapshot = ledger.snapshot(str(message.get("attempt_id", "")))
        if snapshot.send_start_id is None:
            raise BrokerError("observation requires a consumed capability")
        observation = observer.issue_observation(
            observation_id=str(message.get("observation_id", "")),
            run_id=snapshot.run_id,
            execution_id=snapshot.execution_id,
            attempt_id=snapshot.attempt_id,
            logical_request_id=snapshot.logical_request_id,
            session_id=snapshot.session_id,
            owner_token=snapshot.owner_token,
            lease_generation=snapshot.lease_generation,
            send_start_id=snapshot.send_start_id,
        )
        ledger.record_transport_observation(observation, authority=observer)
        return {"ok": True, "value": _snapshot(snapshot)}
    if command == "snapshot":
        return {"ok": True, "value": _snapshot(ledger.snapshot(str(message.get("attempt_id", ""))))}
    if command == "history":
        return {
            "ok": True,
            "value": [
                _snapshot(item)
                for item in ledger.history(str(message.get("logical_request_id", "")))
            ],
        }
    raise BrokerProtocolError("unreachable controller command")


def _checkpoint_sender(connection: Any, labels: Any = None) -> Callable[[str], None]:
    selected = None if labels is None else frozenset(str(item) for item in labels)

    def checkpoint(name: str) -> None:
        if selected is not None and name not in selected:
            return
        _send(connection, {"checkpoint": name})
        response = _receive(connection, timeout=60)
        if response.get("continue") is not True:
            raise BrokerError("test checkpoint was not continued")

    return checkpoint


def _broker_main(
    path: str,
    startup_connection: Connection,
    client_connection: Connection,
    controller_connection: Connection,
    checkpoint_connection: Connection | None = None,
    checkpoint_labels: Any = None,
) -> None:
    checkpoint = (
        None
        if checkpoint_connection is None
        else _checkpoint_sender(checkpoint_connection, checkpoint_labels)
    )
    try:
        message = _receive(startup_connection, timeout=30)
        if message.get("start") != "go":
            raise BrokerError("broker startup handshake was not authorized")
        # The ownership marker carries this OS process PID and creation token;
        # no importable setter or readable owner token is used.
        ledger = OfflineAdmissionLedger(path, _checkpoint=checkpoint)
        _send(startup_connection, {"ok": True, "value": "ready"})
    except BaseException as exc:
        with suppress(BaseException):
            _send(startup_connection, _error(exc))
        with suppress(BaseException):
            startup_connection.close()
        with suppress(BaseException):
            client_connection.close()
        with suppress(BaseException):
            controller_connection.close()
        if checkpoint_connection is not None:
            with suppress(BaseException):
                checkpoint_connection.close()
        return
    startup_connection.close()
    recovery = SyntheticRecoveryAuthority(ledger._recovery_token, ledger.ledger_id)
    observer = SyntheticTransportObserverAuthority(ledger._observation_token, ledger.ledger_id)
    fake = OfflineFakeSender(ledger)
    open_channels: list[Any] = [client_connection, controller_connection]
    try:
        while open_channels:
            ready: list[Any] = list(wait(open_channels, timeout=0.25))
            for connection in ready:
                if connection is client_connection:
                    try:
                        message = _receive(connection)
                        response = _handle_client(ledger, fake, message, checkpoint)
                    except BaseException as exc:
                        response = _error(exc)
                    try:
                        _send(connection, response)
                    except BaseException:
                        open_channels.remove(connection)
                        connection.close()
                else:
                    try:
                        message = _receive(connection)
                        response = _handle_controller(
                            ledger, recovery, observer, message, checkpoint
                        )
                    except BaseException as exc:
                        response = _error(exc)
                    try:
                        _send(connection, response)
                    except BaseException:
                        open_channels.remove(connection)
                        connection.close()
                    if response.get("ok") is True and response.get("value") == "shutdown":
                        return
    finally:
        for connection in open_channels:
            connection.close()
        if checkpoint_connection is not None:
            with suppress(BaseException):
                checkpoint_connection.close()


class BrokerClient:
    """Restricted client endpoint. It has no ledger, authority or controller handle."""

    def __init__(self, connection: Any, *, timeout: float = 10.0) -> None:
        self._connection = connection
        self._timeout = timeout

    def _request(self, command: str, **arguments: Any) -> dict[str, Any]:
        if command not in CLIENT_COMMANDS:
            raise BrokerProtocolError("command is not available on the client channel")
        _send(self._connection, {"cmd": command, **arguments})
        response = _receive(self._connection, self._timeout)
        if response.get("ok") is not True:
            raise BrokerError(str(response.get("message", response.get("error", "broker error"))))
        value = response.get("value")
        if not isinstance(value, dict | list | str | int | float | bool | None):
            raise BrokerProtocolError("broker returned an invalid value")
        return value if isinstance(value, dict) else {"value": value}

    def admit(self, admission: dict[str, Any]) -> dict[str, Any]:
        return self._request("admit", admission=admission)

    def dispatch(self, attempt_id: str, owner_token: str, lease_generation: int) -> dict[str, Any]:
        return self._request(
            "dispatch",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
        )

    def consume(
        self,
        attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        send_start_id: str | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "consume",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
            send_start_id=send_start_id,
        )

    def fake_send(
        self,
        attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        send_start_id: str | None = None,
        envelope: PreparedSyntheticEnvelope | None = None,
    ) -> dict[str, Any]:
        return self._request(
            "fake_send",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
            send_start_id=send_start_id,
            envelope=None if envelope is None else envelope.to_payload(),
        )

    def snapshot(self, attempt_id: str) -> dict[str, Any]:
        return self._request("snapshot", attempt_id=attempt_id)

    def history(self, logical_request_id: str) -> list[dict[str, Any]]:
        result = self._request("history", logical_request_id=logical_request_id)
        value = result.get("value", [])
        if not isinstance(value, list):
            raise BrokerProtocolError("history response is invalid")
        return value

    def close(self) -> None:
        self._connection.close()


class BrokerController:
    """Trusted controller endpoint held only by the provisioning process."""

    def __init__(self, connection: Any, *, timeout: float = 10.0) -> None:
        self._connection = connection
        self._timeout = timeout

    def _request(self, command: str, **arguments: Any) -> dict[str, Any]:
        if command not in CONTROLLER_COMMANDS:
            raise BrokerProtocolError("unknown controller command")
        _send(self._connection, {"cmd": command, **arguments})
        response = _receive(self._connection, self._timeout)
        if response.get("ok") is not True:
            raise BrokerError(str(response.get("message", response.get("error", "broker error"))))
        value = response.get("value")
        if not isinstance(value, dict | list | str | int | float | bool | None):
            raise BrokerProtocolError("broker returned an invalid value")
        return value if isinstance(value, dict) else {"value": value}

    def recover_claimed(
        self, attempt_id: str, owner_token: str, lease_generation: int
    ) -> dict[str, Any]:
        return self._request(
            "recover_claimed",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
        )

    def recover_dispatching(
        self, attempt_id: str, owner_token: str, lease_generation: int
    ) -> dict[str, Any]:
        return self._request(
            "recover_dispatching",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
        )

    def finalize_failed(
        self, attempt_id: str, owner_token: str, lease_generation: int
    ) -> dict[str, Any]:
        return self._request(
            "finalize_failed",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
        )

    def authorize_retry(self, attempt_id: str) -> dict[str, Any]:
        return self._request("authorize_retry", attempt_id=attempt_id)

    def admit_retry(self, retry_authorization_id: str) -> dict[str, Any]:
        return self._request("admit_retry", retry_authorization_id=retry_authorization_id)

    def observe(self, attempt_id: str, observation_id: str) -> dict[str, Any]:
        return self._request(
            "observe", attempt_id=attempt_id, observation_id=observation_id
        )

    def finalize_unknown(
        self,
        attempt_id: str,
        owner_token: str,
        lease_generation: int,
        **arguments: Any,
    ) -> dict[str, Any]:
        values = dict(arguments)
        if "response_bytes" in values:
            values["response_bytes_hex"] = bytes(values.pop("response_bytes")).hex()
        if "evidence_bytes" in values:
            values["evidence_bytes_hex"] = bytes(values.pop("evidence_bytes")).hex()
        return self._request(
            "finalize_unknown",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
            **values,
        )

    def finalize_completed(
        self,
        attempt_id: str,
        owner_token: str,
        lease_generation: int,
        *,
        response_bytes: bytes,
        evidence_bytes: bytes,
        transport_observation_id: str,
    ) -> dict[str, Any]:
        return self._request(
            "finalize_completed",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
            response_bytes_hex=response_bytes.hex(),
            evidence_bytes_hex=evidence_bytes.hex(),
            transport_observation_id=transport_observation_id,
        )

    def finalize_evidence_incomplete(
        self,
        attempt_id: str,
        owner_token: str,
        lease_generation: int,
        **arguments: Any,
    ) -> dict[str, Any]:
        values = dict(arguments)
        if "response_bytes" in values:
            values["response_bytes_hex"] = bytes(values.pop("response_bytes")).hex()
        if "evidence_bytes" in values:
            values["evidence_bytes_hex"] = bytes(values.pop("evidence_bytes")).hex()
        return self._request(
            "finalize_evidence_incomplete",
            attempt_id=attempt_id,
            owner_token=owner_token,
            lease_generation=lease_generation,
            **values,
        )

    def snapshot(self, attempt_id: str) -> dict[str, Any]:
        return self._request("snapshot", attempt_id=attempt_id)

    def history(self, logical_request_id: str) -> list[dict[str, Any]]:
        result = self._request("history", logical_request_id=logical_request_id)
        value = result.get("value", [])
        if not isinstance(value, list):
            raise BrokerProtocolError("history response is invalid")
        return value

    def shutdown(self) -> None:
        with suppress(BrokerError):
            self._request("shutdown")

    def close(self) -> None:
        self._connection.close()


def _key_path(database: Path) -> Path:
    return database.with_name(database.name + ".broker-key")


def _read_bootstrap_key(path: Path) -> str:
    if not path.is_file() or path.is_symlink():
        raise BrokerError("existing broker requires an explicit durable bootstrap key")
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise BrokerError("broker bootstrap key is unreadable") from exc
    if len(value) < 32:
        raise BrokerError("broker bootstrap key is incomplete")
    return value


def _create_bootstrap_key(path: Path) -> str:
    value = secrets.token_hex(32)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise BrokerError("a broker bootstrap key already exists for this path") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with suppress(OSError):
            path.unlink()
        raise
    return value


def _write_ownership_marker(database: Path, broker_pid: int, creation: str) -> None:
    marker = broker_ownership_marker(database)
    payload = json.dumps(
        {
            "schema": BROKER_OWNERSHIP_SCHEMA,
            "database_path": str(database.resolve()),
            "broker_pid": broker_pid,
            "broker_pid_create_time": creation,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    temporary = marker.with_name(marker.name + f".tmp-{os.getpid()}-{secrets.token_hex(4)}")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise BrokerError("broker ownership marker temporary file already exists") from exc
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, marker)
    except BaseException:
        with suppress(OSError):
            temporary.unlink()
        raise


def _has_admission_table(database: Path) -> bool:
    if not database.exists() or database.stat().st_size == 0:
        return False
    try:
        probe = sqlite3.connect(database)
        try:
            return bool(
                probe.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='provider_physical_attempt'"
                ).fetchone()
            )
        finally:
            probe.close()
    except sqlite3.Error:
        return True


def _acquire_ownership_lock(database: Path) -> Any:
    lock_path = database.with_name(database.name + ".broker-lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+b")
    except OSError as exc:
        raise BrokerError("broker ownership lock cannot be opened") from exc
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            locker: Any = importlib.import_module("msvcrt")
            locker.locking(handle.fileno(), locker.LK_NBLCK, 1)
        else:
            locker = importlib.import_module("fcntl")
            locker.flock(handle.fileno(), locker.LOCK_EX | locker.LOCK_NB)
        return handle
    except (OSError, ImportError) as exc:
        handle.close()
        raise BrokerError("broker database is already owned by an active broker") from exc


def _provision_ownership(database: Path, bootstrap_key: str | None) -> str:
    try:
        _inspect_database_file(database)
    except AdmissionOwnershipError as exc:
        raise BrokerError(str(exc)) from exc
    try:
        ownership = read_broker_ownership(database)
    except AdmissionOwnershipError as exc:
        raise BrokerError(str(exc)) from exc
    key_path = _key_path(database)
    if ownership is not None:
        stored_key = _read_bootstrap_key(key_path)
        if not bootstrap_key or not secrets.compare_digest(stored_key, bootstrap_key):
            raise BrokerError("existing broker requires the matching bootstrap key")
        return stored_key
    if _has_admission_table(database):
        raise BrokerError("existing unowned database cannot be claimed by a broker")
    if key_path.exists() or broker_ownership_marker(database).exists():
        raise BrokerError("stale broker ownership sidecar cannot be reused")
    stored_key = _create_bootstrap_key(key_path)
    try:
        # Provisional marker: no process authority until the spawned child is
        # recorded with its OS creation time.
        _write_ownership_marker(database, 0, "provisional")
    except BaseException:
        with suppress(OSError):
            key_path.unlink()
        raise
    return stored_key


class BrokerProcess:
    """Own a broker process, its restricted client endpoint and controller endpoint."""

    def __init__(
        self,
        path: str | Path,
        *,
        bootstrap_key: str | None = None,
        _checkpoint_connection: Any = None,
        _checkpoint_labels: Any = None,
    ) -> None:
        database = Path(path).resolve()
        self._closed = False
        self._lock_handle = _acquire_ownership_lock(database)
        try:
            stored_key = _provision_ownership(database, bootstrap_key)
            self._bootstrap_key = stored_key
        except BaseException:
            self._lock_handle.close()
            raise
        context = get_context("spawn")
        startup_parent, startup_child = context.Pipe(duplex=True)
        client_parent, client_child = context.Pipe(duplex=True)
        controller_parent, controller_child = context.Pipe(duplex=True)
        checkpoint_child = _checkpoint_connection
        channels: tuple[Any, ...] = (
            startup_parent,
            startup_child,
            client_parent,
            client_child,
            controller_parent,
            controller_child,
        )
        if checkpoint_child is not None:
            channels = (*channels, checkpoint_child)
        self._process: BaseProcess = context.Process(
            target=_broker_main,
            args=(
                str(database),
                startup_child,
                client_child,
                controller_child,
                checkpoint_child,
                _checkpoint_labels,
            ),
        )
        self._process.daemon = True
        try:
            self._process.start()
            startup_child.close()
            client_child.close()
            controller_child.close()
            if checkpoint_child is not None:
                checkpoint_child.close()
            child_pid = self._process.pid
            if child_pid is None:
                raise BrokerError("broker child OS process identity is unavailable")
            creation = process_creation_token(child_pid)
            if creation is None:
                raise BrokerError("broker child OS process creation identity is unavailable")
            _write_ownership_marker(database, child_pid, creation)
            _send(startup_parent, {"start": "go"})
            response = _receive(startup_parent, timeout=30)
            if response.get("ok") is not True or response.get("value") != "ready":
                raise BrokerError(
                    str(response.get("message", response.get("error", "broker startup failed")))
                )
            startup_parent.close()
            self.client = BrokerClient(client_parent)
            self.controller = BrokerController(controller_parent)
            self._controller_connection = controller_parent
        except BaseException:
            if self._process.is_alive():
                self._process.terminate()
                self._process.join(timeout=5)
            for connection in channels:
                with suppress(BaseException):
                    connection.close()
            self._lock_handle.close()
            raise

    @property
    def process(self) -> BaseProcess:
        return self._process

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._process.is_alive():
            with suppress(BaseException):
                self.controller.shutdown()
            self._process.join(timeout=5)
        if self._process.is_alive():
            self._process.terminate()
            self._process.join(timeout=5)
        self.client.close()
        self.controller.close()
        self._lock_handle.close()
