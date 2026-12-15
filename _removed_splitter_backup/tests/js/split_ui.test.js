// Run: JSDOM_PATH=<folder containing node_modules/jsdom> node --test tests/js
// (needs `npm i jsdom` somewhere; nothing here touches the network or the app)
const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const path = require("path");
const { createRequire } = require("module");
const req = createRequire(path.join(process.env.JSDOM_PATH || process.cwd(), "x.js"));
const { JSDOM } = req("jsdom");

const WEB = path.join(__dirname, "..", "..", "web", "scripts");
const SplitUI = require(path.join(WEB, "split_ui.js"));

function info(over) {
  return Object.assign({
    file_id: 5, folder: "Show", split_files: 1, part_count: 3, rollup: "Uploaded", failed_parts: 0, plan_error: null,
    accounts: [
      { id: 2, email: "secret1@x.com", parts: ["Movie.mkv.part001", "Movie.mkv.part002"], link: "https://mega.nz/folder/AAA", link_missing: false },
      { id: 3, email: "secret2@x.com", parts: ["Movie.mkv.part003"], link: null, link_missing: true },
    ],
    parts: [1, 2, 3].map((n) => ({ id: n, rel_path: "Movie.mkv", name: "Movie.mkv.part00" + n, no: n, count: 3, size: 10 * 1024 ** 3,
      state: "Verified", account_id: n < 3 ? 2 : 3, email: n < 3 ? "secret1@x.com" : "secret2@x.com", remote_path: "/Show/Movie.mkv.part00" + n, error: null })),
  }, over || {});
}

test("folder without split files renders nothing (no empty expander)", () => {
  assert.strictEqual(SplitUI.buildToggleHtml(undefined), "");
  assert.strictEqual(SplitUI.buildToggleHtml({ file_id: 1, part_count: 0 }), "");
});

test("summary and rows: parts, accounts, remote paths, badges", () => {
  assert.strictEqual(SplitUI.summaryText(info()), "1 split file, 3 parts, Uploaded");
  const html = SplitUI.buildPanelHtml(info());
  for (const n of ["part001", "part002", "part003"]) assert.ok(html.includes("Movie.mkv." + n));
  assert.ok(html.includes("secret1@x.com") && html.includes("/Show/Movie.mkv.part001"));
  assert.strictEqual((html.match(/badge-synced/g) || []).length, 3);
  assert.ok(html.includes("double-click it"));
  assert.ok(html.includes("table-responsive"));            // scrolls sideways on narrow screens
  assert.ok(!html.includes("Retry failed parts"));
});

test("names and paths are escaped", () => {
  const evil = info();
  evil.parts[0].name = '<img src=x onerror=alert(1)>.part001';
  evil.parts[0].remote_path = '/a"b<script>';
  const html = SplitUI.buildPanelHtml(evil);
  assert.ok(!html.includes("<img src=x") && !html.includes("<script>"));
  assert.ok(html.includes("&lt;img"));
});

test("copy texts: one line per account, no account emails, missing link marked", () => {
  const t = SplitUI.linksText(info());
  const lines = t.split("\n");
  assert.strictEqual(lines.length, 2);
  assert.ok(lines[0].includes("https://mega.nz/folder/AAA") && lines[0].includes("part001, Movie.mkv.part002"));
  assert.ok(lines[1].includes("link missing"));
  assert.ok(!t.includes("secret"));
  const c = SplitUI.commandsText(info());
  assert.ok(c.includes('mega-get "https://mega.nz/folder/AAA" .') && c.includes("# link missing"));
});

test("failed parts: reason shown, retry button, folder not Uploaded", () => {
  const f = info({ rollup: "Failed", failed_parts: 1 });
  f.parts[1].error = "Failed: source file changed (x)";
  f.parts[1].state = "Planned";
  const html = SplitUI.buildPanelHtml(f);
  assert.ok(html.includes("Retry failed parts (1)") && html.includes("source file changed"));
  assert.ok(html.includes("badge-failed"));
  assert.ok(SplitUI.buildToggleHtml(f).includes("text-danger"));
});

