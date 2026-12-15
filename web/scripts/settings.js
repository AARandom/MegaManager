const unsafeChars = /[|&;<>()$`"\'!*?~#=%@^,:{}\[\]+]/g;

fetch("/api/version")
  .then((res) => res.json())
  .then((data) => {
    document.getElementById("appVersion").textContent = data.version || "Unknown";
  })
  .catch(() => {
    document.getElementById("appVersion").textContent = "Error";
  });

function initMDBInputs() {
  document.querySelectorAll(".form-outline").forEach((formOutline) => {
    mdb.Input.getOrCreateInstance(formOutline).init();
  });
}

function updateSecurityStatus() {
  const pw = document.getElementById("app_password")?.value || "";
  const badge = document.getElementById("securityStatusBadge");
  const alert = document.getElementById("securityUnprotectedAlert");
  if (!badge) return;

  if (pw.trim() === "") {
    badge.className = "badge px-3 py-2 fw-bold";
    badge.style.cssText =
      "background: rgba(239,68,68,0.18); color: #f87171; border: 1px solid rgba(239,68,68,0.35); letter-spacing: 0.05em; font-size: 0.78rem;";
    badge.innerHTML = '<i class="fas fa-lock-open me-1"></i> UNPROTECTED';
    if (alert) alert.style.removeProperty("display");
  } else {
    badge.className = "badge px-3 py-2 fw-bold";
    badge.style.cssText =
      "background: rgba(52,211,153,0.18); color: #34d399; border: 1px solid rgba(52,211,153,0.35); letter-spacing: 0.05em; font-size: 0.78rem;";
    badge.innerHTML = '<i class="fas fa-lock me-1"></i> PROTECTED';
    if (alert) alert.style.display = "none";
  }
}

function exportData(exportType, filename) {
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `command=io_csv_export:${exportType}`,
  })
    .then((res) => res.json())
    .then((data) => {
      if (data.status === 200) {
        const blob = new Blob([data.body], { type: "text/csv;charset=utf-8;" });
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();

        showToast("CSV file downloaded successfully.", "bg-success");
      } else {
        showToast("Failed to download CSV file.", "bg-danger");
      }
    })
    .catch((err) => {
      showToast("Failed to download CSV file.", "bg-danger");
    });
}

async function loadSettings(repeater) {
  const res = await fetch("/api/settings");
  const data = await res.json();

  for (const key in data) {
    const input = document.getElementById(key);
    if (input && (input.tagName === "INPUT" || input.tagName === "TEXTAREA" || input.tagName === "SELECT")) {
      input.value = data[key] != null ? data[key] : "";
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }
  initMDBInputs();

  // Handle local_paths - manually add one row per path
  let localPaths = data.local_paths;
  if (typeof localPaths === "string") {
    try {
      localPaths = JSON.parse(localPaths);
    } catch (e) {
      console.warn("Failed to parse local_paths:", e);
      localPaths = [];
    }
  }

  if (Array.isArray(localPaths) && localPaths.length > 0) {
    const listContainer = repeater.find("[data-repeater-list]");

    localPaths.forEach((path, i) => {
      const row = $(`
 <div data-repeater-item class="mb-2">
 <div class="input-group">
 <span class="input-group-text border-0 bg-transparent opacity-50">
 <i class="fas fa-folder"></i>
 </span>
 <input type="text"
 name="folder_paths[${i}][local_paths]"
 class="form-control bg-transparent"
 placeholder="/absolute/path/to/files"
 value="${path.replace(/"/g, "&quot;")}"/>
 <button data-repeater-delete type="button" class="btn btn-link text-danger">
 <i class="fas fa-times"></i>
 </button>
 </div>
 </div>
 `);
      row.find("[data-repeater-delete]").on("click", function () {
        $(this)
          .closest("[data-repeater-item]")
          .slideUp(function () {
            $(this).remove();
          });
      });
      listContainer.append(row);
    });
  }

  // Handle ignored_filenames — stored as JSON array, displayed as newline-separated text
  let ignoredFilenames = data.ignored_filenames;
  if (typeof ignoredFilenames === "string") {
    try { ignoredFilenames = JSON.parse(ignoredFilenames); } catch (e) { ignoredFilenames = []; }
  }
  const ignoredTextarea = document.getElementById("ignored_filenames");
  if (ignoredTextarea && Array.isArray(ignoredFilenames)) {
    ignoredTextarea.value = ignoredFilenames.join("\n");
  }


  testMegaCmd(true);
  testRclone(true);
  updateSecurityStatus();

  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ command: "system_rclone_test" }),
  })
    .then((r) => r.json())
    .then((data) => {
      const el = document.getElementById("rcloneConfPath");
      if (el && data.conf_path) el.textContent = data.conf_path;
    })
    .catch(() => {});

  const slider = document.getElementById("login_max_attempts");
  const display = document.getElementById("lockoutAttemptsDisplay");
  if (slider && display) display.textContent = slider.value;
}

async function discoverMegaCmd() {
  const btn = document.getElementById("discoverMegaCmdBtn");
  const resultEl = document.getElementById("megacmdTestResult");
  const pathInput = document.getElementById("megacmd_path");

  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i> Searching...`;
  }
  if (resultEl) {
    resultEl.className = "small mt-1 text-muted";
    resultEl.innerHTML = `<i class="fas fa-search me-1"></i> Searching common install locations...`;
    resultEl.style.display = "block";
  }

  try {
    const res = await fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ command: "system_megacmd_discover" }),
    });
    const data = await res.json();

    if (data.found && data.path) {
      if (pathInput) {
        pathInput.value = data.path;
        // Re-initialise MDB floating label so it doesn't overlap the new value
        const outline = pathInput.closest(".form-outline");
        if (outline) mdb.Input.getOrCreateInstance(outline).update();
      }
      if (resultEl) {
        resultEl.className = "small mt-1 text-success";
        resultEl.innerHTML = `<i class="fas fa-check-circle me-1"></i> Found via ${data.method === "PATH" ? "system PATH" : "default install location"}: <code>${data.path}</code>`;
        resultEl.style.display = "block";
      }
      showToast(`Found MEGAcmd at ${data.path}`, "bg-success");
      testMegaCmd(true);
    } else {
      if (resultEl) {
        resultEl.className = "small mt-1 text-warning";
        resultEl.innerHTML = `<i class="fas fa-exclamation-triangle me-1"></i> MEGAcmd not found automatically. Please install it or enter the path manually.`;
        resultEl.style.display = "block";
      }
      const downloadBtn = document.getElementById("downloadMegaCmdBtn");
      if (downloadBtn) downloadBtn.style.display = "inline-flex";
      showToast("MEGAcmd not found. Install it or enter the path manually.", "bg-warning");
    }
  } catch (err) {
    if (resultEl) {
      resultEl.className = "small mt-1 text-danger";
      resultEl.innerHTML = `<i class="fas fa-times-circle me-1"></i> Discovery failed: ${err.message}`;
      resultEl.style.display = "block";
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = `<i class="fas fa-search-location me-1"></i> Auto-discover`;
    }
  }
}

