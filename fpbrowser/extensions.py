"""Local Extension Center for fpbrowser (CRX3 / CRX2 / ZIP / Unpacked Folder).

Features:
- Native binary CRX3 & CRX2 (``Cr24``) parser extracting embedded ZIP archives
  and optional embedded RSA SubjectPublicKeyInfo public keys.
- Zip-Slip-safe archive extraction into ``data/extensions/<ext_id>/<version>/``.
- Deterministic valid 2048-bit RSA SubjectPublicKeyInfo (DER) Base64 ``"key"``
  injection into ``manifest.json`` when absent, paired with Chromium's exact
  extension ID derivation (``sha256(der)[:16]`` nibble-mapped ``0-9a-f`` -> ``a-p``)
  so ``--load-extension`` produces an identical ``chrome-extension://<id>`` origin
  across directories and machines.
- Scope resolution supporting global, group-bound, and per-profile enablement
  (``resolve_extensions_for_profile`` and ``resolve_paths_for_profile``).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import os
import re
import shutil
import stat
import struct
import tempfile
import time
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import get_data_dir
from .storage_sqlite import SQLiteStorage, resolve_db_path

CRX_MAGIC = b"Cr24"
ZIP_LOCAL_FILE_MAGIC = b"PK\x03\x04"

# ASN.1 DER AlgorithmIdentifier for rsaEncryption (OID 1.2.840.113549.1.1.1 + NULL)
_RSA_ALG_ID_DER = bytes.fromhex("300d06092a864886f70d0101010500")
_RSA_EXPONENT_BYTES = b"\x01\x00\x01"  # 65537

_HEX_TO_EXT_ID = str.maketrans("0123456789abcdef", "abcdefghijklmnop")
_SAFE_VERSION_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MSG_PLACEHOLDER_RE = re.compile(r"^__MSG_([A-Za-z0-9_@.-]+)__$")

MAX_ZIP_FILES = 10_000
MAX_ZIP_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB

_EXTENSIONS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS extensions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    manifest_version INTEGER NOT NULL DEFAULT 3,
    permissions_json TEXT NOT NULL DEFAULT '[]',
    host_permissions_json TEXT NOT NULL DEFAULT '[]',
    icon TEXT,
    path TEXT NOT NULL,
    manifest_key TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT 'zip',
    enabled INTEGER NOT NULL DEFAULT 1,
    enabled_global INTEGER NOT NULL DEFAULT 0,
    group_ids_json TEXT NOT NULL DEFAULT '[]',
    profile_ids_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if str(x).strip()]
    except json.JSONDecodeError:
        pass
    return []


def _sanitize_version(version: str) -> str:
    cleaned = _SAFE_VERSION_RE.sub("_", (version or "0.0.0").strip()).strip("._")
    if not cleaned or cleaned in (".", ".."):
        return "0.0.0"
    return cleaned[:64]


# ---------------------------------------------------------------------------
# Deterministic ASN.1 DER RSA SubjectPublicKeyInfo & Chromium Extension ID
# ---------------------------------------------------------------------------

def _der_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(raw)]) + raw


def _der_integer(unsigned_be: bytes) -> bytes:
    trimmed = unsigned_be.lstrip(b"\x00") or b"\x00"
    if trimmed[0] & 0x80:
        trimmed = b"\x00" + trimmed
    return b"\x02" + _der_length(len(trimmed)) + trimmed


def _der_sequence(body: bytes) -> bytes:
    return b"\x30" + _der_length(len(body)) + body


def _der_bit_string(payload: bytes) -> bytes:
    # 0x00 prefix denotes 0 unused bits
    content = b"\x00" + payload
    return b"\x03" + _der_length(len(content)) + content


def generate_deterministic_spki_der(seed: str, *, modulus_bits: int = 2048) -> bytes:
    """Generate a deterministic, structurally valid RSA SubjectPublicKeyInfo (DER).

    Uses SHA-256 counter expansion of *seed* to construct a deterministic
    positive odd *modulus_bits*-bit integer ``n`` and exponent ``e = 65537``,
    encoded as standard X.509 SubjectPublicKeyInfo DER (294 bytes for 2048-bit).
    """
    if not seed or not str(seed).strip():
        raise ValueError("Extension key seed must be non-empty")
    if modulus_bits < 1024 or modulus_bits % 8 != 0:
        raise ValueError("modulus_bits must be a multiple of 8 and >= 1024")

    mod_len = modulus_bits // 8
    seed_bytes = f"fpbrowser:ext-spki:v1:{seed.strip()}".encode("utf-8")
    chunks: list[bytes] = []
    counter = 0
    while sum(len(c) for c in chunks) < mod_len:
        chunks.append(hashlib.sha256(seed_bytes + struct.pack(">I", counter)).digest())
        counter += 1
    modulus = bytearray(b"".join(chunks)[:mod_len])
    modulus[0] |= 0x80   # Ensure full bit length (positive unsigned MSB=1)
    modulus[-1] |= 0x01  # Ensure odd modulus

    rsa_pubkey = _der_sequence(_der_integer(bytes(modulus)) + _der_integer(_RSA_EXPONENT_BYTES))
    return _der_sequence(_RSA_ALG_ID_DER + _der_bit_string(rsa_pubkey))


def generate_deterministic_manifest_key(seed: str) -> str:
    """Return a Base64-encoded deterministic RSA SPKI DER string for ``manifest["key"]``."""
    return base64.b64encode(generate_deterministic_spki_der(seed)).decode("ascii")


def _looks_like_rsa_spki_der(der: bytes) -> bool:
    """Quick structural validation that *der* is an ASN.1 DER RSA SubjectPublicKeyInfo."""
    if len(der) < 160 or der[0] != 0x30:
        return False
    return _RSA_ALG_ID_DER in der[:32]


def decode_manifest_key(key_b64: str) -> bytes:
    """Decode a Chromium ``manifest.json`` Base64 ``"key"`` string into raw DER bytes."""
    cleaned = re.sub(r"\s+", "", (key_b64 or "").strip())
    if not cleaned:
        raise ValueError("Manifest key is empty")
    try:
        raw = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise ValueError(f"Invalid Base64 manifest key: {exc}") from exc
    if not raw:
        raise ValueError("Decoded manifest key is empty")
    return raw


def compute_extension_id(der_or_b64_key: bytes | str) -> str:
    """Compute Chromium's 32-character ``a``-``p`` extension ID from DER bytes or Base64 key."""
    if isinstance(der_or_b64_key, str):
        der_bytes = decode_manifest_key(der_or_b64_key)
    else:
        der_bytes = bytes(der_or_b64_key)
    if not der_bytes:
        raise ValueError("Cannot compute extension ID from empty key bytes")
    hex_prefix = hashlib.sha256(der_bytes).hexdigest()[:32]
    return hex_prefix.translate(_HEX_TO_EXT_ID)


