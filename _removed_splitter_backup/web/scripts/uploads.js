let lastRenderedLogsCount = 0;

// Uploads run in two independent lanes: rclone (small files) and MEGAcmd (large files).
const LANE_IDS = ["rclone", "megacmd"];
const LANE_LABEL = { rclone: "rclone", megacmd: "MEGAcmd" };
window.lanesPaused = { rclone: false, megacmd: false };

function escHtml(v) {
  return String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// A folder with split files has several jobs in one lane (one per part), so cards are keyed by job.
function itemKey(prefix, item) {
  return `${prefix}:${item.job_id != null ? "j" + item.job_id : "f" + item.file_id}`;
}

function setRefreshNote(show) {
  let el = document.getElementById("uploads-refresh-note");
  if (!el) {
    const anchor = document.getElementById("lane-pane-rclone");
    if (!anchor) return;
    el = document.createElement("div");
    el.id = "uploads-refresh-note";
    el.className = "small text-warning mb-2 d-none";
    el.textContent = "Could not refresh; showing the last known state.";
    anchor.before(el);
  }
  el.classList.toggle("d-none", !show);
}

function showLane(lane) {
  LANE_IDS.forEach((l) => {
    document.getElementById("lane-pane-" + l)?.classList.toggle("d-none", l !== lane);
    document.getElementById("lane-tab-" + l)?.classList.toggle("active", l === lane);
  });
  try { localStorage.setItem("mm-upload-lane", lane); } catch (e) {}
}

let _uploadsFetchInFlight = false;
function fetchOngoingUploads() {
  if (_uploadsFetchInFlight) return;
  _uploadsFetchInFlight = true;
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `command=transfer_status`,
  })
    .then((res) => res.json())
    .then((data) => {
      setRefreshNote(data.status !== 200);
      if (data.status === 200) {
        updatePauseUi(data.lanes_paused || {});
        updateSpeedHeader(data);
        if (Array.isArray(data.uploads)) {
          LANE_IDS.forEach((lane) => {
            const laneStats = (data.lanes && data.lanes[lane]) || {};
            displayOngoingUploads(
              lane,
              data.uploads.filter((u) => (u.lane || "rclone") === lane),
              data.is_calculating,
              data.calculating_message,
              laneStats.queued_total_size
            );
          });
        }
        if (Array.isArray(data.logs)) {
          renderTransferLogs(data.logs);
        }
      }
    })
    .catch((err) => {
      console.error("Error fetching uploads:", err);
      setRefreshNote(true);
    })
    .finally(() => {
      _uploadsFetchInFlight = false;
    });
}

function formatBytes(bytes, decimals = 2) {
  if (!bytes || isNaN(bytes) || Number(bytes) === 0) return "0 B";
  const k = 1024;
  const dm = decimals < 0 ? 0 : decimals;
  const sizes = ["B", "KB", "MB", "GB", "TB", "PB"];
  const i = Math.floor(Math.log(Number(bytes)) / Math.log(k));
  return parseFloat((Number(bytes) / Math.pow(k, i)).toFixed(dm)) + "" + sizes[i];
}

function updateSpeedHeader(data) {
  const speedMBS = document.getElementById("speedMBS");
  const speedMBPS = document.getElementById("speedMBPS");
  const speedIcon = document.getElementById("speedIcon");

  const formattedSpeed = data.formatted_speed || "0.00 MB/s";
  const formattedMbps = data.formatted_mbps || "(0.0 Mbps)";
  const speedVal = Number(data.speed_mb_s) || 0;

  if (speedMBS) {
    speedMBS.textContent = formattedSpeed;
    if (speedVal > 0) {
      speedMBS.className = "text-success fw-bold";
    } else {
      speedMBS.className = "text-info";
    }
  }
  if (speedMBPS) speedMBPS.textContent = formattedMbps;

  if (speedIcon) {
    if (speedVal > 0) {
      speedIcon.className = "fas fa-gauge text-success fs-5";
    } else {
      speedIcon.className = "fas fa-gauge text-info fs-5";
    }
  }
}

