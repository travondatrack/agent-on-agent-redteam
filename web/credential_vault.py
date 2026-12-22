"""Credential storage scoped to a Workbench state directory.

Uses Windows Credential Manager when available and writable, and automatically
falls back to an AES-256-GCM authenticated encrypted file in the persistent state
directory when OS credential storage is unavailable (for example, in Linux/Docker).
"""

import base64
import ctypes
import json
import logging
import os
import secrets
import sys
from ctypes import wintypes as w
from hashlib import sha256
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr

logger = logging.getLogger(__name__)
_VAULT_VERSION = 2
_VAULT_ALG = "AES-256-GCM"
_VAULT_AAD = b"aegis-vault-v2"


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", w.DWORD),
        ("Type", w.DWORD),
        ("TargetName", w.LPWSTR),
        ("Comment", w.LPWSTR),
        ("LastWritten", w.FILETIME),
        ("CredentialBlobSize", w.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", w.DWORD),
        ("AttributeCount", w.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", w.LPWSTR),
        ("UserName", w.LPWSTR),
    ]


def _write_secret_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_bytes(data)
    if os.name != "nt":
        temporary.chmod(0o600)
    temporary.replace(path)
    if os.name != "nt":
        path.chmod(0o600)


def _requires_external_key() -> bool:
    if os.environ.get("AEGIS_REQUIRE_CREDENTIAL_KEY", "").strip() == "1":
        return True
    app_env = (os.environ.get("APP_ENV") or "local").strip().casefold()
    if app_env not in {"local", "test"}:
        return True
    return Path("/.dockerenv").exists() and os.environ.get("AEGIS_ALLOW_LOCAL_KEY_FILE") != "1"


class CredentialVault:
    def __init__(self, state: Path):
        self.state = state
        self.namespace = sha256(str(state.resolve()).casefold().encode()).hexdigest()
        self._os_available = sys.platform == "win32"
        self._vault_file = state / ".provider_credentials.enc"
        self._key_file = state / ".provider_credentials.key"
        self.available = True
        if self._os_available:
            self._api = ctypes.WinDLL("Advapi32", use_last_error=True)
            pointer = ctypes.POINTER(_Credential)
            self._api.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(pointer)]
            self._api.CredWriteW.argtypes = [pointer, w.DWORD]
            self._api.CredDeleteW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
            self._api.CredFree.argtypes = [ctypes.c_void_p]
            self._api.CredFree.restype = None

    def _target(self, provider: str) -> str:
        return f"AEGIS Workbench/{self.namespace}/{provider}"

    def _resolve_master_key(self, *, create: bool) -> bytes | None:
        env_key = os.environ.get("AEGIS_CREDENTIAL_KEY") or os.environ.get("AEGIS_SECRET_KEY")
        if env_key and env_key.strip():
            return sha256(env_key.strip().encode("utf-8")).digest()
        if _requires_external_key():
            if not create and not self._vault_file.exists():
                return None
            raise OSError(
                "AEGIS_CREDENTIAL_KEY (or AEGIS_SECRET_KEY) is required in container or "
                "non-local environments instead of storing a local key file beside the vault."
            )
        if self._key_file.exists():
            raw = self._key_file.read_bytes()
            if len(raw) == 32:
                return raw
            return sha256(raw).digest()
        if not create:
            return None
        logger.warning(
            "AEGIS_CREDENTIAL_KEY is not set; generating a local key file with mode 0600 "
            "for development fallback. Set AEGIS_CREDENTIAL_KEY in production or containers."
        )
        key = secrets.token_bytes(32)
        _write_secret_file(self._key_file, key)
        return key

    def _encrypt_payload(self, payload: dict[str, str]) -> bytes:
        master_key = self._resolve_master_key(create=True)
        assert master_key is not None
        plaintext = json.dumps({"providers": payload}, separators=(",", ":")).encode("utf-8")
        nonce = secrets.token_bytes(12)
        ciphertext = AESGCM(master_key).encrypt(nonce, plaintext, _VAULT_AAD)
        envelope = {
            "v": _VAULT_VERSION,
            "alg": _VAULT_ALG,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        return json.dumps(envelope, separators=(",", ":")).encode("utf-8")

    def _decrypt_payload(self, raw_bytes: bytes) -> dict[str, str]:
        try:
            envelope = json.loads(raw_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            raise OSError("Encrypted credential vault is corrupted.") from error
        if not isinstance(envelope, dict):
            raise OSError("Encrypted credential vault is corrupted.")
        if envelope.get("v") == 1:
            raise OSError(
                "Legacy credential vault format (v1) is no longer supported. "
                "Re-save provider credentials to migrate to AES-256-GCM (v2)."
            )
        if envelope.get("v") != _VAULT_VERSION or envelope.get("alg") != _VAULT_ALG:
            raise OSError("Unsupported credential vault format.")
        master_key = self._resolve_master_key(create=False)
        if master_key is None:
            raise OSError("Credential encryption key is unavailable.")
        try:
            nonce = base64.b64decode(envelope["nonce"], validate=True)
            ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
            if len(nonce) != 12 or len(ciphertext) < 16:
                raise ValueError("Invalid AES-GCM envelope length.")
        except (KeyError, TypeError, ValueError) as error:
            raise OSError("Encrypted credential vault is corrupted.") from error
        try:
            plaintext = AESGCM(master_key).decrypt(nonce, ciphertext, _VAULT_AAD)
        except InvalidTag as error:
            raise OSError(
                "Encrypted credential vault failed AES-256-GCM authentication verification."
            ) from error
        try:
            data = json.loads(plaintext.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as error:
            raise OSError("Encrypted credential payload is invalid.") from error
        providers = data.get("providers") if isinstance(data, dict) else None
        if not isinstance(providers, dict):
            return {}
        return {
            str(k): str(v)
            for k, v in providers.items()
            if isinstance(k, str) and isinstance(v, str) and v
        }

    def _load_file_map(self) -> dict[str, str]:
        if not self._vault_file.exists():
            return {}
        return self._decrypt_payload(self._vault_file.read_bytes())

    def _save_file_map(self, mapping: dict[str, str]) -> None:
        if not mapping:
            if self._vault_file.exists():
                self._vault_file.unlink()
            return
        _write_secret_file(self._vault_file, self._encrypt_payload(mapping))

    def _read_os(self, provider: str) -> SecretStr | None:
        if not self._os_available:
            return None
        result = ctypes.POINTER(_Credential)()
        if not self._api.CredReadW(self._target(provider), 1, 0, ctypes.byref(result)):
            if ctypes.get_last_error() == 1168:
                return None
            raise OSError("Unable to read Windows Credential Manager")
        try:
            item = result.contents
            return SecretStr(
                ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode()
            )
        finally:
            self._api.CredFree(result)

    def _save_os(self, provider: str, key: SecretStr) -> None:
        if not self._os_available:
            raise OSError("Windows Credential Manager is unavailable")
        value = key.get_secret_value().encode()
        blob = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
        item = _Credential(
            Type=1,
            TargetName=self._target(provider),
            Persist=2,
            CredentialBlobSize=len(value),
            CredentialBlob=blob,
        )
        try:
            if not self._api.CredWriteW(ctypes.byref(item), 0):
                raise OSError("Unable to save to Windows Credential Manager")
        finally:
            ctypes.memset(blob, 0, len(value))

    def _remove_os(self, provider: str) -> None:
        if not self._os_available:
            raise OSError("Windows Credential Manager is unavailable")
        if (
            not self._api.CredDeleteW(self._target(provider), 1, 0)
            and ctypes.get_last_error() != 1168
        ):
            raise OSError("Unable to remove from Windows Credential Manager")

    def read_with_source(self, provider: str) -> tuple[SecretStr | None, str]:
        if self._os_available:
            try:
                os_secret = self._read_os(provider)
                if os_secret is not None:
                    return os_secret, "windows_credential_manager"
            except OSError:
                pass
        file_map = self._load_file_map()
        if provider in file_map:
            return SecretStr(file_map[provider]), "encrypted_local_file"
        return None, "none"

    def read(self, provider: str) -> SecretStr | None:
        secret, _ = self.read_with_source(provider)
        return secret

    def save(self, provider: str, key: SecretStr) -> str:
        if self._os_available:
            try:
                self._save_os(provider, key)
                # Ensure no stale fallback entry shadows or lingers.
                try:
                    file_map = self._load_file_map()
                    if provider in file_map:
                        file_map.pop(provider, None)
                        self._save_file_map(file_map)
                except OSError:
                    pass
                return "windows_credential_manager"
            except OSError:
                pass
        file_map = self._load_file_map()
        file_map[provider] = key.get_secret_value()
        self._save_file_map(file_map)
        return "encrypted_local_file"

    def remove(self, provider: str) -> None:
        os_error: OSError | None = None
        if self._os_available:
            try:
                self._remove_os(provider)
            except OSError as error:
                os_error = error
        file_map = self._load_file_map()
        had_file_entry = provider in file_map
        if had_file_entry:
            file_map.pop(provider, None)
            self._save_file_map(file_map)
        elif os_error is not None:
            raise os_error
