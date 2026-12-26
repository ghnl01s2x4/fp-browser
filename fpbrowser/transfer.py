"""Multi-format Cookie export, batch Profile CSV/JSON transfer, and portable `.zip` bundles.

Provides:
- ``format_cookies(cookies, fmt="json"|"netscape"|"header")``
- ``get_csv_template()``, ``export_profiles_csv()``, ``import_profiles_csv()``
- ``export_profiles_json()``, ``import_profiles_json()``
- ``export_profile_bundle()`` / ``export_profile_bundle_bytes()`` / ``import_profile_bundle()``
  bundling profile metadata + ``Default`` cookies/storage while skipping heavy
  browser cache directories, with portable vault secret decryption on export
  (optionally password-protected via PBKDF2-HMAC-SHA256 + HMAC-SHA256) and
  automatic local vault re-encryption on import.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import stat
import struct
import time
import zipfile
from pathlib import Path
from typing import Any, Sequence

from .profiles import BrowserProfile, DEFAULT_GROUP_ID, ProfileStore, SAFE_ID_RE, VALID_PLATFORMS
from .vault import decrypt_secret

BUNDLE_FORMAT = "fpbrowser-bundle"
BUNDLE_VERSION = 1
BUNDLE_SECRET_PREFIX = "benc:"
_PBKDF2_ITERATIONS = 100_000

CSV_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "group_id",
    "platform",
    "locale",
    "timezone",
    "proxy",
    "proxy_id",
    "clash_node",
    "clash_filter",
    "geoip",
    "seed",
    "site_url",
    "account_user",
    "account_pass",
    "totp_secret",
    "startup_urls",
    "tags",
    "notes",
    "headless",
    "humanize",
    "human_preset",
)

# Heavy/ephemeral Chromium directories excluded from portable .zip bundles
SKIP_CACHE_DIRS: frozenset[str] = frozenset({
    "Cache",
    "Code Cache",
    "GPUCache",
    "GrShaderCache",
    "ShaderCache",
    "DawnCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "CacheStorage",
    "ScriptCache",
    "Crashpad",
    "BrowserMetrics",
    "Safe Browsing",
    "OptimizationHints",
    "component_crx_cache",
    "extensions_crx_cache",
})

SKIP_LOCK_FILES: frozenset[str] = frozenset({
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "LOCK",
})

_SECRET_FIELDS: tuple[str, ...] = ("account_pass", "totp_secret")
_PROFILE_CREATE_FIELDS: frozenset[str] = frozenset({
    "name",
    "group_id",
    "seed",
    "platform",
    "locale",
    "timezone",
    "proxy",
    "proxy_id",
    "dynamic_proxy_url",
    "clash_node",
    "clash_filter",
    "clash_sub",
    "geoip",
    "webrtc_ip",
    "webrtc_udp",
    "geolocation",
    "noise",
    "gpu_host",
    "anchor",
    "gpu_vendor",
    "gpu_renderer",
    "hardware_concurrency",
    "device_memory",
    "screen_width",
    "screen_height",
    "window_size",
    "headless",
    "no_sandbox",
    "humanize",
    "human_preset",
    "kernel_id",
    "auto_clear_cache",
    "extensions",
    "extra_args",
    "startup_urls",
    "site_url",
    "account_user",
    "account_pass",
    "totp_secret",
    "tags",
    "notes",
})


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if not s:
        return default
    if s in ("true", "1", "yes", "y", "on"):
        return True
    if s in ("false", "0", "no", "n", "off"):
        return False
    return default


def _parse_list(val: Any, *, sep: str = ";") -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if val is None:
        return []
    text = str(val).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            pass
    return [part.strip() for part in text.split(sep) if part.strip()]


def _opt_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _opt_int(val: Any) -> int | None:
    if val is None or str(val).strip() == "":
        return None
    return int(val)


# ---------------------------------------------------------------------------
# Pure-Python Authenticated Secret Envelope for Password-Protected Bundles
# ---------------------------------------------------------------------------

def _derive_keys(password: str, salt: bytes) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        _PBKDF2_ITERATIONS,
        dklen=64,
    )
    return dk[:32], dk[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + struct.pack(">I", counter)).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_bundle_secret(plain: str, password: str) -> str:
    """Encrypt a secret string for a password-protected portable bundle."""
    if not plain:
        return ""
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(password, salt)
    pt = plain.encode("utf-8")
    ks = _keystream(enc_key, nonce, len(pt))
    ct = bytes(a ^ b for a, b in zip(pt, ks))
    mac = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
    return (
        BUNDLE_SECRET_PREFIX
        + ":".join(
            base64.b64encode(part).decode("ascii")
            for part in (salt, nonce, ct, mac)
        )
    )


def decrypt_bundle_secret(token: str, password: str | None) -> str:
    """Decrypt a password-protected portable bundle secret (``benc:...``)."""
    if not token:
        return ""
    if not token.startswith(BUNDLE_SECRET_PREFIX):
        return decrypt_secret(token)
    if not password:
        raise ValueError("Bundle contains password-protected secrets; provide 'password'")
    body = token[len(BUNDLE_SECRET_PREFIX):]
    parts = body.split(":")
    if len(parts) != 4:
        raise ValueError("Malformed bundle secret envelope")
    try:
        salt, nonce, ct, mac = [base64.b64decode(p.encode("ascii"), validate=True) for p in parts]
    except Exception as exc:
        raise ValueError(f"Invalid base64 in bundle secret: {exc}") from exc
    enc_key, mac_key = _derive_keys(password, salt)
    expected_mac = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected_mac):
        raise ValueError("Incorrect bundle password or corrupted secret payload")
    ks = _keystream(enc_key, nonce, len(ct))
    pt = bytes(a ^ b for a, b in zip(ct, ks))
    return pt.decode("utf-8")


# ---------------------------------------------------------------------------
# 1. Multi-Format Cookie Transfer
# ---------------------------------------------------------------------------

def normalize_cookie_import(raw: str) -> str:
    """Translate browser-specific fields before the manager's standard text parser."""
    if not isinstance(raw, str):
        raise ValueError("Cookie input must be text")
    text = raw.lstrip("\ufeff \t\r\n")
    if text.startswith(("[", "{")):
        try:
            items = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Invalid cookie JSON") from exc
        if isinstance(items, dict):
            items = items.get("cookies", [items])
        if not isinstance(items, list):
            raise ValueError("cookies must be an array")
        modes = {"no_restriction": "None", "none": "None", "lax": "Lax", "strict": "Strict"}
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("sameSite"), str):
                mode = item["sameSite"].strip().lower()
                if mode in modes:
                    item["sameSite"] = modes[mode]
        return json.dumps(items)

    # A #HttpOnly_ row is data, not a comment. Keep empty values (a final tab).
    if not re.search(r"(?m)^ *#HttpOnly_", text):
        return text
    cookies = []
    for line in text.splitlines():
        line = line.lstrip(" ")
        http_only = line.startswith("#HttpOnly_")
        if line.startswith("#") and not http_only:
            continue
        fields = line.removeprefix("#HttpOnly_").split("\t", 6)
        if len(fields) != 7:
            continue
        domain, _, path, secure, expires, name, value = fields
        cookie = {"domain": domain, "path": path or "/", "secure": secure.upper() == "TRUE",
                  "name": name, "value": value, "httpOnly": http_only}
        try:
            cookie["expires"] = int(expires)
        except ValueError:
            pass  # Session cookie.
        cookies.append(cookie)
    return json.dumps(cookies)


