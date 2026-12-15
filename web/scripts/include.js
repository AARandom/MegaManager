document.addEventListener("DOMContentLoaded", () => {
  const savedTheme = localStorage.getItem('mm-theme') || 'dark';
  document.documentElement.setAttribute('data-mdb-theme', savedTheme);
  document.documentElement.setAttribute('data-bs-theme', savedTheme);

  const uiOverlay = document.createElement("div");
  uiOverlay.id = "globalSystemOverlay";
  uiOverlay.innerHTML = `
    <div id="bootSpinner" style="display:none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.85); z-index: 9999; flex-direction: column; align-items: center; justify-content: center; backdrop-filter: blur(5px);">
      <div class="spinner-border text-info mb-3" style="width: 3rem; height: 3rem;" role="status"></div>
      <h4 class="fw-bold text-white mb-1">MegaManager Is Initialising</h4>
      <p class="text-info small opacity-75">Syncing accounts and verifying cloud sessions...</p>
    </div>
    <div id="updateBanner" style="display:none; position: fixed; top: 0; left: 0; width: 100%; z-index: 9998; background: #38bdf8; color: #05202b; padding: 10px 16px; text-align: center; font-weight: 600;">
      <span id="updateBannerText"></span>
      <button id="updateBannerDismiss" style="margin-left: 12px; border: none; background: transparent; color: #05202b; font-weight: 700; cursor: pointer;">&times;</button>
    </div>
    <div id="setupPromptOverlay" style="display:none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); z-index: 9997; align-items: center; justify-content: center;">
      <div class="card shadow-4" style="max-width: 480px; margin: 16px;">
        <div class="card-body p-4">
          <h5 class="card-title fw-bold">Welcome to MegaManager</h5>
          <p class="card-text text-muted">
            No accounts or monitored folders are configured yet. Head to Settings to
            point MegaManager at your MegaCMD/rclone installs (auto-detect works for
            most setups) and add the folders you want it to manage.
          </p>
          <div class="d-flex justify-content-end gap-2">
            <button id="setupPromptDismiss" type="button" class="btn btn-sm btn-outline-secondary">Not now</button>
            <a href="/settings.html" class="btn btn-sm btn-primary">Go to Settings</a>
          </div>
        </div>
      </div>
    </div>
  `;
  document.body.appendChild(uiOverlay);

  document.getElementById("updateBannerDismiss").addEventListener("click", () => {
    document.getElementById("updateBanner").style.display = "none";
    sessionStorage.setItem("mm-update-dismissed", "1");
  });

  document.getElementById("setupPromptDismiss").addEventListener("click", () => {
    document.getElementById("setupPromptOverlay").style.display = "none";
    sessionStorage.setItem("mm-setup-prompt-dismissed", "1");
  });

  pollSystemStatus();
  setInterval(pollSystemStatus, 3000);

  const navbarTarget = document.getElementById("navbarLinks");
  if (navbarTarget) {
    fetch("navbar/links.html")
      .then((res) => res.text())
      .then((html) => {
        navbarTarget.innerHTML = html;
        const currentPage = window.location.pathname.split("/").pop().replace(".html", "") || 'index';
        const links = navbarTarget.querySelectorAll(".nav-link[data-page]");
        links.forEach((link) => {
          if (link.dataset.page === currentPage) link.classList.add("active");
        });

        checkPendingAccounts();
        setInterval(checkPendingAccounts, 15000);
      });
  }
});

window.pollSystemStatus = function () {
  fetch("/api/status")
    .then(res => res.json())
    .then(state => {
      const bootSpinner = document.getElementById("bootSpinner");
      if (bootSpinner) {
        bootSpinner.style.display = state.booting ? "flex" : "none";
      }

      const uploadBadge = document.getElementById("globalUploadBadge");
      const totalTransfers = (state.active_count || 0) + (state.queued_count || 0);
      if (uploadBadge) {
        if (totalTransfers > 0) {
          uploadBadge.textContent = totalTransfers;
          uploadBadge.style.display = "inline-block";
        } else {
          uploadBadge.style.display = "none";
        }
      }

      const updateBanner = document.getElementById("updateBanner");
      if (updateBanner && state.update_applied && sessionStorage.getItem("mm-update-dismissed") !== "1") {
        document.getElementById("updateBannerText").textContent =
          `Updated to v${state.update_version} - restart the server to apply it.`;
        updateBanner.style.display = "block";
      }

      const setupPrompt = document.getElementById("setupPromptOverlay");
      const currentPage = window.location.pathname.split("/").pop();
      const skipPage = currentPage === "settings.html" || currentPage === "login.html";
      if (setupPrompt && !skipPage) {
        setupPrompt.style.display =
          state.needs_setup && sessionStorage.getItem("mm-setup-prompt-dismissed") !== "1" ? "flex" : "none";
      }
    })
    .catch(err => console.error("Status polling failed:", err));
}

