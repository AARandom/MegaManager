// Run: JSDOM_PATH=<folder containing node_modules/jsdom> node --test --test-force-exit tests/js
// (needs `npm i jsdom` somewhere; nothing here touches the network or the app)
const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const path = require("path");
const { createRequire } = require("module");
const req = createRequire(path.join(process.env.JSDOM_PATH || process.cwd(), "x.js"));
const { JSDOM } = req("jsdom");

const WEB = path.join(__dirname, "..", "..", "web", "scripts");
const SpanUI = require(path.join(WEB, "span_ui.js"));

const GiB = 1024 ** 3;
function info(over) {
  return Object.assign({
    file_id: 5, folder: "Show", total: 38 * GiB, rollup: "Uploaded", failed_files: 0, expected_parts: 2, complete: true,
    message: "Complete: all parts uploaded and verified", marker_missing: false,
    accounts: [
      { id: 2, email: "one@x.com", part_no: 1, marker: "Written", account_missing: false, bytes: 19 * GiB, state: "Uploaded", primary: true, link: "https://mega.nz/folder/AAA", link_missing: false,
        files: [{ rel: "a.mkv", size: 9.5 * GiB, state: "Uploaded", lane: "megacmd" }, { rel: "sub/b.mkv", size: 9.5 * GiB, state: "Uploaded", lane: "megacmd" }] },
      { id: 3, email: "two@x.com", part_no: 2, marker: "Written", account_missing: false, bytes: 19 * GiB, state: "Uploaded", primary: false, link: null, link_missing: true,
        files: [{ rel: "c.mkv", size: 9.5 * GiB, state: "Uploaded", lane: "megacmd" }, { rel: "d.mkv", size: 9.5 * GiB, state: "Uploaded", lane: "megacmd" }] },
    ],
  }, over || {});
}

function plan(over) {
  return Object.assign({
    ok: true, mode: "span", file_id: 5, total: 38 * GiB, signature: "sig1", message: "", overrides: {}, conflicts: [],
    alternatives: [{ id: 2, email: "one@x.com", free: 20 * GiB, busy: false }, { id: 3, email: "two@x.com", free: 20 * GiB, busy: true },
                   { id: 4, email: "three@x.com", free: 20 * GiB, busy: false }, { id: 9, email: "dup@x.com", free: 20 * GiB, busy: false, conflict: true }],
    accounts: [
      { id: 2, email: "one@x.com", bytes: 19 * GiB, conflict: false, files: [{ rel: "a.mkv", size: 9.5 * GiB, lane: "megacmd" }, { rel: "b.mkv", size: 9.5 * GiB, lane: "megacmd" }] },
      { id: 3, email: "two@x.com", bytes: 19 * GiB, conflict: false, files: [{ rel: "c.mkv", size: 9.5 * GiB, lane: "megacmd" }, { rel: "d.mkv", size: 9.5 * GiB, lane: "megacmd" }] },
    ],
  }, over || {});
}

// ---------------------------------------------------------------- expander
test("normal folder: no expander", () => {
  assert.strictEqual(SpanUI.buildToggleHtml(undefined), "");
  assert.strictEqual(SpanUI.buildToggleHtml({ file_id: 1, accounts: [] }), "");
});

test("summary 'N over 2 accounts' and the account list with files, size and state", () => {
  assert.ok(SpanUI.buildToggleHtml(info()).includes("38.00 GB over 2 accounts, Uploaded"));
  const html = SpanUI.buildPanelHtml(info());
  for (const n of ["one@x.com", "two@x.com", "a.mkv", "sub/b.mkv", "c.mkv", "d.mkv"]) assert.ok(html.includes(n), n);
  assert.ok(html.includes("19.00 GB") && html.includes("badge-synced") && html.includes("table-responsive"));
  assert.ok(!html.includes("Retry failed files"));
});

test("names are escaped", () => {
  const evil = info();
  evil.accounts[0].files[0].rel = '<img src=x onerror=alert(1)>.mkv';
  evil.accounts[1].email = '"><script>x</script>';
  const html = SpanUI.buildPanelHtml(evil);
  assert.ok(!html.includes("<img src=x") && !html.includes("<script>") && html.includes("&lt;img"));
});

