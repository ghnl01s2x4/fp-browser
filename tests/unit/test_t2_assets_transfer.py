"""Unit tests for Wave 1 Worker 2: Extensions, Bookmarks, TOTP, Transfer, and Assets Routes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import sqlite3
import struct
import sys
import zipfile
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx
from fpbrowser.bookmarks import (
    WEBKIT_EPOCH_OFFSET_S,
    BookmarkStore,
    build_bookmarks_document,
    chrome_timestamp,
    compute_bookmarks_checksum,
    inject_bookmarks_to_profile_dir,
)
from fpbrowser.extensions import (
    CRX_MAGIC,
    ExtensionStore,
    compute_extension_id,
    generate_deterministic_manifest_key,
    generate_deterministic_spki_der,
    parse_crx,
)
from fpbrowser.plugin_routes import discover_and_register_routes
from fpbrowser.profiles import ProfileStore, parse_cookies_text
from fpbrowser.server import auth_middleware
from fpbrowser.totp import generate_totp, generate_totp_from_bytes, parse_totp_secret
from fpbrowser.transfer import (
    BUNDLE_SECRET_PREFIX,
    CSV_COLUMNS,
    export_profile_bundle,
    export_profile_bundle_bytes,
    export_profiles_csv,
    export_profiles_json,
    format_cookies,
    get_csv_template,
    import_profile_bundle,
    import_profiles_csv,
    import_profiles_json,
)
from fpbrowser.vault import DPAPI_PREFIX, FALLBACK_PREFIX, is_encrypted


# ---------------------------------------------------------------------------
# Synthetic Extension Helpers (ZIP / CRX2 / CRX3)
# ---------------------------------------------------------------------------

def _make_extension_zip(
    manifest: dict[str, Any],
    *,
    extra_files: dict[str, bytes] | None = None,
    wrapper_dir: str = "",
) -> bytes:
    prefix = f"{wrapper_dir.strip('/')}/" if wrapper_dir else ""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}manifest.json", json.dumps(manifest, indent=2).encode("utf-8"))
        zf.writestr(f"{prefix}background.js", b"console.log('fpbrowser ext ready');\n")
        for rel, content in (extra_files or {}).items():
            zf.writestr(f"{prefix}{rel}", content)
    return buf.getvalue()


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _make_crx3(zip_bytes: bytes, *, header_bytes: bytes | None = None, pubkey_der: bytes | None = None) -> bytes:
    if header_bytes is None:
        if pubkey_der is not None:
            # CrxFileHeader.sha256_with_rsa (field 2, wire 2) -> AsymmetricKeyProof.public_key (field 1, wire 2)
            proof = b"\x0a" + _encode_varint(len(pubkey_der)) + pubkey_der
            header_bytes = b"\x12" + _encode_varint(len(proof)) + proof
        else:
            header_bytes = b"\x00" * 16
    return CRX_MAGIC + struct.pack("<II", 3, len(header_bytes)) + header_bytes + zip_bytes


def _make_crx2(zip_bytes: bytes, *, pubkey_der: bytes | None = None, signature: bytes = b"SIG12345") -> bytes:
    pub = pubkey_der if pubkey_der is not None else b"DUMMYPUB"
    return CRX_MAGIC + struct.pack("<III", 2, len(pub), len(signature)) + pub + signature + zip_bytes


# ---------------------------------------------------------------------------
# 1. Extension Center Tests (CRX3 / CRX2 / ZIP / Folder / Deterministic ID / Scope)
# ---------------------------------------------------------------------------

def test_deterministic_spki_der_and_extension_id():
    der1 = generate_deterministic_spki_der("Demo Wallet Extension")
    der2 = generate_deterministic_spki_der("Demo Wallet Extension")
    der_other = generate_deterministic_spki_der("Other Extension")

    assert der1 == der2
    assert der1 != der_other
    # Standard 2048-bit RSA SubjectPublicKeyInfo DER is exactly 294 bytes
    assert len(der1) == 294
    assert der1[0] == 0x30  # ASN.1 SEQUENCE
    # Contains OID 1.2.840.113549.1.1.1 (rsaEncryption) + NULL
    assert bytes.fromhex("300d06092a864886f70d0101010500") in der1[:32]

    key_b64 = generate_deterministic_manifest_key("Demo Wallet Extension")
    assert base64.b64decode(key_b64) == der1

    ext_id = compute_extension_id(der1)
    assert ext_id == compute_extension_id(key_b64)
    assert len(ext_id) == 32
    assert all("a" <= ch <= "p" for ch in ext_id)

    # Independent verification against Chromium's sha256[:32] hex->a..p mapping
    expected = hashlib.sha256(der1).hexdigest()[:32].translate(
        str.maketrans("0123456789abcdef", "abcdefghijklmnop")
    )
    assert ext_id == expected


def test_crx3_crx2_parsing_and_error_handling():
    zip_bytes = _make_extension_zip({"manifest_version": 3, "name": "CRX Test", "version": "1.2.3"})
    pubkey = generate_deterministic_spki_der("CRX3 Embedded Key")

    # CRX3 with embedded protobuf RSA SPKI
    crx3_blob = _make_crx3(zip_bytes, pubkey_der=pubkey)
    ver, extracted_zip, extracted_pub = parse_crx(crx3_blob)
    assert ver == 3
    assert extracted_zip == zip_bytes
    assert extracted_pub == pubkey

    # CRX3 with opaque header bytes
    crx3_plain = _make_crx3(zip_bytes, header_bytes=b"\x01\x02\x03\x04")
    ver2, extracted_zip2, extracted_pub2 = parse_crx(crx3_plain)
    assert ver2 == 3
    assert extracted_zip2 == zip_bytes
    assert extracted_pub2 is None

    # CRX2 with embedded RSA SPKI
    crx2_blob = _make_crx2(zip_bytes, pubkey_der=pubkey)
    ver3, extracted_zip3, extracted_pub3 = parse_crx(crx2_blob)
    assert ver3 == 2
    assert extracted_zip3 == zip_bytes
    assert extracted_pub3 == pubkey

    # Invalid magic / version / truncated / non-zip payload
    with pytest.raises(ValueError, match="Cr24"):
        parse_crx(b"BAD!" + b"\x00" * 20)
    with pytest.raises(ValueError, match="Unsupported CRX version"):
        parse_crx(CRX_MAGIC + struct.pack("<II", 99, 0) + zip_bytes)
    with pytest.raises(ValueError, match="PK"):
        parse_crx(CRX_MAGIC + struct.pack("<II", 3, 4) + b"1234NOTAZIP")


def test_extension_import_crx3_zip_folder_deterministic_and_zipslip(tmp_path: Path):
    store_a = ExtensionStore(
        extensions_dir=tmp_path / "machine_a" / "extensions",
        db_path=tmp_path / "machine_a" / "fpbrowser.db",
    )
    store_b = ExtensionStore(
        extensions_dir=tmp_path / "machine_b" / "extensions",
        db_path=tmp_path / "machine_b" / "fpbrowser.db",
    )

    manifest = {
        "manifest_version": 3,
        "name": "__MSG_extName__",
        "description": "__MSG_extDesc__",
        "default_locale": "en",
        "version": "2.4.1",
        "permissions": ["storage", "cookies"],
        "host_permissions": ["https://*/*"],
        "icons": {"48": "icons/icon48.png", "128": "icons/icon128.png"},
    }
    messages = json.dumps({
        "extName": {"message": "Phantom Guard"},
        "extDesc": {"message": "Stealth helper extension"},
    }).encode("utf-8")

    # 1. Import synthetic CRX3 (without key in manifest -> deterministic key injected)
    zip_bytes = _make_extension_zip(
        manifest,
        extra_files={"_locales/en/messages.json": messages, "icons/icon128.png": b"\x89PNG\r\n\x1a\n"},
    )
    crx3_path = tmp_path / "phantom.crx"
    crx3_path.write_bytes(_make_crx3(zip_bytes))

    ext_a = store_a.import_extension(crx3_path, enabled_global=True)
    ext_b = store_b.import_extension(crx3_path)

    # Identical deterministic ext_id and injected key across two independent machines
    assert ext_a.id == ext_b.id
    assert ext_a.manifest_key == ext_b.manifest_key
    assert ext_a.name == "Phantom Guard"
    assert ext_a.description == "Stealth helper extension"
    assert ext_a.version == "2.4.1"
    assert ext_a.permissions == ["storage", "cookies"]
    assert ext_a.host_permissions == ["https://*/*"]
    assert ext_a.icon == "icons/icon128.png"
    assert ext_a.source_type == "crx3"

    # Unpacked under data/extensions/<ext_id>/<version>/ with injected "key" in manifest.json
    unpacked = Path(ext_a.path)
    assert unpacked == (tmp_path / "machine_a" / "extensions" / ext_a.id / "2.4.1").resolve()
    on_disk_manifest = json.loads((unpacked / "manifest.json").read_text(encoding="utf-8"))
    assert on_disk_manifest["key"] == ext_a.manifest_key
    assert compute_extension_id(on_disk_manifest["key"]) == ext_a.id

    # 2. Import ZIP with 1-level wrapper directory
    wrapped_zip = tmp_path / "wrapped.zip"
    wrapped_zip.write_bytes(
        _make_extension_zip(
            {"manifest_version": 3, "name": "Wrapped Helper", "version": "1.0.0"},
            wrapper_dir="wrapped-ext-1.0.0",
        )
    )
    ext_zip = store_a.import_extension(wrapped_zip, group_ids=["g-us"])
    assert ext_zip.name == "Wrapped Helper"
    assert ext_zip.source_type == "zip"
    assert (Path(ext_zip.path) / "manifest.json").is_file()

    # 3. Import unpacked folder with explicit pre-existing manifest["key"]
    fixed_key = generate_deterministic_manifest_key("Fixed Preexisting Key")
    folder_src = tmp_path / "unpacked_src"
    folder_src.mkdir()
    (folder_src / "manifest.json").write_text(
        json.dumps({"manifest_version": 3, "name": "Folder Ext", "version": "0.9", "key": fixed_key}),
        encoding="utf-8",
    )
    ext_folder = store_a.import_extension(folder_src, profile_ids=["p-alpha"])
    assert ext_folder.id == compute_extension_id(fixed_key)
    assert ext_folder.source_type == "folder"

    # 4. Scope resolution (global / group / profile / disabled / dedup with profile.extensions)
    prof_alpha = {"id": "p-alpha", "group_id": "g-us", "extensions": [ext_a.path, str(tmp_path / "custom_ext")]}
    resolved_alpha = store_a.resolve_extensions_for_profile(prof_alpha)
    assert {e.id for e in resolved_alpha} == {ext_a.id, ext_zip.id, ext_folder.id}

    paths_alpha = store_a.resolve_paths_for_profile(prof_alpha)
    assert len(paths_alpha) == 4  # custom_ext + 3 unique (ext_a deduplicated)
    assert str((tmp_path / "custom_ext").resolve()) in paths_alpha

    # Disable global ext -> excluded
    store_a.update(ext_a.id, enabled=False)
    prof_other = {"id": "p-other", "group_id": "default", "extensions": []}
    assert store_a.resolve_extensions_for_profile(prof_other) == []

    # 5. Zip-Slip traversal must be rejected
    evil_buf = io.BytesIO()
    with zipfile.ZipFile(evil_buf, "w") as zf:
        zf.writestr("../../escaped.txt", b"pwned")
        zf.writestr("manifest.json", b'{"manifest_version":3,"name":"Evil","version":"1.0"}')
    with pytest.raises(ValueError, match="Zip Slip|Unsafe"):
        store_a.import_extension_bytes(evil_buf.getvalue(), filename="evil.zip")


# ---------------------------------------------------------------------------
# 2. Safe Chromium Bookmarks Encoder & MD5 Checksum Tests
# ---------------------------------------------------------------------------

def test_bookmarks_chrome_timestamp_and_exact_md5_checksum():
    assert chrome_timestamp(0) == str(WEBKIT_EPOCH_OFFSET_S * 1_000_000)
    assert chrome_timestamp(1700000000) == str((1700000000 + WEBKIT_EPOCH_OFFSET_S) * 1_000_000)

    items = [
        {"title": "Google", "url": "https://www.google.com/", "folder": ""},
        {"title": "跨境店铺后台", "url": "https://seller.example.com/", "folder": "运营工具/常用"},
    ]
    doc = build_bookmarks_document(items, merge=False, timestamp_s=1700000000)

    assert doc["version"] == 1
    assert set(doc["roots"].keys()) == {"bookmark_bar", "other", "synced"}
    assert doc["roots"]["bookmark_bar"]["date_added"] == chrome_timestamp(1700000000)

    # Independently recompute Chromium BookmarkCodec MD5 from scratch
    md5 = hashlib.md5()

    def _manual_walk(node: dict[str, Any]) -> None:
        md5.update(str(node["id"]).encode("utf-8"))
        md5.update(str(node["name"]).encode("utf-16-le"))
        if node["type"] == "url":
            md5.update(b"url")
            md5.update(str(node["url"]).encode("utf-8"))
        else:
            md5.update(b"folder")
            for ch in node["children"]:
                _manual_walk(ch)

    for rk in ("bookmark_bar", "other", "synced"):
        _manual_walk(doc["roots"][rk])

    expected_md5 = md5.hexdigest()
    assert doc["checksum"] == expected_md5
    assert compute_bookmarks_checksum(doc) == expected_md5
    assert len(expected_md5) == 32


def test_bookmarks_safe_offline_injection_and_merge(tmp_fp_home: Path, tmp_db_path: Path):
    bm_store = BookmarkStore(db_path=tmp_db_path)
    tpl = bm_store.create(
        name="Ops Pack",
        items=[
            {"title": "Dashboard", "url": "https://dash.example.com", "folder": "Ops"},
            {"title": "Docs", "url": "https://docs.example.com", "folder": ""},
        ],
    )
    assert len(bm_store.list()) == 1

    ud = tmp_fp_home / "data" / "profiles" / "p-bm1"
    ud.mkdir(parents=True, exist_ok=True)

    # Must refuse write while profile is running
    with pytest.raises(RuntimeError, match="Stop profile before injecting bookmarks"):
        inject_bookmarks_to_profile_dir(ud, tpl.items, is_running=True)
    assert not (ud / "Default" / "Bookmarks").exists()

    # Stopped profile succeeds
    res1 = bm_store.apply_to_profile(tpl.id, ud, is_running=False, merge=True)
    bm_file = Path(res1["path"])
    assert bm_file.is_file()
    doc1 = json.loads(bm_file.read_text(encoding="utf-8"))
    assert doc1["checksum"] == compute_bookmarks_checksum(doc1)

    # Second merge adds new bookmark without duplicating existing URL or colliding IDs
    res2 = inject_bookmarks_to_profile_dir(
        ud,
        [
            {"title": "Dashboard Updated", "url": "https://dash.example.com", "folder": "Ops"},
            {"title": "Billing", "url": "https://billing.example.com", "folder": "Ops"},
        ],
        is_running=False,
        merge=True,
    )
    assert res2["merged"] is True
    doc2 = json.loads(bm_file.read_text(encoding="utf-8"))
    assert doc2["checksum"] == compute_bookmarks_checksum(doc2)

    bar_children = doc2["roots"]["bookmark_bar"]["children"]
    ops_folder = next(c for c in bar_children if c["type"] == "folder" and c["name"] == "Ops")
    assert len(ops_folder["children"]) == 2
    assert {c["url"]: c["name"] for c in ops_folder["children"]} == {
        "https://dash.example.com": "Dashboard Updated",
        "https://billing.example.com": "Billing",
    }

    # Verify all node IDs across the entire tree are unique
    seen_ids: list[str] = []

    def _collect_ids(node: dict[str, Any]) -> None:
        seen_ids.append(node["id"])
        for ch in node.get("children", []):
            _collect_ids(ch)

    for rk in ("bookmark_bar", "other", "synced"):
        _collect_ids(doc2["roots"][rk])
    assert len(seen_ids) == len(set(seen_ids))


# ---------------------------------------------------------------------------
# 3. Pure-Python RFC 6238 TOTP Tests
# ---------------------------------------------------------------------------

def test_totp_rfc6238_official_vectors():
    # RFC 6238 Appendix B test secrets
    secret_sha1_b32 = base64.b32encode(b"12345678901234567890").decode("ascii")
    secret_sha256_raw = b"12345678901234567890123456789012"
    secret_sha512_raw = b"1234567890123456789012345678901234567890123456789012345678901234"

    vectors = [
        # (timestamp, sha1_8d, sha256_8d, sha512_8d)
        (59, "94287082", "46119246", "90693936"),
        (1111111109, "07081804", "68084774", "25091201"),
        (1111111111, "14050471", "67062674", "99943326"),
        (1234567890, "89005924", "91819424", "93441116"),
        (2000000000, "69279037", "90698825", "38618901"),
        (20000000000, "65353130", "77737706", "47863826"),
    ]
    for ts, exp1, exp256, exp512 in vectors:
        r1 = generate_totp(secret_sha1_b32, timestamp=ts, period=30, digits=8, algorithm="SHA1")
        assert r1["code"] == exp1
        assert r1["period"] == 30
        assert 1 <= r1["remaining_s"] <= 30

        r256 = generate_totp_from_bytes(secret_sha256_raw, timestamp=ts, period=30, digits=8, algorithm="SHA256")
        assert r256["code"] == exp256

        r512 = generate_totp_from_bytes(secret_sha512_raw, timestamp=ts, period=30, digits=8, algorithm="SHA512")
        assert r512["code"] == exp512


def test_totp_otpauth_uri_and_base32_normalization():
    # Spaces, dashes, lowercase, unpadded Base32
    r_raw = generate_totp("gezd-gnbv gy3t qojq gezd gnbv gy3t qojq", timestamp=59, digits=8)
    assert r_raw["code"] == "94287082"
    assert r_raw["remaining_s"] == 1  # 30 - (59 % 30) = 1

    r_boundary = generate_totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", timestamp=60, digits=6)
    assert r_boundary["remaining_s"] == 30

    uri = (
        "otpauth://totp/Acme%3Aalice%40example.com"
        "?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&issuer=Acme&algorithm=SHA1&digits=8&period=30"
    )
    parsed = parse_totp_secret(uri)
    assert parsed["issuer"] == "Acme"
    assert parsed["label"] == "Acme:alice@example.com"
    assert parsed["digits"] == 8
    assert parsed["period"] == 30

    r_uri = generate_totp(uri, timestamp=1234567890)
    assert r_uri["code"] == "89005924"
    assert r_uri["issuer"] == "Acme"

    with pytest.raises(ValueError):
        generate_totp("otpauth://hotp/test?secret=JBSWY3DPEHPK3PXP")
    with pytest.raises(ValueError):
        generate_totp("!!!not-base32!!!")


# ---------------------------------------------------------------------------
# 4. Transfer Tests (Cookies 3-Format / CSV / JSON / Portable ZIP Bundle)
# ---------------------------------------------------------------------------

def test_cookie_exporter_three_formats_roundtrip():
    cookies = [
        {
            "name": "session_id",
            "value": "abc123xyz",
            "domain": ".example.com",
            "path": "/",
            "expires": 1893456000,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        },
        {
            "name": "theme",
            "value": "dark",
            "domain": "app.example.com",
            "path": "/dash",
            "expires": 0,
            "secure": False,
        },
    ]

    # 1. JSON
    as_json = format_cookies(cookies, fmt="json")
    parsed_json = parse_cookies_text(as_json)
    assert len(parsed_json) == 2
    assert parsed_json[0]["name"] == "session_id"
    assert parsed_json[0]["secure"] is True

    # 2. Netscape TSV
    as_netscape = format_cookies(cookies, fmt="netscape")
    assert as_netscape.startswith("# Netscape HTTP Cookie File")
    assert ".example.com\tTRUE\t/\tTRUE\t1893456000\tsession_id\tabc123xyz" in as_netscape
    assert "app.example.com\tFALSE\t/dash\tFALSE\t0\ttheme\tdark" in as_netscape
    parsed_netscape = parse_cookies_text(as_netscape)
    assert len(parsed_netscape) == 2
    assert parsed_netscape[0]["value"] == "abc123xyz"

    # 3. Header
    as_header = format_cookies(cookies, fmt="header")
    assert as_header == "session_id=abc123xyz; theme=dark"
    parsed_header = parse_cookies_text(as_header, default_domain="example.com")
    assert len(parsed_header) == 2
    assert parsed_header[1]["value"] == "dark"

    with pytest.raises(ValueError):
        format_cookies(cookies, fmt="xml")


def test_csv_and_json_profile_roundtrip(tmp_path: Path):
    src_store = ProfileStore(
        store_file=tmp_path / "src" / "profiles.json",
        profiles_dir=tmp_path / "src" / "profiles",
    )
    p1 = src_store.create(
        name="Shop-US-01",
        profile_id="p-shop-01",
        platform="windows",
        locale="en-US",
        timezone="America/New_York",
        proxy="socks5://u:p@127.0.0.1:1080",
        geoip=True,
        site_url="https://shop.example.com",
        account_user="seller1@example.com",
        account_pass="TopSecret!99",
        totp_secret="JBSWY3DPEHPK3PXP",
        startup_urls=["https://shop.example.com", "https://mail.example.com"],
        tags=["us", "vip"],
        notes="Main US account",
    )

    tpl = get_csv_template()
    assert tpl.splitlines()[0] == ",".join(CSV_COLUMNS)

    # CSV round-trip into clean store
    csv_text = export_profiles_csv([p1], include_secrets=True)
    dst_csv_store = ProfileStore(
        store_file=tmp_path / "dst_csv" / "profiles.json",
        profiles_dir=tmp_path / "dst_csv" / "profiles",
    )
    res_csv = import_profiles_csv(dst_csv_store, csv_text)
    assert res_csv["imported"] == 1
    assert res_csv["errors"] == []

    imported = dst_csv_store.get("p-shop-01")
    assert imported is not None
    assert imported.name == "Shop-US-01"
    assert imported.geoip is True
    assert imported.account_pass == "TopSecret!99"
    assert imported.totp_secret == "JBSWY3DPEHPK3PXP"
    assert imported.tags == ["us", "vip"]
    assert imported.startup_urls == ["https://shop.example.com", "https://mail.example.com"]

    # Verify vault re-encryption at rest in destination SQLite
    with sqlite3.connect(str(dst_csv_store.db_path)) as conn:
        row = conn.execute(
            "SELECT account_pass, totp_secret FROM profiles WHERE id = ?",
            ("p-shop-01",),
        ).fetchone()
    expected_prefix = DPAPI_PREFIX if sys.platform == "win32" else FALLBACK_PREFIX
    assert row[0].startswith(expected_prefix)
    assert row[1].startswith(expected_prefix)
    assert "TopSecret!99" not in row[0]

    # JSON round-trip (with include_secrets=False)
    json_no_sec = export_profiles_json([p1], include_secrets=False)
    dst_json_store = ProfileStore(
        store_file=tmp_path / "dst_json" / "profiles.json",
        profiles_dir=tmp_path / "dst_json" / "profiles",
    )
    res_json = import_profiles_json(dst_json_store, json_no_sec)
    assert res_json["imported"] == 1
    p_no_sec = dst_json_store.get("p-shop-01")
    assert p_no_sec is not None
    assert p_no_sec.account_pass == ""
    assert p_no_sec.totp_secret == ""


def test_portable_zip_bundle_roundtrip_cache_skip_and_password(tmp_path: Path):
    src_store = ProfileStore(
        store_file=tmp_path / "src_b" / "profiles.json",
        profiles_dir=tmp_path / "src_b" / "profiles",
    )
    prof = src_store.create(
        name="Bundle-Env",
        profile_id="p-bundle-1",
        account_user="alice@example.com",
        account_pass="VaultPass#2026",
        totp_secret="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
    )
    ud = src_store.user_data_dir(prof.id)

    # Seed important storage files AND heavy cache/lock files that must be skipped
    (ud / "Default" / "Network").mkdir(parents=True, exist_ok=True)
    (ud / "Default" / "Network" / "Cookies").write_bytes(b"SQLITE_COOKIES_DATA")
    (ud / "Default" / "Local Storage" / "leveldb").mkdir(parents=True, exist_ok=True)
    (ud / "Default" / "Local Storage" / "leveldb" / "000001.ldb").write_bytes(b"LEVELDB_STATE")
    (ud / "Default" / "Preferences").write_text('{"profile":{"name":"Default"}}', encoding="utf-8")

    # Heavy cache directories and lock files to skip
    (ud / "Default" / "Cache").mkdir(parents=True, exist_ok=True)
    (ud / "Default" / "Cache" / "f_000001").write_bytes(b"X" * 4096)
    (ud / "Default" / "Code Cache" / "js").mkdir(parents=True, exist_ok=True)
    (ud / "Default" / "Code Cache" / "js" / "blob").write_bytes(b"Y" * 4096)
    (ud / "Default" / "GPUCache").mkdir(parents=True, exist_ok=True)
    (ud / "Default" / "GPUCache" / "data_0").write_bytes(b"Z" * 1024)
    (ud / "GrShaderCache").mkdir(parents=True, exist_ok=True)
    (ud / "GrShaderCache" / "shader").write_bytes(b"S" * 1024)
    (ud / "SingletonLock").write_text("locked", encoding="utf-8")

    # 1. Password-protected portable bundle export
    bundle_bytes = export_profile_bundle_bytes(
        src_store,
        [prof.id],
        include_storage=True,
        portable=True,
        password="bundle-secret-password",
    )

    with zipfile.ZipFile(io.BytesIO(bundle_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "bundle_manifest.json" in names
        assert f"profiles/{prof.id}/Default/Network/Cookies" in names
        assert f"profiles/{prof.id}/Default/Local Storage/leveldb/000001.ldb" in names
        assert f"profiles/{prof.id}/Default/Preferences" in names
        # Heavy caches and locks must NOT be in archive
        assert not any("/Cache/" in n or "/Code Cache/" in n or "/GPUCache/" in n for n in names)
        assert not any("GrShaderCache" in n or "SingletonLock" in n for n in names)

        manifest = json.loads(zf.read("bundle_manifest.json").decode("utf-8"))
        assert manifest["password_protected"] is True
        enc_pass = manifest["profiles"][0]["account_pass"]
        assert enc_pass.startswith(BUNDLE_SECRET_PREFIX)
        assert "VaultPass#2026" not in enc_pass

    # 2. Import with wrong or missing password must fail cleanly
    dst_store = ProfileStore(
        store_file=tmp_path / "dst_b" / "profiles.json",
        profiles_dir=tmp_path / "dst_b" / "profiles",
    )
    with pytest.raises(ValueError, match="password"):
        import_profile_bundle(dst_store, bundle_bytes)
    with pytest.raises(ValueError, match="Incorrect bundle password"):
        import_profile_bundle(dst_store, bundle_bytes, password="wrong-password")
    assert dst_store.count() == 0

    # 3. Import with correct password restores profile, storage, and re-encrypts vault secrets
    imp = import_profile_bundle(dst_store, bundle_bytes, password="bundle-secret-password")
    assert imp["imported"] == 1
    assert imp["restored_files"] == 3

    restored = dst_store.get(prof.id)
    assert restored is not None
    assert restored.account_pass == "VaultPass#2026"
    assert restored.totp_secret == "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"

    dst_ud = dst_store.user_data_dir(restored.id)
    assert (dst_ud / "Default" / "Network" / "Cookies").read_bytes() == b"SQLITE_COOKIES_DATA"
    assert (dst_ud / "Default" / "Local Storage" / "leveldb" / "000001.ldb").read_bytes() == b"LEVELDB_STATE"

    with sqlite3.connect(str(dst_store.db_path)) as conn:
        raw_row = conn.execute(
            "SELECT account_pass, totp_secret FROM profiles WHERE id = ?",
            (restored.id,),
        ).fetchone()
    assert is_encrypted(raw_row[0])
    assert is_encrypted(raw_row[1])
    assert "VaultPass#2026" not in raw_row[0]

    # 4. File-based export_profile_bundle
    out_zip = tmp_path / "out" / "portable.zip"
    saved = export_profile_bundle(src_store, [prof.id], output_path=out_zip)
    assert saved == out_zip
    assert out_zip.is_file()

    # 5. Zip-Slip traversal inside a malicious bundle archive must be rejected
    evil_bundle = io.BytesIO()
    with zipfile.ZipFile(evil_bundle, "w") as zf:
        zf.writestr(
            "bundle_manifest.json",
            json.dumps({
                "format": "fpbrowser-bundle",
                "version": 1,
                "profiles": [{"id": "p-evil", "name": "Evil"}],
            }).encode("utf-8"),
        )
        zf.writestr("profiles/p-evil/../../escaped.txt", b"nope")
    with pytest.raises(ValueError, match="Unsafe|Zip Slip"):
        import_profile_bundle(dst_store, evil_bundle.getvalue())


# ---------------------------------------------------------------------------
# 5. aiohttp Routes Integration Tests (fpbrowser/routes_assets.py)
# ---------------------------------------------------------------------------

class _StubBrowserManager:
    """Minimal BrowserManager stub for isolated HTTP route testing without launching Chromium."""

    def __init__(self, store: ProfileStore):
        self.store = store
        self.running_ids: set[str] = set()
        self.fake_cookies: dict[str, list[dict[str, Any]]] = {}

    def get_running(self, profile_id: str) -> dict[str, Any] | None:
        return {"profile_id": profile_id} if profile_id in self.running_ids else None

    async def get_cookies(self, profile_id: str, urls: list[str] | None = None) -> list[dict[str, Any]]:
        return list(self.fake_cookies.get(profile_id, []))


def test_routes_assets_full_http_contract(tmp_fp_home: Path, tmp_path: Path):
    store = ProfileStore(
        store_file=tmp_fp_home / "data" / "profiles.json",
        profiles_dir=tmp_fp_home / "data" / "profiles",
    )
    mgr = _StubBrowserManager(store)

    p_stopped = store.create(
        name="Stopped-Profile",
        profile_id="p-stop",
        totp_secret="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
        account_pass="HttpPass123!",
    )
    p_running = store.create(name="Running-Profile", profile_id="p-run")
    mgr.running_ids.add(p_running.id)
    mgr.fake_cookies[p_stopped.id] = [
        {
            "name": "sid",
            "value": "tok_999",
            "domain": ".example.com",
            "path": "/",
            "expires": 1893456000,
            "secure": True,
        }
    ]
    # Add a storage file for bundle export test
    ud = store.user_data_dir(p_stopped.id)
    (ud / "Default").mkdir(parents=True, exist_ok=True)
    (ud / "Default" / "Preferences").write_text('{"ok":true}', encoding="utf-8")

    # Build synthetic CRX3 file for multipart upload & JSON path import
    crx_bytes = _make_crx3(
        _make_extension_zip({"manifest_version": 3, "name": "Route Ext", "version": "1.5.0"})
    )
    crx_file = tmp_path / "route_ext.crx"
    crx_file.write_bytes(crx_bytes)

    async def _run() -> None:
        app = web.Application(middlewares=[auth_middleware])
        app[ctx.MANAGER_KEY] = mgr
        report = discover_and_register_routes(
            app,
            modules=["fpbrowser.routes_assets"],
            strict=True,
        )
        assert report["registered"] == ["fpbrowser.routes_assets"]
        assert report["failed"] == []

        async with TestClient(TestServer(app)) as client:
            # --- Extensions: multipart upload ---
            form = aiohttp.FormData()
            form.add_field("file", crx_bytes, filename="route_ext.crx", content_type="application/octet-stream")
            form.add_field("enabled_global", "true")
            form.add_field("group_ids", '["default"]')
            resp = await client.post("/extensions/import", data=form)
            assert resp.status == 201
            ext_data = await resp.json()
            ext_id = ext_data["id"]
            assert len(ext_id) == 32
            assert ext_data["enabled_global"] is True
            assert ext_data["source_type"] == "crx3"

            # Extensions: list, patch, delete
            resp = await client.get("/extensions")
            assert resp.status == 200
            assert len((await resp.json())["extensions"]) == 1

            resp = await client.patch(
                f"/extensions/{ext_id}",
                json={"enabled_global": False, "profile_ids": [p_stopped.id]},
            )
            assert resp.status == 200
            patched = await resp.json()
            assert patched["enabled_global"] is False
            assert patched["profile_ids"] == [p_stopped.id]

            # JSON source_path import
            resp = await client.post(
                "/extensions/import",
                json={"source_path": str(crx_file), "enabled_global": True},
            )
            assert resp.status == 201

            resp = await client.delete(f"/extensions/{ext_id}")
            assert resp.status == 200
            assert (await resp.json())["deleted"] == ext_id

            # --- Bookmarks CRUD + Batch Apply (stopped succeeds, running skipped) ---
            resp = await client.post(
                "/bookmarks",
                json={
                    "name": "Default Links",
                    "items": [{"title": "Example", "url": "https://example.com", "folder": "Work"}],
                },
            )
            assert resp.status == 201
            bm_tpl = await resp.json()
            bm_id = bm_tpl["id"]

            resp = await client.get("/bookmarks")
            assert resp.status == 200
            bm_list = await resp.json()
            assert len(bm_list["bookmarks"]) == 1

            resp = await client.patch(f"/bookmarks/{bm_id}", json={"name": "Updated Links"})
            assert resp.status == 200
            assert (await resp.json())["name"] == "Updated Links"

            resp = await client.post(
                "/bookmarks/apply",
                json={"template_id": bm_id, "profile_ids": [p_stopped.id, p_running.id], "merge": True},
            )
            assert resp.status == 200
            apply_res = await resp.json()
            assert apply_res["applied"] == 1
            assert apply_res["skipped"] == 1
            by_pid = {r["profile_id"]: r for r in apply_res["results"]}
            assert by_pid[p_stopped.id]["ok"] is True
            assert by_pid[p_running.id]["skipped"] is True

            resp = await client.delete(f"/bookmarks/{bm_id}")
            assert resp.status == 200

            # --- TOTP ---
            resp = await client.get(f"/profiles/{p_stopped.id}/totp")
            assert resp.status == 200
            totp_data = await resp.json()
            assert len(totp_data["code"]) == 6
            assert totp_data["period"] == 30
            assert 1 <= totp_data["remaining_s"] <= 30

            resp = await client.post("/totp/generate", json={"secret": "JBSWY3DPEHPK3PXP"})
            assert resp.status == 200
            gen_data = await resp.json()
            assert len(gen_data["code"]) == 6

            # --- Cookies 3-Format Export ---
            for fmt in ("json", "netscape", "header"):
                resp = await client.post(
                    f"/profiles/{p_stopped.id}/cookies/export",
                    json={"format": fmt, "urls": None},
                )
                assert resp.status == 200
                ck_data = await resp.json()
                assert ck_data["format"] == fmt
                assert ck_data["count"] == 1
                assert "tok_999" in ck_data["text"]

            # --- Transfer CSV / JSON ---
            resp = await client.get("/transfer/profiles/template.csv")
            assert resp.status == 200
            assert "text/csv" in resp.headers["Content-Type"]
            assert "account_user" in await resp.text()

            resp = await client.get(f"/transfer/profiles/export?format=csv&ids={p_stopped.id}")
            assert resp.status == 200
            exported_csv = await resp.text()
            assert "Stopped-Profile" in exported_csv

            resp = await client.get(f"/transfer/profiles/export?format=json&ids={p_stopped.id}")
            assert resp.status == 200
            exported_json = await resp.json()
            assert exported_json["count"] == 1

            resp = await client.post(
                "/transfer/profiles/import",
                json={"format": "csv", "text": exported_csv, "group_id": "default"},
            )
            assert resp.status == 201
            assert (await resp.json())["imported"] == 1

            # --- Transfer Portable Bundle Export (binary zip) & Multipart Import ---
            resp = await client.post(
                "/transfer/bundle/export",
                json={"profile_ids": [p_stopped.id], "include_storage": True},
            )
            assert resp.status == 200
            assert "application/zip" in resp.headers["Content-Type"]
            zip_payload = await resp.read()
            assert zip_payload[:4] == b"PK\x03\x04"

            # Delete original profile, then re-import from multipart bundle upload
            store.delete(p_stopped.id, wipe_data=True)
            assert store.get(p_stopped.id) is None

            bform = aiohttp.FormData()
            bform.add_field("file", zip_payload, filename="bundle.zip", content_type="application/zip")
            resp = await client.post("/transfer/bundle/import", data=bform)
            assert resp.status == 201
            bimp = await resp.json()
            assert bimp["imported"] == 1
            assert bimp["restored_files"] >= 1
            restored_prof = store.get(p_stopped.id)
            assert restored_prof is not None
            assert restored_prof.account_pass == "HttpPass123!"

            # Bundle export to local output_path & JSON zip_path import
            disk_zip = tmp_path / "exported_disk.zip"
            resp = await client.post(
                "/transfer/bundle/export",
                json={"profile_ids": [p_stopped.id], "output_path": str(disk_zip)},
            )
            assert resp.status == 200
            exp_disk = await resp.json()
            assert exp_disk["profile_count"] == 1
            assert disk_zip.is_file()

            store.delete(p_stopped.id, wipe_data=True)
            resp = await client.post(
                "/transfer/bundle/import",
                json={"zip_path": str(disk_zip)},
            )
            assert resp.status == 201
            assert (await resp.json())["imported"] == 1
            assert store.get(p_stopped.id) is not None

    asyncio.run(_run())