# ---------------------------------------------------------------------------
# CRX2 / CRX3 Binary Parser (with optional CRX3 Protobuf Public Key extraction)
# ---------------------------------------------------------------------------

def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("Malformed protobuf varint")
    raise ValueError("Truncated protobuf varint")


def _extract_crx3_rsa_pubkey(header_bytes: bytes) -> bytes | None:
    """Best-effort protobuf scan of ``CrxFileHeader`` for ``sha256_with_rsa[0].public_key``."""
    pos = 0
    n = len(header_bytes)
    try:
        while pos < n:
            tag, pos = _read_varint(header_bytes, pos)
            field_num = tag >> 3
            wire_type = tag & 0x07
            if wire_type == 0:
                _, pos = _read_varint(header_bytes, pos)
            elif wire_type == 1:
                pos += 8
            elif wire_type == 2:
                length, pos = _read_varint(header_bytes, pos)
                if pos + length > n:
                    return None
                chunk = header_bytes[pos : pos + length]
                pos += length
                # CrxFileHeader.sha256_with_rsa is field 2 (AsymmetricKeyProof)
                if field_num == 2:
                    sub_pos = 0
                    while sub_pos < len(chunk):
                        s_tag, sub_pos = _read_varint(chunk, sub_pos)
                        s_field = s_tag >> 3
                        s_wire = s_tag & 0x07
                        if s_wire == 2:
                            s_len, sub_pos = _read_varint(chunk, sub_pos)
                            if sub_pos + s_len > len(chunk):
                                break
                            s_val = chunk[sub_pos : sub_pos + s_len]
                            sub_pos += s_len
                            if s_field == 1 and _looks_like_rsa_spki_der(s_val):
                                return s_val
                        elif s_wire == 0:
                            _, sub_pos = _read_varint(chunk, sub_pos)
                        elif s_wire == 1:
                            sub_pos += 8
                        elif s_wire == 5:
                            sub_pos += 4
                        else:
                            break
            elif wire_type == 5:
                pos += 4
            else:
                return None
    except ValueError:
        return None
    return None


