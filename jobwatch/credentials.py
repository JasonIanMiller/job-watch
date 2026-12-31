"""Read generic credentials from Windows Credential Manager.

Read only: nothing here creates, changes, or deletes a credential, and no secret
is logged or returned to anything but the caller that needs it.
Secrets are stored as UTF-16LE, which is how set_secret.ps1 writes them.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

JSEARCH_TARGET = "job-watch-search-key"
IMAP_TARGET = "job-watch-mail"
_CRED_TYPE_GENERIC = 1
_ERROR_NOT_FOUND = 1168


class CredentialError(RuntimeError):
    pass


class _CREDENTIAL(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD), ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR), ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME), ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def read_secret(target: str) -> str:
    if sys.platform != "win32":
        raise CredentialError("Windows Credential Manager is only available on Windows")
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    pointer = ctypes.POINTER(_CREDENTIAL)()
    if not advapi.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
        code = ctypes.get_last_error()
        if code == _ERROR_NOT_FOUND:
            raise CredentialError(f"credential '{target}' is not stored: run set_secret.ps1")
        raise CredentialError(f"could not read credential '{target}' (error {code})")
    try:
        entry = pointer.contents
        blob = ctypes.string_at(entry.CredentialBlob, entry.CredentialBlobSize)
    finally:
        advapi.CredFree(pointer)
    try:
        return blob.decode("utf-16-le")
    except UnicodeDecodeError as exc:
        raise CredentialError(f"credential '{target}' is not UTF-16LE text") from None