test("copy all links: a ready-to-paste message with folder, total, one line per part and the closing line", () => {
  const lines = SpanUI.linksText(info()).split("\n");
  assert.strictEqual(lines.length, 4);
  assert.strictEqual(lines[0], "Show (38.00 GB)");
  assert.strictEqual(lines[1], "Part 1 of 2: https://mega.nz/folder/AAA (files: a.mkv, sub/b.mkv)");
  assert.strictEqual(lines[2], "Part 2 of 2: link missing (files: c.mkv, d.mkv)");
  assert.strictEqual(lines[3], "Download every part into the same folder on your computer, then you have the complete folder. Nothing needs joining.");
  assert.ok(!SpanUI.linksText(info()).includes("@x.com"));
});

test("many files are described by their folders, not listed one by one", () => {
  const many = [];
  for (let i = 0; i < 155; i++) many.push({ rel: "Blu-ray/Act 1/BDMV/STREAM/" + i + ".m2ts" });
  for (let i = 0; i < 17; i++) many.push({ rel: "VOB/" + i + ".VOB" });
  assert.strictEqual(SpanUI.describeFiles(many), "Blu-ray/ (155 files), VOB/ (17 files)");
  assert.strictEqual(SpanUI.describeFiles(many.slice(0, 155)), "Blu-ray/Act 1/ (155 files)");   // one top folder: go one level deeper
  assert.strictEqual(SpanUI.describeFiles([{ rel: "a.mkv" }, { rel: "b.mkv" }]), "a.mkv, b.mkv");
});

test("copy download commands: per part, in the same folder, missing links marked", () => {
  const c = SpanUI.commandsText(info());
  assert.ok(c.includes("SAME folder") && c.includes('mega-get "https://mega.nz/folder/AAA" .'));
  assert.ok(c.includes("# Part 2 of 2") && c.includes("# link missing for this part"));
  assert.ok(SpanUI.buildPanelHtml(info()).includes("Copy download commands"));
});

test("Complete banner only when the folder is complete; incomplete and missing parts are flagged", () => {
  const banner = (h) => (h.match(/class="([^"]*)" data-role="span-status">([^<]*)</) || []).slice(1);
  const ok = banner(SpanUI.buildPanelHtml(info()));
  assert.ok(ok[1] === "Complete: all parts uploaded and verified" && ok[0].includes("text-success"));
  const waiting = SpanUI.buildPanelHtml(info({ complete: false, message: "All parts uploaded; waiting for cloud verification" }));
  const w = banner(waiting);
  assert.ok(!w[1].startsWith("Complete") && !w[0].includes("text-success"));
  const inc = SpanUI.buildPanelHtml(info({ complete: false, rollup: "Incomplete", message: "Incomplete split: 1 of 2 parts found" }));
  const i = banner(inc);
  assert.ok(i[1] === "Incomplete split: 1 of 2 parts found" && i[0].includes("text-danger"));
});

test("marker missing: shown per account with a retry; a removed account offers to re-plan its part", () => {
  const p = info({ marker_missing: true });
  p.accounts[1].marker = "Failed";
  p.accounts[0].account_missing = true;
  const html = SpanUI.buildPanelHtml(p);
  assert.ok(html.includes("marker missing") && html.includes("Retry marker files"));
  assert.ok(html.includes("account removed") && html.includes("Re-plan this part") && html.includes("'replan-part',5,2"));
  assert.ok(!SpanUI.buildPanelHtml(info()).includes("Retry marker files") && !SpanUI.buildPanelHtml(info()).includes("Re-plan this part"));
});

test("partial: retry failed files, per-account state and link retry", () => {
  const p = info({ rollup: "Partial", failed_files: 2 });
  p.accounts[1].state = "Failed";
  p.accounts[1].files.forEach((f) => (f.state = "Failed"));
  const html = SpanUI.buildPanelHtml(p);
  assert.ok(html.includes("Retry failed files (2)") && html.includes("badge-failed"));
  assert.ok(SpanUI.buildToggleHtml(p).includes("Partial") && SpanUI.buildToggleHtml(p).includes("text-danger"));
  assert.ok(html.includes("link missing for 1 account") && html.includes("Retry link creation"));
});