def parse_crx(data: bytes) -> tuple[int, bytes, bytes | None]:
    """Parse a CRX2 or CRX3 binary blob.

    Returns ``(crx_version, zip_bytes, embedded_spki_der_or_none)``.
    Raises ``ValueError`` on invalid magic, unsupported version, truncated header,
    or missing embedded ZIP ``PK\\x03\\x04`` header.
    """
    if len(data) < 12 or data[:4] != CRX_MAGIC:
        raise ValueError("Invalid CRX file: missing 'Cr24' magic header")

    version = struct.unpack("<I", data[4:8])[0]
    embedded_pubkey: bytes | None = None

    if version == 3:
        header_len = struct.unpack("<I", data[8:12])[0]
        zip_offset = 12 + header_len
        if zip_offset > len(data):
            raise ValueError(
                f"Truncated CRX3 file: header_len={header_len} exceeds file size {len(data)}"
            )
        header_bytes = data[12:zip_offset]
        embedded_pubkey = _extract_crx3_rsa_pubkey(header_bytes)
    elif version == 2:
        if len(data) < 16:
            raise ValueError("Truncated CRX2 header")
        pub_len, sig_len = struct.unpack("<II", data[8:16])
        zip_offset = 16 + pub_len + sig_len
        if zip_offset > len(data):
            raise ValueError(
                f"Truncated CRX2 file: pub_len={pub_len}, sig_len={sig_len} exceed file size {len(data)}"
            )
        cand = data[16 : 16 + pub_len]
        if _looks_like_rsa_spki_der(cand):
            embedded_pubkey = cand
    else:
        raise ValueError(f"Unsupported CRX version {version}; only CRX2 and CRX3 are supported")

    if zip_offset + 4 > len(data) or data[zip_offset : zip_offset + 4] != ZIP_LOCAL_FILE_MAGIC:
        raise ValueError(
            f"Invalid CRX{version} archive: expected ZIP header PK\\x03\\x04 at offset {zip_offset}"
        )

    return version, data[zip_offset:], embedded_pubkey


# ---------------------------------------------------------------------------
# Zip-Slip Safe Extraction & Manifest Parsing
# ---------------------------------------------------------------------------

def _validate_zip_member_path(dest_root: Path, member_name: str) -> Path:
    norm_name = member_name.replace("\\", "/")
    if norm_name.startswith("/") or re.match(r"^[A-Za-z]:", norm_name):
        raise ValueError(f"Unsafe absolute path in ZIP archive: {member_name!r}")
    parts = [p for p in norm_name.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"Zip Slip path traversal detected: {member_name!r}")
    target = (dest_root / Path(*parts)).resolve() if parts else dest_root.resolve()
    root_resolved = dest_root.resolve()
    if target != root_resolved and not target.is_relative_to(root_resolved):
        raise ValueError(f"Zip Slip target escapes destination directory: {member_name!r}")
    return target


