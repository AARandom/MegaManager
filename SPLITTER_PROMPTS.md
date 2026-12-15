# MegaManager file splitter: prompts for the next stages

Stage 1 (done, tested on Linux only): `utils/file_splitter.py` (split engine and join-file writer),
`utils/file_parts.py` (database helpers), `FilePart` model in `models.py`, `tests/test_file_splitter.py`.
Nothing is committed to git. Run the prompts below in Claude Code, in this repo, in order.

## Step 0: one real test of the Windows join file (you, 2 minutes, before Stage 2)

The `.cmd` could not be run by me (no Windows in my sandbox), so check it once:

1. In the repo folder open a terminal and run:
   `python -c "import os,sys;sys.path.insert(0,'.');from utils import file_splitter as f;d='C:/temp/jointest';os.makedirs(d,exist_ok=True);s=os.path.join(d,'Test Movie.mkv');open(s,'wb').write(os.urandom(5_000_000));sc=f.scan_file(s,1_000_000);m=f.build_manifest('Test Movie.mkv',sc);o=os.path.join(d,'dl');os.makedirs(o,exist_ok=True);[f.write_part(s,p,o,m['parts'][p['no']-1]['name']) for p in sc['parts']];print(f.write_join_files(m,o))"`
2. Double-click `C:\temp\jointest\dl\Test Movie.mkv.JOIN.cmd`. Expected: a window showing 5 parts, each
   "ok", then "DONE", and `Test Movie.mkv` next to the parts, same size (5,000,000 bytes) as the original.
3. Optional damage test: change one byte in a `.part003` with a hex editor, run again. Expected: "DAMAGED", nothing saved.
4. If Windows SmartScreen says "Windows protected your PC": More info, Run anyway. This is normal for any downloaded .cmd.

If anything differs, paste the window text into Claude Code with: "Fix `_CMD_TEMPLATE` in utils/file_splitter.py. Windows 10/11, PowerShell 5.1. Do not change the other templates."

---

## Shared rules (paste at the top of every prompt below)

```
You are working in C:\Users\aqil\Github\MegaManager (Python http.server app, SQLite database.db, rclone + MEGAcmd upload lanes). Read SPLITTER_PROMPTS.md, CHANGES.md notes and utils/file_splitter.py, utils/file_parts.py, utils/upload_planning.py, utils/megacmd_upload.py and utils/commands/transfers/transfer_upload.py first.

Rules:
- Never print secrets. rclone.conf has ~200 [mega-acct-N] sections with obscured passwords, session_id and master_key. Mask them if you must show config.
- Repo files use CRLF line endings. Keep them. Generated join files: .cmd is CRLF, .sh/.command are LF (already handled by file_splitter.py; do not change that).
- NEVER run any test or script that imports `database` (or anything that imports it) against the real database.db: that creates tables in the live DB and can leave a journal file. Tests must use an in-memory SQLite engine (see tests/test_file_splitter.py) or a copy of the DB in a temp folder.
- Do not commit to git. Do not edit rclone.conf. Do not delete user data. Do not upload anything to real MEGA accounts except where a step below says to, and then only to account 200.
- Command modules (utils/commands/**) hot-reload; other modules need an app restart. Tell me when a restart is needed, and do not restart while an upload is running.
- Add new database columns with the same ALTER TABLE pattern as database.py (nullable, no data loss).
- If something is ambiguous or a decision cannot be undone, stop and ask me; otherwise pick the safest option and say what you picked.
- Finish with: what changed (files), what you tested (and how), what you could NOT test.
```

---

## Stage 2 prompt: uploads and accounts

