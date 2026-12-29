"""Zero-`Runtime.enable` Passive CDP Network JSON Interceptor & 4-Layer Hot-Patchable Site Adapters.

Architecture (inspired by anti-detection passive network capture best practices):
  - Layer 0: Hot-loaded custom Python adapters under `<FPBROWSER_HOME>/data/adapters/*.py`
    (reload automatically on `mtime` change without rebuilding `FPBrowser.exe`).
  - Layer 1: Passive raw CDP WebSocket capture (`Network.enable` + `Page.navigate` ->
    `Network.responseReceived` / `Network.loadingFinished` / `Network.getResponseBody` ->
    `Network.disable`), NEVER calling `Runtime.enable`, `Debugger.enable`, or `Console.enable`.
    Includes first-class built-in JSON parsers for Xiaohongshu (`xiaohongshu.com` &
    `creator.xiaohongshu.com`), TikTok, Reddit, GitHub, and Cross-Border E-Commerce APIs.
  - Layer 2: Scoped DOM Card/Comment Extractor (`_READ_PAGE` in `commerce_matrix.py`).
  - Layer 3: Generic Structured Fallback Snapshot (`GENERIC_FALLBACK_JS`) when DOM selectors
    yield 0 items on a non-gated page, ensuring zero silent empty drops when site CSS shifts.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import aiohttp
import websockets

from .config import get_data_dir
from .window_identity import is_workbench

logger = logging.getLogger("fpbrowser.site_adapters")

GENERIC_FALLBACK_JS = r"""((limit, keywords) => {
  const state = { url: location.href, title: document.title || '', rows: [], fallback_used: true };
  const body = (document.body && document.body.innerText) || '';
  state.text_excerpt = body.slice(0, 2500);
  const gate = /captcha|turnstile|verify (?:that )?you are (?:a )?human|access is temporarily restricted|人机验证|安全验证/i;
  if (gate.test(state.title) || gate.test(body) ||
      document.querySelector('[data-sitekey],[class*="captcha" i],[id*="captcha" i],[class*="turnstile" i],iframe[src*="captcha" i],iframe[src*="challenges.cloudflare.com" i]')) {
    state.challenge_markers = 'captcha';
    return state;
  }
  if (document.querySelector('input[type="password"]')) {
    state.login_required = true;
    return state;
  }
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim().slice(0, 900);
  const seen = new Set();
  const candidates = document.querySelectorAll('h1, h2, h3, a[href], p, blockquote');
  for (const el of candidates) {
    if (state.rows.length >= limit) break;
    if (!el.getClientRects().length) continue;
    const txt = clean(el.innerText || el.textContent);
    if (txt.length < 10 || seen.has(txt)) continue;
    if (keywords && keywords.length && !keywords.some(k => txt.toLowerCase().includes(k))) continue;
    seen.add(txt);
    const anchor = el.tagName === 'A' ? el : (el.closest('a[href]') || el.querySelector('a[href]'));
    state.rows.push({
      title: txt.slice(0, 140),
      item_url: (anchor && anchor.href) ? anchor.href : location.href,
      price_text: '',
      metrics_text: '通用结构化兜底',
      author_or_shop: location.hostname,
      content_snippet: txt,
    });
  }
  if (!state.rows.length && state.title && (!keywords || !keywords.length)) {
    state.rows.push({
      title: clean(state.title).slice(0, 140),
      item_url: location.href,
      price_text: '',
      metrics_text: '页面摘要兜底',
      author_or_shop: location.hostname,
      content_snippet: clean(body).slice(0, 500) || clean(state.title),
    });
  }
  return state;
})"""


@dataclass(frozen=True)
class SiteAdapterSpec:
    id: str
    name: str
    domains: tuple[str, ...]
    url_patterns: tuple[str, ...]
    parser: Callable[[list[dict[str, Any]], str, int, list[str]], list[dict[str, Any]]]
    source: str = "builtin"
    file_path: str = ""


def _fmt_metric_pair(likes: Any = 0, collects: Any = 0, comments: Any = 0) -> str:
    parts: list[str] = []
    if likes not in (None, "", 0, "0"):
        parts.append(f"赞 {likes}")
    if collects not in (None, "", 0, "0"):
        parts.append(f"藏 {collects}")
    if comments not in (None, "", 0, "0"):
        parts.append(f"评 {comments}")
    return " · ".join(parts)


def _matches_keywords(text: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    low = (text or "").casefold()
    return any(k.casefold() in low for k in keywords)


# ---------------------------------------------------------------------------
# Built-in Passive JSON Parsers (Xiaohongshu, TikTok, Reddit, GitHub, Ecom)
# ---------------------------------------------------------------------------

def _parse_xiaohongshu_packets(
    packets: list[dict[str, Any]],
    kind: str,
    limit: int,
    keywords: list[str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    for pkt in packets:
        payload = pkt.get("json")
        if not isinstance(payload, dict):
            continue
        data = payload.get("data")
        if not isinstance(data, dict):
            data = payload

        # 1. Comment endpoints (/api/sns/web/v2/comment/page, sub_comments)
        comments = data.get("comments")
        if isinstance(comments, list) and kind == "lead":
            all_comments: list[dict[str, Any]] = []
            for c in comments:
                if isinstance(c, dict):
                    all_comments.append(c)
                    for sub in (c.get("sub_comments") or []):
                        if isinstance(sub, dict):
                            all_comments.append(sub)
            for c in all_comments:
                if len(rows) >= limit:
                    return rows
                content = str(c.get("content") or "").strip()
                if not content or not _matches_keywords(content, keywords):
                    continue
                cid = str(c.get("id") or content[:64])
                if cid in seen_keys:
                    continue
                seen_keys.add(cid)
                user_info = c.get("user_info") if isinstance(c.get("user_info"), dict) else {}
                nickname = str(user_info.get("nickname") or c.get("nickname") or "").strip()
                note_id = str(c.get("note_id") or "").strip()
                like_cnt = c.get("like_count", "")
                rows.append({
                    "title": content[:120],
                    "item_url": f"https://www.xiaohongshu.com/explore/{note_id}" if note_id else "",
                    "price_text": "",
                    "metrics_text": f"赞 {like_cnt}" if like_cnt not in ("", None, 0, "0") else "",
                    "author_or_shop": nickname,
                    "content_snippet": content[:800],
                })

        # 2. Search / Homefeed / Note feed / Creator note list
        items = data.get("items") or data.get("notes") or data.get("note_list")
        if isinstance(items, list):
            for entry in items:
                if len(rows) >= limit:
                    return rows
                if not isinstance(entry, dict):
                    continue
                note_id = str(entry.get("id") or entry.get("note_id") or "").strip()
                card = entry.get("note_card") if isinstance(entry.get("note_card"), dict) else entry
                title = str(
                    card.get("display_title")
                    or card.get("title")
                    or card.get("name")
                    or card.get("desc")
                    or ""
                ).strip()
                desc = str(card.get("desc") or card.get("content") or title).strip()
                if not title and not desc:
                    continue
                combined = f"{title} {desc}"
                if kind == "lead" and not _matches_keywords(combined, keywords):
                    continue
                dedupe = note_id or title[:80]
                if dedupe in seen_keys:
                    continue
                seen_keys.add(dedupe)
                user = card.get("user") if isinstance(card.get("user"), dict) else {}
                author = str(user.get("nickname") or user.get("nick_name") or card.get("author") or "").strip()
                interact = card.get("interact_info") if isinstance(card.get("interact_info"), dict) else card
                likes = interact.get("liked_count", interact.get("likes", 0))
                collects = interact.get("collected_count", interact.get("collects", 0))
                comment_cnt = interact.get("comment_count", interact.get("comments", 0))
                xsec = str(entry.get("xsec_token") or "").strip()
                url = f"https://www.xiaohongshu.com/explore/{note_id}" if note_id else ""
                if url and xsec:
                    url = f"{url}?xsec_token={xsec}"
                rows.append({
                    "title": (title or desc)[:180],
                    "item_url": url,
                    "price_text": str(card.get("price") or ""),
                    "metrics_text": _fmt_metric_pair(likes, collects, comment_cnt),
                    "author_or_shop": author,
                    "content_snippet": desc[:900],
                    "likes": likes,
                    "collects": collects,
                    "comments": comment_cnt,
                })
    return rows


def _parse_tiktok_packets(
    packets: list[dict[str, Any]],
    kind: str,
    limit: int,
    keywords: list[str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pkt in packets:
        payload = pkt.get("json")
        if not isinstance(payload, dict):
            continue
        comments = payload.get("comments")
        if isinstance(comments, list) and (kind == "lead" or not payload.get("itemList")):
            for c in comments:
                if len(rows) >= limit or not isinstance(c, dict):
                    break
                txt = str(c.get("text") or "").strip()
                if not txt or not _matches_keywords(txt, keywords):
                    continue
                cid = str(c.get("cid") or txt[:64])
                if cid in seen:
                    continue
                seen.add(cid)
                user = c.get("user") if isinstance(c.get("user"), dict) else {}
                rows.append({
                    "title": txt[:120],
                    "item_url": "",
                    "price_text": "",
                    "metrics_text": f"赞 {c.get('digg_count', 0)}",
                    "author_or_shop": str(user.get("nickname") or user.get("unique_id") or ""),
                    "content_snippet": txt[:800],
                })

        raw_items = payload.get("itemList") or payload.get("item_list") or payload.get("data") or []
        if isinstance(raw_items, list):
            for wrapper in raw_items:
                if len(rows) >= limit or not isinstance(wrapper, dict):
                    break
                item = wrapper.get("item") if isinstance(wrapper.get("item"), dict) else wrapper
                vid = str(item.get("id") or "").strip()
                desc = str(item.get("desc") or "").strip()
                if not desc:
                    continue
                if kind == "lead" and not _matches_keywords(desc, keywords):
                    continue
                key = vid or desc[:80]
                if key in seen:
                    continue
                seen.add(key)
                author_obj = item.get("author") if isinstance(item.get("author"), dict) else {}
                handle = str(author_obj.get("uniqueId") or author_obj.get("nickname") or "")
                stats = item.get("stats") if isinstance(item.get("stats"), dict) else {}
                rows.append({
                    "title": desc[:180],
                    "item_url": f"https://www.tiktok.com/@{handle}/video/{vid}" if (handle and vid) else "",
                    "price_text": "",
                    "metrics_text": _fmt_metric_pair(
                        stats.get("diggCount"),
                        stats.get("collectCount"),
                        stats.get("commentCount"),
                    ),
                    "author_or_shop": str(author_obj.get("nickname") or handle),
                    "content_snippet": desc[:900],
                })
    return rows


def _parse_reddit_packets(
    packets: list[dict[str, Any]],
    kind: str,
    limit: int,
    keywords: list[str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _walk_listing(obj: Any) -> None:
        if len(rows) >= limit:
            return
        if isinstance(obj, list):
            for elem in obj:
                _walk_listing(elem)
            return
        if not isinstance(obj, dict):
            return
        data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
        children = data.get("children")
        if isinstance(children, list):
            for ch in children:
                if len(rows) >= limit or not isinstance(ch, dict):
                    break
                cdata = ch.get("data") if isinstance(ch.get("data"), dict) else {}
                title = str(cdata.get("title") or cdata.get("body") or "").strip()
                body = str(cdata.get("selftext") or cdata.get("body") or title).strip()
                if not title and not body:
                    continue
                if kind == "lead" and not _matches_keywords(f"{title} {body}", keywords):
                    continue
                rid = str(cdata.get("id") or title[:64])
                if rid in seen:
                    continue
                seen.add(rid)
                permalink = str(cdata.get("permalink") or "")
                rows.append({
                    "title": (title or body)[:180],
                    "item_url": f"https://www.reddit.com{permalink}" if permalink.startswith("/") else str(cdata.get("url") or ""),
                    "price_text": "",
                    "metrics_text": _fmt_metric_pair(cdata.get("ups"), 0, cdata.get("num_comments")),
                    "author_or_shop": str(cdata.get("author") or ""),
                    "content_snippet": body[:900],
                })

    for pkt in packets:
        _walk_listing(pkt.get("json"))
    return rows


def _parse_github_packets(
    packets: list[dict[str, Any]],
    kind: str,
    limit: int,
    keywords: list[str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pkt in packets:
        payload = pkt.get("json")
        if not isinstance(payload, dict):
            continue
        inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else payload
        items = inner.get("results") or inner.get("items") or []
        if not isinstance(items, list):
            continue
        for it in items:
            if len(rows) >= limit or not isinstance(it, dict):
                break
            title = str(it.get("hl_name") or it.get("full_name") or it.get("title") or it.get("name") or "").strip()
            title = re.sub(r"</?em>", "", title)
            desc = re.sub(r"</?em>", "", str(it.get("hl_trunc_description") or it.get("description") or it.get("body") or title).strip())
            if not title:
                continue
            if kind == "lead" and not _matches_keywords(f"{title} {desc}", keywords):
                continue
            if title in seen:
                continue
            seen.add(title)
            url = str(it.get("html_url") or "")
            if not url and "/" in title and " " not in title:
                url = f"https://github.com/{title}"
            stars = it.get("followers") or it.get("stargazers_count") or 0
            rows.append({
                "title": title[:180],
                "item_url": url,
                "price_text": "",
                "metrics_text": f"Stars {stars}" if stars else "",
                "author_or_shop": title.split("/", 1)[0] if "/" in title else "",
                "content_snippet": desc[:900],
            })
    return rows


def _parse_generic_ecommerce_packets(
    packets: list[dict[str, Any]],
    kind: str,
    limit: int,
    keywords: list[str],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _visit(node: Any, depth: int = 0) -> None:
        if len(rows) >= limit or depth > 6:
            return
        if isinstance(node, list):
            for elem in node[:80]:
                _visit(elem, depth + 1)
            return
        if not isinstance(node, dict):
            return

        title = node.get("title") or node.get("product_title") or node.get("goods_name") or node.get("item_title") or node.get("name")
        price = node.get("price") or node.get("sale_price") or node.get("min_price") or node.get("display_price")
        variants = node.get("variants")
        if price is None and isinstance(variants, list) and variants and isinstance(variants[0], dict):
            price = variants[0].get("price")

        review_body = node.get("review_body") or node.get("comment") or node.get("content")
        if kind == "product" and isinstance(title, str) and title.strip() and price is not None:
            clean_title = title.strip()[:180]
            if clean_title not in seen and _matches_keywords(clean_title, keywords):
                seen.add(clean_title)
                handle = str(node.get("handle") or "")
                url = str(node.get("url") or node.get("product_url") or node.get("item_url") or "")
                if not url and handle:
                    url = f"/products/{handle}"
                rows.append({
                    "title": clean_title,
                    "item_url": url if url.startswith("http") else "",
                    "price_text": str(price)[:60],
                    "metrics_text": str(node.get("sales") or node.get("rating") or ""),
                    "author_or_shop": str(node.get("vendor") or node.get("shop_name") or node.get("brand") or ""),
                    "content_snippet": str(node.get("body_html") or node.get("description") or clean_title)[:600],
                })
                return
        elif kind == "lead" and isinstance(review_body, str) and len(review_body.strip()) >= 6:
            txt = review_body.strip()
            if txt[:80] not in seen and _matches_keywords(txt, keywords):
                seen.add(txt[:80])
                rows.append({
                    "title": txt[:140],
                    "item_url": "",
                    "price_text": "",
                    "metrics_text": "",
                    "author_or_shop": str(node.get("author") or node.get("nickname") or node.get("user_name") or ""),
                    "content_snippet": txt[:800],
                })
                return

        for val in node.values():
            if isinstance(val, (dict, list)):
                _visit(val, depth + 1)

    for pkt in packets:
        _visit(pkt.get("json"))
    return rows


BUILTIN_ADAPTERS: tuple[SiteAdapterSpec, ...] = (
    SiteAdapterSpec(
        id="xiaohongshu",
        name="小红书 (搜索/发现流/评论区/创作中心被动 JSON)",
        domains=("xiaohongshu.com", "xhslink.com"),
        url_patterns=(
            "/api/sns/web/v1/search/notes",
            "/api/sns/web/v1/homefeed",
            "/api/sns/web/v1/feed",
            "/api/sns/web/v2/comment/",
            "/api/sns/web/v1/comment/",
            "/api/galaxy/creator/",
        ),
        parser=_parse_xiaohongshu_packets,
    ),
    SiteAdapterSpec(
        id="tiktok",
        name="TikTok (搜索视频/主页流/评论列表被动 JSON)",
        domains=("tiktok.com",),
        url_patterns=(
            "/api/search/item/full/",
            "/api/recommend/item_list/",
            "/api/post/item_list/",
            "/api/comment/list/",
        ),
        parser=_parse_tiktok_packets,
    ),
    SiteAdapterSpec(
        id="reddit",
        name="Reddit (帖子列表与评论树 JSON)",
        domains=("reddit.com",),
        url_patterns=(".json", "/svc/shreddit/"),
        parser=_parse_reddit_packets,
    ),
    SiteAdapterSpec(
        id="github",
        name="GitHub (仓库搜索/Issues JSON)",
        domains=("github.com",),
        url_patterns=("/search", "/issues", "/discussions"),
        parser=_parse_github_packets,
    ),
    SiteAdapterSpec(
        id="generic_ecommerce",
        name="跨境电商通用商品与评价 JSON 嗅探 (Shopify/Amazon/Shopee/Temu)",
        domains=("myshopify.com", "shopee.", "temu.com", "aliexpress.com", "amazon."),
        url_patterns=("products.json", "/api/", "/graphql", "search", "recommend", "review"),
        parser=_parse_generic_ecommerce_packets,
    ),
)


# ---------------------------------------------------------------------------
# Layer 0: Hot-Patchable Custom Adapters (<FPBROWSER_HOME>/data/adapters/*.py)
# ---------------------------------------------------------------------------

_CUSTOM_CACHE: dict[str, tuple[float, SiteAdapterSpec]] = {}


def get_custom_adapters_dir() -> Path:
    return get_data_dir() / "adapters"


def load_custom_adapters(adapters_dir: Path | None = None) -> list[SiteAdapterSpec]:
    """Hot-load user `.py` adapters on mtime change without restarting FPBrowser."""
    folder = adapters_dir or get_custom_adapters_dir()
    if not folder.is_dir():
        return []

    loaded: list[SiteAdapterSpec] = []
    seen_paths: set[str] = set()
    for py_file in sorted(folder.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        key = str(py_file.resolve())
        seen_paths.add(key)
        try:
            mtime = py_file.stat().st_mtime
            cached = _CUSTOM_CACHE.get(key)
            if cached is not None and cached[0] == mtime:
                loaded.append(cached[1])
                continue

            mod_name = f"fpbrowser_custom_adapter_{py_file.stem}_{int(mtime * 1000)}"
            spec = importlib.util.spec_from_file_location(mod_name, py_file)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            meta = getattr(module, "ADAPTER_SPEC", None)
            parse_fn = getattr(module, "parse_network_packets", None)
            if not isinstance(meta, dict) or not callable(parse_fn):
                logger.warning("Skipping custom adapter %s: missing ADAPTER_SPEC or parse_network_packets", py_file.name)
                continue

            adapter = SiteAdapterSpec(
                id=str(meta.get("id") or py_file.stem).strip(),
                name=str(meta.get("name") or py_file.stem).strip(),
                domains=tuple(str(d).lower().strip() for d in (meta.get("domains") or []) if str(d).strip()),
                url_patterns=tuple(str(p).strip() for p in (meta.get("url_patterns") or []) if str(p).strip()),
                parser=parse_fn,
                source="custom_hotpatch",
                file_path=str(py_file.name),
            )
            _CUSTOM_CACHE[key] = (mtime, adapter)
            loaded.append(adapter)
        except Exception as exc:
            logger.warning("Failed hot-loading custom adapter %s: %s", py_file.name, exc)

    for stale in set(_CUSTOM_CACHE) - seen_paths:
        _CUSTOM_CACHE.pop(stale, None)
    return loaded


def list_site_adapters(adapters_dir: Path | None = None) -> list[dict[str, Any]]:
    custom = load_custom_adapters(adapters_dir)
    all_specs = [*custom, *BUILTIN_ADAPTERS]
    return [
        {
            "id": a.id,
            "name": a.name,
            "domains": list(a.domains),
            "url_patterns": list(a.url_patterns),
            "source": a.source,
            "file_path": a.file_path,
        }
        for a in all_specs
    ]


def match_adapters_for_url(target_url: str, *, adapters_dir: Path | None = None) -> list[SiteAdapterSpec]:
    host = (urlsplit(target_url).hostname or "").lower()
    if not host:
        return []
    matched: list[SiteAdapterSpec] = []
    for spec in [*load_custom_adapters(adapters_dir), *BUILTIN_ADAPTERS]:
        if any(host == dom or host.endswith("." + dom) or (dom.endswith(".") and dom in host) for dom in spec.domains):
            matched.append(spec)
    return matched


# ---------------------------------------------------------------------------
# Layer 1: Zero-`Runtime.enable` Raw CDP Passive Network JSON Capture
# ---------------------------------------------------------------------------

async def _resolve_page_ws_url(cdp_url: str) -> str | None:
    """Pick an active `type == 'page'` WebSocket URL (never `browser_ui` or workbench)."""
    base = (cdp_url or "").rstrip("/")
    if not base:
        return None
    timeout = aiohttp.ClientTimeout(total=3.0)
    async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as session:
        async with session.get(f"{base}/json/list") as resp:
            if resp.status != 200:
                return None
            targets = await resp.json()
        if isinstance(targets, list):
            for t in targets:
                if (
                    isinstance(t, dict)
                    and t.get("type") == "page"
                    and t.get("webSocketDebuggerUrl")
                    and not is_workbench(str(t.get("url") or ""))
                ):
                    return str(t["webSocketDebuggerUrl"])
            # Fallback to any page target if only workbench/blank exists
            for t in targets:
                if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    return str(t["webSocketDebuggerUrl"])
        # Create a fresh page target via browser WS if none exists
        async with session.get(f"{base}/json/version") as vresp:
            if vresp.status != 200:
                return None
            vdata = await vresp.json()
            bws = vdata.get("webSocketDebuggerUrl")
            if not bws:
                return None
        async with session.ws_connect(bws) as ws:
            await ws.send_json({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank"}})
            reply = await ws.receive_json()
            tid = reply.get("result", {}).get("targetId")
        if tid:
            async with session.get(f"{base}/json/list") as resp2:
                targets2 = await resp2.json()
                for t in targets2 or []:
                    if isinstance(t, dict) and t.get("id") == tid and t.get("webSocketDebuggerUrl"):
                        return str(t["webSocketDebuggerUrl"])
    return None


async def capture_passive_network_json(
    cdp_url: str,
    target_url: str,
    *,
    url_patterns: tuple[str, ...] | list[str] = (),
    wait_sec: float = 7.5,
    settle_sec: float = 0.45,
    max_packets: int = 18,
) -> dict[str, Any]:
    """Navigate and sniff XHR/Fetch JSON responses via raw CDP without calling Runtime.enable."""
    page_ws = await _resolve_page_ws_url(cdp_url)
    if not page_ws:
        return {"ok": False, "reason": "no_page_ws", "packets": [], "nav_status": None, "final_url": target_url}

    patterns_low = tuple(p.lower() for p in url_patterns if p)
    candidate_reqs: dict[str, dict[str, Any]] = {}
    pending_body_calls: dict[int, dict[str, Any]] = {}
    packets: list[dict[str, Any]] = []
    nav_status: int | None = None
    final_url = target_url
    load_fired = False
    first_packet_at: float | None = None
    msg_id = 10

    def _next_id() -> int:
        nonlocal msg_id
        msg_id += 1
        return msg_id

    def _url_matches(u: str, mime: str, rtype: str) -> bool:
        ulow = u.lower()
        mlow = (mime or "").lower()
        if patterns_low and any(pat in ulow for pat in patterns_low):
            return True
        if not patterns_low and ("json" in mlow or rtype in ("XHR", "Fetch")):
            return True
        return False

    async with websockets.connect(page_ws, max_size=32 * 1024 * 1024, open_timeout=4.0, close_timeout=1.5) as ws:
        try:
            await ws.send(json.dumps({"id": 1, "method": "Page.enable"}))
            await ws.send(
                json.dumps({
                    "id": 2,
                    "method": "Network.enable",
                    "params": {"maxTotalBufferSize": 12_000_000, "maxResourceBufferSize": 6_000_000},
                })
            )
            await ws.send(json.dumps({"id": 3, "method": "Page.navigate", "params": {"url": target_url}}))

            deadline = time.monotonic() + max(1.5, float(wait_sec))
            while time.monotonic() < deadline and len(packets) < max_packets:
                if load_fired and first_packet_at is not None and not pending_body_calls:
                    if (time.monotonic() - first_packet_at) >= settle_sec:
                        break
                remaining = max(0.08, min(0.35, deadline - time.monotonic()))
                try:
                    raw_msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    if load_fired and packets and not pending_body_calls:
                        break
                    continue

                msg = json.loads(raw_msg)
                # Response to Network.getResponseBody
                if "id" in msg and msg["id"] in pending_body_calls:
                    meta = pending_body_calls.pop(msg["id"])
                    res = msg.get("result")
                    if isinstance(res, dict) and res.get("body"):
                        body_str = res["body"]
                        if res.get("base64Encoded"):
                            try:
                                body_str = base64.b64decode(body_str).decode("utf-8", errors="replace")
                            except Exception:
                                body_str = ""
                        body_trim = body_str.lstrip()
                        if body_trim.startswith(("{", "[")):
                            try:
                                parsed_json = json.loads(body_trim)
                                packets.append({
                                    "url": meta["url"],
                                    "status": meta["status"],
                                    "json": parsed_json,
                                })
                                if first_packet_at is None:
                                    first_packet_at = time.monotonic()
                            except Exception:
                                pass
                    continue

                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "Page.loadEventFired":
                    load_fired = True
                elif method == "Page.frameNavigated":
                    frame = params.get("frame") or {}
                    if not frame.get("parentId") and frame.get("url"):
                        final_url = str(frame["url"])
                elif method == "Network.responseReceived":
                    resp = params.get("response") or {}
                    rurl = str(resp.get("url") or "")
                    status = int(resp.get("status") or 0)
                    rtype = str(params.get("type") or "")
                    mime = str(resp.get("mimeType") or "")
                    if rtype == "Document" and nav_status is None:
                        nav_status = status
                        if rurl.startswith("http"):
                            final_url = rurl
                    if 200 <= status < 300 and _url_matches(rurl, mime, rtype):
                        req_id = str(params.get("requestId") or "")
                        if req_id:
                            candidate_reqs[req_id] = {"url": rurl, "status": status}
                elif method == "Network.loadingFinished":
                    req_id = str(params.get("requestId") or "")
                    meta = candidate_reqs.pop(req_id, None)
                    if meta is not None and len(packets) + len(pending_body_calls) < max_packets:
                        cid = _next_id()
                        pending_body_calls[cid] = meta
                        await ws.send(
                            json.dumps({
                                "id": cid,
                                "method": "Network.getResponseBody",
                                "params": {"requestId": req_id},
                            })
                        )
        finally:
            try:
                await ws.send(json.dumps({"id": 9998, "method": "Network.disable"}))
                await ws.send(json.dumps({"id": 9999, "method": "Page.disable"}))
            except Exception:
                pass

    return {
        "ok": True,
        "runtime_enabled": False,
        "final_url": final_url,
        "nav_status": nav_status,
        "packet_count": len(packets),
        "packets": packets,
    }


async def extract_via_passive_adapters(
    cdp_url: str,
    target_url: str,
    *,
    kind: str = "product",
    limit: int = 25,
    keywords: list[str] | None = None,
    wait_sec: float = 6.5,
    adapters_dir: Path | None = None,
) -> dict[str, Any]:
    """Attempt Layer 0 (hot-patched) + Layer 1 (built-in passive CDP JSON) extraction first."""
    matched = match_adapters_for_url(target_url, adapters_dir=adapters_dir)
    if not matched:
        return {"matched": False, "rows": [], "adapter_id": "", "packet_count": 0, "runtime_enabled": False}

    patterns: list[str] = []
    for spec in matched:
        for pat in spec.url_patterns:
            if pat not in patterns:
                patterns.append(pat)

    capture = await capture_passive_network_json(
        cdp_url,
        target_url,
        url_patterns=patterns,
        wait_sec=wait_sec,
    )
    if not capture.get("ok"):
        return {
            "matched": True,
            "rows": [],
            "adapter_id": matched[0].id,
            "packet_count": 0,
            "runtime_enabled": False,
            "nav_status": capture.get("nav_status"),
            "final_url": capture.get("final_url") or target_url,
        }

    kw_list = list(keywords or [])
    packets = capture.get("packets") or []
    for spec in matched:
        try:
            parsed_rows = spec.parser(packets, kind, limit, kw_list)
        except Exception as exc:
            logger.warning("Adapter %s parser raised: %s", spec.id, exc)
            parsed_rows = []
        if parsed_rows:
            return {
                "matched": True,
                "adapter_id": spec.id,
                "adapter_source": spec.source,
                "packet_count": len(packets),
                "runtime_enabled": False,
                "nav_status": capture.get("nav_status"),
                "final_url": capture.get("final_url") or target_url,
                "rows": parsed_rows[:limit],
            }

    return {
        "matched": True,
        "adapter_id": matched[0].id,
        "adapter_source": matched[0].source,
        "packet_count": len(packets),
        "runtime_enabled": False,
        "nav_status": capture.get("nav_status"),
        "final_url": capture.get("final_url") or target_url,
        "rows": [],
    }