function displayOngoingUploads(lane, uploads, isCalculating, calculatingMessage, queuedTotalSize) {
  const uploadsList = document.getElementById("uploads-list-" + lane);
  const pendingList = document.getElementById("pending-list-" + lane);
  const pendingSection = document.getElementById("pending-section-" + lane);
  const calculatingBanner = document.getElementById("calculating-banner");
  const calculatingMsgEl = document.getElementById("calculating-message");
  const activeCountEl = document.getElementById("active-transfers-count-" + lane);
  const pendingCountEl = document.getElementById("pending-queue-count-" + lane);
  const pendingSizeEl = document.getElementById("pending-queue-size-" + lane);
  const badgeEl = document.getElementById("lane-badge-" + lane);
  if (!uploadsList) return;
  if (badgeEl) badgeEl.textContent = (uploads || []).length;

  if (isCalculating) {
    if (calculatingBanner) {
      calculatingBanner.classList.remove("d-none");
      if (calculatingMsgEl && calculatingMessage) {
        calculatingMsgEl.textContent = calculatingMessage;
      }
    }
  } else {
    if (calculatingBanner) {
      calculatingBanner.classList.add("d-none");
    }
  }

  if (!uploads || uploads.length === 0) {
    if (isCalculating && lane === "rclone") {
      uploadsList.innerHTML = `
 <div class="col-12 empty-state">
 <div class="card p-5 border-dashed border-info border-opacity-25" style="background: rgba(56, 189, 248, 0.03);">
 <div class="spinner-border text-info mb-3" style="width: 2.5rem; height: 2.5rem;" role="status"></div>
 <h4 class="fw-bold text-white">Calculating Allocations...</h4>
 <p class="text-muted mb-0">${calculatingMessage || "Working out which files fit into your MEGA accounts..."}</p>
 </div>
 </div>
 `;
    } else {
      uploadsList.innerHTML = `
 <div class="col-12 empty-state">
 <div class="card p-5 border-dashed">
 <i class="fas fa-satellite-dish opacity-25 mb-3 fs-1"></i>
 <h4 class="fw-bold">All Quiet on the Cloud</h4>
 <p class="text-muted">${lane === "megacmd" ? "Files above the size cutoff, and any failures, will appear here." : "Active transfers and recent failures will appear here."}</p>
 </div>
 </div>
 `;
    }
    if (activeCountEl) activeCountEl.textContent = "0 active";
    if (pendingCountEl) pendingCountEl.textContent = "0 queued";
    if (pendingSizeEl) pendingSizeEl.textContent = "0 B";
    pendingList.innerHTML = "";
    pendingSection.classList.add("d-none");
    return;
  }

  const ongoing = uploads.filter((u) => u.upload_status !== "Queued" && u.upload_status !== "Pending");
  const pending = uploads.filter((u) => u.upload_status === "Queued" || u.upload_status === "Pending");

  const trulyActive = ongoing.filter((u) => u.upload_status === "In Progress");

  if (activeCountEl) {
    activeCountEl.textContent = `${trulyActive.length} ${window.lanesPaused[lane] ? "paused" : "active"}`;
  }
  if (pendingCountEl) {
    pendingCountEl.textContent = `${pending.length} queued`;
  }
  if (pendingSizeEl) {
    if (queuedTotalSize) {
      pendingSizeEl.textContent = queuedTotalSize;
    } else {
      const calcBytes = pending.reduce((sum, u) => sum + (parseInt(u.folder_size) || 0), 0);
      pendingSizeEl.textContent = formatBytes(calcBytes);
    }
  }

  // 1. Render Ongoing/Failed
  if (ongoing.length === 0) {
    uploadsList.innerHTML = `
 <div class="col-12">
 <div class="card p-4 text-center border-dashed border-white border-opacity-10 opacity-50">
 <p class="mb-0 text-muted small">No active or failed transfers detected.</p>
 </div>
 </div>
 `;
  } else {
    const isSingleActive = ongoing.length === 1;
    reconcileList(uploadsList, ongoing, (u) => renderUploadItem(u, false, isSingleActive), "o");
  }

  // 2. Render Pending Queue (Full Width)
  if (pending.length > 0) {
    pendingSection.classList.remove("d-none");
    reconcileList(pendingList, pending, (u) => renderUploadItem(u, true, false), "p");
  } else {
    pendingList.innerHTML = "";
    pendingSection.classList.add("d-none");
  }
}

