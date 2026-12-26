"""Validation and OTP/link extraction for explicitly configured profile mailbox URLs."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import aiohttp


def resolve_profile_email_api_url(profile: Any, override_url: str | None = None) -> str:
    """Only treat an explicit setting as an endpoint, never notes or browsing URLs."""
    for value in (override_url, getattr(profile, "email_api_url", "")):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def validate_email_api_url(url: str, *, allow_loopback: bool = False) -> str:
    """Check URL syntax and literal destinations, without resolving DNS or following URLs."""
    invalid = "Invalid email API URL"
    if not isinstance(url, str):
        raise ValueError(invalid)
    url = url.strip()
    if re.search(r"[\s\x00-\x1f\x7f\\]", url):
        raise ValueError(invalid)
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").encode("idna").decode("ascii").lower().removesuffix(".")
        port = parts.port
    except (ValueError, UnicodeError):
        raise ValueError(invalid) from None
    if (parts.scheme not in ("http", "https") or not host or parts.username is not None
            or port == 0 or parts.netloc.endswith(":") or "%" in host):
        raise ValueError(invalid)

    local = host == "localhost" or host.endswith(".localhost")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        # Reject ambiguous integer, shortened, octal and hex forms of IPv4.
        labels = host.split(".")
        if (len(host) > 253 or all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", s) for s in labels)
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s) for s in labels)):
            raise ValueError(invalid)
    else:
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        local = addr.is_loopback or addr.is_link_local or addr.is_unspecified
    if local and not allow_loopback:
        raise ValueError("Email API URL cannot target loopback or link-local addresses")
    return url


_OTP_KEYWORD_RE = re.compile(
    r"(?:验证码|校验码|动态码|确认码|安全码|인증번호|verification\s*code|security\s*code|"
    r"confirmation\s*code|one[-\s]*time\s*(?:password|code)|otp|pin|\bcode\b)"
    r"[^0-9A-Za-z]{0,28}([0-9]{4,8}|(?=[A-Z0-9]{6}\b)(?=[A-Z0-9]*[0-9])[A-Z0-9]{6})",
    re.IGNORECASE,
)
_STANDALONE_OTP_RE = re.compile(
    r"(?<![#0-9A-Za-z_-])([0-9]{4,8})(?!(?:px|ms|kb|mb|gb|%|-[0-9]{1,2}\b|[0-9A-Za-z]))",
    re.IGNORECASE,
)
_HREF_RE = re.compile(r"""href\s*=\s*["'](https?://[^"'<>\\\s]+)["']""", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.IGNORECASE)
_ASSET_EXT = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".css", ".js", ".woff", ".woff2")


def _strip_html(raw: str) -> str:
    cleaned = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return html.unescape(re.sub(r"\s+", " ", cleaned)).strip()


def _collect_messages(payload: Any) -> list[dict[str, str]]:
    if isinstance(payload, str):
        stripped = payload.strip()
        if stripped.startswith(("{", "[")):
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                return [{"subject": "", "sender": "", "raw": payload}]
        else:
            return [{"subject": "", "sender": "", "raw": payload}]
    if isinstance(payload, list):
        out: list[dict[str, str]] = []
        for item in payload:
            out.extend(_collect_messages(item))
        return out
    if isinstance(payload, dict):
        for list_key in ("emails", "messages", "data", "items", "list", "results", "mail"):
            sub = payload.get(list_key)
            if isinstance(sub, (list, dict)):
                nested = _collect_messages(sub)
                if nested:
                    return nested
        subject = str(payload.get("subject") or payload.get("title") or "")
        sender = str(payload.get("from") or payload.get("sender") or payload.get("from_address") or "")
        parts = [
            str(payload.get(k) or "")
            for k in ("code", "otp", "subject", "text", "body", "content", "html", "message")
            if payload.get(k) is not None
        ]
        raw = "\n".join(p for p in parts if p)
        return [{"subject": subject, "sender": sender, "raw": raw}] if raw else []
    return []


def extract_code_or_link_from_payload(
    payload: Any,
    *,
    mode: str = "otp",
    pattern: str | None = None,
    subject_contains: str | None = None,
    sender_contains: str | None = None,
    ignore_values: Sequence[str] = (),
) -> dict[str, str] | None:
    """Extract an OTP code or confirmation link from JSON, HTML, or plain-text inbox data."""
    norm_mode = (mode or "otp").strip().lower()
    if norm_mode not in ("otp", "link"):
        raise ValueError("mode must be 'otp' or 'link'")
    ignored = {str(v).strip().lower() for v in ignore_values if str(v).strip()}
    custom_re = re.compile(pattern) if pattern else None

    for msg in _collect_messages(payload):
        subj = msg["subject"]
        sender = msg["sender"]
        raw = msg["raw"]
        plain = _strip_html(raw)
        haystack = f"{subj}\n{plain}"
        if subject_contains and subject_contains.lower() not in haystack.lower():
            continue
        if sender_contains and sender_contains.lower() not in sender.lower():
            continue

        if custom_re is not None:
            m = custom_re.search(raw if norm_mode == "link" else haystack)
            if m:
                val = (m.group(1) if m.lastindex else m.group(0)).strip()
                if val and val.lower() not in ignored:
                    return {"value": val, "mode": norm_mode, "subject": subj, "sender": sender}
            continue

        if norm_mode == "otp":
            for m in _OTP_KEYWORD_RE.finditer(haystack):
                code = m.group(1).strip()
                if code.lower() not in ignored:
                    return {"value": code, "mode": "otp", "subject": subj, "sender": sender}
            for m in _STANDALONE_OTP_RE.finditer(haystack):
                code = m.group(1).strip()
                if code.lower() in ignored:
                    continue
                if len(code) == 4 and 1990 <= int(code) <= 2035:
                    continue
                return {"value": code, "mode": "otp", "subject": subj, "sender": sender}
        else:
            urls = [html.unescape(u) for u in (*_HREF_RE.findall(raw), *_URL_RE.findall(plain))]
            candidates: list[str] = []
            for u in urls:
                u_clean = u.rstrip(").,;\"'>")
                low = u_clean.lower().split("?", 1)[0]
                if low.endswith(_ASSET_EXT) or any(x in u_clean.lower() for x in ("unsubscribe", "privacy")):
                    continue
                if u_clean.lower() not in ignored and u_clean not in candidates:
                    candidates.append(u_clean)
            preferred = [
                u for u in candidates
                if any(k in u.lower() for k in ("verify", "confirm", "activate", "token", "auth", "code", "magic", "callback"))
            ]
            chosen = (preferred or candidates or [None])[0]
            if chosen:
                return {"value": chosen, "mode": "link", "subject": subj, "sender": sender}
    return None


async def fetch_profile_email_code(
    profile: Any,
    *,
    api_url: str | None = None,
    mode: str = "otp",
    pattern: str | None = None,
    subject_contains: str | None = None,
    sender_contains: str | None = None,
    timeout_ms: int = 10000,
    poll_interval_ms: int = 2000,
    allow_loopback: bool = False,
) -> dict[str, Any]:
    """Poll a profile's explicitly configured mailbox API URL for an OTP or link."""
    raw_url = resolve_profile_email_api_url(profile, api_url)
    if not raw_url:
        raise ValueError("该环境尚未配置邮箱取信 API 链接")
    checked_url = validate_email_api_url(raw_url, allow_loopback=allow_loopback)
    account = str(getattr(profile, "account_user", "") or "")
    ignore = [account, account.split("@", 1)[0] if "@" in account else ""]
    deadline = time.monotonic() + max(0.0, min(60.0, float(timeout_ms) / 1000.0))
    interval_s = max(0.2, min(10.0, float(poll_interval_ms) / 1000.0))

    req_timeout = aiohttp.ClientTimeout(total=min(8.0, max(2.0, float(timeout_ms) / 1000.0 or 5.0)))
    async with aiohttp.ClientSession(trust_env=False, timeout=req_timeout) as session:
        while True:
            async with session.get(checked_url, allow_redirects=False) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"邮箱取信接口返回 HTTP {resp.status}")
                text = await resp.text()
            matched = extract_code_or_link_from_payload(
                text,
                mode=mode,
                pattern=pattern,
                subject_contains=subject_contains,
                sender_contains=sender_contains,
                ignore_values=ignore,
            )
            if matched is not None:
                return {"ok": True, **matched}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("未在邮箱取信接口中找到匹配的验证码或链接")
            await asyncio.sleep(min(interval_s, remaining))