async function testMegaCmd(isSilent = false) {
  const testBtn = document.getElementById("testMegaCmdBtn");
  const discoverBtn = document.getElementById("discoverMegaCmdBtn");
  const downloadBtn = document.getElementById("downloadMegaCmdBtn");
  const badgeEl = document.getElementById("megacmdStatusBadge");
  const resultEl = document.getElementById("megacmdTestResult");
  const pathInput = document.getElementById("megacmd_path")?.value?.trim() || "";

  if (testBtn && !isSilent) {
    testBtn.disabled = true;
    testBtn.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i> Testing...`;
  }

  try {
    const response = await fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        command: "system_megacmd_test",
        args: { megacmd_path: pathInput },
      }),
    });

    const data = await response.json();

    if (data.status === 200 && data.valid) {
      if (badgeEl) {
        badgeEl.className = "badge bg-success bg-opacity-25 text-success border border-success border-opacity-25 px-2 py-1 small";
        badgeEl.innerHTML = `<i class="fas fa-check-circle me-1"></i> Verified`;
        badgeEl.style.display = "inline-flex";
      }
      if (downloadBtn) downloadBtn.style.display = "none";
      if (testBtn) testBtn.style.display = "none";
      if (discoverBtn) discoverBtn.style.display = "none";
      if (resultEl) {
        resultEl.className = "small mt-1 text-success";
        resultEl.innerHTML = `<i class="fas fa-check-circle me-1"></i> All files present in <code>${data.directory}</code>`;
        resultEl.style.display = "block";
      }
      if (!isSilent) {
        showToast(`MEGAcmd verified in ${data.directory}.`, "bg-success");
      }
    } else {
      const issueDetails =
        data.message || (data.missing_binaries?.length ? `Missing: ${data.missing_binaries.join(", ")}` : "Files not detected");
      if (badgeEl) {
        badgeEl.className = "badge bg-warning bg-opacity-25 text-warning border border-warning border-opacity-25 px-2 py-1 small";
        badgeEl.innerHTML = `<i class="fas fa-exclamation-triangle me-1"></i> Not Detected`;
        badgeEl.style.display = "inline-flex";
      }
      if (downloadBtn) downloadBtn.style.display = "inline-flex";
      if (testBtn) testBtn.style.display = "";
      if (discoverBtn) discoverBtn.style.display = "";
      if (resultEl) {
        resultEl.className = "small mt-1 text-danger";
        resultEl.innerHTML = `<i class="fas fa-times-circle me-1"></i> ${issueDetails}`;
        resultEl.style.display = "block";
      }
      if (!isSilent) showToast(`MEGAcmd issue: ${issueDetails}`, "bg-danger");
    }
  } catch (err) {
    if (downloadBtn) downloadBtn.style.display = "inline-flex";
    if (testBtn) testBtn.style.display = "";
    if (discoverBtn) discoverBtn.style.display = "";
    showToast(`MEGAcmd test error: ${err.message || "Unable to connect to server."}`, "bg-danger");
  } finally {
    if (testBtn) {
      testBtn.disabled = false;
      testBtn.innerHTML = `<i class="fas fa-vial me-1"></i> Test MEGAcmd`;
    }
  }
}


// ---------------------------------------------------------------------------------
// rclone tab: every field is described here and rendered into #rcloneSettingsBody.
// Element ids match the setting keys, so loadSettings() fills them in automatically.
// ---------------------------------------------------------------------------------
const RCLONE_GROUPS = [
  {
    title: "Parallelism",
    icon: "fa-layer-group",
    color: "#818cf8",
    blurb: "MEGA caps the speed of each individual file upload, so running many at once is the biggest lever for total speed.",
    fields: [
      { id: "max_concurrent_uploads", label: "Uploads at once", flag: "app setting", type: "range", min: 1, max: 20, def: 5,
        help: "How many folders upload at the same time (one per account). Applies immediately: raising it starts queued uploads, lowering it lets running ones finish first." },
      { id: "rclone_transfers", label: "Streams per upload", flag: "--transfers", type: "range", min: 1, max: 64, def: 16,
        help: "Files uploaded in parallel inside each upload. Speed scaled almost linearly up to ~16 streams in testing and flattened around 32. A folder holding one huge file still uses one stream. Total streams = uploads at once × streams per upload." },
      { id: "rclone_checkers", label: "Checkers", flag: "--checkers", type: "range", min: 1, max: 64, def: 8,
        help: "Parallel checks of what already exists on MEGA. Only matters when resuming big folders." },
    ],
  },
  {
    title: "Network",
    icon: "fa-network-wired",
    color: "#22d3ee",
    blurb: "Connection behaviour and rate limits.",
    fields: [
      { id: "rclone_use_https", label: "Use HTTPS for transfers", flag: "--mega-use-https", type: "select", def: "false",
        options: [["false", "Off (default)"], ["true", "On"]],
        help: "MEGA transfers use plain HTTP by default and some ISPs throttle that. It made no difference in our tests, so leave it off unless you suspect throttling; it costs a little CPU." },
      { id: "rclone_tpslimit", label: "API requests per second limit", flag: "--tpslimit", type: "number", min: 0, step: 0.5, def: 0, placeholder: "0 = unlimited",
        help: "Caps MEGA API calls per second. Leave at 0 unless you see rate-limit or 'too many requests' errors with many streams; then try 5 to 10." },
      { id: "rclone_bwlimit", label: "Bandwidth limit (per upload)", flag: "--bwlimit", type: "text", def: "", placeholder: "blank = unlimited, e.g. 5M",
        help: "Limits each running upload (so each account), not the whole app. 5M means 5 MiB/s." },
      { id: "rclone_timeout", label: "Idle timeout", flag: "--timeout", type: "text", def: "5m", placeholder: "5m",
        help: "A connection that moves no data for this long is dropped and retried. Raise it if large files fail with timeouts." },
      { id: "rclone_contimeout", label: "Connect timeout", flag: "--contimeout", type: "text", def: "1m", placeholder: "1m",
        help: "How long to wait when opening a connection to MEGA." },
    ],
  },
  {
    title: "Large files (MEGAcmd)",
    icon: "fa-file-zipper",
    color: "#f472b6",
    blurb: "rclone moves a single file at about 1 MiB/s. Files above the size below are uploaded with MEGAcmd instead.",
    fields: [
      { id: "megacmd_upload_enabled", label: "Use MEGAcmd for large files", flag: "app setting", type: "select", def: "true",
        options: [["true", "On"], ["false", "Off (rclone for everything)"]],
        help: "MEGAcmd uploads one file at a time and holds the app's single MEGAcmd login while it runs, so refreshing accounts, verifying and link tools wait until a large file finishes. Pause and Stop All both work on them. If MEGAcmd can't log in, rclone is used instead." },
      { id: "megacmd_upload_connections", label: "Connections per file", flag: "speedlimit --upload-connections", type: "range", min: 0, max: 16, def: 12,
        help: "How many connections MEGAcmd may use for one file. Applied after every MEGAcmd login (MEGAcmd forgets it on logout). 0 leaves MEGAcmd's own value. MEGAcmd may refuse high values; the Logs tab shows what it accepted." },
      { id: "megacmd_min_size_gb", label: "Use MEGAcmd above (GiB)", flag: "app setting", type: "number", min: 0.1, step: 0.1, def: 1, placeholder: "1",
        help: "Files bigger than this go through MEGAcmd; smaller files and everything else in the same folder use rclone with the streams above." },
    ],
  },
  {
    title: "Memory and ordering",
    icon: "fa-memory",
    color: "#34d399",
    blurb: "",
    fields: [
      { id: "rclone_buffer_size", label: "Buffer per stream", flag: "--buffer-size", type: "text", def: "16M", placeholder: "16M",
        help: "In-memory read buffer for each stream (e.g. 16M, 32M, 64M). Total memory is roughly streams × buffer. MEGA is limited per connection, so raising this rarely helps." },
      { id: "rclone_order_by", label: "Upload order", flag: "--order-by", type: "select", def: "size,desc",
        options: [["size,desc", "Largest files first (recommended)"], ["size,asc", "Smallest files first"], ["", "Don't reorder"]],
        help: "Starting with the biggest files stops one huge file being left to upload alone at the end at single-stream speed." },
    ],
  },
  {
    title: "Reliability",
    icon: "fa-shield-halved",
    color: "#fbbf24",
    blurb: "",
    fields: [
      { id: "rclone_retries", label: "Retries", flag: "--retries", type: "range", min: 1, max: 20, def: 5,
        help: "How many times a whole upload is retried when something fails." },
      { id: "rclone_low_level_retries", label: "Low-level retries", flag: "--low-level-retries", type: "range", min: 1, max: 50, def: 10,
        help: "Retries for individual network errors such as connection resets." },
      { id: "rclone_retries_sleep", label: "Wait between retries", flag: "--retries-sleep", type: "text", def: "10s", placeholder: "10s",
        help: "Pause before a retry; a longer wait helps if MEGA is rate limiting you." },
    ],
  },
  {
    title: "Advanced",
    icon: "fa-terminal",
    color: "#f87171",
    blurb: "",
    fields: [
      { id: "rclone_extra_flags", label: "Extra rclone flags", flag: "raw", type: "text", def: "", placeholder: "e.g. --ignore-existing",
        help: "Added to every upload command exactly as typed. An invalid flag makes uploads fail. --config, --password-command and --rc* are not allowed." },
    ],
  },
];

function buildRcloneSettingsTab() {
  const host = document.getElementById("rcloneSettingsBody");
  if (!host) return;

  const cardStyle = "background: rgba(18, 20, 29, 0.75); backdrop-filter: blur(16px); border-radius: 14px";
  let html = `
    <div class="card shadow-sm border border-white border-opacity-10" style="${cardStyle}">
      <div class="card-body p-4 d-flex align-items-center justify-content-between flex-wrap gap-3">
        <div>
          <h5 class="fw-bold mb-1 text-white"><i class="fas fa-cloud-arrow-up me-2" style="color: #818cf8"></i> rclone upload tuning</h5>
          <div class="text-muted small">Applies to uploads that start after you press Save. The recommended values below are what the app uses until you change them.</div>
        </div>
        <button type="button" class="btn btn-sm btn-outline-secondary" onclick="resetRcloneSettings()"><i class="fas fa-rotate-left me-1"></i> Reset to recommended</button>
      </div>
    </div>`;

  RCLONE_GROUPS.forEach((group) => {
    html += `
    <div class="card shadow-sm border border-white border-opacity-10" style="${cardStyle}">
      <div class="card-header border-bottom border-white border-opacity-10 bg-transparent py-3 px-4">
        <h6 class="fw-bold mb-0 text-white"><i class="fas ${group.icon} me-2" style="color: ${group.color}"></i> ${group.title}</h6>
        ${group.blurb ? `<p class="text-muted small mb-0 mt-1">${group.blurb}</p>` : ""}
      </div>
      <div class="card-body p-4 d-flex flex-column gap-4">`;
    group.fields.forEach((f, i) => {
      let control = "";
      const common = `id="${f.id}" data-rclone-setting="1"`;
      if (f.type === "range") {
        control = `<div class="d-flex align-items-center gap-3">
            <input type="range" ${common} class="form-range flex-grow-1" min="${f.min}" max="${f.max}" step="1" value="${f.def}" />
            <span id="${f.id}_display" class="badge px-3 py-2 fw-bold font-monospace" style="min-width: 2.75rem; text-align: center; background: rgba(255,255,255,0.08); color: #fff; border: 1px solid rgba(255,255,255,0.15); font-size: 1rem;">${f.def}</span>
          </div>`;
      } else if (f.type === "select") {
        control = `<select ${common} class="form-select form-select-sm" style="max-width: 320px; background-color: transparent; color: inherit;">
            ${f.options.map(([v, l]) => `<option value="${v}" ${v === f.def ? "selected" : ""} style="color:#111">${l}</option>`).join("")}
          </select>`;
      } else {
        const numAttrs = f.type === "number" ? `type="number" min="${f.min}" step="${f.step}" data-num="1"` : 'type="text"';
        control = `<input ${numAttrs} ${common} class="form-control form-control-sm" style="max-width: 320px;" value="${f.def}" placeholder="${f.placeholder || ""}" autocomplete="off" spellcheck="false" />`;
      }
      html += `
        <div class="${i > 0 ? "pt-3 border-top border-white border-opacity-10" : ""}">
          <div class="d-flex justify-content-between align-items-start flex-wrap gap-2 mb-2">
            <label class="form-label text-muted small fw-bold mb-0" for="${f.id}">${f.label}</label>
            <span class="badge px-2 py-1 font-monospace" style="background: rgba(255,255,255,0.06); color: #9ca3af; border: 1px solid rgba(255,255,255,0.12); font-size: 0.7rem;">${f.flag}</span>
          </div>
          ${control}
          <div class="x-small text-muted mt-2"><i class="fas fa-info-circle me-1"></i> ${f.help}</div>
        </div>`;
    });
    html += `</div></div>`;
  });

  html += `
    <div class="x-small text-muted px-1">
      <i class="fas fa-lightbulb me-1"></i> MEGA's rclone backend is slow per connection, which is why large files can use MEGAcmd instead (see Large files above).
    </div>`;
  host.innerHTML = html;

  host.querySelectorAll('input[type="range"][data-rclone-setting]').forEach((el) => {
    const badge = document.getElementById(el.id + "_display");
    el.addEventListener("input", () => { if (badge) badge.textContent = el.value; });
  });
}

function resetRcloneSettings() {
  RCLONE_GROUPS.forEach((g) => g.fields.forEach((f) => {
    const el = document.getElementById(f.id);
    if (!el) return;
    el.value = f.def;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }));
  showToast("Reset to recommended values. Press Save to keep them.", "bg-info");
}

function collectRcloneSettings() {
  const out = {};
  RCLONE_GROUPS.forEach((g) => g.fields.forEach((f) => {
    const el = document.getElementById(f.id);
    if (!el) return;
    if (f.type === "range") out[f.id] = parseInt(el.value, 10);
    else if (f.type === "number") out[f.id] = parseFloat(el.value) || 0;
    else out[f.id] = el.value;
  }));
  return out;
}

$(document).ready(function () {
  let repeater = $("#folder-repeater").repeater({
    initEmpty: true,
    defaultValues: {},
    show: function () {
      $(this).show();
      initMDBInputs();
    },
    hide: function (deleteElement) {
      $(this).slideUp(deleteElement);
    },
  });

  buildRcloneSettingsTab();
  initMDBInputs();
  loadSettings(repeater);

  const TAB_SLUGS = {
    "core-config": "tab-core-link",
    "monitored-folders": "tab-folders-link",
    security: "tab-security-link",
    rclone: "tab-rclone-link",
    data: "tab-maintenance-link",
  };
  const SLUG_FROM_ID = Object.fromEntries(Object.entries(TAB_SLUGS).map(([slug, id]) => [id, slug]));

  function activateTab(btn) {
    if (!btn) return;
    const tab = mdb.Tab.getOrCreateInstance(btn);
    tab.show();
  }

  document.querySelectorAll("#settingsTabs button[data-mdb-tab-init]").forEach((tabBtn) => {
    tabBtn.addEventListener("shown.mdb.tab", function () {
      initMDBInputs();
      const slug = SLUG_FROM_ID[this.id];
      if (slug) {
        const url = new URL(window.location);
        url.searchParams.set("tab", slug);
        history.replaceState(null, "", url);
      }
    });
    tabBtn.addEventListener("shown.bs.tab", function () {
      initMDBInputs();
    });
  });

  const urlTab = new URLSearchParams(window.location.search).get("tab");
  if (urlTab && TAB_SLUGS[urlTab]) {
    // Wait a tick for MDB to finish initializing tabs
    setTimeout(() => {
      const btn = document.getElementById(TAB_SLUGS[urlTab]);
      activateTab(btn);
    }, 50);
  }
});

document.getElementById("settingsForm").addEventListener("submit", async (e) => {
  e.preventDefault();

  const password = document.getElementById("mega_passwords").value;
  if (unsafeChars.test(password)) {
    showToast("Password contains unsupported characters.", "bg-danger");
    return;
  }

  const data = {
    megacmd_path: document.getElementById("megacmd_path").value,
    rclone_path: document.getElementById("rclone_path")?.value || "",
    mega_email: document.getElementById("mega_email").value,
    mega_passwords: document.getElementById("mega_passwords").value,
    app_password: document.getElementById("app_password").value,
    date_format_full: document.getElementById("date_format_full").value,
    date_format_month: document.getElementById("date_format_month").value,
    date_format_year: document.getElementById("date_format_year").value,
    login_max_attempts: parseInt(document.getElementById("login_max_attempts")?.value || "5", 10),
    ...collectRcloneSettings(),
    local_paths: Array.from(document.querySelectorAll('input[name^="folder_paths"][name$="[local_paths]"]'))
      .map((el) => el.value)
      .filter((v) => v.trim() !== ""),
    ignored_filenames: (document.getElementById("ignored_filenames")?.value || "")
      .split("\n")
      .map((s) => s.trim())
      .filter((s) => s !== ""),
  };

  const response = await fetch("/run-command", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      command: "system_settings",
      args: data,
    }),
  });

  const result = await response.json();

  const toast = document.getElementById("universalToast");
  const body = document.getElementById("universalToastBody");
  body.textContent = result.message || "Settings updated.";
  new mdb.Toast(toast).show();

  testMegaCmd(true);
  testRclone(true);
  updateSecurityStatus();
});

document.getElementById("mega_passwords").addEventListener("input", function () {
  const value = this.value;
  const warningEl = document.getElementById("passwordWarning");
  if (unsafeChars.test(value)) {
    warningEl.style.display = "block";
    this.classList.add("is-invalid");
  } else {
    warningEl.style.display = "none";
    this.classList.remove("is-invalid");
  }
});

document.addEventListener("DOMContentLoaded", () => {
  const pwField = document.getElementById("app_password");
  if (pwField) pwField.addEventListener("input", updateSecurityStatus);
  initDateFormatHelpers();
});

// Keep this list in sync with strftime_to_regex() in utils/commands/shared.py -
// those are the only codes the actual folder-matching logic recognises. Any
// other "%X" code is matched as literal text, not substituted, so advertising
// more than this here would just be misleading.
// Demo date deliberately has a single-digit month and day (5th of March) so
// the leading-zero vs no-leading-zero codes actually look different from
// each other - a two-digit demo date like the 18th would make %d and %-d
// render identically and hide the whole point of the distinction.
const DATE_FORMAT_TOKENS = [
  { code: "%Y", label: "Long Year", example: "2024", group: "Year" },
  { code: "%y", label: "Short Year", example: "24", group: "Year" },
  { code: "%B", label: "Full Month", example: "March", group: "Month" },
  { code: "%b", label: "Short Month", example: "Mar", group: "Month" },
  { code: "%m", label: "Month (Leading 0)", example: "03", group: "Month" },
  { code: "%-m", label: "Month (No Leading 0)", example: "3", group: "Month" },
  { code: "%d", label: "Day (Leading 0)", example: "05", group: "Day" },
  { code: "%-d", label: "Day (No Leading 0)", example: "5", group: "Day" },
  { code: "%e", label: "Day (Space Padded)", example: "\u00A05", group: "Day" },
  { code: "%j", label: "Day of Year", example: "065", group: "Day" },
];

const DATE_FORMAT_GROUP_STYLES = {
  Year: "btn-outline-info",
  Month: "btn-outline-warning",
  Day: "btn-outline-success",
};

function previewDateFormat(pattern) {
  if (!pattern || !pattern.trim()) return null;
  let out = pattern;
  // Longest codes first so "%-m"/"%-d" aren't partially consumed by a "%m"/"%d" replace first.
  const ordered = [...DATE_FORMAT_TOKENS].sort((a, b) => b.code.length - a.code.length);
  for (const { code, example } of ordered) {
    out = out.split(code).join(example);
  }
  return out;
}

let lastFocusedDateFormatField = null;

function initDateFormatHelpers() {
  const fieldIds = ["date_format_full", "date_format_month", "date_format_year"];
  const chipContainer = document.getElementById("dateFormatTokenChips");

  if (chipContainer) {
    const groups = ["Year", "Month", "Day"];
    chipContainer.innerHTML = groups
      .map((group) => {
        const btnClass = DATE_FORMAT_GROUP_STYLES[group];
        const chips = DATE_FORMAT_TOKENS.filter((t) => t.group === group)
          .map(
            (t) => `
            <button type="button" class="btn btn-sm ${btnClass} px-2 py-1 text-center lh-sm d-flex flex-column align-items-center" style="font-size: 0.75rem" data-code="${t.code}" title="${t.code}">
              <div class="fw-bold">${t.example}</div>
              <div class="opacity-75" style="font-size: 0.65rem">${t.label}</div>
            </button>`
          )
          .join("");
        return `
          <div class="d-flex align-items-center flex-wrap gap-2">
            <span class="text-muted small fw-bold" style="min-width: 3.5rem">${group}</span>
            ${chips}
          </div>`;
      })
      .join("");

    chipContainer.querySelectorAll("button[data-code]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = lastFocusedDateFormatField || document.getElementById("date_format_full");
        if (!target) return;
        const code = btn.dataset.code;
        const start = target.selectionStart ?? target.value.length;
        const end = target.selectionEnd ?? target.value.length;
        target.value = target.value.slice(0, start) + code + target.value.slice(end);
        target.focus();
        target.selectionStart = target.selectionEnd = start + code.length;
        target.dispatchEvent(new Event("input", { bubbles: true }));
      });
    });
  }

  fieldIds.forEach((id) => {
    const field = document.getElementById(id);
    const preview = document.getElementById(`${id}_preview`);
    if (!field || !preview) return;

    const defaultText = preview.textContent;
    const update = () => {
      const result = previewDateFormat(field.value);
      preview.textContent = result ? `Matches folder names like: ${result}` : defaultText;
    };

    field.addEventListener("focus", () => (lastFocusedDateFormatField = field));
    field.addEventListener("input", update);
    update();
  });
}

async function discoverRclone() {
  const btn = document.getElementById("discoverRcloneBtn");
  const resultEl = document.getElementById("rcloneTestResult");
  const pathInput = document.getElementById("rclone_path");

  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i> Searching...`;
  }
  if (resultEl) {
    resultEl.className = "small mt-1 text-muted";
    resultEl.innerHTML = `<i class="fas fa-search me-1"></i> Searching common install locations...`;
    resultEl.style.display = "block";
  }

  try {
    const res = await fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ command: "system_rclone_discover" }),
    });
    const data = await res.json();

    if (data.found && data.path) {
      if (pathInput) {
        pathInput.value = data.path;
        const outline = pathInput.closest(".form-outline");
        if (outline) mdb.Input.getOrCreateInstance(outline).update();
      }
      if (resultEl) {
        resultEl.className = "small mt-1 text-success";
        resultEl.innerHTML = `<i class="fas fa-check-circle me-1"></i> Found: <code>${data.path}</code>`;
        resultEl.style.display = "block";
      }
      showToast(`Found rclone at ${data.path}`, "bg-success");
      testRclone(true);
    } else {
      if (resultEl) {
        resultEl.className = "small mt-1 text-warning";
        resultEl.innerHTML = `<i class="fas fa-exclamation-triangle me-1"></i> rclone not found automatically. Visit <a href="https://rclone.org/downloads/" target="_blank" class="text-info">rclone.org/downloads</a> to install.`;
        resultEl.style.display = "block";
      }
      showToast("rclone not found. Please install it.", "bg-warning");
    }
  } catch (err) {
    if (resultEl) {
      resultEl.className = "small mt-1 text-danger";
      resultEl.innerHTML = `<i class="fas fa-times-circle me-1"></i> Discovery failed: ${err.message}`;
      resultEl.style.display = "block";
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = `<i class="fas fa-search-location me-1"></i> Auto-discover`;
    }
  }
}