test("missing link shows a per-account notice without blocking the other copy", () => {
  const html = SplitUI.buildPanelHtml(info());
  assert.ok(html.includes("link missing for 1 account") && html.includes("Copy all links"));
});

function page(clipboard) {
  const dom = new JSDOM(`<body><div id="holder"></div></body>`, { runScripts: "outside-only", pretendToBeVisual: true });
  const w = dom.window;
  const calls = [];
  w.fetch = (url, opts) => { calls.push(JSON.parse(opts.body).command); return Promise.resolve({ json: () => Promise.resolve({ status: 200, message: "ok" }) }); };
  Object.defineProperty(w.navigator, "clipboard", { value: clipboard, configurable: true });
  const toasts = [];
  w.showToast = (m) => toasts.push(m);
  w.eval(fs.readFileSync(path.join(WEB, "split_ui.js"), "utf8"));
  return { w, calls, toasts };
}

test("panel renders lazily, toggles, and redraws in place with a stale note", () => {
  const { w } = page(undefined);
  w.SplitUI.info = { 5: info() };
  w.document.getElementById("holder").innerHTML = w.SplitUI.buildToggleHtml(info());
  const panel = w.document.getElementById("split-panel-5");
  assert.strictEqual(panel.innerHTML, "");                 // nothing rendered before it is opened
  w.SplitUI.toggle(5);
  assert.ok(!panel.classList.contains("d-none") && panel.innerHTML.includes("part001"));
  w.SplitUI.setInfo(null, true);                           // refresh failed: keep the last known state
  assert.ok(panel.innerHTML.includes("part001") && panel.innerHTML.includes("Could not refresh"));
  w.SplitUI.toggle(5);
  assert.ok(panel.classList.contains("d-none"));
});

test("copy works, and falls back to a selectable text box when the clipboard is blocked", async () => {
  let copied = null;
  let ctx = page({ writeText: (t) => { copied = t; return Promise.resolve(); } });
  ctx.w.SplitUI.info = { 5: info() };
  ctx.w.document.getElementById("holder").innerHTML = ctx.w.SplitUI.buildToggleHtml(info());
  ctx.w.SplitUI.toggle(5);
  await ctx.w.SplitUI.act("copy-links", 5);
  assert.ok(copied.includes("https://mega.nz/folder/AAA") && ctx.toasts.includes("Links copied"));

  ctx = page({ writeText: () => Promise.reject(new Error("denied")) });
  ctx.w.SplitUI.info = { 5: info() };
  ctx.w.document.getElementById("holder").innerHTML = ctx.w.SplitUI.buildToggleHtml(info());
  ctx.w.SplitUI.toggle(5);
  await ctx.w.SplitUI.act("copy-commands", 5);
  const ta = ctx.w.document.querySelector("#split-panel-5 textarea");
  assert.ok(ta && ta.value.includes("mega-get"));

  ctx = page(undefined);                                   // no clipboard API at all
  ctx.w.SplitUI.info = { 5: info() };
  ctx.w.document.getElementById("holder").innerHTML = ctx.w.SplitUI.buildToggleHtml(info());
  ctx.w.SplitUI.toggle(5);
  await ctx.w.SplitUI.act("copy-links", 5);
  assert.ok(ctx.w.document.querySelector("#split-panel-5 textarea"));
});

test("buttons send the right commands", async () => {
  const { w, calls } = page(undefined);
  w.SplitUI.info = { 5: info({ failed_parts: 1 }) };
  await w.SplitUI.act("retry-parts", 5);
  await w.SplitUI.act("open-dir", 5);
  await w.SplitUI.act("make-links", 5);
  assert.deepStrictEqual(calls, ["transfer_retry_parts:5", "file_open_join_dir:5", "transfer_missing_links"]);
});

test("refresh keeps last known data when the backend fails", async () => {
  const { w } = page(undefined);
  w.SplitUI.info = { 5: info() };
  w.fetch = () => Promise.reject(new Error("down"));
  await w.SplitUI.refresh();
  assert.ok(w.SplitUI.stale && w.SplitUI.info[5]);
});

