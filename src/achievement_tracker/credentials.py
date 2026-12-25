"""Secure credential storage (environment variables + Windows Credential Manager).

Non-negotiable rule: API keys (Steam, RetroAchievements) are **never** stored
in the repository, SQLite database, or JSON exports.

Lookup priority for :func:`resolve_secret`:
1. Environment variable (for example ``STEAM_API_KEY`` or ``RA_API_KEY``)
2. OS credential store (Windows Credential Manager via ``advapi32.dll``
   ``CredReadW`` / ``CredWriteW`` / ``CredDeleteW`` with zero external packages)
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from typing import Protocol

TARGET_PREFIX = "AchievementTracker:"

KNOWN_SECRETS: dict[str, str] = {
    "steam_api_key": "STEAM_API_KEY",
    "ra_api_key": "RA_API_KEY",
    "psn_npsso": "PSN_NPSSO",
    "valorant_api_key": "VALORANT_API_KEY",
    "hoyolab_ltuid": "HOYOLAB_LTUID",
    "hoyolab_ltoken": "HOYOLAB_LTOKEN",
    "xbox_api_key": "XBOX_API_KEY",
}


class CredentialError(RuntimeError):
    """Could not read, write, or delete a secret in the OS credential store."""


class CredentialStore(Protocol):
    def get(self, name: str) -> str | None: ...
    def set(self, name: str, secret: str) -> None: ...
    def delete(self, name: str) -> bool: ...


class MemoryCredentialStore:
    """In-memory store for automated tests (never touches real OS credentials)."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._data: dict[str, str] = dict(initial or {})

    def get(self, name: str) -> str | None:
        return self._data.get(name)

    def set(self, name: str, secret: str) -> None:
        if not secret:
            raise CredentialError("secret must not be empty")
        self._data[name] = secret

    def delete(self, name: str) -> bool:
        return self._data.pop(name, None) is not None


# -- Windows Credential Manager (Win32 advapi32.dll) --------------------------

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class WindowsCredentialStore:
    """Stores secrets in Windows Credential Manager (encrypted per user via DPAPI)."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise CredentialError("WindowsCredentialStore is only available on Windows")
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._advapi32.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
        self._advapi32.CredWriteW.restype = wintypes.BOOL
        self._advapi32.CredReadW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
        ]
        self._advapi32.CredReadW.restype = wintypes.BOOL
        self._advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self._advapi32.CredDeleteW.restype = wintypes.BOOL
        self._advapi32.CredFree.argtypes = [ctypes.c_void_p]
        self._advapi32.CredFree.restype = None

    @staticmethod
    def _target(name: str) -> str:
        clean = name.strip()
        if not clean:
            raise CredentialError("credential name must not be empty")
        return f"{TARGET_PREFIX}{clean}"

    def get(self, name: str) -> str | None:
        pcred = ctypes.POINTER(_CREDENTIALW)()
        ok = self._advapi32.CredReadW(self._target(name), _CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
        if not ok:
            err = ctypes.get_last_error()
            if err == _ERROR_NOT_FOUND:
                return None
            raise CredentialError(f"CredReadW failed (Win32 error {err})")
        try:
            cred = pcred.contents
            raw = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            return raw.decode("utf-16-le")
        finally:
            self._advapi32.CredFree(pcred)

    def set(self, name: str, secret: str) -> None:
        if not secret:
            raise CredentialError("secret must not be empty")
        blob = secret.encode("utf-16-le")
        buf = (ctypes.c_byte * len(blob)).from_buffer_copy(blob)
        cred = _CREDENTIALW(
            Flags=0,
            Type=_CRED_TYPE_GENERIC,
            TargetName=self._target(name),
            Comment="Achievement Tracker API key",
            CredentialBlobSize=len(blob),
            CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)),
            Persist=_CRED_PERSIST_LOCAL_MACHINE,
            AttributeCount=0,
            Attributes=None,
            TargetAlias=None,
            UserName="achievement-tracker",
        )
        if not self._advapi32.CredWriteW(ctypes.byref(cred), 0):
            err = ctypes.get_last_error()
            raise CredentialError(f"CredWriteW failed (Win32 error {err})")

    def delete(self, name: str) -> bool:
        ok = self._advapi32.CredDeleteW(self._target(name), _CRED_TYPE_GENERIC, 0)
        if ok:
            return True
        err = ctypes.get_last_error()
        if err == _ERROR_NOT_FOUND:
            return False
        raise CredentialError(f"CredDeleteW failed (Win32 error {err})")


def default_credential_store() -> CredentialStore:
    if sys.platform == "win32":
        return WindowsCredentialStore()
    return MemoryCredentialStore()


def resolve_secret(
    name: str,
    *,
    env_var: str | None = None,
    store: CredentialStore | None = None,
) -> str | None:
    """Resolve a secret from environment variable first, then OS credential store."""
    var = env_var or KNOWN_SECRETS.get(name)
    if var:
        val = os.environ.get(var, "").strip()
        if val:
            return val
    active_store = store if store is not None else default_credential_store()
    try:
        stored = active_store.get(name)
    except CredentialError:
        return None
    return stored.strip() if stored and stored.strip() else None