function page(clipboard) {
  const dom = new JSDOM(`<body><div id="holder"></div><select id="megaAccountDropdown"></select><label for="megaAccountDropdown"></label>
    <button id="startUploadBtn"></button><button id="acceptPlanBtn" class="d-none"></button><div id="spanPlanArea" class="d-none"></div></body>`,
    { runScripts: "outside-only" });
  const w = dom.window;
  const calls = [];
  const replies = [];
  w.fetch = (url, opts) => {
    const body = JSON.parse(opts.body);
    calls.push(body);
    const next = replies.length ? replies.shift() : { status: 200, message: "ok" };
    return Promise.resolve({ json: () => Promise.resolve(next) });
  };
  if (clipboard !== undefined) Object.defineProperty(w.navigator, "clipboard", { value: clipboard, configurable: true });
  const toasts = [];
  w.showToast = (m) => toasts.push(m);
  w.eval(fs.readFileSync(path.join(WEB, "span_ui.js"), "utf8"));
  return { w, calls, toasts, replies };
}

test("panel is drawn lazily, toggles, and keeps last known data with a note when refresh fails", async () => {
  const { w, replies } = page(undefined);
  w.SpanUI.info = { 5: info() };
  w.document.getElementById("holder").innerHTML = w.SpanUI.buildToggleHtml(info());
  const panel = w.document.getElementById("span-panel-5");
  assert.strictEqual(panel.innerHTML, "");
  w.SpanUI.toggle(5);
  assert.ok(!panel.classList.contains("d-none") && panel.innerHTML.includes("one@x.com"));
  w.fetch = () => Promise.reject(new Error("down"));
  await w.SpanUI.refresh();
  assert.ok(w.SpanUI.stale && panel.innerHTML.includes("one@x.com") && panel.innerHTML.includes("Could not refresh"));
  w.SpanUI.toggle(5);
  assert.ok(panel.classList.contains("d-none"));
});

test("copy works; falls back to a selectable text box without clipboard permission", async () => {
  let copied = null;
  let c = page({ writeText: (t) => { copied = t; return Promise.resolve(); } });
  c.w.SpanUI.info = { 5: info() };
  c.w.document.getElementById("holder").innerHTML = c.w.SpanUI.buildToggleHtml(info());
  c.w.SpanUI.toggle(5);
  await c.w.SpanUI.act("copy-links", 5);
  assert.ok(copied.includes("https://mega.nz/folder/AAA") && c.toasts.includes("Links copied"));
  for (const clip of [{ writeText: () => Promise.reject(new Error("denied")) }, undefined]) {
    c = page(clip);
    c.w.SpanUI.info = { 5: info() };
    c.w.document.getElementById("holder").innerHTML = c.w.SpanUI.buildToggleHtml(info());
    c.w.SpanUI.toggle(5);
    await c.w.SpanUI.act("copy-links", 5);
    const ta = c.w.document.querySelector("#span-panel-5 textarea");
    assert.ok(ta && ta.value.includes("link missing") && ta.value.includes("Nothing needs joining"));
  }
});

test("retry and link buttons send the right commands", async () => {
  const { w, calls } = page(undefined);
  w.SpanUI.info = { 5: info({ failed_files: 1 }) };
  await w.SpanUI.act("retry-failed", 5);
  await w.SpanUI.act("make-links", 5);
  await w.SpanUI.act("retry-markers", 5);
  await w.SpanUI.act("replan-part", 5, 3);
  assert.deepStrictEqual(calls.map((c) => c.command), ["transfer_retry_failed:5", "transfer_missing_links:5", "transfer_marker_retry:5", "transfer_span_replan_part:5:3"]);
});

// ---------------------------------------------------------------- plan preview in the dialog
test("plan shows accounts, files, sizes, selectors; conflicting accounts cannot be picked", () => {
  const html = SpanUI.buildPlanHtml(plan());
  assert.ok(html.includes("38.00 GB over 2 accounts"));
  assert.ok(html.includes("2 files") && html.includes("a.mkv") && html.includes("MEGAcmd"));
  assert.ok(html.includes('data-span-from="2"') && html.includes("three@x.com"));
  assert.ok(/<option value="9" disabled>/.test(html) && html.includes("already has this folder"));
  assert.ok(html.includes("nothing is split") || html.includes("Whole files only"));
});

