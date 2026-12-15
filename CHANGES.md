# MegaManager Changes

## Folder spanning: a folder bigger than one account uploads over several accounts

A folder that fits no single free account (20 GiB) is now spread over several accounts, **whole files only**. Nothing is split, joined or renamed, nothing in the local library is touched, and every account gets the same remote folder name and layout. A folder that fits one account behaves exactly as before.

### How it works
- **Plan first, never silent.** `Upload to Cloud` on a folder that fits no account opens a plan: which accounts, which folders and files per account, bytes per account. Nothing is queued until you press *Accept plan and upload*. You can change an account by hand. If account usage changed between preview and accept, the plan is recomputed and shown again (never used stale).
- **Folders stay together.** The packer places each top-level subfolder whole, largest first (idle accounts first, then tightest fit, preferring accounts that already hold large files). A subfolder that fits nowhere is opened into its own subfolders and tried again, level by level; several subfolders may share an account. Example: a 38 GB folder holding four ~9.5 GB video files and a few small ones becomes two groups of whole files, one per account, both under the same remote folder name.
- **Queue.** One job per account and lane, reusing the existing rclone/MEGAcmd rules (files above the MEGAcmd cutoff use MEGAcmd), account exclusivity across lanes, and per-lane pause/stop. `File.m_account_id` stays the primary account.
- **Folder status.** Completed only when every file on every account (and its marker) is done. **Partial** = some accounts finished, others failed, with *Retry failed files* that redoes only the failed ones. **Incomplete split** = not every part was found on MEGA.
- **Failures.** A full account moves its remaining files to another account with room (3 tries, then it stops and reports). Re-queue skips files already uploaded. A folder changed after planning is refused (plan it again). Restart keeps the plan and resumes unfinished jobs.
- **Refused early.** A single file bigger than any account; not enough free space (says how many GiB are missing and the closest accounts); an account that already holds a different folder at the same remote path.
- **Links.** One share link per account (`FileAccountLink`; the primary keeps `File.m_sharing_link`). If link creation fails for one account the others still show and that one shows "link missing" with a retry.
- **Marker file.** After upload, `_READ ME - part N of M.txt` (name in `utils/span_marker.py`) is written into the folder on every account in the rclone lane (skipped if already there; no share links inside). Local scan, cloud sizes, file counts and verify ignore it. A failed marker never fails the folder: it shows "marker missing" with a retry.
- **Recognition without the database.** Cloud verify and resync check for a marker before anything destructive. If a folder's rows are lost, the assignment is rebuilt from the markers on MEGA, matching remote files to local files by path and size. Accounts owned by another local folder with the same name are never used (no merging by name alone). Missing parts show "Incomplete split: 1 of 2 parts found", never Completed.
- **Files page.** Expandable "N over M accounts" row (parts, accounts, files, size, state, link), **Copy all links** (paste-ready message: folder, total, one `Part N of M: <link> (files: ...)` line per part, and "Download every part into the same folder on your computer, then you have the complete folder. Nothing needs joining."), **Copy download commands**, a "Complete: all parts uploaded and verified" banner only when everything finished and the cloud size matches, **Retry failed files**, **Retry marker files**, and **Re-plan this part** for a part whose account was removed.
- **Other pages.** Verify, resync and re-upload understand spanning folders and never purge them. The batch allocator never spreads a folder silently: it skips them and logs which folders need a reviewed plan. Pending-space accounting counts only each account's unfinished files. Refresh Details keeps a spanning folder's total.

### Added
- `utils/folder_span.py` (planner, packer, assignment, markers, rebuild-from-MEGA, re-plan), `utils/span_marker.py` (marker name constant).
- New modules shared with the upload lanes (see the next section): `utils/upload_planning.py` (committed-space accounting, now also per-account for spanning folders), `utils/jobs.py`, `utils/megacmd_upload.py`.
- Tables: `file_assignments` (file to account), `folder_parts` (part N of M and marker state), `file_account_links` (extra links). Columns: `upload_jobs.account_id`, `upload_jobs.kind`. New columns use the existing ALTER TABLE pattern in `database.py`.
- Commands: `transfer_span_plan`, `transfer_span_accept`, `transfer_retry_failed`, `transfer_marker_retry`, `transfer_span_replan_part`, `file_span_info`.
- UI: `web/scripts/span_ui.js`, a plan area and *Accept plan* button in the Upload to Cloud dialog.
- Tests: `tests/test_folder_span.py` (52, in-memory SQLite only) and `tests/js/span_ui.test.js` (24, needs jsdom).

