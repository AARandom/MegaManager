// Split-file UI shared by the Files page: summary badge, expandable part table, copy helpers.
// Pure builders (no DOM needed) so they can be tested in Node; DOM helpers only run in a browser.
(function (root) {
  "use strict";

  const SplitUI = { info: {}, stale: false };

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtBytes(bytes) {
    bytes = Number(bytes);
    if (!isFinite(bytes)) return "-";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (bytes >= 1024 && i < units.length - 1) {
      bytes /= 1024;
      i++;
    }
    return bytes.toFixed(2) + " " + units[i];
  }

  function stateBadge(state, failed) {
    if (failed) return '<span class="badge-failed">Failed</span>';
    if (state === "Verified" || state === "Uploaded") return '<span class="badge-synced">' + esc(state) + "</span>";
    if (state === "Staged") return '<span class="badge-cloud">Staged</span>';
    return '<span class="badge-local">' + esc(state || "Planned") + "</span>";
  }

  function plural(n, word) {
    return n + " " + word + (n === 1 ? "" : "s");
  }

  function summaryText(info) {
    return plural(info.split_files, "split file") + ", " + plural(info.part_count, "part") + ", " + info.rollup;
  }

  // The little button under the folder name. Empty for folders without split files.
  function buildToggleHtml(info) {
    if (!info || !info.part_count) return "";
    const cls = info.rollup === "Failed" ? "text-danger" : info.rollup === "Uploaded" ? "text-success" : "text-info";
    return (
      '<div class="mt-1"><button type="button" class="btn btn-link btn-sm p-0 ' + cls + '" ' +
      'id="split-toggle-' + Number(info.file_id) + '" onclick="SplitUI.toggle(' + Number(info.file_id) + ')">' +
      '<i class="fas fa-puzzle-piece me-1"></i>' + esc(summaryText(info)) + "</button></div>" +
      '<div id="split-panel-' + Number(info.file_id) + '" class="d-none mt-2"></div>'
    );
  }

  function linkLines(info) {
    // One line per account: its share link and which parts are on it (no account emails: this is
    // meant to be pasted to a friend).
    const lines = [];
    info.accounts.forEach(function (a, i) {
      const where = "Link " + (i + 1) + " of " + info.accounts.length + " (" + a.parts.join(", ") + ")";
      lines.push(a.link ? where + ": " + a.link : where + ": link missing");
    });
    return lines;
  }

  function linksText(info) {
    return linkLines(info).join("\n");
  }

  function commandsText(info) {
    const lines = ["# Download every link below into ONE folder, then double-click the .JOIN file there."];
    info.accounts.forEach(function (a, i) {
      lines.push("# Link " + (i + 1) + " holds: " + a.parts.join(", "));
      lines.push(a.link ? 'mega-get "' + a.link + '" .' : "# link missing for this account");
    });
    return lines.join("\n");
  }

  function buildPartsTable(info) {
    const rows = info.parts
      .map(function (p) {
        return (
          "<tr><td>" + esc(p.name) + "</td><td>" + esc(p.email || "unassigned") + "</td>" +
          '<td class="text-break">' + esc(p.remote_path || "-") + "</td>" +
          '<td class="text-end text-nowrap">' + esc(fmtBytes(p.size)) + "</td>" +
          "<td>" + stateBadge(p.state, !!p.error) + (p.error ? '<div class="small text-danger">' + esc(p.error) + "</div>" : "") + "</td></tr>"
        );
      })
      .join("");
    return (
      '<div class="table-responsive" style="overflow-x:auto"><table class="table table-sm table-borderless mb-2 small">' +
      '<thead><tr class="text-muted"><th>Part</th><th>Account</th><th>Remote path</th><th class="text-end">Size</th><th>State</th></tr></thead>' +
      "<tbody>" + rows + "</tbody></table></div>"
    );
  }

  function buildPanelHtml(info, note) {
    const id = Number(info.file_id);
    const missing = info.accounts.filter(function (a) { return a.link_missing; });
    let html = '<div class="p-2 rounded" style="background: rgba(255,255,255,0.03);">';
    if (note) html += '<div class="small text-warning mb-1" data-role="split-note">' + esc(note) + "</div>";
    if (info.plan_error) html += '<div class="small text-danger mb-1">' + esc(info.plan_error) + "</div>";
    html += buildPartsTable(info);
    html += '<div class="d-flex flex-wrap gap-1 mb-2">';
    html += '<button type="button" class="btn btn-sm btn-outline-info" onclick="SplitUI.act(\'copy-links\',' + id + ')">Copy all links</button>';
    html += '<button type="button" class="btn btn-sm btn-outline-secondary" onclick="SplitUI.act(\'copy-commands\',' + id + ')">Copy download commands</button>';
    html += '<button type="button" class="btn btn-sm btn-outline-secondary" onclick="SplitUI.act(\'open-dir\',' + id + ')">Open join files folder</button>';
    if (info.failed_parts > 0) {
      html += '<button type="button" class="btn btn-sm btn-outline-danger" onclick="SplitUI.act(\'retry-parts\',' + id + ')">Retry failed parts (' + Number(info.failed_parts) + ")</button>";
    }
    html += "</div>";
    if (missing.length) {
      html += '<div class="small text-warning mb-2">link missing for ' + plural(missing.length, "account") + " " +
        '<button type="button" class="btn btn-sm btn-outline-warning py-0 ms-1" onclick="SplitUI.act(\'make-links\',' + id + ')">Create missing links</button></div>';
    }
    html += '<div class="small text-muted">Friends download all parts into one folder with the .JOIN file and double-click it.</div>';
    html += '<div data-role="split-fallback"></div></div>';
    return html;
  }

  // ---- DOM / network helpers (browser only) ----------------------------------------------
  function toast(msg, cls) {
    if (typeof root.showToast === "function") root.showToast(msg, cls);
  }

  function runCommand(command) {
    return root
      .fetch("/run-command", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ command: command }),
      })
      .then(function (r) { return r.json(); });
  }

  function showFallback(fileId, text) {
    const panel = root.document.getElementById("split-panel-" + fileId);
    const slot = panel && panel.querySelector('[data-role="split-fallback"]');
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
      return nav.clipboard.writeText(text).then(
        function () { toast(okMsg, "bg-success"); },
        function () { showFallback(fileId, text); }
      );
    }
    showFallback(fileId, text);
    return Promise.resolve();
  }

  function renderPanel(fileId) {
    const info = SplitUI.info[fileId];
    const panel = root.document.getElementById("split-panel-" + fileId);
    if (!info || !panel) return;
    panel.innerHTML = buildPanelHtml(info, SplitUI.stale ? "Could not refresh; showing the last known state." : "");
  }

  SplitUI.toggle = function (fileId) {
    const panel = root.document.getElementById("split-panel-" + fileId);
    if (!panel) return;
    const open = panel.classList.contains("d-none");
    if (open) renderPanel(fileId); // rendered lazily, only when first opened
    panel.classList.toggle("d-none", !open);
  };

  // Replace the data; open panels are redrawn in place.
  SplitUI.setInfo = function (map, stale) {
    SplitUI.stale = !!stale;
    if (map) SplitUI.info = map;
    if (!root.document) return;
    Object.keys(SplitUI.info).forEach(function (id) {
      const panel = root.document.getElementById("split-panel-" + id);
      if (panel && !panel.classList.contains("d-none")) renderPanel(id);
    });
  };

  SplitUI.act = function (action, fileId) {
    const info = SplitUI.info[fileId];
    if (!info) return;
    if (action === "copy-links") return copyText(fileId, linksText(info), "Links copied");
    if (action === "copy-commands") return copyText(fileId, commandsText(info), "Download commands copied");
    const cmd = { "open-dir": "file_open_join_dir:", "retry-parts": "transfer_retry_parts:" }[action];
    if (action === "make-links") {
      toast("Creating missing links in the background...", "bg-info");
      return runCommand("transfer_missing_links").then(
        function (d) { toast(d.message || "Started", d.status === 200 ? "bg-success" : "bg-danger"); },
        function () { toast("Could not start link creation", "bg-danger"); }
      );
    }
    if (cmd) {
      return runCommand(cmd + fileId).then(
        function (d) { toast(d.message || "Done", d.status === 200 ? "bg-success" : "bg-danger"); },
        function () { toast("Request failed", "bg-danger"); }
      );
    }
  };

  // Fetch split info; on failure keep the last known data and mark it stale.
  SplitUI.refresh = function () {
    return runCommand("file_split_info").then(
      function (d) {
        if (d && d.status === 200) SplitUI.setInfo(d.folders || {}, false);
        else SplitUI.setInfo(null, true);
      },
      function () { SplitUI.setInfo(null, true); }
    );
  };

  SplitUI.esc = esc;
  SplitUI.summaryText = summaryText;
  SplitUI.buildToggleHtml = buildToggleHtml;
  SplitUI.buildPanelHtml = buildPanelHtml;
  SplitUI.linksText = linksText;
  SplitUI.commandsText = commandsText;
  SplitUI.stateBadge = stateBadge;

  root.SplitUI = SplitUI;
  if (typeof module !== "undefined" && module.exports) module.exports = SplitUI;
})(typeof window !== "undefined" ? window : globalThis);