async function testRclone(isSilent = false) {
  const testBtn = document.getElementById("testRcloneBtn");
  const badgeEl = document.getElementById("rcloneStatusBadge");
  const resultEl = document.getElementById("rcloneTestResult");
  const downloadBtn = document.getElementById("downloadRcloneBtn");
  const discoverBtn = document.getElementById("discoverRcloneBtn");
  const pathInput = document.getElementById("rclone_path")?.value?.trim() || "";

  if (testBtn && !isSilent) {
    testBtn.disabled = true;
    testBtn.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i> Testing...`;
  }

  try {
    const res = await fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        command: "system_rclone_test",
        args: { rclone_path: pathInput },
      }),
    });
    const data = await res.json();

    if (data.valid) {
      if (badgeEl) {
        badgeEl.className = "badge bg-success bg-opacity-25 text-success border border-success border-opacity-25 px-2 py-1 small";
        badgeEl.innerHTML = `<i class="fas fa-check-circle me-1"></i> Verified`;
        badgeEl.style.display = "inline-flex";
      }
      if (downloadBtn) downloadBtn.style.display = "none";
      if (testBtn) testBtn.style.display = "none";
      if (discoverBtn) discoverBtn.style.display = "none";
      if (resultEl) {
        resultEl.className = "small mt-1 text-success";
        resultEl.innerHTML = `<i class="fas fa-check-circle me-1"></i> ${data.version || "rclone is working"}`;
        resultEl.style.display = "block";
      }
      if (!isSilent) showToast(`rclone verified: ${data.version}`, "bg-success");
    } else {
      if (badgeEl) {
        badgeEl.className = "badge bg-warning bg-opacity-25 text-warning border border-warning border-opacity-25 px-2 py-1 small";
        badgeEl.innerHTML = `<i class="fas fa-exclamation-triangle me-1"></i> Not Detected`;
        badgeEl.style.display = "inline-flex";
      }
      if (downloadBtn) downloadBtn.style.display = "inline-flex";
      if (testBtn) testBtn.style.display = "";
      if (discoverBtn) discoverBtn.style.display = "";
      if (resultEl) {
        resultEl.className = "small mt-1 text-danger";
        resultEl.innerHTML = `<i class="fas fa-times-circle me-1"></i> ${data.message || "rclone not found"}`;
        resultEl.style.display = "block";
      }
      if (!isSilent) showToast(`rclone issue: ${data.message}`, "bg-danger");
    }
  } catch (err) {
    if (!isSilent) showToast(`rclone test error: ${err.message}`, "bg-danger");
  } finally {
    if (testBtn) {
      testBtn.disabled = false;
      testBtn.innerHTML = `<i class="fas fa-vial me-1"></i> Test rclone`;
    }
  }
}

async function rebuildRcloneConfig() {
  const btn = document.getElementById("rebuildRcloneConfigBtn");
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i> Syncing...`;
  }
  try {
    const res = await fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ command: "system_rclone_rebuild_config" }),
    });
    const data = await res.json();
    showToast(data.status === 200 ? `${data.message}` : `${data.message}`, data.status === 200 ? "bg-success" : "bg-danger");
  } catch (err) {
    showToast(`Config sync failed: ${err.message}`, "bg-danger");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = `<i class="fas fa-sync me-1"></i> Sync Config`;
    }
  }
}