### Changed
- `transfer_upload.py` (per-job accounts, spanning jobs, marker jobs, Partial status, full-account reassignment), `transfer_status.py`, `transfer_missing_links.py`, `transfer_resync.py`, `transfer_reupload.py`, `account_verify_files.py`, `file_batch_sync.py` (skips spanning folders), `file_details.py`, `file_group_details.py`, `file_local_index.py` (ignores the marker), `models.py`, `database.py`.
- `files.js` (expander, Partial and Incomplete badges, plan hook) and `files.html`; `uploads.js` (cards keyed per job, HTML escaping, "could not refresh" note) and `uploads.html`. Cache-bust versions bumped.

### Removed
- The byte-splitting of single files was tried and then removed (no file needs it): `file_splitter.py`, `file_parts.py`, `split_upload.py`, their commands, UI and tests. A copy is kept in `_removed_splitter_backup/`. The `file_parts` table and old `upload_jobs` columns may still exist in `database.db`; they are empty or unused and intentionally not dropped, and the app starts fine with them.

### Known limits
- Never run against real MEGA or rclone: everything above is covered by mock tests only. Test with account 200 and a small multi-file folder first.
- Spanning uploads skip ignored files (e.g. `.DS_Store`), so per-account sizes add up to the local size. Today's single-account upload still copies them.
- "Account already holds the same folder" is judged from the database, not by querying MEGA.
- *Reorganize Cloud* only handles a spanning folder's primary account.
- Rebuilding from markers scans every active account (slow with ~200); it runs only when verify or resync finds a mismatch.
- Restart the app after updating. Command modules under `utils/commands/` hot-reload (which resets their in-memory state, such as the in-flight upload sets), but `models.py`, `database.py`, `utils/config.py`, `utils/folder_span.py`, `utils/upload_planning.py`, `utils/megacmd_upload.py`, `utils/rclone_config.py` and `utils/jobs.py` load only at startup. Restart when nothing is uploading: a restart restarts an in-progress MEGAcmd upload from zero (rclone skips what is already there).

## Upload lanes (rclone and MEGAcmd), tuning, and background tasks

Uploads were slow (below 2 MiB/s per large file) because rclone's MEGA backend caps each file at about 1 MiB/s; its total speed only grows with the number of files uploading at once. MEGAcmd with several upload connections reached about 11 MB/s on a single large file.

### Two lanes
- A folder is split at queue time into jobs in a new `upload_jobs` table: an **rclone lane** for files up to the size cutoff (default 1 GiB; many files in parallel with `--transfers`) and a **MEGAcmd lane** for larger files (one file at a time; each job logs in, applies `mega-speedlimit --upload-connections`, uploads with `mega-put -c -q`, polls progress, verifies the remote size and logs out). If MEGAcmd cannot log in, the large files fall back to rclone.
- Each lane has its own queue, workers, Pause and Stop All. One account is used by one running job at a time across both lanes. The folder status (`File.upload_status`) is rolled up from its jobs, so other pages are unchanged.
- Pause freezes the rclone process (`SIGSTOP`/`SIGCONT`, or `NtSuspendProcess`/`NtResumeProcess` on Windows) or runs `mega-transfers -p/-r`. Stop All no longer uses `pkill` (not available on Windows): it ends the app's own registered rclone processes and runs `mega-transfers -c -a`. A MEGAcmd upload with no progress for 20 minutes (not counting paused time) is given up.