```
[paste the shared rules]

SCOPE OVERRIDE (read first): I have no file over 20 GiB and never will, so byte-splitting, FilePart rows, staging and join files are OUT OF SCOPE. Do not build or wire them; leave utils/file_splitter.py and utils/file_parts.py unused. Build only folder spanning below, skipping every numbered item that mentions parts, staging or join files. The app must NOT move or rename anything in my local library: it only decides which account each whole file goes to, uploads the same remote folder name and layout to each account, and shows me the plan first. If a single file is larger than any account can hold, fail early with a clear message instead of splitting.

Goal: FOLDER support. A folder bigger than one free account (20 GiB) must upload across several accounts, file by file: every file stays whole and is assigned to an account (no byte-splitting). Only a single FILE larger than 20 GiB is additionally split into fixed 9.5 GiB parts with the Stage 1 engine, each part to its own account. Example: a 38 GB folder of four ~9.5 GB .m2ts/.mkv files becomes two accounts with two whole files each, same remote folder name and layout on both, and no join file at all. Parts are staged just in time and deleted after MEGA confirms the size.

Folder spanning (do this first; it is the common case):
- A folder (File row) may now be uploaded to several accounts. Add a table (for example upload_assignments: file_id, rel_path, account_id, remote_path, state) or reuse UploadJob.account_id with one job per file group; keep File.m_account_id as the primary account for old behaviour and for folders that fit one account.
- Planning: if the folder fits one account (free space minus committed space minus margin), keep today's single-account behaviour unchanged. Otherwise bin-pack whole files onto accounts (largest file first, first-fit onto idle accounts with enough room), keeping the same relative paths under the same remote folder name on every account. Files over 20 GiB go through the splitter, whose parts are packed as 9.5 GiB items.
- Show the plan to me before queueing (accounts, files per account, bytes per account) and let me accept or pick accounts manually; never silently spread a folder.
- Fallbacks: not enough free space across all idle accounts -> say how many more GiB are needed and which accounts are closest, queue nothing. A file that cannot fit any single account and is not splittable (name with | or a quote, or file changed) -> fail early with the reason. If an account fills up mid-upload -> move that account's remaining whole files to another account with room and update the plan. If one account's uploads fail while others succeed -> the folder shows Partial, with a retry for only the failed files. Re-queue/re-upload reuses already uploaded files (rclone skips them; MEGAcmd files are verified by size).
- Links: each account holding part of the folder gets its own share link; store all of them and make the Files page able to copy them together (Stage 3).


Facts to build on:
- Part n of a file is bytes [part_offset, part_offset+part_size). FilePart rows (state Planned -> Staged -> Uploaded -> Verified) come from file_parts.plan_big_file(). SPLIT_THRESHOLD is 20 GiB, PART_SIZE is 9728 MiB.
- Free accounts hold 20 GiB with a 10 MB safety margin, so two 9.5 GiB parts fit one account.
- The big file's own remote layout must be identical on every account: <folder m_path>/<relative dir>/<Name>.partNNN.
- I have about 100 GB free disk; staging holds at most two parts at once (about 19 GiB).
- Use account 200 for the first real test (it holds about 1.4 GB of old test data in its Rubbish Bin: run `rclone cleanup mega-acct-200:` only after telling me, since that permanently empties it).

Build:
1. UploadJob gets a nullable account_id and part_id. The claim query uses the job's account when set, else the folder's. Account exclusivity (one running job per account across both lanes) must keep working with the job-level account.
2. (Applies after folder spanning.) When a folder is queued, find files above the threshold (file_splitter.find_split_candidates). For each, plan_big_file (progress shown as a Background task; it reads the whole file once, so it is slow on 20+ GB) and create one MEGAcmd-lane job per part. The rest of the folder uploads normally with rclone and must skip the big file (use an --exclude-from file with rclone glob characters escaped, not a raw --exclude string; if a name contains characters you cannot escape, fall back to --files-from with an explicit list).
3. Allocator (file_batch_sync.py) and the manual chooser: treat each part as its own 9.5 GiB item; pack two parts per account, parts of one file may share an account only if both fit, and never exceed free space minus committed space minus margin. Spread a file's parts over as few accounts as possible but prefer idle accounts.
4. Staging: a setting split_staging_dir (default a folder outside the monitored folders; refuse a folder inside any monitored/indexed folder; create it if missing). A part is written right before its job starts (file_parts.stage_part) and removed with file_splitter.remove_staged only after MEGA reports the right size. Keep at most two staged parts. Before staging, check free disk space for the part and pause with a clear message if not enough.
5. Upload each part with the existing MEGAcmd lane code (login, speedlimit connections, put, poll, size verification, logout), from the staging path to the part's remote path. Mark Uploaded when the remote size matches, then Verified by the existing cloud verification.
6. After a split file's parts are Uploaded, write the join files (file_parts.write_join_files_for) into a local output folder next to staging, and upload all three files to every account that holds parts of that file, into the same remote folder as the parts, using the rclone lane. Keep copies locally.
7. Cloud verify and local scan must recognise .partNNN files (match them to FilePart rows) and ignore the staging folder.

Fallbacks and failure handling (each must be implemented and covered by a mock test):
- Source file changed (SourceChangedError): stop that file's remaining parts, mark the file Failed with a clear message, leave already uploaded parts alone, never delete anything on MEGA. Re-planning is refused if any part is assigned or uploaded; show the message to remove them first.
- App restarted mid-part: a leftover staged part is reused only if its hash verifies; otherwise it is rewritten. A queued MEGAcmd transfer is cancelled and that one part restarts. If the remote already has the part with the right size, skip uploading it.
- Account turns out to be full or over quota mid-part: mark that part for reassignment, choose another account with room (idle first), re-stage if needed, and continue. After 3 failed attempts on different accounts, stop and report. Keep the join files accurate: they list parts, not accounts, so they do not change.
- MEGAcmd cannot log in: fall back to rclone for that part (copyto from staging); say so in Logs.
- Staging disk full or staging folder unwritable: pause the lane, show the exact reason, resume when fixed; do not fail the whole folder.
- Stop All / Pause: per lane as today; Stop must also cancel staging and remove only the .tmp file being written, never a verified part unless it is already Uploaded.
- Another job needs the same account: it waits (existing exclusivity), with no deadlock between a part job and the folder's small-file job.
- Re-upload of a split folder: reuse Verified parts, redo the rest.
- A file at exactly the threshold or just below is not split; a file just over is split into 3 parts if over 19 GiB (9.5 GiB x 2); test the boundaries with a small PART_SIZE and SPLIT_THRESHOLD via settings or parameters.
- Names with characters the join file cannot carry (| " control characters): fail that file early with the message from validate_name.
- Shared-link creation (transfer_missing_links, link tools) must handle a folder whose content spans several accounts: one link per account, stored so the UI can list them. If the existing schema has only one link per folder, add the minimum extra storage and keep old behaviour for normal folders.

Test (mocks only, no real MEGA): both lanes with a split file, two parts to one account and one to another, account exclusivity, restart mid-part, account-full reassignment, source-changed, MEGAcmd-login fallback, staging-full pause, stop/pause. Then run py_compile on every edited file. Tell me exactly what I must test manually on real MEGA (use account 200 and a 25 GiB test file or set SPLIT_THRESHOLD/PART_SIZE small through settings for a cheap first run).
```

