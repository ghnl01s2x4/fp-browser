"""Offline browser environment & console self-check page (100% offline, zero external requests)."""

from __future__ import annotations

from html import escape

from aiohttp import web

_CSP = (
    "default-src 'none'; base-uri 'none'; form-action 'none'; "
    "img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
)

_PAGE = r"""<!doctype html>
<html lang="zh-CN"__THEME__>
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="__CSP__">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>FPBrowser · 离线环境与指纹自检</title>
<style>
  :root {
    color-scheme: light;
    --canvas: light-dark(#EDF2FA, #0F131A); --card: light-dark(#FFFFFF, #171C26);
    --text: light-dark(#17243C, #EDF3FF); --muted: light-dark(#5B6B84, #AAB8CF);
    --value: light-dark(#40516C, #C3D1E8); --line: light-dark(#E6ECF5, #2A3445);
    --blue: light-dark(#1858D7, #93B9FF); --tint: light-dark(#ECF3FF, #203456);
    --success: light-dark(#097551, #66DEB5); --pass: light-dark(#E8F9F2, #153A33);
    --danger: light-dark(#B62F45, #FFA0AC); --warn: light-dark(#FFF0F1, #462531);
  }
  @media (prefers-color-scheme: dark) { :root { color-scheme: dark } }
  :root[data-theme="light"] { color-scheme: light }
  :root[data-theme="dark"] { color-scheme: dark }
  * { box-sizing: border-box }
  body { margin:0; background:var(--canvas); color:var(--text); font:14px/1.55 "Segoe UI","Microsoft YaHei",sans-serif;
    font-variant-numeric:tabular-nums; overflow-wrap:anywhere }
  main { margin:auto; max-width:1160px; padding:clamp(14px,2.5vw,32px) }
  header,footer,li { background:var(--card); border:1px solid var(--line); border-radius:16px;
    box-shadow:0 4px 16px #182E5408,0 1px 3px #182E5406 }
  header,footer,.heading,.row-top,h2,button,.offline { display:flex; align-items:center; gap:10px }
  header,footer { justify-content:space-between; flex-wrap:wrap; padding:18px 22px; gap:12px }
  .heading { flex-wrap:wrap }
  h1,h2,p,ul { margin:0 }
  h1 { font-size:20px; line-height:1.4 }
  svg { flex:none; width:18px; height:18px; stroke:currentColor; fill:none; stroke-width:1.8;
    stroke-linecap:round; stroke-linejoin:round }
  .heading svg { width:34px; height:34px; background:var(--tint); color:var(--blue); padding:6px; border-radius:10px }
  .offline,b { color:var(--success); background:var(--pass); border-radius:99px; font-size:12px;
    padding:3px 9px; white-space:nowrap; font-weight:600 }
  .offline { gap:6px }
  .offline::before { content:""; width:6px; height:6px; border-radius:50%; background:currentColor }
  .missing { color:var(--danger); background:var(--warn) }
  strong { color:var(--blue); font-size:15px }
  p,small,#status { color:var(--muted); font-size:13px }
  p { margin-top:8px }
  small { display:block; margin-top:3px; font-size:12px; font-weight:400 }
  header small { color:var(--blue); margin-top:8px }
  h2 { margin:22px 2px 12px; font-size:16px }
  h2::before { content:""; width:4px; height:16px; border-radius:3px; background:#1E66FF }
  h2 span { color:var(--muted); font-size:12px; font-weight:500 }
  ul { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:12px; padding:0; list-style:none }
  li { padding:14px 16px; border-radius:12px; min-width:0 }
  .row-top { justify-content:space-between; font-weight:600 }
  .val { font:12px/1.6 Consolas,ui-monospace,monospace; color:var(--value); margin-top:9px }
  footer { margin-top:20px; padding:14px 18px; justify-content:flex-start }
  button { font:inherit; font-weight:600; padding:10px 16px; border:0; border-radius:9px;
    color:#FFFFFF; background:#1E66FF; box-shadow:0 3px 8px #1E66FF24; cursor:pointer }
  button:hover { background:#1354DC }
  button:disabled { opacity:.65; cursor:wait }
  button:focus-visible,textarea:focus-visible { outline:3px solid var(--blue); outline-offset:3px }
  textarea { width:100%; padding:14px; margin-top:12px; border:1px solid var(--line); background:var(--card);
    color:inherit; font:13px/1.6 Consolas,monospace; border-radius:12px; resize:vertical }
  @media (max-width:739px) { ul { grid-template-columns:repeat(2,minmax(0,1fr)) } }
  @media (max-width:499px) {
    ul { grid-template-columns:1fr }
    header,footer { padding:16px }
    h1 { font-size:17px }
  }
</style>
</head>
<body>
<main>
  <header>
    <div>
      <div class="heading">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2 3.5 5v6C3.5 16 7 20 12 22c5-2 8.5-6 8.5-11V5Z"/>
          <path d="m8 12 3 3 5-6"/></svg>
        <h1>FPBrowser · 环境与内核自检</h1><span class="offline">本地离线</span>
      </div>
      <p>仅检测当前浏览器，结果不会上传。</p>
      __PROFILE__
    </div>
    <strong id="summary" aria-live="polite">正在采集…</strong>
  </header>
  <noscript>页面脚本已禁用，无法运行自检。</noscript>
  <h2>浏览器环境与 C++ 表面特征 <span>12 项</span></h2>
  <ul id="surface-results"></ul>
  <h2>控制台 Web 运行时兼容性 <span>12 项</span></h2>
  <ul id="compat-results"></ul>
  <footer>
    <button type="button" id="copy" disabled><svg viewBox="0 0 24 24" aria-hidden="true">
      <rect x="8" y="8" width="13" height="13" rx="2"/><path d="M15 5V3H3v12h2"/></svg>复制 JSON 自检报告</button>
    <span role="status" id="status"></span>
  </footer>
  <textarea id="manual" aria-label="JSON 自检报告" rows="8" readonly hidden></textarea>
</main>
<script>
(async () => {
  async function sha256Hex(str) {
    const buf = new TextEncoder().encode(str);
    if (window.crypto && crypto.subtle) {
      const digest = await crypto.subtle.digest("SHA-256", buf);
      return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 24);
    }
    let h = 2166136261 >>> 0;
    for (let i = 0; i < buf.length; i++) { h ^= buf[i]; h = Math.imul(h, 16777619) >>> 0; }
    return h.toString(16).padStart(8, "0");
  }

  async function inspectCanvas() {
    const c = document.createElement("canvas");
    c.width = 220; c.height = 48;
    const g = c.getContext("2d");
    if (!g) return { ok: false, value: "2D context unavailable" };
    g.textBaseline = "alphabetic";
    g.fillStyle = "#f60"; g.fillRect(10, 4, 80, 24);
    g.fillStyle = "#069"; g.font = "15px Arial"; g.fillText("FPBrowser-v2-Check", 8, 22);
    const hash = await sha256Hex(c.toDataURL());
    return { ok: true, value: "sha256:" + hash };
  }

  async function inspectWebGL() {
    const c = document.createElement("canvas");
    const gl = c.getContext("webgl") || c.getContext("experimental-webgl");
    if (!gl) return { ok: false, value: "WebGL unavailable" };
    const ext = gl.getExtension("WEBGL_debug_renderer_info");
    const vendor = ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
    const renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
    return { ok: Boolean(vendor || renderer), value: `${vendor || "?"} / ${renderer || "?"}` };
  }

  async function inspectWebGPU() {
    if (!navigator.gpu || typeof navigator.gpu.requestAdapter !== "function") {
      return { ok: true, value: "navigator.gpu disabled/unavailable" };
    }
    try {
      const ad = await navigator.gpu.requestAdapter();
      if (!ad) return { ok: true, value: "No WebGPU adapter" };
      const info = ad.info || (typeof ad.requestAdapterInfo === "function" ? await ad.requestAdapterInfo() : {});
      return { ok: true, value: `${info.vendor || "gpu"} · ${info.architecture || info.device || "adapter-ready"}` };
    } catch (e) {
      return { ok: true, value: "restricted: " + String(e.message || e) };
    }
  }

  async function inspectAudio() {
    const Ctx = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (!Ctx) return { ok: false, value: "OfflineAudioContext unavailable" };
    try {
      const ctx = new Ctx(1, 2048, 44100);
      const osc = ctx.createOscillator();
      osc.type = "triangle";
      osc.frequency.value = 1000;
      osc.connect(ctx.destination);
      osc.start(0);
      const rendered = await ctx.startRendering();
      const ch = rendered.getChannelData(0);
      let acc = "";
      for (let i = 100; i < 160; i++) acc += ch[i].toFixed(6) + ",";
      return { ok: true, value: "pcm-sha256:" + (await sha256Hex(acc)) };
    } catch (e) {
      return { ok: false, value: String(e.message || e) };
    }
  }

  async function inspectWebRTC() {
    if (typeof RTCPeerConnection !== "function") {
      return { ok: true, value: "RTCPeerConnection disabled (no leak)" };
    }
    return await new Promise((resolve) => {
      const ips = new Set();
      let done = false;
      const finish = (note) => {
        if (done) return;
        done = true;
        try { pc.close(); } catch (_) {}
        const list = Array.from(ips);
        resolve({ ok: true, value: list.length ? list.join(", ") : (note || "0 host IP exposed (protected)") });
      };
      let pc;
      try {
        pc = new RTCPeerConnection({ iceServers: [] });
        pc.createDataChannel("fp");
        pc.onicecandidate = (ev) => {
          if (!ev || !ev.candidate) { finish(); return; }
          const cand = ev.candidate.candidate || "";
          const m = cand.match(/([0-9]{1,3}(?:\.[0-9]{1,3}){3})/);
          if (m) ips.add(m[1]);
        };
        pc.createOffer().then((o) => pc.setLocalDescription(o)).catch(() => finish("offer-blocked"));
        setTimeout(() => finish(), 450);
      } catch (e) {
        resolve({ ok: true, value: "blocked: " + String(e.message || e) });
      }
    });
  }

  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "unknown";
  const offsetMin = -new Date().getTimezoneOffset();
  const offsetStr = "UTC" + (offsetMin >= 0 ? "+" : "") + (offsetMin / 60);
  const uaBrands = navigator.userAgentData?.brands
    ? navigator.userAgentData.brands.map((b) => `${b.brand}/${b.version}`).join(", ")
    : "classic-ua";
  const voicesCount = typeof speechSynthesis !== "undefined" && speechSynthesis.getVoices ? speechSynthesis.getVoices().length : 0;
  let mediaCount = "n/a";
  if (navigator.mediaDevices && typeof navigator.mediaDevices.enumerateDevices === "function") {
    try { mediaCount = String((await navigator.mediaDevices.enumerateDevices()).length) + " devices"; } catch (_) {}
  }

  const surfaceChecks = [
    ["WebDriver 自动化标记", "webdriver", { ok: navigator.webdriver === false, value: `navigator.webdriver = ${String(navigator.webdriver)}` }],
    ["User-Agent & Client Hints", "user_agent", { ok: Boolean(navigator.userAgent), value: `${navigator.platform} | ${uaBrands} | ${navigator.userAgent}` }],
    ["CPU 核数 / 内存规格", "hardware", { ok: Boolean(navigator.hardwareConcurrency), value: `CPU=${navigator.hardwareConcurrency || "?"} cores · RAM=${navigator.deviceMemory || "?"} GB` }],
    ["屏幕与像素比", "screen", { ok: screen.width > 0 && screen.height > 0, value: `${screen.width}x${screen.height} (avail ${screen.availWidth}x${screen.availHeight}) · DPR=${window.devicePixelRatio} · ${screen.colorDepth}-bit` }],
    ["Intl 时区与偏移", "timezone", { ok: Boolean(tz), value: `${tz} (${offsetStr})` }],
    ["语言与偏好序列", "languages", { ok: Array.isArray(navigator.languages) && navigator.languages.length > 0, value: `${navigator.language} -> [${(navigator.languages || []).join(", ")}]` }],
    ["WebGL 显卡渲染器", "webgl", await inspectWebGL()],
    ["WebGPU 适配器", "webgpu", await inspectWebGPU()],
    ["Canvas 2D 摘要", "canvas", await inspectCanvas()],
    ["AudioContext 样本摘要", "audio", await inspectAudio()],
    ["语音合成与媒体拓扑", "speech_media", { ok: true, value: `voices=${voicesCount} · media=${mediaCount}` }],
    ["本地 WebRTC ICE 候选", "webrtc_local", await inspectWebRTC()]
  ];

  const compatChecks = [
    ["布局", "CSS Grid", () => CSS.supports("display", "grid")],
    ["主题配色", "CSS Variables", () => CSS.supports("--test", "1")],
    ["弹窗", "HTMLDialogElement", () => typeof HTMLDialogElement.prototype.showModal === "function"],
    ["页面可见性", "Page Visibility", () => "hidden" in document],
    ["文件读取", "FileReader", () => typeof FileReader.prototype.readAsDataURL === "function"],
    ["文件导出", "Blob", () => new Blob(["ok"]).size === 2],
    ["文本编码", "UTF-8", () => new TextDecoder().decode(new TextEncoder().encode("好")) === "好"],
    ["表单提交", "FormData", () => typeof FormData.prototype.append === "function"],
    ["查询参数", "URLSearchParams", () => new URLSearchParams("k=1").get("k") === "1"],
    ["请求接口", "Request API", () => "Request" in window && "Response" in window],
    ["请求取消", "AbortController", () => !!new AbortController().signal],
    ["异步任务", "Promise.allSettled", () => typeof Promise.allSettled === "function"]
  ];

  const report = { surfaces: {}, compatibility: {} };
  const surfaceList = document.getElementById("surface-results");
  for (const [label, key, res] of surfaceChecks) {
    report.surfaces[key] = res;
    const li = document.createElement("li");
    const top = document.createElement("div");
    top.className = "row-top";
    const title = document.createElement("span");
    title.textContent = label;
    const badge = document.createElement("b");
    badge.textContent = res.ok ? "PASS" : "WARN";
    if (!res.ok) badge.className = "missing";
    top.append(title, badge);
    const val = document.createElement("div");
    val.className = "val";
    val.textContent = res.value;
    li.append(top, val);
    surfaceList.appendChild(li);
  }

  const compatList = document.getElementById("compat-results");
  for (const [label, key, test] of compatChecks) {
    let ok = false;
    try { ok = Boolean(test()); } catch (_) {}
    report.compatibility[key] = ok;
    const li = document.createElement("li");
    const top = document.createElement("div");
    top.className = "row-top";
    const name = document.createElement("div");
    const api = document.createElement("small");
    const badge = document.createElement("b");
    name.textContent = label;
    api.textContent = key;
    badge.textContent = ok ? "支持" : "不支持";
    if (!ok) badge.className = "missing";
    name.appendChild(api);
    top.append(name, badge);
    li.appendChild(top);
    compatList.appendChild(li);
  }

  const passSurfaces = Object.values(report.surfaces).filter((x) => x.ok).length;
  const passCompat = Object.values(report.compatibility).filter(Boolean).length;
  document.getElementById("summary").textContent =
    `特征 ${passSurfaces}/${surfaceChecks.length} PASS · 兼容 ${passCompat}/${compatChecks.length}`;

  const copy = document.getElementById("copy");
  copy.disabled = false;
  copy.onclick = async () => {
    const json = JSON.stringify(report, null, 2);
    const status = document.getElementById("status");
    const manual = document.getElementById("manual");
    try {
      await navigator.clipboard.writeText(json);
      manual.hidden = true;
      status.textContent = "JSON 自检报告已复制";
    } catch (_) {
      manual.value = json;
      manual.hidden = false;
      manual.select();
      status.textContent = document.execCommand("copy") ? "JSON 自检报告已复制" : "请手动复制下方报告";
    }
  };
})();
</script>
</body>
</html>"""


def render_self_check_html(profile_id: str | None = None, *, theme: str | None = None) -> str:
    appearance = f' data-theme="{theme}"' if theme in ("light", "dark") else ""
    label = f"<small>关联环境：{escape(profile_id[:64])}（仅作标记，不会切换浏览器）</small>" if profile_id else ""
    return _PAGE.replace("__CSP__", _CSP).replace("__THEME__", appearance).replace("__PROFILE__", label)


async def handle_self_check(request: web.Request) -> web.Response:
    return web.Response(
        text=render_self_check_html(request.query.get("profile_id"), theme=request.query.get("theme")),
        content_type="text/html",
        charset="utf-8",
        headers={"Content-Security-Policy": _CSP, "Cache-Control": "no-store"},
    )