def format_cookies(cookies: Sequence[dict[str, Any]], fmt: str = "json") -> str:
    """Format a list of Playwright/Chromium cookie dicts as ``json``, ``netscape``, or ``header``."""
    mode = (fmt or "json").strip().lower()
    items = [c for c in cookies if isinstance(c, dict) and c.get("name")]

    if mode == "json":
        return json.dumps(items, indent=2, ensure_ascii=False)

    if mode == "netscape":
        lines = [
            "# Netscape HTTP Cookie File",
            "# https://curl.se/docs/http-cookies.html",
            "# Generated by fpbrowser",
            "",
        ]
        for c in items:
            domain = str(c.get("domain") or "").strip()
            if not domain and c.get("url"):
                from urllib.parse import urlparse
                domain = urlparse(str(c["url"])).hostname or ""
            include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
            path = str(c.get("path") or "/")
            secure = "TRUE" if bool(c.get("secure", False)) else "FALSE"
            raw_exp = c.get("expires", c.get("expirationDate", 0))
            try:
                expires = max(0, int(float(raw_exp))) if raw_exp not in (None, "", -1) else 0
            except (TypeError, ValueError):
                expires = 0
            name = str(c["name"]).replace("\t", " ").replace("\r", "").replace("\n", "")
            value = str(c.get("value", "")).replace("\t", " ").replace("\r", "").replace("\n", "")
            lines.append(f"{domain}\t{include_subdomains}\t{path}\t{secure}\t{expires}\t{name}\t{value}")
        return "\n".join(lines) + "\n"

    if mode == "header":
        pairs = [f"{c['name']}={c.get('value', '')}" for c in items]
        return "; ".join(pairs)

    raise ValueError(
        f"Unsupported cookie export format {fmt!r}; choose from 'json', 'netscape', 'header'"
    )


