"""Credential storage scoped to a Workbench state directory.

Uses Windows Credential Manager when available and writable, and automatically
falls back to an authenticated encrypted file in the persistent state directory
when OS credential storage is unavailable (for example, in Linux/Docker).
"""

import base64
import ctypes
import hmac
import json
import os
import secrets
import sys
from ctypes import wintypes as w
from hashlib import sha256
from pathlib import Path

from pydantic import SecretStr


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


def _derive_stream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    chunks: list[bytes] = []
    produced = 0
    counter = 0
    while produced < length:
        block = sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        chunks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(chunks)[:length]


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
        if self._key_file.exists():
            raw = self._key_file.read_bytes()
            if len(raw) == 32:
                return raw
            return sha256(raw).digest()
        if not create:
            return None
        key = secrets.token_bytes(32)
        _write_secret_file(self._key_file, key)
        return key

    def _encrypt_payload(self, payload: dict[str, str]) -> bytes:
        master_key = self._resolve_master_key(create=True)
        assert master_key is not None
        enc_key = sha256(b"aegis-vault-enc:" + master_key).digest()
        mac_key = sha256(b"aegis-vault-mac:" + master_key).digest()
        plaintext = json.dumps({"providers": payload}, separators=(",", ":")).encode("utf-8")
        nonce = secrets.token_bytes(16)
        stream = _derive_stream(enc_key, nonce, len(plaintext))
        ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream, strict=True))
        mac = hmac.new(mac_key, b"v1" + nonce + ciphertext, sha256).digest()
        envelope = {
            "v": 1,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
            "mac": base64.b64encode(mac).decode("ascii"),
        }
        return json.dumps(envelope, separators=(",", ":")).encode("utf-8")

    def _decrypt_payload(self, raw_bytes: bytes) -> dict[str, str]:
        master_key = self._resolve_master_key(create=False)
        if master_key is None:
            raise OSError("Credential encryption key is unavailable.")
        try:
            envelope = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(envelope, dict) or envelope.get("v") != 1:
                raise ValueError("Unsupported vault format.")
            nonce = base64.b64decode(envelope["nonce"])
            ciphertext = base64.b64decode(envelope["ciphertext"])
            mac = base64.b64decode(envelope["mac"])
        except (KeyError, TypeError, ValueError, UnicodeDecodeError) as error:
            raise OSError("Encrypted credential vault is corrupted.") from error
        enc_key = sha256(b"aegis-vault-enc:" + master_key).digest()
        mac_key = sha256(b"aegis-vault-mac:" + master_key).digest()
        expected_mac = hmac.new(mac_key, b"v1" + nonce + ciphertext, sha256).digest()
        if not hmac.compare_digest(mac, expected_mac):
            raise OSError("Encrypted credential vault failed integrity verification.")
        stream = _derive_stream(enc_key, nonce, len(ciphertext))
        plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream, strict=True))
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
