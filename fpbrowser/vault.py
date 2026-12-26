"""Local credential vault with transparent Windows DPAPI encryption.

On Windows, secrets are encrypted per-user via Win32 ``CryptProtectData`` /
``CryptUnprotectData`` (``crypt32.dll``) with ``CRYPTPROTECT_UI_FORBIDDEN`` and
encoded as ``dpapi:<base64>``. All Win32 function prototypes explicitly declare
64-bit-safe ``ctypes`` ``argtypes`` and ``restype`` (including ``HLOCAL`` for
``kernel32.LocalFree``) to prevent pointer truncation on Win64.

On non-Windows platforms, a portable ``plain:<base64>`` encoding fallback is
used so cross-platform development and tests work seamlessly.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import sys
from typing import Final

DPAPI_PREFIX: Final[str] = "dpapi:"
FALLBACK_PREFIX: Final[str] = "plain:"
CRYPTPROTECT_UI_FORBIDDEN: Final[int] = 0x01


class VaultError(ValueError):
    """Raised when encrypting or decrypting a credential fails."""


if sys.platform == "win32":
    from ctypes import wintypes

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.c_void_p),
        ]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),  # pDataIn
        wintypes.LPCWSTR,            # szDataDescr
        ctypes.POINTER(_DATA_BLOB),  # pOptionalEntropy
        ctypes.c_void_p,             # pvReserved
        ctypes.c_void_p,             # pPromptStruct
        wintypes.DWORD,              # dwFlags
        ctypes.POINTER(_DATA_BLOB),  # pDataOut
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL

    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),        # pDataIn
        ctypes.POINTER(wintypes.LPWSTR),   # ppszDataDescr
        ctypes.POINTER(_DATA_BLOB),        # pOptionalEntropy
        ctypes.c_void_p,                   # pvReserved
        ctypes.c_void_p,                   # pPromptStruct
        wintypes.DWORD,                    # dwFlags
        ctypes.POINTER(_DATA_BLOB),        # pDataOut
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL

    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL


def _dpapi_protect(raw: bytes) -> bytes:
    if sys.platform != "win32":
        raise VaultError("DPAPI encryption is only available on Windows")
    if not raw:
        return b""

    in_buf = ctypes.create_string_buffer(raw, len(raw))
    in_blob = _DATA_BLOB(len(raw), ctypes.cast(in_buf, ctypes.c_void_p))
    out_blob = _DATA_BLOB(0, None)

    try:
        ok = _crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise VaultError(f"CryptProtectData failed (Win32 error {err}): {ctypes.WinError(err)}")
    finally:
        ctypes.memset(ctypes.addressof(in_buf), 0, len(raw))

    try:
        if not out_blob.pbData or out_blob.cbData == 0:
            return b""
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(cipher_bytes: bytes) -> bytes:
    if sys.platform != "win32":
        raise VaultError("Cannot decrypt Windows DPAPI secret on non-Windows platform")
    if not cipher_bytes:
        return b""

    in_buf = ctypes.create_string_buffer(cipher_bytes, len(cipher_bytes))
    in_blob = _DATA_BLOB(len(cipher_bytes), ctypes.cast(in_buf, ctypes.c_void_p))
    out_blob = _DATA_BLOB(0, None)

    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        err = ctypes.get_last_error()
        raise VaultError(f"CryptUnprotectData failed (Win32 error {err}): {ctypes.WinError(err)}")

    try:
        if not out_blob.pbData or out_blob.cbData == 0:
            return b""
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            if out_blob.cbData:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
            _kernel32.LocalFree(out_blob.pbData)


def is_encrypted(value: str | None) -> bool:
    """Return True if *value* carries a recognized vault ciphertext prefix."""
    if not value:
        return False
    return value.startswith(DPAPI_PREFIX) or value.startswith(FALLBACK_PREFIX)


def encrypt_secret(plain: str | None) -> str:
    """Encrypt a plaintext secret for at-rest storage.

    - Empty / None values return ``""``.
    - Already-encrypted values (prefixed ``dpapi:`` or ``plain:``) are returned
      unchanged to prevent accidental double encryption.
    - On Windows, encrypts with DPAPI and prefixes with ``dpapi:``.
    - On non-Windows, base64-encodes with ``plain:`` fallback prefix.
    """
    if not plain:
        return ""
    if not isinstance(plain, str):
        plain = str(plain)
    if is_encrypted(plain):
        return plain

    raw = plain.encode("utf-8")
    if sys.platform == "win32":
        protected = _dpapi_protect(raw)
        return DPAPI_PREFIX + base64.b64encode(protected).decode("ascii")
    return FALLBACK_PREFIX + base64.b64encode(raw).decode("ascii")


def decrypt_secret(value: str | None) -> str:
    """Decrypt an at-rest vault secret back to plaintext.

    - Empty / None values return ``""``.
    - ``dpapi:<b64>`` values are decrypted via Windows DPAPI.
    - ``plain:<b64>`` values are base64-decoded (portable fallback).
    - Legacy unprefixed plaintext values are returned as-is for backward
      compatibility with pre-vault rows.
    """
    if not value:
        return ""
    if not isinstance(value, str):
        value = str(value)

    if value.startswith(DPAPI_PREFIX):
        b64_part = value[len(DPAPI_PREFIX):]
        try:
            cipher_bytes = base64.b64decode(b64_part.encode("ascii"), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise VaultError(f"Invalid base64 payload in DPAPI secret: {exc}") from exc
        plain_bytes = _dpapi_unprotect(cipher_bytes)
        try:
            return plain_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise VaultError(f"Decrypted DPAPI secret is not valid UTF-8: {exc}") from exc

    if value.startswith(FALLBACK_PREFIX):
        b64_part = value[len(FALLBACK_PREFIX):]
        try:
            plain_bytes = base64.b64decode(b64_part.encode("ascii"), validate=True)
            return plain_bytes.decode("utf-8")
        except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
            raise VaultError(f"Invalid fallback vault payload: {exc}") from exc

    return value