def extract_zip_safe(zip_source: bytes | Path | str, dest_dir: Path | str) -> Path:
    """Safely extract a ZIP archive (bytes or path) into *dest_dir* with Zip-Slip protection."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    file_obj: Any = io.BytesIO(zip_source) if isinstance(zip_source, (bytes, bytearray)) else Path(zip_source)

    total_bytes = 0
    with zipfile.ZipFile(file_obj, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_FILES:
            raise ValueError(f"ZIP archive exceeds maximum entry count ({MAX_ZIP_FILES})")
        for info in infos:
            # Reject symlinks inside ZIP archives
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(unix_mode):
                raise ValueError(f"Symlink entries are not allowed in extension ZIP: {info.filename!r}")
            if info.flag_bits & 1:
                raise ValueError("Encrypted extension ZIPs are not supported")
            target = _validate_zip_member_path(dest, info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total_bytes += info.file_size
            if total_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise ValueError("ZIP archive uncompressed size exceeds safety limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    return dest


def _locate_manifest_root(stage_dir: Path) -> Path:
    """Locate the directory containing ``manifest.json`` (supports 1-level wrapper folder)."""
    if (stage_dir / "manifest.json").is_file():
        return stage_dir
    subdirs = [
        p for p in stage_dir.iterdir()
        if p.is_dir() and p.name != "__MACOSX" and not p.name.startswith(".")
    ]
    if len(subdirs) == 1 and (subdirs[0] / "manifest.json").is_file():
        return subdirs[0]
    raise ValueError("Extension package does not contain manifest.json at root")


def _resolve_i18n_message(ext_root: Path, text: str, default_locale: str | None = None) -> str:
    if not isinstance(text, str):
        return ""
    m = _MSG_PLACEHOLDER_RE.match(text.strip())
    if not m:
        return text
    msg_key = m.group(1)
    candidates: list[str] = []
    if default_locale:
        candidates.append(default_locale)
    candidates.extend(["en", "en_US", "zh_CN"])

    locales_dir = ext_root / "_locales"
    if not locales_dir.is_dir():
        return text

    tried: set[str] = set()
    for loc in candidates:
        if loc in tried:
            continue
        tried.add(loc)
        msg_file = locales_dir / loc / "messages.json"
        if not msg_file.is_file():
            continue
        try:
            catalog = json.loads(msg_file.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(catalog, dict):
            continue
        # Chrome i18n keys are case-insensitive
        entry = catalog.get(msg_key)
        if entry is None:
            low = msg_key.lower()
            for k, v in catalog.items():
                if k.lower() == low:
                    entry = v
                    break
        if isinstance(entry, dict) and isinstance(entry.get("message"), str):
            return entry["message"]
    return text


def _pick_manifest_icon(manifest: dict[str, Any]) -> str | None:
    icons = manifest.get("icons")
    if isinstance(icons, dict) and icons:
        best_size = -1
        best_path: str | None = None
        for k, v in icons.items():
            if not isinstance(v, str) or not v.strip():
                continue
            try:
                sz = int(str(k))
            except ValueError:
                sz = 0
            if sz >= best_size:
                best_size = sz
                best_path = v.strip()
        if best_path:
            return best_path
    action = manifest.get("action") or manifest.get("browser_action") or {}
    if isinstance(action, dict):
        di = action.get("default_icon")
        if isinstance(di, str) and di.strip():
            return di.strip()
        if isinstance(di, dict):
            for _, v in sorted(di.items(), reverse=True):
                if isinstance(v, str) and v.strip():
                    return v.strip()
    return None


def _parse_manifest_metadata(ext_root: Path, manifest: dict[str, Any], fallback_name: str) -> dict[str, Any]:
    default_locale = manifest.get("default_locale")
    raw_name = str(manifest.get("name") or fallback_name or "Extension")
    name = _resolve_i18n_message(ext_root, raw_name, default_locale).strip() or fallback_name
    raw_desc = str(manifest.get("description") or "")
    description = _resolve_i18n_message(ext_root, raw_desc, default_locale).strip()
    version = str(manifest.get("version") or "0.0.0").strip() or "0.0.0"
    for field in ("permissions", "host_permissions"):
        if field in manifest and not isinstance(manifest[field], list):
            raise ValueError(f"manifest.json {field} must be an array")
    if not isinstance(manifest.get("manifest_version", 3), (str, int)):
        raise ValueError("Invalid manifest_version")
    manifest_version = int(manifest.get("manifest_version") or 3)
    permissions = [
        str(p) for p in (manifest.get("permissions") or []) if isinstance(p, str)
    ]
    host_permissions = [
        str(p) for p in (manifest.get("host_permissions") or []) if isinstance(p, str)
    ]
    icon = _pick_manifest_icon(manifest)
    return {
        "name": name,
        "version": version,
        "description": description,
        "manifest_version": manifest_version,
        "permissions": permissions,
        "host_permissions": host_permissions,
        "icon": icon,
    }


# ---------------------------------------------------------------------------
# Extension Data Model & SQLite Store
# ---------------------------------------------------------------------------

@dataclass
class ExtensionItem:
    id: str
    name: str
    version: str
    description: str = ""
    manifest_version: int = 3
    permissions: list[str] = field(default_factory=list)
    host_permissions: list[str] = field(default_factory=list)
    icon: str | None = None
    path: str = ""
    manifest_key: str = ""
    source_type: str = "zip"
    enabled: bool = True
    enabled_global: bool = False
    group_ids: list[str] = field(default_factory=list)
    profile_ids: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["origin"] = f"chrome-extension://{self.id}"
        return d


def _row_to_extension(row: Any) -> ExtensionItem:
    return ExtensionItem(
        id=row["id"],
        name=row["name"],
        version=row["version"],
        description=row["description"] or "",
        manifest_version=int(row["manifest_version"] or 3),
        permissions=_parse_json_list(row["permissions_json"]),
        host_permissions=_parse_json_list(row["host_permissions_json"]),
        icon=row["icon"],
        path=row["path"],
        manifest_key=row["manifest_key"] or "",
        source_type=row["source_type"] or "zip",
        enabled=bool(row["enabled"]),
        enabled_global=bool(row["enabled_global"]),
        group_ids=_parse_json_list(row["group_ids_json"]),
        profile_ids=_parse_json_list(row["profile_ids_json"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class ExtensionStore:
    """Local Extension Center managing unpacked extensions and distribution scope."""

    def __init__(
        self,
        extensions_dir: Path | str | None = None,
        *,
        db_path: Path | str | None = None,
        storage: SQLiteStorage | None = None,
    ):
        self._dir = Path(extensions_dir) if extensions_dir is not None else (get_data_dir() / "extensions")
        self._dir.mkdir(parents=True, exist_ok=True)
        self._storage = storage or SQLiteStorage(resolve_db_path(db_path))
        self._init_schema()

    @property
    def extensions_dir(self) -> Path:
        return self._dir

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def _init_schema(self) -> None:
        with self._storage.write_transaction() as conn:
            for stmt in _EXTENSIONS_SCHEMA_SQL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)

    def list(self) -> list[ExtensionItem]:
        with self._storage.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM extensions ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [_row_to_extension(r) for r in rows]

    def get(self, ext_id: str) -> ExtensionItem | None:
        with self._storage.read_connection() as conn:
            row = conn.execute("SELECT * FROM extensions WHERE id = ?", (ext_id,)).fetchone()
        return _row_to_extension(row) if row else None

    def _install_from_staged_dir(
        self,
        stage_dir: Path,
        *,
        source_type: str,
        fallback_name: str,
        embedded_pubkey_der: bytes | None = None,
        key_seed: str | None = None,
        enabled: bool = True,
        enabled_global: bool = False,
        group_ids: list[str] | None = None,
        profile_ids: list[str] | None = None,
    ) -> ExtensionItem:
        manifest_root = _locate_manifest_root(stage_dir)
        manifest_file = manifest_root / "manifest.json"
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Failed to parse manifest.json: {exc}") from exc
        if not isinstance(manifest, dict):
            raise ValueError("manifest.json must be a JSON object")

        meta = _parse_manifest_metadata(manifest_root, manifest, fallback_name=fallback_name)

        # Preserve existing manifest["key"], or use CRX embedded SPKI, or inject deterministic RSA SPKI
        existing_key = manifest.get("key")
        if isinstance(existing_key, str) and existing_key.strip():
            der_bytes = decode_manifest_key(existing_key)
            manifest_key = base64.b64encode(der_bytes).decode("ascii")
        elif embedded_pubkey_der is not None and _looks_like_rsa_spki_der(embedded_pubkey_der):
            der_bytes = embedded_pubkey_der
            manifest_key = base64.b64encode(der_bytes).decode("ascii")
            manifest["key"] = manifest_key
            manifest_file.write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        else:
            seed_str = (key_seed or meta["name"] or fallback_name or "fpbrowser-ext").strip()
            der_bytes = generate_deterministic_spki_der(seed_str)
            manifest_key = base64.b64encode(der_bytes).decode("ascii")
            manifest["key"] = manifest_key
            manifest_file.write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

        ext_id = compute_extension_id(der_bytes)
        safe_ver = _sanitize_version(meta["version"])
        target_dir = (self._dir / ext_id / safe_ver).resolve()
        if not target_dir.is_relative_to(self._dir.resolve()):
            raise ValueError("Unsafe extension target path")

        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(manifest_root, target_dir)

        now = _now_iso()
        clean_groups = sorted({str(g).strip() for g in (group_ids or []) if str(g).strip()})
        clean_profiles = sorted({str(p).strip() for p in (profile_ids or []) if str(p).strip()})

        with self._storage.write_transaction() as conn:
            prev_row = conn.execute("SELECT created_at FROM extensions WHERE id = ?", (ext_id,)).fetchone()
            created_at = prev_row["created_at"] if prev_row else now

            item = ExtensionItem(
                id=ext_id,
                name=meta["name"],
                version=meta["version"],
                description=meta["description"],
                manifest_version=meta["manifest_version"],
                permissions=meta["permissions"],
                host_permissions=meta["host_permissions"],
                icon=meta["icon"],
                path=str(target_dir),
                manifest_key=manifest_key,
                source_type=source_type,
                enabled=bool(enabled),
                enabled_global=bool(enabled_global),
                group_ids=clean_groups,
                profile_ids=clean_profiles,
                created_at=created_at,
                updated_at=now,
            )

            conn.execute(
                """
                INSERT INTO extensions (
                    id, name, version, description, manifest_version,
                    permissions_json, host_permissions_json, icon, path, manifest_key,
                    source_type, enabled, enabled_global, group_ids_json, profile_ids_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    version = excluded.version,
                    description = excluded.description,
                    manifest_version = excluded.manifest_version,
                    permissions_json = excluded.permissions_json,
                    host_permissions_json = excluded.host_permissions_json,
                    icon = excluded.icon,
                    path = excluded.path,
                    manifest_key = excluded.manifest_key,
                    source_type = excluded.source_type,
                    enabled = excluded.enabled,
                    enabled_global = excluded.enabled_global,
                    group_ids_json = excluded.group_ids_json,
                    profile_ids_json = excluded.profile_ids_json,
                    updated_at = excluded.updated_at
                """,
                (
                    item.id,
                    item.name,
                    item.version,
                    item.description,
                    item.manifest_version,
                    json.dumps(item.permissions, ensure_ascii=False),
                    json.dumps(item.host_permissions, ensure_ascii=False),
                    item.icon,
                    item.path,
                    item.manifest_key,
                    item.source_type,
                    1 if item.enabled else 0,
                    1 if item.enabled_global else 0,
                    json.dumps(item.group_ids, ensure_ascii=False),
                    json.dumps(item.profile_ids, ensure_ascii=False),
                    item.created_at,
                    item.updated_at,
                ),
            )
            return item

    def import_extension_bytes(
        self,
        data: bytes,
        filename: str = "extension.zip",
        *,
        key_seed: str | None = None,
        enabled: bool = True,
        enabled_global: bool = False,
        group_ids: list[str] | None = None,
        profile_ids: list[str] | None = None,
    ) -> ExtensionItem:
        """Import a `.crx` (CRX2/CRX3) or `.zip` extension directly from raw bytes."""
        if not data:
            raise ValueError("Extension payload is empty")

        stem = Path(filename or "extension").stem or "extension"
        lower_name = (filename or "").lower()
        embedded_pubkey: bytes | None = None

        if data[:4] == CRX_MAGIC or lower_name.endswith(".crx"):
            crx_ver, zip_bytes, embedded_pubkey = parse_crx(data)
            source_type = f"crx{crx_ver}"
        elif data[:4] == ZIP_LOCAL_FILE_MAGIC or lower_name.endswith(".zip"):
            zip_bytes = data
            source_type = "zip"
        else:
            raise ValueError(
                f"Unsupported extension archive {filename!r}: expected .crx (Cr24) or .zip (PK)"
            )

        with tempfile.TemporaryDirectory(prefix="fpext_stage_") as tmp:
            stage_dir = Path(tmp) / "unpacked"
            extract_zip_safe(zip_bytes, stage_dir)
            return self._install_from_staged_dir(
                stage_dir,
                source_type=source_type,
                fallback_name=stem,
                embedded_pubkey_der=embedded_pubkey,
                key_seed=key_seed,
                enabled=enabled,
                enabled_global=enabled_global,
                group_ids=group_ids,
                profile_ids=profile_ids,
            )

    def import_extension(
        self,
        source_path: Path | str,
        *,
        key_seed: str | None = None,
        enabled: bool = True,
        enabled_global: bool = False,
        group_ids: list[str] | None = None,
        profile_ids: list[str] | None = None,
    ) -> ExtensionItem:
        """Import an unpacked extension folder, `.zip`, or `.crx` (CRX2/CRX3) from disk."""
        src = Path(source_path).expanduser().resolve()
        if not src.exists():
            raise FileNotFoundError(f"Extension source not found: {src}")

        if src.is_dir():
            with tempfile.TemporaryDirectory(prefix="fpext_stage_") as tmp:
                stage_dir = Path(tmp) / "unpacked"
                shutil.copytree(src, stage_dir)
                return self._install_from_staged_dir(
                    stage_dir,
                    source_type="folder",
                    fallback_name=src.name,
                    key_seed=key_seed,
                    enabled=enabled,
                    enabled_global=enabled_global,
                    group_ids=group_ids,
                    profile_ids=profile_ids,
                )

        if src.is_file():
            raw = src.read_bytes()
            return self.import_extension_bytes(
                raw,
                filename=src.name,
                key_seed=key_seed,
                enabled=enabled,
                enabled_global=enabled_global,
                group_ids=group_ids,
                profile_ids=profile_ids,
            )

        raise ValueError(f"Unsupported extension source: {src}")

    def update(
        self,
        ext_id: str,
        *,
        enabled: bool | None = None,
        enabled_global: bool | None = None,
        group_ids: list[str] | None = None,
        profile_ids: list[str] | None = None,
    ) -> ExtensionItem:
        with self._storage.write_transaction() as conn:
            row = conn.execute("SELECT * FROM extensions WHERE id = ?", (ext_id,)).fetchone()
            if row is None:
                raise KeyError(f"Extension {ext_id!r} not found")
            cur = _row_to_extension(row)
            new_enabled = cur.enabled if enabled is None else bool(enabled)
            new_global = cur.enabled_global if enabled_global is None else bool(enabled_global)
            new_groups = (
                cur.group_ids
                if group_ids is None
                else sorted({str(g).strip() for g in group_ids if str(g).strip()})
            )
            new_profiles = (
                cur.profile_ids
                if profile_ids is None
                else sorted({str(p).strip() for p in profile_ids if str(p).strip()})
            )
            now = _now_iso()
            conn.execute(
                """
                UPDATE extensions
                SET enabled = ?, enabled_global = ?, group_ids_json = ?, profile_ids_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    1 if new_enabled else 0,
                    1 if new_global else 0,
                    json.dumps(new_groups, ensure_ascii=False),
                    json.dumps(new_profiles, ensure_ascii=False),
                    now,
                    ext_id,
                ),
            )
            cur.enabled = new_enabled
            cur.enabled_global = new_global
            cur.group_ids = new_groups
            cur.profile_ids = new_profiles
            cur.updated_at = now
            return cur

    def delete(self, ext_id: str, *, wipe_files: bool = True) -> bool:
        with self._storage.write_transaction() as conn:
            cur = conn.execute("DELETE FROM extensions WHERE id = ?", (ext_id,))
            deleted = (cur.rowcount or 0) > 0
        if not deleted:
            return False
        if wipe_files:
            ext_root = (self._dir / ext_id).resolve()
            if ext_root.is_relative_to(self._dir.resolve()) and ext_root.exists():
                shutil.rmtree(ext_root, ignore_errors=True)
        return True

    def resolve_extensions_for_profile(self, profile: Any) -> list[ExtensionItem]:
        """Return enabled extensions matching *profile* (global, group-bound, or per-profile)."""
        if isinstance(profile, dict):
            pid = str(profile.get("id") or "")
            gid = str(profile.get("group_id") or "")
        else:
            pid = str(getattr(profile, "id", "") or "")
            gid = str(getattr(profile, "group_id", "") or "")

        matched: list[ExtensionItem] = []
        for ext in self.list():
            if not ext.enabled:
                continue
            if not ext.path or not Path(ext.path).is_dir():
                continue
            if ext.enabled_global or (gid and gid in ext.group_ids) or (pid and pid in ext.profile_ids):
                matched.append(ext)
        return matched

    def resolve_paths_for_profile(self, profile: Any) -> list[str]:
        """Merge ``profile.extensions`` with resolved Extension Center paths (deduplicated)."""
        raw_profile_exts = (
            profile.get("extensions", [])
            if isinstance(profile, dict)
            else getattr(profile, "extensions", []) or []
        )
        paths: list[str] = []
        seen: set[str] = set()

        def _add(p: str) -> None:
            s = str(p or "").strip()
            if not s:
                return
            resolved = str(Path(s).resolve())
            norm_key = os.path.normcase(resolved)
            if norm_key not in seen:
                seen.add(norm_key)
                paths.append(resolved)

        for ext_path in raw_profile_exts:
            _add(ext_path)
        for ext in self.resolve_extensions_for_profile(profile):
            _add(ext.path)
        return paths
