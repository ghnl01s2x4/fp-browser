"""6-Point Anti-Association Store & Social Account Preflight Iron Gate.

Evaluates a browser profile before launching or operating high-value Xiaohongshu (小红书),
TikTok, Amazon, Shopee, or cross-border store accounts:
  1. Direct-IP leak block (must bind isolated proxy or Clash/Mihomo node).
  2. Cross-profile exit-IP / node collision cap (default max_per_ip = 3).
  3. Residential ISP purity vs datacenter / dead proxy health.
  4. Optional fixed-IP drift lock (`bound_exit_ip` vs current exit IP).
  5. GeoIP / Timezone / Locale / WebRTC UDP leak alignment.
  6. Hardware fingerprint `seed` uniqueness across all active profiles.
"""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlparse

from .geoip import resolve_exit_ip
from .hibernation import HibernationStore
from .profiles import SAFE_ID_RE


def _extract_proxy_host_port(proxy_url: str) -> str:
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        parsed = urlparse(raw)
        if parsed.hostname:
            return f"{parsed.hostname.lower()}:{parsed.port}" if parsed.port else parsed.hostname.lower()
    except Exception:
        pass
    return ""


def _resolve_profile_network_info(manager: Any, profile: Any) -> dict[str, Any]:
    proxy_rec = None
    if getattr(profile, "proxy_id", None) and getattr(manager, "proxies", None) is not None:
        proxy_rec = manager.proxies.get(profile.proxy_id)

    proxy_url = ""
    last_exit_ip = ""
    last_check_ok: bool | None = None
    proxy_id = getattr(profile, "proxy_id", None) or ""

    if proxy_rec is not None:
        to_url_fn = getattr(proxy_rec, "to_url", None) or getattr(proxy_rec, "to_proxy_url", None)
        proxy_url = to_url_fn() if callable(to_url_fn) else ""
        last_exit_ip = str(getattr(proxy_rec, "last_exit_ip", "") or "").strip()
        last_check_ok = getattr(proxy_rec, "last_check_ok", None)
    elif getattr(profile, "proxy", None):
        proxy_url = str(profile.proxy).strip()

    clash_node = str(getattr(profile, "clash_node", "") or "").strip()
    rb = manager.get_running(profile.id) if hasattr(manager, "get_running") else None
    if rb is not None:
        if getattr(rb, "webrtc_ip", None) and not last_exit_ip:
            last_exit_ip = str(rb.webrtc_ip).strip()
        if getattr(rb, "clash_node", None) and not clash_node:
            clash_node = str(rb.clash_node).strip()
        if getattr(rb, "proxy", None) and not proxy_url:
            proxy_url = str(rb.proxy).strip()

    host_port = _extract_proxy_host_port(proxy_url)
    purity_tier = "unknown"
    settings = getattr(manager, "settings", None)
    if settings is not None and proxy_id:
        purity_map = settings.get("proxy_purity_map", {})
        if isinstance(purity_map, dict) and isinstance(purity_map.get(proxy_id), dict):
            purity_tier = str(purity_map[proxy_id].get("tier") or "unknown")

    return {
        "has_network_isolation": bool(proxy_url or clash_node),
        "proxy_id": proxy_id,
        "proxy_url": proxy_url,
        "host_port": host_port,
        "clash_node": clash_node,
        "last_exit_ip": last_exit_ip,
        "last_check_ok": last_check_ok,
        "purity_tier": purity_tier,
    }


