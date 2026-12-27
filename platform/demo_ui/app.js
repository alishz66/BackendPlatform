/* Shared state, API client, Live Console, and router for Backend Core Demo UI. */
"use strict";

const TAB_META = {
  overview: ["نمای کلی و سلامت پلتفرم", "بررسی زنده سرویس‌ها، ماژول‌ها و قراردادهای OpenAPI"],
  auth: ["احراز هویت و نشست‌ها", "ثبت‌نام، ورود، پروفایل، OTP ماک و مدیریت نشست‌های فعال"],
  files: ["مدیریت فایل (V4 + V4.1)", "آپلود واقعی سه مرحله‌ای، دانلود امضاشده، پوشه، سهمیه و اشتراک‌گذاری"],
  billing: ["پرداخت‌ها و درگاه‌ها", "مشاهده درگاه‌ها، صدور Service Token محلی، ایجاد Intent و استعلام"],
  ai: ["هوش مصنوعی و RAG", "اجرای وظایف 4گانه AI، مصرف توکن و جست‌وجو در پایگاه دانش"],
  realtime: ["وب‌سوکت زنده (WSS)", "دریافت تیکت، اتصال احرازشده و مشاهده فریم‌های Ping/Pong"],
  mcp: ["ابزارهای MCP (Read-Only)", "صدور توکن aud=mcp، دریافت 10 ابزار و اجرای زنده tools/call"],
  explorer: ["کاوشگر کامل OpenAPI", "جست‌وجو و اجرای مستقیم روی تمام اندپوینت‌های زنده پلتفرم"],
};

window.DemoApp = {
  state: {
    accessToken: "",
    user: null,
    mcpToken: "",
    serviceToken: "",
    config: null,
    health: { live: false, ready: false },
    openapi: null,
    endpoints: [],
    logs: [],
    selectedLogId: null,
    ws: null,
    lastIntentId: "",
  },
  renderers: {},
  helpers: {},
};

const $ = (id) => document.getElementById(id);

function uuid() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
  });
}

