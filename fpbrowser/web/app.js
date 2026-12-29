/* FPBrowser desktop console */
const state = {
  view: "profiles",
  hostHidden: false,
  activeGroup: "all",
  search: "",
  tagFilter: "",
  statusFilter: "",
  networkFilter: "",
  healthFilter: "",
  page: 1,
  pageSize: 50,
  totalProfiles: 0,
  selectedIds: new Set(),
  proxyTierFilter: "all",
  proxyPage: 1,
  proxyPageSize: 50,
  selectedProxyIds: new Set(),

  // Core data
  profiles: [],
  allProfilesCache: [],
  groups: [],
  proxies: [],
  clashStatus: null,
  clashNodes: [],
  recycle: [],
  sysInfo: null,

  // Wave 1/2 commercial data (resiliently loaded)
  resources: { profiles: {}, total_rss_mb: 0 },
  conflicts: [],
  extensions: [],
  bookmarks: [],
  syncStatus: {
    running: false,
    paused: false,
    state: "idle",
    master_id: null,
    slave_ids: [],
    connected_slaves: [],
    slaves: {},
    options: {},
    events_received: 0,
    events_dispatched: 0,
    events_dropped: 0,
  },
  monitors: [],
  rpaWorkflows: [],
  rpaRuns: [],
  rpaEditorSteps: [],
  studioRecorder: { recording: false },
  studioTargetIds: [],
  studioSteps: [],
  studioVariables: {},
  studioRun: null,
  rpaTab: "signup",
  signupRun: null,
  signupLastRunId: "",
  aiTask: null,
  aiStatus: null,
  compatStatus: { enabled: false, running: false, host: "127.0.0.1", port: 54345, url: null },
  compatTab: "playwright",
  kernels: [],
  defaultKernelId: "chrome-159",
  hibernation: { hibernatedById: new Map(), flagsById: new Map() },
  installProgress: { status: "idle", percent: 0, message: "" },
  settings: {
    max_concurrent_launches: 6,
    bitbrowser_compat_port_enabled: false,
    bitbrowser_compat_port: 54345,
    auto_clear_cache_on_stop: false,
    separate_taskbar_icons: true,
    open_workbench_tab: true,
    high_density_mode: true,
    ai_default_silent: true,
    same_ip_stagger_ms: 2500,
    auto_memory_trim: true,
    min_free_commit_mb: 3800,
    dwm_guard_mb: 900,
    screencast_wake_enabled: true,
    download_proxy: "",
    default_kernel_id: "chrome-159",
    proxy_chain_dialer: "auto",
  },
  auditLogs: [],
  auditTotal: 0,
  auditPage: 0,
  auditPageSize: 50,

  apiToken: localStorage.getItem("fp_api_token") || "",
  fpTimer: null,
  fpAbort: null,
  installPollTimer: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll ? document.querySelectorAll(sel) : []);

// Keep sequence colors in lockstep with the Windows taskbar icons.
const PROFILE_BADGE_PALETTE = [
  "#2B5AED", "#00A870", "#E37318", "#7B61FF", "#0284C7", "#D946EF", "#DC2626", "#0D9488",
];

function profileColor(p) {
  return PROFILE_BADGE_PALETTE[(Math.max(1, Number(p.seq_no) || 1) - 1) % 8];
}

function sequenceBadge(p) {
  return `<span class="seq-badge${p.running ? " active" : ""}" style="--profile-color:${profileColor(p)}">${esc(p.seq_no || "—")}</span>`;
}

function runningProfiles() {
  const visible = new Map(state.profiles.map((p) => [p.id, p]));
  return state.allProfilesCache.filter((p) => p.running).map((p) => visible.get(p.id) || p)
    .sort((a, b) => a.seq_no - b.seq_no);
}

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function friendlyError(message) {
  const text = String(message);
  const hints = [
    [/failed to fetch|networkerror when attempting to fetch/i, "无法连接本地服务，请确认服务已启动后重试"],
    [/no active browser tab found for recording/i, "没有可录制的标签页，请先在目标环境打开网页"],
    [/recorder is already active/i, "正在录制，请先停止当前录制"],
    [/profile(?: ['"].+?['"])? is not running/i, "环境未运行，请先打开该环境"],
  ];
  const hint = hints.find(([pattern]) => pattern.test(text))?.[1];
  return hint && !text.includes(hint) ? `${hint}（${text}）` : text;
}

function toast(msg, type = "ok") {
  const stack = $("#toast-stack");
  if (!stack) return;
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = type === "err" ? friendlyError(msg) : msg;
  stack.appendChild(el);
  setTimeout(() => el.remove(), type === "err" ? 9000 : 4000);
}

function notifyLaunch(info, success) {
  if (info?.proxy_warning) {
    toast(`${info.name || info.profile_id}：${info.proxy_warning}`, "err");
  } else if (success) {
    const suffix = info?.fingerprint_rotated && info?.seed ? `（已自动换新指纹 ${seedTag(info.seed)}）` : "";
    toast(`${success}${suffix}`);
  }
}

async function copyText(text, okMsg = "已复制到剪贴板") {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try {
        if (!document.execCommand("copy")) throw new Error("copy");
      } finally { ta.remove(); }
    }
    if (okMsg) toast(okMsg);
    return true;
  } catch (_err) {
    toast("复制失败，请手动选中复制", "err");
    return false;
  }
}

// Explicit single-profile action only. Never treat an arbitrary site URL as an
// inbox or put a code, subject or provider response into the console.
async function copyProfileOtp(id) {
  const profile = state.profiles.find((p) => p.id === id);
  if (!profile?.has_email_api && !profile?.email_api_url) return;
  const result = await workbenchApi(`/profiles/${encodeURIComponent(id)}/fetch-email-code`, {
    method: "POST", body: { mode: "otp", timeout_ms: 8000 },
  }).catch(() => null);
  if (!result?.ok || result.mode !== "otp" || !result.value) return toast("未获取到邮箱验证码", "err");
  await copyText(result.value, "邮箱验证码已复制，请在有效期内使用");
}

// Show only the lifetime, never the copied code in the row or toast.
function showCodeCountdown(btn, expires) {
  clearTimeout(btn._countdown);
  function tick() {
    if (!btn.isConnected) return;
    const seconds = Math.max(0, Math.ceil((expires - Date.now()) / 1000));
    btn.textContent = seconds ? `${seconds}s` : "2FA";
    if (seconds) btn._countdown = setTimeout(tick, 1000);
  }
  tick();
}

function triggerDownload(blobOrText, filename, mime = "application/octet-stream") {
  const blob = blobOrText instanceof Blob ? blobOrText : new Blob([blobOrText], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1500);
}

async function downloadOrSaveFile(filename, contentOrBlob) {
  const bridge = window.pywebview?.api;
  const binary = contentOrBlob instanceof Blob;
  const method = binary ? "save_base64_file" : "save_text_file";
  if (typeof bridge?.[method] !== "function") {
    triggerDownload(contentOrBlob, filename, "text/plain;charset=utf-8");
    return true;
  }
  let result;
  if (binary) {
    // Preserve the exact bytes, including the BOM of Excel-compatible CSVs.
    const data = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result.slice(reader.result.indexOf(",") + 1));
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(contentOrBlob);
    });
    result = await bridge.save_base64_file(filename, data);
  } else {
    result = await bridge.save_text_file(filename, contentOrBlob, "All Files (*.*)");
  }
  // Cancelling the native dialog must never silently trigger a second download.
  if (result?.cancelled) return false;
  if (!result?.ok) throw new Error(result?.error || "文件保存失败");
  return true;
}

async function openLocalFolder(target, profileId = "") {
  const bridge = window.pywebview?.api;
  const result = typeof bridge?.open_folder === "function"
    ? await bridge.open_folder(target, profileId)
    : await api("/system/open-folder", { method: "POST", body: { target, profile_id: profileId } });
  if (!result?.ok) throw new Error(result?.error || "无法打开目录");
}

async function showSelfCheck(profileId = "") {
  // Use the authenticated client rather than putting a token in an iframe URL.
  const params = new URLSearchParams();
  if (profileId) params.set("profile_id", profileId);
  const theme = document.documentElement?.dataset?.theme;
  if (theme === "light" || theme === "dark") params.set("theme", theme);
  const query = params.toString() ? `?${params.toString()}` : "";
  const response = await api(`/self-check${query}`, { rawResponse: true });
  if (!response.headers.get("content-type")?.startsWith("text/html")) throw new Error("自检页不可用");
  $("#self-check-frame").srcdoc = await response.text();
  openModal("modal-self-check");
}

function initDesktopControls() {
  const pickers = $$("[data-picker]");
  const updatePickers = () => {
    for (const btn of pickers) {
      btn.classList.toggle("hidden", typeof window.pywebview?.api?.[btn.dataset.picker] !== "function");
    }
  };
  window.addEventListener("pywebviewready", updatePickers);
  updatePickers();
  for (const btn of pickers) {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      try {
        const result = await window.pywebview.api[btn.dataset.picker](btn.textContent);
        if (result?.cancelled) return;
        if (!result?.ok || !result.path) throw new Error(result?.error || "未选择路径");
        document.getElementById(btn.dataset.input).value = result.path;
      } catch (err) { toast(err.message, "err"); }
      finally { btn.disabled = false; }
    });
  }
  for (const target of ["data", "logs"]) {
    $(`#btn-open-${target}`).addEventListener("click", () => {
      openLocalFolder(target).catch((err) => toast(err.message, "err"));
    });
  }
  $("#btn-console-self-check").addEventListener("click", () => {
    showSelfCheck().catch((err) => toast(err.message, "err"));
  });
}

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  let body = opts.body;
  if (body !== undefined && typeof body !== "string" && !(body instanceof FormData) && !(body instanceof Blob)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  if (state.apiToken) headers["Authorization"] = `Bearer ${state.apiToken}`;
  const resp = await fetch(path, { ...opts, headers, body }).catch((err) => {
    if (err.name === "AbortError") throw err;
    throw new Error(friendlyError(err.message), { cause: err });
  });
  if (opts.rawResponse) {
    if (!resp.ok) {
      let errText = `HTTP ${resp.status}`;
      try {
        const j = await resp.json();
        if (j && j.error) errText = j.error;
      } catch (_e) { /* ignore */ }
      throw Object.assign(new Error(friendlyError(errText)), { status: resp.status });
    }
    return resp;
  }
  const ct = resp.headers.get("content-type") || "";
  const data = ct.includes("application/json") ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const error = new Error(friendlyError(data?.error || data?.message || `HTTP ${resp.status}`));
    error.status = resp.status;
    error.routeMissing = resp.status === 404 && !data?.error;
    throw error;
  }
  return data;
}

function safeApi(path, fallback, opts = {}) {
  return api(path, opts).catch(() => fallback);
}

// The workbench routes ship separately from the core console. Older daemons
// can still serve the rest of the UI. Do not retry an unsupported mutation.
async function workbenchApi(path, opts = {}) {
  try {
    return await api(path, opts);
  } catch (err) {
    if (err.status === 404 && (err.routeMissing || opts.rawResponse)) {
      err.message = "当前本地服务不支持此功能，请更新服务后再试。";
    }
    throw err;
  }
}

// Key delegated actions by record: a table refresh can replace a disabled button.
const pendingActions = new Set();
async function runBusy(btn, action, key = btn) {
  if (!btn || btn.disabled || pendingActions.has(key)) return;
  pendingActions.add(key);
  const label = btn.textContent;
  btn.disabled = true;
  btn.setAttribute("aria-busy", "true");
  try {
    await action();
  } catch (err) {
    toast(err.message, "err");
  } finally {
    pendingActions.delete(key);
    btn.removeAttribute("aria-busy");
    btn.disabled = btn.hasAttribute("data-batch") && !state.selectedIds.size;
    if (btn.closest("#studio-teach-panel")) updateStudioControls();
    if (btn.closest("#ai-planner-card")) updateAiControls();
    if (btn.dataset.act === "start" || btn.dataset.pact === "check") btn.textContent = label;
  }
}

function onBusyClick(selector, action) {
  const btn = $(selector);
  btn.addEventListener("click", () => runBusy(btn, action));
}

function onBusyRow(parent, selector, key, action) {
  $(parent).addEventListener("click", (event) => {
    const btn = event.target.closest(selector);
    if (btn) runBusy(btn, () => action(btn), key(btn.dataset));
  });
}

function openModal(id) {
  const el = $(`#${id}`);
  if (!el) return;
  $(":popover-open")?.hidePopover();
  el._opener = document.activeElement;
  $(".app-shell").inert = true;
  el.classList.remove("hidden");
  const body = el.querySelector(".modal-body");
  if (body) body.scrollTop = 0;
  const initial = id === "modal-profile" ? $("#pf-name") : el.querySelector("[data-close]");
  initial?.focus({ preventScroll: true });
}

function closeModal(id) {
  const el = $(`#${id}`);
  if (!el || el.classList.contains("hidden")) return;
  el.classList.add("hidden");
  $(".app-shell").inert = !!$(".modal-backdrop:not(.hidden)");
  el._opener?.focus({ preventScroll: true });
  el._opener = null;
  if (id === "modal-task-drawer") taskPoll.stop();
  if (id === "modal-screen-wall") stopScreenWall(true);
  if (id === "modal-profile") {
    clearTimeout(state.fpTimer);
    state.fpAbort?.abort();
    $("#pf-email-api-url").value = "";
  }
  if (id === "modal-clash-sub") {
    $("#cs-url").value = $("#cs-yaml").value = $("#cs-fetch-proxy").value = "";
  }
  if (id === "modal-cookies") $("#ck-text").value = "";
  if (id === "modal-input") $("#mi-text").value = "";
}

let _inputResolve = null;
function openInputDialog({ title, label, value = "", placeholder = "", options = null, secret = false, note = null }) {
  return new Promise((resolve) => {
    _inputResolve = resolve;
    $("#mi-title").textContent = title;
    $("#mi-note-wrap").classList.toggle("hidden", note === null);
    $("#mi-note").value = note ?? "";
    if (options) {
      $("#mi-text-wrap").classList.add("hidden");
      $("#mi-select-wrap").classList.remove("hidden");
      $("#mi-select-label").textContent = label;
      $("#mi-select").innerHTML = options.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join("");
      if (value) $("#mi-select").value = value;
    } else {
      $("#mi-select-wrap").classList.add("hidden");
      $("#mi-text-wrap").classList.remove("hidden");
      $("#mi-label").textContent = label;
      $("#mi-text").type = secret ? "password" : "text";
      $("#mi-text").value = value;
      $("#mi-text").placeholder = placeholder;
    }
    openModal("modal-input");
    setTimeout(() => (options ? $("#mi-select") : $("#mi-text")).focus(), 40);
  });
}

// ---------------------------------------------------------------------------
// Kernel / Engine Download with Real-Time Progress Bar
// ---------------------------------------------------------------------------
function updateKernelProgressUI(st) {
  state.installProgress = st || { status: "idle", percent: 0, message: "" };
  const pct = Math.max(0, Math.min(100, Math.round(Number(st?.percent) || 0)));
  const running = st?.status === "running";
  const show = running || st?.status === "done" || st?.status === "error";

  // Settings view progress panel
  const wrap = $("#kernel-progress-wrap");
  if (wrap) {
    wrap.classList.toggle("hidden", !show);
    $("#kernel-progress-msg").textContent = st?.message || st?.status || "";
    $("#kernel-progress-pct").textContent = `${pct}%`;
    $("#kernel-progress-bar").style.width = `${pct}%`;
    const speedStr = st?.speed_bps ? `${formatBytes(st.speed_bps)}/s` : "";
    const sizeStr = st?.total_bytes ? `${formatBytes(st.bytes_downloaded)} / ${formatBytes(st.total_bytes)}` : "";
    $("#kernel-progress-detail").textContent = [sizeStr, speedStr].filter(Boolean).join(" · ");
  }

  // Modal engine progress
  const mTrack = $("#engine-progress-track");
  const mFill = $("#engine-progress-fill");
  const mMsg = $("#engine-install-msg");
  if (mTrack && mFill && mMsg && show) {
    mTrack.classList.remove("hidden");
    mFill.style.width = `${pct}%`;
    const extra = st?.total_bytes ? ` (${pct}% · ${formatBytes(st.bytes_downloaded)}/${formatBytes(st.total_bytes)})` : "";
    mMsg.textContent = `${st?.message || st?.status || ""}${extra}`;
  }
}

function startKernelProgressPolling() {
  if (state.installPollTimer) clearInterval(state.installPollTimer);
  state.installPollTimer = setInterval(async () => {
    if (uiHidden()) return;
    let st = await safeApi("/kernels/install-progress", null);
    if (!st && !uiHidden()) st = await safeApi("/system/install-status", null);
    if (uiHidden()) return;
    if (!st) {
      clearInterval(state.installPollTimer);
      state.installPollTimer = null;
      return;
    }
    updateKernelProgressUI(st);
    if (st.status === "done" || st.status === "error" || st.status === "idle") {
      clearInterval(state.installPollTimer);
      state.installPollTimer = null;
      if (st.status === "done" || st.status === "error") {
        toast(st.message || st.status, st.status === "done" ? "ok" : "err");
        refreshAll();
      }
    }
  }, 1200);
}

async function triggerEngineInstall(target, kernelId = null) {
  const msg = $("#engine-install-msg");
  const proxy = state.settings?.download_proxy || undefined;
  try {
    let st;
    try {
      st = await api("/kernels/install", {
        method: "POST",
        body: { target, kernel_id: kernelId || state.defaultKernelId || "chrome-159", force: false, proxy },
      });
    } catch (err) {
      // Never replay a rejected or uncertain installation request.
      if (!err.routeMissing) throw err;
      st = await api("/system/install-engine", { method: "POST", body: { target, force: false } });
    }
    updateKernelProgressUI(st);
    if (msg) msg.textContent = st.message || `已启动 ${target} 下载任务...`;
    toast(`已开始下载 ${target}`);
    startKernelProgressPolling();
  } catch (err) {
    if (msg) msg.textContent = `启动失败: ${err.message}`;
    toast(err.message, "err");
  }
}

// ---------------------------------------------------------------------------
// Data Loading (with full v2 resilient catch fallbacks)
// ---------------------------------------------------------------------------
let auditGeneration = 0;
async function refreshAuditLogs() {
  const generation = ++auditGeneration;
  const qs = new URLSearchParams();
  qs.set("limit", String(state.auditPageSize));
  qs.set("offset", String(state.auditPage * state.auditPageSize));
  const searchVal = $("#audit-search")?.value?.trim() || "";
  const actionVal = $("#audit-action-filter")?.value?.trim() || "";
  if (searchVal) qs.set("search", searchVal);
  if (actionVal) qs.set("action", actionVal);
  const res = await safeApi(`/audit-logs?${qs.toString()}`, null);
  if (generation !== auditGeneration || !res) return;
  const total = Number(res.total ?? res.entries?.length) || 0;
  const last = Math.max(0, Math.ceil(total / state.auditPageSize) - 1);
  if (state.auditPage > last) {
    state.auditPage = last;
    return refreshAuditLogs();
  }
  state.auditLogs = res.entries || [];
  state.auditTotal = total;
  renderAuditLogs();
}

async function refreshSyncAndMonitors() {
  const [syncSt, monRes] = await Promise.all([
    safeApi("/sync/status", state.syncStatus),
    safeApi("/window-layout/monitors", { supported: false, count: 0, monitors: [] }),
  ]);
  state.syncStatus = syncSt || state.syncStatus;
  state.monitors = monRes?.monitors || [];
  renderSync();
}

function fetchInventory() {
  return Promise.all([
    api("/groups"),
    safeApi("/proxies/conflicts", { conflicts: state.conflicts }),
    api("/proxies"),
    api("/clash/nodes"),
    safeApi("/extensions", { extensions: state.extensions }),
    safeApi("/bookmarks", { bookmarks: state.bookmarks }),
    safeApi("/kernels", null),
    safeApi("/settings", null),
    safeApi("/hibernation/status", null),
  ]);
}

let refreshGeneration = 0;
let skippedInventoryTicks = 0;
async function refreshAll({ silent = false, background = silent } = {}) {
  clearTimeout(pollTimer);
  const generation = ++refreshGeneration;
  const profilesOnly = background && state.view === "profiles" && state.sysInfo !== null;
  const deferInventory = profilesOnly && state.groups.length && state.kernels.length && skippedInventoryTicks < 2;
  // Keep following in-flight runs even if they finish after returning to Profiles.
  const trackRuns = profilesOnly && state.rpaRuns.some(runActive);
  try {
    const qs = new URLSearchParams();
    if (state.activeGroup && state.activeGroup !== "all") qs.set("group_id", state.activeGroup);
    if (state.search) qs.set("search", state.search);
    if (state.statusFilter) qs.set("status", state.statusFilter);
    if (state.tagFilter) qs.set("tag", state.tagFilter);
    if (state.healthFilter) qs.set("health", state.healthFilter);
    qs.set("include_index", "1");
    // Apply both local filters before pagination: older servers ignore health
    // and the sparse index doesn't contain all profile attributes.
    if (!state.networkFilter && !state.healthFilter) {
      qs.set("limit", String(state.pageSize));
      qs.set("offset", String((state.page - 1) * state.pageSize));
    }

    const [
      sys,
      profRes,
      syncRes,
      activeRuns,
      inventory,
      clashSt,
      recRes,
      monRes,
      rpaWfRes,
      rpaRunsRes,
      compatRes,
    ] = await Promise.all([
      api("/system/info"),
      api(`/profiles?${qs.toString()}`),
      safeApi("/sync/status", state.syncStatus),
      trackRuns ? safeApi("/rpa/runs?limit=50", null) : null,
      deferInventory ? null : fetchInventory(),
      // Don't load and rebuild the other nine views on every profile tick.
      ...(profilesOnly ? [] : [
        api("/clash/status"),
        api("/recycle-bin"),
        (!background || !state.monitors.length)
          ? safeApi("/window-layout/monitors", { supported: false, count: 0, monitors: [] })
          : Promise.resolve({ monitors: state.monitors }),
        safeApi("/rpa/workflows", { workflows: [], total: 0 }),
        safeApi("/rpa/runs?limit=50", { runs: [], total: 0 }),
        safeApi("/compat/bitbrowser/status", state.compatStatus),
        refreshAuditLogs(),
      ]),
    ]);

    // Older managers don't report RSS. Only they need the extra process-tree scan.
    const rawProfiles = profRes.profiles || [];
    const legacyResources = sys.counts?.running && !sys.running_rss_mb &&
      !rawProfiles.some((p) => p.runtime?.rss_mb != null)
      ? await safeApi("/system/resources", null) : null;
    if (generation !== refreshGeneration || (background && uiHidden())) return;
    // On a changed count fetch just the missing inventory, never replay the core reads.
    const changed = ["proxies", "groups", "clash_nodes", "profiles", "running"].some(
      key => sys.counts?.[key] !== state.sysInfo?.counts?.[key]);
    const fresh = inventory || (changed ? await fetchInventory() : null);
    if (generation !== refreshGeneration || (background && uiHidden())) return;
    skippedInventoryTicks = fresh ? 0 : skippedInventoryTicks + 1;
    if (fresh) {
      const [groupsRes, confRes, pxRes, clashN, extRes, bmRes, kernelsRes, settingsRes, hibRes] = fresh;
      state.groups = groupsRes?.groups || [];
      state.conflicts = confRes?.conflicts || [];
      state.proxies = pxRes.proxies || [];
      state.clashNodes = clashN?.nodes || [];
      state.extensions = extRes?.extensions || [];
      state.bookmarks = bmRes?.bookmarks || bmRes?.templates || [];
      if (hibRes?.ok) {
        state.hibernation.hibernatedById = new Map(
          (hibRes.hibernated_profiles || []).map((h) => [String(h.profile_id), h])
        );
        state.hibernation.flagsById = new Map(
          Object.entries(hibRes.runtime_flags || {}).map(([k, v]) => [String(k), v])
        );
      }
      if (kernelsRes) {
        state.kernels = kernelsRes.kernels || [];
        state.defaultKernelId = kernelsRes.default_kernel_id || "chrome-159";
        if (kernelsRes.install_progress) {
          updateKernelProgressUI(kernelsRes.install_progress);
          if (kernelsRes.install_progress.status === "running" && !state.installPollTimer) {
            startKernelProgressPolling();
          }
        }
      }
      // Apply current purity data before filtering the unpaginated profile response.
      if (settingsRes?.settings) state.settings = { ...state.settings, ...settingsRes.settings };
    }
    if (activeRuns) state.rpaRuns = activeRuns.runs || [];
    state.sysInfo = sys;
    state.resources = legacyResources;
    state.syncStatus = syncRes || state.syncStatus;
    if (state.activeGroup !== "all" && !state.groups.some((g) => g.id === state.activeGroup)) {
      state.activeGroup = "all";
      state.page = 1;
      return refreshAll();
    }

    // Handle both server-side paginated & unpaginated /profiles responses seamlessly
    state.allProfilesCache = profRes.index || rawProfiles;
    const serverTotal = typeof profRes.total === "number" ? profRes.total : rawProfiles.length;
    if (state.networkFilter || state.healthFilter || rawProfiles.length > state.pageSize) {
      const matches = rawProfiles.filter((p) =>
        matchesProfileNetwork(p, state.networkFilter) &&
        (!state.healthFilter || (p.health_status || "healthy") === state.healthFilter));
      state.totalProfiles = matches.length;
      const maxP = Math.max(1, Math.ceil(state.totalProfiles / state.pageSize));
      if (state.page > maxP) state.page = maxP;
      const start = (state.page - 1) * state.pageSize;
      state.profiles = matches.slice(start, start + state.pageSize);
    } else {
      state.totalProfiles = serverTotal;
      const maxPage = Math.max(1, Math.ceil(serverTotal / state.pageSize));
      if (state.page > maxPage) {
        state.page = maxPage;
        return refreshAll();
      }
      state.profiles = rawProfiles;
    }

    // Prune vanished selected ids
    const validIds = new Set(state.profiles.map((p) => p.id));
    for (const id of state.selectedIds) {
      if (!validIds.has(id)) state.selectedIds.delete(id);
    }
    if (profilesOnly) {
      renderShell();
      renderProfiles();
      return;
    }

    state.clashStatus = clashSt;
    state.recycle = recRes.profiles || [];

    state.monitors = monRes?.monitors || [];
    state.rpaWorkflows = rpaWfRes?.workflows || [];
    state.rpaRuns = rpaRunsRes?.runs || [];
    state.compatStatus = compatRes || state.compatStatus;

    renderShell();
    renderProfiles();
    renderGroups();
    renderProxies();
    const filtered = refreshClashFilter();
    renderExtensions();
    renderBookmarks();
    renderSync();
    renderRPA();
    if (state.view === "rpa") {
    renderStudio();
    renderBatchSignup();
  }
    renderAI();
    renderSettings();
    renderRecycle();
    await filtered;
  } catch (err) {
    if (generation === refreshGeneration) toast(`刷新失败: ${err.message}`, "err");
  } finally {
    if (generation === refreshGeneration) schedulePoll();
  }
}

// ---------------------------------------------------------------------------
// Renderers
// ---------------------------------------------------------------------------
// Compare source strings, not the browser's reserialized HTML. In particular,
// do not replace focused controls or open native popovers on an unchanged poll.
function setHtmlIfChanged(element, html) {
  if (element._lastHtml === html) return false;
  element.innerHTML = html;
  element._lastHtml = html;
  return true;
}

function setText(element, value) {
  const next = String(value);
  if (element.textContent !== next) element.textContent = next;
}

function setDisabled(button, disabled) {
  if (button.disabled !== disabled) button.disabled = disabled;
}

function setClass(element, classes) {
  if (element.className !== classes) element.className = classes;
}

function renderShell() {
  const c = state.sysInfo?.counts || {};
  setClass($("#runtime-dot"), c.running ? "status-dot on" : "status-dot off");
  setText($("#kpi-total"), c.profiles ?? 0);
  setText($("#kpi-running"), c.running ?? 0);
  setText($("#screen-wall-count"), c.running ?? 0);
  $("#screen-wall-count").classList.toggle("hidden", !c.running);
  setText($("#sidebar-running"), c.running ?? 0);
  $("#engine-health").value = [state.sysInfo?.engine_ready, state.sysInfo?.mihomo_ready].filter(Boolean).length;
  $("#btn-stop-all").classList.toggle("idle", !c.running);
  const switcher = $("#running-windows-popover");
  setDisabled($("#btn-running-windows"), !c.running);
  if (switcher.matches(":popover-open")) {
    if (c.running) renderRunningWindows();
    else switcher.hidePopover();
  }
  setText($("#kpi-proxies"), c.proxies ?? 0);
  setText($("#kpi-clash"), c.clash_nodes ?? 0);
  const totalRam = c.running === 0 ? 0 : Number(state.sysInfo?.running_rss_mb) || Number(state.resources?.total_rss_mb) ||
    state.profiles.reduce((sum, p) => sum + (Number(p.runtime?.rss_mb) || 0), 0);
  setText($("#stat-memory"), `${Math.round(totalRam)} MB`);
  const mem = state.sysInfo?.system_memory;
  const commit = $("#stat-commit");
  const pressure = { normal: ["正常", "green"], elevated: ["偏高", "amber"], critical: ["告警", "red"] }[mem?.pressure];
  if (pressure && (mem.commit_total_mb > 0 || mem.commit_avail_mb > 0)) {
    setText(commit, `余量 ${(mem.commit_avail_mb / 1024).toFixed(1)} GB · ${pressure[0]}`);
    setClass(commit, `pill pill-${pressure[1]}`);
  } else {
    setText(commit, "余量 —");
    setClass(commit, "pill");
  }

  setText($("#badge-profiles"), c.profiles ?? 0);
  setText($("#badge-groups"), c.groups ?? 0);
  setText($("#badge-proxies"), c.proxies ?? 0);
  setText($("#badge-clash"), c.clash_nodes ?? 0);
  setText($("#badge-extensions"), state.extensions.length);
  setText($("#badge-bookmarks"), state.bookmarks.length);
  setText($("#badge-rpa"), state.rpaWorkflows.length);
  setText($("#badge-kernels"), state.kernels.length || 1);
  setText($("#badge-running"), c.running ?? 0);
  setClass($("#badge-running"), c.running > 0 ? "nav-badge accent" : "nav-badge");
  setText($("#badge-recycle"), c.recycle_bin ?? 0);

  const syncBadge = $("#badge-sync");
  if (syncBadge) {
    const sst = state.syncStatus?.state || "idle";
    setText(syncBadge, sst === "running" ? "同步中" : sst === "paused" ? "暂停" : "空闲");
    setClass(syncBadge, `nav-badge ${sst === "running" ? "accent" : sst === "paused" ? "live" : ""}`);
  }

  const ch = $("#sys-chrome-pill");
  setText(ch, state.sysInfo?.engine_ready ? "就绪" : "缺失");
  setClass(ch, `pill ${state.sysInfo?.engine_ready ? "pill-green" : "pill-red"}`);

  const mh = $("#sys-mihomo-pill");
  setText(mh, state.sysInfo?.mihomo_ready ? "就绪" : "未装");
  setClass(mh, `pill ${state.sysInfo?.mihomo_ready ? "pill-green" : "pill-amber"}`);
}

function resolveProfilePrimaryUrl(p) {
  if (!p) return "";
  const norm = (u) => {
    const s = String(u || "").trim();
    if (!s) return "";
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(s)) return s;
    return `https://${s}`;
  };
  if (p.site_url && String(p.site_url).trim()) return norm(p.site_url);
  if (Array.isArray(p.startup_urls) && p.startup_urls.length) {
    const first = p.startup_urls.find((x) => String(x || "").trim());
    if (first) return norm(first);
  }
  const notes = String(p.notes || "");
  const m = notes.match(/https?:\/\/[^\s"'<>，；,;)\]]+/i);
  if (m) return m[0].replace(/[.,;:!?]+$/, "");
  return "";
}

function renderPurityBadge(pxId) {
  const pm = state.settings?.proxy_purity_map;
  if (!pm || !pxId || !pm[pxId]) return "";
  const info = pm[pxId];
  const tip = [info.country, info.isp].filter(Boolean).join(" · ");
  if (info.tier === "clean_isp") {
    return `<span class="pill pill-green" title="住宅网络：${esc(tip)}"><i class="status-dot on"></i>住宅纯净</span>`;
  }
  if (info.tier === "flagged_proxy") {
    return `<span class="pill pill-amber" title="该 IP 有共享代理标记：${esc(tip)}"><i class="status-dot warn"></i>共享代理</span>`;
  }
  if (info.tier === "datacenter") {
    return `<span class="pill pill-red" title="机房网络：${esc(tip)}"><i class="status-dot err"></i>机房代理</span>`;
  }
  if (info.tier === "dead") {
    return `<span class="pill pill-red" title="代理连接或认证失败"><i class="status-dot off"></i>检测失败</span>`;
  }
  return "";
}

function profileProxyPurityTier(p) {
  if (p.proxy_pool_item?.last_check_ok === false) return "dead";
  return state.settings?.proxy_purity_map?.[p.proxy_pool_item?.id || p.proxy_id]?.tier || "";
}

function matchesProfileNetwork(p, filter) {
  if (!filter) return true;
  if (filter === "clean_isp") return profileProxyPurityTier(p) === "clean_isp";
  if (filter === "risky_proxy") return ["flagged_proxy", "datacenter", "dead"].includes(profileProxyPurityTier(p));
  return profileNetwork(p) === filter;
}

function profileNetwork(p) {
  if (p.clash_node || p.clash_filter || p.clash_sub || p.runtime?.clash_node) return "clash";
  if (!p.dynamic_proxy_url && (p.proxy_pool_item || p.proxy_id || p.proxy)) return "static";
  return "";
}

// Keep normal table cells free of credentials, even for inline proxy URLs.
function proxyEndpoint(p) {
  const pool = p.proxy_pool_item;
  if (pool) return { host: pool.host || pool.name, protocol: pool.proxy_type, port: pool.port };
  if (p.proxy) {
    try {
      const url = new URL(p.proxy.includes("://") ? p.proxy : `http://${p.proxy}`);
      return { host: url.hostname, protocol: url.protocol.slice(0, -1), port: url.port };
    } catch { /* Never fall back to displaying the unparsed proxy string. */ }
  }
  return {};
}

function platformLabel(primaryUrl, account) {
  if (!primaryUrl) return "";
  try {
    const { hostname, pathname } = new URL(primaryUrl);
    if (/^\/api\/email(?:\/|$)/i.test(pathname)) {
      return /@(163|126|yeah)\.(com|net)$/i.test(account) ? "网易邮箱 · 收件箱" : "邮箱 · 收件箱";
    }
    return hostname;
  } catch { return ""; }
}

function renderProfileProxy(p, conflicts, sharing) {
  const node = p.runtime?.clash_node || p.clash_node;
  const exit = profileExit(p) || conflicts.find((cf) => cf.kind === "exit_ip")?.value;
  const ipCount = exit && sharing.get(`exit_ip:${exit}`)?.size;
  const nodeCount = node && sharing.get(`clash_node:${node}`)?.size;
  const purity = state.settings?.proxy_purity_map?.[p.proxy_pool_item?.id || p.proxy_id];
  const tier = profileProxyPurityTier(p);
  const tone = tier === "dead" ? " danger" : ["flagged_proxy", "datacenter"].includes(tier) ? " warn" : "";
  const tag = tier === "dead" ? "失效" : ipCount >= 4 ? `同IP·${ipCount}` : nodeCount >= 4 ? `同节点·${nodeCount}`
    : ({ clean_isp: "住宅", flagged_proxy: "共享", datacenter: "机房" })[tier];
  const network = profileNetwork(p);
  let badge = "direct";
  let label = exit;
  let detail = "直连网络";
  if (network === "clash") {
    badge = "clash";
    label = node || p.clash_filter || p.clash_sub || exit;
    detail = "Clash 订阅路由";
  } else if (network === "static") {
    const { host, protocol, port } = proxyEndpoint(p);
    badge = /^socks/i.test(protocol) ? "socks" : /^https?$/i.test(protocol) ? "http" : "static";
    label = exit || host || purity?.ip;
    detail = [protocol?.toUpperCase() || "静态代理", port && `端口 ${port}`, purity?.country].filter(Boolean).join(" · ");
  } else if (p.dynamic_proxy_url) {
    badge = "dynamic";
    detail = "动态代理";
  }
  const symbol = { socks: "S", http: "H", clash: "C", dynamic: "D", direct: "直", static: "代" }[badge];
  const address = network === "static" ? label : exit;
  const copy = node ? copyIcon(node, "节点") : copyIcon(address, exit ? "出口 IP" : "代理地址");
  return `<div class="proxy-info">
    <span class="protocol-badge protocol-${badge}" aria-hidden="true">${symbol}</span>
    <div class="proxy-detail">
      ${label || tag ? `<div class="profile-inline">
        ${label ? `<span class="clip" title="${esc(label)}">${esc(label)}</span>` : ""}
        ${tag ? `<span class="proxy-tag${tone}">${esc(tag)}</span>` : ""}${copy}
      </div>` : ""}
      <div class="cell-sub clip" title="${esc(detail)}">${esc(detail)}</div>
    </div>
  </div>`;
}

function profileExit(p) {
  const ip = p.runtime?.webrtc_ip;
  return p.runtime?.exit_ip || (ip !== "auto" && ip) || p.proxy_pool_item?.last_exit_ip || p.exit_ip || "";
}

function windowProxy(p) {
  return profileExit(p) || p.runtime?.clash_node || p.clash_node || proxyEndpoint(p).host ||
    (p.dynamic_proxy_url ? "动态代理" : profileNetwork(p) === "clash" ? "Clash" : p.proxy_id ? "静态代理" : "直连");
}

function profileSummary(p) {
  return `序号：${p.seq_no || "—"}\n名称：${p.name}\n账号：${p.account_user || "—"}\n代理：${windowProxy(p)}`;
}

async function focusWindow(id) {
  try {
    const res = await api(`/profiles/${encodeURIComponent(id)}/focus`, { method: "POST" });
    if (!res?.ok || !res.focused) return toast("未找到可前置的窗口，请确认浏览器已打开", "err");
    $("#running-windows-popover").hidePopover();
    if (runningProfiles().find((p) => p.id === id)?.runtime?.silent) await refreshAll();
  } catch (err) {
    toast(err.routeMissing || err.status === 405
      ? "当前服务不支持窗口定位，请更新本地服务" : `定位失败：${err.message}`, "err");
  }
}

function windowMode(p) {
  return p.runtime?.headless ? "headless" : p.runtime?.silent ? "silent" : "visible";
}

const healthLabels = {
  healthy: "健康", needs_login: "需登录", needs_review: "待复核", cooldown: "冷却中", restricted: "受限",
};

function healthBadge(p) {
  if (!p.health_status || p.health_status === "healthy") return "";
  const color = ["needs_login", "restricted"].includes(p.health_status) ? "red" : "amber";
  return `<span class="pill health-badge pill-${color}" title="${esc(p.health_note)}">${esc(healthLabels[p.health_status] || p.health_status)}</span>`;
}

async function setProfileHealth(ids) {
  const profile = ids.length === 1 ? state.profiles.find((p) => p.id === ids[0]) : null;
  const status = await openInputDialog({
    title: profile ? `标记健康状态 · ${profile.name}` : `批量标记 ${ids.length} 个环境`,
    label: "账号健康状态", value: profile?.health_status || "healthy", note: profile?.health_note || "",
    options: Object.entries(healthLabels).map(([value, label]) => ({ value, label })),
  });
  if (!status) return;
  const body = { ids, health_status: status };
  const note = $("#mi-note").value.trim();
  if (profile || note) body.health_note = note;
  await workbenchApi("/profiles/batch/health", { method: "POST", body });
  toast(`已标记为${healthLabels[status]}`);
  await refreshAll();
}

function windowStatus(p, table = false) {
  const mode = windowMode(p);
  const label = { silent: "静默运行", visible: table ? "运行中" : "桌面可见", headless: "无头模式" }[mode];
  return `<span class="state-pill ${mode}" title="CDP:${esc(p.runtime?.cdp_port)}"><i class="status-dot"></i>${label}</span>`;
}

function windowButtons(p, wall = false) {
  const id = esc(p.id);
  let controls = "";
  if (!p.runtime?.headless) {
    if (p.runtime?.silent) {
      controls = `<button class="btn ${wall ? "btn-sm btn-primary" : "btn-xs btn-focus-profile"}" data-act="show-win" data-id="${id}" title="显示到桌面并前置，方便人工接管（不会暂停自动化）">${wall ? "显示并接管" : "显示"}</button>`;
    } else {
      // Legacy services and the sparse profile index do not report visibility.
      if (p.runtime?.silent === false) {
        controls = `<button class="btn btn-secondary btn-xs" data-act="hide-win" data-id="${id}" title="隐藏到后台，不关闭窗口，不打断 AI 任务">${wall ? "隐藏到后台" : "隐藏"}</button>`;
      }
      controls += `<button class="btn btn-xs btn-focus-profile" data-act="focus" data-id="${id}" title="前置并闪烁定位该浏览器窗口">${wall ? "定位窗口" : "定位"}</button>`;
    }
  }
  return controls + (wall
    ? `<button class="btn btn-danger-outline btn-xs btn-close-profile" data-act="stop" data-id="${id}">关闭窗口</button>`
    : `<button class="btn btn-danger-outline btn-xs btn-close-profile" data-act="stop" data-id="${id}">关闭</button>`);
}

async function setWindowVisibility(visible, id = null, ids = null) {
  const single = id !== null;
  const path = single ? `/profiles/${encodeURIComponent(id)}/visibility` : "/profiles/batch/visibility";
  const body = single ? { visible, focus: visible } : { ids, visible, focus: false };
  const result = await api(path, { method: "POST", body });
  if (result?.ok === false) throw new Error(result.error || "无法切换窗口状态");
  const failed = result?.results?.filter((r) => r.ok === false).length;
  if (failed) toast(`${failed} 个窗口未能切换，请检查运行状态`, "err");
  else toast(visible ? "已请求显示窗口" : "已请求隐藏窗口");
}

async function startProfiles(ids, silent) {
  return api("/profiles/batch/start", { method: "POST", body: { ids, silent } });
}

async function startProfile(id, silent) {
  return api(`/profiles/${encodeURIComponent(id)}/start`, { method: "POST", body: { silent } });
}

// The unfiltered index contains names and CDP ports, but no accounts or RSS.
// Show it immediately and enrich off-page rows with one request only while open.
let switcherGeneration = 0;
async function renderRunningWindows() {
  const generation = ++switcherGeneration;
  const running = runningProfiles();
  const list = $("#running-windows-list");
  const visible = new Set(state.profiles.map((p) => p.id));
  setHtmlIfChanged(list, running.map((p) => `
    <div class="window-item" data-id="${esc(p.id)}">
      ${sequenceBadge(p)}
      <div class="window-identity"><b title="${esc(p.name)}">${esc(p.name)}</b><span></span></div>
      <span class="window-memory"></span>
      <div class="window-controls">读取中…</div>
    </div>`).join(""));
  function update(i, p) {
    const row = list.children[i];
    const info = row.querySelector(".window-identity span");
    const summary = p ? [p.account_user, windowProxy(p)].filter(Boolean).join(" / ") : "—";
    setText(info, summary);
    if (info.title !== summary) info.title = summary;
    const rss = p?.runtime?.rss_mb ?? state.resources?.profiles?.[running[i].id]?.rss_mb;
    setText(row.querySelector(".window-memory"), rss > 0 ? `${Math.round(rss)} MB` : "—");
    setHtmlIfChanged(row.querySelector(".window-controls"), p ? windowStatus(p) + windowButtons(p) : "状态不可用");
  }
  running.forEach((p, i) => { if (visible.has(p.id)) update(i, p); });
  if (running.every((p) => visible.has(p.id))) return;
  const result = await safeApi("/profiles?status=running", null);
  if (generation !== switcherGeneration) return;
  const details = new Map((result?.profiles || []).map((p) => [p.id, p]));
  running.forEach((p, i) => { if (!visible.has(p.id)) update(i, details.get(p.id)); });
}

// Limit retained frames separately from concurrent transfers and PNG decodes.
const WALL_SIZE = 12;
const WALL_CONCURRENCY = 4;
let wallPage = 0, wallTimer, wallRequest, wallZoomCard;

function screenWallOpen() {
  return !$("#modal-screen-wall").classList.contains("hidden");
}

function releasePreview(img) {
  const src = img.getAttribute("src");
  if (src) {
    img.removeAttribute("src");
    URL.revokeObjectURL(src);
  }
}

// The grid owns the blob URL. Zoom borrows it, never fetches or revokes it.
function syncWallZoom(card) {
  if (card !== wallZoomCard) return;
  const src = card.querySelector("img").getAttribute("src");
  const zoom = $("#wall-zoom-img");
  if (zoom.getAttribute("src") !== src) zoom.src = src;
  const stale = $("#wall-zoom-stale");
  stale.hidden = !card.dataset.previewStale;
  stale.title = card.querySelector(".wall-frame span").title;
}

function openWallZoom(card) {
  const img = card.querySelector("img");
  if (img.hidden || !img.getAttribute("src")) return;
  wallZoomCard = card;
  setText($("#wall-zoom-title"), card.querySelector("strong").textContent);
  for (const btn of [$("#wall-zoom-show"), $("#wall-zoom-hide")]) {
    btn.dataset.id = card.dataset.id;
    btn.classList.toggle("hidden", !card.querySelector(`[data-act="${btn.dataset.act}"]`));
  }
  syncWallZoom(card);
  $("#wall-zoom-panel").classList.remove("hidden");
  $("#wall-zoom-close").focus();
}

function closeWallZoom(restoreFocus = true) {
  if (!wallZoomCard) return;
  $("#wall-zoom-panel").classList.add("hidden");
  $("#wall-zoom-img").removeAttribute("src");
  if (restoreFocus) wallZoomCard.querySelector(".wall-frame").focus();
  wallZoomCard = null;
}

function clearWallGrid() {
  closeWallZoom(false);
  const grid = $("#wall-grid");
  for (const img of grid.querySelectorAll("img")) releasePreview(img);
  setHtmlIfChanged(grid, "");
}

function stopScreenWall(clear = false) {
  clearTimeout(wallTimer);
  wallRequest?.abort();
  wallRequest = null;
  if (clear) clearWallGrid();
}

function wallProfiles(running, filter, sort = "seq") {
  const index = new Map([...state.allProfilesCache, ...state.profiles].map((p) => [p.id, p]));
  const flagged = new Set();
  if (sort === "priority") {
    for (const run of [...state.rpaRuns, state.studioRun]) {
      if (!runActive(run)) continue;
      for (const [id, result] of Object.entries(run.results || {})) {
        if (["failed", "needs_review"].includes(result?.verification_status) ||
            ["failed", "needs_review"].includes(result?.status)) flagged.add(id);
      }
    }
  }
  function rank(p) {
    if (sort !== "priority") return 0;
    if ((p.health_status && p.health_status !== "healthy") || flagged.has(p.id)) return 0;
    return windowMode(p) === "silent" ? 1 : 2;
  }
  return running.map((item) => {
    const id = item.profile_id ?? item.id;
    const profile = index.get(id);
    return { id, name: item.name ?? profile?.name ?? id, seq_no: item.seq_no ?? profile?.seq_no,
      health_status: item.health_status ?? profile?.health_status,
      health_note: item.health_note ?? profile?.health_note,
      running: true, runtime: item.runtime ?? item };
  }).filter((p) => p.id && (filter === "all" || windowMode(p) === filter))
    .sort((a, b) => rank(a) - rank(b) || (a.seq_no ?? Infinity) - (b.seq_no ?? Infinity));
}

function renderWallGrid(profiles) {
  const pages = Math.max(1, Math.ceil(profiles.length / WALL_SIZE));
  wallPage = Math.max(0, Math.min(wallPage, pages - 1));
  setDisabled($("#wall-prev"), wallPage === 0);
  setDisabled($("#wall-next"), wallPage + 1 >= pages);
  setText($("#wall-page"), `${wallPage + 1} / ${pages}`);
  const items = profiles.slice(wallPage * WALL_SIZE, (wallPage + 1) * WALL_SIZE);
  const grid = $("#wall-grid");
  const empty = $("#wall-empty");
  empty.classList.toggle("hidden", !!items.length);
  if (!profiles.length) {
    const splitPort = state.sysInfo?.split_brain_owner_port;
    const splitCount = Number(state.sysInfo?.split_brain_running_count || 0);
    if ($("#wall-filter").value !== "all") setText(empty, "没有符合筛选条件的窗口");
    else if (splitPort && splitCount > 0) {
      setText(empty, `检测到默认服务端口 ${splitPort} 上有 ${splitCount} 个运行中窗口，当前控制台连接在备用端口。请重启统一单实例或访问 http://127.0.0.1:${splitPort}/`);
    } else setText(empty, "暂无运行中的窗口");
  }
  const html = items.map((p) => `
    <article class="wall-card" data-id="${esc(p.id)}" data-pid="${esc(p.runtime.pid)}">
      <header>${sequenceBadge(p)}<strong title="${esc(p.name)}">${esc(p.name)}</strong>${healthBadge(p)}${windowStatus(p)}<small></small></header>
      <button type="button" class="wall-frame" disabled aria-controls="wall-zoom-panel" aria-label="查看大图：${esc(p.name)}">
        <img alt="${esc(p.name)} 的实时预览" hidden />
        <span>等待预览</span>
      </button>
      <footer>${windowButtons(p, true)}</footer>
    </article>`).join("");
  // Preserve focus and frames between ticks when only working sets change.
  if (grid._lastHtml !== html) {
    clearWallGrid();
    setHtmlIfChanged(grid, html);
  }
  return items.map((p, i) => {
    const card = grid.children[i];
    const rss = p.runtime.rss_mb;
    setText(card.querySelector("small"), rss > 0 ? `${Math.round(rss)} MB` : "—");
    return { card, id: p.id };
  });
}

function markWallPreviewError(card, err) {
  const img = card.querySelector("img");
  const hint = card.querySelector(".wall-frame span");
  hint.hidden = false;
  hint.title = err.message;
  if (!img.hidden && img.getAttribute("src")) {
    card.dataset.previewStale = "1";
    hint.classList.add("wall-stale-pill");
    hint.textContent = "画面保持（重连中）";
    syncWallZoom(card);
  } else {
    releasePreview(img);
    img.hidden = true;
    hint.textContent = "预览暂不可用";
  }
}

async function loadWallPreview({ card, id }, stamp, signal) {
  const img = card.querySelector("img");
  const hint = card.querySelector(".wall-frame span");
  let pending;
  try {
    const response = await api(`/profiles/${encodeURIComponent(id)}/screenshot-live?t=${stamp}`, {
      rawResponse: true, cache: "no-store", signal: AbortSignal.any([signal, AbortSignal.timeout(6000)]),
    });
    const blob = await response.blob();
    if (signal.aborted || uiHidden() || !screenWallOpen()) return;
    if (blob.type !== "image/png" || !blob.size) throw new Error("无效的预览图");
    // A truncated PNG may still have the right MIME type. Decode before swapping.
    pending = URL.createObjectURL(blob);
    if (typeof Image !== "undefined") {
      const frame = new Image();
      frame.src = pending;
      await frame.decode();
      if (signal.aborted || uiHidden() || !screenWallOpen()) return;
    }
    const previous = img.getAttribute("src");
    img.src = pending;
    pending = null;
    img.hidden = false;
    card.querySelector(".wall-frame").disabled = false;
    if (card.dataset?.previewStale) {
      delete card.dataset.previewStale;
      hint.classList.remove("wall-stale-pill");
    }
    hint.hidden = true;
    hint.title = "";
    syncWallZoom(card);
    if (previous) URL.revokeObjectURL(previous);
    return true;
  } catch (err) {
    if (signal.aborted) return;
    markWallPreviewError(card, err);
    return false;
  } finally {
    if (pending) URL.revokeObjectURL(pending);
  }
}

async function refreshScreenWall(manual = false, opening = false) {
  if (!screenWallOpen() || uiHidden()) return;
  stopScreenWall();
  wallRequest = new AbortController();
  const { signal } = wallRequest;
  const current = () => !signal.aborted && !uiHidden() && screenWallOpen();
  const auto = $("#wall-auto");
  const status = $("#wall-status");
  const started = Date.now();
  try {
    // The ordinary profile poll pauses for modals. Read fresh runtime data,
    // not the current table page, so externally started/stopped windows follow.
    const pollSignal = AbortSignal.any([signal, AbortSignal.timeout(6000)]);
    const sort = $("#wall-sort").value;
    const [{ running }, latest] = await Promise.all([
      api("/health", { method: "GET", cache: "no-store", signal: pollSignal }),
      sort === "priority" && (opening || state.rpaRuns.some(runActive))
        ? safeApi("/rpa/runs?limit=50", null, { signal: pollSignal }) : null,
    ]);
    if (!current()) return;
    if (latest?.runs) state.rpaRuns = latest.runs;
    // Some managers omit account health from the sparse cross-page index.
    // Fill just those fields on open; never fetch all profiles on a preview tick.
    if (opening && runningProfiles().some((p) => !p.health_status)) {
      const data = await safeApi("/profiles?status=running", null, { signal: AbortSignal.any([signal, AbortSignal.timeout(6000)]) });
      if (!current()) return;
      const details = new Map((data?.profiles || []).map((p) => [p.id, p]));
      for (const p of state.allProfilesCache) {
        const detail = details.get(p.id);
        if (detail?.health_status) {
          p.health_status = detail.health_status;
          p.health_note = detail.health_note;
        }
      }
    }
    const profiles = wallProfiles(running, $("#wall-filter").value, sort);
    const cards = renderWallGrid(profiles);
    let summary = `共 ${profiles.length} 个窗口`;
    if (cards.length && (manual || auto.checked)) {
      // Don't make the inspected window wait for earlier cards to time out.
      const selected = cards.findIndex(({ card }) => card === wallZoomCard);
      if (selected > 0) cards.unshift(...cards.splice(selected, 1));
      const stamp = Date.now();
      let next = 0, done = 0, held = 0, failed = 0;
      const progress = () => setText(status, `${summary} · 正在刷新 ${done}/${cards.length}`);
      async function worker() {
        while (current() && next < cards.length) {
          const item = cards[next++];
          const ok = await loadWallPreview(item, stamp, signal);
          if (!current()) return;
          if (item.card.dataset?.previewStale) held++;
          else if (!ok) failed++;
          if (++done < cards.length) progress();
        }
      }
      progress();
      await Promise.all(Array.from({ length: Math.min(WALL_CONCURRENCY, cards.length) }, worker));
      if (!current()) return;
      summary += ` · ${new Date(stamp).toLocaleTimeString("zh-CN", { hour12: false })} 刷新`;
      if (held) summary += ` · ${held} 个画面保持中`;
      if (failed) summary += ` · ${failed} 个预览不可用`;
    }
    setText(status, summary + (auto.checked ? "" : " · 自动刷新已暂停"));
  } catch (err) {
    if (!current()) return;
    const cards = $("#wall-grid").children;
    if (cards.length) {
      for (const card of cards) markWallPreviewError(card, err);
    } else {
      $("#wall-empty").classList.remove("hidden");
      setText($("#wall-empty"), "窗口状态暂不可用，请重新刷新");
    }
    setText(status, `窗口状态刷新失败 · ${err.message}`);
  } finally {
    if (current() && auto.checked) {
      wallTimer = setTimeout(() => {
        if (current() && auto.checked) refreshScreenWall();
      }, Math.max(250, 2500 - (Date.now() - started)));
    }
  }
}

function initScreenWall() {
  $("#btn-screen-wall").addEventListener("click", () => {
    wallPage = 0;
    $("#wall-filter").value = "all";
    $("#wall-status").textContent = "";
    $("#wall-empty").classList.remove("hidden");
    $("#wall-empty").textContent = "正在读取运行窗口…";
    openModal("modal-screen-wall");
    refreshScreenWall(false, true);
  });
  for (const key of ["#wall-filter", "#wall-sort"]) {
    $(key).addEventListener("change", () => {
      wallPage = 0;
      refreshScreenWall();
    });
  }
  for (const [key, step] of [["#wall-prev", -1], ["#wall-next", 1]]) {
    $(key).addEventListener("click", () => {
      wallPage += step;
      refreshScreenWall();
    });
  }
  $("#wall-refresh").addEventListener("click", () => refreshScreenWall(true));
  $("#wall-grid").addEventListener("click", (event) => {
    const frame = event.target.closest(".wall-frame");
    if (frame) openWallZoom(frame.closest(".wall-card"));
  });
  $("#wall-zoom-close").addEventListener("click", () => closeWallZoom());
  $("#wall-zoom-refresh").addEventListener("click", () => refreshScreenWall(true));
  $("#wall-auto").addEventListener("change", (event) => {
    if (event.target.checked) return refreshScreenWall();
    stopScreenWall();
    setText($("#wall-status"), "自动刷新已暂停 · 点击「立即刷新」获取最新画面");
  });
  function syncWallVisibility() {
    if (!screenWallOpen()) return;
    if (uiHidden()) stopScreenWall(true);
    else refreshScreenWall();
  }
  document.addEventListener("visibilitychange", syncWallVisibility);
  document.addEventListener("fp-host-visibility", syncWallVisibility);
  for (const [key, visible] of [["#btn-all-silent", false], ["#btn-all-show", true],
                                ["#wall-hide-all", false], ["#wall-show-all", true]]) {
    const btn = $(key);
    btn.addEventListener("click", () => runBusy(btn, async () => {
      await setWindowVisibility(visible);
      if (screenWallOpen()) refreshScreenWall();
      await refreshAll();
    }, "batch"));
  }
}

function initWindowSwitcher() {
  const button = $("#btn-running-windows");
  const popover = $("#running-windows-popover");
  function position() {
    const rect = button.getBoundingClientRect();
    popover.style.top = `${rect.bottom + 7}px`;
    popover.style.left = `${Math.max(8, Math.min(rect.left + 16, innerWidth - popover.offsetWidth - 8))}px`;
  }
  popover.addEventListener("beforetoggle", (event) => {
    const open = event.newState === "open";
    button.setAttribute("aria-expanded", String(open));
    if (open) renderRunningWindows();
    else switcherGeneration++;
  });
  popover.addEventListener("toggle", () => {
    if (popover.matches(":popover-open")) position();
  });
  window.addEventListener("resize", () => {
    if (popover.matches(":popover-open")) position();
  });
  for (const [shortcut, target] of [["#running-arrange", "#btn-arrange-grid"], ["#running-stop-all", "#btn-stop-all"]]) {
    $(shortcut).addEventListener("click", () => {
      popover.hidePopover();
      $(target).click();
    });
  }
}

// Only IPs and nodes are exits; a shared gateway alone is not a shared exit.
function renderSharingNotice(sharing) {
  const groups = [...sharing].filter(([key, ids]) =>
    (key.startsWith("exit_ip:") || key.startsWith("clash_node:")) && ids.size >= 5);
  const signature = JSON.stringify(groups.map(([key, ids]) => [key, ids.size]).sort());
  for (const banner of $$(".sharing-notice")) {
    if (banner._sharingSignature === signature) continue;
    banner._sharingSignature = signature;
    banner.classList.toggle("hidden", !groups.length);
    if (!groups.length) continue;
    const max = Math.max(...groups.map(([, ids]) => ids.size));
    banner.querySelector("span").textContent = `有 ${groups.length} 个出口 IP 或节点被至少 5 个环境共用，最多 ${max} 个环境。`;
  }
}

function buildConflictMaps() {
  const byProfile = new Map();
  const sharing = new Map();
  const add = (key, id) => {
    if (!sharing.has(key)) sharing.set(key, new Set());
    sharing.get(key).add(id);
  };
  // Most index entries are intentionally sparse. Join the server's cross-page
  // conflicts by ID rather than fetching every environment's full details.
  const current = new Map(state.profiles.map((p) => [p.id, p]));
  for (const item of state.allProfilesCache) {
    const p = current.get(item.id) || item;
    const node = p.runtime?.clash_node || p.clash_node;
    if (node) add(`clash_node:${node}`, p.id);
    if (profileExit(p)) add(`exit_ip:${profileExit(p)}`, p.id);
  }
  for (const cf of state.conflicts || []) {
    for (const pid of cf.profile_ids || []) {
      const list = byProfile.get(pid) || [];
      list.push(cf);
      byProfile.set(pid, list);
      if (cf.value) add(`${cf.kind}:${cf.value}`, pid);
    }
  }
  return { byProfile, sharing };
}

// Only internal, literal sprite names are passed here.
function icon(name) {
  return `<svg class="icon" width="16" height="16" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

function copyIcon(value, label) {
  return value ? `<button class="btn btn-ghost btn-xs copy-icon copy-inline" data-copy-text="${esc(value)}" title="复制${label}" aria-label="复制${label}">${icon("copy")}</button>` : "";
}

// Some imports store an inbox URL inside notes. Never put it in a tooltip,
// input or clipboard. Keep the original bytes on no-op edits.
function remarkParts(notes, inline = true) {
  const original = String(notes || "");
  const links = [];
  const text = original.replace(/https?:\/\/[^\s，；]+/gi, (url) => {
    if (!inline && !/\/api\/email\b|[?&]token=/i.test(url)) return url;
    links.push(url);
    return "";
  }).trim();
  return {
    text,
    merge: (value) => value.trim() === text ? original : [value.trim(), ...links].filter(Boolean).join("\n"),
  };
}

function editRemark(button) {
  const id = button.dataset.id;
  const profile = state.profiles.find((p) => p.id === id);
  if (!profile) return;
  const original = profile.notes;
  const remark = remarkParts(original);
  const input = document.createElement(remark.text.includes("\n") ? "textarea" : "input");
  input.className = "remark-input";
  input.setAttribute("aria-label", "编辑备注");
  input.value = remark.text;
  button.hidden = true;
  button.after(input);
  let cancelled = false;
  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229 || !["Enter", "Escape"].includes(event.key)) return;
    event.preventDefault();
    cancelled = event.key === "Escape";
    input.blur();
    button.focus({ preventScroll: true });
  });
  input.addEventListener("blur", async () => {
    const notes = remark.merge(input.value);
    input.remove();
    button.hidden = false;
    // Resume a render deferred while typing, even on Escape or a no-op blur.
    if (cancelled || notes === original) return renderProfiles();
    if (state.profiles.find((p) => p.id === id)?.notes !== original) {
      toast("备注已变更，请核对后重试", "err");
      return renderProfiles();
    }
    await runBusy(button, async () => {
      const saved = await api(`/profiles/${encodeURIComponent(id)}`, { method: "PATCH", body: { notes } });
      const current = state.profiles.find((p) => p.id === id);
      if (current) current.notes = saved.notes ?? notes;
      toast("备注已保存");
    }, `remark:${id}`);
    renderProfiles();
  }, { once: true });
  input.focus({ preventScroll: true });
  input.select();
}

// Keep remarks and volatile working sets out of the row signature: a change
// should only touch the corresponding label, never replace 100 rows of controls.
function updateProfileDetails(tbody) {
  state.profiles.forEach((p, i) => {
    const button = tbody.rows[i].querySelector(".quick-remark");
    const { text } = remarkParts(p.notes);
    setText(button.querySelector("span"), text || "添加备注…");
    button.classList.toggle("empty", !text);
    const hint = text || "添加备注";
    if (button.title !== hint) button.title = hint;
    if (!p.running) return;
    const runtime = p.runtime || {};
    const stats = state.resources?.profiles?.[p.id];
    const rss = Number(runtime.rss_mb ?? stats?.rss_mb) || 0;
    const label = [rss > 0 ? `${Math.round(rss)} MB` : "", runtime.eco_mode ? "省电" : ""].filter(Boolean).join(" · ");
    const pill = tbody.rows[i].querySelector(".profile-memory");
    if (pill.textContent !== label) pill.textContent = label;
    const count = runtime.proc_count ?? stats?.proc_count;
    const title = [
      "工作集", count && `${count} 个进程`, runtime.pid && `PID ${runtime.pid}`,
      stats?.cpu_time_s != null && `CPU ${stats.cpu_time_s}s`,
    ].filter(Boolean).join(" · ");
    if (pill.title !== title) pill.title = title;
  });
}

function updateProfileSelection() {
  if (state.view === "profiles") state.studioTargetIds = [...state.selectedIds];
  setText($("#selected-count"), state.selectedIds.size);
  $("#profile-batch-bar").classList.toggle("hidden", !state.selectedIds.size);
  setText($("#batch-url-count"), state.selectedIds.size);
  setText($("#batch-tags-count"), state.selectedIds.size);
  for (const b of $$("#profile-batch-bar [data-batch]")) {
    setDisabled(b, !state.selectedIds.size || b.hasAttribute("aria-busy"));
  }
  const checkAll = $("#check-all-profiles");
  checkAll.indeterminate = state.selectedIds.size > 0 && state.selectedIds.size < state.profiles.length;
  checkAll.checked = state.profiles.length > 0 && state.profiles.every((p) => state.selectedIds.has(p.id));
}

// A short display label, not a unique identifier or a hardware measurement.
function seedTag(seed) {
  if (!seed) return "";
  let hash = 2166136261;
  for (let i = 0; i < seed.length; i++) {
    hash = Math.imul(hash ^ seed.charCodeAt(i), 16777619);
  }
  return "#" + (hash >>> 0).toString(36).toUpperCase().padStart(6, "0").slice(-6);
}

function renderFingerprint(p) {
  const tag = seedTag(p.seed);
  const [platform, osIcon] = p.platform === "windows" ? ["Win", icon("os-win")]
    : p.platform === "macos" ? ["Mac", icon("os-mac")]
    : p.platform === "linux" ? ["Linux", icon("os-linux")] : [p.platform || "—", ""];
  const auto = p.auto_rotate_fingerprint || state.settings?.default_auto_rotate_fingerprint;
  const hardware = [
    p.hardware_concurrency && `${p.hardware_concurrency} 核`,
    p.gpu_renderer || p.gpu_vendor,
  ].filter(Boolean).join(" · ");
  const title = [
    p.platform, p.kernel_id || state.defaultKernelId,
    tag && `种子摘要 ${tag}`, auto && "自动换指纹", hardware,
    p.screen_width && p.screen_height && `${p.screen_width}×${p.screen_height}`,
    p.timezone || (p.geoip ? "GeoIP" : "默认时区"), p.locale || "自动",
  ].filter(Boolean).join(" · ");
  return `<div class="fingerprint-info" title="${esc(title)}">
    <div class="profile-inline">${osIcon}<span class="clip">${esc(platform)} · <span class="seed-tag">${tag || "未设置种子"}</span></span></div>
    ${auto ? '<span class="pill pill-accent">自动换指纹</span>' : ""}
  </div>`;
}

function renderProfiles() {
  // An in-flight poll may finish while the operator is composing a remark.
  if ($("#profiles-tbody .remark-input:focus")) return;
  for (const btn of $$("#profile-quick-pills [data-status]")) {
    const active = String(btn.dataset.status === state.statusFilter);
    if (btn.getAttribute("aria-pressed") !== active) btn.setAttribute("aria-pressed", active);
  }
  $("#filter-status").value = state.statusFilter;
  $("#profile-network-filter").value = state.networkFilter;
  $("#profile-health-filter").value = state.healthFilter;
  // Group tabs
  const tabs = $("#profile-group-tabs");
  const totalAll = state.sysInfo?.counts?.profiles ?? state.totalProfiles;
  let tabHtml = `<button class="group-tab ${state.activeGroup === "all" ? "active" : ""}" data-gid="all">全部分组 (${totalAll})</button>`;
  for (const g of state.groups) {
    tabHtml += `<button class="group-tab ${state.activeGroup === g.id ? "active" : ""}" data-gid="${esc(g.id)}">${esc(g.name)} (${g.profile_count})</button>`;
  }
  setHtmlIfChanged(tabs, tabHtml);
  setText($("#group-filter span"), state.groups.find((g) => g.id === state.activeGroup)?.name || "全部分组");

  // Populate tag filter dropdown from observed tags
  const tagSel = $("#profile-tag-filter");
  if (tagSel) {
    const tagSet = new Set();
    for (const p of state.allProfilesCache) {
      for (const t of p.tags || []) tagSet.add(t);
    }
    const prevTag = state.tagFilter;
    if (prevTag) tagSet.add(prevTag);
    setHtmlIfChanged(tagSel, `<option value="">全部标签</option>` +
      [...tagSet].sort().map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join(""));
    tagSel.value = prevTag;
  }

  const { byProfile, sharing } = buildConflictMaps();
  renderSharingNotice(sharing);

  updateProfileSelection();

  // Pagination controls
  const totalPages = Math.max(1, Math.ceil((state.totalProfiles || 0) / state.pageSize));
  setText($("#pagination-info"), `共 ${state.totalProfiles} 条 · 第 ${state.page} / ${totalPages} 页`);
  setText($("#page-indicator"), `${state.page} / ${totalPages}`);
  setDisabled($("#btn-page-first"), state.page <= 1);
  setDisabled($("#btn-page-prev"), state.page <= 1);
  setDisabled($("#btn-page-next"), state.page >= totalPages);
  setDisabled($("#btn-page-last"), state.page >= totalPages);

  const tbody = $("#profiles-tbody");
  const empty = $("#profiles-empty");
  const pageKey = JSON.stringify([state.page, state.pageSize, state.activeGroup, state.search,
    state.networkFilter, state.statusFilter, state.tagFilter, state.healthFilter]);
  if (tbody._pageKey !== pageKey) {
    $(".profile-scroll").scrollTop = 0;
    tbody._pageKey = pageKey;
  }

  empty.classList.toggle("hidden", !!state.profiles.length);

  const rows = state.profiles.map((p) => {
    const proxyHtml = renderProfileProxy(p, byProfile.get(p.id) || [], sharing);
    const hibRec = state.hibernation.hibernatedById.get(p.id);
    const rFlags = state.hibernation.flagsById.get(p.id) || {};
    const flagBadges = [
      rFlags.pinned_resident ? '<span class="pill" title="已锁定常驻，自动休眠豁免">常驻</span>' : "",
      rFlags.bound_exit_ip ? `<span class="pill pill-green" title="固定出口漂移锁：${esc(rFlags.bound_exit_ip)}">锁IP</span>` : "",
    ].filter(Boolean).join("");
    let statusHtml = hibRec
      ? `<span class="pill pill-accent" title="已快照保存 ${esc(hibRec.tab_count || 0)} 个网页标签，当前占用 0 MB 内存">已休眠 · ${esc(hibRec.tab_count || 0)} 标签</span>`
      : `<span class="run-status"><i class="status-dot off"></i>已停止</span>`;
    if (p.running) {
      statusHtml = `${windowStatus(p, true)}
        <span class="cell-sub profile-memory"></span>`;
      if (p.runtime?.proxy_warning) {
        statusHtml += `<span class="pill pill-amber" title="启动时代理异常：${esc(p.runtime.proxy_warning)}" aria-label="警告">${icon("warning")}</span>`;
      }
    }

    const tags = (p.tags || []).filter((tag) => !["已配邮箱", "…", "⋯", "..."].includes(tag));
    const visibleTags = tags.length > 2 ? tags.slice(0, 1) : tags;
    const tagsHtml = visibleTags.map((tag) => `<span class="tag-chip">${esc(tag)}</span>`).join("");
    const moreTags = tags.length > visibleTags.length ? `+${tags.length - visibleTags.length}` : "";

    const totpBtn = p.totp_secret
      ? `<button class="btn btn-amber btn-xs" data-act="totp" data-id="${esc(p.id)}" title="复制当前 2FA 验证码" aria-label="复制当前 2FA 验证码">2FA</button>`
      : "";
    const primaryUrl = resolveProfilePrimaryUrl(p);
    const platform = platformLabel(primaryUrl, p.account_user);
    const openUrlBtn = primaryUrl
      ? `<button class="btn btn-ghost btn-xs" data-act="open-url" data-id="${esc(p.id)}" aria-label="直达链接" title="在环境中打开关联链接">${icon("link")}</button>`
      : "";

    return `
      <tr${p.running ? ` class="running-row" style="--profile-color:${profileColor(p)}"` : ""}>
        <td class="col-check"><input type="checkbox" class="row-check" aria-label="选择 ${esc(p.name)}" data-id="${esc(p.id)}" /></td>
        <td class="col-seq">${sequenceBadge(p)}</td>
        <td class="col-group"><span class="clip" title="${esc(p.group_name)}">${esc(p.group_name || "未分组")}</span></td>
        <td class="col-name">
          <div class="profile-inline"><b class="clip" title="${esc(p.name)} · ${esc(p.id)}">${esc(p.name)}</b>${totpBtn}</div>
        </td>
        <td class="col-proxy">${proxyHtml}</td>
        <td class="col-account">
          ${p.account_user ? `<div class="profile-inline"><span class="clip" title="${esc(p.account_user)}">${esc(p.account_user)}</span>${copyIcon(p.account_user, "账号")}</div>` : ""}
          ${primaryUrl ? `<div class="profile-inline cell-sub"><span class="clip">${esc(platform || "关联链接")}</span>${openUrlBtn}</div>` : p.account_user ? "" : "—"}
        </td>
        <td class="col-tags">${tagsHtml ? `<span class="profile-tags" title="${esc(tags.join(", "))}">${tagsHtml}${moreTags}</span>` : ""}</td>
        <td class="col-remark">
          <button class="quick-remark" data-id="${esc(p.id)}" aria-label="编辑 ${esc(p.name)} 的备注"><span class="clip"></span>${icon("pencil")}</button>
        </td>
        <td class="col-fingerprint">${renderFingerprint(p)}</td>
        <td class="col-status">${statusHtml}${flagBadges}${healthBadge(p)}</td>
        <td class="col-actions">
          <div class="actions-cell">
            ${p.running ? windowButtons(p) : `
              ${hibRec
                ? `<button class="btn btn-primary btn-xs btn-open-profile" data-act="wake" data-id="${esc(p.id)}">唤醒</button>`
                : `<button class="btn btn-primary btn-xs btn-open-profile" data-act="start" data-id="${esc(p.id)}">打开</button>`}
              <button class="btn btn-ghost btn-xs" data-act="edit" data-id="${esc(p.id)}">编辑</button>`}
            <button class="btn btn-ghost btn-xs" data-more aria-label="更多操作" aria-expanded="false">${icon("more")}</button>
            <div class="profile-more" popover>
            ${p.running ? `
              ${p.runtime?.headless ? "" : `<button class="btn btn-ghost btn-xs" data-act="focus" data-id="${esc(p.id)}">定位窗口</button>`}
              <button class="btn btn-ghost btn-xs" data-act="hibernate" data-id="${esc(p.id)}">休眠换出（保留标签）</button>
              <button class="btn btn-ghost btn-xs" data-act="edit" data-id="${esc(p.id)}">编辑</button>
              <button class="btn btn-ghost btn-xs" data-act="debug" data-id="${esc(p.id)}">监视</button>` : `
              <button class="btn btn-ghost btn-xs" data-act="start-silent" data-id="${esc(p.id)}">${icon("moon")} 静默打开（后台运行）</button>`}
            <button class="btn btn-ghost btn-xs" data-act="preflight" data-id="${esc(p.id)}">防关联与出口体检</button>
            <button class="btn btn-ghost btn-xs" data-act="pin-resident" data-id="${esc(p.id)}">${rFlags.pinned_resident ? "取消常驻锁定" : "设为常驻不休眠"}</button>
            <button class="btn btn-ghost btn-xs" data-act="self-check" data-id="${esc(p.id)}" title="检查当前控制台兼容性，不启动环境">${icon("find")} 自检</button>
            <button class="btn btn-ghost btn-xs" data-act="folder" data-id="${esc(p.id)}" title="打开环境数据目录">${icon("group")} 目录</button>
            ${p.has_email_api || p.email_api_url ? `<button class="btn btn-ghost btn-xs" data-act="fetch-otp" data-id="${esc(p.id)}">${icon("copy")} 复制邮箱验证码</button>` : ""}
            <button class="btn btn-ghost btn-xs" data-act="set-health" data-id="${esc(p.id)}">标记健康状态</button>
            <button class="btn btn-ghost btn-xs" data-act="cookies" data-id="${esc(p.id)}" title="Cookie 导入导出">Cookie</button>
            <button class="btn btn-ghost btn-xs" data-act="clone" data-id="${esc(p.id)}" title="克隆环境">克隆</button>
            <button class="btn btn-ghost btn-xs" data-act="explain" data-id="${esc(p.id)}">指纹解释</button>
            <button class="btn btn-ghost btn-xs" data-act="cache" data-id="${esc(p.id)}">清缓存</button>
            <button class="btn btn-ghost btn-xs" data-act="new-fp" data-id="${esc(p.id)}"
              ${p.running ? 'disabled title="请先关闭窗口再更换指纹"' : 'title="更换新指纹"'}>更换新指纹</button>
            <button class="btn btn-ghost btn-xs" data-act="trash" data-id="${esc(p.id)}" title="移入回收站">删除</button>
            <button class="btn btn-ghost btn-xs" data-act="copy-info" data-id="${esc(p.id)}">${icon("copy")} 复制环境信息 (序号/名称/账号/代理)</button>
            </div>
          </div>
        </td>
      </tr>
    `;
  }).join("");
  const focused = document.activeElement;
  const focusedId = focused?.matches(".row-check") && focused.dataset.id;
  if (setHtmlIfChanged(tbody, rows)) {
    for (const trigger of tbody.querySelectorAll("[data-more]")) {
      const menu = trigger.nextElementSibling;
      // Native invokers toggle on repeat click and restore focus on Escape.
      trigger.popoverTargetElement = menu;
      menu.ontoggle = () => {
        const open = menu.matches(":popover-open");
        trigger.setAttribute("aria-expanded", String(open));
        if (open) positionProfileMenu(trigger, menu);
      };
    }
  }
  // Selection is mutable independently of row HTML (e.g. after a batch action).
  for (const box of tbody.querySelectorAll(".row-check")) {
    const checked = state.selectedIds.has(box.dataset.id);
    if (box.checked !== checked) box.checked = checked;
    if (box.dataset.id === focusedId && !focused.isConnected) box.focus({ preventScroll: true });
  }
  updateProfileDetails(tbody);
}

function renderGroups() {
  const tbody = $("#groups-tbody");
  setHtmlIfChanged(tbody, state.groups.map((g) => `
    <tr>
      <td class="mono">${esc(g.id)}</td>
      <td><b>${esc(g.name)}</b></td>
      <td>${esc(g.sort_order ?? "—")}</td>
      <td><span class="pill pill-accent">${g.profile_count} 个环境</span></td>
      <td class="muted">${esc(g.remark || "-")}</td>
      <td class="col-actions">
        <div class="actions-cell">
          <button class="btn btn-secondary btn-xs" data-gact="filter" data-gid="${esc(g.id)}">查看环境</button>
          ${g.id !== "default" ? `
            <button class="btn btn-secondary btn-xs" data-gact="edit" data-gid="${esc(g.id)}">编辑</button>
            <button class="btn btn-danger-outline btn-xs" data-gact="delete" data-gid="${esc(g.id)}">删除</button>
          ` : `<span class="muted">系统内置</span>`}
        </div>
      </td>
    </tr>
  `).join(""));
}

function syncProxySelection() {
  const rows = $("#proxies-tbody").querySelectorAll?.(".proxy-row-check") || [];
  let onPage = 0;
  for (const row of rows) {
    row.checked = state.selectedProxyIds.has(row.dataset.pid);
    if (row.checked) onPage++;
  }
  const all = $("#proxy-check-all");
  all.disabled = !rows.length;
  all.checked = onPage > 0 && onPage === rows.length;
  all.indeterminate = onPage > 0 && onPage < rows.length;
  const count = state.selectedProxyIds.size;
  const busy = pendingActions.has("proxy-batch");
  setText($("#proxy-filter-summary"), `已选 ${count} 条` + (count > onPage ? `（本页 ${onPage}）` : ""));
  setDisabled($("#btn-proxy-clear-selection"), !count);
  setDisabled($("#btn-proxy-check-selected"), !count || busy);
  setDisabled($("#btn-proxy-batch-delete"), !count || busy);
  setDisabled($("#btn-proxy-clean-dead"), busy || !state.proxies.some(px =>
    px.last_check_ok === false || state.settings?.proxy_purity_map?.[px.id]?.tier === "dead"));
}

function renderProxies() {
  const tbody = $("#proxies-tbody");
  const q = String($("#proxy-search")?.value || "").trim().toLowerCase();
  const tier = state.proxyTierFilter || "all";
  const size = state.proxyPageSize || 50;
  const info = state.settings?.proxy_purity_map || {};
  // Count exits across the entire pool, including rows hidden by the current search.
  const seen = new Set(), validIds = new Set();
  const duplicates = new Set(state.conflicts
    .filter(c => c.kind === "exit_ip" && c.profile_ids?.length >= 5).map(c => c.value));
  for (const px of state.proxies) {
    validIds.add(px.id);
    const ip = px.last_exit_ip || info[px.id]?.ip;
    if (ip && seen.has(ip)) duplicates.add(ip);
    if (ip) seen.add(ip);
  }
  for (const id of state.selectedProxyIds) {
    if (!validIds.has(id)) state.selectedProxyIds.delete(id);
  }

  const counts = { all: 0, clean_isp: 0, flagged_proxy: 0, datacenter: 0, dead: 0, unused: 0, dup_ip: 0 };
  const matches = state.proxies.filter(px => {
    const purity = info[px.id];
    if (q && ![px.name, px.host, px.port, px.last_exit_ip, purity?.ip, purity?.country, purity?.isp, px.remark]
      .some(field => String(field ?? "").toLowerCase().includes(q))) return false;
    const kind = px.last_check_ok === false ? "dead" : purity?.tier;
    const unused = !Number(px.used_by_count);
    const duplicate = duplicates.has(px.last_exit_ip || purity?.ip);
    counts.all++;
    if (["clean_isp", "flagged_proxy", "datacenter", "dead"].includes(kind)) counts[kind]++;
    if (unused) counts.unused++;
    if (duplicate) counts.dup_ip++;
    return tier === "all" || tier === kind || (tier === "unused" && unused) || (tier === "dup_ip" && duplicate);
  });
  for (const btn of $("#proxy-tier-filter").querySelectorAll?.("[data-ptier]") || []) {
    btn.setAttribute("aria-pressed", String(btn.dataset.ptier === tier));
    setText(btn.querySelector("span"), counts[btn.dataset.ptier]);
  }
  const pages = Math.max(1, Math.ceil(matches.length / size));
  state.proxyPage = Math.min(pages, Math.max(1, state.proxyPage || 1));
  const start = (state.proxyPage - 1) * size;
  setText($("#proxy-page-info"), `共 ${matches.length} 条 · 第 ${state.proxyPage} / ${pages} 页`);
  setDisabled($("#btn-proxy-prev"), state.proxyPage === 1);
  setDisabled($("#btn-proxy-next"), state.proxyPage === pages);
  $("#proxies-empty").classList[state.proxies.length ? "add" : "remove"]("hidden");
  $("#proxy-no-matches").classList[!state.proxies.length || matches.length ? "add" : "remove"]("hidden");

  setHtmlIfChanged(tbody, matches.slice(start, start + size).map((px) => {
    const purity = state.settings?.proxy_purity_map?.[px.id];
    const pBadge = renderPurityBadge(px.id);
    const ip = px.last_exit_ip || purity?.ip;
    const isDupIp = Boolean(ip && duplicates.has(ip));
    let chk;
    if (px.last_check_ok === true) {
      const ms = px.last_latency_ms;
      const measured = Number.isFinite(ms) && ms > 0;
      const tone = !measured || ms < 200 ? "green" : ms < 500 ? "amber" : "red";
      chk = `<div class="proxy-check">${esc(ip || "—")}${copyIcon(ip, "出口 IP")}
        <span class="pill pill-${tone}">${measured ? `${ms} ms` : "可用"}</span></div>`;
      if (px.last_timezone) chk += `<div class="cell-sub">${esc(px.last_timezone)}</div>`;
    } else if (px.last_check_ok === false) {
      chk = `<span class="pill pill-red">不可用${px.last_latency_ms > 0 ? ` · ${esc(px.last_latency_ms)} ms` : ""}</span>`;
    } else if (purity) {
      chk = purity.ip ? `<div class="proxy-check">${esc(purity.ip)}${copyIcon(purity.ip, "出口 IP")}</div>` : "";
    } else {
      chk = '<span class="pill">未检测</span>';
    }
    if (pBadge) chk += ` ${pBadge}`;
    if (isDupIp) chk += ' <span class="pill pill-amber">重复出口 IP</span>';
    if (px.last_check_ok == null && purity) {
      const detail = [purity.country, purity.isp].filter(Boolean).join(" · ");
      if (detail) chk += `<div class="cell-sub">${esc(detail)}</div>`;
    }
    const address = `${px.proxy_type}://${px.host}:${px.port}`;
    return `
      <tr class="${isDupIp ? "row-warn" : ""}">
        <td class="col-check"><input type="checkbox" class="proxy-row-check" data-pid="${esc(px.id)}" aria-label="选择代理 ${esc(px.name || address)}" /></td>
        <td><b>${esc(px.name)}</b></td>
        <td><div class="proxy-address mono">${esc(address)}${copyIcon(address, "代理地址")}</div>
          ${px.username ? '<div class="cell-sub">需要认证</div>' : ""}</td>
        <td><span class="pill">${esc(px.used_by_count || 0)}</span></td>
        <td>${chk}</td>
        <td class="muted">${esc(px.remark || "-")}</td>
        <td class="col-actions">
          <div class="actions-cell">
            <button class="btn btn-secondary btn-xs" data-pact="edit" data-pid="${esc(px.id)}">编辑</button>
            <button class="btn btn-secondary btn-xs" data-pact="check" data-pid="${esc(px.id)}">检测</button>
            <button class="btn btn-danger-outline btn-xs" data-pact="delete" data-pid="${esc(px.id)}">删除</button>
          </div>
        </td>
      </tr>
    `;
  }).join(""));
  syncProxySelection();
}

async function deleteProxies(cleanDead) {
  const ids = [...state.selectedProxyIds];
  if (!cleanDead && !ids.length) return;
  const scope = cleanDead ? "整个代理池的失效代理（不限当前筛选）" : `选中的 ${ids.length} 条代理（包含跨页选择）`;
  if (!confirm(`确认删除${scope}？关联的已停止环境将解除绑定，重新打开时可能直连。`)) return;
  const body = cleanDead ? { tiers: ["dead"] } : { proxy_ids: ids };
  body.unbind_stopped_profiles = true;
  let result;
  try {
    result = await workbenchApi("/proxies/batch-delete", { method: "POST", body });
  } catch (err) {
    // Only an absent batch route may fall back. Never retry a rejected mutation.
    if (cleanDead || err.status !== 404 || err.routeMissing === false) throw err;
    const running = state.sysInfo?.counts?.running
      ? (await api("/profiles?status=running")).profiles : [];
    const inUse = new Set(running.map(p => p.proxy_pool_item?.id || p.proxy_id));
    result = { deleted: [], unbound_profiles: 0, skipped: [] };
    for (const id of ids) {
      if (inUse.has(id)) {
        result.skipped.push(id);
        continue;
      }
      try {
        const res = await api(`/proxies/${encodeURIComponent(id)}`, { method: "DELETE" });
        result.deleted.push(id);
        result.unbound_profiles += res.unbound_profiles ?? 0;
      } catch (error) {
        await refreshAll();
        throw new Error(`已删除 ${result.deleted.length} 条代理，后续删除已停止：${error.message}`);
      }
    }
  }
  const deleted = result.deleted_count ?? result.deleted?.length ?? result.deleted ?? 0;
  const unbound = result.unbound_profiles ?? result.unbound_count ?? 0;
  const skipped = result.skipped_count ?? result.skipped?.length ?? result.skipped_running?.length ?? 0;
  toast(`已删除 ${deleted} 条代理，解除 ${unbound} 个环境的绑定` + (skipped ? `，跳过 ${skipped} 条` : ""));
  await refreshAll();
}

function initProxyControls() {
  function showPage(page = 1) {
    state.proxyPage = page;
    renderProxies();
    $("#view-proxies .table-wrap").scrollTop = 0;
  }
  $("#proxy-tier-filter").addEventListener("click", e => {
    const btn = e.target.closest("[data-ptier]");
    if (!btn) return;
    state.proxyTierFilter = btn.dataset.ptier;
    showPage();
  });
  $("#proxy-search").addEventListener("input", () => showPage());
  $("#btn-proxy-filter-reset").addEventListener("click", () => {
    $("#proxy-search").value = "";
    state.proxyTierFilter = "all";
    showPage();
  });
  $("#proxy-page-size").addEventListener("change", e => {
    state.proxyPageSize = Number(e.target.value);
    showPage();
  });
  $("#btn-proxy-prev").addEventListener("click", () => showPage(state.proxyPage - 1));
  $("#btn-proxy-next").addEventListener("click", () => showPage(state.proxyPage + 1));
  $("#proxies-tbody").addEventListener("change", e => {
    if (!e.target.matches(".proxy-row-check")) return;
    const id = e.target.dataset.pid;
    if (e.target.checked) state.selectedProxyIds.add(id);
    else state.selectedProxyIds.delete(id);
    syncProxySelection();
  });
  $("#proxy-check-all").addEventListener("change", e => {
    for (const row of $$("#proxies-tbody .proxy-row-check")) {
      if (e.target.checked) state.selectedProxyIds.add(row.dataset.pid);
      else state.selectedProxyIds.delete(row.dataset.pid);
    }
    syncProxySelection();
  });
  $("#btn-proxy-clear-selection").addEventListener("click", () => {
    state.selectedProxyIds.clear();
    syncProxySelection();
  });
  function bindBatch(btn, action) {
    btn.addEventListener("click", async () => {
      await runBusy(btn, async () => {
        syncProxySelection();
        await action();
      }, "proxy-batch");
      syncProxySelection();
    });
  }
  bindBatch($("#btn-proxy-check-selected"), async () => {
    if (!state.selectedProxyIds.size) return; // Empty proxy_ids means the whole pool.
    const res = await api("/proxies/batch-check", {
      method: "POST", body: { proxy_ids: [...state.selectedProxyIds] },
    });
    toast(`选中代理检测完成：${res.ok_count}/${res.checked} 可用`);
    await refreshAll();
  });
  bindBatch($("#btn-proxy-batch-delete"), () => deleteProxies(false));
  bindBatch($("#btn-proxy-clean-dead"), () => deleteProxies(true));
}

let filterGeneration = 0;
async function refreshClashFilter() {
  const generation = ++filterGeneration;
  const input = $("#clash-node-filter");
  const pattern = input.value.trim();
  const hint = $("#clash-filter-error");
  let nodes = state.clashNodes;
  try {
    // Filter only the table. The editor always needs the complete node list.
    if (pattern) {
      const res = await api(`/clash/nodes?filter=${encodeURIComponent(pattern)}`);
      if (generation !== filterGeneration) return;
      nodes = res.nodes || [];
    }
    hint.textContent = "";
    input.removeAttribute("aria-invalid");
  } catch (err) {
    if (generation !== filterGeneration) return;
    hint.textContent = err.status === 400 ? "请补全或修正正则表达式" : err.message;
    input.setAttribute("aria-invalid", "true");
    nodes = [];
  }
  renderClash(nodes);
}

function renderClash(nodes) {
  const st = state.clashStatus || {};
  const procPill = $("#clash-proc-pill");
  procPill.textContent = st.running ? `运行中 (PID ${st.pid})` : "待机（按需自动拉起）";
  procPill.className = `pill ${st.running ? "pill-green" : ""}`;

  const countPill = $("#clash-node-count-pill");
  if (countPill) countPill.textContent = `${nodes.length} 节点`;

  const subs = st.subscriptions || [];
  $("#clash-subs-list").innerHTML = subs.length
    ? subs.map((s) => `
      <div class="stack-item">
        <div>
          <b>${esc(s.name)}</b> <span class="pill pill-accent">${esc(s.node_count ?? 0)} 节点</span>
          <div class="cell-sub mono">${esc(s.source)} · 更新 ${esc(s.updated_at || "")}</div>
        </div>
        <div class="actions-cell">
          <button class="btn btn-secondary btn-xs" data-csub="refresh" data-sid="${esc(s.id)}">${icon("refresh")} 刷新</button>
          <button class="btn btn-danger-outline btn-xs" data-csub="delete" data-sid="${esc(s.id)}">删除</button>
        </div>
      </div>
    `).join("")
    : `<div class="muted">暂无订阅，点击右上角「导入 Clash 订阅」添加订阅链接或粘贴 YAML</div>`;

  const listeners = st.active_listeners || [];
  $("#clash-listeners-list").innerHTML = listeners.length
    ? listeners.map((l) => `
      <div class="stack-item">
        <div>
          <span class="pill pill-green">${esc(l.proxy_url)}</span>
          <b style="margin-left:6px">${esc(l.node_name)}</b>
        </div>
        <div class="actions-cell">
          <span class="pill">Profile: ${esc(l.profile_id)}</span>
          <button class="btn btn-ghost btn-xs copy-inline" data-copy-text="${esc(l.proxy_url)}">复制</button>
        </div>
      </div>
    `).join("")
    : `<div class="muted">当前无运行中的 Clash 绑定环境；启动绑定了 Clash 节点的环境后自动分配端口</div>`;

  setHtmlIfChanged($("#clash-nodes-tbody"), nodes.length
    ? nodes.map((n) => {
        let dpill = `<span class="pill">未测</span>`;
        if (typeof n.delay_ms === "number") {
          if (n.delay_ms > 0) {
            const cls = n.delay_ms < 200 ? "pill-green" : n.delay_ms < 500 ? "pill-amber" : "pill-red";
            dpill = `<span class="pill ${cls}">${n.delay_ms} ms</span>`;
          } else {
            dpill = `<span class="pill pill-red">超时</span>`;
          }
        }
        return `
          <tr>
            <td><b>${esc(n.name)}</b></td>
            <td><span class="pill">${esc(n.type)}</span></td>
            <td class="mono cell-sub">${esc(n.server)}:${esc(n.port)}</td>
            <td class="mono cell-sub">${esc(n.sub_id || "-")}</td>
            <td>${dpill}</td>
            <td>
              <button class="btn btn-secondary btn-xs" data-cnode-create="${esc(n.name)}" data-sid="${esc(n.sub_id)}">用此节点新建环境</button>
            </td>
          </tr>
        `;
      }).join("")
    : `<tr><td colspan="6" class="muted" style="text-align:center;padding:24px">暂无匹配节点</td></tr>`);
}

function renderExtensions() {
  const grid = $("#extensions-grid");
  const empty = $("#extensions-empty");
  if (!grid || !empty) return;
  if (!state.extensions.length) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  grid.innerHTML = state.extensions.map((ext) => {
    const initials = (ext.name || "EX").slice(0, 2).toUpperCase();
    const perms = [...(ext.permissions || []), ...(ext.host_permissions || [])];
    const permsHtml = perms.slice(0, 6).map((pm) => `<span class="tag-chip">${esc(pm)}</span>`).join("") +
      (perms.length > 6 ? `<span class="pill">+${perms.length - 6}</span>` : "");
    const scopeParts = [];
    if (ext.enabled_global) scopeParts.push(`<span class="pill pill-green">全局启用</span>`);
    if ((ext.group_ids || []).length) scopeParts.push(`<span class="pill pill-accent">${ext.group_ids.length} 个分组</span>`);
    if ((ext.profile_ids || []).length) scopeParts.push(`<span class="pill pill-accent">${ext.profile_ids.length} 个环境</span>`);
    if (!scopeParts.length) scopeParts.push(`<span class="pill">未分配范围</span>`);

    return `
      <div class="asset-card">
        <div class="asset-card-head">
          <div class="asset-icon">${esc(initials)}</div>
          <div class="asset-meta">
            <div class="asset-title">
              <span>${esc(ext.name)}</span>
              <span class="pill">v${esc(ext.version)}</span>
              <span class="pill">MV${ext.manifest_version || 3}</span>
              <span class="pill">${esc(ext.source_type || "zip")}</span>
            </div>
            <div class="asset-id">ID: ${esc(ext.id)} <button class="btn btn-ghost btn-xs copy-inline" data-copy-text="${esc(ext.id)}">复制</button></div>
            ${ext.description ? `<div class="cell-sub">${esc(ext.description)}</div>` : ""}
          </div>
        </div>
        <div>
          <div class="badge-row">${scopeParts.join("")}</div>
          ${permsHtml ? `<div class="mt-6">${permsHtml}</div>` : ""}
        </div>
        <div class="asset-footer">
          <div class="row-inline">
            <label class="toggle"><input type="checkbox" data-ext-toggle="enabled" data-eid="${esc(ext.id)}" ${ext.enabled ? "checked" : ""} /><span>启用</span></label>
            <label class="toggle"><input type="checkbox" data-ext-toggle="enabled_global" data-eid="${esc(ext.id)}" ${ext.enabled_global ? "checked" : ""} /><span>全局</span></label>
          </div>
          <div class="actions-cell">
            <button class="btn btn-secondary btn-xs" data-eact="assign" data-eid="${esc(ext.id)}">分配分组/环境</button>
            <button class="btn btn-danger-outline btn-xs" data-eact="delete" data-eid="${esc(ext.id)}">删除</button>
          </div>
        </div>
      </div>
    `;
  }).join("");
}

function renderBookmarks() {
  const grid = $("#bookmarks-grid");
  const empty = $("#bookmarks-empty");
  if (!grid || !empty) return;
  if (!state.bookmarks.length) {
    setHtmlIfChanged(grid, "");
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");

  setHtmlIfChanged(grid, state.bookmarks.map((bm) => {
    const items = bm.items || [];
    const previewHtml = items.slice(0, 6).map((it) => `
      <div class="bm-preview-row">
        <span><b>${esc(it.title)}</b>${it.folder ? ` <span class="muted">[${esc(it.folder)}]</span>` : ""}</span>
        <span class="mono muted" title="${esc(it.url)}">${esc(it.url)}</span>
      </div>
    `).join("") + (items.length > 6 ? `<div class="muted">... 共 ${items.length} 条书签</div>` : "");

    return `
      <div class="asset-card">
        <div class="asset-card-head">
          <div class="asset-icon">${icon("bookmark")}</div>
          <div class="asset-meta">
            <div class="asset-title">
              <span>${esc(bm.name)}</span>
              <span class="pill pill-accent">${items.length} 条书签</span>
            </div>
            <div class="cell-sub mono">ID: ${esc(bm.id)} · 更新 ${esc(bm.updated_at || "")}</div>
          </div>
        </div>
        <div class="bm-preview-list">${previewHtml || '<div class="muted">空书签集</div>'}</div>
        <div class="asset-footer">
          <button class="btn btn-primary btn-xs" data-bmact="apply" data-bmid="${esc(bm.id)}">下发到环境/分组</button>
          <div class="actions-cell">
            <button class="btn btn-secondary btn-xs" data-bmact="edit" data-bmid="${esc(bm.id)}">编辑</button>
            <button class="btn btn-danger-outline btn-xs" data-bmact="delete" data-bmid="${esc(bm.id)}">删除</button>
          </div>
        </div>
      </div>
    `;
  }).join(""));
}

function profileOptions(select, profiles, emptyLabel, preferred = select.value) {
  const options = profiles.map((p) => {
    const prefix = `[#${p.seq_no || "—"} ${p.running ? "运行中" : "已停止"}]`;
    const detail = p.account_user || (p.runtime?.cdp_port ? `CDP:${p.runtime.cdp_port}` : "");
    return `<option value="${esc(p.id)}"><span class="profile-prefix" style="--profile-color:${profileColor(p)}">${esc(prefix)}</span> ${esc(p.name)}${detail ? ` (${esc(detail)})` : ""}${p.running ? "" : " · 自动打开"}</option>`;
  }).join("");
  // Older WebViews keep the native text-only option labels.
  const display = CSS.supports("appearance", "base-select") ? "<button><selectedcontent></selectedcontent></button>" : "";
  setHtmlIfChanged(select, display + (options || `<option value="">${esc(emptyLabel)}</option>`));
  const next = profiles.find((p) => p.id === preferred) || profiles.find((p) => p.running) || profiles[0];
  if (select.value !== (next?.id || "")) select.value = next?.id || "";
}

function renderSync() {
  const st = state.syncStatus || {};
  const runningProfs = runningProfiles();

  const pill = $("#sync-status-pill");
  if (pill) {
    if (st.state === "running") {
      pill.textContent = "同步运行中";
      pill.className = "pill pill-green";
    } else if (st.state === "paused") {
      pill.textContent = "已暂停";
      pill.className = "pill pill-amber";
    } else {
      pill.textContent = "未启动";
      pill.className = "pill";
    }
  }

  $("#sync-stat-recv").textContent = st.events_received ?? 0;
  $("#sync-stat-disp").textContent = st.events_dispatched ?? 0;
  $("#sync-stat-drop").textContent = st.events_dropped ?? 0;
  $("#sync-stat-slaves").textContent = (st.connected_slaves || []).length;

  // Toggle buttons based on state
  const isRun = Boolean(st.running);
  const isPaused = Boolean(st.paused);
  $("#btn-sync-start").disabled = isRun;
  $("#btn-sync-stop").disabled = !isRun;
  $("#btn-sync-pause").classList.toggle("hidden", !isRun || isPaused);
  $("#btn-sync-resume").classList.toggle("hidden", !isRun || !isPaused);

  // Master select (preserve user selection)
  const masterSel = $("#sync-master-select");
  if (masterSel) {
    profileOptions(masterSel, runningProfs, "暂无运行中的窗口", isRun ? st.master_id : masterSel.value);
    masterSel.disabled = isRun;
  }

  // Slave checklist (preserve user checked slaves)
  const slavesBox = $("#sync-slaves-list");
  if (slavesBox) {
    const curMaster = masterSel?.value || "";
    const prevChecked = new Set(
      st.running
        ? (st.slave_ids || [])
        : $$("#sync-slaves-list input.sync-slave-chk:checked").map((c) => c.value)
    );
    const candidates = runningProfs.filter((p) => p.id !== curMaster);
    $("#btn-sync-select-all").disabled = $("#btn-sync-clear-all").disabled = isRun || !candidates.length;
    if (!candidates.length) {
      slavesBox.innerHTML = `<div class="muted">请先启动至少 2 个浏览器环境并选择主控窗口</div>`;
    } else {
      slavesBox.innerHTML = candidates.map((p) => `
        <label class="check-item">
          <div class="check-item-left">
            <input type="checkbox" class="sync-slave-chk" value="${esc(p.id)}" ${prevChecked.has(p.id) ? "checked" : ""} ${isRun ? "disabled" : ""} />
            <span>#${p.seq_no} <b>${esc(p.name)}</b></span>
          </div>
          <span class="pill">CDP:${p.runtime?.cdp_port || ""}</span>
        </label>
      `).join("");
    }
  }

  // Connected slaves runtime table
  const rtBox = $("#sync-slaves-runtime");
  if (rtBox) {
    const entries = Object.entries(st.slaves || {});
    if (!entries.length) {
      rtBox.innerHTML = "";
    } else {
      rtBox.innerHTML = `<div class="stack-list">${entries.map(([sid, info]) => `
        <div class="stack-item">
          <div>
            <b>${esc(sid)}</b>
            <span class="pill ${info.connected ? "pill-green" : "pill-red"}">${info.connected ? "已连接" : "断开"}</span>
            <span class="cell-sub mono">视口 ${(info.viewport || []).map((v) => Math.round(v)).join("×")}</span>
          </div>
          <div class="cell-sub mono">分发 ${info.events_dispatched || 0} / 丢弃 ${info.events_dropped || 0}</div>
        </div>
      `).join("")}</div>`;
    }
  }

  // Monitors select
  const monSel = $("#layout-monitor-select");
  const monBadge = $("#layout-monitor-count");
  if (monSel && monBadge) {
    const prevMon = monSel.value;
    if (state.monitors.length > 0) {
      monBadge.textContent = `${state.monitors.length} 台显示器`;
      monBadge.className = "pill pill-green";
      monSel.innerHTML = state.monitors.map((m) => {
        const wa = m.work_area || m.bounds || [0, 0, 1920, 1080];
        const scale = Math.round((m.scale || (m.dpi_x ? m.dpi_x / 96 : 1)) * 100);
        return `<option value="${m.index}">显示器 #${m.index}${m.is_primary ? " [主屏]" : ""} · ${wa[2]}×${wa[3]} (DPI ${scale}%)</option>`;
      }).join("");
      if (state.monitors.some((m) => String(m.index) === prevMon)) monSel.value = prevMon;
    } else {
      monBadge.textContent = "默认主屏";
      monBadge.className = "pill";
      monSel.innerHTML = `<option value="0">主显示器 (#0)</option>`;
    }
  }
}

function renderRPA() {
  const wfTbody = $("#rpa-workflows-tbody");
  const wfEmpty = $("#rpa-workflows-empty");
  $("#rpa-wf-count-pill").textContent = `${state.rpaWorkflows.length} 个流程`;
  $("#rpa-runs-count-pill").textContent = `${state.rpaRuns.length} 条记录`;

  if (!state.rpaWorkflows.length) {
    setHtmlIfChanged(wfTbody, "");
    wfEmpty.classList.remove("hidden");
  } else {
    wfEmpty.classList.add("hidden");
    setHtmlIfChanged(wfTbody, state.rpaWorkflows.map((wf) => {
      const sch = wf.schedule || {};
      let schPill = `<span class="pill">手动触发</span>`;
      if (sch.enabled) {
        const label = sch.type === "daily" ? `每日 ${sch.daily_time || "09:00"} UTC` : `每 ${sch.interval_minutes || 60} 分钟`;
        schPill = `<span class="pill pill-green">定时 ${esc(label)} (${(sch.profile_ids || []).length}环境)</span>`;
      }
      return `
        <tr>
          <td>
            <div class="cell-title">
              ${esc(wf.name)}
              ${wf.is_template ? `<span class="pill pill-accent">预置模板</span>` : ""}
              ${wf.enabled === false ? `<span class="pill">已停用</span>` : ""}
            </div>
            <div class="cell-sub">${esc(wf.description || wf.id)}</div>
          </td>
          <td><span class="pill pill-accent">${(wf.steps || []).length} 步</span></td>
          <td>${schPill}</td>
          <td class="mono cell-sub">${esc(wf.last_run_at || "从未运行")}</td>
          <td class="col-actions">
            <div class="actions-cell">
              <button class="btn btn-success btn-xs" data-rpa="run" data-wid="${esc(wf.id)}">运行</button>
              <button class="btn btn-secondary btn-xs" data-rpa="edit" data-wid="${esc(wf.id)}">编辑</button>
              <button class="btn btn-secondary btn-xs" data-rpa="schedule" data-wid="${esc(wf.id)}">定时</button>
              <button class="btn btn-ghost btn-xs" data-rpa="clone" data-wid="${esc(wf.id)}">复制</button>
              <button class="btn btn-danger-outline btn-xs" data-rpa="delete" data-wid="${esc(wf.id)}">删除</button>
            </div>
          </td>
        </tr>
      `;
    }).join(""));
  }

  const runTbody = $("#rpa-runs-tbody");
  setHtmlIfChanged(runTbody, state.rpaRuns.length
    ? state.rpaRuns.map((r) => {
        const stCls = ["succeeded", "completed"].includes(r.status) ? "pill-green"
          : r.status === "running" || r.status === "queued" ? "pill-accent"
          : r.status === "partial" || r.status === "cancelled" ? "pill-amber"
          : "pill-red";
        const canRetryFailed = !runActive(r) && (
          ["failed", "partial"].includes(r.status) ||
          Object.values(r.results || {}).some((pr) => pr.status !== "succeeded" || ["failed", "needs_review"].includes(pr.verification_status))
        );
        return `
          <tr>
            <td class="mono cell-sub">${esc(r.id)}</td>
            <td><b>${esc(r.workflow_name || r.workflow_id)}</b></td>
            <td><span class="pill">${esc(r.trigger || "manual")}</span></td>
            <td><span class="pill">${(r.profile_ids || []).length} 个</span></td>
            <td><span class="pill ${stCls}">${esc(r.status)}</span>${verificationSummary(Object.values(r.results || {}))}</td>
            <td class="mono cell-sub">${esc(r.started_at || "")}${r.finished_at ? ` → ${esc(r.finished_at)}` : ""}</td>
            <td class="col-actions">
              <div class="actions-cell">
                <button class="btn btn-secondary btn-xs" data-rparun="log" data-rid="${esc(r.id)}">查看日志</button>
                ${canRetryFailed ? `<button class="btn btn-secondary btn-xs" data-rparun="retry-failed" data-rid="${esc(r.id)}">失败换IP重跑</button>` : ""}
                ${runExportButtons(r)}
                ${r.status === "running" || r.status === "queued"
                  ? `<button class="btn btn-danger-outline btn-xs" data-rparun="cancel" data-rid="${esc(r.id)}">终止</button>`
                  : ""}
              </div>
            </td>
          </tr>
        `;
      }).join("")
    : `<tr><td colspan="7" class="muted" style="text-align:center;padding:20px">暂无执行记录</td></tr>`);
}

function renderCompatSnippets() {
  const port = Number($("#compat-bit-port")?.value || state.compatStatus?.port || 54345);
  const samplePid = state.profiles[0]?.id || "your-profile-id";
  const box = $("#code-bitbrowser");
  if (!box) return;
  if (state.compatTab === "selenium") {
    box.textContent = `import requests
from selenium import webdriver
from selenium.webdriver.chrome.options import Options

# 连接 BitBrowser Local API (:${port})
res = requests.post("http://127.0.0.1:${port}/browser/open", json={"id": "${samplePid}"}).json()
assert res["success"], res.get("msg")

opts = Options()
opts.add_experimental_option("debuggerAddress", res["data"]["http"])
driver = webdriver.Chrome(options=opts)
print(driver.title)`;
  } else if (state.compatTab === "yingdao") {
    box.textContent = `# 影刀 RPA / 任意 HTTP 客户端对接配置
接口地址:  http://127.0.0.1:${port}
打开窗口:  POST http://127.0.0.1:${port}/browser/open   Body: {"id": "${samplePid}"}
关闭窗口:  POST http://127.0.0.1:${port}/browser/close  Body: {"id": "${samplePid}"}
窗口列表:  POST http://127.0.0.1:${port}/browser/list   Body: {"page": 0, "pageSize": 50}
窗口排列:  POST http://127.0.0.1:${port}/windowbounds   Body: {"type": "box"}`;
  } else {
    box.textContent = `import requests
from playwright.sync_api import sync_playwright

# 连接 BitBrowser Local API (:${port})
res = requests.post("http://127.0.0.1:${port}/browser/open", json={"id": "${samplePid}"}).json()
assert res["success"], res.get("msg")
ws_url = res["data"]["ws"]  # /devtools/browser/...

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp(ws_url)
    page = browser.contexts[0].pages[0]
    print(page.title())`;
  }
}

function renderAI() {
  renderAiConfig();
  if (commerce.ready) renderCommerceProfiles();
  studioOptions($("#ai-pioneer-profile"), '<option value="">选择环境</option>' +
    state.allProfilesCache.map((p) => `<option value="${esc(p.id)}">#${esc(p.seq_no || "—")} · ${esc(p.name)}${p.running ? "（运行中）" : ""}</option>`).join(""));
  const mcpJson = JSON.stringify(state.sysInfo?.mcp_stdio_config || {}, null, 2);
  $("#code-mcp-json").textContent = mcpJson;

  const base = state.sysInfo?.api_base || window.location.origin;
  setText($("#api-openapi-url"), `${base.replace(/\/+$/, "")}/openapi.json`);
  setDisabled($("#btn-copy-openapi-url"), false);
  const samplePid = state.profiles[0]?.id || "your-profile-id";
  $("#code-cdp-py").textContent = `from playwright.sync_api import sync_playwright
import httpx

# 1. 启动独立指纹环境（自动分配 Clash 节点与端口）
httpx.post("${base}/profiles/${samplePid}/start", json={})

# 2. Playwright 通过 CDP 复用网关无痕接管
with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("${base}/cdp/${samplePid}")
    page = browser.contexts[0].pages[0]
    print(page.title())`;

  // BitBrowser :54345 Compatibility status
  const cs = state.compatStatus || {};
  const pill = $("#compat-bit-status-pill");
  const toggleBtn = $("#btn-compat-bit-toggle");
  const portInput = $("#compat-bit-port");
  if (pill && toggleBtn) {
    if (cs.running || cs.enabled) {
      pill.textContent = `已开启 · ${cs.url || `http://127.0.0.1:${cs.port || 54345}`}`;
      pill.className = "pill pill-green";
      toggleBtn.textContent = "关闭兼容监听";
      toggleBtn.className = "btn btn-danger-outline btn-sm";
    } else {
      pill.textContent = "未开启";
      pill.className = "pill";
      toggleBtn.textContent = "开启 :54345 兼容监听";
      toggleBtn.className = "btn btn-primary btn-sm";
    }
  }
  if (portInput && cs.port && document.activeElement !== portInput && !portInput.dataset.dirty) {
    portInput.value = cs.port;
  }
  renderCompatSnippets();

  const sel = $("#debug-profile-select");
  const prev = sel.value;
  profileOptions(sel, runningProfiles(), "暂无运行中的环境");
  if (sel.value !== prev) sel.dispatchEvent(new Event("change"));
}

// AI settings are saved independently of the system-settings form. A background
// refresh must neither replace a draft nor turn an untouched mask into a new key.
const dirtyAiFields = new Set();
function renderAiConfig() {
  const s = state.settings, status = state.aiStatus;
  const configured = s.ai_api_key_configured ?? status?.configured ?? false;
  const pill = $("#ai-key-status");
  pill.textContent = configured ? "密钥已配置" : "未配置密钥";
  pill.className = configured ? "pill pill-green" : "pill";
  const base = $("#ai-cfg-base"), model = $("#ai-cfg-model"), key = $("#ai-cfg-key"), heal = $("#ai-cfg-self-heal");
  if (!dirtyAiFields.has(base)) base.value = s.ai_api_base || status?.api_base || "";
  if (!dirtyAiFields.has(model)) model.value = s.ai_model || status?.model || "gpt-4o-mini";
  if (!dirtyAiFields.has(key)) key.value = configured ? s.ai_api_key || "••••" : "";
  if (!dirtyAiFields.has(heal)) heal.checked = s.ai_self_heal_enabled ?? status?.self_heal_enabled ?? true;
}

async function submitAiConfig(save) {
  // Legacy /settings accepts arbitrary JSON keys without protecting them.
  if (save && typeof state.settings.ai_api_key_configured !== "boolean") {
    throw new Error("本地服务尚未提供 AI 密钥保护，请先更新服务并刷新配置");
  }
  const base = $("#ai-cfg-base").value.trim(), model = $("#ai-cfg-model").value.trim();
  const key = $("#ai-cfg-key"), result = $("#ai-connection-result");
  if (!/^https?:\/\//i.test(base) || !$("#ai-cfg-base").checkValidity() || !model) {
    throw new Error("请填写有效的 API 基础地址和模型名称");
  }
  const changed = dirtyAiFields.has(key) && key.value !== state.settings.ai_api_key;
  const savedBase = state.settings.ai_api_base || state.aiStatus?.api_base;
  const configured = state.settings.ai_api_key_configured ?? state.aiStatus?.configured;
  if (configured && savedBase && new URL(savedBase).origin !== new URL(base).origin &&
      (!changed || (!save && !key.value.trim()))) {
    throw new Error("更换服务商时请重新输入密钥，或先清空并保存原密钥");
  }
  const controls = $$("#ai-provider-card input, #ai-provider-card button");
  controls.forEach((field) => { field.disabled = true; });
  result.textContent = save ? "正在保存配置…" : "正在测试连接…";
  try {
    if (!save) {
      const body = { api_base: base, model };
      if (changed) body.api_key = key.value.trim();
      const test = await workbenchApi("/ai/test-connection", { method: "POST", body });
      if (!test.ok) throw new Error();
      result.textContent = `连接成功 · ${test.model || model} · ${test.latency_ms} ms`;
      return;
    }
    const body = { ai_api_base: base, ai_model: model, ai_self_heal_enabled: $("#ai-cfg-self-heal").checked };
    if (changed) body.ai_api_key = key.value.trim();
    const res = await api("/settings", { method: "PATCH", body });
    if (res.ok === false || !res.settings?.ai_model) throw new Error();
    state.settings = { ...state.settings, ...res.settings };
    dirtyAiFields.clear();
    renderAiConfig();
    result.textContent = "AI 配置已保存";
  } catch (err) {
    // Provider errors can echo credentials. Never put them in a toast or DOM.
    result.textContent = err.routeMissing ? err.message : save ? "保存失败，请检查本地服务与配置。" : "连接失败，请检查地址、模型和密钥。";
  } finally {
    controls.forEach((field) => { field.disabled = false; });
  }
}

const dirtySettings = new Set();

function memoryGuardDegraded(s = state.settings) {
  return !!s && (s.high_density_mode === false || s.auto_memory_trim === false ||
    Number(s.min_free_commit_mb ?? 3800) < 2500);
}

function renderMemoryGuard() {
  const degraded = memoryGuardDegraded();
  $("#memory-guard-alert").classList?.toggle("hidden", !degraded);
  if (!degraded) return;
  const s = state.settings;
  const issues = [];
  if (s.high_density_mode === false) issues.push("多窗口节省内存已关闭");
  if (s.auto_memory_trim === false) issues.push("后台自动回收已关闭");
  if (Number(s.min_free_commit_mb ?? 3800) < 2500) issues.push(`虚拟内存预留仅 ${s.min_free_commit_mb} MB`);
  setText($("#memory-guard-reason"), `${issues.join("，")}。同时运行多个窗口可能耗尽虚拟内存，导致黑屏。恢复后将开启两项保护并预留 3800 MB。`);
}

async function restoreMemoryGuard() {
  const body = { high_density_mode: true, auto_memory_trim: true, min_free_commit_mb: 3800 };
  const res = await api("/settings", { method: "PATCH", body });
  if (Object.entries(body).some(([key, value]) => res.settings?.[key] !== value)) {
    throw new Error("防黑屏内存保护未恢复，请刷新系统状态后重试");
  }
  state.settings = { ...state.settings, ...res.settings };
  dirtySettings.clear();
  renderSettings();
  toast("已恢复防黑屏内存保护策略");
}

function renderSettings() {
  const s = state.settings || {};
  renderMemoryGuard();
  const maxEl = $("#set-max-concurrent");
  if (maxEl && !dirtySettings.has(maxEl) && document.activeElement !== maxEl) maxEl.value = s.max_concurrent_launches ?? 6;
  const stagger = $("#set-same-ip-stagger");
  if (stagger && !dirtySettings.has(stagger) && document.activeElement !== stagger) stagger.value = s.same_ip_stagger_ms ?? 2500;
  const proxyEl = $("#set-download-proxy");
  if (proxyEl && !dirtySettings.has(proxyEl) && document.activeElement !== proxyEl) proxyEl.value = s.download_proxy || "";
  const dialerEl = $("#set-proxy-chain-dialer");
  if (dialerEl && !dirtySettings.has(dialerEl) && document.activeElement !== dialerEl) dialerEl.value = s.proxy_chain_dialer || "auto";
  const bitPortEl = $("#set-bit-port");
  if (bitPortEl && !dirtySettings.has(bitPortEl) && document.activeElement !== bitPortEl) bitPortEl.value = s.bitbrowser_compat_port ?? 54345;
  const accEl = $("#set-auto-clear-cache");
  if (accEl && !dirtySettings.has(accEl)) accEl.checked = Boolean(s.auto_clear_cache_on_stop);
  const autoFpEl = $("#set-default-auto-rotate-fp");
  if (autoFpEl && !dirtySettings.has(autoFpEl)) autoFpEl.checked = Boolean(s.default_auto_rotate_fingerprint);
  const silentEl = $("#set-ai-default-silent");
  if (!dirtySettings.has(silentEl)) silentEl.checked = s.ai_default_silent ?? true;
  const icons = $("#set-separate-taskbar-icons");
  if (!dirtySettings.has(icons)) icons.checked = s.separate_taskbar_icons ?? true;
  const workbench = $("#set-open-workbench-tab");
  if (!dirtySettings.has(workbench)) workbench.checked = s.open_workbench_tab ?? true;
  const densityEl = $("#set-high-density-mode");
  if (!dirtySettings.has(densityEl)) densityEl.checked = s.high_density_mode ?? true;
  const trimEl = $("#set-auto-memory-trim");
  if (!dirtySettings.has(trimEl)) trimEl.checked = s.auto_memory_trim ?? true;
  const commitEl = $("#set-min-free-commit");
  if (!dirtySettings.has(commitEl) && document.activeElement !== commitEl) commitEl.value = s.min_free_commit_mb ?? 3800;
  const wakeEl = $("#set-screencast-wake");
  if (!dirtySettings.has(wakeEl)) wakeEl.checked = s.screencast_wake_enabled ?? true;
  const dwmEl = $("#set-dwm-guard-mb");
  if (!dirtySettings.has(dwmEl) && document.activeElement !== dwmEl) dwmEl.value = s.dwm_guard_mb ?? 900;
  const autoHibEl = $("#set-auto-hibernate");
  if (autoHibEl && !dirtySettings.has(autoHibEl)) autoHibEl.checked = Boolean(s.auto_hibernate_enabled);
  const maxResEl = $("#set-max-resident-windows");
  if (maxResEl && !dirtySettings.has(maxResEl) && document.activeElement !== maxResEl) maxResEl.value = s.max_resident_windows ?? 12;
  const idleHibEl = $("#set-idle-hibernate-min");
  if (idleHibEl && !dirtySettings.has(idleHibEl) && document.activeElement !== idleHibEl) idleHibEl.value = s.idle_hibernate_minutes ?? 30;
  const bitEnEl = $("#set-bit-enabled");
  if (bitEnEl && !dirtySettings.has(bitEnEl)) bitEnEl.checked = Boolean(s.bitbrowser_compat_port_enabled);

  // Kernels dropdown & list
  const kernels = state.kernels.length ? state.kernels : [
    {
      id: "chrome-159",
      name: "Chromium 159 (AliasMode)",
      version: "159.0.8154.34",
      installed: Boolean(state.sysInfo?.engine_ready),
      binary_path: null,
      is_default: true,
      source: "builtin",
    },
  ];
  const defSel = $("#set-default-kernel");
  if (defSel && !dirtySettings.has(defSel)) {
    defSel.innerHTML = kernels.map((k) => `<option value="${esc(k.id)}">${esc(k.name)} (${esc(k.id)})</option>`).join("");
    defSel.value = s.default_kernel_id || state.defaultKernelId || "chrome-159";
  }

  const listEl = $("#kernels-list");
  if (listEl) {
    listEl.innerHTML = kernels.map((k) => `
      <div class="stack-item">
        <div style="min-width:0">
          <div class="cell-title">
            <span>${esc(k.name)}</span>
            <span class="pill">${esc(k.id)}</span>
            ${k.is_default ? `<span class="pill pill-accent">默认</span>` : ""}
            <span class="pill ${k.installed ? "pill-green" : "pill-red"}">${k.installed ? "已安装" : "未安装"}</span>
          </div>
          <div class="cell-sub mono">${esc(k.version ? `v${k.version}` : "")}${k.binary_path ? ` · ${esc(k.binary_path)}` : ""}</div>
        </div>
        <div class="actions-cell">
          ${!k.is_default ? `<button class="btn btn-secondary btn-xs" data-kact="default" data-kid="${esc(k.id)}">设为默认</button>` : ""}
          ${k.source === "builtin" ? `<button class="btn btn-primary btn-xs" data-kact="install" data-kid="${esc(k.id)}">${k.installed ? "重装" : "下载"}</button>` : ""}
          ${k.source !== "builtin" ? `<button class="btn btn-danger-outline btn-xs" data-kact="delete" data-kid="${esc(k.id)}">删除</button>` : ""}
        </div>
      </div>
    `).join("");
  }
}

function renderAuditLogs() {
  const pill = $("#audit-total-pill");
  if (pill) pill.textContent = `${state.auditTotal} 条`;
  const totalPages = Math.max(1, Math.ceil((state.auditTotal || 0) / state.auditPageSize));
  const info = $("#audit-page-info");
  if (info) info.textContent = `共 ${state.auditTotal} 条 · 第 ${state.auditPage + 1} / ${totalPages} 页`;
  const prevBtn = $("#btn-audit-prev");
  const nextBtn = $("#btn-audit-next");
  if (prevBtn) prevBtn.disabled = state.auditPage <= 0;
  if (nextBtn) nextBtn.disabled = state.auditPage + 1 >= totalPages;

  const tbody = $("#audit-tbody");
  if (!tbody) return;
  if (tbody._page !== state.auditPage) {
    tbody.closest(".table-wrap").scrollTop = 0;
    tbody._page = state.auditPage;
  }
  setHtmlIfChanged(tbody, state.auditLogs.length
    ? state.auditLogs.map((e) => `
      <tr>
        <td class="mono cell-sub">${esc(e.created_at || "")}</td>
        <td><span class="pill pill-accent mono">${esc(e.action || "")}</span></td>
        <td class="mono cell-sub">${esc(e.target_type || "")}:${esc(e.target_id || "-")}</td>
        <td><span class="pill">${esc(e.actor || "local")}</span></td>
        <td class="mono cell-sub">${esc(typeof e.detail === "string" ? e.detail : JSON.stringify(e.detail || {}))}</td>
      </tr>
    `).join("")
    : `<tr><td colspan="5" class="muted" style="text-align:center;padding:20px">暂无操作审计日志</td></tr>`);
}

function renderRecycle() {
  const tbody = $("#recycle-tbody");
  const empty = $("#recycle-empty");
  if (!state.recycle.length) {
    setHtmlIfChanged(tbody, "");
    empty.classList.remove("hidden");
    return;
  }
  empty.classList.add("hidden");
  setHtmlIfChanged(tbody, state.recycle.map((p) => `
    <tr>
      <td class="col-seq">${esc(p.seq_no || "—")}</td>
      <td><b>${esc(p.name)}</b> <div class="cell-sub mono">${esc(p.id)}</div></td>
      <td><span class="pill">${esc(p.group_name || "未分组")}</span></td>
      <td class="mono cell-sub">${esc(p.deleted_at || "")}</td>
      <td class="muted">${esc(remarkParts(p.notes, false).text || "-")}</td>
      <td class="col-actions">
        <div class="actions-cell">
          <button class="btn btn-success btn-xs" data-ract="restore" data-id="${esc(p.id)}">还原</button>
          <button class="btn btn-danger-outline btn-xs" data-ract="purge" data-id="${esc(p.id)}">彻底删除</button>
        </div>
      </td>
    </tr>
  `).join(""));
}

// ---------------------------------------------------------------------------
// Profile Editor (Full C++ Fingerprint Switches + Live --fingerprint-explain)
// ---------------------------------------------------------------------------
function fillClashNodes(selected = "") {
  const sub = $("#pf-clash-sub").value;
  const select = $("#pf-clash-node");
  select.innerHTML = '<option value="">-- 不指定（使用正则筛选） --</option>';
  for (const node of state.clashNodes) {
    if (!sub || node.sub_id === sub) {
      select.add(new Option(`${node.name} [${node.type} · ${node.sub_id || "-"}]`, node.name));
    }
  }
  selectExisting(select, selected);
}

function selectExisting(select, value) {
  // Keep offline/unlisted choices when editing an unrelated field.
  if (value && !Array.from(select.options).some((o) => o.value === String(value))) {
    select.add(new Option(`${value}（当前列表外）`, value));
  }
  select.value = value ?? "";
}

function draftSeed() {
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  return "fp-" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function populateSelectsInEditor(profile = null) {
  $("#pf-group").innerHTML = state.groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("");
  $("#pf-proxy-id").innerHTML = `<option value="">-- 选择代理池中的代理 --</option>` +
    state.proxies.map((px) => `<option value="${esc(px.id)}">${esc(px.name)} (${esc(px.proxy_type)}://${esc(px.host)}:${esc(px.port)})</option>`).join("");
  $("#pf-clash-sub").innerHTML = '<option value="">所有订阅</option>' +
    (state.clashStatus?.subscriptions || []).map((s) =>
      `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join("");

  const kernels = state.kernels.length ? state.kernels : [
    { id: "chrome-159", name: "Chromium 159 (AliasMode)" },
  ];
  $("#pf-kernel-id").innerHTML = `<option value="">跟随系统默认 (${esc(state.defaultKernelId || "chrome-159")})</option>` +
    kernels.map((k) => `<option value="${esc(k.id)}">${esc(k.name)} [${esc(k.id)}]</option>`).join("");

  const p = profile || {};
  $("#pf-id").value = p.id || "";
  $("#modal-profile-title").textContent = p.id ? `编辑环境 #${p.seq_no} · ${p.name}` : "新建环境";
  $("#pf-name").value = p.name || "";
  $("#pf-group").value = p.group_id || (state.activeGroup !== "all" ? state.activeGroup : "default");
  $("#pf-site-url").value = p.site_url || "";
  $("#pf-tags").value = (p.tags || []).join(", ");
  $("#pf-acct-user").value = p.account_user || "";
  $("#pf-acct-pass").value = p.account_pass || "";
  $("#pf-totp").value = p.totp_secret || "";
  const hasEmail = Boolean(p.has_email_api || p.email_api_url);
  $("#pf-email-api-url").value = "";
  $("#pf-email-api-url").placeholder = hasEmail ? "已配置，留空保留原地址" : "仅用于本环境已授权的邮箱";
  $("#pf-email-clear").checked = false;
  $("#pf-email-clear-wrap").classList.toggle("hidden", !hasEmail);
  $("#pf-startup-urls").value = (p.startup_urls || []).join("\n");
  const notes = remarkParts(p.notes, false);
  $("#pf-notes").value = notes.text;
  $("#pf-notes")._merge = notes.merge;

  let pmode = "direct";
  if (p.clash_node || p.clash_filter) pmode = "clash";
  else if (p.dynamic_proxy_url) pmode = "dynamic";
  else if (p.proxy_id) pmode = "pool";
  else if (p.proxy) pmode = "custom";
  $$('input[name="pmode"]').forEach((r) => (r.checked = r.value === pmode));
  syncProxyModeBoxes(pmode);

  $("#pf-proxy").value = p.proxy || "";
  selectExisting($("#pf-proxy-id"), p.proxy_id);
  selectExisting($("#pf-clash-sub"), p.clash_sub);
  fillClashNodes(p.clash_node);
  $("#pf-clash-filter").value = p.clash_node ? "" : (p.clash_filter || "");
  $("#pf-dynamic-proxy-url").value = p.dynamic_proxy_url || "";
  $("#pf-geoip").checked = p.id ? Boolean(p.geoip) : true;
  $("#inline-proxy-result").innerHTML = "";
  $("#dynamic-proxy-result").innerHTML = "";

  // Full C++ fingerprint switches
  selectExisting($("#pf-kernel-id"), p.kernel_id);
  $("#pf-platform").value = p.platform || "windows";
  $("#pf-seed").value = p.seed || draftSeed();
  $("#pf-anchor").value = p.anchor || "";
  $("#pf-locale").value = p.locale || "";
  $("#pf-timezone").value = p.timezone || "";
  selectExisting($("#pf-cpu"), p.hardware_concurrency);
  selectExisting($("#pf-ram"), p.device_memory);
  $("#pf-screen-width").value = p.screen_width ? String(p.screen_width) : "";
  $("#pf-screen-height").value = p.screen_height ? String(p.screen_height) : "";
  $("#pf-window-size").value = p.window_size || "";
  $("#pf-gpu-vendor").value = p.gpu_vendor || "";
  $("#pf-gpu-renderer").value = p.gpu_renderer || "";
  $("#pf-webrtc-ip").value = p.webrtc_ip || "";
  $("#pf-webrtc-udp").value = p.webrtc_udp || "";
  $("#pf-geolocation").value = p.geolocation || "";
  $("#pf-noise").checked = p.noise !== false;
  $("#pf-gpu-host").checked = Boolean(p.gpu_host);
  $("#pf-humanize").checked = p.humanize !== false;
  $("#pf-headless").checked = Boolean(p.headless);
  $("#pf-auto-rotate-fp").checked = Boolean(p.auto_rotate_fingerprint);
  $("#pf-auto-clear-cache").checked = Boolean(p.auto_clear_cache);

  // Extensions checklist & extra paths & extra_args
  const profExtSet = new Set(p.extensions || []);
  const extPathsKnown = new Set(state.extensions.map((e) => e.path));
  const extChecklist = $("#pf-extensions-checklist");
  if (state.extensions.length) {
    extChecklist.innerHTML = state.extensions.map((ext) => {
      const checked = profExtSet.has(ext.path) || (p.id && (ext.profile_ids || []).includes(p.id));
      return `
        <label class="check-item">
          <div class="check-item-left">
            <input type="checkbox" class="pf-ext-chk" value="${esc(ext.path)}" ${checked ? "checked" : ""} />
            <span><b>${esc(ext.name)}</b> <span class="muted">v${esc(ext.version)}</span></span>
          </div>
          ${ext.enabled_global ? `<span class="pill pill-green">全局已启</span>` : `<span class="pill">按需</span>`}
        </label>
      `;
    }).join("");
  } else {
    extChecklist.innerHTML = `<div class="muted">应用中心暂无插件，可先在左侧「应用中心」导入 .crx / .zip</div>`;
  }
  const extraExtPaths = (p.extensions || []).filter((ep) => !extPathsKnown.has(ep));
  $("#pf-extra-ext-paths").value = extraExtPaths.join("\n");
  $("#pf-extra-args").value = (p.extra_args || []).join("\n");

  switchEditorTab("general");
  $("#fp-overview-list").textContent = "正在加载指纹概览…";
  openModal("modal-profile");
  scheduleFpPreview();
}

function switchEditorTab(name) {
  $$("#editor-tabs .sub-tab").forEach((b) => b.classList.toggle("active", b.dataset.etab === name));
  $$(".etab-pane").forEach((p) => p.classList.toggle("active", p.id === `etab-${name}`));
  $(".etab-pane.active").scrollTop = 0;
}

function syncProxyModeBoxes(mode) {
  $("#pbox-custom").classList.toggle("hidden", mode !== "custom");
  $("#pbox-pool").classList.toggle("hidden", mode !== "pool");
  $("#pbox-clash").classList.toggle("hidden", mode !== "clash");
  $("#pbox-dynamic").classList.toggle("hidden", mode !== "dynamic");
}

function scheduleFpPreview() {
  clearTimeout(state.fpTimer);
  state.fpTimer = setTimeout(() => {
    if (!$("#modal-profile").classList.contains("hidden")) {
      fetchFpPreview();
    }
  }, 260);
}

async function fetchFpPreview() {
  if ($("#modal-profile").classList.contains("hidden")) return;
  if (state.fpAbort) {
    try { state.fpAbort.abort(); } catch (_e) { /* ignore */ }
  }
  const ctrl = new AbortController();
  state.fpAbort = ctrl;
  const box = $("#fp-overview-list");
  box.innerHTML = `<div class="muted">正在加载指纹概览…</div>`;
  try {
    const payload = {
      platform: $("#pf-platform").value,
      seed: $("#pf-seed").value.trim() || undefined,
      anchor: $("#pf-anchor").value.trim() || undefined,
      locale: $("#pf-locale").value.trim() || undefined,
      timezone: $("#pf-timezone").value.trim() || undefined,
      hardware_concurrency: $("#pf-cpu").value ? Number($("#pf-cpu").value) : undefined,
      device_memory: $("#pf-ram").value ? Number($("#pf-ram").value) : undefined,
      screen_width: $("#pf-screen-width").value ? Number($("#pf-screen-width").value) : undefined,
      screen_height: $("#pf-screen-height").value ? Number($("#pf-screen-height").value) : undefined,
      gpu_vendor: $("#pf-gpu-vendor").value.trim() || undefined,
      gpu_renderer: $("#pf-gpu-renderer").value.trim() || undefined,
      gpu_host: $("#pf-gpu-host").checked,
      webrtc_ip: $("#pf-webrtc-ip").value.trim() || undefined,
      webrtc_udp: $("#pf-webrtc-udp").value || undefined,
      geolocation: $("#pf-geolocation").value.trim() || undefined,
      noise: $("#pf-noise").checked,
    };
    const rep = await api("/profiles/preview-fingerprint", { method: "POST", body: payload, signal: ctrl.signal });
    if (ctrl.signal.aborted) return;
    const s = rep.surfaces || {};
    const rows = [
      ["Chromium", rep.header?.chromium || "159"],
      ["内核配置", $("#pf-kernel-id").value || state.defaultKernelId || "chrome-159"],
      ["操作系统", `${rep.platform} / ${s.os_release?.value || "-"}`],
      ["Seed 种子", rep.seed],
      ["GPU 型号", s.gpu_identity?.value || "-"],
      ["WebGPU", s.webgpu?.value || "-"],
      ["CPU 核数", s.cpu?.value || "-"],
      ["内存规格", s.memory?.value || "-"],
      ["屏幕面板", s.panel?.value || "-"],
      ["音频后端", s.audio?.value || "-"],
      ["语音引擎", s.voices?.value || "-"],
      ["界面语言", !payload.locale && $("#pf-geoip").checked ? "启动时跟随 GeoIP" : s["locale.application"]?.value || "默认"],
      ["系统时区", !payload.timezone && $("#pf-geoip").checked ? "启动时跟随 GeoIP" : s["locale.timezone"]?.value || "默认"],
      ["网络/电池", `${s.network?.value || "-"} · ${s.battery?.value || "-"}`],
    ];
    if (payload.geolocation) rows.push(["地理定位", payload.geolocation]);
    if (payload.webrtc_ip) rows.push(["WebRTC IP", payload.webrtc_ip]);
    box.innerHTML = rows.map(([k, v]) => `
      <div class="fp-kv"><span class="fp-k">${esc(k)}</span><span class="fp-v">${esc(v)}</span></div>
    `).join("");
  } catch (err) {
    if (err && err.name === "AbortError") return;
    box.innerHTML = `<div class="pill pill-red">预览失败: ${esc(err.message)}</div>`;
  }
}

async function saveProfile() {
  const id = $("#pf-id").value.trim();
  const mode = document.querySelector('input[name="pmode"]:checked')?.value || "direct";

  const selections = {
    custom: $("#pf-proxy").value.trim(),
    pool: $("#pf-proxy-id").value,
    clash: $("#pf-clash-node").value || $("#pf-clash-filter").value.trim(),
    dynamic: $("#pf-dynamic-proxy-url").value.trim(),
  };
  if (mode !== "direct" && !selections[mode]) {
    switchEditorTab("proxy");
    return toast("请补全所选代理配置，或明确选择直连", "err");
  }
  for (const input of [$("#pf-screen-width"), $("#pf-screen-height")]) {
    if (!input.checkValidity()) {
      switchEditorTab("fp");
      input.reportValidity();
      return;
    }
  }

  const emailApi = $("#pf-email-api-url").value.trim();
  const clearEmail = $("#pf-email-clear").checked;
  if (emailApi && (clearEmail || !/^https?:\/\//i.test(emailApi) || !$("#pf-email-api-url").checkValidity())) {
    switchEditorTab("general");
    return toast(clearEmail ? "请勿同时填写和移除邮箱 API 地址" : "请填写有效的邮箱 API 地址", "err");
  }
  const checkedExts = $$("#pf-extensions-checklist input.pf-ext-chk:checked").map((c) => c.value);
  const manualExts = $("#pf-extra-ext-paths").value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
  const extensions = [...new Set([...checkedExts, ...manualExts])];
  const extra_args = $("#pf-extra-args").value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);

  const body = {
    name: $("#pf-name").value.trim() || undefined,
    group_id: $("#pf-group").value || "default",
    site_url: $("#pf-site-url").value.trim(),
    tags: $("#pf-tags").value.split(/[,，]/).map((x) => x.trim()).filter(Boolean),
    account_user: $("#pf-acct-user").value.trim(),
    account_pass: $("#pf-acct-pass").value,
    totp_secret: $("#pf-totp").value.trim(),
    email_api_url: clearEmail ? "" : emailApi || undefined,
    startup_urls: $("#pf-startup-urls").value.split(/\r?\n/).map((x) => x.trim()).filter(Boolean),
    notes: $("#pf-notes")._merge($("#pf-notes").value),
    proxy: mode === "custom" ? ($("#pf-proxy").value.trim() || null) : null,
    proxy_id: mode === "pool" ? ($("#pf-proxy-id").value || null) : null,
    clash_node: mode === "clash" ? ($("#pf-clash-node").value || null) : null,
    clash_filter: mode === "clash" && !$("#pf-clash-node").value ? ($("#pf-clash-filter").value.trim() || null) : null,
    clash_sub: mode === "clash" ? ($("#pf-clash-sub").value || null) : null,
    dynamic_proxy_url: mode === "dynamic" ? ($("#pf-dynamic-proxy-url").value.trim() || null) : null,
    geoip: $("#pf-geoip").checked,
    kernel_id: $("#pf-kernel-id").value || null,
    platform: $("#pf-platform").value,
    seed: $("#pf-seed").value.trim() || undefined,
    anchor: $("#pf-anchor").value.trim() || null,
    locale: $("#pf-locale").value.trim() || null,
    timezone: $("#pf-timezone").value.trim() || null,
    hardware_concurrency: $("#pf-cpu").value ? Number($("#pf-cpu").value) : null,
    device_memory: $("#pf-ram").value ? Number($("#pf-ram").value) : null,
    screen_width: $("#pf-screen-width").value ? Number($("#pf-screen-width").value) : null,
    screen_height: $("#pf-screen-height").value ? Number($("#pf-screen-height").value) : null,
    window_size: $("#pf-window-size").value.trim() || null,
    gpu_vendor: $("#pf-gpu-vendor").value.trim() || null,
    gpu_renderer: $("#pf-gpu-renderer").value.trim() || null,
    gpu_host: $("#pf-gpu-host").checked,
    webrtc_ip: $("#pf-webrtc-ip").value.trim() || null,
    webrtc_udp: $("#pf-webrtc-udp").value || null,
    geolocation: $("#pf-geolocation").value.trim() || null,
    noise: $("#pf-noise").checked,
    humanize: $("#pf-humanize").checked,
    headless: $("#pf-headless").checked,
    auto_rotate_fingerprint: Boolean($("#pf-auto-rotate-fp")?.checked),
    auto_clear_cache: $("#pf-auto-clear-cache").checked,
    extensions,
    extra_args,
  };
  try {
    if (id) {
      await api(`/profiles/${encodeURIComponent(id)}`, { method: "PATCH", body });
      toast("环境配置已保存");
    } else {
      await api("/profiles", { method: "POST", body });
      toast("新环境创建成功");
    }
    closeModal("modal-profile");
    await refreshAll();
  } catch (err) {
    toast(`保存失败: ${err.message}`, "err");
  }
}

// ---------------------------------------------------------------------------
// RPA Visual Step Builder Helpers
// ---------------------------------------------------------------------------
const assertionKinds = {
  url_contains: { label: "网址包含", field: "expected" },
  text_contains: { label: "页面文本包含", field: "expected" },
  selector_exists: { label: "元素存在", field: "selector" },
  selector_not_exists: { label: "元素不存在", field: "selector" },
  extracted_nonempty: { label: "提取值非空", field: "key" },
};

function defaultStepForType(type) {
  switch (type) {
    case "goto": return { type: "goto", url: "", wait_until: "domcontentloaded" };
    case "wait": return { type: "wait", ms: 1000 };
    case "click": return { type: "click", selector: "button" };
    case "type": return { type: "type", selector: "input", text: "", clear_first: true, press_enter: false };
    case "press_key": return { type: "press_key", key: "Enter" };
    case "scroll": return { type: "scroll", delta_y: 450, delta_x: 0 };
    case "eval_js": return { type: "eval_js", expression: "() => document.title", save_as: "result" };
    case "extract": return { type: "extract", selector: "h1", attribute: "innerText", save_as: "headline" };
    case "assert": return { type: "assert", kind: "text_contains", expected: "" };
    case "screenshot": return { type: "screenshot", filename: "rpa_{{profile.id}}.png", full_page: false };
    case "totp_type": return { type: "totp_type", selector: "input[name='otp']" };
    case "if_selector": return { type: "if_selector", selector: ".cookie-accept", exists: true, then: [{ type: "click", selector: ".cookie-accept" }], else: [] };
    case "loop": return { type: "loop", count: 3, steps: [{ type: "scroll", delta_y: 350 }, { type: "wait", ms: 800 }] };
    case "clear_cookies": return { type: "clear_cookies" };
    default: return { type };
  }
}

function renderRpaStepBuilder() {
  const wrap = $("#rpa-steps-builder");
  if (!wrap) return;
  const steps = state.rpaEditorSteps || [];
  if (!steps.length) {
    wrap.innerHTML = `<div class="muted" style="padding:16px;text-align:center">暂无步骤，请从上方下拉菜单添加步骤或切换到 JSON 源码编辑</div>`;
    return;
  }
  wrap.innerHTML = steps.map((st, idx) => {
    let fieldsHtml = "";
    const t = st.type;
    if (t === "goto") {
      fieldsHtml = `
        <label class="field"><span>URL</span><input class="input input-xs" data-sidx="${idx}" data-skey="url" value="${esc(st.url || "")}" /></label>
        <label class="field"><span>wait_until</span><input class="input input-xs" data-sidx="${idx}" data-skey="wait_until" value="${esc(st.wait_until || "domcontentloaded")}" /></label>`;
    } else if (t === "wait") {
      fieldsHtml = `
        <label class="field"><span>固定毫秒 (ms)</span><input type="number" class="input input-xs" data-sidx="${idx}" data-skey="ms" data-stype="num" value="${esc(st.ms ?? "")}" placeholder="如 1000" /></label>
        <label class="field"><span>随机最小 (min_ms)</span><input type="number" class="input input-xs" data-sidx="${idx}" data-skey="min_ms" data-stype="num" value="${esc(st.min_ms ?? "")}" /></label>
        <label class="field"><span>随机最大 (max_ms)</span><input type="number" class="input input-xs" data-sidx="${idx}" data-skey="max_ms" data-stype="num" value="${esc(st.max_ms ?? "")}" /></label>`;
    } else if (t === "click") {
      fieldsHtml = `<label class="field"><span>CSS Selector</span><input class="input input-xs mono" data-sidx="${idx}" data-skey="selector" value="${esc(st.selector || "")}" /></label>`;
    } else if (t === "type") {
      fieldsHtml = `
        <label class="field"><span>CSS Selector</span><input class="input input-xs mono" data-sidx="${idx}" data-skey="selector" value="${esc(st.selector || "")}" /></label>
        <label class="field"><span>输入文本</span><input class="input input-xs" data-sidx="${idx}" data-skey="text" value="${esc(st.text || "")}" /></label>`;
    } else if (t === "press_key") {
      fieldsHtml = `<label class="field"><span>按键名 (Enter / Tab / Escape)</span><input class="input input-xs" data-sidx="${idx}" data-skey="key" value="${esc(st.key || "")}" /></label>`;
    } else if (t === "scroll") {
      fieldsHtml = `
        <label class="field"><span>垂直滚动 delta_y</span><input type="number" class="input input-xs" data-sidx="${idx}" data-skey="delta_y" data-stype="num" value="${esc(st.delta_y ?? 450)}" /></label>
        <label class="field"><span>水平滚动 delta_x</span><input type="number" class="input input-xs" data-sidx="${idx}" data-skey="delta_x" data-stype="num" value="${esc(st.delta_x ?? 0)}" /></label>`;
    } else if (t === "eval_js") {
      fieldsHtml = `
        <label class="field"><span>JS 表达式</span><input class="input input-xs mono" data-sidx="${idx}" data-skey="expression" value="${esc(st.expression || "")}" /></label>
        <label class="field"><span>保存变量名 (save_as)</span><input class="input input-xs" data-sidx="${idx}" data-skey="save_as" value="${esc(st.save_as || "")}" /></label>`;
    } else if (t === "extract") {
      fieldsHtml = `
        <label class="field"><span>CSS Selector</span><input class="input input-xs mono" data-sidx="${idx}" data-skey="selector" value="${esc(st.selector || "")}" /></label>
        <label class="field"><span>属性 (innerText/href/value)</span><input class="input input-xs" data-sidx="${idx}" data-skey="attribute" value="${esc(st.attribute || "innerText")}" /></label>
        <label class="field"><span>保存变量名</span><input class="input input-xs" data-sidx="${idx}" data-skey="save_as" value="${esc(st.save_as || "extracted")}" /></label>`;
    } else if (t === "fetch_email_code") {
      fieldsHtml = `<div class="cell-sub">邮箱验证 · ${studioStepPreview(st)}。请在相应环境中由操作员确认。</div>`;
    } else if (t === "assert") {
      const field = assertionKinds[st.kind]?.field || "expected";
      const label = { expected: "预期内容", selector: "CSS 选择器", key: "提取变量名" }[field];
      const options = Object.entries(assertionKinds).map(([kind, info]) =>
        `<option value="${kind}" ${st.kind === kind ? "selected" : ""}>${info.label}</option>`).join("");
      fieldsHtml = `
        <label class="field"><span>断言条件</span><select class="select input-xs" data-sidx="${idx}" data-skey="kind">${options}</select></label>
        <label class="field"><span>${label}</span><input class="input input-xs" data-sidx="${idx}" data-skey="${field}" value="${esc(st[field])}" /></label>`;
    } else if (t === "screenshot") {
      fieldsHtml = `<label class="field"><span>文件名</span><input class="input input-xs mono" data-sidx="${idx}" data-skey="filename" value="${esc(st.filename || "")}" /></label>`;
    } else if (t === "totp_type") {
      fieldsHtml = `<label class="field"><span>验证码输入框 Selector</span><input class="input input-xs mono" data-sidx="${idx}" data-skey="selector" value="${esc(st.selector || "")}" /></label>`;
    } else if (t === "if_selector" || t === "loop") {
      fieldsHtml = `<div class="cell-sub mono">嵌套块结构（请在「JSON 源码与变量」页签精细编辑子步骤）：${esc(JSON.stringify(st).slice(0, 140))}</div>`;
    } else {
      fieldsHtml = `<div class="cell-sub">无额外必填参数</div>`;
    }

    return `
      <div class="step-card">
        <div class="step-card-head">
          <div><span class="pill pill-accent">#${idx + 1}</span> <b class="mono">${esc(t)}</b></div>
          <div class="actions-cell">
            <button type="button" class="btn btn-ghost btn-xs" data-smove="up" data-sidx="${idx}" ${idx === 0 ? "disabled" : ""} aria-label="上移">${icon("up")}</button>
            <button type="button" class="btn btn-ghost btn-xs" data-smove="down" data-sidx="${idx}" ${idx === steps.length - 1 ? "disabled" : ""} aria-label="下移">${icon("down")}</button>
            <button type="button" class="btn btn-danger-outline btn-xs" data-smove="del" data-sidx="${idx}">删</button>
          </div>
        </div>
        <div class="step-fields">${fieldsHtml}</div>
      </div>
    `;
  }).join("");
}

function syncRpaStepsToJson() {
  $("#rpa-steps-json").value = JSON.stringify(state.rpaEditorSteps, null, 2);
}

function syncRpaJsonToSteps() {
  try {
    const parsed = JSON.parse($("#rpa-steps-json").value || "[]");
    if (!Array.isArray(parsed) || parsed.some((s) => !s || typeof s.type !== "string")) {
      throw new Error("步骤必须为包含 type 的对象数组");
    }
    state.rpaEditorSteps = parsed;
    renderRpaStepBuilder();
    return true;
  } catch (err) {
    toast(`步骤 JSON 语法错误: ${err.message}`, "err");
    return false;
  }
}

function switchRpaTab(tab) {
  if ($("#rtab-json").classList.contains("active")) {
    if (tab !== "json" && !syncRpaJsonToSteps()) return;
  } else if (tab === "json") syncRpaStepsToJson();
  $$("#rpa-editor-tabs .sub-tab").forEach((b) => b.classList.toggle("active", b.dataset.rtab === tab));
  $$(".rtab-pane").forEach((p) => p.classList.toggle("active", p.id === `rtab-${tab}`));
}

function openRpaEditor(wf = null, initialTab = "visual") {
  const w = wf || {
    id: "",
    name: "",
    description: "",
    steps: [defaultStepForType("goto"), defaultStepForType("wait"), defaultStepForType("screenshot")],
    variables: {},
    schedule: { enabled: false, type: "interval", interval_minutes: 60, daily_time: "09:00", profile_ids: [], concurrency: 2 },
    enabled: true,
  };
  $("#rpa-id").value = w.id || "";
  $("#modal-rpa-title").textContent = w.id ? `编辑 RPA 工作流 · ${w.name}` : "新建 RPA 工作流";
  $("#rpa-name").value = w.name || "";
  $("#rpa-desc").value = w.description || "";
  $("#rpa-enabled").checked = w.enabled !== false;

  state.rpaEditorSteps = JSON.parse(JSON.stringify(w.steps || []));
  $("#rpa-steps-json").value = JSON.stringify(state.rpaEditorSteps, null, 2);
  $("#rpa-vars-json").value = JSON.stringify(w.variables || {}, null, 2);
  renderRpaStepBuilder();

  const sch = w.schedule || {};
  $("#rpa-sched-enabled").checked = Boolean(sch.enabled);
  $("#rpa-sched-type").value = sch.type || "interval";
  $("#rpa-sched-interval").value = sch.interval_minutes || 60;
  $("#rpa-sched-daily").value = sch.daily_time || "09:00";
  $("#rpa-sched-conc").value = sch.concurrency || 2;
  $("#rpa-sched-interval-wrap").classList.toggle("hidden", $("#rpa-sched-type").value !== "interval");
  $("#rpa-sched-daily-wrap").classList.toggle("hidden", $("#rpa-sched-type").value !== "daily");

  const schedSet = new Set(sch.profile_ids || []);
  const profList = state.allProfilesCache;
  $("#rpa-sched-profiles").innerHTML = profList.length
    ? profList.map((p) => `
      <label class="check-item">
        <div class="check-item-left">
          <input type="checkbox" class="rpa-sched-pchk" value="${esc(p.id)}" ${schedSet.has(p.id) ? "checked" : ""} />
          <span>#${p.seq_no} <b>${esc(p.name)}</b></span>
        </div>
        <span class="pill">${esc(p.group_name || "未分组")}</span>
      </label>
    `).join("")
    : `<div class="muted">暂无环境</div>`;

  switchRpaTab(initialTab);
  openModal("modal-rpa-editor");
}

// ---------------------------------------------------------------------------
// Live AI Debug Console
// ---------------------------------------------------------------------------
async function refreshDebugScreenshot() {
  const pid = $("#debug-profile-select").value;
  if (!pid) return toast("请先选择一个运行中的环境", "err");
  const stage = $("#debug-preview-stage");
  stage.innerHTML = `<span class="muted">正在抓取实时画面...</span>`;
  try {
    const headers = state.apiToken ? { Authorization: `Bearer ${state.apiToken}` } : {};
    const resp = await fetch(`/profiles/${encodeURIComponent(pid)}/screenshot-live?t=${Date.now()}`, { headers });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const img = new Image();
    img.alt = "Live Browser View";
    img.onload = img.onerror = () => URL.revokeObjectURL(url);
    img.src = url;
    if ($("#debug-profile-select").value === pid) stage.replaceChildren(img);
  } catch (err) {
    stage.innerHTML = `<span class="pill pill-red">抓图失败: ${esc(err.message)}</span>`;
  }
}

async function fetchDebugSnapshot() {
  const pid = $("#debug-profile-select").value;
  if (!pid) return toast("请先选择一个运行中的环境", "err");
  const out = $("#debug-output");
  out.innerHTML = `<span class="muted">正在采集页面 Snapshot...</span>`;
  try {
    const res = await api(`/profiles/${encodeURIComponent(pid)}/action`, {
      method: "POST",
      body: { action: "snapshot", max_elements: 60 },
    });
    if ($("#debug-profile-select").value !== pid) return;
    const d = res.data || {};
    $("#debug-url").value = d.url || "";
    const rows = (d.elements || []).map((e) => `
      <div class="snap-row">
        <div>
          <span class="pill pill-accent">${esc(e.ref)}</span>
          <b class="mono">${esc(e.tag)}</b>
          <span>${esc(e.label || e.href || "")}</span>
        </div>
        <button class="btn btn-secondary btn-xs" data-snap-click="${esc(e.ref)}">拟人点击</button>
      </div>
    `).join("");
    out.innerHTML = `<div class="muted" style="margin-bottom:6px">标题: ${esc(d.title)} · 元素: ${d.element_count}</div>${rows || '<div class="muted">无可见交互元素</div>'}`;
  } catch (err) {
    out.innerHTML = `<span class="pill pill-red">${esc(err.message)}</span>`;
  }
}

// ---------------------------------------------------------------------------
// Navigation & Event Wiring
// ---------------------------------------------------------------------------
// Window-table preferences are intentionally independent of the engine's
// high_density_mode. Only optional columns have a corresponding checkbox.
function applyTablePreferences() {
  const table = $("#profiles-table");
  const density = $('input[name="ui-density"]:checked').value;
  const columns = { version: 2 };
  table.dataset.density = density;
  $("#btn-row-density span").textContent = density === "compact" ? "紧凑" : "标准";
  for (const box of $$("#modal-col-density [data-column]")) {
    columns[box.dataset.column] = box.checked;
    table.classList.toggle(`hide-${box.dataset.column}`, !box.checked);
  }
  localStorage.setItem("fp_ui_density_v1", density);
  localStorage.setItem("fp_ui_columns_v1", JSON.stringify(columns));
}

function initTablePreferences() {
  let columns;
  try { columns = JSON.parse(localStorage.getItem("fp_ui_columns_v1")); } catch { /* use defaults */ }
  // v1 wrote an all-true preset even when the user had never opened 列设置.
  // Keep actual customizations, including an explicit v2 opt-in to all columns.
  if (columns?.version === 2 || Object.values(columns || {}).includes(false)) {
    for (const box of $$("#modal-col-density [data-column]")) {
      box.checked = columns[box.dataset.column] ?? box.defaultChecked;
    }
  }
  if (localStorage.getItem("fp_ui_density_v1") === "compact") {
    $('input[name="ui-density"][value="compact"]').checked = true;
  }
  applyTablePreferences();
  $("#modal-col-density").addEventListener("change", applyTablePreferences);
  $("#btn-row-density").addEventListener("click", () => {
    $('input[name="ui-density"]:not(:checked)').click();
  });
  $("#btn-col-density").addEventListener("click", () => {
    openModal("modal-col-density");
    $('input[name="ui-density"]:checked').focus();
  });
  $("#profiles-tbody").addEventListener("click", (event) => {
    event.target.closest(".profile-more")?.hidePopover();
  });
  const dismissMenu = () => $(".profile-more:popover-open")?.hidePopover();
  const batchMenu = $("#batch-more");
  batchMenu.addEventListener("toggle", () => {
    if (batchMenu.matches(":popover-open")) positionProfileMenu($("#btn-batch-more"), batchMenu);
  });
  batchMenu.addEventListener("click", (event) => {
    if (event.target.closest("[data-batch]")) batchMenu.hidePopover();
  });
  $(".profile-scroll").addEventListener("scroll", dismissMenu);
  window.addEventListener("resize", dismissMenu);
}

function positionProfileMenu(trigger, menu) {
  const rect = trigger.getBoundingClientRect();
  const bottom = Math.min(innerHeight, $(".profile-scroll").getBoundingClientRect().bottom);
  const above = rect.top - menu.offsetHeight - 4;
  const below = rect.bottom + 4;
  const top = below + menu.offsetHeight > bottom && above >= 4 ? above : below;
  menu.style.left = `${Math.max(4, Math.min(rect.right, innerWidth - 4) - menu.offsetWidth)}px`;
  menu.style.top = `${Math.max(4, Math.min(top, innerHeight - menu.offsetHeight - 4))}px`;
  menu.querySelector("button:not(:disabled)")?.focus({ preventScroll: true });
}

function initCommandPalette() {
  const input = $("#cmd-search");
  const list = $("#cmd-list");
  const commands = [
    ["操作录制与批量回放", "studio replay", openStudio],
    ["新建环境", "new", () => $("#btn-new-profile").click()],
    ["释放后台窗口内存", "memory", () => $("#btn-trim-memory").click()],
    ["排列运行窗口", "grid", () => $("#btn-arrange-grid").click()],
    ["切换紧凑/标准表格行距", "density", () => {
      $('input[name="ui-density"]:not(:checked)').click();
      toast($("#profiles-table").dataset.density === "compact" ? "已切换为紧凑行距" : "已切换为标准行距");
    }],
    ["切换深色/浅色主题", "theme", () => $("#btn-theme").click()],
    ["聚焦环境搜索框", "search", () => { switchView("profiles"); $("#profile-search").focus(); }],
    ...$$(".nav-item[data-view]").map((btn) => [
      `前往 · ${btn.querySelector(".nav-label").textContent}`, btn.dataset.view, () => switchView(btn.dataset.view),
    ]),
  ];
  let matches = [], cursor = 0;
  function highlight() {
    Array.from(list.children).forEach((item, i) => item.setAttribute("aria-selected", i === cursor));
    const active = list.children[cursor];
    if (active) {
      input.setAttribute("aria-activedescendant", active.id);
      active.scrollIntoView({ block: "nearest" });
    } else input.removeAttribute("aria-activedescendant");
  }
  function filter() {
    const words = input.value.trim().toLowerCase().split(/\s+/);
    const windows = runningProfiles().filter((p) => !p.runtime?.headless).map((p) => [
      `定位 #${p.seq_no} · ${p.name}`, "focus", () => focusWindow(p.id), p,
    ]);
    // A bare sequence number outranks a substring in another window's name.
    const exact = words.length === 1 && words[0].replace(/^#/, "");
    const first = windows.findIndex(([, , , p]) => String(p.seq_no) === exact);
    if (first > 0) windows.unshift(...windows.splice(first, 1));
    matches = [...windows, ...commands].filter(([label, key]) => words.every((w) => `${label} ${key}`.toLowerCase().includes(w)));
    cursor = 0;
    list.innerHTML = matches.map(([label, , , p], i) =>
      `<button role="option" tabindex="-1" id="cmd-option-${i}" data-command="${i}">${p ? sequenceBadge(p) : ""}<span>${esc(label)}</span></button>`).join("") || "未找到匹配指令";
    list.scrollTop = 0;
    highlight();
  }
  function execute(i) {
    if (!matches[i]) return;
    closeModal("modal-cmd-palette");
    matches[i][2]();
  }
  $("#btn-cmd-palette").addEventListener("click", () => {
    openModal("modal-cmd-palette");
    input.value = "";
    filter();
    input.focus();
  });
  document.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229 || !(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== "k") return;
    if ($(".modal-backdrop:not(.hidden)")) return;
    e.preventDefault();
    $("#btn-cmd-palette").click();
  });
  input.addEventListener("input", filter);
  input.addEventListener("keydown", (e) => {
    if (e.isComposing || e.keyCode === 229 || !matches.length) return;
    if (!["ArrowUp", "ArrowDown", "Enter"].includes(e.key)) return;
    e.preventDefault();
    if (e.key === "Enter") return execute(cursor);
    cursor = (cursor + (e.key === "ArrowUp" ? -1 : 1) + matches.length) % matches.length;
    highlight();
  });
  list.addEventListener("click", (e) => {
    const cmd = e.target.closest("[data-command]");
    if (cmd) execute(Number(cmd.dataset.command));
  });
}

function selectRpaTab(name) {
  state.rpaTab = name === "studio" ? "studio" : "signup";
  for (const tab of $$("#rpa-sub-tabs [data-rpatab]")) {
    const active = tab.dataset.rpatab === state.rpaTab;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    const panel = document.getElementById(tab.getAttribute("aria-controls"));
    if (panel) panel.classList.toggle("hidden", !active);
  }
  if (state.rpaTab === "signup") renderBatchSignup();
  else renderStudio();
}

function openStudio() {
  switchView("rpa");
  selectRpaTab("studio");
  const panel = $("#studio-teach-panel");
  panel.focus({ preventScroll: true });
  panel.scrollIntoView({ behavior: "smooth", block: "start" });
}

function openBatchSignup(autoCheck = false) {
  switchView("rpa");
  selectRpaTab("signup");
  const panel = $("#batch-signup-panel");
  panel.focus?.({ preventScroll: true });
  panel.scrollIntoView?.({ behavior: "smooth", block: "start" });
  if (autoCheck && signupTargets().length) {
    runSignupPrepare(false).catch((err) => toast(err.message, "err"));
  }
}

// Schedule only after completion. Invalidate in-flight responses when a modal
// closes, a write supersedes a status check, or the document becomes hidden.
function studioPoll(delay, active, read, apply, reportError) {
  let timer, generation = 0;
  function stop() {
    clearTimeout(timer);
    generation++;
  }
  function start(immediate = true) {
    stop();
    const token = generation;
    const current = () => token === generation && !uiHidden();
    async function tick() {
      if (!current()) return;
      try {
        const result = await read();
        if (current()) apply(result);
      } catch (err) {
        if (current()) reportError(err);
      }
      if (current() && active()) timer = setTimeout(tick, delay);
    }
    if (!current()) return;
    if (immediate) tick();
    else if (active()) timer = setTimeout(tick, delay);
  }
  return { start, stop };
}

function aiExploring(task = state.aiTask) {
  return Boolean(task?.id && (runActive(task) || ["exploring", "cancelling"].includes(task.status)));
}

function aiSteps(task) {
  const steps = task?.solidified_steps ?? task?.workflow?.steps;
  return Array.isArray(steps) ? steps : [];
}

function aiHumanGate(task) {
  const reason = `${task?.status || ""} ${task?.stop_reason || ""}`;
  return /captcha|human|manual|verification[_ -]?(required|gate)|login[_ -]?required|人机验证|需.*验证|需.*登录|人工/i.test(reason);
}

function aiCanLoad(task) {
  return aiSteps(task).length > 0 && !aiExploring(task) && !aiHumanGate(task) && task.ok !== false &&
    !["failed", "cancelled", "canceled"].includes(task.status);
}

function updateAiControls() {
  const plan = $("#btn-ai-plan"), explore = $("#btn-ai-explore"), cancel = $("#btn-ai-explore-cancel");
  const active = aiExploring();
  const busy = pendingActions.has(plan) || pendingActions.has(explore) || pendingActions.has(cancel);
  plan.disabled = explore.disabled = active || busy;
  cancel.classList.toggle("hidden", !active);
  cancel.disabled = !active || busy || state.aiTask.status === "cancelling";
  $("#btn-ai-load-to-studio").disabled = busy || !aiCanLoad(state.aiTask);
}

function showAiTask(task) {
  state.aiTask = task;
  const active = aiExploring(), steps = aiSteps(task);
  const reason = task.stop_reason || "";
  const gate = aiHumanGate(task);
  const failed = task.status === "failed" || task.ok === false;
  const cancelled = ["cancelled", "canceled"].includes(task.status);
  const pill = $("#ai-task-status");
  let label = "已停止", color = "";
  if (gate) { label = "等待人工验证"; color = "pill-amber"; }
  else if (failed) { label = "任务失败"; color = "pill-red"; }
  else if (cancelled) label = "已取消";
  else if (active) { label = "探索中"; color = "pill-accent"; }
  else if (task.status === "planning") label = "规划中";
  else if (task.status === "starting") label = "正在启动";
  else if (steps.length) { label = "可预览"; color = "pill-green"; }
  pill.textContent = label;
  pill.className = `pill ${color}`;
  const name = task.workflow?.name || task.goal || "步骤预览";
  $("#ai-result-title").textContent = `${name} · ${steps.length} 步`;
  setHtmlIfChanged($("#ai-plan-steps"), steps.map((step, i) => {
    const supported = Object.hasOwn(studioActions, step.type);
    const label = supported ? studioActions[step.type] : step.type;
    return `<li><span class="pill ${supported ? "pill-accent" : "pill-red"}">${i + 1} · ${esc(label)}</span><span>${esc(studioStepPreview(step))}</span></li>`;
  }).join(""));
  const info = [];
  if (active) info.push(`已探索 ${task.steps_trace?.length || 0} 步`);
  if (task.saved_workflow || task.saved_workflow_id) info.push("工作流已保存");
  if (task.usage) {
    const u = task.usage;
    const tokens = u.total_tokens ?? ((u.prompt_tokens ?? u.input_tokens ?? 0) + (u.completion_tokens ?? u.output_tokens ?? 0));
    info.push(`用量 ${tokens} tokens`);
  }
  if (gate) info.push("已安全停止，请在先锋环境中手动完成验证。");
  if (reason) info.push(`停止原因：${reason}`);
  const detail = $("#ai-result-detail");
  detail.classList.toggle("gate", gate);
  detail.textContent = info.join(" · ") || (steps.length ? "请核对步骤后载入录制台。" : "暂无可载入的步骤");
  updateAiControls();
  if (!active && (task.saved_workflow || task.saved_workflow_id)) refreshAll();
}

const aiPoll = studioPoll(1500, aiExploring,
  () => workbenchApi(`/ai/explorations/${encodeURIComponent(state.aiTask.id)}`), showAiTask,
  (err) => {
    if (err.status === 404) showAiTask({ status: "failed", stop_reason: "探索记录已不存在" });
    else $("#ai-result-detail").textContent = "暂时无法获取进度，正在重试。";
  });

async function refreshAiStatus() {
  const status = await workbenchApi("/ai/status").catch(() => null);
  if (state.view !== "ai" || !status) return;
  state.aiStatus = status;
  renderAiConfig();
  // Reattach to an active exploration after reload, never replay a POST.
  if (!status.active_explorations || state.aiTask) return;
  const listing = await workbenchApi("/ai/explorations").catch(() => null);
  const runs = Array.isArray(listing) ? listing : listing?.explorations || listing?.runs || [];
  const active = runs.find(aiExploring);
  if (active && !state.aiTask && state.view === "ai") {
    showAiTask(active);
    aiPoll.start();
  }
}

async function submitAiTask(explore) {
  const goal = $("#ai-goal-input").value.trim(), profile_id = $("#ai-pioneer-profile").value;
  const target_url = $("#ai-target-url").value.trim(), live = $("#ai-use-live-dom").checked;
  const limit = $("#ai-max-steps");
  if (!goal) throw new Error("请填写任务目标");
  if (target_url && (!/^https?:\/\//i.test(target_url) || !$("#ai-target-url").checkValidity())) {
    throw new Error("目标网址须以 http:// 或 https:// 开头");
  }
  if ((explore || live) && !profile_id) throw new Error("使用页面快照或先锋探索前，请先选择先锋环境");
  if (explore && !limit.checkValidity()) throw new Error("探索步数上限须为正整数");
  const body = { goal };
  if (profile_id) body.profile_id = profile_id;
  if (target_url) body.target_url = target_url;
  aiPoll.stop();
  showAiTask({ status: explore ? "starting" : "planning", goal });
  try {
    if (explore) {
      const run = await workbenchApi("/ai/explore-and-solidify", { method: "POST", body: {
        ...body, max_steps: limit.valueAsNumber, save_workflow: true, wait: false,
      } });
      if (!run.id) throw new Error("未返回探索记录");
      showAiTask(run);
      if (aiExploring()) aiPoll.start(false);
    } else {
      const plan = await workbenchApi("/ai/plan-workflow", { method: "POST", body: {
        ...body, use_live_snapshot: live, save_workflow: $("#ai-auto-save-wf").checked,
      } });
      if (!plan.ok || !plan.workflow) throw new Error("未生成工作流，请检查模型配置和任务目标");
      showAiTask(plan);
    }
  } catch (err) {
    showAiTask({ status: "failed", goal, stop_reason: err.routeMissing ? err.message : "任务请求失败，请检查模型配置和任务目标。" });
  }
}

async function cancelAiExploration() {
  if (!aiExploring()) return;
  const id = state.aiTask.id;
  aiPoll.stop();
  updateAiControls();
  try {
    const result = await workbenchApi(`/ai/explorations/${encodeURIComponent(id)}/cancel`, { method: "POST", body: {} });
    if (result?.id === id && result.status) showAiTask(result);
    else if (result?.ok === false) toast("取消未成功，正在重新获取探索进度", "err");
  } catch {
    toast("未确认取消结果，正在重新获取探索进度", "err");
  } finally {
    if (aiExploring()) aiPoll.start();
  }
}

function loadAiToStudio() {
  if (state.studioRecorder.recording || pendingActions.has($("#btn-studio-rec-start")) || pendingActions.has($("#btn-studio-rec-stop"))) {
    return toast("请先停止录制，再载入新步骤", "err");
  }
  const task = state.aiTask, steps = aiSteps(task);
  if (!aiCanLoad(task)) return;
  // Never replay a live exploration trace. Import only the deterministic draft.
  state.studioSteps = structuredClone(steps);
  state.studioVariables = structuredClone(task.workflow?.variables || {});
  $("#studio-wf-name").value = task.workflow?.name || task.goal || "先锋探索工作流";
  $("#studio-load-wf").value = task.saved_workflow?.id || task.saved_workflow_id || "";
  openStudio();
}

// Commerce & XHS Workbench is an optional service. Only fetch it when the operator opens this tab.
const commerce = {
  offset: 0, limit: 100, revision: 0, drafts: new Map(), itemsById: new Map(), ready: false,
  xstage: "radar", viralNotes: [], xhsDrafts: [], activeDraftId: "", funnelRows: [], replyLogs: [],
  warmupPlans: [],
};

function selectXhsStage(stage) {
  commerce.xstage = stage;
  for (const tab of $$("#xhs-stage-tabs [data-xstage]")) {
    const active = tab.dataset.xstage === stage;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    const pane = document.getElementById(tab.getAttribute("aria-controls"));
    if (pane) pane.classList.toggle("hidden", !active);
  }
  renderCommerceProfiles();
  if (stage === "viral") return loadXhsViral();
  if (stage === "studio") return loadXhsDrafts();
  if (stage === "funnel") return loadXhsFunnel();
  if (stage === "inbound") return loadXhsInboundLogs();
  if (stage === "warmup") return loadXhsWarmup();
}

function selectAiTab(name) {
  for (const tab of $$("#ai-sub-tabs [data-aitab]")) {
    const active = tab.dataset.aitab === name;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    document.getElementById(tab.getAttribute("aria-controls")).classList.toggle("hidden", !active);
  }
  if (name === "commerce") {
    renderCommerceProfiles();
    return loadCommerce(commerce.offset, true);
  }
}

function renderCommerceProfiles() {
  const select = $("#comm-single-profile");
  const selected = $("#comm-target-profiles").value === "selected";
  select.disabled = selected;
  const ids = state.selectedIds;
  const profiles = selected ? state.allProfilesCache.filter(p => ids.has(p.id)) : state.allProfilesCache;
  const options = profiles.map(p => `<option value="${esc(p.id)}">#${esc(p.seq_no || "—")} · ${esc(p.name)}</option>`).join("");
  const hint = selected ? `已勾选 ${ids.size} 个，请只选一个` : "请选择环境";
  studioOptions(select, selected && ids.size === 1 && options ? options : `<option value="">${hint}</option>` + options);

  const allOpts = state.allProfilesCache.map(p => `<option value="${esc(p.id)}">#${esc(p.seq_no || "—")} · ${esc(p.name)}</option>`).join("");
  const firstSelected = ids.size === 1 ? [...ids][0] : "";
  studioOptions($("#xhs-draft-profile"), '<option value="">请选择要投递草稿的环境…</option>' + allOpts, $("#xhs-draft-profile").value || firstSelected);
  studioOptions($("#xhs-ib-profile"), '<option value="">默认全局台账</option>' + allOpts, $("#xhs-ib-profile").value || firstSelected);
  studioOptions($("#xhs-pf-profile"), '<option value="">请选择要体检的环境…</option>' + allOpts, $("#xhs-pf-profile").value || firstSelected);
  studioOptions($("#xhs-wp-profile"), '<option value="">请选择环境…</option>' + allOpts, $("#xhs-wp-profile").value || firstSelected);
}

function commerceUrl(raw) {
  try {
    const url = new URL(raw);
    return /^https?:$/.test(url.protocol) && !url.username && !url.password ? url.href : "";
  } catch { return ""; }
}

function commerceRow(item) {
  const id = esc(item.id);
  const url = commerceUrl(item.item_url) || commerceUrl(item.source_url);
  const link = url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">查看来源</a>` : "";
  const meta = [item.author_or_shop, item.price_text, item.metrics_text].filter(Boolean).join(" · ");
  const keywords = Array.isArray(item.matched_keywords) ? item.matched_keywords.join("、") : item.matched_keywords;
  const tier = { high: "高意向", medium: "中意向", low: "低意向" }[item.intent_tier] || "未评级";
  const status = { new: "待处理", qualified: "已筛选", contacted: "已跟进", archived: "已归档" }[item.status] || "未知";
  const draft = commerce.drafts.get(String(item.id)) ?? item.ai_outreach_draft ?? "";
  const archived = item.status === "archived";
  return `<tr data-cid="${id}">
    <td><strong>${item.kind === "product" ? "选品情报" : "获客线索"}</strong><div class="cell-sub">${esc(item.platform)}</div></td>
    <td><strong>${esc(item.title || "未命名")}</strong>
      <div class="cell-sub">${esc(meta)}</div><div class="comm-snippet">${esc(item.content_snippet)}</div>
      <div class="cell-sub">${esc(keywords)} ${link}</div></td>
    <td><span class="pill ${item.intent_tier === "high" ? "pill-green" : item.intent_tier === "medium" ? "pill-accent" : ""}">${esc(tier)} · ${esc(item.intent_score ?? "—")}</span></td>
    <td><div class="comm-snippet">${esc(item.ai_summary)}</div>
      <textarea class="textarea" rows="2" aria-label="${esc(item.title || "当前记录")} 的话术草稿" placeholder="仅保存草稿，不会发送">${esc(draft)}</textarea>
      <button class="btn btn-ghost btn-xs" data-cact="save">保存草稿</button>
      <button class="btn btn-ghost btn-xs" data-cact="copy">复制话术</button></td>
    <td><span class="pill">${esc(status)}</span></td>
    <td><div class="comm-actions">
      <button class="btn btn-secondary btn-xs" data-cact="outreach">AI 生成话术</button>
      <button class="btn btn-ghost btn-xs" data-cact="${item.kind === "product" ? "to-viral" : "to-inbound"}">${item.kind === "product" ? "转入拆解池" : "评论值守决策"}</button>
      ${!archived && item.status !== "contacted" ? '<button class="btn btn-ghost btn-xs" data-cact="contacted">标记已跟进</button>' : ""}
      <button class="btn btn-ghost btn-xs" data-cact="${archived ? "restore" : "archive"}">${archived ? "恢复为待处理" : "归档"}</button>
    </div></td></tr>`;
}

function commerceFilters() {
  const filters = new URLSearchParams();
  for (const key of ["kind", "tier", "status", "search"]) {
    const value = $(key === "search" ? "#comm-search" : `#comm-filter-${key}`).value.trim();
    if (value) filters.set(key === "tier" ? "intent_tier" : key, value);
  }
  return filters;
}

async function commerceApi(path, opts) {
  const result = await workbenchApi(path, opts);
  if (result?.ok !== true) throw new Error(result?.error || "当前服务没有返回有效的电商数据");
  return result;
}

function renderCommerceOverview(overview, personas) {
  const counts = overview.counts || overview;
  setText($("#comm-stat-products"), counts.products ?? 0);
  setText($("#comm-stat-leads"), counts.leads ?? 0);
  setText($("#comm-stat-high"), counts.high_intent ?? 0);
  setText($("#comm-stat-contacted"), counts.contacted ?? counts.qualified ?? 0);
  setText($("#comm-quota"), `今日达到上限的环境：${counts.active_throttled_profiles ?? "—"}`);
  studioOptions($("#comm-persona-select"), '<option value="">默认角色</option>' +
    (personas?.personas || overview.personas || []).map(p => `<option value="${esc(p.id)}">${esc(p.name || p.id)}</option>`).join(""));
}

async function loadCommerce(offset = 0, full = false) {
  const revision = ++commerce.revision;
  const status = $("#comm-status"), body = $("#comm-items-tbody");
  const filters = commerceFilters();
  const restricted = filters.has("status") || filters.has("search");
  filters.set("limit", commerce.limit);
  filters.set("offset", offset);
  setText(status, "正在读取商品与线索…");
  setDisabled($("#btn-comm-export"), true);
  setDisabled($("#btn-comm-prev"), true);
  setDisabled($("#btn-comm-next"), true);
  try {
    const [listing, overview, personas] = await Promise.all([
      commerceApi(`/commerce/items?${filters}`),
      (full || !commerce.ready) && commerceApi("/commerce/overview"),
      (full || !commerce.ready) && safeApi("/commerce/personas", null),
    ]);
    if (revision !== commerce.revision) return;
    if (overview) renderCommerceOverview(overview, personas);
    commerce.ready = true;
    const total = Number(listing.total);
    if (offset && offset >= total) return loadCommerce(Math.max(0, Math.ceil(total / commerce.limit) - 1) * commerce.limit);
    commerce.offset = offset;
    commerce.itemsById = new Map(listing.items.map(it => [String(it.id), it]));
    body.innerHTML = listing.items.map(commerceRow).join("");
    $("#comm-items-empty").classList.toggle("hidden", listing.items.length > 0);
    setText($("#comm-items-empty"), "没有匹配记录，请调整筛选条件或采集授权页面。");
    setText($("#comm-total"), total ? `${offset + 1}–${offset + listing.items.length} / 共 ${total} 条` : "共 0 条");
    setDisabled($("#btn-comm-prev"), offset === 0);
    setDisabled($("#btn-comm-next"), offset + listing.items.length >= total);
    setDisabled($("#btn-comm-export"), restricted || !total);
    setText(status, restricted ? "CSV 只支持类型和意向筛选。请清空搜索和状态筛选后导出。" : "");
  } catch (err) {
    if (revision !== commerce.revision) return;
    commerce.ready = false;
    body.innerHTML = "";
    $("#comm-items-empty").classList.remove("hidden");
    setText($("#comm-items-empty"), "数据不可用，请检查本地服务后刷新。");
    setText($("#comm-total"), "");
    setText(status, err.message);
  } finally {
    if (revision === commerce.revision) {
      setDisabled($("#btn-comm-collect"), !commerce.ready);
      setDisabled($("#btn-comm-clear-archived"), !commerce.ready);
    }
  }
}

async function collectCommerce() {
  const target_url = commerceUrl($("#comm-target-url").value.trim());
  if (!target_url) throw new Error("请输入不含登录凭据的完整 HTTP 或 HTTPS 网址");
  const selected = $("#comm-target-profiles").value === "selected";
  const ids = selected ? [...state.selectedIds] : [$("#comm-single-profile").value];
  if (ids.length !== 1 || !state.allProfilesCache.some(p => p.id === ids[0])) {
    throw new Error("请选择一个已授权环境");
  }
  const daily = $("#comm-daily-limit"), page = $("#comm-page-limit");
  if (!daily.reportValidity() || !page.reportValidity()) return;
  if (!confirm("仅采集有权处理的商品或自营账号咨询。确认在所选环境打开该页面？")) return;
  const result = await commerceApi("/commerce/collect", { method: "POST", body: {
    mode: $("#comm-mode").value, platform: $("#comm-platform").value, target_url, profile_ids: ids,
    intent_keywords: $("#comm-keywords").value.split(/[,，\n]/).map(s => s.trim()).filter(Boolean),
    max_items_per_page: Math.min(page.valueAsNumber, daily.valueAsNumber), daily_limit: daily.valueAsNumber,
    ai_qualify: $("#comm-ai-qualify").checked, persona_id: $("#comm-persona-select").value,
    prefer_passive_network: $("#comm-passive-net").checked,
    enable_fallback: $("#comm-enable-fallback").checked,
    silent: false, auto_stop: false,
  } });
  const limited = result.throttled_profiles?.length || 0;
  const blocked = Object.keys(result.blocked_profiles || {}).length;
  setText($("#comm-collect-status"), `采集 ${result.collected_count} 条，新增 ${result.inserted_count} 条，更新 ${result.updated_count} 条。达到上限 ${limited} 个环境，受限 ${blocked} 个环境。`);
  await loadCommerce(0, true);
}

async function commerceAction(btn) {
  const row = btn.closest("tr"), id = row.dataset.cid, action = btn.dataset.cact;
  const field = row.querySelector("textarea"), draft = field.value;
  if (action === "copy") {
    if (!draft.trim()) throw new Error("请先生成或输入话术");
    return copyText(draft, "话术已复制，发送前请人工核对");
  }
  if (action === "to-viral") {
    const res = await commerceApi("/commerce/xhs/viral-notes", { method: "POST", body: { item_id: id } });
    toast(`已转入爆款拆解池：互动分 ${res.note?.viral_score ?? 0}`);
    return selectXhsStage("viral");
  }
  if (action === "to-inbound") {
    const item = commerce.itemsById.get(String(id));
    if (item) {
      $("#xhs-ib-nick").value = item.author_or_shop || "评论读者";
      $("#xhs-ib-comment").value = item.content_snippet || item.title || "";
    }
    await selectXhsStage("inbound");
    return decideXhsInbound();
  }
  const path = `/commerce/items/${encodeURIComponent(id)}`;
  if (action === "outreach") {
    if (!confirm("将这条记录交给已配置的 AI 生成话术并替换原草稿？不会自动发送。")) return;
    const result = await commerceApi(`${path}/generate-outreach`, { method: "POST", body: {
      persona_id: $("#comm-persona-select").value, offline_template_fallback: true,
    } });
    if ((commerce.drafts.get(id) ?? draft) === draft) {
      commerce.drafts.delete(id);
      field.value = result.draft ?? result.item.ai_outreach_draft;
    }
    if (!row.isConnected) await loadCommerce(commerce.offset);
    return;
  }
  const status = { contacted: "contacted", archive: "archived", restore: "new" }[action];
  if (!status && action !== "save") return;
  await commerceApi(path, { method: "PATCH", body: status ? { status } : { ai_outreach_draft: draft } });
  if (!status) {
    if (commerce.drafts.get(id) === draft) commerce.drafts.delete(id);
    toast("草稿已保存");
    return;
  }
  await loadCommerce(commerce.offset, true);
}

async function exportCommerce() {
  const filters = commerceFilters();
  if (filters.has("status") || filters.has("search")) throw new Error("请先清空搜索和状态筛选");
  if (!confirm("导出当前类型与意向下的所有页？文件可能包含客户信息，请妥善保管。")) return;
  filters.set("format", "csv");
  const response = await workbenchApi(`/commerce/items/export?${filters}`, { rawResponse: true });
  if (await downloadOrSaveFile("fpbrowser-commerce.csv", await response.blob())) toast("CSV 已导出");
}

// ---------------------------------------------------------------------------
// XHS Stage 2–5 Workbench Handlers (爆款拆解池 · 原创图文卡工坊 · 漏斗诊断 · 评论值守)
// ---------------------------------------------------------------------------

async function loadXhsViral() {
  const res = await commerceApi("/commerce/xhs/viral-notes");
  commerce.viralNotes = res.notes || [];
  const tbody = $("#xhs-viral-tbody");
  $("#xhs-viral-empty").classList.toggle("hidden", commerce.viralNotes.length > 0);
  tbody.innerHTML = commerce.viralNotes.map(n => `
    <tr data-vid="${esc(n.id)}">
      <td><strong>${esc(n.title)}</strong><div class="cell-sub">${esc(n.keyword || n.platform)} · ${esc(n.author || "匿名")}</div></td>
      <td><span class="pill pill-green">权重 ${esc(n.viral_score)}</span>
        <div class="cell-sub">赞 ${esc(n.likes)} · 藏 ${esc(n.collects)} · 评 ${esc(n.comments)}</div>
        <div class="cell-sub">收藏赞比 ${esc(n.save_like_ratio)}</div></td>
      <td><span class="pill pill-accent">${esc(n.hook_type)}</span><div class="cell-sub mt-6">${esc(n.cover_style)}</div></td>
      <td><div class="comm-snippet">${esc(n.structure_summary)}</div>
        <div class="cell-sub">${esc((n.tags || []).join(" "))}</div></td>
      <td><div class="comm-snippet">${esc(n.reusable_takeaway)}</div></td>
      <td><div class="comm-actions">
        <button class="btn btn-primary btn-xs" data-vact="use-hook">以此结构写原创稿</button>
        <button class="btn btn-ghost btn-xs" data-vact="delete">删除</button>
      </div></td>
    </tr>`).join("");
}

async function addXhsViral() {
  const title = $("#xhs-viral-title").value.trim();
  if (!title) throw new Error("请输入爆款样本标题");
  const res = await commerceApi("/commerce/xhs/viral-notes", {
    method: "POST",
    body: {
      keyword: $("#xhs-viral-kw").value.trim(),
      title,
      likes: $("#xhs-viral-likes").value.trim() || "0",
      collects: $("#xhs-viral-collects").value.trim() || "0",
      comments: $("#xhs-viral-comments").value.trim() || "0",
      content_snippet: $("#xhs-viral-snippet").value.trim(),
    },
  });
  $("#xhs-viral-title").value = "";
  $("#xhs-viral-snippet").value = "";
  toast(`爆款五要素拆解完成：${res.note.hook_type}`);
  await loadXhsViral();
}

function renderComplianceBox(comp) {
  const box = $("#xhs-compliance-box");
  if (!comp || !comp.status) {
    setText(box, "编辑后点击「三层合规预检」可自动排查站外导流词、广告法极限词与售后敏感词。");
    return;
  }
  if (comp.clean) {
    box.innerHTML = `<span class="pill pill-green">合规通过 · ${esc(comp.score)} 分</span> <span>未检测到站外导流词、广告法极限词或纠纷风险词，可安全送入草稿箱。</span>`;
    return;
  }
  const pillCls = comp.status === "hold_human" ? "pill-amber" : "pill-red";
  const label = comp.status === "hold_human" ? "需人工复核" : "存在违规词拦截";
  const details = (comp.violations || []).map(v => `[${esc(v.rule)}: "${esc(v.matched)}"] → ${esc(v.suggestion)}`).join("；");
  box.innerHTML = `<span class="pill ${pillCls}">${label} · ${esc(comp.score)} 分</span> <span>${details}</span>`;
}

function showXhsDraftInEditor(draft) {
  commerce.activeDraftId = draft?.id || "";
  $("#xhs-draft-select").value = commerce.activeDraftId;
  if (!draft) {
    setDisabled($("#btn-xhs-render-cards"), true);
    setDisabled($("#btn-xhs-stage-creator"), true);
    $("#xhs-title-variants").innerHTML = "";
    $("#xhs-cards-gallery").innerHTML = "";
    return;
  }
  $("#xhs-draft-topic").value = draft.topic || draft.title || "";
  $("#xhs-draft-title").value = draft.title || "";
  $("#xhs-draft-body").value = draft.body || "";
  $("#xhs-draft-tags").value = (draft.tags || []).join(" ");
  if (draft.cover_accent) $("#xhs-draft-accent").value = draft.cover_accent;
  if (draft.profile_id) $("#xhs-draft-profile").value = draft.profile_id;
  $("#xhs-title-variants").innerHTML = (draft.title_variants || []).map(v =>
    `<button type="button" class="btn btn-ghost btn-xs" data-xtitle="${esc(v)}">选用：${esc(v)}</button>`
  ).join("");
  renderComplianceBox(draft.compliance);
  setDisabled($("#btn-xhs-render-cards"), false);
  setDisabled($("#btn-xhs-stage-creator"), !draft.compliance?.clean);
  const files = draft.card_files || [];
  $("#xhs-cards-gallery").innerHTML = files.map((f, i) => `
    <figure>
      <img src="/commerce/xhs/drafts/${encodeURIComponent(draft.id)}/cards/${i}?t=${encodeURIComponent(draft.updated_at || i)}" alt="图文卡 ${i + 1}" loading="lazy" />
      <figcaption>第 ${i + 1} 页 · 1242×1656 原创卡</figcaption>
    </figure>`).join("");
  setText($("#xhs-stage-status"), files.length
    ? `已就绪 ${files.length} 张 3:4 高清原创图文卡（状态：${draft.status}）。`
    : "草稿已保存，可点击「渲染 3:4 高清图文卡」生成无水印配图。");
}

async function loadXhsDrafts(selectId = commerce.activeDraftId) {
  const res = await commerceApi("/commerce/xhs/drafts");
  commerce.xhsDrafts = res.drafts || [];
  studioOptions($("#xhs-draft-select"), '<option value="">新建草稿…</option>' +
    commerce.xhsDrafts.map(d => `<option value="${esc(d.id)}">${esc(d.title)} (${esc(d.status)})</option>`).join(""), selectId);
  const active = commerce.xhsDrafts.find(d => d.id === selectId) || commerce.xhsDrafts[0] || null;
  showXhsDraftInEditor(active);
}

async function generateXhsDraft() {
  const topic = $("#xhs-draft-topic").value.trim();
  if (!topic) throw new Error("请先输入选题与核心痛点");
  const res = await commerceApi("/commerce/xhs/drafts/generate", {
    method: "POST",
    body: {
      topic,
      reference_hook: $("#xhs-draft-hook").value.trim(),
      series_badge: $("#xhs-draft-badge").value.trim(),
      cover_accent: $("#xhs-draft-accent").value,
      profile_id: $("#xhs-draft-profile").value,
      offline_fallback: true,
    },
  });
  toast(res.ai_used ? "AI 原创笔记草稿已生成并通过合规预检" : "已按高转化实测模板生成原创草稿");
  await loadXhsDrafts(res.draft.id);
}

async function checkXhsDraftCompliance() {
  const res = await commerceApi("/commerce/xhs/compliance-check", {
    method: "POST",
    body: {
      title: $("#xhs-draft-title").value.trim(),
      body: $("#xhs-draft-body").value.trim(),
      tags: $("#xhs-draft-tags").value.trim().split(/\s+/).filter(Boolean),
    },
  });
  renderComplianceBox(res.report);
  if (commerce.activeDraftId) setDisabled($("#btn-xhs-stage-creator"), !res.report?.clean);
  return res.report;
}

async function saveXhsDraftEdits() {
  const title = $("#xhs-draft-title").value.trim();
  const body = $("#xhs-draft-body").value.trim();
  if (!title || !body) throw new Error("请填写标题与正文");
  const tags = $("#xhs-draft-tags").value.trim().split(/\s+/).filter(Boolean);
  if (!commerce.activeDraftId) {
    return generateXhsDraft();
  }
  const res = await commerceApi(`/commerce/xhs/drafts/${encodeURIComponent(commerce.activeDraftId)}`, {
    method: "PATCH",
    body: {
      topic: $("#xhs-draft-topic").value.trim() || title,
      title,
      body,
      tags,
      cover_accent: $("#xhs-draft-accent").value,
      profile_id: $("#xhs-draft-profile").value,
    },
  });
  toast("草稿已保存并完成实时合规复检");
  await loadXhsDrafts(res.draft.id);
}

async function renderXhsDraftCards() {
  if (!commerce.activeDraftId) throw new Error("请先生成或保存草稿");
  await saveXhsDraftEdits();
  const res = await commerceApi(`/commerce/xhs/drafts/${encodeURIComponent(commerce.activeDraftId)}/render-cards`, {
    method: "POST",
    body: {},
  });
  toast(`已渲染 ${res.card_files.length} 张 1242×1656 原创图文卡`);
  await loadXhsDrafts(res.draft.id);
}

async function stageXhsDraftToCreator() {
  if (!commerce.activeDraftId) throw new Error("请先生成或选择草稿");
  const profile_id = $("#xhs-draft-profile").value;
  if (!profile_id) throw new Error("请选择要投递草稿的小红书指纹环境");
  await saveXhsDraftEdits();
  const res = await commerceApi(`/commerce/xhs/drafts/${encodeURIComponent(commerce.activeDraftId)}/stage-to-creator`, {
    method: "POST",
    body: { profile_id, silent: false },
  });
  if (res.status === "login_required") {
    setText($("#xhs-stage-status"), "目标指纹窗口尚未登录小红书创作服务平台，已在前台打开登录页，请扫码登录后再次点击送入草稿箱。");
    return toast("请先在打开的指纹浏览器中扫码登录创作中心", "err");
  }
  if (res.status === "challenge_detected") {
    setText($("#xhs-stage-status"), "检测到平台安全验证，已立即停止自动化操作，请在窗口内人工核验。");
    return toast("遇到安全验证，已安全暂停", "err");
  }
  setText($("#xhs-stage-status"), res.draft_button_clicked
    ? "已填入标题与正文并点击暂存草稿（未发布），可在指纹窗口最终核对。"
    : "已在创作中心填入标题与正文（严格止步于草稿页，未点击发布），请上传图文卡后手动存草稿或确认发布。");
  toast("已送入小红书创作中心草稿页（未自动发布）");
}

async function loadXhsFunnel() {
  const res = await commerceApi("/commerce/xhs/funnel");
  commerce.funnelRows = res.snapshots || [];
  $("#xhs-fn-empty").classList.toggle("hidden", commerce.funnelRows.length > 0);
  $("#xhs-fn-tbody").innerHTML = commerce.funnelRows.map(s => `
    <tr>
      <td><span class="pill">${esc(s.window_label)}</span> <strong>${esc(s.note_title)}</strong></td>
      <td>曝光 ${esc(s.impressions)} · 点击率 ${esc(s.ctr_pct)}% · 观看 ${esc(s.views)}</td>
      <td>赞 ${esc(s.likes)} · 藏 ${esc(s.collects)} · 评 ${esc(s.comments)}</td>
      <td>访客 ${esc(s.profile_visits)} · 涨粉 <b>${esc(s.new_followers)}</b></td>
      <td><span class="pill pill-accent">${esc(s.single_variable_to_change)}</span></td>
      <td><div class="comm-snippet">${esc(s.action_advice)}</div></td>
    </tr>`).join("");
}

async function diagnoseXhsFunnel() {
  const note_title = $("#xhs-fn-title").value.trim();
  if (!note_title) throw new Error("请输入需要复盘诊断的笔记标题");
  const res = await commerceApi("/commerce/xhs/funnel/diagnose", {
    method: "POST",
    body: {
      profile_id: $("#xhs-draft-profile").value || $("#xhs-ib-profile").value,
      note_title,
      window_label: $("#xhs-fn-window").value,
      impressions: $("#xhs-fn-imp").value.trim() || "0",
      ctr_pct: $("#xhs-fn-ctr").value.trim(),
      views: $("#xhs-fn-views").value.trim() || "0",
      likes: $("#xhs-fn-likes").value.trim() || "0",
      collects: $("#xhs-fn-collects").value.trim() || "0",
      comments: $("#xhs-fn-comments").value.trim() || "0",
      profile_visits: $("#xhs-fn-visits").value.trim() || "0",
      new_followers: $("#xhs-fn-follows").value.trim() || "0",
    },
  });
  const s = res.snapshot;
  $("#xhs-fn-result").innerHTML = `<span class="pill pill-accent">下一轮唯一修改变量：${esc(s.single_variable_to_change)}</span> <span>${esc(s.action_advice)}</span>`;
  await loadXhsFunnel();
}

async function openXhsCreatorStats() {
  const pid = $("#xhs-draft-profile").value || $("#xhs-ib-profile").value || (state.selectedIds.size === 1 ? [...state.selectedIds][0] : "");
  if (!pid) throw new Error("请先在创作工坊或表格中选择一个小红书指纹环境");
  await startProfiles([pid], false);
  await api(`/profiles/${encodeURIComponent(pid)}/action`, {
    method: "POST",
    body: { action: "goto", url: "https://creator.xiaohongshu.com/new/note-manager" },
  });
  toast("已在所选指纹窗口打开小红书创作中心笔记数据页");
}

async function loadXhsInboundLogs() {
  const pid = $("#xhs-ib-profile").value;
  const qs = pid ? `?profile_id=${encodeURIComponent(pid)}` : "";
  const res = await commerceApi(`/commerce/xhs/reply-logs${qs}`);
  commerce.replyLogs = res.logs || [];
  $("#xhs-ib-empty").classList.toggle("hidden", commerce.replyLogs.length > 0);
  $("#xhs-ib-tbody").innerHTML = commerce.replyLogs.map(r => `
    <tr>
      <td><strong>${esc(r.nickname)}</strong><div class="cell-sub mono">${esc((r.created_at || "").slice(0, 19))}</div></td>
      <td><div class="comm-snippet">${esc(r.comment_text)}</div></td>
      <td><span class="pill">${esc(r.intent)} / ${esc(r.strength)} / ${esc(r.subject)}</span></td>
      <td><span class="pill ${r.action === "reply_draft" ? "pill-green" : "pill-amber"}">${r.action === "reply_draft" ? "可用草稿" : "转人工处理"}</span></td>
      <td><div class="comm-snippet">${esc(r.reply_draft || r.reason)}</div></td>
      <td>${r.reply_draft ? `<button class="btn btn-secondary btn-xs" data-ibcopy="${esc(r.reply_draft)}">复制回复</button>` : '<span class="muted">人工跟进</span>'}</td>
    </tr>`).join("");
}

async function decideXhsInbound() {
  const nickname = $("#xhs-ib-nick").value.trim();
  const comment_text = $("#xhs-ib-comment").value.trim();
  if (!nickname || !comment_text) throw new Error("请填写评论用户昵称与评论原文");
  const res = await commerceApi("/commerce/xhs/reply-decide", {
    method: "POST",
    body: {
      profile_id: $("#xhs-ib-profile").value,
      daily_cap: Math.max(1, Math.min(200, Number($("#xhs-ib-cap").value) || 40)),
      nickname,
      comment_text,
    },
  });
  const d = res.decision;
  $("#xhs-ib-result").innerHTML = d.action === "reply_draft"
    ? `<span class="pill pill-green">已生成合规回复草稿 (${esc(d.intent)}/${esc(d.strength)})</span> <span>${esc(d.reply_draft)}</span>`
    : `<span class="pill pill-amber">已拦截转人工 (${esc(d.intent)})</span> <span>${esc(d.reason)}</span>`;
  await loadXhsInboundLogs();
}

async function runXhsPreflight(lockCurrentIp = false) {
  const pid = $("#xhs-pf-profile").value;
  if (!pid) throw new Error("请先选择要体检的指纹环境");
  const max_per_ip = Math.max(1, Math.min(20, Number($("#xhs-pf-max-ip").value) || 3));
  const res = await workbenchApi(`/profiles/${encodeURIComponent(pid)}/preflight`, {
    method: "POST",
    body: { lock_current_ip: Boolean(lockCurrentIp), max_per_ip },
  });
  const r = res.report;
  const pillCls = r.verdict === "safe" ? "pill-green" : r.verdict === "warn" ? "pill-amber" : "pill-red";
  const label = r.verdict === "safe" ? "防关联通过" : r.verdict === "warn" ? "存在风险建议优化" : "高危阻断拦截";
  const lockInfo = r.bound_exit_ip ? ` · 已锁定出口 ${esc(r.bound_exit_ip)}` : "";
  $("#xhs-preflight-result").innerHTML =
    `<span class="pill ${pillCls}">${label} · ${esc(r.score)} 分</span> ` +
    `<span>#${esc(r.seq_no)} ${esc(r.profile_name)} · 同出口账号 ${esc(r.shared_ip_count)} 个${lockInfo}</span>` +
    (r.recommendations?.length ? `<div class="cell-sub mt-6">整改建议：${esc(r.recommendations.join("；"))}</div>` : "");
  $("#xhs-preflight-checks").innerHTML = (r.checks || []).map((c) => {
    const cls = c.passed ? "pill-green" : c.severity === "critical" ? "pill-red" : "pill-amber";
    return `<div class="panel-soft">
      <div class="row-between"><strong>${esc(c.label)}</strong><span class="pill ${cls}">${c.passed ? "通过" : c.severity === "critical" ? "阻断" : "提醒"}</span></div>
      <div class="cell-sub mt-6">${esc(c.detail)}</div>
    </div>`;
  }).join("");
  if (lockCurrentIp) {
    toast(r.bound_exit_ip ? `已锁定固定出口 IP：${r.bound_exit_ip}` : "当前尚未测得出口 IP，请先在代理池测速后再锁定", r.bound_exit_ip ? "ok" : "err");
    await refreshAll();
  }
}

async function loadXhsWarmup() {
  const res = await commerceApi("/commerce/xhs/warmup/plans");
  commerce.warmupPlans = res.plans || [];
  $("#xhs-wp-empty").classList.toggle("hidden", commerce.warmupPlans.length > 0);
  const byId = new Map(state.allProfilesCache.map((p) => [p.id, p]));
  $("#xhs-wp-tbody").innerHTML = commerce.warmupPlans.map((w) => {
    const p = byId.get(w.profile_id);
    const pLabel = p ? `#${p.seq_no} ${p.name}` : w.profile_id;
    const coldBadge = w.in_cold_start
      ? `<span class="pill pill-amber">冷启动保护期 · 暂缓发帖</span>`
      : w.status === "completed"
        ? `<span class="pill pill-green">养号达标 · 已解锁发稿</span>`
        : `<span class="pill pill-accent">标签强化期</span>`;
    return `<tr data-wpid="${esc(w.id)}">
      <td><strong>${esc(pLabel)}</strong><div class="cell-sub">${esc(w.playbook_name)}</div></td>
      <td><strong>第 ${esc(w.current_day)} / ${esc(w.total_days)} 天</strong> · 已跑 ${esc(w.slices_completed)} 片<div class="mt-6">${coldBadge}</div></td>
      <td><span class="pill pill-green">信任分 ${esc(w.trust_score)} / 100</span></td>
      <td><div class="cell-sub">${esc((w.niche_keywords || []).join("、") || "推荐发现流")}</div>
        <div class="comm-snippet">${esc(w.last_summary || w.stage_guide)}</div></td>
      <td><div class="comm-actions">
        <button class="btn btn-primary btn-xs" data-wpact="slice">执行时间片并休眠</button>
        <button class="btn btn-ghost btn-xs" data-wpact="delete">删除</button>
      </div></td>
    </tr>`;
  }).join("");
}

async function createXhsWarmupPlan() {
  const profile_id = $("#xhs-wp-profile").value;
  if (!profile_id) throw new Error("请选择要绑定养号计划的指纹环境");
  const playbook_id = $("#xhs-wp-playbook").value;
  const niche_keywords = $("#xhs-wp-keywords").value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
  await commerceApi("/commerce/xhs/warmup/plans", {
    method: "POST",
    body: { profile_id, playbook_id, niche_keywords },
  });
  toast("阶梯养号计划已创建");
  await loadXhsWarmup();
}

function initCommerce() {
  const tabs = $$("#ai-sub-tabs [data-aitab]");
  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => selectAiTab(tab.dataset.aitab));
    tab.addEventListener("keydown", e => {
      const index = { ArrowLeft: (i + tabs.length - 1) % tabs.length, ArrowRight: (i + 1) % tabs.length,
        Home: 0, End: tabs.length - 1 }[e.key];
      if (index === undefined) return;
      e.preventDefault();
      tabs[index].focus();
      selectAiTab(tabs[index].dataset.aitab);
    });
  });
  const xtabs = $$("#xhs-stage-tabs [data-xstage]");
  xtabs.forEach((tab, i) => {
    tab.addEventListener("click", () => selectXhsStage(tab.dataset.xstage));
    tab.addEventListener("keydown", e => {
      const index = { ArrowLeft: (i + xtabs.length - 1) % xtabs.length, ArrowRight: (i + 1) % xtabs.length,
        Home: 0, End: xtabs.length - 1 }[e.key];
      if (index === undefined) return;
      e.preventDefault();
      xtabs[index].focus();
      selectXhsStage(xtabs[index].dataset.xstage);
    });
  });
  $("#comm-target-profiles").addEventListener("change", renderCommerceProfiles);
  for (const filter of $$(".comm-filters select")) filter.addEventListener("change", () => loadCommerce());
  let searchTimer;
  $("#comm-search").addEventListener("input", () => {
    clearTimeout(searchTimer);
    setDisabled($("#btn-comm-export"), true);
    searchTimer = setTimeout(() => loadCommerce(), 300);
  });
  $("#btn-comm-prev").addEventListener("click", () => loadCommerce(commerce.offset - commerce.limit));
  $("#btn-comm-next").addEventListener("click", () => loadCommerce(commerce.offset + commerce.limit));
  onBusyClick("#btn-comm-refresh", () => loadCommerce(commerce.offset, true));
  onBusyClick("#btn-comm-collect", collectCommerce);
  onBusyClick("#btn-comm-export", exportCommerce);
  onBusyClick("#btn-comm-clear-archived", async () => {
    if (!confirm("永久清理全部已归档记录？此操作不受当前筛选限制，无法撤销。")) return;
    const result = await commerceApi("/commerce/items/batch-delete", { method: "POST", body: { status: "archived" } });
    toast(`已清理 ${result.deleted_count} 条归档记录`);
    await loadCommerce(0, true);
  });
  $("#comm-items-tbody").addEventListener("input", e => {
    if (e.target.matches("textarea")) commerce.drafts.set(e.target.closest("tr").dataset.cid, e.target.value);
  });
  $("#comm-items-tbody").addEventListener("click", e => {
    const btn = e.target.closest("[data-cact]");
    if (btn) return runBusy(btn, () => commerceAction(btn), `commerce:${btn.closest("tr").dataset.cid}`);
  });

  // XHS Stage 2: Viral Pool
  onBusyClick("#btn-xhs-viral-refresh", loadXhsViral);
  onBusyClick("#btn-xhs-viral-add", addXhsViral);
  $("#xhs-viral-tbody").addEventListener("click", e => {
    const btn = e.target.closest("[data-vact]");
    if (!btn) return;
    const id = btn.closest("tr").dataset.vid;
    const note = commerce.viralNotes.find(n => String(n.id) === String(id));
    if (btn.dataset.vact === "use-hook" && note) {
      $("#xhs-draft-topic").value = note.keyword || note.title;
      $("#xhs-draft-hook").value = `${note.hook_type} + ${note.cover_style}`;
      selectXhsStage("studio");
      return;
    }
    if (btn.dataset.vact === "delete") {
      return runBusy(btn, async () => {
        await commerceApi(`/commerce/xhs/viral-notes/${encodeURIComponent(id)}`, { method: "DELETE" });
        toast("已移除样本");
        await loadXhsViral();
      }, `viral:${id}`);
    }
  });

  // XHS Stage 3: Draft & Card Studio
  $("#xhs-draft-select").addEventListener("change", e => {
    const found = commerce.xhsDrafts.find(d => d.id === e.target.value) || null;
    showXhsDraftInEditor(found);
  });
  $("#xhs-title-variants").addEventListener("click", e => {
    const btn = e.target.closest("[data-xtitle]");
    if (btn) $("#xhs-draft-title").value = btn.dataset.xtitle;
  });
  onBusyClick("#btn-xhs-draft-gen", generateXhsDraft);
  onBusyClick("#btn-xhs-check-compliance", checkXhsDraftCompliance);
  onBusyClick("#btn-xhs-save-draft", saveXhsDraftEdits);
  onBusyClick("#btn-xhs-render-cards", renderXhsDraftCards);
  onBusyClick("#btn-xhs-stage-creator", stageXhsDraftToCreator);

  // XHS Stage 4: Funnel Diagnosis
  onBusyClick("#btn-xhs-fn-diagnose", diagnoseXhsFunnel);
  onBusyClick("#btn-xhs-open-creator-stats", openXhsCreatorStats);

  // XHS Stage 5: Inbound Guard
  $("#xhs-ib-profile").addEventListener("change", loadXhsInboundLogs);
  onBusyClick("#btn-xhs-ib-decide", decideXhsInbound);
  $("#xhs-ib-tbody").addEventListener("click", e => {
    const btn = e.target.closest("[data-ibcopy]");
    if (btn) copyText(btn.dataset.ibcopy, "合规回复草稿已复制");
  });

  // XHS Stage 6: Preflight Gate & Escalating Warmup
  onBusyClick("#btn-xhs-preflight-run", () => runXhsPreflight(false));
  onBusyClick("#btn-xhs-preflight-lock", () => runXhsPreflight(true));
  onBusyClick("#btn-xhs-wp-refresh", loadXhsWarmup);
  onBusyClick("#btn-xhs-wp-create", createXhsWarmupPlan);
  $("#xhs-wp-tbody").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-wpact]");
    if (!btn) return;
    const id = btn.closest("tr").dataset.wpid;
    if (btn.dataset.wpact === "slice") {
      return runBusy(btn, async () => {
        const res = await commerceApi(`/commerce/xhs/warmup/plans/${encodeURIComponent(id)}/run-slice`, {
          method: "POST",
          body: { silent: true, hibernate_after: true, dwell_rounds: 2 },
        });
        toast(res.slice_status === "completed_slice"
          ? `养号时间片完成，信任分提升至 ${res.plan.trust_score} 分${res.hibernated_after ? "（已自动休眠换出）" : ""}`
          : `养号已安全暂停：${res.plan.last_summary}`, res.slice_status === "completed_slice" ? "ok" : "err");
        await loadXhsWarmup();
        await refreshAll();
      }, `warmup:${id}`);
    }
    if (btn.dataset.wpact === "delete") {
      return runBusy(btn, async () => {
        await commerceApi(`/commerce/xhs/warmup/plans/${encodeURIComponent(id)}`, { method: "DELETE" });
        toast("已删除养号计划");
        await loadXhsWarmup();
      }, `warmup:${id}`);
    }
  });
}

function initAiDesk() {
  initCommerce();
  $("#btn-rpa-goto-ai").addEventListener("click", () => {
    switchView("ai");
    selectAiTab("planner");
    $("#ai-goal-input").focus();
  });
  $("#ai-provider-card").addEventListener("input", (event) => {
    dirtyAiFields.add(event.target);
    $("#ai-connection-result").textContent = "配置已更改，保存后用于新任务。";
  });
  onBusyClick("#btn-ai-test-conn", () => submitAiConfig(false));
  onBusyClick("#btn-ai-save-cfg", () => submitAiConfig(true));
  onBusyClick("#btn-ai-plan", () => submitAiTask(false));
  onBusyClick("#btn-ai-explore", () => submitAiTask(true));
  onBusyClick("#btn-ai-explore-cancel", cancelAiExploration);
  $("#btn-ai-load-to-studio").addEventListener("click", loadAiToStudio);
}

const recorderPoll = studioPoll(1500, () => state.studioRecorder.recording,
  () => safeApi("/studio/recorder/status"),
  (status) => {
    if (!status) {
      $("#studio-rec-status").textContent = "录制状态暂不可用";
      return;
    }
    // An idle recorder must never erase an edited draft or a loaded workflow.
    if (status.recording) {
      state.studioSteps = status.steps || [];
      state.studioVariables = {};
      $("#studio-load-wf").value = "";
    }
    state.studioRecorder = status;
    renderStudio();
  }, (err) => { $("#studio-rec-status").textContent = err.message; });

function studioTargets() {
  const mode = $("#studio-target-mode").value;
  if (mode === "selected") return state.studioTargetIds;
  const group = $("#studio-target-group").value;
  return state.allProfilesCache.filter((p) => mode === "running" ? p.running : group && p.group_id === group)
    .map((p) => p.id);
}

const studioActions = {
  goto: "打开", click: "点击", type: "输入", press_key: "按键", scroll: "滚动", wait: "等待",
  extract: "提取", fetch_email_code: "邮箱验证", assert: "结果断言",
};

function updateStudioControls() {
  const recording = state.studioRecorder.recording;
  const start = $("#btn-studio-rec-start"), stop = $("#btn-studio-rec-stop");
  const pending = pendingActions.has(start) || pendingActions.has(stop);
  start.disabled = pending || recording || !$("#studio-teach-profile").value;
  stop.disabled = pending || !recording;
  $("#studio-teach-profile").disabled = $("#studio-param-vars").disabled = recording || pending;
  $("#studio-load-wf").disabled = recording || pending;
  $("#btn-studio-clear-steps").disabled = recording || pending || !state.studioSteps.length;
  $("#studio-target-group").classList.toggle("hidden", $("#studio-target-mode").value !== "group");
  const count = studioTargets().length;
  const selected = $("#studio-target-mode").value === "selected";
  $("#studio-target-hint").textContent = count > 200 ? "单次最多选择 200 个环境，请减少目标数量。"
    : selected ? `使用当前勾选的 ${count} 个环境` : `本次回放 ${count} 个环境`;
  const unsupported = state.studioSteps.some((step) => !Object.hasOwn(studioActions, step.type));
  const manual = state.studioSteps.some((step) => step.type === "fetch_email_code");
  $("#studio-step-hint").textContent = manual ? "邮箱验证需人工处理。验证完成后，请移除该步骤再回放。" : unsupported
    ? "标红的步骤不支持批量回放。请删除这些步骤，或在工作流列表中运行原流程。"
    : "删除步骤只影响本次回放，原工作流不变。";
  const launch = $("#btn-studio-fast-run");
  launch.disabled = pending || recording || pendingActions.has(launch) || runActive(state.studioRun)
    || manual || unsupported || !state.studioSteps.length || !count || count > 200;
}

function studioStepPreview(step) {
  if (step.type === "fetch_email_code") return step.mode === "link" ? "手动确认邮件链接" : "手动完成邮箱验证码验证";
  if (step.type === "assert") {
    const info = assertionKinds[step.kind];
    return [info?.label || step.kind, step[info?.field]].filter(Boolean).join(" → ");
  }
  return [step.selector, step.url, step.text, step.key,
    step.type === "scroll" ? `Δ ${step.delta_x || 0}, ${step.delta_y || 0}` : "",
    step.type === "wait" ? `${step.ms} ms` : ""].filter(Boolean).join(" → ");
}

function renderStudioSteps() {
  const steps = state.studioSteps;
  const html = steps.map((step, i) => {
    const preview = studioStepPreview(step);
    const detail = esc(preview).replace(/\{\{profile\.\w+\}\}/g, '<mark>$&</mark>');
    const label = Object.hasOwn(studioActions, step.type) ? studioActions[step.type] : "";
    return `<li><span class="pill ${label ? "pill-accent" : "pill-red"}">${i + 1} · ${esc(label || step.type)}</span>
      <span class="step-preview mono">${detail}</span>
      <button class="btn btn-ghost btn-xs" data-studio-del-step="${i}" aria-label="删除第 ${i + 1} 步" ${state.studioRecorder.recording ? "disabled" : ""}>${icon("close")}</button></li>`;
  }).join("");
  setHtmlIfChanged($("#studio-steps-list"), html || '<li class="muted">开始录制或载入工作流后，操作步骤将在这里显示。</li>');
  $("#studio-step-count").textContent = `${steps.length} 步`;
  updateStudioControls();
}

function studioOptions(select, html, value = select.value) {
  if (setHtmlIfChanged(select, html) && value && Array.from(select.options).some((o) => o.value === value)) {
    select.value = value;
  }
}

function renderStudio() {
  const profiles = state.allProfilesCache;
  const running = runningProfiles();
  const ids = new Set(profiles.map((p) => p.id));
  state.studioTargetIds = state.studioTargetIds.filter((id) => ids.has(id));
  const rec = state.studioRecorder;
  const teacher = $("#studio-teach-profile");
  // Preserve an explicit stopped target (Studio can auto-launch it), but don't
  // let an implicit stopped default displace a newly available running window.
  const selected = profiles.find((p) => p.id === teacher.value);
  const keep = selected && (selected.running || teacher.dataset.chosen === selected.id || !running.length);
  profileOptions(teacher, [...running, ...profiles.filter((p) => !p.running)], "暂无可用环境",
    rec.recording ? rec.profile_id : keep ? selected.id : "");
  studioOptions($("#studio-load-wf"), '<option value="">选择工作流…</option>' + state.rpaWorkflows.map((wf) =>
    `<option value="${esc(wf.id)}">${esc(wf.name)} · ${wf.steps?.length || 0} 步</option>`).join(""));
  studioOptions($("#studio-target-group"), '<option value="">选择目标分组…</option>' + state.groups.map((g) =>
    `<option value="${esc(g.id)}">${esc(g.name)} (${g.profile_count} 号)</option>`).join(""));
  const modes = $("#studio-target-mode").options;
  modes[0].textContent = `当前表格已勾选环境 (${state.studioTargetIds.length} 个)`;
  modes[1].textContent = `全部正在运行环境 (${running.length} 个)`;
  const status = $("#studio-rec-status");
  status.classList.toggle("recording", Boolean(rec.recording));
  status.textContent = rec.recording ? `正在录制，已记录 ${rec.step_count ?? state.studioSteps.length} 步` : "等待录制";
  renderStudioSteps();
}

function runActive(run) {
  return ["running", "queued", "pending"].includes(run?.status);
}

const verificationStates = {
  verified: { label: "已验证", color: "green" },
  needs_review: { label: "待复核", color: "amber" },
  failed: { label: "失败", color: "red" },
  cancelled: { label: "已取消", color: "amber" },
};

function verificationBadge(status, count) {
  if (!Object.hasOwn(verificationStates, status)) return "";
  const { label, color } = verificationStates[status];
  return `<span class="pill pill-${color}">${label}${count == null ? "" : " " + count}</span>`;
}

function verificationSummary(results) {
  // Execution success is not evidence that assertions passed.
  const counts = { verified: 0, needs_review: 0, failed: 0, cancelled: 0 };
  for (const { verification_status: status } of results) {
    if (Object.hasOwn(counts, status)) counts[status]++;
  }
  if (!Object.values(counts).some(Boolean)) return "";
  const badges = Object.entries(counts).filter(([status, count]) => status !== "cancelled" || count)
    .map(([status, count]) => verificationBadge(status, count));
  return `<div class="run-verification" aria-label="结果验证">${badges.join(" · ")}</div>`;
}

function runExportButtons(run) {
  return `<button class="btn btn-secondary btn-xs" data-export-run="${esc(run.id)}" data-format="csv">导出 CSV</button>
    <button class="btn btn-secondary btn-xs" data-export-run="${esc(run.id)}" data-format="json">导出 JSON</button>`;
}

async function exportRun(id, format) {
  if (!id || !["csv", "json"].includes(format)) throw new Error("运行 ID 或导出格式无效");
  const response = await workbenchApi(`/rpa/runs/${encodeURIComponent(id)}/export?format=${format}`, { rawResponse: true });
  const filename = `fpbrowser_run_${id.replace(/[^\w-]/g, "_")}.${format}`;
  if (await downloadOrSaveFile(filename, await response.blob())) toast(`已导出 ${format.toUpperCase()} 文件`);
}

function runSummary(run) {
  const results = Object.values(run.results || {});
  const total = run.profile_ids?.length || results.length;
  const passed = results.filter((r) => ["succeeded", "completed"].includes(r.status) || r.ok).length;
  const failed = results.filter((r) => r.status === "failed").length;
  const cancelled = results.filter((r) => r.status === "cancelled").length;
  const done = passed + failed + cancelled;
  const color = runActive(run) ? "accent" : ["succeeded", "completed"].includes(run.status) ? "green"
    : run.status === "failed" ? "red" : "amber";
  return `<div class="row-between">
      <b>${esc(run.workflow_name || run.workflow_id)}</b>
      <span class="pill pill-${color}">${esc(run.status)}</span>
      ${runActive(run) ? `<button class="btn btn-xs btn-danger-outline" data-cancel-run="${esc(run.id)}" data-trigger="${esc(run.trigger)}">取消任务</button>` : ""}
    </div>
    <div class="muted mono">${esc(run.id)} · ${esc(run.started_at)}</div>
    <progress max="${total || 1}" value="${done}"></progress>
    <div class="row-between"><span>已完成 ${done} / ${total}</span><span class="muted">成功 ${passed} · 失败 ${failed} · 取消 ${cancelled}</span></div>
    <div class="row-between mt-8">${verificationSummary(results)}<div class="actions-cell">${runExportButtons(run)}</div></div>`;
}

function showStudioRun(run) {
  state.studioRun = run;
  const box = $("#studio-live-run-box");
  box.classList.remove("hidden");
  box.innerHTML = runSummary(run);
  updateStudioControls();
}

const livePoll = studioPoll(2000, () => runActive(state.studioRun), async () => {
  const rid = state.studioRun.id;
  const { runs } = await api("/rpa/runs?limit=20");
  return runs.find((r) => r.id === rid) || api(`/rpa/runs/${encodeURIComponent(rid)}`);
}, showStudioRun, (err) => {
  if (err.status === 404) {
    state.studioRun = null;
    $("#studio-live-run-box").textContent = "任务记录已不存在";
    updateStudioControls();
    return;
  }
  $("#studio-live-run-box").textContent = `进度暂不可用，正在重试：${err.message}`;
});

function drawerOpen() {
  return !$("#modal-task-drawer").classList.contains("hidden");
}

function renderTasks({ runs }) {
  const list = $("#task-drawer-list");
  const expanded = new Set(Array.from(list.querySelectorAll("details[open]"), (d) => d.dataset.run));
  const names = new Map(state.allProfilesCache.map((p) => [p.id, p.name]));
  $("#task-drawer-status").textContent = `${runs.filter(runActive).length} 个进行中 · 最近 ${runs.length} 条 · 每 3 秒刷新`;
  list.innerHTML = runs.map((run) => {
    const details = Object.entries(run.results || {}).map(([id, item]) => {
      const metrics = [
        item.assertions_passed != null ? `断言通过 ${item.assertions_passed}` : "",
        item.ignored_errors != null ? `忽略错误 ${item.ignored_errors}` : "",
        item.extracted ? `提取 ${Object.keys(item.extracted).length} 项` : "",
      ].filter(Boolean).join(" · ");
      return `<div class="row-between"><span>${esc(names.get(id) || id)}</span>
        <span>${esc(item.status)} ${verificationBadge(item.verification_status)}</span></div>
        ${metrics ? `<div class="cell-sub">${esc(metrics)}</div>` : ""}`;
    }).join("");
    return `<article class="panel-soft">${runSummary(run)}
      ${details ? `<details data-run="${esc(run.id)}" ${expanded.has(run.id) ? "open" : ""}><summary>环境明细</summary>${details}</details>` : ""}
    </article>`;
  }).join("") || '<p class="empty-state muted">暂无运行任务</p>';
}

const taskPoll = studioPoll(3000, drawerOpen, () => api("/rpa/runs?limit=50"), renderTasks,
  (err) => { $("#task-drawer-status").textContent = `刷新失败：${err.message}`; });

async function cancelRun(rid, trigger) {
  if (trigger === "fast_cdp") {
    const { run } = await api(`/studio/runs/${encodeURIComponent(rid)}/cancel`, { method: "POST", body: {} });
    if (state.studioRun?.id === rid) {
      livePoll.stop();
      showStudioRun(run);
      if (runActive(run)) livePoll.start(false);
    }
  } else {
    await api(`/rpa/runs/${encodeURIComponent(rid)}/cancel`, { method: "POST" });
  }
  toast("已发送终止指令");
  if (drawerOpen()) taskPoll.start();
  await refreshAll();
}

// POST /studio/fast-run is the silent-aware route. Never retry an ambiguous write
// or send a silent request to the legacy endpoint, which would open on desktop.
async function submitStudioReplay(replay) {
  const studioBase = "/studio";
  const path = `${studioBase}/fast-run`;
  try {
    return await api(path, { method: "POST", body: replay });
  } catch (err) {
    if (!err.routeMissing) throw err;
    if (replay.silent) throw new Error("当前服务不支持静默回放，请更新本地服务");
    return api("/studio/fast-replay", { method: "POST", body: replay });
  }
}

const SIGNUP_FLOW_DEFAULTS = {
  otp: {
    pill: "自动分配住宅 IP · 自动接码回填",
    email: 'input[type="email"], input[name*="email" i], input[name*="mail" i]',
    user: "",
    pass: 'input[type="password"]',
    send: 'button[data-send-code], button[class*="code" i]',
    otp: 'input[autocomplete="one-time-code"], input[name*="code" i], input[name*="otp" i]',
    submit: 'button[type="submit"], input[type="submit"]',
    timeout: 60,
  },
  link: {
    pill: "自动分配住宅 IP · 自动激活确认链接",
    email: 'input[type="email"], input[name*="email" i], input[name*="mail" i]',
    user: "",
    pass: 'input[type="password"]',
    send: "",
    otp: "",
    submit: 'button[type="submit"], input[type="submit"]',
    timeout: 60,
  },
  direct: {
    pill: "自动分配住宅 IP · 表单强密码直提",
    email: 'input[type="email"], input[name*="email" i], input[name*="mail" i]',
    user: 'input[name*="user" i], input[name*="login" i]',
    pass: 'input[type="password"]',
    send: "",
    otp: "",
    submit: 'button[type="submit"], input[type="submit"]',
    timeout: 30,
  },
};

function signupEmailReadyProfiles() {
  return state.allProfilesCache.filter((p) => Boolean(p.has_email_api || p.email_api_url));
}

function signupTargets() {
  const mode = $("#signup-target-mode").value || "selected";
  if (mode === "selected") {
    return state.studioTargetIds.length ? state.studioTargetIds : [...state.selectedIds];
  }
  if (mode === "email_ready") {
    return signupEmailReadyProfiles().map((p) => p.id);
  }
  const group = $("#signup-target-group").value;
  return state.allProfilesCache.filter((p) => group && p.group_id === group).map((p) => p.id);
}

function applySignupFlowPreset(mode) {
  const cfg = SIGNUP_FLOW_DEFAULTS[mode] || SIGNUP_FLOW_DEFAULTS.otp;
  setText($("#signup-mode-pill"), cfg.pill);
  $("#signup-send-field").classList.toggle("hidden", mode !== "otp");
  $("#signup-otp-field").classList.toggle("hidden", mode !== "otp");
  const fields = [
    ["#signup-email-sel", cfg.email],
    ["#signup-user-sel", cfg.user],
    ["#signup-pass-sel", cfg.pass],
    ["#signup-send-sel", cfg.send],
    ["#signup-otp-sel", cfg.otp],
    ["#signup-submit-sel", cfg.submit],
  ];
  for (const [sel, val] of fields) {
    const el = $(sel);
    if (!el.dataset.dirty) el.value = val;
  }
  const timeoutEl = $("#signup-otp-timeout");
  if (!timeoutEl.dataset.dirty) timeoutEl.value = String(cfg.timeout);
}

function showSignupRun(run) {
  state.signupRun = run;
  if (run?.id) state.signupLastRunId = run.id;
  const box = $("#signup-run-status");
  if (!run) {
    setText(box, "尚未启动批量注册批次。");
    setDisabled($("#btn-signup-retry-failed"), true);
    return;
  }
  box.innerHTML = runSummary(run);
  const results = Object.values(run.results || {});
  const hasFailures = !runActive(run) && (
    ["failed", "partial"].includes(run.status) ||
    results.some((r) => r.status !== "succeeded" || ["failed", "needs_review"].includes(r.verification_status))
  );
  setDisabled($("#btn-signup-retry-failed"), !hasFailures);
}

const signupRunPoll = studioPoll(2000, () => runActive(state.signupRun), async () => {
  const rid = state.signupRun.id;
  const { runs } = await api("/rpa/runs?limit=20");
  return runs.find((r) => r.id === rid) || api(`/rpa/runs/${encodeURIComponent(rid)}`);
}, (run) => {
  showSignupRun(run);
  if (!runActive(run)) refreshAll();
}, (err) => {
  if (err.status === 404) {
    showSignupRun(null);
    return;
  }
  setText($("#signup-run-status"), `进度暂不可用，正在重试：${err.message}`);
});

function renderBatchSignup() {
  const emailReady = signupEmailReadyProfiles();
  const selCount = (state.studioTargetIds.length ? state.studioTargetIds : [...state.selectedIds]).length;
  const modes = $("#signup-target-mode").options;
  if (modes.length >= 2) {
    modes[0].textContent = `当前表格已勾选环境 (${selCount} 个)`;
    modes[1].textContent = `全部已配收信 API 环境 (${emailReady.length} 个)`;
  }
  studioOptions($("#signup-target-group"), '<option value="">选择目标分组…</option>' + state.groups.map((g) =>
    `<option value="${esc(g.id)}">${esc(g.name)} (${g.profile_count} 号)</option>`).join(""));
  $("#signup-target-group").classList.toggle("hidden", $("#signup-target-mode").value !== "group");
  const targets = signupTargets();
  setText($("#signup-target-hint"), targets.length > 200
    ? `已匹配 ${targets.length} 个环境，单批次最多 200 个，请按分组或勾选分批执行。`
    : `当前目标范围共 ${targets.length} 个环境`);
  setDisabled($("#btn-signup-check"), !targets.length || targets.length > 200);
  setDisabled($("#btn-signup-prepare"), !targets.length || targets.length > 200);
  setDisabled($("#btn-signup-run"), runActive(state.signupRun) || !targets.length || targets.length > 200);
  if (state.signupLastRunId) {
    const matched = state.rpaRuns.find((r) => r.id === state.signupLastRunId);
    if (matched) showSignupRun(matched);
  }
}

async function runSignupPrepare(applyChanges) {
  const profile_ids = signupTargets();
  if (!profile_ids.length) throw new Error("请先勾选环境或选择含环境的目标范围");
  if (profile_ids.length > 200) throw new Error("单次预检最多支持 200 个环境");
  const maxIpEl = $("#signup-max-per-ip");
  if (maxIpEl.reportValidity && !maxIpEl.reportValidity()) return;
  const max_per_ip = Math.max(1, Math.min(20, Number(maxIpEl.value) || 3));
  const res = await workbenchApi("/rpa/batch-signup/prepare", {
    method: "POST",
    body: {
      profile_ids,
      apply: Boolean(applyChanges),
      auto_bind_clean_proxy: $("#signup-auto-clean-ip").checked,
      generate_missing_password: $("#signup-gen-pass").checked,
      rotate_fingerprint: $("#signup-rotate-fp").checked,
      max_per_ip,
    },
  });
  const s = res.summary || {};
  const lines = [
    `环境总数 ${s.total ?? 0} · 已配邮箱 ${s.has_email_count ?? 0} · 已配收信 API ${s.has_email_api_count ?? 0}`,
    `纯净代理 ${s.clean_proxy_count ?? 0} · 待换或未绑代理 ${s.risky_or_missing_proxy_count ?? 0} · 缺省密码 ${s.missing_password_count ?? 0}`,
  ];
  if (applyChanges) {
    lines.push(`本次已自动绑定纯净 IP ${s.proxies_bound_count ?? 0} 个 · 生成强密码 ${s.passwords_generated_count ?? 0} 个 · 轮换指纹 ${s.fingerprints_rotated_count ?? 0} 个`);
    toast(`环境准备完成：换绑纯净 IP ${s.proxies_bound_count ?? 0} 个，生成密码 ${s.passwords_generated_count ?? 0} 个`);
    await refreshAll();
  }
  setText($("#signup-prep-summary"), lines.join(" | "));
  return res;
}

function buildSignupCompilePayload(runNow) {
  const signup_url = $("#signup-url").value.trim();
  if (!/^https?:\/\//i.test(signup_url)) throw new Error("请输入以 http:// 或 https:// 开头的注册页网址");
  const flow_mode = $("#signup-flow-mode").value || "otp";
  const email_selector = $("#signup-email-sel").value.trim();
  const username_selector = $("#signup-user-sel").value.trim();
  const password_selector = $("#signup-pass-sel").value.trim();
  const send_code_selector = $("#signup-send-sel").value.trim();
  const otp_selector = $("#signup-otp-sel").value.trim();
  const submit_selector = $("#signup-submit-sel").value.trim();
  const success_text = $("#signup-success-text").value.trim();
  const timeoutEl = $("#signup-otp-timeout");
  if (timeoutEl.reportValidity && !timeoutEl.reportValidity()) return null;
  if (!email_selector && !username_selector) throw new Error("邮箱选择器与用户名选择器至少填写一项");
  if (!password_selector) throw new Error("请填写密码输入框选择器");
  if (flow_mode === "otp" && !otp_selector) throw new Error("验证码回填模式下必须填写验证码输入框选择器");
  if (!submit_selector) throw new Error("请填写提交按钮选择器");

  const payload = {
    name: $("#signup-wf-name").value.trim() || "批量注册流水线",
    signup_url,
    flow_mode,
    email_selector,
    username_selector,
    password_selector,
    send_code_selector: flow_mode === "otp" ? send_code_selector : "",
    otp_selector: flow_mode === "otp" ? otp_selector : "",
    submit_selector,
    success_text,
    otp_timeout_s: Math.max(5, Math.min(300, Number(timeoutEl.value) || 60)),
    save_workflow: true,
    run_now: Boolean(runNow),
  };
  if (runNow) {
    const concEl = $("#signup-concurrency");
    if (concEl.reportValidity && !concEl.reportValidity()) return null;
    const profile_ids = signupTargets();
    if (!profile_ids.length) throw new Error("请先选择至少一个目标环境");
    if (profile_ids.length > 200) throw new Error("单次最多并发注册 200 个环境");
    payload.profile_ids = profile_ids;
    payload.concurrency = Math.max(1, Math.min(30, Number(concEl.value) || 4));
    payload.silent = $("#signup-silent").checked;
    payload.auto_stop = $("#signup-auto-stop").checked;
    payload.wait = false;
  }
  return payload;
}

async function submitBatchSignup(runNow) {
  const body = buildSignupCompilePayload(runNow);
  if (!body) return;
  const res = await workbenchApi("/rpa/batch-signup/compile", { method: "POST", body });
  if (runNow && res.run) {
    toast(`批量注册已启动 (${res.run.id}) · 共 ${body.profile_ids.length} 个环境`);
    showSignupRun(res.run);
    signupRunPoll.start(false);
  } else if (res.workflow) {
    toast(`已编译并保存工作流「${res.workflow.name}」(${res.steps?.length || 0} 步)`);
  }
  await refreshAll();
  return res;
}

async function retryFailedRun(runId) {
  if (!runId) throw new Error("暂无可重试的运行批次");
  const max_per_ip = Math.max(1, Math.min(20, Number($("#signup-max-per-ip")?.value) || 3));
  const res = await workbenchApi(`/rpa/runs/${encodeURIComponent(runId)}/retry-failed`, {
    method: "POST",
    body: {
      swap_clean_proxy: true,
      rotate_fingerprint: true,
      clear_cookies: true,
      stop_running: true,
      silent: $("#signup-silent")?.checked ?? true,
      auto_stop: $("#signup-auto-stop")?.checked ?? true,
      max_per_ip,
      wait: false,
    },
  });
  if (!res.retried_count) {
    toast("该批次没有失败或待复核的环境");
    return res;
  }
  toast(`已为 ${res.retried_count} 个失败环境换绑纯净 IP (${res.swapped_proxies} 个换绑) 并重新启动`);
  if (res.run) {
    showSignupRun(res.run);
    signupRunPoll.start(false);
  }
  await refreshAll();
  return res;
}

async function exportSignupAccounts() {
  const include_passwords = $("#signup-export-with-pass").checked;
  if (include_passwords && !confirm("导出的账本将包含明文密码，请妥善保管并勿上传公开仓库。确认导出？")) return;
  const targets = signupTargets();
  const body = {
    format: "csv",
    only_succeeded: $("#signup-only-succeeded").checked,
    include_passwords,
  };
  if (state.signupLastRunId) body.run_id = state.signupLastRunId;
  else if (targets.length) body.profile_ids = targets;
  const resp = await workbenchApi("/rpa/batch-signup/export-accounts", {
    method: "POST",
    rawResponse: true,
    body,
  });
  const blob = await resp.blob();
  if (include_passwords) {
    triggerDownload(blob, "fpbrowser_accounts_ledger.csv");
    toast("已导出账号账本 CSV");
  } else if (await downloadOrSaveFile("fpbrowser_accounts_ledger.csv", blob)) {
    toast("已导出账号账本 CSV");
  }
}

function initBatchSignup() {
  const tabs = $$("#rpa-sub-tabs [data-rpatab]");
  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => selectRpaTab(tab.dataset.rpatab));
    tab.addEventListener("keydown", (e) => {
      const idx = {
        ArrowLeft: (i + tabs.length - 1) % tabs.length,
        ArrowRight: (i + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[e.key];
      if (idx === undefined) return;
      e.preventDefault();
      tabs[idx].focus();
      selectRpaTab(tabs[idx].dataset.rpatab);
    });
  });
  for (const sel of [
    "#signup-email-sel", "#signup-user-sel", "#signup-pass-sel",
    "#signup-send-sel", "#signup-otp-sel", "#signup-submit-sel", "#signup-otp-timeout",
  ]) {
    $(sel).addEventListener("input", (e) => { e.target.dataset.dirty = "1"; });
  }
  $("#signup-flow-mode").addEventListener("change", (e) => applySignupFlowPreset(e.target.value));
  $("#signup-target-mode").addEventListener("change", renderBatchSignup);
  $("#signup-target-group").addEventListener("change", renderBatchSignup);
  onBusyClick("#btn-signup-check", () => runSignupPrepare(false));
  onBusyClick("#btn-signup-prepare", () => runSignupPrepare(true));
  onBusyClick("#btn-signup-save-wf", () => submitBatchSignup(false));
  onBusyClick("#btn-signup-run", () => submitBatchSignup(true));
  onBusyClick("#btn-signup-retry-failed", () => retryFailedRun(state.signupLastRunId));
  onBusyClick("#btn-signup-export", exportSignupAccounts);
  for (const parent of ["#signup-run-status"]) {
    onBusyRow(parent, "[data-export-run]", (d) => `export:${d.exportRun}:${d.format}`,
      (btn) => exportRun(btn.dataset.exportRun, btn.dataset.format));
    onBusyRow(parent, "[data-cancel-run]", (d) => `cancel:${d.cancelRun}`,
      (btn) => cancelRun(btn.dataset.cancelRun, btn.dataset.trigger));
  }
}

function initStudio() {
  $("#btn-open-studio").addEventListener("click", openStudio);
  $("#btn-task-drawer").addEventListener("click", () => {
    openModal("modal-task-drawer");
    $("#btn-task-drawer-refresh").focus();
    taskPoll.start();
  });
  $("#btn-task-drawer-refresh").addEventListener("click", () => taskPoll.start());
  for (const parent of ["#rpa-runs-tbody", "#task-drawer-list", "#studio-live-run-box"]) {
    onBusyRow(parent, "[data-export-run]", (d) => `export:${d.exportRun}:${d.format}`,
      (btn) => exportRun(btn.dataset.exportRun, btn.dataset.format));
  }
  for (const parent of ["#task-drawer-list", "#studio-live-run-box"]) {
    onBusyRow(parent, "[data-cancel-run]", (d) => `cancel:${d.cancelRun}`,
      (btn) => cancelRun(btn.dataset.cancelRun, btn.dataset.trigger));
  }
  onBusyClick("#btn-submit-batch-url", async () => {
    const input = $("#batch-open-url-input");
    const url = input.value.trim();
    if (!input.reportValidity()) return;
    if (!/^https?:\/\//.test(url) || url.length > 2048) return toast("请输入有效的 HTTP(S) 网址", "err");
    const profile_ids = [...state.selectedIds];
    if (!profile_ids.length) return toast("请先勾选环境", "err");
    const res = await api("/studio/batch-open-url", { method: "POST", body: { profile_ids, url } });
    closeModal("modal-batch-url");
    toast(`已打开 ${res.opened_count} 个 · 跳过已停止 ${res.skipped_stopped.length} 个 · 失败 ${res.failed.length} 个`, res.failed.length ? "err" : "ok");
  });
  onBusyClick("#btn-submit-batch-tags", async () => {
    const tags = (el) => [...new Set(el.value.split(/[,，]/).map((t) => t.trim()).filter(Boolean))];
    const add = tags($("#batch-tags-add")), remove = tags($("#batch-tags-remove"));
    if (!add.length && !remove.length) return toast("请填写要添加或移除的标签", "err");
    if (add.some((t) => remove.includes(t))) return toast("同一标签不能同时添加和移除", "err");
    const profile_ids = [...state.selectedIds];
    if (!profile_ids.length) return toast("请先勾选环境", "err");
    const { changed } = await api("/studio/profile-tags", { method: "POST", body: { profile_ids, add, remove } });
    toast(`已更新 ${changed} 个环境的标签`);
    closeModal("modal-batch-tags");
    await refreshAll();
  });
  onBusyClick("#btn-studio-rec-start", async () => {
    const profile_id = $("#studio-teach-profile").value;
    if (!profile_id) return toast("请选择录制环境", "err");
    recorderPoll.stop();
    updateStudioControls();
    const parameterize = $("#studio-param-vars").checked;
    try {
      state.studioRecorder = await api("/studio/recorder/start", { method: "POST", body: { profile_id, parameterize, auto_start: true } });
      state.studioSteps = state.studioRecorder.steps || [];
      state.studioVariables = {};
      $("#studio-load-wf").value = "";
      renderStudio();
      toast("录制已开始，请在所选窗口中操作");
    } finally { recorderPoll.start(!state.studioRecorder.recording); }
  });
  onBusyClick("#btn-studio-rec-stop", async () => {
    recorderPoll.stop();
    updateStudioControls();
    const name = $("#studio-wf-name").value.trim() || "录制工作流";
    try {
      const res = await api("/studio/recorder/stop", { method: "POST", body: { save_workflow: true, name } });
      state.studioRecorder = { recording: false };
      state.studioSteps = res.steps || [];
      renderStudio();
      toast(res.workflow ? `已保存「${res.workflow.name}」· ${state.studioSteps.length} 步` : "没有可保存的操作步骤");
      await refreshAll();
    } finally { if (state.studioRecorder.recording) recorderPoll.start(); }
  });
  $("#studio-load-wf").addEventListener("change", (e) => {
    const wf = state.rpaWorkflows.find((w) => w.id === e.target.value);
    if (!wf) return;
    state.studioSteps = [...wf.steps];
    state.studioVariables = wf.variables || {};
    $("#studio-wf-name").value = wf.name;
    renderStudioSteps();
  });
  $("#studio-steps-list").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-studio-del-step]");
    if (!btn || state.studioRecorder.recording) return;
    state.studioSteps.splice(Number(btn.dataset.studioDelStep), 1);
    $("#studio-load-wf").value = "";
    renderStudioSteps();
  });
  $("#btn-studio-clear-steps").addEventListener("click", () => {
    state.studioSteps = [];
    state.studioVariables = {};
    $("#studio-load-wf").value = "";
    renderStudioSteps();
  });
  $("#studio-target-mode").addEventListener("change", updateStudioControls);
  $("#studio-target-group").addEventListener("change", updateStudioControls);
  $("#studio-teach-profile").addEventListener("change", (event) => {
    const target = state.allProfilesCache.find((p) => p.id === event.target.value);
    event.target.dataset.chosen = target && !target.running ? target.id : "";
    updateStudioControls();
  });
  onBusyClick("#btn-studio-fast-run", async () => {
    const input = $("#studio-concurrency");
    if (!input.reportValidity()) return;
    const profile_ids = studioTargets();
    // Send the previewed steps, not workflow_id: a saved ID overrides edits.
    const replay = {
      profile_ids, steps: state.studioSteps, variables: state.studioVariables,
      name: $("#studio-wf-name").value.trim() || "批量回放", concurrency: input.valueAsNumber,
      auto_start: $("#studio-auto-start").checked, auto_stop: $("#studio-auto-stop").checked, wait: false,
      silent: $("#studio-silent-run").checked,
    };
    const { run } = await submitStudioReplay(replay);
    toast(`回放任务已提交 · ${run.id}`);
    showStudioRun(run);
    livePoll.start(false);
  });
  function syncStudioVisibility() {
    if (uiHidden()) {
      aiPoll.stop();
      recorderPoll.stop();
      livePoll.stop();
      signupRunPoll.stop();
      taskPoll.stop();
    } else {
      if (aiExploring()) aiPoll.start();
      if (state.studioRecorder.recording || state.view === "rpa") recorderPoll.start();
      if (runActive(state.studioRun)) livePoll.start();
      if (runActive(state.signupRun)) signupRunPoll.start();
      if (drawerOpen()) taskPoll.start();
    }
  }
  document.addEventListener("visibilitychange", syncStudioVisibility);
  document.addEventListener("fp-host-visibility", syncStudioVisibility);
}

function switchView(view) {
  const leavingProfiles = state.view === "profiles" && view !== "profiles" && state.sysInfo !== null;
  state.view = view;
  $$(".nav-item").forEach((n) => {
    const active = n.dataset.view === view;
    n.classList.toggle("active", active);
    if (active) {
      n.setAttribute("aria-current", "page");
      setText($("#workspace-title"), n.querySelector(".nav-label").textContent);
    } else n.removeAttribute("aria-current");
  });
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${view}`));
  if (view === "ai") refreshAiStatus();
  if (view === "rpa") {
    renderStudio();
    renderBatchSignup();
    if (!state.studioRecorder.recording) recorderPoll.start();
  }
  if (leavingProfiles) refreshAll();
  else if (view === "sync") refreshSyncAndMonitors();
  else if (view === "settings") refreshAuditLogs();
}

function initEvents() {
  initDesktopControls();
  initTablePreferences();
  initWindowSwitcher();
  initScreenWall();
  initCommandPalette();
  initBatchSignup();
  initStudio();
  initAiDesk();
  // Sidebar navigation
  $$(".nav-item").forEach((btn) => btn.addEventListener("click", () => switchView(btn.dataset.view)));

  // Global copy-text delegation
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-copy-text]");
    if (btn) copyText(btn.dataset.copyText);
  });

  // ESC closes topmost open modal; backdrop click closes modal
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.isComposing) return;
    const openModals = $$(".modal-backdrop:not(.hidden)");
    if (!openModals.length) return;
    const top = openModals[openModals.length - 1];
    if (top.id === "modal-screen-wall" && wallZoomCard) return closeWallZoom();
    closeModal(top.id);
    if (top.id === "modal-input" && _inputResolve) {
      const fn = _inputResolve; _inputResolve = null; fn(null);
    }
  });
  $$(".modal-backdrop").forEach((bd) => {
    bd.addEventListener("click", (e) => {
      if (e.target !== bd) return;
      closeModal(bd.id);
      if (bd.id === "modal-input" && _inputResolve) {
        const fn = _inputResolve; _inputResolve = null; fn(null);
      }
    });
  });

  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    $("#btn-theme").innerHTML = theme === "dark" ? icon("sun") + "浅色模式" : icon("moon") + "深色模式";
  }
  setTheme(localStorage.getItem("fp_theme") === "dark" ? "dark" : "light");
  $("#btn-theme").addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    setTheme(next);
    localStorage.setItem("fp_theme", next);
  });

  // Reusable modal confirm/cancel
  $("#mi-confirm").addEventListener("click", () => {
    const isSel = !$("#mi-select-wrap").classList.contains("hidden");
    const val = isSel ? $("#mi-select").value : $("#mi-text").value;
    closeModal("modal-input");
    if (_inputResolve) { const fn = _inputResolve; _inputResolve = null; fn(val); }
  });
  $("#mi-text").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#mi-confirm").click(); });

  // Engine Manager modal
  $("#btn-open-engine-modal").addEventListener("click", () => openModal("modal-engine"));
  onBusyClick("#btn-inst-chrome", () => triggerEngineInstall("chromium"));
  onBusyClick("#btn-inst-mihomo", () => triggerEngineInstall("mihomo"));

  // Topbar actions
  $("#btn-arrange-grid").addEventListener("click", async () => {
    try {
      const res = await api("/profiles/arrange", { method: "POST", body: { mode: "grid" } });
      toast(res.arranged > 0 ? `已宫格排列 ${res.arranged} 个指纹窗口` : "当前无可见的运行中窗口可排列");
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-token").addEventListener("click", async () => {
    const t = await openInputDialog({
      title: "设置 Local API Token",
      label: "Bearer Token（未开启鉴权请留空）",
      value: state.apiToken,
      secret: true,
      placeholder: "留空表示无鉴权",
    });
    if (t !== null) {
      state.apiToken = t.trim();
      localStorage.setItem("fp_api_token", state.apiToken);
      refreshAll();
    }
  });
  $("#btn-refresh").addEventListener("click", refreshAll);
  onBusyClick("#btn-trim-memory", async () => {
    const res = await api("/system/trim-memory", { method: "POST", body: {} });
    toast(`已回收后台窗口内存：释放 ${res.freed_ws_mb} MB（跳过活跃窗口 ${res.skipped_active} 个）`);
    await refreshAll();
  });
  onBusyClick("#btn-hibernate-reclaim", async () => {
    const res = await workbenchApi("/hibernation/reclaim", {
      method: "POST",
      body: { max_resident: 1, idle_minutes: 0.2, force_over_cap: true },
    });
    toast(res.hibernated_count > 0
      ? `已休眠换出 ${res.hibernated_count} 个闲置窗口，释放 ${res.freed_rss_mb} MB 物理内存（标签快照已保存）`
      : `当前无满足条件的闲置窗口可休眠（受保护活跃窗口 ${res.protected?.length || 0} 个）`);
    await refreshAll();
  });
  onBusyClick("#btn-stop-all", async () => {
    if (!confirm("关闭全部运行中的浏览器窗口？")) return;
    try {
      const res = await api("/profiles/stop-all", { method: "POST" });
      toast(`已关闭 ${res.stopped_count} 个窗口`);
      refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });

  // Close buttons
  $$("[data-close]").forEach((b) => b.addEventListener("click", () => {
    closeModal(b.dataset.close);
    if (b.dataset.close === "modal-input" && _inputResolve) {
      const fn = _inputResolve; _inputResolve = null; fn(null);
    }
  }));

  // ----- VIEW 1: Profiles -----
  for (const banner of $$(".sharing-notice")) {
    banner.querySelector("button").addEventListener("click", () => banner.classList.add("hidden"));
  }
  $("#profile-group-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-gid]");
    if (!btn) return;
    state.activeGroup = btn.dataset.gid;
    $("#profile-group-tabs").hidePopover();
    state.page = 1;
    refreshAll();
  });

  let searchTimer;
  $("#profile-quick-pills").addEventListener("click", (e) => {
    const button = e.target.closest("[data-status], #btn-reset-filters");
    if (!button) return;
    if (button.id === "btn-reset-filters") {
      clearTimeout(searchTimer);
      state.activeGroup = "all";
      state.search = state.tagFilter = state.statusFilter = state.networkFilter = state.healthFilter = "";
      $("#profile-search").value = $("#profile-tag-filter").value = $("#profile-health-filter").value = "";
    } else if ("status" in button.dataset) {
      state.statusFilter = button.dataset.status;
    }
    $("#filter-status").value = state.statusFilter;
    state.page = 1;
    refreshAll();
  });
  $("#profile-search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => { state.search = e.target.value; state.page = 1; refreshAll(); }, 200);
  });
  $("#profile-network-filter").addEventListener("change", (e) => {
    state.networkFilter = e.target.value;
    state.page = 1;
    refreshAll();
  });
  $("#profile-health-filter").addEventListener("change", (e) => {
    state.healthFilter = e.target.value;
    state.page = 1;
    refreshAll();
  });
  $("#profile-tag-filter").addEventListener("change", (e) => {
    state.tagFilter = e.target.value;
    state.page = 1;
    refreshAll();
  });
  $("#filter-status").addEventListener("change", (e) => {
    state.statusFilter = e.target.value;
    state.page = 1;
    refreshAll();
  });

  // Pagination events
  $("#filter-page-size").addEventListener("change", (e) => {
    state.pageSize = Number(e.target.value) || 50;
    state.page = 1;
    refreshAll();
  });
  $("#btn-page-first").addEventListener("click", () => { state.page = 1; refreshAll(); });
  $("#btn-page-prev").addEventListener("click", () => { if (state.page > 1) { state.page -= 1; refreshAll(); } });
  $("#btn-page-next").addEventListener("click", () => {
    const maxP = Math.max(1, Math.ceil((state.totalProfiles || 0) / state.pageSize));
    if (state.page < maxP) { state.page += 1; refreshAll(); }
  });
  $("#btn-page-last").addEventListener("click", () => {
    state.page = Math.max(1, Math.ceil((state.totalProfiles || 0) / state.pageSize));
    refreshAll();
  });

  $("#profile-batch-bar [data-clear-selection]").addEventListener("click", () => {
    state.selectedIds.clear();
    renderProfiles();
    $("#check-all-profiles").focus({ preventScroll: true });
  });

  // Check all
  $("#check-all-profiles").addEventListener("change", (e) => {
    state.selectedIds.clear();
    if (e.target.checked) state.profiles.forEach((p) => state.selectedIds.add(p.id));
    $$("#profiles-tbody .row-check").forEach((box) => { box.checked = e.target.checked; });
    updateProfileSelection();
  });

  // Profile table actions & row checkbox & TOTP
  $("#profiles-tbody").addEventListener("click", async (e) => {
    const remark = e.target.closest(".quick-remark");
    if (remark) return editRemark(remark);
    const chk = e.target.closest(".row-check");
    if (chk) {
      if (chk.checked) state.selectedIds.add(chk.dataset.id);
      else state.selectedIds.delete(chk.dataset.id);
      updateProfileSelection();
      if (chk.checked) chk.scrollIntoView({ block: "nearest", inline: "nearest" });
      return;
    }
  });
  async function handleProfileAction(btn) {
    const id = btn.dataset.id;
    const act = btn.dataset.act;
    try {
      if (act === "focus") {
        return focusWindow(id);
      } else if (act === "copy-info") {
        const profile = state.profiles.find((p) => p.id === id);
        if (profile) await copyText(profileSummary(profile), "已复制环境信息");
        return;
      } else if (act === "self-check") {
        await showSelfCheck(id);
        return;
      } else if (act === "folder") {
        await openLocalFolder("profile", id);
        return;
      } else if (act === "set-health") {
        return await setProfileHealth([id]);
      } else if (act === "fetch-otp") {
        return copyProfileOtp(id);
      } else if (act === "totp") {
        const res = await api(`/profiles/${encodeURIComponent(id)}/totp`);
        const expires = Date.now() + 1000 * (res.remaining_s ?? res.remaining_seconds ?? 30);
        if (await copyText(res.code, "2FA 动态码已复制，请在倒计时结束前使用")) {
          showCodeCountdown(btn, expires);
        }
        return;
      } else if (act === "open-url") {
        const prof = state.profiles.find((p) => p.id === id);
        const targetUrl = resolveProfilePrimaryUrl(prof);
        if (!targetUrl) return toast("该环境未配置网址或备注链接", "err");
        if (!prof?.running) {
          const info = await startProfile(id, false);
          notifyLaunch(info, "环境已启动并直达目标链接");
        } else {
          await api(`/profiles/${encodeURIComponent(id)}/action`, {
            method: "POST",
            body: { action: "open_tab_stealth", url: targetUrl },
          });
          toast("已在指纹窗口新标签页无痕打开目标链接");
        }
      } else if (act === "start" || act === "start-silent") {
        if (act === "start") btn.textContent = "启动中...";
        const info = await startProfile(id, act === "start-silent");
        notifyLaunch(info, "环境已启动");
      } else if (act === "wake") {
        btn.textContent = "唤醒中...";
        const info = await workbenchApi(`/profiles/${encodeURIComponent(id)}/wake`, { method: "POST", body: { silent: false } });
        notifyLaunch(info, `环境已唤醒，恢复 ${(info.restored_tabs || []).length} 个保存标签`);
      } else if (act === "hibernate") {
        const res = await workbenchApi(`/profiles/${encodeURIComponent(id)}/hibernate`, { method: "POST", body: { reason: "manual" } });
        if (res.hibernated) {
          toast(`已休眠并保存 ${res.record?.tab_count || 0} 个网页标签（释放 ${res.freed_rss_mb || 0} MB）`);
        } else {
          toast(`当前窗口处于活跃保护状态 (${res.protected_reason || res.reason || "protected"})`, "err");
        }
      } else if (act === "pin-resident") {
        const cur = Boolean(state.hibernation.flagsById.get(id)?.pinned_resident);
        await workbenchApi(`/profiles/${encodeURIComponent(id)}/runtime-flags`, {
          method: "POST",
          body: { pinned_resident: !cur },
        });
        toast(!cur ? "已设为常驻窗口（自动休眠豁免）" : "已取消常驻锁定");
      } else if (act === "preflight") {
        switchView("ai");
        await selectAiTab("commerce");
        await selectXhsStage("warmup");
        $("#xhs-pf-profile").value = id;
        await runXhsPreflight(false);
        return;
      } else if (act === "show-win" || act === "hide-win") {
        await setWindowVisibility(act === "show-win", id);
      } else if (act === "stop") {
        await api(`/profiles/${encodeURIComponent(id)}/stop`, { method: "POST" });
        toast("环境已关闭");
      } else if (act === "debug") {
        switchView("ai");
        selectAiTab("localapi");
        await refreshAll();
        $("#debug-profile-select").value = id;
        $("#debug-profile-select").scrollIntoView({ block: "center" });
        refreshDebugScreenshot();
        return;
      } else if (act === "edit") {
        const prof = state.profiles.find((p) => p.id === id);
        if (prof) populateSelectsInEditor(prof);
        return;
      } else if (act === "clone") {
        await api(`/profiles/${encodeURIComponent(id)}/clone`, { method: "POST", body: { count: 1, new_seed: true } });
        toast("已克隆新环境（已分配全新指纹种子）");
      } else if (act === "cache") {
        openCacheDialog([id]);
        return;
      } else if (act === "explain") {
        const report = await api(`/profiles/${encodeURIComponent(id)}/explain`);
        $("#profile-explanation").textContent = JSON.stringify(report, null, 2);
        openModal("modal-explain");
        return;
      } else if (act === "new-fp") {
        if (state.profiles.find((p) => p.id === id)?.running) {
          return toast("请先关闭窗口再更换指纹", "err");
        }
        const { updated } = await api("/profiles/batch/new-fingerprint", { method: "POST", body: { ids: [id] } });
        const changed = updated.find((p) => p.profile_id === id);
        if (changed?.seed) toast(`已更新指纹种子：${seedTag(changed.seed)}`);
        else toast("未更新指纹种子，请刷新后确认环境状态", "err");
      } else if (act === "cookies") {
        const prof = state.profiles.find((p) => p.id === id);
        $("#ck-profile-id").value = id;
        $("#ck-domain").value = prof?.site_url ? `.${prof.site_url.replace(/^https?:\/\//, "").split("/")[0]}` : "";
        $("#ck-text").value = "";
        $("#modal-cookies-title").textContent = `Cookie 管理 · ${prof?.name || id}`;
        openModal("modal-cookies");
        return;
      } else if (act === "trash") {
        await api(`/profiles/${encodeURIComponent(id)}?permanent=false`, { method: "DELETE" });
        if (state.selectedIds.delete(id)) renderProfiles();
        toast("已移入回收站");
      }
      if (["stop", "show-win", "hide-win"].includes(act) && screenWallOpen()) refreshScreenWall();
      await refreshAll();
    } catch (err) {
      toast(err.message, "err");
      await refreshAll();
    }
  }
  for (const parent of ["#profiles-tbody", "#running-windows-list", "#wall-grid", "#wall-zoom-panel"]) {
    onBusyRow(parent, "[data-act]", (d) => `profile:${d.id}`, handleProfileAction);
  }

  // Batch toolbar
  onBusyRow("#profile-batch-bar", "[data-batch]", (d) => "batch", async (btn) => {
    const ids = [...state.selectedIds];
    if (!ids.length) return toast("请先勾选至少一个环境", "err");
    const op = btn.dataset.batch;
    try {
      if (op === "open-url") {
        openModal("modal-batch-url");
        $("#batch-open-url-input").focus();
        return;
      } else if (op === "tags") {
        $("#batch-tags-add").value = $("#batch-tags-remove").value = "";
        openModal("modal-batch-tags");
        $("#batch-tags-add").focus();
        return;
      } else if (op === "health") {
        return await setProfileHealth(ids);
      } else if (op === "signup") {
        state.studioTargetIds = ids;
        $("#signup-target-mode").value = "selected";
        openBatchSignup(true);
        return;
      } else if (op === "replay") {
        state.studioTargetIds = ids;
        $("#studio-target-mode").value = "selected";
        openStudio();
        return;
      } else if (op === "start" || op === "start-silent") {
        toast(`正在启动 ${ids.length} 个环境...`);
        const { results } = await startProfiles(ids, op === "start-silent");
        const warnings = results.filter((r) => r.data?.proxy_warning);
        const failed = results.filter((r) => !r.ok).length;
        warnings.slice(0, 3).forEach((r) => notifyLaunch(r.data));
        toast(`批量启动完成：${failed} 个失败，${warnings.length} 个代理异常`, failed || warnings.length ? "err" : "ok");
      } else if (op === "show-win" || op === "hide-win") {
        await setWindowVisibility(op === "show-win", null, ids);
      } else if (op === "stop") {
        const { results } = await api("/profiles/batch/stop", { method: "POST", body: { ids } });
        toast(`已关闭 ${results.filter((r) => r.stopped).length} 个环境`);
      } else if (op === "fingerprint") {
        if (state.profiles.some((p) => p.running && state.selectedIds.has(p.id))) {
          return toast("选中项包含运行中的环境，请先关闭窗口再更换指纹", "err");
        }
        const { updated } = await api("/profiles/batch/new-fingerprint", { method: "POST", body: { ids } });
        toast(`已更新 ${updated.length} / ${ids.length} 个环境的指纹种子`, updated.length === ids.length ? "ok" : "err");
      } else if (op === "grid") {
        const res = await api("/window-layout/arrange", { method: "POST", body: { mode: "grid", profile_ids: ids } });
        toast(`已排列选中的 ${res.arranged ?? 0} 个运行窗口`);
        return;
      } else if (op === "move") {
        const gid = await openInputDialog({
          title: `批量移动 ${ids.length} 个环境到分组`,
          label: "选择目标分组",
          value: "default",
          options: state.groups.map((g) => ({ value: g.id, label: `${g.name} (${g.profile_count})` })),
        });
        if (!gid) return;
        await api("/profiles/batch/move-group", { method: "POST", body: { ids, group_id: gid.trim() } });
        toast("已批量移动分组");
      } else if (op === "cache") {
        openCacheDialog(ids);
        return;
      } else if (op === "bundle") {
        openBundleModal();
        return;
      } else if (op === "delete") {
        if (!confirm(`确认将选中的 ${ids.length} 个环境移入回收站？`)) return;
        await api("/profiles/batch/delete", { method: "POST", body: { ids, permanent: false } });
        for (const id of ids) state.selectedIds.delete(id);
        renderProfiles();
        toast("已移入回收站");
      }
      await refreshAll();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // CSV / JSON Transfer modal
  $("#btn-transfer-profiles").addEventListener("click", () => {
    $("#tr-import-group").innerHTML = state.groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("");
    $("#tr-export-secrets").checked = false;
    $("#tr-import-file").value = "";
    $("#tr-import-text").value = "";
    openModal("modal-transfer");
  });
  $("#btn-dl-csv-tpl").addEventListener("click", async () => {
    try {
      const resp = await api("/transfer/profiles/template.csv", { rawResponse: true });
      const blob = await resp.blob();
      await downloadOrSaveFile("fpbrowser_profiles_template.csv", blob);
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-do-export-profiles").addEventListener("click", async () => {
    const fmt = $("#tr-export-fmt").value;
    const scope = $("#tr-export-scope").value;
    const includeSecrets = $("#tr-export-secrets").checked;
    const qs = new URLSearchParams({ format: fmt, include_secrets: String(includeSecrets) });
    if (scope === "selected") {
      const ids = [...state.selectedIds];
      if (!ids.length) return toast("当前未勾选任何环境", "err");
      qs.set("ids", ids.join(","));
    }
    try {
      const resp = await api(`/transfer/profiles/export?${qs.toString()}`, { rawResponse: true });
      const blob = await resp.blob();
      const filename = `fpbrowser_profiles.${fmt}`;
      if (includeSecrets) {
        triggerDownload(blob, filename);
      } else if (!await downloadOrSaveFile(filename, fmt === "json" ? await blob.text() : blob)) {
        return;
      }
      toast(`已导出 ${fmt.toUpperCase()} 文件`);
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyClick("#btn-do-import-profiles", async () => {
    const file = $("#tr-import-file").files?.[0];
    const fmt = $("#tr-import-fmt").value;
    const groupId = $("#tr-import-group").value || "default";
    const preserveId = $("#tr-import-preserve").checked;
    const overwrite = $("#tr-import-overwrite").checked;
    try {
      let res;
      if (file) {
        const fd = new FormData();
        fd.append("file", file);
        fd.append("format", file.name.toLowerCase().endsWith(".json") ? "json" : "csv");
        fd.append("group_id", groupId);
        fd.append("preserve_id", String(preserveId));
        fd.append("overwrite", String(overwrite));
        res = await api("/transfer/profiles/import", { method: "POST", body: fd });
      } else {
        const text = $("#tr-import-text").value.trim();
        if (!text) return toast("请选择文件或粘贴 CSV/JSON 内容", "err");
        res = await api("/transfer/profiles/import", {
          method: "POST",
          body: { format: fmt, text, group_id: groupId, preserve_id: preserveId, overwrite },
        });
      }
      const errors = res.errors || [];
      toast(`导入 ${res.imported ?? 0} 条，失败 ${errors.length} 条` +
        (errors.length ? `：${errors[0].error}` : ""), errors.length ? "err" : "ok");
      if (!res.imported && errors.length) return;
      closeModal("modal-transfer");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });

  // ZIP Bundle Migration modal
  function openBundleModal() {
    const selCount = state.selectedIds.size;
    $("#bundle-export-hint").textContent = selCount > 0
      ? `已勾选 ${selCount} 个环境，将打包导出为 .zip 迁移包。`
      : `当前未勾选环境，将打包当前页全部 ${state.profiles.length} 个环境。`;
    $("#bd-import-group").innerHTML = `<option value="">保持迁移包内原分组</option>` +
      state.groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("");
    $("#bd-export-storage").checked = false;
    $("#bd-import-file").value = "";
    $("#bd-import-path").value = "";
    $("#bd-export-pass").value = "";
    $("#bd-import-pass").value = "";
    openModal("modal-bundle");
  }
  $("#btn-transfer-bundle").addEventListener("click", openBundleModal);
  onBusyClick("#btn-do-bundle-export", async () => {
    const ids = state.selectedIds.size > 0 ? [...state.selectedIds] : state.profiles.map((p) => p.id);
    if (!ids.length) return toast("没有可导出的环境", "err");
    try {
      toast(`正在打包 ${ids.length} 个环境...`);
      const resp = await api("/transfer/bundle/export", {
        method: "POST",
        rawResponse: true,
        body: {
          profile_ids: ids,
          include_storage: $("#bd-export-storage").checked,
          portable: $("#bd-export-portable").checked,
          password: $("#bd-export-pass").value || null,
        },
      });
      const blob = await resp.blob();
      triggerDownload(blob, `fpbrowser_bundle_${ids.length}p.zip`);
      toast(`已导出 ${ids.length} 个环境的 .zip 迁移包`);
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyClick("#btn-do-bundle-import", async () => {
    const file = $("#bd-import-file").files?.[0];
    const zipPath = $("#bd-import-path").value.trim();
    const password = $("#bd-import-pass").value || "";
    const groupId = $("#bd-import-group").value || "";
    const preserveId = $("#bd-import-preserve").checked;
    const overwrite = $("#bd-import-overwrite").checked;
    try {
      let res;
      if (file) {
        const fd = new FormData();
        fd.append("file", file);
        if (password) fd.append("password", password);
        if (groupId) fd.append("group_id", groupId);
        fd.append("preserve_id", String(preserveId));
        fd.append("overwrite", String(overwrite));
        res = await api("/transfer/bundle/import", { method: "POST", body: fd });
      } else if (zipPath) {
        res = await api("/transfer/bundle/import", {
          method: "POST",
          body: { zip_path: zipPath, password: password || null, group_id: groupId || null, preserve_id: preserveId, overwrite },
        });
      } else {
        return toast("请选择 .zip 文件或填写本机路径", "err");
      }
      toast(`迁移包导入完成：${res.imported ?? 0} 个环境，${res.restored_files ?? 0} 个文件`);
      closeModal("modal-bundle");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });

  // Freeze the confirmed scope; never reuse the previous dialog's data categories.
  let cacheIds = [];
  function openCacheDialog(ids) {
    cacheIds = [...ids];
    $("#cache-title").textContent = `清理 ${ids.length} 个环境的本地数据`;
    $$(".cache-type").forEach((c) => { c.checked = c.value === "cache"; });
    openModal("modal-cache");
  }
  onBusyClick("#btn-do-clear-cache", async () => {
    const ids = cacheIds;
    const types = $$(".cache-type:checked").map((c) => c.value);
    if (!types.length) return toast("至少勾选一项数据类型", "err");
    try {
      await api("/profiles/batch/clear-cache", { method: "POST", body: { ids, types } });
      closeModal("modal-cache");
      toast(`已清理 ${ids.length} 个环境的本地缓存`);
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });

  // Profile editor modal wiring
  $("#btn-new-profile").addEventListener("click", () => populateSelectsInEditor(null));
  $$("#editor-tabs .sub-tab").forEach((b) => b.addEventListener("click", () => switchEditorTab(b.dataset.etab)));
  $$('input[name="pmode"]').forEach((r) => r.addEventListener("change", () => syncProxyModeBoxes(r.value)));
  $("#pf-clash-sub").addEventListener("change", () => fillClashNodes());
  $("#pf-clash-node").addEventListener("change", () => {
    if ($("#pf-clash-node").value) $("#pf-clash-filter").value = "";
  });
  $("#pf-clash-filter").addEventListener("input", () => {
    if ($("#pf-clash-filter").value.trim()) $("#pf-clash-node").value = "";
  });
  $("#btn-fill-local-proxy").addEventListener("click", () => {
    $('input[name="pmode"][value="custom"]').checked = true;
    syncProxyModeBoxes("custom");
    $("#pf-proxy").value = "http://127.0.0.1:1080";
    $("#inline-proxy-result").textContent = "请确认本机代理已在 1080 端口运行。检测通过后保存，重开环境生效。";
  });
  $$(".fp-watch").forEach((el) => el.addEventListener("change", scheduleFpPreview));
  $("#pf-geoip").addEventListener("change", scheduleFpPreview);
  $("#pf-seed").addEventListener("input", scheduleFpPreview);
  $("#pf-kernel-id").addEventListener("change", scheduleFpPreview);
  for (const button of [$("#btn-random-seed"), $("#btn-fp-refresh")]) {
    button.addEventListener("click", () => {
      $("#pf-seed").value = draftSeed();
      scheduleFpPreview();
    });
  }
  onBusyClick("#btn-save-profile", saveProfile);
  onBusyClick("#btn-check-inline-proxy", async () => {
    const url = $("#pf-proxy").value.trim();
    if (!url) return toast("请先输入代理地址", "err");
    const box = $("#inline-proxy-result");
    box.innerHTML = `<span class="muted">正在检测代理连通性与出口 IP...</span>`;
    try {
      const res = await api("/proxies/check", { method: "POST", body: { proxy_url: url } });
      box.innerHTML = res.ok
        ? `<span class="pill pill-green">可用 · 出口 IP ${esc(res.exit_ip)} · ${res.latency_ms}ms · ${esc(res.timezone || "")} (${esc(res.locale || "")})</span>`
        : `<span class="pill pill-red">不可用: ${esc(res.error || "连接失败")}</span>`;
    } catch (err) {
      box.innerHTML = `<span class="pill pill-red">${esc(err.message)}</span>`;
    }
  });
  onBusyClick("#btn-check-dynamic-proxy", async () => {
    const extractUrl = $("#pf-dynamic-proxy-url").value.trim();
    if (!extractUrl) return toast("请先输入动态代理提取 API URL", "err");
    const box = $("#dynamic-proxy-result");
    box.innerHTML = `<span class="muted">正在请求动态代理接口测试解析...</span>`;
    try {
      const res = await api("/proxies/extract-preview", { method: "POST", body: { extract_url: extractUrl, default_type: "socks5" } });
      box.innerHTML = `<span class="pill pill-green">提取成功: ${esc(res.proxy_url || `${res.host}:${res.port}`)}</span>`;
    } catch (err) {
      box.innerHTML = `<span class="pill pill-red">提取失败: ${esc(err.message)}</span>`;
    }
  });

  // Batch create modal
  $("#btn-batch-create").addEventListener("click", () => {
    $("#bc-group").innerHTML = state.groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("");
    openModal("modal-batch-create");
  });
  onBusyClick("#btn-do-batch-create", async () => {
    try {
      const body = {
        prefix: $("#bc-prefix").value.trim() || "Env",
        count: Number($("#bc-count").value) || 5,
        group_id: $("#bc-group").value || "default",
        platform: $("#bc-platform").value,
        clash_filter: $("#bc-clash-filter").value.trim() || null,
        locale: $("#bc-locale").value.trim() || null,
        geoip: $("#bc-geoip").checked,
        auto_rotate_fingerprint: Boolean($("#bc-auto-rotate-fp")?.checked),
        headless: $("#bc-headless").checked,
      };
      const res = await api("/profiles/batch/create", { method: "POST", body });
      closeModal("modal-batch-create");
      toast(`已批量创建 ${res.created} 个独立指纹环境`);
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });

  // Cookies modal (Multi-format export + download + import)
  async function loadCookiesForExport() {
    const pid = $("#ck-profile-id").value;
    const fmt = $("#ck-export-format").value || "json";
    try {
      const res = await api(`/profiles/${encodeURIComponent(pid)}/cookies/export`, {
        method: "POST",
        body: { format: fmt },
      });
      $("#ck-text").value = res.text || "";
      toast(`已读取 ${res.count ?? 0} 条 Cookie (${fmt.toUpperCase()})`);
      return res;
    } catch (_err) {
      // Fallback to legacy get_cookies action
      const res = await api(`/profiles/${encodeURIComponent(pid)}/action`, {
        method: "POST",
        body: { action: "get_cookies" },
      });
      const text = JSON.stringify(res.data.cookies, null, 2);
      $("#ck-text").value = text;
      toast(`已读取 ${res.data.cookies.length} 条 Cookie`);
      return { text, count: res.data.cookies.length, format: "json" };
    }
  }
  $("#btn-ck-export").addEventListener("click", () => { loadCookiesForExport().catch((err) => toast(err.message, "err")); });
  $("#btn-ck-download").addEventListener("click", async () => {
    const pid = $("#ck-profile-id").value;
    const fmt = $("#ck-export-format").value || "json";
    try {
      let text = $("#ck-text").value.trim();
      if (!text) {
        const res = await loadCookiesForExport();
        text = res.text || "";
      }
      const ext = fmt === "json" ? "json" : "txt";
      triggerDownload(text, `cookies_${pid}.${ext}`, "text/plain;charset=utf-8");
      toast("已下载 Cookie 文件");
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-ck-import").addEventListener("click", async () => {
    const pid = $("#ck-profile-id").value;
    try {
      const res = await api(`/profiles/${encodeURIComponent(pid)}/cookies/import`, {
        method: "POST",
        body: { text: $("#ck-text").value, default_domain: $("#ck-domain").value.trim() },
      });
      toast(`已导入 ${res.added} 条 Cookie`);
      closeModal("modal-cookies");
    } catch (err) { toast(err.message, "err"); }
  });

  // ----- VIEW 2: Groups -----
  $("#btn-new-group").addEventListener("click", () => {
    $("#grp-id").value = "";
    $("#modal-group-title").textContent = "新建分组";
    $("#grp-name").value = "";
    $("#grp-sort").value = "10";
    $("#grp-remark").value = "";
    openModal("modal-group");
  });
  onBusyClick("#btn-save-group", async () => {
    const gid = $("#grp-id").value.trim();
    const name = $("#grp-name").value.trim();
    if (!name) return toast("请输入分组名称", "err");
    const body = {
      name,
      sort_order: Number($("#grp-sort").value) || 0,
      remark: $("#grp-remark").value.trim(),
    };
    try {
      if (gid) {
        await api(`/groups/${encodeURIComponent(gid)}`, { method: "PATCH", body });
        toast("分组已更新");
      } else {
        await api("/groups", { method: "POST", body });
        toast("分组已创建");
      }
      closeModal("modal-group");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyRow("#groups-tbody", "[data-gact]", (d) => `group:${d.gid}`, async (btn) => {
    const gid = btn.dataset.gid;
    const act = btn.dataset.gact;
    try {
      if (act === "filter") {
        state.activeGroup = gid;
        state.page = 1;
        switchView("profiles");
        await refreshAll();
      } else if (act === "edit") {
        const g = state.groups.find((x) => x.id === gid);
        if (!g) return;
        $("#grp-id").value = g.id;
        $("#modal-group-title").textContent = `编辑分组 · ${g.name}`;
        $("#grp-name").value = g.name;
        $("#grp-sort").value = String(g.sort_order ?? 10);
        $("#grp-remark").value = g.remark || "";
        openModal("modal-group");
      } else if (act === "delete") {
        if (!confirm("删除分组后，组内环境将自动归入「未分组」，确认删除？")) return;
        await api(`/groups/${encodeURIComponent(gid)}`, { method: "DELETE" });
        if (state.activeGroup === gid) { state.activeGroup = "all"; state.page = 1; }
        toast("分组已删除");
        await refreshAll();
      }
    } catch (err) { toast(err.message, "err"); }
  });

  // ----- VIEW 3: Proxies -----
  initProxyControls();
  onBusyClick("#btn-new-proxy", async () => {
    const line = await openInputDialog({
      title: "新增代理",
      label: "代理地址（支持 socks5://u:p@h:p 或 host:port:user:pass）",
      placeholder: "socks5://user:pass@1.2.3.4:1080",
    });
    if (!line || !line.trim()) return;
    try {
      const res = await api("/proxies/batch", { method: "POST", body: { text: line.trim(), default_type: "socks5" } });
      if (!res.imported) return toast("代理格式无法识别", "err");
      toast("代理已添加");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-batch-proxy").addEventListener("click", () => { $("#pi-text").value = ""; openModal("modal-proxy-import"); });
  onBusyClick("#btn-do-proxy-import", async () => {
    try {
      const res = await api("/proxies/batch", {
        method: "POST",
        body: { text: $("#pi-text").value, default_type: $("#pi-type").value },
      });
      if (!res.imported) return toast("没有可导入的代理，请检查格式", "err");
      closeModal("modal-proxy-import");
      toast(`已成功导入 ${res.imported} 条代理`);
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  let hideProxyProgress;
  $("#btn-proxy-batch-check").addEventListener("click", async () => {
    if (!state.proxies.length) return toast("代理池为空，无代理可检测", "err");
    const btn = $("#btn-proxy-batch-check");
    const prog = $("#proxy-batch-progress");
    const fill = $("#proxy-batch-fill");
    const pctEl = $("#proxy-batch-pct");
    const msgEl = $("#proxy-batch-msg");
    btn.disabled = true;
    clearTimeout(hideProxyProgress);
    prog.classList.remove("hidden");
    prog.setAttribute("aria-busy", "true");
    fill.style.width = "";
    pctEl.textContent = "检测中…";
    msgEl.textContent = `正在检测 ${state.proxies.length} 条代理，请稍候`;
    try {
      const res = await api("/proxies/batch-check", { method: "POST", body: { concurrency: 20, timeout: 10 } });
      prog.removeAttribute("aria-busy");
      fill.style.width = "100%";
      pctEl.textContent = "100%";
      msgEl.textContent = `并发检测完成：可用 ${res.ok_count} 条 / 不可用 ${res.fail_count} 条（共 ${res.checked} 条）`;
      toast(`批量检测完成：${res.ok_count}/${res.checked} 可用`);
      await refreshAll();
      hideProxyProgress = setTimeout(() => prog.classList.add("hidden"), 4500);
    } catch (err) {
      prog.removeAttribute("aria-busy");
      prog.classList.add("hidden");
      toast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  });
  $("#btn-proxy-purity")?.addEventListener("click", async () => {
    const btn = $("#btn-proxy-purity");
    btn.disabled = true; btn.textContent = "检测中…";
    try {
      const res = await api("/proxies/check-purity", { method: "POST", body: {} });
      const c = res.counts || {};
      toast(`IP 类型检测完成：住宅 ${c.clean_isp || 0} 条 · 共享 ${c.flagged_proxy || 0} 条 · 机房 ${c.datacenter || 0} 条 · 失效 ${c.dead || 0} 条`);
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
    finally { btn.disabled = false; btn.textContent = "检测 IP 类型"; }
  });
  $("#btn-proxy-optimize-clean")?.addEventListener("click", async () => {
    const btn = $("#btn-proxy-optimize-clean");
    btn.disabled = true; btn.textContent = "正在替换…";
    try {
      const res = await api("/proxies/optimize-clean", { method: "POST", body: { rotate_seed: true, clear_cookies: true } });
      if (res.swapped_count > 0) {
        toast(`已为 ${res.swapped_count} 个环境替换代理并刷新指纹`);
      } else if (res.needed_count === 0) {
        toast("没有需要替换的代理");
      } else {
        toast(`暂无空闲住宅代理（剩余 ${res.remaining_unfixed} 个待替换）`, "err");
      }
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
    finally { btn.disabled = false; btn.textContent = "替换异常代理"; }
  });
  $("#btn-proxy-extract-test").addEventListener("click", () => {
    $("#pe-result").textContent = "点击「测试提取」验证代理商 API 返回解析结果";
    openModal("modal-proxy-extract");
  });
  onBusyClick("#btn-do-proxy-extract", async () => {
    const extractUrl = $("#pe-url").value.trim();
    if (!extractUrl) return toast("请输入提取 API URL", "err");
    let templateVars = undefined;
    const rawVars = $("#pe-vars").value.trim();
    if (rawVars) {
      try { templateVars = JSON.parse(rawVars); } catch (err) { return toast(`模板变量 JSON 无效: ${err.message}`, "err"); }
    }
    $("#pe-result").textContent = "正在请求代理商提取接口...";
    try {
      const res = await api("/proxies/extract-preview", {
        method: "POST",
        body: { extract_url: extractUrl, default_type: $("#pe-type").value, template_vars: templateVars },
      });
      $("#pe-result").textContent = JSON.stringify(res, null, 2);
      toast("动态代理提取解析成功");
    } catch (err) {
      $("#pe-result").textContent = `错误: ${err.message}`;
      toast(err.message, "err");
    }
  });
  onBusyRow("#proxies-tbody", "[data-pact]", (d) => `proxy:${d.pid}`, async (btn) => {
    const pid = btn.dataset.pid;
    try {
      if (btn.dataset.pact === "edit") {
        const px = state.proxies.find((p) => p.id === pid);
        if (!px) return;
        $("#px-id").value = pid;
        $("#px-name").value = px.name || "";
        selectExisting($("#px-type"), px.proxy_type);
        $("#px-host").value = px.host || "";
        $("#px-port").value = px.port ?? "";
        $("#px-remark").value = px.remark || "";
        openModal("modal-proxy-edit");
        return;
      } else if (btn.dataset.pact === "check") {
        btn.disabled = true; btn.textContent = "测速中...";
        const res = await api("/proxies/check", { method: "POST", body: { proxy_id: pid } });
        toast(res.ok ? `代理可用: ${res.exit_ip} (${res.latency_ms}ms)` : `代理不可用: ${res.error}`, res.ok ? "ok" : "err");
      } else if (btn.dataset.pact === "delete") {
        if (!confirm("删除后，关联环境（含回收站）将解除代理绑定，可能改为直连。确认删除？")) return;
        const res = await api(`/proxies/${encodeURIComponent(pid)}`, { method: "DELETE" });
        toast(`已删除代理，解除 ${res.unbound_profiles ?? 0} 个环境的绑定`);
      }
      await refreshAll();
    } catch (err) { toast(err.message, "err"); await refreshAll(); }
  });

  onBusyClick("#btn-save-proxy", async () => {
    const id = $("#px-id").value;
    const prev = state.proxies.find((p) => p.id === id);
    if (!prev) return toast("代理不存在，请刷新", "err");
    const host = $("#px-host").value.trim();
    const port = Number($("#px-port").value);
    if (!host || !$("#px-port").reportValidity()) return toast("请检查主机及端口", "err");
    const body = { host, port, proxy_type: $("#px-type").value,
      name: $("#px-name").value.trim() || host, remark: $("#px-remark").value.trim() };
    if (host !== prev.host || port !== prev.port || body.proxy_type !== prev.proxy_type) {
      if (prev.username || prev.password) {
        return toast("含登录信息的代理不能直接更换服务器，请新建代理", "err");
      }
      Object.assign(body, { last_check_ok: null, last_exit_ip: null, last_latency_ms: null,
        last_timezone: null, last_locale: null, last_checked_at: null });
    }
    await api(`/proxies/${encodeURIComponent(id)}`, { method: "PATCH", body });
    closeModal("modal-proxy-edit");
    toast("已保存代理");
    await refreshAll();
  });

  // ----- VIEW 4: Clash -----
  $("#btn-clash-add-sub").addEventListener("click", () => {
    $("#cs-name").value = ""; $("#cs-url").value = ""; $("#cs-yaml").value = ""; $("#cs-fetch-proxy").value = "";
    openModal("modal-clash-sub");
  });
  onBusyClick("#btn-do-clash-sub", async () => {
    try {
      const body = {
        name: $("#cs-name").value.trim() || "ClashSub",
        url: $("#cs-url").value.trim() || null,
        yaml_content: $("#cs-yaml").value.trim() || null,
        fetch_proxy: $("#cs-fetch-proxy").value.trim() || null,
      };
      if (Boolean(body.url) === Boolean(body.yaml_content)) return toast("请仅填写订阅链接或节点文本中的一项", "err");
      const res = await api("/clash/subscriptions", { method: "POST", body });
      closeModal("modal-clash-sub");
      toast(`订阅已导入，解析 ${res.node_count} 个节点`);
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyClick("#btn-clash-refresh-all", async () => {
    try {
      const { refreshed = [] } = await api("/clash/subscriptions/refresh", { method: "POST", body: {} });
      const skipped = refreshed.filter((s) => s.skipped).length;
      toast(`已刷新 ${refreshed.length - skipped} 个订阅，跳过 ${skipped} 个`);
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyRow("#clash-subs-list", "[data-csub]", (d) => `sub:${d.sid}`, async (btn) => {
    const sid = btn.dataset.sid;
    try {
      if (btn.dataset.csub === "refresh") {
        const res = await api(`/clash/subscriptions/${encodeURIComponent(sid)}/refresh`, { method: "POST", body: {} });
        toast(res.refreshed?.[0]?.skipped ? "未刷新：订阅没有可用的链接或本地文件" : "订阅已刷新");
      } else if (btn.dataset.csub === "delete") {
        await api(`/clash/subscriptions/${encodeURIComponent(sid)}`, { method: "DELETE" });
        toast("订阅已删除");
      }
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  let clashFilterTimer;
  $("#clash-node-filter").addEventListener("input", () => {
    clearTimeout(clashFilterTimer);
    ++filterGeneration;
    clashFilterTimer = setTimeout(refreshClashFilter, 250);
  });
  $("#btn-clash-test").addEventListener("click", async () => {
    const btn = $("#btn-clash-test");
    btn.disabled = true; btn.textContent = "测速中...";
    try {
      const filter = $("#clash-node-filter").value.trim() || null;
      if ($("#clash-node-filter").getAttribute("aria-invalid") === "true") return;
      const res = await api("/clash/test", { method: "POST", body: { filter, timeout_ms: 5000, limit: 30 } });
      const alive = res.results.filter((x) => x.alive).length;
      toast(`测速完成：${alive}/${res.count} 个节点可用`);
      await refreshAll();
    } catch (err) {
      toast(err.message, "err");
    } finally {
      btn.disabled = false; btn.textContent = "测试节点延迟";
    }
  });
  $("#clash-nodes-tbody").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cnode-create]");
    if (!btn) return;
    const nodeName = btn.dataset.cnodeCreate;
    populateSelectsInEditor({ name: nodeName.slice(0, 28), clash_node: nodeName, clash_sub: btn.dataset.sid || null, geoip: true, locale: "" });
    switchEditorTab("proxy");
  });

  // ----- VIEW 5: Extensions -----
  $("#btn-import-ext").addEventListener("click", () => {
    $("#ext-file").value = "";
    $("#ext-source-path").value = "";
    $("#ext-key-seed").value = "";
    $("#ext-enabled-global").checked = false;
    openModal("modal-ext-import");
  });
  $$('input[name="extmode"]').forEach((r) => r.addEventListener("change", () => {
    $("#ext-box-upload").classList.toggle("hidden", r.value !== "upload");
    $("#ext-box-folder").classList.toggle("hidden", r.value !== "folder");
  }));
  onBusyClick("#btn-do-ext-import", async () => {
    const mode = document.querySelector('input[name="extmode"]:checked')?.value || "upload";
    const keySeed = $("#ext-key-seed").value.trim();
    const enabledGlobal = $("#ext-enabled-global").checked;
    try {
      let item;
      if (mode === "upload") {
        const file = $("#ext-file").files?.[0];
        if (!file) return toast("请选择 .crx 或 .zip 文件", "err");
        const fd = new FormData();
        fd.append("file", file);
        fd.append("enabled", "true");
        fd.append("enabled_global", String(enabledGlobal));
        if (keySeed) fd.append("key_seed", keySeed);
        item = await api("/extensions/import", { method: "POST", body: fd });
      } else {
        const sourcePath = $("#ext-source-path").value.trim();
        if (!sourcePath) return toast("请输入本地扩展路径", "err");
        item = await api("/extensions/import", {
          method: "POST",
          body: { source_path: sourcePath, key_seed: keySeed || undefined, enabled: true, enabled_global: enabledGlobal },
        });
      }
      toast(`已导入扩展: ${item.name} (${item.id})`);
      closeModal("modal-ext-import");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  $("#extensions-grid").addEventListener("change", async (e) => {
    const chk = e.target.closest("[data-ext-toggle]");
    if (!chk) return;
    const eid = chk.dataset.eid;
    const field = chk.dataset.extToggle;
    try {
      await api(`/extensions/${encodeURIComponent(eid)}`, { method: "PATCH", body: { [field]: chk.checked } });
      toast("扩展状态已更新");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); await refreshAll(); }
  });
  $("#extensions-grid").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-eact]");
    if (!btn) return;
    const eid = btn.dataset.eid;
    const ext = state.extensions.find((x) => x.id === eid);
    if (btn.dataset.eact === "assign" && ext) {
      $("#ext-assign-id").value = eid;
      $("#modal-ext-assign-title").textContent = `生效范围 · ${ext.name}`;
      $("#ext-assign-global").checked = Boolean(ext.enabled_global);
      const gSet = new Set(ext.group_ids || []);
      const pSet = new Set(ext.profile_ids || []);
      $("#ext-assign-groups").innerHTML = state.groups.map((g) => `
        <label class="check-item"><div class="check-item-left">
          <input type="checkbox" class="ea-gchk" value="${esc(g.id)}" ${gSet.has(g.id) ? "checked" : ""} />
          <span>${esc(g.name)}</span>
        </div><span class="pill">${g.profile_count}</span></label>
      `).join("");
      $("#ext-assign-profiles").innerHTML = state.allProfilesCache.map((p) => `
        <label class="check-item"><div class="check-item-left">
          <input type="checkbox" class="ea-pchk" value="${esc(p.id)}" ${pSet.has(p.id) ? "checked" : ""} />
          <span>#${p.seq_no} ${esc(p.name)}</span>
        </div></label>
      `).join("") || `<div class="muted">暂无环境</div>`;
      openModal("modal-ext-assign");
    } else if (btn.dataset.eact === "delete") {
      if (!confirm(`确认删除扩展「${ext?.name || eid}」及其本地解压文件？`)) return;
      try {
        await api(`/extensions/${encodeURIComponent(eid)}?wipe=true`, { method: "DELETE" });
        toast("扩展已删除");
        await refreshAll();
      } catch (err) { toast(err.message, "err"); }
    }
  });
  onBusyClick("#btn-save-ext-assign", async () => {
    const eid = $("#ext-assign-id").value;
    const body = {
      enabled_global: $("#ext-assign-global").checked,
      group_ids: $$(".ea-gchk:checked").map((c) => c.value),
      profile_ids: $$(".ea-pchk:checked").map((c) => c.value),
    };
    try {
      await api(`/extensions/${encodeURIComponent(eid)}`, { method: "PATCH", body });
      toast("扩展生效范围已保存");
      closeModal("modal-ext-assign");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });

  // ----- VIEW 6: Bookmarks -----
  function parseBookmarkLines(raw) {
    const items = [];
    for (const line of String(raw || "").split(/\r?\n/)) {
      const s = line.trim();
      if (!s || s.startsWith("#")) continue;
      const parts = s.split("|").map((p) => p.trim());
      if (parts.length === 1) {
        items.push({ title: parts[0], url: parts[0], folder: "" });
      } else {
        items.push({ title: parts[0] || parts[1], url: parts[1], folder: parts[2] || "" });
      }
    }
    return items.filter((it) => it.url);
  }
  $("#btn-new-bookmark").addEventListener("click", () => {
    $("#bm-id").value = "";
    $("#modal-bm-title").textContent = "新建书签集合";
    $("#bm-name").value = "";
    $("#bm-items-text").value = "";
    $("#bm-parse-hint").textContent = "请每行输入一条书签";
    openModal("modal-bookmark");
  });
  $("#bm-items-text").addEventListener("input", () => {
    const parsed = parseBookmarkLines($("#bm-items-text").value);
    $("#bm-parse-hint").textContent = `已解析 ${parsed.length} 条有效书签`;
  });
  onBusyClick("#btn-save-bookmark", async () => {
    const id = $("#bm-id").value.trim();
    const name = $("#bm-name").value.trim();
    const items = parseBookmarkLines($("#bm-items-text").value);
    if (!name) return toast("请输入书签集名称", "err");
    if (!items.length) return toast("请至少填写一条有效书签（标题 | URL）", "err");
    try {
      if (id) {
        await api(`/bookmarks/${encodeURIComponent(id)}`, { method: "PATCH", body: { name, items } });
        toast("书签集已更新");
      } else {
        await api("/bookmarks", { method: "POST", body: { name, items } });
        toast("书签集已创建");
      }
      closeModal("modal-bookmark");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  $("#bookmarks-grid").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-bmact]");
    if (!btn) return;
    const bmid = btn.dataset.bmid;
    const bm = state.bookmarks.find((x) => x.id === bmid);
    if (btn.dataset.bmact === "edit" && bm) {
      $("#bm-id").value = bm.id;
      $("#modal-bm-title").textContent = `编辑书签集 · ${bm.name}`;
      $("#bm-name").value = bm.name;
      $("#bm-items-text").value = (bm.items || []).map((it) => [it.title, it.url, it.folder].filter(Boolean).join(" | ")).join("\n");
      $("#bm-parse-hint").textContent = `已解析 ${(bm.items || []).length} 条有效书签`;
      openModal("modal-bookmark");
    } else if (btn.dataset.bmact === "apply" && bm) {
      $("#bm-apply-tid").value = bm.id;
      $("#modal-bm-apply-title").textContent = `下发书签集 · ${bm.name}`;
      $("#bm-apply-group").innerHTML = `<option value="all">全部分组</option>` +
        state.groups.map((g) => `<option value="${esc(g.id)}">${esc(g.name)} (${g.profile_count})</option>`).join("");
      $("#bm-apply-profiles").innerHTML = state.allProfilesCache.map((p) => `
        <label class="check-item">
          <div class="check-item-left">
            <input type="checkbox" class="bm-pchk" value="${esc(p.id)}" data-gid="${esc(p.group_id)}" ${p.running ? "disabled" : ""} />
            <span>#${p.seq_no} <b>${esc(p.name)}</b></span>
          </div>
          <span class="pill ${p.running ? "pill-amber" : "pill-green"}">${p.running ? "运行中(跳过)" : "已停止"}</span>
        </label>
      `).join("") || `<div class="muted">暂无环境</div>`;
      openModal("modal-bm-apply");
    } else if (btn.dataset.bmact === "delete") {
      if (!confirm(`确认删除书签模板「${bm?.name || bmid}」？`)) return;
      try {
        await api(`/bookmarks/${encodeURIComponent(bmid)}`, { method: "DELETE" });
        toast("书签模板已删除");
        await refreshAll();
      } catch (err) { toast(err.message, "err"); }
    }
  });
  $("#btn-bm-select-group").addEventListener("click", () => {
    const gid = $("#bm-apply-group").value;
    $$("#bm-apply-profiles input.bm-pchk:not(:disabled)").forEach((c) => {
      c.checked = gid === "all" || c.dataset.gid === gid;
    });
  });
  onBusyClick("#btn-do-bm-apply", async () => {
    const template_id = $("#bm-apply-tid").value;
    const profile_ids = $$("#bm-apply-profiles input.bm-pchk:checked").map((c) => c.value);
    if (!profile_ids.length) return toast("请至少勾选一个已停止的目标环境", "err");
    try {
      const res = await api("/bookmarks/apply", {
        method: "POST",
        body: { template_id, profile_ids, merge: $("#bm-apply-merge").checked },
      });
      toast(`书签下发完成：成功 ${res.applied}，跳过 ${res.skipped}，失败 ${res.failed}`);
      closeModal("modal-bm-apply");
    } catch (err) { toast(err.message, "err"); }
  });

  // ----- VIEW 7: Synchronizer & Multi-Monitor Layout -----
  $("#btn-sync-refresh").addEventListener("click", () => refreshAll());
  $("#sync-master-select").addEventListener("change", () => renderSync());
  $("#sync-jitter").addEventListener("input", (e) => {
    $("#sync-jitter-val").textContent = `${e.target.value} ms`;
  });
  $("#btn-sync-select-all").addEventListener("click", () => {
    $$("#sync-slaves-list input.sync-slave-chk:not(:disabled)").forEach((c) => (c.checked = true));
  });
  $("#btn-sync-clear-all").addEventListener("click", () => {
    $$("#sync-slaves-list input.sync-slave-chk:not(:disabled)").forEach((c) => (c.checked = false));
  });
  $("#btn-sync-start").addEventListener("click", async () => {
    const master_id = $("#sync-master-select").value;
    const slave_ids = $$("#sync-slaves-list input.sync-slave-chk:checked").map((c) => c.value);
    if (!master_id) return toast("请选择主控运行窗口", "err");
    if (!slave_ids.length) return toast("请至少勾选一个从控运行窗口", "err");
    try {
      const res = await api("/sync/start", {
        method: "POST",
        body: {
          master_id,
          slave_ids,
          jitter_ms: Number($("#sync-jitter").value) || 0,
          sync_mouse_move: $("#sync-opt-move").checked,
          sync_scroll: $("#sync-opt-scroll").checked,
          sync_keyboard: $("#sync-opt-key").checked,
          sync_navigation: $("#sync-opt-nav").checked,
        },
      });
      state.syncStatus = res;
      renderShell();
      renderSync();
      const count = res.connected_slaves?.length ?? 0;
      toast(`窗口同步已启动：${count}/${slave_ids.length} 个从控已连接`, count === slave_ids.length ? "ok" : "err");
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-sync-pause").addEventListener("click", async () => {
    try {
      state.syncStatus = await api("/sync/pause", { method: "POST" });
      renderShell(); renderSync();
      toast("窗口同步已暂停");
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-sync-resume").addEventListener("click", async () => {
    try {
      state.syncStatus = await api("/sync/resume", { method: "POST" });
      renderShell(); renderSync();
      toast("窗口同步已恢复");
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-sync-stop").addEventListener("click", async () => {
    try {
      state.syncStatus = await api("/sync/stop", { method: "POST" });
      renderShell(); renderSync();
      toast("窗口同步已停止");
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btn-layout-arrange").addEventListener("click", async () => {
    const mode = document.querySelector('input[name="lmode"]:checked')?.value || "grid";
    const numOrNull = (sel) => {
      const v = $(sel).value.trim();
      return v === "" ? null : Number(v);
    };
    const body = {
      mode,
      monitor_index: Number($("#layout-monitor-select").value) || 0,
      cols: numOrNull("#layout-cols"),
      rows: numOrNull("#layout-rows"),
      gap_x: Number($("#layout-gap-x").value) || 0,
      gap_y: Number($("#layout-gap-y").value) || 0,
      cell_w: numOrNull("#layout-cell-w"),
      cell_h: numOrNull("#layout-cell-h"),
      start_x: numOrNull("#layout-start-x"),
      start_y: numOrNull("#layout-start-y"),
    };
    try {
      const res = await api("/window-layout/arrange", { method: "POST", body });
      toast(res.arranged > 0 ? `已按 ${mode} 模式排列 ${res.arranged} 个窗口` : "当前无可见运行中窗口可排列");
    } catch (err) { toast(err.message, "err"); }
  });
  $("#layout-control-bar").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-wctl]");
    if (!btn) return;
    try {
      const res = await api("/window-layout/control", { method: "POST", body: { action: btn.dataset.wctl } });
      toast(`已对 ${res.affected ?? res.controlled ?? 0} 个运行窗口执行 ${btn.textContent.trim()}`);
    } catch (err) { toast(err.message, "err"); }
  });

  // ----- VIEW 8: RPA & Scheduler -----
  $("#btn-rpa-refresh").addEventListener("click", () => refreshAll());
  $("#btn-new-rpa").addEventListener("click", () => openRpaEditor(null, "visual"));
  $$("#rpa-editor-tabs .sub-tab").forEach((b) => b.addEventListener("click", () => switchRpaTab(b.dataset.rtab)));
  $("#rpa-sched-type").addEventListener("change", (e) => {
    $("#rpa-sched-interval-wrap").classList.toggle("hidden", e.target.value !== "interval");
    $("#rpa-sched-daily-wrap").classList.toggle("hidden", e.target.value !== "daily");
  });
  $("#btn-rpa-add-step").addEventListener("click", () => {
    state.rpaEditorSteps.push(defaultStepForType($("#rpa-add-step-type").value));
    renderRpaStepBuilder();
    syncRpaStepsToJson();
  });
  $("#rpa-steps-builder").addEventListener("input", (e) => {
    const inp = e.target.closest("[data-sidx][data-skey]");
    if (!inp) return;
    const idx = Number(inp.dataset.sidx);
    const key = inp.dataset.skey;
    const step = state.rpaEditorSteps[idx];
    if (!step) return;
    if (step.type === "assert" && key === "kind") {
      const before = assertionKinds[step.kind]?.field;
      const after = assertionKinds[inp.value].field;
      step.kind = inp.value;
      if (before !== after) {
        if (before) delete step[before];
        step[after] ??= "";
        renderRpaStepBuilder();
        $(`#rpa-steps-builder [data-sidx="${idx}"][data-skey="kind"]`).focus();
      }
    } else if (inp.dataset.stype === "num") {
      if (inp.value === "") delete step[key];
      else step[key] = Number(inp.value);
    } else {
      step[key] = inp.value;
    }
    syncRpaStepsToJson();
  });
  $("#rpa-steps-builder").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-smove]");
    if (!btn) return;
    const idx = Number(btn.dataset.sidx);
    const act = btn.dataset.smove;
    if (act === "del") {
      state.rpaEditorSteps.splice(idx, 1);
    } else if (act === "up" && idx > 0) {
      [state.rpaEditorSteps[idx - 1], state.rpaEditorSteps[idx]] = [state.rpaEditorSteps[idx], state.rpaEditorSteps[idx - 1]];
    } else if (act === "down" && idx < state.rpaEditorSteps.length - 1) {
      [state.rpaEditorSteps[idx + 1], state.rpaEditorSteps[idx]] = [state.rpaEditorSteps[idx], state.rpaEditorSteps[idx + 1]];
    }
    renderRpaStepBuilder();
    syncRpaStepsToJson();
  });
  onBusyClick("#btn-save-rpa", async () => {
    const isJsonActive = $("#rtab-json").classList.contains("active");
    if (isJsonActive && !syncRpaJsonToSteps()) return;
    const id = $("#rpa-id").value.trim();
    const name = $("#rpa-name").value.trim();
    if (!name) return toast("请输入工作流名称", "err");
    const incomplete = state.rpaEditorSteps.findIndex((step) => step.type === "assert"
      && (!Object.hasOwn(assertionKinds, step.kind) || !String(step[assertionKinds[step.kind].field] ?? "").trim()));
    if (incomplete !== -1) return toast(`请补全第 ${incomplete + 1} 步的断言条件`, "err");
    let variables = {};
    try {
      variables = JSON.parse($("#rpa-vars-json").value.trim() || "{}");
    } catch (err) {
      return toast(`变量 JSON 语法错误: ${err.message}`, "err");
    }
    if (!variables || typeof variables !== "object" || Array.isArray(variables)) return toast("变量必须是 JSON 对象", "err");
    const schedule = {
      enabled: $("#rpa-sched-enabled").checked,
      type: $("#rpa-sched-type").value,
      interval_minutes: Number($("#rpa-sched-interval").value) || 60,
      daily_time: $("#rpa-sched-daily").value.trim() || "09:00",
      concurrency: Number($("#rpa-sched-conc").value) || 2,
      profile_ids: $$(".rpa-sched-pchk:checked").map((c) => c.value),
    };
    const body = {
      name,
      description: $("#rpa-desc").value.trim(),
      steps: state.rpaEditorSteps,
      variables,
      schedule,
      enabled: $("#rpa-enabled").checked,
    };
    try {
      if (id) {
        await api(`/rpa/workflows/${encodeURIComponent(id)}`, { method: "PATCH", body });
        toast("RPA 工作流已保存");
      } else {
        await api("/rpa/workflows", { method: "POST", body });
        toast("RPA 工作流已创建");
      }
      closeModal("modal-rpa-editor");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyRow("#rpa-workflows-tbody", "[data-rpa]", (d) => `workflow:${d.wid}`, async (btn) => {
    const wid = btn.dataset.wid;
    const wf = state.rpaWorkflows.find((x) => x.id === wid);
    if (!wf) return;
    const act = btn.dataset.rpa;
    if (act === "edit") {
      openRpaEditor(wf, "visual");
    } else if (act === "schedule") {
      openRpaEditor(wf, "schedule");
    } else if (act === "run") {
      $("#rpa-run-wid").value = wf.id;
      $("#modal-rpa-run-title").textContent = `运行工作流 · ${wf.name}`;
      $("#rpa-run-vars").value = "";
      $("#rpa-run-profiles").innerHTML = state.allProfilesCache.map((p) => `
        <label class="check-item">
          <div class="check-item-left">
            <input type="checkbox" class="rpa-run-pchk" value="${esc(p.id)}" ${state.selectedIds.has(p.id) ? "checked" : ""} />
            <span>#${p.seq_no} <b>${esc(p.name)}</b></span>
          </div>
          <span class="pill ${p.running ? "pill-green" : ""}">${p.running ? "运行中" : "已停止"}</span>
        </label>
      `).join("") || `<div class="muted">暂无可用环境</div>`;
      openModal("modal-rpa-run");
    } else if (act === "clone") {
      try {
        await api("/rpa/workflows", {
          method: "POST",
          body: {
            name: `${wf.name} (副本)`,
            description: wf.description,
            steps: wf.steps,
            variables: wf.variables,
            schedule: { ...(wf.schedule || {}), enabled: false },
          },
        });
        toast("已复制为新工作流");
        await refreshAll();
      } catch (err) { toast(err.message, "err"); }
    } else if (act === "delete") {
      if (!confirm(`确认删除工作流「${wf.name}」？`)) return;
      try {
        await api(`/rpa/workflows/${encodeURIComponent(wid)}`, { method: "DELETE" });
        toast("工作流已删除");
        await refreshAll();
      } catch (err) { toast(err.message, "err"); }
    }
  });
  $("#btn-rpa-run-sel-all").addEventListener("click", () => {
    $$("#rpa-run-profiles input.rpa-run-pchk").forEach((c) => (c.checked = true));
  });
  onBusyClick("#btn-do-rpa-run", async () => {
    const wid = $("#rpa-run-wid").value;
    const profile_ids = $$("#rpa-run-profiles input.rpa-run-pchk:checked").map((c) => c.value);
    if (!profile_ids.length) return toast("请至少勾选一个目标环境", "err");
    let variables = undefined;
    const rawVars = $("#rpa-run-vars").value.trim();
    if (rawVars) {
      try { variables = JSON.parse(rawVars); } catch (err) { return toast(`变量 JSON 无效: ${err.message}`, "err"); }
    }
    try {
      const run = await api(`/rpa/workflows/${encodeURIComponent(wid)}/run`, {
        method: "POST",
        body: { profile_ids, concurrency: Number($("#rpa-run-conc").value) || 3, variables, wait: false },
      });
      toast(`RPA 任务已提交 (${run.id})，共 ${profile_ids.length} 个环境`);
      closeModal("modal-rpa-run");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  $("#rpa-runs-tbody").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-rparun]");
    if (!btn) return;
    const rid = btn.dataset.rid;
    try {
      if (btn.dataset.rparun === "cancel") {
        await cancelRun(rid, state.rpaRuns.find((run) => run.id === rid)?.trigger);
      } else if (btn.dataset.rparun === "retry-failed") {
        await retryFailedRun(rid);
      } else if (btn.dataset.rparun === "log") {
        const run = await api(`/rpa/runs/${encodeURIComponent(rid)}`);
        $("#modal-rpa-log-title").textContent = `RPA 执行日志 · ${run.workflow_name || run.workflow_id} (${run.status})`;
        const results = run.results || {};
        const entries = Object.entries(results);
        $("#rpa-log-body").innerHTML = entries.length
          ? entries.map(([pid, pr]) => `
            <div class="panel-soft mb-10">
              <div class="row-between">
                <b>环境: ${esc(pid)}</b>
                <span class="pill ${["succeeded", "completed"].includes(pr.status) || pr.ok ? "pill-green" : "pill-red"}">${esc(pr.status || (pr.ok ? "ok" : "error"))}</span>
              </div>
              ${pr.error ? `<div class="pill pill-red mt-6">${esc(pr.error)}</div>` : ""}
              <pre class="code-box mt-8">${esc(JSON.stringify(pr.steps || pr, null, 2))}</pre>
            </div>
          `).join("")
          : `<pre class="code-box">${esc(JSON.stringify(run, null, 2))}</pre>`;
        openModal("modal-rpa-log");
      }
    } catch (err) { toast(err.message, "err"); }
  });

  // ----- VIEW 9: AI & Local API (+ BitBrowser :54345) -----
  $$("#compat-snippet-tabs .sub-tab").forEach((b) => b.addEventListener("click", () => {
    state.compatTab = b.dataset.ctab;
    $$("#compat-snippet-tabs .sub-tab").forEach((x) => x.classList.toggle("active", x.dataset.ctab === state.compatTab));
    renderCompatSnippets();
  }));
  $("#compat-bit-port").addEventListener("input", (event) => {
    event.target.dataset.dirty = "1";
    renderCompatSnippets();
  });
  $("#btn-copy-bitbrowser").addEventListener("click", () => copyText($("#code-bitbrowser").textContent, "BitBrowser 兼容对接代码已复制"));
  onBusyClick("#btn-compat-bit-toggle", async () => {
    const enabled = !(state.compatStatus?.running || state.compatStatus?.enabled);
    const port = Number($("#compat-bit-port").value) || 54345;
    try {
      const res = await api("/compat/bitbrowser/toggle", { method: "POST", body: { enabled, port } });
      state.compatStatus = res;
      delete $("#compat-bit-port").dataset.dirty;
      renderAI();
      await refreshAll();
      toast(res.running ? `BitBrowser 兼容网关已监听 http://127.0.0.1:${res.port}` : "BitBrowser 兼容监听已关闭");
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-copy-mcp").addEventListener("click", () => copyText($("#code-mcp-json").textContent, "MCP 配置已复制到剪贴板"));
  $("#btn-copy-openapi-url").addEventListener("click", () => copyText($("#api-openapi-url").textContent, "OpenAPI 规范地址已复制"));
  $("#btn-copy-cdp").addEventListener("click", () => copyText($("#code-cdp-py").textContent, "Playwright CDP 代码已复制"));
  $("#debug-profile-select").addEventListener("change", () => {
    $("#debug-output").textContent = "";
    $("#debug-preview-stage").textContent = "";
    $("#debug-url").value = "";
  });
  $("#btn-debug-shot").addEventListener("click", refreshDebugScreenshot);
  $("#btn-debug-snap").addEventListener("click", fetchDebugSnapshot);
  $("#btn-debug-goto").addEventListener("click", async () => {
    const pid = $("#debug-profile-select").value;
    const url = $("#debug-url").value.trim();
    if (!pid || !url) return toast("请选择环境并输入 URL", "err");
    try {
      await api(`/profiles/${encodeURIComponent(pid)}/action`, { method: "POST", body: { action: "goto", url } });
      toast("跳转完成");
      await refreshDebugScreenshot();
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-debug-eval").addEventListener("click", async () => {
    const pid = $("#debug-profile-select").value;
    const expr = $("#debug-js").value.trim();
    if (!pid || !expr) return toast("请选择环境并输入 JS 表达式", "err");
    try {
      const res = await api(`/profiles/${encodeURIComponent(pid)}/action`, {
        method: "POST",
        body: { action: "eval", expression: expr },
      });
      $("#debug-output").innerHTML = `<pre class="code-box">${esc(JSON.stringify(res.data.result, null, 2))}</pre>`;
    } catch (err) { toast(err.message, "err"); }
  });
  $("#debug-output").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-snap-click]");
    if (!btn) return;
    const pid = $("#debug-profile-select").value;
    try {
      await api(`/profiles/${encodeURIComponent(pid)}/action`, {
        method: "POST",
        body: { action: "click", ref: btn.dataset.snapClick },
      });
      toast(`已拟人点击 ${btn.dataset.snapClick}`);
      await refreshDebugScreenshot();
    } catch (err) { toast(err.message, "err"); }
  });

  // ----- VIEW 10: Settings / Multi-Kernel / Audit Logs -----
  $("#view-settings").addEventListener("input", (e) => {
    if (e.target.id.startsWith("set-")) dirtySettings.add(e.target);
  });
  $("#btn-settings-refresh").addEventListener("click", () => {
    dirtySettings.clear();
    refreshAll();
  });
  onBusyClick("#btn-restore-memory-guard", restoreMemoryGuard);
  onBusyClick("#btn-save-settings", async () => {
    const commitEl = $("#set-min-free-commit");
    const stagger = $("#set-same-ip-stagger");
    const dwmEl = $("#set-dwm-guard-mb");
    if (!commitEl.reportValidity() || !stagger.reportValidity()) return;
    // The spinner advances by 50 MB, but saved integer values (including 16384) can fall between steps.
    const offStep = dwmEl.validity?.stepMismatch && Number.isInteger(dwmEl.valueAsNumber)
      && !dwmEl.validity.rangeUnderflow && !dwmEl.validity.rangeOverflow;
    if (!offStep && !dwmEl.reportValidity()) return;
    const body = {
      high_density_mode: $("#set-high-density-mode").checked,
      ai_default_silent: $("#set-ai-default-silent").checked,
      same_ip_stagger_ms: stagger.valueAsNumber,
      auto_memory_trim: $("#set-auto-memory-trim").checked,
      min_free_commit_mb: commitEl.valueAsNumber,
      screencast_wake_enabled: $("#set-screencast-wake").checked,
      dwm_guard_mb: dwmEl.valueAsNumber,
      max_concurrent_launches: Math.max(1, Number($("#set-max-concurrent").value) || 6),
      default_kernel_id: $("#set-default-kernel").value || "chrome-159",
      download_proxy: $("#set-download-proxy").value.trim(),
      proxy_chain_dialer: ($("#set-proxy-chain-dialer")?.value || "").trim() || "auto",
      bitbrowser_compat_port: Number($("#set-bit-port").value) || 54345,
      auto_clear_cache_on_stop: $("#set-auto-clear-cache").checked,
      default_auto_rotate_fingerprint: Boolean($("#set-default-auto-rotate-fp")?.checked),
      separate_taskbar_icons: $("#set-separate-taskbar-icons").checked,
      open_workbench_tab: $("#set-open-workbench-tab").checked,
      bitbrowser_compat_port_enabled: $("#set-bit-enabled").checked,
      auto_hibernate_enabled: Boolean($("#set-auto-hibernate")?.checked),
      max_resident_windows: Math.max(1, Math.min(200, Number($("#set-max-resident-windows")?.value) || 12)),
      idle_hibernate_minutes: Math.max(1, Math.min(1440, Number($("#set-idle-hibernate-min")?.value) || 30)),
    };
    try {
      const res = await api("/settings", { method: "PATCH", body });
      if (res.settings) state.settings = res.settings;
      dirtySettings.clear();
      toast("系统设置已保存并生效");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyClick("#btn-install-mihomo-settings", () => triggerEngineInstall("mihomo"));
  onBusyClick("#btn-add-moltskin-preset", async () => {
    const res = await workbenchApi("/kernels/presets/moltskin-159/register", { method: "POST", body: {} });
    toast(res.already_registered
      ? "Moltskin 159 内核预设已在列表中，点击右侧「下载安装」即可拉取"
      : "已导入 Moltskin Chromium 159 (V8 Stealth) 预设，点击「下载安装」即可校验拉取");
    await refreshAll();
  });
  $("#btn-register-kernel").addEventListener("click", () => {
    $("#kr-id").value = ""; $("#kr-name").value = ""; $("#kr-version").value = ""; $("#kr-path").value = "";
    openModal("modal-kernel-register");
  });
  onBusyClick("#btn-do-register-kernel", async () => {
    const body = {
      id: $("#kr-id").value.trim(),
      name: $("#kr-name").value.trim(),
      version: $("#kr-version").value.trim(),
      binary_path: $("#kr-path").value.trim() || null,
    };
    if (!body.id || !body.name) return toast("内核 ID 与显示名称必填", "err");
    try {
      await api("/kernels/register", { method: "POST", body });
      toast(`已注册自定义内核: ${body.name}`);
      closeModal("modal-kernel-register");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyRow("#kernels-list", "[data-kact]", (d) => `kernel:${d.kid}`, async (btn) => {
    const kid = btn.dataset.kid;
    const act = btn.dataset.kact;
    try {
      if (act === "default") {
        await api("/kernels/default", { method: "POST", body: { kernel_id: kid } });
        toast(`已将 ${kid} 设为默认内核`);
        await refreshAll();
      } else if (act === "install") {
        await triggerEngineInstall("chromium", kid);
      } else if (act === "delete") {
        if (!confirm(`确认移除自定义内核「${kid}」？`)) return;
        await api(`/kernels/${encodeURIComponent(kid)}`, { method: "DELETE" });
        toast("内核已移除");
        await refreshAll();
      }
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btn-audit-search").addEventListener("click", () => { state.auditPage = 0; refreshAuditLogs(); });
  for (const input of [$("#audit-search"), $("#audit-action-filter")]) {
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.isComposing) $("#btn-audit-search").click();
    });
  }
  $("#btn-audit-prev").addEventListener("click", () => { if (state.auditPage > 0) { state.auditPage -= 1; refreshAuditLogs(); } });
  $("#btn-audit-next").addEventListener("click", () => {
    const maxP = Math.max(1, Math.ceil((state.auditTotal || 0) / state.auditPageSize));
    if (state.auditPage + 1 < maxP) { state.auditPage += 1; refreshAuditLogs(); }
  });

  // ----- VIEW 11: Recycle Bin -----
  onBusyRow("#recycle-tbody", "[data-ract]", (d) => `recycle:${d.id}`, async (btn) => {
    const id = btn.dataset.id;
    try {
      if (btn.dataset.ract === "restore") {
        await api("/recycle-bin/restore", { method: "POST", body: { ids: [id] } });
        toast("环境已还原");
      } else if (btn.dataset.ract === "purge") {
        if (!confirm("彻底删除将永久销毁该环境的所有本地 Cookie 与数据，不可恢复！")) return;
        await api("/recycle-bin/empty", { method: "POST", body: { ids: [id] } });
        toast("已彻底删除");
      }
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
  onBusyClick("#btn-empty-recycle", async () => {
    if (!state.recycle.length) return;
    const ids = state.recycle.map((p) => p.id);
    if (!confirm(`确认彻底清空回收站中的 ${ids.length} 个环境？`)) return;
    try {
      await api("/recycle-bin/empty", { method: "POST", body: { ids } });
      toast("回收站已清空");
      await refreshAll();
    } catch (err) { toast(err.message, "err"); }
  });
}

let pollTimer;

function uiHidden() {
  return Boolean(document.hidden || state.hostHidden);
}

globalThis.__fpSetHostHidden = function __fpSetHostHidden(hidden) {
  const next = Boolean(hidden);
  if (state.hostHidden === next) return;
  state.hostHidden = next;
  // Studio timers also need to restart when a tray restore emits no visibilitychange.
  document.dispatchEvent?.(new Event("fp-host-visibility"));
  if (next) {
    clearTimeout(pollTimer);
  } else if (!document.hidden) {
    refreshAll();
  }
};

// Schedule after completion so slow refreshes never stack up or supersede a click.
function schedulePoll() {
  clearTimeout(pollTimer);
  if (uiHidden()) return;
  const runningCount = state.sysInfo?.counts?.running ?? state.sysInfo?.running_count ?? 0;
  const busy = state.syncStatus?.running || state.installProgress?.status === "running" ||
    state.sysInfo?.install_state?.status === "running" || runActive(state.studioRun) || state.rpaRuns.some(runActive);
  const delay = runningCount >= 40 ? 7000 : runningCount === 0 && !busy ? 12000 : 4000;
  pollTimer = setTimeout(() => {
    if (uiHidden()) return;
    if (pendingActions.size || $(".modal-backdrop:not(.hidden)")) schedulePoll();
    else refreshAll({ background: true });
  }, delay);
}

initEvents();
const _initHash = (window.location.hash || "").replace(/^#/, "").trim();
if (_initHash && document.getElementById(`view-${_initHash}`)?.classList.contains("view")) {
  switchView(_initHash);
}
document.addEventListener("visibilitychange", () => {
  if (uiHidden()) clearTimeout(pollTimer);
  else refreshAll();
});
if (!uiHidden()) refreshAll();

// Fast sync stats refresh (every 1.5s while synchronizer is active)
setInterval(() => {
  if (uiHidden() || state.view !== "sync" || state.sysInfo?.counts?.running >= 40) return;
  if (state.syncStatus?.running) {
    safeApi("/sync/status", null).then((st) => {
      if (st && !uiHidden()) {
        state.syncStatus = st;
        renderShell();
        if (state.view === "sync") renderSync();
      }
    });
  }
}, 1500);