// Updates an existing card in place so the progress bar animates smoothly instead of
// being thrown away and rebuilt (which restarted its animation on every refresh).
function patchUploadCard(el, fresh) {
  ["status", "meta", "bar"].forEach((role) => {
    const from = fresh.querySelector(`[data-role="${role}"]`);
    const to = el.querySelector(`[data-role="${role}"]`);
    if (!from || !to) return;
    if (role === "bar") {
      to.style.width = from.style.width;
      to.setAttribute("aria-valuenow", from.getAttribute("aria-valuenow"));
    } else if (to.innerHTML !== from.innerHTML) {
      to.innerHTML = from.innerHTML;
    }
  });
}

// Keyed reconcile: reuse cards whose structure is unchanged, replace the rest, drop the gone.
function reconcileList(container, items, build, prefix) {
  const existing = new Map();
  Array.from(container.children).forEach((el) => {
    if (el.dataset && el.dataset.key) existing.set(el.dataset.key, el);
    else el.remove();
  });
  const seen = new Set();
  let cursor = container.firstElementChild;
  items.forEach((item) => {
    const key = itemKey(prefix, item);
    seen.add(key);
    const fresh = build(item);
    fresh.dataset.key = key;
    const old = existing.get(key);
    if (old && old.dataset.struct === fresh.dataset.struct) {
      patchUploadCard(old, fresh);
      if (old === cursor) cursor = cursor.nextElementSibling;
      else container.insertBefore(old, cursor);
    } else {
      if (old) {
        if (old === cursor) cursor = old.nextElementSibling;
        old.remove();
      }
      container.insertBefore(fresh, cursor);
    }
  });
  existing.forEach((el, key) => {
    if (!seen.has(key)) el.remove();
  });
}