# ---------------------------------------------------------------------------
# 2. Batch Profile CSV & JSON Export / Import + Template
# ---------------------------------------------------------------------------

def get_csv_template() -> str:
    """Return a downloadable CSV template with headers and one sample row."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS), lineterminator="\n")
    writer.writeheader()
    writer.writerow({
        "id": "",
        "name": "Sample-US-01",
        "group_id": DEFAULT_GROUP_ID,
        "platform": "windows",
        "locale": "en-US",
        "timezone": "America/New_York",
        "proxy": "socks5://user:pass@127.0.0.1:1080",
        "proxy_id": "",
        "clash_node": "",
        "clash_filter": "",
        "geoip": "true",
        "seed": "",
        "site_url": "https://example.com",
        "account_user": "demo@example.com",
        "account_pass": "",
        "totp_secret": "",
        "startup_urls": "https://example.com",
        "tags": "demo;us",
        "notes": "Example profile row",
        "headless": "false",
        "humanize": "true",
        "human_preset": "default",
    })
    return buf.getvalue()


def _profile_to_portable_dict(prof: BrowserProfile, *, include_secrets: bool = True) -> dict[str, Any]:
    d = prof.to_dict()
    if include_secrets:
        for sf in _SECRET_FIELDS:
            d[sf] = decrypt_secret(d.get(sf))
    else:
        for sf in _SECRET_FIELDS:
            d[sf] = ""
    return d


def export_profiles_csv(
    profiles: Sequence[BrowserProfile],
    *,
    include_secrets: bool = True,
) -> str:
    """Export profiles as a UTF-8 CSV string."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(CSV_COLUMNS), lineterminator="\n")
    writer.writeheader()
    for prof in profiles:
        d = _profile_to_portable_dict(prof, include_secrets=include_secrets)
        writer.writerow({
            "id": d.get("id", ""),
            "name": d.get("name", ""),
            "group_id": d.get("group_id", DEFAULT_GROUP_ID),
            "platform": d.get("platform", "windows"),
            "locale": d.get("locale") or "",
            "timezone": d.get("timezone") or "",
            "proxy": d.get("proxy") or "",
            "proxy_id": d.get("proxy_id") or "",
            "clash_node": d.get("clash_node") or "",
            "clash_filter": d.get("clash_filter") or "",
            "geoip": "true" if d.get("geoip") else "false",
            "seed": d.get("seed") or "",
            "site_url": d.get("site_url") or "",
            "account_user": d.get("account_user") or "",
            "account_pass": d.get("account_pass") or "",
            "totp_secret": d.get("totp_secret") or "",
            "startup_urls": ";".join(d.get("startup_urls") or []),
            "tags": ";".join(d.get("tags") or []),
            "notes": d.get("notes") or "",
            "headless": "true" if d.get("headless") else "false",
            "humanize": "true" if d.get("humanize", True) else "false",
            "human_preset": d.get("human_preset") or "default",
        })
    return buf.getvalue()


