/* Core module panels: Overview, Identity & Sessions, File Manager V4 + V4.1. */
"use strict";

(() => {
  const { state, renderers, helpers } = window.DemoApp;
  const { $, escapeHtml, toast, apiCall, updateAuthPill, switchTab } = helpers;

  function renderOverview() {
    const panel = $("panel-overview");
    const mods = (state.config && state.config.modules) || [];
    panel.innerHTML = `
      <div class="grid-4">
        <div class="card">
          <div class="muted small">Health Live</div>
          <div class="stat-value">${state.health.live ? "OK" : "DOWN"}</div>
          <span class="badge ${state.health.live ? "badge-ok" : "badge-err"}">GET /health/live</span>
        </div>
        <div class="card">
          <div class="muted small">Health Ready</div>
          <div class="stat-value">${state.health.ready ? "READY" : "WAIT"}</div>
          <span class="badge ${state.health.ready ? "badge-ok" : "badge-err"}">GET /health/ready</span>
        </div>
        <div class="card">
          <div class="muted small">ماژول‌های فعال</div>
          <div class="stat-value">${mods.length}</div>
          <span class="badge badge-info">Zero-Business Core</span>
        </div>
        <div class="card">
          <div class="muted small">اندپوینت‌های OpenAPI</div>
          <div class="stat-value">${state.endpoints.length}</div>
          <span class="badge badge-info">85 V4.0 + 35 V4.1</span>
        </div>
      </div>

      <div class="card">
        <div class="row between">
          <div>
            <h2>تست سریع یک‌کلیکه (Live Smoke Run)</h2>
            <p class="muted small" style="margin:0">اجرای واقعی Health → ساخت کاربر تست → ورود → /me → لیست درگاه‌ها → آپلود و دانلود فایل</p>
          </div>
          <button class="btn-primary" id="btn-smoke-run" type="button">اجرای تست کامل</button>
        </div>
        <div id="smoke-results" class="row" style="margin-top:12px"></div>
      </div>

      <div class="card">
        <h2>ماژول‌های فعال پلتفرم</h2>
        <div class="module-grid">
          ${mods.map((m) => `<div class="module-chip"><span>${escapeHtml(m)}</span><span class="badge badge-ok">ON</span></div>`).join("")}
        </div>
      </div>
    `;

    $("btn-smoke-run").addEventListener("click", runSmoke);
  }

  async function runSmoke() {
    const out = $("smoke-results");
    const steps = [];
    const push = (label, ok) => {
      steps.push(`<span class="badge ${ok ? "badge-ok" : "badge-err"}">${escapeHtml(label)}: ${ok ? "PASS" : "FAIL"}</span>`);
      out.innerHTML = steps.join("");
    };
    const rLive = await apiCall("GET", "/api/v1/health/live", { auth: false });
    push("Health", rLive.ok);
    const rProv = await apiCall("GET", "/api/v1/payments/providers", { auth: false });
    push("Providers", rProv.ok);

    if (!state.accessToken) {
      const ok = await quickRegisterLogin();
      push("Auth", ok);
      if (!ok) return;
    } else {
      const me = await apiCall("GET", "/api/v1/me");
      push("Auth /me", me.ok);
    }
    const content = new Blob(["BackendPlatform live smoke check"], { type: "text/plain" });
    const up = await apiCall("POST", "/api/v1/files/upload-url", {
      idempotent: true,
      body: { filename: "smoke.txt", content_type: "text/plain", size: content.size },
    });
    if (!up.ok) return push("UploadURL", false);
    const put = await apiCall("PUT", up.data.url, { auth: false, rawBody: content, contentType: "text/plain" });
    const conf = await apiCall("POST", `/api/v1/files/${up.data.id}/confirm`, { idempotent: true });
    push("Storage 3-Step", put.ok && conf.ok);
    const dl = await apiCall("GET", conf.data.url, { auth: false });
    push("Download", dl.ok);
    toast("تست سریع کامل انجام شد");
  }

  async function quickRegisterLogin() {
    const tag = Math.random().toString(16).slice(2, 8);
    const email = `demo_${tag}@example.com`;
    const password = `StrongPass!${tag}9`;
    const reg = await apiCall("POST", "/api/v1/auth/register", {
      auth: false,
      body: { name: "Demo User", email, password },
    });
    if (!reg.ok) {
      toast("خطا در ثبت‌نام کاربر تست", "err");
      return false;
    }
    const login = await apiCall("POST", "/api/v1/auth/login", {
      auth: false,
      body: { identifier: email, password },
    });
    if (!login.ok) {
      toast("خطا در ورود کاربر تست", "err");
      return false;
    }
    state.accessToken = login.data.access_token;
    const me = await apiCall("GET", "/api/v1/me");
    state.user = me.ok ? me.data : { email };
    updateAuthPill();
    toast(`کاربر ${email} ساخته و وارد شد`);
    return true;
  }

  function renderAuth() {
    const panel = $("panel-auth");
    panel.innerHTML = `
      <div class="card row between">
        <div>
          <h2>ورود سریع برای تست</h2>
          <p class="muted small" style="margin:0">ساخت کاربر تصادفی، دریافت RS256 Bearer Token و ذخیره در نشست دمو</p>
        </div>
        <div class="row">
          <button class="btn-primary" id="btn-quick-auth" type="button">ساخت کاربر تست و ورود خودکار</button>
          <button class="btn-secondary" id="btn-load-me" type="button">دریافت /me</button>
          <button class="btn-secondary" id="btn-load-sessions" type="button">لیست نشست‌ها</button>
        </div>
      </div>

      <div class="grid-2">
        <div class="card stack">
          <h3>ثبت‌نام (POST /api/v1/auth/register)</h3>
          <label class="field">نام<input id="reg-name" value="Ali Test"></label>
          <label class="field">ایمیل<input id="reg-email" type="email" placeholder="user@example.com"></label>
          <label class="field">رمز عبور<input id="reg-pass" type="password" value="StrongPass!12345"></label>
          <button class="btn-primary" id="btn-register" type="button">ثبت‌نام</button>
        </div>
        <div class="card stack">
          <h3>ورود (POST /api/v1/auth/login)</h3>
          <label class="field">ایمیل یا موبایل (identifier)<input id="login-id" placeholder="user@example.com"></label>
          <label class="field">رمز عبور<input id="login-pass" type="password" value="StrongPass!12345"></label>
          <button class="btn-primary" id="btn-login" type="button">ورود و ذخیره توکن</button>
        </div>
      </div>

      <div class="grid-2">
        <div class="card stack">
          <h3>پروفایل فعال (/api/v1/me)</h3>
          <pre class="json-view" id="auth-me-view">${escapeHtml(JSON.stringify(state.user || { status: "not_logged_in" }, null, 2))}</pre>
        </div>
        <div class="card stack">
          <h3>تست OTP ماک (/api/v1/auth/otp/request)</h3>
          <label class="field">مقصد (ایمیل یا 09...)<input id="otp-target" placeholder="09123456789"></label>
          <div class="row">
            <select id="otp-channel" style="flex:1"><option value="sms">sms</option><option value="email">email</option></select>
            <select id="otp-purpose" style="flex:1"><option value="login">login</option><option value="reset">reset</option></select>
          </div>
          <button class="btn-secondary" id="btn-otp-req" type="button">ارسال درخواست OTP</button>
          <div id="sessions-box" class="stack"></div>
        </div>
      </div>
    `;

    $("btn-quick-auth").addEventListener("click", async () => {
      if (await quickRegisterLogin()) renderAuth();
    });
    $("btn-register").addEventListener("click", async () => {
      const r = await apiCall("POST", "/api/v1/auth/register", {
        auth: false,
        body: { name: $("reg-name").value, email: $("reg-email").value, password: $("reg-pass").value },
      });
      toast(r.ok ? "ثبت‌نام انجام شد" : "خطا در ثبت‌نام", r.ok ? "ok" : "err");
      if (r.ok) $("login-id").value = $("reg-email").value;
    });
    $("btn-login").addEventListener("click", async () => {
      const r = await apiCall("POST", "/api/v1/auth/login", {
        auth: false,
        body: { identifier: $("login-id").value, password: $("login-pass").value },
      });
      if (!r.ok) return toast("ورود ناموفق بود", "err");
      state.accessToken = r.data.access_token;
      const me = await apiCall("GET", "/api/v1/me");
      state.user = me.ok ? me.data : null;
      updateAuthPill();
      toast("ورود موفق");
      renderAuth();
    });
    $("btn-load-me").addEventListener("click", async () => {
      const me = await apiCall("GET", "/api/v1/me");
      if (me.ok) { state.user = me.data; updateAuthPill(); $("auth-me-view").textContent = JSON.stringify(me.data, null, 2); }
      else toast("ابتدا وارد شوید", "err");
    });
    $("btn-otp-req").addEventListener("click", async () => {
      const r = await apiCall("POST", "/api/v1/auth/otp/request", {
        auth: false,
        body: { target: $("otp-target").value, channel: $("otp-channel").value, purpose: $("otp-purpose").value },
      });
      toast(r.ok ? "درخواست OTP در آداپتور ماک ثبت شد" : "خطا در OTP", r.ok ? "ok" : "err");
    });
    $("btn-load-sessions").addEventListener("click", async () => {
      const r = await apiCall("GET", "/api/v1/auth/sessions");
      const box = $("sessions-box");
      if (!r.ok) return toast("ابتدا وارد شوید", "err");
      const list = Array.isArray(r.data) ? r.data : [];
      box.innerHTML = list.map((s) => `<div class="row between small"><span>${escapeHtml(s.device)} ${s.current ? "(فعلی)" : ""}</span><button class="btn-danger" data-sid="${escapeHtml(s.id)}">لغو</button></div>`).join("");
      box.querySelectorAll("[data-sid]").forEach((btn) => btn.addEventListener("click", async () => {
        await apiCall("DELETE", `/api/v1/auth/sessions/${btn.dataset.sid}`);
        toast("نشست لغو شد");
        $("btn-load-sessions").click();
      }));
    });
  }

  function renderFiles() {
    const panel = $("panel-files");
    if (!state.accessToken) {
      panel.innerHTML = `<div class="card row between"><span>برای تست مدیریت فایل ابتدا وارد شوید.</span><button class="btn-primary" id="goto-auth">رفتن به ورود</button></div>`;
      $("goto-auth").addEventListener("click", () => switchTab("auth"));
      return;
    }
    panel.innerHTML = `
      <div class="grid-2">
        <div class="card stack">
          <div class="row between"><h2>آپلود سه مرحله‌ای واقعی</h2><button class="btn-secondary" id="btn-refresh-files">به‌روزرسانی لیست</button></div>
          <div class="dropzone" id="file-dropzone">
            <strong>فایل را اینجا رها کنید یا کلیک کنید</strong>
            <div class="muted small">POST /files/upload-url → PUT باینری → POST /files/{id}/confirm</div>
            <input id="file-input" type="file" class="hidden">
          </div>
          <div id="quota-box" class="stack small muted">در حال دریافت سهمیه...</div>
        </div>
        <div class="card stack">
          <h2>پوشه‌ها (GET/POST /files/folders)</h2>
          <div class="row"><input id="folder-name" placeholder="نام پوشه جدید" style="flex:1"><button class="btn-primary" id="btn-create-folder">ساخت پوشه</button></div>
          <div id="folders-list" class="row"></div>
        </div>
      </div>
      <div class="card">
        <h2>فایل‌های من (GET /api/v1/files)</h2>
        <div id="files-table-wrap" class="small muted">در حال بارگذاری...</div>
      </div>
    `;

    const dz = $("file-dropzone");
    const fi = $("file-input");
    dz.addEventListener("click", () => fi.click());
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", (e) => { e.preventDefault(); dz.classList.remove("dragover"); if (e.dataTransfer.files[0]) uploadFile(e.dataTransfer.files[0]); });
    fi.addEventListener("change", () => { if (fi.files[0]) uploadFile(fi.files[0]); });
    $("btn-refresh-files").addEventListener("click", loadFilesData);
    $("btn-create-folder").addEventListener("click", async () => {
      const name = $("folder-name").value.trim();
      if (!name) return;
      const r = await apiCall("POST", "/api/v1/files/folders", { idempotent: true, body: { name } });
      toast(r.ok ? "پوشه ساخته شد" : "خطا در ساخت پوشه", r.ok ? "ok" : "err");
      if (r.ok) { $("folder-name").value = ""; loadFilesData(); }
    });
    loadFilesData();
  }

  async function uploadFile(file) {
    const ctype = file.type || "application/octet-stream";
    const up = await apiCall("POST", "/api/v1/files/upload-url", {
      idempotent: true,
      body: { filename: file.name, content_type: ctype, size: file.size || 1 },
    });
    if (!up.ok) return toast("دریافت Upload URL ناموفق بود", "err");
    const put = await apiCall("PUT", up.data.url, { auth: false, rawBody: file, contentType: ctype });
    if (!put.ok) return toast("آپلود باینری ناموفق بود", "err");
    const conf = await apiCall("POST", `/api/v1/files/${up.data.id}/confirm`, { idempotent: true });
    toast(conf.ok ? `فایل ${file.name} تایید و اسکن شد` : "تایید فایل ناموفق بود", conf.ok ? "ok" : "err");
    loadFilesData();
  }

  async function loadFilesData() {
    const [q, folders, files] = await Promise.all([
      apiCall("GET", "/api/v1/files/quota"),
      apiCall("GET", "/api/v1/files/folders"),
      apiCall("GET", "/api/v1/files"),
    ]);
    if (q.ok) {
      const pct = q.data.hard_limit_bytes ? Math.min(100, Math.round((q.data.used_bytes / q.data.hard_limit_bytes) * 100)) : 0;
      $("quota-box").innerHTML = `<div class="row between"><span>مصرف: ${q.data.used_bytes} B / ${q.data.hard_limit_bytes} B</span><span>${pct}%</span></div><div class="progress-bar"><div class="progress-fill" style="width:${pct}%"></div></div>`;
    }
    const fItems = (folders.ok && folders.data.items) || [];
    $("folders-list").innerHTML = fItems.length
      ? fItems.map((f) => `<span class="badge badge-info">${escapeHtml(f.name)}</span>`).join("")
      : `<span class="muted small">پوشه‌ای وجود ندارد</span>`;

    const items = (files.ok && files.data.items) || [];
    if (!items.length) {
      $("files-table-wrap").innerHTML = `<div class="empty-hint">هنوز فایلی آپلود نشده است.</div>`;
      return;
    }
    $("files-table-wrap").innerHTML = `
      <table class="list-table">
        <thead><tr><th>نام فایل</th><th>سایز</th><th>وضعیت اسکن</th><th>عملیات</th></tr></thead>
        <tbody>${items.map((f) => `
          <tr>
            <td>${escapeHtml(f.filename)}</td>
            <td class="mono">${f.size_bytes} B</td>
            <td><span class="badge ${f.scan_state === "clean" ? "badge-ok" : "badge-warn"}">${escapeHtml(f.scan_state)}</span></td>
            <td class="row">
              <button class="btn-secondary" data-dl="${escapeHtml(f.id)}">دانلود</button>
              <button class="btn-secondary" data-share="${escapeHtml(f.id)}">لینک اشتراک</button>
              <button class="btn-danger" data-del="${escapeHtml(f.id)}">حذف</button>
            </td>
          </tr>`).join("")}
        </tbody>
      </table>`;
    $("files-table-wrap").querySelectorAll("[data-dl]").forEach((b) => b.addEventListener("click", async () => {
      const r = await apiCall("GET", `/api/v1/files/${b.dataset.dl}`);
      if (r.ok && r.data.url) { window.open(r.data.url, "_blank", "noopener"); toast("لینک دانلود باز شد"); }
    }));
    $("files-table-wrap").querySelectorAll("[data-share]").forEach((b) => b.addEventListener("click", async () => {
      const r = await apiCall("POST", `/api/v1/files/${b.dataset.share}/shares`, {
        idempotent: true,
        body: { share_type: "signed_link", permission: "download", expires_in_seconds: 3600 },
      });
      toast(r.ok ? "لینک اشتراک ساخته شد (کنسول پایین)" : "خطا در ساخت اشتراک", r.ok ? "ok" : "err");
    }));
    $("files-table-wrap").querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", async () => {
      const r = await apiCall("DELETE", `/api/v1/files/${b.dataset.del}`, { idempotent: true });
      if (r.ok) { toast("فایل حذف نرم (Soft Delete) شد"); loadFilesData(); }
    }));
  }

  renderers.overview = renderOverview;
  renderers.auth = renderAuth;
  renderers.files = renderFiles;
  helpers.quickRegisterLogin = quickRegisterLogin;
})();