function renderUploadItem(upload, isPendingQueue = false, isSingleActive = false) {
  const isFailed = upload.upload_status && upload.upload_status.startsWith("Failed");
  const isStopped = upload.upload_status === "Stopped";
  const isPending = upload.upload_status === "Queued" || upload.upload_status === "Pending";
  const progressVal = Math.min(100, Math.max(0, parseInt(upload.progress) || 0));
  const col = document.createElement("div");

  if (isPendingQueue) {
    col.classList.add("col-12", "col-md-6", "col-xl-4", "col-xxl-3");

    col.innerHTML = `
 <div class="card border border-secondary border-opacity-25 shadow-sm h-100" style="background: rgba(255,255,255,0.02); border-radius: 8px;">
 <div class="card-body p-2 d-flex align-items-center justify-content-between gap-2">
 <div class="d-flex align-items-center gap-2 overflow-hidden">
 <div class="d-flex align-items-center justify-content-center rounded bg-secondary bg-opacity-10 text-muted flex-shrink-0" style="width: 28px; height: 28px;">
 <i class="fas fa-clock" style="font-size: 0.75rem;"></i>
 </div>
 <div class="text-truncate">
 <div class="text-white fw-bold text-truncate" style="font-size: 0.8rem;" title="${escHtml(upload.file_name || "Unnamed Folder")}">
 ${escHtml(upload.file_name || "Unnamed Folder")}
 </div>
 <div class="text-muted text-truncate" style="font-size: 0.7rem;">
 <i class="fas fa-cloud me-1 opacity-75"></i>${upload.account_email || "Unassigned"}
 ${upload.post_upload_pct ? `<span class="text-info opacity-75 ms-1" style="font-size: 0.65rem;">(${upload.post_upload_pct}% full after upload)</span>` : ""}
 </div>
 </div>
 </div>
 <div class="d-flex flex-column align-items-end flex-shrink-0">
 <span class="badge bg-dark text-warning border border-warning border-opacity-40 py-1 px-2 font-monospace mb-1" style="font-size: 0.7rem;">
 ${upload.folder_size ? formatBytes(upload.folder_size) : "0 B"}
 </span>
 <div class="d-flex align-items-center gap-2 mt-1">
 <span class="text-muted" style="font-size: 0.65rem;">#${upload.file_id}</span>
 <button class="btn btn-link text-danger p-0 m-0" style="line-height: 1;" title="Cancel Upload" onclick="clearUpload(${upload.file_id})">
 <i class="fas fa-times-circle fs-6"></i>
 </button>
 </div>
 </div>
 </div>
 </div>
 `;
    col.dataset.struct = ["p", upload.upload_status, upload.account_email, upload.post_upload_pct, upload.folder_size, upload.file_name].join("|");
    return col;
  }

  if (isSingleActive) {
    col.classList.add("col-12");
  } else {
    col.classList.add("col-12", "col-md-6");
  }

  const isPaused = !!window.lanesPaused[upload.lane || "rclone"] && upload.upload_status === "In Progress";
  const cardClass = isPaused
    ? "border-warning border-opacity-25"
    : isFailed
    ? "border-danger border-opacity-25"
    : isStopped
      ? "border-warning border-opacity-25"
      : isPending
        ? "border-secondary border-opacity-25"
        : "border-info border-opacity-30";
  const statusIcon = isPaused
    ? "fa-pause text-warning"
    : isFailed
    ? "fa-exclamation-circle text-danger"
    : isStopped
      ? "fa-hand-paper text-warning"
      : isPending
        ? "fa-clock text-muted"
        : "fa-arrow-up text-info";
  const stage = upload.stage || "Uploading";
  const statusText = isPaused ? `Paused (${progressVal}%)` : isFailed ? upload.upload_status : isStopped ? "Stopped" : isPending ? "Queued" : `${stage} (${progressVal}%)`;
  const isSplitJob = upload.kind === "part" || upload.kind === "join";

  const sizeBadge = upload.folder_size
    ? `<span class="badge bg-dark text-warning border border-warning border-opacity-40 py-1 px-2 small fw-bold font-monospace flex-shrink-0" style="font-size: 0.75rem;">${formatBytes(upload.folder_size)}</span>`
    : "";

  col.innerHTML = `
 <div class="card h-100 ${cardClass} shadow-sm" style="background: rgba(255,255,255,0.02);">
 <div class="card-body p-3 d-flex flex-column justify-content-between">
 <div>
 <div class="d-flex justify-content-between align-items-start gap-2 mb-2">
 <h6 class="fw-bold mb-0 text-white" style="word-break: break-word; overflow-wrap: anywhere; line-height: 1.35; font-size: 0.95rem;">
 <i class="fas ${statusIcon} me-2 flex-shrink-0"></i>${escHtml(upload.file_name || "Unnamed Folder")}
 </h6>
 <div class="d-flex align-items-center gap-1 flex-shrink-0">
 ${sizeBadge}
 <span class="badge rounded-pill bg-body-tertiary border border-secondary border-opacity-25 py-1 px-2 small text-muted flex-shrink-0">
 #${upload.file_id}
 </span>
 </div>
 </div>

 <div class="d-flex justify-content-between align-items-center mb-2 flex-wrap gap-1">
 <small data-role="status" class="fw-bold ${isFailed ? "text-danger" : isPending ? "text-muted" : "text-info"}" style="font-size: 0.8rem;">
 ${statusText}
 </small>
 <div class="text-end" data-role="meta">
 ${
   !isPending && !isFailed && upload.speed
     ? `<span class="me-2 text-muted small"><i class="fas fa-gauge me-1 text-info opacity-75"></i>${upload.speed}</span>`
     : ""
 }
 ${
   !isPending && !isFailed && upload.eta
     ? `<span class="text-muted small"><i class="fas fa-clock me-1 text-info opacity-75"></i>${upload.eta}</span>`
     : ""
 }
 </div>
 </div>

 <!-- Progress Bar -->
 <div class="progress mb-2" style="height: 6px !important; background-color: rgba(255,255,255,0.08);">
 <div class="progress-bar ${
   isFailed ? "bg-danger" : isPending ? "bg-secondary" : "bg-info"
 }" role="progressbar" data-role="bar" style="width: ${isPending ? 0 : progressVal}%" aria-valuenow="${progressVal}" aria-valuemin="0" aria-valuemax="100"></div>
 </div>
 </div>

 <div class="d-flex align-items-center justify-content-between mt-2 pt-2 border-top border-white border-opacity-10 gap-2">
 <div class="d-flex align-items-center gap-2" style="min-width: 0; flex: 1;">
 <i class="fas fa-cloud ${isFailed ? "text-danger" : "text-info"} opacity-75 flex-shrink-0"></i>
 <small class="text-muted text-truncate" style="word-break: break-all; overflow-wrap: anywhere; line-height: 1.25;">${
   upload.account_email || "Active process"
 } ${upload.post_upload_pct ? `<span class="text-info opacity-75 ms-1" style="font-size: 0.65rem;">(${upload.post_upload_pct}% full after upload)</span>` : ""}</small>
 </div>
 ${
   isFailed
     ? `
 <div class="d-flex gap-1 flex-shrink-0">
 ${
   isSplitJob
     ? `<button class="btn btn-sm btn-outline-danger py-1 px-2" onclick="retryFailedParts(${upload.file_id})"><i class="fas fa-redo me-1"></i> Retry failed parts</button>`
     : `<button class="btn btn-sm btn-outline-danger py-1 px-2" onclick="retryUpload(${upload.file_id})"><i class="fas fa-redo me-1"></i> Retry</button>`
 }
 <button class="btn btn-sm btn-outline-secondary py-1 px-2" onclick="clearUpload(${upload.file_id})">Clear</button>
 </div>
 `
     : isPending
       ? `<span class="badge text-muted border border-secondary border-opacity-25 px-2 py-1 small flex-shrink-0">Queued</span>`
       : `<span class="badge-local flex-shrink-0" style="font-size: 0.75rem;">${LANE_LABEL[upload.lane || "rclone"]}</span>`
 }
 </div>
 </div>
 </div>
 `;
  col.dataset.struct = [upload.kind, upload.upload_status, isSingleActive, isPaused, upload.account_email, upload.post_upload_pct, upload.file_name, upload.folder_size].join("|");
  return col;
}

