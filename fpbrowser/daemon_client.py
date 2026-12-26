"""Loopback-only client for the existing FPBrowser REST service."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .config import DEFAULT_API_HOST, DEFAULT_API_PORT, get_home_dir
from .profiles import SAFE_ID_RE
from .security_http import is_loopback_host

DEFAULT_API_URL = f"http://{DEFAULT_API_HOST}:{DEFAULT_API_PORT}"


def _recorded_desktop_url() -> str | None:
    """Read the desktop's hint without creating data/ or trusting it as a URL."""
    try:
        path = get_home_dir() / "data" / "desktop_instance.json"
        record = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(record, dict):
            return None
        host = record.get("host", DEFAULT_API_HOST)
        port = record.get("port")
        if not isinstance(host, str) or not is_loopback_host(host):
            return None
        if type(port) is not int or not 1 <= port <= 65535:
            return None
        return str(httpx.URL(scheme="http", host=host.strip().strip("[]"), port=port))
    except (OSError, ValueError, RecursionError, httpx.InvalidURL):
        return None


def profile_path(profile_id: str) -> str:
    if not SAFE_ID_RE.fullmatch(profile_id):
        raise ValueError("Invalid profile ID")
    return f"/profiles/{profile_id}"


def path_segment(value: str) -> str:
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError("Invalid resource ID")
    return quote(value, safe="")


class DaemonClient:
    """A successful probe binds the caller to one daemon; never retry a mutation locally."""

    def __init__(self, base_url: str | None = None, token: str | None = None):
        configured = base_url or os.getenv("FPBROWSER_API_URL")
        self._auto_discover = not configured
        try:
            url = httpx.URL(configured or DEFAULT_API_URL)
        except httpx.InvalidURL:
            raise ValueError("FPBROWSER_API_URL must be a local HTTP(S) service URL") from None
        if (
            url.scheme not in {"http", "https"} or not is_loopback_host(url.host)
            or url.userinfo or url.query or url.fragment
        ):
            raise ValueError("FPBROWSER_API_URL must be a local HTTP(S) service URL")
        self.base_url = str(url).rstrip("/")
        self._token = token if token is not None else os.getenv("FPBROWSER_API_TOKEN")
        self.info: dict[str, Any] | None = None

    async def request(
        self, method: str, path: str, body: dict[str, Any] | None = None, *,
        params: dict[str, Any] | None = None, timeout: float = 60.0,
    ) -> dict[str, Any]:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Expected a local API path")
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        async with httpx.AsyncClient(trust_env=False, timeout=timeout, headers=headers) as http:
            response = await http.request(method, self.base_url + path, json=body, params=params)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Unexpected FPBrowser response")
        return result

    async def probe_live_daemon(self) -> dict[str, Any] | None:
        """Only a failed read-only default probe can redirect discovery to Desktop."""
        self.info = await self._probe()
        if self.info is None and self._auto_discover:
            url = _recorded_desktop_url()
            if url and url != self.base_url:
                candidate = type(self)(url, token=self._token)
                info = await candidate._probe()
                if info is not None and info.get("desktop_mode", True) is True:
                    self.base_url, self.info = candidate.base_url, info
        if self.info is not None:
            self._auto_discover = False
        return self.info

    async def _probe(self) -> dict[str, Any] | None:
        """Accept our service marker or the distinctive stdio config of pre-v2 servers."""
        try:
            info = await self.request("GET", "/system/info", timeout=0.8)
        except (httpx.ConnectError, httpx.ConnectTimeout, ValueError):
            return None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (404, 405):
                return None
            # A protected or temporarily unhealthy daemon is not an empty port.
            raise
        config = info.get("mcp_stdio_config")
        servers = config.get("mcpServers") if isinstance(config, dict) else None
        if info.get("service") == "fpbrowser" or (isinstance(servers, dict) and "fpbrowser" in servers):
            return info
        return None

    @classmethod
    async def discover(cls) -> DaemonClient | None:
        client = cls()
        info = await client.probe_live_daemon()
        if info is None:
            return None
        # Never combine the local SQLite stores with a different desktop installation.
        config = info.get("mcp_stdio_config") or {}
        servers = config.get("mcpServers") if isinstance(config, dict) else None
        entry = servers.get("fpbrowser") if isinstance(servers, dict) else None
        home = entry.get("cwd") if isinstance(entry, dict) else None
        if home and Path(home) != get_home_dir():
            raise RuntimeError("Daemon home differs from this installation; check FPBROWSER_HOME")
        return client

    async def running(self) -> dict[str, Any]:
        items = (await self.request("GET", "/health"))["running"]
        return {"running": items, "count": len(items)}

    async def start(
        self,
        profile_id: str,
        headless: bool | None = None,
        rotate_fingerprint: bool | None = None,
        silent: bool | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"headless": headless}
        if rotate_fingerprint is not None:
            payload["rotate_fingerprint"] = bool(rotate_fingerprint)
        if silent is not None:
            payload["silent"] = bool(silent)
        if actor is not None:
            payload["actor"] = str(actor)
        return await self.request("POST", profile_path(profile_id) + "/start", payload)

    async def set_visibility(
        self, profile_ids: list[str] | None, *, visible: bool, focus: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"visible": visible, "focus": focus}
        if profile_ids is not None:
            payload["ids"] = profile_ids
        return await self.request("POST", "/profiles/batch/visibility", payload)

    async def stop(self, profile_id: str) -> dict[str, Any]:
        return await self.request("POST", profile_path(profile_id) + "/stop", {})

    async def run_workflow(
        self, workflow_id: str, profile_ids: list[str], variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self.request(
            "POST", f"/rpa/workflows/{path_segment(workflow_id)}/run",
            {"profile_ids": profile_ids, "variables": variables, "wait": True}, timeout=3600,
        )


async def probe_live_daemon() -> dict[str, Any] | None:
    """Read-only availability check. Use discover() when choosing a process owner."""
    try:
        return await DaemonClient().probe_live_daemon()
    except httpx.HTTPError:
        return None
