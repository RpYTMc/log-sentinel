"""Secrets kept in Windows Credential Manager, not in a file.

Used for the Anthropic API key. The key is typed by the user into a hidden
prompt, stored here encrypted for this Windows user, and handed only to the
one child process that needs it. It is never written to the data folder, the
settings, the log or an environment variable of this user.
"""
from __future__ import annotations

import ctypes
import os

API_KEY_TARGET = "LogSentinel/anthropic-api-key"

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


class SecretError(Exception):
    pass


def supported() -> bool:
    return os.name == "nt"


if supported():
    from ctypes import wintypes

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    _advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    _advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.POINTER(ctypes.POINTER(_CREDENTIAL))]
    _advapi.CredReadW.restype = wintypes.BOOL
    _advapi.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIAL), wintypes.DWORD]
    _advapi.CredWriteW.restype = wintypes.BOOL
    _advapi.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _advapi.CredDeleteW.restype = wintypes.BOOL
    _advapi.CredFree.argtypes = [ctypes.c_void_p]
    _advapi.CredFree.restype = None


def read(target: str = API_KEY_TARGET) -> str:
    """The stored secret, or '' when there is none."""
    if not supported():
        return ""
    pointer = ctypes.POINTER(_CREDENTIAL)()
    if not _advapi.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)):
        code = ctypes.get_last_error()
        if code == ERROR_NOT_FOUND:
            return ""
        raise SecretError(f"Credential Manager could not be read (Windows error {code})")
    try:
        cred = pointer.contents
        blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
        return blob.decode("utf-16-le", errors="replace")
    finally:
        _advapi.CredFree(pointer)


def write(secret: str, target: str = API_KEY_TARGET, comment: str = "Log Sentinel") -> None:
    if not supported():
        raise SecretError("storing a secret needs Windows Credential Manager")
    blob = secret.encode("utf-16-le")
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIAL()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target
    cred.Comment = comment
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = "log-sentinel"
    if not _advapi.CredWriteW(ctypes.byref(cred), 0):
        raise SecretError(f"Credential Manager refused the entry (Windows error {ctypes.get_last_error()})")


def delete(target: str = API_KEY_TARGET) -> bool:
    """Remove the entry. False when there was none."""
    if not supported():
        return False
    if _advapi.CredDeleteW(target, CRED_TYPE_GENERIC, 0):
        return True
    code = ctypes.get_last_error()
    if code == ERROR_NOT_FOUND:
        return False
    raise SecretError(f"Credential Manager could not remove the entry (Windows error {code})")