window.checkPendingAccounts = function () {
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: "command=account_get_pending"
  })
    .then(res => res.json())
    .then(data => {
      const navItem = document.getElementById("verifyNavLink");
      const badge = document.getElementById("pendingVerifyBadge");
      if (!navItem || !badge) return;

      if (data.status === 200 && data.accounts.length > 0) {
        navItem.style.display = "block";
        badge.textContent = data.accounts.length;
        badge.style.display = "block";
      } else {
        navItem.style.display = "none";
      }
    })
    .catch(err => console.error("Verify check failed:", err));
}

window.toggleTheme = function () {
  const current = document.documentElement.getAttribute('data-mdb-theme') || 'dark';
  const next = current === 'dark' ? 'light' : 'dark';
  
  document.documentElement.setAttribute('data-mdb-theme', next);
  document.documentElement.setAttribute('data-bs-theme', next); // Support newer Bootstrap versions
  localStorage.setItem('mm-theme', next);
};

window.initFilterPanel = function (toggleId, panelId, chevronId) {
  const toggle = document.getElementById(toggleId);
  const panel = document.getElementById(panelId);
  const chevron = chevronId ? document.getElementById(chevronId) : null;
  if (!toggle || !panel) return;

  const setOpen = (open) => {
    panel.classList.toggle("show", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (chevron) chevron.classList.toggle("rotated", open);
  };

  toggle.addEventListener("click", () => setOpen(!panel.classList.contains("show")));
  toggle.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      setOpen(!panel.classList.contains("show"));
    }
  });
};

window.updateFilterBadge = function (badgeId, count) {
  const badge = document.getElementById(badgeId);
  if (!badge) return;
  if (count > 0) {
    badge.textContent = count;
    badge.classList.remove("d-none");
  } else {
    badge.classList.add("d-none");
  }
};

window.showToast = function (message, color = "bg-success") {
  const toastEl = document.getElementById("universalToast");
  const toastBody = document.getElementById("universalToastBody");
  if (!toastEl || !toastBody) return;
  toastEl.className = `toast fade ${color} border-0`;
  toastBody.textContent = message;
  const t = new mdb.Toast(toastEl, { delay: 8000, autohide: true });
  t.show();
};

/* ------------------------------------------------------------------------------------
 * Background tasks dock - a collapsible panel (bottom-left, every page) showing what the
 * server is working on (account refresh, local scan, cloud reorganise ...), upload status
 * and the live log stream. Jobs are tracked server-side, so they survive a page refresh.
 * ---------------------------------------------------------------------------------- */