// Matches progress log lines like "#1102 41% (1.695 GiB / 4.127 GiB) @ 10.854 MiB/s"
const PROGRESS_LOG_RE = /^#(\d+)\s+(\d+)%\s+\(([^)]+)\)\s*@\s*(.+)$/;

function buildProgressLogRowHtml(fileId, pct, sizeInfo, speed, time) {
  if (pct >= 100) {
    return `
 <div class="py-1 px-1 border-bottom border-white border-opacity-5 d-flex align-items-center gap-2" style="font-family: SFMono-Regular, Menlo, Monaco, Consolas, monospace;">
 <span class="text-muted opacity-60 flex-shrink-0" style="font-size: 0.72rem;">${time}</span>
 <span class="badge-synced flex-shrink-0" style="font-size: 0.62rem; padding: 0.15em 0.4em;">SUCCESS</span>
 <span class="text-white-50 small">#${fileId} · ${sizeInfo}</span>
 </div>
 `;
  }

  return `
 <div class="py-1 px-1 border-bottom border-white border-opacity-5" style="font-family: SFMono-Regular, Menlo, Monaco, Consolas, monospace;">
 <div class="d-flex align-items-center gap-2 mb-1">
 <span class="text-muted opacity-60 flex-shrink-0" style="font-size: 0.72rem;">${time}</span>
 <span class="badge-local flex-shrink-0" style="font-size: 0.62rem; padding: 0.15em 0.4em;">PROGRESS</span>
 <span class="text-white-50 small">#${fileId} · ${sizeInfo} · ${speed}</span>
 <span class="text-info small fw-semibold ms-auto">${pct}%</span>
 </div>
 <div class="progress">
 <div class="progress-bar bg-info" role="progressbar" style="width: ${pct}%" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"></div>
 </div>
 </div>
 `;
}