test("plan lists whole folders per account, not just files", () => {
  const p = plan();
  p.accounts[0].units = [{ path: "Blu-ray/Act 1", kind: "folder", files: 181, bytes: 19 * GiB }, { path: "notes.txt", kind: "file", files: 1, bytes: 100 }];
  p.accounts[1].units = [{ path: "<b>VOB</b>", kind: "folder", files: 3, bytes: 5 * GiB }];
  const html = SpanUI.buildPlanHtml(p);
  assert.ok(html.includes("Blu-ray/Act 1") && html.includes("181 files") && html.includes("fa-folder") && html.includes("fa-file"));
  assert.ok(html.includes("&lt;b&gt;VOB") && !html.includes("<b>VOB"));
  assert.ok(html.includes('data-role="units"'));
});

test("not enough space: reason and closest accounts, nothing to accept", () => {
  const html = SpanUI.buildPlanHtml(plan({ ok: false, accounts: [], message: "Not enough free space across all accounts: about 3.00 GiB more is needed",
    closest: [{ id: 2, email: "close@x.com", free: 5 * GiB }] }));
  assert.ok(html.includes("3.00 GiB more is needed") && html.includes("close@x.com") && !html.includes("<select"));
});

test("fits one account: explains and offers the normal upload only", () => {
  const html = SpanUI.buildPlanHtml(plan({ mode: "single", accounts: [], message: "This folder fits one account; use the normal upload." }));
  assert.ok(html.includes("fits one account") && !html.includes("<select"));
});

test("open plan hides the single-account picker and enables Accept only for a valid plan", async () => {
  const { w, calls, replies } = page(undefined);
  replies.push({ status: 200, plan: plan() });
  await w.SpanUI.openPlan(5);
  assert.strictEqual(calls[0].command, "transfer_span_plan");
  assert.deepStrictEqual(calls[0].args, { file_id: 5, overrides: {} });
  assert.ok(w.document.getElementById("megaAccountDropdown").classList.contains("d-none"));
  assert.ok(w.document.getElementById("spanPlanArea").innerHTML.includes("Review the plan"));
  assert.strictEqual(w.document.getElementById("acceptPlanBtn").disabled, false);
  replies.push({ status: 200, plan: plan({ ok: false, accounts: [], message: "no room" }) });
  await w.SpanUI.loadPlan();
  assert.strictEqual(w.document.getElementById("acceptPlanBtn").disabled, true);
});

test("changing an account re-plans with an override, following earlier changes of the same group", async () => {
  const { w, calls, replies } = page(undefined);
  replies.push({ status: 200, plan: plan() });
  await w.SpanUI.openPlan(5);
  replies.push({ status: 200, plan: plan() });
  await w.SpanUI.change(2, 4);
  assert.deepStrictEqual(calls[1].args.overrides, { 2: 4 });
  replies.push({ status: 200, plan: plan() });
  await w.SpanUI.change(4, 7);                       // the group now on account 4 moves again: still keyed by 2
  assert.deepStrictEqual(calls[2].args.overrides, { 2: 7 });
});

test("accept sends the signature of the plan that was shown", async () => {
  const { w, calls, replies, toasts } = page(undefined);
  replies.push({ status: 200, plan: plan() });
  await w.SpanUI.openPlan(5);
  replies.push({ status: 200, message: "Queued over 2 accounts." });
  await w.SpanUI.accept();
  assert.strictEqual(calls[1].command, "transfer_span_accept");
  assert.strictEqual(calls[1].args.signature, "sig1");
  assert.ok(toasts.includes("Queued over 2 accounts."));
});

test("a changed plan (409) is shown again instead of being used", async () => {
  const { w, calls, replies, toasts } = page(undefined);
  replies.push({ status: 200, plan: plan() });
  await w.SpanUI.openPlan(5);
  const newer = plan({ signature: "sig2" });
  newer.accounts[0].email = "changed@x.com";
  replies.push({ status: 409, plan: newer, message: "Account usage changed since you saw the plan; here is the new plan." });
  await w.SpanUI.accept();
  const areaHtml = w.document.getElementById("spanPlanArea").innerHTML;
  assert.ok(areaHtml.includes("changed@x.com") && areaHtml.includes("Account usage changed"));
  assert.strictEqual(w.SpanUI.plan.signature, "sig2");
  assert.ok(!toasts.includes("Queued"));
  replies.push({ status: 200, message: "ok" });
  await w.SpanUI.accept();
  assert.strictEqual(calls[2].args.signature, "sig2");     // next accept uses the new plan's signature
});