---

## Stage 3 prompt: Files and Uploads pages

```
[paste the shared rules]

SCOPE OVERRIDE: no split files exist, so skip all part/join-file UI; build only the multi-account folder row and "Copy all links".

Goal: show folders that span several accounts, and split files, in the UI. Stage 2 must already be done (FilePart rows with account_id, remote_path, state; join files written locally).

Build:
1. Files page (web/files.html + web/scripts/files.js): a folder spread over several accounts shows an expandable row "38 GB over 2 accounts" listing each account, its files, size and state, plus "Copy all links" (one line per account with its link and what is on it). A folder with split files also gets an expandable row "1 split file, 3 parts, Uploaded" listing each part: part name, account email, remote path, size, state badge. Buttons: "Copy all links" (one line per account, with its share link and which parts are on it, ready to paste to a friend), "Copy download commands" (MEGAcmd `mega-get` lines per part), and "Open join files folder". Show a one-line hint: "Friends download all parts into one folder with the .JOIN file and double-click it."
2. Uploads page (web/uploads.html + web/scripts/uploads.js): parts appear in the MEGAcmd tab as "Movie.mkv part 2 of 3", with staging state (Staging, Uploading, Verifying). Keep the keyed in-place DOM patching and 2 s polling.
3. Status text for the folder rolls up from its parts: Completed only when every part and the join files are done.
4. Bump the cache-bust versions of every JS file you edit.

Fallbacks:
- A folder with no FilePart rows must look exactly as it does today (no empty expander).
- Some parts Failed: show which ones with the reason and a "Retry failed parts" button; the folder stays In Progress/Failed, not Completed.
- Parts spread over several accounts where a link is missing: show "link missing" per account with a button that runs the existing missing-link command for that account; do not block the copy of the others.
- Long lists (50+ split files): collapse by default, render lazily, no layout shift.
- Narrow/mobile screens: the part table scrolls horizontally instead of breaking the layout.
- Backend error or stale data: show the last known state and a small "could not refresh" note, never a blank page.
- Escape all names and paths when putting them in HTML; copy buttons must work without clipboard permission (fall back to a selectable text box).
- Dark theme only (MDB dark); reuse existing badge classes.

Test: jsdom tests like the existing Uploads page test (per-part rows, badges, rollup, copy text content, failed-part retry command, empty state). node --check on every edited JS file. Tell me what to look at in the browser by hand.
```

---

## Notes for later
- If you ever need to rebuild a join file for an already uploaded file: `file_parts.write_join_files_for(session, file_id, rel_path, out_dir)`, then upload the three files to each account holding parts.
- Parts never change: part n is always the same bytes, so a lost part can be regenerated from the original at any time (the engine refuses if the original changed).