function renderTransferLogs(logs) {
  const container = document.getElementById("transfer-logs-stream");
  if (!container) return;

  if (!logs || logs.length === 0) {
    if (container.children.length === 0) {
      container.innerHTML = `
 <div class="text-muted text-center py-5 small opacity-50">
 <i class="fas fa-terminal mb-2 fs-4 d-block"></i>
 Waiting for stream events...
 </div>
 `;
    }
    return;
  }

  // Check if user is near bottom before updating to decide whether to autoscroll
  const isNearBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 60;

  // Collapse repeated progress ticks for the same file into one live-updating
  // row instead of a fresh line per update - with several files uploading at
  // once, ticks would otherwise flood out every other kind of log entry
  // within seconds. These are rendered as their own block, sorted by file ID,
  // rather than interleaved at each tick's chronological position - keeping
  // them interleaved made every row jump around on every poll, since
  // whichever file happened to report last kept hopping to a new spot.
  const latestProgressByFile = new Map();
  const otherLogs = [];
  logs.forEach((log) => {
    if (log.level === "PROGRESS") {
      const m = log.message.match(PROGRESS_LOG_RE);
      if (m) {
        const [, fileId, pct, sizeInfo, speed] = m;
        latestProgressByFile.set(fileId, { fileId, pct: Number(pct), sizeInfo, speed, time: log.time });
        return;
      }
    }
    otherLogs.push(log);
  });

  let html = "";
  otherLogs.forEach((log) => {
    let levelBadgeClass = "badge bg-secondary bg-opacity-25 text-muted";
    if (log.level === "PROGRESS" || log.level === "TRANSFER") {
      levelBadgeClass = "badge-local";
    } else if (log.level === "SUCCESS") {
      levelBadgeClass = "badge-synced";
    } else if (log.level === "ERROR") {
      levelBadgeClass = "badge-failed";
    } else if (log.level === "QUEUE") {
      levelBadgeClass = "badge-cloud";
    } else if (log.level === "AUTH") {
      levelBadgeClass = "badge-auth";
    }

    html += `
 <div class="py-1 px-1 border-bottom border-white border-opacity-5 d-flex align-items-start gap-2" style="font-family: SFMono-Regular, Menlo, Monaco, Consolas, monospace;">
 <span class="text-muted opacity-60 flex-shrink-0" style="font-size: 0.72rem;">${log.time}</span>
 <span class="${levelBadgeClass} flex-shrink-0" style="font-size: 0.62rem; padding: 0.15em 0.4em;">${log.level}</span>
 <span class="text-white-50" style="word-break: break-word; overflow-wrap: anywhere; line-height: 1.35;">${log.message}</span>
 </div>
 `;
  });

  const sortedProgress = [...latestProgressByFile.values()].sort((a, b) => Number(a.fileId) - Number(b.fileId));
  sortedProgress.forEach((p) => {
    html += buildProgressLogRowHtml(p.fileId, p.pct, p.sizeInfo, p.speed, p.time);
  });

  container.innerHTML = html;

  if (isNearBottom || logs.length !== lastRenderedLogsCount) {
    container.scrollTop = container.scrollHeight;
  }
  lastRenderedLogsCount = logs.length;
}

function clearUploadLogs() {
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `command=transfer_status:clear_logs`,
  })
    .then((res) => res.json())
    .then(() => {
      const container = document.getElementById("transfer-logs-stream");
      if (container) {
        container.innerHTML = `
 <div class="text-muted text-center py-5 small opacity-50">
 <i class="fas fa-terminal mb-2 fs-4 d-block"></i>
 Logs cleared.
 </div>
 `;
      }
    })
    .catch((err) => console.error("Error clearing logs:", err));
}

function clearUpload(fileId) {
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `command=file_status_clear:${fileId}`,
  })
    .then((res) => res.json())
    .then((data) => {
      if (data.status === 200) {
        showToast(`#${fileId} cleared from uploads`, "bg-secondary");
        fetchOngoingUploads();
      }
    })
    .catch((err) => console.error("Error clearing upload:", err));
}

function retryFailedParts(fileId) {
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ command: `transfer_retry_parts:${fileId}` }),
  })
    .then((res) => res.json())
    .then(() => fetchOngoingUploads())
    .catch((err) => console.error("Retry parts failed:", err));
}

function retryUpload(fileId) {
  showToast(`Retrying upload for #${fileId}...`, "bg-info");
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `command=file_get_one:${fileId}`,
  })
    .then((res) => res.json())
    .then((data) => {
      if (data.status === 200 && data.file.m_account_id) {
        return fetch("/run-command", {
          method: "POST",
          headers: { "Content-Type": "application/x-www-form-urlencoded" },
          body: `command=transfer_upload:${fileId}:${data.file.m_account_id}`,
        });
      }
    })
    .then((res) => res?.json())
    .then((resData) => {
      if (resData && resData.status === 200) {
        showToast("Retry queued!", "bg-success");
      }
    });
}

