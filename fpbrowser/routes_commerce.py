"""Local commerce & Xiaohongshu (小红书) Growth API. Shares manager, authentication and SQLite home."""

from __future__ import annotations

import asyncio
import csv
import io
from functools import wraps
from pathlib import Path

from aiohttp import web

from . import context as ctx
from .ai_agent import AIProviderError
from .commerce_matrix import CommerceMatrixCollector, CommerceMatrixStore
from .config import get_data_dir
from .routes_studio import _boolean
from .routes_sync_rpa import _csv_cell
from .server import _int_param, _json_body, _record_api_audit
from .site_adapters import get_custom_adapters_dir, list_site_adapters
from .xhs_growth import (
    XhsGrowthStore,
    check_xhs_compliance,
    generate_xhs_original_draft,
    parse_cn_count,
    render_draft_cards_to_disk,
    run_warmup_slice,
    stage_draft_to_xhs_creator,
)

_COLUMNS = (
    "id", "kind", "platform", "source_url", "item_url", "profile_id", "title", "author_or_shop",
    "price_text", "metrics_text", "content_snippet", "matched_keywords", "contact_hint", "intent_score",
    "intent_tier", "ai_summary", "ai_outreach_draft", "status", "created_at", "updated_at",
)


def _export_csv(items: list[dict]) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(_COLUMNS)
    for item in items:
        writer.writerow(_csv_cell(item[key]) for key in _COLUMNS)
    return buffer.getvalue()


def _filters(request: web.Request) -> dict:
    return {key: request.query.get(key, "") for key in ("kind", "status", "platform", "intent_tier", "search")}