def _evaluate_preflight_sync(
    manager: Any,
    hib_store: HibernationStore,
    profile_id: str,
    *,
    lock_current_ip: bool = False,
    max_per_ip: int = 3,
    probed_ip: str = "",
) -> dict[str, Any]:
    if not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id):
        raise ValueError("Invalid profile_id")
    profile = manager.store.get(profile_id)
    if profile is None:
        raise KeyError(f"Profile {profile_id!r} not found")

    all_profiles = manager.store.list()
    net = _resolve_profile_network_info(manager, profile)
    current_ip = (probed_ip or net["last_exit_ip"] or "").strip()

    flags = hib_store.get_flags(profile_id)
    if lock_current_ip and current_ip:
        flags = hib_store.set_flags(
            profile_id,
            bound_exit_ip=current_ip,
            store_guard_enabled=True,
        )

    bound_ip = str(flags.get("bound_exit_ip") or "").strip()
    checks: list[dict[str, Any]] = []
    recommendations: list[str] = []

    # 1. Direct-IP Leak Block
    if net["has_network_isolation"]:
        route_desc = f"Clash 节点 ({net['clash_node']})" if net["clash_node"] else f"独立代理 ({net['host_port'] or '已绑定'})"
        checks.append({
            "id": "proxy_isolated",
            "label": "独立代理与防直连隔离",
            "passed": True,
            "severity": "ok",
            "detail": f"已绑定 {route_desc}，已阻断本机宽带直连泄漏。",
        })
    else:
        checks.append({
            "id": "proxy_isolated",
            "label": "独立代理与防直连隔离",
            "passed": False,
            "severity": "critical",
            "detail": "当前环境未绑定任何代理或订阅节点，启动将暴露本机真实 IP！",
        })
        recommendations.append("在打开高价值社媒或店铺环境前，请先绑定独立住宅代理或专属订阅节点。")

    # 2. Cross-Profile Exit-IP / Node Collision Cap
    peers: list[str] = []
    my_key = current_ip or net["proxy_id"] or net["host_port"] or net["clash_node"]
    if my_key:
        for other in all_profiles:
            if other.id == profile.id:
                continue
            onet = _resolve_profile_network_info(manager, other)
            same = False
            if current_ip and onet["last_exit_ip"] and onet["last_exit_ip"] == current_ip:
                same = True
            elif net["proxy_id"] and onet["proxy_id"] == net["proxy_id"]:
                same = True
            elif net["host_port"] and onet["host_port"] == net["host_port"]:
                same = True
            elif net["clash_node"] and onet["clash_node"] == net["clash_node"]:
                same = True
            if same:
                peers.append(f"#{other.seq_no} {other.name}")

    shared_count = 1 + len(peers)
    eff_cap = max(1, int(max_per_ip))
    if not my_key:
        checks.append({
            "id": "ip_reuse_budget",
            "label": f"同出口复用配额 (上限 {eff_cap})",
            "passed": False,
            "severity": "warn",
            "detail": "尚未配置独立出口，无法核算同 IP 账号密度。",
        })
    elif shared_count <= eff_cap:
        checks.append({
            "id": "ip_reuse_budget",
            "label": f"同出口复用配额 (上限 {eff_cap})",
            "passed": True,
            "severity": "ok",
            "detail": f"当前出口共绑定 {shared_count}/{eff_cap} 个环境，符合防关联密度上限。",
        })
    else:
        sample = "、".join(peers[:3])
        checks.append({
            "id": "ip_reuse_budget",
            "label": f"同出口复用配额 (上限 {eff_cap})",
            "passed": False,
            "severity": "warn",
            "detail": f"当前出口已复用 {shared_count} 个环境（超出上限 {eff_cap}）：{sample}",
        })
        recommendations.append(f"建议将该出口下的环境控制在 {eff_cap} 个以内，避免多账号同 IP 批量触发平台风控。")

    # 3. Proxy Health & Residential ISP Purity
    tier = net["purity_tier"]
    if net["last_check_ok"] is False or tier == "dead":
        checks.append({
            "id": "proxy_purity",
            "label": "代理连通性与住宅纯净度",
            "passed": False,
            "severity": "critical",
            "detail": "绑定的代理最近一次测速失败或已失效，强行打开可能导致断网或异常重连。",
        })
        recommendations.append("请在代理池重新测速或更换存活的住宅 ISP 代理。")
    elif tier in ("datacenter", "flagged_proxy"):
        checks.append({
            "id": "proxy_purity",
            "label": "代理连通性与住宅纯净度",
            "passed": False,
            "severity": "warn",
            "detail": f"当前代理被识别为机房/高风险段 ({tier})，小红书与跨境店铺建议使用住宅 ISP 出口。",
        })
        recommendations.append("主号与店铺号建议优先分配住宅家宽 (clean_isp) 代理。")
    else:
        tier_label = "纯净住宅 ISP" if tier == "clean_isp" else ("已测速可用" if net["last_check_ok"] else "待测速核验")
        checks.append({
            "id": "proxy_purity",
            "label": "代理连通性与住宅纯净度",
            "passed": True,
            "severity": "ok",
            "detail": f"出口状态：{tier_label}" + (f" ({current_ip})" if current_ip else ""),
        })

    # 4. Fixed Exit-IP Drift Lock
    if bound_ip:
        if not current_ip:
            checks.append({
                "id": "exit_ip_drift_lock",
                "label": "固定出口 IP 漂移锁",
                "passed": False,
                "severity": "warn",
                "detail": f"已锁定固定 IP {bound_ip}，但当前尚未探测到实时出口 IP，建议开启实时测速核对。",
            })
        elif current_ip == bound_ip:
            checks.append({
                "id": "exit_ip_drift_lock",
                "label": "固定出口 IP 漂移锁",
                "passed": True,
                "severity": "ok",
                "detail": f"实时出口 IP ({current_ip}) 与锁定店铺 IP 完全一致。",
            })
        else:
            checks.append({
                "id": "exit_ip_drift_lock",
                "label": "固定出口 IP 漂移锁",
                "passed": False,
                "severity": "critical",
                "detail": f"出口 IP 发生漂移！锁定 IP 为 {bound_ip}，当前出口为 {current_ip}。",
            })
            recommendations.append("固定 IP 店铺号检测到出口漂移，请切回原静态住宅代理后再登录后台。")
    else:
        checks.append({
            "id": "exit_ip_drift_lock",
            "label": "固定出口 IP 漂移锁",
            "passed": True,
            "severity": "ok",
            "detail": "未启用强制固定 IP 锁（高优店铺可点击「锁定当前出口 IP」开启漂移拦截）。",
        })

    # 5. GeoIP / Timezone / Locale / WebRTC Alignment
    webrtc_udp = str(getattr(profile, "webrtc_udp", "") or "").strip().lower()
    geo_aligned = bool(getattr(profile, "geoip", False) or (getattr(profile, "timezone", None) and getattr(profile, "locale", None)))
    if net["has_network_isolation"] and webrtc_udp == "direct":
        checks.append({
            "id": "geo_locale_webrtc",
            "label": "时区语言与 WebRTC 防泄漏",
            "passed": False,
            "severity": "critical",
            "detail": "代理环境下开启了 WebRTC UDP direct，可能通过 STUN 暴露真实网卡地址！",
        })
        recommendations.append("请将环境的 WebRTC UDP 策略改为 block（默认安全模式）。")
    elif not geo_aligned:
        checks.append({
            "id": "geo_locale_webrtc",
            "label": "时区语言与 WebRTC 防泄漏",
            "passed": False,
            "severity": "warn",
            "detail": "未开启 GeoIP 自动对齐且未显式同时指定时区与语言，可能出现出口与系统时区不符。",
        })
        recommendations.append("建议开启「按出口 IP 自动匹配时区与语言 (GeoIP)」。")
    else:
        checks.append({
            "id": "geo_locale_webrtc",
            "label": "时区语言与 WebRTC 防泄漏",
            "passed": True,
            "severity": "ok",
            "detail": "已启用 GeoIP 时区/语言自动对齐，且代理下自动封堵非代理 WebRTC UDP。",
        })

    # 6. Hardware Fingerprint Seed Uniqueness
    seed = str(getattr(profile, "seed", "") or "").strip()
    disabled_seeds = {"", "host", "off", "false", "0", "disable", "disabled"}
    dup_peers = [
        f"#{p.seq_no} {p.name}"
        for p in all_profiles
        if p.id != profile.id and str(getattr(p, "seed", "") or "").strip() == seed
    ]
    if seed.lower() in disabled_seeds:
        checks.append({
            "id": "fingerprint_uniqueness",
            "label": "C++ 硬件指纹唯一种子",
            "passed": False,
            "severity": "critical",
            "detail": f"当前指纹种子处于关闭或宿主裸奔状态 ({seed or '空'})！",
        })
        recommendations.append("请为该环境重新生成独立的硬件指纹 Seed。")
    elif dup_peers:
        checks.append({
            "id": "fingerprint_uniqueness",
            "label": "C++ 硬件指纹唯一种子",
            "passed": False,
            "severity": "warn",
            "detail": f"指纹种子 {seed} 与其他环境重复：{'、'.join(dup_peers[:3])}",
        })
        recommendations.append("克隆或导入的环境建议更换独立指纹种子，确保 Canvas/Audio/WebGL 唯一。")
    else:
        checks.append({
            "id": "fingerprint_uniqueness",
            "label": "C++ 硬件指纹唯一种子",
            "passed": True,
            "severity": "ok",
            "detail": f"独立指纹种子 ({seed} · {profile.platform}) 全库唯一无碰撞。",
        })

    penalty = sum(
        40 if (not c["passed"] and c["severity"] == "critical")
        else 15 if (not c["passed"] and c["severity"] == "warn")
        else 0
        for c in checks
    )
    score = max(0, 100 - penalty)
    has_critical = any(not c["passed"] and c["severity"] == "critical" for c in checks)
    has_warn = any(not c["passed"] and c["severity"] == "warn" for c in checks)
    verdict = "block" if has_critical else ("warn" if has_warn else "safe")

    return {
        "profile_id": profile.id,
        "profile_name": profile.name,
        "seq_no": profile.seq_no,
        "platform": profile.platform,
        "verdict": verdict,
        "score": score,
        "can_proceed": verdict != "block",
        "bound_exit_ip": bound_ip,
        "current_exit_ip": current_ip,
        "shared_ip_count": shared_count,
        "shared_peers": peers[:10],
        "checks": checks,
        "recommendations": recommendations,
    }


async def run_profile_preflight(
    manager: Any,
    hib_store: HibernationStore,
    profile_id: str,
    *,
    lock_current_ip: bool = False,
    max_per_ip: int = 3,
    probe_live_ip: bool = False,
) -> dict[str, Any]:
    """Run 6-point anti-association preflight check, optionally probing live proxy exit IP first."""
    probed_ip = ""
    if probe_live_ip:
        prof = await asyncio.to_thread(manager.store.get, profile_id)
        if prof is not None:
            net = await asyncio.to_thread(_resolve_profile_network_info, manager, prof)
            if net["proxy_url"]:
                try:
                    probed_ip = str(await asyncio.to_thread(resolve_exit_ip, net["proxy_url"]) or "").strip()
                except Exception:
                    probed_ip = ""

    return await asyncio.to_thread(
        _evaluate_preflight_sync,
        manager,
        hib_store,
        profile_id,
        lock_current_ip=lock_current_ip,
        max_per_ip=max_per_ip,
        probed_ip=probed_ip,
    )