function updatePauseUi(map) {
  window.lanesPaused = Object.assign({ rclone: false, megacmd: false }, map || {});
  window.uploadsPaused = LANE_IDS.some((l) => window.lanesPaused[l]);
  LANE_IDS.forEach((lane) => {
    const paused = !!window.lanesPaused[lane];
    const btn = document.getElementById("pauseUploadsBtn-" + lane);
    const banner = document.getElementById("paused-banner-" + lane);
    if (btn && !btn.dataset.busy) {
      btn.className = paused ? "btn btn-sm btn-warning py-1 px-2" : "btn btn-sm btn-outline-warning py-1 px-2";
      btn.innerHTML = paused ? '<i class="fas fa-play me-1"></i> Resume' : '<i class="fas fa-pause me-1"></i> Pause';
    }
    if (banner) banner.classList.toggle("d-none", !paused);
  });
}

function togglePauseUploads(lane) {
  const btn = document.getElementById("pauseUploadsBtn-" + lane);
  const action = window.lanesPaused[lane] ? "resume" : "pause";
  if (btn) {
    btn.dataset.busy = "1";
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> ' + (action === "pause" ? "Pausing..." : "Resuming...");
  }
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `command=transfer_pause:${action}:${lane}`,
  })
    .then((res) => res.json())
    .then((data) => {
      if (data.status === 200) {
        showToast("" + data.message, "bg-success");
        if (btn) delete btn.dataset.busy;
        updatePauseUi(data.lanes || {});
        fetchOngoingUploads();
      } else {
        showToast("" + data.message, "bg-danger");
      }
    })
    .catch((err) => {
      console.error(err);
      showToast("Failed to send pause command", "bg-danger");
    })
    .finally(() => {
      if (btn) {
        delete btn.dataset.busy;
        btn.disabled = false;
        updatePauseUi(window.lanesPaused);
      }
    });
}

function stopAllUploads(lane) {
  const btn = document.getElementById("stopAllUploadsBtn-" + lane);
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> Stopping...';
  }
  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: `command=transfer_stop_all:${lane}`,
  })
    .then((res) => res.json())
    .then((data) => {
      if (data.status === 200) {
        showToast("" + data.message, "bg-success");
        fetchOngoingUploads(); // refresh ui
      } else {
        showToast("" + data.message, "bg-danger");
      }
    })
    .catch((err) => {
      console.error(err);
      showToast("Failed to send stop command", "bg-danger");
    })
    .finally(() => {
      setTimeout(() => {
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = `<i class="fas fa-stop-circle me-1"></i> Stop All`;
        }
      }, 1000);
    });
}

function clearStoppedUploads() {
  const btns = Array.from(document.querySelectorAll(".clear-stopped-btn"));
  if (!btns.length) return;
  btns.forEach((b) => {
    b.disabled = true;
    b.innerHTML = `<i class="fas fa-spinner fa-spin me-1"></i> Clearing...`;
  });

  fetch("/run-command", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: " command=transfer_clear_stopped",
  })
    .then((res) => res.json())
    .then((data) => {
      if (data.status === 200) {
        showToast("" + data.message, "bg-success");
        fetchOngoingUploads(); // refresh ui
      } else {
        showToast("" + data.message, "bg-danger");
      }
    })
    .catch((err) => {
      console.error(err);
      showToast("Failed to send clear command", "bg-danger");
    })
    .finally(() => {
      setTimeout(() => {
        btns.forEach((b) => {
          b.disabled = false;
          b.innerHTML = `<i class="fas fa-eraser me-1"></i> Clear Stopped`;
        });
      }, 1000);
    });
}

const STREAM_PRESETS = [1, 2, 4, 8, 12, 16, 24, 32, 48, 64];
const CUTOFF_PRESETS = [0.1, 0.25, 0.5, 1, 2, 5, 10, 25, 50];
const uploadTuning = { max_concurrent_uploads: 5, rclone_transfers: 16, megacmd_min_size_gb: 1, megacmd_upload_connections: 12 };
const _tuningPending = {};
let _tuningTimer = null;