// ---------------------------------------------------------------- Files page integration
function filesPage() {
  const dom = new JSDOM(`<body><span id="filesFilterResultCount"></span></body>`, { runScripts: "outside-only" });
  const w = dom.window;
  w.$ = () => ({ val: () => "", on: () => {}, DataTable: () => ({}) });
  w.$.fn = { DataTable: { isDataTable: () => false } };
  w.mdb = {};
  w.fetch = () => Promise.resolve({ json: () => Promise.resolve({ status: 200, folders: {} }) });
  w.eval(fs.readFileSync(path.join(WEB, "span_ui.js"), "utf8"));
  w.eval(fs.readFileSync(path.join(WEB, "files.js"), "utf8"));
  return w;
}

test("files page: a spanning folder row has the expander, a normal one does not; Partial has a badge", () => {
  const w = filesPage();
  w.SpanUI.info = { 5: info() };
  const base = { l_path: "/x", l_folder_name: "Show", l_folder_size: 1, is_local: true, is_cloud: true, upload_status: null, m_folder_size: 1 };
  const spanning = w.buildFileRowHTML(Object.assign({}, base, { id: 5 }));
  const normal = w.buildFileRowHTML(Object.assign({}, base, { id: 6 }));
  assert.ok(spanning.includes("over 2 accounts") && spanning.includes("span-panel-5"));
  assert.ok(!normal.includes("span-panel") && !normal.includes("over "));
  assert.ok(w.buildCloudStatusHtml(Object.assign({}, base, { id: 5, upload_status: "Partial" })).includes("Partial"));
});

test("files page: Incomplete split has its own badge", () => {
  const w = filesPage();
  const base = { l_path: "/x", l_folder_name: "Show", l_folder_size: 1, is_local: true, is_cloud: true, m_folder_size: 1 };
  const html = w.buildCloudStatusHtml(Object.assign({}, base, { id: 5, upload_status: "Incomplete split" }));
  assert.ok(html.includes("Incomplete split") && html.includes("badge-failed"));
});

test("files page: a refresh failure leaves a visible note", () => {
  const w = filesPage();
  w.SpanUI.stale = true;
  w.updateSpanRefreshNote();
  assert.ok(w.document.getElementById("spanRefreshNote").textContent.includes("could not refresh"));
  w.SpanUI.stale = false;
  w.updateSpanRefreshNote();
  assert.strictEqual(w.document.getElementById("spanRefreshNote").textContent, "");
});

// ---------------------------------------------------------------- Uploads page: jobs as before
test("uploads page: each account's job of one folder is its own card, patched in place", () => {
  const lanes = ["rclone", "megacmd"].map((l) => `<div id="uploads-list-${l}"></div><div id="pending-list-${l}"></div><div id="pending-section-${l}" class="d-none"></div>
    <span id="active-transfers-count-${l}"></span><span id="pending-queue-count-${l}"></span><span id="pending-queue-size-${l}"></span><span id="lane-badge-${l}"></span><div id="lane-pane-${l}"></div>`).join("");
  const dom = new JSDOM(`<body>${lanes}<div id="calculating-banner"></div><div id="calculating-message"></div></body>`, { runScripts: "outside-only" });
  const w = dom.window;
  w.setInterval = () => 0;
  w.fetch = () => Promise.resolve({ json: () => Promise.resolve({ status: 200 }) });
  w.eval(fs.readFileSync(path.join(WEB, "uploads.js"), "utf8"));
  const job = (id, email, pct) => ({ file_id: 1, job_id: id, lane: "megacmd", file_name: "Show", folder_size: 19 * GiB, progress: pct,
    upload_status: "In Progress", account_email: email, speed: null, eta: null, post_upload_pct: 0 });
  const list = w.document.getElementById("uploads-list-megacmd");
  w.displayOngoingUploads("megacmd", [job(1, "one@x.com", 10), job(2, "two@x.com", 20)], false, "", "");
  assert.strictEqual(list.children.length, 2);
  assert.ok(list.textContent.includes("one@x.com") && list.textContent.includes("two@x.com"));
  const first = list.children[0];
  w.displayOngoingUploads("megacmd", [job(1, "one@x.com", 55), job(2, "two@x.com", 20)], false, "", "");
  assert.strictEqual(list.children[0], first);
  assert.ok(first.textContent.includes("Uploading (55%)"));
});
