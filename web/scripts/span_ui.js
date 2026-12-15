// Folder spanning UI (Files page): the plan preview in the upload dialog, and the expandable row
// of a folder that is spread over several accounts. Pure builders (no DOM needed) so they can be
// tested in Node; the DOM/network helpers only run in a browser.
(function (root) {
  "use strict";

  const SpanUI = { info: {}, stale: false, plan: null, fileId: null, overrides: {} };

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function fmtBytes(bytes) {
    bytes = Number(bytes);
    if (!isFinite(bytes)) return "-";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (bytes >= 1024 && i < units.length - 1) { bytes /= 1024; i++; }
    return bytes.toFixed(2) + " " + units[i];
  }

  function plural(n, word) { return n + " " + word + (n === 1 ? "" : "s"); }

  function stateBadge(state) {
    if (state === "Uploaded") return '<span class="badge-synced">Uploaded</span>';
    if (state === "Failed") return '<span class="badge-failed">Failed</span>';
    return '<span class="badge-cloud">' + esc(state || "Queued") + "</span>";
  }

  // ---------------------------------------------------------------- the plan preview
  function accountSelect(group, alternatives) {
    const opts = alternatives.map(function (a) {
      const label = a.email + " (" + fmtBytes(a.free) + " free" + (a.busy ? ", busy" : ", idle") + (a.conflict ? ", already has this folder" : "") + ")";
      return '<option value="' + Number(a.id) + '"' + (a.id === group.id ? " selected" : "") + (a.conflict ? " disabled" : "") + ">" + esc(label) + "</option>";
    }).join("");
    return '<select class="form-select form-select-sm bg-transparent text-white" data-span-from="' + Number(group.id) + '" ' +
      'onchange="SpanUI.change(' + Number(group.id) + ', this.value)">' + opts + "</select>";
  }

  function buildPlanHtml(plan, banner) {
    let html = "";
    if (banner) html += '<div class="alert alert-warning py-2 small" data-role="plan-banner">' + esc(banner) + "</div>";
    if (!plan) return html;
    if (plan.mode === "single") {
      return html + '<div class="alert alert-info py-2 small">' + esc(plan.message) + "</div>";
    }
    if (!plan.ok && !plan.accounts.length) {
      html += '<div class="alert alert-danger py-2 small" data-role="plan-error">' + esc(plan.message || "No plan possible.") + "</div>";
      (plan.closest || []).forEach(function (c) {
        html += '<div class="small text-muted">' + esc(c.email) + " - " + esc(fmtBytes(c.free)) + " free</div>";
      });
      return html;
    }
    html += '<div class="fw-bold mb-1" data-role="plan-summary">' + esc(fmtBytes(plan.total)) + " over " + plural(plan.accounts.length, "account") + "</div>";
    html += '<div class="small text-muted mb-2">Whole files only: nothing is split, renamed or moved locally. Every account gets the same folder name and layout.</div>';
    if (!plan.ok) html += '<div class="alert alert-danger py-2 small" data-role="plan-error">' + esc(plan.message) + "</div>";
    plan.accounts.forEach(function (g) {
      html += '<div class="card mb-2 border border-secondary border-opacity-25" style="background: rgba(255,255,255,0.03);" data-account="' + Number(g.id) + '"><div class="card-body p-2">' +
        '<div class="d-flex justify-content-between align-items-center gap-2 mb-1"><span class="small">' + esc(g.email) + "</span>" +
        '<span class="badge bg-dark text-warning border border-warning border-opacity-40">' + esc(fmtBytes(g.bytes)) + "</span></div>" +
        accountSelect(g, plan.alternatives || []) +
        (g.conflict ? '<div class="small text-danger mt-1">This account already holds a different folder at this path. Choose another account.</div>' : "") +
        (g.units && g.units.length ? '<div class="small mt-1" data-role="units">' + g.units.map(function (u) {
          return '<div class="text-break"><i class="fas ' + (u.kind === "folder" ? "fa-folder" : "fa-file") + ' me-1 opacity-75"></i>' + esc(u.path) +
            (u.kind === "folder" ? " <span class=\"text-muted\">(" + esc(plural(u.files, "file")) + ", " + esc(fmtBytes(u.bytes)) + ")</span>" : ' <span class="text-muted">(' + esc(fmtBytes(u.bytes)) + ")</span>") + "</div>";
        }).join("") + "</div>" : "") +
        '<details class="small mt-1"><summary>' + esc(plural(g.files.length, "file")) + "</summary>" +
        '<div style="overflow-x:auto"><table class="table table-sm table-borderless small mb-0"><tbody>' +
        g.files.map(function (f) {
          return "<tr><td class=\"text-break\">" + esc(f.rel) + '</td><td class="text-end text-nowrap">' + esc(fmtBytes(f.size)) + '</td><td class="text-muted">' + esc(f.lane === "megacmd" ? "MEGAcmd" : "rclone") + "</td></tr>";
        }).join("") + "</tbody></table></div></details></div></div>";
    });
    return html;
  }

  // ---------------------------------------------------------------- the expandable folder row
  function summaryText(info) {
    return fmtBytes(info.total) + " over " + plural(info.accounts.length, "account") + ", " + info.rollup;
  }

  function buildToggleHtml(info) {
    if (!info || !info.accounts || !info.accounts.length) return "";
    const cls = info.rollup === "Uploaded" ? "text-success" : (info.rollup === "Failed" || info.rollup === "Partial") ? "text-danger" : "text-info";
    const id = Number(info.file_id);
    return '<div class="mt-1"><button type="button" class="btn btn-link btn-sm p-0 ' + cls + '" id="span-toggle-' + id +
      '" onclick="SpanUI.toggle(' + id + ')"><i class="fas fa-code-branch me-1"></i>' + esc(summaryText(info)) + "</button></div>" +
      '<div id="span-panel-' + id + '" class="d-none mt-2"></div>';
  }

  // "a.mkv, b.mkv" for a few files; for many, the folders they are in ("Blu-ray/Act 1/ (155 files)").
  function describeFiles(files) {
    if (files.length <= 6) return files.map(function (f) { return f.rel; }).join(", ");
    function group(depth) {
      const counts = {};
      files.forEach(function (f) {
        const parts = f.rel.split("/");
        const key = parts.length > depth ? parts.slice(0, depth).join("/") + "/" : f.rel;
        counts[key] = (counts[key] || 0) + 1;
      });
      return counts;
    }
    let counts = group(1);
    if (Object.keys(counts).length === 1) counts = group(2);
    return Object.keys(counts).map(function (k) { return counts[k] > 1 || k.endsWith("/") ? k + " (" + plural(counts[k], "file") + ")" : k; }).join(", ");
  }

  function partCount(info) { return Math.max(info.expected_parts || 0, info.accounts.length); }

  // The message to paste to a friend: no account emails, one line per part.
  function linksText(info) {
    const n = partCount(info);
    const lines = [info.folder + " (" + fmtBytes(info.total) + ")"];
    info.accounts.forEach(function (a) {
      lines.push("Part " + a.part_no + " of " + n + ": " + (a.link ? a.link : "link missing") + " (files: " + describeFiles(a.files) + ")");
    });
    lines.push("Download every part into the same folder on your computer, then you have the complete folder. Nothing needs joining.");
    return lines.join("\n");
  }

  function commandsText(info) {
    const n = partCount(info);
    const lines = ["# Download every part into the SAME folder on your computer. Nothing needs joining."];
    info.accounts.forEach(function (a) {
      lines.push("# Part " + a.part_no + " of " + n + " (files: " + describeFiles(a.files) + ")");
      lines.push(a.link ? 'mega-get "' + a.link + '" .' : "# link missing for this part");
    });
    return lines.join("\n");
  }

  function buildPanelHtml(info, note) {
    const id = Number(info.file_id);
    const missing = info.accounts.filter(function (a) { return a.link_missing; });
    let html = '<div class="p-2 rounded" style="background: rgba(255,255,255,0.03);">';
    if (note) html += '<div class="small text-warning mb-1" data-role="span-note">' + esc(note) + "</div>";
    if (info.message) {
      html += '<div class="small fw-bold mb-2 ' + (info.complete ? "text-success" : /incomplete|missing/i.test(info.message) ? "text-danger" : "text-info") +
        '" data-role="span-status">' + esc(info.message) + "</div>";
    }
    html += '<div class="table-responsive" style="overflow-x:auto"><table class="table table-sm table-borderless mb-2 small"><thead><tr class="text-muted"><th>Part</th><th>Account</th><th>Files</th><th class="text-end">Size</th><th>State</th><th>Link</th></tr></thead><tbody>';
    info.accounts.forEach(function (a) {
      html += "<tr><td>" + Number(a.part_no) + " of " + Number(partCount(info)) + "</td><td class=\"text-break\">" + esc(a.email) + (a.primary ? ' <span class="text-muted">(main)</span>' : "") +
        (a.account_missing ? ' <span class="text-danger">account removed</span> <button type="button" class="btn btn-sm btn-outline-warning py-0" onclick="SpanUI.act(\'replan-part\',' + id + ',' + Number(a.id) + ')">Re-plan this part</button>' : "") +
        (a.marker === "Failed" ? ' <span class="text-warning">marker missing</span>' : "") + "</td><td>" +
        a.files.map(function (f) { return '<div class="text-break">' + esc(f.rel) + " " + stateBadge(f.state) + " <span class=\"text-muted\">" + esc(fmtBytes(f.size)) + "</span></div>"; }).join("") +
        '</td><td class="text-end text-nowrap">' + esc(fmtBytes(a.bytes)) + "</td><td>" + stateBadge(a.state) + "</td><td>" +
        (a.link ? '<span class="text-success">ok</span>' : '<span class="text-warning">link missing</span>') + "</td></tr>";
    });
    html += "</tbody></table></div>";
    html += '<div class="d-flex flex-wrap gap-1 mb-2">';
    html += '<button type="button" class="btn btn-sm btn-outline-info" onclick="SpanUI.act(\'copy-links\',' + id + ')">Copy all links</button>';
    html += '<button type="button" class="btn btn-sm btn-outline-secondary" onclick="SpanUI.act(\'copy-commands\',' + id + ')">Copy download commands</button>';
    if (info.marker_missing) {
      html += '<button type="button" class="btn btn-sm btn-outline-warning" onclick="SpanUI.act(\'retry-markers\',' + id + ')">Retry marker files</button>';
    }
    if (info.failed_files > 0 || info.rollup === "Partial" || info.rollup === "Failed") {
      html += '<button type="button" class="btn btn-sm btn-outline-danger" onclick="SpanUI.act(\'retry-failed\',' + id + ')">Retry failed files' + (info.failed_files ? " (" + Number(info.failed_files) + ")" : "") + "</button>";
    }
    html += "</div>";
    if (missing.length) {
      html += '<div class="small text-warning mb-2">link missing for ' + plural(missing.length, "account") + ' <button type="button" class="btn btn-sm btn-outline-warning py-0 ms-1" onclick="SpanUI.act(\'make-links\',' + id + ')">Retry link creation</button></div>';
    }
    html += '<div data-role="span-fallback"></div></div>';
    return html;
  }

  // ---------------------------------------------------------------- DOM / network (browser only)
  function toast(msg, cls) { if (typeof root.showToast === "function") root.showToast(msg, cls); }

  function runCommand(command, args) {
    const body = args === undefined ? { command: command } : { command: command, args: args };
    return root.fetch("/run-command", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { return r.json(); });
  }

  function showFallback(fileId, text) {
    const panel = root.document.getElementById("span-panel-" + fileId);
    const slot = panel && panel.querySelector('[data-role="span-fallback"]');
    if (!slot) return;
    slot.innerHTML = '<div class="small text-muted mt-2">Copy is blocked here; select this text and copy it yourself:</div>' +
      '<textarea class="form-control form-control-sm" rows="4" readonly style="font-family:monospace">' + esc(text) + "</textarea>";
    const ta = slot.querySelector("textarea");
    ta.focus();
    ta.select();
  }

  function copyText(fileId, text, okMsg) {
    const nav = root.navigator;
    if (nav && nav.clipboard && nav.clipboard.writeText) {
      return nav.clipboard.writeText(text).then(function () { toast(okMsg, "bg-success"); }, function () { showFallback(fileId, text); });
    }
    showFallback(fileId, text);
    return Promise.resolve();
  }

  function renderPanel(fileId) {
    const info = SpanUI.info[fileId];
    const panel = root.document.getElementById("span-panel-" + fileId);
    if (!info || !panel) return;
    panel.innerHTML = buildPanelHtml(info, SpanUI.stale ? "Could not refresh; showing the last known state." : "");
  }

  SpanUI.toggle = function (fileId) {
    const panel = root.document.getElementById("span-panel-" + fileId);
    if (!panel) return;
    const open = panel.classList.contains("d-none");
    if (open) renderPanel(fileId);          // lazy: only drawn when first opened
    panel.classList.toggle("d-none", !open);
  };

  SpanUI.setInfo = function (map, stale) {
    SpanUI.stale = !!stale;
    if (map) SpanUI.info = map;
    if (!root.document) return;
    Object.keys(SpanUI.info).forEach(function (id) {
      const panel = root.document.getElementById("span-panel-" + id);
      if (panel && !panel.classList.contains("d-none")) renderPanel(id);
    });
  };

  SpanUI.refresh = function () {
    return runCommand("file_span_info").then(
      function (d) { if (d && d.status === 200) SpanUI.setInfo(d.folders || {}, false); else SpanUI.setInfo(null, true); },
      function () { SpanUI.setInfo(null, true); }
    );
  };

  SpanUI.act = function (action, fileId, extra) {
    const info = SpanUI.info[fileId];
    if (!info) return;
    if (action === "copy-links") return copyText(fileId, linksText(info), "Links copied");
    if (action === "copy-commands") return copyText(fileId, commandsText(info), "Download commands copied");
    const cmd = { "retry-failed": "transfer_retry_failed:" + fileId, "make-links": "transfer_missing_links:" + fileId,
                  "retry-markers": "transfer_marker_retry:" + fileId, "replan-part": "transfer_span_replan_part:" + fileId + ":" + Number(extra) }[action];
    if (!cmd) return;
    toast({ "make-links": "Creating missing links in the background...", "retry-markers": "Retrying marker files...",
            "replan-part": "Re-planning that part..." }[action] || "Retrying failed files...", "bg-info");
    return runCommand(cmd).then(
      function (d) { toast(d.message || "Done", d.status === 200 ? "bg-success" : "bg-danger"); },
      function () { toast("Request failed", "bg-danger"); }
    );
  };

  // ---- the upload dialog: shown when the folder does not fit one account
  function area() { return root.document.getElementById("spanPlanArea"); }

  function showPlan(banner) {
    const a = area();
    if (!a) return;
    a.classList.remove("d-none");
    a.innerHTML = buildPlanHtml(SpanUI.plan, banner);
    const btn = root.document.getElementById("acceptPlanBtn");
    if (btn) {
      btn.classList.remove("d-none");
      btn.disabled = !(SpanUI.plan && SpanUI.plan.ok && SpanUI.plan.mode === "span");
    }
  }

  SpanUI.resetModal = function () {
    SpanUI.plan = null;
    SpanUI.overrides = {};
    const a = area();
    if (a) { a.classList.add("d-none"); a.innerHTML = ""; }
    const btn = root.document.getElementById("acceptPlanBtn");
    if (btn) btn.classList.add("d-none");
  };

  SpanUI.loadPlan = function (banner) {
    return runCommand("transfer_span_plan", { file_id: SpanUI.fileId, overrides: SpanUI.overrides }).then(
      function (d) {
        if (d.status === 200) { SpanUI.plan = d.plan; showPlan(banner); } else { toast(d.message || "Could not build a plan", "bg-danger"); }
      },
      function () { toast("Could not build a plan", "bg-danger"); }
    );
  };

  SpanUI.openPlan = function (fileId) {
    SpanUI.fileId = fileId;
    SpanUI.overrides = {};
    const sel = root.document.getElementById("megaAccountDropdown");
    const lab = root.document.querySelector('label[for="megaAccountDropdown"]');
    const start = root.document.getElementById("startUploadBtn");
    if (sel) sel.classList.add("d-none");
    if (lab) lab.classList.add("d-none");
    if (start) start.classList.add("d-none");
    return SpanUI.loadPlan("This folder does not fit one account. Review the plan below; nothing is queued until you accept it.");
  };

  SpanUI.change = function (fromId, toId) {
    // Overrides are keyed by the account the planner first chose; follow an earlier change of the same group.
    const key = Object.keys(SpanUI.overrides).find(function (k) { return SpanUI.overrides[k] === Number(fromId); });
    SpanUI.overrides[key !== undefined ? key : fromId] = Number(toId);
    return SpanUI.loadPlan();
  };

  SpanUI.accept = function () {
    if (!SpanUI.plan) return Promise.resolve();
    return runCommand("transfer_span_accept", { file_id: SpanUI.fileId, overrides: SpanUI.overrides, signature: SpanUI.plan.signature }).then(
      function (d) {
        if (d.status === 409 && d.plan) {                 // account usage changed: show the new plan, do not use the stale one
          SpanUI.plan = d.plan;
          SpanUI.overrides = d.plan.overrides || SpanUI.overrides;
          return showPlan(d.message);
        }
        if (d.status === 200) {
          toast(d.message || "Queued", "bg-success");
          const m = root.mdb && root.document.getElementById("uploadToCloudModal") && root.mdb.Modal.getInstance(root.document.getElementById("uploadToCloudModal"));
          if (m) m.hide();
          if (typeof root.loadFilesTable === "function") root.loadFilesTable();
        } else {
          if (d.plan) SpanUI.plan = d.plan;
          showPlan(d.message || "Could not queue this folder");
        }
      },
      function () { toast("Request failed", "bg-danger"); }
    );
  };

  SpanUI.esc = esc;
  SpanUI.fmtBytes = fmtBytes;
  SpanUI.summaryText = summaryText;
  SpanUI.buildToggleHtml = buildToggleHtml;
  SpanUI.buildPanelHtml = buildPanelHtml;
  SpanUI.buildPlanHtml = buildPlanHtml;
  SpanUI.linksText = linksText;
  SpanUI.commandsText = commandsText;
  SpanUI.describeFiles = describeFiles;

  root.SpanUI = SpanUI;
  if (typeof module !== "undefined" && module.exports) module.exports = SpanUI;
})(typeof window !== "undefined" ? window : globalThis);