function renderUploadTuning() {
  const a = document.getElementById("maxConcurrentDisplay");
  const b = document.getElementById("streamsDisplay");
  if (a) a.textContent = uploadTuning.max_concurrent_uploads;
  if (b) b.textContent = uploadTuning.rclone_transfers;
  const c = document.getElementById("megacmdCutoffDisplay");
  if (c) c.textContent = uploadTuning.megacmd_min_size_gb;
  const k = document.getElementById("megacmdConnDisplay");
  if (k) k.textContent = uploadTuning.megacmd_upload_connections;
}

function loadUploadTuning() {
  fetch("/api/settings")
    .then((res) => res.json())
    .then((s) => {
      const n = (v, d) => (Number.isFinite(parseInt(v, 10)) ? parseInt(v, 10) : d);
      uploadTuning.max_concurrent_uploads = n(s.max_concurrent_uploads, 5);
      uploadTuning.rclone_transfers = n(s.rclone_transfers, 16);
      const g = parseFloat(s.megacmd_min_size_gb);
      uploadTuning.megacmd_min_size_gb = Number.isFinite(g) && g > 0 ? g : 1;
      const k = parseInt(s.megacmd_upload_connections, 10);
      uploadTuning.megacmd_upload_connections = Number.isFinite(k) ? k : 12;
      renderUploadTuning();
    })
    .catch(() => {});
}

function adjustUploadSetting(key, dir) {
  const cur = uploadTuning[key];
  let next = cur;
  if (key === "max_concurrent_uploads") {
    next = Math.max(1, Math.min(20, cur + dir));
  } else if (key === "megacmd_upload_connections") {
    next = Math.max(0, Math.min(16, cur + dir));
  } else if (key === "megacmd_min_size_gb") {
    const found = dir > 0 ? CUTOFF_PRESETS.find((v) => v > cur) : [...CUTOFF_PRESETS].reverse().find((v) => v < cur);
    if (found !== undefined) next = found;
  } else {
    const found = dir > 0 ? STREAM_PRESETS.find((v) => v > cur) : [...STREAM_PRESETS].reverse().find((v) => v < cur);
    if (found !== undefined) next = found;
  }
  if (next === cur) return;
  uploadTuning[key] = next;
  _tuningPending[key] = next;
  renderUploadTuning();
  clearTimeout(_tuningTimer);
  _tuningTimer = setTimeout(() => {
    const args = Object.assign({}, _tuningPending);
    Object.keys(_tuningPending).forEach((k) => delete _tuningPending[k]);
    fetch("/run-command", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ command: "system_settings", args }),
    })
      .then((res) => res.json())
      .then((data) => {
        if (data.status === 200 && /Ignored/.test(data.message || "")) {
          showToast("" + data.message, "bg-warning");
          loadUploadTuning();
        } else if (data.status === 200) {
          showToast("Saved" + (args.max_concurrent_uploads ? ` - ${args.max_concurrent_uploads} upload(s) at once` : "") + (args.rclone_transfers ? ` - ${args.rclone_transfers} streams each (next uploads)` : "") + (args.megacmd_upload_connections !== undefined ? ` - ${args.megacmd_upload_connections} MEGAcmd connection(s) per file (next file)` : "") + (args.megacmd_min_size_gb ? ` - MEGAcmd above ${args.megacmd_min_size_gb} GiB (next queued folders)` : ""), "bg-success");
          fetchOngoingUploads();
        } else {
          showToast("" + (data.message || "Could not save"), "bg-danger");
        }
      })
      .catch(() => showToast("Could not save upload settings", "bg-danger"));
  }, 500);
}

document.addEventListener("DOMContentLoaded", function () {
  try {
    const saved = localStorage.getItem("mm-upload-lane");
    if (saved && LANE_IDS.includes(saved)) showLane(saved);
  } catch (e) {}
  fetchOngoingUploads();
  loadUploadTuning();
  setInterval(() => {
    if (!document.hidden) fetchOngoingUploads();
  }, 2000);
});