def register_routes(app: web.Application) -> None:
    # Registration is also used by discovery without a database or manager.
    collector: CommerceMatrixCollector | None = None
    xhs_store: XhsGrowthStore | None = None
    lock = asyncio.Lock()

    async def _ensure_services() -> tuple[CommerceMatrixCollector, XhsGrowthStore]:
        nonlocal collector, xhs_store
        async with lock:
            if collector is None or xhs_store is None:
                mgr = ctx.get_manager(app)
                c_store = await asyncio.to_thread(CommerceMatrixStore, storage=mgr.store.storage)
                collector = CommerceMatrixCollector(mgr, c_store)
                xhs_store = await asyncio.to_thread(XhsGrowthStore, storage=mgr.store.storage)
        return collector, xhs_store

    def handler(fn):
        @wraps(fn)
        async def wrapped(request: web.Request) -> web.Response:
            try:
                svc, xstore = await _ensure_services()
                result = await fn(request, svc, xstore)
                if isinstance(result, web.Response):
                    return result
                return web.json_response({"ok": True, **result})
            except web.HTTPException:
                raise
            except KeyError:
                status, error = 404, "Requested commerce or XHS resource not found"
            except ValueError as exc:
                status, error = 400, str(exc)
            except AIProviderError as exc:
                status, error = 502, str(exc)
            except Exception:
                status, error = 500, "Commerce operation failed"
            return web.json_response({"ok": False, "error": error}, status=status)
        return wrapped

    async def overview(_request, service, _xstore):
        return await asyncio.to_thread(service.store.overview)

    async def personas(_request, service, _xstore):
        return {"personas": await asyncio.to_thread(service.store.list_personas)}

    async def save_persona(request, service, _xstore):
        persona = await asyncio.to_thread(service.store.save_persona, await _json_body(request))
        return {"persona": persona}

    async def delete_persona(request, service, _xstore):
        await asyncio.to_thread(service.store.delete_persona, request.match_info["id"])
        return {"deleted": True}

    async def items(request, service, _xstore):
        limit = _int_param(request.query.get("limit", 100), "limit", min_value=1, max_value=500)
        offset = _int_param(request.query.get("offset", 0), "offset")
        return await asyncio.to_thread(service.store.list_items, **_filters(request), limit=limit, offset=offset)

    async def patch_item(request, service, _xstore):
        saved = await asyncio.to_thread(service.store.patch_item, request.match_info["id"], await _json_body(request))
        return {"item": saved}

    async def batch_delete(request, service, _xstore):
        body = await _json_body(request)
        ids = body.get("ids", body.get("item_ids"))
        status_filter = str(body.get("status") or "").strip() if ids is None else ""
        count = await asyncio.to_thread(service.store.delete_items, ids, status=status_filter)
        _record_api_audit(app, "commerce.delete", detail={"count": count})
        return {"deleted_count": count}

    async def collect(request, service, _xstore):
        body = await _json_body(request)
        required = {"target_url", "profile_ids", "mode"}
        allowed = required | {
            "platform", "max_items_per_page", "daily_limit", "intent_keywords",
            "ai_qualify", "persona_id", "silent", "auto_stop",
            "prefer_passive_network", "enable_fallback",
        }
        if not required <= body.keys() or body.keys() - allowed:
            raise ValueError("Provide target_url, profile_ids, mode and supported collection options")
        if "intent_keywords" in body and not isinstance(body["intent_keywords"], list):
            raise ValueError("intent_keywords must be a list")
        call_kwargs = {k: v for k, v in body.items() if k != "platform"}
        result = await service.collect_commerce_items(**call_kwargs)
        _record_api_audit(app, "commerce.collect", detail={
            "mode": body["mode"], "profiles": len(body["profile_ids"]), "items": result["collected_count"],
        })
        return result

    async def outreach(request, service, _xstore):
        body = await _json_body(request)
        persona_id = body.get("persona_id", "")
        if not isinstance(persona_id, str):
            raise ValueError("Invalid persona_id")
        return await service.generate_item_outreach(
            request.match_info["id"], persona_id=persona_id,
            offline_template_fallback=_boolean(body, "offline_template_fallback"),
        )

    async def export(request, service, _xstore):
        fmt = request.query.get("format", "csv")
        if fmt not in ("csv", "json"):
            raise ValueError("Use csv or json")
        filters = {k: request.query.get(k, "") for k in ("kind", "status", "platform", "intent_tier")}
        result = await asyncio.to_thread(service.store.list_items, **filters)
        headers = {"Content-Disposition": f'attachment; filename="commerce-items.{fmt}"',
                   "Cache-Control": "no-store"}
        _record_api_audit(app, "commerce.export", detail={"format": fmt, "count": result["total"]})
        if fmt == "json":
            return web.json_response({"ok": True, **result}, headers=headers)
        text = await asyncio.to_thread(_export_csv, result["items"])
        return web.Response(text=text, content_type="text/csv", charset="utf-8", headers=headers)

    # ------------------------------------------------------------------
    # Xiaohongshu (小红书) Growth, Compliance, Card Studio & Inbound Guard
    # ------------------------------------------------------------------

    async def xhs_compliance(request, _service, _xstore):
        body = await _json_body(request)
        tags = body.get("tags")
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.replace("，", ",").split(",") if t.strip()]
        elif tags is not None and not isinstance(tags, list):
            raise ValueError("tags must be a list or comma-separated string")
        report = check_xhs_compliance(
            str(body.get("text") or body.get("body") or ""),
            title=str(body.get("title") or ""),
            tags=tags,
        )
        return {"report": report}

    async def xhs_list_viral(request, _service, xstore):
        kw = request.query.get("keyword", "")
        limit = _int_param(request.query.get("limit", 100), "limit", min_value=1, max_value=300)
        notes = await asyncio.to_thread(xstore.list_viral_notes, keyword=kw, limit=limit)
        return {"notes": notes, "total": len(notes)}

    async def xhs_save_viral(request, service, xstore):
        body = await _json_body(request)
        item_id = str(body.get("item_id") or "").strip()
        if item_id:
            item = await asyncio.to_thread(service.store.get_item, item_id)
            likes = parse_cn_count(body.get("likes", item.get("metrics_text") or 0))
            payload = {
                "keyword": body.get("keyword") or (", ".join(item.get("matched_keywords") or [])),
                "platform": body.get("platform") or item.get("platform") or "小红书",
                "source_url": item.get("source_url") or "",
                "note_url": item.get("item_url") or item.get("source_url") or "",
                "title": body.get("title") or item.get("title") or "",
                "author": body.get("author") or item.get("author_or_shop") or "",
                "content_snippet": body.get("content_snippet") or item.get("content_snippet") or "",
                "likes": likes,
                "collects": body.get("collects", 0),
                "comments": body.get("comments", 0),
            }
        else:
            payload = body
        note = await asyncio.to_thread(xstore.save_viral_note, payload)
        return {"note": note}

    async def xhs_delete_viral(request, _service, xstore):
        ok = await asyncio.to_thread(xstore.delete_viral_note, request.match_info["id"])
        if not ok:
            raise KeyError("viral_note")
        return {"deleted": True}

    async def xhs_list_funnel(request, _service, xstore):
        pid = request.query.get("profile_id", "")
        limit = _int_param(request.query.get("limit", 50), "limit", min_value=1, max_value=200)
        snapshots = await asyncio.to_thread(xstore.list_funnel_snapshots, profile_id=pid, limit=limit)
        return {"snapshots": snapshots, "total": len(snapshots)}

    async def xhs_diagnose_funnel(request, _service, xstore):
        body = await _json_body(request)
        snapshot = await asyncio.to_thread(xstore.record_funnel_diagnosis, body)
        return {"snapshot": snapshot}

    async def xhs_list_drafts(request, _service, xstore):
        limit = _int_param(request.query.get("limit", 50), "limit", min_value=1, max_value=200)
        drafts = await asyncio.to_thread(xstore.list_drafts, limit=limit)
        return {"drafts": drafts, "total": len(drafts)}

    async def xhs_generate_draft(request, service, xstore):
        body = await _json_body(request)
        return await generate_xhs_original_draft(xstore, service.manager, body)

    async def xhs_patch_draft(request, _service, xstore):
        did = request.match_info["id"]
        existing = await asyncio.to_thread(xstore.get_draft, did)
        body = await _json_body(request)
        allowed_patch = {"profile_id", "topic", "title", "title_variants", "body", "tags", "slides", "cover_accent"}
        filtered = {k: v for k, v in body.items() if k in allowed_patch}
        merged = {**existing, **filtered, "id": did}
        if isinstance(merged.get("tags"), str):
            merged["tags"] = [t.strip() for t in merged["tags"].replace("，", ",").split() if t.strip()]
        saved = await asyncio.to_thread(xstore.save_draft, merged)
        return {"draft": saved}

    async def xhs_delete_draft(request, _service, xstore):
        ok = await asyncio.to_thread(xstore.delete_draft, request.match_info["id"])
        if not ok:
            raise KeyError("draft")
        return {"deleted": True}

    async def xhs_render_cards(request, _service, xstore):
        did = request.match_info["id"]
        res = await asyncio.to_thread(render_draft_cards_to_disk, xstore, did)
        urls = [f"/commerce/xhs/drafts/{did}/cards/{i}" for i in range(len(res["card_files"]))]
        return {**res, "card_urls": urls}

    async def xhs_get_card(request, _service, xstore):
        did = request.match_info["id"]
        idx = _int_param(request.match_info["index"], "index", min_value=0, max_value=10)
        draft = await asyncio.to_thread(xstore.get_draft, did)
        files = draft.get("card_files") or []
        if idx >= len(files):
            raise KeyError("card")
        fname = Path(files[idx]).name
        base_cards = (get_data_dir() / "xhs_cards" / draft["id"]).resolve()
        card_path = (base_cards / fname).resolve()
        if not fname.endswith(".png") or not card_path.is_relative_to(base_cards) or not card_path.is_file():
            raise KeyError("card_file")
        return web.Response(
            body=await asyncio.to_thread(card_path.read_bytes),
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    async def xhs_stage_creator(request, service, xstore):
        did = request.match_info["id"]
        body = await _json_body(request)
        pid = str(body.get("profile_id") or "").strip()
        if not pid:
            raise ValueError("profile_id is required")
        silent = bool(body.get("silent", False))
        enforce_gate = bool(body.get("enforce_warmup_gate", False))
        res = await stage_draft_to_xhs_creator(
            service.manager,
            xstore,
            draft_id=did,
            profile_id=pid,
            silent=silent,
            enforce_warmup_gate=enforce_gate,
        )
        _record_api_audit(app, "xhs.stage_draft", detail={"profile_id": pid, "draft_id": did, "status": res["status"]})
        return res

    async def xhs_reply_decide(request, _service, xstore):
        body = await _json_body(request)
        decision = await asyncio.to_thread(
            xstore.decide_inbound_reply,
            nickname=str(body.get("nickname") or ""),
            comment_text=str(body.get("comment_text") or ""),
            profile_id=str(body.get("profile_id") or ""),
            daily_cap=_int_param(body.get("daily_cap", 40), "daily_cap", min_value=1, max_value=200),
            dry_run=bool(body.get("dry_run", False)),
        )
        return {"decision": decision}

    async def xhs_reply_logs(request, _service, xstore):
        pid = request.query.get("profile_id", "")
        limit = _int_param(request.query.get("limit", 100), "limit", min_value=1, max_value=300)
        logs = await asyncio.to_thread(xstore.list_reply_logs, profile_id=pid, limit=limit)
        return {"logs": logs, "total": len(logs)}

    async def site_adapters_list(_request, _service, _xstore):
        adapters = await asyncio.to_thread(list_site_adapters)
        return {"adapters": adapters, "custom_adapters_dir": str(get_custom_adapters_dir())}

    async def xhs_warmup_playbooks(_request, _service, xstore):
        return {"playbooks": await asyncio.to_thread(xstore.list_warmup_playbooks)}

    async def xhs_list_warmup_plans(request, _service, xstore):
        pid = request.query.get("profile_id", "")
        plans = await asyncio.to_thread(xstore.list_warmup_plans, profile_id=pid)
        return {"plans": plans, "total": len(plans)}

    async def xhs_save_warmup_plan(request, service, xstore):
        body = await _json_body(request)
        pid = str(body.get("profile_id") or "").strip()
        if not pid or await asyncio.to_thread(service.manager.store.get, pid) is None:
            raise ValueError("Valid existing profile_id is required")
        plan = await asyncio.to_thread(xstore.save_warmup_plan, body)
        return {"plan": plan}

    async def xhs_delete_warmup_plan(request, _service, xstore):
        ok = await asyncio.to_thread(xstore.delete_warmup_plan, request.match_info["id"])
        if not ok:
            raise KeyError("warmup_plan")
        return {"deleted": True}

    async def xhs_run_warmup_slice(request, service, xstore):
        body = await _json_body(request)
        wid = request.match_info["id"]
        silent = bool(body.get("silent", True))
        hibernate_after = bool(body.get("hibernate_after", True))
        rounds = _int_param(body.get("dwell_rounds", 2), "dwell_rounds", min_value=1, max_value=5)
        res = await run_warmup_slice(
            service.manager,
            xstore,
            wid,
            silent=silent,
            hibernate_after=hibernate_after,
            dwell_rounds=rounds,
        )
        _record_api_audit(
            app,
            "xhs.warmup_slice",
            detail={"plan_id": wid, "slice_status": res["slice_status"], "hibernated_after": res["hibernated_after"]},
        )
        return res

    app.router.add_get("/commerce/overview", handler(overview))
    app.router.add_get("/commerce/adapters", handler(site_adapters_list))
    app.router.add_get("/commerce/personas", handler(personas))
    app.router.add_post("/commerce/personas", handler(save_persona))
    app.router.add_delete("/commerce/personas/{id}", handler(delete_persona))
    app.router.add_get("/commerce/items", handler(items))
    app.router.add_patch("/commerce/items/{id}", handler(patch_item))
    app.router.add_post("/commerce/items/batch-delete", handler(batch_delete))
    app.router.add_post("/commerce/collect", handler(collect))
    app.router.add_post("/commerce/items/{id}/generate-outreach", handler(outreach))
    app.router.add_get("/commerce/items/export", handler(export))

    # Xiaohongshu & Social-Commerce Growth Suite routes
    app.router.add_post("/commerce/xhs/compliance-check", handler(xhs_compliance))
    app.router.add_get("/commerce/xhs/viral-notes", handler(xhs_list_viral))
    app.router.add_post("/commerce/xhs/viral-notes", handler(xhs_save_viral))
    app.router.add_delete("/commerce/xhs/viral-notes/{id}", handler(xhs_delete_viral))
    app.router.add_get("/commerce/xhs/funnel", handler(xhs_list_funnel))
    app.router.add_post("/commerce/xhs/funnel/diagnose", handler(xhs_diagnose_funnel))
    app.router.add_get("/commerce/xhs/drafts", handler(xhs_list_drafts))
    app.router.add_post("/commerce/xhs/drafts/generate", handler(xhs_generate_draft))
    app.router.add_patch("/commerce/xhs/drafts/{id}", handler(xhs_patch_draft))
    app.router.add_delete("/commerce/xhs/drafts/{id}", handler(xhs_delete_draft))
    app.router.add_post("/commerce/xhs/drafts/{id}/render-cards", handler(xhs_render_cards))
    app.router.add_get("/commerce/xhs/drafts/{id}/cards/{index}", handler(xhs_get_card))
    app.router.add_post("/commerce/xhs/drafts/{id}/stage-to-creator", handler(xhs_stage_creator))
    app.router.add_post("/commerce/xhs/reply-decide", handler(xhs_reply_decide))
    app.router.add_get("/commerce/xhs/reply-logs", handler(xhs_reply_logs))
    app.router.add_get("/commerce/xhs/warmup/playbooks", handler(xhs_warmup_playbooks))
    app.router.add_get("/commerce/xhs/warmup/plans", handler(xhs_list_warmup_plans))
    app.router.add_post("/commerce/xhs/warmup/plans", handler(xhs_save_warmup_plan))
    app.router.add_delete("/commerce/xhs/warmup/plans/{id}", handler(xhs_delete_warmup_plan))
    app.router.add_post("/commerce/xhs/warmup/plans/{id}/run-slice", handler(xhs_run_warmup_slice))