function escapeHtml(raw) {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function toast(message, kind = "ok") {
  const stack = $("toast-stack");
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = message;
  stack.appendChild(el);
  setTimeout(() => el.remove(), 3400);
}

function statusClass(code) {
  if (code >= 200 && code < 300) return "badge-ok";
  if (code >= 300 && code < 400) return "badge-info";
  if (code >= 400 && code < 500) return "badge-warn";
  return "badge-err";
}

function buildPowerShell(method, url, headers, bodyObj) {
  const full = url.startsWith("http") ? url : `${window.location.origin}${url}`;
  const parts = [`Invoke-RestMethod -Method ${method.toUpperCase()} -Uri "${full}"`];
  const hPairs = Object.entries(headers || {}).filter(([k]) => k.toLowerCase() !== "content-type");
  if (hPairs.length) {
    const ht = hPairs.map(([k, v]) => `"${k}"="${String(v).replace(/"/g, '`"')}"`).join("; ");
    parts.push(`-Headers @{ ${ht} }`);
  }
  if (bodyObj !== undefined) {
    const json = JSON.stringify(bodyObj).replace(/'/g, "''");
    parts.push(`-ContentType "application/json" -Body '${json}'`);
  }
  return parts.join(" ");
}

function recordLog(entry) {
  const { state } = window.DemoApp;
  state.logs.unshift(entry);
  if (state.logs.length > 60) state.logs.pop();
  state.selectedLogId = entry.id;
  renderConsole();
}

function renderConsole() {
  const { state } = window.DemoApp;
  $("console-count").textContent = String(state.logs.length);
  const list = $("console-list");
  if (!state.logs.length) {
    list.innerHTML = `<div class="empty-hint">هنوز درخواستی ارسال نشده است.</div>`;
    $("detail-meta").textContent = "یک درخواست را انتخاب کنید";
    $("detail-json").textContent = "{}";
    $("copy-ps-btn").classList.add("hidden");
    return;
  }
  list.innerHTML = state.logs
    .map(
      (l) => `
      <div class="log-row ${l.id === state.selectedLogId ? "active" : ""}" data-log-id="${l.id}">
        <span class="m-${l.method.toLowerCase()}">${escapeHtml(l.method)}</span>
        <span class="log-path" title="${escapeHtml(l.path)}">${escapeHtml(l.path)}</span>
        <span class="badge ${statusClass(l.status)}">${l.status || "ERR"}</span>
        <span class="muted">${l.ms}ms</span>
      </div>`
    )
    .join("");

  list.querySelectorAll(".log-row").forEach((row) => {
    row.addEventListener("click", () => {
      state.selectedLogId = row.dataset.logId;
      renderConsole();
    });
  });

  const active = state.logs.find((l) => l.id === state.selectedLogId) || state.logs[0];
  $("detail-meta").textContent = `${active.method} ${active.path} · HTTP ${active.status} · ${active.ms}ms · req_id=${active.requestId || "-"}`;
  $("detail-json").textContent =
    typeof active.data === "string" ? active.data : JSON.stringify(active.data, null, 2);
  $("copy-ps-btn").classList.remove("hidden");
}

async function apiCall(method, path, opts = {}) {
  const { state } = window.DemoApp;
  const headers = Object.assign({}, opts.headers || {});
  if (opts.auth !== false && state.accessToken && !headers.Authorization) {
    headers.Authorization = `Bearer ${state.accessToken}`;
  }
  if (opts.idempotent && !headers["Idempotency-Key"]) {
    headers["Idempotency-Key"] = uuid();
  }
  const fetchOpts = { method: method.toUpperCase(), headers };
  if (opts.rawBody !== undefined) {
    fetchOpts.body = opts.rawBody;
    if (opts.contentType) headers["Content-Type"] = opts.contentType;
  } else if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    fetchOpts.body = JSON.stringify(opts.body);
  }

  const started = performance.now();
  let status = 0;
  let data = null;
  let requestId = "";
  try {
    const resp = await fetch(path, fetchOpts);
    status = resp.status;
    requestId = resp.headers.get("X-Request-Id") || "";
    const text = await resp.text();
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = text;
    }
  } catch (err) {
    data = { error: String(err) };
  }
  const ms = Math.round(performance.now() - started);
  recordLog({
    id: uuid(),
    method: method.toUpperCase(),
    path,
    status,
    ms,
    requestId,
    data,
    ps: buildPowerShell(method, path, headers, opts.body),
  });
  return { ok: status >= 200 && status < 300, status, data, requestId, ms };
}

function updateAuthPill() {
  const { user, accessToken } = window.DemoApp.state;
  const label = $("user-status-text");
  if (user && accessToken) {
    label.textContent = `کاربر فعال: ${user.email || user.name || user.id}`;
    $("copy-token-btn").classList.remove("hidden");
    $("topbar-logout-btn").classList.remove("hidden");
  } else {
    label.textContent = "وارد نشده";
    $("copy-token-btn").classList.add("hidden");
    $("topbar-logout-btn").classList.add("hidden");
  }
}

function switchTab(tab) {
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${tab}`));
  const [title, sub] = TAB_META[tab] || ["Backend Core", ""];
  $("page-title").textContent = title;
  $("page-subtitle").textContent = sub;
  const fn = window.DemoApp.renderers[tab];
  if (typeof fn === "function") fn();
}

function parseEndpoints(spec) {
  const items = [];
  const paths = (spec && spec.paths) || {};
  for (const [path, pathItem] of Object.entries(paths)) {
    for (const [method, op] of Object.entries(pathItem)) {
      if (!["get", "post", "put", "patch", "delete"].includes(method)) continue;
      items.push({
        method: method.toUpperCase(),
        path,
        operationId: op.operationId || `${method}_${path}`,
        tags: op.tags || ["general"],
        summary: op.summary || op.description || "",
        security: op.security || [],
        parameters: op.parameters || [],
      });
    }
  }
  return items.sort((a, b) => a.path.localeCompare(b.path) || a.method.localeCompare(b.method));
}

async function bootstrap() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  const savedTheme = localStorage.getItem("bp-demo-theme") || "dark";
  document.documentElement.setAttribute("data-theme", savedTheme);
  $("theme-toggle").textContent = savedTheme === "dark" ? "تم روشن" : "تم تاریک";
  $("theme-toggle").addEventListener("click", () => {
    const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("bp-demo-theme", next);
    $("theme-toggle").textContent = next === "dark" ? "تم روشن" : "تم تاریک";
  });

  $("console-clear-btn").addEventListener("click", () => {
    window.DemoApp.state.logs = [];
    window.DemoApp.state.selectedLogId = null;
    renderConsole();
  });
  $("console-toggle-btn").addEventListener("click", () => $("console-drawer").classList.toggle("collapsed"));
  $("copy-ps-btn").addEventListener("click", async () => {
    const active = window.DemoApp.state.logs.find((l) => l.id === window.DemoApp.state.selectedLogId);
    if (active) {
      await navigator.clipboard.writeText(active.ps);
      toast("دستور PowerShell کپی شد");
    }
  });
  $("copy-token-btn").addEventListener("click", async () => {
    if (window.DemoApp.state.accessToken) {
      await navigator.clipboard.writeText(window.DemoApp.state.accessToken);
      toast("Bearer Token کپی شد");
    }
  });
  $("topbar-logout-btn").addEventListener("click", async () => {
    await apiCall("POST", "/api/v1/auth/logout", { body: {} });
    window.DemoApp.state.accessToken = "";
    window.DemoApp.state.user = null;
    updateAuthPill();
    toast("خروج انجام شد");
    switchTab("auth");
  });

  const [live, ready, cfg, spec] = await Promise.all([
    apiCall("GET", "/api/v1/health/live", { auth: false }),
    apiCall("GET", "/api/v1/health/ready", { auth: false }),
    apiCall("GET", "/api/v1/config", { auth: false }),
    apiCall("GET", "/openapi.json", { auth: false }),
  ]);
  const st = window.DemoApp.state;
  st.health = { live: live.ok, ready: ready.ok };
  st.config = cfg.ok ? cfg.data : null;
  st.openapi = spec.ok ? spec.data : null;
  st.endpoints = st.openapi ? parseEndpoints(st.openapi) : [];
  $("nav-op-count").textContent = st.endpoints.length ? `${st.endpoints.length} Ops` : "OpenAPI";
  const allOk = live.ok && ready.ok;
  $("health-dot").className = `pulse-dot ${allOk ? "ok" : "err"}`;
  $("health-label").textContent = allOk ? "سرویس سالم و فعال" : "خطا در آماده‌باش";
  updateAuthPill();
  switchTab("overview");
}

window.DemoApp.helpers = { $, uuid, escapeHtml, toast, apiCall, updateAuthPill, switchTab, statusClass };
window.addEventListener("DOMContentLoaded", bootstrap);