let verifyPollInterval = null;

async function verifyAllCloudFiles() {
  const btn = document.getElementById("verifyCloudBtn");
  const container = document.getElementById("verifyProgressContainer");
  const bar = document.getElementById("verifyProgressBar");
  const msgEl = document.getElementById("verifyProgressMessage");
  const countEl = document.getElementById("verifyProgressCount");

  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `<i class="fas fa-spinner fa-spin me-2"></i> Initializing...`;
  }

  if (container) {
    container.classList.remove("d-none");
    if (bar) bar.style.width = "0%";
    if (msgEl) msgEl.textContent = "Starting verification...";
    if (countEl) countEl.textContent = "0 / 0";
  }

  try {
    const res = await fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: " command=account_verify_files:all",
    });

    const data = await res.json();
    if (data.status !== 200) {
      showToast("Verification failed to start: " + data.message, "bg-danger");
      if (btn) {
        btn.disabled = false;
        btn.innerHTML = `<i class="fas fa-shield-alt me-2"></i> Verify All`;
      }
      return;
    }

    if (verifyPollInterval) clearInterval(verifyPollInterval);
    verifyPollInterval = setInterval(pollVerificationStatus, 1500);
  } catch (err) {
    showToast("Network error during verification.", "bg-danger");
    console.error(err);
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = `<i class="fas fa-shield-alt me-2"></i> Verify All`;
    }
  }
}

