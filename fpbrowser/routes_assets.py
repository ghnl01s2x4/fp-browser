"""aiohttp plugin route module for Extensions, Bookmarks, TOTP, Cookie Export, and Transfer.

Exposes ``register_routes(app: aiohttp.web.Application) -> None`` for automatic
discovery by ``fpbrowser.plugin_routes.RouteRegistrar``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from aiohttp import web

from . import context as ctx
from .bookmarks import BookmarkStore
from .extensions import ExtensionStore
from .profiles import DEFAULT_GROUP_ID
from .server import _int_param, _json_body
from .totp import generate_totp
from .transfer import (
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

MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB

_ASSETS_STATE_KEY: web.AppKey[dict[str, Any]] = web.AppKey("fpbrowser_assets_state", dict)


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------

def _get_state(app: web.Application) -> dict[str, Any]:
    state = app.get(_ASSETS_STATE_KEY)
    if state is None:
        return {}
    return state


def _get_ext_store(app: web.Application) -> ExtensionStore:
    explicit = ctx.lookup(app, ctx.EXTENSION_STORE_KEY, "extension_store")
    if isinstance(explicit, ExtensionStore):
        return explicit
    state = _get_state(app)
    store = state.get("extension_store")
    if store is None:
        mgr = ctx.lookup(app, ctx.MANAGER_KEY, "manager")
        if mgr is not None:
            data_dir = mgr.store.db_path.parent
            store = ExtensionStore(
                extensions_dir=data_dir / "extensions",
                storage=mgr.store.storage,
            )
        else:
            store = ExtensionStore()
        state["extension_store"] = store
    return store


def _get_bm_store(app: web.Application) -> BookmarkStore:
    explicit = ctx.lookup(app, ctx.BOOKMARK_STORE_KEY, "bookmark_store")
    if isinstance(explicit, BookmarkStore):
        return explicit
    state = _get_state(app)
    store = state.get("bookmark_store")
    if store is None:
        mgr = ctx.lookup(app, ctx.MANAGER_KEY, "manager")
        if mgr is not None:
            store = BookmarkStore(storage=mgr.store.storage)
        else:
            store = BookmarkStore()
        state["bookmark_store"] = store
    return store


def _parse_bool_field(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    return default


def _parse_list_field(val: Any) -> list[str]:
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
    return [part.strip() for part in text.split(",") if part.strip()]


async def _read_multipart_upload(
    request: web.Request,
    *,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> tuple[bytes | None, str | None, dict[str, str]]:
    """Read a multipart/form-data upload into ``(file_bytes, filename, form_fields)``."""
    reader = await request.multipart()
    file_bytes: bytes | None = None
    filename: str | None = None
    fields: dict[str, str] = {}

    while True:
        part = await reader.next()
        if part is None:
            break
        part_name = part.name or ""
        if part.filename or part_name == "file":
            if file_bytes is not None:
                raise ValueError("Upload exactly one file")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await part.read_chunk(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Uploaded file exceeds maximum size ({max_bytes} bytes)")
                chunks.append(chunk)
            file_bytes = b"".join(chunks)
            filename = part.filename or "upload.bin"
        else:
            val = await part.text()
            if part_name:
                fields[part_name] = val

    return file_bytes, filename, fields


# ---------------------------------------------------------------------------
# 1. Extensions Routes (/extensions/*)
# ---------------------------------------------------------------------------

async def handle_list_extensions(request: web.Request) -> web.Response:
    ext_store = _get_ext_store(request.app)
    items = [e.to_dict() for e in ext_store.list()]
    return web.json_response({"extensions": items, "total": len(items)})


async def handle_get_extension(request: web.Request) -> web.Response:
    ext_store = _get_ext_store(request.app)
    ext_id = request.match_info["id"]
    item = ext_store.get(ext_id)
    if item is None:
        raise KeyError(f"Extension {ext_id!r} not found")
    return web.json_response(item.to_dict())


async def handle_import_extension(request: web.Request) -> web.Response:
    ext_store = _get_ext_store(request.app)
    ctype = (request.content_type or "").lower()

    if ctype.startswith("multipart/"):
        file_bytes, filename, fields = await _read_multipart_upload(request)
        if not file_bytes:
            raise ValueError("Multipart upload requires a .crx or .zip file field")
        item = await asyncio.to_thread(
            ext_store.import_extension_bytes,
            file_bytes,
            filename=filename or "extension.zip",
            key_seed=fields.get("key_seed") or None,
            enabled=_parse_bool_field(fields.get("enabled"), default=True),
            enabled_global=_parse_bool_field(fields.get("enabled_global"), default=False),
            group_ids=_parse_list_field(fields.get("group_ids")),
            profile_ids=_parse_list_field(fields.get("profile_ids")),
        )
        return web.json_response(item.to_dict(), status=201)

    body = await _json_body(request)
    source_path = str(body.get("source_path") or "").strip()
    if not source_path:
        raise ValueError("Provide 'source_path' (JSON) or upload a .crx/.zip via multipart/form-data")
    try:
        item = await asyncio.to_thread(
            ext_store.import_extension,
            source_path,
            key_seed=body.get("key_seed"),
            enabled=_parse_bool_field(body.get("enabled"), default=True),
            enabled_global=_parse_bool_field(body.get("enabled_global"), default=False),
            group_ids=_parse_list_field(body.get("group_ids")),
            profile_ids=_parse_list_field(body.get("profile_ids")),
        )
    except FileNotFoundError as exc:
        raise ValueError(str(exc)) from exc
    return web.json_response(item.to_dict(), status=201)


async def handle_update_extension(request: web.Request) -> web.Response:
    ext_store = _get_ext_store(request.app)
    ext_id = request.match_info["id"]
    body = await _json_body(request)
    kwargs: dict[str, Any] = {}
    if "enabled" in body:
        kwargs["enabled"] = _parse_bool_field(body["enabled"])
    if "enabled_global" in body:
        kwargs["enabled_global"] = _parse_bool_field(body["enabled_global"])
    if "group_ids" in body:
        kwargs["group_ids"] = _parse_list_field(body["group_ids"])
    if "profile_ids" in body:
        kwargs["profile_ids"] = _parse_list_field(body["profile_ids"])
    item = ext_store.update(ext_id, **kwargs)
    return web.json_response(item.to_dict())


async def handle_delete_extension(request: web.Request) -> web.Response:
    ext_store = _get_ext_store(request.app)
    ext_id = request.match_info["id"]
    wipe = request.query.get("wipe", "true").lower() in ("1", "true", "yes")
    ok = ext_store.delete(ext_id, wipe_files=wipe)
    if not ok:
        raise KeyError(f"Extension {ext_id!r} not found")
    return web.json_response({"deleted": ext_id, "wiped": wipe})


# ---------------------------------------------------------------------------
# 2. Bookmarks Routes (/bookmarks/*)
# ---------------------------------------------------------------------------

async def handle_list_bookmarks(request: web.Request) -> web.Response:
    bm_store = _get_bm_store(request.app)
    items = [t.to_dict() for t in bm_store.list()]
    return web.json_response({"bookmarks": items, "templates": items, "total": len(items)})


async def handle_get_bookmark(request: web.Request) -> web.Response:
    bm_store = _get_bm_store(request.app)
    tid = request.match_info["id"]
    tpl = bm_store.get(tid)
    if tpl is None:
        raise KeyError(f"Bookmark template {tid!r} not found")
    return web.json_response(tpl.to_dict())


async def handle_create_bookmark(request: web.Request) -> web.Response:
    bm_store = _get_bm_store(request.app)
    body = await _json_body(request)
    tpl = bm_store.create(
        name=body.get("name", ""),
        items=body.get("items") or [],
        template_id=body.get("id") or body.get("template_id"),
    )
    return web.json_response(tpl.to_dict(), status=201)


async def handle_update_bookmark(request: web.Request) -> web.Response:
    bm_store = _get_bm_store(request.app)
    tid = request.match_info["id"]
    body = await _json_body(request)
    tpl = bm_store.update(
        tid,
        name=body.get("name") if "name" in body else None,
        items=body.get("items") if "items" in body else None,
    )
    return web.json_response(tpl.to_dict())


async def handle_delete_bookmark(request: web.Request) -> web.Response:
    bm_store = _get_bm_store(request.app)
    tid = request.match_info["id"]
    ok = bm_store.delete(tid)
    if not ok:
        raise KeyError(f"Bookmark template {tid!r} not found")
    return web.json_response({"deleted": tid})


async def handle_apply_bookmarks(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    bm_store = _get_bm_store(request.app)
    body = await _json_body(request)

    template_id = str(body.get("template_id") or "").strip()
    if not template_id:
        raise ValueError("'template_id' is required")
    tpl = bm_store.get(template_id)
    if tpl is None:
        raise KeyError(f"Bookmark template {template_id!r} not found")

    profile_ids = _parse_list_field(body.get("profile_ids"))
    if not profile_ids:
        raise ValueError("'profile_ids' must be a non-empty list")
    merge = _parse_bool_field(body.get("merge"), default=True)

    results: list[dict[str, Any]] = []
    applied = 0
    skipped = 0
    failed = 0

    for pid in profile_ids:
        prof = mgr.store.get(pid)
        if prof is None:
            failed += 1
            results.append({
                "profile_id": pid,
                "ok": False,
                "skipped": False,
                "error": f"Profile {pid!r} not found",
            })
            continue

        is_running = mgr.get_running(pid) is not None
        ud = mgr.store.user_data_dir(pid)
        try:
            res = await asyncio.to_thread(
                bm_store.apply_to_profile,
                template_id,
                ud,
                is_running=is_running,
                merge=merge,
            )
            applied += 1
            results.append({"profile_id": pid, "ok": True, "skipped": False, **res})
        except RuntimeError as exc:
            skipped += 1
            results.append({
                "profile_id": pid,
                "ok": False,
                "skipped": True,
                "reason": "running",
                "error": str(exc),
            })
        except Exception as exc:
            failed += 1
            results.append({
                "profile_id": pid,
                "ok": False,
                "skipped": False,
                "error": str(exc),
            })

    return web.json_response({
        "template_id": template_id,
        "template_name": tpl.name,
        "merge": merge,
        "applied": applied,
        "skipped": skipped,
        "failed": failed,
        "results": results,
    })


# ---------------------------------------------------------------------------
# 3. TOTP Routes (/profiles/{id}/totp & /totp/generate)
# ---------------------------------------------------------------------------

async def handle_profile_totp(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    prof = mgr.store.get(pid)
    if prof is None:
        raise KeyError(f"Profile {pid!r} not found")
    if not prof.totp_secret:
        raise ValueError(f"Profile {pid!r} has no TOTP secret configured")
    data = generate_totp(prof.totp_secret)
    return web.json_response({"profile_id": pid, **data})


async def handle_generate_totp(request: web.Request) -> web.Response:
    body = await _json_body(request)
    secret = body.get("secret")
    if not isinstance(secret, str) or not secret.strip():
        raise ValueError("'secret' is required")
    data = generate_totp(
        secret,
        period=_int_param(body["period"], "period", min_value=1) if body.get("period") is not None else None,
        digits=_int_param(body["digits"], "digits") if body.get("digits") is not None else None,
        algorithm=str(body["algorithm"]) if body.get("algorithm") is not None else None,
    )
    return web.json_response(data)


# ---------------------------------------------------------------------------
# 4. Cookie Export Route (/profiles/{id}/cookies/export)
# ---------------------------------------------------------------------------

async def handle_export_cookies(request: web.Request) -> web.Response:
    body = await _json_body(request)
    mgr = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    prof = mgr.store.get(pid)
    if prof is None:
        raise KeyError(f"Profile {pid!r} not found")

    fmt = str(body.get("format") or body.get("fmt") or "json").strip().lower()
    urls = body.get("urls")
    if urls is not None and not isinstance(urls, list):
        urls = _parse_list_field(urls)

    cookies = await mgr.get_cookies(pid, urls=urls)
    text = format_cookies(cookies, fmt=fmt)
    return web.json_response({
        "profile_id": pid,
        "format": fmt,
        "text": text,
        "count": len(cookies),
    })


# ---------------------------------------------------------------------------
# 5. Transfer Routes (/transfer/*)
# ---------------------------------------------------------------------------

async def handle_transfer_csv_template(_request: web.Request) -> web.Response:
    csv_text = get_csv_template()
    return web.Response(
        text=csv_text,
        content_type="text/csv",
        charset="utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="fpbrowser_profiles_template.csv"',
            "Cache-Control": "no-store",
        },
    )


async def handle_transfer_export_profiles(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    fmt = (request.query.get("format") or "json").strip().lower()
    raw_ids = request.query.get("ids") or ""
    include_secrets = _parse_bool_field(request.query.get("include_secrets"), default=True)

    if raw_ids.strip():
        requested_ids = _parse_list_field(raw_ids)
        profiles = []
        for pid in requested_ids:
            prof = mgr.store.get(pid)
            if prof is None:
                raise KeyError(f"Profile {pid!r} not found")
            profiles.append(prof)
    else:
        profiles = mgr.store.list()

    if fmt == "csv":
        csv_text = export_profiles_csv(profiles, include_secrets=include_secrets)
        return web.Response(
            text=csv_text,
            content_type="text/csv",
            charset="utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="fpbrowser_profiles.csv"',
                "Cache-Control": "no-store",
            },
        )
    if fmt == "json":
        json_text = export_profiles_json(profiles, include_secrets=include_secrets)
        return web.Response(
            text=json_text,
            content_type="application/json",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )
    raise ValueError(f"Unsupported export format {fmt!r}; choose 'csv' or 'json'")


async def handle_transfer_import_profiles(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    ctype = (request.content_type or "").lower()

    if ctype.startswith("multipart/"):
        file_bytes, filename, fields = await _read_multipart_upload(request)
        if not file_bytes:
            raise ValueError("Multipart upload requires a CSV or JSON file")
        text = file_bytes.decode("utf-8-sig")
        inferred = "csv" if (filename or "").lower().endswith(".csv") else "json"
        fmt = (fields.get("format") or inferred).strip().lower()
        group_id = (fields.get("group_id") or DEFAULT_GROUP_ID).strip() or DEFAULT_GROUP_ID
        overwrite = _parse_bool_field(fields.get("overwrite"), default=False)
        preserve_id = _parse_bool_field(fields.get("preserve_id"), default=True)
    else:
        body = await _json_body(request)
        fmt = str(body.get("format") or "json").strip().lower()
        group_id = str(body.get("group_id") or DEFAULT_GROUP_ID).strip() or DEFAULT_GROUP_ID
        overwrite = _parse_bool_field(body.get("overwrite"), default=False)
        preserve_id = _parse_bool_field(body.get("preserve_id"), default=True)
        text = body.get("text")
        if text is None and fmt == "json" and "profiles" in body:
            text = json.dumps({"profiles": body["profiles"]}, ensure_ascii=False)
        if text is None:
            raise ValueError("'text' is required for profile import")

    if fmt == "csv":
        if not isinstance(text, str):
            raise ValueError("CSV input must be text")
        res = await asyncio.to_thread(
            import_profiles_csv,
            mgr.store,
            str(text),
            default_group_id=group_id,
            preserve_id=preserve_id,
            overwrite=overwrite,
        )
    elif fmt == "json":
        res = await asyncio.to_thread(
            import_profiles_json,
            mgr.store,
            text if isinstance(text, (dict, list)) else str(text),
            default_group_id=group_id,
            preserve_id=preserve_id,
            overwrite=overwrite,
        )
    else:
        raise ValueError(f"Unsupported import format {fmt!r}; choose 'csv' or 'json'")

    return web.json_response(res, status=201)


async def handle_transfer_bundle_export(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _json_body(request)
    profile_ids = _parse_list_field(body.get("profile_ids"))
    if not profile_ids:
        raise ValueError("'profile_ids' must be a non-empty list")

    include_storage = _parse_bool_field(body.get("include_storage"), default=True)
    portable = _parse_bool_field(body.get("portable"), default=True)
    password = body.get("password") or None
    output_path = body.get("output_path") or None

    if output_path:
        saved = await asyncio.to_thread(
            export_profile_bundle,
            mgr.store,
            profile_ids,
            output_path=Path(str(output_path)),
            include_storage=include_storage,
            portable=portable,
            password=password,
        )
        assert isinstance(saved, Path)
        return web.json_response({
            "path": str(saved),
            "size_bytes": saved.stat().st_size,
            "profile_count": len(profile_ids),
        })

    zip_bytes = await asyncio.to_thread(
        export_profile_bundle_bytes,
        mgr.store,
        profile_ids,
        include_storage=include_storage,
        portable=portable,
        password=password,
    )
    return web.Response(
        body=zip_bytes,
        content_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="fpbrowser_bundle.zip"',
            "Cache-Control": "no-store",
        },
    )


async def handle_transfer_bundle_import(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    ctype = (request.content_type or "").lower()

    if ctype.startswith("multipart/"):
        file_bytes, _filename, fields = await _read_multipart_upload(request)
        if not file_bytes:
            raise ValueError("Multipart upload requires a .zip bundle file")
        password = fields.get("password") or None
        group_id = (fields.get("group_id") or "").strip() or None
        overwrite = _parse_bool_field(fields.get("overwrite"), default=False)
        preserve_id = _parse_bool_field(fields.get("preserve_id"), default=True)
        res = await asyncio.to_thread(
            import_profile_bundle,
            mgr.store,
            file_bytes,
            password=password,
            default_group_id=group_id,
            preserve_id=preserve_id,
            overwrite=overwrite,
        )
        return web.json_response(res, status=201)

    body = await _json_body(request)
    zip_path = str(body.get("zip_path") or "").strip()
    if not zip_path:
        raise ValueError("Provide 'zip_path' (JSON) or upload a .zip via multipart/form-data")
    password = body.get("password") or None
    group_id = (body.get("group_id") or "").strip() or None
    overwrite = _parse_bool_field(body.get("overwrite"), default=False)
    preserve_id = _parse_bool_field(body.get("preserve_id"), default=True)

    try:
        res = await asyncio.to_thread(
            import_profile_bundle,
            mgr.store,
            Path(zip_path),
            password=password,
            default_group_id=group_id,
            preserve_id=preserve_id,
            overwrite=overwrite,
        )
    except FileNotFoundError as exc:
        raise ValueError(str(exc)) from exc
    return web.json_response(res, status=201)


# ---------------------------------------------------------------------------
# Route Registration Hook (fpbrowser.plugin_routes)
# ---------------------------------------------------------------------------

def register_routes(app: web.Application) -> None:
    """Register Extension Center, Bookmarks, TOTP, Cookie Export, and Transfer routes."""
    if _ASSETS_STATE_KEY not in app:
        app[_ASSETS_STATE_KEY] = {}

    # Extensions (static paths before parameterized {id})
    app.router.add_get("/extensions", handle_list_extensions)
    app.router.add_post("/extensions/import", handle_import_extension)
    app.router.add_get("/extensions/{id}", handle_get_extension)
    app.router.add_patch("/extensions/{id}", handle_update_extension)
    app.router.add_delete("/extensions/{id}", handle_delete_extension)

    # Bookmarks (static /apply before parameterized {id})
    app.router.add_get("/bookmarks", handle_list_bookmarks)
    app.router.add_post("/bookmarks", handle_create_bookmark)
    app.router.add_post("/bookmarks/apply", handle_apply_bookmarks)
    app.router.add_get("/bookmarks/{id}", handle_get_bookmark)
    app.router.add_patch("/bookmarks/{id}", handle_update_bookmark)
    app.router.add_delete("/bookmarks/{id}", handle_delete_bookmark)

    # TOTP
    app.router.add_get("/profiles/{id}/totp", handle_profile_totp)
    app.router.add_post("/totp/generate", handle_generate_totp)

    # Multi-format Cookie Export
    app.router.add_post("/profiles/{id}/cookies/export", handle_export_cookies)

    # Transfer (CSV / JSON / Portable .zip Bundle)
    app.router.add_get("/transfer/profiles/template.csv", handle_transfer_csv_template)
    app.router.add_get("/transfer/profiles/export", handle_transfer_export_profiles)
    app.router.add_post("/transfer/profiles/import", handle_transfer_import_profiles)
    app.router.add_post("/transfer/bundle/export", handle_transfer_bundle_export)
    app.router.add_post("/transfer/bundle/import", handle_transfer_bundle_import)
