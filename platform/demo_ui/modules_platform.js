/* Platform module panels: Billing, AI & Knowledge, Realtime WSS, MCP, OpenAPI Explorer. */
"use strict";

(() => {
  const { state, renderers, helpers } = window.DemoApp;
  const { $, escapeHtml, toast, apiCall, switchTab } = helpers;

  async function mintDevTokens() {
    const r = await apiCall("POST", "/demo/api/mint-dev-tokens", { auth: false, body: {} });
    if (r.ok) {
      state.mcpToken = r.data.mcp_token || "";
      state.serviceToken = r.data.service_token || "";
      toast("توکن‌های توسعه محلی (MCP + Service) صادر شد");
    } else {
      toast("خطا در صدور توکن‌های محلی", "err");
    }
    return r.ok;
  }

  function renderBilling() {
    const panel = $("panel-billing");
    panel.innerHTML = `
      <div class="card row between">
        <div><h2>درگاه‌های پرداخت (ZarinPal / Zibal / NextPay)</h2><span class="muted small">مبالغ به ریال صحیح (int64 IRR) — آداپتورهای Mock فعال</span></div>
        <button class="btn-secondary" id="btn-mint-svc">صدور Service Token محلی</button>
      </div>
      <div class="card"><div id="providers-list" class="row">در حال بارگذاری...</div></div>
      <div class="grid-2">
        <div class="card stack">
          <h3>۱) ایجاد Intent (POST /internal/intents)</h3>
          <label class="field">subject<input id="bill-subject" value="demo_order"></label>
          <label class="field">reference<input id="bill-ref" value="REF-${Date.now().toString().slice(-6)}"></label>
          <label class="field">مبلغ (ریال IRR)<input id="bill-amount" type="number" value="50000"></label>
          <button class="btn-primary" id="btn-create-intent">ایجاد Intent</button>
        </div>
        <div class="card stack">
          <h3>۲) شروع پرداخت و استعلام</h3>
          <label class="field">Intent ID<input id="bill-intent-id" value="${escapeHtml(state.lastIntentId)}"></label>
          <label class="field">درگاه<select id="bill-provider"><option value="zarinpal">zarinpal</option><option value="zibal">zibal</option><option value="nextpay">nextpay</option></select></label>
          <div class="row">
            <button class="btn-primary" id="btn-init-pay">شروع پرداخت</button>
            <button class="btn-secondary" id="btn-status-pay">استعلام وضعیت</button>
          </div>
        </div>
      </div>
    `;
    apiCall("GET", "/api/v1/payments/providers", { auth: false }).then((r) => {
      const list = (r.ok && Array.isArray(r.data) ? r.data : []);
      $("providers-list").innerHTML = list.map((p) => `<span class="badge badge-ok">${escapeHtml(p.id)} · ${escapeHtml(p.name)}</span>`).join("");
    });
    $("btn-mint-svc").addEventListener("click", mintDevTokens);
    $("btn-create-intent").addEventListener("click", async () => {
      if (!state.serviceToken && !(await mintDevTokens())) return;
      const r = await apiCall("POST", "/api/v1/internal/intents", {
        idempotent: true,
        headers: { Authorization: `Bearer ${state.serviceToken}` },
        body: { subject: $("bill-subject").value, reference: $("bill-ref").value, amount: Number($("bill-amount").value) },
      });
      if (r.ok && r.data.id) { state.lastIntentId = r.data.id; $("bill-intent-id").value = r.data.id; toast("Intent ایجاد شد"); }
      else toast("خطا در ایجاد Intent", "err");
    });
    $("btn-init-pay").addEventListener("click", async () => {
      const id = $("bill-intent-id").value.trim();
      if (!id) return toast("ابتدا Intent بسازید", "err");
      const r = await apiCall("POST", `/api/v1/intents/${id}/payments`, {
        idempotent: true,
        body: { provider: $("bill-provider").value },
      });
      toast(r.ok ? "پرداخت آغاز شد (مشاهده redirect_url در کنسول)" : "خطا یا نیاز به ورود کاربر", r.ok ? "ok" : "err");
    });
    $("btn-status-pay").addEventListener("click", async () => {
      const id = $("bill-intent-id").value.trim();
      if (!id) return;
      await apiCall("GET", `/api/v1/intents/${id}/status`);
    });
  }

  function renderAI() {
    const panel = $("panel-ai");
    if (!state.accessToken) {
      panel.innerHTML = `<div class="card row between"><span>برای تست AI و Knowledge ابتدا وارد شوید.</span><button class="btn-primary" id="ai-goto-auth">رفتن به ورود</button></div>`;
      $("ai-goto-auth").addEventListener("click", () => switchTab("auth"));
      return;
    }
    panel.innerHTML = `
      <div class="grid-2">
        <div class="card stack">
          <h3>اجرای AI Gateway (POST /api/v1/ai/runs)</h3>
          <label class="field">Task (Strict 4-value Enum)<select id="ai-task"><option value="summarize">summarize</option><option value="explain_metrics">explain_metrics</option><option value="search_knowledge">search_knowledge</option><option value="draft_report">draft_report</option></select></label>
          <label class="field">پیام<textarea id="ai-msg">وضعیت فعلی پلتفرم را خلاصه کن.</textarea></label>
          <div class="row">
            <button class="btn-primary" id="btn-ai-run">اجرای تسک AI</button>
            <button class="btn-secondary" id="btn-ai-usage">مصرف توکن (/ai/usage)</button>
          </div>
        </div>
        <div class="card stack">
          <h3>پایگاه دانش و RAG (/api/v1/knowledge/search)</h3>
          <label class="field">عبارت جست‌وجو<input id="kb-query" value="platform architecture"></label>
          <div class="row">
            <button class="btn-primary" id="btn-kb-search">جست‌وجوی RAG</button>
            <button class="btn-secondary" id="btn-kb-list">لیست اسناد</button>
          </div>
          <pre class="json-view" id="ai-out-box">{}</pre>
        </div>
      </div>
    `;
    $("btn-ai-run").addEventListener("click", async () => {
      const r = await apiCall("POST", "/api/v1/ai/runs", {
        idempotent: true,
        body: { task: $("ai-task").value, message: $("ai-msg").value, resource_ids: [] },
      });
      $("ai-out-box").textContent = JSON.stringify(r.data, null, 2);
      toast(r.ok ? `Run ثبت شد (${r.data.state})` : "خطا در AI", r.ok ? "ok" : "err");
    });
    $("btn-ai-usage").addEventListener("click", async () => {
      const r = await apiCall("GET", "/api/v1/ai/usage");
      $("ai-out-box").textContent = JSON.stringify(r.data, null, 2);
    });
    $("btn-kb-search").addEventListener("click", async () => {
      const r = await apiCall("POST", "/api/v1/knowledge/search", { idempotent: true, body: { query: $("kb-query").value, limit: 5 } });
      $("ai-out-box").textContent = JSON.stringify(r.data, null, 2);
    });
    $("btn-kb-list").addEventListener("click", async () => {
      const r = await apiCall("GET", "/api/v1/knowledge/documents");
      $("ai-out-box").textContent = JSON.stringify(r.data, null, 2);
    });
  }

  function renderRealtime() {
    const panel = $("panel-realtime");
    panel.innerHTML = `
      <div class="card stack">
        <div class="row between">
          <div><h2>وب‌سوکت زنده (/api/v1/realtime/ws)</h2><span class="muted small">تیکت یک‌بارمصرف ← ارسال فریم اول auth ← دریافت ready و ping/pong</span></div>
          <span class="badge ${state.ws ? "badge-ok" : "badge-muted"}" id="ws-state">${state.ws ? "CONNECTED" : "DISCONNECTED"}</span>
        </div>
        <div class="row">
          <button class="btn-primary" id="btn-ws-connect">دریافت تیکت و اتصال</button>
          <button class="btn-secondary" id="btn-ws-ping">ارسال Ping</button>
          <button class="btn-danger" id="btn-ws-close">قطع اتصال</button>
        </div>
        <div class="ws-log" id="ws-log"><div class="muted">لاگ فریم‌های WebSocket اینجا نمایش داده می‌شود...</div></div>
      </div>
    `;
    const logFrame = (dir, payload) => {
      const el = $("ws-log");
      if (!el) return;
      const line = document.createElement("div");
      line.textContent = `[${new Date().toLocaleTimeString("en-GB")}] ${dir} ${typeof payload === "string" ? payload : JSON.stringify(payload)}`;
      el.appendChild(line);
      el.scrollTop = el.scrollHeight;
    };
    $("btn-ws-connect").addEventListener("click", async () => {
      if (!state.accessToken) return toast("ابتدا از تب Auth وارد شوید", "err");
      const t = await apiCall("POST", "/api/v1/realtime/tickets", { body: {} });
      if (!t.ok || !t.data.ticket) return toast("خطا در دریافت تیکت", "err");
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      const ws = new WebSocket(`${proto}//${window.location.host}/api/v1/realtime/ws`);
      state.ws = ws;
      ws.onopen = () => {
        $("ws-state").textContent = "CONNECTED";
        $("ws-state").className = "badge badge-ok";
        const authFrame = { type: "auth", ticket: t.data.ticket };
        ws.send(JSON.stringify(authFrame));
        logFrame("→", { type: "auth", ticket: "***" });
      };
      ws.onmessage = (ev) => logFrame("←", ev.data);
      ws.onclose = (ev) => {
        state.ws = null;
        if ($("ws-state")) { $("ws-state").textContent = `CLOSED (${ev.code})`; $("ws-state").className = "badge badge-warn"; }
        logFrame("!", `closed code=${ev.code} reason=${ev.reason || "-"}`);
      };
    });
    $("btn-ws-ping").addEventListener("click", () => {
      if (!state.ws) return toast("اتصال برقرار نیست", "err");
      const frame = { type: "ping", ts: Date.now() };
      state.ws.send(JSON.stringify(frame));
      logFrame("→", frame);
    });
    $("btn-ws-close").addEventListener("click", () => { if (state.ws) state.ws.close(); });
  }

  function renderMcp() {
    const panel = $("panel-mcp");
    panel.innerHTML = `
      <div class="card row between">
        <div><h2>MCP Streamable HTTP (/mcp)</h2><span class="muted small">احراز هویت OAuth 2.1 RS256 با aud="mcp" (توکن غیر ادمین: 5 ابزار public/user از 10 ابزار)</span></div>
        <div class="row">
          <button class="btn-secondary" id="btn-mcp-mint">صدور توکن MCP</button>
          <button class="btn-primary" id="btn-mcp-list">دریافت tools/list</button>
        </div>
      </div>
      <div class="card stack"><h3>ابزارهای در دسترس</h3><div id="mcp-tools-grid" class="tool-grid"><span class="muted small">ابتدا روی «دریافت tools/list» کلیک کنید.</span></div></div>
      <div class="card stack"><h3>خروجی JSON-RPC</h3><pre class="json-view" id="mcp-output">{}</pre></div>
    `;
    $("btn-mcp-mint").addEventListener("click", mintDevTokens);
    $("btn-mcp-list").addEventListener("click", async () => {
      if (!state.mcpToken && !(await mintDevTokens())) return;
      const r = await apiCall("POST", "/mcp", {
        auth: false,
        headers: { Authorization: `Bearer ${state.mcpToken}` },
        body: { jsonrpc: "2.0", id: 1, method: "tools/list", params: {} },
      });
      $("mcp-output").textContent = JSON.stringify(r.data, null, 2);
      const tools = (r.data && r.data.result && r.data.result.tools) || [];
      $("mcp-tools-grid").innerHTML = tools.map((t) => `<button class="tool-card" data-tool="${escapeHtml(t.name)}"><strong>${escapeHtml(t.name)}</strong><div class="muted small">${escapeHtml(t.description || "")}</div></button>`).join("");
      $("mcp-tools-grid").querySelectorAll("[data-tool]").forEach((btn) => btn.addEventListener("click", async () => {
        const res = await apiCall("POST", "/mcp", {
          auth: false,
          headers: { Authorization: `Bearer ${state.mcpToken}` },
          body: { jsonrpc: "2.0", id: Date.now(), method: "tools/call", params: { name: btn.dataset.tool, arguments: {} } },
        });
        $("mcp-output").textContent = JSON.stringify(res.data, null, 2);
      }));
    });
  }

  function renderExplorer() {
    const panel = $("panel-explorer");
    panel.innerHTML = `
      <div class="grid-2">
        <div class="card stack">
          <div class="row between"><h3>همه اندپوینت‌ها (${state.endpoints.length})</h3><input id="ep-search" placeholder="جست‌وجوی مسیر یا نام..." style="max-width:220px"></div>
          <div id="ep-list" class="endpoint-list"></div>
        </div>
        <div class="card stack">
          <h3>اجرای مستقیم درخواست</h3>
          <div class="row">
            <select id="exp-method" style="width:110px"><option>GET</option><option>POST</option><option>PUT</option><option>PATCH</option><option>DELETE</option></select>
            <input id="exp-path" value="/api/v1/config" style="flex:1" class="mono">
          </div>
          <label class="field">JSON Body (اختیاری)<textarea id="exp-body" class="mono" placeholder='{"key":"value"}'></textarea></label>
          <label class="row small"><input type="checkbox" id="exp-idem" style="width:auto"> افزودن خودکار Idempotency-Key</label>
          <button class="btn-primary" id="btn-exp-send">ارسال درخواست</button>
          <pre class="json-view" id="exp-out">{}</pre>
        </div>
      </div>
    `;
    const draw = () => {
      const q = ($("ep-search").value || "").trim().toLowerCase();
      const filtered = state.endpoints.filter((e) => !q || e.path.toLowerCase().includes(q) || e.operationId.toLowerCase().includes(q));
      $("ep-list").innerHTML = filtered.map((e) => `<button class="ep-item" data-m="${e.method}" data-p="${escapeHtml(e.path)}"><span class="m-${e.method.toLowerCase()}">${e.method}</span><span>${escapeHtml(e.path)}</span><span class="muted">${escapeHtml(e.tags[0] || "")}</span></button>`).join("");
      $("ep-list").querySelectorAll(".ep-item").forEach((el) => el.addEventListener("click", () => {
        $("exp-method").value = el.dataset.m;
        $("exp-path").value = el.dataset.p;
      }));
    };
    $("ep-search").addEventListener("input", draw);
    $("btn-exp-send").addEventListener("click", async () => {
      let body;
      const raw = $("exp-body").value.trim();
      if (raw) { try { body = JSON.parse(raw); } catch { return toast("JSON Body نامعتبر است", "err"); } }
      const r = await apiCall($("exp-method").value, $("exp-path").value.trim(), { body, idempotent: $("exp-idem").checked });
      $("exp-out").textContent = JSON.stringify(r.data, null, 2);
    });
    draw();
  }

  renderers.billing = renderBilling;
  renderers.ai = renderAI;
  renderers.realtime = renderRealtime;
  renderers.mcp = renderMcp;
  renderers.explorer = renderExplorer;
})();