async function pollVerificationStatus() {
  try {
    const res = await fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: " command=account_verify_status",
    });
    const data = await res.json();

    const container = document.getElementById("verifyProgressContainer");
    const bar = document.getElementById("verifyProgressBar");
    const msgEl = document.getElementById("verifyProgressMessage");
    const countEl = document.getElementById("verifyProgressCount");
    const btn = document.getElementById("verifyCloudBtn");

    if (data.status === 200) {
      if (btn && data.is_running) {
        btn.innerHTML = `<i class="fas fa-spinner fa-spin me-2"></i> Verifying...`;
      }

      const pct = data.total > 0 ? Math.round((data.current / data.total) * 100) : 0;
      if (bar) bar.style.width = `${pct}%`;
      if (msgEl) msgEl.textContent = data.message;
      if (countEl) countEl.textContent = `${data.current} / ${data.total}`;

      if (data.done) {
        clearInterval(verifyPollInterval);
        verifyPollInterval = null;
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = `<i class="fas fa-shield-alt me-2"></i> Verify All`;
        }
        showToast("Verification completed.", "bg-success");
        setTimeout(() => {
          if (container) container.classList.add("d-none");
        }, 5000); // hide after 5 seconds
      }
    }
  } catch (err) {
    console.error("Error polling verification status", err);
  }
}