def export_profiles_json(
    profiles: Sequence[BrowserProfile],
    *,
    include_secrets: bool = True,
) -> str:
    """Export profiles as a structured JSON payload."""
    items = [_profile_to_portable_dict(p, include_secrets=include_secrets) for p in profiles]
    payload = {
        "version": BUNDLE_VERSION,
        "exported_at": _now_iso(),
        "count": len(items),
        "profiles": items,
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _create_profile_from_record(
    store: ProfileStore,
    rec: dict[str, Any],
    *,
    default_group_id: str = DEFAULT_GROUP_ID,
    preserve_id: bool = True,
    overwrite: bool = False,
) -> BrowserProfile:
    if not (_PROFILE_CREATE_FIELDS | {"id", "profile_id"}).intersection(rec):
        raise ValueError("No recognized profile fields")
    raw_id = _opt_str(rec.get("id") or rec.get("profile_id"))
    kwargs: dict[str, Any] = {}

    for key in _PROFILE_CREATE_FIELDS:
        if key not in rec:
            continue
        val = rec[key]
        if key in ("geoip", "noise", "gpu_host", "headless", "no_sandbox", "humanize", "auto_clear_cache"):
            kwargs[key] = _parse_bool(val, default=(key in ("noise", "humanize")))
        elif key in ("hardware_concurrency", "device_memory", "screen_width", "screen_height"):
            kwargs[key] = _opt_int(val)
        elif key in ("extensions", "extra_args", "startup_urls", "tags"):
            kwargs[key] = _parse_list(val)
        elif key in ("site_url", "account_user", "notes"):
            kwargs[key] = "" if val is None else str(val)
        elif key in _SECRET_FIELDS:
            kwargs[key] = decrypt_secret("" if val is None else str(val))
        elif key == "platform":
            plat = (str(val or "windows")).strip().lower()
            kwargs[key] = plat if plat in VALID_PLATFORMS else "windows"
        elif key == "group_id":
            kwargs[key] = _opt_str(val) or default_group_id
        elif key == "human_preset":
            kwargs[key] = _opt_str(val) or "default"
        else:
            kwargs[key] = _opt_str(val)

    kwargs.setdefault("group_id", default_group_id)
    if "locale" in kwargs and kwargs["locale"] is None and not kwargs.get("geoip"):
        kwargs["locale"] = "en-US"

    target_id: str | None = None
    if preserve_id and raw_id and SAFE_ID_RE.match(raw_id):
        existing = store.get(raw_id, include_deleted=True)
        if existing is not None:
            if overwrite:
                update_fields = {k: v for k, v in kwargs.items() if k in _PROFILE_CREATE_FIELDS}
                if existing.deleted_at:
                    store.restore(raw_id)
                return store.update(raw_id, **update_fields)
            # ID collision without overwrite -> allocate a fresh ID
            target_id = None
        else:
            target_id = raw_id

    name = kwargs.pop("name", None)
    return store.create(name=name, profile_id=target_id, **kwargs)


def import_profiles_csv(
    store: ProfileStore,
    csv_text: str,
    *,
    default_group_id: str = DEFAULT_GROUP_ID,
    preserve_id: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Import profiles from CSV text into *store* (re-encrypting secrets at rest)."""
    cleaned = (csv_text or "").lstrip("\ufeff")
    if not cleaned.strip():
        raise ValueError("CSV input is empty")

    reader = csv.DictReader(io.StringIO(cleaned), strict=True)
    try:
        fields = [name.strip() for name in (reader.fieldnames or [])]
        if not fields or not (_PROFILE_CREATE_FIELDS | {"id", "profile_id"}).intersection(fields):
            raise ValueError("CSV input is missing a recognized header row")
        if not all(fields) or len(fields) != len(set(fields)):
            raise ValueError("CSV headers cannot be blank or duplicated")
        reader.fieldnames = fields
        rows = list(reader)
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV near line {reader.line_num}: {exc}") from exc

    created: list[BrowserProfile] = []
    errors: list[dict[str, Any]] = []
    for row_idx, row in enumerate(rows, start=2):
        if None in row or None in row.values():
            errors.append({"row": row_idx, "error": "Column count does not match CSV header"})
            continue
        # Skip completely empty rows
        if not any((v or "").strip() for v in row.values()):
            continue
        try:
            prof = _create_profile_from_record(
                store,
                row,
                default_group_id=default_group_id,
                preserve_id=preserve_id,
                overwrite=overwrite,
            )
            created.append(prof)
        except Exception as exc:
            errors.append({"row": row_idx, "error": str(exc)})

    return {
        "imported": len(created),
        "errors": errors,
        "profiles": [p.to_dict() for p in created],
    }


def import_profiles_json(
    store: ProfileStore,
    json_text: str | list[dict[str, Any]] | dict[str, Any],
    *,
    default_group_id: str = DEFAULT_GROUP_ID,
    preserve_id: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Import profiles from a JSON string, list, or ``{"profiles": [...]}`` object."""
    if isinstance(json_text, str):
        if not json_text.strip():
            raise ValueError("JSON input is empty")
        try:
            parsed = json.loads(json_text.lstrip("\ufeff"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON input: {exc}") from exc
    else:
        parsed = json_text

    if isinstance(parsed, dict):
        records = parsed.get("profiles")
        if not isinstance(records, list):
            raise ValueError("JSON object must contain a 'profiles' array")
    elif isinstance(parsed, list):
        records = parsed
    else:
        raise ValueError("JSON input must be an array or an object containing 'profiles'")

    created: list[BrowserProfile] = []
    errors: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            errors.append({"index": idx, "error": "Profile entry must be a JSON object"})
            continue
        try:
            prof = _create_profile_from_record(
                store,
                rec,
                default_group_id=default_group_id,
                preserve_id=preserve_id,
                overwrite=overwrite,
            )
            created.append(prof)
        except Exception as exc:
            errors.append({"index": idx, "error": str(exc)})

    return {
        "imported": len(created),
        "errors": errors,
        "profiles": [p.to_dict() for p in created],
    }


# ---------------------------------------------------------------------------
# 3. Portable Profile `.zip` Archive Export & Import
# ---------------------------------------------------------------------------

def _should_skip_relpath(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return True
    for part in rel_parts[:-1]:
        if part in SKIP_CACHE_DIRS:
            return True
    last = rel_parts[-1]
    if last in SKIP_CACHE_DIRS or last in SKIP_LOCK_FILES:
        return True
    return False


def _bundle_path_parts(rel_path: str) -> list[str]:
    norm = rel_path.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"Unsafe absolute path in bundle archive: {rel_path!r}")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Unsafe relative path in bundle archive: {rel_path!r}")
    return parts


def _validate_bundle_zip_path(dest_root: Path, rel_path: str) -> Path:
    target = dest_root.joinpath(*_bundle_path_parts(rel_path)).resolve()
    root_res = dest_root.resolve()
    if target != root_res and not target.is_relative_to(root_res):
        raise ValueError(f"Zip Slip escape detected in bundle archive: {rel_path!r}")
    return target


def export_profile_bundle_bytes(
    store: ProfileStore,
    profile_ids: Sequence[str],
    *,
    include_storage: bool = True,
    portable: bool = True,
    password: str | None = None,
) -> bytes:
    """Create a portable ``.zip`` archive in memory containing profile metadata and storage.

    - Skips heavy browser cache directories (``SKIP_CACHE_DIRS``) and lock files.
    - When ``portable=True`` (default), decrypts vault secrets for portability
      (or encrypts them with PBKDF2+HMAC if ``password`` is provided).
    - When ``portable=False``, omits sensitive secrets from the archive.
    """
    ids = [str(pid).strip() for pid in profile_ids if str(pid).strip()]
    if not ids:
        raise ValueError("Provide at least one profile_id to export")

    profiles: list[BrowserProfile] = []
    for pid in ids:
        prof = store.get(pid)
        if prof is None:
            raise KeyError(f"Profile {pid!r} not found")
        profiles.append(prof)

    manifest_profiles: list[dict[str, Any]] = []
    for prof in profiles:
        d = _profile_to_portable_dict(prof, include_secrets=portable)
        if portable and password:
            for sf in _SECRET_FIELDS:
                if d.get(sf):
                    d[sf] = encrypt_bundle_secret(d[sf], password)
        manifest_profiles.append(d)

    manifest = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "exported_at": _now_iso(),
        "include_storage": bool(include_storage),
        "portable_secrets": bool(portable),
        "password_protected": bool(portable and password),
        "profiles": manifest_profiles,
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "bundle_manifest.json",
            json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"),
        )
        if include_storage:
            for prof in profiles:
                ud = store.user_data_dir(prof.id)
                if not ud.is_dir():
                    continue
                for root, dirs, files in os.walk(ud):
                    # Prune skipped cache directories in-place so os.walk doesn't descend into them
                    dirs[:] = [d for d in dirs if d not in SKIP_CACHE_DIRS]
                    root_path = Path(root)
                    for fname in files:
                        if fname in SKIP_LOCK_FILES:
                            continue
                        fpath = root_path / fname
                        rel = fpath.relative_to(ud)
                        if _should_skip_relpath(rel.parts):
                            continue
                        arcname = f"profiles/{prof.id}/{rel.as_posix()}"
                        try:
                            zf.write(fpath, arcname=arcname)
                        except OSError:
                            # Skip unreadable/locked transient files gracefully
                            continue

    return buf.getvalue()


def export_profile_bundle(
    store: ProfileStore,
    profile_ids: Sequence[str],
    *,
    output_path: Path | str | None = None,
    include_storage: bool = True,
    portable: bool = True,
    password: str | None = None,
) -> bytes | Path:
    """Export a portable `.zip` profile bundle, returning bytes or writing to *output_path*."""
    raw = export_profile_bundle_bytes(
        store,
        profile_ids,
        include_storage=include_storage,
        portable=portable,
        password=password,
    )
    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        return out
    return raw


def import_profile_bundle(
    store: ProfileStore,
    zip_source: bytes | Path | str,
    *,
    password: str | None = None,
    default_group_id: str | None = None,
    preserve_id: bool = True,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Import a portable `.zip` profile bundle, restoring storage and re-encrypting secrets."""
    file_obj: Any = (
        io.BytesIO(zip_source) if isinstance(zip_source, (bytes, bytearray)) else Path(zip_source)
    )
    if isinstance(file_obj, Path) and not file_obj.is_file():
        raise FileNotFoundError(f"Bundle file not found: {file_obj}")

    with zipfile.ZipFile(file_obj, "r") as zf:
        if "bundle_manifest.json" not in zf.namelist():
            raise ValueError("Invalid profile bundle: missing bundle_manifest.json")
        if zf.getinfo("bundle_manifest.json").flag_bits & 1:
            raise ValueError("Encrypted ZIP entries are not supported")
        try:
            manifest = json.loads(zf.read("bundle_manifest.json").decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid bundle_manifest.json: {exc}") from exc
        if not isinstance(manifest, dict) or not isinstance(manifest.get("profiles"), list):
            raise ValueError("Malformed bundle_manifest.json: expected 'profiles' list")

        # Reject malformed member metadata before creating any profiles.
        for info in zf.infolist():
            if stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1:
                raise ValueError("Symlinks and encrypted ZIP entries are not supported")
            parts = info.filename.replace("\\", "/").split("/")
            if not info.is_dir() and parts[0] == "profiles":
                if len(parts) < 3 or not SAFE_ID_RE.fullmatch(parts[1]):
                    raise ValueError("Invalid bundle profile path")
                _bundle_path_parts("/".join(parts[2:]))

        # Validate password-protected secrets before mutating store
        decrypted_records: list[tuple[str, dict[str, Any]]] = []
        seen_ids: set[str] = set()
        for rec in manifest["profiles"]:
            if not isinstance(rec, dict):
                raise ValueError("Bundle profiles must be JSON objects")
            orig_id = str(rec.get("id") or "").strip()
            if not SAFE_ID_RE.fullmatch(orig_id) or orig_id in seen_ids:
                raise ValueError("Invalid or duplicate bundle profile ID")
            seen_ids.add(orig_id)
            rec_copy = dict(rec)
            for sf in _SECRET_FIELDS:
                raw_val = rec_copy.get(sf)
                if isinstance(raw_val, str) and raw_val:
                    rec_copy[sf] = decrypt_bundle_secret(raw_val, password)
            if default_group_id:
                rec_copy["group_id"] = default_group_id
            decrypted_records.append((orig_id, rec_copy))

        imported_profiles: list[BrowserProfile] = []
        id_map: dict[str, str] = {}

        for orig_id, rec in decrypted_records:
            prof = _create_profile_from_record(
                store,
                rec,
                default_group_id=default_group_id or DEFAULT_GROUP_ID,
                preserve_id=preserve_id,
                overwrite=overwrite,
            )
            imported_profiles.append(prof)
            if orig_id:
                id_map[orig_id] = prof.id

        # Extract profile storage files safely with Zip-Slip protection
        restored_files = 0
        for info in zf.infolist():
            if info.is_dir():
                continue
            norm_name = info.filename.replace("\\", "/")
            if not norm_name.startswith("profiles/"):
                continue
            parts = norm_name.split("/")
            if len(parts) < 3:
                continue
            orig_pid = parts[1]
            rel_sub = "/".join(parts[2:])
            target_pid = id_map.get(orig_pid)
            if not target_pid:
                continue
            if _should_skip_relpath(tuple(parts[2:])):
                continue
            dest_root = store.user_data_dir(target_pid)
            dest_file = _validate_bundle_zip_path(dest_root, rel_sub)
            dest_file.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest_file.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            restored_files += 1

    return {
        "imported": len(imported_profiles),
        "restored_files": restored_files,
        "id_map": id_map,
        "profiles": [p.to_dict() for p in imported_profiles],
    }
