"""Pure-Python RFC 6238 TOTP (Time-Based One-Time Password) generator.

Supports raw Base32 secrets (case-insensitive, spaces/hyphens ignored,
optional padding) as well as standard ``otpauth://totp/...`` URIs with
configurable ``digits`` (6..8), ``period`` (default 30s), and ``algorithm``
(``SHA1``, ``SHA256``, ``SHA512``).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import math
import re
import struct
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

DEFAULT_PERIOD = 30
DEFAULT_DIGITS = 6
DEFAULT_ALGORITHM = "SHA1"

_ALGORITHMS = {
    "SHA1": hashlib.sha1,
    "SHA-1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA-256": hashlib.sha256,
    "SHA512": hashlib.sha512,
    "SHA-512": hashlib.sha512,
}

_CANONICAL_ALGO = {
    "SHA1": "SHA1",
    "SHA-1": "SHA1",
    "SHA256": "SHA256",
    "SHA-256": "SHA256",
    "SHA512": "SHA512",
    "SHA-512": "SHA512",
}

_STRIP_SECRET_RE = re.compile(r"[\s\-]+")


def decode_base32_secret(secret: str) -> bytes:
    """Decode a Base32 secret string (tolerating spaces, hyphens, lowercase, missing '=')."""
    cleaned = _STRIP_SECRET_RE.sub("", (secret or "").strip()).upper()
    if not cleaned:
        raise ValueError("TOTP secret is empty")
    pad_len = (-len(cleaned)) % 8
    padded = cleaned + ("=" * pad_len)
    try:
        raw = base64.b32decode(padded.encode("ascii"), casefold=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ValueError(f"Invalid Base32 TOTP secret: {exc}") from exc
    if not raw:
        raise ValueError("Decoded TOTP secret is empty")
    return raw


def parse_totp_secret(secret_or_uri: str) -> dict[str, Any]:
    """Parse either a raw Base32 secret or an ``otpauth://totp/...`` URI.

    Returns a dictionary containing:
      - ``secret``: normalized Base32 secret string
      - ``key_bytes``: raw HMAC key bytes
      - ``digits``: OTP digit count (6..8)
      - ``period``: time step in seconds (>= 1)
      - ``algorithm``: canonical algorithm name (``SHA1`` | ``SHA256`` | ``SHA512``)
      - ``issuer``: optional issuer string
      - ``label``: optional account label string
    """
    raw = (secret_or_uri or "").strip()
    if not raw:
        raise ValueError("TOTP secret or otpauth:// URI is required")

    digits = DEFAULT_DIGITS
    period = DEFAULT_PERIOD
    algorithm = DEFAULT_ALGORITHM
    issuer = ""
    label = ""
    secret_str = raw

    if raw.lower().startswith("otpauth://"):
        parsed = urlparse(raw)
        if parsed.scheme.lower() != "otpauth":
            raise ValueError(f"Unsupported URI scheme: {parsed.scheme!r}")
        otp_type = (parsed.netloc or "").strip().lower()
        if otp_type != "totp":
            raise ValueError(f"Unsupported otpauth type {otp_type!r}; only 'totp' is supported")

        label = unquote(parsed.path.lstrip("/"))
        qs = parse_qs(parsed.query, keep_blank_values=False)

        secret_vals = qs.get("secret")
        if not secret_vals or not secret_vals[0].strip():
            raise ValueError("otpauth:// URI is missing required 'secret' parameter")
        secret_str = secret_vals[0].strip()

        if "digits" in qs:
            try:
                digits = int(qs["digits"][0])
            except ValueError as exc:
                raise ValueError(f"Invalid TOTP digits: {qs['digits'][0]!r}") from exc

        if "period" in qs:
            try:
                period = int(qs["period"][0])
            except ValueError as exc:
                raise ValueError(f"Invalid TOTP period: {qs['period'][0]!r}") from exc

        if "algorithm" in qs:
            algorithm = qs["algorithm"][0].strip().upper()

        if "issuer" in qs:
            issuer = qs["issuer"][0].strip()
        elif ":" in label:
            issuer = label.split(":", 1)[0].strip()

    if digits not in (6, 7, 8):
        raise ValueError(f"TOTP digits must be 6, 7, or 8 (got {digits})")
    if period < 1:
        raise ValueError(f"TOTP period must be >= 1 second (got {period})")

    algo_key = algorithm.strip().upper()
    if algo_key not in _ALGORITHMS:
        raise ValueError(
            f"Unsupported TOTP algorithm {algorithm!r}; choose from SHA1, SHA256, SHA512"
        )

    key_bytes = decode_base32_secret(secret_str)
    normalized_secret = _STRIP_SECRET_RE.sub("", secret_str).upper().rstrip("=")

    return {
        "secret": normalized_secret,
        "key_bytes": key_bytes,
        "digits": digits,
        "period": period,
        "algorithm": _CANONICAL_ALGO[algo_key],
        "issuer": issuer,
        "label": label,
    }


def generate_totp_from_bytes(
    key_bytes: bytes,
    *,
    timestamp: float | None = None,
    period: int = DEFAULT_PERIOD,
    digits: int = DEFAULT_DIGITS,
    algorithm: str = DEFAULT_ALGORITHM,
) -> dict[str, Any]:
    """Compute an RFC 6238 TOTP code directly from raw HMAC key bytes."""
    if not key_bytes:
        raise ValueError("TOTP key_bytes must be non-empty")
    if digits not in (6, 7, 8):
        raise ValueError(f"TOTP digits must be 6, 7, or 8 (got {digits})")
    if period < 1:
        raise ValueError(f"TOTP period must be >= 1 second (got {period})")

    algo_key = (algorithm or DEFAULT_ALGORITHM).strip().upper()
    hash_fn = _ALGORITHMS.get(algo_key)
    if hash_fn is None:
        raise ValueError(
            f"Unsupported TOTP algorithm {algorithm!r}; choose from SHA1, SHA256, SHA512"
        )

    now = time.time() if timestamp is None else float(timestamp)
    if now < 0:
        raise ValueError("Timestamp must be non-negative")

    counter = int(math.floor(now / period))
    counter_bytes = struct.pack(">Q", counter)
    digest = hmac.new(key_bytes, counter_bytes, hash_fn).digest()

    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    code = str(binary % (10**digits)).zfill(digits)

    elapsed = int(math.floor(now)) % period
    remaining_s = period - elapsed

    return {
        "code": code,
        "remaining_s": remaining_s,
        "period": period,
        "digits": digits,
        "algorithm": _CANONICAL_ALGO[algo_key],
    }


def generate_totp(
    secret: str,
    *,
    timestamp: float | None = None,
    period: int | None = None,
    digits: int | None = None,
    algorithm: str | None = None,
) -> dict[str, Any]:
    """Generate an RFC 6238 TOTP code from a Base32 secret or ``otpauth://`` URI.

    Returns ``{"code": str, "remaining_s": int, "period": int, "digits": int, "algorithm": str}``.
    """
    parsed = parse_totp_secret(secret)
    eff_period = parsed["period"] if period is None else int(period)
    eff_digits = parsed["digits"] if digits is None else int(digits)
    eff_algo = parsed["algorithm"] if algorithm is None else str(algorithm)

    res = generate_totp_from_bytes(
        parsed["key_bytes"],
        timestamp=timestamp,
        period=eff_period,
        digits=eff_digits,
        algorithm=eff_algo,
    )
    if parsed["issuer"]:
        res["issuer"] = parsed["issuer"]
    if parsed["label"]:
        res["label"] = parsed["label"]
    return res