(function () {
  if (/login\.html$/.test(window.location.pathname)) return;

  const LS_KEY = "mm-dock";
  let ui = { open: false, tab: "tasks" };
  try { ui = Object.assign(ui, JSON.parse(localStorage.getItem(LS_KEY) || "{}")); } catch (e) {}
  const saveUi = () => { try { localStorage.setItem(LS_KEY, JSON.stringify(ui)); } catch (e) {} };

  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtElapsed = (s) => {
    s = Math.max(0, Math.round(s));
    const m = Math.floor(s / 60), h = Math.floor(m / 60);
    return h ? `${h}h ${m % 60}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
  };

  const css = document.createElement("style");
  css.textContent = `
    .mm-dock { position: fixed; left: 16px; bottom: 16px; z-index: 1040; font-size: 0.82rem; color: #e5e7eb; }
    .mm-dock-pill { display: flex; align-items: center; gap: 8px; border: 1px solid rgba(255,255,255,.14); background: rgba(18,20,29,.92);
      backdrop-filter: blur(14px); color: #e5e7eb; border-radius: 999px; padding: 7px 14px; cursor: pointer; box-shadow: 0 6px 24px rgba(0,0,0,.4); }
    .mm-dock-pill:hover { border-color: rgba(56,189,248,.6); }
    .mm-dock-count { background: #38bdf8; color: #05202b; font-weight: 700; border-radius: 999px; padding: 0 7px; font-size: .72rem; }
    .mm-dock-panel { display: none; width: 390px; max-width: calc(100vw - 32px); background: rgba(18,20,29,.95); backdrop-filter: blur(16px);
      border: 1px solid rgba(255,255,255,.12); border-radius: 14px; box-shadow: 0 10px 40px rgba(0,0,0,.5); overflow: hidden; }
    .mm-dock.open .mm-dock-panel { display: block; }
    .mm-dock.open .mm-dock-pill { display: none; }
    .mm-dock-head { display: flex; align-items: center; justify-content: space-between; padding: 8px 10px; border-bottom: 1px solid rgba(255,255,255,.08); }
    .mm-dock-tabs { display: flex; gap: 4px; }
    .mm-dock-tab, .mm-dock-iconbtn { border: 0; background: transparent; color: #9ca3af; border-radius: 8px; padding: 4px 10px; cursor: pointer; font-weight: 600; }
    .mm-dock-tab.active { background: rgba(56,189,248,.16); color: #38bdf8; }
    .mm-dock-tab:hover, .mm-dock-iconbtn:hover { color: #fff; }
    .mm-dock-body { display: none; max-height: min(52vh, 420px); overflow-y: auto; padding: 8px 10px; }
    .mm-dock-body.active { display: block; }
    .mm-dock-foot { display: flex; justify-content: flex-end; padding: 6px 10px; border-top: 1px solid rgba(255,255,255,.08); }
    .mm-dock-foot button { border: 0; background: transparent; color: #9ca3af; font-size: .75rem; cursor: pointer; }
    .mm-dock-foot button:hover { color: #fff; }
    .mm-job { padding: 8px 0; border-bottom: 1px solid rgba(255,255,255,.06); }
    .mm-job:last-child { border-bottom: 0; }
    .mm-job-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .mm-job-title { font-weight: 600; color: #fff; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .mm-job-time { color: #6b7280; font-size: .72rem; flex-shrink: 0; }
    .mm-job-msg { color: #9ca3af; font-size: .75rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 2px; }
    .mm-job-bar { height: 5px; border-radius: 3px; background: rgba(255,255,255,.08); overflow: hidden; margin-top: 6px; }
    .mm-job-bar > div { height: 100%; width: 0; background: #38bdf8; border-radius: 3px; transition: width .8s ease; }
    .mm-job-bar.indeterminate > div { width: 40% !important; animation: mm-slide 1.3s ease-in-out infinite; }
    @keyframes mm-slide { 0% { margin-left: -40%; } 100% { margin-left: 100%; } }
    .mm-job.finished .mm-job-title { color: #9ca3af; }
    .mm-job.finished .mm-job-bar > div { background: #34d399; }
    .mm-job.error .mm-job-bar > div { background: #f87171; }
    .mm-job.paused .mm-job-bar > div { background: #fbbf24; }
    .mm-dock-empty { color: #6b7280; text-align: center; padding: 18px 0; }
    .mm-log { font-family: SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: .72rem; line-height: 1.4; padding: 2px 0; display: flex; gap: 6px; }
    .mm-log-time { color: #6b7280; flex-shrink: 0; }
    .mm-log-lvl { flex-shrink: 0; font-weight: 700; }
    .mm-log-msg { color: #cbd5e1; word-break: break-word; overflow-wrap: anywhere; }
    .mm-lvl-ERROR { color: #f87171; } .mm-lvl-SUCCESS { color: #34d399; } .mm-lvl-WARNING { color: #fbbf24; }
    .mm-lvl-TRANSFER, .mm-lvl-PROGRESS { color: #38bdf8; } .mm-lvl-QUEUE { color: #a78bfa; } .mm-lvl-INFO, .mm-lvl-AUTH { color: #9ca3af; }
  `;
  document.head.appendChild(css);

  const root = document.createElement("div");
  root.className = "mm-dock";
  root.innerHTML = `
    <button class="mm-dock-pill" id="mmDockPill" title="Background tasks">
      <i class="fas fa-list-check" id="mmDockIcon"></i><span>Background tasks</span><span class="mm-dock-count" id="mmDockCount" style="display:none"></span>
    </button>
    <div class="mm-dock-panel">
      <div class="mm-dock-head">
        <div class="mm-dock-tabs">
          <button class="mm-dock-tab" data-tab="tasks">Tasks</button>
          <button class="mm-dock-tab" data-tab="logs">Logs</button>
        </div>
        <button class="mm-dock-iconbtn" id="mmDockClose" title="Collapse"><i class="fas fa-chevron-down"></i></button>
      </div>
      <div class="mm-dock-body" id="mmDockTasks" data-tab="tasks"></div>
      <div class="mm-dock-body" id="mmDockLogs" data-tab="logs"></div>
      <div class="mm-dock-foot"><button id="mmDockClear"></button></div>
    </div>`;

  const els = {};
  function applyUi() {
    root.classList.toggle("open", !!ui.open);
    root.querySelectorAll(".mm-dock-tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === ui.tab));
    root.querySelectorAll(".mm-dock-body").forEach((b) => b.classList.toggle("active", b.dataset.tab === ui.tab));
    els.clear.textContent = ui.tab === "tasks" ? "Clear finished" : "Clear logs";
  }

  const jobEls = new Map();
  let lastStatus = null;   // job id -> status from the previous poll (null until first poll)
  let lastLogSig = "";

  function jobTitleIcon(job) {
    if (job.status === "running") return '<i class="fas fa-circle-notch fa-spin text-info me-2"></i>';
    if (job.status === "error") return '<i class="fas fa-circle-exclamation text-danger me-2"></i>';
    return '<i class="fas fa-circle-check text-success me-2"></i>';
  }

  function upsertRow(key, order, cls, titleHtml, timeText, message, pct, indeterminate) {
    let row = jobEls.get(key);
    if (!row) {
      row = document.createElement("div");
      row.innerHTML = `<div class="mm-job-top"><div class="mm-job-title"></div><div class="mm-job-time"></div></div>
        <div class="mm-job-msg"></div><div class="mm-job-bar"><div></div></div>`;
      jobEls.set(key, row);
    }
    row.className = "mm-job " + cls;
    const [title, time, msg, bar] = [".mm-job-title", ".mm-job-time", ".mm-job-msg", ".mm-job-bar"].map((s) => row.querySelector(s));
    if (title.innerHTML !== titleHtml) title.innerHTML = titleHtml;
    time.textContent = timeText;
    msg.textContent = message || "";
    msg.style.display = message ? "" : "none";
    bar.classList.toggle("indeterminate", !!indeterminate);
    bar.firstElementChild.style.width = indeterminate ? "" : `${Math.max(0, Math.min(100, pct))}%`;
    row.dataset.order = order;
    return row;
  }

  function renderTasks(data) {
    const rows = [];
    const up = data.uploads || {};
    const upTotal = (up.active || 0) + (up.queued || 0);
    if (upTotal > 0 || up.paused) {
      const title = `<i class="fas ${up.paused ? "fa-pause text-warning" : "fa-arrow-up text-info"} me-2"></i><a href="/uploads.html" style="color:inherit;text-decoration:none">Uploads${up.paused ? " (paused)" : ""}</a>`;
      const msg = `${up.active || 0} uploading, ${up.queued || 0} queued`;
      rows.push(upsertRow("uploads", 0, up.paused ? "paused" : "", title, "", msg, 100, !up.paused && (up.active || 0) > 0));
    } else {
      jobEls.delete("uploads");
    }

    const seen = new Set(["uploads"]);
    (data.jobs || []).forEach((job, i) => {
      const key = "j" + job.id;
      seen.add(key);
      const running = job.status === "running";
      const hasTotal = job.total && job.total > 0;
      const pct = running ? (hasTotal ? (job.current / job.total) * 100 : 0) : 100;
      const elapsed = ((running ? data.now : job.finished) || data.now) - job.started;
      const timeText = running && hasTotal ? `${job.current}/${job.total} · ${fmtElapsed(elapsed)}` : fmtElapsed(elapsed);
      rows.push(upsertRow(key, i + 1, running ? "" : (job.status === "error" ? "finished error" : "finished"),
        jobTitleIcon(job) + esc(job.label), timeText, job.message, pct, running && !hasTotal));
    });
    Array.from(jobEls.keys()).forEach((k) => { if (!seen.has(k)) jobEls.delete(k); });

    rows.sort((a, b) => Number(a.dataset.order) - Number(b.dataset.order));
    if (rows.length === 0) {
      if (!els.tasks.querySelector(".mm-dock-empty")) els.tasks.innerHTML = '<div class="mm-dock-empty">Nothing running right now.</div>';
    } else {
      const empty = els.tasks.querySelector(".mm-dock-empty");
      if (empty) empty.remove();
      rows.forEach((r) => els.tasks.appendChild(r));
      Array.from(els.tasks.children).forEach((c) => { if (!rows.includes(c)) c.remove(); });
    }
  }

  const PROGRESS_RE = /^#(\d+)\s+(\d+)%\s+\(([^)]+)\)\s*@\s*(.+)$/;
  function renderLogs(logs) {
    const sig = logs.length + "|" + (logs.length ? logs[logs.length - 1].time + logs[logs.length - 1].message : "");
    if (sig === lastLogSig) return;
    lastLogSig = sig;
    const near = els.logs.scrollHeight - els.logs.scrollTop - els.logs.clientHeight < 50;
    const latest = new Map();
    const lines = [];
    logs.forEach((l) => {
      const m = l.level === "PROGRESS" && PROGRESS_RE.exec(l.message);
      if (m) latest.set(m[1], { id: m[1], pct: m[2], size: m[3], speed: m[4], time: l.time });
      else lines.push(l);
    });
    let html = lines.map((l) => `<div class="mm-log"><span class="mm-log-time">${esc(l.time)}</span><span class="mm-log-lvl mm-lvl-${esc(l.level)}">${esc(l.level)}</span><span class="mm-log-msg">${esc(l.message)}</span></div>`).join("");
    latest.forEach((p) => {
      html += `<div class="mm-log"><span class="mm-log-time">${esc(p.time)}</span><span class="mm-log-lvl mm-lvl-PROGRESS">LIVE</span><span class="mm-log-msg">#${esc(p.id)} · ${esc(p.pct)}% · ${esc(p.size)} @ ${esc(p.speed)}</span></div>`;
    });
    els.logs.innerHTML = html || '<div class="mm-dock-empty">No log events yet.</div>';
    if (near) els.logs.scrollTop = els.logs.scrollHeight;
  }

  function updatePill(data) {
    const running = (data.jobs || []).filter((j) => j.status === "running").length;
    const up = data.uploads || {};
    const count = running + ((up.active || 0) > 0 ? 1 : 0);
    els.count.style.display = count > 0 ? "inline-block" : "none";
    els.count.textContent = count;
    els.icon.className = count > 0 ? "fas fa-circle-notch fa-spin text-info" : "fas fa-list-check";
  }

  function detectFinished(data) {
    const current = {};
    (data.jobs || []).forEach((j) => { current[j.id] = j.status; });
    if (lastStatus) {
      (data.jobs || []).forEach((j) => {
        if (lastStatus[j.id] === "running" && j.status !== "running") {
          window.dispatchEvent(new CustomEvent("mm-job-finished", { detail: j }));
        }
      });
    }
    lastStatus = current;
  }

  let inFlight = false;
  function poll() {
    if (inFlight || document.hidden) return;
    inFlight = true;
    fetch("/api/jobs")
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (!data) return;
        detectFinished(data);
        updatePill(data);
        renderTasks(data);
        renderLogs(data.logs || []);
      })
      .catch(() => {})
      .finally(() => { inFlight = false; });
  }
  window.mmDockRefresh = poll;

  function init() {
    document.body.appendChild(root);
    els.tasks = root.querySelector("#mmDockTasks");
    els.logs = root.querySelector("#mmDockLogs");
    els.count = root.querySelector("#mmDockCount");
    els.icon = root.querySelector("#mmDockIcon");
    els.clear = root.querySelector("#mmDockClear");
    root.querySelector("#mmDockPill").addEventListener("click", () => { ui.open = true; saveUi(); applyUi(); poll(); });
    root.querySelector("#mmDockClose").addEventListener("click", () => { ui.open = false; saveUi(); applyUi(); });
    root.querySelectorAll(".mm-dock-tab").forEach((b) => b.addEventListener("click", () => { ui.tab = b.dataset.tab; saveUi(); applyUi(); }));
    els.clear.addEventListener("click", () => {
      const body = ui.tab === "tasks" ? "command=system_jobs:clear" : "command=transfer_status:clear_logs";
      fetch("/run-command", { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body }).then(() => { lastLogSig = ""; poll(); });
    });
    applyUi();
    poll();
    setInterval(poll, 2000);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