// ---------------------------------------------------------------- Uploads page
function uploadsPage() {
  const lanes = ["rclone", "megacmd"].map((l) => `<div id="uploads-list-${l}"></div><div id="pending-list-${l}"></div><div id="pending-section-${l}" class="d-none"></div>
    <span id="active-transfers-count-${l}"></span><span id="pending-queue-count-${l}"></span><span id="pending-queue-size-${l}"></span><span id="lane-badge-${l}"></span><div id="lane-pane-${l}"></div>`).join("");
  const dom = new JSDOM(`<body>${lanes}<div id="calculating-banner"></div><div id="calculating-message"></div></body>`, { runScripts: "outside-only" });
  const w = dom.window;
  const calls = [];
  w.setInterval = () => 0;                                  // the page polls every 2 s; not in tests
  w.fetch = (u, o) => { calls.push(o && o.body); return Promise.resolve({ json: () => Promise.resolve({ status: 200 }) }); };
  w.eval(fs.readFileSync(path.join(WEB, "uploads.js"), "utf8"));
  return { w, calls };
}

const job = (id, over) => Object.assign({ file_id: 1, job_id: id, lane: "megacmd", kind: "part", stage: "Uploading",
  file_name: "Movie.mkv part " + id + " of 3", folder_size: 10 * 1024 ** 3, progress: 10, upload_status: "In Progress",
  account_email: "a" + id + "@x", speed: null, eta: null, post_upload_pct: 0 }, over || {});

test("uploads: one keyed card per part, patched in place, stage shown", () => {
  const { w } = uploadsPage();
  const list = w.document.getElementById("uploads-list-megacmd");
  w.displayOngoingUploads("megacmd", [job(1, { stage: "Staging", progress: 0 }), job(2, { upload_status: "Queued" }), job(3, { upload_status: "Queued" })], false, "", "");
  assert.strictEqual(list.children.length, 1);
  assert.strictEqual(w.document.getElementById("pending-list-megacmd").children.length, 2);
  assert.ok(list.textContent.includes("Movie.mkv part 1 of 3") && list.textContent.includes("Staging (0%)"));
  const card = list.children[0];
  w.displayOngoingUploads("megacmd", [job(1, { stage: "Uploading", progress: 42 }), job(2, { upload_status: "Queued" }), job(3, { upload_status: "Queued" })], false, "", "");
  assert.strictEqual(list.children[0], card);               // same element, patched not rebuilt
  assert.ok(card.textContent.includes("Uploading (42%)"));
  assert.strictEqual(card.querySelector('[data-role="bar"]').style.width, "42%");
});

test("uploads: failed part offers Retry failed parts; names are escaped", () => {
  const { w, calls } = uploadsPage();
  w.displayOngoingUploads("megacmd", [job(1, { upload_status: "Failed: source file changed", file_name: "<b>x</b> part 1 of 3" })], false, "", "");
  const list = w.document.getElementById("uploads-list-megacmd");
  assert.ok(!list.innerHTML.includes("<b>x</b>") && list.innerHTML.includes("&lt;b&gt;"));
  const btn = Array.from(list.querySelectorAll("button")).find((b) => b.textContent.includes("Retry failed parts"));
  assert.ok(btn);
  w.eval(btn.getAttribute("onclick"));                    // jsdom does not run inline handlers here
  assert.ok(calls.some((c) => c && c.includes("transfer_retry_parts:1")));
});

test("uploads: normal folder card is unchanged (Retry, no split wording)", () => {
  const { w } = uploadsPage();
  w.displayOngoingUploads("rclone", [job(7, { lane: "rclone", kind: null, stage: null, file_name: "Show", upload_status: "Failed after 2 attempt(s)" })], false, "", "");
  const html = w.document.getElementById("uploads-list-rclone").innerHTML;
  assert.ok(html.includes("retryUpload(1)") && !html.includes("Retry failed parts"));
});

test("uploads: empty state still shows", () => {
  const { w } = uploadsPage();
  w.displayOngoingUploads("megacmd", [], false, "", "");
  assert.ok(w.document.getElementById("uploads-list-megacmd").textContent.includes("All Quiet"));
});
