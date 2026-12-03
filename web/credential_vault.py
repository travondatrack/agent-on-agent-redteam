"""Windows Credential Manager storage scoped to a Workbench state directory."""

import ctypes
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


class CredentialVault:
    def __init__(self, state: Path):
        self.namespace = sha256(str(state.resolve()).casefold().encode()).hexdigest()
        self.available = sys.platform == "win32"
        if self.available:
            self._api = ctypes.WinDLL("Advapi32", use_last_error=True)
            pointer = ctypes.POINTER(_Credential)
            self._api.CredReadW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ctypes.POINTER(pointer)]
            self._api.CredWriteW.argtypes = [pointer, w.DWORD]
            self._api.CredDeleteW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD]
            self._api.CredFree.argtypes = [ctypes.c_void_p]
            self._api.CredFree.restype = None

    def _target(self, provider: str) -> str:
        return f"AEGIS Workbench/{self.namespace}/{provider}"

    def read(self, provider: str) -> SecretStr | None:
        if not self.available:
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

    def save(self, provider: str, key: SecretStr) -> None:
        if not self.available:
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

    def remove(self, provider: str) -> None:
        if not self.available:
            raise OSError("Windows Credential Manager is unavailable")
        if (
            not self._api.CredDeleteW(self._target(provider), 1, 0)
            and ctypes.get_last_error() != 1168
        ):
            raise OSError("Unable to remove from Windows Credential Manager")