### Settings (Settings page, new "rclone" tab; stored in `app_settings`)
- rclone: `max_concurrent_uploads` 5, `rclone_transfers` 16, `rclone_checkers` 8, `rclone_buffer_size` 16M, `rclone_retries` 5, `rclone_low_level_retries` 10, `rclone_retries_sleep` 10s, `rclone_timeout` 5m, `rclone_contimeout` 1m, `rclone_tpslimit` 0, `rclone_bwlimit` blank, `rclone_use_https` false, `rclone_order_by` size,desc, `rclone_extra_flags` blank (blocks `--config`, `--password-command`, `--rc*`, `--ask-password`).
- MEGAcmd: `megacmd_upload_enabled` true, `megacmd_min_size_gb` 1 (clamped 0.1 to 1000), `megacmd_upload_connections` 12 (0 to 16; 0 leaves MEGAcmd's own value). The connection setting must be re-applied after every MEGAcmd login, so each job does it.
- Saving settings now reports "Ignored unknown setting(s) ... Restart the app" instead of silently dropping keys the running copy does not know. (A saved connection count once reverted to 6 for exactly this reason.)

### Account choice
- Space already promised to Queued and In Progress folders is subtracted from each account's free space. The batch allocator puts folders with large files together on the same accounts (two ~10 GB files per free account), small-only folders on other accounts, and fills leftovers. The manual chooser and re-upload list idle accounts first, then the tightest fit, mark accounts "idle" or "busy", and say when a folder will use MEGAcmd. Free accounts count as 20 GiB with a 10 MB safety margin.

### Background tasks and UI
- A background-job registry (`utils/jobs.py`, `GET /api/jobs`) with a Tasks and Logs dock at the bottom left of every page (survives refresh; fires `mm-job-finished`). Wired into local indexing, reorganize cloud, group details, missing links, resync, verify files and batch sync. New tracked "Refresh all accounts" (`account_refresh_all`) and a command to clear finished jobs (`system_jobs`).
- Uploads page: one tab per lane with its own Pause, Stop All and Clear Stopped, steppers for uploads at once and streams (rclone) and connections per file and size cutoff (MEGAcmd), in-place progress updates, 2 s polling. Toasts moved to the bottom of every page.

### Added or changed files
- New: `utils/jobs.py`, `utils/megacmd_upload.py`, `utils/upload_planning.py`, `utils/commands/system/system_jobs.py`, `utils/commands/accounts/account_refresh_all.py`, `utils/commands/transfers/transfer_pause.py`.
- Changed: `models.py` (`UploadJob`), `utils/commands/transfers/transfer_upload.py` (rewritten for lanes), `transfer_status.py`, `transfer_stop_all.py`, `transfer_reupload.py`, `transfer_reorg_cloud.py`, `transfer_missing_links.py`, `transfer_resync.py`, `utils/commands/accounts/account_get_eligible.py`, `account_verify_files.py`, `utils/commands/files/file_batch_sync.py`, `file_local_index.py`, `file_group_details.py`, `utils/commands/system/system_settings.py`, `utils/rclone_config.py`, `utils/config.py`, `utils/http_handler.py`, `web/scripts/include.js`, `uploads.js`, `settings.js`, `files.js`, `accounts.js`, and the matching HTML pages.

### Known limits
- While a MEGAcmd upload runs it holds the app's single MEGAcmd login, so refresh, verify and link tools wait.
- Restarting mid-MEGAcmd-upload cancels that transfer and restarts the file from zero.
- Tested with mocks only (and speed measurements by hand); nothing has been run against real MEGA from automated tests. Check a real large file in the MEGAcmd tab and look for "MEGAcmd upload connections set to ..." in the Logs.

## 1.3.2 - Bug Fixes

- Fixed local/cloud folder matching failing for folders containing non-ASCII characters (e.g. umlauts, accented letters) due to macOS using NFD Unicode and MEGA using NFC. All folder names are now normalised before comparison.
- Fixed renamed folders (e.g. after BootlegOrganiser removes a trailing space) causing the local collection to appear doubled. Stale local entries are now cleared on each re-index.
- Fixed `.DS_Store`, `Thumbs.db` and macOS resource forks being counted toward local folder size, causing false size mismatches with cloud.
- Added configurable ignored filenames/patterns in Settings (Folders tab). Supports exact names and glob patterns (e.g. `*.txt`). Useful for local-only note files that shouldn't affect sync comparisons.


## 1. ✅ Password Update Feature

**Added:** Account password update functionality

**Files Modified:**
- `utils/commands/accounts/account_update_password.py` (NEW)
- `web/accounts.html` - Added update password modal
- `web/scripts/accounts.js` - Added UI functions and dropdown menu item

**Usage:**
1. Go to Accounts page
2. Click the "..." menu next to any account
3. Select "Update Password"
4. Enter the new password
5. Click "Update"

**API:**
- Command: `account:update_password`
- Args format: `account_id:new_password`
- Returns: Success message with email confirmation

---

## 2. 🔧 Local Indexing Issue Fix

**Problem:** Files tab shows no local sizes, uploads fail with "local folder doesn't exist"

**Root Cause:** 
The indexing only processes folders matching configured date formats. If date formats aren't set OR your folders don't match the patterns, they won't be indexed.

### Solution Steps:

#### A. Configure Date Formats (if not already set)

1. Go to **Settings** page
2. Scroll to "Local & Cloud Settings" section
3. Set **at least one** date format pattern:
   - **Full Date Format**: e.g., `%Y-%m-%d` (matches: 2024-09-02)
   - **Month Format**: e.g., `%B %Y` (matches: September 2024)
   - **Year Format**: e.g., `%Y` (matches: 2024)

**Common patterns:**
```
%Y-%m-%d        → 2024-09-02
%Y %m %d        → 2024 09 02
%B %d, %Y       → September 02, 2024
%d-%m-%Y        → 02-09-2024
%Y              → 2024
```

4. **Save Settings**

#### B. Set Local Paths

1. In Settings, configure **Local Paths** (JSON array):
   ```json
   ["/mnt/media", "/home/user/videos"]
   ```
2. These are the root directories to scan

#### C. Run Indexing

1. Go to **Files** page
2. Click **"Index Local"** button
3. Wait for completion (runs in background)
4. Check browser console for:
   ```
   INFO Extracted X root folders.
   Background indexing done. Y new, Z linked, W updated.
   ```

### Still Not Working?

**Check folder structure:**
Your folders must match the date patterns. For example, if you set `%Y-%m-%d`:
```
✅ /mnt/media/2024-09-02/Video.mkv  → Will be indexed

---

## 3. 🔍 Quota Debug Tools

**Added:** Diagnostic tools for quota discrepancies

**New Commands:**
- `account:quota_debug` - Shows detailed quota info from database, rclone, and MEGAcmd
- `account:empty_trash` - Empties trash folder and refreshes quota

**Files Added:**
- `utils/commands/accounts/account_quota_debug.py` (NEW)
- `utils/commands/accounts/account_empty_trash.py` (NEW)

**UI:**
- "..." menu → "Debug Quota" - Shows comparison of values
- "..." menu → "Empty Trash" - Empties trash and updates quota

### Why Quota Might Be Wrong:

1. **Trash Folder** (Most Common)
   - Files in MEGA's trash/rubbish bin still count toward quota
   - Even if you deleted them, they're not fully removed until trash is emptied
   - Solution: Click "Empty Trash" in the account menu

2. **MEGA API Caching**
   - MEGA's servers may cache quota values for up to several hours
   - Refreshing immediately after a large upload/delete may show old values
   - Solution: Wait 10-15 minutes, then refresh again

3. **Pending Uploads/Deletions**
   - Large files may still be processing on MEGA's servers
   - Solution: Wait for operations to complete, then refresh

### How to Use Debug Tools:

1. **If quota looks wrong:**
   - Click "..." next to the account
   - Select "Debug Quota"
   - Check the console for detailed comparison

2. **Common fixes:**
   - If "Trashed" shows a large value → Click "Empty Trash"
   - If database != rclone values → Click "Refresh" (sync icon)
   - If still wrong after 15 mins → MEGA's cache is stale, try logging into MEGA web and checking there

### Technical Details:

**How quota is fetched:**
1. User clicks "Refresh" button
2. MEGAcmd logs into the account
3. Rclone runs `rclone about --json` to get quota from MEGA's API
4. Values saved to database
5. Frontend calculates free space: `total - used`

**Debug command shows:**
- Database values (what the UI displays)
- Rclone values (what MEGA API reports)
- MEGAcmd output (alternative source)
- Trash folder size
- Diagnostic messages
❌ /mnt/media/September-2-2024/Video.mkv  → Won't match
```

**Debug steps:**
1. Open browser DevTools Console
2. Run indexing
3. Look for: `INFO Using full date format: ...` messages
4. If it says `WARNING No date formats configured` → go back to Settings
5. If folders don't match, either:
   - Rename folders to match the pattern, OR
   - Adjust the date format pattern to match your folder names

### Alternative: Force Index All Folders

If you want to index ALL folders regardless of date format, you can modify:
`utils/commands/files/file_local_index.py` line 35:

**Before:**
```python
root_folders = extract_root_dated_folders(all_subfolders)
```

**After:**
```python
# Index all folders instead of only date-formatted ones
root_folders = all_subfolders
```

Then re-run the indexing.

---

## Testing

1. **Password Update:**
   - Create/have a MEGA account in the system
   - Click "..." → "Update Password"
   - Enter new password
   - Should see success toast
   - Password should be updated in database

2. **Indexing:**
   - Configure date formats in Settings
   - Set local paths
   - Run "Index Local" on Files page
   - Should see folder sizes populate in Files tab
   - Uploads should work without "folder doesn't exist" error

---

## Commit & Push

```bash
cd ~/Development/TroubledMind/MegaManager
git add .
git commit -m "Add password update feature and document indexing requirements"
git push origin main
```
